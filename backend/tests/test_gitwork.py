"""Commits attributed to the turns they landed in — from git, after the fact."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import gitwork
from tests.conftest import git_env, git_repo

# Keep the fixture commits within gitwork's rolling history window.
ANCHOR = datetime.now().date() - timedelta(days=10)
DAY_ISO = ANCHOR.isoformat()
NEXT_DAY_ISO = (ANCHOR + timedelta(days=1)).isoformat()
DAY_SP = ANCHOR.strftime("%y%m-%d")


def _repo(tmp: Path) -> Path:
    return git_repo(tmp / "proj")


def _commit(repo: Path, at: str, subject: str, files: dict[str, str]) -> None:
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    env = git_env(GIT_AUTHOR_DATE=at, GIT_COMMITTER_DATE=at)
    subprocess.run(
        ["git", "commit", "-q", "-m", f"{subject}\n\nClaude-Session: https://claude.ai/code/session_x"],
        cwd=repo, check=True, env=env,
    )


def test_commits_land_in_the_turn_whose_window_holds_them(tmp_path):
    gitwork.forget()
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "first thing", {"a.py": "1\n2\n"})
    _commit(repo, f"{DAY_ISO}T10:12:00", "second thing", {"a.py": "1\n", "b.py": "x\n"})
    _commit(repo, f"{DAY_ISO}T10:40:00", "after the session, still mine", {"c.py": "y\n"})
    _commit(repo, f"{DAY_ISO}T12:00:00", "somebody else's afternoon", {"d.py": "z\n"})

    turns = [{"n": 1, "at": "10:00"}, {"n": 2, "at": "10:10"}, {"n": 3, "at": "10:20"}]
    stamps = gitwork.turn_stamps(DAY_SP, turns)
    per = gitwork.attribute(gitwork.commits(repo), stamps, datetime(ANCHOR.year, ANCHOR.month, ANCHOR.day, 10, 25))

    assert [c.subject for c in per[0]] == ["first thing"]
    assert [c.subject for c in per[1]] == ["second thing"]
    assert [c.subject for c in per[2]] == ["after the session, still mine"], \
        "the last turn keeps a tail — the commit lands after the reply that describes it"
    assert per[1][0].files == [("a.py", 0, 1), ("b.py", 1, 0)]
    assert per[0][0].session == "https://claude.ai/code/session_x"


def test_a_session_across_midnight_keeps_its_turns_in_order():
    stamps = gitwork.turn_stamps("2609-01", [{"at": "23:50"}, {"at": "00:05"}, {"at": "00:30"}])
    assert [s.day for s in stamps] == [1, 2, 2]
    assert stamps[1] > stamps[0]


def test_the_log_is_read_once_per_head(tmp_path, monkeypatch):
    gitwork.forget()
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "one", {"a.py": "1\n"})
    calls = {"n": 0}
    real = gitwork.git

    def counting(r, *args):
        if args and args[0] == "log":
            calls["n"] += 1
        return real(r, *args)

    monkeypatch.setattr(gitwork, "git", counting)
    gitwork.commits(repo)
    gitwork.commits(repo)
    assert calls["n"] == 1
    _commit(repo, f"{DAY_ISO}T10:04:00", "two", {"b.py": "1\n"})
    assert len(gitwork.commits(repo)) == 2
    assert calls["n"] == 2


def _shape(cs):
    return [(c.sha, c.at, c.subject, c.files) for c in cs]


def test_a_new_head_reads_only_the_new_commits_and_matches_a_full_read(tmp_path, monkeypatch):
    gitwork.forget()
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "one", {"a.py": "1\n"})
    _commit(repo, f"{DAY_ISO}T10:05:00", "two", {"b.py": "1\n2\n"})
    ranges: list[tuple[str, ...]] = []
    real = gitwork.git

    def recording(r, *args):
        if args and args[0] == "log":
            ranges.append(tuple(a for a in args if ".." in a))
        return real(r, *args)

    monkeypatch.setattr(gitwork, "git", recording)
    gitwork.commits(repo)
    _commit(repo, f"{DAY_ISO}T10:09:00", "three", {"a.py": "1\n2\n3\n", "c.py": "x\n"})
    grown = gitwork.commits(repo)
    assert ranges[-1] and ranges[-1][0].endswith(".." + gitwork.head(repo))   # only the new commit's diff
    gitwork.forget()
    assert _shape(grown) == _shape(gitwork.commits(repo))
    assert [c.subject for c in grown] == ["three", "two", "one"]


def test_a_head_that_does_not_descend_reads_the_whole_log_again(tmp_path):
    gitwork.forget()
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "one", {"a.py": "1\n"})
    _commit(repo, f"{DAY_ISO}T10:05:00", "two", {"b.py": "1\n"})
    assert len(gitwork.commits(repo)) == 2
    subprocess.run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=repo, check=True)
    _commit(repo, f"{DAY_ISO}T10:07:00", "two again", {"c.py": "1\n"})
    assert [c.subject for c in gitwork.commits(repo)] == ["two again", "one"]
    # A commit dated before the newest one held goes where a full read puts it.
    _commit(repo, f"{DAY_ISO}T10:06:00", "back-dated", {"d.py": "1\n"})
    got = gitwork.commits(repo)
    gitwork.forget()
    assert _shape(got) == _shape(gitwork.commits(repo))


def test_session_work_from_the_chats_own_cwd(tmp_path):
    gitwork.forget()
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "first thing", {"a.py": "1\n2\n"})
    chat_dir = tmp_path / "chats" / "cc-1"
    chat_dir.mkdir(parents=True)
    (chat_dir / "meta.json").write_text(json.dumps({"cwd": str(repo)}), encoding="utf-8")
    chat = chat_dir / "chat.md"
    chat.write_text("# x\n", encoding="utf-8")

    work, total = gitwork.session_work(chat, DAY_SP, "10:20", [
        {"n": 1, "at": "10:00", "user": "do it", "agent": "done"},
        {"n": 2, "at": "10:10", "user": "thanks", "agent": "ok"},
    ])
    assert work[0]["files_n"] == 1 and work[0]["add"] == 2
    assert work[0]["commits"][0]["subject"] == "first thing"
    assert work[1] is None, "a turn with no commit says nothing"
    assert total == {"commits": 1, "files": 1, "add": 2, "del": 0}


def test_no_repo_no_work(tmp_path):
    gitwork.forget()
    chat_dir = tmp_path / "chats" / "cc-2"
    chat_dir.mkdir(parents=True)
    (chat_dir / "meta.json").write_text(json.dumps({"cwd": str(tmp_path / "nowhere")}), encoding="utf-8")
    chat = chat_dir / "chat.md"
    chat.write_text("# x\n", encoding="utf-8")
    work, total = gitwork.session_work(chat, DAY_SP, "10:20", [{"n": 1, "at": "10:00"}])
    assert work == [None] and total["commits"] == 0


# ---------------------------------------------------------------------------
# The hook's stamp — exact commits, and edits that were never committed
# ---------------------------------------------------------------------------

import json as _json
import sys as _sys

_sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "hooks"))
import capture as _capture  # noqa: E402


@pytest.mark.parametrize("reader", ["hook", "scan", "file-entry", "live-diff", "timer", "project", "diagnostics", "timelapse", "setup"])
def test_git_reads_leave_the_index_and_a_writers_lock_alone(tmp_path, reader):
    from backend import diagnostics, file_entries, projectfacts, scanlib, timeauto
    from backend.routers import setup, timelapse

    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "base", {"same.txt": "same\n", "edit.txt": "before\n"})
    # A real textual edit plus a touched, otherwise unchanged entry: reads
    # were rewriting the cached stat for same.txt and taking index.lock.
    os.utime(repo / "same.txt", (1_700_000_000, 1_700_000_000))
    (repo / "edit.txt").write_text("after\n", encoding="utf-8")
    index = repo / ".git" / "index"
    lock = repo / ".git" / "index.lock"
    before = index.read_bytes(), index.stat().st_mtime_ns
    readers = {
        "hook": lambda: _capture.work_stamp(str(repo)),
        "scan": lambda: scanlib._uncommitted(repo),
        "file-entry": lambda: file_entries.git_fill(repo, [{"path": "edit.txt"}], "HEAD", None),
        "live-diff": lambda: gitwork.diff(repo, None, None),
        "timer": lambda: timeauto.AutoTimer(SimpleNamespace(data_root=tmp_path))._files_changed_at("test", repo),
        "project": lambda: projectfacts._repo_facts(repo, 1),
        "diagnostics": lambda: diagnostics.machine(repo)[0],
        "timelapse": lambda: timelapse._git_log(str(repo), DAY_ISO, NEXT_DAY_ISO),
        "setup": lambda: setup._is_git_repo(str(repo)),
    }

    result = readers[reader]()
    assert result is not None
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before
    assert not lock.exists()

    lock.write_bytes(b"another git process owns this lock")
    assert readers[reader]() == result
    assert lock.read_bytes() == b"another git process owns this lock"
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def test_the_hook_stamps_head_new_commits_and_the_dirty_tree(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "first", {"a.py": "1\n2\n"})
    first = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()

    stamp = _capture.work_stamp(str(repo), prev_head="")
    assert stamp["head"] == first and stamp["commits"] == [], "nothing since a first stamp"
    assert stamp["dirty"] == {"files": 0, "add": 0, "del": 0, "paths": []}

    _commit(repo, f"{DAY_ISO}T10:12:00", "second", {"b.py": "x\n"})
    (repo / "a.py").write_text("1\n2\n3\n", encoding="utf-8")       # tracked, edited
    (repo / "notes.md").write_text("one\ntwo\n", encoding="utf-8")   # untracked
    second = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()

    stamp = _capture.work_stamp(str(repo), prev_head=first)
    assert stamp["head"] == second
    assert stamp["commits"] == [second], "exactly the commit since the previous stamp"
    assert stamp["dirty"]["files"] == 2
    assert {p["path"]: (p["add"], p["del"], p.get("new", False)) for p in stamp["dirty"]["paths"]} == {
        "a.py": (1, 0, False), "notes.md": (2, 0, True),
    }

    assert _capture.work_stamp(str(tmp_path / "nowhere"), "") is None
    assert _capture.work_stamp("", "") is None


def test_a_stamped_turn_is_exact_and_an_unstamped_one_falls_back_to_the_clock(tmp_path):
    gitwork.forget()
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "clocked in", {"a.py": "1\n"})
    _commit(repo, f"{DAY_ISO}T10:11:00", "stamped", {"b.py": "1\n"})
    shas = subprocess.run(["git", "rev-list", "--reverse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.split()

    chat_dir = tmp_path / "chats" / "cc-1"
    chat_dir.mkdir(parents=True)
    (chat_dir / "meta.json").write_text(json.dumps({"cwd": str(repo)}), encoding="utf-8")
    chat = chat_dir / "chat.md"
    chat.write_text("# x\n", encoding="utf-8")
    # Only turn 2 was stamped; it claims the second commit and carries an edit.
    (chat_dir / "work.jsonl").write_text(_json.dumps({
        "turn": 2, "at": f"{DAY_ISO}T10:12:00", "head": shas[1], "commits": [shas[1]],
        "dirty": {"files": 1, "add": 4, "del": 1, "paths": [{"path": "c.py", "add": 4, "del": 1}]},
    }) + "\n", encoding="utf-8")

    work, total = gitwork.session_work(chat, DAY_SP, "10:20", [
        {"n": 1, "at": "10:00"}, {"n": 2, "at": "10:10"}, {"n": 3, "at": "10:15"},
    ])
    assert work[0]["exact"] is False and [c["subject"] for c in work[0]["commits"]] == ["clocked in"]
    assert work[1]["exact"] is True and [c["subject"] for c in work[1]["commits"]] == ["stamped"]
    assert work[1]["uncommitted"]["paths"][0]["path"] == "c.py"
    assert work[2] is None, "the stamped commit is not offered to the clock again"
    assert total["commits"] == 2


def test_the_diff_behind_a_work_line(tmp_path):
    gitwork.forget()
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "first", {"a.py": "1\n2\n"})
    _commit(repo, f"{DAY_ISO}T10:12:00", "second", {"a.py": "1\n", "b.py": "x\n"})
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()

    one = gitwork.diff(repo, sha, "a.py")
    assert one["live"] is False and one["sha"] == sha[:7]
    assert "-2" in one["diff"] and "b.py" not in one["diff"], "one file of the commit"
    whole = gitwork.diff(repo, sha, None)
    assert "a.py" in whole["diff"] and "b.py" in whole["diff"]

    (repo / "a.py").write_text("1\n3\n", encoding="utf-8")
    (repo / "new.txt").write_text("hello\nworld\n", encoding="utf-8")
    live = gitwork.diff(repo, None, "a.py")
    assert live["live"] is True and "+3" in live["diff"]
    fresh = gitwork.diff(repo, None, "new.txt")
    assert "+hello" in fresh["diff"] and "/dev/null" in fresh["diff"], "an untracked file is all new"

    assert gitwork.diff(repo, "not-a-sha!", None) is None
    assert gitwork.diff(repo, sha, "../../etc/passwd") is None, "never outside the repo"
    assert gitwork.open_file(repo, "../../etc/passwd") == (False, "../../etc/passwd is not in the repository")


def test_a_commit_made_after_the_stamp_still_belongs_to_its_turn(tmp_path):
    """The stamp is written when the turn opens; the work comes after it."""
    gitwork.forget()
    repo = _repo(tmp_path)
    _commit(repo, f"{DAY_ISO}T10:03:00", "before the stamp", {"a.py": "1\n2\n"})
    early = gitwork.commits(repo)[0].sha
    _commit(repo, f"{DAY_ISO}T10:08:00", "after the stamp", {"b.py": "x\n"})

    chat_dir = tmp_path / "chats" / "cc-late"
    chat_dir.mkdir(parents=True)
    (chat_dir / "meta.json").write_text(json.dumps({"cwd": str(repo)}), encoding="utf-8")
    chat = chat_dir / "chat.md"
    chat.write_text("# x\n", encoding="utf-8")
    # The hook stamped turn 1 knowing only the commit that existed then.
    (chat_dir / "work.jsonl").write_text(
        json.dumps({"turn": 1, "commits": [early]}) + "\n", encoding="utf-8")

    gitwork.forget()
    work, total = gitwork.session_work(chat, DAY_SP, "10:20", [
        {"n": 1, "at": "10:00", "user": "do it", "agent": "done"},
    ])
    subjects = [c["subject"] for c in work[0]["commits"]]
    assert subjects == ["before the stamp", "after the stamp"]
    assert total["commits"] == 2 and work[0]["files_n"] == 2


def test_head_is_read_from_the_repo_without_starting_git(tmp_path, monkeypatch):
    repo = git_repo(tmp_path / "r")
    (repo / "a").write_text("1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "one"], cwd=repo, check=True)
    expected = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()

    calls = {"n": 0}
    real = gitwork.git

    def counting(r, *args, **kw):
        calls["n"] += 1
        return real(r, *args, **kw)

    monkeypatch.setattr(gitwork, "git", counting)
    assert gitwork.head(repo) == expected
    assert calls["n"] == 0, "HEAD is in .git/HEAD and the ref file; no process needed"
    # A linked worktree on a branch of its own, one on a plain commit, and a packed ref: the files say it too.
    linked, detached = tmp_path / "linked", tmp_path / "detached"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "side", str(linked)], cwd=repo, check=True)
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(detached)], cwd=repo, check=True)
    (linked / "b").write_text("2\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=linked, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "two"], cwd=linked, check=True)
    side = subprocess.run(["git", "rev-parse", "HEAD"], cwd=linked, check=True, capture_output=True, text=True).stdout.strip()
    assert side != expected
    for packed in (False, True):
        if packed:
            subprocess.run(["git", "pack-refs", "--all"], cwd=repo, check=True)
        assert [gitwork.head(place) for place in (repo, linked, detached)] == [expected, side, expected]
    assert calls["n"] == 0
    # What the files do not say is still asked of git.
    monkeypatch.setattr(gitwork, "head_commit", lambda _repo: ("", ""))
    assert gitwork.head(repo) == expected
    assert calls["n"] == 1


def test_fast_head_shares_strict_git_entry_parser_with_gitmirror(tmp_path: Path, monkeypatch) -> None:
    """_fast_head uses gitmirror.resolve_git_entry and parse_head_bytes: agrees on spoofed .git and real layouts."""
    from backend import gitmirror

    def _run_git(cwd: Path, *args: str) -> str:
        out = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, check=True,
        )
        return out.stdout.strip()

    def _init(path: Path) -> Path:
        path.mkdir(parents=True)
        _run_git(path, "init", "-q", "-b", "main")
        _run_git(path, "config", "user.email", "test@example.com")
        _run_git(path, "config", "user.name", "Test")
        (path / "f.txt").write_text("hello\n", encoding="utf-8")
        _run_git(path, "add", "f.txt")
        _run_git(path, "commit", "-q", "-m", "init")
        return path

    # Build real layouts BEFORE blocking gitwork.git so _fast_head proves 0 git subprocess calls.
    repo = _init(tmp_path / "repo")
    _run_git(repo, "checkout", "-q", "-b", "feature/@/fix")
    (repo / "f.txt").write_text("at-branch\n", encoding="utf-8")
    _run_git(repo, "add", "f.txt")
    _run_git(repo, "commit", "-q", "-m", "at-branch")
    repo_sha = _run_git(repo, "rev-parse", "HEAD")

    wt = tmp_path / "linked-wt"
    _run_git(repo, "worktree", "add", "-q", "-b", "wt/@/side", str(wt))
    (wt / "w.txt").write_text("wt\n", encoding="utf-8")
    _run_git(wt, "add", "w.txt")
    _run_git(wt, "commit", "-q", "-m", "wt commit")
    wt_sha = _run_git(wt, "rev-parse", "HEAD")

    upstream = _init(tmp_path / "sub-upstream")
    parent = _init(tmp_path / "superproject")
    subprocess.run(
        ["git", "-C", str(parent), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(upstream), "sub"],
        check=True, capture_output=True, text=True,
    )
    _run_git(parent, "commit", "-q", "-m", "add sub")
    sub = parent / "sub"
    sub_sha = _run_git(sub, "rev-parse", "HEAD")

    sep_work = tmp_path / "sep-work"
    sep_git = tmp_path / "sep-git"
    sep_work.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", "--separate-git-dir", str(sep_git), str(sep_work)],
        check=True, capture_output=True, text=True,
    )
    _run_git(sep_work, "config", "user.email", "test@example.com")
    _run_git(sep_work, "config", "user.name", "Test")
    (sep_work / "s.txt").write_text("sep\n", encoding="utf-8")
    _run_git(sep_work, "add", "s.txt")
    _run_git(sep_work, "commit", "-q", "-m", "sep")
    sep_sha = _run_git(sep_work, "rev-parse", "HEAD")

    # Block gitwork.git so any subprocess attempt fails the test.
    def _forbid_git(*_a, **_kw):
        raise AssertionError("_fast_head must not invoke git")

    monkeypatch.setattr(gitwork, "git", _forbid_git)

    # 1. Valid layouts: normal (@-component branch), linked worktree, submodule, separate-git-dir.
    assert gitwork._fast_head(repo) == repo_sha
    assert gitwork._fast_head(wt) == wt_sha
    assert gitwork._fast_head(sub) == sub_sha
    assert gitwork._fast_head(sep_work) == sep_sha
    assert gitwork.head_commit(repo) == ("refs/heads/feature/@/fix", repo_sha)
    assert gitwork.head_commit(wt) == ("refs/heads/wt/@/side", wt_sha)

    # Tab after "ref:" uses the same shared HEAD parser as gitmirror._require_valid_gitdir.
    (repo / ".git" / "HEAD").write_bytes(b"ref:\trefs/heads/feature/@/fix\n")
    assert gitmirror.resolve_git_entry(repo) is not None
    assert gitwork._fast_head(repo) == repo_sha
    (repo / ".git" / "HEAD").write_bytes(b"ref: refs/heads/feature/@/fix\n")

    # Packed refs in both main repo and linked worktree.
    _run_git(repo, "pack-refs", "--all")
    assert gitwork._fast_head(repo) == repo_sha
    assert gitwork._fast_head(wt) == wt_sha

    # Detached HEAD (lowercase, uppercase 40-hex matching git rev-parse HEAD, and uppercase 64-hex OID).
    (sep_git / "HEAD").write_text(f"{sep_sha}\n", encoding="utf-8")
    assert gitwork._fast_head(sep_work) == sep_sha
    (sep_git / "HEAD").write_text(f"{sep_sha.upper()}\n", encoding="utf-8")
    assert _run_git(sep_work, "rev-parse", "HEAD") == sep_sha
    assert gitwork._fast_head(sep_work) == sep_sha
    sha256_upper = ("A1B2C3D4" * 8)
    (sep_git / "HEAD").write_text(f"{sha256_upper}\n", encoding="utf-8")
    assert gitwork._fast_head(sep_work) == sha256_upper.lower()
    (sep_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    # Loose symbolic ref shadowing a stale packed-refs entry of the same name must never return the stale SHA.
    sym_repo = _init(tmp_path / "sym-shadow")
    _run_git(sym_repo, "checkout", "-q", "-b", "feature/@/fix")
    (sym_repo / "f.txt").write_text("commit-a\n", encoding="utf-8")
    _run_git(sym_repo, "add", "f.txt")
    _run_git(sym_repo, "commit", "-q", "-m", "A")
    sha_a = _run_git(sym_repo, "rev-parse", "HEAD")
    _run_git(sym_repo, "pack-refs", "--all")
    _run_git(sym_repo, "checkout", "-q", "-b", "other")
    (sym_repo / "f.txt").write_text("commit-b\n", encoding="utf-8")
    _run_git(sym_repo, "add", "f.txt")
    _run_git(sym_repo, "commit", "-q", "-m", "B")
    sha_b = _run_git(sym_repo, "rev-parse", "HEAD")
    assert sha_a != sha_b
    _run_git(sym_repo, "symbolic-ref", "refs/heads/feature/@/fix", "refs/heads/other")
    _run_git(sym_repo, "symbolic-ref", "HEAD", "refs/heads/feature/@/fix")
    assert _run_git(sym_repo, "rev-parse", "HEAD") == sha_b
    assert gitwork._fast_head(sym_repo) == sha_b

    # Corrupt loose ref or symref cycle shadowing packed-refs must return "", never stale sha_a.
    loose_at = sym_repo / ".git" / "refs" / "heads" / "feature" / "@" / "fix"
    loose_at.write_bytes(b"not-a-valid-ref\n")
    assert gitwork._fast_head(sym_repo) == ""
    (sym_repo / ".git" / "refs" / "heads" / "cyc1").write_bytes(b"ref: refs/heads/cyc2\n")
    (sym_repo / ".git" / "refs" / "heads" / "cyc2").write_bytes(b"ref: refs/heads/cyc1\n")
    loose_at.write_bytes(b"ref: refs/heads/cyc1\n")
    assert gitwork._fast_head(sym_repo) == ""

    # Symref depth boundary matches Git's SYMREF_MAXDEPTH: HEAD -> s3 -> s2 -> s1 -> branch succeeds,
    # while HEAD -> s4 -> s3 -> s2 -> s1 -> branch is rejected by both real git and _fast_head.
    depth_repo = _init(tmp_path / "sym-depth")
    _run_git(depth_repo, "checkout", "-q", "-b", "feature/@/fix")
    depth_sha = _run_git(depth_repo, "rev-parse", "HEAD")
    _run_git(depth_repo, "symbolic-ref", "refs/heads/s1", "refs/heads/feature/@/fix")
    _run_git(depth_repo, "symbolic-ref", "refs/heads/s2", "refs/heads/s1")
    _run_git(depth_repo, "symbolic-ref", "refs/heads/s3", "refs/heads/s2")
    _run_git(depth_repo, "symbolic-ref", "refs/heads/s4", "refs/heads/s3")

    _run_git(depth_repo, "symbolic-ref", "HEAD", "refs/heads/s3")
    git_s3 = subprocess.run(["git", "-C", str(depth_repo), "rev-parse", "--verify", "HEAD"], capture_output=True, text=True)
    assert git_s3.returncode == 0 and git_s3.stdout.strip() == depth_sha
    assert gitwork._fast_head(depth_repo) == depth_sha

    _run_git(depth_repo, "symbolic-ref", "HEAD", "refs/heads/s4")
    git_s4 = subprocess.run(["git", "-C", str(depth_repo), "rev-parse", "--verify", "HEAD"], capture_output=True, text=True)
    assert git_s4.returncode != 0
    assert gitwork._fast_head(depth_repo) == ""

    # 2. Missing .git returns None in resolve_git_entry and "" in _fast_head.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert gitmirror.resolve_git_entry(plain) is None
    assert gitwork._fast_head(plain) == ""

    # 3. Spoofed / invalid .git entries: resolve_git_entry raises MirrorError and _fast_head returns "".
    empty_target = tmp_path / "empty-dir"
    empty_target.mkdir()
    spoof_empty = tmp_path / "spoof-empty"
    spoof_empty.mkdir()
    (spoof_empty / ".git").write_text(f"gitdir: {empty_target}\n", encoding="utf-8")

    # Spoofed gitdir with a fake 40-hex HEAD but no objects/ or refs/ — old _fast_head would have returned the SHA.
    fake_head_dir = tmp_path / "fake-head-only"
    fake_head_dir.mkdir()
    (fake_head_dir / "HEAD").write_text(f"{repo_sha}\n", encoding="utf-8")
    spoof_head = tmp_path / "spoof-head"
    spoof_head.mkdir()
    (spoof_head / ".git").write_text(f"gitdir: {fake_head_dir}\n", encoding="utf-8")

    # Missing space after "gitdir:" even pointing at a real .git directory.
    no_space = tmp_path / "no-space"
    no_space.mkdir()
    (no_space / ".git").write_text(f"gitdir:{repo / '.git'}\n", encoding="utf-8")

    # Trailing extra line in .git file.
    extra_line = tmp_path / "extra-line"
    extra_line.mkdir()
    (extra_line / ".git").write_text(f"gitdir: {repo / '.git'}\nextra\n", encoding="utf-8")

    # Broken commondir file pointing to nonexistent directory.
    bad_common_git = tmp_path / "bad-common-git"
    bad_common_git.mkdir()
    (bad_common_git / "HEAD").write_text(f"{repo_sha}\n", encoding="utf-8")
    (bad_common_git / "commondir").write_text("does-not-exist\n", encoding="utf-8")
    bad_common = tmp_path / "bad-common"
    bad_common.mkdir()
    (bad_common / ".git").write_text(f"gitdir: {bad_common_git}\n", encoding="utf-8")

    # Invalid symref in HEAD (bare "@" and "@{").
    bad_symref = _init(tmp_path / "bad-symref")
    (bad_symref / ".git" / "HEAD").write_bytes(b"ref: @\n")
    bad_reflog = _init(tmp_path / "bad-reflog")
    (bad_reflog / ".git" / "HEAD").write_bytes(b"ref: refs/heads/a@{0}\n")

    for bad_path in (spoof_empty, spoof_head, no_space, extra_line, bad_common, bad_symref, bad_reflog):
        with pytest.raises(gitmirror.MirrorError):
            gitmirror.resolve_git_entry(bad_path)
        assert gitwork._fast_head(bad_path) == "", bad_path
