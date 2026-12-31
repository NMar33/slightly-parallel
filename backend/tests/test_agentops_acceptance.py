"""One invented team keeps its promises from creation to archive.

Each part has its own detailed tests. This file guards the chain between them:
the real HTTP routes and MCP translator, real Git, and a server restart. The
data folder is temporary; the CLIs and terminals are synthetic.

Every step names its promise and its row in the AgentOps acceptance list, so a
failure says what stopped working before it shows the failed comparison.
"""
import asyncio
import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import agent_roles, app_settings, mcp, termlib
from backend.agentops import contract as c
from backend.agentops import scan_tick, spawn
from backend.agentops.store import Store
from backend.agentops.workspace import git
from backend.routers import terminal
from backend.server import create_app
from tests import test_codex_identity as codex
from tests.conftest import make_chat
from tests.test_agentops_mirrors import focus, receive
from tests.test_agentops_org import ATLAS, NOVA
from tests.test_agentops_spawn import CLI

VEGA, SOL, LYRA, ASTRA = "ag-00000011", "ag-00000012", "ag-00000013", "ag-00000014"
REV = {"kind": "code", "repository": "app", "sha": "a" * 40}
OPS = set(mcp.ops_tools.SUMMARIES)


@contextmanager
def step(number, row, promise):
    try:
        yield
    except Exception as error:
        raise AssertionError(f"Step {number}, acceptance {row}. Broken promise: {promise}\n{error}") from error


def capture(root, agent, name, session):
    make_chat(root, "app", agent, [], session_ref=session, agent_name=name, name=name, tool="codex")


class Captured(CLI):
    """Each opened terminal becomes the next captured agent."""

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.known = {}

    def identify(self, sid, project, cli):
        if sid not in self.known:
            agent, name = [(VEGA, "Vega"), (SOL, "Sol"), (LYRA, "Lyra")][len(self.known)]
            capture(self.root, agent, name, "session-" + name)
            self.known[sid] = c.Agent(agent_id=agent, session_ref="session-" + name, home=project)
        return self.known[sid]

    def confirm(self, agent, sid):
        assert self.known[sid] == agent


class Server:
    """The application on one data folder. Remembers every answer it gave."""

    def __init__(self, tmp_path, monkeypatch):
        self.root, self.repo, self.trees = tmp_path / "data", tmp_path / "app", tmp_path / "trees"
        self.patch = monkeypatch
        self.answers = []
        for folder in (self.repo, self.trees):
            folder.mkdir()
        capture(self.root, ATLAS, "Atlas", "Atlas")
        capture(self.root, NOVA, "Nova", "Nova")
        (self.root / "projects/app/goals.csv").write_text("id,goal_text\n", encoding="utf-8")
        monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": self.repo})
        self.cli = Captured(self.root)
        monkeypatch.setattr(spawn, "Terminal", lambda *_: self.cli)

    def start(self):
        self.app = create_app(data_root=self.root, watch=False, run_monitor=False)
        self.client = TestClient(self.app)
        self.client.__enter__()

    def stop(self):
        self.client.__exit__(None, None, None)

    def http(self, op, status=200, **body):
        body = {"project": "app", "request_id": f"request-{len(self.answers)}", **body}
        answer = self.client.post("/api/agentops/" + op, json=body)
        assert answer.status_code == status, (op, answer.status_code, answer.text)
        self.answers.append(answer.json())
        return self.answers[-1]

    def agent(self, actor, session, op, **body):
        client = mcp.Translator(codex._Api(self.client), cwd=str(self.root))
        self.patch.setattr(client, "_ask_identity", lambda: {
            "agent_id": actor, "project": "app", "session_id": session, "identity_source": "thread"})
        self.answers.append(client.call(op, body))
        return self.answers[-1]

    def snapshot(self):
        # The file watcher does this on a running server after a chat appears.
        self.app.state.store.rebuild()
        return self.http("ops_read")

    def objects(self):
        return {row["id"]: row for row in self.snapshot()["objects"]}

    def record(self, model, key):
        with Store.open(self.root, "operator", self.app.state.store) as store:
            return store.get(model, key)

    def team_mode(self, on):
        app_settings.save(self.root, {agent_roles.SETTING: on})


@pytest.fixture
def server(tmp_path, monkeypatch):
    e = Server(tmp_path, monkeypatch)
    e.start()
    yield e
    e.stop()


def item(ids, name, start, **workspace):
    return {"key": name, "name": name, "hub_id": ids["work"], "role_id": "worker", "mode": "new", "cli": "codex",
            "start": start, "workspace": workspace}


def test_team(server):
    e = server
    git(e.repo, "init", "-b", "trunk")
    git(e.repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "--allow-empty", "-m", "Atlas")
    e.team_mode(True)
    e.http("ops_config", settings={"registry": True, "create_roots": [str(e.trees)], "base": "trunk"})
    graph = e.http("ops_graph", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Lead"},
        {"op": "join", "hub_id": "lead", "to": ATLAS},
        {"op": "hub", "key": "work", "purpose": "work", "name": "Work", "manager_id": "lead"},
        {"op": "hub", "key": "review", "purpose": "review", "name": "Review", "manager_id": "lead"},
        {"op": "join", "hub_id": "review", "to": NOVA},
        {"op": "connection_type", "key": "rule", "rules": {
            "purpose": "review", "sender_instruction": "Send revision", "receiver_instruction": "Read revision",
            "expected_result": "Findings", "trigger": "manual", "max_rounds": 2, "escalation_hub_id": "lead"}},
        {"op": "connect", "key": "edge", "from_hub": "work", "to_hub": "review", "type_id": "rule"}])
    team, ids = graph["team_id"], graph["ids"]
    copy = item(ids, "Sol", "wait", type="worktree", branch="feat/sol", path="Sol")
    rights = {"scope": {"projects": ["app"]}}

    with step(1, "05", "a coordinator receives default rights, and revoking/narrowing them enforces bounds"):
        auto_grant, = [r for r in e.objects().values() if r["type"] == "Grant" and r["agent_id"] == ATLAS]
        assert set(auto_grant["actions"]) == set(c.COORDINATOR_ACTIONS) and auto_grant["expires_at"] is None
        e.http("ops_access", to=ATLAS, revoke_id=auto_grant["id"], expected_version=auto_grant["version"])
        with pytest.raises(mcp.ApiError, match="403"):
            e.agent(ATLAS, "Atlas", "ops_spawn", team_id=team, items=[copy])
        e.http("ops_access", to=ATLAS, grant=rights | {"actions": ["spawn"]})
        denied, = e.agent(ATLAS, "Atlas", "ops_spawn", team_id=team, items=[copy])["items"]
        assert denied["error"] == "forbidden" and not e.cli.opened and not (e.trees / "Sol").exists()
        e.http("ops_access", to=ATLAS, grant=rights | {"actions": ["create_resource"]})

    packet = {"team_id": team, "request_id": "packet", "items": [
        item(ids, "Vega", "go", type="project"), copy, item(ids, "Lyra", "wait", type="directory", path="Lyra")]}
    with step(2, "06 and 12", "one packet starts agents in the project folder, a Git copy and a new folder, once"):
        launch = e.agent(ATLAS, "Atlas", "ops_spawn", **packet)
        assert [i["stage"] for i in launch["items"]] == ["ready"] * 3, json.dumps(launch["items"])
        assert e.agent(ATLAS, "Atlas", "ops_spawn", **packet) == launch
        assert [folder for _, folder in e.cli.opened] == [e.repo, e.trees / "Sol", e.trees / "Lyra"]
        assert len(e.cli.briefs) == 3
        assert git(e.trees / "Sol", "symbolic-ref", "HEAD") == "refs/heads/feat/sol"
        now = e.objects()
        seats = {r["agent_id"]: r for r in now.values() if r["type"] == "Participation"}
        assert set(seats) == {ATLAS, NOVA, VEGA, SOL, LYRA}
        shared, place, folder = (now[seats[a]["workspace_id"]] for a in (VEGA, SOL, LYRA))
        assert [len(p["owned"]) for p in (shared, place, folder)] == [0, 2, 1]
        assert [p["writer_id"] for p in (place, folder)] == [SOL, LYRA]

    e.http("ops_graph", team_id=team, expected_version=e.record(c.Team, team).version, changes=[
        {"op": "availability", "participation_id": seats[NOVA]["id"],
         "expected_version": seats[NOVA]["version"], "availability": "available"}])
    job = e.http("ops_work", action="create", participation_id=seats[SOL]["id"], goal="Search", start="go", revision=REV)
    for version, action in enumerate(("accept", "start"), 1):
        e.agent(SOL, "session-Sol", "ops_work", action=action, assignment=job["assignment"], expected_version=version)

    def review(outcome, revision, **extra):
        request = e.agent(SOL, "session-Sol", "ops_request", work=job["work"], assignment=job["assignment"],
                          expected_version=e.record(c.Work, job["work"]).version, revision=revision,
                          from_hub=ids["work"], to_hub=ids["review"], connection_id=ids["edge"], **extra)
        assert request["executor"] == NOVA
        for action in ("accept", "start", "result"):
            answer = e.agent(NOVA, "Nova", "ops_result", action=action, request=request["request"],
                             attempt=request["attempt"], round=request["round"], revision=revision,
                             **({"outcome": outcome, "evidence": "Checked", "findings": ["Search"]}
                                if action == "result" else {}))
        assert answer["credited"] and answer["status"] == "completed", answer
        return request

    with step(3, "08", "a finding opens the next round and only the new revision passes"):
        first = review("changes", REV)
        fixed = REV | {"sha": "b" * 40}
        e.http("ops_work", action="revise", assignment=job["assignment"], revision=fixed,
               expected_version=e.record(c.Work, job["work"]).version)
        second = review("pass", fixed, action="resubmit", request=first["request"])
        assert (first["round"], second["round"]) == (1, 2)

    def change(action, status=200):
        return e.http("ops_team", status=status, action=action, team_id=team,
                      expected_version=e.record(c.Team, team).version)

    with step(4, "17", "a paused team takes no new work and resume brings it back"):
        change("pause")
        e.http("ops_work", status=409, action="create", participation_id=seats[SOL]["id"], goal="Blocked")
        change("resume")
        assert e.record(c.Team, team).status == "active"

    with step(5, "15", "replacing an agent in the project folder moves the seat and never the folder"):
        move = dict(participation_id=seats[VEGA]["id"], to=NOVA, expected_version=seats[VEGA]["version"])
        assert e.http("ops_replace", status=409, transfer=True, **move)["code"] == "forbidden"
        moved = e.http("ops_replace", **move)
        now = e.objects()
        assert now[shared["id"]] == shared and now[moved["participation_id"]]["workspace_id"] == shared["id"]
        assert seats[VEGA]["id"] not in now and e.record(c.Participation, seats[VEGA]["id"]).left_at

    with step(6, "15", "the replaced agent is marked with its successor and active agents are not"):
        agents = {a["agent_id"]: a for a in e.snapshot()["agents"]}
        assert agents[VEGA]["replacement"]["successor_id"] == NOVA and not agents[VEGA]["active_member"]
        for active in (ATLAS, NOVA, SOL, LYRA):
            assert agents[active]["active_member"] and not agents[active]["replacement"]

    with step(7, "15", "a Git copy changes hands only after its writer confirms the stop"):
        capture(e.root, ASTRA, "Astra", "Astra")
        now = e.objects()
        seat, place = now[seats[SOL]["id"]], now[place["id"]]
        move = dict(participation_id=seat["id"], to=ASTRA, expected_version=seat["version"], brief="Continue search")
        e.http("ops_replace", status=409, workspace_version=place["version"], **move)
        assert e.record(c.Workspace, place["id"]).writer_id == SOL
        stopped = e.agent(SOL, "session-Sol", "ops_resource", action="stop_writer", participation_id=seat["id"],
                          expected_version=place["version"])
        moved = e.http("ops_replace", workspace_version=stopped["version"], **move)
        assert e.record(c.Workspace, place["id"]).writer_id == ASTRA and len(moved["assignments"]) == 1
        assert {e.record(c.Resource, key).owner for key in place["owned"]} == {ASTRA}
        assert git(e.trees / "Sol", "symbolic-ref", "HEAD") == "refs/heads/feat/sol"

    with step(8, "14", "a restarted server shows the same team and starts nobody again"):
        saved = e.snapshot()
        e.stop()
        e.start()
        after = e.snapshot()
        assert [after[k] for k in ("objects", "cursor")] == [saved[k] for k in ("objects", "cursor")]
        assert e.agent(ATLAS, "Atlas", "ops_spawn", **packet) == launch and len(e.cli.opened) == 3

    with step(9, "17", "an archived team stays readable from the journal alone and cannot be resumed"):
        change("archive")
        change("resume", status=409)
        archived = e.objects()
        assert archived[team]["status"] == "archived" and e.record(c.Work, job["work"]).status == "open"
        e.stop()
        (e.root / "agentops" / "agentops.sqlite").rename(e.root.parent / "lost.sqlite")
        e.start()
        assert e.objects() == archived

    with step(10, "12", "internal folder marks and notice recipients never leave the server"):
        with Store.open(e.root, "operator", e.app.state.store) as store:
            assert any("directory_identity" in row.parameters for row in store.all(c.Item))
        text = json.dumps(e.answers)
        # Compare names only. Printing every answer on failure takes minutes.
        assert [name for name in ("directory_identity", "scan_notice") if name in text] == []


def test_mirror(server):
    """The detailed mirror tests stub team mode and membership. Here both are real."""
    e = server
    e.team_mode(True)
    sizes, writes, sid = [], [], "abcd1234"
    session = SimpleNamespace(subscribers=set(), buffer=bytearray(), fd=-1, closed=False, close=lambda: None,
                              resize=lambda *size: sizes.append(size), write=lambda data: writes.append(data) or "written")
    row = dict(id=sid, agent_id=ATLAS, backend="plain", project="app")
    hub = e.app.state.terminal_hub
    hub.sessions[sid] = session
    e.patch.setattr(terminal, "enabled", lambda _: True)
    e.patch.setattr(terminal, "_run_plain", lambda *a, **k: None)
    e.patch.setattr(hub, "listing", lambda *a, **k: [row])
    e.patch.setattr(hub, "attach", lambda *a: (row, sid, session, False, ""))
    e.patch.setattr(hub, "note_opened", lambda *a: None)
    e.patch.setattr(termlib, "get", lambda *a: row)
    token = e.client.get("/api/terminal/state").json()["token"]
    path = f"/ws/terminal/{sid}?token={token}&input_ready=1&project=app"
    with (step(1, "03", "two views share one process, one of them types, and closing a view ends nothing"),
          e.client.websocket_connect(path + "&view_id=aov_00000001&window_id=Vega") as first):
        assert receive(first)["type"] == "terminal-ready"
        receive(first)
        held = focus(first, 80)
        with e.client.websocket_connect(path + "&view_id=aov_00000002&window_id=Sol") as second:
            assert receive(second)["type"] == "terminal-ready"
            assert receive(second)["view_count"] == receive(first)["view_count"] == 2
            now = focus(second, 120)
            assert receive(first) == now
            first.send_json(dict(type="input", data="stale", generation=held["generation"]))
            second.send_json(dict(type="input", data="Vega", typed=False, generation=now["generation"]))
            second.send_json(dict(type="blur", generation=now["generation"]))
            receive(second)
        assert writes == [b"Vega"] and sizes == [(80, 30), (120, 30)] and not session.closed
    hub.sessions.pop(sid)


def coordinated(e, **settings):
    e.team_mode(True)
    e.http("ops_config", settings={"registry": True, "create_roots": [str(e.trees)], **settings})
    graph = e.http("ops_graph", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Lead"},
        {"op": "join", "hub_id": "lead", "to": ATLAS},
        {"op": "hub", "key": "work", "purpose": "work", "name": "Work", "manager_id": "lead"}])
    e.http("ops_access", to=ATLAS, grant={
        "actions": ["spawn", "connect", "create_resource"], "scope": {"projects": ["app"]}})
    return graph["team_id"], graph["ids"]


def configure(e, **settings):
    row, = (r for r in e.http("ops_read")["objects"] if r["type"] == "ProjectSettings")
    e.http("ops_config", expected_version=row["version"], settings=settings)


def test_registry(server):
    e = server
    team, ids = coordinated(e, scan_roots=[], scan_interval_minutes=0)
    launched, = e.agent(ATLAS, "Atlas", "ops_spawn", team_id=team,
                        items=[item(ids, "Vega", "wait", type="directory", path="Vega")])["items"]
    known, = e.record(c.Workspace, launched["workspace_id"]).owned
    (e.trees / "Stray").mkdir()
    configure(e, scan_roots=[str(e.trees)])

    with step(1, "22", "a check lists the unregistered folder and leaves the launched one alone"):
        assert e.http("ops_read")["scan"]["status"] == "not_run"
        e.http("ops_resource", action="scan")
        scan = e.http("ops_read")["scan"]
        assert scan["status"] == "ok" and not scan["errors"]
        assert [(k["kind"], k["address"]) for k in scan["candidates"]] == [("directory", str(e.trees / "Stray"))]
        assert e.record(c.Resource, known).discrepancy is None

    with step(2, "22", "a vanished folder is reported once, keeps its owner and clears when it returns"):
        (e.trees / "Vega").rename(e.root.parent / "elsewhere")
        e.agent(ATLAS, "Atlas", "ops_resource", action="scan")
        lost = e.record(c.Resource, known)
        assert (lost.discrepancy, lost.owner, lost.status) == ("missing", VEGA, "active")
        e.http("ops_resource", action="scan")
        assert e.record(c.Resource, known) == lost
        (e.root.parent / "elsewhere").rename(e.trees / "Vega")
        e.http("ops_resource", action="scan")
        assert e.record(c.Resource, known).discrepancy is None

    with step(3, "13", "a deadline asks for a review once without taking the resource, and an extension clears it"):
        now = scan_tick.clocktime.now()
        made = e.http("ops_resource", action="register", kind="environment", address="Sandbox", purpose="Search",
                      expires_at=(now + timedelta(hours=1)).isoformat(), to=ATLAS)
        schedule = scan_tick.Schedule()

        def tick(at):
            with e.patch.context() as patch:
                patch.setattr(scan_tick.clocktime, "now", lambda: at)
                asyncio.run(schedule.run(e.app.state))

        for _ in range(3):
            tick(now + timedelta(hours=1))
        due = e.record(c.Resource, made["resource_id"])
        assert (due.status, due.owner, due.version) == ("review", ATLAS, made["version"] + 1)
        e.http("ops_resource", action="extend", resource_id=due.id, expected_version=due.version,
               expires_at=(now + timedelta(days=2)).isoformat())
        renewed = e.record(c.Resource, due.id)
        tick(now + timedelta(hours=2))
        assert renewed.status == "active" and e.record(c.Resource, due.id) == renewed


def test_switches(server):
    e = server
    opened, original = [], Store.open.__func__
    e.patch.setattr(Store, "open", classmethod(lambda cls, *a, **k: opened.append(a) or original(cls, *a, **k)))
    # The capture hook itself records this chat, so the server names the caller.
    capture(e.root, codex.CODEX_A, "Codex", codex.THREAD_A)
    e.patch.setattr(codex, "DAEMON", codex.DAEMON.replace("'alpha'", "'app'"))
    codex._run(codex.DAEMON, e.root.parent, e.root, e.repo, codex.THREAD_A)
    e.stop()
    e.start()

    def tools():
        client = mcp.Translator(codex._Api(e.client), cwd=str(e.repo))
        client.thread = codex.THREAD_A
        assert client.identity()["agent_id"] == codex.CODEX_A
        client.schema = e.client.get("/api/schema").json()
        return {t["name"] for t in client._tool_definitions()} & OPS

    def timers():
        opened.clear()
        schedule = scan_tick.Schedule()
        for _ in range(3):
            asyncio.run(schedule.run(e.app.state))
        return len(opened)

    with step(1, "01", "with both switches off nothing opens the team store or creates its folder"):
        for path in ("/api/snapshot", "/api/schema", "/api/terminal/state", "/api/sessions?project=app",
                     "/api/tasks?project=app", f"/api/agents/{ATLAS}/profile", "/api/settings"):
            assert e.client.get(path).status_code == 200, path
        e.agent(ATLAS, "Atlas", "messages")
        e.http("ops_graph", status=409, name="Atlas")
        assert not opened and tools() == set() and timers() == 0
        assert not (e.root / "agentops").exists()

    coordinated(e, scan_roots=[str(e.trees)], scan_interval_minutes=1)
    with step(2, "01", "Registry off hides its tool and stops its timers while the team keeps working"):
        assert tools() == OPS and timers() > 0
        configure(e, registry=False)
        assert tools() == OPS - {"ops_resource"} and timers() == 0
        e.http("ops_resource", status=409, action="scan")

    with step(3, "01", "Registry works without team mode and offers only its own tools"):
        configure(e, registry=True)
        e.team_mode(False)
        assert tools() == {"ops_read", "ops_resource"}
