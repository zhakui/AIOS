"""Extension host: loads Skill/Tool SDK modules from the extension root."""
from ..infra import loader
from ..infra.errors import AiosError, require, text


class Extensions:
    def __init__(self, root, skills, tools, workflows=None):
        self.root = loader.extension_root(root, create=True)
        self.skills = skills
        self.tools = tools
        # Assigned by Core once the workflow root exists; an extension may declare
        # Workflows (DAG) as well as Skills (method layer) and Tools.
        self.workflows = workflows
        self.modules = {}

    def _entry_validator(self, label):
        """The validator an extension declaration is checked with.

        A Skill may be authored as Markdown, and only the layer that owns that format may
        compile it - so `content` arrives here as a stub and is turned into a definition
        before the Skill validator runs. Anything else is validated as declared.
        """
        if label != "skill":
            return self.tools.validate if label == "tool" else self.workflow_validator
        from ..skills.markdown import to_definition
        base = self.skills.validate

        def validate(definition):
            if set(definition) == {"content"}:
                definition = to_definition(definition["content"].encode("utf-8"))
            return base(definition)
        return validate

    def _load_module(self, name):
        for path in loader.discover(self.root):
            if path.stem == name:
                return loader.load_module(path, self.root), path.stem
        raise AiosError("NOT_FOUND", "extension module not found in extension root")

    def load(self, name):
        """(Re)load one extension module by file stem and register its declarations."""
        text(name, "name", 64)
        module, stem = self._load_module(name)
        loaded_skills, loaded_tools, loaded_workflows = [], [], []
        # AIOS_WORKFLOWS may be declared but a Core without a workflow root rejects them.
        require(self.workflows is not None, "NOT_SUPPORTED",
                "workflow declarations are unavailable on this Core")
        for entry in loader.entries(module, "AIOS_SKILLS", self._entry_validator("skill"), "skill"):
            loaded_skills.append(self.skills.load(entry["name"], entry["version"], entry["definition"], source=stem))
        for entry in loader.entries(module, "AIOS_TOOLS", self._entry_validator("tool"), "tool"):
            loaded_tools.append(self.tools.load_external(entry["name"], entry["version"], entry["definition"], source=stem))
        for entry in loader.entries(module, "AIOS_WORKFLOWS", self._entry_validator("workflow"), "workflow"):
            loaded_workflows.append(self.workflows.add(entry, source=stem))
        self.modules[stem] = loader.summary(stem, loaded_skills, loaded_tools, loaded_workflows)
        return self.modules[stem]

    def workflow_validator(self, definition):
        from ..assets.definitions import dag
        dag(definition)
        return definition

    def load_all(self):
        """Load every extension module present at startup, recording failures."""
        results = []
        for path in loader.discover(self.root):
            try:
                results.append(self.load(path.stem))
            except AiosError as error:
                self.modules[path.stem] = loader.summary(path.stem, [], [], [], error=error.as_dict())
                results.append(self.modules[path.stem])
        return results

    def status(self):
        return {"root": str(self.root), "available": [p.stem for p in loader.discover(self.root)],
                "modules": [self.modules[name] for name in sorted(self.modules)],
                "builtin_skills": sorted(self.skills.builtins), "sdk_tools": sorted(self.tools.external),
                "extension_workflows": sorted(self.workflows.documents) if self.workflows else []}
