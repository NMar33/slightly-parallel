"""A team's finished work stays in the journal. What a reader pays must grow with it evenly, never with its square.

One piece of work reviewed in two rounds leaves 28 events. A team of six does some 500 in a month: read with the
square of that, a page would have taken seconds. Records are counted: the number is the same on every machine."""
import json
import sys

import pytest
from pydantic import ValidationError

from backend.agentops import commands, contract as c, delivery, snapshot
from backend.agentops.store import Store
from backend.server import create_app
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, setup_team


VEGA = "ag-00000004"


def finish(view, first, last):
    """Works done and reviewed, record by record as the commands leave them. The commands themselves would take minutes."""
    for start in range(first, last, 5):
        with Store.open(view.data_root, "operator", view, write=True) as store:
            seats = {p.agent_id: p for p in store.all(c.Participation)}
            rules, = store.all(c.ConnectionType)
            mine, peer, now = seats[ATLAS], seats[NOVA], c.timestamp()
            for n in range(start, min(start + 5, last)):
                work = store.add(c.Work, "work", project="app", goal=f"Work {n}", revision=REV)
                job = store.add(c.Assignment, "assigned", work_id=work.id, participation_id=mine.id, start="go",
                                status="sent", go_at=now)
                store.add(c.Observation, "notice recorded", source="timer", at=now, fact="notice_recorded",
                          notification_key=f"agentops:request:assign:{job.id}")
                job = store.edit(job, "accepted", status="accepted", accepted_at=now)
                job = store.edit(job, "started", status="started", started_at=now)
                request = store.add(c.Request, "submitted", work_id=work.id, assignment_id=job.id, from_hub=mine.hub_id,
                                    to_hub=peer.hub_id, author=ATLAS, rules=rules, revision=REV, round=1, status="queued")
                for turn, outcome in enumerate(("changes", "pass"), 1):
                    if turn == 2:
                        request = store.edit(request, "submitted", round=2, status="queued")
                    request = store.edit(request, "assigned", status="assigned")
                    attempt = store.add(c.Attempt, "reserved", request_id=request.id, executor=NOVA, round=turn,
                                        revision=REV, assigned_at=now, status="reserved")
                    for reason, status in (("delivered", "delivered"), ("accept", "accepted"), ("start", "started")):
                        attempt = store.edit(attempt, reason, status=status)
                    store.edit(attempt, "result", status="closed", closed_at=now, outcome=outcome, evidence="Checked")
                    request = store.edit(request, "result", status="completed")
                store.edit(job, "completed", status="completed", result="Done")


def cost(run):
    """Records decoded, and records handed out. The second tells of a walk through all of them for each request."""
    count = {"model_validate_json": 0, "_decoded": 0}

    def seen(frame, event, _):
        if event == "call" and frame.f_code.co_name in count:
            count[frame.f_code.co_name] += 1

    sys.setprofile(seen)
    try:
        run()
    finally:
        sys.setprofile(None)
    return tuple(count.values())


def replacement(view):
    """What replacing the reviewer would do. Under the journal's lock, so everybody waits for it."""
    with Store.open(view.data_root, "operator", view) as store:
        seat, = (p for p in store.all(c.Participation) if p.agent_id == NOVA)
    commands.run(view, "operator", "ops_replace", {"project": "app", "request_id": "look", "preview": True, "to": VEGA,
                                                   "participation_id": seat.id, "expected_version": seat.version})


READERS = {
    "the page": lambda view: snapshot.read(view, "app"),
    "the overview": lambda view: snapshot.read(view, "app", overview=True),
    "an agent": lambda view: commands.read_own(view, ATLAS, {"project": "app", "session_id": "Atlas"}),
    "the timer": delivery.retry,
    "a replacement": replacement,
}


def test_the_next_works_cost_what_the_last_ones_did(world):  # noqa: F811
    folder = world.data_root / "projects" / "app" / "chats" / VEGA
    folder.mkdir()
    (folder / "meta.json").write_text(json.dumps({
        "agent_id": VEGA, "project": "app", "session_ref": "Vega", "agent_name": "Vega"}), encoding="utf-8")
    view = create_app(data_root=world.data_root, watch=False, run_monitor=False).state.store
    setup_team(view)
    finish(view, 0, 20)
    delivery.retry(view)      # The answers of these reviews leave once. They are not what is measured.
    prices = {name: [] for name in READERS}
    for last in (20, 110, 200):
        if last > 20:
            finish(view, last - 90, last)
            delivery.retry(view)
        for name, read in READERS.items():
            read(view)
            prices[name].append(cost(lambda read=read: read(view)))
    for name, costs in prices.items():
        (few, more, most), again = [handed for _, handed in costs], [decoded for decoded, _ in costs]
        print(f"PRICE {name}: {few} {more} {most}, {(most - more) / 90:.1f} records for each work, decoded {again}")
        assert most - more == more - few, (name, few, more, most)
        assert most - more <= 90 * 40, f"{name} goes through {(most - more) / 90:.0f} records for each work"
        assert not any(again), f"{name} decodes again what has not changed"
    with Store.open(view.data_root, "operator", view) as store:
        kept, latest = store._state.records, store._state.latest
        assert len(kept) > 1000
        for key, (text, record) in kept.items():
            assert latest[type(record).__name__][key] is text
            assert type(record).model_validate_json(text) == record, "a reader changed a shared record"


def test_a_changed_record_is_decoded_anew_and_an_unwritten_one_is_seen_by_its_writer_alone(world):  # noqa: F811
    setup_team(world)

    def name():
        with Store.open(world.data_root, "operator", world) as store:
            return store.all(c.Team)[0].name

    assert [name(), name()] == ["Atlas", "Atlas"]
    with pytest.raises(RuntimeError, match="stop"), Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(store.all(c.Team)[0], "renamed", name="Lost")
        assert store.all(c.Team)[0].name == store.get(c.Team, store.all(c.Team)[0].id).name == "Lost"
        raise RuntimeError("stop")
    assert name() == "Atlas"
    with Store.open(world.data_root, "operator", world, write=True) as store:
        old = store.edit(store.all(c.Team)[0], "renamed", name="Sol")
    assert name() == "Sol"
    with Store.open(world.data_root, "operator", world) as store:
        assert store.get(c.Team, old.id).name == "Sol"
        assert store.get(c.Team, old.id, old.version - 1).name == "Atlas"


def test_a_shared_record_refuses_a_change_in_place(world):  # noqa: F811
    """One reader's change would reach every other reader, and no journal would know of it."""
    setup_team(world)
    with Store.open(world.data_root, "operator", world) as store:
        store.all(c.Team)
        team, = store.all(c.Team)
        rule, = store.all(c.ConnectionType)
    for change in (lambda: team.projects.append("site"), lambda: team.projects.__setitem__(0, "site"),
                   lambda: team.model_defaults.update(model="x"), lambda: setattr(team, "name", "Sol"),
                   lambda: setattr(rule, "purpose", "x")):
        with pytest.raises((TypeError, ValidationError)):
            change()
    mine = team.model_copy(deep=True)
    mine.projects.append("site")
    assert team.projects == ["app"] and mine.projects == ["app", "site"]
