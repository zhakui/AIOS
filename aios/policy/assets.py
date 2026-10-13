"""The platform asset registry: agent, skill, workflow, team, dataset, tool.

One store for every registrable asset kind, because they all share the properties that
make an asset an asset - a name, an immutable version, a content digest, an owner and an
ACL. Version immutability is the load-bearing rule: re-registering the same
(name, version) with different content is refused, so an asset id always means one
definition and a run can pin it by digest.

`policy` because the rules (who may register, share, revoke, and how much state is left)
apply to every domain above it, and none of those domains may depend on each other for
them. The statements live in `infra.database.repos`.
"""
import json
import re

from ..infra.database import repos
from ..infra.database.store import encode
from ..infra.errors import require, text
from .auth import digest, permit, readable, uid
from .quotas import state_budget
from .sharing import sharing

ASSET_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]*")
SEMVER = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
MAX_VERSIONS_PER_INSTALLATION = 256
MAX_DEFINITION_BYTES = 65536


class Assets:
    def __init__(self, store):
        self.store = store

    def put(self, app, kind, params, validator):
        permit(app, kind + ".register")
        name = text(params.get("name"), "name", 100)
        require(ASSET_NAME.fullmatch(name), "INVALID_ARGUMENT", "invalid asset name")
        version = text(params.get("version", "1.0.0"), "version", 32)
        require(SEMVER.fullmatch(version), "INVALID_ARGUMENT", "semantic version required")
        definition = params.get("definition")
        require(isinstance(definition, dict) and len(encode(definition).encode()) <= MAX_DEFINITION_BYTES,
                "INVALID_ARGUMENT", "invalid asset definition")
        validator(definition)
        fingerprint = digest(definition)
        old = repos.find_asset(self.store, app["id"], app["user_id"], kind, name, version)
        if old:
            require(old["digest"] == fingerprint and not old["revoked"], "VERSION_CONFLICT",
                    "asset versions are immutable; publish a new version")
            return self.view(old)
        count = repos.asset_count(self.store, app["id"])
        require(count < MAX_VERSIONS_PER_INSTALLATION, "QUOTA_EXCEEDED", "asset version limit reached")
        state_budget(self.store, app, len(encode(definition).encode()))
        asset_id = uid()
        repos.insert_asset(self.store, asset_id, app["id"], app["user_id"], kind, name, version,
                           fingerprint, encode(definition), repos.now())
        return self.get(app, kind, asset_id)

    @staticmethod
    def view(row):
        return {k: json.loads(row[k]) if k in ("definition", "acl") else row[k]
                for k in ("id", "owner", "kind", "name", "version", "digest", "definition", "acl",
                          "revoked", "created")}

    def row(self, app, kind, asset_id):
        text(asset_id, "asset_id", 128)
        row = repos.asset_by_id(self.store, asset_id, kind)
        require(readable(row, app) and not row["revoked"], "NOT_FOUND", "asset unavailable")
        return row

    def get(self, app, kind, asset_id):
        return self.view(self.row(app, kind, asset_id))

    def list(self, app, kind):
        return [self.view(row) for row in repos.assets_of_kind(self.store, kind)
                if readable(row, app)]

    def share(self, app, kind, asset_id, readers):
        permit(app, kind + ".share")
        row = self.row(app, kind, asset_id)
        require(row["owner"] == app["id"], "PERMISSION_DENIED", "only the owner may share assets")
        repos.set_asset_acl(self.store, asset_id, encode(sharing(self.store, app, readers)))
        return self.get(app, kind, asset_id)

    def revoke(self, app, kind, asset_id):
        permit(app, kind + ".register")
        row = self.row(app, kind, asset_id)
        require(row["owner"] == app["id"], "PERMISSION_DENIED", "only the owner may revoke assets")
        repos.revoke_asset(self.store, asset_id)
        return {"revoked": True}