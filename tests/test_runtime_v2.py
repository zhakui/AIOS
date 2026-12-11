import json
import tempfile
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from tests.test_core import ADMIN, manifest, BlockingBackend


class RuntimeV2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "core.db"
        self.core = Core(self.path, ADMIN, simulate_vehicle=True)
        m = manifest()
        m["lifecycle"]["suspend_policy"] = "checkpoint"
        self.token = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})["token"]
        self.call("app.transition", state="foreground")

    def tearDown(self):
        if isinstance(self.core.runtime.backend, BlockingBackend):
            self.core.runtime.backend.release.set()
        self.core.close()
        self.temp.cleanup()

    def call(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def wait(self, task_id, run=False):
        """Poll a model task, or a run when `run=True`."""
        method, field = ("run.get", "run_id") if run else ("task.get", "task_id")
        for _ in range(300):
            result = self.call(method, **{field: task_id})
            if result["state"] not in ("queued", "running", "waiting", "waiting_approval"):
                return result
            time.sleep(0.01)
        self.fail("task did not finish")

    def test_multi_turn_session_history_survives_restart(self):
        session = self.call("session.create", seat="front_passenger", device="rear-screen")
        for i in range(2):
            completion = self.call("ai.generate",
                                   messages=[{"role": "user", "content": "turn " + str(i)}],
                                   session_id=session["id"],
                                   idempotency_key="turn-" + str(i))
            result = self.wait(completion["aios_task_id"])
            self.assertEqual(result["state"], "succeeded")
            self.assertEqual(result["result"]["usage"]["conversation_messages"], 1 + i * 2)
        self.core.close()
        self.core = Core(self.path, ADMIN, simulate_vehicle=True)
        self.call("app.transition", state="foreground")
        history = self.call("session.get", session_id=session["id"])
        self.assertEqual(len(history["messages"]), 4)
        self.assertEqual(history["binding"]["seat"], "front_passenger")

    def test_a_finished_task_releases_its_concurrency_slot(self):
        """Seeing a task succeed must mean the next inference is admitted.

        submit enforces the application concurrency limit by counting 
untime.active,
        so the terminal row state and the entry in ctive have to become visible together.
        They used to be written one lock release apart: _execute finished the task under
        the store lock, then took the lock again to free the slot. A caller that saw
        succeeded and immediately submitted the next turn could land in that gap and be
        refused with QUOTA_EXCEEDED while the runtime was idle - which is what made the
        suite fail intermittently rather than deterministically.
        """
        for i in range(6):
            completion = self.call("ai.generate",
                                   messages=[{"role": "user", "content": "slot-" + str(i)}],
                                   idempotency_key="slot-" + str(i))
            task_id = completion["aios_task_id"]
            result = self.wait(task_id)
            self.assertEqual(result["state"], "succeeded")
            # Observed terminal state and a free slot, checked in the same breath: this is
            # the pair that has to agree.
            self.assertNotIn(task_id, self.core.runtime.active)

    def test_cancelled_session_turn_is_not_committed(self):
        backend = BlockingBackend()
        backend.generate_messages = lambda messages, max_tokens, timeout: backend.generate(messages[-1]["content"], max_tokens, timeout)
        self.core.runtime.backend = backend
        session = self.call("session.create")
        _app, task = self.core.submit_chat(
            self.token, {"messages": [{"role": "user", "content": "cancel me"}],
                         "session_id": session["id"],
                         "idempotency_key": "cancel-session"})
        self.assertTrue(backend.entered.wait(1))
        self.call("task.cancel", task_id=task["id"])
        backend.release.set()
        self.core.runtime.pool.shutdown(wait=True)
        history = self.call("session.get", session_id=session["id"])
        self.assertEqual(history["messages"], [])
        self.assertIsNone(history["pending_task"])

    def test_output_schema_rejects_invalid_model_output(self):
        class Backend:
            name = "schema-test"
            capabilities = frozenset({"generation", "structured_output"})

            def generate_messages(self, messages, max_tokens=None, timeout=60.0,
                                  reasoning_effort=None, sampling=None,
                                  response_format=None):
                return {"text": '{"temperature": 99}'}
        self.core.runtime.backend = Backend()
        schema = {"type": "object", "properties": {"temperature": {"type": "number", "minimum": 16, "maximum": 30}}, "required": ["temperature"]}
        with self.assertRaises(AiosError) as caught:
            self.call("ai.generate",
                      messages=[{"role": "user", "content": "set temperature"}],
                      output_schema=schema, idempotency_key="schema")
        self.assertEqual(caught.exception.code, "SCHEMA_MISMATCH")

    def test_workflow_checkpoint_resumes_after_restart_without_replaying_completed_step(self):
        """A paused run resumes where it stopped and never re-runs a finished node.

        This used to be a `workflow.submit` step workflow with its own cursor and its own
        table. It is now a DAG on the shared run harness; the guarantee is unchanged and
        the run is observable through `run.*` like everything else.
        """
        definition = {"nodes": [
            {"id": "write", "kind": "tool",
             "params": {"tool_id": "builtin.storage.put", "arguments": {"key": "marker", "value": "first"}}},
            {"id": "read", "kind": "tool", "depends_on": ["write"],
             "params": {"tool_id": "builtin.vehicle.read",
                        "arguments": {"signal": "vehicle.energy.battery_percent"}}},
            {"id": "answer", "kind": "model", "depends_on": ["read"],
             "params": {"prompt": {"$concat": ["battery=", {"$json": {"$ref": "steps.read.value"}}]}}},
        ], "output": {"answer": {"$ref": "steps.answer.text"}}}
        run = self.call("workflow.run", definition=definition, idempotency_key="checkpoint")
        # Drive the run until the first node has actually completed. The old step engine
        # advanced a cursor, so one tick was enough to reach "step 0 done"; a DAG settles
        # each node through its own child run, so the test waits for that state rather
        # than assuming a tick boundary.
        for _ in range(300):
            row = self.core.store.db.execute(
                "SELECT state,checkpoint FROM runs WHERE id=?", (run["id"],)).fetchone()
            if row["state"] in ("queued", "running", "waiting") and \
                    json.loads(row["checkpoint"] or "{}").get("nodes", {}).get("write", {}).get("state") == "succeeded":
                break
            self.call("events.poll")
            time.sleep(0.01)
        self.assertEqual(json.loads(
            self.core.store.db.execute("SELECT checkpoint FROM runs WHERE id=?", (run["id"],)).fetchone()["checkpoint"]
        )["nodes"]["write"]["state"], "succeeded")
        self.call("app.transition", state="suspended")
        row = self.core.store.db.execute("SELECT state FROM runs WHERE id=?", (run["id"],)).fetchone()
        self.assertEqual(row["state"], "paused")
        self.core.close()
        self.core = Core(self.path, ADMIN, simulate_vehicle=True)
        self.call("app.transition", state="foreground")
        self.call("storage.put", key="marker", value="do not overwrite")
        self.core.store.db.execute("UPDATE runs SET created=created-86400,updated=updated-86400 WHERE id=?", (run["id"],))
        self.call("run.resume", run_id=run["id"])
        result = self.wait(run["id"], run=True)
        self.assertEqual(result["state"], "succeeded", result.get("error"))
        self.assertIn("battery=65.0", result["result"]["answer"])
        self.assertEqual(self.call("storage.get", key="marker")["value"], "do not overwrite")

    def test_workflow_tool_permissions_revalidated(self):
        definition = {"nodes": [
            {"id": "read", "kind": "tool",
             "params": {"tool_id": "builtin.vehicle.read", "arguments": {"signal": "vehicle.energy.battery_percent"}}}]}
        self.core.dispatch(ADMIN, "admin.apps.grant", {"app_id": "com.example.test", "grants": ["workflow.execute"]})
        run = self.call("workflow.run", definition=definition, idempotency_key="denied")
        result = self.wait(run["id"], run=True)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"]["code"], "PERMISSION_DENIED")

    def test_embedding_index_source_deletion_and_operation_authorization(self):
        self.call("storage.put", key="manual", value="charge while parked")
        job = self.call("object.index", key="manual", idempotency_key="index")
        result = self.wait(job["id"])
        vector = result["result"]["embedding"]
        found = self.call("object.vector_search", vector=vector, model="fixture")
        self.assertEqual(found["matches"][0]["key"], "manual")
        self.assertAlmostEqual(found["matches"][0]["score"], 1)
        self.call("storage.delete", key="manual")
        self.assertEqual(self.call("object.vector_search", vector=vector, model="fixture")["matches"], [])
        self.core.dispatch(ADMIN, "admin.apps.grant", {"app_id": "com.example.test", "grants": ["ai.generate"]})
        with self.assertRaises(AiosError):
            self.call("task.get", task_id=job["id"])

    def test_vehicle_subscription_filters_revoked_signal_events(self):
        self.call("vehicle.subscribe", signal="vehicle.energy.battery_percent")
        self.core.dispatch(ADMIN, "simulator.vehicle.set", {"signal": "vehicle.energy.battery_percent", "value": 50})
        with self.core.store.lock:
            self.core.router["vehicle"].poll()
        self.assertTrue(any(e["type"] == "vehicle.signal" for e in self.call("events.poll")["events"]))
        self.core.dispatch(ADMIN, "admin.apps.grant", {"app_id": "com.example.test", "grants": []})
        self.assertFalse(any(e["type"] == "vehicle.signal" for e in self.call("events.poll")["events"]))

    def test_unknown_model_parameters_are_rejected_not_silently_dropped(self):
        # A caller sending an unsupported field used to get a successful run whose
        # payload was discarded, which is data loss that looks like success. `prompt`
        # itself is now one of those fields: the public surface is `messages`.
        for request in ({"prompt": "hello"},
                        {"images": ["data:image/png;base64,AAAA"]},
                        {"body": {"x": 1}},
                        {"presence_penalty": 0.5}):
            params = {"messages": [{"role": "user", "content": "hi"}],
                      "idempotency_key": "k", **request}
            with self.assertRaises(AiosError) as caught:
                self.call("ai.generate", **params)
            self.assertEqual(caught.exception.code, "UNSUPPORTED_FIELD")

    def test_streamed_deltas_match_result_and_follow_revoked_grants(self):
        _app, task = self.core.submit_chat(
            self.token, {"messages": [{"role": "user",
                                       "content": "stream this response in several chunks"}],
                         "stream": True, "idempotency_key": "stream"})
        result = self.wait(task["id"])
        events = self.call("events.poll")["events"]
        deltas = [event["data"]["text"] for event in events if event["type"] == "task.delta" and event["data"]["task_id"] == task["id"]]
        self.assertGreater(len(deltas), 1)
        self.assertEqual("".join(deltas), result["result"]["text"])
        self.core.dispatch(ADMIN, "admin.apps.grant", {"app_id": "com.example.test", "grants": ["ai.embed"]})
        self.assertFalse(any(e["type"] == "task.delta" for e in self.call("events.poll")["events"]))

    def test_foreground_background_change_preserves_inflight_work(self):
        backend = BlockingBackend()
        self.core.runtime.backend = backend
        _app, task = self.core.submit_chat(
            self.token, {"messages": [{"role": "user", "content": "continue"}],
                         "idempotency_key": "background"})
        self.assertTrue(backend.entered.wait(1))
        self.call("app.transition", state="background")
        backend.release.set()
        self.assertEqual(self.wait(task["id"])["state"], "succeeded")

    def test_a_task_finishing_between_the_two_reads_does_not_break_the_deadline(self):
        """The scheduler asks for the next deadline every pass, beside live workers.

        `next_deadline` used to test `if not self.active` and then iterate the values a
        second time. A worker finishing in between emptied the dict, and `min([])` raised
        inside the scheduler pass - logged as a platform failure for what is ordinary
        completion. The deadlines are now read once and the empty case is decided from
        that one read.
        """
        runtime = self.core.runtime

        class Vanishing(dict):
            """Yields its entries once, then nothing - the race, made certain."""

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.reads = 0

            def values(self):
                self.reads += 1
                return super().values() if self.reads == 1 else iter(())

        runtime.active = Vanishing({"task.x": {"deadline": time.monotonic() + 5}})
        self.assertGreaterEqual(runtime.next_deadline(), 0)
        self.assertEqual(runtime.active.reads, 1,
                         "the deadline must be computed from a single read of active")

        runtime.active = {}
        self.assertIsNone(runtime.next_deadline())
