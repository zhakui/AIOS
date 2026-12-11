"""Periodic schedules that submit runs on an interval.

A schedule is not an authority. It stores a *run kind plus request* and, at fire time,
resolves the owning installation from the store so the run is authorised by that
installation's **current** credential exactly as if the application had called
``run.submit`` itself. Two consequences follow, and both are deliberate:

* There is no stored credential and no stored grant set. Rotating an installation's
  token therefore changes what a schedule may do, because the run is built from the
  credential as it stands when the schedule fires (M8).
* A schedule cannot outlive the installation. If the application is uninstalled, its user
  is inactive, or it is neither foreground nor background, the schedule is *missed*, not
  silently executed under a stale authority.

``missed`` is counted rather than fire-and-forget so a platform that was down for an hour
does not stampede on restart: ``catch_up`` bounds how many overdue intervals one tick may
release.
"""
import json
import time

from ...infra.catalog import RUN_KIND_PERMISSIONS
from ...infra.errors import AiosError, integer, require, text
from ...policy import permit
from ...infra.database.store import encode

# Longest interval the platform will honour, and the shortest.
MIN_INTERVAL_S = 60.0
MAX_INTERVAL_S = 30 * 24 * 3600.0
# How many overdue intervals a single tick may release, so a restart cannot stampede.
MAX_CATCH_UP = 3
# Guard against an unprivileged application filling the scheduler with entries.
MAX_SCHEDULES_DEFAULT = 16


class Scheduler:
    def __init__(self, platform):
        self.platform = platform
        self.core = platform.core
        self.store = platform.core.store

    def _limit(self, app):
        return app["manifest"]["resources"].get("ai", {}).get("max_schedules", MAX_SCHEDULES_DEFAULT)

    def row(self, app, schedule_id):
        text(schedule_id, "schedule_id", 128)
        row = self.store.db.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
        require(row is not None and row["owner"] == app["id"] and row["user_id"] == app["user_id"],
                "NOT_FOUND", "schedule not found")
        return row

    @staticmethod
    def view(row):
        return {"schedule_id": row["id"], "kind": row["kind"], "request": json.loads(row["request"]),
                "interval_s": row["interval_s"], "next_at": row["next_at"], "state": row["state"],
                "last_run": row["last_run"], "fired": row["fired"], "missed": row["missed"],
                "created": row["created"], "revision": row["revision"]}

    def create(self, app, params):
        """Create a periodic schedule. The permission is the target run's own permission."""
        kind = text(params.get("kind"), "kind", 32)
        # Orchestration continues through a successor run that carries the predecessor's
        # spent budget, completed steps and bounded history - the successor then replans
        # the remaining work. A timer starts a new chain with none of that state, so
        # scheduling it would silently mean "a fresh orchestration every tick".
        require(kind != "orchestrator", "NOT_SUPPORTED",
                "orchestrator runs continue through a chain, not a schedule")
        require(kind in RUN_KIND_PERMISSIONS and RUN_KIND_PERMISSIONS[kind],
                "NOT_SUPPORTED", "a schedule needs a run kind with its own permission")
        # Authorisation happens here, with the caller's credential, at create time...
        permit(app, RUN_KIND_PERMISSIONS[kind])
        request = params.get("request", {})
        require(isinstance(request, dict) and len(encode(request).encode()) <= 65536,
                "INVALID_ARGUMENT", "invalid schedule request")
        # ...and again at fire time, because the target run re-checks it.
        require("idempotency_key" not in request, "INVALID_ARGUMENT",
                "a scheduled run gets its own idempotency key")
        interval = float(integer(params.get("interval_s", 3600), "interval_s",
                                 int(MIN_INTERVAL_S), int(MAX_INTERVAL_S)))
        active = self.store.db.execute(
            "SELECT COUNT(*) FROM schedules WHERE owner=? AND user_id=? AND state='active'",
            (app["id"], app["user_id"])).fetchone()[0]
        require(active < self._limit(app), "QUOTA_EXCEEDED", "schedule budget exhausted")
        schedule_id = "sched." + app["id"] + "." + str(int(time.time() * 1000)) + "." + str(active)
        now = time.time()
        start_at = params.get("start_at")
        next_at = float(start_at) if isinstance(start_at, (int, float)) else now + interval
        require(next_at >= now - 60, "INVALID_ARGUMENT", "start_at is in the past")
        self.store.db.execute(
            "INSERT INTO schedules VALUES(?,?,?,?,?,?,?,?,NULL,0,0,?,1)",
            (schedule_id, app["id"], app["user_id"], kind, encode(request), interval,
             next_at, "active", now))
        return self.view(self.row(app, schedule_id))

    def list(self, app, params):
        rows = self.store.db.execute(
            "SELECT * FROM schedules WHERE owner=? AND user_id=? ORDER BY created", (app["id"], app["user_id"])).fetchall()
        return [self.view(row) for row in rows]

    def get(self, app, params):
        return self.view(self.row(app, params.get("schedule_id")))

    def update(self, app, params):
        row = self.row(app, params.get("schedule_id"))
        changes = {}
        if "interval_s" in params:
            changes["interval_s"] = float(integer(params["interval_s"], "interval_s",
                                                   int(MIN_INTERVAL_S), int(MAX_INTERVAL_S)))
        if "request" in params:
            request = params["request"]
            require(isinstance(request, dict) and "idempotency_key" not in request,
                    "INVALID_ARGUMENT", "invalid schedule request")
            changes["request"] = encode(request)
        if "state" in params:
            require(params["state"] in ("active", "paused"), "INVALID_ARGUMENT", "unknown schedule state")
            changes["state"] = params["state"]
        if not changes:
            require(False, "INVALID_ARGUMENT", "nothing to update")
        # Narrowing the request must not escape the permission the schedule was created under.
        permit(app, RUN_KIND_PERMISSIONS[row["kind"]])
        changes["revision"] = row["revision"] + 1
        self.store.db.execute(
            "UPDATE schedules SET " + ",".join(k + "=?" for k in changes) + " WHERE id=?",
            (*changes.values(), row["id"]))
        return self.view(self.row(app, row["id"]))

    def delete(self, app, params):
        row = self.row(app, params.get("schedule_id"))
        permit(app, RUN_KIND_PERMISSIONS[row["kind"]])
        self.store.db.execute("DELETE FROM schedules WHERE id=?", (row["id"],))
        return {"deleted": True, "schedule_id": row["id"]}

    def uninstall(self, installation_id):
        self.store.db.execute("DELETE FROM schedules WHERE owner=?", (installation_id,))

    def tick(self):
        """Release due schedules. Called from the platform tick, under the store lock."""
        now = time.time()
        rows = self.store.db.execute(
            "SELECT * FROM schedules WHERE state='active' AND next_at<=? ORDER BY next_at LIMIT 32",
            (now,)).fetchall()
        for row in rows:
            self._fire(row, now)

    def _fire(self, row, now):
        overdue = max(1, int((now - row["next_at"]) / row["interval_s"]) + 1)
        # Bound the catch-up so a platform that was down does not stampede on restart.
        released = min(overdue, MAX_CATCH_UP)
        misses = overdue - released
        try:
            app = self.core._resolve_app(row["owner"], row["user_id"])
        except AiosError:
            return self._reschedule(row, now, misses + 1, fired=0)
        if app["state"] not in ("foreground", "background"):
            return self._reschedule(row, now, misses + 1, fired=0)
        fired = 0
        for index in range(released):
            # Each occurrence needs a *distinct* key, or the second firing would collide
            # with the first and silently replay instead of running. `fired` advances only
            # in _reschedule below, so a retry within one tick collapses onto the same keys
            # and stays idempotent across a crash.
            key = "%s:%d:%d" % (row["id"], row["revision"], row["fired"] + index)
            try:
                run = self.platform.runs.submit(
                    app, row["kind"],
                    {**json.loads(row["request"]), "idempotency_key": key})
            except AiosError as error:
                self.store.event("schedule.error", {"schedule_id": row["id"],
                                                    "code": error.code}, row["owner"], row["user_id"])
                self._reschedule(row, now, misses + 1, fired=fired)
                return
            self.store.db.execute("UPDATE schedules SET last_run=? WHERE id=?", (run["id"], row["id"]))
            fired += 1
        self._reschedule(row, now, misses, fired=fired)

    def _reschedule(self, row, now, misses, fired):
        missed = row["missed"] + misses
        self.store.db.execute(
            "UPDATE schedules SET next_at=?,fired=fired+?,missed=? WHERE id=?",
            (now + row["interval_s"], fired, missed, row["id"]))
        self.store.event("schedule.fired" if fired else "schedule.missed",
                         {"schedule_id": row["id"], "fired": fired, "missed": misses},
                         row["owner"], row["user_id"])
        return fired
