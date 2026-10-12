"""Domain services: the platform bus, network proxy, extension host and run executors.

Service classes are resolved lazily: ``platform`` pulls in the agent, rag, skills
and tool packages, so eager re-exports here would make import order significant
and break ``import aios.<package>`` on its own.

Cross-cutting rules (permissions, digests, schemas, quotas, assets) come from
``aios.platform``, which sits below the domain packages rather than inside them,
so that ``agent`` and ``services`` never have to depend on each other.

The HTTP server and SDK facades deliberately live in ``aios.interface`` instead:
they are protocol adapters over the platform, not domain services.
"""
import importlib

from ..policy import (Assets, digest, permit, readable, schema_check, schema_validate,
                        sharing, state_budget, uid)

_LAZY = {
    "Platform": "platform",
    "Network": "network",
    "Extensions": "extensions",
}


def __getattr__(name):
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module("." + module, __name__), name)


def __dir__():
    return sorted(set(globals()) | set(_LAZY))


__all__ = ["Network", "Platform", "Extensions", "Assets", "digest", "permit", "readable",
           "schema_check", "schema_validate", "sharing", "state_budget", "uid"]
