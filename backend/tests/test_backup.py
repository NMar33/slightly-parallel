"""Backups: the rotation ladder, the archive round trip, and the guards.

The rotation planner is pure, so it is tested against a synthetic year
rather than against the clock. Everything that touches the disk is tested
by making an archive and putting it back — a backup nobody has restored is
not known to be a backup.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Condition, Event

import pytest

from backend import backup, example
from tests.refusals import snapshot


@pytest.fixture(autouse=True)
def _no_env_backup_root(monkeypatch):
    """The operator's own SP_BACKUP_ROOT must never steer a test."""
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)


@pytest.fixture()
def client(client):
    client.headers.pop("X-SP-Via", None)
    return client


def _archive(at: datetime, kind: str = "auto", pinned: bool = False) -> backup.Archive:
    return backup.Archive(
        name=backup.archive_name(at, kind), at=at, kind=kind, pinned=pinned,
    )


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def test_name_round_trips_through_slightly_parallel_date_format():
    at = datetime(2026, 9, 7, 15, 18, 33)
    name = backup.archive_name(at, "manual")
    assert name == "2609-07-151833__manual"
    assert backup.parse_name(name) == (at, "manual")


@pytest.mark.parametrize("name", [
    "", "notes", "2609-07-151833", "2609-07-151833__weekly",
    "2609-07-1518__auto", "../../etc/passwd", "2699-99-999999__auto",
])
def test_names_that_are_not_ours_parse_to_nothing(name):
    assert backup.parse_name(name) is None


# ---------------------------------------------------------------------------
# The ladder
# ---------------------------------------------------------------------------


def test_a_year_of_daily_backups_leaves_a_restore_point_at_every_rung():
    """The operator asked for a day, 3 days, a week, 2 weeks, a month, 3 months."""
    now = datetime(2026, 9, 7, 12, 0)
    archives = [_archive(now - timedelta(days=d)) for d in range(365)]

    keep, drop = backup.plan_prune(archives, now)

    ages = sorted(int((now - a.at).total_seconds() // 86400) for a in keep)
    assert ages == [0, 2, 6, 13, 29, 89]
    assert [a.reasons[-1] for a in keep] == [
        "a day", "3 days", "a week", "2 weeks", "a month", "3 months",
    ]
    assert keep[0].reasons[0] == "newest"
    # Bounded whatever the history: six rungs, and the newest fills the first.
    assert len(keep) == 6
    assert len(drop) == len(archives) - len(keep)


def test_every_rung_is_still_fed_after_a_year_of_pruning_every_day():
    """The gap between two rungs must not eat the archive that has to cross it.

    A daily backup, rotated daily — the real duty cycle. Keeping the *newest*
    archive in each interval passes on day one and starves here: nothing ever
    survives long enough to reach the deep rungs.
    """
    start = datetime(2026, 1, 1, 12, 0)
    archives: list[backup.Archive] = []
    for day in range(400):
        now = start + timedelta(days=day)
        archives.append(_archive(now))
        archives, _ = backup.plan_prune(archives, now)

    now = start + timedelta(days=399)
    ages = sorted(int((now - a.at).total_seconds() // 86400) for a in archives)
    assert len(ages) == 6
    assert ages[0] == 0
    for low, high in ((1, 3), (3, 7), (7, 14), (14, 30), (30, 90)):
        assert any(low <= a < high for a in ages), f"nothing left in [{low}, {high})"


def test_nothing_survives_past_the_horizon():
    now = datetime(2026, 9, 7, 12, 0)
    archives = [_archive(now - timedelta(days=d)) for d in range(365)]
    keep, _ = backup.plan_prune(archives, now, {"horizon_days": 14})
    ages = [int((now - a.at).total_seconds() // 86400) for a in keep]
    assert max(ages) < 14 and len(keep) == 4


def test_a_horizon_past_three_months_keeps_a_point_that_far_back():
    """The setting goes to two years; every automatic backup older than three
    months was dropped however far it reached."""
    now = datetime(2026, 9, 7, 12, 0)
    archives = [_archive(now - timedelta(days=d)) for d in range(400)]
    keep, _ = backup.plan_prune(archives, now, {"horizon_days": 365})
    ages = sorted(int((now - a.at).total_seconds() // 86400) for a in keep)
    assert len(ages) == 7 and 300 <= ages[-1] < 365


def test_every_survivor_says_why_it_is_being_kept():
    now = datetime(2026, 9, 7, 12, 0)
    keep, _ = backup.plan_prune(
        [_archive(now - timedelta(days=d)) for d in range(120)], now
    )
    assert all(a.reasons for a in keep)
    assert keep[0].reasons == ["newest", "a day"]
    assert any("3 months" in a.reasons for a in keep)


def test_a_pin_overrules_the_ladder_on_an_automatic_archive_too():
    """The page offers Pin on every row; it has to mean something on each."""
    now = datetime(2026, 9, 7, 12, 0)
    doomed = _archive(now - timedelta(days=200))
    keep, drop = backup.plan_prune([_archive(now), doomed], now)
    assert doomed in drop

    doomed.pinned = True
    keep, drop = backup.plan_prune([_archive(now), doomed], now)
    assert doomed in keep and doomed.reasons == ["pinned"] and drop == []


def test_manual_backups_are_kept_by_count_and_a_pinned_one_forever():
    now = datetime(2026, 9, 7, 12, 0)
    old = _archive(now - timedelta(days=400), kind="manual", pinned=True)
    manuals = [_archive(now - timedelta(hours=h), kind="manual") for h in range(1, 20)]

    keep, drop = backup.plan_prune([old, *manuals], now, {"manual": 3})

    assert old in keep and "pinned" in old.reasons
    assert sum(1 for a in keep if a.kind == "manual" and not a.pinned) == 3
    assert len(drop) == 16


def test_an_archive_stamped_in_the_future_is_kept_not_reasoned_about():
    now = datetime(2026, 9, 7, 12, 0)
    ahead = _archive(now + timedelta(days=2))
    keep, drop = backup.plan_prune([ahead, _archive(now)], now)
    assert ahead in keep and drop == []


# ---------------------------------------------------------------------------
# Making one
# ---------------------------------------------------------------------------


@pytest.fixture()
def roots(tmp_path: Path) -> tuple[Path, Path]:
    data = tmp_path / "00-agents"
    (data / "projects" / "ALPHA").mkdir(parents=True)
    (data / "tasks.csv").write_text("id,title\ntk_1,Ship it\n", encoding="utf-8")
    (data / "tasks.csv.lock").write_text("", encoding="utf-8")
    (data / "projects" / "ALPHA" / "log.md").write_text("рекогниция\n", encoding="utf-8")
    (data / "empty_dir").mkdir()
    (data / "tour_shots").mkdir()
    (data / "tour_shots" / "overview.png").write_bytes(b"\x89PNG" + b"0" * 900)
    return data, backup.backup_root_for(data)


def test_the_archive_is_a_plain_tarball_under_one_top_directory(roots):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual", label="before the risky bit")

    assert dest == data / "backups"
    assert archive.path is not None and archive.path.exists()
    with tarfile.open(archive.path, "r:gz") as tar:
        names = tar.getnames()
    assert {n.split("/")[0] for n in names} == {"sp-data"}
    assert "sp-data/tasks.csv" in names
    assert "sp-data/projects/ALPHA/log.md" in names
    assert "sp-data/empty_dir" in names
    assert not any(n.endswith(".lock") for n in names), "lock files are not data"
    # Regenerable page photographs, two thirds of the archive by size.
    assert not any("tour_shots" in n for n in names)
    assert archive.label == "before the risky bit"
    assert archive.sha256 and archive.files == 2


def test_an_interrupted_archive_never_appears_in_the_listing(roots, monkeypatch):
    data, dest = roots
    backup.create(data, dest, kind="manual")

    boom = dest / (backup.archive_name(datetime(2026, 1, 1, 0, 0, 0), "auto")
                   + backup.ARCHIVE_SUFFIX + backup.PART_SUFFIX)
    boom.write_bytes(b"half an archive")

    assert [a.name for a in backup.list_archives(dest)] == [
        a.name for a in backup.list_archives(dest) if not a.name.startswith("2601")
    ]
    assert len(backup.list_archives(dest)) == 1


@pytest.mark.parametrize("phase", ["before_tar_complete", "before_sidecar", "during_sidecar", "before_publish"])
def test_retry_after_killing_backup_creation_produces_one_complete_archive(
    roots, tmp_path: Path, phase: str,
) -> None:
    data, dest = roots
    ready = tmp_path / "backup-stage"
    at = datetime(2026, 1, 1)
    label = "Before changing the backup layout"
    code = """
import sys
from datetime import datetime
from pathlib import Path

from backend import backup

data, dest, ready, phase, at, label = sys.argv[1:]


def stop(*args, **kwargs):
    Path(ready).touch()
    sys.stdin.buffer.read()
    raise AssertionError("interrupted backup creation was released")


if phase == "before_tar_complete":
    backup._add_whole = stop
elif phase == "before_sidecar":
    backup._write_sidecar = stop
else:
    replace = backup.replace_file
    expected_suffix = backup.SIDECAR_SUFFIX if phase == "during_sidecar" else backup.ARCHIVE_SUFFIX

    def stop_before_replace(source, target):
        if Path(target).name.endswith(expected_suffix):
            stop()
        return replace(source, target)

    backup.replace_file = stop_before_replace
backup.create(Path(data), Path(dest), kind="manual", now=datetime.fromisoformat(at), label=label)
"""
    command = [sys.executable, "-c", code, str(data), str(dest), str(ready), phase, at.isoformat(), label]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), child.poll()
        finally:
            child.kill()
            child.communicate(timeout=10)

    before_retry = backup.list_archives(dest)
    retried = backup.create(data, dest, kind="manual", now=at, label=label)
    listed = backup.list_archives(dest)
    assert before_retry == []
    assert [(item.name, item.label, item.sha256, item.sidecar_state) for item in listed] == [
        (retried.name, label, retried.sha256, "ok"),
    ]
    assert retried.sha256
    backup.clean_leftovers(dest, now=time.time() + backup.STALE_SECONDS + 1)
    assert sorted(p.name for p in dest.iterdir()) == sorted([
        retried.name + backup.ARCHIVE_SUFFIX,
        retried.name + backup.SIDECAR_SUFFIX,
    ])


def test_failed_backup_publish_cleans_sidecars_and_raises_backup_error(roots, monkeypatch) -> None:
    data, dest = roots
    at = datetime(2026, 1, 2)
    real_replace = backup.replace_file
    real_unlink = Path.unlink

    # Reservation OSError (read-only backup_root / ENOSPC) wraps into BackupError.
    with monkeypatch.context() as stuck:
        stuck.setattr(backup.os, "open", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("backup_root read-only")))
        with pytest.raises(backup.BackupError, match="could not write the archive"):
            backup.create(data, dest, kind="manual", now=at, label="slot fail")

    # Failure inside _write_sidecar removes <name>.json.part and <name>.tar.gz.part.
    def fail_sidecar_replace(source, target):
        if Path(target).name.endswith(backup.SIDECAR_SUFFIX):
            raise PermissionError("sidecar replace refused")
        return real_replace(source, target)

    with monkeypatch.context() as stuck:
        stuck.setattr(backup, "replace_file", fail_sidecar_replace)
        with pytest.raises(backup.BackupError, match="could not publish the archive"):
            backup.create(data, dest, kind="manual", now=at, label="sidecar fail")
    assert list(dest.iterdir()) == []

    # Locked .tar.gz.part failing both replace_file and part.unlink still removes
    # the published .json sidecar BEFORE releasing .tar.gz.part and raises BackupError.
    unlink_order: list[str] = []

    def fail_archive_replace(source, target):
        if Path(target).name.endswith(backup.ARCHIVE_SUFFIX):
            raise PermissionError("archive part held open")
        return real_replace(source, target)

    def fail_part_unlink(self: Path, *args, **kwargs):
        unlink_order.append(self.name)
        if self.name.endswith(backup.ARCHIVE_SUFFIX + backup.PART_SUFFIX):
            sidecar_beside = self.parent / (backup.archive_name(at, "manual") + backup.SIDECAR_SUFFIX)
            assert not sidecar_beside.exists()
            raise PermissionError("archive part still held open")
        return real_unlink(self, *args, **kwargs)

    with monkeypatch.context() as stuck:
        stuck.setattr(backup, "replace_file", fail_archive_replace)
        stuck.setattr(Path, "unlink", fail_part_unlink)
        with pytest.raises(backup.BackupError, match="could not publish the archive"):
            backup.create(data, dest, kind="manual", now=at, label="archive fail")
    assert [p.name for p in dest.iterdir()] == [backup.archive_name(at, "manual") + backup.ARCHIVE_SUFFIX + backup.PART_SUFFIX]
    retried = backup.create(data, dest, kind="manual", now=at, label="recovered")
    assert retried.name != backup.archive_name(at, "manual")
    assert [item.name for item in backup.list_archives(dest)] == [retried.name]


def test_two_processes_creating_backups_simultaneously_keep_distinct_archives_and_sidecars(
    roots, tmp_path: Path,
) -> None:
    data, dest = roots
    at = datetime(2026, 1, 3, 12, 0, 0)
    ready_a = tmp_path / "ready-a"
    ready_b = tmp_path / "ready-b"
    go = tmp_path / "go"
    worker = """
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from backend import backup

data, dest, ready, go, at, label, extra_file = sys.argv[1:]
Path(data, extra_file).write_text(label, encoding="utf-8")
Path(ready).touch()
deadline = time.monotonic() + 15
while not Path(go).exists() and time.monotonic() < deadline:
    time.sleep(0.005)
created = backup.create(Path(data), Path(dest), kind="manual", now=datetime.fromisoformat(at), label=label)
print(json.dumps({"name": created.name, "sha256": created.sha256, "label": created.label}))
"""
    cwd = Path(__file__).resolve().parents[1]
    tmp_a, tmp_b = tmp_path / "private-tmp-a", tmp_path / "private-tmp-b"
    tmp_a.mkdir()
    tmp_b.mkdir()
    env_a = {**os.environ, "TMPDIR": str(tmp_a), "TEMP": str(tmp_a), "TMP": str(tmp_a)}
    env_b = {**os.environ, "TMPDIR": str(tmp_b), "TEMP": str(tmp_b), "TMP": str(tmp_b)}
    proc_a = subprocess.Popen(
        [sys.executable, "-c", worker, str(data), str(dest), str(ready_a), str(go), at.isoformat(), "CLI backup", "cli.txt"],
        cwd=cwd, env=env_a, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    proc_b = subprocess.Popen(
        [sys.executable, "-c", worker, str(data), str(dest), str(ready_b), str(go), at.isoformat(), "Server backup", "srv.txt"],
        cwd=cwd, env=env_b, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 15
        while (not ready_a.exists() or not ready_b.exists()) and time.monotonic() < deadline:
            assert proc_a.poll() is None and proc_b.poll() is None
            time.sleep(0.01)
        assert ready_a.exists() and ready_b.exists()
        go.touch()
        out_a, err_a = proc_a.communicate(timeout=20)
        out_b, err_b = proc_b.communicate(timeout=20)
    finally:
        for p in (proc_a, proc_b):
            if p.poll() is None:
                p.kill()
                p.communicate(timeout=5)
    assert proc_a.returncode == 0, err_a
    assert proc_b.returncode == 0, err_b
    res_a, res_b = json.loads(out_a.strip()), json.loads(out_b.strip())
    assert res_a["name"] != res_b["name"]
    listed = {item.name: item for item in backup.list_archives(dest)}
    assert set(listed) == {res_a["name"], res_b["name"]}
    for res in (res_a, res_b):
        item = listed[res["name"]]
        assert item.sidecar_state == "ok"
        assert item.label == res["label"]
        assert item.sha256 == res["sha256"] and item.sha256
        report = backup.verify(dest, res["name"])
        assert report["ok"], report
        assert report["sha256"] == res["sha256"]
    assert not list(dest.glob("*.part"))


def test_a_listing_survives_losing_the_sidecar(roots):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    (dest / (archive.name + backup.SIDECAR_SUFFIX)).unlink()

    listed = backup.list_archives(dest)
    assert len(listed) == 1
    assert listed[0].name == archive.name and listed[0].bytes > 0
    assert listed[0].sha256 == "", "the checksum is what a lost sidecar costs"
    assert listed[0].sidecar_state == "missing"


@pytest.mark.parametrize("key", ["files", "source_bytes", "source_files", "source_mtime", "skipped_links"])
def test_malformed_sidecar_keeps_the_archive_available(roots, key):
    data, dest = roots
    now = datetime.now().replace(second=0, microsecond=0)
    archive = backup.create(data, dest, kind="auto", now=now - timedelta(days=400))
    backup.set_pinned(dest, archive.name, True)
    recent = backup.create(data, dest, kind="auto", now=now - timedelta(hours=8))
    sidecar = dest / (archive.name + backup.SIDECAR_SUFFIX)
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    payload[key] = "invalid number"
    damaged = json.dumps(payload).encode("utf-8")
    sidecar.write_bytes(damaged)

    listed = backup.list_archives(dest)
    assert [a.name for a in listed] == [recent.name, archive.name]
    assert listed[0].sha256 == recent.sha256
    fallback = listed[1]
    assert fallback.at == archive.at and fallback.kind == "auto" and fallback.bytes == archive.bytes
    assert fallback.sha256 == "" and fallback.pinned is None
    assert fallback.as_dict()["sidecar_state"] == "unreadable"
    assert backup.find(dest, archive.name) == fallback
    _, _, scheduled = backup.due_now(data, dest, now, 6)
    assert scheduled == listed
    assert archive.name not in backup.prune(dest, now)
    assert sidecar.read_bytes() == damaged
    assert backup.find(dest, archive.name) is not None


@pytest.mark.parametrize("empty", [False, True])
def test_rotation_keeps_an_archive_when_its_pin_is_unknown(roots, empty):
    data, dest = roots
    now = datetime.now()
    protected = backup.create(data, dest, kind="auto", now=now - timedelta(days=401))
    backup.set_pinned(dest, protected.name, True)
    unpinned = backup.create(data, dest, kind="auto", now=now - timedelta(days=400))
    newest = backup.create(data, dest, kind="auto", now=now - timedelta(hours=8))
    sidecar = dest / (protected.name + backup.SIDECAR_SUFFIX)
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    del payload["pinned"]
    sidecar.write_text(json.dumps({} if empty else payload), encoding="utf-8")

    assert backup.prune(dest, now) == [unpinned.name]
    assert [a.name for a in backup.list_archives(dest)] == [newest.name, protected.name]
    listed = backup.find(dest, protected.name)
    assert listed is not None and listed.pinned is None
    assert listed.sha256 == ("" if empty else protected.sha256)
    kept, _ = backup.plan_prune(backup.list_archives(dest), now)
    assert next(a for a in kept if a.name == protected.name).reasons == ["backup pin unknown"]
    assert listed.as_dict()["pinned"] is False


@pytest.mark.parametrize("action", ["pin-kept", "pin-dropped", "delete"])
def test_backup_mutations_wait_for_prune(roots, monkeypatch, action):
    data, dest = roots
    now = datetime.now()
    older = backup.create(data, dest, kind="auto", now=now - timedelta(days=401))
    newest = backup.create(data, dest, kind="auto", now=now - timedelta(days=400))
    planned, resume, waiting_or_done, finished = Event(), Event(), Event(), Event()
    busy, plan = backup.BUSY, backup.plan_prune

    class ObservedLock:
        def __enter__(self):
            if planned.is_set():
                waiting_or_done.set()
            return busy.__enter__()

        def __exit__(self, *args):
            return busy.__exit__(*args)

    def slow_plan(*args):
        result = plan(*args)
        planned.set()
        assert resume.wait(5)
        return result

    def mutate():
        try:
            if action == "delete":
                return backup.delete(dest, newest.name)
            target = older if action == "pin-dropped" else newest
            return backup.set_pinned(dest, target.name, True)
        finally:
            finished.set()
            waiting_or_done.set()

    monkeypatch.setattr(backup, "BUSY", ObservedLock())
    monkeypatch.setattr(backup, "plan_prune", slow_plan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pruning = pool.submit(backup.prune, dest, now)
        try:
            assert planned.wait(5)
            mutation = pool.submit(mutate)
            assert waiting_or_done.wait(5)
            assert not finished.is_set(), "the mutation finished before prune released the lock"
        finally:
            resume.set()
        assert pruning.result(timeout=5) == [older.name]
        if action == "pin-dropped":
            with pytest.raises(backup.BackupError, match="no such backup"):
                mutation.result(timeout=5)
            assert not (dest / (older.name + backup.SIDECAR_SUFFIX)).exists()
        else:
            mutation.result(timeout=5)

    after = backup.find(dest, newest.name)
    if action == "delete":
        assert after is None
    else:
        assert after is not None and after.pinned == (action == "pin-kept")


def test_a_backup_root_inside_the_data_root_is_refused(tmp_path):
    data = tmp_path / "00-agents"
    (data / "projects").mkdir(parents=True)
    with pytest.raises(backup.BackupError, match="inside the data root"):
        backup.create(data, data / "other", kind="manual")


# ---------------------------------------------------------------------------
# Proving one is good, and using it
# ---------------------------------------------------------------------------


def test_verify_catches_a_corrupted_archive(roots):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    assert backup.verify(dest, archive.name)["ok"] is True

    assert archive.path is not None
    archive.path.write_bytes(archive.path.read_bytes()[:-40] + b"\x00" * 40)
    report = backup.verify(dest, archive.name)
    assert report["ok"] is False
    assert any("checksum" in p for p in report["problems"])


def test_restore_puts_the_data_root_back_exactly(roots):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")

    (data / "tasks.csv").write_text("id,title\ntk_1,RUINED\n", encoding="utf-8")
    (data / "projects" / "ALPHA" / "log.md").unlink()
    (data / "garbage.csv").write_text("x\n", encoding="utf-8")

    report = backup.restore(dest, archive.name, data)

    assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Ship it\n")
    assert (data / "projects" / "ALPHA" / "log.md").read_text(
        encoding="utf-8") == "рекогниция\n"
    assert not (data / "garbage.csv").exists(), "restore replaces, it does not merge"
    assert report["files"] == 2


@pytest.mark.parametrize(("phase", "outcome"), [
    ("move-aside", "retry"), ("install", "retry"), ("install", "restart"), ("install", "conflict"),
    ("after-done", "restart"),
])
def test_retry_of_a_killed_restore_reuses_the_complete_safety_archive(roots, tmp_path, phase, outcome):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    working = "id,title\ntk_1,Keep the current work\n"
    (data / "tasks.csv").write_text(working, encoding="utf-8")
    ready = tmp_path / phase
    interrupted = """
import sys
from pathlib import Path
from backend import backup

data, dest, name, ready, phase = sys.argv[1:]
data, dest, ready = Path(data), Path(dest), Path(ready)
rename = Path.rename


def stop_after_move(path, target):
    result = rename(path, target)
    if (phase == "move-aside" and path == data / "tasks.csv") or (
        phase == "install" and Path(target) == data / "tasks.csv"
    ):
        ready.touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted restore was released")
    return result


def pause_cleanup(*args):
    ready.touch()
    sys.stdin.buffer.read()
    raise AssertionError("interrupted restore cleanup was released")


Path.rename = stop_after_move
if phase == "after-done":
    backup._discard_restore_work = pause_cleanup
backup.restore_with_safety(dest, name, data)
"""
    command = [sys.executable, "-c", interrupted, str(data), str(dest), archive.name, str(ready), phase]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
                          stdin=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 15
            while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists() and process.poll() is None
            assert (data / "tasks.csv").exists() == (phase != "move-aside")
        finally:
            process.kill()
            process.communicate(timeout=10)

    before_retry = {item.name for item in backup.list_archives(dest)}
    if outcome == "conflict":
        live_edit = "id,title\ntk_1,Written after the interrupted restore\n"
        (data / "tasks.csv").write_text(live_edit, encoding="utf-8")
        with pytest.raises(backup.BackupError, match="installed restore part changed"):
            backup.resume_pending_restore(data)
        assert (data / "tasks.csv").read_text(encoding="utf-8") == live_edit
        assert {item.name for item in backup.list_archives(dest)} == before_retry
        return
    if outcome == "restart":
        backup.resume_pending_restore(data)
        assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Ship it\n")
        assert not [path for path in dest.iterdir() if path.name.startswith(("sp-restore-", "sp-replaced-"))]
    report, safety = backup.restore_with_safety(dest, archive.name, data)
    assert report["name"] == archive.name
    assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Ship it\n")
    assert safety.name in before_retry
    assert {item.name for item in backup.list_archives(dest)} == before_retry
    assert safety.path is not None
    with tarfile.open(safety.path) as tar:
        held = tar.extractfile(f"{backup.ARCHIVE_ROOT}/tasks.csv")
        assert held is not None and held.read().decode().replace("\r\n", "\n") == working


def test_a_completed_restore_retry_checks_the_requested_archive_again(roots):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    assert archive.path is not None
    backup.restore_with_safety(dest, archive.name, data)
    archive.path.write_bytes(b"invalid archive")
    before = {item.name for item in backup.list_archives(dest)}
    with pytest.raises(backup.BackupError, match="archive .* has changed"):
        backup.restore_with_safety(dest, archive.name, data)
    assert {item.name for item in backup.list_archives(dest)} == before
    assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Ship it\n")


def test_restore_control_files_are_neither_exported_nor_installed(roots):
    data, dest = roots
    receipt_names = (".sp-restore-control.json", "..sp-restore-control.json.synthetic.tmp")
    for name in receipt_names:
        (data / name).write_text("local restore details", encoding="utf-8")
    assert {path.name for path, _ in backup.walk_source(data)}.isdisjoint(receipt_names)

    name = backup.archive_name(datetime(2026, 12, 8, 12), "manual")
    dest.mkdir()
    fixtures = dest / "check"
    fixtures.write_text("foreign restore details", encoding="utf-8")
    with tarfile.open(dest / (name + backup.ARCHIVE_SUFFIX), "w:gz") as archive:
        archive.add(data / "tasks.csv", arcname=f"{backup.ARCHIVE_ROOT}/tasks.csv")
        for candidate in receipt_names:
            archive.add(fixtures, arcname=f"{backup.ARCHIVE_ROOT}/{candidate}")
    backup.restore(dest, name, data)
    for candidate in receipt_names:
        assert (data / candidate).read_text(encoding="utf-8") == "local restore details"


def test_restore_reuses_its_receipt_when_the_data_parent_is_read_only(tmp_path, monkeypatch):
    parent = tmp_path / "restricted"
    data = parent / "data"
    data.mkdir(parents=True)
    dest = tmp_path / "archives"
    (data / "tasks.csv").write_text("id,title\ntk_1,Saved\n", encoding="utf-8")
    archive = backup.create(data, dest, kind="manual")
    (data / "tasks.csv").write_text("id,title\ntk_1,Later\n", encoding="utf-8")
    access = os.access
    # Keep the simulated restriction effective on Windows and under root.
    monkeypatch.setattr(os, "access", lambda path, mode: False if path == parent and mode == os.W_OK else access(path, mode))

    report, safety = backup.restore_with_safety(dest, archive.name, data)
    receipt = backup._restore_receipt(data)
    assert receipt.parent == data and receipt.is_file()
    assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Saved\n")
    backup.resume_pending_restore(data)
    retried, same = backup.restore_with_safety(dest, archive.name, data)
    assert retried == report and same.name == safety.name


def test_restore_is_refused_before_it_touches_anything(roots):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    assert archive.path is not None
    archive.path.write_bytes(b"not a tarball at all")

    with pytest.raises(backup.BackupError):
        backup.restore(dest, archive.name, data)
    assert (data / "tasks.csv").exists(), "the live data was not touched"


def test_restore_keeps_the_data_root_directory_itself(roots):
    """The running server watches this inode; swapping it out orphans the watch."""
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    before = data.stat().st_ino
    backup.restore(dest, archive.name, data)
    assert data.stat().st_ino == before


def test_restore_does_not_copy_and_delete_when_a_directory_rename_is_denied(roots, monkeypatch):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    project = data / "projects"
    live = project / "ALPHA" / "log.md"
    live.write_text("changes after the backup", encoding="utf-8")
    original_rename = os.rename
    original_rmtree = backup.shutil.rmtree

    def deny_rename(src, dst, *args, **kwargs):
        if Path(src) == project:
            raise PermissionError("simulated Windows sharing denial")
        return original_rename(src, dst, *args, **kwargs)

    def interrupted_removal(path, *args, **kwargs):
        if Path(path) == project:
            # The Windows copy/delete fallback can remove some files before
            # reaching a read-only Git object and raising PermissionError.
            live.unlink()
            raise PermissionError("simulated failure partway through deletion")
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(os, "rename", deny_rename)
    monkeypatch.setattr(backup.shutil, "rmtree", interrupted_removal)
    with pytest.raises(backup.BackupError, match="The data is as it was before"):
        backup.restore(dest, archive.name, data)

    assert live.read_text(encoding="utf-8") == "changes after the backup"
    assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Ship it\n")


def test_restore_reports_where_originals_remain_if_putting_them_back_is_denied(roots, monkeypatch):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    live = data / "tasks.csv"
    live.write_text("changes after the backup", encoding="utf-8")
    original_rename = os.rename

    def deny_putting_back(src, dst, *args, **kwargs):
        if Path(dst) == live:
            raise PermissionError("simulated destination sharing denial")
        return original_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", deny_putting_back)
    with pytest.raises(backup.BackupError, match="Not everything could be put back") as exc:
        backup.restore(dest, archive.name, data)

    [original] = dest.glob("sp-replaced-*/tasks.csv")
    assert original.read_text(encoding="utf-8") == "changes after the backup"
    assert str(original.parent) in str(exc.value)
    assert "The data is as it was before" not in str(exc.value)


def test_restore_stages_on_the_data_volume_when_archives_are_on_another(roots, monkeypatch):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    data_device = data.stat().st_dev
    original_stat = Path.stat
    original_rename = os.rename
    moves = []

    def other_volume(path, *args, **kwargs):
        info = original_stat(path, *args, **kwargs)
        if path == dest:
            values = list(info)
            values[2] = data_device + 1
            return os.stat_result(values)
        return info

    def record_move(source, target, *args, **kwargs):
        moves.append((Path(source), Path(target)))
        return original_rename(source, target, *args, **kwargs)

    (data / "tasks.csv").write_text("changes after the backup", encoding="utf-8")
    monkeypatch.setattr(Path, "stat", other_volume)
    monkeypatch.setattr(os, "rename", record_move)
    backup.restore(dest, archive.name, data)

    assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Ship it\n")
    assert moves and all(source.is_relative_to(data) and target.is_relative_to(data) for source, target in moves)
    assert not list(data.glob(".sp-restore-*"))


def test_restore_leaves_what_no_archive_holds_in_place(roots):
    """The tour's photographs, the machine's monitor and terminals and the
    lock files are not in the archive, nor in the safety archive a restore
    takes first: moved aside with the rest, they would be deleted for good."""
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    (data / "monitor").mkdir()
    (data / "monitor" / "monitor.sqlite").write_bytes(b"samples")
    (data / "terminal").mkdir()
    (data / "terminal" / "open.json").write_text("{}", encoding="utf-8")

    backup.restore(dest, archive.name, data)

    assert (data / "tour_shots" / "overview.png").read_bytes().startswith(b"\x89PNG")
    assert (data / "monitor" / "monitor.sqlite").read_bytes() == b"samples"
    assert (data / "terminal" / "open.json").exists()
    assert (data / "tasks.csv.lock").exists()
    assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Ship it\n")


def test_a_file_rewritten_while_it_is_archived_leaves_a_whole_archive(roots, monkeypatch):
    """An atomic write that lands between the header and the copy used to
    end the copy early, leave half a member in the stream and make every
    member after it unreadable."""
    if os.name == "nt":
        pytest.skip("Windows refuses to replace a file the archiver holds open; the writer waits instead (replace_file)")
    data, dest = roots
    (data / "zz_after.csv").write_text("id\nlast\n", encoding="utf-8")
    target = data / "tasks.csv"
    real = tarfile.TarFile.gettarinfo

    def rewrite_after_stat(self, name=None, arcname=None, fileobj=None):
        info = real(self, name, arcname, fileobj)
        if (arcname or "").endswith("/tasks.csv"):
            tmp = target.with_name("tasks.csv.tmp~")
            tmp.write_text("id\n", encoding="utf-8")     # shorter, then swapped in
            tmp.replace(target)
        return info

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", rewrite_after_stat)
    archive = backup.create(data, dest, kind="manual")
    monkeypatch.undo()

    assert backup.verify(dest, archive.name)["ok"] is True
    assert archive.path is not None
    with tarfile.open(archive.path, "r:gz") as tar:
        tasks = tar.extractfile("sp-data/tasks.csv")
        after = tar.extractfile("sp-data/zz_after.csv")
        assert tasks is not None and after is not None
        assert tasks.read().decode() == "id,title\ntk_1,Ship it\n", "the file as it was opened"
        assert after.read().decode() == "id\nlast\n"


def test_a_truncated_archive_is_refused_and_the_data_is_untouched(roots):
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    assert archive.path is not None
    raw = archive.path.read_bytes()
    archive.path.write_bytes(raw[: len(raw) // 2])
    (dest / (archive.name + backup.SIDECAR_SUFFIX)).unlink()   # no checksum to catch it

    with pytest.raises(backup.BackupError, match="will not read"):
        backup.restore(dest, archive.name, data)
    assert (data / "tasks.csv").read_text(encoding="utf-8").endswith("Ship it\n")
    assert not [p for p in dest.iterdir() if p.name.startswith("sp-")], "no staging left behind"


def test_the_command_line_prunes_with_the_operators_budget(roots):
    """scripts/backup.py is the cron path; pruning with the defaults there
    deleted the manual archives Settings said to keep."""
    import importlib.util

    from backend import app_settings

    data, dest = roots
    app_settings.save(data, {"backup.keep_manual": 12})
    start = datetime(2026, 3, 1, 9, 0, 0)
    for i in range(12):
        backup.create(data, dest, kind="manual", now=start + timedelta(minutes=i))

    script = Path(__file__).resolve().parents[2] / "scripts" / "backup.py"
    spec = importlib.util.spec_from_file_location("sp_backup_cli", script)
    assert spec is not None and spec.loader is not None
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli.main(["--root", str(data), "--dest", str(dest), "prune"]) == 0

    assert len(backup.list_archives(dest)) == 12


# ---------------------------------------------------------------------------
# The schedule
# ---------------------------------------------------------------------------


def test_two_backups_in_the_same_second_are_two_backups(roots):
    """A restore archives the state it is about to destroy, then reads the
    archive it is restoring — both inside one call, often one clock second."""
    data, dest = roots
    first = backup.create(data, dest, kind="manual", label="one")
    second = backup.create(data, dest, kind="manual", label="two")
    assert first.name != second.name
    assert {a.label for a in backup.list_archives(dest)} == {"one", "two"}


def test_the_schedule_needs_both_the_clock_and_a_change():
    now = datetime(2026, 9, 7, 12, 0)
    assert backup.due([], now, 6, 100.0)[0] is True

    last = _archive(now - timedelta(hours=2))
    last.source_mtime = 100.0
    assert backup.due([last], now, 6, 200.0) == (False, "next in 240 min")

    stale = _archive(now - timedelta(hours=7))
    stale.source_mtime = 100.0
    assert backup.due([stale], now, 6, 100.0)[0] is False, "nothing changed"
    assert backup.due([stale], now, 6, 200.0)[0] is True
    assert backup.due([stale], now, 0, 200.0)[0] is False, "interval 0 is off"


# ---------------------------------------------------------------------------
# The endpoints
# ---------------------------------------------------------------------------


def test_the_state_endpoint_describes_the_ladder_and_the_source(client):
    body = client.get("/api/backup").json()
    assert body["archives"] == [] and body["count"] == 0
    assert body["due"] is True and "no automatic backup yet" in body["due_reason"]
    assert body["source"]["files"] > 0
    assert [r["days"] for r in body["rungs"]] == [1, 3, 7, 14, 30, 90]
    assert body["keep"]["manual"] == 10
    assert body["excluded"] == ["*.lock", "operator.token", "tour_shots/", "monitor/", "terminal/", "diagnostics/",
                                ".catalogue/", "program-keys/", "git-backup/", "backups/", ".publish-registry/",
                                "projects/*/memory/memory_replay/"]
    assert Path(body["backup_root"]).name == "backups"


def test_run_verify_pin_and_delete_over_the_api(client):
    made = client.post("/api/backup/run", json={"label": "by hand"}).json()
    name = made["archive"]["name"]
    assert made["archive"]["kind"] == "manual"
    assert made["state"]["count"] == 1

    report = client.post(f"/api/backup/{name}/verify").json()
    assert report["ok"] is True and report["files"] > 0

    pinned = client.post(f"/api/backup/{name}/pin", json={"pinned": True}).json()
    assert pinned["archive"]["pinned"] is True
    assert "pinned" in pinned["state"]["archives"][0]["reasons"]

    blob = client.get(f"/api/backup/{name}/download")
    assert blob.status_code == 200
    assert blob.headers["content-type"] == "application/gzip"
    assert blob.headers["cache-control"] == "no-store"
    assert len(blob.content) > 0

    assert client.post(f"/api/backup/{name}/delete").json()["state"]["count"] == 0


@pytest.mark.parametrize("damaged", [b"{broken", b'{"files": "many"}', b"{}", None])
def test_pin_refuses_to_replace_unverifiable_metadata(client, data_root, damaged):
    response = client.post("/api/backup/run")
    assert response.status_code == 200
    name = response.json()["archive"]["name"]
    dest = backup.backup_root_for(data_root)
    sidecar = dest / (name + backup.SIDECAR_SUFFIX)
    if damaged is None:
        sidecar.unlink()
    else:
        sidecar.write_bytes(damaged)
    before = snapshot(dest)

    response = client.post(f"/api/backup/{name}/pin", json={"pinned": True})

    assert response.status_code == 409
    assert "backup metadata" in response.json()["detail"]
    assert snapshot(dest) == before


@pytest.mark.parametrize("auth", ["no_cookie", "invalid_cookie", "mcp", "legacy_mcp"])
def test_all_backup_routes_require_the_operator_before_accessing_data(client, data_root, monkeypatch, auth):
    from backend.routers import backup as routes
    from backend import app_settings
    from backend.server import AgentsViaMcp, operator_cookie

    if auth == "no_cookie":
        client.cookies.clear()
    elif auth == "invalid_cookie":
        key, _ = operator_cookie(client.app)
        client.cookies.set(key, "invalid")
    else:
        header = "X-SP-Via" if auth == "mcp" else "X-Merkhet-Via"
        client.headers[header] = "mcp"

    def no_access(*_args):
        pytest.fail("A refused backup request must not access backup data")

    name = backup.archive_name(datetime(2026, 9, 7, 15, 18, 33), "manual")
    backup_root = backup.backup_root_for(data_root)
    before = snapshot(data_root), snapshot(backup_root)

    monkeypatch.setattr(app_settings, "load", no_access)
    monkeypatch.setattr(AgentsViaMcp, "_enforced", no_access)
    monkeypatch.setattr(routes, "_roots", no_access)
    monkeypatch.setattr(backup, "find", no_access)
    paths = {(method, route.path.replace("{name}", name))
             for route in routes.router.routes for method in route.methods}
    assert paths
    for method, path in sorted(paths):
        body = {"name": name, "confirm": name}
        if auth in ("mcp", "legacy_mcp"):
            body["agent_id"] = "cc-backup-test"
        payload = {"json": body} if method == "POST" else {}
        denied = client.request(method, path, **payload)
        assert denied.status_code == 403, (method, path, denied.text)
        assert "content-disposition" not in denied.headers
        assert (snapshot(data_root), snapshot(backup_root)) == before


def test_an_archive_the_ladder_will_drop_is_still_listed(client, data_root):
    """Otherwise the one archive worth pinning is the one you cannot see.

    Taken through the engine rather than the endpoint: ``/run`` prunes as it
    goes, so a doomed archive only exists between a backup and a rotation —
    after a settings change, a hand-copied file, or a run from the CLI.
    """
    dest = backup.backup_root_for(data_root)
    now = datetime.now()
    made = [
        backup.create(data_root, dest, kind="auto",
                      now=now - timedelta(hours=h)).name
        for h in (3, 2, 1)
    ]

    body = client.get("/api/backup").json()
    listed = {a["name"]: a for a in body["archives"]}
    assert set(made) == set(listed), "every archive on disk is listed"

    # All three inside the first rung: the newest is held for being newest,
    # the oldest for being the one about to cross into "3 days", and the
    # middle one has no job.
    assert body["expiring"] == [made[1]]
    assert listed[made[1]]["expiring"] is True
    assert listed[made[0]]["reasons"] == ["a day"]
    assert listed[made[2]]["reasons"] == ["newest"]

    after = client.post(f"/api/backup/{made[1]}/pin", json={"pinned": True}).json()
    assert after["state"]["expiring"] == []


def test_restore_over_the_api_demands_the_name_and_leaves_a_way_back(client, data_root):
    name = client.post("/api/backup/run", json={"label": "good state"}).json()["archive"]["name"]

    refused = client.post(f"/api/backup/{name}/restore", json={})
    assert refused.status_code == 422
    assert "confirm" in refused.json()["detail"]

    (data_root / "tasks.csv").write_text("id,title\n", encoding="utf-8")
    ok = client.post(f"/api/backup/{name}/restore", json={"confirm": name}).json()

    assert "tk_alpha_auth" in (data_root / "tasks.csv").read_text(encoding="utf-8")
    assert ok["safety"]["label"] == f"before restoring {name}"
    assert client.get("/api/tasks").json(), "the views were rebuilt after the restore"


def test_downloaded_metadata_allows_a_verified_restore_on_another_root(client, tmp_path):
    made = client.post("/api/backup/run", json={"label": "portable backup"}).json()["archive"]
    name = made["name"]
    url = f"/api/backup/{name}/download"
    archive = client.get(url)
    metadata = client.get(url, params={"metadata": True})
    assert archive.status_code == metadata.status_code == 200
    assert metadata.headers["cache-control"] == "no-store"
    assert metadata.headers["content-disposition"] == f'attachment; filename="{name}.json"'
    assert metadata.json()["sha256"] == made["sha256"]
    assert metadata.json()["files"] == made["files"]

    shelf = tmp_path / "portable backups"
    shelf.mkdir()
    copied = shelf / f"{name}.tar.gz"
    copied.write_bytes(archive.content)
    assert not backup.verify(shelf, name)["ok"], "the SQLite snapshot needs the original checksum"
    (shelf / f"{name}.json").write_bytes(metadata.content)
    restored = tmp_path / "portable data"
    backup.restore(shelf, name, restored)
    assert (restored / "sp.sqlite").is_file()
    assert "tk_alpha_auth" in (restored / "tasks.csv").read_text(encoding="utf-8")

    with copied.open("ab") as target:
        target.write(b"changed")
    assert any("checksum changed" in problem for problem in backup.verify(shelf, name)["problems"])


def test_restore_waits_for_an_example_build_before_renaming_its_directory(client, data_root, monkeypatch):
    name = client.post("/api/backup/run", json={"label": "before example"}).json()["archive"]["name"]
    started, release, waiting_or_done = Event(), Event(), Event()
    repo = data_root / example.REPO_DIR
    rename = os.rename

    class ObservedCondition(Condition):
        def wait_for(self, predicate, timeout=None):
            if not predicate():
                waiting_or_done.set()
            return super().wait_for(predicate, timeout)

    def play(root):
        assert root == data_root
        repo.mkdir()
        started.set()
        assert release.wait(20)
        (repo / "completed.txt").write_text("example build completed", encoding="utf-8")
        return ""

    def rename_with_open_example(src, dst, *args, **kwargs):
        if Path(src) == repo and not (repo / "completed.txt").exists():
            raise PermissionError("the example builder holds the Windows directory open")
        return rename(src, dst, *args, **kwargs)

    def restore():
        try:
            return client.post(f"/api/backup/{name}/restore", json={"confirm": name})
        finally:
            waiting_or_done.set()

    example._state(client.app)["lock"] = ObservedCondition()
    monkeypatch.setattr(example, "_play", play)
    monkeypatch.setattr(os, "rename", rename_with_open_example)
    assert example.build(client.app)
    with ThreadPoolExecutor(max_workers=1) as threads:
        try:
            assert started.wait(10)
            response = threads.submit(restore)
            assert waiting_or_done.wait(15)
        finally:
            release.set()
        result = response.result(timeout=15)
    assert result.status_code == 200, result.json()
    assert result.json()["restored"]["name"] == name
    assert not repo.exists()
    safety = backup.find(backup.backup_root_for(data_root), result.json()["safety"]["name"])
    assert safety is not None and safety.path is not None
    with tarfile.open(safety.path) as saved:
        assert any(member.name.endswith("/example/completed.txt") for member in saved.getmembers())


def test_restore_reports_a_busy_example_without_touching_live_data(client, data_root, monkeypatch):
    name = client.post("/api/backup/run", json={"label": "before example"}).json()["archive"]["name"]
    tasks = data_root / "tasks.csv"
    tasks.write_text("id,title\ntk_new,kept while the example runs\n", encoding="utf-8")
    monkeypatch.setattr(example, "RESTORE_WAIT_SECONDS", 0)
    monkeypatch.setitem(example._state(client.app), "building", True)

    refused = client.post(f"/api/backup/{name}/restore", json={"confirm": name})

    assert refused.status_code == 409
    assert "example project is still being built" in refused.json()["detail"]
    assert "kept while the example runs" in tasks.read_text(encoding="utf-8")
    assert [item.name for item in backup.list_archives(backup.backup_root_for(data_root))] == [name]


def test_a_refused_restore_leaves_no_safety_archive_behind(client, data_root):
    """Manual archives are kept by count: a "before restoring" archive per
    failed try would push the operator's own bookmarks out."""
    name = client.post("/api/backup/run", json={"label": "good state"}).json()["archive"]["name"]
    path = backup.backup_root_for(data_root) / (name + backup.ARCHIVE_SUFFIX)
    path.write_bytes(path.read_bytes()[:-200])
    before = (data_root / "tasks.csv").read_bytes()

    for _ in range(3):
        refused = client.post(f"/api/backup/{name}/restore", json={"confirm": name})
        assert refused.status_code == 409
        assert "checksum" in refused.json()["detail"]

    assert [a["name"] for a in client.get("/api/backup").json()["archives"]] == [name]
    assert (data_root / "tasks.csv").read_bytes() == before


def test_reveal_opens_the_backup_folder_on_every_platform(client, monkeypatch):
    """Three platforms, three commands — and the path is never the caller's."""
    name = client.post("/api/backup/run").json()["archive"]["name"]
    seen: list[list[str]] = []
    monkeypatch.setattr(backup.subprocess, "Popen",
                        lambda argv, **kw: seen.append(argv))
    # macOS and Windows can select the archive; Linux has no portable way to,
    # so it opens the folder holding it. All three open something.
    for platform, wants, selects in (
        ("darwin", ["open", "-R"], True),
        ("win32", ["explorer"], True),
        ("linux", ["xdg-open"], False),
    ):
        monkeypatch.setattr(backup.sys, "platform", platform)
        monkeypatch.setattr(backup.shutil, "which", lambda _: "/usr/bin/xdg-open")
        body = client.post("/api/backup/reveal", json={"name": name}).json()
        assert body["opened"] is True
        assert seen[-1][:len(wants)] == wants
        argv = " ".join(seen[-1])
        assert (name in argv) is selects
        assert "00-agents/backups" in argv.replace("\\", "/"), "always inside the backup folder"


def test_reveal_hands_back_the_path_when_nothing_can_open_it(client, monkeypatch):
    client.post("/api/backup/run")
    monkeypatch.setattr(backup.sys, "platform", "linux")
    monkeypatch.setattr(backup.shutil, "which", lambda _: None)

    body = client.post("/api/backup/reveal", json={}).json()
    assert body["opened"] is False
    assert Path(body["path"]).name == "backups", "the path, to copy"


def test_reveal_refuses_a_name_that_is_not_an_archive(client):
    client.post("/api/backup/run")
    assert client.post("/api/backup/reveal", json={"name": "../../etc"}).status_code == 404


@pytest.mark.parametrize("name", ["nonsense", "2609-07-1518__auto",
                                  "2609-07-151833__auto"])
def test_a_name_that_is_not_an_archive_is_a_404(client, name):
    """Two ways to miss: not a backup name at all, and a name with no file."""
    for verb in ("verify", "pin", "delete"):
        assert client.post(f"/api/backup/{name}/{verb}").status_code == 404
    assert client.get(f"/api/backup/{name}/download").status_code == 404


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs a file its owner cannot read")
def test_a_restore_waits_until_every_file_can_be_copied_first(roots):
    """The safety archive skipped a file it could not read, with a line in
    the log; the restore then deleted the original. It refuses now."""
    data, dest = roots
    archive = backup.create(data, dest, kind="manual")
    locked = data / "projects" / "ALPHA" / "notes.md"
    locked.write_text("only here\n", encoding="utf-8")
    locked.chmod(0)
    try:
        # A scheduled backup still goes ahead without it.
        assert backup.create(data, dest, kind="manual", label="routine").files == 2
        with pytest.raises(backup.BackupError, match="notes.md"):
            backup.restore_with_safety(dest, archive.name, data)
        assert locked.exists()
    finally:
        locked.chmod(0o644)
    assert locked.read_text(encoding="utf-8") == "only here\n"


@pytest.mark.parametrize("folder", ["diagnostics", "Diagnostics"])
def test_terminal_diagnostics_stay_out_of_an_archive(roots, folder):
    data, dest = roots
    diagnostics = data / folder
    diagnostics.mkdir()
    capture = diagnostics / "terminal-example.json"
    capture.write_text('{"screen":"local terminal transcript"}', encoding="utf-8")
    archive = backup.create(data, dest, kind="manual")
    assert archive.path is not None
    with tarfile.open(archive.path) as tar:
        assert not any(name.casefold().startswith("sp-data/diagnostics") for name in tar.getnames())
    assert capture.is_file()


def _legacy_archive(dest: Path, *entries: tuple[Path, str]) -> str:
    dest.mkdir(exist_ok=True)
    name = backup.archive_name(datetime(2026, 1, 1), "manual")
    with tarfile.open(dest / (name + backup.ARCHIVE_SUFFIX), "w:gz") as tar:
        for path, arcname in entries:
            tar.add(path, arcname=arcname)
    return name


@pytest.mark.parametrize("folder", ["diagnostics", "Diagnostics"])
@pytest.mark.parametrize("has_local_capture", [False, True])
def test_restoring_an_old_backup_keeps_diagnostics_local(roots, folder, has_local_capture):
    source, dest = roots
    archived = source / folder
    archived.mkdir()
    (archived / "terminal-archived.json").write_text('{"screen":"old capture"}', encoding="utf-8")
    name = _legacy_archive(dest, (source / "tasks.csv", f"{source.name}/tasks.csv"), (archived, f"{source.name}/{folder}"))

    target = source.parent / "restored"
    target.mkdir()
    local = target / folder / "terminal-local.json"
    if has_local_capture:
        local.parent.mkdir()
        local.write_text('{"screen":"local capture"}', encoding="utf-8")
    backup.restore(dest, name, target)
    assert (target / "tasks.csv").read_bytes() == (source / "tasks.csv").read_bytes()
    if has_local_capture:
        assert list(local.parent.iterdir()) == [local]
        assert local.read_text(encoding="utf-8") == '{"screen":"local capture"}'
    else:
        assert not local.parent.exists()


@pytest.mark.parametrize("folder", ["diagnostics", "Diagnostics"])
@pytest.mark.parametrize("snapshot", [False, True], ids=["empty", "snapshot-only"])
def test_reserved_diagnostics_cannot_be_the_archive_root(roots, folder, snapshot):
    from backend.terminal_diagnostic_name import snapshot_filename
    data, dest = roots
    diagnostics = data.parent / "capture"
    diagnostics.mkdir()
    if snapshot:
        (diagnostics / snapshot_filename("t1234abcd")).write_text('{"screen":"old capture"}', encoding="utf-8")
    name = _legacy_archive(dest, (diagnostics, folder))
    original_tasks = (data / "tasks.csv").read_bytes()

    with pytest.raises(backup.BackupError, match="reserved diagnostics folder"):
        backup.restore(dest, name, data)

    assert (data / "tasks.csv").read_bytes() == original_tasks
    assert not any(path.name.startswith("terminal-") for path in data.iterdir())


def test_trial_and_restore_read_the_same_flat_archive(roots):
    data, dest = roots
    diagnostics = data / "Diagnostics"
    diagnostics.mkdir()
    (diagnostics / "terminal.json").write_text('{"screen":"old capture"}', encoding="utf-8")
    name = _legacy_archive(
        dest, (data / "tasks.csv", "tasks.csv"), (data / "projects", "projects"),
        (diagnostics, "Diagnostics"),
    )

    report = backup.trial(dest, name)
    assert report["counts"].get("task") == 1, report
    assert report["ok"], report["problems"]

    target = data.parent / "restored"
    target.mkdir()
    backup.restore(dest, name, target)
    assert (target / "tasks.csv").read_bytes() == (data / "tasks.csv").read_bytes()
    log = "projects/ALPHA/log.md"
    assert (target / log).read_bytes() == (data / log).read_bytes()
    assert not (target / "Diagnostics").exists()


@pytest.mark.parametrize("legacy", [False, True], ids=["new", "legacy"])
def test_backup_of_data_root_named_diagnostics_can_be_restored(tmp_path, legacy):
    data = tmp_path / "Diagnostics"
    data.mkdir()
    original = data / "settings.json"
    original.write_text('{"recorded": true}', encoding="utf-8")
    dest = backup.backup_root_for(data)
    if legacy:
        name = _legacy_archive(dest, (original, "old-data/settings.json"))
    else:
        name = backup.create(data, dest, kind="manual").name
    assert backup.verify(dest, name)["ok"]

    restored = tmp_path / "restored"
    restored.mkdir()
    backup.restore(dest, name, restored)
    assert (restored / original.name).read_bytes() == original.read_bytes()


@pytest.mark.parametrize(("folder", "marker"), [
    ("Diagnostics", "settings.json"), ("diagnostics", "tasks.csv"), ("DIAGNOSTICS", "integrations.csv"),
])
def test_a_legacy_diagnostics_wrapper_restores_data_and_omits_nested_captures(roots, folder, marker):
    source, dest = roots
    if marker == "settings.json":
        (source / marker).write_text("{}", encoding="utf-8")
    elif marker == "integrations.csv":
        (source / marker).write_text("project,path\n", encoding="utf-8")
    captured = source.parent / "old-captures"
    captured.mkdir()
    (captured / "terminal-archived.json").write_text('{"screen":"archived fixture"}', encoding="utf-8")
    name = _legacy_archive(
        dest, (source / marker, f"{folder}/{marker}"), (captured, f"{folder}/DiAgNoStIcS"),
    )

    assert backup.verify(dest, name)["ok"]
    trial = backup.trial(dest, name)
    assert trial["ok"], trial["problems"]
    if marker == "tasks.csv":
        assert trial["counts"]["task"] == 1

    target = source.parent / "restored"
    local = target / "diagnostics" / "terminal-local.json"
    local.parent.mkdir(parents=True)
    local.write_text('{"screen":"local fixture"}', encoding="utf-8")
    backup.restore(dest, name, target)
    assert (target / marker).read_bytes() == (source / marker).read_bytes()
    assert [p.name for p in local.parent.iterdir()] == [local.name]
    assert not any(p.name == "terminal-archived.json" for p in target.rglob("*.json"))



def test_legacy_diagnostics_wrapper_treats_impostors_as_ordinary_data(roots):
    from backend.terminal_diagnostic_name import snapshot_filename

    source, dest = roots
    original = source.parent / "capture"
    original.mkdir()
    snapshot = snapshot_filename("t1234abcd")
    (original / snapshot).write_text('{"screen":"archived fixture"}', encoding="utf-8")
    (original / "tasks.csv").mkdir()
    (original / "nested").mkdir()
    (original / "nested" / "settings.json").write_text("{}", encoding="utf-8")
    name = _legacy_archive(dest, (original, "Diagnostics"))
    target = source.parent / "restored"
    target.mkdir()

    backup.restore(dest, name, target)

    assert (target / "tasks.csv").is_dir()
    assert (target / "nested" / "settings.json").is_file()
    assert not (target / snapshot).exists()



@pytest.mark.parametrize("marker", [b"x-sp-via", b"x-merkhet-via"])
@pytest.mark.parametrize("first", [False, True])
def test_mcp_marker_policy_considers_all_header_values(marker, first):
    from backend.server import mcp_marked

    headers = [(marker, b"mcp"), (marker, b"other")]
    assert mcp_marked(headers if first else list(reversed(headers)))
    assert not mcp_marked([(marker, b"other")])


def test_package_staging_stays_out_of_backup_after_a_project_moves_to_trash(tmp_path):
    root = tmp_path / "data"
    private = []
    published = []
    for base in (root, root / ".trash" / "ALPHA-20261208-203000"):
        for ledger in ("task_evidence", "task_story"):
            task = base / ledger / "tk_fixture"
            ready = ".evidence-history/ev_fixture" if ledger == "task_evidence" else ".story-fixture"
            for name, files in ((".sp-write-stage-fixture", private), (ready, published)):
                path = task / name / "manifest.json"
                path.parent.mkdir(parents=True)
                path.write_text("{}", encoding="utf-8")
                files.append(f"sp-data/{path.relative_to(root).as_posix()}")
    result = backup.create(root, tmp_path / "backups")
    with tarfile.open(result.path) as archive:
        names = set(archive.getnames())
        assert names.isdisjoint(private)
        assert names.issuperset(published)


def test_append_receipts_and_csv_stages_stay_out_of_archives_watcher_and_sync_while_torn_is_archived(
    tmp_path,
):
    from backend import file_safety, storage_sync, watcher

    root = tmp_path / "data"
    root.mkdir()
    ledger = root / "tasks.csv"
    ledger.write_text("id,title\nrow_1,First\n", encoding="utf-8")
    torn = root / "tasks.csv.torn"
    torn.write_text("row_0,cut\n", encoding="utf-8")

    receipt = file_safety.write_append_receipt(ledger, ledger.stat().st_size, b"row_2,Second\n", store_payload=True)
    receipt_stage = root / "..tasks.csv.append.tmp.stage1.tmp"
    receipt_stage.write_text("{}", encoding="utf-8")
    csv_tmp = root / "tasks.csv.tmp"
    csv_tmp.write_text("id,title\n", encoding="utf-8")
    atomic_tmp = root / ".tasks.csv.stage2.tmp"
    atomic_tmp.write_text("id,title\n", encoding="utf-8")

    # Public EXCLUDE_GLOBS stays unchanged; transient append/CSV stages are excluded internally,
    # while .torn IS kept in the backup archive.
    assert backup.EXCLUDE_GLOBS == ("*.lock", "operator.token")
    result = backup.create(root, tmp_path / "backups")
    with tarfile.open(result.path) as archive:
        names = set(archive.getnames())
    assert "sp-data/tasks.csv" in names
    assert "sp-data/tasks.csv.torn" in names
    for transient in (receipt, receipt_stage, csv_tmp, atomic_tmp):
        assert f"sp-data/{transient.name}" not in names
        assert not watcher.DebouncedHandler._relevant(str(transient), root)

    # Storage sync scan does not treat .append.tmp or .torn as managed sync conflicts.
    conflicts = storage_sync.StorageSync(root).report()["conflicts"]
    assert conflicts == []


def test_backup_create_archives_confirmed_prefix_for_partial_append_receipt_and_refuses_bad_receipts(
    tmp_path,
):
    from backend import csvio, file_safety

    # 1. Partial append with valid receipt: archive contains confirmed prefix only, restore reads
    #    only confirmed rows, and data_root keeps its receipt so the next write rescues .torn.
    root = tmp_path / "partial-data"
    root.mkdir()
    backups = tmp_path / "partial-backups"
    projects = root / "projects.csv"
    confirmed = b"code,name\nold,Older\n"
    payload = b"new,LongTitle\n"
    projects.write_bytes(confirmed)
    file_safety.write_append_receipt(projects, len(confirmed), payload, store_payload=True)
    projects.write_bytes(confirmed + payload[:7])

    arc = backup.create(root, backups, kind="manual")
    assert arc.path is not None
    with tarfile.open(arc.path, "r:gz") as tar:
        names = set(tar.getnames())
        assert "sp-data/.projects.csv.append.tmp" not in names
        assert "sp-data/projects.csv" in names
        extracted_member = tar.extractfile("sp-data/projects.csv")
        assert extracted_member is not None
        assert extracted_member.read() == confirmed

    restored_root = tmp_path / "restored-data"
    restored_root.mkdir()
    backup.restore(backups, arc.name, restored_root)
    assert csvio.read_rows(restored_root / "projects.csv", strict=True) == [{"code": "old", "name": "Older"}]

    # Live data_root was not mutated by backup.create; next csvio write rescues new,Lon to .torn.
    assert file_safety.append_receipt_path(projects).exists()
    csvio.append_if_absent(projects, ("code", "name"), {"code": "new", "name": "LongTitle"})
    assert (root / "projects.csv.torn").read_bytes() == b"new,Lon\n"
    assert csvio.read_rows(projects, strict=True) == [
        {"code": "old", "name": "Older"},
        {"code": "new", "name": "LongTitle"},
    ]

    # 2. Partial append on a brand-new file (start == 0) omits the uncreated file from the archive.
    root_new = tmp_path / "newfile-data"
    root_new.mkdir()
    (root_new / "kept.csv").write_bytes(confirmed)
    fresh = root_new / "fresh.csv"
    fresh_payload = b"code,name\nrow_1,First\n"
    file_safety.write_append_receipt(fresh, 0, fresh_payload, store_payload=True)
    fresh.write_bytes(fresh_payload[:7])
    arc_new = backup.create(root_new, tmp_path / "newfile-backups", kind="manual")
    with tarfile.open(arc_new.path, "r:gz") as tar:
        assert "sp-data/fresh.csv" not in set(tar.getnames())
        assert "sp-data/kept.csv" in set(tar.getnames())

    # 3. Complete append (size == end, sha256 matches) archives the full committed file.
    root_done = tmp_path / "done-data"
    root_done.mkdir()
    done_csv = root_done / "projects.csv"
    done_csv.write_bytes(confirmed + payload)
    file_safety.write_append_receipt(done_csv, len(confirmed), payload, store_payload=True)
    arc_done = backup.create(root_done, tmp_path / "done-backups", kind="manual")
    with tarfile.open(arc_done.path, "r:gz") as tar:
        member = tar.extractfile("sp-data/projects.csv")
        assert member is not None and member.read() == confirmed + payload

    # 4. Corrupt receipt, non-prefix partial bytes, out-of-bounds size, or missing target with start > 0
    #    explicitly refuse backup.create with BackupError and publish no archive.
    for case_name, setup in (
        ("corrupt", lambda p, r: (p.write_bytes(confirmed + payload[:7]), r.write_text("{bad", encoding="utf-8"))),
        ("mismatch", lambda p, r: (
            file_safety.write_append_receipt(p, len(confirmed), payload, store_payload=True),
            p.write_bytes(confirmed + b"zzz,Bad"),
        )),
        ("over_end", lambda p, r: (
            file_safety.write_append_receipt(p, len(confirmed), payload, store_payload=True),
            p.write_bytes(confirmed + payload + b"extra"),
        )),
        ("missing_target", lambda p, r: (
            file_safety.write_append_receipt(p, len(confirmed), payload, store_payload=True),
        )),
    ):
        bad_root = tmp_path / f"bad-{case_name}"
        bad_root.mkdir()
        bad_backups = tmp_path / f"bad-backups-{case_name}"
        target = bad_root / "projects.csv"
        receipt = file_safety.append_receipt_path(target)
        setup(target, receipt)
        with pytest.raises(backup.BackupError, match="projects.csv"):
            backup.create(bad_root, bad_backups, kind="manual")
        assert backup.list_archives(bad_backups) == []
