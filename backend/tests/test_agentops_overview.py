"""One read shows a coordinator its own team, names every source and never reports silence as health."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from backend import clocktime, messagedb, msgledger, stall
from backend.agentops import commands, contract as c, snapshot
from backend.agentops.store import Store
from backend.agentops.workspace import git
from tests.conftest import make_chat
from tests.test_agentops_commands import page, post  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, call

VEGA, SOL = "ag-00000011", "ag-00000012"
SESSIONS = {ATLAS: "Atlas", NOVA: "Nova", VEGA: "Vega", SOL: "Sol"}


def run(view, op, key, actor="operator", **body) -> Any:
    if actor != "operator":
        body["session_id"] = SESSIONS[actor]
    return commands.run(view, actor, op, {"request_id": key, "project": "app", **body})


def own(view, actor, **body) -> Any:
    return commands.read_own(view, actor, {"project": "app", "session_id": SESSIONS[actor], **body})


def seats(answer) -> Any:
    return {r["agent_id"]: r for r in answer["objects"] if r["type"] == "Participation"}


def goals(answer):
    return {r["goal"] for r in answer["objects"] if r["type"] == "Work"}


@pytest.fixture
def teams(world):  # noqa: F811
    """Atlas leads Nova. Vega leads Sol in another team of the same project."""
    root = world.data_root
    for agent in (VEGA, SOL):
        make_chat(root, "app", agent, [], session_ref=SESSIONS[agent])
    from backend import app_settings
    from backend.agent_roles import SETTING

    app_settings.save(root, {SETTING: True})
    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    made = {}
    for lead, worker in ((ATLAS, NOVA), (VEGA, SOL)):
        name = SESSIONS[lead]
        graph = call(world, "ops_graph", name, name=name, changes=[
            {"op": "hub", "key": "lead", "purpose": "coordinate", "name": name},
            {"op": "join", "hub_id": "lead", "to": lead},
            {"op": "hub", "key": "work", "purpose": "work", "name": "Work", "manager_id": "lead"},
            {"op": "join", "hub_id": "work", "to": worker}])
        with Store.open(root, "operator", world) as store:
            seat, = (p for p in store.all(c.Participation) if p.agent_id == worker)
        job = call(world, "ops_work", name + "-work", action="create", participation_id=seat.id,
                   goal=f"Goal of {SESSIONS[worker]}", start="go", revision=REV)
        for version, action in enumerate(("accept", "start"), 1):
            run(world, "ops_work", name + action, worker, action=action, assignment=job["assignment"],
                expected_version=version)
        made[lead] = SimpleNamespace(team=graph["team_id"], ids=graph["ids"], seat=seat, **job)
    return made


def test_visibility(world, teams):  # noqa: F811
    before = own(world, ATLAS)
    assert goals(before) == set() and "overview" not in json.dumps(before)
    lead = own(world, ATLAS, overview=True)
    assert goals(lead) == {"Goal of Nova"}
    assert set(seats(lead)) == {ATLAS, NOVA} and all("overview" in row for row in seats(lead).values())
    work, = (r for r in lead["objects"] if r["type"] == "Work")
    assert work["revision"]["sha"] == REV["sha"] and "checks" in work
    text = json.dumps(lead)
    assert not any(hidden in text for hidden in ("Goal of Sol", VEGA, SOL, teams[VEGA].team))

    worker = own(world, NOVA, overview=True)
    assert goals(worker) == {"Goal of Nova"}
    assert "overview" in seats(worker)[NOVA] and "overview" not in seats(worker)[ATLAS]

    operator = snapshot.read(world, "app", overview=True)
    assert set(seats({"objects": operator.objects})) == set(SESSIONS)
    assert "overview" not in json.dumps(snapshot.read(world, "app").objects)


def test_paused_and_archived(world, teams):  # noqa: F811
    team = teams[ATLAS].team
    call(world, "ops_team", "pause", action="pause", team_id=team, expected_version=1)
    assert goals(own(world, ATLAS, overview=True)) == {"Goal of Nova"}
    call(world, "ops_team", "archive", action="archive", team_id=team, expected_version=2)
    after = own(world, ATLAS, overview=True)
    assert goals(after) == set() and "overview" not in seats(after).get(NOVA, {})


def test_waiting(world, teams, monkeypatch):  # noqa: F811
    job = teams[ATLAS]
    start = clocktime.now()
    monkeypatch.setattr(c, "timestamp", lambda: (start + timedelta(minutes=10)).isoformat())
    run(world, "ops_work", "wait", NOVA, action="wait", assignment=job.assignment, expected_version=3,
        waiting_for={"kind": "hub", "id": teams[VEGA].ids["work"]}, reason="Needs the schema")
    lead_view = own(world, ATLAS, overview=True)
    shown = seats(lead_view)[NOVA]["overview"]
    waiting, = shown["waiting"]
    assert waiting["value"] == {"kind": "hub", "id": teams[VEGA].ids["work"]} and waiting["reason"] == "Needs the schema"
    nova_job, = [r for r in lead_view["objects"] if r["type"] == "Assignment" and r["id"] == job.assignment]
    assert nova_job["waiting_for"] == {"kind": "hub", "id": teams[VEGA].ids["work"]}
    assert nova_job["reason"] == "Needs the schema"
    assert waiting["source"] == "agent" and waiting["at"] == (start + timedelta(minutes=10)).isoformat()
    assert (shown["last_event"]["value"], shown["last_event"]["source"]) == ("command", "agent")
    assert "quiet_s" not in shown
    # Activity by NOVA in a neighboring team is reflected in last_event rather than hidden.
    monkeypatch.setattr(c, "timestamp", lambda: (start + timedelta(minutes=15)).isoformat())
    call(world, "ops_graph", "neighbor-join", team_id=teams[VEGA].team, expected_version=1,
         changes=[{"op": "join", "hub_id": teams[VEGA].ids["work"], "to": NOVA}])
    with Store.open(world.data_root, "operator", world) as store:
        neighbor_seat, = [p for p in store.all(c.Participation)
                          if p.agent_id == NOVA and p.hub_id == teams[VEGA].ids["work"]]
    other_job = call(world, "ops_work", "neighbor-work", action="create", participation_id=neighbor_seat.id,
                     goal="Neighbor goal", start="go")
    run(world, "ops_work", "neighbor-accept", NOVA, action="accept", assignment=other_job["assignment"],
        expected_version=1)
    updated_last = seats(own(world, ATLAS, overview=True))[NOVA]["overview"]["last_event"]
    assert updated_last["at"] == (start + timedelta(minutes=15)).isoformat()
    monkeypatch.setattr(clocktime, "now", lambda: start + timedelta(minutes=15, seconds=stall.QUIET_S))
    quiet = seats(own(world, ATLAS, overview=True))[NOVA]["overview"]["quiet_s"]
    assert (quiet["value"], quiet["source"]) == (stall.QUIET_S, "timer")


def test_recorded_turn(world, teams):  # noqa: F811
    """A chat turn has a local time without an offset. The journal has one. The later wins."""
    meta = world.data_root / "projects/app/chats" / NOVA / "meta.json"
    saved = json.loads(meta.read_text(encoding="utf-8"))
    for shift, expected in ((timedelta(hours=1), ("turn", "cli")), (timedelta(hours=-1), ("command", "agent"))):
        at = (clocktime.now() + shift).replace(tzinfo=None).isoformat()
        meta.write_text(json.dumps(saved | {"message_count": 4, "last_active": at, "last_answer_at": at}), encoding="utf-8")
        for answer in (own(world, ATLAS, overview=True), own(world, NOVA, overview=True)):
            last = seats(answer)[NOVA]["overview"]["last_event"]
            assert (last["value"], last["source"]) == expected
            assert datetime.fromisoformat(last["at"]).tzinfo is not None
    # A turn recorded in another project says nothing here. The agent works in both.
    (world.data_root / "agent_memberships.csv").write_text(
        f"id,at,agent_id,op,project,value,actor\nmb_00000001,2026-12-01T10:00:00,{NOVA},join,app,,operator\n", encoding="utf-8")
    at = (clocktime.now() + timedelta(hours=1)).replace(tzinfo=None).isoformat()
    meta.write_text(json.dumps(saved | {"message_count": 5, "last_active": at, "last_answer_at": at,
                                        "project": "other"}), encoding="utf-8")
    assert seats(own(world, ATLAS, overview=True))[NOVA]["overview"]["last_event"]["value"] == "command"


def test_messages(world, teams):  # noqa: F811
    root = world.data_root

    def send(sender, text, days=0):
        row = msgledger.add(root, project="app", from_agent=sender, to_agent=NOVA, text=text)
        if days:
            at = (clocktime.now() - timedelta(days=days)).replace(tzinfo=None).isoformat()
            with msgledger.transaction(root) as db:
                db.execute("UPDATE messages SET sent_at=? WHERE id=?", (at, row["id"]))

    send(ATLAS, "secret team text", days=2)
    send(ATLAS, "secret fresh text")
    send("operator", "secret operator text", days=3)
    send(VEGA, "secret outside text", days=3)

    def delivery(answer):
        return seats(answer)[NOVA]["overview"]["delivery"]

    answer = own(world, ATLAS, overview=True)
    team = delivery(answer)
    assert (team["value"], team["scope"], team["reason"]) == (5, "all", "inbox")
    age = clocktime.now() - datetime.fromisoformat(team["oldest_at"])
    assert timedelta(days=3) <= age < timedelta(days=3, minutes=5)
    mine = delivery(own(world, NOVA, overview=True))
    everything = delivery({"objects": snapshot.read(world, "app", overview=True).objects})
    assert (mine["value"], mine["scope"]) == (everything["value"], everything["scope"]) == (5, "all")  # with her assignment
    assert "secret" not in json.dumps(answer)
    # The page keeps its own threshold on the shared selection.
    assert len(msgledger.waiting_messages(root)) == 3


def test_unknown_is_not_healthy(world, teams, monkeypatch):  # noqa: F811
    root = str(world.data_root)

    def shown():
        return seats(own(world, ATLAS, overview=True))[NOVA]["overview"]

    stall.forget()
    assert shown()["terminal"] == {"value": None, "source": "cli", "at": None}
    now = stall.now()
    asked: Any = {NOVA: {"code": "question", "question": "permission", "since": "2030-01-01T00:00:00+00:00",
                         "screen": "Run pytest? " + "x" * 2000}}
    monkeypatch.setitem(stall._LAST, root, stall.Inspection(now, asked, frozenset({NOVA})))
    question = shown()["terminal"]
    assert (question["value"], question["question"], question["decides"]) == ("question", "permission", "operator")
    assert question["text"].startswith("Run pytest? x") and len(question["text"]) == 1000
    asked[NOVA]["screen"] = ""
    assert shown()["terminal"]["text"] is None
    monkeypatch.setitem(stall._LAST, root, stall.Inspection(now, {}, frozenset({NOVA})))
    assert shown()["terminal"]["value"] == "no_known_stall"
    monkeypatch.setitem(stall._LAST, root, stall.Inspection(now, {}, frozenset({ATLAS})))
    assert shown()["terminal"]["value"] is None
    monkeypatch.setitem(stall._LAST, root, stall.Inspection(now - stall.LAST_FRESH_S - 5, {}, frozenset({NOVA})))
    assert shown()["terminal"]["value"] is None

    def broken(*args):
        raise OSError("busy")

    monkeypatch.setattr(msgledger, "undelivered", broken)
    assert shown()["delivery"]["value"] is None


def test_place_and_head(world, teams, tmp_path):  # noqa: F811
    """A coordinator can name the path to its team. Another team's path stays hidden."""
    repos = {}
    for lead, worker in ((ATLAS, NOVA), (VEGA, SOL)):
        repo = repos[lead] = tmp_path / ("copy-" + SESSIONS[worker])
        repo.mkdir()
        git(repo, "init", "-b", "trunk")
        git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
            "commit", "--allow-empty", "-m", SESSIONS[worker])
        with Store.open(world.data_root, "operator", world, write=True) as store:
            place = store.add(c.Workspace, "place", project="app", directory=str(repo), writer_id=worker,
                              repository=str(repo), ref="refs/heads/trunk")
            store.edit(store.get(c.Participation, teams[lead].seat.id), "ready", workspace_id=place.id)
    head = git(repos[ATLAS], "rev-parse", "HEAD")
    lead = own(world, ATLAS, overview=True)
    operator = {"objects": snapshot.read(world, "app", overview=True).objects}
    for answer in (lead, operator, own(world, NOVA, overview=True)):
        shown = seats(answer)[NOVA]["overview"]
        assert (shown["place"]["value"], shown["place"]["directory"]) == ("refs/heads/trunk", str(repos[ATLAS]))
        assert (shown["head"]["value"], shown["head"]["source"]) == (head, "server")
    # The branch on disk, even after the agent left the one recorded for its place.
    for move, ref in ((("checkout", "-b", "feat/next"), "refs/heads/feat/next"), (("checkout", "--detach"), None)):
        git(repos[ATLAS], *move)
        shown = seats(own(world, ATLAS, overview=True))[NOVA]["overview"]
        assert (shown["place"]["value"], shown["head"]["ref"], shown["head"]["value"]) == (
            "refs/heads/trunk", ref, head)
    work, = (r for r in lead["objects"] if r["type"] == "Work")
    assert work["revision"]["sha"] == REV["sha"] != head and "stale" not in json.dumps(lead)
    assert seats(lead)[ATLAS]["overview"]["head"]["value"] is None
    assert str(repos[VEGA]) not in json.dumps(lead)


def test_message_queries_do_not_grow(world, teams, monkeypatch):  # noqa: F811
    root = world.data_root
    ids = teams[ATLAS].ids
    seen = []
    connection = messagedb.connection

    from contextlib import contextmanager

    @contextmanager
    def traced(*args, **kwargs):
        with connection(*args, **kwargs) as db:
            db.set_trace_callback(seen.append)
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    monkeypatch.setattr(messagedb, "connection", traced)

    def queries():
        seen.clear()
        answer = own(world, ATLAS, overview=True)
        return len(seats(answer)), [sql for sql in seen if "FROM messages" in sql]

    msgledger.add(root, project="app", from_agent=ATLAS, to_agent=NOVA, text="waits")
    people, first = queries()
    assert people == 2 and len(first) == 1, first
    extra = [f"ag-000001{n:02d}" for n in range(8)]
    for agent in extra:
        make_chat(root, "app", agent, [], session_ref=agent)
    call(world, "ops_graph", "grow", team_id=teams[ATLAS].team, expected_version=1,
         changes=[{"op": "join", "hub_id": ids["work"], "to": agent} for agent in extra])
    with msgledger.transaction(root) as db:
        fields = [r[1] for r in db.execute("PRAGMA table_info(messages)")]
        source = dict(zip(fields, db.execute("SELECT * FROM messages LIMIT 1").fetchone()))
        db.executemany(f"INSERT INTO messages ({','.join(fields)}) VALUES ({','.join('?' * len(fields))})",
                       [tuple((source | {"id": f"msg_old{n:05d}", "delivered_via": "hook", "_return_key": ""})[f]
                              for f in fields) for n in range(5000)])
    people, second = queries()
    assert people == 10 and len(second) == 1, second
    with connection(root) as db:
        plan = " ".join(str(tuple(row)) for row in db.execute("EXPLAIN QUERY PLAN " + second[0]))
    assert "pending_messages" in plan or "inbox" in plan, plan


def test_route(page, world, monkeypatch):  # noqa: F811
    assert post(page, "ops_read", "bad", overview="yes").status_code == 422
    monkeypatch.setattr(msgledger, "undelivered", lambda *a, **k: pytest.fail("read while team mode is off"))
    off = post(page, "ops_read", "off", overview=True)
    assert off.is_success and not off.json()["team_mode"]
    assert not (world.data_root / "agentops").exists()
