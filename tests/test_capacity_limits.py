"""The capacity knobs, and what happens when an application's inference slot is busy.

Three changes are covered here.

The admission gate moved from 2/32 to 32/256, and the execution capacity it admits work
toward - the per-app inference concurrency, the per-app lease count and the global
inference capacity - moved with it. Raising the gate alone was worse than useless: with the
old per-app limit of 1, admitting 32 runs meant the second concurrent call for an
application died, and 105 of 200 runs failed outright.

That failure is the second change. Exceeding an application's own inference concurrency is
a wait, not a verdict, so it is reported as RESOURCE_BUSY - the code the run layer already
retries - and not as a quota error, which ended the run.

The third is a race that the larger pool made reachable. `_finish` opens a transaction on
the one shared connection, and only one caller took the store lock; the others called it
bare, so a worker finishing a task could interleave with a cancellation of another one.
"""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.manifest import (INFERENCE_CAPACITY, MAX_ACTIVE_RUNS, PERMISSIONS,
                                 QUEUE_LIMIT)
from aios.models.backends import FixtureBackend
from tests.test_core import ADMIN


def manifest(app_id, **resources):
    doc = {"app": {"id": app_id, "version": "1.0.0", "api_version": "1"},
           "runtime": {"type": "agent", "entrypoint": "main.py"},
           "permissions": sorted(PERMISSIONS),
           "resources": {"storage_quota_bytes": 1048576,
                         "ai": {"model_calls": 1024, "tool_calls": 32, "child_runs": 64,
                                "max_tokens": 134217728, "timeout_ms": 120000}},
           "lifecycle": {"background_allowed": True}}
    doc["resources"].update(resources)
    return doc


class CapacityDefaultsTests(unittest.TestCase):
    def test_the_admission_gate_is_wide_enough_to_be_a_queue(self):
        self.assertEqual(MAX_ACTIVE_RUNS, 32)
        self.assertEqual(QUEUE_LIMIT, 256)

    def test_the_execution_capacity_is_not_smaller_than_the_gate(self):
        """A gate wider than the capacity is a wall with a longer queue in front of it."""
        self.assertGreaterEqual(INFERENCE_CAPACITY, MAX_ACTIVE_RUNS,
                                "32 admitted runs against fewer inference workers is a "
                                "queue of 30, and against a deadline that is 30 timeouts")

    def test_a_manifest_may_declare_the_new_limits(self):
        core = Core(Path(tempfile.mkdtemp(prefix="cap-")) / "core.db", ADMIN,
                    simulate_vehicle=True, backend=FixtureBackend())
        self.addCleanup(core.close)
        m = manifest("com.example.cap", max_leases=64, max_concurrent_tasks=64)
        m["resources"]["ai"].update({"max_active_runs": 32, "queue_limit": 256})
        installed = core.dispatch(ADMIN, "admin.apps.install",
                                  {"manifest": m, "grants": m["permissions"]})
        self.assertIn("token", installed)


class BusySlotTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.released = threading.Event()
        self.addCleanup(self.released.set)
        blockers = self.released

        class Blocking(FixtureBackend):
            name = "blocking"

            def generate(self, prompt, max_tokens=None, timeout=60.0):
                blockers.wait(timeout=20)
                return {"text": "late", "finish_reason": "stop", "model": "b",
                        "backend": self.name, "simulated": True,
                        "usage": {"input_characters": 4, "completion_tokens": 1}}

        self.core = Core(Path(self.home.name) / "core.db", ADMIN, simulate_vehicle=True,
                         backend=Blocking())
        self.addCleanup(self.core.close)
        # One concurrent inference, so the second call for this app finds the slot busy.
        m = manifest("com.example.busy", max_concurrent_tasks=1)
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def test_a_busy_slot_is_a_wait_and_not_a_verdict(self):
        _app, first = self.core.submit_chat(
            self.token, {"messages": [{"role": "user", "content": "one"}],
                         "idempotency_key": "one"})
        with self.assertRaises(AiosError) as caught:
            self.core.submit_chat(
                self.token, {"messages": [{"role": "user", "content": "two"}],
                             "idempotency_key": "two"})
        self.assertEqual(caught.exception.code, "RESOURCE_BUSY",
                         "a busy slot clears by itself; a quota code would tell the "
                         "caller to give up on work that becomes possible a moment later")
        self.released.set()
        self.core.runtime.pool.shutdown(wait=True)
        self.assertIsNotNone(first["id"])

    def test_concurrent_finishes_and_cancellations_do_not_interleave(self):
        """The transaction in `_finish` must not overlap with another thread's."""
        errors = []
        lock = threading.Lock()

        def note(exc):
            with lock:
                errors.append("%s: %s" % (type(exc).__name__, str(exc)[:100]))

        for round_no in range(4):
            ids = []
            for i in range(20):
                ids.append(self.core.dispatch(self.token, "run.submit", {
                    "kind": "model", "idempotency_key": "f%d-%d" % (round_no, i),
                    "request": {"prompt": "f%d-%d" % (round_no, i),
                                "idempotency_key": "f%d-%d" % (round_no, i)}})["id"])

            def finish(run_id):
                try:
                    for _ in range(400):
                        row = self.core.dispatch(self.token, "run.get", {"run_id": run_id})
                        if row["state"] in ("succeeded", "failed", "cancelled",
                                            "timed_out", "interrupted"):
                            return
                        self.core.tick()
                        time.sleep(0.002)
                except Exception as exc:                    # noqa: BLE001
                    note(exc)

            def cancel(run_id):
                try:
                    self.core.dispatch(self.token, "run.cancel", {"run_id": run_id})
                except Exception:                           # noqa: BLE001
                    pass                                    # cancelling twice is not a defect

            workers = [threading.Thread(target=finish if n % 2 else cancel, args=(run_id,))
                       for n, run_id in enumerate(ids)]
            for w in workers:
                w.start()
            for w in workers:
                w.join(timeout=30)

        self.assertEqual(errors, [],
                         "a finish and a cancellation interleaved on the shared "
                         "connection: %r" % errors[:3])


if __name__ == "__main__":
    unittest.main()
