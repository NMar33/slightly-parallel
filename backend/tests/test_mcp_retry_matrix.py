"""Replay a write through the real MCP translator, gate, router and disk."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

import pytest
from fastapi.testclient import TestClient

from backend import mcp, mcp_args, msgdeliver, msgledger, taskretry, writekeys
from backend import server as server_module
from backend.archvocab import GROUPS
from backend.entities import ENTITIES
from backend.routers.schema_api import build_schema
from backend.server import create_app
from tests.conftest import make_chat
from tests.test_mcp_tools_pass_the_gate import _GatedApi
from tests.test_mcp_write_keys import ACTOR, PEER, PROJECT, _rows
from tests.test_repomap import MAP

LENSES = {
    "activity": {"headline": "Pair on the fixture", "start_time": "10:00", "end_time": "10:30"},
    "architecture": {"checked": list(GROUPS)},
    "decision": {"decision": "Keep one decision", "why": "Fixture"},
    "file": {"summary": "Keep one file entry"},
    "goal": {"headline": "Keep one goal"},
    "idea": {"headline": "Keep one idea"},
    "problem": {"problem": "Keep one problem"},
    "scan": {"summary": "Keep one scan"},
    "snippet": {"headline": "Keep one snippet"},
    "standup": {"summary": "Keep one standup", "for_date": "2612-03"},
    "task": {"title": "Keep one task", "description": "Fixture", "status": "agent", "tags": ["ag_bug"]},
    "vision": {"headline": "Keep one vision"},
}
KEYED = {
    "map_write", "message", "note_write", "task_report",
    "task_agent_move", "task_takeover", "task_assess",
    "task_entry_write", "control_center_batch", "chat_mark",
}
UNKEYED = {
    "architecture_page", "artifact_write", "carry_brief", "core_attach", "core_new", "core_note", "core_off",
    "doc_version", "easy_take", "entrypoint_answer", "entrypoint_ask", "entrypoint_shot", "entrypoint_stop",
    "entrypoint_way", "interpret", "messages", "next_tasks", "note_image", "note_subscribe", "propose_changes", "publish_write",
    "skill_draft", "standup_postpone", "task_commits", "task_done", "task_due", "task_evidence", "task_move",
    "task_story", "task_topic", "undo_apply", "undo_propose", "undo_restore", "update_entry", "usage_prices_write",
}
CASES = sorted(set(LENSES) | KEYED | {"task_update"})
SECOND_MAP = {**MAP, "notes": {"shape": "A new map"}}


def test_every_mcp_write_and_lens_has_a_retry_decision():
    assert KEYED | {"write_entry"} == mcp_args.WRITE_KEY_TOOLS
    assert KEYED | UNKEYED | {"write_entry", "task_update"} == set(server_module._WRITE_TOOLS)
    # AgentOps stores command receipts in its own journal. Reads never take a retry key.
    from backend.agentops import tools as ops_tools

    journaled = {"team_spawn", "team_replace", "team_control"}
    assert set(ops_tools.SUMMARIES) == journaled | {"team_status"}
    from backend.agentops.registry_transfer import HANDLERS, OUTSIDE

    assert set(HANDLERS) | set(OUTSIDE) == set(ops_tools.RESOURCE_FIELDS)
    assert not set(HANDLERS) & set(OUTSIDE)
    assert {"extend", "transfer", "release"} <= HANDLERS.keys()
    from backend.agentops.team_control import HANDLERS as OPS

    assert set(OPS) | {"help"} == set(ops_tools.CONTROL)
    # Each field of each op has a place in the one flat shape, and no field of the shape is without an op.
    assert set(mcp_args.TOOL_ARGS["team_control"]) == {"op", "project", "request_id", "team_id", "expected_version"}.union(
        *ops_tools.CONTROL.values())
    # The comment and one-shot story have request IDs outside WRITE_KEY_TOOLS.
    assert {name for name, args in mcp_args.TOOL_ARGS.items() if "request_id" in args} == (
        mcp_args.WRITE_KEY_TOOLS | journaled | {"task_update", "task_story"}
    )
    assert set(LENSES) == {lens["name"] for lens in build_schema()["lenses"] if lens["agent_write"]}


def _case(kind, tr, client):
    if kind in LENSES:
        fields = dict(LENSES[kind])
        if kind == "architecture":
            scan = tr.call("write_entry", {"lens": "scan", "fields": {"summary": "Trigger"}})
            fields["trigger_id"] = scan["metadata"]["id"]
        return "write_entry", {"lens": kind, "fields": fields}
    if kind in {"task_update", "task_report"}:
        made = client.post("/api/tasks", json={"project": PROJECT, "actor": "operator", "title": "Report here"})
        made.raise_for_status()
        field = "comment" if kind == "task_update" else "summary"
        return kind, {"id": made.json()["metadata"]["id"], field: "One intended write"}
    if kind in {"task_agent_move", "task_takeover", "task_assess", "task_entry_write", "control_center_batch"}:
        made = client.post("/api/tasks", json={"project": PROJECT, "actor": "operator", "title": f"4D {kind}"})
        made.raise_for_status()
        tid = made.json()["metadata"]["id"]
        if kind == "task_agent_move":
            return kind, {"id": tid, "agent_status": "doing", "agent_substage": "working", "reason": "One intended write"}
        if kind == "task_takeover":
            return kind, {"id": tid, "expected_seq": 0, "reason": "One intended write"}
        if kind == "task_entry_write":
            return kind, {"id": tid, "entry_class": "decision", "kind": "question", "headline": "One intended question"}
        if kind == "control_center_batch":
            return kind, {
                "stage": "to_launch",
                "human_attention": "may_need",
                "title": "One intended batch",
                "task_ids": [tid],
                "sections": [{"task_id": tid, "slice_md": "One intended slice"}],
            }
        return kind, {"id": tid, "complexity": "simple", "comment": "One intended write"}
    return kind, {
        "map_write": {"map": MAP, "note": "One map"},
        "message": {"to": PEER, "text": "One message"},
        "note_write": {"text": "# One note\n\nKeep this content.", "kind": "context"},
        "chat_mark": {"mark": [{"topic": "new", "turns": [1], "importance": 2, "log": "Recorded turn one."}]},
    }[kind]


def _records(root, kind):
    if kind == "message":
        return [row for row in msgledger.read_rows(root) if row["from_agent"] == ACTOR]
    if kind == "map_write":
        paths = sorted((root / "projects" / PROJECT / "map").glob("v*.json"))
        return [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    if kind in {"task_report", "task_update"}:
        field = "agent_report" if kind == "task_report" else "comment"
        return [row for row in _rows(root, "task_events.csv") if row["field"] == field]
    if kind in {"task_agent_move", "task_takeover"}:
        return list(_rows(root, "task_agent_state.csv"))
    if kind == "task_assess":
        return list(_rows(root, "task_assessments.csv"))
    if kind == "task_entry_write":
        return list(_rows(root, "task_entries.csv"))
    if kind == "control_center_batch":
        return list(_rows(root, "control_center_batches.csv"))
    if kind == "chat_mark":
        p = root / "projects" / PROJECT / "chats" / ACTOR / "memory" / "fragments.json"
        return list((json.loads(p.read_text(encoding="utf-8")).get("items") or [])) if p.is_file() else []
    path = "note_versions.csv" if kind == "note_write" else "scans.csv" if kind == "scan" else ENTITIES[kind].csv
    return [row for row in _rows(root, path) if kind != "architecture" or row["op"] == "check"]


def _target(kind, reply):
    if kind == "architecture":
        return reply["check_id"]
    if kind == "message":
        return reply["message"]["id"]
    if kind == "map_write":
        return reply["n"]
    if kind == "note_write":
        return reply["id"], reply["version"]
    if kind == "task_update":
        return reply["task"]["id"]
    if kind == "task_report":
        return reply["handover_note_id"]
    if kind in {"task_agent_move", "task_takeover"}:
        return reply["op_id"], reply["agent_state"]["seq"]
    if kind == "task_assess":
        return reply["op_id"], reply["assessment"]["seq"]
    if kind == "task_entry_write":
        return reply["op_id"], reply["entry"]["entry_id"]
    if kind == "control_center_batch":
        return reply["op_id"], reply["batch_id"], reply["note_id"]
    if kind == "chat_mark":
        return tuple(reply["created_topics"]), tuple(reply["created_fragments"])
    return reply["metadata"]["id"]


class _LostAnswer(_GatedApi):
    key = ""
    committed = None

    def post(self, path, body):
        answer = super().post(path, body)
        if self.committed is None:
            self.key = body["request_id"]
            self.committed = answer
            raise mcp.UncertainWrite("The response was lost")
        return answer


def _overlap(client, root, tool, args, monkeypatch):
    entered, second, release = Event(), Event(), Event()
    claim = Lock()

    def pause():
        with claim:
            first = not entered.is_set()
            (entered if first else second).set()
        if first:
            assert release.wait(10)

    key = writekeys.key
    fingerprint = taskretry.fingerprint

    def gated_key(body, agent):
        if body.get("request_id") == "same-intent":
            pause()
        return key(body, agent)

    def gated_comment(*parts):
        if parts == (ACTOR, "same-intent"):
            pause()
        return fingerprint(*parts)

    if tool == "task_update":
        monkeypatch.setattr(taskretry, "fingerprint", gated_comment)
    else:
        monkeypatch.setattr(writekeys, "key", gated_key)

    def submit():
        return mcp.Translator(_GatedApi(client), cwd=str(root)).call(tool, {**args, "request_id": "same-intent"})

    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(submit)
        try:
            assert entered.wait(8), "first request never reached its server write"
            two = pool.submit(submit)
            assert second.wait(8), "retry never reached its server write"
        finally:
            release.set()
        answers = [one.result(8), two.result(8)]
    first, replay = sorted(answers, key=lambda reply: bool(reply.get("existing")))
    return first, replay


def _configure(monkeypatch):
    monkeypatch.setenv("SP_EXAMPLES", "0")
    monkeypatch.setattr(server_module.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {
        "project": PROJECT, "agent_id": ACTOR, "session_id": "test-session", "identity_source": "thread",
    })
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (False, "fixture only"))


def _app(root):
    return create_app(data_root=root, watch=False, run_monitor=False)


def _separate(tr, tool, args, kind):
    if kind == "map_write":
        # The map deliberately coalesces unchanged content across keys.
        args = {**args, "map": SECOND_MAP}
    elif kind == "standup":
        # The project has only one standup per covered day.
        args = {**args, "fields": {**args["fields"], "for_date": "2612-02"}}
    elif kind == "task_takeover":
        args = {**args, "expected_seq": 1}
    return tr.call(tool, {**args, "request_id": "deliberate-second-intent"})


def _restart_worker():
    root, tool, args, kind, key = json.load(sys.stdin)
    with pytest.MonkeyPatch.context() as patch:
        _configure(patch)
        with TestClient(_app(Path(root))) as client:
            tr = mcp.Translator(_GatedApi(client), cwd=root)
            replay = tr.call(tool, {**args, "request_id": key})
            records = _records(Path(root), kind)
            other = _separate(tr, tool, args, kind)
    print(json.dumps([replay, records, other]))


def _retry_after_process_restart(root, tool, args, kind, key):
    worker = "import tests.conftest; from tests.test_mcp_retry_matrix import _restart_worker; _restart_worker()"
    got = subprocess.run([sys.executable, "-c", worker], cwd=Path(__file__).resolve().parents[1],
                         input=json.dumps([str(root), tool, args, kind, key]), capture_output=True,
                         encoding="utf-8", timeout=30)
    assert got.returncode == 0, got.stdout + got.stderr
    return json.loads(got.stdout.splitlines()[-1])


@pytest.mark.heavy
@pytest.mark.parametrize("kind", CASES)
@pytest.mark.parametrize("scenario", ["lost", "overlap", "restart"])
def test_intended_write_retry_matrix(tmp_path, monkeypatch, kind, scenario):
    root = tmp_path / "data"
    for agent in (ACTOR, PEER):
        make_chat(root, PROJECT, agent, [("2026-12-03T00:10:00", "start", "ok")])
    (root / "settings.json").write_text('{"memory": {"enabled": true}}\n', encoding="utf-8")
    _configure(monkeypatch)
    with TestClient(_app(root)) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(root))
        tool, args = _case(kind, tr, client)
        if scenario == "overlap":
            with monkeypatch.context() as patch:
                first, replay = _overlap(client, root, tool, args, patch)
            committed = _records(root, kind)
        else:
            api = _LostAnswer(client)
            tr = mcp.Translator(api, cwd=str(root))
            with pytest.raises(mcp.UncertainWrite, match="Keep request_id"):
                tr.call(tool, args)
            first = api.committed
            assert first is not None
            committed = _records(root, kind)
            if scenario == "lost":
                replay = tr.call(tool, args)
        if scenario != "restart":
            records = _records(root, kind)
            other = _separate(tr, tool, args, kind)
    if scenario == "restart":
        replay, records, other = _retry_after_process_restart(root, tool, args, kind, api.key)

    assert replay["existing"] is True and _target(kind, first) == _target(kind, replay)
    assert len(committed) == 1 and records == committed
    assert not other.get("existing")
    final = _records(root, kind)
    assert len(final) == 2 and committed[0] in final
    if kind == "map_write":
        assert first["n"] < other["n"]
        assert [record["n"] for record in final] == [first["n"], other["n"]]
        assert [record["map"] for record in final] == [MAP, SECOND_MAP]
