"""The core harness must deny an invalid write before the real MCP is called."""

import json
from pathlib import Path

import pytest


@pytest.fixture
def policy(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from core_mcp import Guard, Plan

    plan = Plan(tmp_path)
    forwarded = []

    def handle(message):
        forwarded.append(message)
        return {
            "id": message.get("id"),
            "result": {"isError": False, "content": [{"type": "text", "text": "{}"}]},
        }

    return plan, Guard(plan.policy, plan.trace, handle, lambda _: []), forwarded


def request(name, args):
    return {"id": 1, "jsonrpc": "2.0", "method": "tools/call", "params": {"name": name, "arguments": args}}


@pytest.mark.parametrize(("tool", "args"), [
    ("write_entry", {"lens": "task"}),
    ("checkup", {"project": "side-effect"}),
    ("task_control", {"op": "after_done"}),
    ("checkup", None),
])
def test_rejects_wrong_call_before_dispatch_and_stays_closed(policy, tool, args):
    plan, guard, forwarded = policy
    plan.start("checkup", [["checkup", {}]])
    assert guard.dispatch(request(tool, args))["result"]["isError"]
    assert guard.dispatch(request("checkup", {}))["result"]["isError"]
    assert not forwarded
    count, why = plan.result()
    assert count == 0 and why.startswith("MCP rejected unexpected call in checkup")


def test_accepts_exact_calls_in_order_and_rejects_extra_calls(policy):
    plan, guard, forwarded = policy
    plan.start("two reads", [["checkup", {}], ["task_control", {"op": "after_done"}]])
    first, second = request("checkup", {}), request("task_control", {"op": "after_done"})
    assert not guard.dispatch(first)["result"]["isError"]
    assert plan.result() == (1, "")
    assert not guard.dispatch(second)["result"]["isError"]
    assert plan.result() == (2, "")
    assert guard.dispatch(second)["result"]["isError"]
    assert forwarded == [first, second]
    assert json.loads(plan.trace.read_text().splitlines()[2])["request"] == second


@pytest.mark.parametrize("args", [
    {"action": "test_and_commit"},
    {"action": "edit", "path": "../calc.py"},
])
def test_calculator_fixture_refuses_calls_outside_the_exact_plan(policy, tmp_path, args):
    from core_mcp import FIXTURE_TOOL

    plan, guard, forwarded = policy
    guard.fixture = tmp_path.resolve()
    calculator = tmp_path / "calc.py"
    calculator.write_text("initial calculator\n", encoding="utf-8")
    plan.start("edit", [[FIXTURE_TOOL, {"action": "edit"}]])
    assert guard.dispatch(request(FIXTURE_TOOL, args))["result"]["isError"]
    assert guard.dispatch(request(FIXTURE_TOOL, {"action": "edit"}))["result"]["isError"]
    assert calculator.read_text(encoding="utf-8") == "initial calculator\n"
    assert not forwarded


def test_plan_checks_entire_scan_arguments_after_the_trigger_is_known(policy):
    from core_mcp import file_fields, form_fields, requests_for_scan, scan_fields

    plan, guard, forwarded = policy
    plan.start("#scan", requests_for_scan())
    counters = dict(files_n=2, lines_add=18, lines_del=0, decisions_n=1)
    responses = iter([{"counters": counters}, {"metadata": {"id": "sn_abcdef12"}}, {}, {}])

    def handle(message):
        forwarded.append(message)
        return {"result": {"isError": False, "content": [{"text": json.dumps(next(responses))}]}}

    guard.handle = handle
    valid = [
        request("scan_material", {}),
        request("write_entry", {"lens": "scan", "fields": scan_fields(counters)}),
        request("write_entry", {"lens": "file", "fields": file_fields("sn_abcdef12")}),
        request("write_entry", {"lens": "architecture", "fields": form_fields("sn_abcdef12")}),
    ]
    for call in valid[:3]:
        assert not guard.dispatch(call)["result"]["isError"]
    assert guard.dispatch(request("write_entry", {"lens": "architecture", "fields": form_fields("sn_bad")}))["result"]["isError"]
    assert forwarded == valid[:3]



def test_report_cannot_write_to_a_different_task(policy):
    plan, guard, forwarded = policy
    plan.start("#done", [["task_control", {"op": "after_done"}], ["task", {"op": "done", "id": "tk_expected", "summary": "Done."}]])
    done = request("task_control", {"op": "after_done"})
    assert not guard.dispatch(done)["result"]["isError"]
    assert guard.dispatch(request("task", {"op": "done", "id": "tk_other", "summary": "Done."}))["result"]["isError"]
    assert forwarded == [done]


@pytest.mark.parametrize(("fields", "reason"), [
    ({"title": "Not the requested title"}, "arguments.fields.title differs from the fixture"),
    ({}, "arguments.fields is missing title"),
    ({"title": "Fixture", "random-field-name": "random-field-value"}, "arguments.fields has 1 extra field"),
    ("random-field-value", "arguments.fields has the wrong type"),
])
def test_rejection_reports_the_differing_fixture_field_without_echoing_arguments(policy, fields, reason):
    plan, guard, forwarded = policy
    plan.start("task fixture", [["write_entry", {"lens": "task", "fields": {"title": "Fixture"}}]])
    assert guard.dispatch(request("write_entry", {"lens": "task", "fields": fields}))["result"]["isError"]
    assert plan.result() == (0, f"MCP rejected unexpected call in task fixture ({reason})")
    assert not forwarded


def test_a_top_level_project_the_fixture_names_passes_and_no_other_shape(policy):
    """Codex sent write_entry's project top-level, the product's one shape
    (run 45783161798). The fixture names it; any other shape is
    refused before the product."""
    plan, guard, forwarded = policy
    fixture = {"lens": "task", "project": "calc", "fields": {"title": "Fixture"}}
    plan.start("task fixture", [["write_entry", fixture]])
    top = request("write_entry", fixture)
    assert not guard.dispatch(top)["result"]["isError"]
    assert forwarded == [top]
    for args in ({"lens": "task", "fields": {"title": "Fixture", "project": "calc"}},
                 {"lens": "task", "fields": {"title": "Fixture"}}):
        plan.start("task fixture", [["write_entry", fixture]])
        guard.failed = False
        assert guard.dispatch(request("write_entry", args))["result"]["isError"]
    assert forwarded == [top]


def test_an_argument_the_fixture_does_not_name_never_reaches_the_product(policy):
    """The proposals after #done change cards: a fixture without them must not let them
    through, even though the product's tool takes them."""
    plan, guard, forwarded = policy
    plan.start("#done", [["task_control", {"op": "after_done"}]])
    assert guard.dispatch(request("task_control", {"op": "after_done", "proposals": [{"title": "x", "line": "y"}]}))["result"]["isError"]
    assert not forwarded


def test_an_argument_the_product_does_not_take_is_refused_without_echoing_it(policy):
    plan, guard, forwarded = policy
    plan.start("checkup", [["checkup", {"not_an_argument": 1}]])
    assert guard.dispatch(request("checkup", {"not_an_argument": 1}))["result"]["isError"]
    assert not forwarded
    assert plan.result() == (0, "MCP rejected unexpected call in checkup (arguments has 1 unadvertised field)")


def test_the_guards_allowlist_is_the_products_table(monkeypatch):
    """The stand reads backend/mcp_args.py; it keeps no list of its own."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import core_mcp

    from backend import mcp_args

    assert core_mcp.mcp_args.TOOL_ARGS == mcp_args.TOOL_ARGS
    assert core_mcp.mcp_args.PROJECT_TOOLS == mcp_args.PROJECT_TOOLS
    every = set().union(*mcp_args.TOOL_ARGS.values()) | {"not_an_argument"}
    for tool in mcp_args.TOOL_ARGS:
        refused = set(core_mcp.not_taken(tool, dict.fromkeys(every, 1)))
        assert every - refused == mcp_args.accepts(tool), tool


def test_refused_call_reports_advertised_argument_keys_without_exporting_payload(policy, tmp_path):
    from common import Report

    plan, guard, forwarded = policy
    plan.start("#decision", [["write_entry", {"lens": "decision", "fields": {"weight": "normal"}}]])
    def handle(message):
        if message["method"] != "tools/list":
            forwarded.append(message)
            return None
        return {"result": {"tools": [{
            "name": "write_entry",
            "inputSchema": {"properties": {"lens": {}, "project": {}, "fields": {}}},
        }]}}

    guard.handle = handle
    guard.dispatch({"id": 1, "method": "tools/list"})
    args = {
        "lens": "decision",
        "fields": {"weight": "normal"},
        "project": "private-project-value",
        "private-unadvertised-key": "private-unadvertised-value",
    }
    assert guard.dispatch(request("write_entry", args))["result"]["isError"]
    assert not forwarded

    report = Report()
    report.add("core", "#decision: the operator turn and answer are captured", False, plan.result()[1])
    path = tmp_path / "report.json"
    report.write(path)
    [check] = json.loads(path.read_text(encoding="utf-8"))["checks"]
    assert 'argument keys: fields, lens, project (1 unadvertised)' in check["detail"]
    assert "private-" not in check["detail"]
