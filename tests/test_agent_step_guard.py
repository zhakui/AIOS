"""An agent turn that produced neither text nor a tool call must fail, not look empty.

A reasoning-only model spends the whole budget on reasoning and returns
`content: ""` with no `tool_calls`. Before this guard the agent loop committed that blank
assistant message to the session and reported the run as succeeded - an empty success,
which is the failure mode this repo cares most about.

The model endpoint is a local stub, so nothing here contacts a real model.
"""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.models import OpenAICompatibleBackend
from tests.test_core import ADMIN, manifest

REASONING_ONLY = {"choices": [{"message": {
    "role": "assistant", "content": "",
    "reasoning_content": "let me think about this for a while"}}],
    "usage": {"completion_tokens": 256,
              "completion_tokens_details": {"reasoning_tokens": 255}}}

TOOL_ONLY = {"choices": [{"message": {"role": "assistant", "content": "",
                                      "tool_calls": [{"id": "c1", "type": "function",
                                                      "function": {"name": "tool_0",
                                                                   "arguments": "{}"}}]}}]}


class StubEndpoint:
    """Serves a fixed body on POST /chat/completions."""

    def __init__(self, body):
        self.body = body
        self.hits = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.hits += 1
                self.rfile.read(int(self.headers["Content-Length"]))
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


class AgentStepGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        m = manifest(permissions=["ai.generate", "agent.run", "agent.register",
                                  "agent.read", "ai.session"])
        grants = m["permissions"]
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": grants})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def _backend(self, endpoint, model):
        backend = OpenAICompatibleBackend(endpoint.url, model, api_key="k")
        self.core.runtime.backends["default"] = backend
        return backend

    def _agent(self):
        return self.core.dispatch(self.token, "agent.register", {
            "name": "silent", "version": "1.0.0",
            "definition": {"instructions": "answer", "tools": [], "max_steps": 2}})["id"]

    def _wait(self, run_id):
        # Every dispatch ticks the scheduler, so polling is enough to drive the run.
        for _ in range(500):
            row = self.core.dispatch(self.token, "run.get", {"run_id": run_id})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                return row
        self.fail("run did not finish: " + str(row))

    def test_agent_step_with_no_content_and_no_calls_fails_the_run(self):
        endpoint = StubEndpoint(REASONING_ONLY)
        try:
            self._backend(endpoint, "reasoner")
            run = self.core.dispatch(self.token, "agent.run",
                                     {"agent_id": self._agent(), "input": "hello",
                                      "max_tokens": 256, "idempotency_key": "guard-1"})
            row = self._wait(run["id"])
        finally:
            endpoint.close()
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "MODEL_NO_CONTENT")
        # The message names the cause and the remedy, not just "empty".
        self.assertIn("reasoning", row["error"]["message"])
        self.assertIn("max_tokens", row["error"]["message"])

    def test_a_blank_turn_is_not_committed_to_the_session(self):
        endpoint = StubEndpoint(REASONING_ONLY)
        try:
            self._backend(endpoint, "reasoner")
            session = self.core.dispatch(self.token, "session.create", {})["id"]
            run = self.core.dispatch(self.token, "agent.run",
                                     {"agent_id": self._agent(), "input": "hello",
                                      "session_id": session, "max_tokens": 256,
                                      "idempotency_key": "guard-2"})
            row = self._wait(run["id"])
            history = self.core.dispatch(self.token, "session.get", {"session_id": session})
        finally:
            endpoint.close()
        self.assertEqual(row["state"], "failed")
        roles = [m["role"] for m in history["messages"]]
        self.assertNotIn("assistant", roles, "a failed turn was committed to the history")

    def test_a_tool_call_without_text_still_counts_as_progress(self):
        """An empty text with tool calls is legitimate and must not be rejected."""
        endpoint = StubEndpoint(TOOL_ONLY)
        try:
            backend = self._backend(endpoint, "caller")
            result = backend.agent_step([{"role": "user", "content": "hi"}],
                                        [{"name": "tool_0", "description": "x",
                                          "parameters": {"type": "object"}}],
                                        256, 10)
        finally:
            endpoint.close()
        self.assertEqual(result["text"], "")
        self.assertEqual(len(result["tool_calls"]), 1)
        self.assertEqual(result["tool_calls"][0]["name"], "tool_0")


if __name__ == "__main__":
    unittest.main()
