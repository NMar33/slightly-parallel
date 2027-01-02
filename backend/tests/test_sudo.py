from __future__ import annotations

import pytest

from backend import sudolib, sudoplan
from backend.csvio import read_rows
from tests.conftest import make_chat, make_task
from tests.test_capture import capture
from tests.test_membership_tools import A, world  # noqa: F401

OTHER = "cc-bbbb2222"
A_CHAT = sudolib.Chat(A, "ALPHA", "session-a")
B_CHAT = sudolib.Chat(OTHER, "ALPHA", "session-b")
OPENING = ("2026-11-29T11:00:00", "Review the proposed changes", "I'll prepare a proposal.")


def chat(root, *messages, agent=A, session_ref=""):
    turns = [OPENING, *((f"2026-11-29T11:{n:02d}:00", text, "") for n, text in enumerate(messages, 1))]
    make_chat(root, "ALPHA", agent, turns, session_ref=session_ref or (A_CHAT if agent == A else B_CHAT).session_ref,
              stamp_session=True)


def change(task, field, before, after):
    return {"task": task, "field": field, "from": before, "to": after, "reason": "Agree on the next work."}


def row(root, task):
    return next(item for item in read_rows(root / "tasks.csv") if item["id"] == task)


def test_sudo_and_done_append_their_history_without_rewriting_rows(data_root):
    from backend import donelib
    from backend.db import ViewStore

    path = data_root / "task_events.csv"
    previous = (b"event_id,task_id,timestamp,actor,field,extra,old_value,new_value\r\n"
                b'"ev_prior",tk_prior,2026-11-29T10:00:00,operator,note,legacy,,"older entry"\r\n')
    path.write_bytes(previous)
    store = ViewStore(data_root)
    at = "2026-11-29T10:30:00"
    sudo = {"token": "approved", "tasks": ["tk_sudo"], "delta": {"tk_sudo": {"status": ["todo", "done"]}},
            "at": at, "turn": 3}
    done = {"done-id": {"task": "tk_done", "at": at, "changes": [("status", "doing", "done")]}}

    def arrive():
        sudolib._history(store, {"agent": A, "id": "batch"}, sudo, False)
        donelib._history(store, done)

    arrive()
    after = path.read_bytes()
    assert after.startswith(previous)
    history = read_rows(path)
    assert [(event["task_id"], event["field"]) for event in history] == [
        ("tk_prior", "note"), ("tk_sudo", "status"), ("tk_sudo", "sudo"), ("tk_done", "status"),
    ]
    assert all(event["timestamp"] == at for event in history[1:])
    assert history[0]["extra"] == "legacy" and history[-1]["new_value"] == "done"
    arrive()
    assert path.read_bytes() == after


def test_prepared_history_refuses_to_append_into_an_open_quote(data_root):
    from backend import donelib
    from backend.csvio import DamagedFile
    from backend.db import ViewStore

    path = data_root / "task_events.csv"
    intact = (b"event_id,task_id,timestamp,actor,field,old_value,new_value\r\n"
              b"ev_first,tk_prior,2026-11-29T10:00:00,operator,note,,Earlier task\r\n")
    torn = intact + b'ev_torn,tk_prior,2026-11-29T10:00:01,operator,note,,"Cut off'
    path.write_bytes(torn)
    store = ViewStore(data_root)
    plan = {"done-id": {"task": "tk_done", "at": "2026-11-29T10:30:00", "changes": [("status", "doing", "done")]}}

    for _ in range(2):
        with pytest.raises(DamagedFile, match="task_events.csv.*quote is left open.*Nothing was written"):
            donelib._history(store, plan)
        assert path.read_bytes() == torn

    path.write_bytes(intact)
    donelib._history(store, plan)
    assert path.read_bytes().startswith(intact)
    assert read_rows(path)[-1]["task_id"] == "tk_done"


def test_a_short_append_leaves_other_task_history_bytes_in_place(data_root, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from backend import file_safety, taskevents
    from backend.db import ViewStore

    store = ViewStore(data_root)
    path = data_root / "task_events.csv"
    earlier = ["ev_first", "tk_other", "2026-11-29T10:00:00", "operator", "note", "", "Earlier task"]
    entry = ["ev_second", "tk_sudo", "2026-11-29T10:30:00", "operator", "status", "todo", "done"]
    taskevents.append_prepared_history(store, [earlier])
    previous = path.read_bytes()
    real_fdopen = file_safety.os.fdopen

    @contextmanager
    def short_fdopen(fd, mode="r", *args, **kwargs):
        with real_fdopen(fd, mode, *args, **kwargs) as handle:
            if mode == "wb":
                yield SimpleNamespace(fileno=handle.fileno, flush=handle.flush,
                                      write=lambda payload: handle.write(payload[:len(payload) // 2]))
            else:
                yield handle

    with monkeypatch.context() as patch:
        patch.setattr(file_safety.os, "fdopen", short_fdopen)
        with pytest.raises(OSError, match="short atomic write"):
            taskevents.append_prepared_history(store, [entry])

    assert path.read_bytes() == previous
    assert list(data_root.glob(".*task_events.csv*.tmp")) == []
    taskevents.append_prepared_history(store, [entry])
    assert [row["event_id"] for row in read_rows(path)[-2:]] == ["ev_first", "ev_second"]


def test_sudo_applies_every_operator_field_and_records_the_proposal(world):  # noqa: F811
    _, client, root = world
    task = make_task(client, "All approved fields", project="ALPHA")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    values = {
        "projects": ("ALPHA", "ALPHA,BETA"),
        "status": ("todo", "done"),
        "lane": ("", "Support"),
        "assignee": ("", "Support"),
        "priority": ("", "high"),
        "due_date": ("", "2026-12-07"),
        "resurface_on": ("", "2027-01-01"),
        "resurface_to": ("", "next"),
        "resurface_every_days": ("", "7"),
        "today_on": ("", "2026-11-29"),
        "sprint_id": ("", "sp_next"),
        "archive": (False, True),
    }
    assert set(values) == set(sudoplan.FIELDS)
    batch = [change(task, field, before, after) for field, (before, after) in values.items()]
    proposal = sudolib.propose(store, A_CHAT, batch)
    assert [line["number"] for line in proposal["summary"]] == list(range(1, len(batch) + 1))
    assert row(root, task)["status"] == "todo"
    chat(root, "#sudo")
    assert sudolib.reconcile(store)
    assert sudolib.outcome(store, A_CHAT, 2)["id"] == proposal["id"]

    actual = row(root, task)
    for field, (_before, after) in values.items():
        expected_after = "p1" if (field == "priority" and after == "high") else after
        assert sudoplan.current(actual, field) == expected_after, field
    events = [event for event in read_rows(root / "task_events.csv") if event["field"] == "sudo"]
    assert [(event["task_id"], event["actor"], event["new_value"]) for event in events] == [
        (task, "operator", f"applied by the operator's #sudo on {A}'s proposal {proposal['id']}, turn 2"),
    ]
    data = (root / "tasks.csv").read_bytes(), (root / "task_events.csv").read_bytes()
    assert not sudolib.reconcile(store)
    assert data == ((root / "tasks.csv").read_bytes(), (root / "task_events.csv").read_bytes())


@pytest.mark.parametrize("next_message", ["A discussion before approval", "Pasted: #sudo", "<sp-message>#sudo</sp-message>"])
def test_sudo_accepts_only_the_first_actual_operator_reply_in_the_same_chat(world, next_message):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Don't approve from another chat", project="ALPHA")
    store = client.app.state.store
    chat(root)
    chat(root, "#sudo", agent=OTHER)
    store.rebuild()
    sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])
    assert not sudolib.reconcile(store)
    assert row(root, task)["status"] == "todo"

    chat(root, next_message, "#sudo")
    sudolib.reconcile(store)
    # Tool-injected text has no operator turn; the following human approval
    # is the first real reply. Pasted text written by the operator expires it.
    assert row(root, task)["status"] == ("done" if next_message.startswith("<sp-message>") else "todo")


def test_sudo_stale_rows_refuse_the_entire_batch(world):  # noqa: F811
    _, client, root = world
    first = make_task(client, "Still matches", project="ALPHA")
    second = make_task(client, "Changed after proposing", project="ALPHA")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    sudolib.propose(store, A_CHAT, [change(first, "status", "todo", "done"), change(second, "priority", "", "high")])
    assert client.post(f"/api/tasks/{second}/update", json={"priority": "low"}).status_code == 200
    old_tasks = (root / "tasks.csv").read_bytes()
    old_events = (root / "task_events.csv").read_bytes()
    chat(root, "#sudo")
    sudolib.reconcile(store)
    result = sudolib.outcome(store, A_CHAT, 2)
    assert result["state"] == "stale"
    assert result["stale"] == [{"task": second, "field": "priority", "expected": "", "actual": "p3"}]
    assert old_tasks == (root / "tasks.csv").read_bytes()
    assert old_events == (root / "task_events.csv").read_bytes()


def test_sudo_refuses_an_unknown_project_and_an_agent_owned_field(world):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Reject invalid additions", project="ALPHA")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    for field, before, after in (("projects", "ALPHA", "ALPHA,MISSING"), ("title", "before", "after")):
        with pytest.raises(sudoplan.Refused):
            sudolib.propose(store, A_CHAT, [change(task, field, before, after)])
    assert not (root / sudolib.STATE).exists()
    assert row(root, task)["projects"] == "ALPHA"


@pytest.mark.parametrize("later_edit", [False, True])
def test_sudo_undo_uses_the_next_confirmation_and_reverts_the_entire_batch(world, later_edit):  # noqa: F811
    _, client, root = world
    first = make_task(client, "Undo one of two", project="ALPHA")
    second = make_task(client, "Undo both at once", project="ALPHA")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    proposal = sudolib.propose(store, A_CHAT, [
        change(first, "priority", "", "high"), change(second, "priority", "", "high"),
    ])
    chat(root, "#sudo", "#undo")
    offer = sudolib.undo_find(store, A_CHAT)
    assert offer is not None
    assert offer["sudo_batch"] == proposal["id"]
    assert [line["restore"] for line in offer["summary"]] == ["", ""]
    assert offer["confirmation"] == "#undo-yes"
    assert row(root, first)["priority"] == "p1"
    if later_edit:
        assert client.post(f"/api/tasks/{second}/update", json={"priority": "low"}).status_code == 200

    chat(root, "#sudo", "#undo", "#undo-yes")
    result = sudolib.undo_outcome(store, A_CHAT)
    assert result is not None
    assert result["state"] == ("stale" if later_edit else "reverted")
    assert row(root, first)["priority"] == ("p1" if later_edit else "")
    assert row(root, second)["priority"] == ("p3" if later_edit else "")


def test_sudo_recovers_missing_history_without_applying_again(world, monkeypatch):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Recover an interrupted plan", project="ALPHA")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    proposal = sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])
    chat(root, "#sudo")
    with monkeypatch.context() as patch:
        def interrupted(*_args):
            raise OSError("simulated interrupted history")

        patch.setattr(sudolib, "_history", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            sudolib.reconcile(store)
    assert row(root, task)["status"] == "done"
    board = (root / "tasks.csv").read_bytes()
    assert sudolib.reconcile(store)
    assert board == (root / "tasks.csv").read_bytes()
    assert sudolib.outcome(store, A_CHAT, 2)["id"] == proposal["id"]
    assert len([event for event in read_rows(root / "task_events.csv") if event["field"] == "sudo"]) == 1


def test_sudo_proposal_uses_the_gated_mcp_and_cannot_approve_itself(world):  # noqa: F811
    translator, client, root = world
    task = make_task(client, "Approve only in the operator's chat", project="ALPHA")
    chat(root)
    chat(root, "#sudo", agent=OTHER)
    client.app.state.store.rebuild()

    proposal = translator.call("task_control", {"op": "propose", "changes": [change(task, "status", "todo", "done")]})
    assert proposal["confirmation"] == "#sudo"
    assert client.post("/api/sudo/apply", json={"agent_id": A, "id": proposal["id"]}).status_code in (403, 404, 422)

    def capture(agent: str):
        owner = A_CHAT if agent == A else B_CHAT
        answer = client.get("/api/sudo/capture", params={
            "agent_id": owner.agent, "project": owner.project, "session_id": owner.session_ref,
            "capture_root": str(root), "capture_turn": 2,
        })
        assert answer.status_code == 200, answer.text
        return answer.json()

    assert capture(OTHER)["state"] == "refused"
    assert capture(A)["state"] == "refused"
    assert row(root, task)["status"] == "todo"
    chat(root, "#sudo")
    assert capture(A)["id"] == proposal["id"]
    assert row(root, task)["status"] == "done"

    chat(root, "#sudo", "#undo")
    offer = translator.call("undo_find", {})
    assert offer["sudo_batch"] == proposal["id"]
    assert offer["summary"][0]["current"] == "done"
    chat(root, "#sudo", "#undo", "#undo-yes")
    assert translator.call("undo_apply", {})["state"] == "reverted"
    assert row(root, task)["status"] == "todo"


def test_a_busy_capture_lock_leaves_approval_pending_and_retryable(world, monkeypatch):  # noqa: F811
    from backend.file_safety import acquire_flock, lock_path
    from tests.test_usageinsights import _other_process_holds

    _, client, root = world
    task = make_task(client, "Wait for the capture lock", project="ALPHA")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    changes = [change(task, "status", "todo", "done")]
    proposal = sudolib.propose(store, A_CHAT, changes)
    chat(root, "#sudo")
    meta = root / "projects" / "ALPHA" / "chats" / A / "meta.json"

    def take_lock(path, **kwargs):
        if path == lock_path(meta):
            kwargs["timeout_s"] = 0.03
        return acquire_flock(path, **kwargs)

    monkeypatch.setattr(sudolib, "acquire_flock", take_lock)
    params = {"agent_id": A, "project": A_CHAT.project, "session_id": A_CHAT.session_ref,
              "capture_root": str(root), "capture_turn": 2}
    ledger = root / sudolib.STATE
    before = ledger.read_bytes()
    with _other_process_holds(meta):
        busy = client.get("/api/sudo/capture", params=params)
        assert busy.status_code == 200
        assert busy.json()["state"] == "busy" and busy.json()["retryable"] is True
        again = client.post("/api/sudo/proposals", headers={"X-SP-Via": "mcp"}, json={
            "agent_id": A, "chat_project": A_CHAT.project, "session_id": A_CHAT.session_ref, "changes": changes,
        })
        assert again.status_code == 503 and "try again" in again.json()["detail"], again.text
        assert ledger.read_bytes() == before and row(root, task)["status"] == "todo"

    actual = client.get("/api/sudo/capture", params=params).json()
    assert actual["state"] == "applied" and actual["id"] == proposal["id"]
    assert row(root, task)["status"] == "done"


def test_sudo_done_and_done_tag_keep_their_own_history(world):  # noqa: F811
    _, client, root = world
    via_sudo = make_task(client, "Done with the proposal", project="ALPHA")
    via_done = make_task(client, "Done by the operator's tag", project="ALPHA")
    (root / "done.json").write_text('{"since":"2000-01-01T00:00:00"}', encoding="utf-8")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    proposal = sudolib.propose(store, A_CHAT, [change(via_sudo, "status", "todo", "done")])
    chat(root, "#sudo")
    assert sudolib.reconcile(store)
    chat(root, "#sudo", f"#done {via_done}")
    reply = client.get("/api/done-tags", params={"agent_id": A})
    assert reply.status_code == 200, reply.text
    assert row(root, via_sudo)["status"] == row(root, via_done)["status"] == "done"
    assert sudolib.outcome(store, A_CHAT, 2)["id"] == proposal["id"]
    history = read_rows(root / "task_events.csv")
    assert any(event["task_id"] == via_sudo and event["field"] == "sudo" for event in history)
    assert any(event["task_id"] == via_done and event["field"] == "done_in_chat" for event in history)


def test_sudo_previous_value_does_not_open_an_identity_field(world):  # noqa: F811
    translator, client, root = world
    from backend import mcp

    task = make_task(client, "Reject forged identity", project="ALPHA")
    chat(root)
    broken = {**change(task, "status", "todo", "done"), "actor": "operator"}
    with pytest.raises(mcp.ApiError, match="actor is stamped"):
        translator.call("task_control", {"op": "propose", "changes": [broken]})
    broken = change(task, "status", {"agent_id": "operator"}, "done")
    with pytest.raises(mcp.ApiError, match="from is stamped"):
        translator.call("task_control", {"op": "propose", "changes": [broken]})
    assert not (root / sudolib.STATE).exists()


def test_sudo_watcher_applies_without_an_agent_request(data_root):
    import time

    from fastapi.testclient import TestClient

    from backend.server import create_app

    with TestClient(create_app(data_root=data_root, watch=True, run_monitor=False)) as client:
        task = make_task(client, "The operator can approve without an agent call", project="ALPHA")
        chat(data_root)
        store = client.app.state.store
        store.rebuild()
        proposal = sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])
        chat(data_root, "#sudo")
        deadline = time.monotonic() + 15
        while not sudolib.outcome(store, A_CHAT, 2) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert sudolib.outcome(store, A_CHAT, 2)["id"] == proposal["id"]
        assert row(data_root, task)["status"] == "done"


def test_sudo_retry_cannot_replace_the_summary_before_approval(world):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Keep the displayed batch", project="ALPHA")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    first = [change(task, "priority", "", "high")]
    proposal = sudolib.propose(store, A_CHAT, first)
    assert sudolib.propose(store, A_CHAT, first) == proposal
    with pytest.raises(sudoplan.Refused, match=f"Proposal {proposal['id']} is already waiting"):
        sudolib.propose(store, A_CHAT, [change(task, "priority", "", "low")])
    chat(root, "#sudo")
    assert sudolib.reconcile(store)
    assert row(root, task)["priority"] == "p1"


def test_sudo_undo_includes_the_stack_and_repeating_task_effects(world):  # noqa: F811
    _, client, root = world
    head = make_task(client, "Repeat after completing", project="ALPHA")
    following = make_task(client, "Wait behind the head", project="ALPHA")
    for task in (head, following):
        assert client.post(f"/api/tasks/{task}/update", json={"stack_id": "st_test"}).status_code == 200
    assert client.post(f"/api/tasks/{head}/update", json={"resurface_every_days": "7"}).status_code == 200
    chat(root)
    store = client.app.state.store
    store.rebuild()
    sudolib.propose(store, A_CHAT, [change(head, "status", "todo", "done")])
    chat(root, "#sudo", "#undo")
    offer = sudolib.undo_find(store, A_CHAT)
    assert offer is not None
    assert {(line["task"], line["field"]) for line in offer["summary"]} == {
        (head, "status"), (head, "resurface_on"), (following, "stack_head_at"),
    }
    assert row(root, head)["resurface_on"]
    assert row(root, following)["stack_head_at"]
    chat(root, "#sudo", "#undo", "#undo-yes")
    result = sudolib.undo_outcome(store, A_CHAT)
    assert result is not None and result["state"] == "reverted"
    assert row(root, head)["status"] == "todo"
    assert not row(root, head)["resurface_on"]
    assert not row(root, following)["stack_head_at"]


def test_sudo_reused_short_agent_id_cannot_approve_the_old_chat_proposal(world):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Keep the approval in its original session", project="ALPHA")
    replacement = sudolib.Chat(A, "ALPHA", "session-reused")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])
    chat(root, "#sudo", session_ref=replacement.session_ref)
    # Even an old in-memory agent index must not bless the new transcript.
    assert sudolib.capture_outcome(store, A_CHAT, 2)["state"] == "refused"
    store.rebuild()

    assert sudolib.capture_outcome(store, replacement, 2)["state"] == "refused"
    assert sudolib.capture_outcome(store, A_CHAT, 2)["state"] == "refused"
    assert not sudolib.reconcile(store)
    assert row(root, task)["status"] == "todo"


def test_sudo_reused_short_agent_id_cannot_confirm_the_original_undo(world):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Undo belongs to its original session", project="ALPHA")
    replacement = sudolib.Chat(A, "ALPHA", "session-reused")
    chat(root)
    store = client.app.state.store
    store.rebuild()
    sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])
    chat(root, "#sudo", "#undo")
    assert sudolib.undo_find(store, A_CHAT) is not None

    chat(root, "#sudo", "#undo", "#undo-yes", session_ref=replacement.session_ref)
    store.rebuild()
    assert sudolib.undo_outcome(store, replacement) is None
    assert sudolib.undo_outcome(store, A_CHAT) is None
    assert row(root, task)["status"] == "done"


@pytest.mark.parametrize("reverse", [False, True])
def test_sudo_completes_an_interrupted_transaction_before_another_chat_uses_the_task(world, monkeypatch, reverse):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Two chats change the same card", project="ALPHA")
    chat(root)
    chat(root, agent=OTHER)
    store = client.app.state.store
    store.rebuild()
    first = sudolib.propose(store, A_CHAT, [change(task, "priority", "", "high")])
    second = sudolib.propose(store, B_CHAT, [change(task, "status", "todo", "done")])
    if reverse:
        chat(root, "#sudo", "#undo")
        assert sudolib.undo_find(store, A_CHAT) is not None
        chat(root, "#sudo", "#undo", "#undo-yes")
    else:
        chat(root, "#sudo")

    with monkeypatch.context() as patch:
        def interrupted(*_args):
            raise OSError("simulated interrupted history")

        patch.setattr(sudolib, "_history", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            if reverse:
                sudolib.undo_outcome(store, A_CHAT)
            else:
                sudolib.capture_outcome(store, A_CHAT, 2)

    chat(root, "#sudo", agent=OTHER)
    assert sudolib.capture_outcome(store, B_CHAT, 2)["id"] == second["id"]
    result = sudolib.undo_outcome(store, A_CHAT) if reverse else sudolib.capture_outcome(store, A_CHAT, 2)
    assert result is not None
    assert result["state"] == ("reverted" if reverse else "applied")
    events = [event for event in read_rows(root / "task_events.csv") if event["field"] == "sudo"]
    assert sum(first["id"] in event["new_value"] for event in events) == (2 if reverse else 1)
    assert sum(second["id"] in event["new_value"] for event in events) == 1
    assert row(root, task)["priority"] == ("" if reverse else "p1")
    assert row(root, task)["status"] == "done"


def test_sudo_proposal_still_requires_mcp_when_the_general_gate_is_off(world, monkeypatch):  # noqa: F811
    from backend import server

    _, client, root = world
    task = make_task(client, "Use the proposal tool", project="ALPHA")
    chat(root)
    client.app.state.store.rebuild()
    monkeypatch.setattr(server.AgentsViaMcp, "_enforced", lambda self: False)
    reply = client.post("/api/sudo/proposals", json={
        "agent_id": A, "changes": [change(task, "status", "todo", "done")],
    })
    assert reply.status_code == 403, reply.text
    assert not (root / sudolib.STATE).exists()


def _capture(root, session, message):
    cap = capture.TurnCapture(root, "ALPHA", A)
    cap.note_origin(tool="claude-code", session_id=session)
    cap.full_turn(message, "Recorded.", session_ref=session)
    return cap


@pytest.mark.parametrize("foreign_session", [B_CHAT.session_ref, ""])
def test_sudo_ignores_confirmation_from_other_or_unbound_session(world, foreign_session):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Keep the proposal in its originating session", project="ALPHA")
    store = client.app.state.store
    _capture(root, A_CHAT.session_ref, "Prepare a proposal.")
    store.rebuild()
    sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])

    _capture(root, foreign_session, "#sudo")
    _capture(root, A_CHAT.session_ref, "A question about the proposal.")
    store.rebuild()
    sudolib.reconcile(store)

    assert row(root, task)["status"] == "todo"


@pytest.mark.parametrize("foreign_session", [B_CHAT.session_ref, ""])
def test_sudo_undo_ignores_confirmation_from_other_or_unbound_session(world, foreign_session):  # noqa: F811
    _, client, root = world
    task = make_task(client, "Keep the reversal in its originating session", project="ALPHA")
    store = client.app.state.store
    _capture(root, A_CHAT.session_ref, "Prepare a proposal.")
    store.rebuild()
    sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])
    _capture(root, A_CHAT.session_ref, "#sudo")
    _capture(root, A_CHAT.session_ref, "#undo")
    assert sudolib.undo_find(store, A_CHAT)["summary"]
    assert row(root, task)["status"] == "done"

    _capture(root, foreign_session, "#undo-yes")
    _capture(root, A_CHAT.session_ref, "A question about the reversal.")
    store.rebuild()
    sudolib.reconcile(store)

    assert row(root, task)["status"] == "done"


def test_slow_sudo_response_can_be_checked_without_a_second_approval(world, monkeypatch):  # noqa: F811
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.request import ProxyHandler, build_opener

    _, client, root = world
    store = client.app.state.store
    task = make_task(client, "Slow approval", project="ALPHA")
    chat(root)
    store.rebuild()
    proposal = sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])
    chat(root, "#sudo")
    release = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            requests.append(self.path)
            if len(requests) == 1:
                release.wait(5)
            response = client.get(self.path)
            self.send_response(response.status_code)
            self.end_headers()
            try:
                self.wfile.write(response.content)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The first hook timed out.

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setenv("SP_PORT", str(server.server_port))
            monkeypatch.setattr(capture, "DONE_LOOKUP_TIMEOUT_S", 0.05)
            signals = {"turn_number": 2, "sudo_lookup": (str(root), A, A_CHAT.project, A_CHAT.session_ref)}
            pending = capture._sudo_notice(signals)
            assert "pending" in pending.lower()
            url = pending.split()[-1]
            assert url.startswith(f"http://127.0.0.1:{server.server_port}/api/sudo/capture?")
            release.set()
            with build_opener(ProxyHandler({})).open(url, timeout=10) as reply:
                outcome = json.load(reply)
            assert outcome["id"] == proposal["id"] and outcome["state"] == "applied"
            monkeypatch.setattr(capture, "DONE_LOOKUP_TIMEOUT_S", 10)
            applied = capture._sudo_notice(signals)
            assert all(word in applied for word in (proposal["id"], task, "status", "done"))
            assert len([event for event in read_rows(root / "task_events.csv") if event["field"] == "sudo"]) == 1
        finally:
            release.set()
            server.shutdown()
            worker.join()


def test_sudo_names_the_intervening_turn_that_expired_the_proposal(world):  # noqa: F811
    _, client, root = world
    store = client.app.state.store
    task = make_task(client, "Expired approval", project="ALPHA")
    chat(root)
    store.rebuild()
    p = sudolib.propose(store, A_CHAT, [change(task, "status", "todo", "done")])
    chat(root, "A question", "#sudo")
    result = sudolib.capture_outcome(store, A_CHAT, 3)
    assert result["state"] == "refused" and result["id"] == p["id"]
    assert "turn 2" in result["reason"]
    assert row(root, task)["status"] == "todo"
