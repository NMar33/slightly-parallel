"""Every MCP tool, called through the real translator against the real gated
server, reaches its router: the gate refuses none of them. The gate's path
list (server._MCP_WRITE_PATHS) is kept by hand beside the translator; the
#undo tools shipped refused because the list missed them.
Here a new tool that posts somewhere the list does not name fails CI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import mcp, mcp_args
from backend import server as _server
from backend.server import MCP_NEEDS_AGENT, MCP_PATH_REFUSAL, MCP_REFUSAL, _WRITE_TOOLS, create_app

AGENT = "cc-alpha123"
GATE_REFUSALS = (MCP_PATH_REFUSAL, MCP_REFUSAL, MCP_NEEDS_AGENT)

# Arguments that get each tool as far as its request; the router may still
# refuse them (no such task, no request in the chat): that is not the gate.
ARGS: dict[str, dict[str, Any]] = {
    "write_entry": {"lens": "decision", "fields": {"decision": "chose sqlite", "why": "small"}},
    "update_entry": {"lens": "decision", "id": "dc_none", "changes": {"why": "x"}},
    "interpret": {"lens": "vision", "id": "vs_none", "text": "x"},
    "undo_propose": {"ids": ["vs_none"]},
    "task": {"op": "start"},
    "task_control": {"op": "after_done", "numbers": [1], "id": None},
    "standup_postpone": {"date": "2609-17", "hours": 4},
    "standup_material": {"date": "2609-17", "claim": True},
    "map_write": {"map": {"template": "tool", "rows": []}, "note": "x"},
    "architecture_page": {"text": "x", "note": "x"},
    "core_new": {"name": "x", "type": "feature", "text": "x"},
    "core_attach": {"id": "cr_none", "message": f"{AGENT}#1"},
    "publish_write": {"id": "pu_none", "links": [{"title": "x", "url": "https://example.org"}]},
    "entrypoint_stop": {"id": "ep_none", "text": "stopped at the voice"},
    "entrypoint_way": {"id": "ep_none", "way": {"name": "x", "kind": "site", "url": "https://example.org"}},
    "entrypoint_shot": {"id": "ep_none", "way_id": "ew_none", "path": __file__},
    "entrypoint_offer": {"name": "the install film"},
    "entrypoint_ask": {"id": "ep_none", "name": "the install film"},
    "entrypoint_answer": {"number": 1},
    "carry_brief": {"message": f"{AGENT}#1", "text": "x"},
    "note_write": {"text": "# A note", "kind": "context"},
    "note_image": {"id": "nt_none", "path": __file__},
    "note_subscribe": {"id": "nt_none"},
    "message": {"to": "cc-none000", "text": "x"},
    "chat_mark": {"mark": [{"topic": "new", "turns": [1], "importance": 2, "log": "Checked the gate."}]},
}


class _GatedApi(mcp.Api):
    """The translator's client, sending its requests into the test app."""

    def __init__(self, client: TestClient) -> None:
        super().__init__("http://testserver")
        self.client = client
        self.calls: list[tuple[str, str, int, str]] = []

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        r = self.client.request(method, path, json=body,
                                headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
        try:
            detail = str(r.json().get("detail", "")) if r.status_code >= 400 else ""
        except (ValueError, AttributeError):
            detail = r.text
        self.calls.append((method, path.split("?")[0], r.status_code, detail))
        if r.status_code >= 400:
            busy = r.status_code == 503 and r.headers.get("Retry-After")
            raise (mcp.BusyServer if busy else mcp.ApiError)(f"{r.status_code}: {detail}", r.status_code)
        return r.json()


@pytest.fixture()
def translator(data_root: Path, monkeypatch):
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": "alpha", "agent_id": AGENT,
                                      "session_id": "session-alpha", "identity_source": "process"})
    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as c:
        yield mcp.Translator(_GatedApi(c), cwd=str(data_root))


def _run(tr: mcp.Translator, tool: str) -> list[tuple[str, str, int, str]]:
    api = tr.api
    assert isinstance(api, _GatedApi)
    before = len(api.calls)
    try:
        # An id for the tools that take one: another argument is refused (mcp_args).
        given = {"id": "x_none"} if "id" in mcp_args.accepts(tool) else {}
        tr.call(tool, {**given, **ARGS.get(tool, {})})
    except mcp.ApiError:
        pass  # refused by its router, or by the translator before a request
    return api.calls[before:]


#: Every op of the two task tools that write, with arguments that reach its route.
TASK_CALLS: dict[tuple[str, str], dict[str, Any]] = {
    ("task", "create"): {"title": "x"}, ("task", "start"): {"id": "tk_none"}, ("task", "update"): {"id": "tk_none", "note": "x"},
    ("task", "done"): {"id": "tk_none", "summary": "x"}, ("task", "park"): {"id": "tk_none", "reason": "x"},
    ("task_control", "batch"): {"stage": "to_launch", "human_attention": "may_need", "title": "x", "task_ids": ["tk_none"]},
    ("task_control", "propose"): {"changes": [
        {"task": "tk_none", "field": "status", "from": "todo", "to": "done", "reason": "Fixture"}]},
    ("task_control", "substage"): {"id": "tk_none", "substage": "verifying"},
    ("task_control", "after_done"): {"proposals": [{"title": "Check it on Windows", "line": "run on Linux only"}]},
    ("task_control", "evidence"): {"id": "tk_none", "items": [{"kind": "text", "title": "x"}]},
    ("task_control", "due"): {"turn": 1, "changes": [{"id": "tk_12345678", "due_date": "2026-12-22"}]},
    ("task_control", "commits"): {"id": "tk_none", "shas": ["abc1234"]},
    ("task_control", "move"): {"id": "tk_none", "project": "beta"},
    ("task_control", "topic"): {"id": "tk_none", "topic": "ep_none"},
    ("task_control", "story"): {"id": "tk_none", "story": "sr_none", "body": "x"},
}


def test_every_op_of_the_task_tools_reaches_its_route(translator) -> None:
    every = {("task", op) for op in mcp_args.TASK_OPS} | {("task_control", op) for op in mcp_args.TASK_CONTROL_OPS}
    assert set(TASK_CALLS) == every - {("task_control", "help")}
    for (tool, op), args in TASK_CALLS.items():
        at = len(translator.api.calls)
        try:
            translator.call(tool, {"op": op, **args})
        except mcp.ApiError:
            pass    # Refused by its router: no such task.
        calls = translator.api.calls[at:]
        assert any(method == "POST" for method, *_ in calls), (tool, op, calls)
        for _, path, status, detail in calls:
            assert not (status == 403 and any(r in detail for r in GATE_REFUSALS)), (tool, op, path, detail)
            assert status not in (404, 405) or "tk_none" in detail or "sr_none" in detail, (tool, op, path, status, detail)
    assert "| `batch` |" in translator.call("task_control", {"op": "help"})


@pytest.mark.parametrize("tool", sorted(mcp.TOOLS))
def test_the_gate_lets_every_tool_through(translator, tool) -> None:
    calls = _run(translator, tool)
    assert calls, f"{tool} made no request: give it arguments in ARGS"
    for method, path, status, detail in calls:
        assert not (status == 403 and any(r in detail for r in GATE_REFUSALS)), \
            f"the gate refused {tool}: {method} {path} → {detail}"


def test_the_refusal_names_every_tool_that_writes(translator) -> None:
    # /memory/observe is best-effort read-path telemetry posted by search/chat_memory/task_thread.
    writes = {tool for tool in mcp.TOOLS
              if any(m == "POST" and not p.endswith("/memory/observe")
                     for m, p, *_ in _run(translator, tool))}
    # standup_material posts only to claim the day for the helper; memory_context
    # posts a structured JSON query body to read assembled context — neither writes.
    assert writes - {"standup_material", "memory_context"} == set(_WRITE_TOOLS)
