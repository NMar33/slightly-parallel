"""Task statistics keep chat and Git caches within one data root."""

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from backend import statslib, taskwork
from backend.db import ViewStore
from tests.conftest import make_chat, make_task


def test_task_stats_do_not_reuse_another_roots_turns_or_work(client: TestClient, data_root: Path,
                                                             tmp_path: Path, monkeypatch) -> None:
    task_id = make_task(client, "Track work", project="ALPHA")
    other_root = tmp_path / "other-data"
    shutil.copytree(data_root, other_root)
    first, second = client.app.state.store, ViewStore(other_root)
    agent = "cc-stats-roots"
    for store, last_minute in ((first, "02"), (second, "12")):
        make_chat(store.data_root, "ALPHA", agent, [
            ("2026-09-01T10:01:00", f"Work on {task_id}", "I'll start."),
            (f"2026-09-01T10:{last_minute}:00", "Keep going", "Still working."),
        ], session_ref="same-session")
        store.rebuild()
    session_query = "SELECT id, chat_end_line FROM sessions WHERE agent_id = ?"
    assert first.query_one(session_query, (agent,)) == second.query_one(session_query, (agent,))

    def work(store, _task_id, _batch):
        return {"commits": 1 if store.data_root == data_root else 2, "files": [], "add": 0, "del": 0}

    monkeypatch.setattr(taskwork, "task_work", work)
    before = next(row for row in statslib.task_rows(first) if row["id"] == task_id)
    after = next(row for row in statslib.task_rows(second) if row["id"] == task_id)
    assert (before["minutes"], before["commits"]) == (2, 1)
    assert (after["minutes"], after["commits"]) == (12, 2)


def test_task_statistics_cache_size_is_independent_of_transcript_and_diff_size(client, data_root, monkeypatch):
    import pickle

    tid = make_task(client, "Memory budget", project="ALPHA")
    store = client.app.state.store
    body = "a long captured response " * 12000
    make_chat(data_root, "ALPHA", "cc-stats-size", [("2026-09-01T10:00:00", tid, body)])
    store.rebuild()
    monkeypatch.setattr(taskwork, "task_work", lambda *_: {
        "commits": 2, "files": ["first", "second"], "add": 18, "del": 3, "history": [body],
    })
    row = next(r for r in statslib.task_rows(store) if r["id"] == tid)
    assert (row["messages"], row["commits"], row["files"], row["add"], row["del"]) == (1, 2, 2, 18, 3)
    key = str(data_root)
    # One turn and a work summary need only their metadata, even for a large response.
    assert len(pickle.dumps((statslib._turns[key], statslib._cache[key]))) < 16 * 1024


def test_board_work_reads_shared_inputs_once(client, data_root, monkeypatch):
    from collections import Counter
    from backend import donelib, gitwork, nowlib
    from datetime import datetime
    from tests.test_commit_tasks import _project, _commit
    from tests.test_gitwork import _capture

    repo = _project(client, data_root)
    ids = [make_task(client, f"Task {i}", project="ALPHA") for i in range(8)]
    _commit(repo, "tracked.txt", "Shared work\n\n" + "\n".join("Task: " + tid for tid in ids),
            datetime.now(), data_root.parent)
    capture = _capture.TurnCapture(data_root, "ALPHA", "cc-board")
    capture.note_origin("claude-code", "shared-chat", str(repo))
    capture.open_turn("Work on " + " ".join(ids), session_ref="shared-chat")
    (repo / "edit.txt").write_text("change\n")
    capture.complete_turn("Recorded", touched=[str(repo / "edit.txt")])
    store = client.app.state.store
    store.rebuild()
    expected = {tid: taskwork.task_work(store, tid) for tid in ids}
    counts = Counter()
    def count(obj, name, key):
        original = getattr(obj, name)
        def call(*args, **kwargs):
            counts[key] += 1
            return original(*args, **kwargs)
        monkeypatch.setattr(obj, name, call)
    count(donelib, "rows", "done")
    count(nowlib, "card_turns", "starts")
    count(taskwork, "commit_links", "links")
    count(gitwork, "commits", "repo reads")
    count(gitwork, "dirty_claims", "claims")
    count(gitwork, "session_work", "sessions")
    count(store, "query", "sql")
    response = client.get("/api/stats/tasks", params={"project": "ALPHA"})
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()["tasks"]}
    for tid in ids:
        detail = expected[tid]
        assert rows[tid]["files"] == len(detail["files"]) > 0
        for field in ("commits", "add", "del"):
            assert rows[tid][field] == detail[field]
    assert all(counts[k] == 1 for k in ("done", "starts", "links", "claims", "sessions")), counts
    assert counts["repo reads"] == 1
    assert counts["sql"] < len(ids) + 2
    before = counts.copy()
    client.get("/api/stats/tasks", params={"project": "ALPHA"}).raise_for_status()
    assert counts == before


def test_concurrent_statistics_share_work_and_leave_executor_available(client, monkeypatch):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from backend.routers.stats import stats_tasks

    store = client.app.state.store
    started, release = Event(), Event()
    calls = []
    def compute(store):
        calls.append(1)
        started.set()
        assert release.wait(10)
        return []
    monkeypatch.setattr(statslib, "task_rows", compute)
    async def exercise():
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=2) as pool:
            loop.set_default_executor(pool)
            requests = [asyncio.create_task(stats_tasks("", store)) for _ in range(6)]
            try:
                while not started.is_set():
                    await asyncio.sleep(0)
                requests[0].cancel()
                with store.read_request():
                    result = await asyncio.wait_for(asyncio.to_thread(store.query_one, "SELECT 1 AS ok"), 5)
                assert result == {"ok": 1} and len(calls) == 1
            finally:
                release.set()
                await asyncio.gather(*requests, return_exceptions=True)
            assert all(request.result() == {"total": 0, "tasks": []} for request in requests[1:])
    asyncio.run(exercise())
