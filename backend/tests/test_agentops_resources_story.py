"""The team story goes on: replacement marks, new folders, Registry checks, expiry and both switches.

HTTP and MCP are the real entry points; the CLI and the lost terminals are synthetic.
"""
import asyncio
import json
from datetime import timedelta

from backend import agent_roles, app_settings, mcp
from backend.agentops import contract as c
from backend.agentops import scan_tick
from backend.agentops.store import Store
from backend.routers import terminal
from tests.test_agentops_org import ATLAS, NOVA
from tests.test_agentops_team_story import VEGA, capture, passed, story  # noqa: F401
from tests.test_codex_identity import CODEX_A, DAEMON, THREAD_A, _Api, _run

PRIVATE = ("directory_identity", "scan_notice")


def team_of(e, **settings):
    app_settings.save(e.root, {agent_roles.SETTING: True})
    e.http("ops_config", settings={"registry": True, "create_roots": [str(e.trees)], **settings})
    graph = e.http("ops_graph", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Lead"},
        {"op": "join", "hub_id": "lead", "to": ATLAS},
        {"op": "hub", "key": "work", "purpose": "work", "name": "Work", "manager_id": "lead"}])
    e.http("ops_access", to=ATLAS, grant={
        "actions": ["spawn", "connect", "create_resource"], "scope": {"projects": ["app"]}})
    return graph["team_id"], graph["ids"]


def folder_item(ids, path, key="v"):
    return {"key": key, "name": "Vega", "hub_id": ids["work"], "role_id": "worker", "mode": "new", "cli": "codex",
            "start": "wait", "workspace": {"type": "directory", "path": path}}


def test_replaced(story, monkeypatch):  # noqa: F811
    e = story
    team, ids = team_of(e)
    joined = e.http("ops_graph", team_id=team, expected_version=e.team(team)["version"],
                    changes=[{"op": "join", "hub_id": ids["work"], "to": NOVA}])
    assert joined["team_id"] == team
    seat, = (r for r in e.objects().values() if r["type"] == "Participation" and r["agent_id"] == NOVA)
    capture(e.root, "ag-00000014", "Sirius", "Sirius")
    e.app.state.store.rebuild()
    e.http("ops_replace", participation_id=seat["id"], to="ag-00000014", expected_version=seat["version"])

    e.app.state.store.rebuild()
    agents = {a["agent_id"]: a for a in e.http("ops_read")["agents"]}
    assert agents[NOVA]["replacement"]["successor_id"] == "ag-00000014" and not agents[NOVA]["active_member"]
    assert agents["ag-00000014"]["active_member"] and not agents["ag-00000014"]["replacement"]
    assert agents[ATLAS]["active_member"] and not agents[ATLAS]["replacement"]
    passed("10 the replaced agent is marked with its successor, active participants are not")

    hub, started = e.app.state.terminal_hub, []
    rows = [dict(id="Atlas", project="app", agent_id=ATLAS), dict(id="Nova", project="app", agent_id=NOVA),
            dict(id="Sirius", project="app", agent_id="ag-00000014")]
    monkeypatch.setattr(terminal, "enabled", lambda _: True)
    monkeypatch.setattr(hub, "lost", lambda *_: rows)
    monkeypatch.setattr(hub, "_wake_locked", lambda root, cfg, store, row, **_: (
        started.append(row["id"]) or {"restore_status": "restored"}))
    path = "/api/terminal/restore"
    listed = {r["id"]: r for r in e.client.get(path).json()["sessions"]}
    assert [listed[k]["active_member"] for k in ("Atlas", "Nova", "Sirius")] == [True, False, True]
    active = e.client.post(path, json={"actor": "operator", "active_only": True}).json()
    assert started == ["Atlas", "Sirius"] and active["restored"] == 2
    assert [r.get("reason") for r in active["results"]] == [None, "replaced", None]
    started.clear()
    assert e.client.post(path, json={"actor": "operator"}).json()["restored"] == 3 and len(started) == 3
    passed("11 restoring active participants skipped the replaced one, the ordinary restore took all three")


def test_new_folder(story):  # noqa: F811
    e = story
    team, ids = team_of(e)
    seen = []

    def both():
        seen.append(e.http("ops_read"))
        seen.append(e.agent(ATLAS, "Atlas", "ops_read"))

    def launch(path, via_mcp, **other):
        body = {"team_id": team, "items": [folder_item(ids, path)], **other}
        answer = e.agent(ATLAS, "Atlas", "ops_spawn", **body) if via_mcp else e.http("ops_spawn", **body)
        seen.append(answer)
        both()
        return answer["items"][0]

    (e.trees / "Taken").mkdir()
    (e.trees / "Taken" / "notes.txt").write_text("Nova")
    for via_mcp in (True, False):
        taken = launch("Taken", via_mcp)
        assert taken["error"] == "occupied" and not e.cli.opened
    assert (e.trees / "Taken" / "notes.txt").read_text() == "Nova"
    passed("12 an occupied path was refused over HTTP and MCP, its file was untouched")

    for via_mcp, name in ((True, "Moved"), (False, "Swapped")):
        e.cli.fail = "open"
        failed = launch(name, via_mcp)
        assert failed["stage"] == "failed" and failed["retry"] and (e.trees / name).is_dir()
        (e.trees / name).rename(e.trees / (name + "-old"))
        (e.trees / name).mkdir()
        e.cli.fail = ""
        again = launch(name, via_mcp, retry=failed["id"], expected_version=failed["version"])
        assert again["error"] == "reconciliation_required" and again["reconciliation"] and not again["retry"]
    assert not e.cli.opened
    passed("13 a folder replaced between a failure and its retry is reported as unconfirmed, nothing started")

    done = launch("Vega", True)
    assert done["stage"] == "ready" and e.cli.opened[0][1] == e.trees / "Vega"
    e.app.state.store.rebuild()
    both()
    place = e.record(c.Workspace, done["workspace_id"])
    assert place.writer_id == VEGA and [e.record(c.Resource, k).owner for k in place.owned] == [VEGA]
    with Store.open(e.root, "operator", e.app.state.store) as store:
        assert sum("directory_identity" in r.parameters for r in store.all(c.Item)) == 3
    assert not [key for key in PRIVATE if key in json.dumps(seen)]
    passed(f"14 a new folder launch succeeded; the internal folder mark is stored and absent from {len(seen)} answers")


def test_registry_check(story):  # noqa: F811
    e = story
    team, ids = team_of(e, scan_roots=[], scan_interval_minutes=0)
    first = e.agent(ATLAS, "Atlas", "ops_spawn", team_id=team, items=[folder_item(ids, "Vega")])["items"][0]
    assert first["stage"] == "ready"
    known, = e.record(c.Workspace, first["workspace_id"]).owned
    (e.trees / "Stray").mkdir()
    config = e.http("ops_read")
    settings, = (r for r in config["objects"] if r["type"] == "ProjectSettings")
    e.http("ops_config", expected_version=settings["version"], settings={"scan_roots": [str(e.trees)]})
    assert e.http("ops_read")["scan"]["status"] == "not_run"

    e.http("ops_resource", action="scan")
    snapshot = e.http("ops_read")
    assert snapshot["scan"]["status"] == "ok" and snapshot["scan"]["errors"] == 0
    assert [(k["kind"], k["address"]) for k in snapshot["scan"]["candidates"]] == [("directory", str(e.trees / "Stray"))]
    assert e.record(c.Resource, known).discrepancy is None
    passed("15 Check now listed the unregistered folder and left the registered one alone")

    (e.trees / "Vega").rename(e.root.parent / "Vega-elsewhere")
    e.agent(ATLAS, "Atlas", "ops_resource", action="scan")
    lost = e.record(c.Resource, known)
    assert lost.discrepancy == "missing" and lost.owner == VEGA and lost.status == "active"
    version = lost.version
    e.http("ops_resource", action="scan")
    assert e.record(c.Resource, known).version == version
    (e.root.parent / "Vega-elsewhere").rename(e.trees / "Vega")
    e.http("ops_resource", action="scan")
    assert e.record(c.Resource, known).discrepancy is None
    answers = [e.http("ops_read"), e.agent(ATLAS, "Atlas", "ops_read")]
    assert not [key for key in PRIVATE if key in json.dumps(answers)]
    passed("16 a moved folder became missing after one full check, a repeat changed nothing, its return cleared the mark")


def test_expiry(story, monkeypatch):  # noqa: F811
    e = story
    team_of(e)
    now = scan_tick.clocktime.now()
    made = e.http("ops_resource", action="register", kind="environment", address="Sandbox", purpose="Search",
                  expires_at=(now + timedelta(hours=1)).isoformat(), to=ATLAS)
    key = made["resource_id"]
    schedule = scan_tick.Schedule()

    def tick(at):
        with monkeypatch.context() as patch:
            patch.setattr(scan_tick.clocktime, "now", lambda: at)
            asyncio.run(schedule.run(e.app.state))

    tick(now)
    assert e.record(c.Resource, key).status == "active"
    for _ in range(3):
        tick(now + timedelta(hours=1))
    expired = e.record(c.Resource, key)
    assert expired.status == "review" and expired.owner == ATLAS and expired.version == made["version"] + 1
    assert e.objects()[key]["status"] == "review"
    e.http("ops_resource", action="extend", resource_id=key, expected_version=expired.version,
           expires_at=(now + timedelta(days=2)).isoformat())
    renewed = e.record(c.Resource, key)
    assert renewed.status == "active" and renewed.notification_key is None
    tick(now + timedelta(hours=2))
    assert e.record(c.Resource, key).version == renewed.version
    passed("17 the deadline asked for a review once and kept the owner, an extension cleared it")


def test_switches(story, monkeypatch):  # noqa: F811
    e = story
    team_of(e, scan_roots=[str(e.trees)], scan_interval_minutes=1)
    ops = {name for name in mcp.ops_tools.SUMMARIES}
    # The capture hook itself records this chat, so the server names the caller.
    capture(e.root, CODEX_A, "Codex", THREAD_A)
    monkeypatch.setattr("tests.test_codex_identity.DAEMON", DAEMON.replace("'alpha'", "'app'"))
    from tests import test_codex_identity
    _run(test_codex_identity.DAEMON, e.root.parent, e.root, e.repo, THREAD_A)
    e.app.state.store.rebuild()

    def tools():
        translator = mcp.Translator(_Api(e.client), cwd=str(e.repo))
        translator.thread = THREAD_A
        who = translator.identity()
        assert who["agent_id"] == CODEX_A and who["project"] == "app"
        translator.schema = e.client.get("/api/schema").json()
        return {t["name"] for t in translator._tool_definitions()} & ops

    def set_registry(on):
        row, = (r for r in e.http("ops_read")["objects"] if r["type"] == "ProjectSettings")
        e.http("ops_config", expected_version=row["version"], settings={"registry": on})

    def timer_opens():
        opened, original = [], Store.open.__func__
        with monkeypatch.context() as patch:
            patch.setattr(Store, "open", classmethod(
                lambda cls, *a, **k: opened.append(a) or original(cls, *a, **k)))
            schedule = scan_tick.Schedule()
            for _ in range(3):
                asyncio.run(schedule.run(e.app.state))
        return len(opened)

    assert tools() == ops
    assert timer_opens() > 0
    set_registry(False)
    assert tools() == ops - {"ops_resource"}
    assert timer_opens() == 0
    off = e.http("ops_resource", status=409, action="scan")
    assert off["reason_code"] == "registry_off"
    set_registry(True)
    app_settings.save(e.root, {agent_roles.SETTING: False})
    assert tools() == {"ops_read", "ops_resource"}
    set_registry(False)
    assert tools() == set() and timer_opens() == 0
    passed("18 switches: with Registry off MCP declares no ops_resource and the timers opened the store 0 times")
