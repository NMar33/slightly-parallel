"""gitwork reads a chat's work.jsonl once for all who wait, and then only its new lines."""
from __future__ import annotations

import builtins
import json
import os
import threading
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from backend import gitwork


@pytest.fixture(autouse=True)
def _cold() -> Any:
    gitwork.forget()
    yield
    gitwork.forget()


def _stamp(turn: int, files: int = 3, **more: Any) -> dict[str, Any]:
    paths = [{"path": f"drafts/{i}.png", "add": 0, "del": 0, "new": True} for i in range(files)]
    return {"turn": turn, "at": f"2026-12-01T10:{turn % 60:02d}:00", "head": "h", "commits": [f"{turn:040x}"],
            "started": "2026-12-01T10:00:00", "dirty": {"files": files, "add": 0, "del": 0, "paths": paths}, **more}


def _chat(folder: Path, stamps: list[dict[str, Any]]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "work.jsonl").write_text("".join(json.dumps(s) + "\n" for s in stamps), encoding="utf-8")
    return folder / "chat.md"


def _add(chat: Path, text: str) -> None:
    with open(chat.parent / "work.jsonl", "a", encoding="utf-8", newline="") as f:
        f.write(text)


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    loads = json.loads

    def counted(text: Any, *a: Any, **k: Any) -> Any:
        seen.append(text)
        return loads(text, *a, **k)

    monkeypatch.setattr(gitwork.json, "loads", counted)
    return seen


def test_answers_that_wait_together_read_each_log_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chats = [_chat(tmp_path / "projects/alpha/chats" / f"cc-{i}", [_stamp(i * 100 + n) for n in range(1, 40)]) for i in range(5)]
    opened: Counter[str] = Counter()
    real, ready, slow = builtins.open, threading.Barrier(3), threading.Event()

    def counted(file: Any, *a: Any, **k: Any) -> Any:
        if str(file).endswith("work.jsonl"):
            opened[str(file)] += 1
            slow.wait(0.05)                     # long enough for the others to come
        return real(file, *a, **k)

    monkeypatch.setattr(builtins, "open", counted)
    answers: list[Any] = [None] * 3

    def ask(i: int) -> None:
        ready.wait(10)
        answers[i] = (gitwork.read_stamps(chats[i]), gitwork._stamped_by(chats[i]))

    threads = [threading.Thread(target=ask, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(opened.values()) == [1] * 5
    assert all(len(a[1]) == 5 * 39 and a[1] == answers[0][1] for a in answers)


def test_one_that_fails_does_not_fail_the_next(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = _chat(tmp_path / "projects/alpha/chats/cc-1", [_stamp(1)])
    files, calls = gitwork._stamp_files, []

    def once(chats: Path) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the first one fails")
        return files(chats)

    monkeypatch.setattr(gitwork, "_stamp_files", once)
    with pytest.raises(RuntimeError):
        gitwork._stamped_by(chat)
    assert list(gitwork._stamped_by(chat)) == [f"{1:040x}"]


def test_a_new_line_is_the_only_one_parsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = _chat(tmp_path / "cc-1", [_stamp(n) for n in range(1, 5001)])
    before = gitwork.read_stamps(chat)
    parsed = _count_parses(monkeypatch)
    _add(chat, json.dumps(_stamp(5001)) + "\n")
    after = gitwork.read_stamps(chat)
    assert len(parsed) == 1
    assert len(after) == 5001 and len(before) == 5000       # what a reader holds does not change under it


@pytest.mark.parametrize("change", ["line", "lines", "same turn again", "edit closed", "broken line", "half a line", "half then whole",
                                    "separators", "bad bytes", "cut", "replaced", "start rewritten", "emptied"])
def test_a_read_that_goes_on_equals_a_full_one(tmp_path: Path, change: str) -> None:
    stamps = [_stamp(1), _stamp(2, touched=["drafts/1.png"]), _stamp(3, files=4), _stamp(4, dirty_changed=["drafts/0.png"])]
    chat = _chat(tmp_path / "cc-1", stamps)
    work = chat.parent / "work.jsonl"
    gitwork._read_work_log(chat)
    if change == "line":
        _add(chat, json.dumps(_stamp(5)) + "\n")
    elif change == "lines":
        _add(chat, "".join(json.dumps(_stamp(n, files=n)) + "\n" for n in (5, 6, 7)))
    elif change == "same turn again":
        _add(chat, json.dumps(_stamp(2, files=1)) + "\n")
    elif change == "edit closed":
        _add(chat, json.dumps(_stamp(4, files=0)) + "\n")
    elif change == "broken line":
        _add(chat, '{"turn": 5, "he\n[1]\n\n' + json.dumps(_stamp(6)) + "\n")
    elif change == "half a line":
        _add(chat, json.dumps(_stamp(5))[:40])
    elif change == "half then whole":
        whole = json.dumps(_stamp(5)) + "\n"
        _add(chat, whole[:40])
        gitwork._read_work_log(chat)
        _add(chat, whole[40:])
    elif change == "separators":
        _add(chat, json.dumps(_stamp(5, note="a\u2028b\x85c\rd"), ensure_ascii=False) + "\r\n")
    elif change == "bad bytes":
        with open(work, "ab") as f:
            f.write(b'{"turn": 5, "head": "\xff\xe2\x82"}\n')
    elif change == "cut":
        work.write_text("".join(json.dumps(s) + "\n" for s in stamps[:2]), encoding="utf-8")
    elif change == "replaced":
        new = chat.parent / "new"
        new.write_text("".join(json.dumps(_stamp(n, files=6)) + "\n" for n in range(10, 20)), encoding="utf-8")
        os.replace(new, work)
    elif change == "start rewritten":
        work.write_text(work.read_text(encoding="utf-8").replace('"head": "h"', '"head": "k"', 1) + json.dumps(_stamp(5)) + "\n",
                        encoding="utf-8")
    else:
        work.write_text("", encoding="utf-8")
    went_on = gitwork._read_work_log(chat)
    gitwork.forget()
    full = gitwork._read_work_log(chat)
    assert went_on == full
    assert list(went_on[0]) == list(full[0])


def test_the_same_uncommitted_files_are_kept_once(tmp_path: Path) -> None:
    chat = _chat(tmp_path / "cc-1", [_stamp(n, files=200) for n in range(1, 50)] + [_stamp(50, files=201)])
    gitwork.read_stamps(chat)
    _add(chat, json.dumps(_stamp(51, files=201)) + "\n")
    lists = [s["dirty"]["paths"] for s in gitwork.read_stamps(chat).values()]
    assert [len(p) for p in lists] == [200] * 49 + [201] * 2
    assert len({id(p) for p in lists}) == 2
