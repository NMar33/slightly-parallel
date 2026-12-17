"""Notes (notelib.py, routers/notes.py) as an agent writes them through the
MCP tools and the operator reads, ticks and answers them on the Notes page:
the lens row and its versions, pictures, marks that survive a new version,
what waits on the operator, refusals before a request and at the server,
and the identity the tools stamp."""

from __future__ import annotations

import base64
import errno
import json
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import csvio, mcp
from backend import notelib as N
from backend import server as _server
from backend.csvio import read_rows
from backend.entities import NOTE_VERSION_COLUMNS
from backend.db import ViewStore
from backend.server import create_app
from tests.conftest import make_task
from tests.refusals import changed, snapshot
from tests.test_mcp_tools_pass_the_gate import _GatedApi

AGENT = "cc-notes001"
OTHER = "cc-notes002"


def _png(w: int = 8, h: int = 6, salt: bytes = b"") -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00" + salt


def _chat(root: Path, project: str, agent: str) -> None:
    d = root / "projects" / project / "chats" / agent
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({
        "agent_id": agent, "agent_name": "lead", "project": project,
        "created_date": "2611-16", "last_active": "2026-11-16T11:00:00",
    }), encoding="utf-8")
    (d / "chat.md").write_text(f"# Chat log — {agent}\n\n## Turn 1 · 2026-11-16T10:00:00\n**User**: go\n**Agent**: ok\n",
                               encoding="utf-8")


BODY = """# Release checklist

What is left before the release.

## By hand

- [ ] Rotate the signing key
- [x] Write the store text
- [ ] Upload the build

## Text to paste

```copy The store text
A short app for the tide tables.
```

## Pick one

```choice Which icon?
1. The wave
2. The moon
```

Names tk_TASK and nothing else.
"""


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    yield from notes_env(tmp_path, monkeypatch)


def notes_env(tmp_path: Path, monkeypatch):
    """Two projects with a chat each, a server and the MCP translator as AGENT (the fixture `env`)."""
    root = tmp_path / "data"
    for p in ("alpha", "beta"):
        (root / "projects" / p).mkdir(parents=True)
    _chat(root, "alpha", AGENT)
    _chat(root, "beta", OTHER)
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    who = {"project": "alpha", "agent_id": AGENT}
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: dict(who))
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
        c.app.state.store.rebuild()
        task = make_task(c, "Release the tide app", status="doing")
        tr = mcp.Translator(_GatedApi(c), cwd=str(root))
        tr.ensure()
        yield tr, c, root, task, who


def _write(tr: mcp.Translator, task: str, **more) -> dict:
    return tr.call("note_write", {"text": BODY.replace("tk_TASK", task), "kind": "actions", "task_id": task, **more})


@pytest.mark.parametrize(("keyed", "edit_with_base"), [
    (False, False),
    (True, False),
    (False, True),
])
def test_note_retry_after_the_immutable_version_was_written(
    tmp_path: Path, keyed: bool, edit_with_base: bool,
) -> None:
    root = tmp_path / "data"
    _chat(root, "alpha", AGENT)
    store = ViewStore(data_root=root)
    body: dict[str, object] = {
        "agent_id": AGENT, "project": "alpha", "kind": "actions",
        "text": "# Release checklist\n\n- [ ] Upload the build\n",
    }
    if edit_with_base:
        created = N.write(store, dict(body))
        body = {
            "agent_id": AGENT, "id": created["id"], "base": 1, "kind": "actions",
            "text": "# Release checklist\n\n- [x] Upload the build\n- [ ] Tag the commit\n",
        }
    if keyed:
        body["request_id"] = "restart-note"
    ready = tmp_path / "version-published"
    interrupted = """
import json
import sys
from pathlib import Path

from backend import notelib
from backend.db import ViewStore

root, ready, body = sys.argv[1:]
write_atomic = notelib.atomic_write


def stop_before_current_document(path, text, *args, **kwargs):
    if path.parent.name == "note_details":
        Path(ready).touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted note was released")
    return write_atomic(path, text, *args, **kwargs)


notelib.atomic_write = stop_before_current_document
notelib.write(ViewStore(data_root=Path(root)), json.loads(body))
"""
    command = [sys.executable, "-c", interrupted, str(root), str(ready), json.dumps(body)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as writer:
        try:
            deadline = time.monotonic() + 15
            while writer.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert writer.poll() is None and ready.exists()
        finally:
            writer.kill()
            writer.communicate(timeout=10)

    versions_before = read_rows(root / "note_versions.csv")
    assert len(versions_before) == (2 if edit_with_base else 1)
    answer = N.write(ViewStore(data_root=root), body)
    assert answer["existing"] is True
    assert answer["version"] == (2 if edit_with_base else 1)
    assert [note["id"] for note in read_rows(root / "notes.csv")] == [versions_before[-1]["note_id"]]
    assert answer["id"] == versions_before[-1]["note_id"]
    assert read_rows(root / "note_versions.csv") == versions_before


@pytest.mark.parametrize(("action", "ledger"), [
    ("write", "notes.csv"),
    ("write-with-image", "note_versions.csv"),
    ("comments", "note_comments.csv"),
    ("marks", "note_marks.csv"),
    ("images", "note_images.csv"),
    ("archive", "notes.csv"),
])
@pytest.mark.parametrize("fault", ["encoding", "io"])
def test_note_write_classifies_csv_read_failures(env, monkeypatch, action, ledger, fault):
    tr, c, root, task, _who = env
    note_id = _write(tr, task)["id"]
    image = {"data_base64": base64.b64encode(_png()).decode("ascii"), "name": "image.png"}
    headers = {mcp.VIA_HEADER: mcp.VIA_VALUE}
    if action in ("write", "write-with-image"):
        url = "/api/notes/write"
        body = {"project": "alpha", "agent_id": AGENT, "text": "# New note", "kind": "actions"}
        if action == "write-with-image":
            body["images"] = [image]
    else:
        url = f"/api/notes/{note_id}/{action}"
        if action == "images":
            body = {"agent_id": AGENT, **image}
        else:
            headers = {}
            item = next(it for it in N.parse(note_id, BODY)["items"] if it["type"] == "check")
            body = {
                "archive": {},
                "comments": {"text": "feedback", "request_id": "feedback-1"},
                "marks": {"kind": "tick", "item": item["id"], "value": True},
            }[action]
    path = root / ledger
    if not path.exists():
        path.write_bytes(b"id\n")
    if fault == "encoding":
        path.write_bytes(path.read_bytes() + b"\xff\n")
    else:
        def read_fault(target, *args, **kwargs):
            if target == path:
                raise OSError(errno.EIO, "injected read error")
            return open(target, *args, **kwargs)

        monkeypatch.setattr(csvio, "open", read_fault, raising=False)
    before = snapshot(root)
    source = path.read_bytes()

    result = c.post(url, json=body, headers=headers)

    assert result.status_code == (409 if fault == "encoding" else 503), result.text
    detail = result.json()["detail"]
    assert ledger in detail
    assert ("invalid UTF-8" if fault == "encoding" else "cannot be read") in detail
    assert "codec" not in detail and "injected" not in detail
    assert path.read_bytes() == source
    assert snapshot(root) == before


@pytest.mark.parametrize(("ledger", "revision"), [
    ("notes.csv", False),
    ("note_versions.csv", False),
    ("note_versions.csv", True),
    ("note_images.csv", False),
    ("note_images.csv", True),
])
def test_note_append_tail_failure_keeps_its_files(env, monkeypatch, ledger, revision):
    _tr, c, root, _task, _who = env
    image = {"data_base64": base64.b64encode(_png()).decode("ascii"), "name": "seed.png"}
    headers = {mcp.VIA_HEADER: mcp.VIA_VALUE}
    seed = c.post("/api/notes/write", json={
        "project": "alpha", "agent_id": AGENT, "text": "# Seed", "kind": "actions", "images": [image],
    }, headers=headers)
    assert seed.status_code == 200, seed.text
    note_id = seed.json()["id"]
    path = root / ledger
    before = snapshot(root)

    def fail_tail(target, mode="r", *args, **kwargs):
        if target == path and mode == "rb":
            raise OSError(errno.EIO, "injected tail read error")
        return open(target, mode, *args, **kwargs)

    monkeypatch.setattr(csvio, "open", fail_tail, raising=False)
    upload = {"data_base64": base64.b64encode(_png(w=9)).decode("ascii"), "name": "change.png"}
    body = {"project": "alpha", "agent_id": AGENT, "text": "# Change",
            "kind": "actions", "images": [upload]}
    if revision:
        body["id"] = note_id

    result = c.post("/api/notes/write", json=body, headers=headers)

    assert result.status_code == 503, result.text
    assert f"{ledger} cannot be read" in result.json()["detail"]
    assert snapshot(root) == before


def test_hash_matches_the_page() -> None:
    # The same vectors the frontend's render/model test holds.
    assert N.hash_of("hello") == "4f9f2cab"
    assert N.hash_of("Привет 👋") == "eb9ef6cd"


def test_a_note_is_written_through_the_tool_with_its_chat_and_task(env) -> None:
    tr, c, root, task, _who = env
    out = _write(tr, task)
    nid = out["id"]
    assert out["reply_instruction"] == f"Include note ID {nid} in your reply to the operator."
    assert nid.startswith("nt_") and out["version"] == 1 and out["kind"] == "actions"
    assert out["title"] == "Release checklist"
    assert out["open"] == {"to_tick": 2, "ticked": 1, "to_answer": 1, "answered": 0, "to_copy": 0, "copies": 1}
    row = next(r for r in read_rows(root / "notes.csv") if r["id"] == nid)
    assert (row["agent_id"], row["project"], row["task_id"], row["versions_n"]) == (AGENT, "alpha", task, "1")
    v = read_rows(root / "note_versions.csv")
    assert [(x["note_id"], x["n"], x["agent_id"]) for x in v] == [(nid, "1", AGENT)]
    assert (root / v[0]["file"]).read_text(encoding="utf-8").startswith("# Release checklist")
    feed = c.get("/api/notes/feed?project=alpha").json()
    assert [n["id"] for n in feed["notes"]] == [nid]
    assert feed["entities"][task]["title"] == "Release the tide app"
    assert feed["entities"][task]["status"] == "doing"
    assert feed["notes"][0]["open"]["to_tick"] == 2
    # The lens detail and search still read it.
    c.app.state.store.rebuild()
    assert c.get(f"/api/notes/{nid}").status_code == 200
    by_task = c.get(f"/api/notes/feed?task={task}").json()["notes"]
    assert [n["id"] for n in by_task] == [nid]


def test_marks_survive_a_new_version_for_items_that_did_not_change(env) -> None:
    tr, c, _root, task, _who = env
    nid = _write(tr, task)["id"]
    items = N.parse(nid, c.get(f"/api/notes/{nid}/full").json()["body"])["items"]
    key = next(i["id"] for i in items if i["type"] == "check" and i["text"] == "Rotate the signing key")
    upload = next(i["id"] for i in items if i["type"] == "check" and i["text"] == "Upload the build")
    choice = next(i["id"] for i in items if i["type"] == "choice")
    copy = next(i["id"] for i in items if i["type"] == "copy")
    assert c.post(f"/api/notes/{nid}/marks", json={"item": key, "kind": "tick", "value": True}).status_code == 200
    assert c.post(f"/api/notes/{nid}/marks", json={"item": upload, "kind": "tick", "value": True}).status_code == 200
    assert c.post(f"/api/notes/{nid}/marks", json={"item": choice, "kind": "answer", "value": 1}).status_code == 200
    assert c.post(f"/api/notes/{nid}/marks", json={"item": copy, "kind": "copy"}).status_code == 200
    back = tr.call("notes", {"id": nid})
    asked = next(x for x in back["operator"] if "question" in x)
    assert asked["answer"] == {"number": 2, "option": "The moon"}
    assert {x["item"]: x["ticked"] for x in back["operator"] if "item" in x} == {
        "Rotate the signing key": True, "Write the store text": True, "Upload the build": True}
    # v2 changes one item's text: its tick goes, the others stay.
    text2 = BODY.replace("tk_TASK", task).replace("Upload the build", "Upload the signed build")
    with pytest.raises(mcp.ApiError, match="is at v1 now, not v3"):
        tr.call("note_write", {"id": nid, "text": text2, "kind": "actions", "base": 3})
    out = tr.call("note_write", {"id": nid, "text": text2, "kind": "actions", "base": 1})
    assert out["reply_instruction"] == f"Include note ID {nid} in your reply to the operator."
    assert out["version"] == 2
    assert out["open"]["to_tick"] == 1 and out["open"]["answered"] == 1
    full = c.get(f"/api/notes/{nid}/full").json()
    assert full["versions"] == 2 and [h["n"] for h in full["history"]] == [1, 2]
    assert full["task"] == task  # kept from v1
    old = c.get(f"/api/notes/{nid}/full?v=1").json()
    assert "Upload the build" in old["body"] and old["version"] == 1


def test_the_operator_marks_and_an_agent_cannot(env) -> None:
    tr, c, root, task, _who = env
    nid = _write(tr, task)["id"]
    items = N.parse(nid, c.get(f"/api/notes/{nid}/full").json()["body"])["items"]
    choice = next(i["id"] for i in items if i["type"] == "choice")
    before = snapshot(root, skip=("logs/",))
    for body, says in [
        ({"item": choice, "kind": "answer", "value": 5}, "option's index"),
        ({"item": f"{nid}:k:00000000", "kind": "tick", "value": True}, "is not a check"),
        ({"item": choice, "kind": "tick", "value": True}, "is not a check"),
        ({"item": choice, "kind": "smile"}, "kind is one of"),
    ]:
        r = c.post(f"/api/notes/{nid}/marks", json=body)
        assert r.status_code == 422 and says in r.json()["detail"], r.text
    r = c.post(f"/api/notes/{nid}/marks", json={"item": choice, "kind": "answer", "value": 0, "agent_id": AGENT})
    assert r.status_code in (403, 422)
    assert not changed(before, snapshot(root, skip=("logs/",)))
    # Taking an answer back clears it.
    c.post(f"/api/notes/{nid}/marks", json={"item": choice, "kind": "answer", "value": 0})
    c.post(f"/api/notes/{nid}/marks", json={"item": choice, "kind": "answer", "value": ""})
    assert choice not in c.get("/api/notes/feed").json()["marks"]["answers"]


def test_comments_are_visible_on_the_page_and_to_agents_across_revisions(env) -> None:
    tr, c, _root, task, who = env
    nid = _write(tr, task)["id"]
    feed = f"/api/notes/feed?project=alpha&task={task}"
    full = f"/api/notes/{nid}/full"
    endpoint = f"/api/notes/{nid}/comments"
    original = c.get(full).json()
    initial = c.get(feed)
    assert initial.json()["comments"] == []
    parsed = N.parse(nid, original["body"])["items"]
    point = next(i["id"] for i in parsed if i.get("text") == "Rotate the signing key")
    choice = next(i["id"] for i in parsed if i["type"] == "choice")

    payload = {"item": point, "section": "By hand", "text": "  Need one more check.\nTry it offline.  ",
               "request_id": "offline-check"}
    posted = c.post(endpoint, json=payload)
    assert posted.status_code == 200, posted.text
    comment = posted.json()["comment"]
    assert comment == {
        "id": comment["id"], "note_id": nid, "item": point, "text": "Need one more check.\nTry it offline.",
        "at": comment["at"], "version": 1, "section": "By hand", "label": "Rotate the signing key",
    }
    assert c.post(endpoint, json=payload).json()["comment"] == comment
    assert c.post(endpoint, json={**payload, "text": "Different"}).status_code == 422
    note_level = c.post(endpoint, json={"text": "Overall comment"}).json()["comment"]
    assert note_level["item"] is None and note_level["section"] == note_level["label"] == ""
    answered = c.post(endpoint, json={"item": choice, "text": "Why?"}).json()["comment"]
    assert answered["label"] == "Which icon?"
    updated = c.get(feed, headers={"If-None-Match": initial.headers["ETag"]})
    assert updated.status_code == 200
    assert updated.json()["comments"] == [comment, note_level, answered]
    assert c.get(full).json()["body"] == original["body"]
    assert c.get("/api/notes/feed?task=tk_00000000").json()["comments"] == []

    who.update(project="beta", agent_id=OTHER)
    other = tr.call("note_write", {"text": "# Other project", "kind": "report"})["id"]
    assert c.post(f"/api/notes/{other}/comments", json={"text": "Other project"}).status_code == 200
    assert c.get(feed).json()["comments"] == [comment, note_level, answered]
    who.update(project="alpha", agent_id=AGENT)

    before_revision = c.get(feed).headers["ETag"]
    tr.call("notes", {"id": nid})  # the agent reads the comments before its next version
    tr.call("note_write", {"id": nid, "base": 1, "kind": "actions", "text": "# Revised\n\n- [ ] An unrelated item"})
    # The revision has neither point: both comments stand on v1 and say so (the page lists them as earlier).
    after = [{**comment, "earlier_version": 1}, note_level, {**answered, "earlier_version": 1}]
    revised = c.get(feed, headers={"If-None-Match": before_revision})
    assert revised.status_code == 200
    assert revised.json()["notes"][0]["versions"] == 2
    assert revised.json()["comments"] == after
    assert c.post(endpoint, json=payload).json()["comment"] == comment
    assert c.post(endpoint, json={**payload, "request_id": "new"}).status_code == 422
    assert c.get(full).json()["comments"] == after
    assert tr.call("notes", {"id": nid})["comments"] == after
    assert c.post(f"/api/notes/{nid}/archive", json={"archived": True}).status_code == 200
    assert c.post(endpoint, json={"text": "Closed"}).status_code == 422
    assert c.post(endpoint, json=payload).json()["comment"] == comment
    assert c.get("/api/notes/feed?archived=true").json()["comments"] == after


def test_comments_validate_the_writer_and_distinguish_identical_points_by_section(env) -> None:
    tr, c, root, task, _who = env
    alike = "# Review\n\n- [ ] Check\n\n## Again\n\n- [ ] Check"
    # note_write refuses two points that read the same (tk_0e955550); a note
    # written before that may hold them: its version is written here directly.
    with pytest.raises(mcp.ApiError, match="two checklist lines read the same"):
        tr.call("note_write", {"text": alike, "kind": "review"})
    nid = tr.call("note_write", {"text": "# Review\n\n- [ ] Check first", "kind": "review"})["id"]
    rel = f"note_details/{nid}/v002-old.md"
    (root / rel).write_text(alike, encoding="utf-8")
    csvio.append_row(root / N.VERSIONS_FILE, NOTE_VERSION_COLUMNS, {
        "id": f"{nid}#2", "note_id": nid, "n": "2", "at": "2026-12-15T23:00:00", "agent_id": AGENT,
        "title": "Review", "kind": "review", "words": "4", "file": rel})
    other = _write(tr, task)["id"]
    point = f"{nid}:k:{N.hash_of('Check')}"
    endpoint = f"/api/notes/{nid}/comments"
    before = snapshot(root, skip=("logs/",))
    for extra in (
        {"text": " \n "}, {"text": "🌱" * 1001}, {"text": ["word"]},
        {"item": point}, {"item": point, "section": "Absent"},
        {"item": f"{other}:k:{N.hash_of('Rotate the signing key')}"},
        {"section": ""}, {"request_id": "invalid whitespace"},
    ):
        r = c.post(endpoint, json={"text": "Comment", **extra})
        assert r.status_code == 422, r.text
    denied = c.post(endpoint, json={"text": "Agent comment", "actor": "operator", "agent_id": AGENT})
    assert denied.status_code in (403, 422)
    assert not changed(before, snapshot(root, skip=("logs/",)))
    for section in ("", "Again"):
        r = c.post(endpoint, json={"item": point, "section": section, "text": "Comment"})
        assert r.status_code == 200 and r.json()["comment"]["section"] == section


def test_pictures_are_stored_and_the_text_names_them_by_id(env, tmp_path: Path) -> None:
    tr, c, root, task, _who = env
    shot = tmp_path / "shots" / "home.png"
    shot.parent.mkdir()
    shot.write_bytes(_png())
    text = "# Review\n\n```gallery\n![The home page](home.png)\n```\n"
    out = tr.call("note_write", {"text": text, "kind": "review", "images": [{"path": str(shot), "caption": "Home"}]})
    nid = out["id"]
    full = c.get(f"/api/notes/{nid}/full").json()
    img = full["images"][0]
    assert img["id"].startswith("ni_") and (img["width"], img["height"]) == (8, 6)
    assert f"![The home page]({img['id']})" in full["body"]
    assert out["unknown_images"] == []
    r = c.get(img["src"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    other = tmp_path / "shots" / "menu.png"
    other.write_bytes(_png(salt=b"x"))
    got = tr.call("note_image", {"id": nid, "path": str(other), "caption": "The menu"})
    assert got["markdown"] == f"![The menu]({got['image']['id']})"
    assert len(c.get(f"/api/notes/{nid}/full").json()["images"]) == 2
    bad = tmp_path / "shots" / "fake.png"
    bad.write_bytes(b"not a picture")
    with pytest.raises(mcp.ApiError, match="not a PNG"):
        tr.call("note_image", {"id": nid, "path": str(bad)})


def test_the_first_option_is_an_answer_and_a_gallery_does_not_stop_a_mark(env, tmp_path: Path) -> None:
    """The page sends the option's index, 0 for the first; and a note with
    pictures above its choice and steps is marked like any other (the
    gallery has no id: a mark used to answer 404 there)."""
    tr, c, _root, _task, _who = env
    shot = tmp_path / "one.png"
    shot.write_bytes(_png())
    text = ("# Layouts\n\n```gallery\n![One page](one.png)\n```\n\n"
            "```choice Which layout ships?\n1. One page\n2. Two steps\n```\n\n- [ ] Tell the team\n")
    nid = tr.call("note_write", {"text": text, "kind": "review", "images": [{"path": str(shot)}]})["id"]
    items = N.parse(nid, c.get(f"/api/notes/{nid}/full").json()["body"])["items"]
    choice = next(i["id"] for i in items if i["type"] == "choice")
    step = next(i["id"] for i in items if i["type"] == "check")
    assert c.post(f"/api/notes/{nid}/marks", json={"item": choice, "kind": "answer", "value": 0}).status_code == 200
    assert c.post(f"/api/notes/{nid}/marks", json={"item": step, "kind": "tick", "value": True}).status_code == 200
    marks = c.get("/api/notes/feed").json()["marks"]
    assert marks["answers"][choice] == 0 and marks["ticks"][step] is True
    asked = next(x for x in tr.call("notes", {"id": nid})["operator"] if "question" in x)
    assert asked["answer"] == {"number": 1, "option": "One page"}


def test_shapes_an_agent_sends_wrong_are_refused_before_a_request(env) -> None:
    tr, _c, root, task, _who = env
    before = snapshot(root, skip=("logs/",))
    calls = len(tr.api.calls)
    for args, says in [
        ({"text": ["# x"], "kind": "plan"}, "text is text, not a list"),
        ({"kind": "plan"}, "text is required"),
        ({"text": "# x"}, "kind is required"),
        ({"text": "# x", "kind": "plan", "images": "a.png"}, "images is a list"),
        ({"text": "# x", "kind": "plan", "images": [{"path": str(root / "nothere.png")}]}, "is not a file"),
        ({"text": "# x", "kind": "plan", "base": True}, "base is an integer, not a boolean"),
        ({"text": "# x", "kind": "plan", "task_id": [task]}, "task_id is text"),
    ]:
        with pytest.raises(mcp.ApiError, match=says):
            tr.call("note_write", args)
    assert len(tr.api.calls) == calls
    assert not changed(before, snapshot(root, skip=("logs/",)))


def test_the_server_refuses_what_it_cannot_keep(env) -> None:
    tr, c, root, task, who = env
    before = snapshot(root, skip=("logs/",))
    for args, says in [
        ({"text": "# x", "kind": "memo"}, "kind is one of"),
        ({"text": "no title here", "kind": "plan"}, "a note has a title"),
        ({"text": "# x", "kind": "plan", "task_id": "tk_00000000"}, "is not a task"),
        ({"text": "# x", "kind": "plan", "entrypoint_id": "ep_00000000"}, "is not an entry point"),
        ({"text": "# x", "kind": "plan", "id": "nt_00000000"}, "is not a note"),
        ({"text": "# x", "kind": "plan", "replaces": "nt_00000000"}, "is not an older note"),
    ]:
        with pytest.raises(mcp.ApiError, match=says):
            tr.call("note_write", args)
    assert not changed(before, snapshot(root, skip=("logs/",)))
    nid = _write(tr, task)["id"]
    # A chat of another project does not write this note's next version.
    who.update({"project": "beta", "agent_id": OTHER})
    c.app.state.store.rebuild()
    with pytest.raises(mcp.ApiError, match="is not a member of alpha; this note is alpha.s"):
        tr.call("note_write", {"id": nid, "text": "# x", "kind": "plan"})


def test_an_agent_writing_over_plain_http_is_refused(env) -> None:
    _tr, c, root, _task, _who = env
    before = snapshot(root, skip=("logs/",))
    r = c.post("/api/notes/write", json={"agent_id": AGENT, "project": "alpha", "text": "# x", "kind": "plan"})
    assert r.status_code == 422 and "MCP" in r.json()["detail"]
    r = c.post("/api/notes", json={"agent_id": AGENT, "project": "alpha", "title": "x",
                                   "created_date": "2611-16", "created_time": "10:00"})
    assert r.status_code == 422
    assert not changed(before, snapshot(root, skip=("logs/",)))


def test_the_operator_archives_and_a_newer_note_replaces(env) -> None:
    tr, c, _root, task, _who = env
    old = _write(tr, task)["id"]
    new = tr.call("note_write", {"text": "# Release checklist, second\n\nNewer.", "kind": "actions", "replaces": old})["id"]
    feed = {n["id"]: n for n in c.get("/api/notes/feed").json()["notes"]}
    assert feed[old]["replaced_by"] == new and feed[new]["replaces"] == [old]
    assert c.post(f"/api/notes/{old}/archive", json={"archived": True}).status_code == 200
    assert [n["id"] for n in c.get("/api/notes/feed").json()["notes"]] == [new]
    assert [n["id"] for n in c.get("/api/notes/feed?archived=true").json()["notes"]] == [old]
    with pytest.raises(mcp.ApiError, match="archived"):
        tr.call("note_write", {"id": old, "text": "# x", "kind": "plan"})
    listed = tr.call("notes", {})
    assert [n["id"] for n in listed["notes"]] == [new]


def test_a_note_of_the_old_library_lens_still_reads(env) -> None:
    _tr, c, root, _task, _who = env
    (root / "note_details").mkdir(exist_ok=True)
    (root / "note_details" / "old.md").write_text("---\nid: nt_al_curl\n---\n## L2\nCurl for the auth flow.\n", encoding="utf-8")
    (root / "notes.csv").write_text(
        "id,created_date,created_time,project,agent_id,title,tags,md_ref\n"
        "nt_al_curl,2608-02,16:00,alpha,cc-old,Curl commands,auth,note_details/old.md\n", encoding="utf-8")
    n = c.get("/api/notes/feed").json()["notes"][0]
    assert (n["id"], n["kind"], n["title"], n["versions"]) == ("nt_al_curl", "context", "Curl commands", 1)
    assert "Curl for the auth flow." in n["body"]


def test_parse_mirrors_the_page() -> None:
    p = N.parse("nt_00000001", BODY)
    assert p["title"] == "Release checklist"
    assert p["sections"] == ["By hand", "Text to paste", "Pick one"]
    kinds = [(i["type"], i.get("text") or i.get("question") or i.get("title")) for i in p["items"]]
    assert kinds == [("check", "Rotate the signing key"), ("check", "Write the store text"), ("check", "Upload the build"),
                     ("copy", "The store text"), ("choice", "Which icon?")]
    assert p["items"][0]["id"] == f"nt_00000001:k:{N.hash_of('Rotate the signing key')}"
    assert N._escaped("## L4 cache\n## l2") == "## ​L4 cache\n## ​l2"


def _many_notes(tr: mcp.Translator, c: TestClient, task: str, tmp_path: Path) -> list[str]:
    """Notes of every shape the feed knows: versions, pictures (one removed by a new version),
    a mark, a comment, a replaced note, an archived one, and one of another project's task."""
    shot = tmp_path / "shot.png"
    shot.write_bytes(_png())
    other = tmp_path / "other.png"
    other.write_bytes(_png(salt=b"y"))
    first = _write(tr, task)["id"]
    tr.call("note_write", {"id": first, "base": 1, "text": BODY.replace("tk_TASK", task) + "\nA second version.\n", "kind": "actions"})
    tr.call("note_write", {"id": first, "base": 2, "text": BODY.replace("tk_TASK", task) + "\nA third version.\n", "kind": "actions"})
    pictured = tr.call("note_write", {"text": "# Review\n\n```gallery\n![Home](shot.png)\n```\n", "kind": "review",
                                      "images": [{"path": str(shot), "caption": "Home"}]})["id"]
    tr.call("note_image", {"id": pictured, "path": str(other), "caption": "Menu"})
    old = tr.call("note_write", {"text": "# Plan, first\n\nOld.", "kind": "plan"})["id"]
    new = tr.call("note_write", {"text": "# Plan, second\n\nNewer.", "kind": "plan", "replaces": old})["id"]
    gone = tr.call("note_write", {"text": "# Put away\n\nArchived.", "kind": "context"})["id"]
    assert c.post(f"/api/notes/{gone}/archive", json={"archived": True}).status_code == 200
    plain = [tr.call("note_write", {"text": f"# Note {i}\n\nText {i} about {task}.", "kind": "context"})["id"] for i in range(6)]
    item = next(it["id"] for it in N.parse(first, c.get(f"/api/notes/{first}/full").json()["body"])["items"] if it["type"] == "check")
    assert c.post(f"/api/notes/{first}/marks", json={"item": item, "kind": "tick", "value": True, "actor": "operator"}).status_code == 200
    return [first, pictured, old, new, gone, *plain]


def test_a_feed_reads_each_ledger_once_and_answers_what_reading_per_note_answers(env, tmp_path: Path, monkeypatch) -> None:
    """A feed read the versions and the pictures again for every note (tk_e18112df).
    One read of each now, whatever the number of notes, and the same notes come out."""
    tr, c, _root, task, _who = env
    ids = _many_notes(tr, c, task, tmp_path)
    store = c.app.state.store
    reads: list[str] = []
    real = N._rows
    monkeypatch.setattr(N, "_rows", lambda s, name, **kw: reads.append(name) or real(s, name, **kw))

    for archived in (False, True):
        reads.clear()
        got = N.feed(store, archived=archived)
        assert (reads.count(N.VERSIONS_FILE), reads.count(N.IMAGES_FILE)) == (1, 1), reads
        # Each note as the per-note readers build it (view with no shelf): what the feed gave before.
        rows = {r["id"]: r for r in N.all_rows(store)}
        marks = N.mark_rows(store, {r["id"] for r in rows.values() if bool(str(r.get("archived_at") or "").strip()) == archived})
        by = N._replaced_by(list(rows.values()))
        assert got["notes"] == sorted((N.view(store, rows[n["id"]], rows=marks.get(n["id"], []), replaced_by=by)[0]
                                       for n in got["notes"]), key=lambda n: n["updated"], reverse=True)
        assert {n["id"] for n in got["notes"]} == {i for i in ids if bool(str(rows[i].get("archived_at") or "").strip()) == archived}
    live = {n["id"]: n for n in N.feed(store)["notes"]}
    assert live[ids[0]]["versions"] == 3 and len(live[ids[1]]["images"]) == 2 and live[ids[2]]["replaced_by"] == ids[3]

    reads.clear()
    listed = N.listing(store)
    assert (reads.count(N.VERSIONS_FILE), reads.count(N.IMAGES_FILE)) == (1, 1)
    # A list shows no comments and no chips: it does not read the comments, nor the ledgers the chips' titles come from.
    assert N.COMMENTS_FILE not in reads and not any(name in reads for name in ("tasks.csv", "decisions.csv"))
    keys = ("id", "project", "kind", "title", "task", "entrypoint", "versions", "updated", "chat", "open", "replaced_by", "words")
    assert listed == {"notes": [{k: n[k] for k in keys} for n in N.feed(store)["notes"]]}
    assert listed == c.get("/api/notes/list").json()

    # A task's feed and list: the note of the task and the notes naming it.
    reads.clear()
    of_task = N.feed(store, task=task)
    assert reads.count(N.VERSIONS_FILE) == 1 and {n["id"] for n in of_task["notes"]} >= {ids[0], *ids[5:]}
    assert N.listing(store, task=task)["notes"] == [{k: n[k] for k in keys} for n in of_task["notes"]]

