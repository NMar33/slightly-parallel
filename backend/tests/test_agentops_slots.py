"""One participant, one place: what it is called, how agents name it and what they no longer see."""
import json

import pytest
from fastapi import HTTPException

from backend import app_settings, mcp_args
from backend.agent_roles import SETTING
from backend.agentops import contract as c, pool, roles, slots, tools
from backend.agentops.slots import Named
from backend.agentops.store import Store
from tests.agentops_agent import AgentOps
from tests.test_agentops_commands import page, post  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, call
from tests.test_codex_identity import _Api

VEGA, SOL = "ag-00000021", "ag-00000022"


@pytest.fixture
def team(world):  # noqa: F811
    """A coordinator, a worker and a critic, each with a place the server named."""
    root = world.data_root
    for agent, name in ((VEGA, "Vega"), (SOL, "Sol")):
        folder = root / "projects" / "app" / "chats" / agent
        folder.mkdir()
        (folder / "meta.json").write_text(json.dumps({
            "agent_id": agent, "project": "app", "session_ref": name, "name": name, "tool": "antigravity"}), encoding="utf-8")
    app_settings.save(root, {SETTING: True})
    with Store.open(root, "operator", world, write=True) as store:
        for agent, session, role in ((NOVA, "Nova", "worker"), (VEGA, "Vega", "critic"), (SOL, "Sol", "critic")):
            roles.assign(store, agent, session, role, {})
    made = call(world, "ops_graph", "team", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "name": "Lead", "purpose": "coordinate"},
        {"op": "join", "slot": "lead", "to": ATLAS},
        {"op": "join", "to": NOVA}, {"op": "join", "to": VEGA}])
    return made["team_id"]


def edit(world, key, team, *changes):  # noqa: F811
    with Store.open(world.data_root, "operator", world) as store:
        version = store.get(c.Team, team).version
    return call(world, "ops_graph", key, team_id=team, expected_version=version, changes=list(changes))


def names(world):  # noqa: F811
    with Store.open(world.data_root, "operator", world) as store:
        return {hub.name: hub for hub in store.all(c.Hub)}


def refused(status, run, *args, **kwargs):
    with pytest.raises(HTTPException) as error:
        run(*args, **kwargs)
    assert error.value.status_code == status, error.value.detail
    return json.dumps(error.value.detail)


def job(world, team, key, to="worker-1", agent=NOVA):  # noqa: F811
    made = call(world, "ops_work", key, action="create", to=to, team_id=team, goal=key, start="go", revision=REV)
    for action in ("accept", "start"):
        call(world, "ops_work", f"{action}-{key}", agent, action=action, assignment=made["assignment"])
    return made


def test_who_joins_gets_a_place_named_by_the_role(world, team):  # noqa: F811
    assert {name: hub.purpose for name, hub in names(world).items()} == {
        "Lead": "coordinate", "worker-1": "work", "critic-1": "review"}
    edit(world, "second", team, {"op": "join", "to": SOL})
    assert "critic-2" in names(world)


def test_a_name_belongs_to_one_place_of_a_team(world, team):  # noqa: F811
    for n, change in enumerate(({"op": "hub", "key": "x", "name": "WORKER-1"}, {"op": "join", "to": SOL, "name": "lead"},
                                {"op": "rename", "slot": "critic-1", "name": "Worker-1"})):
        assert "already exists in this team" in refused(409, edit, world, f"taken-{n}", team, change)
    assert "like an ID" in refused(422, edit, world, "id", team, {"op": "rename", "slot": "critic-1", "name": VEGA})
    edit(world, "case", team, {"op": "rename", "slot": "WORKER-1", "name": "Worker-1"})      # Its own name is free to it.
    assert "Worker-1" in names(world)
    assert call(world, "ops_graph", "other", name="Nova", changes=[{"op": "hub", "key": "x", "name": "Lead"}])["team_id"]


def test_a_name_that_fits_two_teams_is_refused_unless_one_is_the_actors(world, team):  # noqa: F811
    other = call(world, "ops_graph", "other", name="Nova", changes=[{"op": "hub", "key": "x", "name": "Worker-1"}])
    with Store.open(world.data_root, "operator", world) as store:
        refused(409, pool.address, store, "app", Named("worker-1"))
        assert pool.address(store, "app", Named("worker-1"), team_id=other["team_id"]).id == other["ids"]["x"]
        refused(404, pool.address, store, "app", Named("nobody"))
        refused(404, pool.address, store, "app", "aoh_00000000")
        refused(409, pool.seat_of, store, "app", Named("worker-1"), team_id=other["team_id"])       # Nobody holds it.
    with Store.open(world.data_root, NOVA, world) as store:
        assert pool.address(store, "app", Named("worker-1")).team_id == team


def test_a_shared_place_names_no_one_participant(world, team):  # noqa: F811
    edit(world, "pool", team, {"op": "join", "slot": "critic-1", "to": SOL})
    with Store.open(world.data_root, "operator", world) as store:
        assert "share" in refused(409, pool.seat_of, store, "app", Named("critic-1"))


def test_a_review_finds_its_sender_and_the_one_critic(world, team):  # noqa: F811
    work = job(world, team, "Search")
    sent = call(world, "ops_request", "review", NOVA, work=work["work"], revision=REV)
    assert sent["executor"] == VEGA
    with Store.open(world.data_root, "operator", world) as store:
        request = store.get(c.Request, sent["request"])
        hubs = {hub.id: hub.name for hub in store.all(c.Hub)}
        assert (hubs[request.from_hub], hubs[request.to_hub]) == ("worker-1", "critic-1")
    refused(403, call, world, "ops_request", "not-mine", ATLAS, work=work["work"], revision=REV)

    edit(world, "second", team, {"op": "join", "to": SOL})
    more = job(world, team, "Filter")
    said = refused(422, call, world, "ops_request", "which", NOVA, work=more["work"], revision=REV)
    assert "critic-1, critic-2" in said
    assert call(world, "ops_request", "named", NOVA, work=more["work"], revision=REV, to="Critic-2")["executor"] == SOL


def test_a_team_without_a_critic_says_so(world, team):  # noqa: F811
    edit(world, "work", team, {"op": "rename", "slot": "critic-1", "name": "Reader"})
    with Store.open(world.data_root, "operator", world, write=True) as store:
        seat = next(p for p in store.all(c.Participation) if p.agent_id == VEGA)
        store.edit(store.get(c.Hub, seat.hub_id), "purpose", purpose="work")
    work = job(world, team, "Search")
    assert call(world, "ops_request", "by-role", NOVA, work=work["work"], revision=REV)["executor"] == VEGA
    with Store.open(world.data_root, "operator", world, write=True) as store:
        roles.unassign(store, VEGA, "Vega")
    more = job(world, team, "Filter")
    assert "No critic" in refused(422, call, world, "ops_request", "nobody", NOVA, work=more["work"], revision=REV)


def test_required_places_go_by_name(world, team):  # noqa: F811
    made = call(world, "ops_work", "work", action="create", to="worker-1", goal="Search", required_slots=["critic-1"])
    critic = names(world)["critic-1"].id
    with Store.open(world.data_root, "operator", world) as store:
        assert store.get(c.Work, made["work"]).required_hubs == [critic]


def test_a_repeated_replacement_answers_as_the_first_did(world, team):  # noqa: F811
    """The place has another participant by then. The name is looked up behind the receipt."""
    body = dict(slot="critic-1", to=SOL, expected_version=1, transfer=False)
    first = call(world, "ops_replace", "swap", **body)
    assert call(world, "ops_replace", "swap", **body) == first
    with Store.open(world.data_root, "operator", world) as store:
        assert pool.seat_of(store, "app", Named("critic-1")).agent_id == SOL
    refused(422, call, world, "ops_replace", "both", participation_id=first["participation_id"], **body)


def test_agents_are_shown_places_and_no_machinery(page, world, team, monkeypatch):  # noqa: F811
    hidden = {"participation_id", "from_hub", "to_hub", "required_hubs", "role_version", "expected_role_version"}
    for name in tools.SUMMARIES:
        assert not hidden & mcp_args.TOOL_ARGS[name], name
        assert ("preview" in mcp_args.TOOL_ARGS[name]) == (name in ("ops_spawn", "ops_replace", "ops_team")), name
    translator = AgentOps(_Api(page), cwd=str(world.data_root))
    monkeypatch.setattr(translator, "_ask_identity", lambda: {
        "agent_id": ATLAS, "session_id": "Atlas", "project": "app", "identity_source": "thread"})
    made = translator.call("ops_work", {"action": "create", "to": "worker-1", "goal": "Search", "request_id": "work"})
    assert made["status"] == "sent"
    with Store.open(world.data_root, "operator", world) as store:
        version = store.get(c.Team, team).version
    linked = translator.call("ops_graph", {"team_id": team, "expected_version": version, "request_id": "link", "changes": [
        {"op": "connect", "key": "edge", "from_slot": "worker-1", "to": "critic-1", "type_id": "consult"}]})
    assert linked["ids"]["edge"]


def test_free_names_skip_what_is_taken(world, team):  # noqa: F811
    with Store.open(world.data_root, "operator", world, write=True) as store:
        assert slots.create(store, team, "worker").name == "worker-2"
        assert slots.create(store, team, "").name == "member-1"
        assert slots.create(store, team, "coordinator").name == "coordinator"
        assert slots.create(store, team, "coordinator").name == "coordinator-1"


def test_a_launch_refused_before_it_got_a_place_stays_on_the_page_and_gets_one_on_retry(page, world, team, monkeypatch):  # noqa: F811
    from backend.agentops import spawn
    from backend.agentops.spawn_terminal import MissingExecutable
    from tests.test_agentops_spawn import CLI

    class Terminal(CLI):
        def check(self, *_):
            if self.fail:
                raise MissingExecutable("CLI unavailable")

        def identify(self, sid, project, cli):
            return c.Agent(agent_id=SOL, session_ref="Sol", home=project)

    cli = Terminal()
    cli.fail = "check"
    monkeypatch.setattr(spawn, "Terminal", lambda *_: cli)
    monkeypatch.setattr(spawn.termlib, "registered_project_dirs", lambda _: {"app": world.data_root})
    with Store.open(world.data_root, "operator", world, write=True) as store:
        roles.unassign(store, SOL, "Sol")
    row = {"key": "a", "name": "Reader", "role_id": "critic", "cli": "codex"}

    def shown():
        return [o for o in post(page, "ops_read", "read").json()["objects"] if o["type"] == "Item"]

    def launch(key, **more):
        answer = post(page, "ops_spawn", key, team_id=team, items=[row], **more)
        assert answer.is_success, answer.text
        return answer.json()["items"][0]

    failed = launch("first")
    assert failed["stage"] == "failed" and failed["retry"] and not failed["hub_id"]
    assert [item["id"] for item in shown()] == [failed["id"]] and "Reader" not in names(world)
    cli.fail = ""
    ready = launch("again", retry=failed["id"], expected_version=failed["version"])
    assert ready["stage"] == "ready", ready
    place = names(world)["Reader"]
    assert ready["hub_id"] == place.id and place.purpose == "review"
    with Store.open(world.data_root, "operator", world) as store:
        assert next(p for p in store.all(c.Participation) if p.agent_id == SOL).hub_id == place.id


def test_a_launch_without_a_place_is_followed_by_its_name(page, world, team):  # noqa: F811
    with Store.open(world.data_root, "operator", world, write=True) as store:
        shared = dict(key="a", name="Reader", parameters={}, coordinator_id="operator", mode="new", start="wait")
        old, new = (store.add(c.Launch, "spawn", request_id=key, team_id=team, project="app", initiator="operator")
                    for key in ("old", "new"))
        failed = store.add(c.Item, "planned", launch_id=old.id, hub_id="", stage="failed", **shared)
        ready = store.add(c.Item, "planned", launch_id=new.id, stage="ready", hub_id=slots.create(store, team, "critic", name="Reader").id, **shared)
    rows = {o["id"]: o for o in post(page, "ops_read", "read").json()["objects"] if o["type"] == "Item"}
    assert rows[failed.id]["later_ready"] == ready.id and "later_ready" not in rows[ready.id]


def test_a_name_is_never_like_an_id(world, team):  # noqa: F811
    for n, taken in enumerate(("aoh_docs", "AOP_1", "aows_00000001", "aors_x", ATLAS, ATLAS.upper())):
        said = refused(422, edit, world, f"id-{n}", team, {"op": "rename", "slot": "critic-1", "name": taken})
        assert "cannot be named like" in said
    edit(world, "plain", team, {"op": "rename", "slot": "critic-1", "name": "aorta"})
    # Every kind of record AgentOps numbers is covered.
    assert all(prefix in slots.INTERNAL_IDS for prefix in c.PREFIXES.values())


def test_a_named_team_holds_for_an_id_as_for_a_name(world, team):  # noqa: F811
    other = call(world, "ops_graph", "other", name="Nova", changes=[{"op": "hub", "key": "x", "name": "Desk"}])["team_id"]
    worker = names(world)["worker-1"].id
    with Store.open(world.data_root, "operator", world) as store:
        seat = pool.seat_of(store, "app", Named("worker-1"))
        for look, key in ((pool.address, worker), (pool.address, Named(worker)), (pool.seat_of, Named(worker)), (pool.seat_of, seat.id)):
            assert look(store, "app", key, team_id=team)
            refused(403, look, store, "app", key, team_id=other)
            refused(404, look, store, "app", key, team_id="aot_00000000")
    refused(404, call, world, "ops_work", "nowhere", action="create", goal="Search", to=worker, team_id="aot_00000000")


def test_a_connection_prefers_the_places_of_the_team_it_is_made_in(world, team):  # noqa: F811
    other = call(world, "ops_graph", "other", name="Nova", changes=[
        {"op": "hub", "key": "x", "name": "critic-1", "purpose": "review"}, {"op": "hub", "key": "y", "name": "Desk"}])
    own = names_of(world, team)
    edge = edit(world, "own", team, {"op": "connect", "key": "e", "from_slot": "worker-1", "to": "critic-1", "type_id": "review"})
    far = edit(world, "far", team, {"op": "connect", "key": "e", "from_slot": "worker-1", "to": "desk", "type_id": "consult"})
    by_id = edit(world, "id", team, {"op": "connect", "key": "e", "from_slot": "worker-1", "to": other["ids"]["x"], "type_id": "review"})
    with Store.open(world.data_root, "operator", world) as store:
        ends = [store.get(c.Connection, made["ids"]["e"]).to_hub for made in (edge, far, by_id)]
    assert ends == [own["critic-1"].id, other["ids"]["y"], other["ids"]["x"]]


def names_of(world, team):  # noqa: F811
    with Store.open(world.data_root, "operator", world) as store:
        return {hub.name: hub for hub in store.all(c.Hub) if hub.team_id == team}


def test_who_joins_the_graph_is_placed_as_by_a_launch(world, team):  # noqa: F811
    with Store.open(world.data_root, "operator", world, write=True) as store:
        roles.assign(store, SOL, "Sol", "coordinator", {}, check_expected=False)
    edit(world, "deputy", team, {"op": "join", "to": SOL})
    hubs = names_of(world, team)
    assert hubs["coordinator"].purpose == "coordinate"
    assert {hub.manager_id for name, hub in hubs.items() if name != "Lead"} == {hubs["Lead"].id}


@pytest.mark.parametrize("roles_given", ["worker", {}, {"worker": 1}, 7, None])
def test_the_roles_of_a_new_place_are_a_list(world, team, roles_given):  # noqa: F811
    before = names(world)
    for n, change in enumerate(({"op": "hub", "key": "x", "name": "Desk"}, {"op": "join", "to": SOL})):
        refused(422, edit, world, f"roles-{n}", team, change | {"role_ids": roles_given})
    assert names(world) == before


def test_an_old_name_that_is_anothers_id_is_refused_and_the_pages_id_is_not(world, team):  # noqa: F811
    """A journal from before the rule may hold one. The work must not go to whoever has the ID."""
    own = names(world)
    worker, critic = own["worker-1"].id, own["critic-1"].id
    with Store.open(world.data_root, "operator", world, write=True) as store:
        seats = {p.hub_id: p for p in store.all(c.Participation)}
        store.edit(store.get(c.Hub, critic), "renamed", name=worker)
        store.edit(store.get(c.Hub, own["Lead"].id), "renamed", name=seats[worker].id)

    def create(key, **place):
        return call(world, "ops_work", key, action="create", goal="Search", **place)

    for n, unclear in enumerate((worker, seats[worker].id)):
        assert "Several places" in refused(409, create, f"to-{n}", to=unclear)
    refused(409, call, world, "ops_replace", "swap", slot=worker, to=SOL, expected_version=1, transfer=False)
    refused(409, create, "required", participation_id=seats[worker].id, required_slots=[worker])
    refused(409, edit, world, "connect", team, {"op": "connect", "from_slot": worker, "to": own["Lead"].id, "type_id": "consult"})
    # The page says which record it means. It is never read as a name.
    made = create("page", participation_id=seats[worker].id, required_hubs=[worker])
    edge = edit(world, "page-edge", team, {"op": "connect", "key": "e", "from_hub": worker, "to_hub": critic, "type_id": "consult"})
    with Store.open(world.data_root, "operator", world) as store:
        assert store.get(c.Assignment, made["assignment"]).participation_id == seats[worker].id
        assert store.get(c.Work, made["work"]).required_hubs == [worker]
        assert store.get(c.Connection, edge["ids"]["e"]).from_hub == worker
    refused(404, create, "page-name", participation_id="worker-1")
    refused(404, edit, world, "page-hub", team, {"op": "rename", "hub_id": "worker-1", "name": "Desk"})
