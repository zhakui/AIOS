"""Session auto-compaction: recover an over-budget session instead of refusing it.

Contracts: 10-reasoning-and-context.md §3, 08-execution-loop.md (context.compacted).
"""
import json
import unittest

from aios.infra.errors import AiosError
from tests.test_core import ADMIN, manifest
from tests.test_platform import PlatformCase


class CompactionCase(PlatformCase):
    def fill(self, session_id, turns=40, refs=False, token=None):
        """Drive real model turns so the history is written the normal way."""
        call = (lambda method, **kw: self.core.dispatch(token, method, kw)) if token else self.call
        for i in range(turns):
            self.wait_for(call("run.submit", kind="model",
                               request={"prompt": "turn %d" % i, "session_id": session_id,
                                        "idempotency_key": "fill-%d" % i},
                               idempotency_key="fill-%d" % i))

    def raw_messages(self, session_id):
        row = self.core.store.db.execute(
            "SELECT messages FROM sessions WHERE id=?", (session_id,)).fetchone()
        return json.loads(row[0])

    def write_messages(self, session_id, messages):
        self.core.store.db.execute("UPDATE sessions SET messages=? WHERE id=?",
                                   (json.dumps(messages), session_id))

    def app(self):
        return self.core._resolve_app(self.installation, "driver")

    def wait_for(self, run):
        """Drive a submitted run to a terminal state (works for any credential)."""
        import time
        run_id = run["id"] if isinstance(run, dict) else run
        for _ in range(500):
            row = self.core.store.db.execute("SELECT state,error FROM runs WHERE id=?",
                                             (run_id,)).fetchone()
            if row["state"] in ("succeeded", "failed", "cancelled", "timed_out", "interrupted"):
                self.assertEqual(row["state"], "succeeded", row["error"])
                return row["state"]
            self.core.tick()
            time.sleep(0.01)
        self.fail("run did not settle: " + run_id)

    def over_budget_session(self, plain=70, cited=2, turns=20):
        """A session deliberately pushed past the 63-message budget.

        Fills real turns first (so the shape is realistic and stays under the limit while
        doing so), then appends history directly. Appending is what keeps the test
        deterministic: compaction fires the moment the budget is crossed, so building the
        overflow turn-by-turn would compact long before the assertions run.
        """
        session = self.call("session.create", ttl_ms=600000)
        self.fill(session["id"], turns=turns)
        messages = self.raw_messages(session["id"])
        memory = self.call("memory.remember", key="k", content="tyre pressure check due")
        for i in range(plain):
            messages.append({"role": "user", "content": "filler %d" % i})
            messages.append({"role": "assistant", "content": "filler reply %d" % i})
        for i in range(cited):
            messages.append({"role": "assistant", "content": "cited turn %d" % i,
                             "refs": [memory["ref"]]})
        self.write_messages(session["id"], messages)
        return session, memory

    def compacted_events(self, session_id):
        return [json.loads(r[0]) for r in self.core.store.db.execute(
            "SELECT data FROM events WHERE type=? ORDER BY seq", ("session.compacted",)).fetchall()]


class AutoCompactionTests(CompactionCase):
    def test_a_long_session_is_compacted_instead_of_rejected(self):
        session, _ = self.over_budget_session()
        before = len(self.raw_messages(session["id"]))
        self.assertGreater(before, 63)
        # the next turn must be accepted, not refused
        self.success(self.submit("run.submit", kind="model",
                                 request={"prompt": "one more", "session_id": session["id"],
                                          "idempotency_key": "over-budget"}))
        after = self.call("session.get", session_id=session["id"])
        self.assertLess(len(after["messages"]), before)
        self.assertIn("one more", after["messages"][-1]["content"])

    def test_compaction_is_recorded_and_reports_what_it_dropped(self):
        session, _ = self.over_budget_session()
        self.success(self.submit("run.submit", kind="model",
                                 request={"prompt": "trigger", "session_id": session["id"],
                                          "idempotency_key": "trigger"}))
        events = self.compacted_events(session["id"])
        self.assertTrue(events, "compaction must leave an audit event")
        payload = events[-1]
        self.assertGreater(payload["dropped"], 0)
        # `kept` describes the state compaction left behind; the turn that triggered it then
        # adds its own prompt and reply
        self.assertEqual(len(self.raw_messages(session["id"])), payload["kept"] + 2)

    def test_the_placeholder_tells_the_model_history_was_removed(self):
        session, _ = self.over_budget_session()
        self.success(self.submit("run.submit", kind="model",
                                 request={"prompt": "trigger", "session_id": session["id"],
                                          "idempotency_key": "trigger"}))
        first = self.raw_messages(session["id"])[0]
        payload = json.loads(first["content"])
        self.assertIn("compacted_turns", payload)
        self.assertIn("Re-ask", payload["note"])

    def test_ref_bearing_turns_outrank_plain_turns(self):
        # provenance-first: a turn that cites a source must survive longer than chat noise
        session, memory = self.over_budget_session()
        self.success(self.submit("run.submit", kind="model",
                                 request={"prompt": "trigger", "session_id": session["id"],
                                          "idempotency_key": "trigger"}))
        survivors = [m for m in self.raw_messages(session["id"]) if m.get("refs")]
        self.assertTrue(any("cited turn" in str(m["content"]) for m in survivors),
                        "cited turns must be kept ahead of uncited filler")
        # and the authority-only refs must not have displaced them
        plain_kept = [m for m in self.raw_messages(session["id"])
                      if str(m["content"]).startswith("filler")]
        self.assertEqual(len(plain_kept), 8 - 2)

    def test_the_refs_of_dropped_turns_stay_resolvable(self):
        session, memory = self.over_budget_session()
        self.success(self.submit("run.submit", kind="model",
                                 request={"prompt": "trigger", "session_id": session["id"],
                                          "idempotency_key": "trigger"}))
        row = self.core.store.db.execute(
            "SELECT refs FROM session_summary_refs WHERE id=?", (session["id"],)).fetchone()
        self.assertIn(memory["ref"]["id"], json.dumps(json.loads(row[0])),
                      "an evicted turn's source must not vanish from the trace")

    def test_compaction_can_be_switched_off_and_then_the_hard_limit_applies(self):
        session, _ = self.over_budget_session()
        app = self.app()
        app["manifest"]["resources"].setdefault("ai", {})["auto_compact"] = False
        with self.assertRaises(AiosError) as caught:
            self.core.sessions.prepare(app, session["id"], "next")
        self.assertEqual(caught.exception.code, "CONTEXT_LIMIT")
        self.assertFalse(self.compacted_events(session["id"]))

    def test_compaction_can_be_switched_off_through_the_manifest(self):
        # the opt-out has to be expressible in the manifest, not only by poking the
        # in-memory copy during a test
        m = manifest("com.example.nocompact")
        m["resources"]["ai"] = {"auto_compact": False}
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": m, "grants": m["permissions"]})
        token = installed["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        app = self.core._resolve_app(installed["installation_id"], "driver")
        self.assertFalse(app["manifest"]["resources"]["ai"]["auto_compact"])

        session = self.core.dispatch(token, "session.create", {"ttl_ms": 600000})
        self.fill(session["id"], turns=4, token=token)
        messages = self.raw_messages(session["id"])
        for i in range(70):
            messages.append({"role": "user", "content": "filler %d" % i})
        self.write_messages(session["id"], messages)
        with self.assertRaises(AiosError) as caught:
            self.core.sessions.prepare(app, session["id"], "next")
        self.assertEqual(caught.exception.code, "CONTEXT_LIMIT")

    def test_a_malformed_compaction_knob_is_rejected_at_install(self):
        m = manifest("com.example.badknob")
        m["resources"]["ai"] = {"auto_compact": "yes"}
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(ADMIN, "admin.apps.install",
                               {"manifest": m, "grants": m["permissions"]})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        m["resources"]["ai"] = {"compact_keep_last": 99}
        with self.assertRaises(AiosError):
            self.core.dispatch(ADMIN, "admin.apps.install",
                               {"manifest": m, "grants": m["permissions"]})

    def test_a_compacted_session_still_enforces_the_remaining_budget(self):
        # compaction must not become a way to smuggle unbounded history through
        session, _ = self.over_budget_session()
        app = self.app()
        app["manifest"]["resources"].setdefault("ai", {})["compact_keep_last"] = 2
        self.core.sessions.prepare(app, session["id"], "next")
        # 2 kept (at most keep_last//2 cited) + placeholder + the new prompt
        self.assertLessEqual(len(self.raw_messages(session["id"])), 5)

    def test_a_small_session_is_never_compacted(self):
        session = self.call("session.create", ttl_ms=600000)
        self.fill(session["id"], turns=2)
        messages = self.raw_messages(session["id"])
        self.core.sessions.prepare(self.app(), session["id"], "next")
        self.assertEqual(len(self.raw_messages(session["id"])), len(messages))
        self.assertFalse(self.compacted_events(session["id"]))


if __name__ == "__main__":
    unittest.main()