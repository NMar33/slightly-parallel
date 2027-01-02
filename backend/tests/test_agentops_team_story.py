"""One invented team from creation to archive, through HTTP, MCP and a server restart.

The CLI is synthetic, Git is real and the data folder is temporary. Every step
prints PASS after its checks, so the first missing line names what failed.
"""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import agent_roles, app_settings, mcp, msgledger, termlib
from backend.agentops import contract as c
from backend.agentops import delivery, lifecycle, mode, spawn
from backend.agentops.store import Store
from backend.agentops.workspace import git
from backend.server import create_app, operator_cookie
from tests.agentops_agent import AgentOps
from tests.conftest import make_chat
from tests.test_agentops_mirrors import focus, receive
from tests.test_agentops_org import ATLAS, NOVA
from tests.test_agentops_spawn import CLI
from tests.test_codex_identity import _Api

VEGA, SOL, LYRA = "ag-00000011", "ag-00000012", "ag-00000015"
REV = {"kind": "code", "repository": "app", "sha": "a" * 40}


def capture(root, agent, name, session, tool="codex"):
    make_chat(root, "app", agent, [], session_ref=session, agent_name=name, tool=tool)


class Fake(CLI):
    """Each opened terminal becomes the next captured agent."""

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.known = {}

    def identify(self, sid, project, cli):
        if sid not in self.known:
            agent, name = [(VEGA, "Vega"), (SOL, "Sol"), (LYRA, "Lyra")][len(self.known)]
            capture(self.root, agent, name, "session-" + name, cli)
            self.known[sid] = c.Agent(agent_id=agent, session_ref="session-" + name, home=project)
        return self.known[sid]

    def confirm(self, agent, sid):
        assert self.known[sid] == agent


@pytest.fixture
def story(tmp_path, monkeypatch):
    root = tmp_path / "data"
    repo, trees = tmp_path / "app", tmp_path / "trees"
    for folder in (repo, trees):
        folder.mkdir()
    capture(root, ATLAS, "Atlas", "Atlas")
    capture(root, NOVA, "Nova", "Nova")
    (root / "projects/app/goals.csv").write_text("id,goal_text\n", encoding="utf-8")
    git(repo, "init", "-b", "trunk")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "--allow-empty", "-m", "Atlas")
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": repo})
    cli = Fake(root)
    monkeypatch.setattr(spawn, "Terminal", lambda *_: cli)
    e = SimpleNamespace(root=root, repo=repo, trees=trees, cli=cli, monkeypatch=monkeypatch, count=0)

    def start():
        e.app = create_app(data_root=root, watch=False, run_monitor=False)
        e.client = TestClient(e.app, base_url="http://127.0.0.1:8123")
        e.client.__enter__()
        e.client.cookies.set(*operator_cookie(e.app))

    def stop():
        e.client.__exit__(None, None, None)

    def http(op, status=200, **body):
        e.count += 1
        answer = e.client.post("/api/agentops/" + op, json={"project": "app", "request_id": f"r{e.count}", **body})
        assert answer.status_code == status, (op, answer.status_code, answer.text)
        return answer.json()

    def agent(actor, session, op, **body):
        translator = AgentOps(_Api(e.client), cwd=str(root))
        monkeypatch.setattr(translator, "_ask_identity", lambda: {
            "agent_id": actor, "project": "app", "session_id": session, "identity_source": "thread"})
        return translator.call(op, body)

    def objects():
        # The file watcher does this on a running server after a chat appears.
        e.app.state.store.rebuild()
        return {r["id"]: r for r in http("ops_read")["objects"]}

    e.start, e.stop, e.http, e.agent, e.objects = start, stop, http, agent, objects

    def record(model, key):
        with Store.open(root, "operator", e.app.state.store) as store:
            return store.get(model, key)

    e.record = record
    e.team = lambda key: record(c.Team, key).model_dump(mode="json")
    start()
    yield e
    stop()


def passed(text):
    print("PASS", text)


def test_story(story):
    e = story
    app_settings.save(e.root, {agent_roles.SETTING: True})

    # 1. The team, its hubs and the rights of its coordinator.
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
    auto_grant, = [r for r in e.objects().values() if r["type"] == "Grant" and r["agent_id"] == ATLAS]
    assert set(auto_grant["actions"]) == set(c.COORDINATOR_ACTIONS) and auto_grant["expires_at"] is None
    e.http("ops_access", to=ATLAS, revoke_id=auto_grant["id"], expected_version=auto_grant["version"])
    with pytest.raises(mcp.ApiError, match="^403: An active spawn grant is required$"):
        e.agent(ATLAS, "Atlas", "ops_spawn", team_id=team, items=[
            {"key": "v", "name": "Vega", "hub_id": ids["work"], "role_id": "worker", "mode": "new", "cli": "codex",
             "start": "go", "workspace": {"type": "project"}}])
    assert not e.cli.opened
    e.http("ops_access", to=ATLAS, grant={"actions": ["spawn"], "scope": {"projects": ["app"]}})
    denied, = e.agent(ATLAS, "Atlas", "ops_spawn", team_id=team, items=[
        {"key": "s", "name": "Sol", "hub_id": ids["work"], "role_id": "worker", "mode": "new", "cli": "codex",
         "start": "wait", "workspace": {"type": "worktree", "branch": "feat/sol", "path": "Sol"}}])["items"]
    assert denied["error"] == "forbidden" and not e.cli.opened and not (e.trees / "Sol").exists()
    e.http("ops_access", to=ATLAS, grant={"actions": ["create_resource"], "scope": {"projects": ["app"]}})
    passed("1 team, three hubs, a review connection; launch refused without spawn, a Git copy without create_resource")

    # 2. One packet: the shared project folder and a Git copy.
    packet = {"team_id": team, "request_id": "packet",
              "defaults": {"hub_id": ids["work"], "role_id": "worker", "mode": "new", "cli": "codex"},
              "items": [{"key": "v", "name": "Vega", "start": "go", "workspace": {"type": "project"}},
                        {"key": "s", "name": "Sol", "start": "wait",
                         "workspace": {"type": "worktree", "branch": "feat/sol", "path": "Sol"}}]}
    launch = e.agent(ATLAS, "Atlas", "ops_spawn", **packet)
    assert [i["stage"] for i in launch["items"]] == ["ready", "ready"], json.dumps(launch["items"][1])
    assert e.agent(ATLAS, "Atlas", "ops_spawn", **packet) == launch
    assert len(e.cli.opened) == len(e.cli.briefs) == 2
    assert [d for _, d in e.cli.opened] == [e.repo, e.trees / "Sol"]
    assert git(e.trees / "Sol", "symbolic-ref", "HEAD") == "refs/heads/feat/sol"
    seats = {r["agent_id"]: r for r in e.objects().values() if r["type"] == "Participation" and not r["left_at"]}
    assert {ATLAS, NOVA, VEGA, SOL} == set(seats)
    places = {a: e.objects()[seats[a]["workspace_id"]] for a in (VEGA, SOL)}
    assert places[SOL]["writer_id"] == SOL and len(places[SOL]["owned"]) == 2
    assert not places[VEGA]["owned"]
    passed("2 packet launch: shared folder and Git copy, repeated request opened nothing new")

    # 3. A review with one finding, then a passing second round.
    e.http("ops_graph", team_id=team, expected_version=e.team(team)["version"], changes=[
        {"op": "availability", "participation_id": seats[NOVA]["id"],
         "expected_version": seats[NOVA]["version"], "availability": "available"}])
    job = e.http("ops_work", action="create", participation_id=seats[SOL]["id"], goal="Search", start="go", revision=REV)
    for version, action in enumerate(("accept", "start"), 1):
        e.agent(SOL, "session-Sol", "ops_work", action=action, assignment=job["assignment"], expected_version=version)
    send = dict(work=job["work"], assignment=job["assignment"], expected_version=1, revision=REV,
                to="Review", connection_id=ids["edge"])
    first = e.agent(SOL, "session-Sol", "ops_request", **send)
    assert first["executor"] == NOVA and first["round"] == 1

    def report(request, outcome, revision, **extra):
        for action in ("accept", "start", "result"):
            answer = e.agent(NOVA, "Nova", "ops_result", action=action, request=request["request"],
                             attempt=request["attempt"], round=request["round"], revision=revision,
                             **({"outcome": outcome, "evidence": "Checked", **extra} if action == "result" else {}))
        return answer

    found = report(first, "changes", REV, findings=["Search misses archived rows"])
    assert found["credited"], found
    passed("3a review request reached Nova, a finding was credited in round 1")
    second_rev = REV | {"sha": "b" * 40}
    e.http("ops_work", action="revise", assignment=job["assignment"],
           expected_version=e.objects()[job["work"]]["version"], revision=second_rev)
    current = e.objects()
    again = e.agent(SOL, "session-Sol", "ops_request", **send | {
        "expected_version": current[job["work"]]["version"], "revision": second_rev,
        "action": "resubmit", "request": first["request"]})
    assert again["round"] == 2, again
    done = report(again, "pass", second_rev)
    assert done["credited"] and done["status"] == "completed", done
    passed("3b second round passed on the new revision")

    # 4. Pause blocks new work, resume returns it.
    def change(action):
        return e.http("ops_team", action=action, team_id=team, expected_version=e.team(team)["version"])

    change("pause")
    paused = e.http("ops_work", status=409, action="create", participation_id=seats[SOL]["id"], goal="Blocked")
    assert paused["reason_code"] == "team_paused"
    assert e.team(team)["status"] == "paused"
    change("resume")
    assert e.team(team)["status"] == "active"
    passed("4 pause refused new work, resume restored the active team")

    # 5a. The shared folder stays with the project.
    refused = e.http("ops_replace", status=409, participation_id=seats[VEGA]["id"], to=NOVA, transfer=True,
                     expected_version=e.objects()[seats[VEGA]["id"]]["version"])
    before = e.objects()[places[VEGA]["id"]]
    moved = e.http("ops_replace", participation_id=seats[VEGA]["id"], to=NOVA,
                   expected_version=e.objects()[seats[VEGA]["id"]]["version"])
    now = e.objects()
    assert now[places[VEGA]["id"]] == before and now[moved["participation_id"]]["workspace_id"] == before["id"]
    assert seats[VEGA]["id"] not in now and e.record(c.Participation, seats[VEGA]["id"]).left_at
    assert refused["code"] == "forbidden"
    assert moved["resource_notice"]
    passed("5a replacing Vega: the shared folder was not transferred, the seat was closed")

    # 5b. The Git copy moves only after its writer confirms the stop.
    capture(e.root, "ag-00000013", "Astra", "Astra")
    seat, place = e.objects()[seats[SOL]["id"]], e.objects()[places[SOL]["id"]]
    move = dict(participation_id=seat["id"], to="ag-00000013", expected_version=seat["version"], brief="Continue search")
    writing = e.http("ops_replace", status=409, workspace_version=place["version"], **move)
    assert writing["reason_code"] == "stop_unconfirmed"
    assert e.objects()[place["id"]]["writer_id"] == SOL
    stopped = e.agent(SOL, "session-Sol", "ops_resource", action="stop_writer", slot=seat["id"],
                      expected_version=place["version"])
    moved = e.http("ops_replace", workspace_version=stopped["version"], **move)
    now = e.objects()
    assert now[place["id"]]["writer_id"] == "ag-00000013"
    assert all(now[k]["owner"] == "ag-00000013" for k in place["owned"])
    assert seat["id"] not in now and e.record(c.Participation, seat["id"]).left_at and len(moved["assignments"]) == 1
    assert git(e.trees / "Sol", "symbolic-ref", "HEAD") == "refs/heads/feat/sol"
    passed("5b replacing Sol: refused while writing, then the copy, branch and open work went to Astra")

    # 6. A restarted server shows the same state and launches nothing again.
    saved, cursor = e.objects(), e.http("ops_read")["cursor"]
    e.stop()
    e.start()
    assert e.objects() == saved and e.http("ops_read")["cursor"] == cursor
    assert e.agent(ATLAS, "Atlas", "ops_spawn", **packet) == launch and len(e.cli.opened) == 2
    passed("6 restart kept every object and the cursor, the old launch request opened nothing")

    # 7. The archive is readable and final, and survives losing the working database.
    change("archive")
    final = e.http("ops_team", status=409, action="resume", team_id=team, expected_version=e.team(team)["version"])
    assert final["reason_code"] == "team_is_archived"
    archived = e.objects()
    assert archived[team]["status"] == e.team(team)["status"] == "archived"
    assert e.record(c.Work, job["work"]).status == "open"
    e.stop()
    (e.root / "agentops" / "agentops.sqlite").rename(e.root.parent / "lost.sqlite")
    e.start()
    assert e.objects() == archived
    passed("7 archive is readable and cannot be resumed; the state was rebuilt from the journal alone")


def test_the_switch_keeps_every_team_as_it_was(story):
    """The operator turns the mode off and on. A team works on or stays paused, what waited leaves, and the page
    says what the switch let go. Nobody is launched without the right to it."""
    e = story

    def switch(on):
        answer = e.client.post("/api/settings", json={"values": {agent_roles.SETTING: on}})
        assert answer.status_code == 200, answer.text

    def create(name):
        graph = e.http("ops_graph", name=name, changes=[
            {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Lead"},
            {"op": "join", "hub_id": "lead", "to": ATLAS},
            {"op": "hub", "key": "work", "purpose": "work", "name": "Work", "manager_id": "lead"},
            {"op": "join", "hub_id": "work", "to": NOVA}])
        return graph["team_id"], graph["ids"]

    def enabled():
        found = e.http("ops_read")["mode_enabled"]
        assert e.http("ops_read", overview=True)["mode_enabled"] == found
        assert e.agent(ATLAS, "Atlas", "ops_read")["mode_enabled"] is None
        return found and {row["team_id"]: (row["waited"], row["waiting"]) for row in found["teams"]}

    def told():
        return [row["text"] for row in msgledger.read_rows(e.root) if row["to_agent"] == NOVA]

    switch(True)
    assert enabled() is None
    works, ids = create("Atlas")
    assert e.team(works)["status"] == "active"
    with pytest.raises(mcp.ApiError, match="^403: An active spawn grant is required$"):
        e.agent(NOVA, "Nova", "ops_spawn", team_id=works, items=[
            {"key": "v", "name": "Vega", "hub_id": ids["work"], "role_id": "worker", "mode": "new", "cli": "codex",
             "start": "go", "workspace": {"type": "project"}}])
    paused, _ = create("Paused")
    e.http("ops_team", action="pause", team_id=paused, expected_version=e.team(paused)["version"])
    switch(False)
    switch(True)
    assert (e.team(works)["status"], e.team(paused)["status"]) == ("active", "paused")
    assert enabled() == {works: (0, 0)}, "nothing waited, and that is said"
    e.monkeypatch.setattr(c, "timestamp", lambda at=c.timestamp(): at)     # Every later switch within one second.
    passed("10 a new team works at once, launches nobody without the right, and the switch keeps both teams")

    seat, = (r for r in e.objects().values() if r["type"] == "Participation" and r["agent_id"] == NOVA and r["hub_id"] == ids["work"])
    before = told()
    with e.monkeypatch.context() as patch:
        # The server stops between the command and its message.
        patch.setattr(lifecycle, "record", lambda *a, **k: (_ for _ in ()).throw(OSError("lost")))
        e.client.post("/api/agentops/ops_work", json={"project": "app", "request_id": "lost", "action": "create",
                                                      "participation_id": seat["id"], "goal": "Search", "start": "go"})
    switch(False)
    delivery.retry(e.app.state.store)
    assert told() == before, "nothing leaves while the mode is off"
    switch(True)
    assert enabled() == {works: (1, 1)}
    delivery.retry(e.app.state.store)
    assert len(told()) == len(before) + 1 and "Search" in told()[-1]
    assert enabled() == {works: (1, 0)}
    e.stop()
    e.start()
    assert enabled() == {works: (1, 0)}
    passed("11 one assignment waited, left after the switch, and the page still says so after a restart")

    switch(False)
    e.monkeypatch.setattr(mode, "record_enabled", lambda *_: (_ for _ in ()).throw(OSError("disk")))
    switch(True)
    assert e.team(works)["status"] == "active" and enabled() == {works: (1, 0)}
    passed("12 a trace that cannot be written does not hold the switch")


def test_mirror(story):
    """Two views of one terminal under real team settings and real memberships.

    The terminal itself is invented, so this follows the views and the membership, not how
    a tab finds its agent: test_agentops_terminal_cwd and the link tests do that."""
    e = story
    app_settings.save(e.root, {agent_roles.SETTING: True})
    from backend import memberships
    from backend.routers import terminal

    sizes, writes, sid = [], [], "abcd1234"
    session = SimpleNamespace(subscribers=set(), buffer=bytearray(b"Atlas output"), fd=-1, closed=False, close=lambda: None,
                              resize=lambda *size: sizes.append(size), write=lambda data: writes.append(data) or "written")
    row = dict(id=sid, agent_id=ATLAS, backend="plain", project="app")
    hub = e.app.state.terminal_hub
    hub.sessions[sid] = session
    patch = e.monkeypatch.setattr
    patch(terminal, "enabled", lambda _: True)
    patch(terminal, "_run_plain", lambda *a, **k: None)
    patch(hub, "listing", lambda *a, **k: [row])
    patch(hub, "attach", lambda *a: (row, sid, session, False, ""))
    patch(hub, "note_opened", lambda *a: None)
    patch(termlib, "get", lambda *a: row)
    assert "app" in memberships.current(e.app.state.store).members(ATLAS)
    token = e.client.get("/api/terminal/state").json()["token"]
    path = f"/ws/terminal/{sid}?token={token}&input_ready=1&project=app"
    with e.client.websocket_connect(path + "&view_id=aov_00000001&window_id=Vega") as first:
        assert receive(first)["type"] == "terminal-ready"
        receive(first)
        held = focus(first, 80)
        with e.client.websocket_connect(path + "&view_id=aov_00000002&window_id=Sol") as second:
            assert receive(second)["type"] == "terminal-ready"
            assert receive(second)["view_count"] == receive(first)["view_count"] == 2
            now = focus(second, 120)
            assert receive(first) == now and now["generation"] > held["generation"]
            first.send_json(dict(type="input", data="stale", generation=held["generation"]))
            second.send_json(dict(type="input", data="Vega", typed=False, generation=now["generation"]))
            second.send_json(dict(type="blur", generation=now["generation"]))
            receive(second)
        assert writes == [b"Vega"] and sizes == [(80, 30), (120, 30)] and not session.closed
    hub.sessions.pop(sid)
    passed("8 mirror: two views, one input owner, stale input dropped, closing a view kept the process")


def test_off(story, monkeypatch):
    """Team mode off: ordinary pages never open the team store."""
    e = story
    opened = []
    original = Store.open.__func__
    monkeypatch.setattr(Store, "open", classmethod(lambda cls, *a, **k: opened.append(a) or original(cls, *a, **k)))
    e.stop()
    e.start()
    for path in ("/api/snapshot", "/api/schema", "/api/terminal/state", "/api/sessions?project=app",
                 "/api/tasks?project=app", f"/api/agents/{ATLAS}/profile", "/api/settings"):
        answer = e.client.get(path)
        assert answer.status_code == 200, (path, answer.status_code)
    e.agent(ATLAS, "Atlas", "messages")
    names = {t["name"] for t in e.client.get("/api/schema").json()["tools"]}
    assert not [name for name in names if name.startswith(("ops_", "team_"))]
    off = e.http("ops_graph", status=409, name="Atlas")
    assert off["reason_code"] == "team_mode_off"
    assert opened == [], opened
    assert not (e.root / "agentops").exists() and not list(e.root.rglob("agentops.sqlite"))
    passed("9 mode off: the store was opened 0 times and no agentops folder exists")
