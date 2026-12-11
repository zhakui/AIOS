"""Approvals: a durable gate that suspends a run until a named role decides.

"who approved this action" is the question a framework does not answer and an in-car
platform has to. The decision records the approver's installation id, so the answer
survives credential rotation.

`approver` is always supplied by the caller from the authenticated context and never read
from request parameters - a decision that took its identity from the request would be
self-attributable. Statements live in `infra.database.repos`.
"""
import hashlib
import json

from ..infra.database import repos
from ..infra.database.store import encode
from ..infra.errors import require


class Approvals:
    """Durable approval gates: suspend a run until an authorised role decides."""

    def __init__(self, store):
        self.store = store

    @staticmethod
    def subject_of(method, arguments):
        """Stable gate identity for one approval-worthy action."""
        return "%s:%s" % (method, json.dumps(arguments, sort_keys=True, ensure_ascii=False,
                                             default=str)[:200])

    def request(self, run, subject, reason, payload=None):
        """Open a gate. Idempotent per (run_id, subject) so a resumed loop cannot stack gates.

        The id hashes the whole subject. Prefixing with the method name alone gave every
        gate of one run the same primary key, so a replanned plan gate or a retried step
        gate collided with the first one - and pending-only dedupe made the collision
        reachable even for a repeated identical request.
        """
        existing = repos.approval_for(self.store, run["id"], subject)
        if existing is not None:
            return self._view(existing)
        approval_id = "appr." + run["id"] + "." + hashlib.sha256(
            subject.encode("utf-8")).hexdigest()[:24]
        repos.insert_approval(self.store, approval_id, run["id"], run["root_id"], run["owner"],
                              subject, reason, encode(payload or {}), repos.now())
        return self.get(approval_id)

    def pending(self, run_id):
        return [self._view(row) for row in repos.pending_approvals(self.store, run_id)]

    def get(self, approval_id):
        row = repos.approval_by_id(self.store, approval_id)
        return self._view(row) if row is not None else None

    def decide(self, approver, approval_id, decision, note=None):
        """Record a decision.

        ``approver`` carries the identity of the credential that authenticated the
        decision plus its role. It is supplied by the caller from the authenticated
        context, never taken from request parameters, so a decision stays attributable
        even after the credential is rotated.
        """
        require(decision in ("approved", "rejected"), "INVALID_ARGUMENT",
                "decision must be approved or rejected")
        row = repos.approval_by_id(self.store, approval_id)
        require(row is not None, "NOT_FOUND", "approval not found")
        require(row["state"] == "pending", "INVALID_STATE", "approval already decided")
        repos.record_decision(self.store, approval_id, decision, encode(approver["id"]),
                              encode(approver.get("role", "")), note, repos.now())
        return self.get(approval_id)

    def rejected(self, run_id):
        return repos.has_rejection(self.store, run_id)

    @staticmethod
    def _view(row):
        return {"approval_id": row["id"], "run_id": row["run_id"], "owner": row["owner"],
                "subject": row["subject"], "reason": row["reason"],
                "payload": json.loads(row["payload"]), "state": row["state"],
                "requested": row["requested"],
                "decided_by": json.loads(row["decided_by"]) if row["decided_by"] else None,
                "decided_role": json.loads(row["decided_role"]) if row["decided_role"] else None,
                "decision": row["decision"], "note": row["note"], "decided": row["decided"]}