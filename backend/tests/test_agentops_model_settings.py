"""Model preferences are explicit, versioned and separate from launch permissions."""
import json

import pytest
from fastapi import HTTPException

from backend import agent_roles, app_settings
from backend.agentops import commands
from backend.agentops import contract as c
from backend.agentops.store import Store
from tests.test_agentops_org import ATLAS, world  # noqa: F401


def test_model_settings(world):  # noqa: F811
    root = world.data_root
    config = {"project": "app", "request_id": "Atlas", "settings": {
        "tiers": {"Sol": {"cli": "codex", "model": "Vega:Nova", "reasoning": False},
                  "Astra": {"cli": "codex", "model": "Vega", "reasoning": 0}},
        "model_defaults": {"tier": "Sol", "reasoning": False}}}
    with pytest.raises(HTTPException):
        commands.run(world, "operator", "ops_config", config)
    app_settings.save(root, {agent_roles.SETTING: True})
    with pytest.raises(HTTPException):
        commands.run(world, ATLAS, "ops_config", config | {"session_id": "Atlas"})
    saved = commands.run(world, "operator", "ops_config", config)
    graph = {"project": "app", "request_id": "Nova", "name": "Atlas",
             "model_defaults": {"model": "", "reasoning": 0}}
    with pytest.raises(HTTPException):
        commands.run(world, ATLAS, "ops_graph", graph | {"session_id": "Atlas"})
    result = commands.run(world, "operator", "ops_graph", graph)
    for value in ("-Nova", "Vega ","V" * 81):
        with pytest.raises(HTTPException):
            commands.run(world, "operator", "ops_graph", graph | {
                "request_id": "Astra", "model_defaults": {"tier": value}})
    folder = root / "agentops"
    team = json.loads((folder / "teams.json").read_text())[result["team_id"]][-1]
    assert team["model_defaults"]["model"] == "" and type(team["model_defaults"]["reasoning"]) is int
    with Store.open(root, "operator", world) as store:
        settings = store.get(c.ProjectSettings, saved["id"])
        assert settings.model_defaults["reasoning"] is False and "model" not in settings.model_defaults
        assert settings.tiers["Sol"]["reasoning"] is False and type(settings.tiers["Astra"]["reasoning"]) is int
        assert settings.tiers["Sol"]["model"] == "Vega:Nova" and not store.all(c.Grant)
