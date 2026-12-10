from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
import tarfile
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup, messagedb, storage_sync
from backend.routers import setup
from backend.server import create_app


def test_setup_warns_before_opening_a_synced_root(tmp_path, monkeypatch, caplog):
    local = tmp_path / "local"
    synced = tmp_path / "shared"
    data = synced / "nested" / "records"
    local.mkdir()
    data.mkdir(parents=True)
    (synced / ".dropbox").touch()
    monkeypatch.setattr(setup, "ENV_PATH", tmp_path / ".env")

    with TestClient(create_app(data_root=local, watch=False)) as client:
        response = client.post("/api/setup/data-root", json={"path": str(data)})
        assert response.status_code == 409
        assert response.json()["sync"]["provider"] == "Dropbox"
        assert client.get("/api/setup/info").json()["data_root"] == str(local)
        assert list(data.iterdir()) == []

    with TestClient(create_app(data_root=data, watch=False)) as client:
        current = client.get("/api/setup/storage-safety").json()
        assert current["sync"] == {"provider": "Dropbox", "root": str(synced.resolve())}
        assert client.get("/api/setup/info").json()["data_root"] == str(data)

    records = [entry.getMessage() for entry in caplog.records if entry.name == storage_sync.log.name]
    assert any("Dropbox" in message and "Setup" in message for message in records)
    assert all(str(synced) not in message for message in records)


def test_sync_imitation_keeps_a_partial_copy_and_ignores_conflicting_rows(tmp_path):
    archive = tmp_path / "messages-archive"
    archive.mkdir()

    def legacy(path: Path, key: str):
        with path.open("w", encoding="utf-8", newline="") as output:
            rows = csv.DictWriter(output, fieldnames=["id", "from_agent", "to_agent", "text"])
            rows.writeheader()
            rows.writerow({"id": key, "from_agent": "sender", "to_agent": "recipient", "text": key})

    legacy(archive / "2026-12.csv", "saved")
    foreign = archive / "2026-12 (agent's conflicted copy 2026-12-08).csv"
    legacy(foreign, "foreign")
    pending = tmp_path / "tasks.sync-conflict-20261208-121212-TEST.csv"
    warnings = storage_sync.StorageSync(tmp_path)
    assert str(pending) not in warnings.report()["conflicts"]
    with pending.open("wb") as recipient:
        recipient.write(b"id,title\ntk_incomplete,")
        recipient.flush()
        warnings.note_event(str(pending))
        assert str(pending) in warnings.report()["conflicts"]

    messagedb.initialize(tmp_path)
    with messagedb.connection(tmp_path) as db:
        assert db.execute("SELECT id FROM messages ORDER BY id").fetchall()[0][0] == "saved"
        assert db.execute("SELECT count(*) FROM messages WHERE id='foreign'").fetchone()[0] == 0
    assert foreign.is_file() and pending.read_bytes().endswith(b"tk_incomplete,")


def test_sync_imitation_reports_a_main_only_sqlite_copy_without_opening_it(tmp_path):
    working = tmp_path / "working"
    working.mkdir()
    source = working / "sp.sqlite"
    replica = working / "sp (1).sqlite"
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE accepted (id text)")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("INSERT INTO accepted VALUES ('confirmed')")
        db.commit()
        replica.write_bytes(source.read_bytes())
        assert db.execute("SELECT id FROM accepted").fetchone()[0] == "confirmed"

        initial = replica.read_bytes()
        warnings = storage_sync.StorageSync(working)
        assert warnings.report()["conflicts"] == [str(replica)]
        assert replica.read_bytes() == initial
        assert (working / "sp.sqlite-wal").is_file()

        archives = tmp_path / "backups"
        archives.mkdir()
        name = backup.archive_name(datetime(2026, 12, 8, 12), "manual")
        with tarfile.open(archives / f"{name}.tar.gz", "w:gz") as bundle:
            bundle.add(replica, arcname=messagedb.NAME)
        verified = backup.verify(archives, name)
        assert not verified["ok"] and "completed backup" in " ".join(verified["problems"])
        with pytest.raises(backup.BackupError, match="completed backup"):
            backup.restore(archives, name, working)
        assert db.execute("SELECT id FROM accepted").fetchone()[0] == "confirmed"
        assert replica.read_bytes() == initial


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_verify_rejects_sqlite_sidecars_even_with_a_valid_archive_checksum(tmp_path, suffix):
    file = tmp_path / "placeholder"
    file.write_bytes(b"synthetic")
    name = backup.archive_name(datetime(2026, 12, 8, 12), "manual")
    archive = tmp_path / f"{name}.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(file, arcname=messagedb.NAME)
        bundle.add(file, arcname=messagedb.NAME + suffix)
    metadata = {"files": 2, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    (tmp_path / f"{name}.json").write_text(json.dumps(metadata), encoding="utf-8")

    result = backup.verify(tmp_path, name)
    assert not result["ok"] and "without WAL or SHM" in " ".join(result["problems"])


def test_dropbox_account_paths_are_checked_after_resolving_a_link(tmp_path, monkeypatch):
    home = tmp_path / "user"
    sync = tmp_path / "renamed"
    config = home / ".dropbox"
    config.mkdir(parents=True)
    sync.mkdir()
    (config / "info.json").write_text(json.dumps({"business": {"path": str(sync)}}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    link = tmp_path / "normal-name"
    try:
        link.symlink_to(sync, target_is_directory=True)
    except OSError:
        link = sync
    got = storage_sync.synced_folder(link / "future-records")
    assert got == {"provider": "Dropbox", "root": str(sync.resolve())}
