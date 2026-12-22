from pathlib import Path

import pytest

from backend import msgledger
from backend.csvio import read_rows


def make_task(client, title, *, status="doing", auto=False):
    response = client.post("/api/tasks", json={
        "title": title, "project": "ALPHA", "status": status,
        "auto_manage": "yes" if auto else "no", "actor": "operator",
    })
    assert response.status_code == 201, response.text
    return response.json()["metadata"]["id"]


def report(client, task, agent="alpha-lead-2608-01", summary="Ready"):
    response = client.post(f"/api/tasks/{task}/report", json={"agent_id": agent, "summary": summary})
    assert response.status_code == 200, response.text
    return client.get(f"/api/tasks/{task}").json()["metadata"]


def same_second_for_every_report(monkeypatch):
    """Two reports of one test carry the same moment, whatever the clock does between them.

    The server takes a report's moment once (taskretry.now_ns) and writes it to the second. Two reports
    made a few milliseconds apart carry the same second unless a second ends between them: then the
    «same stamp, another version» these tests are about was two stamps (it failed once in CI that way).
    Here the clock is made to do exactly that on every call, a whole second each time, and the moment
    written is held: the tests run in the worst case each time, not once in a thousand.
    """
    import itertools
    import time as real_time
    from types import SimpleNamespace

    from backend import taskretry, taskreview
    from backend.routers import evidence

    stamp = "2026-11-29T10:00:00"
    ticks = itertools.count(real_time.time_ns(), 10**9)
    monkeypatch.setattr(taskretry, "now_ns", lambda: next(ticks))
    monkeypatch.setattr(evidence, "time", SimpleNamespace(strftime=lambda *_: stamp))

    class HeldStamp:
        """The time module, with the moment a report is written held."""

        def __getattr__(self, name):
            return getattr(real_time, name)

        @staticmethod
        def strftime(*_args):
            return stamp

    monkeypatch.setattr(taskreview, "time", HeldStamp())


def expected(task):
    return {k: task.get(f"agent_done_{k}") or "" for k in ("by", "at", "note")}


def versioned_stamp(task):
    return {**expected(task), "note_id": task.get("handover_note_id") or "",
            "version": str(task.get("handover_note_version") or "")}


def test_accept_refuses_a_stale_or_done_report_and_a_caller_marked_as_agent(client, monkeypatch):
    same_second_for_every_report(monkeypatch)
    task = make_task(client, "Replaceable handover", auto=True)
    old = report(client, task)
    response = client.post(f"/api/tasks/{task}/report", json={
        "agent_id": old["agent_done_by"], "summary": old["agent_done_note"], "handover": {"evidence": "New proof"},
    })
    assert response.status_code == 200
    current = client.get(f"/api/tasks/{task}").json()["metadata"]
    assert expected(current) == expected(old)
    assert versioned_stamp(current) != versioned_stamp(old)

    path = f"/api/tasks/{task}/accept"
    stale = {"status": old["status"], "report": versioned_stamp(old)}
    fresh = {"status": current["status"], "report": versioned_stamp(current)}
    assert client.post(path, json=stale).status_code == 409
    assert client.post(path, json={**fresh, "agent_id": current["agent_done_by"], "actor": "operator"}).status_code == 422
    assert client.post(path, json=fresh, headers={"X-Merkhet-Via": "mcp"}).status_code == 403
    assert client.get(f"/api/tasks/{task}").json()["metadata"]["status"] == "review"
    accepted = client.post(path, json=fresh)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["task"]["status"] == "done"
    assert client.post(path, json=fresh).status_code == 409


def test_batch_can_accept_an_open_card_and_only_while_its_snapshot_is_current(client):
    task = make_task(client, "Task manager candidate", status="todo")
    row = client.get(f"/api/tasks/{task}").json()["metadata"]
    request = {"status": row["status"], "report": versioned_stamp(row)}
    path = f"/api/tasks/{task}/accept"
    assert client.post(path, json=request).status_code == 409
    assert client.post(path, json={**request, "batch": True}).status_code == 200
    assert client.post(path, json={**request, "batch": True}).status_code == 409


def test_send_back_refuses_an_old_version_even_when_the_legacy_stamp_is_unchanged(client, data_root, monkeypatch):
    same_second_for_every_report(monkeypatch)
    task = make_task(client, "Replaceable handover", auto=True)
    old = report(client, task)
    response = client.post(f"/api/tasks/{task}/report", json={
        "agent_id": old["agent_done_by"], "summary": old["agent_done_note"], "handover": {"questions": "New question"},
    })
    assert response.status_code == 200
    current = client.get(f"/api/tasks/{task}").json()["metadata"]
    assert expected(current) == expected(old)
    path = f"/api/tasks/{task}/send-back"
    assert client.post(path, json={"report": versioned_stamp(old), "reason": "Return version one"}).status_code == 409
    assert client.post(path, json={"report": expected(old), "reason": "Report version is missing"}).status_code == 409
    assert client.get(f"/api/tasks/{task}").json()["metadata"]["status"] == "review"
    assert msgledger.read_rows(data_root) == []


def test_review_queue_keeps_non_auto_reports_and_ignores_reports_on_done(client):
    manual = make_task(client, "Manual review", status="review")
    non_auto = make_task(client, "Non-auto handover")
    auto = make_task(client, "Auto handover", auto=True)
    closed = make_task(client, "Closed task", status="done")
    quiet = make_task(client, "Still working")
    assert report(client, non_auto)["status"] == "doing"
    assert report(client, auto)["status"] == "review"
    assert report(client, closed)["status"] == "done"
    rows = client.get("/api/tasks?review_queue=yes").json()["tasks"]
    ids = {row["id"] for row in rows}
    assert {manual, non_auto, auto} <= ids
    assert closed not in ids and quiet not in ids


@pytest.mark.parametrize("auto", [False, True])
def test_operator_returns_a_current_report_with_one_message(client, data_root: Path, monkeypatch, auto):
    from backend import msgdeliver

    task = make_task(client, "Review my changes", auto=auto)
    row = report(client, task)
    recipient = row["agent_done_by"]
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *args: {"project": "ALPHA"})
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))
    path = f"/api/tasks/{task}/send-back"
    body = {"report": versioned_stamp(row), "reason": "Handle the empty case", "comment": "Please add a test."}
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    saved = next(r for r in read_rows(data_root / "tasks.csv") if r["id"] == task)
    assert saved["status"] == "doing" and not saved["agent_done_by"]
    [message] = msgledger.read_rows(data_root)
    assert (message["from_agent"], message["to_agent"]) == ("operator", recipient)
    assert task in message["text"]
    assert "Handle the empty case" in message["text"] and "Please add a test." in message["text"]
    assert client.post(path, json=body).status_code == 409
    assert len(msgledger.read_rows(data_root)) == 1


def test_non_auto_report_stays_closed_after_done_tag(client, data_root):
    from tests.test_done import AGENT, _chat

    task = make_task(client, "Complete in chat")
    (data_root / "done.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")
    assert report(client, task)["status"] == "doing"
    _chat(data_root, [f"#done {task}"])
    client.get(f"/api/done-tags?agent_id={AGENT}").raise_for_status()
    closed = report(client, task, summary="Another report")
    assert (closed["status"], closed["agent_done_note"]) == ("done", "Another report")
    assert task not in {r["id"] for r in client.get("/api/tasks?review_queue=yes").json()["tasks"]}
    assert client.post(f"/api/tasks/{task}/send-back", json={
        "report": versioned_stamp(closed), "reason": "Return",
    }).status_code == 409
    assert msgledger.read_rows(data_root) == []


def test_manual_review_requires_empty_confirmation_and_sends_no_message(client, data_root):
    task = make_task(client, "Manual review", status="review")
    path = f"/api/tasks/{task}/send-back"
    body = {"report": {"by": "", "at": "", "note": ""}, "reason": "   "}
    assert client.post(path, json=body).status_code == 422
    assert client.get(f"/api/tasks/{task}").json()["metadata"]["status"] == "review"
    response = client.post(path, json={**body, "confirm_empty": True})
    assert response.status_code == 200, response.text
    assert response.json()["task"]["status"] == "doing"
    assert "message_id" not in response.json()
    assert msgledger.read_rows(data_root) == []


def test_agent_and_stale_report_cannot_return_a_handover(client, data_root):
    task = make_task(client, "Handover", auto=True)
    old = report(client, task)
    current = report(client, task, summary="A later result")
    path = f"/api/tasks/{task}/send-back"
    body = {"report": versioned_stamp(current), "reason": "Review again"}
    assert client.post(path, json={**body, "actor": "operator", "agent_id": current["agent_done_by"]}).status_code == 422
    assert client.post(path, json={**body, "report": expected(old)}).status_code == 409
    saved = client.get(f"/api/tasks/{task}").json()["metadata"]
    assert saved["status"] == "review"
    assert expected(saved) == expected(current)
    assert msgledger.read_rows(data_root) == []


def test_failed_task_replace_sends_nothing_and_return_can_be_retried(client, data_root, monkeypatch):
    from backend import file_safety, msgdeliver

    task = make_task(client, "Retry the return", auto=True)
    row = report(client, task)
    body = {"report": versioned_stamp(row), "reason": "Keep the first delivery"}
    path = f"/api/tasks/{task}/send-back"
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *args: {"project": "ALPHA"})
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))
    replace = file_safety.replace_file

    def broken_replace(src, dst, *args, **kwargs):
        if dst == data_root / "tasks.csv":
            raise OSError("test failure replacing tasks.csv")
        return replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(file_safety, "replace_file", broken_replace)
        with pytest.raises(OSError, match="test failure replacing tasks.csv"):
            client.post(path, json=body)
    assert client.get(f"/api/tasks/{task}").json()["metadata"]["status"] == "review"
    assert msgledger.read_rows(data_root) == []

    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["task"]["status"] == "doing"
    assert len(msgledger.read_rows(data_root)) == 1


def pending_return(client, task):
    import json

    row = client.get(f"/api/tasks/{task}").json()["metadata"]
    assert row["status"] == "doing"
    [pending] = json.loads(row["review_outbox"])
    return pending["id"]


def test_failed_message_can_be_resent_after_the_move(client, data_root, monkeypatch):
    from backend import msgdeliver

    task = make_task(client, "Keep the reason", auto=True)
    row = report(client, task)
    path = f"/api/tasks/{task}/send-back"
    body = {"report": versioned_stamp(row), "reason": "Try again", "comment": "Keep this text"}
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *args: None)
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    return_id = pending_return(client, task)
    assert response.json()["return_id"] == return_id and response.json()["message_error"]
    assert msgledger.read_rows(data_root) == []

    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *args: {"project": "ALPHA"})
    response = client.post(path, json={"resend": return_id})
    assert response.status_code == 200, response.text
    assert not response.json()["task"]["review_outbox"]
    [message] = msgledger.read_rows(data_root)
    assert message["id"] == response.json()["message_id"] and message["to_agent"] == row["agent_done_by"]
    assert message["id"] != return_id
    assert message["text"].endswith("Try again\n\nKeep this text")


@pytest.mark.parametrize("after_append", [False, True])
def test_interrupted_return_can_be_resent_without_duplicate(client, data_root, monkeypatch, after_append):
    from backend import msgdeliver

    from backend.routers import tasks_extra

    task = make_task(client, "Interrupt the return", auto=True)
    row = report(client, task)
    path = f"/api/tasks/{task}/send-back"
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *args: {"project": "ALPHA"})
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))
    record = msgledger.record

    def interrupt_before_send(*args, **kwargs):
        raise RuntimeError("crash between move and send")

    def interrupt_after_append(*args, **kwargs):
        record(*args, **kwargs)
        raise RuntimeError("crash after recording the message")

    with monkeypatch.context() as patch:
        if after_append:
            patch.setattr(msgledger, "record", interrupt_after_append)
        else:
            patch.setattr(tasks_extra, "_send_review_message", interrupt_before_send)
        with pytest.raises(RuntimeError, match="crash"):
            client.post(path, json={"report": versioned_stamp(row), "reason": "Return this"})
    return_id = pending_return(client, task)
    assert len(msgledger.read_rows(data_root)) == int(after_append)
    response = client.post(path, json={"resend": return_id})
    assert response.status_code == 200, response.text
    message_id = response.json()["message_id"]
    assert message_id != return_id
    assert [row["id"] for row in msgledger.read_rows(data_root)] == [message_id]


def test_public_creation_cannot_assign_internal_message_state(client, data_root, monkeypatch):
    import json

    from backend import msgdeliver

    reserved = "msg_abcdef00"
    response = client.post("/api/tasks", json={
        "title": "Ordinary task", "project": "ALPHA", "actor": "operator",
        "review_outbox": json.dumps([{"id": reserved, "to": "cc-other", "text": "Unsent"}]),
    })
    assert response.status_code == 201, response.text
    assert not response.json()["metadata"]["review_outbox"]
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *args: {"project": "ALPHA"})
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))
    response = client.post("/api/messages", json={
        "to": "cc-other", "text": "Ordinary message", "message_id": reserved, "return_key": "rr_" + "a" * 32,
    })
    assert response.status_code == 201, response.text
    assert response.json()["message"]["id"] != reserved
    assert len(msgledger.read_rows(data_root)) == 1


@pytest.mark.parametrize("ordinary_first", [False, True])
def test_pending_returns_survive_a_repeated_public_message_id(client, data_root, monkeypatch, ordinary_first):
    from backend import msgdeliver

    first = make_task(client, "First return", auto=True)
    second = make_task(client, "Second return", auto=True)
    first_report, second_report = report(client, first), report(client, second)
    first_path, second_path = (f"/api/tasks/{task}/send-back" for task in (first, second))
    candidates = iter(["c0ffee00", "c0ffee00", "c0ffee01", "c0ffee02", "c0ffee03"])
    token_hex = msgledger.secrets.token_hex
    monkeypatch.setattr(msgledger.secrets, "token_hex", lambda n: next(candidates) if n == 4 else token_hex(n))
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *args: None)
    assert client.post(first_path, json={"report": versioned_stamp(first_report), "reason": "First reason"}).json()["message_error"]
    if not ordinary_first:
        assert client.post(second_path, json={
            "report": versioned_stamp(second_report), "reason": "Second reason",
        }).json()["message_error"]

    monkeypatch.setattr(msgdeliver, "chat_meta", lambda *args: {"project": "ALPHA"})
    if ordinary_first:
        response = client.post("/api/messages", json={"to": "cc-ordinary", "text": "Ordinary message"})
        assert response.status_code == 201, response.text
    resent = client.post(first_path, json={"resend": pending_return(client, first)}).json()
    assert resent["message_id"] and not resent.get("message_error"), resent
    if not ordinary_first:
        resent = client.post(second_path, json={"resend": pending_return(client, second)}).json()
        assert resent["message_id"] and not resent.get("message_error"), resent
    messages = msgledger.read_rows(data_root)
    assert len({r["id"] for r in messages}) == len(messages) == 2
    assert {r["text"].split("\n\n")[-1] for r in messages} == {
        "First reason", "Ordinary message" if ordinary_first else "Second reason",
    }
    for message in messages:
        public = client.get(f"/api/messages/{message['id']}").json()["message"]
        assert set(public) == set(msgledger.COLUMNS) | {"delivery"}
        assert public["delivery"] == "normal"
        inbox = msgledger.inbox(data_root, message["to_agent"])
        assert all(set(row) == set(msgledger.COLUMNS) for row in inbox["unread"] + inbox["recent"])
