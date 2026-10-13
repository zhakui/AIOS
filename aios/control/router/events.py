"""The event poll, and which events an application is allowed to have seen.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

import json

from ...infra.errors import AiosError, integer


class EventsRouter:
    """The event poll, and which events an application is allowed to have seen."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def poll(self, app, params):
        cursor = integer(params.get("cursor", 0), "cursor", 0, 2**63 - 1)
        limit = integer(params.get("limit", 100), "limit", 1, 100)
        rows = self.store.db.execute("SELECT * FROM events WHERE app_id=? AND user_id=? AND seq>? ORDER BY seq LIMIT ?",
                                    (app["id"], app["user_id"], cursor, limit)).fetchall()
        def visible(row):
            if row["type"] == "task.delta":
                try:
                    self.platform.guard_task(app, json.loads(row["data"])["task_id"])
                except AiosError:
                    return False
                return "ai.generate" in app["grants"]
            if row["type"].startswith("vehicle.command."):
                return "vehicle.climate.write" in app["grants"]
            if row["type"] == "vehicle.signal":
                signal = json.loads(row["data"])["signal"]
                return self.vehicle.SIGNAL_PERMISSIONS.get(signal) in app["grants"]
            return True
        events = [{"cursor": r["seq"], "type": r["type"], "data": json.loads(r["data"]), "timestamp": r["created"]}
                  for r in rows if visible(r)]
        oldest = self.store.db.execute("SELECT MIN(seq) FROM events").fetchone()[0] or 0
        return {"events": events, "cursor": rows[-1]["seq"] if rows else cursor,
                "oldest_cursor": oldest, "gap": cursor > 0 and cursor < oldest - 1}
