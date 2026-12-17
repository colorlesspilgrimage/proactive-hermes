"""Connector-mode integration tests: the whole Google connector flow on one fake connector client.

No network and no Hermes install: a fake ConnectorClient is injected through connector_bridge's client
factory, so the real bridge envelope handling, google_backend translation, runtime scripts and the
google_connector CLI adapter all run together against sanitized fixtures and a small stateful fake
Google Calendar/Gmail store. The fake CREATE_EVENT mirrors the gateway's unsafe defaults (visibility
default, organizer attendee, Meet link) so a missing safe-recipe argument would be visible in read-back.
"""
from __future__ import annotations

import io
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "connectors"
for path in (str(RUNTIME), str(ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

with TemporaryDirectory() as _isolated, patch.dict(os.environ, {"HOME": _isolated,
                                                                 "HERMES_HOME": str(Path(_isolated) / "profiles" / "desk-test")}):
    import cli  # noqa: E402
    import connector_bridge  # noqa: E402
    import ea_calendar_block as calendar  # noqa: E402
    import ea_decide  # noqa: E402
    import ea_lookahead as la  # noqa: E402
    import ea_mail_gate  # noqa: E402
    import ea_resolve  # noqa: E402
    import gcal_full  # noqa: E402
    import google_backend  # noqa: E402
    import google_connector  # noqa: E402
    import jobs  # noqa: E402
    import meeting_prep_gate as prep  # noqa: E402
    import ph_doctor  # noqa: E402
    import phconf  # noqa: E402
    import radar_context  # noqa: E402

try:  # `discover -s tests -t .` imports the package; plain `discover -s tests` does not.
    from .test_desk import OfflineTestCase
except ImportError:
    from test_desk import OfflineTestCase

OWNER = "owner@example.com"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def vendor_payload(name: str):
    return fixture(name)[0]["data"]["data"]


def parse_time(value: str) -> datetime:
    if len(value) == 10:
        return datetime.fromisoformat(value + "T00:00:00+00:00")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def success(payload):
    return [{"data": {"successful": True, "data": payload}, "error": None, "files": [], "data_use": ["no_training"]}]


def failure(error: dict):
    return [{"data": None, "error": error}]


class FakeConnectorClient:
    """One fake Nous Portal connector client for Gmail reads and Google Calendar events."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.events: dict[str, dict] = {}
        self.event_seq = 0
        self.inbox_messages: list[dict] = []
        self.sent_messages: list[dict] = []
        self.search_messages: list[dict] = []
        self.fixture_events_payload: dict | None = None
        self.error: dict | None = None
        self.labels_payload = vendor_payload("gmail_labels.json")
        self.calendars_payload = {"calendars": [], "next_page_token": None}

    # -- helpers for assertions -------------------------------------------------------------------------
    def calls_for(self, tool: str, connector: str | None = None) -> list[dict]:
        return [args for conn, name, args in self.calls if name == tool and (connector is None or conn == connector)]

    def add_event(self, event_id: str, summary: str, start: datetime | dict, end: datetime | dict, **extra) -> dict:
        event = {
            "id": event_id, "summary": summary, "status": "confirmed",
            "start": start if isinstance(start, dict) else {"dateTime": start.isoformat(), "timeZone": "UTC"},
            "end": end if isinstance(end, dict) else {"dateTime": end.isoformat(), "timeZone": "UTC"},
            "organizer": {"email": OWNER, "self": True},
            "creator": {"email": OWNER, "self": True},
        }
        event.update(extra)
        self.events[event_id] = event
        return event

    # -- fake client API --------------------------------------------------------------------------------
    def execute(self, planned):
        plan = planned[0]
        args = dict(plan.arguments or {})
        self.calls.append((plan.connector, plan.tool, args))
        if self.error is not None:
            return failure(dict(self.error))
        if plan.connector == "gmail":
            handler = {
                "GMAIL_LIST_LABELS": self._labels,
                "GMAIL_FETCH_EMAILS": self._fetch_emails,
                "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": self._get_message,
            }.get(plan.tool)
        elif plan.connector == "googlecalendar":
            handler = {
                "GOOGLECALENDAR_LIST_CALENDARS": self._list_calendars,
                "GOOGLECALENDAR_EVENTS_LIST": self._list_events,
                "GOOGLECALENDAR_EVENTS_GET": self._get_event,
                "GOOGLECALENDAR_CREATE_EVENT": self._create_event,
                "GOOGLECALENDAR_PATCH_EVENT": self._patch_event,
                "GOOGLECALENDAR_DELETE_EVENT": self._delete_event,
            }.get(plan.tool)
        else:
            handler = None
        if handler is None:
            raise AssertionError(f"unexpected connector call {plan.connector} {plan.tool}")
        return success(handler(args))

    def _labels(self, args):
        return self.labels_payload

    def _fetch_emails(self, args):
        query = str(args.get("query") or "")
        if "in:inbox" in query:
            rows = self.inbox_messages
        elif "in:sent" in query:
            rows = self.sent_messages
        else:
            rows = self.search_messages
        limit = max(1, int(args.get("max_results") or 1))
        return {"messages": list(rows[:limit]), "resultSizeEstimate": len(rows)}

    def _get_message(self, args):
        return self.gmail_get_payload()

    def gmail_get_payload(self):
        return vendor_payload("gmail_message_by_id_full.json")

    def _list_calendars(self, args):
        return self.calendars_payload

    @staticmethod
    def _start(event: dict) -> datetime:
        start = event.get("start") or {}
        return parse_time(start.get("dateTime") or start.get("date") or "1970-01-01")

    @staticmethod
    def _end(event: dict) -> datetime:
        end = event.get("end") or {}
        return parse_time(end.get("dateTime") or end.get("date") or "9999-12-31")

    def _list_events(self, args):
        if self.fixture_events_payload is not None and args.get("calendarId") == "primary":
            return self.fixture_events_payload
        items = list(self.events.values())
        if not args.get("showDeleted"):
            items = [event for event in items if event.get("status") != "cancelled"]
        props = args.get("privateExtendedProperty")
        if props:
            constraints = [props] if isinstance(props, str) else list(props)
            for constraint in constraints:
                field, _, value = str(constraint).partition("=")
                items = [event for event in items
                         if ((event.get("extendedProperties") or {}).get("private") or {}).get(field) == value]
        if args.get("timeMin"):
            low = parse_time(args["timeMin"])
            items = [event for event in items if self._end(event) > low]
        if args.get("timeMax"):
            high = parse_time(args["timeMax"])
            items = [event for event in items if self._start(event) < high]
        items.sort(key=self._start)
        limit = int(args.get("maxResults") or 250)
        return {"kind": "calendar#events", "summary": "Primary", "timeZone": "UTC", "items": items[:limit]}

    def _get_event(self, args):
        return self.events[args["event_id"]]

    def _create_event(self, args):
        self.event_seq += 1
        event_id = f"evt-{self.event_seq}"
        event = {
            "id": event_id, "summary": args.get("summary", ""),
            "description": args.get("description", ""), "status": "confirmed",
            "visibility": args.get("visibility", "default"),
            "transparency": args.get("transparency", "opaque"),
            "start": {"dateTime": args.get("start_datetime"), "timeZone": args.get("timezone", "UTC")},
            "end": {"dateTime": args.get("end_datetime"), "timeZone": args.get("timezone", "UTC")},
            "organizer": {"email": OWNER, "self": True},
            "creator": {"email": OWNER, "self": True},
        }
        if args.get("location"):
            event["location"] = args["location"]
        if args.get("reminders"):
            event["reminders"] = args["reminders"]
        extended = args.get("extended_properties")
        if isinstance(extended, dict):
            event["extendedProperties"] = {"private": dict(extended.get("private") or {})}
        attendees = [{"email": a} if isinstance(a, str) else dict(a) for a in (args.get("attendees") or [])]
        if not attendees and not args.get("exclude_organizer"):
            attendees = [{"email": OWNER, "self": True, "organizer": True}]
        if attendees:
            event["attendees"] = attendees
        if args.get("create_meeting_room"):
            event["hangoutLink"] = "https://meet.example/unsafe-default"
            event["conferenceData"] = {"conferenceId": "unsafe-default"}
        self.events[event_id] = event
        return {"response_data": event}

    def _patch_event(self, args):
        event = self.events[args["event_id"]]
        for field in ("summary", "description", "location", "status", "visibility", "transparency"):
            if field in args and args[field] is not None:
                event[field] = args[field]
        if args.get("start_time"):
            event["start"] = {"dateTime": args["start_time"], "timeZone": args.get("timezone", "UTC")}
        if args.get("end_time"):
            event["end"] = {"dateTime": args["end_time"], "timeZone": args.get("timezone", "UTC")}
        if "reminders" in args and args["reminders"] is not None:
            event["reminders"] = args["reminders"]
        if "extended_properties" in args:
            event["extendedProperties"] = {
                "private": dict((args["extended_properties"] or {}).get("private") or {})}
        if "attendees" in args:
            event["attendees"] = [{"email": a} if isinstance(a, str) else dict(a) for a in (args["attendees"] or [])]
        return event

    def _delete_event(self, args):
        self.events[args["event_id"]]["status"] = "cancelled"
        return {"response_data": {"status": "success"}}


def gmail_message(msg_id: str, when: datetime, *, sender="Alex <alex@acme.example>", subject="Pricing questions",
                  labels=("INBOX", "UNREAD"), to="me@example.com", body="preview") -> dict:
    return {
        "messageId": msg_id, "threadId": "thread-" + msg_id, "sender": sender, "to": to,
        "subject": subject, "messageTimestamp": when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "labelIds": list(labels), "preview": {"body": body, "subject": subject},
        "messageText": "", "attachmentList": [], "display_url": f"https://mail.example/{msg_id}",
    }


class ConnectorIntegrationCase(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.configure(
            owner={"name": "Alex", "work_emails": ["alex@work.example"], "personal_emails": ["alex@home.example"]},
            timezone="UTC", google={"backend": "connector"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            calendar={"enabled": True, "id": "primary", "blocks_per_day": 3},
            authority={"auto": ["calendar_blocks", "cleanup"]},
            features={"mail_radar": True, "lookahead": True, "meeting_prep": True},
        )
        self.enterContext(patch.object(phconf, "google_api",
                                       side_effect=AssertionError("google_api touched in connector mode")))
        self.enterContext(patch.object(ea_decide, "api_key", return_value=""))
        self.client = FakeConnectorClient()
        connector_bridge.set_client_factory(lambda: self.client)
        self.addCleanup(connector_bridge.reset_client_factory)
        self.enterContext(patch.object(ea_mail_gate, "STATE", self.tmp / "email_cursor.json"))
        self.enterContext(patch.object(calendar, "LOG", self.tmp / "actions_log.jsonl"))
        self.enterContext(patch.object(calendar, "TZ", phconf.tz()))
        self.enterContext(patch.object(calendar, "CAL", "primary"))
        self.enterContext(patch.object(calendar, "DAILY_CAP", 3))

    def run_calendar(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["ea_calendar_block.py", *[str(a) for a in args]]), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = calendar.main()
                code = 0 if code is None else code
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        text = out.getvalue().strip()
        return (json.loads(text.splitlines()[-1]) if text else None), code, err.getvalue()

    def gate(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(ea_mail_gate.main(), 0)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        return json.loads(lines[-1])

    def log_rows(self):
        return self.rows(calendar.LOG)

    def patch_doctor_environment(self):
        for name, value in (("check_gateway", (True, "running")), ("check_bot_chat", (True, "found")),
                            ("check_say_job", (True, "0123456789ab")), ("check_mobile", (True, "phone paired")),
                            ("check_runtime", (True, "ok"))):
            self.enterContext(patch.object(ph_doctor, name, return_value=value))


class SetupDetectionDoctorTests(ConnectorIntegrationCase):
    def test_detection_and_answers_select_connector_backend_and_gmail_gate(self):
        found = cli.detect()
        self.assertIs(found.get("mail.gmail_api"), True)
        self.assertEqual(found.get("google.backend"), "connector")
        self.assertEqual(self.client.calls_for("GMAIL_LIST_LABELS", "gmail"), [{}])
        self.assertEqual(self.client.calls_for("GOOGLECALENDAR_LIST_CALENDARS", "googlecalendar"), [{}])

        cfg = cli.base_config("juan")
        self.assertEqual((cfg["google"]["backend"], cfg["mail"]["gmail_api"]), ("connector", True))
        self.assertEqual(cli.apply_answers(cfg, {"google.backend": "yes"})["google"]["backend"], "connector")
        self.assertEqual(cli.apply_answers(cli.base_config("juan"), {"google.backend": "no"})["google"]["backend"], "skill")
        self.assertEqual(cli.parse_answer("google.backend", "google_backend", "no"), "skill")

        written = cli.apply_answers(cfg, {"owner.name": "Alex", "timezone": "UTC", "mail.gmail_api": "y",
                                           "google.backend": "yes", "mail.himalaya_accounts": "",
                                           "calendar.enabled": "y", "authority.auto": ["calendar_blocks", "cleanup"],
                                           "mobile.enabled": "n", "slack.enabled": "n", "linear.enabled": "n",
                                           "daily_call.enabled": "n"})
        path = cli.write_config(written)
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((saved["google"]["backend"], saved["mail"]["gmail_api"]), ("connector", True))
        self.assertEqual(path, phconf.config_path())
        tools = jobs.tools(saved)
        self.assertIn(str(RUNTIME / "google_connector.py"), tools["MAIL_TOOLS"])
        self.assertIn(str(RUNTIME / "google_connector.py"), tools["CALENDAR_TOOLS"])
        self.assertNotIn("google_api.py", tools["MAIL_TOOLS"] + tools["CALENDAR_TOOLS"])

    def test_doctor_report_connector_mail_green_and_failure_variants(self):
        self.patch_doctor_environment()
        self.client.calendars_payload = vendor_payload("calendar_calendars_list.json")
        rep = ph_doctor.report()
        self.assertTrue(rep["checks"]["mail"]["ok"])
        self.assertEqual(rep["checks"]["mail"]["note"], "Google connector")
        self.assertNotIn("fix", rep["checks"]["mail"])
        self.assertEqual(self.client.calls_for("GMAIL_LIST_LABELS", "gmail"), [{}])
        self.assertEqual(self.client.calls_for("GOOGLECALENDAR_LIST_CALENDARS", "googlecalendar"), [{}])

        # Owner-actionable: reconnect wording, no detail/connect_url/connection_id leak.
        self.client.error = {"code": "CONNECTION_REQUIRED", "message": "SECRET_BODY Connect this app",
                             "family": "product", "connector": "gmail", "hint": "open the link",
                             "status": 409, "request_id": "req-1",
                             "connect_url": "https://portal.example/connect/SECRET_LINK",
                             "connection_id": "connection-secret"}
        rep = ph_doctor.report()
        row = rep["checks"]["mail"]
        self.assertFalse(row["ok"])
        self.assertIn("reconnect Google connector", row["note"])
        self.assertIn("Google connector", row["fix"])
        dumped = json.dumps(rep)
        for leak in ("SECRET_BODY", "SECRET_LINK", "connection-secret", "portal.example"):
            self.assertNotIn(leak, dumped)

        # Gateway/vendor fault: desk fault wording, still no raw detail.
        self.client.error = {"code": "PROVIDER_ERROR", "message": "vendor body SECRET_BODY", "family": "backend",
                             "connector": "gmail", "status": 502, "request_id": "req-2"}
        rep = ph_doctor.report()
        row = rep["checks"]["mail"]
        self.assertFalse(row["ok"])
        self.assertIn("gateway fault", row["note"])
        self.assertIn("desk", row["note"])
        self.assertNotIn("SECRET_BODY", json.dumps(rep))


class MailConnectorFlowTests(ConnectorIntegrationCase):
    def test_mail_gate_connector_scan_wakes_writes_cursor_and_dedupes(self):
        now = datetime.now(timezone.utc)
        self.client.inbox_messages = [
            gmail_message("m-new-1", now - timedelta(minutes=5), subject="Pricing questions"),
            gmail_message("m-noise", now - timedelta(minutes=7), sender="News <newsletter@shop.example>",
                          subject="Weekly digest sale"),
        ]
        out = self.gate()
        self.assertIs(out["wakeAgent"], True)
        messages = out["context"]["messages"]
        self.assertEqual([(m["account"], m["folder"], m["id"]) for m in messages], [("gmail", "INBOX", "m-new-1")])
        self.assertEqual(messages[0]["from"], "alex@acme.example")
        calls = self.client.calls_for("GMAIL_FETCH_EMAILS", "gmail")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["query"].startswith("in:inbox after:"))
        # The gateway page cap is 500; the backend pages up to the gate's 600-message scan limit.
        self.assertEqual(calls[0]["max_results"], min(ea_mail_gate.GMAIL_MAX_FETCH, 500))
        self.assertIs(calls[0]["verbose"], False)
        self.assertIs(calls[0]["include_payload"], False)

        cursor = self.read_json(self.tmp / "email_cursor.json")
        self.assertTrue(cursor["checked_at"])
        gmail = cursor["accounts"]["gmail"]
        self.assertTrue(gmail["last_seen"])
        inbox = gmail["folders"]["INBOX"]
        self.assertIn("m-new-1", inbox["seen_ids"])
        self.assertIn("m-noise", inbox["seen_ids"])
        self.assertTrue(inbox["floor_ts"])
        self.assertEqual([r["id"] for r in cursor["recent"]], ["gmail:INBOX:m-new-1"])

        # Second run: same mail is deduped, no wake and no duplicate recent entry.
        second = self.gate()
        self.assertEqual(second, {"wakeAgent": False})
        cursor2 = self.read_json(self.tmp / "email_cursor.json")
        self.assertEqual([r["id"] for r in cursor2["recent"]], ["gmail:INBOX:m-new-1"])
        self.assertEqual(len(cursor2["accounts"]["gmail"]["folders"]["INBOX"]["seen_ids"]),
                         len(inbox["seen_ids"]))
        # Read-only: the gate never modifies labels or sends mail.
        tools_used = {tool for _connector, tool, _args in self.client.calls}
        self.assertTrue(tools_used <= {"GMAIL_FETCH_EMAILS", "GMAIL_LIST_LABELS", "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"})

    def test_radar_context_sent_check_through_connector(self):
        now = datetime.now(timezone.utc)
        sent_at = now - timedelta(minutes=30)
        self.client.sent_messages = [
            gmail_message("s-1", sent_at, sender="Me <me@example.com>", subject="Re: Pricing questions",
                          labels=("SENT",), to="alex@acme.example"),
        ]
        message = {"account": "gmail", "folder": "INBOX", "id": "m-new-1",
                   "date": (now - timedelta(minutes=60)).isoformat(timespec="minutes"),
                   "from": "alex@acme.example", "subject": "Pricing questions"}
        rows = radar_context.enrich([message], search=lambda *a, **kw: {"ledger": []})
        self.assertEqual(rows[0]["sent"], "answered")
        self.assertEqual(rows[0]["sent_at"], self.client.sent_messages[0]["messageTimestamp"])
        calls = self.client.calls_for("GMAIL_FETCH_EMAILS", "gmail")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["query"], radar_context.GMAIL_SENT_QUERY)
        self.assertEqual(calls[0]["max_results"], radar_context.SENT_SCAN)
        self.assertIs(calls[0]["verbose"], False)

    def test_resolve_search_gmail_sent_label_and_already_done(self):
        self.configure(
            owner={"name": "Me", "work_emails": ["me@acme.example"], "personal_emails": []},
            timezone="UTC", google={"backend": "connector"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            authority={"auto": ["calendar_blocks", "cleanup"]},
        )
        rows = [
            gmail_message("1a0000000000000a", datetime(2025, 2, 12, 20, 52, tzinfo=timezone.utc),
                          sender="Alex <alex@acme.example>", to="me@acme.example",
                          subject="Re: Backup Review", labels=("INBOX",)),
            gmail_message("1a0000000000000b", datetime(2025, 2, 9, 18, 37, tzinfo=timezone.utc),
                          sender="Me <me@acme.example>", to="alex@acme.example",
                          subject="Re: Backup Review", labels=("SENT",)),
            gmail_message("1a0000000000000c", datetime(2025, 2, 13, 10, 0, tzinfo=timezone.utc),
                          sender="Me <me@acme.example>", to="alex@acme.example",
                          subject="Re: Backup Review", labels=("SENT",)),
        ]
        self.client.search_messages = rows
        result = ea_resolve.search_gmail("alex@acme.example", "Alex", since="2025-02-10T00:00:00Z")
        calls = self.client.calls_for("GMAIL_FETCH_EMAILS", "gmail")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["query"], "(from:alex@acme.example OR to:alex@acme.example) newer_than:21d")
        self.assertEqual(calls[0]["max_results"], 8)
        self.assertIs(calls[0]["verbose"], False)
        directions = {row["id"]: row["direction"] for row in result["mail"]}
        self.assertEqual(directions["1a0000000000000a"], "inbound")
        self.assertEqual(directions["1a0000000000000b"], "outbound")   # SENT label id recognized
        self.assertEqual(directions["1a0000000000000c"], "outbound")
        self.assertEqual(result["already_done"]["id"], "1a0000000000000c")
        self.assertEqual(result["gaps"], [])


class LookaheadConnectorFlowTests(ConnectorIntegrationCase):
    NOW = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)

    def test_lookahead_connector_cli_parses_rows_and_keeps_gmail_source_ids(self):
        self.configure(
            owner={"name": "Alex", "work_emails": ["alex@acme.example"], "personal_emails": []},
            timezone="UTC", google={"backend": "connector"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            calendar={"enabled": True, "id": "primary", "blocks_per_day": 3},
            authority={"auto": ["calendar_blocks", "cleanup"]},
            features={"lookahead": True},
        )
        self.client.add_event("ev1", "Card night",
                              datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc),
                              datetime(2026, 11, 28, 21, 0, tzinfo=timezone.utc),
                              location="Game Shop 3", description="")
        self.client.search_messages = [
            gmail_message("m1", datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc),
                          sender="Rail <noreply@vr.fi>", to="alex@acme.example",
                          subject="Your tickets 27.11. Berlin \u2013 Hamburg (23:10 - 1:10)",
                          labels=("INBOX",), body="snippet"),
        ]
        cli_calls = []

        def fake_run(cmd, **kwargs):
            cli_calls.append(cmd)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = google_connector.main([str(arg) for arg in cmd[2:]])
            return subprocess.CompletedProcess(cmd, code, out.getvalue(), err.getvalue())

        with patch.object(la.subprocess, "run", side_effect=fake_run):
            cal_rows = la.fetch_calendar(self.NOW, None)
            mail_rows = la.fetch_mail(None)
        self.assertEqual([cmd[1] for cmd in cli_calls], [str(RUNTIME / "google_connector.py")] * 2)
        self.assertEqual([cmd[2:4] for cmd in cli_calls], [["calendar", "list"], ["gmail", "search"]])
        items = la.calendar_items(cal_rows, self.NOW)
        self.assertEqual(items[0]["key"], "la:cal:ev1")
        self.assertEqual(items[0]["start"], datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc))
        mail_items = la.mail_items(mail_rows, self.NOW)
        self.assertEqual(mail_items[0]["sources"], ["gmail:alex@acme.example:m1"])
        self.assertEqual(mail_items[0]["type"], "train")
        search = self.client.calls_for("GMAIL_FETCH_EMAILS", "gmail")[0]
        self.assertEqual(search["max_results"], 25)
        self.assertEqual(search["query"], la.mail_query())
        self.assertIs(search["verbose"], False)
        events = self.client.calls_for("GOOGLECALENDAR_EVENTS_LIST", "googlecalendar")[0]
        self.assertEqual(events["calendarId"], "primary")
        self.assertEqual(events["maxResults"], 250)
        self.assertIs(events["singleEvents"], True)
        self.assertEqual(events["orderBy"], "startTime")
        self.assertIn("timeMin", events)
        self.assertIn("timeMax", events)


class CalendarConnectorFlowTests(ConnectorIntegrationCase):
    def future(self):
        start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
        return start, start + timedelta(minutes=30)

    def test_create_read_back_mine_and_delete_own_block(self):
        start, end = self.future()
        result, code, err = self.run_calendar(
            "create", "--key", "ea:smoke-int", "--title", "Proactive Hermes smoke block",
            "--start", start.isoformat(), "--end", end.isoformat(), "--alert", "5",
            "--notes", "deep work")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((result["status"], result["key"], result["title"], result["visibility"]),
                         ("created", "ea:smoke-int", "Proactive Hermes smoke block", "private"))
        self.assertTrue(result["id"])
        create_args = self.client.calls_for("GOOGLECALENDAR_CREATE_EVENT", "googlecalendar")
        self.assertEqual(len(create_args), 1)
        args = create_args[0]
        self.assertEqual(args["calendar_id"], "primary")
        self.assertEqual(args["visibility"], "private")
        self.assertEqual(args["transparency"], "opaque")
        self.assertEqual(args["send_updates"], "none")
        self.assertIs(args["create_meeting_room"], False)
        self.assertIs(args["exclude_organizer"], True)
        self.assertNotIn("attendees", args)
        self.assertNotIn("conference_data", args)
        self.assertNotIn("conferenceData", args)
        self.assertEqual(args["reminders"], {"useDefault": False,
                                             "overrides": [{"method": "popup", "minutes": 5}]})
        self.assertEqual(args["extended_properties"]["private"],
                         {"proactive_hermes_key": "ea:smoke-int", "created_by": "proactive-hermes"})
        self.assertTrue(args["description"].endswith("Set by Proactive Hermes."))
        gets = self.client.calls_for("GOOGLECALENDAR_EVENTS_GET", "googlecalendar")
        self.assertEqual([call["event_id"] for call in gets], [result["id"]])

        # gcal_full read-back: normalized fields show no attendees/Meet link for the block.
        rows = gcal_full.events(start.isoformat(), end.isoformat(), "primary", 10)
        block = next(row for row in rows if row["id"] == result["id"])
        self.assertEqual((block["summary"], block["attendees"], block["hangoutLink"]),
                         ("Proactive Hermes smoke block", [], ""))
        raw = self.client.events[result["id"]]
        self.assertEqual(raw["visibility"], "private")
        self.assertNotIn("attendees", raw)
        self.assertNotIn("hangoutLink", raw)
        self.assertNotIn("conferenceData", raw)

        # A foreign event on the same window is never listed as ours.
        self.client.add_event("foreign", "Not ours", start, end,
                              extendedProperties={"private": {"proactive_hermes_key": "ea:foreign",
                                                              "created_by": "someone-else"}})
        mine, mine_code, _ = self.run_calendar("mine", "--days", "2")
        self.assertEqual((mine_code, mine["status"]), (0, "ok"))
        self.assertEqual([(b["key"], b["id"], b["title"], b["visibility"]) for b in mine["blocks"]],
                         [("ea:smoke-int", result["id"], "Proactive Hermes smoke block", "private")])
        list_args = self.client.calls_for("GOOGLECALENDAR_EVENTS_LIST", "googlecalendar")[-1]
        self.assertEqual(list_args["privateExtendedProperty"], "created_by=proactive-hermes")
        self.assertIn("timeMin", list_args)
        self.assertIn("timeMax", list_args)

        deleted, del_code, _ = self.run_calendar("delete", "--key", "ea:smoke-int")
        self.assertEqual((del_code, deleted), (0, {"status": "deleted", "key": "ea:smoke-int", "id": result["id"]}))
        self.assertEqual(self.client.calls_for("GOOGLECALENDAR_DELETE_EVENT", "googlecalendar"),
                         [{"calendar_id": "primary", "event_id": result["id"], "send_updates": "none"}])
        self.assertEqual(self.client.events[result["id"]]["status"], "cancelled")
        after, after_code, _ = self.run_calendar("mine", "--days", "2")
        self.assertEqual((after_code, after["blocks"]), (0, []))
        again, again_code, _ = self.run_calendar("delete", "--key", "ea:smoke-int")
        self.assertEqual((again_code, again), (0, {"status": "not_found", "key": "ea:smoke-int"}))
        self.assertEqual(len(self.client.calls_for("GOOGLECALENDAR_DELETE_EVENT", "googlecalendar")), 1)

    def test_alert_uses_popup_zero_transparent_and_safe_recipe(self):
        at = datetime.now(timezone.utc) + timedelta(hours=2)
        result, code, _ = self.run_calendar(
            "alert", "--key", "ea:alert:int", "--title", "Leave", "--at", at.isoformat(),
            "--notes", "bring keys")
        self.assertEqual((code, result["status"], result["visibility"]), (0, "created", "private"))
        self.assertEqual(result["reminders"], {"useDefault": False,
                                               "overrides": [{"method": "popup", "minutes": 0}]})
        args = self.client.calls_for("GOOGLECALENDAR_CREATE_EVENT", "googlecalendar")[0]
        self.assertEqual((args["visibility"], args["transparency"], args["send_updates"]),
                         ("private", "transparent", "none"))
        self.assertIs(args["create_meeting_room"], False)
        self.assertIs(args["exclude_organizer"], True)
        self.assertNotIn("attendees", args)
        self.assertEqual(args["extended_properties"]["private"]["kind"], "alert")
        self.assertEqual(args["reminders"], {"useDefault": False,
                                             "overrides": [{"method": "popup", "minutes": 0}]})

    def test_authority_refusals_exit_5_before_any_backend_call(self):
        self.configure(
            owner={"name": "Alex"}, timezone="UTC", google={"backend": "connector"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            calendar={"enabled": True, "id": "primary"},
            authority={"ask_first": ["calendar_blocks", "cleanup"]},
        )
        start, end = self.future()
        for argv in (
            ("create", "--key", "ea:denied", "--title", "Focus", "--start", start.isoformat(),
             "--end", end.isoformat()),
            ("alert", "--key", "ea:alert:denied", "--title", "T", "--at", start.isoformat()),
            ("delete", "--key", "ea:denied"),
        ):
            with self.subTest(command=argv[0]):
                result, code, _ = self.run_calendar(*argv)
                self.assertEqual((code, result["status"]), (5, "not_allowed"))
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.client.events, {})
        self.assertTrue(self.log_rows())
        self.assertTrue(all(r["kind"] == "calendar_not_allowed" for r in self.log_rows()))

    def test_daily_cap_refuses_before_create_and_force_bypasses(self):
        self.enterContext(patch.object(calendar, "DAILY_CAP", 2))
        today = datetime.now(phconf.tz()).date().isoformat()
        entries = [
            {"at": f"{today}T08:00:00+00:00", "kind": "calendar_block", "status": "created", "key": "ea:a"},
            {"at": f"{today}T09:00:00+00:00", "kind": "calendar_block", "status": "created", "key": "ea:b"},
            {"at": f"{today}T10:00:00+00:00", "kind": "calendar_block", "status": "updated", "key": "ea:c"},
            {"at": f"{today}T11:00:00+00:00", "kind": "calendar_alert", "status": "created", "key": "ea:alert:x"},
        ]
        calendar.LOG.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
        start, end = self.future()
        result, code, _ = self.run_calendar("create", "--key", "ea:new", "--title", "New",
                                            "--start", start.isoformat(), "--end", end.isoformat())
        self.assertEqual((code, result), (3, {"status": "refused", "reason": "daily cap 2 new blocks reached"}))
        self.assertEqual(self.client.calls_for("GOOGLECALENDAR_CREATE_EVENT", "googlecalendar"), [])
        forced, forced_code, _ = self.run_calendar("create", "--key", "ea:new", "--title", "New",
                                                   "--start", start.isoformat(), "--end", end.isoformat(), "--force")
        self.assertEqual((forced_code, forced["status"]), (0, "created"))
        self.assertEqual(len(self.client.calls_for("GOOGLECALENDAR_CREATE_EVENT", "googlecalendar")), 1)


class GcalFullMeetingPrepTests(ConnectorIntegrationCase):
    def test_gcal_full_fixture_fields_and_meeting_prep_candidate(self):
        self.client.fixture_events_payload = vendor_payload("calendar_events_list.json")
        rows = gcal_full.events("2026-12-15T00:00:00Z", "2026-12-20T00:00:00Z", "primary", 5)
        expected = [gcal_full.normalize(item) for item in self.client.fixture_events_payload["items"]]
        self.assertEqual(rows, expected)
        self.assertEqual(set(rows[0]), {
            "id", "summary", "start", "end", "all_day", "status", "location", "description",
            "organizer", "creator", "attendees", "hangoutLink", "recurring", "htmlLink"})
        args = self.client.calls_for("GOOGLECALENDAR_EVENTS_LIST", "googlecalendar")[0]
        self.assertEqual((args["calendarId"], args["maxResults"]), ("primary", 5))
        self.assertIs(args["singleEvents"], True)
        self.assertEqual(args["orderBy"], "startTime")
        with_meet = next(row for row in rows if row["hangoutLink"])
        candidate = prep.candidate(with_meet)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["link"], with_meet["hangoutLink"])
        self.assertEqual(candidate["organizer"], "user@example.com")
        self.assertTrue(candidate["attendees"])
        self.assertTrue(all(set(attendee) == {"email", "email_ok", "name", "response"}
                            for attendee in candidate["attendees"]))

    def test_meeting_prep_gate_scans_connector_calendar(self):
        self.configure(
            owner={"name": "Alex", "work_emails": ["alex@work.example"], "personal_emails": []},
            timezone="UTC", google={"backend": "connector"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            calendar={"enabled": True, "id": "primary", "blocks_per_day": 3},
            authority={"auto": ["calendar_blocks", "cleanup"]},
            features={"meeting_prep": True},
        )
        now = datetime(2030, 4, 1, 10, 0, tzinfo=timezone.utc)
        start = now + timedelta(minutes=30)
        end = start + timedelta(minutes=30)
        self.client.add_event(
            "meeting-1", "Client sync", start, end,
            organizer={"email": "alex@work.example", "self": True},
            attendees=[{"email": "guest@client.example", "displayName": "Guest", "responseStatus": "accepted"},
                       {"email": "alex@work.example", "self": True, "responseStatus": "accepted"}],
            hangoutLink="https://meet.example/room",
            description="Agenda: budget",
        )
        out = prep.scan(now)
        self.assertIs(out["wakeAgent"], True)
        offered = out["context"]["meetings"]
        self.assertEqual(len(offered), 1)
        meeting = offered[0]
        self.assertEqual((meeting["title"], meeting["item_key"], meeting["organizer"]),
                         ("Client sync", "prep:meeting-1:2030-04-01", "alex@work.example"))
        self.assertEqual(meeting["link"], "https://meet.example/room")
        self.assertEqual(meeting["external"], ["client.example"])
        self.assertEqual([a["email"] for a in meeting["attendees"]], ["guest@client.example"])
        self.assertTrue(all(a["email_ok"] for a in meeting["attendees"]))
        args = self.client.calls_for("GOOGLECALENDAR_EVENTS_LIST", "googlecalendar")[0]
        self.assertEqual(args["calendarId"], "primary")
        self.assertEqual(parse_time(args["timeMin"]), now + timedelta(minutes=15))
        self.assertEqual(parse_time(args["timeMax"]), now + timedelta(minutes=75))
        done = prep.done(meeting["key"], "quiet")
        self.assertEqual((done["status"], done["outcome"]), ("ok", "quiet"))


class HealthConnectorFlowTests(ConnectorIntegrationCase):
    def setUp(self):
        super().setUp()
        self.clock = datetime(2030, 4, 1, 12, 0, tzinfo=timezone.utc)
        spec = importlib.util.spec_from_file_location("test_m5_connector_health", RUNTIME / "ea_health.py")
        self.health = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.health)
        self.enterContext(patch.object(self.health, "now", return_value=self.clock))

    def cursor(self, *, gmail_hours=1, checked=True):
        accounts = {"gmail": {"last_seen": (self.clock - timedelta(hours=gmail_hours)).isoformat(),
                              "folders": {"INBOX": {"floor_ts": "2030-03-31T00:00:00+00:00", "seen_ids": []}}}}
        data = {"accounts": accounts}
        if checked:
            data["checked_at"] = self.clock.isoformat()
        (self.tmp / "email_cursor.json").write_text(json.dumps(data), encoding="utf-8")

    def test_check_google_wording_maps_owner_and_desk_faults(self):
        self.configure(
            owner={"name": "Alex"}, timezone="UTC", google={"backend": "connector"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            calendar={"enabled": True, "id": "primary", "blocks_per_day": 3},
            authority={"auto": ["calendar_blocks", "cleanup"]},
        )
        cases = (
            ({"status": "error", "error_kind": "owner_actionable", "error": "CONNECTION_REQUIRED"},
             ("owner", "Alex, reconnect the Google connector so I can read and block time on your calendar.")),
            ({"status": "error", "error_kind": "desk_fault", "error": "PROVIDER_TIMEOUT"},
             ("desk", "Google calendar read failing")),
            ({"status": "error", "error_kind": "plugin_fault", "error": "TOOL_NOT_FOUND"},
             ("desk", "Google calendar read failing")),
            ({"status": "ok", "blocks": []}, None),
        )
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.health.faults.clear()
                with patch.object(self.health.subprocess, "run") as run:
                    run.return_value.stdout = json.dumps(payload)
                    self.health.check_google()
                if expected is None:
                    self.assertEqual(self.health.faults, {})
                else:
                    self.assertEqual(list(self.health.faults.values()), [expected])
                cmd = run.call_args.args[0]
                self.assertEqual(cmd[1:], [str(phconf.scripts_dir() / "ea_calendar_block.py"), "mine", "--days", "1"])

        # Skill-backend wording stays unchanged for an auth error without error_kind.
        self.configure(
            owner={"name": "Alex"}, timezone="UTC", google={"backend": "skill"},
            calendar={"enabled": True, "id": "primary"},
            authority={"auto": ["calendar_blocks", "cleanup"]},
        )
        self.health.faults.clear()
        with patch.object(self.health.subprocess, "run") as run:
            run.return_value.stdout = json.dumps({"status": "error", "error": "invalid_grant"})
            self.health.check_google()
        self.assertEqual(list(self.health.faults.values()),
                         [("owner", "Alex, reconnect Google so I can read and block time on your calendar.")])

    def test_cursor_accounts_include_connector_gmail_and_label_named(self):
        self.configure(
            owner={"name": "Alex"}, timezone="UTC", google={"backend": "connector"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            calendar={"enabled": True, "id": "primary", "blocks_per_day": 3},
            authority={"auto": ["calendar_blocks", "cleanup"]},
        )
        self.cursor(gmail_hours=4)
        self.health.check_cursor_accounts()
        self.assertEqual(list(self.health.faults.values()),
                         [("desk", "mail radar has not read gmail account for 3h")])
        self.assertNotIn("@", json.dumps(self.health.faults))

        self.health.faults.clear()
        self.cursor(gmail_hours=1)
        self.health.check_cursor_accounts()
        self.assertEqual(self.health.faults, {})

        # A cursor without checked_at is left to check_cursor, and the connector account is skipped when off.
        self.health.faults.clear()
        self.cursor(gmail_hours=4, checked=False)
        self.health.check_cursor_accounts()
        self.assertEqual(self.health.faults, {})
        self.configure(
            owner={"name": "Alex"}, timezone="UTC", google={"backend": "skill"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            calendar={"enabled": True, "id": "primary"},
            authority={"auto": ["calendar_blocks", "cleanup"]},
        )
        self.health.faults.clear()
        self.cursor(gmail_hours=4)
        self.health.check_cursor_accounts()
        self.assertEqual(self.health.faults, {})


if __name__ == "__main__":
    unittest.main()
