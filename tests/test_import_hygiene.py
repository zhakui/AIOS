"""The import block of a module must say one thing.

Twice now a migration rewrote a module's imports by appending to the existing block instead
of replacing it, and both times the damage was invisible to the suite: the module still
imported, still ran, and still passed. What was left behind was a second import block, a
module docstring that had stopped being the docstring because imports preceded it, and a
set of names nothing referenced any more.

None of that changes behaviour, so nothing failed. That is exactly why it needs a test
rather than a review habit. `pyflakes` reports all of it, but it is not a declared
dependency and CI runs `unittest`, so the checks below are written against `ast` and the
source text alone.
"""
import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "aios"

# Names a module may import without using them, because they exist to be re-exported.
REEXPORTED = {"annotations"}


def sources():
    for path in sorted(ROOT.rglob("*.py")):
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
        `.aios/models.json` is not mistaken for a source citation.
        """
        repo = Path(__file__).resolve().parents[1]
        cite = re.compile(r"(?<![.\w])((?:aios|tests|tools|sdk|contracts)/[\w./-]+\.(?:py|json))")

        docs = sorted((repo / "docs").rglob("*.md")) + [repo / "README.md"]
        stale = []
        for doc in docs:
            text = doc.read_text(encoding="utf-8", errors="replace")
            for match in cite.finditer(text):
                if not (repo / match.group(1)).exists():
                    line_no = text[:match.start()].count("\n") + 1
                    stale.append(f"{doc.relative_to(repo).as_posix()}:{line_no}: {match.group(1)}")
        self.assertEqual(stale, [], "a document cites a path that does not exist")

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
                    offenders.append(f"{path.relative_to(ROOT).as_posix()}:{index}: "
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
                    offenders.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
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
                            f"{path.relative_to(ROOT).as_posix()}:{node.lineno}: "
                            f"{name} already imported at line {seen[name]}")
                    seen[name] = node.lineno
        self.assertEqual(offenders, [], "a module imports the same name twice at the top level")


if __name__ == "__main__":
    unittest.main()