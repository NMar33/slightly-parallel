from pathlib import Path
from runpy import run_path

import pytest

PLAN = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "stub_agent_turn.py"


@pytest.mark.parametrize("name", ["slightly-parallel_write_entry", "mcp__slightly-parallel__write_entry"])
def test_stub_requests_a_real_tool_once_per_operator_turn(name):
    choose = run_path(str(PLAN))["choose"]
    history = [{"role": "user", "content": "#task sp-stub-task"}]
    assert choose(history, [name]) == (name, {"lens": "task", "fields": {
        "title": "Check the interactive stub task", "description": "Check the interactive stub task", "tags": ["ag_followup"],
    }})
    output = {"type": "function_call_output", "output": "created"}
    assert choose([*history, output], [name]) is None
    next_turn = {"role": "user", "content": [{"type": "text", "text": "#decision sp-stub-decision"}]}
    assert choose([*history, output, next_turn], [name])[1]["lens"] == "decision"


def test_stub_cannot_invent_an_unavailable_mcp_tool():
    choose = run_path(str(PLAN))["choose"]
    prompt = {"role": "user", "content": "#done tk_a123bcde sp-stub-done tk_a123bcde"}
    assert choose([prompt], ["shell"]) is None
    assert choose([prompt], ["mcp__slightly_parallel__task_control"]) == ("mcp__slightly_parallel__task_control", {"op": "after_done"})


def test_opencode_stub_loads_a_skill_once_after_the_mcp_result():
    plan = run_path(str(PLAN))
    choose = plan["choose"]
    write = "slightly-parallel_write_entry"
    offered = [write, "skill"]
    prompt = {"role": "user", "content": [{"type": "text", "text": "#task sp-stub-task-skill"}]}
    assert choose([prompt], offered)[0] == write
    call = {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_write", "name": write}]}
    result = {"type": "tool_result", "tool_use_id": "toolu_write", "content": "created"}
    after_write = [prompt, call, {"role": "user", "content": [result]}]
    assert choose(after_write, offered) == ("skill", {"name": "write-a-task"})
    assert choose(after_write, [write]) is None
    for rejected in ({**result, "is_error": True}, {**result, "tool_use_id": "toolu_another"}):
        assert choose([prompt, call, {"role": "user", "content": [rejected]}], offered) is None
    skill = {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_skill", "name": "skill"}]}
    loaded = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_skill"}]}
    assert choose([*after_write, skill, loaded], offered) is None
    assert choose([*after_write, skill, loaded, prompt], offered)[0] == write


def test_a_turn_keeps_its_tool_answers_in_order_in_both_formats():
    stub = run_path(str(PLAN))
    prompt = {"role": "user", "content": [{"type": "text", "text": "Go Vega"}]}
    codex = [{"type": "function_call_output", "output": "one"}, {"type": "function_call_output", "output": [{"text": "two"}]}]
    claude = [{"role": "user", "content": [{"type": "tool_result", "content": "one"},
                                           {"type": "tool_result", "content": [{"type": "text", "text": "two"}]}]}]
    for answers, second in ((codex, "two"), (claude, "text\ntwo")):
        said, outputs, _ = stub["last_turn"]([{"role": "user", "content": "Go Sol"}, prompt, *answers], lambda text: "Go" in text)
        assert said.endswith("Go Vega") and outputs == ["one", second]
    assert stub["last_turn"]([prompt], lambda text: "Stop" in text)[0] == ""
    assert stub["named"](["shell", None, "mcp__sp__messages"], "messages") == "mcp__sp__messages"
