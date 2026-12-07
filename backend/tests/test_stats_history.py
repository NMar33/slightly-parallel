from datetime import datetime, timedelta

import pytest

from backend import gitwork
from tests.conftest import make_task
from tests.test_commit_tasks import _chat, _commit, _project


def test_unsigned_work_is_reported_after_one_git_log_timeout(client, data_root, monkeypatch):
    repo = _project(client, data_root)
    tid = make_task(client, "Attribute unsigned work", project="ALPHA")
    when = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=20)
    _commit(repo, "work.txt", "Unsigned work", when + timedelta(minutes=1), data_root.parent)
    _chat(data_root, "cc-review-retry", repo, [(when, f"Work on {tid}"), (when + timedelta(minutes=5), "Continue")])
    client.app.state.store.rebuild()

    original = gitwork.git
    log_calls = []

    def intermittent(path, *arguments, **kwargs):
        if path == repo and arguments[0] == "log":
            log_calls.append(arguments)
            if len(log_calls) == 1:
                return None  # gitwork.git does this on a timeout
        return original(path, *arguments, **kwargs)

    monkeypatch.setattr(gitwork, "git", intermittent)
    stats = client.get("/api/stats/tasks", params={"project": "ALPHA"})
    assert stats.status_code == 200, stats.text
    row = next(r for r in stats.json()["tasks"] if r["id"] == tid)
    assert log_calls
    assert row["commits"] == 1 and row["add"] > 0, (row["commits"], row["add"], len(log_calls))


def test_repeated_timeouts_do_not_restart_git_per_task(client, data_root, monkeypatch):
    repo = _project(client, data_root)
    ids = [make_task(client, f"Task {i}", project="ALPHA") for i in range(8)]
    when = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=20)
    _commit(repo, "work.txt", "Unsigned work", when + timedelta(minutes=1), data_root.parent)
    _chat(data_root, "cc-one-timeout-repo", repo,
          [(when, "Work on " + " ".join(ids)), (when + timedelta(minutes=5), "Continue")])
    client.app.state.store.rebuild()
    original = gitwork.git
    log_calls = []

    def unavailable(path, *arguments, **kwargs):
        if path == repo and arguments[0] == "log":
            log_calls.append(arguments)
            return None
        return original(path, *arguments, **kwargs)

    monkeypatch.setattr(gitwork, "git", unavailable)
    stats = client.get("/api/stats/tasks", params={"project": "ALPHA"})
    assert stats.status_code == 200, stats.text
    assert set(ids) <= {r["id"] for r in stats.json()["tasks"]}
    assert 0 < len(log_calls) <= 2, len(log_calls)


@pytest.mark.parametrize("reader", ["stats", "analytics"])
@pytest.mark.parametrize("failures", [1, 2])
def test_attributed_work_retries_once_and_rechecks_failed_totals_on_next_read(
    client, data_root, monkeypatch, reader, failures
):
    repo = _project(client, data_root)
    tid = make_task(client, "Count the Git work", project="ALPHA")
    when = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=20)
    _commit(repo, "work.txt", "Unsigned work", when + timedelta(minutes=1), data_root.parent)
    _chat(data_root, "cc-retry-count", repo,
          [(when, f"Work on {tid}"), (when + timedelta(minutes=5), "Continue")])
    client.app.state.store.rebuild()

    original = gitwork.git
    attempts = 0

    def intermittent(path, *args, **kwargs):
        nonlocal attempts
        if path == repo and args[0] == "log":
            attempts += 1
            if attempts <= failures:
                return None
        return original(path, *args, **kwargs)

    def read():
        if reader == "stats":
            response = client.get("/api/stats/tasks", params={"project": "ALPHA"})
            response.raise_for_status()
            row = next(row for row in response.json()["tasks"] if row["id"] == tid)
            return [row[k] for k in ("commits", "files", "add", "del")]
        response = client.post("/api/analytics/query", json={
            "sql": f"SELECT commits, files, lines_add, lines_del FROM tasks WHERE id = '{tid}'",
        })
        response.raise_for_status()
        return response.json()["rows"][0]

    monkeypatch.setattr(gitwork, "git", intermittent)
    first = read()
    assert attempts == 2
    assert first == ([1, 1, 2, 0] if failures == 1 else [0] * 4)
    assert read() == [1, 1, 2, 0]
    assert attempts == (2 if failures == 1 else 3)


def test_direct_task_work_after_first_timeout(client, data_root, monkeypatch):
    repo = _project(client, data_root)
    tid = make_task(client, "Direct attributed work", project="ALPHA")
    when = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=20)
    _commit(repo, "work.txt", "Unsigned work", when + timedelta(minutes=1), data_root.parent)
    _chat(data_root, "cc-direct-timeout", repo,
          [(when, f"Work on {tid}"), (when + timedelta(minutes=5), "Continue")])
    client.app.state.store.rebuild()

    original = gitwork.git
    attempts = []
    def intermittent(path, *args, **kwargs):
        if path == repo and args[0] == "log":
            attempts.append(args)
            if len(attempts) == 1:
                return None
        return original(path, *args, **kwargs)
    monkeypatch.setattr(gitwork, "git", intermittent)
    response = client.get(f"/api/tasks/{tid}/work")
    response.raise_for_status()
    assert (response.json()["work"]["commits"], len(attempts)) == (1, 2)
