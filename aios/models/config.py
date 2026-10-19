"""Model configuration: the canonical models.json shape and the providers table.

Parsing only. `backend_from_config` hands the resolved profile to `backends.create_backend`.
"""
import json
import os
from pathlib import Path

from ..infra.errors import AiosError, require
from .backends import create_backend, read_api_key_file
from .naming import CATEGORY, PROFILE
def load_model_config(path, env=None):
    """Load the single canonical model config: categories of profiles.

    Shape (see deploy/models.example.json)::

        {"categories": {"generation": {"default": "glm", "profiles": {"glm": {...}}},
                        "embedding":  {"profiles": {"bge-m3": {...}}}}}

    Every profile may live on a cloud endpoint or on a local/edge endpoint;
    secrets come from ``api_key_file`` (relative to this file) or ``credential_env``.
    """
    env = os.environ if env is None else env
    p = Path(path)
    require(p.is_file(), "INVALID_ARGUMENT", f"model config not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AiosError("INVALID_ARGUMENT", f"model config is not valid JSON: {p}") from exc
    require(isinstance(data, dict), "INVALID_ARGUMENT", "model config must be a JSON object")
    if "categories" not in data:
        raise AiosError("INVALID_ARGUMENT",
                        "model config must declare 'categories' (see deploy/models.example.json); "
                        "a bare single-model document is no longer accepted - wrap it as "
                        '{"categories": {"generation": {"default": "default", "profiles": {"default": {...}}}}}')
    require(set(data) <= {"categories", "_comment"}, "INVALID_ARGUMENT", "unknown model config keys")
    categories = data["categories"]
    require(isinstance(categories, dict) and categories, "INVALID_ARGUMENT", "categories must be a non-empty object")
    result = {}
    for name, entry in categories.items():
        require(CATEGORY.match(str(name)), "INVALID_ARGUMENT", f"invalid model category: {name}")
        require(isinstance(entry, dict) and set(entry) <= {"default", "profiles", "_comment"},
                "INVALID_ARGUMENT", f"category {name} accepts default and profiles")
        profiles = entry.get("profiles", {})
        require(isinstance(profiles, dict) and profiles and len(profiles) <= 16,
                "INVALID_ARGUMENT", f"category {name} requires 1..16 profiles")
        loaded = {}
        for profile_name, profile in profiles.items():
            require(PROFILE.match(str(profile_name)), "INVALID_ARGUMENT", f"invalid profile name: {profile_name}")
            require(isinstance(profile, dict), "INVALID_ARGUMENT", f"profile {profile_name} must be an object")
            loaded[profile_name] = _resolve_profile_entry(p, profile, env)
        default = entry.get("default")
        require(default is None or default in loaded, "INVALID_ARGUMENT", f"category {name} default is not a configured profile")
        result[name] = {"default": default, "profiles": loaded}
    return {"categories": result, "config_path": str(p)}


def _resolve_profile_entry(config_path, entry, env):
    allowed = {"base_url", "model", "provider", "kind", "revision", "credential_env", "api_key_file",
               "timeout_ms", "enabled", "capabilities", "max_output_tokens", "_comment"}
    unknown = set(entry) - allowed
    require(not unknown, "INVALID_ARGUMENT", "unknown model profile keys: " + ",".join(sorted(unknown)))
    # Both the secret and its path are returned: the secret is needed to build the boot
    # backend right now, and the path is what a persisted profile keeps so the secret can
    # be read back later without ever being written to the database. A relative key path
    # is resolved against the config file's own directory, not the working directory -
    # the file may be read from anywhere.
    key_file = entry.get("api_key_file")
    if key_file and not Path(key_file).is_absolute():
        key_file = str((Path(config_path).parent / key_file).resolve())
    return {"kind": entry.get("kind") or entry.get("provider") or "openai",
            "provider": entry.get("provider") or None,
            "base_url": entry.get("base_url"), "model": entry.get("model"),
            "api_key": read_api_key_file(key_file, config_path),
            "api_key_file": key_file,
            "config_path": str(config_path),
            "credential_env": entry.get("credential_env") or None,
            "revision": entry.get("revision", "unversioned"),
            "timeout_ms": entry.get("timeout_ms"),
            "enabled": entry.get("enabled", True),
            "capabilities": list(entry.get("capabilities", [])) or None,
    "max_output_tokens": entry.get("max_output_tokens")}


def select_profile(config, category="generation", profile=None, env=None):
    """Pick one profile from a loaded config and return its raw profile dict."""
    env = os.environ if env is None else env
    categories = config.get("categories") if isinstance(config, dict) else None
    require(isinstance(categories, dict) and categories, "INVALID_ARGUMENT", "config declares no categories")
    entry = categories.get(category)
    require(entry is not None, "NOT_FOUND", f"model category not configured: {category}")
    profiles = entry["profiles"]
    name = profile or entry.get("default") or next(iter(profiles))
    require(name in profiles, "NOT_FOUND", f"model profile not configured: {name}")
    return name, profiles[name]


def backend_from_config(path, category="generation", profile=None, env=None):
    """Build one backend from the canonical config (default: generation category default)."""
    env = os.environ if env is None else env
    config = load_model_config(path, env=env) if isinstance(path, (str, Path)) else path
    name, cfg = select_profile(config, category, profile, env)
    require(cfg.get("enabled", True), "INVALID_ARGUMENT", f"model profile is disabled (enabled=false): {name}")
    if not cfg.get("api_key") and not cfg.get("credential_env"):
        raise AiosError("INVALID_ARGUMENT",
                        "API key missing: set api_key_file (e.g. cloud.key) or credential_env on profile " + name)
    return create_backend(
        kind=cfg["kind"], provider=cfg["provider"], base_url=cfg["base_url"],
        model=cfg["model"], api_key=cfg["api_key"], credential_env=cfg["credential_env"],
        revision=cfg["revision"], env=env, capabilities=cfg.get("capabilities"),
        max_output_tokens=cfg.get("max_output_tokens"),
    )


