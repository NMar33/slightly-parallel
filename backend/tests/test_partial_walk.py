"""A build the watcher starts reads only the chats it was told about (a hook's
signal or the watcher's own event, ViewStore.note_chat_changed /
note_watch_event); its tables, agents and chats signature equal a full walk's.
A change nobody reported shows at the next full walk (FULL_WALK_EVERY_S)."""

import json
import os
import random
import time
from pathlib import Path

import pytest

from backend import chatstore
from backend.db import ViewStore
from tests.conftest import closed_folder, make_chat, needs_closed_folders

PROMPTS = ["#now write the notes", "#done tk_00000002 works", "please check the deploy script tk_00000001",
           "#important the slow list", "a plain question"]


def _turns(rnd: random.Random, n: int):
    return [(f"2026-09-0{1 + i // 12}T{(i * 2) % 24:02d}:00:00", rnd.choice(PROMPTS), f"answer {i}") for i in range(n)]


def _state(store: ViewStore) -> dict:
    out: dict[str, object] = {t: store.query(f"SELECT * FROM {t} ORDER BY rowid") for t in store._DERIVED_TABLES}
    out["agents"] = sorted((json.dumps(a, sort_keys=True, default=str) for a in store.agents()))
    return out


def _full(root: Path) -> dict:
    store = ViewStore(root)
    store.rebuild()
    return _state(store)


def _counting_walks(store: ViewStore, monkeypatch) -> list[int]:
    walks = [0]
    real = store._collect_stamps

    def counted(projects):
        walks[0] += 1
        return real(projects)

    monkeypatch.setattr(store, "_collect_stamps", counted)
    return walks


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_told_changes_build_the_same_tables_as_a_full_walk(data_root: Path, monkeypatch, seed: int) -> None:
    rnd = random.Random(seed)
    turns = {}
    for i in range(6):
        agent = f"cc-{i:08x}"
        turns[agent] = 2
        make_chat(data_root, "ALPHA" if i % 2 else "BETA", agent, _turns(rnd, 2))
    project = {f"cc-{i:08x}": "ALPHA" if i % 2 else "BETA" for i in range(6)}
    store = ViewStore(data_root)
    store.rebuild()
    walks = _counting_walks(store, monkeypatch)
    for step in range(10):
        for _ in range(rnd.choice([1, 2])):
            agent = rnd.choice(sorted(turns))
            folder = chatstore.folder(data_root, project[agent], agent)
            how = rnd.choice(["signal", "event", "both", "meta"])
            if how == "meta":
                meta = json.loads((folder / "meta.json").read_text())
                meta["chat_title"] = f"title {step}"
                (folder / "meta.json").write_text(json.dumps(meta))
                store.note_watch_event(str(folder / "meta.json"))
                continue
            turns[agent] += 1
            make_chat(data_root, project[agent], agent, _turns(random.Random(f"{agent}{turns[agent]}"), turns[agent]))
            if how in ("signal", "both"):
                store.note_chat_changed(folder)
            if how in ("event", "both"):
                store.note_watch_event(str(folder / "chat.md"))
        before = walks[0]
        store.rebuild(partial_ok=True)
        assert walks[0] == before, f"step {step}: a told change walked every file"
        assert _state(store) == _full(data_root), f"step {step}"


def test_a_change_nobody_told_shows_at_the_next_full_walk(data_root: Path, monkeypatch) -> None:
    rnd = random.Random(7)
    for i in range(3):
        make_chat(data_root, "ALPHA", f"cc-{i:08x}", _turns(rnd, 2))
    store = ViewStore(data_root)
    store.rebuild()
    # A write that reached neither the hook's signal nor the watcher, while
    # another chat's was told.
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(rnd, 5))
    make_chat(data_root, "ALPHA", "cc-00000000", _turns(rnd, 3))
    store.note_chat_changed(chatstore.folder(data_root, "ALPHA", "cc-00000000"))
    store.rebuild(partial_ok=True)
    assert _state(store) != _full(data_root), "fixture: the lost write must be missing until a full walk"
    monkeypatch.setattr(store, "_last_full_walk", store._last_full_walk - ViewStore.FULL_WALK_EVERY_S)
    assert store.full_walk_due()
    store.rebuild(partial_ok=True)
    assert _state(store) == _full(data_root)


@pytest.mark.parametrize("event", ["new chat", "deleted chat", "a project file that is no source", "a folder event",
                                   "the membership ledger", "a deleted source", "a folder created under projects",
                                   "a folder moved outside projects"])
def test_anything_but_a_known_chat_file_walks_every_file(data_root: Path, monkeypatch, event: str) -> None:
    rnd = random.Random(3)
    for i in range(3):
        make_chat(data_root, "ALPHA", f"cc-{i:08x}", _turns(rnd, 2))
    store = ViewStore(data_root)
    store.rebuild()
    walks = _counting_walks(store, monkeypatch)
    if event == "new chat":
        make_chat(data_root, "ALPHA", "cc-0000ffff", _turns(rnd, 2))
        store.note_chat_changed(chatstore.folder(data_root, "ALPHA", "cc-0000ffff"))
    elif event == "deleted chat":
        folder = chatstore.folder(data_root, "ALPHA", "cc-00000002")
        for f in folder.iterdir():
            f.unlink()
        folder.rmdir()
        store.note_watch_event(str(folder / "chat.md"))
    elif event == "a project file that is no source":
        (data_root / "projects" / "ALPHA" / "notes.txt").write_text("x", encoding="utf-8")
        store.note_watch_event(str(data_root / "projects" / "ALPHA" / "notes.txt"))
    elif event == "a folder created under projects":
        (data_root / "projects" / "GAMMA").mkdir()
        store.note_watch_event(str(data_root / "projects" / "GAMMA"), folder="created")
    elif event == "a folder moved outside projects":
        (data_root / "decision_details").mkdir()
        store.note_watch_event(str(data_root / "decision_details"), folder="moved")
    elif event == "the membership ledger":
        # Which projects list a chat: its area is the chats.
        (data_root / "agent_memberships.csv").write_text("agent_id,project\n", encoding="utf-8")
        store.note_watch_event(str(data_root / "agent_memberships.csv"))
    elif event == "a deleted source":
        tasks = data_root / "tasks.csv"
        tasks.write_text("id,project,title,status\ntk_1,ALPHA,One,todo\n", encoding="utf-8")
        store.rebuild()
        walks[0] = 0
        tasks.unlink()
        store.note_watch_event(str(tasks))
    else:
        store.note_watch_event(None)
    store.rebuild(partial_ok=True)
    assert walks[0] == 1
    assert _state(store) == _full(data_root)


def test_a_build_told_nothing_walks_every_file(data_root: Path, monkeypatch) -> None:
    make_chat(data_root, "ALPHA", "cc-00000000", _turns(random.Random(1), 2))
    store = ViewStore(data_root)
    store.rebuild()
    walks = _counting_walks(store, monkeypatch)
    make_chat(data_root, "ALPHA", "cc-00000000", _turns(random.Random(2), 4))
    store.rebuild(partial_ok=True)  # a command sync run by hand: nothing was noted
    assert walks[0] == 1
    assert _state(store) == _full(data_root)


def test_a_writer_always_walks_every_file(data_root: Path, monkeypatch) -> None:
    make_chat(data_root, "ALPHA", "cc-00000000", _turns(random.Random(1), 2))
    store = ViewStore(data_root)
    store.rebuild()
    walks = _counting_walks(store, monkeypatch)
    store.note_chat_changed(chatstore.folder(data_root, "ALPHA", "cc-00000000"))
    store.rebuild()
    assert walks[0] == 1


def _task_rows(n: int) -> str:
    return "id,project,title,status\n" + "".join(f"tk_{i:08x},ALPHA,Task {i},todo\n" for i in range(n))


def test_a_source_outside_the_chats_moves_its_stamp_without_a_walk(data_root: Path, monkeypatch) -> None:
    """tasks.csv, a note version, the scans: their views rebuild by their own
    file signatures; the walk only had to move their area's stamp."""
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(random.Random(1), 2))
    (data_root / "tasks.csv").write_text(_task_rows(1), encoding="utf-8")
    store = ViewStore(data_root)
    store.rebuild()
    walks = _counting_walks(store, monkeypatch)
    before = dict(store.stamps)
    (data_root / "tasks.csv").write_text(_task_rows(3), encoding="utf-8")
    later = time.time() + 5
    os.utime(data_root / "tasks.csv", (later, later))
    store.note_watch_event(str(data_root / "tasks.csv"))
    store.rebuild(partial_ok=True)
    assert walks[0] == 0
    assert store.stamps["tasks"] >= later > before["tasks"]
    assert len(store.query("SELECT * FROM tasks_mutual")) == 3
    assert _state(store) == _full(data_root)


def test_a_file_no_build_reads_needs_a_build_but_no_walk(data_root: Path, monkeypatch) -> None:
    """The message ledger and write receipts at the root: no view reads them,
    so they cost no walk (they did: every agent message walked every file)."""
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(random.Random(1), 2))
    store = ViewStore(data_root)
    store.rebuild()
    walks = _counting_walks(store, monkeypatch)
    stamps = dict(store.stamps)
    (data_root / "messages.csv").write_text("id,from_agent,to_agent,text\nmsg_1,a,b,hi\n", encoding="utf-8")
    receipt = data_root / "write_requests" / "note" / "abc.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("{}", encoding="utf-8")
    store.note_watch_event(str(data_root / "messages.csv"))
    store.note_watch_event(str(receipt))
    store.rebuild(partial_ok=True)
    assert walks[0] == 0
    assert dict(store.stamps) == stamps
    assert _state(store) == _full(data_root)


def test_every_file_the_stamp_walk_notes_is_a_stamped_source(data_root: Path) -> None:
    """The classifier and the walk name the same places: a file the walk
    stamps that note_watch_event did not know would lose its stamp."""
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(random.Random(1), 2))
    (data_root / "tasks.csv").write_text(_task_rows(1), encoding="utf-8")
    (data_root / "snapshots").mkdir()
    (data_root / "snapshots" / "s1.md").write_text("x", encoding="utf-8")
    (data_root / "note_details" / "nt_00000001").mkdir(parents=True)
    (data_root / "note_details" / "nt_00000001" / "v001.md").write_text("x", encoding="utf-8")
    (data_root / "decision_details").mkdir()
    (data_root / "decision_details" / "dc_00000001.md").write_text("x", encoding="utf-8")
    (data_root / "projects" / "ALPHA" / "architecture").mkdir(parents=True)
    (data_root / "projects" / "ALPHA" / "architecture" / "page.md").write_text("x", encoding="utf-8")
    (data_root / "projects" / "ALPHA" / "goals.csv").write_text("id\n", encoding="utf-8")
    (data_root / "now.json").write_text("{}", encoding="utf-8")
    store = ViewStore(data_root)
    store.rebuild()
    outside = [Path(k).relative_to(data_root).parts for k in store._area_memo]
    outside = [p for p in outside if not (p[0] == "projects" and len(p) > 2 and p[2] == "chats")]
    assert len(outside) >= 7
    assert [p for p in outside if not ViewStore._stamped_source(p)] == []
    for not_a_source in (("messages.csv",), ("write_requests", "note", "a.json"), ("projects", "ALPHA", "x.txt")):
        assert not ViewStore._stamped_source(not_a_source)


def test_mixed_writes_build_the_same_tables_as_a_full_walk(data_root: Path, monkeypatch) -> None:
    rnd = random.Random(4)
    for i in range(4):
        make_chat(data_root, "ALPHA", f"cc-{i:08x}", _turns(rnd, 2))
    (data_root / "tasks.csv").write_text(_task_rows(1), encoding="utf-8")
    store = ViewStore(data_root)
    store.rebuild()
    walks = _counting_walks(store, monkeypatch)
    turns = {f"cc-{i:08x}": 2 for i in range(4)}
    for step in range(12):
        kind = rnd.choice(["chat", "tasks", "message", "note"])
        if kind == "chat":
            agent = rnd.choice(sorted(turns))
            turns[agent] += 1
            make_chat(data_root, "ALPHA", agent, _turns(random.Random(f"{agent}{turns[agent]}"), turns[agent]))
            store.note_watch_event(str(chatstore.folder(data_root, "ALPHA", agent) / "chat.md"))
        elif kind == "tasks":
            (data_root / "tasks.csv").write_text(_task_rows(step + 2), encoding="utf-8")
            store.note_watch_event(str(data_root / "tasks.csv"))
        elif kind == "message":
            with (data_root / "messages.csv").open("a", encoding="utf-8") as fh:
                fh.write(f"msg_{step},a,b,hi\n")
            store.note_watch_event(str(data_root / "messages.csv"))
        else:
            v = data_root / "note_details" / "nt_00000001" / f"v{step:03d}.md"
            v.parent.mkdir(parents=True, exist_ok=True)
            v.write_text(f"version {step}", encoding="utf-8")
            store.note_watch_event(str(v))
        store.rebuild(partial_ok=True)
        assert _state(store) == _full(data_root), f"step {step} ({kind})"
        assert len(store.query("SELECT * FROM tasks_mutual")) == len(_full_tasks(data_root))
    assert walks[0] == 0


def _full_tasks(root: Path) -> list:
    store = ViewStore(root)
    store.rebuild()
    return store.query("SELECT * FROM tasks_mutual")


def test_a_folder_created_outside_projects_needs_no_walk(data_root: Path, monkeypatch) -> None:
    """A new note's folder: its version file comes as its own event, a
    stamped source; the folder alone made every note write walk every file."""
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(random.Random(1), 2))
    store = ViewStore(data_root)
    store.rebuild()
    walks = _counting_walks(store, monkeypatch)
    folder = data_root / "note_details" / "nt_00000009"
    folder.mkdir(parents=True)
    (folder / "v001.md").write_text("a note", encoding="utf-8")
    store.note_watch_event(str(data_root / "note_details"), folder="created")
    store.note_watch_event(str(folder), folder="created")
    store.note_watch_event(str(folder / "v001.md"))
    store.rebuild(partial_ok=True)
    assert walks[0] == 0
    assert store.stamps["rest"] >= (folder / "v001.md").stat().st_mtime
    assert _state(store) == _full(data_root)


def test_the_watcher_passes_a_folder_with_what_happened_to_it(tmp_path: Path) -> None:
    from watchdog.events import DirCreatedEvent, DirMovedEvent, FileModifiedEvent

    from backend.watcher import DebouncedHandler

    told: list[tuple] = []
    handler = DebouncedHandler(lambda: None, delay_ms=10_000, root=tmp_path,
                               on_event=lambda path, **kw: told.append((path, kw)))
    try:
        handler.on_any_event(DirCreatedEvent(str(tmp_path / "note_details")))
        handler.on_any_event(DirMovedEvent(str(tmp_path / "a"), str(tmp_path / "b")))
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "tasks.csv")))
    finally:
        handler.close(wait=1)
    assert told == [(str(tmp_path / "note_details"), {"folder": "created"}),
                    (str(tmp_path / "a"), {"folder": "moved"}),
                    (str(tmp_path / "tasks.csv"), {})]


@needs_closed_folders
def test_a_project_closed_after_a_change_was_told_does_not_stop_the_build(data_root: Path) -> None:
    for project, agent in (("ALPHA", "cc-00000001"), ("BETA", "cc-00000002")):
        make_chat(data_root, project, agent, _turns(random.Random(1), 2))
    store = ViewStore(data_root)
    store.rebuild()
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(random.Random(1), 3))
    for project, agent in (("ALPHA", "cc-00000001"), ("BETA", "cc-00000002")):
        store.note_chat_changed(chatstore.folder(data_root, project, agent))
    with closed_folder(data_root / "projects" / "BETA"):
        store.rebuild(partial_ok=True)
        assert not store.load_errors and _state(store) == _full(data_root)
    store.rebuild()
    assert _state(store) == _full(data_root)


@needs_closed_folders
@pytest.mark.parametrize("exists", ["as this Python answers", "as Python 3.14 answers"])
def test_a_build_after_another_chats_change_sees_a_project_close_and_open(
    data_root: Path, monkeypatch: pytest.MonkeyPatch, exists: str,
) -> None:
    if "3.14" in exists:   # what cannot be looked at is not there, and nothing is raised
        monkeypatch.setattr(Path, "exists", lambda path, **_: os.path.exists(path))
        monkeypatch.setattr(Path, "is_dir", lambda path, **_: os.path.isdir(path))
    alpha = chatstore.folder(data_root, "ALPHA", "cc-00000001")
    make_chat(data_root, "ALPHA", alpha.name, _turns(random.Random(1), 2))
    make_chat(data_root, "BETA", "cc-00000002", _turns(random.Random(1), 2))
    store = ViewStore(data_root)
    store.rebuild()

    def after_a_change(turns: int) -> set[str]:
        make_chat(data_root, "ALPHA", alpha.name, _turns(random.Random(1), turns))
        store.note_chat_changed(alpha)
        store.rebuild(partial_ok=True)
        assert not store.load_errors and _state(store) == _full(data_root)
        return {a["agent_id"] for a in store.agents()} & {alpha.name, "cc-00000002"}

    with closed_folder(data_root / "projects" / "BETA"):
        assert after_a_change(3) == {alpha.name}
        assert after_a_change(4) == {alpha.name}
    assert after_a_change(5) == {alpha.name, "cc-00000002"}


@needs_closed_folders
@pytest.mark.parametrize("mode", [0, 0o400, 0o600])
@pytest.mark.parametrize("closed", ["BETA", "BETA/chats", "BETA/chats/cc-00000002", "BETA/architecture"])
def test_no_closed_folder_of_a_project_stops_a_build(data_root: Path, closed: str, mode: int) -> None:
    for project, agent in (("ALPHA", "cc-00000001"), ("BETA", "cc-00000002")):
        make_chat(data_root, project, agent, _turns(random.Random(1), 2))
    page = data_root / "projects" / "BETA" / "architecture" / "v1.md"
    page.parent.mkdir()
    page.write_text("# Synthetic", encoding="utf-8")
    store = ViewStore(data_root)
    store.rebuild()
    whole = _state(store)
    with closed_folder(data_root / "projects" / closed, mode):
        store.rebuild()
        assert not store.load_errors and "cc-00000001" in {a["agent_id"] for a in store.agents()}
    store.rebuild()
    assert _state(store) == whole


@needs_closed_folders
def test_asked_for_one_chat_the_store_says_when_it_cannot_look(data_root: Path) -> None:
    for project, agent in (("ALPHA", "cc-00000001"), ("BETA", "cc-00000002")):
        make_chat(data_root, project, agent, _turns(random.Random(1), 2))
    store = ViewStore(data_root)
    assert store.captured_agents("cc-00000009") == []
    with closed_folder(data_root / "projects" / "BETA"):
        assert {a["project"] for a in store.captured_agents()} == {"ALPHA"}
        assert [a["agent_id"] for a in store.captured_agents("cc-00000001")] == ["cc-00000001"]
        with pytest.raises(PermissionError):
            store.captured_agents("cc-00000002")
