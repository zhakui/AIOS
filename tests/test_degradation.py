"""Degradation must not manufacture an empty success.

`should_degrade` closes the agent loop out early once budget headroom is low - a partial
answer beats BUDGET_EXCEEDED. It only applies to a turn that asked for tool calls (a turn
with none ends through the normal `final` path), and that is exactly where a blank text is
reachable: the model returns `content: ""` plus a tool call, the loop stops before the
call runs, and the "partial answer" is empty.

Before the fix that was reported as `succeeded` with an empty string - the empty-success
failure mode. Now it fails with `LOOP_DEGRADED_NO_ANSWER`.

The endpoint is a local stub, so nothing contacts a real model.
"""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.control.core import Core
from aios.models import OpenAICompatibleBackend
from tests.test_core import ADMIN, manifest


class StubEndpoint:
    """Serves a fixed turn on POST /chat/completions and records what arrived."""

    def __init__(self, text, tool_calls=None):
        message = {"role": "assistant", "content": text}
        if tool_calls:
            message["tool_calls"] = tool_calls
        self.body = {"choices": [{"message": message}], "usage": {"completion_tokens": 8}}
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                owner.requests.append(json.loads(raw))
                payload = json.dumps(owner.body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def tool_call(name="tool_0", arguments=None):
    return [{"id": "c1", "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments or {})}}]


class DegradationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        m = manifest(permissions=["ai.generate", "agent.run", "agent.register",
                                  "agent.read", "ai.session", "vehicle.state.read",
                                  "tool.invoke", "tool.read"])
        grants = m["permissions"]
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": grants})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def _backend(self, endpoint, model="reasoner"):
        backend = OpenAICompatibleBackend(endpoint.url, model, api_key="k")
        self.core.runtime.backends["default"] = backend
        return backend

    def _agent(self, max_steps):
        return self.core.dispatch(self.token, "agent.register", {
            "name": "degrading", "version": "1.0.0",
            "definition": {"instructions": "answer", "max_steps": max_steps,
                           "tools": ["builtin.vehicle.read"]}})["id"]

    def _wait(self, run_id):
        for _ in range(500):
            row = self.core.dispatch(self.token, "run.get", {"run_id": run_id})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                return row
        self.fail("run did not finish: " + str(row))

    def _run(self, endpoint, agent_id, key):
        run = self.core.dispatch(self.token, "agent.run",
                                 {"agent_id": agent_id, "input": "hello",
                                  "max_tokens": 128, "idempotency_key": key})
        return self._wait(run["id"])

    def test_blank_degradation_fails_the_run(self):
        endpoint = StubEndpoint("", tool_call(arguments={"signal": "vehicle.state.speed_kph"}))
        try:
            self._backend(endpoint)
            row = self._run(endpoint, self._agent(max_steps=1), "d-1")
        finally:
            endpoint.close()
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "LOOP_DEGRADED_NO_ANSWER")
        # The message says which knob to turn, not just that it broke.
        self.assertIn("max_tokens", row["error"]["message"])
        # The pending tool call must not have run.
        self.assertEqual(row["usage"]["tool_calls"], 0)

    def test_a_partial_answer_still_succeeds(self):
        endpoint = StubEndpoint("here is what I have so far",
                                tool_call(arguments={"signal": "vehicle.state.speed_kph"}))
        try:
            self._backend(endpoint)
            row = self._run(endpoint, self._agent(max_steps=1), "d-2")
        finally:
            endpoint.close()
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertTrue(row["result"]["degraded"])
        self.assertEqual(row["result"]["text"], "here is what I have so far")

    def test_a_run_that_never_degrades_is_unaffected(self):
        """Plenty of headroom: no degradation flag, and the plain answer is returned."""
        endpoint = StubEndpoint("a full answer")
        try:
            self._backend(endpoint)
            row = self._run(endpoint, self._agent(max_steps=8), "d-3")
        finally:
            endpoint.close()
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertFalse(row["result"].get("degraded"))
        self.assertEqual(row["result"]["text"], "a full answer")

    def test_the_pending_tool_call_is_not_executed_on_a_blank_degradation(self):
        endpoint = StubEndpoint("", tool_call(arguments={"signal": "vehicle.state.speed_kph"}))
        try:
            self._backend(endpoint)
            row = self._run(endpoint, self._agent(max_steps=1), "d-4")
            events = self.core.dispatch(self.token, "run.events",
                                        {"run_id": row["id"], "cursor": 0})["events"]
        finally:
            endpoint.close()
        kinds = [e["type"] for e in events]
        self.assertIn("loop.degraded", kinds)
        self.assertNotIn("tool.started", kinds)


if __name__ == "__main__":
    unittest.main()
