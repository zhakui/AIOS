"""Skill registry: built-in catalog, extension-loaded skills and application assets."""
import time

from ...infra.errors import require, text
from ...policy import digest, permit, schema_check, schema_validate
from ..tools.registry import RPC
from .definitions import skill as validate_skill


class Skills:
    def __init__(self, platform):
        self.platform = platform
        self.core = platform.core
        self.store = platform.store
        self.assets = platform.assets
        self.builtins = {}

    def validate(self, definition):
        validate_skill(definition)
        schema_check(definition.get("input_schema", {}))
        return definition

    def load(self, name, version, definition, source="builtin"):
        """Register a system-owned Skill (built-in catalog or extension module)."""
        self.validate(definition)
        skill_id = "skill." + name
        self.builtins[skill_id] = {
            "id": skill_id, "owner": "system", "kind": "skill", "name": name, "version": version,
            "digest": digest(definition), "definition": definition, "acl": [], "revoked": 0,
            "created": time.time(), "source": source,
        }
        return self.builtins[skill_id]

    def get(self, app, skill_id):
        text(skill_id, "skill_id", 128)
        if skill_id in self.builtins:
            require(not self.builtins[skill_id]["revoked"], "NOT_FOUND", "skill revoked")
            return self.builtins[skill_id]
        return self.assets.get(app, "skill", skill_id)

    def list(self, app):
        permit(app, "skill.read")
        return list(self.builtins.values()) + self.assets.list(app, "skill")

    def catalog(self, app):
        """Built-in skills the caller is actually authorized to run."""
        permit(app, "skill.read")
        return [s for s in self.builtins.values() if set(self.permissions(s["definition"])) <= set(app["grants"])]

    @staticmethod
    def permissions(definition):
        """Permissions a Skill needs, derived from the tools its DAG invokes."""
        if "workflow" not in definition:
            return ["agent.run"]
        found = {"skill.run", "workflow.execute", "tool.invoke"}
        for node in definition["workflow"].get("nodes", []):
            if node.get("kind") != "tool":
                continue
            tool_id = str(node.get("params", {}).get("tool_id", ""))
            method = tool_id.removeprefix("builtin.")
            if method in RPC:
                found.update(RPC[method][0])
        return sorted(found)

    def prepare(self, app, skill_id, payload):
        """Resolve a Skill and gate permissions, provenance and input schema."""
        permit(app, "skill.run")
        skill = self.get(app, skill_id)
        definition = skill["definition"]
        permit(app, *self.permissions(definition))
        require(isinstance(payload, dict), "INVALID_ARGUMENT", "skill input must be an object")
        schema_validate(payload, definition.get("input_schema", {}))
        return skill, definition, payload
