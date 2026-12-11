"""Autonomous orchestration (SYS-055, SFR-057..060, NFR-045..047).

Planner, Worker, Reviewer and Synthesizer are real independent Agent runs. These tests
drive the phase machine end to end: normal execution, plan repair, allowlist rejection,
review-driven retry/replanning, the three approval gates, artifact spill, chain handoff and
the isolation rules at the entry points.
"""
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.agent.runs.loop import EVENTS
from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.models import OpenAICompatibleBackend
from tests.test_core import ADMIN, manifest, wait_settled

TERMINAL = ("succeeded", "failed", "cancelled", "timed_out", "interrupted")
PERMISSIONS = ["ai.generate", "agent.run", "agent.register", "agent.read",
               "orchestrator.run", "memory.read", "memory.write", "tool.invoke",
               "tool.read"]


def say(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def plan(*steps):
    return say(json.dumps({"steps": [
        {"id": step_id, "agent_id": agent_id, "instruction": instruction,
         "acceptance": acceptance}
        for step_id, agent_id, instruction, acceptance in steps]}))


def review(verdict, issues=None):
    return say(json.dumps({"verdict": verdict, "issues": issues or [],
                           "reason": verdict + " from review"}))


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


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.stubs = []
        self.app_id = "com.example.test"
        self.token = self._install(self.app_id, "off")
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        for stub in self.stubs:
            stub.close()
        self.temp.cleanup()

    # ---------------------------------------------------------------- harness
    def _install(self, app_id, capture):
        m = manifest(app_id=app_id, permissions=PERMISSIONS)
        m["resources"]["ai"] = {"memory_auto_capture": capture}
        return self.core.dispatch(ADMIN, "admin.apps.install",
                                  {"manifest": m, "grants": m["permissions"]})["token"]

    def _endpoint(self, turns):
        stub = StubEndpoint(turns)
        self.stubs.append(stub)
        self.core.runtime.backends["default"] = OpenAICompatibleBackend(
            stub.url, "stub", api_key="k")
        return stub

    def _register(self, token, name, definition=None):
        return self.core.dispatch(token, "agent.register", {
            "name": name, "version": "1.0.0",
            "definition": definition or {"instructions": name + " instructions",
                                         "tools": []}})["id"]

    def _agents(self, token=None):
        token = token or self.token
        return {"planner": self._register(token, "planner"),
                "worker": self._register(token, "worker"),
                "reviewer": self._register(token, "reviewer")}

    @staticmethod
    def _definition(ids, **overrides):
        definition = {"planner_agent_id": ids["planner"],
                      "worker_agent_ids": [ids["worker"]],
                      "reviewer_agent_id": ids["reviewer"]}
        definition.update(overrides)
        return definition

    def _submit(self, definition, token=None, input_value="complete the task",
                budget=None, key=None):
        params = {"definition": definition, "input": input_value}
        if budget is not None:
            params["budget"] = budget
        if key is not None:
            params["idempotency_key"] = key
        return self.core.dispatch(token or self.token, "orchestrator.run", params)

    def _get(self, run_id, token=None):
        return self.core.dispatch(token or self.token, "run.get", {"run_id": run_id})

    def _wait(self, run_id, token=None):
        return wait_settled(self.core, lambda: self._get(run_id, token), TERMINAL,
                            what=run_id, timeout=30)

    def _wait_for(self, predicate, what="condition", timeout=15):
        give_up = time.time() + timeout
        while time.time() < give_up:
            value = predicate()
            if value:
                return value
            time.sleep(0.01)
        self.fail("%s did not happen within %ss" % (what, timeout))

    def _events(self, run_id):
        return self.core.dispatch(self.token, "run.events",
                                  {"run_id": run_id, "cursor": 0})["events"]

    def _event_types(self, run_id):
        return [event["type"] for event in self._events(run_id)]

    def _pending(self, run_id):
        return [approval for approval in
                self.core.dispatch(ADMIN, "admin.approvals.list", {"state": "pending"})
                if approval["run_id"] == run_id]

    def _wait_approval(self, run_id):
        def pending():
            row = self._get(run_id)
            if row["state"] in TERMINAL:
                self.fail("run ended while waiting for a gate: %s %s"
                          % (row["state"], row.get("error")))
            return self._pending(run_id) if row["state"] == "waiting_approval" else None
        return self._wait_for(pending, what="approval gate for " + run_id)[0]

    def _decide(self, approval_id, decision="approved"):
        return self.core.dispatch(ADMIN, "admin.approvals.decide",
                                  {"approval_id": approval_id, "decision": decision})

    def _labels(self, run_id):
        tree = self.core.dispatch(self.token, "run.tree", {"run_id": run_id})
        return {node.get("label") for node in tree["runs"] if node.get("label")}

    def _owner(self, run_id):
        row = self.core.store.db.execute(
            "SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return row, self.core._resolve_app(row["owner"], row["user_id"])

    def _chain(self, token=None):
        """Run one two-step chain and return both roots plus the persisted handoff."""
        token = token or self.token
        ids = self._agents(token)
        self._endpoint([
            plan(("s1", ids["worker"], "do the first half", "first half done"),
                 ("s2", ids["worker"], "do the second half", "second half done")),
            say("first half result"),
            review("pass"),
            plan(("s2b", ids["worker"], "do the second half", "second half done")),
            say("second half result"),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        definition = self._definition(
            ids, max_steps=4,
            chain={"enabled": True, "max_runs": 2, "deadline_ms": 120000})
        run = self._submit(definition, token=token, budget={"timeout_ms": 59000})
        predecessor = self._wait(run["id"], token)
        successor_id = predecessor["result"]["orchestration"]["successor_run_id"]
        successor = self._wait(successor_id, token)
        pred_row, owner = self._owner(run["id"])
        succ_row = self.core.store.db.execute(
            "SELECT * FROM runs WHERE id=?", (successor_id,)).fetchone()
        stored = json.loads(pred_row["checkpoint"])["orchestration"]["handoff"]["request"]
        return {"ids": ids, "run": run, "predecessor": predecessor,
                "successor_id": successor_id, "successor": successor,
                "row": pred_row, "successor_row": succ_row, "owner": owner,
                "stored": stored}

    def _orchestrator_count(self, owner):
        return self.core.store.db.execute(
            "SELECT COUNT(*) FROM runs WHERE owner=? AND kind='orchestrator'",
            (owner,)).fetchone()[0]

    # ------------------------------------------------------------------ tests
    def test_a_plan_runs_worker_reviewer_and_final_review(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "inspect the request", "an answer is produced")),
            say("the step result"),
            review("pass"),
            say("the final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids, max_steps=2))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual(row["result"]["text"], "the final answer")
        orchestration = row["result"]["orchestration"]
        self.assertEqual(orchestration["status"], "completed")
        self.assertEqual(orchestration["replans"], 0)
        self.assertEqual([(step["id"], step["status"])
                          for step in orchestration["steps"]], [("s1", "completed")])
        labels = self._labels(run["id"])
        self.assertTrue({"plan-r0", "ss1-a1", "ss1-a1-rv", "syn-r0", "fin-r0"} <= labels,
                        labels)
        types = self._event_types(run["id"])
        for name in ("orchestrator.planned", "orchestrator.step",
                     "orchestrator.reviewed"):
            self.assertIn(name, types)

    def test_the_tree_shows_planner_worker_and_reviewer(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "do the work", "work is done")),
            say("step result"),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids))
        self._wait(run["id"])
        tree = self.core.dispatch(self.token, "run.tree", {"run_id": run["id"]})
        labelled = {node["label"]: node for node in tree["runs"]
                    if node.get("label")}
        for label in ("plan-r0", "ss1-a1", "ss1-a1-rv", "syn-r0", "fin-r0"):
            self.assertIn(label, labelled)
            self.assertEqual(labelled[label]["kind"], "agent")
            self.assertEqual(labelled[label]["parent_id"], run["id"])
            self.assertEqual(labelled[label]["state"], "succeeded")

    def test_an_invalid_plan_is_repaired_once(self):
        ids = self._agents()
        self._endpoint([
            say("this is not JSON"),
            plan(("s1", ids["worker"], "do the work", "work is done")),
            say("step result"),
            review("pass"),
            say("final"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertIn("plan-r0-fix", self._labels(run["id"]))

    def test_an_invalid_plan_twice_fails_with_plan_failed(self):
        ids = self._agents()
        self._endpoint([say("not JSON"), say("still not JSON")])
        run = self._submit(self._definition(ids))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "PLAN_FAILED")

    def test_an_invalid_plan_is_repaired_once_then_degrades(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "do the first step", "the first step is done"),
                 ("s2", ids["worker"], "do the second step", "the second step is done")),
            say("first result"),
            review("pass"),
            say("second result"),
            review("replan", ["the second step approached it wrong"]),
            say("not JSON"),
            say("still not JSON"),
            say("degraded final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids, max_steps=4, max_replans=1))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        result = row["result"]["orchestration"]
        self.assertEqual(result["status"], "degraded")
        self.assertTrue(result["degraded"])
        self.assertEqual([(step["id"], step["status"]) for step in result["steps"]],
                         [("s1", "completed"), ("s2", "failed")])
        self.assertEqual(row["result"]["text"], "degraded final answer")
        labels = self._labels(run["id"])
        self.assertTrue({"plan-r1", "plan-r1-fix", "syn-r1"} <= labels, labels)

    def test_a_worker_outside_the_allowlist_is_refused(self):
        ids = self._agents()
        intruder = self._register(self.token, "intruder")
        self._endpoint([
            plan(("s1", intruder, "do the forbidden work", "it is done")),
            plan(("s1", intruder, "do the forbidden work", "it is done")),
        ])
        run = self._submit(self._definition(ids))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "PLAN_FAILED")
        self.assertIn("allowlist", row["error"]["message"])

    def test_a_revise_verdict_retries_the_step(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "do the work", "work is done")),
            say("first attempt"),
            review("revise", ["the answer misses a detail"]),
            say("second attempt"),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids, max_step_attempts=2))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        labels = self._labels(run["id"])
        self.assertTrue({"ss1-a1", "ss1-a1-rv", "ss1-a2", "ss1-a2-rv"} <= labels, labels)
        verdicts = [event["data"]["verdict"] for event in self._events(run["id"])
                    if event["type"] == "orchestrator.reviewed"
                    and event["data"].get("step") == "s1"]
        self.assertEqual(verdicts, ["revise", "pass"])

    def test_a_revise_verdict_retries_the_step_then_replans(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "try approach one", "it works")),
            say("first attempt"),
            review("revise", ["the answer misses a detail"]),
            say("second attempt"),
            review("revise", ["the detail is still missing"]),
            plan(("s2", ids["worker"], "try approach two", "it works")),
            say("second approach result"),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids, max_steps=2, max_replans=1,
                                            max_step_attempts=2))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        result = row["result"]["orchestration"]
        self.assertEqual(result["replans"], 1)
        self.assertEqual(result["status"], "completed")
        self.assertEqual([step["id"] for step in result["steps"] if step["status"] == "completed"],
                         ["s2"])
        labels = self._labels(run["id"])
        self.assertTrue({"ss1-a1", "ss1-a2", "plan-r1", "ss2-a1"} <= labels, labels)
        verdicts = [event["data"]["verdict"] for event in self._events(run["id"])
                    if event["type"] == "orchestrator.reviewed"
                    and event["data"].get("step") == "s1"]
        self.assertEqual(verdicts, ["revise", "revise"])

    def test_exhausted_attempts_replan_the_remaining_work(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "try approach one", "it works")),
            say("first attempt"),
            review("replan", ["approach one cannot satisfy the goal"]),
            plan(("s2", ids["worker"], "try approach two", "it works")),
            say("second approach result"),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids, max_steps=2, max_replans=1,
                                            max_step_attempts=1))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        result = row["result"]["orchestration"]
        self.assertEqual(result["replans"], 1)
        self.assertEqual(result["status"], "completed")
        self.assertEqual([step["id"] for step in result["steps"] if step["status"] == "completed"],
                         ["s2"])
        self.assertTrue(any(step["id"] == "s1" and step["status"] == "failed"
                            for step in result["steps"]), result["steps"])
        self.assertIn("plan-r1", self._labels(run["id"]))
        self.assertIn("orchestrator.plan_revised", self._event_types(run["id"]))

    def test_all_three_approval_points_suspend_and_resume(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "do the work", "work is done")),
            say("step result"),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids, approval_points=["plan", "step", "final"]))
        subjects = []
        for _ in range(3):
            gate = self._wait_approval(run["id"])
            subjects.append(gate["subject"])
            self._decide(gate["approval_id"])
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual(subjects, ["orchestrator.plan:r0", "orchestrator.step:r0:ss1:a1",
                                    "orchestrator.final:r0"])
        types = self._event_types(run["id"])
        self.assertEqual(types.count("orchestrator.awaiting_approval"), 3)
        self.assertEqual(types.count("orchestrator.decided"), 3)

    def test_a_rejection_cancels_with_a_code(self):
        ids = self._agents()
        self._endpoint([plan(("s1", ids["worker"], "do the work", "work is done"))])
        run = self._submit(self._definition(ids, approval_points=["plan"]))
        gate = self._wait_approval(run["id"])
        self._decide(gate["approval_id"], "rejected")
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(row["error"]["code"], "APPROVAL_REJECTED")

    def test_a_replanned_gate_gets_a_distinct_id(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "try approach one", "it works")),
            say("first result"),
            review("replan", ["the plan is wrong"]),
            plan(("s2", ids["worker"], "try approach two", "it works")),
            say("second result"),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids, max_steps=2, max_replans=1,
                                            max_step_attempts=1,
                                            approval_points=["plan"]))
        first = self._wait_approval(run["id"])
        self.assertEqual(first["subject"], "orchestrator.plan:r0")
        self._decide(first["approval_id"])
        second = self._wait_approval(run["id"])
        self.assertEqual(second["subject"], "orchestrator.plan:r1")
        self.assertNotEqual(first["approval_id"], second["approval_id"])
        self._decide(second["approval_id"])
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))

    def test_a_large_step_result_spills_to_an_artifact(self):
        ids = self._agents()
        huge = "step-" + ("x" * 20000)
        self._endpoint([
            plan(("s1", ids["worker"], "produce a long result", "it is long")),
            say(huge),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(ids))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        spilled = [event for event in self._events(run["id"])
                   if event["type"] == "agent.tool_result_spilled"]
        self.assertTrue(spilled, "the large result was not spilled")
        artifact_id = spilled[0]["data"]["artifact_id"]
        artifact = self.core.dispatch(self.token, "artifact.get",
                                      {"artifact_id": artifact_id, "limit": 65536})
        self.assertEqual(artifact["content"], huge)
        stored = self.core.store.db.execute(
            "SELECT checkpoint FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
        result = json.loads(stored)["orchestration"]["results"]["s1"]
        self.assertEqual(result["artifact_id"], artifact_id)
        self.assertLessEqual(len(result["text"]), 4096)
        self.assertEqual(result["chars"], len(huge))

    def test_the_synthesis_repairs_an_output_schema_mismatch(self):
        ids = self._agents()
        schema = {"type": "object", "required": ["answer"], "additionalProperties": False,
                  "properties": {"answer": {"type": "string"}}}
        self._endpoint([
            plan(("s1", ids["worker"], "do the work", "work is done")),
            say("step result"),
            review("pass"),
            say("not json"),
            say(json.dumps({"answer": "final answer"})),
            review("pass"),
        ])
        run = self._submit(self._definition(ids, output_schema=schema))
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        self.assertEqual(row["result"]["structured"], {"answer": "final answer"})
        self.assertIn("syn-r0-fix", self._labels(run["id"]))

    def test_a_chain_hands_off_a_successor_root(self):
        chain = self._chain()
        predecessor = chain["predecessor"]
        self.assertEqual(predecessor["state"], "succeeded", predecessor.get("error"))
        orchestration = predecessor["result"]["orchestration"]
        self.assertTrue(orchestration["continued"])
        successor_id = orchestration["successor_run_id"]
        self.assertIn("orchestrator.handoff", self._event_types(chain["run"]["id"]))
        successor = chain["successor"]
        self.assertEqual(successor["state"], "succeeded", successor.get("error"))
        self.assertEqual(successor["result"]["text"], "final answer")
        self.assertEqual([(step["id"], step["status"])
                          for step in successor["result"]["orchestration"]["steps"]],
                         [("s1", "completed"), ("s2b", "completed")])
        stored = chain["stored"]
        self.assertEqual(stored["chain"]["index"], 1)
        self.assertEqual(stored["chain"]["steps_done"], 1)
        self.assertEqual(stored["chain"]["history"][0]["id"], "s1")
        self.assertEqual(stored["idempotency_key"],
                         "orchestrator:%s:1" % stored["chain"]["chain_id"])
        self.assertEqual(chain["successor_row"]["request_key"],
                         stored["idempotency_key"])
        self.assertEqual(successor_id, chain["successor_id"])

    def test_a_replayed_handoff_does_not_create_a_second_successor(self):
        chain = self._chain()
        for _ in range(2):
            replay = self.core.platform.runs.submit(
                chain["owner"], "orchestrator", chain["stored"])
            self.assertEqual(replay["id"], chain["successor_id"])
        self.assertEqual(self._orchestrator_count(chain["row"]["owner"]), 2)

    def test_a_successor_with_a_different_definition_conflicts(self):
        chain = self._chain()
        changed = {**chain["stored"],
                   "definition": {**chain["stored"]["definition"], "max_steps": 3}}
        with self.assertRaises(AiosError) as caught:
            self.core.platform.runs.submit(chain["owner"], "orchestrator", changed)
        self.assertEqual(caught.exception.code, "CONFLICT")
        self.assertEqual(self._orchestrator_count(chain["row"]["owner"]), 2)

    def test_the_budget_is_monotonic_across_the_chain(self):
        chain = self._chain()
        stored = chain["stored"]
        before = stored["chain"]
        for key in ("model_calls", "tool_calls", "child_runs", "max_tokens"):
            self.assertGreaterEqual(before["spent"][key], 0)
            self.assertLessEqual(stored["budget"][key],
                                 max(1, before["budget_cap"][key] - before["spent"][key]))
            self.assertGreaterEqual(stored["budget"][key], 1)
        after = chain["successor"]["result"]["orchestration"]["chain"]
        self.assertEqual(after["chain_id"], before["chain_id"])
        self.assertEqual(after["index"], 1)
        self.assertEqual(after["budget_cap"], before["budget_cap"])
        for key in ("model_calls", "tool_calls", "child_runs", "max_tokens"):
            self.assertGreaterEqual(after["spent"][key], before["spent"][key])
        self.assertGreater(after["steps_done"], before["steps_done"])
        self.assertGreaterEqual(after["replans"], before["replans"])

    def test_the_chain_stops_at_its_limits(self):
        chain = self._chain()
        successor = chain["successor"]
        orchestration = successor["result"]["orchestration"]
        self.assertNotIn("successor_run_id", orchestration)
        self.assertFalse(orchestration.get("continued", False))
        self.assertNotIn("orchestrator.handoff",
                         self._event_types(chain["successor_id"]))
        self.assertEqual(self._orchestrator_count(chain["row"]["owner"]), 2)

        # Every boundary is checked against the same detached state: the chain is only
        # extended when all of index, deadline and budget still have room.
        from aios.agent.runs.executors.orchestrator import _handoff_due
        now = time.time()
        chain_state = {
            "chain_id": "chain-x", "index": 0, "max_runs": 2,
            "deadline_at": now + 3600,
            "budget_cap": {"model_calls": 100, "tool_calls": 100,
                           "child_runs": 100, "max_tokens": 1000000},
            "spent": {"model_calls": 0, "tool_calls": 0,
                      "child_runs": 0, "max_tokens": 0},
            "replans": 0, "steps_done": 1, "history": []}
        state = {"results": {"s1": {"text": "done"}}, "chain": chain_state}
        row = {"deadline": now + 30,
               "budget": json.dumps({"model_calls": 100, "tool_calls": 100,
                                     "child_runs": 100, "max_tokens": 1000000,
                                     "timeout_ms": 120000}),
               "usage": json.dumps({"model_calls": 1})}
        definition = self._definition(
            self._agents(), max_steps=4,
            chain={"enabled": True, "max_runs": 2, "deadline_ms": 120000})
        self.assertTrue(_handoff_due(row, state, definition))

        state["chain"] = {**chain_state, "index": 1}
        self.assertFalse(_handoff_due(row, state, definition))
        state["chain"] = {**chain_state, "deadline_at": now - 1}
        self.assertFalse(_handoff_due(row, state, definition))
        state["chain"] = {
            **chain_state,
            "spent": {"model_calls": 100, "tool_calls": 0,
                      "child_runs": 0, "max_tokens": 0}}
        self.assertFalse(_handoff_due(row, state, definition))
        state["chain"] = chain_state
        state["results"].clear()
        self.assertFalse(_handoff_due(row, state, definition))

    def test_a_continued_predecessor_is_not_captured_as_an_episode(self):
        token = self._install("com.example.orchestrator.memory", "episode")
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        ids = self._agents(token)
        self._endpoint([
            plan(("s1", ids["worker"], "do the first half", "first half done"),
                 ("s2", ids["worker"], "do the second half", "second half done")),
            say("first half result"),
            review("pass"),
            plan(("s2b", ids["worker"], "do the second half", "second half done")),
            say("second half result"),
            review("pass"),
            say("final answer"),
            review("pass"),
        ])
        run = self._submit(self._definition(
            ids, max_steps=4,
            chain={"enabled": True, "max_runs": 2, "deadline_ms": 120000}),
            token=token, budget={"timeout_ms": 59000})
        predecessor = self._wait(run["id"], token)
        successor_id = predecessor["result"]["orchestration"]["successor_run_id"]
        self._wait(successor_id, token)

        def memories():
            return {row[0] for row in self.core.store.db.execute(
                "SELECT key FROM memories WHERE owner=?",
                ("com.example.orchestrator.memory",))}
        keys = self._wait_for(lambda: memories() or None, what="memory capture")
        self.assertNotIn("episode:" + run["id"], keys)
        self.assertIn("episode:" + successor_id, keys)

    def test_cancelling_the_current_root_stops_the_chain(self):
        ids = self._agents()
        self._endpoint([
            plan(("s1", ids["worker"], "do the first half", "first half done"),
                 ("s2", ids["worker"], "do the second half", "second half done")),
            say("first half result"),
            review("pass"),
        ])
        run = self._submit(self._definition(
            ids, max_steps=4, approval_points=["step"],
            chain={"enabled": True, "max_runs": 3, "deadline_ms": 120000}),
            budget={"timeout_ms": 59000})
        gate = self._wait_approval(run["id"])
        self.assertEqual(gate["subject"], "orchestrator.step:r0:ss1:a1")
        self.core.dispatch(self.token, "run.cancel", {"run_id": run["id"]})
        row = self._wait(run["id"])
        self.assertEqual(row["state"], "cancelled")
        self.assertNotIn("orchestrator.handoff", self._event_types(run["id"]))
        count = self.core.store.db.execute(
            "SELECT COUNT(*) FROM runs WHERE owner=? AND kind='orchestrator'",
            ("com.example.test",)).fetchone()[0]
        self.assertEqual(count, 1)

    def test_orchestration_rejects_a_session_and_a_schedule(self):
        ids = self._agents()
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "orchestrator.run", {
                "definition": self._definition(ids), "input": "x",
                "session_id": "session-1"})
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "orchestrator.run", {
                "definition": self._definition(ids), "input": "x",
                "orchestrator_id": "orch-1"})
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "schedule.create", {
                "kind": "orchestrator", "interval_s": 60, "request": {}})
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")

    def test_nested_orchestration_is_refused(self):
        ids = self._agents()
        parent = self.core.dispatch(self.token, "run.submit", {
            "kind": "value",
            "request": {"value": 1, "idempotency_key": "nested-parent"}})
        self._wait(parent["id"])
        _row, owner = self._owner(parent["id"])
        parent_row = self.core.platform.runs.row(owner, parent["id"])
        with self.assertRaises(AiosError) as caught:
            self.core.platform.runs.submit(
                owner, "orchestrator",
                {"definition": self._definition(ids), "input": "x",
                 "idempotency_key": "nested-child"},
                parent=parent_row, label="nested")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("nested", str(caught.exception))

    def test_a_budget_that_cannot_fit_the_worst_case_is_refused(self):
        ids = self._agents()
        definition = self._definition(ids, max_steps=16, max_replans=4,
                                      max_step_attempts=3)
        with self.assertRaises(AiosError) as caught:
            self._submit(definition, key="too-small")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("child_runs", str(caught.exception))

    def test_planner_and_reviewer_must_be_tool_free_at_submission(self):
        tool_agent = self._register(self.token, "tool_planner", {
            "instructions": "plan", "tools": ["builtin.code.execute"]})
        ids = self._agents()
        with self.assertRaises(AiosError) as caught:
            self._submit({"planner_agent_id": tool_agent,
                          "worker_agent_ids": [ids["worker"]],
                          "reviewer_agent_id": ids["reviewer"]}, key="tool-planner")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("must not declare tools", str(caught.exception))

    def test_every_orchestrator_event_is_in_the_vocabulary(self):
        expected = {"orchestrator.planned", "orchestrator.plan_revised",
                    "orchestrator.step", "orchestrator.reviewed",
                    "orchestrator.awaiting_approval", "orchestrator.decided",
                    "orchestrator.handoff"}
        self.assertTrue(expected <= EVENTS)


if __name__ == "__main__":
    unittest.main()
