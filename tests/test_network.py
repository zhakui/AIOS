import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from tests.test_core import ADMIN, manifest


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.hits = []
        self.payload = b'{"stations":[]}'
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.hits.append(self.path)
                if self.path.endswith("missing"):
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(302 if self.path.endswith("redirect") else 200)
                self.send_header("Location", "/forbidden")
                self.send_header("Content-Length", str(len(owner.payload)))
                self.end_headers()
                self.wfile.write(owner.payload)
            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.core.dispatch(ADMIN, "admin.network.configure", {"service": "charging", "config": {"base_url": f"http://127.0.0.1:{self.server.server_port}/api"}})
        m = manifest()
        m["resources"]["network"] = {"services": ["charging"], "budget_bytes": 100, "max_response_bytes": 40}
        self.token = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})["token"]
        self.call("app.transition", state="foreground")

    def tearDown(self):
        self.core.close()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temp.cleanup()

    def call(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def wait(self, request_id):
        for _ in range(200):
            result = self.call("network.get", request_id=request_id)
            if result["state"] not in ("queued", "running"):
                return result
            time.sleep(0.01)
        self.fail("network operation did not finish")

    def drain_budget(self, limit=30):
        """Spend network budget until a request fails for lack of budget.

        Accounting is deliberately conservative: a response larger than what remains
        still consumes its reservation rather than refunding it, so the last request of a
        period can fail before the tally reaches exactly zero. Budget refusal surfaces as
        a *failed transfer* (which is what an agent tool call reports as TOOL_FAILED),
        not as an exception at submit time, so inspect the result rather than catching.
        """
        for _ in range(limit):
            result = self.wait(self.call("network.request", service="charging", path="stations")["id"])
            if result["state"] == "failed" and "resets at" in result["error"]["message"]:
                return result
            self.assertIn(result["state"], ("succeeded", "failed"), result)
        self.fail("network budget was never exhausted")

    def test_budget_exhaustion_reports_when_it_resets(self):
        result = self.drain_budget()
        message = result["error"]["message"]
        # the operator (and the agent relaying it) must learn when this clears
        self.assertIn("resets at", message)
        self.assertIn("budget_bytes", message)
        status = self.call("network.status")
        self.assertEqual(status["remaining_bytes"], 0)
        self.assertTrue(status["resets_at"].endswith("T00:00:00+00:00"))

    def test_accounting_is_reconciled_before_success_is_visible(self):
        result = self.wait(self.call("network.request", service="charging", path="stations")["id"])
        self.assertEqual(result["state"], "succeeded")
        status = self.call("network.status")
        # The reservation is `max_response_bytes`; only the actual response may be
        # visible once the transfer is terminal. Otherwise a caller that polls until
        # success and then reads status sees phantom usage.
        self.assertEqual(status["remaining_bytes"], 100 - len(self.payload))

    def test_response_larger_than_remaining_budget_explains_the_fix(self):
        while self.call("network.status")["remaining_bytes"] > len(self.payload):
            self.wait(self.call("network.request", service="charging", path="stations")["id"])
        result = self.wait(self.call("network.request", service="charging", path="stations")["id"])
        self.assertEqual(result["state"], "failed")
        message = result["error"]["message"]
        self.assertIn("still available", message)
        self.assertIn("max_response_bytes", message)

    def test_admin_can_reset_usage_but_not_raise_the_manifest_ceiling(self):
        self.drain_budget()
        self.assertEqual(self.call("network.status")["remaining_bytes"], 0)
        app_id = self.call("app.self")["id"]
        reset = self.core.dispatch(ADMIN, "admin.network.reset_usage", {"app_id": app_id})
        self.assertEqual(reset["used_or_reserved_bytes"], 0)
        # usable again...
        self.assertEqual(self.wait(self.call("network.request", service="charging", path="stations")["id"])["state"],
                         "succeeded")
        # ...but still bounded by the manifest's 100 bytes, which the reset did not touch
        self.drain_budget()
        self.assertEqual(self.call("network.status")["budget_bytes"], 100)

    def test_reset_requires_an_administrator(self):
        app_id = self.call("app.self")["id"]
        with self.assertRaises(AiosError) as caught:
            self.call("admin.network.reset_usage", app_id=app_id)
        self.assertIn(caught.exception.code, ("PERMISSION_DENIED", "METHOD_NOT_FOUND"))

    def test_allowlist_path_confinement_and_payload_metering(self):
        for params in ({"service": "undeclared"}, {"service": "charging", "path": "https://other/"},
                       {"service": "charging", "path": "/%2e%2e/secrets"}):
            with self.assertRaises(AiosError):
                self.call("network.request", **params)
        request = self.call("network.request", service="charging", path="stations")
        result = self.wait(request["id"])
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(self.hits, ["/api/stations"])
        self.assertEqual(self.call("network.status")["used_or_reserved_bytes"], len(self.payload))

    def test_non_success_status_reports_service_and_path(self):
        # A tool failure must name the service and path, otherwise neither the model nor the
        # operator can tell that the path does not match the configured service.
        request = self.call("network.request", service="charging", path="stations/missing")
        result = self.wait(request["id"])
        self.assertEqual(result["state"], "failed")
        error = result["error"]
        self.assertEqual(error["code"], "NETWORK_ERROR")
        self.assertIn("charging", error["message"])
        self.assertIn("stations/missing", error["message"])
        self.assertIn("HTTP 404", error["message"])

    def test_non_ascii_path_is_percent_encoded(self):
        # Geocoding/search services take UTF-8 escapes; urllib rejects raw non-ASCII URLs.
        request = self.call("network.request", service="charging", path="search?name=成都&count=1")
        self.assertEqual(self.wait(request["id"])["state"], "succeeded")
        self.assertEqual(self.hits, ["/api/search?name=%E6%88%90%E9%83%BD&count=1"])

    def test_existing_percent_escapes_are_preserved(self):
        request = self.call("network.request", service="charging", path="q?a=%E6%88%90%E9%83%BD&b=1")
        self.assertEqual(self.wait(request["id"])["state"], "succeeded")
        self.assertEqual(self.hits, ["/api/q?a=%E6%88%90%E9%83%BD&b=1"])

    def test_offline_queue_resumes_and_revocation_cancels(self):
        self.core.dispatch(ADMIN, "admin.network.set_online", {"online": False})
        request = self.call("network.request", service="charging", path="stations")
        self.assertEqual(request["state"], "queued")
        self.assertFalse(self.hits)
        self.core.dispatch(ADMIN, "admin.network.set_online", {"online": True})
        self.assertEqual(self.wait(request["id"])["state"], "succeeded")
        self.core.dispatch(ADMIN, "admin.network.set_online", {"online": False})
        pending = self.call("network.request", service="charging")
        self.core.dispatch(ADMIN, "admin.apps.grant", {"app_id": "com.example.test", "grants": []})
        self.assertEqual(self.core.store.db.execute("SELECT state FROM transfers WHERE id=?", (pending["id"],)).fetchone()[0], "cancelled")

    def test_redirects_and_oversize_responses_are_not_delivered(self):
        request = self.call("network.request", service="charging", path="redirect")
        self.assertEqual(self.wait(request["id"])["state"], "failed")
        self.assertNotIn("/forbidden", self.hits)
        self.payload = b"x" * 41
        request = self.call("network.request", service="charging", path="large")
        failed = self.wait(request["id"])
        self.assertEqual(failed["error"]["code"], "QUOTA_EXCEEDED")
        self.assertIsNone(failed["response"])

    def test_unknown_parameters_are_rejected_not_silently_dropped(self):
        # This proxy is GET-only. A caller that sends a body or a method must be told,
        # otherwise it believes it issued a write while the platform issued a plain GET.
        for extra in ({"method": "POST"}, {"body": {"x": 1}}, {"headers": {"A": "b"}}):
            with self.assertRaises(AiosError) as caught:
                self.core.dispatch(self.token, "network.request",
                                   {"service": "charging", "path": "stations", **extra})
            self.assertEqual(caught.exception.code, "UNSUPPORTED_FIELD")
        self.assertEqual(self.hits, [], "a rejected request must never reach the service")

    def test_request_count_is_metered_independently_of_payload(self):
        # The payload budget alone cannot bound cost: this app can issue a million
        # one-byte calls. The manifest sets max_requests, so the count must bind too.
        other = self.count_manifest(max_requests=3)
        installed = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": other, "grants": other["permissions"]})
        other_token = installed["token"]
        self.core.dispatch(other_token, "app.transition", {"state": "foreground"})

        def call_other(**params):
            return self.core.dispatch(other_token, "network.request", params)

        def status_of(tok):
            return self.core.dispatch(tok, "network.status", {})

        for expected in range(3):
            self.assertEqual(status_of(other_token)["used_requests"], expected)
            result = self.core.dispatch(other_token, "network.get", {
                "request_id": call_other(service="charging", path="stations")["id"]})
            for _ in range(200):
                result = self.core.dispatch(other_token, "network.get", {"request_id": result["id"]})
                if result["state"] not in ("queued", "running"):
                    break
                time.sleep(0.01)
            self.assertEqual(result["state"], "succeeded", result)
        status = status_of(other_token)
        self.assertEqual(status["used_requests"], 3)
        self.assertEqual(status["remaining_requests"], 0)
        # the fourth is refused for request count, naming the remedy
        fourth = call_other(service="charging", path="stations")
        refused = fourth if fourth["state"] == "failed" else self.core.dispatch(
            other_token, "network.get", {"request_id": fourth["id"]})
        if refused["state"] in ("queued", "running"):
            for _ in range(200):
                refused = self.core.dispatch(other_token, "network.get", {"request_id": fourth["id"]})
                if refused["state"] not in ("queued", "running"):
                    break
                time.sleep(0.01)
        self.assertEqual(refused["state"], "failed")
        self.assertEqual(refused["error"]["code"], "QUOTA_EXCEEDED")
        self.assertIn("max_requests", refused["error"]["message"])
        self.assertIn("resets at", refused["error"]["message"])

    def test_a_failed_request_still_consumes_one_request_slot(self):
        # Counting is about attempts reaching the service, not successes, so a retry loop
        # cannot spend the day failing for free.
        other = self.count_manifest(max_requests=1)
        installed = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": other, "grants": other["permissions"]})
        token = installed["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        request = self.core.dispatch(token, "network.request",
                                     {"service": "charging", "path": "stations/missing"})
        for _ in range(200):
            result = self.core.dispatch(token, "network.get", {"request_id": request["id"]})
            if result["state"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        self.assertEqual(result["state"], "failed")
        status = self.core.dispatch(token, "network.status", {})
        self.assertEqual(status["used_requests"], 1)
        self.assertEqual(status["failed_requests"], 1)
        self.assertEqual(status["remaining_requests"], 0)

    def test_queued_work_expires_instead_of_parking_forever(self):
        # Offline work used to sit in `queued` indefinitely, consuming the 100-row history
        # cap until the app's *next* legitimate request started failing for the wrong reason.
        self.core.dispatch(ADMIN, "admin.network.set_online", {"online": False})
        request = self.call("network.request", service="charging", path="stations")
        self.assertEqual(request["state"], "queued")
        self.core.store.db.execute("UPDATE transfers SET expires_at=? WHERE id=?",
                                   (time.time() - 1, request["id"]))
        self.core.network.tick()
        expired = self.call("network.get", request_id=request["id"])
        self.assertEqual(expired["state"], "failed")
        self.assertEqual(expired["error"]["code"], "DEADLINE_EXCEEDED")
        self.assertFalse(self.hits)

    def test_usage_rows_outside_the_retention_window_are_collected(self):
        other = self.count_manifest()
        installed = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": other, "grants": other["permissions"]})
        self.core.store.db.execute(
            "INSERT OR REPLACE INTO network_usage(app_id,user_id,period,bytes,requests,failed) VALUES(?,?,?,0,0,0)",
            (installed["installation_id"], "driver", "1999-01-01"))
        self.core.network.tick()
        remaining = self.core.store.db.execute(
            "SELECT COUNT(*) FROM network_usage WHERE period=?", ("1999-01-01",)).fetchone()[0]
        self.assertEqual(remaining, 0, "usage tallies must not accumulate for the life of the installation")

    def count_manifest(self, max_requests=1000):
        m = manifest("com.example.count")
        m["resources"]["network"] = {"services": ["charging"], "budget_bytes": 1048576,
                                     "max_response_bytes": 4096, "max_requests": max_requests}
        return m
