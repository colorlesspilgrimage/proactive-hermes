"""Invoke hosted Nous Portal connector actions through Hermes's own connector client.

The plugin owns no Google credentials. This module lazily makes Hermes importable (its agent root comes from
phconf.agent_root()) only when a live call is made, then uses Hermes's ConnectorClient and PlannedCall so the
active profile's managed-gateway authentication is used. Tests inject a client or a factory and never import
Hermes or touch the network.

Failure taxonomy (all raised as ConnectorError subclasses; never silently empty):
  owner-actionable: CONNECTION_REQUIRED, CONNECTION_EXPIRED, NO_TOKEN, AUTH_ERROR
  desk/plugin fault: INVALID_ARGUMENTS, TOOL_NOT_FOUND, TOOL_NOT_ALLOWED, ALIAS_REQUIRED, ALIAS_UNKNOWN
  desk/gateway fault: PROVIDER_ERROR, PROVIDER_RATE_LIMITED, PROVIDER_TIMEOUT, POLICY_UNAVAILABLE,
                      GATEWAY_ERROR, NO_ORIGIN, TRANSPORT_ERROR (and unknown codes fail closed here)

Error strings are safe to print: they name the code and action, never message bodies, subjects, tokens or
connect_url. The raw gateway message is kept only as `.detail`; connect_url/connection_id stay attributes.
"""
from __future__ import annotations

import queue
import sys
import threading
from dataclasses import dataclass
from typing import Any, Mapping

if __package__:   # inside Hermes: this profile's own copy, no sys.path edit
    from . import phconf
else:             # a script, or a flat test import
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -P / PYTHONSAFEPATH: script folder not on sys.path
    import phconf

DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 60.0  # ConnectorClient.execute itself caps one HTTP attempt at 60 s

OWNER_ACTIONABLE_CODES = frozenset({"CONNECTION_REQUIRED", "CONNECTION_EXPIRED", "NO_TOKEN", "AUTH_ERROR"})
PLUGIN_FAULT_CODES = frozenset({"INVALID_ARGUMENTS", "TOOL_NOT_FOUND", "TOOL_NOT_ALLOWED",
                                "ALIAS_REQUIRED", "ALIAS_UNKNOWN"})
GATEWAY_FAULT_CODES = frozenset({"PROVIDER_ERROR", "PROVIDER_RATE_LIMITED", "PROVIDER_TIMEOUT",
                                 "POLICY_UNAVAILABLE", "GATEWAY_ERROR", "NO_ORIGIN", "TRANSPORT_ERROR"})

_SAFE_MESSAGES = {
    "CONNECTION_REQUIRED": "Google connector is not connected; reconnect the Google connector.",
    "CONNECTION_EXPIRED": "Google connector connection expired; reconnect the Google connector.",
    "NO_TOKEN": "No Nous Portal sign-in for this profile; sign in to Nous and reconnect the Google connector.",
    "AUTH_ERROR": "Nous Portal sign-in was rejected; sign in to Nous and reconnect the Google connector.",
}


class ConnectorError(RuntimeError):
    """A connector call failed closed. `.owner_actionable` is True when the owner must reconnect/sign in."""

    def __init__(self, code: str, *, connector: str | None = None, tool: str | None = None,
                 family: str | None = None, status: int | None = None, request_id: str | None = None,
                 detail: str = "", hint: str = "", connect_url: str | None = None,
                 connection_id: str | None = None, retry_after: float | None = None,
                 message: str | None = None) -> None:
        self.code = str(code or "GATEWAY_ERROR")
        self.connector = connector
        self.tool = tool
        self.status = status
        self.request_id = request_id
        self.detail = detail or ""
        self.hint = hint or ""
        self.connect_url = connect_url  # never logged; callers may surface it once
        self.connection_id = connection_id
        self.retry_after = retry_after
        self.family = family or ("product" if self.code in OWNER_ACTIONABLE_CODES | PLUGIN_FAULT_CODES else "backend")
        self.owner_actionable = self.code in OWNER_ACTIONABLE_CODES
        if self.owner_actionable:
            self.category = "owner"
        elif self.code in PLUGIN_FAULT_CODES:
            self.category = "plugin"
        else:
            self.category = "gateway"
        text = message or self._safe_message()
        super().__init__(text)

    def _safe_message(self) -> str:
        target = f" ({self.tool})" if self.tool else ""
        if self.code in _SAFE_MESSAGES:
            return _SAFE_MESSAGES[self.code]
        if self.category == "plugin":
            return f"{self.code}: connector request rejected{target}"
        return f"{self.code}: connector gateway/vendor failure{target}"

    def __repr__(self) -> str:  # never include detail/connect_url in repr/logs
        return f"{type(self).__name__}(code={self.code!r}, connector={self.connector!r}, tool={self.tool!r})"


class ConnectorOwnerActionError(ConnectorError):
    """The owner must reconnect the Google connector or sign in to Nous."""


class ConnectorPluginError(ConnectorError):
    """A desk/plugin defect: bad arguments, slug or policy request; fail closed and fix the call."""


class ConnectorGatewayFault(ConnectorError):
    """A connector gateway or vendor fault; fail closed and retry later."""


@dataclass(frozen=True)
class PlannedCall:
    """Fallback plan object used with injected clients (same fields as Hermes's PlannedCall)."""
    position: int
    name: str
    connector: str
    tool: str
    arguments: dict[str, Any]


_CLIENT_FACTORY = None


def set_client_factory(factory) -> None:
    """Inject a callable returning a client (or None to restore Hermes's ConnectorClient). Tests use this."""
    global _CLIENT_FACTORY
    _CLIENT_FACTORY = factory


def reset_client_factory() -> None:
    set_client_factory(None)


def get_client_factory():
    return _CLIENT_FACTORY


def _load_hermes_classes():
    """Make Hermes importable and return (ConnectorClient, PlannedCall); only called for a live call."""
    root = str(phconf.agent_root())
    if root not in sys.path:
        sys.path += [root]  # keep the import local: a fake client needs no Hermes install on sys.path
    from tools.connectors.gateway.client import ConnectorClient
    from tools.connectors.gateway.merge import PlannedCall as HermesPlannedCall
    return ConnectorClient, HermesPlannedCall


def _model_name(connector: str, tool: str) -> str:
    prefix = {"gmail": "GMAIL_", "googlecalendar": "GOOGLECALENDAR_"}.get(connector)
    rest = tool[len(prefix):] if prefix and tool.startswith(prefix) else tool
    return f"connectors__{connector}__{rest}"


def _error_class(code: str):
    if code in OWNER_ACTIONABLE_CODES:
        return ConnectorOwnerActionError
    if code in PLUGIN_FAULT_CODES:
        return ConnectorPluginError
    return ConnectorGatewayFault


def _raise_entry_error(error: Mapping[str, Any], *, connector: str, tool: str) -> None:
    code = str(error.get("code") or "GATEWAY_ERROR")
    cls = _error_class(code)
    raise cls(
        code,
        connector=connector,
        tool=tool,
        family=error.get("family"),
        status=error.get("status") if isinstance(error.get("status"), int) else None,
        request_id=str(error.get("request_id") or error.get("requestId") or "") or None,
        detail=str(error.get("message") or ""),
        hint=str(error.get("hint") or ""),
        connect_url=error.get("connect_url"),
        connection_id=error.get("connection_id"),
    )


def _raise_client_exception(exc: BaseException, *, connector: str, tool: str) -> None:
    if isinstance(exc, ConnectorError):
        raise exc
    name = type(exc).__name__
    code = str(getattr(exc, "code", "") or "")
    if name == "GatewayAuthError":
        if code not in ("NO_TOKEN", "AUTH_ERROR"):
            code = "AUTH_ERROR"
    elif name == "GatewayUnavailable":
        code = code or "NO_ORIGIN"
    elif name == "RateLimited":
        if not code or code.upper() in ("HTTP_429", "RATE_LIMITED", "RATE_LIMIT"):
            code = "PROVIDER_RATE_LIMITED"
    elif name == "IdempotencyConflict":
        code = code or "GATEWAY_ERROR"
    elif name == "ToolGatewayError":
        code = code or "GATEWAY_ERROR"
    else:
        code = code or "TRANSPORT_ERROR"
    cls = _error_class(code)
    retry_after = getattr(exc, "retry_after", None)
    raise cls(
        code,
        connector=connector,
        tool=tool,
        family=None,
        status=getattr(exc, "status", None) if isinstance(getattr(exc, "status", None), int) else None,
        request_id=str(getattr(exc, "request_id", "") or "") or None,
        detail=str(exc),
        retry_after=retry_after if isinstance(retry_after, (int, float)) else None,
    ) from exc


def _call_with_timeout(fn, timeout: float):
    result: queue.Queue = queue.Queue(maxsize=1)

    def runner():
        try:
            result.put((True, fn()))
        except BaseException as exc:  # re-raised in the calling thread below
            result.put((False, exc))

    thread = threading.Thread(target=runner, name="connector-call", daemon=True)
    thread.start()
    try:
        ok, value = result.get(timeout=timeout)
    except queue.Empty:
        raise ConnectorGatewayFault("PROVIDER_TIMEOUT", detail=f"connector call exceeded {timeout}s") from None
    if ok:
        return value
    raise value


def _unwrap_entry(entry: Any, *, connector: str, tool: str) -> Any:
    if not isinstance(entry, Mapping):
        raise ConnectorGatewayFault("GATEWAY_ERROR", connector=connector, tool=tool,
                                    detail="unexpected connector result entry")
    error = entry.get("error")
    if error:
        if isinstance(error, Mapping):
            _raise_entry_error(error, connector=connector, tool=tool)
        raise ConnectorGatewayFault("GATEWAY_ERROR", connector=connector, tool=tool,
                                    detail="connector returned an unreadable error")
    data = entry.get("data")
    if isinstance(data, Mapping):
        if data.get("successful") is False:
            raise ConnectorGatewayFault("PROVIDER_ERROR", connector=connector, tool=tool,
                                        detail="connector reported successful=false")
        if "successful" in data:
            if "data" not in data:
                raise ConnectorGatewayFault("GATEWAY_ERROR", connector=connector, tool=tool,
                                            detail="connector success envelope had no data field")
            return data.get("data")
        return data  # older/bare envelope: the mapping is already the vendor payload
    if data is None:
        raise ConnectorGatewayFault("GATEWAY_ERROR", connector=connector, tool=tool,
                                    detail="connector success envelope had no data")
    return data


def call_connector(connector: str, tool: str, arguments: Mapping[str, Any] | None = None, *,
                   timeout: float = DEFAULT_TIMEOUT, client=None, factory=None) -> Any:
    """Execute one connector action and return its vendor payload (the inner `data` object).

    `connector` is the connector slug (gmail | googlecalendar); `tool` is the full vendor slug
    (e.g. GMAIL_FETCH_EMAILS). `client` or `factory` (or set_client_factory) injects a test/fake client;
    otherwise Hermes's ConnectorClient is imported lazily. Per-call error entries and raised client
    exceptions are mapped to ConnectorError subclasses; success never depends on a non-empty payload.
    """
    if not isinstance(connector, str) or not connector.strip():
        raise ValueError("connector must be a non-empty string")
    if not isinstance(tool, str) or not tool.strip():
        raise ValueError("tool must be a non-empty string")
    if arguments is not None and not isinstance(arguments, Mapping):
        raise ValueError("arguments must be a mapping or None")
    if not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > MAX_TIMEOUT:
        raise ValueError(f"timeout must be between 0 and {MAX_TIMEOUT:g} seconds")

    args = dict(arguments or {})
    injected = client is not None or factory is not None or _CLIENT_FACTORY is not None
    if injected:
        if client is None:
            maker = factory if factory is not None else _CLIENT_FACTORY
            if maker is None:
                raise ValueError("no connector client factory configured")
            client = maker()
        call_cls = PlannedCall
    else:
        try:
            client_cls, call_cls = _load_hermes_classes()
            client = client_cls()
        except ConnectorError:
            raise
        except Exception as exc:
            raise ConnectorGatewayFault(
                "TRANSPORT_ERROR", connector=connector, tool=tool,
                detail=f"Hermes connector client unavailable: {type(exc).__name__}",
            ) from None

    plan = call_cls(
        position=0,
        name=_model_name(connector, tool),
        connector=connector,
        tool=tool,
        arguments=args,
    )
    try:
        results = _call_with_timeout(lambda: client.execute([plan]), timeout)
    except ConnectorError:
        raise
    except BaseException as exc:
        _raise_client_exception(exc, connector=connector, tool=tool)
    if not isinstance(results, (list, tuple)) or not results:
        raise ConnectorGatewayFault("GATEWAY_ERROR", connector=connector, tool=tool,
                                    detail="connector execute returned no result entries")
    return _unwrap_entry(results[0], connector=connector, tool=tool)


# short alias for callers that prefer it
call = call_connector
