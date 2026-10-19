"""A saturated queue must not starve runs past their own deadline.

Reproduced with nothing else running: 242 submissions, the root queue saturating at 136,
and 114 runs left in `queued` indefinitely - long past their 120s deadline - while the
model pool sat idle. The cause was ordering inside `Runs.tick`: a run that could not be
given a slot hit `continue` at the admission gate *before* the deadline was read, so the
runs holding the slots were exactly the ones never checked, and nothing ever released them.

This is the shape of the defect that matters: not that work is slow, but that it cannot
die. A run that can neither finish nor time out is stuck for good.
"""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.manifest import PERMISSIONS
from aios.models.backends import FixtureBackend
from tests.test_core import ADMIN

TERMINAL = ("succeeded", "failed", "cancelled", "timed_out", "interrupted")


def manifest(app_id, max_active_runs=2, queue_limit=8, timeout_ms=1500):
    return {"app": {"id": app_id, "version": "1.0.0", "api_version": "1"},
            "runtime": {"type": "agent", "entrypoint": "main.py"},
            "permissions": sorted(PERMISSIONS),
            "resources": {"max_leases": 4, "storage_quota_bytes": 1048576,
                          "max_concurrent_tasks": 2,
                          "ai": {"model_calls": 1024, "tool_calls": 32, "child_runs": 64,
                                 "max_tokens": 134217728, "timeout_ms": timeout_ms,
                                 "max_active_runs": max_active_runs,
                                 "queue_limit": queue_limit}},
            "lifecycle": {"background_allowed": True}}


class QueueStarvationTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.released = threading.Event()
        self.addCleanup(self.released.set)

        blockers = self.released

        class Blocking(FixtureBackend):
            """Holds every slot until the test lets go, so the queue stays saturated."""

            name = "blocking"

            def generate(self, prompt, max_tokens=None, timeout=60.0):
                blockers.wait(timeout=30)
                return {"text": "late", "finish_reason": "stop", "model": "b",
                        "backend": self.name, "simulated": True,
                        "usage": {"input_characters": 4, "completion_tokens": 1}}

        self.core = Core(Path(self.home.name) / "core.db", ADMIN, simulate_vehicle=True,
                         backend=Blocking())
        self.addCleanup(self.core.close)
        m = manifest("com.example.starve")
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def submit(self, key):
        try:
            return self.core.dispatch(self.token, "run.submit", {
                "kind": "model", "idempotency_key": key,
                "request": {"prompt": key, "idempotency_key": key}})["id"]
        except Exception:                                  # noqa: BLE001
            return None                                   # queue refused it; not our subject

    def states(self):
        rows = self.core.store.db.execute(
            "SELECT state,COUNT(*) FROM runs WHERE owner=? GROUP BY state",
            ("com.example.starve",)).fetchall()
        return {row[0]: row[1] for row in rows}

    def test_runs_stuck_behind_a_full_queue_still_time_out(self):
        # Far more than `max_active_runs` (2) so most submissions can never get a slot.
        ids = [self.submit("s%d" % i) for i in range(40)]
        ids = [i for i in ids if i]
        self.assertGreater(len(ids), 4, "need more accepted runs than active slots")

        # Let the deadline pass while the slots stay occupied.
        deadline = time.time() + 6
        while time.time() < deadline:
            self.core.tick()
            time.sleep(0.01)

        states = self.states()
        stuck = sum(states.get(s, 0) for s in ("queued", "running", "waiting"))
        self.assertEqual(stuck, 0,
                         "runs stuck behind a full queue never reached a terminal state: %s"
                         % states)
        self.assertGreaterEqual(states.get("timed_out", 0), len(ids) - 2,
                                "they should have timed out rather than starved: %s" % states)

    def test_a_timed_out_queue_names_its_reason(self):
        # The queue refuses submissions past its limit, so `None` is a real outcome here
        # and must not be indexed as if it were a run.
        ids = [i for i in (self.submit("t%d" % i) for i in range(30)) if i]
        self.assertTrue(ids)
        deadline = time.time() + 6
        while time.time() < deadline:
            self.core.tick()
            time.sleep(0.01)
        row = self.core.dispatch(self.token, "run.get", {"run_id": ids[-1]})
        self.assertEqual(row["state"], "timed_out")
        self.assertEqual(row["error"]["code"], "DEADLINE_EXCEEDED",
                         "a starved run must not be reported without a reason")


if __name__ == "__main__":
    unittest.main()
