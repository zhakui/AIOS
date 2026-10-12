import io
import json
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.package.bundle import pack
from aios.infra.signing import keygen
from tests.test_core import ADMIN, manifest


# An export is a DAG, the same form `workflow.run` executes. The sequential step
# form was removed together with the engine that ran it.
EXPORT_DAG = {"nodes": [{"id": "read", "kind": "tool",
                        "params": {"tool_id": "builtin.vehicle.read",
                                   "arguments": {"signal": "vehicle.energy.battery_percent"}}}],
             "output": {"$ref": "steps.read.value"}}


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.core = Core(self.home / "core.db", ADMIN, app_root=self.home / "apps", process_mode="development", simulate_vehicle=True)
        self.keys = keygen()
        self.core.dispatch(ADMIN, "admin.publisher.trust", {"public_key": self.keys["public_key"], "app_prefix": "com.example."})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def bundle(self, version="1.0.0", source="import time\ntime.sleep(60)\n", m=None, signed=True):
        m = m or manifest("com.example.hosted")
        m["app"]["version"] = version
        # A counter, not the clock: Windows time.time_ns() has coarse resolution, so two
        # bundles created in the same tick used to collide and fail with FileExistsError.
        self.bundle_count = getattr(self, "bundle_count", 0) + 1
        folder = self.home / f"source-{self.bundle_count}"
        folder.mkdir(exist_ok=True)
        (folder / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        (folder / "main.py").write_text(source, encoding="utf-8")
        for export in m.get("exports", []):
            (folder / export["schema"]).write_text(json.dumps({"input": {"type": "object"}, "output": {"type": "number"}}))
            (folder / export["workflow"]).write_text(json.dumps(EXPORT_DAG))
        target = folder.with_suffix(".aiosapp")
        pack(folder, target, self.keys["private_key"] if signed else None)
        return target.read_bytes()

    def test_signature_deploy_real_process_start_stop_and_exit(self):
        result = self.core.deploy(ADMIN, self.bundle(), grant_requested=True)
        token = result["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        process = self.core.supervisor.processes[result["app_id"]]["process"]
        self.assertIsNone(process.poll())
        self.assertTrue(self.core.dispatch(token, "app.self", {})["process"]["managed"])
        self.core.dispatch(token, "app.transition", {"state": "stopped"})
        self.assertIsNotNone(process.poll())
        updated = self.core.deploy(ADMIN, self.bundle("1.1.0", source="pass\n"), grant_requested=True)
        self.core.dispatch(updated["token"], "app.transition", {"state": "foreground"})
        for _ in range(200):
            state = self.core.dispatch(updated["token"], "app.self", {})["state"]
            if state == "stopped":
                break
            time.sleep(0.01)
        self.assertEqual(state, "stopped")

    def test_unsigned_tampered_and_wrong_scope_rejected(self):
        with self.assertRaises(AiosError) as error:
            self.core.deploy(ADMIN, self.bundle(signed=False))
        self.assertEqual(error.exception.code, "SIGNATURE_REQUIRED")
        data = self.bundle()
        modified = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as original, zipfile.ZipFile(modified, "w") as archive:
            files = {name: original.read(name) for name in original.namelist()}
            files["main.py"] = b"print('changed')"
            import hashlib
            inventory = json.loads(files["integrity.json"])
            inventory["main.py"] = hashlib.sha256(files["main.py"]).hexdigest()
            files["integrity.json"] = json.dumps(inventory).encode()
            for name, content in files.items():
                archive.writestr(name, content)
        with self.assertRaises(AiosError) as error:
            self.core.deploy(ADMIN, modified.getvalue())
        self.assertEqual(error.exception.code, "SIGNATURE_INVALID")
        with self.assertRaises(AiosError):
            self.core.deploy(ADMIN, self.bundle(m=manifest("org.other.app")))

    def test_upgrade_and_explicit_data_rollback(self):
        first = self.core.deploy(ADMIN, self.bundle(), grant_requested=True)
        self.core.dispatch(first["token"], "app.transition", {"state": "foreground"})
        self.core.dispatch(first["token"], "storage.put", {"key": "value", "value": "before"})
        self.core.dispatch(first["token"], "app.transition", {"state": "stopped"})
        second = self.core.deploy(ADMIN, self.bundle("2.0.0"), grant_requested=True)
        with self.assertRaises(AiosError):
            self.core.dispatch(first["token"], "app.self", {})
        self.core.dispatch(second["token"], "app.transition", {"state": "foreground"})
        self.core.dispatch(second["token"], "storage.put", {"key": "value", "value": "after"})
        self.core.dispatch(second["token"], "app.transition", {"state": "stopped"})
        restored = self.core.dispatch(ADMIN, "admin.apps.rollback", {"app_id": first["app_id"], "restore_data": True})
        self.assertEqual(restored["version"], "1.0.0")
        self.core.dispatch(restored["token"], "app.transition", {"state": "foreground"})
        self.assertEqual(self.core.dispatch(restored["token"], "storage.get", {"key": "value"})["value"], "before")

    def test_failed_upgrade_keeps_active_release_and_revocation_stops_process(self):
        first = self.core.deploy(ADMIN, self.bundle(), grant_requested=True)
        m = manifest("com.example.hosted")
        m["app"]["data_version"] = 2
        with self.assertRaises(AiosError) as error:
            self.core.deploy(ADMIN, self.bundle("2.0.0", m=m), grant_requested=True)
        self.assertEqual(error.exception.code, "MIGRATION_REQUIRED")
        self.assertEqual(self.core.releases.active(first["app_id"])["version"], "1.0.0")
        self.core.dispatch(first["token"], "app.transition", {"state": "foreground"})
        process = self.core.supervisor.processes[first["app_id"]]["process"]
        self.core.dispatch(ADMIN, "admin.publisher.revoke", {"key_id": self.keys["key_id"]})
        self.assertIsNotNone(process.poll())
        with self.assertRaises(AiosError) as error:
            self.core.dispatch(first["token"], "app.transition", {"state": "foreground"})
        self.assertEqual(error.exception.code, "UNTRUSTED_PUBLISHER")

    def test_exported_workflow_cannot_borrow_provider_permissions(self):
        m = manifest("com.example.hosted")
        m["exports"] = [{"name": "energy.read", "schema": "schema.json", "workflow": "workflow.json"}]
        provider = self.core.deploy(ADMIN, self.bundle(m=m), grant_requested=True)
        self.core.dispatch(provider["token"], "app.transition", {"state": "foreground"})
        permission = "capability.energy.read.invoke"
        # \	ool.invoke\ is granted up front: an exported capability is a DAG, and a DAG node
        # that calls a callable goes through the Tool Registry like any other tool call. The
        # legacy step engine invoked RPCs directly, so this capability model is stricter.
        caller_manifest = manifest("com.example.caller", [permission, "tool.invoke", "vehicle.energy.read"])
        caller = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": caller_manifest, "grants": [permission]})["token"]
        self.core.dispatch(caller, "app.transition", {"state": "foreground"})
        params = {"provider_id": provider["app_id"], "name": "energy.read", "input": {}, "idempotency_key": "denied"}
        wf = self.core.dispatch(caller, "capability.invoke", params)
        failed = self._settle(caller, wf["id"])
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error"]["code"], "PERMISSION_DENIED")
        self.core.dispatch(ADMIN, "admin.apps.grant", {"app_id": "com.example.caller", "grants": [permission, "tool.invoke", "vehicle.energy.read"]})
        params["idempotency_key"] = "allowed"
        wf = self.core.dispatch(caller, "capability.invoke", params)
        result = self._settle(caller, wf["id"])
        self.assertEqual(result["state"], "succeeded", result.get("error"))
        self.assertEqual(result["result"], 65)

    def _settle(self, token, run_id):
        """Drive a run to a terminal state: a capability is a run, observed via run.get."""
        for _ in range(200):
            row = self.core.dispatch(token, "run.get", {"run_id": run_id})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                return row
            time.sleep(0.01)
        self.fail("capability run never finished")

    def test_installed_file_tampering_is_rejected_before_launch(self):
        app = self.core.deploy(ADMIN, self.bundle(), grant_requested=True)
        release = self.core.releases.active(app["app_id"])
        (Path(release["path"]) / "main.py").write_text("print('tampered')")
        with self.assertRaises(AiosError) as error:
            self.core.dispatch(app["token"], "app.transition", {"state": "foreground"})
        self.assertEqual(error.exception.code, "INTEGRITY_ERROR")

    def test_parent_pipe_loss_exits_guardian_and_uninstall_removes_files(self):
        app = self.core.deploy(ADMIN, self.bundle(), grant_requested=True)
        path = Path(self.core.releases.active(app["app_id"])["path"])
        self.core.dispatch(app["token"], "app.transition", {"state": "foreground"})
        process = self.core.supervisor.processes[app["app_id"]]["process"]
        process.stdin.close()
        process.wait(timeout=8)
        self.assertIsNotNone(process.returncode)
        self.core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": app["app_id"]})
        self.assertFalse(path.exists())
