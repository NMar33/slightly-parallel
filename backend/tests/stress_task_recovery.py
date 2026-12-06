"""Opt-in diagnostic scenarios. Run pytest tests/stress_task_recovery.py explicitly."""
import errno
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest
from fastapi.testclient import TestClient

from backend import csvio, nowlib, taskevents, tasklib
from backend.server import create_app
from tests.test_now_capture_race import AGENT, _at, _chat


def _open(root):
    return TestClient(create_app(data_root=root, watch=False, run_monitor=False),
                      raise_server_exceptions=False)


@pytest.fixture()
def captured(tmp_path):
    root = tmp_path / "data"
    at = _at(-2)
    message = "#now check the synthetic export"
    _chat(root, [(at, message, "")])
    (root / "now.json").write_text('{"since":"2000-01-01T00:00:00"}', encoding="utf-8")
    return root, at, message


def _write(client):
    return client.post("/api/tasks", json={"created_date": "2611-30", "created_time": "12:00",
                       "project": "alpha", "agent_id": AGENT, "title": "Check the export", "tags": "ag_idea"})


def test_late_create_and_fallback_leave_one_card(captured, monkeypatch):
    root, at, message = captured
    entered, release, adopting, decided = Event(), Event(), Event(), Event()
    create = tasklib.create_entity

    def delayed(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(20), "test did not release the first write"
        return create(*args, **kwargs)

    write_card = nowlib._write_card

    def adopt_after_decision(*args, **kwargs):
        decided.set()
        return write_card(*args, **kwargs)

    monkeypatch.setattr(nowlib, "_write_card", adopt_after_decision)
    monkeypatch.setattr(tasklib, "create_entity", delayed)
    with _open(root) as client, ThreadPoolExecutor(max_workers=2) as pool:
        store = client.app.state.store
        first = pool.submit(_write, client)
        try:
            assert entered.wait(15), "the first request never reached task persistence"
            with pytest.raises(TimeoutError):
                first.result(timeout=0)
            _chat(root, [(at, message, "client stopped waiting")])
            store.rebuild()
            def run_fallback():
                adopting.set()
                return nowlib.adopt(store)

            adoption = pool.submit(run_fallback)
            assert adopting.wait(15)
            # An independent fallback can decide before persistence resumes.
            # A serialized one waits at its lock; let the writer finish too.
            decided.wait(timeout=3)
        finally:
            release.set()
        response = first.result(timeout=20)
        adoption.result(timeout=20)
        assert response.status_code == 201, response.text
        rows = csvio.read_rows(root / "tasks.csv")
        assert len(rows) == 1, (response.status_code, [(r["id"], r["title"]) for r in rows])
        assert rows[0]["id"] == response.json()["metadata"]["id"]
        assert rows[0]["status"] == "doing"


def test_restart_and_retry_complete_interrupted_task_history(captured, monkeypatch):
    root, _, _ = captured
    append = taskevents.append_rows_raw
    failed = []

    def full_disk(path, columns, rows, **kwargs):
        starts = [row for row in rows if row[columns.index("field")] == "started"]
        if starts and not failed:
            failed.append(starts[0][columns.index("task_id")])
            raise OSError(errno.ENOSPC, "injected before the started event")
        return append(path, columns, rows, **kwargs)

    with _open(root) as client, monkeypatch.context() as patch:
        patch.setattr(taskevents, "append_rows_raw", full_disk)
        assert _write(client).status_code == 507
        assert len(failed) == 1
    with _open(root) as reopened:
        retry = _write(reopened)
        rows = csvio.read_rows(root / "tasks.csv")
        history = csvio.read_rows(root / "task_events.csv")
        starts = [r for r in history if r.get("field") == "started" and r.get("task_id") == failed[0]]
        assert ([r["id"] for r in rows], len(starts)) == (failed, 1), (retry.status_code, retry.text, starts)
        assert AGENT + "#1" in starts[0]["new_value"]
