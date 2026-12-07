"""A build after some chats changed replaces only their rows in the tables
derived from the chat logs; the tables equal a fresh full build, row for row
and in the same order (ViewStore._materialize_sessions)."""

import json
import random
import shutil
from pathlib import Path

import pytest

from backend.db import ViewStore
from tests.conftest import make_chat

PROMPTS = [
    "please check the deploy script and tell me what fails in the release step tk_00000001",
    "please check the deploy script and tell me what breaks in the release step tk_00000001",
    "#now write the onboarding text for the settings page and keep it short",
    "#done tk_00000002 the export works now",
    "#important look at the slow terminal list first",
    "a plain question about the board columns and how they sort",
]


def _tables(store: ViewStore) -> dict[str, list[dict]]:
    return {table: store.query(f"SELECT * FROM {table} ORDER BY rowid") for table in store._DERIVED_TABLES}


def _turns(rnd: random.Random, n: int) -> list[tuple[str, str, str]]:
    return [(f"2026-09-0{1 + i // 12}T{(i * 2) % 24:02d}:00:00", rnd.choice(PROMPTS), f"answer {i}") for i in range(n)]


def _fresh(root: Path) -> dict[str, list[dict]]:
    full = ViewStore(root)
    full.rebuild()
    return _tables(full)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_any_sequence_of_chat_changes_matches_a_full_build(data_root: Path, seed: int) -> None:
    rnd = random.Random(seed)
    chats: dict[str, tuple[str, int]] = {}
    for i in range(8):
        agent, project = f"cc-{i:08x}", rnd.choice(["ALPHA", "BETA"])
        chats[agent] = (project, 3)
        make_chat(data_root, project, agent, _turns(rnd, 3))
    store = ViewStore(data_root)
    store.rebuild()
    made = 8
    for step in range(12):
        for _ in range(rnd.choice([1, 1, 2, 3])):
            kind = rnd.choice(["turn", "turn", "twice", "meta", "new", "delete", "move"])
            agent = rnd.choice(sorted(chats))
            project, n = chats[agent]
            folder = data_root / "projects" / project / "chats" / agent
            if kind in ("turn", "twice"):
                n += 2 if kind == "twice" else 1
                make_chat(data_root, project, agent, _turns(random.Random(f"{agent}{n}"), n))
                chats[agent] = (project, n)
            elif kind == "meta":
                # A helper's commands never act: every mark of the chat goes.
                meta = json.loads((folder / "meta.json").read_text())
                meta["helper"] = not meta.get("helper")
                (folder / "meta.json").write_text(json.dumps(meta))
            elif kind == "new":
                agent = f"cc-{made:08x}"
                made += 1
                chats[agent] = (project, 2)
                make_chat(data_root, project, agent, _turns(rnd, 2))
            elif kind == "delete" and len(chats) > 2:
                shutil.rmtree(folder)
                del chats[agent]
            elif kind == "move":
                other = "BETA" if project == "ALPHA" else "ALPHA"
                target = data_root / "projects" / other / "chats" / agent
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(folder), str(target))
                meta = json.loads((target / "meta.json").read_text())
                meta["project"] = other
                (target / "meta.json").write_text(json.dumps(meta))
                chats[agent] = (other, n)
        store.rebuild()
        assert store._chat_layout is not None, "a build after a few changes stays incremental"
        assert _tables(store) == _fresh(data_root), f"step {step}"


def test_only_the_changed_chat_is_made_again(data_root: Path, monkeypatch) -> None:
    rnd = random.Random(5)
    for i in range(4):
        make_chat(data_root, "ALPHA", f"cc-{i:08x}", _turns(rnd, 3))
    store = ViewStore(data_root)
    store.rebuild()
    made: list[str] = []
    real = ViewStore._chat_rows

    def counted(table, sessions, acts_from, groups=()):
        # A turn print's cluster can move with another chat's prints: those
        # are made again whenever their clusters changed.
        if table != "turn_prints":
            made.extend({s.agent_id for s in sessions})
        return real(table, sessions, acts_from, groups)

    monkeypatch.setattr(ViewStore, "_chat_rows", staticmethod(counted))
    make_chat(data_root, "ALPHA", "cc-00000002", _turns(rnd, 4))
    store.rebuild()
    assert set(made) == {"cc-00000002"}
    assert _tables(store) == _fresh(data_root)


def test_a_published_table_that_does_not_match_its_layout_is_written_in_full(data_root: Path) -> None:
    rnd = random.Random(9)
    for i in range(3):
        make_chat(data_root, "ALPHA", f"cc-{i:08x}", _turns(rnd, 3))
    store = ViewStore(data_root)
    store.rebuild()
    # The table no longer holds what the layout says it does.
    store._con.execute("DELETE FROM sessions WHERE rowid = 0")
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(rnd, 5))
    store.rebuild()
    assert _tables(store) == _fresh(data_root)


MARKED = [
    ("2026-09-01T10:00:00", "#now write the release notes", "ok"),
    ("2026-09-01T10:10:00", "#done tk_00000002 the export works", "ok"),
    ("2026-09-01T10:20:00", "#prompt Review checklist\nread the diff twice", "ok"),
    ("2026-09-01T10:30:00", "#vision the board reads like a plan", "ok"),
    ("2026-09-01T10:40:00", "#rule never push on Friday", "ok"),
    ("2026-09-01T10:50:00", "#important look at the slow list first", "ok"),
    ("2026-09-01T11:00:00", "#think tk_00000003", "ok"),
    ("2026-09-01T11:10:00", "#easy tk_00000004", "ok"),
]
MARK_TABLES = ("now_tags", "done_tags", "prompt_marks", "keep_marks", "important_tags", "think_tags", "easy_tags")


def _marks(store: ViewStore, agent: str) -> dict[str, int]:
    return {table: store.query(f"SELECT count(*) AS n FROM {table} WHERE agent_id = ?", (agent,))[0]["n"]
            for table in MARK_TABLES}


@pytest.mark.parametrize("meta", [{"helper": True}, {"capture": "import", "live_from": 5}],
                         ids=["helper", "imported-before-live"])
def test_only_the_meta_changing_when_commands_act_rewrites_the_marks(data_root: Path, meta: dict) -> None:
    agent = "cc-0000aaaa"
    make_chat(data_root, "ALPHA", agent, MARKED)
    make_chat(data_root, "ALPHA", "cc-0000bbbb", MARKED)
    store = ViewStore(data_root)
    store.rebuild()
    before = _marks(store, agent)
    assert all(before.values()), before
    folder = data_root / "projects" / "ALPHA" / "chats" / agent
    saved = json.loads((folder / "meta.json").read_text())
    (folder / "meta.json").write_text(json.dumps({**saved, **meta}))
    parse = next(hit for key, hit in store._chat_cache.items() if agent in key)
    store.rebuild()
    # The chat log did not move: the same parse, only the turn commands act from.
    assert next(hit for key, hit in store._chat_cache.items() if agent in key) is parse
    assert store._chat_layout is not None
    after = _marks(store, agent)
    assert sum(after.values()) < sum(before.values()), after
    assert _tables(store) == _fresh(data_root)


def _many_sessions(n: int, start: int = 0) -> list[tuple[str, str, str]]:
    """Turns a day apart: each is a session of its own."""
    return [(f"2026-09-{1 + (i // 2):02d}T{10 + (i % 2) * 6:02d}:00:00", PROMPTS[i % len(PROMPTS)], f"answer {i}")
            for i in range(start, start + n)]


def test_a_turn_stages_only_the_session_it_changed(data_root: Path, monkeypatch) -> None:
    """tk_4c1b0caa: a turn in a long chat wrote every row of the chat to a
    temp file again (5.4 MB a turn on a 1,041-turn chat). After the chat's
    first change, only the sessions whose rows changed are written; the
    others are copied from the published tables at their place."""
    make_chat(data_root, "ALPHA", "cc-00000001", _many_sessions(20))
    make_chat(data_root, "ALPHA", "cc-00000002", _many_sessions(4))
    store = ViewStore(data_root)
    store.rebuild()
    staged: dict[str, int] = {}
    real = ViewStore._bulk_insert

    def counted(con, table, columns, rows):
        staged[table] = staged.get(table, 0) + len(rows)
        return real(con, table, columns, rows)

    monkeypatch.setattr(ViewStore, "_bulk_insert", staticmethod(counted))
    for n in (21, 22, 23):
        staged.clear()
        make_chat(data_root, "ALPHA", "cc-00000001", _many_sessions(n))
        store.rebuild()
        assert _tables(store) == _fresh(data_root), n
        if n > 21:   # the first change after a full build writes the chat whole
            sessions = store.query("SELECT count(*) AS n FROM sessions WHERE agent_id = 'cc-00000001'")[0]["n"]
            assert sessions > 10
            assert staged.get("sessions__c", 0) <= 2, staged


def test_a_session_changed_in_the_middle_is_staged_in_its_place(data_root: Path) -> None:
    """A rewritten earlier turn (an edited chat): its session is written
    again and lands where it was; the tables still equal a full build."""
    turns = _many_sessions(12)
    make_chat(data_root, "ALPHA", "cc-00000001", turns)
    store = ViewStore(data_root)
    store.rebuild()
    make_chat(data_root, "ALPHA", "cc-00000001", turns + _many_sessions(1, 12))
    store.rebuild()
    edited = list(turns + _many_sessions(1, 12))
    edited[5] = (edited[5][0], "#important a different question in the middle", edited[5][2])
    make_chat(data_root, "ALPHA", "cc-00000001", edited)
    store.rebuild()
    assert _tables(store) == _fresh(data_root)
