"""The path conventions a network tool needs must actually reach the model's context.

`builtin.network.request`'s description tells the model to build its path from
`untrusted_context.network.service_hints`. That block did not exist: `build_context` only
ever emitted memories, sources, history and summary. A model told to read a field that is
not there either burns a turn on `builtin.network.status` or skips it and guesses a path,
and a guessed path is the most common cause of a 404. So the claim was false in both
directions - this file pins it to true.

The model endpoint is a local stub; no real service is contacted.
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

HINT = "?name=PLACEHOLDER&count=1&language=zh&format=json"
PLAIN_TEXT = {"choices": [{"message": {"role": "assistant", "content": "done"}}],
              "usage": {"completion_tokens": 8}}


class RecordingEndpoint:
    """Serves a plain-text turn and keeps every request body it was sent."""

    def __init__(self):
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                payload = json.dumps(owner.body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.body = PLAIN_TEXT
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def first_context(self):
        """The untrusted_context block of the first model turn, or None."""
        for message in self.requests[0]["messages"]:
            if message["role"] != "user":
                continue
            content = message["content"]
            if isinstance(content, str) and "untrusted_context" in content:
                return json.loads(content)["untrusted_context"]
        return None

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class NetworkServiceHintTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.core.dispatch(ADMIN, "admin.network.configure", {
            "service": "geocode", "config": {"base_url": "https://example.invalid/v1/search",
                                              "path_hint": HINT}})
        self.endpoint = RecordingEndpoint()
        self.core.runtime.backends["default"] = OpenAICompatibleBackend(self.endpoint.url, "m", api_key="k")

    def tearDown(self):
        self.endpoint.close()
        self.core.close()
        self.temp.cleanup()

    def _install(self, app_id, services, grants):
        m = manifest(app_id, permissions=sorted(grants))
        m["resources"]["network"] = {"services": services, "budget_bytes": 1048576,
                                     "max_response_bytes": 65536}
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m, "grants": sorted(grants)})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        return token

    def _run(self, token, tools):
        agent = self.core.dispatch(token, "agent.register", {
            "name": "navigator", "version": "1.0.0",
            "definition": {"instructions": "answer", "tools": tools, "max_steps": 2}})["id"]
        run = self.core.dispatch(token, "agent.run", {"agent_id": agent, "input": "Chengdu",
                                                      "max_tokens": 256, "idempotency_key": "hint-1"})
        for _ in range(500):
            row = self.core.dispatch(token, "run.get", {"run_id": run["id"]})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                return row
        self.fail("run did not finish: " + str(row))

    def test_hints_reach_the_model_when_a_network_tool_is_declared(self):
        token = self._install("com.example.hinted", ["geocode"],
                              {"ai.generate", "agent.run", "agent.register", "agent.read",
                               "network.request", "tool.invoke", "tool.read"})
        row = self._run(token, ["builtin.network.request"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        context = self.endpoint.first_context()
        self.assertIsNotNone(context, "the model never saw an untrusted_context block")
        # Exactly the hint an administrator configured, keyed by service name.
        self.assertEqual(context["network"]["service_hints"], {"geocode": HINT})

    def test_an_agent_without_network_tools_gets_no_hints(self):
        """Hints are only relevant to a model that can act on them, and they cost context."""
        token = self._install("com.example.plain", ["geocode"],
                              {"ai.generate", "agent.run", "agent.register", "agent.read"})
        row = self._run(token, [])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertIsNone(self.endpoint.first_context())

    def test_no_hint_without_the_network_grant(self):
        """The hint is authority-adjacent: without `network.request` the tool is not even
        visible to the agent, so the run stops before any model turn. Nothing about the
        configured service reaches the model."""
        token = self._install("com.example.nogrant", ["geocode"],
                              {"ai.generate", "agent.run", "agent.register", "agent.read",
                               "tool.invoke", "tool.read"})
        row = self._run(token, ["builtin.network.request"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(self.endpoint.requests, [], "a model turn happened without the grant")


if __name__ == "__main__":
    unittest.main()