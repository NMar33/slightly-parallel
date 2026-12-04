"""A commit's Task: and Agent: lines are read from the whole trailing block
of trailer-shaped paragraphs, not only from the last paragraph git calls
trailers — so a Co-Authored-By paragraph after them does not hide them
(tk_035f5b19). Prose that mentions ``Task: tk_…`` mid-body never links."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from backend import gitwork
from tests.conftest import git_env, git_repo

CO = "Co-Authored-By: Someone <someone@example.com>"


def _log(tmp_path: Path, messages: list[str]) -> list[gitwork.Commit]:
    """Commit each message in order; the commits oldest first."""
    gitwork.forget()
    repo = git_repo(tmp_path / "proj")
    when = (datetime.now() - timedelta(minutes=5)).astimezone().isoformat()
    for i, message in enumerate(messages):
        (repo / f"f{i}.txt").write_text(f"{i}\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=git_env())
        # --cleanup=verbatim keeps the message as given (CRLF included).
        subprocess.run(["git", "commit", "-q", "--cleanup=verbatim", "-m", message, "--date", when], cwd=repo,
                       check=True, env=git_env(GIT_COMMITTER_DATE=when))
    return list(reversed(gitwork.commits(repo)))


def test_a_co_author_paragraph_after_the_task_lines_does_not_hide_them(tmp_path: Path) -> None:
    a, b, c = _log(tmp_path, [
        "Normal case\n\nSome prose.\n\nTask: tk_aaaa1111\nAgent: cc-one",
        f"Split case\n\nSome prose.\n\nTask: tk_bbbb2222\nAgent: cc-two\n\n{CO}",
        "No trailers\n\nJust prose here.",
    ])
    assert (a.tasks, a.agent) == (["tk_aaaa1111"], "cc-one")
    assert (b.tasks, b.agent) == (["tk_bbbb2222"], "cc-two")
    assert (c.tasks, c.agent) == ([], "")
    assert b.subject == "Split case"


def test_trailers_split_across_three_paragraphs(tmp_path: Path) -> None:
    (one,) = _log(tmp_path, [f"Three\n\nBody.\n\nTask: tk_aaaa1111\n\nAgent: cc-one\n\n{CO}"])
    assert (one.tasks, one.agent) == (["tk_aaaa1111"], "cc-one")


def test_a_co_author_paragraph_before_the_task_paragraph(tmp_path: Path) -> None:
    (one,) = _log(tmp_path, [f"Before\n\nBody.\n\n{CO}\n\nTask: tk_aaaa1111\nAgent: cc-one"])
    assert (one.tasks, one.agent) == (["tk_aaaa1111"], "cc-one")


def test_task_in_mid_body_prose_does_not_link(tmp_path: Path) -> None:
    prose, mixed, subject_only = _log(tmp_path, [
        f"Prose\n\nTask: tk_xxxx0000\n\nThis paragraph is prose and ends the scan.\n\n{CO}",
        f"Mixed\n\nTask: tk_xxxx0000\nthis line is not a trailer\n\n{CO}",
        "Task: tk_xxxx0000",
    ])
    assert prose.tasks == [] and prose.agent == ""
    assert mixed.tasks == [] and mixed.agent == ""
    assert subject_only.tasks == []


def test_crlf_line_endings(tmp_path: Path) -> None:
    normal, split = _log(tmp_path, [
        "Normal\r\n\r\nBody.\r\n\r\nTask: tk_aaaa1111\r\nAgent: cc-one\r\n",
        f"Split\r\n\r\nBody.\r\n\r\nTask: tk_bbbb2222\r\nAgent: cc-two\r\n\r\n{CO}\r\n",
    ])
    assert (normal.tasks, normal.agent) == (["tk_aaaa1111"], "cc-one")
    assert (split.tasks, split.agent) == (["tk_bbbb2222"], "cc-two")


def test_several_task_lines_across_paragraphs(tmp_path: Path) -> None:
    (one,) = _log(tmp_path, [
        f"Several\n\nBody.\n\nTask: tk_aaaa1111\nTask: tk_bbbb2222\n\nTask: tk_cccc3333\nAgent: cc-one\n\n{CO}",
    ])
    assert one.tasks == ["tk_aaaa1111", "tk_bbbb2222", "tk_cccc3333"] and one.agent == "cc-one"


def test_trailers_in_the_last_paragraph_read_as_before(tmp_path: Path) -> None:
    (one,) = _log(tmp_path, ["Fix\n\nTask: tk_aaaa1111\nTask: tk_bbbb2222\nAgent: cc-one\nAgent: cc-two"])
    assert one.tasks == ["tk_aaaa1111", "tk_bbbb2222"] and one.agent == "cc-one"


# Control bytes a commit message may legally hold. None of them may change
# how the log is cut into commits or fields (critic-b on a3331c0a).
_SHA_LIKE = "\x1d" + "a" * 40 + "\x1f"
_BYTES = {"RS": "\x1e", "GS": "\x1d", "US": "\x1f", "SHA-like": _SHA_LIKE}


def test_control_bytes_in_the_body_never_cut_a_commit(tmp_path: Path) -> None:
    names = list(_BYTES)
    messages = []
    for i, name in enumerate(names):
        messages.append(f"Body {name}\n\nA line with {_BYTES[name]} inside.\n\nTask: tk_body{i:04d}\nAgent: cc-b{i}")
        messages.append(f"Split {name}\n\nA line with {_BYTES[name]} inside.\n\n"
                        f"Task: tk_split{i:04d}\nAgent: cc-s{i}\n\n{CO}")
    log = _log(tmp_path, messages)
    assert [c.subject for c in log] == [m.split("\n")[0] for m in messages]
    for i in range(len(names)):
        last, split = log[2 * i], log[2 * i + 1]
        assert (last.tasks, last.agent) == ([f"tk_body{i:04d}"], f"cc-b{i}")
        assert (split.tasks, split.agent) == ([f"tk_split{i:04d}"], f"cc-s{i}")
        assert [f for f, _, _ in last.files] == [f"f{2 * i}.txt"]


def test_control_bytes_in_the_subject_never_cut_a_commit(tmp_path: Path) -> None:
    names = list(_BYTES)
    messages = [f"Subject {_BYTES[name]} end\n\nTask: tk_subj{i:04d}\nAgent: cc-x{i}" for i, name in enumerate(names)]
    log = _log(tmp_path, messages)
    assert [c.subject for c in log] == [m.split("\n")[0] for m in messages]
    for i in range(len(names)):
        assert (log[i].tasks, log[i].agent) == ([f"tk_subj{i:04d}"], f"cc-x{i}")
        assert [f for f, _, _ in log[i].files] == [f"f{i}.txt"]


def test_one_commit_reads_a_body_with_control_bytes(tmp_path: Path) -> None:
    (one,) = _log(tmp_path, [f"One\n\nA {_SHA_LIKE} and \x1e here.\n\nTask: tk_onecommit\nAgent: cc-one\n\n{CO}"])
    got = gitwork.one_commit(tmp_path / "proj", one.sha)
    assert got is not None and (got.subject, got.tasks, got.agent) == ("One", ["tk_onecommit"], "cc-one")
