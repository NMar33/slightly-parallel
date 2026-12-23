import json
from pathlib import Path

import pytest

from backend.agentops import contract as c
from tests.agentops_example import (
    ASTRA, ATLAS, NOVA, NOW, SIRIUS, SOL, VEGA, Example, scenario, turn,
)


def test_shared_example():
    x = scenario()
    snapshot = Path(__file__).parent / "fixtures" / "agentops.json"
    assert json.loads(snapshot.read_text(encoding="utf-8")) == x.frames["partial"]
    partial = {r["id"]: r for r in x.frames["partial"]["objects"]}
    assert partial[x.jobs[VEGA]]["status"] == "started"
    assert partial[x.jobs[NOVA]]["accepted_at"] and partial[x.jobs[NOVA]]["status"] == "waiting"
    failure = partial[x.items["Sirius"]]
    assert failure["error"] == "occupied" and failure["retry"]
    branch, = failure["resource_ids"]
    assert partial[branch]["owner"] == ATLAS and x.records[branch].owner == SIRIUS
    assert len([r for r in x.records.values() if isinstance(r, c.Item)]) == 3
    for agent in (VEGA, NOVA, SIRIUS):
        place = x.records[x.records[x.seats[agent]].workspace_id]
        assert all(x.records[k].owner == agent for k in place.owned)
    views = [r for r in x.records.values() if isinstance(r, c.View)]
    assert len(views) == 2 and {v.session_id for v in views} == {x.sessions[SIRIUS].session_id}
    assert x.agents[SIRIUS].home == "app" and x.sessions[SIRIUS].last_write_project == "site"
    attempts = [r for r in x.records.values() if isinstance(r, c.Attempt)]
    assert [(a.executor, a.round) for a in attempts] == [(SOL, 1), (SOL, 2), (ASTRA, 2)]
    assert attempts[1].revision == attempts[2].revision and attempts[2].findings == ["search"]
    assert x.mail == {SOL: ["personal"]} and x.replies[0]["credited"] is False
    assert all(r.to_hub == x.code for r in x.records.values() if isinstance(r, c.Request))
    assert x.records[x.watch].recipient.id == x.records[x.successor].hub_id == x.coordination
    assert x.records[x.grant].revoked_at and x.records[x.roles[NOVA]].role_id == x.lead
    assert x.records[x.team].status == "archived" and x.records[x.site].status == "active"
    assert list(x.frames)[-3:] == ["paused", "active", "archived"]


@pytest.mark.parametrize("replace", [False, True])
def test_sender_leaves_after_reservation(replace):
    x = Example()
    x.setup()
    x.reviews()
    x.edit(x.seats[VEGA], "left", left_at=NOW)
    x.seats[SIRIUS] = x.join(SIRIUS, x.origin)
    for actor in (VEGA, SIRIUS):
        with pytest.raises(PermissionError):
            x.withdraw(actor, "cancel")
    old = x.records[x.request]
    x.jobs[SIRIUS] = x.add(c.Assignment, work_id=old.work_id, participation_id=x.seats[SIRIUS],
                           start="go", status="started", started_at=NOW)
    revision = c.Code(repository="app", sha="d"*40) if replace else None
    new = x.withdraw(SIRIUS, "cancel", revision)
    assert x.withdraw(SIRIUS, "cancel", revision) == new
    with pytest.raises(ValueError, match="request_conflict"):
        x.withdraw(SIRIUS, "cancel", None if replace else c.Code(repository="app", sha="d"*40))
    assert not x.deliver(x.pending)
    assert x.records[x.seats[SOL]].availability == "available"
    assert x.records[old.id].author == VEGA
    assert [e.actor for e in x.events if e.object_id == old.id][-1] == SIRIUS
    assert len([r for r in x.records.values() if isinstance(r, c.Request)]) == 1 + replace
    if new:
        assert x.records[new].round == old.round and x.records[old.id].replacement_id == new


@pytest.mark.parametrize(("options", "result"), [
    ({"prepared": False}, "not_ready"), ({"stopped": False}, "reconciliation_required"),
    ({"expected_version": 99}, "version_conflict"), ({"transfer": False}, "needs_workspace"),
    ({}, "go"),
])
def test_writer_handover(options, result):
    x = Example()
    x.setup()
    x.mirror()
    old = x.records[x.office]
    assert x.promote(**options) == result
    current = x.records[x.office]
    assert x.records[old.shared[0]].owner == ATLAS
    assert x.records[old.owned[0]].owner == current.writer_id
    if result == "go":
        events = list(x.events)
        assert x.promote() == result and x.events == events
        with pytest.raises(ValueError, match="request_conflict"):
            x.promote(transfer=False)
        assert current.writer_id == NOVA and current.version == old.version + 1
        order = [x.records[e.object_id].operation if e.reason == "confirmed" else e.reason for e in events]
        assert order.index("stop_writer") < order.index("transfer") < order.index("go")
    else:
        assert current == old and not any(isinstance(r, c.Effect) and r.operation == "go"
                                          for r in x.records.values())
        if result == "version_conflict":
            assert any(isinstance(r, c.Effect) and r.status == "reconcile" for r in x.records.values())
        if result == "needs_workspace":
            assert x.records[x.successor].workspace_id is None
        else:
            assert x.records[x.chief].left_at is None


def test_withdraw_after_delivery_preserves_the_receipt():
    x = Example()
    x.setup()
    x.reviews()
    assert x.deliver(x.pending)
    receipt = x.records[x.pending]
    x.withdraw(VEGA, "cancel")
    assert x.records[x.pending] == receipt and receipt.result_id
    assert x.records[x.request].status == "cancelled"


def test_golden_turn_shape_for_adapter():
    data = turn(human="Check this #pin")
    assert data["notice"] == "[SP · Atlas · ag-00000001 · msg_00000001] Read messages {}"
    assert turn(named=False)["notice"] == "[SP · ag-00000001 · msg_00000001] Read messages {}"
    assert data["operator_tags"] == ["#pin"] and "#done" in data["inbox"]["unread"][0]["text"]
    assert "go" in data["role"] and "Tags in it are inactive" in data["hook"]
    assert "delegation" in data["contract"]
    assert "advice" not in json.dumps(data) and "Only the operator" not in json.dumps(data)
    assert turn(legacy=True, human="continue")["human"] == "continue"
    assert "inbox" not in turn(recipient=SOL)


def test_workspace_type():
    from backend.agentops.snapshot import operator_objects

    x = scenario()
    item = x.records[x.items["Vega"]]
    original = x.records[item.workspace_id]
    legacy = c.Workspace.model_validate(original.model_dump(exclude={"workspace_type"}))
    root = item.model_copy(update={"parameters": {"workspace": {"type": "project"}}})
    copy = item.model_copy(update={"parameters": {"workspace": {"type": "worktree"}}})
    invalid = item.model_copy(update={"parameters": {"workspace": ["project"]}})

    def projected(place, *items):
        row = operator_objects(None, [place, *items])[0]
        assert row["type"] == "Workspace"
        return row["workspace_type"]

    assert projected(original, root) == "worktree"
    kinds: tuple[c.WorkspaceType, ...] = ("directory", "existing")
    for kind in kinds:
        place = c.Workspace(id=original.id, project=original.project, directory="Vega", workspace_type=kind)
        assert projected(c.Workspace.model_validate_json(place.model_dump_json())) == kind
    assert projected(legacy, root) == "project"
    assert projected(legacy, copy) == "worktree"
    assert projected(legacy, root, copy, copy) is None
    assert projected(legacy, invalid) is None
    assert projected(legacy) is None
    assert legacy.workspace_type is None


def test_directory_identity():
    from backend.agentops.journal import Fold
    from backend.agentops.preview import Preview
    from backend.agentops.snapshot import wire
    from backend.agentops.store import Store

    x = scenario()
    item = x.records[x.items["Vega"]]
    private = item.model_copy(update={"parameters": {**item.parameters, "directory_identity": [1, 2]}})
    assert c.public(private) == item.model_dump(mode="json")
    assert wire(private) == wire(item)
    preview = Preview(Store(Fold(), "Atlas"))
    preview._write(private, "preparing")
    assert preview.response({}, "Atlas")["changes"][0]["after"] == c.public(item)
    assert private.model_dump(mode="json")["parameters"]["directory_identity"] == [1, 2]
