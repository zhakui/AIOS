"""The run-history cap bounds storage; it must not lock clients out.

At 512 the cap used to refuse. That reads like a concurrency budget, so a client that
treated the 429 as rate-limiting retried forever and never succeeded - and one long-lived
process could fill the history and refuse every other client until an operator noticed.
It is a *lifetime* bound, so crossing it now evicts the oldest terminal work instead.

The dangerous part is not evicting, it is evicting the wrong thing. A live run, a tree with
children still running, or a tree whose worker is still finishing must all survive, because
the caller watching that run is exactly who the eviction is supposed to help.
"""
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.manifest import PERMISSIONS
from aios.models.backends import FixtureBackend
from tests.test_core import ADMIN, wait_settled

TERMINAL = ("succeeded", "failed", "cancelled", "timed_out", "interrupted")
RUN_HISTORY_CAP = 512


def manifest(app_id="com.example.evict", permissions=None):
    return {"app": {"id": app_id, "version": "1.0.0", "api_version": "1"},
            "runtime": {"type": "agent", "entrypoint": "main.py"},
            "permissions": sorted(PERMISSIONS if permissions is None else permissions),
            "resources": {"max_leases": 4, "storage_quota_bytes": 1048576,
                          "max_concurrent_tasks": 2,
                          "ai": {"model_calls": 1024, "tool_calls": 32, "child_runs": 64,
                                 "max_tokens": 134217728, "timeout_ms": 120000,
                                 "max_active_runs": 8, "queue_limit": 128}},
            "lifecycle": {"background_allowed": True}}


class EvictionTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        # Registered before the core so it runs *after* it: cleanups are LIFO, and on
        # Windows the directory cannot be removed while the database is still open.
        self.addCleanup(self.home.cleanup)
        self.core = Core(Path(self.home.name) / "core.db", ADMIN, simulate_vehicle=True,
                         backend=FixtureBackend())
        self.addCleanup(self.core.close)
        m = manifest()
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})
        self.key = 0

    def send(self, method, params=None):
        return self.core.dispatch(self.token, method, params or {})

    def submit(self, **request):
        self.key += 1
        key = "k%d" % self.key
        run = self.send("run.submit", {"kind": "model", "idempotency_key": key,
                          "request": dict({"prompt": key,
                                          "idempotency_key": key}, **request)})
        # Settled here on purpose: 512 submissions with none of them finishing would fill
        # the *queue* (128 + 8) long before the history cap, and this file is about the cap.
        return wait_settled(self.core,
                            lambda: self.send("run.get", {"run_id": run["id"]}),
                            what=run["id"])

    def count(self):
        return self.core.store.db.execute(
            "SELECT COUNT(*) FROM runs WHERE owner=?",
            ("com.example.evict",)).fetchone()[0]

    def fill(self, n):
        ids = []
        for _ in range(n):
            ids.append(self.submit()["id"])
        return ids

    def test_crossing_the_cap_evicts_rather_than_refuses(self):
        self.fill(RUN_HISTORY_CAP)
        self.assertEqual(self.count(), RUN_HISTORY_CAP)
        # One past the cap: previously QUOTA_EXCEEDED.
        row = self.submit()
        self.assertIn(row["state"], TERMINAL, "the submission was refused instead of served")
        self.assertLessEqual(self.count(), RUN_HISTORY_CAP,
                             "the cap stopped bounding storage")

    def test_the_oldest_terminal_run_is_evicted_first(self):
        created = self.fill(RUN_HISTORY_CAP)
        oldest, newest = created[0], created[-1]

        self.submit()                      # crosses the cap

        # `run.list` answers with a bare list here, not the {"runs": [...]} envelope that
        # the console proxy unwraps.
        listed = self.send("run.list", {"limit": 100})
        remaining = {r["id"] for r in (listed["runs"] if isinstance(listed, dict) else listed)}
        survivors = dict(self.core.store.db.execute(
            "SELECT id,state FROM runs WHERE root_id IN (%s)"
            % ",".join("?" * len(created)), tuple(created)).fetchall())
        self.assertNotIn(oldest, survivors,
                         "the oldest run survived while a newer one was evicted")
        self.assertIn(newest, remaining, "the newest completed run was evicted")

    def test_a_live_run_is_never_evicted(self):
        """A run the caller is watching must survive the cap crossing."""
        import threading

        released = threading.Event()

        class Blocking(FixtureBackend):
            name = "blocking"

            def generate(self, prompt, max_tokens=None, timeout=60.0):
                released.wait(timeout=30)
                return {"text": "late", "finish_reason": "stop", "model": "b",
                        "backend": self.name, "simulated": True,
                        "usage": {"input_characters": 4, "completion_tokens": 1}}

        self.core.runtime.backend = Blocking()
        self.key += 1
        live = self.send("run.submit", {"kind": "model", "idempotency_key": "live",
                                        "request": {"prompt": "live",
                                                    "idempotency_key": "live"}})["id"]
        self.core.tick()                   # it starts, and blocks in the worker
        # Only `live` may be blocked; everything that fills the history has to finish, or
        # the *queue* fills first and this test stops being about the cap.
        self.core.runtime.backend = FixtureBackend()

        self.fill(RUN_HISTORY_CAP - 1)
        self.submit()                      # crosses the cap while `live` is still running

        state = self.core.store.db.execute(
            "SELECT state FROM runs WHERE id=?", (live,)).fetchone()
        self.assertIsNotNone(state, "the live run was evicted to make room")
        self.assertIn(state[0], ("queued", "running", "waiting", "waiting_event"),
                      "a live run was evicted to make room: %s" % state[0])
        self.assertLessEqual(self.count(), RUN_HISTORY_CAP)
        self.addCleanup(released.set)

    def test_when_nothing_is_evictable_the_cap_still_refuses(self):
        """The cap must remain a real bound, not a limit that gives up under pressure."""
        self.fill(RUN_HISTORY_CAP)
        # Everything now looks live, so nothing may be evicted and the cap still holds.
        self.core.store.db.execute(
            "UPDATE runs SET state='running' WHERE owner=?", ("com.example.evict",))
        with self.assertRaises(AiosError) as caught:
            self.send("run.submit", {"kind": "model", "idempotency_key": "blocked",
                                     "request": {"prompt": "blocked",
                                                 "idempotency_key": "blocked"}})
        self.assertEqual(caught.exception.code, "QUOTA_EXCEEDED")

    def test_eviction_is_announced(self):
        self.fill(RUN_HISTORY_CAP)
        self.submit()
        kinds = [e["type"] for e in self.core.store.db.execute(
            "SELECT type FROM run_events WHERE type='run.evicted'").fetchall()]
        self.assertTrue(kinds, "a silent deletion is how history goes missing unnoticed")
        counted = self.core.dispatch(ADMIN, "admin.system.metrics", {})["history_evicted"]
        self.assertGreaterEqual(counted.get("com.example.evict", 0), 1,
                                "the eviction is not visible where an operator looks")


if __name__ == "__main__":
    unittest.main()
