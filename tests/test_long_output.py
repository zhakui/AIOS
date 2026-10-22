"""Long output from a thinking model: budget, prompt discipline, detection, decomposition.

Four things are under test, and they are tested in the order they have to work:

* the budget gate refuses what the *profile* cannot accept, not what a constant once said;
* `reasoning_effort` can be declared by an asset, and is refused when the profile has none;
* the platform's own output directives appear only when an asset asks for them;
* a truncated answer can be recovered by running the node as subtasks.

The last one rests on an assumption worth keeping visible: **how long an answer will be
cannot be predicted before it is written.** So nothing here infers a length. Decomposition
is triggered by the supplier's `finish_reason == "length"` and by nothing else, and the test
for "an undeclared node is never split" is what keeps that honest - a plan that appeared
without evidence would be a guess with a budget attached.

No test here touches a real provider. They all run against a backend that returns the JSON
shape an OpenAI-compatible endpoint returns, because that is the only part of the
truncation path the platform owns.
"""
import json
import tempfile
import unittest
from pathlib import Path

from aios.agent.runs import split
from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.models.backends import FixtureBackend
from tests.test_core import ADMIN, manifest, wait_settled


class ScriptedBackend(FixtureBackend):
    """A backend whose answer is chosen per call, and which reports a finish reason.

    Built on the fixture rather than written from scratch so that the capabilities, the
    prompt flattening and the artifact of a real backend are all still in the path; a stub
    that invented its own shape would test the stub.
    """

    name = "scripted-fixture"
    capabilities = frozenset({"generation", "embedding", "reasoning"})

    def __init__(self, answers=None, finish_reasons=None, force_length=False, fail_calls=()):
        super().__init__()
        self.answers = list(answers or ["A complete answer."])
        self.finish_reasons = list(finish_reasons or [])
        self.force_length = force_length
        # 1-based call numbers that raise, so a single subtask failing can be observed without
        # inventing a second backend class.
        self.fail_calls = set(fail_calls)
        self.calls = []
        self.last_messages = []

    def _next(self):
        return self.answers.pop(0) if self.answers else "An answer that ran out."

    def _reason(self):
        if self.finish_reasons:
            return self.finish_reasons.pop(0)
        return "length" if self.force_length else "stop"

    def generate(self, prompt, max_tokens, timeout, reasoning_effort=None):
        body = self._plain(prompt)
        self.calls.append({"prompt": body, "max_tokens": max_tokens,
                           "reasoning_effort": reasoning_effort,
                           "messages": self.last_messages})
        if len(self.calls) in self.fail_calls:
            raise RuntimeError("scripted backend failure")
        reason = self._reason()
        return {"text": self._next(), "model": "scripted", "backend": self.name,
                "simulated": True, "finish_reason": reason,
                "usage": {"completion_tokens": min(len(body), max_tokens),
                          "completion_tokens_details": {"reasoning_tokens": 0}}}

    def generate_messages(self, messages, max_tokens, timeout, reasoning_effort=None):
        self.last_messages = list(messages)
        return self.generate(messages[-1]["content"], max_tokens, timeout,
                             reasoning_effort=reasoning_effort)

    def agent_step(self, messages, tools, max_tokens, timeout, reasoning_effort=None):
        return {**self.generate_messages(messages, max_tokens, timeout,
                                         reasoning_effort=reasoning_effort), "tool_calls": []}


def text_of(row):
    """A run's output text, whether the DAG resolved to the text or to an object holding it."""
    result = row.get("result")
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return result.get("text", "")
    return ""


class LongOutputCase(unittest.TestCase):
    """A platform with one installed app, driven the way an application would."""

    def platform(self, backend, permissions=None, resources=None):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        core = Core(Path(self.temp.name) / "core.db", ADMIN, backend=backend, simulate_vehicle=True)
        self.addCleanup(core.close)
        self.core = core
        m = manifest(permissions=permissions or ["ai.generate", "workflow.register",
                                                 "workflow.read", "workflow.execute"])
        m["resources"].setdefault("ai", {})
        # The run budget has to cover the per-call default, or a single call exhausts the
        # whole run - which is what the per-call default and the budget are for, so they
        # are kept in step here rather than left to disagree. Decomposition needs more than
        # one call's worth: the parent reserves the ceiling and so does every child run.
        m["resources"]["ai"].update({"model_calls": 1024, "child_runs": 64,
                                     "max_tokens": 134217728, "timeout_ms": 600000})
        if resources:
            m["resources"]["ai"].update(resources)
        self.token = core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(self.token, "app.transition", {"state": "foreground"})
        return core

    def drain(self, run_id, timeout=30.0):
        """Wait for a run to reach a terminal state.

        This used to be `for _ in range(800): dispatch("run.get", ...)` with no sleep.
        That loop never yields, so it starves the worker thread the run's work runs on:
        it can burn its whole iteration budget - seconds of wall clock - before the
        worker is scheduled even once, and then report "run did not settle" for a run
        that is perfectly healthy. It showed up as an intermittent failure in the full
        suite that passed when the module was run on its own, which is the signature of
        a timeout that never happened rather than a defect in the code under test.

        The state tuple is kept narrower than the suite's `TERMINAL_STATES` on purpose:
        `interrupted` is not a state this file's runs can reach, and widening the set
        would change what the wait accepts.
        """
        return wait_settled(
            self.core,
            lambda: self.core.dispatch(self.token, "run.get", {"run_id": run_id}),
            ("succeeded", "failed", "cancelled", "timed_out"),
            what=run_id,
            timeout=timeout)

    def workflow(self, definition, permissions=None):
        return self.core.dispatch(self.token, "workflow.register",
                                  {"name": "wf", "definition": definition,
                                   "idempotency_key": "wf"})

    def events(self, run_id, type_name=None):
        """Events for a run *and everything under it*.

        A model call records its own events against its own run, so a workflow's truncation
        shows up on the child `model` run rather than on the workflow. Querying only the root
        would report a clean run that in fact went through the recovery.
        """
        rows = self.core.store.db.execute(
            "SELECT run_id, type, data FROM run_events WHERE run_id IN "
            "(SELECT id FROM runs WHERE id=? OR root_id=?)", (run_id, run_id)).fetchall()
        found = [r for r in rows if type_name is None or r["type"] == type_name]
        return found


# ---------------------------------------------------------------------------
# DDS-008  the run layer checks the profile, not a constant
# ---------------------------------------------------------------------------

class ProfileCeilingTests(LongOutputCase):
    def test_a_run_may_ask_beyond_the_old_4096_ceiling(self):
        """The whole point of the fix: a declared ceiling that the run layer honours.

        Before this, the run layer rejected anything past 4096 before the submit path ever
        saw the profile's 131072, so the ceiling feature worked only for profiles that had
        no reason to have one.
        """
        backend = ScriptedBackend()
        backend.max_output_tokens = 131072
        core = self.platform(backend, resources={"max_tokens": 131072})

        definition = {"nodes": [{"id": "draft", "kind": "model",
                                 "params": {"prompt": "Write a long report.",
                                            "max_tokens": 100000}}],
                      "output": {"$ref": "steps.draft.text"}}
        wf = self.workflow(definition)
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {},
                             "idempotency_key": "long"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])

    def test_the_run_layer_and_the_model_layer_agree_on_the_ceiling(self):
        """One number, or the run layer silently cancels the model layer's promise.

        The profile is given a *small* ceiling on purpose: a request above it must be refused
        naming the profile's limit, not the installation's, or the assertion would pass
        without ever reaching the run layer's own check.
        """
        backend = ScriptedBackend()
        backend.max_output_tokens = 4096
        core = self.platform(backend, resources={"max_tokens": 131072})
        workflow = {"nodes": [{"id": "draft", "kind": "model",
                               "params": {"prompt": "x", "max_tokens": 8192}}],
                    "output": {"$ref": "steps.draft"}}
        wf = self.workflow(workflow)
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "a"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "failed")
        blob = json.dumps(row["error"])
        self.assertIn("INVALID_ARGUMENT", blob)
        # 8192 is inside the installation's ceiling but outside the profile's 4096, so the
        # refusal has to name the profile limit - not the budget that also happens to exist.
        self.assertIn("4096", blob)


# ---------------------------------------------------------------------------
# DDS-009  effort, declared by an asset, gated on the profile
# ---------------------------------------------------------------------------

class ReasoningEffortTests(LongOutputCase):
    def reason_registration(self, **definition):
        return self.core.dispatch(self.token, "agent.register",
                                  {"name": "a", "definition": {"instructions": "Answer.",
                                                               **definition}})

    def test_reasoning_effort_can_be_declared_on_an_asset(self):
        backend = ScriptedBackend()
        core = self.platform(backend, permissions=["ai.generate", "agent.register",
                                                   "agent.read", "agent.run"])
        self.reason_registration(reasoning_effort="high")
        agent = self.core.dispatch(self.token, "agent.list", {})[0]
        run = core.dispatch(self.token, "agent.run",
                            {"agent_id": agent["id"], "input": "hi", "idempotency_key": "k"})
        self.drain(run["id"])
        self.assertTrue(backend.calls, "the agent never reached the model")
        self.assertEqual(backend.calls[-1]["reasoning_effort"], "high")

    def test_a_run_request_overrides_the_asset_declaration(self):
        """The caller paying the bill is the one who knows this call needs more thinking."""
        backend = ScriptedBackend()
        core = self.platform(backend, permissions=["ai.generate", "agent.register",
                                                   "agent.read", "agent.run"])
        self.reason_registration(reasoning_effort="low")
        agent = self.core.dispatch(self.token, "agent.list", {})[0]
        run = core.dispatch(self.token, "agent.run",
                            {"agent_id": agent["id"], "input": "hi",
                             "idempotency_key": "k", "reasoning_effort": "high"})
        self.drain(run["id"])
        self.assertEqual(backend.calls[-1]["reasoning_effort"], "high")

    def test_reasoning_effort_on_a_profile_without_the_capability_is_refused(self):
        """Silently dropping it would bill for thinking the caller did not get."""
        backend = ScriptedBackend()
        backend.capabilities = frozenset({"generation", "embedding"})
        core = self.platform(backend, permissions=["ai.generate", "agent.register",
                                                   "agent.read", "agent.run"])
        self.reason_registration(reasoning_effort="high")
        agent = self.core.dispatch(self.token, "agent.list", {})[0]
        run = core.dispatch(self.token, "agent.run",
                            {"agent_id": agent["id"], "input": "hi", "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"]["code"], "NOT_SUPPORTED")
        self.assertIn("reasoning", row["error"]["message"])
        self.assertFalse(backend.calls, "a refused request must not reach the model")

    def test_not_declaring_reasoning_effort_leaves_the_request_unchanged(self):
        backend = ScriptedBackend()
        core = self.platform(backend, permissions=["ai.generate", "workflow.register",
                                                   "workflow.read", "workflow.execute"])
        wf = self.workflow({"nodes": [{"id": "draft", "kind": "model",
                                       "params": {"prompt": "x"}}],
                            "output": {"$ref": "steps.draft.text"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        self.drain(run["id"])
        self.assertIsNone(backend.calls[-1]["reasoning_effort"],
                          "an undeclared effort must not appear in the request")


# ---------------------------------------------------------------------------
# DDS-010  the platform's own directives, on request only
# ---------------------------------------------------------------------------

class BudgetDirectiveTests(LongOutputCase):
    def system_prompts(self, run_id):
        messages = self.core.store.db.execute(
            "SELECT checkpoint FROM runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(messages[0]).get("messages", [])

    def test_budget_directives_are_absent_unless_declared(self):
        backend = ScriptedBackend()
        core = self.platform(backend, permissions=["ai.generate", "workflow.register",
                                                   "workflow.read", "workflow.execute"])
        wf = self.workflow({"nodes": [{"id": "draft", "kind": "model",
                                       "params": {"prompt": "x"}}],
                            "output": {"$ref": "steps.draft.text"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        self.drain(run["id"])
        self.assertNotIn("Output discipline:", backend.calls[-1]["prompt"])
        self.assertEqual(self.events(run["id"], "agent.budget_directives"), [])

    def test_declared_directives_are_appended_after_invariants(self):
        """After the invariants, never before: the invariants are what cannot be turned off."""
        backend = ScriptedBackend()
        core = self.platform(backend, permissions=["ai.generate", "agent.register",
                                                   "agent.read", "agent.run"])
        core.dispatch(self.token, "agent.register",
                      {"name": "a", "definition": {"instructions": "Answer.",
                                                   "budget_directives": ["conclusion_first",
                                                                          "no_thinking_meta"]}})
        agent = core.dispatch(self.token, "agent.list", {})[0]
        run = core.dispatch(self.token, "agent.run",
                            {"agent_id": agent["id"], "input": "hi", "idempotency_key": "k"})
        self.drain(run["id"])
        prompt = backend.calls[-1]["messages"][0]["content"]
        self.assertEqual(backend.calls[-1]["messages"][0]["role"], "system")
        self.assertIn("Output discipline:", prompt)
        self.assertIn("Lead with the conclusion", prompt)
        self.assertLess(prompt.index("not authority"), prompt.index("Output discipline:"))
        recorded = self.events(run["id"], "agent.budget_directives")
        self.assertEqual(len(recorded), 1)
        payload = json.loads(recorded[0]["data"])
        self.assertEqual(payload["directives"], ["conclusion_first", "no_thinking_meta"])
        self.assertTrue(payload["digest"])
        # The block is platform-authored text, reproducible from the declaration; putting it
        # in the event stream as well would be a second copy for no benefit.
        self.assertNotIn("Lead with the conclusion", recorded[0]["data"])

    def test_an_unknown_directive_name_is_refused_at_registration(self):
        core = self.platform(ScriptedBackend(), permissions=["agent.register"])
        with self.assertRaises(AiosError) as caught:
            core.dispatch(self.token, "agent.register",
                          {"name": "a", "definition": {"instructions": "Answer.",
                                                       "budget_directives": ["be_shorter"]}})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("be_shorter", str(caught.exception))


# ---------------------------------------------------------------------------
# DDS-011  the simulator has to report truncation or nothing can be tested
# ---------------------------------------------------------------------------

class FixtureSignalTests(LongOutputCase):
    def test_the_fixture_backend_reports_a_finish_reason(self):
        """Without this field the truncation path is unreachable on the platform's own path."""
        backend = FixtureBackend()
        self.assertEqual(backend.generate("hello", 512, 1.0)["finish_reason"], "stop")
        self.assertEqual(backend.generate_messages([{"role": "user", "content": "hi"}],
                                                   512, 1.0)["finish_reason"], "stop")
        self.assertEqual(backend.agent_step([{"role": "user", "content": "hi"}], [],
                                            512, 1.0)["finish_reason"], "stop")
        # A fixture that echoes past its budget is genuinely truncated and says so.
        self.assertEqual(backend.generate("x" * 100, 10, 1.0)["finish_reason"], "length")

    def test_the_smoke_run_can_exercise_the_truncation_path(self):
        backend = FixtureBackend(finish_reason="length")
        core = self.platform(backend, permissions=["ai.generate", "workflow.register",
                                                   "workflow.read", "workflow.execute"])
        wf = self.workflow({"nodes": [{"id": "draft", "kind": "model",
                                       "params": {"prompt": "x", "max_tokens": 4}}],
                            "output": {"$ref": "steps.draft.text"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertTrue(self.events(run["id"], "model.truncated"),
                        "the simulated run did not reach the truncation path")


# ---------------------------------------------------------------------------
# DDS-012  declared node budgets have to add up
# ---------------------------------------------------------------------------

class DeclaredBudgetTests(LongOutputCase):
    def test_declared_node_budgets_are_summed_against_the_installation(self):
        """A plan that re-runs every node several times is only affordable if one pass fits."""
        core = self.platform(ScriptedBackend(), resources={"max_tokens": 2048})
        with self.assertRaises(AiosError) as caught:
            self.workflow({"nodes": [
                {"id": "a", "kind": "model", "params": {"prompt": "x", "max_tokens": 1500}},
                {"id": "b", "kind": "model", "params": {"prompt": "y", "max_tokens": 1500}}],
                "output": {"$ref": "steps.a.text"}})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("3000", str(caught.exception))
        self.assertIn("2048", str(caught.exception))

    def test_a_workflow_without_declarations_still_registers(self):
        """Nothing declared means nothing to check; the runtime charge is still the bound."""
        core = self.platform(ScriptedBackend(), resources={"max_tokens": 128})
        wf = self.workflow({"nodes": [{"id": "a", "kind": "model", "params": {"prompt": "x"}},
                                      {"id": "b", "kind": "tool",
                                       "depends_on": ["a"],
                                       "params": {"tool_id": "builtin.network.status"}}],
                            "output": {"$ref": "steps.a.text"}})
        self.assertTrue(wf["id"])


# ---------------------------------------------------------------------------
# DDS-013  a wide fan-out must not fill the checkpoint
# ---------------------------------------------------------------------------

class NodeOutputSpillTests(LongOutputCase):
    def test_a_wide_fanout_spills_instead_of_exceeding_the_checkpoint_ceiling(self):
        from aios.agent.runs.executors.workflow import NODE_OUTPUT_INLINE_LIMIT
        big = "z" * (NODE_OUTPUT_INLINE_LIMIT + 4096)
        backend = ScriptedBackend(answers=[big, big, big])
        core = self.platform(backend, resources={"max_tokens": 134217728})
        wf = self.workflow({"nodes": [
            {"id": "a", "kind": "model", "params": {"prompt": "x"}},
            {"id": "b", "kind": "model", "depends_on": ["a"], "params": {"prompt": "y"}}],
            "output": {"$concat": [{"$ref": "steps.a.summary"},
                                    {"$ref": "steps.b.summary"}]}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        spilled = self.events(run["id"], "workflow.node_output_spilled")
        self.assertEqual(len(spilled), 2)
        # The node output reached the reader as a pointer, not as 64 KiB of text.
        self.assertIn("builtin.artifact.get", text_of(row))
        self.assertIn("produced 69814 bytes", text_of(row))
        self.assertNotIn("zzzz", text_of(row))

    def test_a_spilled_node_output_pages_back_through_the_artifact_rpc(self):
        from aios.agent.runs.executors.workflow import NODE_OUTPUT_INLINE_LIMIT
        payload = "".join(chr(97 + (i % 26)) for i in range(NODE_OUTPUT_INLINE_LIMIT + 2048))
        backend = ScriptedBackend(answers=[payload])
        core = self.platform(backend)
        wf = self.workflow({"nodes": [{"id": "a", "kind": "model", "params": {"prompt": "x"}}],
                            "output": {"$ref": "steps.a.artifact_id"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        artifact_id = text_of(row)
        first = core.dispatch(self.token, "artifact.get",
                              {"artifact_id": artifact_id, "offset": 0, "limit": 65536})
        # The whole node result is stored, not just its prose, so the artifact is read back a
        # page at a time. Asserted by reassembling it: two pages must reproduce exactly what
        # one full page would have, which is what makes the offset trustworthy.
        self.assertGreater(first["total_bytes"], NODE_OUTPUT_INLINE_LIMIT)
        self.assertEqual(first["total_bytes"], 65536 + len(
            core.dispatch(self.token, "artifact.get",
                          {"artifact_id": artifact_id, "offset": 65536,
                           "limit": 65536})["content"]))
        head = first["content"]
        tail = core.dispatch(self.token, "artifact.get",
                             {"artifact_id": artifact_id, "offset": 65536,
                              "limit": 65536})["content"]
        self.assertTrue(head.startswith('{"text":"'))
        self.assertTrue((head + tail).rstrip().endswith("}"))
        self.assertIn(payload[:64], head)
        self.assertIn(payload[-64:], head + tail)


# ---------------------------------------------------------------------------
# DDS-014 / DDS-015  decomposition
# ---------------------------------------------------------------------------

class SplitPlannerTests(unittest.TestCase):
    def test_the_plan_is_a_pure_function_of_its_input(self):
        policy = split.validate({"enabled": True, "strategy": "sections", "max_items": 3})
        source = "# A\none\n# B\ntwo\n# C\nthree\n# D\nfour"
        first = split.plan(policy, source)
        second = split.plan(policy, source)
        self.assertEqual(first, second)
        self.assertEqual(first["strategy"], "sections")
        self.assertEqual(len(first["items"]), 3)

    def test_the_policy_bounds_are_refused_at_registration(self):
        for bad in ({"enabled": True, "max_items": 99}, {"enabled": True, "strategy": "guess"},
                    {"enabled": True, "merge": "vibes"}, {"enabled": True, "max_levels": 9}):
            with self.assertRaises(AiosError, msg=str(bad)):
                split.validate(bad)

    def test_a_disabled_policy_normalises_to_nothing(self):
        self.assertIsNone(split.validate(None))
        self.assertIsNone(split.validate({"enabled": False}))

    def test_nothing_to_cut_returns_nothing(self):
        """A single segment would be the same call this is recovering from."""
        policy = split.validate({"enabled": True, "strategy": "fixed", "max_items": 4})
        self.assertIsNone(split.plan(policy, "a"))

    def test_outline_falls_back_when_the_model_returns_nothing_usable(self):
        policy = split.validate({"enabled": True, "strategy": "outline", "max_items": 3})
        built = split.plan(policy, "# A\none\n# B\ntwo", outline=[])
        self.assertEqual(built["strategy"], "sections")
        self.assertTrue(built["items"])

    def test_titles_from_model_strips_the_bullets(self):
        self.assertEqual(split.titles_from_model("## Findings\n1. Method\n- Result\n"),
                         ["Findings", "Method", "Result"])


class DecompositionTests(LongOutputCase):
    SPLIT_WORKFLOW = {
        "nodes": [{
            "id": "report", "kind": "model",
            "split": {"enabled": True, "strategy": "sections", "max_items": 3, "max_levels": 1},
            "params": {"prompt": "# One\nalpha body\n# Two\nbeta body\n# Three\ngamma body"},
        }],
        "output": {"$ref": "steps.report.text"},
    }

    def test_an_undeclared_node_is_never_split(self):
        """The honesty test: no evidence of a cut-off answer means no plan.

        If decomposition could appear on its own it would be a guess with a budget
        attached, which is the thing ADR-008 exists to prevent.
        """
        backend = ScriptedBackend(force_length=True)
        core = self.platform(backend)
        wf = self.workflow({"nodes": [{"id": "report", "kind": "model",
                                       "params": {"prompt": "# One\nalpha"}}],
                            "output": {"$ref": "steps.report.text"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual(self.events(run["id"], "model.split"), [])
        self.assertEqual(len(backend.calls), 1)

    def test_a_length_finish_on_a_declared_node_expands_into_subtasks(self):
        backend = ScriptedBackend(answers=["cut off", "alpha body", "beta body", "gamma body"],
                        force_length=True)
        core = self.platform(backend)
        wf = self.workflow(self.SPLIT_WORKFLOW)
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        splits = self.events(run["id"], "model.split")
        self.assertEqual(len(splits), 1)
        payload = json.loads(splits[0]["data"])
        self.assertEqual(payload["items"], 3)
        self.assertEqual(payload["strategy"], "sections")
        # The probe is named as waste, not quietly absorbed.
        self.assertEqual(payload["wasted_output_chars"], len("cut off"))
        self.assertEqual(len(backend.calls), 4, "one probe plus three subtasks")
        self.assertIn("beta body", text_of(row))

    def test_the_default_merge_is_a_concatenation_and_costs_nothing(self):
        backend = ScriptedBackend(answers=["cut off", "alpha body", "beta body", "gamma body"],
                        force_length=True)
        core = self.platform(backend)
        wf = self.workflow(self.SPLIT_WORKFLOW)
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        # Four calls: the probe and three subtasks. A fifth would be a merge, and a merge by
        # model is the same appetite for truncation that caused the failure.
        self.assertEqual(len(backend.calls), 4)
        self.assertEqual(text_of(row).strip(), "alpha body\n\nbeta body\n\ngamma body")

    def test_a_failed_subtask_degrades_to_a_placeholder_segment(self):
        # Call 3 - the second subtask - fails; calls 1 (probe), 2 and 4 succeed.
        backend = ScriptedBackend(answers=["cut off", "alpha body", "beta body", "gamma body"],
                                  force_length=True, fail_calls=(3,))
        core = self.platform(backend)
        wf = self.workflow(self.SPLIT_WORKFLOW)
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertIn("could not be produced", text_of(row))

    def test_recursive_splitting_stops_at_the_declared_level(self):
        """One level by default: a run whose cost has no ceiling is not recoverable, just big."""
        backend = ScriptedBackend(force_length=True, answers=["cut off"] * 40)
        core = self.platform(backend, resources={"child_runs": 64})
        wf = self.workflow({
            "nodes": [{"id": "report", "kind": "model",
                       "split": {"enabled": True, "strategy": "fixed", "max_items": 2,
                                 "max_levels": 1},
                       "params": {"prompt": "a" * 4000}}],
            "output": {"$ref": "steps.report.text"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual(len(self.events(run["id"], "model.split")), 1)
        self.assertEqual(len(backend.calls), 3, "one probe plus two subtasks, then it stops")

    def test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root(self):
        backend = ScriptedBackend(answers=["cut off", "alpha body", "beta body", "gamma body"],
                        force_length=True)
        core = self.platform(backend)
        wf = self.workflow(self.SPLIT_WORKFLOW)
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        children = core.store.db.execute(
            "SELECT id, kind, parent_id FROM runs WHERE parent_id IS NOT NULL").fetchall()
        self.assertGreaterEqual(len(children), 3)
        self.assertTrue(all(c["kind"] == "model" for c in children))
        self.assertTrue(all(c["parent_id"] for c in children))
        # Four model calls were made, so the root was charged for four.
        self.assertGreaterEqual(row["usage"]["model_calls"], 4)

    def test_cancelling_the_parent_cancels_the_split_children(self):
        backend = ScriptedBackend(answers=["cut off", "alpha body", "beta body", "gamma body"],
                        force_length=True)
        core = self.platform(backend)
        wf = self.workflow(self.SPLIT_WORKFLOW)
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        cancelled = core.dispatch(self.token, "run.cancel", {"run_id": run["id"]})
        self.assertIn(cancelled["state"], ("cancelled", "succeeded", "failed"))
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "cancelled")
        children = core.store.db.execute(
            "SELECT state FROM runs WHERE parent_id=?", (run["id"],)).fetchall()
        self.assertTrue(all(c["state"] == "cancelled" for c in children),
                        "a cancelled parent left a subtask running")


# ---------------------------------------------------------------------------
# DDS-016  a reservation is a ceiling; usage should be a measurement
# ---------------------------------------------------------------------------

class SettlementTests(LongOutputCase):
    def test_actual_tokens_are_settled_back_from_the_reservation(self):
        """A call that reserved 100000 and answered in 12 has spent 12, not 100000."""
        backend = ScriptedBackend(answers=["twelve chars"])
        backend.max_output_tokens = 131072
        core = self.platform(backend, resources={"max_tokens": 131072})
        wf = self.workflow({"nodes": [{"id": "draft", "kind": "model",
                                       "params": {"prompt": "x", "max_tokens": 60000}}],
                            "output": {"$ref": "steps.draft.text"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertLess(row["usage"]["max_tokens"], 60000,
                        "usage still reports the reservation, not the cost")
        self.assertTrue(self.events(run["id"], "model.settled"))

    def test_a_provider_reporting_more_than_max_tokens_does_not_go_negative(self):
        """A provider that overshoots is a fact about the provider, not a licence to go negative."""

        class OverreportingBackend(ScriptedBackend):
            def generate(self, prompt, max_tokens, timeout, reasoning_effort=None):
                result = super().generate(prompt, max_tokens, timeout, reasoning_effort)
                result["usage"] = {"completion_tokens": max_tokens * 4}
                return result

        backend = OverreportingBackend()
        backend.max_output_tokens = 131072
        core = self.platform(backend, resources={"max_tokens": 131072})
        wf = self.workflow({"nodes": [{"id": "draft", "kind": "model",
                                       "params": {"prompt": "x", "max_tokens": 40000}}],
                            "output": {"$ref": "steps.draft.text"}})
        run = core.dispatch(self.token, "workflow.run",
                            {"workflow_id": wf["id"], "input": {}, "idempotency_key": "k"})
        row = self.drain(run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertGreaterEqual(row["usage"]["max_tokens"], 0)


if __name__ == "__main__":
    unittest.main()