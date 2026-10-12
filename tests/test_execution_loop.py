"""The mandatory execution loop (contracts/08-execution-loop.md).

Locks the parts of the spec that are enforced in code: closed event vocabulary, the Guard
re-check, explicit termination, and the M3 no-progress backstop.
"""
import json
import tempfile
import unittest
from pathlib import Path

from aios.agent.runs.loop import (EVENTS, OUTCOMES, StallDetector, event, guard, headroom,
                             progress_token, record_degraded, retry_backoff, should_degrade,
                             terminate)
from aios.infra.errors import AiosError
from aios.control.core import Core
from aios.models import FixtureBackend
from tests.test_core import ADMIN, manifest


class VocabularyTests(unittest.TestCase):
    def test_every_event_emitted_in_the_tree_is_in_the_vocabulary(self):
        import re
        from pathlib import Path as P
        root = P("D:/owner/AIOS/aios")
        emitted = set()
        for path in root.rglob("*.py"):
            if "__pycache__" in str(path):
                continue
            for name in re.findall(r'\.event\([^,]+,\s*"([^"]+)"', path.read_text(encoding="utf-8")):
                emitted.add(name)
        # `run.` is a template used by Runs.event for lifecycle transitions
        leaked = {n for n in emitted if n not in EVENTS and not n.endswith(".") and n != "run."}
        self.assertEqual(leaked, set(), "events outside the vocabulary: %s" % sorted(leaked))

    def test_unknown_event_name_is_refused(self):
        class FakeRuns:
            def __init__(self):
                self.seen = []

            def event(self, run_id, name, data):
                self.seen.append((run_id, name, data))
                return None
        runs = FakeRuns()
        with self.assertRaises(AiosError) as caught:
            event(runs, {"id": "run.x"}, "totally.made_up", {})
        self.assertEqual(caught.exception.code, "PROTOCOL_ERROR")
        self.assertEqual(runs.seen, [])
        event(runs, {"id": "run.x"}, "loop.progress", {"phase": "act"})
        self.assertEqual(runs.seen[0][1], "loop.progress")

    def test_illegal_outcome_is_refused(self):
        class FakeRuns:
            def event(self, run_id, name, data):
                return None
        with self.assertRaises(AiosError) as caught:
            terminate(FakeRuns(), {"id": "run.x"}, "vibes")
        self.assertEqual(caught.exception.code, "PROTOCOL_ERROR")
        for outcome in OUTCOMES:
            self.assertEqual(terminate(FakeRuns(), {"id": "run.x"}, outcome), outcome)


class GuardTests(unittest.TestCase):
    class FakeRuns:
        pass

    def row(self, budget=None, usage=None):
        return {"id": "run.x", "budget": json.dumps(budget or {"model_calls": 4, "tool_calls": 4,
                                                              "child_runs": 4, "max_tokens": 100}),
                "usage": json.dumps(usage or {"model_calls": 0, "tool_calls": 0,
                                              "child_runs": 0, "max_tokens": 0})}

    def test_guard_passes_while_budget_and_limit_allow(self):
        self.assertTrue(guard(self.FakeRuns(), self.row(), {}, step=0, limit=4))

    def test_guard_refuses_exhausted_budget(self):
        # the Guard is a pre-check: it fires when the budget is *already* gone, so that an
        # action is never started past the limit (M7). charge() is what enforces increments.
        for kind in ("model_calls", "tool_calls", "child_runs", "max_tokens"):
            usage = {"model_calls": 0, "tool_calls": 0, "child_runs": 0, "max_tokens": 0}
            usage[kind] = 101
            with self.assertRaises(AiosError, msg=kind) as caught:
                guard(self.FakeRuns(), self.row(usage=usage), {})
            self.assertEqual(caught.exception.code, "BUDGET_EXCEEDED")
            self.assertIn(kind, caught.exception.message)

    def test_guard_refuses_step_limit(self):
        with self.assertRaises(AiosError) as caught:
            guard(self.FakeRuns(), self.row(), {}, step=4, limit=4)
        self.assertEqual(caught.exception.code, "STEP_LIMIT")


class ProgressTokenTests(unittest.TestCase):
    def test_token_changes_only_when_the_checkpoint_changes(self):
        base = {"nodes": {"a": {"state": "running"}}, "outputs": {}}
        self.assertEqual(progress_token(base), progress_token(dict(base)))
        self.assertNotEqual(progress_token(base), progress_token({**base, "outputs": {"a": 1}}))

    def test_token_is_stable_across_key_order(self):
        self.assertEqual(progress_token({"a": 1, "b": 2}), progress_token({"b": 2, "a": 1}))


class StallDetectorTests(unittest.TestCase):
    def test_stall_counts_only_when_nothing_is_outstanding(self):
        detector = StallDetector(3)
        # outstanding work is waiting, not spinning
        for _ in range(10):
            self.assertEqual(detector.observe("run.a", "same", outstanding=True), (0, False))
        # nothing outstanding and the checkpoint never changes: this is a stall.
        # The first observation only establishes the baseline.
        for expected in (0, 1, 2, 3):
            stall, _ = detector.observe("run.b", "same", outstanding=False)
            self.assertEqual(stall, expected)

    def test_progress_resets_the_count(self):
        detector = StallDetector(3)
        detector.observe("run.a", "t1", outstanding=False)
        detector.observe("run.a", "t1", outstanding=False)
        self.assertEqual(detector.observe("run.a", "t2", outstanding=False)[0], 0)
        self.assertEqual(detector.observe("run.a", "t2", outstanding=False)[0], 1)

    def test_release_forgets_a_finished_run(self):
        detector = StallDetector(2)
        detector.observe("run.a", "t", outstanding=False)
        detector.release("run.a")
        # a re-observed run starts from a fresh baseline
        self.assertEqual(detector.observe("run.a", "t", outstanding=False)[0], 0)

    def test_oscillation_is_detected_when_states_repeat(self):
        detector = StallDetector(8)
        # an A->B->A->B cycle: each checkpoint changes, so the stall count stays 0
        tokens = ["A", "B", "A", "B", "A"]
        results = [detector.observe("run.c", t, outstanding=False) for t in tokens]
        self.assertEqual([s for s, _ in results], [0, 0, 0, 0, 0], "no stall: state keeps changing")
        self.assertFalse(results[0][1])
        self.assertFalse(results[1][1])
        # revisiting A is the third visit -> oscillation
        self.assertTrue(results[2][1], "revisiting A should be flagged")
        self.assertTrue(results[4][1])

    def test_oscillation_is_not_flagged_while_waiting_on_outstanding_work(self):
        detector = StallDetector(8)
        for token in ("A", "B", "A", "B"):
            _, oscillating = detector.observe("run.d", token, outstanding=True)
            self.assertFalse(oscillating, "waiting on a child is not oscillating")


class BackstopTests(unittest.TestCase):
    """The scheduler must fail a spinning executor rather than run it to the deadline."""

    def test_executor_that_never_progresses_fails_with_loop_no_progress(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        core = Core(Path(directory.name) / "core.db", ADMIN, backend=FixtureBackend(), simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest("com.example.spin", ["agent.run", "ai.generate", "workflow.register",
                                          "workflow.execute", "workflow.read", "agent.register",
                                          "agent.read", "tool.read"])
        installed = core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})

        spin = {"id": "spin", "kind": "workflow", "definition": {"nodes": []}}
        original = core.platform.step
        core.platform.step = lambda app, row, request, checkpoint: WAIT_MARKER
        try:
            run_id = core.dispatch(token, "run.submit", {
                "kind": "workflow",
                "request": {"definition": {"nodes": [{"id": "a", "kind": "wait",
                                                      "params": {"topic": "never"}}]}, "idempotency_key": "spin"}})["id"]
            state = None
            for _ in range(400):
                state = core.dispatch(token, "run.get", {"run_id": run_id})
                if state["state"] in ("failed", "succeeded", "cancelled", "timed_out"):
                    break
                core.tick()
        finally:
            core.platform.step = original
        self.assertEqual(state["state"], "failed")
        # A frozen checkpoint is caught immediately as oscillation (M9) before the stall
        # counter (M3) can accumulate; either refusal is correct, both must be specific.
        self.assertIn(state["error"]["code"], ("LOOP_NO_PROGRESS", "LOOP_OSCILLATING"))

    def test_cycling_executor_that_changes_state_is_caught_as_oscillating(self):
        """A loop that keeps mutating state but never converges must not run to the budget."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        core = Core(Path(directory.name) / "core.db", ADMIN, backend=FixtureBackend(), simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest("com.example.cycle", ["workflow.register", "workflow.execute", "workflow.read",
                                           "ai.generate"])
        installed = core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        original = core.platform.step
        flips = {"n": 0}

        def oscillating_step(app, row, request, checkpoint):
            # change the checkpoint every iteration so the stall counter never trips,
            # but only ever cycle between two states
            flips["n"] += 1
            checkpoint["flip"] = flips["n"] % 2
            platform_store_save(core, row, checkpoint)
            return WAIT_MARKER

        def platform_store_save(core, row, checkpoint):
            core.store.db.execute("UPDATE runs SET checkpoint=? WHERE id=?",
                                  (json.dumps(checkpoint), row["id"]))

        core.platform.step = oscillating_step
        try:
            run_id = core.dispatch(token, "run.submit", {
                "kind": "workflow",
                "request": {"definition": {"nodes": [{"id": "a", "kind": "wait",
                                                      "params": {"topic": "never"}}]}, "idempotency_key": "cyc"}})["id"]
            state = None
            for _ in range(400):
                state = core.dispatch(token, "run.get", {"run_id": run_id})
                if state["state"] in ("failed", "succeeded", "cancelled", "timed_out"):
                    break
                core.tick()
        finally:
            core.platform.step = original
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["error"]["code"], "LOOP_OSCILLATING")

    def test_normal_multi_node_workflow_is_not_flagged(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        core = Core(Path(directory.name) / "core.db", ADMIN, backend=FixtureBackend(), simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest("com.example.ok", ["workflow.register", "workflow.execute", "workflow.read",
                                         "agent.register", "agent.read", "agent.run", "ai.generate"])
        installed = core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        asset = core.dispatch(token, "workflow.register", {"name": "chain", "definition": {"nodes": [
            {"id": "a", "kind": "value", "params": {"value": 1}, "depends_on": []},
            {"id": "b", "kind": "value", "params": {"value": 2}, "depends_on": ["a"]},
            {"id": "c", "kind": "value", "params": {"value": 3}, "depends_on": ["b"]}]}})
        run_id = core.dispatch(token, "workflow.run", {
            "workflow_id": asset["id"], "input": {}, "idempotency_key": "chain"})["id"]
        for _ in range(400):
            state = core.dispatch(token, "run.get", {"run_id": run_id})
            if state["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
                break
            core.tick()
        self.assertEqual(state["state"], "succeeded", state.get("error"))
        self.assertEqual(state["result"], {"a": 1, "b": 2, "c": 3})


WAIT_MARKER = __import__("aios.agent.runs.engine", fromlist=["WAIT"]).WAIT


class DegradationTests(unittest.TestCase):
    """M10: wrap up with a partial result instead of dying at the budget limit."""

    def row(self, budget=None, usage=None):
        full = {"model_calls": 10, "tool_calls": 20, "child_runs": 10, "max_tokens": 1000}
        spent = {k: 0 for k in full}
        spent.update(usage or {})
        return {"id": "run.x",
                "budget": json.dumps(budget or full),
                "usage": json.dumps(spent)}

    def test_headroom_reports_remaining_fraction(self):
        room = headroom(self.row(usage={"model_calls": 5}))
        self.assertAlmostEqual(room["model_calls"], 0.5)
        self.assertAlmostEqual(room["tool_calls"], 1.0)

    def test_should_degrade_only_when_close_to_a_limit(self):
        self.assertFalse(should_degrade(self.row(), step=0, limit=8))
        self.assertFalse(should_degrade(self.row(usage={"model_calls": 5}), step=0, limit=8))
        # a step limit about to be hit
        self.assertTrue(should_degrade(self.row(), step=7, limit=8))
        # a budget about to be hit
        self.assertTrue(should_degrade(self.row(usage={"model_calls": 10}), step=0, limit=8))

    def test_degradation_is_announced_and_partial_is_returned(self):
        class FakeRuns:
            def __init__(self):
                self.seen = []

            def event(self, run_id, name, data):
                self.seen.append((name, data))
                return None
        runs = FakeRuns()
        partial = {"text": "so far", "degraded": True}
        self.assertEqual(record_degraded(runs, {"id": "run.x"}, "low headroom", partial), partial)
        self.assertEqual(runs.seen[0][0], "loop.degraded")
        self.assertEqual(runs.seen[0][1]["partial"], partial)

    def test_retry_backoff_grows_and_stays_capped(self):
        delays = [retry_backoff(a) for a in (1, 2, 3, 4, 5, 10)]
        self.assertLess(delays[0], delays[1])
        self.assertLess(delays[1], delays[2])
        self.assertTrue(all(d <= 8.0 for d in delays), "backoff must be capped")
        # deterministic per attempt, so tests and replays are reproducible
        self.assertEqual(retry_backoff(3), retry_backoff(3))

    def test_retry_backoff_applies_jitter_around_the_base(self):
        for attempt in range(1, 8):
            base = min(8.0, 0.4 * (2 ** (attempt - 1)))
            self.assertGreaterEqual(retry_backoff(attempt), base * 0.75)
            self.assertLessEqual(retry_backoff(attempt), base * 1.25)


class LoopEventTests(unittest.TestCase):
    def test_a_successful_run_records_progress_and_an_explicit_termination(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        core = Core(Path(directory.name) / "core.db", ADMIN, backend=FixtureBackend(), simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest("com.example.events", ["workflow.register", "workflow.execute", "workflow.read",
                                            "agent.register", "agent.read", "agent.run", "ai.generate",
                                            "tool.read", "tool.invoke"])
        installed = core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        agent = core.dispatch(token, "agent.register", {
            "name": "a", "definition": {"instructions": "say OK", "max_steps": 1, "tools": []}})
        run_id = core.dispatch(token, "agent.run", {
            "agent_id": agent["id"], "input": "hi", "max_steps": 1, "idempotency_key": "e"})["id"]
        for _ in range(400):
            state = core.dispatch(token, "run.get", {"run_id": run_id})
            if state["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
                break
            core.tick()
        self.assertEqual(state["state"], "succeeded", state.get("error"))
        events = [e["type"] for e in core.dispatch(token, "run.events", {"run_id": run_id})["events"]]
        self.assertIn("loop.terminated", events)
        for name in events:
            self.assertIn(name, EVENTS, "run emitted %s, outside the vocabulary" % name)
