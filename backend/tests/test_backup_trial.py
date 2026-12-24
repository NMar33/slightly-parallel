"""A backup is proved by restoring it: into a temporary folder, read as the dashboard reads."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from backend import backup
from backend.server import create_app


def _root_with_tasks(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    with TestClient(create_app(data_root=root, watch=False)) as c:
        for t in ("one", "two", "three"):
            assert c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "10:00", "project": "alpha",
                                              "agent_id": "operator", "title": t, "status": "todo"}).status_code == 201
    return root


def test_a_good_archive_restores_and_reads(tmp_path: Path) -> None:
    root = _root_with_tasks(tmp_path)
    dest = tmp_path / "backups"
    made = backup.create(root, dest, kind="manual", now=datetime(2026, 9, 25, 12, 0))
    got = backup.trial(dest, made.name)
    assert got["ok"], got["problems"]
    assert got["counts"]["task"] == 3
    assert backup.last_trial(dest)["name"] == made.name


def test_a_damaged_archive_fails_and_says_why(tmp_path: Path) -> None:
    root = _root_with_tasks(tmp_path)
    dest = tmp_path / "backups"
    made = backup.create(root, dest, kind="manual", now=datetime(2026, 9, 25, 12, 0))
    data = made.path.read_bytes()
    made.path.write_bytes(data[: len(data) // 2])          # a disk that lost the second half
    got = backup.trial(dest, made.name)
    assert not got["ok"] and got["problems"]
    assert backup.last_trial(dest)["ok"] is False


def test_a_python_without_the_unpack_filter_never_unpacks_unfiltered(tmp_path: Path, monkeypatch) -> None:
    """The trial fell back to a plain extractall, which writes a member
    named ../x wherever it points."""
    import tarfile

    root = _root_with_tasks(tmp_path)
    dest = tmp_path / "backups"
    made = backup.create(root, dest, kind="manual", now=datetime(2026, 9, 25, 12, 0))
    unfiltered: list[bool] = []

    def old_python(self, path=".", members=None, *, numeric_owner=False, **kw):
        if "filter" in kw:
            raise TypeError("extractall() got an unexpected keyword argument 'filter'")
        unfiltered.append(True)

    monkeypatch.setattr(tarfile.TarFile, "extractall", old_python)
    got = backup.trial(dest, made.name)
    assert unfiltered == []
    assert not got["ok"] and "3.11.4" in got["problems"][0]


def _hold_the_trial(monkeypatch) -> tuple[threading.Event, threading.Event]:
    """The trial stands still once it has unpacked; a restore unpacks as always."""
    held, release = threading.Event(), threading.Event()
    unpack = backup._extract

    def held_unpack(archive: Path, into: Path) -> Path:
        source = unpack(archive, into)
        if into.name.startswith("sp-trial-"):
            os.utime(into, (0, 0))  # as old as a trial that has run for hours
            held.set()
            assert release.wait(60)
        return source

    monkeypatch.setattr(backup, "_extract", held_unpack)
    return held, release


def test_an_archive_under_trial_outlives_prune_sweep_and_delete(tmp_path: Path, monkeypatch) -> None:
    root = _root_with_tasks(tmp_path)
    dest = tmp_path / "backups"
    now = datetime(2026, 9, 25, 12, 0)
    abandoned = dest / "sp-trial-abandoned"  # a trial of a server that was killed
    abandoned.mkdir(parents=True)
    os.utime(abandoned, (0, 0))
    due = [backup.create(root, dest, kind="auto", now=now - timedelta(days=d)) for d in (402, 401)]
    backup.create(root, dest, kind="auto", now=now)
    tried, other = due
    held, release = _hold_the_trial(monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        trial = pool.submit(backup.trial, dest, tried.name)
        try:
            assert held.wait(30)
            keep, drop = backup.plan_prune(backup.list_archives(dest), now, {"horizon_days": 30, "manual": 20})
            assert next(a for a in keep if a.name == tried.name).reasons == ["on trial"]
            assert [a.name for a in drop] == [other.name]
            gone = backup.prune(dest, now, {"horizon_days": 30, "manual": 20})
            assert other.name in gone and tried.name not in gone
            assert tried.path.exists() and len(list(dest.glob("sp-trial-*"))) == 1 and not abandoned.exists()
            waiting, wait = threading.Event(), backup._TRIAL_ENDED.wait

            def seen_wait(timeout: float | None = None) -> bool:
                waiting.set()
                return wait(timeout)

            monkeypatch.setattr(backup._TRIAL_ENDED, "wait", seen_wait)
            deleting = pool.submit(backup.delete, dest, tried.name)
            assert waiting.wait(30), "the delete did not wait for the trial"
            # While it waits, the lock is free for everyone else.
            assert backup.BUSY.acquire(timeout=30)
            backup.BUSY.release()
            assert not deleting.done() and tried.path.exists()
        finally:
            release.set()
        assert trial.result(30)["ok"]
        deleting.result(30)
    assert backup.find(dest, tried.name) is None


def test_a_restore_during_a_trial_leaves_the_trial_alone(tmp_path: Path, monkeypatch) -> None:
    """The page restores the same archive over the data while its trial still reads it, with the
    backups where a new install keeps them: inside the data folder."""
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    root = _root_with_tasks(tmp_path)
    dest = backup.backup_root_for(root)
    assert dest == root / "backups"
    made = backup.create(root, dest, kind="manual", now=datetime(2026, 9, 25, 12, 0))
    (root / "tasks.csv").unlink()
    archive = made.path.read_bytes()
    held, release = _hold_the_trial(monkeypatch)

    def unpacked() -> dict[str, bytes]:
        folder, = dest.glob("sp-trial-*")
        return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    with TestClient(create_app(data_root=root, watch=False)) as c, ThreadPoolExecutor(max_workers=2) as pool:
        trial = pool.submit(backup.trial, dest, made.name)
        try:
            assert held.wait(30)
            before = unpacked()
            assert before
            url = f"/api/backup/{made.name}/restore"
            restored = pool.submit(c.post, url, json={"confirm": made.name}).result(60)
            assert restored.status_code == 200, restored.text
            assert not trial.done()
            assert (root / "tasks.csv").exists(), "the restore did not put the data back"
            assert unpacked() == before and made.path.read_bytes() == archive
        finally:
            release.set()
        got = trial.result(30)
    assert got["ok"] and got["counts"]["task"] == 3, got
    checked = backup.last_trial(dest)
    assert checked is not None and checked["name"] == made.name and checked["ok"]


def test_trials_run_one_at_a_time(tmp_path: Path, monkeypatch) -> None:
    root = _root_with_tasks(tmp_path)
    dest = tmp_path / "backups"
    now = datetime(2026, 9, 25, 12, 0)
    first, second = (backup.create(root, dest, kind="manual", now=now + timedelta(hours=h)) for h in (0, 1))
    held, release = _hold_the_trial(monkeypatch)
    registered, on_trial = threading.Event(), backup.on_trial

    def seen(at: Path, name: str):
        if name == second.name:
            registered.set()
        return on_trial(at, name)

    monkeypatch.setattr(backup, "on_trial", seen)
    turn = _Watched(backup._TRIAL_TURN)
    monkeypatch.setattr(backup, "_TRIAL_TURN", turn)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(backup.trial, dest, first.name)
        try:
            assert held.wait(30)
            two = pool.submit(backup.trial, dest, second.name)
            assert registered.wait(30) and turn.refused.wait(30), "the second trial did not wait for its turn"
            assert len(list(dest.glob("sp-trial-*"))) == 1 and not two.done()
        finally:
            release.set()
        assert one.result(30)["ok"] and two.result(30)["ok"]
    assert backup.last_trial(dest)["name"] == second.name


class _Watched:
    """A lock that says when somebody had to wait for it."""

    def __init__(self, lock) -> None:
        self.lock, self.refused = lock, threading.Event()

    def __enter__(self) -> None:
        if not self.lock.acquire(blocking=False):
            self.refused.set()
            self.lock.acquire()

    def __exit__(self, *_exc) -> None:
        self.lock.release()


def test_a_pin_during_a_trial_does_not_fail_it_on_windows(tmp_path: Path, monkeypatch) -> None:
    """Windows refuses to open a file another thread is replacing: the read of the sidecar tries again."""
    from backend import file_safety

    root = _root_with_tasks(tmp_path)
    dest = tmp_path / "backups"
    made = backup.create(root, dest, kind="manual", now=datetime(2026, 9, 25, 12, 0))
    sidecar = made.path.with_name(made.name + backup.SIDECAR_SUFFIX)
    refusals, read = [PermissionError(13, "in use")], Path.read_text

    def shared(self, *args, **kwargs):
        if self == sidecar and refusals:
            raise refusals.pop()
        return read(self, *args, **kwargs)

    monkeypatch.setattr(file_safety, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(Path, "read_text", shared)
    found = backup.find(dest, made.name)
    assert not refusals and found is not None
    assert found.sidecar_state == "ok" and found.sha256 == made.sha256
