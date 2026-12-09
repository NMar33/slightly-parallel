"""Synthetic Antigravity hook events covering IDE docs and CLI 1.5.27."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/hooks"))
import antigravity_capture as adapter

CONVERSATION = "efca28f1-c074-4e27-9805-4868978e6bdd"


@pytest.mark.parametrize(("client", "filename"), [
    ("antigravity-ide", "transcript.jsonl"), ("antigravity-cli", "transcript_full.jsonl"),
])
def test_session_and_retried_stops_commit_whole_turns(tmp_path, monkeypatch, client, filename):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".gemini" / client / "brain" / CONVERSATION / ".system_generated/logs" / filename
    path.parent.mkdir(parents=True)
    event = {"conversationId": CONVERSATION, "transcriptPath": str(path), "cwd": str(tmp_path),
             "hookEventName": "SessionStart"}
    identity = adapter.handle(event, tmp_path, "alpha")
    assert "ag-efca28f1" in identity["injectSteps"][0]["systemMessage"]["systemMessage"]
    # A resumed CLI process emits PreInvocation without SessionStart. Its
    # per-session breadcrumb must now carry the new process ancestry.
    crumb = next((tmp_path / ".sessions").glob("*/*.json"))
    crumb.unlink()
    assert adapter.handle({**event, "hookEventName": "PreInvocation", "invocationNum": 0}, tmp_path, "alpha") == {}
    assert json.loads(crumb.read_text())["agent_id"] == "ag-efca28f1"
    folder = tmp_path / "projects/alpha/chats/ag-efca28f1"
    prompt = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>hello</USER_REQUEST>"}
    response = {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "answer", "thinking": "private", "status": "DONE"}
    pair = (json.dumps(prompt) + "\n" + json.dumps(response) + "\n").encode()
    path.write_bytes(pair)
    event["hookEventName"] = "Stop"
    if client == "antigravity-cli":
        event["transcriptPath"] = "~/" + path.relative_to(tmp_path).as_posix()
    atomic = adapter.sys.modules["capture"]._atomic_write_json

    def interrupt(target, value):
        if "transcript_pos" in value:
            raise OSError("checkpoint interrupted")
        atomic(target, value)

    with monkeypatch.context() as patch:
        patch.setattr(adapter.sys.modules["capture"], "_atomic_write_json", interrupt)
        with pytest.raises(OSError, match="checkpoint interrupted"):
            adapter.handle(event, tmp_path, "alpha")
    assert adapter.handle(event, tmp_path, "alpha") == {}
    with path.open("ab") as stream:
        stream.write(pair[:-2])
    adapter.handle(event, tmp_path, "alpha")
    assert json.loads((folder / "meta.json").read_text())["transcript_pos"]["pos"] == len(pair)
    with path.open("ab") as stream:
        stream.write(pair[-2:])
    adapter.handle(event, tmp_path, "alpha")
    adapter.handle(event, tmp_path, "alpha")
    text = (folder / "chat.md").read_text(encoding="utf-8")
    assert text.count("**User**: hello") == text.count("**Agent**: answer") == 2
    assert "private" not in text
    assert json.loads((folder / "meta.json").read_text())["transcript_pos"]["pos"] == 2 * len(pair)
    monkeypatch.setattr(adapter.msgs, "stop_notice", lambda *a, **kw: "Read messages {} for msg_example.")
    assert adapter.handle(event, tmp_path, "alpha") == {"decision": "continue", "reason": "Read messages {} for msg_example."}
    assert adapter.handle({**event, "continuationActive": True}, tmp_path, "alpha") == {}


def test_an_ide_shared_by_two_chats_has_no_guessed_mcp_author(tmp_path, monkeypatch):
    from backend.routers import schema_api

    monkeypatch.setattr(schema_api, "process_started", lambda _: None)
    for agent, pids in (("ag-aaaa0001", [11, 99]), ("ag-bbbb0002", [22, 99])):
        (tmp_path / f"{agent}.json").write_text(json.dumps({"agent_id": agent, "pids": pids}))
    selected, _ = schema_api._crumb_by_process(tmp_path, "11,99", antigravity=True)
    assert selected["agent_id"] == "ag-aaaa0001"
    assert schema_api._crumb_by_process(tmp_path, "99", antigravity=True) == (None, "ambiguous")
