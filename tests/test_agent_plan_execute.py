"""Plan-and-Execute Agent strategy (contracts/08, contracts/10).

The plan is a resumable phase machine inside one Agent run. Planner, step, synthesis and
reflection all use the parent run's model calls; only a tool call becomes a child run.
These tests cover successful execution, planner repair/fallback, replanning after a
failed step, reflection-driven revision, and output-schema repair.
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


def _say(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def _tool(call_id="c1", name="tool_0", arguments=None):
    return {"choices": [{"message": {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": name,
                                     "arguments": json.dumps(arguments or {})}}]}}]}


def _plan(*steps):
    return _say(json.dumps({"steps": [
        {"id": step_id, "title": title, "instructions": title + " instructions",
         "depends_on": list(deps)} for step_id, title, *deps in steps]}))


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


class PlanExecuteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        permissions = ["ai.generate", "agent.run", "agent.register", "agent.read",
                       "tool.invoke", "tool.read", "vehicle.state.read"]
        m = manifest(permissions=permissions)
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})
        self.sequence = 0

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def _run(self, turns, definition=None, key="plan", input_value="plan the trip"):
        endpoint = StubEndpoint(turns)
        self.core.runtime.backends["default"] = OpenAICompatibleBackend(
            endpoint.url, "stub", api_key="k")
        self.sequence += 1
        try:
            agent = self.core.dispatch(self.token, "agent.register", {
                "name": key, "version": "1.0.0",
                "definition": {"instructions": "answer", "tools": [],
                               "strategy": "plan_execute", "max_steps": 8,
                               **(definition or {})}})["id"]
            run = self.core.dispatch(self.token, "agent.run", {
                "agent_id": agent, "input": input_value, "max_tokens": 128,
                "idempotency_key": "%s-%d" % (key, self.sequence)})
            row = wait_settled(
                self.core,
                lambda: self.core.dispatch(self.token, "run.get", {"run_id": run["id"]}),
                ("succeeded", "failed", "cancelled", "timed_out", "interrupted"),
                what=run["id"])
        finally:
            endpoint.close()
        events = self.core.dispatch(self.token, "run.events",
                                    {"run_id": row["id"], "cursor": 0})["events"]
        return row, events

    def test_a_plan_runs_each_step_then_synthesises_and_reflects(self):
        row, events = self._run([
            _plan(("s1", "gather"), ("s2", "decide", "s1")),
            _say("gathered"),
            _say("decided"),
            _say("final answer"),
            _say('{"verdict":"pass","issues":[]}')])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        result = row["result"]
        self.assertEqual(result["text"], "final answer")
        self.assertEqual(result["strategy"], "plan_execute")
        self.assertEqual(result["plan"]["replans"], 0)
        self.assertEqual(result["plan"]["reflections"], 1)
        self.assertEqual([(s["id"], s["status"]) for s in result["plan"]["steps"]],
                         [("s1", "completed"), ("s2", "completed")])
        types = [event["type"] for event in events]
        self.assertIn("agent.planned", types)
        self.assertIn("agent.plan_step", types)
        self.assertIn("agent.reflected", types)
        states = [event["data"]["state"] for event in events
                  if event["type"] == "agent.plan_step"]
        self.assertEqual(states, ["running", "completed", "running", "completed"])

    def test_an_invalid_plan_is_repaired_once(self):
        row, events = self._run([
            _say("not json"),
            _plan(("s1", "only step")),
            _say("step result"),
            _say("final answer"),
            _say('{"verdict":"pass","issues":[]}')])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual([(s["id"], s["status"]) for s in row["result"]["plan"]["steps"]],
                         [("s1", "completed")])
        planned = [event["data"] for event in events if event["type"] == "agent.planned"]
        self.assertEqual(planned[-1]["source"], "planner")

    def test_two_invalid_plans_fall_back_to_react(self):
        row, _events = self._run([
            _say("not json"),
            _say("still not json"),
            _say("fallback answer")])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual(row["result"]["text"], "fallback answer")
        checkpoint = json.loads(self.core.store.db.execute(
            "SELECT checkpoint FROM runs WHERE id=?", (row["id"],)).fetchone()[0])
        self.assertTrue(checkpoint.get("strategy_fallback"))

    def test_a_failed_step_is_replanned_without_losing_completed_work(self):
        row, events = self._run([
            _plan(("s1", "first"), ("s2", "second")),
            _tool(name="tool_undeclared"),
            _plan(("s2", "second")),
            _say("recovered second"),
            _say("final after replan")],
            definition={"max_replan": 1, "max_reflections": 0})
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        result = row["result"]
        self.assertEqual(result["plan"]["replans"], 1)
        self.assertEqual(result["text"], "final after replan")
        revised = [event["data"] for event in events
                   if event["type"] == "agent.plan_revised"]
        self.assertEqual(len(revised), 1)
        self.assertIn("s1", revised[0]["dropped"])

    def test_a_revise_verdict_replans_and_then_synthesises_again(self):
        row, _events = self._run([
            _plan(("s1", "research")),
            _say("research result"),
            _say("draft answer"),
            _say('{"verdict":"revise","issues":["missing date"],'
                 '"instructions":"include the date"}'),
            _plan(("s1", "research")),
            _say("better answer"),
            _say('{"verdict":"pass","issues":[]}')],
            definition={"max_replan": 1, "max_reflections": 1})
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        result = row["result"]
        self.assertEqual(result["text"], "better answer")
        self.assertEqual(result["plan"]["replans"], 1)
        # One reflection round is the configured budget; the revision it triggered is
        # replanned and synthesised again, not reflected on a second time.
        self.assertEqual(result["plan"]["reflections"], 1)

    def test_an_output_schema_is_repaired_after_one_invalid_synthesis(self):
        schema = {"type": "object", "required": ["answer"], "additionalProperties": False,
                  "properties": {"answer": {"type": "string"}}}
        row, _events = self._run([
            _plan(("s1", "compute")),
            _say("computed"),
            _say("not json"),
            _say('{"answer":"structured"}')],
            definition={"output_schema": schema, "max_reflections": 0})
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual(row["result"]["structured"], {"answer": "structured"})

    def test_a_step_tool_call_goes_through_a_child_run(self):
        row, _events = self._run([
            _plan(("s1", "read speed")),
            _tool(arguments=SIGNAL),
            _say("speed read"),
            _say("final with tool"),
            _say('{"verdict":"pass","issues":[]}')],
            definition={"tools": ["builtin.vehicle.read"]})
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual(row["result"]["text"], "final with tool")
        checkpoint = json.loads(self.core.store.db.execute(
            "SELECT checkpoint FROM runs WHERE id=?", (row["id"],)).fetchone()[0])
        self.assertTrue(checkpoint.get("children"), "the plan step's tool call must be a child run")


if __name__ == "__main__":
    unittest.main()
