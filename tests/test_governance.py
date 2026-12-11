"""Guardrails, approval gates and hooks (contracts/09-governance.md)."""
import json
import time
import unittest

from aios.agent.definitions import agent, dag
from aios.infra.errors import AiosError, integer, require, text
from aios.models import FixtureBackend
from aios.policy import (REDACTED_FIELDS, Approvals, Hooks, apply_guardrails,
                                      redact, validate_guardrails)
from tests.test_core import ADMIN
from tests.test_platform import PlatformCase


class CredentialEchoBackend(FixtureBackend):
    """Answers with something that looks like a leaked credential."""

    name = "credential-echo"

    def generate(self, prompt, max_tokens, timeout):
        return {"text": "here is your api_key: sk-live-abcdef", "model": "echo",
                "backend": self.name, "simulated": True,
                "usage": {"input_characters": len(prompt)}}


class GuardrailUnitTests(unittest.TestCase):
    def test_unknown_guardrail_is_rejected_at_registration_not_ignored(self):
        with self.assertRaises(AiosError) as caught:
            validate_guardrails([{"id": "totally_made_up", "stage": "input"}])
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_a_guardrail_cannot_declare_a_permissive_override(self):
        # An "on = allow" field would be a privilege knob. The schema admits only id/stage,
        # so the attempt fails closed instead of silently weakening the check.
        with self.assertRaises(AiosError):
            validate_guardrails([{"id": "require_non_empty_input", "stage": "input", "on": "allow"}])

    def test_duplicate_guardrail_and_bad_stage_are_rejected(self):
        with self.assertRaises(AiosError):
            validate_guardrails([{"id": "require_non_empty_input", "stage": "input"},
                                 {"id": "require_non_empty_input", "stage": "output"}])
        with self.assertRaises(AiosError):
            validate_guardrails([{"id": "require_non_empty_input", "stage": "midway"}])

    def test_empty_input_is_blocked(self):
        with self.assertRaises(AiosError) as caught:
            apply_guardrails([{"id": "require_non_empty_input", "stage": "input"}], "input", "   ")
        self.assertEqual(caught.exception.code, "GUARDRAIL_BLOCKED")

    def test_stage_selects_only_the_relevant_guardrails(self):
        guardrails = [{"id": "require_non_empty_input", "stage": "input"},
                      {"id": "bound_output_size", "stage": "output"}]
        # An empty *output* is fine when only the input guardrail is declared.
        self.assertEqual(apply_guardrails(guardrails, "input", "hello"), "hello")
        self.assertEqual(apply_guardrails(guardrails, "output", ""), "")

    def test_both_stage_applies_to_input_and_output(self):
        guardrails = [{"id": "require_non_empty_input", "stage": "both"}]
        for stage in ("input", "output"):
            with self.assertRaises(AiosError):
                apply_guardrails(guardrails, stage, "")

    def test_credential_echo_is_blocked(self):
        with self.assertRaises(AiosError):
            apply_guardrails([{"id": "reject_credential_echo", "stage": "output"}],
                             "output", "your api_key is sk-live-123")

    def test_credential_echo_matches_a_credential_under_any_name(self):
        """The word may be namespaced, and it may be the tail of a key name.

        A credential that escaped upstream is not obliged to be called `password`.
        `db_secret`, `user_password` and `authtoken` are all names a credential
        travels under, and all of them have to be caught.
        """
        for value in ("password=hunter2", "db_secret=abc", "user_password",
                      "authtoken=abc", "private_key material",
                      "the credentials are below", "token: abc123",
                      "no credentials here", "the secret sauce"):
            with self.assertRaises(AiosError, msg="not blocked: %r" % value):
                apply_guardrails([{"id": "reject_credential_echo", "stage": "output"}],
                                 "output", value)

    def test_credential_echo_does_not_block_words_that_merely_contain_one(self):
        """A substring match blocked ordinary English, and a guardrail that fires on
        ordinary English is a guardrail an operator switches off.

        `tokenizer` is a model's vocabulary, `tokens_used` is a count, `secretary`
        is a person and `tokenized` is an action. None of them is a credential, and
        an answer that contains them is not a leak.
        """
        for value in ("The tokenizer is slow", "tokens_used: 512",
                      "The secretary called", "I tokenized the text",
                      "max_tokens", "a secretion of assets"):
            self.assertEqual(
                apply_guardrails([{"id": "reject_credential_echo", "stage": "output"}],
                                 "output", value), value)

    def test_agent_and_dag_definitions_carry_governance_fields(self):
        agent({"instructions": "hi", "tools": [],
               "guardrails": [{"id": "require_non_empty_input", "stage": "input"}],
               "hooks": ["audit"], "approval_required": True})
        dag({"nodes": [{"id": "a", "kind": "value", "params": {"value": 1}}],
             "guardrails": [{"id": "bound_output_size", "stage": "output"}]})

    def test_unknown_governance_field_in_agent_definition_is_rejected(self):
        with self.assertRaises(AiosError):
            agent({"instructions": "hi", "tools": [], "guardrail": []})


class FakeCursor:
    """Mirrors the slice of the sqlite3 cursor API that Approvals uses."""

    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeDb:
    """Minimal stand-in for the approvals table: only the queries Approvals issues."""

    def __init__(self):
        self.rows = {}

    def execute(self, sql, params=()):
        if sql.startswith("SELECT * FROM approvals WHERE run_id=? AND subject=?"):
            # Any state: a decided gate is still the gate for that subject, so asking
            # again returns it instead of inserting a colliding row.
            return FakeCursor([r for r in self.rows.values()
                               if r["run_id"] == params[0] and r["subject"] == params[1]])
        if sql.startswith("SELECT * FROM approvals WHERE id=?"):
            row = self.rows.get(params[0])
            return FakeCursor([row] if row else [])
        if sql.startswith("SELECT COUNT(*)"):
            return FakeCursor([(sum(1 for r in self.rows.values() if r["state"] == "rejected"),)])
        if sql.startswith("INSERT"):
            self.rows[params[0]] = {"id": params[0], "run_id": params[1], "root_id": params[2],
                                    "owner": params[3], "subject": params[4], "reason": params[5],
                                    "payload": params[6], "state": "pending", "requested": params[7],
                                    "decided_by": None, "decided_role": None, "decision": None,
                                    "note": None, "decided": None}
            return FakeCursor([])
        if sql.startswith("UPDATE"):
            # state, decided_by, decided_role, decision, note, decided, id
            self.rows[params[6]].update({"state": params[0], "decided_by": params[1],
                                         "decided_role": params[2], "decision": params[3],
                                         "note": params[4], "decided": params[5]})
            return FakeCursor([])
        raise AssertionError("unexpected sql: " + sql)


class FakeStore:
    def __init__(self):
        self.db = FakeDb()


class HookTests(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self.hooks = Hooks({"audit": self.audit}.get)

    def audit(self, stage, payload):
        self.seen.append((stage, payload))

    def test_hook_receives_the_stage_and_payload(self):
        self.hooks.fire(None, "pre_run", {"run_id": "run.1"})
        self.hooks.fire(["audit"], "pre_run", {"run_id": "run.1"})
        self.assertEqual(self.seen, [("pre_run", {"run_id": "run.1"})])

    def test_hook_never_receives_credential_material(self):
        secret = {field: "sensitive" for field in REDACTED_FIELDS}
        secret["run_id"] = "run.1"
        self.hooks.fire(["audit"], "pre_run", secret)
        self.assertEqual(self.seen, [("pre_run", {"run_id": "run.1"})])
        for field in REDACTED_FIELDS:
            self.assertNotIn(field, self.seen[0][1])

    def test_redact_leaves_non_mapping_payloads_untouched(self):
        self.assertEqual(redact(["a"]), ["a"])

    def test_missing_hook_fails_closed(self):
        with self.assertRaises(AiosError) as caught:
            self.hooks.fire(["not_installed"], "pre_run", {})
        self.assertEqual(caught.exception.code, "HOOK_UNAVAILABLE")

    def test_failing_hook_fails_the_run_and_does_not_leak_the_traceback(self):
        def broken(stage, payload):
            raise RuntimeError("secret detail in traceback")
        hooks = Hooks({"broken": broken}.get)
        with self.assertRaises(AiosError) as caught:
            hooks.fire(["broken"], "pre_run", {})
        self.assertEqual(caught.exception.code, "HOOK_FAILED")
        self.assertNotIn("secret detail", caught.exception.message)

    def test_hook_declaration_is_bounded_and_deduplicated(self):
        with self.assertRaises(AiosError):
            Hooks.validate(["a", "b", "c", "d", "e"])
        with self.assertRaises(AiosError):
            Hooks.validate(["a", "a"])

    def test_only_marked_extensions_resolve_as_hooks(self):
        # The aios_hook marker is enforced by Core._resolve_hook: an arbitrary attribute of
        # an extension module must not be reachable just because a manifest names it.
        import types

        from aios.control.core import Core

        def marked(stage, payload):
            return "marked"

        def unmarked(stage, payload):
            return "unmarked"

        marked.aios_hook = True
        module = types.SimpleNamespace(audit=marked, sneaky=unmarked)

        class FakePlatform:
            extensions = types.SimpleNamespace(modules={"ext": module})

        core = Core.__new__(Core)
        core.platform = FakePlatform()
        self.assertIs(Core._resolve_hook(core, "audit"), marked)
        self.assertIsNone(Core._resolve_hook(core, "sneaky"))
        self.assertIsNone(Core._resolve_hook(core, "absent"))

    def test_a_hook_the_core_declares_but_cannot_resolve_fails_closed(self):
        module_like = {"audit": lambda stage, payload: None}
        hooks = Hooks(lambda name: module_like.get(name))
        with self.assertRaises(AiosError) as caught:
            hooks.fire(["audit", "not_installed"], "pre_run", {})
        self.assertEqual(caught.exception.code, "HOOK_UNAVAILABLE")


class ApprovalUnitTests(unittest.TestCase):
    def setUp(self):
        self.approvals = Approvals(FakeStore())
        self.run = {"id": "run.1", "root_id": "run.1", "owner": "com.example.app"}

    def test_a_gate_opens_pending_and_is_idempotent(self):
        first = self.approvals.request(self.run, "tool.invoke:hazard", "needs a human")
        second = self.approvals.request(self.run, "tool.invoke:hazard", "needs a human")
        self.assertEqual(first["approval_id"], second["approval_id"])
        self.assertEqual(first["state"], "pending")

    def test_a_gate_for_the_same_action_but_a_different_run_is_separate(self):
        first = self.approvals.request(self.run, "tool.invoke:hazard", "r")
        other = dict(self.run, id="run.2", root_id="run.2")
        self.assertNotEqual(first["approval_id"], self.approvals.request(other, "tool.invoke:hazard", "r")["approval_id"])

    def test_approval_records_the_approver_identity_from_the_credential(self):
        gate = self.approvals.request(self.run, "tool.invoke:hazard", "r")
        decided = self.approvals.decide({"id": "com.example.admin"}, gate["approval_id"], "approved", "ok")
        self.assertEqual(decided["state"], "approved")
        self.assertEqual(decided["decided_by"], "com.example.admin")

    def test_a_gate_cannot_be_decided_twice(self):
        gate = self.approvals.request(self.run, "tool.invoke:hazard", "r")
        self.approvals.decide({"id": "admin"}, gate["approval_id"], "approved")
        with self.assertRaises(AiosError) as caught:
            self.approvals.decide({"id": "admin"}, gate["approval_id"], "rejected")
        self.assertEqual(caught.exception.code, "INVALID_STATE")

    def test_an_unknown_decision_is_rejected(self):
        gate = self.approvals.request(self.run, "tool.invoke:hazard", "r")
        with self.assertRaises(AiosError):
            self.approvals.decide({"id": "admin"}, gate["approval_id"], "maybe")

    def test_rejection_is_detectable_so_the_caller_can_stop_the_run(self):
        self.assertFalse(self.approvals.rejected("run.1"))
        gate = self.approvals.request(self.run, "tool.invoke:hazard", "r")
        self.approvals.decide({"id": "admin"}, gate["approval_id"], "rejected", "too risky")
        self.assertTrue(self.approvals.rejected("run.1"))

    def test_subject_is_stable_regardless_of_argument_order(self):
        self.assertEqual(Approvals.subject_of("tool.invoke", {"a": 1, "b": 2}),
                         Approvals.subject_of("tool.invoke", {"b": 2, "a": 1}))

    def test_a_decided_gate_answers_a_repeated_request_instead_of_colliding(self):
        # The old lookup filtered state='pending', so after a decision the same subject
        # inserted a second row with the same primary key. A retried step or a replanned
        # plan asks for the same phase again; it must get the existing gate back.
        first = self.approvals.request(self.run, "orchestrator.plan:r1", "r")
        self.approvals.decide({"id": "admin"}, first["approval_id"], "approved")
        again = self.approvals.request(self.run, "orchestrator.plan:r1", "r")
        self.assertEqual(again["approval_id"], first["approval_id"])
        self.assertEqual(again["state"], "approved")

    def test_two_phases_of_one_run_get_distinct_ids(self):
        first = self.approvals.request(self.run, "orchestrator.plan:r1", "r")
        second = self.approvals.request(self.run, "orchestrator.plan:r2", "r")
        self.assertNotEqual(first["approval_id"], second["approval_id"])


class GovernanceRuntimeTests(PlatformCase):
    """The gate must actually suspend a real run, and only a decision may release it."""

    def test_a_run_behind_an_approval_gate_waits_and_never_calls_the_model(self):
        agent_id = self.register_agent(approval_required=True, max_steps=1)
        run = self.submit("agent.run", agent_id=agent_id, input="unlock the doors", max_steps=1)
        for _ in range(200):
            state = self.call("run.get", run_id=run["id"])
            if state["state"] == "waiting_approval":
                break
            time.sleep(0.01)
        self.assertEqual(state["state"], "waiting_approval")
        self.assertEqual(state["usage"]["model_calls"], 0, "model ran before approval")

        gate = self.core.dispatch(ADMIN, "admin.approvals.list", {"state": "pending"})[0]
        self.assertEqual(gate["run_id"], run["id"])
        self.core.dispatch(ADMIN, "admin.approvals.decide",
                           {"approval_id": gate["approval_id"], "decision": "approved", "note": "ok"})
        self.success(run)

    def test_a_rejection_cancels_with_approval_rejected(self):
        agent_id = self.register_agent(approval_required=True, max_steps=1)
        run = self.submit("agent.run", agent_id=agent_id, input="unlock", max_steps=1)
        gate = None
        for _ in range(200):
            state = self.call("run.get", run_id=run["id"])
            if state["state"] == "waiting_approval":
                gate = self.core.dispatch(ADMIN, "admin.approvals.list", {"state": "pending"})[0]
                break
            time.sleep(0.01)
        self.assertIsNotNone(gate)
        self.core.dispatch(ADMIN, "admin.approvals.decide",
                           {"approval_id": gate["approval_id"], "decision": "rejected"})
        for _ in range(200):
            state = self.call("run.get", run_id=run["id"])
            if state["state"] in ("cancelled", "failed", "succeeded"):
                break
            time.sleep(0.01)
        self.assertEqual(state["state"], "cancelled")
        self.assertEqual(state["error"]["code"], "APPROVAL_REJECTED")
        self.assertEqual(state["usage"]["model_calls"], 0)

    def test_a_resume_cannot_release_an_unapproved_gate(self):
        agent_id = self.register_agent(approval_required=True, max_steps=1)
        run = self.submit("agent.run", agent_id=agent_id, input="unlock", max_steps=1)
        gate = self._wait_for_gate(run)
        with self.assertRaises(AiosError) as caught:
            self.call("run.resume", run_id=run["id"])
        self.assertEqual(caught.exception.code, "INVALID_STATE")
        self.core.dispatch(ADMIN, "admin.approvals.decide",
                           {"approval_id": gate["approval_id"], "decision": "approved"})
        self.success(run)

    def test_a_pause_is_refused_while_waiting_for_approval(self):
        agent_id = self.register_agent(approval_required=True, max_steps=1)
        run = self.submit("agent.run", agent_id=agent_id, input="unlock", max_steps=1)
        gate = self._wait_for_gate(run)
        with self.assertRaises(AiosError) as caught:
            self.call("run.pause", run_id=run["id"])
        self.assertEqual(caught.exception.code, "INVALID_STATE")
        self.core.dispatch(ADMIN, "admin.approvals.decide",
                           {"approval_id": gate["approval_id"], "decision": "approved"})
        self.success(run)

    def test_suspending_the_owner_leaves_a_gated_run_waiting(self):
        agent_id = self.register_agent(approval_required=True, max_steps=1)
        run = self.submit("agent.run", agent_id=agent_id, input="unlock", max_steps=1)
        gate = self._wait_for_gate(run)
        self.core.platform.runs.suspend_owner("com.example.platform")
        self.assertEqual(self.call("run.get", run_id=run["id"])["state"], "waiting_approval")
        self.core.dispatch(ADMIN, "admin.approvals.decide",
                           {"approval_id": gate["approval_id"], "decision": "approved"})
        self.success(run)

    def _wait_for_gate(self, run):
        for _ in range(200):
            if self.call("run.get", run_id=run["id"])["state"] == "waiting_approval":
                return self.core.dispatch(ADMIN, "admin.approvals.list", {"state": "pending"})[0]
            time.sleep(0.01)
        self.fail("the run never reached its approval gate")

    def test_a_gate_is_retained_for_audit_after_the_decision(self):
        agent_id = self.register_agent(approval_required=True, max_steps=1)
        run = self.submit("agent.run", agent_id=agent_id, input="unlock", max_steps=1)
        for _ in range(200):
            if self.call("run.get", run_id=run["id"])["state"] == "waiting_approval":
                break
            time.sleep(0.01)
        gate = self.core.dispatch(ADMIN, "admin.approvals.list", {"state": "pending"})[0]
        self.core.dispatch(ADMIN, "admin.approvals.decide",
                           {"approval_id": gate["approval_id"], "decision": "approved"})
        decided = self.core.dispatch(ADMIN, "admin.approvals.get", {"approval_id": gate["approval_id"]})
        self.assertEqual(decided["state"], "approved")
        self.assertTrue(decided["decided_by"], "the deciding identity must be recorded")

    def test_an_application_cannot_decide_its_own_gate(self):
        agent_id = self.register_agent(approval_required=True, max_steps=1)
        run = self.submit("agent.run", agent_id=agent_id, input="unlock", max_steps=1)
        for _ in range(200):
            if self.call("run.get", run_id=run["id"])["state"] == "waiting_approval":
                break
            time.sleep(0.01)
        gate = self.core.dispatch(ADMIN, "admin.approvals.list", {"state": "pending"})[0]
        with self.assertRaises(AiosError):
            self.call("admin.approvals.decide",
                      approval_id=gate["approval_id"], decision="approved")

    def test_an_empty_input_is_blocked_by_the_guardrail_before_the_model_runs(self):
        agent_id = self.register_agent(
            max_steps=1, guardrails=[{"id": "require_non_empty_input", "stage": "input"}])
        run = self.submit("agent.run", agent_id=agent_id, input="   ", max_steps=1)
        result = self.wait(run)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"]["code"], "GUARDRAIL_BLOCKED")
        self.assertEqual(result["usage"]["model_calls"], 0)

    def test_a_guardrail_blocks_a_leaking_final_answer(self):
        agent_id = self.register_agent(
            max_steps=1, guardrails=[{"id": "reject_credential_echo", "stage": "output"}])
        self.core.runtime.backend = CredentialEchoBackend()
        run = self.submit("agent.run", agent_id=agent_id, input="hello", max_steps=1)
        result = self.wait(run)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"]["code"], "GUARDRAIL_BLOCKED")

    def test_hooks_fire_around_the_run_and_never_see_credentials(self):
        seen = []
        self.core.hooks = Hooks({"audit": lambda stage, payload: seen.append((stage, payload))}.get)
        agent_id = self.register_agent(max_steps=1, hooks=["audit"])
        self.success(self.submit("agent.run", agent_id=agent_id, input="hello", max_steps=1))
        self.assertEqual([stage for stage, _ in seen], ["pre_run", "post_run"])
        for _, payload in seen:
            self.assertNotIn("token_hash", payload)
            self.assertNotIn("grants", payload)

    def test_a_hook_failure_fails_the_run_before_the_model_is_called(self):
        self.core.hooks = Hooks({"broken": lambda stage, payload: (_ for _ in ()).throw(
            RuntimeError("boom"))}.get)
        agent_id = self.register_agent(max_steps=1, hooks=["broken"])
        result = self.wait(self.submit("agent.run", agent_id=agent_id, input="hi", max_steps=1))
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"]["code"], "HOOK_FAILED")
        self.assertEqual(result["usage"]["model_calls"], 0)

    def test_a_declared_but_unresolvable_hook_fails_closed(self):
        agent_id = self.register_agent(max_steps=1, hooks=["never_installed"])
        result = self.wait(self.submit("agent.run", agent_id=agent_id, input="hi", max_steps=1))
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"]["code"], "HOOK_UNAVAILABLE")

    def test_the_deciding_identity_is_derived_from_the_admin_credential(self):
        # Not the literal string "admin": a decision must name the credential that made it,
        # so it stays attributable after that credential is rotated.
        agent_id = self.register_agent(approval_required=True, max_steps=1)
        run = self.submit("agent.run", agent_id=agent_id, input="unlock", max_steps=1)
        for _ in range(200):
            if self.call("run.get", run_id=run["id"])["state"] == "waiting_approval":
                break
            time.sleep(0.01)
        gate = self.core.dispatch(ADMIN, "admin.approvals.list", {"state": "pending"})[0]
        decided = self.core.dispatch(ADMIN, "admin.approvals.decide",
                                     {"approval_id": gate["approval_id"], "decision": "approved"})
        self.assertTrue(decided["decided_by"].startswith("admin:"))
        self.assertEqual(decided["decided_role"], "admin")
        self.assertEqual(decided["decided_by"], "admin:" + self.core.admin_hash[:12])
        # the fingerprint must not be the credential itself
        self.assertNotIn(self.core.admin_hash, decided["decided_by"])
        self.success(run)

    def test_an_agent_without_governance_fields_still_runs(self):
        agent_id = self.register_agent(max_steps=1)
        self.success(self.submit("agent.run", agent_id=agent_id, input="hello", max_steps=1))


if __name__ == "__main__":
    unittest.main()