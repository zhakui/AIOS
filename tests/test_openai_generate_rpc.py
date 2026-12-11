"""`ai.generate` is synchronous and OpenAI-shaped, without holding the dispatch lock.

The deadlock this avoids is concrete: `Core._dispatch` holds the store RLock for the
whole call, and the model worker needs that same lock to write the terminal row. The
router therefore returns a `Deferred`, and `Core.dispatch` resolves it only after the
lock has been released.
"""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from tests.test_core import ADMIN, manifest


class EchoBackend:
    name = "rpc-echo"
    model = "rpc-echo-1"
    revision = "rpc-echo-r1"
    max_output_tokens = 4096
    capabilities = frozenset({"generation", "structured_output", "embedding"})

    def __init__(self, delay=0.0):
        self.delay = delay
        self.calls = 0
        self.lock = threading.Lock()

    def generate_messages(self, messages, max_tokens=None, timeout=60.0,
                          reasoning_effort=None, sampling=None, response_format=None):
        with self.lock:
            self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return {"text": "echo: " + messages[-1]["content"],
                "model": self.model, "backend": self.name, "simulated": False,
                "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                          "total_tokens": 2},
                "finish_reason": "stop"}

    def embed(self, value, timeout=60.0):
        return {"embedding": [0.0] * 64, "model": self.model,
                "backend": self.name, "simulated": False}


class OpenAIGenerateRpcTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "rpc.db"
        self.core = Core(self.path, ADMIN, simulate_vehicle=True)
        self.backend = EchoBackend()
        self.core.runtime.backend = self.backend
        m = manifest("com.example.rpc")
        m["resources"]["max_concurrent_tasks"] = 8
        m["resources"]["max_leases"] = 16
        self.token = self.core.dispatch(
            ADMIN, "admin.apps.install",
            {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})
        self.app = self.core._authenticate(self.token)

    def tearDown(self):
        self.core.close()
        self.directory.cleanup()

    @staticmethod
    def user(text="hello"):
        return [{"role": "user", "content": text}]

    def call(self, **params):
        return self.core.dispatch(self.token, "ai.generate", params)

    def test_a_generate_call_returns_a_completion_not_a_task(self):
        completion = self.call(messages=self.user())
        self.assertEqual(completion["object"], "chat.completion")
        self.assertEqual(completion["choices"][0]["message"]["content"],
                         "echo: hello")
        self.assertIn("aios_task_id", completion)
        self.assertNotIn("state", completion)
        # The task still exists, for audit and for task.get; it is just not the answer.
        stored = self.core.dispatch(self.token, "task.get",
                                    {"task_id": completion["aios_task_id"]})
        self.assertEqual(stored["state"], "succeeded")

    def test_stream_is_refused_on_the_rpc_envelope(self):
        with self.assertRaises(AiosError) as caught:
            self.call(messages=self.user(), stream=True)
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")
        self.assertIn("/v1/chat/completions", caught.exception.message)
        count = self.core.store.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        self.assertEqual(count, 0, "a refused transport must not queue a model call")

    def test_idempotency_reuses_the_task_and_conflicts_on_new_content(self):
        first = self.call(messages=self.user("same"), idempotency_key="key")
        second = self.call(messages=self.user("same"), idempotency_key="key")
        self.assertEqual(second["aios_task_id"], first["aios_task_id"])
        with self.assertRaises(AiosError) as caught:
            self.call(messages=self.user("different"), idempotency_key="key")
        self.assertEqual(caught.exception.code, "CONFLICT")

    def test_model_failures_surface_as_errors_not_empty_completions(self):
        schema = {"type": "object", "properties": {"answer": {"type": "string"}},
                  "required": ["answer"], "additionalProperties": False}
        with self.assertRaises(AiosError) as caught:
            self.call(messages=self.user(), output_schema=schema)
        self.assertEqual(caught.exception.code, "SCHEMA_MISMATCH")

    def test_eight_concurrent_calls_do_not_deadlock(self):
        backend = EchoBackend(delay=0.05)
        self.core.runtime.backend = backend
        results, failures = [], []

        def run(index):
            try:
                results.append(self.call(messages=self.user("call-%d" % index)))
            except Exception as error:                  # noqa: BLE001
                failures.append(error)

        workers = [threading.Thread(target=run, args=(index,)) for index in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)
        self.assertFalse(any(worker.is_alive() for worker in workers),
                         "a dispatch thread is still blocked: the sync path deadlocked")
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 8)
        self.assertEqual(backend.calls, 8)

    def test_resolving_while_the_dispatch_lock_is_held_is_refused(self):
        with self.core.store.lock:
            with self.assertRaises(AiosError) as caught:
                self.call(messages=self.user())
        self.assertEqual(caught.exception.code, "INVALID_STATE")
        self.assertIn("store lock", caught.exception.message)
        # The submitted task still settles once the lock is released.
        deadline = time.time() + 10
        while self.core.runtime.active and time.time() < deadline:
            time.sleep(0.01)
        self.assertFalse(self.core.runtime.active)

    def test_permission_is_checked_before_the_model_is_called(self):
        narrow = manifest("com.example.narrow", permissions=["storage.private"])
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": narrow,
                                    "grants": narrow["permissions"]})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "ai.generate", {"messages": self.user()})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")
        self.assertEqual(self.backend.calls, 0)

    def test_ai_embed_keeps_its_asynchronous_task_shape(self):
        task = self.core.dispatch(self.token, "ai.embed",
                                  {"input": "vector me", "idempotency_key": "embed"})
        self.assertIn("id", task)
        self.assertIn(task["state"], ("queued", "running", "succeeded"))
        for _ in range(300):
            task = self.core.dispatch(self.token, "task.get", {"task_id": task["id"]})
            if task["state"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        self.assertEqual(task["state"], "succeeded")


if __name__ == "__main__":
    unittest.main()
