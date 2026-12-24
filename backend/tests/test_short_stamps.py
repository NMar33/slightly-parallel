"""A chat's work.jsonl does not grow with the files git has nothing of."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from backend import gitwork
from tests.test_gitwork import _capture as capture


@pytest.fixture(autouse=True)
def _cold() -> Any:
    gitwork.forget()
    yield
    gitwork.forget()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=repo, check=True, capture_output=True)


def _project(root: Path, files: int = 3) -> tuple[Path, Any]:
    """A repository with one tracked file and a folder of new ones, and a chat in it."""
    repo = root / "repo"
    (repo / "drafts").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "a.py").write_text("1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "one")
    for i in range(files):
        (repo / "drafts" / f"{i:04d}.txt").write_text("x\ny\n", encoding="utf-8")
    cap = capture.TurnCapture(root / "data", "ALPHA", "cc-0000000a")
    cap.note_origin("claude-code", "s1", str(repo))
    return repo, cap


def _lines(cap: Any) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (cap.folder / "work.jsonl").read_text(encoding="utf-8").splitlines()]


def _stamp(cap: Any, repo: Path, turn: int, touched: list[str] | None = None, before: dict | None = None) -> None:
    cap._stamp_work(turn, str(repo), touched or [], started="2026-12-01T10:00:00", before=before)


def _shown(cap: Any, turns: int) -> list[Any]:
    """The uncommitted files under each answer, as the pages get them."""
    rows = [{"n": n, "at": "10:00"} for n in range(1, turns + 1)]
    work, _ = gitwork.session_work(cap.folder / "chat.md", "2612-01", "10:30", rows, history=[])
    return [w and w["uncommitted"] for w in work]


def _claimed(cap: Any, repo: Path) -> dict[str, list[tuple[int, bool, int]]]:
    return {path: [(c.turn, c.explicit, c.add) for c in claims] for path, claims in gitwork.dirty_claims(cap.folder / "chat.md", repo).items()}


def test_the_log_does_not_grow_with_the_files_outside_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sizes = {}
    look, kept = capture.work_stamp, {}
    # The tree is the same until a file changes: five hundred answers need not look at it each time.
    monkeypatch.setattr(capture, "work_stamp", lambda cwd, *a, **k: json.loads(
        kept.get((cwd, str(k))) or kept.setdefault((cwd, str(k)), json.dumps(look(cwd, *a, **k)))))
    for files in (10, 1000):
        repo, cap = _project(tmp_path / str(files), files)
        for turn in range(1, 501):
            edited = turn % 10 == 0
            if edited:
                (repo / "a.py").write_text("1\n" * turn, encoding="utf-8")
                kept.clear()
            _stamp(cap, repo, turn, ["a.py"] if edited else [])
        sizes[files] = (cap.folder / "work.jsonl").stat().st_size
        assert len(gitwork.read_stamps(cap.folder / "chat.md")) == 500
    assert sizes[1000] < sizes[10] * 1.1


def _story(cap: Any, repo: Path) -> int:
    """Answers that change nothing, a file, a file in the folder, and that delete one."""
    _stamp(cap, repo, 1)
    _stamp(cap, repo, 2)
    before = capture._dirty_baseline(str(repo))
    (repo / "a.py").write_text("1\n2\n3\n", encoding="utf-8")
    (repo / "drafts" / "0001.txt").write_text("x\ny\nz\n", encoding="utf-8")
    _stamp(cap, repo, 3, [str(repo / "a.py")], before)          # one named by a tool, one a shell command changed
    _stamp(cap, repo, 4)
    _stamp(cap, repo, 5, ["drafts/0000.txt"])
    _stamp(cap, repo, 5)                                        # the same turn goes on; the file is still there
    (repo / "a.py").write_text("1\n", encoding="utf-8")
    _stamp(cap, repo, 6, ["a.py"])
    _stamp(cap, repo, 7)
    (repo / "drafts" / "mine.txt").write_text("m\n", encoding="utf-8")
    _stamp(cap, repo, 8, ["drafts/mine.txt"])
    (repo / "drafts" / "mine.txt").unlink()
    _stamp(cap, repo, 8, ["a.py"])                              # and is gone before the turn ends
    return 8


def test_the_pages_and_the_tasks_get_what_they_got(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, cap = _project(tmp_path / "new")
    turns = _story(cap, repo)
    shown, claimed = _shown(cap, turns), _claimed(cap, repo)
    assert sum("paths" in line["dirty"] for line in _lines(cap)) < len(_lines(cap))

    monkeypatch.setattr(capture, "_fold_folders", lambda root, files, keep: files)
    monkeypatch.setattr(capture.TurnCapture, "_list_once", lambda self, dirty: dirty)
    repo_was, cap_was = _project(tmp_path / "old")
    _story(cap_was, repo_was)
    shown_was = _shown(cap_was, turns)
    assert claimed == _claimed(cap_was, repo_was)
    assert set(claimed) == {"a.py", "drafts/0000.txt", "drafts/0001.txt"}

    for now, was in zip(shown, shown_was, strict=True):
        assert (now["files_n"], now["add"], now["del"]) == (was["files_n"], was["add"], was["del"])
        folder = [p for p in now["paths"] if p.get("n")]
        own = [p for p in now["paths"] if not p.get("n")]
        assert [p for p in was["paths"] if p in own] == own
        left = [p for p in was["paths"] if p not in own]
        assert sum(p["n"] for p in folder) == len(left) and sum(p["add"] for p in folder) == sum(p["add"] for p in left)
    assert shown[0]["paths"] == [{"path": "drafts/", "add": 6, "del": 0, "new": True, "n": 3}]


def test_a_list_is_written_again_only_when_it_changed(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path)
    for turn in (1, 2):
        _stamp(cap, repo, turn)
    (repo / "b.py").write_text("b\n", encoding="utf-8")
    for turn in (3, 4):
        _stamp(cap, repo, turn)
    (repo / "b.py").unlink()
    _stamp(cap, repo, 5)
    assert ["paths" in line["dirty"] for line in _lines(cap)] == [True, False, True, False, True]
    assert [u["files_n"] for u in _shown(cap, 5)] == [3, 3, 4, 4, 3]
    lists = [s["dirty"]["paths"] for s in gitwork.read_stamps(cap.folder / "chat.md").values()]
    assert lists[0] == lists[1] == lists[4] and lists[2] == lists[3] and len(lists[2]) == 2


def test_a_list_named_before_is_found_by_a_read_that_goes_on(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path)
    _stamp(cap, repo, 1)
    gitwork.read_stamps(cap.folder / "chat.md")
    _stamp(cap, repo, 2)
    went_on = gitwork._read_work_log(cap.folder / "chat.md")
    gitwork.forget()
    assert went_on == gitwork._read_work_log(cap.folder / "chat.md")
    assert went_on[0][2]["dirty"]["paths"] == went_on[0][1]["dirty"]["paths"]


def test_a_broken_line_with_the_list_leaves_the_counts(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path)
    _stamp(cap, repo, 1, ["drafts/0000.txt"])
    _stamp(cap, repo, 2)
    _stamp(cap, repo, 2, ["a.py"])
    work = cap.folder / "work.jsonl"
    first, second, third = work.read_text(encoding="utf-8").splitlines(keepends=True)
    assert "paths" not in json.loads(third)["dirty"]
    work.write_text(first + second[:30] + "\n" + third, encoding="utf-8")
    assert _shown(cap, 2)[1] == {"files_n": 3, "add": 6, "del": 0, "paths": []}
    assert _claimed(cap, repo) == {"drafts/0000.txt": [(1, True, 2)]}
    _stamp(cap, repo, 3)                                        # nothing changed: names the list the broken line held
    (repo / "b.py").write_text("b\n", encoding="utf-8")
    _stamp(cap, repo, 4)
    assert len(_shown(cap, 4)[3]["paths"]) == 2


def test_logs_from_before_and_after_read_together(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path)
    old = {"turn": 1, "at": "2026-12-01T10:00:00", "head": "h", "commits": [], "touched": ["drafts/0000.txt"],
           "dirty": {"files": 1, "add": 2, "del": 0, "paths": [{"path": "drafts/0000.txt", "add": 2, "del": 0, "new": True}]}}
    cap.folder.mkdir(parents=True, exist_ok=True)
    (cap.folder / "work.jsonl").write_text(json.dumps(old) + "\n", encoding="utf-8")
    _stamp(cap, repo, 2)
    _stamp(cap, repo, 3)
    assert ["paths" in line["dirty"] for line in _lines(cap)] == [True, True, False]
    assert [len(u["paths"]) for u in _shown(cap, 3)] == [1, 1, 1]
    assert _claimed(cap, repo) == {"drafts/0000.txt": [(1, True, 2)]}


def test_a_file_gone_before_the_turn_ends_is_not_its_work(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path)
    for name in ("mine.txt", "kept.txt", "shell.txt"):
        before = capture._dirty_baseline(str(repo))
        (repo / "drafts" / name).write_text("m\n", encoding="utf-8")
        _stamp(cap, repo, 1, [] if name == "shell.txt" else [f"drafts/{name}"], before)
    assert set(_claimed(cap, repo)) == {"drafts/mine.txt", "drafts/kept.txt", "drafts/shell.txt"}
    (repo / "drafts" / "mine.txt").unlink()
    _stamp(cap, repo, 1)
    assert set(_claimed(cap, repo)) == {"drafts/kept.txt", "drafts/shell.txt"}
    (repo / "drafts" / "shell.txt").unlink()
    _stamp(cap, repo, 1)
    assert set(_claimed(cap, repo)) == {"drafts/kept.txt"}
    (repo / "drafts" / "kept.txt").unlink()
    _stamp(cap, repo, 2)                                        # a later turn does not settle the first one's
    assert set(_claimed(cap, repo)) == {"drafts/kept.txt"}


def test_a_late_stamp_of_another_turn_does_not_hide_what_this_one_touched(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path)
    _stamp(cap, repo, 2, ["drafts/0000.txt"])
    _stamp(cap, repo, 1)
    _stamp(cap, repo, 2)
    assert _claimed(cap, repo) == {"drafts/0000.txt": [(2, True, 2)]}


def test_a_link_the_turn_touched_is_its_own_file(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path)
    try:
        (repo / "drafts" / "latest.txt").symlink_to("0000.txt")
    except OSError:
        pytest.skip("a symlink needs privileges on Windows")
    _stamp(cap, repo, 1, ["drafts/latest.txt"])
    assert _claimed(cap, repo) == {"drafts/latest.txt": [(1, True, 2)]}
    assert [p["path"] for p in _lines(cap)[0]["dirty"]["paths"]] == ["drafts/", "drafts/latest.txt"]


@pytest.mark.parametrize("home,first,then", [("drafts", "drafts", "."), (".", "drafts", "."), (".", ".", "drafts"), ("drafts", ".", ".")])
@pytest.mark.parametrize("named", ["whole", "from its folder"])
def test_a_turn_that_changes_its_folder_keeps_what_it_touched(tmp_path: Path, home: str, first: str, then: str, named: str) -> None:
    repo, _ = _project(tmp_path)
    cap = capture.TurnCapture(tmp_path / "data", "ALPHA", "cc-0000000b")
    cap.note_origin("claude-code", "s2", str(repo / home))
    file = repo / "drafts" / "0001.txt"
    _stamp(cap, repo / first, 1, [str(file) if named == "whole" else file.relative_to(repo / first).as_posix()])
    _stamp(cap, repo / then, 1)
    assert _claimed(cap, repo) == {"drafts/0001.txt": [(1, True, 2)]}
    assert [p["path"] for p in gitwork.read_stamps(cap.folder / "chat.md")[1]["dirty"]["paths"]] == ["drafts/", "drafts/0001.txt"]


def test_a_touched_file_past_the_first_two_hundred_has_its_lines(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path, 334)
    (repo / "drafts" / "mine.txt").write_text("1\n2\n3\n", encoding="utf-8")
    _stamp(cap, repo, 1, ["drafts/mine.txt"])
    _stamp(cap, repo, 1)
    assert _claimed(cap, repo) == {"drafts/mine.txt": [(1, True, 3)]}
    assert [(p["path"], p["add"]) for p in _lines(cap)[0]["dirty"]["paths"]] == [("drafts/", 400), ("drafts/mine.txt", 3)]


def test_what_a_shell_command_made_past_the_first_two_hundred_is_the_turns(tmp_path: Path) -> None:
    repo, cap = _project(tmp_path, 200)
    before = capture._dirty_baseline(str(repo))
    (repo / "drafts" / "0250.txt").write_text("1\n2\n3\n", encoding="utf-8")
    (repo / "z_new.py").write_text("1\n", encoding="utf-8")
    _stamp(cap, repo, 1, [], before)
    line = _lines(cap)[0]
    assert line["dirty_changed"] == ["drafts/0250.txt", "z_new.py"]
    assert [(p["path"], p.get("n"), p["add"]) for p in line["dirty"]["paths"]] == [
        ("drafts/", 200, 400), ("drafts/0250.txt", None, 3), ("z_new.py", None, 1)]
    assert _claimed(cap, repo) == {"drafts/0250.txt": [(1, False, 3)], "z_new.py": [(1, False, 1)]}
    assert line["dirty"]["files"] == 202


@pytest.mark.parametrize("root,long", [("C:\\repo", "\\\\?\\C:\\"), ("\\\\server\\share\\repo", "\\\\?\\UNC\\server\\share\\")])
def test_a_long_windows_path_is_still_in_its_repository(monkeypatch: pytest.MonkeyPatch, root: str, long: str) -> None:
    import ntpath

    # realpath keeps the long form's prefix on a path of 260 characters and drops it from a short one.
    monkeypatch.setattr(capture.os, "path", ntpath)
    monkeypatch.setattr(ntpath, "realpath", lambda p: long + p.split("\\", 4 if p[0] == "\\" else 1)[-1] if "deep" in p else p)
    monkeypatch.setattr(capture.os, "sep", "\\")
    assert capture._in_repo(root, root, ["drafts\\deep\\a.txt", "b.txt"]) == {"drafts/deep/a.txt", "b.txt"}


def test_a_folder_is_one_line_but_for_what_the_turn_touched(tmp_path: Path) -> None:
    repo, _ = _project(tmp_path, 5)
    (repo / "one").mkdir()
    (repo / "one" / "only.txt").write_text("1\n", encoding="utf-8")
    (repo / "loose.txt").write_text("1\n", encoding="utf-8")
    dirty = capture.work_stamp(str(repo / "drafts"), touched=["0002.txt"])["dirty"]
    assert dirty["files"] == 7
    assert [(p["path"], p.get("n")) for p in dirty["paths"]] == [
        ("drafts/", 4), ("drafts/0002.txt", None), ("loose.txt", None), ("one/only.txt", None)]
