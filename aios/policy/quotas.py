"""Whether a write fits in the installation's stored-state budget.

Split from `sharing.py`, which used to live here because those were the only two things
`rules.py` kept doing with a store. One question per module is what lets a reader trust the
title.

The budget spans nine tables across every domain; the list lives in
`infra.database.repos.STATE_TABLES`, so a table added and forgotten is a quota hole a test
can point at rather than one that only shows up as a full disk.
"""
from ..infra.database import repos
from ..infra.errors import require

DEFAULT_STATE_BYTES = 8388608


def state_budget(store, app, growth):
    """Refuse a write that would take this installation's stored state past its ceiling."""
    if growth <= 0:
        return
    used = repos.state_bytes(store, app["id"])
    limit = app["manifest"]["resources"].get("ai", {}).get("state_bytes", DEFAULT_STATE_BYTES)
    require(used + growth <= limit, "QUOTA_EXCEEDED", "AI platform state byte budget exhausted")
