"""Security audit tests for the connector backend (hermetic, no network).

Covers: connector mode never opens Google credential files or reads mail app passwords; untrusted text
stays in files/data and never rides argv; connector errors and logs never leak bodies, subjects,
tokens, raw gateway detail or connect_url; authority refusals keep exit 5 and touch nothing; and the
committed connector fixtures/docs carry no secrets or real addresses.
"""
from __future__ import annotations

import ast
import builtins
import io
import json
import os
import re
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

try:
    from .test_connector_integration import ConnectorIntegrationCase, gmail_message
    from .test_text_files import INLINE
except ImportError:
    from test_connector_integration import ConnectorIntegrationCase, gmail_message
    from test_text_files import INLINE

import connector_bridge  # noqa: E402
import ea_calendar_block as calendar  # noqa: E402
import ea_decide  # noqa: E402
import ea_mail_gate  # noqa: E402
import gcal_full  # noqa: E402
import google_backend  # noqa: E402
import google_connector  # noqa: E402
import jobs  # noqa: E402
import meeting_prep_gate as prep  # noqa: E402
import ph_doctor  # noqa: E402
import phconf  # noqa: E402
import cli  # noqa: E402

SECRET = {
    "code": "CONNECTION_REQUIRED",
    "message": "SECRET_SUBJECT SECRET_BODY Connect this app to continue.",
    "family": "product",
    "connector": "gmail",
    "hint": "open SECRET_HINT",
    "status": 409,
    "request_id": "req-secret",
    "connect_url": "https://portal.example/connect/SECRET_LINK",
    "connection_id": "connection-secret",
}
LEAKS = ("SECRET_SUBJECT", "SECRET_BODY", "SECRET_HINT", "SECRET_LINK", "connection-secret",
         "portal.example/connect", "req-secret")

CONNECTOR_PATH_FILES = [
    "cli.py", "jobs.py", "scripts/connector_probe.py",
    "runtime/connector_bridge.py", "runtime/google_backend.py", "runtime/google_connector.py",
    "runtime/ea_calendar_block.py", "runtime/gcal_full.py", "runtime/ea_mail_gate.py",
    "runtime/radar_context.py", "runtime/ea_resolve.py", "runtime/ea_lookahead.py",
    "runtime/ea_health.py", "runtime/ph_doctor.py",
]


def executable_strings(path: Path) -> list[str]:
    """All string constants in code, skipping docstrings (prose may name credential files)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstrings.add(id(first.value))
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings]


class CredentialGuard:
    """Fail on any read or write of Google credential/token files while a connector flow runs."""

    def __init__(self, test: unittest.TestCase):
        self.test = test
        self.real_open = builtins.open
        self.real_io_open = io.open
        self.real_read_text = Path.read_text
        self.real_read_bytes = Path.read_bytes
        self.real_write_text = Path.write_text
        self.real_path_open = Path.open

    def check(self, value) -> None:
        name = str(value).lower()
        if ("google_token" in name or "client_secret" in name or name.endswith("credentials.json")
                or "oauth_client" in name or "google-workspace" in name):
            self.test.fail(f"credential/skill path touched in connector mode: {value}")

    def __enter__(self):
        guard = self
        real_open, real_io_open = self.real_open, self.real_io_open
        real_read_text, real_read_bytes = self.real_read_text, self.real_read_bytes
        real_write_text, real_path_open = self.real_write_text, self.real_path_open

        def guarded_open(file, *a, **k):
            guard.check(file)
            return real_open(file, *a, **k)

        def guarded_io_open(file, *a, **k):
            guard.check(file)
            return real_io_open(file, *a, **k)

        def guarded_read_text(self_path, *a, **k):
            guard.check(self_path)
            return real_read_text(self_path, *a, **k)

        def guarded_read_bytes(self_path, *a, **k):
            guard.check(self_path)
            return real_read_bytes(self_path, *a, **k)

        def guarded_write_text(self_path, *a, **k):
            guard.check(self_path)
            return real_write_text(self_path, *a, **k)

        def guarded_path_open(self_path, *a, **k):
            guard.check(self_path)
            return real_path_open(self_path, *a, **k)

        self.patches = [
            patch.object(builtins, "open", guarded_open),
            patch.object(io, "open", guarded_io_open),
            patch.object(Path, "read_text", guarded_read_text),
            patch.object(Path, "read_bytes", guarded_read_bytes),
            patch.object(Path, "write_text", guarded_write_text),
            patch.object(Path, "open", guarded_path_open),
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


class ConnectorSecurityTests(ConnectorIntegrationCase):
    def test_connector_mode_never_reads_credentials_or_mail_app_passwords(self):
        secret_calls = []

        def secret_reader(name, default=None):
            secret_calls.append(name)
            if str(name).startswith("PROACTIVE_MAIL_"):
                raise AssertionError("connector mode read a mail app password")
            return ""

        self.patch_doctor_environment()
        now = datetime.now(timezone.utc)
        self.client.inbox_messages = [gmail_message("m-sec", now - timedelta(minutes=3))]
        start = (now + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        with CredentialGuard(self), patch.object(phconf, "secret", side_effect=secret_reader):
            self.assertEqual(cli.detect().get("google.backend"), "connector")
            self.assertEqual(ph_doctor.check_mail(phconf.CFG), (True, "Google connector"))
            self.assertIs(ph_doctor.report()["checks"]["mail"]["ok"], True)
            gate = self.gate()
            self.assertIs(gate["wakeAgent"], True)
            self.assertTrue(google_backend.gmail_search("in:inbox", 2))
            self.assertIsInstance(google_backend.calendar_list("primary", start.isoformat(), end.isoformat(), 5), list)
            rows = gcal_full.events(start.isoformat(), end.isoformat(), "primary", 5)
            self.assertIsInstance(rows, list)
            result, code, _ = self.run_calendar("create", "--key", "ea:guard", "--title", "Guard",
                                                "--start", start.isoformat(), "--end", end.isoformat())
            self.assertEqual((code, result["status"]), (0, "created"))
            deleted, del_code, _ = self.run_calendar("delete", "--key", "ea:guard")
            self.assertEqual((del_code, deleted["status"]), (0, "deleted"))
        self.assertTrue(all(not name.startswith("PROACTIVE_MAIL_") for name in secret_calls), secret_calls)

    def test_connector_code_has_no_credential_paths_or_secret_opens(self):
        forbidden = ("google_token", "client_secret", "credentials.json", "oauth_client")
        for rel in CONNECTOR_PATH_FILES:
            with self.subTest(path=rel):
                strings = executable_strings(ROOT / rel)
                hits = [s for s in strings if any(word in s.lower() for word in forbidden)]
                self.assertEqual(hits, [])
                self.assertEqual([s for s in strings if "PROACTIVE_MAIL_" in s], [])
        # connect_url is stored only by the bridge (as an exception attribute) and never embedded in a message.
        for path in sorted((RUNTIME).glob("*.py")) + [ROOT / "cli.py", ROOT / "jobs.py"]:
            strings = executable_strings(path)
            if path.name != "connector_bridge.py":
                self.assertEqual([s for s in strings if "connect_url" in s], [], path.name)
        # No connector-path module calls phconf.secret directly.
        for rel in CONNECTOR_PATH_FILES:
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotRegex(src, r"phconf\.secret\s*\(", rel)

    def test_errors_and_logs_never_leak_detail_connect_url_or_mail_content(self):
        # Bridge-level safe message and repr; attributes keep the values but never print them.
        self.client.error = dict(SECRET)
        with self.assertRaises(connector_bridge.ConnectorOwnerActionError) as caught:
            connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {})
        exc = caught.exception
        self.assertEqual(exc.connect_url, SECRET["connect_url"])
        self.assertEqual(exc.detail, SECRET["message"])
        for leak in LEAKS:
            self.assertNotIn(leak, str(exc))
            self.assertNotIn(leak, repr(exc))
            self.assertNotIn(leak, "".join(map(str, exc.args)))

        # Doctor note, mail gate log/cursor, calendar error result, CLI adapters: all safe.
        self.patch_doctor_environment()
        ok, note = ph_doctor.check_mail(phconf.CFG)
        self.assertFalse(ok)
        for leak in LEAKS:
            self.assertNotIn(leak, note)

        self.client.inbox_messages = [gmail_message("m-sec", datetime.now(timezone.utc) - timedelta(minutes=3))]
        gate = self.gate()
        self.assertEqual(gate.get("wakeAgent"), False)

        start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
        result, code, _ = self.run_calendar("create", "--key", "ea:err", "--title", "Err",
                                            "--start", start.isoformat(),
                                            "--end", (start + timedelta(minutes=30)).isoformat())
        self.assertEqual(code, 4)
        self.assertEqual((result["status"], result["error_kind"]), ("error", "owner_actionable"))
        dumped = json.dumps(result)
        for leak in LEAKS:
            self.assertNotIn(leak, dumped)

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            cli_code = google_connector.main(["gmail", "search", "q"])
        self.assertEqual((cli_code, out.getvalue()), (1, ""))
        self.assertNotIn("Traceback", err.getvalue())

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            gcal_code = gcal_full.main(["--start", start.isoformat(), "--end", start.isoformat()])
        self.assertEqual((gcal_code, out.getvalue()), (1, ""))
        self.assertNotIn("Traceback", err.getvalue())

        # All files the runs wrote (cursor, run logs) are free of details/connect_url.
        for path in self.tmp.rglob("*"):
            if path.is_file() and path.suffix in (".json", ".jsonl"):
                text = path.read_text(encoding="utf-8")
                for leak in LEAKS:
                    self.assertNotIn(leak, text, f"{leak} leaked into {path.name}")

        # Vendor gateway detail with a mail subject/body is also never echoed.
        self.client.error = {"code": "PROVIDER_ERROR", "message": "SECRET_SUBJECT SECRET_BODY",
                             "family": "backend", "connector": "gmail", "status": 502}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            cli_code = google_connector.main(["gmail", "search", "q"])
        self.assertEqual(cli_code, 1)
        for leak in ("SECRET_SUBJECT", "SECRET_BODY"):
            self.assertNotIn(leak, out.getvalue() + err.getvalue())

    def test_untrusted_text_stays_literal_data_and_never_rides_argv(self):
        marker = self.tmp / "PWNED"
        payload = (f"Train $(touch {marker}) `touch {marker}2` \"quoted\" 'single' ; echo $HOME & | > out")
        title_file, notes_file = self.tmp / "title.txt", self.tmp / "notes.txt"
        title_file.write_text(payload + "\n", encoding="utf-8")
        notes_file.write_text(payload + "\n", encoding="utf-8")
        start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
        result, code, _ = self.run_calendar(
            "create", "--key", "ea:text", "--title-file", str(title_file),
            "--start", start.isoformat(), "--end", (start + timedelta(minutes=30)).isoformat(),
            "--notes-file", str(notes_file))
        self.assertEqual((code, result["title"]), (0, payload))
        args = self.client.calls_for("GOOGLECALENDAR_CREATE_EVENT", "googlecalendar")[0]
        self.assertEqual(args["summary"], payload)
        self.assertEqual(args["description"], payload + "\n\nSet by Proactive Hermes.")
        self.assertFalse(marker.exists())
        self.assertFalse(Path(str(marker) + "2").exists())

        # Connector response text is data: it is returned literally, never evaluated or run.
        self.client.add_event("evil", payload, start, start + timedelta(minutes=30),
                              description=payload, location=payload,
                              attendees=[{"email": "guest@example.com", "displayName": "Guest",
                                          "responseStatus": "accepted"}],
                              extendedProperties={"private": {"proactive_hermes_key": "ea:evil",
                                                              "created_by": "someone-else"}})
        mine, mine_code, _ = self.run_calendar("mine", "--days", "2")
        self.assertEqual((mine_code, mine["status"]), (0, "ok"))
        self.assertIn(payload, {block["title"] for block in mine["blocks"]})
        rows = gcal_full.events(start.isoformat(), (start + timedelta(minutes=30)).isoformat(), "primary", 5)
        evil = next(row for row in rows if row["id"] == "evil")
        self.assertEqual((evil["summary"], evil["description"], evil["location"]), (payload, payload, payload))
        candidate = prep.candidate(evil)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["description"], payload)
        self.assertFalse(marker.exists())
        self.assertFalse(Path(str(marker) + "2").exists())

        # Connector-mode prompts keep every untrusted text option in a file flag.
        cfg = cli.base_config("juan")
        self.assertEqual(cfg["google"]["backend"], "connector")
        with patch.object(jobs.phconf, "CFG", cfg):
            rendered = {job["key"]: jobs.prompt_for(job, cfg) for job in jobs.JOBS}
        for path in [*(ROOT / "prompts").glob("*.md"), *(ROOT / "skills").rglob("*.md")]:
            rendered[str(path.relative_to(ROOT))] = path.read_text(encoding="utf-8")
        for name, text in rendered.items():
            with self.subTest(prompt=name):
                self.assertEqual(INLINE.findall(text), [])
                if name in ("MAIL_TOOLS", "CALENDAR_TOOLS") or "google_connector.py" in text:
                    self.assertNotIn("google_api.py", text)

    def test_authority_refusals_keep_exit_5_log_and_touch_nothing(self):
        self.configure(
            owner={"name": "Alex"}, timezone="UTC", google={"backend": "connector"},
            mail={"gmail_api": True, "himalaya_accounts": []},
            calendar={"enabled": True, "id": "primary"},
            authority={"never": ["calendar_blocks", "cleanup"]},
        )
        start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        self.client.add_event("own", "Own block", start, end, visibility="private",
                              extendedProperties={"private": {"proactive_hermes_key": "ea:kept",
                                                              "created_by": "proactive-hermes"}})
        for argv in (
            ("create", "--key", "ea:kept", "--title", "Changed", "--start", start.isoformat(),
             "--end", end.isoformat()),
            ("alert", "--key", "ea:alert:kept", "--title", "Alert", "--at", start.isoformat()),
            ("delete", "--key", "ea:kept"),
        ):
            with self.subTest(command=argv[0]):
                result, code, _ = self.run_calendar(*argv)
                self.assertEqual((code, result["status"]), (5, "not_allowed"))
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.client.events["own"]["summary"], "Own block")
        self.assertEqual(self.client.events["own"]["status"], "confirmed")
        rows = self.log_rows()
        self.assertEqual({row["kind"] for row in rows}, {"calendar_not_allowed"})
        self.assertEqual([row["key"] for row in rows], ["ea:kept", "ea:alert:kept", "ea:kept"])


class CommittedContentSecurityTests(unittest.TestCase):
    SECRET_PATTERNS = (
        r"ya29\.[A-Za-z0-9._-]{10,}", r"sk-[A-Za-z0-9]{10,}", r"AIza[0-9A-Za-z_-]{10,}",
        r"ghp_[A-Za-z0-9]{10,}", r"Bearer\s+[A-Za-z0-9._-]{12,}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
        r"refresh_token", r"client_secret", r"xox[baprs]-[A-Za-z0-9-]{10,}",
    )
    ALLOWED_EMAIL_DOMAIN = re.compile(r"@(?:[A-Za-z0-9-]+\.)*example(?:\.com|\.org|\.net)?$|"
                                      r"@(?:domain\.com|group\.calendar\.google\.com|group\.v\.calendar\.google\.com)$")

    def files(self):
        return [*sorted((ROOT / "tests" / "fixtures" / "connectors").glob("*")),
                ROOT / "docs" / "connector-contract.md", ROOT / "README.md",
                ROOT / "after-install.md", ROOT / "tests" / "fixtures" / "connectors" / "README.md",
                *sorted((ROOT / "skills").rglob("*.md"))]

    def test_no_secret_tokens_or_real_addresses_in_committed_connector_fixtures_and_docs(self):
        for path in self.files():
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern in self.SECRET_PATTERNS:
                self.assertEqual(re.findall(pattern, text), [], f"{pattern} in {path.relative_to(ROOT)}")
            emails = set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text))
            bad = sorted(email for email in emails if not self.ALLOWED_EMAIL_DOMAIN.search("@" + email.split("@", 1)[1]))
            self.assertEqual(bad, [], f"real-looking address in {path.relative_to(ROOT)}")
            # No real owner connect action links (placeholders start with EXAMPLE).
            links = re.findall(r"portal\.nousresearch\.com/connect/([A-Za-z0-9_-]+)", text)
            self.assertTrue(all(link.startswith("EXAMPLE") for link in links), path.relative_to(ROOT))


if __name__ == "__main__":
    unittest.main()
