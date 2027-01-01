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
    job = {key: value for key, value in job.items() if key not in ("from_hub", "to_hub")} | {"to": "sol"}
    for hidden in ("from_hub", "to_hub", "preview"):
        with pytest.raises(mcp.ApiError, match="takes no argument"):
            translator.call("ops_request", job | {hidden: ids["Vega"]})
    assert not between_agents(world)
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
        assert connections.visible_rule(store, "app", legacy) == legacy
        assert connections.visible_rule(store, "app", other) is None
        team = store.all(c.Team)[0]
    change = dict(op="connect", from_hub=ids["Vega"], to_hub=ids["Sol"], type_id=other.id)
    for preview in (True, False):
        with pytest.raises(HTTPException) as exc:
            call(world, "ops_graph", "foreign", changes=[change], team_id=team.id,
                 expected_version=team.version, preview=preview)
        assert exc.value.status_code == 403 and "Sirius" not in str(exc.value.detail)
    preview = call(world, "ops_request", "preview-review", ATLAS, **data, preview=True)
    assert "Read revision" in json.dumps(preview) and "Send revision" in json.dumps(preview)
    call(world, "ops_request", "review", ATLAS, **data)
    for agent, session in ((ATLAS, "Atlas"), (NOVA, "Nova")):
        visible = json.dumps(commands.read_own(world, agent, {"project": "app", "session_id": session}))
        assert "Send revision" in visible and "Read revision" in visible
        assert legacy.id in visible and other.id not in visible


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
        assert "workspace_id" in row and "availability" in row and "idle_since" in row
        assert "session_ref" not in row
        names = {a["agent_id"]: a["name"] for a in data["agents"]}
        assert names[NOVA] == "Nova" and names[ATLAS] == "Atlas"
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
    # The critic in the destination hub sees queued requests in their own hub via ops_read.
    nova_view = commands.read_own(world, NOVA, {"project": "app", "session_id": "Nova"})
    queued = [r for r in nova_view["objects"] if r["type"] == "Request" and r["id"] == sent["request"]]
    assert len(queued) == 1 and queued[0]["status"] == "queued"


def test_zero_config_builtins_direct_transitions_and_short_sha(world, tmp_path, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    from backend import termlib
    from backend.agentops import snapshot, workspace

    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]

    repo = tmp_path / "repo"
    repo.mkdir()
    workspace.git(repo, "init", "-b", "master")
    commits = []
    for n in range(1, 5):
        workspace.git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
                      "commit", "--allow-empty", "-m", f"Commit {n}")
        commits.append(workspace.git(repo, "rev-parse", "HEAD"))
    workspace.git(repo, "branch", "feat/clean", commits[1])
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": repo})

    app_settings.save(world.data_root, {SETTING: True})
    # Zero connection_type, zero connect/inbound, zero availability edits!
    graph = call(world, "ops_graph", "team", name="ZeroCfg", changes=[
        {"op": "hub", "key": "coord", "purpose": "coordinate"},
        {"op": "hub", "key": "work", "purpose": "work", "manager_id": "coord"},
        {"op": "hub", "key": "critics", "purpose": "review", "manager_id": "coord"},
        {"op": "join", "hub_id": "work", "to": ATLAS},
        {"op": "join", "hub_id": "critics", "to": NOVA},
    ])
    ids = graph["ids"]

    # Both built-in ConnectionTypes ("review" and "consult") appear in snapshot and ops_read,
    # and joined seats default to availability="available".
    snap = snapshot.read(world, "app")
    snap_types = {r["id"]: r for r in snap.objects if r["type"] == "ConnectionType"}
    assert {"review", "consult"} <= set(snap_types)
    assert snap_types["review"]["max_rounds"] == 3 and snap_types["review"]["expected_result"] == "pass"
    assert snap_types["consult"]["max_rounds"] is None and snap_types["consult"]["expected_result"] == "answer"

    own = commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})
    own_types = {r["id"] for r in own["objects"] if r["type"] == "ConnectionType"}
    assert {"review", "consult"} <= own_types
    seats = {r["agent_id"]: r for r in own["objects"] if r["type"] == "Participation"}
    assert seats[ATLAS]["availability"] == "available" and seats[NOVA]["availability"] == "available"

    # ops_work(create) defaults start="go" and resolves a short 7-char git SHA to full 40-char SHA.
    job = call(world, "ops_work", "create-1", action="create", participation_id=seats[ATLAS]["id"],
               goal="Ship zero-config", revision={"kind": "code", "repository": "app", "sha": commits[0][:7]})
    with Store.open(world.data_root, "operator", world) as store:
        saved_work = store.get(c.Work, job["work"])
        saved_job = store.get(c.Assignment, job["assignment"])
        assert saved_work.revision.sha == commits[0]
        assert saved_job.start == "go" and saved_job.go_at is not None and saved_job.status == "sent"

    # Consult directly without accept -> start on either side, using a branch name in revision.
    consult = call(world, "ops_request", "consult-1", ATLAS, work=job["work"],
                   from_hub=ids["work"], to_hub=ids["critics"], type_id="consult",
                   revision={"kind": "code", "repository": "app", "sha": "feat/clean"})
    assert consult["status"] == "assigned" and consult["executor"] == NOVA
    consult_done = call(world, "ops_result", "consult-ans", NOVA, request=consult["request"],
                        outcome="answer", evidence="Use built-in rules")
    assert consult_done["status"] == "completed" and consult_done["credited"] is True

    # Built-in review: 3 rounds of changes -> automatic escalation to team's coordinate hub!
    prev_req = None
    for idx, full_sha in enumerate(commits[:3], 1):
        extra = {"action": "resubmit", "request": prev_req} if prev_req else {}
        rev_input = "master" if idx == 3 else full_sha[:8]
        if idx == 3:
            workspace.git(repo, "branch", "-f", "round3", full_sha)
            rev_input = "round3"
        req = call(world, "ops_request", f"rev-{idx}", ATLAS, work=job["work"],
                   from_hub=ids["work"], to_hub=ids["critics"],
                   revision={"kind": "code", "repository": "app", "sha": rev_input}, **extra)
        assert req["round"] == idx and req["executor"] == NOVA
        with Store.open(world.data_root, "operator", world) as store:
            req_record = store.get(c.Request, req["request"])
            assert req_record.revision.sha == full_sha
            assert req_record.rules.escalation_hub_id == ids["coord"]
        ans = call(world, "ops_result", f"res-{idx}", NOVA, request=req["request"],
                   action="result", outcome="changes", evidence=f"Round {idx}", findings=["Fix edge"])
        prev_req = req["request"]
        if idx < 3:
            assert ans["status"] == "completed"
        else:
            assert ans["status"] == "escalated"

    # Worker can also submit ops_request omitting revision (auto-reads HEAD of sender's git workspace),
    # and complete a fresh start="go" assignment directly without accept -> start.
    wt = tmp_path / "wt-atlas"
    workspace.git(repo, "worktree", "add", "-b", "batch/zerocfg/quick", str(wt), commits[2])
    workspace.git(wt, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
                  "commit", "--allow-empty", "-m", "Worktree HEAD commit")
    wt_head = workspace.git(wt, "rev-parse", "HEAD")
    with Store.open(world.data_root, "operator", world, write=True) as store:
        ws = store.add(c.Workspace, "planned", project="app", workspace_type="worktree",
                       directory=str(wt), repository=str(repo), writer_id=ATLAS)
        store.edit(store.get(c.Participation, seats[ATLAS]["id"]), "workspace", workspace_id=ws.id)

    job2 = call(world, "ops_work", "create-2", action="create", participation_id=seats[ATLAS]["id"],
                goal="Quick task")
    # Operator sending ops_request does NOT mark an unread participant assignment as started.
    op_preview = call(world, "ops_request", "op-req-preview", "operator", work=job2["work"],
                      from_hub=ids["work"], to_hub=ids["critics"], preview=True)
    assert op_preview["preview"] is True
    op_req = call(world, "ops_request", "op-req", "operator", work=job2["work"],
                  from_hub=ids["work"], to_hub=ids["critics"], type_id="consult")
    with Store.open(world.data_root, "operator", world) as store:
        still_untaken = store.get(c.Assignment, job2["assignment"])
        assert still_untaken.status == "sent" and still_untaken.accepted_at is None
    call(world, "ops_result", "op-req-ans", NOVA, request=op_req["request"],
         outcome="answer", evidence="Operator consult")

    # Verify workspace.git is NEVER invoked while commands.csv.lock is held (neither read nor write).
    from backend import csvio, file_safety
    real_git = workspace.git
    lock_checks = []

    def assert_unlocked_git(*args, **kwargs):
        lock_file = csvio.lock_path(world.data_root / "agentops" / "commands.csv")
        with file_safety.acquire_flock(lock_file, mode="a", timeout_s=0):
            lock_checks.append(True)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(workspace, "git", assert_unlocked_git)
    call(world, "ops_request", "auto-rev-preview", ATLAS, work=job2["work"],
         from_hub=ids["work"], to_hub=ids["critics"], preview=True)
    auto_req = call(world, "ops_request", "auto-rev-req", ATLAS, work=job2["work"],
                    from_hub=ids["work"], to_hub=ids["critics"])
    assert lock_checks, "Expected workspace.git to run outside commands.csv.lock"
    with Store.open(world.data_root, "operator", world) as store:
        assert store.get(c.Request, auto_req["request"]).revision.sha == wt_head
        assert store.get(c.Assignment, job2["assignment"]).status == "started"
    call(world, "ops_result", "auto-rev-pass", NOVA, request=auto_req["request"],
         outcome="pass", evidence="HEAD verified")
    done2 = call(world, "ops_work", "complete-2", ATLAS, action="complete",
                 assignment=job2["assignment"], result="Done directly")
    assert done2["status"] == "completed"

    # Customizing built-in "review" in one project creates a project-scoped rule without mutating global built-ins.
    with Store.open(world.data_root, "operator", world) as store:
        team_v = store.get(c.Team, graph["team_id"]).version
    custom = call(world, "ops_graph", "custom-review", team_id=graph["team_id"], expected_version=team_v,
                  changes=[{"op": "connection_type", "key": "local_rev", "type_id": "review", "expected_version": 1,
                            "rules": {"max_rounds": 5}}])
    custom_id = custom["ids"]["local_rev"]
    assert custom_id != "review"
    with Store.open(world.data_root, "operator", world) as store:
        assert store.get(c.ConnectionType, custom_id).project == "app"
        assert store.find(c.ConnectionType, "review") is None

    # When revision is omitted AND no git workspace exists, return a clear 422.
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": tmp_path / "not-git"})
    (tmp_path / "not-git").mkdir()
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(store.get(c.Participation, seats[ATLAS]["id"]), "no-ws", workspace_id=None)
    job3 = call(world, "ops_work", "create-3", action="create", participation_id=seats[ATLAS]["id"],
                goal="Non-git task")
    with pytest.raises(HTTPException) as no_git_err:
        call(world, "ops_request", "no-git-rev", ATLAS, work=job3["work"],
             from_hub=ids["work"], to_hub=ids["critics"])
    assert no_git_err.value.status_code == 422 and "Git workspace" in str(no_git_err.value.detail)


def writes(monkeypatch):
    """The write transactions opened from now on."""
    opened, real = [], Store.open.__func__

    def noted(cls, *args, write=False, **kwargs):
        if write:
            opened.append(args)
        return real(cls, *args, write=write, **kwargs)

    monkeypatch.setattr(Store, "open", classmethod(noted))
    return opened


def test_a_tick_writes_nothing_while_a_critic_works_and_another_request_waits(world, monkeypatch):  # noqa: F811
    """Every three seconds it took both write locks and checked the database twice, for as long as a review lasted."""
    ids, seat = setup_team(world)
    first = call(world, "ops_request", "one", ATLAS, **prepare(world, ids, seat, "Atlas"))
    second = call(world, "ops_request", "two", ATLAS, **prepare(world, ids, seat, "Vega"))
    delivery.retry(world)
    with Store.open(world.data_root, "operator", world) as store:
        assert store.get(c.Attempt, first["attempt"]).status == "delivered"
        waiting = store.get(c.Request, second["request"])
        assert (waiting.status, waiting.reason) == ("queued", "No available participant")
    opened, log = writes(monkeypatch), world.data_root / "agentops" / "commands.csv"
    before = log.read_bytes()
    for _ in range(3):
        delivery.retry(world)
    assert not opened and log.read_bytes() == before
    # The place is free: the tick sends the waiting one.
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(next(s for s in store.all(c.Participation) if s.agent_id == NOVA), "capacity", capacity=2)
    opened.clear()
    delivery.retry(world)      # Reserves it.
    delivery.retry(world)      # Sends what is committed.
    assert opened
    with Store.open(world.data_root, "operator", world) as store:
        attempt, = (a for a in store.all(c.Attempt) if a.request_id == second["request"])
        assert attempt.status == "delivered"
    opened.clear()
    delivery.retry(world)
    assert not opened


def test_a_tick_takes_a_request_from_a_critic_who_left(world, monkeypatch):  # noqa: F811
    import json

    ids, seat = setup_team(world)
    request = call(world, "ops_request", "one", ATLAS, **prepare(world, ids, seat, "Atlas"))
    delivery.retry(world)
    opened = writes(monkeypatch)
    delivery.retry(world)
    assert not opened
    path = world.data_root / "projects" / "app" / "chats" / NOVA / "meta.json"
    path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"session_ref": "Sol"}), encoding="utf-8")
    delivery.retry(world)
    assert opened
    with Store.open(world.data_root, "operator", world) as store:
        assert store.get(c.Request, request["request"]).status == "queued"
        assert store.get(c.Attempt, request["attempt"]).outcome == "lost"


def test_effects_are_found_by_name_as_by_a_look_at_all(world):  # noqa: F811
    from datetime import timedelta

    from backend import clocktime

    def lease(store, key, operation):
        effect = c.Effect(id=store._id(c.Effect), object_id=key, operation=operation, status="claimed", lease_owner="reply",
                          lease_until=clocktime.now() + timedelta(seconds=30))
        store.claim(effect)
        return effect

    def check(store, names):
        everything = store.all(c.Effect)
        for name in names:
            assert store.effects(name) == [e for e in everything if name in (e.id, e.object_id, e.operation)]
        return len(everything)

    with Store.open(world.data_root, "operator", write=True) as store:
        works = [store.add(c.Work, "work", goal=goal, project="app") for goal in ("Vega", "Sol")]
    with Store.open(world.data_root, "operator", write=True) as store:
        saved = [lease(store, work.id, operation) for work in works for operation in ("ao:one", "ao:two")]
        store.finish(saved[0], "done", "Nova")
        names = ["ao:one", "ao:two", "ao:three", *(w.id for w in works), *(e.id for e in saved)]
        assert check(store, names) == 4                # Not written yet.
    with Store.open(world.data_root, "operator", write=True) as store:
        assert check(store, names) == 4                # From the journal.
        store.finish(saved[1], "cancelled", None)
        assert check(store, names) == 4                # Both.
        with pytest.raises(HTTPException):
            lease(store, works[1].id, "ao:one")
        assert lease(store, works[0].id, "ao:two")     # A cancelled one leaves its place.


def test_a_command_rewrites_only_the_projection_it_changed(world, monkeypatch):  # noqa: F811
    from backend import file_safety
    from backend.agentops import journal, mode

    written, real = [], file_safety.edit_json
    monkeypatch.setattr(file_safety, "edit_json", lambda path, *a, **k: (written.append(path.name), real(path, *a, **k))[1])
    root = world.data_root
    app_settings.save(root, {SETTING: True})

    def add(model, **fields):
        written.clear()
        with Store.open(root, "operator", write=True) as store:
            return store.add(model, "create", **fields)

    add(c.Team, projects=["app"], name="Atlas")
    assert written == ["teams.json"]
    add(c.Work, goal="Vega", project="app")
    assert not written
    add(c.ProjectSettings, project="app", registry=True)
    assert written == ["settings.json"]
    # One that could not be written is due at the next command, whatever that changes.
    with monkeypatch.context() as broken, pytest.raises(HTTPException):
        broken.setattr(file_safety, "edit_json", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
        add(c.Team, projects=["app"], name="Nova")
    add(c.Work, goal="Sol", project="app")
    assert written == ["teams.json"]
    assert {t["name"] for t in journal.read_projection(root / "agentops", "Team")} == {"Atlas", "Nova"}
    # A server that starts writes them all: it cannot know what the last one left.
    (root / "agentops" / "teams.json").unlink()
    written.clear()
    mode.recover(root, world)
    assert written == ["teams.json", "settings.json"]
