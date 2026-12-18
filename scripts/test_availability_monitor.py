import io
import json
import socket
import ssl
import unittest
import urllib.error
from unittest.mock import patch

from availability_monitor import (
    Result, check, classify, clean_state, evaluate, network_category, probe, read_payload
)


class MonitorTests(unittest.TestCase):
    def test_ready(self):
        self.assertEqual(classify(200, {"configured": True, "storage_available": True}), "ready")

    def test_storage_failures(self):
        for error, expected in [
            ("authentication_or_permission_failed", "storage_permission"),
            ("database_unreachable", "storage_unreachable"),
            ("unknown", "storage"),
        ]:
            with self.subTest(error=error):
                self.assertEqual(classify(503, {"configured": True, "storage_available": False,
                                               "storage_error": error}), expected)

    def test_configuration(self):
        self.assertEqual(classify(503, {"configured": False}), "configuration")

    def test_memory(self):
        self.assertEqual(classify(503, {"configured": True, "storage_available": True,
                                        "contact_memory_ready": False}), "contact_memory")

    def test_http_and_invalid(self):
        self.assertEqual(classify(401, {}), "http_4xx")
        self.assertEqual(classify(502, {}), "http_5xx")
        self.assertEqual(classify(503, None), "http_5xx")
        self.assertEqual(classify(302, {}), "http_other")
        self.assertEqual(classify(200, {}), "invalid_response")
        self.assertIsNone(read_payload(io.BytesIO(b"not JSON")))
        self.assertIsNone(read_payload(io.BytesIO(b" " * 65537)))

    def test_network_categories(self):
        for err, expected in [(socket.gaierror(), "dns"), (TimeoutError(), "timeout"),
                              (ssl.SSLError(), "tls"), (ConnectionRefusedError(), "network")]:
            self.assertEqual(network_category(urllib.error.URLError(err)), expected)

    def test_http_503_probe(self):
        err = urllib.error.HTTPError("https://example.invalid", 503, "Unavailable", {},
                                     io.BytesIO(json.dumps({"configured": True,
                                                            "storage_available": False,
                                                            "storage_error": "database_unreachable"}).encode()))
        with patch("availability_monitor.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = err
            self.assertEqual(probe("https://example.invalid").category, "storage_unreachable")

    def test_retry(self):
        results = iter([Result("timeout", 60000), Result("network", 30), Result("ready", 150)])
        sleeps = []
        attempts = check("unused", lambda _: next(results), sleeps.append)
        self.assertEqual(sleeps, [5, 15])
        self.assertTrue(attempts[-1].ok)

    def test_no_retry_on_success(self):
        sleeps = []
        self.assertEqual(len(check("unused", lambda _: Result("ready", 200), sleeps.append)), 1)
        self.assertEqual(sleeps, [])

    def test_incident_dedup_and_recovery(self):
        fail = [Result("timeout", 60000)]
        state, _, alert, _, _ = evaluate(None, fail, 10000)
        self.assertTrue(alert)
        state, msg, alert, _, _ = evaluate(state, fail, 10600)
        self.assertFalse(alert)
        self.assertIn("OUTAGE", msg)
        state, _, alert, _, _ = evaluate(state, fail, 13600)
        self.assertTrue(alert)
        state, msg, alert, _, _ = evaluate(state, [Result("ready", 300)], 14200)
        self.assertIn("RECOVERED", msg)
        self.assertIsNone(state["incident"])
        self.assertFalse(alert)
        self.assertTrue(evaluate(state, fail, 14800)[2])

    def test_changed_cause_and_missing_state(self):
        state, *_ = evaluate(None, [Result("timeout", 60000)], 10000)
        self.assertTrue(evaluate(state, [Result("storage", 300)], 10600)[2])
        self.assertTrue(evaluate({"updated": "bad"}, [Result("timeout", 100)], 10600)[2])
        self.assertIsNone(clean_state(state, 100000)["incident"])

    def test_latency(self):
        state = {"updated": 10000, "samples": [400, 500, 600], "incident": None}
        _, _, _, slow, baseline = evaluate(state, [Result("ready", 1200)], 10600)
        self.assertTrue(slow)
        self.assertEqual(baseline, 500)
        self.assertTrue(evaluate(None, [Result("ready", 3000)], 10600)[3])
        self.assertFalse(evaluate(None, [Result("ready", 200)], 10600)[3])


if __name__ == "__main__":
    unittest.main()
