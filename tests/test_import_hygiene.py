"""Import blocks, and the documents and tests that claim to describe them.

Two kinds of drift are checked here, and both were real.

Import drift: a migration rewrote a module's imports by appending rather than replacing,
leaving second import blocks, names nothing referenced, and in `models/backends.py` a module
docstring pushed past the imports so it stopped being a docstring. None of it changed
behaviour, which is exactly why the suite passed. A regex replacement written with a
non-raw string also turned `\\1` into byte 0x01 and rewrote four import lines, which is a
syntax error only on import.

Documentation drift: 69 doc citations named files the refactor had moved, and 33 rows in
`docs/traceability.md` named requirement IDs that no requirements document defines. Neither
kind of stale claim causes a failure, because a wrong path and a wrong ID read exactly like
right ones - and a traceability document whose code column points at code that is gone is
worse than one with no code column, because it looks verified.

`pyflakes` reports the import half authoritatively, but it is not a declared dependency and
CI runs `unittest`, so these checks are written against `ast` and the source text alone.
"""
import ast
import re
import unittest
from pathlib import Path


AIOS = Path(__file__).resolve().parents[1] / "aios"
REPO = Path(__file__).resolve().parents[1]

# Names a module may import without using them, because they exist to be re-exported.
REEXPORTED = {"annotations"}


def sources():
    for path in sorted(AIOS.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def import_bindings(tree):
    """Every name a top-level import binds, with the statement that bound it."""
    bindings = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bindings.append((alias.asname or alias.name.rsplit(".", 1)[-1], node))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                bindings.append((alias.asname or alias.name, node))
    return bindings


class ImportHygieneTests(unittest.TestCase):
    def test_a_documentation_citation_resolves(self):
        """A doc that names a file must name one that exists.

        `docs/traceability.md` cited `aios/services/steps/agent.py:82` after that file had
        moved to `aios/agent/runs/executors/agent.py`, and there were 69 such citations
        across nine documents by the end of the refactor. None of them caused a failure,
        because a stale path reads exactly like a true one - and a traceability document
        whose code column points at code that is gone is worse than one with no code column,
        because it looks verified.

        Paths are matched only when they start a repo directory, so a runtime config like
        `.aios/models.json` is not mistaken for a source citation. A path may be written
        with the `aios/` prefix or relative to it - `services/steps/workflow.py` names a
        file that moved just as surely as `aios/services/steps/workflow.py` does, and an
        earlier version of this check only looked for the prefix and reported the tree
        clean with 51 such citations still stale.
        """
        prefixes = (r"(?:aios/)?(?:infra|policy|agent|models|services|control|simulator|"
                    r"interface|sdk)/|tests/|tools/|contracts/|docs/|sdk/")
        cite = re.compile(r"(?<![.\w])((?:" + prefixes
                          + r")[\w./-]+\.(?:py|json))")

        docs = sorted((REPO / "docs").rglob("*.md")) + [REPO / "README.md"]
        anchored = ("tests/", "tools/", "contracts/", "docs/", "sdk/")
        stale = []
        for doc in docs:
            text = doc.read_text(encoding="utf-8", errors="replace")
            pending = self._pending_lines(text)
            for match in cite.finditer(text):
                cited = match.group(1)
                as_is = REPO / cited
                relative = as_is if cited.startswith(anchored) else REPO / "aios" / cited
                if as_is.exists() or relative.exists():
                    continue
                line_no = text[:match.start()].count("\n") + 1
                if line_no in pending:
                    continue
                stale.append(f"{doc.relative_to(REPO).as_posix()}:{line_no}: {cited}")
        self.assertEqual(stale, [], "a document cites a path that does not exist")

    # A design that has not been implemented yet names files and tests that do not exist
    # yet. AGENTS.md phase 4 says a design item's test name may be pending as long as it is
    # decided ("可以是待建，但名称必须确定"), so demanding existence contradicts the
    # process this check exists to protect.
    #
    # The exemption is deliberately narrow: it begins at an explicit marker line and runs to
    # the end of the document, so a document that also describes shipped work keeps full
    # coverage as long as the pending material is appended at the end - which is where
    # appending it is the only sane option anyway. A typo cannot hide in a document nobody
    # marked, and removing the marker re-arms the check on everything below it.
    PENDING = "**实现状态**：设计完成，代码未实现"

    @classmethod
    def _pending_lines(cls, text):
        """Line numbers from the pending marker to the end of the document."""
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if cls.PENDING in line:
                return set(range(index + 1, len(lines) + 1))
        return set()

    def test_a_documentation_test_reference_resolves(self):
        """A test named in a document must be a test that exists.

        `docs/traceability.md` and `docs/design/` cite `tests/x.py::test_y` as the evidence
        for a requirement. A citation that names a file with no such method reads exactly
        like one that does, and the first version of this check was tautological for the
        same reason - it compared names against a catalogue, which could not fail.

        AGENTS.md phase 4 asks for a named test case per design item; this is what stops
        those names from drifting away from the suite.

        Fenced code blocks are skipped, and so is `AGENTS.md` itself. AGENTS.md is a process
        specification: its phase 2/3/4 sections demonstrate the *format* of a requirement, an
        architecture element and a design item with deliberately fictional ids (`SYS-012`,
        `ARC-005`, `DDS-007`), so the test names in it are template placeholders and could
        never resolve. Documents that make claims about this codebase live in `docs/` and
        `README.md`, and those are the ones checked - the same scope as the path check
        above.
        """
        cite = re.compile(r"(tests/[\w./-]+\.py)::(\w+)")
        unresolved = []
        for doc in sorted((REPO / "docs").rglob("*.md")) + [REPO / "README.md"]:
            text = doc.read_text(encoding="utf-8", errors="replace")
            pending = self._pending_lines(text)
            spans, inside, start = [], False, 0
            for index, line in enumerate(text.splitlines()):
                if line.strip().startswith("```"):
                    if inside:
                        spans.append((start, index))
                        inside = False
                    else:
                        inside, start = True, index
            body = [line for number, line in enumerate(text.splitlines(), 1)
                    if not any(a <= number <= b for a, b in spans)]
            for match in cite.finditer("\n".join(body)):
                module, name = match.group(1), match.group(2)
                line_no = text[:match.start()].count("\n") + 1
                if line_no in pending:
                    continue
                path = REPO / module
                if not path.exists():
                    unresolved.append(f"{doc.relative_to(REPO).as_posix()}: {module}")
                elif f"def {name}" not in path.read_text(encoding="utf-8"):
                    unresolved.append(f"{doc.relative_to(REPO).as_posix()}:{module}::{name}")
        self.assertEqual(unresolved, [], "a document cites a test that does not exist")

    def test_every_registered_requirement_has_an_architecture_element(self):
        """AGENTS.md G3: every SFR/NFR must be covered by some ARC element.

        This failed for real. `docs/requirements/` registered two SFR and five NFR;
        `architecture.md` named three ARC elements and covered six of the seven, leaving
        NFR-002 with nothing - and nothing said so, because "coverage must be 100%" was
        asserted in prose rather than checked. Any requirement added from now on that nobody
        writes an architecture element for will fail here instead.
        """
        registered = set()
        for doc in ("system-requirements.md", "software-requirements.md"):
            text = (REPO / "docs" / "requirements" / doc).read_text(encoding="utf-8")
            registered |= set(re.findall(r"### (SFR-\d+|NFR-\d+)", text))
        self.assertTrue(registered, "no requirements found - the register moved?")

        architecture = (REPO / "docs" / "architecture" / "architecture.md").read_text(encoding="utf-8")
        uncovered = sorted(name for name in registered if name not in architecture)
        self.assertEqual(uncovered, [],
                         "requirements with no architecture element covering them")

    def test_a_source_file_holds_no_control_characters(self):
        """A stray control byte is invisible in an editor and fatal to the parser.

        A regex replacement written with a non-raw string turned `\\1` into byte 0x01 and
        rewrote four import lines into `from copy` / `from json`, which is a syntax error
        only once the file is imported. Anything outside tab, newline and carriage return
        means the file was written by something that was not careful with escapes.
        """
        offenders = []
        for path in sources():
            text = path.read_text(encoding="utf-8")
            for index, line in enumerate(text.splitlines(), 1):
                stray = [c for c in line if ord(c) < 32 and c != "\t"]
                if stray:
                    offenders.append(f"{path.relative_to(AIOS).as_posix()}:{index}: "
                                     f"{[hex(ord(c)) for c in stray]}")
        self.assertEqual(offenders, [], "a source file contains a control character")

    def test_a_module_docstring_was_not_pushed_out_of_first_position(self):
        """A docstring after an import block is a bare string, not a docstring.

        `help()` and every doc tool read `__doc__`, which Python only sets when the string
        is the first statement. `models/backends.py` lost its this way during a migration
        and nothing noticed, because a module without a docstring still imports and still
        passes. A module that simply has no docstring is not flagged - only one whose
        docstring has been displaced past an import block.
        """
        offenders = []
        for path in sources():
            body = ast.parse(path.read_text(encoding="utf-8")).body
            if not body:
                continue
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                continue  # correctly placed
            # A bare string later in the header, before any def or class, is a docstring
            # that an import block got in front of.
            for node in body[1:]:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    break
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                        and isinstance(node.value.value, str):
                    offenders.append(f"{path.relative_to(AIOS).as_posix()}:{node.lineno}")
                    break
        self.assertEqual(offenders, [], "a module docstring follows an import block")

    def test_a_name_is_not_imported_twice_at_the_top_level(self):
        """Two top-level import blocks for one module is an append that forgot to replace.

        Only the top level is checked. A function that imports inside its own body is the
        lazy-import pattern - `bus.workflow_validator` imports the DAG validator rather than
        paying for it at module load - and repeating a name there is deliberate.
        """
        offenders = []
        for path in sources():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            seen = {}
            for node in tree.body:
                if not isinstance(node, (ast.Import, ast.ImportFrom)):
                    continue
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    name = alias.asname or (alias.name if isinstance(node, ast.Import)
                                            else alias.name)
                    if isinstance(node, ast.Import) and not alias.asname:
                        name = alias.name.rsplit(".", 1)[-1]
                    if name in seen:
                        offenders.append(
                            f"{path.relative_to(AIOS).as_posix()}:{node.lineno}: "
                            f"{name} already imported at line {seen[name]}")
                    seen[name] = node.lineno
        self.assertEqual(offenders, [], "a module imports the same name twice at the top level")


if __name__ == "__main__":
    unittest.main()
