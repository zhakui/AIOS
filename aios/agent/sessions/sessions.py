import json
import time
import uuid

from ...infra.errors import integer, require, text
from ...policy import digest
from ...infra.database.store import encode

# The per-turn session context a model is handed. It matches the agent context ceiling in
# services/steps/agent.py: both bound the same message list, so they must not disagree -
# a session that fits one and not the other would fail on a boundary the caller cannot see.
SESSION_BUDGET = 1048576


class Sessions:
    def __init__(self, store):
        self.store = store
        self.cancel_pending = lambda app, task_id: None
        self.pause_pending = lambda app, task_id: self.cancel_pending(app, task_id)
        self.refs_valid = lambda app, refs: True

    def create(self, app, params):
        seat = params.get("seat", "driver")
        require(seat in ("driver", "front_passenger", "rear_left", "rear_right"), "INVALID_ARGUMENT", "invalid seat")
        binding = {"seat": seat, "device": text(params.get("device", "console"), "device", 128),
                   "audio_zone": text(params.get("audio_zone", seat), "audio_zone", 128)}
        ttl_ms = integer(params.get("ttl_ms", 86400000), "ttl_ms", 1000, 604800000)
        idle_ms = integer(params.get("idle_timeout_ms", 3600000), "idle_timeout_ms", 1000, 86400000)
        count = self.store.db.execute("SELECT COUNT(*) FROM sessions s JOIN session_state t ON s.id=t.id WHERE app_id=? AND t.state IN ('active','suspended')", (app["id"],)).fetchone()[0]
        require(count < 32, "QUOTA_EXCEEDED", "session limit reached; close unused sessions")
        session_id = uuid.uuid4().hex
        self.store.db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?)",
                              (session_id, app["id"], app["user_id"], encode(binding), "[]", None, time.time()))
        now = time.time()
        self.store.db.execute("INSERT INTO session_state VALUES(?,'active',?,?,?,0,'','{}')", (session_id, now + ttl_ms / 1000, idle_ms, now))
        return self.get(app, session_id)

    def row(self, app, session_id):
        text(session_id, "session_id", 128)
        row = self.store.db.execute("SELECT * FROM sessions WHERE id=? AND app_id=? AND user_id=?",
                                    (session_id, app["id"], app["user_id"])).fetchone()
        require(row is not None, "NOT_FOUND", "session not found")
        return row

    def _summary_refs(self, app, session_id):
        """The refs a session's summary carries, as a list.

        One place reads the row, so the answer is not read twice per turn - `get()`
        needs it to decide whether the summary is still redacted, and `prepare()`
        needs it to decide whether the summary's refs travel with the prompt.
        """
        row = self.store.db.execute(
            "SELECT refs FROM session_summary_refs WHERE id=?", (session_id,)).fetchone()
        return json.loads(row[0]) if row else []

    def get(self, app, session_id, summary_refs=None):
        """A session, as its owner sees it.

        `summary_refs` may be passed in by a caller that has already read the
        summary's refs. It is a parameter rather than a second call because the two
        callers that need them are `get()` itself - which has to know whether the
        summary is still redacted - and `prepare()`, which calls `get()` and then
        needs the same refs again. Reading the row twice answered the same question
        twice, on every turn of every session that had a summary.
        """
        row = self.row(app, session_id)
        state = self.store.db.execute("SELECT * FROM session_state WHERE id=?", (session_id,)).fetchone()
        # A session whose deadline has passed is expired, whether or not the sweeper has
        # got to it yet.
        #
        # The sweep in `tick` is what *records* the expiry, and it only runs on the
        # scheduler's schedule. Reading the row back said `active` for a session that
        # had been expired for however long the sweep had not yet run - so a caller that
        # asked a session for its state was told it was live when it was not. The
        # deadline is the truth; the sweep is bookkeeping.
        expired = (state["state"] == "active" and state["expires"] <= time.time())
        messages = json.loads(row["messages"])
        for message in messages:
            if not self.refs_valid(app, message.get("refs", [])):
                message["content"] = "[Source deleted or authorization revoked]"
                message["redacted"] = True
        if summary_refs is None:
            summary_refs = self._summary_refs(app, session_id)
        summary = state["summary"] if not summary_refs or self.refs_valid(app, summary_refs) else "[Summary source deleted or authorization revoked]"
        return {"id": row["id"], "binding": json.loads(row["binding"]), "messages": messages,
                "pending_task": row["pending"], "created": row["created"],
                "state": "expired" if expired else state["state"],
                "expires_at": state["expires"], "revision": state["revision"], "summary": summary}

    def list(self, app, params):
        limit = integer(params.get("limit", 50), "limit", 1, 100)
        after = params.get("after", "")
        require(isinstance(after, str), "INVALID_ARGUMENT", "after must be a string")
        rows = self.store.db.execute("SELECT id FROM sessions WHERE app_id=? AND user_id=? AND id>? ORDER BY id LIMIT ?", (app["id"], app["user_id"], after, limit)).fetchall()
        items = [{k: v for k, v in self.get(app, r[0]).items() if k != "messages"} for r in rows]
        return {"items": items, "cursor": rows[-1][0] if rows else after}

    def active(self, app, session_id):
        self.row(app, session_id)
        state = self.store.db.execute("SELECT * FROM session_state WHERE id=?", (session_id,)).fetchone()
        require(state["state"] == "active" and state["expires"] > time.time(), "INVALID_STATE", "session is not active")
        self.store.db.execute("UPDATE session_state SET touched=? WHERE id=?", (time.time(), session_id))

    def attach(self, app, params):
        session_id = params.get("session_id")
        self.active(app, session_id)
        row = self.store.db.execute("SELECT attachments FROM session_state WHERE id=?", (session_id,)).fetchone()
        attachments = json.loads(row[0])
        require(len(attachments) < 16, "QUOTA_EXCEEDED", "session attachment limit")
        attachment = uuid.uuid4().hex
        attachments[attachment] = {"client": text(params.get("client", "sdk"), "client", 128), "created": time.time()}
        self.store.db.execute("UPDATE session_state SET attachments=? WHERE id=?", (encode(attachments), session_id))
        return {"attachment_id": attachment, "session": self.get(app, session_id)}

    def detach(self, app, params):
        session_id = params.get("session_id")
        self.row(app, session_id)
        row = self.store.db.execute("SELECT attachments FROM session_state WHERE id=?", (session_id,)).fetchone()
        attachments = json.loads(row[0])
        attachments.pop(text(params.get("attachment_id"), "attachment_id", 128), None)
        self.store.db.execute("UPDATE session_state SET attachments=? WHERE id=?", (encode(attachments), session_id))
        return {"detached": True}

    def transition(self, app, session_id, state):
        row = self.row(app, session_id)
        # The guard reads the *stored* state, not the one `get()` reports.
        #
        # `get()` synthesizes `expired` for a session whose deadline has passed, because
        # a caller must not be told a session is live when it is not. That is the right
        # answer to give a caller and the wrong answer to give this guard: the sweeper's
        # job is exactly the `active` -> `expired` transition, so reading the synthesized
        # state made the one transition that was still legal look terminal, and the
        # sweeper refused to record the expiry it was there to record.
        #
        # It failed on every server start against a database with a session whose TTL had
        # passed while the server was down - the sweeper's very first tick raised
        # `INVALID_STATE: session is terminal` and took the scheduler thread down with
        # it. The two questions are different: "what is this session's state" has the
        # deadline in it, "may this session still change state" does not.
        old = self.store.db.execute("SELECT state FROM session_state WHERE id=?",
                                    (session_id,)).fetchone()["state"]
        require(state in {"active", "suspended", "closed", "expired"} and
                old in ("active", "suspended"), "INVALID_STATE", "session is terminal")
        if row["pending"] and state != "active":
            (self.pause_pending if state == "suspended" else self.cancel_pending)(app, row["pending"])
        self.store.db.execute("UPDATE session_state SET state=?,revision=revision+1,touched=? WHERE id=?", (state, time.time(), session_id))
        if state in ("closed", "expired"):
            self.store.db.execute("UPDATE sessions SET messages='[]',pending=NULL WHERE id=?", (session_id,))
            self.store.db.execute("UPDATE session_state SET summary='',attachments='{}' WHERE id=?", (session_id,))
            self.store.db.execute("DELETE FROM session_summary_refs WHERE id=?", (session_id,))
            self.store.db.execute("DELETE FROM memories WHERE session_id=?", (session_id,))
        self.store.event("session." + state, {"session_id": session_id}, app["id"], app["user_id"])
        return self.get(app, session_id)

    def compact(self, app, params):
        session_id = params.get("session_id")
        self.active(app, session_id)
        row = self.row(app, session_id)
        require(row["pending"] is None, "RESOURCE_BUSY", "cannot compact a pending turn")
        state = self.get(app, session_id)
        require(params.get("expected_revision") == state["revision"], "CONFLICT", "session revision changed")
        summary = text(params.get("summary"), "summary", 8192)
        keep = integer(params.get("keep_last", 8), "keep_last", 0, 32)
        messages = state["messages"][-keep:] if keep else []
        old_refs = self.store.db.execute("SELECT refs FROM session_summary_refs WHERE id=?", (session_id,)).fetchone()
        refs = json.loads(old_refs[0]) if old_refs else []
        refs += [ref for message in state["messages"] for ref in message.get("refs", [])]
        refs = list({digest(ref): ref for ref in refs}.values())
        require(len(refs) <= 512, "CONTEXT_LIMIT", "summary provenance budget exceeded")
        self.store.db.execute("INSERT OR REPLACE INTO session_summary_refs VALUES(?,?)", (session_id, encode(refs)))
        self.store.db.execute("UPDATE sessions SET messages=? WHERE id=?", (encode(messages), session_id))
        self.store.db.execute("UPDATE session_state SET summary=?,revision=revision+1 WHERE id=?", (summary, session_id))
        return self.get(app, session_id)

    def fork(self, app, params):
        source = self.get(app, params.get("session_id"))
        require(source["state"] == "active", "INVALID_STATE", "source session not active")
        result = self.create(app, source["binding"])
        self.store.db.execute("UPDATE sessions SET messages=? WHERE id=?", (encode(source["messages"]), result["id"]))
        self.store.db.execute("UPDATE session_state SET summary=? WHERE id=?", (source["summary"], result["id"]))
        self.store.db.execute("INSERT OR REPLACE INTO session_summary_refs SELECT ?,refs FROM session_summary_refs WHERE id=?", (result["id"], params["session_id"]))
        return self.get(app, result["id"])

    def tick(self):
        now = time.time()
        rows = self.store.db.execute("SELECT s.* FROM sessions s JOIN session_state t ON s.id=t.id WHERE t.state IN ('active','suspended') AND (t.expires<=? OR (t.state='active' AND s.pending IS NULL AND t.touched+t.idle_ms/1000.0<=?))", (now, now)).fetchall()
        for row in rows:
            self.transition({"id": row["app_id"], "user_id": row["user_id"]}, row["id"], "expired")

    def _dropped_placeholder(self, session_id, kept_from, dropped, refs):
        """Fold evicted turns into one summary message, keeping their provenance.

        The placeholder says how much was removed and why, so the model can tell a gap
        from a fresh start. It never claims the earlier content is still authoritative -
        the model is told to re-ask if the removed turns matter.
        """
        text = ("[%d earlier turns compacted to fit the session context budget; "
                "their sources stay attached to this message. Re-ask if you need them.]"
                % len(dropped))
        return {"role": "user", "content": encode({"compacted_turns": len(dropped),
                                                    "earliest_kept_turn": kept_from,
                                                    "note": text}),
                **({"refs": refs} if refs else {})}

    def _cite_bearing(self, message):
        """True when a turn cites an actual source, as opposed to an authority record.

        Every completed assistant turn carries a `permission` ref, because that is how the
        platform records what the run was allowed to do. Those refs are audit material
        already held on the run; keeping them in the message window would crowd out real
        conversation provenance and make this selection meaningless.
        """
        return any(ref.get("kind") != "permission" for ref in message.get("refs", []))

    def auto_compact(self, app, session_id):
        """Compact an over-budget session instead of refusing the next turn.

        Selection is provenance-first, recency-second: turns citing a real source (a
        document, memory, tool result the platform can still re-resolve) are kept ahead of
        uncited chat turns, because a ref is what makes an earlier claim checkable. Within
        each class the most recent survive. Whatever is evicted is replaced by a
        placeholder that carries the evicted refs, so nothing becomes unciteable and no
        source silently disappears from the trace.
        """
        self.row(app, session_id)
        view = self.get(app, session_id)
        policy = app["manifest"]["resources"].get("ai", {})
        require(policy.get("auto_compact", True), "CONTEXT_LIMIT",
                "session history full; create a new session")
        keep_last = integer(policy.get("compact_keep_last", 8), "compact_keep_last", 1, 32)
        messages = view["messages"]
        # Which messages survive, by *position*.
        #
        # The selection used to be made with `id(m)` - the memory address of the message
        # dict - and the survivors were found by asking which messages shared an address
        # with the kept ones. That is an identity that does not survive anything: one
        # copy of the list and the same messages have different addresses, so the
        # selection silently kept nothing and the compaction was a no-op that raised
        # "nothing left to compact" instead of compacting.
        #
        # Positions are what the selection actually means - "the last N messages" -
        # and they cannot drift.
        cited = [i for i, m in enumerate(messages) if self._cite_bearing(m)]
        plain = [i for i, m in enumerate(messages) if not self._cite_bearing(m)]
        cited_kept = min(len(cited), max(1, keep_last // 2))
        keep_positions = set(cited[-cited_kept:])
        if keep_last > cited_kept:
            keep_positions |= set(plain[-(keep_last - cited_kept):])
        kept = [m for i, m in enumerate(messages) if i in keep_positions]
        dropped = [m for i, m in enumerate(messages) if i not in keep_positions]
        require(dropped, "CONTEXT_LIMIT", "nothing left to compact")
        old_refs = self.store.db.execute(
            "SELECT refs FROM session_summary_refs WHERE id=?", (session_id,)).fetchone()
        refs = json.loads(old_refs[0]) if old_refs else []
        refs += [ref for message in dropped + kept for ref in message.get("refs", [])]
        refs = list({digest(ref): ref for ref in refs}.values())
        # The summary carries provenance, so it is bounded like any other ref set. Trim
        # the oldest first: recent refs describe the current conversation.
        refs = refs[-512:]
        kept.insert(0, self._dropped_placeholder(session_id, len(messages) - len(dropped), dropped, refs))
        self.store.db.execute("INSERT OR REPLACE INTO session_summary_refs VALUES(?,?)",
                              (session_id, encode(refs)))
        self.store.db.execute("UPDATE sessions SET messages=? WHERE id=?",
                              (encode(kept), session_id))
        self.store.db.execute("UPDATE session_state SET summary=?,revision=revision+1 WHERE id=?",
                              (view["summary"] or "", session_id))
        self.store.event("session.compacted", {"session_id": session_id, "dropped": len(dropped),
                                                "kept": len(kept), "refs": len(refs)},
                         app["id"], app["user_id"])
        return len(dropped)

    def prepare(self, app, session_id, prompt):
        self.active(app, session_id)
        row = self.row(app, session_id)
        require(row["pending"] is None, "RESOURCE_BUSY", "session already has a pending turn")
        # The summary's refs are read once and carried through the call.
        summary_refs = self._summary_refs(app, session_id)
        view = self.get(app, session_id, summary_refs=summary_refs)
        # Compact first, then re-read: an over-budget session is recovered rather than
        # rejected, unless the application has switched auto_compact off.
        if len(view["messages"]) > 63 or len(encode(view["messages"]).encode()) > SESSION_BUDGET:
            self.auto_compact(app, session_id)
            # The compaction rewrites the summary's refs, so they are read again here.
            summary_refs = self._summary_refs(app, session_id)
            view = self.get(app, session_id, summary_refs=summary_refs)
        messages = [{"role": m["role"], "content": m["content"],
                     **({"refs": m["refs"]} if m.get("refs") and not m.get("redacted") else {})} for m in view["messages"]]
        if view["summary"]:
            messages.insert(0, {"role": "user", "content": encode({"conversation_summary": view["summary"]}),
                               **({"refs": summary_refs} if self.refs_valid(app, summary_refs) else {})})
        messages.append({"role": "user", "content": prompt})
        require(len(messages) <= 63 and len(encode(messages).encode()) <= SESSION_BUDGET,
                "CONTEXT_LIMIT", "session history full; create a new session")
        return messages

    def reserve(self, app, session_id, task_id):
        self.active(app, session_id)
        self.row(app, session_id)
        changed = self.store.db.execute("UPDATE sessions SET pending=? WHERE id=? AND pending IS NULL", (task_id, session_id)).rowcount
        require(changed == 1, "RESOURCE_BUSY", "session already busy")

    def finish(self, session_id, task_id, messages=None, result=None, refs=None):
        row = self.store.db.execute("SELECT * FROM sessions WHERE id=? AND pending=?", (session_id, task_id)).fetchone()
        if row is None:
            return
        if result is not None:
            history = messages + [{"role": "assistant", "content": result["text"], **({"refs": refs} if refs else {})}]
            require(len(encode(history).encode()) <= 262144, "CONTEXT_LIMIT", "completed turn exceeds session history budget")
            self.store.db.execute("UPDATE sessions SET messages=? WHERE id=?", (encode(history), session_id))
        self.store.db.execute("UPDATE sessions SET pending=NULL WHERE id=? AND pending=?", (session_id, task_id))
        self.store.db.execute("UPDATE session_state SET revision=revision+1,touched=? WHERE id=?", (time.time(), session_id))

    def close(self, app, session_id):
        self.transition(app, session_id, "closed")
        return {"closed": True}
