"""The capture hooks run under the Python their tool finds first. A macOS app
started from the Dock finds the system's own, 3.9 (docs/running.md), and a
type union made at run time failed there: that turn was in no chat."""

from __future__ import annotations

import ast
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from backend import backup, hookshared, messagedb, msgledger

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
_LATER_CALLS = {"getLevelNamesMapping", "file_digest", "pairwise", "batched", "TaskGroup", "add_note", "bit_count"}
_LATER_WORDS = {"zip": {"strict"}, "dataclass": {"slots", "kw_only", "match_args", "weakref_slot"}, "field": {"kw_only"},
                "TemporaryDirectory": {"ignore_cleanup_errors", "delete"}, "write_text": {"newline"},
                **dict.fromkeys(("bisect", "bisect_left", "bisect_right", "insort"), {"key"})}
_TYPES = {"int", "str", "float", "bool", "bytes", "dict", "list", "tuple", "set", "frozenset", "object", "type",
          "UUID", "IO", "AST"}      # classes with a name in capitals, as a constant has


def named_modules(tree: ast.AST) -> set[Path]:
    """The backend's files a module names as text: the hooks load each by its path."""
    said = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.endswith(".py")}
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and getattr(call.func, "id", getattr(call.func, "attr", "")).endswith(("_module", "load_beside")):
            said |= {f"{a.value}.py" for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)}
    return {_BACKEND / name for name in said if "/" not in name and (_BACKEND / name).is_file()}


def _named_files() -> set[Path]:
    """The hooks, and what they load by path, and what that loads."""
    todo, seen = sorted(_HOOKS.glob("*.py")), set()
    while todo:
        path = todo.pop()
        if path not in seen:
            seen.add(path)
            todo += named_modules(ast.parse(path.read_text(encoding="utf-8")))
    return seen


def imported_modules() -> set[str]:
    """The backend's modules those import as a package, inside a function."""
    # It is imported inside a function of agentops/delivery.py, which a hook calls.
    found = {"backend.agentops.expiry_gate"}
    for path in _named_files():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("backend."):
                found.add(node.module)
            elif isinstance(node, ast.ImportFrom) and node.module == "backend":
                found |= {f"backend.{a.name}" for a in node.names}
            elif isinstance(node, ast.Import):
                found |= {a.name for a in node.names if a.name.startswith("backend.")}
    return found


def hook_files() -> list[Path]:
    """Every file of this repository that runs in a hook."""
    # What the imported modules import in turn, as Python itself finds it.
    asked = ("import importlib, sys; sys.path.insert(0, sys.argv[1])\nfor name in sys.argv[2:]: importlib.import_module(name)\n"
             "print(*[m.__file__ for n, m in list(sys.modules.items()) if n.split('.')[0] == 'backend' and m.__file__], sep='\\n')")
    done = subprocess.run([sys.executable, "-I", "-S", "-c", asked, str(_BACKEND.parent), *sorted(imported_modules())],
                          capture_output=True, text=True, encoding="utf-8", check=True, timeout=60)
    return sorted(_named_files() | {Path(line) for line in done.stdout.splitlines()})


def _is_type(node: ast.AST) -> bool:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        sides = (node.left, node.right)
        return all(map(_is_type, sides)) or any(isinstance(side, ast.Constant) and side.value is None for side in sides)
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
        if isinstance(node, ast.If) and getattr(node.test, "id", getattr(node.test, "attr", "")) == "TYPE_CHECKING":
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
        if "tomllib" in {getattr(node, "module", ""), *(a.name for a in getattr(node, "names", ()) if isinstance(a, ast.alias))}:
            found.append(f"{node.lineno}: import tomllib")
        if isinstance(node, ast.ImportFrom) and (later := {a.name for a in node.names if a.name in _LATER_CALLS
                                                           or a.name.startswith("SQLITE_") or a.name in _LATER.get(node.module or "", set())}):
            found.append(f"{node.lineno}: from {node.module} import {', '.join(sorted(later))}")
        if isinstance(node, ast.Attribute) and (node.attr in _LATER_CALLS or node.attr.startswith("SQLITE_")):
            found.append(f"{node.lineno}: {ast.unparse(node)}")
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            words = {k.arg for k in node.keywords}
            if words & _LATER_WORDS.get(name, set()):
                found.append(f"{node.lineno}: {name}({', '.join(sorted(w for w in words if w))}=)")
    return found


@pytest.mark.parametrize("source", [
    "def f(a: int | str): pass", "isinstance(1, int | str)", "from __future__ import annotations\nX = dict | None",
    "zip([1], [2], strict=True)", "from typing import ParamSpec", "X = UUID | None", "X = UUID | str", "sqlite3.SQLITE_BUSY", "from sqlite3 import SQLITE_BUSY", "from tomllib import loads", "import tomllib", "logging.getLevelNamesMapping()", "match 1:\n    case 1: pass"])
def test_the_check_sees_what_the_oldest_python_does_not_run(source: str):
    assert _too_new(source)


def test_the_check_lets_the_rest_pass():
    assert not _too_new("from __future__ import annotations\ndef f(a: int | None) -> dict | None:\n    return {1} | {2} and A | B")


def test_the_hooks_and_all_they_load_run_under_the_oldest_python():
    files = hook_files()
    names = {path.name for path in files}
    assert {"capture.py", "hookshared.py", "msgledger.py", "messagedb.py", "server_address.py", "turntimes.py", "setup_work.py",
            "agent_roles.py", "file_safety.py", "request_profile.py", "message_gate.py", "delivery.py", "expiry_gate.py"} <= names
    found = {str(path.relative_to(_REPO)): said for path in files if (said := _too_new(path.read_text(encoding="utf-8")))}
    assert not found


def _pythons() -> list[str]:
    """This one, and the older ones of the machine: on macOS the system's own.
    Without Apple's command line tools that is a stand-in that runs nothing."""
    found = {os.path.realpath(sys.executable): sys.executable}
    for name in ("/usr/bin/python3", shutil.which("python3.9"), shutil.which("python3.10")):
        if name and Path(name).exists() and os.path.realpath(name) not in found:
            try:
                asked = subprocess.run([name, "-c", f"import sys; sys.exit(sys.version_info < {_OLDEST})"], capture_output=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                continue
            if not asked.returncode:
                found[os.path.realpath(name)] = name
    return list(found.values())


@pytest.mark.parametrize("python", _pythons(), ids=lambda path: Path(path).name)
def test_a_turn_is_recorded_under_each_python_of_the_machine(tmp_path: Path, python: str):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    session = "99990000-3333-4444-5555-666677778888"
    # Nothing of this machine's own: not its server, its logs or its tools' folders.
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "SP_PORT": "9", "SP_SANDBOX": "1",
           "SP_LOG_DIR": str(tmp_path / "logs"), "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1"}

    def hook(**event: str) -> str:
        done = subprocess.run([python, str(_HOOKS / "claude-code-capture.py"), "--project", "DEMO", "--data-root", str(root)],
                              input=json.dumps({"session_id": session, "cwd": str(tmp_path), "transcript_path": "", **event}),
                              text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=60, env=env)
        assert "capture failed" not in done.stdout + done.stderr and not done.returncode, done.stdout + done.stderr
        return done.stdout

    hook(hook_event_name="UserPromptSubmit", prompt="The prompt #task")
    hook(hook_event_name="Stop", last_assistant_message="The answer")
    assert "block" in hook(hook_event_name="UserPromptSubmit", prompt="#usage"), "its answer holds the server's address"
    for source in ("resume", "compact"):        # the agent's role is read here
        hook(hook_event_name="SessionStart", source=source)
    loads = ("import importlib, sys; sys.path[:0] = sys.argv[1:3]; import capture\nfor name in sys.argv[3:]:\n"
             "    importlib.import_module(name) if '.' in name else capture._backend_module(name)")
    named = named_modules(ast.parse((_HOOKS / "capture.py").read_text(encoding="utf-8")))
    subprocess.run([python, "-c", loads, str(_HOOKS), str(_BACKEND.parent), *sorted({path.stem for path in named} | imported_modules())],
                   check=True, timeout=60, env=env)
    # A log's time, as each tool writes it.
    asks = ("import sys; sys.path.insert(0, sys.argv[1]); import capture\n"
            "for name, read in (('hookshared', 'parse_iso_z'), ('membership_fold', '_when'), ('turntimes', '_parse')):\n"
            "    print(*(getattr(capture._backend_module(name), read)(f'2026-12-26T05:08:30{end}').microsecond for end in sys.argv[2:]))")
    done = subprocess.run([python, "-c", asks, str(_HOOKS), "", "Z", ".125Z", ".123456+11:00"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, env=env)
    assert done.stdout.split() == 3 * ["0", "0", "125000", "123456"], done.stderr
    # Another program writes the message base: said as busy, whatever Python tells of the error.
    with closing(sqlite3.connect(root / messagedb.NAME, isolation_level=None)) as writer:
        writer.execute("PRAGMA locking_mode = EXCLUSIVE")
        writer.execute("BEGIN EXCLUSIVE")
        asks = ("import sys; sys.path.insert(0, sys.argv[1]); import capture; base = capture.msgs.messagedb\ntry:\n"
                "    with base.connection(sys.argv[2], write=True, timeout=0): pass\n"
                "except base.LedgerBusy: print('busy')")
        done = subprocess.run([python, "-c", asks, str(_HOOKS), str(root)], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=60, env=env)
    assert done.stdout.strip() == "busy", done.stderr
    # And a damaged one is said to be damaged. SQLite tells that in other words than its code's own.
    # Spoiled in the file: the SQLite of macOS lets no one write its schema.
    base, said = root / messagedb.NAME, b"CREATE TABLE messages"
    whole = base.read_bytes()
    assert said in whole
    base.write_bytes(whole.replace(said, b"CREATE TABEL messages"))
    asks = ("import sys; sys.path.insert(0, sys.argv[1]); import capture; base = capture.msgs.messagedb\ntry:\n"
            "    with base.connection(sys.argv[2]) as db: db.execute('SELECT * FROM messages')\n"
            "except base.LedgerDamaged: print('damaged')")
    done = subprocess.run([python, "-c", asks, str(_HOOKS), str(root)], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60, env=env)
    assert done.stdout.strip() == "damaged", done.stderr
    chat = (root / "projects" / "DEMO" / "chats" / "cc-99990000" / "chat.md").read_text(encoding="utf-8")
    assert "The prompt #task" in chat and "The answer" in chat and "#usage" in chat
    errors = root / ".capture" / "errors.jsonl"
    assert not errors.exists(), errors.read_text(encoding="utf-8", errors="replace")


@pytest.mark.parametrize("words,code", sorted(messagedb._WORDS.items()))
def test_sqlites_words_tell_the_same_as_its_code(words: str, code: int):
    """The words are read only where Python does not tell the code."""
    told = sqlite3.OperationalError(words if words != "disk i/o error" else "disk I/O error")
    assert messagedb._code_of(told) == code
    told.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT        # an extended code, which holds the plain one
    assert messagedb._code_of(told) == sqlite3.SQLITE_BUSY == messagedb._BUSY


def test_the_codes_are_sqlites_own():
    names = ("BUSY", "LOCKED", "READONLY", "IOERR", "CORRUPT", "FULL", "CANTOPEN", "NOTADB")
    assert [getattr(messagedb, f"_{name}") for name in names] == [getattr(sqlite3, f"SQLITE_{name}") for name in names]


def _killed_writer(root: Path) -> None:
    subprocess.run([sys.executable, "-c", "import os, sqlite3, sys; db = sqlite3.connect(sys.argv[1]); "
                    "db.execute('CREATE TABLE left_behind (a)'); db.commit(); os._exit(0)", str(root / messagedb.NAME)],
                   check=True, timeout=60)
    assert (root / f"{messagedb.NAME}-wal").stat().st_size


def _sqlite_of_macos(monkeypatch, words: str) -> list[str]:
    """The system's own SQLite there, and a base in WAL mode that no other
    program has open. Answers how the base is opened from now on."""
    import urllib.request       # noqa: F401  Path.as_uri imports it, and on a Mac it wants a module that only a Mac has
    modes, connect = [], sqlite3.connect

    class Refused(sqlite3.Connection):
        def execute(self, *_a):
            raise sqlite3.OperationalError(words)

    def as_on_macos(name, **more):
        modes.append(str(name)[-2:])
        return connect(name, **more, factory=Refused) if modes[-1] == "ro" else connect(name, **more)

    monkeypatch.setattr(sqlite3, "connect", as_on_macos)
    monkeypatch.setattr(sys, "platform", "darwin")
    return modes


@pytest.mark.parametrize("words,opened", [
    ("unable to open database file", ["ro", "rw"]), ("attempt to write a readonly database", ["ro", "rw"]),
    ("database is locked", ["ro"])])
def test_the_base_is_read_where_sqlite_cannot_open_it_only_to_read(tmp_path: Path, monkeypatch, words: str, opened: list[str]):
    messagedb.initialize(tmp_path)
    (tmp_path / messagedb.RESTORE_LOCK).unlink(missing_ok=True)     # as in a folder that is being restored
    modes = _sqlite_of_macos(monkeypatch, words)
    if opened == ["ro"]:
        with pytest.raises(messagedb.LedgerBusy), messagedb.connection(tmp_path):
            pass
    else:
        with messagedb.connection(tmp_path) as db:
            assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
            with pytest.raises(sqlite3.OperationalError):
                db.execute("DELETE FROM messages")
        assert not (tmp_path / messagedb.RESTORE_LOCK).exists(), "a hook made the file that tells a restore is over"
    assert modes == opened


@pytest.mark.skipif(os.name == "nt", reason="fcntl.flock is POSIX only")
def test_a_read_on_macos_gives_way_to_a_restore_unless_it_is_inside(tmp_path: Path, monkeypatch):
    messagedb.initialize(tmp_path)
    _sqlite_of_macos(monkeypatch, "attempt to write a readonly database")

    def read() -> int:
        with messagedb.connection(tmp_path, timeout=0.1) as db:
            return db.execute("SELECT count(*) FROM messages").fetchone()[0]

    with ThreadPoolExecutor(1) as another:
        with msgledger.hook_restore_lock(tmp_path, timeout=1, exclusive=True):
            assert read() == 0, "the restore itself reads the base for its safety copy"
            with pytest.raises(messagedb.LedgerBusy):
                another.submit(read).result()
        with msgledger.hook_restore_lock(tmp_path, timeout=1):
            # A restore that waits has shut the gate, and waits for the one inside.
            with hookshared.lock_file(tmp_path / messagedb.RESTORE_GATE_LOCK, timeout_s=1) as (_, shut):
                assert shut and read() == 0
                with pytest.raises(messagedb.LedgerBusy):
                    another.submit(read).result()
        assert another.submit(read).result() == read() == 0


@pytest.mark.skipif(os.name == "nt", reason="fcntl.flock is POSIX only")
def test_a_backup_is_restored_with_its_safety_copy_on_macos(tmp_path: Path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    (root / "note.md").write_text("first", encoding="utf-8")
    made = backup.create(root, tmp_path / "copies", kind="manual", label="v1")
    (root / "note.md").write_text("second", encoding="utf-8")
    modes = _sqlite_of_macos(monkeypatch, "attempt to write a readonly database")
    _, safety = backup.restore_with_safety(tmp_path / "copies", made.name, root)
    assert (root / "note.md").read_text(encoding="utf-8") == "first" and safety.path is not None and "ro" in modes


@pytest.mark.parametrize("restore", [backup.restore, backup.restore_with_safety])
def test_what_a_killed_writer_left_beside_the_base_is_not_joined_to_the_restored_one(tmp_path: Path, restore):
    """SQLite would write the old -wal into whatever base stands beside it."""
    root = tmp_path / "data"
    root.mkdir()
    messagedb.initialize(root)
    made = backup.create(root, tmp_path / "copies", kind="manual", label="v1")
    _killed_writer(root)
    restore(tmp_path / "copies", made.name, root)
    with messagedb.connection(root) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='left_behind'").fetchone()


def test_the_base_takes_the_hooks_own_hookshared():
    asks = "import sys; sys.path.insert(0, sys.argv[1]); import capture; print(capture.msgs._shared is capture.shared is capture.msgs.messagedb.shared_files())"
    done = subprocess.run([sys.executable, "-c", asks, str(_HOOKS)], capture_output=True, text=True, encoding="utf-8", timeout=60,
                          env={**os.environ, "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.stdout.split() == ["True"], done.stderr


@pytest.mark.parametrize("python", _pythons(), ids=lambda path: Path(path).name)
@pytest.mark.parametrize("left", ["closed", "killed"])
@pytest.mark.parametrize("refuses", [False, pytest.param(True, marks=pytest.mark.skipif(os.name == "nt", reason="fcntl.flock is POSIX only"))])
def test_each_python_reads_the_base_whatever_its_last_writer_left(tmp_path: Path, python: str, left: str, refuses: bool):
    """``refuses``: a hook loads the base by path, and SQLite does as that of macOS."""
    messagedb.initialize(tmp_path)
    if left == "killed":
        _killed_writer(tmp_path)
    # Path.as_uri imports it from Python 3.13 on, and on a Mac it wants a module that only a Mac has.
    as_macos = ("import urllib.request\n"
                "connect = sqlite3.connect\n"
                "class Refused(sqlite3.Connection):\n"
                "    def execute(self, *a): raise sqlite3.OperationalError('attempt to write a readonly database')\n"
                "sqlite3.connect = lambda name, **k: connect(name, **k, factory=Refused) if name.endswith('ro') else connect(name, **k)\n"
                "sys.platform = 'darwin'\n")
    asks = ("import sys; sys.path.insert(0, sys.argv[1]); import capture, sqlite3\n" + (as_macos if refuses else "") +
            "with capture.msgs.messagedb.connection(sys.argv[2]) as db:\n"
            "    print(db.execute(\"SELECT count(*) FROM sqlite_master WHERE name IN ('messages', 'left_behind')\").fetchone()[0])")
    done = subprocess.run([python, "-c", asks, str(_HOOKS), str(tmp_path)], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60, env={**os.environ, "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.stdout.split() == ["2" if left == "killed" else "1"], done.stderr
