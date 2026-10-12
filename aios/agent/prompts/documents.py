"""Prompt documents: the authoring format for `system.md` / `workflow.md`.

`contracts/07-prompt-documents.md` is the contract; this is its implementation. Three
properties are load-bearing and everything below exists to preserve them:

* **Deterministic.** The same document renders byte-identically on any platform - line
  endings are normalised and sections are emitted in a fixed order, so the asset digest
  over the result is stable across a Windows authoring machine and a Linux host.
* **Confinement.** A reference names a file *inside* a root. Traversal, absolute paths
  and symlinks that resolve outside are refused rather than followed.
* **Refuses to be empty.** A missing document is `NOT_FOUND`, never an empty prompt: a
  silently blank system prompt looks like a working assistant with no personality.
"""
import hashlib
import re
from pathlib import Path

from ...infra.errors import AiosError, require, text

# contracts/07 section 4: these lead, in this order; every other section follows in the
# order it was written in the file.
SECTION_ORDER = ("identity", "safety", "tools", "context", "language", "output", "examples")
MAX_CHARS = 16384
MAX_BYTES = 65536
MAX_SECTIONS = 32

META_KEYS = frozenset({"name", "version", "description", "applies_to"})
APPLIES_TO = frozenset({"agent", "workflow"})
DOC_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
SECTION_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
HEADING = re.compile(r"^##[ \t]+(\S+)[ \t]*$")
FIELD = re.compile(r"^([a-z_]+):[ \t]*(.+?)$")

__all__ = ["PromptDocuments", "bounded", "parse", "render", "sections", "split",
           "SECTION_ORDER", "MAX_CHARS", "MAX_BYTES", "MAX_SECTIONS"]


def bounded(content):
    """Decode prompt bytes and apply the size ceiling before anything reads them."""
    raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    require(len(raw) <= MAX_BYTES, "INVALID_ARGUMENT",
            "prompt document exceeds %d bytes" % MAX_BYTES)
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise AiosError("PROMPT_INVALID", "prompt document is not valid UTF-8") from error
    # CRLF and CR are folded here rather than per-section, so a document authored on
    # Windows produces the same bytes - and therefore the same digest - as one authored
    # on Linux. This runs before the control-character check precisely because CR is a
    # line ending, not a control character in the content.
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    require(not any(ord(char) < 32 and char not in "\n\t" for char in body),
            "INVALID_ARGUMENT", "prompt document contains a control character")
    return body


def split(body):
    """Separate front matter from the body. Returns `(meta, body)`.

    Front matter is optional; it is front matter only when the *first* line is `---`,
    which keeps a document that opens with a thematic break unambiguous.
    """
    lines = body.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, body
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    require(end is not None, "INVALID_ARGUMENT", "unterminated prompt front matter")
    meta = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        match = FIELD.match(line.strip())
        require(match is not None, "INVALID_ARGUMENT", "invalid prompt front matter line")
        key, value = match.group(1), match.group(2).strip()
        require(key in META_KEYS, "INVALID_ARGUMENT",
                "unknown prompt front matter field: " + key)
        require(key not in meta, "INVALID_ARGUMENT",
                "duplicate prompt front matter field: " + key)
        require(not value.startswith("#"), "INVALID_ARGUMENT",
                "prompt front matter value must be a scalar")
        if key == "name":
            require(DOC_NAME.fullmatch(value), "INVALID_ARGUMENT", "invalid prompt document name")
        elif key == "version":
            require(value.isdigit() and 1 <= int(value) <= 999999, "INVALID_ARGUMENT",
                    "prompt document version must be an integer 1..999999")
        elif key == "applies_to":
            require(value in APPLIES_TO, "INVALID_ARGUMENT",
                    "prompt document applies_to must be agent or workflow")
        meta[key] = value
    return meta, "\n".join(lines[end + 1:])


def sections(body):
    """Every `## name` section as `(name, body)`, in the order written.

    Shared with `skills/markdown.py`: a Markdown Skill is the same container, with some
    sections carrying a fenced JSON payload instead of prose.
    """
    found, name, lines = [], None, []
    for line in body.split("\n"):
        heading = HEADING.match(line)
        if heading:
            if name is not None:
                found.append((name, "\n".join(lines).strip()))
            name, lines = heading.group(1), []
        elif name is not None:
            lines.append(line)
    if name is not None:
        found.append((name, "\n".join(lines).strip()))
    require(found, "INVALID_ARGUMENT", "prompt document needs at least one section")
    require(len(found) <= MAX_SECTIONS, "INVALID_ARGUMENT",
            "prompt document has more than %d sections" % MAX_SECTIONS)
    seen = set()
    for name, value in found:
        require(SECTION_NAME.fullmatch(name), "INVALID_ARGUMENT",
                "invalid prompt section name: " + name)
        require(name not in seen, "INVALID_ARGUMENT", "duplicate prompt section: " + name)
        seen.add(name)
        require(value, "INVALID_ARGUMENT", "prompt section '%s' is empty" % name)
    return found


def render(found):
    """Render `(name, body)` pairs to prompt text in the contract's section order."""
    bodies = dict(found)
    ordered = [(name, bodies[name]) for name in SECTION_ORDER if name in bodies]
    ordered += [(name, value) for name, value in found if name not in SECTION_ORDER]
    return "".join("## %s\n\n%s\n\n" % (name, value) for name, value in ordered)


def parse(content):
    """Prompt bytes to `{meta, sections, text}`."""
    meta, body = split(bounded(content))
    found = sections(body)
    rendered = render(found)
    require(len(rendered) <= MAX_CHARS, "INVALID_ARGUMENT",
            "prompt document exceeds %d characters" % MAX_CHARS)
    return {"meta": meta, "sections": [{"name": name, "body": value} for name, value in found],
            "text": rendered}


class PromptDocuments:
    """Resolves a prompt reference for an application, release override first."""

    def __init__(self, root, release_dir):
        self.root = Path(root)
        # A callable, not a path: the active release directory depends on the application
        # whose signed deployment is current, and that is not known until a call arrives.
        self.release_dir = release_dir

    def _locate(self, base, relative):
        root = base.resolve()
        candidate = root.joinpath(relative).resolve()
        require(candidate == root or root in candidate.parents, "INVALID_ARGUMENT",
                "prompt reference escapes its root")
        return candidate

    def resolve(self, reference, app):
        """Return `{origin, path, digest, meta, text}`, or raise.

        Application release wins over the platform root, so only signed code can change a
        prompt. Nothing falls back to an empty prompt: a reference that resolves nowhere
        is `NOT_FOUND`.
        """
        text(reference, "prompt reference", 256)
        relative = Path(reference)
        require(not relative.is_absolute() and ".." not in relative.parts and "\\" not in reference,
                "INVALID_ARGUMENT", "prompt reference must be a relative path inside its root")
        for origin, base in (("app", self.release_dir(app)), ("platform", self.root)):
            if base is None:
                continue
            candidate = self._locate(Path(base), relative)
            if candidate.is_file():
                raw = candidate.read_bytes()
                parsed = parse(raw)
                return {"origin": origin, "path": reference,
                        "digest": hashlib.sha256(raw).hexdigest(),
                        "meta": parsed["meta"], "text": parsed["text"]}
        raise AiosError("NOT_FOUND", "prompt document not found: " + reference)