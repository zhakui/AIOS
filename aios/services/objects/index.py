import hashlib
import json
import math

from ...infra.errors import require, text, integer
from ...infra.schema import finite_number
from ...infra.database.store import encode


class VectorIndex:
    def __init__(self, store, runtime):
        self.store = store
        self.runtime = runtime
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS vectors(
                app_id TEXT NOT NULL,user_id TEXT NOT NULL,key TEXT NOT NULL,
                source_hash TEXT NOT NULL,model TEXT NOT NULL,vector TEXT NOT NULL,
                PRIMARY KEY(app_id,user_id,key));
            CREATE TABLE IF NOT EXISTS index_jobs(
                task_id TEXT PRIMARY KEY,app_id TEXT NOT NULL,user_id TEXT NOT NULL,
                key TEXT NOT NULL,source_hash TEXT NOT NULL);
        """)

    def index(self, app, params):
        key = text(params.get("key"), "key", 128)
        source = self.store.db.execute("SELECT value FROM objects WHERE app_id=? AND user_id=? AND key=?",
                                       (app["id"], app["user_id"], key)).fetchone()
        require(source is not None, "NOT_FOUND", "knowledge source not found")
        value = json.loads(source[0])
        request = {"input": value if isinstance(value, str) else source[0],
                   "idempotency_key": params.get("idempotency_key"), "timeout_ms": params.get("timeout_ms", 30000)}
        result = self.runtime.submit(app, request, "embed")
        self.store.db.execute("INSERT OR REPLACE INTO index_jobs VALUES(?,?,?,?,?)",
                              (result["id"], app["id"], app["user_id"], key, hashlib.sha256(source[0].encode()).hexdigest()))
        return result

    def tick(self):
        for job in self.store.db.execute("SELECT * FROM index_jobs").fetchall():
            task = self.store.db.execute("SELECT * FROM tasks WHERE id=?", (job["task_id"],)).fetchone()
            if task and task["state"] in ("queued", "running"):
                continue
            if task and task["state"] == "succeeded":
                app = self.store.db.execute("SELECT grants FROM apps WHERE id=? AND user_id=?", (job["app_id"], job["user_id"])).fetchone()
                source = self.store.db.execute("SELECT value FROM objects WHERE app_id=? AND user_id=? AND key=?", (job["app_id"], job["user_id"], job["key"])).fetchone()
                if (app and {"storage.private", "knowledge.write", "ai.embed"} <= set(json.loads(app[0])) and
                        source and hashlib.sha256(source[0].encode()).hexdigest() == job["source_hash"]):
                    result = json.loads(task["result"])
                    self.store.db.execute("INSERT OR REPLACE INTO vectors VALUES(?,?,?,?,?,?)",
                                          (job["app_id"], job["user_id"], job["key"], job["source_hash"], result["model"], encode(result["embedding"])))
            self.store.db.execute("DELETE FROM index_jobs WHERE task_id=?", (job["task_id"],))

    def invalidate(self, app, key):
        for table in ("vectors", "index_jobs"):
            self.store.db.execute(f"DELETE FROM {table} WHERE app_id=? AND user_id=? AND (key=? OR key IN (SELECT key FROM objects WHERE app_id=? AND user_id=? AND source_key=?))",
                                  (app["id"], app["user_id"], key, app["id"], app["user_id"], key))

    def search(self, app, params):
        vector = params.get("vector")
        model = text(params.get("model"), "model", 128)
        limit = integer(params.get("limit", 5), "limit", 1, 20)
        require(isinstance(vector, list) and 1 <= len(vector) <= 4096 and all(
            finite_number(v) for v in vector), "INVALID_ARGUMENT", "invalid vector")
        norm = math.hypot(*vector)
        require(math.isfinite(norm) and norm > 0, "INVALID_ARGUMENT", "vector must have finite nonzero norm")
        rows = self.store.db.execute("SELECT v.*,o.value FROM vectors v JOIN objects o ON v.app_id=o.app_id AND v.user_id=o.user_id AND v.key=o.key WHERE v.app_id=? AND v.user_id=? AND v.model=?",
                                    (app["id"], app["user_id"], model)).fetchall()
        matches = []
        for row in rows:
            candidate = json.loads(row["vector"])
            if len(candidate) != len(vector) or hashlib.sha256(row["value"].encode()).hexdigest() != row["source_hash"]:
                continue
            other_norm = math.hypot(*candidate)
            if other_norm == 0 or not math.isfinite(other_norm):
                continue
            score = sum((a / norm) * (b / other_norm) for a, b in zip(vector, candidate))
            matches.append({"key": row["key"], "score": score})
        # Return references, not unbounded source contents; storage.get rechecks authorization.
        return {"matches": sorted(matches, key=lambda x: (-x["score"], x["key"]))[:limit],
                "model": model, "retrieval": "cosine"}
