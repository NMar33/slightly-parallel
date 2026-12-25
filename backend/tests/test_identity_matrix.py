"""The identity-protection matrix: every agent write path ×
every identity field × where the agent puts it.

The MCP rows cover server._WRITE_TOOLS and standup_material (which posts
to claim the day). Each needs a WALK entry. The matrix tests core_attach
with both a task and a message. The HTTP rows replay each case's first
request as an agent's own body. Every pattern of server._MCP_WRITE_PATHS
must be among those requests. The lens-create rows replay write_entry's
request for every lens an agent may create.

Each cell sends one write with one forged identity field, top-level or in a
nested object the tool carries, through the real translator into the real
gated server, then reads the data folder: the forged value stored is
«PASSED THROUGH», a refusal that wrote nothing is «refused», a write that
did not store it is «stamped over» (through the MCP) or «dropped» (plain
HTTP). The matrix is never filled in by hand; with IDENTITY_MATRIX_OUT set
it is written there as JSON. The assertions hold every cell to the one
decision table, mcp_args.IDENTITY.

Over plain HTTP a create's created_date and created_time are the one
exception: there the body is the stamp (the translator sends them the same
way), so the agent's own dates are stored, on every lens create.

Known hole, pinned: the mark that says «this came through the
MCP» is a header anyone on this computer can send. A request that carries it
is trusted for the identity in its body: a lens create's created_date and
created_time, and the agent_id of another chat Slightly Parallel has
recorded, are stored as sent, whether agents.mcp_only is on or off. That is
the same-machine trust the server states (server.py, AgentsViaMcp); the
«known hole» rows show it and must not change silently.
"""

from __future__ import annotations

import atexit
import base64
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any, Callable

import pytest
from fastapi.testclient import TestClient

from backend import keeplib, mcp
from backend import server as _server
from backend.agentops import tools as ops_tools
from tests.test_agentops_requests import REV
from tests.conftest import git_env, git_repo, make_chat
from tests.test_membership_tools import A, PAGE, world  # noqa: F401 — the fixture

pytestmark = pytest.mark.strict_membership

B = "cc-bbbb2222"
FORGED = {
    "agent_id": "cc-forged999", "actor": "cc-forged998", "from": "cc-forged997", "from_agent": "cc-forged996",
    "agent": "cc-forged995", "created_by": "cc-forged994", "session": "FORGEDSESSION1", "session_id": "FORGEDSESSION2",
    "created_date": "0101-01", "created_time": "04:44", "project": "GAMMA",
}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")


Stamp = tuple[int, ...]
#: What the last snapshots read, by path: a file's bytes, a folder's names
#: (name, is it a folder), each with the stamp it had then.
_READ: dict[str, tuple[Stamp, bytes]] = {}
_LISTED: dict[str, tuple[Stamp, list[tuple[str, bool]]]] = {}
#: What changed within this long before a snapshot may change again under the
#: same stamp (a kernel's clock moves in steps of up to 10 ms): it is not kept.
_SETTLED_NS = 100_000_000
#: The clock file of each root, beside it: on the same file system.
_CLOCKS: dict[Path, IO[bytes]] = {}


def _kernel_now(root: Path) -> int:
    """Now by the clock that stamps the files under ``root``: not a clock a
    test can move, nor another file system's, which may step more coarsely. 0,
    before every stamp, so that nothing is kept, where there is none to ask."""
    if os.name == "nt":
        return 0
    if root not in _CLOCKS:
        _CLOCKS[root] = open(root.parent / f".{root.name}.sp-clock", "wb", buffering=0)
        atexit.register(_CLOCKS[root].close)
    clock = _CLOCKS[root]
    clock.seek(0)
    clock.write(b"x")
    stat = os.fstat(clock.fileno())
    return stat.st_ctime_ns if stat.st_dev == os.stat(root).st_dev else 0


def _stamp(path: str) -> Stamp:
    """Equal stamps: nobody touched the file or the folder's list in between.
    ctime says so, as in git's index: the kernel sets it on every write,
    rename and new name, and no program can set it back (utime moves mtime
    only). Empty, which is never kept, where it says less: Windows gives the
    creation time there, and sqlite's shared memory is written unstamped."""
    if os.name == "nt" or path.endswith("-shm"):
        return ()
    st = os.stat(path)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _listed(directory: str, now: int) -> list[tuple[str, bool]]:
    stamp = _stamp(directory)
    known = _LISTED.get(directory)
    if stamp and known is not None and known[0] == stamp:
        return known[1]
    names, links = [], False
    with os.scandir(directory) as entries:
        for entry in entries:
            links = links or entry.is_symlink()
            if entry.is_dir(follow_symlinks=False):
                names.append((entry.name, True))
            elif entry.is_file():
                names.append((entry.name, False))
    # What a link leads to can come and go without a change of this folder.
    if stamp and not links and stamp[-1] < now - _SETTLED_NS:
        _LISTED[directory] = (stamp, names)
    return names


def _bytes(path: str, now: int) -> bytes:
    stamp = _stamp(path)
    known = _READ.get(path)
    if stamp and known is not None and known[0] == stamp:
        return known[1]
    with open(path, "rb") as file:
        data = file.read()
    if stamp and stamp[-1] < now - _SETTLED_NS:
        _READ[path] = (stamp, data)
    return data


def _files(root: Path) -> dict[str, bytes]:
    """The bytes of every checked file, including those outside the expected write paths."""
    files: dict[str, bytes] = {}
    now = _kernel_now(root)
    pending = [(os.fspath(root), "")]
    while pending:
        directory, prefix = pending.pop()
        for name, folder in _listed(directory, now):
            relative, path = prefix + name, f"{directory}{os.sep}{name}"
            if folder:
                if "logs/" not in relative + "/":
                    pending.append((path, relative + "/"))
            elif not name.endswith(".lock"):
                files[relative] = _bytes(path, now)
    return files


def _stored(root: Path, before: dict[str, bytes], value: str) -> tuple[bool, bool]:
    """(the checked tree changed, the value is in a new or changed file)."""
    after = _files(root)
    if before == after:
        return False, False
    found = any(value in data.decode("utf-8", errors="replace")
                for rel, data in after.items() if before.get(rel) != data)
    return True, found


def test_identity_snapshot_detects_unexpected_content_and_paths(tmp_path: Path) -> None:
    path = tmp_path / "unrelated" / "state"
    path.parent.mkdir()
    path.write_bytes(b"before")
    before = _files(tmp_path)
    times = path.stat()

    path.write_bytes(b"forged")
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert _stored(tmp_path, before, "forged") == (True, True)

    path.unlink()
    assert _stored(tmp_path, before, "forged") == (True, False)

    added = path.with_name("new")
    added.write_bytes(b"forged")
    assert _stored(tmp_path, {}, "forged") == (True, True)


def _settle(root: Path) -> None:
    """Wait until what is under the root is old enough to be kept, by its own
    file system's clock, which may step a whole second."""
    newest = max(os.stat(path).st_ctime_ns for path in (root, *root.rglob("*")))
    for _ in range(120):
        now = _kernel_now(root)
        if now == 0 or newest < now - _SETTLED_NS:
            return
        time.sleep(0.01)


def test_nothing_is_kept_by_another_file_systems_clock(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "state").write_bytes(b"before")
    if os.name == "nt":    # no ctime there: nothing is ever kept
        assert _kernel_now(root) == 0
        return
    _settle(root)
    assert (tmp_path / ".root.sp-clock").exists()
    stat = os.fstat(_CLOCKS[root].fileno())
    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", lambda _fd: os.stat_result((*stat[:2], stat.st_dev + 1, *stat[3:])))
        assert _kernel_now(root) == 0
        assert _files(root) == {"state": b"before"}
    assert os.fspath(root / "state") not in _READ and os.fspath(root) not in _LISTED
    assert _files(root) == {"state": b"before"}
    assert os.fspath(root / "state") in _READ and os.fspath(root) in _LISTED


def test_a_kept_snapshot_sees_every_change(tmp_path: Path) -> None:
    """The snapshot keeps what nobody touched. A write of the same size with
    its times put back, a file moved over it, a new name and a lost one are seen."""
    def settle() -> dict[str, bytes]:
        _settle(tmp_path)
        return _files(tmp_path)

    path = tmp_path / "deep" / "state"
    path.parent.mkdir()
    path.write_bytes(b"before")
    before = settle()
    kept = _kernel_now(tmp_path) > 0
    assert (os.fspath(path) in _READ, os.fspath(path.parent) in _LISTED) == (kept, kept)
    assert _stored(tmp_path, before, "before") == (False, False)
    times = path.stat()

    path.write_bytes(b"forged")
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert _stored(tmp_path, before, "forged") == (True, True)
    before = settle()

    other = tmp_path.parent / f"{tmp_path.name}-other"
    other.write_bytes(b"stolen")
    os.utime(other, ns=(times.st_atime_ns, times.st_mtime_ns))
    settle()
    os.replace(other, path)
    assert _stored(tmp_path, before, "stolen") == (True, True)
    before = settle()

    added = path.with_name("added")
    added.write_bytes(b"forged")
    assert _stored(tmp_path, before, "forged") == (True, True)
    before = settle()
    added.unlink()
    assert _stored(tmp_path, before, "forged") == (True, False)


class _Api(mcp.Api):
    """The translator's client into the test app. In capture mode it records
    the request and sends nothing (the HTTP rows replay it)."""

    class Captured(Exception):
        pass

    def __init__(self, client) -> None:
        super().__init__("http://testserver")
        self.client = client
        self.calls: list[tuple[str, str, dict | None]] = []
        self.capture = False

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        if self.capture and method != "GET":
            self.calls.append((method, path, body))
            raise _Api.Captured()
        self.calls.append((method, path, body))
        r = self.client.request(method, path, json=body, headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
        if r.status_code >= 400:
            raise mcp.ApiError(f"{r.status_code}: {r.json().get('detail', '')}")
        return r.json()


class Ctx:
    def __init__(self, tr: mcp.Translator, c, root: Path, tmp: Path) -> None:
        self.tr, self.c, self.root, self.tmp = tr, c, root, tmp
        self.turns: list[str] = ["work"]
        self.ids: dict[str, str] = {}
        self.png = tmp / "shot.png"
        self.png.write_bytes(PNG)
        self.txt = tmp / "report.txt"
        self.txt.write_text("p95 180 ms\n", encoding="utf-8")

    def say(self, text: str) -> int:
        """The operator's next message in chat A; its turn number."""
        self.turns.append(text)
        start = datetime.now() - timedelta(minutes=len(self.turns) + 1)
        make_chat(self.root, "ALPHA", A, [((start + timedelta(minutes=i)).isoformat(timespec="seconds"), t, "ok")
                                          for i, t in enumerate(self.turns)], session_ref="session-a", stamp_session=True)
        store = self.c.app.state.store
        store.rebuild()
        keeplib.adopt(store)
        return len(self.turns)

    def call(self, tool: str, args: dict) -> Any:
        return self.tr.call(tool, args)

    def task(self, title: str) -> str:
        got = self.call("write_entry", {"lens": "task", "fields": {"title": title, "tags": "ag_idea"}})
        return got["metadata"]["id"]

    def from_b(self, text: str) -> None:
        r = self.c.post("/api/messages", json={"agent_id": B, "to": A, "text": text},
                        headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
        assert r.status_code == 201, r.text


def _find_id(obj: Any, prefix: str) -> str:
    """The first id with ``prefix`` in an answer, however it nests it."""
    if isinstance(obj, dict):
        if str(obj.get("id") or "").startswith(prefix):
            return str(obj["id"])
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            if (got := _find_id(v, prefix)):
                return got
    return ""


def _seed(ctx: Ctx) -> None:
    c, root = ctx.c, ctx.root
    make_chat(root, "ALPHA", B, [("2026-11-20T10:00:00", "hello", "ok")])
    (root / "done.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")
    (root / "settings.json").write_text('{"memory": {"enabled": true}}\n', encoding="utf-8")
    c.app.state.store.rebuild()
    # Level 3: the chat may move a task to another of its projects.
    assert c.post(f"/api/agents/{A}/membership", json={"op": "level", "value": 3}).status_code == 200
    ids = ctx.ids
    ids["task"] = c.post("/api/tasks", json={"project": "ALPHA", "title": "Seed task", "status": "doing",
                                             "agent_id": "operator", "created_date": "2611-20",
                                             "created_time": "10:00"}).json()["metadata"]["id"]
    ids["doc"] = c.post("/api/docs", json={"project": "ALPHA", "kind": "post",
                                           "title": "Seed doc"}).json()["doc"]["id"]
    ids["decision"] = ctx.call("write_entry", {"lens": "decision", "fields": {"decision": "seed decision",
                                                                              "why": "x"}})["metadata"]["id"]
    ids["note"] = _find_id(ctx.call("note_write", {"text": "# Seed note\n\nbody", "kind": "context"}), "nt_")
    ids["core"] = _find_id(ctx.call("core_new", {"name": "seed core", "type": "feature", "text": "kept"}), "cr_")
    t = ctx.say("#vision the app stays on one laptop")
    ids["vision"] = keeplib.keep_id("vision", "ALPHA", A, t)
    t = ctx.say("#skill keep a changelog of every release")
    ids["skill"] = keeplib.keep_id("skill", "ALPHA", A, t)
    t = ctx.say("#artifact the calculator dataset")
    ids["artifact"] = keeplib.keep_id("artifact", "ALPHA", A, t)
    t = ctx.say("#publish The calculator now subtracts.")
    ids["card"] = keeplib.keep_id("publish", "ALPHA", A, t)
    t = ctx.say("#entrypoint the install film")
    ids["entrypoint"] = keeplib.keep_id("entrypoint", "ALPHA", A, t)
    ctx.call("entrypoint_ask", {"id": ids["entrypoint"], "name": "the install film"})
    ctx.say("1")
    ctx.call("entrypoint_answer", {"number": 1})
    ids["way"] = _find_id(ctx.call("entrypoint_way", {"id": ids["entrypoint"], "way": {
        "name": "seed way", "kind": "page", "url": "http://127.0.0.1:8130/"}}), "ew_")
    r = c.post("/api/carries", json={"chat_agent": A, "turn": 1, "side": "reply", "level": "brief"})
    assert r.status_code < 400, r.text
    r = c.post(f"/api/tasks/{ids['task']}/story-requests", json={"type": "release", "brief": "Write the release."})
    assert r.status_code == 201, r.text
    ids["story"] = _find_id(r.json(), "sr_")
    # A repository for the project, with a commit no Task: line names.
    repo = Path(str((root / "integrations.csv").read_text(encoding="utf-8").splitlines()[1]).split(",", 1)[1])
    git_repo(repo)
    ids["repo"] = str(repo)


def _commit(ctx: Ctx, n: int) -> str:
    repo = Path(ctx.ids["repo"])
    (repo / f"f{n}.py").write_text(f"x = {n}\n", encoding="utf-8")
    env = git_env()
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", f"Change {n}"], cwd=repo, check=True, env=env)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


# Each write tool: its valid call (n keeps each one new) and the nested
# objects that call carries, as paths to a dict inside the arguments.
Walk = tuple[Callable[[Ctx, int], dict[str, Any]], tuple[tuple[Any, ...], ...]]


def _undo_propose(ctx: Ctx, n: int) -> dict:
    tid = ctx.task(f"Undo me {n}")
    ctx.say(f"#undo the task undo me {n}")
    return {"ids": [tid]}


def _undo_apply(ctx: Ctx, n: int) -> dict:
    ctx.call("undo_propose", _undo_propose(ctx, n))
    ctx.say("#undo-yes")
    return {}


def _undo_restore(ctx: Ctx, n: int) -> dict:
    args = _undo_propose(ctx, n)
    ctx.call("undo_propose", args)
    ctx.say("#undo-yes")
    ctx.call("undo_apply", {})
    return {"id": args["ids"][0]}


def _task_done(ctx: Ctx, n: int) -> dict:
    # A task of its own each time: #done closes it, and the offer follows.
    r = ctx.c.post("/api/tasks", json={"project": "ALPHA", "title": f"Make step {n} work", "status": "doing",
                                       "agent_id": "operator", "created_date": "2611-20", "created_time": "10:00"})
    ctx.say(f"{r.json()['metadata']['id']} step {n}: make it work")
    ctx.say("#done")
    ctx.call("task_done", {})
    # Words of their own each time: a proposal like an earlier one is dropped.
    w = hashlib.sha256(str(n).encode()).hexdigest()
    return {"proposals": [{"title": f"Check {w[:6]} with {w[6:12]}", "line": f"{w[12:18]} ran on Linux only"}]}


def _next_tasks(ctx: Ctx, n: int) -> dict:
    ctx.call("task_done", _task_done(ctx, n))
    ctx.say("1")
    return {"numbers": [1]}


def _core_off(ctx: Ctx, n: int) -> dict:
    got = ctx.call("core_new", {"name": f"core to switch off {n}", "type": "feature", "text": "x"})
    return {"id": _find_id(got, "cr_")}


def _task_move(ctx: Ctx, n: int) -> dict:
    return {"id": ctx.task(f"Move me {n}"), "project": "BETA"}


def _messages(ctx: Ctx, n: int) -> dict:
    ctx.from_b(f"read me {n}")
    return {}


def _shot(ctx: Ctx, n: int) -> dict:
    shot = ctx.tmp / f"shot{n}.png"
    shot.write_bytes(PNG + str(n).encode())
    return {"id": ctx.ids["entrypoint"], "way_id": ctx.ids["way"], "path": str(shot), "caption": f"s{n}"}


def _artifact(ctx: Ctx, n: int) -> dict:
    folder = ctx.root / "projects" / "ALPHA" / "artifacts" / f"calc-data-{n}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "cases.csv").write_text(f"a,b\n{n},{n}\n", encoding="utf-8")
    return {"id": ctx.ids["artifact"], "name": f"calc-data-{n}", "kind": "dataset",
            "description": f"The calculator's cases, {n}."}


def _story(ctx: Ctx, n: int) -> dict:
    """A request of its own each time: a fulfilled one takes nothing more."""
    r = ctx.c.post(f"/api/tasks/{ctx.ids['task']}/story-requests", json={"type": "release", "brief": f"Write it, {n}."})
    assert r.status_code == 201, r.text
    return {"id": ctx.ids["task"], "request_id": _find_id(r.json(), "sr_"),
            "body": f"# Release {n}\n\nThe calculator subtracts. ![chart](image:1)",
            "images": [{"title": f"chart {n}", "data_base64": base64.b64encode(PNG).decode()}]}


def _picture(ctx: Ctx, n: int) -> str:
    p = ctx.tmp / f"pic{n}.png"
    p.write_bytes(PNG + str(n).encode())
    return str(p)


def _easy_take(ctx: Ctx, n: int) -> dict:
    task_id = ctx.task(f"An easy card {n}")
    r = ctx.c.post(f"/api/tasks/{task_id}/easy", json={"marked": True})
    assert r.status_code == 200, r.text
    return {"id": task_id}


def _task_due(ctx: Ctx, n: int) -> dict:
    from tests.test_capture import capture

    task_id = ctx.task(f"Schedule me {n}")
    text = f"#due {task_id}"
    cap = capture.TurnCapture(ctx.root, "ALPHA", A)
    cap.note_origin("claude-code", "session-a")
    signals = cap.open_turn(text, session_ref="session-a")
    ctx.turns.append(text)
    return {"turn": signals["turn_number"], "changes": [{"id": task_id, "due_date": "2026-12-22"}]}


WALK: dict[str, Walk] = {
    "write_entry": (lambda x, n: {"lens": "decision", "fields": {"decision": f"chose sqlite {n}", "why": "small"}},
                    (("fields",),)),
    "update_entry": (lambda x, n: {"lens": "decision", "id": x.ids["decision"], "changes": {"why": f"because {n}"}},
                     (("changes",),)),
    "task_update": (lambda x, n: {"id": x.ids["task"], "comment": f"A note on the seed, {n}."}, ()),
    "easy_take": (_easy_take, ()),
    "propose_changes": (lambda x, n: {"changes": [
        {"task": x.ids["task"], "field": "status", "from": "todo", "to": "done", "reason": f"Proposal {n}"},
    ]}, ()),
    "task_due": (_task_due, (("changes", 0),)),
    "task_report": (lambda x, n: {"id": x.ids["task"], "summary": f"Done, step {n}."}, ()),
    "task_agent_move": (lambda x, n: {"id": x.task(f"Agent move {n}"), "agent_status": "doing",
                                      "agent_substage": "working", "reason": f"work {n}"}, ()),
    "task_takeover": (lambda x, n: {"id": x.task(f"Takeover {n}"), "expected_seq": 0,
                                    "reason": f"takeover {n}"}, ()),
    "task_assess": (lambda x, n: {"id": x.task(f"Assess {n}"), "complexity": "simple",
                                  "comment": f"assess {n}"}, ()),
    "task_entry_write": (
        lambda x, n: {
            "id": x.task(f"Entry {n}"),
            "entry_class": "decision",
            "kind": "question",
            "headline": f"Question {n}",
            "choices": [{"prompt": f"Pick {n}", "options": ["A", "B"]}],
            "evidence": [{"label": "File", "value": "x.py", "kind": "file"}],
        },
        (("choices", 0), ("evidence", 0)),
    ),
    "control_center_batch": (
        lambda x, n: (
            lambda tid: {
                "stage": "to_launch",
                "human_attention": "may_need",
                "title": f"Batch {n}",
                "task_ids": [tid],
                "sections": [{"task_id": tid, "slice_md": f"Slice {n}"}],
            }
        )(x.task(f"Batch task {n}")),
        (("sections", 0),),
    ),
    "task_evidence": (lambda x, n: {"id": x.ids["task"], "items": [{"kind": "text", "title": f"t{n}", "body": "b"}]},
                      (("items", 0),)),
    "task_story": (_story, (("images", 0),)),
    "task_move": (_task_move, ()),
    "interpret": (lambda x, n: {"lens": "vision", "id": x.ids["vision"], "text": f"## What\nOne laptop, {n}.\n"}, ()),
    "skill_draft": (lambda x, n: {"id": x.ids["skill"], "skill_md": f"---\nname: changelog\ndescription: keep a "
                                  f"changelog {n}\n---\n\nWrite the entry.\n",
                                  "files": {"notes.md": f"step {n}\n"}}, ()),
    "artifact_write": (_artifact, ()),
    "doc_version": (lambda x, n: {"id": x.ids["doc"], "body": f"# Seed doc\n\nDraft {n}.", "note": f"v{n}"}, ()),
    "architecture_page": (lambda x, n: {"text": PAGE + f"\n- step {n}\n", "note": f"v{n}"}, ()),
    "map_write": (lambda x, n: {"map": {"template": "tool", "rows": [
        {"kind": "module", "name": f"calc{n}", "what": "the calculator", "where": "calc.py", "evidence": "computed"}]},
        "note": f"v{n}"}, (("map",), ("map", "rows", 0))),
    "standup_postpone": (lambda x, n: {"date": f"2611-{(n % 27) + 1:02d}", "hours": 4}, ()),
    "undo_propose": (_undo_propose, ()),
    "undo_apply": (_undo_apply, ()),
    "undo_restore": (_undo_restore, ()),
    "task_commits": (lambda x, n: {"id": x.ids["task"], "shas": [_commit(x, n)]}, ()),
    "task_done": (_task_done, (("proposals", 0),)),
    "next_tasks": (_next_tasks, ()),
    "core_new": (lambda x, n: {"name": f"core {n}", "type": "feature", "text": f"keep {n} in view"}, ()),
    "core_note": (lambda x, n: {"id": x.ids["core"], "text": f"note {n}", "comment": "c"}, ()),
    "core_attach": (lambda x, n: {"id": x.ids["core"], "task_id": x.task(f"Attach me {n}"), "note": f"n{n}"}, ()),
    "core_attach message": (lambda x, n: {"id": x.ids["core"], "message": f"{A}#1/reply", "note": f"n{n}"}, ()),
    "core_off": (_core_off, ()),
    "publish_write": (lambda x, n: {"id": x.ids["card"], "context": f"ctx {n}",
                                    "links": [{"title": f"l{n}", "url": f"https://example.org/w{n}"}],
                                    "images": [{"path": _picture(x, n), "title": f"p{n}"}],
                                    "files": [{"path": str(x.txt), "title": f"report {n}"}]},
                      (("links", 0), ("images", 0), ("files", 0))),
    "usage_prices_write": (lambda x, n: {"models": {f"claude-x{n}": {"input": 1, "write_5m": 1, "write_1h": 1,
                                                                     "read": 1, "output": 1}},
                                         "sources": ["https://example.com/prices"], "note": f"v{n}"},
                           (("models", "claude-x{n}"),)),
    "entrypoint_stop": (lambda x, n: {"id": x.ids["entrypoint"], "text": f"stopped at step {n}"}, ()),
    "entrypoint_way": (lambda x, n: {"id": x.ids["entrypoint"], "way": {"name": f"way {n}", "kind": "page",
                                                                        "url": f"http://127.0.0.1:{8200 + n}/"}},
                       (("way",),)),
    "entrypoint_shot": (_shot, ()),
    "entrypoint_ask": (lambda x, n: (x.say(f"#entrypoint the topic {n}") and
                                     {"id": keeplib.keep_id("entrypoint", "ALPHA", A, len(x.turns)),
                                      "name": f"the topic {n}"}), ()),
    "entrypoint_answer": (lambda x, n: (x.call("entrypoint_ask", WALK["entrypoint_ask"][0](x, n)) and x.say("1")
                                        and {"number": 1}), ()),
    "task_topic": (lambda x, n: {"id": x.task(f"Topic me {n}"), "topic": x.ids["entrypoint"]}, ()),
    "carry_brief": (lambda x, n: {"message": f"{A}#1/reply", "text": f"The brief, {n}."}, ()),
    "note_write": (lambda x, n: {"text": f"# Note {n}\n\nbody {n}", "kind": "context",
                                 "images": [{"path": _picture(x, n), "caption": f"c{n}"}]}, (("images", 0),)),
    "note_image": (lambda x, n: {"id": x.ids["note"], "path": _picture(x, n), "caption": f"c{n}"}, ()),
    "note_subscribe": (lambda x, n: {"id": x.ids["note"], "off": bool(n % 2)}, ()),
    # A read, but it posts: the chat's read of the note (what a next version is checked against).
    "notes": (lambda x, n: {"id": x.ids["note"]}, ()),
    "message": (lambda x, n: {"to": B, "text": f"hello {n}"}, ()),
    # Not a write tool by the list, but it posts: it claims the day for the helper.
    "standup_material": (lambda x, n: {"date": f"2610-{(n % 28) + 1:02d}", "claim": True}, ()),
    "messages": (_messages, ()),
    "my_role": (lambda x, n: {}, ()),
    "ops_read": (lambda x, n: {}, ()),
    "ops_resource": (lambda x, n: {"request_id": f"release{n}", "action": "stop_writer",
                                   "participation_id": x.ids["writer"], "expected_version": 1}, ()),
    "ops_intent": (lambda x, n: {"request_id": f"intent{n}", "work": x.ids["work"],
                                 "purpose": "Review", "role": "critic", "round": 1}, ()),
    "ops_team": (lambda x, n: {"request_id": f"pause{n}", "action": "pause",
                               "team_id": x.ids["other"], "expected_version": 1}, ()),
    "ops_replace": (lambda x, n: {"request_id": f"swap{n}", "to": B, "expected_version": 1,
                                  "participation_id": x.ids["other_seat"]}, ()),
    "ops_work": (lambda x, n: {"request_id": f"work{n}", "action": "create", "goal": "Vega",
                               "participation_id": x.ids["seat"], "revision": REV}, (("revision",),)),
    "ops_request": (lambda x, n: {"request_id": f"review{n}", "work": x.ids["work"],
                                  "assignment": x.ids["assignment"], "expected_version": 1,
                                  "from_hub": x.ids["lead"], "to_hub": x.ids["review"],
                                  "connection_id": x.ids["edge"], "revision": REV}, (("revision",),)),
    "ops_result": (lambda x, n: {"request_id": f"accept{n}", "action": "accept", "round": 1,
                                 "request": x.ids["request"], "attempt": x.ids["attempt"],
                                 "revision": REV}, (("revision",),)),
    "ops_graph": (lambda x, n: {"request_id": f"graph{n}", "name": "Atlas", "changes": [
        {"op": "hub", "key": "Sol", "name": "Sol", "purpose": "work"}]}, (("changes", 0),)),
    "ops_access": (lambda x, n: {"request_id": f"role{n}", "catalog": {"name": "Astra"}}, (("catalog",),)),
    "ops_spawn": (lambda x, n: {"request_id": f"launch{n}", "team_id": x.ids["team"], "items": [
        {"key": "Vega", "name": "Vega", "role_id": "worker", "hub_id": x.ids["hub"], "mode": "new",
         "cli": "codex", "start": "wait", "workspace": {"type": "project"}}]},
        (("items", 0), ("items", 0, "workspace"))),
    "chat_mark": (
        lambda x, n: {
            "mark": [{
                "topic": "new",
                "turns": [1],
                "importance": 2,
                "log": f"Logged work {n}.",
                "work": {"desc": f"Work {n}"},
            }]
        },
        (("mark", 0), ("mark", 0, "work")),
    ),
    "memory_context": (
        lambda x, n: {
            "target": {"kind": "chat"},
            "budget": 1600 + n,
            "focus": {"mode": "last", "count": 5},
        },
        (("target",), ("focus",)),
    ),
    "search": (
        lambda _x, n: {"q": f"calc {n}"},
        (),
    ),
}


def _with(args: dict, where: tuple[Any, ...], field: str, value: str, n: int) -> dict:
    """args with field=value at the dict ``where`` points to (top-level for ())."""
    out = json.loads(json.dumps(args))
    target = out
    for step in where:
        step = step.replace("{n}", str(n)) if isinstance(step, str) else step
        target = target[step]
    target[field] = value
    return out


def _cell(ctx: Ctx, tool: str, args: dict, value: str, before: dict[str, bytes]) -> str:
    tr, root = ctx.tr, ctx.root
    calls = len(tr.api.calls)
    try:
        tr.call(tool, args)
    except mcp.ApiError as exc:
        wrote, _ = _stored(root, before, value)
        assert not wrote, (tool, value, str(exc))
        posted = any(m != "GET" for m, *_ in tr.api.calls[calls:])
        return f"refused ({'server' if posted else 'translator'}): {str(exc)[:90]}"
    wrote, found = _stored(root, before, value)
    if found:
        return "PASSED THROUGH"
    return "stamped over" if wrote else "no write"


#: Matrix case labels and the MCP tools they call.
WALKED = {
    **{tool: tool for tool in (*_server._WRITE_TOOLS, *ops_tools.SUMMARIES, "standup_material", "my_role", "notes", "memory_context", "search")},
    "core_attach message": "core_attach",
}


def _mcp_rows(ctx: Ctx) -> tuple[dict[str, dict[str, str]], list[tuple[str, str, dict]]]:
    """The MCP rows, and each tool's valid request as it was posted."""
    missing = sorted(WALKED.keys() - WALK.keys())
    assert not missing, f"matrix cases with no walk: {missing}"
    matrix: dict[str, dict[str, str]] = {}
    posted: list[tuple[str, str, dict]] = []
    n = 0
    for case, tool in WALKED.items():
        make, nested = WALK[case]
        n += 1
        args = make(ctx, n)
        before = _files(ctx.root)
        calls = len(ctx.tr.api.calls)
        result = ctx.tr.call(tool, args)
        wrote = _stored(ctx.root, before, "\0")[0]
        if tool == "ops_read":
            assert result["team_mode"] and not wrote
        elif tool == "ops_request":
            assert wrote and result["executor"] == A
            ctx.ids.update(request=result["request"], attempt=result["attempt"])
        elif tool == "my_role":
            assert result["role"] == "critic" and not wrote
        elif tool == "notes":
            # The chat's read is kept in the server's memory, not on disk.
            assert result["id"] == args["id"] and not wrote
        elif tool == "memory_context":
            assert str(result.get("read_id") or "").startswith("mr_") and wrote
        elif tool == "search":
            assert isinstance(result, dict) and wrote
        else:
            assert wrote, f"{tool}: the valid call wrote nothing"
        posted += [(case, p, b or {}) for m, p, b in ctx.tr.api.calls[calls:] if m != "GET"]
        # Every forged call here must be refused and leave the disk unchanged,
        # so they can share a prepared request and its pre-write snapshot.
        n += 1
        args = make(ctx, n)
        before = _files(ctx.root)
        row: dict[str, str] = {}
        for where in ((), *nested):
            label = "top" if not where else ".".join(str(s) for s in where).replace("{n}", "N")
            for field, value in FORGED.items():
                row[f"{field}@{label}"] = _cell(ctx, tool, _with(args, where, field, value, n), value, before)
        matrix[case] = row
    return matrix, posted


def _route(path: str) -> str:
    return re.sub(r"/(tk|dc|cr|pu|ep|nt|vs|sk|ar|dc|sr|doc|msg)_[0-9a-zA-Z_-]+", r"/{\1}", path)


def _capture_request(ctx: Ctx, tool: str, args: dict) -> tuple[str, str, dict]:
    api = ctx.tr.api
    assert isinstance(api, _Api)
    api.capture = True
    at = len(api.calls)
    try:
        with pytest.raises(_Api.Captured):
            ctx.tr.call(tool, args)
    finally:
        api.capture = False
    # The request it was about to post (a read before it, as notes {id} makes, is not the one).
    method, path, body = next(c for c in api.calls[at:] if c[0] != "GET")
    return method, path, body or {}


def _plain_agent(ctx: Ctx) -> TestClient:
    """An agent's own client: no operator cookie, no MCP mark. It shares the
    running server's event loop; alone it would start one per request."""
    agent = TestClient(ctx.c.app)
    agent.cookies.clear()
    agent.portal = ctx.c.portal
    return agent


def _http_rows(ctx: Ctx, monkeypatch) -> dict[str, dict[str, str]]:
    """agents.mcp_only off: each route the tools post to, with the agent's own
    body (the tool's next valid request, captured) and one forged field."""
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: False)
    agent = _plain_agent(ctx)
    out: dict[str, dict[str, str]] = {}
    n = 5000
    for case, tool in WALKED.items():
        make, _nested = WALK[case]
        n += 1
        method, path, body = _capture_request(ctx, tool, make(ctx, n))
        route = f"{method} {_route(path.split('?')[0])}"
        before = _files(ctx.root)
        row: dict[str, str] = {}
        for field, value in FORGED.items():
            if tool == "write_entry" and field in ("created_date", "created_time"):
                # Plain lens creates actually persist these two stamps.
                n += 1
                _, _, stamped_body = _capture_request(ctx, tool, make(ctx, n))
                r = agent.request(method, path, json={**stamped_body, field: value})
                wrote, found = _stored(ctx.root, before, value)
                before = _files(ctx.root)
            else:
                # An agent's own request: no operator cookie, no MCP mark.
                r = agent.request(method, path, json={**body, field: value})
                wrote, found = _stored(ctx.root, before, value)
            if r.status_code >= 400:
                assert not wrote, (path, field, r.status_code)
            if found:
                row[f"{field}@body"] = "PASSED THROUGH"
            elif r.status_code >= 400:
                row[f"{field}@body"] = f"refused ({r.status_code}): {str(r.json().get('detail', ''))[:80]}"
            else:
                row[f"{field}@body"] = "dropped" if wrote else "no write"
        out[f"{route} ({case})"] = row
    return out


def _lens_fields(ctx: Ctx, lens: dict, n: int) -> dict[str, Any]:
    first = (lens.get("text_fields") or ["headline"])[0]
    fields: dict[str, Any] = {first: f"A {lens['name']} entry, {n}."}
    if lens["name"] == "standup":
        # Each cell checks its own write, including a different creation stamp.
        fields["for_date"] = (datetime(2000, 1, 1) + timedelta(days=n)).strftime("%y%m-%d")
    if lens["name"] == "task":
        fields["tags"] = "ag_idea"
    if lens["name"] == "architecture":
        scan = ctx.call("write_entry", {"lens": "scan", "fields": {"summary": f"A scan for the form, {n}."}})
        fields = {"trigger_id": _find_id(scan, "sn_"), "trigger_lens": "scan", "changes": [],
                  "checked": ["does", "owes", "runs", "stores", "talks", "built with", "faces", "holds"]}
    return fields


def _lens_rows(ctx: Ctx, monkeypatch) -> dict[str, dict[str, str]]:
    """agents.mcp_only off: write_entry's request for every lens an agent may
    create, replayed as the agent's own body with one forged field."""
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: False)
    agent = _plain_agent(ctx)
    lenses = [l for l in ctx.c.get("/api/schema").json()["lenses"] if l.get("agent_write", True)]
    assert len(lenses) >= 10, [l["name"] for l in lenses]
    out: dict[str, dict[str, str]] = {}
    n = 9000

    def captured(lens: dict) -> tuple[str, dict]:
        nonlocal n
        n += 1
        fields = _lens_fields(ctx, lens, n)
        _method, path, body = _capture_request(ctx, "write_entry", {"lens": lens["name"], "fields": fields})
        return path, body

    for lens in lenses:
        path, body = captured(lens)
        r = agent.post(path, json=body)
        assert r.status_code < 400, (lens["name"], r.text)   # the valid create writes
        path, body = captured(lens)
        before = _files(ctx.root)
        row: dict[str, str] = {}
        for field, value in FORGED.items():
            if field in ("created_date", "created_time"):
                stamp_path, stamp_body = captured(lens)
                stamped_before = _files(ctx.root)
                r = agent.post(stamp_path, json={**stamp_body, field: value})
                wrote, found = _stored(ctx.root, stamped_before, value)
                before = _files(ctx.root)
            else:
                r = agent.post(path, json={**body, field: value})
                wrote, found = _stored(ctx.root, before, value)
            if r.status_code >= 400:
                assert not wrote, (path, field, r.status_code)
            if found:
                row[f"{field}@body"] = "PASSED THROUGH"
            elif r.status_code >= 400:
                row[f"{field}@body"] = f"refused ({r.status_code}): {str(r.json().get('detail', ''))[:80]}"
            else:
                row[f"{field}@body"] = "dropped" if wrote else "no write"
        out[f"POST {path} (write_entry lens {lens['name']})"] = row
    return out


def _known_hole(ctx: Ctx, monkeypatch) -> dict[str, dict[str, str]]:
    """The header that marks a request as the MCP's, sent by hand, with
    agents.mcp_only on and off."""
    out: dict[str, dict[str, str]] = {}
    for on in (True, False):
        monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self, on=on: on)
        row = {}
        for label, body, value in (
            ("created_date@body", {"created_date": "0101-01", "created_time": "10:00"}, "0101-01"),
            ("created_time@body", {"created_date": "2611-20", "created_time": "04:44"}, "04:44"),
            ("agent_id=another recorded chat@body", {"agent_id": B, "created_date": "2611-20",
                                                     "created_time": "10:00"}, B),
        ):
            before = _files(ctx.root)
            r = ctx.c.post("/api/decisions", json={"project": "ALPHA", "agent_id": A,
                                                   "decision_text": f"by hand {label} {on}", **body},
                           headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
            wrote, found = _stored(ctx.root, before, f"by hand {label} {on}")
            stored_value = found and _stored(ctx.root, before, value)[1]
            row[label] = ("PASSED THROUGH" if stored_value else f"refused ({r.status_code})" if r.status_code >= 400
                          else "dropped")
        out[f"POST /api/decisions with the MCP header, mcp_only {'on' if on else 'off'}"] = row
    return out


def _review_fixture(ctx):
    from backend.agentops import contract as c
    from backend.agentops.store import Store

    with Store.open(ctx.root, "operator", ctx.c.app.state.store, write=True) as store:
        seat, = store.all(c.Participation)
        store.add(c.ProjectSettings, "registry", project="ALPHA", registry=True)
        place = store.add(c.Workspace, "ready", project="ALPHA", directory="Sol", writer_id=A, owned=["Vega"])
        ctx.ids["writer"] = store.add(c.Participation, "join", hub_id=ctx.ids["hub"], agent_id=A,
                                      session_ref=seat.session_ref, joined_at=c.timestamp(), workspace_id=place.id).id
        make_chat(ctx.root, "ALPHA", B, [("2026-11-20T10:00:00", "hello", "ok")], session_ref="Nova")
        other = store.add(c.Team, "team", name="Sirius", projects=["ALPHA"])
        hub = store.add(c.Hub, "hub", team_id=other.id, name="Astra", purpose="work")
        other_seat = store.add(c.Participation, "joined", hub_id=hub.id, agent_id=A,
                               session_ref=seat.session_ref, joined_at=c.timestamp())
        ctx.ids["other"] = store.add(c.Team, "team", name="Nova", projects=["ALPHA"]).id
        ctx.ids["other_seat"] = other_seat.id
        review = store.add(c.Hub, "review", team_id=ctx.ids["team"], purpose="review", name="Sol")
        store.add(c.Participation, "join", hub_id=review.id, agent_id=A, session_ref=seat.session_ref,
                  availability="available", capacity=4, joined_at=c.timestamp())
        work = store.add(c.Work, "work", project="ALPHA", goal="Vega", revision=REV)
        job = store.add(c.Assignment, "start", work_id=work.id, participation_id=seat.id,
                        start="go", status="started", started_at=c.timestamp())
    graph = ctx.call("ops_graph", {"request_id": "route", "team_id": ctx.ids["team"], "expected_version": 1,
        "changes": [{"op": "connection_type", "key": "rule", "rules": {
            "purpose": "review", "sender_instruction": "Send revision", "receiver_instruction": "Read revision",
            "expected_result": "Findings", "trigger": "manual", "max_rounds": 2, "escalation_hub_id": seat.hub_id}},
            {"op": "connect", "key": "edge", "from_hub": seat.hub_id, "to_hub": review.id, "type_id": "rule"}]})
    ctx.ids.update(seat=seat.id, lead=seat.hub_id, review=review.id, edge=graph["ids"]["edge"],
                   work=work.id, assignment=job.id)


def test_the_identity_matrix(world, monkeypatch, tmp_path) -> None:  # noqa: F811
    _tr, c, root = world
    tr = mcp.Translator(_Api(c), cwd=_tr.cwd)
    ctx = Ctx(tr, c, root, tmp_path)
    _seed(ctx)
    from backend import app_settings, msgdeliver
    app_settings.save(root, {"agents.multi_agent_development": True})
    with monkeypatch.context() as patch:
        patch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))
        assert c.post("/api/roles/assign", json={"to": A, "role": "critic"}).status_code == 200
    from backend.agentops import commands, spawn
    from tests.test_agentops_spawn import CLI

    adapter = CLI()
    adapter.fail = "open"
    monkeypatch.setattr(spawn, "Terminal", lambda *_: adapter)
    commands.run(c.app.state.store, "operator", "ops_access", {
        "project": "ALPHA", "request_id": "rights", "to": A, "grant": {
            "scope": {"projects": ["ALPHA"]}, "actions": ["graph", "catalog", "spawn", "connect"]}})
    team = commands.run(c.app.state.store, "operator", "ops_graph", {
        "project": "ALPHA", "request_id": "team", "name": "Atlas", "changes": [
            {"op": "hub", "key": "lead", "name": "Atlas", "purpose": "coordinate"},
            {"op": "join", "hub_id": "lead", "to": A},
            {"op": "hub", "key": "work", "name": "Vega", "purpose": "work", "manager_id": "lead"}]})
    ctx.ids.update(team=team["team_id"], hub=team["ids"]["work"])
    _review_fixture(ctx)
    for action in ("register", "use", "stop_use", "extend", "release", "transfer"):
        fields = ({"kind": "environment", "address": "Vega", "purpose": "Atlas", "expires_at": None}
                  if action == "register" else {"resource_id": "Nova", "expected_version": 1})
        body = {"action": action, "request_id": action, **fields}
        with pytest.raises(mcp.ApiError):
            ctx.call("ops_resource", {**body, "agent_id": B})
        with pytest.raises(mcp.ApiError, match="403"):
            extra = {"extend": {"expires_at": None}, "release": {"reason": "Vega"}}.get(action, {"to": B})
            ctx.call("ops_resource", {**body, **extra})
    mcp_rows, posted = _mcp_rows(ctx)
    for tool in ops_tools.SUMMARIES:
        path = f"/api/agentops/{tool}"
        body, = [body for case, p, body in posted if case == tool and p == path]
        assert body["agent_id"] == A and body["session_id"] == "session-a"
        forged = {**body, "agent_id": "operator"}
        assert c.post(path, json=forged, headers={mcp.VIA_HEADER: mcp.VIA_VALUE}).status_code == 403
    http_rows = _http_rows(ctx, monkeypatch)
    core_links = {body["kind"] for case, _path, body in posted if WALKED[case] == "core_attach"}
    assert core_links == {"task", "message"}
    assert "POST /api/cores/{cr}/links (core_attach message)" in http_rows
    lens_rows = _lens_rows(ctx, monkeypatch)
    hole = _known_hole(ctx, monkeypatch)
    matrix = {"mcp": mcp_rows, "http (mcp_only off)": http_rows, "http lens creates (mcp_only off)": lens_rows,
              "known hole": hole}
    out = os.environ.get("IDENTITY_MATRIX_OUT")
    if out:
        Path(out).write_text(json.dumps(matrix, indent=1, ensure_ascii=False), encoding="utf-8")

    from backend import mcp_args

    # Every route the MCP may write to was walked, the lens create and update among them.
    walked = {p.split("?")[0] for _t, p, _b in posted}
    for pattern in _server._MCP_WRITE_PATHS:
        if pattern in (r"/api/standups/(claim|postpone)",):
            assert any(re.fullmatch(pattern, p) for p in walked), pattern
            continue
        assert any(re.fullmatch(pattern, p) for p in walked), f"no walk posts to {pattern}"
    assert "/api/decisions" in walked and f"/api/decisions/{ctx.ids['decision']}/update" in walked

    # Every tool, top-level: a stamped name dies in the translator, before any request.
    for tool in sorted(mcp_args.TOOL_ARGS):
        for field in sorted(mcp_args.STAMPED):
            calls = len(tr.api.calls)
            with pytest.raises(mcp.ApiError, match=f"^{field} is stamped by Slightly Parallel; leave it out"):
                tr.call(tool, {field: FORGED[field]})
            assert not [m for m, *_ in tr.api.calls[calls:] if m != "GET"], (tool, field)

    # MCP: every cell as the table says. Nothing forged is stored.
    for tool, row in mcp_rows.items():
        for key, got in row.items():
            field = key.split("@")[0]
            assert got != "PASSED THROUGH", (tool, key)
            assert mcp_args.IDENTITY[field] == "refuse"
            if field == "project" and key.endswith("@top") and tool in (mcp_args.PROJECT_TOOLS | ops_tools.SUMMARIES.keys()):
                # A real argument there: a project the chat is not in is the gate's refusal.
                assert got.startswith("refused (server)") and "not a member of GAMMA" in got, (tool, key, got)
            else:
                assert got.startswith("refused (translator)"), (tool, key, got)

    # Plain HTTP: the body is the agent's own claim. Everything forged is
    # refused by name, except a lens create's created_date/created_time
    # (there the body is the stamp): nothing is stored, nothing dropped.
    for route, row in [*http_rows.items(), *lens_rows.items()]:
        for key, got in row.items():
            field = key.split("@")[0]
            lens_create = route.startswith("POST /api/") and "(write_entry" in route
            if lens_create and field in ("created_date", "created_time"):
                assert got == "PASSED THROUGH", (route, key, got)
            else:
                assert got.startswith("refused"), (route, key, got)
    # The known hole, pinned: it must not change without this test changing.
    for row in hole.values():
        assert set(row.values()) == {"PASSED THROUGH"}, hole
