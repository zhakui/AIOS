"""A service's exposure (`internal` / `api` / `external`) must be true.

The three buckets used to be directory names - `services/api/`, `services/internal/`,
`services/external/`. That called an implementation layer an interface layer, and it put a
mutable property into the filesystem: reclassifying a service meant moving it and
invalidating its git history. Now the directory is the service name (stable), and the
classification is a constant in `services/<name>/__init__.py` that this file audits:

  internal - the platform reaches it, and no application does. If it has an RPC namespace
             in the catalog, that namespace is a second door into the service and the
             declaration is a lie.
  api       - an application may call it directly, so its namespace must be catalogued
             (otherwise it is unreachable no matter what the declaration says).
  external  - it reaches outside the process, or something outside reaches in. It must not
             import a domain package it is not already allowed to depend on, because a
             boundary that depends on its neighbourhood is not a boundary.
"""
import ast
import unittest
from pathlib import Path

from aios.infra.catalog import METHOD_INDEX

ROOT = Path(__file__).resolve().parents[1] / "aios"

# Which namespace belongs to which service directory. A directory may own more than one
# prefix (knowledge owns knowledge.* and rag.*); a namespace may not be owned twice.
NAMESPACES = {
    "memory": ("memory",),
    "knowledge": ("knowledge.collection", "knowledge.document", "knowledge.ingest",
                  "knowledge.index_document", "knowledge.retrieve", "rag"),
    "objects": ("object",),
    "media": ("media",),
    "network": ("network",),
    "mcp": ("mcp",),
    "schedule": ("schedule",),
    "evaluation": ("evaluation",),
    "run": ("run",),
    "team": ("team",),
    "learning": ("learning",),
}

# Service directories that own no RPC namespace at all. This list is not a convenience: a
# directory that is in neither `NAMESPACES` nor here is unclassified, and
# `test_every_service_directory_is_classified` fails. `learning` sat in neither while owning
# a catalogued namespace and declaring itself `internal`, and nothing objected - the audit
# only ever looked at the directories somebody remembered to write down.
NO_NAMESPACE = {
    "isolate",     # the subprocess boundary; reached by the host, not over RPC
    "extensions",  # loaded by the extension host, named by a manifest on disk
    "recording",   # the internal write sink behind `evaluation.run`
}

# Namespaces that moved out of the bus into a service directory of their own. Each is
# listed here so that a new one cannot be added to the bus without also being given a
# directory - the point of the split is that the bus routes and the service decides.
FACADE_NAMESPACES = ("run", "schedule", "team")


def service_directories():
    return sorted(path.parent.name for path in (ROOT / "services").glob("*/__init__.py")
                  if path.parent.name != "steps")


def exposed(path):
    """Read the EXPOSURE constant without importing the service.

    Parsing the assignment keeps this test cheap: importing a service would drag in the
    whole platform, and this constant only ever needs to be compared against a catalogue.
    """
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "EXPOSURE" for t in node.targets):
            return node.value.value
    raise AssertionError("no EXPOSURE in " + str(path))


def exported_names(path):
    """Read a module's `__all__` without importing it."""
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            return set(ast.literal_eval(node.value))
    raise AssertionError("no __all__ in " + str(path))


class ServiceExposureTests(unittest.TestCase):
    def test_every_service_directory_is_classified(self):
        """A directory in neither list is an unaudited service.

        Every other test in this file walks `NAMESPACES`, so a directory missing from it is
        checked for having an EXPOSURE constant and for nothing else. `services/learning/`
        declared itself `internal` while owning the catalogued `learning.*` namespace, and
        because it was not in the map that no test looked at, the declaration passed. A new
        service directory has to say which it is.
        """
        classified = set(NAMESPACES) | NO_NAMESPACE
        unclassified = [name for name in service_directories() if name not in classified]
        self.assertEqual(unclassified, [],
                         f"service directories neither owning a namespace nor listed in "
                         f"NO_NAMESPACE: {unclassified}")
        self.assertEqual(sorted(classified - set(service_directories())), [],
                         "NAMESPACES/NO_NAMESPACE name a directory that does not exist")

    def test_every_service_directory_declares_its_exposure(self):
        missing = []
        for path in sorted((ROOT / "services").glob("*/__init__.py")):
            if path.parent.name == "steps":
                continue
            if "EXPOSURE" not in path.read_text(encoding="utf-8"):
                missing.append(path.parent.name)
        self.assertEqual(missing, [], "a service directory has no EXPOSURE declaration")

    def test_internal_services_have_no_namespace_of_their_own(self):
        """An `internal` service with an RPC namespace has a way in it was never given."""
        catalogued = {name for name in METHOD_INDEX}
        for directory, prefixes in sorted(NAMESPACES.items()):
            if exposed(ROOT / "services" / directory / "__init__.py") != "internal":
                continue
            surfaced = {name for name in catalogued
                        if name.startswith(prefixes)}
            self.assertEqual(surfaced, set(),
                             f"services/{directory} declares internal but owns {sorted(surfaced)}")

    def test_api_services_are_reachable(self):
        """Declaring `api` and owning nothing is the other kind of lie: an application
        would have no way to call it, so the declaration promises a door with no key."""
        for directory, prefixes in sorted(NAMESPACES.items()):
            if exposed(ROOT / "services" / directory / "__init__.py") != "api":
                continue
            owned = {name for name in METHOD_INDEX if name.startswith(prefixes)}
            self.assertTrue(owned, f"services/{directory} declares api but owns no method")

    def test_external_services_do_not_reach_into_a_domain_package(self):
        """`external` is a boundary. One that imports the domain it guards is not.

        `infra` and `policy` are the two layers everything may use and are not domains;
        what matters is that a boundary does not reach into `agent`/`runs`/`models`, which
        would let an adapter's dependency path grow into the things it is meant to keep out.
        """
        forbidden = ("..agent", "..runs", "..models")
        for directory in sorted(NAMESPACES):
            path = ROOT / "services" / directory / "__init__.py"
            if exposed(path) != "external":
                continue
            for module in sorted((ROOT / "services" / directory).glob("*.py")):
                for index, line in enumerate(module.read_text(encoding="utf-8").splitlines(), 1):
                    if line.strip().startswith("from ") and any(bind in line for bind in forbidden):
                        self.fail(f"{module.relative_to(ROOT).as_posix()}:{index}: {line.strip()}")

    def test_the_run_executor_declares_nothing(self):
        """`executors/` is not a service and must not be classified as one - it is the run
        harness's executor table, and giving it an exposure would suggest applications can
        reach it. It also has no business being catalogued: an executor is reached only by
        submitting a run, so none of these names may appear in `catalog.METHODS`."""
        source = (ROOT / "agent" / "runs" / "executors" / "__init__.py").read_text(encoding="utf-8")
        self.assertNotIn("EXPOSURE", source)
        exported = exported_names(ROOT / "agent" / "runs" / "executors" / "__init__.py")
        for name in sorted(exported):
            self.assertNotIn(name, METHOD_INDEX,
                             f"executors.{name} is catalogued as an RPC method")

    def test_the_recorder_is_not_reachable_as_a_method(self):
        """`recording` writes evaluation metrics and declares `internal`.

        An evaluation records itself by running; nothing else may write history. If the
        recorder's own namespace were catalogued, an application could append rows to the
        very table `evaluation.trend` and `evaluation.compare` read, and every regression
        report after that would be describing something the application chose. So this
        checks the directory name owns no catalogued prefix, rather than that a name it
        happens to export is absent from a list of names it would have to guess.
        """
        path = ROOT / "services" / "recording" / "__init__.py"
        self.assertEqual(exposed(path), "internal")
        owned = sorted(name for name in METHOD_INDEX
                       if name.split(".")[0] == path.parent.name)
        self.assertEqual(owned, [],
                         f"services/recording declares internal but owns {owned}")

    def test_the_bus_holds_no_namespace_router_of_its_own(self):
        """The bus routes; a service directory decides. `run_api`, `schedule_api` and
        `team_api` lived on the bus as one method each and were the only handle on those
        namespaces - which is why moving them into a facade broke an internal caller in
        `steps/agent.py` before this test existed. The routing now has to live in the
        facade, so the bus must not grow the old helper back."""
        source = (ROOT / "services" / "bus.py").read_text(encoding="utf-8")
        for namespace in FACADE_NAMESPACES:
            self.assertNotIn(f"def {namespace}_api", source,
                             f"services/bus.py still routes {namespace}.* itself")
            self.assertIn(f"self.{namespace}.handle(app, method, params)", source,
                          f"services/bus.py does not delegate {namespace}.* to its facade")

    def test_a_facade_forwards_rather_than_copies(self):
        """A facade forwards to the bus on lookup. Copying the bus's attributes at
        construction time snapshots a half-built bus, because the bus wires its
        subsystems after it builds the facades."""
        for namespace in FACADE_NAMESPACES:
            source = (ROOT / "services" / namespace / (namespace + ".py")).read_text(encoding="utf-8")
            self.assertIn("def __getattr__(self, name):", source,
                          f"services/{namespace} does not forward to the bus")
            self.assertNotIn("vars(bus)", source,
                             f"services/{namespace} copies the bus instead of forwarding")


if __name__ == "__main__":
    unittest.main()