"""P01: an empty path field must never select the server's working directory.

The AST check covers direct expressions and a single same-block assignment,
including str() on the local name. It does not track conditional arms.
"""

import ast
from pathlib import Path

import pytest

from tests.source_scan import Guard, Source, offences, parsed_source, register

REPO = Path(__file__).resolve().parents[2]


def empty_fallback(node: ast.expr, locals_with_fallback: frozenset[str] | set[str] = frozenset()) -> bool:
    if isinstance(node, ast.Name):
        return node.id in locals_with_fallback
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "str" and len(node.args) == 1:
            return empty_fallback(node.args[0], locals_with_fallback)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get" and len(node.args) == 2:
            node = node.args[1]
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        node = node.values[-1]
    return isinstance(node, ast.Constant) and node.value == ""


def may_violate(source: Source) -> bool:
    """Some Path(...) in the file takes an empty fallback, or a name that gets
    one anywhere in the file: only then is it worth reading block by block."""
    args, names = [], set()
    for node in source.nodes(ast.Call):
        if node.args and "Path" in (getattr(node.func, "id", ""), getattr(node.func, "attr", "")):
            args.append(node.args[0])
    for node in source.nodes(ast.Assign, ast.AnnAssign):
        if node.value is not None and empty_fallback(node.value):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names |= {target.id for target in targets if isinstance(target, ast.Name)}
    return any(empty_fallback(arg, names) for arg in args)


def violations_in(source: Source) -> list[tuple[int, str]]:
    """(line, call) of each Path(...) over an empty fallback."""
    if not may_violate(source):
        return []
    tree = source.tree
    # A basename is lexical. It does not consult the working directory.
    basename_only = {n.value for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "name"}
    violations = []
    for parent in ast.walk(tree):
        for _, block in ast.iter_fields(parent):
            if not isinstance(block, list) or not block or not isinstance(block[0], ast.stmt):
                continue
            fallbacks = set()
            for stmt in block:
                for node in calls_in_statement(stmt):
                    if node in basename_only or not node.args:
                        continue
                    fn = node.func
                    if not ((isinstance(fn, ast.Name) and fn.id == "Path")
                            or (isinstance(fn, ast.Attribute) and fn.attr == "Path")):
                        continue
                    arg = node.args[0]
                    if empty_fallback(arg, fallbacks):
                        violations.append((node.lineno, ast.unparse(node)))
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            fallbacks.discard(target.id)
                            if stmt.value is not None and empty_fallback(stmt.value):
                                fallbacks.add(target.id)
    return violations


def calls_in_statement(stmt: ast.stmt):
    pending = list(ast.iter_child_nodes(stmt))
    while pending:
        node = pending.pop()
        if isinstance(node, ast.stmt):
            continue
        if isinstance(node, ast.Call):
            yield node
        pending.extend(ast.iter_child_nodes(node))


def _offences(rel: str, source: Source) -> list[str]:
    return [f"{rel}:{line}: {call}" for line, call in violations_in(source)]


register(Guard("test_no_empty_path_fields", __name__, lambda rel: rel.startswith("backend/backend/"), _offences))


def test_no_empty_path_fields(request: pytest.FixtureRequest) -> None:
    violations = offences("test_no_empty_path_fields", REPO, request.session)
    assert not violations, "\n".join(violations)


def test_a_file_saved_with_a_byte_order_mark_is_scanned(request, tmp_path: Path, monkeypatch) -> None:
    package = tmp_path / "backend" / "backend"
    package.mkdir(parents=True)
    (package / "field.py").write_text('x = Path("")\n', encoding="utf-8-sig")
    monkeypatch.setattr("tests.test_empty_path_fields.REPO", tmp_path)
    with pytest.raises(AssertionError, match="field.py:1: Path"):
        test_no_empty_path_fields(request)


def test_a_comment_ended_by_a_carriage_return_hides_nothing() -> None:
    source = "x = (Path # comment\r(row.get('p') or ''))"
    assert violations_in(parsed_source(source)) == [(1, "Path(row.get('p') or '')")]


def test_local_assignment_cannot_hide_the_empty_fallback() -> None:
    source = "def field(row):\n    name = row.get('path') or ''\n    return Path(name)\n"
    assert violations_in(parsed_source(source)) == [(3, "Path(name)")]


def test_str_of_a_local_with_an_empty_fallback() -> None:
    source = "def field(row):\n    raw = row.get('path') or ''\n    return Path(str(raw))\n"
    assert violations_in(parsed_source(source)) == [(3, "Path(str(raw))")]
