"""Authorization: the two questions every layer asks.

Who is calling, and may they? `permit` answers the second from an identity that was
already resolved from a credential - it never sees a token or a request, because identity
has to be settled upstream or every layer would be a second authentication path.

`readable` is the ACL predicate: system-owned rows are readable by everyone, and an
installation's own rows are readable by that installation and whoever it shared with.

Both are pure. The queries they need live in `infra.database.repos`.
"""
import hashlib
import json
import uuid

from ..infra.errors import require


def uid():
    return uuid.uuid4().hex


def digest(value):
    """Content address of a definition. Canonical JSON, so key order is not a change."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def permit(app, *permissions):
    require(set(permissions) <= set(app["grants"]), "PERMISSION_DENIED",
            "missing permissions: " + ",".join(sorted(set(permissions) - set(app["grants"]))))


def readable(row, app):
    return row is not None and (row["owner"] == "system" or (row["user_id"] == app["user_id"] and
           (row["owner"] == app["id"] or app["id"] in json.loads(row["acl"]))))