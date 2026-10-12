"""Private object storage: an installation's own key/value objects.

Direct SQL in the control plane, because these objects are the installation's raw
scratch space: `storage.*` and `object.*` both reach them. It lives under
`control/router/` only because Core dispatches to it - the rules it enforces are the
services'. Keeping it here keeps Core free of these SQL statements.
"""
import json

from ...infra.database.store import encode
from ...infra.errors import require, text




class ObjectsRouter:
    """Delegated from Core. Calls back for identity and the vector index."""

    def __init__(self, core):
        self.core = core

    def handle(self, app, method, params):
        self.core._permit(app, "storage.private")
        if method.startswith("knowledge."):
            self.core._permit(app, "knowledge.read" if method in ("object.search", "object.vector_search") else "knowledge.write")
        owner = (app["id"], app["user_id"])
        db = self.core.store.db
        if method == "object.index":
            self.core._permit(app, "ai.embed")
            self.core.router["vehicle"].admit("compute.inference", "background" if app["state"] == "background" else "foreground")
            return self.core.vector_index.index(app, params)
        if method == "object.vector_search":
            return self.core.vector_index.search(app, params)
        if method == "object.search":
            query = text(params.get("query"), "query", 256).casefold()
            rows = db.execute("SELECT key,value,source_key FROM objects WHERE app_id=? AND user_id=? ORDER BY key", owner)
            matches = []
            response_bytes = 0
            truncated = False
            for row in rows:
                if query in row["value"].casefold():
                    response_bytes += len(row["value"].encode()) + 512
                    if len(matches) == 20 or response_bytes > 2097152:
                        truncated = True
                        break
                    matches.append({"key": row["key"], "value": json.loads(row["value"]), "source_key": row["source_key"]})
            return {"matches": matches, "retrieval": "lexical", "truncated": truncated}
        require(method in ("storage.put", "storage.get", "storage.delete", "object.derive"),
                "METHOD_NOT_FOUND", "unknown storage method")
        key = text(params.get("key"), "key", 128)
        if method in ("storage.put", "object.derive"):
            require("value" in params, "INVALID_ARGUMENT", "value required")
            value = encode(params["value"])
            size = len(key.encode()) + len(value.encode())
            require(size <= 1048576, "QUOTA_EXCEEDED", "single object exceeds 1 MiB")
            source = None
            if method == "object.derive":
                source = text(params.get("source_key"), "source_key", 128)
                require(source != key, "INVALID_ARGUMENT", "source cannot equal target")
                row = db.execute("SELECT source_key FROM objects WHERE app_id=? AND user_id=? AND key=?", (*owner, source)).fetchone()
                require(row is not None and row["source_key"] is None, "NOT_FOUND", "root source required")
                size += len(source.encode())
            # Replacing a source invalidates every derived artifact, including old summaries.
            used = db.execute("SELECT COALESCE(SUM(bytes),0) FROM objects WHERE app_id=? AND user_id=? AND key!=? AND (source_key IS NULL OR source_key!=?)",
                              (*owner, key, key)).fetchone()[0]
            require(used + size <= app["manifest"]["resources"].get("storage_quota_bytes", 1048576),
                    "QUOTA_EXCEEDED", "storage quota exceeded")
            db.execute("BEGIN IMMEDIATE")
            try:
                self.core.vector_index.invalidate(app, key)
                db.execute("DELETE FROM objects WHERE app_id=? AND user_id=? AND source_key=?", (*owner, key))
                db.execute("INSERT OR REPLACE INTO objects VALUES(?,?,?,?,?,?)", (*owner, key, value, size, source))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            return {"key": key, "bytes": size}
        if method == "storage.get":
            row = db.execute("SELECT value FROM objects WHERE app_id=? AND user_id=? AND key=?", (*owner, key)).fetchone()
            require(row is not None, "NOT_FOUND", "object not found")
            return {"key": key, "value": json.loads(row[0])}
        self.core.vector_index.invalidate(app, key)
        deleted = db.execute("DELETE FROM objects WHERE app_id=? AND user_id=? AND (key=? OR source_key=?)", (*owner, key, key)).rowcount
        return {"deleted": deleted}

