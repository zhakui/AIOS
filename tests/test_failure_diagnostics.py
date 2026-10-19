"""Regression test for a diagnostics gap found while reading a real failure.

`admin.system.metrics` with an `owner` referenced `state_bytes` without importing it, so
every such call raised NameError. That is the exact call the operator console makes, so the
optional metrics panel was broken on arrival rather than by anything an operator did.
"""
import unittest

from tests.test_core import ADMIN, CoreTests, wait_settled


class MetricsOwnerTests(CoreTests):
    def test_state_usage_is_reported_for_a_named_owner(self):
        # `owner` is an installation id, which is what state_bytes sums state for.
        owner = self.core.store.db.execute("SELECT id FROM apps LIMIT 1").fetchone()[0]
        result = self.core.dispatch(ADMIN, "admin.system.metrics", {"owner": owner})
        self.assertIn("state_bytes", result)
        usage = result["state_bytes"]
        self.assertEqual(usage["owner"], owner)
        for key in ("used", "limit", "remaining"):
            self.assertIn(key, usage)
        self.assertGreaterEqual(usage["limit"], usage["used"])

    def test_metrics_without_an_owner_still_answer(self):
        result = self.core.dispatch(ADMIN, "admin.system.metrics", {})
        self.assertNotIn("state_bytes", result)
        self.assertIn("uptime_seconds", result)


class InternalDetailTests(CoreTests):
    """What the run loop does with an exception it does not model.

    Verified here: a backend that raises something outside `AiosError` is *already* wrapped
    into `BACKEND_ERROR` by the task layer (`models/tasks.py:438`), so the model path never
    reaches the bare `except`. That is worth pinning - it is why the historical INTERNAL
    runs could not be blamed on the model path.
    """
    class Exploding:
        name = "exploding"

        def generate(self, prompt, max_tokens=None, timeout=60.0):
            raise ZeroDivisionError("deliberate: not an AiosError")

        def generate_messages(self, messages, max_tokens=None, timeout=60.0, **kw):
            return self.generate(messages[-1]["content"])

    def test_a_backend_that_raises_something_unmodelled_is_reported_as_backend_error(self):
        original = self.core.runtime.backend
        self.core.runtime.backend = self.Exploding()
        try:
            token = self.install("com.example.boom", permissions=["ai.generate"])
            if self.core.dispatch(token, "app.self", {})["state"] != "foreground":
                self.core.dispatch(token, "app.transition", {"state": "foreground"})
            run = self.core.dispatch(token, "run.submit", {
                "kind": "model",
                "request": {"prompt": "hello", "idempotency_key": "boom-1"},
                "idempotency_key": "boom-1"})
            row = wait_settled(
                self.core,
                lambda: self.core.dispatch(token, "run.get", {"run_id": run["id"]}),
                what=run["id"])
        finally:
            self.core.runtime.backend = original
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "BACKEND_ERROR",
                         "an unmodelled backend exception must be reported, not flattened")


if __name__ == "__main__":
    unittest.main()
