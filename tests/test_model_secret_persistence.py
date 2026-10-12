"""A model profile's secret must never be written to the database.

`api_key_file` profiles put a resolved plaintext key in their config so the boot backend
can be built immediately. That config was then stored verbatim and written to
`meta['model.profiles']` by `persist()`, so one `admin.model.configure` put every key on
the machine into the SQLite file in cleartext. The path is what a stored profile keeps -
a path is not a secret, and it is enough to read the key back.

This file pins the fix from both ends: nothing plaintext goes in, and a profile that
carries only a key file still restores after a restart.
"""
import json
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.models import backend_from_profile_config, load_model_config, storable_profile_config
from tests.test_core import ADMIN, manifest

SECRET = "sk-do-not-persist-me"

CONFIG = {
    "categories": {
        "generation": {"default": "filekey", "profiles": {
            "filekey": {"kind": "openai", "base_url": "https://api.example.com/v1",
                        "model": "m", "api_key_file": "key.txt", "revision": "v1"}}},
        "embedding": {"default": "envkey", "profiles": {
            "envkey": {"kind": "openai", "base_url": "https://api.example.com/v1",
                       "model": "e", "credential_env": "AIOS_TEST_MODEL_KEY"}}},
    },
}


class SecretPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        (self.home / "key.txt").write_text(SECRET, encoding="utf-8")
        self.config = self.home / "models.json"
        self.config.write_text(json.dumps(CONFIG), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def _stored(self, core):
        row = core.store.db.execute("SELECT value FROM meta WHERE key='model.profiles'").fetchone()
        return row[0] if row else None

    def test_storable_config_drops_the_key_and_keeps_the_path(self):
        _, profile = load_model_config(self.config)["categories"]["generation"]["profiles"].popitem()
        self.assertEqual(profile["api_key"], SECRET)
        stored = storable_profile_config(profile)
        self.assertNotIn("api_key", stored)
        # The path survives, which is the whole point: restore can read the key back.
        self.assertEqual(stored["api_key_file"], str((self.home / "key.txt").resolve()))

    def test_persisted_profiles_contain_no_plaintext_secret(self):
        core = Core(self.home / "core.db", ADMIN,
                    model_config=load_model_config(self.config), simulate_vehicle=True)
        try:
            core.dispatch(ADMIN, "admin.model.configure", {
                "profile": "other", "kind": "openai", "base_url": "https://api.example.com/v1",
                "model": "o", "credential_env": "AIOS_TEST_MODEL_KEY"})
            blob = self._stored(core)
            self.assertIsNotNone(blob, "nothing was persisted, so this proves nothing")
            self.assertNotIn(SECRET, blob)
            for name in ("filekey", "envkey", "other"):
                self.assertIn(name, blob)
        finally:
            core.close()

    def test_a_file_key_profile_still_restores_after_a_restart(self):
        core = Core(self.home / "core.db", ADMIN,
                    model_config=load_model_config(self.config), simulate_vehicle=True)
        try:
            core.runtime.profiles.persist()
        finally:
            core.close()
        revived = Core(self.home / "core.db", ADMIN, simulate_vehicle=True)
        try:
            self.assertIn("filekey", revived.runtime.backends)
            self.assertIn("envkey", revived.runtime.backends)
            # The key came back from disk, not from the database.
            backend = revived.runtime.backends["filekey"]
            self.assertNotIn(SECRET, self._stored(revived))
            self.assertEqual(backend.model, "m")
        finally:
            revived.close()

    def test_a_profile_whose_key_vanished_does_not_block_startup(self):
        """A dead profile is skipped, not fatal - and it is not silently deleted either:
        the stored config stays, so an operator can tell 'broken' from 'never configured'."""
        core = Core(self.home / "core.db", ADMIN, model_config=load_model_config(self.config), simulate_vehicle=True)
        try:
            core.runtime.profiles.persist()
        finally:
            core.close()
        (self.home / "key.txt").unlink()
        revived = Core(self.home / "core.db", ADMIN, simulate_vehicle=True)
        try:
            # envkey still works because its key never lived on disk.
            self.assertIn("envkey", revived.runtime.backends)
            self.assertNotIn("filekey", revived.runtime.backends)
            self.assertIn("filekey", revived.runtime.profile_configs)
        finally:
            revived.close()

    def test_an_explicit_api_key_takes_precedence_over_the_file(self):
        profile = {"kind": "openai", "base_url": "https://api.example.com/v1", "model": "m",
                   "api_key": "explicit", "api_key_file": str(self.home / "key.txt")}
        self.assertEqual(backend_from_profile_config(profile).api_key, "explicit")
        del profile["api_key"]
        self.assertEqual(backend_from_profile_config(profile).api_key, SECRET)


if __name__ == "__main__":
    unittest.main()