"""Setup leaves an unreadable Codex config in the operator's hands."""
from pathlib import Path

import pytest

from backend import file_safety
from backend.routers import setup

OWNED = (
    b'notify = ["python3", "codex-capture.py"]\r\n'
    b'[mcp_servers.slightly-parallel]\r\ncommand = "old"\r\n'
)
DAMAGED = OWNED + b'[features\r\nkeep_me = true\r\n'


@pytest.fixture()
def config_paths(tmp_path, monkeypatch):
    codex_home = tmp_path / "scratch-codex"
    codex_home.mkdir()
    config = codex_home / "config.toml"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", config)
    project = tmp_path / "project"
    project.mkdir()
    return config, project


def setup_request(client, project, action, dry_run=False):
    if action == "rewire":
        return client.post("/api/setup/integrate", json={
            "project_code": "example", "project_dir": str(project),
            "write_codex_hooks": True, "dry_run": dry_run,
        })
    return client.post("/api/setup/codex", json={"action": action, "dry_run": dry_run})


@pytest.mark.parametrize("contents", [
    b'model = "my-choice"\n[features]\nmy_feature =\n',
    DAMAGED,
    OWNED + b'["features]\nkeep_me = true\n',
    b'raw = "\xff"\n',
])
def test_status_reports_unreadable_codex_config(client, config_paths, contents):
    config, _ = config_paths
    config.write_bytes(contents)
    status = client.get("/api/setup/info").json()["codex"]
    assert (status["state"], status["config"]) == ("unreadable", str(config))
    assert str(config) in status["error"]
    assert config.read_bytes() == contents


@pytest.mark.parametrize("action", ["install", "remove", "rewire"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_setup_refuses_to_edit_unreadable_codex_config(client, config_paths, action, dry_run):
    config, project = config_paths
    config.write_bytes(DAMAGED)
    response = setup_request(client, project, action, dry_run)
    assert config.read_bytes() == DAMAGED
    assert response.status_code == 422
    assert str(config) in response.json()["detail"]
    assert list(config.parent.iterdir()) == [config]
    assert list(project.iterdir()) == []


@pytest.mark.parametrize("action", ["install", "remove", "rewire"])
@pytest.mark.parametrize(("edited", "status"), [
    pytest.param(DAMAGED, 422, id="damaged"),
    pytest.param(OWNED + b'[features]\r\nkeep_me = true\r\n', 409, id="readable"),
])
def test_codex_config_edit_during_staging_survives(client, config_paths, monkeypatch, action, edited, status):
    config, project = config_paths
    config.write_bytes(OWNED)
    original_chmod = file_safety.os.chmod
    staged = []

    def edit_while_staging(path, mode):
        original_chmod(path, mode)
        target = Path(path)
        if target.parent == config.parent and target.name.startswith(f".{config.name}."):
            staged.append(target)
            config.write_bytes(edited)

    monkeypatch.setattr(file_safety.os, "chmod", edit_while_staging)
    response = setup_request(client, project, action)
    assert len(staged) == 1
    assert config.read_bytes() == edited
    assert response.status_code == status
    assert str(config) in response.json()["detail"]
    assert list(config.parent.iterdir()) == [config]
