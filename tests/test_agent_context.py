"""In-loop Agent context compaction (contracts/10 §2.8).

The run's message list, not the session transcript, is compacted. These tests pin the
two properties that make that safe: an assistant tool call and its results are dropped
together, and the goal plus every dropped turn's retrievable sources survive in the
placeholder.
"""
import json
import unittest
from types import SimpleNamespace

from aios.agent.context import (compact, context_bytes, inline_tool_result, record,
                                spill)
from aios.infra.database.store import encode


def _app(auto_compact=True):
    return {"id": "app", "user_id": "driver",
            "manifest": {"resources": {"ai": {"auto_compact": auto_compact}}}}


def _tool_unit(index, body):
    call_id = "c%d" % index
    return [
        {"role": "assistant", "content": "step %d" % index,
         "tool_calls": [{"id": call_id, "type": "function",
                         "function": {"name": "tool_0", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": call_id,
         "content": encode({"index": index, "payload": body})},
    ]


def _tool_history(units=60, body=9000):
    messages = [{"role": "system", "content": "You are an agent."},
                {"role": "user", "content": "original goal"}]
    for index in range(units):
        prefix = "pending call body " if index == 0 else ""
        messages += _tool_unit(index, prefix + "%04d" % index + "x" * body)
    return messages


class ContextCompactionTests(unittest.TestCase):
    def test_large_history_is_compacted_and_tool_pairs_stay_valid(self):
        checkpoint = {"messages": _tool_history()}
        before = context_bytes(checkpoint)
        stats = compact(None, None, checkpoint, _app(), {"context": {"keep_last": 8}})
        self.assertIsNotNone(stats)
        self.assertGreater(stats["dropped_turns"], 0)
        self.assertLess(context_bytes(checkpoint), before)
        self.assertEqual(stats["bytes_before"], before)

        messages = checkpoint["messages"]
        calls = [call["id"] for message in messages for call in message.get("tool_calls") or []]
        results = [message["tool_call_id"] for message in messages if message["role"] == "tool"]
        # A tool result without its call (or the reverse) is rejected by OpenAI-compatible
        # endpoints, so the two sets must be exactly equal after every drop.
        self.assertEqual(sorted(calls), sorted(results))
        self.assertIn("original goal", [m.get("content") for m in messages])
        # The newest unit is never dropped.
        self.assertEqual(messages[-1]["tool_call_id"], "c59")
        placeholders = [m for m in messages if isinstance(m.get("content"), str)
                        and "compacted_turns" in m["content"]]
        self.assertEqual(len(placeholders), 1)
        payload = json.loads(placeholders[0]["content"])
        self.assertGreater(payload["compacted_turns"], 0)
        self.assertIn("builtin.artifact.get", payload["note"])

    def test_a_second_compaction_is_idempotent_below_the_threshold(self):
        checkpoint = {"messages": _tool_history()}
        first = compact(None, None, checkpoint, _app(), {"context": {"keep_last": 8}})
        self.assertIsNotNone(first)
        after = list(checkpoint["messages"])
        self.assertIsNone(compact(None, None, checkpoint, _app(), {"context": {"keep_last": 8}}))
        self.assertEqual(checkpoint["messages"], after)

    def test_cited_turns_outlive_plain_turns_but_not_the_newest_ones(self):
        messages = [{"role": "system", "content": "s"},
                    {"role": "user", "content": "goal"}]
        messages.append({"role": "assistant", "content": "CITED " + "z" * 5000,
                         "refs": [{"kind": "memory", "id": "m1", "revision": 1}]})
        for index in range(20):
            messages.append({"role": "assistant", "content": "filler-%d " % index + "x" * 2000})
        checkpoint = {"messages": messages}
        stats = compact(None, None, checkpoint, _app(), {"context": {"keep_last": 4}},
                        threshold=14000)
        self.assertIsNotNone(stats)
        text = json.dumps(checkpoint["messages"])
        self.assertIn("CITED", text, "a cited turn must outrank uncited filler")
        self.assertIn('"id": "m1"', text,
                      "the surviving cited turn must keep its provenance")

    def test_a_unit_with_pending_tool_calls_is_never_dropped(self):
        checkpoint = {"messages": _tool_history(units=40, body=4000),
                      "calls": [{"id": "c0", "name": "tool_0", "arguments": {}}]}
        stats = compact(None, None, checkpoint, _app(), {"context": {"keep_last": 4}},
                        threshold=10000)
        self.assertIsNotNone(stats)
        kept = json.dumps(checkpoint["messages"])
        self.assertIn("step 0", kept)
        self.assertIn("pending call body", kept)

    def test_the_manifest_opt_out_disables_compaction(self):
        checkpoint = {"messages": _tool_history()}
        original = json.loads(json.dumps(checkpoint["messages"]))
        self.assertIsNone(compact(None, None, checkpoint, _app(auto_compact=False),
                                  {"context": {"keep_last": 8}}))
        self.assertEqual(checkpoint["messages"], original)

    def test_artifact_ids_in_dropped_content_are_named_in_the_placeholder(self):
        messages = [{"role": "system", "content": "s"},
                    {"role": "user", "content": "goal"}]
        for index in range(12):
            body = "artifact_id='art-%02d'" % index if index == 0 else "filler " + "x" * 4000
            messages.append({"role": "assistant", "content": body})
        checkpoint = {"messages": messages}
        stats = compact(None, None, checkpoint, _app(), {"context": {"keep_last": 2}},
                        threshold=12000)
        self.assertIsNotNone(stats)
        placeholder = [m for m in checkpoint["messages"]
                       if isinstance(m.get("content"), str)
                       and "compacted_turns" in m["content"]][0]
        payload = json.loads(placeholder["content"])
        self.assertIn({"kind": "artifact", "id": "art-00"}, payload["refs"])


class _DB:
    def __init__(self):
        self.inserts = []

    def execute(self, statement, args):
        self.inserts.append((statement, args))


class _Runs:
    def __init__(self):
        self.events = []

    def event(self, run_id, name, data):
        self.events.append((run_id, name, data))


class SpillTests(unittest.TestCase):
    def setUp(self):
        self.db = _DB()
        self.runs = _Runs()
        self.platform = SimpleNamespace(store=SimpleNamespace(db=self.db), runs=self.runs)
        self.row = {"id": "run-1"}
        self.app = {"id": "app", "user_id": "driver"}

    def test_a_small_tool_result_is_not_spilled(self):
        value = {"ok": True}
        self.assertEqual(inline_tool_result(self.platform, self.row, self.app, "c1", value),
                         encode(value))
        self.assertEqual(self.db.inserts, [])

    def test_a_large_tool_result_spills_and_returns_the_artifact_id(self):
        value = {"payload": "y" * 70000}
        content = inline_tool_result(self.platform, self.row, self.app, "c1", value)
        self.assertLess(len(content.encode()), len(encode(value).encode()))
        self.assertIn("artifact_id=", content)
        self.assertEqual(len(self.db.inserts), 1)
        self.assertEqual(self.runs.events[0][1], "agent.tool_result_spilled")

    def test_spill_reports_the_full_size_and_a_bounded_preview(self):
        spilled = spill(self.platform, self.row, self.app, "body", "z" * 100000)
        self.assertEqual(spilled["bytes"], 100000)
        self.assertEqual(len(spilled["preview"]), 65536)
        self.assertIn('artifact_id=', spilled["notice"])

    def test_compaction_stats_are_recorded_as_a_run_event(self):
        record(self.platform, self.row, {"dropped_turns": 1})
        self.assertEqual(self.runs.events[0][1], "model.context_compacted")
        self.assertEqual(self.runs.events[0][2], {"dropped_turns": 1})


if __name__ == "__main__":
    unittest.main()
