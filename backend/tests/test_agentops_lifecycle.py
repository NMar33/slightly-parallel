"""Team transitions preserve the neighboring project, chat and assignment histories."""
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from backend import msgledger
from backend.agentops import commands, delivery, snapshot
from backend.agentops import contract as c
from backend.agentops.store import Store
from tests.test_agentops_commands import page  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, call, prepare, setup_team


def change(view, action, preview=False):
    with Store.open(view.data_root, ATLAS, view) as store:
        team = store.all(c.Team)[0]
    return call(view, "ops_team", action + str(team.version), action=action, team_id=team.id,
                expected_version=team.version, preview=preview)


def test_pause_resume(world):  # noqa: F811
    from types import SimpleNamespace
    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    world.agents = lambda: [{"agent_id": agent, "project": "app"} for agent in (ATLAS, NOVA)]
    ids, seat = setup_team(world)
    job = prepare(world, ids, seat, "Atlas")
    call(world, "ops_work", "checks", ATLAS, action="revise", assignment=job["assignment"],
         expected_version=1, required_hubs=[ids["Sol"]])
    review = call(world, "ops_request", "review", ATLAS, **(job | {"expected_version": 2}))
    fields = dict(request=review["request"], attempt=review["attempt"], round=1, revision=REV)
    key = delivery.PREFIX + review["attempt"]
    assert change(world, "archive", preview=True)["requests"] == [review["request"]]
    change(world, "pause")
    assert not delivery.allowed(world.data_root, key, NOVA)
    assert not delivery.cancelled(world.data_root, key, NOVA)
    with pytest.raises(HTTPException):
        call(world, "ops_result", "accept", NOVA, action="accept", **fields)
    with pytest.raises(HTTPException):
        call(world, "ops_work", "new", action="create", participation_id=seat, goal="Nova")
    change(world, "resume")
    # The assignment and the review request, each told once.
    assert [r["to_agent"] for r in msgledger.read_rows(world.data_root)] == [ATLAS, NOVA]
    call(world, "ops_result", "accept", NOVA, action="accept", **fields)
    change(world, "pause")
    call(world, "ops_result", "start", NOVA, action="start", **fields)
    call(world, "ops_result", "finish", NOVA, action="result", outcome="pass", evidence="Sol", **fields)
    assert any(r.get("ready") is True for r in snapshot.read(world, "app").objects)
    change(world, "resume")
    call(world, "ops_work", "revise", ATLAS, action="revise", assignment=job["assignment"],
         expected_version=2, revision=REV | {"sha": "b" * 40})
    assert any(r.get("ready") is False for r in snapshot.read(world, "app").objects)
    change(world, "archive")
    with pytest.raises(HTTPException):
        change(world, "resume")
    with Store.open(world.data_root, ATLAS, world) as store:
        assert not store.get(c.Connection, ids["edge"]).enabled
        assert store.get(c.Work, job["work"]).status == "open"


def test_replace_writer(world):  # noqa: F811
    from types import SimpleNamespace
    from unittest.mock import patch
    from backend.agentops import commands, replacement
    from tests import agentops_registry

    ids, seat = setup_team(world)
    job = prepare(world, ids, seat, "Atlas")
    call(world, "ops_config", "config", settings={"registry": True})
    with Store.open(world.data_root, "operator", world, write=True) as store:
        place = store.add(c.Workspace, "place", project="app", directory="Vega", writer_id=ATLAS)
        store.edit(store.get(c.Participation, seat), "place", workspace_id=place.id)
    body = dict(project="app", participation_id=seat, expected_version=2, workspace_version=1,
                to=NOVA, request_id="move", brief="Nova")
    with patch.object(replacement, "registry_api", return_value=agentops_registry):
        preview = commands.run(world, "operator", "ops_replace", body | {"preview": True})
        assert preview["workspace"]["writer"] == ATLAS
        with pytest.raises(HTTPException):
            commands.run(world, "operator", "ops_replace", body)
        with Store.open(world.data_root, ATLAS, world) as store:
            assert store.get(c.Workspace, place.id).writer_id == ATLAS
            assert not store.get(c.Participation, seat).left_at
        moved = commands.run(world, "operator", "ops_replace", body, hub=SimpleNamespace(stopped_session="Atlas"))
        assert commands.run(world, "operator", "ops_replace", body) == moved
    with Store.open(world.data_root, NOVA, world) as store:
        assert store.get(c.Workspace, place.id, 2).writer_id is None
        assert store.get(c.Workspace, place.id).writer_id == NOVA
        assert store.get(c.Assignment, job["assignment"]).status == "cancelled"
        new = store.get(c.Assignment, moved["assignments"][0])
        assert new.status == "sent" and not new.go_at
    notices = msgledger.read_rows(world.data_root)
    assert notices[0]["text"].startswith("Atlas\n\nAssignment " + job["assignment"])
    assert sorted(r["to_agent"] for r in notices[1:]) == sorted([ATLAS, NOVA, NOVA])
    key = delivery.PREFIX + "handover:" + new.id
    assert delivery.allowed(world.data_root, key, NOVA)
    change(world, "pause")
    assert not delivery.allowed(world.data_root, key, NOVA)
    assert not delivery.cancelled(world.data_root, key, NOVA)
    change(world, "resume")
    assert delivery.allowed(world.data_root, key, NOVA)
    call(world, "ops_work", "accept", NOVA, action="accept", assignment=new.id, expected_version=1)
    assert delivery.cancelled(world.data_root, key, NOVA)
    with pytest.raises(HTTPException):
        call(world, "ops_work", "start", NOVA, action="start", assignment=new.id, expected_version=2)
    call(world, "ops_work", "go", action="go", assignment=new.id, expected_version=2)
    call(world, "ops_work", "start", NOVA, action="start", assignment=new.id, expected_version=3)


def test_helper_batch(world):  # noqa: F811
    from backend.agentops import observations

    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    names = ["Vega", "Nova", "Sirius", "Astra", "Sol"]
    world.agents = lambda: [dict(project="app", helper=True, helper_of=ATLAS, session_ref=name)
                            for name in names]
    batch = {"unread": [{"project": "app"}]}
    observations.attach(world, ATLAS, batch)
    assert batch["agentops"] == [{"project": "app", "observed": 5, "work": "unknown"}]
    replay = {"unread": [{"project": "app"}]}
    observations.attach(world, ATLAS, replay)
    assert "agentops" not in replay
    result = call(world, "ops_intent", "declare", ATLAS, work=data["work"], purpose="delta", role="critic", round=2)
    assert list(result) == ["intent_id"]
    call(world, "ops_intent", "confirm", ATLAS, work=data["work"], **result, external_id="Vega")
    with Store.open(world.data_root, ATLAS, world) as store:
        assert len(store.all(c.Intent)) == 1 and store.all(c.Intent)[0].round == 2
        assert [o.intent_id for o in store.all(c.Observation) if o.source == "cli" and o.intent_id] == [result["intent_id"]]
        assert not store.all(c.Request)
    assert [r["to_agent"] for r in msgledger.read_rows(world.data_root)] == [ATLAS]


def test_replace_coordinator(world):  # noqa: F811
    from backend.agentops import access

    ids, _ = setup_team(world)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        team = store.all(c.Team)[0]
        lead = store.add(c.Hub, "lead", name="Astra", team_id=team.id, purpose="coordinate")
        old = store.add(c.Participation, "lead", hub_id=lead.id, agent_id=ATLAS, joined_at=c.timestamp(),
                        session_ref="Atlas")
        store.edit(store.get(c.Hub, ids["Vega"]), "reports", manager_id=lead.id)
        sub = store.add(c.Subscription, "subscribe", recipient=c.Address(kind="hub", id=lead.id),
                        scope=c.Scope(projects=["app"], team_ids=[team.id]), events=["completed"])
    rights = dict(scope={"projects": ["app"], "team_ids": [team.id]}, actions=["hard", "spawn"])
    issued = call(world, "ops_access", "initial", to=ATLAS, grant=rights | {"participation_id": old.id})
    independent = call(world, "ops_access", "separate", to=ATLAS, grant=rights | {"actions": ["graph"]})
    move = dict(participation_id=old.id, to=NOVA, expected_version=1, grant=rights, role_id="coordinator")
    assert call(world, "ops_replace", "move", preview=True, **move)["ended"] == [issued["grant_id"]]
    saved = call(world, "ops_replace", "move", **move)
    with Store.open(world.data_root, NOVA, world) as store:
        assert store.get(c.Hub, ids["Vega"]).manager_id == lead.id
        assert store.get(c.Subscription, sub.id) == sub
        assert store.get(c.Grant, saved["grant_id"]).participation_id == saved["participation_id"]
        assert access.require(store, "app", "hard", team_id=team.id)
    with Store.open(world.data_root, ATLAS, world) as store:
        assert access.require(store, "app", "graph", team_id=team.id).id == independent["grant_id"]
        with pytest.raises(HTTPException):
            access.require(store, "app", "spawn", team_id=team.id)


def test_archive_peer(world):  # noqa: F811
    ids, seat = setup_team(world)
    job = prepare(world, ids, seat, "Atlas")
    review = call(world, "ops_request", "review", ATLAS, **job)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        peer = store.add(c.Team, "peer", projects=["app"], name="Sirius")
        store.edit(store.get(c.Hub, ids["Sol"]), "peer", team_id=peer.id)
    call(world, "ops_team", "stop", action="archive", team_id=peer.id, expected_version=1)
    key = f"ao:archive:{review['request']}:{ids['Vega']}"
    assert msgledger.find_return(world.data_root, key)["to_agent"] == ATLAS
    with Store.open(world.data_root, ATLAS, world) as store:
        assert store.get(c.Team, store.get(c.Hub, ids["Vega"]).team_id).status == "active"
        assert not store.get(c.Connection, ids["edge"]).enabled
        assert store.get(c.Request, review["request"]).reason == "Team archived"
        assert store.get(c.Work, job["work"]).status == "open"


def test_transfer_right(world):  # noqa: F811
    ids, seat = setup_team(world)
    prepare(world, ids, seat, "Atlas")
    with Store.open(world.data_root, "operator", world, write=True) as store:
        place = store.add(c.Workspace, "place", project="app", directory="Vega", writer_id=ATLAS)
        store.edit(store.get(c.Participation, seat), "place", workspace_id=place.id)
    body = dict(participation_id=seat, expected_version=2, to=NOVA, brief="Nova")
    call(world, "ops_access", "graph", to=ATLAS, grant={"scope": {"projects": ["app"]}, "actions": ["graph"]})
    with pytest.raises(HTTPException) as error:
        call(world, "ops_replace", "deny", ATLAS, preview=True, **body)
    assert error.value.status_code == 403
    assert call(world, "ops_replace", "move", preview=True, **body)["separate_copy"]
    with pytest.raises(HTTPException) as error:
        call(world, "ops_replace", "move", **body)
    assert error.value.status_code == 409 and error.value.detail["separate_copy"]
    saved = call(world, "ops_replace", "move", transfer=False, **body)
    assert saved["resource_notice_code"] == "resources_stay_registry_off" and not saved["workspace"]
    with Store.open(world.data_root, ATLAS, world) as store:
        assert store.get(c.Workspace, place.id).writer_id == ATLAS
    with pytest.raises(HTTPException) as error:
        call(world, "ops_work", "go", action="go", assignment=saved["assignments"][0], expected_version=1)
    assert error.value.status_code == 409


def test_vacant_coordinator(world):  # noqa: F811
    from types import SimpleNamespace

    ids, _ = setup_team(world)
    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    world.agents = lambda: [{"agent_id": ATLAS, "project": "app"}]
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(store.get(c.Hub, ids["Vega"]), "lead", purpose="coordinate")
        store.edit(store.get(c.Hub, ids["Sol"]), "lead", purpose="coordinate", manager_id=ids["Vega"])
        missing = next(p for p in store.all(c.Participation) if p.agent_id == NOVA)
        store.edit(missing, "lost", session_ref="Sirius")
    delivery.flush(world, "app")
    delivery.flush(world, "app")
    notice, = msgledger.read_rows(world.data_root)
    assert notice["to_agent"] == ATLAS and ids["Sol"] in notice["text"] and NOVA not in notice["text"]
    view = snapshot.read(world, "app")
    assert missing.id in view.actions[ids["Sol"]].blocked["open_terminal"].next_step
    assert NOVA not in view.model_dump_json()
    hub = next(row for row in view.objects if row.get("id") == ids["Sol"])
    assert hub["vacant_seats"] == [{"id": missing.id, "version": missing.version + 1}]
    for session in ("Nova", "Sirius"):
        with Store.open(world.data_root, "operator", world, write=True) as store:
            store.edit(store.get(c.Participation, missing.id), "session", session_ref=session)
        delivery.flush(world, "app")
        delivery.flush(world, "app")
    assert len(msgledger.read_rows(world.data_root)) == 2


def test_transfer_role_scope(world):  # noqa: F811
    ids, seat = setup_team(world)
    prepare(world, ids, seat, "Atlas")
    call(world, "ops_access", "graph", to=ATLAS, role_id="worker",
         grant={"scope": {"projects": ["app"]}, "actions": ["graph"]})
    call(world, "ops_access", "role", to=NOVA, role_id="coordinator")
    call(world, "ops_access", "scope", to=ATLAS,
         grant={"scope": {"projects": ["app"], "role_ids": ["worker"]}, "actions": ["transfer"]})
    with pytest.raises(HTTPException) as error:
        call(world, "ops_replace", "deny", ATLAS, preview=True, participation_id=seat,
             expected_version=1, to=NOVA, brief="Nova")
    assert error.value.status_code == 403


def test_team_power(world):  # noqa: F811
    setup_team(world)
    with Store.open(world.data_root, "operator", world) as store:
        team = store.all(c.Team)[0]
    scope = {"projects": ["app"], "team_ids": [team.id]}
    call(world, "ops_access", "limited", to=ATLAS,
         grant={"scope": scope | {"role_ids": ["worker"]}, "actions": ["graph"]})
    data = dict(team_id=team.id, expected_version=team.version)
    for action in ("pause", "archive"):
        with pytest.raises(HTTPException) as error:
            call(world, "ops_team", action, ATLAS, action=action, **data)
        assert error.value.status_code == 403
    grant = call(world, "ops_access", "full", to=ATLAS, grant={"scope": scope, "actions": ["graph"]})
    preview = call(world, "ops_team", "pause", ATLAS, action="pause", preview=True, **data)
    assert preview["grant_id"] == grant["grant_id"] and preview["issuer"] == "operator"
    assert preview["request_count"] == 0
    call(world, "ops_access", "change", to=NOVA, grant={"scope": scope, "actions": ["graph"]})
    with pytest.raises(HTTPException) as error:
        call(world, "ops_team", "pause", ATLAS, action="pause", expected_cursor=preview["cursor"], **data)
    assert error.value.status_code == 409
    assert error.value.detail["fields"] == ["cursor"]
    call(world, "ops_team", "pause", ATLAS, action="pause", **data)


def test_manager_power(world):  # noqa: F811
    import json

    sirius = "ag-00000005"
    folder = world.data_root / "projects" / "app" / "chats" / sirius
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({
        "agent_id": sirius, "project": "app", "session_ref": "Sirius", "name": "Sirius", "tool": "codex"}))
    ids, _ = setup_team(world)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        team = store.all(c.Team)[0]
        lead = store.add(c.Hub, "lead", name="Astra", team_id=team.id, purpose="coordinate", manager_id=ids["Vega"])
        boss = store.add(c.Participation, "lead", hub_id=lead.id, agent_id=NOVA, joined_at=c.timestamp(),
                         session_ref="Nova")
    scope = {"projects": ["app"], "team_ids": [team.id]}
    graph = {"scope": scope, "actions": ["graph"]}
    root = call(world, "ops_access", "root", to=NOVA, grant={
        "scope": scope, "actions": ["graph", "delegate"], "delegable": ["graph"], "participation_id": boss.id})
    call(world, "ops_access", "sub", NOVA, to=ATLAS, grant=graph | {"parent_id": root["grant_id"]})
    data = dict(participation_id=boss.id, expected_version=1, role_id="coordinator")
    with pytest.raises(HTTPException) as error:
        call(world, "ops_replace", "oust", ATLAS, to=sirius, **data)
    assert error.value.status_code == 403
    call(world, "ops_access", "direct", to=ATLAS, grant=graph)
    with pytest.raises(HTTPException):
        call(world, "ops_replace", "self", ATLAS, to=ATLAS, **data)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(lead, "peer", manager_id=None)
    with pytest.raises(HTTPException):
        call(world, "ops_replace", "peer", ATLAS, to=sirius, **data)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(store.get(c.Hub, lead.id), "manager", manager_id=ids["Vega"])
    assert call(world, "ops_replace", "approved", ATLAS, to=sirius, **data)["to"] == sirius


def test_freeze(world):  # noqa: F811
    import json
    import sys
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import patch

    ids, seat = setup_team(world)
    prepare(world, ids, seat, "Atlas")
    body = dict(participation_id=seat, expected_version=1, to=NOVA)
    preview = call(world, "ops_replace", "move", preview=True, **body)
    assert preview["separate_copy"] and preview["next_step"]
    with pytest.raises(HTTPException) as error:
        call(world, "ops_replace", "move", **body)
    assert error.value.status_code == 409
    path = world.data_root / "projects" / "app" / "chats" / ATLAS / "meta.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"terminal": "Astra"}))
    events = []

    @contextmanager
    def freeze(hub, sid, project, *, root):
        from backend import termlib
        events.append((sid, project))
        try:
            yield termlib.operator_revision(root, sid)
        finally:
            events.append("released")

    with patch.dict(sys.modules, {"backend.agentops.mirrors": None}):
        with pytest.raises(HTTPException) as error:
            call(world, "ops_replace", "move", transfer=False, **body)
        assert error.value.status_code == 409
    with patch.dict(sys.modules, {"backend.agentops.mirrors": SimpleNamespace(freeze=freeze)}):
        with pytest.raises(HTTPException):
            call(world, "ops_replace", "move", ATLAS, transfer=False, **body)
        assert not events
        from backend import termlib
        from backend.agentops import replacement

        original = replacement.obligations

        def interrupt(*args):
            result = original(*args)
            with termlib.operator_intent(world.data_root, "Astra"):
                pass
            return result

        with patch.object(replacement, "obligations", side_effect=interrupt):
            with pytest.raises(HTTPException) as conflict:
                call(world, "ops_replace", "move", transfer=False, **body)
        assert conflict.value.status_code == 409
        with Store.open(world.data_root, "operator", world) as store:
            assert not store._uncertain
            fact, = (o for o in store.all(c.Observation) if o.fact != "notice_recorded")
            assert (fact.source, fact.external_id, fact.fact) == ("cli", seat, "operator_input")
            assert store.get(c.Participation, seat).left_at is None
            assert len(store.all(c.Assignment)) == 1
        assert [r["to_agent"] for r in msgledger.read_rows(world.data_root)] == [ATLAS]
        saved = call(world, "ops_replace", "move", transfer=False, **body)
        assert call(world, "ops_replace", "move", transfer=False, **body) == saved
    assert "input_terminal" not in saved
    assert events == [("Astra", "app"), "released"] * 2
    with pytest.raises(HTTPException):
        call(world, "ops_work", "go", action="go", assignment=saved["assignments"][0], expected_version=1)


def test_mcp_surrender(page, world, monkeypatch):  # noqa: F811
    from backend import agent_roles, app_settings, mcp
    from tests.test_codex_identity import _Api

    ids, seat = setup_team(world)
    job = call(world, "ops_work", "create", action="create", goal="Atlas", participation_id=seat)
    call(world, "ops_work", "accept", ATLAS, action="accept", assignment=job["assignment"], expected_version=1)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        place = store.add(c.Workspace, "place", project="app", directory="Vega", writer_id=ATLAS, owned=["Sol"])
        store.edit(store.get(c.Participation, seat), "place", workspace_id=place.id)
    translator = mcp.Translator(_Api(page), cwd=str(world.data_root))
    monkeypatch.setattr(translator, "_ask_identity", lambda: {
        "agent_id": ATLAS, "project": "app", "session_id": "Atlas", "identity_source": "thread", "registry": True})
    args = {"action": "stop_writer", "participation_id": seat, "expected_version": 1, "request_id": "stop"}
    with pytest.raises(mcp.ApiError):
        translator.call("ops_resource", args)

    call(world, "ops_config", "enable", settings={"registry": True})
    app_settings.save(world.data_root, {agent_roles.SETTING: False})
    translator.schema = page.get("/api/schema").json()
    names = {t["name"] for t in translator._tool_definitions()}
    assert {"ops_read", "ops_resource"} <= names and "ops_graph" not in names
    own, = translator.call("ops_read", {})["objects"]
    assert own == {"type": "Workspace", "id": place.id, "version": 1, "participation_id": seat, "writer_id": ATLAS}
    preview = translator.call("ops_resource", args | {"preview": True})
    assert preview["preview"]
    args["expected_cursor"] = preview["cursor"]
    with Store.open(world.data_root, ATLAS, world) as store:
        assert store.get(c.Workspace, place.id) == place
    saved = translator.call("ops_resource", args)
    assert saved["version"] == 2 and translator.call("ops_resource", args) == saved
    app_settings.save(world.data_root, {agent_roles.SETTING: True})
    blocks = translator.call("ops_read", {})["actions"][job["assignment"]]["blocked"]
    for action, actor in (("go", "operator"), ("start", ATLAS)):
        with pytest.raises(HTTPException) as error:
            call(world, "ops_work", action, actor, action=action, assignment=job["assignment"], expected_version=2)
        assert error.value.status_code == 409
        assert blocks[action]["code"] == error.value.detail["code"] == c.ErrorCode.OCCUPIED


def test_notice_fold(world):  # noqa: F811
    from unittest.mock import patch

    from backend import agent_roles, app_settings, messagedb
    from backend.agentops import lifecycle
    from backend.agentops.journal import Fold, encode

    ids, seat = setup_team(world)
    with Store.open(world.data_root, "operator", world) as store:
        first = store.get(c.Participation, seat)
        hub = store.get(c.Hub, ids["Vega"])
        team = store.get(c.Team, hub.team_id)

    def count(done, pending):
        state = Fold()
        events = []

        def emit(record, reason):
            events.append((f"event{len(events)}", type(record).__name__, record.model_dump(mode="json"), reason))

        emit(team.model_copy(update={"version": 1}), "team")
        emit(hub.model_copy(update={"version": 1}), "hub")
        emit(first, "joined")
        old = first
        for i in range(done + pending):
            new = first.model_copy(update={"id": f"seat{i}", "agent_id": NOVA if i % 2 == 0 else ATLAS,
                                           "session_ref": "Nova" if i % 2 == 0 else "Atlas"})
            emit(new, "replacement")
            emit(old.model_copy(update={"version": 2, "left_at": first.joined_at}), "replaced")
            if i < done:
                for key in (f"ao:seat:{old.id}:2", f"ao:seat:{new.id}:1"):
                    emit(c.Observation(id=f"obs{len(events)}", source="timer", fact="notice_recorded",
                                       notification_key=key, at=c.timestamp()), "notice recorded")
            old = new
        state.apply(("operator", c.timestamp(), "", "", "", "", encode(events), "seed"))
        assert len(state.seat_notices) == pending * 2
        current = Store(state, "operator", world)
        with patch.object(messagedb, "connection", wraps=messagedb.connection) as db, \
                patch.object(current, "get", wraps=current.get) as get:
            assert len(list(lifecycle.notices(current, "app"))) == pending * 2
            assert db.call_count == 0
            return get.call_count

    assert count(200, 1) == count(0, 1)
    assert count(200, 0) == 0
    app_settings.save(world.data_root, {agent_roles.SETTING: False})
    with patch.object(lifecycle, "notices") as notices:
        delivery.retry(world)
        notices.assert_not_called()


def test_shared_directory(world):  # noqa: F811
    from types import SimpleNamespace
    from unittest.mock import patch

    from backend.agentops import lifecycle

    ids, seat = setup_team(world)
    prepare(world, ids, seat, "Atlas")
    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    world.agents = lambda: [{"agent_id": agent, "project": "app"} for agent in (ATLAS, NOVA)]
    with Store.open(world.data_root, "operator", world, write=True) as store:
        place = store.add(c.Workspace, "shared", project="app", directory="Vega")
        store.edit(store.get(c.Participation, seat), "ready", workspace_id=place.id)
    body = dict(participation_id=seat, expected_version=2, to=NOVA)
    preview = call(world, "ops_replace", "move", preview=True, **body)
    assert preview["resource_notice_code"] == "previous_participant_can_write"
    assert preview["session_stopped"] is None and preview["stop_reason_code"] == "stop_unconfirmed"
    assert not preview["separate_copy"]
    block = snapshot.read(world, "app").actions[seat].blocked["transfer"]
    with pytest.raises(HTTPException) as exc:
        call(world, "ops_replace", "move", transfer=True, **body)
    assert exc.value.detail == {"reason": block.reason, "code": block.code}
    with Store.open(world.data_root, "operator", world) as store:
        assert store.cursor == preview["cursor"]
    with patch.object(lifecycle, "record", side_effect=OSError("lost")):
        with pytest.raises(HTTPException) as failed:
            call(world, "ops_replace", "move", **body)
        assert failed.value.status_code == 503
    saved = call(world, "ops_replace", "move", **body)
    delivery.retry(world)
    with Store.open(world.data_root, "operator", world) as store:
        assert not store._state.seat_notices and not store._state.work_notices
        assert store.get(c.Workspace, place.id) == place
        assert store.get(c.Participation, saved["participation_id"]).workspace_id == place.id
        assert len(store.all(c.Assignment)) == 2
    assert len(msgledger.read_rows(world.data_root)) == 4


def test_notice_retry_identity(world):  # noqa: F811
    from unittest.mock import patch
    from backend.agentops import lifecycle

    root = world.data_root
    setup_team(world)
    for index, (scope, target, text) in enumerate([
        ("app", ATLAS, "Sol"), ("app", NOVA, "Sol"), ("Vega", ATLAS, "Sol"), ("app", ATLAS, "Astra")
    ]):
        key = f"ao:seat:Vega:{index}"
        with pytest.raises(RuntimeError):
            with Store.open(root, "operator", world, write=True) as store:
                lifecycle.record(store, "app", ATLAS, "Sol", key)
                raise RuntimeError("lost acknowledgement")
        before = msgledger.read_rows(root)
        assert len(before) == index + 1
        with patch.object(msgledger, "find_return", wraps=msgledger.find_return) as lookup:
            with Store.open(root, "operator", world, write=True) as store:
                result = lifecycle.record(store, scope, target, text, key)
            assert lookup.call_count == 0
        assert msgledger.read_rows(root) == before
        with Store.open(root, "operator", world) as store:
            entry, = [o for o in store.all(c.Observation) if o.notification_key == key]
            assert entry.fact == ("notice_conflict" if index else "notice_recorded")
            assert key in store._state.notified
            if index:
                assert result == c.ErrorCode.REQUEST_CONFLICT
                assert store.events()[-1].reason == result.value
                assert text not in entry.model_dump_json()
            else:
                assert result is None


def test_retired_notice_needs_project(world):  # noqa: F811
    from unittest.mock import patch
    from backend.agentops import lifecycle

    setup_team(world)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        with patch.object(msgledger, "record", return_value=({"project": ""}, True)):
            assert lifecycle.record(store, "app", NOVA, "Vega", "ao:seat:Sol:1") == c.ErrorCode.RECONCILIATION_REQUIRED
        assert lifecycle.record(store, "app", NOVA, "Sol", "ao:seat:Sol:2") is None
    assert len(msgledger.read_rows(world.data_root)) == 1


def test_replacement_snapshot(world, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    from backend.agentops import access, commands
    from backend.agentops.journal import journal

    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    world.agents = lambda: [{"agent_id": agent, "project": "app"} for agent in (ATLAS, NOVA)]
    ids, old = setup_team(world)

    def atlas():
        return next(a for a in snapshot.read(world, "app").agents if a.agent_id == ATLAS)

    assert atlas().active_member and atlas().replacement is None
    move = dict(participation_id=old, expected_version=1, to=NOVA)
    call(world, "ops_replace", "move", preview=True, **move)
    assert atlas().replacement is None
    call(world, "ops_replace", "move", **move)
    journal.cache_clear()
    prior = atlas()
    assert not prior.active_member and prior.replacement.successor_id == NOVA
    assert prior.replacement.successor_name is None and prior.replacement.at
    with monkeypatch.context() as patch:
        member = access.member
        patch.setattr(access, "member", lambda v, a, p: {"agent_name": "Nova"} if a == NOVA else member(v, a, p))
        with Store.open(world.data_root, "operator", world) as store:
            assert store.replacement(ATLAS, "Atlas", "app").successor_name == "Nova"
        with Store.open(world.data_root, ATLAS, world) as store:
            assert store.replacement(ATLAS, "Atlas", "app").successor_name is None
    with monkeypatch.context() as patch:
        patch.setattr(access, "visible_agent", lambda *args: None)
        own = commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})
        row, = own["agents"]
        assert row["replacement"]["successor_id"] is row["replacement"]["successor_name"] is None
        assert atlas().replacement.successor_id == NOVA
    with Store.open(world.data_root, "operator", world, write=True) as store:
        assert store.replacement(ATLAS, "Vega", "app") is None
        assert store.replacement(ATLAS, "Atlas", "site") is None
        store.add(c.Participation, "join", agent_id=ATLAS, hub_id=ids["Sol"], session_ref="Atlas",
                  joined_at=c.timestamp())
    journal.cache_clear()
    assert atlas().active_member and atlas().replacement is None
    change(world, "pause")
    assert atlas().active_member
    change(world, "archive")
    assert not atlas().active_member


@pytest.mark.parametrize(("writer", "repository"), [(True, None), (False, None), (False, "/app")])
def test_replace_in_existing_folder(world, writer, repository):  # noqa: F811
    """The folder keeps its owner. A reader hands over its use, a writer also the right to write."""
    from backend.agentops import commands

    ids, seat = setup_team(world)
    job = prepare(world, ids, seat, "Atlas")
    call(world, "ops_config", "config", settings={"registry": True})
    folder, owner, bystander = "/trees/Vega", "operator", "ag-00000009"
    with Store.open(world.data_root, "operator", world, write=True) as store:
        resource = store.add(c.Resource, "register", project="app", kind="directory", address=folder, creator=owner,
                             owner=owner, purpose="Search", created_at=c.timestamp(), status="active")
        place = store.add(c.Workspace, "existing", project="app", workspace_type="existing", directory=folder,
                          shared=[resource.id], repository=repository, writer_id=ATLAS if writer else None)
        store.edit(store.get(c.Participation, seat), "ready", workspace_id=place.id)
        store.add(c.Use, "ready", resource_id=resource.id, workspace_id=place.id, agent_id=ATLAS)
        other = store.add(c.Use, "ready", resource_id=resource.id, agent_id=bystander)

    def shown():
        rows = commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})["objects"]
        return any(r["type"] == "Workspace" and r["id"] == place.id and r.get("participation_id") == seat for r in rows)

    assert shown() == writer
    body = dict(participation_id=seat, expected_version=2, workspace_version=1, to=NOVA, brief="Continue")
    preview = call(world, "ops_replace", "move", preview=True, **body)
    assert preview["stop_required"] == writer and preview["workspace"]["shared"] == [resource.id]
    if writer:
        with pytest.raises(HTTPException) as unconfirmed:
            call(world, "ops_replace", "early", **body)
        assert unconfirmed.value.status_code == 409
        stopped = call(world, "ops_resource", "stop", ATLAS, action="stop_writer", participation_id=seat,
                       expected_version=1)
        assert shown()
        body["workspace_version"] = stopped["version"]
    moved = call(world, "ops_replace", "move", **body)
    with Store.open(world.data_root, "operator", world) as store:
        saved = store.get(c.Workspace, place.id)
        assert saved.writer_id == (NOVA if writer else None) and saved.shared == [resource.id]
        assert store.get(c.Participation, moved["participation_id"]).workspace_id == place.id
        assert store.get(c.Resource, resource.id) == resource
        using = {u.agent_id for u in store.all(c.Use) if u.resource_id == resource.id and not u.ended_at}
        assert using == {NOVA, bystander} and store.get(c.Use, other.id) == other
        assert store.get(c.Assignment, job["assignment"]).status == "cancelled"
    new, = moved["assignments"]
    call(world, "ops_work", "accept", NOVA, action="accept", assignment=new, expected_version=1)
    call(world, "ops_work", "go", action="go", assignment=new, expected_version=2)
    call(world, "ops_work", "start", NOVA, action="start", assignment=new, expected_version=3)


def test_enabling_the_mode_pauses_saved_teams(page, world):  # noqa: F811
    from backend import app_settings
    from backend.agent_roles import SETTING
    from tests import test_agentops_commands as api

    def switch(value):
        return page.post("/api/settings", json={"values": {SETTING: value}})

    def team():
        with Store.open(world.data_root, "operator", world) as store:
            return store.all(c.Team)[0]

    assert switch(True).is_success and not (world.data_root / "agentops").exists()
    setup_team(world)
    version = team().version
    assert switch(True).is_success and team().version == version
    assert switch(False).is_success and team().status == "active"
    with patch.object(app_settings, "save", side_effect=OSError("disk")):
        assert switch(True).status_code == 409
    # The failed switch left a paused team under a mode that is still off.
    assert team().status == "paused" and not app_settings.load(world.data_root)[SETTING]
    assert switch(True).is_success and team().version == version + 1
    (world.data_root / "projects/app/chats" / NOVA / "meta.json").unlink()
    body = dict(team_id=team().id, action="resume", expected_version=team().version)
    preview = api.post(page, "ops_team", "resume", preview=True, **body).json()
    with Store.open(world.data_root, "operator", world) as store:
        gone = [p.id for p in store.all(c.Participation) if p.agent_id == NOVA]
    assert preview["missing"] == gone
    assert api.post(page, "ops_team", "resume", **body).is_success and team().status == "active"
    call(world, "ops_team", "end", action="archive", team_id=team().id, expected_version=team().version)
    assert switch(False).is_success and switch(True).is_success and team().status == "archived"


def test_a_paused_team_keeps_its_structure_editable(world):  # noqa: F811
    from types import SimpleNamespace

    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    world.agents = lambda: [{"agent_id": agent, "project": "app"} for agent in (ATLAS, NOVA)]
    ids, seat = setup_team(world)
    job = prepare(world, ids, seat, "Atlas")
    with Store.open(world.data_root, "operator", world) as store:
        team, = store.all(c.Team)
        reviewer = next(p for p in store.all(c.Participation) if p.agent_id == NOVA)

    def edit(key, *changes):
        with Store.open(world.data_root, "operator", world) as store:
            version = store.get(c.Team, team.id).version
        return call(world, "ops_graph", key, team_id=team.id, expected_version=version, changes=list(changes))

    def intake(key, state):
        with Store.open(world.data_root, "operator", world) as store:
            version = store.get(c.Participation, reviewer.id).version
        edit(key, {"op": "availability", "participation_id": reviewer.id, "expected_version": version, "availability": state})

    def queued():
        row = next(r for r in snapshot.read(world, "app").objects if r["type"] == "Request")
        return row["status"], row["reason"], row.get("reason_code"), row["version"]

    intake("away", "exhausted")
    call(world, "ops_request", "review", ATLAS, **job)
    status, reason, code, version = queued()
    assert (status, reason, code) == ("queued", "No available participant", "no_available_participant")
    change(world, "pause")
    # The pause is the reason now, and saying so rewrites nothing.
    assert queued() == ("queued", "Team is paused", "team_paused", version)
    edit("back", {"op": "connect", "from_hub": ids["Sol"], "to_hub": ids["Vega"], "type_id": ids["rule"]})
    intake("ready", "available")
    assert queued()[:2] == ("queued", "Team is paused")
    change(world, "resume")
    assert queued()[0] == "assigned"
    change(world, "archive")
    with pytest.raises(HTTPException):
        edit("late", {"op": "connect", "from_hub": ids["Sol"], "to_hub": ids["Vega"], "type_id": ids["rule"]})


@pytest.mark.parametrize(("case", "known", "code"), [
    ("live", False, "previous_agent_still_running"), ("live_elsewhere", False, "previous_agent_still_running"),
    ("ended", True, None), ("shell", None, "stop_unconfirmed"), ("other_session", None, "stop_unconfirmed"),
    ("no_answer", None, "stop_unconfirmed")])
def test_the_preview_says_whether_the_previous_agent_still_runs(world, monkeypatch, case, known, code):  # noqa: F811
    from types import SimpleNamespace

    from backend import tablink, termlib
    from backend.agentops import replacement

    ids, seat = setup_team(world)
    prepare(world, ids, seat, "Atlas")
    with Store.open(world.data_root, "operator", world) as store:
        session = store.get(c.Participation, seat).session_ref
    meta = {"agent_id": ATLAS, "session_ref": "earlier" if case == "other_session" else session, "tool": "claude-code",
            "project": "app", "terminal": "t1"}
    saved = tablink.chat_meta
    for reader in (tablink, replacement.msgdeliver):
        monkeypatch.setattr(reader, "chat_meta", lambda root, agent: meta if agent == ATLAS else saved(root, agent))
    live = {"live": "t1", "live_elsewhere": "t2", "other_session": "t1"}.get(case)
    monkeypatch.setattr(termlib, "agent_links", lambda *_, **__: {
        sid: {"agent_id": ATLAS, "by": "mark"} for sid in ("t1", live or "t1")} | {"t3": {"agent_id": NOVA, "by": "mark"}})
    rows = [{"id": sid, "agent_id": ATLAS, "state": "working" if sid == live else "ended",
             "program": "claude" if sid == live else "bash"} for sid in ("t1", "t2")]
    rows.append({"id": "t3", "agent_id": NOVA, "state": "working", "program": "claude"})

    def listing(_root):
        if case == "no_answer":
            raise termlib.TmuxError("no answer")
        with Store.open(world.data_root, "operator", world, write=True, timeout_s=0):
            return rows  # The journal is free while terminals are read.

    hub = SimpleNamespace(listing=listing, confirmed_stopped=lambda *_, **__: case == "ended")
    before = (world.data_root / "agentops" / "commands.csv").read_bytes()
    body = {"project": "app", "participation_id": seat, "expected_version": 1, "to": NOVA, "transfer": False, "preview": True,
            "request_id": "look"}
    shown = commands.run(world, "operator", "ops_replace", body, hub=hub)
    assert (shown["session_stopped"], shown.get("stop_reason_code")) == (known, code)
    assert ("stop_reason" in shown) == (known is not True)
    assert (world.data_root / "agentops" / "commands.csv").read_bytes() == before
