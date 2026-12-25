"""No name used that is never defined, and no function that hides another.

Both shipped once: a query built from a list a refactor never defined (the
sprints page answered 500), and a variable named after the function it then
called (the sprint dossier). pyflakes sees both without running a line.
Unused imports and the like are left to taste.
"""

from __future__ import annotations

import ast
import gc
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import source_scan
from tests.conftest import need
from tests.source_scan import Guard, Source, offences, register

try:
    from pyflakes import checker
except ImportError:
    checker = None

REPO = Path(__file__).resolve().parents[2]
# ast keeps these names for old programs; no Python 3 tree holds them.
OLD_CONTEXTS = {getattr(ast, name, None) for name in ("AugLoad", "AugStore", "Param")}
SERIOUS = ("undefined name", "redefinition of unused", "used before assignment", "shadowed by loop variable")


def _names(rel: str, source: Source) -> list[str]:
    """pyflakes on the tree of the pass: what its own command line reports."""
    assert checker is not None
    messages = sorted(checker.Checker(source.tree, filename=rel).messages, key=lambda message: message.lineno)
    return [line for line in map(str, messages) if any(serious in line for serious in SERIOUS)]


if checker is not None:
    register(Guard("test_no_undefined_or_shadowed_names", __name__,
                   lambda rel: rel.startswith(("backend/backend/", "scripts/hooks/")), _names, heavy=True))
# The visitors skip a file that does not parse. Here it is an offence, in every
# place a guard may scan, on the answer the visitors got.
register(Guard("test_every_scanned_file_parses", __name__, lambda rel: True, lambda rel, source: [],
               broken=lambda rel, why: [f"{rel}: {why}"]))


def test_no_undefined_or_shadowed_names(request: pytest.FixtureRequest) -> None:
    if checker is None:
        need("pyflakes")
    found = offences("test_no_undefined_or_shadowed_names", REPO, request.session)
    assert not found, "\n".join(found)


def test_every_scanned_file_parses(request: pytest.FixtureRequest) -> None:
    broken = offences("test_every_scanned_file_parses", REPO, request.session)
    assert not broken, "Python cannot parse:\n" + "\n".join(broken)


@pytest.mark.parametrize("root", ["backend/backend/routers/x.py", "scripts/ci/x.py", "sp.py"])
@pytest.mark.parametrize("source", [b"def f(:\n    pass\n", b"x = 1\x00\n", b"x = '\xff'\n",
                                    b"# -*- coding: base64 -*-\nx = 1\n"],
                         ids=["syntax", "null", "undecodable", "no text encoding"])
def test_a_file_that_does_not_parse_is_reported(request, tmp_path: Path, monkeypatch, root: str, source: bytes) -> None:
    for name in ("backend/backend/routers/fine.py", "scripts/ci/fine.py", "sp.py", root):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(source if name == root else b"\xef\xbb\xbfx = 1\n")   # a BOM is fine
    monkeypatch.setattr("tests.test_no_undefined_names.REPO", tmp_path)
    with pytest.raises(AssertionError) as failed:
        test_every_scanned_file_parses(request)
    assert f"{root}: " in str(failed.value) and "fine.py" not in str(failed.value)


class _Passes:
    """Guards that only write down their runs, over a folder of one file:
    "light" and "heavy" of one module, "other" of another, and "idle", which is
    imported and not selected."""

    def __init__(self, folder: Path, monkeypatch) -> None:
        self.folder = folder
        (folder / "sp.py").write_text("x = 1\n", encoding="utf-8")
        self.passes: list[list[str]] = []
        guards = {name: Guard(name, module, lambda rel: True, lambda rel, source: [], heavy=name == "heavy")
                  for name, module in (("light", "a"), ("heavy", "a"), ("other", "b"), ("idle", "a"))}
        real = source_scan.scan

        def scan(repo: Path, guards) -> dict[str, list[str]]:
            self.passes.append([guard.name for guard in guards])
            return real(repo, guards)

        monkeypatch.setattr(source_scan, "_GUARDS", guards)
        monkeypatch.setattr(source_scan, "_FOUND", {})
        monkeypatch.setattr(source_scan, "scan", scan)

    def ask(self, name: str) -> None:
        items = [SimpleNamespace(name="light"), SimpleNamespace(name="other"),
                 SimpleNamespace(name="heavy[x]", originalname="heavy")]
        offences(name, self.folder, SimpleNamespace(items=items))    # type: ignore[arg-type]


@pytest.mark.parametrize(("worker", "asked", "passes"), [
    (False, ["other", "light", "heavy"], [["light", "heavy", "other"]]),
    (True, ["light", "heavy", "other"], [["light", "heavy", "other"]]),
    (True, ["other", "light", "other"], [["light", "other"]]),
    (True, ["other", "heavy"], [["light", "other"], ["heavy"]]),
], ids=["one process", "the heavy guard's worker", "another worker", "a worker with both"])
def test_a_pass_runs_only_the_guards_of_its_process(tmp_path: Path, monkeypatch, worker: bool, asked: list[str],
                                                    passes: list[list[str]]) -> None:
    """Every worker imports every test module: a heavy guard being registered
    must not make each of them run it."""
    ran = _Passes(tmp_path, monkeypatch)
    monkeypatch.setattr(source_scan, "REPO", tmp_path)
    monkeypatch.setattr(source_scan, "_under_xdist", lambda: worker)
    for name in asked:
        ran.ask(name)
    assert ran.passes == passes


def test_a_folder_of_a_test_is_scanned_anew_by_one_guard(request, tmp_path: Path, monkeypatch) -> None:
    ran = _Passes(tmp_path, monkeypatch)
    ran.ask("light")
    ran.ask("light")
    assert ran.passes == [["light"], ["light"]] and source_scan._FOUND == {}
    monkeypatch.undo()
    assert offences("test_every_scanned_file_parses", tmp_path, request.session) == []
    (tmp_path / "sp.py").write_text("def f(:\n", encoding="utf-8")
    assert len(offences("test_every_scanned_file_parses", tmp_path, request.session)) == 1


def test_no_tree_outlives_the_pass(request, tmp_path: Path) -> None:
    """pyflakes ties a tree to nodes the whole process shares."""
    if checker is None:
        need("pyflakes")
    package = tmp_path / "backend" / "backend"
    package.mkdir(parents=True)
    for number in range(3):
        (package / f"m{number}.py").write_text("x = [1]\nx[0] += -x[0]\ny = not x or x is None\ndel x\n", encoding="utf-8")
    before = {id(thing) for thing in gc.get_objects() if isinstance(thing, ast.Module)}
    gc.disable()    # Python's own collection right after the pass would hide a missing one
    try:
        assert offences("test_no_undefined_or_shadowed_names", tmp_path, request.session) == []
        left = [thing for thing in gc.get_objects() if isinstance(thing, ast.Module) and id(thing) not in before]
    finally:
        gc.enable()
    assert left == []
    kinds = (ast.expr_context, ast.boolop, ast.operator, ast.unaryop, ast.cmpop)
    assert source_scan.shared_nodes().keys() >= {node for kind in kinds for node in kind.__subclasses__()
                                                 if node.__module__ == "ast" and node not in OLD_CONTEXTS}


@pytest.mark.parametrize("error", [SyntaxError, ValueError])
def test_a_null_byte_is_unparseable_on_every_python(monkeypatch, error: type[Exception]) -> None:
    """Python 3.11 answers it with ValueError, 3.12 with SyntaxError."""
    def refuse(*_args, **_kwargs):
        raise error("source code string cannot contain null bytes")

    monkeypatch.setattr(source_scan.ast, "parse", refuse)
    got = source_scan.parse(b"x = 1\x00\n")
    monkeypatch.undo()    # pytest reads this file with ast.parse when an assertion fails
    assert got == (None, f"{error.__name__}: source code string cannot contain null bytes")
