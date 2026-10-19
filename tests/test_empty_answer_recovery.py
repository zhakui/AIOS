"""A call that spends its whole budget on reasoning is not a truncation.

The resume path cannot help here: there is no text to continue from, only an empty answer
and a bill. Before this batch the run died, and the message told the operator to "raise
max_tokens" - the one thing the run could have done for itself.

The recovery is opt-in (`empty_retries`) because it costs money the caller did not
explicitly authorise, and it is bounded because each retry doubles the budget. These tests
are stub-driven: no live provider is involved, so the failure is produced by a backend that
reports the exact usage a reasoning model reports.
"""
import json
import tempfile
import unittest
from pathlib import Path

from aios.infra.errors import AiosError
from aios.infra.truncation import classify
from tests.test_long_output import LongOutputCase, ScriptedBackend, text_of

PROMPT = "回答一个问题"

# Mechanical, deterministic output: one number per line, nothing to reason about. Used to
# produce a truncation with real content, which the reasoning model will not do on a question
# it can think about.
MECHANICAL = "列出从 1 到 60 的所有整数，每行一个数字，只输出数字。"


class EmptyAnswerBackend(ScriptedBackend):
    """A backend whose first calls think until the budget runs out and produce nothing.

    The usage shape matters: `completion_tokens == max_tokens` with
    `reasoning_tokens == max_tokens` is what `_require_content` reads to decide that the
    budget went on thinking rather than on an answer.
    """

    name = "empty-then-answers"
    capabilities = frozenset({"generation", "embedding"})

    def __init__(self, empty_calls=1, answers=None):
        super().__init__(answers=answers or ["An answer that fits."])
        self.empty_calls = empty_calls
        self.max_tokens_seen = []

    def generate(self, prompt, max_tokens, timeout, reasoning_effort=None):
        self.max_tokens_seen.append(max_tokens)
        if len(self.max_tokens_seen) <= self.empty_calls:
            return {"text": "", "model": "m", "backend": self.name, "simulated": True,
                    "finish_reason": "length",
                    "usage": {"completion_tokens": max_tokens,
                              "completion_tokens_details": {"reasoning_tokens": max_tokens}}}
        return super().generate(prompt, max_tokens, timeout, reasoning_effort)


PROFILE = {"model_profile": "default"}


def workflow_request(extra):
    return {"prompt": PROMPT, **PROFILE, **extra}


class EmptyAnswerRecoveryTests(LongOutputCase):
    def empty_workflow(self, core, label, extra):
        return self.workflow({
            "nodes": [{"id": "p", "kind": "model", "params": workflow_request(extra)}],
            "output": {"$ref": "steps.p.text"}})

    def test_an_answerless_call_is_retried_with_double_the_budget(self):
        """The whole point: "raise max_tokens" happens inside the run, not after it."""
        backend = EmptyAnswerBackend(empty_calls=1)
        core = self.platform(backend, resources={"max_tokens": 131072})
        wf = self.empty_workflow(core, "a", {"max_tokens": 512, "empty_retries": 2})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertIn("An answer", text_of(row))
        # The first call thought itself empty at 512; the retry got 1024.
        self.assertEqual(backend.max_tokens_seen[:2], [512, 1024])
        events = self.events(run["id"], "model.empty_retried")
        self.assertEqual(len(events), 1)
        payload = json.loads(events[0]["data"])
        self.assertEqual(payload["from_max_tokens"], 512)
        self.assertEqual(payload["to_max_tokens"], 1024)
        self.assertEqual(payload["reasoning_tokens"], 512)

    def test_the_records_are_bounded_and_then_the_real_error_surfaces(self):
        """A model that always thinks itself empty must not become an infinite retry."""
        backend = EmptyAnswerBackend(empty_calls=99)
        core = self.platform(backend, resources={"max_tokens": 131072})
        wf = self.empty_workflow(core, "b", {"max_tokens": 512, "empty_retries": 2})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "failed")
        # Three calls: the original plus two retries, then the provider's own error.
        self.assertEqual(len(backend.max_tokens_seen), 3)
        self.assertEqual(backend.max_tokens_seen, [512, 1024, 2048])
        self.assertEqual(len(self.events(run["id"], "model.empty_retried")), 2)

    def test_the_retry_stops_at_the_profiles_ceiling(self):
        """More room stops existing at the ceiling, and the retry has to stop with it."""
        backend = EmptyAnswerBackend(empty_calls=99)
        backend.max_output_tokens = 2048
        core = self.platform(backend, resources={"max_tokens": 131072})
        wf = self.empty_workflow(core, "c", {"max_tokens": 1024, "empty_retries": 3})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "failed")
        # 1024 -> 2048 is the last raise the ceiling allows, so there is exactly one retry.
        self.assertEqual(backend.max_tokens_seen, [1024, 2048])
        self.assertEqual(len(self.events(run["id"], "model.empty_retried")), 1)

    def test_the_retry_is_opt_in(self):
        """Default behaviour is unchanged: an empty answer still fails straight away."""
        backend = EmptyAnswerBackend(empty_calls=1)
        core = self.platform(backend, resources={"max_tokens": 131072})
        wf = self.empty_workflow(core, "d", {"max_tokens": 512})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(backend.max_tokens_seen, [512])
        self.assertEqual(self.events(run["id"], "model.empty_retried"), [])

    def test_an_out_of_range_declaration_is_refused(self):
        """An over-large `empty_retries` is refused where the value is actually used.

        Checked at that point rather than at registration because registration never runs the
        model - a workflow declaring `empty_retries: 9` can be registered, listed and inspected
        without the value being read at all. Refusing it at the call is what makes the failure
        actionable, and it costs no budget to reach.
        """
        backend = EmptyAnswerBackend(empty_calls=1)
        core = self.platform(backend, resources={"max_tokens": 131072})
        wf = self.empty_workflow(core, "e", {"max_tokens": 512, "empty_retries": 9})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertIn("empty_retries", str(row["error"]))
        self.assertIn("INVALID_ARGUMENT", str(row["error"]))
        self.assertEqual(backend.max_tokens_seen, [],
                         "a refused value must not reach the model at all")

    def test_a_non_empty_failure_is_not_retried(self):
        """The recovery is for one specific failure, not a general retry loop."""
        class AlwaysFails(ScriptedBackend):
            def generate(self, prompt, max_tokens, timeout, reasoning_effort=None):
                raise RuntimeError("upstream refused")

        core = self.platform(AlwaysFails())
        wf = self.empty_workflow(core, "f", {"max_tokens": 512, "empty_retries": 3})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(self.events(run["id"], "model.empty_retried"), [])


class EmptyAnswerClassifyTests(unittest.TestCase):
    """The two failure modes must stay distinguishable, or the wrong recovery fires."""

    def test_an_empty_answer_is_not_a_truncation(self):
        """Nothing to continue from, so `classify` must not lead the resume path in."""
        verdict = classify("", "length", completion_tokens=4096)
        self.assertTrue(verdict["truncated"], "an empty length finish is still a truncation")
        # But it is not the case the resume can serve: the resume needs text to carry.
        self.assertEqual(verdict["break_at"], 0)

    def test_a_partial_answer_is_a_truncation(self):
        verdict = classify("## A\nhalf a report", "length", completion_tokens=4096)
        self.assertTrue(verdict["truncated"])
        self.assertGreater(verdict["break_at"], 0)


class EmptyThenTextBackend(ScriptedBackend):
    """Round 1 truncates with real text; round 2 answers with nothing at all.

    A list of `(text, finish_reason)` pairs, consumed one per call, so a test states the exact
    sequence it needs instead of relying on a pattern the stub might interpret differently.
    """

    name = "empty-continuation"
    capabilities = frozenset({"generation", "embedding"})

    def __init__(self, rounds):
        super().__init__()
        self.rounds = list(rounds)

    def generate(self, prompt, max_tokens, timeout, reasoning_effort=None):
        body = self._plain(prompt)
        self.calls.append({"prompt": body, "max_tokens": max_tokens,
                           "reasoning_effort": reasoning_effort})
        if not self.rounds:
            self.rounds = [("An answer that fits.", "stop")]
        text, reason = self.rounds.pop(0)
        return {"text": text, "model": "scripted", "backend": self.name,
                "simulated": True, "finish_reason": reason,
                "usage": {"completion_tokens": max_tokens,
                          "completion_tokens_details": {"reasoning_tokens": 0}}}


class ResumeEmptyTests(LongOutputCase):
    """A failed recovery must not discard the answer it was recovering."""

    def _run(self, rounds, max_tokens=64, resume=2):
        backend = EmptyThenTextBackend(rounds)
        core = self.platform(backend)
        wf = self.workflow({
            "nodes": [{"id": "p", "kind": "model",
                       "params": {"prompt": MECHANICAL, "max_tokens": max_tokens,
                                  "max_resume": resume}}],
            "output": {"$ref": "steps.p.text"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        return core, self.drain(run["id"])

    def test_an_empty_continuation_keeps_the_partial_answer(self):
        """Observed live: the continuation of a mechanical list came back empty.

        The rounds before it produced real, paid-for text. Raising an error here would trade
        a partial answer for none at all, so the stitched text is returned marked degraded.
        """
        core, row = self._run([("1\n2\n3\n4\n5\n", "length"), ("", "length")])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertIn("1", text_of(row))
        self.assertTrue(self.events(row["id"], "model.resume_empty"))

    def test_the_degradation_is_recorded(self):
        core, row = self._run([("1\n2\n3\n4\n5\n", "length"), ("", "length")])
        events = self.events(row["id"], "model.resume_empty")
        self.assertTrue(events, "the degradation was not recorded")
        self.assertGreater(json.loads(events[0]["data"])["kept_chars"], 0)

    def test_a_continuation_that_answers_closes_normally(self):
        """The ordinary path is unchanged: a continuation that works, wins."""
        core, row = self._run([("1\n2\n3\n", "length"), ("4\n5\n6\n", "stop")])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual(text_of(row).strip(), "1\n2\n3\n4\n5\n6")
        self.assertEqual(self.events(row["id"], "model.resume_empty"), [])


if __name__ == "__main__":
    unittest.main()
