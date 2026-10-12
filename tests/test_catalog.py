"""The capability catalog must not drift from the methods the platform actually routes.

A method that exists in code but is missing from the catalog becomes invisible to
`capabilities.list`, which is the list a tool-picker reads. The reverse - an entry the
code never routes - makes the platform advertise something it cannot do, which is worse:
a caller plans around it and only learns at call time.

Much of this surface is reached through dynamic `kind.action` dispatch, so a literal
scan can only prove one direction completely: every method the dispatch sites name
explicitly must be catalogued. The other direction is checked as "every catalogued
method is named somewhere in the tree", which catches fabricated entries without
pretending to re-derive dynamic routing.
"""
import re
import unittest
from pathlib import Path

from aios.infra.catalog import METHODS, METHOD_INDEX

ROOT = Path(__file__).resolve().parents[1]

DISPATCH_SOURCES = ("aios/control/core.py", "aios/services/platform.py",
                    "aios/control/media.py", "aios/services/network.py")

LITERAL = re.compile(r"[\"']([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)[\"']")

# Literals that appear in those files but are not methods: permissions, resource names,
# event topics, database keys, asset fields and legacy 0.2 names that are not routed.
NOT_METHODS = {
    # permissions
    "ai.generate", "ai.embed", "ai.session", "network.request", "storage.private",
    "knowledge.read", "knowledge.write", "knowledge.share", "memory.read", "memory.write",
    "memory.share", "media.read", "media.write", "tool.read", "tool.register", "tool.invoke",
    "skill.read", "skill.run", "agent.read", "agent.run", "team.read", "team.run",
    "workflow.execute", "dataset.read", "dataset.register", "dataset.share", "rag.read",
    "mcp.call", "evaluation.run", "vehicle.state.read", "vehicle.energy.read",
    "vehicle.location.read", "vehicle.climate.read", "vehicle.climate.write",
    "audio.speech.input", "audio.speech.output", "camera.semantic.read",
    # resources
    "audio.input", "audio.output", "camera.semantic", "compute.inference",
    # event topics / meta keys
    "model.delta", "model.started", "task.delta", "run.waiting_event", "model.profiles",
    "network.finished", "network.services", "app.self", "app.state",
    # neighbouring domains, file shapes and manifest fields
    "app.id", "app.version", "user.id", "database.engine", "state.restricted",
    "vehicle.signal", "knowledge.index", "knowledge.vector_search", "schema.json",
    "workflow.json", "export.schema", "export.workflow", "export.name", "runtime.android",
}

# Reached through a dynamic `kind.action` dispatch, so no literal names them.
DYNAMIC_METHODS = {
    "tool.list", "session.list", "workflow.list", "dataset.list", "agent.list",
    "team.list", "run.list", "skill.list", "media.list", "schedule.list",
    "knowledge.retrieve",
}


class CatalogCoverageTests(unittest.TestCase):
    def test_entries_are_unique_and_well_formed(self):
        self.assertEqual(len(METHOD_INDEX), len(METHODS), "duplicate method name in the catalog")
        for entry in METHODS:
            self.assertRegex(entry["name"], r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$", entry["name"])
            self.assertIsInstance(entry["permission"], tuple)
            self.assertTrue(all(isinstance(p, str) and p for p in entry["permission"]), entry["name"])
            self.assertTrue(entry["contract"], entry["name"])
            self.assertTrue(entry["side_effects"], entry["name"])

    def test_every_dispatched_literal_is_catalogued(self):
        routed = set()
        for relative in DISPATCH_SOURCES:
            text = (ROOT / relative).read_text(encoding="utf-8")
            for name in LITERAL.findall(text):
                if name in NOT_METHODS or name.startswith(("aios.", "com.", "json.")):
                    continue
                if name.count(".") != 1:
                    continue
                routed.add(name)
        routed |= DYNAMIC_METHODS
        missing = sorted(routed - set(METHOD_INDEX))
        self.assertEqual(missing, [], "dispatched but absent from the catalog")

    def test_no_catalogued_method_is_fabricated(self):
        """Every catalogued name must appear somewhere in the tree: a catalog that
        invents a method sends tool-pickers looking for something the code never had."""
        corpus = []
        for path in ROOT.glob("aios/**/*.py"):
            corpus.append(path.read_text(encoding="utf-8", errors="ignore"))
        corpus = "\n".join(corpus)
        invented = sorted(name for name in METHOD_INDEX
                          if ('"%s"' % name) not in corpus and ("'%s'" % name) not in corpus)
        self.assertEqual(invented, [], "catalogued but never named in the code")


if __name__ == "__main__":
    unittest.main()
