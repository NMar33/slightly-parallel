"""Every chat folder's path comes from one place: backend/backend/chatstore.py.
A path built by hand elsewhere — ``root / "projects" /
p / "chats" / a``, a glob over ``projects/*/chats/*``, a project read off the
folder's depth — is what a later change of the layout would miss.

One hand-built path is allowed: the capture hook's ``_fallback_folder``, which
writes the turn when chatstore itself cannot be loaded."""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.source_scan import Guard, Source, offences, parsed_source, register

REPO = Path(__file__).resolve().parents[2]

# Every place of source_scan.ROOTS is scanned. Tests are not, nor the resolver
# itself.
EXEMPT_FILES = {"backend/backend/chatstore.py"}

# file → the functions in it that may build a chat path by hand. Exactly one
# entry, checked below: a second one is a second resolver.
ALLOWED: dict[str, tuple[str, ...]] = {
    "scripts/hooks/capture.py": ("_fallback_folder",),
}


def _docstrings(tree: ast.AST) -> set[int]:
    """ids of the string constants that are docstrings (the first statement
    of a module, class or function)."""
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                out.add(id(body[0].value))
    return out


def _is_chats(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == "chats"


# Calls that join path parts: a "chats" argument is a chat path built by hand.
PATH_CALLS = {"join", "joinpath", "Path", "PurePath", "PurePosixPath", "PureWindowsPath"}


class _StandInTemplateStr(ast.expr):
    """The node of t"…" for a Python before 3.14, which has none: the tests
    build their trees with it."""

    _fields = ("values",)
    values: list[ast.expr]


TemplateStr: type[_StandInTemplateStr] = getattr(ast, "TemplateStr", _StandInTemplateStr)


def _pieces(tree: ast.AST) -> set[int]:
    """ids of the string constants that are pieces of a built string: parts
    of an f-string or a template string, operands of a ``+``."""
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.JoinedStr, TemplateStr)):
            out |= {id(v) for v in node.values if isinstance(v, ast.Constant)}
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            out |= {id(v) for v in (node.left, node.right) if isinstance(v, ast.Constant)}
    return out


def _path_part(node: ast.AST) -> bool:
    """``<x>.parts[...]`` (or ``parts[...]`` kept in a name) or ``<x>.name``:
    a piece of a path, compared."""
    if isinstance(node, ast.Subscript):
        v = node.value
        return (isinstance(v, ast.Attribute) and v.attr == "parts") or (isinstance(v, ast.Name) and v.id == "parts")
    return isinstance(node, ast.Attribute) and node.attr == "name"


def _attr_chain(node: ast.AST, names: tuple[str, ...]) -> bool:
    """node is ``<x>.names[0].names[1]…`` read from the outside in."""
    for name in names:
        if not (isinstance(node, ast.Attribute) and node.attr == name):
            return False
        node = node.value
    return True


def _forms(node: ast.AST) -> Iterator[str]:
    """The hand-built forms this one node is; a string may still be a
    docstring or the page's route, which _Finder leaves out."""
    if isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, str) and ("/chats/" in v or "chats/*" in v or v.startswith("chats/") or v.endswith("/chats")):
            yield f"string {v!r}"
    elif isinstance(node, ast.Call):
        f = node.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        if name in PATH_CALLS and any(_is_chats(a) for a in node.args):
            yield f'{name}(…, "chats", …)'
    elif isinstance(node, ast.Compare):
        sides = [node.left, *node.comparators]
        if any(_is_chats(x) for x in sides) and any(_path_part(x) for x in sides):
            yield 'a path part compared with "chats"'
    elif isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Div) and (_is_chats(node.left) or _is_chats(node.right)):
            yield '/ "chats"'
    elif isinstance(node, ast.Attribute):
        if node.attr == "chats_dir":
            yield ".chats_dir"
        if node.attr == "name":
            v = node.value
            if isinstance(v, ast.Subscript) and isinstance(v.value, ast.Attribute) and v.value.attr == "parents" \
                    and isinstance(v.slice, ast.Constant) and v.slice.value == 2:
                yield ".parents[2].name"
            if _attr_chain(v, ("parent", "parent", "parent")):
                yield ".parent.parent.parent.name"
            elif _attr_chain(v, ("parent", "parent")):
                yield ".parent.parent.name"


class _Finder(ast.NodeVisitor):
    def __init__(self, docstrings: set[int], pieces: set[int]) -> None:
        self.docstrings = docstrings
        self.pieces = pieces
        self.stack: list[str] = []
        self.found: list[tuple[int, str, str]] = []   # (line, what, enclosing function)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def _left_out(self, node: ast.AST) -> bool:
        # A bare "/chats" is the page's route; as a piece of a built string,
        # or longer ("…/chats"), it is the folder.
        return id(node) in self.docstrings or (
            isinstance(node, ast.Constant) and node.value == "/chats" and id(node) not in self.pieces)

    def generic_visit(self, node: ast.AST) -> None:
        for what in _forms(node):
            if not self._left_out(node):
                self.found.append((getattr(node, "lineno", 0), what, self.stack[-1] if self.stack else ""))
        super().generic_visit(node)


def violations(source: Source) -> list[tuple[int, str, str]]:
    """Every hand-built chat path in the file: (line, what, the function it is in)."""
    # A docstring or a function's name matters only where a form is found.
    if not any(True for node in source.nodes(ast.Constant, ast.Call, ast.Compare, ast.BinOp, ast.Attribute)
               for _ in _forms(node)):
        return []
    finder = _Finder(_docstrings(source.tree), _pieces(source.tree))
    finder.visit(source.tree)
    return finder.found


def _scanned(rel: str) -> bool:
    return rel not in EXEMPT_FILES and not {"tests", "node_modules"} & set(rel.split("/"))


def _offences(rel: str, source: Source) -> list[str]:
    allowed = ALLOWED.get(rel, ())
    return [f"{rel}:{line} {what}" + (f" (in {func})" if func else "")
            for line, what, func in violations(source) if func not in allowed]


register(Guard("test_no_chat_path_is_built_outside_chatstore", __name__, _scanned, _offences))


def test_no_chat_path_is_built_outside_chatstore(request: pytest.FixtureRequest) -> None:
    bad = offences("test_no_chat_path_is_built_outside_chatstore", REPO, request.session)
    assert not bad, "chat paths built by hand; use backend/backend/chatstore.py:\n" + "\n".join(bad)


def test_the_allow_list_is_the_one_fallback_and_it_exists() -> None:
    assert ALLOWED == {"scripts/hooks/capture.py": ("_fallback_folder",)}, \
        "one hand-built chat path is allowed, the hook's fallback; a second entry is a second resolver"
    # Its own parse on purpose: here a capture.py that does not parse must fail, not be skipped.
    tree = ast.parse((REPO / "scripts/hooks/capture.py").read_text(encoding="utf-8"))
    names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert "_fallback_folder" in names, "capture._fallback_folder is gone: the allow-list names nothing"


def test_a_file_saved_with_a_byte_order_mark_is_scanned(request, tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "tool.py").write_text('x = root / "chats"\n', encoding="utf-8-sig")
    (tmp_path / "sp.py").write_text("", encoding="utf-8")
    monkeypatch.setattr("tests.test_chat_paths_guard.REPO", tmp_path)
    with pytest.raises(AssertionError, match="scripts/tool.py:1 "):
        test_no_chat_path_is_built_outside_chatstore(request)


@pytest.mark.parametrize("source", [
    b"# -*- coding: latin-1 -*-\r# caf\xe9\rx = root / 'chats'\r",
    b"# caf\xe9\n# -*- coding: latin-1 -*-\nx = root / 'chats'\n",
], ids=["line ends of a carriage return", "a comment before the encoding"])
def test_a_file_in_a_declared_encoding_is_scanned(request, tmp_path: Path, monkeypatch, source: bytes) -> None:
    """Python runs both files; tokenize.open refuses them."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "tool.py").write_bytes(source)
    monkeypatch.setattr("tests.test_chat_paths_guard.REPO", tmp_path)
    with pytest.raises(AssertionError, match="scripts/tool.py:3 "):
        test_no_chat_path_is_built_outside_chatstore(request)


@pytest.mark.parametrize(("source", "last"), [
    ('t"{root}/ch" t"ats/a"', "/chats/a"), ('t"{root}/ch" t"ats"', "/chats"),
    ('t"{root}/chats"', "/chats"), ('t"{root}/projects/{p}/chats"', "/chats"),
], ids=["joined inside", "joined at the end", "at the end", "after two values"])
def test_joined_template_strings_are_seen(source: str, last: str) -> None:
    """Python 3.14 makes one constant of joined pieces; an older Python gets
    the same tree, with a stand-in for the node it lacks."""
    if sys.version_info >= (3, 14):
        got = parsed_source(f"x = {source}\n")
    else:
        got = parsed_source("x = 1\n")
        assign = got.tree.body[0]
        assert isinstance(assign, ast.Assign)
        template = TemplateStr()
        template.values = [ast.Constant(last)]
        assign.value = template
    assert [what for _line, what, _func in violations(got)] == [f"string {last!r}"]


def test_the_guard_sees_each_form() -> None:
    seeded = {
        "string /chats/": 'x = root.glob("projects/*/chats/a/meta.json")\n',
        "string chats/*": 'x = "chats/*"\n',
        "f-string": 'x = root.glob(f"projects/*/chats/{a}/meta.json")\n',
        "div right": 'x = root / "projects" / p / "chats"\n',
        "div left": 'x = "chats" / p\n',
        "chats_dir": "x = pf.chats_dir\n",
        "parents[2]": "x = meta.parents[2].name\n",
        "parent x3": "x = p.parent.parent.parent.name\n",
        "parent x2": "x = folder.parent.parent.name\n",
        "os.path.join": 'x = os.path.join(root, "projects", p, "chats", a)\n',
        "Path(...)": 'x = Path(root, "projects", p, "chats", a)\n',
        "PurePath(...)": 'x = PurePath("projects", p, "chats")\n',
        "joinpath": 'x = root.joinpath("projects", p, "chats", a)\n',
        "concat": 'x = str(root) + "/projects/" + p + "/chats"\n',
        "f-string tail": 'x = f"{root}/projects/{p}/chats"\n',
        "string tail": 'x = "projects/alpha/chats"\n',
        "chats/ head": 'x = "chats/" + a\n',
        "f-string head": 'x = f"chats/{a}/meta.json"\n',
        "parts[2]": 'x = rel.parts[2] == "chats"\n',
        "parts reversed": 'x = "chats" != rel.parts[-2]\n',
        "parts kept": 'parts = rel.parts\nx = len(parts) >= 3 and parts[2] == "chats"\n',
        "name compared": 'x = p.parent.name == "chats"\n',
        # Spellings the text does not show as one word.
        "joined literals": 'x = root / p / ("ch"  # the\n    r"ats")\n',
        "joined triple": 'x = p / ("""ch""" \'ats\')\n',
        "joined over an empty": 'x = p / ("c" "" "hats")\n',
        "joined after a comment ended by CR": 'x = ("ch" # comment\r"ats/")\n',
        "joined after a # in a string": 'x = f("#", p / "ch"\n      "ats")\n',
        "joined f-string": 'x = f"{root}/ch" "ats/a"\n',
        "continued literal": 'x = "ch\\\nats/" + a\n',
        "hex escape": 'x = p / "\\x63hats"\n',
        "octal escape": 'x = p / "\\143hats"\n',
        "unicode escape": 'x = p / "\\u0063hats"\n',
        "named escape": 'x = p / "\\N{LATIN SMALL LETTER C}hats"\n',
        "wide letters": "x = pf.\uff43hats_dir\n",
        "parents over lines": "x = (meta.parents  # up\n     [2].name)\n",
        "parent over lines": "x = ((folder.parent)\n     .parent.name)\n",
    }
    for what, src in seeded.items():
        assert violations(parsed_source(src)), f"the guard misses: {what}"
    # Not caught: docstrings, the word in other places, a shorter climb.
    clean = ('"""Lives at projects/<p>/chats/<agent>/."""\n'
             'def f():\n    """Reads projects/*/chats/*."""\n    return {"chats": 1}["chats"]\n'
             'x = p.parent.name\ny = p.parents[1].name\nz = "/chats"\n'
             'etag_for(key, store, "tasks", "chats")\narea = "chats" if kind == "chats" else "rest"\n')
    assert violations(parsed_source(clean)) == []
    # The function a hit sits in is named, for the allow-list.
    named = parsed_source('def _fallback_folder(r, p, a):\n    return r / "projects" / p / "chats" / a\n')
    assert violations(named)[0][2] \
        == "_fallback_folder"
