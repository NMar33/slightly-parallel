"""The operator can re-enable Registry and see the actual pinned role version."""
from backend import app_settings
from backend.agent_roles import SETTING
from tests.test_agentops_commands import page, post  # noqa: F401
from tests.test_agentops_org import ATLAS, world  # noqa: F401


def test_catalog(page, world):  # noqa: F811
    for index, registry in enumerate([True, False, True]):
        data = post(page, "ops_read", "current").json()
        assert data["registry"] is (index == 1)
        registered = ["register", "create_branch"] if index == 1 else []
        assert data["actions"]["project"]["allowed"] == ["ops_config", *registered]
        versions = [row["version"] for row in data["objects"] if row["type"] == "ProjectSettings"]
        assert versions == ([index] if index else [])
        assert post(page, "ops_config", f"Sol{index}", settings={"registry": registry},
                    expected_version=index or None).is_success
    app_settings.save(world.data_root, {SETTING: True})
    data = post(page, "ops_read", "empty").json()
    assert {"catalog", "preview_access"} <= set(data["actions"]["project"]["allowed"])
    assert any(row.get("builtin") for row in data["objects"])
    role = post(page, "ops_access", "new", catalog={"name": "Sol", "fields": {"model": "Nova"}}).json()
    assert post(page, "ops_access", "bind", role_id=role["role_id"], to=ATLAS, overrides={"count": 0, "name": "Astra"}).is_success
    assert post(page, "ops_access", "edit", catalog={"role_id": role["role_id"], "name": "Vega", "fields": {"model": "Vega"}},
                expected_version=1).is_success
    rows = post(page, "ops_read", "read").json()["objects"]
    seat = next(r for r in rows if r["type"] == "AgentRole")
    assert seat["role_name"] == "Vega"
    assert seat["role_version"] == 2
    assert seat["effective"] == {"model": "Vega", "count": 0}
    assert seat["sources"] == {"model": "role", "count": "agent"}
    for preview in (True, False):
        refusal = post(page, "ops_access", "pin", role_id=role["role_id"], to=ATLAS,
                       expected_version=1, expected_role_version=1, preview=preview)
        assert refusal.status_code == 409 and refusal.json()["code"] == "version_conflict"
        assert refusal.json()["version"] == 2 and refusal.json()["changed"] == ["updated"]
    assert post(page, "ops_access", "pin", role_id=role["role_id"], to=ATLAS,
                expected_version=1).is_success
