"""The tab's six dots (tk_d2e11125): each chat's rhythm in /api/terminal/tabs —
messages, commits, tasks closed and tokens in each of the last six clock hours."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Event
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import gitwork, rhythm, termlib, usagelib
from backend.server import create_app


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%S")


def _git(repo: Path, *args: str, at: datetime | None = None, made: datetime | None = None) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    if at is not None:
        env["GIT_AUTHOR_DATE"] = _iso(at)
        env["GIT_COMMITTER_DATE"] = _iso(made or at)
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env=env, check=True, capture_output=True)


def _commit(repo: Path, n: int, msg: str, at: datetime, *, made: datetime | None = None) -> None:
    _write(repo / f"f{n}.txt", str(n))
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", msg, at=at, made=made)


def test_periods_are_six_clock_hours() -> None:
    now = datetime(2026, 11, 18, 16, 42, 10)
    starts = rhythm.periods(now)
    assert [s.hour for s in starts] == [11, 12, 13, 14, 15, 16]
    assert rhythm.slot(starts, datetime(2026, 11, 18, 11, 0)) == 0
    assert rhythm.slot(starts, datetime(2026, 11, 18, 10, 59, 59)) is None
    assert rhythm.slot(starts, datetime(2026, 11, 18, 13, 59, 59)) == 2
    assert rhythm.slot(starts, now) == 5
    assert rhythm.slot(starts, datetime(2026, 11, 18, 17, 0)) is None
    # Across midnight the hours run on into the next day.
    assert [s.hour for s in rhythm.periods(datetime(2026, 11, 19, 2, 5))] == [21, 22, 23, 0, 1, 2]


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "data"
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    gitwork.forget()
    rhythm.forget()
    monkeypatch.setattr(rhythm, "_REFRESH_SECONDS", 0)
    folder = root / "projects" / "alpha" / "chats" / "cc-one"
    _write(folder / "meta.json", json.dumps({
        "agent_id": "cc-one", "agent_name": "one", "project": "alpha", "created_date": "2611-18",
        "last_active": "2026-11-18T12:00:00", "message_count": 3, "tool": "claude-code",
        "cwd": str(repo), "session_ref": "ref-one", "terminal": "t1",
    }))
    _write(folder / "chat.md", "# Chat log — cc-one\n\n---\n")
    _write(termlib.registry_path(root), json.dumps({"sessions": [
        {"id": "t1", "kind": "shell", "label": "claude", "project": "alpha", "backend": "plain", "created": "2026-11-18T10:00:00"},
    ]}))
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        yield c, root, repo, folder
    gitwork.forget()
    rhythm.forget()


def _periods(c: TestClient, ready=lambda _: True) -> list[dict]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        r = c.get("/api/terminal/tabs")
        assert r.status_code == 200, r.text
        rh = r.json()["tabs"]["t1"]["chat"].get("rhythm")
        if rh and ready(rh["periods"]):
            assert rh["period_min"] == 60 and len(rh["periods"]) == 6
            return rh["periods"]
        time.sleep(.01)
    pytest.fail("background rhythm did not publish the expected periods")


def test_rhythm_finds_recent_authored_commit_behind_a_rebased_one(world) -> None:
    _, _, repo, folder = world
    now = datetime.now().replace(microsecond=0)
    recent = now - timedelta(hours=2)
    _commit(repo, 1, "base\n\nAgent: cc-one", now - timedelta(days=2))
    _commit(repo, 2, "recent\n\nAgent: cc-one", recent)
    _commit(repo, 3, "rebased\n\nAgent: cc-one", now - timedelta(days=1), made=now - timedelta(minutes=5))

    assert [c.subject for c in gitwork.commits(repo)] == ["rebased", "recent", "base"]
    assert rhythm._commits(folder / "chat.md", "cc-one", set(), now - timedelta(hours=6)) == [recent]


def test_rhythm_counts_each_hour(world, monkeypatch: pytest.MonkeyPatch) -> None:
    c, root, repo, folder = world
    # A task of the chat, closed now: its close is stamped by the real clock, so the test's
    # moment follows it (the six hours end in the hour of the close).
    r = c.post("/api/tasks", json={"created_date": "2611-18", "created_time": "10:00", "project": "alpha",
                                   "agent_id": "operator", "title": "A", "status": "doing"})
    tid = r.json()["metadata"]["id"]
    other = c.post("/api/tasks", json={"created_date": "2611-18", "created_time": "10:00", "project": "alpha",
                                       "agent_id": "operator", "title": "B", "status": "doing"}).json()["metadata"]["id"]
    # Publish the captured turn in this fixture, which runs with the watcher off.
    # It names task A. Task B belongs to another chat.
    _write(folder / "chat.md", f"# Chat log — cc-one\n*Started 2026-11-18T09:00:00. Verbatim captured turns.*\n\n---\n\n"
                               f"## Turn 1 · 2026-11-18T09:00:00\n**User**: do {tid}\n**Agent**: on it\n")
    c.app.state.store.rebuild()
    assert c.post(f"/api/tasks/{tid}/update", json={"status": "done"}).status_code == 200
    assert c.post(f"/api/tasks/{other}/update", json={"status": "done"}).status_code == 200
    with open(root / "task_events.csv", encoding="utf-8") as fh:
        closed = max(row["timestamp"] for row in csv.DictReader(fh) if row["task_id"] == tid)
    now = datetime.fromisoformat(closed) + timedelta(seconds=1)
    monkeypatch.setenv("SP_NOW", _iso(now))
    starts = rhythm.periods(now)
    h = lambda i, m=5: starts[i] + timedelta(minutes=m)  # noqa: E731

    # Messages: turn 1 asked and answered in hour 0; turn 2 asked in hour 2, answered in hour 3;
    # a second stamp of turn 2 (a helper's report) is not a message; turn 3 timed only by work.jsonl.
    _write(folder / "turns.jsonl", "\n".join(json.dumps(x) for x in [
        {"turn": 1, "start": _iso(h(0)), "end": _iso(h(0, 20)), "source": "hook"},
        {"turn": 2, "start": _iso(h(2, 50)), "end": _iso(h(3, 2)), "source": "hook"},
        {"turn": 2, "start": _iso(h(2, 50)), "end": _iso(h(3, 9)), "source": "hook"},
        {"turn": 0, "start": _iso(starts[0] - timedelta(hours=2)), "end": _iso(starts[0] - timedelta(hours=1)), "source": "hook"},
    ]) + "\n")
    # Commits: mine by Agent:, mine by Task:, another agent's naming my task, an unrelated one.
    _commit(repo, 1, "mine\n\nAgent: cc-one", h(1))
    _commit(repo, 2, f"for the task\n\nTask: {tid}", h(4))
    _commit(repo, 3, f"theirs\n\nTask: {tid}\nAgent: cc-two", h(4, 10))
    _commit(repo, 4, "unrelated", h(4, 20))
    # A turn timed only by the git stamp, which lists the unrelated commit as this chat's.
    sha4 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
    _write(folder / "work.jsonl", json.dumps({"turn": 3, "at": _iso(h(5, 0)), "head": sha4, "commits": [sha4]}) + "\n")
    # Tokens: new + output of the main agent, on the turn's last message; a helper's are not the chat's.
    _write(folder / "usage.jsonl", "\n".join(json.dumps(x) for x in [
        {"turn": 1, "at": _iso(h(0, 19)), "id": "m1", "tool": "claude-code", "model": "claude-opus-4-1", "new": 1000, "output": 200, "cache": 50000},
        {"turn": 2, "at": _iso(h(3, 1)), "id": "m2", "tool": "claude-code", "model": "claude-opus-4-1", "new": 3000, "output": 500},
        {"turn": 2, "at": _iso(h(3, 2)), "id": "m3", "tool": "claude-code", "model": "claude-opus-4-1", "new": 9000, "output": 9000, "helper": "a1"},
    ]) + "\n")

    p = _periods(c)
    assert [x["start"] for x in p] == [_iso(s) for s in starts]
    assert p[5]["end"] == _iso(starts[5] + timedelta(hours=1))
    assert [x["msgs"] for x in p] == [2, 0, 1, 1, 0, 1]
    assert [x["commits"] for x in p] == [0, 1, 0, 0, 2, 0]
    assert [x["tasks"] for x in p] == [0, 0, 0, 0, 0, 1]
    assert [x["tokens"] for x in p] == [1200, 0, 0, 3500, 0, 0]

    # The next completed refresh reflects more work in the current hour.
    with open(folder / "turns.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"turn": 4, "start": _iso(h(5, 0)), "end": _iso(h(5, 0)), "source": "hook"}) + "\n")
    assert _periods(c, lambda periods: periods[5]["msgs"] == 3)[5]["msgs"] == 3


def test_a_quiet_chat_has_six_empty_hours(world) -> None:
    c, *_ = world
    p = _periods(c)
    assert all((x["msgs"], x["commits"], x["tasks"], x["tokens"]) == (0, 0, 0, 0) for x in p)


def test_the_read_writes_nothing(world) -> None:
    c, root, *_ = world
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}
    _periods(c)
    after = {p: p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}
    assert before == after


def _tab_world(tmp_path: Path, size: int):
    root = tmp_path / "data"
    rows = []
    for i in range(size):
        aid, sid = f"cc-{i:08x}", f"t{i:08x}"
        folder = root / "projects" / "alpha" / "chats" / aid
        _write(folder / "meta.json", json.dumps({
            "agent_id": aid, "project": "alpha", "tool": "claude-code", "created_date": "2611-18",
            "last_active": "2026-11-18T12:00:00", "session_ref": aid,
        }))
        _write(folder / "chat.md", f"# Chat log — {aid}\n\n---\n")
        rows.append({"id": sid, "project": "alpha", "agent_id": aid, "backend": "plain"})
    _write(termlib.registry_path(root), json.dumps({"sessions": rows}))
    app = create_app(data_root=root, watch=False)
    inside_tabs = ContextVar("inside_tabs", default=False)

    @app.middleware("http")
    async def tag_request(request, call_next):
        token = inside_tabs.set(request.url.path == "/api/terminal/tabs")
        try:
            return await call_next(request)
        finally:
            inside_tabs.reset(token)

    return app, inside_tabs


def test_cold_sixty_tabs_run_no_rhythm_work_in_the_request(tmp_path, monkeypatch):
    app, inside_tabs = _tab_world(tmp_path, 60)
    counted = {"git": 0, "history": 0}
    original_history = rhythm._folder_points

    def history(folder):
        if inside_tabs.get():
            counted["history"] += 1
        return original_history(folder)

    def git(*args, **kwargs):
        if inside_tabs.get():
            counted["git"] += 1
        return ""

    monkeypatch.setattr(rhythm, "_folder_points", history)
    monkeypatch.setattr(gitwork, "repo_for_chat", lambda _: tmp_path)
    monkeypatch.setattr(gitwork, "git", git)
    with TestClient(app) as client:
        response = client.get("/api/terminal/tabs")
        assert response.status_code == 200
        tabs = response.json()["tabs"]
        assert len(tabs) == 60
        assert counted == {"git": 0, "history": 0}
        assert all(tab["chat"].get("rhythm") is None for tab in tabs.values())


def test_parallel_polls_start_one_background_rhythm_calculation(tmp_path, monkeypatch):
    app, inside_tabs = _tab_world(tmp_path, 1)
    started, release = Event(), Event()
    calls = []

    def calculate(store, tasks, since):
        if not inside_tabs.get():
            calls.append("background")
            started.set()
            assert release.wait(8)
        return {}

    monkeypatch.setattr(rhythm, "closed_at", calculate)
    with TestClient(app) as client, ThreadPoolExecutor(20) as pool:
        try:
            replies = list(pool.map(lambda _: client.get("/api/terminal/tabs"), range(20)))
            assert all(r.status_code == 200 for r in replies)
            assert started.wait(2) and calls == ["background"]
            assert all(r.json()["tabs"]["t00000000"]["chat"].get("rhythm") is None for r in replies)
        finally:
            release.set()


def test_background_failure_keeps_the_last_good_rhythm_and_retries(tmp_path, monkeypatch):
    app, _ = _tab_world(tmp_path, 1)
    monkeypatch.setattr(rhythm, "_REFRESH_SECONDS", 0)
    monkeypatch.setattr(rhythm, "_RETRY_SECONDS", 0)
    started, release = Event(), Event()
    calls = []

    def calculate(worker, store, batch):
        calls.append(1)
        if len(calls) == 2:
            started.set()
            assert release.wait(8)
            raise RuntimeError("injected rhythm calculation failure")
        return {key: {"generation": 1 if len(calls) == 1 else 2} for key in batch}, set()

    monkeypatch.setattr(rhythm.TabRhythm, "_calculate", calculate)
    with TestClient(app) as client:
        worker = app.state.tab_rhythm._thread
        assert worker is not None
        def seen():
            return client.get("/api/terminal/tabs").json()["tabs"]["t00000000"]["chat"].get("rhythm")

        def eventually(value):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if seen() == {"generation": value}:
                    return
                time.sleep(.01)
            pytest.fail(f"rhythm generation {value} was never published")

        try:
            eventually(1)
            assert started.wait(2)
            assert seen() == {"generation": 1}
        finally:
            release.set()
        eventually(2)
    assert not worker.is_alive()


def test_rhythm_does_not_cross_a_project_or_a_store_swap(tmp_path, monkeypatch):
    from backend.db import ViewStore

    old_store = ViewStore(tmp_path / "old")
    new_store = ViewStore(tmp_path / "new")
    history = rhythm.TabRhythm(old_store)
    monkeypatch.setattr(rhythm, "_REFRESH_SECONDS", 0)
    from_old, release_old = Event(), Event()

    def calculate(worker, store, batch):
        if store is old_store and any(key[0] == "late" for key in batch):
            from_old.set()
            assert release_old.wait(8)
        return {key: {"project": key[0], "root": store.data_root.name} for key in batch}, set()

    monkeypatch.setattr(rhythm.TabRhythm, "_calculate", calculate)

    def lookup(store, project):
        a = {"agent_id": "cc-one", "project": project, "_chat_path": "same-path"}
        return history.for_tabs(store, {"cc-one": (a, set())}).get("cc-one")

    def eventually(store, project):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (value := lookup(store, project)) is not None:
                return value
            time.sleep(.01)
        pytest.fail("rhythm was never published")

    history.start()
    try:
        assert eventually(old_store, "alpha") == {"project": "alpha", "root": "old"}
        assert lookup(old_store, "late") is None
        # The zero test interval can schedule one last alpha refresh first.
        deadline = time.monotonic() + 5
        while not from_old.is_set() and time.monotonic() < deadline:
            assert lookup(old_store, "late") is None
            from_old.wait(.01)
        assert from_old.is_set()
        history.reset(new_store)
        assert lookup(old_store, "alpha") is None
        assert lookup(new_store, "alpha") is None
        release_old.set()
        assert eventually(new_store, "alpha") == {"project": "alpha", "root": "new"}
    finally:
        release_old.set()
        history.stop()


def test_failed_chat_yields_to_unattempted_chats(tmp_path, monkeypatch):
    app, _ = _tab_world(tmp_path, 2)
    monkeypatch.setattr(rhythm, "_BATCH_SECONDS", 0)
    monkeypatch.setattr(rhythm, "_REFRESH_SECONDS", 300)
    monkeypatch.setattr(rhythm, "_RETRY_SECONDS", 300)
    original = rhythm._folder_points
    attempts = []

    def points(folder):
        attempts.append(folder.name)
        if folder.name == "cc-00000000":
            raise OSError("this chat's history is unavailable")
        return original(folder)

    monkeypatch.setattr(rhythm, "_folder_points", points)
    with TestClient(app) as client:
        deadline = time.monotonic() + 5
        while True:
            tabs = client.get("/api/terminal/tabs").json()["tabs"]
            if "rhythm" in tabs["t00000001"]["chat"]:
                break
            assert time.monotonic() < deadline, attempts
            time.sleep(.01)
        assert "rhythm" not in tabs["t00000000"]["chat"]
    assert attempts == ["cc-00000000", "cc-00000001"]


def test_tabs_with_shared_agent_id_use_their_own_project_history(tmp_path, monkeypatch):
    root = tmp_path / "data"
    aid = "cc-00000001"
    rows = []
    monkeypatch.setattr(usagelib, "now", lambda: datetime(2026, 11, 18, 12, 30))
    for turns, project in enumerate(("alpha", "beta"), start=1):
        folder = root / "projects" / project / "chats" / aid
        _write(folder / "meta.json", json.dumps({
            "project": project, "agent_id": aid, "agent_name": project, "tool": "claude-code",
            "last_active": "2026-11-18T12:00:00", "created_date": "2611-18", "session_ref": aid,
        }))
        _write(folder / "chat.md", "# Chat log\n")
        _write(folder / "turns.jsonl", "".join(
            json.dumps({"turn": i, "start": "2026-11-18T12:00:00", "end": "2026-11-18T12:01:00"}) + "\n"
            for i in range(1, turns + 1)
        ))
        rows.append({"id": project, "project": project, "agent_id": aid, "backend": "plain"})
    _write(termlib.registry_path(root), json.dumps({"sessions": rows}))
    app = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app) as client:
        deadline = time.monotonic() + 5
        while True:
            tabs = client.get("/api/terminal/tabs").json()["tabs"]
            facts = {sid: tab["chat"] for sid, tab in tabs.items()}
            assert {sid: chat["name"] for sid, chat in facts.items()} == {"alpha": "alpha", "beta": "beta"}
            if all("rhythm" in chat for chat in facts.values()):
                break
            assert time.monotonic() < deadline
            time.sleep(.01)
    assert {sid: chat["rhythm"]["periods"][-1]["msgs"] for sid, chat in facts.items()} == {"alpha": 2, "beta": 4}
