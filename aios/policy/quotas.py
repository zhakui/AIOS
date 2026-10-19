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

# The ceiling an installation gets when its manifest does not name one. Deliberately not a
# cap in any practical sense: an 8 MiB state ceiling is reached by *accumulation*, not by
# one large write - a few hundred smoke runs fill it, after which every write fails
# regardless of its size, which is a cliff rather than a budget. The real bounds on a run are
# its own `model_calls`, `max_tokens` and `timeout_ms`; this is a runaway guard for the
# installation as a whole, so it is set where a runaway loop cannot reach it.
#
# An installation that wants a hard cap sets `resources.ai.state_bytes` in its manifest.
UNLIMITED_STATE_BYTES = 1 << 40


def state_bytes(store, app):
    """Bytes this installation has stored, and the ceiling it is held to."""
    used = repos.state_bytes(store, app["id"])
    limit = app["manifest"]["resources"].get("ai", {}).get("state_bytes", UNLIMITED_STATE_BYTES)
    return used, limit


def state_budget(store, app, growth):
    """Refuse a write that would take this installation's stored state past its ceiling."""
    if growth <= 0:
        return
    used, limit = state_bytes(store, app)
    require(used + growth <= limit, "QUOTA_EXCEEDED", "AI platform state byte budget exhausted",
            {"used": used, "limit": limit, "growth": growth,
             "remaining": max(0, limit - used)})
