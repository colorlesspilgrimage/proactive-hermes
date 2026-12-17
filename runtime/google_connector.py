#!/usr/bin/env python3
"""Drop-in Google CLI adapter for prompts and scripts (connector backend).

Mirrors google_api.py's command surface and JSON output shapes:
  google_connector.py gmail search <query> [--max N]
  google_connector.py gmail get <id>
  google_connector.py gmail labels
  google_connector.py gmail send --to ADDR --subject S --body B [--cc A,B] [--html]
  google_connector.py gmail reply <message_id> --body B [--to ADDR] [--html]
  google_connector.py gmail draft --to ADDR --subject S --body B [--thread-id T] [--html]
  google_connector.py gmail modify <message_id> [--add-labels A,B] [--remove-labels C,D]
  google_connector.py calendar list [--start ISO] [--end ISO] [--max N] [--calendar ID]
  google_connector.py calendar get <event_id> [--calendar ID]
  google_connector.py calendar create --summary S --start ISO --end ISO [--location L]
                                     [--description D] [--attendees a@b,c@d] [--calendar ID]
  google_connector.py calendar patch <event_id> [--calendar ID] [--summary S] [--description D]
                                    [--start ISO] [--end ISO] [--visibility V] [--transparency T]
                                    [--status S] [--reminders JSON] [--extended-properties JSON]
  google_connector.py calendar delete <event_id> [--calendar ID]

JSON goes to stdout; errors go to stderr with a non-zero exit. No credentials are read, printed or passed.
The adapter dispatches through runtime/google_backend.py, so it can run with either configured backend (the
connector backend is why phconf.google_cli() points here).

Interpreter: when run directly as a script in connector mode, the process needs Hermes's Python dependencies
(httpx/requests/pydantic) for Hermes's connector client. If the current interpreter lacks them, this script
best-effort re-execs itself with the Hermes-managed Python found next to the Hermes install (or the python path
parsed from Hermes's launcher script) before any Hermes client import; a failed exec falls through to a clear
error. When imported as a module (tests) it never re-execs the host process.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path

if __package__:   # inside Hermes: this profile's own copy, no sys.path edit
    from . import google_backend, phconf
else:             # a script, or a flat test import
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -P / PYTHONSAFEPATH: script folder not on sys.path
    import google_backend
    import phconf


def _hermes_python_candidates() -> list[Path]:
    candidates: list[Path] = []
    tools = Path(phconf.agent_root()).parent / "tools"
    try:
        candidates.extend(sorted(tools.glob("python-*/bin/python3"), reverse=True))
        for extra in sorted(tools.glob("python*/bin/python3"), reverse=True):
            if extra not in candidates:
                candidates.append(extra)
    except OSError:
        pass
    launcher = Path(phconf.agent_root()) / ".hermes" / "bin" / "hermes"
    try:
        text = launcher.read_text(encoding="utf-8", errors="replace")
        for match in re.findall(r"(/[^\s'\"\\]+/bin/python3(?:\.[0-9]+)?)", text):
            path = Path(match)
            if path not in candidates:
                candidates.append(path)
    except OSError:
        pass
    return candidates


def _hermes_deps_available() -> bool:
    import importlib.util
    try:
        return all(importlib.util.find_spec(name) is not None for name in ("httpx", "requests", "pydantic"))
    except (ImportError, ValueError):
        return False


def _maybe_reexec_for_connector() -> None:
    """Run only for a directly executed script; imported module (tests) never replaces its process."""
    if __name__ != "__main__":
        return
    try:
        if phconf.google_backend() != "connector":
            return
    except Exception:
        return  # invalid config is reported by dispatch
    if _hermes_deps_available():
        return
    try:
        current = Path(sys.executable).resolve()
    except OSError:
        return
    for candidate in _hermes_python_candidates():
        try:
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                continue
            if candidate.resolve() == current:
                continue
        except OSError:
            continue
        try:
            os.execv(str(candidate), [str(candidate), str(Path(__file__).resolve()), *sys.argv[1:]])
        except OSError:
            continue


def _split_csv(value) -> list[str]:
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def _parse_json_option(value, name: str):
    if value is None:
        return None
    try:
        return json.loads(value)
    except ValueError as exc:
        raise ValueError(f"--{name} must be valid JSON: {exc}") from None


def _reply_target(message_id: str, to: str | None) -> tuple[str, str | None]:
    """Resolve a google_api-style message id to a thread id and recipient when the backend can read it."""
    thread_id, recipient = message_id, (to or None)
    try:
        if phconf.google_backend() != "connector":
            return thread_id, recipient  # the skill CLI keeps its own message-id semantics; no extra lookup
    except ValueError:
        return thread_id, recipient
    getter = getattr(google_backend, "gmail_get", None)
    if callable(getter):
        try:
            original = getter(message_id)
        except Exception:
            original = None
        if isinstance(original, dict):
            thread_id = str(original.get("threadId") or thread_id)
            if not recipient:
                sender = original.get("from") or ""
                parsed = parseaddr(str(sender))[1] if sender else ""
                recipient = parsed or None
    return thread_id, recipient


def _dispatch(a) -> object:
    service, action = a.service, a.action

    if service == "gmail":
        if action == "search":
            return google_backend.gmail_search(a.query, a.max, account=getattr(a, "account", None))
        if action == "get":
            return google_backend.gmail_get(a.message_id, account=getattr(a, "account", None))
        if action == "labels":
            return google_backend.gmail_labels(account=getattr(a, "account", None))
        if action == "send":
            if a.from_header:
                raise ValueError("gmail send --from is not supported by the configured Google backend")
            if a.thread_id:
                raise ValueError("gmail send --thread-id is not supported; use gmail reply for a thread")
            cc = _split_csv(a.cc)
            bcc = _split_csv(a.bcc)
            return google_backend.gmail_send(a.to, a.subject, a.body, cc=cc, bcc=bcc, is_html=a.html)
        if action == "reply":
            if a.from_header:
                raise ValueError("gmail reply --from is not supported by the configured Google backend")
            thread_id, recipient = _reply_target(a.message_id, a.to)
            return google_backend.gmail_reply(thread_id, a.body, recipient=recipient, is_html=a.html)
        if action == "draft":
            return google_backend.gmail_draft(
                a.to, a.subject, a.body, thread_id=(a.thread_id or None), is_html=a.html)
        if action == "modify":
            return google_backend.gmail_modify_labels(
                a.message_id, add=_split_csv(a.add_labels), remove=_split_csv(a.remove_labels))

    if service == "calendar":
        if action == "list":
            start, end = a.start, a.end
            if not start or not end:
                now = datetime.now(timezone.utc)
                start = start or now.isoformat()
                end = end or (now + timedelta(days=7)).isoformat()
            return google_backend.calendar_list(a.calendar, start, end, a.max)
        if action == "get":
            return google_backend.calendar_get(a.calendar, a.event_id)
        if action == "create":
            body: dict = {
                "summary": a.summary,
                "start": {"dateTime": a.start},
                "end": {"dateTime": a.end},
            }
            if a.location:
                body["location"] = a.location
            if a.description:
                body["description"] = a.description
            if a.attendees:
                body["attendees"] = [{"email": e} for e in _split_csv(a.attendees)]
            result = google_backend.calendar_create(a.calendar, body)
            return {
                "status": "created",
                "id": result.get("id", ""),
                "summary": result.get("summary", ""),
                "htmlLink": result.get("htmlLink", ""),
            }
        if action == "patch":
            patch_body: dict = {}
            for field in ("summary", "description", "location", "visibility", "transparency", "status"):
                value = getattr(a, field, None)
                if value is not None:
                    patch_body[field] = value
            if a.start is not None or a.end is not None:
                if a.start is not None:
                    patch_body.setdefault("start", {})["dateTime"] = a.start
                if a.end is not None:
                    patch_body.setdefault("end", {})["dateTime"] = a.end
            reminders = _parse_json_option(a.reminders, "reminders")
            if reminders is not None:
                patch_body["reminders"] = reminders
            extended = _parse_json_option(a.extended_properties, "extended-properties")
            if extended is not None:
                patch_body["extendedProperties"] = extended
            if a.attendees:
                patch_body["attendees"] = [{"email": e} for e in _split_csv(a.attendees)]
            return google_backend.calendar_patch(a.calendar, a.event_id, patch_body)
        if action == "delete":
            return google_backend.calendar_delete(a.calendar, a.event_id)
    raise ValueError(f"unsupported command: {service} {action}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Google API CLI adapter for Proactive Hermes")
    sub = parser.add_subparsers(dest="service", required=True)

    gmail = sub.add_parser("gmail")
    gmail_sub = gmail.add_subparsers(dest="action", required=True)

    p = gmail_sub.add_parser("search")
    p.add_argument("query", help="Gmail search query")
    p.add_argument("--max", type=int, default=10)
    p.add_argument("--account", default=None)

    p = gmail_sub.add_parser("get")
    p.add_argument("message_id")
    p.add_argument("--account", default=None)

    p = gmail_sub.add_parser("send")
    p.add_argument("--to", required=True)
    p.add_argument("--subject", required=True)
    p.add_argument("--body", required=True)
    p.add_argument("--cc", default="")
    p.add_argument("--bcc", default="")
    p.add_argument("--from", dest="from_header", default="")
    p.add_argument("--html", action="store_true", help="Send body as HTML")
    p.add_argument("--thread-id", default="")

    p = gmail_sub.add_parser("reply")
    p.add_argument("message_id", help="Message ID to reply to")
    p.add_argument("--body", required=True)
    p.add_argument("--to", default="", help="Override recipient address")
    p.add_argument("--from", dest="from_header", default="")
    p.add_argument("--html", action="store_true")

    p = gmail_sub.add_parser("labels")
    p.add_argument("--account", default=None)

    p = gmail_sub.add_parser("modify")
    p.add_argument("message_id")
    p.add_argument("--add-labels", default="")
    p.add_argument("--remove-labels", default="")

    p = gmail_sub.add_parser("draft")
    p.add_argument("--to", required=True)
    p.add_argument("--subject", required=True)
    p.add_argument("--body", required=True)
    p.add_argument("--thread-id", default="")
    p.add_argument("--html", action="store_true")

    cal = sub.add_parser("calendar")
    cal_sub = cal.add_subparsers(dest="action", required=True)

    p = cal_sub.add_parser("list")
    p.add_argument("--start", default="")
    p.add_argument("--end", default="")
    p.add_argument("--max", type=int, default=25)
    p.add_argument("--calendar", default="primary")

    p = cal_sub.add_parser("get")
    p.add_argument("event_id")
    p.add_argument("--calendar", default="primary")

    p = cal_sub.add_parser("create")
    p.add_argument("--summary", required=True)
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--location", default="")
    p.add_argument("--description", default="")
    p.add_argument("--attendees", default="")
    p.add_argument("--calendar", default="primary")

    p = cal_sub.add_parser("patch")
    p.add_argument("event_id")
    p.add_argument("--calendar", default="primary")
    p.add_argument("--summary", default=None)
    p.add_argument("--description", default=None)
    p.add_argument("--location", default=None)
    p.add_argument("--start", default=None)
    p.add_argument("--end", default=None)
    p.add_argument("--visibility", default=None)
    p.add_argument("--transparency", default=None)
    p.add_argument("--status", default=None)
    p.add_argument("--reminders", default=None, help="JSON reminders object")
    p.add_argument("--extended-properties", default=None, help="JSON extendedProperties object")
    p.add_argument("--attendees", default="")

    p = cal_sub.add_parser("delete")
    p.add_argument("event_id")
    p.add_argument("--calendar", default="primary")

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code
    _maybe_reexec_for_connector()
    try:
        result = _dispatch(args)
    except Exception as exc:  # one clear line, never a traceback with details
        print(f"google_connector: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
