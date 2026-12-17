#!/usr/bin/env python3
"""Read-only proof of the Nous Portal Gmail + Google Calendar connector contract.

Run from the plugin worktree with the active Hermes profile environment, e.g.:

    HERMES_HOME=/home/samh/.hermes/profiles/eng \
        python3 scripts/connector_probe.py

It prints:
  * gateway schema summaries for the connector actions the plugin relies on,
  * a sanitized summary of ``GMAIL_LIST_LABELS``,
  * a sanitized summary of ``GOOGLECALENDAR_EVENTS_LIST`` for a short window.

This script NEVER sends mail, creates drafts, modifies messages/labels, or creates,
patches or deletes calendar events. It makes only schema/list/read calls. It prints no
email addresses, subjects, event titles, attendee names, tokens or connect URLs.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNTIME = REPO_ROOT / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

SCHEMA_TOOLS = [
    "GMAIL_FETCH_EMAILS",
    "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID",
    "GMAIL_FETCH_MESSAGE_BY_THREAD_ID",
    "GMAIL_LIST_LABELS",
    "GMAIL_SEND_EMAIL",
    "GMAIL_CREATE_EMAIL_DRAFT",
    "GMAIL_BATCH_MODIFY_MESSAGES",
    "GOOGLECALENDAR_EVENTS_LIST",
    "GOOGLECALENDAR_CREATE_EVENT",
    "GOOGLECALENDAR_EVENTS_GET",
    "GOOGLECALENDAR_PATCH_EVENT",
    "GOOGLECALENDAR_UPDATE_EVENT",
    "GOOGLECALENDAR_DELETE_EVENT",
]


def _apply_profile(profile: str | None) -> None:
    """Point HERMES_HOME at a named profile for this read-only process only."""
    if not profile:
        return
    if not profile.replace("-", "").replace("_", "").isalnum():
        raise SystemExit(f"invalid profile name: {profile!r}")
    os.environ["HERMES_HOME"] = str(Path.home() / ".hermes" / "profiles" / profile)


def _load_client():
    """Import Hermes's connector client from the active Hermes install."""
    import phconf  # runtime/phconf.py

    root = phconf.agent_root()
    if not root.is_dir():
        raise SystemExit(
            f"Hermes agent root not found at {root} (set HERMES_HOME to a profile with Hermes installed)"
        )
    if str(root) not in sys.path:
        sys.path.append(str(root))
    from tools.connectors.gateway.client import ConnectorClient
    from tools.managed_gateway_auth import connector_gateway_origin

    return ConnectorClient(), phconf, connector_gateway_origin


def _call(client, connector: str, tool: str, arguments: dict, PlannedCall):
    """Execute one read-only connector call and return its vendor payload or raise."""
    out = client.execute([
        PlannedCall(
            position=0,
            name=f"connectors__{connector}__{tool}",
            connector=connector,
            tool=tool,
            arguments=arguments,
        )
    ])
    if not out:
        raise RuntimeError(f"{tool}: empty execute result")
    entry = out[0]
    error = entry.get("error")
    if error:
        raise ConnectorCallError(tool, error)
    wrapper = entry.get("data") or {}
    if wrapper.get("successful") is False:
        raise RuntimeError(f"{tool}: connector reported successful=false")
    return wrapper.get("data")


class ConnectorCallError(RuntimeError):
    def __init__(self, tool: str, error: dict):
        self.tool = tool
        self.error = error
        super().__init__(f"{tool} failed: {error.get('code')}: {error.get('message')}")


def _describe_error(error: dict) -> str:
    code = str(error.get("code") or "UNKNOWN")
    if code in {"CONNECTION_REQUIRED", "CONNECTION_EXPIRED"}:
        hint = "reconnect the Google connector (owner action; open the connect link/card)"
    elif code in {"AUTH_ERROR", "NO_TOKEN"}:
        hint = "sign in again / reconnect the Nous Portal Google connector for this profile"
    elif code in {"TOOL_NOT_FOUND", "INVALID_ARGUMENTS", "TOOL_NOT_ALLOWED", "ALIAS_REQUIRED", "ALIAS_UNKNOWN"}:
        hint = "plugin/request bug (desk fault): check the vendor slug and arguments"
    else:
        hint = "connector gateway/vendor fault (desk fault); fail closed and retry later"
    extra = f" status={error.get('status')}" if error.get("status") is not None else ""
    return f"{code}{extra}: {hint}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", help="read HERMES_HOME from ~/.hermes/profiles/<profile> for this read-only probe")
    parser.add_argument("--days", type=int, default=14, help="calendar look-ahead window in days (default 14)")
    parser.add_argument("--past-days", type=int, default=1, help="calendar look-back days (default 1)")
    parser.add_argument("--max-results", type=int, default=3, help="max calendar events to summarize (default 3)")
    args = parser.parse_args(argv)
    _apply_profile(args.profile)

    client, phconf, connector_gateway_origin = _load_client()
    print("connector_probe")
    print(f"  python: {sys.version.split()[0]}")
    print(f"  hermes_home: {os.environ.get('HERMES_HOME') or phconf.hermes_home()}")
    print(f"  agent_root: {phconf.agent_root()}")
    try:
        print(f"  connector_gateway: {connector_gateway_origin()}")
    except Exception as exc:  # origin is diagnostic only
        print(f"  connector_gateway: unavailable ({type(exc).__name__}: {exc})")

    from tools.connectors.gateway.errors import ToolGatewayError
    from tools.connectors.gateway.merge import PlannedCall

    try:
        # 1) Connection status (read-only).
        items = client.list_connectors()
        status = {item.get("connector"): item for item in items
                  if item.get("connector") in {"gmail", "googlecalendar"}}
        print("\nconnectors:")
        for name in ("gmail", "googlecalendar"):
            row = status.get(name) or {}
            print(f"  {name}: connected={bool(row.get('connected'))} "
                  f"status={row.get('connectionStatus')} enabled={row.get('enabled')}")
        for name in ("gmail", "googlecalendar"):
            if not (status.get(name) or {}).get("connected"):
                print(f"\nERROR: {name} connector is not connected. {_describe_error({'code': 'CONNECTION_REQUIRED'})}")
                return 2

        # 2) Schema summary (read-only).
        schema_result = client.schemas(SCHEMA_TOOLS)
        schemas = schema_result.get("schemas") or {}
        print(f"\nschemas ({len(schemas)}/{len(SCHEMA_TOOLS)} returned):")
        for slug in SCHEMA_TOOLS:
            schema = schemas.get(slug)
            if not schema:
                print(f"  {slug}: NOT FOUND")
                continue
            inp = schema.get("input_schema") or {}
            props = inp.get("properties") or {}
            required = inp.get("required") or []
            desc = (schema.get("description") or "").splitlines()[0][:110]
            print(f"  {slug}: properties={len(props)} required={required or '-'} | {desc}")

        # 3) Gmail labels summary (read-only).
        labels_payload = _call(client, "gmail", "GMAIL_LIST_LABELS", {}, PlannedCall)
        labels = (labels_payload or {}).get("labels") or []
        system = [lab for lab in labels if lab.get("type") == "system"]
        user = [lab for lab in labels if lab.get("type") != "system"]
        print("\ngmail LIST_LABELS summary:")
        print(f"  total={len(labels)} system={len(system)} user={len(user)} (user names omitted)")
        print("  system ids: " + ", ".join(sorted(str(lab.get("id")) for lab in system)))
        print("  label fields: " + ", ".join(sorted({key for lab in labels for key in lab})))

        # 4) Calendar events summary (read-only).
        now = datetime.now(timezone.utc)
        time_min = (now - timedelta(days=args.past_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        time_max = (now + timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        events_payload = _call(
            client,
            "googlecalendar",
            "GOOGLECALENDAR_EVENTS_LIST",
            {
                "calendarId": "primary",
                "timeMin": time_min,
                "timeMax": time_max,
                "singleEvents": True,
                "orderBy": "startTime",
                "maxResults": max(1, args.max_results),
            },
            PlannedCall,
        )
        items_out = (events_payload or {}).get("items") or []
        print("\ngooglecalendar EVENTS_LIST summary (sanitized):")
        print(f"  window: {time_min} .. {time_max} primary; items={len(items_out)}")
        print(f"  nextPageToken present={bool((events_payload or {}).get('nextPageToken'))}")
        field_names = sorted({key for ev in items_out for key in ev})
        print("  item fields present: " + ", ".join(field_names))
        print(f"  with_attendees={sum(1 for ev in items_out if ev.get('attendees'))} "
              f"with_hangoutLink={sum(1 for ev in items_out if ev.get('hangoutLink'))} "
              f"with_conferenceData={sum(1 for ev in items_out if ev.get('conferenceData'))} "
              f"recurring_instances={sum(1 for ev in items_out if ev.get('recurringEventId'))}")
        vis_counts: dict[str, int] = {}
        for ev in items_out:
            vis = ev.get("visibility") or "default"
            vis_counts[vis] = vis_counts.get(vis, 0) + 1
        print(f"  private_extended_properties={sum(1 for ev in items_out if (ev.get('extendedProperties') or {}).get('private'))} "
              f"visibility_counts={dict(sorted(vis_counts.items()))}")
        for idx, ev in enumerate(items_out, 1):
            start = ev.get("start") or {}
            end = ev.get("end") or {}
            start_text = start.get("dateTime") or start.get("date")
            end_text = end.get("dateTime") or end.get("date")
            print(f"  event[{idx}]: {start_text}..{end_text} status={ev.get('status')} "
                  f"visibility={ev.get('visibility') or 'default'} all_day={'date' in start} "
                  f"attendees={len(ev.get('attendees') or [])} hangout={'hangoutLink' in ev}")

        print("\nOK: read-only connector probe succeeded (no writes performed).")
        return 0
    except ConnectorCallError as exc:
        print(f"\nERROR: {_describe_error(exc.error)}", file=sys.stderr)
        return 1
    except ToolGatewayError as exc:
        print(f"\nERROR: gateway {exc.code}: {_describe_error({'code': exc.code, 'status': exc.status})} "
              f"({exc})", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"\nERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
