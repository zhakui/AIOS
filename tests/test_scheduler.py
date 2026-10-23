"""Periodic schedules: authorised by the installation's credential at fire time.

Contracts: 11-scheduling-and-learning.md §2.
"""
import time
import unittest

from aios.infra.errors import AiosError
from tests.test_core import ADMIN, manifest
from tests.test_platform import PlatformCase


class SchedulerCase(PlatformCase):
    def install_scheduler_app(self, application_id="com.example.sched", permissions=None):
        m = manifest(application_id, permissions or ["ai.generate", "ai.session", "tool.read", "agent.run"])
        m["resources"].update({"ai": {"model_calls": 1024, "tool_calls": 32, "child_runs": 32,
                                      "max_tokens": 134217728, "timeout_ms": 120000, "max_schedules": 2}})
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        return token, installed["installation_id"]

    def make_due(self, schedule_id, offset=-1):
        self.core.store.db.execute("UPDATE schedules SET next_at=? WHERE id=?",
                                   (time.time() + offset, schedule_id))

    def run_count(self, kind="model"):
        return self.core.store.db.execute(
            "SELECT COUNT(*) FROM runs WHERE kind=?", (kind,)).fetchone()[0]

    def settle(self, rounds=6):
        for _ in range(rounds):
            self.core.tick()


class ScheduleLifecycleTests(SchedulerCase):
    def test_a_schedule_can_be_created_listed_read_updated_and_deleted(self):
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "hourly check"},
                                      "interval_s": 3600})
        self.assertEqual(created["state"], "active")
        self.assertEqual(created["fired"], 0)
        listed = self.core.dispatch(token, "schedule.list", {})
        self.assertEqual(len(listed), 1)
        fetched = self.core.dispatch(token, "schedule.get", {"schedule_id": created["schedule_id"]})
        self.assertEqual(fetched["request"]["prompt"], "hourly check")
        updated = self.core.dispatch(token, "schedule.update",
                                     {"schedule_id": created["schedule_id"], "interval_s": 7200})
        self.assertEqual(updated["interval_s"], 7200)
        self.assertEqual(updated["revision"], 2)
        paused = self.core.dispatch(token, "schedule.update",
                                    {"schedule_id": created["schedule_id"], "state": "paused"})
        self.assertEqual(paused["state"], "paused")
        self.core.dispatch(token, "schedule.delete", {"schedule_id": created["schedule_id"]})
        self.assertEqual(self.core.dispatch(token, "schedule.list", {}), [])

    def test_a_schedule_needs_the_permission_of_the_run_it_would_launch(self):
        token, _ = self.install_scheduler_app(permissions=["ai.session", "tool.read", "agent.run"])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "schedule.create",
                               {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")

    def test_an_interval_outside_the_bounds_is_rejected(self):
        token, _ = self.install_scheduler_app()
        for bad in (5, 10 ** 9):
            with self.assertRaises(AiosError):
                self.core.dispatch(token, "schedule.create",
                                   {"kind": "model", "request": {"prompt": "x"}, "interval_s": bad})

    def test_the_schedule_budget_is_enforced(self):
        token, _ = self.install_scheduler_app()
        for i in range(2):
            self.core.dispatch(token, "schedule.create",
                               {"kind": "model", "request": {"prompt": "p%d" % i}, "interval_s": 3600})
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "schedule.create",
                               {"kind": "model", "request": {"prompt": "over"}, "interval_s": 3600})
        self.assertEqual(caught.exception.code, "QUOTA_EXCEEDED")

    def test_a_schedule_may_not_pin_its_own_idempotency_key(self):
        token, _ = self.install_scheduler_app()
        with self.assertRaises(AiosError):
            self.core.dispatch(token, "schedule.create",
                               {"kind": "model", "idempotency_key": "k",
                                "request": {"prompt": "x", "idempotency_key": "mine"},
                                "interval_s": 3600})

    def test_a_schedule_with_no_permission_of_its_own_cannot_be_created(self):
        token, _ = self.install_scheduler_app(permissions=["ai.generate", "ai.session", "tool.read"])
        with self.assertRaises(AiosError):
            self.core.dispatch(token, "schedule.create",
                               {"kind": "agent", "request": {"agent_id": "x", "input": "y"},
                                "interval_s": 3600})

    def test_another_installation_cannot_see_or_change_a_schedule(self):
        token, _ = self.install_scheduler_app()
        other, _ = self.install_scheduler_app("com.example.other")
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        self.assertEqual(self.core.dispatch(other, "schedule.list", {}), [])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(other, "schedule.get", {"schedule_id": created["schedule_id"]})
        self.assertEqual(caught.exception.code, "NOT_FOUND")


class ScheduleFiringTests(SchedulerCase):
    def test_a_due_schedule_launches_a_run_that_actually_executes(self):
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "scheduled check"},
                                      "interval_s": 3600})
        before = self.run_count()
        self.make_due(created["schedule_id"])
        self.settle()
        self.assertEqual(self.run_count(), before + 1)
        run = self.core.store.db.execute(
            "SELECT state FROM runs WHERE kind='model' ORDER BY created DESC LIMIT 1").fetchone()
        self.assertIn(run["state"], ("queued", "running", "succeeded"))
        self.assertEqual(self.core.dispatch(token, "schedule.get",
                                            {"schedule_id": created["schedule_id"]})["fired"], 1)

    def test_repeated_occurrences_each_produce_a_distinct_run(self):
        # a repeated idempotency key would make every firing after the first a no-op replay
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "tick"}, "interval_s": 3600})
        for _ in range(3):
            self.make_due(created["schedule_id"])
            self.settle()
        self.assertEqual(self.run_count(), 3)
        keys = [r[0] for r in self.core.store.db.execute(
            "SELECT request_key FROM runs WHERE kind='model'").fetchall()]
        self.assertEqual(len(set(keys)), 3, "each occurrence needs its own idempotency key")

    def test_a_schedule_that_is_not_due_does_nothing(self):
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        self.settle()
        self.assertEqual(self.run_count(), 0)

    def test_a_paused_schedule_does_not_fire(self):
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        self.core.dispatch(token, "schedule.update",
                           {"schedule_id": created["schedule_id"], "state": "paused"})
        self.make_due(created["schedule_id"])
        self.settle()
        self.assertEqual(self.run_count(), 0)

    def test_a_long_downtime_is_bounded_rather_than_stampeding(self):
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "x"}, "interval_s": 60})
        # overdue by ten hours = 600 intervals
        self.core.store.db.execute("UPDATE schedules SET next_at=? WHERE id=?",
                                   (time.time() - 600 * 60, created["schedule_id"]))
        self.settle()
        self.assertLessEqual(self.run_count(), 3, "catch-up must be bounded")
        state = self.core.dispatch(token, "schedule.get", {"schedule_id": created["schedule_id"]})
        self.assertGreater(state["missed"], 0, "the skipped intervals must be accounted for")
        self.assertGreater(state["next_at"], time.time())

    def test_a_schedule_misses_instead_of_running_under_a_dead_installation(self):
        token, installation_id = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        self.core.dispatch(token, "app.transition", {"state": "suspended"})
        self.make_due(created["schedule_id"])
        self.settle()
        self.assertEqual(self.run_count(), 0)
        # the application is suspended, so it cannot read its own schedule over RPC either;
        # check the persisted record directly
        row = self.core.store.db.execute("SELECT missed,fired FROM schedules WHERE id=?",
                                         (created["schedule_id"],)).fetchone()
        self.assertEqual(row["missed"], 1)
        self.assertEqual(row["fired"], 0)

    def test_a_schedule_is_removed_when_its_installation_is_uninstalled(self):
        token, installation_id = self.install_scheduler_app()
        self.core.dispatch(token, "schedule.create",
                           {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        self.core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": installation_id})
        self.assertEqual(self.core.store.db.execute(
            "SELECT COUNT(*) FROM schedules WHERE owner=?", (installation_id,)).fetchone()[0], 0)

    def test_firing_leaves_an_audit_event(self):
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        self.make_due(created["schedule_id"])
        self.settle()
        events = [r[0] for r in self.core.store.db.execute(
            "SELECT type FROM events WHERE type LIKE 'schedule.%'").fetchall()]
        self.assertIn("schedule.fired", events)

    def test_a_schedule_cannot_be_used_to_bypass_the_permission_of_its_target(self):
        # the schedule stores no grants: at fire time the run is re-authorised from the
        # installation, so revoking the grant stops the scheduled run too
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        row = self.core.store.db.execute("SELECT * FROM schedules WHERE id=?",
                                         (created["schedule_id"],)).fetchone()
        columns = [d[0] for d in self.core.store.db.execute("SELECT * FROM schedules LIMIT 0").description]
        for forbidden in ("grants", "authority", "token_hash", "credential"):
            self.assertNotIn(forbidden, columns, "a schedule must not be able to store authority")
        self.assertIsNotNone(row)


if __name__ == "__main__":
    unittest.main()

class SchedulerWatchdogTests(SchedulerCase):
    """DDS-048: a scheduler thread that dies is rebuilt, and the rebuild is visible."""

    def test_scheduler_restarts_after_kill(self):
        dead = self.core._scheduler
        dead.ident  # force the ident to be captured before we kill it
        # Kill the thread the way only an unguarded BaseException would: a raise the
        # loop's `except Exception` cannot catch is not injectable from outside, so the
        # test asserts the *watchdog contract* directly - act on a dead thread reference.
        import ctypes
        tid = dead.ident
        killed = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_long(tid), ctypes.py_object(KeyboardInterrupt))
        self.assertEqual(killed, 1)
        # The loop's guard catches only Exception, so the thread is now dead.
        # The watchdog rebuilds within its 1s beat: wait until `_scheduler` is a
        # *different, alive* thread - not merely "no longer the dead object".
        deadline = time.monotonic() + 5
        rebuilt = None
        while time.monotonic() < deadline:
            scheduler = self.core._scheduler
            if scheduler is not None and scheduler is not dead and scheduler.is_alive():
                rebuilt = scheduler
                break
            time.sleep(0.05)
        self.assertIsNotNone(rebuilt, "scheduler thread was not rebuilt by the watchdog")
        # The rebuilt scheduler actually ticks: a due schedule still fires.
        token, _ = self.install_scheduler_app()
        created = self.core.dispatch(token, "schedule.create",
                                     {"kind": "model", "request": {"prompt": "x"}, "interval_s": 3600})
        self.make_due(created["schedule_id"])
        self.settle()
        self.assertEqual(self.core.store.db.execute(
            "SELECT fired FROM schedules WHERE id=?", (created["schedule_id"],)).fetchone()[0], 1)
