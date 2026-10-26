"""Read-only tool calls in one assistant turn run as one batch (contracts/08).

Concurrency is allowed only where ordering cannot matter: tool targets whose declared
side effect is ``read`` or ``none``. Writes, unknown effects, skills and workflows keep
the one-at-a-time path, so a model that asks for two writes still gets them in the order
it wrote them.
"""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.control.core import Core
from aios.models import OpenAICompatibleBackend
from tests.test_core import ADMIN, manifest, wait_settled

SIGNAL = {"signal": "vehicle.state.speed_kph"}


def _message(content="", calls=None):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"message": message}]}


def _call(call_id, name="tool_0", arguments=None):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments or {})}}


class StubEndpoint:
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
        return "http://127.0.0.1:%d/v1" % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ParallelToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        m = manifest(permissions=["ai.generate", "agent.run", "agent.register",
                                  "agent.read", "tool.invoke", "tool.read",
                                  "vehicle.state.read", "storage.private"])
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def _run(self, tools, turns, key="parallel"):
        endpoint = StubEndpoint(turns)
        self.core.runtime.backends["default"] = OpenAICompatibleBackend(
            endpoint.url, "stub", api_key="k")
        try:
            agent = self.core.dispatch(self.token, "agent.register", {
                "name": key, "version": "1.0.0",
                "definition": {"instructions": "answer", "tools": tools,
                               "max_steps": 6}})["id"]
            run = self.core.dispatch(self.token, "agent.run", {
                "agent_id": agent, "input": "go", "max_tokens": 128,
                "idempotency_key": key})
            row = wait_settled(
                self.core,
                lambda: self.core.dispatch(self.token, "run.get", {"run_id": run["id"]}),
                ("succeeded", "failed", "cancelled", "timed_out", "interrupted"),
                what=run["id"])
        finally:
            endpoint.close()
        events = self.core.dispatch(self.token, "run.events",
                                    {"run_id": row["id"], "cursor": 0})["events"]
        checkpoint = json.loads(self.core.store.db.execute(
            "SELECT checkpoint FROM runs WHERE id=?", (row["id"],)).fetchone()[0])
        return row, events, checkpoint

    def _child_states(self, checkpoint):
        return {label: self.core.store.db.execute(
                    "SELECT state FROM runs WHERE id=?", (child_id,)).fetchone()[0]
                for label, child_id in checkpoint.get("children", {}).items()}

    def test_two_read_calls_are_dispatched_as_one_batch(self):
        row, events, checkpoint = self._run(["builtin.vehicle.read"], [
            _message(calls=[_call("a", arguments=SIGNAL),
                            _call("b", arguments=SIGNAL)]),
            _message("both results read")])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        observe = [e["data"] for e in events
                   if e["type"] == "loop.progress" and e["data"].get("phase") == "observe"]
        self.assertEqual([(o["count"], o["parallel"]) for o in observe], [(2, True)])

        states = self._child_states(checkpoint)
        self.assertEqual(sorted(states), ["call-1-0-b0", "call-1-0-b1"])
        self.assertTrue(all(state == "succeeded" for state in states.values()))

        tool_ids = [m["tool_call_id"] for m in checkpoint["messages"]
                    if m.get("role") == "tool"]
        self.assertEqual(tool_ids, ["a", "b"], "results must keep the planned order")

    def test_two_write_calls_stay_serial(self):
        row, events, checkpoint = self._run(["builtin.storage.put"], [
            _message(calls=[_call("a", arguments={"key": "first", "value": 1}),
                            _call("b", arguments={"key": "second", "value": 2})]),
            _message("writes done")])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        observe = [e["data"] for e in events
                   if e["type"] == "loop.progress" and e["data"].get("phase") == "observe"]
        self.assertEqual([(o["count"], o["parallel"]) for o in observe],
                         [(1, False), (1, False)])
        self.assertEqual(sorted(self._child_states(checkpoint)), ["call-1-0", "call-1-1"])
        stored = self.core.dispatch(self.token, "storage.get", {"key": "second"})
        self.assertEqual(stored["value"], 2)

    def test_a_single_call_keeps_its_original_label(self):
        _row, _events, checkpoint = self._run(["builtin.vehicle.read"], [
            _message(calls=[_call("only", arguments=SIGNAL)]),
            _message("done")], key="single")
        self.assertEqual(sorted(self._child_states(checkpoint)), ["call-1-0"])


if __name__ == "__main__":
    unittest.main()
