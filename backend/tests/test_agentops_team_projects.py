"""One team in several projects: every project's right counts, and membership is never a side effect."""
import json
from typing import Any

import pytest

from backend import memberships
from backend.agentops import access, lifecycle, pool
from backend.agentops import contract as c
from backend.agentops.store import Store
from tests.test_agentops_commands import page, post  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, setup_team


@pytest.fixture
def shared(page, world):  # noqa: F811
    """Atlas's team works in app and site. Nova is in both projects, Atlas in app only."""
    folder = world.data_root / "projects" / "site"
    folder.mkdir()
    (folder / "goals.csv").write_text("id,goal_text\n", encoding="utf-8")
    memberships.write(world.data_root, NOVA, "join", "site")
    view = page.app.state.store
    setup_team(view)

    def edit(key, *changes, **body):
        with Store.open(view.data_root, "operator", view) as store:
            team, = store.all(c.Team)
        return post(page, "ops_graph", key, team_id=team.id, expected_version=team.version, changes=list(changes), **body)

    def records(kind):
        with Store.open(view.data_root, "operator", view) as store:
            return store.all(kind)

    page.view, page.edit, page.records = view, edit, records
    added = edit("add", {"op": "add_project", "project": "site"})
    assert added.is_success, added.text
    return page


def seat(page, agent):  # noqa: F811
    return next(p for p in page.records(c.Participation) if p.agent_id == agent and not p.left_at)


def acting(page, agent, op, key, **body) -> Any:  # noqa: F811
    from fastapi import HTTPException

    from backend.agentops import commands

    try:
        return commands.run(page.view, agent, op, {
            "project": "app", "request_id": key, "session_id": {ATLAS: "Atlas", NOVA: "Nova"}[agent], **body})
    except HTTPException as exc:
        return exc


def move(page, agent, project):  # noqa: F811
    """The agent leaves app, where it began, for another project."""
    root = page.view.data_root
    if project not in memberships.existing_codes(root):
        folder = root / "projects" / project
        folder.mkdir()
        (folder / "goals.csv").write_text("id,goal_text\n", encoding="utf-8")
    if access.member(page.view, agent, project) is None:
        memberships.write(root, agent, "join", project)
    memberships.write(root, agent, "home", project)
    memberships.write(root, agent, "leave", "app")


def grant(page, project, agent=NOVA):  # noqa: F811
    done = post(page, "ops_access", "grant" + project + agent, project=project, to=agent,
                grant={"actions": ["graph"], "scope": {"projects": [project]}})
    assert done.is_success, done.text


def test_a_project_brings_no_membership_and_no_grant(shared):
    team, = shared.records(c.Team)
    assert team.projects == ["app", "site"] and not shared.records(c.Grant)
    keys = [seat(shared, agent).hub_id for agent in (ATLAS, NOVA)]
    with Store.open(shared.view.data_root, "operator", shared.view) as store:
        assert access.member(shared.view, ATLAS, "site") is None
        hubs = [store.get(c.Hub, key) for key in keys]
        assert not pool.eligible(store, "site", hubs[0]) and pool.eligible(store, "site", hubs[1])
    refused = post(shared, "ops_work", "site", project="site", action="create",
                   participation_id=seat(shared, ATLAS).id, goal="Vega")
    assert refused.status_code == 403 and refused.json()["code"] == "no_membership"
    denied = acting(shared, ATLAS, "ops_work", "own", project="site", action="create",
                    participation_id=seat(shared, ATLAS).id, goal="Vega")
    assert denied.status_code == 403
    rows = post(shared, "ops_read", "site", project="site").json()["objects"]
    assert ATLAS not in json.dumps(rows)
    # Atlas works in the other project, so nobody has to be found for the seat.
    assert not [row for row in rows if row.get("vacant_seats")]
    assert post(shared, "ops_work", "nova", project="site", action="create",
                participation_id=seat(shared, NOVA).id, goal="Vega").is_success


def test_every_project_must_give_the_right(shared):
    """A grant in the current project is sufficient for operations in that project."""
    team, = shared.records(c.Team)
    grant(shared, "app")
    edge, = shared.records(c.Connection)
    assert acting(shared, NOVA, "ops_graph", "rename", team_id=team.id, expected_version=team.version,
                  changes=[{"op": "rename", "hub_id": edge.to_hub, "name": "Astra"}])["team_id"] == team.id
    team, = shared.records(c.Team)
    assert acting(shared, NOVA, "ops_graph", "open", team_id=team.id, expected_version=team.version,
                  changes=[{"op": "inbound", "hub_id": edge.to_hub, "type_id": edge.type_id, "allow": True}])["team_id"] == team.id
    team, = shared.records(c.Team)
    assert acting(shared, NOVA, "ops_team", "pause", action="pause",
                  team_id=team.id, expected_version=team.version)["status"] == "paused"
    team, = shared.records(c.Team)
    assert acting(shared, NOVA, "ops_team", "resume", action="resume",
                  team_id=team.id, expected_version=team.version)["status"] == "active"
    # Acting directly in the other project still requires a grant in that project.
    denied = acting(shared, NOVA, "ops_team", "in-site", project="site", action="pause",
                    team_id=team.id, expected_version=shared.records(c.Team)[0].version)
    assert denied.status_code == 403


def test_adding_needs_the_right_in_the_new_project(shared):
    assert shared.edit("back", {"op": "remove_project", "project": "site"}).is_success
    team, = shared.records(c.Team)
    grant(shared, "app")
    body = dict(team_id=team.id, expected_version=team.version, changes=[{"op": "add_project", "project": "site"}])
    assert acting(shared, NOVA, "ops_graph", "without", **body).status_code == 403
    grant(shared, "site")
    assert acting(shared, NOVA, "ops_graph", "with", **body)["team_id"] == team.id
    assert shared.records(c.Team)[0].projects == ["app", "site"]


def test_a_project_with_open_work_stays(shared):
    job = post(shared, "ops_work", "nova", project="site", action="create",
               participation_id=seat(shared, NOVA).id, goal="Vega").json()
    leave = {"op": "remove_project", "project": "site"}
    kept = shared.edit("busy", leave)
    assert kept.status_code == 409 and kept.json()["reason_args"] == {"count": "1", "project": "site"}
    assert post(shared, "ops_work", "cancel", project="site", action="cancel", assignment=job["assignment"],
                expected_version=job["version"], reason="Sol").is_success
    assert shared.edit("free", leave).is_success
    assert shared.edit("last", {"op": "remove_project", "project": "app"}).json()["reason_code"] == "team_keeps_one_project"
    assert shared.edit("again", leave).json()["reason_code"] == "team_not_in_project"
    assert shared.edit("unknown", {"op": "add_project", "project": "Sirius"}).status_code == 404
    assert len([p for p in shared.records(c.Participation) if not p.left_at]) == 2


def test_a_successor_must_be_where_the_work_is(shared):
    post(shared, "ops_work", "nova", project="site", action="create", participation_id=seat(shared, NOVA).id, goal="Vega")
    old = seat(shared, NOVA)
    body = dict(participation_id=old.id, expected_version=old.version, to=ATLAS, transfer=False)
    refused = post(shared, "ops_replace", "outside", **body)
    assert refused.status_code == 403 and refused.json()["reason_code"] == "successor_outside_project"
    memberships.write(shared.view.data_root, ATLAS, "join", "site")
    done = post(shared, "ops_replace", "inside", **body)
    assert done.is_success and len(done.json()["assignments"]) == 1, done.text


def test_the_end_of_a_seat_is_told_once_where_its_agent_is(shared):
    post(shared, "ops_work", "app", action="create", participation_id=seat(shared, NOVA).id, goal="Vega", revision=REV)
    old = seat(shared, NOVA)
    move(shared, NOVA, "site")
    with Store.open(shared.view.data_root, "operator", shared.view, write=True) as store:
        store.edit(old, "replaced", left_at=c.timestamp())
    with Store.open(shared.view.data_root, "operator", shared.view) as store:
        told = [(scope, agent) for _, scope, agent, text, _ in lifecycle.notices(store, None) if "participation ended" in text]
        assert told == [("site", NOVA)]
        assert not [row for row in lifecycle.notices(store, "app") if "participation ended" in row[3]]


def test_a_coordinator_in_one_project_is_not_missing_in_the_other(shared):
    done = shared.edit("lead", {"op": "hub", "key": "lead", "name": "Astra", "purpose": "coordinate",
                                "manager_id": seat(shared, NOVA).hub_id},
                       {"op": "join", "hub_id": "lead", "to": ATLAS})
    assert done.is_success, done.text
    with Store.open(shared.view.data_root, "operator", shared.view) as store:
        assert not [row for row in lifecycle.notices(store, None) if row[0].startswith("ao:vacant")]
    move(shared, ATLAS, "desk")
    with Store.open(shared.view.data_root, "operator", shared.view) as store:
        assert {row[1] for row in lifecycle.notices(store, None) if row[0].startswith("ao:vacant")} == {"app", "site"}
