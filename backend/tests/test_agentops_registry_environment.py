"""A shared environment is a record, not a command or a path to inspect."""
import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, registry, workspace
from backend.agentops.preview import Preview
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_registry_transfer import place  # noqa: F401

REGISTER = dict(action="register", project="app", session_id="Nova", kind="environment",
                address="Sol", purpose="Vega", expires_at=None)


def test_registration_and_sharing(place, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workspace, "git", lambda *_: pytest.fail("unexpected Git"))
    monkeypatch.setattr(workspace, "checked", lambda *_: pytest.fail("unexpected filesystem probe"))
    with place.opening(NOVA) as store:
        registry.edit(Preview(store), REGISTER)
        assert len(store.all(c.Resource)) == 3
        first = registry.edit(store, REGISTER)
    with place.opening(NOVA) as store:
        assert registry.edit(store, REGISTER) == first
        resource = store.get(c.Resource, first["resource_id"])
        assert resource.owner == NOVA and resource.expires_at is None
        assert len([u for u in store.all(c.Use) if u.resource_id == resource.id]) == 1
    with pytest.raises(HTTPException) as error, place.opening(ATLAS) as store:
        registry.edit(store, REGISTER | {"session_id": "Atlas"})
    detail = vars(error.value)["detail"]
    assert isinstance(detail, dict)
    assert error.value.status_code == 409 and detail["owner_id"] == NOVA
    data = dict(action="use", resource_id=resource.id, project="app", session_id="Atlas",
                expected_version=1, workspace_id=place.place.id)
    with place.opening(ATLAS) as store:
        joined = registry.edit(store, data)
        repeat = data | {"workspace_id": f" {place.place.id} ", "expected_version": joined["version"]}
        assert registry.edit(store, repeat) == joined
        folder = store.get(c.Workspace, place.place.id)
        assert folder.shared == [place.shared.id, resource.id] and folder.writer_id == ATLAS
    with pytest.raises(HTTPException) as error, place.opening(ATLAS) as store:
        registry.edit(store, data | {"action": "stop_use"})
    detail = vars(error.value)["detail"]
    assert isinstance(detail, dict)
    assert detail["code"] == "version_conflict"
    with place.opening(ATLAS) as store:
        ended = registry.edit(store, data | {"action": "stop_use", "expected_version": joined["version"]})
        assert store.get(c.Use, ended["use_id"]).ended_at
        assert store.get(c.Workspace, folder.id).shared == [place.shared.id]
        assert store.get(c.Resource, resource.id).owner == NOVA


@pytest.mark.parametrize("changes", [{"to": ATLAS}, {"session_id": "Sol"}, {"purpose": " "}, {"kind": "branch"}])
def test_refused_registration(place, changes):  # noqa: F811
    with pytest.raises(HTTPException), place.opening(NOVA) as store:
        registry.edit(store, REGISTER | changes)
    with place.opening() as store:
        assert len(store.all(c.Resource)) == 3


def test_operator_and_hidden_owner(place, monkeypatch):  # noqa: F811
    from backend.agentops import access

    with place.opening() as store:
        registry.edit(store, REGISTER | {"to": ATLAS})
    current = access.member
    monkeypatch.setattr(access, "member", lambda v, a, p: None if a == ATLAS else current(v, a, p))
    with pytest.raises(HTTPException) as error, place.opening(NOVA) as store:
        registry.edit(store, REGISTER)
    assert error.value.status_code == 409 and "owner_id" not in error.value.detail


def test_disabled_registry(place):  # noqa: F811
    with place.opening() as store:
        store.edit(store.all(c.ProjectSettings)[0], "configured", registry=False)
    with pytest.raises(HTTPException) as error, place.opening(NOVA) as store:
        registry.edit(store, REGISTER)
    detail = vars(error.value)["detail"]
    assert isinstance(detail, dict)
    assert detail["code"] == "team_stopped"


def test_cannot_attach_to_another_session(place):  # noqa: F811
    with place.opening() as store:
        store.edit(place.old, "changed", session_ref="Sol")
    with pytest.raises(HTTPException) as error, place.opening(ATLAS) as store:
        registry.edit(store, dict(action="use", resource_id=place.shared.id, project="app",
                                  session_id="Atlas", expected_version=1, workspace_id=place.place.id))
    assert error.value.status_code == 403
