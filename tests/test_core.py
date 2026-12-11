import tempfile
import threading
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.manifest import PERMISSIONS

ADMIN = "test-administrator-credential-32-characters"

# A run/task that has stopped moving. `interrupted` is terminal too: it means a paused run
# was released, which is an outcome a test may legitimately assert on.
TERMINAL_STATES = ("succeeded", "failed", "cancelled", "timed_out", "interrupted")
# The states a task is still moving through; used in the mirror-image form where the test
# waits for the task to *finish*.
TASK_STATES = ("queued", "running")


def wait_settled(core, poll, states=TERMINAL_STATES, what="work",
                 timeout=30.0, tick=False):
    """Poll ``poll()`` until the row's state is in ``states``, yielding between attempts.

    The suite used to spell this as `for _ in range(500): dispatch(...)`. That has two
    defects that only show up on a loaded machine, which is exactly when a test suite is
    least welcome to fail:

    * **It never yields.** Model calls run on a worker thread, and a tight dispatch loop
      starves them: the loop can burn its entire iteration budget - seconds of wall clock -
      without the worker getting scheduled once. It then reports "task did not finish" for a
      task that is perfectly healthy, and passes on a rerun on an idle machine.
    * **It counts iterations, not time.** `range(200)` means a different wall-clock budget
      on every machine and under every load, so the same loop is simultaneously too slow to
      finish and too quick to give up.

    Both come from using a loop counter as a timeout. A deadline is the same question on
    every machine, and the sleep makes the wait a wait rather than a spin.

    ``tick`` additionally drives the scheduler each round, for the tests that submit work
    the dispatcher does not advance on its own.
    """
    give_up = time.time() + timeout
    row = poll()
    while row["state"] not in states:
        if time.time() >= give_up:
            raise AssertionError(
                "%s did not settle: still %r after %.0fs" % (what, row["state"], timeout))
        if tick:
            core.tick()
        time.sleep(0.005)
        row = poll()
    return row


def manifest(app_id="com.example.test", permissions=None):
    return {"app": {"id": app_id, "version": "1.0.0", "api_version": "1"},
            "runtime": {"type": "agent", "entrypoint": "main.py"},
            "permissions": sorted(PERMISSIONS if permissions is None else permissions),
            "resources": {"max_leases": 4, "storage_quota_bytes": 4096, "max_concurrent_tasks": 1},
            "lifecycle": {"background_allowed": True}}


class BlockingBackend:
    name = "blocking-test"

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def generate(self, prompt, max_tokens, timeout):
        self.entered.set()
        self.release.wait(3)
        return {"text": "late output"}

    def generate_messages(self, messages, max_tokens=None, timeout=60.0,
                          reasoning_effort=None, sampling=None, response_format=None):
        # Chat requests always take the message-list path.
        return self.generate(messages[-1]["content"], max_tokens, timeout)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "test.db"
        self.core = Core(self.path, ADMIN, simulate_vehicle=True)
        self.token = self.install()

    def tearDown(self):
        if isinstance(self.core.runtime.backend, BlockingBackend):
            self.core.runtime.backend.release.set()
        self.core.close()
        self.directory.cleanup()

    def install(self, app_id="com.example.test", permissions=None, user="driver"):
        m = manifest(app_id, permissions)
        result = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"], "user_id": user})
        if user == self.core.active_user:
            self.core.dispatch(result["token"], "app.transition", {"state": "foreground"})
        return result["token"]

    def call(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def error(self, code, callback):
        with self.assertRaises(AiosError) as context:
            callback()
        self.assertEqual(context.exception.code, code)

    def wait_task(self, task_id):
        for _ in range(200):
            task = self.call("task.get", task_id=task_id)
            if task["state"] not in ("queued", "running"):
                return task
            time.sleep(0.01)
        self.fail("task never completed")

    def test_identity_and_grants_are_server_controlled(self):
        token = self.install("com.example.limited", ["vehicle.energy.read"])
        self.error("PERMISSION_DENIED", lambda: self.core.dispatch(token, "vehicle.read", {
            "signal": "vehicle.location.latitude", "app_id": "com.example.test", "grants": ["vehicle.location.read"]}))
        self.error("PERMISSION_DENIED", lambda: self.core.dispatch(token, "admin.apps.list", {}))
        self.error("UNAUTHENTICATED", lambda: self.core.dispatch("invented", "system.info", {}))

    def test_manifest_permissions_are_requests_only(self):
        result = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": manifest("com.example.denied")})
        self.core.dispatch(result["token"], "app.transition", {"state": "foreground"})
        self.error("PERMISSION_DENIED", lambda: self.core.dispatch(result["token"], "ai.generate", {"prompt": "hi", "idempotency_key": "x"}))

    def test_lease_contention_ownership_expiry(self):
        now = [1000.0]
        self.core.broker.clock = lambda: now[0]
        lease = self.call("resource.acquire", resource="audio.input", ttl_ms=100)
        other = self.install("com.example.other")
        self.error("RESOURCE_BUSY", lambda: self.core.dispatch(other, "resource.acquire", {"resource": "audio.input"}))
        self.error("LEASE_INVALID", lambda: self.core.dispatch(other, "resource.release", {"lease_id": lease["id"]}))
        now[0] += 1
        self.error("LEASE_INVALID", lambda: self.call("audio.recognize", lease_id=lease["id"]))
        self.assertTrue(self.core.dispatch(other, "resource.acquire", {"resource": "audio.input"})["id"])

    def test_lifecycle_revokes_and_requires_reacquisition(self):
        lease = self.call("resource.acquire", resource="audio.input")
        self.call("app.transition", state="suspended")
        self.error("INVALID_STATE", lambda: self.call("audio.recognize", lease_id=lease["id"]))
        self.call("app.transition", state="foreground")
        self.error("LEASE_INVALID", lambda: self.call("audio.recognize", lease_id=lease["id"]))

    def test_vehicle_policy_revokes_camera_and_background(self):
        lease = self.call("resource.acquire", resource="camera.semantic")
        self.core.dispatch(ADMIN, "simulator.vehicle.set", {"signal": "vehicle.state.speed_kph", "value": 40})
        self.error("LEASE_INVALID", lambda: self.call("camera.analyze", lease_id=lease["id"]))
        self.error("STATE_RESTRICTED", lambda: self.call("resource.acquire", resource="camera.semantic"))
        self.call("app.transition", state="background")
        self.core.dispatch(ADMIN, "simulator.vehicle.set", {"signal": "vehicle.energy.battery_percent", "value": 10})
        self.assertEqual(self.call("app.self")["state"], "suspended")

    def test_thermal_admission_gate(self):
        # The default 40 C simulator never blocks (NFR-030: stock tests unchanged).
        self.call("resource.acquire", resource="audio.input")
        # At the threshold, new leases are refused...
        self.core.dispatch(ADMIN, "simulator.vehicle.set", {"signal": "vehicle.thermal.soc_celsius", "value": 70})
        self.error("STATE_RESTRICTED", lambda: self.call("resource.acquire", resource="camera.semantic"))
        # ...but an existing lease keeps being enforceable only through the state; the
        # gate refuses *acquisition*, and `enforce` revokes leases that no longer admit.
        self.error("LEASE_INVALID", lambda: self.call("audio.recognize", lease_id="stale"))
        # Back below the threshold, admission reopens.
        self.core.dispatch(ADMIN, "simulator.vehicle.set", {"signal": "vehicle.thermal.soc_celsius", "value": 60})
        self.assertTrue(self.call("resource.acquire", resource="camera.semantic")["id"])

    def test_thermal_threshold_is_admin_configuration(self):
        def set_threshold(value):
            with self.core.store.lock:
                self.core.store.db.execute(
                    "INSERT OR REPLACE INTO meta VALUES('safety.thermal_max_celsius',?)", (value,))
        set_threshold("50")
        self.core.dispatch(ADMIN, "simulator.vehicle.set", {"signal": "vehicle.thermal.soc_celsius", "value": 55})
        self.error("STATE_RESTRICTED", lambda: self.call("resource.acquire", resource="audio.input"))
        set_threshold("90")
        self.assertTrue(self.call("resource.acquire", resource="audio.input")["id"])

    def test_vehicle_vss_map(self):
        mapping = self.call("vehicle.vss_map")
        self.assertEqual(mapping["spec"], "COVESA VSS")
        speed = mapping["mapping"]["vehicle.state.speed_kph"]
        self.assertEqual(speed["path"], "Vehicle.Speed")
        self.assertEqual(speed["unit"], "km/h")
        # Every platform signal has a VSS row; nothing more, nothing less.
        from aios.infra.vehicle import SIGNAL_PERMISSIONS, VSS_REGISTRY
        self.assertEqual(set(mapping["mapping"]), set(SIGNAL_PERMISSIONS))
        self.assertEqual(set(VSS_REGISTRY), set(SIGNAL_PERMISSIONS))

    def test_system_idl_covers_catalog(self):
        idl = self.core.dispatch(ADMIN, "system.idl", {})
        from aios.infra.catalog import METHOD_INDEX
        self.assertEqual(set(idl), set(METHOD_INDEX))
        generate = idl["ai.generate"]
        self.assertEqual(generate["properties"]["messages"]["type"], "array")
        self.assertEqual(generate["properties"]["idempotency_key"]["type"], "string")
        self.assertIn("messages", generate["required"])
        # The method-specific schema wins over the vehicle heuristic: this is a
        # sampling temperature, not a cabin setpoint.
        self.assertEqual(generate["properties"]["temperature"],
                         {"type": "number", "minimum": 0, "maximum": 2})
        # A param the heuristics cannot name stays {} - unknown, never guessed.
        self.assertEqual(idl["vehicle.climate.submit"]["properties"]["temperature"],
                         {"type": "number", "minimum": 16, "maximum": 30})
        self.assertEqual(idl["memory.query"]["properties"], {})
        self.assertEqual(idl["vehicle.read"]["properties"]["signal"]["type"], "string")
        command = self.call("vehicle.climate.submit", temperature=25)
        self.assertEqual(command["state"], "accepted")
        self.assertEqual(self.call("vehicle.read", signal="vehicle.climate.target_celsius")["value"], 22)
        self.core.dispatch(ADMIN, "simulator.command.confirm", {"command_id": command["id"], "success": True})
        self.assertEqual(self.call("vehicle.command.get", command_id=command["id"])["state"], "succeeded")
        self.assertEqual(self.call("vehicle.read", signal="vehicle.climate.target_celsius")["value"], 25)
        self.error("METHOD_NOT_FOUND", lambda: self.call("vehicle.motion.steer", angle=30))

    @staticmethod
    def user(content="hello"):
        return [{"role": "user", "content": content}]

    def test_task_idempotency_conflicts_and_isolation(self):
        completion = self.call("ai.generate", messages=self.user("hello"),
                               idempotency_key="same")
        task_id = completion["aios_task_id"]
        finished = self.wait_task(task_id)
        self.assertEqual(finished["state"], "succeeded")
        self.assertTrue(finished["result"]["simulated"])
        self.assertEqual(self.call("ai.generate", messages=self.user("hello"),
                                   idempotency_key="same")["aios_task_id"], task_id)
        self.error("CONFLICT", lambda: self.call(
            "ai.generate", messages=self.user("different"), idempotency_key="same"))
        other = self.install("com.example.other")
        self.error("NOT_FOUND", lambda: self.core.dispatch(other, "task.get", {"task_id": task_id}))

    def test_cancellation_discards_late_output_and_retains_physical_accounting(self):
        backend = BlockingBackend()
        self.core.runtime.backend = backend
        # The task is submitted directly because a synchronous `ai.generate` would wait
        # on a backend that is deliberately blocked. The task id is what this test is
        # about; the synchronous path is covered by the completion tests.
        _app, task = self.core.submit_chat(
            self.token, {"messages": self.user("hi"), "idempotency_key": "cancel"})
        self.assertTrue(backend.entered.wait(1))
        self.call("task.cancel", task_id=task["id"])
        # The refusal is RESOURCE_BUSY, not QUOTA_EXCEEDED: the app's inference slot is
        # busy, which is a condition that clears by itself. A quota code would say "this
        # request is not allowed", and a caller obeying that would give up on work that
        # becomes possible a moment later. What is under test here is that the cancelled
        # task still holds its physical slot, and the refusal is what proves it.
        self.error("RESOURCE_BUSY", lambda: self.core.submit_chat(
            self.token, {"messages": self.user("again"), "idempotency_key": "next"}))
        backend.release.set()
        self.core.runtime.pool.shutdown(wait=True)
        result = self.call("task.get", task_id=task["id"])
        self.assertEqual(result["state"], "cancelled")
        self.assertIsNone(result["result"])

    def test_deadline_survives_late_backend(self):
        backend = BlockingBackend()
        self.core.runtime.backend = backend
        _app, task = self.core.submit_chat(
            self.token, {"messages": self.user("hi"), "idempotency_key": "timeout",
                         "timeout_ms": 100})
        self.assertTrue(backend.entered.wait(1))
        time.sleep(0.12)
        self.assertEqual(self.call("task.get", task_id=task["id"])["state"], "timed_out")
        backend.release.set()
        self.core.runtime.pool.shutdown(wait=True)
        self.assertIsNone(self.call("task.get", task_id=task["id"])["result"])

    def test_grant_revocation_cancels_work(self):
        backend = BlockingBackend()
        self.core.runtime.backend = backend
        _app, task = self.core.submit_chat(
            self.token, {"messages": self.user("hi"), "idempotency_key": "revoke"})
        self.assertTrue(backend.entered.wait(1))
        self.core.dispatch(ADMIN, "admin.apps.grant", {"app_id": "com.example.test", "grants": ["storage.private"]})
        self.error("PERMISSION_DENIED", lambda: self.call("task.get", task_id=task["id"]))
        row = self.core.store.db.execute("SELECT state,result FROM tasks WHERE id=?", (task["id"],)).fetchone()
        self.assertEqual(row["state"], "cancelled")
        self.assertIsNone(row["result"])
        self.assertFalse(self.core.broker.leases)

    def test_storage_quota_tenant_and_derived_deletion(self):
        self.call("storage.put", key="manual", value="charging instructions")
        self.call("object.derive", key="summary", source_key="manual", value="charging summary")
        self.assertEqual(len(self.call("object.search", query="charging")["matches"]), 2)
        other = self.install("com.example.other")
        self.assertEqual(self.core.dispatch(other, "object.search", {"query": "charging"})["matches"], [])
        self.error("QUOTA_EXCEEDED", lambda: self.call("storage.put", key="huge", value="x" * 5000))
        self.assertEqual(self.call("storage.delete", key="manual")["deleted"], 2)
        self.assertEqual(self.call("object.search", query="charging")["matches"], [])

    def test_source_replacement_invalidates_summary(self):
        self.call("storage.put", key="source", value="old")
        self.call("object.derive", key="summary", source_key="source", value="old summary")
        self.call("storage.put", key="source", value="new")
        self.error("NOT_FOUND", lambda: self.call("storage.get", key="summary"))

    def test_user_switch_revokes_session_and_filters_data(self):
        self.call("storage.put", key="secret", value="driver only")
        self.call("resource.acquire", resource="audio.input")
        other = self.install("com.example.guest", user="guest")
        self.core.dispatch(ADMIN, "admin.user.switch", {"user_id": "guest"})
        self.error("PERMISSION_DENIED", lambda: self.call("app.self"))
        self.assertFalse(self.core.broker.leases)
        self.core.dispatch(other, "app.transition", {"state": "foreground"})
        self.error("NOT_FOUND", lambda: self.core.dispatch(other, "storage.get", {"key": "secret"}))
        self.assertEqual(self.core.media_device.transcript, "")

    def test_restart_preserves_storage_and_terminal_tasks_but_stops_apps(self):
        self.call("storage.put", key="persistent", value=42)
        completion = self.call("ai.generate", messages=self.user("hello"),
                               idempotency_key="restart")
        task_id = completion["aios_task_id"]
        self.wait_task(task_id)
        self.call("resource.acquire", resource="audio.input")
        self.core.close()
        self.core = Core(self.path, ADMIN, simulate_vehicle=True)
        self.assertEqual(self.call("app.self")["state"], "stopped")
        self.assertFalse(self.core.broker.leases)
        self.call("app.transition", state="foreground")
        self.assertEqual(self.call("storage.get", key="persistent")["value"], 42)
        self.assertEqual(self.call("task.get", task_id=task_id)["state"], "succeeded")

    def test_recovery_marks_unfinished_tasks_interrupted(self):
        self.core.store.db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)",
                                  ("unfinished", "com.example.test", "driver", "r", "hash", "running", None, None, 0, 0))
        self.core.close()
        self.core = Core(self.path, ADMIN, simulate_vehicle=True)
        self.call("app.transition", state="foreground")
        self.assertEqual(self.call("task.get", task_id="unfinished")["state"], "interrupted")

    def test_uninstall_deletes_app_data_and_credentials(self):
        self.call("storage.put", key="private", value="data")
        self.core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": "com.example.test"})
        self.error("UNAUTHENTICATED", lambda: self.call("app.self"))
        self.assertEqual(self.core.store.db.execute("SELECT COUNT(*) FROM objects").fetchone()[0], 0)

    def test_uninstall_leaves_no_row_of_the_installation_anywhere(self):
        """Every table that keys on the installation has to be emptied by the uninstall.

        A table left out of the deletion list keeps its rows forever. That is not
        only storage: the rows are what an operator polls for, so an uninstalled
        installation still showed up in `admin.approvals.list` and in the metrics,
        and an operator could act on work that belonged to an application that no
        longer existed.
        """
        # A row in each of the tables the uninstall is responsible for, keyed the
        # way the platform keys them.
        rows = [
            ("approvals", "INSERT INTO approvals VALUES(?,?,?,?,?,?,?,'pending',?,NULL,NULL,NULL,NULL,NULL)",
             ("ap-1", "run-1", "run-1", "com.example.test", "agent.run", "why", "{}", 0.0)),
            ("reason_notes", "INSERT INTO reason_notes(run_id,root_id,owner,user_id,tool_id,payload,created)"
             " VALUES(?,?,?,?,?,?,?)", ("run-1", "run-1", "com.example.test", "driver", "t", "{}", 0.0)),
            ("learning_signals", "INSERT INTO learning_signals(owner,user_id,signal,value,samples,successes,run_id,updated)"
             " VALUES(?,?,?,?,?,?,?,?)", ("com.example.test", "driver", "s", "v", 1, 1, "run-1", 0.0)),
            ("schedules", "INSERT INTO schedules(id,owner,user_id,kind,request,interval_s,next_at,state,"
             "last_run,fired,missed,created,revision) VALUES(?,?,?,?,?,?,?,?,NULL,0,0,?,1)",
             ("sch-1", "com.example.test", "driver", "model", "{}", 3600, 0.0, "active", 0.0)),
        ]
        for table, statement, values in rows:
            self.core.store.db.execute(statement, values)
        self.core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": "com.example.test"})
        for table, _, _ in rows:
            count = self.core.store.db.execute(
                "SELECT COUNT(*) FROM %s WHERE owner=?" % table, ("com.example.test",)).fetchone()[0]
            self.assertEqual(count, 0,
                             "%s kept %d row(s) for an uninstalled installation" % (table, count))

    def test_events_do_not_leak_other_apps_or_revoked_vehicle_results(self):
        other = self.install("com.example.other")
        command = self.call("vehicle.climate.submit", temperature=24)
        events = self.core.dispatch(other, "events.poll", {})["events"]
        self.assertFalse(any(e["type"].startswith("vehicle.command") for e in events))
        self.core.dispatch(ADMIN, "admin.apps.grant", {"app_id": "com.example.test", "grants": []})
        self.assertFalse(any(e["type"].startswith("vehicle.command") for e in self.call("events.poll")["events"]))

    def test_invalid_manifest_and_numeric_arguments(self):
        invalid = manifest("com.example.invalid")
        invalid["resources"]["max_leases"] = True
        self.error("INVALID_ARGUMENT", lambda: self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": invalid}))
        self.error("INVALID_ARGUMENT", lambda: self.call("resource.acquire", resource="audio.input", ttl_ms=True))
        self.error("INVALID_ARGUMENT", lambda: self.call("vehicle.climate.submit", temperature=float("nan")))

    def test_forget_terminal_task_ends_idempotency_window(self):
        first = self.call("ai.generate", messages=self.user("first"),
                          idempotency_key="forget")
        task_id = first["aios_task_id"]
        self.wait_task(task_id)
        self.call("task.forget", task_id=task_id)
        self.error("NOT_FOUND", lambda: self.call("task.get", task_id=task_id))
        second = self.call("ai.generate", messages=self.user("second"),
                           idempotency_key="forget")
        self.assertNotEqual(task_id, second["aios_task_id"])

    def test_wall_clock_adjustment_does_not_expire_lease(self):
        from unittest.mock import patch
        lease = self.call("resource.acquire", resource="audio.input")
        with patch("aios.control.broker.time.time", return_value=lease["expires_at"] + 10000):
            self.assertTrue(self.call("audio.recognize", lease_id=lease["id"])["simulated"])


if __name__ == "__main__":
    unittest.main()
