"""The run.* namespace: submit, observe, and control a durable run.

Split from the dispatcher so each namespace's methods have a file of their own,
and the bus stays a router: it decides which domain owns a call, and nothing else.

The class forwards every attribute of the bus, so a method here reads
`self.runs` or `self.permit` exactly as it did before it moved.
"""

import json
import time

from ...agent.runs import TERMINAL
from ...infra.errors import AiosError, require


__all__ = ["Run"]


class Run:
    """The run.* namespace."""

    def __init__(self, bus):
        self._bus = bus

    def __getattr__(self, name):
        # Forward on lookup, not on construction: the bus wires its subsystems after it
        # builds these facades, so anything copied at __init__ time would be a snapshot
        # of the half-built bus.
        return getattr(self._bus, name)

    def handle(self, app, method, params):
        run_id = params.get("run_id")
        if method == "run.submit":
            return self.runs.submit(app, params.get("kind", "model"), params.get("request", {}))
        if method == "run.list":
            return self.runs.list(app, params)
        if method in ("run.get", "run.cancel", "run.pause", "run.resume", "run.forget"):
            return getattr(self.runs, method.split(".")[1])(app, run_id)
        if method == "run.tree":
            return self.runs.tree(app, run_id)
        if method in ("run.events", "run.trace"):
            return self.runs.events(app, params)
        if method == "run.signal":
            return self.runs.signal(app, params)
        if method == "run.artifacts":
            row = self.runs.row(app, run_id)
            self.runs.view(app, row)
            result = []
            for artifact in self.store.db.execute("SELECT * FROM artifacts WHERE run_id=?", (run_id,)):
                valid = self.refs_valid(app, json.loads(artifact["refs"]))
                result.append({"id": artifact["id"], "name": artifact["name"], "content": json.loads(artifact["content"]) if valid else None, "redacted": not valid})
            return result
        if method == "run.replay":
            row = self.runs.row(app, run_id)
            require(row["state"] in TERMINAL, "INVALID_STATE", "replay requires a terminal run")
            # Recorded replay does not repeat effects or call a model.
            return {"mode": "recorded", "run": self.runs.view(app, row), "trace": self.runs.events(app, params)}
        raise AiosError("METHOD_NOT_FOUND", "unknown run method")
