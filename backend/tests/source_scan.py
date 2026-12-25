"""One pass over the repository's own sources for every guard that scans them.

Each guard registers a visitor under the name of its test. The first guard
that asks for its offences walks the files once, parses each once, runs the
visitors of the guards this process is going to run and drops the tree: only
the offences are kept. The next guard of the process finds its own ready.

Python's own parser reads the bytes and is the only judge of what a file says:
a byte order mark, a declared encoding, line ends, joined strings, names in any
script. No text is searched first to leave a file out: every such filter had a
spelling it missed. A file the parser refuses is skipped by the visitors and
reported by the guard of test_no_undefined_names, on the answer of one call.
"""

from __future__ import annotations

import ast
import gc
import os
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
# Every place a guard may scan, relative to the repository. A guard picks its
# files among these; a new place is added here, so the parse guard sees it too.
ROOTS = ("backend/backend", "scripts", "sp.py")


class Source:
    """One parsed file: its tree, and its nodes by their type, read off the
    tree once for all the visitors."""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self._by_type: dict[type, list[Any]] | None = None

    def nodes(self, *types: type[ast.AST]) -> Iterator[Any]:
        """The nodes of exactly these types, in no set order."""
        if self._by_type is None:
            self._by_type = defaultdict(list)
            for node in every_node(self.tree):
                self._by_type[type(node)].append(node)
        for kind in types:
            yield from self._by_type.get(kind, ())


def every_node(tree: ast.AST) -> Iterator[ast.AST]:
    """The nodes ast.walk gives, in no set order, at about half its time. Read by
    _fields: pyflakes leaves its own attributes on the context nodes (Load,
    Store), which every tree of the process shares."""
    pending = [tree]
    while pending:
        node = pending.pop()
        yield node
        for name in node._fields:
            value = getattr(node, name, None)
            if isinstance(value, ast.AST):
                pending.append(value)
            elif isinstance(value, list):
                pending.extend([item for item in value if isinstance(item, ast.AST)])


def parse(source: str | bytes, filename: str = "<source>") -> tuple[Source | None, str]:
    """The parsed source, or None and Python's reason. A null byte is a
    ValueError on Python 3.11; an encoding that is no text encoding may be a
    LookupError."""
    try:
        return Source(ast.parse(source, filename=filename)), ""
    except (SyntaxError, ValueError, LookupError) as why:
        return None, f"{type(why).__name__}: {why}"


def parsed_source(source: str | bytes) -> Source:
    """A test's own sample, which must parse."""
    got, why = parse(source)
    assert got is not None, why
    return got


def _nothing(_rel: str, _why: str) -> list[str]:
    return []


@dataclass(frozen=True)
class Guard:
    """``name`` is the guard's test function and ``module`` the test module it
    is in; ``wants`` says which files (paths from the repository, with "/") the
    guard reads; ``visit`` gives a file's offences, a line each; ``broken``
    does for a file that does not parse, with Python's reason. ``heavy``: it
    costs more than all the others together."""

    name: str
    module: str
    wants: Callable[[str], bool]
    visit: Callable[[str, Source], list[str]]
    broken: Callable[[str, str], list[str]] = _nothing
    heavy: bool = False


#: Complete when every guard's module has been collected; otherwise a pass does
#: only the work of the collected ones.
_GUARDS: dict[str, Guard] = {}
#: The offences found so far in this repository, by guard: its sources do not
#: change while the tests run.
_FOUND: dict[str, list[str]] = {}


def register(guard: Guard) -> None:
    """Called where the guard's module is imported. That the guard is known does
    not mean it will run here: see offences."""
    _GUARDS[guard.name] = guard


def _under_xdist() -> bool:
    return "PYTEST_XDIST_WORKER" in os.environ


def offences(name: str, repo: Path, session: pytest.Session) -> list[str]:
    """What the guard finds under ``repo``.

    A pass over this repository also serves the other guards selected in the
    session, for when they ask in this process. An xdist worker's session lists
    the tests of all the workers, so there a heavy guard is served only to its
    own module (--dist loadfile gives a file's tests to one worker): it runs in
    one worker, and a second file of light guards needs no second pass.

    Any other folder is a test's own sample, which may change between two
    calls: only the guard that asks runs, and nothing is kept."""
    asking = _GUARDS[name]
    if repo != REPO:
        return scan(repo, [asking])[name]
    if name not in _FOUND:
        selected = {getattr(item, "originalname", item.name) for item in session.items}
        _FOUND.update(scan(repo, [guard for guard in _GUARDS.values() if guard is asking or (
            guard.name in selected and guard.name not in _FOUND
            and (guard.module == asking.module or not guard.heavy or not _under_xdist()))]))
    return _FOUND[name]


def scan(repo: Path, guards: Iterable[Guard]) -> dict[str, list[str]]:
    """One walk and one parse of each file any of the guards wants: the
    offences by the guard's name. No tree outlives the pass: together they
    hold about 400 MB, which every later garbage collection would walk."""
    guards = list(guards)
    found: dict[str, list[str]] = {guard.name: [] for guard in guards}
    with without_gc():
        try:
            for number, path in enumerate(python_files(*(repo / root for root in ROOTS)), start=1):
                _visit(path, path.relative_to(repo).as_posix(), guards, found)
                if number % 100 == 0:
                    gc.collect()     # a tree pyflakes has checked points back at itself: it goes only here
        finally:
            _forget_parents()
            gc.collect()
    return found


def _visit(path: Path, rel: str, guards: list[Guard], found: dict[str, list[str]]) -> None:
    """One file; its tree is let go with this call."""
    if asking := [guard for guard in guards if guard.wants(rel)]:
        source, why = parse(path.read_bytes(), rel)
        for guard in asking:
            found[guard.name] += guard.broken(rel, why) if source is None else guard.visit(rel, source)


# Every node that has no fields: Python makes one object of each for the whole
# process, and all the trees share it.
_SHARED_SAMPLE = """
x = [-x, +x, ~x, not x, x and x, x or x]
x = [x + x, x - x, x * x, x / x, x // x, x % x, x ** x, x @ x, x << x, x >> x, x | x, x & x, x ^ x]
x = [x == x, x != x, x < x, x <= x, x > x, x >= x, x is x, x is not x, x in x, x not in x]
del x
"""


def shared_nodes() -> dict[type[ast.AST], ast.AST]:
    """These nodes by type. Only a parse gives them: ast.Load() is a new object."""
    return {type(node): node for node in every_node(ast.parse(_SHARED_SAMPLE)) if not node._fields}


def _forget_parents() -> None:
    """pyflakes writes on each node who its parent is. On a shared node that
    keeps the last tree checked, and through it the whole file, alive."""
    for node in shared_nodes().values():
        for name in [name for name in vars(node) if name.startswith("_pyflakes")]:
            delattr(node, name)


def python_files(*roots: Path) -> list[Path]:
    """The Python files under each root in turn, sorted; a root may be a file."""
    return [path for root in roots for path in ([root] if root.is_file() else sorted(root.rglob("*.py")))]


@contextmanager
def without_gc() -> Iterator[None]:
    """No garbage collection while the trees are built: every pass walks them
    and the imported backend, and frees next to nothing. What is alive now is
    set aside, so a gc.collect() inside is cheap."""
    enabled = gc.isenabled()
    gc.freeze()
    gc.disable()
    try:
        yield
    finally:
        gc.unfreeze()
        if enabled:
            gc.enable()
