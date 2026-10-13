"""Paging a spilled tool result back into a model context.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

import json

from ...infra.errors import integer, require, text


class ArtifactsRouter:
    """Paging a spilled tool result back into a model context."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def get(self, app, params):
        artifact_id = text(params.get("artifact_id"), "artifact_id", 128)
        offset = integer(params.get("offset", 0), "offset", 0, 1048576)
        limit = integer(params.get("limit", 32768), "limit", 1, 65536)
        rows = self.store.db.execute(
            "SELECT a.id, a.name, a.content, a.refs FROM artifacts a "
            "JOIN runs r ON a.run_id = r.id "
            "WHERE a.id=? AND r.owner=? AND r.user_id=?",
            (artifact_id, app["id"], app["user_id"])).fetchall()
        require(rows, "NOT_FOUND", "artifact not found")
        row = rows[0]
        require(self.platform.refs_valid(app, json.loads(row["refs"])),
                "SOURCE_REVOKED", "artifact source invalidated")
        body = row["content"]
        return {"artifact_id": row["id"], "name": row["name"], "total_bytes": len(body),
                "offset": offset, "limit": limit, "content": body[offset:offset + limit]}
