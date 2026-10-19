"""Does run.tree report a skipped node as skipped and an unreached one as pending?

That distinction is the whole reason this method exists: the workflow engine writes a
checkpoint entry when a `when` condition is false and emits nothing (workflow.py:134-137),
so no event stream can tell "skipped" from "not reached yet".
"""
import unittest

from aios.models.backends import FixtureBackend
from tests.test_platform import PlatformCase


class WorkflowBackend(FixtureBackend):
    def generate_messages(self, messages, max_tokens=None, timeout=60.0):
        return {"text": "node output", "simulated": True,
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                "finish_reason": "stop"}


class RunTreeTests(PlatformCase):
    def run_dag(self, definition, expect="succeeded"):
        """Register, run and settle. Returns the run row (not `success`, whose result is
        whatever the `output` expression resolved to - here a bare int)."""
        wf = self.call("workflow.register", name="dag-%d" % self.sequence,
                       definition=definition)
        row = self.wait(self.submit("workflow.run", workflow_id=wf["id"], input={}))
        self.assertEqual(row["state"], expect, row.get("error"))
        return row

    def test_a_skipped_node_is_not_reported_as_pending(self):
        row = self.run_dag({
            "nodes": [
                {"id": "a", "kind": "value", "params": {"value": 1}},
                # `when` is false because `steps.a` (a node's whole output) is 1, not 99.
                # Conditions use bare operators (`eq`/`ne`/`all`/`any`/`not`).
                {"id": "skipped", "kind": "value", "depends_on": ["a"],
                 "when": {"eq": [{"$ref": "steps.a"}, 99]},
                 "params": {"value": 2}},
                {"id": "b", "kind": "value", "depends_on": ["skipped"],
                 "params": {"value": 3}},
            ],
            "output": {"$ref": "steps.b"}})

        tree = self.call("run.tree", run_id=row["id"])
        by_name = {n["name"]: n for n in tree["nodes"]}
        self.assertEqual(sorted(by_name), ["a", "b", "skipped"])
        self.assertEqual(by_name["a"]["state"], "succeeded")
        # The whole point: skipped is NOT the same as pending, and a dependent node still ran.
        self.assertEqual(by_name["skipped"]["state"], "skipped")
        self.assertTrue(by_name["skipped"]["conditional"])
        self.assertIsNone(by_name["skipped"]["run_id"])
        self.assertEqual(by_name["b"]["state"], "succeeded")
        # A skipped node is not a completed one, so it is absent from completion order.
        self.assertEqual(tree["completion_order"], ["a", "b"])

    def test_a_node_that_never_reached_is_reported_as_pending(self):
        """The inverse: a DAG that dies upstream must not claim the tail succeeded."""
        row = self.run_dag({
            "nodes": [
                {"id": "first", "kind": "tool",
                 "params": {"tool_id": "builtin.network.request",
                            "arguments": {"service": "nope", "path": "/x"}}},
                {"id": "tail", "kind": "value", "depends_on": ["first"],
                 "params": {"value": 1}},
            ],
            "output": {"$ref": "steps.tail"}}, expect="failed")

        tree = self.call("run.tree", run_id=row["id"])
        by_name = {n["name"]: n for n in tree["nodes"]}
        self.assertEqual(by_name["tail"]["state"], "pending")
        self.assertEqual(tree["completion_order"], [])
        # Which node broke the DAG, named - the checkpoint knows and nothing else did.
        self.assertEqual(tree["failure"]["node"], "first")

    def test_the_tree_carries_child_runs_with_the_labels_they_were_dispatched_with(self):
        """Node dispatch, with a readable name instead of a bare id."""
        row = self.run_dag({
            "nodes": [{"id": "only", "kind": "value", "params": {"value": 7}}],
            "output": {"$ref": "steps.only"}})

        tree = self.call("run.tree", run_id=row["id"])
        labels = [entry["label"] for entry in tree["runs"] if entry["label"]]
        self.assertIn("node-only-1", labels)
        node = next(n for n in tree["nodes"] if n["name"] == "only")
        self.assertIsNotNone(node["run_id"])
        self.assertEqual(self.call("run.get", run_id=node["run_id"])["parent_id"], row["id"])

    def test_reading_a_tree_changes_nothing(self):
        row = self.run_dag({
            "nodes": [{"id": "only", "kind": "value", "params": {"value": 7}}],
            "output": {"$ref": "steps.only"}})
        before = self.call("run.get", run_id=row["id"])
        self.call("run.tree", run_id=row["id"])
        self.assertEqual(self.call("run.get", run_id=row["id"]), before)


if __name__ == "__main__":
    unittest.main()