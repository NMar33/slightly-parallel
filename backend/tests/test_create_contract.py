"""Every create answers in one shape.

Two keys, whatever the route wrapped the new thing in:

* ``warnings`` — always a list, empty when there is nothing to say. It used
  to appear only when non-empty, so a caller could not tell "nothing to
  warn about" from "this route has no warnings at all".
* ``existing`` — true when the post found the thing already written and
  wrote nothing, and then the status drops from 201 to 200. Six routes
  detected the repeat and answered 201 anyway, which is exactly the case an
  agent retrying after a timeout cannot read.

The walk below posts to a spread of create routes across the backend —
lens, ledger, per-task, JSON-state and MD-backed — twice each, and holds
both halves of the rule against every one. A new create route belongs in
the list.
"""

from __future__ import annotations

from datetime import datetime

from fastapi.testclient import TestClient

_BASE = {"project": "ALPHA", "agent_id": "alpha-lead-2608-01",
         "created_date": "2608-10", "created_time": "09:00"}


def _task(client: TestClient) -> str:
    r = client.post("/api/tasks", json={
        "project": "ALPHA", "title": "Evidence of the create contract",
        "actor": "operator",
    })
    assert r.status_code == 201, r.text
    return r.json()["metadata"]["id"]


def _cases(client: TestClient) -> list[tuple[str, str, dict]]:
    """(name, path, body) — one per family of create route."""
    tid = _task(client)
    return [
        # A lens create: CSV row plus a detail document.
        ("vision", "/api/visions", {**_BASE, "l1": "One shape for every create",
                                    "horizon": "quarter", "status": "active"}),
        # A note is written through note_write (notelib); an idea is the plain library lens.
        ("idea", "/api/ideas", {**_BASE, "title": "A bare idea"}),
        # A decision carries contract warnings when it falls short.
        ("decision", "/api/decisions", {**_BASE, "decision_text": "Chose X over Y"}),
        # JSON state at the data root, not a CSV.
        ("board", "/api/boards", {"name": "The create contract board"}),
        ("set", "/api/sets", {"name": "One set", "kind": "rule"}),
        # Per-task ledgers.
        ("task note", f"/api/tasks/{tid}/notes",
         {"type": "article", "body": "What the create contract is."}),
        ("calendar entry", "/api/calendar/entries",
         {"project": "ALPHA", "kind": "meeting", "date": "2026-10-01",
          "title": "Review the create contract"}),
        ("doc", "/api/docs", {"project": "ALPHA", "kind": "release", "title": "A doc"}),
    ]


def test_every_create_carries_warnings_as_a_list(client: TestClient) -> None:
    for name, path, body in _cases(client):
        r = client.post(path, json=body)
        assert r.status_code in (200, 201), f"{name}: {r.status_code} {r.text}"
        out = r.json()
        assert isinstance(out.get("warnings"), list), f"{name}: {out!r}"
        assert isinstance(out.get("existing"), bool), f"{name}: {out!r}"


# The creates whose id is the content, so posting the same body twice is
# one row. The rest mint a fresh id on purpose (a set's name may repeat, a
# calendar entry on the same day is a second entry) and answer 201 twice —
# they still carry both keys, which is what the walk above checks.
_IDEMPOTENT = {"vision", "idea", "decision", "board", "task note"}


def test_a_repeated_create_answers_200_and_says_existing(client: TestClient) -> None:
    for name, path, body in _cases(client):
        if name not in _IDEMPOTENT:
            continue
        first = client.post(path, json=body)
        assert first.status_code == 201, f"{name}: {first.text}"
        assert first.json()["existing"] is False, name

        again = client.post(path, json=body)
        assert again.status_code == 200, f"{name}: {again.status_code} {again.text}"
        assert again.json()["existing"] is True, f"{name}: {again.json()!r}"
        assert isinstance(again.json()["warnings"], list), name


def test_the_two_link_routes_keep_created_and_gain_existing(client: TestClient) -> None:
    """``created`` is what the pages read — it stays, beside the new keys."""
    a, b = _task(client), None
    r = client.post("/api/tasks", json={"project": "ALPHA", "title": "The other end",
                                        "actor": "operator"})
    b = r.json()["metadata"]["id"]

    first = client.post(f"/api/tasks/{a}/link", json={"to": b, "kind": "relates"})
    assert first.status_code == 201, first.text
    assert first.json()["created"] is True and first.json()["existing"] is False

    again = client.post(f"/api/tasks/{a}/link", json={"to": b, "kind": "relates"})
    assert again.status_code == 200, again.text
    assert again.json()["created"] is False and again.json()["existing"] is True
    assert again.json()["warnings"] == []


def test_task_note_retry_across_a_minute_boundary_keeps_the_first_id(client, monkeypatch):
    from backend.routers import story

    path = f"/api/tasks/{_task(client)}/notes"
    body = {"type": "article", "body": "One retry", "actor": "operator"}
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-11-28T03:10:59").astimezone())
    first = client.post(path, json=body)
    assert first.status_code == 201
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-11-28T03:11:01").astimezone())
    retry = client.post(path, json={**body, "body": " One retry "})
    assert retry.status_code == 200
    assert retry.json()["existing"] is True
    assert retry.json()["note"]["id"] == first.json()["note"]["id"]
    assert client.get(path).json()["total"] == 1


def test_task_note_retry_window_distinguishes_author_text_and_later_repeat(client, monkeypatch):
    from backend.routers import story

    path = f"/api/tasks/{_task(client)}/notes"
    body = {"type": "article", "body": "Reintroduce the note"}
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-11-28T03:10:59").astimezone())
    first = client.post(path, json=body)
    assert first.status_code == 201
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-11-28T03:12:59").astimezone())
    assert client.post(path, json=body).status_code == 200
    for changed in ({**body, "agent_id": "cc-other"}, {**body, "body": "Different text"},
                    {**body, "template": "alternate"}):
        assert client.post(path, json=changed).status_code == 201
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-11-28T03:13:00").astimezone())
    repeat = client.post(path, json=body)
    assert repeat.status_code == 201
    assert repeat.json()["note"]["id"] != first.json()["note"]["id"]
    assert client.get(path).json()["total"] == 5


def test_concurrent_task_note_retries_keep_one_row(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from backend.routers import story

    path = f"/api/tasks/{_task(client)}/notes"
    barrier = Barrier(2)

    def send(_):
        barrier.wait(timeout=5)
        return client.post(path, json={"type": "article", "body": "Concurrent retry"})

    times = iter(["2026-11-28T03:10:59", "2026-11-28T03:11:01"])
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat(next(times)).astimezone())
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(send, range(2)))
    assert sorted(r.status_code for r in responses) == [200, 201]
    assert len({r.json()["note"]["id"] for r in responses}) == 1
    assert client.get(path).json()["total"] == 1


def test_retry_matches_a_note_saved_with_a_legacy_id(client, monkeypatch):
    from backend.csvio import append_row
    from backend.entities import TASK_NOTE_COLUMNS
    from backend.routers import story

    task = _task(client)
    store = client.app.state.store
    append_row(store.data_root / "task_notes.csv", TASK_NOTE_COLUMNS, {
        "id": "nt_0abc1234", "task_id": task, "project": "ALPHA", "type": "article",
        "template": "note", "body": "Legacy note", "actor": "operator",
        "created_at": "2026-11-28T03:10:59", "updated_at": "2026-11-28T03:10:59",
    })
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-11-28T03:11:01").astimezone())
    retry = client.post(f"/api/tasks/{task}/notes", json={"type": "article", "body": "Legacy note"})
    assert retry.status_code == 200
    assert retry.json()["note"]["id"] == "nt_0abc1234"


def test_notes_with_pipes_in_different_fields_remain_distinct(client, monkeypatch):
    from backend.routers import story

    path = f"/api/tasks/{_task(client)}/notes"
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-11-28T03:10:59").astimezone())
    first = client.post(path, json={"type": "article", "template": "t|operator|x", "body": "y"})
    second = client.post(path, json={"type": "article", "template": "t", "body": "x|operator|y"})
    assert first.status_code == second.status_code == 201
    assert first.json()["note"]["id"] != second.json()["note"]["id"]


def test_task_note_window_uses_elapsed_seconds_across_dst(client, monkeypatch):
    from backend.routers import story

    path = f"/api/tasks/{_task(client)}/notes"

    def clock(when):
        stamp = datetime.fromisoformat(when)
        monkeypatch.setattr(story, "_note_now", lambda: stamp)

    start = {"type": "article", "body": "Spring clock change"}
    clock("2026-10-04T01:59:59+10:00")
    first = client.post(path, json=start)
    clock("2026-10-04T03:00:01+11:00")
    again = client.post(path, json=start)
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["note"]["id"] == first.json()["note"]["id"]


def test_task_note_window_distinguishes_the_repeated_dst_hour(client, monkeypatch):
    from backend.routers import story

    path = f"/api/tasks/{_task(client)}/notes"
    body = {"type": "article", "body": "Autumn clock change"}
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-04-05T02:10:00+11:00"))
    first = client.post(path, json=body)
    monkeypatch.setattr(story, "_note_now", lambda: datetime.fromisoformat("2026-04-05T02:10:00+10:00"))
    second = client.post(path, json=body)
    assert first.status_code == second.status_code == 201
    assert first.json()["note"]["id"] != second.json()["note"]["id"]


def test_task_note_id_collision_keeps_both_notes_independently_editable(client, monkeypatch):
    from backend.routers import story

    path = f"/api/tasks/{_task(client)}/notes"
    monkeypatch.setattr(story, "mint_id", lambda *_: "nt_12345678")
    first = client.post(path, json={"type": "article", "body": "First note"})
    second = client.post(path, json={"type": "article", "body": "Second note"})
    assert first.status_code == second.status_code == 201
    a, b = first.json()["note"]["id"], second.json()["note"]["id"]
    assert a == "nt_12345678" and b != a
    update = client.post(f"/api/tasks/notes/{b}/update", json={"body": "Edited second note"})
    assert update.status_code == 200
    assert {row["id"]: row["body"] for row in client.get(path).json()["notes"]} == {
        a: "First note", b: "Edited second note",
    }
