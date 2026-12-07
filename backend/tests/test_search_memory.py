"""The search index keeps no second copy of the chats' turns."""
from __future__ import annotations

from tests.conftest import make_chat

from backend import searchlib

AGENT = "cc-5ea7c001"


def _store_with_a_chat(client, data_root):
    make_chat(data_root, "alpha", AGENT, [
        ("2026-09-01T10:00:00", "Where is the Zebra report?", "The zebra report is in Notes."),
        ("2026-09-01T10:05:00", "Спасибо, Зебра", "  padded answer about the zebra  "),
    ])
    store = client.app.state.store
    store.rebuild()
    searchlib.forget()
    return store


def _turn_rows(idx):
    return {r.id: r for r in idx.rows if r.kind == "turn" and r.id.startswith(AGENT)}


def test_turn_texts_are_the_stores_own_strings(client, data_root):
    store = _store_with_a_chat(client, data_root)
    rows = _turn_rows(searchlib.index(store))
    held = {f"{s.agent_id}#{t['n']}.{role}": t[role]
            for s in store.parsed_sessions() if s.agent_id == AGENT for t in s.turns for role in ("user", "agent")}
    assert rows and set(rows) == set(held)
    # The same object, not an equal copy: an unpadded text costs nothing twice.
    assert rows[f"{AGENT}#1.user"].raw is held[f"{AGENT}#1.user"]
    assert rows[f"{AGENT}#2.agent"].raw == held[f"{AGENT}#2.agent"].strip()


def test_hits_match_the_sessions_table(client, data_root, monkeypatch):
    store = _store_with_a_chat(client, data_root)
    shared = [h.as_dict() for h in searchlib.search(store, "zebra")]
    shared_cyrillic = [h.as_dict() for h in searchlib.search(store, "зебра")]
    searchlib.forget()
    monkeypatch.setattr(type(store), "parsed_sessions", lambda self: [])
    from_table = [h.as_dict() for h in searchlib.search(store, "zebra")]
    assert shared == from_table and len([h for h in shared if h["id"].startswith(AGENT)]) == 3
    assert shared_cyrillic == [h.as_dict() for h in searchlib.search(store, "зебра")]
    assert any(h["id"] == f"{AGENT}#2.user" for h in shared_cyrillic)
