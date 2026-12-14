"""Startup Git work shares the history cache without holding requests open."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from backend import analytics, gitwork, hookshared, server
from tests.conftest import git_repo
from tests.test_commit_tasks import _chat, _commit
from tests.test_session_git_history import AGENT, sessions


@pytest.fixture()
def startup_store(client, data_root, tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    stamp = datetime.now().replace(microsecond=0) - timedelta(days=1)
    _chat(data_root, AGENT, repo, [(stamp + timedelta(hours=i), "Synthetic work") for i in range(4)])
    _commit(repo, "base.txt", "Base", stamp + timedelta(minutes=1), tmp_path)
    client.app.state.store.rebuild()
    monkeypatch.setattr(analytics, "schema", lambda store: {})
    return client, repo, stamp


def test_session_list_stays_provisional_while_startup_git_reads(startup_store, monkeypatch):
    client, repo, _ = startup_store
    entered, release = Event(), Event()
    real_git = gitwork.git
    starts = []

    def slow_git(path, *args, **kwargs):
        if "--numstat" in args:
            starts.append(path)
            entered.set()
            assert release.wait(10)
        return real_git(path, *args, **kwargs)

    monkeypatch.setattr(gitwork, "git", slow_git)
    with ThreadPoolExecutor(2) as pool:
        warm = pool.submit(server._warm_git, client.app.state.store)
        try:
            assert entered.wait(5)
            response, rows = pool.submit(sessions, client).result(timeout=2)
            assert response.json()["git_pending"] is True
            assert response.headers["cache-control"] == "no-store"
            assert "etag" not in response.headers
            assert all("git" not in row for row in rows)
        finally:
            release.set()
        warm.result(timeout=5)

    response, rows = sessions(client)
    assert not response.json().get("git_pending")
    assert sum(row["git"]["commits"] for row in rows) == 1
    assert "etag" in response.headers
    assert starts == [repo]


def test_startup_git_discards_a_read_for_a_head_that_moved(startup_store, tmp_path, monkeypatch):
    client, repo, stamp = startup_store
    old_head = gitwork.head(repo)
    entered, release = Event(), Event()
    real_git = gitwork.git
    starts = []

    def slow_git(path, *args, **kwargs):
        if "--numstat" in args:
            starts.append(args[-1])
            if len(starts) == 1:
                entered.set()
                assert release.wait(10)
        return real_git(path, *args, **kwargs)

    monkeypatch.setattr(gitwork, "git", slow_git)
    monkeypatch.setattr(gitwork, "_WARM_HISTORY_BACKOFF_S", 0, raising=False)
    with ThreadPoolExecutor(1) as pool:
        warm = pool.submit(server._warm_git, client.app.state.store)
        try:
            assert entered.wait(5)
            new_head = _commit(repo, "next.txt", "Next", stamp + timedelta(minutes=2), tmp_path)
        finally:
            release.set()
        warm.result(timeout=5)

    assert not gitwork.history_cache_current(repo, old_head, 1)
    assert gitwork.history_cache_current(repo, new_head, 2)
    assert starts == [old_head, new_head]


def test_startup_git_bounds_retries_without_blocking_other_repositories(tmp_path, monkeypatch):
    repos = [git_repo(tmp_path / f"repo-{i}") for i in range(3)]
    paths = []
    for index, repo in enumerate(repos):
        _commit(repo, "work.txt", "Work", datetime.now() - timedelta(days=1), tmp_path)
        chat = tmp_path / f"chat-{index}"
        chat.touch()
        paths.append(chat)
    by_chat = dict(zip(paths, repos, strict=True))
    agents = [{"_chat_path": str(path)} for path in paths + paths]
    store = SimpleNamespace(agents=lambda: agents)
    monkeypatch.setattr(gitwork, "repo_for_chat", by_chat.get)
    monkeypatch.setattr(analytics, "schema", lambda store: {})
    monkeypatch.setattr(gitwork, "_WARM_HISTORY_BACKOFF_S", 0, raising=False)
    real_git = gitwork.git
    starts = []

    def fail_first_repo(path, *args, **kwargs):
        if "--numstat" in args:
            starts.append((path, kwargs.get("timeout")))
            if path == repos[0]:
                return None
        return real_git(path, *args, **kwargs)

    monkeypatch.setattr(gitwork, "git", fail_first_repo)
    server._warm_git(store)
    assert starts == [(repo, 30) for repo in [*repos, repos[0]]]
    assert not gitwork.history_cache_current(repos[0], gitwork.head(repos[0]), 0)
    assert all(gitwork.history_cache_current(repo, gitwork.head(repo), 1) for repo in repos[1:])


def test_server_shutdown_reaps_the_active_startup_git_process(startup_store, tmp_path, monkeypatch):
    old_client, _, _ = startup_store
    root = old_client.app.state.store.data_root
    monkeypatch.setenv("SP_EXAMPLES", "0")
    monkeypatch.setenv("SP_SMART_TIMER", "0")
    monkeypatch.setenv("SP_BACKUP_ROOT", str(tmp_path / "backups"))
    monkeypatch.setattr(server, "_start_watchers", lambda *_: [])
    app = server.create_app(data_root=root, watch=True, run_monitor=False)
    popen = subprocess.Popen
    started = Event()
    startup_entered, release_startup = Event(), Event()
    children = []
    warm_startup = server._warm_startup
    real_git = gitwork.git

    def pause_startup(*args):
        startup_entered.set()
        assert release_startup.wait(8)
        warm_startup(*args)

    def timeout_foreground(repo, *args, **kwargs):
        if "--numstat" in args and kwargs.get("cancel") is None:
            return None
        return real_git(repo, *args, **kwargs)

    def force_slow_log(args, *more, **kwargs):
        if args[0] == "git" and "log" in args and "--numstat" in args:
            child = popen([sys.executable, "-c", "import time; time.sleep(30)"], *more, **kwargs)
            children.append(child)
            started.set()
            return child
        return popen(args, *more, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", force_slow_log)
    monkeypatch.setattr(server, "_warm_startup", pause_startup)
    monkeypatch.setattr(gitwork, "git", timeout_foreground)
    try:
        with TestClient(app) as client:
            try:
                assert startup_entered.wait(5)
                response, rows = sessions(client)
                assert response.json()["git_pending"] is True
                assert all("git" not in row for row in rows)
            finally:
                release_startup.set()
            assert started.wait(5)
        assert len(children) == 1
        assert children[0].poll() is not None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


def test_first_sessions_request_sees_a_slot_reserved_during_its_git_timeout(startup_store, monkeypatch):
    client, _, _ = startup_store
    foreground_entered, release_foreground = Event(), Event()
    slot_reserved, warm_entered, release_warm = Event(), Event(), Event()
    original_git = gitwork.git
    original_warm = gitwork._warm_history

    def gate_git(repo, *args, **kwargs):
        if "--numstat" in args:
            if kwargs.get("cancel") is None:
                foreground_entered.set()
                assert release_foreground.wait(8)
                return hookshared.git_read(repo, *args, timeout=0.000001)
            warm_entered.set()
            assert release_warm.wait(8)
        return original_git(repo, *args, **kwargs)

    def gate_slot(repo, stop):
        slot_reserved.set()
        return original_warm(repo, stop)

    monkeypatch.setattr(gitwork, "git", gate_git)
    monkeypatch.setattr(gitwork, "_warm_history", gate_slot)
    with ThreadPoolExecutor(2) as pool:
        try:
            first = pool.submit(sessions, client)
            assert foreground_entered.wait(5)
            warm = pool.submit(server._warm_git, client.app.state.store)
            assert slot_reserved.wait(5)
            release_foreground.set()
            response, rows = first.result(timeout=4)
            assert warm_entered.wait(4)
            control, _ = sessions(client)
        finally:
            release_foreground.set()
            release_warm.set()
        assert warm.result(timeout=5)

    _, ready = sessions(client)
    assert response.headers["cache-control"] == "no-store"
    assert "etag" not in response.headers
    assert all("git" not in row for row in rows)
    assert control.json()["git_pending"] is True
    assert sum(row["git"]["commits"] for row in ready) == 1
    assert response.json()["git_pending"] is True


@pytest.mark.parametrize("recovers", [True, False])
def test_sessions_keep_pending_during_repository_discovery(startup_store, monkeypatch, recovers):
    client, _, _ = startup_store
    entered, release = Event(), Event()
    original_lookup = gitwork.repo_for_chat
    original_git = gitwork.git
    foreground_logs = []

    def slow_lookup(chat):
        entered.set()
        assert release.wait(15)
        return original_lookup(chat)

    def timeout_foreground(repo, *args, **kwargs):
        if "--numstat" in args:
            if kwargs.get("cancel") is None:
                foreground_logs.append(repo)
                return None
            if not recovers:
                return None
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(gitwork, "repo_for_chat", slow_lookup)
    monkeypatch.setattr(gitwork, "git", timeout_foreground)
    monkeypatch.setattr(gitwork, "_WARM_HISTORY_BACKOFF_S", 0)
    with ThreadPoolExecutor(1) as pool:
        warm = pool.submit(server._warm_git, client.app.state.store)
        try:
            assert entered.wait(5)
            for _ in range(6):
                response, rows = sessions(client)
                assert response.headers["cache-control"] == "no-store"
                assert "etag" not in response.headers
                assert all("git" not in row for row in rows)
                assert response.json()["git_pending"] is True
        finally:
            release.set()
        assert warm.result(timeout=5) is recovers

    assert not foreground_logs
    response, rows = sessions(client)
    assert "git_pending" not in response.json()
    if recovers:
        assert sum(row["git"]["commits"] for row in rows) == 1
        assert "etag" in response.headers
    else:
        assert all("git" not in row for row in rows)
        assert response.headers["cache-control"] == "no-store"


def test_sessions_without_a_repository_do_not_stay_pending(client, data_root, tmp_path):
    folder = tmp_path / "no-repo"
    folder.mkdir()
    stamp = datetime.now().replace(microsecond=0) - timedelta(days=1)
    _chat(data_root, AGENT, folder, [(stamp + timedelta(hours=i), "No Git") for i in range(4)])
    client.app.state.store.rebuild()
    discovery = Event()
    gitwork.begin_history_discovery(discovery)
    try:
        response, rows = sessions(client)
        assert "git_pending" not in response.json()
        assert "etag" in response.headers
        assert all(row["git"]["commits"] == 0 for row in rows)
    finally:
        gitwork.end_history_discovery(discovery)


def test_sessions_recover_after_startup_repository_discovery_fails(startup_store, monkeypatch):
    client, _, _ = startup_store

    def fail_lookup(chat):
        raise OSError("startup repository lookup failed")

    monkeypatch.setattr(gitwork, "repo_for_chat", fail_lookup)
    server._warm_git(client.app.state.store)
    response, rows = sessions(client)
    assert "git_pending" not in response.json()
    assert "etag" in response.headers
    assert sum(row["git"]["commits"] for row in rows) == 1
