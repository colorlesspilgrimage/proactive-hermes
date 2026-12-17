"""Hermetic connector-backend tests for calendar blocks/alerts (ea_calendar_block.py) and gcal_full.py.

No network and no google_api.py: a fake connector bridge stands in for the Nous Portal gateway and answers
GOOGLECALENDAR_EVENTS_LIST / EVENTS_GET / CREATE_EVENT / PATCH_EVENT / DELETE_EVENT with Google-API-shaped
payloads, so google_backend's real translation and the scripts' read-back/ownership logic are exercised.
"""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

try:  # `discover -s tests -t .` imports the package; plain `discover -s tests` does not.
    from .test_desk import OfflineTestCase, phconf
except ImportError:
    from test_desk import OfflineTestCase, phconf

RUNTIME = Path(__file__).resolve().parents[1] / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))
import connector_bridge  # noqa: E402
import ea_calendar_block as calendar  # noqa: E402
import gcal_full  # noqa: E402
import google_backend  # noqa: E402
import meeting_prep_gate as prep  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "connectors"
OWNER = "owner@example.com"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def vendor_payload(name: str):
    return fixture(name)[0]["data"]["data"]


def parse_time(value: str) -> datetime:
    if len(value) == 10:
        return datetime.fromisoformat(value + "T00:00:00+00:00")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class FakeCalendarBridge:
    """Minimal connector gateway for googlecalendar event actions (Google-API-shaped payloads)."""

    def __init__(self):
        self.events: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.created = 0

    def add_event(self, event_id: str, summary: str, start_time: datetime, end_time: datetime, **extra) -> dict:
        event = {
            "id": event_id, "summary": summary, "status": "confirmed",
            "start": {"dateTime": start_time.isoformat(), "timeZone": "UTC"},
            "end": {"dateTime": end_time.isoformat(), "timeZone": "UTC"},
            "organizer": {"email": OWNER, "self": True},
            "creator": {"email": OWNER, "self": True},
        }
        event.update(extra)
        self.events[event_id] = event
        return event

    def calls_for(self, tool: str) -> list[dict]:
        return [args for _connector, name, args in self.calls if name == tool]

    def __call__(self, connector: str, tool: str, arguments=None):
        args = dict(arguments or {})
        self.calls.append((connector, tool, args))
        if connector != "googlecalendar":
            raise AssertionError(f"unexpected connector {connector}")
        handler = {
            "GOOGLECALENDAR_EVENTS_LIST": self._list,
            "GOOGLECALENDAR_EVENTS_GET": self._get,
            "GOOGLECALENDAR_CREATE_EVENT": self._create,
            "GOOGLECALENDAR_PATCH_EVENT": self._patch,
            "GOOGLECALENDAR_DELETE_EVENT": self._delete,
        }.get(tool)
        if handler is None:
            raise AssertionError(f"unexpected googlecalendar tool {tool}")
        return handler(args)

    def _list(self, args: dict) -> dict:
        items = list(self.events.values())
        if not args.get("showDeleted"):
            items = [e for e in items if e.get("status") != "cancelled"]
        props = args.get("privateExtendedProperty")
        if props:
            constraints = [props] if isinstance(props, str) else list(props)
            for constraint in constraints:
                field, _, value = str(constraint).partition("=")
                items = [e for e in items
                         if ((e.get("extendedProperties") or {}).get("private") or {}).get(field) == value]
        if args.get("timeMin"):
            low = parse_time(args["timeMin"])
            items = [e for e in items if self._end(e) > low]
        if args.get("timeMax"):
            high = parse_time(args["timeMax"])
            items = [e for e in items if self._start(e) < high]
        return {"kind": "calendar#events", "items": items}

    @staticmethod
    def _start(event: dict) -> datetime:
        start = event.get("start") or {}
        return parse_time(start.get("dateTime") or start.get("date") or "1970-01-01")

    @staticmethod
    def _end(event: dict) -> datetime:
        end = event.get("end") or {}
        return parse_time(end.get("dateTime") or end.get("date") or "9999-12-31")

    def _get(self, args: dict) -> dict:
        return self.events[args["event_id"]]

    def _create(self, args: dict) -> dict:
        self.created += 1
        event_id = f"evt-{self.created}"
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
        if args.get("reminders"):
            event["reminders"] = args["reminders"]
        extended = args.get("extended_properties")
        if isinstance(extended, dict):
            event["extendedProperties"] = {"private": dict(extended.get("private") or {})}
        if args.get("attendees"):
            event["attendees"] = [{"email": a} if isinstance(a, str) else dict(a) for a in args["attendees"]]
        self.events[event_id] = event
        return {"response_data": event}

    def _patch(self, args: dict) -> dict:
        event = self.events[args["event_id"]]
        for field in ("summary", "description", "location", "status", "visibility", "transparency"):
            if field in args:
                event[field] = args[field]
        if args.get("start_time"):
            event["start"] = {"dateTime": args["start_time"]}
            if args.get("timezone"):
                event["start"]["timeZone"] = args["timezone"]
        if args.get("end_time"):
            event["end"] = {"dateTime": args["end_time"]}
            if args.get("timezone"):
                event["end"]["timeZone"] = args["timezone"]
        if "reminders" in args:
            event["reminders"] = args["reminders"]
        if "extended_properties" in args:
            event["extendedProperties"] = {
                "private": dict((args["extended_properties"] or {}).get("private") or {})}
        if "attendees" in args:
            event["attendees"] = [{"email": a} if isinstance(a, str) else dict(a) for a in args["attendees"]]
        return event

    def _delete(self, args: dict) -> dict:
        self.events[args["event_id"]]["status"] = "cancelled"
        return {"response_data": {"status": "success"}}


class ConnectorCase(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.configure(calendar={"enabled": True, "id": "primary", "blocks_per_day": 3},
                       google={"backend": "connector"}, timezone="UTC",
                       authority={"auto": ["calendar_blocks", "cleanup"]})
        self.enterContext(patch.object(calendar, "LOG", self.tmp / "actions_log.jsonl"))
        self.enterContext(patch.object(calendar, "TZ", phconf.tz()))
        self.enterContext(patch.object(calendar, "CAL", "primary"))
        self.enterContext(patch.object(calendar, "DAILY_CAP", 3))
        # Connector mode must never fall back to or touch the skill's google_api.py/OAuth path.
        self.enterContext(patch.object(phconf, "google_api", side_effect=AssertionError("google_api touched")))
        self.bridge = FakeCalendarBridge()
        self.enterContext(patch.object(google_backend.connector_bridge, "call_connector", new=self.bridge))

    def run_cli(self, *args):
        output, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["ea_calendar_block.py", *[str(a) for a in args]]), \
                redirect_stdout(output), redirect_stderr(err):
            try:
                code = calendar.main()
                code = 0 if code is None else code
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        text = output.getvalue().strip()
        return (json.loads(text.splitlines()[-1]) if text else None), code, err.getvalue()

    def create_args(self, *extra, key="ea:focus", title="Focus", start=None, end=None):
        start = start or datetime(2030, 4, 2, 9, tzinfo=timezone.utc)
        end = end or start + timedelta(minutes=30)
        return ("create", "--key", key, "--title", title, "--start", start.isoformat(),
                "--end", end.isoformat(), *extra)

    def log_rows(self):
        return self.rows(calendar.LOG)


class ConnectorBlockTests(ConnectorCase):
    def test_create_block_safe_recipe_and_read_back_verified(self):
        start = datetime(2030, 4, 2, 9, tzinfo=timezone.utc)
        result, code, err = self.run_cli(*self.create_args("--notes", "deep work", "--alert", "10",
                                                           start=start))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(result["status"], "created")
        self.assertEqual((result["key"], result["title"], result["visibility"]), ("ea:focus", "Focus", "private"))
        self.assertEqual(result["calendar"], OWNER)
        self.assertTrue(result["id"])
        self.assertEqual(result["start"], start.isoformat())

        list_calls = self.bridge.calls_for("GOOGLECALENDAR_EVENTS_LIST")
        self.assertEqual(list_calls[0]["privateExtendedProperty"], "proactive_hermes_key=ea:focus")
        self.assertNotIn("timeMin", list_calls[0])
        self.assertNotIn("timeMax", list_calls[0])

        create_args = self.bridge.calls_for("GOOGLECALENDAR_CREATE_EVENT")
        self.assertEqual(len(create_args), 1)
        args = create_args[0]
        self.assertEqual(args["visibility"], "private")
        self.assertEqual(args["transparency"], "opaque")
        self.assertEqual(args["send_updates"], "none")
        self.assertIs(args["create_meeting_room"], False)
        self.assertIs(args["exclude_organizer"], True)
        self.assertNotIn("attendees", args)
        self.assertNotIn("conference_data", args)
        self.assertNotIn("conferenceData", args)
        self.assertIn("deep work", args["description"])
        self.assertTrue(args["description"].endswith("Set by Proactive Hermes."))
        self.assertEqual(args["reminders"], {"useDefault": False,
                                             "overrides": [{"method": "popup", "minutes": 10}]})
        self.assertEqual(args["extended_properties"], {
            "private": {"proactive_hermes_key": "ea:focus", "created_by": "proactive-hermes"}})

        gets = self.bridge.calls_for("GOOGLECALENDAR_EVENTS_GET")
        self.assertEqual([g["event_id"] for g in gets], [result["id"]])   # read-back, not trust
        rows = self.log_rows()
        self.assertEqual((rows[-1]["kind"], rows[-1]["status"], rows[-1]["key"]),
                         ("calendar_block", "created", "ea:focus"))

    def test_create_is_idempotent_by_key_using_patch(self):
        start = datetime(2030, 4, 2, 9, tzinfo=timezone.utc)
        end = start + timedelta(minutes=30)
        self.bridge.add_event("e-existing", "Old title", start, end, visibility="private",
                              transparency="opaque", extendedProperties={"private": {
                                  "proactive_hermes_key": "ea:focus", "created_by": "proactive-hermes"}})
        result, code, _ = self.run_cli(*self.create_args(title="Renamed", start=start, end=end))
        self.assertEqual((code, result["status"], result["id"]), (0, "updated", "e-existing"))
        self.assertEqual(self.bridge.calls_for("GOOGLECALENDAR_CREATE_EVENT"), [])
        patches = self.bridge.calls_for("GOOGLECALENDAR_PATCH_EVENT")
        self.assertEqual(len(patches), 1)
        args = patches[0]
        self.assertEqual(args["event_id"], "e-existing")
        self.assertEqual(args["summary"], "Renamed")
        self.assertEqual(args["visibility"], "private")
        self.assertEqual(args["transparency"], "opaque")
        self.assertEqual(args["send_updates"], "none")
        self.assertNotIn("attendees", args)
        self.assertNotIn("conference_data", args)
        self.assertEqual(args["extended_properties"], {
            "private": {"proactive_hermes_key": "ea:focus", "created_by": "proactive-hermes"}})
        self.assertEqual(args["reminders"], {"useDefault": False,
                                             "overrides": [{"method": "popup", "minutes": 5}]})
        self.assertEqual(self.bridge.events["e-existing"]["summary"], "Renamed")
        self.assertEqual(self.log_rows()[-1]["status"], "updated")

    def test_alert_has_popup_at_zero_and_transparent_and_updates_by_key(self):
        at = datetime(2030, 4, 2, 15, 40, tzinfo=timezone.utc)
        result, code, _ = self.run_cli("alert", "--key", "ea:alert:x", "--title", "Leave", "--at", at.isoformat(),
                                       "--notes", "bring keys")
        self.assertEqual((code, result["status"], result["visibility"]), (0, "created", "private"))
        self.assertEqual(result["reminders"], {"useDefault": False,
                                               "overrides": [{"method": "popup", "minutes": 0}]})
        args = self.bridge.calls_for("GOOGLECALENDAR_CREATE_EVENT")[0]
        self.assertEqual(args["visibility"], "private")
        self.assertEqual(args["transparency"], "transparent")
        self.assertEqual(args["send_updates"], "none")
        self.assertIs(args["create_meeting_room"], False)
        self.assertIs(args["exclude_organizer"], True)
        self.assertNotIn("attendees", args)
        self.assertNotIn("conference_data", args)
        self.assertEqual(args["reminders"], {"useDefault": False,
                                             "overrides": [{"method": "popup", "minutes": 0}]})
        self.assertEqual(args["extended_properties"]["private"], {
            "proactive_hermes_key": "ea:alert:x", "created_by": "proactive-hermes", "kind": "alert"})
        self.assertTrue(args["description"].endswith("Alert set by Proactive Hermes."))

        again, code2, _ = self.run_cli("alert", "--key", "ea:alert:x", "--title", "Leave now",
                                       "--at", at.isoformat())
        self.assertEqual((code2, again["status"], again["id"]), (0, "updated", result["id"]))
        self.assertEqual(len(self.bridge.calls_for("GOOGLECALENDAR_CREATE_EVENT")), 1)
        patch_args = self.bridge.calls_for("GOOGLECALENDAR_PATCH_EVENT")[0]
        self.assertEqual(patch_args["summary"], "Leave now")
        self.assertEqual(patch_args["reminders"], {"useDefault": False,
                                                   "overrides": [{"method": "popup", "minutes": 0}]})
        self.assertEqual({r["kind"] for r in self.log_rows()}, {"calendar_alert"})  # never counted as blocks

    def test_conflict_detection_and_allow_overlap(self):
        start = datetime(2030, 4, 2, 9, tzinfo=timezone.utc)
        end = start + timedelta(hours=1)
        self.bridge.add_event("busy", "Standup", start + timedelta(minutes=30), start + timedelta(minutes=45))
        result, code, _ = self.run_cli(*self.create_args(start=start, end=end))
        self.assertEqual((code, result["status"]), (3, "conflict"))
        self.assertEqual(result["with"][0]["title"], "Standup")
        self.assertEqual(self.bridge.calls_for("GOOGLECALENDAR_CREATE_EVENT"), [])
        forced, code2, _ = self.run_cli(*self.create_args("--allow-overlap", start=start, end=end))
        self.assertEqual((code2, forced["status"]), (0, "created"))

    def test_busy_skips_cancelled_transparent_all_day_and_declined_self(self):
        start = datetime(2030, 4, 2, 9, tzinfo=timezone.utc)
        end = start + timedelta(hours=1)
        self.bridge.add_event("t", "Transparent", start, end, transparency="transparent")
        self.bridge.add_event("c", "Cancelled", start, end, status="cancelled")
        self.bridge.add_event("d", "All day", start, end, start={"date": "2030-04-02"},
                              end={"date": "2030-04-03"})
        self.bridge.add_event("decl", "Declined", start, end, attendees=[
            {"email": OWNER, "self": True, "responseStatus": "declined"}])
        result, code, _ = self.run_cli(*self.create_args(start=start, end=end))
        self.assertEqual((code, result["status"]), (0, "created"))

    def test_daily_cap_ignores_alerts_and_updates_and_force_bypasses(self):
        self.enterContext(patch.object(calendar, "DAILY_CAP", 2))
        today = datetime.now(phconf.tz()).date().isoformat()
        entries = [
            {"at": f"{today}T08:00:00+00:00", "kind": "calendar_block", "status": "created", "key": "ea:a"},
            {"at": f"{today}T09:00:00+00:00", "kind": "calendar_block", "status": "created", "key": "ea:b"},
            {"at": f"{today}T10:00:00+00:00", "kind": "calendar_block", "status": "updated", "key": "ea:c"},
            {"at": f"{today}T11:00:00+00:00", "kind": "calendar_alert", "status": "created", "key": "ea:alert:x"},
        ]
        calendar.LOG.write_text("".join(json.dumps(e) + "\n" for e in entries))
        result, code, _ = self.run_cli(*self.create_args(key="ea:new"))
        self.assertEqual((code, result), (3, {"status": "refused", "reason": "daily cap 2 new blocks reached"}))
        self.assertEqual(self.bridge.calls_for("GOOGLECALENDAR_CREATE_EVENT"), [])
        forced, code2, _ = self.run_cli(*self.create_args("--force", key="ea:new"))
        self.assertEqual((code2, forced["status"]), (0, "created"))

    def test_authority_refusals_exit_5_before_any_backend_call(self):
        self.configure(calendar={"enabled": True, "id": "primary"}, google={"backend": "connector"},
                       timezone="UTC", authority={"ask_first": ["calendar_blocks", "cleanup"]})
        for argv in (self.create_args(), ("alert", "--key", "ea:alert:x", "--title", "T",
                                          "--at", datetime(2030, 4, 2, 9, tzinfo=timezone.utc).isoformat()),
                     ("delete", "--key", "ea:focus")):
            with self.subTest(argv=argv[0]):
                result, code, _ = self.run_cli(*argv)
                self.assertEqual((code, result["status"]), (5, "not_allowed"))
        self.assertEqual(self.bridge.calls, [])
        self.assertEqual(self.bridge.events, {})
        self.assertEqual({r["kind"] for r in self.log_rows()}, {"calendar_not_allowed"})

    def test_delete_own_block_only_and_cancelled_reads_as_gone(self):
        start = datetime(2030, 4, 2, 9, tzinfo=timezone.utc)
        end = start + timedelta(minutes=30)
        self.bridge.add_event("e-own", "Focus", start, end, visibility="private",
                              extendedProperties={"private": {
                                  "proactive_hermes_key": "ea:focus", "created_by": "proactive-hermes"}})
        result, code, _ = self.run_cli("delete", "--key", "ea:focus")
        self.assertEqual((code, result), (0, {"status": "deleted", "key": "ea:focus", "id": "e-own"}))
        deletes = self.bridge.calls_for("GOOGLECALENDAR_DELETE_EVENT")
        self.assertEqual(deletes, [{"calendar_id": "primary", "event_id": "e-own", "send_updates": "none"}])
        self.assertEqual(self.bridge.events["e-own"]["status"], "cancelled")
        self.assertEqual(self.log_rows()[-1],
                         {**self.log_rows()[-1], "kind": "calendar_block_deleted", "key": "ea:focus", "id": "e-own"})
        again, code2, _ = self.run_cli("delete", "--key", "ea:focus")
        self.assertEqual((code2, again), (0, {"status": "not_found", "key": "ea:focus"}))
        self.assertEqual(len(self.bridge.calls_for("GOOGLECALENDAR_DELETE_EVENT")), 1)

    def test_delete_refuses_foreign_marker_and_not_found_for_unmarked_or_absent(self):
        start = datetime(2030, 4, 2, 9, tzinfo=timezone.utc)
        end = start + timedelta(minutes=30)
        self.bridge.add_event("e-foreign", "Foreign", start, end, extendedProperties={"private": {
            "proactive_hermes_key": "ea:foreign", "created_by": "someone-else"}})
        result, code, _ = self.run_cli("delete", "--key", "ea:foreign")
        self.assertEqual((code, result), (2, {"status": "refused", "error": "not a Proactive Hermes block"}))
        self.assertEqual(self.bridge.calls_for("GOOGLECALENDAR_DELETE_EVENT"), [])

        self.bridge.add_event("e-unmarked", "Notes", start, end,
                              description="looks like ours\n\nSet by Proactive Hermes.")
        result2, code2, _ = self.run_cli("delete", "--key", "ea:unmarked")
        self.assertEqual((code2, result2["status"]), (0, "not_found"))
        result3, code3, _ = self.run_cli("delete", "--key", "ea:absent")
        self.assertEqual((code3, result3["status"]), (0, "not_found"))
        self.assertEqual(self.bridge.calls_for("GOOGLECALENDAR_DELETE_EVENT"), [])

    def test_mine_lists_only_own_blocks_in_window(self):
        now = datetime.now(timezone.utc)
        start = now + timedelta(days=1)
        end = start + timedelta(minutes=30)
        self.bridge.add_event("e-block", "Focus", start, end, visibility="private",
                              extendedProperties={"private": {
                                  "proactive_hermes_key": "ea:focus", "created_by": "proactive-hermes"}})
        self.bridge.add_event("e-alert", "Leave", start, end, visibility="private", transparency="transparent",
                              extendedProperties={"private": {
                                  "proactive_hermes_key": "ea:alert:x", "created_by": "proactive-hermes",
                                  "kind": "alert"}})
        self.bridge.add_event("e-foreign", "Other", start, end, extendedProperties={"private": {
            "proactive_hermes_key": "ea:other", "created_by": "someone-else"}})
        result, code, _ = self.run_cli("mine", "--days", "14")
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertEqual([(b["key"], b["id"], b["title"]) for b in result["blocks"]],
                         [("ea:focus", "e-block", "Focus"), ("ea:alert:x", "e-alert", "Leave")])
        args = self.bridge.calls_for("GOOGLECALENDAR_EVENTS_LIST")[0]
        self.assertEqual(args["privateExtendedProperty"], "created_by=proactive-hermes")
        self.assertIn("timeMin", args)
        self.assertIn("timeMax", args)

    def test_free_computes_slots_from_busy_events(self):
        day = "2030-04-02"
        base = datetime(2030, 4, 2, tzinfo=timezone.utc)
        self.bridge.add_event("block", "Meeting", base + timedelta(hours=9, minutes=30),
                              base + timedelta(hours=10))
        self.bridge.add_event("transparent", "Alert", base + timedelta(hours=10),
                              base + timedelta(hours=11), transparency="transparent")
        self.bridge.add_event("allday", "Holiday", base + timedelta(hours=11),
                              base + timedelta(hours=12), start={"date": day}, end={"date": "2030-04-03"})
        self.bridge.add_event("declined", "Declined", base + timedelta(hours=11),
                              base + timedelta(hours=12), attendees=[
                                  {"email": OWNER, "self": True, "responseStatus": "declined"}])
        self.bridge.add_event("cancelled", "Gone", base + timedelta(hours=12),
                              base + timedelta(hours=13), status="cancelled")
        result, code, _ = self.run_cli("free", "--date", day, "--minutes", "30", "--from", "09:00", "--to", "14:00")
        self.assertEqual((code, result["status"]), (0, "ok"))
        self.assertEqual(result["free"], [
            {"start": "2030-04-02T09:00:00+00:00", "end": "2030-04-02T09:30:00+00:00"},
            {"start": "2030-04-02T10:00:00+00:00", "end": "2030-04-02T14:00:00+00:00"},
        ])

    def test_disabled_calendar_prints_disabled_and_makes_no_call(self):
        self.configure(calendar={"enabled": False}, google={"backend": "connector"}, timezone="UTC")
        result, code, _ = self.run_cli("mine")
        self.assertEqual((code, result), (0, {"status": "disabled"}))
        self.assertEqual(self.bridge.calls, [])


class ConnectorErrorTests(ConnectorCase):
    def test_owner_actionable_error_is_routed_and_safe(self):
        err = connector_bridge.ConnectorOwnerActionError(
            "CONNECTION_REQUIRED", connector="googlecalendar", tool="GOOGLECALENDAR_EVENTS_LIST",
            connect_url="https://portal.example/CONNECT_SECRET", detail="SECRET_BODY")
        with patch.object(google_backend, "calendar_list", side_effect=err):
            result, code, stderr = self.run_cli("mine")
        self.assertEqual(code, 4)
        self.assertEqual((result["status"], result["error_kind"]), ("error", "owner_actionable"))
        self.assertIn("reconnect google connector", result["error"].lower())
        dumped = json.dumps(result)
        self.assertNotIn("CONNECT_SECRET", dumped)
        self.assertNotIn("SECRET_BODY", dumped)
        self.assertNotIn("Traceback", stderr)

    def test_gateway_and_plugin_errors_map_to_desk_and_plugin_faults(self):
        cases = (
            (connector_bridge.ConnectorGatewayFault("PROVIDER_TIMEOUT", connector="googlecalendar",
                                                    tool="GOOGLECALENDAR_EVENTS_LIST", detail="SECRET"),
             "desk_fault", "PROVIDER_TIMEOUT"),
            (connector_bridge.ConnectorPluginError("INVALID_ARGUMENTS", connector="googlecalendar",
                                                   tool="GOOGLECALENDAR_CREATE_EVENT", detail="SECRET"),
             "plugin_fault", "INVALID_ARGUMENTS"),
        )
        for error, kind, code_name in cases:
            for argv, target in ((("mine",), "calendar_list"), (self.create_args(), "calendar_create")):
                with self.subTest(kind=kind, target=target):
                    with patch.object(google_backend, target, side_effect=error):
                        result, code, stderr = self.run_cli(*argv)
                    self.assertEqual(code, 4)
                    self.assertEqual((result["status"], result["error_kind"]), ("error", kind))
                    self.assertIn(code_name, result["error"])
                    self.assertNotIn("SECRET", json.dumps(result).replace(code_name, ""))
                    self.assertNotIn("Traceback", stderr)


class GcalFullConnectorTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.configure(calendar={"enabled": True, "id": "primary"}, google={"backend": "connector"}, timezone="UTC")
        self.enterContext(patch.object(phconf, "google_api", side_effect=AssertionError("google_api touched")))
        self.raw = vendor_payload("calendar_events_list.json")
        self.calls = []

        def fake_bridge(connector, tool, arguments=None):
            self.calls.append((connector, tool, dict(arguments or {})))
            if (connector, tool) != ("googlecalendar", "GOOGLECALENDAR_EVENTS_LIST"):
                raise AssertionError(f"unexpected call {connector} {tool}")
            return self.raw

        self.enterContext(patch.object(google_backend.connector_bridge, "call_connector", new=fake_bridge))

    def test_connector_events_match_gcal_full_normalize_and_meeting_prep_fields(self):
        rows = gcal_full.events("2026-12-15T00:00:00Z", "2026-12-20T00:00:00Z", "primary", 5)
        expected = [gcal_full.normalize(item) for item in self.raw["items"]]
        self.assertEqual(rows, expected)
        self.assertEqual(set(rows[0]), {
            "id", "summary", "start", "end", "all_day", "status", "location", "description",
            "organizer", "creator", "attendees", "hangoutLink", "recurring", "htmlLink"})
        connector, tool, args = self.calls[0]
        self.assertEqual((connector, tool), ("googlecalendar", "GOOGLECALENDAR_EVENTS_LIST"))
        self.assertEqual(args["calendarId"], "primary")
        self.assertEqual(args["maxResults"], 5)
        # Fields meeting_prep_gate.candidate() reads, mapped from connector fixtures.
        with_meet = next(row for row in rows if row["hangoutLink"])
        self.assertEqual(set(with_meet["attendees"][0]), {"email", "name", "response", "self", "organizer",
                                                          "resource"})
        self.assertEqual(set(self.raw["items"][2]["organizer"]), {"email", "displayName"})
        self.assertEqual(with_meet["organizer"]["email"], "user@example.com")
        self.assertEqual(with_meet["organizer"]["displayName"], "Example User")
        self.assertEqual(with_meet["creator"], {"email": "user@example.com", "self": True})
        self.assertEqual(with_meet["attendees"][0]["response"], "accepted")
        self.assertTrue(with_meet["recurring"] in (True, False))
        self.assertTrue(with_meet["htmlLink"])
        meeting = prep.candidate(with_meet)
        self.assertIsNotNone(meeting)
        self.assertEqual(meeting["link"], with_meet["hangoutLink"])
        self.assertTrue(any(a["email"].endswith("@example.com") for a in meeting["attendees"]))

    def test_gcal_full_cli_prints_json_list_in_connector_mode(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = gcal_full.main(["--start", "2026-12-15T00:00:00Z", "--end", "2026-12-20T00:00:00Z",
                                   "--calendar", "primary", "--max", "5"])
        self.assertEqual(code, 0)
        rows = json.loads(out.getvalue())
        self.assertEqual(len(rows), len(self.raw["items"]))
        self.assertEqual(rows[0]["id"], self.raw["items"][0]["id"])

    def test_connector_error_is_one_safe_line_and_exit_1(self):
        error = connector_bridge.ConnectorOwnerActionError(
            "CONNECTION_REQUIRED", connector="googlecalendar", tool="GOOGLECALENDAR_EVENTS_LIST",
            connect_url="https://portal.example/CONNECT_SECRET", detail="SECRET_BODY")
        out, err = io.StringIO(), io.StringIO()
        with patch.object(google_backend, "calendar_events_full", side_effect=error), \
                redirect_stdout(out), redirect_stderr(err):
            code = gcal_full.main(["--start", "2026-12-15T00:00:00Z", "--end", "2026-12-20T00:00:00Z"])
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        lines = err.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("gcal_full: ConnectorOwnerActionError: "))
        self.assertNotIn("CONNECT_SECRET", lines[0])
        self.assertNotIn("SECRET_BODY", lines[0])


if __name__ == "__main__":
    unittest.main()
