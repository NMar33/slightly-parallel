"""Rename and grouping must never fall back to the server's meta.json."""

import json

import pytest

from backend.db import ViewStore


@pytest.mark.parametrize("route,field", [("rename", "name"), ("group", "group")])
@pytest.mark.parametrize("source", [None, "", "valid"])
def test_edit_uses_only_the_agents_meta(client, tmp_path, monkeypatch, route, field, source):
    monkeypatch.chdir(tmp_path)
    cwd_meta = tmp_path / "meta.json"
    cwd_meta.write_bytes(b'{"sentinel":true}')
    folder = tmp_path / "agent"
    folder.mkdir()
    meta = folder / "meta.json"
    meta.write_bytes(b"{}")
    path = str(folder / "chat.md") if source == "valid" else source
    monkeypatch.setattr(ViewStore, "agents", lambda self: [{"agent_id": "cc-example", "_chat_path": path}])
    reply = client.post(f"/api/agents/cc-example/{route}", json={field: "updated"})
    assert cwd_meta.read_bytes() == b'{"sentinel":true}'
    assert not (tmp_path / "meta.json.lock").exists()
    if source == "valid":
        assert reply.status_code == 200
        assert json.loads(meta.read_bytes()) == {"agent_" + field: "updated"}
    else:
        assert reply.status_code == 422
        assert meta.read_bytes() == b"{}"
