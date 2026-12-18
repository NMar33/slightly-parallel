"""Product-path tests for data backup folder selection (tk_27e9b750).

All tests use invented data under tmp_path, real archives, and never touch live data.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app_settings, backup, checkup
from backend.db import ViewStore
from backend.server import create_app


FIXED_NOW = datetime(2026, 12, 17, 12, 0, 0)
FIXED_TS = FIXED_NOW.timestamp()


@pytest.fixture(autouse=True)
def _clean_backup_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)


def _seed_data(data_root: Path) -> None:
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "projects.csv").write_text("code,name\ndemo,Demo\n", encoding="utf-8")
    (data_root / "notes").mkdir(exist_ok=True)
    (data_root / "notes" / "hello.md").write_text("# hello\n", encoding="utf-8")


def _snapshot(folder: Path) -> dict[str, tuple[int, bytes]]:
    out: dict[str, tuple[int, bytes]] = {}
    if not folder.exists():
        return out
    for root, _dirs, files in os.walk(folder):
        for name in sorted(files):
            p = Path(root) / name
            rel = str(p.relative_to(folder))
            out[rel] = (p.stat().st_size, p.read_bytes())
    return out


def test_new_install_uses_backups_subfolder_inside_data_root(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _seed_data(data_root)

    dest, source = backup.resolve_place(data_root)
    assert dest == (data_root / "backups").resolve()
    assert source == "data folder"
    assert backup.backup_root_for(data_root) == dest


def test_existing_install_with_archives_in_sibling_keeps_sibling_and_touches_nothing(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _seed_data(data_root)
    sibling = backup.sibling_folder(data_root)
    backup.create(data_root, sibling, kind="manual", label="existing", now=FIXED_NOW)
    before = _snapshot(sibling)

    dest, source = backup.resolve_place(data_root)
    assert dest == sibling
    assert source == "sibling"
    assert backup.backup_root_for(data_root) == sibling
    assert _snapshot(sibling) == before
    assert not (data_root / "backups").exists()


def test_empty_sibling_or_non_archive_files_in_sibling_uses_subfolder_and_leaves_sibling_untouched(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "data"
    _seed_data(data_root)
    sibling = backup.sibling_folder(data_root)
    sibling.mkdir(parents=True)
    (sibling / "README.txt").write_text("not an archive\n", encoding="utf-8")
    before = _snapshot(sibling)

    dest, source = backup.resolve_place(data_root)
    assert dest == (data_root / "backups").resolve()
    assert source == "data folder"
    assert _snapshot(sibling) == before


def test_unreadable_sibling_refuses_backup_with_reason_and_checkup_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data"
    _seed_data(data_root)
    sibling = backup.sibling_folder(data_root)
    sibling.mkdir(parents=True)

    real_iterdir = Path.iterdir

    def fail_sibling_iterdir(self: Path):
        if self.resolve() == sibling.resolve():
            raise PermissionError("simulated unreadable sibling folder")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fail_sibling_iterdir)

    with pytest.raises(backup.BackupError, match="cannot read existing backup folder"):
        backup.backup_root_for(data_root)

    # Nothing silently written to the subfolder.
    assert not (data_root / "backups").exists()

    # Checkup reports the problem clearly as a concern.
    store = ViewStore(data_root)
    finding = checkup.backup(store, FIXED_TS)
    assert finding["status"] == checkup.CONCERN
    assert finding["id"] == "backup" and finding["reason"] == "backup.place"
    assert "cannot read existing backup folder" in finding["evidence"]

    # API: GET /api/backup returns root_error without 500; POST /api/backup refuses with 409.
    app = create_app(data_root, watch=False)
    client = TestClient(app)
    state = client.get("/api/backup")
    assert state.status_code == 200
    body = state.json()
    assert "cannot read existing backup folder" in body["root_error"]
    post = client.post("/api/backup/run", json={})
    assert post.status_code == 409
    assert "cannot read existing backup folder" in post.json()["detail"]
    assert not (data_root / "backups").exists()


def test_backup_folder_inside_data_root_outside_backups_subfolder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data"
    _seed_data(data_root)
    bad_inside = (data_root / "other-place").resolve()

    with pytest.raises(backup.BackupError, match="outside an excluded backups/ subfolder"):
        backup.check_roots(data_root, bad_inside)

    with pytest.raises(backup.BackupError, match="inside the backup root"):
        backup.check_roots(data_root, data_root)

    # Subfolder backups is allowed now that FOLDER is in EXCLUDE_DIRS.
    backup.check_roots(data_root, (data_root / "backups").resolve())

    # Saving backup.folder inside data_root (outside backups/) or containing data_root is refused at save time.
    with pytest.raises(ValueError, match="among the records"):
        app_settings.save(data_root, {"backup.folder": str(bad_inside)})
    with pytest.raises(ValueError, match="contain the data folder"):
        app_settings.save(data_root, {"backup.folder": str(data_root.parent)})

    # Via SP_BACKUP_ROOT: API GET shows root_error, POST refuses with 409, Checkup reports CONCERN.
    monkeypatch.setenv("SP_BACKUP_ROOT", str(bad_inside))
    app = create_app(data_root, watch=False)
    client = TestClient(app)
    body = client.get("/api/backup").json()
    assert body["root_source"] == "SP_BACKUP_ROOT"
    assert "among the records" in body["root_error"]
    assert client.post("/api/backup/run", json={}).status_code == 409

    finding = checkup.backup(ViewStore(data_root), FIXED_TS)
    assert finding["status"] == checkup.CONCERN
    assert finding["id"] == "backup" and finding["reason"] == "backup.place"
    assert "the folder of the data backups cannot be used" in finding["evidence"]


def test_setting_moves_active_place_and_reports_former_archives_untouched(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _seed_data(data_root)
    sibling = backup.sibling_folder(data_root)
    old_arc = backup.create(data_root, sibling, kind="manual", label="before-move", now=FIXED_NOW)
    before_sibling = _snapshot(sibling)

    custom = (tmp_path / "external-disk-backups").resolve()
    app_settings.save(data_root, {"backup.folder": str(custom)})

    dest, source = backup.resolve_place(data_root)
    assert dest == custom
    assert source == "setting"

    new_arc = backup.create(data_root, dest, kind="manual", label="after-move", now=FIXED_NOW)
    assert new_arc.path is not None and new_arc.path.parent == custom
    # Old archive stays untouched in sibling.
    assert _snapshot(sibling) == before_sibling

    # API reports active place + former sibling with count=1.
    app = create_app(data_root, watch=False)
    client = TestClient(app)
    body = client.get("/api/backup").json()
    assert body["backup_root"] == str(custom)
    assert body["root_source"] == "setting"
    assert body["root_error"] == ""
    assert body["count"] == 1
    assert body["former"] == [
        {"path": str(sibling), "count": 1, "bytes": old_arc.bytes},
    ]


def test_sp_backup_root_overrides_setting_and_relative_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data"
    _seed_data(data_root)
    from_setting = (tmp_path / "from-setting").resolve()
    from_env = (tmp_path / "from-env").resolve()

    # Relative path refused on save.
    with pytest.raises(ValueError, match="full path"):
        app_settings.save(data_root, {"backup.folder": "relative/backups"})

    app_settings.save(data_root, {"backup.folder": str(from_setting)})
    assert backup.resolve_place(data_root) == (from_setting, "setting")

    # SP_BACKUP_ROOT overrides backup.folder.
    monkeypatch.setenv("SP_BACKUP_ROOT", str(from_env))
    assert backup.resolve_place(data_root) == (from_env, "SP_BACKUP_ROOT")

    # Relative SP_BACKUP_ROOT refuses cleanly.
    monkeypatch.setenv("SP_BACKUP_ROOT", "relative/env-backups")
    with pytest.raises(backup.BackupError, match="full path"):
        backup.backup_root_for(data_root)

    # Unknown ~user path refuses cleanly instead of raising unhandled RuntimeError.
    with pytest.raises(ValueError, match="full path"):
        app_settings.save(data_root, {"backup.folder": "~no_such_user_xyz_99999/backups"})
    monkeypatch.setenv("SP_BACKUP_ROOT", "~no_such_user_xyz_99999/backups")
    with pytest.raises(backup.BackupError, match="cannot be used"):
        backup.backup_root_for(data_root)
    _, _, err = backup.place(data_root)
    assert "cannot be used" in err


def test_migrations_and_cli_use_active_backup_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import importlib
    import sys

    from backend import timelib
    from backend.csvio import append_row

    data_root = tmp_path / "data"
    _seed_data(data_root)
    custom = (tmp_path / "custom-backups").resolve()
    app_settings.save(data_root, {"backup.folder": str(custom)})

    # Time offsets migration writes its safety copy into the active backup folder.
    append_row(
        data_root / timelib.ENT.csv,
        timelib.ENT.columns,
        {
            "id": "tm_demo0001",
            "project": "demo",
            "started_at": "2026-12-17T10:00:00",
            "ended_at": "2026-12-17T10:30:00",
            "duration_min": "30",
        },
    )
    migrated = timelib.migrate_offsets(data_root, backup=True)
    assert migrated["changed"] == 1
    assert Path(migrated["backup"]).resolve().is_relative_to(custom)

    # CLI scripts/backup.py catches BackupError on an invalid SP_BACKUP_ROOT and returns exit 1.
    scripts_dir = str(Path(__file__).resolve().parents[2] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    cli_backup = importlib.import_module("backup")
    old_env = os.environ.get("SP_BACKUP_ROOT")
    os.environ["SP_BACKUP_ROOT"] = "relative/cli-bad"
    try:
        rc = cli_backup.main(["--root", str(data_root), "list"])
    finally:
        if old_env is None:
            os.environ.pop("SP_BACKUP_ROOT", None)
        else:
            os.environ["SP_BACKUP_ROOT"] = old_env
    assert rc == 1
    assert "full path" in capsys.readouterr().err


def test_archive_in_backups_subfolder_excludes_backups_and_second_archive_does_not_grow(tmp_path: Path) -> None:
    import tarfile
    from datetime import timedelta

    data_root = tmp_path / "data"
    _seed_data(data_root)
    backup_root = backup.backup_root_for(data_root)
    assert backup_root == (data_root / "backups").resolve()

    arc1 = backup.create(data_root, backup_root, kind="manual", label="first", now=FIXED_NOW)
    assert arc1.path is not None and arc1.path.parent == backup_root
    with tarfile.open(arc1.path, "r:gz") as tf:
        names = tf.getnames()
    assert not any("/backups" in n or n.endswith("/backups") for n in names), names

    arc2 = backup.create(data_root, backup_root, kind="manual", label="second", now=FIXED_NOW + timedelta(minutes=1))
    assert arc2.path is not None and arc2.path.parent == backup_root
    with tarfile.open(arc2.path, "r:gz") as tf:
        names2 = tf.getnames()
    assert not any("/backups" in n or n.endswith("/backups") for n in names2), names2
    # Second archive does not swallow the first archive.
    assert arc2.files == arc1.files
    assert arc2.source_bytes == arc1.source_bytes


def test_restore_from_backups_subfolder_restores_data_and_preserves_all_archives_byte_for_byte(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    data_root = tmp_path / "data"
    _seed_data(data_root)
    backup_root = backup.backup_root_for(data_root)
    assert backup_root == (data_root / "backups").resolve()

    arc1 = backup.create(data_root, backup_root, kind="manual", label="v1", now=FIXED_NOW)
    (data_root / "notes" / "hello.md").write_text("# modified v2\n", encoding="utf-8")
    (data_root / "notes" / "extra.md").write_text("only in v2\n", encoding="utf-8")
    arc2 = backup.create(data_root, backup_root, kind="manual", label="v2", now=FIXED_NOW + timedelta(minutes=1))

    before_archives = _snapshot(backup_root)
    report, safety = backup.restore_with_safety(backup_root, arc1.name, data_root)
    assert report["files"] == arc1.files
    assert (data_root / "notes" / "hello.md").read_text(encoding="utf-8") == "# hello\n"
    assert not (data_root / "notes" / "extra.md").exists()

    # Every earlier archive is intact byte-for-byte, plus the new pinned safety archive is valid.
    after_archives = _snapshot(backup_root)
    for rel, expected in before_archives.items():
        assert after_archives.get(rel) == expected, f"archive {rel} changed during restore"
    assert safety.path is not None and safety.path.parent == backup_root
    assert backup.verify(backup_root, arc1.name)["ok"]
    assert backup.verify(backup_root, arc2.name)["ok"]
    assert backup.verify(backup_root, safety.name)["ok"]


@pytest.mark.parametrize("at_the_top", ["the real folder", "a file of that name", "a link of that name", "nothing"])
def test_only_top_level_real_backups_folder_is_excluded_project_named_backups_is_visible(
    tmp_path: Path, at_the_top: str
) -> None:
    import inspect
    import sys

    from backend import diagnostics, file_safety, storage_sync, watcher

    if at_the_top == "a link of that name" and sys.platform == "win32":
        pytest.skip("a symlink needs privileges on Windows")

    assert backup.FOLDER == file_safety.DATA_BACKUP_FOLDER == "backups"
    assert backup.FOLDER in backup.EXCLUDE_DIRS
    assert backup.FOLDER not in storage_sync.EXCLUDED
    assert backup.FOLDER not in watcher.DebouncedHandler.IGNORED_DIRS
    for walker in (
        watcher.DebouncedHandler._ignored,
        storage_sync.StorageSync.refresh,
        storage_sync.StorageSync.note_event,
        diagnostics.data_sizes,
    ):
        assert "own_store(" in inspect.getsource(walker), walker.__qualname__

    root = tmp_path / "records"
    copy_name = "tasks (conflicted copy).csv"
    deep = ["projects/backups", "projects/inventory", "projects/inventory/backups", "notes/backups"]
    for folder in deep:
        (root / folder).mkdir(parents=True)
        (root / folder / copy_name).write_text("id\n", encoding="utf-8")
        (root / folder / "tasks.csv").write_text("id\n", encoding="utf-8")
    (root / "projects" / "inventory" / "docs").mkdir()
    (root / "projects" / "inventory" / "docs" / "backups").write_text("a file so called\n", encoding="utf-8")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / copy_name).write_text("id\n", encoding="utf-8")

    top = root / "backups"
    if at_the_top == "the real folder":
        (top / "nested").mkdir(parents=True)
        (top / "nested" / copy_name).write_text("id\n", encoding="utf-8")
        (top / "nested" / "tasks.csv").write_text("id\n", encoding="utf-8")
    elif at_the_top == "a file of that name":
        top.write_text("a file so called\n", encoding="utf-8")
    elif at_the_top == "a link of that name":
        top.symlink_to(tmp_path / "elsewhere", target_is_directory=True)

    real = at_the_top == "the real folder"
    assert file_safety.own_store(root, top, "backups") is real
    assert file_safety.own_store(root, top / "nested" / "tasks.csv", "backups") is real
    for folder in deep:
        assert file_safety.own_store(root, root / folder / "tasks.csv", "backups") is False

    # StorageSync sees conflicts inside projects/backups/... and never inside real top-level backups/.
    sync_check = storage_sync.StorageSync(root)
    sync_check.refresh()
    assert sorted(sync_check._conflicts) == sorted(str(root / folder / copy_name) for folder in deep)
    live_check = storage_sync.StorageSync(root)
    for folder in deep:
        live_check.note_event(str(root / folder / copy_name))
    live_check.note_event(str(top / "nested" / copy_name))
    assert sorted(live_check._conflicts) == sorted(str(root / folder / copy_name) for folder in deep)

    # diagnostics.data_sizes counts projects/backups/... and skips real top-level backups/.
    files_line = next(line for line in diagnostics.data_sizes(root) if "file" in line)
    expected = 9 + (1 if at_the_top == "a file of that name" else 0)
    assert f"{expected} files" in files_line and f"1{expected} files" not in files_line, files_line

    # Watcher ignores real top-level backups/, watches projects/backups/...
    assert watcher.DebouncedHandler._relevant(str(top / "nested" / "tasks.csv"), root) is not real
    for folder in deep:
        assert watcher.DebouncedHandler._relevant(str(root / folder / "tasks.csv"), root) is True

    # Backup walk_source archives projects/backups/... and a plain top-level file; skips real top-level dir; reports symlink.
    archived = sorted(n.split("/", 1)[1] for _, n in backup.walk_source(root))
    wanted = sorted(
        [f"{folder}/{name}" for folder in deep for name in (copy_name, "tasks.csv")]
        + ["projects/inventory/docs/backups"]
        + (["backups"] if at_the_top == "a file of that name" else [])
    )
    assert archived == wanted
    assert backup.skipped_links(root) == (["backups"] if at_the_top == "a link of that name" else [])

    # check_roots refuses a top-level symlink named backups.
    if at_the_top == "a link of that name":
        with pytest.raises(backup.BackupError, match="symbolic link"):
            backup.check_roots(root, top)


def test_watcher_does_not_trigger_rebuild_when_archive_created_in_backups_subfolder(tmp_path: Path) -> None:
    from backend.watcher import DebouncedHandler

    data_root = tmp_path / "data"
    _seed_data(data_root)
    backup_root = backup.backup_root_for(data_root)
    arc = backup.create(data_root, backup_root, kind="manual", label="watch-check", now=FIXED_NOW)
    assert arc.path is not None
    # Neither the archive file nor its sidecar under data_root/backups triggers the watcher.
    assert DebouncedHandler._relevant(str(arc.path), data_root) is False
    assert DebouncedHandler._relevant(str(backup_root / (arc.name + backup.SIDECAR_SUFFIX)), data_root) is False
    # A real record edit in data_root still triggers the watcher.
    assert DebouncedHandler._relevant(str(data_root / "projects.csv"), data_root) is True


@pytest.mark.skipif(sys.platform == "win32", reason="a symlink needs privileges on Windows")
def test_place_reports_exact_failing_source_and_state_survives_unresolvable_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When default backups/ is a symlink, place() blames 'data folder' (not 'sibling');
    when SP_BACKUP_ROOT points at an unresolvable symlink loop, routers.backup._state
    returns root_error cleanly without crashing in former_places and still lists existing archives.
    """
    from backend.routers import backup as backup_router

    data_root = tmp_path / "data"
    _seed_data(data_root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (data_root / "backups").symlink_to(outside, target_is_directory=True)

    path, source, err = backup.place(data_root)
    assert path == data_root / "backups"
    assert source == "data folder"
    assert err

    # Put a real archive in sibling and point SP_BACKUP_ROOT at a symlink loop.
    sibling = backup.sibling_folder(data_root)
    backup.create(data_root, sibling, kind="manual", label="keep", now=FIXED_NOW)
    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    monkeypatch.setenv("SP_BACKUP_ROOT", str(loop_a))

    path2, source2, err2 = backup.place(data_root)
    assert path2 == loop_a
    assert source2 == "SP_BACKUP_ROOT"
    assert err2

    state = backup_router._state(data_root)
    assert state["root_source"] == "SP_BACKUP_ROOT"
    assert state["root_error"]
    assert state["archives"] == []
    assert any(Path(f["path"]) == sibling and f["count"] == 1 for f in state["former"])


def test_concurrent_backup_folder_change_stops_prune_and_clean_leftovers_in_former_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing backup.folder while a backup runs must prevent prune() and clean_leftovers()
    from deleting anything in the now-former folder (API _run, scheduler, CLI, clean_leftovers).
    """
    from datetime import timedelta

    from backend import server
    from backend.routers import backup as backup_router

    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    data_root = tmp_path / "data"
    _seed_data(data_root)
    old_dest = backup.backup_root_for(data_root)
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()

    # Seed 5 old auto archives (120..124 days old) plus a stale .part leftover in old_dest.
    for offset in range(120, 125):
        backup.create(data_root, old_dest, kind="auto", now=FIXED_NOW - timedelta(days=offset))
    stale_part = old_dest / "old-run.tar.gz.part"
    stale_part.write_bytes(b"partial")
    os.utime(stale_part, (FIXED_TS - 7200, FIXED_TS - 7200))
    before_names = {p.name for p in old_dest.iterdir()}

    # Simulate setting change happening right before create() returns inside routers.backup._run().
    real_create = backup.create

    def create_then_switch(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        arc = real_create(*args, **kwargs)
        app_settings.save(data_root, {"backup.folder": str(outside)})
        return arc

    monkeypatch.setattr(backup, "create", create_then_switch)
    result = backup_router._run(data_root, old_dest, "manual", "new")
    assert result["pruned"] == []
    # None of the 5 old archives, their sidecars, or stale_part were deleted from old_dest.
    after_names = {p.name for p in old_dest.iterdir()}
    assert before_names.issubset(after_names)

    # Scheduler _scheduled_backup and clean_leftovers with stale old_dest also delete zero files there.
    monkeypatch.setattr(backup, "create", real_create)
    assert backup.clean_leftovers(old_dest, now=FIXED_TS, data_root=data_root) == []
    assert stale_part.exists()
    assert backup.prune(old_dest, FIXED_NOW, backup.keep_budget(data_root), data_root=data_root) == []
    assert before_names.issubset({p.name for p in old_dest.iterdir()})
    made, _ = server._scheduled_backup(data_root, old_dest, every=1)
    assert made is not None
    assert before_names.issubset({p.name for p in old_dest.iterdir()})


@pytest.mark.parametrize("plain_name", ["backups", "git-backup"])
def test_plain_file_named_backups_or_git_backup_restores_and_absent_file_removed_while_real_dirs_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plain_name: str,
) -> None:
    """A plain top-level file named 'backups' or 'git-backup' is ordinary user data:
    restored to its archived version when present, removed when absent in the archive;
    a real store directory of the other name stays intact.
    """
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    data_root = tmp_path / "data"
    _seed_data(data_root)
    external = (tmp_path / "external-backups").resolve()
    external.mkdir()
    app_settings.save(data_root, {"backup.folder": str(external)})

    # Case 1: plain file present in archive ("version one") -> modified -> restored back to "version one".
    other_store = "git-backup" if plain_name == "backups" else "backups"
    (data_root / other_store).mkdir()
    (data_root / other_store / "sentinel.txt").write_text("real store kept\n", encoding="utf-8")
    plain_file = data_root / plain_name
    plain_file.write_text("version one\n", encoding="utf-8")

    arc_with = backup.create(data_root, external, kind="manual", label="with-file", now=FIXED_NOW)
    plain_file.write_text("changed\n", encoding="utf-8")

    backup.restore_with_safety(external, arc_with.name, data_root)
    assert plain_file.is_file() and plain_file.read_text(encoding="utf-8") == "version one\n"
    assert (data_root / other_store / "sentinel.txt").read_text(encoding="utf-8") == "real store kept\n"

    # Case 2: archive taken WITHOUT the plain file -> file created afterwards -> restore removes it.
    plain_file.unlink()
    arc_without = backup.create(data_root, external, kind="manual", label="without-file", now=FIXED_NOW)
    plain_file.write_text("added later\n", encoding="utf-8")

    backup.restore_with_safety(external, arc_without.name, data_root)
    assert not plain_file.exists()
    assert (data_root / other_store / "sentinel.txt").read_text(encoding="utf-8") == "real store kept\n"


@pytest.mark.skipif(sys.platform == "win32", reason="a symlink needs privileges on Windows")
def test_self_loop_at_sibling_or_default_subfolder_never_raises_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-loops at <data>-backups or <data>/backups must refuse cleanly (never RuntimeError)."""
    from backend.routers import backup as backup_router

    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)

    # 1. Self-loop at sibling <data>-backups -> <data>-backups.
    data1 = tmp_path / "d1"
    _seed_data(data1)
    sib1 = data1.parent / f"{data1.name}-backups"
    sib1.symlink_to(sib1)
    _, src1, err1 = backup.place(data1)
    assert src1 == "sibling" and err1
    assert isinstance(backup.former_places(data1, None), list)
    state1 = backup_router._state(data1)
    assert state1["root_error"]
    finding1 = checkup.backup(ViewStore(data1), FIXED_TS)
    assert finding1["status"] == checkup.CONCERN and finding1["reason"] == "backup.place"

    # 2. Self-loop at default subfolder <data>/backups -> <data>/backups.
    data2 = tmp_path / "d2"
    _seed_data(data2)
    sub2 = data2 / "backups"
    sub2.symlink_to(sub2)
    _, src2, err2 = backup.place(data2)
    assert src2 == "data folder" and err2
    assert isinstance(backup.former_places(data2, None), list)
    state2 = backup_router._state(data2)
    assert state2["root_error"]


@pytest.mark.skipif(sys.platform == "win32", reason="a symlink needs privileges on Windows")
def test_symlink_at_backups_or_sibling_or_outer_alias_refused_by_env_and_check_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SP_BACKUP_ROOT / setting pointing at data/backups -> outside, through an outer alias link,
    or a symlinked sibling <data>-backups -> outside with archives must all refuse with BackupError.
    """
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    data_root = tmp_path / "data"
    _seed_data(data_root)
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    (data_root / "backups").symlink_to(outside, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(data_root / "backups", target_is_directory=True)

    for bad in (data_root / "backups", alias, alias / "deeper"):
        monkeypatch.setenv("SP_BACKUP_ROOT", str(bad))
        _, src, err = backup.place(data_root)
        assert src == "SP_BACKUP_ROOT" and err, f"expected refusal for {bad}"
        with pytest.raises(backup.BackupError):
            backup.backup_root_for(data_root)
        with pytest.raises(backup.BackupError):
            backup.check_roots(data_root, bad)

    # Symlinked sibling <data>-backups -> dir_with_archives refuses instead of following or silently splitting.
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    data2 = tmp_path / "data2"
    _seed_data(data2)
    real_ext = (tmp_path / "real-ext").resolve()
    real_ext.mkdir()
    backup.create(data2, real_ext, kind="manual", label="existing", now=FIXED_NOW)
    (data2.parent / f"{data2.name}-backups").symlink_to(real_ext, target_is_directory=True)
    _, src_s, err_s = backup.place(data2)
    assert src_s == "sibling" and "symbolic link" in err_s
    with pytest.raises(backup.BackupError, match="symbolic link"):
        backup.backup_root_for(data2)


def test_gitmirror_overview_reads_sp_mirror_root_once_for_both_mirrors_and_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gitmirror.overview() must read SP_MIRROR_ROOT once so root and every mirror row agree."""
    import subprocess

    from backend import gitmirror

    data_root = tmp_path / "data"
    data_root.mkdir()
    repo = tmp_path / "work"
    repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], env=env, check=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], env=env, check=True)

    first = (tmp_path / "m1").resolve()
    second = (tmp_path / "m2").resolve()
    first.mkdir()
    second.mkdir()

    real_get = os.environ.get
    calls: list[int] = []

    def flipping_get(key: str, default=None):  # noqa: ANN001, ANN202
        if key == "SP_MIRROR_ROOT":
            calls.append(1)
            return str(first if len(calls) == 1 else second)
        return real_get(key, default)

    monkeypatch.setattr(os.environ, "get", flipping_get)
    ov = gitmirror.overview(data_root, [("demo", str(repo))], general=True, now=FIXED_TS)
    assert len(calls) == 1
    assert ov["root"] == str(first)
    assert Path(ov["mirrors"][0]["mirror"]).parent == first


def test_unreadable_or_malformed_settings_refuses_place_and_stops_prune_and_clean_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read error, broken JSON, or wrong type in settings.json must never fall back to
    defaults during place resolution, prune, or clean_leftovers, while genuinely absent
    settings.json works and SP_BACKUP_ROOT keeps priority."""
    from unittest.mock import patch

    data = tmp_path / "data"
    _seed_data(data)
    old_root = data / "backups"
    other_root = (tmp_path / "other-backups").resolve()
    other_root.mkdir()
    now = datetime(2026, 12, 18, 12, 0, 0)

    for days_ago in range(120, 125):
        backup.create(data, old_root, kind="auto", now=now - timedelta(days=days_ago))
    part = old_root / "old.tar.gz.part"
    part.write_bytes(b"stale-leftover")
    old_ts = now.timestamp() - backup.STALE_SECONDS - 600
    os.utime(part, (old_ts, old_ts))

    # Genuinely absent settings.json resolves to data/backups.
    assert not (data / app_settings.SETTINGS_FILENAME).exists()
    assert backup.resolve_place(data) == (old_root.resolve(), "data folder")

    # Move backup.folder to other_root; baseline prune & clean_leftovers on old_root do 0 unlinks.
    app_settings.save(data, {"backup.folder": str(other_root)})
    with patch.object(Path, "unlink", autospec=True, wraps=Path.unlink) as unlink_spy:
        assert backup.prune(old_root, now, data_root=data) == []
        assert backup.clean_leftovers(old_root, now=now.timestamp(), data_root=data) == []
        assert unlink_spy.call_count == 0

    # 1. Read failure on settings.json (PermissionError): 0 unlinks in both prune and clean_leftovers.
    with (
        patch.object(app_settings, "safe_read_json", side_effect=PermissionError("mock")),
        patch.object(Path, "unlink", autospec=True, wraps=Path.unlink) as unlink_spy,
    ):
        with pytest.raises(backup.BackupError, match="settings.json"):
            backup.resolve_place(data)
        _, src, err = backup.place(data)
        assert src == "setting" and "settings.json" in err
        assert backup.prune(old_root, now, data_root=data) == []
        assert backup.clean_leftovers(old_root, now=now.timestamp(), data_root=data) == []
        assert unlink_spy.call_count == 0

    # 2. Broken JSON, explicit JSON null, wrong root/section/value types, and relative backup.folder: 0 unlinks.
    settings_file = data / app_settings.SETTINGS_FILENAME
    bad_payloads = [
        "{not valid json",
        "[]",
        '{"backup": null}',
        '{"backup": "not-an-object"}',
        '{"backup": {"folder": null}}',
        '{"backup": {"folder": 123}}',
        '{"backup": {"folder": "relative/path"}}',
    ]
    for raw in bad_payloads:
        settings_file.write_text(raw, encoding="utf-8")
        with patch.object(Path, "unlink", autospec=True, wraps=Path.unlink) as unlink_spy:
            with pytest.raises(backup.BackupError):
                backup.resolve_place(data)
            _, src, err = backup.place(data)
            assert src == "setting" and err
            assert backup.prune(old_root, now, data_root=data) == []
            assert backup.clean_leftovers(old_root, now=now.timestamp(), data_root=data) == []
            assert unlink_spy.call_count == 0

    # 2b. Explicit JSON null / invalid values for retention (horizon_days / keep_manual) and auto (enabled / every_hours):
    #     prune refuses with 0 unlinks, strict_keep_budget / strict_auto_settings raise BackupError, checkup reports CONCERN.
    for raw in (
        '{"backup": {"horizon_days": null}}',
        '{"backup": {"keep_manual": null}}',
        '{"backup": {"horizon_days": "90"}}',
    ):
        settings_file.write_text(raw, encoding="utf-8")
        with patch.object(Path, "unlink", autospec=True, wraps=Path.unlink) as unlink_spy:
            with pytest.raises(backup.BackupError):
                backup.strict_keep_budget(data)
            assert backup.prune(old_root, now, data_root=data) == []
            assert unlink_spy.call_count == 0
    for raw in (
        '{"backup": {"enabled": null}}',
        '{"backup": {"every_hours": null}}',
    ):
        settings_file.write_text(raw, encoding="utf-8")
        with pytest.raises(backup.BackupError):
            backup.strict_auto_settings(data)
        finding = checkup.backup(ViewStore(data), now.timestamp())
        assert finding["status"] == checkup.CONCERN

    # 2c. Control: genuinely absent backup section or absent folder/retention/auto keys use defaults normally.
    for ok_raw in ("{}", '{"backup": {}}', '{"other": 1}'):
        settings_file.write_text(ok_raw, encoding="utf-8")
        assert backup.resolve_place(data) == (old_root.resolve(), "data folder")
        assert backup.strict_keep_budget(data) == dict(backup.DEFAULT_KEEP)
        assert backup.strict_auto_settings(data) == (True, 6)

    # 3. Symlinked settings.json (including broken symlink on POSIX): 0 unlinks.
    if os.name == "posix":
        settings_file.unlink()
        settings_file.symlink_to(tmp_path / "missing-settings-target.json")
        with patch.object(Path, "unlink", autospec=True, wraps=Path.unlink) as unlink_spy:
            with pytest.raises(backup.BackupError, match="symbolic link"):
                backup.resolve_place(data)
            assert backup.prune(old_root, now, data_root=data) == []
            assert backup.clean_leftovers(old_root, now=now.timestamp(), data_root=data) == []
            assert unlink_spy.call_count == 0
        settings_file.unlink()
        settings_file.write_text("{not valid json", encoding="utf-8")

    # 4. SP_BACKUP_ROOT keeps priority even while settings.json is broken / unreadable.
    env_root = (tmp_path / "env-backups").resolve()
    env_root.mkdir()
    monkeypatch.setenv("SP_BACKUP_ROOT", str(env_root))
    assert backup.resolve_place(data) == (env_root, "SP_BACKUP_ROOT")
    with patch.object(app_settings, "safe_read_json", side_effect=PermissionError("mock")):
        assert backup.resolve_place(data) == (env_root, "SP_BACKUP_ROOT")
    monkeypatch.delenv("SP_BACKUP_ROOT")

    # Every archive and leftover in the former folder survived untouched.
    assert len(backup.list_archives(old_root)) == 5
    assert part.is_file()
