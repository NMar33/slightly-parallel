"""Count Git history loads and exercise recovery through the Sessions API."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, datetime, timedelta
import subprocess
from threading import Event, Lock, current_thread

import pytest

from backend import gitwork
from tests.conftest import git_env, git_repo
from tests.test_commit_tasks import _chat, _commit

AGENT = "cc-12345678"
ROUTE = f"/api/sessions?project=ALPHA&agent_id={AGENT}"


@pytest.fixture()
def history(client, data_root, tmp_path):
    repo = git_repo(tmp_path / "repo")
    when = (datetime.now() - timedelta(days=3)).replace(hour=9, minute=0, second=0, microsecond=0)
    _chat(data_root, AGENT, repo, [(when + timedelta(hours=2 * i), "Synthetic work") for i in range(4)])
    _commit(repo, "a.txt", f"Synthetic change for {tmp_path.name}", when + timedelta(minutes=10), tmp_path)
    client.app.state.store.rebuild()
    return client


def sessions(client):
    response = client.get(ROUTE)
    response.raise_for_status()
    rows = response.json()["sessions"]
    assert len(rows) == 4
    return response, rows


def test_failed_history_is_read_once_for_four_sessions(history, monkeypatch):
    calls = []
    real_git = gitwork.git

    def fail(repo, *args):
        if "--numstat" in args:
            calls.append(args)
            return None
        return real_git(repo, *args)

    monkeypatch.setattr(gitwork, "git", fail)
    sessions(history)
    assert len(calls) == 1


def test_session_git_recovers_at_the_same_head(history, monkeypatch):
    real_git = gitwork.git
    with monkeypatch.context() as patch:
        patch.setattr(gitwork, "git", lambda repo, *args: None if "--numstat" in args else real_git(repo, *args))
        failed, rows = sessions(history)

    _, recovered = sessions(history)
    assert sum(row["git"]["commits"] for row in recovered) == 1
    assert all("git" not in row for row in rows)
    assert "etag" not in failed.headers
    assert failed.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("fails", [False, True])
def test_parallel_sessions_share_one_history_read(history, monkeypatch, fails):
    engaged = Event()
    release = Event()
    lock = Lock()
    starts = joined = 0
    real_git = gitwork.git
    real_result = Future.result

    def git(repo, *args):
        nonlocal starts
        if "--numstat" in args:
            with lock:
                starts += 1
                if starts > 1:
                    engaged.set()
            assert release.wait(15)
            if fails:
                return None
        return real_git(repo, *args)

    def result(future, timeout=None):
        nonlocal joined
        if current_thread().name == "AnyIO worker thread":
            with lock:
                joined += 1
                if joined == 2:
                    engaged.set()
        return real_result(future, timeout=timeout)

    monkeypatch.setattr(gitwork, "git", git)
    monkeypatch.setattr(Future, "result", result)
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(sessions, history) for _ in range(3)]
        try:
            assert engaged.wait(15)
        finally:
            release.set()
        results = [job.result(timeout=15)[1] for job in jobs]
    assert starts == 1
    assert joined == 2
    if fails:
        assert all("git" not in row for rows in results for row in rows)
        monkeypatch.setattr(gitwork, "git", real_git)
        _, recovered = sessions(history)
        assert sum(row["git"]["commits"] for row in recovered) == 1
    else:
        assert all(sum(row["git"]["commits"] for row in rows) == 1 for rows in results)


@pytest.mark.parametrize("failure", ["none", "incremental", "full"])
def test_backdated_history_has_a_bounded_fallback(history, monkeypatch, tmp_path, failure):
    from backend.routers import sessions_api

    repo = tmp_path / "repo"
    original_head = gitwork.head(repo)
    sessions(history)
    old = gitwork.commits(repo)[0].at
    new_head = _commit(repo, "earlier.txt", "Backdated commit", old - timedelta(minutes=1), tmp_path)
    ranges = []
    real_git = gitwork.git

    def git(repo, *args):
        if "--numstat" in args:
            ranges.append(args[-1])
            if failure == "incremental" or (failure == "full" and args[-1] == new_head):
                return None
        return real_git(repo, *args)

    with monkeypatch.context() as patch:
        patch.setattr(gitwork, "git", git)
        incremental, rows = sessions(history)

    expected_ranges = [f"{original_head}..{new_head}"]
    if failure != "incremental":
        expected_ranges.append(new_head)
    assert ranges == expected_ranges
    if failure != "none":
        assert all("git" not in row for row in rows)
        incremental, rows = sessions(history)
    assert sum(row["git"]["commits"] for row in rows) == 2

    # Compare the response body after an entirely fresh full history read.
    gitwork.forget()
    monkeypatch.setattr(sessions_api, "_git_rows", {})
    full, _ = sessions(history)
    assert incremental.content == full.content


def test_failed_git_is_not_cached_in_statistics_or_analytics(history, monkeypatch, tmp_path):
    from backend import analytics, statslib

    store = history.app.state.store
    repo = tmp_path / "repo"
    real_git = gitwork.git
    real_compute = statslib._compute
    counts = []

    def compute(current_store):
        counts.append(len(gitwork.commits(repo)))
        return real_compute(current_store)

    monkeypatch.setattr(statslib, "_compute", compute)
    with monkeypatch.context() as patch:
        patch.setattr(gitwork, "git", lambda repo, *args: None if "--numstat" in args else real_git(repo, *args))
        analytics.schema(store)
    analytics.schema(store)
    statslib.task_rows(store)
    analytics.schema(store)
    assert counts == [0, 1]


def test_discovery_failure_is_provisional_in_sessions_and_prompts(history, monkeypatch):
    created = history.post("/api/prompt-library", json={"title": "Probe", "text": "Synthetic work"})
    created.raise_for_status()

    def made():
        response = history.get("/api/prompt-library")
        response.raise_for_status()
        return next(row["made"] for row in response.json()["prompts"] if row["title"] == "Probe")

    with monkeypatch.context() as patch:
        patch.setattr(gitwork, "git_worktree", lambda cwd: None)
        failed, rows = sessions(history)
        assert all("git" not in row for row in rows)
        assert "etag" not in failed.headers
        assert made() == {"tasks": 0}

    _, rows = sessions(history)
    assert sum(row["git"]["commits"] for row in rows) == 1
    assert made()["commits"] == 1


def test_conditional_session_get_revalidates_head(history, tmp_path):
    response, _ = sessions(history)
    old_tag = response.headers["etag"]
    assert history.get(ROUTE, headers={"If-None-Match": old_tag}).status_code == 304

    repo = tmp_path / "repo"
    stamp = gitwork.commits(repo)[0].at
    _commit(repo, "second.txt", "Second commit", stamp + timedelta(seconds=1), tmp_path)
    changed = history.get(ROUTE, headers={"If-None-Match": old_tag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != old_tag
    assert sum(row["git"]["commits"] for row in changed.json()["sessions"]) == 2


def test_parallel_workers_pin_one_head_in_one_request(tmp_path, monkeypatch):
    entered = Event()
    release = Event()

    def head(_repo):
        if entered.is_set():
            return "new"
        entered.set()
        assert release.wait(15)
        return "old"

    monkeypatch.setattr(gitwork, "head", head)
    with gitwork.history_request(), ThreadPoolExecutor(1) as pool:
        first = pool.submit(copy_context().run, gitwork.history_head, tmp_path)
        try:
            assert entered.wait(15)
            second = gitwork.history_head(tmp_path)
        finally:
            release.set()
        assert first.result(timeout=15) == second == gitwork.history_head(tmp_path)


def test_merge_dag_keeps_full_git_log_order(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    base = datetime.now().astimezone().replace(microsecond=0) - timedelta(days=2)

    def git(*args, when=base, author=None):
        env = git_env(GIT_AUTHOR_DATE=(author or when).isoformat(), GIT_COMMITTER_DATE=when.isoformat())
        subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, check=True)

    git("commit", "--allow-empty", "-m", "base")
    git("branch", "side")
    git("commit", "--allow-empty", "-m", "main", when=base + timedelta(hours=2))
    gitwork.commits(repo)
    git("checkout", "-q", "side")
    git("commit", "--allow-empty", "-m", "side", when=base + timedelta(hours=1), author=base + timedelta(hours=2))
    git("checkout", "-q", "main")
    git("merge", "--no-ff", "-m", "merge", "side", when=base + timedelta(hours=3))
    reads = []
    real_git = gitwork.git

    def track_numstat(repo, *args):
        if "--numstat" in args:
            reads.append(args)
        return real_git(repo, *args)

    with monkeypatch.context() as patch:
        patch.setattr(gitwork, "git", track_numstat)
        reused = gitwork.commits(repo)
    assert len(reads) == 1
    assert "--no-walk=unsorted" in reads[0]
    assert set(reads[0][-2:]) == {commit.sha for commit in reused if commit.subject in {"merge", "side"}}
    gitwork.forget()
    assert reused == gitwork.commits(repo)


@pytest.mark.parametrize("attributes", [None, ".gitattributes", "nested/.gitattributes"])
@pytest.mark.parametrize("advance", ["linear", "checkout", "merge"])
def test_checkout_and_merge_recheck_numstat_attributes(history, tmp_path, monkeypatch, attributes, advance):
    from backend.routers import sessions_api

    repo = tmp_path / "repo"
    first = gitwork.commits(repo)[0]
    (repo / "nested").mkdir()
    _commit(repo, "nested/a.txt", "Nested work", first.at + timedelta(seconds=1), tmp_path)
    stamp = (first.at + timedelta(seconds=7)).astimezone().isoformat()
    env = git_env(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, check=True)

    git("branch", "other")
    (repo / "main-file").write_text("m\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Main")
    sessions(history)

    if advance != "linear":
        git("checkout", "-q", "other")
    (repo / "side-file").write_text("x\ny\n", encoding="utf-8")
    if attributes is not None:
        (repo / attributes).write_text("a.txt -diff\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Side")
    if advance == "merge":
        git("checkout", "-q", "main")
        git("merge", "--no-ff", "other", "-m", "Merge")

    warm, _ = sessions(history)
    warm_history = gitwork.commits(repo)
    gitwork.forget()
    monkeypatch.setattr(sessions_api, "_git_rows", {})
    cold, _ = sessions(history)
    assert warm.content == cold.content
    assert warm_history == gitwork.commits(repo)


@pytest.mark.parametrize("failure", [None, "rev-list", "log"])
def test_merge_exposes_recent_ancestor_behind_old_cutoff(history, tmp_path, monkeypatch, failure):
    from backend.routers import sessions_api

    repo = tmp_path / "repo"
    ancestor = gitwork.commits(repo)[0]
    assert ancestor.made_epoch is not None
    base = datetime.fromtimestamp(ancestor.made_epoch, UTC)

    def git(*args, date=base):
        stamp = date.isoformat()
        subprocess.run(
            ["git", *args], cwd=repo,
            env=git_env(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp),
            capture_output=True, check=True,
        )

    git("branch", "side", ancestor.sha)
    git("commit", "--allow-empty", "-m", "Backdated main",
        date=base - timedelta(days=gitwork.HORIZON_DAYS + 30))
    gitwork.forget()
    _, before = sessions(history)
    assert sum(row["git"]["commits"] for row in before) == 0

    git("checkout", "-q", "side")
    git("commit", "--allow-empty", "-m", "Side", date=base + timedelta(seconds=1))
    git("checkout", "-q", "main")
    git("merge", "--no-ff", "-m", "Merge", "side", date=base + timedelta(seconds=2))

    def assert_same_history(expected):
        warm, warm_rows = sessions(history)
        warm_log = gitwork.commits(repo)
        gitwork.forget()
        monkeypatch.setattr(sessions_api, "_git_rows", {})
        cold, cold_rows = sessions(history)
        cold_log = gitwork.commits(repo)
        assert [commit.subject for commit in cold_log] == expected
        assert warm_log == cold_log
        assert sum(row["git"]["commits"] for row in warm_rows) == len(expected)
        assert sum(row["git"]["commits"] for row in cold_rows) == len(expected)
        assert warm.content == cold.content

    if failure is not None:
        commands = []
        real_git = gitwork.git

        def fail_one_read(repo, *args):
            commands.append(args[0])
            return None if args[0] == failure else real_git(repo, *args)

        with monkeypatch.context() as patch:
            patch.setattr(gitwork, "git", fail_one_read)
            provisional, rows = sessions(history)
        assert commands == (["rev-list"] if failure == "rev-list" else ["rev-list", "log"])
        assert all("git" not in row for row in rows)
        assert provisional.headers["cache-control"] == "no-store"
        assert "etag" not in provisional.headers

    assert_same_history(["Merge", "Side", ancestor.subject])
    edge = int(ancestor.made_epoch) + gitwork.HORIZON_DAYS * 86400
    monkeypatch.setenv("GIT_TEST_DATE_NOW", str(edge + 1))
    assert_same_history(["Merge", "Side"])


def test_conditional_get_retries_expired_missing_worktree(history, tmp_path, monkeypatch):
    metadata = tmp_path / "repo" / ".git"
    parked = tmp_path / "parked.git"
    metadata.rename(parked)
    try:
        before, rows = sessions(history)
        assert all(row["git"]["commits"] == 0 for row in rows)
    finally:
        parked.rename(metadata)

    monkeypatch.setattr(gitwork, "NO_REPO_RETRY_S", 0)
    after = history.get(ROUTE, headers={"If-None-Match": before.headers["etag"]})
    assert after.status_code == 200
    assert sum(row["git"]["commits"] for row in after.json()["sessions"]) == 1


def test_backdated_past_cutoff_response_matches_cold_read(history, tmp_path, monkeypatch):
    from backend.routers import sessions_api

    repo = tmp_path / "repo"
    _, rows = sessions(history)
    assert sum(row["git"]["commits"] for row in rows) == 1
    old = gitwork.commits(repo)[0].at
    _commit(repo, "ancient.txt", "Beyond horizon", old - timedelta(days=gitwork.HORIZON_DAYS + 30), tmp_path)
    reused, rows = sessions(history)
    assert sum(row["git"]["commits"] for row in rows) == 0

    gitwork.forget()
    monkeypatch.setattr(sessions_api, "_git_rows", {})
    cold, _ = sessions(history)
    assert reused.content == cold.content


def test_incremental_history_drops_expired_held_commits(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    start = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
    edge = start - timedelta(days=1) + timedelta(minutes=1)
    monkeypatch.setenv("GIT_TEST_DATE_NOW", str(int(start.timestamp())))
    _commit(repo, "edge.txt", "edge", edge, tmp_path)
    assert [c.subject for c in gitwork.commits(repo, 1)] == ["edge"]

    later = start + timedelta(minutes=2)
    monkeypatch.setenv("GIT_TEST_DATE_NOW", str(int(later.timestamp())))
    _commit(repo, "later.txt", "later", later, tmp_path)
    reused = [c.subject for c in gitwork.commits(repo, 1)]
    gitwork.forget()
    assert reused == [c.subject for c in gitwork.commits(repo, 1)] == ["later"]


def test_conditional_get_changes_when_same_head_history_ages_out(history, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    # Git's relative horizon is elapsed time. Adding days to a local
    # datetime can move the boundary by an hour across a DST transition.
    committed = int(subprocess.check_output(
        ["git", "show", "-s", "--format=%ct", "HEAD"], cwd=repo, text=True,
    ))
    boundary = committed + int(timedelta(days=gitwork.HORIZON_DAYS).total_seconds())
    minute = int(timedelta(minutes=1).total_seconds())
    monkeypatch.setenv("GIT_TEST_DATE_NOW", str(boundary - minute))
    before, rows = sessions(history)
    assert sum(row["git"]["commits"] for row in rows) == 1
    headers = {"If-None-Match": before.headers["etag"]}
    assert history.get(ROUTE, headers=headers).status_code == 304

    monkeypatch.setenv("GIT_TEST_DATE_NOW", str(boundary + minute))
    assert subprocess.check_output(
        ["git", "log", f"--since={gitwork.HORIZON_DAYS} days ago", "--format=%H", "HEAD"],
        cwd=repo, text=True,
    ) == ""
    after = history.get(ROUTE, headers=headers)
    assert after.status_code == 200
    assert after.headers["etag"] != before.headers["etag"]
    assert sum(row["git"]["commits"] for row in after.json()["sessions"]) == 0
    assert history.get(ROUTE, headers=headers).status_code == 200
