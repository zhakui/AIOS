"""A hung upstream must not be able to end a run with no chance of recovery.

Two failures read the same way from the console and were fixed together:

* `DEADLINE_EXCEEDED` has no message, so the caller's fallback text replaced it and a
  timeout looked like "model request did not succeed" - indistinguishable from a 429 and
  pointing at the wrong remedy.
* It was absent from the retry policy, so an agent turn lost to a single hung call. The
  agent loop had no retry at all; the workflow had one that ignored the deadline, meaning
  a retry could start when it could not possibly finish.

Coverage: the message, the retry policy, the deadline guard, resumption, and the fact that
a deterministic rejection still fails fast.
"""
import json
import time
import unittest

from aios.agent.runs.executors.agent import MAX_MODEL_ATTEMPTS
from aios.agent.runs.loop import RETRYABLE, retry_allowed, retry_backoff
from aios.agent.runs.router import _task_failure
from aios.infra.errors import AiosError
from tests.test_core import CoreTests


class RetryPolicyTest(unittest.TestCase):
    def test_a_timeout_is_worth_retrying_but_a_rejection_is_not(self):
        self.assertIn("DEADLINE_EXCEEDED", RETRYABLE)
        # These fail identically on a second try, so retrying them trades a fast honest
        # error for a slow one.
        for code in ("QUOTA_EXCEEDED", "NOT_SUPPORTED", "VERSION_CONFLICT",
                     "MODEL_NO_CONTENT"):
            self.assertNotIn(code, RETRYABLE, code)

    def test_a_retry_that_cannot_finish_inside_the_deadline_is_refused(self):
        far = time.time() + 3600
        self.assertTrue(retry_allowed("DEADLINE_EXCEEDED", far, 0.4))
        # 5s of backoff against a wall 1s away: the attempt would lose the race it is
        # retrying, and would push the total wall out rather than bound it.
        self.assertFalse(retry_allowed("DEADLINE_EXCEEDED", time.time() + 1.0, 5.0))
        self.assertFalse(retry_allowed("QUOTA_EXCEEDED", far, 0.4))
        self.assertTrue(retry_allowed("DEADLINE_EXCEEDED", None, 5.0))

    def test_the_backoff_grows_and_stays_bounded(self):
        self.assertLess(retry_backoff(1), retry_backoff(3))
        self.assertLessEqual(retry_backoff(20), 8.0)


class TaskFailureTest(unittest.TestCase):
    def test_a_message_ful_error_is_passed_through_unchanged(self):
        code, message = _task_failure({"error": {"code": "BACKEND_ERROR",
                                                 "message": "HTTP 429"}})
        self.assertEqual((code, message), ("BACKEND_ERROR", "HTTP 429"))

    def test_a_codeless_message_error_still_names_its_code(self):
        # The exact shape a timeout produces, and the shape that used to be hidden.
        code, message = _task_failure({"error": {"code": "DEADLINE_EXCEEDED"}})
        self.assertEqual(code, "DEADLINE_EXCEEDED")
        self.assertIn("DEADLINE_EXCEEDED", message)
        self.assertNotIn("did not succeed", message)

    def test_a_task_with_no_error_at_all_is_still_described(self):
        code, message = _task_failure({})
        self.assertEqual(code, "MODEL_FAILED")
        self.assertTrue(message)


class AgentModelRetryTest(CoreTests):
    """The agent turn itself: one bounded retry, persisted so a resume honours it."""

    def setUp(self):
        super().setUp()
        self.agent = self.core.dispatch(self.token, "agent.register", {
            "name": "retry-probe", "version": "1.0.0",
            "definition": {"instructions": "Answer briefly.",
                           "tools": [], "workflows": []}})["id"]

    def _submit(self):
        return self.core.dispatch(self.token, "agent.run", {
            "agent_id": self.agent, "input": "say ok", "idempotency_key": "retry-probe"})

    def _flaky_router(self, failures, code="BACKEND_ERROR"):
        """Make the first `failures` model calls raise, then behave normally.

        `BACKEND_ERROR` is the default rather than `DEADLINE_EXCEEDED` because these tests
        are about bounding *retries*, and that code no longer means "transient": it is
        recorded as `timed_out` wherever it surfaces. `test_a_timeout_is_retried_once_and_
        then_reported_as_timed_out` covers the timeout separately.
        """
        router = self.core.platform.router
        state = {"left": failures}
        real = router._model

        def stub(*args, **kwargs):
            if state["left"] > 0:
                state["left"] -= 1
                raise AiosError(code, "stubbed transient failure", details=None)
            return real(*args, **kwargs)

        router._model = stub
        self.addCleanup(setattr, router, "_model", real)
        return state

    def _run_to_completion(self, run_id, limit=900):
        # Dispatch drives the scheduler synchronously, so no explicit tick is needed - but
        # the retry's backoff is a real clock, hence the sleep.
        for _ in range(limit):
            row = self.core.dispatch(self.token, "run.get", {"run_id": run_id})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
                return row
            time.sleep(0.01)
        return self.core.dispatch(self.token, "run.get", {"run_id": run_id})

    def _checkpoint(self, run_id):
        row = self.core.store.db.execute(
            "SELECT checkpoint FROM runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(row["checkpoint"] or "{}")

    def test_an_agent_turn_survives_one_transient_model_failure(self):
        self._flaky_router(1)
        run = self._submit()
        row = self._run_to_completion(run["id"])
        self.assertEqual(row["state"], "succeeded",
                         "one hung call should not end the run")

        phases = [json.loads(data or "{}").get("phase") for (data,) in
                  self.core.store.db.execute(
                      "SELECT data FROM run_events WHERE run_id=? ORDER BY seq",
                      (run["id"],)).fetchall()]
        self.assertIn("retry", phases,
                      "a retry that happens silently is indistinguishable from luck")

    def test_the_retry_is_recorded_in_the_checkpoint_so_a_resume_repeats_nothing(self):
        """A retry held only in a local variable resets to attempt one after a restart."""
        self._flaky_router(2)  # exhausts MAX_MODEL_ATTEMPTS, so the state stays parked
        run = self._submit()
        checkpoint = {}
        for _ in range(900):
            row = self.core.dispatch(self.token, "run.get", {"run_id": run["id"]})
            checkpoint = self._checkpoint(run["id"])
            if checkpoint.get("pending_attempt"):
                break
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
                break
            time.sleep(0.01)
        self.assertEqual(checkpoint.get("pending_attempt"), 1,
                         "the pending attempt must survive into the checkpoint")
        self.assertGreater(checkpoint.get("not_before", 0), 0,
                           "the backoff must be persisted, not held on the stack")

    def test_a_second_failure_still_fails_the_run(self):
        """Bounded means bounded: a retry must not become an unbounded loop."""
        self._flaky_router(MAX_MODEL_ATTEMPTS + 2)
        run = self._submit()
        row = self._run_to_completion(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "BACKEND_ERROR")

    def test_a_timeout_is_retried_once_and_then_reported_as_timed_out(self):
        """A deadline gets its one retry like any other transient failure.

        It must also land on `timed_out` wherever it surfaces. A run whose model call ran
        out of time was previously recorded as `failed` about half the time, depending on
        which of two equivalent clocks noticed first.
        """
        self._flaky_router(MAX_MODEL_ATTEMPTS + 2, code="DEADLINE_EXCEEDED")
        run = self._submit()
        row = self._run_to_completion(run["id"])
        self.assertEqual(row["state"], "timed_out", row.get("error"))
        self.assertEqual(row["error"]["code"], "DEADLINE_EXCEEDED")

    def test_a_deterministic_rejection_is_never_retried(self):
        """Retrying a refusal only delays the answer the caller needs to hear."""
        self._flaky_router(1, code="QUOTA_EXCEEDED")
        run = self._submit()
        row = self._run_to_completion(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "QUOTA_EXCEEDED")
        checkpoint = self._checkpoint(run["id"])
        self.assertNotIn("pending_attempt", checkpoint,
                         "a refused error must not leave a retry pending")


if __name__ == "__main__":
    unittest.main()



