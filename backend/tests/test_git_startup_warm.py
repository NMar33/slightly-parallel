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

# ---------------------------------------------------------------------------
# The confirmed history kept on disk (gitwork.keep_history_on_disk)
# ---------------------------------------------------------------------------
#
# After a restart a task's files from its commits are known at once, from the
# file the last run left, with git itself not answering yet; a file that is
# not whole is no history, and the start is the cold one it was before.

import json  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any, cast  # noqa: E402

from backend import csvio, mcp  # noqa: E402
from backend.entities import COMMIT_LINK_COLUMNS  # noqa: E402
from backend.server import create_app  # noqa: E402
from tests.conftest import make_chat  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _hist_commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def history_repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Synthetic Tester")
    _hist_commit(path, {"a.py": "A = 1\n"}, "First\n\nTask: tk_aaaa1111")
    _hist_commit(path, {"b.py": "B = 1\n", "c.py": "C = 1\n"}, "Second\n\nTask: tk_bbbb2222")
    return path


@pytest.fixture
def cold_git() -> Any:
    gitwork.forget()
    yield
    gitwork.forget()


def _warm(repo: Path, folder: Path) -> list[dict[str, Any]]:
    """One run of the server: walk git, leave the file, and say what was read."""
    gitwork.keep_history_on_disk(folder)
    assert gitwork.warm_histories([repo], threading.Event()) is True
    commits, confirmed = gitwork.peek_commit_history(repo, schedule_warm=False)
    assert confirmed
    return [c.as_dict() for c in commits]


def _restart_with_git_blocked(folder: Path | None, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The next run: nothing in memory, and every git call hangs up (answers nothing). Returns the calls made."""
    gitwork.forget()
    calls: list[str] = []

    def no_git(_repo: Path, *args: Any, **_kwargs: Any) -> None:
        calls.append(" ".join(str(a) for a in args))
        return None

    monkeypatch.setattr(gitwork, "git", no_git)
    gitwork.keep_history_on_disk(folder)
    return calls


def _file_of_repo(folder: Path, repo: Path) -> Path:
    return gitwork._history_file(folder, repo)


def _file_of(folder: Path) -> Path:
    files = list(folder.glob("*.json"))
    assert len(files) == 1, files
    return files[0]


def test_after_a_restart_the_history_is_the_file_s_with_git_not_answering(history_repo: Path, cold_git: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = history_repo
    folder = tmp_path / "data" / ".catalogue" / "git-history"
    before = _warm(repo, folder)
    assert [c["files_n"] for c in before] == [2, 1]

    calls = _restart_with_git_blocked(folder, monkeypatch)
    commits, confirmed = gitwork.peek_commit_history(repo, schedule_warm=False)
    assert confirmed is True
    assert [c.as_dict() for c in commits] == before
    assert [(c.made, c.made_epoch, c.tasks, c.agent, c.session) for c in commits]
    assert calls == []          # HEAD is read from the repository's own files; nothing asked git


def test_a_history_for_another_head_is_the_unconfirmed_base_not_the_truth(history_repo: Path, cold_git: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = history_repo
    folder = tmp_path / "git-history"
    before = _warm(repo, folder)
    _hist_commit(repo, {"d.py": "D = 1\n"}, "Third, made while the server was down")

    _restart_with_git_blocked(folder, monkeypatch)
    commits, confirmed = gitwork.peek_commit_history(repo, schedule_warm=False)
    # What was seen before is still shown; it is not called the whole history.
    assert confirmed is False
    assert [c.as_dict() for c in commits] == before


@pytest.mark.parametrize("damage", ["missing", "cut short", "empty", "not json", "one byte changed", "digest of another body",
                                    "another repository", "another layout", "a commit that is not one"])
def test_a_file_that_is_not_whole_is_no_history(history_repo: Path, cold_git: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    repo = history_repo
    folder = tmp_path / "git-history"
    _warm(repo, folder)
    path = _file_of(folder)
    raw = path.read_bytes()
    body = json.loads(raw.partition(b"\n")[2])

    def rewritten() -> None:
        # A file that is whole by its digest and still not this repository's history.
        path.write_text(gitwork._history_text(body), encoding="utf-8")

    if damage == "missing":
        path.rename(path.with_suffix(".gone"))
    elif damage == "cut short":
        path.write_bytes(raw[: len(raw) // 2])
    elif damage == "empty":
        path.write_bytes(b"")
    elif damage == "not json":
        path.write_bytes(b"\x00\xff garbage")
    elif damage == "one byte changed":
        path.write_bytes(raw.replace(b"b.py", b"z.py", 1))
    elif damage == "digest of another body":
        other = dict(body, commits=body["commits"][:1])
        path.write_bytes(raw.partition(b"\n")[0] + b"\n" + json.dumps(other).encode("utf-8"))
    elif damage == "another repository":
        body["repo"] = str(tmp_path / "elsewhere")
        rewritten()
    elif damage == "another layout":
        body["format"] = gitwork.HISTORY_DISK_FORMAT + 1
        rewritten()
    else:
        body["commits"][0][0] = "not-a-sha"
        rewritten()

    _restart_with_git_blocked(folder, monkeypatch)
    # As on a first start: nothing known, nothing claimed, and no error.
    assert gitwork.peek_commit_history(repo, schedule_warm=False) == ([], False)


def test_the_start_reads_every_file_of_the_folder_before_a_request_asks(history_repo: Path, cold_git: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = history_repo
    folder = tmp_path / "git-history"
    before = _warm(repo, folder)
    # A whole file under a name that is not its repository's, and a cut one: neither is anybody's history.
    (folder / "0123456789abcdef01234567.json").write_bytes(_file_of_repo(folder, repo).read_bytes())
    (folder / "ffffffffffffffffffffffff.json").write_bytes(b"cut")

    _restart_with_git_blocked(folder, monkeypatch)
    assert gitwork.load_histories_from_disk() == 1
    reads: list[Path] = []
    monkeypatch.setattr(gitwork, "_parse_history_file", lambda path: reads.append(path))
    commits, confirmed = gitwork.peek_commit_history(repo, schedule_warm=False)
    assert confirmed is True and [c.as_dict() for c in commits] == before
    assert reads == []          # the request read no file: the start had


def test_no_folder_named_keeps_nothing_and_reads_nothing(history_repo: Path, cold_git: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = history_repo
    folder = tmp_path / "git-history"
    _warm(repo, folder)
    _restart_with_git_blocked(None, monkeypatch)
    assert gitwork.peek_commit_history(repo, schedule_warm=False) == ([], False)
    assert gitwork.save_history_to_disk(repo) is False


def test_a_commit_found_one_by_one_stays_found_and_a_missing_one_is_asked_again(history_repo: Path, cold_git: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = history_repo
    folder = tmp_path / "git-history"
    main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", "-q", "-b", "side")
    side = _hist_commit(repo, {"s1.py": "S = 1\n", "s2.py": "S = 2\n"}, "On a side branch")
    _git(repo, "checkout", "-q", main)
    _warm(repo, folder)
    gitwork.warm_short_shas(repo, {side[:7], "deadbee"})
    found, any_missing, all_known = gitwork.peek_short_shas_status(repo, {side[:7], "deadbee"}, schedule_warm=False)
    assert [c.sha for c in found] == [side] and any_missing and all_known
    assert gitwork.save_history_to_disk(repo) is True

    _restart_with_git_blocked(folder, monkeypatch)
    gitwork.peek_commit_history(repo, schedule_warm=False)
    found, any_missing, all_known = gitwork.peek_short_shas_status(repo, {side[:7], "deadbee"}, schedule_warm=False)
    assert [(c.sha, len(c.files)) for c in found] == [(side, 2)]
    # The one that was not found is not remembered as missing: it is unknown until git answers.
    assert any_missing is False and all_known is False


def test_cards_stand_in_the_same_rows_after_a_restart_as_after_the_full_walk(cold_git: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The class: restart with the file and git blocked gives the rows of the full walk; with a cut file, today's cold rows."""
    root = tmp_path / "data"
    repo = tmp_path / "work"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Synthetic Tester")
    make_chat(root, "ALPHA", "cc-worker1", [("2026-12-10T10:00:00", "start working", "ready")], session_ref="sess-w1", stamp_session=True)
    csvio.append_row(root / "integrations.csv", ("project", "path", "created_date", "statusline"),
                     {"project": "ALPHA", "path": str(repo), "created_date": "2612-10", "statusline": ""})
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as client:
        name, token = server.operator_cookie(app)
        client.cookies.set(name, token)
        store = cast(Any, client.app).state.store

        def card(title: str) -> str:
            made = client.post("/api/tasks", headers={mcp.VIA_HEADER: mcp.VIA_VALUE}, json={
                "project": "ALPHA", "agent_id": "cc-worker1", "created_date": "2612-10", "created_time": "12:00",
                "title": title, "tags": "ag_bug"})
            assert made.status_code == 201, made.text
            return str(made.json()["metadata"]["id"])

        by_trailer, by_link, small = card("Nine files by its Task line"), card("Nine files by a linked commit"), card("One file")
        _hist_commit(repo, {f"mod_{i}.py": f"X = {i}\n" for i in range(9)}, f"Nine files\n\nTask: {by_trailer}\nAgent: cc-worker1")
        _hist_commit(repo, {"one.py": "ONE = 1\n"}, f"One file\n\nTask: {small}\nAgent: cc-worker1")
        main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        _git(repo, "checkout", "-q", "-b", "side")
        side = _hist_commit(repo, {f"side_{i}.py": f"Y = {i}\n" for i in range(9)}, "Nine files on a side branch")
        _git(repo, "checkout", "-q", main)
        csvio.append_row(root / "commit_links.csv", COMMIT_LINK_COLUMNS, {
            "id": "cl_side", "sha": side[:12], "task_id": by_link, "agent_id": "cc-worker1", "at": "2026-12-10T12:05:00", "actor": "cc-worker1"})
        store.rebuild()

        def rows() -> dict[str, tuple[Any, ...]]:
            listed = client.get("/api/tasks?project=ALPHA")
            assert listed.status_code == 200, listed.text
            return {t["id"]: (t["effective_human_attention"], t["auto_complexity"]["level"], t["auto_complexity"]["files_touched_n"],
                              t["auto_complexity"]["git_unavailable"]) for t in listed.json()["tasks"]}

        # The run before the restart: the full walk, as the server's start does it, with the folder named.
        gitwork.forget()
        server._keep_git_history(root)
        assert server._warm_git(store) is True
        walked = rows()
        assert walked[by_trailer] == ("critical", "complex", 9, False)
        assert walked[by_link] == ("critical", "complex", 9, False)
        assert walked[small][1:] == ("normal", 1, False)
        assert (root / ".catalogue" / "git-history").is_dir()

        # The restart, git not answering: the same rows at once.
        _restart_with_git_blocked(root / ".catalogue" / "git-history", monkeypatch)
        assert rows() == walked

        # The same restart with the file cut short: the cold start of before, rows that the walk will move.
        path = _file_of(root / ".catalogue" / "git-history")
        path.write_bytes(path.read_bytes()[:200])
        _restart_with_git_blocked(root / ".catalogue" / "git-history", monkeypatch)
        cold = rows()
        assert cold[by_trailer][1:] == ("normal", 0, False) and cold[by_link][1:] == ("normal", 0, False)
