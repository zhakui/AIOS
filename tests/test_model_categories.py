"""Model configuration by category: generation / embedding / custom categories."""
import json
import tempfile
import unittest
from pathlib import Path

from aios.infra.errors import AiosError
from aios.control.core import Core
from aios.models import load_model_config, select_profile
from tests.test_core import ADMIN, manifest

CATEGORY_CONFIG = {
    "categories": {
        "generation": {"default": "glm-5.3", "profiles": {
            "glm-5.3": {"kind": "cloud", "base_url": "https://ark.example.com/api/coding/v3",
                        "model": "glm-5.3", "api_key_file": "key.txt", "revision": "v1"},
            "edge-local": {"kind": "openai", "base_url": "http://127.0.0.1:8000/v1", "model": "qwen2.5-7b"},
        }},
        "embedding": {"default": "bge-m3", "profiles": {
            "bge-m3": {"kind": "openai", "base_url": "http://127.0.0.1:8001/v1", "model": "bge-m3"},
        }},
        "rerank": {"profiles": {
            "local-rerank": {"kind": "openai", "base_url": "http://127.0.0.1:8002/v1", "model": "bge-reranker"},
        }},
    }
}


class ModelCategoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        (self.home / "key.txt").write_text("secret-key", encoding="utf-8")
        self.config_path = self.home / "models.json"
        self.config_path.write_text(json.dumps(CATEGORY_CONFIG), encoding="utf-8")
        self.categories = load_model_config(self.config_path)["categories"]
        self.core = Core(self.home / "core.db", ADMIN, model_config={"categories": self.categories}, simulate_vehicle=True)
        self.installation = self.install()

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def install(self, application_id="com.example.models", permissions=None, resources=None):
        m = manifest(application_id, permissions)
        m["resources"].update({"storage_quota_bytes": 1048576,
                               "ai": {"model_calls": 1024, "tool_calls": 16, "child_runs": 16, "max_tokens": 134217728}})
        if resources:
            m["resources"]["ai"].update(resources)
        result = self.core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})
        self.core.dispatch(result["token"], "app.transition", {"state": "foreground"})
        return result["installation_id"]

    def call(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def test_config_file_groups_profiles_by_category(self):
        view = self.core.runtime.profiles.view()
        self.assertEqual(view["generation"]["default"], "glm-5.3")
        self.assertEqual(sorted(view["generation"]["profiles"]), ["edge-local", "glm-5.3"])
        self.assertEqual(view["embedding"]["default"], "bge-m3")
        self.assertIn("rerank", view)
        one = self.core.runtime.profiles.view_one("glm-5.3")
        self.assertEqual(one["category"], "generation")
        self.assertTrue(one["default"])
        self.assertEqual(one["model"], "glm-5.3")
        self.assertNotIn("secret", json.dumps(one))

    def test_legacy_single_model_document_is_rejected_with_migration_hint(self):
        legacy = self.home / "cloud-model.json"
        legacy.write_text(json.dumps({"kind": "cloud", "base_url": "https://ark.example.com/api/coding/v3",
                                      "model": "glm-5.3", "api_key_file": "key.txt"}), encoding="utf-8")
        with self.assertRaises(AiosError) as error:
            load_model_config(legacy)
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.assertIn("categories", error.exception.message)

    def test_select_profile_helper(self):
        config = load_model_config(self.config_path)
        self.assertEqual(select_profile(config, "generation")[0], "glm-5.3")
        self.assertEqual(select_profile(config, "embedding")[0], "bge-m3")
        self.assertEqual(select_profile(config, "rerank")[0], "local-rerank")
        self.assertEqual(select_profile(config, "generation", "edge-local")[0], "edge-local")
        with self.assertRaises(AiosError) as error:
            select_profile(config, "vision")
        self.assertEqual(error.exception.code, "NOT_FOUND")

    def test_category_resolution_picks_default_then_explicit(self):
        self.assertEqual(self.core.runtime.profiles.resolve("generation"), "glm-5.3")
        self.assertEqual(self.core.runtime.profiles.resolve("generation", "edge-local"), "edge-local")
        self.assertEqual(self.core.runtime.profiles.resolve("embedding"), "bge-m3")
        with self.assertRaises(AiosError) as error:
            self.core.runtime.profiles.resolve("embedding", "glm-5.3")
        self.assertEqual(error.exception.code, "NOT_FOUND")
        with self.assertRaises(AiosError) as error:
            self.core.runtime.profiles.resolve("Vision!")
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        # A configured category resolves even when the boot backend has no such capability.
        self.assertEqual(self.core.runtime.profiles.resolve("rerank"), "local-rerank")
        with self.assertRaises(AiosError) as error:
            self.core.runtime.profiles.resolve("vision")
        self.assertEqual(error.exception.code, "NOT_SUPPORTED")

    def test_legacy_category_aliases_still_resolve(self):
        self.assertEqual(self.core.runtime.profiles.resolve("generation", "generation"), "glm-5.3")
        self.assertEqual(self.core.runtime.profiles.resolve("embedding", "embedding"), "bge-m3")
        self.assertEqual(self.core.runtime.profiles.resolve("embedding", "default"), "bge-m3")

    def test_generation_and_embedding_are_selected_per_operation(self):
        app = self.core._resolve_app(self.installation, "driver")
        self.assertEqual(self.core.runtime.resolve_profile(app, "generation"), "glm-5.3")
        self.assertEqual(self.core.runtime.resolve_profile(app, "embedding"), "bge-m3")
        self.assertNotEqual(self.core.runtime.model_identity("glm-5.3"),
                            self.core.runtime.model_identity("bge-m3"))

    def test_profile_must_be_declared_by_installation(self):
        installation = self.install("com.example.declared", resources={"model_profiles": ["edge-local"]})
        app = self.core._resolve_app(installation, "driver")
        self.assertEqual(self.core.runtime.resolve_profile(app, "generation"), "edge-local")
        with self.assertRaises(AiosError) as error:
            self.core.runtime.resolve_profile(app, "generation", "glm-5.3")
        self.assertEqual(error.exception.code, "PERMISSION_DENIED")

    def test_admin_configure_adds_category_and_default(self):
        view = self.core.dispatch(ADMIN, "admin.model.configure", {
            "profile": "glm-5.3-cloud", "category": "generation", "default": True, "kind": "cloud",
            "base_url": "https://ark.example.com/api/coding/v3", "model": "glm-5.3-cloud",
            "credential_env": "AIOS_TEST_KEY"})
        self.assertEqual(view["profile"], "glm-5.3-cloud")
        self.assertTrue(view["default"])
        self.assertEqual(self.core.runtime.profiles.view()["generation"]["default"], "glm-5.3-cloud")
        listed = self.core.dispatch(ADMIN, "admin.model.list", {})
        self.assertIn("glm-5.3-cloud", [p["profile"] for p in listed["profiles"]])
        self.assertEqual(listed["categories"]["embedding"]["default"], "bge-m3")

    def test_admin_configure_persists_and_survives_restart(self):
        self.core.dispatch(ADMIN, "admin.model.configure", {
            "profile": "persisted", "category": "embedding", "default": True, "kind": "openai",
            "base_url": "http://127.0.0.1:8099/v1", "model": "e5", "credential_env": "AIOS_TEST_KEY"})
        self.core.close()
        self.core = Core(self.home / "core.db", ADMIN, simulate_vehicle=True)
        self.assertEqual(self.core.runtime.profiles.view()["embedding"]["default"], "persisted")
        self.assertIn("glm-5.3", self.core.runtime.backends)

    def test_admin_remove_profile(self):
        self.core.dispatch(ADMIN, "admin.model.remove", {"profile": "edge-local"})
        self.assertNotIn("edge-local", self.core.runtime.backends)
        self.assertEqual(sorted(self.core.runtime.profiles.view()["generation"]["profiles"]), ["glm-5.3"])
        with self.assertRaises(AiosError) as error:
            self.core.dispatch(ADMIN, "admin.model.remove", {"profile": "edge-local"})
        self.assertEqual(error.exception.code, "NOT_FOUND")

    def test_unconfigured_category_reports_clear_error(self):
        self.core.dispatch(ADMIN, "admin.model.remove", {"profile": "bge-m3"})
        # The boot fixture can embed, so the embedding category falls back to it.
        self.assertEqual(self.core.runtime.profiles.resolve("embedding"), "default")
        # A category no configured profile and no boot capability covers fails loudly.
        with self.assertRaises(AiosError) as error:
            self.core.runtime.profiles.resolve("vision")
        self.assertEqual(error.exception.code, "NOT_SUPPORTED")

    def test_chat_only_endpoint_cannot_serve_embeddings(self):
        core = Core(self.home / "chat-only.db", ADMIN, simulate_vehicle=True)
        core.dispatch(ADMIN, "admin.model.configure", {
            "profile": "chat", "category": "generation", "kind": "cloud",
            "base_url": "https://ark.example.com/api/coding/v3", "model": "glm-5.3",
            "credential_env": "AIOS_TEST_KEY"})
        # A chat completion endpoint declares the OpenAI generation-side protocol
        # capabilities; the assertion that matters here is that it cannot embed.
        capabilities = core.runtime.profiles.view_one("chat")["capabilities"]
        self.assertIn("generation", capabilities)
        self.assertNotIn("embedding", capabilities)
        core.close()

    def test_config_file_rejects_malformed_documents(self):
        bad = self.home / "bad.json"
        bad.write_text(json.dumps({"categories": {"generation": {"default": "missing", "profiles": {"a": {}}}}}), encoding="utf-8")
        with self.assertRaises(AiosError) as error:
            load_model_config(bad)
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        bad.write_text(json.dumps({"categories": {"Generation!": {"profiles": {"a": {}}}}}), encoding="utf-8")
        with self.assertRaises(AiosError):
            load_model_config(bad)


if __name__ == "__main__":
    unittest.main()
