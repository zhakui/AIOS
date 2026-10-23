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
import tempfile
import unittest
from pathlib import Path

from aios.control.admin import Admin
from aios.control.core import Core
from aios.infra.catalog import METHODS, METHOD_INDEX
from aios.infra.errors import AiosError
from aios.infra.manifest import PERMISSIONS
from tests.test_core import ADMIN, manifest

ROOT = Path(__file__).resolve().parents[1]

DISPATCH_SOURCES = ("aios/control/core.py", "aios/services/bus.py",
                    "aios/services/media/media.py", "aios/services/network/network.py")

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
    "vehicle.signal", "object.index", "object.vector_search", "schema.json",
    "workflow.json", "export.schema", "export.workflow", "export.name", "runtime.android",
    # trace event and owner names emitted by `Core._forwarder` and the instrumented
    # flows. Same kind of literal as the run_events names above: a name for the log, not
    # a method anything dispatches.
    "services.bus", "control.core", "control.router",
    "dispatch.enter", "dispatch.app", "dispatch.operator", "dispatch.failed",
    "route.app_call", "error.dispatch.failed", "core.closed",
    "trace.enabled", "trace.disabled",
    "step.enter", "step.wait", "run.finished", "run.pending_dropped",
    "run.resumed_marker_dropped",
    "model.marker_absent", "model.submitted", "model.consumed",
    "task.submit", "task.reused", "agent.planned_tools", "signal.read",
    "transition.enter", "transition.settled",
    "scheduler.pass_failed", "scheduler.restart",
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

    def test_every_permission_a_method_names_exists(self):
        """A catalog entry whose permission is not a real grant is undiscoverable.

        The method still routes, so the failure is silent: it never shows up in
        `capabilities.list` and its error names a permission the operator cannot grant.
        Five entries use a placeholder rather than a literal grant (`vehicle`, `resource`,
        `run.kind`, `schedule.kind`, `capability.*`) and are handled by `_permits`.
        """
        pseudo = {"resource", "vehicle", "run.kind", "schedule.kind"}
        unknown = sorted({permission for entry in METHODS for permission in entry["permission"]
                          if permission not in PERMISSIONS and permission not in pseudo
                          and not permission.startswith("capability.")})
        self.assertEqual(unknown, [], "catalog names a permission that is not a grant")

    def test_every_operator_route_is_catalogued(self):
        """The whole `admin.*` / `simulator.*` plane used to be absent from the catalog.

        Not catalogued meant not advertised by `system.contracts` and not covered by the
        SDK surface tests - 32 routable methods nobody could discover.
        """
        self.assertEqual(sorted(set(Admin.ROUTES) - set(METHOD_INDEX)), [],
                         "operator route is routable but absent from the catalog")

    def test_dispatch_refuses_a_method_the_catalog_does_not_name(self):
        """The catalog is the source of truth at the entry point.

        Before this, a typo in a method name fell through several routing tables to a
        generic 404 while a catalogued method could be advertised and never routed.
        """
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        core = Core(Path(temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        try:
            with self.assertRaises(AiosError) as caught:
                core.dispatch(ADMIN, "agent.regsiter", {})  # a typo, not a method
            self.assertEqual(caught.exception.code, "METHOD_NOT_FOUND")
        finally:
            core.close()

    def test_the_capability_list_can_actually_be_produced(self):
        """`capabilities.list` is the list a tool-picker reads, and it must answer.

        It called `describe()` without importing it, so the method raised
        `NameError: name 'describe' is not defined` on every call. Nothing caught it:
        the catalog tests check that the catalog *lists* the method and that its
        permission is well-formed, and no test ever called it. The method was
        routable, advertised, and broken - and the failure was a `NameError` deep
        inside a router, which is the one shape an error handler above it will not
        recognize as "this method is not implemented".
        """
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        core = Core(Path(temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.addCleanup(core.close)
        m = manifest(permissions=["ai.generate"])
        token = core.dispatch(ADMIN, "admin.apps.install",
                              {"manifest": m, "grants": m["permissions"]})["token"]
        core.dispatch(token, "app.transition", {"state": "foreground"})
        listed = core.dispatch(token, "capabilities.list", {})
        self.assertTrue(listed, "the capability list was empty")
        # Every entry names what it is and what it needs, because a tool-picker
        # reads those two fields and nothing else.
        for item in listed:
            self.assertIn("name", item)
            self.assertIn("permission", item)
        # The method the platform routes is in the list the platform advertises.
        self.assertIn("ai.generate", [item["name"] for item in listed])

    def test_an_application_credential_cannot_reach_the_operator_plane(self):
        """A catalog entry with no permission is not an invitation.

        `admin.*` and `simulator.*` carry `None` so they never appear in `describe()`;
        the kernel still refuses them for an installation credential, and the catalog
        saying so must not become a shortcut around that.
        """
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        core = Core(Path(temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        try:
            m = manifest()
            token = core.dispatch(ADMIN, "admin.apps.install",
                                  {"manifest": m, "grants": m["permissions"]})["token"]
            for method in ("admin.apps.list", "simulator.vehicle.set"):
                with self.assertRaises(AiosError, msg=method) as caught:
                    core.dispatch(token, method, {})
                self.assertEqual(caught.exception.code, "PERMISSION_DENIED", method)
        finally:
            core.close()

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
