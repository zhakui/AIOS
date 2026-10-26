"""The team.* namespace: messages posted into a running team.

Split from the dispatcher so each namespace's methods have a file of their own,
and the bus stays a router: it decides which domain owns a call, and nothing else.

The class forwards every attribute of the bus, so a method here reads
`self.runs` or `self.permit` exactly as it did before it moved.
"""

import json
import time

from ...infra.states import TERMINAL
from ...infra.errors import require, text
from ...policy import permit


__all__ = ["Team"]


class Team:
    """The team.* namespace."""

    def __init__(self, bus):
        self._bus = bus

    def __getattr__(self, name):
        # Forward on lookup, not on construction: the bus wires its subsystems after it
        # builds these facades, so anything copied at __init__ time would be a snapshot
        # of the half-built bus.
        return getattr(self._bus, name)

    def handle(self, app, method, params):
        permit(app, "team.run")
        run_id = app.get("_team_id", params.get("run_id"))
        row = self.runs.row(app, run_id)
        require(row["kind"] == "team", "INVALID_ARGUMENT", "not a Team run")
        request = json.loads(row["request"])
        definition = self.assets.get(app, "team", request["team_id"])["definition"]
        names = {r["name"] for r in definition["agents"]} | ({"supervisor"} if definition.get("supervisor") else set())
        if method == "team.send":
            require(row["state"] not in TERMINAL, "INVALID_STATE", "Team already ended")
            recipient = params.get("to", "*")
            require(recipient == "*" or recipient in names, "INVALID_ARGUMENT", "unknown recipient")
            content = text(params.get("content"), "content", 8192)
            count = self.store.db.execute("SELECT COUNT(*) FROM team_messages WHERE run_id=?", (run_id,)).fetchone()[0]
            require(count < 128, "QUOTA_EXCEEDED", "Team message budget exceeded")
            sender = app.get("_role", "application")
            self.store.db.execute("INSERT INTO team_messages(run_id,owner,user_id,sender,recipient,content,created) VALUES(?,?,?,?,?,?,?)", (run_id, app["id"], app["user_id"], sender, recipient, content, time.time()))
            return {"sent": True, "sender": sender}
        rows = self.store.db.execute("SELECT * FROM team_messages WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
        return [{"sequence": r["seq"], "sender": r["sender"], "to": r["recipient"], "content": r["content"]} for r in rows
                if not app.get("_role") or r["recipient"] in ("*", app["_role"]) or r["sender"] == app["_role"]]
