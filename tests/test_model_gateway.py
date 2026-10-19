"""The model gateway: the seam between the run layer and the model layer.

Three things are under test. First, that the default gateway is a faithful pass-through,
so routing every model call through it changed nothing observable. Second, that the seam
is real: replacing the gateway redirects model calls and nothing else has to change.
Third, the `messages is not None` detail, which is the one place the gateway could
quietly change behaviour - AIRuntime branches on it to choose between the single-prompt
path and the messages path.
"""
import tempfile
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.models.gateway import InProcessModelGateway, ModelGateway
from aios.models import FixtureBackend
from tests.test_core import ADMIN, manifest


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, backend=FixtureBackend(), simulate_vehicle=True)
        self.token, self.app = self._install(self.core)
        self.gateway = self.core.platform.model_gateway

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    @staticmethod
    def _install(core):
        m = manifest(permissions=["ai.generate"])
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        return token, core._authenticate(token)

    def test_the_default_gateway_is_in_process(self):
        self.assertIsInstance(self.gateway, InProcessModelGateway)
        self.assertIs(self.gateway.runtime, self.core.runtime)

    def test_it_forwards_all_four_methods(self):
        self.assertEqual(self.gateway.resolve_profile(self.app, "generation"), "default")
        self.assertEqual(self.gateway.model_identity("default"),
                         self.core.runtime.model_identity("default"))
        task = self.gateway.submit(self.app, {"prompt": "hello", "idempotency_key": "g-1",
                                              "max_tokens": 8}, "generate", messages=None, tools=[])
        self.assertEqual(self.gateway.get(self.app, task["id"])["id"], task["id"])

    def test_messages_none_stays_none(self):
        """AIRuntime branches on `is not None`; the gateway must not coerce it."""
        seen = {}

        class Spy(InProcessModelGateway):
            def submit(self, app, params, operation, *, messages, tools):
                seen["messages"] = messages
                return super().submit(app, params, operation, messages=messages, tools=tools)

        Spy(self.core.runtime).submit(
            self.app, {"prompt": "hi", "idempotency_key": "g-2", "max_tokens": 8},
            "generate", messages=None, tools=[])
        self.assertIsNone(seen["messages"])

    def test_replacing_the_gateway_redirects_model_calls(self):
        """A swapped gateway sees the call, and the run's outcome follows what it returns."""
        calls = []

        class Recording(InProcessModelGateway):
            def submit(self, app, params, operation, *, messages, tools):
                calls.append(params["prompt"])
                # Delegating rather than faking a task keeps V1's own bookkeeping (the
                # task_context row _model writes through) intact; what is under test is
                # that the call *arrives* here at all.
                return super().submit(app, params, operation, messages=messages, tools=tools)

        self.core.platform.model_gateway = Recording(self.core.runtime)
        run = self.core.dispatch(self.token, "run.submit",
                                 {"kind": "model",
                                  "request": {"prompt": "via-gateway", "idempotency_key": "g-3"}})

        # Drive the run to a terminal state instead of assuming one tick settles it. A model
        # run is several steps - submit, task queued, task settled, run finished - and any
        # of them may hand off to a worker thread. A single tick happened to drain them all
        # on an idle machine and left the run `waiting` under load. `waiting` is the honest
        # answer there, so the wait was wrong, not the platform.
        give_up = time.time() + 30
        while time.time() < give_up:
            self.core.tick()
            row = self.core.dispatch(self.token, "run.get", {"run_id": run["id"]})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
                break
            time.sleep(0.005)
        self.assertEqual(calls, ["via-gateway"])
        self.assertEqual(row["state"], "succeeded")


if __name__ == "__main__":
    unittest.main()
