"""Three defects a stress run found, pinned so they cannot come back.

1. One timeout was recorded two ways. The engine's own deadline check cancelled the run as
   `timed_out` with no reason recorded, while the task layer's sweep finished the task with
   `DEADLINE_EXCEEDED` so the run failed instead. Whichever tick saw the expiry first won,
   and six identical timeouts split 4/2. A run that timed out was therefore sometimes
   indistinguishable from one that was cancelled.

2. A budget stop threw away text the caller had already paid for. `should_degrade`
   documents the opposite intent - "a partial answer beats BUDGET_EXCEEDED" - but the
   reservation refusal fired first and returned nothing at all.

3. A restart pauses in-flight work on purpose, and that pause was invisible in the one call
   an operator polls: `admin.system.metrics` aggregated apps, tasks, workflows and
   transfers, but never runs.

No test here touches a real provider; each failure is produced deterministically.
"""
import json
import time
import unittest

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.manifest import PERMISSIONS
from aios.models.backends import FixtureBackend
from tests.test_core import ADMIN, wait_settled

TERMINAL = ("succeeded", "failed", "cancelled", "timed_out", "interrupted")


def manifest(app_id="com.example.finding", permissions=None):
    return {"app": {"id": app_id, "version": "1.0.0", "api_version": "1"},
            "runtime": {"type": "agent", "entrypoint": "main.py"},
            "permissions": sorted(PERMISSIONS if permissions is None else permissions),
            "resources": {"max_leases": 4, "storage_quota_bytes": 1048576,
                          "max_concurrent_tasks": 2,
                          "ai": {"model_calls": 1024, "tool_calls": 32, "child_runs": 32,
                                 "max_tokens": 134217728, "timeout_ms": 120000,
                                 "max_active_runs": 8, "queue_limit": 64}},
            "lifecycle": {"background_allowed": True}}


class NeverAnswers(FixtureBackend):
    """Overruns any deadline we set, so the expiry is the only thing that can end a run."""

    name = "never-answers"

    def __init__(self):
        super().__init__()
        self.requests = []

    def generate(self, prompt, max_tokens=None, timeout=60.0):
        self.requests.append({"prompt": prompt})
        time.sleep(12)
        return {"text": "late", "finish_reason": "stop", "model": "m",
                "backend": self.name, "simulated": True,
                "usage": {"input_characters": 4, "completion_tokens": 1}}


class AlwaysTruncates(FixtureBackend):
    """Truncates every call, so one run needs more model calls than its budget allows."""

    name = "always-truncates"

    def __init__(self):
        super().__init__()
        self.requests = []

    def generate(self, prompt, max_tokens=None, timeout=60.0):
        self.requests.append({"prompt": prompt})
        return {"text": "cut off here", "finish_reason": "length", "model": "t",
                "backend": self.name, "simulated": True,
                "usage": {"input_characters": 10, "completion_tokens": 4,
                          "completion_tokens_details": {"reasoning_tokens": 0}}}


class Bench:
    """One isolated Core, torn down completely."""

    def __init__(self, backend, **ai):
        import tempfile
        from pathlib import Path
        self.home = Path(tempfile.mkdtemp(prefix="finding-"))
        self.core = Core(self.home / "core.db", ADMIN, simulate_vehicle=True,
                         backend=backend)
        m = manifest()
        m["resources"]["ai"].update(ai)
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def send(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def settle(self, run, budget=30.0):
        run_id = run["id"] if isinstance(run, dict) else run
        end = time.time() + budget
        while time.time() < end:
            row = self.send("run.get", run_id=run_id)
            if row["state"] in TERMINAL:
                return row
            time.sleep(0.005)
        return self.send("run.get", run_id=run_id)

    def close(self):
        import shutil
        try:
            self.core.close()
        finally:
            shutil.rmtree(self.home, ignore_errors=True)


class TimeoutRecordingTests(unittest.TestCase):
    def test_one_timeout_is_recorded_the_same_way_every_time(self):
        """Six identical 2s deadlines must produce six identical records."""
        seen = {}
        for trial in range(6):
            b = Bench(NeverAnswers(), timeout_ms=2000)
            try:
                row = b.settle(b.send("run.submit", kind="model",
                                      idempotency_key="t",
                                      request={"prompt": "slow", "idempotency_key": "t"}),
                               budget=20)
                seen[(row["state"], (row.get("error") or {}).get("code"))] = \
                    seen.get((row["state"], (row.get("error") or {}).get("code")), 0) + 1
            finally:
                b.close()
        self.assertEqual(len(seen), 1,
                         "one timeout was recorded %d different ways: %r" % (len(seen), seen))

    def test_a_timeout_carries_a_reason_so_it_is_not_mistaken_for_a_cancel(self):
        b = Bench(NeverAnswers(), timeout_ms=2000)
        try:
            row = b.settle(b.send("run.submit", kind="model", idempotency_key="t",
                                  request={"prompt": "slow", "idempotency_key": "t"}),
                           budget=20)
        finally:
            b.close()
        self.assertEqual(row["state"], "timed_out")
        self.assertEqual(row["error"]["code"], "DEADLINE_EXCEEDED",
                         "a timeout with no reason is indistinguishable from a cancel")


class BudgetDegradationTests(unittest.TestCase):
    def test_a_budget_stop_returns_the_partial_answer_instead_of_nothing(self):
        b = Bench(AlwaysTruncates(), model_calls=3, timeout_ms=120000)
        try:
            row = b.settle(b.send("run.submit", kind="model", idempotency_key="b",
                                  request={"prompt": "resume me", "idempotency_key": "b",
                                           "max_resume": 8}))
        finally:
            b.close()
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        result = row["result"] or {}
        self.assertTrue(result.get("text"),
                        "the answer was already paid for and was thrown away")
        self.assertTrue(result.get("degraded"), "a partial answer must say that it is one")
        self.assertEqual(row["usage"]["model_calls"], 3,
                         "the budget is a ceiling; stopping is not overspending")

    def test_a_budget_stop_with_nothing_produced_still_fails(self):
        """Degrading to an empty string is the empty-success failure mode, not a fix."""
        class Fails(FixtureBackend):
            name = "fails"

            def generate(self, prompt, max_tokens=None, timeout=60.0):
                raise AiosError("BACKEND_ERROR", "upstream refused")

        b = Bench(Fails(), model_calls=1)
        try:
            row = b.settle(b.send("run.submit", kind="model", idempotency_key="f",
                                  request={"prompt": "x", "idempotency_key": "f"}))
        finally:
            b.close()
        self.assertEqual(row["state"], "failed")
        self.assertEqual((row.get("error") or {}).get("code"), "BACKEND_ERROR")


class PausedVisibilityTests(unittest.TestCase):
    def test_metrics_reports_paused_runs_after_a_restart(self):
        """The restart pauses work on purpose; the pause has to be visible somewhere.

        `store._recover` parks in-flight runs because replaying them could repeat a tool
        call that already had its side effect. That is only the safe choice if an operator
        can find the parked work, and `admin.system.metrics` is the call they poll.
        """
        import shutil
        import tempfile
        from pathlib import Path

        home = Path(tempfile.mkdtemp(prefix="finding-restart-"))
        path = home / "core.db"
        m = manifest()
        core = Core(path, ADMIN, simulate_vehicle=True, backend=FixtureBackend())
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        # Stop the scheduler before submitting. Otherwise, under load, the background
        # scheduler can finish every run between `submit` and `close`, and the test then
        # asserts recovery on a database that has nothing left in flight.
        core.stop()
        for i in range(40):
            core.dispatch(token, "run.submit", {
                "kind": "model", "idempotency_key": "r%d" % i,
                "request": {"prompt": "r%d" % i, "idempotency_key": "r%d" % i}})
        core.close()                     # unclean stop, mid-flight

        core2 = Core(path, ADMIN, simulate_vehicle=True, backend=FixtureBackend())
        try:
            states = core2.dispatch(ADMIN, "admin.system.metrics", {})["states"]
            self.assertIn("runs", states,
                          "metrics aggregates every other table but not runs, so parked "
                          "work is invisible to an operator polling for health")
            self.assertTrue(states["runs"].get("paused"),
                            "40 runs were left in flight; some must be reported as paused")

            # And the reported number has to match what an operator would actually resume.
            core2.dispatch(token, "app.transition", {"state": "foreground"})
            runs = core2.dispatch(token, "run.list", {"limit": 100})
            runs = runs["runs"] if isinstance(runs, dict) else runs
            listed = sum(1 for r in runs if r["state"] == "paused")
            self.assertEqual(listed, states["runs"]["paused"],
                             "metrics and run.list disagree about how much is parked")
        finally:
            core2.close()
            shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
