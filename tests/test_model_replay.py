"""A run that re-enters a model step it already started must reuse that model call.

`Router._model` derives the model task's idempotency key from the run id, the step label
and the run's generation, so re-entering the *same* step produces the *same* key. A
repeated key is idempotent only when the request fingerprint also matches - and
`timeout_ms` is clamped to the run's remaining deadline, which shrinks with the wall
clock. So the replay of a model step that had already started computed a different
fingerprint, and `runtime.submit` refused it with `idempotency key reused with different
request`, killing the run.

That is the failure an agent run hit: exactly one model call, which succeeded, and then a
replay of it that was refused. The run never reached its second model turn.

A timeout is a patience bound, not part of what a request *is* - retrying the same call
with a longer timeout is the ordinary retry, not a key collision - so it is not part of the
identity. `test_a_timeout_change_is_not_a_different_request` pins that at the site, and
`test_a_replayed_model_step_reuses_the_task` pins the run-level behaviour by dropping
`pending` from a run's checkpoint, which is how the replay arises.
"""
import json
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.models import FixtureBackend
from tests.test_core import ADMIN, manifest, wait_settled


class ReplayedModelStepTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN,
                         backend=FixtureBackend(), simulate_vehicle=True)
        self.addCleanup(self.core.close)
        m = manifest(permissions=["agent.read", "agent.register", "agent.run",
                                  "workflow.read", "workflow.register", "workflow.execute",
                                  "skill.read", "skill.register", "ai.generate",
                                  "tool.invoke", "tool.read", "network.request"])
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def agent(self):
        return self.core.dispatch(self.token, "agent.register", {
            "name": "driver-assistant", "version": "1.0.0",
            "definition": {"instructions": "Answer briefly.",
                           "tools": [], "workflows": []}})

    def forget_pending(self, run_id):
        """Drop `pending` from a run's checkpoint, leaving generation alone.

        This is the state the failing run was found in: the model call had completed, the
        marker pointing at it was gone, and the run had not advanced a step.
        """
        row = self.core.store.db.execute("SELECT checkpoint FROM runs WHERE id=?",
                                         (run_id,)).fetchone()
        checkpoint = json.loads(row[0])
        checkpoint.pop("pending", None)
        self.core.store.db.execute("UPDATE runs SET checkpoint=? WHERE id=?",
                                    (json.dumps(checkpoint), run_id))

    def tasks_for(self, run_id):
        return self.core.store.db.execute(
            "SELECT request_key, fingerprint FROM tasks WHERE request_key LIKE ?",
            (run_id + ":%",)).fetchall()

    def test_a_replayed_model_step_reuses_the_task(self):
        agent = self.agent()
        run = self.core.dispatch(self.token, "agent.run",
                                 {"agent_id": agent["id"], "input": "hello",
                                  "idempotency_key": "a-1", "max_tokens": 32})
        run_id = run["id"]
        # Drive the run until its first model call is outstanding, then lose the marker.
        row = wait_settled(self.core, lambda: self.core.dispatch(self.token, "run.get", {"run_id": run_id}),
                           ("waiting", "waiting_approval"), what=run_id)
        self.assertIn(row["state"], ("waiting", "waiting_approval"))
        self.forget_pending(run_id)

        row = wait_settled(self.core, lambda: self.core.dispatch(self.token, "run.get", {"run_id": run_id}),
                           ("succeeded", "failed", "cancelled", "timed_out"), what=run_id)
        self.assertEqual(row["state"], "succeeded", row["error"])
        # One model call, not two: the replay reused the task instead of re-submitting it
        # under the same key, and it was not billed a second time either.
        self.assertEqual([key for key, _ in self.tasks_for(run_id)],
                         [f"{run_id}:reason-0:0"])
        self.assertEqual(row["usage"]["model_calls"], 1)

    def test_a_timeout_change_is_not_a_different_request(self):
        """The same call with less time left is still the same call.

        `Router._model` clamps `timeout_ms` to the deadline left on the run, so two
        attempts of one step can only differ here. Treating that as a different request is
        what refused the replay.
        """
        first = self.core.dispatch(self.token, "ai.generate",
                                   {"messages": [{"role": "user", "content": "hi"}],
                                    "idempotency_key": "t-1",
                                    "max_tokens": 8, "timeout_ms": 60000})
        stored = self.core.store.db.execute(
            "SELECT id, fingerprint FROM tasks WHERE request_key=?", ("t-1",)).fetchone()
        # The same request again, with the smaller budget a re-entry would compute.
        second = self.core.dispatch(self.token, "ai.generate",
                                    {"messages": [{"role": "user", "content": "hi"}],
                                     "idempotency_key": "t-1",
                                     "max_tokens": 8, "timeout_ms": 20000})
        row = self.core.store.db.execute("SELECT fingerprint FROM tasks WHERE request_key=?",
                                         ("t-1",)).fetchone()
        self.assertEqual(second["aios_task_id"], first["aios_task_id"])
        self.assertEqual(second["aios_task_id"], stored["id"])
        self.assertEqual(row[0], stored["fingerprint"])


if __name__ == "__main__":
    unittest.main()
