"""Data access for the tables the policy layer reasons about.

`infra` owns the physical schema, so it also owns the statements. `policy/` holds the
rules; this module holds the queries. Keeping them apart is what lets the rule layer stay
a pure function of its inputs - and `tests/test_layering.py` asserts the split by
refusing any `store.db.execute` under `policy/`.

Nothing here decides anything. Every function takes and returns plain rows or values so
the caller can apply its own permission and validation rules on top.
"""
import time

# Every table whose stored bytes count against an application's state budget, with the
# column that identifies the owning installation. One list, because a new table added
# here and forgotten in the budget is a silent quota hole.
STATE_TABLES = (
    ("runs", "owner", ("request", "checkpoint", "result", "refs")),
    ("artifacts", "owner", ("content", "refs")),
    ("memories", "owner", ("content", "metadata", "provenance")),
    ("platform_assets", "owner", ("definition",)),
    ("media_blobs", "owner", ("content",)),
    ("sessions", "app_id", ("messages",)),
    ("tasks", "app_id", ("result",)),
    ("run_events", "owner", ("data",)),
    ("events", "app_id", ("data",)),
)


# ---- platform assets -------------------------------------------------------

def find_asset(store, owner, user_id, kind, name, version):
    return store.db.execute(
        "SELECT * FROM platform_assets WHERE owner=? AND user_id=? AND kind=? AND name=? AND version=?",
        (owner, user_id, kind, name, version)).fetchone()


def asset_by_id(store, asset_id, kind):
    return store.db.execute("SELECT * FROM platform_assets WHERE id=? AND kind=?",
                            (asset_id, kind)).fetchone()


def assets_of_kind(store, kind):
    return store.db.execute(
        "SELECT * FROM platform_assets WHERE kind=? AND revoked=0 ORDER BY name,version",
        (kind,)).fetchall()


def asset_count(store, owner):
    return store.db.execute("SELECT COUNT(*) FROM platform_assets WHERE owner=?", (owner,)).fetchone()[0]


def insert_asset(store, asset_id, owner, user_id, kind, name, version, fingerprint, definition, now):
    store.db.execute(
        "INSERT INTO platform_assets VALUES(?,?,?,?,?,?,?,?,?,0,?)",
        (asset_id, owner, user_id, kind, name, version, fingerprint, definition, "[]", now))


def set_asset_acl(store, asset_id, acl):
    store.db.execute("UPDATE platform_assets SET acl=? WHERE id=?", (acl, asset_id))


def revoke_asset(store, asset_id):
    store.db.execute("UPDATE platform_assets SET revoked=1 WHERE id=?", (asset_id,))


# ---- installations ---------------------------------------------------------

def user_of_installation(store, installation_id):
    return store.db.execute("SELECT user_id FROM apps WHERE id=?", (installation_id,)).fetchone()


# ---- state budget ----------------------------------------------------------

def state_bytes(store, owner):
    """Total stored bytes across every state table this installation owns."""
    used = 0
    for table, owner_column, columns in STATE_TABLES:
        expression = "+".join(f"COALESCE(LENGTH(CAST({column} AS BLOB)),0)" for column in columns)
        used += store.db.execute(
            f"SELECT COALESCE(SUM({expression}),0) FROM {table} WHERE {owner_column}=?", (owner,)).fetchone()[0]
    return used


# ---- approvals -------------------------------------------------------------

def approval_for(store, run_id, subject):
    """The gate for one (run, subject), whatever its decision.

    Pending-only lookup looked right until a loop could ask for the same subject twice:
    after the first gate was approved, the second request inserted a row with the same
    primary key. The subject already carries revision/step/attempt, so an existing row is
    the same gate - a decision does not make it a different question.
    """
    return store.db.execute(
        "SELECT * FROM approvals WHERE run_id=? AND subject=?",
        (run_id, subject)).fetchone()


def insert_approval(store, approval_id, run_id, root_id, owner, subject, reason, payload, now):
    store.db.execute(
        "INSERT INTO approvals VALUES(?,?,?,?,?,?,?,'pending',?,NULL,NULL,NULL,NULL,NULL)",
        (approval_id, run_id, root_id, owner, subject, reason, payload, now))


def approval_by_id(store, approval_id):
    return store.db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()


def pending_approvals(store, run_id):
    return store.db.execute(
        "SELECT * FROM approvals WHERE run_id=? AND state='pending' ORDER BY requested", (run_id,)).fetchall()


def record_decision(store, approval_id, decision, approver_id, approver_role, note, now):
    store.db.execute(
        "UPDATE approvals SET state=?,decided_by=?,decided_role=?,decision=?,note=?,decided=? WHERE id=?",
        (decision, approver_id, approver_role, decision, note, now, approval_id))


def has_rejection(store, run_id):
    return bool(store.db.execute(
        "SELECT COUNT(*) FROM approvals WHERE run_id=? AND state='rejected'", (run_id,)).fetchone()[0])


def now():
    return time.time()