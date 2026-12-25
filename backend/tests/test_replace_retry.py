"""Every replace of a data file waits out Windows: there a file
another process holds open — a reader, an antivirus scan — refuses to be
replaced for a moment with PermissionError, where POSIX just swaps it. The
patient replace is hookshared.replace_file; a raw os.replace or
Path.replace beside it fails the write on the first refusal."""

from __future__ import annotations

import ast
import gzip
import json
import os
from pathlib import Path

import pytest

from backend import autostart, backup, hookshared, testhub, ultralog
from backend import disk_catalogue as dc
from backend.db import ViewStore
from tests.conftest import make_chat
from tests.source_scan import Guard, Source, offences, register

REPO = Path(__file__).resolve().parents[2]

# The only raw replaces left, each with its reason.
ALLOWED = {
    # The patient replace itself.
    ("backend/backend/hookshared.py", "replace_file"),
    # Relative to an open directory (dir_fd): reached only where os.rename
    # supports dir_fd, which Windows does not; there the folder is written
    # by path through the patient replace.
    ("backend/backend/terminal_diagnostics.py", "_write_at"),
    # The server's log cutting its full file, on the path of a line being
    # written: it never waits. A refused cut is not an error: the file stays
    # whole and the next line tries again (test_logbook).
    ("backend/backend/logbook.py", "_cut"),
}


def _is_raw_replace(node: ast.AST) -> bool:
    """os.replace(...), or path.replace(dst): one positional argument
    (str.replace and datetime.replace take two, or keywords)."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "replace"):
        return False
    target = node.func.value
    return (isinstance(target, ast.Name) and target.id == "os") or (len(node.args) == 1 and not node.keywords)


def _raw_replaces(source: Source) -> list[tuple[str, int]]:
    """(innermost function, line) of each raw replace in a file."""
    if not any(_is_raw_replace(node) for node in source.nodes(ast.Call)):
        return []
    found = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.functions = ["<module>"]

        def _in_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802 - the ast hook
            self._in_function(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # noqa: N802
            self._in_function(node)

        def visit_Call(self, node):  # noqa: N802
            if _is_raw_replace(node):
                found.append((self.functions[-1], node.lineno))
            self.generic_visit(node)

    Visitor().visit(source.tree)
    return found


def _offences(rel: str, source: Source) -> list[str]:
    return [f"{rel}:{line} in {function}" for function, line in _raw_replaces(source) if (rel, function) not in ALLOWED]


register(Guard("test_every_data_file_replace_goes_through_the_patient_helper", __name__,
               lambda rel: rel.startswith(("backend/backend/", "scripts/hooks/")), _offences))


def test_every_data_file_replace_goes_through_the_patient_helper(request: pytest.FixtureRequest):
    raw = offences("test_every_data_file_replace_goes_through_the_patient_helper", REPO, request.session)
    assert not raw, raw


def test_a_file_saved_with_a_byte_order_mark_is_scanned(request, tmp_path, monkeypatch):
    package = tmp_path / "backend" / "backend"
    package.mkdir(parents=True)
    (tmp_path / "scripts" / "hooks").mkdir(parents=True)
    (package / "store.py").write_text("import os\nos.replace(a, b)\n", encoding="utf-8-sig")
    monkeypatch.setattr("tests.test_replace_retry.REPO", tmp_path)
    with pytest.raises(AssertionError, match="store.py:2 in <module>"):
        test_every_data_file_replace_goes_through_the_patient_helper(request)


class _HeldOpen:
    """os for hookshared, as on Windows: a replace is refused while another
    process holds the file it touches — a reader holding the EXISTING target
    («target»), or an antivirus scanning the file just written («source»).
    Each replace call meets ``fails`` refusals, then lands; the next replace
    of the same file is held again."""

    name = "nt"

    def __init__(self, fails: int, held: str) -> None:
        self.fails, self.held, self.refused, self._left = fails, held, 0, {}

    def replace(self, src, dst):
        if self.held == "target" and not os.path.exists(dst):
            return os.replace(src, dst)  # a new name: nothing holds it
        key = os.fspath(dst if self.held == "target" else src)
        left = self._left.setdefault(key, self.fails)
        if left:
            self._left[key] = left - 1
            self.refused += 1
            raise PermissionError(13, "The process cannot access the file because it is being used", key)
        del self._left[key]  # landed: the next replace of this file is held again
        return os.replace(src, dst)

    def __getattr__(self, name):
        return getattr(os, name)


def _windows(monkeypatch, held: str) -> _HeldOpen:
    fake = _HeldOpen(fails=3, held=held)
    monkeypatch.setattr(hookshared, "os", fake)
    monkeypatch.setattr(hookshared, "WINDOWS_REPLACE_RETRY_DELAY_S", 0)
    return fake


@pytest.fixture
def reader_holds_the_target(monkeypatch):
    return _windows(monkeypatch, "target")


@pytest.fixture
def scanner_holds_the_new_file(monkeypatch):
    return _windows(monkeypatch, "source")


def test_the_test_hub_entry_is_replaced_past_a_reader(tmp_path, reader_holds_the_target):
    entry = tmp_path / "job.json"
    testhub.update(entry, status="queued")  # created: nothing held
    assert reader_holds_the_target.refused == 0
    testhub.update(entry, status="running")  # the existing entry, held by a reader
    testhub.update(entry, status="done")  # held again, lands again
    assert json.loads(entry.read_text(encoding="utf-8")) == {"status": "done"}
    assert reader_holds_the_target.refused == 6


def test_the_autostart_record_is_replaced_past_a_reader(tmp_path, reader_holds_the_target, monkeypatch):
    path = tmp_path / "autostart.json"
    monkeypatch.setattr(autostart, "_record_path", lambda root: path)
    autostart._write(tmp_path, {"files": ["/a"], "shortcuts": []})
    autostart._write(tmp_path, {"files": ["/b"], "shortcuts": []})
    assert json.loads(path.read_text(encoding="utf-8"))["files"] == ["/b"]
    assert reader_holds_the_target.refused == 3


def test_a_compressed_log_replaces_an_older_one_past_a_reader(tmp_path, reader_holds_the_target):
    log = tmp_path / "ultra.jsonl"
    (tmp_path / "ultra.jsonl.gz").write_bytes(gzip.compress(b"older\n"))
    log.write_bytes(b'{"event": "x"}\n')  # known bytes: text mode would write CRLF on Windows
    ultralog._compress(log)
    assert gzip.decompress((tmp_path / "ultra.jsonl.gz").read_bytes()) == b'{"event": "x"}\n'
    assert not log.exists() and reader_holds_the_target.refused == 3


def test_a_backup_and_its_sidecar_land_past_a_scanner(tmp_path, scanner_holds_the_new_file):
    """A backup never replaces an archive (a taken name moves on); what holds
    it on Windows is a scan of the file just written."""
    data = tmp_path / "data"
    (data / "projects").mkdir(parents=True)
    (data / "projects" / "note.md").write_text("kept\n", encoding="utf-8")
    archive = backup.create(data, tmp_path / "backups", kind="manual")
    assert archive.path.exists()
    assert (tmp_path / "backups" / (archive.name + backup.SIDECAR_SUFFIX)).exists()
    assert scanner_holds_the_new_file.refused >= 6  # the archive and its sidecar, three each


def test_a_catalogue_version_lands_past_a_scanner_and_its_pointer_past_a_reader(data_root: Path, monkeypatch):
    make_chat(data_root, "ALPHA", "cc-00000001", [("2026-11-01T09:00:00", "a question", "an answer")])
    store = ViewStore(data_root)
    store.rebuild()
    writer = dc.DiskCatalogue(store)
    assert writer.start()
    try:
        scanner = _windows(monkeypatch, "source")
        assert writer.write() == 1  # the version folder: a new name, just written
        assert scanner.refused >= 3
        make_chat(data_root, "ALPHA", "cc-00000001", [("2026-11-01T09:00:00", "a question", "an answer"),
                                                       ("2026-11-02T09:00:00", "another", "and its answer")])
        store.rebuild()
        reader = _windows(monkeypatch, "target")
        assert writer.write() == 2  # the pointer file exists and is read
        assert reader.refused >= 3
    finally:
        writer.stop()
    assert dc.pointed(data_root) == 2 and (dc.folder(data_root) / "v000002" / "manifest.json").exists()


def test_without_the_patience_the_first_refusal_fails_the_replace(tmp_path, reader_holds_the_target, monkeypatch):
    """The stand-in Windows refuses as the real one does: one attempt (what
    a raw os.replace makes) does not replace a file a reader holds."""
    entry = tmp_path / "job.json"
    testhub.update(entry, status="queued")
    monkeypatch.setattr(hookshared, "WINDOWS_REPLACE_MAX_ATTEMPTS", 1)
    with pytest.raises(PermissionError):
        testhub.update(entry, status="running")
    assert json.loads(entry.read_text(encoding="utf-8")) == {"status": "queued"}


# Train 42: sp.py loads autostart.py by path, with no package, and the
# relative import of replace_file failed there before any platform choice.
# Every module that sp.py or a hook loads by path must load so.

def _loaded_by_path() -> list[str]:
    import re
    names = set(re.findall(r'ROOT / "backend" / "backend" / "(\w+)\.py"', (REPO / "sp.py").read_text(encoding="utf-8")))
    for hook in (REPO / "scripts" / "hooks").glob("*.py"):
        names.update(re.findall(r'_backend_module\("(\w+)"\)', hook.read_text(encoding="utf-8")))
    return sorted(names)


def test_the_by_path_list_is_what_sp_and_the_hooks_load():
    names = _loaded_by_path()
    assert {"autostart", "diagnostics", "hookshared", "chatstore"} <= set(names), names


@pytest.mark.parametrize("name", _loaded_by_path())
def test_a_module_loaded_by_path_loads_without_its_package(name, tmp_path):
    import subprocess
    import sys
    code = ("import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('sp_{name}_alone', {str(REPO / 'backend' / 'backend' / (name + '.py'))!r})\n"
            "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\n"
            "assert 'backend' not in sys.modules, 'loaded through the package'\n")
    # -I: no current directory, no PYTHONPATH — the package is not importable.
    done = subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]


def test_sp_autostart_status_runs_through_sps_own_loader(tmp_path):
    import subprocess
    import sys
    code = ("import importlib.util, json, sys\n"
            f"spec = importlib.util.spec_from_file_location('sp_main', {str(REPO / 'sp.py')!r})\n"
            "sp = importlib.util.module_from_spec(spec); spec.loader.exec_module(sp)\n"
            "auto = sp.autostart_module()\n"
            f"print(json.dumps(auto.status(__import__('pathlib').Path({str(tmp_path)!r}))))\n"
            "print(auto.replace_file.__module__)\n")
    done = subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    status, helper = done.stdout.splitlines()[-2:]
    assert json.loads(status)["autostart"]["on"] is False
    assert helper == "sp_hookshared_for_autostart"
