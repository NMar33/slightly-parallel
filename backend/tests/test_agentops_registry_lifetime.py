"""Responsibility is distinct from current use and workspace write access."""
import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, registry
from backend.agentops.preview import Preview
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_registry_transfer import place  # noqa: F401


def command(fixture, action, version=1, **fields):
    return dict(project="app", action=action, resource_id=fixture.shared.id,
                expected_version=version, session_id="Atlas") | fields


def test_extend_and_transfer(place):  # noqa: F811
    with place.opening() as store:
        store.edit(place.shared, "expired", notification_key="Sol", status="review")
    with place.opening(ATLAS) as store:
        result = registry.edit(store, command(place, "extend", 2, expires_at="2030-01-01T01:00:00Z"))
        assert result["status"] == "active" and result["remaining_users"] == 1
        current = store.get(c.Resource, place.shared.id)
        assert current.notification_key is None and current.expires_at
        registry.edit(store, command(place, "extend", 3, expires_at=None))
        registry.edit(store, command(place, "transfer", 4, to=NOVA))
        saved = store.get(c.Resource, current.id)
        assert saved.owner == NOVA and saved.expires_at is None
        assert store.get(c.Workspace, place.place.id) == place.place
        assert {u.agent_id for u in store.all(c.Use) if not u.ended_at} == {ATLAS}


def test_release_shared(place):  # noqa: F811
    with place.opening(NOVA) as store:
        registry.edit(store, command(place, "use", session_id="Nova"))
    with place.opening(ATLAS) as store:
        data = command(place, "release", 2, reason="Vega")
        preview = registry.edit(Preview(store), data)
        assert store.get(c.Workspace, place.place.id) == place.place
        assert registry.edit(store, data) == preview
        assert preview["remaining_users"] == 1 and preview["status"] == "active"
        assert store.get(c.Resource, place.shared.id).owner == ATLAS
        assert not store.get(c.Workspace, place.place.id).shared
    with pytest.raises(HTTPException) as error, place.opening(ATLAS) as store:
        registry.edit(store, command(place, "release", 3, reason="Sol"))
    assert error.value.status_code == 409
    with place.opening(NOVA) as store:
        registry.edit(store, command(place, "stop_use", 3, session_id="Nova"))
    with place.opening(ATLAS) as store:
        result = registry.edit(store, command(place, "release", 4, reason="Sol"))
        assert result["remaining_users"] == 0 and result["status"] == "released"
    with place.opening() as store:
        assert any(e.object_id == place.shared.id and "Sol" in e.reason for e in store.events())


@pytest.mark.parametrize("changes", [{"expected_version": 2}, {"reason": " "}, {"session_id": "Sol"},
                                     {"action": "transfer", "to": "Sol"}, {"action": "extend"}])
def test_refused(place, changes):  # noqa: F811
    with pytest.raises(HTTPException), place.opening(ATLAS) as store:
        registry.edit(store, command(place, "release", reason="Sol") | changes)
    with place.opening() as store:
        assert store.get(c.Resource, place.shared.id) == place.shared


@pytest.mark.parametrize("action", ["transfer", "release"])
def test_managed_writer(place, action):  # noqa: F811
    with pytest.raises(HTTPException) as error, place.opening(ATLAS) as store:
        change = command(place, action, resource_id=place.place.owned[0], to=NOVA, reason="Sol")
        registry.edit(store, change)
    assert error.value.status_code == 409
    with place.opening(ATLAS) as store:
        registry.edit(store, place.data)
    with place.opening() as store:
        store.add(c.Observation, "input", source="cli", at=c.timestamp(), fact="operator_input", external_id=place.old.id)
    with pytest.raises(HTTPException) as error, place.opening(ATLAS) as store:
        registry.edit(store, change)
    assert error.value.status_code == 409 and "reconciliation_required" in str(error.value.detail)
    with place.opening(ATLAS) as store:
        registry.edit(store, place.data | {"expected_version": 2})
    with place.opening(ATLAS) as store:
        assert registry.edit(store, change)["version"] == 2


def test_authority_and_users(place):  # noqa: F811
    data = command(place, "transfer", to=NOVA, session_id="Nova")
    with pytest.raises(HTTPException) as error, place.opening(NOVA) as store:
        registry.edit(store, data)
    assert error.value.status_code == 403
    with place.opening() as store:
        result = registry.edit(store, data)
        assert result["remaining_users"] == 1
        assert store.get(c.Resource, place.shared.id).owner == NOVA
    with pytest.raises(HTTPException) as error, place.opening(ATLAS) as store:
        registry.edit(store, command(place, "extend", 2, expires_at=None))
    assert error.value.status_code == 403
