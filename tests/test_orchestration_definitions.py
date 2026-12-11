"""The orchestration definition and its plan contract.

The definition names registered Agents rather than describing them. These tests pin the
closed field set, the allowlist/role separation, the chain completeness rule and the plan
validation that turns untrusted Planner output into a bounded linear step table.
"""
import unittest

from aios.agent import definitions
from aios.agent.runs.executors.orchestrator import _validate_plan
from aios.infra.errors import AiosError

BASE = {"planner_agent_id": "planner", "worker_agent_ids": ["worker"],
        "reviewer_agent_id": "reviewer"}


def _definition(**overrides):
    return {**BASE, **overrides}


class DefinitionTests(unittest.TestCase):
    def assertInvalid(self, definition, fragment=None):
        with self.assertRaises(AiosError) as caught:
            definitions.orchestrator(definition)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        if fragment:
            self.assertIn(fragment, str(caught.exception))

    def test_the_definition_is_closed(self):
        self.assertInvalid(_definition(instructions="planner is not inline"),
                           "unknown orchestrator field")
        self.assertInvalid({"worker_agent_ids": ["worker"],
                            "reviewer_agent_id": "reviewer"})
        self.assertInvalid(_definition(max_steps=0), "max_steps")
        self.assertInvalid(_definition(max_steps=17), "max_steps")
        self.assertInvalid(_definition(max_replans=5), "max_replans")
        self.assertInvalid(_definition(max_step_attempts=4), "max_step_attempts")

    def test_planner_and_reviewer_must_not_be_workers(self):
        self.assertInvalid(_definition(planner_agent_id="worker"),
                           "planner and reviewer must not appear")
        self.assertInvalid(_definition(reviewer_agent_id="worker"),
                           "planner and reviewer must not appear")
        self.assertInvalid(_definition(worker_agent_ids=["worker", "worker"]),
                           "duplicate worker_agent_id")
        self.assertInvalid(_definition(worker_agent_ids=[]), "1..8")

    def test_planner_and_reviewer_must_be_tool_free(self):
        # The rubric is enforced where the referenced assets are known: both the bus and
        # the executor ask `_resolve(..., tool_free=True)`. A tool-bearing planner could
        # act before the allowlist decision; a tool-bearing reviewer could act during
        # review. This test exercises that shared check with a minimal fake registry.
        from types import SimpleNamespace
        from aios.agent.runs.executors.orchestrator import _resolve

        class Assets:
            def get(self, app, kind, agent_id):
                return {"definition": {"instructions": "act",
                                       "tools": ["builtin.code.execute"]}}

        platform = SimpleNamespace(assets=Assets())
        with self.assertRaises(AiosError) as caught:
            _resolve(platform, {}, "agent", tool_free=True)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("must not declare tools", str(caught.exception))

    def test_a_chain_block_must_be_complete(self):
        self.assertInvalid(_definition(chain={"enabled": True}),
                           "requires max_runs and deadline_ms")
        self.assertInvalid(_definition(chain={"enabled": False, "max_runs": 2}),
                           "must not carry limits")
        self.assertInvalid(_definition(chain={"enabled": True, "max_runs": 9,
                                              "deadline_ms": 60000}), "max_runs")
        self.assertInvalid(_definition(chain={"enabled": True, "max_runs": 2,
                                              "deadline_ms": 1000}), "deadline_ms")
        self.assertInvalid(_definition(chain={"enabled": True, "max_runs": 2,
                                              "deadline_ms": 60000, "loop": True}),
                           "unknown chain field")
        definitions.orchestrator(_definition(
            chain={"enabled": True, "max_runs": 2, "deadline_ms": 60000}))
        definitions.orchestrator(_definition(chain={"enabled": False}))

    def test_an_oversize_definition_is_refused(self):
        definition = _definition(
            input_schema={"type": "string", "description": "x" * 70000})
        with self.assertRaises(AiosError) as caught:
            definitions.orchestrator(definition)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("64 KiB", str(caught.exception))

    def test_permissions_must_include_the_children(self):
        self.assertInvalid(_definition(permissions=["orchestrator.run"]),
                           "must include agent.run and ai.generate")
        self.assertInvalid(_definition(permissions=["not.a.permission"]),
                           "invalid orchestrator permission narrowing")
        definitions.orchestrator(_definition(permissions=["agent.run", "ai.generate"]))

    def test_approval_points_are_a_closed_subset(self):
        self.assertInvalid(_definition(approval_points=["plan", "plan"]))
        self.assertInvalid(_definition(approval_points=["plan", "everything"]))
        definitions.orchestrator(_definition(approval_points=["plan", "step", "final"]))


class PlanValidationTests(unittest.TestCase):
    def setUp(self):
        self.definition = {"worker_agent_ids": ["w1", "w2"], "max_steps": 3}
        self.state = {"results": {}, "issues": {}}

    def _plan(self, *steps):
        return {"steps": list(steps)}

    def _step(self, step_id="s1", agent_id="w1", **overrides):
        return {"id": step_id, "agent_id": agent_id,
                "instruction": "do the work", "acceptance": "the work is done",
                **overrides}

    def test_a_worker_must_be_in_the_allowlist(self):
        with self.assertRaises(AiosError) as caught:
            _validate_plan(self._plan(self._step(agent_id="intruder")),
                           self.state, self.definition)
        self.assertEqual(caught.exception.code, "MODEL_OUTPUT_INVALID")
        self.assertIn("allowlist", str(caught.exception))

    def test_the_plan_is_linear_and_bounded(self):
        with self.assertRaises(AiosError):
            _validate_plan(self._plan(self._step(**{"depends_on": ["s0"]})),
                           self.state, self.definition)
        with self.assertRaises(AiosError):
            _validate_plan(self._plan(self._step(step_id="S1")),
                           self.state, self.definition)
        with self.assertRaises(AiosError):
            _validate_plan(self._plan(self._step(step_id="s1"),
                                      self._step(step_id="s1")),
                           self.state, self.definition)
        with self.assertRaises(AiosError):
            _validate_plan(self._plan(self._step(instruction="")),
                           self.state, self.definition)
        with self.assertRaises(AiosError):
            _validate_plan(self._plan(self._step(instruction="x" * 4097)),
                           self.state, self.definition)
        with self.assertRaises(AiosError):
            _validate_plan(self._plan(self._step(step_id="s1"),
                                      self._step(step_id="s2"),
                                      self._step(step_id="s3"),
                                      self._step(step_id="s4")),
                           self.state, self.definition)

    def test_completed_and_failed_ids_cannot_be_reused(self):
        self.state["results"]["s1"] = {"text": "done"}
        with self.assertRaises(AiosError) as caught:
            _validate_plan(self._plan(self._step(step_id="s1")),
                           self.state, self.definition)
        self.assertIn("already completed", str(caught.exception))
        self.state["results"].clear()
        self.state["issues"]["s1"] = ["rejected"]
        with self.assertRaises(AiosError) as caught:
            _validate_plan(self._plan(self._step(step_id="s1")),
                           self.state, self.definition)
        self.assertIn("already failed", str(caught.exception))

    def test_a_plan_may_only_use_the_remaining_step_slots(self):
        self.state["results"]["a"] = {"text": "done"}
        self.state["results"]["b"] = {"text": "done"}
        steps = [self._step(step_id="s1"), self._step(step_id="s2")]
        with self.assertRaises(AiosError) as caught:
            _validate_plan(self._plan(*steps), self.state, self.definition)
        self.assertIn("remaining slot", str(caught.exception))
        _validate_plan(self._plan(self._step(step_id="s1")),
                       self.state, self.definition)


if __name__ == "__main__":
    unittest.main()
