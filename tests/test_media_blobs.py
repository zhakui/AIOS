"""Bounded media blobs with durable lease generation.

Contracts: 04-hardware.md (buffer/generation requirements), 05-runtime-and-deployment.md.
"""
import base64
import tempfile
import unittest
from pathlib import Path

from aios.infra.errors import AiosError
from aios.control.core import Core
from tests.test_core import ADMIN, manifest

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"fake-image-bytes" * 8).decode()
JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"jpeg-bytes" * 8).decode()


class MediaCase(unittest.TestCase):
    PERMISSIONS = ["media.read", "media.write", "camera.semantic.read", "audio.speech.output",
                   "ai.generate", "ai.session"]

    def install(self, app_id="com.example.media", media=None, extra_permissions=()):
        m = manifest(app_id, self.PERMISSIONS + list(extra_permissions))
        if media is not None:
            m["resources"]["media"] = media
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        return token, installed["installation_id"]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.token, self.app_id = self.install()

    def tearDown(self):
        self.core.close()
        self.temp.cleanup()

    def call(self, method, **params):
        return self.core.dispatch(self.token, method, params)

    def put(self, **params):
        params.setdefault("name", "shot")
        params.setdefault("mime", "image/png")
        params.setdefault("content_base64", PNG)
        return self.call("media.put", **params)

    def lease(self, resource="camera.semantic"):
        acquired = self.call("resource.acquire", resource=resource, ttl_ms=60000)
        return acquired["id"]


class MediaBlobTests(MediaCase):
    def test_a_blob_is_stored_and_reported_by_metadata_only(self):
        blob = self.put()
        self.assertTrue(blob["media_id"].startswith("media."))
        self.assertEqual(blob["mime"], "image/png")
        self.assertEqual(blob["bytes"], len(base64.b64decode(PNG)))
        self.assertTrue(blob["digest"])
        fetched = self.call("media.get", media_id=blob["media_id"])
        self.assertEqual(fetched["digest"], blob["digest"])
        # Metadata only: returning bytes would be a second, unaudited egress path.
        self.assertNotIn("content", fetched)
        self.assertNotIn("content_base64", fetched)
        self.assertEqual(len(self.call("media.list")), 1)

    def test_only_bounded_image_and_compressed_audio_types_are_accepted(self):
        with self.assertRaises(AiosError) as caught:
            self.put(mime="application/octet-stream")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(AiosError) as caught:
            self.put(mime="video/mp4")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        # Raw PCM is the stream payload, not a bounded blob.
        with self.assertRaises(AiosError) as caught:
            self.put(mime="audio/wav")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertTrue(self.put(mime="image/jpeg", content_base64=JPEG)["media_id"])
        self.assertTrue(self.put(name="clip", mime="audio/mpeg",
                                 content_base64=JPEG)["media_id"])

    def test_a_blob_over_the_per_blob_limit_is_refused_with_the_remedy(self):
        token, _ = self.install("com.example.tight", media={"max_blob_bytes": 1024, "quota_bytes": 8192})
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "media.put", {
                "name": "shot", "mime": "image/png",
                "content_base64": base64.b64encode(b"x" * 4096).decode()})
        self.assertEqual(caught.exception.code, "QUOTA_EXCEEDED")
        self.assertIn("max_blob_bytes", caught.exception.message)

    def test_the_installation_quota_is_enforced_across_blobs(self):
        token, _ = self.install("com.example.small", media={"max_blob_bytes": 4096, "quota_bytes": 6000})

        def blob(name, size):
            return {"name": name, "mime": "image/png",
                    "content_base64": base64.b64encode(bytes([len(name)]) * size).decode()}

        self.assertTrue(self.core.dispatch(token, "media.put", blob("a", 2000))["media_id"])
        with self.assertRaises(AiosError) as caught:
            # distinct names and payloads, so these are genuinely new blobs rather than
            # overwrites of the same content-addressed id
            for i in range(5):
                self.core.dispatch(token, "media.put", blob("b%d" % i, 2000))
        self.assertEqual(caught.exception.code, "QUOTA_EXCEEDED")
        self.assertIn("quota_bytes", caught.exception.message)

    def test_invalid_base64_and_unknown_fields_are_rejected(self):
        with self.assertRaises(AiosError) as caught:
            self.put(content_base64="not base64!!")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(AiosError) as caught:
            self.put(frames=[1, 2, 3])
        self.assertEqual(caught.exception.code, "UNSUPPORTED_FIELD")

    def test_media_requires_its_own_grant(self):
        m = manifest("com.example.nomedia", ["camera.semantic.read"])
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(token, "media.put",
                               {"name": "x", "mime": "image/png", "content_base64": PNG})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")

    def test_blobs_are_installation_scoped(self):
        blob = self.put()
        other, _ = self.install("com.example.other")
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(other, "media.get", {"media_id": blob["media_id"]})
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        self.assertEqual(self.core.dispatch(other, "media.list", {}), [])

    def test_delete_removes_the_bytes_and_frees_quota(self):
        token, _ = self.install("com.example.freed", media={"max_blob_bytes": 4096, "quota_bytes": 6000})
        payload = {"name": "a", "mime": "image/png",
                   "content_base64": base64.b64encode(b"x" * 3000).decode()}
        blob = self.core.dispatch(token, "media.put", payload)
        self.assertEqual(self.core.dispatch(token, "media.delete", {"media_id": blob["media_id"]})["deleted"], True)
        self.assertEqual(self.core.dispatch(token, "media.list", {}), [])
        # quota is available again
        self.assertTrue(self.core.dispatch(token, "media.put", payload)["media_id"])

    def test_uninstall_deletes_blob_bytes(self):
        blob = self.put()
        self.core.store.db.execute(
            "SELECT COALESCE(SUM(bytes),0) FROM media_blobs WHERE owner=?", (self.app_id,)).fetchone()
        self.core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": self.app_id})
        remaining = self.core.store.db.execute(
            "SELECT COUNT(*) FROM media_blobs WHERE owner=?", (self.app_id,)).fetchone()[0]
        self.assertEqual(remaining, 0, "uninstall must reclaim media bytes, not orphan them")


class MediaLeaseGenerationTests(MediaCase):
    def test_a_lease_generation_is_durable_and_monotonic(self):
        first = self.call("resource.acquire", resource="camera.semantic", ttl_ms=60000)
        self.call("resource.release", lease_id=first["id"])
        second = self.call("resource.acquire", resource="camera.semantic", ttl_ms=60000)
        self.assertGreater(second["generation"], first["generation"])
        # The counter lives in the database, so it keeps climbing across restarts.
        self.core.close()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        again = manifest("com.example.restarted", self.PERMISSIONS)
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": again, "grants": again["permissions"]})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        third = self.core.dispatch(token, "resource.acquire",
                                   {"resource": "camera.semantic", "ttl_ms": 60000})
        self.assertGreater(third["generation"], second["generation"],
                           "a generation reused after restart would make stale captures look live")
        self.token = token

    def test_a_blob_can_be_bound_to_a_capture_lease(self):
        lease = self.lease()
        blob = self.put(lease_id=lease)
        self.assertTrue(blob["bound"])
        self.assertEqual(blob["lease_id"], lease)
        self.assertGreater(blob["generation"], 0)
        mime, encoded = self.core.media.resolve(self.core._resolve_app(self.app_id, "driver"),
                                                blob["media_id"])
        self.assertEqual(mime, "image/png")
        self.assertEqual(base64.b64decode(encoded), base64.b64decode(PNG))

    def test_a_blob_cannot_be_bound_to_a_non_capture_lease(self):
        lease = self.call("resource.acquire", resource="audio.output", ttl_ms=60000)
        with self.assertRaises(AiosError) as caught:
            self.put(lease_id=lease["id"])
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_resolving_a_blob_whose_lease_was_revoked_fails_closed(self):
        lease = self.lease()
        blob = self.put(lease_id=lease)
        self.call("resource.release", lease_id=lease)
        app = self.core._resolve_app(self.app_id, "driver")
        with self.assertRaises(AiosError) as caught:
            self.core.media.resolve(app, blob["media_id"])
        self.assertEqual(caught.exception.code, "LEASE_INVALID")
        self.assertIn("re-taken", caught.exception.message)

    def test_a_superseded_generation_is_reported_as_stale(self):
        # Same failure class as revocation, but distinguishable: the lease exists again
        # under a new generation, so the caller learns its buffer is from the old one.
        lease = self.lease()
        blob = self.put(lease_id=lease)
        app = self.core._resolve_app(self.app_id, "driver")
        self.call("resource.release", lease_id=lease)
        again = self.lease()
        # Put the old lease id back so the lookup succeeds and only the generation differs.
        self.core.broker.leases[lease] = self.core.broker.leases[again]
        with self.assertRaises(AiosError) as caught:
            self.core.media.resolve(app, blob["media_id"])
        self.assertEqual(caught.exception.code, "LEASE_STALE")
        self.assertIn("superseded generation", caught.exception.message)

    def test_an_unbound_blob_stays_valid_without_a_lease(self):
        blob = self.put()
        app = self.core._resolve_app(self.app_id, "driver")
        mime, encoded = self.core.media.resolve(app, blob["media_id"])
        self.assertEqual(mime, "image/png")
        self.assertEqual(base64.b64decode(encoded), base64.b64decode(PNG))


if __name__ == "__main__":
    unittest.main()
