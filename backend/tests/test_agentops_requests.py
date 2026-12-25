"""Synthetic hub requests exercise the same command boundary as the routes."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import HTTPException

from backend import app_settings
from backend.agent_roles import SETTING
from backend.agentops import commands, delivery
from backend.agentops import contract as c
from backend.agentops.store import Store
from tests.test_agentops_commands import page  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401

REV = {"kind": "code", "repository": "Atlas", "sha": "a" * 40}


def call(view, op, key, actor="operator", **body):
    if actor != "operator":
        body["session_id"] = {ATLAS: "Atlas", NOVA: "Nova"}[actor]
    return commands.run(view, actor, op, {"request_id": key, "project": "app", **body})


def setup_team(view):
    app_settings.save(view.data_root, {SETTING: True})
    changes = [
        {"op": "hub", "key": "Vega", "name": "Vega", "purpose": "work"},
        {"op": "hub", "key": "Sol", "name": "Sol", "purpose": "review"},
        {"op": "join", "hub_id": "Vega", "to": ATLAS},
        {"op": "join", "hub_id": "Sol", "to": NOVA},
        {"op": "connection_type", "key": "rule", "rules": {
            "purpose": "review", "sender_instruction": "Send revision", "receiver_instruction": "Read revision",
            "expected_result": "Findings", "trigger": "manual", "max_rounds": 2, "escalation_hub_id": "Vega"}},
        {"op": "connect", "key": "edge", "from_hub": "Vega", "to_hub": "Sol", "type_id": "rule"},
    ]
    preview = call(view, "ops_graph", "preview", name="Atlas", changes=changes, preview=True)
    assert preview["objects"][0]["receiver_instruction"] == "Read revision"
    graph = call(view, "ops_graph", "team", name="Atlas", changes=changes)
    with Store.open(view.data_root, "operator", view) as store:
        seats = {p.agent_id: p.id for p in store.all(c.Participation)}
    call(view, "ops_graph", "available", team_id=graph["team_id"], expected_version=1,
         changes=[{"op": "availability", "participation_id": seats[NOVA], "expected_version": 1,
                   "availability": "available"}])
    return graph["ids"], seats[ATLAS]


def prepare(view, ids, seat, key):
    job = call(view, "ops_work", key, action="create", participation_id=seat, goal=key, start="go", revision=REV)
    for version, action in enumerate(("accept", "start"), 1):
        call(view, "ops_work", action+key, ATLAS, action=action, assignment=job["assignment"], expected_version=version)
    return dict(work=job["work"], assignment=job["assignment"], expected_version=1, revision=REV,
                from_hub=ids["Vega"], to_hub=ids["Sol"], connection_id=ids["edge"])


def between_agents(view):
    """The review traffic. AgentOps itself tells a participant about the assignment."""
    from backend import msgledger

    return [r for r in msgledger.read_rows(view.data_root) if r["from_agent"] != "prog-agentops"]


def test_cancel_and_replace(world):  # noqa: F811
    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    first = call(world, "ops_request", "one", ATLAS, **data)
    assert first["executor"] == NOVA and first["round"] == 1
    assert call(world, "ops_request", "duplicate", ATLAS, **data) == first
    key = delivery.PREFIX + first["attempt"]
    assert delivery.allowed(world.data_root, key, NOVA)
    change = dict(action="replace", request=first["request"], expected_version=first["version"],
                  revision=REV | {"sha": "b" * 40})
    after = call(world, "ops_request", "replace", ATLAS, **change)
    assert call(world, "ops_request", "replace", ATLAS, **change) == after
    assert after["round"] == 1 and after["attempt"] != first["attempt"]
    assert not delivery.allowed(world.data_root, key, NOVA)
    late = call(world, "ops_result", "late", NOVA, request=first["request"], attempt=first["attempt"],
                action="result", evidence="Vega", round=1, revision=REV, outcome="pass")
    assert not late["credited"]
    with Store.open(world.data_root, ATLAS, world) as store:
        closed = store.get(c.Attempt, first["attempt"])
        assert closed.late_results == [{"outcome": "pass", "evidence": "Vega", "findings": []}]
        assert closed.outcome == "withdrawn" and not closed.evidence
        assert store.get(c.Request, after["request"]).status == "assigned"


def test_one_slot(world):  # noqa: F811
    ids, seat = setup_team(world)
    jobs = {key: prepare(world, ids, seat, key) for key in ("Atlas", "Vega")}
    gate = Barrier(2)

    def submit(key):
        gate.wait()
        return call(world, "ops_request", key, ATLAS, **jobs[key])

    with ThreadPoolExecutor(max_workers=2) as threads:
        first, next_up = sorted(threads.map(submit, jobs), key=lambda r: r["status"])
    assert first["status"] == "assigned" and next_up["status"] == "queued"
    call(world, "ops_request", "cancel", ATLAS, action="cancel", request=first["request"],
         expected_version=first["version"])
    with Store.open(world.data_root, NOVA, world) as store:
        assert store.get(c.Request, next_up["request"]).round == 1
        assert len([a for a in store.all(c.Attempt) if a.status == "delivered"]) == 1


def test_rounds(world):  # noqa: F811
    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    def summary():
        rows = commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})["objects"]
        return next(r for r in rows if r["id"] == data["work"])

    def actions(key):
        return commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})["actions"][key]

    for number in (1, 2):
        data["revision"] = REV | {"sha": str(number) * 40}
        call(world, "ops_work", "revise"+str(number), ATLAS, action="revise", assignment=data["assignment"],
             expected_version=number, required_hubs=[ids["Sol"]], revision=data["revision"])
        data["expected_version"] += 1
        request = call(world, "ops_request", str(number), ATLAS, **data)
        assert request["round"] == number
        assert "resubmit" in actions(request["request"])["blocked"]
        if number == 2:
            assert "resubmit" in actions(data["request"])["blocked"]
            with pytest.raises(HTTPException) as stale:
                call(world, "ops_request", "stale", ATLAS, **data)
            assert stale.value.status_code == 409
        for action in ("accept", "start", "result"):
            result = call(world, "ops_result", action+str(number), NOVA, request=request["request"],
                          attempt=request["attempt"], round=number, revision=data["revision"], action=action,
                          evidence="Sol", outcome="changes", findings=["Nova"])
        assert summary()["checks"] == {ids["Sol"]: "findings"} and not summary()["ready"]
        if number == 1:
            assert "resubmit" in actions(request["request"])["allowed"]
            data.update(action="resubmit", request=request["request"])
    assert "resubmit" in actions(data.pop("request"))["blocked"]
    data.pop("action")
    assert result["status"] == "escalated"
    for key in ("late", "late", "late-again"):
        late = call(world, "ops_result", key, NOVA, request=request["request"], attempt=request["attempt"],
                    round=2, revision=data["revision"], action="result", evidence="Vega", outcome="pass")
        assert not late["credited"]
    with Store.open(world.data_root, NOVA, world) as store:
        closed = store.get(c.Attempt, request["attempt"])
        assert closed.outcome == "changes" and closed.evidence == "Sol" and closed.findings == ["Nova"]
        assert closed.late_results == [{"outcome": "pass", "evidence": "Vega", "findings": []}]
    with pytest.raises(HTTPException):
        call(world, "ops_request", "third", ATLAS, **data)
    call(world, "ops_work", "decide", action="decide", request=request["request"],
         expected_version=result["version"], reason="Vega")
    data["revision"] = REV | {"sha": "b" * 40}
    assert not summary()["ready"]
    blocked = call(world, "ops_request", "again", ATLAS, **data)
    assert blocked["status"] == "escalated" and blocked["round"] == 2 and not blocked["attempt"]


def test_interrupted_confirmation(world):  # noqa: F811
    from unittest.mock import patch
    from backend import msgledger

    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    record = msgledger.record

    def interrupted(*args, **kwargs):
        record(*args, **kwargs)
        raise RuntimeError("interrupted after recording")

    with patch.object(msgledger, "record", interrupted), pytest.raises(RuntimeError):
        call(world, "ops_request", "one", ATLAS, **data)
    delivery.retry(world)
    result = call(world, "ops_request", "one", ATLAS, **data)
    with Store.open(world.data_root, NOVA, world) as store:
        attempt = store.get(c.Attempt, result["attempt"])
        assert attempt.status == "delivered"
        assert [m["id"] for m in between_agents(world)] == [attempt.message_id]
    with pytest.raises(HTTPException) as error:
        call(world, "ops_work", "end", ATLAS, action="complete", assignment=data["assignment"],
             expected_version=3, result="Sol")
    assert error.value.status_code == 409


def test_executor_lost(world):  # noqa: F811
    from backend.agentops import pool

    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    request = call(world, "ops_request", "one", ATLAS, **data)
    for action in ("accept", "start"):
        call(world, "ops_result", action, NOVA, request=request["request"], attempt=request["attempt"],
             round=1, revision=REV, action=action)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        reviewer = next(s for s in store.all(c.Participation) if s.agent_id == NOVA)
        store.edit(reviewer, "left", left_at=c.timestamp())
        pool.dispatch(store, "app")
        assert store.get(c.Request, request["request"]).status == "handover"
    late = call(world, "ops_result", "late", NOVA, request=request["request"], attempt=request["attempt"],
                round=1, revision=REV, action="result", outcome="pass", evidence="Sol")
    assert not late["credited"]
    with Store.open(world.data_root, NOVA, world) as store:
        assert store.get(c.Attempt, request["attempt"]).late_results[0]["outcome"] == "pass"


def test_mcp_request_to_hub(page, world, monkeypatch):  # noqa: F811
    from backend import mcp
    from tests.test_codex_identity import _Api

    ids, seat = setup_team(world)
    job = prepare(world, ids, seat, "Atlas")
    translator = mcp.Translator(_Api(page), cwd=str(world.data_root))
    identity = {"agent_id": ATLAS, "session_id": "Atlas", "project": "app", "identity_source": "thread"}
    monkeypatch.setattr(translator, "_ask_identity", lambda: identity)
    preview = translator.call("ops_request", {**job, "preview": True})
    assert preview["round"] == 1 and not between_agents(world)
    request = translator.call("ops_request", job)
    assert request["round"] == 1 and request["executor"] == NOVA
    identity.update(agent_id=NOVA, session_id="Nova")
    snapshot = translator.call("ops_read", {})
    assert any(r["id"] == request["attempt"] for r in snapshot["objects"])
    for action in ("accept", "start", "result"):
        answer = translator.call("ops_result", {
            "action": action, "request": request["request"], "attempt": request["attempt"],
            "round": 1, "revision": REV, "evidence": "Vega", "outcome": "pass"})
    assert answer["credited"] and answer["status"] == "completed"
    identity.update(agent_id=ATLAS, session_id="Atlas")
    next_job = job | {"revision": REV | {"sha": "b" * 40}}
    assert translator.call("ops_request", next_job)["status"] == "assigned"
    with pytest.raises(mcp.ApiError):
        translator.call("ops_request", job | {"request_id": "different"})


def test_returning_reviewer_and_waiting_sender(world):  # noqa: F811
    from backend.agentops import pool

    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    first = call(world, "ops_request", "one", ATLAS, **data)
    for session in ("Sol", "Nova"):
        with Store.open(world.data_root, "operator", world, write=True) as store:
            nova = next(s for s in store.all(c.Participation) if s.agent_id == NOVA)
            store.edit(nova, "session", session_ref=session)
            pool.dispatch(store, "app")
    delivery.retry(world)
    with Store.open(world.data_root, ATLAS, world) as store:
        current = store.get(c.Request, first["request"])
        attempt = pool.active(store, current)
        assert attempt.id != first["attempt"] and attempt.round == first["round"]
    call(world, "ops_work", "wait", ATLAS, action="wait", assignment=data["assignment"], expected_version=3,
         reason="review", waiting_for={"kind": "hub", "id": ids["Sol"]})
    call(world, "ops_request", "cancel", ATLAS, action="cancel", request=current.id,
         expected_version=current.version)
    assert delivery.cancelled(world.data_root, delivery.PREFIX + attempt.id, NOVA)


def test_recover_hub_reply(world):  # noqa: F811
    from datetime import timedelta
    from unittest.mock import patch
    from backend import clocktime, msgledger

    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    review = call(world, "ops_request", "one", ATLAS, **data)
    fields = dict(request=review["request"], attempt=review["attempt"], round=1, revision=REV)
    for action in ("accept", "start"):
        call(world, "ops_result", action, NOVA, action=action, **fields)
    with patch.object(msgledger, "record", side_effect=RuntimeError("interrupted")), pytest.raises(RuntimeError):
        call(world, "ops_result", "result", NOVA, action="result", outcome="pass", evidence="Sol", **fields)
    with patch.object(clocktime, "now", return_value=clocktime.now() + timedelta(minutes=1)):
        delivery.retry(world)
        delivery.retry(world)
    key = "ao:response:" + review["request"]
    assert msgledger.find_return(world.data_root, key)["to_agent"] == ATLAS
    with Store.open(world.data_root, ATLAS, world) as store:
        assert [e.status for e in store.all(c.Effect) if e.operation == key].count("done") == 1
    assert len(between_agents(world)) == 2


def test_private_instructions(world):  # noqa: F811
    import json
    from backend.agentops import connections

    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    with Store.open(world.data_root, "operator", world, write=True) as store:
        template = store.get(c.ConnectionType, ids["rule"])
        assert template.project == "app"
        fields = template.model_dump(exclude={"id", "version", "project"})
        other = store.add(c.ConnectionType, "rules", project="site",
                          **(fields | {"receiver_instruction": "Sirius"}))
        legacy = store.add(c.ConnectionType, "rules", **fields)
        assert connections.visible_rule(store, "app", legacy) is None
        assert connections.visible_rule(store, "app", other) is None
        team = store.all(c.Team)[0]
    change = dict(op="connect", from_hub=ids["Vega"], to_hub=ids["Sol"], type_id=other.id)
    for preview in (True, False):
        with pytest.raises(HTTPException) as exc:
            call(world, "ops_graph", "foreign", changes=[change], team_id=team.id,
                 expected_version=team.version, preview=preview)
        assert exc.value.status_code == 404 and "Sirius" not in str(exc.value.detail)
    preview = call(world, "ops_request", "preview-review", ATLAS, **data, preview=True)
    assert "Read revision" not in json.dumps(preview) and "Send revision" in json.dumps(preview)
    call(world, "ops_request", "review", ATLAS, **data)
    for agent, session, allowed, hidden in ((ATLAS, "Atlas", "Send revision", "Read revision"),
                                            (NOVA, "Nova", "Read revision", "Send revision")):
        visible = json.dumps(commands.read_own(world, agent, {"project": "app", "session_id": session}))
        assert allowed in visible and hidden not in visible and other.id not in visible and legacy.id not in visible


def test_shared_capacity(world):  # noqa: F811
    import json
    ids, _ = setup_team(world)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        local = next(p for p in store.all(c.Participation) if p.hub_id == ids["Sol"])
        store.edit(local, "capacity", capacity=3)
        team = store.add(c.Team, "other", projects=["site"], name="Sirius")
        hub = store.add(c.Hub, "other", team_id=team.id, purpose="work", name="Astra")
        peer = store.add(c.Participation, "peer", agent_id=NOVA, session_ref="Nova",
                         hub_id=hub.id, joined_at=c.timestamp(), capacity=3)
        for goal in ("Sirius", "Astra"):
            work = store.add(c.Work, "work", goal=goal, project="site")
            store.add(c.Assignment, "assign", work_id=work.id, participation_id=peer.id, start="go", status="sent")

    def usage():
        data = commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})
        assert all(token not in json.dumps(data) for token in ("site", "Sirius", "Astra", team.id, hub.id, peer.id))
        row = next(r for r in data["objects"] if r["id"] == local.id)
        assert "workspace_id" not in row and "session_ref" not in row
        return row["busy"], row["capacity"]

    assert usage() == (2, 3)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(team, "archive", status="archived")
    assert usage() == (0, 3)


def test_readiness(world):  # noqa: F811
    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")

    def work():
        rows = commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})["objects"]
        return next(r for r in rows if r["id"] == data["work"])

    assert "ready" not in work() and not work()["checks"]
    call(world, "ops_work", "checks", ATLAS, action="revise", assignment=data["assignment"],
         expected_version=1, required_hubs=[ids["Sol"]])
    assert work()["checks"] == {ids["Sol"]: "unknown"}
    request = call(world, "ops_request", "request", ATLAS, **(data | {"expected_version": 2}))
    assert work()["checks"] == {ids["Sol"]: "pending"}
    for action in ("accept", "start", "result"):
        call(world, "ops_result", action, NOVA, request=request["request"], attempt=request["attempt"],
             round=1, revision=REV, action=action, evidence="Sol", outcome="pass")
    assert work()["ready"] and work()["checks"] == {ids["Sol"]: "pass"}
    call(world, "ops_work", "next", ATLAS, action="revise", assignment=data["assignment"],
         expected_version=2, revision=REV | {"sha": "b" * 40})
    assert not work()["ready"] and work()["checks"] == {ids["Sol"]: "unknown"}


def test_reverse_queue(world):  # noqa: F811
    from unittest.mock import patch

    ids, seat = setup_team(world)
    keys = ["aoq_00000003", "aoq_00000002", "aoq_00000001"]
    original, sequence = c.new_id, iter(keys)

    def generate(kind, taken):
        return next(sequence) if kind is c.Request else original(kind, taken)

    with patch.object(c, "new_id", generate):
        for name in ("Atlas", "Vega", "Sol"):
            data = prepare(world, ids, seat, name)
            call(world, "ops_request", name, ATLAS, **data)
    for index, key in enumerate(keys):
        rows = commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})["objects"]
        reviews = [r for r in rows if r["type"] == "Request"]
        assert [r["id"] for r in reviews] == keys
        assert [r["id"] for r in reviews if r["status"] == "assigned"] == [key]
        call(world, "ops_request", key, ATLAS, action="cancel", request=key,
             expected_version=reviews[index]["version"])


def review_case(view, expected, outcome, required):
    ids, seat = setup_team(view)
    data = prepare(view, ids, seat, "Atlas")
    with Store.open(view.data_root, "operator", view, write=True) as store:
        store.edit(store.get(c.ConnectionType, ids["rule"]), "expect", expected_result=expected)
    if required:
        call(view, "ops_work", "checks", ATLAS, action="revise", assignment=data["assignment"],
             expected_version=1, required_hubs=[ids["Sol"]])
        data["expected_version"] = 2
    req = call(view, "ops_request", "review", ATLAS, **data)
    for action in ("accept", "start", "result"):
        call(view, "ops_result", action, NOVA, request=req["request"], attempt=req["attempt"],
             round=1, revision=REV, action=action, evidence="Sol", outcome=outcome)
    rows = commands.read_own(view, ATLAS, {"project": "app", "session_id": "Atlas"})["objects"]
    return next(r for r in rows if r["id"] == data["work"]), ids["Sol"]


def test_individual_outcome(world):  # noqa: F811
    work, hub = review_case(world, "PASS", "pass", False)
    assert work["checks"] == {hub: "pass"} and "ready" not in work


def test_consultation(world):  # noqa: F811
    work, hub = review_case(world, "answer", "answer", True)
    assert work["checks"] == {hub: "answer"} and work["ready"]


def test_review_answer(world):  # noqa: F811
    work, hub = review_case(world, "PASS", "answer", True)
    assert work["checks"][hub] != "pass" and not work["ready"]


def test_archived_attempt(world):  # noqa: F811
    from backend.agentops import pool

    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    call(world, "ops_request", "review", ATLAS, **data)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        assert pool.load(store)[NOVA] == 1
        store.edit(store.all(c.Team)[0], "archive", status="archived")
        assert pool.load(store)[NOVA] == 0


@pytest.mark.parametrize(("op", "action"), [
    ("ops_work", "create"), ("ops_work", "revise"), ("ops_request", "submit"),
    ("ops_request", "resubmit"), ("ops_request", "replace"), ("ops_result", "result"),
])
def test_revision_entry(world, op, action):  # noqa: F811
    setup_team(world)
    for sha in ("main", "abc1234", "A" * 40, "", "a" * 41, "g" * 64):
        with pytest.raises(HTTPException) as error:
            call(world, op, "invalid", ATLAS, action=action, revision=REV | {"sha": sha})
        assert error.value.status_code == 422 and "full lowercase commit SHA" in error.value.detail


def test_revision_identifiers():
    from backend.agentops.requests import revision
    from pydantic import ValidationError

    for length in (40, 64):
        assert revision(REV | {"sha": "a" * length}).sha == "a" * length
    assert revision({"kind": "note", "note_id": "nt_atlas", "version": 1}).version == 1
    assert revision({"kind": "result", "result_id": "Sol"}).result_id == "Sol"
    for bad in ({"kind": "note", "note_id": "Atlas", "version": 1},
                {"kind": "note", "note_id": "nt_atlas", "version": True},
                {"kind": "result", "result_id": "Vega Nova"}):
        with pytest.raises((HTTPException, ValidationError)):
            revision(bad)


def test_request_actions(world):  # noqa: F811
    ids, seat = setup_team(world)
    data = prepare(world, ids, seat, "Atlas")
    review = call(world, "ops_request", "review", ATLAS, **data)
    key, version = review["request"], review["version"]

    def controls(agent, session):
        return commands.read_own(world, agent, {"project": "app", "session_id": session})["actions"][key]

    own = controls(ATLAS, "Atlas")
    assert set(own["allowed"]) == {"cancel", "replace"}
    for action, actor, session in (("decide", ATLAS, "Atlas"), ("handover", NOVA, "Nova"),
                                   ("cancel", NOVA, "Nova"), ("replace", NOVA, "Nova")):
        block = controls(actor, session)["blocked"][action]
        op = "ops_work" if action == "decide" else "ops_request"
        with pytest.raises(HTTPException) as denied:
            call(world, op, action, actor, request=key, expected_version=version, action=action)
        assert denied.value.detail["reason"] == block["reason"]
    call(world, "ops_request", "stop", ATLAS, request=key, expected_version=version, action="cancel")
    assert not controls(ATLAS, "Atlas")["allowed"]


def test_a_review_nobody_can_take_yet_is_previewed_and_queued(world):  # noqa: F811
    """The preview said «Invalid command parameters» and the operator could not send it."""
    ids, seat = setup_team(world)
    with Store.open(world.data_root, "operator", world) as store:
        team, = store.all(c.Team)
        critic, = (p for p in store.all(c.Participation) if p.agent_id == NOVA)
    call(world, "ops_graph", "busy", team_id=team.id, expected_version=team.version, changes=[
        {"op": "availability", "participation_id": critic.id, "expected_version": critic.version, "availability": "exhausted"}])
    body = prepare(world, ids, seat, "Vega")
    seen = call(world, "ops_request", "look", **body, preview=True)
    *_, after = (change["after"] for change in seen["changes"] if change["type"] == "Request")
    assert after["status"] == "queued" and after["reason"] == "No available participant"
    assert after["reason_code"] == "no_available_participant" and after["rules"]["purpose"] == "review"
    sent = call(world, "ops_request", "send", **body)
    with Store.open(world.data_root, "operator", world) as store:
        assert store.get(c.Request, sent["request"]).status == "queued"
