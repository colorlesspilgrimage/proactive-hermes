"""Offline tests for the Google backend providers, phconf selection and the CLI adapter (no network)."""
from __future__ import annotations

import copy
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNTIME = Path(__file__).resolve().parents[1] / "runtime"
sys.path.insert(0, str(RUNTIME))
import gcal_full  # noqa: E402
import google_backend  # noqa: E402
import google_connector  # noqa: E402
import phconf  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "connectors"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def vendor_payload(name: str):
    return fixture(name)[0]["data"]["data"]


class FakeBridge:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, connector, tool, arguments=None):
        self.calls.append((connector, tool, dict(arguments or {})))
        if not self.responses:
            raise AssertionError(f"unexpected connector call {connector} {tool}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class BackendCase(unittest.TestCase):
    def use_backend(self, backend: str) -> None:
        self.enterContext(patch.object(
            phconf, "CFG", phconf.merge(phconf.DEFAULTS, {"google": {"backend": backend}})))

    def use_bridge(self, *responses) -> FakeBridge:
        fake = FakeBridge(*responses)
        self.enterContext(patch.object(google_backend.connector_bridge, "call_connector", new=fake))
        return fake


class ConfigSelectionTests(unittest.TestCase):
    def test_default_and_old_configs_are_skill(self):
        self.assertEqual(phconf.DEFAULTS["google"]["backend"], "skill")
        self.assertEqual(phconf.google_backend(phconf.merge(phconf.DEFAULTS, {})), "skill")
        self.assertEqual(phconf.google_backend({"mail": {"gmail_api": True}}), "skill")
        self.assertEqual(phconf.google_backend({"google": {}}), "skill")
        with patch.object(phconf, "CFG", phconf.merge(phconf.DEFAULTS, {"google": {"backend": "connector"}})):
            self.assertEqual(phconf.google_backend(), "connector")

    def test_invalid_backend_raises_instead_of_falling_back(self):
        for cfg in ({"google": {"backend": "bogus"}}, {"google": {"backend": ""}}, {"google": {"backend": 3}},
                    {"google": "connector"}):
            with self.subTest(cfg=cfg):
                with self.assertRaises(ValueError) as caught:
                    phconf.google_backend(cfg)
                self.assertIn("google", str(caught.exception).lower())

    def test_google_cli_selects_adapter_or_skill(self):
        with patch.object(phconf, "CFG", phconf.merge(phconf.DEFAULTS, {"google": {"backend": "connector"}})):
            self.assertEqual(phconf.google_cli(), str(RUNTIME / "google_connector.py"))
        script = Path("/tmp/skill-google/google_api.py")
        with patch.object(phconf, "CFG", phconf.merge(phconf.DEFAULTS, {"google": {"backend": "skill"}})), \
                patch.object(phconf, "google_api", return_value=script):
            self.assertEqual(phconf.google_cli(), str(script))

    def test_invalid_backend_makes_backend_call_raise(self):
        with patch.object(phconf, "CFG", {"google": {"backend": "nope"}}):
            with self.assertRaises(ValueError):
                google_backend.gmail_labels()


class ConnectorGmailTests(BackendCase):
    def setUp(self):
        self.use_backend("connector")

    def test_gmail_search_translates_arguments_and_headers(self):
        fake = self.use_bridge(vendor_payload("gmail_fetch_emails.json"))
        rows = google_backend.gmail_search("in:inbox", max_results=2, account="ignored@example.com")
        self.assertEqual(len(fake.calls), 1)
        connector, tool, args = fake.calls[0]
        self.assertEqual((connector, tool), ("gmail", "GMAIL_FETCH_EMAILS"))
        self.assertEqual(args["query"], "in:inbox")
        self.assertEqual(args["max_results"], 2)  # explicit, never the gateway default of 1
        self.assertIs(args["verbose"], False)
        self.assertIs(args["include_payload"], False)
        self.assertNotIn("user_id", args)  # connector account is the profile's connected account
        self.assertEqual(rows[0], {
            "id": "1a2b3c4d5e6f7a8b", "threadId": "1a2b3c4d5e6f7a8b",
            "from": "Example Sender <sender@example.com>", "to": "user@example.com",
            "subject": "Example message subject", "date": "2026-12-17T12:00:00Z",
            "snippet": "Short excerpt of the message body for fixture use.",
            "labels": ["CATEGORY_PROMOTIONS", "UNREAD", "INBOX"],
        })
        self.assertEqual(set(rows[0]), {"id", "threadId", "from", "to", "subject", "date", "snippet", "labels"})

    def test_gmail_search_paginates_and_preserves_sent_label_id(self):
        page1 = {"messages": [{"messageId": "m1", "threadId": "t1", "sender": "a@example.com", "to": "me@example.com",
                               "subject": "One", "messageTimestamp": "2026-12-17T10:00:00Z",
                               "labelIds": ["SENT"], "preview": {"body": "s1"}}],
                 "nextPageToken": "TOKEN1"}
        page2 = {"messages": [{"messageId": "m2", "threadId": "t2", "sender": "b@example.com", "to": "me@example.com",
                               "subject": "Two", "messageTimestamp": "2026-12-17T11:00:00Z",
                               "labelIds": ["INBOX"], "preview": {"body": "s2"}}]}
        fake = self.use_bridge(page1, page2)
        rows = google_backend.gmail_search("q", max_results=2)
        self.assertEqual([r["id"] for r in rows], ["m1", "m2"])
        self.assertIn("SENT", rows[0]["labels"])  # ID representation, same as google_api.py
        self.assertNotIn("page_token", fake.calls[0][2])
        self.assertEqual(fake.calls[1][2]["page_token"], "TOKEN1")
        self.assertEqual(fake.calls[1][2]["max_results"], 1)

    def test_gmail_search_breaks_on_repeated_page_token(self):
        page = {"messages": [{"messageId": "m1", "preview": {"body": "s"}}], "nextPageToken": "SAME"}
        fake = self.use_bridge(page, page, page)
        rows = google_backend.gmail_search("q", max_results=5)
        self.assertEqual([r["id"] for r in rows], ["m1", "m1"])
        self.assertEqual(len(fake.calls), 2)

    def test_gmail_get_returns_cli_shape(self):
        fake = self.use_bridge(vendor_payload("gmail_message_by_id_full.json"))
        row = google_backend.gmail_get("1a2b3c4d5e6f7a8b")
        self.assertEqual(fake.calls[0][1], "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID")
        self.assertEqual(fake.calls[0][2], {"message_id": "1a2b3c4d5e6f7a8b", "format": "full"})
        self.assertEqual(set(row), {"id", "threadId", "from", "to", "subject", "date", "labels", "body"})
        self.assertEqual(row["id"], "1a2b3c4d5e6f7a8b")
        self.assertEqual(row["threadId"], "1a2b3c4d5e6f7a8b")
        self.assertEqual(row["from"], "Example Sender <sender@example.com>")
        self.assertEqual(row["to"], "user@example.com")
        self.assertEqual(row["subject"], "Example message subject")
        self.assertEqual(row["date"], "Thu, 17 Dec 2026 12:00:00 +0000")
        self.assertEqual(row["labels"], ["CATEGORY_PROMOTIONS", "UNREAD", "INBOX"])
        self.assertIn("Example plain text body", row["body"])

    def test_gmail_get_metadata_without_body_uses_preview(self):
        payload = vendor_payload("gmail_message_by_id_metadata.json")
        payload["messageText"] = ""
        self.use_bridge(payload)
        row = google_backend.gmail_get("1a2b3c4d5e6f7a8b")
        self.assertEqual(row["body"], "Short excerpt of the message body for fixture use.")
        self.assertEqual(row["from"], "Example Sender <sender@example.com>")

    def test_gmail_labels_keeps_ids_names_and_sent(self):
        fake = self.use_bridge(vendor_payload("gmail_labels.json"))
        labels = google_backend.gmail_labels()
        self.assertEqual(fake.calls[0][:2], ("gmail", "GMAIL_LIST_LABELS"))
        self.assertEqual(len(labels), 24)
        self.assertTrue(all(set(item) == {"id", "name", "type"} for item in labels))
        self.assertIn("SENT", {item["id"] for item in labels})
        example = next(item for item in labels if item["id"] == "Label_1001")
        self.assertEqual(example, {"id": "Label_1001", "name": "Example Label 1", "type": "user"})

    def test_gmail_send_reply_draft_modify_translation(self):
        fake = self.use_bridge(
            {"id": "m1", "threadId": "t1"},
            {"id": "m2", "threadId": "t2"},
            {"id": "r1", "message": {"id": "m3", "threadId": "t3"}},
            {"id": "m4", "labelIds": ["INBOX", "UNREAD"]},
        )
        sent = google_backend.gmail_send("to@example.com", "Subj", "Body",
                                         cc=["c@example.com"], bcc=["b@example.com"], is_html=True)
        self.assertEqual(sent, {"status": "sent", "id": "m1", "threadId": "t1"})
        self.assertEqual(fake.calls[0][:2], ("gmail", "GMAIL_SEND_EMAIL"))
        self.assertEqual(fake.calls[0][2], {
            "recipient_email": "to@example.com", "subject": "Subj", "body": "Body", "is_html": True,
            "cc": ["c@example.com"], "bcc": ["b@example.com"]})

        replied = google_backend.gmail_reply("t2", "Thanks", recipient="sender@example.com", is_html=False)
        self.assertEqual(replied, {"status": "sent", "id": "m2", "threadId": "t2"})
        self.assertEqual(fake.calls[1][:2], ("gmail", "GMAIL_REPLY_TO_THREAD"))
        self.assertEqual(fake.calls[1][2], {
            "thread_id": "t2", "message_body": "Thanks", "is_html": False,
            "recipient_email": "sender@example.com"})

        drafted = google_backend.gmail_draft("to@example.com", "Subj", "Body", thread_id="t3", is_html=True)
        self.assertEqual(drafted, {"status": "draft", "id": "m3", "draftId": "r1", "threadId": "t3"})
        self.assertEqual(fake.calls[2][:2], ("gmail", "GMAIL_CREATE_EMAIL_DRAFT"))
        self.assertEqual(fake.calls[2][2], {
            "recipient_email": "to@example.com", "subject": "Subj", "body": "Body", "is_html": True,
            "thread_id": "t3"})

        modified = google_backend.gmail_modify_labels("m4", add=["STARRED"], remove=["UNREAD"])
        self.assertEqual(modified, {"id": "m4", "labels": ["INBOX", "UNREAD"]})
        self.assertEqual(fake.calls[3][:2], ("gmail", "GMAIL_BATCH_MODIFY_MESSAGES"))
        self.assertEqual(fake.calls[3][2], {
            "messageIds": ["m4"], "addLabelIds": ["STARRED"], "removeLabelIds": ["UNREAD"]})


class ConnectorCalendarTests(BackendCase):
    def setUp(self):
        self.use_backend("connector")
        self.start = "2026-12-15T00:00:00"
        self.end = "2026-12-20T00:00:00+01:00"

    def test_calendar_list_parameters_rfc3339_pagination_and_shape(self):
        fake = self.use_bridge(vendor_payload("calendar_events_list.json"))
        events = google_backend.calendar_list("primary", self.start, self.end, max_results=5)
        self.assertEqual(len(fake.calls), 1)
        connector, tool, args = fake.calls[0]
        self.assertEqual((connector, tool), ("googlecalendar", "GOOGLECALENDAR_EVENTS_LIST"))
        self.assertEqual(args["calendarId"], "primary")
        self.assertEqual(args["timeMin"], "2026-12-15T00:00:00Z")  # naive gets RFC3339 offset
        self.assertEqual(args["timeMax"], "2026-12-20T00:00:00+01:00")  # explicit offset preserved
        self.assertIs(args["singleEvents"], True)
        self.assertEqual(args["orderBy"], "startTime")
        self.assertEqual(args["maxResults"], 5)
        self.assertNotIn("pageToken", args)
        self.assertEqual(len(events), 5)
        first = events[0]
        self.assertEqual(first["id"], "evt1a2b3c4d5e6f7g8h9j0k1_20261212T170000Z")
        self.assertEqual(first["start"], {"dateTime": "2026-12-15T14:00:00-06:00", "timeZone": "America/Chicago"})
        self.assertEqual(first["status"], "confirmed")
        self.assertEqual(first["organizer"]["email"], "user@example.com")
        self.assertEqual(first["recurringEventId"], "evt1a2b3c4d5e6f7g8h9j0k1")
        self.assertNotIn("display_url", first)
        all_day = next(item for item in events if item["id"].endswith("k5_20261218"))
        self.assertEqual(all_day["start"], {"date": "2026-12-15"})
        self.assertIn("attendees", next(item for item in events if item["id"].endswith("k2")))
        with_meet = next(item for item in events if item["id"].endswith("k3"))
        self.assertTrue(with_meet["hangoutLink"].startswith("https://meet.google.com/"))

    def test_calendar_list_paginates_with_page_token(self):
        base = vendor_payload("calendar_events_list.json")
        page1 = {"items": [base["items"][0]], "nextPageToken": "T1"}
        page2 = {"items": [base["items"][1]]}
        fake = self.use_bridge(page1, page2)
        events = google_backend.calendar_list("cal", self.start, self.end, max_results=2)
        self.assertEqual(len(events), 2)
        self.assertNotIn("pageToken", fake.calls[0][2])
        self.assertEqual(fake.calls[1][2]["pageToken"], "T1")
        self.assertEqual(fake.calls[1][2]["maxResults"], 1)

    def test_calendar_list_private_extended_property_without_time_window(self):
        fake = self.use_bridge(vendor_payload("calendar_events_list_owned_filter.json"))
        events = google_backend.calendar_list(
            "primary", None, None, 5, private_extended_property="proactive_hermes_owner=m0-probe")
        self.assertEqual(len(fake.calls), 1)
        connector, tool, args = fake.calls[0]
        self.assertEqual((connector, tool), ("googlecalendar", "GOOGLECALENDAR_EVENTS_LIST"))
        self.assertEqual(args["calendarId"], "primary")
        self.assertEqual(args["privateExtendedProperty"], "proactive_hermes_owner=m0-probe")
        self.assertEqual(args["maxResults"], 5)
        self.assertIs(args["singleEvents"], True)
        self.assertNotIn("timeMin", args)
        self.assertNotIn("timeMax", args)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["extendedProperties"]["private"]["proactive_hermes_owner"], "m0-probe")

    def test_calendar_get_normalizes_event(self):
        fake = self.use_bridge(vendor_payload("calendar_event_get_probe.json"))
        event = google_backend.calendar_get("primary", "probe1a2b3c4d5e6f7g8h9j0")
        self.assertEqual(fake.calls[0][:2], ("googlecalendar", "GOOGLECALENDAR_EVENTS_GET"))
        self.assertEqual(fake.calls[0][2], {"calendar_id": "primary", "event_id": "probe1a2b3c4d5e6f7g8h9j0"})
        self.assertEqual(event["visibility"], "private")
        self.assertEqual(event["extendedProperties"]["private"]["proactive_hermes_owner"], "m0-probe")
        self.assertEqual(event["reminders"], {"overrides": [{"method": "popup", "minutes": 10}], "useDefault": False})
        self.assertNotIn("attendees", event)
        self.assertNotIn("hangoutLink", event)

    def test_calendar_get_after_delete_reports_cancelled(self):
        self.use_bridge(vendor_payload("calendar_event_get_after_delete.json"))
        event = google_backend.calendar_get("primary", "probe1a2b3c4d5e6f7g8h9j0")
        self.assertEqual(event["status"], "cancelled")

    def create_body(self):
        return {
            "summary": "Deep work",
            "description": "Notes.\n\nSet by Proactive Hermes.",
            "start": {"dateTime": "2026-12-17T20:00:00+00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2026-12-17T20:30:00+00:00", "timeZone": "UTC"},
            "visibility": "private",
            "transparency": "opaque",
            "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]},
            "extendedProperties": {"private": {"proactive_hermes_key": "ea:1", "created_by": "proactive-hermes"}},
        }

    def test_calendar_create_enforces_safe_recipe(self):
        fake = self.use_bridge(vendor_payload("calendar_create_event.json"))
        event = google_backend.calendar_create("primary", self.create_body())
        self.assertEqual(fake.calls[0][:2], ("googlecalendar", "GOOGLECALENDAR_CREATE_EVENT"))
        args = fake.calls[0][2]
        self.assertEqual(args["calendar_id"], "primary")
        self.assertEqual(args["summary"], "Deep work")
        self.assertEqual(args["start_datetime"], "2026-12-17T20:00:00+00:00")
        self.assertEqual(args["end_datetime"], "2026-12-17T20:30:00+00:00")
        self.assertEqual(args["timezone"], "UTC")
        self.assertEqual(args["visibility"], "private")
        self.assertEqual(args["transparency"], "opaque")
        self.assertEqual(args["send_updates"], "none")
        self.assertIs(args["create_meeting_room"], False)
        self.assertIs(args["exclude_organizer"], True)
        self.assertNotIn("attendees", args)
        self.assertEqual(args["reminders"], {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]})
        self.assertEqual(args["extended_properties"],
                         {"private": {"proactive_hermes_key": "ea:1", "created_by": "proactive-hermes"}})
        self.assertEqual(event["id"], "probe1a2b3c4d5e6f7g8h9j0")
        self.assertEqual(event["visibility"], "private")
        self.assertEqual(event["extendedProperties"]["private"]["proactive_hermes_owner"], "m0-probe")
        self.assertEqual(event["reminders"], {"overrides": [{"method": "popup", "minutes": 10}], "useDefault": False})
        self.assertNotIn("attendees", event)
        self.assertNotIn("hangoutLink", event)

    def test_calendar_create_defaults_visibility_and_never_adds_attendees(self):
        fake = self.use_bridge(vendor_payload("calendar_create_event.json"))
        body = self.create_body()
        body.pop("visibility")
        google_backend.calendar_create("primary", body)
        args = fake.calls[0][2]
        self.assertEqual(args["visibility"], "private")
        self.assertNotIn("attendees", args)
        # Explicit visibility is honored; explicit attendees are passed through; send_updates stays none.
        fake2 = self.use_bridge(vendor_payload("calendar_create_event.json"))
        body2 = self.create_body()
        body2["visibility"] = "confidential"
        body2["attendees"] = [{"email": "guest@example.com"}]
        body2["send_updates"] = "all"
        google_backend.calendar_create("primary", body2)
        args2 = fake2.calls[0][2]
        self.assertEqual(args2["visibility"], "confidential")
        self.assertEqual(args2["attendees"], [{"email": "guest@example.com"}])
        self.assertEqual(args2["send_updates"], "none")

    def test_calendar_create_all_day_body(self):
        fake = self.use_bridge(vendor_payload("calendar_create_event.json"))
        body = {"summary": "Trip", "start": {"date": "2026-12-18"}, "end": {"date": "2026-12-20"}}
        google_backend.calendar_create("primary", body)
        args = fake.calls[0][2]
        self.assertEqual((args["start_date"], args["end_date"]), ("2026-12-18", "2026-12-20"))
        self.assertNotIn("start_datetime", args)

    def test_calendar_patch_translates_fields_and_disables_updates(self):
        fake = self.use_bridge(vendor_payload("calendar_patch_event.json"))
        body = {
            "summary": "Renamed",
            "description": "Patched",
            "start": {"dateTime": "2026-12-17T21:00:00+00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2026-12-17T21:30:00+00:00", "timeZone": "UTC"},
            "visibility": "private",
            "transparency": "transparent",
            "status": "confirmed",
            "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 5}]},
            "extendedProperties": {"private": {"proactive_hermes_key": "ea:1"}},
            "send_updates": "all",
        }
        event = google_backend.calendar_patch("primary", "probe1a2b3c4d5e6f7g8h9j0", body)
        self.assertEqual(fake.calls[0][:2], ("googlecalendar", "GOOGLECALENDAR_PATCH_EVENT"))
        args = fake.calls[0][2]
        self.assertEqual(args["calendar_id"], "primary")
        self.assertEqual(args["event_id"], "probe1a2b3c4d5e6f7g8h9j0")
        self.assertEqual(args["send_updates"], "none")
        self.assertEqual(args["start_time"], "2026-12-17T21:00:00+00:00")
        self.assertEqual(args["end_time"], "2026-12-17T21:30:00+00:00")
        self.assertEqual(args["timezone"], "UTC")
        self.assertEqual(args["visibility"], "private")
        self.assertEqual(args["transparency"], "transparent")
        self.assertEqual(args["status"], "confirmed")
        self.assertEqual(args["extended_properties"], {"private": {"proactive_hermes_key": "ea:1"}})
        self.assertEqual(event["id"], "probe1a2b3c4d5e6f7g8h9j0")
        self.assertEqual(event["description"], "M0 connector contract probe patched. Safe to delete. Owner:m0-probe")

    def test_calendar_delete_uses_no_updates_and_returns_cli_shape(self):
        fake = self.use_bridge(vendor_payload("calendar_delete_event.json"))
        result = google_backend.calendar_delete("primary", "probe1a2b3c4d5e6f7g8h9j0")
        self.assertEqual(fake.calls[0][:2], ("googlecalendar", "GOOGLECALENDAR_DELETE_EVENT"))
        self.assertEqual(fake.calls[0][2], {
            "calendar_id": "primary", "event_id": "probe1a2b3c4d5e6f7g8h9j0", "send_updates": "none"})
        self.assertEqual(result, {"status": "deleted", "eventId": "probe1a2b3c4d5e6f7g8h9j0"})

    def test_calendar_events_full_matches_gcal_full_normalize(self):
        raw = vendor_payload("calendar_events_list.json")
        self.use_bridge(raw)
        rows = google_backend.calendar_events_full("primary", self.start, self.end, 5)
        expected = [gcal_full.normalize(item) for item in raw["items"]]
        self.assertEqual(rows, expected)
        self.assertEqual(set(rows[0]), {"id", "summary", "start", "end", "all_day", "status", "location", "description",
                                        "organizer", "creator", "attendees", "hangoutLink", "recurring", "htmlLink"})
        self.assertTrue(rows[4]["all_day"])

    def test_calendar_errors_propagate_not_empty(self):
        self.use_bridge(google_backend.connector_bridge.ConnectorGatewayFault("PROVIDER_ERROR"))
        with self.assertRaises(google_backend.connector_bridge.ConnectorGatewayFault):
            google_backend.calendar_list("primary", self.start, self.end, 5)


class SkillProviderTests(BackendCase):
    def setUp(self):
        self.use_backend("skill")
        self.script = Path("/tmp/skill-google/google_api.py")

    def run_cli(self, *args, stdout="[]"):
        proc = subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")
        with patch.object(phconf, "google_api", return_value=self.script), \
                patch.object(google_backend.subprocess, "run", return_value=proc) as run:
            result = google_backend._google_cli(*args)
        return result, run.call_args

    def test_gmail_search_get_labels_cli_argv(self):
        with patch.object(phconf, "google_api", return_value=self.script), \
                patch.object(google_backend.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout='[{"id": "m1"}]', stderr="")
            rows = google_backend.gmail_search("is:unread", 5, account="x@example.com")
            self.assertEqual(rows, [{"id": "m1"}])
            self.assertEqual(run.call_args.args[0],
                             [sys.executable, str(self.script), "gmail", "search", "is:unread", "--max", "5"])
            self.assertEqual(run.call_args.kwargs, {"capture_output": True, "text": True, "timeout": 120})

            run.return_value = subprocess.CompletedProcess([], 0, stdout='{"id": "m1", "body": "b"}', stderr="")
            self.assertEqual(google_backend.gmail_get("m1"), {"id": "m1", "body": "b"})
            self.assertEqual(run.call_args.args[0],
                             [sys.executable, str(self.script), "gmail", "get", "m1"])

            run.return_value = subprocess.CompletedProcess([], 0, stdout='[{"id": "INBOX"}]', stderr="")
            self.assertEqual(google_backend.gmail_labels(), [{"id": "INBOX"}])
            self.assertEqual(run.call_args.args[0],
                             [sys.executable, str(self.script), "gmail", "labels"])

    def test_gmail_send_reply_modify_cli_argv(self):
        with patch.object(phconf, "google_api", return_value=self.script), \
                patch.object(google_backend.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout='{"status": "sent", "id": "m1", "threadId": "t1"}',
                                                           stderr="")
            sent = google_backend.gmail_send("to@example.com", "Hi", "Body", cc=["c@example.com"], is_html=True)
            self.assertEqual(sent["status"], "sent")
            self.assertEqual(run.call_args.args[0],
                             [sys.executable, str(self.script), "gmail", "send", "--to", "to@example.com",
                              "--subject", "Hi", "--body", "Body", "--cc", "c@example.com", "--html"])

            run.return_value = subprocess.CompletedProcess([], 0, stdout='{"id": "m1", "labels": ["INBOX"]}', stderr="")
            self.assertEqual(google_backend.gmail_modify_labels("m1", add=["A", "B"], remove=["C"]),
                             {"id": "m1", "labels": ["INBOX"]})
            self.assertEqual(run.call_args.args[0],
                             [sys.executable, str(self.script), "gmail", "modify", "m1",
                              "--add-labels", "A,B", "--remove-labels", "C"])

    def test_calendar_list_cli_argv_and_output_preserved(self):
        rows = [{"id": "e1", "summary": "S", "start": "2026-12-17T10:00:00Z", "end": "2026-12-17T11:00:00Z",
                 "location": "", "description": "", "status": "confirmed", "htmlLink": "http://x"}]
        with patch.object(phconf, "google_api", return_value=self.script), \
                patch.object(google_backend.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(rows), stderr="")
            out = google_backend.calendar_list("primary", "2026-12-17T00:00:00Z", "2026-12-18T00:00:00Z", 250)
            self.assertEqual(out, rows)
            self.assertEqual(run.call_args.args[0],
                             [sys.executable, str(self.script), "calendar", "list",
                              "--start", "2026-12-17T00:00:00Z", "--end", "2026-12-18T00:00:00Z",
                              "--max", "250", "--calendar", "primary"])

    def test_calendar_list_private_extended_property_and_no_window_use_raw_service(self):
        svc = MagicMock()
        raw = [{"id": "e1", "status": "confirmed",
                "extendedProperties": {"private": {"proactive_hermes_key": "ea:1"}}}]
        svc.events.return_value.list.return_value.execute.return_value = {"items": raw}
        with patch.object(google_backend, "_calendar_service", return_value=svc):
            rows = google_backend.calendar_list(
                "primary", None, None, 5, private_extended_property="proactive_hermes_key=ea:1")
        self.assertEqual(rows, raw)
        svc.events.return_value.list.assert_called_with(
            calendarId="primary", maxResults=5, singleEvents=True,
            privateExtendedProperty="proactive_hermes_key=ea:1")

    def test_calendar_list_datetime_window_uses_raw_service_isoformat(self):
        from datetime import datetime, timezone
        svc = MagicMock()
        raw = [{"id": "e1", "start": {"dateTime": "2026-12-17T10:00:00+00:00"},
                "transparency": "opaque", "attendees": []}]
        svc.events.return_value.list.return_value.execute.return_value = {"items": raw}
        start = datetime(2026, 12, 17, tzinfo=timezone.utc)
        end = datetime(2026, 12, 18, tzinfo=timezone.utc)
        with patch.object(google_backend, "_calendar_service", return_value=svc):
            rows = google_backend.calendar_list("primary", start, end, 100)
        self.assertEqual(rows, raw)
        svc.events.return_value.list.assert_called_with(
            calendarId="primary", maxResults=100, singleEvents=True, orderBy="startTime",
            timeMin="2026-12-17T00:00:00+00:00", timeMax="2026-12-18T00:00:00+00:00")

    def test_calendar_get_create_patch_delete_use_google_service(self):
        gapi = MagicMock()
        svc = MagicMock()
        gapi.build_service.return_value = svc
        events = svc.events.return_value
        events.get.return_value.execute.return_value = {"id": "e1", "summary": "S"}
        events.insert.return_value.execute.return_value = {"id": "e2", "summary": "New"}
        events.patch.return_value.execute.return_value = {"id": "e1", "summary": "Patched"}
        events.delete.return_value.execute.return_value = {}
        with patch.object(google_backend, "_gapi_module", return_value=gapi):
            self.assertEqual(google_backend.calendar_get("primary", "e1"), {"id": "e1", "summary": "S"})
            events.get.assert_called_with(calendarId="primary", eventId="e1")
            body = {"summary": "New", "start": {"dateTime": "2026-12-17T10:00:00Z"},
                    "end": {"dateTime": "2026-12-17T11:00:00Z"}}
            self.assertEqual(google_backend.calendar_create("cal", body), {"id": "e2", "summary": "New"})
            events.insert.assert_called_with(calendarId="cal", body=body)
            self.assertEqual(google_backend.calendar_patch("cal", "e1", {"summary": "Patched"}),
                             {"id": "e1", "summary": "Patched"})
            events.patch.assert_called_with(calendarId="cal", eventId="e1", body={"summary": "Patched"})
            self.assertEqual(google_backend.calendar_delete("cal", "e1"), {"status": "deleted", "eventId": "e1"})
            events.delete.assert_called_with(calendarId="cal", eventId="e1")
        gapi.build_service.assert_called_with("calendar", "v3")

    def test_calendar_events_full_build_service_and_gws_branches(self):
        raw = vendor_payload("calendar_events_list.json")["items"]
        expected = [gcal_full.normalize(item) for item in raw]
        gapi = MagicMock()
        gapi._datetime_with_timezone.side_effect = lambda value: value
        gapi._gws_binary.return_value = None
        gapi.build_service.return_value.events.return_value.list.return_value.execute.return_value = {"items": raw}
        with patch.object(google_backend, "_gapi_module", return_value=gapi):
            rows = google_backend.calendar_events_full("primary", "2026-12-15T00:00:00Z", "2026-12-20T00:00:00Z", 50)
        self.assertEqual(rows, expected)
        gapi.build_service.return_value.events.return_value.list.assert_called_with(
            calendarId="primary", timeMin="2026-12-15T00:00:00Z", timeMax="2026-12-20T00:00:00Z",
            maxResults=50, singleEvents=True, orderBy="startTime")

        gapi2 = MagicMock()
        gapi2._datetime_with_timezone.side_effect = lambda value: value
        gapi2._gws_binary.return_value = "/usr/bin/gws"
        gapi2._run_gws.return_value = {"items": raw}
        with patch.object(google_backend, "_gapi_module", return_value=gapi2):
            rows2 = google_backend.calendar_events_full("primary", "2026-12-15T00:00:00Z", "2026-12-20T00:00:00Z", 50)
        self.assertEqual(rows2, expected)
        gapi2._run_gws.assert_called_with(
            ["calendar", "events", "list"],
            params={"calendarId": "primary", "timeMin": "2026-12-15T00:00:00Z",
                    "timeMax": "2026-12-20T00:00:00Z", "maxResults": 50, "singleEvents": True,
                    "orderBy": "startTime"})

    def test_missing_skill_is_clear_error(self):
        with patch.object(phconf, "google_api", return_value=Path("/nope/google_api.py")):
            with self.assertRaisesRegex(RuntimeError, "google-workspace skill not found"):
                google_backend.calendar_get("primary", "e1")

    def test_skill_gmail_draft_and_reply_use_google_service(self):
        gapi = MagicMock()
        svc = MagicMock()
        gapi.build_service.return_value = svc
        svc.users.return_value.drafts.return_value.create.return_value.execute.return_value = {
            "id": "r1", "message": {"id": "m1", "threadId": "t1"}}
        svc.users.return_value.threads.return_value.get.return_value.execute.return_value = {
            "id": "t1", "messages": [{"payload": {"headers": [
                {"name": "From", "value": "Alex <alex@example.com>"},
                {"name": "Subject", "value": "Hello"},
                {"name": "Message-ID", "value": "<x@example.com>"}]}}]}
        svc.users.return_value.messages.return_value.send.return_value.execute.return_value = {
            "id": "m2", "threadId": "t1"}
        with patch.object(google_backend, "_gapi_module", return_value=gapi):
            draft = google_backend.gmail_draft("to@example.com", "Hi", "Body", thread_id="t1")
            self.assertEqual(draft, {"status": "draft", "id": "m1", "draftId": "r1", "threadId": "t1"})
            sent = google_backend.gmail_reply("t1", "Thanks")
            self.assertEqual(sent, {"status": "sent", "id": "m2", "threadId": "t1"})
        svc.users.return_value.messages.return_value.send.assert_called()
        raw_body = svc.users.return_value.messages.return_value.send.call_args.kwargs["body"]
        self.assertEqual(raw_body["threadId"], "t1")


class CliAdapterTests(BackendCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = google_connector.main([str(a) for a in argv])
        return code, out.getvalue(), err.getvalue()

    def test_gmail_commands_parse_and_print_json(self):
        with patch.object(google_backend, "gmail_search", return_value=[{"id": "m1", "subject": "S"}]) as search:
            code, out, err = self.run_cli("gmail", "search", "is:unread", "--max", "5")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), [{"id": "m1", "subject": "S"}])
        self.assertEqual(search.call_args.args, ("is:unread", 5))
        self.assertEqual(search.call_args.kwargs, {"account": None})

        with patch.object(google_backend, "gmail_get", return_value={"id": "m1", "body": "b"}) as get:
            code, out, _ = self.run_cli("gmail", "get", "m1")
        self.assertEqual((code, json.loads(out)), (0, {"id": "m1", "body": "b"}))
        self.assertEqual(get.call_args.args, ("m1",))
        self.assertEqual(get.call_args.kwargs, {"account": None})

        with patch.object(google_backend, "gmail_labels", return_value=[{"id": "SENT", "name": "SENT", "type": "system"}]) as labels:
            code, out, _ = self.run_cli("gmail", "labels")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["id"], "SENT")
        labels.assert_called_once()

        with patch.object(google_backend, "gmail_send", return_value={"status": "sent", "id": "m1", "threadId": "t1"}) as send:
            code, out, _ = self.run_cli("gmail", "send", "--to", "a@example.com", "--subject", "Hi", "--body", "Body",
                                        "--cc", "c@example.com,d@example.com", "--html")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"status": "sent", "id": "m1", "threadId": "t1"})
        self.assertEqual(send.call_args.args, ("a@example.com", "Hi", "Body"))
        self.assertEqual(send.call_args.kwargs, {"cc": ["c@example.com", "d@example.com"], "bcc": [], "is_html": True})

        with patch.object(google_backend, "gmail_draft", return_value={"status": "draft", "draftId": "r1"}) as draft:
            code, out, _ = self.run_cli("gmail", "draft", "--to", "a@example.com", "--subject", "Hi", "--body", "Body",
                                        "--thread-id", "t1", "--html")
        self.assertEqual(code, 0)
        self.assertEqual(draft.call_args.args, ("a@example.com", "Hi", "Body"))
        self.assertEqual(draft.call_args.kwargs, {"thread_id": "t1", "is_html": True})

        with patch.object(google_backend, "gmail_modify_labels", return_value={"id": "m1", "labels": []}) as modify:
            code, out, _ = self.run_cli("gmail", "modify", "m1", "--add-labels", "A,B", "--remove-labels", "C")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"id": "m1", "labels": []})
        self.assertEqual(modify.call_args.kwargs, {"add": ["A", "B"], "remove": ["C"]})

    def test_gmail_reply_resolves_message_to_thread_and_recipient(self):
        self.use_backend("connector")
        original = {"threadId": "t1", "from": "Alex <alex@example.com>", "subject": "Hi"}
        with patch.object(google_backend, "gmail_get", return_value=original), \
                patch.object(google_backend, "gmail_reply", return_value={"status": "sent", "id": "m2", "threadId": "t1"}) as reply:
            code, out, err = self.run_cli("gmail", "reply", "m1", "--body", "Thanks")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["id"], "m2")
        self.assertEqual(reply.call_args.args, ("t1", "Thanks"))
        self.assertEqual(reply.call_args.kwargs, {"recipient": "alex@example.com", "is_html": False})

    def test_gmail_adapter_reports_errors_to_stderr_nonzero(self):
        with patch.object(google_backend, "gmail_search", side_effect=RuntimeError("boom")):
            code, out, err = self.run_cli("gmail", "search", "q")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("google_connector: RuntimeError: boom", err)
        code, out, err = self.run_cli("nonsense")
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")

    def test_calendar_commands_parse_and_print_json(self):
        with patch.object(google_backend, "calendar_list", return_value=[{"id": "e1"}]) as cal_list:
            code, out, err = self.run_cli("calendar", "list", "--start", "2026-12-15T00:00:00Z",
                                          "--end", "2026-12-16T00:00:00Z", "--max", "5", "--calendar", "cal")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), [{"id": "e1"}])
        self.assertEqual(cal_list.call_args.args,
                         ("cal", "2026-12-15T00:00:00Z", "2026-12-16T00:00:00Z", 5))

        with patch.object(google_backend, "calendar_get", return_value={"id": "e1", "summary": "S"}) as cal_get:
            code, out, _ = self.run_cli("calendar", "get", "e1", "--calendar", "cal")
        self.assertEqual((code, json.loads(out)), (0, {"id": "e1", "summary": "S"}))
        self.assertEqual(cal_get.call_args.args, ("cal", "e1"))

        with patch.object(google_backend, "calendar_create",
                          return_value={"id": "e2", "summary": "New", "htmlLink": "http://x"}) as cal_create:
            code, out, _ = self.run_cli("calendar", "create", "--summary", "New", "--start", "2026-12-17T10:00:00Z",
                                        "--end", "2026-12-17T11:00:00Z", "--location", "Room", "--description", "Notes",
                                        "--attendees", "a@example.com,b@example.com", "--calendar", "cal")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"status": "created", "id": "e2", "summary": "New", "htmlLink": "http://x"})
        self.assertEqual(cal_create.call_args.args[0], "cal")
        body = cal_create.call_args.args[1]
        self.assertEqual(body["summary"], "New")
        self.assertEqual(body["start"], {"dateTime": "2026-12-17T10:00:00Z"})
        self.assertEqual(body["end"], {"dateTime": "2026-12-17T11:00:00Z"})
        self.assertEqual(body["location"], "Room")
        self.assertEqual(body["description"], "Notes")
        self.assertEqual(body["attendees"], [{"email": "a@example.com"}, {"email": "b@example.com"}])

        with patch.object(google_backend, "calendar_patch", return_value={"id": "e1", "summary": "Patched"}) as cal_patch:
            code, out, _ = self.run_cli("calendar", "patch", "e1", "--calendar", "cal", "--summary", "Patched",
                                        "--description", "Desc", "--start", "2026-12-17T10:00:00Z",
                                        "--end", "2026-12-17T11:00:00Z", "--visibility", "private",
                                        "--transparency", "transparent",
                                        "--reminders", '{"useDefault": false, "overrides": []}',
                                        "--extended-properties", '{"private": {"k": "v"}}')
        self.assertEqual((code, json.loads(out)), (0, {"id": "e1", "summary": "Patched"}))
        self.assertEqual(cal_patch.call_args.args[:2], ("cal", "e1"))
        patch_body = cal_patch.call_args.args[2]
        self.assertEqual(patch_body["summary"], "Patched")
        self.assertEqual(patch_body["start"], {"dateTime": "2026-12-17T10:00:00Z"})
        self.assertEqual(patch_body["visibility"], "private")
        self.assertEqual(patch_body["reminders"], {"useDefault": False, "overrides": []})
        self.assertEqual(patch_body["extendedProperties"], {"private": {"k": "v"}})

        with patch.object(google_backend, "calendar_delete", return_value={"status": "deleted", "eventId": "e1"}) as cal_del:
            code, out, _ = self.run_cli("calendar", "delete", "e1", "--calendar", "cal")
        self.assertEqual((code, json.loads(out)), (0, {"status": "deleted", "eventId": "e1"}))
        self.assertEqual(cal_del.call_args.args, ("cal", "e1"))

    def test_calendar_list_defaults_window_when_times_omitted(self):
        with patch.object(google_backend, "calendar_list", return_value=[]) as cal_list:
            code, out, _ = self.run_cli("calendar", "list", "--max", "2")
        self.assertEqual((code, out.strip()), (0, "[]"))
        cal_id, start, end, max_results = cal_list.call_args.args
        self.assertEqual((cal_id, max_results), ("primary", 2))
        self.assertIn("T", start)
        self.assertIn("T", end)


if __name__ == "__main__":
    unittest.main()
