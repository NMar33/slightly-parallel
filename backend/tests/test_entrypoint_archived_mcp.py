"""An archived topic is not offered to agents. The agents'
`entrypoints` list leaves it out; the operator's desk still shows it,
marked, the page folds it; unarchived again it is listed again. The other
entry point tools for agents never see it either."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import entrypointlib as E
from backend import mcp
from backend import server as _server
from backend.server import create_app
from tests.conftest import choose_new_topic, make_task
from tests.test_mcp_tools_pass_the_gate import _GatedApi

AGENT = "cc-eparch01"
ARCHIVED_AT = "2026-11-11T12:00:00"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {"project": "alpha", "agent_id": AGENT})
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
        store = c.app.state.store  # type: ignore[attr-defined]
        live = choose_new_topic(store, root, "alpha", AGENT,
                                [("2026-11-01T10:00:00", "#entrypoint the install film", "ok")], name="Install film")
        gone = choose_new_topic(store, root, "alpha", AGENT,
                                [("2026-11-01T10:00:00", "#entrypoint the install film", "ok"),
                                 ("2026-11-01T10:02:00", "ok", "ok"),
                                 ("2026-11-01T10:03:00", "#entrypoint billing dashboard invoices", "ok")],
                                name="Billing dashboard")
        assert live != gone
        tr = mcp.Translator(_GatedApi(c), cwd=str(root))
        tr.ensure()
        yield tr, c, root, live, gone


def _listed(tr: mcp.Translator) -> list[str]:
    return [t["id"] for t in tr.call("entrypoints", {})["topics"]]


def _desk(c: TestClient) -> dict:
    r = c.get("/api/entrypoints/desk?project=alpha")
    assert r.status_code == 200, r.text
    return r.json()


def test_the_agents_list_leaves_out_an_archived_topic_and_takes_it_back_unarchived(env) -> None:
    tr, c, _root, live, gone = env
    store = c.app.state.store  # type: ignore[attr-defined]
    assert set(_listed(tr)) == {live, gone}
    E._rewrite_entry(store, gone, {"archived_at": ARCHIVED_AT})
    assert _listed(tr) == [live]
    # Unarchived again: listed again.
    E._rewrite_entry(store, gone, {"archived_at": ""})
    assert set(_listed(tr)) == {live, gone}


def test_the_desk_answer_is_unchanged_archived_topic_included(env) -> None:
    tr, c, _root, live, gone = env
    store = c.app.state.store  # type: ignore[attr-defined]
    E._rewrite_entry(store, gone, {"archived_at": ARCHIVED_AT})
    desk = _desk(c)
    tiles = {t["id"]: t for t in desk["topics"]}
    assert set(tiles) == {live, gone}
    assert tiles[gone]["archived_at"] == ARCHIVED_AT and tiles[live]["archived_at"] == ""
    # What the desk answers is what desk() builds, archived row included:
    # the agents' filter sits in the translator, not behind the page.
    assert desk == E.desk(store, "alpha")
    tr.call("entrypoints", {})
    assert _desk(c) == desk


def test_the_other_agent_tools_never_reach_an_archived_topic(env) -> None:
    tr, c, _root, _live, gone = env
    store = c.app.state.store  # type: ignore[attr-defined]
    E._rewrite_entry(store, gone, {"archived_at": ARCHIVED_AT})
    # The offer's matches.
    got = tr.call("entrypoint_offer", {"name": "billing dashboard", "why": "the invoices"})
    assert gone not in [h["id"] for h in got["similar"]]
    # Writes onto it are refused.
    task = make_task(c, "Bill the invoices")
    for name, args in [
        ("entrypoint_stop", {"id": gone, "text": "stopped"}),
        ("entrypoint_way", {"id": gone, "way": {"name": "x", "kind": "page", "url": "http://127.0.0.1:1/"}}),
        ("task_control", {"op": "topic", "id": task, "topic": gone}),
    ]:
        with pytest.raises(mcp.ApiError):
            tr.call(name, args)


# ---------------------------------------------------------------------------
# One topic by id: an archived one is read as archived and
# takes no agent write; active and unarchived-again ones work as before.
# ---------------------------------------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x04\x00\x00\x00\x02\x08\x06\x00\x00\x00" + b"\x00" * 20


def _bytes(root: Path) -> dict[str, str]:
    """Every file under the data root by its content, logs and locks aside."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.endswith(".lock") and "logs" not in p.relative_to(root).parts}


def _set(store, eid: str, state: str) -> None:
    if state in ("archived", "unarchived"):
        E._rewrite_entry(store, eid, {"archived_at": ARCHIVED_AT})
    if state == "unarchived":
        E._rewrite_entry(store, eid, {"archived_at": ""})


def test_reading_an_archived_topic_by_id_says_so_and_invites_no_write(env) -> None:
    tr, c, _root, _live, gone = env
    E._rewrite_entry(c.app.state.store, gone, {"archived_at": ARCHIVED_AT})  # type: ignore[attr-defined]
    seen = tr.call("entrypoints", {"id": gone})
    assert seen["id"] == gone and seen["opened"] == "archived" and seen["archived_at"] == ARCHIVED_AT
    assert seen["writer"] == "" and "archived" in seen["next"]
    assert "interpret" not in seen["next"] and "Write its record" not in seen["next"]


def test_interpret_onto_an_archived_topic_is_refused_and_writes_nothing(env) -> None:
    tr, c, root, _live, gone = env
    store = c.app.state.store  # type: ignore[attr-defined]
    E._rewrite_entry(store, gone, {"archived_at": ARCHIVED_AT})
    before = _bytes(root)
    with pytest.raises(mcp.ApiError, match=f"{gone} is archived"):
        tr.call("interpret", {"lens": "entrypoint", "id": gone, "text": "## What\nThe invoices.\n"})
    assert _bytes(root) == before


def _paths(tmp_path: Path, eid: str, way_id: str, task: str) -> dict[str, tuple[str, dict]]:
    png = tmp_path / "shot.png"
    png.write_bytes(PNG)
    return {
        "interpret": ("interpret", {"lens": "entrypoint", "id": eid, "text": "## What\nThe invoices.\n"}),
        "entrypoint_stop": ("entrypoint_stop", {"id": eid, "text": "Stopped at the totals."}),
        "entrypoint_way": ("entrypoint_way", {"id": eid, "way": {"name": "Totals", "kind": "page",
                                                                 "url": "http://127.0.0.1:8140/"}}),
        "entrypoint_shot": ("entrypoint_shot", {"id": eid, "way_id": way_id, "path": str(png)}),
        "task_topic": ("task_control", {"op": "topic", "id": task, "topic": eid}),
        "update_entry": ("update_entry", {"lens": "entrypoint", "id": eid, "changes": {"topic": "Billing"}}),
        "note_write": ("note_write", {"title": "Invoices", "text": "The invoices.", "kind": "context", "entrypoint_id": eid}),
    }


WRITES = ("interpret", "entrypoint_stop", "entrypoint_way", "entrypoint_shot", "task_topic", "update_entry",
          "note_write")


@pytest.mark.parametrize("state", ["active", "archived", "unarchived"])
@pytest.mark.parametrize("path", WRITES)
def test_each_write_by_id_on_an_active_archived_and_unarchived_topic(env, tmp_path: Path, state: str,
                                                                     path: str) -> None:
    tr, c, root, _live, gone = env
    store = c.app.state.store  # type: ignore[attr-defined]
    way = tr.call("entrypoint_way", {"id": gone, "way": {"name": "Invoices", "kind": "page",
                                                         "url": "http://127.0.0.1:8139/"}})["way"]
    task = make_task(c, "Bill the invoices")
    _set(store, gone, state)
    name, args = _paths(tmp_path, gone, way["id"], task)[path]
    if state == "archived":
        desk = _desk(c)
        before = _bytes(root)
        with pytest.raises(mcp.ApiError, match=f"{gone} is archived"):
            tr.call(name, args)
        assert _bytes(root) == before
        assert _desk(c) == desk                     # the page's answer is unchanged
    else:
        tr.call(name, args)


@pytest.mark.parametrize("state", ["active", "archived", "unarchived"])
def test_reading_by_id_on_an_active_archived_and_unarchived_topic(env, state: str) -> None:
    tr, c, _root, _live, gone = env
    _set(c.app.state.store, gone, state)  # type: ignore[attr-defined]
    seen = tr.call("entrypoints", {"id": gone})
    if state == "archived":
        assert seen["opened"] == "archived" and "interpret" not in seen["next"]
    else:
        assert seen["opened"] == "new" and "archived_at" not in seen and "interpret" in seen["next"]
        assert seen["writer"] == AGENT


def test_the_operator_still_finds_an_archived_topic_as_before(env) -> None:
    _tr, c, _root, _live, gone = env
    E._rewrite_entry(c.app.state.store, gone, {"archived_at": ARCHIVED_AT})  # type: ignore[attr-defined]
    # The operator's write onto an archived topic is not found, as before.
    r = c.post(f"/api/entrypoints/{gone}/stops", json={"actor": "operator", "text": "x"})
    assert r.status_code == 404, r.text
    tiles = {t["id"]: t for t in _desk(c)["topics"]}
    assert tiles[gone]["archived_at"] == ARCHIVED_AT


# ---------------------------------------------------------------------------
# The archive lands between the check and the write (critic-b, round 1):
# the outcome is one of two orders, never a write onto an archived topic.
# ---------------------------------------------------------------------------

# Where each path has looked at the topic and not yet committed its write.
# "before": the archive goes in before the wrapped call, else after it.
BARRIERS: dict[str, tuple[str, str, str]] = {
    "update_entry": ("lenses", "rewrite_rows", "before"),    # the critic's barrier
    "interpret": ("E", "may_write_record", "after"),
    "entrypoint_stop": ("E", "_need", "after"),
    "entrypoint_way": ("E", "_need", "after"),
    "entrypoint_shot": ("E", "_need", "after"),
    "task_topic": ("E", "_need", "after"),
    "note_write": ("E", "entry_of", "after"),
}


def _lock_held(csv: Path) -> bool:
    """Whether someone holds the file's lock now: one try, as the product's
    own locks take it (hookshared.try_lock), released at once."""
    from backend.file_safety import lock_path
    from backend.hookshared import try_lock, unlock
    with open(lock_path(csv), "a", encoding="utf-8") as fh:
        if not try_lock(fh):
            return True
        unlock(fh)
        return False


@pytest.mark.parametrize("path", WRITES)
def test_an_archive_between_the_check_and_the_write_never_leaves_a_write_on_an_archived_topic(
        env, tmp_path: Path, monkeypatch, path: str) -> None:
    from backend.routers import lenses
    tr, c, root, _live, gone = env
    store = c.app.state.store  # type: ignore[attr-defined]
    way = tr.call("entrypoint_way", {"id": gone, "way": {"name": "Invoices", "kind": "page",
                                                         "url": "http://127.0.0.1:8139/"}})["way"]
    task = make_task(c, "Bill the invoices")
    name, args = _paths(tmp_path, gone, way["id"], task)[path]
    where, attr, when = BARRIERS[path]
    owner = {"lenses": lenses, "E": E}[where]
    real = getattr(owner, attr)
    seen: dict = {"armed": True}

    def archive() -> None:
        # Another request: the operator archives the topic, from its own
        # thread. Whether it lands first is read from the topics' lock, not
        # from a timed wait (a slow runner outlasted the wait): free, the
        # archive is in before the barrier returns; held by the write, the
        # archive waits for it.
        seen["armed"] = False
        held = _lock_held(root / E.ENTITIES["entrypoint"].csv)
        t = threading.Thread(target=E._rewrite_entry, args=(store, gone, {"archived_at": ARCHIVED_AT}))
        t.start()
        if not held:
            t.join(10)
            assert not t.is_alive()
        seen["archived_first"] = not held
        seen["thread"] = t

    def barrier(*a, **k):
        if seen["armed"] and when == "before":
            archive()
        out = real(*a, **k)
        if seen["armed"] and when == "after":
            archive()
        return out

    monkeypatch.setattr(owner, attr, barrier)
    before = _bytes(root)
    try:
        tr.call(name, args)
        refused = ""
    except mcp.ApiError as exc:
        refused = str(exc)
    seen["thread"].join(10)
    assert not seen["thread"].is_alive()
    assert E.archived_at(E.entry_of(store, gone) or {}) == ARCHIVED_AT
    topics = E.ENTITIES["entrypoint"].csv
    after = _bytes(root)
    written = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k) and k != topics)
    if seen["archived_first"]:
        # Archived before the write committed: refused, and only the archive is written.
        assert f"{gone} is archived" in refused
        assert written == []
    else:
        # The write held the topics' lock: it landed first, the archive after it.
        assert refused == "" and written != []
    # update_entry and interpret recheck under the row's own lock (the
    # archive lands first, then the recheck refuses); the others hold the
    # topics' lock from their look to their write (the archive waits).
    assert seen["archived_first"] is (path in ("update_entry", "interpret"))


# ---------------------------------------------------------------------------
# interpret's commit (critic-b, round 2): the documents first, the count
# last, all under the row's lock from the guard on.
# ---------------------------------------------------------------------------

RECORD = "## What\nThe invoices.\n"


def _count(store, eid: str) -> str:
    return str((E.entry_of(store, eid) or {}).get("versions_n") or "0")


def test_a_full_disk_on_the_first_document_leaves_the_count_as_it_was(env, monkeypatch) -> None:
    import errno

    from backend import keeplib
    tr, c, root, _live, gone = env
    store = c.app.state.store  # type: ignore[attr-defined]
    real = keeplib.atomic_write

    def full(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(keeplib, "atomic_write", full)
    before = _bytes(root)
    with pytest.raises(mcp.ApiError, match="507"):
        tr.call("interpret", {"lens": "entrypoint", "id": gone, "text": RECORD})
    assert _count(store, gone) == "0"
    assert _bytes(root) == before
    # The disk has room again: the same write lands, count 1.
    monkeypatch.setattr(keeplib, "atomic_write", real)
    tr.call("interpret", {"lens": "entrypoint", "id": gone, "text": RECORD})
    assert _count(store, gone) == "1"


def test_an_archive_between_the_guard_and_the_documents_waits_for_the_version(env, monkeypatch) -> None:
    from backend import keeplib
    tr, c, root, _live, gone = env
    store = c.app.state.store  # type: ignore[attr-defined]
    real = keeplib.atomic_write
    seen: dict = {"armed": True}

    def barrier(*a, **k):
        if seen["armed"]:
            # The guard has passed; the first document is next.
            seen["armed"] = False
            t = threading.Thread(target=E._rewrite_entry, args=(store, gone, {"archived_at": ARCHIVED_AT}))
            t.start()
            t.join(0.5)
            seen["archived_first"] = not t.is_alive()
            seen["thread"] = t
        return real(*a, **k)

    monkeypatch.setattr(keeplib, "atomic_write", barrier)
    before = _bytes(root)
    try:
        tr.call("interpret", {"lens": "entrypoint", "id": gone, "text": RECORD})
        refused = ""
    except mcp.ApiError as exc:
        refused = str(exc)
    seen["thread"].join(10)
    assert not seen["thread"].is_alive()
    assert E.archived_at(E.entry_of(store, gone) or {}) == ARCHIVED_AT
    if seen["archived_first"]:
        assert f"{gone} is archived" in refused and _count(store, gone) == "0"
        topics = E.ENTITIES["entrypoint"].csv
        after = _bytes(root)
        assert [k for k in set(before) | set(after) if before.get(k) != after.get(k)] == [topics]
    else:
        # The version went in whole under the lock; the archive came after it.
        assert refused == "" and _count(store, gone) == "1"
        assert "The invoices." in E.record_of(store, E.entry_of(store, gone) or {})
    assert seen["archived_first"] is False
