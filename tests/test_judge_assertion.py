"""Judge assertions (DDS-053) with a scripted model: the full scoring path end-to-end.

The judge call goes through the same run engine as any model call, so the test builds a
Core whose boot backend answers with score JSON - ScriptedBackend rather than a bespoke
stub, so capabilities and prompt flattening stay on the real path.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from tests.test_core import ADMIN, manifest, wait_settled
from tests.test_long_output import ScriptedBackend

GRANTS = ["agent.register", "agent.read", "agent.run", "ai.generate", "tool.read",
          "dataset.register", "dataset.read", "evaluation.run", "ai.session"]


class JudgeCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        # Each evaluation run makes at least two model calls: the case child, then the
        # judge. The case child's answer is what the judge scores.
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN,
                         simulate_vehicle=True, backend=ScriptedBackend(
                             answers=["Hello! Welcome aboard.",
                                      '{"score": 0.9, "rationale": "greets"}']))
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": manifest("com.example.judge", list(GRANTS)),
                                        "grants": list(GRANTS)})
        self.token = installed["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})
        self.agent_id = self.core.dispatch(self.token, "agent.register", {
            "name": "greeter", "version": "1.0.0",
            "definition": {"instructions": "say hello", "tools": [], "max_steps": 1}})["id"]

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def settle(self, run_id):
        row = wait_settled(self.core, lambda: self.core.dispatch(
            self.token, "run.get", {"run_id": run_id}),
            states=("succeeded", "failed", "cancelled", "timed_out", "interrupted"), what="eval")
        result = row["result"]
        if isinstance(result, str):
            result = json.loads(result)
        return result

    def run_eval(self, key, cases, **params):
        run = self.core.dispatch(self.token, "evaluation.run",
                                 {"agent_id": self.agent_id, "idempotency_key": key,
                                  "cases": cases, **params})
        return self.settle(run["id"])

    def test_a_judge_case_scores_the_output(self):
        cases = [{"name": "greet", "input": "hello",
                  "judge": {"judge_prompt": "Score 1 if the output greets."}}]
        result = self.run_eval("j1", cases)
        case = result["cases"][0]
        self.assertTrue(case["passed"])
        self.assertEqual(case["judge"]["score"], 0.9)
        self.assertEqual(case["judge"]["min_score"], 0.7)
        self.assertEqual(case["judge"]["rationale"], "greets")

    def test_a_judge_score_below_min_score_fails_the_case(self):
        self.core.runtime.backend.answers[:] = ["Goodbye.", '{"score": 0.3, "rationale": "rude"}']
        cases = [{"name": "greet", "input": "hello",
                  "judge": {"judge_prompt": "Score it.", "min_score": 0.5}}]
        result = self.run_eval("j2", cases)
        case = result["cases"][0]
        self.assertFalse(case["passed"])
        self.assertEqual(case["judge"]["score"], 0.3)
        self.assertEqual(case["judge"]["min_score"], 0.5)

    def test_a_failed_judge_child_records_a_case_error(self):
        self.core.runtime.backend.fail_calls.add(1)
        cases = [{"name": "greet", "input": "hello",
                  "judge": {"judge_prompt": "Score it."}}]
        result = self.run_eval("j3", cases)
        case = result["cases"][0]
        self.assertFalse(case["passed"])
        self.assertIn("error", case)
        self.assertNotIn("judge", case)


if __name__ == "__main__":
    unittest.main()
