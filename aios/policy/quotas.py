"""Cross-installation sharing and the aggregate state budget.

Both are policy: sharing decides whether one installation may hand a row to another, and
the budget decides whether a write fits. Neither knows SQL - see `infra.database.repos`.
"""
from ..infra.database import repos
from ..infra.errors import require


def sharing(store, app, values):
    """Normalise a reader list, requiring every reader to be the same user's install.

    Same user, not same role: sharing is how one application of a person lets another of
    that person's applications see a row, and it must never cross an account boundary.
    """
    require(isinstance(values, list) and len(values) <= 32 and all(isinstance(v, str) for v in values),
            "INVALID_ARGUMENT", "readers must be installation IDs")
    for value in values:
        row = repos.user_of_installation(store, value)
        require(row is not None and row[0] == app["user_id"], "PERMISSION_DENIED",
                "sharing requires an installation of the same user")
    return sorted(set(values))


def state_budget(store, app, growth):
    """Refuse a write that would take this installation's stored state past its ceiling."""
    if growth <= 0:
        return
    used = repos.state_bytes(store, app["id"])
    limit = app["manifest"]["resources"].get("ai", {}).get("state_bytes", 8388608)
    require(used + growth <= limit, "QUOTA_EXCEEDED", "AI platform state byte budget exhausted")