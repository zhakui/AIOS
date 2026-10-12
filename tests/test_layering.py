"""The import graph must respect the layer order in AGENTS.md section 1.

    infra (errors/schema/signing/egress/catalog, database, package)
                                                    L0   stateless primitives
    policy                      L1   cross-domain rules: permissions, ACL, guardrails
    domain packages             L2   runtime, agent, services, skills, tools, rag, memory,
                                     session, mcp, prompt, workflows, learning
    control                     L3   assembly, authentication, resource boundary
    interface / sdk             L4   protocol adapters

A violation is any module in a lower layer importing from a higher one. Three rules were
broken during the terminology work and are what this file exists to prevent:

1. ``policy/learning.py`` imported ``agent.runs`` - Learning was moved to ``aios/learning/``.
2. ``infra/loader.py`` imported ``skills.markdown`` - the Markdown compilation
   moved up to ``services/extensions.py``.
3. ``infra`` was three sibling packages (``foundation``, ``storage``, ``packaging``) that
   had to be classified together anyway - they are now one.

Cross-layer imports *within* L2 are not forbidden by the rule and are not checked here:
what matters is that nothing below reaches upward.
"""
import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "aios"

LAYERS = {
    "infra": 0,
    "policy": 1,
    "models": 2, "assets": 2, "runs": 2, "services": 2, "skills": 2, "tools": 2,
    "workflows": 2, "prompt": 2,
    "control": 3,
    "interface": 4, "sdk": 4,
}


def imports_of(path, relative):
    """Every `aios.*` module this file imports, including relative ones."""
    targets = []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return targets
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            base = relative.parts[:len(relative.parts) - node.level]
            if node.module:
                targets.append(".".join(("aios",) + base + tuple(node.module.split("."))))
        elif isinstance(node, ast.ImportFrom) and node.module:
            targets.append(node.module)
        elif isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
    return targets


class LayeringTests(unittest.TestCase):
    def test_no_upward_imports(self):
        violations = []
        for path in sorted(ROOT.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT)
            if len(relative.parts) < 2 or relative.parts[0] not in LAYERS:
                continue
            origin = LAYERS[relative.parts[0]]
            for target in imports_of(path, relative):
                parts = target.split(".")
                if len(parts) < 2 or parts[0] != "aios" or parts[1] not in LAYERS:
                    continue
                if LAYERS[parts[1]] > origin:
                    violations.append("%s (%s) imports %s (%s)"
                                      % (relative.as_posix(), origin, target, LAYERS[parts[1]]))
        self.assertEqual(violations, [], "upward imports violate the layer order")

    def test_lowest_layers_import_nothing_but_downward(self):
        """L0/L1 must not reach L2+: that is what keeps the rule layer stable."""
        reach = {0: set(), 1: set()}
        for path in sorted(ROOT.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT)
            if len(relative.parts) < 2 or relative.parts[0] not in LAYERS:
                continue
            origin = LAYERS[relative.parts[0]]
            if origin > 1:
                continue
            for target in imports_of(path, relative):
                parts = target.split(".")
                if len(parts) >= 2 and parts[0] == "aios" and parts[1] in LAYERS:
                    reach[origin].add((relative.parts[0], parts[1]))
        self.assertEqual(reach[0] & {(o, d) for o, d in reach[0] if LAYERS[d] >= 2}, set(),
                         "L0 reaches a domain package")
        self.assertEqual({(o, d) for o, d in reach[1] if LAYERS[d] >= 2}, set(),
                         "policy reaches a domain package")

    def test_adapters_do_not_import_the_control_plane(self):
        """`interface/` is a protocol adapter: it may call into control, never the reverse."""
        offenders = []
        for path in sorted((ROOT / "control").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT)
            for target in imports_of(path, relative):
                if target.startswith("aios.interface") or target.startswith("aios.sdk"):
                    offenders.append(relative.as_posix())
        self.assertEqual(offenders, [], "control imports a protocol adapter")

    def _package_reach(self, layers):
        """For each package, the set of packages it imports that sit in `layers`."""
        reach = {}
        for path in sorted(ROOT.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT)
            if len(relative.parts) < 2 or relative.parts[0] not in LAYERS:
                continue
            package = relative.parts[0]
            found = reach.setdefault(package, set())
            for target in imports_of(path, relative):
                parts = target.split(".")
                if len(parts) >= 2 and parts[0] == "aios" and parts[1] in layers \
                        and parts[1] != package:
                    found.add(parts[1])
        return reach

    def test_model_and_run_verticals_are_decoupled(self):
        """V1 (runtime) and V2 (runs/agent) must not depend on the bus or on control.

        This is the seam the vertical split depends on: `services` is the in-process bus
        and `control` is the assembly point, so a domain package reaching for either one
        means the two verticals are no longer separable. Each package's full reach across
        the whole layer is asserted, not just what one file happens to import.
        """
        # The reachable *packages*, not the reachable services: `memory`, `session`,
        # `knowledge`, `objects`, `media`, `network`, `mcp`, `schedule`, `extensions`,
        # `evaluation` and `learning` are now directories under `services/`, and what
        # matters is which package they import, not what they are called.
        allowed = {
            "runs": {"infra", "policy"},
            "assets": {"infra", "policy"},
            "prompt": {"infra", "policy"},
            "workflows": {"infra", "policy"},
            "models": {"infra", "policy"},
            "tools": {"infra", "policy"},
            "skills": {"infra", "policy", "assets", "prompt", "tools"},
        }
        actual = {package: sorted(packages) for package, packages
                  in sorted(self._package_reach(LAYERS).items())
                  if package in allowed}
        expected = {package: sorted(packages) for package, packages in sorted(allowed.items())}
        self.assertEqual(actual, expected, "a vertical package imports outside its seam")

    def test_services_is_the_only_domain_hub(self):
        """Only `services` and `skills` reach three or more other domain packages.

        `services` is the in-process bus and has to shrink before the vertical split can
        move it out of the way; anything else reaching that widely would be a second bus.
        """
        domain = {name for name, layer in LAYERS.items() if layer == 2}
        hubs = {package: len(packages & domain)
                for package, packages in self._package_reach(domain).items()
                if LAYERS.get(package) == 2}
        wide = sorted(package for package, count in hubs.items() if count >= 3)
        self.assertEqual(wide, ["services", "skills"],
                         "a domain package other than services and skills is a hub")

    def test_services_does_not_name_the_model_layer(self):
        """V2 reaches V1 only through `model_gateway`, never by calling `runtime`.

        The one permitted mention is the construction site, where the in-process runtime
        is wrapped. Every other reference would be a direct call, and the dispatch path
        must go through the gateway for an RPC implementation to be a swap.
        """
        offenders = []
        for path in sorted((ROOT / "services").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                # Call sites only. `core.runtime.on_delta = ...` is V1's dependency-injection
                # hook being wired, and `InProcessModelGateway(core.runtime)` is the
                # construction site; neither is a model call.
                if re.search(r"core\.runtime\.\w+\s*\(", stripped) or \
                        re.search(r"\bfrom\s+\.\.?\.?runtime\b", stripped):
                    offenders.append(f"{path.relative_to(ROOT).as_posix()}:{index}: {stripped}")
        self.assertEqual(offenders, [], "services calls the model layer directly")

        # and the model dispatch itself goes through the seam
        step = (ROOT / "services/platform.py").read_text(encoding="utf-8")
        self.assertIn("self.model_gateway.submit(", step)
        self.assertIn("self.model_gateway.get(", step)

    def test_every_layer_package_is_mapped(self):
        """A new top-level package is a new layer decision and must be classified."""
        unmapped = sorted(child.name for child in ROOT.iterdir()
                          if child.is_dir() and child.name not in LAYERS
                          and child.name != "__pycache__")
        self.assertEqual(unmapped, [], "unclassified package under aios/")

    def test_the_rule_layer_issues_no_sql(self):
        """`policy/` decides; `infra.database.repos` queries.

        The rule layer is shared by every domain package precisely so none of them has to
        depend on another for it. A statement inside it would tie a rule to the physical
        schema, and every later column rename would have to edit the rules.
        """
        offenders = []
        for path in sorted((ROOT / "policy").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#") or stripped.startswith('"""'):
                    continue
                if re.search(r"\.db\.execute|\bdb\.commit\b|\bdb\.rollback\b", stripped) or \
                        re.match(r".*\b(INSERT INTO|UPDATE |DELETE FROM|CREATE TABLE|ALTER TABLE)", stripped, re.I):
                    offenders.append(f"{path.relative_to(ROOT).as_posix()}:{index}: {stripped}")
        self.assertEqual(offenders, [], "policy/ must not issue SQL; use infra.database.repos")

    def test_the_model_layer_is_reached_only_through_its_gateway(self):
        """`models` is the V1 vertical; above it, only the seam is allowed.

        ADR-003 makes "every model call goes through the gateway" the precondition for
        replacing the model layer with an RPC implementation. Without this rule the seam
        is decorative, because `runs` reached `core.runtime` directly.
        """
        offenders = []
        for package in ("runs", "services", "workflows", "control"):
            directory = ROOT / package
            if not directory.is_dir():
                continue
            for path in sorted(directory.rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    stripped = line.strip()
                    if stripped.startswith("#"):
                        continue
                    if re.search(r"from \.{1,4}models\.(?!gateway\b)\w+", stripped) or \
                            re.search(r"from aios\.models\.(?!gateway\b)\w+", stripped):
                        offenders.append(f"{path.relative_to(ROOT).as_posix()}:{index}: {stripped}")
        self.assertEqual(offenders, [], "the model layer is reached without its gateway")


if __name__ == "__main__":
    unittest.main()
