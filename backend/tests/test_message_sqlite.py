"""Crash and recovery boundaries shared by the server and the installed hooks."""
import csv
import json
import multiprocessing
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from backend import messagedb, msgledger


def _message(root):
    return msgledger.add(root, project="sample", from_agent="sender", to_agent="reader", text="example")


def _interrupted_writer(root, ready):
    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from backend.server import create_app, operator_cookie

    transaction = msgledger.transaction

    @contextmanager
    def pause_before_commit(data_root):
        with transaction(data_root) as db:
            yield db
            ready.set()
            time.sleep(60)

    app = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app, base_url="http://127.0.0.1:8123") as client:
        client.cookies.set(*operator_cookie(app))
        msgledger.transaction = pause_before_commit
        response = client.post("/api/messages", json={"to": "cc-reader", "text": "uncommitted"})
        raise AssertionError(response.text)


def test_process_death_rolls_back_each_interrupted_write(tmp_path):
    first = _message(tmp_path)
    folder = tmp_path / "projects/sample/chats/cc-reader"
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"agent_id": "cc-reader", "project": "sample", "tool": "claude-code"}))
    ctx = multiprocessing.get_context("spawn")
    for _ in range(5):
        ready = ctx.Event()
        writer = ctx.Process(target=_interrupted_writer, args=(tmp_path, ready))
        writer.start()
        try:
            assert ready.wait(30)
        finally:
            writer.kill()
            writer.join(10)
        assert not writer.is_alive()
        with messagedb.connection(tmp_path) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert msgledger.read_all_rows(tmp_path) == [first]


def test_hook_leaves_a_receipt_offline_and_late_send_cannot_replace_landing(tmp_path):
    root = tmp_path
    folder = root / "projects/sample/chats/reader"
    folder.mkdir(parents=True)
    msg = _message(root)
    msgledger.claim_terminal(root, msg["id"], "pane", "sending")
    notice = msgledger.wake_text(msg)
    assert msgledger.take_marker(root, "reader", notice, 2, folder=folder)
    assert msgledger.take_marker(root, "reader", notice, 2, folder=folder) is None
    assert not msgledger.find(root, msg["id"])["landed_at"]
    receipt, = (folder / "message-receipts").glob("*.json")
    saved = receipt.read_bytes()
    messagedb.initialize(root)
    msgledger.reconcile(root)
    assert not receipt.exists()
    delivered = msgledger.find(root, msg["id"])
    assert delivered["landed_turn"] == "2"
    msgledger.finish_terminal(root, msg["id"], sent=True)
    receipt.write_bytes(saved)
    msgledger.reconcile(root)
    assert not receipt.exists()
    assert msgledger.find(root, msg["id"]) == delivered
    receipt.write_text(json.dumps({**json.loads(saved), "attempt": 5}))
    msgledger.reconcile(root)
    assert receipt.exists()


def test_reading_a_hook_receipt_does_not_block_an_unrelated_send(tmp_path, monkeypatch):
    folder = tmp_path / "projects/sample/chats/reader"
    folder.mkdir(parents=True)
    msg = _message(tmp_path)
    assert msgledger.claim_for_hook(tmp_path, "reader", folder=folder)
    receipt, = (folder / "message-receipts").glob("*.json")
    reading, release = Event(), Event()
    read_text = Path.read_text

    def pause_receipt(path, *args, **kwargs):
        if path == receipt:
            reading.set()
            assert release.wait(10)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", pause_receipt)
    monkeypatch.setattr(msgledger, "MESSAGE_LEDGER_LOCK_TIMEOUT_S", 0.1)
    with ThreadPoolExecutor(max_workers=1) as workers:
        application = workers.submit(msgledger.reconcile, tmp_path)
        try:
            assert reading.wait(10)
            sent = msgledger.add(tmp_path, project="sample", from_agent="sender", to_agent="other", text="separate")
        finally:
            release.set()
        application.result(timeout=10)
    assert msgledger.find(tmp_path, sent["id"]) == sent
    assert msgledger.find(tmp_path, msg["id"])["delivered_via"] == "hook"
    assert not receipt.exists()


def test_waiting_reasons_only_touch_named_pending_messages(tmp_path):
    pending, unrelated, archived, delivered, invalid = [_message(tmp_path) for _ in range(5)]
    with messagedb.connection(tmp_path, write=True) as db:
        db.execute("UPDATE messages SET archived=1 WHERE id=?", (archived["id"],))
        db.execute("UPDATE messages SET delivered_via='hook' WHERE id=?", (delivered["id"],))
    msgledger.remember_waiting(tmp_path, {
        pending["id"]: "draft", archived["id"]: "draft", delivered["id"]: "draft", invalid["id"]: "invalid",
    })

    assert msgledger.find(tmp_path, pending["id"])["wait_reason"] == "draft"
    for row in (unrelated, archived, delivered, invalid):
        assert msgledger.find(tmp_path, row["id"])["wait_reason"] == ""


def test_import_current_and_archive_then_reopen_and_export(tmp_path):
    fields = ["id", "from_agent", "to_agent", "text", "_return_key"]
    archive = tmp_path / "messages-archive"
    archive.mkdir()
    sources = [tmp_path / "messages.csv", archive / "2025-01.csv"]
    for path, rows in zip(sources, [[("a", "current")], [("a", "older"), ("b", "archived")]], strict=True):
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(fields)
            writer.writerows((key, "a", "b", text, "return-" + key) for key, text in rows)
    messagedb.initialize(tmp_path)
    messagedb.initialize(tmp_path)
    assert all(not p.exists() and p.with_suffix(".csv.imported").is_file() for p in sources)
    assert [(r["id"], r["text"]) for r in msgledger.read_all_rows(tmp_path)] == [("a", "current"), ("b", "archived")]
    assert [r["id"] for r in msgledger.archived_rows(tmp_path)] == ["b"]
    assert msgledger.find_return(tmp_path, "return-b")["id"] == "b"


def test_backup_copies_committed_wal_while_reader_and_writer_are_open(tmp_path):
    first = _message(tmp_path)
    with messagedb.connection(tmp_path) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
        second = _message(tmp_path)
        snapshot = tmp_path / "backup" / messagedb.NAME
        snapshot.parent.mkdir()
        with messagedb.connection(tmp_path, write=True) as writer:
            writer.execute("DELETE FROM messages")
            messagedb.backup(tmp_path / messagedb.NAME, snapshot)
        assert reader.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    assert msgledger.read_all_rows(snapshot.parent) == [first, second]


def test_invalid_csv_rolls_back_and_keeps_the_sources(tmp_path):
    source = tmp_path / "messages.csv"
    source.write_text('id,from_agent,to_agent,text\n1,a,b,ok\n2,a,b,"incomplete\n')
    with pytest.raises(csv.Error):
        messagedb.initialize(tmp_path)
    assert source.exists()
    assert not source.with_suffix(".csv.imported").exists()


def test_project_csv_resumes_a_partial_append_and_picks_up_an_older_unread_message(tmp_path, monkeypatch):
    from backend import msgarchive
    older = _message(tmp_path)
    msgledger.add(tmp_path, project="sample", from_agent="sender", to_agent="second",
                  text='multiline, "quoted"\nПривет')
    monkeypatch.setenv("SP_NOW", "2026-11-30T23:59:58")
    second, = msgledger.inbox(tmp_path, "second")["unread"]
    real_sync = msgarchive.os.fsync

    def interrupted(fd):
        msgarchive.os.ftruncate(fd, msgarchive.os.fstat(fd).st_size - 13)
        raise OSError("interrupted export")

    with monkeypatch.context() as patch:
        patch.setattr(msgarchive.os, "fsync", interrupted)
        with pytest.raises(OSError, match="interrupted export"):
            msgarchive.export_completed(tmp_path)
    assert msgarchive.os.fsync is real_sync
    msgarchive.export_completed(tmp_path)
    november = tmp_path / "message-exports" / "project-sample.csv"
    original = november.read_bytes()
    with november.open(encoding="utf-8", newline="") as fh:
        assert list(csv.DictReader(fh)) == [second]
    monkeypatch.setenv("SP_NOW", "2026-12-01T00:00:01")
    first, = msgledger.inbox(tmp_path, "reader")["unread"]
    assert first["id"] == older["id"]
    msgarchive.export_completed(tmp_path)
    msgarchive.export_completed(tmp_path)
    assert november.read_bytes().startswith(original)
    with november.open(encoding="utf-8", newline="") as fh:
        assert list(csv.DictReader(fh)) == [second, first]


def test_project_csv_limits_and_switch_preserve_the_database(tmp_path, monkeypatch, caplog):
    from backend import app_settings, msgarchive
    monkeypatch.setattr(msgarchive, "CSV_MB", 1200)
    app_settings.save(tmp_path, {app_settings.MESSAGE_CSV: False})
    for name in ("sample", "another"):
        for i in range(3):
            msgledger.add(tmp_path, project=name, from_agent="sender", to_agent="reader", text=str(i) * 490)
    msgledger.inbox(tmp_path, "reader")
    msgarchive.export_completed(tmp_path)
    assert not (tmp_path / "message-exports").exists()
    app_settings.save(tmp_path, {app_settings.MESSAGE_CSV: True, app_settings.MESSAGE_CSV_MB: 0})
    msgarchive.export_completed(tmp_path)
    files = list((tmp_path / "message-exports").glob("*.csv"))
    assert len(files) == 2 and all(f.stat().st_size > 1200 for f in files)
    app_settings.save(tmp_path, {app_settings.MESSAGE_CSV_MB: 1})
    with caplog.at_level("INFO", logger=msgarchive.log.name):
        msgarchive.export_completed(tmp_path)
    for path in files:
        assert path.stat().st_size <= 1200
        with path.open(encoding="utf-8", newline="") as fh:
            last, = csv.DictReader(fh)
        assert path.name == msgarchive.export_filename(last["project"])
        assert f"removed 2 messages through {last['sent_at'][:10]}" in caplog.text
    assert len(msgledger.read_all_rows(tmp_path)) == 6


def test_project_restore_preserves_the_copy_and_its_append_position(tmp_path):
    from backend import msgarchive, project_admin
    from backend.db import ViewStore
    (tmp_path / "projects/sample").mkdir(parents=True)
    first = _message(tmp_path)
    msgledger.inbox(tmp_path, "reader")
    msgarchive.export_completed(tmp_path)
    csv_path = tmp_path / "message-exports/project-sample.csv"
    before = csv_path.read_bytes()
    store = ViewStore(tmp_path)
    deleted = project_admin.delete_project_data(store, "sample")
    assert not csv_path.exists()
    assert not msgledger.read_all_rows(tmp_path)
    from pathlib import Path
    project_admin.restore_project_archive(store, Path(deleted["trash"]))
    second = _message(tmp_path)
    msgledger.inbox(tmp_path, "reader")
    msgarchive.export_completed(tmp_path)
    assert csv_path.read_bytes().startswith(before)
    with csv_path.open(encoding="utf-8", newline="") as fh:
        assert [row["id"] for row in csv.DictReader(fh)] == [first["id"], second["id"]]


@pytest.mark.parametrize("failure", [messagedb.LedgerReadUnavailable, messagedb.LedgerDamaged, FileNotFoundError])
def test_manual_backup_aborts_when_message_snapshot_fails(tmp_path, monkeypatch, failure):
    from backend import backup
    root = tmp_path / "data"
    root.mkdir()
    (root / "notes.txt").write_text("other data")
    _message(root)

    def unavailable(path, output):
        raise failure("snapshot failed")

    monkeypatch.setattr(messagedb, "backup", unavailable)
    dest = tmp_path / "archives"
    with pytest.raises(backup.BackupError, match="snapshot failed"):
        backup.create(root, dest, kind="manual")
    assert not list(dest.iterdir())


@pytest.mark.parametrize("damage", ["missing", "truncated"])
def test_project_csv_recovers_committed_and_pending_rows(tmp_path, monkeypatch, damage):
    from backend import msgarchive
    first = _message(tmp_path)
    msgledger.inbox(tmp_path, "reader")
    msgarchive.export_completed(tmp_path)
    second = _message(tmp_path)
    msgledger.inbox(tmp_path, "reader")
    with monkeypatch.context() as patch:
        def stop_before_append(root, state):
            raise OSError("interrupted before append")
        patch.setattr(msgarchive, "_flush_export", stop_before_append)
        with pytest.raises(OSError, match="interrupted before append"):
            msgarchive.export_completed(tmp_path)
    folder = tmp_path / "message-exports"
    target = folder / "project-sample.csv"
    if damage == "missing":
        target.unlink()
    else:
        target.write_bytes(target.read_bytes()[:12])
    other = msgledger.add(tmp_path, project="another", from_agent="sender", to_agent="reader", text="another project")
    msgledger.inbox(tmp_path, "reader")
    for _ in range(2):
        msgarchive.export_completed(tmp_path)
    for path, ids in [(target, [first["id"], second["id"]]), (folder / "project-another.csv", [other["id"]])]:
        with path.open(encoding="utf-8", newline="") as fh:
            assert sorted(row["id"] for row in csv.DictReader(fh)) == sorted(ids)


def _paused_hook(root, notice, observed, resume):
    from contextlib import contextmanager
    observe = msgledger._observation

    @contextmanager
    def pause_after_read(*args, **kwargs):
        with observe(*args, **kwargs) as rows:
            observed.set()
            assert resume.wait(30)
            yield rows

    msgledger._observation = pause_after_read
    folder = root / "projects/sample/chats/reader"
    assert msgledger.take_marker(root, "reader", notice, 17, folder=folder)


def test_restore_waits_for_an_independent_hook_before_swapping_chats(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from backend import backup, hookshared
    root = tmp_path / "data"
    folder = root / "projects/sample/chats/reader"
    folder.mkdir(parents=True)
    msg = _message(root)
    msgledger.claim_terminal(root, msg["id"], "pane", "sending")
    archives = tmp_path / "archives"
    snapshot = backup.create(root, archives, kind="manual")
    ctx = multiprocessing.get_context("spawn")
    observed, resume = ctx.Event(), ctx.Event()
    hook = ctx.Process(target=_paused_hook, args=(root, msgledger.wake_text(msg), observed, resume))
    contended = Event()
    try_lock = hookshared.try_lock

    def observe_lock(fh):
        held = try_lock(fh)
        if not held:
            contended.set()
        return held

    monkeypatch.setattr(hookshared, "try_lock", observe_lock)
    hook.start()
    try:
        assert observed.wait(30)
        with ThreadPoolExecutor(max_workers=1) as pool:
            restoring = pool.submit(backup.restore, archives, snapshot.name, root)
            try:
                assert contended.wait(5)
                assert not restoring.done()
            finally:
                resume.set()
            restoring.result(timeout=30)
    finally:
        resume.set()
        hook.join(30)
        if hook.is_alive():
            hook.kill()
            hook.join()
    assert hook.exitcode == 0
    msgledger.reconcile(root)
    assert msgledger.find(root, msg["id"])["landed_turn"] == ""
    assert not list((folder / "message-receipts").glob("*.json"))


def test_size_limit_deletes_oldest_read_day_and_preserves_young_and_disputed_rows(tmp_path, monkeypatch, caplog):
    from datetime import date, timedelta
    from backend import app_settings, msgarchive
    start = date(2025, 1, 1)
    def stamp(day):
        return (start + timedelta(days=day)).isoformat() + "T12:00:00"

    messagedb.initialize(tmp_path)
    with messagedb.connection(tmp_path, write=True) as db:
        db.executemany("INSERT INTO messages(id,sent_at) VALUES(?,?)",
                       [(f"day-{day}-{i}", stamp(day)) for day in range(1, 92) for i in range(20)])
        # The two oldest read days have the same sent_at, so deletion has to use read_at.
        db.executemany("INSERT INTO messages(id,sent_at,read_at,delivered_at,delivered_via,text) VALUES(?,?,?,?,?,?)",
                       [(f"{prefix}-{i}", stamp(0), stamp(day), stamp(0), "inbox", "x" * 6000)
                        for prefix, day in [("old", 0), ("next", 1), ("young", 2)] for i in range(32)])
        db.execute("INSERT INTO messages(id,sent_at,read_at,delivered_at,delivered_via,strayed) "
                   "VALUES('disputed',?,?,?,'terminal','other')", (stamp(0),) * 3)
        db.execute("INSERT INTO messages(id,sent_at,read_at) VALUES('unsent',?,?)", (stamp(0),) * 2)
        db.execute("INSERT INTO messages(id,sent_at,read_at,delivered_at,delivered_via,terminal_state) "
                   "VALUES('uncertain',?,?,?,'terminal','uncertain')", (stamp(0),) * 3)
        db.execute("INSERT INTO receipts VALUES('old-0',1,'land')")
        db.commit()
        db.execute("VACUUM")
        size = msgarchive._database_bytes(db)
    # Enough calendar time for a long vacation but still only 91 active days.
    monkeypatch.setenv("SP_NOW", "2026-12-01T12:00:00")
    monkeypatch.setattr(msgarchive, "CSV_MB", size - 1)
    assert msgarchive.prune_database(tmp_path) == 0
    app_settings.save(tmp_path, {app_settings.MESSAGE_DB_MB: 1, app_settings.MESSAGE_CSV: False})
    assert msgarchive.prune_database(tmp_path) == 32
    assert "32 messages" in caplog.text and "2025-01-01 through 2025-01-01" in caplog.text
    with messagedb.connection(tmp_path) as db:
        assert msgarchive._database_bytes(db) <= size - 1
        assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM messages WHERE id LIKE 'next-%'").fetchone()[0] == 32
    monkeypatch.setattr(msgarchive, "CSV_MB", 1)
    assert msgarchive.prune_database(tmp_path) == 32
    monkeypatch.setenv("SP_NOW", "2028-01-01T12:00:00")
    assert msgarchive.prune_database(tmp_path) == 0
    with messagedb.connection(tmp_path) as db:
        assert db.execute("SELECT count(*) FROM messages WHERE id LIKE 'young-%'").fetchone()[0] == 32
        assert db.execute("SELECT count(*) FROM messages WHERE id LIKE 'day-%'").fetchone()[0] == 91 * 20
        assert db.execute("SELECT count(*) FROM messages WHERE id IN ('unsent','uncertain','disputed')").fetchone()[0] == 3


def test_csv_retains_deleted_database_text_until_its_own_size_limit(tmp_path, monkeypatch):
    from backend import app_settings, msgarchive
    ids = []
    for day in range(1, 4):
        monkeypatch.setenv("SP_NOW", f"2025-01-{day:02}T12:00:00")
        msg = _message(tmp_path)
        ids.append(msg["id"])
        msgledger.inbox(tmp_path, "reader")
    msgarchive.export_completed(tmp_path)
    path = tmp_path / "message-exports/project-sample.csv"
    original = path.read_bytes()
    # Simulate the independent lifetime of rows already retired from SQLite.
    with messagedb.connection(tmp_path, write=True) as db:
        db.execute("DELETE FROM messages WHERE id IN (?,?)", tuple(ids[1:]))
    monkeypatch.setattr(msgarchive, "CSV_MB", len(original) - 1)
    app_settings.save(tmp_path, {app_settings.MESSAGE_CSV_MB: 1})
    msgarchive.export_completed(tmp_path)
    with path.open(encoding="utf-8", newline="") as fh:
        assert [row["id"] for row in csv.DictReader(fh)] == ids[1:]


def test_live_server_reads_committed_wal_after_writes_restore_and_root_switch(tmp_path):
    from fastapi.testclient import TestClient
    from backend import backup
    from backend.server import create_app

    root, other, archives = (tmp_path / name for name in ("data", "other", "archives"))
    root.mkdir()
    other.mkdir()
    app = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app) as client:
        def ids():
            response = client.get("/api/messages")
            assert response.status_code == 200, response.text
            return {row["id"] for row in response.json()["messages"]}

        assert ids() == set()
        first = _message(root)["id"]
        snapshot = backup.create(root, archives, kind="manual")
        second = _message(root)["id"]
        wal = root / (messagedb.NAME + "-wal")
        assert wal.stat().st_size > 0
        with messagedb.connection(root, write=True) as writer:
            writer.execute("DELETE FROM messages")
            assert ids() == {first, second}
            writer.rollback()
        backup.restore(archives, snapshot.name, root)
        assert ids() == {first}
        assert _message(root)["id"] in ids()
        app.state.swap_data_root(other)
        assert not wal.exists()
        assert ids() == set()
        assert _message(other)["id"] in ids()
    assert not (other / (messagedb.NAME + "-wal")).exists()
    assert not (other / (messagedb.NAME + "-shm")).exists()


def test_failed_wal_reopen_rolls_back_data_and_restores_live_session(tmp_path, monkeypatch):
    import sqlite3
    from backend import backup
    from backend.file_safety import FileSafetyError, acquire_flock, lock_path
    root, archives = tmp_path / "data", tmp_path / "backups"
    root.mkdir()
    first = _message(root)
    tasks = root / "tasks.csv"
    tasks.write_text("archived")
    snapshot = backup.create(root, archives, kind="manual")
    tasks.write_text("live")
    second = _message(root)
    with messagedb.server_session() as session:
        session.point_at(root)
        reopen = session._open
        def fail_once():
            monkeypatch.setattr(session, "_open", reopen)
            with pytest.raises(FileSafetyError, match="could not acquire flock"):
                with acquire_flock(lock_path(tasks), timeout_s=0):
                    pass
            raise sqlite3.OperationalError("injected reopen failure")
        monkeypatch.setattr(session, "_open", fail_once)
        with pytest.raises(backup.BackupError, match="injected reopen failure"):
            backup.restore_with_safety(archives, snapshot.name, root)
        with acquire_flock(lock_path(tasks), timeout_s=0):
            assert tasks.read_text() == "live"
        assert session.db is not None
        assert {row["id"] for row in msgledger.read_all_rows(root)} == {first["id"], second["id"]}
        assert _message(root)["id"] in {row["id"] for row in msgledger.read_all_rows(root)}


def test_unreadable_archived_database_is_rejected_before_swap(tmp_path, monkeypatch):
    from backend import backup
    root, archives = tmp_path / "data", tmp_path / "backups"
    root.mkdir()
    first = _message(root)
    with monkeypatch.context() as patch:
        patch.setattr(messagedb, "backup", lambda src, dest: dest.write_bytes(b"invalid snapshot"))
        archive = backup.create(root, archives, kind="manual")
    live = root / "live.txt"
    live.write_text("keep")
    with messagedb.server_session() as session:
        session.point_at(root)
        original_connection = session.db
        with pytest.raises(backup.BackupError, match="cannot restore sp.sqlite"):
            backup.restore(archives, archive.name, root)
        with pytest.raises(backup.BackupError, match="cannot restore sp.sqlite"):
            backup.restore_with_safety(archives, archive.name, root)
        assert [item.name for item in backup.list_archives(archives)] == [archive.name]
        assert live.read_text() == "keep"
        assert session.db is original_connection
        assert msgledger.find(root, first["id"]) == first
