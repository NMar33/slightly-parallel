"""A launch can be linked only by its first captured user prompt in the same tab."""
import json
from unittest.mock import Mock

import pytest

from backend import agent_roles, app_settings, hookshared
from backend.agentops.spawn_terminal import Terminal
from tests.test_agent_message_hook import capture

SID = "t00000001"
AGENT = "ag-00000002"


def prompt(root, monkeypatch, text, *, team=True, sid=SID, hook=capture, drain=None):
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("SP_TERMINAL", sid)
    monkeypatch.setenv("SP_NOW", "2030-01-01T01:00:00")
    app_settings.save(root, {agent_roles.SETTING: team})
    folder = root / "projects" / "app" / "chats" / AGENT
    folder.mkdir(parents=True)
    meta = dict(agent_id=AGENT, session_ref="Vega", project="app", tool="codex", terminal=sid)
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    cap = hook.TurnCapture(root, "app", AGENT)
    with monkeypatch.context() as patch:
        if drain:
            patch.setattr(cap, "_has_pending_spool", lambda: True)
        signal = cap.open_turn(text, session_ref="Vega", snapshot_work=False)
    if drain:
        assert signal["spooled"]
        monkeypatch.setenv("SP_TERMINAL", drain)
        assert cap.drain_spool() == 1
    assert signal["turn_number"] == 1
    assert cap._load_meta()["pending_turn"] == 1
    return cap


@pytest.mark.parametrize(("team", "sid", "suffix", "bound"), [
    (True, SID, "", True), (False, SID, "", False), (True, "t00000002", "", False),
    (True, SID, " Nova", False), (True, SID, "\n", False),
])
def test_capture(tmp_path, monkeypatch, team, sid, suffix, bound):
    cap = prompt(tmp_path, monkeypatch, hookshared.spawn_prompt(SID) + suffix, team=team, sid=sid)
    assert cap._load_meta().get("_spawn_origin") == ([SID, "Vega"] if bound else None)


def test_binding_failure(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(capture.shared, "bind_spawn", Mock(side_effect=OSError))
        cap = prompt(tmp_path, patch, hookshared.spawn_prompt(SID))
    assert not cap._load_meta().get("_spawn_origin")
    assert hookshared.spawn_prompt(SID) in (cap.folder / "chat.md").read_text(encoding="utf-8")


def test_launch_commands(tmp_path, monkeypatch):
    from backend import termlib

    monkeypatch.setattr(termlib, "command_family", lambda: "bash")
    hub = Mock()
    terminal = Terminal(Mock(data_root=tmp_path), hub)
    terminal.open(SID, "app", "Vega", tmp_path, "claude-code", "")
    terminal.start(SID, "app", "Vega", tmp_path, "claude -r Atlas --fork-session")
    assert len(hub.open_agent.call_args_list) == 2
    for call in hub.open_agent.call_args_list:
        assert call.args[-1].count(hookshared.spawn_prompt(SID)) == 1


@pytest.mark.parametrize("team", [True, False])
def test_ordinary_chat_bytes(tmp_path, monkeypatch, team):
    text = "Vega" if team else hookshared.spawn_prompt(SID)
    with monkeypatch.context() as patch:
        patch.setattr(capture.shared, "bind_spawn", lambda *_: None)
        baseline = prompt(tmp_path / "Atlas", patch, text, team=team)
    current = prompt(tmp_path / "Sol", monkeypatch, text, team=team)
    for name in ("meta.json", "chat.md"):
        assert (current.folder / name).read_bytes() == (baseline.folder / name).read_bytes()


def test_later_launch_text_is_not_an_origin(tmp_path, monkeypatch):
    cap = prompt(tmp_path, monkeypatch, "Sirius")
    cap.open_turn(hookshared.spawn_prompt(SID), session_ref="Vega", snapshot_work=False)
    assert "_spawn_origin" not in cap._load_meta()


@pytest.mark.parametrize(("sid", "drain", "daemon", "bound"), [
    ("t00000002", SID, False, False), (SID, "t00000002", False, True),
    (SID, SID, False, True), (SID, SID, True, False), (SID, None, True, False),
])
def test_origin_at_capture(tmp_path, monkeypatch, sid, drain, daemon, bound):
    monkeypatch.setattr(capture.shared, "codex_daemon_above", lambda: daemon)
    cap = prompt(tmp_path, monkeypatch, hookshared.spawn_prompt(SID), sid=sid, drain=drain)
    assert cap._load_meta().get("_spawn_origin") == ([SID, "Vega"] if bound else None)


def test_private_launch_evidence(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from backend.server import create_app, operator_cookie

    cap = prompt(tmp_path, monkeypatch, hookshared.spawn_prompt(SID))
    assert cap._load_meta()["_spawn_origin"] == [SID, "Vega"]
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app, base_url="http://127.0.0.1:8123") as client:
        client.cookies.set(*operator_cookie(app))
        for response in (client.get(f"/api/agents/{AGENT}/profile"),
                         client.get(f"/api/agents/{AGENT}/membership"),
                         client.get("/api/agents/profiles?project=app"),
                         client.get("/api/snapshot"),
                         client.post("/api/agentops/ops_read", json={"project": "app"})):
            assert response.status_code == 200 and "spawn_origin" not in response.text


@pytest.mark.parametrize(("filename", "team", "directory", "bound"), [
    ("Vega.jsonl", True, False, True), ("Nova.jsonl", True, False, False),
    ("Vega.jsonl", False, False, False), ("Vega.jsonl", True, True, False),
])
def test_claude_first_prompt_before_transcript_creation(tmp_path, filename, team, directory, bound):
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = tmp_path / "Atlas"
    (root / "projects" / "atlas").mkdir(parents=True)
    app_settings.save(root, {agent_roles.SETTING: team})
    transcript = tmp_path / filename
    if directory:
        transcript.mkdir()
    event = dict(hook_event_name="UserPromptSubmit", session_id="Vega", cwd=str(tmp_path),
                 transcript_path=str(transcript), prompt=hookshared.spawn_prompt(SID))
    hook = Path(__file__).resolve().parents[2] / "scripts/hooks/claude-code-capture.py"
    env = dict(os.environ, SP_TERMINAL=SID, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    subprocess.run([sys.executable, str(hook), "--project", "atlas", "--data-root", str(root)],
                   cwd=tmp_path, env=env, input=json.dumps(event), text=True, check=True, timeout=30)
    meta_file, = root.rglob("chats/*/meta.json")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert transcript.exists() == directory and meta["pending_session_ref"] == ""
    assert meta.get("_spawn_origin") == ([SID, "Vega"] if bound else None)
