"""The process table on Linux comes from one ``ps`` run (terminal_limit._ps_parents)."""

import os
import subprocess
import sys

import psutil
import pytest

from backend import request_profile, terminal_limit, ultralog

# The real reader: conftest replaces the module's name for tests that fake psutil's table.
_real_ps = terminal_limit._ps_parents

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the ps reader is Linux's")


@linux
def test_ps_reads_the_same_parents_as_psutil() -> None:
    table = _real_ps()
    assert table is not None
    assert table[os.getpid()] == os.getppid()
    snapshot = psutil._ppid_map()
    # Processes come and go between the two reads: the long-lived ones agree.
    common = [pid for pid in (1, os.getpid(), os.getppid()) if pid in snapshot and pid in table]
    assert common and all(table[pid] == snapshot[pid] for pid in common)


@linux
def test_the_reader_is_not_in_its_own_table(monkeypatch) -> None:
    readers: list[int] = []
    real_popen = subprocess.Popen

    def recorded(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        readers.append(child.pid)
        return child

    monkeypatch.setattr(subprocess, "Popen", recorded)
    table = _real_ps()
    assert table is not None and readers
    # Other children of this test process may run (other tests' shells):
    # only the reader's own pid must be missing.
    assert readers[-1] not in table


@linux
def test_without_ps_the_table_comes_from_psutil(monkeypatch) -> None:
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(subprocess, "Popen", missing)
    assert _real_ps() is None
    monkeypatch.setattr(terminal_limit, "_ps_parents", _real_ps)
    assert terminal_limit._process_parents()[os.getpid()] == os.getppid()


def test_other_systems_keep_psutil(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(terminal_limit, "_ps_parents", lambda: called.append(1))
    monkeypatch.setattr(psutil, "_ppid_map", lambda: {11: 1}, raising=False)
    assert terminal_limit._process_parents() == {11: 1}
    assert called == []


@linux
def test_a_read_of_the_whole_table_is_one_stage_with_its_ps(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(terminal_limit, "_ps_parents", _real_ps)
    monkeypatch.setattr(request_profile, "FOLD_BELOW_MS", 0)
    tables = []

    @request_profile.start_job
    def display() -> None:
        processes = terminal_limit.DisplayProcesses()
        tables.extend((processes.children, processes.children))

    with ultralog.Recorder(tmp_path) as recorder, ultralog.configured(recorder):
        display()
    assert os.getpid() in tables[0][os.getppid()] and tables[1] is tables[0]
    found = list(ultralog.read(tmp_path))
    stage, = [row for row in found if row.get("work_kind") == "stage"]
    ran, = [row for row in found if row["kind"] == "subprocess" and row["phase"] == "exit"]
    assert (stage["owner"], ran["executable"], ran["work"]) == ("backend.terminal_limit:_process_parents", "ps", stage["work"])
    assert stage["ms"] >= ran["ms"] > 0
