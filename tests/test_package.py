import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from aios.infra.errors import AiosError
from aios.infra.package.bundle import inspect_package, pack
from tests.test_core import manifest


class PackageTests(unittest.TestCase):
    def test_pack_inspect_and_detect_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "app"
            source.mkdir()
            (source / "manifest.json").write_text(json.dumps(manifest()), encoding="utf-8")
            (source / "main.py").write_text("print('hello')", encoding="utf-8")
            package = root / "demo.aiosapp"
            result = pack(source, package)
            self.assertEqual(inspect_package(package)["app"]["id"], "com.example.test")
            self.assertEqual(len(result["sha256"]), 64)
            bad = root / "bad.aiosapp"
            with zipfile.ZipFile(package) as original, zipfile.ZipFile(bad, "w") as modified:
                for name in original.namelist():
                    modified.writestr(name, b"tampered" if name == "main.py" else original.read(name))
            with self.assertRaises(AiosError) as context:
                inspect_package(bad)
            self.assertEqual(context.exception.code, "INTEGRITY_ERROR")

    def test_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "bad.aiosapp"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("../outside", "bad")
                archive.writestr("manifest.json", json.dumps(manifest()))
                archive.writestr("integrity.json", "{}")
            with self.assertRaises(AiosError):
                inspect_package(package)
