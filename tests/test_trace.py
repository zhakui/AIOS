"""The trace is a debugging aid, so it has two hard obligations.

The first is that it costs nothing and says nothing unless asked for. A platform that is
not being debugged must not accumulate events, must not format any, and must not depend on
anyone remembering to clear the ring - otherwise a 2000-entry buffer of a bug nobody asked
about is its own kind of noise.

The second is that it cannot leak. The trace records *decisions*, and a decision carries
identity and shape; the temptation is always to log the whole call. `Core._authenticate` is
handed a credential, so anything that traced its arguments would write a credential to
stderr, and a credential in a log file is a credential in the world.

`tests/test_replay.py` covers the flow these events exist to explain.
"""
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra import trace as tracelib
from aios.infra.trace import disable, enable, enabled, recent, trace
from tests.test_core import ADMIN, manifest, wait_settled


class TraceTests(unittest.TestCase):
    def setUp(self):
        disable()
        tracelib.clear()
        self.addCleanup(disable)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_a_fresh_platform_traces_nothing(self):
        core = Core(Path(self.temp.name) / "core.db", ADMIN)
        core.close()
        # `close()` emits the one event a Core emits by itself; a platform that never ran
        # anything must have an empty ring, which is what "off costs nothing" means here.
        self.assertEqual([r["event"] for r in recent()], [])

    def test_tracing_is_off_until_something_turns_it_on(self):
        self.assertFalse(enabled())
        self.assertIsNone(trace("run", "step.enter"))
        core = Core(Path(self.temp.name) / "core.db", ADMIN, debug=True)
        self.addCleanup(core.close)
        self.assertTrue(enabled())
        self.assertEqual(recent(channel="dispatch")[0]["event"], "trace.enabled")

    def test_an_unknown_channel_is_a_programming_error(self):
        """A closed channel list is what makes the log greppable.

        Without it every module invents its own spelling and `--debug` output stops being
        something you can filter. It costs nothing to enforce when tracing is off.
        """
        enable()
        with self.assertRaises(ValueError) as caught:
            trace("banana", "step.enter")
        self.assertIn("banana", str(caught.exception))

    def test_credential_shaped_fields_are_never_recorded(self):
        """The redaction is by field name, because that is all we can see.

        `Core._authenticate` is handed the caller's credential, so a traced field called
        `token` is a credential unless the caller is trusted not to pass one.
        """
        enable()
        record = trace("auth", "auth.checked", token="secret-value", app="com.example.x",
                       authorization="Bearer secret", password="hunter2")
        self.assertEqual(record["token"], "<redacted>")
        self.assertEqual(record["authorization"], "<redacted>")
        self.assertEqual(record["password"], "<redacted>")
        self.assertEqual(record["app"], "com.example.x")

    def test_a_broken_sink_cannot_take_a_run_down(self):
        """Tracing is not on the critical path, so it must not become one."""
        enable(sink=lambda record: (_ for _ in ()).throw(RuntimeError("sink is broken")))
        self.assertIsNotNone(trace("run", "step.enter"))

    def test_a_long_field_is_bounded(self):
        """The ring holds decisions, not documents.

        Without a bound, one traced prompt would evict the entire history that explains the
        failure it belongs to.
        """
        enable()
        record = trace("model", "model.submitted", prompt_chars=0, note="x" * 5000)
        self.assertLess(len(record["note"]), 400)
        self.assertIn("chars", record["note"])

    def test_the_ring_is_bounded_and_ordered(self):
        enable(max_events=10)
        for index in range(25):
            trace("run", "step.enter", index=index)
        events = recent()
        self.assertEqual(len(events), 10)
        self.assertEqual([r["index"] for r in events], list(range(15, 25)))
        self.assertEqual([r["seq"] for r in events], sorted(r["seq"] for r in events))

    def test_a_traced_run_names_the_steps_it_took(self):
        """What the trace is for: a run's decisions, in order, without a live stream."""
        core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True, debug=True)
        self.addCleanup(core.close)
        m = manifest(permissions=["agent.read", "agent.register", "agent.run", "ai.generate"])
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        agent = core.dispatch(token, "agent.register", {
            "name": "a", "version": "1.0.0",
            "definition": {"instructions": "Answer briefly.", "tools": [], "workflows": []}})
        run = core.dispatch(token, "agent.run",
                            {"agent_id": agent["id"], "input": "hello",
                             "idempotency_key": "t-1", "max_tokens": 16})
        row = wait_settled(core, lambda: core.dispatch(token, "run.get", {"run_id": run["id"]}),
                           ("succeeded", "failed", "cancelled"), what=run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])

        events = [r["event"] for r in recent()]
        self.assertIn("dispatch.app", events)
        self.assertIn("step.enter", events)
        self.assertIn("model.submitted", events)
        self.assertIn("run.finished", events)
        entered = [r for r in recent(channel="run", event="step.enter")
                   if r["run_id"] == run["id"]]
        self.assertTrue(entered, "the run's own steps were not traced")

    def test_no_event_holds_a_credential_from_a_live_dispatch(self):
        """End to end: a real dispatch must not leak the token it authenticated with."""
        core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True, debug=True)
        self.addCleanup(core.close)
        m = manifest(permissions=["agent.read", "agent.register"])
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        blob = repr(recent())
        self.assertNotIn(token, blob)
        self.assertNotIn(core.admin_hash, blob)

    def test_a_file_sink_releases_its_handle_when_tracing_stops(self):
        """A sink that owns a file descriptor must give it back.

        The handle was opened when the sink was built and nothing could close it, so
        every platform that turned tracing on kept a file descriptor for the life of
        the process. A test that built several platforms in one run exhausted its
        descriptors, and a long-lived process leaked one per restart.
        """
        import os
        path = Path(self.temp.name) / "trace.log"
        os.environ["AIOS_DEBUG"] = "file:" + str(path)
        self.addCleanup(os.environ.pop, "AIOS_DEBUG", None)
        sink = tracelib.environment_sink()
        self.assertIsNotNone(sink, "a file: sink was not built")
        enable(sink)
        trace("run", "step.enter", run_id="r1")
        disable()
        # The event reached the file, so the sink was working.
        self.assertIn("step.enter", path.read_text(encoding="utf-8"))
        # And the handle is closed now.
        with self.assertRaises(ValueError):
            sink({"seq": 1, "at": 0, "channel": "run", "event": "step.enter"})


if __name__ == "__main__":
    unittest.main()