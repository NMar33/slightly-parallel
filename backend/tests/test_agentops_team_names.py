"""Two live teams of one project never share a name. An archived one gives its name up."""
import pytest
from fastapi import HTTPException

from backend import app_settings
from backend.agent_roles import SETTING
from tests.test_agentops_org import world  # noqa: F401
from tests.test_agentops_requests import call


@pytest.fixture(autouse=True)
def team_mode(world):  # noqa: F811
    app_settings.save(world.data_root, {SETTING: True})


def refused(view, key, **body):
    with pytest.raises(HTTPException) as caught:
        call(view, "ops_graph", key, **body)
    return caught.value.status_code


def test_a_second_live_team_of_the_name_is_refused(world):  # noqa: F811
    first = call(world, "ops_graph", "one", name="AgentOps")
    assert refused(world, "two", name=" agentops ") == 409
    call(world, "ops_team", "pause", action="pause", team_id=first["team_id"], expected_version=1)
    assert refused(world, "three", name="AgentOps") == 409
    call(world, "ops_team", "archive", action="archive", team_id=first["team_id"], expected_version=2)
    assert call(world, "ops_graph", "four", name="AgentOps")["team_id"] != first["team_id"]


def test_a_rename_into_a_taken_name_is_refused_and_its_own_is_not(world):  # noqa: F811
    call(world, "ops_graph", "one", name="Atlas")
    other = call(world, "ops_graph", "two", name="Vega")["team_id"]
    assert refused(world, "three", team_id=other, expected_version=1, name="atlas") == 409
    assert call(world, "ops_graph", "four", team_id=other, expected_version=1, name="VEGA")["version"] == 2
