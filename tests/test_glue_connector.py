"""Hermetic connector-mode tests for the glue/setup stream (no network, no Hermes install)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(RUNTIME))

import cli  # noqa: E402
import connector_bridge  # noqa: E402
import ea_lookahead as la  # noqa: E402
import jobs  # noqa: E402
import mail_idle as mi  # noqa: E402
import ph_doctor  # noqa: E402
import phconf  # noqa: E402


class GlueBase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "profiles" / "example"
        self.state = self.root / "state"
        self.config = self.root / "config.json"
        self.enterContext(patch.dict(os.environ, HERMES_HOME=str(self.home)))
        self.enterContext(patch.object(phconf, "config_path", return_value=self.config))
        self.enterContext(patch.object(phconf, "state_dir",
                                       side_effect=lambda: self.state.mkdir(mode=0o700, exist_ok=True) or self.state))
        self.enterContext(patch.object(phconf, "hermes_home", return_value=self.home))
        self.configure()

    def configure(self, **config):
        cfg = phconf.merge(phconf.DEFAULTS, {"owner": {"name": "Alex"}, **config})
        self.enterContext(patch.object(phconf, "CFG", cfg))
        return cfg


class CliDetectionTests(GlueBase):
    def test_connector_probes_are_read_only_and_short(self):
        calls = []

        def fake(connector, tool, arguments=None, timeout=None):
            calls.append((connector, tool, arguments, timeout))
            return {"labels": []}

        with patch.object(connector_bridge, "call_connector", side_effect=fake):
            found = cli.detect_connectors()
        self.assertEqual(found, {"gmail": True, "calendar": True})
        self.assertEqual([(c, t) for c, t, _a, _t in calls],
                         [("gmail", "GMAIL_LIST_LABELS"), ("googlecalendar", "GOOGLECALENDAR_LIST_CALENDARS")])
        self.assertTrue(all(a in ({}, None) for _c, _t, a, _to in calls))
        self.assertTrue(all(0 < timeout <= 10 for _c, _t, _a, timeout in calls))

    def test_detect_sets_gmail_gate_and_connector_backend_without_google_api(self):
        def fake(connector, tool, arguments=None, timeout=None):
            if connector == "gmail":
                return {}
            raise connector_bridge.ConnectorOwnerActionError("CONNECTION_REQUIRED", connector=connector, tool=tool)

        with patch.object(connector_bridge, "call_connector", side_effect=fake), \
                patch.object(phconf, "google_api", return_value=Path("/nonexistent/google_api.py")):
            found = cli.detect()
        self.assertIs(found.get("mail.gmail_api"), True)
        self.assertEqual(found.get("google.backend"), "connector")

    def test_detect_fails_open_when_bridge_is_unavailable(self):
        with patch.object(connector_bridge, "call_connector", side_effect=ImportError("no Hermes")), \
                patch.object(phconf, "google_api", return_value=Path("/nonexistent/google_api.py")):
            found = cli.detect()
        self.assertNotIn("mail.gmail_api", found)
        self.assertNotIn("google.backend", found)

    def test_skill_google_api_still_sets_the_gmail_gate(self):
        script = self.root / "google_api.py"
        script.write_text("")
        with patch.object(cli, "detect_connectors", return_value={"gmail": False, "calendar": False}), \
                patch.object(phconf, "google_api", return_value=script):
            found = cli.detect()
        self.assertIs(found.get("mail.gmail_api"), True)
        self.assertNotIn("google.backend", found)


class SetupAnswerTests(GlueBase):
    def test_question_is_present_with_google_backend_kind(self):
        questions = {path: (text, kind, default) for path, text, default, kind in cli.QUESTIONS}
        text, kind, default = questions["google.backend"]
        self.assertEqual(kind, "google_backend")
        self.assertEqual(default, "google.backend")
        self.assertIn("Nous Portal", text)
        self.assertIn("google-workspace skill", text)
        self.assertEqual([p for p, *_ in cli.QUESTIONS].index("google.backend"),
                         [p for p, *_ in cli.QUESTIONS].index("mail.gmail_api") + 1)

    def test_yes_no_and_aliases_parse_to_connector_or_skill(self):
        for raw, want in (("y", "connector"), ("yes", "connector"), ("YES", "connector"), ("true", "connector"),
                          ("1", "connector"), ("connector", "connector"),
                          ("n", "skill"), ("no", "skill"), ("false", "skill"), ("0", "skill"), ("skill", "skill")):
            with self.subTest(raw=raw):
                cfg = cli.apply_answers(cli.base_config("custom"), {"google.backend": raw})
                self.assertEqual(cfg["google"]["backend"], want)

    def test_invalid_google_backend_answer_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "google.backend"):
            cli.apply_answers(cli.base_config("custom"), {"google.backend": "maybe"})
        with self.assertRaisesRegex(ValueError, "google.backend"):
            cli.apply_answers(cli.base_config("custom"), {"google": {"backend": "bogus"}})

    def test_juan_preset_defaults_to_connector_and_answers_can_opt_out(self):
        cfg = cli.base_config("juan")
        self.assertEqual(cfg["google"]["backend"], "connector")
        self.assertIs(cfg["mail"]["gmail_api"], True)
        self.assertEqual(cli.apply_answers(cfg, {"google.backend": "no"})["google"]["backend"], "skill")
        self.assertEqual(cli.apply_answers(cli.base_config("juan"), {})["google"]["backend"], "connector")

    def test_existing_answers_without_google_backend_keep_default_compatibility(self):
        cfg = cli.apply_answers(cli.base_config("custom"), {"owner.name": "Alex", "mail.gmail_api": "y"})
        self.assertEqual(cfg["google"]["backend"], "skill")
        self.assertIs(cfg["mail"]["gmail_api"], True)


class DoctorConnectorTests(GlueBase):
    def test_connector_mail_checks_gmail_and_calendar(self):
        cfg = self.configure(google={"backend": "connector"}, mail={"gmail_api": True}, calendar={"enabled": True})
        calls = []

        def fake(connector, tool, arguments=None, timeout=None):
            calls.append((connector, tool, timeout))
            return {}

        with patch.object(connector_bridge, "call_connector", side_effect=fake):
            ok, note = ph_doctor.check_mail(cfg)
        self.assertTrue(ok)
        self.assertEqual(note, "Google connector")
        self.assertEqual([(c, t) for c, t, _ in calls],
                         [("gmail", "GMAIL_LIST_LABELS"), ("googlecalendar", "GOOGLECALENDAR_LIST_CALENDARS")])
        self.assertTrue(all(t <= 10 for _c, _t, t in calls))

    def test_gmail_only_connector_does_not_call_calendar(self):
        cfg = self.configure(google={"backend": "connector"}, mail={"gmail_api": True}, calendar={"enabled": False})
        calls = []
        with patch.object(connector_bridge, "call_connector",
                          side_effect=lambda c, t, a=None, timeout=None: calls.append((c, t)) or {}):
            self.assertEqual(ph_doctor.check_mail(cfg), (True, "Google connector"))
        self.assertEqual(calls, [("gmail", "GMAIL_LIST_LABELS")])

    def test_owner_actionable_failure_asks_to_reconnect_without_leaking_detail(self):
        cfg = self.configure(google={"backend": "connector"}, mail={"gmail_api": True}, calendar={"enabled": False})
        error = connector_bridge.ConnectorOwnerActionError(
            "CONNECTION_REQUIRED", connector="gmail", tool="GMAIL_LIST_LABELS",
            detail="SECRET body should not leak", connect_url="https://portal.example/connect/SECRETLINK",
            connection_id="connection-secret")
        with patch.object(connector_bridge, "call_connector", side_effect=error):
            ok, note = ph_doctor.check_mail(cfg)
        self.assertFalse(ok)
        self.assertIn("reconnect Google connector", note)
        for leak in ("SECRET", "portal.example", "connection-secret", "body should not leak"):
            self.assertNotIn(leak, note)

    def test_gateway_fault_uses_desk_fault_wording(self):
        cfg = self.configure(google={"backend": "connector"}, mail={"gmail_api": True}, calendar={"enabled": False})
        error = connector_bridge.ConnectorGatewayFault(
            "PROVIDER_ERROR", connector="gmail", tool="GMAIL_LIST_LABELS", detail="vendor body SECRET")
        with patch.object(connector_bridge, "call_connector", side_effect=error):
            ok, note = ph_doctor.check_mail(cfg)
        self.assertFalse(ok)
        self.assertIn("gateway fault", note)
        self.assertIn("desk", note)
        self.assertNotIn("SECRET", note)

    def test_report_keeps_ready_semantics_while_failing_closed_on_mail(self):
        self.configure(google={"backend": "connector"}, mail={"gmail_api": True}, calendar={"enabled": False})
        error = connector_bridge.ConnectorOwnerActionError("CONNECTION_REQUIRED", connector="gmail",
                                                           tool="GMAIL_LIST_LABELS")
        with patch.object(connector_bridge, "call_connector", side_effect=error), \
                patch.object(ph_doctor, "check_gateway", return_value=(True, "running")), \
                patch.object(ph_doctor, "check_bot_chat", return_value=(True, "found")), \
                patch.object(ph_doctor, "check_say_job", return_value=(True, "0123456789ab")), \
                patch.object(ph_doctor, "check_mobile", return_value=(True, "phone paired")):
            rep = ph_doctor.report()
        self.assertTrue(rep["ready"])                    # gateway + say job, unchanged
        self.assertFalse(rep["checks"]["mail"]["ok"])
        self.assertIn("reconnect Google connector", rep["checks"]["mail"]["note"])
        self.assertIn("Google connector", rep["checks"]["mail"]["fix"])
        self.assertIn("google-workspace", rep["checks"]["mail"]["fix"])
        self.assertIn("himalaya", rep["checks"]["mail"]["fix"])

    def test_skill_backend_mail_check_is_unchanged(self):
        cfg = self.configure(google={"backend": "skill"}, mail={"gmail_api": False, "himalaya_accounts": []})
        with patch.object(phconf, "google_api", return_value=Path("/nonexistent/google_api.py")):
            self.assertEqual(ph_doctor.check_mail(cfg), (False, ""))
        cfg = self.configure(google={"backend": "skill"}, mail={"gmail_api": False, "himalaya_accounts": ["work"]})
        with patch.object(phconf, "google_api", return_value=Path("/nonexistent/google_api.py")):
            self.assertEqual(ph_doctor.check_mail(cfg), (True, ""))


class JobsToolsConnectorTests(GlueBase):
    def test_connector_mode_points_prompts_at_google_connector_cli(self):
        cfg = self.configure(google={"backend": "connector"}, mail={"gmail_api": True},
                             calendar={"enabled": True, "id": "primary"})
        out = jobs.tools(cfg)
        self.assertIn(str(RUNTIME / "google_connector.py"), out["MAIL_TOOLS"])
        self.assertIn(str(RUNTIME / "google_connector.py"), out["CALENDAR_TOOLS"])
        self.assertNotIn("google_api.py", out["MAIL_TOOLS"] + out["CALENDAR_TOOLS"])
        self.assertIn('gmail search "<query>"', out["MAIL_TOOLS"])
        self.assertIn("gmail get <id>", out["MAIL_TOOLS"])
        self.assertIn("calendar list --start ISO --end ISO --max 40", out["CALENDAR_TOOLS"])

    def test_skill_mode_keeps_google_api_cli_path(self):
        script = self.root / "google_api.py"
        cfg = self.configure(google={"backend": "skill"}, mail={"gmail_api": True},
                             calendar={"enabled": True, "id": "primary"})
        with patch.object(phconf, "google_api", return_value=script):
            out = jobs.tools(cfg)
        self.assertIn(str(script), out["MAIL_TOOLS"])
        self.assertIn(str(script), out["CALENDAR_TOOLS"])

    def test_cfg_backend_wins_before_setup_publishes_global_config(self):
        # During setup jobs.apply(cfg) renders prompts before phconf.CFG is replaced with cfg.
        self.assertEqual(phconf.CFG["google"]["backend"], "skill")
        cfg = phconf.merge(phconf.CFG, {"google": {"backend": "connector"}, "mail": {"gmail_api": True}})
        out = jobs.tools(cfg)
        self.assertIn(str(RUNTIME / "google_connector.py"), out["MAIL_TOOLS"])


class LookaheadConnectorTests(GlueBase):
    NOW = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)

    def test_google_uses_connector_cli_and_parses_connector_shapes(self):
        self.configure(google={"backend": "connector"}, owner={"name": "Alex", "work_emails": ["alex@acme.example"]},
                       calendar={"enabled": True, "id": "primary"})
        events = [{"id": "ev1", "summary": "Card night", "status": "confirmed", "location": "Game Shop 3",
                   "description": "", "start": {"dateTime": "2026-11-28T18:00:00+00:00", "timeZone": "UTC"},
                   "end": {"dateTime": "2026-11-28T21:00:00+00:00", "timeZone": "UTC"}}]
        mails = [{"id": "m1", "threadId": "t1", "from": "Rail <noreply@vr.fi>", "to": "alex@acme.example",
                  "subject": "Your tickets 27.11. Berlin – Hamburg (23:10 - 1:10)",
                  "date": "2026-11-24T10:00:00Z", "labels": ["INBOX"], "snippet": "snippet"}]
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[2:4] == ["calendar", "list"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(events), "")
            if cmd[2:4] == ["gmail", "search"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(mails), "")
            raise AssertionError(f"unexpected Google CLI call: {cmd}")

        with patch.object(la.subprocess, "run", side_effect=fake_run):
            cal_rows = la.fetch_calendar(self.NOW, None)
            mail_rows = la.fetch_mail(None)
        self.assertEqual([c[1] for c in calls], [str(RUNTIME / "google_connector.py")] * 2)
        self.assertEqual([c[2:4] for c in calls], [["calendar", "list"], ["gmail", "search"]])
        items = la.calendar_items(cal_rows, self.NOW)
        self.assertEqual(items[0]["key"], "la:cal:ev1")
        self.assertEqual(items[0]["start"], datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc))
        mail_items = la.mail_items(mail_rows, self.NOW)
        self.assertEqual(mail_items[0]["sources"], ["gmail:alex@acme.example:m1"])
        self.assertEqual(mail_items[0]["type"], "train")

    def test_google_cli_errors_are_wrapped_without_payloads(self):
        self.configure(google={"backend": "connector"})
        done = subprocess.CompletedProcess([], 1, stdout="",
                                           stderr="google_connector: ConnectorOwnerActionError: "
                                                  "Google connector is not connected; reconnect Google connector.")
        with patch.object(la.subprocess, "run", return_value=done):
            with self.assertRaises(la.SourceError) as caught:
                la.fetch_mail(None)
        self.assertIn("exit 1", str(caught.exception))
        self.assertIn("reconnect Google connector", str(caught.exception))


class HealthConnectorTests(GlueBase):
    def setUp(self):
        super().setUp()
        self.clock = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        spec = importlib.util.spec_from_file_location("test_glue_ea_health", RUNTIME / "ea_health.py")
        self.health = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.health)
        self.enterContext(patch.object(self.health, "now", return_value=self.clock))

    def test_connector_owner_actionable_maps_to_owner_reconnect_wording(self):
        self.configure(google={"backend": "connector"}, calendar={"enabled": True}, owner={"name": "Alex"})
        with patch.object(self.health.subprocess, "run") as run:
            run.return_value.stdout = json.dumps({"status": "error", "error_kind": "owner_actionable",
                                                  "error": "CONNECTION_REQUIRED"})
            self.health.check_google()
        self.assertEqual(list(self.health.faults.values()), [
            ("owner", "Alex, reconnect the Google connector so I can read and block time on your calendar."),
        ])

    def test_connector_gateway_or_transient_failure_is_a_desk_fault(self):
        self.configure(google={"backend": "connector"}, calendar={"enabled": True}, owner={"name": "Alex"})
        for kind, err in (("desk_fault", "PROVIDER_ERROR 502"), ("plugin_fault", "TOOL_NOT_FOUND"),
                          ("", "PROVIDER_TIMEOUT after 60s")):
            with self.subTest(kind=kind):
                self.health.faults.clear()
                with patch.object(self.health.subprocess, "run") as run:
                    run.return_value.stdout = json.dumps({"status": "error", "error_kind": kind, "error": err})
                    self.health.check_google()
                self.assertEqual(list(self.health.faults.values()), [("desk", "Google calendar read failing")])

    def test_connector_owner_message_without_kind_still_maps_to_owner(self):
        self.configure(google={"backend": "connector"}, calendar={"enabled": True}, owner={"name": "Alex"})
        with patch.object(self.health.subprocess, "run") as run:
            run.return_value.stdout = json.dumps({"status": "error", "error": "reconnect Google connector"})
            self.health.check_google()
        self.assertEqual(list(self.health.faults.values()), [
            ("owner", "Alex, reconnect the Google connector so I can read and block time on your calendar."),
        ])

    def _cursor(self, **last_seen_hours):
        accounts = {"gmail": {"last_seen": (self.clock - timedelta(hours=last_seen_hours["gmail"])).isoformat(),
                              "folders": {"INBOX": {"floor_id": "1"}}}}
        for name, hours in last_seen_hours.items():
            if name != "gmail":
                accounts[name] = {"last_seen": (self.clock - timedelta(hours=hours)).isoformat()}
        (self.state / "email_cursor.json").write_text(json.dumps({"checked_at": self.clock.isoformat(),
                                                                    "accounts": accounts}))

    def test_cursor_accounts_include_the_connector_gmail_account(self):
        self.configure(google={"backend": "connector"}, mail={"gmail_api": True, "himalaya_accounts": []})
        self._cursor(gmail=4)
        self.health.check_cursor_accounts()
        self.assertEqual(list(self.health.faults.values()),
                         [("desk", "mail radar has not read gmail account for 3h")])
        self.assertNotIn("@", json.dumps(self.health.faults))

    def test_cursor_accounts_fresh_connector_account_is_fine(self):
        self.configure(google={"backend": "connector"}, mail={"gmail_api": True, "himalaya_accounts": []})
        self._cursor(gmail=1)
        self.health.check_cursor_accounts()
        self.assertEqual(self.health.faults, {})

    def test_cursor_accounts_skip_connector_account_in_skill_mode_or_gate_off(self):
        self._cursor(gmail=4)
        for cfg in ({"google": {"backend": "skill"}, "mail": {"gmail_api": True}},
                    {"google": {"backend": "connector"}, "mail": {"gmail_api": False}}):
            with self.subTest(cfg=cfg):
                self.configure(**cfg)
                self.health.faults.clear()
                self.health.check_cursor_accounts()
                self.assertEqual(self.health.faults, {})

    def test_cursor_accounts_do_not_double_count_himalaya_named_gmail(self):
        self.configure(google={"backend": "connector"}, mail={"gmail_api": True, "himalaya_accounts": ["gmail"]})
        self._cursor(gmail=4)
        self.health.check_cursor_accounts()
        self.assertEqual(list(self.health.faults.values()),
                         [("desk", "mail radar has not read acct#1 for 3h")])


class MailIdleConnectorTests(GlueBase):
    def test_connector_row_replaces_gmail_api_and_keeps_himalaya_push_rows(self):
        cfg = self.configure(google={"backend": "connector"},
                             mail={"gmail_api": True, "himalaya_accounts": ["icloud"]})
        registry = phconf.data_dir() / "jobs.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({"mail_radar": "abcdef012345"}))
        now = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
        with patch.object(mi, "_cron_list", return_value="  abcdef012345 [active]"), \
                patch.object(mi, "plugin_settings", return_value={}):
            rep = mi.push_report(cfg, now=now, path=self.root / "none.json")
        self.assertNotIn("Gmail API", rep)
        row = rep["Google connector"]
        self.assertEqual(row["mode"], "15 min checks")
        self.assertIn("Google connector", row["reason"])
        self.assertIn("15 min checks", row["reason"])
        self.assertIn("app password", row["reason"])
        self.assertIn("Nothing to do", row["next"])
        self.assertEqual(rep["himalaya account icloud"]["mode"], "15 min checks")
        self.assertNotIn("@", json.dumps(rep))

    def test_skill_mode_keeps_gmail_api_row(self):
        cfg = self.configure(google={"backend": "skill"},
                             mail={"gmail_api": True, "himalaya_accounts": ["icloud"]})
        registry = phconf.data_dir() / "jobs.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({"mail_radar": "abcdef012345"}))
        now = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
        with patch.object(mi, "_cron_list", return_value="  abcdef012345 [active]"), \
                patch.object(mi, "plugin_settings", return_value={}):
            rep = mi.push_report(cfg, now=now, path=self.root / "none.json")
        self.assertIn("Gmail API", rep)
        self.assertNotIn("Google connector", rep)
        self.assertEqual(rep["Gmail API"]["mode"], "15 min checks")


if __name__ == "__main__":
    unittest.main()
