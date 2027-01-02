"""A captured operator message can grant one scoped scheduling transaction."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from backend import mcp, msgledger
from backend.csvio import read_rows
from tests.conftest import make_task
from tests.test_capture import capture
from tests.test_membership_tools import A, world  # noqa: F401


def _open(root: Path, message: str):
    cap = capture.TurnCapture(root, "ALPHA", A)
    cap.note_origin("claude-code", "session-a")
    return cap, cap.open_turn(message, session_ref="session-a")


def _patch(task_id, **more):
    return {"id": task_id, "due_date": "2026-12-22", **more}


def _apply(tool, turn, *changes):
    return tool.call("task_control", {"op": "due", "turn": turn, "changes": list(changes)})


def test_due_applies_named_tasks_once_and_reports_values(world):  # noqa: F811
    tool, client, root = world
    first = make_task(client, "First", project="ALPHA")
    second = make_task(client, "Second", project="ALPHA")
    other = make_task(client, "Unrelated", project="ALPHA")
    _, signals = _open(root, f"#due {first} and {second}. Put both on 22 December. Revisit monthly.")
    turn = signals["turn_number"]
    assert "MCP tool task_control {op: \"due\"" in capture.format_signals(signals)
    before = (root / "tasks.csv").read_bytes()
    with pytest.raises(mcp.ApiError, match="Outside"):
        _apply(tool, turn, _patch(first), _patch(other))
    assert (root / "tasks.csv").read_bytes() == before
    patches = [_patch(first, resurface_on="2026-12-22", resurface_every_days=30), _patch(second)]
    result = _apply(tool, turn, *patches)
    assert result["changes"] == patches
    rows = {row["id"]: row for row in read_rows(root / "tasks.csv")}
    assert rows[first]["resurface_every_days"] == "30" and rows[second]["due_date"] == "2026-12-22"
    for task_id in (first, second):
        event = next(row for row in read_rows(root / "task_events.csv") if row["task_id"] == task_id and row["field"] == "due")
        assert event["actor"] == A and f"turn {turn}" in event["new_value"]
    with pytest.raises(mcp.ApiError, match="already used"):
        _apply(tool, turn, _patch(first, due_date="2027-01-01"))


@pytest.mark.parametrize(("tag", "status"), [("#now-todo", "todo"), ("#task", "agent")])
def test_due_authorizes_the_card_created_in_the_same_message(world, tag, status):  # noqa: F811
    tool, _, root = world
    _, signals = _open(root, f"{tag} #due Revisit the terminal branch in three weeks.")
    card = tool.call("write_entry", {"lens": "task", "fields": {
        "title": "Revisit the terminal branch", "status": status, "tags": "ag_followup",
    }})
    task_id = card["metadata"]["id"]
    patch = _patch(task_id, resurface_on="2026-12-22", resurface_every_days=21)
    assert _apply(tool, signals["turn_number"], patch)["changes"] == [patch]


@pytest.mark.parametrize("message", ["later", "#mute #due {task}", "###now-todo #due {task}"])
def test_due_requires_an_active_operator_tag(world, message):  # noqa: F811
    tool, client, root = world
    task = make_task(client, "Scoped", project="ALPHA")
    _, signals = _open(root, message.format(task=task))
    with pytest.raises(mcp.ApiError, match="403"):
        _apply(tool, signals["turn_number"], _patch(task))


def test_agent_message_cannot_grant_due(world):  # noqa: F811
    tool, client, root = world
    task = make_task(client, "Scoped", project="ALPHA")
    msg = msgledger.add(root, project="ALPHA", from_agent="cc-other",
                        to_agent=A, text=f"#due {task}")
    _, signals = _open(root, msgledger.wake_text(msg))
    assert "MCP tool task_control {op: \"due\"" not in capture.format_signals(signals)
    with pytest.raises(mcp.ApiError, match="403"):
        _apply(tool, signals["turn_number"], _patch(task))


@pytest.mark.parametrize("patch", [
    {"due_date": "2026-02-30"}, {"resurface_every_days": True},
    {"resurface_every_days": -5}, {"resurface_every_days": 999_999_999},
    {"resurface_to": "doing"}, {"priority": "high"},
])
def test_invalid_values_do_not_consume_the_grant(world, patch):  # noqa: F811
    tool, client, root = world
    task = make_task(client, "Schedule", project="ALPHA")
    _, signals = _open(root, f"#due {task}")
    turn = signals["turn_number"]
    before = (root / "tasks.csv").read_bytes()
    with pytest.raises(mcp.ApiError, match="422"):
        _apply(tool, turn, _patch(task, **patch))
    assert (root / "tasks.csv").read_bytes() == before
    assert _apply(tool, turn, _patch(task))["changes"] == [_patch(task)]


def test_due_expires_after_the_next_turn_and_rejects_other_sessions(world):  # noqa: F811
    tool, client, root = world
    task = make_task(client, "Scoped", project="ALPHA")
    cap, signals = _open(root, f"#due {task}")
    turn = signals["turn_number"]
    wrong = client.post("/api/tasks/due", headers={mcp.VIA_HEADER: mcp.VIA_VALUE}, json={
        "agent_id": A, "chat_project": "ALPHA", "session_id": "different", "turn": turn, "changes": [_patch(task)],
    })
    assert wrong.status_code == 403
    cap.open_turn("Something else", session_ref="session-a")
    with pytest.raises(mcp.ApiError, match="403"):
        _apply(tool, turn, _patch(task))


def test_due_concurrent_requests_spend_one_grant(world):  # noqa: F811
    tool, client, root = world
    first = make_task(client, "First", project="ALPHA")
    second = make_task(client, "Second", project="ALPHA")
    _, signals = _open(root, f"#due {first} {second}")
    turn = signals["turn_number"]

    def apply(task):
        try:
            return _apply(tool, turn, _patch(task))
        except mcp.ApiError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, [first, second]))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert sum("already used" in result for result in results if isinstance(result, str)) == 1


def test_due_expires_when_the_agent_answers_and_a_new_grant_can_follow(world):  # noqa: F811
    tool, client, root = world
    task = make_task(client, "Schedule", project="ALPHA")
    cap, first = _open(root, f"#due {task} on 22 Dec.")
    cap.complete_turn("I did not schedule it.")
    with pytest.raises(mcp.ApiError, match="403"):
        _apply(tool, first["turn_number"], _patch(task))
    second = cap.open_turn(f"#due {task} on 23 Dec.", session_ref="session-a")
    patch = _patch(task, due_date="2026-12-23")
    assert _apply(tool, second["turn_number"], patch)["changes"] == [patch]


def test_due_does_not_bypass_task_project_membership(world):  # noqa: F811
    tool, client, root = world
    task = make_task(client, "Another project's card", project="GAMMA")
    _, signals = _open(root, f"#due {task}")
    before = (root / "tasks.csv").read_bytes()
    with pytest.raises(mcp.ApiError, match="403.*GAMMA"):
        _apply(tool, signals["turn_number"], _patch(task))
    assert (root / "tasks.csv").read_bytes() == before


def test_due_replays_only_history_after_an_interrupted_commit(world, monkeypatch):  # noqa: F811
    from fastapi import HTTPException

    from backend import duelib, sudolib

    _, client, root = world
    first = make_task(client, "First", project="ALPHA")
    second = make_task(client, "Second", project="ALPHA")
    _, signals = _open(root, f"#due {first} and {second} on 22 December.")
    store = client.app.state.store
    store.rebuild()
    chat = sudolib.Chat(A, "ALPHA", "session-a")
    turn = signals["turn_number"]

    def interrupted(*_):
        raise OSError("simulated history failure")

    with monkeypatch.context() as patch:
        patch.setattr(sudolib, "_history", interrupted)
        with pytest.raises(OSError, match="simulated history failure"):
            duelib.apply(store, chat, turn, [_patch(first)])
    with pytest.raises(HTTPException, match="already used"):
        duelib.apply(store, chat, turn, [_patch(second)])
    rows = {row["id"]: row for row in read_rows(root / "tasks.csv")}
    assert rows[first]["due_date"] == "2026-12-22" and not rows[second]["due_date"]
    assert sum(row["task_id"] == first and row["field"] == "due"
               for row in read_rows(root / "task_events.csv")) == 1


def test_due_keeps_the_requested_fields_on_a_completed_recurring_card(world):  # noqa: F811
    tool, client, root = world
    task = make_task(client, "Recurring", status="done", project="ALPHA",
                     resurface_on="2026-12-21", resurface_every_days="30")
    _, signals = _open(root, f"Clear the return date for {task} #due")
    patch = {"id": task, "resurface_on": ""}
    assert _apply(tool, signals["turn_number"], patch)["changes"] == [patch]
    row = next(r for r in read_rows(root / "tasks.csv") if r["id"] == task)
    assert row["status"] == "done" and row["resurface_every_days"] == "30"
    assert row["resurface_on"] == ""


def test_due_checks_each_current_task_membership_inside_the_write_lock(world, monkeypatch):  # noqa: F811
    from backend import memberships

    tool, client, root = world
    tasks = [make_task(client, name, project="ALPHA") for name in ("First", "Second")]
    _, signals = _open(root, f"#due {' and '.join(tasks)} on 22 Dec.")
    check = memberships.may_write_row
    checked = []

    def spy(store, *args):
        checked.append(store.source_files_lock.locked())
        return check(store, *args)

    monkeypatch.setattr(memberships, "may_write_row", spy)
    _apply(tool, signals["turn_number"], *[_patch(task) for task in tasks])
    assert checked == [True, True]
