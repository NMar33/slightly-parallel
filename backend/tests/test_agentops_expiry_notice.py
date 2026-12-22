"""Fictional Registry owners with real message keys, retries, delivery and cancellation."""
from datetime import timedelta

import pytest

from backend import agent_roles, app_settings, msgledger
from backend.agentops import access, contract as c, journal, registry
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_registry_expiry import NOW, tick
from tests.test_agentops_registry_lifetime import command
from tests.test_agentops_registry_transfer import place  # noqa: F401


def expire(env, view, *, team=True):
    app_settings.save(view.data_root, {agent_roles.SETTING: team})
    with env.opening() as store:
        store.edit(env.shared, "extended", expires_at=NOW)
        if team:
            hub = store.add(c.Hub, "coordinator", name="Nova", purpose="coordinate",
                            team_id=store.all(c.Team)[0].id)
            store.add(c.Participation, "join", hub_id=hub.id, agent_id=NOVA, session_ref="Nova",
                      joined_at=c.timestamp())


@pytest.mark.parametrize(("action", "fields"), [
    ("transfer", {"to": NOVA}), ("extend", {"expires_at": None}), ("release", {"reason": "Sol"}),
])
def test_cancel(place, world, action, fields):  # noqa: F811
    root = world.data_root
    expire(place, world)
    tick(world)
    tick(world, NOW + timedelta(hours=1))
    assert len(msgledger.read_rows(root)) == 2
    with place.opening(ATLAS) as store:
        registry.edit(store, command(place, action, 3, **fields))
    for agent in (ATLAS, NOVA):
        assert not msgledger.claim_for_hook(root, agent)
        assert not msgledger.inbox(root, agent)["unread"]


def test_solo(place, world):  # noqa: F811
    root = world.data_root
    expire(place, world, team=False)
    with place.opening() as store:
        for key in place.place.owned:
            store.edit(store.get(c.Resource, key), "extended", expires_at=NOW)
    tick(world)
    journal.journal.cache_clear()
    tick(world, NOW + timedelta(days=1))
    assert not msgledger.waiting(root)
    notice, = msgledger.read_rows(root)
    assert notice["to_agent"] == ATLAS and "ops_resource" in notice["text"]
    assert "Sol" not in notice["text"] and str(root) not in notice["text"]
    assert len(msgledger.claim_for_hook(root, ATLAS)) == 1


@pytest.mark.parametrize("delivered", [False, True])
def test_deadline(place, world, monkeypatch, delivered):  # noqa: F811
    root = world.data_root
    expire(place, world)
    with place.opening() as store:
        store.edit(registry.settings(store, "app"), "interval", escalation_minutes=10)
    tick(world)
    due = NOW + timedelta(minutes=10)
    if delivered:
        due += timedelta(minutes=4)
        monkeypatch.setattr(msgledger, "now_local", lambda: (NOW + timedelta(minutes=4)).isoformat())
        assert len(msgledger.claim_for_hook(root, ATLAS)) == 1
    tick(world, due - timedelta(seconds=1))
    assert not msgledger.claim_for_hook(root, NOVA)
    tick(world, due)
    journal.journal.cache_clear()
    tick(world, due + timedelta(hours=1))
    notice, = msgledger.claim_for_hook(root, NOVA)
    assert ("delivered without a response" if delivered else "not delivered") in notice["text"]
    assert len(msgledger.read_rows(root)) == 2


def test_left(place, world, monkeypatch):  # noqa: F811
    root = world.data_root
    expire(place, world)
    member = access.member
    monkeypatch.setattr(access, "member", lambda v, a, p: None if a == ATLAS else member(v, a, p))
    tick(world)
    assert not msgledger.read_rows(root)
    with place.opening() as store:
        store.edit(place.old, "leave", left_at=NOW)
    tick(world)
    alert, = msgledger.claim_for_hook(root, NOVA)
    assert "owner has left" in alert["text"]


def test_receipt(place, world, monkeypatch):  # noqa: F811
    root = world.data_root
    expire(place, world)
    record = msgledger.record

    def lost(*args, **kwargs):
        record(*args, **kwargs)
        raise OSError("Sirius")

    with monkeypatch.context() as patch:
        patch.setattr(msgledger, "record", lost)
        tick(world)
    journal.journal.cache_clear()
    tick(world)
    assert len(msgledger.read_rows(root)) == 1
    assert len(msgledger.claim_for_hook(root, ATLAS)) == 1


def test_pause_and_resume(place, world):  # noqa: F811
    root = world.data_root
    expire(place, world)
    tick(world)
    with place.opening() as store:
        cfg = store.edit(registry.settings(store, "app"), "disable", registry=False)
    tick(world, NOW + timedelta(hours=1))
    assert not msgledger.claim_for_hook(root, ATLAS) and not msgledger.claim_for_hook(root, NOVA)
    with place.opening() as store:
        store.edit(cfg, "enable", registry=True)
    assert len(msgledger.inbox(root, ATLAS)["unread"]) == 1


def test_schedule(place, world, monkeypatch):  # noqa: F811
    import asyncio
    from types import SimpleNamespace
    from backend.agentops import scan_tick

    expire(place, world)
    now = NOW

    def guard(job, **kwargs):
        job(world.data_root)
        return "ran"

    monkeypatch.setattr(scan_tick.clocktime, "now", lambda: now)
    state = SimpleNamespace(store=world, run_background_write=guard)
    scheduler = scan_tick.Schedule()
    asyncio.run(scheduler.run(state))
    assert len(msgledger.read_rows(world.data_root)) == 1
    now += timedelta(minutes=59)
    asyncio.run(scheduler.run(state))
    assert not msgledger.claim_for_hook(world.data_root, NOVA)
    now += timedelta(minutes=1)
    asyncio.run(scheduler.run(state))
    assert len(msgledger.claim_for_hook(world.data_root, NOVA)) == 1


def test_solo_after_departure(place, world):  # noqa: F811
    expire(place, world, team=False)
    with place.opening() as store:
        store.edit(place.old, "leave", left_at=NOW)
    tick(world)
    assert len(msgledger.claim_for_hook(world.data_root, ATLAS)) == 1


def test_recheck_failed_escalation(place, world, monkeypatch):  # noqa: F811
    root = world.data_root
    expire(place, world)
    tick(world)
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise OSError("Sirius")
        patch.setattr(msgledger, "record", unavailable)
        tick(world, NOW + timedelta(hours=1))
    delivered = NOW + timedelta(minutes=61)
    monkeypatch.setattr(msgledger, "now_local", lambda: delivered.isoformat())
    assert len(msgledger.claim_for_hook(root, ATLAS)) == 1
    journal.journal.cache_clear()
    tick(world, delivered)
    assert not msgledger.claim_for_hook(root, NOVA)
    tick(world, delivered + timedelta(hours=1))
    alert, = msgledger.claim_for_hook(root, NOVA)
    assert "delivered without a response" in alert["text"]


def test_two_owners(place, world, monkeypatch):  # noqa: F811
    expire(place, world)
    with place.opening() as store:
        store.add(c.Resource, "register", project="app", kind="directory", creator="Sol",
                  address="Sirius", purpose="Sol", owner="Sol", created_at=c.timestamp(),
                  expires_at=NOW, status="active")
    tick(world)
    tick(world, NOW + timedelta(hours=1))
    alert, = msgledger.claim_for_hook(world.data_root, NOVA)
    assert "not delivered" in alert["text"] and "Sol" not in alert["text"]


@pytest.mark.parametrize("case", ["active", "archived", "left", "session", "role", "project"])
def test_recipient_gate(place, world, case):  # noqa: F811
    from backend.agentops import expiry_gate, roles

    root = world.data_root
    expire(place, world)
    with place.opening() as store:
        hub = next(h for h in store.all(c.Hub) if h.purpose == "coordinate")
        hub = store.edit(hub, "restrict", role_ids=["coordinator"])
        role = roles.assign(store, NOVA, "Nova", "coordinator", {})
    tick(world)
    tick(world, NOW + timedelta(hours=1))
    with place.opening() as store:
        team = store.get(c.Team, hub.team_id)
        seat = next(s for s in store.all(c.Participation) if s.hub_id == hub.id)
        if case == "archived":
            store.edit(team, "archive", status="archived")
        elif case == "left":
            store.edit(seat, "leave", left_at=NOW)
        elif case == "session":
            store.edit(seat, "replace", session_ref="Sol")
        elif case == "role":
            store.edit(role, "change", role_id="worker")
        elif case == "project":
            store.edit(team, "move", projects=["Sol"])
    with place.opening() as store:
        notice = store._state.reviews[place.shared.id][1][NOVA]
        group = journal.expiry_notice(notice)
        eligible = NOVA in registry.scan_recipients(store, "app")
        assert eligible == (case == "active")
        assert expiry_gate.allowed(root, store._state, group, NOVA) == eligible
    assert bool(msgledger.claim_for_hook(root, NOVA)) == eligible
