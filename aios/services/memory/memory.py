"""Independent memory service: scoped records, revisions, sharing and provenance."""
import json
import time

from ...infra.errors import AiosError, require, text, integer
from ...policy import permit, readable, sharing, uid, state_budget, state_bytes
from ...infra.database.store import encode


class Memory:
    def __init__(self, platform):
        self.platform = platform
        self.store = platform.core.store

    def row(self, app, memory_id):
        text(memory_id, "memory_id", 128)
        row = self.store.db.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        require(readable(row, app) and (row["expires"] is None or row["expires"] > time.time()), "NOT_FOUND", "memory unavailable")
        if row["session_id"]:
            state = self.store.db.execute("SELECT state FROM session_state WHERE id=?", (row["session_id"],)).fetchone()
            require(state is not None and state[0] in ("active", "suspended"), "NOT_FOUND", "session memory expired")
        return row

    @staticmethod
    def view(row):
        result = dict(row)
        for key in ("metadata", "provenance", "acl"):
            result[key] = json.loads(result[key])
        result["ref"] = {"kind": "memory", "id": row["id"], "revision": row["revision"]}
        return result

    def remember(self, app, params):
        permit(app, "memory.write")
        key = text(params.get("key", uid()), "key", 128)
        content = text(params.get("content"), "content", 16384)
        kind = params.get("kind", "fact")
        require(kind in ("fact", "preference", "episode", "summary"), "INVALID_ARGUMENT", "invalid memory kind")
        metadata = params.get("metadata", {})
        require(isinstance(metadata, dict) and len(encode(metadata).encode()) <= 8192, "INVALID_ARGUMENT", "invalid metadata")
        refs = params.get("provenance", [])
        require(isinstance(refs, list) and len(refs) <= 32 and self.platform.refs_valid(app, refs), "SOURCE_REVOKED", "invalid memory provenance")
        session_id = params.get("session_id")
        if session_id:
            permit(app, "ai.session")
            self.platform.core.sessions.active(app, session_id)
        ttl = params.get("ttl_ms")
        expires = time.time() + integer(ttl, "ttl_ms", 1000, 31536000000) / 1000 if ttl is not None else None
        old = self.store.db.execute("SELECT * FROM memories WHERE owner=? AND user_id=? AND key=?", (app["id"], app["user_id"], key)).fetchone()
        if old:
            require(params.get("expected_revision") == old["revision"], "CONFLICT", "memory revision required for replacement")
        size = self.store.db.execute("SELECT COALESCE(SUM(LENGTH(CAST(content AS BLOB))+LENGTH(CAST(metadata AS BLOB))),0) FROM memories WHERE owner=? AND key!=?", (app["id"], key)).fetchone()[0]
        # The same ceiling state_budget enforces, and the same source for it: a literal
        # default here would drift from quotas.py the moment either number changed, and the
        # two paths would then disagree about what the installation may store.
        _used, limit = state_bytes(self.store, app)
        require(size + len(content.encode()) + len(encode(metadata).encode()) <= limit, "QUOTA_EXCEEDED", "memory state budget exceeded")
        memory_id = old["id"] if old else uid()
        state_budget(self.store, app, len(content.encode()) + len(encode(metadata).encode()) + len(encode(refs).encode()) -
                     (len(old["content"].encode()) + len(old["metadata"].encode()) + len(old["provenance"].encode()) if old else 0))
        require(not any(ref.get("kind") == "memory" and ref.get("id") == memory_id for ref in refs), "INVALID_ARGUMENT", "self-referential memory")
        now = time.time()
        self.store.db.execute("INSERT OR REPLACE INTO memories VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            memory_id, app["id"], app["user_id"], session_id, key, kind, content, encode(metadata), encode(refs),
            old["acl"] if old else "[]", old["revision"] + 1 if old else 1, expires, old["created"] if old else now, now))
        return self.view(self.row(app, memory_id))

    def get(self, app, memory_id):
        permit(app, "memory.read")
        row = self.row(app, memory_id)
        require(self.platform.refs_valid(app, json.loads(row["provenance"])), "SOURCE_REVOKED", "memory source invalidated")
        return self.view(row)

    def query(self, app, params):
        permit(app, "memory.read")
        query = params.get("query", "")
        require(isinstance(query, str) and len(query) <= 1024, "INVALID_ARGUMENT", "invalid query")
        limit = integer(params.get("limit", 20), "limit", 1, 100)
        result = []
        for row in self.store.db.execute("SELECT * FROM memories WHERE user_id=? ORDER BY updated DESC", (app["user_id"],)):
            if not readable(row, app) or (row["expires"] is not None and row["expires"] <= time.time()):
                continue
            if params.get("session_id") and row["session_id"] != params["session_id"]:
                continue
            if params.get("kind") and row["kind"] != params["kind"]:
                continue
            if query.casefold() not in row["content"].casefold():
                continue
            try:
                result.append(self.get(app, row["id"]))
            except AiosError:
                continue
            if len(result) == limit:
                break
        return {"items": result, "retrieval": "filtered-text-recency"}

    def share(self, app, params):
        permit(app, "memory.share")
        row = self.row(app, params.get("memory_id"))
        require(row["owner"] == app["id"] and not row["session_id"], "PERMISSION_DENIED", "only owned non-session memory can be shared")
        self.store.db.execute("UPDATE memories SET acl=? WHERE id=?", (encode(sharing(self.store, app, params.get("readers", []))), row["id"]))
        return {"shared_with": params.get("readers", [])}

    def forget(self, app, params):
        permit(app, "memory.write")
        row = self.row(app, params.get("memory_id"))
        require(row["owner"] == app["id"], "PERMISSION_DENIED", "only owner can forget memory")
        self.store.db.execute("DELETE FROM memories WHERE id=?", (row["id"],))
        return {"forgotten": True}

    def tick(self):
        self.store.db.execute("DELETE FROM memories WHERE expires IS NOT NULL AND expires<=?", (time.time(),))
