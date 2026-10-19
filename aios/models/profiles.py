"""Model configuration by category: generation, embedding, rerank, vision.

A category owns an ordered list of profiles; the first configured entry is the
category default and the rest are fallbacks. Resolution always returns a
concrete profile name so the run harness can pin model identity, and a profile
that is not configured for the requested category is never silently substituted.
"""
from ..infra.errors import AiosError, require, text
from ..infra.database.store import encode
from .backends import backend_from_profile_config, storable_profile_config
from .naming import (CATEGORY_ALIASES, DEFAULT_CATEGORY, DEFAULT_MAX_TOKENS, PROFILE,
                     category_of)

__all__ = ["ModelProfiles", "category_of", "DEFAULT_CATEGORY", "CATEGORY_ALIASES"]


class ModelProfiles:
    """Category -> ordered profile list, backed by AIRuntime.backends."""

    # Re-exported on the class: these are consulted per resolution, and callers that
    # reason about profile resolution reach for them here.
    CATEGORY_ALIASES = CATEGORY_ALIASES

    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.categories = {}

    # ---- configuration -------------------------------------------------
    def register(self, name, backend, category=DEFAULT_CATEGORY, default=False, config=None):
        text(name, "profile", 128)
        require(PROFILE.match(name), "INVALID_ARGUMENT", "invalid model profile name")
        category = category_of(category)
        entry = self.categories.setdefault(category, {"default": name, "order": []})
        self.runtime.backends[name] = backend
        if name in entry["order"]:
            entry["order"].remove(name)
        entry["order"].insert(0, name) if default else entry["order"].append(name)
        if default or not entry["order"]:
            entry["default"] = name
        if config is not None:
            # Stripped on the way in, not on the way out: a caller could otherwise persist
            # a raw config from anywhere, and `persist()` is the last line of defence.
            self.runtime.profile_configs[name] = dict(storable_profile_config(config),
                                                      category=category,
                                                      default=entry["default"] == name)
        return self.view_one(name)

    def remove(self, name):
        text(name, "profile", 128)
        require(name in self.runtime.backends, "NOT_FOUND", "model profile not configured")
        del self.runtime.backends[name]
        self.runtime.profile_configs.pop(name, None)
        for entry in self.categories.values():
            if name in entry["order"]:
                entry["order"].remove(name)
                if entry["default"] == name:
                    entry["default"] = entry["order"][0] if entry["order"] else None
        return {"removed": name, "categories": self.view()}

    def restore(self, configs):
        """Rebuild categories from persisted profile configs (secrets read from disk).

        A stored config never holds a plaintext key - it holds `credential_env` or
        `api_key_file` - so restoring reads the secret back from where it came from.
        """
        for name, config in configs.items():
            try:
                backend = backend_from_profile_config(config)
            except AiosError:
                # A profile whose endpoint or key file is unreachable must not block
                # startup. It stays invisible in `view()`, which is why `status` exists.
                self.runtime.profile_configs.setdefault(name, dict(config, failed=True))
                continue
            self.register(name, backend, config.get("category", DEFAULT_CATEGORY),
                          default=config.get("default", False), config=config)

    def persist(self):
        rows = {name: storable_profile_config(config)
                for name, config in self.runtime.profile_configs.items()}
        self.store.db.execute("INSERT OR REPLACE INTO meta VALUES('model.profiles',?)", (encode(rows),))
        return len(rows)

    # ---- resolution ----------------------------------------------------
    def resolve(self, category=DEFAULT_CATEGORY, requested=None, allowed=None):
        """Return the profile name to use.

        ``default`` means "this category's default"; ``generation``/``embedding``
        are also accepted as category aliases so assets written against the old
        flat naming keep working. When ``allowed`` is given (the installation's
        declared allowlist), only those profiles may be selected.
        """
        category = category_of(category)
        if requested and requested not in self.runtime.backends:
            if requested == "default":
                requested = None
            elif requested in self.CATEGORY_ALIASES:
                category = self.CATEGORY_ALIASES[requested]
                requested = None
        if requested:
            require(requested in self.runtime.backends, "NOT_FOUND", "model profile not configured: " + requested)
            owner = self.profile_category(requested)
            require(owner == category, "NOT_FOUND",
                    f"model profile '{requested}' belongs to category '{owner}', not '{category}'")
            if allowed is not None:
                require(requested in allowed, "PERMISSION_DENIED", "model profile not declared by installation")
            return requested
        entry = self.categories.get(category)
        for name in (entry or {}).get("order", []):
            if name in self.runtime.backends and (allowed is None or name in allowed):
                return name
        if entry and entry.get("order"):
            if allowed is not None:
                raise AiosError("PERMISSION_DENIED", f"no declared model profile for category '{category}'")
        if self.runtime.backend is not None:
            require(category in self.capabilities(self.runtime.backend) or category == DEFAULT_CATEGORY,
                    "NOT_SUPPORTED", f"no model profile configured for category '{category}'")
            if allowed is None or "default" in allowed:
                return "default"
        if allowed is not None:
            raise AiosError("PERMISSION_DENIED", f"no declared model profile for category '{category}'")
        raise AiosError("NOT_SUPPORTED", f"no model profile configured for category '{category}'")

    @staticmethod
    def capabilities(backend):
        return set(getattr(backend, "capabilities", {DEFAULT_CATEGORY}))

    def output_ceiling(self, name):
        """The largest `max_tokens` a profile accepts.

        Declared by the profile, falling back to the platform default when it declares
        nothing. The fallback is the number that was hard-coded everywhere before profiles
        could declare a limit, so a profile that has not opted in behaves exactly as it did.

        A category name is resolved to that category's default profile first. `select_backend`
        answers "which backend object handles this name" and sends an unregistered alias such
        as `generation` to the runtime's own boot backend - which carries no declared ceiling,
        so a profile that declared one would report the platform default anyway. This is the
        difference between a ceiling that works and one that only looks like it does.
        """
        try:
            resolved = name
            if name in self.categories:
                entry = self.categories.get(name) or {}
                resolved = entry.get("default") or name
            backend = self.runtime.select_backend(resolved)
        except AiosError:
            return DEFAULT_MAX_TOKENS
        declared = getattr(backend, "max_output_tokens", None)
        return declared if isinstance(declared, int) and declared >= 1 else DEFAULT_MAX_TOKENS

    def defaults(self):
        return {c: e["default"] for c, e in sorted(self.categories.items()) if e.get("default")}

    def profile_category(self, name):
        for category, entry in self.categories.items():
            if name in entry.get("order", []):
                return category
        return DEFAULT_CATEGORY

    # ---- views ---------------------------------------------------------
    def view_one(self, name):
        backend = self.runtime.backends[name]
        return {"profile": name, "category": self.profile_category(name),
                "default": self.defaults().get(self.profile_category(name)) == name,
                "backend": getattr(backend, "name", "unknown"),
                "model": getattr(backend, "model", ""),
                "base_url": getattr(backend, "url", "").removesuffix("/chat/completions"),
                "revision": getattr(backend, "revision", "unversioned"),
                "capabilities": sorted(self.capabilities(backend)),
                "identity": self.runtime.model_identity(name)}

    def view(self):
        return {category: {"default": entry.get("default"), "profiles": list(entry.get("order", []))}
                for category, entry in sorted(self.categories.items())}
