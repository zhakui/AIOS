"""Bounded, lease-aware blobs: still images and compressed audio clips by id.

This is deliberately *not* a data plane. `contracts/04-hardware.md` forbids carrying raw
PCM, video frames or tensors over this JSON RPC, and that is still true here: a blob is a
small bounded image or compressed audio file, uploaded once and then referenced by
`media_id`. What the store buys is the two things a handle-based path needs before any
frame can be:

* **A bounded, metered, digested store** so a model call can reference media without
  re-sending bytes through every prompt, checkpoint and event log.
* **A durable lease generation** so a capture taken under lease generation N is
  detectably stale once that lease is revoked or re-acquired, instead of being replayed
  as if it were still live.

Media bytes are never returned to the application: `media.get` reports metadata and a
digest only. Bytes leave the platform solely inside a model request, which keeps the
audit surface one-directional.
"""
import base64
import hashlib
import time

from ...infra.errors import AiosError, require, text
from ...policy import permit, state_budget

# Content types a bounded capture or playback path plausibly produces. An allowlist rather
# than a free string: `mime` is what tells a consumer how to interpret the bytes, so an
# unrecognised type would silently degrade to "text".
ALLOWED_MIME = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
    "image/gif": ".gif", "image/bmp": ".bmp",
    # Compressed audio can be played through `audio.play_media` and transcribed by a
    # hardware provider. Raw PCM/WAV is deliberately absent: it is the stream payload
    # contracts/04 excludes, not a bounded file this store should carry.
    "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/aac": ".aac",
    "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/flac": ".flac",
}


class Media:
    def __init__(self, core):
        self.core = core
        self.store = core.store
        self.broker = core.broker

    # ---- helpers --------------------------------------------------------------
    @staticmethod
    def _view(row):
        return {"media_id": row["id"], "name": row["name"], "mime": row["mime"],
                "bytes": row["bytes"], "digest": row["digest"],
                "lease_id": row["lease_id"], "generation": row["generation"],
                "bound": row["lease_id"] is not None, "created": row["created"]}

    def _policy(self, app):
        return app["manifest"]["resources"].get("media", {})

    def _row(self, app, media_id):
        text(media_id, "media_id", 128)
        row = self.store.db.execute("SELECT * FROM media_blobs WHERE id=?", (media_id,)).fetchone()
        require(row is not None and row["owner"] == app["id"] and row["user_id"] == app["user_id"],
                "NOT_FOUND", "media blob not found")
        return row

    def _lease_live(self, app, row):
        """Reject a capture whose lease is gone or has been re-acquired.

        The generation check is what makes this more than an expiry test: a revoked lease
        that is later re-acquired produces a *new* generation, so a consumer holding the
        old buffer is told it is stale instead of silently reading dead media.
        """
        if row["lease_id"] is None:
            return
        lease = self.broker.leases.get(row["lease_id"])
        require(lease is not None, "LEASE_INVALID",
                "media lease no longer exists; the capture is revoked and must be re-taken")
        require(lease.generation == row["generation"], "LEASE_STALE",
                "media lease was re-acquired; this capture belongs to a superseded generation")

    # ---- RPC ------------------------------------------------------------------
    def put(self, app, params):
        permit(app, "media.write")
        require(set(params) <= {"name", "mime", "content_base64", "lease_id"},
                "UNSUPPORTED_FIELD",
                "unsupported media.put fields: " + ",".join(sorted(set(params) - {"name", "mime", "content_base64", "lease_id"})))
        name = text(params.get("name"), "name", 128)
        mime = text(params.get("mime"), "mime", 64)
        require(mime in ALLOWED_MIME, "INVALID_ARGUMENT",
                "unsupported media type: " + mime + "; supported: " + ", ".join(sorted(ALLOWED_MIME)))
        raw = text(params.get("content_base64"), "content_base64", 5592408)
        try:
            content = base64.b64decode(raw, validate=True)
        except Exception as error:
            raise AiosError("INVALID_ARGUMENT", "content_base64 is not valid base64") from error
        policy = self._policy(app)
        limit = policy.get("max_blob_bytes", 262144)
        require(len(content) > 0, "INVALID_ARGUMENT", "media blob is empty")
        require(len(content) <= limit, "QUOTA_EXCEEDED",
                "media blob of %d bytes exceeds the %d byte per-blob limit; "
                "raise resources.media.max_blob_bytes or downscale the image" % (len(content), limit))
        lease = None
        if params.get("lease_id") is not None:
            lease = self.broker.get(app, params["lease_id"])
            require(lease.resource in ("camera.semantic", "audio.input"),
                    "INVALID_ARGUMENT", "media may only be bound to a capture lease")
        used = self.store.db.execute(
            "SELECT COALESCE(SUM(bytes),0) FROM media_blobs WHERE owner=? AND user_id=?",
            (app["id"], app["user_id"])).fetchone()[0]
        quota = policy.get("quota_bytes", 2097152)
        require(used + len(content) <= quota, "QUOTA_EXCEEDED",
                "media quota exceeded (%d of %d bytes); delete a blob or raise resources.media.quota_bytes"
                % (used, quota))
        state_budget(self.store, app, len(content))
        blob_id = "media." + hashlib.sha256(
            (app["id"] + app["user_id"] + name + mime + raw).encode()).hexdigest()[:32]
        self.store.db.execute(
            "INSERT OR REPLACE INTO media_blobs(id,owner,user_id,name,mime,content,bytes,digest,lease_id,generation,created) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (blob_id, app["id"], app["user_id"], name, mime, content, len(content),
             hashlib.sha256(content).hexdigest(),
             lease.id if lease else None, lease.generation if lease else 0, time.time()))
        return self._view(self.store.db.execute("SELECT * FROM media_blobs WHERE id=?", (blob_id,)).fetchone())

    def get(self, app, params):
        permit(app, "media.read")
        # Metadata and digest only. Returning the bytes would create a second, unaudited
        # egress path for media that the model path is supposed to own.
        return self._view(self._row(app, params.get("media_id")))

    def list(self, app, params):
        permit(app, "media.read")
        rows = self.store.db.execute(
            "SELECT * FROM media_blobs WHERE owner=? AND user_id=? ORDER BY created DESC LIMIT 100",
            (app["id"], app["user_id"])).fetchall()
        return [self._view(row) for row in rows]

    def delete(self, app, params):
        permit(app, "media.write")
        row = self._row(app, params.get("media_id"))
        self.store.db.execute("DELETE FROM media_blobs WHERE id=?", (row["id"],))
        return {"deleted": True, "bytes": row["bytes"]}

    # ---- platform-internal consumption ----------------------------------------
    def resolve(self, app, media_id):
        """Fetch bytes for a model request, refusing revoked or superseded captures.

        Returns (mime, base64_text). The caller turns this into a provider content part;
        the application never sees it.
        """
        permit(app, "media.read")
        row = self._row(app, media_id)
        self._lease_live(app, row)
        return row["mime"], base64.b64encode(row["content"]).decode()

    def forget_owner(self, app_id):
        self.store.db.execute("DELETE FROM media_blobs WHERE owner=?", (app_id,))
