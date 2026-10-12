"""An Agent references a Workflow directly, without wrapping it as a Skill.

This is the prerequisite for splitting Skill (method layer) from Workflow (orchestration
layer): a Skill that stops carrying DAGs must leave the DAG reachable from a model, and
this is the path that does it. contracts/00-glossary.md defines the two layers.

Only existing mechanisms are used - `workflow.register`, the agent's function table, and
the shared child-run harness - so this also guards that composition.

Note: an Agent step runs as a Run, so a bad reference or a missing permission surfaces as
a *failed run*, not as a synchronous exception. Only registration-time validation raises.
"""
import json
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.models import FixtureBackend
from tests.test_core import ADMIN, manifest


class AgentWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, backend=FixtureBackend(), simulate_vehicle=True)
        m = manifest(permissions=["agent.read", "agent.register", "agent.run",
                                  "workflow.read", "workflow.register", "workflow.execute",
                                  "skill.read", "skill.register",
                                  "tool.invoke", "tool.read", "network.request",
                                  "vehicle.state.read"])
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def register_workflow(self, name="speed.report"):
        return self.core.dispatch(self.token, "workflow.register", {
            "name": name, "version": "1.0.0",
            "definition": {
                "input_schema": {"type": "object",
                                 "properties": {"signal": {"type": "string"}},
                                 "additionalProperties": True},
                "nodes": [{"id": "read", "kind": "tool",
                           "params": {"tool_id": "builtin.vehicle.read",
                                      "arguments": {"signal": "vehicle.state.speed_kph"}}}]}})

    def register_agent(self, workflows=None):
        return self.core.dispatch(self.token, "agent.register", {
            "name": "driver-assistant", "version": "1.0.0",
            "definition": {"instructions": "Use the speed report when asked.",
                           "tools": ["builtin.vehicle.read"],
                           "workflows": workflows or []}})

    def run_to_terminal(self, run_id, token=None):
        for _ in range(300):
            row = self.core.dispatch(token or self.token, "run.get", {"run_id": run_id})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                return row
        raise AssertionError("run never finished")

    def test_agent_definition_accepts_workflows(self):
        workflow = self.register_workflow()
        agent = self.register_agent([workflow["id"]])
        self.assertEqual(agent["definition"]["workflows"], [workflow["id"]])

    def test_workflows_field_is_validated(self):
        for bad in ("speed.report", [None], [""], [""], list(range(17)), [1, 2]):
            with self.assertRaises(AiosError) as caught:
                self.register_agent(bad)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT", repr(bad))

    def test_unknown_workflow_fails_the_run(self):
        agent = self.register_agent(["nope"])
        run = self.core.dispatch(self.token, "agent.run",
                                 {"agent_id": agent["id"], "input": "speed?",
                                  "idempotency_key": "w-1"})
        row = self.run_to_terminal(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertIn(row["error"]["code"], ("NOT_FOUND", "PERMISSION_DENIED"))

    def test_undeclared_workflow_execute_permission_blocks_the_run(self):
        workflow = self.register_workflow()
        m = manifest("com.example.noon", permissions=["agent.read", "agent.register",
                                                      "agent.run", "tool.invoke", "tool.read"])
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        agent = self.core.dispatch(token, "agent.register", {
            "name": "a2", "version": "1.0.0",
            "definition": {"instructions": "x", "workflows": [workflow["id"]]}})
        run = self.core.dispatch(token, "agent.run",
                                 {"agent_id": agent["id"], "input": "speed?",
                                  "idempotency_key": "w-2"})
        row = self.run_to_terminal(run["id"], token)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "PERMISSION_DENIED")

    def test_simultaneous_skill_and_workflow_functions(self):
        """A Skill and a Workflow may coexist; each keeps its own reference."""
        skill = self.core.dispatch(self.token, "skill.register", {
            "name": "method", "version": "1.0.0",
            "definition": {"description": "how to judge", "instructions": "be brief"}})
        workflow = self.register_workflow()
        agent = self.core.dispatch(self.token, "agent.register", {
            "name": "mixed", "version": "1.0.0",
            "definition": {"instructions": "x", "skills": [skill["id"]],
                           "workflows": [workflow["id"]]}})
        definition = json.loads(self.core.store.db.execute(
            "SELECT definition FROM platform_assets WHERE id=?", (agent["id"],)).fetchone()[0])
        self.assertEqual(definition["skills"], [skill["id"]])
        self.assertEqual(definition["workflows"], [workflow["id"]])


if __name__ == "__main__":
    unittest.main()
