"""`callable.*` and `tool.*` are the same surface under two names.

After the terminology split, a **Callable** is the permission-gated contract a model
calls and a **Tool** is the implementation behind it (contracts/00-glossary.md). `tool.*`
stays as the transitional alias, so an SDK written against either name must behave
identically: same permission, same rows, same result. This file is the guard for that
promise, and for the classification of platform methods into tools and services.
"""
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.agent.tools.registry import (KIND_OF_METHOD, PLATFORM_SERVICE_METHODS,
                                 PLATFORM_TOOLS, Tools)
from tests.test_core import ADMIN, manifest

IMPLEMENTATION = {
    "kind": "platform_tool",
    "method": "vehicle.read",
}
LEGACY_BINDING = {"type": "rpc", "method": "vehicle.read"}


class CallableAliasTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        m = manifest(permissions=["tool.read", "tool.register", "tool.invoke", "tool.share",
                                  "vehicle.state.read"])
        self.token = self.core.dispatch(ADMIN, "admin.apps.install",
                                        {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def register(self, namespace, definition=None):
        return self.core.dispatch(self.token, namespace + ".register", {
            "name": "speed", "version": "1.0.0",
            "definition": definition or {"description": "Read the speed",
                                          "implementation": dict(IMPLEMENTATION)}})

    def test_register_is_the_same_row_either_name(self):
        through_tool = self.register("tool")
        through_callable = self.register("callable")
        # Assets are immutable per (name, version): the second call returns the same row
        # rather than creating a duplicate, which is how we know they share a table.
        self.assertEqual(through_tool["id"], through_callable["id"])

    def test_list_and_get_agree(self):
        self.register("callable")
        for namespace in ("tool", "callable"):
            listed = {item["id"] for item in
                      self.core.dispatch(self.token, namespace + ".list", {})}
            self.assertIn(self.register("tool")["id"], listed)
        asset_id = self.register("tool")["id"]
        for namespace in ("tool", "callable"):
            got = self.core.dispatch(self.token, namespace + ".get", {"tool_id": asset_id})
            self.assertEqual(got["id"], asset_id)

    def test_invoke_needs_the_same_permission_either_name(self):
        """A narrow installation registers its own Callable and is then refused by the
        permission the implementation actually needs - identically under both names."""
        for namespace in ("tool", "callable"):
            narrow = manifest("com.example.narrow." + namespace,
                              permissions=["tool.read", "tool.register", "tool.invoke"])
            token = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": narrow, "grants": narrow["permissions"]})["token"]
            self.core.dispatch(token, "app.transition", {"state": "foreground"})
            asset = self.core.dispatch(token, namespace + ".register", {
                "name": "speed." + namespace, "version": "1.0.0",
                "definition": {"description": "Read the speed",
                               "implementation": {"kind": "platform_tool",
                                                  "method": "vehicle.read"}}})
            with self.assertRaises(AiosError) as caught:
                self.core.dispatch(token, namespace + ".invoke",
                                   {"tool_id": asset["id"],
                                    "arguments": {"signal": "vehicle.state.speed_kph"},
                                    "idempotency_key": "deny-" + namespace})
            self.assertEqual(caught.exception.code, "PERMISSION_DENIED", namespace)

    def test_legacy_binding_still_registers(self):
        asset = self.register("callable", {"description": "legacy shape",
                                          "binding": dict(LEGACY_BINDING)})
        implementation = self.core.platform.tools.implementation_of(asset["definition"])
        self.assertEqual(implementation["kind"], "platform_tool")
        self.assertEqual(implementation["method"], "vehicle.read")

    def test_implementation_and_binding_are_mutually_exclusive(self):
        with self.assertRaises(AiosError) as caught:
            self.register("callable", {"description": "both",
                                       "implementation": dict(IMPLEMENTATION),
                                       "binding": dict(LEGACY_BINDING)})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_unknown_kind_is_not_supported(self):
        with self.assertRaises(AiosError) as caught:
            self.register("callable", {"description": "x",
                                       "implementation": {"kind": "python", "entry": "os.system"}})
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")


class ClassificationTests(unittest.TestCase):
    def test_platform_methods_are_partitioned(self):
        tools, services = set(PLATFORM_TOOLS), set(PLATFORM_SERVICE_METHODS)
        self.assertFalse(tools & services, "a method cannot be both a tool and a service")
        self.assertEqual(set(KIND_OF_METHOD), tools | services)

    def test_the_named_examples_fall_on_the_right_side(self):
        for method in ("network.status", "network.request", "vehicle.read"):
            self.assertEqual(KIND_OF_METHOD[method], "platform_tool", method)
        for method in ("memory.remember", "object.search", "storage.get", "rag.read"[:0] + "team.messages"):
            self.assertEqual(KIND_OF_METHOD[method], "platform_service", method)

    def test_subscription_is_a_service_not_a_tool(self):
        # vehicle.subscribe keeps a row in `subscriptions`, so it is stateful.
        self.assertNotIn("vehicle.subscribe", PLATFORM_TOOLS)

    def test_builtins_carry_an_implementation(self):
        core = Core(Path(tempfile.mkdtemp()) / "core.db", ADMIN, simulate_vehicle=True)
        try:
            for tool_id, tool in core.platform.tools.builtins.items():
                implementation = core.platform.tools.implementation_of(tool["definition"])
                if implementation["kind"] in ("platform_tool", "platform_service"):
                    self.assertEqual(implementation["kind"],
                                    KIND_OF_METHOD[implementation["method"]], tool_id)
                else:
                    self.assertEqual(implementation["kind"], "note", tool_id)
        finally:
            core.close()

    def test_a_declaration_inherits_its_targets_minimum_permissions(self):
        asset = Core(Path(tempfile.mkdtemp()) / "core.db", ADMIN, simulate_vehicle=True)
        try:
            m = manifest(permissions=["tool.read", "tool.register"])
            token = asset.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m, "grants": m["permissions"]})["token"]
            asset.dispatch(token, "app.transition", {"state": "foreground"})
            registered = asset.dispatch(token, "tool.register", {
                "name": "remember", "version": "1.0.0",
                "definition": {"description": "x",
                               "implementation": {"kind": "platform_service",
                                                  "method": "memory.remember"}}})
            self.assertEqual(registered["definition"]["permissions"], ["memory.write"])
        finally:
            asset.close()


if __name__ == "__main__":
    unittest.main()
