"""Prompt documents: parsing rules, resolution order, confinement, and run-time wiring."""
import tempfile
import unittest
from pathlib import Path

from aios.infra.errors import AiosError
from aios.control.core import Core
from aios.prompt.documents import PromptDocuments, parse
from aios.models import FixtureBackend
from tests.test_core import ADMIN, manifest

DOC = """---
name: in-car
version: 1
description: cabin
---

## output

Answer first.

## identity

You are a car assistant.

## safety

Driving is read-only.
"""


class ParseTests(unittest.TestCase):
    def test_front_matter_and_sections_are_validated(self):
        parsed = parse(DOC.encode())
        self.assertEqual(parsed["meta"], {"name": "in-car", "version": "1", "description": "cabin"})
        self.assertEqual([s["name"] for s in parsed["sections"]], ["output", "identity", "safety"])

    def test_render_order_is_independent_of_file_order(self):
        rendered = parse(DOC.encode())["text"]
        # identity/safety/output are the documented leading order, not the file order
        self.assertLess(rendered.index("## identity"), rendered.index("## output"))
        self.assertLess(rendered.index("## safety"), rendered.index("## output"))

    def test_crlf_document_renders_identically_to_lf(self):
        # a document authored on Windows must produce the same bytes (and digest) as on Linux
        lf = parse("## identity\n\nA\n".encode())["text"]
        crlf = parse("## identity\r\n\r\nA\r\n".encode())["text"]
        self.assertEqual(lf, crlf)

    def test_unknown_sections_keep_file_order_after_known_ones(self):
        rendered = parse(b"## zzz\n\nz\n\n## aaa\n\na\n\n## identity\n\ni\n")["text"]
        self.assertLess(rendered.index("## identity"), rendered.index("## zzz"))
        self.assertLess(rendered.index("## zzz"), rendered.index("## aaa"))

    def test_document_without_sections_is_rejected(self):
        with self.assertRaises(AiosError) as caught:
            parse(b"just prose")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_duplicate_and_empty_and_malformed_sections_are_rejected(self):
        for payload in (b"## safety\n\na\n\n## safety\n\nb", b"## safety\n\n## tools\n\nx",
                        b"## Identity\n\nx", b"---\nfoo: bar\n---\n\n## safety\n\nx",
                        b"---\nversion: zero\n---\n\n## safety\n\nx",
                        b"---\napplies_to: robot\n---\n\n## safety\n\nx",
                        b"---\nunterminated\n\n## safety\n\nx"):
            with self.assertRaises(AiosError, msg=payload):
                parse(payload)

    def test_oversize_document_is_rejected(self):
        with self.assertRaises(AiosError):
            parse(("## safety\n\n" + "x" * 20000).encode())

    def test_non_utf8_document_is_rejected(self):
        with self.assertRaises(AiosError) as caught:
            parse("## safety\n\n".encode() + b"\xff\xfe")
        self.assertEqual(caught.exception.code, "PROMPT_INVALID")


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name) / "prompts"
        (self.root / "in-car").mkdir(parents=True)
        (self.root / "in-car" / "system.md").write_text(DOC, encoding="utf-8")
        self.docs = PromptDocuments(self.root, lambda app: None)

    def tearDown(self):
        self.directory.cleanup()

    def test_platform_document_resolves_with_origin_and_digest(self):
        document = self.docs.resolve("in-car/system.md", {})
        self.assertEqual(document["origin"], "platform")
        self.assertEqual(document["path"], "in-car/system.md")
        self.assertEqual(len(document["digest"]), 64)
        self.assertIn("## identity", document["text"])

    def test_app_release_overrides_platform_default(self):
        release = Path(self.directory.name) / "release"
        (release / "in-car").mkdir(parents=True)
        (release / "in-car" / "system.md").write_text("## identity\n\nApp version.\n", encoding="utf-8")
        docs = PromptDocuments(self.root, lambda app: release)
        document = docs.resolve("in-car/system.md", {})
        self.assertEqual(document["origin"], "app")
        self.assertIn("App version.", document["text"])

    def test_missing_document_is_not_silently_empty(self):
        with self.assertRaises(AiosError) as caught:
            self.docs.resolve("in-car/nope.md", {})
        self.assertEqual(caught.exception.code, "NOT_FOUND")

    def test_absolute_and_traversing_references_are_rejected(self):
        for reference in ("../secret.md", "/etc/passwd", "in-car/../../x.md", "in-car\\system.md"):
            with self.assertRaises(AiosError, msg=reference):
                self.docs.resolve(reference, {})

    def test_symlink_escape_is_rejected(self):
        outside = Path(self.directory.name) / "outside.md"
        outside.write_text("## identity\n\nleak\n", encoding="utf-8")
        link = self.root / "escape.md"
        try:
            link.symlink_to(outside)
        except OSError:  # pragma: no cover - Windows without developer mode
            self.skipTest("symlinks unavailable")
        with self.assertRaises(AiosError):
            self.docs.resolve("escape.md", {})


class RegistrationTests(unittest.TestCase):
    """The resolved prompt must be inlined so the asset digest pins it."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.home = Path(self.directory.name)
        (self.home / "prompts" / "in-car").mkdir(parents=True)
        (self.home / "prompts" / "in-car" / "system.md").write_text(DOC, encoding="utf-8")
        (self.home / "prompts" / "in-car" / "trip.md").write_text(
            "## identity\n\nTrip node contract.\n", encoding="utf-8")
        self.core = Core(self.home / "core.db", ADMIN, backend=FixtureBackend(), simulate_vehicle=True)
        self.m = manifest("com.example.prompts", ["agent.register", "agent.read", "agent.run",
                                                  "workflow.register", "workflow.read", "workflow.execute",
                                                  "ai.generate", "tool.read", "tool.invoke", "tool.register"])
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": self.m, "grants": self.m["permissions"]})
        self.token = installed["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.directory.cleanup()

    def test_agent_registration_inlines_prompt_and_records_provenance(self):
        view = self.core.dispatch(self.token, "agent.register", {
            "name": "cabin",
            "definition": {"instructions": "ignored, the prompt document wins",
                           "system_md": "in-car/system.md", "tools": []}})
        self.assertIn("## safety", view["definition"]["system_prompt"])
        provenance = view["definition"]["prompt_provenance"]
        self.assertEqual(provenance[0]["origin"], "platform")
        self.assertEqual(provenance[0]["path"], "in-car/system.md")

    def test_editing_the_document_invalidates_the_asset_version(self):
        definition = {"system_md": "in-car/system.md", "tools": []}
        first = self.core.dispatch(self.token, "agent.register", {"name": "cabin", "definition": definition})
        (self.home / "prompts" / "in-car" / "system.md").write_text(
            "## identity\n\nCompletely different.\n", encoding="utf-8")
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "agent.register", {"name": "cabin", "definition": definition})
        self.assertEqual(caught.exception.code, "VERSION_CONFLICT")
        # the stored asset still carries the original prompt: no silent drift
        stored = self.core.dispatch(self.token, "agent.get", {"agent_id": first["id"]})
        self.assertIn("Driving is read-only.", stored["definition"]["system_prompt"])

    def test_unknown_prompt_reference_fails_registration(self):
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "agent.register", {
                "name": "cabin", "definition": {"system_md": "in-car/missing.md"}})
        self.assertEqual(caught.exception.code, "NOT_FOUND")

    def test_agent_without_any_prompt_is_rejected(self):
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(self.token, "agent.register", {"name": "bare", "definition": {"tools": []}})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_workflow_registration_inlines_both_documents(self):
        view = self.core.dispatch(self.token, "workflow.register", {
            "name": "trip",
            "definition": {"system_md": "in-car/system.md", "workflow_md": "in-car/trip.md",
                           "nodes": [{"id": "a", "kind": "value", "params": {"value": 1}}]}})
        self.assertIn("## identity", view["definition"]["system_prompt"])
        self.assertIn("Trip node contract.", view["definition"]["workflow_prompt"])
        self.assertEqual({p["field"] for p in view["definition"]["prompt_provenance"]},
                         {"system_prompt", "workflow_prompt"})

    def test_prompt_fields_rejected_on_kinds_that_do_not_use_them(self):
        with self.assertRaises(AiosError):
            self.core.dispatch(self.token, "team.register", {
                "name": "t", "definition": {"agents": [{"name": "a", "agent_id": "x"}],
                                           "system_md": "in-car/system.md"}})


class RecordingBackend:
    """Captures the messages the platform actually sends to the model."""
    name = "recording"
    model = "recorder"
    revision = "rec-1"
    capabilities = frozenset({"generation", "embedding"})
    calls = []

    def generate(self, prompt, max_tokens, timeout):
        RecordingBackend.calls.append(prompt)
        return {"text": "ok"}

    def generate_messages(self, messages, max_tokens, timeout):
        RecordingBackend.calls.append(messages)
        return {"text": "ok"}

    def agent_step(self, messages, tools, max_tokens, timeout):
        RecordingBackend.calls.append(messages)
        return {"text": "ok", "tool_calls": []}


class RuntimeTests(unittest.TestCase):
    """The resolved prompt must reach the model, and platform invariants must survive it."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.home = Path(self.directory.name)
        (self.home / "prompts").mkdir()
        (self.home / "prompts" / "system.md").write_text(
            "---\nname: in-car\n---\n\n## identity\n\nCABIN_IDENTITY_MARKER\n\n"
            "## safety\n\nCABIN_SAFETY_MARKER\n", encoding="utf-8")
        (self.home / "prompts" / "workflow.md").write_text(
            "## identity\n\nWORKFLOW_CONTRACT_MARKER\n", encoding="utf-8")
        self.core = Core(self.home / "core.db", ADMIN, backend=RecordingBackend(), simulate_vehicle=True)
        m = manifest("com.example.run", ["agent.register", "agent.read", "agent.run",
                                         "workflow.register", "workflow.read", "workflow.execute",
                                         "ai.generate", "tool.read", "tool.invoke", "tool.register"])
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": m, "grants": m["permissions"]})
        self.token = installed["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})
        RecordingBackend.calls = []

    def tearDown(self):
        self.core.close()
        self.directory.cleanup()

    def _wait(self, run_id):
        import time
        for _ in range(400):
            state = self.core.dispatch(self.token, "run.get", {"run_id": run_id})
            if state["state"] in ("succeeded", "failed", "cancelled"):
                return state
            time.sleep(0.01)
        self.fail("run did not settle")

    def _system_prompts(self):
        """The system message of every model call, normalised to a list of strings."""
        out = []
        for call in RecordingBackend.calls:
            if isinstance(call, list):
                out.extend(m["content"] for m in call if m.get("role") == "system")
            else:
                out.append(call)
        return out

    def test_agent_run_uses_the_prompt_document_and_keeps_invariants(self):
        agent = self.core.dispatch(self.token, "agent.register", {
            "name": "cabin", "definition": {"system_md": "system.md", "max_steps": 1, "tools": []}})
        self._wait(self.core.dispatch(self.token, "agent.run",
                                      {"agent_id": agent["id"], "input": "hello",
                                       "max_steps": 1, "idempotency_key": "a"})["id"])
        system = self._system_prompts()[0]
        self.assertIn("CABIN_IDENTITY_MARKER", system)
        self.assertIn("CABIN_SAFETY_MARKER", system)
        # invariants are appended regardless of what the document says
        self.assertIn("Only use the declared tools", system)
        self.assertIn("not authority", system)

    def test_inline_instructions_are_used_when_no_document_is_declared(self):
        agent = self.core.dispatch(self.token, "agent.register", {
            "name": "plain", "definition": {"instructions": "PLAIN_MARKER", "max_steps": 1, "tools": []}})
        self._wait(self.core.dispatch(self.token, "agent.run",
                                      {"agent_id": agent["id"], "input": "hello",
                                       "max_steps": 1, "idempotency_key": "b"})["id"])
        self.assertIn("PLAIN_MARKER", self._system_prompts()[0])

    def test_workflow_injects_the_shared_contract_into_every_model_node(self):
        workflow = self.core.dispatch(self.token, "workflow.register", {
            "name": "trip",
            "definition": {"system_md": "system.md", "workflow_md": "workflow.md", "nodes": [
                {"id": "a", "kind": "model", "params": {"prompt": "NODE_A_TASK"}, "depends_on": []},
                {"id": "b", "kind": "model", "params": {"prompt": "NODE_B_TASK"}, "depends_on": ["a"]}]}})
        self._wait(self.core.dispatch(self.token, "workflow.run",
                                      {"workflow_id": workflow["id"], "input": {},
                                       "idempotency_key": "c"})["id"])
        prompts = [p for p in self._system_prompts() if "NODE_" in p]
        self.assertEqual(len(prompts), 2, "both model nodes should call the model")
        for prompt in prompts:
            # shared contract first, then the node's own prompt
            self.assertIn("CABIN_SAFETY_MARKER", prompt)
            self.assertIn("WORKFLOW_CONTRACT_MARKER", prompt)
            self.assertLess(prompt.index("WORKFLOW_CONTRACT_MARKER"), prompt.index("NODE_"))
        self.assertTrue(any("NODE_A_TASK" in p for p in prompts))
        self.assertTrue(any("NODE_B_TASK" in p for p in prompts))

    def test_value_nodes_are_not_affected_by_the_shared_contract(self):
        workflow = self.core.dispatch(self.token, "workflow.register", {
            "name": "mixed",
            "definition": {"system_md": "system.md", "nodes": [
                {"id": "v", "kind": "value", "params": {"value": {"n": 1}}, "depends_on": []}]}})
        state = self._wait(self.core.dispatch(self.token, "workflow.run",
                                              {"workflow_id": workflow["id"], "input": {},
                                               "idempotency_key": "d"})["id"])
        self.assertEqual(state["state"], "succeeded")
        self.assertEqual(state["result"], {"v": {"n": 1}})
        self.assertEqual(self._system_prompts(), [], "a value-only DAG must not call the model")
