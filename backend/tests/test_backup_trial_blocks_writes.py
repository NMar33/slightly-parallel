"""Agents write while the scheduled backup proves its archive.

``server._scheduled_backup`` holds ``backup.BUSY`` while it makes the archive
and gives it back before the trial: task writes wait for that lock and answer
503 when they do not get it. The trial reads the finished archive in a folder
of its own, so it needs nothing the writes change. On a large data folder it
lasts minutes; here an event stands for that time.
"""

from __future__ import annotations

import csv
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as NoAnswer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup, msgledger, server
from tests.conftest import make_chat, make_task
from tests.test_restore_pause import _run_loop_in_thread

#: Bounds a hang only: nothing here waits for time to pass.
HANG_S = 30
AGENT = "cc-7e57ba01"


@pytest.mark.skipif(not hasattr(__import__("tarfile"), "data_filter"), reason="restore needs tarfile's data filter")
def test_task_writes_and_messages_land_while_the_scheduled_backup_tries_its_archive(tmp_path: Path, monkeypatch) -> None:
    """Three writes over HTTP, all sent and answered while the trial is held: 3 of 3 accepted."""
    root, archives = tmp_path / "data", tmp_path / "backups"
    make_chat(root, "alpha", AGENT, [("2026-09-01 10:00", "start", "started")])
    monkeypatch.setenv("SP_BACKUP_ROOT", str(archives))
    monkeypatch.setattr(server, "BACKUP_TICK_SECONDS", 0.01)

    held, release, finished = threading.Event(), threading.Event(), threading.Event()
    made: list = []
    unpack, scheduled = backup._extract, server._scheduled_backup

    def held_unpack(archive: Path, dest: Path) -> Path:
        held.set()
        assert release.wait(2 * HANG_S), "the test never released the trial"
        return unpack(archive, dest)

    def watched_turn(*args):
        try:
            result = scheduled(*args)
            if result[0] is not None:
                made.append(result[0])
            return result
        finally:
            finished.set()

    monkeypatch.setattr(server, "_scheduled_backup", watched_turn)
    app = server.create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=3) as pool:
        task = make_task(client, "acknowledged before the backup")
        first = client.post("/api/messages", json={"to": AGENT, "text": "sent before the backup"})
        assert first.status_code == 201, first.text

        writes = {
            "task write": ("/api/tasks", {"project": "alpha", "title": "written during the trial", "status": "todo",
                                          "actor": "operator", "created_date": "2609-01", "created_time": "10:00"}),
            "task report": (f"/api/tasks/{task}/report", {"agent_id": AGENT, "summary": "done during the trial"}),
            "message": ("/api/messages", {"to": AGENT, "text": "sent during the trial"}),
        }
        answers: dict[str, str] = {}
        monkeypatch.setattr(backup, "_extract", held_unpack)
        stop, loop = _run_loop_in_thread(lambda: server._backup_loop(app))
        try:
            assert held.wait(HANG_S), "the scheduled backup never reached its trial restore"
            sent = {name: pool.submit(client.post, path, json=body) for name, (path, body) in writes.items()}
            for name, reply in sent.items():
                try:
                    got = reply.result(HANG_S)
                    answers[name] = "accepted" if got.is_success else f"{got.status_code} {got.json()['detail']}"
                except NoAnswer:
                    answers[name] = f"no answer in {HANG_S} s"
            assert not finished.is_set(), "the trial was not held while the writes were sent"
        finally:
            release.set()
            ended = finished.wait(HANG_S)
            stop.set()
            loop.join(HANG_S)
            monkeypatch.setattr(backup, "_extract", unpack)

    # The backup itself is whole: it ended, passed its trial, and holds what was acknowledged before it.
    assert ended and len(made) == 1, f"the scheduled backup did not complete: {made}"
    checked = backup.last_trial(archives)
    assert checked is not None and checked["name"] == made[0].name and checked["ok"], checked
    clean = tmp_path / "restored"
    clean.mkdir()
    backup.restore(archives, made[0].name, clean)
    with open(clean / "tasks.csv", encoding="utf-8", newline="") as fh:
        assert [row["title"] for row in csv.DictReader(fh)] == ["acknowledged before the backup"]
    assert [row["text"] for row in msgledger.read_rows(clean)] == ["sent before the backup"]

    accepted = [name for name, answer in answers.items() if answer == "accepted"]
    assert len(accepted) == 3, f"{len(accepted)} of 3 writes accepted while the trial restore was held: {answers}"
