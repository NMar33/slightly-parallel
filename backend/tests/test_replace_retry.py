"""Every replace of a data file waits out Windows (tk_2955423b): there a file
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

REPO = Path(__file__).resolve().parents[2]

# The only raw replaces left, each with its reason.
ALLOWED = {
    # The patient replace itself.
    ("backend/backend/hookshared.py", "replace_file"),
    # Relative to an open directory (dir_fd): reached only where os.rename
    # supports dir_fd, which Windows does not; there the folder is written
    # by path through the patient replace.
    ("backend/backend/terminal_diagnostics.py", "_write_at"),
}


def _raw_replaces(path: Path):
    """(innermost function, line) of each raw replace in a file."""
    found = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.functions = ["<module>"]

        def visit_FunctionDef(self, node):  # noqa: N802 - the ast hook
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

        def visit_Call(self, node):  # noqa: N802
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "replace":
                target = func.value
                # os.replace(...), or path.replace(dst): one positional
                # argument (str.replace and datetime.replace take two, or keywords).
                if (isinstance(target, ast.Name) and target.id == "os") or (len(node.args) == 1 and not node.keywords):
                    found.append((self.functions[-1], node.lineno))
            self.generic_visit(node)

    Visitor().visit(ast.parse(path.read_text(encoding="utf-8")))
    return found


def test_every_data_file_replace_goes_through_the_patient_helper():
    found = set()
    for root in ("backend/backend", "scripts/hooks"):
        for path in sorted((REPO / root).rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            for function, line in _raw_replaces(path):
                found.add((rel, function, line))
    raw = {(rel, function) for rel, function, _ in found}
    assert raw <= ALLOWED, sorted(f"{rel}:{line} in {function}" for rel, function, line in found
                                  if (rel, function) not in ALLOWED)


class _HeldOpen:
    """os for hookshared, as on Windows with a reader holding each target
    open: the first ``fails`` replaces onto every destination refuse."""

    name = "nt"

    def __init__(self, fails: int) -> None:
        self.fails, self.refused, self._left = fails, 0, {}

    def replace(self, src, dst):
        key = os.fspath(dst)
        left = self._left.setdefault(key, self.fails)
        if left:
            self._left[key] = left - 1
            self.refused += 1
            raise PermissionError(13, "The process cannot access the file because it is being used", key)
        return os.replace(src, dst)

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.fixture
def held_open(monkeypatch):
    fake = _HeldOpen(fails=3)
    monkeypatch.setattr(hookshared, "os", fake)
    monkeypatch.setattr(hookshared, "WINDOWS_REPLACE_RETRY_DELAY_S", 0)
    return fake


def test_the_test_hub_entry_lands_past_a_reader(tmp_path, held_open):
    entry = tmp_path / "job.json"
    testhub.update(entry, status="queued")
    testhub.update(entry, status="running")
    assert json.loads(entry.read_text(encoding="utf-8")) == {"status": "running"}
    assert held_open.refused == 3  # the second write's target existed and was held


def test_the_autostart_record_lands_past_a_reader(tmp_path, held_open, monkeypatch):
    path = tmp_path / "autostart.json"
    monkeypatch.setattr(autostart, "_record_path", lambda root: path)
    autostart._write(tmp_path, {"files": ["/a"], "shortcuts": []})
    assert json.loads(path.read_text(encoding="utf-8"))["files"] == ["/a"]
    assert held_open.refused == 3


def test_a_compressed_log_lands_past_a_reader(tmp_path, held_open):
    log = tmp_path / "ultra.jsonl"
    log.write_text('{"event": "x"}\n', encoding="utf-8")
    ultralog._compress(log)
    assert gzip.decompress((tmp_path / "ultra.jsonl.gz").read_bytes()) == b'{"event": "x"}\n'
    assert not log.exists() and held_open.refused == 3


def test_a_backup_and_its_sidecar_land_past_a_reader(tmp_path, held_open):
    data = tmp_path / "data"
    (data / "projects").mkdir(parents=True)
    (data / "projects" / "note.md").write_text("kept\n", encoding="utf-8")
    archive = backup.create(data, tmp_path / "backups", kind="manual")
    assert archive.path.exists()
    assert (tmp_path / "backups" / (archive.name + backup.SIDECAR_SUFFIX)).exists()
    assert held_open.refused >= 6  # the archive and its sidecar, three each


def test_a_catalogue_version_lands_past_a_reader(data_root: Path, held_open):
    make_chat(data_root, "ALPHA", "cc-00000001", [("2026-11-01T09:00:00", "a question", "an answer")])
    store = ViewStore(data_root)
    store.rebuild()
    writer = dc.DiskCatalogue(store)
    assert writer.start()
    try:
        assert writer.write() == 1
    finally:
        writer.stop()
    assert dc.pointed(data_root) == 1 and (dc.folder(data_root) / "v000001" / "manifest.json").exists()
    assert held_open.refused >= 3


def test_without_the_patience_the_first_refusal_fails_the_write(tmp_path, held_open, monkeypatch):
    """The stand-in Windows refuses as the real one does: one attempt (what
    a raw os.replace makes) does not get through."""
    monkeypatch.setattr(hookshared, "WINDOWS_REPLACE_MAX_ATTEMPTS", 1)
    with pytest.raises(PermissionError):
        testhub.update(tmp_path / "job.json", status="queued")
