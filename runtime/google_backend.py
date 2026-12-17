"""Google provider interface for Proactive Hermes runtime scripts.

Two providers, selected by config `google.backend` through phconf.google_backend():
  * "skill"     - the existing google-workspace skill behavior (CLI + raw Calendar API for block operations),
                  the upstream default and behavior-preserving.
  * "connector" - Nous Portal gmail/googlecalendar connectors through the connector bridge (no Google
                  credentials owned by the plugin).

Both providers return Google-API-shaped data (gmail header dicts as the skill CLI prints; calendar events with
start/end dicts, attendees, organizer, extendedProperties, reminders, etc.) so runtime callers need only minimal
mechanical changes. connector gmail results carry Gmail label IDs in `labels` (the same representation the skill
CLI prints), so sent detection on "SENT" works unchanged.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
import sys
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Mapping

if __package__:   # inside Hermes: this profile's own copy, no sys.path edit
    from . import connector_bridge, phconf
else:             # a script, or a flat test import
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -P / PYTHONSAFEPATH: script folder not on sys.path
    import connector_bridge
    import phconf

DEFAULT_ACCOUNT = None
VALID_BACKENDS = ("skill", "connector")


# --------------------------------------------------------------------------- shared helpers

def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    return [item for item in value if item not in (None, "")]


def _mapping(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _calendar_id(calendar_id) -> str:
    chosen = str(calendar_id or "").strip()
    if chosen:
        return chosen
    cal = phconf.CFG.get("calendar")
    return str((cal or {}).get("id") or "").strip() or "primary"


def _rfc3339(value) -> str:
    """RFC3339 with an explicit offset; naive strings get UTC ('Z'), matching the skill CLI's handling."""
    if value is None:
        raise ValueError("start/end time is required")
    if hasattr(value, "isoformat") and not isinstance(value, str):
        dt = value
        if getattr(dt, "tzinfo", None) is None:
            from datetime import timezone
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    text = str(value).strip()
    if not text:
        raise ValueError("start/end time is required")
    if "T" not in text:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            return text + "T00:00:00Z"
        return text
    if text.endswith("Z"):
        return text
    tail = text[10:]
    if "+" in tail or "-" in tail:
        return text
    return text + "Z"


def _decode_b64url(data) -> str:
    if not isinstance(data, str) or not data:
        return ""
    try:
        padded = data + "=" * (-len(data) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _headers_dict(msg: Mapping) -> dict:
    headers = {}
    raw = _mapping(msg.get("payload")).get("headers")
    if isinstance(raw, Mapping):
        return {str(k).lower(): str(v) for k, v in raw.items() if k}
    for entry in raw or []:
        if isinstance(entry, Mapping) and entry.get("name"):
            headers[str(entry["name"]).lower()] = str(entry.get("value") or "")
    return headers


# --------------------------------------------------------------------------- skill provider helpers

def _google_cli(*args, timeout: int = 120):
    """Run the google-workspace skill CLI exactly as existing runtime scripts do and parse its JSON."""
    script = phconf.google_api()
    cmd = [sys.executable, str(script), *[str(a) for a in args]]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"google_api failed: {type(exc).__name__}") from None
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise RuntimeError(f"google_api exited {proc.returncode}: {lines[0][:200]}")
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError(f"bad JSON from google_api: {exc}") from None


def _gapi_module():
    """Import the skill's google_api module dynamically (like gcal_full does); only skill mode needs it."""
    path = phconf.google_api()
    if not path.is_file():
        raise RuntimeError(f"google-workspace skill not found at {path}")
    spec = importlib.util.spec_from_file_location("proactive_google_api", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"google-workspace skill not importable at {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _calendar_service():
    return _gapi_module().build_service("calendar", "v3")


# --------------------------------------------------------------------------- connector normalization helpers

def _unwrap_payload(payload):
    """Unwrap response_data (create/delete) or a nested data object without mistaking an event for a wrapper."""
    if isinstance(payload, Mapping):
        nested = payload.get("response_data")
        if isinstance(nested, Mapping):
            return nested
        if ("data" in payload and isinstance(payload.get("data"), Mapping)
                and not ({"id", "start", "items", "messages", "labels", "emailAddress", "status"} & set(payload))):
            return payload["data"]
    return payload


def _unexpected(tool: str, detail: str = "unexpected connector response"):
    return connector_bridge.ConnectorGatewayFault("PROVIDER_ERROR", connector="googlecalendar", tool=tool,
                                                  detail=detail)


def _normalize_time(value) -> dict:
    if isinstance(value, Mapping):
        out = {}
        for key in ("dateTime", "date", "timeZone"):
            if value.get(key) is not None:
                out[key] = value[key]
        return out
    if isinstance(value, str) and value:
        return {"dateTime": value}
    return {}


def _person(value, keys=("email", "displayName", "self")) -> dict:
    source = _mapping(value)
    return {key: source[key] for key in keys if key in source and source[key] is not None}


def _normalize_event(raw) -> dict:
    raw = _unwrap_payload(raw)
    if not isinstance(raw, Mapping):
        raise _unexpected("event")
    event: dict[str, Any] = {}
    for key in ("id", "summary", "description", "location", "status", "visibility", "transparency",
                "hangoutLink", "htmlLink", "recurringEventId", "iCalUID", "etag", "created", "updated",
                "sequence", "kind", "eventType", "originalStartTime", "conferenceData", "colorId"):
        if key in raw and raw[key] is not None:
            event[key] = raw[key]
    event.setdefault("id", "")
    event.setdefault("summary", "")
    event.setdefault("description", "")
    event.setdefault("location", "")
    event.setdefault("status", "")
    event["start"] = _normalize_time(raw.get("start"))
    event["end"] = _normalize_time(raw.get("end"))
    if isinstance(raw.get("organizer"), Mapping):
        event["organizer"] = _person(raw.get("organizer"))
    if isinstance(raw.get("creator"), Mapping):
        event["creator"] = _person(raw.get("creator"))
    if raw.get("attendees") is not None:
        event["attendees"] = [
            _person(a, ("email", "displayName", "responseStatus", "self", "organizer", "resource"))
            for a in raw.get("attendees") or [] if isinstance(a, Mapping)
        ]
    extended = raw.get("extendedProperties")
    if extended is None:
        extended = raw.get("extended_properties")
    if isinstance(extended, Mapping):
        translated = {}
        for part in ("private", "shared"):
            if isinstance(extended.get(part), Mapping):
                translated[part] = dict(extended[part])
        event["extendedProperties"] = translated
    if isinstance(raw.get("reminders"), Mapping):
        reminders = dict(raw["reminders"])
        if isinstance(reminders.get("overrides"), list):
            reminders["overrides"] = [dict(o) if isinstance(o, Mapping) else o for o in reminders["overrides"]]
        event["reminders"] = reminders
    return event


def _gcal_normalize(e: Mapping) -> dict:
    """Exact shape gcal_full.normalize produces (attendees, organizer, creator, links, recurring)."""
    s, en = e.get("start") or {}, e.get("end") or {}
    return {
        "id": e.get("id"), "summary": e.get("summary") or "(no title)",
        "start": s.get("dateTime") or s.get("date") or "", "end": en.get("dateTime") or en.get("date") or "",
        "all_day": "date" in s and "dateTime" not in s, "status": e.get("status", ""),
        "location": e.get("location") or "", "description": e.get("description") or "",
        "organizer": {k: (e.get("organizer") or {}).get(k) for k in ("email", "displayName", "self")},
        "creator": {k: (e.get("creator") or {}).get(k) for k in ("email", "self")},
        "attendees": [{"email": a.get("email"), "name": a.get("displayName"), "response": a.get("responseStatus"),
                       "self": bool(a.get("self")), "organizer": bool(a.get("organizer")),
                       "resource": bool(a.get("resource"))}
                      for a in e.get("attendees") or []],
        "hangoutLink": e.get("hangoutLink") or "", "recurring": bool(e.get("recurringEventId")),
        "htmlLink": e.get("htmlLink") or "",
    }


def _extract_message_body(msg: Mapping) -> str:
    text = msg.get("messageText")
    if isinstance(text, str) and text.strip():
        return text
    payload = _mapping(msg.get("payload"))
    body = _mapping(payload.get("body"))
    if body.get("data"):
        return _decode_b64url(body["data"])
    parts = payload.get("parts") or []
    for part in parts:
        if isinstance(part, Mapping) and part.get("mimeType") == "text/plain":
            data = _mapping(part.get("body")).get("data")
            if data:
                return _decode_b64url(data)
    for part in parts:
        if isinstance(part, Mapping) and part.get("mimeType") == "text/html":
            data = _mapping(part.get("body")).get("data")
            if data:
                return _decode_b64url(data)
    for part in parts:
        if isinstance(part, Mapping) and part.get("parts"):
            nested = _extract_message_body({"payload": part})
            if nested:
                return nested
    preview = _mapping(msg.get("preview")).get("body")
    return preview if isinstance(preview, str) else ""


def _gmail_header_from_message(m: Mapping) -> dict:
    preview = _mapping(m.get("preview"))
    raw_labels = m.get("labelIds")
    if not isinstance(raw_labels, list):
        raw_labels = m.get("labels") if isinstance(m.get("labels"), list) else []
    labels = [label for label in raw_labels] if isinstance(raw_labels, list) else []
    snippet = preview.get("body") if isinstance(preview.get("body"), str) else (m.get("snippet") or "")
    return {
        "id": m.get("messageId") or m.get("id") or m.get("message_id") or "",
        "threadId": m.get("threadId") or m.get("thread_id") or "",
        "from": m.get("sender") or m.get("from") or "",
        "to": m.get("to") or "",
        "subject": m.get("subject") or preview.get("subject") or "",
        "date": m.get("messageTimestamp") or m.get("date") or "",
        "snippet": snippet,
        "labels": list(labels),
    }


def _find_value(payload, keys, depth: int = 0) -> str:
    if depth > 4 or not isinstance(payload, Mapping):
        return ""
    for key in keys:
        value = payload.get(key)
        if isinstance(value, (str, int)) and str(value):
            return str(value)
    for nested in ("response_data", "data", "message", "result", "draft"):
        if isinstance(payload.get(nested), Mapping):
            found = _find_value(payload[nested], keys, depth + 1)
            if found:
                return found
    return ""


def _find_list(payload, keys, depth: int = 0) -> list:
    if depth > 4 or not isinstance(payload, Mapping):
        return []
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return list(value)
    for nested in ("response_data", "data", "message", "result"):
        if isinstance(payload.get(nested), Mapping):
            found = _find_list(payload[nested], keys, depth + 1)
            if found:
                return found
    return []


# --------------------------------------------------------------------------- connector provider

def _connector_call(connector: str, tool: str, arguments: Mapping | None = None):
    return connector_bridge.call_connector(connector, tool, dict(arguments or {}))


def _connector_gmail_search(query, max_results, account=None) -> list[dict]:
    limit = int(max_results)
    if limit <= 0:
        return []
    messages: list[dict] = []
    token = None
    seen: set[str] = set()
    while len(messages) < limit:
        args: dict[str, Any] = {
            "query": query,
            "max_results": min(limit - len(messages), 500),
            "verbose": False,
            "include_payload": False,
        }
        if token:
            args["page_token"] = token
        payload = _connector_call("gmail", "GMAIL_FETCH_EMAILS", args)
        data = payload if isinstance(payload, Mapping) else {}
        if isinstance(payload, list):
            page = payload
            next_token = None
        else:
            data = _unwrap_payload(payload)
            if not isinstance(data, Mapping):
                raise connector_bridge.ConnectorGatewayFault(
                    "PROVIDER_ERROR", connector="gmail", tool="GMAIL_FETCH_EMAILS",
                    detail="unexpected fetch response")
            page = data.get("messages") or []
            next_token = data.get("nextPageToken") or data.get("next_page_token")
        if not isinstance(page, list):
            raise connector_bridge.ConnectorGatewayFault(
                "PROVIDER_ERROR", connector="gmail", tool="GMAIL_FETCH_EMAILS",
                detail="unexpected messages list")
        for item in page:
            if isinstance(item, Mapping):
                messages.append(_gmail_header_from_message(item))
                if len(messages) >= limit:
                    break
        if not page or not next_token or next_token in seen or len(messages) >= limit:
            break
        seen.add(str(next_token))
        token = next_token
    return messages[:limit]


def _connector_gmail_get(message_id, account=None) -> dict:
    payload = _connector_call("gmail", "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID",
                              {"message_id": message_id, "format": "full"})
    data = _unwrap_payload(payload)
    if not isinstance(data, Mapping):
        raise connector_bridge.ConnectorGatewayFault("PROVIDER_ERROR", connector="gmail",
                                                     tool="GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID",
                                                     detail="unexpected message response")
    headers = _headers_dict(data)
    preview = _mapping(data.get("preview"))
    labels = data.get("labelIds") if isinstance(data.get("labelIds"), list) else (
        data.get("labels") if isinstance(data.get("labels"), list) else [])
    return {
        "id": data.get("messageId") or data.get("id") or message_id,
        "threadId": data.get("threadId") or data.get("thread_id") or "",
        "from": headers.get("from") or data.get("sender") or data.get("from") or "",
        "to": headers.get("to") or data.get("to") or "",
        "subject": headers.get("subject") or data.get("subject") or preview.get("subject") or "",
        "date": headers.get("date") or data.get("messageTimestamp") or data.get("date") or "",
        "labels": list(labels),
        "body": _extract_message_body(data),
    }


def _connector_gmail_labels(account=None) -> list[dict]:
    payload = _connector_call("gmail", "GMAIL_LIST_LABELS", {})
    data = _unwrap_payload(payload)
    if isinstance(data, list):
        raw = data
    elif isinstance(data, Mapping):
        raw = data.get("labels") or []
    else:
        raise connector_bridge.ConnectorGatewayFault("PROVIDER_ERROR", connector="gmail",
                                                     tool="GMAIL_LIST_LABELS", detail="unexpected labels response")
    labels = []
    for item in raw:
        if isinstance(item, Mapping):
            labels.append({"id": item.get("id", ""), "name": item.get("name", ""), "type": item.get("type", "")})
    return labels


def _sent_result(payload, default_thread: str = "") -> dict:
    message_id = _find_value(payload, ("id", "messageId", "message_id"))
    thread_id = _find_value(payload, ("threadId", "thread_id")) or default_thread
    return {"status": "sent", "id": message_id, "threadId": thread_id}


def _connector_gmail_send(recipient, subject, body, cc=(), bcc=(), is_html=False) -> dict:
    args: dict[str, Any] = {
        "recipient_email": recipient,
        "subject": subject,
        "body": body,
        "is_html": bool(is_html),
    }
    cc_list, bcc_list = _as_list(cc), _as_list(bcc)
    if cc_list:
        args["cc"] = cc_list
    if bcc_list:
        args["bcc"] = bcc_list
    return _sent_result(_connector_call("gmail", "GMAIL_SEND_EMAIL", args))


def _connector_gmail_reply(thread_id, body, recipient=None, is_html=False) -> dict:
    args: dict[str, Any] = {"thread_id": thread_id, "message_body": body, "is_html": bool(is_html)}
    if recipient:
        args["recipient_email"] = recipient
    return _sent_result(_connector_call("gmail", "GMAIL_REPLY_TO_THREAD", args), default_thread=thread_id)


def _connector_gmail_draft(recipient, subject, body, thread_id=None, is_html=False) -> dict:
    args: dict[str, Any] = {
        "recipient_email": recipient,
        "subject": subject,
        "body": body,
        "is_html": bool(is_html),
    }
    if thread_id:
        args["thread_id"] = thread_id
    payload = _connector_call("gmail", "GMAIL_CREATE_EMAIL_DRAFT", args)
    draft_id = _find_value(payload, ("draftId", "draft_id", "id", "messageId", "message_id"))
    message_id = _find_value(payload, ("messageId", "message_id"))
    if not message_id and isinstance(payload, Mapping):
        message = payload.get("message")
        if isinstance(message, Mapping):
            message_id = str(message.get("id") or "")
    thread = _find_value(payload, ("threadId", "thread_id")) or (thread_id or "")
    return {"status": "draft", "id": message_id or draft_id, "draftId": draft_id, "threadId": thread}


def _connector_gmail_modify_labels(message_id, add=(), remove=()) -> dict:
    args: dict[str, Any] = {"messageIds": [message_id]}
    add_list, remove_list = _as_list(add), _as_list(remove)
    if add_list:
        args["addLabelIds"] = add_list
    if remove_list:
        args["removeLabelIds"] = remove_list
    payload = _connector_call("gmail", "GMAIL_BATCH_MODIFY_MESSAGES", args)
    labels = _find_list(payload, ("labelIds", "labels"))
    return {"id": _find_value(payload, ("id", "messageId", "message_id")) or message_id, "labels": labels}


def _connector_events_list(calendar_id, start=None, end=None, max_results=250, *,
                           private_extended_property=None) -> list[dict]:
    limit = int(max_results)
    if limit <= 0:
        return []
    base_args: dict[str, Any] = {
        "calendarId": _calendar_id(calendar_id),
        "singleEvents": True,
    }
    if start is not None:
        base_args["timeMin"] = _rfc3339(start)
    if end is not None:
        base_args["timeMax"] = _rfc3339(end)
    if start is not None or end is not None:
        base_args["orderBy"] = "startTime"
    if private_extended_property is not None:
        if isinstance(private_extended_property, str):
            if private_extended_property:
                base_args["privateExtendedProperty"] = private_extended_property
        else:
            values = _as_list(private_extended_property)
            if values:
                base_args["privateExtendedProperty"] = values
    events: list[dict] = []
    token = None
    seen: set[str] = set()
    while len(events) < limit:
        args = dict(base_args)
        args["maxResults"] = min(limit - len(events), 2500)
        if token:
            args["pageToken"] = token
        payload = _connector_call("googlecalendar", "GOOGLECALENDAR_EVENTS_LIST", args)
        data = _unwrap_payload(payload)
        if not isinstance(data, Mapping):
            raise _unexpected("GOOGLECALENDAR_EVENTS_LIST")
        items = data.get("items") or []
        if not isinstance(items, list):
            raise _unexpected("GOOGLECALENDAR_EVENTS_LIST", "unexpected events list")
        for item in items:
            if isinstance(item, Mapping):
                events.append(_normalize_event(item))
                if len(events) >= limit:
                    break
        next_token = data.get("nextPageToken") or data.get("next_page_token")
        if not items or not next_token or next_token in seen or len(events) >= limit:
            break
        seen.add(str(next_token))
        token = next_token
    return events[:limit]


def _connector_calendar_get(calendar_id, event_id) -> dict:
    payload = _connector_call("googlecalendar", "GOOGLECALENDAR_EVENTS_GET",
                              {"calendar_id": _calendar_id(calendar_id), "event_id": event_id})
    return _normalize_event(payload)


def _connector_calendar_create(calendar_id, body) -> dict:
    event = _mapping(body)
    args: dict[str, Any] = {"calendar_id": _calendar_id(calendar_id)}
    for key in ("summary", "description", "location"):
        if key in event and event[key] is not None:
            args[key] = event[key]
    start = _mapping(event.get("start"))
    end = _mapping(event.get("end"))
    if "date" in start and "dateTime" not in start:
        args["start_date"] = start.get("date")
    elif start.get("dateTime"):
        args["start_datetime"] = start.get("dateTime")
    if "date" in end and "dateTime" not in end:
        args["end_date"] = end.get("date")
    elif end.get("dateTime"):
        args["end_datetime"] = end.get("dateTime")
    timezone = start.get("timeZone") or end.get("timeZone") or event.get("timeZone") or event.get("timezone")
    if timezone:
        args["timezone"] = timezone
    # M0 safe recipe: private, no updates/invitations, no Meet link, organizer not an attendee, no attendees
    # unless the body explicitly provided them.
    args["visibility"] = event.get("visibility") or "private"
    args["transparency"] = event.get("transparency") or "opaque"
    args["send_updates"] = "none"
    args["create_meeting_room"] = False
    args["exclude_organizer"] = True
    if "reminders" in event and event["reminders"] is not None:
        args["reminders"] = event["reminders"]
    if event.get("recurrence"):
        args["recurrence"] = event["recurrence"]
    extended = event.get("extendedProperties")
    if extended is None:
        extended = event.get("extended_properties")
    if isinstance(extended, Mapping):
        translated = {}
        for part in ("private", "shared"):
            if isinstance(extended.get(part), Mapping):
                translated[part] = dict(extended[part])
        if translated:
            args["extended_properties"] = translated
    if event.get("attendees"):
        args["attendees"] = event["attendees"]
    payload = _connector_call("googlecalendar", "GOOGLECALENDAR_CREATE_EVENT", args)
    raw = _unwrap_payload(payload)
    if not isinstance(raw, Mapping) or not raw.get("id"):
        raise _unexpected("GOOGLECALENDAR_CREATE_EVENT")
    return _normalize_event(raw)


def _connector_calendar_patch(calendar_id, event_id, body) -> dict:
    event = _mapping(body)
    args: dict[str, Any] = {
        "calendar_id": _calendar_id(calendar_id),
        "event_id": event_id,
        "send_updates": "none",
    }
    for key in ("summary", "description", "location", "status"):
        if key in event and event[key] is not None:
            args[key] = event[key]
    start = _mapping(event.get("start"))
    end = _mapping(event.get("end"))
    if start.get("dateTime") or start.get("date"):
        args["start_time"] = start.get("dateTime") or start.get("date")
    if end.get("dateTime") or end.get("date"):
        args["end_time"] = end.get("dateTime") or end.get("date")
    timezone = start.get("timeZone") or end.get("timeZone") or event.get("timeZone") or event.get("timezone")
    if timezone:
        args["timezone"] = timezone
    for key in ("visibility", "transparency", "reminders"):
        if key in event and event[key] is not None:
            args[key] = event[key]
    extended = event.get("extendedProperties")
    if extended is None:
        extended = event.get("extended_properties")
    if isinstance(extended, Mapping):
        translated = {}
        for part in ("private", "shared"):
            if isinstance(extended.get(part), Mapping):
                translated[part] = dict(extended[part])
        if translated:
            args["extended_properties"] = translated
    if "attendees" in event and event["attendees"] is not None:
        emails = []
        for attendee in event["attendees"] or []:
            if isinstance(attendee, str) and attendee:
                emails.append(attendee)
            elif isinstance(attendee, Mapping) and attendee.get("email"):
                emails.append(str(attendee["email"]))
        args["attendees"] = emails
    payload = _connector_call("googlecalendar", "GOOGLECALENDAR_PATCH_EVENT", args)
    raw = _unwrap_payload(payload)
    if not isinstance(raw, Mapping):
        raise _unexpected("GOOGLECALENDAR_PATCH_EVENT")
    return _normalize_event(raw)


def _connector_calendar_delete(calendar_id, event_id) -> dict:
    args = {"calendar_id": _calendar_id(calendar_id), "event_id": event_id, "send_updates": "none"}
    payload = _connector_call("googlecalendar", "GOOGLECALENDAR_DELETE_EVENT", args)
    raw = _unwrap_payload(payload)
    if isinstance(raw, Mapping):
        status = str(raw.get("status") or "").lower()
        if status in ("error", "failed", "failure"):
            raise _unexpected("GOOGLECALENDAR_DELETE_EVENT", "delete returned failure status")
    return {"status": "deleted", "eventId": event_id}


# --------------------------------------------------------------------------- skill provider

def _skill_gmail_search(query, max_results, account=None) -> list[dict]:
    data = _google_cli("gmail", "search", query, "--max", str(int(max_results)))
    if not isinstance(data, list):
        raise RuntimeError("unexpected Gmail headers from google_api")
    return data


def _skill_gmail_get(message_id, account=None) -> dict:
    return _google_cli("gmail", "get", message_id)


def _skill_gmail_labels(account=None) -> list[dict]:
    data = _google_cli("gmail", "labels")
    if not isinstance(data, list):
        raise RuntimeError("unexpected Gmail labels from google_api")
    return data


def _skill_gmail_send(recipient, subject, body, cc=(), bcc=(), is_html=False) -> dict:
    cc_list, bcc_list = _as_list(cc), _as_list(bcc)
    if not bcc_list:
        argv = ["gmail", "send", "--to", recipient, "--subject", subject, "--body", body]
        if cc_list:
            argv += ["--cc", ",".join(cc_list)]
        if is_html:
            argv.append("--html")
        return _google_cli(*argv)
    # The skill CLI has no --bcc flag; send through its own build_service to honor bcc as well.
    service = _gapi_module().build_service("gmail", "v1")
    message = MIMEText(body, "html" if is_html else "plain")
    message["To"] = recipient
    message["Subject"] = subject
    if cc_list:
        message["Cc"] = ", ".join(cc_list)
    message["Bcc"] = ", ".join(bcc_list)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    result = service.users().messages().send(userId="me", body={"raw": raw}).execute()
    return {"status": "sent", "id": result.get("id", ""), "threadId": result.get("threadId", "")}


def _skill_gmail_reply(thread_id, body, recipient=None, is_html=False) -> dict:
    service = _gapi_module().build_service("gmail", "v1")
    thread = service.users().threads().get(
        userId="me", id=thread_id, format="metadata",
        metadataHeaders=["From", "Subject", "Message-ID"],
    ).execute()
    messages = thread.get("messages") or []
    meta = messages[-1] if messages else {}
    headers = _headers_dict(meta)
    to = recipient or headers.get("from", "")
    if not to:
        raise RuntimeError("gmail reply needs a recipient")
    subject = headers.get("subject", "")
    if not subject.startswith("Re:"):
        subject = f"Re: {subject}"
    message = MIMEText(body, "html" if is_html else "plain")
    message["To"] = to
    message["Subject"] = subject
    if headers.get("message-id"):
        message["In-Reply-To"] = headers["message-id"]
        message["References"] = headers["message-id"]
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    result = service.users().messages().send(
        userId="me", body={"raw": raw, "threadId": thread.get("id") or thread_id}).execute()
    return {"status": "sent", "id": result.get("id", ""), "threadId": result.get("threadId", "")}


def _skill_gmail_draft(recipient, subject, body, thread_id=None, is_html=False) -> dict:
    service = _gapi_module().build_service("gmail", "v1")
    message = MIMEText(body, "html" if is_html else "plain")
    message["To"] = recipient
    message["Subject"] = subject
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    message_body: dict[str, Any] = {"raw": raw}
    if thread_id:
        message_body["threadId"] = thread_id
    result = service.users().drafts().create(userId="me", body={"message": message_body}).execute()
    meta = result.get("message") or {}
    draft_id = result.get("id", "")
    return {"status": "draft", "id": meta.get("id", draft_id), "draftId": draft_id,
            "threadId": meta.get("threadId", thread_id or "")}


def _skill_gmail_modify_labels(message_id, add=(), remove=()) -> dict:
    argv = ["gmail", "modify", message_id]
    add_list, remove_list = _as_list(add), _as_list(remove)
    if add_list:
        argv += ["--add-labels", ",".join(add_list)]
    if remove_list:
        argv += ["--remove-labels", ",".join(remove_list)]
    return _google_cli(*argv)


def _skill_calendar_list(calendar_id, start=None, end=None, max_results=250, *,
                         private_extended_property=None) -> list[dict]:
    # The skill CLI's `calendar list` prints a reduced summary (no attendees/extendedProperties/transparency).
    # Ownership lookups (privateExtendedProperty), no-window calls and raw callers that pass datetime objects
    # (ea_calendar_block.py) need the raw Google event objects, so use the raw service for those.
    if (private_extended_property is not None or start is None or end is None
            or not isinstance(start, str) or not isinstance(end, str)):
        params: dict[str, Any] = {
            "calendarId": _calendar_id(calendar_id),
            "maxResults": int(max_results),
            "singleEvents": True,
        }
        if start is not None or end is not None:
            params["orderBy"] = "startTime"
        if start is not None:
            params["timeMin"] = start.isoformat() if hasattr(start, "isoformat") and not isinstance(start, str) else str(start)
        if end is not None:
            params["timeMax"] = end.isoformat() if hasattr(end, "isoformat") and not isinstance(end, str) else str(end)
        if private_extended_property is not None:
            params["privateExtendedProperty"] = private_extended_property
        return _calendar_service().events().list(**params).execute().get("items", [])
    data = _google_cli("calendar", "list", "--start", str(start), "--end", str(end),
                       "--max", str(int(max_results)), "--calendar", _calendar_id(calendar_id))
    if not isinstance(data, list):
        raise RuntimeError("unexpected calendar list from google_api")
    return data


def _skill_calendar_get(calendar_id, event_id) -> dict:
    return _calendar_service().events().get(
        calendarId=_calendar_id(calendar_id), eventId=event_id).execute()


def _skill_calendar_create(calendar_id, body) -> dict:
    return _calendar_service().events().insert(
        calendarId=_calendar_id(calendar_id), body=body).execute()


def _skill_calendar_patch(calendar_id, event_id, body) -> dict:
    return _calendar_service().events().patch(
        calendarId=_calendar_id(calendar_id), eventId=event_id, body=body).execute()


def _skill_calendar_delete(calendar_id, event_id) -> dict:
    _calendar_service().events().delete(
        calendarId=_calendar_id(calendar_id), eventId=event_id).execute()
    return {"status": "deleted", "eventId": event_id}


def _skill_calendar_events_full(calendar_id, start, end, max_results) -> list[dict]:
    g = _gapi_module()
    params = {
        "calendarId": _calendar_id(calendar_id),
        "timeMin": g._datetime_with_timezone(start),
        "timeMax": g._datetime_with_timezone(end),
        "maxResults": max_results,
        "singleEvents": True,
        "orderBy": "startTime",
    }
    if g._gws_binary():
        items = (g._run_gws(["calendar", "events", "list"], params=params) or {}).get("items", [])
    else:
        items = g.build_service("calendar", "v3").events().list(**params).execute().get("items", [])
    return [_gcal_normalize(e) for e in items]


# --------------------------------------------------------------------------- public interface

def _provider(name: str | None = None):
    backend = name or phconf.google_backend()
    if backend == "skill":
        return _SkillProvider()
    if backend == "connector":
        return _ConnectorProvider()
    raise ValueError(f"invalid google.backend {backend!r}: expected 'skill' or 'connector'")


class _SkillProvider:
    gmail_search = staticmethod(_skill_gmail_search)
    gmail_get = staticmethod(_skill_gmail_get)
    gmail_labels = staticmethod(_skill_gmail_labels)
    gmail_send = staticmethod(_skill_gmail_send)
    gmail_reply = staticmethod(_skill_gmail_reply)
    gmail_draft = staticmethod(_skill_gmail_draft)
    gmail_modify_labels = staticmethod(_skill_gmail_modify_labels)
    calendar_list = staticmethod(_skill_calendar_list)
    calendar_get = staticmethod(_skill_calendar_get)
    calendar_create = staticmethod(_skill_calendar_create)
    calendar_patch = staticmethod(_skill_calendar_patch)
    calendar_delete = staticmethod(_skill_calendar_delete)
    calendar_events_full = staticmethod(_skill_calendar_events_full)


class _ConnectorProvider:
    gmail_search = staticmethod(_connector_gmail_search)
    gmail_get = staticmethod(_connector_gmail_get)
    gmail_labels = staticmethod(_connector_gmail_labels)
    gmail_send = staticmethod(_connector_gmail_send)
    gmail_reply = staticmethod(_connector_gmail_reply)
    gmail_draft = staticmethod(_connector_gmail_draft)
    gmail_modify_labels = staticmethod(_connector_gmail_modify_labels)
    calendar_list = staticmethod(_connector_events_list)
    calendar_get = staticmethod(_connector_calendar_get)
    calendar_create = staticmethod(_connector_calendar_create)
    calendar_patch = staticmethod(_connector_calendar_patch)
    calendar_delete = staticmethod(_connector_calendar_delete)
    calendar_events_full = staticmethod(
        lambda calendar_id, start, end, max_results=50: [
            _gcal_normalize(e) for e in _connector_events_list(calendar_id, start, end, max_results)
        ])


def gmail_search(query, max_results=20, *, account=None) -> list[dict]:
    return _provider().gmail_search(query, max_results, account=account)


def gmail_get(message_id, *, account=None) -> dict:
    return _provider().gmail_get(message_id, account=account)


def gmail_labels(*, account=None) -> list[dict]:
    return _provider().gmail_labels(account=account)


def gmail_send(recipient, subject, body, *, cc=(), bcc=(), is_html=False) -> dict:
    return _provider().gmail_send(recipient, subject, body, cc=cc, bcc=bcc, is_html=is_html)


def gmail_reply(thread_id, body, *, recipient=None, is_html=False) -> dict:
    return _provider().gmail_reply(thread_id, body, recipient=recipient, is_html=is_html)


def gmail_draft(recipient, subject, body, *, thread_id=None, is_html=False) -> dict:
    return _provider().gmail_draft(recipient, subject, body, thread_id=thread_id, is_html=is_html)


def gmail_modify_labels(message_id, *, add=(), remove=()) -> dict:
    return _provider().gmail_modify_labels(message_id, add=add, remove=remove)


def calendar_list(calendar_id, start=None, end=None, max_results=250, *,
                  private_extended_property=None) -> list[dict]:
    return _provider().calendar_list(calendar_id, start, end, max_results,
                                     private_extended_property=private_extended_property)


def calendar_get(calendar_id, event_id) -> dict:
    return _provider().calendar_get(calendar_id, event_id)


def calendar_create(calendar_id, body) -> dict:
    return _provider().calendar_create(calendar_id, body)


def calendar_patch(calendar_id, event_id, body) -> dict:
    return _provider().calendar_patch(calendar_id, event_id, body)


def calendar_delete(calendar_id, event_id) -> dict:
    return _provider().calendar_delete(calendar_id, event_id)


def calendar_events_full(calendar_id, start, end, max_results=50) -> list[dict]:
    return _provider().calendar_events_full(calendar_id, start, end, max_results)
