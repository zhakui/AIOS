"""Hooks: declared callbacks for auditing and telemetry.

A hook is named, resolved by the platform from the extension root, and called with a
*redacted* payload. It receives no credential material, so it can observe but can never
act as the application - which is why redaction is enforced here rather than trusted to
extension authors.
"""
from ..infra.errors import AiosError, require, text

# Fields never handed to a hook: anything that could authenticate or re-derive
# authority. Enforced by redact() and asserted by tests.
REDACTED_FIELDS = ("token_hash", "grants", "manifest", "authority", "credential_hash",
                   "admin_hash", "api_key", "credential")


def redact(payload):
    """Strip anything that could authenticate or re-derive authority."""
    if not isinstance(payload, dict):
        return payload
    return {k: v for k, v in payload.items() if k not in REDACTED_FIELDS}


class Hooks:
    """Declared callbacks for auditing and telemetry.

    A hook is named, resolved by the platform (extension root), and called with a
    redacted payload. It receives no credential material, so it can observe but can
    never act as the application.
    """

    MAX_HOOKS = 4

    def __init__(self, resolve):
        self._resolve = resolve

    @staticmethod
    def validate(declared):
        if declared is None:
            return []
        require(isinstance(declared, list) and len(declared) <= Hooks.MAX_HOOKS, "INVALID_ARGUMENT",
                "hooks must be a list of at most %d entries" % Hooks.MAX_HOOKS)
        seen = []
        for name in declared:
            identifier = text(name, "hook", 64)
            require(identifier not in seen, "INVALID_ARGUMENT", "duplicate hook: " + identifier)
            seen.append(identifier)
        return list(declared)

    def fire(self, declared, stage, payload):
        """Invoke each declared hook; a failing hook fails the run (fail-closed)."""
        for name in declared or []:
            handler = self._resolve(name)
            require(handler is not None, "HOOK_UNAVAILABLE", "hook is not available: " + name)
            try:
                handler(stage, redact(payload))
            except AiosError:
                raise
            except Exception as error:
                raise AiosError("HOOK_FAILED",
                                "hook %s failed: %s" % (name, type(error).__name__)) from error
        return payload