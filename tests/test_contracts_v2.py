import json
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.manifest import PERMISSIONS, validate_manifest
from aios.infra.schema import check_schema, validate
from tests.test_core import ADMIN, manifest

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "contracts" / "app-manifest.schema.json"


class ContractsV2Tests(unittest.TestCase):
    def test_the_published_schema_lists_every_permission_the_code_accepts(self):
        # `validate_manifest` is the enforcing path; the JSON Schema is documentation. It
        # silently fell 22 permissions behind, so an app reading it could not tell which
        # grants were real. Pin the two together.
        document = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        declared = set(document["properties"]["permissions"]["items"]["anyOf"][0]["enum"])
        self.assertEqual(declared - set(PERMISSIONS), set(),
                         "schema advertises permissions the runtime rejects")
        self.assertEqual(set(PERMISSIONS) - declared, set(),
                         "runtime accepts permissions the published schema omits")

    def test_the_published_schema_documents_the_network_request_ceiling(self):
        document = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        network = document["properties"]["resources"]["properties"]["network"]["properties"]
        self.assertIn("max_requests", network)
        self.assertEqual(network["max_requests"]["default"], 1000)
        # the field must also be accepted by the enforcing validator
        m = manifest()
        m["resources"]["network"] = {"services": ["charging"], "max_requests": 5}
        self.assertEqual(validate_manifest(m)["resources"]["network"]["max_requests"], 5)

    def test_nested_budget_normalization_is_idempotent(self):
        m = manifest()
        m["resources"] = {"memory_limit_mb": 512, "inference": {"profile": "interactive", "max_concurrent_requests": 2},
                          "storage": {"quota_mb": 200}, "network": {"services": ["charging-provider"], "budget_bytes": 1024}}
        m["lifecycle"]["suspend_policy"] = "checkpoint"
        normalized = validate_manifest(m)
        self.assertEqual(normalized["resources"]["storage_quota_bytes"], 200 * 1048576)
        self.assertEqual(normalized["resources"]["max_concurrent_tasks"], 2)
        self.assertEqual(validate_manifest(normalized), normalized)
        self.assertNotIn("storage_quota_bytes", m["resources"])

    def test_unknown_and_conflicting_policy_fields_rejected(self):
        for resources in ({"magic_budget": 12}, {"storage_quota_bytes": 100, "storage": {"quota_mb": 200}}):
            m = manifest()
            m["resources"] = resources
            with self.assertRaises(AiosError):
                validate_manifest(m)

    def test_unenforceable_memory_and_unbound_exports_not_silently_accepted(self):
        core = Core(":memory:", ADMIN, simulate_vehicle=True)
        try:
            m = manifest()
            m["resources"]["memory_limit_mb"] = 512
            with self.assertRaises(AiosError) as error:
                core.dispatch(ADMIN, "admin.apps.install", {"manifest": m})
            self.assertEqual(error.exception.code, "NOT_SUPPORTED")
            del m["resources"]["memory_limit_mb"]
            m["exports"] = [{"name": "travel.plan", "schema": "schema.json"}]
            with self.assertRaises(AiosError) as error:
                core.dispatch(ADMIN, "admin.apps.install", {"manifest": m})
            self.assertEqual(error.exception.code, "DEPLOYMENT_REQUIRED")
        finally:
            core.close()

    def test_schema_checks_types_bounds_and_unknown_keys(self):
        schema = {"type": "object", "properties": {"value": {"type": "number", "minimum": 0, "maximum": 10}}, "required": ["value"]}
        check_schema(schema)
        validate({"value": 2}, schema)
        for value in ({"value": True}, {"value": 11}, {}, {"value": 2, "command": "execute"}):
            with self.assertRaises(AiosError):
                validate(value, schema)
        with self.assertRaises(AiosError):
            check_schema({"type": "object", "$ref": "https://untrusted/schema"})

    def test_adapter_is_injectable_without_simulator_internals(self):
        class Adapter:
            name = "test-hal"
            SIGNAL_PERMISSIONS = {"vehicle.state.ignition": "vehicle.state.read"}

            def read(self, signal):
                return {"signal": signal, "value": True, "quality": "valid", "timestamp": 0, "adapter": self.name}

        core = Core(":memory:", ADMIN, vehicle=Adapter())
        try:
            token = core.dispatch(ADMIN, "admin.apps.install", {"manifest": manifest(), "grants": ["vehicle.state.read"]})["token"]
            core.dispatch(token, "app.transition", {"state": "foreground"})
            self.assertEqual(core.dispatch(token, "vehicle.read", {"signal": "vehicle.state.ignition"})["adapter"], "test-hal")
            with self.assertRaises(AiosError):
                core.dispatch(ADMIN, "simulator.vehicle.set", {"signal": "vehicle.state.ignition", "value": False})
        finally:
            core.close()
