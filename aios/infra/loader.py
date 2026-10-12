"""Dynamic extension loading for Skills and Tools.

An external SDK is a plain Python module dropped into the extension root that
exposes declarative ``AIOS_SKILLS`` and/or ``AIOS_TOOLS`` entries. Loading only
*imports* the module to read those definitions: every definition is validated
and later invoked through the existing rpc/mcp binding gate, so an extension
never gains ambient authority and no definition is evaluated as code.
"""
import importlib.util
import re
import sys
import time
import uuid
from pathlib import Path

from ..infra.errors import AiosError, require, text

MODULE_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,63}\.py$")
ASSET_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]*")


def extension_root(path, create=False):
    """Resolve and confine the extension root directory."""
    root = Path(path).expanduser().resolve()
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def discover(root):
    """List loadable extension modules in stable order."""
    root = extension_root(root)
    if not root.is_dir():
        return []
    return sorted((p for p in root.iterdir() if p.is_file() and MODULE_NAME.match(p.name)),
                  key=lambda p: p.name)


def load_module(path, root):
    """Import one extension module from inside the extension root."""
    root = extension_root(root)
    path = Path(path).resolve()
    require(path.parent == root, "PERMISSION_DENIED", "extension module must live in the extension root")
    require(MODULE_NAME.match(path.name), "INVALID_ARGUMENT", "extension must be a named python module")
    spec = importlib.util.spec_from_file_location("aios_extension_" + path.stem + "_" + uuid.uuid4().hex[:8], path)
    require(spec is not None and spec.loader is not None, "INVALID_ARGUMENT", "extension module is not importable")
    module = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    sys.path.insert(0, str(root))
    try:
        spec.loader.exec_module(module)
    except Exception as error:
        raise AiosError("EXTENSION_LOAD_FAILED", "extension module failed to import: " + type(error).__name__) from error
    finally:
        sys.path[:] = saved
    return module


def entries(module, attribute, validate, label, limit=64):
    """Read and validate declarative extension entries from a loaded module."""
    values = getattr(module, attribute, [])
    require(isinstance(values, list) and len(values) <= limit,
            "INVALID_ARGUMENT", f"{attribute} must be a list of at most {limit} entries")
    result, seen = [], set()
    for value in values:
        require(isinstance(value, dict) and set(value) <= {"name", "version", "definition", "content"},
                "INVALID_ARGUMENT", f"{label} entry requires name, version and definition or content")
        name = text(value.get("name"), "name", 100)
        require(ASSET_NAME.match(name) and name not in seen, "INVALID_ARGUMENT", "invalid or duplicate extension name")
        version = text(value.get("version", "1.0.0"), "version", 32)
        require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version), "INVALID_ARGUMENT", "semantic version required")
        require(("definition" in value) != ("content" in value), "INVALID_ARGUMENT",
                f"{label} entry takes either a definition or Markdown content, not both")
        definition = value.get("definition")
        require(definition is None or isinstance(definition, dict), "INVALID_ARGUMENT", "extension definition must be an object")
        if definition is None:
            require(isinstance(value["content"], str), "INVALID_ARGUMENT",
                    f"{label} entry content must be Markdown text")
            # Only the presence of `content` is established here: turning it into a
            # definition is the caller's business, so this module stays free of any
            # dependency on the layer that owns the authoring format.
            definition = {"content": value["content"]}
        validate(definition)
        seen.add(name)
        result.append({"name": name, "version": version, "definition": definition})
    return result


def summary(name, skills, tools, workflows=None, error=None):
    return {"module": name, "skills": [s["id"] for s in skills], "tools": [t["id"] for t in tools],
            "workflows": [w["name"] for w in workflows or []],
            "loaded_at": time.time(), "error": error}
