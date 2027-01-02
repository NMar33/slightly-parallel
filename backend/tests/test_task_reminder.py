"""The hook tells a chat once that its code belongs to no task, and never when a task is in sight."""
import pytest

from backend import csvio, taskteam
from backend.entities import ENTITIES, TASK_PARTICIPANT_COLUMNS
from tests.test_capture import capture

AGENT = "cc-aaaa1111"
NOTICE = "name no task"


@pytest.fixture
def chat(tmp_path):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)

    def turns(count, *, path="src/pump.py", text="go on", reply="done"):
        said = []
        for _ in range(count):
            cap = capture.TurnCapture(tmp_path, "alpha", AGENT)
            cap.note_origin("claude-code", "session-a")
            signals = cap.open_turn(text, session_ref="session-a")
            said.append(NOTICE in (capture.format_signals(signals) or ""))
            cap.complete_turn(reply, touched=[path] if path else [])
        return said

    turns.root = tmp_path
    return turns


def test_nine_turns_of_code_are_told_of_once(chat):
    assert chat(12) == [False] * 9 + [True, False, False]


def test_a_new_stretch_is_told_of_again(chat):
    chat(10)
    chat(1, path="")
    assert chat(10)[-1] is True


@pytest.mark.parametrize("more", [{"path": "notes/plan.md"}, {"path": ""}, {"text": "go on with tk_00000001"},
                                  {"reply": "Task: tk_00000001"}])
def test_prose_talk_and_a_named_task_are_not_told(chat, more):
    assert chat(12, **more) == [False] * 12


def task(root, status):
    path = root / "tasks.csv"
    path.unlink(missing_ok=True)
    csvio.append_row(path, ENTITIES["task"].columns, {
        "id": "tk_00000001", "project": "alpha", "title": "Pump", "status": status, "agent_id": "operator"})


def test_a_participant_is_told_only_when_their_task_is_done(chat):
    task(chat.root, "todo")
    csvio.append_row(chat.root / taskteam.PARTICIPANTS_CSV, TASK_PARTICIPANT_COLUMNS, {
        "id": "tp_1", "task_id": "tk_00000001", "seq": 1, "agent_id": AGENT, "slot": "backend", "active": "yes"})
    assert chat(12) == [False] * 12
    task(chat.root, "done")
    assert chat(17).count(True) == 1


def test_an_ordinary_prompt_reads_no_ledger_and_little_of_the_log(chat, monkeypatch):
    task(chat.root, "doing")
    real, read = capture._read_csv, []
    monkeypatch.setattr(capture, "_read_csv", lambda path: read.append(path.name) or real(path))
    chat(1, path="")
    chat(8)
    assert read.count("task_participants.csv") == 0
    chat(16)
    assert read.count("task_participants.csv") <= 3     # Not on every prompt of a long stretch either.


def test_a_now_card_in_doing_counts_as_the_task(chat):
    csvio.append_row(chat.root / "tasks.csv", ENTITIES["task"].columns, {
        "id": "tk_00000001", "project": "alpha", "title": "Now", "status": "doing", "agent_id": AGENT})
    assert chat(12) == [False] * 12
