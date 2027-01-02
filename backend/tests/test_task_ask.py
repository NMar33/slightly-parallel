"""A question to the operator: one card on their desk, and the answer goes back to the chat that asked."""

from __future__ import annotations

from itertools import count
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from backend import csvio, mcp, msgdeliver, msgledger, taskask, taskreview
from tests.conftest import make_task
from tests.test_mcp_tools_pass_the_gate import _GatedApi
from tests.test_task_4d_control_center import _operator_client, _seed_project_and_agents

ME, OTHER = "cc-worker1", "ag-critic1"
_keys = count(1)


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _seed_project_and_agents(tmp_path / "data")
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (False, "waiting"))
    return tmp_path / "data"


@pytest.fixture()
def client(root: Path):
    with _operator_client(root) as made:
        yield made


def chat(client: TestClient, agent: str, monkeypatch: pytest.MonkeyPatch) -> mcp.Translator:
    tr = mcp.Translator(_GatedApi(client), cwd="/nowhere")
    monkeypatch.setattr(tr, "identity", lambda: {"project": "ALPHA", "home": "ALPHA", "agent_id": agent, "session_id": "s-" + agent,
                                                 "identity_source": "process"})
    return tr


@pytest.fixture()
def me(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> mcp.Translator:
    return chat(client, ME, monkeypatch)


def answer(client: TestClient, tid: str, action: str = "answer_and_resume", **more: Any) -> dict[str, Any]:
    shown = card(client, tid)
    assert shown
    got = client.post(f"/api/tasks/{tid}/verdict", json={
        "request_id": f"v{next(_keys)}", "action": action, "expected_submission_id": shown["submission_id"], **more})
    assert got.status_code == 200, got.text
    return got.json()


def told(root: Path, agent: str) -> list[tuple[str, str, str]]:
    return [(row["from_agent"], row["reply_to"], row["text"]) for row in msgledger.inbox(root, agent, 0)["unread"]]


def card(client: TestClient, tid: str) -> dict[str, Any] | None:
    cards = client.get("/api/control-center?project=ALPHA").json()["cards"]
    return next((one for one in cards if one["task_id"] == tid), None)


def test_a_question_opens_a_card_and_its_answer_is_a_reply(client: TestClient, me: mcp.Translator, root: Path) -> None:
    tid = make_task(client, "Choose a pump", project="ALPHA")
    me.call("task", {"op": "start", "id": tid})
    sent = me.call("message", {"to": "operator", "text": "Which pump?\nBoth fit the pipe.",
                               "choices": [{"prompt": "Which pump?", "options": ["Small", "Large"]}]})
    assert (sent["task_id"], sent["stage"], sent["waiting"]) == (tid, "doing_blocked", "")
    shown = card(client, tid)
    assert shown and shown["ball"] == "operator" and shown["choices"][0]["options"] == ["Small", "Large"]
    assert not msgledger.waiting_messages(root)
    question = shown["choices"][0]["question_id"]
    answer(client, tid, comment="Take the large one", choice_answers=[{"question_id": question, "selected_indices": [1]}])
    (sender, reply_to, text), = told(root, ME)
    assert (sender, reply_to) == ("operator", sent["message"]["id"]) and "Take the large one" in text and "Large" in text
    state = client.get(f"/api/tasks/{tid}").json()["metadata"]["agent_state"]
    assert (state["agent_status"], state["agent_substage"]) == ("doing", "working") and card(client, tid) is None


def test_a_question_before_the_start_asks_to_launch_and_a_bare_launch_is_an_answer(
    client: TestClient, me: mcp.Translator, root: Path,
) -> None:
    tid = make_task(client, "Not started", project="ALPHA")
    sent = me.call("message", {"to": "operator", "text": f"May I begin {tid}?"})
    assert sent["stage"] == "to_launch" and client.get(f"/api/tasks/{tid}").json()["metadata"]["status"] == "todo"
    answer(client, tid, "launch_to_doing")
    (sender, reply_to, text), = told(root, ME)
    assert (sender, reply_to) == ("operator", sent["message"]["id"]) and "launched" in text


def test_the_answer_reaches_who_asked_beside_who_holds_the_task(
    client: TestClient, me: mcp.Translator, root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = make_task(client, "Shared", project="ALPHA")
    me.call("task", {"op": "start", "id": tid})
    sent = chat(client, OTHER, monkeypatch).call("message", {"to": "operator", "text": "Is this safe?", "task_id": tid, "blocker": True})
    assert card(client, tid)["stage"] == "doing_blocked"  # type: ignore[index]
    answer(client, tid, comment="Yes")
    assert [(a, b) for a, b, _ in told(root, OTHER)] == [("operator", sent["message"]["id"])]
    assert [(a, b) for a, b, _ in told(root, ME)] == [("operator", "")]


def test_a_comment_on_the_question_goes_to_who_asked(client: TestClient, me: mcp.Translator, root: Path) -> None:
    tid = make_task(client, "Commented", project="ALPHA")
    sent = me.call("message", {"to": "operator", "text": "Which one?", "task_id": tid})
    got = client.post(f"/api/tasks/{tid}/comments", json={"request_id": "c1", "comments": [
        {"target_key": "headline", "target_label": "Question", "entry_id": sent["entry_id"], "comment": "Say more"}]})
    assert got.status_code == 200, got.text
    (sender, reply_to, text), = told(root, ME)
    assert (sender, reply_to) == ("operator", sent["message"]["id"]) and "Say more" in text and card(client, tid)


def test_an_unclear_task_is_refused_by_name_and_writes_nothing(client: TestClient, me: mcp.Translator, root: Path) -> None:
    one, two = (make_task(client, name, project="ALPHA") for name in ("One", "Two"))
    done = make_task(client, "Closed", project="ALPHA", status="done")

    def refused(words: str, **args: Any) -> None:
        before = {p.name: p.read_bytes() for p in root.glob("*.csv")}
        with pytest.raises(mcp.ApiError, match=words):
            me.call("message", {"to": "operator", "text": "What now?", **args})
        assert {p.name: p.read_bytes() for p in root.glob("*.csv")} == before
        assert not msgledger.ledger_path(root).exists() or not msgledger.inbox(root, ME, 10)["sent"]

    refused("no task fits")
    refused(f"several tasks fit: {one}, {two}", text=f"Between {one} and {two}?")
    refused("is done", task_id=done)
    refused("no such task: tk_00000000", text=f"Which for tk_00000000 and {one}?")
    refused("not found|No such|tk_00000000", task_id="tk_00000000")
    refused("empty", text="  ", task_id=one)
    refused("between 2 and", task_id=one, choices=[{"prompt": "One way?", "options": ["Yes"]}])
    with pytest.raises(mcp.ApiError, match="for a question to the operator"):
        me.call("message", {"to": OTHER, "text": "Hello", "blocker": True})
    for tid in (one, two):
        me.call("task", {"op": "start", "id": tid})
    refused("several tasks fit")


def test_a_wrong_id_in_the_text_never_becomes_the_task_at_hand(client: TestClient, me: mcp.Translator, root: Path) -> None:
    tid = make_task(client, "At hand", project="ALPHA")
    me.call("task", {"op": "start", "id": tid})
    with pytest.raises(mcp.ApiError, match="no such task: tk_00000000"):
        me.call("message", {"to": "operator", "text": "Which option for tk_00000000?"})
    assert not (root / taskreview.TASK_ENTRIES_CSV).exists() and card(client, tid) is None
    assert me.call("message", {"to": "operator", "text": "Which option?"})["task_id"] == tid


def test_each_of_two_questions_gets_its_own_reply(client: TestClient, me: mcp.Translator, root: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    tid = make_task(client, "Two questions", project="ALPHA")
    me.call("task", {"op": "start", "id": tid})
    sent = [me.call("message", {"to": "operator", "text": text, "task_id": tid})["message"]["id"] for text in ("Which pump?", "Which pipe?")]
    real = msgledger.record
    with monkeypatch.context() as broken:
        def busy(*_: Any, **__: Any) -> Any:
            raise msgledger.LedgerBusy("busy")

        broken.setattr(msgledger, "record", busy)
        answer(client, tid, comment="Both blue")
    assert msgledger.record is real and told(root, ME) == []
    for _ in range(2):      # Delivered late, and once.
        taskreview.flush_review_outbox(client.app.state.store, tid)  # type: ignore[attr-defined]
    got = told(root, ME)
    assert sorted(reply_to for _, reply_to, _ in got) == sorted(sent) and all("Both blue" in text for *_, text in got)


def test_a_repeated_question_is_one_card_and_one_message(client: TestClient, me: mcp.Translator, root: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    tid = make_task(client, "Once", project="ALPHA")
    ask = {"to": "operator", "text": "Which one?", "task_id": tid, "request_id": "same"}
    real = msgledger.record

    def busy(*_: Any, **__: Any) -> Any:
        raise msgledger.LedgerBusy("busy")

    monkeypatch.setattr(msgledger, "record", busy)      # The card was written and the message was not.
    with pytest.raises(mcp.BusyServer):
        me.call("message", ask)
    monkeypatch.setattr(msgledger, "record", real)
    first, again = me.call("message", ask), me.call("message", ask)
    assert first["message"]["id"] == again["message"]["id"] and again["existing"]
    assert len(csvio.read_rows(root / taskreview.TASK_ENTRIES_CSV)) == 1
    assert len(msgledger.inbox(root, ME, 10)["sent"]) == 1


def test_an_answer_before_the_message_was_kept_still_reaches_who_asked(
    client: TestClient, me: mcp.Translator, root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = make_task(client, "Cut in the middle", project="ALPHA")
    chat(client, OTHER, monkeypatch).call("task", {"op": "start", "id": tid})
    ask = {"to": "operator", "text": "Which one?", "task_id": tid, "request_id": "cut"}
    with monkeypatch.context() as broken:
        def busy(*_: Any, **__: Any) -> Any:
            raise msgledger.LedgerBusy("busy")

        broken.setattr(msgledger, "record", busy)
        with pytest.raises(mcp.BusyServer):
            me.call("message", ask)
    answer(client, tid, comment="The left one")
    assert any("The left one" in text for _, _, text in told(root, ME))
    again = me.call("message", ask)
    assert "has settled this question" in again["next"]


def test_a_repeated_question_about_a_task_done_since_is_the_same_question(client: TestClient, me: mcp.Translator) -> None:
    tid = make_task(client, "Done since", project="ALPHA")
    ask = {"to": "operator", "text": "Which one?", "task_id": tid, "request_id": "late"}
    first = me.call("message", ask)
    assert client.post(f"/api/tasks/{tid}/update", json={"status": "done"}).status_code == 200
    assert me.call("message", ask)["message"]["id"] == first["message"]["id"]


def test_a_busy_ledger_does_not_stop_the_operators_answer(
    client: TestClient, me: mcp.Translator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = make_task(client, "Busy ledger", project="ALPHA")
    me.call("message", {"to": "operator", "text": "Which one?", "task_id": tid})

    real = msgledger.find_return

    def busy(data_root: Any, key: str) -> Any:
        if key.startswith(taskask.KEY):
            raise msgledger.LedgerBusy("busy")
        return real(data_root, key)

    monkeypatch.setattr(msgledger, "find_return", busy)
    answer(client, tid, comment="Go")
    assert client.get(f"/api/tasks/{tid}").json()["metadata"]["agent_state"]["agent_status"] == "doing"
