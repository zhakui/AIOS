"""A tool result must not be able to consume the whole agent context in one step.

Before this, the agent loop appended tool results verbatim. A single large payload blew
the context budget and the run only found out at the *next* context check, so one big
response ended the run. Now:

- the result is inlined only up to TOOL_RESULT_INLINE_LIMIT; the rest spills to a run
  artifact owned by the run,
- the model gets a bounded preview plus the artifact id, which it pages back with
  `builtin.artifact.get` through the ordinary tool gate,
- the context ceiling is 1 MiB, and approaching it degrades the run instead of refusing it.

Everything here runs against a local stub, so no real model is contacted.
"""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.control.core import Core
from aios.models import OpenAICompatibleBackend
from aios.agent.runs.executors.agent import CONTEXT_BUDGET, TOOL_RESULT_INLINE_LIMIT
from aios.infra.database.store import encode
from tests.test_core import ADMIN, manifest

SIGNAL = {"signal": "vehicle.state.speed_kph"}


class StubEndpoint:
    """Serves a queue of turns, one per request, and records every request body."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                owner.requests.append(json.loads(raw))
                turn = owner.turns[min(len(owner.requests) - 1, len(owner.turns) - 1)]
                payload = json.dumps(turn).encode()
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


def _message(content="", tool_calls=None):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}]}


def _tool_call(name, arguments=None):
    return {"id": "c1", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments or {})}}


def call(name, arguments=None):
    """A turn that asks for a tool call and says nothing else."""
    return _message(tool_calls=[_tool_call(name, arguments)])


def call_and_say(text, name="tool_0", arguments=None):
    """A turn that both answers and asks for a tool call."""
    return _message(content=text, tool_calls=[_tool_call(name, arguments)])


def say(text):
    """A turn that just answers."""
    return _message(content=text)


class ToolResultSpillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        m = manifest(permissions=["ai.generate", "agent.run", "agent.register",
                                  "agent.read", "ai.session", "tool.invoke", "tool.read",
                                  "vehicle.state.read"])
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def _backend(self, endpoint):
        backend = OpenAICompatibleBackend(endpoint.url, "stub", api_key="k")
        self.core.runtime.backends["default"] = backend
        return backend

    def _agent(self, tools, max_steps=6, name="spilling"):
        return self.core.dispatch(self.token, "agent.register", {
            "name": name, "version": "1.0.0",
            "definition": {"instructions": "answer", "tools": tools, "max_steps": max_steps}})["id"]

    def _wait(self, run_id):
        for _ in range(500):
            row = self.core.dispatch(self.token, "run.get", {"run_id": run_id})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                return row
        self.fail("run did not finish: " + str(row))

    def _events(self, run_id):
        return self.core.dispatch(self.token, "run.events",
                                  {"run_id": run_id, "cursor": 0})["events"]

    def _spill(self, agent_id, key, turns, setup=None):
        endpoint = StubEndpoint(turns)
        try:
            self._backend(endpoint)
            if setup is not None:
                setup(self.core.runtime.backends["default"])
            run = self.core.dispatch(self.token, "agent.run",
                                     {"agent_id": agent_id, "input": "go",
                                      "max_tokens": 128, "idempotency_key": key})
            row = self._wait(run["id"])
        finally:
            endpoint.close()
        return row

    def _big_vehicle(self, big):
        """Make builtin.vehicle.read return a payload big enough to force a spill."""
        def setup(_backend):
            # Only this key: _admit reads the other signals when the app enters foreground.
            self.core.vehicle.values["vehicle.state.speed_kph"] = big
        return setup

    def test_a_large_tool_result_is_spilled_not_inlined(self):
        """A payload far over the inline budget must not enter the context whole."""
        big = "x" * (TOOL_RESULT_INLINE_LIMIT * 3)
        row = self._spill(self._agent(["builtin.vehicle.read"]), "s-1",
                          [call("tool_0", SIGNAL), say("done")], setup=self._big_vehicle(big))
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        spilled = [e for e in self._events(row["id"]) if e["type"] == "agent.tool_result_spilled"]
        self.assertEqual(len(spilled), 1)
        self.assertGreater(spilled[0]["data"]["bytes"], TOOL_RESULT_INLINE_LIMIT)
        self.assertIn("artifact_id", spilled[0]["data"])

    def test_the_spilled_body_pages_back_through_the_tool_gate(self):
        """`builtin.artifact.get` reads the spilled body, paged, through tool.invoke."""
        big = "y" * (TOOL_RESULT_INLINE_LIMIT + 5000)
        row = self._spill(self._agent(["builtin.vehicle.read"]), "s-2",
                          [call("tool_0", SIGNAL), say("paged")], setup=self._big_vehicle(big))
        artifacts = self.core.dispatch(self.token, "run.artifacts", {"run_id": row["id"]})
        self.assertTrue(artifacts, "no artifact was spilled")
        artifact_id = artifacts[0]["id"]

        # Drive it the way a model would: through the ordinary tool gate.
        invoked = self.core.dispatch(self.token, "callable.invoke", {
            "tool_id": "builtin.artifact.get",
            "arguments": {"artifact_id": artifact_id,
                          "offset": TOOL_RESULT_INLINE_LIMIT, "limit": 5000},
            "idempotency_key": "page-1"})
        page = self._wait(invoked["id"])
        self.assertEqual(page["state"], "succeeded", page.get("error"))
        # paging works: content is the requested slice, not the whole body
        self.assertEqual(len(page["result"]["content"]), 5000)
        self.assertGreater(page["result"]["total_bytes"], 5000)
        # the artifact ends with the tool result's own JSON tail: nothing was cut off
        tail = self.core.dispatch(self.token, "callable.invoke", {
            "tool_id": "builtin.artifact.get",
            "arguments": {"artifact_id": artifact_id,
                          "offset": page["result"]["total_bytes"] - 19, "limit": 19},
            "idempotency_key": "page-2"})
        tail_row = self._wait(tail["id"])
        self.assertTrue(tail_row["result"]["content"].endswith('simulator"}'),
                        tail_row["result"]["content"])

    def test_a_run_close_to_the_context_ceiling_degrades_instead_of_failing(self):
        """Approaching the ceiling ends the run with a partial answer, not a refusal."""
        row = self._spill(self._agent(["builtin.vehicle.read"], max_steps=1), "s-3",
                          [call_and_say("partial but honest", "tool_0", SIGNAL)])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertTrue(row["result"]["degraded"])
        self.assertEqual(row["result"]["text"], "partial but honest")

    def test_context_ceiling_is_one_mebibyte(self):
        self.assertEqual(CONTEXT_BUDGET, 1048576)

    def test_a_short_result_is_not_spilled(self):
        """Ordinary results stay inline; spilling must not become the default."""
        row = self._spill(self._agent(["builtin.vehicle.read"]), "s-4",
                          [call("tool_0", SIGNAL), say("short answer")])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual([e for e in self._events(row["id"])
                          if e["type"] == "agent.tool_result_spilled"], [])
        self.assertEqual(row["result"]["text"], "short answer")


if __name__ == "__main__":
    unittest.main()
