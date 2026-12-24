"""Setup endpoints: writing the integration block into target projects."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import setup_commands
from backend.csvio import read_rows
from backend.hookshared import statusline_key, statusline_then_path
from backend.routers.setup import BEGIN_MARK, BRIDGE_LINE, END_MARK
from backend.server import create_app


@pytest.fixture()
def env(tmp_path: Path):
    data_root = tmp_path / "data"
    data_root.mkdir()
    project_dir = tmp_path / "my-app"
    project_dir.mkdir()
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        yield client, data_root, project_dir


def _integrate(client: TestClient, project_dir: Path, **overrides) -> dict:
    body = {
        "project_code": "my-app",
        "project_dir": str(project_dir),
        **overrides,
    }
    r = client.post("/api/setup/integrate", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_integrate_creates_agents_and_bridge(env) -> None:
    client, data_root, project_dir = env
    out = _integrate(client, project_dir)

    agents = (project_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert BEGIN_MARK in agents and END_MARK in agents
    assert "Project code: `my-app`" in agents
    assert "SLIGHTLY-PARALLEL.md" in agents

    claude = (project_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert BRIDGE_LINE in claude

    actions = {Path(r["file"]).name: r["action"] for r in out["results"]}
    assert actions == {
        "AGENTS.md": "created",
        "CLAUDE.md": "created",
        "settings.local.json": "created",
        ".mcp.json": "created",
    }

    # The capture hooks were installed alongside the block.
    hooks = json.loads(
        (project_dir / ".claude" / "settings.local.json").read_text(
            encoding="utf-8"
        )
    )["hooks"]
    for event in ("UserPromptSubmit", "Stop"):
        commands = [
            h["command"] for e in hooks[event] for h in e["hooks"]
        ]
        assert any("claude-code-capture.py" in c for c in commands)
        assert any("--project my-app" in c for c in commands)

    # Project folder materialized; integration recorded.
    assert (data_root / "projects" / "my-app").is_dir()
    info = client.get("/api/setup/info").json()
    assert info["integrations"][0]["project"] == "my-app"
    assert info["integrations"][0]["status"] == "fresh"


def test_work_stamp_ignores_only_untracked_files_created_by_setup(env, tmp_path, monkeypatch) -> None:
    import subprocess

    from backend import gitwork
    from backend.routers import setup as setup_router
    from tests.conftest import git_env, git_repo
    from tests.test_gitwork import _capture

    client, data_root, project_dir = env
    git_repo(project_dir)
    excludes = tmp_path / "empty-git-excludes"
    excludes.touch()
    subprocess.run(["git", "config", "core.excludesFile", str(excludes)], cwd=project_dir, check=True)
    subprocess.run(["git", "commit", "-qm", "Initial", "--allow-empty"],
                   cwd=project_dir, check=True, env=git_env())
    monkeypatch.setattr(setup_router, "CODEX_CONFIG_PATH", tmp_path / "codex-config.toml")
    setup = _integrate(client, project_dir, write_codex_hooks=True, write_cursor_hooks=True, write_opencode_plugin=True)

    editable = (".codex/rules.md", ".cursor/policy.md", ".opencode/plugin/own.js",
                "docs/AGENTS.md", "src/new file.txt")
    for name in editable:
        path = project_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("User work.\n", encoding="utf-8")

    def status() -> bytes:
        return subprocess.check_output(["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                                       cwd=project_dir)

    before = status()
    stamp = _capture.work_stamp(str(project_dir / "src"))
    assert stamp is not None
    assert {f["path"] for f in stamp["dirty"]["paths"]} == set(editable)
    assert stamp["dirty"]["files"] == stamp["dirty"]["add"] == len(editable)
    assert status() == before

    # Existing chats already contain the full dirty tree in their stamps.
    cap = _capture.TurnCapture(data_root, "my-app", "cc-1234")
    cap.note_origin("claude-code", "full-session", str(project_dir / "src"))
    paths = [Path(item["file"]) for item in setup["results"]]
    generated = [path.relative_to(project_dir).as_posix() for path in paths if path.is_relative_to(project_dir)]
    legacy = [{"path": name, "new": True, "add": 1, "del": 0} for name in (*generated, *editable)]
    (cap.folder / "work.jsonl").write_text(json.dumps({
        "turn": 1, "dirty": {"files": len(legacy), "add": len(legacy), "del": 0, "paths": legacy},
    }) + "\n", encoding="utf-8")
    work, _ = gitwork.session_work(cap.chat_path, "2609-01", "10:01", [{"n": 1, "at": "10:00"}])
    assert work[0] is not None
    assert work[0]["uncommitted"] == {
        "files_n": len(editable), "add": len(editable), "del": 0,
        "paths": [item for item in legacy if item["path"] in editable],
    }

    subprocess.run(["git", "add", "CLAUDE.md"], cwd=project_dir, check=True)
    tracked = _capture.work_stamp(str(project_dir))
    assert tracked is not None
    assert {f["path"] for f in tracked["dirty"]["paths"]} == {*editable, "CLAUDE.md"}

    def change_config(name, edit):
        path = project_dir / name
        obj = json.loads(path.read_text(encoding="utf-8"))
        edit(obj)
        path.write_text(json.dumps(obj), encoding="utf-8")

    local_settings = project_dir / ".claude/settings.local.json"
    setup_settings = local_settings.read_bytes()
    change_config(".claude/settings.local.json", lambda obj: obj["statusLine"].update(command="echo own status"))
    status_line = _capture.work_stamp(str(project_dir))
    assert status_line is not None
    assert ".claude/settings.local.json" in {f["path"] for f in status_line["dirty"]["paths"]}
    local_settings.write_bytes(setup_settings)

    change_config(".claude/settings.local.json", lambda obj: obj["hooks"]["Stop"][0]["hooks"].append(
        {"type": "command", "command": "echo own work"}))
    change_config(".mcp.json", lambda obj: obj["mcpServers"]["slightly-parallel"]["env"].update(EXTRA="owned"))
    change_config("opencode.json", lambda obj: obj["permission"].update(edit="ask"))
    change_config(".cursor/hooks.json", lambda obj: obj["hooks"]["stop"][0].update(command="echo own work"))
    plugin = project_dir / ".opencode/plugin/slightly-parallel.js"
    with plugin.open("a", encoding="utf-8") as stream:
        stream.write("\nexport const own = 1;\n")
    agents = project_dir / "AGENTS.md"
    agents.write_text(agents.read_text(encoding="utf-8").replace(
        END_MARK, "## Manual checklist\n\n- Keep the API stable.\n" + END_MARK), encoding="utf-8")
    mixed = {".claude/settings.local.json", ".mcp.json", "opencode.json", ".cursor/hooks.json",
             ".opencode/plugin/slightly-parallel.js", "AGENTS.md"}
    # Touched files have a line each; a folder outside git is one otherwise.
    current = _capture.work_stamp(str(project_dir), touched=[*editable, *mixed])
    assert current is not None
    assert {f["path"] for f in current["dirty"]["paths"]} == {*editable, *mixed, "CLAUDE.md"}
    folded = _capture.work_stamp(str(project_dir))
    assert folded is not None and folded["dirty"]["files"] == current["dirty"]["files"]
    assert {f["path"]: f["n"] for f in folded["dirty"]["paths"] if "n" in f} == {".cursor/": 2, ".opencode/": 2}
    work, _ = gitwork.session_work(cap.chat_path, "2609-01", "10:01", [{"n": 1, "at": "10:00"}])
    assert work[0] is not None
    assert {f["path"] for f in work[0]["uncommitted"]["paths"]} == {*editable, *mixed}



@pytest.mark.parametrize("write_mcp", [False, True])
def test_opencode_watch_ignores_are_offered_not_written_without_explicit_consent(env, write_mcp):
    from backend.setup_work import OPENCODE_WATCH_IGNORES

    client, data_root, folder = env
    for name in ("wt-a", "wt-b", "wt-c", ".hidden"):
        (folder / ".worktrees" / name).mkdir(parents=True)
    outside = folder.parent / "outside-wt"
    outside.mkdir(exist_ok=True)
    try:
        os.symlink(outside, folder / ".worktrees" / "wt-link")
    except (OSError, NotImplementedError):
        pass

    preview = _integrate(client, folder, write_opencode_plugin=True, write_mcp=write_mcp, dry_run=True)
    offer = preview.get("opencode_watch_offer")
    assert offer is not None
    assert offer["worktrees"] == 3
    assert offer["patterns"] == list(OPENCODE_WATCH_IGNORES)
    assert json.loads(offer["content"])["watcher"]["ignore"] == list(OPENCODE_WATCH_IGNORES)
    assert not (folder / "opencode.json").exists()
    assert not (data_root / ".setup").exists()

    applied = _integrate(client, folder, write_opencode_plugin=True, write_mcp=write_mcp)
    assert applied.get("opencode_watch_offer") is not None
    assert applied["opencode_watch_offer"]["worktrees"] == 3
    assert not (data_root / ".setup").exists()
    path = folder / "opencode.json"
    if write_mcp:
        assert "watcher" not in json.loads(path.read_text(encoding="utf-8"))
    else:
        assert not path.exists()


def test_opencode_watch_offer_omitted_below_threshold(env):
    client, _, folder = env
    (folder / ".worktrees" / "only-one").mkdir(parents=True)
    res = _integrate(client, folder, write_opencode_plugin=True, write_mcp=False)
    assert "opencode_watch_offer" not in res
    assert not (folder / "opencode.json").exists()


@pytest.mark.parametrize("write_mcp", [False, True])
def test_opencode_watch_ignores_consent_preserves_user_settings_on_refresh_and_disconnect(env, write_mcp):
    client, data_root, folder = env
    path = folder / "opencode.json"
    original = {"model": "local/example", "watcher": {"ignore": ["my-output/**", ".worktrees/**"]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    opts = {"write_opencode_plugin": True, "write_mcp": write_mcp, "write_opencode_watch_ignores": True}

    def setup_config(**flags):
        result = _integrate(client, folder, **opts, **flags)
        assert "opencode_watch_offer" not in result
        return next(item for item in result["results"] if item["file"] == str(path))

    preview = setup_config(dry_run=True)
    assert json.loads(path.read_text(encoding="utf-8")) == original
    assert not (data_root / ".setup").exists()
    assert setup_config() == preview
    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["watcher"]["ignore"] == [
        "my-output/**", ".worktrees/**", ".worktrees", "**/node_modules/**", "**/.venv/**", "**/dist/**",
    ]
    assert ("mcp" in config) is write_mcp
    assert setup_config()["action"] == "unchanged"
    # Even with nested worktrees, no offer appears once defaults are already present.
    for name in ("w1", "w2"):
        (folder / ".worktrees" / name).mkdir(parents=True)
    after = _integrate(client, folder, write_opencode_plugin=True, write_mcp=write_mcp)
    assert "opencode_watch_offer" not in after

    config["watcher"]["ignore"].append("later/**")
    path.write_text(json.dumps(config), encoding="utf-8")
    response = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)})
    assert response.status_code == 200, response.text
    original["watcher"]["ignore"].append("later/**")
    assert json.loads(path.read_text(encoding="utf-8")) == original
    assert not list((data_root / ".setup" / "opencode-watcher").glob("*.json"))


def test_opencode_two_step_consent_then_disconnect_removes_setup_only_file(env):
    client, data_root, folder = env
    path = folder / "opencode.json"
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=True)
    assert path.exists() and "watcher" not in json.loads(path.read_text(encoding="utf-8"))
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=True, write_opencode_watch_ignores=True)
    assert "watcher" in json.loads(path.read_text(encoding="utf-8"))
    client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)}).raise_for_status()
    assert not path.exists()
    assert not list((data_root / ".setup" / "opencode-watcher").glob("*.json"))


def test_opencode_only_config_is_owned_until_the_project_adds_its_own_watch(env):
    from backend.setup_work import is_setup_artifact

    client, _, folder = env
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    path = folder / "opencode.json"
    assert is_setup_artifact(folder, path.name)
    config = json.loads(path.read_text(encoding="utf-8"))
    config["watcher"]["ignore"].append("user/**")
    path.write_text(json.dumps(config), encoding="utf-8")
    assert not is_setup_artifact(folder, path.name)
    client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)}).raise_for_status()
    assert json.loads(path.read_text(encoding="utf-8")) == {"watcher": {"ignore": ["user/**"]}}


@pytest.mark.parametrize("preexisting", [True, False])
@pytest.mark.parametrize("mcp", [True, False])
def test_opencode_disconnect_preserves_a_preexisting_empty_config(env, preexisting, mcp):
    client, _, folder = env
    path = folder / "opencode.json"
    if preexisting:
        path.write_text("{}\n", encoding="utf-8")
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=mcp, write_opencode_watch_ignores=True)
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=mcp, write_opencode_watch_ignores=True)
    client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)}).raise_for_status()
    assert path.exists() == preexisting
    if preexisting:
        assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_opencode_receipt_without_file_provenance_keeps_the_file(env):
    client, data_root, folder = env
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    receipt, = (data_root / ".setup" / "opencode-watcher").glob("*.json")
    owned = json.loads(receipt.read_text(encoding="utf-8"))
    del owned["had_file"]
    receipt.write_text(json.dumps(owned), encoding="utf-8")
    response = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)})
    assert response.json()["mcp"] == "updated"
    assert json.loads((folder / "opencode.json").read_text(encoding="utf-8")) == {}


@pytest.mark.parametrize("bad_value", ["true", "false", 1, 0, None, [], {}])
def test_opencode_watch_rejects_non_bool_consent_before_any_writes(env, bad_value):
    client, data_root, folder = env
    response = client.post(
        "/api/setup/integrate",
        json={
            "project_code": "my-app",
            "project_dir": str(folder),
            "write_opencode_plugin": True,
            "write_opencode_watch_ignores": bad_value,
        },
    )
    assert response.status_code == 422
    assert "write_opencode_watch_ignores" in response.text
    assert list(folder.iterdir()) == []
    assert not (data_root / ".setup").exists()


def test_opencode_rejects_invalid_watch_list_and_symlink_before_writing_project_files(env):
    client, data_root, folder = env
    path = folder / "opencode.json"
    path.write_text('{"watcher":{"ignore":"personal"}}', encoding="utf-8")
    response = client.post(
        "/api/setup/integrate",
        json={
            "project_code": "my-app",
            "project_dir": str(folder),
            "write_opencode_plugin": True,
            "write_opencode_watch_ignores": True,
        },
    )
    assert response.status_code == 422 and "watcher.ignore" in response.text
    assert list(folder.iterdir()) == [path]
    assert path.read_text(encoding="utf-8") == '{"watcher":{"ignore":"personal"}}'
    assert not (data_root / ".setup").exists()

    # Without consent and without MCP, Setup does not touch or fail on custom opencode.json.
    for name in ("w1", "w2"):
        (folder / ".worktrees" / name).mkdir(parents=True)
    ok = _integrate(client, folder, write_opencode_plugin=True, write_mcp=False)
    assert "opencode_watch_offer" not in ok
    assert path.read_text(encoding="utf-8") == '{"watcher":{"ignore":"personal"}}'

    # Symlink opencode.json is refused before any project files are written.
    sym_folder = folder.parent / "sym-proj"
    sym_folder.mkdir()
    outside = folder.parent / "outside-opencode.json"
    outside.write_text("{}\n", encoding="utf-8")
    try:
        os.symlink(outside, sym_folder / "opencode.json")
    except (OSError, NotImplementedError):
        return
    sym_resp = client.post(
        "/api/setup/integrate",
        json={
            "project_code": "sym-app",
            "project_dir": str(sym_folder),
            "write_opencode_plugin": True,
            "write_opencode_watch_ignores": True,
        },
    )
    assert sym_resp.status_code == 422 and "symlink" in sym_resp.text
    assert [p.name for p in sym_folder.iterdir()] == ["opencode.json"]
    assert outside.read_text(encoding="utf-8") == "{}\n"


def test_opencode_watch_requires_opencode_plugin_before_any_writes(env):
    client, data_root, folder = env
    response = client.post(
        "/api/setup/integrate",
        json={
            "project_code": "my-app",
            "project_dir": str(folder),
            "write_opencode_plugin": False,
            "write_mcp": False,
            "write_opencode_watch_ignores": True,
        },
    )
    assert response.status_code == 422
    assert "write_opencode_plugin" in response.text
    assert list(folder.iterdir()) == []
    assert not (data_root / ".setup").exists()


def test_opencode_disconnect_does_not_reformat_config_when_sp_patterns_were_removed(env):
    client, data_root, folder = env
    path = folder / "opencode.json"
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    compact = '{"model":"x","watcher":{"ignore":["custom/**"]}}\n'
    path.write_text(compact, encoding="utf-8")
    response = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)})
    assert response.status_code == 200, response.text
    assert response.json()["mcp"] == "unchanged"
    assert path.read_text(encoding="utf-8") == compact
    assert not list((data_root / ".setup" / "opencode-watcher").glob("*.json"))


def test_opencode_stale_receipt_after_user_replaces_file_preserves_user_config_on_forget(env):
    """Deleting Setup's opencode.json and writing a user config with a subset
    of patterns must never be deleted or reformatted on disconnect."""
    client, data_root, folder = env
    path = folder / "opencode.json"
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    path.unlink()
    user_text = json.dumps({"watcher": {"ignore": [".worktrees/**"]}}, indent=4) + "\n"
    path.write_text(user_text, encoding="utf-8")

    response = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)})
    assert response.status_code == 200, response.text
    assert response.json()["mcp"] == "unchanged"
    assert path.exists()
    assert path.read_text(encoding="utf-8") == user_text
    assert not list((data_root / ".setup" / "opencode-watcher").glob("*.json"))


def test_opencode_user_rewritten_file_with_all_patterns_never_unlinked_on_forget(env):
    """Class guard: opencode.json is unlinked only when its bytes still match written_sha256."""
    from backend.setup_work import OPENCODE_WATCH_IGNORES

    client, _, folder = env
    path = folder / "opencode.json"
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    # User rewrites the file with 4-space indentation (different bytes from what Setup wrote).
    path.write_text(json.dumps({"watcher": {"ignore": list(OPENCODE_WATCH_IGNORES)}}, indent=4) + "\n", encoding="utf-8")

    response = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)})
    assert response.status_code == 200, response.text
    assert path.exists()
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_opencode_integrate_resets_stale_receipt_when_file_deleted_or_replaced(env):
    client, data_root, folder = env
    path = folder / "opencode.json"
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    assert list((data_root / ".setup" / "opencode-watcher").glob("*.json"))

    # A. Deleting opencode.json then running integrate without consent clears the stale receipt.
    path.unlink()
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False)
    assert not list((data_root / ".setup" / "opencode-watcher").glob("*.json"))

    # B. Re-consenting after user writes their own subset resets provenance to had_file=True.
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    path.unlink()
    path.write_text(json.dumps({"watcher": {"ignore": [".worktrees/**"]}}, indent=4) + "\n", encoding="utf-8")
    _integrate(client, folder, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    receipt, = (data_root / ".setup" / "opencode-watcher").glob("*.json")
    owned = json.loads(receipt.read_text(encoding="utf-8"))
    assert owned["had_file"] is True
    assert ".worktrees/**" not in owned["added"]
    client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(folder)}).raise_for_status()
    assert json.loads(path.read_text(encoding="utf-8")) == {"watcher": {"ignore": [".worktrees/**"]}}


def test_opencode_watch_detects_concurrent_external_edit_before_replace(env, monkeypatch):
    from backend.routers import setup as setup_router

    client, data_root, folder = env
    path = folder / "opencode.json"
    path.write_text('{"model":"v1"}\n', encoding="utf-8")
    orig_write = setup_router.write_in_place

    def _racy_write(target, text, *, before_replace=None):
        if Path(target) == path:
            path.write_text('{"model":"v2-external"}\n', encoding="utf-8")
        return orig_write(target, text, before_replace=before_replace)

    monkeypatch.setattr(setup_router, "write_in_place", _racy_write)
    resp = client.post(
        "/api/setup/integrate",
        json={
            "project_code": "my-app",
            "project_dir": str(folder),
            "write_agents": False,
            "write_claude_bridge": False,
            "write_claude_hooks": False,
            "write_opencode_plugin": True,
            "write_mcp": False,
            "write_opencode_watch_ignores": True,
        },
    )
    assert resp.status_code == 409
    assert json.loads(path.read_text(encoding="utf-8")) == {"model": "v2-external"}
    assert not (data_root / ".setup" / "opencode-watcher").exists()


def test_opencode_watch_ignores_respects_setup_phases(env, monkeypatch):
    """Phase 2 global-config failure leaves opencode.json and its watcher receipt
    untouched; Phase 4 failure on opencode.json records intent so forget cleans all."""
    from backend.routers import setup as setup_router

    client, data_root, base_folder = env
    real_write = setup_router.write_in_place

    # 1. Phase 2 global failure (Antigravity settings read-only) leaves project + receipt untouched.
    ag_settings = base_folder.parent / "ag-settings.json"
    monkeypatch.setattr(setup_router, "ANTIGRAVITY_SETTINGS_PATH", ag_settings)
    phase2_dir = base_folder.parent / "oc-phase2"
    phase2_dir.mkdir()

    def fail_ag(target, data, **kwargs):
        if Path(target) == ag_settings:
            raise PermissionError("ag settings read-only")
        return real_write(target, data, **kwargs)

    monkeypatch.setattr(setup_router, "write_in_place", fail_ag)
    r2 = client.post("/api/setup/integrate", json={
        "project_code": "oc-phase2", "project_dir": str(phase2_dir),
        "write_agents": True, "write_opencode_plugin": True, "write_mcp": True,
        "write_opencode_watch_ignores": True, "disable_antigravity_survey": True,
    })
    assert r2.status_code == 422
    assert list(phase2_dir.iterdir()) == []
    assert not (data_root / ".setup" / "opencode-watcher").exists()
    assert not (data_root / "integrations.csv").exists()
    assert not (data_root / ".setup-ops").exists()

    # 2. Phase 4 failure on opencode.json records intent with opencode.json; forget cleans all.
    phase4_dir = base_folder.parent / "oc-phase4"
    phase4_dir.mkdir()
    oc_path = (phase4_dir / "opencode.json").resolve()

    def fail_oc(target, data, **kwargs):
        if Path(target).resolve() == oc_path:
            raise PermissionError("opencode.json read-only")
        return real_write(target, data, **kwargs)

    monkeypatch.setattr(setup_router, "write_in_place", fail_oc)
    r4 = client.post("/api/setup/integrate", json={
        "project_code": "oc-phase4", "project_dir": str(phase4_dir),
        "write_agents": True, "write_opencode_plugin": True, "write_mcp": True,
        "write_opencode_watch_ignores": True,
    })
    assert r4.status_code == 422
    ops = list((data_root / ".setup-ops").glob("op_*.json"))
    assert len(ops) == 1
    intent = json.loads(ops[0].read_text(encoding="utf-8"))
    assert str(oc_path) in {str(Path(p).resolve()) for p in intent["files"]}

    monkeypatch.setattr(setup_router, "write_in_place", real_write)
    forgot = client.post("/api/setup/forget", json={"project_code": "oc-phase4", "path": str(phase4_dir)})
    assert forgot.status_code == 200, forgot.text
    assert list(phase4_dir.rglob("*")) == []
    assert not (data_root / ".setup-ops").exists()
    assert not list((data_root / ".setup" / "opencode-watcher").glob("*.json"))


def test_opencode_replace_failure_leaves_receipt_unchanged_and_forget_clears_folder(env, monkeypatch):
    """The watcher receipt is written only after replace_file succeeds: an OSError
    on replace_file (e.g. Windows file lock) leaves the receipt absent/unchanged,
    and /api/setup/forget leaves an initially empty project folder completely empty."""
    from backend import file_safety

    client, data_root, base_folder = env
    real_replace = file_safety.replace_file

    # 1. MCP-only opencode.json on an initially empty folder -> watch consent fails in
    #    replace_file after before_replace() -> no phantom receipt -> forget leaves folder empty.
    dir_a = base_folder.parent / "oc-replace-fail-a"
    dir_a.mkdir()
    oc_a = (dir_a / "opencode.json").resolve()
    _integrate(client, dir_a, write_opencode_plugin=True, write_mcp=True)
    assert oc_a.exists()
    assert not (data_root / ".setup" / "opencode-watcher").exists()

    def fail_replace_a(src, dst, *, before_replace=None):
        if Path(dst).resolve() == oc_a:
            if before_replace is not None:
                before_replace()
            raise PermissionError("simulated Windows sharing violation")
        return real_replace(src, dst, before_replace=before_replace)

    monkeypatch.setattr(file_safety, "replace_file", fail_replace_a)
    r_a = client.post("/api/setup/integrate", json={
        "project_code": "my-app", "project_dir": str(dir_a),
        "write_opencode_plugin": True, "write_mcp": True,
        "write_opencode_watch_ignores": True,
    })
    assert r_a.status_code == 422
    assert not (data_root / ".setup" / "opencode-watcher").exists()
    assert len(list((data_root / ".setup-ops").glob("op_*.json"))) == 1

    monkeypatch.setattr(file_safety, "replace_file", real_replace)
    forgot_a = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(dir_a)})
    assert forgot_a.status_code == 200, forgot_a.text
    assert list(dir_a.rglob("*")) == []
    assert not (data_root / ".setup-ops").exists()

    # 2. Existing valid receipt -> subsequent refresh fails in replace_file after before_replace()
    #    -> previous receipt stays untouched -> forget still removes SP's earlier patterns cleanly.
    dir_b = base_folder.parent / "oc-replace-fail-b"
    dir_b.mkdir()
    oc_b = (dir_b / "opencode.json").resolve()
    oc_b.write_text(json.dumps({"model": "keep", "watcher": {"ignore": ["custom/**"]}}, indent=2) + "\n", encoding="utf-8")
    _integrate(client, dir_b, write_opencode_plugin=True, write_mcp=False, write_opencode_watch_ignores=True)
    receipt_b, = (data_root / ".setup" / "opencode-watcher").glob("*.json")
    prior_receipt_bytes = receipt_b.read_bytes()

    def fail_replace_b(src, dst, *, before_replace=None):
        if Path(dst).resolve() == oc_b:
            if before_replace is not None:
                before_replace()
            raise PermissionError("simulated Windows sharing violation")
        return real_replace(src, dst, before_replace=before_replace)

    monkeypatch.setattr(file_safety, "replace_file", fail_replace_b)
    r_b = client.post("/api/setup/integrate", json={
        "project_code": "my-app", "project_dir": str(dir_b),
        "write_opencode_plugin": True, "write_mcp": True,
        "write_opencode_watch_ignores": False,
    })
    assert r_b.status_code == 422
    assert receipt_b.read_bytes() == prior_receipt_bytes

    monkeypatch.setattr(file_safety, "replace_file", real_replace)
    forgot_b = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(dir_b)})
    assert forgot_b.status_code == 200, forgot_b.text
    assert json.loads(oc_b.read_text(encoding="utf-8")) == {"model": "keep", "watcher": {"ignore": ["custom/**"]}}
    assert not (data_root / ".setup" / "opencode-watcher").exists()


def test_integrate_appends_without_touching_existing_content(env) -> None:
    client, _root, project_dir = env
    (project_dir / "AGENTS.md").write_text(
        "# My project\n\nOwn instructions here.\n", encoding="utf-8"
    )
    (project_dir / "CLAUDE.md").write_text("My claude notes\n", encoding="utf-8")

    _integrate(client, project_dir)

    agents = (project_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert agents.startswith("# My project")
    assert "Own instructions here." in agents
    assert BEGIN_MARK in agents

    claude = (project_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude.startswith("My claude notes")
    assert claude.rstrip().endswith(BRIDGE_LINE)


def test_reintegrate_updates_block_in_place(env) -> None:
    client, _root, project_dir = env
    _integrate(client, project_dir)
    first = (project_dir / "AGENTS.md").read_text(encoding="utf-8")

    out = _integrate(client, project_dir, notes="checkpoint before every commit")
    second = (project_dir / "AGENTS.md").read_text(encoding="utf-8")

    assert second.count(BEGIN_MARK) == 1  # replaced, not duplicated
    assert "checkpoint before every commit" in second
    assert first != second
    agents_action = next(
        r["action"] for r in out["results"] if r["file"].endswith("AGENTS.md")
    )
    assert agents_action == "updated"


def test_reintegrate_identical_is_unchanged(env) -> None:
    client, _root, project_dir = env
    _integrate(client, project_dir)
    out = _integrate(client, project_dir)
    assert all(r["action"] == "unchanged" for r in out["results"])


@pytest.mark.parametrize("boundary", ["registry", "statusline-sidecar"])
def test_setup_can_retry_after_project_files_were_published(env, tmp_path, boundary):
    client, data_root, project_dir = env
    settings_path = project_dir / ".claude/settings.local.json"
    own = {"type": "command", "command": "echo local status"}
    side = data_root / ".usage/statusline-then" / f"{statusline_key(project_dir)}.json"
    if boundary == "statusline-sidecar":
        settings_path.parent.mkdir()
        settings_path.write_text(json.dumps({"statusLine": own}), encoding="utf-8")
        _integrate(client, project_dir)
        assert side.is_file()
    ready = tmp_path / "after-project-files"
    settings = client.app.state.settings
    interrupted = """
import sys
from pathlib import Path
from types import SimpleNamespace

from backend.db import ViewStore
from backend.routers import setup

root, project, ready, boundary, side, host, port = sys.argv[1:]
root, ready, side = Path(root), Path(ready), Path(side)
append, unlink = setup.append_if_absent, Path.unlink


def pause():
    ready.touch()
    sys.stdin.buffer.read()
    raise AssertionError("interrupted setup was released")


def stop_before_registry(path, *args, **kwargs):
    if boundary == "registry" and path.name == "integrations.csv":
        pause()
    return append(path, *args, **kwargs)


def stop_before_unlink(path, *args, **kwargs):
    if boundary == "statusline-sidecar" and path == side:
        pause()
    return unlink(path, *args, **kwargs)


setup.append_if_absent = stop_before_registry
Path.unlink = stop_before_unlink
settings = SimpleNamespace(data_root=root, host=host, port=int(port))
request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
setup.integrate(request, {"project_code": "my-app", "project_dir": project,
                          "write_claude_statusline": False}, ViewStore(data_root=root))
"""
    command = [sys.executable, "-c", interrupted, str(data_root), str(project_dir),
               str(ready), boundary, str(side), settings.host, str(settings.port)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 15
            while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists() and process.poll() is None
        finally:
            process.kill()
            process.communicate(timeout=10)

    _integrate(client, project_dir, write_claude_statusline=False)
    assert (project_dir / "AGENTS.md").read_text(encoding="utf-8").count(BEGIN_MARK) == 1
    assert (project_dir / "CLAUDE.md").read_text(encoding="utf-8").count(BRIDGE_LINE) == 1
    assert [row["statusline"] for row in read_rows(data_root / "integrations.csv")] == ["off"]
    if boundary == "statusline-sidecar":
        assert json.loads(settings_path.read_text(encoding="utf-8"))["statusLine"] == own
        assert not side.exists()


def test_dry_run_touches_nothing(env) -> None:
    client, data_root, project_dir = env
    out = _integrate(client, project_dir, dry_run=True)
    assert out["dry_run"] is True
    assert not (project_dir / "AGENTS.md").exists()
    assert not (project_dir / "CLAUDE.md").exists()
    assert not (data_root / "integrations.csv").exists()
    # Preview content is still returned.
    assert any(BEGIN_MARK in r["content"] for r in out["results"])


@pytest.mark.parametrize("code", ["con", "nul", "aux", "prn", "com1", "lpt9", "nul-", "con_"])
def test_a_windows_device_name_is_refused_as_a_project_code(env, code) -> None:
    """``projects/con`` cannot be made on Windows and ``nul`` swallows writes:
    refused on every system, before any folder or file is made (round 5)."""
    client, root, project_dir = env
    r = client.post("/api/setup/integrate", json={"project_code": code, "project_dir": str(project_dir)})
    if code.rstrip("-_") != code:
        assert r.status_code == 200, r.text   # con_ and nul- are ordinary names
        return
    assert r.status_code == 422 and "Windows keeps for a device" in r.json()["detail"], r.text
    assert not (root / "projects" / code).exists()
    assert not (project_dir / "AGENTS.md").exists()


def test_validation_rejects_bad_inputs(env) -> None:
    client, _root, project_dir = env
    bad_code = client.post(
        "/api/setup/integrate",
        json={"project_code": "Bad Code!", "project_dir": str(project_dir)},
    )
    assert bad_code.status_code == 422

    missing_dir = client.post(
        "/api/setup/integrate",
        json={"project_code": "ok", "project_dir": str(project_dir / "nope")},
    )
    assert missing_dir.status_code == 422

    relative = client.post(
        "/api/setup/integrate",
        json={"project_code": "ok", "project_dir": "some/relative/path"},
    )
    assert relative.status_code == 422


def test_forget_removes_registry_entry_and_leaves_user_files(env) -> None:
    client, _root, project_dir = env
    (project_dir / "README.md").write_text("mine\n", encoding="utf-8")
    _integrate(client, project_dir)
    r = client.post(
        "/api/setup/forget",
        json={"project_code": "my-app", "path": str(project_dir)},
    )
    assert r.status_code == 200
    assert client.get("/api/setup/info").json()["integrations"] == []
    # Only what Setup wrote is undone; the user's files are untouched.
    assert (project_dir / "README.md").read_text(encoding="utf-8") == "mine\n"


def test_integrate_writes_opencode_plugin(env) -> None:
    client, _data_root, project_dir = env
    out = _integrate(client, project_dir, write_opencode_plugin=True)
    plugin = project_dir / ".opencode" / "plugin" / "slightly-parallel.js"
    assert plugin.exists()
    text = plugin.read_text(encoding="utf-8")
    assert 'project: "my-app"' in text
    assert "capture-cli.py" in text
    actions = {Path(r["file"]).name: r["action"] for r in out["results"]}
    assert actions["slightly-parallel.js"] == "created"

    # Re-integrating is idempotent.
    out2 = _integrate(client, project_dir, write_opencode_plugin=True)
    actions2 = {Path(r["file"]).name: r["action"] for r in out2["results"]}
    assert actions2["slightly-parallel.js"] == "unchanged"


def test_codex_install_remove_and_foreign_guard(
    env, tmp_path: Path, monkeypatch
) -> None:
    from backend.routers import setup as setup_router

    client, _data_root, _project_dir = env
    cfg = tmp_path / "codex-config.toml"
    monkeypatch.setattr(setup_router, "CODEX_CONFIG_PATH", cfg)

    # Fresh install creates the file with our notify line.
    r = client.post("/api/setup/codex", json={"action": "install"})
    assert r.status_code == 200
    assert r.json()["status"]["state"] == "installed"
    assert "codex-capture.py" in cfg.read_text(encoding="utf-8")

    # Reinstall is a no-op; other content is preserved on remove.
    cfg.write_text(
        'model = "o4"\n' + setup_router._codex_notify_line(_data_root) + "\n",
        encoding="utf-8",
    )
    r = client.post("/api/setup/codex", json={"action": "remove"})
    assert r.status_code == 200
    text = cfg.read_text(encoding="utf-8")
    assert "codex-capture.py" not in text
    assert 'model = "o4"' in text

    # A foreign notify entry is never overwritten.
    cfg.write_text('notify = ["osascript", "notify.scpt"]\n', encoding="utf-8")
    r = client.post("/api/setup/codex", json={"action": "install"})
    assert r.status_code == 409
    assert "osascript" in cfg.read_text(encoding="utf-8")


def test_integrate_reports_legacy_codex_notify_alongside_project_hooks(env, tmp_path, monkeypatch):
    from backend.routers import setup as setup_router

    client, data_root, project_dir = env
    cfg = tmp_path / "codex-config.toml"
    monkeypatch.setattr(setup_router, "CODEX_CONFIG_PATH", cfg)
    legacy = setup_router._codex_notify_line(data_root)
    cfg.write_text(legacy + "\n", encoding="utf-8")
    for dry_run in (True, False):
        result = _integrate(client, project_dir, write_codex_hooks=True, dry_run=dry_run)
        config = next(row for row in result["results"] if row["file"] == str(cfg))
        assert config["notice"] == "Legacy Codex notify is still configured globally. Project hooks capture this folder when available."
        assert legacy in cfg.read_text(encoding="utf-8")
        assert (project_dir / ".codex" / "hooks.json").exists() != dry_run


def test_adapter_verification_flags(env) -> None:
    client, data_root, _project_dir = env
    flags = client.get("/api/setup/info").json()["adapters"]
    assert flags == {
        "claude_verified": False,
        "opencode_verified": False,
        "codex_verified": False,
        "cursor_verified": False,
    }

    # First captured OpenCode agent flips its flag.
    folder = data_root / "projects" / "alpha" / "chats" / "oc-abc123"
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(
        json.dumps({"agent_id": "oc-abc123", "project": "alpha"}),
        encoding="utf-8",
    )
    (folder / "chat.md").write_text("## Turn 1 · 2026-08-14T10:00:00\n", encoding="utf-8")
    client.post("/api/setup/data-root", json={"path": str(data_root)})  # force rebuild? not needed
    flags = client.get("/api/setup/info").json()["adapters"]
    assert flags["opencode_verified"] is True
    assert flags["codex_verified"] is False


# ---------------------------------------------------------------------------
# Removing a project: disconnect (undo Setup's writes) vs delete data (trash)
# ---------------------------------------------------------------------------


def test_disconnect_undoes_every_file_setup_wrote(env) -> None:
    client, data_root, project_dir = env
    (project_dir / "AGENTS.md").write_text("# Mine\n\nkeep this\n", encoding="utf-8")
    (project_dir / "CLAUDE.md").write_text("# Notes\n", encoding="utf-8")
    _integrate(client, project_dir)
    assert BEGIN_MARK in (project_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert "claude-code-capture.py" in (project_dir / ".claude" / "settings.local.json").read_text(encoding="utf-8")

    r = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["agents_md"] == "removed" and out["claude_md"] == "removed"

    agents = (project_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert BEGIN_MARK not in agents and "keep this" in agents      # user text survives
    claude = (project_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert BRIDGE_LINE not in claude and "# Notes" in claude
    # What Setup made and nothing else used is gone: the hooks file, its folder, the MCP wiring.
    assert not (project_dir / ".claude").exists()
    assert not (project_dir / ".mcp.json").exists()
    info = client.get("/api/setup/info").json()
    assert all(i["project"] != "my-app" for i in info["integrations"])


@pytest.mark.parametrize("before", [b"", b" \r\n\t", b"# User notes\r\nkeep this\nlast line",
                                    b"@AGENTS.md\r\n", b"# User notes\n@AGENTS.md"])
def test_disconnect_preserves_preexisting_claude_md(env, before: bytes) -> None:
    client, _data, project_dir = env
    path = project_dir / "CLAUDE.md"
    path.write_bytes(before)
    _integrate(client, project_dir)
    if b"@AGENTS.md" in before:
        assert path.read_bytes() == before
    else:
        assert b"@AGENTS.md" in path.read_bytes()
    reply = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)})
    assert reply.status_code == 200, reply.text
    assert path.is_file() and path.read_bytes() == before
    assert reply.json()["claude_md"] == ("preserved" if b"@AGENTS.md" in before else "removed")


def test_disconnect_removes_only_the_marked_claude_import(env) -> None:
    client, _data, project_dir = env
    path = project_dir / "CLAUDE.md"
    before = b"# Existing notes\r\n"
    path.write_bytes(before)
    _integrate(client, project_dir)
    user_import = b"\r\n@AGENTS.md"
    path.write_bytes(path.read_bytes() + user_import)
    reply = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)})
    assert reply.status_code == 200, reply.text
    assert reply.json()["claude_md"] == "preserved"
    assert path.read_bytes() == before + user_import


def test_disconnect_can_remove_claude_md_created_by_setup(env) -> None:
    client, _data, project_dir = env
    path = project_dir / "CLAUDE.md"
    _integrate(client, project_dir)
    assert path.is_file()
    reply = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)})
    assert reply.status_code == 200, reply.text
    assert reply.json()["claude_md"] == "deleted"
    assert not path.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_disconnect_preserves_claude_bytes_when_it_links_to_agents(env, legacy: bool) -> None:
    client, _data, project_dir = env
    agents = project_dir / "AGENTS.md"
    claude = project_dir / "CLAUDE.md"
    before = b"# Existing notes\r\nkeep this\nlast line"
    if legacy:
        before += b"\n@AGENTS.md"
    agents.write_bytes(before)
    agents.chmod(0o640)
    claude.symlink_to(agents.name)
    mode = agents.stat().st_mode

    setup = _integrate(client, project_dir)
    bridge = next(row for row in setup["results"] if Path(row["file"]).name == "CLAUDE.md")
    assert bridge["action"] == "unchanged"
    assert claude.read_bytes().count(b"@AGENTS.md") == int(legacy)
    _integrate(client, project_dir, notes="updated setup notes")
    assert b"updated setup notes" in claude.read_bytes()
    reply = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)})
    assert reply.status_code == 200, reply.text
    assert reply.json()["claude_md"] == ("preserved" if legacy else "unchanged")
    assert claude.is_symlink() and agents.stat().st_mode == mode
    assert claude.read_bytes() == before


def test_disconnect_preserves_shared_claude_bytes_with_global_rules(env) -> None:
    client, data_root, project_dir = env
    (data_root / "projects" / "my-app").mkdir(parents=True, exist_ok=True)
    client.app.state.store.rebuild()
    reply = client.post("/api/rules", json={"created_date": "2611-30", "created_time": "10:00",
                                            "project": "my-app", "agent_id": "operator",
                                            "rule_text": "Ask before installing anything"})
    assert reply.is_success, reply.text
    rule = reply.json().get("id") or reply.json()["metadata"]["id"]
    assert client.post(f"/api/rules/{rule}/update", json={"auto": "yes", "actor": "operator"}).is_success

    agents, claude = project_dir / "AGENTS.md", project_dir / "CLAUDE.md"
    original = b"# Existing notes\r\nkeep this\nlast line"
    agents.write_bytes(original)
    claude.symlink_to(agents.name)
    _integrate(client, project_dir)
    assert b"<!-- sp:set all-rules -->" in claude.read_bytes()
    assert client.get("/api/integrations/all-rules").json()["projects"][0]["status"] == "fresh"

    shared_with_rules = claude.read_bytes()
    saved_set = client.post("/api/sets", json={"name": "Manual set", "kind": "rule", "items": [rule]})
    assert saved_set.is_success, saved_set.text
    url = f"/api/sets/{saved_set.json()['id']}/integrate"
    assert client.post(url, json={"project": "my-app"}).is_success
    assert b"Manual set" in claude.read_bytes()
    assert client.post(f"{url}/remove", json={"project": "my-app"}).is_success
    assert claude.read_bytes() == shared_with_rules
    assert client.post(url, json={"project": "my-app"}).is_success

    reply = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)})
    assert reply.is_success, reply.text
    assert claude.is_symlink() and claude.read_bytes() == original


def test_disconnect_takes_out_the_sets_slightly_parallel_wrote(env) -> None:
    client, data_root, project_dir = env
    (project_dir / "AGENTS.md").write_text("# Mine\n\nkeep this\n", encoding="utf-8")
    _integrate(client, project_dir)
    with open(project_dir / "AGENTS.md", "a", encoding="utf-8") as fh:
        fh.write("\n<!-- sp:set all-rules -->\n## Rules for all agents\n\n1. Ask first.\n<!-- sp:set-end all-rules -->\n"
                 "\n<!-- sp:set ks_1a2b3c4d -->\n## Design\n\ntext\n<!-- sp:set-end ks_1a2b3c4d -->\n")
    (data_root / "set_integrations.json").write_text(json.dumps({"integrations": [
        {"set_id": "all-rules", "project": "my-app", "path": str(project_dir), "written_at": "2026-09-16T10:00:00"},
        {"set_id": "ks_1a2b3c4d", "project": "other", "path": "/elsewhere", "written_at": "2026-09-16T10:00:00"},
    ]}), encoding="utf-8")

    out = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)}).json()
    assert out["sets"] == "removed"
    agents = (project_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert "sp:set" not in agents and "keep this" in agents
    ledger = json.loads((data_root / "set_integrations.json").read_text(encoding="utf-8"))["integrations"]
    assert [e["project"] for e in ledger] == ["other"]


def test_disconnect_deletes_files_setup_created_from_nothing(env) -> None:
    client, _root, project_dir = env
    _integrate(client, project_dir)                # AGENTS.md / CLAUDE.md did not exist
    client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)})
    assert not (project_dir / "AGENTS.md").exists()
    assert not (project_dir / "CLAUDE.md").exists()


def _seed_project(client: TestClient, code: str, root: Path) -> None:
    chats = root / "projects" / code / "chats" / f"cc-{code}"
    chats.mkdir(parents=True)
    chats.joinpath("chat.md").write_text(
        f"# Chat log\n\n---\n\n## Turn 1 · 2026-08-19T09:00:00\n**User**: hi {code}\n**Agent**: ok\n",
        encoding="utf-8",
    )
    chats.joinpath("meta.json").write_text(json.dumps({"agent_id": f"cc-{code}"}), encoding="utf-8")
    client.app.state.store.rebuild()
    assert client.post("/api/scans", json={
        "created_date": "2608-19", "created_time": "09:10", "project": code,
        "agent_id": f"cc-{code}", "l1": f"{code} scan", "l2": "why",
    }).status_code == 201
    assert client.post("/api/decisions", json={
        "created_date": "2608-19", "created_time": "09:11", "project": code,
        "agent_id": f"cc-{code}", "decision_text": f"{code} decided",
        "l2": "revisit if x", "l3": ["a — rejected: b"],
    }).status_code == 201
    t = client.post("/api/tasks", json={
        "created_date": "2608-19", "created_time": "09:12", "project": code,
        "agent_id": f"cc-{code}", "title": f"{code} task", "tags": "ag_followup",
    })
    assert t.status_code == 201, t.text
    tid = t.json()["metadata"]["id"]
    assert client.post(f"/api/tasks/{tid}/update", json={"status": "doing"}).status_code == 200


def test_delete_data_archives_only_that_project(env) -> None:
    client, data_root, _dir = env
    _seed_project(client, "alpha", data_root)
    _seed_project(client, "beta", data_root)
    # A sprint spanning both projects keeps living, minus the membership.
    assert client.post("/api/sprints", json={
        "created_date": "2608-19", "started_date": "2608-19", "name": "S1",
        "projects": "alpha,beta", "status": "active", "agent_id": "operator", "project": "alpha",
    }).status_code == 201

    bad = client.post("/api/setup/delete-data", json={"project_code": "alpha", "confirm": "nope"})
    assert bad.status_code == 422

    r = client.post("/api/setup/delete-data", json={"project_code": "alpha", "confirm": "alpha"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["moved"]["scans"] == 1 and out["moved"]["decisions"] == 1
    assert out["moved"]["tasks"] == 1 and out["moved"]["task_events"] >= 1
    assert out["moved"]["projects_folder"] == 1 and out["moved"]["detail_docs"] >= 2
    assert out["moved"]["sprints_membership_stripped"] == 1

    # Live data: alpha gone, beta intact, sprint still there for beta only.
    assert client.get("/api/scans?project=alpha").json()["total"] == 0
    assert client.get("/api/scans?project=beta").json()["total"] == 1
    assert client.get("/api/decisions?project=beta").json()["total"] == 1
    assert client.get("/api/sessions?project=alpha").json()["total"] == 0
    assert client.get("/api/sessions?project=beta").json()["total"] == 1
    sp = client.get("/api/sprints").json()["sprints"][0]
    assert sp["projects"] == "beta"

    # Everything is in the trash, restorable by moving it back.
    trash = Path(out["trash"])
    assert (trash / "projects" / "alpha" / "chats" / "cc-alpha" / "chat.md").exists()
    assert (trash / "scans.csv").exists() and (trash / "decisions.csv").exists()
    assert any(trash.glob("snapshots/*.md")) and any(trash.glob("decision_details/*.md"))
    assert all(p["code"] != "alpha" for p in client.get("/api/setup/info").json()["data_projects"])


def test_integrate_writes_codex_hooks(env) -> None:
    client, _data_root, project_dir = env
    out = _integrate(client, project_dir, write_codex_hooks=True)
    hooks = project_dir / ".codex" / "hooks.json"
    assert hooks.exists()
    data = json.loads(hooks.read_text(encoding="utf-8"))
    for event in ("UserPromptSubmit", "Stop"):
        cmds = [h["command"] for e in data["hooks"][event] for h in e["hooks"]]
        assert len(cmds) == 1 and "claude-code-capture.py" in cmds[0] and "--tool codex" in cmds[0]
    actions = {Path(r["file"]).name: r["action"] for r in out["results"]}
    assert actions["hooks.json"] == "created"
    out2 = _integrate(client, project_dir, write_codex_hooks=True)
    actions2 = {Path(r["file"]).name: r["action"] for r in out2["results"]}
    assert actions2["hooks.json"] == "unchanged"


def test_disconnect_keeps_what_was_yours_in_the_files_it_shares(env) -> None:
    client, data_root, project_dir = env
    (project_dir / ".claude").mkdir()
    (project_dir / ".claude" / "settings.local.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}}), encoding="utf-8")
    (project_dir / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "other-server"}}}), encoding="utf-8")
    _integrate(client, project_dir)
    assert "slightly-parallel" in json.loads((project_dir / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]

    r = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project_dir)})
    assert r.status_code == 200, r.text
    assert r.json()["mcp"] == "updated"
    settings = json.loads((project_dir / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    assert settings == {"permissions": {"allow": ["Bash(ls:*)"]}}
    servers = json.loads((project_dir / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers == {"other": {"command": "other-server"}}


def test_a_data_folder_slightly_parallel_cannot_write_to_is_refused_in_words(env, tmp_path) -> None:
    import os
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("permissions do not stop this user")
    client, data_root, project_dir = env
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    try:
        r = client.post("/api/setup/data-root", json={"path": str(locked)})
        assert r.status_code == 422, r.text
        assert "cannot write" in r.json()["detail"]
        # The server still reads the folder it had.
        assert client.get("/api/setup/info").json()["data_root"] == str(data_root)
    finally:
        locked.chmod(0o755)


def test_hook_command_never_exits_2_when_its_script_is_gone(env, tmp_path: Path) -> None:
    """Exit 2 from a Claude Code hook blocks the prompt (UserPromptSubmit)
    or forces the agent on (Stop). A hook whose script was moved away must
    exit 0 instead."""
    import subprocess


    command = setup_commands.hook_command("my-app", tmp_path)
    assert command.endswith(" || exit 0")
    gone = command.replace(setup_commands.hook_path(setup_commands._CAPTURE_SCRIPT), setup_commands.hook_path(tmp_path / "moved" / "claude-code-capture.py"))
    bare = gone[: -len(" || exit 0")]
    assert subprocess.run(bare, shell=True, input="{}", capture_output=True, text=True).returncode == 2
    assert subprocess.run(gone, shell=True, input="{}", capture_output=True, text=True).returncode == 0


def test_setup_info_flags_a_hook_whose_script_no_longer_exists(env, tmp_path: Path) -> None:
    client, _root, project_dir = env
    _integrate(client, project_dir, write_codex_hooks=True)
    row = client.get("/api/setup/info").json()["integrations"][0]
    assert row["hooks"] is True and row["hooks_missing_script"] == []

    # The repository moves: the hook still names the old path.
    settings = project_dir / ".claude" / "settings.local.json"
    # Paths as the hook line writes them (forward slashes on Windows).
    old = setup_commands.hook_path(setup_commands._CAPTURE_SCRIPT)
    moved = setup_commands.hook_path(tmp_path / "old-place" / "scripts" / "hooks" / "claude-code-capture.py")
    # The file is JSON: the path stands in it escaped.
    settings.write_text(settings.read_text(encoding="utf-8").replace(json.dumps(old)[1:-1], json.dumps(moved)[1:-1]), encoding="utf-8")
    row = client.get("/api/setup/info").json()["integrations"][0]
    assert row["hooks"] is True
    assert row["hooks_missing_script"] == [moved]


def test_info_says_which_tools_record_each_project(env) -> None:
    """A tool the project is not wired to loses its chats without a word:
    the page needs to know, per project, which tools record there."""
    client, _data_root, project_dir = env
    _integrate(client, project_dir)
    row = client.get("/api/setup/info").json()["integrations"][0]
    assert row["tools"] == {"claude": True, "codex": False, "opencode": False, "cursor": False, "antigravity": False}
    _integrate(client, project_dir, write_codex_hooks=True, write_opencode_plugin=True, write_cursor_hooks=True)
    row = client.get("/api/setup/info").json()["integrations"][0]
    assert row["tools"] == {"claude": True, "codex": True, "opencode": True, "cursor": True, "antigravity": False}


def test_installed_tools_are_found_by_command_or_by_their_settings_folder(tmp_path: Path, monkeypatch) -> None:
    from backend.routers import setup
    home = tmp_path / "home"
    (home / ".codex" / "sessions").mkdir(parents=True)         # the tool has been used
    (home / ".cursor").mkdir()
    monkeypatch.setattr(setup.shutil, "which", lambda c: "/usr/bin/opencode" if c == "opencode" else None)
    assert setup.tools_installed(home) == {"claude": False, "codex": True, "opencode": True, "cursor": True, "antigravity": False}
    # ~/.codex with only the MCP block Setup writes is not Codex being there.
    other = tmp_path / "other"; (other / ".codex").mkdir(parents=True); (other / ".codex" / "config.toml").write_text("x")
    monkeypatch.setattr(setup.shutil, "which", lambda c: None)
    assert setup.tools_installed(other)["codex"] is False


def test_the_codex_box_also_gives_codex_the_mcp_server(env) -> None:
    """Codex reads MCP servers from ~/.codex/config.toml only: without the
    block a Codex agent can record nothing it is asked to."""
    from backend.routers import setup as setup_router
    client, _data_root, project_dir = env
    out = _integrate(client, project_dir, write_codex_hooks=True)
    cfg = setup_router.CODEX_CONFIG_PATH
    assert "[mcp_servers.slightly-parallel]" in cfg.read_text(encoding="utf-8")
    assert {r["file"]: r["action"] for r in out["results"]}[str(cfg)] == "created"
    again = _integrate(client, project_dir, write_codex_hooks=True)
    assert {r["file"]: r["action"] for r in again["results"]}[str(cfg)] == "unchanged"
    assert cfg.read_text(encoding="utf-8").count("[mcp_servers.slightly-parallel]") == 1


def test_the_codex_mcp_block_never_makes_a_second_table(env) -> None:
    """A config that names our server another way, or that Codex cannot read,
    is left alone; the block carries PYTHONUTF8 like the other tools' entries."""
    from backend.routers import setup as setup_router
    client, _data_root, project_dir = env
    cfg = setup_router.CODEX_CONFIG_PATH
    cfg.parent.mkdir(parents=True, exist_ok=True)
    quoted = '[mcp_servers."slightly-parallel"]\ncommand = "x"\n'
    cfg.write_text(quoted, encoding="utf-8")
    _integrate(client, project_dir, write_codex_hooks=True)
    assert cfg.read_text(encoding="utf-8") == quoted
    cfg.write_text("this is = = not toml", encoding="utf-8")
    response = client.post("/api/setup/integrate", json={
        "project_code": "my-app", "project_dir": str(project_dir), "write_codex_hooks": True,
    })
    assert response.status_code == 422
    assert str(cfg) in response.json()["detail"]
    assert cfg.read_text(encoding="utf-8") == "this is = = not toml"
    cfg.unlink()
    _integrate(client, project_dir, write_codex_hooks=True)
    assert "PYTHONUTF8" in cfg.read_text(encoding="utf-8")


def test_a_windows_hook_line_never_ends_a_path_with_a_backslash(monkeypatch) -> None:
    """A data folder at a drive's root wrote --data-root "D:\\" : the backslash
    escaped the quote in the tool's shell, and every prompt was refused."""
    from backend.routers import setup as setup_router
    monkeypatch.setattr(setup_commands, "_windows", lambda: True)
    line = setup_commands.hook_command("app", Path("D:\\"))
    assert '\\"' not in line and '--data-root "D:/"' in line
    unc = setup_router._cursor_hook_command("app", Path("\\\\nas\\sp"))
    assert '--data-root "//nas/sp' in unc and '\\"' not in unc


def test_the_codex_hook_line_on_windows_is_powershell(monkeypatch) -> None:
    """Codex runs a hook in PowerShell on Windows: the line calls the program
    with & and ends in ; exit 0 (no ||, which Windows PowerShell 5.1 lacks)."""
    monkeypatch.setattr(setup_commands, "_windows", lambda: True)
    line = setup_commands.hook_command("app", Path("D:\\data"), tool="codex")
    assert line.startswith("& ") and line.endswith("; exit 0") and "||" not in line and "--tool codex" in line
    assert setup_commands.hook_command("app", Path("D:\\data")).endswith(" || exit 0")      # Claude Code keeps its shape


def test_codex_home_follows_codex_home(monkeypatch, tmp_path) -> None:
    from backend.hookshared import codex_home
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "ch"))
    assert codex_home() == tmp_path / "ch"
    monkeypatch.delenv("CODEX_HOME")
    assert codex_home() == Path.home() / ".codex"


def test_windows_reserved_names() -> None:
    from backend.routers.deps import windows_reserved
    for code in ("con", "CON", "Nul.txt", "com1", "COM9.log", "lpt1", "aux", "app.", "app "):
        assert windows_reserved(code), code
    for code in ("console", "nul-", "com10", "my-app", "lpt", "a.b"):
        assert not windows_reserved(code), code


def test_a_folder_name_sh_would_read_is_quoted_so_it_is_not(tmp_path: Path) -> None:
    """A data folder named with $ or ` was another folder in every hook line,
    or ran a command, under sh (round 5; tests/test_hook_lines_in_shells.py
    runs the lines). Ordinary names keep their double-quoted line."""
    import os
    import subprocess
    if os.name == "nt":
        return
    odd = tmp_path / "it's $HOME `echo x`"
    line = setup_commands.hook_command("alpha", odd)
    words = subprocess.run(["/bin/sh", "-c", 'printf "%s\\n" ' + line.split(" || ")[0].split(" ", 1)[1]],
                           capture_output=True, text=True).stdout.splitlines()
    assert words[words.index("--data-root") + 1] == str(odd)


def test_a_line_names_its_data_root_back_in_either_quotes(tmp_path: Path) -> None:
    from backend.routers import setup as _setup
    plain, odd = tmp_path / "plain dir", tmp_path / "it's $HOME"
    # Unchanged for ordinary names (Windows writes the path with forward slashes).
    assert setup_commands.hook_command("alpha", plain).count(f'"{setup_commands.hook_path(plain)}"') == 1
    for root in (plain, odd):
        assert _setup._data_root_of(_setup._statusline_base(root)) == setup_commands.hook_path(root)


def test_existing_codex_and_claude_hooks_gain_role_events_without_changing_foreign_matchers(tmp_path):
    from backend.integration_text import _upsert_hooks
    from backend.routers.setup import ensure_statuslines

    project = tmp_path / "code"
    root = tmp_path / "data"
    root.mkdir()
    (root / "integrations.csv").write_text(f"project,path,statusline\na,{project},off\n", encoding="utf-8")
    foreign = {"type": "command", "command": "echo mine"}
    wrote: dict[str, tuple[str, str]] = {}
    for folder, name in ((".codex", "hooks.json"), (".claude", "settings.local.json")):
        path = project / folder / name
        path.parent.mkdir(parents=True)
        # Lines of three earlier Setups for this data folder, one an event.
        script = '"/repo/scripts/hooks/claude-code-capture.py"'
        tool = " --tool codex" if folder == ".codex" else ""      # as Setup writes it for each tool
        command = f'python3 {script} --project a --data-root "{root}"{tool} || exit 0'
        prompt, session = command.removesuffix(" || exit 0"), command.replace('/repo/', '/older/')
        wrote[folder] = (prompt, session)
        settings = json.loads(_upsert_hooks("", command, label=f"{folder}/{name}", data_root=str(root))[0])
        settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] = prompt
        settings["hooks"]["SessionStart"] = [
            {"matcher": "startup", "hooks": [foreign]},
            {"matcher": "compact", "hooks": [foreign, {"type": "command", "command": session}, foreign]},
            {"matcher": "clear", "hooks": [foreign]},
        ]
        path.write_text(json.dumps(settings), encoding="utf-8")
    assert ensure_statuslines(root) == [str(project)]
    for path in (project / ".codex/hooks.json", project / ".claude/settings.local.json"):
        hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]
        prompt, session = wrote[path.parent.name]
        assert hooks["UserPromptSubmit"][0]["hooks"][0]["command"] == prompt
        matcher = "startup|compact|resume" if path.parent.name == ".codex" else "compact|resume"
        assert hooks["SessionStart"] == [
            {"matcher": "startup", "hooks": [foreign]},
            {"matcher": "compact", "hooks": [foreign]},
            {"matcher": matcher, "hooks": [{"type": "command", "command": session}]},
            {"matcher": "compact", "hooks": [foreign]},
            {"matcher": "clear", "hooks": [foreign]},
        ]
    assert ensure_statuslines(root) == []


def test_antigravity_project_setup_and_forget_preserve_other_hooks_and_servers(env):
    client, _, project = env
    directory = project / ".agents"
    directory.mkdir()
    hooks = directory / "hooks.json"
    mcp = directory / "mcp_config.json"
    mine = {"lint": {"Stop": [{"command": "my-linter"}]}, "slightly-parallel": {"Stop": [{"command": "mine"}]}}
    servers = {"mcpServers": {"mine": {"command": "my-server"}}}
    hooks.write_text(json.dumps(mine), encoding="utf-8")
    mcp.write_text(json.dumps(servers), encoding="utf-8")
    _integrate(client, project, write_antigravity_hooks=True, dry_run=True)
    assert json.loads(hooks.read_text()) == mine and json.loads(mcp.read_text()) == servers
    _integrate(client, project, write_antigravity_hooks=True)
    result = _integrate(client, project, write_antigravity_hooks=True)
    assert all(row["action"] == "unchanged" for row in result["results"] if Path(row["file"]).parent == directory)
    group = json.loads(hooks.read_text())["slightly-parallel"]
    assert set(group) == {"SessionStart", "PreInvocation", "Stop"}
    assert "antigravity_capture.py" in group["Stop"][-1]["command"]
    entry = json.loads(mcp.read_text())["mcpServers"]["slightly-parallel"]
    assert entry["cwd"] == str(project) and entry["args"] == ["-m", "backend.mcp"]
    assert client.get("/api/setup/info").json()["integrations"][0]["tools"]["antigravity"]
    response = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project)})
    assert response.status_code == 200
    assert json.loads(hooks.read_text()) == mine and json.loads(mcp.read_text()) == servers


def test_antigravity_survey_opt_in_preview_apply_and_safety(env, monkeypatch):
    """Disabling agy's feedback survey writes showFeedbackSurvey: false ONLY when
    explicitly ticked, previews exact JSON, preserves other keys, and blocks bad files."""
    from backend.routers import setup as setup_router

    client, _, project = env
    settings_path = setup_router.ANTIGRAVITY_SETTINGS_PATH
    assert client.get("/api/setup/info").json()["antigravity_survey"]["state"] == "absent"

    # Non-boolean disable_antigravity_survey (e.g. JSON string "false", int 1, null) refuses
    # with 422 before writing either project files or the global Antigravity settings.
    fresh_project = project.parent / "fresh-app"
    fresh_project.mkdir()
    for bad_value in ("false", "true", 1, None):
        bad_type = client.post("/api/setup/integrate", json={
            "project_code": "fresh-app", "project_dir": str(fresh_project),
            "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
            "write_antigravity_hooks": True, "write_mcp": True,
            "disable_antigravity_survey": bad_value,
        })
        assert bad_type.status_code == 422, f"expected 422 for {bad_value!r}, got {bad_type.status_code}"
        assert list(fresh_project.iterdir()) == []
        assert not settings_path.exists()

    # Default (opt-in off): never creates or modifies ~/.gemini/antigravity-cli/settings.json.
    _integrate(client, project, write_antigravity_hooks=True)
    assert not settings_path.exists()

    # Existing settings with user's own keys: Preview shows exact JSON without writing.
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    existing = {"model": "test-model", "permissions": {"allow": ["read_file(/tmp/demo)"]}}
    settings_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    assert client.get("/api/setup/info").json()["antigravity_survey"]["state"] == "on"

    preview = _integrate(client, project, write_antigravity_hooks=True, disable_antigravity_survey=True, dry_run=True)
    ag_row = next(r for r in preview["results"] if r["file"] == str(settings_path))
    assert ag_row["action"] == "updated"
    assert json.loads(ag_row["content"]) == {**existing, "showFeedbackSurvey": False}
    assert json.loads(settings_path.read_text(encoding="utf-8")) == existing

    # Apply writes showFeedbackSurvey: false while keeping all existing keys intact.
    applied = _integrate(client, project, write_antigravity_hooks=True, disable_antigravity_survey=True)
    ag_applied = next(r for r in applied["results"] if r["file"] == str(settings_path))
    assert ag_applied["action"] == "updated"
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {**existing, "showFeedbackSurvey": False}
    assert client.get("/api/setup/info").json()["antigravity_survey"]["state"] == "off"

    # Re-applying reports unchanged.
    again = _integrate(client, project, write_antigravity_hooks=True, disable_antigravity_survey=True)
    assert next(r for r in again["results"] if r["file"] == str(settings_path))["action"] == "unchanged"

    # Malformed JSON refuses with 422 before writing.
    settings_path.write_text("{not valid json", encoding="utf-8")
    assert client.get("/api/setup/info").json()["antigravity_survey"]["state"] == "unreadable"
    bad = client.post("/api/setup/integrate", json={
        "project_code": "my-app", "project_dir": str(project),
        "write_agents": False, "write_claude_bridge": False, "write_claude_hooks": False,
        "write_mcp": False, "disable_antigravity_survey": True,
    })
    assert bad.status_code == 422

    # Sandbox refuses mutating the real host Antigravity settings BEFORE writing any
    # project files (so Setup never returns 409 after a partial apply).
    settings_path.write_text(json.dumps(existing), encoding="utf-8")
    sandbox_project = project.parent / "sandbox-app"
    sandbox_project.mkdir()
    monkeypatch.setenv("SP_SANDBOX", "1")
    monkeypatch.setattr(setup_router, "_DEFAULT_ANTIGRAVITY_SETTINGS_PATH", settings_path)
    sbx_preview = _integrate(
        client, sandbox_project, project_code="sandbox-app",
        write_antigravity_hooks=True, disable_antigravity_survey=True, dry_run=True,
    )
    assert next(r for r in sbx_preview["results"] if r["file"] == str(settings_path))["action"] == "updated"
    assert list(sandbox_project.iterdir()) == []
    assert json.loads(settings_path.read_text(encoding="utf-8")) == existing
    sbx = client.post("/api/setup/integrate", json={
        "project_code": "sandbox-app", "project_dir": str(sandbox_project),
        "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
        "write_antigravity_hooks": True, "write_mcp": True,
        "disable_antigravity_survey": True,
    })
    assert sbx.status_code == 409
    assert list(sandbox_project.iterdir()) == []
    assert json.loads(settings_path.read_text(encoding="utf-8")) == existing


def test_global_config_write_failure_leaves_project_untouched(env, monkeypatch):
    """Failing to write an independent global config (~/.gemini/antigravity-cli/settings.json
    or ~/.codex/config.toml) with 422 OSError or 409 concurrent edit must abort before
    writing any project files or adding an integrations.csv row."""
    from backend.routers import setup as setup_router

    client, data_root, project = env
    settings_path = setup_router.ANTIGRAVITY_SETTINGS_PATH
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    initial = {"model": "demo-model"}
    settings_path.write_text(json.dumps(initial), encoding="utf-8")

    # 1. OSError on agy settings.json (read-only 0500 dir on POSIX; simulated PermissionError otherwise).
    real_write = setup_router.write_in_place
    ro_project = project.parent / "ro-app"
    ro_project.mkdir()
    use_chmod = os.name != "nt" and getattr(os, "geteuid", lambda: 1)() != 0
    if use_chmod:
        settings_path.parent.chmod(0o500)
    else:
        def fail_ag(path, data, **kwargs):
            if Path(path) == settings_path:
                raise PermissionError("read-only settings directory")
            return real_write(path, data, **kwargs)

        monkeypatch.setattr(setup_router, "write_in_place", fail_ag)
    try:
        failed_os = client.post("/api/setup/integrate", json={
            "project_code": "ro-app", "project_dir": str(ro_project),
            "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
            "write_antigravity_hooks": True, "write_mcp": True,
            "disable_antigravity_survey": True,
        })
    finally:
        if use_chmod:
            settings_path.parent.chmod(0o700)
        else:
            monkeypatch.setattr(setup_router, "write_in_place", real_write)
    assert failed_os.status_code == 422
    assert list(ro_project.iterdir()) == []
    assert not (data_root / "integrations.csv").exists()
    assert not (data_root / ".setup-ops").exists()
    assert json.loads(settings_path.read_text(encoding="utf-8")) == initial

    # 2. Concurrent external edit to agy settings.json (409 from still_current).
    race_project = project.parent / "race-app"
    race_project.mkdir()
    external = {"model": "externally-edited"}

    def race_write(path, data, **kwargs):
        if Path(path) == settings_path:
            settings_path.write_text(json.dumps(external), encoding="utf-8")
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(setup_router, "write_in_place", race_write)
    failed_race = client.post("/api/setup/integrate", json={
        "project_code": "race-app", "project_dir": str(race_project),
        "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
        "write_antigravity_hooks": True, "write_mcp": True,
        "disable_antigravity_survey": True,
    })
    assert failed_race.status_code == 409
    assert list(race_project.iterdir()) == []
    assert not (data_root / "integrations.csv").exists()
    assert not (data_root / ".setup-ops").exists()
    assert json.loads(settings_path.read_text(encoding="utf-8")) == external

    # 3. OSError on global Codex config.toml also aborts before touching project_dir.
    codex_project = project.parent / "codex-fail-app"
    codex_project.mkdir()
    codex_cfg = setup_router.CODEX_CONFIG_PATH

    def fail_codex(path, data, **kwargs):
        if Path(path) == codex_cfg:
            raise PermissionError("codex config read-only")
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(setup_router, "write_in_place", fail_codex)
    failed_codex = client.post("/api/setup/integrate", json={
        "project_code": "codex-fail-app", "project_dir": str(codex_project),
        "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
        "write_codex_hooks": True, "write_mcp": True,
    })
    assert failed_codex.status_code == 422
    assert list(codex_project.iterdir()) == []
    assert not (data_root / "integrations.csv").exists()


_ALL_PROJECT_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".claude/settings.local.json",
    ".codex/hooks.json",
    ".agents/hooks.json",
    ".cursor/hooks.json",
    ".opencode/plugin/slightly-parallel.js",
    ".mcp.json",
    ".agents/mcp_config.json",
    ".cursor/mcp.json",
    "opencode.json",
)


@pytest.mark.parametrize("fail_rel", _ALL_PROJECT_FILES)
def test_setup_failure_on_every_project_file_is_cleaned_by_forget_without_touching_foreign(
    env, monkeypatch, fail_rel: str,
):
    """If writing ANY project file fails mid-integration, the registry row and
    op_id intent are already recorded so /api/setup/forget removes everything
    Slightly Parallel wrote so far and preserves every foreign file and key."""
    from backend.routers import setup as setup_router

    client, data_root, base_project = env
    real_write = setup_router.write_in_place
    slug = "fail-" + re.sub(r"[^a-z0-9]+", "-", fail_rel.lower()).strip("-")

    # (a) Empty project folder: failure on fail_rel → forget leaves folder completely empty.
    empty_dir = base_project.parent / f"{slug}-empty"
    empty_dir.mkdir()
    fail_target = (empty_dir / fail_rel).resolve()

    def fail_empty(path, data, **kwargs):
        if Path(path).resolve() == fail_target:
            raise PermissionError(f"injected write failure on {fail_rel}")
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(setup_router, "write_in_place", fail_empty)
    resp = client.post("/api/setup/integrate", json={
        "project_code": f"{slug}-e", "project_dir": str(empty_dir),
        "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
        "write_codex_hooks": True, "write_antigravity_hooks": True,
        "write_cursor_hooks": True, "write_opencode_plugin": True, "write_mcp": True,
    })
    assert resp.status_code == 422, resp.text
    ops = list((data_root / ".setup-ops").glob("op_*.json"))
    assert len(ops) == 1
    intent = json.loads(ops[0].read_text(encoding="utf-8"))
    assert intent["op_id"].startswith("op_") and intent["project_code"] == f"{slug}-e"
    assert str(fail_target) in {str(Path(p).resolve()) for p in intent["files"]}

    monkeypatch.setattr(setup_router, "write_in_place", real_write)
    forgot = client.post("/api/setup/forget", json={"project_code": f"{slug}-e", "path": str(empty_dir)})
    assert forgot.status_code == 200, forgot.text
    assert list(empty_dir.rglob("*")) == []
    assert not (data_root / ".setup-ops").exists()
    assert not statusline_then_path(data_root, statusline_key(empty_dir)).exists()

    # (b) Pre-existing foreign files/keys/hooks/statusLine: failure on fail_rel →
    # forget strips only SP additions and preserves every foreign byte/key.
    foreign_dir = base_project.parent / f"{slug}-foreign"
    foreign_dir.mkdir()
    (foreign_dir / "README.md").write_text("# Keep me\n", encoding="utf-8")
    (foreign_dir / "AGENTS.md").write_text("# Team rules\n", encoding="utf-8")
    (foreign_dir / "CLAUDE.md").write_text("# Claude notes\n", encoding="utf-8")
    own_statusline = {"type": "command", "command": "echo my-own-status"}
    foreign_claude = {
        "statusLine": own_statusline,
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo foreign-claude"}]}]},
    }
    foreign_codex = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo foreign-codex"}]}]}}
    foreign_ag = {"lint": {"Stop": [{"command": "my-linter"}]}}
    foreign_cursor = {"version": 1, "hooks": {"stop": [{"command": "my-cursor-hook"}]}}
    foreign_mcp = {"mcpServers": {"foreign": {"command": "foreign-mcp"}}}
    foreign_oc = {"mcp": {"foreign": {"type": "local", "command": ["foreign-oc"]}}, "permission": {"external_directory": "ask"}}
    for rel, payload in (
        (".claude/settings.local.json", foreign_claude),
        (".codex/hooks.json", foreign_codex),
        (".agents/hooks.json", foreign_ag),
        (".cursor/hooks.json", foreign_cursor),
        (".mcp.json", foreign_mcp),
        (".agents/mcp_config.json", foreign_mcp),
        (".cursor/mcp.json", foreign_mcp),
        ("opencode.json", foreign_oc),
    ):
        p = foreign_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    fail_foreign_target = (foreign_dir / fail_rel).resolve()

    def fail_foreign(path, data, **kwargs):
        if Path(path).resolve() == fail_foreign_target:
            raise PermissionError(f"injected write failure on {fail_rel}")
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(setup_router, "write_in_place", fail_foreign)
    resp_f = client.post("/api/setup/integrate", json={
        "project_code": f"{slug}-f", "project_dir": str(foreign_dir),
        "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
        "write_codex_hooks": True, "write_antigravity_hooks": True,
        "write_cursor_hooks": True, "write_opencode_plugin": True, "write_mcp": True,
    })
    assert resp_f.status_code == 422, resp_f.text

    monkeypatch.setattr(setup_router, "write_in_place", real_write)
    forgot_f = client.post("/api/setup/forget", json={"project_code": f"{slug}-f", "path": str(foreign_dir)})
    assert forgot_f.status_code == 200, forgot_f.text
    assert (foreign_dir / "README.md").read_text(encoding="utf-8") == "# Keep me\n"
    assert (foreign_dir / "AGENTS.md").read_text(encoding="utf-8").strip() == "# Team rules"
    assert BEGIN_MARK not in (foreign_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert (foreign_dir / "CLAUDE.md").read_text(encoding="utf-8").strip() == "# Claude notes"
    assert BRIDGE_LINE not in (foreign_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert json.loads((foreign_dir / ".claude/settings.local.json").read_text(encoding="utf-8")) == foreign_claude
    assert json.loads((foreign_dir / ".codex/hooks.json").read_text(encoding="utf-8")) == foreign_codex
    assert json.loads((foreign_dir / ".agents/hooks.json").read_text(encoding="utf-8")) == foreign_ag
    assert json.loads((foreign_dir / ".cursor/hooks.json").read_text(encoding="utf-8")) == foreign_cursor
    assert not (foreign_dir / ".opencode/plugin/slightly-parallel.js").exists()
    assert json.loads((foreign_dir / ".mcp.json").read_text(encoding="utf-8")) == foreign_mcp
    assert json.loads((foreign_dir / ".agents/mcp_config.json").read_text(encoding="utf-8")) == foreign_mcp
    assert json.loads((foreign_dir / ".cursor/mcp.json").read_text(encoding="utf-8")) == foreign_mcp
    assert json.loads((foreign_dir / "opencode.json").read_text(encoding="utf-8")) == foreign_oc
    assert not (data_root / ".setup-ops").exists()
    assert not statusline_then_path(data_root, statusline_key(foreign_dir)).exists()


def test_setup_retry_clears_prior_intents_delete_data_and_written_opencode_forget(env, monkeypatch):
    """(1) Retrying POST /api/setup/integrate after a Phase-4 422 clears earlier failed
    .setup-ops/<op_id>.json intents (no leak), (2) POST /api/setup/delete-data also
    clears leftover .setup-ops intents for that project, and (3) writing ALL 11 files
    including opencode.json then calling /api/setup/forget removes SP additions cleanly."""
    from backend.routers import setup as setup_router

    client, data_root, base_project = env
    real_write = setup_router.write_in_place

    # 1. Fail integrate on .agents/hooks.json (leaves op_id1), then fix & retry (200) →
    #    both op_id1 and op_id2 are cleared and .setup-ops/ is removed.
    retry_dir = base_project.parent / "retry-app"
    retry_dir.mkdir()
    fail_once = (retry_dir / ".agents/hooks.json").resolve()

    def fail_agents_hooks(path, data, **kwargs):
        if Path(path).resolve() == fail_once:
            raise PermissionError("temporary write error")
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(setup_router, "write_in_place", fail_agents_hooks)
    first = client.post("/api/setup/integrate", json={
        "project_code": "retry-app", "project_dir": str(retry_dir),
        "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
        "write_codex_hooks": True, "write_antigravity_hooks": True,
        "write_cursor_hooks": True, "write_opencode_plugin": True, "write_mcp": True,
    })
    assert first.status_code == 422
    assert len(list((data_root / ".setup-ops").glob("op_*.json"))) == 1

    monkeypatch.setattr(setup_router, "write_in_place", real_write)
    second = client.post("/api/setup/integrate", json={
        "project_code": "retry-app", "project_dir": str(retry_dir),
        "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
        "write_codex_hooks": True, "write_antigravity_hooks": True,
        "write_cursor_hooks": True, "write_opencode_plugin": True, "write_mcp": True,
    })
    assert second.status_code == 200, second.text
    assert not (data_root / ".setup-ops").exists()

    # 2. Verify opencode.json was genuinely written on full integrate, and forget removes it
    #    completely on an empty folder and keeps foreign entries on a pre-populated folder.
    written_oc = json.loads((retry_dir / "opencode.json").read_text(encoding="utf-8"))
    assert "slightly-parallel" in written_oc["mcp"]
    assert setup_router._opencode_folder_pattern() in written_oc["permission"]["external_directory"]
    forgot_retry = client.post("/api/setup/forget", json={"project_code": "retry-app", "path": str(retry_dir)})
    assert forgot_retry.status_code == 200, forgot_retry.text
    assert list(retry_dir.rglob("*")) == []

    oc_dir = base_project.parent / "oc-foreign-app"
    oc_dir.mkdir()
    (oc_dir / "opencode.json").write_text(json.dumps({
        "mcp": {"foreign": {"type": "local", "command": ["foreign-oc"]}},
        "permission": {"external_directory": "ask", "bash": "allow"},
    }, indent=2) + "\n", encoding="utf-8")
    applied_oc = client.post("/api/setup/integrate", json={
        "project_code": "oc-foreign-app", "project_dir": str(oc_dir),
        "write_agents": True, "write_claude_bridge": True, "write_claude_hooks": True,
        "write_opencode_plugin": True, "write_mcp": True,
    })
    assert applied_oc.status_code == 200, applied_oc.text
    after_write = json.loads((oc_dir / "opencode.json").read_text(encoding="utf-8"))
    assert "slightly-parallel" in after_write["mcp"] and "foreign" in after_write["mcp"]
    assert setup_router._opencode_folder_pattern() in after_write["permission"]["external_directory"]
    forgot_oc = client.post("/api/setup/forget", json={"project_code": "oc-foreign-app", "path": str(oc_dir)})
    assert forgot_oc.status_code == 200, forgot_oc.text
    after_forget = json.loads((oc_dir / "opencode.json").read_text(encoding="utf-8"))
    assert after_forget == {
        "mcp": {"foreign": {"type": "local", "command": ["foreign-oc"]}},
        "permission": {"external_directory": {"*": "ask"}, "bash": "allow"},
    }

    # 3. Leftover .setup-ops intent for a deleted project is removed by /api/setup/delete-data.
    setup_router._write_setup_intent(data_root, "op_leftover01", "retry-app", retry_dir, [retry_dir / "AGENTS.md"])
    assert (data_root / ".setup-ops" / "op_leftover01.json").is_file()
    deleted = client.post("/api/setup/delete-data", json={"project_code": "retry-app", "confirm": "retry-app"})
    assert deleted.status_code == 200, deleted.text
    assert not (data_root / ".setup-ops").exists()
