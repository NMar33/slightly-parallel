"""A task update writes the task's document only after tasks.csv is
replaced, under the same lock (tk_be0e1df9). A failed replace writes
nothing to the document, so a comment retried after it lands once.

Also exercise a comment retried after the document was already saved."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import file_safety, taskevents
from backend.csvio import read_rows

from .conftest import make_task


def _row(data_root: Path, tid: str) -> dict:
    return next(r for r in read_rows(data_root / "tasks.csv") if r.get("id") == tid)


def _doc(data_root: Path, tid: str) -> bytes | None:
    ref = _row(data_root, tid).get("md_ref") or ""
    path = data_root / ref if ref else None
    return path.read_bytes() if path is not None and path.is_file() else None


def _all_docs(data_root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(data_root)): p.read_bytes()
            for p in data_root.rglob("*.md") if "task_details" in p.parts}


@pytest.fixture()
def failing_csv_replace(monkeypatch):
    """tasks.csv's replace raises; every other replace (the document's
    atomic write among them) goes through. Armed by the test, after the
    task is made."""
    real = file_safety.replace_file
    state = {"armed": False}

    def replace(src, dst, *a, **kw):
        if state["armed"] and Path(dst).name == "tasks.csv":
            raise OSError("disk full (simulated)")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(file_safety, "replace_file", replace)
    return state


def _update(client: TestClient, tid: str, body: dict):
    return client.post(f"/api/tasks/{tid}/update", json=body)


def _failed(client: TestClient, tid: str, body: dict) -> None:
    try:
        r = _update(client, tid, body)
    except OSError:
        return
    assert r.status_code >= 500, r.text


# Every update field that touches the document, each with a CSV failure.
DOC_BODIES = [
    pytest.param({"actor": "operator", "description": "new words"}, id="description"),
    pytest.param({"actor": "operator", "turn": {"text": "round one, rewritten", "n": 1}}, id="turn"),
    pytest.param({"actor": "operator", "comment": "the operator's note"}, id="operator-comment"),
    pytest.param({"actor": "cc-a", "comment": "found it in auth.py"}, id="agent-comment"),
]


@pytest.mark.parametrize("body", DOC_BODIES)
def test_a_failed_csv_replace_leaves_the_document_unchanged(client, data_root, failing_csv_replace, body):
    tid = make_task(client, "Login timeout", description="fix the login timeout")
    before_doc, before_csv = _doc(data_root, tid), (data_root / "tasks.csv").read_bytes()
    assert before_doc is not None
    failing_csv_replace["armed"] = True
    _failed(client, tid, body)
    assert _doc(data_root, tid) == before_doc
    assert (data_root / "tasks.csv").read_bytes() == before_csv


def test_a_failed_csv_replace_writes_no_task_document(client, data_root, failing_csv_replace):
    tid = make_task(client, "No text yet")
    before = _all_docs(data_root)
    failing_csv_replace["armed"] = True
    _failed(client, tid, {"actor": "operator", "description": "first words"})
    assert _all_docs(data_root) == before


def _comments(client: TestClient, tid: str, text: str) -> int:
    return client.get(f"/api/tasks/{tid}").json()["description"].count(text)


@pytest.mark.parametrize("actor", ["cc-a", "operator"])
def test_a_comment_retried_after_a_failed_csv_replace_lands_once(client, data_root, failing_csv_replace, actor):
    tid = make_task(client, "Login timeout", description="fix the login timeout")
    body = {"actor": actor, "comment": "the timeout is in auth/session.py"}
    failing_csv_replace["armed"] = True
    _failed(client, tid, body)
    failing_csv_replace["armed"] = False
    assert _update(client, tid, body).status_code == 200
    assert _comments(client, tid, "the timeout is in auth/session.py") == 1


@pytest.mark.parametrize("actor", ["cc-a", "operator"])
def test_a_retry_after_the_history_failed_records_one_comment_and_event(client, data_root, monkeypatch, actor):
    from backend.routers import tasks_extra
    tid = make_task(client, "Login timeout", description="fix the login timeout")
    real = tasks_extra.append_history

    def broken(*args, **kwargs):
        raise OSError("history not written (simulated)")

    monkeypatch.setattr(tasks_extra, "append_history", broken)
    body = {"actor": actor, "comment": "the timeout is in auth/session.py"}
    _failed(client, tid, body)
    monkeypatch.setattr(tasks_extra, "append_history", real)
    assert _update(client, tid, body).status_code == 200
    assert _comments(client, tid, "the timeout is in auth/session.py") == 1
    events = client.get(f"/api/tasks/{tid}/events").json()["events"]
    assert sum(event["field"] == "comment" for event in events) == 1


def test_two_different_comments_both_land(client, data_root):
    tid = make_task(client, "Login timeout", description="fix the login timeout")
    assert _update(client, tid, {"actor": "cc-a", "comment": "first"}).status_code == 200
    assert _update(client, tid, {"actor": "cc-a", "comment": "second"}).status_code == 200
    assert client.get(f"/api/tasks/{tid}").json()["description"] == (
        "fix the login timeout\n\n--- comment from agent:\nfirst\n\n--- comment from agent:\nsecond")


@pytest.mark.parametrize("actor,mark", [("cc-a", "--- comment from agent:"), ("operator", "--- comment:")])
def test_the_same_text_sent_again_later_is_appended(client, data_root, actor, mark, monkeypatch):
    from backend import taskretry

    now = taskretry.now_ns()
    monkeypatch.setattr(taskretry, "now_ns", lambda: now)
    tid = make_task(client, "Login timeout", description="fix the login timeout")
    assert _update(client, tid, {"actor": actor, "comment": "still failing"}).status_code == 200
    now += taskretry.WINDOW_NS
    assert _update(client, tid, {"actor": actor, "comment": "still failing"}).status_code == 200
    assert client.get(f"/api/tasks/{tid}").json()["description"] == (
        f"fix the login timeout\n\n{mark}\nstill failing\n\n{mark}\nstill failing")


def test_a_successful_update_writes_the_same_document_and_row(client, data_root, monkeypatch):
    """The text a successful update leaves is what it was before the reorder."""
    monkeypatch.setattr(taskevents.time, "time_ns", lambda: 1)
    tid = make_task(client, "Login timeout", description="fix the login timeout")
    assert _update(client, tid, {"actor": "operator", "description": "fix it", "title": "Timeout",
                                 "comment": "seen"}).status_code == 200
    doc = _doc(data_root, tid)
    assert doc is not None and doc.decode().rstrip("\n").endswith("fix it\n\n--- comment:\nseen")
    assert _row(data_root, tid)["title"] == "Timeout"


def test_comment_retry_after_another_comment_checks_actor_and_text(client):
    tid = make_task(client, "Retry after other comments")
    for actor, comment in [("cc-a", "first"), ("cc-a", "second"), ("cc-b", "first"), ("cc-a", "first")]:
        assert _update(client, tid, {"actor": actor, "comment": comment}).status_code == 200
    assert _comments(client, tid, "first") == 2
    assert _comments(client, tid, "second") == 1
    events = client.get(f"/api/tasks/{tid}/events").json()["events"]
    assert sum(event["field"] == "comment" for event in events) == 3


def test_retry_with_description_retains_the_already_appended_comment(client):
    tid = make_task(client, "Comment with a description update", description="old text")
    body = {"description": "new text", "comment": "also noted"}
    assert _update(client, tid, body).status_code == 200
    assert _update(client, tid, {**body, "priority": "high"}).status_code == 200
    record = client.get(f"/api/tasks/{tid}").json()
    assert record["description"] == "new text\n\n--- comment:\nalso noted"
    assert record["metadata"]["priority"] == "high"


def test_comment_retry_recovers_combined_edit_history_without_overwriting_newer_edit(client, monkeypatch):
    from backend.routers import tasks_extra

    tid = make_task(client, "Before", description="old words")

    def broken(*args, **kwargs):
        raise OSError("history not written (simulated)")

    first = {"title": "First edit", "description": "first words", "comment": "note"}
    with monkeypatch.context() as patch:
        patch.setattr(tasks_extra, "append_history", broken)
        _failed(client, tid, first)

    assert _update(client, tid, {"title": "Newer edit"}).status_code == 200
    assert _update(client, tid, first).status_code == 200
    assert _update(client, tid, first).status_code == 200
    task = client.get(f"/api/tasks/{tid}").json()
    assert task["metadata"]["title"] == "Newer edit"
    assert task["description"].count("note") == 1
    events = client.get(f"/api/tasks/{tid}/events").json()["events"]
    assert sum(event["field"] == "title" and event["new_value"] == "First edit" for event in events) == 1
    assert sum(event["field"] == "description" for event in events) == 1
    assert sum(event["field"] == "comment" for event in events) == 1


def test_same_comment_with_another_edit_has_its_own_history_retry(client, monkeypatch):
    from backend.routers import tasks_extra

    tid = make_task(client, "Initial title", description="Task text")
    first = {"comment": "seen"}
    assert _update(client, tid, first).status_code == 200

    real = tasks_extra.append_history

    def broken(store, events, **kwargs):
        if any(event[2] == "title" for event in events):
            raise OSError("history not written (simulated)")
        return real(store, events, **kwargs)

    second = {**first, "title": "Previous title"}
    with monkeypatch.context() as patch:
        patch.setattr(tasks_extra, "append_history", broken)
        _failed(client, tid, second)

    assert _update(client, tid, {"title": "Current title"}).status_code == 200
    assert _update(client, tid, second).status_code == 200
    task = client.get(f"/api/tasks/{tid}").json()
    assert task["metadata"]["title"] == "Current title"
    assert task["description"].count("seen") == 1
    events = client.get(f"/api/tasks/{tid}/events").json()["events"]
    assert sum(event["field"] == "title" and event["new_value"] == "Previous title" for event in events) == 1


def test_exact_comment_retry_can_recover_history_after_its_projects_change(client, monkeypatch):
    from backend.routers import tasks_extra

    tid = make_task(client, "Project update", project="ALPHA")
    body = {"comment": "seen", "projects": "ALPHA,BETA",
            "projects_from": {"project": "ALPHA", "projects": "ALPHA"}}

    def broken(*args, **kwargs):
        raise OSError("history not written (simulated)")

    with monkeypatch.context() as patch:
        patch.setattr(tasks_extra, "append_history", broken)
        _failed(client, tid, body)

    retry = _update(client, tid, body)
    assert retry.status_code == 200, retry.text
    assert _update(client, tid, {**body, "comment": "new update"}).status_code == 409
    events = client.get(f"/api/tasks/{tid}/events").json()["events"]
    assert sum(event["field"] == "projects" for event in events) == 1
    assert sum(event["field"] == "comment" for event in events) == 1


def test_exact_retry_of_no_op_comment_update_leaves_newer_title(client):
    tid = make_task(client, "Original title", description="Task text")
    assert _update(client, tid, {"comment": "seen"}).status_code == 200
    body = {"comment": "seen", "title": "Original title"}
    assert _update(client, tid, body).status_code == 200
    assert _update(client, tid, {"title": "New title"}).status_code == 200
    assert _update(client, tid, body).status_code == 200
    task = client.get(f"/api/tasks/{tid}").json()
    assert task["metadata"]["title"] == "New title"
    assert task["description"].count("seen") == 1


@pytest.mark.parametrize("failure", ["history", "rebuild", "reply"])
def test_keyed_comment_retry_after_a_late_failure_has_one_comment_and_event(client, monkeypatch, failure):
    from backend import taskretry
    from backend.routers import tasks_extra

    now = taskretry.now_ns()
    monkeypatch.setattr(taskretry, "now_ns", lambda: now)
    tid = make_task(client, "Login timeout", description="logging in fails")
    body = {"actor": "cc-a", "comment": "found it\r\nin auth.py", "request_id": "request-003a"}

    def broken(*args, **kwargs):
        raise OSError("late failure")

    if failure == "reply":
        assert _update(client, tid, body).status_code == 200
    else:
        target, name = ((tasks_extra, "append_history") if failure == "history"
                        else (client.app.state.store, "rebuild_tasks"))
        with monkeypatch.context() as failed:
            failed.setattr(target, name, broken)
            _failed(client, tid, body)

    # The first reply was lost. The same request can arrive after the old
    # text-based retry window closed.
    now += 2 * taskretry.WINDOW_NS
    repeated = _update(client, tid, {**body, "comment": "found it\nin auth.py"})
    assert repeated.status_code == 200
    assert _comments(client, tid, "found it\nin auth.py") == 1
    events = client.get(f"/api/tasks/{tid}/events").json()["events"]
    assert sum(event["field"] == "comment" for event in events) == 1


def test_keyed_comments_use_request_and_actor_identity(client):
    tid = make_task(client, "Login timeout", description="logging in fails")
    body = {"actor": "cc-a", "comment": "still failing", "request_id": "attempt-1"}
    assert _update(client, tid, body).status_code == 200
    assert _update(client, tid, {**body, "request_id": "attempt-2"}).status_code == 200
    assert _update(client, tid, {**body, "actor": "cc-b"}).status_code == 200
    assert _comments(client, tid, "still failing") == 3
    repeated = _update(client, tid, {**body, "comment": "different payload"})
    assert repeated.status_code == 409
    assert _comments(client, tid, "different payload") == 0


@pytest.mark.parametrize("body", [
    {"request_id": "missing-comment"},
    {"request_id": "", "comment": "text"},
    {"request_id": 5, "comment": "text"},
    {"request_id": "x" * 129, "comment": "text"},
    {"request_id": "before\nafter", "comment": "text"},
])
def test_malformed_comment_id_leaves_the_document_unchanged(client, data_root, body):
    tid = make_task(client, "Login timeout", description="logging in fails")
    before = _doc(data_root, tid)
    assert _update(client, tid, {"actor": "cc-a", **body}).status_code == 422
    assert _doc(data_root, tid) == before


def test_keyed_comment_receipts_survive_a_later_unkeyed_comment(client, monkeypatch):
    from backend import taskretry

    now = taskretry.now_ns()
    monkeypatch.setattr(taskretry, "now_ns", lambda: now)
    tid = make_task(client, "Login timeout", description="logging in fails")
    first = {"actor": "cc-a", "comment": "first finding", "request_id": "request-1"}
    assert _update(client, tid, first).status_code == 200
    now += 2 * taskretry.WINDOW_NS
    assert _update(client, tid, {"actor": "cc-a", "comment": "another finding"}).status_code == 200
    assert _update(client, tid, first).status_code == 200
    assert _comments(client, tid, "first finding") == 1
    assert _comments(client, tid, "another finding") == 1


def test_keyed_retry_can_finish_history_while_the_first_request_is_in_flight(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend.routers import tasks_extra

    tid = make_task(client, "Login timeout", description="logging in fails")
    waiting, release = Event(), Event()
    append = tasks_extra.append_history
    body = {"actor": "cc-a", "comment": "still failing", "request_id": "in-flight"}

    def append_after_retry(*args, **kwargs):
        if not waiting.is_set():
            waiting.set()
            assert release.wait(5)
        return append(*args, **kwargs)

    monkeypatch.setattr(tasks_extra, "append_history", append_after_retry)
    with ThreadPoolExecutor(max_workers=2) as workers:
        original = workers.submit(_update, client, tid, body)
        try:
            assert waiting.wait(5)
            retry = workers.submit(_update, client, tid, body)
            assert retry.result(timeout=5).status_code == 200
        finally:
            release.set()
        assert original.result(timeout=5).status_code == 200
    assert _comments(client, tid, "still failing") == 1
    events = client.get(f"/api/tasks/{tid}/events").json()["events"]
    assert sum(event["field"] == "comment" for event in events) == 1


def test_a_keyed_retry_preserves_a_newer_edit_and_comment_shaped_text(client):
    tid = make_task(client, "Login timeout", description="example:\n\n--- comment:\nstill failing")
    first = {"actor": "operator", "title": "First title", "comment": "still failing", "request_id": "first-update"}
    assert _update(client, tid, first).status_code == 200
    assert _comments(client, tid, "still failing") == 2
    assert _update(client, tid, {"actor": "operator", "title": "Newer title"}).status_code == 200
    retry = _update(client, tid, first)
    assert retry.status_code == 200
    assert retry.json()["task"]["title"] == "Newer title"
    assert _comments(client, tid, "still failing") == 2
    assert _update(client, tid, {**first, "title": "Conflicting title"}).status_code == 409
    assert client.get(f"/api/tasks/{tid}").json()["metadata"]["title"] == "Newer title"
