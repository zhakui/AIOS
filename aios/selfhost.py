"""Self-hosting: the platform ingests its own governance documents (DDS-054).

The contracts and requirements that bind this codebase are prose in `contracts/` and
`docs/requirements/`. A platform aspiring to be AI-native should eat its own rules: this
module pushes those documents into an `aios-governance` knowledge collection held by a
dedicated governance installation, so "what does the contract say about X" is a
`knowledge.retrieve` away - the same retrieval path, quotas and audit as any application.
The dispatcher deliberately refuses knowledge calls on the administrator credential; the
governance tenant is an installation, which is exactly the point.

Idempotency is per (path, content sha256): an unchanged document is not re-ingested.
"""
import hashlib
import json
import time
from pathlib import Path

from aios.infra.errors import AiosError

COLLECTION = "aios-governance"
GOVERNANCE_APP = "aios.governance"
# Governance sources, relative to the repository root. A directory that is missing on a
# deployment (an installed wheel, say) is skipped with a report, not an error.
SOURCES = (("contracts", "*.md"), ("docs/requirements", "*.md"))

MANIFEST = {
    "app": {"id": GOVERNANCE_APP, "version": "1.0.0", "api_version": "1"},
    "runtime": {"type": "agent", "entrypoint": "selfhost.py"},
    # ai.embed/ai.generate: the ingest/indexing pipeline consumes them on the tenant's
    # budget - the platform audits its own governance reads like any other tenant.
    "permissions": ["knowledge.write", "knowledge.read", "rag.read", "ai.embed", "ai.generate"],
    "resources": {"storage_quota_bytes": 16777216},
    "lifecycle": {"background_allowed": True},
}


def governance_token(core, admin_token):
    """The governance installation's credential, installing it if absent."""
    installation = core.store.installation(GOVERNANCE_APP, "driver")
    if installation is None:
        result = core.dispatch(admin_token, "admin.apps.install",
                               {"manifest": MANIFEST, "grants": MANIFEST["permissions"],
                                "user_id": "driver"})
        core.dispatch(result["token"], "app.transition", {"state": "foreground"})
        core.dispatch(result["token"], "app.transition", {"state": "background"})
        return result["token"]
    row = core.store.db.execute("SELECT token_hash FROM apps WHERE id=?", (installation,)).fetchone()
    if row is None:
        raise AiosError("INVALID_STATE", "governance installation missing")
    return None  # an installation that exists needs no reinstall; caller reuses its token


def selfhost(core, admin_token, token=None, root=None):
    """Ingest governance documents. Returns a per-file report and the collection id.

    `token` is the governance installation's credential; the first call installs the
    tenant and returns its token in the report (`token`) for the caller to persist.
    """
    root = Path(root) if root else _repo_root()
    token = token if token is not None else governance_token(core, admin_token)
    dispatch = core.dispatch
    collection = next((c for c in dispatch(token, "knowledge.collection.list", {})
                       if c["name"] == COLLECTION), None)
    collection_id = collection["id"] if collection else \
        dispatch(token, "knowledge.collection.create", {"name": COLLECTION})["id"]
    # One read of the existing documents (name -> metadata): the skip decision needs no
    # per-file RPC, and `documents` is uniquely keyed by (collection, name).
    existing = {}
    for row in core.store.db.execute(
            "SELECT name,metadata FROM documents WHERE collection_id=?", (collection_id,)).fetchall():
        existing[row["name"]] = json.loads(row["metadata"]) if row["metadata"] else {}
    report = {"collection_id": collection_id, "token": token,
              "ingested": [], "unchanged": [], "missing": []}
    for directory, pattern in SOURCES:
        folder = root / directory
        if not folder.is_dir():
            report["missing"].append(directory)
            continue
        for path in sorted(folder.glob(pattern)):
            relative = f"{directory}/{path.name}"
            content = path.read_text(encoding="utf-8", errors="replace")
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            # The document name is the repo-relative path, so an edited file replaces its
            # old revision; the digest rides in metadata for the skip decision, and the
            # idempotency key is derived from the content so a retry cannot double-commit.
            name = relative[:256]
            if existing.get(name, {}).get("sha256") == digest:
                report["unchanged"].append(relative)
                continue
            submitted = dispatch(token, "knowledge.ingest", {
                "collection_id": collection_id, "name": name,
                "content": content, "format": "markdown",
                "idempotency_key": f"selfhost-{relative}-{digest[:16]}",
                "metadata": {"sha256": digest, "path": relative}})
            # Ingest is a run, not a function call: the document is not committed until
            # the run's terminal step, so the report waits it out (the scheduler ticks
            # itself; a host that drives ticks manually still gets correct results on
            # the next beat).
            result = _await_run(dispatch, token, submitted["id"])
            report["ingested"].append({"path": relative, "document_id": result["document_id"],
                                       "revision": result["revision"], "chunks": result["chunks"]})
    return report


def _await_run(dispatch, token, run_id, timeout=60.0):
    """Poll a run to terminal and return its result. Fails loudly on error."""
    give_up = time.monotonic() + timeout
    while True:
        row = dispatch(token, "run.get", {"run_id": run_id})
        if row["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
            if row["state"] != "succeeded":
                raise AiosError("INVALID_STATE", f"governance ingest {row['state']}: "
                                f"{row.get('error')}")
            result = row.get("result")
            if isinstance(result, str):
                result = json.loads(result)
            return result
        if time.monotonic() >= give_up:
            raise AiosError("DEADLINE_EXCEEDED", f"governance ingest did not settle: {run_id}")
        time.sleep(0.05)


def governance_retrieve(core, token, query):
    """One grounded retrieval over the governance collection, for the CLI to call."""
    collection = next((c for c in core.dispatch(token, "knowledge.collection.list", {})
                       if c["name"] == COLLECTION), None)
    if collection is None:
        raise AiosError("NOT_FOUND", "no governance collection; run `aios selfhost` first")
    submitted = core.dispatch(token, "knowledge.retrieve",
                              {"collection_ids": [collection["id"]], "query": query,
                               "idempotency_key": f"governance-{hashlib.sha256(query.encode()).hexdigest()[:16]}"})
    return _await_run(core.dispatch, token, submitted["id"])


def _repo_root():
    """The repository this module was shipped from, if it still looks like one."""
    here = Path(__file__).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / "contracts").is_dir() and (candidate / "docs" / "requirements").is_dir():
            return candidate
    raise AiosError("NOT_FOUND", "no governance sources found; run from a repository checkout")
