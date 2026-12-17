#!/usr/bin/env python3
"""Private blocks on the configured calendar.

Blocks are private, have no attendees and are idempotent by key. Only blocks
created by Proactive Hermes may be changed or deleted.

Usage:
  ea_calendar_block.py free   --date YYYY-MM-DD [--minutes 30] [--from 09:00] [--to 18:00]
  ea_calendar_block.py create --key KEY --title T --start ISO --end ISO
                              [--notes TEXT] [--alert 10] [--allow-overlap]
  ea_calendar_block.py alert  --key ea:... --title T --at ISO [--notes TEXT]
                              (5 min private alert, popup at 0 min, may overlap, not in the daily cap)
  ea_calendar_block.py mine   [--days 14]
  ea_calendar_block.py delete --key KEY      (only Proactive Hermes blocks)

Authority: create and alert are calendar writes made under `calendar_blocks`; delete (cleanup of the plugin's own
block or alert) is made under `cleanup`. Before any Google call each needs its action in the automatic authority
(phconf.authorize); 'ask' and 'never' always refuse. When the owner says yes in chat to an ask-first block or removal, the chat agent uses Hermes's own
calendar tools, never this script. A refusal prints {"status": "not_allowed", ...}, is logged, exits 5 and
changes nothing. free and mine only read.

`alert` is the time-critical path: a phone that syncs this calendar fires the popup on its own,
so it never waits for the Hermes app to wake (the mobile bridge can lag by minutes).

Times without an offset use the configured timezone. Output is one JSON object on stdout.
Exit codes: 0 ok, 2 bad input, 3 conflict (overlap), 4 Google error, 5 not allowed by the configured authority.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import NoReturn

if __package__:   # inside Hermes: this profile's own copy, no sys.path edit
    from . import connector_bridge, google_backend, phconf
else:             # a script, or a flat test import
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -P / PYTHONSAFEPATH: the script folder is not on sys.path
    import connector_bridge
    import google_backend
    import phconf

TZ = phconf.tz()
CAL = phconf.CFG["calendar"]["id"]
TAG = "proactive_hermes_key"
CREATED_BY = "proactive-hermes"
LOG = phconf.state_dir() / "actions_log.jsonl"
DAILY_CAP = phconf.CFG["calendar"]["blocks_per_day"]  # alerts are not counted
ALERT_MINUTES = 5
ALERT_TITLE_CHARS = 60
ACTION = "calendar_blocks"   # the authority every calendar write here is made under

_OWNER_MESSAGES = {
    "CONNECTION_REQUIRED": "Google connector is not connected; reconnect Google connector.",
    "CONNECTION_EXPIRED": "Google connector connection expired; reconnect Google connector.",
    "NO_TOKEN": "No Nous Portal sign-in for this profile; sign in to Nous and reconnect Google connector.",
    "AUTH_ERROR": "Nous Portal sign-in was rejected; sign in to Nous and reconnect Google connector.",
}


def refused(key: str) -> dict | None:
    """The logged refusal when the write may not go ahead, else None. Called before any backend/Google call."""
    ok, basis = phconf.authorize(ACTION)
    if ok:
        return None
    log({"kind": "calendar_not_allowed", "key": key, "authority": basis})
    return {"status": "not_allowed", "action": ACTION, "authority": basis, "key": key}


def out(obj: dict, code: int = 0) -> NoReturn:
    print(json.dumps(obj, ensure_ascii=False))
    sys.exit(code)


class _BackendClient:
    """Calendar operations through google_backend (the configured skill or connector provider).

    The plugin never builds a raw Google service here; provider selection and credentials live behind
    google_backend. calendar_list's private_extended_property narrows ownership lookups server-side.
    """

    def calendar_list(self, calendar_id, start=None, end=None, max_results=250, *,
                      private_extended_property=None):
        if private_extended_property is None:
            return google_backend.calendar_list(calendar_id, start, end, max_results)
        return google_backend.calendar_list(calendar_id, start, end, max_results,
                                            private_extended_property=private_extended_property)

    def calendar_get(self, calendar_id, event_id):
        return google_backend.calendar_get(calendar_id, event_id)

    def calendar_create(self, calendar_id, body):
        return google_backend.calendar_create(calendar_id, body)

    def calendar_patch(self, calendar_id, event_id, body):
        return google_backend.calendar_patch(calendar_id, event_id, body)

    def calendar_delete(self, calendar_id, event_id):
        return google_backend.calendar_delete(calendar_id, event_id)


def service():
    """Return the calendar backend facade. Kept as a module seam: unit tests and legacy callers may replace it
    with a Google-service-shaped fake, while production always goes through google_backend."""
    return _BackendClient()


def parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


def _iso(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") and not isinstance(value, str) else str(value)


def _legacy_events(svc):
    """A raw Google-service-shaped fake (tests / legacy injected service), else None."""
    events = getattr(svc, "events", None)
    return events() if callable(events) else None


def _list_events(svc, start=None, end=None, *, max_results=100, private_extended_property=None) -> list[dict]:
    events = _legacy_events(svc)
    if events is not None:
        params = {"calendarId": CAL, "maxResults": max_results, "singleEvents": True}
        if start is not None or end is not None:
            params["orderBy"] = "startTime"
        if start is not None:
            params["timeMin"] = _iso(start)
        if end is not None:
            params["timeMax"] = _iso(end)
        if private_extended_property is not None:
            params["privateExtendedProperty"] = private_extended_property
        return events.list(**params).execute().get("items", [])
    return svc.calendar_list(CAL, start, end, max_results,
                             private_extended_property=private_extended_property)


def _get_event(svc, event_id) -> dict:
    events = _legacy_events(svc)
    if events is not None:
        return events.get(calendarId=CAL, eventId=event_id).execute()
    return svc.calendar_get(CAL, event_id)


def _create_event(svc, body) -> dict:
    events = _legacy_events(svc)
    if events is not None:
        return events.insert(calendarId=CAL, body=body).execute()
    return svc.calendar_create(CAL, body)


def _patch_event(svc, event_id, body) -> dict:
    events = _legacy_events(svc)
    if events is not None:
        return events.patch(calendarId=CAL, eventId=event_id, body=body).execute()
    return svc.calendar_patch(CAL, event_id, body)


def _delete_event(svc, event_id) -> dict:
    events = _legacy_events(svc)
    if events is not None:
        return events.delete(calendarId=CAL, eventId=event_id).execute() or {}
    return svc.calendar_delete(CAL, event_id) or {}


def _private_props(event: dict) -> dict:
    extended = event.get("extendedProperties") if isinstance(event, dict) else None
    private = extended.get("private") if isinstance(extended, dict) else None
    return private if isinstance(private, dict) else {}


def _is_mine(event: dict, key: str | None = None) -> bool:
    private = _private_props(event)
    if private.get("created_by") != CREATED_BY:
        return False
    if key is not None and private.get(TAG) != key:
        return False
    return True


def busy(svc, start: datetime, end: datetime) -> list[dict]:
    items = _list_events(svc, start, end, max_results=100)
    rows = []
    for e in items:
        if e.get("status") == "cancelled" or e.get("transparency") == "transparent":
            continue
        if "dateTime" not in (e.get("start") or {}):
            continue  # all-day markers do not block time
        me = next((a for a in e.get("attendees", []) if a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            continue
        rows.append({
            "id": e["id"], "title": e.get("summary", ""),
            "start": parse_dt(e["start"]["dateTime"]).astimezone(TZ),
            "end": parse_dt(e["end"]["dateTime"]).astimezone(TZ),
        })
    return rows


def _find_by_key(svc, key: str) -> list[dict]:
    """Events carrying this plugin key (not cancelled), regardless of the ownership marker."""
    items = _list_events(svc, None, None, max_results=5, private_extended_property=f"{TAG}={key}")
    return [e for e in items if e.get("status") != "cancelled" and _private_props(e).get(TAG) == key]


def find_mine(svc, key: str) -> dict | None:
    items = [e for e in _find_by_key(svc, key) if _is_mine(e, key)]
    return items[0] if items else None


def log(entry: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as fh:
            fh.write(json.dumps({"at": datetime.now(TZ).isoformat(timespec="seconds"), **entry},
                                ensure_ascii=False) + "\n")
    except Exception:
        pass


def _error_result(exc: Exception) -> dict:
    """Safe JSON error mapping: no traceback, credentials, bodies or connect_url. Connector faults carry an
    error_kind the health check can route: owner_actionable (reconnect), desk_fault or plugin_fault."""
    is_connector = isinstance(exc, connector_bridge.ConnectorError)
    if isinstance(exc, connector_bridge.ConnectorOwnerActionError) or (
            is_connector and getattr(exc, "owner_actionable", False)):
        code = str(getattr(exc, "code", "") or "AUTH_ERROR")
        text = _OWNER_MESSAGES.get(code, f"Google connector needs attention ({code}); reconnect Google connector.")
        return {"status": "error", "error_kind": "owner_actionable", "error": text}
    if isinstance(exc, connector_bridge.ConnectorPluginError) or (
            is_connector and getattr(exc, "category", "") == "plugin"):
        code = str(getattr(exc, "code", "") or "PLUGIN_ERROR")
        return {"status": "error", "error_kind": "plugin_fault",
                "error": f"{code}: connector request failed"[:200]}
    if isinstance(exc, connector_bridge.ConnectorGatewayFault) or (
            is_connector and getattr(exc, "category", "") == "gateway"):
        code = str(getattr(exc, "code", "") or "GATEWAY_ERROR")
        return {"status": "error", "error_kind": "desk_fault",
                "error": f"{code}: connector gateway unavailable"[:200]}
    return {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:400]}


def cmd_free(a) -> None:
    svc = service()
    day = date.fromisoformat(a.date)
    lo = datetime.combine(day, time.fromisoformat(a.from_), TZ)
    hi = datetime.combine(day, time.fromisoformat(a.to), TZ)
    now = datetime.now(TZ) + timedelta(minutes=10)
    if now > lo:
        lo = now.replace(second=0, microsecond=0)
        lo += timedelta(minutes=(5 - lo.minute % 5) % 5)
    need = timedelta(minutes=a.minutes)
    slots, cursor = [], lo
    for ev in busy(svc, lo - timedelta(hours=12), hi):
        if ev["end"] <= cursor:
            continue
        if ev["start"] - cursor >= need:
            slots.append((cursor, ev["start"]))
        cursor = max(cursor, ev["end"])
    if hi - cursor >= need:
        slots.append((cursor, hi))
    out({"status": "ok", "date": a.date, "minutes": a.minutes,
         "free": [{"start": s.isoformat(), "end": e.isoformat()} for s, e in slots]})


def cmd_create(a) -> None:
    start, end = parse_dt(a.start), parse_dt(a.end)
    if end <= start:
        out({"status": "error", "error": "end must be after start"}, 2)
    if not a.key.startswith("ea:"):
        out({"status": "error", "error": "key must start with 'ea:'"}, 2)
    denied = refused(a.key)
    if denied:
        out(denied, 5)
    svc = service()
    existing = find_mine(svc, a.key)
    if not existing and not a.force:
        today = datetime.now(TZ).date().isoformat()
        made = 0
        try:
            for line in LOG.read_text().splitlines():
                row = json.loads(line)
                if row.get("kind") == "calendar_block" and row.get("status") == "created" \
                        and str(row.get("at", "")).startswith(today):
                    made += 1
        except Exception:
            pass
        if made >= DAILY_CAP:
            out({"status": "refused", "reason": f"daily cap {DAILY_CAP} new blocks reached"}, 3)
    clash = [b for b in busy(svc, start, end)
             if b["start"] < end and b["end"] > start and (not existing or b["id"] != existing["id"])]
    if clash and not a.allow_overlap:
        out({"status": "conflict", "key": a.key,
             "with": [{"title": c["title"], "start": c["start"].isoformat(), "end": c["end"].isoformat()}
                      for c in clash]}, 3)
    body = {
        "summary": a.title,
        "description": ((a.notes or "").strip() + "\n\nSet by Proactive Hermes.").strip(),
        "start": {"dateTime": start.astimezone(TZ).isoformat(), "timeZone": TZ.key},
        "end": {"dateTime": end.astimezone(TZ).isoformat(), "timeZone": TZ.key},
        "visibility": "private",
        "transparency": "opaque",
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": a.alert}]},
        "extendedProperties": {"private": {TAG: a.key, "created_by": CREATED_BY}},
    }
    if existing:
        ev = _patch_event(svc, existing["id"], body)
        status = "updated"
    else:
        ev = _create_event(svc, body)
        status = "created"
    back = _get_event(svc, ev["id"])  # read-back, not trust
    ok = back.get("visibility") == "private" and _private_props(back).get(TAG) == a.key
    result = {"status": status if ok else "unverified", "key": a.key, "id": back["id"],
              "title": back.get("summary"), "start": (back.get("start") or {}).get("dateTime"),
              "end": (back.get("end") or {}).get("dateTime"), "visibility": back.get("visibility"),
              "calendar": (back.get("organizer") or {}).get("email")}
    log({"kind": "calendar_block", **result})
    out(result, 0 if ok else 4)


def alert_body(key: str, title: str, at: datetime, notes: str = "") -> dict:
    """A short private event whose only job is to make the phone buzz at `at` (popup at 0 min).
    Transparent, so it never shows as busy and never blocks a free slot; overlap is fine."""
    title = " ".join((title or "").split())
    if len(title) > ALERT_TITLE_CHARS:
        title = title[:ALERT_TITLE_CHARS - 1].rstrip() + "\u2026"
    at = at.astimezone(TZ)
    return {
        "summary": title,
        "description": ((notes or "").strip() + "\n\nAlert set by Proactive Hermes.").strip(),
        "start": {"dateTime": at.isoformat(), "timeZone": TZ.key},
        "end": {"dateTime": (at + timedelta(minutes=ALERT_MINUTES)).isoformat(), "timeZone": TZ.key},
        "visibility": "private",
        "transparency": "transparent",
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 0}]},
        "extendedProperties": {"private": {TAG: key, "created_by": CREATED_BY, "kind": "alert"}},
    }


def alert_ok(back: dict, key: str) -> bool:
    rem = back.get("reminders") or {}
    return (back.get("visibility") == "private"
            and _private_props(back).get(TAG) == key
            and rem.get("useDefault") is False
            and {"method": "popup", "minutes": 0} in (rem.get("overrides") or []))


def make_alert(svc, key: str, title: str, at: datetime, notes: str = "") -> tuple[dict, int]:
    """Create or update (idempotent by key) and read back. Returns (result, exit code). Refuses (exit 5) without
    calendar_blocks authority, before touching the calendar backend."""
    if not key.startswith("ea:"):
        return {"status": "error", "error": "key must start with 'ea:'"}, 2
    if not (title or "").strip():
        return {"status": "error", "error": "title is empty"}, 2
    denied = refused(key)
    if denied:
        return denied, 5
    body = alert_body(key, title, at, notes)
    existing = find_mine(svc, key)  # only events this plugin created
    if existing:
        ev = _patch_event(svc, existing["id"], body)
        status = "updated"
    else:
        ev = _create_event(svc, body)
        status = "created"
    back = _get_event(svc, ev["id"])  # read-back, not trust
    ok = alert_ok(back, key)
    result = {"status": status if ok else "unverified", "key": key, "id": back["id"],
              "title": back.get("summary"), "start": (back.get("start") or {}).get("dateTime"),
              "end": (back.get("end") or {}).get("dateTime"), "visibility": back.get("visibility"),
              "reminders": back.get("reminders"), "calendar": (back.get("organizer") or {}).get("email")}
    log({"kind": "calendar_alert", **result})
    return result, (0 if ok else 4)


def cmd_alert(a) -> None:
    try:
        at = parse_dt(a.at)
    except ValueError:
        out({"status": "error", "error": "--at must be an ISO date and time"}, 2)
    if not a.key.startswith("ea:"):
        out({"status": "error", "error": "key must start with 'ea:'"}, 2)
    denied = refused(a.key)   # before service(): a refusal never touches the backend
    if denied:
        out(denied, 5)
    result, code = make_alert(service(), a.key, a.title, at, a.notes or "")
    out(result, code)


def cmd_mine(a) -> None:
    svc = service()
    now = datetime.now(TZ)
    items = _list_events(svc, now - timedelta(days=1), now + timedelta(days=a.days), max_results=100,
                         private_extended_property=f"created_by={CREATED_BY}")
    blocks = []
    for e in items:
        if not _is_mine(e):
            continue
        blocks.append({
            "key": _private_props(e).get(TAG), "id": e["id"],
            "title": e.get("summary"), "start": (e.get("start") or {}).get("dateTime"),
            "end": (e.get("end") or {}).get("dateTime"), "visibility": e.get("visibility")})
    out({"status": "ok", "blocks": blocks})


def cmd_delete(a) -> None:
    # Removing the plugin's own block or alert is cleanup: only when `cleanup` is automatic.
    ok, basis = phconf.authorize(phconf.CLEANUP)
    if not ok:
        log({"kind": "calendar_not_allowed", "key": a.key, "action": phconf.CLEANUP, "authority": basis})
        out({"status": "not_allowed", "action": phconf.CLEANUP, "authority": basis, "key": a.key}, 5)
    svc = service()
    candidates = _find_by_key(svc, a.key)
    if not candidates:
        out({"status": "not_found", "key": a.key})
    ev = next((e for e in candidates if _is_mine(e, a.key)), None)
    if ev is None:
        out({"status": "refused", "error": "not a Proactive Hermes block"}, 2)
    _delete_event(svc, ev["id"])
    log({"kind": "calendar_block_deleted", "key": a.key, "id": ev["id"]})
    out({"status": "deleted", "key": a.key, "id": ev["id"]})


# Untrusted text (mail, Slack, calendar, web, people) never rides on a shell command line: each text option has
# a sibling --NAME-file that reads UTF-8 from a file ('-' = stdin, one trailing newline stripped). Prompts write
# that file with the write_file tool, then pass --NAME-file. The plain option stays for backwards compatibility.
_TEXT_OPTIONS: list[str] = []


def _text_option(target, name: str, *, required: bool = False, group: bool = True, **kw) -> None:
    dest = target.add_mutually_exclusive_group(required=required) if group else target
    dest.add_argument(f"--{name}", **kw)
    dest.add_argument(f"--{name}-file", metavar="PATH", help=f"read --{name} from a UTF-8 file ('-' = stdin)")
    if name not in _TEXT_OPTIONS:
        _TEXT_OPTIONS.append(name)


def _read_text_file(path: str) -> str:
    if path == "-":
        text = sys.stdin.buffer.read().decode("utf-8")
    else:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    return text[:-1] if text.endswith("\n") else text


def _load_text_files(args, parser) -> None:
    for name in _TEXT_OPTIONS:
        attr = name.replace("-", "_") + "_file"
        if not hasattr(args, attr):
            continue
        path = getattr(args, attr)
        delattr(args, attr)
        if path is None:
            continue
        try:
            setattr(args, name.replace("-", "_"), _read_text_file(path))
        except (OSError, UnicodeError) as exc:
            parser.error(f"--{name}-file {path}: {exc}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("free")
    f.add_argument("--date", required=True)
    f.add_argument("--minutes", type=int, default=30)
    f.add_argument("--from", dest="from_", default="09:00")
    f.add_argument("--to", default="18:00")
    c = sub.add_parser("create")
    c.add_argument("--key", required=True)
    _text_option(c, "title", required=True)
    c.add_argument("--start", required=True)
    c.add_argument("--end", required=True)
    _text_option(c, "notes", default="")
    c.add_argument("--alert", type=int, default=5)
    c.add_argument("--allow-overlap", action="store_true")
    c.add_argument("--force", action="store_true", help="ignore the daily cap")
    al = sub.add_parser("alert")
    al.add_argument("--key", required=True)
    _text_option(al, "title", required=True)
    al.add_argument("--at", required=True)
    _text_option(al, "notes", default="")
    m = sub.add_parser("mine")
    m.add_argument("--days", type=int, default=14)
    d = sub.add_parser("delete")
    d.add_argument("--key", required=True)
    a = p.parse_args()
    _load_text_files(a, p)
    if not phconf.CFG["calendar"]["enabled"]:
        out({"status": "disabled"})
    try:
        {"free": cmd_free, "create": cmd_create, "alert": cmd_alert, "mine": cmd_mine,
         "delete": cmd_delete}[a.cmd](a)
    except SystemExit:
        raise
    except Exception as exc:
        out(_error_result(exc), 4)


if __name__ == "__main__":
    main()
