"""A team's task and a compact on the real way to an agent: the server, tmux and a program in the pane."""
import time
from pathlib import Path

from backend import msgdeliver, msgledger, termlib
from backend.agentops import commands, contract as c, team_messages
from backend.agentops.store import Store
from backend.file_safety import acquire_flock
from tests.test_agent_message_hook import _run_hook
from tests.test_agent_messages import COORD, WORKER, _chat, _fake_agent, _logged, needs_tmux, term  # noqa: F401

SESSION = "w0rker01-0000-0000-0000-000000000000"


def seat(app, root):
    """COORD leads, WORKER works, both in project alpha."""
    assert app.post("/api/settings", json={"values": {"agents.multi_agent_development": True}}).status_code == 200
    view = app.app.state.store
    commands.run(view, "operator", "ops_graph", {"project": "alpha", "request_id": "team", "name": "Atlas", "changes": [
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "lead"}, {"op": "join", "hub_id": "lead", "to": COORD},
        {"op": "hub", "key": "backend", "purpose": "work", "name": "backend", "manager_id": "lead"},
        {"op": "join", "hub_id": "backend", "to": WORKER}]})
    return view


def started(app, root, work, typed="", **meta):
    sid, log = _fake_agent(app, root, work, WORKER, typed=typed)
    _chat(root, WORKER, terminal=sid, session_ref=SESSION, **meta)
    _chat(root, COORD, session_ref="lead")
    return sid, log


def rounds(root):
    for _ in range(40):
        if msgdeliver.retry_waiting(root):
            return 1
        time.sleep(0.3)
    return 0


def state(root):
    row, = (row for row in msgledger.read_rows(root) if row["to_agent"] == WORKER)
    return row


@needs_tmux
def test_a_task_waits_for_the_draft_and_the_busy_input_then_comes_with_its_text(term) -> None:  # noqa: F811
    app, root, work = term
    sid, log = started(app, root, work, typed="half typed")
    view = seat(app, root)
    given = team_messages.run(view, COORD, {"kind": "task", "to": "backend", "text": "Build it\n#done", "session_id": "lead"})
    assert given["status"] == "started"
    with Store.open(root, "operator", view) as store:
        assert store.get(c.Assignment, given["assignment"]).status == "started"
    assert msgdeliver.retry_waiting(root) == 0 and not log.exists()       # The operator's draft is in the line.
    assert state(root)["delivered_via"] == ""
    Path(str(log) + ".clear").write_text("", encoding="utf-8")
    with acquire_flock(termlib.delivery_lock(root, sid), timeout_s=5):     # Somebody else writes to this terminal.
        time.sleep(1)
        assert msgdeliver.retry_waiting(root) == 0 and not log.exists()
    assert rounds(root) == 1
    line, = _logged(log, 1)
    assert line == msgledger.wake_text(state(root), root) and "Build it" not in line
    told = _run_hook(root, "claude-code", SESSION, line)
    assert "> Build it" in told and "> #done" in told
    assert msgledger.inbox(root, WORKER)["unread"] == [] and msgdeliver.retry_waiting(root) == 0
    time.sleep(0.5)
    assert _logged(log, 2, wait=0.5) == [line]


@needs_tmux
def test_a_compact_reaches_an_idle_program_once(term) -> None:  # noqa: F811
    app, root, work = term
    sid, log = started(app, root, work, message_count=1, last_answer_at="2026-11-19T10:00:00")
    with acquire_flock(termlib.delivery_lock(root, sid), timeout_s=5):
        assert msgdeliver.type_command(root, WORKER, "/compact") == (False, msgdeliver.WHY_BUSY)
    _chat(root, WORKER, terminal=sid, session_ref=SESSION, message_count=1, pending_turn=2, pending_started="2026-11-19T10:00:00")
    assert msgdeliver.type_command(root, WORKER, "/compact")[0] is False and not log.exists()
    _chat(root, WORKER, terminal=sid, session_ref=SESSION, message_count=1, last_answer_at="2026-11-19T10:00:00")
    assert msgdeliver.type_command(root, WORKER, "/compact Keep the plan") == (True, "")
    assert _logged(log, 1) == ["/compact Keep the plan"]


@needs_tmux
def test_a_compact_leaves_a_draft_alone(term) -> None:  # noqa: F811
    app, root, work = term
    sid, log = started(app, root, work, typed="half typed", message_count=1, last_answer_at="2026-11-19T10:00:00")
    before = termlib.capture(root, sid)["text"]
    assert msgdeliver.type_command(root, WORKER, "/compact") == (False, msgdeliver.WHY_INPUT)
    assert termlib.capture(root, sid)["text"] == before and not log.exists()
