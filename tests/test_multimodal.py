"""Multimodal generation: media blob references become model content parts.

Contracts: 12 (media), 04-hardware.md (no raw frame stream over JSON RPC).
"""
import base64
import tempfile
import time
import unittest
from pathlib import Path

from aios.infra.errors import AiosError
from aios.control.core import Core
from aios.models import FixtureBackend
from tests.test_core import ADMIN, manifest

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"pixels" * 12).decode()


class RecordingBackend(FixtureBackend):
    """Captures the messages the platform actually handed to the model."""

    name = "recording-fixture"
    # embedding is kept so the embed path is not short-circuited by category resolution
    # before the media/operation check can run.
    capabilities = frozenset({"generation", "embedding", "vision"})

    def __init__(self):
        # Instance state, not class state: a class attribute would leak the previous
        # test's messages and make an unrelated assertion pass or fail by accident.
        self.last_messages = None

    def generate_messages(self, messages, max_tokens, timeout):
        self.last_messages = messages
        return super().generate_messages(messages, max_tokens, timeout)


class TextOnlyBackend(FixtureBackend):
    """A backend that does not declare vision, like a plain chat endpoint."""
    name = "text-only"
    capabilities = frozenset({"generation"})


def recording_backend(core):
    backend = RecordingBackend()
    core.runtime.backend = backend
    return backend


class MultimodalCase(unittest.TestCase):
    PERMISSIONS = ["media.read", "media.write", "camera.semantic.read",
                   "ai.generate", "ai.session"]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.token = self.install("com.example.vision")
        # The default boot fixture is text-only; a vision backend is what makes media
        # resolvable at all. Tests that assert the text-only refusal swap it back.
        recording_backend(self.core)
        self.blob = self.call("media.put", {
            "name": "shot", "mime": "image/png", "content_base64": PNG})

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def install(self, app_id, permissions=None):
        m = manifest(app_id, permissions or self.PERMISSIONS)
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        return token

    def call(self, method, params=None, **kwargs):
        return self.core.dispatch(self.token, method, params if params is not None else kwargs)

    def settle(self, task_id):
        for _ in range(300):
            result = self.call("task.get", task_id=task_id)
            if result["state"] not in ("queued", "running"):
                return result
            time.sleep(0.01)
        self.fail("model task did not settle")

    def generate(self, **params):
        params.setdefault("messages", [{"role": "user",
                                        "content": "describe this image"}])
        params.setdefault("idempotency_key", "mm-1")
        params.setdefault("media", [self.blob["media_id"]])
        completion = self.call("ai.generate", params)
        return self.settle(completion["aios_task_id"])


class MultimodalTests(MultimodalCase):
    def test_media_reaches_the_model_as_a_content_part(self):
        backend = recording_backend(self.core)
        result = self.generate()
        self.assertEqual(result["state"], "succeeded", result.get("error"))
        content = backend.last_messages[-1]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0], {"type": "text", "text": "describe this image"})
        self.assertEqual(content[1]["type"], "image_url")
        # inlined as a data URL, which is what an OpenAI-compatible endpoint expects
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertIn("image/png", result["result"]["text"],
                      "the fixture must report that it actually saw the image")

    def test_several_media_references_keep_their_order(self):
        second = self.call("media.put", {
            "name": "shot2", "mime": "image/jpeg",
            "content_base64": base64.b64encode(b"jpeg-bytes" * 6).decode()})
        backend = recording_backend(self.core)
        result = self.generate(media=[self.blob["media_id"], second["media_id"]])
        self.assertEqual(result["state"], "succeeded", result.get("error"))
        content = backend.last_messages[-1]["content"]
        self.assertEqual(len(content), 3)
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;"))
        self.assertTrue(content[2]["image_url"]["url"].startswith("data:image/jpeg;"))

    def test_an_audio_blob_is_not_sent_as_a_vision_content_part(self):
        clip = self.call("media.put", {
            "name": "tone", "mime": "audio/mpeg",
            "content_base64": base64.b64encode(b"mp3-bytes" * 4).decode()})
        with self.assertRaises(AiosError) as caught:
            self.call("ai.generate", {"messages": [{"role": "user",
                                                    "content": "play this"}],
                                      "idempotency_key": "mm-audio",
                                      "media": [clip["media_id"]]})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("only image media", caught.exception.message)

    def test_a_text_only_endpoint_is_refused_with_the_reason(self):
        self.core.runtime.backend = TextOnlyBackend()
        with self.assertRaises(AiosError) as caught:
            self.generate()
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")
        self.assertIn("vision", caught.exception.message)

    def test_media_requires_the_media_read_grant(self):
        token = self.install("com.example.nomedia", ["ai.generate"])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "ai.generate", {
                "messages": [{"role": "user", "content": "x"}],
                "idempotency_key": "k", "media": [self.blob["media_id"]]})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")

    def test_a_revoked_capture_is_refused_before_the_model_is_called(self):
        lease = self.call("resource.acquire", resource="camera.semantic", ttl_ms=60000)
        bound = self.call("media.put", {"name": "live", "mime": "image/png",
                                        "content_base64": PNG, "lease_id": lease["id"]})
        self.call("resource.release", {"lease_id": lease["id"]})
        with self.assertRaises(AiosError) as caught:
            self.call("ai.generate", {"messages": [{"role": "user",
                                                    "content": "describe"}],
                                      "idempotency_key": "k",
                                      "media": [bound["media_id"]]})
        self.assertEqual(caught.exception.code, "LEASE_INVALID")

    def test_an_unknown_or_deleted_blob_is_not_found(self):
        with self.assertRaises(AiosError) as caught:
            self.generate(media=["media.deadbeef"])
        self.assertEqual(caught.exception.code, "NOT_FOUND")

    def test_a_blob_belonging_to_another_installation_is_not_found(self):
        other = self.install("com.example.other")
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(other, "ai.generate", {
                "messages": [{"role": "user", "content": "x"}],
                "idempotency_key": "k", "media": [self.blob["media_id"]]})
        self.assertEqual(caught.exception.code, "NOT_FOUND")

    def test_embedding_cannot_carry_media(self):
        # ai.embed does not carry media. With ai.embed granted, an embedding call that
        # also passes media is rejected as an invalid operation/parameter combination.
        m = manifest("com.example.embedmedia", self.PERMISSIONS + ["ai.embed"])
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "ai.embed", {"input": "x", "idempotency_key": "e1",
                                                   "media": [self.blob["media_id"]]})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_media_part_count_is_bounded(self):
        with self.assertRaises(AiosError) as caught:
            self.generate(media=[self.blob["media_id"]] * 9)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("1..8", caught.exception.message)

    def test_the_same_idempotency_key_with_different_media_conflicts(self):
        self.assertEqual(self.generate(idempotency_key="same")["state"], "succeeded")
        second = self.call("media.put", {
            "name": "other", "mime": "image/png",
            "content_base64": base64.b64encode(b"other-bytes" * 6).decode()})
        with self.assertRaises(AiosError) as caught:
            self.generate(idempotency_key="same", media=[second["media_id"]])
        self.assertEqual(caught.exception.code, "CONFLICT")

    def test_text_only_generation_carries_no_content_parts(self):
        # The OpenAI request shape always takes the message-list path. What matters
        # here is that a text-only turn is not wrapped in a content-part array and does
        # not acquire an image part on the way to the model.
        class PlainBackend(FixtureBackend):
            name = "plain"
            seen_messages = None

            def generate_messages(self, messages, max_tokens=None, timeout=60.0,
                                  reasoning_effort=None, sampling=None,
                                  response_format=None):
                PlainBackend.seen_messages = messages
                return super().generate_messages(messages, max_tokens, timeout)

        self.core.runtime.backend = PlainBackend()
        completion = self.call("ai.generate", {
            "messages": [{"role": "user", "content": "plain text only"}],
            "idempotency_key": "text-only-1"})
        result = self.settle(completion["aios_task_id"])
        self.assertEqual(result["state"], "succeeded", result.get("error"))
        self.assertEqual(PlainBackend.seen_messages,
                         [{"role": "user", "content": "plain text only"}])


if __name__ == "__main__":
    unittest.main()
