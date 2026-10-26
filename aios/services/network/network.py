"""Asynchronous service-scoped GET proxy with persistent daily payload budgets."""
import datetime
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

from ...infra.errors import AiosError, require, text, integer
from ...infra.database.store import encode
from ...infra.egress import open_request

# How long a queued transfer may wait before it is abandoned. Without this an offline
# vehicle accumulates `queued` rows forever: nothing retries them, nothing expires them,
# and the app only learns about it when the 100-row history cap starts rejecting new work.
QUEUE_TTL_S = 900
# Usage rows are one per app/user/day; keep a short tail for trend/debugging, then drop.
USAGE_RETENTION_PERIODS = 7
SUBMIT_FIELDS = {"service", "path", "timeout_ms"}


class Network:
    def __init__(self, store, resolve_app):
        self.store = store
        self.resolve_app = resolve_app
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="aios-network")
        self.active = {}
        # Two tickers can exist: the Core scheduler and `submit`'s immediate start.
        # Without this lock both read the same queued row, both reserve its response
        # budget, and both submit the same transfer. The second reservation is never
        # refunded because `active` holds only one entry per id.
        self._tick_lock = threading.Lock()
        self.online = True
        row = store.db.execute("SELECT value FROM meta WHERE key='network.services'").fetchone()
        self.services = json.loads(row[0]) if row else {}
        store.db.execute("CREATE TABLE IF NOT EXISTS network_requests(id TEXT PRIMARY KEY,request TEXT NOT NULL)")

    def configure(self, name, config):
        text(name, "service", 64)
        require(isinstance(config, dict) and set(config) <= {"base_url", "credential_env", "path_hint"},
                "INVALID_ARGUMENT", "invalid service config")
        url = urllib.parse.urlsplit(text(config.get("base_url"), "base_url", 2048))
        require(url.scheme in ("https", "http") and url.hostname and not url.username and not url.password and
                not url.query and not url.fragment, "INVALID_ARGUMENT", "invalid base URL")
        if config.get("credential_env"):
            text(config["credential_env"], "credential_env", 128)
        if config.get("path_hint"):
            # A human-readable example of the path shape this service expects. Agents cannot
            # infer it from the host name, and guessing it is the single most common cause of
            # a 404, so the platform hands the hint to them via builtin.network.status.
            text(config["path_hint"], "path_hint", 256)
        self.services[name] = config
        self.store.db.execute("INSERT OR REPLACE INTO meta VALUES('network.services',?)", (encode(self.services),))
        return {"service": name, "configured": True}

    def service_hints(self, app):
        """Path convention per service this app may use.

        Kept separate from `status` because the agent loop reads it directly to seed the
        model's context: a model told to build a path it cannot see will guess, and a
        guessed path is the most common cause of a 404.
        """
        policy = app["manifest"]["resources"].get("network", {})
        allowed = [s for s in policy.get("services", []) if s in self.services]
        return {s: self.services[s].get("path_hint") or
                "no path hint configured; check this service's own API documentation"
                for s in allowed}

    def status(self, app):
        policy = app["manifest"]["resources"].get("network", {})
        now = datetime.datetime.now(datetime.timezone.utc)
        period = now.date().isoformat()
        row = self.store.db.execute("SELECT bytes,requests,failed FROM network_usage WHERE app_id=? AND user_id=? AND period=?",
                                    (app["id"], app["user_id"], period)).fetchone()
        allowed = [s for s in policy.get("services", []) if s in self.services]
        budget = policy.get("budget_bytes", 1048576)
        used = row["bytes"] if row else 0
        requests = row["requests"] if row else 0
        max_requests = policy.get("max_requests", 1000)
        return {"online": self.online, "services": allowed,
                # Per-service path conventions, so a model never has to guess the query shape.
                "service_hints": self.service_hints(app),
                "period": period, "budget_bytes": budget,
                "used_or_reserved_bytes": used,
                "remaining_bytes": max(0, budget - used),
                # A payload budget alone does not bound cost: an app can issue a million
                # one-byte requests. Requests are counted at dispatch and never refunded,
                # because a call that reached the service did happen.
                "max_requests": max_requests,
                "used_requests": requests,
                # None means "not bounded by request count"; 0 would read as "none left".
                "remaining_requests": None if max_requests == 0 else max(0, max_requests - requests),
                "failed_requests": row["failed"] if row else 0,
                # When the tally rolls over, so an exhausted agent can say so in words.
                "resets_at": (now + datetime.timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0).isoformat(),
                "accounting": "response-payload+dispatch-count"}

    def reset_usage(self, app):
        """Clear the current period's tally. Clears usage only; the manifest budget is
        still the ceiling, so this cannot grant an application more than it asked for."""
        period = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        self.store.db.execute("DELETE FROM network_usage WHERE app_id=? AND user_id=? AND period=?",
                              (app["id"], app["user_id"], period))
        return {"period": period, "used_or_reserved_bytes": 0}

    def submit(self, app, params):
        # Closed parameter set: this proxy is GET-only. Silently dropping an unknown field
        # would let a caller believe it sent a body or a method while the platform issued a
        # plain GET, which for a write-shaped request is a silent semantic downgrade.
        require(set(params) <= SUBMIT_FIELDS, "UNSUPPORTED_FIELD",
                "unsupported network.request fields: " + ",".join(sorted(set(params) - SUBMIT_FIELDS)))
        service = text(params.get("service"), "service", 64)
        policy = app["manifest"]["resources"].get("network", {})
        require(service in policy.get("services", []), "PERMISSION_DENIED", "network service not declared")
        require(service in self.services, "NOT_FOUND", "network service not configured")
        path = text(params.get("path", "/"), "path", 2048)
        decoded = path
        for _ in range(3):
            decoded = urllib.parse.unquote(decoded)
        parts = urllib.parse.urlsplit(decoded)
        require(not parts.scheme and not parts.netloc and not parts.fragment and "\\" not in decoded and
                ".." not in parts.path.split("/") and not any(ord(c) < 32 for c in decoded),
                "INVALID_ARGUMENT", "path must remain inside configured service")
        count = self.store.db.execute("SELECT COUNT(*) FROM transfers WHERE app_id=?", (app["id"],)).fetchone()[0]
        require(count < 100, "QUOTA_EXCEEDED", "transfer history full; forget terminal transfers")
        request_id = uuid.uuid4().hex
        request = {"service": service, "path": path, "credential_hash": app["token_hash"],
                   "timeout_ms": integer(params.get("timeout_ms", 10000), "timeout_ms", 100, 30000)}
        self.store.db.execute("INSERT INTO transfers(id,app_id,user_id,state,response,error,created,attempts,expires_at) "
                              "VALUES(?,?,?,?,?,?,?,0,?)",
                              (request_id, app["id"], app["user_id"], "queued", None, None,
                               time.time(), time.time() + QUEUE_TTL_S))
        self.store.db.execute("INSERT INTO network_requests VALUES(?,?)", (request_id, encode(request)))
        self.tick()
        return self.get(app, request_id)

    def get(self, app, request_id):
        text(request_id, "request_id", 128)
        row = self.store.db.execute("SELECT * FROM transfers WHERE id=? AND app_id=? AND user_id=?",
                                    (request_id, app["id"], app["user_id"])).fetchone()
        require(row is not None, "NOT_FOUND", "transfer not found")
        return {"id": row["id"], "state": row["state"], "response": json.loads(row["response"]) if row["response"] else None,
                "error": json.loads(row["error"]) if row["error"] else None}

    def cancel(self, app, request_id):
        self.get(app, request_id)
        self.store.db.execute("UPDATE transfers SET state='cancelled' WHERE id=? AND state IN ('queued','running')", (request_id,))
        return self.get(app, request_id)

    def cancel_app(self, app_id):
        self.store.db.execute("UPDATE transfers SET state='cancelled' WHERE app_id=? AND state IN ('queued','running')", (app_id,))

    def forget(self, app, request_id):
        require(self.get(app, request_id)["state"] not in ("queued", "running") and request_id not in self.active,
                "INVALID_STATE", "transfer still active")
        self.store.db.execute("DELETE FROM transfers WHERE id=?", (request_id,))
        self.store.db.execute("DELETE FROM network_requests WHERE id=?", (request_id,))
        return {"forgotten": True}

    def _expire_queue(self):
        """Abandon queued work that can never be delivered.

        A queued transfer survives an offline period, an app that never comes back, and a
        revoked grant. Left alone it sits in `queued` forever and silently consumes the
        100-row history cap, so the app's *next* legitimate request is what finally fails.
        Expiring it moves the failure to the transfer that actually deserved it.
        """
        now = time.time()
        self.store.db.execute(
            "UPDATE transfers SET state='failed',error=? WHERE state='queued' AND expires_at>0 AND expires_at<?",
            (encode({"code": "DEADLINE_EXCEEDED",
                     "message": "queued request expired before the network was available or its owner returned"}), now))

    def _collect_usage(self):
        """Drop usage rows outside the retention window. One row per app/user/day otherwise
        accumulates for the lifetime of the installation."""
        cutoff = (datetime.datetime.now(datetime.timezone.utc).date()
                  - datetime.timedelta(days=USAGE_RETENTION_PERIODS)).isoformat()
        self.store.db.execute("DELETE FROM network_usage WHERE period<?", (cutoff,))

    def tick(self):
        with self._tick_lock:
            self._tick_locked()

    def _tick_locked(self):
        self._expire_queue()
        self._collect_usage()
        for request_id, info in list(self.active.items()):
            if time.monotonic() >= info["deadline"]:
                self.store.db.execute("UPDATE transfers SET state='timed_out',error=? WHERE id=? AND state='running'",
                                      (encode({"code": "DEADLINE_EXCEEDED"}), request_id))
        if not self.online:
            return
        rows = self.store.db.execute("SELECT t.*,r.request FROM transfers t JOIN network_requests r ON t.id=r.id WHERE t.state='queued' ORDER BY t.created").fetchall()
        # The applications that already have a transfer in flight, as a set.
        #
        # The test was a list comprehension rebuilt for every queued row, so the pass
        # cost O(rows * active) list constructions. `active` holds at most two
        # transfers, so the answer was the same - but the *question* was asked once per
        # queued row rather than once per pass.
        #
        # The set is *updated* as the pass admits work, because admitting a transfer
        # puts it in `active`. A set frozen at the start of the pass would let a
        # second request from the same application through in the same pass - so the
        # "one transfer per application at a time" rule was a rule about the state at
        # the start of the pass rather than about the state of the world.
        busy = {x["app_id"] for x in self.active.values()}
        for row in rows:
            if len(self.active) >= 2:
                break
            if row["app_id"] in busy:
                continue
            request = json.loads(row["request"])
            try:
                app = self.resolve_app(row["app_id"], row["user_id"])
                require(app["token_hash"] == request["credential_hash"] and "network.request" in app["grants"], "REVOKED", "network authority changed")
                policy = app["manifest"]["resources"].get("network", {})
                require(request["service"] in policy.get("services", []), "REVOKED", "service permission revoked")
                config = self.services[request["service"]]
                status = self.status(app)
                # Counted at dispatch, never refunded: the call reached the service.
                require(status["remaining_requests"] is None or status["remaining_requests"] > 0, "QUOTA_EXCEEDED",
                        "network request budget for %s exhausted (%d of %d requests used); resets at %s. "
                        "Raise network.max_requests in the manifest, or batch fewer calls"
                        % (status["period"], status["used_requests"],
                           status["max_requests"], status["resets_at"]))
                reserve = min(policy.get("max_response_bytes", 262144), status["budget_bytes"] - status["used_or_reserved_bytes"])
                require(reserve > 0, "QUOTA_EXCEEDED",
                        "network response budget for %s exhausted (%d of %d bytes used); resets at %s. "
                        "Raise network.budget_bytes in the manifest, or use a smaller response format"
                        % (status["period"], status["used_or_reserved_bytes"],
                           status["budget_bytes"], status["resets_at"]))
                # One statement so two concurrent ticks cannot both pass the checks above
                # against the same pre-read snapshot.
                self.store.db.execute(
                    "INSERT INTO network_usage(app_id,user_id,period,bytes,requests) VALUES(?,?,?,?,1) "
                    "ON CONFLICT(app_id,user_id,period) DO UPDATE SET bytes=bytes+excluded.bytes, "
                    "requests=requests+1",
                    (app["id"], app["user_id"], status["period"], reserve))
                self.active[row["id"]] = {"app_id": app["id"], "user_id": app["user_id"], "period": status["period"],
                                         "reserve": reserve, "deadline": time.monotonic() + request["timeout_ms"] / 1000}
                busy.add(app["id"])
                self.store.db.execute("UPDATE transfers SET state='running',attempts=attempts+1 WHERE id=?", (row["id"],))
                self.pool.submit(self._execute, row["id"], request, dict(config), reserve)
            except AiosError as error:
                if error.code == "INVALID_STATE":
                    continue  # Offline queued work waits until its owner runs again.
                self.store.db.execute("UPDATE transfers SET state='failed',error=? WHERE id=?", (encode(error.as_dict()), row["id"]))

    def _execute(self, request_id, params, config, limit):
        used = 0
        result = None
        failure = None
        outcome = "succeeded"
        try:
            with self.store.lock:
                row = self.store.db.execute("SELECT state FROM transfers WHERE id=?", (request_id,)).fetchone()
                if row is None or row[0] != "running":
                    outcome = "cancelled"
                    return
                deadline = self.active[request_id]["deadline"]
            # Percent-encode non-ASCII in the path: real services (geocoding, search)
            # accept UTF-8 escapes, while urllib rejects raw non-ASCII URLs. Existing
            # %XX escapes are preserved because '%' stays in the safe set.
            safe = "%:/?#[]@!$&'()*+,;=-._~"
            url = config["base_url"].rstrip("/") + "/" + urllib.parse.quote(params["path"].lstrip("/"), safe=safe)
            headers = {"Accept": "application/json"}
            if config.get("credential_env"):
                require(config["credential_env"] in os.environ, "CREDENTIAL_UNAVAILABLE", "service credential unavailable")
                headers["Authorization"] = "Bearer " + os.environ[config["credential_env"]]
            try:
                # Conservative accounting on partial I/O failures prevents refund-based bypass.
                used = limit
                response = open_request(urllib.request.Request(url, headers=headers), params["timeout_ms"] / 1000)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                length = response.headers.get("Content-Length")
                require(length is None or (length.isdigit() and int(length) <= limit), "QUOTA_EXCEEDED",
                        "response of %s bytes exceeds the %d bytes still available from service '%s'; "
                        "use a smaller response (a compact format instead of full JSON) or raise "
                        "network.budget_bytes / max_response_bytes in the manifest"
                        % (length or "unknown", limit, params["service"]))
                chunks = []
                count = 0
                while count < limit:
                    require(time.monotonic() < deadline, "DEADLINE_EXCEEDED", "network request deadline exceeded")
                    chunk = response.read1(min(8192, limit - count))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    count += len(chunk)
                raw = b"".join(chunks)
                used = min(len(raw), limit)
                require(length is not None or len(raw) < limit, "QUOTA_EXCEEDED", "unknown-length response reached budget ceiling")
                require(200 <= response.status < 300, "NETWORK_ERROR",
                        f"service '{params['service']}' returned HTTP {response.status} for path "
                        f"'{params['path'][:120]}'")
                result = {"status": response.status, "body": raw.decode("utf-8"),
                          "content_type": response.headers.get("Content-Type", ""), "bytes": len(raw)}
        except Exception as error:
            failure = error.as_dict() if isinstance(error, AiosError) else {"code": "NETWORK_ERROR", "message": "service request failed"}
            outcome = "failed"
        finally:
            with self.store.lock:
                # `pop` with a default.
                #
                # The entry is normally there, and the refund below needs it. But a
                # cancel that lands between the worker starting and this line can
                # remove it, and a bare `pop` would raise `KeyError` from inside a
                # `finally` - which replaces the real failure (a timeout, a refused
                # request) with an unrelated one. A missing entry means the request
                # was already accounted for by whoever removed it.
                info = self.active.pop(request_id, None)
                if info is not None:
                    self.store.db.execute("UPDATE network_usage SET bytes=MAX(0,bytes-?) WHERE app_id=? AND user_id=? AND period=?",
                                          (info["reserve"] - used, info["app_id"], info["user_id"], info["period"]))
                    if outcome == "failed":
                        self.store.db.execute(
                            "UPDATE network_usage SET failed=failed+1 WHERE app_id=? AND user_id=? AND period=?",
                            (info["app_id"], info["user_id"], info["period"]))
                # The terminal transfer state is written *after* the reservation is
                # reconciled, in the same critical section. Setting it before the
                # refund let a caller observe "succeeded" while `network.status` still
                # included the reservation, so a drain loop could overdraw the budget.
                if outcome == "succeeded":
                    self.store.db.execute("UPDATE transfers SET state='succeeded',response=? WHERE id=? AND state='running'",
                                          (encode(result), request_id))
                elif outcome == "failed":
                    self.store.db.execute("UPDATE transfers SET state='failed',error=? WHERE id=? AND state='running'",
                                          (encode(failure), request_id))
                if info is not None and self.store.db.execute(
                        "SELECT 1 FROM transfers WHERE id=?", (request_id,)).fetchone():
                    self.store.event("network.finished", {"request_id": request_id, "outcome": outcome},
                                     info["app_id"], info["user_id"])
                # A missing entry means the request was cancelled and accounted for
                # elsewhere: there is nothing left to refund and nothing left to
                # report against. It is not an error - and it is deliberately not a
                # `return`, because a `return` inside a `finally` swallows whatever
                # exception is on its way out.

    def close(self):
        with self.store.lock:
            self.store.db.execute("UPDATE transfers SET state='interrupted' WHERE state='running'")
        self.pool.shutdown(wait=True)
