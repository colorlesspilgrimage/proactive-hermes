"""Offline tests for the connector bridge (no Hermes install, no network)."""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1] / "runtime"
sys.path.insert(0, str(RUNTIME))
import connector_bridge  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "connectors"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def vendor_payload(name: str):
    return fixture(name)[0]["data"]["data"]


class FakeClient:
    def __init__(self, result=None, exc=None, delay: float = 0.0):
        self.result = result
        self.exc = exc
        self.delay = delay
        self.calls = []

    def execute(self, planned):
        self.calls.append(list(planned))
        if self.delay:
            time.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.result


class FakeGatewayAuthError(Exception):
    def __init__(self, message, *, code="AUTH_ERROR", status=401, request_id=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.request_id = request_id


class FakeGatewayUnavailable(Exception):
    def __init__(self, message, *, code="NO_ORIGIN", status=None, request_id=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.request_id = request_id


class FakeToolGatewayError(Exception):
    def __init__(self, message, *, code="TRANSPORT_ERROR", status=None, request_id=None, retryable=False):
        super().__init__(message)
        self.code = code
        self.status = status
        self.request_id = request_id
        self.retryable = retryable


class FakeRateLimited(FakeToolGatewayError):
    def __init__(self, message, *, retry_after=5.0, code="RATE_LIMITED", **kw):
        super().__init__(message, code=code, **kw)
        self.retry_after = retry_after


class SuccessEnvelopeTests(unittest.TestCase):
    def test_bare_list_and_nested_response_data_payloads(self):
        cases = [
            ("gmail_labels.json", "gmail", "GMAIL_LIST_LABELS", {}, lambda p: p["labels"][0]["id"] == "CHAT"),
            ("calendar_patch_event.json", "googlecalendar", "GOOGLECALENDAR_PATCH_EVENT", {},
             lambda p: p["id"] == "probe1a2b3c4d5e6f7g8h9j0"),
            ("calendar_create_event.json", "googlecalendar", "GOOGLECALENDAR_CREATE_EVENT", {},
             lambda p: p["response_data"]["id"] == "probe1a2b3c4d5e6f7g8h9j0"),
            ("calendar_delete_event.json", "googlecalendar", "GOOGLECALENDAR_DELETE_EVENT", {},
             lambda p: p["response_data"]["status"] == "success"),
        ]
        for name, connector, tool, args, check in cases:
            with self.subTest(fixture=name):
                client = FakeClient(fixture(name))
                payload = connector_bridge.call_connector(connector, tool, args, client=client)
                self.assertTrue(check(payload), payload)

    def test_planned_call_fields_and_name_strip(self):
        client = FakeClient(fixture("gmail_labels.json"))
        args = {"user_id": "me"}
        connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", args, client=client)
        plan = client.calls[0][0]
        self.assertEqual((plan.position, plan.connector, plan.tool), (0, "gmail", "GMAIL_LIST_LABELS"))
        self.assertEqual(plan.name, "connectors__gmail__LIST_LABELS")
        self.assertEqual(plan.arguments, {"user_id": "me"})
        self.assertIsNot(plan.arguments, args)
        self.assertNotIn(plan, ())

    def test_bare_envelope_without_successful_flag_is_accepted(self):
        client = FakeClient([{"data": {"labels": [{"id": "INBOX"}]}, "error": None}])
        payload = connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, client=client)
        self.assertEqual(payload, {"labels": [{"id": "INBOX"}]})

    def test_success_false_and_empty_results_fail_closed(self):
        for result in ([], [{"data": {"successful": False, "data": {}}, "error": None}],
                       [{"data": None, "error": None}], [{"data": {"successful": True}, "error": None}]):
            with self.subTest(result=result):
                with self.assertRaises(connector_bridge.ConnectorGatewayFault):
                    connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, client=FakeClient(result))


class PerCallErrorTests(unittest.TestCase):
    def test_connection_required_is_owner_actionable_and_hides_connect_url(self):
        error = fixture("error_connection_required.json")[0]["error"]
        with self.assertRaises(connector_bridge.ConnectorOwnerActionError) as caught:
            connector_bridge.call_connector("notion", "NOTION_SEARCH_NOTION_PAGE", {},
                                            client=FakeClient(fixture("error_connection_required.json")))
        exc = caught.exception
        self.assertEqual(exc.code, "CONNECTION_REQUIRED")
        self.assertTrue(exc.owner_actionable)
        self.assertEqual(exc.family, "product")
        self.assertEqual(exc.connect_url, error["connect_url"])
        self.assertEqual(exc.connection_id, error["connection_id"])
        self.assertNotIn(error["connect_url"], str(exc))
        self.assertNotIn(error["connect_url"], repr(exc))
        self.assertNotIn("Connect this app", str(exc))  # raw gateway message stays in .detail only

    def test_invalid_arguments_and_tool_not_found_are_plugin_faults(self):
        for name, code in (("error_invalid_arguments.json", "INVALID_ARGUMENTS"),
                           ("error_tool_not_found.json", "TOOL_NOT_FOUND")):
            with self.subTest(code=code), self.assertRaises(connector_bridge.ConnectorPluginError) as caught:
                client = FakeClient(fixture(name))
                connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, client=client)
            exc = caught.exception
            self.assertEqual(exc.code, code)
            self.assertFalse(exc.owner_actionable)
            self.assertEqual(exc.category, "plugin")
            self.assertEqual(exc.family, "product")

    def test_provider_error_is_gateway_fault(self):
        with self.assertRaises(connector_bridge.ConnectorGatewayFault) as caught:
            connector_bridge.call_connector("gmail", "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID", {},
                                            client=FakeClient(fixture("error_provider_error.json")))
        exc = caught.exception
        self.assertEqual(exc.code, "PROVIDER_ERROR")
        self.assertFalse(exc.owner_actionable)
        self.assertEqual(exc.category, "gateway")
        self.assertEqual(exc.family, "backend")
        self.assertNotIn("Requested entity was not found", str(exc))


class RaisedExceptionTests(unittest.TestCase):
    def test_auth_exceptions_are_owner_actionable(self):
        records = fixture("errors_gateway_exceptions.json")
        for key in ("no_token", "auth_error_401"):
            rec = records[key]
            exc_in = FakeGatewayAuthError(rec["message"], code=rec["code"], status=rec["status"],
                                          request_id=rec["request_id"])
            with self.subTest(key=key), self.assertRaises(connector_bridge.ConnectorOwnerActionError) as caught:
                connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, client=FakeClient(exc=exc_in))
            exc = caught.exception
            self.assertEqual(exc.code, rec["code"])
            self.assertTrue(exc.owner_actionable)
            self.assertEqual(exc.status, rec["status"])

    def test_no_origin_and_transport_errors_are_gateway_faults(self):
        records = fixture("errors_gateway_exceptions.json")
        cases = [
            (FakeGatewayUnavailable(records["no_origin"]["message"], code="NO_ORIGIN"), "NO_ORIGIN"),
            (FakeToolGatewayError(records["transport_error"]["message"], code="TRANSPORT_ERROR"), "TRANSPORT_ERROR"),
        ]
        for exc_in, code in cases:
            with self.subTest(code=code), self.assertRaises(connector_bridge.ConnectorGatewayFault) as caught:
                connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, client=FakeClient(exc=exc_in))
            self.assertEqual(caught.exception.code, code)
            self.assertFalse(caught.exception.owner_actionable)

    def test_rate_limited_maps_to_gateway_fault(self):
        exc_in = FakeRateLimited("slow down", retry_after=7.5)
        with self.assertRaises(connector_bridge.ConnectorGatewayFault) as caught:
            connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, client=FakeClient(exc=exc_in))
        self.assertEqual(caught.exception.code, "RATE_LIMITED")
        self.assertEqual(caught.exception.retry_after, 7.5)
        self.assertFalse(caught.exception.owner_actionable)


class SeamAndTimeoutTests(unittest.TestCase):
    def test_factory_seam_never_imports_hermes(self):
        client = FakeClient(fixture("gmail_labels.json"))
        with patch.object(connector_bridge, "_load_hermes_classes",
                          side_effect=AssertionError("Hermes imported in a fake-client test")):
            connector_bridge.set_client_factory(lambda: client)
            try:
                payload = connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {})
            finally:
                connector_bridge.reset_client_factory()
        self.assertIn("labels", payload)
        self.assertEqual(len(client.calls), 1)

    def test_factory_argument_and_timeout_validation(self):
        client = FakeClient(fixture("gmail_labels.json"))
        with patch.object(connector_bridge, "_load_hermes_classes",
                          side_effect=AssertionError("Hermes imported")):
            payload = connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, factory=lambda: client)
        self.assertIn("labels", payload)
        for bad in (0, -1, 61, "5"):
            with self.subTest(timeout=bad), self.assertRaises(ValueError):
                connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, timeout=bad, client=client)

    def test_timeout_fails_closed(self):
        client = FakeClient(fixture("gmail_labels.json"), delay=0.4)
        started = time.monotonic()
        with self.assertRaises(connector_bridge.ConnectorGatewayFault) as caught:
            connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", {}, timeout=0.05, client=client)
        self.assertEqual(caught.exception.code, "PROVIDER_TIMEOUT")
        self.assertLess(time.monotonic() - started, 0.35)

    def test_invalid_arguments_raise_value_error(self):
        client = FakeClient([])
        with self.assertRaises(ValueError):
            connector_bridge.call_connector("", "GMAIL_LIST_LABELS", {}, client=client)
        with self.assertRaises(ValueError):
            connector_bridge.call_connector("gmail", "", {}, client=client)
        with self.assertRaises(ValueError):
            connector_bridge.call_connector("gmail", "GMAIL_LIST_LABELS", [], client=client)


if __name__ == "__main__":
    unittest.main()
