"""Learning from run trajectories: retrieval strategy and tool preference only.

The comparison notes in docs/agno-comparison.md flagged the tension explicitly: automatic
learning conflicts with the invariant that external content and derived state are never an
authority source. The resolution here is structural rather than procedural - the learned
record has nowhere to put a permission, and nothing in the execution path reads learned
state to build a grant set. Learning may only reorder and annotate what the credential
already permits.

Contracts: 11-scheduling-and-learning.md §3.
"""
import json
import time

from ...agent.runs.engine import PERMISSIONS
from ...infra.errors import integer, require, text
from ...policy import permit, readable
from ...infra.database.store import encode

# What learning is allowed to remember. Each is a strategy preference, never an authority.
SIGNALS = {
    # which retrieval source answered a question, so a repeat question can try it first
    "retrieval_source": {"kind": "source", "max": 256},
    # which tool call shape worked, so the agent can prefer a proven route
    "tool_choice": {"kind": "tool", "max": 256},
}

# Fields that must never appear in a learned signal. Learning reads run outcomes, and a run
# row contains credential and grant material; a learned record is a prompt input, so keeping
# any of this out of the table is what stops learning from becoming an authority channel.
FORBIDDEN_SIGNAL_KEYS = ("grant", "permission", "token", "credential", "authority", "manifest")


def _validate_signal(name, value):
    require(name in SIGNALS, "INVALID_ARGUMENT", "unknown learning signal: " + str(name))
    limit = SIGNALS[name]["max"]
    value = text(value, name, limit)
    lowered = value.casefold()
    for word in FORBIDDEN_SIGNAL_KEYS:
        require(word not in lowered, "PERMISSION_DENIED",
                "learning may not record authority material (%s)" % word)
    return value


class Learning:
    """Records which strategies worked, and replays that as a hint.

    Deliberately narrow: two signals, both strategy-shaped. Nothing here reads or writes
    grants, and `hint()` filters its output through the caller's grants before returning,
    so a stale or forged preference cannot surface a tool the credential does not allow.
    """

    def __init__(self, platform):
        self.platform = platform
        self.core = platform.core
        self.store = platform.core.store
        # A signal needs repeated observations before it is trusted.
        self.min_samples = 2
        self.max_signals_per_owner = 256

    # ---- recording -------------------------------------------------------------
    def observe(self, app, run_row):
        """Derive signals from one finished run. Called from Runs.finish.

        Keyed on the *root* run: a tool call finishes as a child run, and without this
        the child's finish and the parent's finish would each count as one observation.
        """
        try:
            for name, value in self._signals_of(app, run_row):
                self._record(app["id"], app["user_id"], name, value, run_row["root_id"])
        except Exception:
            # Learning is an optimisation. It must never be able to fail a run that
            # already produced a correct result, so recording errors are swallowed here;
            # the run outcome itself is unaffected.
            return

    def _signals_of(self, app, run_row):
        """What this run tells us, derived only from its own row and trace.

        A tool attempt is evidenced by the tool run itself, not by a `tool.started`
        event: argument and permission checks in Tools.prepare can reject a call before
        that event exists, which is exactly the failure worth learning from.
        """
        succeeded = run_row["state"] == "succeeded"
        if run_row["kind"] == "tool":
            request = json.loads(run_row["request"] or "{}")
            tool_id = request.get("tool_id")
            if isinstance(tool_id, str) and tool_id:
                yield "tool_choice", tool_id if succeeded else "failed:" + tool_id
        events = self.store.db.execute(
            "SELECT type,data FROM run_events WHERE root_id=? ORDER BY seq", (run_row["root_id"],)).fetchall()
        for row in events:
            data = json.loads(row["data"] or "{}")
            if row["type"] == "workflow.node_completed" and data.get("node") and succeeded:
                yield "retrieval_source", str(data["node"])[:256]

    def _record(self, owner, user_id, name, value, run_id):
        row = self.store.db.execute(
            "SELECT samples,successes,run_id FROM learning_signals "
            "WHERE owner=? AND user_id=? AND signal=? AND value=?",
            (owner, user_id, name, value)).fetchone()
        now = time.time()
        if row is None:
            count = self.store.db.execute(
                "SELECT COUNT(*) FROM learning_signals WHERE owner=? AND user_id=?", (owner, user_id)).fetchone()[0]
            require(count < self.max_signals_per_owner, "QUOTA_EXCEEDED", "learning budget exhausted")
            self.store.db.execute(
                "INSERT INTO learning_signals VALUES(?,?,?,?,?,?,?,?)",
                (owner, user_id, name, value, 1, 0 if value.startswith("failed:") else 1, run_id, now))
            return
        # The unit of evidence is a run, not an event. One run may call the same tool
        # several times, and a tool call finishes as its own child run; counting either
        # would let a single run clear min_samples and make a preference look established
        # on one observation.
        if row["run_id"] == run_id:
            return
        success = 0 if value.startswith("failed:") else 1
        self.store.db.execute(
            "UPDATE learning_signals SET samples=samples+1,successes=successes+?,run_id=?,updated=? "
            "WHERE owner=? AND user_id=? AND signal=? AND value=?",
            (success, run_id, now, owner, user_id, name, value))

    # ---- replay ---------------------------------------------------------------
    def preferences(self, app, signal=None, limit=8):
        """Ranked strategy preferences for this installation, best first."""
        require(app is not None, "PERMISSION_DENIED", "learning is installation scoped")
        rows = self.store.db.execute(
            "SELECT signal,value,samples,successes FROM learning_signals "
            "WHERE owner=? AND user_id=? AND samples>=? ORDER BY successes DESC, samples DESC LIMIT ?",
            (app["id"], app["user_id"], self.min_samples, integer(limit, "limit", 1, 32)))
        return [{"signal": r["signal"], "value": r["value"], "samples": r["samples"],
                 "successes": r["successes"],
                 "score": round(r["successes"] / r["samples"], 3)} for r in rows]

    def hint(self, app, signal):
        """A model-facing hint. Every value is re-checked against the caller's grants."""
        permit(app, "tool.invoke")
        require(signal in SIGNALS, "INVALID_ARGUMENT", "unknown learning signal")
        values = [p["value"] for p in self.preferences(app, signal)]
        if signal == "tool_choice":
            # A hint may only mention a tool this credential can actually invoke.
            allowed = []
            for value in values:
                if value.startswith("failed:"):
                    continue
                try:
                    tool = self.platform.tools.get(app, value)
                except Exception:
                    continue
                if set(tool["definition"].get("permissions", [])) <= set(app["grants"]):
                    allowed.append(value)
            return {"signal": signal, "preferred_tools": allowed, "basis": "observed-run-outcomes"}
        return {"signal": signal, "preferred_sources": values, "basis": "observed-run-outcomes"}

    def forget(self, app):
        """Drop everything learned for this installation."""
        removed = self.store.db.execute(
            "SELECT COUNT(*) FROM learning_signals WHERE owner=? AND user_id=?",
            (app["id"], app["user_id"])).fetchone()[0]
        self.store.db.execute("DELETE FROM learning_signals WHERE owner=? AND user_id=?",
                              (app["id"], app["user_id"]))
        return {"forgotten": removed}

    def uninstall(self, installation_id):
        self.store.db.execute("DELETE FROM learning_signals WHERE owner=?", (installation_id,))