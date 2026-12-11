"""Independent memory service: scoped records, revisions, sharing and provenance."""
import hashlib
import json
import re
import time

from ...infra.errors import AiosError, require, text, integer
from ...policy import permit, readable, sharing, uid, state_budget, state_bytes
from ...infra.database.store import encode

# Automatic capture is deliberately bounded: extraction is advisory and a run must never
# be able to turn the memory store into an unbounded write log.
MAX_CANDIDATES = 16
MAX_AUTO_MEMORIES = 512
CAPTURE_CHARS = 16384
TOKEN = re.compile(r"[a-z0-9]+|[㐀-鿿]")


def _tokens(value):
    return set(TOKEN.findall(value.casefold()))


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
        phrase = query.casefold()
        wanted = _tokens(query)
        candidates = []
        for row in self.store.db.execute("SELECT * FROM memories WHERE user_id=? ORDER BY updated DESC", (app["user_id"],)):
            if not readable(row, app) or (row["expires"] is not None and row["expires"] <= time.time()):
                continue
            if params.get("session_id") and row["session_id"] != params["session_id"]:
                continue
            if params.get("kind") and row["kind"] != params["kind"]:
                continue
            content = row["content"].casefold()
            exact = bool(phrase) and phrase in content
            # A record that shares half of a multi-word query is more useful than a record
            # that merely happens to be recent. The 0.5 floor keeps one incidental token
            # from turning every memory into a match.
            coverage = len(wanted & _tokens(content)) / len(wanted) if wanted else 0.0
            if phrase and not exact and coverage < 0.5:
                continue
            candidates.append((exact, coverage, row["updated"], row))
        candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        result = []
        for _exact, _coverage, _updated, row in candidates:
            try:
                result.append(self.get(app, row["id"]))
            except AiosError:
                continue
            if len(result) == limit:
                break
        return {"items": result, "retrieval": "phrase+coverage+recency"}

    # ---- automatic capture -------------------------------------------------------
    #
    # Capture is a platform action on the application's behalf, not a second permission
    # model: the manifest opts in and the grants still decide whether it may happen. A
    # capture failure is advisory and must never roll back the run that already succeeded.

    @staticmethod
    def _capture_text(row, result):
        request = json.loads(row["request"] or "{}")
        request_input = request.get("input", request.get("prompt", request.get("question", "")))
        payload = {"run_id": row["id"], "kind": row["kind"], "input": request_input,
                   "result": result, "outcome": "succeeded"}
        value = encode(payload)
        if len(value) > CAPTURE_CHARS:
            payload = {"run_id": row["id"], "kind": row["kind"],
                       "input": request_input if isinstance(request_input, str) else encode(request_input),
                       "result": result if isinstance(result, str) else encode(result),
                       "outcome": "succeeded"}
            # Bound each half before serialising, then re-serialise: the outer JSON cannot
            # be sliced without producing invalid JSON for the extractor.
            payload["input"] = str(payload["input"])[:CAPTURE_CHARS // 3]
            payload["result"] = str(payload["result"])[:CAPTURE_CHARS // 3]
            value = encode(payload)
        return value[:CAPTURE_CHARS] if len(value) > CAPTURE_CHARS else value

    def capture_run(self, app, row, state, result):
        """Persist what a completed root run learned, when the manifest asked for it.

        Called after the run row is terminal. `episode` writes one summary synchronously;
        `extract` submits an independent `memory_extract` root run. It is a root rather
        than a child because `Runs.charge` refuses to charge a terminal root, and the
        parent is terminal by the time this runs.
        """
        if state != "succeeded" or row["parent_id"] is not None:
            return None
        if row["kind"] in ("memory_extract", "evaluation"):
            return None
        # A chain link that handed off did not finish the work; it only finished its
        # slice of it. Capturing it would write one half-story per link. The link that
        # actually ends the chain carries the complete result and is captured normally.
        if isinstance(result, dict) and (result.get("orchestration") or {}).get("continued"):
            return None
        policy = app.get("manifest", {}).get("resources", {}).get("ai", {})
        mode = policy.get("memory_auto_capture", "off")
        if mode not in ("episode", "extract") or "memory.write" not in app.get("grants", []):
            return None
        if mode == "extract" and "ai.generate" not in app.get("grants", []):
            return None
        root_id = row["root_id"] or row["id"]
        content = self._capture_text(row, result)
        if mode == "episode":
            key = "episode:" + str(root_id)
            exists = self.store.db.execute(
                "SELECT id FROM memories WHERE owner=? AND user_id=? AND key=?",
                (app["id"], app["user_id"], key)).fetchone()
            if exists:
                return {"mode": "episode", "skipped": "already captured", "memory_id": exists[0]}
            try:
                memory = self.remember(app, {"key": key, "kind": "episode", "content": content,
                                             "provenance": []})
                self.platform.runs.event(row["id"], "agent.memory_captured",
                                         {"mode": "episode", "kind": "episode",
                                          "memory_id": memory["id"], "run_id": row["id"]})
                return {"mode": "episode", "memory_id": memory["id"]}
            except AiosError as error:
                self.platform.runs.event(row["id"], "agent.memory_captured",
                                         {"mode": "episode", "skipped": error.code,
                                          "run_id": row["id"]})
                return {"mode": "episode", "skipped": error.code}
        request = {"content": content, "commit": True, "source_key": "run:" + str(root_id),
                   "idempotency_key": "memory-extract:" + str(root_id),
                   "budget": {"model_calls": 2, "tool_calls": 1, "child_runs": 1,
                              "max_tokens": 8192, "timeout_ms": 30000}}
        try:
            submitted = self.platform.runs.submit(app, "memory_extract", request)
            self.platform.runs.event(row["id"], "agent.memory_captured",
                                     {"mode": "extract", "run_id": submitted["id"]})
            return {"mode": "extract", "run_id": submitted["id"]}
        except (AiosError, KeyError, ValueError) as error:
            # A full queue or a revoked grant is not a reason to fail the answer the user
            # already received; the trace records that capture did not happen.
            self.platform.runs.event(row["id"], "agent.memory_captured",
                                     {"mode": "extract", "skipped": getattr(error, "code", "INVALID_ARGUMENT"),
                                      "run_id": row["id"]})
            return {"mode": "extract", "skipped": getattr(error, "code", "INVALID_ARGUMENT")}

    def commit_candidates(self, app, request, candidates):
        """Commit extracted candidates under deterministic keys.

        Extraction can run twice (resume, retry, or a second capture attempt); the key is
        derived from the source and the candidate text, so a duplicate is reported rather
        than written again. Candidates are advisory: one rejected candidate does not stop
        the others.
        """
        permit(app, "memory.write")
        require(isinstance(candidates, list) and 0 < len(candidates) <= MAX_CANDIDATES,
                "INVALID_ARGUMENT", "invalid memory candidates")
        source_key = text(request.get("source_key", "manual"), "source_key", 80)
        existing_auto = self.store.db.execute(
            "SELECT COUNT(*) FROM memories WHERE owner=? AND user_id=? AND key LIKE 'auto:%'",
            (app["id"], app["user_id"])).fetchone()[0]
        committed, duplicates, rejected = 0, 0, []
        for index, candidate in enumerate(candidates):
            require(isinstance(candidate, dict) and set(candidate) == {"kind", "content"},
                    "INVALID_ARGUMENT", "invalid memory candidate")
            kind = candidate["kind"]
            content = text(candidate["content"], "content", CAPTURE_CHARS)
            digest = hashlib.sha256((kind + "\0" + content).encode()).hexdigest()[:24]
            key = "auto:%s:%s" % (source_key, digest)
            old = self.store.db.execute(
                "SELECT id FROM memories WHERE owner=? AND user_id=? AND key=?",
                (app["id"], app["user_id"], key)).fetchone()
            if old:
                duplicates += 1
                continue
            if existing_auto >= MAX_AUTO_MEMORIES:
                rejected.append({"index": index, "code": "QUOTA_EXCEEDED",
                                 "message": "automatic memory cap reached"})
                continue
            try:
                self.remember(app, {"key": key, "kind": kind, "content": content,
                                    "provenance": []})
                committed += 1
                existing_auto += 1
            except AiosError as error:
                rejected.append({"index": index, "code": error.code, "message": str(error)})
        return {"committed": committed, "duplicates": duplicates, "rejected": rejected}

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
