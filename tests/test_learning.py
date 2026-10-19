"""Learning: strategy preferences only, structurally barred from being an authority.

docs/agno-comparison.md flagged the tension - automatic learning vs. the invariant that
derived state is never an authority source. These tests pin the resolution: the learned
record has nowhere to put a permission, hints are re-filtered through the caller's grants,
and a forged signal cannot widen anything.

Contracts: 11-scheduling-and-learning.md §3.
"""
import json
import unittest

from aios.infra.errors import AiosError
from aios.services.learning.learning import FORBIDDEN_SIGNAL_KEYS, SIGNALS
from aios.models import FixtureBackend
from tests.test_core import ADMIN, manifest
from tests.test_platform import PlatformCase

VEHICLE_ARG = {"signal": "vehicle.energy.battery_percent"}


class ToolUser(FixtureBackend):
    """Runs a single vehicle.read tool call, then answers."""

    calls = 0

    def agent_step(self, messages, tools, max_tokens, timeout):
        if any(m["role"] == "tool" for m in messages):
            return {"text": "done", "tool_calls": [], "simulated": True}
        return {"text": "", "tool_calls": [{"id": "c1", "name": "tool_0",
                   "arguments": dict(VEHICLE_ARG)}], "simulated": True}


class FailingToolUser(FixtureBackend):
    """Always calls a tool that will be rejected, so the run fails."""

    def agent_step(self, messages, tools, max_tokens, timeout):
        return {"text": "", "tool_calls": [{"id": "c1", "name": "tool_0",
                   "arguments": {"signal": "vehicle.unknown.signal"}}], "simulated": True}


class LearningCase(PlatformCase):
    def learner_app(self, application_id="com.example.learn",
                    permissions=None, tools=("builtin.vehicle.read",)):
        granted = permissions or ["agent.register", "agent.read", "agent.run", "ai.generate",
                                  "tool.read", "tool.invoke", "vehicle.energy.read"]
        m = manifest(application_id, granted)
        m["resources"].update({"ai": {"model_calls": 1024, "tool_calls": 32, "child_runs": 32,
                                      "max_tokens": 134217728, "timeout_ms": 120000}})
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        agent = self.core.dispatch(token, "agent.register",
                                   {"name": "tool-user", "definition": {
                                       "instructions": "use the tool", "tools": list(tools),
                                       "max_steps": 3}})["id"]
        return token, agent

    def run_agent(self, token, agent, times=3, key="k"):
        states = []
        for i in range(times):
            run = self.core.dispatch(token, "agent.run",
                                     {"agent_id": agent, "input": "go", "max_steps": 3,
                                      "idempotency_key": "%s%d" % (key, i)})
            result = self.wait_run(token, run["id"])
            states.append(result["state"])
        return states

    def wait_run(self, token, run_id):
        import time
        for _ in range(500):
            state = self.core.dispatch(token, "run.get", {"run_id": run_id})
            if state["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                return state
            time.sleep(0.01)
        self.fail("run did not settle: " + run_id)

    def signals(self, owner=None):
        rows = self.core.store.db.execute(
            "SELECT signal,value,samples,successes FROM learning_signals"
            + (" WHERE owner=?" if owner else "") + " ORDER BY signal,value",
            (owner,) if owner else ()).fetchall()
        return [dict(r) for r in rows]


class SignalRecordingTests(LearningCase):
    def test_repeated_successful_runs_establish_a_preference(self):
        token, agent = self.learner_app()
        self.core.runtime.backend = ToolUser()
        self.assertEqual(self.run_agent(token, agent, times=3), ["succeeded"] * 3)
        prefs = self.core.dispatch(token, "learning.preferences", {})
        self.assertTrue(prefs)
        self.assertEqual(prefs[0]["signal"], "tool_choice")
        self.assertEqual(prefs[0]["value"], "builtin.vehicle.read")
        self.assertEqual(prefs[0]["score"], 1.0)
        self.assertGreaterEqual(prefs[0]["samples"], 2)

    def test_a_single_observation_is_not_enough_to_be_trusted(self):
        token, agent = self.learner_app()
        self.core.runtime.backend = ToolUser()
        self.run_agent(token, agent, times=1)
        self.assertEqual(self.core.dispatch(token, "learning.preferences", {}), [],
                         "one sample is not evidence")

    def test_a_failing_run_records_the_failure_not_the_success(self):
        token, agent = self.learner_app()
        self.core.runtime.backend = FailingToolUser()
        states = self.run_agent(token, agent, times=2)
        self.assertEqual(states, ["failed", "failed"])
        recorded = self.signals()
        self.assertTrue(any(s["value"].startswith("failed:") for s in recorded),
                        "a failure must be visible to the preference calculation")

    def test_failures_lower_the_score_rather_than_being_ignored(self):
        token, agent = self.learner_app()
        self.core.runtime.backend = ToolUser()
        self.run_agent(token, agent, times=4)
        good = self.core.dispatch(token, "learning.preferences", {})[0]["score"]
        self.assertEqual(good, 1.0)
        self.core.runtime.backend = FailingToolUser()
        self.run_agent(token, agent, times=2, key="bad")
        prefs = self.core.dispatch(token, "learning.preferences", {})
        self.assertTrue(any(p["score"] < 1.0 for p in prefs),
                        "observed failures must reduce confidence")

    def test_learning_is_scoped_to_one_installation_and_user(self):
        token, agent = self.learner_app()
        self.core.runtime.backend = ToolUser()
        self.run_agent(token, agent, times=3)
        self.assertTrue(self.signals())
        other, other_agent = self.learner_app("com.example.other")
        self.assertEqual(self.core.dispatch(other, "learning.preferences", {}), [],
                         "another installation must not inherit the preference")

    def test_learning_does_not_change_the_run_outcome(self):
        token, agent = self.learner_app()
        self.core.runtime.backend = ToolUser()
        # a corrupt signal table must not be able to fail a healthy run
        self.core.store.db.execute("INSERT INTO learning_signals VALUES(?,?,?,?,?,?,?,?)",
                                   (self.installation, "driver", "tool_choice", "x" * 999, 1, 1, None, 0))
        self.assertEqual(self.run_agent(token, agent, times=1), ["succeeded"])

    def test_uninstall_removes_what_was_learned(self):
        token, agent = self.learner_app("com.example.unlearned")
        self.core.runtime.backend = ToolUser()
        self.run_agent(token, agent, times=3)
        self.assertTrue(self.signals())
        installed = self.core.store.db.execute("SELECT id FROM apps WHERE manifest LIKE ?",
                                               ("%com.example.unlearned%",)).fetchone()
        self.core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": installed["id"]})
        self.assertEqual(self.signals(), [])

    def test_an_application_can_forget_its_own_preferences(self):
        token, agent = self.learner_app()
        self.core.runtime.backend = ToolUser()
        self.run_agent(token, agent, times=3)
        self.assertTrue(self.core.dispatch(token, "learning.forget", {})["forgotten"])
        self.assertEqual(self.core.dispatch(token, "learning.preferences", {}), [])


class LearningCannotGrantAuthorityTests(LearningCase):
    def test_the_learned_table_has_no_column_that_could_hold_authority(self):
        columns = [d[0] for d in self.core.store.db.execute(
            "SELECT * FROM learning_signals LIMIT 0").description]
        for forbidden in ("grants", "authority", "permission", "token_hash", "credential",
                          "manifest", "token"):
            self.assertNotIn(forbidden, columns,
                             "learning must not be able to store authority material")

    def test_only_strategy_signals_are_accepted(self):
        self.assertEqual(set(SIGNALS), {"retrieval_source", "tool_choice"})
        token, agent = self.learner_app()
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "learning.hint", {"signal": "tool_grant"})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_authority_shaped_words_are_refused_in_a_signal(self):
        from aios.services.learning.learning import _validate_signal
        for bad in ("grants=storage.private", "permission ai.generate", "token abc",
                    "credential hash", "authority admin"):
            with self.assertRaises(AiosError) as caught:
                _validate_signal("retrieval_source", bad)
            self.assertEqual(caught.exception.code, "PERMISSION_DENIED")

    def test_a_forged_signal_cannot_surface_an_unauthorised_tool(self):
        # Even if the table is written directly, hint() re-filters against the caller's
        # grants, so a forged preference cannot suggest a tool the credential forbids.
        token, agent = self.learner_app()
        self.core.store.db.execute("INSERT INTO learning_signals VALUES(?,?,?,?,?,?,?,?)",
                                   (self.installation, "driver", "tool_choice",
                                    "builtin.memory.remember", 9, 9, None, 0))
        hint = self.core.dispatch(token, "learning.hint", {"signal": "tool_choice"})
        self.assertNotIn("builtin.memory.remember", hint["preferred_tools"])

    def test_a_hint_never_widens_what_the_agent_may_call(self):
        # the hint is advisory text; Tools.prepare still re-permits every invocation
        token, agent = self.learner_app(tools=("builtin.vehicle.read",))
        self.core.runtime.backend = ToolUser()
        self.run_agent(token, agent, times=3)
        hint = self.core.dispatch(token, "learning.hint", {"signal": "tool_choice"})
        self.assertIn("builtin.vehicle.read", hint["preferred_tools"])
        self.assertEqual(self.core.dispatch(token, "app.self", {})["grants"].count("memory.write"), 0)
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "memory.remember", {"content": "nope"})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")

    def test_a_hint_requires_the_tool_invoke_grant(self):
        token, agent = self.learner_app(
            permissions=["agent.register", "agent.read", "agent.run", "ai.generate", "tool.read"])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "learning.hint", {"signal": "tool_choice"})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")

    def test_learning_reports_its_own_basis(self):
        token, agent = self.learner_app()
        self.core.runtime.backend = ToolUser()
        self.run_agent(token, agent, times=3)
        hint = self.core.dispatch(token, "learning.hint", {"signal": "tool_choice"})
        self.assertEqual(hint["basis"], "observed-run-outcomes",
                         "a hint must be attributable to how it was produced")


if __name__ == "__main__":
    unittest.main()