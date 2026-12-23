"""Verify team delivery through the existing MCP tool, including the unchanged default path."""
from unittest.mock import patch

import pytest

from backend import app_settings, mcp, messagedb, msgdeliver, msgledger
from backend.agent_roles import SETTING
from backend.agentops import contract as c
from backend.agentops.store import Store
from tests.test_agentops_commands import page  # noqa: F401
from tests.test_agentops_delivery_modes import modes  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_codex_identity import _Api


def test_mcp_delivery(page, world, monkeypatch, modes):  # noqa: F811
    root = world.data_root
    with Store.open(root, "operator", world) as store:
        team = store.all(c.Team)[0]
    client = mcp.Translator(_Api(page), cwd=str(root))
    monkeypatch.setattr(client, "_ask_identity", lambda: {
        "agent_id": ATLAS, "session_id": "Atlas", "project": "app", "identity_source": "thread"})
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (False, "waiting"))
    args = {"to": NOVA, "text": "Sol"}
    options = {"team_id": team.id, "delivery": "hard"}
    with pytest.raises(mcp.ApiError, match="403"):
        client.call("message", args | options)
    assert not msgledger.read_rows(root)
    def fields():
        client.ensure()
        tool = next(t for t in client._tool_definitions() if t["name"] == "message")
        return set(tool["inputSchema"]["properties"])

    assert {"delivery", "team_id"} <= fields()
    modes.grant()
    with patch.object(msgledger, "record", wraps=msgledger.record) as write:
        for mode in ("hard", "soft"):
            row = client.call("message", args | options | {"delivery": mode, "request_id": mode})
            assert row["message"]["to_agent"] == NOVA
            with messagedb.connection(root) as db:
                saved = db.execute("SELECT delivery, team_id FROM messages WHERE id=?", (row["message"]["id"],)).fetchone()
                assert tuple(saved) == (mode, team.id)
            repeated = client.call("message", args | options | {"delivery": mode, "request_id": mode})
            assert repeated["message"]["id"] == row["message"]["id"]
            assert write.call_args.kwargs["delivery"] == mode and write.call_args.kwargs["team_id"] == team.id
        with pytest.raises(mcp.ApiError, match="409"):
            client.call("message", args | options | {"request_id": "soft"})
        assert page.post("/api/messages", json=args | {"delivery": "other"}).status_code == 422
        app_settings.save(root, {SETTING: False})
        with pytest.raises(mcp.ApiError, match="403"):
            client.call("message", args | options)
        client = mcp.Translator(_Api(page), cwd=str(root))
        monkeypatch.setattr(client, "_ask_identity", lambda: {
            "agent_id": ATLAS, "session_id": "Atlas", "project": "app", "identity_source": "thread"})
        assert not {"delivery", "team_id"}.intersection(fields())
        legacy = client.call("message", args | {"request_id": "legacy"})
        with messagedb.connection(root) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1
            saved = db.execute("SELECT delivery, team_id FROM messages WHERE id=?", (legacy["message"]["id"],)).fetchone()
            assert tuple(saved) == ("normal", "")
        assert not {"delivery", "team_id"}.intersection(write.call_args.kwargs)
    assert len(msgledger.read_rows(root)) == 3
