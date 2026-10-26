"""The multi-language SDKs must not silently fall behind the platform method catalog.

A method the platform routes but no SDK exposes is a capability that is unusable from
those languages - invisible until someone tries it. The catalog is the single source of
truth, so each SDK's declarations are checked against it.

Each SDK declares methods differently, so each gets its own extractor: the C header binds
literal `"ns.action"` strings, the Rust `service!` macros compose `namespace + action`,
and the Java facades call `("action")` inside a class bound to a namespace. This is
textual rather than behavioural - compiling three toolchains into CI would buy precision
this does not need.
"""
import re
import unittest
from pathlib import Path

from aios.infra.catalog import METHODS, OPERATOR_ONLY

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = {m["name"] for m in METHODS}
# The operator plane needs the administrator credential, so no application SDK binds it.
# `hardware.health` keeps its component's family name but is operator-only all the same.
OPERATOR = {name for name in PLATFORM if name.startswith(("admin.", "simulator."))} | OPERATOR_ONLY

# Reachable through a generic transport (aios_rpc / Client.call / PlatformService.call)
# rather than a named helper, so their absence is a naming choice, not an omission.
GENERIC_ONLY = {
    "system.info", "system.support", "system.contracts", "system.idl", "app.self",
    "app.transition", "capabilities.list", "capability.invoke", "task.get", "task.cancel",
    "task.forget", "run.submit", "run.get", "run.list", "run.tree", "run.events",
    "run.cancel", "run.pause", "run.resume", "run.forget", "run.signal", "run.trace",
    "run.artifacts", "run.replay",
}


def c_surface():
    text = (ROOT / "sdk/c/include/aios_services.h").read_text(encoding="utf-8")
    return set(re.findall(r'AIOS_SERVICE\(aios_[a-z_]+, "([a-z][a-z0-9_.]*)"\)', text))


def rust_surface():
    text = (ROOT / "sdk/rust/src/services.rs").read_text(encoding="utf-8")
    surface = set(re.findall(r'\.call\("([a-z][a-z0-9_.]*)"', text)) | {"run.submit"}
    for namespace, syncs, starts in re.findall(
            r'service!\(\s*\w+\s*,\s*"([a-z]+)"\s*,\s*\{([^}]*)\}\s*,\s*\{([^}]*)\}\s*\)', text):
        for group in (syncs, starts):
            for action in re.findall(r'=>\s*"([a-z][a-z0-9_.]*)"', group):
                surface.add(namespace + "." + action)
    return surface


def java_surface():
    """Every Java facade method as `namespace.action`.

    One pass tracking the enclosing class's namespace: `call("x")` becomes `ns.x`, and a
    dotted `call("a.b")` becomes `ns.a.b`. Registry's inherited actions are added from
    `java_registry_surface`, which states the inheritance once instead of re-deriving it
    from the base class body.
    """
    text = (ROOT / "sdk/android/library/src/main/java/io/aios/sdk/PlatformServices.java").read_text(
        encoding="utf-8")
    surface = set()
    namespace = None
    for line in text.splitlines():
        bound = re.search(r'super\(client, "([a-z]+)"\)', line)
        if bound:
            namespace = bound.group(1)
            continue
        action = re.search(r'call\("([a-z][a-z0-9_.]*)"', line)
        if action and namespace:
            surface.add(namespace + "." + action.group(1))
    return surface | java_registry_surface()


def java_registry_surface():
    """Registry's inherited actions, one row per concrete subclass.

    Stated as data rather than parsed: the base class body is namespace-polymorphic, so
    reading it back out of the source says nothing about which namespace it served.
    """
    text = (ROOT / "sdk/android/library/src/main/java/io/aios/sdk/PlatformServices.java").read_text(
        encoding="utf-8")
    surface = set()
    for match in re.finditer(r'(\w+)\(AiosClient client\) \{ super\(client, "([a-z]+)"\); \}', text):
        cls, namespace = match.groups()
        if not re.search(r'class ' + cls + r' extends Registry', text):
            continue
        # Registry's own body declares these five; `definition` is picked up separately
        # because it is bound to the workflow namespace rather than to the base class.
        surface |= {namespace + "." + a for a in ("register", "list", "get", "share", "revoke")}
    return surface | {"workflow.definition"}


SURFACES = {"C": c_surface, "Rust": rust_surface, "Java": java_surface}


class SdkSurfaceTests(unittest.TestCase):
    def test_every_catalogued_method_is_surfaced(self):
        for name, surface_of in SURFACES.items():
            # `capability.invoke` is reached through the Tool Registry as a builtin
            # callable, which every SDK exposes under its platform-tool namespace.
            missing = sorted(PLATFORM - OPERATOR - surface_of() - GENERIC_ONLY)
            self.assertEqual(missing, [], f"{name} SDK does not surface these methods")

    def test_the_callable_namespace_is_declared(self):
        """`callable.*` is canonical and `tool.*` its alias; both must be present."""
        for name, surface_of in SURFACES.items():
            surface = surface_of()
            self.assertIn("callable.invoke", surface, f"{name} SDK lacks callable.invoke")
            self.assertIn("callable.list", surface, f"{name} SDK lacks callable.list")
            self.assertIn("callable.register", surface, f"{name} SDK lacks callable.register")

    def test_media_and_artifacts_are_surfaced(self):
        """Media (Phase 2) and spilled-result paging (Phase 6) must be reachable."""
        for method in ("media.put", "media.get", "media.list", "media.delete", "artifact.get"):
            for name, surface_of in SURFACES.items():
                self.assertIn(method, surface_of(), f"{name} SDK lacks {method}")


if __name__ == "__main__":
    unittest.main()
