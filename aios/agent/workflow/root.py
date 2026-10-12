"""External DAG workflow documents, discovered from a directory.

A workflow root holds plain ``{name, version, definition}`` JSON documents. They are read
at boot and exposed as system-owned Workflows, so an Agent can name them directly through
its ``workflows`` field instead of wrapping a DAG as a Skill.

Keeping them as files outside the Python package is the point: a DAG is orchestration data
an operator adds, reviews and versions, not code shipped inside a release. Replacing a
provider or adding a flow means dropping in a file, not editing ``aios/``.
"""
import json
from pathlib import Path

from ...infra.errors import AiosError, require, text
from ...policy import digest


class WorkflowRoot:
    """Discovers and validates ``*.json`` workflow documents under one root."""

    def __init__(self, root, validator):
        self.root = Path(root)
        self.validator = validator
        self.documents = {}
        self.failures = []

    def discover(self):
        if not self.root.is_dir():
            return []
        return [path for path in sorted(self.root.rglob("*.json")) if path.is_file()]

    def load_all(self):
        """(Re)read every document, recording per-file failures without aborting the boot.

        One malformed file must not take the platform down: it is reported and the rest of
        the root still loads, which is what makes this safe to hand to an operator.
        """
        self.documents, self.failures = {}, []
        for path in self.discover():
            try:
                entry = self._read(path)
                key = entry["name"]
                require(key not in self.documents, "INVALID_ARGUMENT",
                        "duplicate workflow name in root: " + key)
                self.documents[key] = entry
            except AiosError as error:
                self.failures.append({"path": path.name, "error": error.as_dict()})
        return {"root": str(self.root), "documents": sorted(self.documents),
                "failures": self.failures}

    def _read(self, path):
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise AiosError("INVALID_ARGUMENT", "workflow document is unreadable: " + path.name) from error
        try:
            document = json.loads(raw)
        except ValueError as error:
            raise AiosError("INVALID_ARGUMENT", "workflow document is not valid JSON: " + path.name) from error
        require(isinstance(document, dict), "INVALID_ARGUMENT",
                "workflow document must be an object: " + path.name)
        require(set(document) <= {"name", "version", "description", "definition"},
                "UNSUPPORTED_FIELD", "unknown workflow document field in " + path.name)
        name = text(document.get("name"), "workflow name", 128)
        version = text(document.get("version", "1.0.0"), "workflow version", 32)
        definition = document.get("definition")
        require(isinstance(definition, dict) and definition, "INVALID_ARGUMENT",
                "workflow document needs a definition: " + path.name)
        self.validator(definition)
        return self._record(name, version, definition, path=path.name,
                            description=document.get("description"))

    def _record(self, name, version, definition, path=None, source="extension",
                description=None):
        record = {"name": name, "version": version, "path": path, "source": source,
                  "description": description, "definition": definition,
                  "digest": digest(definition)}
        return record

    def get(self, name):
        return self.documents.get(text(name, "workflow name", 128))

    def add(self, entry, source="extension"):
        """Register one declared entry (from an extension module) into this root.

        Shares ``load_all``'s validation and duplicate rules so a declared Workflow is
        held to exactly the same standard as a file-based one.
        """
        require(isinstance(entry, dict) and set(entry) <= {"name", "version", "description",
                                                           "definition"},
                "UNSUPPORTED_FIELD", "unknown workflow entry field")
        name = text(entry.get("name"), "workflow name", 128)
        version = text(entry.get("version", "1.0.0"), "workflow version", 32)
        definition = entry.get("definition")
        require(isinstance(definition, dict) and definition, "INVALID_ARGUMENT",
                "workflow entry needs a definition")
        self.validator(definition)
        require(name not in self.documents, "INVALID_ARGUMENT",
                "duplicate workflow name in root: " + name)
        record = self._record(name, version, definition, source=source)
        self.documents[name] = record
        return record

    def list(self):
        return [self.documents[name] for name in sorted(self.documents)]

    def status(self):
        return {"root": str(self.root), "documents": sorted(self.documents),
                "failures": self.failures}
