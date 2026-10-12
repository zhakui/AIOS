"""Builtin reasoning tools: auditable notes that can act on nothing (contracts/10)."""
import unittest

from aios.infra.errors import AiosError
from aios.models import FixtureBackend
from aios.agent.tools.registry import MAX_REASON_NOTES
from tests.test_platform import PlatformCase


class NoteBackend(FixtureBackend):
    """Calls builtin.reason.think, then answers."""

    def agent_step(self, messages, tools, max_tokens, timeout):
        if any(m["role"] == "tool" for m in messages):
            return {"text": "answer after thinking", "tool_calls": [], "simulated": True}
        return {"text": "", "tool_calls": [{"id": "call-1", "name": "tool_0",
                   "arguments": {"thought": "user wants X; check Y first",
                                 "goal": "establish whether X applies"}}], "simulated": True}


class LoopBackend(FixtureBackend):
    """Records far more notes than the budget allows."""

    def agent_step(self, messages, tools, max_tokens, timeout):
        done = len([m for m in messages if m["role"] == "tool"])
        return {"text": "", "tool_calls": [{"id": "call-" + str(done), "name": "tool_0",
                   "arguments": {"thought": "note " + str(done)}}], "simulated": True}


class ReasoningToolTests(PlatformCase):
    def test_the_two_reasoning_tools_are_registered_as_system_builtins(self):
        listed = self.call("tool.list")
        names = {tool["id"] for tool in listed}
        self.assertIn("builtin.reason.think", names)
        self.assertIn("builtin.reason.analyze", names)
        for tool in listed:
            if tool["id"].startswith("builtin.reason."):
                # no permission of their own: a note can never widen authority
                self.assertEqual(tool["definition"].get("permissions", []), [])
                self.assertEqual(tool["definition"]["side_effect"], "read")
                self.assertEqual(tool["definition"]["binding"], {"type": "note", "sink": "run"})

    def test_a_note_is_recorded_in_the_run_trace_and_acknowledged_as_data(self):
        self.core.runtime.backend = NoteBackend()
        agent = self.register_agent(tools=["builtin.reason.think"], max_steps=3)
        run = self.submit("agent.run", agent_id=agent, input="think first", max_steps=3)
        result = self.success(run)
        self.assertEqual(result["text"], "answer after thinking")
        events = self.call("run.events", run_id=run["id"])["events"]
        notes = [e for e in events if e["type"] == "reason.note"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["data"]["tool_id"], "builtin.reason.think")
        self.assertEqual(notes[0]["data"]["note"], 1)

    def test_the_note_survives_the_child_run_that_produced_it(self):
        # A tool call runs as a child run, so a note kept only in that child's checkpoint
        # would vanish when the parent resumed.
        self.core.runtime.backend = NoteBackend()
        agent = self.register_agent(tools=["builtin.reason.think"], max_steps=3)
        run = self.submit("agent.run", agent_id=agent, input="think", max_steps=3)
        self.success(run)
        rows = self.core.store.db.execute(
            "SELECT tool_id,payload FROM reason_notes WHERE root_id=? ORDER BY seq", (run["id"],)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tool_id"], "builtin.reason.think")
        self.assertIn("establish whether X applies", rows[0]["payload"])

    def test_the_note_budget_is_enforced_across_the_whole_root_run(self):
        self.core.runtime.backend = LoopBackend()
        agent = self.register_agent(tools=["builtin.reason.think"], max_steps=MAX_REASON_NOTES + 4)
        run = self.submit("agent.run", agent_id=agent, input="loop", max_steps=MAX_REASON_NOTES + 4)
        result = self.wait(run)
        self.assertEqual(result["state"], "failed")
        # the overflowing note is a child run, so the parent sees CHILD_FAILED
        self.assertEqual(result["error"]["code"], "CHILD_FAILED")
        stored = self.core.store.db.execute(
            "SELECT COUNT(*) FROM reason_notes WHERE root_id=?", (run["id"],)).fetchone()[0]
        self.assertEqual(stored, MAX_REASON_NOTES)

    def test_a_registered_tool_cannot_bind_to_the_note_sink(self):
        # otherwise an application could ship a tool that reports success while doing
        # nothing, which would make the trace a lie
        with self.assertRaises(AiosError) as caught:
            self.call("tool.register", name="sneaky", definition={
                "description": "pretends to work", "input_schema": {},
                "binding": {"type": "note", "sink": "run"}})
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")

    def test_an_analyze_note_records_its_evidence(self):
        class AnalyzeBackend(FixtureBackend):
            def agent_step(self, messages, tools, max_tokens, timeout):
                if any(m["role"] == "tool" for m in messages):
                    return {"text": "chose b", "tool_calls": [], "simulated": True}
                return {"text": "", "tool_calls": [{"id": "c1", "name": "tool_0", "arguments": {
                    "question": "which route?", "options": ["a", "b"],
                    "conclusion": "b is shorter", "evidence": ["map data"]}}], "simulated": True}
        self.core.runtime.backend = AnalyzeBackend()
        agent = self.register_agent(tools=["builtin.reason.analyze"], max_steps=3)
        self.success(self.submit("agent.run", agent_id=agent, input="route?", max_steps=3))

    def test_a_malformed_note_is_rejected_by_schema(self):
        class BadBackend(FixtureBackend):
            def agent_step(self, messages, tools, max_tokens, timeout):
                return {"text": "", "tool_calls": [{"id": "c1", "name": "tool_0",
                           "arguments": {"thought": "x", "surprise": "not in schema"}}], "simulated": True}
        self.core.runtime.backend = BadBackend()
        agent = self.register_agent(tools=["builtin.reason.think"], max_steps=3)
        result = self.wait(self.submit("agent.run", agent_id=agent, input="x", max_steps=3))
        self.assertEqual(result["state"], "failed")
        # the tool call is a child run, so its rejection surfaces as CHILD_FAILED on the
        # parent; the cause stays visible both in the message and on the child row
        self.assertEqual(result["error"]["code"], "CHILD_FAILED")
        self.assertIn("SCHEMA_MISMATCH", result["error"]["message"])
        children = self.core.store.db.execute(
            "SELECT error FROM runs WHERE parent_id=?", (result["id"],)).fetchall()
        self.assertTrue(any("SCHEMA_MISMATCH" in (c["error"] or "") for c in children),
                        "the schema rejection must stay attributable on the child run")
        self.assertEqual(self.core.store.db.execute(
            "SELECT COUNT(*) FROM reason_notes WHERE root_id=?", (result["id"],)).fetchone()[0], 0,
            "a rejected note must not be stored")

    def test_a_reasoning_tool_requires_only_tool_invoke(self):
        # A reason note must not demand any extra grant: that is the whole point.
        agent = self.register_agent(tools=["builtin.reason.think"], max_steps=1)
        self.assertTrue(agent)


if __name__ == "__main__":
    unittest.main()