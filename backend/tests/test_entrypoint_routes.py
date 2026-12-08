"""Entry points over HTTP (routers/entrypoints.py): the desk, one topic's
context and briefing, the port check, and the writes — the operator's from
the page, an agent's (a stop, a way in, a shot, a task's topic) as the MCP
tools send them. Every refusal writes nothing."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import entrypointlib as E
from backend.csvio import append_row
from backend.server import create_app
from tests.conftest import choose_new_topic, make_chat

AGENT = "cc-ep000001"      # the chat the operator kept the topic in (ALPHA)
WORKER = "cc-ep000002"     # a later chat of ALPHA that worked on its task
STRANGER = "cc-ep000003"   # a chat of BETA that names the same task id
RECORD = "## What\nThe install film, the first how-to.\n\n## How\n`npm run dev` then http://localhost:8120\n"
PNG = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x03\x08\x06\x00\x00\x00" + b"\x00" * 40
).decode()


def _snapshot(root: Path) -> dict[str, str]:
    """Every file under the data root with its hash: a refusal must leave it as it was."""
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.name.endswith(".lock") and "projects" not in p.parts:
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


@pytest.fixture()
def world(data_root: Path):
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as c:
        c.headers["X-SP-Via"] = "mcp"
        from tests.conftest import _mark_only_agent_writes
        c.event_hooks["request"].append(_mark_only_agent_writes)
        eid = choose_new_topic(app.state.store, data_root, "ALPHA", AGENT, [
            ("2026-09-01T10:00:00", "one", "a1"),
            ("2026-09-01T10:01:00", "#entrypoint the install film", "noted"),
        ])
        r = c.post(f"/api/entrypoints/{eid}/interpretation", json={"agent_id": AGENT, "text": RECORD})
        assert r.status_code == 200, r.text
        r = c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "10:05", "project": "ALPHA",
                                      "agent_id": "operator", "title": "Voice the install film", "status": "todo"})
        assert r.status_code == 201, r.text
        tid = r.json()["metadata"]["id"]
        make_chat(data_root, "ALPHA", WORKER, [
            ("2026-09-02T09:00:00", "hello", "hi"),
            ("2026-09-02T09:05:00", f"work on {tid} now", "on it"),
            ("2026-09-02T09:30:00", "how is it going", "voiced, three takes"),
            ("2026-09-02T09:40:00", "something else entirely", "ok"),
        ])
        make_chat(data_root, "BETA", STRANGER, [("2026-09-03T09:00:00", f"look at {tid} too", "looked")])
        app.state.store.rebuild()
        yield c, data_root, eid, tid


def test_the_desk_lists_the_topic_with_its_state_ways_and_counts(world) -> None:
    c, _root, eid, tid = world
    desk = c.get("/api/entrypoints/desk?project=ALPHA").json()
    (t,) = desk["topics"]
    assert t["id"] == eid and t["state"] == "active" and t["name"] == "the install film" and t["title"] == "The install film, the first how-to."
    assert t["what"] == "The install film, the first how-to." and t["ways"] == [] and t["stops_n"] == 0
    assert c.get("/api/entrypoints/desk?project=BETA").json()["topics"] == []
    # Static paths are not taken for an entry point id, and the lens still answers.
    assert c.get(f"/api/entrypoints/{eid}").json()["metadata"]["id"] == eid
    assert c.get("/api/entrypoints/desk").status_code == 200


def test_the_operator_names_it_sets_its_state_and_the_old_status_follows(world) -> None:
    c, _root, eid, _tid = world
    assert c.post(f"/api/entrypoints/{eid}/name", json={"name": "The install film"}).status_code == 200
    r = c.post(f"/api/entrypoints/{eid}/state", json={"state": "paused"})
    assert r.status_code == 200 and r.json()["entrypoint"]["status"] == "closed"
    t = c.get("/api/entrypoints/desk?project=ALPHA").json()["topics"][0]
    assert (t["name"], t["state"]) == ("The install film", "paused")
    assert c.post(f"/api/entrypoints/{eid}/state", json={"state": "active"}).json()["entrypoint"]["status"] == "open"


def test_context_counts_the_topics_turns_and_never_another_projects_chat(world) -> None:
    c, root, eid, tid = world
    r = c.post(f"/api/tasks/{tid}/topic", json={"entrypoint_id": eid, "agent_id": WORKER})
    assert r.status_code == 200, r.text
    r = c.post(f"/api/entrypoints/{eid}/stops", json={"agent_id": WORKER, "text": "Voiced, three takes; not uploaded.", "task_id": tid})
    assert r.status_code == 201, r.text
    cx = c.get(f"/api/entrypoints/{eid}/context").json()
    ids = [ch["id"] for ch in cx["chats"]]
    assert ids == [AGENT, WORKER]                      # oldest first; BETA's chat is not here
    origin, worker = cx["chats"]
    assert origin["origin"] and origin["turns"] == [2] and origin["did"] == "made this entry point"
    # The operator named the task in turn 2; the stop was written at the chat's last turn (4).
    assert worker["turns"] == [2, 4] and worker["messages"] == 2
    assert worker["did"] == "Voiced, three takes; not uploaded."
    # The parts add up: every chat's messages are its turns, each once.
    assert sum(ch["messages"] for ch in cx["chats"]) == sum(len(set(ch["turns"])) for ch in cx["chats"])
    assert [k["id"] for k in cx["open"]] == [tid] and cx["done"] == []
    b = cx["briefing"]
    assert b.startswith("# the install film\n") and "## Where it stopped (newest first)" in b
    assert f"- {tid} (todo) Voice the install film" in b and "## Resume" in b and WORKER in b
    assert STRANGER not in b
    # The record goes with it after the ways in: How is in it; What's first paragraph is above.
    assert "## The record\n\n### How\n`npm run dev` then http://localhost:8120" in b
    assert c.get(f"/api/entrypoints/{eid}/briefing").json()["text"] == b


def test_the_briefing_carries_the_record_whole(world) -> None:
    c, _root, eid, _tid = world
    where = "\n".join(f"- brand/films/take{i}.mp4" for i in range(40))
    full = (f"## What\nThe install film.\n\nMore on it.\n\n## Where\n{where}\n\n## How\n`npm run dev`\n\n"
            "## State\nVoiced; the upload waits.\n\n## Next\n- upload\n- the description\n")
    assert c.post(f"/api/entrypoints/{eid}/interpretation", json={"agent_id": AGENT, "text": full}).status_code == 200
    c.post(f"/api/entrypoints/{eid}/ways", json={"way": {"name": "Site", "kind": "site", "url": "https://example.com"}})
    b = c.get(f"/api/entrypoints/{eid}/briefing").json()["text"]
    assert b.index("The install film.\n\nMore on it.") < b.index("## Ways in") < b.index("## The record")
    for head in ("### Where", "### How", "### State", "### Next"):
        assert head in b, head
    assert f"### Where\n{where}\n" in b and "more line" not in b
    assert "Voiced; the upload waits." in b and "- the description" in b


def test_a_long_record_is_kept_whole_and_the_briefing_carries_it_whole(world) -> None:
    c, root, eid, _tid = world
    where = "\n".join(f"- brand/films/take{i}.mp4 — the take {i}, voiced and cut" for i in range(1000))
    state = " ".join(f"word{i}" for i in range(2000))
    full = (f"## What\nThe install film.\n\n## Where\n{where}\n\n## How\n`npm run dev`\n\n"
            f"## State\n{state}\n\n## Next\n- upload\n")
    assert len(full.split()) > 5000 and len(full) > 20_000
    r = c.post(f"/api/entrypoints/{eid}/interpretation", json={"agent_id": AGENT, "text": full})
    assert r.status_code == 200, r.text
    got = c.get(f"/api/entrypoints/{eid}").json()
    assert got["kept"]["versions"][-1]["text"].strip() == full.strip()
    assert (got.get("l2") or got["metadata"].get("l2") or full).strip() == full.strip()
    b = c.get(f"/api/entrypoints/{eid}/briefing").json()["text"]
    assert f"### Where\n{where}\n" in b and f"### State\n{state}\n" in b
    assert c.get(f"/api/entrypoints/{eid}/context").json()["briefing"] == b
    # The file size guard stands, and refuses whole.
    r = c.post(f"/api/entrypoints/{eid}/interpretation", json={"agent_id": AGENT, "text": "x" * 200_001})
    assert r.status_code == 422 and "200000" in r.json()["detail"]


def test_the_other_lenses_keep_their_limit() -> None:
    from backend import keeplib, limits
    assert keeplib.MAX_TEXT == limits.MAX_TEXT == 20_000
    assert keeplib.MAX_RECORD == limits.MAX_ENTRYPOINT_RECORD == 200_000


def test_a_task_of_another_project_cannot_take_the_topic(world, data_root: Path) -> None:
    c, root, eid, _tid = world
    r = c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "11:00", "project": "BETA",
                                  "agent_id": "operator", "title": "Elsewhere", "status": "todo"})
    other = r.json()["metadata"]["id"]
    before = _snapshot(root)
    r = c.post(f"/api/tasks/{other}/topic", json={"entrypoint_id": eid})
    assert r.status_code == 422 and "is a topic of ALPHA" in r.json()["detail"]
    assert _snapshot(root) == before
    assert c.post("/api/tasks/tk_nothere/topic", json={"entrypoint_id": eid}).status_code == 404
    assert c.post(f"/api/tasks/{other}/topic", json={"entrypoint_id": "ep_nothere"}).status_code == 404
    assert _snapshot(root) == before


def test_ways_in_are_checked_by_shape_and_an_agent_cannot_remove_or_overwrite_the_operators(world) -> None:
    c, root, eid, _tid = world
    way = {"name": "Text console", "kind": "page", "url": "http://localhost:8120", "command": "npm run dev",
           "folder": "tool/console", "port": 8120}
    r = c.post(f"/api/entrypoints/{eid}/ways", json={"way": way})
    assert r.status_code == 200, r.text
    wid = r.json()["way"]["id"]
    assert c.post(f"/api/entrypoints/{eid}/ways", json={"way": way}).json()["existing"] is True
    before = _snapshot(root)
    for bad, says in [
        ({"way": {**way, "port": True}}, "port is a whole number"),
        ({"way": {**way, "port": "80a"}}, "port is a whole number"),
        ({"way": {**way, "name": ["Text console"]}}, "name is text, not a list"),
        ({"way": {**way, "kind": "server"}}, "kind is one of"),
        ({"way": {**way, "url": "file:///etc/passwd"}}, "url starts with"),
        ({"way": {"name": "x", "kind": "page"}}, "a way in needs"),
        ({"way": ["Text console"]}, "way is an object"),
        (["way"], "JSON object"),
    ]:
        r = c.post(f"/api/entrypoints/{eid}/ways", json={**bad, "agent_id": AGENT} if isinstance(bad, dict) else bad)
        assert r.status_code == 422 and says in r.json()["detail"], (bad, r.text)
    r = c.post(f"/api/entrypoints/{eid}/ways", json={"id": wid, "way": {**way, "port": 9000}, "agent_id": AGENT})
    assert r.status_code == 422 and "written by the operator" in r.json()["detail"]
    r = c.post(f"/api/entrypoints/{eid}/ways/{wid}/remove", json={"agent_id": AGENT})
    assert r.status_code == 422
    assert _snapshot(root) == before
    assert c.post(f"/api/entrypoints/{eid}/ways/{wid}/remove", json={}).status_code == 200
    assert E.ways_of(root, eid) == []


def test_a_shot_is_an_image_of_one_of_its_ways_and_replacing_keeps_the_history(world) -> None:
    c, root, eid, _tid = world
    wid = c.post(f"/api/entrypoints/{eid}/ways", json={"way": {"name": "Console", "kind": "page", "url": "http://localhost:8120"}}).json()["way"]["id"]
    before = _snapshot(root)
    for bad, says in [
        ({"way_id": wid, "data_base64": base64.b64encode(b"<svg onload=x>").decode()}, "not a PNG"),
        ({"way_id": wid, "data_base64": "%%%"}, "not valid base64"),
        ({"way_id": "ew_other", "data_base64": PNG}, "is not a way in of"),
        ({"way_id": wid, "data_base64": [PNG]}, "base64 text"),
    ]:
        r = c.post(f"/api/entrypoints/{eid}/shots", json={**bad, "agent_id": AGENT})
        assert r.status_code == 422 and says in r.json()["detail"], r.text
    assert _snapshot(root) == before
    r = c.post(f"/api/entrypoints/{eid}/shots", json={"way_id": wid, "data_base64": PNG, "caption": "first", "agent_id": AGENT, "ext": "gif"})
    assert r.status_code == 201, r.text
    shot = r.json()["shot"]
    # The kind is read from the bytes; the file name has no colon (Windows).
    assert shot["file"].endswith(".png") and ":" not in shot["file"] and shot["agent_id"] == AGENT
    assert (shot["width"], shot["height"]) == ("2", "3")
    got = c.get(f"/api/entrypoints/shots/{shot['id']}/file")
    assert got.status_code == 200 and got.headers["content-type"] == "image/png"
    other = base64.b64encode(base64.b64decode(PNG) + b"\x01").decode()
    r = c.post(f"/api/entrypoints/{eid}/shots", json={"way_id": wid, "data_base64": other, "replaces": shot["id"]})
    assert r.status_code == 201 and r.json()["shot"]["author"] == "operator"
    assert [s["id"] for s in E.shots_of(root, eid)] == [r.json()["shot"]["id"]]
    assert c.get("/api/entrypoints/shots/eh_nothere/file").status_code == 404


def test_replacing_a_shot_can_retry_after_a_killed_ledger_update(world, tmp_path):
    client, root, entry_id, _ = world
    way = client.post(f"/api/entrypoints/{entry_id}/ways", json={
        "way": {"name": "Console", "kind": "page", "url": "http://localhost:8120"},
    }).json()["way"]
    url = f"/api/entrypoints/{entry_id}/shots"
    old = client.post(url, json={"way_id": way["id"], "data_base64": PNG}).json()["shot"]
    raw = base64.b64decode(PNG) + b"\x01"
    payload = {"way_id": way["id"], "data_base64": base64.b64encode(raw).decode(), "replaces": old["id"]}
    ready = tmp_path / "before-rewrite"
    code = """
import json
import sys
import time
from pathlib import Path

from backend import entrypointlib
from backend.db import ViewStore

root, entry_id, ready, payload = sys.argv[1:]
rewrite = entrypointlib.rewrite_rows

def pause_before_shots(path, *args, **kwargs):
    if path.name == entrypointlib.SHOTS_FILE:
        Path(ready).touch()
        time.sleep(60)
    return rewrite(path, *args, **kwargs)

entrypointlib.rewrite_rows = pause_before_shots
entrypointlib.add_shot(ViewStore(Path(root)), entry_id, json.loads(payload))
"""
    command = [sys.executable, "-c", code, str(root), entry_id, str(ready), json.dumps(payload)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1]) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), child.poll()
        finally:
            child.kill()
            child.wait(timeout=5)

    before_retry = [row["id"] for row in E.shots_of(root, entry_id)]
    retried = client.post(url, json=payload)
    assert retried.status_code in (200, 201), retried.text
    shot = retried.json()["shot"]
    assert (root / shot["file"]).read_bytes() == raw
    assert [row["id"] for row in E.shots_of(root, entry_id)] == [shot["id"]]
    assert before_retry == [old["id"]]
    replay = client.post(url, json=payload)
    assert replay.status_code == 200, replay.text
    assert replay.json()["shot"]["id"] == shot["id"]
    unrelated = {**old, "id": "eh_outside_this_topic", "entrypoint_id": "ep_other"}
    append_row(root / E.SHOTS_FILE, E.ENTRYPOINT_SHOT_COLUMNS, unrelated)
    assert client.post(url, json={**payload, "replaces": unrelated["id"]}).status_code == 422
    assert [row["id"] for row in E.shots_of(root, entry_id)] == [shot["id"]]


def test_an_already_active_shot_cannot_claim_to_have_replaced_another(world):
    client, root, entry_id, _ = world
    way = client.post(f"/api/entrypoints/{entry_id}/ways", json={
        "way": {"name": "Console", "kind": "page", "url": "http://localhost:8120"},
    }).json()["way"]
    url = f"/api/entrypoints/{entry_id}/shots"
    first = client.post(url, json={"way_id": way["id"], "data_base64": PNG}).json()["shot"]
    other_data = base64.b64encode(base64.b64decode(PNG) + b"\x01").decode()
    second_body = {"way_id": way["id"], "data_base64": other_data}
    second = client.post(url, json=second_body).json()["shot"]
    before = E.shots_of(root, entry_id)

    response = client.post(url, json={**second_body, "replaces": first["id"]})

    assert response.status_code == 422, response.text
    assert f"{second['id']} is already active and did not replace {first['id']}" in response.json()["detail"]
    assert {shot["id"] for shot in before} == {first["id"], second["id"]}
    assert E.shots_of(root, entry_id) == before


def test_stops_are_one_message_per_text_and_task_and_shape_checked(world) -> None:
    c, root, eid, tid = world
    c.post(f"/api/tasks/{tid}/topic", json={"entrypoint_id": eid})
    one = c.post(f"/api/entrypoints/{eid}/stops", json={"agent_id": WORKER, "text": "Stopped at the voice.", "task_id": tid})
    again = c.post(f"/api/entrypoints/{eid}/stops", json={"agent_id": WORKER, "text": "Stopped  at the voice.", "task_id": tid})
    assert one.status_code == 201 and again.status_code == 200 and again.json()["existing"] is True
    before = _snapshot(root)
    for bad in ({"text": ["Stopped"]}, {"text": ""}, {"text": "x" * 1001}, {"text": "ok", "task_id": "tk_other"}):
        r = c.post(f"/api/entrypoints/{eid}/stops", json={**bad, "agent_id": WORKER})
        assert r.status_code == 422, r.text
    # A chat of another project writes nothing on this topic.
    r = c.post(f"/api/entrypoints/{eid}/stops", json={"agent_id": STRANGER, "text": "from BETA"})
    assert r.status_code == 403 and f"agent {STRANGER} is not a member of ALPHA; this topic is ALPHA's" in r.json()["detail"]
    assert c.post("/api/entrypoints/ep_nothere/stops", json={"text": "x"}).status_code == 404
    assert _snapshot(root) == before
    sid = one.json()["stop"]["id"]
    assert c.post(f"/api/entrypoints/{eid}/stops/{sid}/remove", json={"agent_id": WORKER}).status_code == 422
    assert c.post(f"/api/entrypoints/{eid}/stops/{sid}/remove", json={}).status_code == 200
    assert E.stops_of(root, eid) == []


def test_the_operators_fields_are_refused_to_an_agent_on_every_path(world) -> None:
    c, root, eid, _tid = world
    before = _snapshot(root)
    for path, body in [
        (f"/api/entrypoints/{eid}/state", {"state": "dead"}),
        (f"/api/entrypoints/{eid}/name", {"name": "Mine"}),
        (f"/api/entrypoints/{eid}/update", {"status": "closed"}),
        (f"/api/entrypoints/{eid}/update", {"state": "dead"}),
        ("/api/entrypoints", {"project": "ALPHA", "l1": "a topic", "created_date": "2609-01", "created_time": "10:00"}),
        (f"/api/entrypoints/{eid}/interpretation", {"text": "## What\nmine"}),
    ]:
        r = c.post(path, json={**body, "agent_id": WORKER})
        assert r.status_code == 422, (path, r.text)
    assert _snapshot(root) == before
    # The chat that kept it still writes its record, and names it from the operator's words.
    assert c.post(f"/api/entrypoints/{eid}/interpretation", json={"agent_id": AGENT, "text": RECORD + "\n## State\nvoiced\n"}).status_code == 200
    assert c.post(f"/api/entrypoints/{eid}/update", json={"agent_id": AGENT, "topic": "The install film"}).status_code == 200


def _listening() -> tuple[socket.socket, int]:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    # Room for every probe at once: with a backlog of 1, macOS refuses the
    # second connect while the first is not accepted.
    s.listen(16)
    return s, s.getsockname()[1]


def test_the_port_check_answers_open_closed_and_never_a_foreign_host(monkeypatch) -> None:
    s, port = _listening()
    closed_sock = socket.socket()
    closed_sock.bind(("127.0.0.1", 0))
    closed = closed_sock.getsockname()[1]
    closed_sock.close()
    seen: list[tuple[str, int]] = []
    real = E._connect1
    monkeypatch.setattr(E, "_connect1", lambda a, p, t: (seen.append((a, p)), real(a, p, t))[1])
    try:
        got = E.check_ports([
            {"id": "up", "url": f"http://127.0.0.1:{port}/app"},
            {"id": "down", "url": f"http://localhost:{closed}"},
            {"id": "foreign", "url": f"http://example.com:{port}"},
            {"id": "rebind", "url": f"http://127.0.0.1.nip.io:{port}"},
            {"id": "file", "path": "docs/a.md"},
            {"id": "portonly", "port": str(port)},
        ])
    finally:
        s.close()
    by = {g["id"]: g for g in got}
    assert by["up"]["up"] is True and by["portonly"]["up"] is True
    assert by["down"]["up"] is False
    assert by["foreign"]["up"] is None and by["foreign"]["why"] == "not a local address"
    assert by["rebind"]["up"] is None and by["file"]["why"] == "nothing to check"
    assert all(a in ("127.0.0.1", "::1") for a, _ in seen)


def test_the_port_check_is_bounded_when_a_port_never_answers(monkeypatch) -> None:
    import time as _t
    monkeypatch.setattr(E, "_connect1", lambda a, p, t: (_t.sleep(3), True)[1])
    t0 = _t.monotonic()
    got = E.check_ports([{"id": "slow", "url": "http://127.0.0.1:9"}], deadline=0.3)
    assert _t.monotonic() - t0 < 1.5
    assert got[0]["up"] is False and got[0]["why"] == "no answer in time"


def test_the_ports_route_reads_the_topics_ways(world) -> None:
    c, _root, eid, _tid = world
    c.post(f"/api/entrypoints/{eid}/ways", json={"way": {"name": "Site", "kind": "site", "url": "https://example.com"}})
    got = c.get(f"/api/entrypoints/{eid}/ports").json()
    assert got["ways"][0]["up"] is None and got["ways"][0]["why"] == "not a local address"


def test_similar_finds_the_topic_by_its_words(world) -> None:
    c, _root, eid, _tid = world
    got = c.get("/api/entrypoints/similar", params={"project": "ALPHA", "text": "install film how-to"}).json()
    assert got["similar"] and got["similar"][0]["id"] == eid and "entrypoint_way" in got["next"]
    got = c.get("/api/entrypoints/similar", params={"project": "ALPHA", "text": "database migration tool"}).json()
    assert got["similar"] == [] and "#entrypoint" in got["next"]
    assert c.get("/api/entrypoints/similar", params={"project": "ALPHA", "text": "  "}).status_code == 422


def test_the_desk_keeps_an_entrypoint_typed_a_moment_ago_as_a_command_and_shows_no_topic_yet(data_root: Path) -> None:
    make_chat(data_root, "ALPHA", "cc-ep000009", [("2026-09-04T10:00:00", "#entrypoint the release notes", "noted")])
    with TestClient(create_app(data_root=data_root, watch=False)) as c:
        topics = c.get("/api/entrypoints/desk?project=ALPHA").json()["topics"]
        (cmd,) = E.commands(c.app.state.store)  # type: ignore[attr-defined]
    assert topics == [] and cmd["how"] == "pending" and cmd["name"] == "the release notes"


def test_a_status_changed_through_the_generic_update_is_the_state_read_back(world) -> None:
    c, _root, eid, _tid = world
    # The operator's generic update (the lens's /update) still writes status:
    # closed reads as paused, open again as active, whatever state was set.
    assert c.post(f"/api/entrypoints/{eid}/state", json={"state": "active"}).status_code == 200
    assert c.post(f"/api/entrypoints/{eid}/update", json={"status": "closed"}).status_code == 200
    assert c.get("/api/entrypoints/desk?project=ALPHA").json()["topics"][0]["state"] == "paused"
    assert c.post(f"/api/entrypoints/{eid}/state", json={"state": "dead"}).status_code == 200
    assert c.post(f"/api/entrypoints/{eid}/update", json={"status": "open"}).status_code == 200
    assert c.get("/api/entrypoints/desk?project=ALPHA").json()["topics"][0]["state"] == "active"


@pytest.mark.strict_membership
def test_an_agent_clears_a_task_topic_only_in_its_own_project_and_an_unknown_chat_writes_nothing(world) -> None:
    c, root, eid, tid = world
    assert c.post(f"/api/tasks/{tid}/topic", json={"entrypoint_id": eid}).status_code == 200
    before = _snapshot(root)
    # The gate refuses a write on a task of a project the chat is not in.
    r = c.post(f"/api/tasks/{tid}/topic", json={"entrypoint_id": "", "agent_id": STRANGER})
    assert r.status_code == 403 and f"agent {STRANGER} is not a member of ALPHA; this task is ALPHA's" in r.json()["detail"]
    r = c.post(f"/api/entrypoints/{eid}/stops", json={"agent_id": "cc-nowhere1", "text": "from nowhere"})
    assert r.status_code == 403 and "is not a chat Slightly Parallel has recorded" in r.json()["detail"]
    assert _snapshot(root) == before
    assert E.topic_of_task(c.app.state.store, tid)["id"] == eid
    # Its own project's chat clears it; the ledger keeps one row per task.
    assert c.post(f"/api/tasks/{tid}/topic", json={"entrypoint_id": "", "agent_id": WORKER}).status_code == 200
    assert c.post(f"/api/tasks/{tid}/topic", json={"entrypoint_id": eid}).status_code == 200
    rows = [r for r in E._rows(root, E.TOPICS_FILE) if r["task_id"] == tid]
    assert len(rows) == 1 and rows[0]["entrypoint_id"] == eid


def test_context_holds_every_stop_and_every_open_task(world, monkeypatch) -> None:
    c, _root, eid, tid = world
    c.post(f"/api/tasks/{tid}/topic", json={"entrypoint_id": eid})
    for i in range(7):
        assert c.post(f"/api/entrypoints/{eid}/stops", json={"text": f"step {i}"}).status_code == 201
    # A cap on the done tasks never hides an open one.
    monkeypatch.setattr(E, "CONTEXT_TASKS", 0)
    cx = c.get(f"/api/entrypoints/{eid}/context").json()
    assert len(cx["stops"]) == 7 and [k["id"] for k in cx["open"]] == [tid]
    assert c.get("/api/entrypoints/desk?project=ALPHA").json()["topics"][0]["stops_n"] == 7


def test_a_removed_way_is_not_changed_back(world) -> None:
    c, root, eid, _tid = world
    way = {"name": "Console", "kind": "page", "url": "http://localhost:8120"}
    wid = c.post(f"/api/entrypoints/{eid}/ways", json={"way": way, "agent_id": AGENT}).json()["way"]["id"]
    assert c.post(f"/api/entrypoints/{eid}/ways/{wid}/remove", json={}).status_code == 200
    before = _snapshot(root)
    r = c.post(f"/api/entrypoints/{eid}/ways", json={"id": wid, "way": {**way, "port": 8120}, "agent_id": AGENT})
    assert r.status_code == 422
    assert _snapshot(root) == before


@pytest.mark.strict_membership
def test_no_access_to_the_topic_comes_before_its_project_and_answers_403(world) -> None:
    # tk_90c1ba5f: a chat of BETA sets ALPHA's topic on a BETA task. It used
    # to hear the topic is ALPHA's (422); no access is said first and alone.
    c, root, eid, _tid = world
    r = c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "11:00", "project": "BETA",
                                  "agent_id": "operator", "title": "Elsewhere", "status": "todo"})
    other = r.json()["metadata"]["id"]
    before = _snapshot(root)
    r = c.post(f"/api/tasks/{other}/topic", json={"entrypoint_id": eid, "agent_id": STRANGER})
    assert (r.status_code, r.json()["detail"]) == (
        403, f"agent {STRANGER} is not a member of ALPHA; this topic is ALPHA's. The operator adds it on the agent card")
    assert _snapshot(root) == before
