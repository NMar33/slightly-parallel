"""Git backup: the mirror of a repository's branches (backend/gitmirror.py).

Every test builds its own small repositories under tmp_path: invented
branches and files, real git.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from backend import file_safety, gitmirror

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
T0 = 1_800_000_000.0     # a fixed "now"; minutes and days are counted from it
DAY = 86400


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], env=ENV, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "--quiet", "-b", "main")
    commit(path, "first")
    return path


def commit(repo: Path, text: str) -> str:
    (repo / "note.txt").write_text(text + "\n", encoding="utf-8")
    git(repo, "add", "note.txt")
    git(repo, "commit", "--quiet", "-m", text)
    return git(repo, "rev-parse", "HEAD")


def heads(mirror: Path) -> dict[str, str]:
    return gitmirror._refs(mirror, gitmirror.HEADS, run=subprocess.run)


def kept_refs(mirror: Path) -> dict[str, str]:
    return gitmirror._refs(mirror, gitmirror.KEPT, run=subprocess.run)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "work")


@pytest.fixture()
def mirror(tmp_path: Path) -> Path:
    return tmp_path / "mirrors" / "demo.git"


def side(repo: Path, branch: str, text: str) -> str:
    """A commit on ``branch`` made from main, without leaving main: a version that continues nothing else."""
    git(repo, "switch", "--quiet", "-C", branch, "main")
    sha = commit(repo, text)
    git(repo, "switch", "--quiet", "main")
    return sha


def reachable(mirror: Path, sha: str) -> bool:
    """Whether any ref of the mirror reaches the version: what git's housekeeping will never remove."""
    out = subprocess.run(["git", "--git-dir", str(mirror), "for-each-ref", "--contains", sha, "--format=%(refname)"],
                         env=ENV, capture_output=True, text=True)
    return out.returncode == 0 and bool(out.stdout.strip())


def mirror_of(data_root: Path, repo: Path) -> Path:
    return gitmirror.mirror_root_for(data_root) / gitmirror.mirror_name((repo / ".git").resolve())


def sync(repo: Path, mirror: Path, now: float, **more: Any) -> gitmirror.Turn:
    return gitmirror.sync((repo / ".git").resolve(), mirror, now=now, **more)


def fresh(repo: Path, mirror: Path, sha: str, now: float) -> tuple[bool, str]:
    return gitmirror.fresh(mirror, sha, (repo / ".git").resolve(), now=now)


def restore(row: dict[str, Any]) -> list[subprocess.CompletedProcess[str]]:
    """Run the lines that bring a kept version back, as printed; a line that fails stops the rest."""
    done = []
    for line in row["restore"].splitlines():
        done.append(subprocess.run(shlex.split(line), env=ENV, capture_output=True, text=True))
        if done[-1].returncode != 0:
            break
    return done


def restored_branches(repo: Path) -> list[str]:
    return [b for b in git(repo, "branch", "--format=%(refname:short)").splitlines() if b.startswith("restored/")]


def _hooked(at: str, then) -> Any:  # noqa: ANN001
    """Real git, with ``then()`` called once just before the first call whose arguments hold ``at``."""
    done: list[int] = []

    def run(argv: list[str], **kwargs: Any):  # noqa: ANN202
        if at in argv and not done:
            done.append(1)
            then()
        return subprocess.run(argv, **kwargs)
    return run


def _snapshot(folder: Path) -> dict[str, tuple[int, int]]:
    seen = {}
    for base, _dirs, files in os.walk(folder):
        for name in files:
            p = Path(base) / name
            st = p.stat()
            seen[str(p.relative_to(folder))] = (st.st_size, st.st_mtime_ns)
    return seen


def _connect(data_root: Path, *folders: tuple[str, Path]) -> None:
    from backend.csvio import append_row
    for project, folder in folders:
        append_row(data_root / "integrations.csv", ("project", "path"), {"project": project, "path": str(folder)})


# ---------------------------------------------------------------------------
# What a turn copies and keeps
# ---------------------------------------------------------------------------

def test_every_branch_is_in_the_mirror_after_a_turn_unfinished_ones_and_other_folders_too(repo: Path, mirror: Path, tmp_path: Path) -> None:
    git(repo, "switch", "--quiet", "-c", "batch/unfinished")
    unfinished = commit(repo, "half a thought")
    git(repo, "branch", "del/done-long-ago", "main")
    git(repo, "branch", "coord/train1", "main")
    # A second work folder of the same repository, with a commit of its own.
    other = tmp_path / "second-folder"
    git(repo, "worktree", "add", "--quiet", "-b", "feat/elsewhere", str(other), "main")
    elsewhere = commit(other, "made in the other folder")

    turn = sync(repo, mirror, T0)

    assert turn.error == "" and turn.branches == 5
    got = heads(mirror)
    assert set(got) == {"main", "batch/unfinished", "del/done-long-ago", "coord/train1", "feat/elsewhere"}
    assert got["batch/unfinished"] == unfinished and got["feat/elsewhere"] == elsewhere
    assert kept_refs(mirror) == {}
    # Nothing of the turn's own snapshot is left behind.
    assert gitmirror._refs(mirror, gitmirror.INCOMING, run=subprocess.run) == {}
    # A commit made after a turn is there after the next one.
    later = commit(repo, "one more")
    sync(repo, mirror, T0 + 900)
    assert heads(mirror)["batch/unfinished"] == later


def test_a_deleted_branch_is_kept_under_its_name_and_comes_back_as_a_new_branch(repo: Path, mirror: Path) -> None:
    lost = side(repo, "batch/lost", "work that will be deleted")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", "batch/lost")

    turn = sync(repo, mirror, T0 + 900)

    [(name, sha)] = kept_refs(mirror).items()
    assert sha == lost and name.endswith("/batch/lost") and turn.kept == [f"refs/kept/{name}"]
    assert "batch/lost" not in heads(mirror)
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=T0 + 900)
    assert row["branch"] == "batch/lost" and row["sha"] == lost and row["days_left"] == 30 and row["alive_as"] == []
    # The two lines, as printed: a new branch, named after the old one and the moment it was kept.
    assert [d.returncode for d in restore(row)] == [0, 0] and len(row["restore"].splitlines()) == 2
    [restored] = restored_branches(repo)
    assert re.fullmatch(r"restored/batch/lost-\d{8}-\d{6}", restored) and git(repo, "rev-parse", restored) == lost


def _make_dir_link(link: Path, target: Path) -> None:
    """Create a directory link: symlink on POSIX, unprivileged NTFS junction on Windows."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def _remove_dir_link(link: Path) -> None:
    """Remove a directory link without touching its target (rmdir for Windows junctions, unlink for POSIX symlinks)."""
    if os.name == "nt":
        link.rmdir()
    else:
        link.unlink()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX lines: run through sh -c (PowerShell quoting is tested cross-platform right below)")
def test_the_lines_that_bring_a_version_back_reach_git_as_written_whatever_the_names_hold(tmp_path: Path, mirror: Path) -> None:
    repo = make_repo(tmp_path / "south $Dock it's")
    lost = side(repo, "batch/$Dock", "under a name a shell would rewrite")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", "batch/$Dock")
    sync(repo, mirror, T0 + 900)
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=T0 + 900)

    # Through a real shell, with the variable set to something else.
    for line in row["restore"].splitlines():
        done = subprocess.run(["sh", "-c", line], env={**ENV, "Dock": "FERRY"}, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr

    [restored] = restored_branches(repo)
    assert restored.startswith("restored/batch/$Dock-") and git(repo, "rev-parse", restored) == lost


def test_the_commands_that_bring_a_version_back_are_given_as_arguments_exact_for_any_shell(tmp_path: Path, mirror: Path) -> None:
    repo = make_repo(tmp_path / "Harbour %Dock% $Dock")
    lost = side(repo, "batch/%Dock%-$Dock", "under a name two shells would rewrite")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", "batch/%Dock%-$Dock")
    sync(repo, mirror, T0 + 900)
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=T0 + 900)

    # Run as they are, no shell between: the variable is set, and nothing reads it.
    for argv in row["restore_argv"]:
        done = subprocess.run(argv, env={**ENV, "Dock": "FERRY"}, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
    [restored] = restored_branches(repo)
    assert restored.startswith("restored/batch/%Dock%-$Dock-") and git(repo, "rev-parse", restored) == lost
    assert row["restore_shell"] == ("powershell" if sys.platform == "win32" else "sh")
    # The line for Windows is PowerShell's: every argument in single quotes, where neither $Dock nor
    # %Dock% is expanded; a single quote inside is doubled.
    argv = [["git", "-C", "C:\\Work\\Harbour %Dock% it's", "fetch", "--no-tags", "D:\\copies\\a $Dock.git", "refs/kept/x/batch/%Dock%"],
            ["git", "-C", "C:\\Work\\Harbour %Dock% it's", "branch", "--no-track", "restored/batch/$Dock-20261217-104000", "0" * 40]]
    line, shell = gitmirror.restore_command(argv, windows=True)
    assert shell == "powershell" and line.splitlines() == [
        "git '-C' 'C:\\Work\\Harbour %Dock% it''s' 'fetch' '--no-tags' 'D:\\copies\\a $Dock.git' 'refs/kept/x/batch/%Dock%'",
        "git '-C' 'C:\\Work\\Harbour %Dock% it''s' 'branch' '--no-track' 'restored/batch/$Dock-20261217-104000' '" + "0" * 40 + "'",
    ]
    assert '"' not in line                              # no double quotes anywhere: nothing PowerShell would expand
    # PowerShell reads the four typographic single quotes as it reads the plain one: each is doubled.
    curly = [["git", "-C", "C:\\Fictional pier\\Ferry\u2019s $Dock %Dock%", "branch", "--no-track",
              "restored/batch/Ferry\u2019s-\u2018$Dock\u201a-\u201b%Dock%-20261217-104000", "0" * 40]]
    assert gitmirror.restore_command(curly, windows=True)[0] == (
        "git '-C' 'C:\\Fictional pier\\Ferry\u2019\u2019s $Dock %Dock%' 'branch' '--no-track' "
        "'restored/batch/Ferry\u2019\u2019s-\u2018\u2018$Dock\u201a\u201a-\u201b\u201b%Dock%-20261217-104000' '" + "0" * 40 + "'")
    # Every argument, read back by PowerShell's rule (a doubled quote of any kind is one), is the argument given.
    quotes = "'\u2018\u2019\u201a\u201b"
    for given, written in zip(curly[0][1:], re.findall(r"'((?:[^" + quotes + r"]|[" + quotes + r"]{2})*)'",
                                                         gitmirror.restore_command(curly, windows=True)[0]), strict=True):
        assert re.sub(r"([" + quotes + r"])\1", r"\1", written) == given
    assert gitmirror.restore_argv(Path("/demo/w/.git"), Path("/demo/m.git"), "refs/kept/20261217-104000.1/b\u2019x", "0" * 40)[1][5] \
        == "restored/b\u2019x-20261217-104000"             # the argument lists carry the characters as they are
    assert gitmirror.restore_command(argv, windows=False)[1] == "sh"


@pytest.mark.parametrize("live_is", ["a sibling of the kept version", "an ancestor of the kept version"])
def test_bringing_a_version_back_never_moves_a_living_branch_of_the_same_name(repo: Path, mirror: Path, live_is: str) -> None:
    kept_sha = side(repo, "topic", "the version that will be kept")
    sync(repo, mirror, T0)
    git(repo, "branch", "-f", "topic", "main")
    # A sibling: another line of work under the same name. An ancestor: the branch rolled back to the
    # commit the kept version grew from — a plain fetch into `topic` would fast-forward it without a word.
    live = side(repo, "topic", "another line of work") if live_is.startswith("a sibling") else git(repo, "rev-parse", "main")
    sync(repo, mirror, T0 + 900)
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=T0 + 900)
    assert row["sha"] == kept_sha

    before = {b: git(repo, "rev-parse", b) for b in git(repo, "branch", "--format=%(refname:short)").splitlines()}

    done = restore(row)

    assert [d.returncode for d in done] == [0, 0], done[-1].stderr
    assert git(repo, "rev-parse", "topic") == live
    [restored] = restored_branches(repo)
    assert git(repo, "rev-parse", restored) == kept_sha
    after = {b: git(repo, "rev-parse", b) for b in git(repo, "branch", "--format=%(refname:short)").splitlines()}
    assert after == {**before, restored: kept_sha}                  # one new branch; every other where it was
    # The new name taken — here by a branch rolled back to an ancestor, the case a plain fetch would
    # fast-forward: git refuses, and nothing moves.
    git(repo, "branch", "-f", restored, "main")
    again = restore(row)
    assert again[-1].returncode != 0 and "already exists" in again[-1].stderr
    assert git(repo, "rev-parse", restored) == git(repo, "rev-parse", "main") and git(repo, "rev-parse", "topic") == live


def test_a_rename_keeps_the_old_name_too_and_says_where_the_version_lives(repo: Path, mirror: Path) -> None:
    git(repo, "branch", "batch/merged", "main")
    sha = git(repo, "rev-parse", "main")
    sync(repo, mirror, T0)
    git(repo, "branch", "-m", "batch/merged", "del/batch/merged")

    sync(repo, mirror, T0 + 900)

    assert heads(mirror)["del/batch/merged"] == sha and "batch/merged" not in heads(mirror)
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=T0 + 900)
    assert row["branch"] == "batch/merged" and row["sha"] == sha
    assert row["alive_as"] == ["del/batch/merged", "main"]


def test_a_rebuilt_branch_keeps_its_old_version_and_a_branch_that_only_grew_keeps_nothing(repo: Path, mirror: Path) -> None:
    old = side(repo, "batch/rebuilt", "the first try")
    git(repo, "branch", "batch/grows", "main")
    sync(repo, mirror, T0)
    # One branch is cut again from main; the other gets a commit on top.
    git(repo, "branch", "-f", "batch/rebuilt", "main")
    git(repo, "switch", "--quiet", "batch/grows")
    grown = commit(repo, "the next step")

    turn = sync(repo, mirror, T0 + 900)

    assert len(turn.kept) == 1 and turn.kept[0].endswith("/batch/rebuilt")
    assert list(kept_refs(mirror).values()) == [old]
    assert heads(mirror)["batch/grows"] == grown
    # The old version is whole in the mirror, not only named.
    assert subprocess.run(["git", "--git-dir", str(mirror), "cat-file", "-e", f"{old}^{{tree}}"], env=ENV).returncode == 0


@pytest.mark.parametrize(("before", "after"), [("topic", "topic/sub"), ("topic/sub", "topic")])
def test_a_branch_replaced_by_one_whose_name_holds_or_extends_it_is_copied_in_the_same_turn(
        repo: Path, mirror: Path, before: str, after: str) -> None:
    old = side(repo, before, "under the first name")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", before)
    new = side(repo, after, "under the second name")

    turn = sync(repo, mirror, T0 + 900)

    assert turn.error == ""
    assert heads(mirror).get(after) == new and before not in heads(mirror)
    assert list(kept_refs(mirror).values()) == [old]
    # And the turn after it has nothing left to do.
    assert sync(repo, mirror, T0 + 1800).kept == []


# ---------------------------------------------------------------------------
# A turn is a transaction
# ---------------------------------------------------------------------------

def test_a_branch_that_moves_between_the_turns_start_and_its_fetch_loses_no_version(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0)
    made: dict[str, str] = {}

    def move() -> None:           # X and Y grow from the same commit: Y does not continue X
        git(repo, "branch", "-f", "topic", "main")
        made["y"] = side(repo, "topic", "Y")

    turn = sync(repo, mirror, T0 + 900, run=_hooked("fetch", move))

    assert turn.error == "" and heads(mirror)["topic"] == made["y"]
    assert list(kept_refs(mirror).values()) == [x] and reachable(mirror, x)
    sync(repo, mirror, T0 + 1800)
    assert reachable(mirror, x)


def test_a_branch_deleted_and_made_again_before_the_fetch_is_not_deleted_from_the_mirror(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", "topic")
    made: dict[str, str] = {}

    def remake() -> None:
        made["y"] = side(repo, "topic", "Y")

    turn = sync(repo, mirror, T0 + 900, run=_hooked("fetch", remake))

    assert turn.error == "" and heads(mirror)["topic"] == made["y"]
    assert list(kept_refs(mirror).values()) == [x]


def test_two_changes_of_a_branch_within_a_minute_keep_both_old_versions(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0 + 900)
    y = side(repo, "topic", "Y")
    sync(repo, mirror, T0 + 901)
    z = side(repo, "topic", "Z")
    sync(repo, mirror, T0 + 903)

    assert heads(mirror)["topic"] == z
    assert sorted(kept_refs(mirror).values()) == sorted([x, y]) and reachable(mirror, x) and reachable(mirror, y)
    # Even at the very same second a kept name is new, never written over.
    side(repo, "topic", "W")
    sync(repo, mirror, T0 + 903)
    assert sorted(kept_refs(mirror).values()) == sorted([x, y, z]) and len(kept_refs(mirror)) == 3


def test_a_kept_name_is_never_written_over(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    main = git(repo, "rev-parse", "main")
    sync(repo, mirror, T0)
    first = gitmirror.keep_version(mirror, "topic", x, T0 + 5)
    second = gitmirror.keep_version(mirror, "topic", main, T0 + 5)
    assert first != second and kept_refs(mirror)[first[len("refs/kept/"):]] == x
    with pytest.raises(gitmirror.MirrorError):
        gitmirror._transaction(mirror, [f"create {first} {main}"], run=subprocess.run)
    assert kept_refs(mirror)[first[len("refs/kept/"):]] == x


def test_a_second_turn_on_the_same_mirror_leaves_without_a_change_while_the_first_runs(
        repo: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitmirror, "LOCK_WAIT_SECONDS", 0.3)
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0 + 900)
    y = side(repo, "topic", "Y")
    in_fetch, go_on = threading.Event(), threading.Event()
    results: dict[str, gitmirror.Turn] = {}

    def pause() -> None:
        in_fetch.set()
        assert go_on.wait(30)

    first = threading.Thread(target=lambda: results.update(first=sync(repo, mirror, T0 + 901, run=_hooked("fetch", pause))))
    first.start()
    assert in_fetch.wait(30)
    before = (heads(mirror), kept_refs(mirror))
    try:
        second = sync(repo, mirror, T0 + 902)
    finally:
        go_on.set()
        first.join(30)

    assert second.error == "another turn of this mirror is running" and second.kept == []
    assert before == ({"main": heads(mirror)["main"], "topic": x}, {})
    assert results["first"].error == "" and heads(mirror)["topic"] == y and list(kept_refs(mirror).values()) == [x]
    # The record is the first turn's, not rolled back or forward by the one that left.
    state = gitmirror.read_state(mirror)
    assert state["ok_at"] == T0 + 901 and state["tried_at"] == T0 + 901 and "running_at" not in state


def test_the_lock_is_between_processes(repo: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitmirror, "LOCK_WAIT_SECONDS", 0.3)
    sync(repo, mirror, T0)
    lock = gitmirror.lock_path(mirror)
    holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(Path(gitmirror.__file__).resolve().parents[1])!r})
        from backend import file_safety
        with file_safety.acquire_flock({str(lock)!r}):
            print("held", flush=True)
            time.sleep(30)
        """)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        git(repo, "branch", "batch/new", "main")
        turn = sync(repo, mirror, T0 + 900)
    finally:
        holder.kill()
        holder.wait()
    assert turn.error == "another turn of this mirror is running" and "batch/new" not in heads(mirror)
    assert sync(repo, mirror, T0 + 1800).error == "" and "batch/new" in heads(mirror)
    assert file_safety.acquire_flock is gitmirror.acquire_flock      # the repository's one lock, not a second kind


def test_a_turn_cut_between_its_two_transactions_loses_no_version_though_the_repository_moves_on(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0)
    y = side(repo, "topic", "Y")
    calls: list[int] = []

    def cut(argv: list[str], **kwargs: Any):  # noqa: ANN202
        # The turn's second change of refs (the new tips) never happens: as if the process died there.
        if "update-ref" in argv:
            calls.append(1)
            if len(calls) == 2:
                raise OSError(5, "Input/output error")
        return subprocess.run(argv, **kwargs)

    first = sync(repo, mirror, T0 + 900, run=cut)
    assert first.error and "topic" not in heads(mirror) and list(kept_refs(mirror).values()) == [x]
    assert gitmirror._refs(mirror, gitmirror.INCOMING, run=subprocess.run)["topic"] == y      # the snapshot stays
    # Before the next turn the repository moves again: Y is on no branch there any more.
    z = side(repo, "topic", "Z")

    turn = sync(repo, mirror, T0 + 1800)

    assert turn.error == "" and heads(mirror)["topic"] == z
    assert sorted(kept_refs(mirror).values()) == sorted([x, y])
    assert all(reachable(mirror, sha) for sha in (x, y, z))
    assert gitmirror._refs(mirror, gitmirror.INCOMING, run=subprocess.run) == {}


def test_a_turn_killed_before_its_success_is_on_record_keeps_its_snapshot_for_the_next(repo: Path, mirror: Path) -> None:
    sync(repo, mirror, T0)
    y = side(repo, "topic", "Y")
    script = textwrap.dedent(f"""
        import os, subprocess, sys
        sys.path.insert(0, {str(Path(gitmirror.__file__).resolve().parents[1])!r})
        from pathlib import Path
        from backend import gitmirror
        def run(argv, **kwargs):
            out = subprocess.run(argv, **kwargs)
            if "fetch" in argv:
                os._exit(78)
            return out
        gitmirror.sync(Path({str((repo / '.git').resolve())!r}), Path({str(mirror)!r}), now={T0 + 900!r}, run=run)
        """)
    assert subprocess.run([sys.executable, "-c", script], env=ENV, capture_output=True).returncode == 78
    git(repo, "branch", "-D", "topic")                 # gone from the repository before the next turn

    turn = sync(repo, mirror, T0 + 1800)

    assert turn.error == "" and "topic" not in heads(mirror)
    assert y in kept_refs(mirror).values() and reachable(mirror, y)


def test_a_version_fetched_again_gets_its_full_days_though_an_old_kept_name_of_it_is_about_to_run_out(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0)
    y = side(repo, "topic", "Y")
    sync(repo, mirror, T0 + 900)                       # X is set aside here
    for now in (T0 + 1800, T0 + 2700, T0 + 30 * DAY + 901):
        assert sync(repo, mirror, now).dropped == []
    assert list(kept_refs(mirror).values()) == [x]     # the old name, at the end of its days
    # The branch goes back to X; the turn that fetches it is killed right after its fetch.
    git(repo, "branch", "-f", "topic", x)
    script = textwrap.dedent(f"""
        import os, subprocess, sys
        sys.path.insert(0, {str(Path(gitmirror.__file__).resolve().parents[1])!r})
        from pathlib import Path
        from backend import gitmirror
        def run(argv, **kwargs):
            out = subprocess.run(argv, **kwargs)
            if "fetch" in argv:
                os._exit(78)
            return out
        gitmirror.sync(Path({str((repo / '.git').resolve())!r}), Path({str(mirror)!r}), now={T0 + 30 * DAY + 1800!r}, run=run)
        """)
    assert subprocess.run([sys.executable, "-c", script], env=ENV, capture_output=True).returncode == 78
    assert gitmirror._refs(mirror, gitmirror.INCOMING, run=subprocess.run)["topic"] == x
    git(repo, "branch", "-f", "topic", y)              # and away again, before the next turn

    turn = sync(repo, mirror, T0 + 30 * DAY + 2700)

    # The old name ran out in this very turn — and X has a new one, with its thirty days ahead.
    assert turn.error == "" and len(turn.dropped) == 1 and heads(mirror)["topic"] == y
    [(name, sha)] = kept_refs(mirror).items()
    assert sha == x and gitmirror._kept_time(name.split("/", 1)[0]) == T0 + 30 * DAY + 2700
    assert reachable(mirror, x) and fresh(repo, mirror, x, T0 + 30 * DAY + 2701)[0] is True
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=T0 + 30 * DAY + 2701)
    assert row["days_left"] == 30
    for now in (T0 + 30 * DAY + 3600, T0 + 31 * DAY, T0 + 31 * DAY + 900):
        assert sync(repo, mirror, now).dropped == [] and reachable(mirror, x)


# ---------------------------------------------------------------------------
# Thirty days
# ---------------------------------------------------------------------------

def test_a_kept_version_stays_thirty_days_to_the_second_and_goes_only_when_two_turns_saw_it_past(repo: Path, mirror: Path) -> None:
    git(repo, "branch", "batch/gone", "main")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", "batch/gone")
    at = T0 + 959                                   # the last second of a minute
    sync(repo, mirror, at)
    assert len(kept_refs(mirror)) == 1

    # The minute's first second, thirty days on, is 59 seconds short: it stays, turn after turn.
    for now in (at + 30 * DAY - 59, at + 30 * DAY - 1, at + 30 * DAY):
        assert sync(repo, mirror, now).dropped == [] and len(kept_refs(mirror)) == 1
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=at + 29 * DAY)
    assert row["days_left"] == 1
    # Past the thirty days: the first turn to see it only notes the time; the one after removes it.
    assert sync(repo, mirror, at + 30 * DAY + 60).dropped == [] and len(kept_refs(mirror)) == 1
    turn = sync(repo, mirror, at + 30 * DAY + 960)
    assert len(turn.dropped) == 1 and kept_refs(mirror) == {}


def test_a_version_set_aside_while_the_clock_was_behind_is_dated_by_the_latest_clock_on_record(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0)
    git(repo, "branch", "-f", "topic", "main")
    side(repo, "topic", "Y, which does not continue X")

    behind = sync(repo, mirror, T0 - 31 * DAY)       # the clock says a month ago

    assert "the clock is behind" in behind.error and behind.dropped == []
    [(name, sha)] = kept_refs(mirror).items()
    assert sha == x and gitmirror._kept_time(name.split("/", 1)[0]) == T0
    # The clock is right again: the version is fifteen minutes old, not thirty-one days.
    for now in (T0 + 900, T0 + 1800, T0 + 2700):
        turn = sync(repo, mirror, now)
        assert turn.error == "" and turn.dropped == [] and list(kept_refs(mirror).values()) == [x]
    assert reachable(mirror, x)
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=T0 + 2700)
    assert row["days_left"] == 30


def test_a_turn_that_sees_the_clock_behind_removes_nothing(repo: Path, mirror: Path) -> None:
    git(repo, "branch", "batch/gone", "main")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", "batch/gone")
    for now in (T0 + 900, T0 + 31 * DAY, T0 + 31 * DAY + 900):
        sync(repo, mirror, now)                      # set aside, and seen past its days by one good turn
    assert len(kept_refs(mirror)) == 1

    turn = sync(repo, mirror, T0 + 31 * DAY + 60)    # earlier than the turn before it

    assert "the clock is behind" in turn.error and turn.dropped == [] and len(kept_refs(mirror)) == 1
    # The same moment on a clock that has not gone back is where it goes.
    assert len(sync(repo, mirror, T0 + 31 * DAY + 1800).dropped) == 1


def test_a_kept_version_goes_only_after_two_good_turns_that_started_after_it_was_set_aside(repo: Path, mirror: Path) -> None:
    git(repo, "branch", "batch/gone", "main")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", "batch/gone")
    sync(repo, mirror, T0 + 900)
    assert gitmirror.read_state(mirror)["kept_turns"] == {next(iter(kept_refs(mirror))).split("/", 1)[0]: 0}
    # The server was off for forty days. The first turns back are past the days — and too few.
    late = T0 + 40 * DAY
    assert sync(repo, mirror, late).dropped == []                  # one good turn after it; the last good one was before its days
    assert sync(repo, mirror, late + 900).dropped == []            # two now, counted at this turn's end
    assert len(sync(repo, mirror, late + 1800).dropped) == 1
    # A record of the counts that is lost starts them again: nothing goes on a guess.
    git(repo, "branch", "batch/gone2", "main")
    sync(repo, mirror, late + 2700)
    git(repo, "branch", "-D", "batch/gone2")
    sync(repo, mirror, late + 3600)
    for now in (late + 40 * DAY, late + 40 * DAY + 900, late + 40 * DAY + 1800):
        state = gitmirror.read_state(mirror)
        state.pop("kept_turns")
        gitmirror.atomic_write_json(mirror / gitmirror.STATE_FILE, state)
        assert sync(repo, mirror, now).dropped == [] and len(kept_refs(mirror)) == 1


def test_one_turn_on_a_clock_that_jumped_ahead_removes_nothing(repo: Path, mirror: Path) -> None:
    git(repo, "branch", "batch/gone", "main")
    sync(repo, mirror, T0)
    git(repo, "branch", "-D", "batch/gone")
    sync(repo, mirror, T0 + 900)

    turn = sync(repo, mirror, T0 + 400 * DAY)       # a wrong date, for one turn

    assert turn.dropped == [] and len(kept_refs(mirror)) == 1


# ---------------------------------------------------------------------------
# The working repository is only read
# ---------------------------------------------------------------------------

def test_a_turn_writes_nothing_into_the_working_repository_and_takes_none_of_its_locks(repo: Path, mirror: Path) -> None:
    git(repo, "branch", "batch/a", "main")
    git(repo, "pack-refs", "--all")
    # Another process holds the index and the packed refs: a turn that wanted either would fail.
    (repo / ".git" / "index.lock").write_text("", encoding="utf-8")
    (repo / ".git" / "packed-refs.lock").write_text("", encoding="utf-8")
    before = _snapshot(repo / ".git")

    turn = sync(repo, mirror, T0)

    assert turn.error == "" and set(heads(mirror)) == {"main", "batch/a"}
    assert _snapshot(repo / ".git") == before
    assert not gitmirror._inside(mirror, repo)


@pytest.mark.skipif(sys.platform == "win32", reason="read-only by permissions (POSIX mode bits)")
def test_a_turn_works_on_a_repository_it_cannot_write_to(repo: Path, mirror: Path) -> None:
    git(repo, "branch", "batch/a", "main")
    locked = [repo / ".git", *[p for p in (repo / ".git").rglob("*") if p.is_dir()]]
    for folder in locked:
        folder.chmod(0o555)
    try:
        turn = sync(repo, mirror, T0)
    finally:
        for folder in locked:
            folder.chmod(0o755)
    assert turn.error == "" and set(heads(mirror)) == {"main", "batch/a"}


def test_commits_made_while_the_mirror_turns_do_not_fail(repo: Path, mirror: Path) -> None:
    failed: list[str] = []
    stop = threading.Event()

    def work() -> None:
        n = 0
        while not stop.is_set():
            try:
                commit(repo, f"step {n}")
            except subprocess.CalledProcessError as exc:
                failed.append(exc.stderr)
                return
            n += 1

    worker = threading.Thread(target=work)
    worker.start()
    try:
        turns = [sync(repo, mirror, T0 + i) for i in range(6)]
    finally:
        stop.set()
        worker.join(30)
    assert failed == []
    assert [t.error for t in turns] == [""] * 6
    # What was committed by the end is in the mirror after one more turn.
    sync(repo, mirror, T0 + 60)
    assert heads(mirror)["main"] == git(repo, "rev-parse", "main")


def test_a_mirror_that_would_stand_in_the_repository_or_the_data_root_is_refused_before_any_write(repo: Path, tmp_path: Path) -> None:
    before = _snapshot(repo / ".git")
    source = (repo / ".git").resolve()
    # The repository's own git folder named as the mirror: not a file is written there, state included.
    for place in (source, source / "mirror.git", repo / "mirrors" / "demo.git", repo):
        turn = gitmirror.sync(source, place, now=T0)
        assert "inside the repository" in turn.error, place
    assert _snapshot(repo / ".git") == before
    assert not (repo / "mirrors").exists() and not (source / gitmirror.STATE_FILE).exists()
    assert git(repo, "status", "--porcelain", "--ignored") == ""
    # Among the records of the data folder: refused, nothing made. In the copies' own subfolder of it: the place.
    data_root = tmp_path / "data"
    data_root.mkdir()
    for among in (data_root / "mirrors" / "demo.git", data_root / "demo.git", data_root / "projects" / "git-backup" / "demo.git"):
        in_data = gitmirror.sync(source, among, now=T0, data_root=data_root)
        assert "among the records of the data folder" in in_data.error, among
    assert list(data_root.iterdir()) == []
    inside = gitmirror.sync(source, data_root / gitmirror.FOLDER / "demo.git", now=T0, data_root=data_root)
    assert inside.error == "" and [p.name for p in data_root.iterdir()] == [gitmirror.FOLDER]
    # A folder the operator chose outside the data folder is allowed as it always was.
    assert gitmirror.sync(source, tmp_path / "other-disk" / "demo.git", now=T0, data_root=data_root).error == ""


def test_the_mirror_has_no_remote(repo: Path, mirror: Path) -> None:
    sync(repo, mirror, T0)
    assert subprocess.run(["git", "--git-dir", str(mirror), "remote"], env=ENV, capture_output=True, text=True).stdout == ""
    config = (mirror / "config").read_text(encoding="utf-8")
    assert "[remote" not in config and "url" not in config


def test_packing_the_mirror_leaves_a_kept_version_whole_and_the_working_repository_alone(repo: Path, mirror: Path) -> None:
    lost = side(repo, "batch/lost", "only the mirror will have this")
    sync(repo, mirror, T0)
    # Packed after its first copy, and that is on record.
    assert gitmirror.read_state(mirror)["gc_at"] == T0
    git(repo, "branch", "-D", "batch/lost")
    before = _snapshot(repo / ".git")
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any):  # noqa: ANN202
        calls.append(argv)
        return subprocess.run(argv, **kwargs)

    # The same day: no second packing. A day later: one more, in the mirror only.
    sync(repo, mirror, T0 + 3600, run=run)
    assert not any("gc" in c for c in calls)
    sync(repo, mirror, T0 + DAY + 60, run=run)
    packed = [c for c in calls if "gc" in c]
    assert len(packed) == 1 and str(mirror) in packed[0] and str(repo) not in " ".join(packed[0])
    assert not any(verb in c for c in calls for verb in ("prune", "repack", "pack-refs"))
    assert _snapshot(repo / ".git") == before
    # The hardest packing git has, by hand: everything no ref reaches goes now. The kept version stays, whole.
    subprocess.run(["git", "--git-dir", str(mirror), "gc", "--quiet", "--prune=now", "--aggressive"], env=ENV, check=True)
    [row] = gitmirror.kept((repo / ".git").resolve(), mirror, now=T0 + DAY + 120)
    assert row["sha"] == lost
    assert subprocess.run(["git", "--git-dir", str(mirror), "cat-file", "-e", f"{lost}^{{tree}}"], env=ENV).returncode == 0
    assert [d.returncode for d in restore(row)] == [0, 0]
    [restored] = restored_branches(repo)
    assert git(repo, "rev-parse", restored) == lost and git(repo, "show", f"{restored}:note.txt") == "only the mirror will have this"


# ---------------------------------------------------------------------------
# fresh: the answer a deletion will stand on. Every doubt is a no.
# ---------------------------------------------------------------------------

def test_fresh_says_yes_only_when_the_version_is_there_and_the_mirror_is_known_to_be_current(repo: Path, mirror: Path, tmp_path: Path) -> None:
    git(repo, "branch", "del/batch/done", "main")
    sha = git(repo, "rev-parse", "main")
    assert fresh(repo, mirror, sha, T0) == (False, "there is no mirror")
    sync(repo, mirror, T0)

    ok, where = fresh(repo, mirror, sha, T0 + 600)
    assert ok and where.startswith("refs/heads/")
    # Exactly an hour is still current; a minute more is not.
    assert fresh(repo, mirror, sha, T0 + 3600)[0] is True
    late = fresh(repo, mirror, sha, T0 + 3660)
    assert late[0] is False and "61 min ago" in late[1]
    # A clock that went back: unknown, so no.
    assert fresh(repo, mirror, sha, T0 - 5) == (False, "the mirror's last turn is in the future: the clock moved")
    # A version made after the last turn is not there yet.
    newer = commit(repo, "after the turn")
    assert fresh(repo, mirror, newer, T0 + 60) == (False, "the version is not in the mirror")
    # A version only a kept ref reaches counts as there.
    only_kept = side(repo, "batch/tmp", "kept aside")
    sync(repo, mirror, T0 + 120)
    git(repo, "branch", "-D", "batch/tmp")
    sync(repo, mirror, T0 + 180)
    ok, where = fresh(repo, mirror, only_kept, T0 + 200)
    assert ok and where.startswith("refs/kept/")
    # Another repository asking about this mirror: no, whatever the mirror holds.
    other = make_repo(tmp_path / "other")
    assert fresh(other, mirror, sha, T0 + 200) == (False, "the mirror is not this repository's")
    # A last turn that failed, or no record of a turn at all: no.
    state = mirror / gitmirror.STATE_FILE
    kept_text = state.read_text(encoding="utf-8")
    state.write_text(kept_text.replace('"error": ""', '"error": "git fetch failed"'), encoding="utf-8")
    assert fresh(repo, mirror, sha, T0 + 200) == (False, "the mirror's last turn failed: git fetch failed")
    # A record later than now, with nothing else wrong: the clock went back since, so no.
    import json
    record = json.loads(kept_text)
    state.write_text(json.dumps({**record, "clock_max": T0 + 5000}), encoding="utf-8")
    assert fresh(repo, mirror, sha, T0 + 200) == (False, "the mirror's last turn is in the future: the clock moved")
    state.write_text("not json", encoding="utf-8")
    assert fresh(repo, mirror, sha, T0 + 200)[0] is False
    state.write_text(kept_text.replace('"ok_at"', '"was_ok_at"'), encoding="utf-8")
    assert fresh(repo, mirror, sha, T0 + 200) == (False, "the mirror has no record of a good turn")


def test_fresh_never_answers_from_the_middle_of_a_turn(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0)
    y = side(repo, "topic", "Y")
    assert fresh(repo, mirror, y, T0 + 600) == (False, "the version is not in the mirror")
    # Inside fresh — its state already read — another process makes a turn and dies right after the
    # new tips are set, before any success is on record.
    script = textwrap.dedent(f"""
        import os, subprocess, sys
        sys.path.insert(0, {str(Path(gitmirror.__file__).resolve().parents[1])!r})
        from pathlib import Path
        from backend import gitmirror
        gitmirror.LOCK_WAIT_SECONDS = 0.3
        seen = []
        def run(argv, **kwargs):
            out = subprocess.run(argv, **kwargs)
            if "update-ref" in argv and "create refs/heads/topic" in kwargs.get("input", ""):
                os._exit(78)
            return out
        turn = gitmirror.sync(Path({str((repo / '.git').resolve())!r}), Path({str(mirror)!r}), now={T0 + 900!r}, run=run)
        print(turn.error)
        """)
    children: list[subprocess.CompletedProcess[str]] = []

    def run(argv: list[str], **kwargs: Any):  # noqa: ANN202
        if "cat-file" in argv and not children:
            children.append(subprocess.run([sys.executable, "-c", script], env=ENV, capture_output=True, text=True))
        return subprocess.run(argv, **kwargs)

    answer = gitmirror.fresh(mirror, y, (repo / ".git").resolve(), now=T0 + 900, run=run)

    # The turn could not start while fresh was looking: it left, and the mirror is as it was.
    assert children[0].returncode == 0 and children[0].stdout.strip() == "another turn of this mirror is running"
    assert answer == (False, "the version is not in the mirror") and heads(mirror)["topic"] == x
    # And the other way round: while a turn holds the mirror, fresh does not wait and says no.
    lock = gitmirror.lock_path(mirror)
    with file_safety.acquire_flock(lock):
        started = time.monotonic()
        assert fresh(repo, mirror, x, T0 + 900) == (False, "a turn of the mirror is running")
        assert time.monotonic() - started < 2
    fresh_free = fresh(repo, mirror, x, T0 + 900)
    assert fresh_free[0] is True
    # A caller that holds the lock itself asks without taking it again, gets the same answer for every
    # state, and no turn can come in while it holds on.
    assert lock == mirror.parent / (mirror.name + ".lock")
    with file_safety.acquire_flock(lock):
        assert gitmirror.fresh_locked(mirror, x, (repo / ".git").resolve(), now=T0 + 900) == fresh_free
        assert gitmirror.fresh_locked(mirror, y, (repo / ".git").resolve(), now=T0 + 900) == (False, "the version is not in the mirror")
        assert gitmirror.fresh_locked(mirror, x, (repo / ".git").resolve(), now=T0 + 9000)[0] is False
        assert sync(repo, mirror, T0 + 901).error == "another turn of this mirror is running" and heads(mirror)["topic"] == x
    assert gitmirror.fresh_locked(mirror.with_name("no-such.git"), x, (repo / ".git").resolve(), now=T0) == (False, gitmirror.NO_MIRROR)


def test_a_turn_killed_after_its_fetch_leaves_the_mirror_not_known_to_be_current(repo: Path, mirror: Path) -> None:
    x = side(repo, "topic", "X")
    sync(repo, mirror, T0)
    assert fresh(repo, mirror, x, T0 + 60)[0] is True
    y = commit(repo, "on main, after the good turn")
    # A separate process makes the next turn and dies the moment its fetch has returned.
    script = textwrap.dedent(f"""
        import os, subprocess, sys
        sys.path.insert(0, {str(Path(gitmirror.__file__).resolve().parents[1])!r})
        from pathlib import Path
        from backend import gitmirror
        def run(argv, **kwargs):
            out = subprocess.run(argv, **kwargs)
            if "fetch" in argv:
                os._exit(78)
            return out
        gitmirror.sync(Path({str((repo / '.git').resolve())!r}), Path({str(mirror)!r}), now={T0 + 900!r}, run=run)
        """)
    died = subprocess.run([sys.executable, "-c", script], env=ENV, capture_output=True, text=True)
    assert died.returncode == 78, died.stderr

    # The old record of a good turn is still there — and it is not believed, for any version.
    assert gitmirror.read_state(mirror)["ok_at"] == T0
    for sha in (x, y):
        assert fresh(repo, mirror, sha, T0 + 901) == (False, "a turn of the mirror did not finish")
    # Nothing is damaged, and the next turn finishes the work.
    assert subprocess.run(["git", "--git-dir", str(mirror), "fsck", "--no-dangling"], env=ENV, capture_output=True).returncode == 0
    assert sync(repo, mirror, T0 + 1800).error == ""
    assert heads(mirror)["main"] == y and fresh(repo, mirror, y, T0 + 1801)[0] is True


def _fetch_fails(argv: list[str], **kwargs: Any):  # noqa: ANN202
    if "fetch" in argv:
        return subprocess.CompletedProcess(argv, 128, "", "fatal: could not read from the repository")
    return subprocess.run(argv, **kwargs)


def test_a_failed_fetch_is_not_current_even_when_its_failure_cannot_be_recorded(
        repo: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = git(repo, "rev-parse", "main")
    sync(repo, mirror, T0)
    real = gitmirror.atomic_write_json
    writes: list[int] = []

    def only_the_first(path: Any, obj: Any, **kwargs: Any) -> None:
        writes.append(1)
        if len(writes) > 1:                      # "running" is written; the turn's end cannot be
            raise OSError(28, "No space left on device")
        real(path, obj, **kwargs)

    monkeypatch.setattr(gitmirror, "atomic_write_json", only_the_first)
    turn = sync(repo, mirror, T0 + 900, run=_fetch_fails)
    monkeypatch.setattr(gitmirror, "atomic_write_json", real)

    assert "fetch" in turn.error
    assert fresh(repo, mirror, sha, T0 + 901) == (False, "a turn of the mirror did not finish")


def test_a_turn_that_cannot_say_it_started_does_not_start(repo: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = git(repo, "rev-parse", "main")
    sync(repo, mirror, T0)
    git(repo, "branch", "batch/new", "main")
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any):  # noqa: ANN202
        calls.append(argv)
        return subprocess.run(argv, **kwargs)

    def refuse(*_a: Any, **_k: Any) -> None:
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(gitmirror, "atomic_write_json", refuse)
    turn = sync(repo, mirror, T0 + 900, run=run)

    assert "the turn did not start" in turn.error
    assert not any(verb in c for c in calls for verb in ("fetch", "update-ref")) and "batch/new" not in heads(mirror)
    # What was true before stays true: the last good turn is 15 minutes old, and that is what fresh reads.
    assert fresh(repo, mirror, sha, T0 + 901)[0] is True


def test_a_failed_turn_does_not_make_an_old_good_one_look_new(repo: Path, mirror: Path) -> None:
    sha = git(repo, "rev-parse", "main")
    sync(repo, mirror, T0)
    git(repo, "branch", "batch/new", "main")

    turn = sync(repo, mirror, T0 + 900, run=_fetch_fails)

    assert "fetch" in turn.error
    state = gitmirror.read_state(mirror)
    assert state["ok_at"] == T0 and state["tried_at"] == T0 + 900 and "running_at" not in state
    assert fresh(repo, mirror, sha, T0 + 1000) == (False, "the mirror's last turn failed: " + turn.error)
    assert "batch/new" not in heads(mirror)


def test_a_clock_that_went_back_is_remembered_across_a_later_turn(repo: Path, mirror: Path) -> None:
    sha = git(repo, "rev-parse", "main")
    sync(repo, mirror, T0 + 900)
    git(repo, "branch", "batch/new", "main")

    # The clock is now 800 seconds earlier. The copy is still made — and does not count as current.
    turn = sync(repo, mirror, T0 + 100)

    assert "the clock is behind" in turn.error and "batch/new" in heads(mirror)
    state = gitmirror.read_state(mirror)
    assert state["ok_at"] == T0 + 900 and state["clock_max"] == T0 + 900
    for now in (T0 + 100, T0 + 200, T0 + 899):
        assert fresh(repo, mirror, sha, now)[0] is False
    # Once the clock has passed the latest moment on record, a turn counts again.
    assert sync(repo, mirror, T0 + 1000).error == ""
    assert fresh(repo, mirror, sha, T0 + 1001)[0] is True


# ---------------------------------------------------------------------------
# A mirror is one repository's
# ---------------------------------------------------------------------------

def test_another_repositorys_branches_never_go_into_a_mirror(tmp_path: Path, mirror: Path) -> None:
    one, two = make_repo(tmp_path / "one"), make_repo(tmp_path / "two")
    x = side(one, "topic", "from the first repository")
    sync(one, mirror, T0)
    side(two, "topic", "from the second repository")
    before = (heads(mirror), kept_refs(mirror))

    turn = sync(two, mirror, T0 + 900)

    assert "belongs to another repository" in turn.error and (heads(mirror), kept_refs(mirror)) == before
    assert gitmirror.read_state(mirror)["source"] == str((one / ".git").resolve())
    assert fresh(two, mirror, x, T0 + 901) == (False, "the mirror is not this repository's")
    assert fresh(one, mirror, x, T0 + 901)[0] is True
    # A mirror that has lost the record of whose it is takes nobody's branches, the first one's included.
    (mirror / gitmirror.STATE_FILE).write_text("{ not json", encoding="utf-8")
    for repo in (one, two):
        lost = sync(repo, mirror, T0 + 1800)
        assert "no record of its repository" in lost.error and (heads(mirror), kept_refs(mirror)) == before
        assert fresh(repo, mirror, x, T0 + 1801)[0] is False


def test_a_project_connected_to_another_repository_gets_another_mirror_and_the_first_is_kept(tmp_path: Path) -> None:
    data_root = tmp_path / "records"
    data_root.mkdir()
    one, two = make_repo(tmp_path / "one"), make_repo(tmp_path / "two")
    x = side(one, "topic", "from the first repository")
    gitmirror.sync_all(data_root, [("demo", str(one))], general=True, now=T0)
    first = mirror_of(data_root, one)
    assert heads(first)["topic"] == x

    # The project now points at the second repository.
    gitmirror.sync_all(data_root, [("demo", str(two))], general=True, now=T0 + 900)

    second = mirror_of(data_root, two)
    assert second != first and set(heads(second)) == {"main"} and heads(first)["topic"] == x
    assert fresh(two, second, x, T0 + 901) == (False, "the version is not in the mirror")
    seen = gitmirror.overview(data_root, [("demo", str(two))], general=True, now=T0 + 901)
    assert [r["mirror"] for r in seen["mirrors"]] == [str(second)]
    [former] = seen["former"]
    assert former["mirror"] == str(first) and former["source"] == str((one / ".git").resolve()) and former["bytes"] > 0
    assert seen["total_bytes"] == seen["mirrors"][0]["bytes"] + former["bytes"]


def test_two_projects_on_one_repository_have_one_mirror_and_each_its_own_answer(tmp_path: Path) -> None:
    data_root = tmp_path / "records"
    data_root.mkdir()
    one = make_repo(tmp_path / "one")
    second_folder = tmp_path / "one-second"
    git(one, "worktree", "add", "--quiet", "-b", "feat/x", str(second_folder), "main")
    both = [("demo-north", str(one)), ("demo-south", str(second_folder))]
    place = mirror_of(data_root, one)

    # Off for all; only the second project has its own "on": the one mirror is copied, and each row says its own.
    gitmirror.set_project(data_root, "demo-south", True)
    [turn] = gitmirror.sync_all(data_root, both, general=False, now=T0)
    assert turn.error == "" and Path(turn.mirror) == place
    seen = gitmirror.overview(data_root, both, general=False, now=T0)
    [row] = seen["mirrors"]                                 # one row for the one mirror, both projects in it
    assert row["members"] == [{"project": "demo-north", "own": None, "on": False},
                              {"project": "demo-south", "own": True, "on": True}]
    assert row["mirror"] == str(place) and row["copied"] is True
    assert seen["total_bytes"] == row["bytes"] > 0          # counted once
    # Its own answer taken back: nothing asks for the mirror any more.
    gitmirror.set_project(data_root, "demo-south", None)
    assert gitmirror.sync_all(data_root, both, general=False, now=T0 + 60) == []
    assert [r["copied"] for r in gitmirror.overview(data_root, both, general=False, now=T0 + 60)["mirrors"]] == [False]
    # In the other order, and with the first project disconnected: the same folder, nothing "former".
    for folders in (list(reversed(both)), [both[1]]):
        [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0 + 900)
        assert Path(turn.mirror) == place and turn.error == ""
        assert gitmirror.overview(data_root, folders, general=True, now=T0 + 900)["former"] == []
    assert [p.name for p in gitmirror.mirror_root_for(data_root).iterdir() if p.is_dir()] == [place.name]


def test_the_copies_are_kept_in_the_data_folders_own_subfolder_unless_another_folder_is_chosen(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_root = tmp_path / "records"
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    # Nothing chosen: inside the data folder, never beside it.
    assert gitmirror.mirror_root_for(data_root) == (data_root / "git-backup").resolve()
    assert gitmirror.root_source() == "data folder" and gitmirror.FOLDER == "git-backup"
    # The setting: the folder the operator chose, inside the data folder or not.
    assert gitmirror.mirror_root_for(data_root, str(tmp_path / "chosen")) == (tmp_path / "chosen").resolve()
    assert gitmirror.root_source(str(tmp_path / "chosen")) == "setting"
    # The variable goes before the setting, as it does for the data's backups; the source says which one counts.
    monkeypatch.setenv("SP_MIRROR_ROOT", str(tmp_path / "by-variable"))
    assert gitmirror.mirror_root_for(data_root) == (tmp_path / "by-variable").resolve()
    assert gitmirror.mirror_root_for(data_root, str(tmp_path / "chosen")) == (tmp_path / "by-variable").resolve()
    assert gitmirror.root_source() == gitmirror.root_source(str(tmp_path / "chosen")) == "SP_MIRROR_ROOT"
    monkeypatch.delenv("SP_MIRROR_ROOT")
    # A path that is not a full one names no place: an error, never a folder under wherever the server was started.
    for wrong in ("copies", "./copies", "../copies"):
        with pytest.raises(gitmirror.MirrorError, match="not a full path"):
            gitmirror.mirror_root_for(data_root, wrong)


def test_the_folder_setting_takes_a_full_path_or_nothing(tmp_path: Path) -> None:
    from backend import app_settings
    data_root = tmp_path / "records"
    data_root.mkdir()
    spec = {s.key: s for s in app_settings.SPECS}["mirror.folder"]
    assert (spec.type, spec.default, spec.group, spec.label) == ("text", "", "Backups", "Git backup folder")
    keys = [s.key for s in app_settings.SPECS]
    assert keys.index("mirror.enabled") < keys.index("mirror.folder") < keys.index("mirror.every_minutes")
    app_settings.save(data_root, {"mirror.folder": f"  {tmp_path / 'chosen'}  "})
    assert app_settings.load(data_root)["mirror.folder"] == str(tmp_path / "chosen")
    for wrong in ("copies", "./copies", "..\\copies"):
        with pytest.raises(ValueError, match="full path"):
            app_settings.save(data_root, {"mirror.folder": wrong})
    assert app_settings.load(data_root)["mirror.folder"] == str(tmp_path / "chosen")
    app_settings.save(data_root, {"mirror.folder": ""})
    assert app_settings.load(data_root)["mirror.folder"] == ""


def test_a_turn_by_the_servers_call_puts_the_copy_where_the_setting_says(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    data_root = tmp_path / "records"
    data_root.mkdir()
    work = make_repo(tmp_path / "work")
    folders = [("demo-kitchen", str(work))]
    name = gitmirror.mirror_name((work / ".git").resolve())
    monkeypatch.chdir(tmp_path)          # "the folder the server was started in", for the path that is not a full one

    [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
    assert turn.error == "" and Path(turn.mirror) == data_root / "git-backup" / name
    seen = gitmirror.overview(data_root, folders, general=True, now=T0)
    assert (seen["root"], seen["root_source"], seen["root_error"]) == (str(data_root / "git-backup"), "data folder", "")
    assert seen["default_root"] == str(data_root / "git-backup") and seen["mirrors"][0]["refused"] == ""
    assert not (tmp_path / "records-mirrors").exists()               # nothing beside the data folder
    assert sorted(p.name for p in tmp_path.iterdir()) == ["records", "work"]

    # Another folder is chosen: the next copy is made there; the one already made stays where it is.
    chosen = tmp_path / "other-disk" / "copies"
    [turn] = gitmirror.sync_all(data_root, folders, general=True, chosen=str(chosen), now=T0 + 900)
    assert turn.error == "" and Path(turn.mirror) == chosen / name and (data_root / "git-backup" / name / "HEAD").is_file()
    seen = gitmirror.overview(data_root, folders, general=True, chosen=str(chosen), now=T0 + 900)
    assert (seen["root"], seen["root_source"]) == (str(chosen), "setting") and seen["mirrors"][0]["current"] is True
    # A chosen folder that is no full path: nothing is made anywhere, and both the turn and the row say why.
    [turn] = gitmirror.sync_all(data_root, folders, general=True, chosen="copies", now=T0 + 1800)
    assert "not a full path" in turn.error and not (tmp_path / "copies").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["other-disk", "records", "work"]
    seen = gitmirror.overview(data_root, folders, general=True, chosen="copies", now=T0 + 1800)
    assert "not a full path" in seen["root_error"] and seen["root"] == "copies"
    [row] = seen["mirrors"]
    assert (row["current"], row["exists"], row["bytes"]) == (False, False, 0) and "not a full path" in row["refused"] == row["why"]
    assert row["members"] == [{"project": "demo-kitchen", "own": None, "on": True}]     # its switch is still there


def test_a_data_folder_inside_the_projects_repository_gets_no_copy_and_says_why(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from backend import app_settings, checkup

    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    work = make_repo(tmp_path / "work")
    other = make_repo(tmp_path / "other")
    data_root = work / "sp-data"                       # the data folder lies inside the repository it would copy
    data_root.mkdir()
    _connect(data_root, ("demo-kitchen", work), ("demo-notes", other))
    app_settings.save(data_root, {"mirror.enabled": True})
    store: Any = SimpleNamespace(data_root=data_root)
    folders = checkup._folders(store)
    before = _snapshot(work / ".git")

    turns = {Path(t.source).parent.name: t for t in gitmirror.sync_all(data_root, folders, general=True, now=T0)}

    # The repository that holds the data folder: refused, nothing made. The other one: copied, inside the data folder.
    assert "inside the repository it copies" in turns["work"].error and turns["other"].error == ""
    assert [p.name for p in (data_root / "git-backup").iterdir() if p.is_dir()] == [gitmirror.mirror_name((other / ".git").resolve())]
    assert _snapshot(work / ".git") == before
    rows = {r["members"][0]["project"]: r for r in gitmirror.overview(data_root, folders, general=True, now=T0)["mirrors"]}
    assert "inside the repository it copies" in rows["demo-kitchen"]["refused"] and rows["demo-kitchen"]["exists"] is False
    assert rows["demo-notes"]["refused"] == "" and rows["demo-notes"]["current"] is True
    assert fresh(work, Path(rows["demo-kitchen"]["mirror"]), git(work, "rev-parse", "main"), T0)[0] is False
    told = {f["reason"] or f["id"]: f for f in checkup.mirror(store, T0)}
    assert told["mirror.place"]["status"] == "concern" and told["mirror.place"]["title"] == "The git backup has no place: demo-kitchen"
    assert "inside the repository it copies" in told["mirror.place"]["evidence"] and told["mirror"]["status"] == "ok"
    whole = checkup.run(store, cwd=str(other), now=T0)
    served = next(f for f in whole["findings"] if f["reason"] == "mirror.place")
    assert "chooses a folder outside the repository" in served["recipe"]
    # A folder chosen outside the repository is the way out.
    chosen = str(tmp_path / "copies")
    assert [t.error for t in gitmirror.sync_all(data_root, folders, general=True, chosen=chosen, now=T0 + 900)] == ["", ""]


@pytest.mark.parametrize("data_in", ["the main work folder", "a linked work folder", "a folder deep in a linked work folder"])
def test_a_copy_never_stands_in_any_work_folder_of_its_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_in: str) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    work = make_repo(tmp_path / "work")
    linked = tmp_path / "elsewhere" / "linked"
    git(work, "worktree", "add", "--quiet", "-b", "other", str(linked), "main")
    data_root = {"the main work folder": work / "records", "a linked work folder": linked / "records",
                 "a folder deep in a linked work folder": linked / "docs" / "deep" / "records"}[data_in]
    data_root.mkdir(parents=True)
    source = (work / ".git").resolve()
    before = (_snapshot(work / ".git"), sorted(p.name for p in data_root.iterdir()))
    folders = [("demo-kitchen", str(linked))]          # connected by its linked folder

    assert gitmirror.work_folders(source)[:2] == [source, work] and linked in gitmirror.work_folders(source)
    [target] = gitmirror.targets(data_root, folders)
    assert "inside the repository it copies" in target.refused
    [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
    assert "inside the repository it copies" in turn.error
    # Asked directly, past `targets`: the same answer, and the freshness answer trusts no such mirror.
    direct = gitmirror.sync(source, data_root / "git-backup" / "demo.git", now=T0, data_root=data_root)
    assert "inside the repository it copies" in direct.error
    assert gitmirror.fresh_locked(data_root / "git-backup" / "demo.git", git(work, "rev-parse", "main"), source, now=T0)[0] is False
    assert (_snapshot(work / ".git"), sorted(p.name for p in data_root.iterdir())) == before        # nothing written, nowhere
    assert not list(data_root.rglob("HEAD"))
    # A whole, current mirror that has come to lie inside the repository (moved there by hand) proves nothing either.
    import shutil
    outside = tmp_path / "copies" / "demo.git"
    assert gitmirror.sync(source, outside, now=T0).error == ""
    tip = git(work, "rev-parse", "main")
    assert gitmirror.fresh(outside, tip, source, now=T0 + 60)[0] is True
    moved = data_root / "git-backup" / "demo.git"
    shutil.copytree(outside, moved)
    for answer in (gitmirror.fresh(moved, tip, source, now=T0 + 60), gitmirror.fresh_locked(moved, tip, source, now=T0 + 60)):
        assert answer[0] is False and "inside the repository it copies" in answer[1]


def test_a_bare_repository_and_one_that_cannot_be_asked_get_the_same_rule(tmp_path: Path) -> None:
    work = make_repo(tmp_path / "work")
    bare = tmp_path / "store" / "demo-bare.git"
    subprocess.run(["git", "clone", "--quiet", "--bare", str(work), str(bare)], env=ENV, check=True)
    data_root = tmp_path / "records"
    data_root.mkdir()
    # A bare repository has no work folder; its own folder is still no place for its copy, and outside it is.
    assert gitmirror.work_folders(bare.resolve()) == [bare.resolve(), bare.resolve()] or bare.resolve() in gitmirror.work_folders(bare.resolve())
    assert "inside the repository it copies" in gitmirror.sync(bare.resolve(), bare / "copies" / "demo.git", now=T0).error
    good = gitmirror.sync(bare.resolve(), data_root / "git-backup" / "demo.git", now=T0, data_root=data_root)
    assert good.error == "" and set(heads(data_root / "git-backup" / "demo.git")) == {"main"}
    # A repository whose work folders cannot be listed: no place is allowed on a guess, and nothing is made.

    def no_list(argv: list[str], **kwargs: Any):  # noqa: ANN202
        if "worktree" in argv:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: invented failure")
        return subprocess.run(argv, **kwargs)

    refused = gitmirror.sync((work / ".git").resolve(), tmp_path / "copies" / "demo.git", now=T0, run=no_list)
    assert "could not be listed" in refused.error and not (tmp_path / "copies" / "demo.git").exists()


@pytest.mark.parametrize("link_to", ["another folder of the records", "a folder outside the data folder", "the working repository"])
def test_a_link_named_as_the_copies_subfolder_is_no_place_for_copies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_to: str) -> None:
    from backend import backup
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    work = make_repo(tmp_path / "work")
    data_root = tmp_path / "records"
    (data_root / "projects" / "demo-kitchen").mkdir(parents=True)
    (data_root / "projects" / "demo-kitchen" / "log.md").write_text("an invented line\n", encoding="utf-8")
    (tmp_path / "outside").mkdir()
    aim = {"another folder of the records": data_root / "projects", "a folder outside the data folder": tmp_path / "outside",
           "the working repository": work}[link_to]
    _make_dir_link(data_root / "git-backup", aim)
    folders = [("demo-kitchen", str(work))]
    before = (_snapshot(aim), _snapshot(work / ".git"))

    [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)

    assert turn.error and ("is a link or not a folder" in turn.error or "inside the repository it copies" in turn.error)
    assert (_snapshot(aim), _snapshot(work / ".git")) == before and not list(aim.rglob("HEAD") if aim != work else [])
    [row] = gitmirror.overview(data_root, folders, general=True, now=T0)["mirrors"]
    assert row["refused"] == turn.error and row["exists"] is False and row["current"] is False
    # The data's backup: on POSIX a symlink is listed in skipped_links; on Windows an NTFS junction is excluded by name
    # and refused by own_store / gitmirror.
    if os.name != "nt":
        assert "git-backup" in backup.skipped_links(data_root)
    assert file_safety.own_store(data_root, data_root / "git-backup", "git-backup") is False
    assert not [n for _, n in backup.walk_source(data_root) if n.endswith("HEAD")]
    # A file of that name is no folder either.
    _remove_dir_link(data_root / "git-backup")
    (data_root / "git-backup").write_text("not a folder\n", encoding="utf-8")
    [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0 + 900)
    assert "is a link or not a folder" in turn.error and (data_root / "git-backup").read_text(encoding="utf-8") == "not a folder\n"


@pytest.mark.parametrize("swapped_after_look", [1, 2])
def test_a_link_put_in_place_between_the_look_and_the_write_gets_no_copy(tmp_path: Path, swapped_after_look: int) -> None:
    work = make_repo(tmp_path / "work")
    data_root = tmp_path / "records"
    (data_root / "projects").mkdir(parents=True)
    source = (work / ".git").resolve()
    looks: list[int] = []

    def swap_after(argv: list[str], **kwargs: Any):  # noqa: ANN202
        out = subprocess.run(argv, **kwargs)
        if "worktree" in argv:
            looks.append(1)
            if len(looks) == swapped_after_look:           # the place was just found good; now it becomes a link
                own = data_root / "git-backup"
                if own.is_dir() and not file_safety.is_link(own):
                    for left in own.iterdir():
                        left.unlink()
                    own.rmdir()
                _make_dir_link(own, data_root / "projects")
        return out

    try:
        turn = gitmirror.sync(source, data_root / "git-backup" / "demo.git", now=T0, data_root=data_root, run=swap_after)

        assert "is a link or not a folder" in turn.error
        # No copy among the records: no repository, no state. (After the second look the lock file alone may
        # have been made there, a moment before the look under the lock refused; that is the named limit.)
        left = sorted(p.name for p in (data_root / "projects").iterdir())
        assert left == ([] if swapped_after_look == 1 else ["demo.git.lock"]) or left == []
        assert not list((data_root / "projects").rglob("HEAD")) and not list((data_root / "projects").rglob(gitmirror.STATE_FILE))
    finally:
        if file_safety.is_link(data_root / "git-backup"):
            _remove_dir_link(data_root / "git-backup")


_NOT_A_PLACE = [
    ("nobody's home", "~no_such_person_019827/folder"),
    ("relative", "copies"),
    ("dot-relative", "./copies"),
    ("parent", ".."),
    ("a NUL", "bad\0name"),
    ("too long", "/" + "x" * 5000),
]
# The OS does not let an environment variable hold a NUL byte, so only the setting carries it.
_NOT_A_PLACE_CASES = [
    pytest.param(by, named, id=f"{by}-{label}")
    for by in ("the variable", "the setting")
    for label, named in _NOT_A_PLACE
    if not (by == "the variable" and "\0" in named)
]


@pytest.mark.parametrize(("by", "named"), _NOT_A_PLACE_CASES)
def test_a_named_folder_that_is_no_place_is_a_refusal_with_its_reason_never_an_exception(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: str, by: str) -> None:
    from types import SimpleNamespace

    from backend import app_settings, checkup, file_safety as fs
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    data_root = tmp_path / "records"
    data_root.mkdir()
    work = make_repo(tmp_path / "work")
    _connect(data_root, ("demo-kitchen", work))
    app_settings.save(data_root, {"mirror.enabled": True})
    store: Any = SimpleNamespace(data_root=data_root)
    folders = checkup._folders(store)
    with pytest.raises(ValueError):
        fs.chosen_folder(named)
    chosen = ""
    if by == "the variable":
        monkeypatch.setenv("SP_MIRROR_ROOT", named)
    else:
        # The setting refuses it when it is saved; were it in the file all the same, the engine refuses it too.
        with pytest.raises(ValueError, match="full path|one line of text"):      # a text setting is 200 characters at most
            app_settings.save(data_root, {"mirror.folder": named})
        assert app_settings.load(data_root)["mirror.folder"] == ""
        chosen = named

    with pytest.raises(gitmirror.MirrorError, match="cannot be used"):
        gitmirror.mirror_root_for(data_root, chosen)
    [turn] = gitmirror.sync_all(data_root, folders, general=True, chosen=chosen, now=T0)
    seen = gitmirror.overview(data_root, folders, general=True, chosen=chosen, now=T0)

    assert "cannot be used" in turn.error and "cannot be used" in seen["root_error"]
    [row] = seen["mirrors"]
    assert row["refused"] == turn.error and row["members"][0]["project"] == "demo-kitchen"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["records", "work"]         # nothing made anywhere
    if by == "the variable":                                                          # the check-up reads the setting itself
        [line] = checkup.mirror(store, T0)
        assert (line["reason"], line["status"]) == ("mirror.place", "concern") and "cannot be used" in line["evidence"]


@pytest.mark.parametrize("by", ["the variable", "the setting"])
@pytest.mark.parametrize("wrong", ["a file is there", "a folder among the records", "the records' own folder"])
def test_what_is_wrong_with_the_folder_is_said_of_the_folder_with_or_without_a_repository(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong: str, by: str) -> None:
    from types import SimpleNamespace

    from backend import app_settings, checkup
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    data_root = tmp_path / "records"
    (data_root / "projects" / "demo-kitchen").mkdir(parents=True)
    (tmp_path / "a-file").write_text("not a folder\n", encoding="utf-8")
    named = {"a file is there": tmp_path / "a-file", "a folder among the records": data_root / "projects" / "copies",
             "the records' own folder": data_root}[wrong]
    says = "not a folder" if wrong == "a file is there" else "among the records of the data folder"
    chosen = ""
    if by == "the variable":
        monkeypatch.setenv("SP_MIRROR_ROOT", str(named))
    else:
        chosen = str(named)
        with pytest.raises(ValueError, match=says):     # refused when it is saved, with the same reason
            app_settings.save(data_root, {"mirror.folder": chosen})
        assert app_settings.load(data_root)["mirror.folder"] == ""
    with pytest.raises(ValueError, match=says):         # the one answer all of them give
        file_safety.store_folder(data_root, str(named), "git-backup")
    before = _snapshot(data_root)

    # No repository connected at all: the folder line still says it.
    empty = gitmirror.overview(data_root, [], general=False, chosen=chosen, now=T0)
    assert says in empty["root_error"] and empty["mirrors"] == [] and empty["root_source"] == ("SP_MIRROR_ROOT" if by == "the variable" else "setting")
    # With one: its row says the same, its switch stays, and a turn makes nothing.
    work = make_repo(tmp_path / "work")
    folders = [("demo-kitchen", str(work))]
    seen = gitmirror.overview(data_root, folders, general=True, chosen=chosen, now=T0)
    [row] = seen["mirrors"]
    assert says in seen["root_error"] and row["refused"] == seen["root_error"] and row["members"][0]["on"] is True
    [turn] = gitmirror.sync_all(data_root, folders, general=True, chosen=chosen, now=T0)
    assert says in turn.error and _snapshot(data_root) == before
    assert (tmp_path / "a-file").read_text(encoding="utf-8") == "not a folder\n"
    if by == "the variable":                            # the check-up reads the setting itself; a wrong one cannot be saved
        _connect(data_root, ("demo-kitchen", work))
        app_settings.save(data_root, {"mirror.enabled": True})
        [line] = checkup.mirror(SimpleNamespace(data_root=data_root), T0)  # type: ignore[arg-type]
        assert (line["reason"], line["status"], line["title"]) == ("mirror.place", "concern", "The git backup has no place")
        assert says in line["evidence"] and "SP_MIRROR_ROOT" in line["evidence"]
        before = _snapshot(data_root)
    # The copies' own subfolder, named in full, is no mistake.
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    assert gitmirror.overview(data_root, [], general=False, chosen=str(data_root / "git-backup"), now=T0)["root_error"] == ""
    app_settings.save(data_root, {"mirror.folder": str(data_root / "git-backup")})
    app_settings.save(data_root, {"mirror.folder": str(tmp_path / "not-there-yet" / "copies")})       # it can be made


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="read-only by permissions (POSIX mode bits; skipped as root)")
def test_a_folder_that_cannot_be_made_is_no_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    data_root = tmp_path / "records"
    data_root.mkdir()
    closed = tmp_path / "closed"
    closed.mkdir()
    closed.chmod(0o555)
    try:
        seen = gitmirror.overview(data_root, [], general=False, chosen=str(closed / "copies"), now=T0)
        assert "cannot be written to" in seen["root_error"]
        with pytest.raises(ValueError, match="cannot be written to"):
            file_safety.store_folder(data_root, str(closed / "copies"), "git-backup")
    finally:
        closed.chmod(0o755)


def test_a_server_started_with_a_variable_that_names_no_place_still_answers(client, data_root: Path, tmp_path: Path,  # noqa: ANN001
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from backend import app_settings, server
    monkeypatch.setenv("SP_MIRROR_ROOT", "~no_such_person_019827/folder")
    work = make_repo(tmp_path / "work")
    _connect(data_root, ("demo-kitchen", work))
    app_settings.save(data_root, {"mirror.enabled": True})

    listed = client.get("/api/mirror")
    assert listed.status_code == 200 and "cannot be used" in listed.json()["root_error"]
    assert listed.json()["root_source"] == "SP_MIRROR_ROOT" and listed.json()["mirrors"][0]["refused"]
    checked = client.get("/api/checkup")
    assert checked.status_code == 200
    assert [f for f in checked.json()["findings"] if f["reason"] == "mirror.place" and "cannot be used" in f["evidence"]]
    assert client.post("/api/mirror/projects/demo-kitchen", json={"enabled": False}).status_code == 200
    assert client.post("/api/settings", json={"values": {"mirror.folder": "~no_such_person_019827/x"}}).status_code in (400, 422)
    # The server's loop takes its turn, says why, and goes on to the next.
    monkeypatch.setattr(gitmirror, "TICK_SECONDS", 0.02)
    client.post("/api/mirror/projects/demo-kitchen", json={"enabled": None})
    app = SimpleNamespace(state=SimpleNamespace(store=SimpleNamespace(data_root=data_root)))

    async def some_ticks() -> bool:
        task = asyncio.create_task(server._mirror_loop(app))  # type: ignore[arg-type]
        await asyncio.sleep(0.5)
        alive = not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return alive

    assert asyncio.run(some_ticks()) is True


# ---------------------------------------------------------------------------
# The copies live in the data folder: what walks that folder leaves them alone
# ---------------------------------------------------------------------------

def _a_data_folder_with_a_copy(tmp_path: Path) -> tuple[Path, Path, Path]:
    data_root = tmp_path / "records"
    (data_root / "projects" / "demo-kitchen").mkdir(parents=True)
    (data_root / "tasks.csv").write_text("id,title\ntk_1,An invented task\n", encoding="utf-8")
    (data_root / "projects" / "demo-kitchen" / "log.md").write_text("an invented line\n", encoding="utf-8")
    work = make_repo(tmp_path / "work")
    side(work, "batch/lost", "kept aside")
    gitmirror.sync_all(data_root, [("demo-kitchen", str(work))], general=True, now=T0)
    git(work, "branch", "-D", "batch/lost")
    gitmirror.sync_all(data_root, [("demo-kitchen", str(work))], general=True, now=T0 + 900)
    place = mirror_of(data_root, work)
    assert place.parent == data_root / "git-backup" and len(kept_refs(place)) == 1
    return data_root, work, place


def test_one_answer_says_what_the_copies_folder_is_and_every_walker_asks_it() -> None:
    import inspect

    from backend import backup, diagnostics, storage_sync, watcher
    assert gitmirror.FOLDER == file_safety.GIT_BACKUP_FOLDER == "git-backup" and gitmirror.FOLDER in backup.EXCLUDE_DIRS
    # None of them compares the name by itself any more: not in a set that holds at every depth.
    assert gitmirror.FOLDER not in watcher.DebouncedHandler.IGNORED_DIRS and gitmirror.FOLDER not in storage_sync.EXCLUDED
    for walker in (watcher.DebouncedHandler._ignored, storage_sync.StorageSync.refresh, storage_sync.StorageSync.note_event,
                   diagnostics.data_sizes):
        assert "own_store(" in inspect.getsource(walker), walker.__qualname__


@pytest.mark.parametrize("at_the_top", ["the real folder", "a file of that name", "a link of that name", "nothing"])
def test_only_the_real_folder_at_the_top_of_the_data_folder_is_passed_by(tmp_path: Path, at_the_top: str) -> None:
    from backend import backup, diagnostics, storage_sync
    from backend.watcher import DebouncedHandler
    if at_the_top == "a link of that name" and sys.platform == "win32":
        pytest.skip("a symlink needs privileges on Windows")
    root = tmp_path / "records"
    copy_name = "tasks (conflicted copy).csv"
    # The name at every level: a project so called, a folder of a project so called, and files of that name.
    for folder in ("projects/git-backup", "projects/inventory", "projects/inventory/git-backup", "notes/git-backup"):
        (root / folder).mkdir(parents=True)
        (root / folder / copy_name).write_text("id\n", encoding="utf-8")
        (root / folder / "tasks.csv").write_text("id\n", encoding="utf-8")
    (root / "projects" / "inventory" / "docs").mkdir()
    (root / "projects" / "inventory" / "docs" / "git-backup").write_text("a file so called\n", encoding="utf-8")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / copy_name).write_text("id\n", encoding="utf-8")
    top = root / "git-backup"
    if at_the_top == "the real folder":
        (top / "demo.git").mkdir(parents=True)
        (top / "demo.git" / copy_name).write_text("id\n", encoding="utf-8")
        (top / "demo.git" / "tasks.csv").write_text("id\n", encoding="utf-8")
    elif at_the_top == "a file of that name":
        top.write_text("a file so called\n", encoding="utf-8")
    elif at_the_top == "a link of that name":
        top.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    deep = ["projects/git-backup", "projects/inventory", "projects/inventory/git-backup", "notes/git-backup"]
    real = at_the_top == "the real folder"

    # The one answer.
    assert file_safety.own_store(root, top, "git-backup") is real
    assert file_safety.own_store(root, top / "demo.git" / "tasks.csv", "git-backup") is real
    for folder in deep:
        assert file_safety.own_store(root, root / folder / "tasks.csv", "git-backup") is False
    assert file_safety.own_store(root, tmp_path / "elsewhere" / copy_name, "git-backup") is False
    # The sync check: every copy a sync program left among the records, at whatever depth; none from the copies' folder.
    sync_check = storage_sync.StorageSync(root)
    sync_check.refresh()
    assert sorted(sync_check._conflicts) == sorted(str(root / folder / copy_name) for folder in deep)
    fresh_check = storage_sync.StorageSync(root)
    for folder in deep:
        fresh_check.note_event(str(root / folder / copy_name))
    fresh_check.note_event(str(top / "demo.git" / copy_name))
    assert sorted(fresh_check._conflicts) == sorted(str(root / folder / copy_name) for folder in deep)
    # The size report counts every file of the records, and a file that only bears the name.
    files_line = next(line for line in diagnostics.data_sizes(root) if "file" in line)
    expected = 9 + (1 if at_the_top == "a file of that name" else 0)
    assert f"{expected} files" in files_line and f"1{expected} files" not in files_line, files_line
    # The watcher: an event from the copies' folder is dropped; one from any other place of that name is not.
    assert DebouncedHandler._relevant(str(top / "demo.git" / "tasks.csv"), root) is not real
    for folder in deep:
        assert DebouncedHandler._relevant(str(root / folder / "tasks.csv"), root) is True
    # The data's backup: everything of the records is in; of the top only a real folder is left out whole,
    # a file so called is archived as a file, a link is told.
    archived = sorted(n.split("/", 1)[1] for _, n in backup.walk_source(root))
    wanted = sorted([f"{folder}/{name}" for folder in deep for name in (copy_name, "tasks.csv")] + ["projects/inventory/docs/git-backup"]
                    + (["git-backup"] if at_the_top == "a file of that name" else []))
    assert archived == wanted
    assert backup.skipped_links(root) == (["git-backup"] if at_the_top == "a link of that name" else [])


def test_a_plain_file_that_bears_the_name_of_the_copies_folder_survives_a_backup_and_a_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import backup
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    data_root = tmp_path / "records"
    data_root.mkdir()
    (data_root / "tasks.csv").write_text("id,title\ntk_1,An invented task\n", encoding="utf-8")
    (data_root / "git-backup").write_text("a file so called\n", encoding="utf-8")
    dest = backup.backup_root_for(data_root)
    archive = backup.create(data_root, dest, kind="manual")
    (data_root / "tasks.csv").write_text("RUINED\n", encoding="utf-8")
    backup.restore(dest, archive.name, data_root)
    assert (data_root / "git-backup").read_text(encoding="utf-8") == "a file so called\n"
    assert (data_root / "tasks.csv").read_text(encoding="utf-8").endswith("An invented task\n")


def test_a_backup_of_the_data_neither_holds_nor_walks_the_copies_and_a_restore_leaves_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tarfile

    from backend import backup
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    data_root, work, place = _a_data_folder_with_a_copy(tmp_path)
    dest = backup.backup_root_for(data_root)
    before = _snapshot(data_root / "git-backup")
    # The walks: nothing under the subfolder is listed, and the rest is in the order it always was.
    listed = [p.relative_to(data_root).as_posix() for p in backup._entries(data_root)]
    assert "git-backup" in listed and not [n for n in listed if n.startswith("git-backup/")]
    everything = sorted(data_root.rglob("*"))
    assert [p for p in backup._entries(data_root)] == [
        p for p in everything if not (len(p.relative_to(data_root).parts) > 1 and p.relative_to(data_root).parts[0] in backup.EXCLUDE_DIRS)]
    assert not [n for _, n in backup.walk_source(data_root) if "git-backup" in n]
    assert not [n for _, n in backup.walk_dirs(data_root) if "git-backup" in n]
    assert backup.source_stats(data_root)[0] == len(list(backup.walk_source(data_root))) == 2

    archive = backup.create(data_root, dest, kind="manual")
    with tarfile.open(archive.path) as tar:
        names = tar.getnames()
    assert names and not [n for n in names if "git-backup" in n]
    assert archive.bytes < 1024 * 1024                                # the records, not the repositories

    # The data is ruined and put back: the copies are as they were, to the byte and the time.
    (data_root / "tasks.csv").write_text("id,title\ntk_1,RUINED\n", encoding="utf-8")
    backup.restore(dest, archive.name, data_root)
    assert (data_root / "tasks.csv").read_text(encoding="utf-8").endswith("An invented task\n")
    assert _snapshot(data_root / "git-backup") == before
    assert subprocess.run(["git", "--git-dir", str(place), "fsck", "--no-dangling"], env=ENV, capture_output=True).returncode == 0
    assert len(kept_refs(place)) == 1 and fresh(work, place, git(work, "rev-parse", "main"), T0 + 901)[0] is True
    # And the next turn goes on in the same copy.
    [turn] = gitmirror.sync_all(data_root, [("demo-kitchen", str(work))], general=True, now=T0 + 1800)
    assert turn.error == "" and Path(turn.mirror) == place


def _the_former_walks(data_root: Path) -> tuple[list[str], list[str], list[str]]:
    """The data backup's three listings as they were before the walk was cut short: every entry found by
    ``sorted(rglob)`` and dropped one by one. The reference the new walk must equal, entry for entry."""
    from backend import backup
    files, dirs, links = [], [], []
    for path in sorted(data_root.rglob("*")):
        rel = path.relative_to(data_root)
        if path.is_symlink():
            if not backup._excluded(rel):
                links.append(rel.as_posix())
            continue
        if path.is_file() and not (backup._excluded(rel) or rel.as_posix() in ("sp.sqlite-wal", "sp.sqlite-shm", "sp.sqlite-journal")):
            files.append(rel.as_posix())
        if path.is_dir() and not backup._excluded(rel):
            dirs.append(rel.as_posix())
    return files, dirs, links


def _the_walks_now(data_root: Path) -> tuple[list[str], list[str], list[str]]:
    from backend import backup
    cut = len(backup.ARCHIVE_ROOT) + 1
    return ([n[cut:] for _, n in backup.walk_source(data_root)], [n[cut:] for _, n in backup.walk_dirs(data_root)][1:],
            backup.skipped_links(data_root))


@pytest.mark.parametrize("top", ["docs.lock", "operator.token", "tasks.csv.lock"])
def test_a_folder_whose_name_only_looks_like_a_left_out_file_is_archived_with_all_it_holds(tmp_path: Path, top: str) -> None:
    data_root = tmp_path / "records"
    (data_root / top / "deeper").mkdir(parents=True)
    (data_root / top / "notes.md").write_text("an invented note\n", encoding="utf-8")
    (data_root / top / "deeper" / "more.md").write_text("another\n", encoding="utf-8")
    (data_root / "regular").mkdir()
    (data_root / "regular" / "notes.md").write_text("an invented note\n", encoding="utf-8")
    files, dirs, _links = _the_walks_now(data_root)
    assert files == sorted([f"{top}/deeper/more.md", f"{top}/notes.md", "regular/notes.md"])
    assert (files, dirs) == _the_former_walks(data_root)[:2]


@pytest.mark.parametrize("seed", range(12))
def test_the_backups_walk_lists_exactly_what_it_listed_before_it_was_cut_short(tmp_path: Path, seed: int) -> None:
    import random

    from backend import backup
    rng = random.Random(seed)
    names = ["a.lock", "operator.token", "terminal", "monitor", "git-backup", "diagnostics", "Diagnostics", "tour_shots",
             ".catalogue", "program-keys", "regular", "notes.md", "x.csv", ".sp-restore-1", "write_requests", "chat_move",
             "task_evidence", "task_story", ".sp-write-stage-7", ".trash", "sp.sqlite-wal", "projects", "demo-kitchen"]
    data_root = tmp_path / "records"
    data_root.mkdir()

    def grow(folder: Path, depth: int) -> None:
        seen_lower: set[str] = set()
        for name in rng.sample(names, rng.randint(2, 7)):
            # Case-insensitive filesystems (macOS APFS, Windows NTFS) cannot hold both "diagnostics" and "Diagnostics" in one folder.
            if name.lower() in seen_lower:
                continue
            seen_lower.add(name.lower())
            path = folder / name
            kind = rng.choice(["dir", "dir", "file", "file", "link"] if depth < 3 else ["file", "file", "link"])
            if kind == "dir":
                path.mkdir()
                grow(path, depth + 1)
            elif kind == "file":
                path.write_text("x\n", encoding="utf-8")
            elif sys.platform != "win32":
                path.symlink_to(rng.choice([data_root, tmp_path, folder]), target_is_directory=True)

    grow(data_root, 0)
    files, dirs, links = _the_former_walks(data_root)
    # Two differences, both meant, both at the top of the data folder and both of them more, never less:
    # a link that bears the name of a left-out folder is told, not passed by; and a plain file that only
    # bears the name of the copies' folder is a file of the data.
    told = sorted(links + [p.name for p in data_root.iterdir() if p.is_symlink() and p.name in backup.EXCLUDE_DIRS and p.name not in links])
    top = data_root / "git-backup"
    kept = sorted(files + (["git-backup"] if top.is_file() and not top.is_symlink() else []))
    now_files, now_dirs, now_links = _the_walks_now(data_root)
    assert (sorted(now_files), sorted(now_dirs), sorted(now_links)) == (kept, sorted(dirs), told)
    # And the walk never steps into a folder left out whole.
    whole = [d for d in backup.EXCLUDE_DIRS if (data_root / d).is_dir() and not (data_root / d).is_symlink()]
    assert not [p for p in backup._entries(data_root) if len(p.relative_to(data_root).parts) > 1 and p.relative_to(data_root).parts[0] in whole]


def test_the_sync_check_and_the_size_report_do_not_go_into_the_copies(tmp_path: Path) -> None:
    from backend import diagnostics, storage_sync
    data_root, _work, place = _a_data_folder_with_a_copy(tmp_path)
    # A file a sync program would leave, inside a copy: not the records' business.
    (place / "HEAD (conflicted copy).json").write_text("{}", encoding="utf-8")
    walked: list[str] = []
    real = os.walk

    def walk(top: Any, *a: Any, **k: Any):  # noqa: ANN202
        for dirpath, dirnames, names in real(top, *a, **k):
            walked.append(str(dirpath))
            yield dirpath, dirnames, names

    import unittest.mock as mock
    with mock.patch.object(os, "walk", walk):
        state = storage_sync.StorageSync(data_root).refresh()
        sizes = diagnostics.data_sizes(data_root)
    assert walked and not [d for d in walked if "git-backup" in Path(d).relative_to(data_root).parts]
    assert "conflicted copy" not in repr(state) and not [line for line in sizes if "git-backup" in line]
    noted = storage_sync.StorageSync(data_root)
    noted.note_event(str(place / "HEAD (conflicted copy).json"))
    assert noted._conflicts == set()


def test_a_turn_of_the_copy_wakes_nothing_in_a_server_that_watches_the_data_folder(tmp_path: Path) -> None:
    from backend import server
    data_root, work, place = _a_data_folder_with_a_copy(tmp_path)
    changes: list[dict[str, Any]] = []
    events: list[tuple[Any, Any]] = []

    class Store:
        loaded_version = None

        def note_watch_event(self, path: str | None, *, folder: str | None = None) -> None:
            events.append((path, folder))

    side(work, "batch/rebuilt", "the first try")
    gitmirror.sync_all(data_root, [("demo-kitchen", str(work))], general=True, now=T0 + 1800)
    # The server's own call (server._start_watchers): one recursive watcher on the data folder.
    watchers = server._start_watchers(data_root, Store(), lambda **kw: changes.append(kw))  # type: ignore[arg-type]
    try:
        time.sleep(1.0 if sys.platform in ("darwin", "win32") else 0.3)
        changes.clear()
        events.clear()
        # Everything a copy does: new commits fetched, a branch set aside, one made, the state written, a packing.
        commit(work, "one more")
        side(work, "batch/new", "a new branch")
        git(work, "branch", "-f", "batch/rebuilt", "main")
        [turn] = gitmirror.sync_all(data_root, [("demo-kitchen", str(work))], general=True, now=T0 + 2 * DAY)
        assert turn.error == "" and len(turn.kept) == 1 and "batch/new" in heads(place)
        (place / "junk.csv").write_text("x\n", encoding="utf-8")            # even a records-like name in there
        time.sleep(1.5)
        assert changes == [] and events == []
        # The watcher is alive: a record written beside the copies is seen at once.
        (data_root / "tasks.csv").write_text("id,title\ntk_1,Changed\n", encoding="utf-8")
        deadline = time.monotonic() + 10
        while not changes and time.monotonic() < deadline:
            time.sleep(0.05)
        assert changes and all("git-backup" not in str(path) for path, _ in events)
    finally:
        for w in watchers:
            w.stop()


def test_a_folder_without_git_is_passed_by_and_a_missing_one_is_named(tmp_path: Path) -> None:
    data_root = tmp_path / "records"
    data_root.mkdir()
    one, two = make_repo(tmp_path / "one"), make_repo(tmp_path / "two")
    plain = tmp_path / "plain"
    plain.mkdir()
    folders = [("demo-kitchen", str(one)), ("demo-kitchen", str(two)),
               ("demo-notes", str(plain)), ("demo-shop", str(tmp_path / "not-there"))]

    found = gitmirror.targets(data_root, folders)

    root = gitmirror.mirror_root_for(data_root)
    assert found[0].mirror == mirror_of(data_root, one) and found[1].mirror == mirror_of(data_root, two)
    assert found[0].mirror is not None and re.fullmatch(r"one-[0-9a-f]{8}\.git", found[0].mirror.name)
    assert found[0].mirror != found[1].mirror
    assert found[2].source_git is None and not found[2].missing
    assert found[3].source_git is None and found[3].missing
    # Off for all, as it starts: nothing is copied, nothing is made.
    assert gitmirror.sync_all(data_root, folders, general=False, now=T0) == [] and not root.exists()
    turns = gitmirror.sync_all(data_root, folders, general=True, now=T0)
    assert [t.error for t in turns] == ["", ""]
    assert sorted(p.name for p in root.iterdir() if p.is_dir()) == sorted([mirror_of(data_root, one).name, mirror_of(data_root, two).name])
    # The folder that is gone is named with its project and what the project asks for.
    [gone] = gitmirror.overview(data_root, folders, general=True, now=T0)["missing_folders"]
    assert gone == {"project": "demo-shop", "folder": str(tmp_path / "not-there"), "on": True, "own": None}
    # A project whose folder is gone still takes an answer of its own.
    gitmirror.set_project(data_root, "demo-shop", False)
    [gone] = gitmirror.overview(data_root, folders, general=True, now=T0)["missing_folders"]
    assert (gone["on"], gone["own"]) == (False, False)


def test_a_repository_that_does_not_answer_is_cut_off_and_the_others_are_mirrored(tmp_path: Path) -> None:
    data_root = tmp_path / "records"
    data_root.mkdir()
    slow, quick = make_repo(tmp_path / "slow"), make_repo(tmp_path / "quick")
    folders = [("demo-kitchen", str(slow)), ("demo-notes", str(quick))]

    def run(argv: list[str], **kwargs: Any):  # noqa: ANN202
        # The slow repository never answers the fetch; everything else is real git.
        if "fetch" in argv and str((slow / ".git").resolve()) in argv:
            raise subprocess.TimeoutExpired(argv, gitmirror.GIT_TIMEOUT_SECONDS)
        return subprocess.run(argv, **kwargs)

    started = time.monotonic()
    turns = gitmirror.sync_all(data_root, folders, general=True, now=T0, run=run)

    assert time.monotonic() - started < 30
    by = {Path(t.source).parent.name: t for t in turns}
    assert "did not answer" in by["slow"].error and by["quick"].error == ""
    assert set(heads(mirror_of(data_root, quick))) == {"main"}
    # The failed turn is on record, and it is not a good one.
    state = gitmirror.read_state(mirror_of(data_root, slow))
    assert "did not answer" in state["error"] and "ok_at" not in state and "running_at" not in state


# ---------------------------------------------------------------------------
# The setting answers for all; a project's own answer is the exception
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("general", "own", "copied"), [
    (False, None, False), (False, True, True), (False, False, False),
    (True, None, True), (True, True, True), (True, False, False),
])
def test_the_setting_answers_for_every_project_and_a_projects_own_answer_is_the_exception(
        tmp_path: Path, general: bool, own: bool | None, copied: bool) -> None:
    data_root = tmp_path / "records"
    data_root.mkdir()
    kitchen = make_repo(tmp_path / "kitchen")
    folders = [("demo-kitchen", str(kitchen))]
    if own is not None:
        gitmirror.set_project(data_root, "demo-kitchen", own)

    assert gitmirror.on_for(gitmirror.choices(data_root), "demo-kitchen", general) is copied
    assert gitmirror.any_on(data_root, general, ["demo-kitchen"]) is copied
    turns = gitmirror.sync_all(data_root, folders, general=general, now=T0)

    assert len(turns) == (1 if copied else 0)
    assert mirror_of(data_root, kitchen).exists() is copied
    [row] = gitmirror.overview(data_root, folders, general=general, now=T0)["mirrors"]
    assert row["members"] == [{"project": "demo-kitchen", "own": own, "on": copied}] and row["copied"] is copied


def test_changing_the_setting_leaves_each_projects_own_answer_and_a_reset_follows_the_setting_again(tmp_path: Path) -> None:
    data_root = tmp_path / "records"
    data_root.mkdir()
    kitchen, notes, shop = (make_repo(tmp_path / n) for n in ("kitchen", "notes", "shop"))
    folders = [("demo-kitchen", str(kitchen)), ("demo-notes", str(notes)), ("demo-shop", str(shop))]
    root = gitmirror.mirror_root_for(data_root)
    copied = lambda turns: sorted(Path(t.source).parent.name for t in turns)  # noqa: E731

    # Off for all, then one is turned on by hand: only that one.
    assert gitmirror.choices(data_root) == {}
    gitmirror.set_project(data_root, "demo-notes", True)
    assert copied(gitmirror.sync_all(data_root, folders, general=False, now=T0)) == ["notes"]
    assert [p.name for p in root.iterdir() if p.is_dir()] == [mirror_of(data_root, notes).name]
    # On for all, then one is excluded: the rest, and the one turned on before stays on.
    gitmirror.set_project(data_root, "demo-shop", False)
    assert gitmirror.choices(data_root) == {"demo-notes": True, "demo-shop": False}
    assert copied(gitmirror.sync_all(data_root, folders, general=True, now=T0 + 900)) == ["kitchen", "notes"]
    # Back to off for all: the own answers are as they were; what was copied stays on the disk.
    newer = commit(kitchen, "after it went off")
    assert copied(gitmirror.sync_all(data_root, folders, general=False, now=T0 + 1800)) == ["notes"]
    assert gitmirror.choices(data_root) == {"demo-notes": True, "demo-shop": False}
    assert heads(mirror_of(data_root, kitchen))["main"] != newer
    # A reset takes the answer away; the others stay (persisted in unified settings.json["projects"]).
    assert gitmirror.set_project(data_root, "demo-notes", None) == {"demo-shop": False}
    assert json.loads((data_root / "settings.json").read_text(encoding="utf-8"))["projects"] == {
        "demo-shop": {"git_backup": False},
    }
    assert not (data_root / gitmirror.CHOICES_FILE).exists()
    assert gitmirror.sync_all(data_root, folders, general=False, now=T0 + 2700) == []
    assert copied(gitmirror.sync_all(data_root, folders, general=True, now=T0 + 3600)) == ["kitchen", "notes"]
    # Legacy git_backup.json is migrated cleanly into settings.json["projects"][code]["git_backup"].
    (data_root / gitmirror.CHOICES_FILE).write_text(json.dumps({"projects": {"demo-notes": True}}), encoding="utf-8")
    assert gitmirror.choices(data_root) == {"demo-notes": True, "demo-shop": False}
    assert gitmirror.migrate_legacy_choices(data_root) is True
    assert not (data_root / gitmirror.CHOICES_FILE).exists()
    assert gitmirror.choices(data_root) == {"demo-notes": True, "demo-shop": False}
    # A file that cannot be read holds no answer: every project follows the setting.
    (data_root / "settings.json").write_text("{ not json", encoding="utf-8")
    assert gitmirror.choices(data_root) == {}
    assert copied(gitmirror.sync_all(data_root, folders, general=True, now=T0 + 4500)) == ["kitchen", "notes", "shop"]


# ---------------------------------------------------------------------------
# In the server: the setting, the loop, the check-up, the routes
# ---------------------------------------------------------------------------

def test_the_mirror_is_a_setting_that_is_off_until_the_operator_turns_it_on() -> None:
    from backend import app_settings
    specs = {s.key: s for s in app_settings.SPECS}
    assert specs["mirror.enabled"].type == "bool" and specs["mirror.enabled"].default is False
    assert specs["mirror.enabled"].label == "Git backup"
    assert specs["mirror.every_minutes"].default == 15 and specs["mirror.every_minutes"].unit == "min"
    assert "<data folder>/git-backup/" in specs["mirror.enabled"].description and "-mirrors" not in specs["mirror.enabled"].description
    assert f"{gitmirror.KEPT_DAYS} days" in specs["mirror.enabled"].description


def test_the_servers_loop_copies_what_the_setting_and_the_projects_own_answers_say(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from backend import app_settings, server

    data_root = tmp_path / "records"
    data_root.mkdir()
    work = make_repo(tmp_path / "work")
    _connect(data_root, ("demo-kitchen", work))
    monkeypatch.setattr(gitmirror, "TICK_SECONDS", 0.02)
    app = SimpleNamespace(state=SimpleNamespace(store=SimpleNamespace(data_root=data_root)))
    made = mirror_of(data_root, work)

    async def some_ticks() -> None:
        task = asyncio.create_task(server._mirror_loop(app))  # type: ignore[arg-type]
        await asyncio.sleep(0.4)
        assert not made.exists()                       # off: nothing is made, however long it runs
        gitmirror.set_project(data_root, "demo-kitchen", False)
        app_settings.save(data_root, {"mirror.enabled": True})
        await asyncio.sleep(0.4)
        assert not made.exists()                       # on for all, and this project is the exception
        gitmirror.set_project(data_root, "demo-kitchen", None)
        for _ in range(200):
            await asyncio.sleep(0.05)
            if gitmirror.read_state(made).get("ok_at"):
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(some_ticks())
    assert set(heads(made)) == {"main"}
    assert gitmirror.read_state(made)["error"] == ""


def test_the_check_up_says_nothing_while_nothing_is_on_and_names_each_mirror_that_is(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from backend import app_settings, checkup

    data_root = tmp_path / "records"
    data_root.mkdir()
    work = make_repo(tmp_path / "work")
    second_folder = tmp_path / "work-second"
    git(work, "worktree", "add", "--quiet", "-b", "feat/x", str(second_folder), "main")
    _connect(data_root, ("demo-north", work), ("demo-south", second_folder), ("demo-shop", tmp_path / "not-there"))
    store: Any = SimpleNamespace(data_root=data_root)

    assert checkup.mirror(store, T0) == []
    # Off for all, with the second project of a shared repository turned on by hand: the check-up
    # speaks of that mirror, under the name of the project that asked for it.
    gitmirror.set_project(data_root, "demo-south", True)
    [only] = checkup.mirror(store, T0)
    assert only["reason"] == "mirror.none" and only["title"] == "No git backup yet: demo-south"
    app_settings.save(data_root, {"mirror.enabled": True})
    # On, before the first turn: a note for the repository, a concern for the folder that is gone.
    first = {f["reason"] or f["id"]: f for f in checkup.mirror(store, T0)}
    assert first["mirror.none"]["status"] == "note" and first["mirror.folder_missing"]["status"] == "concern"
    assert first["mirror.none"]["title"] == "No git backup yet: demo-north, demo-south"
    assert os.path.normcase(str(tmp_path / "not-there")) in os.path.normcase(first["mirror.folder_missing"]["evidence"])

    gitmirror.sync_all(data_root, checkup._folders(store), general=True, now=T0)
    place = str(mirror_of(data_root, work))
    [fine] = [f for f in checkup.mirror(store, T0 + 600) if f["id"] == "mirror" and not f["reason"]]
    assert fine["status"] == "ok" and fine["title"] == "Git backup runs"
    assert place in fine["evidence"] and " MB" in fine["evidence"]
    assert "demo-north, demo-south: 2 branches, the last good copy 10 min ago, 0 kept versions" in fine["evidence"]
    # More than an hour without a good turn is a concern, with the reason on record.
    [late] = [f for f in checkup.mirror(store, T0 + 3700) if f["reason"] == "mirror.behind"]
    assert late["status"] == "concern" and "61 min ago" in late["evidence"] and place in late["evidence"]
    # A last turn that failed is a concern at once, with its error — here the clock went back after a good turn.
    gitmirror.sync_all(data_root, checkup._folders(store), general=True, now=T0 + 3800)
    assert [f["title"] for f in checkup.mirror(store, T0 + 3801) if f["id"] == "mirror" and not f["reason"]] == ["Git backup runs"]
    gitmirror.sync_all(data_root, checkup._folders(store), general=True, now=T0 + 3700)
    told = checkup.mirror(store, T0 + 3700)
    assert not [f for f in told if f["id"] == "mirror" and not f["reason"]]
    [wrong] = [f for f in told if f["reason"] == "mirror.behind"]
    assert wrong["status"] == "concern" and "the clock is behind this mirror's record" in wrong["evidence"]
    # The whole check-up carries it, with its recipe.
    whole = checkup.run(store, cwd=str(work), now=T0 + 3700)
    served = next(f for f in whole["findings"] if f["reason"] == "mirror.behind")
    assert "Do not delete or change anything in the mirror folder" in served["recipe"]


def _a_good_copy(state: dict[str, Any]) -> dict[str, Any]:
    return state


def _older_than_an_hour(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "ok_at": T0 - 3700, "tried_at": T0 - 3700, "clock_max": T0 - 3700}


def _the_clock_went_back_and_no_turn_since(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "ok_at": T0 + 100, "tried_at": T0 + 100, "clock_max": T0 + 100}


def _a_turn_that_did_not_finish(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "running_at": T0 - 60, "tried_at": T0 - 60}


def _a_last_turn_that_failed(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "tried_at": T0 - 30, "error": "git fetch failed: could not read"}


def _a_turn_made_with_the_clock_behind(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "clock_max": T0 + 5000, "error": "the clock is behind this mirror's record"}


def _no_good_turn_yet(state: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in state.items() if k != "ok_at"} | {"error": "git did not answer in 120 s"}


def _a_first_turn_that_did_not_finish(state: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in state.items() if k != "ok_at"} | {"running_at": T0 - 60}


def _another_repositorys_record(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "source": "/demo/elsewhere/.git"}


@pytest.mark.parametrize("on_by", ["the setting", "the project's own answer"])
@pytest.mark.parametrize("case", [
    _a_good_copy, _older_than_an_hour, _the_clock_went_back_and_no_turn_since, _a_turn_that_did_not_finish,
    _a_last_turn_that_failed, _a_turn_made_with_the_clock_behind, _no_good_turn_yet,
    _a_first_turn_that_did_not_finish, _another_repositorys_record,
], ids=lambda f: f.__name__.strip("_"))
def test_fresh_the_check_up_and_the_route_never_say_different_things(tmp_path: Path, case: Any, on_by: str) -> None:
    from types import SimpleNamespace

    from backend import app_settings, checkup

    data_root = tmp_path / "records"
    data_root.mkdir()
    work = make_repo(tmp_path / "work")
    _connect(data_root, ("demo-kitchen", work))
    store: Any = SimpleNamespace(data_root=data_root)
    if on_by == "the setting":
        app_settings.save(data_root, {"mirror.enabled": True})
    else:
        gitmirror.set_project(data_root, "demo-kitchen", True)
    general = on_by == "the setting"
    place = mirror_of(data_root, work)
    tip = git(work, "rev-parse", "main")
    gitmirror.sync_all(data_root, checkup._folders(store), general=general, now=T0 - 600)
    gitmirror.atomic_write_json(place / gitmirror.STATE_FILE, case(gitmirror.read_state(place)))

    answer = fresh(work, place, tip, T0)
    [row] = gitmirror.overview(data_root, checkup._folders(store), general=general, now=T0)["mirrors"]
    [line] = checkup.mirror(store, T0)

    assert row["current"] is answer[0]
    if answer[0]:
        assert case is _a_good_copy and row["why"] == "" and (line["status"], line["title"]) == ("ok", "Git backup runs")
        return
    assert case is not _a_good_copy and row["why"] == answer[1]
    if answer[1] == gitmirror.NO_GOOD_TURN:
        assert line["status"] == "note" and line["title"] == "No git backup yet: demo-kitchen"
    else:
        assert line["status"] == "concern" and line["title"] == "The git backup is behind: demo-kitchen"
        assert answer[1] in line["evidence"]
    # While a turn holds the mirror, all three say so: no, a turn is running — and the check-up neither "runs" nor alarms.
    with file_safety.acquire_flock(gitmirror.lock_path(place)):
        assert fresh(work, place, tip, T0) == (False, gitmirror.RUNNING)
        [busy] = gitmirror.overview(data_root, checkup._folders(store), general=general, now=T0)["mirrors"]
        assert (busy["current"], busy["why"]) == (False, gitmirror.RUNNING)
        [told] = checkup.mirror(store, T0)
        assert told["status"] == "note" and told["title"] == "A git backup turn is running: demo-kitchen"


def test_a_turn_that_ends_while_a_mirror_is_being_shown_cannot_leave_an_answer_sewn_from_two_records(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from backend import app_settings, checkup

    data_root = tmp_path / "records"
    data_root.mkdir()
    work = make_repo(tmp_path / "work")
    _connect(data_root, ("demo-kitchen", work))
    app_settings.save(data_root, {"mirror.enabled": True})
    store: Any = SimpleNamespace(data_root=data_root)
    place = mirror_of(data_root, work)
    gitmirror.sync_all(data_root, checkup._folders(store), general=True, now=T0 - 4000)
    failed = {**gitmirror.read_state(place), "tried_at": T0 - 30, "error": "invented: the fetch failed"}
    gitmirror.atomic_write_json(place / gitmirror.STATE_FILE, failed)
    real = gitmirror.read_state
    reads: list[Path] = []

    def read_then_a_turn_ends(mirror: Path) -> dict[str, Any]:
        # The reader has its record; right behind it a good turn writes a new one.
        state = real(mirror)
        reads.append(mirror)
        gitmirror.atomic_write_json(mirror / gitmirror.STATE_FILE, {**state, "ok_at": T0 - 10, "tried_at": T0 - 10, "error": ""})
        return state

    monkeypatch.setattr(gitmirror, "read_state", read_then_a_turn_ends)
    [row] = gitmirror.overview(data_root, checkup._folders(store), general=True, now=T0)["mirrors"]
    monkeypatch.setattr(gitmirror, "read_state", real)

    # One reading for the row, and every figure of the row is that record's: the failed one, whole.
    assert reads == [place]
    assert (row["current"], row["why"]) == (False, "the mirror's last good turn was 66 min ago")
    assert (row["ok_at"], row["behind_seconds"], row["error"]) == (T0 - 4000, 4000, "invented: the fetch failed")
    # The check-up's line is made of one reading too: never "runs" beside an age of an hour.
    gitmirror.atomic_write_json(place / gitmirror.STATE_FILE, failed)
    monkeypatch.setattr(gitmirror, "read_state", read_then_a_turn_ends)
    [line] = checkup.mirror(store, T0)
    monkeypatch.setattr(gitmirror, "read_state", real)
    assert line["status"] == "concern" and "66 min ago" in line["evidence"] and "invented: the fetch failed" in line["evidence"]
    # The next look reads the new record, whole: current, a few seconds old, no error.
    [after] = gitmirror.overview(data_root, checkup._folders(store), general=True, now=T0)["mirrors"]
    assert (after["current"], after["why"], after["behind_seconds"], after["error"]) == (True, "", 10, "")
    [fine] = checkup.mirror(store, T0)
    assert (fine["status"], fine["title"]) == ("ok", "Git backup runs") and "0 min ago" in fine["evidence"]


def test_the_routes_list_each_mirror_and_set_a_projects_own_answer(client, data_root: Path, tmp_path: Path) -> None:  # noqa: ANN001
    from types import SimpleNamespace

    from backend import app_settings, checkup

    work = make_repo(tmp_path / "work")
    git(work, "branch", "batch/gone", "main")
    _connect(data_root, ("demo-kitchen", work))
    folders = checkup._folders(SimpleNamespace(data_root=data_root))  # type: ignore[arg-type]
    off = client.get("/api/mirror").json()
    assert off["enabled"] is False and off["every_minutes"] == 15 and off["kept_days"] == 30 and off["former"] == []
    assert off["mirrors"][0]["exists"] is False and off["mirrors"][0]["behind_seconds"] is None
    assert off["mirrors"][0]["members"] == [{"project": "demo-kitchen", "own": None, "on": False}] and off["total_bytes"] == 0

    # The project's own answer: the operator's page sets it; a wrong body, an unknown project and an agent are refused.
    assert client.post("/api/mirror/projects/demo-kitchen", json={"enabled": "yes"}).status_code == 422
    assert client.post("/api/mirror/projects/demo-kitchen", json={}).status_code == 422
    assert client.post("/api/mirror/projects/no-such-project", json={"enabled": True}).status_code == 404
    refused = client.post("/api/mirror/projects/demo-kitchen", json={"enabled": True, "agent_id": "ag-00000001"})
    assert refused.status_code == 422 and "operator" in refused.text and gitmirror.choices(data_root) == {}
    turned = client.post("/api/mirror/projects/demo-kitchen", json={"enabled": True})
    assert turned.status_code == 200 and turned.json()["mirrors"][0]["members"][0] == {"project": "demo-kitchen", "own": True, "on": True}
    assert gitmirror.choices(data_root) == {"demo-kitchen": True}
    # Null follows the setting again: off for all, so off; then on for all, so on, with no answer of its own.
    back = client.post("/api/mirror/projects/demo-kitchen", json={"enabled": None}).json()
    assert back["mirrors"][0]["members"][0] == {"project": "demo-kitchen", "own": None, "on": False} and gitmirror.choices(data_root) == {}
    app_settings.save(data_root, {"mirror.enabled": True})
    assert client.get("/api/mirror").json()["mirrors"][0]["members"][0]["on"] is True
    gitmirror.sync_all(data_root, folders, general=True)
    git(work, "branch", "-D", "batch/gone")
    gitmirror.sync_all(data_root, folders, general=True)

    body = client.get("/api/mirror").json()
    assert body["enabled"] is True and body["root"] == str(gitmirror.mirror_root_for(data_root))
    [row] = body["mirrors"]
    assert row["members"][0]["project"] == "demo-kitchen" and row["exists"] and row["error"] == "" and row["branches"] == 1
    assert row["mirror"] == str(mirror_of(data_root, work)) and row["copied"] is True
    assert (row["current"], row["why"]) == (True, "")
    assert row["bytes"] > 0 and row["behind_seconds"] < 60 and body["total_bytes"] == row["bytes"]
    [aside] = row["kept"]
    assert aside["branch"] == "batch/gone" and aside["alive_as"] == ["main"]
    assert [d.returncode for d in restore(aside)] == [0, 0]
    [restored] = restored_branches(work)
    assert git(work, "rev-parse", restored) == aside["sha"]


def test_nothing_that_publishes_knows_the_mirror() -> None:
    """The mirror holds every branch's history as it is; publishing works from the repository alone.

    Its scripts never name the mirror's folder or its variable, and nothing
    in the mirror's engine pushes or names a remote.
    """
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    for name in ("publish-ci.sh", "publish_policy.py", "publish_registry.py", "publish_surface.py", "release.sh"):
        script = scripts / name
        if not script.is_file():          # the published tree may carry fewer of them
            continue
        text = script.read_text(encoding="utf-8")
        assert "SP_MIRROR_ROOT" not in text and "-mirrors" not in text and "gitmirror" not in text, name
    engine = Path(gitmirror.__file__).read_text(encoding="utf-8")
    code = "\n".join(line for line in engine.splitlines() if not line.lstrip().startswith(("#", '"', "*")))
    assert '"push"' not in code and '"remote"' not in code and "set-url" not in code


def test_fresh_locked_uses_same_checks_under_already_held_mirror_lock(repo: Path, mirror: Path) -> None:
    """A caller holding gitmirror.lock_path(mirror) checks freshness via fresh_locked without deadlocking."""
    source_git = (repo / ".git").resolve()
    other_git = (make_repo(repo.parent / "other-foreign") / ".git").resolve()
    sha = side(repo, "topic", "locked-check")
    assert sync(repo, mirror, T0).error == ""

    with file_safety.acquire_flock(gitmirror.lock_path(mirror), timeout_s=0):
        # Regular fresh() sees the lock is busy, while fresh_locked() evaluates under the held lock.
        assert gitmirror.fresh(mirror, sha, source_git, now=T0 + 60) == (False, gitmirror.RUNNING)
        ok, ref = gitmirror.fresh_locked(mirror, sha, source_git, now=T0 + 60)
        assert ok is True and ref == "refs/heads/topic"

        # Stale, clock-back, foreign source, and missing version still fail identically.
        stale_ok, stale_why = gitmirror.fresh_locked(mirror, sha, source_git, now=T0 + gitmirror.STALE_SECONDS + 1)
        assert stale_ok is False and "min ago" in stale_why

        back_ok, back_why = gitmirror.fresh_locked(mirror, sha, source_git, now=T0 - 1)
        assert back_ok is False and "clock" in back_why

        foreign_ok, foreign_why = gitmirror.fresh_locked(mirror, sha, other_git, now=T0 + 60)
        assert foreign_ok is False and "not this repository" in foreign_why

        missing_ok, _ = gitmirror.fresh_locked(mirror, "0" * 40, source_git, now=T0 + 60)
        assert missing_ok is False

    # Missing mirror answers NO_MIRROR without creating a lock file.
    absent = mirror.parent / "absent.git"
    assert gitmirror.fresh_locked(absent, sha, source_git, now=T0 + 60) == (False, gitmirror.NO_MIRROR)
    assert not gitmirror.lock_path(absent).exists()


# ---------------------------------------------------------------------------
# Round 8: filesystem-upward ownership rule (separate-git-dir, special paths,
# submodules, foreign repos, unreadable/broken ancestors, generative check)
# ---------------------------------------------------------------------------

def _rmtree_readonly(path: Path) -> None:
    """Remove a directory tree that may contain read-only Git objects (Windows PermissionError)."""
    import shutil
    import stat

    def _clear_ro(func: Any, target: str, _exc: Any) -> None:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(target)

    for root, dirs, files in os.walk(path, topdown=False):
        for name in files:
            target = os.path.join(root, name)
            if not os.path.islink(target):
                os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        for name in dirs:
            target = os.path.join(root, name)
            if not os.path.islink(target):
                os.chmod(target, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_ro)
    else:
        shutil.rmtree(path, onerror=_clear_ro)


def _assert_place_refused_everywhere(
    scratch: Path,
    source_git: Path,
    connected_folder: Path,
    data_root: Path,
    sha: str,
) -> None:
    """For any place inside ``source_git`` (or unreadable): targets, sync_all, direct sync, fresh, and fresh_locked all refuse."""
    import shutil

    data_root.mkdir(parents=True, exist_ok=True)
    folders = [("demo-kitchen", str(connected_folder))]
    [target] = gitmirror.targets(data_root, folders)
    assert target.refused, f"expected targets.refused for {data_root} vs {source_git}"

    [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
    assert turn.error == target.refused
    assert not (data_root / gitmirror.FOLDER).exists()

    direct_mirror = data_root / gitmirror.FOLDER / "direct.git"
    direct_turn = gitmirror.sync(source_git, direct_mirror, now=T0)
    assert direct_turn.error
    assert not direct_mirror.exists() and not gitmirror.lock_path(direct_mirror).exists()

    # Even a valid, freshly synced mirror moved into the refused place must be rejected by fresh and fresh_locked
    # without touching a .lock file inside the refused place.
    outside = scratch / "valid-outside.git"
    if not (outside / "HEAD").is_file():
        ok_turn = gitmirror.sync(source_git, outside, now=T0)
        assert ok_turn.error == ""
    assert gitmirror.fresh(outside, sha, source_git, now=T0 + 60)[0] is True

    moved = data_root / gitmirror.FOLDER / "moved.git"
    moved.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(outside, moved)
    assert gitmirror.fresh(moved, sha, source_git, now=T0 + 60)[0] is False
    assert not gitmirror.lock_path(moved).exists()
    assert gitmirror.fresh_locked(moved, sha, source_git, now=T0 + 60)[0] is False
    _rmtree_readonly(data_root / gitmirror.FOLDER)


def test_separate_git_dir_and_its_linked_worktree_refuse_copies_everywhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    store = tmp_path / "store"
    separate = tmp_path / "separate"
    subprocess.run(["git", "init", "--quiet", "-b", "main", "--separate-git-dir", str(store), str(separate)], env=ENV, check=True)
    sha = commit(separate, "first")
    source_git = store.resolve()

    # 1. Exact case: separate work tree with .git file pointing at store (git worktree list omits it).
    _assert_place_refused_everywhere(tmp_path / "sc1", source_git, separate, separate / "data", sha)
    # 2. Nested inside separate.
    _assert_place_refused_everywhere(tmp_path / "sc2", source_git, separate, separate / "a" / "b" / "data", sha)
    # 3. Inside the separate git store itself.
    _assert_place_refused_everywhere(tmp_path / "sc3", source_git, separate, store / "data", sha)
    # 4. A linked worktree created from the separate-git-dir repository.
    linked = tmp_path / "linked-from-separate"
    git(separate, "worktree", "add", "--quiet", "-b", "feat", str(linked))
    _assert_place_refused_everywhere(tmp_path / "sc4", source_git, linked, linked / "sub" / "data", sha)
    # 4b. Direct check when source_git is one linked worktree's gitdir and mirror is inside a sibling linked worktree
    # (neither gitdir is inside the other; only commondir links them).
    linked2 = tmp_path / "linked-from-separate-2"
    git(separate, "worktree", "add", "--quiet", "-b", "feat2", str(linked2))
    wt1_gitdir = (store / "worktrees" / linked.name).resolve()
    with pytest.raises(gitmirror.MirrorError, match="inside the repository it copies"):
        gitmirror._check_ancestors_against_source(linked2 / "data" / "git-backup" / "demo.git", wt1_gitdir)

    # 5. Outside separate and store is allowed.
    outside_data = tmp_path / "outside-records"
    outside_data.mkdir()
    [ok_target] = gitmirror.targets(outside_data, [("demo-kitchen", str(separate))])
    assert ok_target.refused == ""
    [ok_turn] = gitmirror.sync_all(outside_data, [("demo-kitchen", str(separate))], general=True, now=T0)
    assert ok_turn.error == "" and ok_target.mirror is not None
    assert gitmirror.fresh(ok_target.mirror, sha, source_git, now=T0 + 60)[0] is True


# Windows forbids control characters and trailing spaces in filenames, and macOS APFS (like Windows)
# rejects raw non-UTF-8 byte filenames; Linux exercises the raw non-UTF-8 byte paths.
_WEIRD_WORKTREE_NAMES: list[tuple[str, str]] = [
    ("u2028", "two\u2028lines"),
    ("u2029", "two\u2029lines"),
    *(
        [
            ("lf", "two\nlines"),
            ("cr", "two\rcr"),
            ("tab", "two\ttabs"),
            ("trailing-space", "trail "),
        ]
        if os.name == "posix"
        else []
    ),
    *(
        [("non-utf8", os.fsdecode(b"bad\x80dir"))]
        if sys.platform.startswith("linux")
        else []
    ),
]


@pytest.mark.parametrize(("label", "wt_name"), _WEIRD_WORKTREE_NAMES, ids=[x[0] for x in _WEIRD_WORKTREE_NAMES])
def test_worktree_names_with_special_characters_refuse_copies_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str, wt_name: str
) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    main = make_repo(tmp_path / "main")
    sha = git(main, "rev-parse", "HEAD")
    source_git = (main / ".git").resolve()

    wt = tmp_path / wt_name
    git(main, "worktree", "add", "--quiet", "-b", f"branch-{label}", str(wt))
    listed = gitmirror.work_folders(source_git)
    assert any(os.path.samefile(p, wt) for p in listed if p.exists()), f"{label} missing from work_folders: {listed!r}"

    _assert_place_refused_everywhere(tmp_path / f"sc-{label}", source_git, wt, wt / "data", sha)


_SPECIAL_STORE_NAMES: list[tuple[str, str]] = (
    [
        ("lf-store", "store\nlf"),
        ("trailing-space-store", "store "),
        *([("non-utf8-store", os.fsdecode(b"store\x80dir"))] if sys.platform.startswith("linux") else []),
    ]
    if os.name == "posix"
    else [("plain-store", "store-plain")]
)


@pytest.mark.parametrize(("label", "store_name"), _SPECIAL_STORE_NAMES, ids=[x[0] for x in _SPECIAL_STORE_NAMES])
def test_separate_git_dir_with_special_store_path_refuses_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str, store_name: str
) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    store = tmp_path / store_name
    separate = tmp_path / f"work-{label}"
    subprocess.run(["git", "init", "--quiet", "-b", "main", "--separate-git-dir", str(store), str(separate)], env=ENV, check=True)
    sha = commit(separate, "first")
    source_git = store.resolve()
    assert gitmirror.common_dir(separate) == source_git
    _assert_place_refused_everywhere(tmp_path / f"sc-{label}", source_git, separate, separate / "data", sha)


def test_submodule_refuses_copies_in_both_directions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    upstream = make_repo(tmp_path / "sub-upstream")
    parent = make_repo(tmp_path / "parent")
    subprocess.run(
        ["git", "-C", str(parent), "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(upstream), "sub"],
        env=ENV,
        check=True,
    )
    git(parent, "commit", "--quiet", "-m", "add submodule")

    parent_git = (parent / ".git").resolve()
    parent_sha = git(parent, "rev-parse", "HEAD")
    sub = parent / "sub"
    sub_git = gitmirror.common_dir(sub)
    assert sub_git is not None
    sub_sha = git(sub, "rev-parse", "HEAD")

    # 1. Source is the superproject, data_root is inside its submodule.
    _assert_place_refused_everywhere(tmp_path / "sc-parent-in-sub", parent_git, parent, sub / "data", parent_sha)
    # 2. Source is the submodule, data_root is inside the submodule itself.
    _assert_place_refused_everywhere(tmp_path / "sc-sub-in-sub", sub_git, sub, sub / "data", sub_sha)
    # 3. Source is the submodule, data_root is inside the superproject that holds .git/modules/sub.
    _assert_place_refused_everywhere(tmp_path / "sc-sub-in-parent", sub_git, sub, parent / "data", sub_sha)


def test_data_root_inside_a_foreign_repository_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    source_work = make_repo(tmp_path / "source-work")
    foreign_work = make_repo(tmp_path / "foreign-work")
    sha = git(source_work, "rev-parse", "HEAD")
    source_git = (source_work / ".git").resolve()

    data_root = foreign_work / "nested" / "records"
    data_root.mkdir(parents=True)
    folders = [("demo-kitchen", str(source_work))]
    [target] = gitmirror.targets(data_root, folders)
    assert target.refused == "" and target.mirror is not None

    [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
    assert turn.error == ""
    assert gitmirror.fresh(target.mirror, sha, source_git, now=T0 + 60)[0] is True
    with file_safety.acquire_flock(gitmirror.lock_path(target.mirror), timeout_s=1):
        assert gitmirror.fresh_locked(target.mirror, sha, source_git, now=T0 + 60)[0] is True


def test_unreadable_ancestor_broken_dot_git_and_symlink_loop_refuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    work = make_repo(tmp_path / "work")
    source_git = (work / ".git").resolve()
    sha = git(work, "rev-parse", "HEAD")

    outside = tmp_path / "good.git"
    assert gitmirror.sync(source_git, outside, now=T0).error == ""

    # 1. Broken .git files in an ancestor directory: unknown ownership => refusal.
    for label, content in [("garbage", "not a gitdir\n"), ("missing-target", "gitdir: /no/such/place/ever\n"), ("empty", "")]:
        holder = tmp_path / f"broken-{label}"
        holder.mkdir()
        (holder / ".git").write_text(content, encoding="utf-8")
        mirror_p = holder / "records" / "git-backup" / "demo.git"
        assert gitmirror.sync(source_git, mirror_p, now=T0).error != ""
        assert not mirror_p.exists()
        with pytest.raises(gitmirror.MirrorError):
            gitmirror.check_place(mirror_p, source_git, None)

    # 2. Symlink loop along mirror path, and .git as a symlink to source_git or to a loop (POSIX).
    if os.name == "posix":
        loop_a = tmp_path / "loop-a"
        loop_b = tmp_path / "loop-b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        assert gitmirror.sync(source_git, loop_a / "demo.git", now=T0).error != ""

        link_repo = tmp_path / "link-repo"
        link_repo.mkdir()
        (link_repo / ".git").symlink_to(source_git, target_is_directory=True)
        _assert_place_refused_everywhere(tmp_path / "sc-link-dotgit", source_git, work, link_repo / "data", sha)

        link_loop_repo = tmp_path / "link-loop-repo"
        link_loop_repo.mkdir()
        (link_loop_repo / ".git").symlink_to(loop_a)
        assert gitmirror.sync(source_git, link_loop_repo / "data" / "git-backup" / "demo.git", now=T0).error != ""

        # 3. Unreadable / unsearchable ancestor directory (when not running as root).
        if os.geteuid() != 0:
            blocked = tmp_path / "blocked"
            inner = blocked / "sub"
            inner.mkdir(parents=True)
            os.chmod(blocked, 0o000)
            try:
                blocked_mirror = inner / "demo.git"
                assert gitmirror.sync(source_git, blocked_mirror, now=T0).error != ""
                with pytest.raises(gitmirror.MirrorError):
                    gitmirror.check_place(blocked_mirror, source_git, None)
                assert gitmirror.fresh_locked(blocked_mirror, sha, source_git, now=T0 + 60)[0] is False
            finally:
                os.chmod(blocked, 0o755)


def test_random_repository_trees_and_mirror_depths_enforce_place_invariant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import random

    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    rng = random.Random(20261217)

    # Build one of every repository layout on real git.
    reg = make_repo(tmp_path / "reg")
    wt_plain = tmp_path / "reg-wt"
    git(reg, "worktree", "add", "--quiet", "-b", "wt-plain", str(wt_plain))
    wt_special = tmp_path / ("reg\u2028wt" if os.name != "posix" else "reg\nwt")
    git(reg, "worktree", "add", "--quiet", "-b", "wt-special", str(wt_special))

    sep_store = tmp_path / "sep-store"
    sep_work = tmp_path / "sep-work"
    subprocess.run(["git", "init", "--quiet", "-b", "main", "--separate-git-dir", str(sep_store), str(sep_work)], env=ENV, check=True)
    sep_sha = commit(sep_work, "sep")
    sep_wt = tmp_path / "sep-wt"
    git(sep_work, "worktree", "add", "--quiet", "-b", "sep-wt", str(sep_wt))

    bare = tmp_path / "bare.git"
    subprocess.run(["git", "clone", "--quiet", "--bare", str(reg), str(bare)], env=ENV, check=True)
    sub_up = make_repo(tmp_path / "gen-sub-up")
    sub_parent = make_repo(tmp_path / "gen-sub-parent")
    subprocess.run(
        ["git", "-C", str(sub_parent), "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(sub_up), "sub"],
        env=ENV,
        check=True,
    )
    git(sub_parent, "commit", "--quiet", "-m", "add sub")
    sub_parent_sha = git(sub_parent, "rev-parse", "HEAD")
    sub_dir = sub_parent / "sub"
    sub_git = gitmirror.common_dir(sub_dir)
    assert sub_git is not None
    sub_sha = git(sub_dir, "rev-parse", "HEAD")

    foreign = make_repo(tmp_path / "foreign")
    reg_sha = git(reg, "rev-parse", "HEAD")

    sub_names = ["a", "deep", "sub\u2028dir", *(["sub\nline", "trail "] if os.name == "posix" else [])]
    cases: list[tuple[str, Path, Path, Path, str, bool]] = [
        ("reg-main", (reg / ".git").resolve(), reg, reg, reg_sha, True),
        ("reg-wt", (reg / ".git").resolve(), wt_plain, wt_plain, reg_sha, True),
        ("reg-wt-special", (reg / ".git").resolve(), wt_special, wt_special, reg_sha, True),
        ("sep-work", sep_store.resolve(), sep_work, sep_work, sep_sha, True),
        ("sep-store", sep_store.resolve(), sep_work, sep_store, sep_sha, True),
        ("sep-wt", sep_store.resolve(), sep_wt, sep_wt, sep_sha, True),
        ("sub-parent-in-sub", (sub_parent / ".git").resolve(), sub_parent, sub_dir, sub_parent_sha, True),
        ("sub-in-parent", sub_git, sub_dir, sub_parent, sub_sha, True),
        ("bare-inside", bare.resolve(), bare, bare, reg_sha, True),
        ("foreign-for-reg", (reg / ".git").resolve(), reg, foreign, reg_sha, False),
        ("foreign-for-sep", sep_store.resolve(), sep_work, foreign, sep_sha, False),
    ]

    for idx, (label, source_git, connected, root_base, sha, must_refuse) in enumerate(cases):
        depth = rng.randint(0, 3)
        parts = [rng.choice(sub_names) for _ in range(depth)]
        data_root = root_base.joinpath(*parts, f"data-{idx}")
        if must_refuse:
            _assert_place_refused_everywhere(tmp_path / f"gen-sc-{idx}", source_git, connected, data_root, sha)
        else:
            data_root.mkdir(parents=True, exist_ok=True)
            [target] = gitmirror.targets(data_root, [("demo-kitchen", str(connected))])
            assert target.refused == "", f"{label} unexpectedly refused: {target.refused}"
            [turn] = gitmirror.sync_all(data_root, [("demo-kitchen", str(connected))], general=True, now=T0)
            assert turn.error == "" and target.mirror is not None
            assert gitmirror.fresh(target.mirror, sha, source_git, now=T0 + 60)[0] is True


@pytest.mark.parametrize("by", ["setting", "env"])
@pytest.mark.parametrize(
    ("case", "allowed"),
    [
        ("own-link-to-outside", False),
        ("sub-of-own-link-to-outside", False),
        ("records-link-to-outside", False),
        ("outside-directly-while-own-is-link", True),
        ("real-own-folder", True),
    ]
    if os.name == "posix"
    else [("real-own-folder", True)],
)
def test_place_x_consumer_table_agrees_on_unresolved_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by: str, case: str, allowed: bool
) -> None:
    """Every consumer (POST /api/settings, GET /api/mirror with/without repos, checkup, sync_all) gives one answer."""
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from backend import app_settings, checkup
    from backend.server import create_app

    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    data_root = tmp_path / "records"
    (data_root / "projects").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    if case in ("own-link-to-outside", "sub-of-own-link-to-outside", "outside-directly-while-own-is-link"):
        (data_root / "git-backup").symlink_to(outside, target_is_directory=True)
    elif case == "records-link-to-outside":
        (data_root / "projects" / "escape").symlink_to(outside, target_is_directory=True)
    elif case == "real-own-folder":
        (data_root / "git-backup").mkdir()

    chosen_path = {
        "own-link-to-outside": data_root / "git-backup",
        "sub-of-own-link-to-outside": data_root / "git-backup" / "sub",
        "records-link-to-outside": data_root / "projects" / "escape",
        "outside-directly-while-own-is-link": outside,
        "real-own-folder": data_root / "git-backup",
    }[case]
    chosen_str = str(chosen_path)

    app_settings.save(data_root, {"mirror.enabled": True})
    client = TestClient(create_app(data_root=data_root), base_url="http://127.0.0.1:8123")

    if by == "setting":
        resp = client.post("/api/settings", json={"values": {"mirror.folder": chosen_str}})
        if allowed:
            assert resp.status_code == 200, resp.text
        else:
            assert resp.status_code == 422, f"{case} should be refused at save time: {resp.text}"
            # Simulate a settings file already containing the refused value so GET / checkup / sync are verified too.
            settings_file = data_root / "settings.json"
            import json
            raw = json.loads(settings_file.read_text(encoding="utf-8"))
            raw.setdefault("mirror", {})["folder"] = chosen_str
            settings_file.write_text(json.dumps(raw), encoding="utf-8")
    else:
        monkeypatch.setenv("SP_MIRROR_ROOT", chosen_str)

    # 1. GET /api/mirror WITHOUT any connected repository.
    empty_get = client.get("/api/mirror")
    assert empty_get.status_code == 200
    if allowed:
        assert empty_get.json()["root_error"] == ""
    else:
        assert empty_get.json()["root_error"] != ""

    # 2. Checkup WITHOUT any connected repository.
    store: Any = SimpleNamespace(data_root=data_root)
    lines_empty = checkup.mirror(store, T0)
    if allowed:
        assert not any(ln["reason"] == "mirror.place" for ln in lines_empty)
    else:
        assert any(ln["reason"] == "mirror.place" and ln["status"] == checkup.CONCERN for ln in lines_empty)

    # 3. Connect a real repository: GET /api/mirror, checkup, and sync_all must ALL agree with the above.
    work = make_repo(tmp_path / "work")
    _connect(data_root, ("demo-kitchen", work))
    folders = checkup._folders(store)
    chosen_arg = chosen_str if by == "setting" else ""

    with_repo_get = client.get("/api/mirror")
    assert with_repo_get.status_code == 200
    body = with_repo_get.json()
    [row] = body["mirrors"]
    [turn] = gitmirror.sync_all(data_root, folders, general=True, chosen=chosen_arg, now=T0)
    lines_with = checkup.mirror(store, T0)

    if allowed:
        assert body["root_error"] == "" and row["refused"] == ""
        assert turn.error == ""
        assert not any(ln["reason"] == "mirror.place" for ln in lines_with)
    else:
        assert body["root_error"] != "" and row["refused"] == body["root_error"]
        assert turn.error != ""
        assert not list(outside.rglob("HEAD"))
        assert any(ln["reason"] == "mirror.place" and ln["status"] == checkup.CONCERN for ln in lines_with)


def test_git_calls_use_raw_bytes_with_lf_stdin_never_text_mode(tmp_path: Path) -> None:
    """Windows text mode translates \\n to \\r\\n on stdin, breaking ``git update-ref --stdin`` (``start\\r``)."""
    seen: list[dict[str, Any]] = []

    def capture(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append({"argv": argv, "kwargs": kwargs})
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    gitmirror._transaction(tmp_path / "demo.git", ["create refs/heads/main " + "a" * 40], run=capture)
    assert len(seen) == 1
    kw = seen[0]["kwargs"]
    assert kw.get("text") is not True and kw.get("universal_newlines") is not True
    assert isinstance(kw["input"], bytes) and b"\r" not in kw["input"]
    assert kw["input"].startswith(b"start\n") and kw["input"].endswith(b"\nprepare\ncommit\n")

    import ast

    tree = ast.parse(Path(gitmirror.__file__).read_text(encoding="utf-8"))
    bad_calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and any(k.arg in ("text", "universal_newlines") for k in node.keywords)
    ]
    assert bad_calls == [], f"gitmirror.py must not pass text=/universal_newlines= to subprocess: lines {bad_calls}"


def test_data_root_under_symlinked_ancestor_works_while_link_at_copies_subfolder_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS /var -> /private/var puts a symlink above data_root: ancestors resolve normally; only <data_root>/git-backup as a link refuses."""
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    real_base = tmp_path / "private_var"
    real_data = real_base / "records"
    real_data.mkdir(parents=True)
    if os.name == "posix":
        var_link = tmp_path / "var"
        var_link.symlink_to(real_base, target_is_directory=True)
        data_root = var_link / "records"
    else:
        data_root = real_data

    work = make_repo(tmp_path / "work")
    sha = git(work, "rev-parse", "HEAD")
    [target] = gitmirror.targets(data_root, [("demo-kitchen", str(work))])
    assert target.refused == "" and target.mirror is not None
    [turn] = gitmirror.sync_all(data_root, [("demo-kitchen", str(work))], general=True, now=T0)
    assert turn.error == ""
    assert file_safety.store_folder(data_root, str(data_root / "git-backup"), file_safety.GIT_BACKUP_FOLDER) == (real_data / "git-backup").resolve()
    assert file_safety.own_store(data_root, data_root / "git-backup", file_safety.GIT_BACKUP_FOLDER) is True
    assert gitmirror.fresh(target.mirror, sha, (work / ".git").resolve(), now=T0 + 60)[0] is True

    if os.name == "posix":
        outside = tmp_path / "outside"
        outside.mkdir()
        other_data = var_link / "records2"
        (real_base / "records2").mkdir()
        (other_data / "git-backup").symlink_to(outside, target_is_directory=True)
        with pytest.raises(ValueError, match="is a link or not a folder"):
            file_safety.store_folder(other_data, str(other_data / "git-backup"), file_safety.GIT_BACKUP_FOLDER)
        [bad] = gitmirror.targets(other_data, [("demo-kitchen", str(work))])
        assert "is a link or not a folder" in bad.refused


def test_nul_bytes_in_dot_git_or_commondir_refuse_without_raising_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NUL bytes inside .git or .git/commondir must become reasoned refusals, never ValueError."""
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    work = make_repo(tmp_path / "work")
    source_git = (work / ".git").resolve()
    sha = git(work, "rev-parse", "HEAD")

    for kind in ("gitfile-nul", "commondir-nul"):
        data_root = tmp_path / f"records-{kind}"
        data_root.mkdir()
        folders = [("demo-kitchen", str(work))]
        # First make a valid copy while the folder is clean.
        [ok_target] = gitmirror.targets(data_root, folders)
        assert ok_target.refused == "" and ok_target.mirror is not None
        [ok_turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
        assert ok_turn.error == ""
        assert gitmirror.fresh(ok_target.mirror, sha, source_git, now=T0 + 60)[0] is True

        if kind == "gitfile-nul":
            (data_root / ".git").write_bytes(b"gitdir: wrong\x00path\n")
        else:
            fake_git = data_root / ".git"
            fake_git.mkdir()
            (fake_git / "HEAD").write_bytes(b"ref: refs/heads/main\n")
            (fake_git / "objects").mkdir()
            (fake_git / "refs").mkdir()
            (fake_git / "commondir").write_bytes(b"bad\x00data\n")

        [target] = gitmirror.targets(data_root, folders)
        assert target.refused and "invalid path" in target.refused
        seen = gitmirror.overview(data_root, folders, general=True, now=T0 + 60)
        assert seen["mirrors"][0]["refused"] == target.refused
        [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0 + 60)
        assert turn.error == target.refused
        assert gitmirror.fresh(ok_target.mirror, sha, source_git, now=T0 + 60)[0] is False
        with file_safety.acquire_flock(gitmirror.lock_path(ok_target.mirror), timeout_s=1):
            assert gitmirror.fresh_locked(ok_target.mirror, sha, source_git, now=T0 + 60)[0] is False


def test_malformed_gitfile_and_non_git_directory_target_refuse_while_real_foreign_repo_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gitdir without space, gitdir pointing to a non-git folder, or a fake .git dir all refuse; a real foreign repo passes."""
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    work = make_repo(tmp_path / "work")
    source_git = (work / ".git").resolve()
    sha = git(work, "rev-parse", "HEAD")

    for kind in ("no-space", "non-git-target", "fake-dot-git-dir"):
        data_root = tmp_path / f"records-{kind}"
        data_root.mkdir()
        folders = [("demo-kitchen", str(work))]
        # First verify on a fresh mirror created before the broken .git entry is added.
        [ok_target] = gitmirror.targets(data_root, folders)
        assert ok_target.refused == "" and ok_target.mirror is not None
        [ok_turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
        assert ok_turn.error == ""

        if kind == "no-space":
            (data_root / "foo").mkdir()
            (data_root / ".git").write_bytes(b"gitdir:foo\n")
        elif kind == "non-git-target":
            (data_root / "foo").mkdir()
            (data_root / ".git").write_bytes(b"gitdir: foo\n")
        else:
            (data_root / ".git").mkdir()

        [target] = gitmirror.targets(data_root, folders)
        assert target.refused != "", f"expected refusal for {kind}"
        [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0 + 60)
        assert turn.error == target.refused
        assert gitmirror.fresh(ok_target.mirror, sha, source_git, now=T0 + 60)[0] is False
        with file_safety.acquire_flock(gitmirror.lock_path(ok_target.mirror), timeout_s=1):
            assert gitmirror.fresh_locked(ok_target.mirror, sha, source_git, now=T0 + 60)[0] is False

        # And on a clean data root that already has the broken .git entry, sync_all creates nothing.
        fresh_root = tmp_path / f"clean-{kind}"
        fresh_root.mkdir()
        if kind == "no-space":
            (fresh_root / "foo").mkdir()
            (fresh_root / ".git").write_bytes(b"gitdir:foo\n")
        elif kind == "non-git-target":
            (fresh_root / "foo").mkdir()
            (fresh_root / ".git").write_bytes(b"gitdir: foo\n")
        else:
            (fresh_root / ".git").mkdir()
        [blocked] = gitmirror.sync_all(fresh_root, folders, general=True, now=T0)
        assert blocked.error != "" and not (fresh_root / gitmirror.FOLDER).exists()


def test_outer_alias_symlink_chain_touching_store_boundary_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outer symlink pointing through <data_root>/git-backup -> outside (at any hop depth) is refused everywhere."""
    if os.name != "posix":
        return
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)
    from backend import app_settings

    work = make_repo(tmp_path / "work")
    data_root = tmp_path / "records"
    (data_root / "projects").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (data_root / "git-backup").symlink_to(outside, target_is_directory=True)
    (data_root / "projects" / "escape").symlink_to(outside, target_is_directory=True)

    alias = tmp_path / "alias"
    alias.symlink_to(data_root / "git-backup", target_is_directory=True)
    alias2 = tmp_path / "alias2"
    alias2.symlink_to(alias, target_is_directory=True)
    rel_alias = tmp_path / "rel-alias"
    rel_alias.symlink_to(Path("records") / "git-backup", target_is_directory=True)
    rec_alias = tmp_path / "rec-alias"
    rec_alias.symlink_to(data_root / "projects" / "escape", target_is_directory=True)

    folders = [("demo-kitchen", str(work))]
    for bad in (alias, alias / "deeper", alias2, alias2 / "deeper", rel_alias, rec_alias):
        chosen = str(bad)
        with pytest.raises(ValueError):
            file_safety.store_folder(data_root, chosen, file_safety.GIT_BACKUP_FOLDER)
        with pytest.raises(ValueError):
            app_settings.save(data_root, {"mirror.folder": chosen})
        _, err = gitmirror.place(data_root, chosen)
        assert err != "", f"expected place error for {bad}"
        [turn] = gitmirror.sync_all(data_root, folders, general=True, chosen=chosen, now=T0)
        assert turn.error != ""
        assert not list(outside.rglob("HEAD"))

    # Direct outside path (not touching data_root/git-backup) still succeeds.
    _, ok_err = gitmirror.place(data_root, str(outside))
    assert ok_err == ""
    [ok_turn] = gitmirror.sync_all(data_root, folders, general=True, chosen=str(outside), now=T0)
    assert ok_turn.error == ""


def test_symlink_loop_at_mirror_path_refuses_only_that_mirror_without_stopping_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 1-step or 2-step symlink loop at one mirror's path refuses only that mirror (never RuntimeError)
    and lets other projects mirror normally; a loop at data_root/git-backup also keeps overview() safe.
    """
    if os.name != "posix":
        return
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)

    repo_a = make_repo(tmp_path / "repo-a")
    repo_b = make_repo(tmp_path / "repo-b")
    git_a = (repo_a / ".git").resolve()
    sha_a = git(repo_a, "rev-parse", "HEAD")
    folders = [("demo-a", str(repo_a)), ("demo-b", str(repo_b))]

    for mode in ("self-loop", "two-step-loop"):
        data_root = tmp_path / f"records-{mode}"
        data_root.mkdir()
        initial = gitmirror.targets(data_root, folders)
        mirror_a = initial[0].mirror
        mirror_b = initial[1].mirror
        assert mirror_a is not None and mirror_b is not None
        mirror_a.parent.mkdir(parents=True, exist_ok=True)
        if mode == "self-loop":
            mirror_a.symlink_to(mirror_a)
        else:
            other = mirror_a.parent / "loop-hop"
            mirror_a.symlink_to(other)
            other.symlink_to(mirror_a)

        found = gitmirror.targets(data_root, folders)
        assert found[0].refused != "", f"{mode}: expected refusal for looped mirror A"
        assert found[1].refused == "", f"{mode}: healthy mirror B must not be refused"

        turns = gitmirror.sync_all(data_root, folders, general=True, now=T0)
        by_src = {t.source: t for t in turns}
        assert by_src[str(git_a)].error != ""
        assert by_src[str((repo_b / ".git").resolve())].error == ""
        assert (mirror_b / "HEAD").is_file()

        ov = gitmirror.overview(data_root, folders, general=True, now=T0)
        rows = {r["source"]: r for r in ov["mirrors"]}
        assert rows[str(git_a)]["refused"] != ""
        assert rows[str(git_a)]["current"] is False
        assert rows[str((repo_b / ".git").resolve())]["refused"] == ""
        assert rows[str((repo_b / ".git").resolve())]["current"] is True

        ok, why = gitmirror.fresh(mirror_a, sha_a, git_a, now=T0)
        assert ok is False and why != ""
        with file_safety.acquire_flock(gitmirror.lock_path(mirror_a), timeout_s=0):
            ok_l, why_l = gitmirror.fresh_locked(mirror_a, sha_a, git_a, now=T0)
        assert ok_l is False and why_l != ""

    # A self-loop at data_root/git-backup itself also refuses cleanly without crashing overview().
    loop_data = tmp_path / "records-own-loop"
    loop_data.mkdir()
    own = loop_data / "git-backup"
    own.symlink_to(own)
    _, err = gitmirror.place(loop_data)
    assert err != ""
    ov_loop = gitmirror.overview(loop_data, folders, general=True, now=T0)
    assert ov_loop["root_error"] != ""
    assert all(r["refused"] != "" for r in ov_loop["mirrors"])


def test_invalid_head_symref_in_outer_repo_refuses_while_real_foreign_repo_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outer repo with a malformed .git/HEAD symref (like 'ref: nope') is refused everywhere
    (including fresh/fresh_locked on an already-synced mirror), while a real foreign repo passes.
    """
    monkeypatch.delenv("SP_MIRROR_ROOT", raising=False)

    source = make_repo(tmp_path / "source")
    source_git = (source / ".git").resolve()
    sha = git(source, "rev-parse", "HEAD")
    folders = [("demo-kitchen", str(source))]

    outer = tmp_path / "outer"
    (outer / ".git" / "objects").mkdir(parents=True)
    (outer / ".git" / "refs").mkdir(parents=True)
    head_file = outer / ".git" / "HEAD"
    data_root = outer / "records"
    data_root.mkdir()

    # Start with a valid foreign repo so a mirror can be created first.
    head_file.write_bytes(b"ref: refs/heads/main\n")
    [ok_t] = gitmirror.targets(data_root, folders)
    assert ok_t.refused == "" and ok_t.mirror is not None
    mirror = ok_t.mirror
    [ok_turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
    assert ok_turn.error == ""
    assert gitmirror.fresh(mirror, sha, source_git, now=T0)[0] is True

    # Corrupt outer .git/HEAD with invalid symrefs (starting with the exact 'ref: nope' case).
    bad_heads = (
        b"ref: nope\n",
        b"ref: refs/\n",
        b"ref: refs/heads/a..b\n",
        b"ref: refs/heads/main.lock\n",
        b"ref: refs/heads/main\nextra\n",
        b"ref: refs/heads/a b\n",
        b"ref: refs/heads/.hidden\n",
    )
    for bad in bad_heads:
        head_file.write_bytes(bad)
        [bad_t] = gitmirror.targets(data_root, folders)
        assert bad_t.refused != "", f"expected targets refusal for HEAD={bad!r}"
        [bad_turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
        assert bad_turn.error != "", f"expected sync_all refusal for HEAD={bad!r}"
        ok, why = gitmirror.fresh(mirror, sha, source_git, now=T0)
        assert ok is False and why != "", f"expected fresh False for HEAD={bad!r}"
        with file_safety.acquire_flock(gitmirror.lock_path(mirror), timeout_s=0):
            ok_l, why_l = gitmirror.fresh_locked(mirror, sha, source_git, now=T0)
        assert ok_l is False and why_l != "", f"expected fresh_locked False for HEAD={bad!r}"

    # A brand-new data_root under outer with 'ref: nope' creates zero mirrors.
    fresh_data = outer / "records-new"
    fresh_data.mkdir()
    head_file.write_bytes(b"ref: nope\n")
    [new_t] = gitmirror.targets(fresh_data, folders)
    assert new_t.refused != ""
    [new_turn] = gitmirror.sync_all(fresh_data, folders, general=True, now=T0)
    assert new_turn.error != ""
    assert not list(fresh_data.rglob("HEAD"))

    # Restoring a valid symref or detached OID allows the genuine foreign repository again.
    for valid in (b"ref: refs/heads/main\n", b"0" * 40 + b"\n"):
        head_file.write_bytes(valid)
        [good_t] = gitmirror.targets(data_root, folders)
        assert good_t.refused == "", f"valid foreign HEAD={valid!r} should be allowed"
        assert gitmirror.fresh(mirror, sha, source_git, now=T0)[0] is True
        with file_safety.acquire_flock(gitmirror.lock_path(mirror), timeout_s=0):
            assert gitmirror.fresh_locked(mirror, sha, source_git, now=T0)[0] is True


def test_is_valid_full_refname_matches_git_check_ref_format() -> None:
    """Generative parity check of _is_valid_full_refname against real ``git check-ref-format``."""
    import random

    # Non-refs/ names (including bare "@") are rejected by the full-refname check.
    for non_refs in (b"", b"@", b"HEAD", b"refs", b"refs/", b"heads/main", b"a/b"):
        assert gitmirror._is_valid_full_refname(non_refs) is False, non_refs

    # Non-printable / non-UTF-8 / NUL bytes checked directly on bytes.
    for bad_bytes in (b"refs/heads/a\x00b", b"refs/heads/a\x01b", b"refs/heads/a\x1fb", b"refs/heads/a\x7fb"):
        assert gitmirror._is_valid_full_refname(bad_bytes) is False, bad_bytes
    assert gitmirror._is_valid_full_refname(b"refs/heads/a\x80b") is True

    curated = [
        "refs/heads/main",
        "refs/heads/@",
        "refs/heads/feature/@/fix",
        "refs/heads/@/a",
        "refs/heads/a/@",
        "refs/heads/@@",
        "refs/heads/@a",
        "refs/heads/a@",
        "refs/heads/a@b",
        "refs/heads/a@{0}",
        "refs/heads/@{",
        "refs/heads/a{b}",
        "refs/heads/a}b",
        "refs/heads/a.b",
        "refs/heads/.a",
        "refs/heads/a/.b",
        "refs/heads/a.",
        "refs/heads/a./b",
        "refs/heads/a..b",
        "refs/heads/a.lock",
        "refs/heads/a.lock/b",
        "refs/heads/a.lockb",
        "refs/heads/.lock",
        "refs/heads/@.lock",
        "refs/heads/",
        "refs/heads//a",
        "refs/heads/a/b/",
        "refs/heads/a b",
        "refs/heads/a~1",
        "refs/heads/a^1",
        "refs/heads/a:b",
        "refs/heads/a?b",
        "refs/heads/a*b",
        "refs/heads/a[b",
        "refs/heads/a]b",
        "refs/heads/a\\b",
        "refs/@",
        "refs/tags/v1.0",
    ]
    rng = random.Random(20261219)
    tokens = ["@", "@{", ".", "..", ".lock", "/", "a", "b", "1", "-", "_", "{", "}", "~", "^", ":", "?", "*", "[", "]", " "]
    generated: list[str] = []
    for _ in range(45):
        n = rng.randint(1, 5)
        generated.append("refs/heads/" + "".join(rng.choice(tokens) for _ in range(n)))

    for cand in (*curated, *generated):
        proc = subprocess.run(["git", "check-ref-format", cand], env=ENV, capture_output=True)
        git_ok = proc.returncode == 0
        got_ok = gitmirror._is_valid_full_refname(cand.encode("utf-8"))
        assert got_ok is git_ok, f"ref={cand!r}: git={git_ok}, ours={got_ok}"

    # Shared HEAD parser: accepts spaces/tabs after ref:, rejects bare @ and @{ and trailing spaces.
    assert gitmirror.parse_head_bytes(b"ref: refs/heads/feature/@/fix\n") == ("ref", "refs/heads/feature/@/fix")
    assert gitmirror.parse_head_bytes(b"ref:\trefs/heads/@\r\n") == ("ref", "refs/heads/@")
    assert gitmirror.parse_head_bytes(b"0" * 40 + b"\n") == ("oid", "0" * 40)
    for bad_head in (
        b"", b"ref: @\n", b"ref: refs/heads/a@{0}\n", b"ref: refs/heads/main \n",
        b"ref: refs/heads/main\nextra\n", b"ref: nope\n", b"0" * 39 + b"\n",
    ):
        assert gitmirror.parse_head_bytes(bad_head) is None, bad_head


def test_mirror_accepts_branch_with_at_component_in_foreign_and_source_repos(tmp_path: Path) -> None:
    """Real git repositories checked out on ``feature/@/fix`` and ``@`` mirror cleanly."""
    outer = make_repo(tmp_path / "foreign-outer")
    git(outer, "checkout", "--quiet", "-b", "feature/@/fix")
    commit(outer, "foreign on at-component branch")

    source = make_repo(tmp_path / "source-repo")
    git(source, "checkout", "--quiet", "-b", "feature/@/fix")
    sha_at_path = commit(source, "source on feature/@/fix")
    git(source, "checkout", "--quiet", "-b", "@")
    sha_at_only = commit(source, "source on @")

    data_root = outer / "sp-data"
    data_root.mkdir()
    folders = [("demo", str(source))]
    source_git = source / ".git"

    [target] = gitmirror.targets(data_root, folders)
    assert target.refused == "", target.refused
    [turn] = gitmirror.sync_all(data_root, folders, general=True, now=T0)
    assert turn.error == "", turn.error

    mirrored = heads(target.mirror)
    assert mirrored["feature/@/fix"] == sha_at_path
    assert mirrored["@"] == sha_at_only

    assert gitmirror.fresh(target.mirror, sha_at_only, source_git, now=T0)[0] is True
    with file_safety.acquire_flock(gitmirror.lock_path(target.mirror), timeout_s=0):
        assert gitmirror.fresh_locked(target.mirror, sha_at_only, source_git, now=T0)[0] is True

    # Foreign outer repo checked out on branch "@" itself is also accepted.
    git(outer, "checkout", "--quiet", "-b", "@")
    commit(outer, "foreign on @ branch")
    [t2] = gitmirror.targets(data_root, folders)
    assert t2.refused == "", t2.refused
    [turn2] = gitmirror.sync_all(data_root, folders, general=True, now=T0 + 60)
    assert turn2.error == "", turn2.error
    assert gitmirror.fresh(target.mirror, sha_at_only, source_git, now=T0 + 60)[0] is True


def test_mirror_and_resolve_git_entry_handle_worktree_submodule_and_separate_git_dir(tmp_path: Path) -> None:
    """Real linked worktree, submodule, and --separate-git-dir work end-to-end through gitmirror."""
    # 1. Linked worktree synced through gitmirror.
    main_repo = make_repo(tmp_path / "main-repo")
    wt = tmp_path / "linked-wt"
    git(main_repo, "worktree", "add", "--quiet", "-b", "feature/@/wt", str(wt))
    wt_sha = commit(wt, "worktree commit")

    wt_git_dir, wt_common = gitmirror.resolve_git_entry(wt) or (None, None)
    assert wt_git_dir is not None and wt_common is not None
    assert os.path.samefile(wt_common, main_repo / ".git")

    data_wt = tmp_path / "data-wt"
    data_wt.mkdir()
    [wt_target] = gitmirror.targets(data_wt, [("wt", str(wt))])
    assert wt_target.refused == "", wt_target.refused
    [wt_turn] = gitmirror.sync_all(data_wt, [("wt", str(wt))], general=True, now=T0)
    assert wt_turn.error == "", wt_turn.error
    assert heads(wt_target.mirror)["feature/@/wt"] == wt_sha
    assert gitmirror.fresh(wt_target.mirror, wt_sha, wt_common, now=T0)[0] is True

    # 2. Submodule synced through gitmirror into a data_root outside the superproject.
    upstream = make_repo(tmp_path / "sub-upstream")
    parent = make_repo(tmp_path / "superproject")
    subprocess.run(
        ["git", "-C", str(parent), "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(upstream), "sub"],
        env=ENV, check=True, capture_output=True, text=True,
    )
    git(parent, "commit", "--quiet", "-m", "add submodule")
    sub = parent / "sub"
    sub_sha = git(sub, "rev-parse", "HEAD")

    sub_git_dir, sub_common = gitmirror.resolve_git_entry(sub) or (None, None)
    assert sub_git_dir is not None and sub_common is not None
    assert os.path.samefile(sub_git_dir, parent / ".git" / "modules" / "sub")
    assert os.path.samefile(sub_common, sub_git_dir)

    data_sub = tmp_path / "data-sub"
    data_sub.mkdir()
    [sub_target] = gitmirror.targets(data_sub, [("sub", str(sub))])
    assert sub_target.refused == "", sub_target.refused
    [sub_turn] = gitmirror.sync_all(data_sub, [("sub", str(sub))], general=True, now=T0)
    assert sub_turn.error == "", sub_turn.error
    assert heads(sub_target.mirror)["main"] == sub_sha
    assert gitmirror.fresh(sub_target.mirror, sub_sha, sub_common, now=T0)[0] is True

    # 3. Separate git dir synced through gitmirror.
    sep_work = tmp_path / "sep-work"
    sep_git = tmp_path / "sep-git"
    sep_work.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", "-b", "main", "--separate-git-dir", str(sep_git), str(sep_work)],
        env=ENV, check=True, capture_output=True, text=True,
    )
    sep_sha = commit(sep_work, "separate git dir commit")

    sep_dir, sep_common = gitmirror.resolve_git_entry(sep_work) or (None, None)
    assert sep_dir is not None and sep_common is not None
    assert os.path.samefile(sep_dir, sep_git) and os.path.samefile(sep_common, sep_git)

    data_sep = tmp_path / "data-sep"
    data_sep.mkdir()
    [sep_target] = gitmirror.targets(data_sep, [("sep", str(sep_work))])
    assert sep_target.refused == "", sep_target.refused
    [sep_turn] = gitmirror.sync_all(data_sep, [("sep", str(sep_work))], general=True, now=T0)
    assert sep_turn.error == "", sep_turn.error
    assert heads(sep_target.mirror)["main"] == sep_sha
    assert gitmirror.fresh(sep_target.mirror, sep_sha, sep_common, now=T0)[0] is True
