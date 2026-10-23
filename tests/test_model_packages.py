"""Packaged models: identity chain, presence state machine, and residency tenancy."""
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.models.local_backend import InlineLocalBackend
from aios.models.packages import pack_model, read_model_package
from aios.infra.signing import keygen
from tests.test_core import ADMIN


def tiny_manifest(name="qwen3b", target_soc=None, blob=b"weights"):
    blobs = [{"path": "blobs/weights.bin", "bytes": len(blob),
              "sha256": hashlib.sha256(blob).hexdigest()}]
    manifest = {"name": name, "family": "qwen", "parameters": 3_000_000_000,
                "quantization": "w4a16", "license": "apache-2.0"}
    if target_soc is not None:
        manifest["target_soc"] = target_soc
    if blob:
        manifest["blobs"] = blobs
    else:
        manifest["blobs"] = []
    return manifest


class ModelPackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.core = Core(self.home / "core.db", ADMIN, app_root=self.home / "apps", simulate_vehicle=True)
        self.keys = keygen()
        self.core.dispatch(ADMIN, "admin.publisher.trust",
                           {"public_key": self.keys["public_key"], "app_prefix": "com.example."})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def bundle(self, name="qwen3b", target_soc=None, blob=b"weights", signed=True, manifest=None):
        source = self.home / ("src-" + name)
        (source / "blobs").mkdir(parents=True, exist_ok=True)
        (source / "blobs" / "weights.bin").write_bytes(blob)
        document = manifest or tiny_manifest(name, target_soc, blob)
        (source / "model-package.json").write_text(json.dumps(document), encoding="utf-8")
        destination = self.home / (name + ".mpackage")
        pack_model(source, destination, self.keys["private_key"] if signed else None)
        return destination.read_bytes()

    def install(self, payload):
        return self.core.dispatch(ADMIN, "admin.model.package.install",
                                  {"data": base64.b64encode(payload).decode()})

    def test_install_load_unload_remove_roundtrip(self):
        installed = self.install(self.bundle())
        self.assertEqual(installed["state"], "staged")
        self.assertEqual(installed["blob_bytes"], len(b"weights"))
        loaded = self.core.dispatch(ADMIN, "admin.model.instance.load", {"model": "qwen3b", "level": "background"})
        self.assertEqual(loaded["state"], "loaded")
        self.assertEqual(loaded["backend"], "inline-local")
        self.assertEqual(self.core.model_manager.residency()["resident_bytes"], loaded["resident_bytes"])
        self.assertGreater(loaded["resident_bytes"], 0)
        # Idempotent load: one resident instance, not two.
        again = self.core.dispatch(ADMIN, "admin.model.instance.load", {"model": "qwen3b", "level": "background"})
        self.assertEqual(again["state"], "loaded")
        self.assertEqual(self.core.model_manager.residency()["resident_bytes"], loaded["resident_bytes"])
        self.core.dispatch(ADMIN, "admin.model.instance.unload", {"model": "qwen3b"})
        self.assertEqual(self.core.model_manager.status("qwen3b")["state"], "unloaded")
        self.assertEqual(self.core.model_manager.residency()["resident_bytes"], 0)
        removed = self.core.dispatch(ADMIN, "admin.model.package.remove", {"name": "qwen3b"})
        self.assertEqual(removed["removed"], "qwen3b")

    def test_tampered_blob_is_refused(self):
        payload = self.bundle(blob=b"weights")
        tampered = bytearray(payload)
        tampered[-8] = tampered[-8] ^ 0xFF if tampered[-8] in (0, 255) else (tampered[-8] + 1) % 256
        with self.assertRaises(AiosError) as caught:
            self.install(bytes(tampered))
        self.assertIn(caught.exception.code, ("INTEGRITY_ERROR", "INVALID_PACKAGE"))

    def test_unsigned_package_requires_signature(self):
        with self.assertRaises(AiosError) as caught:
            self.install(self.bundle(signed=False))
        self.assertEqual(caught.exception.code, "SIGNATURE_REQUIRED")

    def test_untrusted_publisher_is_refused(self):
        other = keygen()
        source = self.home / "src-other"
        (source / "blobs").mkdir(parents=True)
        (source / "blobs" / "weights.bin").write_bytes(b"weights")
        (source / "model-package.json").write_text(json.dumps(tiny_manifest("other")), encoding="utf-8")
        destination = self.home / "other.mpackage"
        pack_model(source, destination, other["private_key"])
        with self.assertRaises(AiosError) as caught:
            self.install(destination.read_bytes())
        self.assertEqual(caught.exception.code, "UNTRUSTED_PUBLISHER")

    def test_target_soc_is_checked_at_load_not_install(self):
        self.install(self.bundle(name="socmodel", target_soc="sa8295"))
        # Installing for another SoC succeeds (fleet artifacts stage ahead of hardware).
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(ADMIN, "admin.model.instance.load", {"model": "socmodel"})
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")

    def test_removing_a_loaded_package_is_refused(self):
        self.install(self.bundle())
        self.core.dispatch(ADMIN, "admin.model.instance.load", {"model": "qwen3b"})
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(ADMIN, "admin.model.package.remove", {"name": "qwen3b"})
        self.assertEqual(caught.exception.code, "INVALID_STATE")

    def test_residency_budget_evicts_lower_level_first(self):
        self.core.model_manager.set_budget(300 * 1024 * 1024)  # fits one 256 MiB instance
        self.install(self.bundle())
        self.core.dispatch(ADMIN, "admin.model.instance.load", {"model": "qwen3b", "level": "background"})
        # A second, higher-priority instance forces the background one out.
        self.core.model_manager.load("other", InlineLocalBackend(revision="other-1"), level="foreground")
        state = self.core.model_manager.status("qwen3b")
        self.assertEqual(state["state"], "unloaded")
        self.assertEqual(state["error"], "evicted by residency budget")

    def test_foreground_instance_needs_force_to_unload(self):
        self.install(self.bundle())
        self.core.dispatch(ADMIN, "admin.model.instance.load", {"model": "qwen3b", "level": "foreground"})
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(ADMIN, "admin.model.instance.unload", {"model": "qwen3b"})
        self.assertEqual(caught.exception.code, "INVALID_STATE")
        result = self.core.dispatch(ADMIN, "admin.model.instance.unload", {"model": "qwen3b", "force": True})
        self.assertEqual(result["state"], "unloaded")

    def test_system_support_reports_the_resource_kernel(self):
        support = self.core.dispatch(ADMIN, "system.support", {})
        self.assertEqual(support["model_packages"], "install-load-unload-remove")
        self.assertEqual(support["npu_sessions"], "lease-based")
        self.assertEqual(support["audio_engine"], "simulator")


class LocalBackendTests(unittest.TestCase):
    """The three backend kinds answer the same protocol questions the same way."""

    def test_inline_local_is_deterministic(self):
        backend = InlineLocalBackend(revision="r1")
        first = backend.generate("what is the range")
        second = backend.generate("what is the range")
        self.assertEqual(first["text"], second["text"])
        self.assertEqual(first["finish_reason"], "stop")

    def test_inline_local_streams_in_chunks(self):
        backend = InlineLocalBackend(revision="r1")
        chunks = list(backend.stream_generate([{"role": "user", "content": "hello"}], 128, 60.0))
        self.assertTrue(chunks)
        self.assertEqual("".join(chunks), backend.generate("hello")["text"])

    def test_inline_local_embeds_a_fixed_width_vector(self):
        backend = InlineLocalBackend(revision="r1")
        vector = backend.embed("battery")["vector"]
        self.assertEqual(len(vector), 64)
        self.assertTrue(all(-1.0 <= v <= 1.0 for v in vector))

    def test_local_kind_routes_to_the_protocol_slot(self):
        from aios.models.backends import create_backend
        backend = create_backend(kind="local", revision="local-x")
        self.assertIsInstance(backend, InlineLocalBackend)

    def test_unknown_local_keys_are_refused(self):
        from aios.models.backends import create_backend
        with self.assertRaises(AiosError) as caught:
            create_backend(kind="local", revision="r", base_url="http://127.0.0.1:9/v1")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
