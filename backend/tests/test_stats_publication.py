from datetime import datetime

from backend import statslib, taskwork
from tests.conftest import make_task
from tests.test_commit_tasks import _chat, _commit, _project


def test_warm_stats_uses_current_filing_flags(client, data_root):
    repo = _project(client, data_root)
    store = client.app.state.store
    tid = make_task(client, "Filing is not work", project="ALPHA")
    when = datetime(2026, 9, 1, 10, 1)
    later = datetime(2026, 9, 1, 10, 4)
    _commit(repo, "edit.txt", "Unsigned change", datetime(2026, 9, 1, 10, 2), data_root.parent)
    agent = "cc-review-filing"
    _chat(data_root, agent, repo, [(when, "Ordinary prompt"), (later, "Follow-up")])
    store.rebuild()
    before = store.query_one("SELECT id, chat_end_line FROM sessions WHERE agent_id = ?", (agent,))
    initial = client.get("/api/stats/tasks").json()
    assert next(row for row in initial["tasks"] if row["id"] == tid)["commits"] == 0

    _chat(data_root, agent, repo, [(when, f"#task see {tid}"), (later, "Follow-up")])
    store.rebuild()
    assert store.query_one("SELECT id, chat_end_line FROM sessions WHERE agent_id = ?", (agent,)) == before
    expected = taskwork.task_work(store, tid)
    assert expected["commits"] == 0
    actual = client.get("/api/stats/tasks").json()
    got = next(row for row in actual["tasks"] if row["id"] == tid)
    assert got["commits"] == expected["commits"], (got, expected)


def test_request_started_after_rebuild_keeps_its_generation(tmp_path, monkeypatch):
    import asyncio
    from threading import Event
    from backend.db import ViewStore
    from backend.routers import stats

    data = tmp_path / "data"
    data.mkdir()
    tasks = data / "tasks.csv"
    def write(title):
        tasks.write_text(f"id,project,title,status\ntk_a,alpha,{title},todo\n")
    write("Old")
    store = ViewStore(data)
    entered, finish = Event(), Event()

    def compute(store):
        own = store.query_one("SELECT title FROM tasks_mutual")
        if own["title"] == "Old":
            entered.set()
            assert finish.wait(8)
            assert store.query_one("SELECT title FROM tasks_mutual") == own
        return [own]

    monkeypatch.setattr(statslib, "task_rows", compute)

    async def request():
        with store.read_request():
            return await stats.stats_tasks("", store)

    async def exercise():
        first = asyncio.create_task(request())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            write("New")
            await asyncio.to_thread(store.rebuild)
            assert store.query_one("SELECT title FROM tasks_mutual")["title"] == "New"
            second = asyncio.create_task(request())
            await asyncio.sleep(0)
        finally:
            finish.set()
        assert (await first)["tasks"] == [{"title": "Old"}]
        assert (await second)["tasks"] == [{"title": "New"}]

    asyncio.run(exercise())
