"""An expiry is a review request, never permission to reuse a workspace."""
from datetime import datetime, timedelta, timezone

import pytest

from backend.agentops import contract as c, registry, registry_expiry
from backend.agentops.journal import journal
from backend.agentops.workspace import Occupied
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_registry_lifetime import command
from tests.test_agentops_registry_transfer import place  # noqa: F401

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def nearest(view):
    return registry_expiry.nearest(journal(view.data_root / "agentops" / "commands.csv").fold.latest)


def tick(view, now=NOW):
    registry_expiry.tick(view, now, run_current=lambda job: job(view.data_root))


def test_occupied(place, world):  # noqa: F811
    assert nearest(world) is None
    with place.opening() as store:
        for key in place.place.owned:
            store.edit(store.get(c.Resource, key), "extended", expires_at=NOW)
        before = registry.active_uses(store)
    assert nearest(world) == NOW
    tick(world, NOW - timedelta(seconds=1))
    assert nearest(world) == NOW
    for _ in range(100):
        tick(world)
    assert nearest(world) is None
    with place.opening() as store:
        assert before == registry.active_uses(store)
        assert store.get(c.Resource, place.shared.id) == place.shared
        for key in place.place.owned:
            r = store.get(c.Resource, key)
            assert r.status == "review" and r.owner == ATLAS and r.notification_key
            assert sum(e.object_id == key and e.reason == "expired" for e in store.events()) == 1
            with pytest.raises(Occupied):
                registry.check_free(store, r.kind, r.address)
    with place.opening(ATLAS) as store:
        registry.edit(store, place.data)
    with place.opening() as store:
        registry.transfer(store, place.old, place.new, expected_version=2)
        for key in place.place.owned:
            r = store.get(c.Resource, key)
            assert r.status == "active" and r.owner == NOVA and r.notification_key is None
    assert nearest(world) == NOW


def test_revision(place, world):  # noqa: F811
    with place.opening() as store:
        store.edit(place.shared, "extended", expires_at=NOW)
        config = store.edit(registry.settings(store, "app"), "configure", registry=False)
    assert nearest(world) is None
    tick(world)
    with place.opening() as store:
        assert store.get(c.Resource, place.shared.id).version == 2
        store.edit(config, "configure", registry=True)
    tick(world)
    with place.opening() as store:
        old = store.get(c.Resource, place.shared.id)
        assert old.notification_key
        registry.edit(store, command(place, "transfer", 3, to=NOVA))
        moved = store.get(c.Resource, old.id)
        assert moved.status == "active" and moved.notification_key is None
    tick(world)
    with place.opening() as store:
        new = store.get(c.Resource, old.id)
        assert new.owner == NOVA and new.notification_key and new.notification_key != old.notification_key
        registry.edit(store, command(place, "extend", 5, expires_at=None))
    tick(world)
    with place.opening() as store:
        saved = store.get(c.Resource, old.id)
        assert saved.status == "active" and saved.notification_key is None and saved.expires_at is None
    assert nearest(world) is None
