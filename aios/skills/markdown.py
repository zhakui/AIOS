"""Compile a Markdown Skill into its validated definition.

A Skill is the **method layer**: a reusable SOP that teaches a model how to judge and
handle a class of task. Writing it as Markdown is what makes it reviewable as a document
by product, safety and legal, the same way a system prompt already is.

Layout::

    ---
    name: air.quality
    version: 1.0.0
    description: 查询城市空气质量
    ---

    ## purpose
    遇到空气质量提问时……

    ## criteria
    拿不到数值就明说，不猜。

    ## tools
    ```json
    ["builtin.network.request"]
    ```

    ## input_schema
    ```json
    {"type": "object", "required": ["city"]}
    ```

Prose sections render into ``instructions`` through the same deterministic renderer the
prompt documents use. **Machine sections** (``tools`` / ``skills`` / ``workflows`` /
``knowledge`` / ``input_schema`` / ``output_schema`` / ``permissions``) carry a single
fenced ```json block and land on the definition field of the same name.

A Skill carries no DAG: orchestration is a Workflow, registered through
``workflow.register`` or a document in the workflow root.
"""
import json
import re

from ..infra.errors import AiosError, require, text
from ..prompt.documents import bounded, render, sections

# Sections whose body is a machine field rather than prose.
MACHINE_SECTIONS = frozenset({"tools", "skills", "workflows", "knowledge",
                              "input_schema", "output_schema", "permissions"})
# Sections that must be a JSON list of strings.
LIST_SECTIONS = frozenset({"tools", "skills", "workflows", "knowledge", "permissions"})
FENCE = re.compile(r"^```(?:json)?\s*$")
FIELD = re.compile(r"^([a-z_]+):\s*(.+?)\s*$")
META_KEYS = frozenset({"name", "version", "description", "applies_to"})


def _front_matter(text_body):
    """Read a Skill's front matter.

    Deliberately separate from the prompt-document front matter: the two mean different
    things by ``version``. A prompt document carries a 1..999999 integer, a Skill carries
    the ``N.N.N`` semantic version its asset registration requires.
    """
    lines = text_body.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text_body
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    require(end is not None, "INVALID_ARGUMENT", "unterminated Skill front matter")
    meta = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        match = FIELD.match(line.strip())
        require(match is not None, "INVALID_ARGUMENT", "invalid Skill front matter line")
        key, value = match.group(1), match.group(2)
        require(key in META_KEYS, "INVALID_ARGUMENT", "unknown Skill front matter field: " + key)
        require(key not in meta, "INVALID_ARGUMENT", "duplicate Skill front matter field: " + key)
        require(not value.startswith("#"), "INVALID_ARGUMENT", "Skill front matter value must be a scalar")
        if key == "version":
            require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value), "INVALID_ARGUMENT",
                    "Skill version must be major.minor.patch")
        meta[key] = value
    return meta, "\n".join(lines[end + 1:])


def _fenced_json(section, body):
    """Extract the single ```json block from a machine section."""
    lines = [line for line in body.splitlines() if line.strip()]
    require(lines, "INVALID_ARGUMENT", "machine section '%s' needs a fenced json block" % section)
    start = next((i for i, line in enumerate(lines) if FENCE.match(line.strip())), None)
    require(start is not None, "INVALID_ARGUMENT",
            "machine section '%s' must open a ```json fence" % section)
    end = next((i for i in range(start + 1, len(lines)) if FENCE.match(lines[i].strip())), None)
    require(end is not None, "INVALID_ARGUMENT",
            "machine section '%s' has an unterminated ```json fence" % section)
    payload = "\n".join(lines[start + 1:end]).strip()
    require(payload, "INVALID_ARGUMENT", "machine section '%s' has an empty json block" % section)
    try:
        return json.loads(payload)
    except ValueError as error:
        raise AiosError("INVALID_ARGUMENT",
                        "machine section '%s' is not valid JSON: %s" % (section, error)) from error


def to_definition(content):
    """Compile Markdown Skill bytes into a Skill definition dict."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    meta, body = _front_matter(bounded(content))
    prose, machine = [], {}
    for name, value in sections(body):
        if name in MACHINE_SECTIONS:
            require(name not in machine, "INVALID_ARGUMENT", "duplicate machine section: " + name)
            machine[name] = _fenced_json(name, value)
        else:
            prose.append((name, value))
    require(prose, "INVALID_ARGUMENT", "a Skill needs at least one prose section")

    definition = {"instructions": render(prose)}
    for field in sorted(machine):
        value = machine[field]
        if field in LIST_SECTIONS:
            require(isinstance(value, list) and all(isinstance(item, str) and item for item in value),
                    "INVALID_ARGUMENT", "machine section '%s' must be a list of strings" % field)
        definition[field] = value
    if meta.get("description"):
        definition["description"] = text(meta["description"], "description", 4096)
    return definition
