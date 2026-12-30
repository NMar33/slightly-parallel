"""Every reason a person can read has a code, and every code still has its text in the program."""
import ast
import json
import re
from pathlib import Path

import pytest

from backend.agentops import contract as c
from backend.agentops import reasons
from tests.test_agentops_commands import page, post  # noqa: F401
from tests.test_agentops_org import world  # noqa: F401

SOURCES = sorted((Path(reasons.__file__).parent).glob("*.py"))
RAISED = {"InvalidWorkspace", "Occupied", "Unavailable", "Unconfirmed", "UncertainWorkspace"}


def shape(text):
    return re.sub(r"\{[^{}]*\}", "{}", text)


def sentences(node):
    """The literal texts of an expression, a formatted one with empty braces."""
    if isinstance(node, ast.IfExp):
        yield from sentences(node.body)
        yield from sentences(node.orelse)
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        yield next(sentences(node.left), "{}") + next(sentences(node.right), "{}")
    elif isinstance(node, ast.JoinedStr):
        yield "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)


def said(node):
    """The expressions that give a reason: an argument, a dictionary value or an assignment."""
    named = ("reason", "next_step")
    if isinstance(node, ast.Call):
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", "")
        yield from (k.value for k in node.keywords if k.arg in named)
        yield from node.args[1:2] if name in ("refuse", "HTTPException") else node.args[:1] if name in RAISED else []
    elif isinstance(node, ast.Dict):
        yield from (value for key, value in zip(node.keys, node.values)
                    if isinstance(key, ast.Constant) and key.value in named)
    elif isinstance(node, ast.Assign):
        for target in node.targets:
            if (getattr(target, "id", None) or getattr(getattr(target, "slice", None), "value", None)) in named:
                yield node.value


def written(source, name=""):
    """(file, line, text) of each sentence given as a reason. A single word is a state, not a sentence."""
    return [(name, node.lineno, text) for node in ast.walk(ast.parse(source)) for value in said(node)
            for text in sentences(value) if " " in text]


def test_each_written_reason_has_a_code_or_is_marked_internal():
    known = {shape(text) for text in reasons.REASONS.values()} | reasons.INTERNAL
    assert not [entry for path in SOURCES for entry in written(path.read_text(encoding="utf-8"), path.name)
                if entry[2] not in known]


@pytest.mark.parametrize("source", [
    'refuse(code, "Odd text")', 'Block(reason="Odd text")', 'row = {"reason": "Odd text"}', 'reason = "Odd text"',
    'row["reason"] = "Odd text"', 'refuse(code, "Odd " + "text")', 'raise Occupied("Odd text")'])
def test_the_guard_sees_each_way_to_give_a_reason(source):
    assert [entry[2] for entry in written(source)] == ["Odd text"]


def test_no_code_outlives_its_text():
    nodes = [node for path in SOURCES if path.name != "reasons.py"
             for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))]
    spelled = {text for node in nodes for text in sentences(node)}
    named = {key for node in nodes if isinstance(node, ast.Call) and ast.unparse(node.func) == "reasons.text"
             for key in sentences(node.args[0])}
    prefixes = {text.partition("{")[0] for text in reasons.REASONS.values() if "{" in text}
    lost = [key for key, text in reasons.REASONS.items() if key not in reasons.RETIRED and key not in named
            and shape(text) not in spelled and not ("{" in text and text.partition("{")[0] in prefixes & spelled)]
    assert not lost
    assert reasons.RETIRED <= set(reasons.REASONS)
    assert reasons.INTERNAL <= spelled and set(reasons.EARLIER.values()) <= reasons.REASONS.keys()


def test_the_page_reads_the_same_list():
    """The page's translations are checked against this file, so it must follow the table."""
    shared = (Path(__file__).parent / "fixtures" / "agentops_reasons.json").read_text(encoding="utf-8")
    assert json.loads(shared) == reasons.REASONS


def test_two_codes_never_share_a_text():
    texts = [shape(text) for text in reasons.REASONS.values()]
    assert len(texts) == len(set(texts))


@pytest.mark.parametrize(("text", "code", "values"), [
    ("Team is paused", "team_paused", None),
    ("An active graph grant is required", "active_grant_required", {"action": "graph"}),
    ("Verify created branch: gone: twice", "verify_created", {"step": "branch", "detail": "gone: twice"}),
    ("Decision: Ship it.\nThen rest.", "decision", {"decision": "Ship it.\nThen rest."}),
    ("Нужен ответственный координатор", "assign_responsible_coordinator", None),
    ("Something new", None, None),
])
def test_a_reason_is_found_with_its_values(text, code, values):
    found = reasons.find(text)
    assert (found.get("reason_code"), found.get("reason_args")) == (code, values)


def test_a_next_step_brings_its_values():
    step = reasons.text("choose_replacement", participation="aop_00000001", version=3)
    assert reasons.of("Team is paused", step) == {
        "reason_code": "team_paused", "next_step_code": "choose_replacement",
        "next_step_args": {"participation": "aop_00000001", "version": "3"}}


def test_the_page_gets_codes_beside_the_same_texts(page, world):  # noqa: F811
    from backend import app_settings
    from backend.agent_roles import SETTING

    block = c.Block(code=c.ErrorCode.TEAM_STOPPED, reason="Team is paused", next_step="Resume the team first")
    assert (block.reason_code, block.next_step_code) == ("team_paused", "resume_team_first")
    assert c.Block.model_validate(block.model_dump()) == block
    off = post(page, "ops_graph", "off", name="Atlas")
    assert off.status_code == 409 and off.json()["reason"] == "Team mode is off"
    assert off.json()["reason_code"] == "team_mode_off" and off.json()["code"] == "team_stopped"
    app_settings.save(world.data_root, {SETTING: True})
    plain = post(page, "ops_graph", "empty", name=" ")
    assert plain.status_code == 422 and plain.json()["detail"] == "Name required"
    assert plain.json()["reason_code"] == "name_required"
