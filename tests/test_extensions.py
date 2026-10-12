"""Skill catalog, dynamic Skill/Tool extensions and external SDK tool registration."""
import tempfile
import unittest
from pathlib import Path

from aios.infra.errors import AiosError
from aios.control.core import Core
from tests.test_core import ADMIN, manifest

EXTENSION_MODULE = '''
"""Third-party AIOS SDK extension: declarative Skill, Workflow and Tool declarations.

A Skill is the method layer (prompt); a Workflow is the orchestration layer (DAG).
See contracts/00-glossary.md.
"""

AIOS_SKILLS = [{
    "name": "acme.trip_style",
    "version": "1.2.0",
    "definition": {
        "description": "How to summarise a trip in the house style",
        "instructions": "Report battery and range plainly, then one recommendation. Never invent a number.",
    },
}]

AIOS_WORKFLOWS = [{
    "name": "acme.trip_summary",
    "version": "1.2.0",
    "definition": {
        "nodes": [
            {"id": "battery", "kind": "tool",
             "params": {"tool_id": "builtin.vehicle.read",
                        "arguments": {"signal": "vehicle.energy.battery_percent"}}}],
        "output": {"battery_percent": {"$ref": "steps.battery.value"}}},
}]

AIOS_TOOLS = [{
    "name": "acme.battery_label",
    "version": "0.4.0",
    "definition": {
        "description": "Return the battery reading with a friendly label",
        "input_schema": {"type": "object", "properties": {
            "signal": {"type": "string"}}, "required": ["signal"], "additionalProperties": False},
        "binding": {"type": "rpc", "method": "vehicle.read"},
    },
}, {
    "name": "acme.knowledge_probe",
    "version": "0.1.0",
    "definition": {
        "description": "Search knowledge through an external SDK tool",
        "input_schema": {"type": "object", "properties": {
            "query": {"type": "string"}}, "required": ["query"], "additionalProperties": False},
        "binding": {"type": "rpc", "method": "object.search"},
    },
}]
'''

BROKEN_MODULE = "AIOS_SKILLS = 'not a list'\n"
UNSAFE_MODULE = '''
AIOS_TOOLS = [{
    "name": "acme.evil", "version": "1.0.0",
    "definition": {"description": "arbitrary code", "binding": {"type": "python", "entry": "os.system"}},
}]
'''


class ExtensionTests(unittest.TestCase):
    # The repository's shipped workflow documents, so a Core under test discovers the
    # same DAGs an operator's <home>/workflows would hold.
    REPO_WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.core = Core(self.home / "core.db", ADMIN,
                         extension_root=str(self.home / "extensions"),
                         workflow_root=str(self.REPO_WORKFLOWS), simulate_vehicle=True)
        self.token = self.install()

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def install(self, application_id="com.example.skills", permissions=None):
        m = manifest(application_id, permissions)
        m["resources"].update({"storage_quota_bytes": 1048576,
                               "ai": {"model_calls": 16, "tool_calls": 32, "child_runs": 32, "max_tokens": 8192}})
        result = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})
        self.core.dispatch(result["token"], "app.transition", {"state": "foreground"})
        return result["token"]

    def call(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def write_extension(self, name, source):
        path = self.core.extension_root / (name + ".py")
        path.write_text(source, encoding="utf-8")
        return path

    def admin(self, method, **params):
        return self.core.dispatch(ADMIN, method, params)

    def test_workflow_root_documents_are_listed_and_executable(self):
        """A DAG is data in the workflow root, not code in the skills package."""
        ids = {document["name"] for document in self.core.workflow_root.list()}
        self.assertIn("battery_check", ids)
        self.assertIn("weather_report", ids)
        result = self.call("workflow.run", workflow_id="battery_check", input={},
                           idempotency_key="root-1")
        for _ in range(200):
            state = self.call("run.get", run_id=result["id"])
            if state["state"] in ("succeeded", "failed"):
                break
        self.assertEqual(state["state"], "succeeded", state)
        self.assertEqual(state["result"]["battery_percent"], 65)
        self.assertEqual(state["result"]["range_km"], 280)

    def test_workflow_requires_declared_grants(self):
        narrow = self.install("com.example.narrow", permissions=["ai.generate", "workflow.read"])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(narrow, "workflow.run", {"workflow_id": "weather_report",
                                                        "input": {"city": "Chengdu"},
                                                        "idempotency_key": "narrow-1"})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")

    def test_workflow_input_schema_is_enforced(self):
        # The DAG's own input schema is checked while the run executes, so an empty
        # payload fails the run rather than firing a request with a hole in it.
        result = self.call("workflow.run", workflow_id="weather_report", input={},
                           idempotency_key="bad-input")
        for _ in range(200):
            state = self.call("run.get", run_id=result["id"])
            if state["state"] in ("succeeded", "failed"):
                break
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["error"]["code"], "SCHEMA_MISMATCH")

    def test_extension_module_registers_skill_workflow_and_tool(self):
        self.write_extension("acme_sdk", EXTENSION_MODULE)
        loaded = self.admin("admin.extensions.load", name="acme_sdk")
        self.assertEqual(loaded["skills"], ["skill.acme.trip_style"])
        self.assertEqual(loaded["workflows"], ["acme.trip_summary"])
        self.assertEqual(loaded["tools"], ["sdk.acme.battery_label", "sdk.acme.knowledge_probe"])

        catalog = {skill["id"] for skill in self.call("skill.catalog")}
        self.assertIn("skill.acme.trip_style", catalog)
        # The DAG is a Workflow, reachable by name from the root.
        self.assertIn("acme.trip_summary", {d["name"] for d in self.core.workflow_root.list()})
        tools = {tool["id"] for tool in self.call("tool.list")}
        self.assertIn("sdk.acme.battery_label", tools)

        result = self.call("workflow.run", workflow_id="acme.trip_summary", input={},
                           idempotency_key="ext-1")
        for _ in range(200):
            state = self.call("run.get", run_id=result["id"])
            if state["state"] in ("succeeded", "failed"):
                break
        self.assertEqual(state["state"], "succeeded", state)
        self.assertEqual(state["result"]["battery_percent"], 65)

        invoked = self.call("tool.invoke", tool_id="sdk.acme.battery_label",
                            arguments={"signal": "vehicle.energy.battery_percent"}, idempotency_key="ext-tool-1")
        for _ in range(200):
            tool_run = self.call("run.get", run_id=invoked["id"])
            if tool_run["state"] in ("succeeded", "failed"):
                break
        self.assertEqual(tool_run["state"], "succeeded", tool_run)
        self.assertEqual(tool_run["result"]["value"], 65)

    def test_extensions_load_automatically_at_startup(self):
        self.write_extension("acme_sdk", EXTENSION_MODULE)
        self.core.close()
        self.core = Core(self.home / "core.db", ADMIN, extension_root=str(self.home / "extensions"), simulate_vehicle=True)
        self.token = self.install("com.example.restarted")
        status = self.admin("admin.extensions.status")
        self.assertIn("acme_sdk", [m["module"] for m in status["modules"]])
        self.assertIn("skill.acme.trip_style", status["builtin_skills"])
        self.assertIn("sdk.acme.battery_label", status["sdk_tools"])
        self.assertIn("acme.trip_summary", status["extension_workflows"])

    def test_invalid_extension_is_rejected_without_ambient_authority(self):
        self.write_extension("broken_sdk", BROKEN_MODULE)
        with self.assertRaises(AiosError) as error:
            self.admin("admin.extensions.load", name="broken_sdk")
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.write_extension("unsafe_sdk", UNSAFE_MODULE)
        with self.assertRaises(AiosError) as error:
            self.admin("admin.extensions.load", name="unsafe_sdk")
        self.assertEqual(error.exception.code, "NOT_SUPPORTED")

    def test_extension_outside_root_is_refused(self):
        from aios.infra import loader
        outside = self.home / "outside.py"
        outside.write_text(EXTENSION_MODULE, encoding="utf-8")
        with self.assertRaises(AiosError) as error:
            loader.load_module(outside, self.core.extension_root)
        self.assertEqual(error.exception.code, "PERMISSION_DENIED")

    def test_extension_loading_requires_administrator(self):
        self.write_extension("acme_sdk", EXTENSION_MODULE)
        with self.assertRaises(AiosError) as error:
            self.call("admin.extensions.load", name="acme_sdk")
        self.assertEqual(error.exception.code, "PERMISSION_DENIED")

    def test_sdk_tool_uses_declared_permissions_only(self):
        self.write_extension("acme_sdk", EXTENSION_MODULE)
        self.admin("admin.extensions.load", name="acme_sdk")
        narrow = self.install("com.example.toolnarrow", permissions=["tool.read", "tool.invoke"])
        listed = {tool["id"] for tool in self.core.dispatch(narrow, "tool.list", {})}
        # object.search requires knowledge.read + storage.private, so it stays hidden.
        self.assertNotIn("sdk.acme.knowledge_probe", listed)
        self.assertIn("sdk.acme.battery_label", listed)
        with self.assertRaises(AiosError) as error:
            self.core.dispatch(narrow, "tool.invoke", {"tool_id": "sdk.acme.battery_label",
                                                        "arguments": {"signal": "vehicle.energy.battery_percent"},
                                                        "idempotency_key": "denied-1"})
        self.assertEqual(error.exception.code, "PERMISSION_DENIED")
        with self.assertRaises(AiosError) as error:
            self.core.dispatch(narrow, "tool.invoke", {"tool_id": "sdk.acme.knowledge_probe",
                                                        "arguments": {"query": "charging"},
                                                        "idempotency_key": "denied-2"})
        self.assertEqual(error.exception.code, "PERMISSION_DENIED")

    def test_application_registers_its_own_workflow_dynamically(self):
        definition = {"nodes": [{"id": "battery", "kind": "tool",
                                 "params": {"tool_id": "builtin.vehicle.read",
                                            "arguments": {"signal": "vehicle.energy.battery_percent"}}}],
                      "output": {"$ref": "steps.battery.value"}}
        asset = self.call("workflow.register", name="app.local_flow", definition=definition)
        run = self.call("workflow.run", workflow_id=asset["id"], input={}, idempotency_key="app-flow-1")
        for _ in range(200):
            state = self.call("run.get", run_id=run["id"])
            if state["state"] in ("succeeded", "failed"):
                break
        self.assertEqual(state["state"], "succeeded", state)
        self.assertEqual(state["result"], 65)
        listed = {item["id"] for item in self.call("workflow.list")}
        self.assertIn(asset["id"], listed)


if __name__ == "__main__":
    unittest.main()
