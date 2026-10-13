"""Who may hand a row to another installation, and refused cross-account sharing.

Same user, not same role: sharing is how one application of a person lets another of that
person's applications see a row. It must never cross an account boundary, and this is the
one place that boundary is drawn - so this is the one place to read to know what any shared
row implies.
"""
from ..infra.database import repos
from ..infra.errors import require

MAX_READERS = 32


def sharing(store, app, values):
    """Normalise a reader list, requiring every reader to be the same user's install."""
    require(isinstance(values, list) and len(values) <= MAX_READERS
            and all(isinstance(v, str) for v in values),
            "INVALID_ARGUMENT", "readers must be installation IDs")
    for value in values:
        row = repos.user_of_installation(store, value)
        require(row is not None and row[0] == app["user_id"], "PERMISSION_DENIED",
                "sharing requires an installation of the same user")
    return sorted(set(values))
