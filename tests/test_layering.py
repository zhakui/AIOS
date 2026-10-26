"""The import graph must respect the layer order in AGENTS.md section 1.

    infra (errors/schema/signing/egress/catalog, database, package)
                                                    L0   stateless primitives
    policy                      L1   cross-domain rules: permissions, ACL, guardrails
    domain packages             L2   agent, models, services
    control                     L3   assembly, authentication, resource boundary
    simulator                   L3   the hardware side of that boundary, fake or absent
    interface / sdk             L4   protocol adapters

A violation is any module in a lower layer importing from a higher one. Three rules were
broken during the terminology work and are what this file exists to prevent:

1. ``policy/learning.py`` imported ``agent.runs`` - Learning was moved to ``aios/learning/``.
2. ``infra/loader.py`` imported ``skills.markdown`` - the Markdown compilation
   moved up to ``services/extensions.py``.
3. ``infra`` was three sibling packages (``foundation``, ``storage``, ``packaging``) that
   had to be classified together anyway - they are now one.

Cross-layer imports *within* L2 are not forbidden by the rule and are not checked here:
what matters is that nothing below reaches upward. The same holds within L3, which is why
``control`` may name ``simulator`` - it constructs the adapter and has to know whether the
attached one is the simulator - while neither may reach into L2 sideways.
"""
import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "aios"

# Dependencies expressed as strings, which no AST walk can see. importlib.find_spec and
# python -m both reach a module without an import statement, so each one is declared here
# - if a new entry appears, it is a decision that has to be made explicitly.
DYNAMIC_REFERENCES = frozenset({
    "aios.services.isolate.process_host",
    "aios.services.isolate.parser_worker",
})

LAYERS = {
    "infra": 0,
    "policy": 1,
    "agent": 2, "models": 2, "services": 2, "hal": 2,
    "control": 3,
    # `simulator` is L3, not L4. It is not a protocol adapter the control plane must not
    # know about: it is the hardware side of the control plane's own boundary, and the
    # control plane constructs the default adapter (the one that refuses) and asks whether
    # the attached adapter is the simulator. An L4 placement would forbid exactly the
    # construction the design requires, and the fix would be injection at the composition
    # root, which is a larger change than the layering question is worth on its own.
    "simulator": 3,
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
        """An adapter layer may call into control; control may never call back into it.

        `interface/` and `sdk/` adapt a protocol and sit above the control plane for the
        same reason: the control plane decides what is allowed, so an adapter it imported
        would be a dependency pointing back at the thing it exists to isolate.
        """
        adapter_layers = {"interface", "sdk"}
        offenders = []
        for path in sorted((ROOT / "control").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT)
            for target in imports_of(path, relative):
                if target.split(".")[1:2] and target.split(".")[1] in adapter_layers:
                    offenders.append(relative.as_posix())
        self.assertEqual(offenders, [], "control imports an adapter layer")

    def test_the_simulator_does_not_import_a_domain(self):
        """A simulator stands in for hardware, so it may not depend on the thing it fakes.

        If `simulator/` reached into `agent/`, `models/` or `services/`, a simulated run
        would be exercising a different code path from a real one, which is the opposite of
        what a simulator is for."""
        domains = {"agent", "models", "services"}
        sideways = []
        for path in sorted((ROOT / "simulator").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT)
            for target in imports_of(path, relative):
                if target.split(".")[1:2] and target.split(".")[1] in domains:
                    sideways.append(relative.as_posix())
        self.assertEqual(sideways, [], "the simulator reaches into a domain package")

    def test_the_hal_depends_only_on_infra(self):
        """HAL is a device boundary, not a second control plane.

        It may know the contracts and error model (`infra`), but not policy, the agent,
        services, control, the simulator or the SDK. The simulator is injected from
        `Core`, so a fake never becomes an import dependency of the real path.
        """
        allowed = {"infra"}
        offenders = []
        for path in sorted((ROOT / "hal").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT)
            for target in imports_of(path, relative):
                parts = target.split(".")
                if len(parts) >= 2 and parts[0] == "aios" and parts[1] in LAYERS \
                        and parts[1] not in allowed and parts[1] != "hal":
                    offenders.append("%s imports %s" % (relative.as_posix(), target))
        self.assertEqual(offenders, [], "HAL reaches above infra")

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
        # The reachable *packages*, not the reachable services. `agent` is one package
        # holding seven former top-level ones, so the whole domain is a single entry - and
        # the packages under `services/` (memory, knowledge, media, ...) are no longer the
        # unit at all: what matters is which package a service imports, not what it is
        # called.
        allowed = {
            "agent": {"infra", "policy"},
            "models": {"infra", "policy"},
        }
        actual = {package: sorted(packages) for package, packages
                  in sorted(self._package_reach(LAYERS).items())
                  if package in allowed}
        expected = {package: sorted(packages) for package, packages in sorted(allowed.items())}
        self.assertEqual(actual, expected, "a vertical package imports outside its seam")

    def test_services_is_the_only_domain_hub(self):
        """`services` is the only domain package that reaches another domain package widely.

        It is the in-process bus, so it has to reach across the domain; anything else doing
        the same would be a second bus. The test once named `agent`/`skills` too, when the
        agent domain was seven separate top-level packages that reached each other. Now
        those edges are inside `agent/` and invisible here, so the invariant is simply that
        no *other* L2 package grows a wide reach.
        """
        domain = {name for name, layer in LAYERS.items() if layer == 2}
        reach = self._package_reach(domain)
        hubs = {package: len(packages & domain)
                for package, packages in reach.items()
                if LAYERS.get(package) == 2 and package != "services"}
        wide = sorted(package for package, count in hubs.items() if count >= 3)
        self.assertEqual(wide, [],
                        "a domain package other than services reaches as widely as the bus")

    def test_the_agent_domain_does_not_import_a_service(self):
        """The run domain reaches a service through the platform, never by importing it.

        `agent/runs/router.py` needs to parse a document while ingesting one, and the
        obvious way to get at the parser is `from ...services.knowledge.documents import
        parse_document`. That closes a loop: `services/bus.py` imports the router, so the
        router importing a service makes the two import each other, and the cycle only
        survives today because `services/__init__` resolves its names lazily. The parser is
        reached as `self.documents.parse(...)` instead, and this holds that in place.
        """
        offenders = []
        for path in sorted((ROOT / "agent").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if re.search(r"^from\s+\.*services\b", stripped) or \
                        re.search(r"^import\s+.*\bservices\b", stripped):
                    offenders.append(f"{path.relative_to(ROOT).as_posix()}:{index}: {stripped}")
        self.assertEqual(offenders, [], "the agent domain imports a service directly")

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
        step = (ROOT / "agent/runs/router.py").read_text(encoding="utf-8")
        self.assertIn("self.model_gateway.submit(", step)
        self.assertIn("self.model_gateway.get(", step)

    def test_services_reaches_the_agent_only_at_named_seams(self):
        """Two service modules may know the agent domain, and each has a reason.

        `bus.py` is the composition root: it constructs the run engine, router, tools and
        skills and hands them to every namespace. `extensions/extensions.py` compiles an
        external asset into an agent definition, so it names the definition layer by
        construction. Any *other* service importing `agent` would make the bus optional and
        the dependency boundary a matter of habit rather than design. Shared constants
        (`TERMINAL`, run-kind permissions) live in `infra` precisely so this list stays at
        two.
        """
        allowed = {"services/bus.py", "services/extensions/extensions.py"}
        offenders = []
        for path in sorted((ROOT / "services").rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT)
            for target in imports_of(path, relative):
                if target == "aios.agent" or target.startswith("aios.agent."):
                    if relative.as_posix() not in allowed:
                        offenders.append(f"{relative.as_posix()} imports {target}")
        self.assertEqual(offenders, [], "a service module reaches the agent domain directly")

    def test_the_plan_executor_does_not_import_the_react_executor(self):
        """Plan-and-Execute may be dispatched *from* ReAct; it may not call back into it.

        The two executors used to import each other lazily so a planner fallback could jump
        straight into `step_react`. The fallback is now a checkpoint flag read by
        `agent.step_agent` on the next tick, which leaves `agent_plan.py` a leaf. An import
        added here would quietly restore the cycle.
        """
        path = ROOT / "agent" / "runs" / "executors" / "agent_plan.py"
        targets = imports_of(path, path.relative_to(ROOT))
        self.assertNotIn("aios.agent.runs.executors.agent", targets)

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

    def test_every_dynamic_reference_is_declared(self):
        """A dependency expressed as a string is invisible to an AST walk.

        `control/supervisor.py` reaches the process host through
        `importlib.find_spec`, and the document parser is invoked as
        `python -m aios.services.isolate.parser_worker`. Neither appears as an
        `ast.Import`, so a package could depend on anything and never be
        noticed. Each one must be named in `DYNAMIC_REFERENCES`: the point is
        that there are two of them, and each is a decision that was made on
        purpose.
        """
        pattern = re.compile(r"""find_spec\(\s*["'](aios\.[\w.]+)["']|\s*-m[,\s]+["'](aios\.[\w.]+)["']""")
        undeclared = []
        for path in sorted(ROOT.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for first, second in pattern.findall(line):
                    name = first or second
                    if name not in DYNAMIC_REFERENCES:
                        undeclared.append(f"{path.relative_to(ROOT).as_posix()}:{index}: {name}")
        self.assertEqual(undeclared, [], "undeclared dynamic import")

    def test_declared_dynamic_references_point_downward(self):
        """The two declared references must not reach into a higher layer."""
        for name in sorted(DYNAMIC_REFERENCES):
            top = name.split(".")[1]
            self.assertIn(top, LAYERS, name)
            self.assertLessEqual(LAYERS[top], LAYERS["control"],
                                 "a dynamic import reaches above the control plane")

    def test_the_client_layers_do_not_import_the_domain(self):
        """L4 adapts; it does not contain business rules.

        `sdk/client.py` used to import `runtime.ai_runtime` for a 5-element constant, and
        `interface/facades.py` called into `tools.registry` and `skills.markdown` - protocol
        adapters reaching into the domain they are meant to hide. The facades moved into
        `aios.sdk`, which closed them as a cycle but would leave the same defect one package
        over, so the rule covers both.
        """
        # `infra` and `policy` are the two layers every package may use; a domain package is
        # one that lives above them and encodes a capability. `tools.implementation` is
        # exempt: it is a pure function over a declaration, not the tool layer - a client
        # needs to resolve what a contract points at without constructing the registry.
        domain = {name for name, layer in LAYERS.items() if layer == 2}
        pure_leaves = {"agent.tools.implementation"}
        offenders = []
        for package in ("interface", "sdk"):
            for path in sorted((ROOT / package).rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if not line.strip().startswith(("from ", "import ")):
                        continue
                    for name in re.findall(r"(?:from|import)\s+\.{0,3}([\w.]+)", line):
                        if name in pure_leaves:
                            continue
                        top = name.split(".")[0]
                        if top in domain:
                            offenders.append(f"{path.relative_to(ROOT).as_posix()}:{index}: {line.strip()}")
        # The CLI is the composition entry point, so it may read the model configuration
        # that `Core` will otherwise have to be handed. That is composition, not a rule;
        # everything else in L4 must stay out of the domain.
        allowed = {"interface/cli.py"}
        offenders = [line for line in offenders
                     if not any(line.startswith(prefix) for prefix in allowed)]
        self.assertEqual(offenders, [], "a protocol adapter imports a domain package")


if __name__ == "__main__":
    unittest.main()
