import pytest

from backend import app_settings


def test_multi_agent_development_is_opt_in_and_persists(tmp_path):
    key = "agents.multi_agent_development"
    assert app_settings.load(tmp_path)[key] is False
    app_settings.save(tmp_path, {key: True})
    assert app_settings.load(tmp_path)[key] is True
    app_settings.save(tmp_path, {key: False})
    assert app_settings.load(tmp_path)[key] is False


def test_the_role_router_only_assigns():
    """An agent reads its role with team_status. Nothing here answers for another chat."""
    from backend.routers.agent_roles import router

    assert [route.path for route in router.routes] == ["/api/roles/assign"]


def test_assignment_notice_and_current_text_are_chat_scoped(client, data_root, monkeypatch):
    from backend import msgdeliver, msgledger
    from backend.agent_roles import current_role

    monkeypatch.setattr(msgdeliver, "chat_meta", lambda _root, agent: {"agent_id": agent, "project": "ALPHA", "session_ref": "session-a"})
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))
    body = {"to": "cc-a", "role": "task-manager"}
    path = "/api/roles/assign"
    assert client.post(path, json=body).status_code == 409
    app_settings.save(data_root, {"agents.multi_agent_development": True})
    assert client.post(path, json={**body, "agent_id": "cc-b"}).status_code in (403, 422)
    for _ in range(2):
        assert client.post(path, json=body).status_code == 200
    [notice] = msgledger.read_rows(data_root)
    assert notice["to_agent"] == "cc-a"
    assert notice["text"] == "Your role assignment changed. Call team_status {} to read it."
    assert current_role(data_root, "cc-b", "ALPHA", "session-a") == {}
    assert current_role(data_root, "cc-a", "ALPHA", "session-b") == {}
    assert current_role(data_root, "cc-a", "ALPHA", "session-a")["role"] == "task-manager"
    assert client.post(path, json={**body, "role": "critic"}).status_code == 200
    assert current_role(data_root, "cc-a", "ALPHA", "session-a")["role"] == "critic"
    app_settings.save(data_root, {"agents.multi_agent_development": False})
    assert current_role(data_root, "cc-a", "ALPHA", "session-a") == {}
    assert client.post(path, json={**body, "role": None}).status_code == 200
    app_settings.save(data_root, {"agents.multi_agent_development": True})
    assert current_role(data_root, "cc-a", "ALPHA", "session-a") == {}


@pytest.mark.parametrize(("tool", "prefix"), [("claude-code", "cc"), ("codex", "codex")])
def test_resume_and_compaction_deliver_current_role_only_to_its_chat(tmp_path, tool, prefix):
    import json
    import subprocess
    import sys
    from pathlib import Path
    from backend import agent_roles, hookshared
    from backend.agentops import contract as c
    from backend.agentops.store import Store

    script = Path(__file__).resolve().parents[2] / "scripts/hooks/claude-code-capture.py"
    root = tmp_path / "data"
    root.mkdir()
    session = "aaaaaaaa-0000-4000-8000-bbbbbbbbbbbb"
    other = "cccccccc-0000-4000-8000-dddddddddddd"
    agent = f"{prefix}-{hookshared.session_key(tool, session)}"
    meta = root / "projects" / "alpha" / "chats" / agent / "meta.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({"session_ref": session}), encoding="utf-8")

    rollout = tmp_path / "rollout-main.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": session}}), encoding="utf-8")

    def run(source, sid=session, project="alpha", **payload):
        if tool == "codex" and sid == session:
            payload.setdefault("transcript_path", str(rollout))
        event = {"session_id": sid, "hook_event_name": "SessionStart", "source": source, **payload}
        got = subprocess.run(
            [sys.executable, "-I", "-S", "-X", "utf8", str(script), "--project", project,
             "--data-root", str(root), "--tool", tool],
            input=json.dumps(event).encode(), capture_output=True, check=True, timeout=15,
        )
        assert b"capture failed" not in got.stdout + got.stderr, (source, got.stdout, got.stderr)
        return got.stdout

    def assign(role):
        with Store.open(root, "operator", write=True) as store:
            old = next(iter(store.all(c.AgentRole)), None)
            if old:
                store.edit(old, "role", role_id=role or "")
            else:
                store.add(c.AgentRole, "role", agent_id=agent, session_ref=session, role_id=role, role_version=1)

    assign("critic")
    for source in ("resume", "compact"):
        assert run(source) == b""
    app_settings.save(root, {agent_roles.SETTING: True})
    for source, role in (("resume", "critic"), ("compact", "task-manager")):
        assign(role)
        output = run(source).decode()
        if tool == "codex":
            hook = json.loads(output)["hookSpecificOutput"]
            assert hook["hookEventName"] == "SessionStart"
            output = hook["additionalContext"]
        card = agent_roles.BUILTINS[role]
        for part in (card.name, card.purpose, *card.duties, *card.boundaries, card.contacts,
                     card.engine, card.origin, card.start, *agent_roles.RULES):
            assert part in output
        assert run(source, sid=other) == b""
    # A prompt from a different full session can reuse this short ID
    # and update chat metadata. The assignment still belongs to the original.
    reused = session.replace("4000", "4001")
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": reused}}), encoding="utf-8")
    # The future boundary makes the next Claude prompt take the legacy fallback.
    import time
    meta.write_text(json.dumps({"session_ref": session, "carry_compacts": [time.time() + 120]}), encoding="utf-8")
    prompt = run("", sid=reused, transcript_path=str(rollout),
                 hook_event_name="UserPromptSubmit", prompt="continue")
    assert "Ваша роль".encode() not in prompt
    assert json.loads(meta.read_text(encoding="utf-8"))["session_ref"] == reused
    if tool == "claude-code":
        assert '"via": "prompt"' in (meta.parent / "carried.jsonl").read_text(encoding="utf-8")
    assert run("resume", sid=reused, transcript_path=str(rollout)) == b""
    meta.write_text(json.dumps({"session_ref": session}), encoding="utf-8")
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": session}}), encoding="utf-8")

    if tool == "codex":
        assert run("resume", transcript_path="") == b""
        assert run("compact", transcript_path=str(tmp_path / "unknown")) == b""
        rollout = tmp_path / "rollout-child.jsonl"
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": other}}), encoding="utf-8")
        assert run("resume", transcript_path=str(rollout)) == b""
        rollout.write_text("", encoding="utf-8")
        assert run("resume", transcript_path=str(rollout)) == b""
    for source in ("startup", "clear", "fork"):
        assert run(source) == b""
    assign(None)
    assert run("resume") == b""
    app_settings.save(root, {agent_roles.SETTING: False})


def test_unavailable_root_keeps_plain_session_start_diagnostic(tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path
    script = Path(__file__).resolve().parents[2] / "scripts/hooks/claude-code-capture.py"
    root = tmp_path / "missing"
    event = {"hook_event_name": "SessionStart", "source": "resume", "session_id": "codex-parent"}
    out = subprocess.run([sys.executable, str(script), "--tool", "codex", "--project", "alpha",
                          "--data-root", str(root)], input=json.dumps(event), capture_output=True, encoding="utf-8", check=True)
    assert out.stdout == f"[slightly-parallel] capture failed: the data root {root} does not exist — tell the user.\n"
