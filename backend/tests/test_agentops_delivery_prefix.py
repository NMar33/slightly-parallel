"""Unrelated messages do not depend on the AgentOps request service."""
import builtins
import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend import msgledger, notesubs

ATLAS = "ag-00000001"
NOVA = "ag-00000002"


def add(root, digest):
    key = notesubs._digest_key("nt_00000001", NOVA, ["Sol"]) if digest else ""
    return msgledger.add(root, project="app", from_agent=ATLAS, to_agent=NOVA, text="Sol", return_key=key)


@pytest.mark.parametrize("digest", [False, True])
def test_hook_without_agentops(tmp_path, digest):
    folder = tmp_path / "projects" / "app" / "chats" / NOVA
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"agent_id": NOVA, "project": "app",
                                                 "tool": "claude-code", "agent_name": "Nova"}))
    row = add(tmp_path, digest)
    script = """
import builtins, sys
sys.path.insert(0, sys.argv[1])
import capture
original = builtins.__import__
def check(name, *args, **kwargs):
    if name == "backend.agentops.message_gate":
        raise ImportError(name)
    return original(name, *args, **kwargs)
builtins.__import__ = check
signals = capture.TurnCapture(sys.argv[2], "app", sys.argv[3]).open_turn("Vega", deliver=True)
assert [m["id"] for m in signals["messages"]] == [sys.argv[4]]
assert not any(name.startswith("backend.agentops") for name in sys.modules)
"""
    hooks = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
    subprocess.run([sys.executable, "-I", "-S", "-c", script, str(hooks), str(tmp_path), NOVA, row["id"]],
                   check=True)


def test_digest_terminal_without_gate(tmp_path, monkeypatch):
    row = add(tmp_path, True)
    original = builtins.__import__

    def check(name, *args, **kwargs):
        if name == "backend.agentops.message_gate":
            raise ImportError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", check)
    guard = msgledger.WakeGuard()
    assert msgledger.find(tmp_path, row["id"], guard)
    assert guard.allowed(tmp_path) and not guard.bound
    assert msgledger.claim_terminal(tmp_path, row["id"], "Vega", "sending")
    msgledger.finish_terminal(tmp_path, row["id"], sent=True)
    assert msgledger.find(tmp_path, row["id"])["delivered_via"] == "terminal"
