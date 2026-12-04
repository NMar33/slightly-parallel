"""P01: an empty path field must never select the server's working directory.

The AST check covers direct expressions and a single same-block assignment,
including str() on the local name. It does not track conditional arms.
"""

import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "backend"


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


def violations_in(source: str) -> list[tuple[int, str]]:
    tree = ast.parse(source)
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


def test_no_empty_path_fields() -> None:
    violations = [
        f"{path.relative_to(PACKAGE)}:{line}: {call}"
        for path in sorted(PACKAGE.rglob("*.py"))
        for line, call in violations_in(path.read_text(encoding="utf-8"))
    ]
    assert not violations, "\n".join(violations)


def test_local_assignment_cannot_hide_the_empty_fallback() -> None:
    source = "def field(row):\n    name = row.get('path') or ''\n    return Path(name)\n"
    assert violations_in(source) == [(3, "Path(name)")]


def test_str_of_a_local_with_an_empty_fallback() -> None:
    source = "def field(row):\n    raw = row.get('path') or ''\n    return Path(str(raw))\n"
    assert violations_in(source) == [(3, "Path(str(raw))")]
