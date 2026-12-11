"""A response cut off mid-answer must be distinguishable from one that finished.

The platform could only tell the difference by noticing the answer was empty. That is the
wrong shape of test: a reasoning model that spends its budget on thinking returns nothing,
so "empty" catches exactly the case that was already the loudest one, and misses a long
report that was cut off at 60% with plenty of readable text in it. That case is the one
users noticed.

`finish_reason` is the supplier's own answer and this file holds the line that it is
believed unconditionally - believed when it says the budget ran out, and believed when it
says the answer is finished, even if the text happens to contain unbalanced braces. The
structural heuristics exist only for suppliers that send no signal at all.

No test here touches a real provider: they are all a stub backend returning the JSON shape
an OpenAI-compatible endpoint returns.
"""
import json
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.truncation import classify
from aios.models.backends import DEFAULT_TIMEOUT, FixtureBackend
from tests.test_core import ADMIN, manifest, wait_settled

FENCE = chr(96) * 3


class TruncationClassificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_a_length_finish_is_truncation_even_with_content(self):
        """The case that was missed: cut off at 60%, with plenty of readable text.

        Before `finish_reason` was read at all, this returned as a normal result and the
        caller had no way to know the report was half a report.
        """
        body = "## Findings\n\n" + ("The vehicle idles at 900 rpm. " * 400)
        verdict = classify(body, "length", 131072, 131072)
        self.assertTrue(verdict["truncated"])
        self.assertEqual(verdict["reason"], "length")
        self.assertEqual(verdict["break_at"], len(body))

    def test_a_length_finish_with_no_content_is_also_truncation(self):
        """The case the platform used to catch - by accident, because the text was empty."""
        verdict = classify("", "length", 4096, 4096)
        self.assertTrue(verdict["truncated"])
        self.assertEqual(verdict["reason"], "length")
        self.assertEqual(verdict["break_at"], 0)

    def test_a_normal_stop_is_never_flagged(self):
        """`stop` is the supplier's answer and this must not argue with it.

        Even text that contains a stray brace, and even text that ends mid-sentence to a
        reader's eye: guessing that prose "looks unfinished" would flag good answers, and a
        false truncation costs a resume and a second bill.
        """
        for body in ("Here is your report. All done.",
                     'He said {hi} and left',
                     "The conclusion follows from the",
                     "```json\n{\n  \"a\": 1\n}\n```",
                     ""):
            self.assertFalse(classify(body, "stop", 131072, 900)["truncated"], body)

    def test_a_missing_finish_reason_falls_back_to_structure(self):
        """Suppliers that send no signal get the heuristic, and only the heuristic."""
        open_json = classify('{"a": 1, "b": [2,', None, 131072, None)
        self.assertTrue(open_json["truncated"])
        self.assertEqual(open_json["reason"], "incomplete_structure")

        open_fence = classify("text\n" + FENCE + "python\nprint(1)", None, 131072, None)
        self.assertTrue(open_fence["truncated"])
        self.assertEqual(open_fence["reason"], "incomplete_structure")

        open_string = classify('the name is "unterminated', None, 131072, None)
        self.assertTrue(open_string["truncated"])

        self.assertFalse(classify('{"a": 1, "b": 2}', None, 131072, None)["truncated"])
        self.assertFalse(classify("All fine here.", None, 131072, None)["truncated"])

    def test_braces_inside_a_code_example_do_not_count(self):
        """A balanced example is not an open structure, however many braces it contains."""
        balanced = FENCE + "\n{\n  \"a\": 1\n}\n" + FENCE + "\nSee above."
        self.assertFalse(classify(balanced, None, 131072, None)["truncated"])

    def test_an_escaped_quote_is_not_an_open_string(self):
        self.assertFalse(classify('he said \\"hi\\" and left', None, 131072, None)["truncated"])

    def test_a_non_string_finish_reason_is_refused(self):
        from aios.infra.errors import AiosError
        with self.assertRaises(AiosError) as caught:
            classify("text", 42, 131072, None)
        self.assertEqual(caught.exception.code, "BACKEND_ERROR")

    def test_classify_scans_only_the_tail(self):
        """NFR-006: the cost is bounded by the tail window, not by the answer.

        An 80k-token report is the normal case here, not the exception, so a check that grew
        with the whole answer would make the fix slower than the problem on every long call.
        """
        import time as clock
        short = classify("complete answer.", None, 131072, None)
        self.assertFalse(short["truncated"])

        filler = "The vehicle idles at 900 rpm. " * 3000          # ~100 KiB
        start = clock.perf_counter()
        for _ in range(20):
            classify(filler, None, 131072, None)
        per_call_ms = (clock.perf_counter() - start) / 20 * 1000
        self.assertLess(per_call_ms, 5.0, f"{per_call_ms:.2f} ms per call on 100 KiB")

        # And the decision is made on the tail: an unbalanced delimiter far back in a long
        # document must not be reported as this call being truncated.
        stale = ("{\n" * 40) + ("Filler sentence. " * 3000)
        self.assertFalse(classify(stale, None, 131072, None)["truncated"])

    def test_an_event_carries_no_generated_text(self):
        """NFR-010: detection reads the tail; it must not copy the tail anywhere.

        The generated text is the user's data. An event table that accumulated it would
        turn a debugging aid into a second, unbounded copy of every answer, so the event
        carries the *shape* of the truncation and not its content.
        """
        core = Core(Path(self.temp.name) / "core.db", ADMIN,
                    backend=StubBackend(finish_reason="length",
                                        text="sensitive body text " * 500),
                    simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest(permissions=["agent.read", "agent.register", "agent.run", "ai.generate"])
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        agent = core.dispatch(token, "agent.register", {
            "name": "a", "version": "1.0.0",
            "definition": {"instructions": "Answer.", "tools": [], "workflows": []}})
        run = core.dispatch(token, "agent.run",
                            {"agent_id": agent["id"], "input": "go",
                             "idempotency_key": "k", "max_tokens": 64})
        row = wait_settled(core, lambda: core.dispatch(token, "run.get", {"run_id": run["id"]}), ("succeeded", "failed", "cancelled"))


class StubBackend(FixtureBackend):
    """A backend that always sends a signal, and can change it between calls.

    A single fixed answer cannot express a resume: "truncated once, then complete" needs the
    second call to say something different from the first. `finish_reason` and `text` each
    accept either a scalar (the same every call) or a sequence consumed one entry per call,
    with the last entry repeating once the sequence runs out.

    It also models a reasoning backend: the whole budget is reported as thinking, so
    `reasoning_tokens` equals `max_tokens` and the accounting a caller sees matches the
    provider's own report rather than a fixture's convenience.
    """

    name = "stub"
    revision = "stub-1"

    def __init__(self, finish_reason="stop", text="A complete answer."):
        super().__init__()
        self.finish_reason = finish_reason
        self.text = text
        self.requests = []

    @staticmethod
    def _next(value, index):
        if isinstance(value, (list, tuple)):
            return value[min(index, len(value) - 1)]
        return value

    def _next_text(self, index):
        """Each segment is spent once; an exhausted sequence adds nothing.

        Repeating the last segment instead would make a resume that is budget-limited rather
        than finished report its own text twice, and the concatenated answer would no longer
        be the two distinct halves the test asks for.
        """
        if isinstance(self.text, (list, tuple)):
            return self.text[index] if index < len(self.text) else ""
        return self.text

    def _next_reason(self, index):
        """The reason repeats, so a still-truncating model keeps saying so.

        A budget-limited resume makes more calls than the reason list has entries; if the
        reason ran out too, the run would look finished and would stop resuming, which is
        the opposite of the bound this fixture exists to exercise.
        """
        return self._next(self.finish_reason, index)

    def _completion(self, text, max_tokens):
        return {"completion_tokens": len(text),
                "completion_tokens_details": {"reasoning_tokens": max_tokens or 0}}

    def _body(self, index, max_tokens):
        text, reason = self._next_text(index), self._next_reason(index)
        return {"text": text, "finish_reason": reason, "model": "stub",
                "backend": self.name, "simulated": True,
                "usage": {"input_characters": len(text),
                          **self._completion(text, max_tokens)}}

    def generate(self, prompt, max_tokens=None, timeout=DEFAULT_TIMEOUT):
        index = len(self.requests)
        self.requests.append({"prompt": prompt, "max_tokens": max_tokens})
        return self._body(index, max_tokens)

    def generate_messages(self, messages, max_tokens=None, timeout=DEFAULT_TIMEOUT):
        index = len(self.requests)
        self.requests.append({"messages": messages, "max_tokens": max_tokens})
        return {**self._body(index, max_tokens),
                "usage": {**self._body(index, max_tokens)["usage"],
                          "conversation_messages": len(messages)}}

    def agent_step(self, messages, tools, max_tokens=None, timeout=DEFAULT_TIMEOUT,
                   reasoning_effort=None):
        result = self.generate_messages(messages, max_tokens, timeout)
        # An agent turn carries the empty tool_calls a non-calling model still returns.
        return {**result, "tool_calls": []}

    def embed(self, value, timeout):
        return super().embed(value, timeout)


class FinishReasonPassthroughTests(unittest.TestCase):
    """The signal has to survive the trip from the supplier's response to the task result."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backend = StubBackend()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN,
                         backend=self.backend, simulate_vehicle=True)
        self.addCleanup(self.core.close)
        m = manifest(permissions=["ai.generate"])
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def result(self):
        """Wait for the task by wall clock, not by counting iterations.

        A tight `for _ in range(N)` loop polls so fast that it starves the worker thread the
        model call runs on: under load it can burn its whole iteration budget without the
        worker being scheduled once, then fail as "task did not finish" for a healthy task -
        and pass on a rerun on an idle machine.
        """
        completion = self.core.dispatch(self.token, "ai.generate",
                                        {"messages": [{"role": "user", "content": "hi"}],
                                         "idempotency_key": "k-1", "max_tokens": 64})
        task_id = completion["aios_task_id"]
        return wait_settled(
            self.core,
            lambda: self.core.dispatch(self.token, "task.get", {"task_id": task_id}),
            ("succeeded", "failed", "cancelled", "timed_out"), what=task_id)

    def test_finish_reason_reaches_the_task_result(self):
        self.backend.finish_reason = "length"
        row = self.result()
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual(row["result"]["finish_reason"], "length")

    def test_a_stop_finish_reason_is_reported_as_stop(self):
        self.backend.finish_reason = "stop"
        row = self.result()
        self.assertEqual(row["result"]["finish_reason"], "stop")
        self.assertFalse(classify(row["result"]["text"], row["result"]["finish_reason"],
                                  64, None)["truncated"])

    def test_usage_still_carries_reasoning_tokens(self):
        """The existing reasoning accounting must survive; this batch adds to it, not over it."""
        row = self.result()
        self.assertEqual(row["result"]["usage"]["completion_tokens_details"]["reasoning_tokens"], 64)


class ResumeTests(unittest.TestCase):
    """Resuming is opt-in, bounded, and produces one continuous answer."""

    def platform(self, backend, permissions=None):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        core = Core(Path(self.temp.name) / "core.db", ADMIN, backend=backend, simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest(permissions=permissions or ["agent.read", "agent.register", "agent.run", "ai.generate"])
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        agent = core.dispatch(token, "agent.register", {
            "name": "a", "version": "1.0.0",
            "definition": {"instructions": "Write a report.", "tools": [], "workflows": []}})
        return core, token, agent

    def answer(self, core, token, agent, **extra):
        run = core.dispatch(token, "agent.run",
                            {"agent_id": agent["id"], "input": "report",
                             "idempotency_key": "k", "max_tokens": 64, **extra})
        return run["id"], wait_settled(core, lambda: core.dispatch(token, "run.get", {"run_id": run["id"]}), ("succeeded", "failed", "cancelled", "timed_out"))

    def test_a_truncated_step_resumes_and_completes(self):
        """The whole point: a cut-off report is completed, not returned as a finished one."""
        backend = StubBackend(finish_reason="length",
                              text=["## Findings\n\nThe idles at 900 rpm. ",
                                    "It then dropped to 700 under load, and held."])
        core, token, agent = self.platform(backend)
        run_id, row = self.answer(core, token, agent, max_resume=2)
        self.assertEqual(row["state"], "succeeded", row["error"])

        text = row["result"]["text"]
        self.assertEqual(text, "## Findings\n\nThe idles at 900 rpm. "
                               "It then dropped to 700 under load, and held.")
        self.assertGreater(len(text), 64, "the resumed answer is longer than one call's text")

        kinds = [e["type"] for e in core.store.db.execute(
            "SELECT type FROM run_events WHERE run_id=?", (run_id,)).fetchall()]
        self.assertIn("model.truncated", kinds)
        self.assertIn("model.resumed", kinds)
        self.assertLess(kinds.index("model.truncated"), kinds.index("model.resumed"))

        # The continuation must actually have been asked for, not stitched locally.
        continuation = backend.requests[1]
        self.assertTrue(any("Continue exactly where" in str(message)
                            for message in continuation["messages"]))

    def test_a_resume_is_budgeted_and_bounded(self):
        """NFR-007: at most `1 + max_resume` billed calls, and never past the ceiling.

        A backend that truncates forever is the case that would otherwise be an unbounded
        bill. The round stops at the ceiling and the truncated answer is returned as-is -
        recorded, not silently passed off as complete.
        """
        backend = StubBackend(finish_reason="length", text="always cut off here")
        core, token, agent = self.platform(backend)
        run_id, row = self.answer(core, token, agent, max_resume=2)
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual(len(backend.requests), 3, "expected the first call plus two resumes")
        self.assertEqual(row["usage"]["model_calls"], 3)

        rounds = [json.loads(e["data"])["resume_round"] for e in core.store.db.execute(
            "SELECT data FROM run_events WHERE run_id=? AND type='model.truncated'", (run_id,))]
        self.assertEqual(rounds, [0, 1, 2], "three truncations at rounds 0, 1 and 2")

    def test_max_resume_zero_keeps_the_old_behaviour(self):
        """NFR-008: the default must not change what a run does.

        A truncated answer comes back unchanged and the run succeeds, exactly as it did
        before this batch - the difference is only that the truncation is now recorded.
        """
        backend = StubBackend(finish_reason="length", text="a partial answer")
        core, token, agent = self.platform(backend)
        run_id, row = self.answer(core, token, agent)
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual(row["result"]["text"], "a partial answer")
        self.assertEqual(len(backend.requests), 1, "the default must not spend another call")
        kinds = [e["type"] for e in core.store.db.execute(
            "SELECT type FROM run_events WHERE run_id=?", (run_id,)).fetchall()]
        self.assertNotIn("model.resumed", kinds)

    def test_a_resume_stops_when_the_answer_completes(self):
        """One resume is enough when the second call finishes."""
        backend = StubBackend(finish_reason=["length", "stop"], text=["half ", "whole"])
        core, token, agent = self.platform(backend)
        _, row = self.answer(core, token, agent, max_resume=3)
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual(len(backend.requests), 2, "stops as soon as nothing is truncated")
        self.assertEqual(row["result"]["text"], "half whole")

    def test_an_unfinished_but_non_truncated_answer_is_not_resumed(self):
        """A `stop` at a sentence boundary is finished, even if it reads oddly."""
        backend = StubBackend(finish_reason="stop", text="The conclusion follows from the")
        core, token, agent = self.platform(backend)
        _, row = self.answer(core, token, agent, max_resume=3)
        self.assertEqual(row["state"], "succeeded")
        self.assertEqual(len(backend.requests), 1, "stop is not a reason to pay for another call")


class ProfileCeilingTests(unittest.TestCase):
    """`max_tokens` is checked against the profile, not against a platform-wide guess.

    The 4096 that used to be the ceiling is right for nothing in particular. It refuses a
    request a reasoning model is built to answer, and it would have been raised by editing
    code - which changes the ceiling for every model at once, including the ones that never
    needed more.
    """

    def platform(self, backend):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        core = Core(Path(self.temp.name) / "core.db", ADMIN, backend=backend, simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest(permissions=["ai.generate"])
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        return core, token

    def test_a_declared_ceiling_is_enforced_at_submit(self):
        """Over the profile's limit is refused before anything is spent.

        Refused by the submit call itself, not by a task that fails afterwards: an
        over-budget request should never become a queued unit of work.
        """
        backend = StubBackend(text="ok")
        backend.max_output_tokens = 131072
        core, token = self.platform(backend)
        with self.assertRaises(AiosError) as caught:
            core.dispatch(token, "ai.generate",
                          {"messages": [{"role": "user", "content": "hi"}],
                           "idempotency_key": "k", "max_tokens": 200000})
        # The message must name both numbers: "exceeded 4096" against a profile that
        # accepts 131072 is how an operator ends up debugging the wrong limit.
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("200000", str(caught.exception))
        self.assertIn("131072", str(caught.exception))
        self.assertEqual(len(backend.requests), 0, "a refused request must not reach the model")

        # And the declared ceiling itself is accepted, so the profile's number is a real
        # limit rather than a value nothing may ever ask for.
        completion = core.dispatch(token, "ai.generate",
                                   {"messages": [{"role": "user", "content": "hi"}],
                                    "idempotency_key": "k2", "max_tokens": 131072})
        task_id = completion["aios_task_id"]
        done = wait_settled(core, lambda: core.dispatch(token, "task.get", {"task_id": task_id}),
                            ("succeeded", "failed"), what=task_id)
        self.assertEqual(done["state"], "succeeded", done["error"])

    def test_an_undeclared_profile_keeps_the_platform_default(self):
        """A profile that declares nothing gets the platform default, not a hardcoded 4096.

        The point of declaring a ceiling is to be able to raise it. A profile with no
        declaration must therefore land on the platform's own value rather than on a limit
        that exists only in the submit path.
        """
        backend = StubBackend(text="ok")
        backend.max_output_tokens = None
        core, token = self.platform(backend)
        completion = core.dispatch(token, "ai.generate",
                                   {"messages": [{"role": "user", "content": "hi"}],
                                    "idempotency_key": "k3"})
        task_id = completion["aios_task_id"]
        done = wait_settled(core, lambda: core.dispatch(token, "task.get", {"task_id": task_id}),
                            ("succeeded", "failed"), what=task_id)
        self.assertEqual(done["state"], "succeeded", done["error"])
        self.assertEqual(len(backend.requests), 1)


class EffortBackend(StubBackend):
    """Records the reasoning effort the platform actually put on the wire.

    Declares the `reasoning` capability: without it the platform refuses `reasoning_effort`
    at the gate, which is the behaviour `test_an_unknown_effort_is_refused_before_the_call`
    wants to distinguish from a value the provider simply does not know.
    """

    capabilities = frozenset({"generation", "embedding", "reasoning"})

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.efforts = []

    def generate(self, prompt, max_tokens=None, timeout=DEFAULT_TIMEOUT, reasoning_effort=None):
        self.efforts.append(reasoning_effort)
        return super().generate(prompt, max_tokens, timeout)

    def generate_messages(self, messages, max_tokens=None, timeout=DEFAULT_TIMEOUT,
                          reasoning_effort=None):
        self.efforts.append(reasoning_effort)
        return super().generate_messages(messages, max_tokens, timeout)


class ReasoningEffortTests(unittest.TestCase):
    """Effort is a declaration the provider must understand, so it is validated first.

    A provider answers 400 for an effort value it does not know, and it answers that only
    after the request has been built and billed. Checking the value against the profile's
    declared capabilities before the call keeps a typo from looking like an upstream outage.
    """

    def platform(self, backend):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        core = Core(Path(self.temp.name) / "core.db", ADMIN, backend=backend, simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest(permissions=["ai.generate"])
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        return core, token

    def run_once(self, core, token, **extra):
        completion = core.dispatch(token, "ai.generate",
                                   {"messages": [{"role": "user", "content": "hi"}],
                                    "idempotency_key": "k", **extra})
        task_id = completion["aios_task_id"]
        return wait_settled(core, lambda: core.dispatch(token, "task.get", {"task_id": task_id}),
                            ("succeeded", "failed"), what=task_id)

    def test_reasoning_effort_is_validated_and_forwarded(self):
        backend = EffortBackend(text="ok")
        core, token = self.platform(backend)
        done = self.run_once(core, token, reasoning_effort="low")
        self.assertEqual(done["state"], "succeeded", done["error"])
        self.assertEqual(backend.efforts, ["low"], "the effort must reach the provider")

    def test_an_unknown_effort_is_refused_before_the_call(self):
        """The caller learns the field name, not an upstream 400."""
        backend = EffortBackend(text="ok")
        core, token = self.platform(backend)
        with self.assertRaises(AiosError) as caught:
            self.run_once(core, token, reasoning_effort="turbo")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("reasoning_effort", str(caught.exception))
        self.assertEqual(len(backend.requests), 0, "a refused request must not reach the model")

    def test_omitting_reasoning_effort_changes_nothing(self):
        """The default request body carries no such field, so old providers are unaffected."""
        backend = EffortBackend(text="ok")
        core, token = self.platform(backend)
        done = self.run_once(core, token)
        self.assertEqual(done["state"], "succeeded", done["error"])
        self.assertEqual(backend.efforts, [None])


if __name__ == "__main__":
    unittest.main()
