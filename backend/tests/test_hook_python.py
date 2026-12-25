"""The capture hooks run under the Python their tool finds first. A macOS app
started from the Dock finds the system's own, 3.9 (docs/running.md), and a
type union made at run time failed there: that turn was in no chat."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from backend import messagedb

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "scripts" / "hooks"
_BACKEND = _REPO / "backend" / "backend"
_OLDEST = (3, 9)
#: What the standard library got after it, by the module it is imported from.
_LATER = {
    "typing": {"ParamSpec", "Concatenate", "TypeAlias", "TypeGuard", "Self", "Never", "LiteralString", "NotRequired", "Required",
               "assert_never", "assert_type", "reveal_type", "Unpack", "TypeVarTuple", "override", "dataclass_transform"},
    "enum": {"StrEnum"}, "datetime": {"UTC"}, "itertools": {"pairwise", "batched"}, "types": {"NoneType", "UnionType"},
    "contextlib": {"chdir"}, "asyncio": {"timeout", "TaskGroup"}, "hashlib": {"file_digest"},
}
_TYPES = {"int", "str", "float", "bool", "bytes", "dict", "list", "tuple", "set", "frozenset", "object", "type"}


def _named_modules(tree: ast.AST) -> set[Path]:
    """The backend's files a module names as text: the hooks load each by its path."""
    said = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.endswith(".py")}
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and getattr(call.func, "id", getattr(call.func, "attr", "")).endswith(("_module", "load_beside")):
            said |= {f"{a.value}.py" for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)}
    return {_BACKEND / name for name in said if "/" not in name and (_BACKEND / name).is_file()}


def _imported_modules() -> set[str]:
    """The backend's modules a hook imports as a package, inside a function."""
    found = set()
    for hook in _HOOKS.glob("*.py"):
        for node in ast.walk(ast.parse(hook.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("backend."):
                found.add(node.module)
            elif isinstance(node, ast.ImportFrom) and node.module == "backend":
                found |= {f"backend.{a.name}" for a in node.names}
            elif isinstance(node, ast.Import):
                found |= {a.name for a in node.names if a.name.startswith("backend.")}
    return found


def _hook_files() -> list[Path]:
    todo, seen = sorted(_HOOKS.glob("*.py")), set()
    # And what those modules import in turn, as Python itself finds it.
    asked = ("import importlib, sys; sys.path.insert(0, sys.argv[1])\nfor name in sys.argv[2:]: importlib.import_module(name)\n"
             "print(*[m.__file__ for n, m in list(sys.modules.items()) if n.split('.')[0] == 'backend' and m.__file__], sep='\\n')")
    done = subprocess.run([sys.executable, "-I", "-S", "-c", asked, str(_BACKEND.parent), *sorted(_imported_modules())],
                          capture_output=True, text=True, encoding="utf-8", check=True, timeout=60)
    todo += [Path(line) for line in done.stdout.splitlines()]
    while todo:
        path = todo.pop()
        if path not in seen:
            seen.add(path)
            todo += _named_modules(ast.parse(path.read_text(encoding="utf-8")))
    return sorted(seen)


def _is_type(node: ast.AST) -> bool:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _is_type(node.left) and _is_type(node.right)
    if isinstance(node, ast.Subscript):
        return _is_type(node.value)
    if isinstance(node, ast.Constant):
        return node.value is None
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    return name in _TYPES or name[:1].isupper() and not name.isupper()


def _too_new(source: str) -> list[str]:
    """What the oldest Python of the hooks does not run, each with its line."""
    try:
        tree = ast.parse(source, feature_version=_OLDEST)
    except SyntaxError as exc:
        return [f"{exc.lineno}: {exc.msg}"]
    asides: set[int] = set()     # annotations that stay text, and what only a type checker reads
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and getattr(node.test, "id", "") == "TYPE_CHECKING":
            asides |= {id(n) for part in node.body for n in ast.walk(part)}
    if any(isinstance(n, ast.ImportFrom) and n.module == "__future__" and "annotations" in {a.name for a in n.names}
           for n in tree.body):
        for node in ast.walk(tree):
            for part in (getattr(node, "annotation", None), getattr(node, "returns", None)):
                asides |= {id(n) for n in ast.walk(part)} if part is not None else set()
    found = []
    for node in ast.walk(tree):
        if id(node) in asides:
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr) and _is_type(node):
            found.append(f"{node.lineno}: the union {ast.unparse(node)} is made at run time")
        if isinstance(node, ast.ImportFrom) and (later := _LATER.get(node.module or "", set()) & {a.name for a in node.names}):
            found.append(f"{node.lineno}: from {node.module} import {', '.join(sorted(later))}")
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            words = {k.arg for k in node.keywords}
            if name == "zip" and "strict" in words or name == "dataclass" and words & {"slots", "kw_only"}:
                found.append(f"{node.lineno}: {name}({', '.join(sorted(w for w in words if w))}=)")
    return found


@pytest.mark.parametrize("source", [
    "def f(a: int | str): pass", "isinstance(1, int | str)", "from __future__ import annotations\nX = dict | None",
    "zip([1], [2], strict=True)", "from typing import ParamSpec", "match 1:\n    case 1: pass"])
def test_the_check_sees_what_the_oldest_python_does_not_run(source: str):
    assert _too_new(source)


def test_the_check_lets_the_rest_pass():
    assert not _too_new("from __future__ import annotations\ndef f(a: int | None) -> dict | None:\n    return {1} | {2} and A | B")


def test_the_hooks_and_all_they_load_run_under_the_oldest_python():
    files = _hook_files()
    names = {path.name for path in files}
    assert {"capture.py", "hookshared.py", "msgledger.py", "messagedb.py", "server_address.py", "turntimes.py", "setup_work.py",
            "agent_roles.py", "file_safety.py", "request_profile.py"} <= names
    found = {str(path.relative_to(_REPO)): said for path in files if (said := _too_new(path.read_text(encoding="utf-8")))}
    assert not found


def _pythons() -> list[str]:
    """This one, and the older ones of the machine: on macOS the system's own."""
    found = {os.path.realpath(sys.executable): sys.executable}
    for name in ("/usr/bin/python3", shutil.which("python3.9"), shutil.which("python3.10")):
        if name and Path(name).exists():
            found.setdefault(os.path.realpath(name), name)
    return list(found.values())


@pytest.mark.parametrize("python", _pythons(), ids=lambda path: Path(path).name)
def test_a_turn_is_recorded_under_each_python_of_the_machine(tmp_path: Path, python: str):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    session = "99990000-3333-4444-5555-666677778888"

    def hook(**event: str) -> str:
        done = subprocess.run([python, str(_HOOKS / "claude-code-capture.py"), "--project", "DEMO", "--data-root", str(root)],
                              input=json.dumps({"session_id": session, "cwd": str(tmp_path), "transcript_path": "", **event}),
                              text=True, encoding="utf-8", capture_output=True, timeout=60)
        assert "capture failed" not in done.stdout + done.stderr and not done.returncode, done.stdout + done.stderr
        return done.stdout

    hook(hook_event_name="UserPromptSubmit", prompt="The prompt #task")
    hook(hook_event_name="Stop", last_assistant_message="The answer")
    assert "block" in hook(hook_event_name="UserPromptSubmit", prompt="#usage"), "its answer holds the server's address"
    for source in ("resume", "compact"):        # the agent's role is read here
        hook(hook_event_name="SessionStart", source=source)
    loads = ("import importlib, sys; sys.path[:0] = sys.argv[1:3]; import capture\nfor name in sys.argv[3:]:\n"
             "    importlib.import_module(name) if '.' in name else capture._backend_module(name)")
    named = _named_modules(ast.parse((_HOOKS / "capture.py").read_text(encoding="utf-8")))
    subprocess.run([python, "-c", loads, str(_HOOKS), str(_BACKEND.parent), *sorted({path.stem for path in named} | _imported_modules())],
                   check=True, timeout=60)
    chat = (root / "projects" / "DEMO" / "chats" / "cc-99990000" / "chat.md").read_text(encoding="utf-8")
    assert "The prompt #task" in chat and "The answer" in chat and "#usage" in chat
    assert not (root / ".capture" / "errors.jsonl").exists()
