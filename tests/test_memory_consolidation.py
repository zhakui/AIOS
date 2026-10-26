"""Automatic memory capture and lexical retrieval (contracts/10 §5).

Capture is opt-in per manifest and advisory: a capture failure never rolls back the run
that succeeded. Episode mode writes one record; extract mode submits an independent root
run whose candidates are committed under deterministic keys.
"""
import json
import time
import unittest

from aios.infra.errors import AiosError
from aios.infra.manifest import validate_manifest
from aios.policy import uid
from tests.test_core import ADMIN, manifest
from tests.test_platform import PlatformCase

AI = {"model_calls": 16, "tool_calls": 8, "child_runs": 8,
      "max_tokens": 1000000, "memory_auto_capture": "episode"}


class MemoryManifestTests(unittest.TestCase):
    def test_capture_requires_memory_write(self):
        m = manifest("com.example.episode", permissions=["ai.generate"])
        m["resources"]["ai"] = {"memory_auto_capture": "episode"}
        with self.assertRaises(AiosError) as caught:
            validate_manifest(m)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_extract_requires_ai_generate(self):
        m = manifest("com.example.extract", permissions=["memory.write"])
        m["resources"]["ai"] = {"memory_auto_capture": "extract"}
        with self.assertRaises(AiosError) as caught:
            validate_manifest(m)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_off_is_the_default_and_needs_no_extra_grant(self):
        m = manifest("com.example.off", permissions=["memory.read"])
        m["resources"]["ai"] = {"memory_auto_capture": "off"}
        validate_manifest(m)


class CaptureTests(PlatformCase):
    def _install(self, name, mode, extra=()):
        permissions = ["ai.generate", "memory.write", "memory.read", *extra]
        m = manifest(name, permissions)
        m["resources"].update({
            "storage_quota_bytes": 1048576, "max_concurrent_tasks": 2,
            "ai": {**AI, "memory_auto_capture": mode}})
        result = self.core.dispatch(ADMIN, "admin.apps.install",
                                    {"manifest": m, "grants": permissions, "user_id": "driver"})
        self.core.dispatch(result["token"], "app.transition", {"state": "foreground"})
        return result["token"], result["installation_id"]

    def _model_run(self, token, key="capture"):
        run = self.core.dispatch(token, "run.submit", {
            "kind": "model",
            "request": {"prompt": "the tyre pressure is low", "idempotency_key": key}})
        for _ in range(500):
            row = self.core.dispatch(token, "run.get", {"run_id": run["id"]})
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                self.assertEqual(row["state"], "succeeded", row.get("error"))
                return row
            time.sleep(0.01)
        self.fail("run did not settle")

    def _memories(self, installation_id):
        return self.core.store.db.execute(
            "SELECT * FROM memories WHERE owner=? AND user_id=? ORDER BY updated",
            (installation_id, "driver")).fetchall()

    def test_off_writes_nothing(self):
        token, installation = self._install("com.example.mem-off", "off")
        self._model_run(token, "off-run")
        self.assertEqual(self._memories(installation), [])

    def test_episode_mode_writes_one_record_without_run_provenance(self):
        token, installation = self._install("com.example.mem-episode", "episode")
        row = self._model_run(token, "episode-run")
        memories = self._memories(installation)
        self.assertEqual(len(memories), 1)
        memory = memories[0]
        self.assertEqual(memory["key"], "episode:" + row["id"])
        self.assertEqual(memory["kind"], "episode")
        body = json.loads(memory["content"])
        self.assertEqual(body["run_id"], row["id"])
        self.assertEqual(body["outcome"], "succeeded")
        # Provenance would dangle once run history is evicted, so capture uses none.
        self.assertEqual(json.loads(memory["provenance"]), [])
        event = self.core.store.db.execute(
            "SELECT data FROM run_events WHERE type='agent.memory_captured' "
            "ORDER BY seq DESC").fetchone()
        self.assertEqual(json.loads(event[0])["mode"], "episode")

    def test_episode_capture_is_idempotent(self):
        token, installation = self._install("com.example.mem-idem", "episode")
        view = self._model_run(token, "idem-run")
        row = self.core.store.db.execute("SELECT * FROM runs WHERE id=?", (view["id"],)).fetchone()
        app = self.core._resolve_app(installation, "driver")
        first = self.core.platform.memory.capture_run(app, row, "succeeded", view["result"])
        second = self.core.platform.memory.capture_run(app, row, "succeeded", view["result"])
        self.assertEqual(first["mode"], "episode")
        self.assertEqual(second.get("skipped"), "already captured")
        self.assertEqual(len(self._memories(installation)), 1)

    def test_extract_mode_submits_an_independent_root_run(self):
        token, installation = self._install("com.example.mem-extract", "extract")
        parent = self._model_run(token, "extract-run")
        extract = self.core.store.db.execute(
            "SELECT id,kind,parent_id FROM runs WHERE owner=? AND kind='memory_extract'",
            (installation,)).fetchone()
        self.assertIsNotNone(extract)
        self.assertIsNone(extract["parent_id"], "a terminal root cannot charge a child run")
        self.assertNotEqual(extract["id"], parent["id"])
        event = self.core.store.db.execute(
            "SELECT data FROM run_events WHERE type='agent.memory_captured' "
            "ORDER BY seq DESC").fetchone()
        self.assertEqual(json.loads(event[0])["mode"], "extract")

    def test_capture_ignores_unsuccessful_and_derived_runs(self):
        _token, installation = self._install("com.example.mem-skip", "episode")
        app = self.core._resolve_app(installation, "driver")
        row = {"id": "r1", "root_id": "r1", "parent_id": None, "kind": "model",
               "request": "{}"}
        self.assertIsNone(self.core.platform.memory.capture_run(app, row, "failed", None))
        child = {**row, "parent_id": "parent"}
        self.assertIsNone(self.core.platform.memory.capture_run(app, child, "succeeded", "x"))
        extract = {**row, "kind": "memory_extract"}
        self.assertIsNone(self.core.platform.memory.capture_run(app, extract, "succeeded", "x"))
        self.assertEqual(self._memories(installation), [])

    def test_commit_candidates_is_deterministic_and_deduplicates(self):
        _token, installation = self._install("com.example.mem-commit", "extract")
        app = self.core._resolve_app(installation, "driver")
        candidates = [{"kind": "fact", "content": "the tyre pressure is low"},
                      {"kind": "preference", "content": "prefers metric units"}]
        first = self.core.platform.memory.commit_candidates(
            app, {"source_key": "run:r1"}, candidates)
        second = self.core.platform.memory.commit_candidates(
            app, {"source_key": "run:r1"}, candidates)
        self.assertEqual(first, {"committed": 2, "duplicates": 0, "rejected": []})
        self.assertEqual(second["committed"], 0)
        self.assertEqual(second["duplicates"], 2)
        keys = [row["key"] for row in self._memories(installation)]
        self.assertTrue(all(key.startswith("auto:run:r1:") for key in keys))
        self.assertEqual(len(keys), len(set(keys)))

    def test_candidate_shape_and_count_are_bounded(self):
        _token, installation = self._install("com.example.mem-bound", "extract")
        app = self.core._resolve_app(installation, "driver")
        with self.assertRaises(AiosError) as caught:
            self.core.platform.memory.commit_candidates(
                app, {"source_key": "run:r2"},
                [{"kind": "fact", "content": str(i)} for i in range(17)])
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(AiosError):
            self.core.platform.memory.commit_candidates(
                app, {"source_key": "run:r2"}, [{"kind": "fact"}])

    def test_the_automatic_memory_cap_refuses_new_keys(self):
        _token, installation = self._install("com.example.mem-cap", "extract")
        app = self.core._resolve_app(installation, "driver")
        now = time.time()
        for index in range(512):
            self.core.store.db.execute(
                "INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid(), installation, "driver", None, "auto:seed:%d" % index,
                 "fact", "seed %d" % index, "{}", "[]", "[]", 1, None, now, now))
        stats = self.core.platform.memory.commit_candidates(
            app, {"source_key": "run:r3"},
            [{"kind": "fact", "content": "one more"}])
        self.assertEqual(stats["committed"], 0)
        self.assertEqual(stats["rejected"][0]["code"], "QUOTA_EXCEEDED")


class RetrievalTests(PlatformCase):
    def setUp(self):
        super().setUp()
        self.token, self.installation = self.install(
            "com.example.memory-retrieval",
            permissions=["memory.write", "memory.read"])

    def _remember(self, key, content, kind="fact"):
        return self.call("memory.remember", key=key, content=content, kind=kind)

    def test_an_exact_phrase_outranks_a_newer_partial_match(self):
        self._remember("exact", "tyre pressure check due at noon")
        self._remember("partial", "tyre pressure is low")
        self._remember("unrelated", "the weather is nice")
        result = self.call("memory.query", query="tyre pressure check")
        self.assertEqual([item["key"] for item in result["items"]], ["exact", "partial"])
        self.assertEqual(result["retrieval"], "phrase+coverage+recency")

    def test_cjk_tokens_are_covered(self):
        self._remember("cjk", "明天检查轮胎气压")
        self._remember("other", "今天天气很好")
        result = self.call("memory.query", query="轮胎 气压")
        self.assertEqual([item["key"] for item in result["items"]], ["cjk"])

    def test_an_empty_query_stays_recency_ordered(self):
        self._remember("old", "old fact")
        time.sleep(0.01)
        self._remember("new", "new fact")
        result = self.call("memory.query", query="")
        self.assertEqual([item["key"] for item in result["items"]], ["new", "old"])


if __name__ == "__main__":
    unittest.main()
