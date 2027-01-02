"""The capture core + tool adapters — automatic verbatim chat capture."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.conftest import need

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _HOOKS / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


capture = _load("sp_capture", "capture.py")


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    # Setup makes the data root; the hook refuses to build one itself.
    (tmp_path / "data").mkdir(exist_ok=True)
    return tmp_path / "data"


@pytest.mark.parametrize(("stamp", "log"), [("_stamp_time", "turns.jsonl"), ("_stamp_work", "work.jsonl")])
def test_killed_stop_reports_the_missing_journal_on_the_next_prompt(root, tmp_path, stamp, log):
    cap = capture.TurnCapture(root, "alpha", "cc-crash")
    cap.open_turn("Change one file", quiet=True, snapshot_work=False)
    ready = tmp_path / "before-turn-stamp"
    interrupted = """
import sys
from pathlib import Path

hooks, root, ready, stamp = sys.argv[1:]
sys.path.insert(0, hooks)
import capture


def pause(self, *args, **kwargs):
    Path(ready).touch()
    sys.stdin.buffer.read()
    raise AssertionError("interrupted Stop was released")


setattr(capture.TurnCapture, stamp, pause)
capture.TurnCapture(Path(root), "alpha", "cc-crash").complete_turn("Changed it", touched=["src/main.py"])
"""
    argv = [sys.executable, "-c", interrupted, str(_HOOKS), str(root), str(ready), stamp]
    with subprocess.Popen(argv, stdin=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 15
            while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert process.poll() is None and ready.exists()
            assert "pending_turn" not in json.loads(cap.meta_path.read_text(encoding="utf-8"))
        finally:
            process.kill()
            process.communicate(timeout=10)

    cap.complete_turn("Changed it", touched=["src/main.py"])

    history = cap.chat_path.read_text(encoding="utf-8")
    assert history.count("**Agent**: Changed it\n") == 1
    assert capture.shared.last_json(cap.folder / log, "turn") is None
    notice = capture.format_signals(cap.open_turn("continue"))
    assert "Turn 1:" in notice and log in notice and "unconfirmed" in notice
    assert "unconfirmed" not in capture.format_signals(cap.open_turn("again"))
    errors = (root / ".capture" / "errors.jsonl").read_text(encoding="utf-8").splitlines()
    assert sum(log in json.loads(line)["error"] for line in errors) == 1


_CUT_CAPTURE_META = """
import builtins
import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import capture

cap = capture.TurnCapture(Path(sys.argv[2]), "alpha", "cc-crash")
save_json = capture._atomic_write_json
ready = Path(sys.argv[5])


def wait_to_be_killed():
    ready.touch()
    sys.stdin.buffer.read()
    raise AssertionError("the process should have been killed")


def stop_before_publish(path, value):
    if path == cap.meta_path and cap.chat_path.exists():
        wait_to_be_killed()
    save_json(path, value)


class CutWrite:
    def __init__(self, stream):
        self.stream = stream

    def write(self, data):
        self.stream.write(data[:len(data) // 2])
        self.stream.flush()
        wait_to_be_killed()


@contextmanager
def cut_chat(path, mode, *args, **kwargs):
    with builtins.open(path, mode, *args, **kwargs) as stream:
        yield CutWrite(stream)


def open_chat(path, mode, *args, **kwargs):
    if Path(path) == cap.chat_path and mode.startswith("a"):
        return cut_chat(path, mode, *args, **kwargs)
    return builtins.open(path, mode, *args, **kwargs)


if sys.argv[4] == "mid-append":
    capture.open = open_chat
else:
    capture._atomic_write_json = stop_before_publish
if sys.argv[3] == "prompt":
    cap.open_turn("next question", quiet=True, snapshot_work=False)
else:
    cap.complete_turn("next answer")
"""


@pytest.mark.parametrize("event", ["prompt", "stop"])
@pytest.mark.parametrize("cut", ["mid-append", "before-meta"])
def test_retry_after_interrupted_chat_append_keeps_one_complete_turn(
    root: Path, tmp_path: Path, event: str, cut: str,
) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-crash")
    cap.open_turn("previous question", quiet=True, snapshot_work=False)
    cap.complete_turn("previous answer")
    if event == "stop":
        cap.open_turn("next question", quiet=True, snapshot_work=False)
    prior_chat = cap.chat_path.read_bytes()
    prior_meta = cap.meta_path.read_bytes()
    ready = tmp_path / "crash-point"
    command = [sys.executable, "-c", _CUT_CAPTURE_META, str(_HOOKS), str(root), event, cut, str(ready)]
    with subprocess.Popen(command, stdin=subprocess.PIPE) as writer:
        try:
            deadline = time.monotonic() + 10
            while writer.poll() is None and not ready.exists():
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            assert writer.poll() is None and ready.exists()
            assert cap.chat_path.stat().st_size > len(prior_chat)
            assert cap.meta_path.read_bytes() == prior_meta
        finally:
            writer.kill()
            writer.communicate(timeout=10)

    if event == "prompt":
        cap.open_turn("next question", quiet=True, snapshot_work=False)
    cap.complete_turn("next answer")
    history = cap.chat_path.read_bytes()
    assert history.startswith(prior_chat)
    assert history.count(b"## Turn 2 ") == 1
    assert history.replace(b"\r\n", b"\n").splitlines()[-2:] == [
        b"**User**: next question", b"**Agent**: next answer",
    ]
    assert "pending_turn" not in json.loads(cap.meta_path.read_bytes())


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(("common", "fresh", "damaged_ledger"), [
    ("", "fresh prompt", False), ("a" * 10000, "fresh prompt", False),
    ("", "[SP · from cc-example · msg_12345678]\nAn operator pasted this reference.", False),
    ("", "[SP · from cc-example · msg_12345678]\nAn operator pasted this reference.", True),
], ids=["short", "long-common-prefix", "unknown-marker", "unreadable-marker"])
def test_new_prompt_after_uncheckpointed_prompt_keeps_both_turns(root, monkeypatch, first, common, fresh, damaged_ledger):
    from backend.sessions import parse_turns

    cap = capture.TurnCapture(root, "alpha", "cc-crash")
    if not first:
        cap.full_turn("previous", "answered")
    save = capture._atomic_write_json

    def interrupt(path, value):
        if path == cap.meta_path and cap.chat_path.exists():
            raise OSError("interrupted before checkpoint")
        save(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(capture, "_atomic_write_json", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            cap.open_turn(common + "interrupted prompt")
    before = cap.chat_path.read_bytes()
    if damaged_ledger:
        capture.msgs.ledger_path(root).write_bytes(b"damaged test ledger")
    cap.open_turn(common + fresh)
    cap.complete_turn("fresh answer")
    assert cap.chat_path.read_bytes().startswith(before)
    turns = parse_turns(cap.chat_path)
    assert len(turns) == (2 if first else 3)
    assert turns[-1].number == turns[-2].number + 1
    assert cap.chat_path.read_text(encoding="utf-8").endswith(f"**User**: {common}{fresh}\n**Agent**: fresh answer\n")


def test_old_landed_wake_pasted_in_a_new_prompt_is_kept_after_a_crash(root, monkeypatch):
    from backend import msgledger

    cap = capture.TurnCapture(root, "alpha", "cc-crash")
    row = msgledger.add(root, project="alpha", from_agent="cc-example", to_agent=cap.agent_name, text="hello")
    wake = capture.msgs.wake_text(row)
    cap.full_turn(wake, "read")
    msgledger.reconcile(root)
    assert capture.msgs.find(root, row["id"])["landed_turn"] == "1"
    with monkeypatch.context() as patch:
        def interrupt(path, value):
            raise OSError("interrupted before checkpoint")
        patch.setattr(capture, "_atomic_write_json", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            cap.open_turn("Operator follow-up.")
    assert cap.chat_path.read_text(encoding="utf-8").endswith("**User**: Operator follow-up.\n")
    pasted = wake + "\nOperator follow-up."
    cap.open_turn(pasted)
    cap.complete_turn("fresh answer")
    assert cap.chat_path.read_text(encoding="utf-8").endswith(f"**User**: {pasted}\n**Agent**: fresh answer\n")


@pytest.mark.parametrize("has_origin", [False, True])
def test_first_prompt_retry_after_kill_keeps_one_turn(root: Path, tmp_path: Path, has_origin: bool) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-crash")
    if has_origin:
        cap.note_origin(tool="claude-code")
    ready = tmp_path / "first-prompt-written"
    cmd = [sys.executable, "-c", _CUT_CAPTURE_META, str(_HOOKS), str(root), "prompt", "before-meta", str(ready)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as writer:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and writer.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
            assert cap.chat_path.read_bytes().count(b"## Turn 1 ") == 1
            assert cap._load_meta()["chat_bytes"] == 0
        finally:
            writer.kill()
            writer.communicate(timeout=10)
    cap.open_turn("next question", quiet=True, snapshot_work=False)
    cap.complete_turn("next answer")
    history = cap.chat_path.read_text(encoding="utf-8")
    assert history.count("## Turn 1 ") == 1
    assert history.endswith("**User**: next question\n**Agent**: next answer\n")


_CUT_CAPTURE_APPEND = """
import builtins
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import capture

root, log = Path(sys.argv[2]), sys.argv[3]
cap = capture.TurnCapture(root, "alpha", "cc-crash")


class CutWrite:
    def __init__(self, stream):
        self.stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stream.close()

    def tell(self):
        return self.stream.tell()

    def write(self, data):
        self.stream.write(data[:len(data) // 2])
        self.stream.flush()
        sys.stdin.buffer.read()
        raise AssertionError("the process should have been killed")


def open_log(path, mode, *args, **kwargs):
    stream = builtins.open(path, mode, *args, **kwargs)
    if Path(path) == cap.folder / log and mode.startswith("a"):
        return CutWrite(stream)
    return stream


if sys.argv[4] == "cut":
    capture.open = capture.shared.open = open_log
if log == "work.jsonl":
    cap._stamp_work(2, "", touched=["src/main.py"])
else:
    cap.record_facts(2, {"user": 12}, {"Read": 1}, [])
"""


@pytest.mark.parametrize("log", ["work.jsonl", "facts.jsonl"])
def test_killed_log_append_can_retry_the_same_turn(root: Path, log: str) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-crash")
    cap.folder.mkdir(parents=True)
    path = cap.folder / log
    path.write_text('{"turn": 1}\n', encoding="utf-8")
    original_size = path.stat().st_size
    command = [sys.executable, "-c", _CUT_CAPTURE_APPEND, str(_HOOKS), str(root), log]
    with subprocess.Popen([*command, "cut"], stdin=subprocess.PIPE) as writer:
        try:
            deadline = time.monotonic() + 10
            while writer.poll() is None and path.stat().st_size == original_size:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            assert writer.poll() is None
            assert path.read_bytes().count(b"\n") == 1
            assert path.stat().st_size > original_size
        finally:
            writer.kill()
            writer.communicate(timeout=10)

    subprocess.run([*command, "retry"], check=True, timeout=10)

    from backend import hookshared

    assert hookshared.last_json(path, "turn") == 2
    lines = path.read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0]) == {"turn": 1}
    assert json.loads(lines[-1])["turn"] == 2


def test_stop_records_the_answer_when_another_process_holds_the_skill_log(root: Path, tmp_path: Path) -> None:
    session = "skills1a-0000"
    transcript = tmp_path / "transcript.jsonl"
    hook = [sys.executable, str(_HOOKS / "claude-code-capture.py"),
            "--project", "alpha", "--data-root", str(root)]

    def run_hook(event: str, **fields) -> None:
        payload = {"hook_event_name": event, "session_id": session,
                   "cwd": str(tmp_path), "transcript_path": str(transcript), **fields}
        result = subprocess.run(hook, input=json.dumps(payload), capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr

    run_hook("UserPromptSubmit", prompt="Keep this turn")
    transcript.write_text(json.dumps({
        "type": "assistant", "timestamp": "2026-11-30T01:00:00Z",
        "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "sp-help"}}]},
    }) + "\n", encoding="utf-8")

    chat = root / "projects/alpha/chats/cc-skills1a"
    lock = chat / "skills.jsonl.lock"
    ready = tmp_path / "lock-held"
    hold = """
import sys
from pathlib import Path
from backend.file_safety import acquire_flock

with acquire_flock(Path(sys.argv[1])):
    Path(sys.argv[2]).touch()
    sys.stdin.buffer.read()
"""
    with subprocess.Popen([sys.executable, "-c", hold, str(lock), str(ready)],
                          cwd=_HOOKS.parents[1] / "backend", stdin=subprocess.PIPE) as locker:
        try:
            deadline = time.monotonic() + 10
            while locker.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists() and locker.poll() is None
            run_hook("Stop", last_assistant_message="The answer is recorded.")
            assert locker.poll() is None
        finally:
            try:
                locker.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                locker.kill()
                locker.wait(timeout=5)
                raise

    assert "**Agent**: The answer is recorded." in (chat / "chat.md").read_text(encoding="utf-8")
    assert not (chat / "skills.jsonl").exists()
    errors = (root / ".capture/errors.jsonl").read_text(encoding="utf-8")
    assert "skill uses not kept: TimeoutError" in errors
    assert "skills.jsonl.lock" in errors


def test_two_phase_turn_is_verbatim_and_multiline(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-abc12345")
    signals = cap.open_turn("First line of the question\nSecond line, verbatim")
    assert signals["turn_number"] == 1
    cap.complete_turn("The answer.\n\nWith paragraphs.")

    chat = (root / "projects/alpha/chats/cc-abc12345/chat.md").read_text(
        encoding="utf-8"
    )
    assert "**User**: First line of the question\nSecond line, verbatim" in chat
    assert "**Agent**: The answer.\n\nWith paragraphs." in chat

    meta = json.loads(
        (root / "projects/alpha/chats/cc-abc12345/meta.json").read_text(
            encoding="utf-8"
        )
    )
    assert meta["message_count"] == 1
    assert "pending_turn" not in meta
    assert meta["capture"] == "hooks"


def test_multiline_turns_round_trip_through_sessions_parser(root: Path) -> None:
    from backend.sessions import parse_turns

    cap = capture.TurnCapture(root, "alpha", "cc-x")
    cap.open_turn("Q one\nwith detail")
    cap.complete_turn("A one\nlonger answer")
    cap.open_turn("Q two")
    cap.complete_turn("A two")

    turns = parse_turns(root / "projects/alpha/chats/cc-x/chat.md")
    assert len(turns) == 2
    assert turns[0].user_summary == "Q one\nwith detail"
    assert turns[0].agent_summary == "A one\nlonger answer"
    assert turns[1].agent_summary == "A two"


def test_decision_hint_and_refresh_signals(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-y")
    signals = cap.open_turn("we decided to use Redis for counters")
    assert signals["decision_hint"] is not None

    (root / "settings.json").write_text(
        json.dumps({"agent": {"contract_refresh_turns": 2}}), encoding="utf-8"
    )
    cap.complete_turn("ok")
    signals = cap.open_turn("second turn")
    assert signals["contract_refresh_due"] is True


def test_full_turn_one_shot(root: Path) -> None:
    cap = capture.TurnCapture(root, "beta", "codex-t1")
    cap.full_turn("the input", "the final message")
    chat = (root / "projects/beta/chats/codex-t1/chat.md").read_text(
        encoding="utf-8"
    )
    assert "**User**: the input" in chat
    assert "**Agent**: the final message" in chat


def test_claude_code_adapter_end_to_end(root: Path, tmp_path: Path) -> None:
    script = _HOOKS / "claude-code-capture.py"

    def run(payload: dict) -> str:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha",
             "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0
        return proc.stdout

    out = run({
        "hook_event_name": "UserPromptSubmit",
        "session_id": "sess1234abcd",
        "prompt": "let's use postgres for this",
    })
    # The decision phrase surfaces as an injected context notice.
    assert "[slightly-parallel]" in out

    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "\n".join([
            json.dumps({"type": "user", "message": {"content": "hi"}}),
            json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Bash"},
                    {"type": "text", "text": "Interim thought"},
                ]},
            }),
            json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "text", "text": "Final answer, verbatim."},
                ]},
            }),
            # /rename or /branch <name> — the user's own name for the chat.
            json.dumps({"type": "custom-title", "customTitle": "postgres switch",
                        "sessionId": "sess1234abcd"}),
        ]),
        encoding="utf-8",
    )
    run({
        "hook_event_name": "Stop",
        "session_id": "sess1234abcd",
        "transcript_path": str(transcript),
    })

    chat = (root / "projects/alpha/chats/cc-sess1234/chat.md").read_text(
        encoding="utf-8"
    )
    assert "**User**: let's use postgres for this" in chat
    assert "**Agent**: Final answer, verbatim." in chat
    meta = json.loads(
        (root / "projects/alpha/chats/cc-sess1234/meta.json").read_text(encoding="utf-8")
    )
    assert meta["chat_title"] == "postgres switch"
    assert meta["agent_name"] == "cc-sess1234"  # the title never overwrites the name


def test_codex_project_resolution(root: Path, tmp_path: Path) -> None:
    codex = _load("sp_codex", "codex-capture.py")
    outer = tmp_path / "code"
    inner = outer / "my-app"
    inner.mkdir(parents=True)
    root.mkdir(parents=True, exist_ok=True)
    (root / "integrations.csv").write_text(
        "project,path,created_date\n"
        f"outer,{outer},2608-14\n"
        f"my-app,{inner},2608-14\n",
        encoding="utf-8",
    )
    # Longest prefix wins; unregistered folders resolve to nothing.
    assert codex.resolve_project(root, str(inner / "src")) == "my-app"
    assert codex.resolve_project(root, str(outer)) == "outer"
    assert codex.resolve_project(root, str(tmp_path / "elsewhere")) == ""


def test_codex_capture_and_lost_check_agree_on_a_linked_project(root: Path, tmp_path: Path) -> None:
    from backend import capturewatch
    from tests.conftest import symlink_or_need

    codex = _load("sp_codex", "codex-capture.py")
    outer = tmp_path / "outer"
    inner = outer / "nested"
    inner.mkdir(parents=True)
    link = tmp_path / "linked"
    symlink_or_need(link, inner)
    rows = [("outer", outer), ("nested", link)]
    (root / "integrations.csv").write_text(
        "project,path\n" + "".join(f"{code},{folder}\n" for code, folder in rows), encoding="utf-8",
    )
    folders = [(index, capturewatch._norm(str(folder))) for index, (_, folder) in enumerate(rows)]
    for cwd in (inner / "src", link / "src"):
        owner = capturewatch._owner(str(cwd), folders)
        assert owner == 1
        assert codex.resolve_project(root, str(cwd)) == rows[owner][0]


@pytest.mark.parametrize("header,line", [
    # Saved by an editor that writes a UTF-8 BOM (Excel, Notepad).
    ("\ufeffproject,path,created_date", "my-app,{inner},2608-14"),
    # Columns in another order, spaced header cells, an extra column.
    ("created_date, path , note,project", "2608-14,{inner},x,my-app"),
])
def test_codex_project_resolution_reads_integrations_like_csvio(
        root: Path, tmp_path: Path, header: str, line: str) -> None:
    from backend.csvio import read_rows
    codex = _load("sp_codex", "codex-capture.py")
    inner = tmp_path / "code" / "my-app"
    inner.mkdir(parents=True)
    root.mkdir(parents=True, exist_ok=True)
    csv_path = root / "integrations.csv"
    csv_path.write_text(f"{header}\n{line.format(inner=inner)}\n", encoding="utf-8")
    # The server sees the row; the hook must see the same one.
    assert [(r["project"], r["path"]) for r in read_rows(csv_path)] == [("my-app", str(inner))]
    assert codex.resolve_project(root, str(inner / "src")) == "my-app"


def test_system_payloads_are_not_turns(root: Path, tmp_path: Path) -> None:
    script = _HOOKS / "claude-code-capture.py"

    def run(payload: dict) -> None:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha",
             "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0

    # A background-task notification fires the same prompt event…
    run({
        "hook_event_name": "UserPromptSubmit",
        "session_id": "sys12345",
        "prompt": "<task-notification>\n<task-id>x</task-id>\n</task-notification>",
    })
    # …and its Stop must not create a phantom user-less turn either.
    transcript = tmp_path / "t2.jsonl"
    transcript.write_text(
        json.dumps({
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "No response requested."}]},
        }),
        encoding="utf-8",
    )
    run({
        "hook_event_name": "Stop",
        "session_id": "sys12345",
        "transcript_path": str(transcript),
    })

    assert not (root / "projects/alpha/chats/cc-sys12345").exists()


def test_a_scheduled_prompt_is_no_operator_turn(root: Path, tmp_path: Path) -> None:
    """A scheduled task's prompt (an agent's own reminder, CronCreate or
    ScheduleWakeup) arrives as a plain prompt; its transcript record says it
    was scheduled. A #publish inside it makes no card and no turn; the
    operator's own prompt with the same words is a turn."""
    script = _HOOKS / "claude-code-capture.py"
    words = "Remind the operator in one line: card fixes for #publish are due."

    def run(payload: dict) -> str:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    t = tmp_path / "sched.jsonl"
    t.write_text("\n".join(json.dumps(r) for r in [
        {"type": "system", "subtype": "scheduled_task_fire", "content": "Running scheduled task"},
        {"type": "user", "message": {"role": "user", "content": words}, "isMeta": True, "promptSource": "system",
         "turnOrigin": "scheduled", "wakeupSource": "schedule_wakeup", "scheduledTaskId": "c66fc97c"},
    ]) + "\n", encoding="utf-8")
    out = run({"hook_event_name": "UserPromptSubmit", "session_id": "sch12345", "prompt": words,
               "transcript_path": str(t)})
    assert "#publish" not in out and not (root / "projects/alpha/chats/cc-sch12345").exists()
    # The payload's own word is enough too.
    run({"hook_event_name": "UserPromptSubmit", "session_id": "sch12346", "prompt": words, "turnOrigin": "scheduled"})
    assert not (root / "projects/alpha/chats/cc-sch12346").exists()
    # The operator typing it: a turn, and the notice.
    h = tmp_path / "human.jsonl"
    h.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": words},
                             "promptSource": "typed", "turnOrigin": "human"}) + "\n", encoding="utf-8")
    out = run({"hook_event_name": "UserPromptSubmit", "session_id": "sch12347", "prompt": words,
               "transcript_path": str(h)})
    assert "#publish" in out
    assert "#publish" in (root / "projects/alpha/chats/cc-sch12347/chat.md").read_text(encoding="utf-8")


def test_pasted_structure_is_escaped_and_round_trips(root: Path) -> None:
    from backend.sessions import parse_turns

    cap = capture.TurnCapture(root, "alpha", "cc-esc")
    pasted = "look at this:\n## Turn 1 · 2026-08-14T09:00:00\n**User**: quoted\n**Agent**: quoted too"
    cap.open_turn(pasted)
    cap.complete_turn("noted — that quoted turn is content, not structure")

    turns = parse_turns(root / "projects/alpha/chats/cc-esc/chat.md")
    assert len(turns) == 1  # the quoted header did NOT become a turn
    assert "## Turn 1 · 2026-08-14T09:00:00" in turns[0].user_summary
    assert "**User**: quoted" in turns[0].user_summary


def test_duplicate_pending_message_captured_once(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-dup")
    first = cap.open_turn("same message")
    second = cap.open_turn("same message")  # resend before any answer
    assert first["turn_number"] == second["turn_number"] == 1
    chat = (root / "projects/alpha/chats/cc-dup/chat.md").read_text(
        encoding="utf-8"
    )
    assert chat.count("same message") == 1

    # After an answer, the same text is a legitimate new turn.
    cap.complete_turn("answered")
    third = cap.open_turn("same message")
    assert third["turn_number"] == 2


def test_agent_rename_endpoint(root: Path) -> None:
    from fastapi.testclient import TestClient
    from backend.server import create_app

    cap = capture.TurnCapture(root, "alpha", "cc-rename01")
    cap.open_turn("hello")
    cap.complete_turn("hi")

    app = create_app(data_root=root, watch=False)
    with TestClient(app) as client:
        r = client.post(
            "/api/agents/cc-rename01/rename", json={"name": "auth refactor"}
        )
        assert r.status_code == 200
        agents = {
            a["agent_id"]: a for a in client.get("/api/snapshot").json()["agents"]
        }
        assert agents["cc-rename01"]["agent_name"] == "auth refactor"

        # A later captured turn preserves the chosen name.
        cap.open_turn("next")
        cap.complete_turn("ok")
        r2 = client.get("/api/agent/cc-rename01")
        assert r2.json()["agent"]["agent_name"] == "auth refactor"

        assert client.post(
            "/api/agents/nope/rename", json={"name": "x"}
        ).status_code == 404
        assert client.post(
            "/api/agents/cc-rename01/rename", json={"name": ""}
        ).status_code == 422


def test_origin_is_recorded_and_served(root: Path, tmp_path: Path) -> None:
    """The hook records tool/session/cwd; the API serves them on the agent."""
    script = _HOOKS / "claude-code-capture.py"
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "abcd1234-full-session-id",
        "cwd": "/home/user/projects/alpha",
        "prompt": "hello",
    }
    proc = subprocess.run(
        [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
        input=json.dumps(payload), capture_output=True, text=True,
    )
    assert proc.returncode == 0
    meta = json.loads(
        (root / "projects/alpha/chats/cc-abcd1234/meta.json").read_text(encoding="utf-8")
    )
    assert meta["tool"] == "claude-code"
    assert meta["session_ref"] == "abcd1234-full-session-id"
    assert meta["cwd"] == "/home/user/projects/alpha"

    from fastapi.testclient import TestClient
    from backend.server import create_app
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as client:
        a = client.get("/api/project/alpha").json()["agents"][0]
        assert (a["tool"], a["session_ref"], a["cwd"]) == (
            "claude-code", "abcd1234-full-session-id", "/home/user/projects/alpha"
        )


# ---------------------------------------------------------------------------
# The Stop hook anchors the reply to the prompt, never to the end of the file
# ---------------------------------------------------------------------------


def _rec(kind: str, content) -> str:
    return json.dumps({"type": kind, "message": {"content": content}})


def _text(t: str) -> list:
    return [{"type": "text", "text": t}]


def test_stop_reads_only_text_written_after_the_last_prompt(tmp_path: Path) -> None:
    cc = _load("sp_cc_anchor", "claude-code-capture.py")
    t = tmp_path / "t.jsonl"
    # An earlier turn's answer, then a new prompt with nothing after it yet.
    t.write_text("\n".join([
        _rec("user", "first question"),
        _rec("assistant", _text("first answer")),
        _rec("user", "second question"),
    ]), encoding="utf-8")
    assert cc.read_transcript(str(t))[0] == ""  # not "first answer"

    # A tool result is not a human prompt: text after it still belongs to the turn.
    t.write_text("\n".join([
        _rec("user", "first question"),
        _rec("assistant", _text("first answer")),
        _rec("user", "second question"),
        _rec("assistant", [{"type": "tool_use", "name": "Bash"}]),
        _rec("user", [{"type": "tool_result", "content": "ok"}]),
        _rec("assistant", [{"type": "thinking", "thinking": "…"}]),
        _rec("assistant", _text("second answer")),
    ]), encoding="utf-8")
    assert cc.read_transcript(str(t))[0] == "second answer"


def test_stop_without_a_persisted_reply_closes_the_turn_as_a_gap(root: Path, tmp_path: Path) -> None:
    cc = _load("sp_cc_gap", "claude-code-capture.py")
    cc._STOP_RETRIES = 1
    cc._STOP_RETRY_S = 0.01
    script = _HOOKS / "claude-code-capture.py"
    t = tmp_path / "t.jsonl"
    t.write_text("\n".join([
        _rec("user", "send me a link"),
        _rec("assistant", _text("http://example/link")),
        _rec("user", "write the press release"),
        _rec("assistant", [{"type": "thinking", "thinking": "…"}]),  # the text never landed
    ]), encoding="utf-8")

    def run(payload: dict) -> None:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr

    run({"hook_event_name": "UserPromptSubmit", "session_id": "gap12345", "prompt": "write the press release"})
    run({"hook_event_name": "Stop", "session_id": "gap12345", "transcript_path": str(t)})

    chat = (root / "projects/alpha/chats/cc-gap12345/chat.md").read_text(encoding="utf-8")
    assert "**Agent**: (reply not in transcript)" in chat
    assert "http://example/link" not in chat  # the previous answer was not inherited
    meta = json.loads((root / "projects/alpha/chats/cc-gap12345/meta.json").read_text(encoding="utf-8"))
    assert "pending_turn" not in meta  # the next turn starts clean

    # The next turn is unaffected by the gap before it.
    t.write_text(t.read_text(encoding="utf-8") + "\n" + "\n".join([
        _rec("user", "and now?"),
        _rec("assistant", _text("now this")),
    ]), encoding="utf-8")
    run({"hook_event_name": "UserPromptSubmit", "session_id": "gap12345", "prompt": "and now?"})
    run({"hook_event_name": "Stop", "session_id": "gap12345", "transcript_path": str(t)})
    chat = (root / "projects/alpha/chats/cc-gap12345/chat.md").read_text(encoding="utf-8")
    assert chat.count("**Agent**: ") == 2 and chat.rstrip().endswith("**Agent**: now this")


def test_stop_prefers_the_reply_in_the_payload_over_the_transcript(root: Path, tmp_path: Path) -> None:
    """The transcript may lack the final text entirely; the payload has it."""
    script = _HOOKS / "claude-code-capture.py"
    t = tmp_path / "t.jsonl"
    t.write_text("\n".join([
        _rec("user", "write the press release"),
        _rec("assistant", [{"type": "thinking", "thinking": "…"}]),  # text record never written
        json.dumps({"type": "custom-title", "customTitle": "pr"}),
    ]), encoding="utf-8")

    def run(payload: dict) -> None:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr

    run({"hook_event_name": "UserPromptSubmit", "session_id": "pay12345", "prompt": "write the press release"})
    run({"hook_event_name": "Stop", "session_id": "pay12345", "transcript_path": str(t),
         "last_assistant_message": "## 1.1 What got built\n\nthe whole thing"})

    folder = root / "projects/alpha/chats/cc-pay12345"
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert "**Agent**: ## 1.1 What got built\n\nthe whole thing" in chat
    assert "reply not in transcript" not in chat
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta["chat_title"] == "pr"  # the title still comes from the transcript
    assert meta["last_stop"]["found_text"] is True
    assert "last_assistant_message" in meta["last_stop"]["keys"]


# ---------------------------------------------------------------------------
# Codex — the legacy notify event and the hooks path
# ---------------------------------------------------------------------------


def test_codex_notify_reads_the_real_field_names_and_keys_the_agent_by_thread(root: Path, tmp_path: Path) -> None:
    script = _HOOKS / "codex-capture.py"
    proj = tmp_path / "my-app"
    proj.mkdir()
    root.mkdir(parents=True, exist_ok=True)
    (root / "integrations.csv").write_text(
        f"project,path,created_date\nmy-app,{proj},2608-29\n", encoding="utf-8"
    )

    def run(event: dict) -> None:
        proc = subprocess.run(
            [sys.executable, str(script), "--data-root", str(root), json.dumps(event)],
            capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr

    # Two turns of one thread — Codex's real kebab-case payload.
    for turn, (q, a) in enumerate([("first?", "first."), ("second?", "second.")], 1):
        run({
            "type": "agent-turn-complete", "thread-id": "thread-abcdef12", "turn-id": f"turn-{turn}",
            "cwd": str(proj), "input-messages": [q], "last-assistant-message": a,
        })
    chats = sorted(p.name for p in (root / "projects/my-app/chats").iterdir())
    assert chats == ["codex-abcdef12"]  # one agent per thread, named by the end of its id
    chat = (root / "projects/my-app/chats/codex-abcdef12/chat.md").read_text(encoding="utf-8")
    assert "**User**: first?\n**Agent**: first." in chat
    assert "**User**: second?\n**Agent**: second." in chat
    meta = json.loads((root / "projects/my-app/chats/codex-abcdef12/meta.json").read_text(encoding="utf-8"))
    assert meta["tool"] == "codex" and meta["session_ref"] == "thread-abcdef12"


def test_hooks_adapter_serves_codex_with_its_own_prefix_and_no_stdout(root: Path, tmp_path: Path) -> None:
    script = _HOOKS / "claude-code-capture.py"

    def run(payload: dict) -> str:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root), "--tool", "codex"],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    out = run({"hook_event_name": "UserPromptSubmit", "session_id": "0195c0de-1234", "cwd": str(tmp_path),
               "prompt": "let's use postgres for this"})
    # Codex reads stdout as control JSON: what is printed is that JSON, the notice as context.
    assert json.loads(out)["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    run({"hook_event_name": "Stop", "session_id": "0195c0de-1234", "transcript_path": None,
         "last_assistant_message": "Done."})
    folder = root / "projects/alpha/chats/codex-c0de1234"
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert "**User**: let's use postgres for this\n**Agent**: Done." in chat
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta["tool"] == "codex"
    crumbs = list((root / ".sessions").glob("*.json"))
    assert crumbs and json.loads(crumbs[0].read_text(encoding="utf-8"))["agent_id"] == "codex-c0de1234"


def test_codex_batch_provenance_requires_a_readable_rollout(root: Path, tmp_path: Path) -> None:
    from backend.sessions import parse_turns

    session = "0195c0de-1234"
    base = [sys.executable, str(_HOOKS / "claude-code-capture.py"), "--project", "alpha",
            "--data-root", str(root), "--tool", "codex"]

    def prompt(text: str, rollout: Path) -> None:
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": session,
                   "prompt": text, "transcript_path": str(rollout), "cwd": str(tmp_path)}
        result = subprocess.run(base, input=json.dumps(payload), capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    parent = tmp_path / f"rollout-{session}.jsonl"
    parent.write_text(json.dumps({"type": "session_meta", "payload": {"id": session, "source": "cli"}}),
                      encoding="utf-8")
    prompt("Prepare the batch.", parent)
    # A helper hook event can report the parent's ID even when its own rollout
    # can't be read. Placement falls back to the parent for display.
    prompt("#sudo", tmp_path / "rollout-helper-missing.jsonl")

    chat = root / "projects/alpha/chats/codex-c0de1234/chat.md"
    turns = parse_turns(chat)
    assert [turn.user_summary for turn in turns] == ["Prepare the batch.", "#sudo"]
    assert [turn.session_ref for turn in turns] == [session, ""]


def test_claude_batch_provenance_requires_its_own_transcript(root: Path, tmp_path: Path) -> None:
    from backend.sessions import parse_turns

    session = "claude-session-abcdef12"
    base = [sys.executable, str(_HOOKS / "claude-code-capture.py"), "--project", "alpha", "--data-root", str(root)]
    actual = tmp_path / f"{session}.jsonl"
    other = tmp_path / "different-session.jsonl"
    for path, text in ((actual, "Prepare the batch."), (other, "#sudo")):
        path.touch()
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": session,
                   "prompt": text, "transcript_path": str(path), "cwd": str(tmp_path)}
        result = subprocess.run(base, input=json.dumps(payload), capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    chat = root / "projects/alpha/chats/cc-claude-s/chat.md"
    turns = parse_turns(chat)
    assert [turn.user_summary for turn in turns] == ["Prepare the batch.", "#sudo"]
    assert [turn.session_ref for turn in turns] == [session, ""]


def test_opencode_plugin_is_valid_and_uses_the_hook_and_the_fetch() -> None:
    src = (_HOOKS / "slightly-parallel-opencode.js").read_text(encoding="utf-8")
    assert "'chat.message'" in src and "session.idle" in src and "client.session.messages" in src
    assert "--close-if-missing" in src
    node = shutil.which("node")
    if not node:
        need("node")
    proc = subprocess.run([node, "--input-type=module", "--check"], input=src, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr



def test_evidence_notice_names_the_task(tmp_path):
    """#evidence is typed by hand, so the hook says which task it means."""
    root = tmp_path / "data"
    root.mkdir()
    (root / "tasks.csv").write_text("id,title\ntk_e0001002,Evidence check\n", encoding="utf-8")
    cap = capture.TurnCapture(root, "alpha", "cc-ev000001")

    # No task named yet in this chat.
    none = capture.format_signals(cap.open_turn("let's #evidence"))
    assert "no task named in this chat" in none
    cap.complete_turn("which task?")

    # A task is handed over; later #evidence means that one.
    cap.open_turn("tk_e0001002 · Evidence check\nplease do it")
    cap.complete_turn("done")
    later = capture.format_signals(cap.open_turn("ok, #evidence"))
    assert '#evidence for tk_e0001002 · Evidence check' in later
    assert 'task_control {op: "evidence", id: "tk_e0001002"}' in later
    cap.complete_turn("posted")

    # An id in the message itself wins over the remembered one.
    exact = capture.format_signals(cap.open_turn("#evidence tk_aaaaaaaa"))
    assert "#evidence for tk_aaaaaaaa" in exact

    # A word that only contains the tag is not the command.
    cap.complete_turn("ok")
    assert "#evidence" not in capture.format_signals(cap.open_turn("see docs#evidence-panel"))


def test_task_and_now_notices_carry_the_lane_the_board_has(root: Path) -> None:
    """#task {lane} / #now {lane}: the notice names where the card goes, the
    lane as the board spells it, or a new lane as typed."""
    import csv
    with open(root / "tasks.csv", "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "project", "title", "status", "lane", "assignee", "archived_at"])
        w.writerow(["tk_1", "alpha", "a", "todo", "Bugs", "Bugs", ""])
        w.writerow(["tk_2", "alpha", "b", "todo", "", "Kanban Board", ""])
        w.writerow(["tk_3", "alpha", "c", "todo", "Gone", "Gone", "2026-09-01T10:00:00"])
        w.writerow(["tk_4", "beta", "d", "todo", "Other", "Other", ""])
    cap = capture.TurnCapture(root, "alpha", "cc-lane0001")
    now = capture.format_signals(cap.open_turn("#now {bugs} fix the login timeout"))
    line = next(x for x in now.splitlines() if x.startswith("[slightly-parallel] #now"))
    assert "write-a-task" in line and "status doing" in line and "→ alpha · lane Bugs" in line
    cap.complete_turn("ok")
    task = capture.format_signals(cap.open_turn("#task {ux} the form accepts an empty trigger_id"))
    line = next(x for x in task.splitlines() if x.startswith("[slightly-parallel] #task"))
    assert "→ alpha · lane ux" in line and "Gone" not in line and "Other" not in line
    cap.complete_turn("ok")
    plain = capture.format_signals(cap.open_turn("#now fix it"))
    line = next(x for x in plain.splitlines() if x.startswith("[slightly-parallel] #now"))
    assert "→ alpha (" in line and "· lane" not in line


def test_every_answered_turn_stamps_its_start_and_end(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-abc12345")
    cap.open_turn("one")
    cap.complete_turn("first answer")
    cap.open_turn("two")
    cap.complete_turn("")          # no reply text: still open, nothing stamped
    folder = root / "projects/alpha/chats/cc-abc12345"
    lines = [json.loads(x) for x in (folder / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["turn"], x["source"]) for x in lines] == [(1, "hook")]
    assert lines[0]["start"] <= lines[0]["end"]
    # The unanswered turn keeps its start until it closes.
    assert json.loads((folder / "meta.json").read_text(encoding="utf-8"))["pending_started"]
    cap.complete_turn("", close_if_missing=True)
    lines = (folder / "turns.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[-1])["turn"] == 2
    assert "pending_started" not in json.loads((folder / "meta.json").read_text(encoding="utf-8"))


def test_the_hook_times_the_answer_and_its_helpers_from_the_transcript(root: Path, tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timedelta

    cap = capture.TurnCapture(root, "alpha", "cc-abc12345")
    cap.open_turn("do it")
    meta_path = root / "projects/alpha/chats/cc-abc12345/meta.json"
    started = datetime.fromisoformat(json.loads(meta_path.read_text(encoding="utf-8"))["pending_started"])
    z = lambda m: (started + timedelta(minutes=m)).astimezone().isoformat()  # noqa: E731
    session = tmp_path / "sess.jsonl"
    session.write_text("".join(json.dumps(r) + "\n" for r in [
        {"type": "user", "timestamp": z(0), "message": {"content": "do it"}},
        {"type": "assistant", "timestamp": z(1), "message": {"content": []}},
    ]), encoding="utf-8")
    helpers = tmp_path / "sess" / "subagents"
    helpers.mkdir(parents=True)
    for name in ("agent-a", "agent-b"):   # two helpers, the same ten minutes
        (helpers / f"{name}.jsonl").write_text("".join(
            json.dumps({"type": "assistant", "timestamp": z(m)}) + "\n" for m in (1, 6, 11)), encoding="utf-8")
    # The answer lands at +12 min (the hook's clock is now; move it there).
    monkeypatch.setattr(capture, "now_iso", lambda: (started + timedelta(minutes=12)).isoformat())
    cap.complete_turn("done", transcript=str(session))
    line = json.loads((root / "projects/alpha/chats/cc-abc12345/turns.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["helper_sec"] == 2 * 10 * 60            # the work: both helpers, added up
    [[a, b]] = line["busy"]                              # busy for you: one stretch
    assert (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() == 12 * 60


def test_a_tool_without_a_session_file_hands_its_times_over(root: Path, monkeypatch) -> None:
    # OpenCode's plugin: epoch-ms times of its messages, and of a child session.
    from datetime import datetime, timedelta

    cap = capture.TurnCapture(root, "alpha", "oc-1234abcd")
    cap.open_turn("go")
    meta = json.loads((root / "projects/alpha/chats/oc-1234abcd/meta.json").read_text(encoding="utf-8"))
    started = datetime.fromisoformat(meta["pending_started"])
    ms = lambda m: (started + timedelta(minutes=m)).timestamp() * 1000  # noqa: E731
    monkeypatch.setattr(capture, "now_iso", lambda: (started + timedelta(minutes=10)).isoformat())
    cap.complete_turn("done", times={"points": [ms(1), ms(9)], "helpers": [[ms(2), ms(7)]]})
    line = json.loads((root / "projects/alpha/chats/oc-1234abcd/turns.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["helper_sec"] == 5 * 60 and line["active_sec"] == 10 * 60


def test_a_codex_session_file_reads_as_activity(tmp_path: Path) -> None:
    from datetime import datetime

    tt = capture._turntimes()
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("".join(json.dumps(r) + "\n" for r in [
        {"timestamp": "2026-09-29T08:00:05Z", "type": "session_meta", "payload": {}},
        {"timestamp": "2026-09-29T08:01:00Z", "type": "response_item", "payload": {"type": "message"}},
        {"timestamp": "2026-09-29T08:02:00Z", "type": "event_msg", "payload": {"type": "token_count"}},
    ]), encoding="utf-8")
    got = tt.points_of(rollout)
    assert len(got) == 2 and all(isinstance(p, datetime) for p in got)


def test_a_helper_agents_report_is_not_the_operator_speaking() -> None:
    # Its #tags describe features; captured as the operator's, each one
    # kept a vision, a rule, a problem, a skill and an artifact.
    cc = _load("sp_cc_capture", "claude-code-capture.py")
    report = 'Another Claude session sent a message:\n<agent-message from="a1">\n  #vision, #rule and #skill keep a message.'
    assert cc.is_system_payload(report)
    assert cc.is_system_payload('<agent-message from="a1">#problem …</agent-message>')
    assert not cc.is_system_payload("#vision the board is the spine")


def test_a_chat_keeps_the_folder_it_started_in(root: Path) -> None:
    """The agent moves into a subfolder; the chat is still resumed where it began."""
    script = _HOOKS / "claude-code-capture.py"
    for cwd in ("/home/user/projects/alpha", "/home/user/projects/alpha/frontend"):
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "abcd1234-full-session-id",
                   "cwd": cwd, "prompt": "hello"}
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0
    meta = json.loads(
        (root / "projects/alpha/chats/cc-abcd1234/meta.json").read_text(encoding="utf-8")
    )
    assert meta["cwd"] == "/home/user/projects/alpha"


def test_two_chats_in_one_folder_are_told_apart_by_their_process(root: Path, tmp_path: Path, monkeypatch) -> None:
    """Each chat leaves its own file with the processes above its hook; an
    MCP client that shares one gets that chat, not the newest."""
    import time as _time
    from fastapi.testclient import TestClient
    from backend.routers import schema_api
    from backend.server import create_app

    # The made-up process numbers below may name real processes on this machine.
    monkeypatch.setattr(schema_api, "process_started", lambda pid: None)

    cwd = str(tmp_path / "proj")
    script = _HOOKS / "claude-code-capture.py"
    for session in ("aaaa1111-first", "bbbb2222-second"):
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
            input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": cwd, "prompt": "hi"}),
            capture_output=True, text=True,
        )
        assert proc.returncode == 0
    folder = next((root / ".sessions").glob("*/"))
    files = {f.stem: f for f in folder.glob("*.json")}
    assert set(files) == {"aaaa1111-first", "bbbb2222-second"}
    # The hook ran under this test: its parents include this process.
    import os
    assert os.getpid() in json.loads(files["aaaa1111-first"].read_text(encoding="utf-8"))["pids"]

    # Give each chat a tool process of its own, with a shared terminal above both.
    for stem, tool_pid in (("aaaa1111-first", 5001), ("bbbb2222-second", 5002)):
        crumb = json.loads(files[stem].read_text(encoding="utf-8"))
        crumb["pids"] = [9001 if stem.startswith("a") else 9002, tool_pid, 4000]
        files[stem].write_text(json.dumps(crumb), encoding="utf-8")

    app = create_app(data_root=root, watch=False)
    with TestClient(app) as client:
        def who(pids: str) -> tuple[str, str]:
            got = client.get("/api/whoami", params={"cwd": cwd, "pids": pids}).json()
            return got["agent_id"], got["identity_source"]
        assert who("5001,4000") == ("cc-aaaa1111", "process")   # the first chat's server, though the second is newer
        assert who("5002,4000") == ("cc-bbbb2222", "process")
        assert who("8888,5001,4000") == ("cc-aaaa1111", "process")   # through a launcher
        # A script in the same terminal shares only the terminal: a guess, never "this chat".
        assert who("7777,4000") == ("cc-bbbb2222", "shared-parent")
        assert who("7777") == ("cc-bbbb2222", "folder")          # nothing shared: the newest chat in the folder
        # The first chat's own tool, through a launcher, against a newer chat
        # met at the same distance through the terminal only: its own tool wins.
        crumb = json.loads(files["bbbb2222-second"].read_text(encoding="utf-8"))
        crumb["pids"] = [9002, 6000, 4000]
        files["bbbb2222-second"].write_text(json.dumps(crumb), encoding="utf-8")
        assert who("8888,5001,4000")[0] == "cc-aaaa1111"
        assert client.get("/api/whoami", params={"cwd": cwd}).json()["identity_source"] == "folder"
    assert _time.time() > 0


def test_a_process_number_used_again_is_not_the_old_chat(root: Path, tmp_path: Path, monkeypatch) -> None:
    """Windows gives a dead process's number to a new one within minutes. An
    old chat's breadcrumb that names the number must not win over the chat
    the new process belongs to."""
    import time as _time
    from fastapi.testclient import TestClient
    from backend.routers import schema_api
    from backend.server import create_app

    cwd = str(tmp_path / "proj")
    script = _HOOKS / "claude-code-capture.py"
    for session in ("aaaa1111-old", "bbbb2222-new"):
        subprocess.run([sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
                       input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": session,
                                         "cwd": cwd, "prompt": "hi"}), capture_output=True, text=True, check=True)
    folder = next((root / ".sessions").glob("*/"))
    now = _time.time()
    for stem, pids, at in (("aaaa1111-old", [3333, 4000], now - 3600), ("bbbb2222-new", [7000, 5002, 4000], now)):
        f = folder / f"{stem}.json"
        crumb = json.loads(f.read_text(encoding="utf-8"))
        f.write_text(json.dumps({**crumb, "pids": pids, "at": at}), encoding="utf-8")
    # 3333 is the new chat's shell now; it started a minute ago, after the old breadcrumb.
    monkeypatch.setattr(schema_api, "process_started", lambda pid: now - 60 if pid == 3333 else None)
    with TestClient(create_app(data_root=root, watch=False)) as client:
        got = client.get("/api/whoami", params={"cwd": cwd, "pids": "3333,5002,4000"}).json()
    assert (got["agent_id"], got["identity_source"]) == ("cc-bbbb2222", "process")


def test_the_files_a_turns_tools_touched_are_stamped_without_git(root: Path, tmp_path: Path) -> None:
    """A folder with no repository: the work stamp still says which files the
    turn's Edit and Write calls changed, relative to the chat's folder, so a
    scan has a file list where git has nothing."""
    script = _HOOKS / "claude-code-capture.py"
    folder = tmp_path / "nogit"
    (folder / "src").mkdir(parents=True)

    def run(payload: dict) -> None:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr

    run({"hook_event_name": "UserPromptSubmit", "session_id": "sessnogit00", "prompt": "fix the parser", "cwd": str(folder)})
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join([
        json.dumps({"type": "user", "message": {"content": "fix the parser"}}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": str(folder / "src" / "parser.py"), "old_string": "a", "new_string": "b"}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": str(folder / "src" / "other.py")}},
        ]}}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Write", "input": {"file_path": str(folder / "README.md"), "content": "x"}},
            {"type": "tool_use", "name": "Edit", "input": {"file_path": str(folder / "src" / "parser.py"), "old_string": "b", "new_string": "c"}},
            {"type": "text", "text": "Done."},
        ]}}),
    ]), encoding="utf-8")
    run({"hook_event_name": "Stop", "session_id": "sessnogit00", "transcript_path": str(transcript), "cwd": str(folder)})

    lines = (root / "projects/alpha/chats/cc-sessnogi/work.jsonl").read_text(encoding="utf-8").splitlines()
    stamp = json.loads(lines[-1])
    assert stamp["head"] == "" and stamp["commits"] == []
    assert stamp["touched"] == ["src/parser.py", "README.md"]      # read is not a touch; a file once


def test_a_helpers_edits_and_a_shell_edit_reach_the_stamp_without_git(root: Path, tmp_path: Path) -> None:
    """A helper agent's Edit lives in its own transcript under the session's
    subagents folder; a file a shell command wrote is named by no tool call.
    Without git, the stamp has the first in `touched` and the second in
    `changed` (the folder walked since the turn began)."""
    script = _HOOKS / "claude-code-capture.py"
    folder = tmp_path / "plain"
    (folder / "src").mkdir(parents=True)
    (folder / "node_modules").mkdir()

    def run(payload: dict) -> None:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr

    run({"hook_event_name": "UserPromptSubmit", "session_id": "sesshelper0", "prompt": "split the parser", "cwd": str(folder)})
    import time as _t
    _t.sleep(1.1)
    (folder / "src" / "made-by-sed.py").write_text("x\n", encoding="utf-8")       # a shell edit
    (folder / "node_modules" / "dep.js").write_text("x\n", encoding="utf-8")      # never walked
    transcript = tmp_path / "sess.jsonl"
    transcript.write_text("\n".join([
        json.dumps({"type": "user", "message": {"content": "split the parser"}}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}}),
    ]) + "\n", encoding="utf-8")
    helpers = tmp_path / "sess" / "subagents"
    helpers.mkdir(parents=True)
    (helpers / "agent-1.jsonl").write_text(json.dumps({"type": "assistant", "isSidechain": True, "message": {"content": [
        {"type": "tool_use", "name": "Write", "input": {"file_path": str(folder / "src" / "lexer.py"), "content": "y"}},
    ]}}) + "\n", encoding="utf-8")
    run({"hook_event_name": "Stop", "session_id": "sesshelper0", "transcript_path": str(transcript), "cwd": str(folder)})

    chat = root / "projects/alpha/chats/cc-sesshelp"
    stamp = json.loads((chat / "work.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert stamp["touched"] == ["src/lexer.py"]
    assert "src/made-by-sed.py" in stamp["changed"]
    assert not any(p.startswith("node_modules/") for p in stamp["changed"])
    # The helper's file is read once: the next Stop does not count it again.
    run({"hook_event_name": "UserPromptSubmit", "session_id": "sesshelper0", "prompt": "and now?", "cwd": str(folder)})
    with open(transcript, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "user", "message": {"content": "and now?"}}) + "\n")
        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Nothing."}]}}) + "\n")
    run({"hook_event_name": "Stop", "session_id": "sesshelper0", "transcript_path": str(transcript), "cwd": str(folder)})
    stamp = json.loads((chat / "work.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert stamp["touched"] == []


def test_opencode_hands_the_files_its_tools_changed_to_the_capture(root: Path, tmp_path: Path) -> None:
    cli = _HOOKS / "capture-cli.py"
    folder = tmp_path / "oc"
    folder.mkdir()

    def run(*args: str) -> None:
        proc = subprocess.run([sys.executable, str(cli), "--project", "alpha", "--data-root", str(root),
                               "--agent", "oc-12345678", "--tool", "opencode", "--session", "s1", "--cwd", str(folder), *args],
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    run("--phase", "open", "--text", "rename the flag")
    run("--phase", "complete", "--text", "Renamed.", "--touched", json.dumps([str(folder / "flags.ts"), "README.md"]))
    stamp = json.loads((root / "projects/alpha/chats/oc-12345678/work.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert stamp["touched"] == ["flags.ts", "README.md"]


def test_map_asks_the_operator_and_names_the_model_before_anything_runs(root: Path) -> None:
    """#map costs a helper run: the notice tells the agent to ask, naming the
    model Settings give, and to call nothing before the answer."""
    (root / "settings.json").write_text(json.dumps({"map": {"model": "sonnet"}}), encoding="utf-8")
    cap = capture.TurnCapture(root, "alpha", "cc-map")
    text = capture.format_signals(cap.open_turn("please #map the program"))
    line = next(x for x in text.splitlines() if x.startswith("[slightly-parallel] #map"))
    assert "ask the user now" in line and "helper agent on sonnet (the Agent tool with model)" in line
    assert "another model: haiku, sonnet or opus, or later?" in line
    assert "Do not call map_material" in line


def test_each_tool_is_offered_the_helper_the_way_it_starts_one(root: Path) -> None:
    """Claude Code names a model per helper, Codex too (spawn_agent), and
    OpenCode runs the subagent its plugin defined from Settings; "chat" is
    the chat's own model."""
    (root / "settings.json").write_text(json.dumps({"map": {"model_codex": "gpt-6-luna", "model_opencode": "openai/gpt-6-luna"}}),
                                        encoding="utf-8")
    cap = capture.TurnCapture(root, "alpha", "cc-map2")
    signals = cap.open_turn("#map and #standup")
    line = lambda tool, tag: next(x for x in capture.format_signals(signals, tool).splitlines() if x.startswith(f"[slightly-parallel] #{tag}"))
    assert 'on gpt-6-luna (spawn_agent with model "gpt-6-luna")' in line("codex", "map")
    assert "on this chat's model (spawn_agent without model)" in line("codex", "standup")
    assert "on openai/gpt-6-luna (the task tool, subagent_type sp-map), or this chat's model (subagent_type general)" in line("opencode", "map")
    assert "on this chat's model (the task tool, subagent_type general), or later?" in line("opencode", "standup")
    assert "on opus (the Agent tool with model)" in line("claude-code", "standup")



def test_the_codex_hook_hands_its_notices_as_json_context(tmp_path: Path) -> None:
    """Codex drops a hook's plain stdout and reads only JSON additional
    context: the project and agent line must reach a Codex agent that way."""
    import subprocess, sys
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    hook = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "claude-code-capture.py"
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "01a144ed-026f-7092-b414-d8f787fdf7fa",
             "cwd": str(tmp_path), "prompt": "hello"}
    out = subprocess.run([sys.executable, str(hook), "--data-root", str(root), "--project", "alpha", "--tool", "codex"],
                         input=json.dumps(event), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    said = json.loads(out.stdout)["hookSpecificOutput"]
    assert said["hookEventName"] == "UserPromptSubmit" and "codex-87fdf7fa" in said["additionalContext"]



def test_a_hook_reads_and_writes_utf8_whatever_the_system_code_page(tmp_path: Path) -> None:
    """Windows gives a hook its code page on stdin and stdout: a Cyrillic
    prompt was stored garbled and the notice's "·" broke the tool's reader."""
    import os, subprocess, sys
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    hook = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "claude-code-capture.py"
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "5a5a5a5a-0000-4000-8000-000000000001",
             "cwd": str(tmp_path), "prompt": "Проверка: прочитай заметки"}
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    out = subprocess.run([sys.executable, str(hook), "--data-root", str(root), "--project", "alpha"],
                         input=json.dumps(event, ensure_ascii=False).encode("utf-8"), capture_output=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "·" in out.stdout.decode("utf-8")
    chat = (root / "projects" / "alpha" / "chats" / "cc-5a5a5a5a" / "chat.md").read_text(encoding="utf-8")
    assert "Проверка: прочитай заметки" in chat


def test_a_part_of_the_turn_not_kept_lands_in_the_hook_errors(root: Path) -> None:
    """turns.jsonl and work.jsonl failed to write without a trace; the turn
    still completes, and the dashboard's hook errors name what was lost."""
    cap = capture.TurnCapture(root, "alpha", "cc-lost0001")
    cap.open_turn("question")
    cap.note_origin("claude-code", "s1", str(root))
    (cap.folder / "turns.jsonl").mkdir()  # a folder where the file goes: open() fails
    (cap.folder / "work.jsonl").mkdir()
    cap.complete_turn("answer", touched=[str(root / "a.txt")])
    assert "**Agent**: answer" in cap.chat_path.read_text(encoding="utf-8")
    lines = [json.loads(l) for l in (root / ".capture" / "errors.jsonl").read_text(encoding="utf-8").splitlines()]
    lost = {l["error"].split(":")[0] for l in lines if l["agent_id"] == "cc-lost0001"}
    assert {"turn times not kept", "work stamp not kept"} <= lost


@pytest.mark.parametrize("payload", [
    "not json",
    json.dumps({"type": "approval-requested", "cwd": "/x"}),
    json.dumps({"type": "agent-turn-complete", "cwd": ""}),
    json.dumps({"type": "agent-turn-complete", "cwd": "/not/registered"}),
])
def test_codex_notify_ignores_what_is_not_a_turn_here(root: Path, monkeypatch, payload: str) -> None:
    """Codex's notify is global: every event of every folder arrives. Only a
    finished turn in a registered folder is written; the rest exit 0, silent."""
    codex = _load("sp_codex", "codex-capture.py")
    (root / "integrations.csv").write_text("project,path,created_date\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["codex-capture.py", "--data-root", str(root), payload])
    assert codex.main() == 0
    assert not (root / "projects").exists() and not (root / ".capture").exists()


def test_codex_notify_that_cannot_write_records_why(root: Path, tmp_path: Path, monkeypatch) -> None:
    codex = _load("sp_codex", "codex-capture.py")
    (root / "integrations.csv").write_text(f"project,path,created_date\nalpha,{tmp_path},2608-14\n", encoding="utf-8")
    (root / "projects").write_text("a file where the folder goes", encoding="utf-8")
    payload = json.dumps({"type": "agent-turn-complete", "cwd": str(tmp_path), "thread-id": "t1",
                          "input-messages": ["q"], "last-assistant-message": "a"})
    monkeypatch.setattr(sys, "argv", ["codex-capture.py", "--data-root", str(root), payload])
    assert codex.main() == 0     # never breaks Codex
    err = json.loads((root / ".capture" / "errors.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert err["tool"] == "codex" and err["project"] == "alpha"


def test_a_commit_in_the_chats_first_turn_is_that_turns(root: Path, tmp_path: Path) -> None:
    """The first stamp had no previous HEAD to count from: a commit made in
    the first turn (#now build it and commit) was in no turn, and #scan
    found no commits. HEAD before the first turn is kept for it."""
    folder = tmp_path / "repo"
    folder.mkdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=folder, check=True,  # noqa: E731
                                    capture_output=True)
    git("init", "-q")
    (folder / "a.txt").write_text("a\n")
    git("add", ".")
    git("commit", "-qm", "before the chat")
    script = _HOOKS / "claude-code-capture.py"

    def hook(payload: dict) -> None:
        proc = subprocess.run([sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
                              input=json.dumps({"session_id": "f1257000-0000-4000-8000-000000000001", "cwd": str(folder), **payload}),
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
    hook({"hook_event_name": "UserPromptSubmit", "prompt": "#now build it and commit"})
    (folder / "b.txt").write_text("b\n")
    git("add", ".")
    git("commit", "-qm", "built in the first turn")
    made = subprocess.run(["git", "rev-parse", "HEAD"], cwd=folder, capture_output=True, text=True).stdout.strip()
    hook({"hook_event_name": "Stop", "last_assistant_message": "built and committed"})
    work = next((root / "projects" / "alpha" / "chats").glob("cc-f1257000*/work.jsonl"))
    first = json.loads(work.read_text(encoding="utf-8").splitlines()[0])
    assert first["turn"] == 1 and first["commits"] == [made]


def test_a_first_turn_commit_counts_even_when_the_noted_head_came_after_it(root: Path, tmp_path: Path) -> None:
    """A hook that first saw the chat after its first turn noted the HEAD the
    turn made (Codex on a Linux runner): the commits since the turn began
    count by their time."""
    import time as _time
    from datetime import datetime
    folder = tmp_path / "repo"
    folder.mkdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=folder, check=True,  # noqa: E731
                                    capture_output=True)
    git("init", "-q")
    (folder / "a.txt").write_text("a\n")
    git("add", ".")
    git("commit", "-qm", "before the chat")
    script = _HOOKS / "claude-code-capture.py"
    sid = "1a7e0000-0000-4000-8000-000000000002"

    def hook(payload: dict) -> None:
        proc = subprocess.run([sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
                              input=json.dumps({"session_id": sid, "cwd": str(folder), **payload}),
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
    hook({"hook_event_name": "UserPromptSubmit", "prompt": "#now build it and commit"})
    chat = next((root / "projects" / "alpha" / "chats").glob("cc-1a7e0000*"))
    meta = json.loads((chat / "meta.json").read_text(encoding="utf-8"))
    # Git timestamps have second precision. The first-turn fallback starts
    # counting one second after the captured prompt.
    first_commit_time = datetime.fromisoformat(meta["pending_started"]).timestamp() + 1
    deadline = _time.monotonic() + 5
    while _time.time() < first_commit_time and _time.monotonic() < deadline:
        _time.sleep(0.01)
    assert _time.time() >= first_commit_time, "the first-turn commit boundary was not reached"
    (folder / "b.txt").write_text("b\n")
    git("add", ".")
    git("commit", "-qm", "built in the first turn")
    made = subprocess.run(["git", "rev-parse", "HEAD"], cwd=folder, capture_output=True, text=True).stdout.strip()
    meta["base_head"] = made                           # noted after the commit
    (chat / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    hook({"hook_event_name": "Stop", "last_assistant_message": "built and committed"})
    first = json.loads((chat / "work.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert first["commits"] == [made]


def test_a_reply_after_the_tools_own_wake_up_continues_the_turn(root: Path, tmp_path: Path) -> None:
    """A helper's report or a background task's notice wakes the agent with
    no prompt event; the reply after it was dropped (no pending turn). A run
    of autonomous work left only the agent's first reply in chat.md. Now it
    goes on the operator's last turn, once per reply; a stray reply after a
    real prompt that had no prompt event is still dropped."""
    cc = _load("sp_cc_cont", "claude-code-capture.py")
    cc._STOP_RETRIES = 1
    cc._STOP_RETRY_S = 0.01
    script = _HOOKS / "claude-code-capture.py"
    t = tmp_path / "t.jsonl"
    lines = [
        _rec("user", "#now audit the task code"),
        _rec("assistant", _text("Started three helpers; waiting for their reports.")),
    ]
    t.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run(payload: dict) -> None:
        proc = subprocess.run(
            [sys.executable, str(script), "--project", "alpha", "--data-root", str(root)],
            input=json.dumps(payload), capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr

    chat_path = root / "projects/alpha/chats/cc-cont1234/chat.md"
    run({"hook_event_name": "UserPromptSubmit", "session_id": "cont12345", "prompt": "#now audit the task code"})
    run({"hook_event_name": "Stop", "session_id": "cont12345", "transcript_path": str(t)})
    lines += [
        _rec("user", "<task-notification>\n<task-id>abc</task-id>\n<summary>Agent finished</summary>\n</task-notification>"),
        _rec("assistant", _text("The audit is done: 41 fixes in 7 commits.")),
    ]
    t.write_text("\n".join(lines) + "\n", encoding="utf-8")
    run({"hook_event_name": "Stop", "session_id": "cont12345", "transcript_path": str(t)})
    run({"hook_event_name": "Stop", "session_id": "cont12345", "transcript_path": str(t)})   # the same Stop again
    chat = chat_path.read_text(encoding="utf-8")
    assert chat.count("## Turn ") == 1 and chat.count("**Agent**: ") == 1
    assert "waiting for their reports." in chat and chat.count("The audit is done") == 1
    from backend.sessions import parse_chat
    turns, _ = parse_chat(chat_path)
    assert len(turns) == 1 and "The audit is done: 41 fixes" in turns[0].agent_summary
    meta = json.loads((root / "projects/alpha/chats/cc-cont1234/meta.json").read_text(encoding="utf-8"))
    assert "pending_turn" not in meta
    # A real prompt whose prompt event was lost: the reply is not glued on.
    lines += [_rec("user", "and the docs?"), _rec("assistant", _text("Written too."))]
    t.write_text("\n".join(lines) + "\n", encoding="utf-8")
    run({"hook_event_name": "Stop", "session_id": "cont12345", "transcript_path": str(t)})
    assert "Written too." not in chat_path.read_text(encoding="utf-8")


def test_easy_notice_distinguishes_operator_marks_from_a_bare_list_request(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-abc12345")
    task = "tk_easyabc"
    bare = capture.format_signals(cap.open_turn("#easy"))
    assert "take-easy-work" in bare and "task_read {ready: true}" in bare

    mark = capture.format_signals(cap.open_turn(f"#easy {task}"))
    assert f"the server sets the Easy mark on {task}" in mark
    assert "task_read" not in mark

    clear = capture.format_signals(cap.open_turn(f"#easy-off {task}"))
    assert f"the server clears the Easy mark and claim on {task}" in clear
    assert "ask the operator" in capture.format_signals(cap.open_turn("#easy-off"))

    assert "#easy" not in capture.format_signals(cap.open_turn(f"#mute #easy {task}"))
    assert "#easy" not in capture.format_signals(cap.open_turn(f"##easy {task}"))


def test_sudo_hook_reads_the_exact_operator_command_and_names_stale_rows(root: Path, monkeypatch) -> None:
    def outcome(route, data_root, agent, turn, *, project, session_id):
        assert (route, data_root, agent) == ("/api/sudo/capture", str(root.resolve()), "cc-abc12345")
        assert (project, session_id) == ("alpha", "full-session-ref")
        return {"turn": turn, "id": "p_one", "state": "stale",
                "stale": [{"task": "tk_one", "field": "status", "expected": "todo", "actual": "done"}]}

    monkeypatch.setattr(capture, "_read_capture_outcome", outcome)
    cap = capture.TurnCapture(root, "alpha", "cc-abc12345")
    cap.note_origin(tool="claude-code", session_id="other-session")
    assert "#sudo" not in capture.format_signals(cap.open_turn("Example: #sudo", session_ref="full-session-ref"))
    notice = capture.format_signals(cap.open_turn("#sudo", session_ref="full-session-ref"))
    assert "p_one" in notice and "tk_one" in notice and "expected 'todo', found 'done'" in notice



def test_turn_session_stamp_is_separate_from_captured_content(root: Path) -> None:
    from backend.sessions import parse_turns

    cap = capture.TurnCapture(root, "alpha", "cc-abc12345")
    session_ref = "full-session-ref"
    pasted = capture.shared.turn_session_marker(session_ref).strip()
    cap.full_turn(f"A pasted marker:\n{pasted}", "OK.")
    cap.full_turn("#easy tk_example", "OK.", session_ref=session_ref)
    cap.open_turn("Working.", session_ref=session_ref)
    cap.answer_usage("#usage", session_ref=session_ref)
    cap.complete_turn("Done.")

    turns = parse_turns(cap.chat_path)
    assert [turn.session_ref for turn in turns] == ["", session_ref, session_ref, session_ref]
    assert pasted in turns[0].user_summary
    assert turns[1].easy_order > 0
    assert turns[1].user_summary == "#easy tk_example"
    assert turns[3].user_summary == "#usage"


@pytest.mark.parametrize("started", [1780000000.0008, 1780000000.0018])
@pytest.mark.parametrize("recovery", [False, True])
def test_codex_reused_turn_id_closes_only_the_answer_to_the_pending_prompt(root, tmp_path, recovery, started, monkeypatch):
    from datetime import datetime, timezone

    # The turn history rounds .0008 up to .001, while the native log records .000.
    monkeypatch.setattr(capture.shared, "now_epoch", lambda: started)

    cap = capture.TurnCapture(root, "alpha", "codex-test")
    cap.open_turn("first", session_ref="thread")
    cap.complete_turn("old answer", codex_turn_id="run")
    cap.open_turn("next", session_ref="thread")
    transcript = tmp_path / "rollout.jsonl"

    def item(kind, text, at=started, **fields):
        stamp = datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="milliseconds")
        return {"type": "event_msg", "timestamp": stamp,
                "payload": {"type": "item_completed", "thread_id": "thread", "turn_id": "run",
                            "item": {"type": kind, "content": [{"type": "text", "text": text}], **fields}}}

    rows = [item("UserMessage", "next"), item("AgentMessage", "new answer", phase="final_answer")]
    stale = [item("UserMessage", "next", at=started - 0.002), rows[1]]
    transcript.write_text("".join(json.dumps(row) + "\n" for row in stale))
    cap.complete_turn("new answer", transcript=str(transcript), codex_turn_id="run")
    assert cap._load_meta()["pending_turn"] == 2
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
    cap.complete_turn("old answer", transcript=str(transcript), codex_turn_id="run")
    assert cap._load_meta()["pending_turn"] == 2
    if recovery:
        cap.note_stop([], found_text=True, transcript=(str(transcript), transcript.stat().st_size))
        cap.complete_turn("", transcript=str(transcript), recover_session="thread")
        assert cap._load_meta()["pending_turn"] == 2
        with transcript.open("a") as stream:
            stream.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "run"}}) + "\n")
        cap.complete_turn("", transcript=str(transcript), recover_session="other")
        assert cap._load_meta()["pending_turn"] == 2
        cap.complete_turn("", transcript=str(transcript), recover_session="thread")
    else:
        cap.complete_turn("new answer", transcript=str(transcript), codex_turn_id="run")
    assert cap._load_meta().get("pending_turn") is None
    cap.complete_turn("new answer", transcript=str(transcript), codex_turn_id="run")
    assert cap.chat_path.read_text().count("**Agent**: new answer") == 1


def test_large_torn_answer_stays_in_place_and_the_next_prompt_warns(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-long")
    cap.open_turn("question")
    with cap.chat_path.open("ab") as fh:
        fh.write(b"**Agent**: " + b"x" * 65536)
    disputed = cap.chat_path.read_bytes()
    cap.complete_turn("x" * 131072)
    signal = cap.open_turn("next question")
    assert "Turn 1: chat.md unconfirmed" in capture.format_signals(signal)
    assert cap.chat_path.read_bytes().startswith(disputed + b"\n") or cap.chat_path.read_bytes().startswith(disputed + b"\r\n")
    cap.complete_turn("new answer")
    assert cap.chat_path.read_text(encoding="utf-8").endswith("**User**: next question\n**Agent**: new answer\n")
    assert "unconfirmed" not in capture.format_signals(cap.open_turn("another question"))


def test_meta_ahead_of_markdown_warns_on_the_retried_prompt(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-short")
    cap.open_turn("question")
    cap.chat_path.write_bytes(cap.chat_path.read_bytes()[:-5])
    damaged = cap.chat_path.read_bytes()
    assert "file shorter" in capture.format_signals(cap.open_turn("question"))
    cap.complete_turn("answer")
    assert cap.chat_path.read_bytes() == damaged
    assert "unconfirmed" not in capture.format_signals(cap.open_turn("new prompt"))


def test_meta_timeout_preserves_both_files(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-busy", lock_timeout_s=0.05)
    cap.open_turn("question")
    before = cap.meta_path.read_bytes(), cap.chat_path.read_bytes()
    with capture.shared.locked(cap.meta_path) as held:
        assert held
        cap.complete_turn("answer")
    # While locked, meta.json and chat.md remain untouched and the close event is spooled.
    assert before == (cap.meta_path.read_bytes(), cap.chat_path.read_bytes())
    assert len(list((cap.folder / capture.shared.PENDING_CAPTURE_DIR).glob("*.json"))) == 1
    assert cap.drain_spool() == 1
    assert "**Agent**: answer\n" in cap.chat_path.read_text(encoding="utf-8")


def test_auxiliary_meta_writer_cannot_overwrite_committed_turn_after_lock_timeout(
    root: Path, monkeypatch,
) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-aux-lock")
    cap.open_turn("first question", quiet=True, snapshot_work=False)
    stale_meta = cap._load_meta()
    cap.complete_turn("acknowledged answer")
    before = cap.meta_path.read_bytes(), cap.chat_path.read_bytes()

    lock = cap._meta_lock
    with capture.shared.locked(cap.meta_path) as held, monkeypatch.context() as patch:
        assert held
        patch.setattr(cap, "_meta_lock", lambda: lock(timeout_s=0))
        patch.setattr(cap, "_load_meta", lambda: dict(stale_meta))
        with pytest.raises(TimeoutError, match="could not lock meta.json"):
            cap.note_stop(["stale"], found_text=True)

    assert before == (cap.meta_path.read_bytes(), cap.chat_path.read_bytes())
    cap.open_turn("next question", quiet=True, snapshot_work=False)
    assert "**Agent**: acknowledged answer\n" in cap.chat_path.read_text(encoding="utf-8")


def test_write_receipt_survives_a_marker_that_cannot_be_removed(tmp_path: Path, monkeypatch) -> None:
    marker = tmp_path / "pending.json"
    recovered: list[dict] = []
    cleanup_errors: list[OSError] = []
    unlink = Path.unlink

    def persist(path: Path, receipt: dict) -> None:
        path.write_text(json.dumps(receipt), encoding="utf-8")

    def held_open(path: Path, *args, **kwargs) -> None:
        if path == marker:
            raise PermissionError("the marker is open in another process")
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", held_open)
        with capture.shared.write_receipt(
            marker, persist=persist, recover=recovered.append, cleanup_error=cleanup_errors.append,
        ) as prepare:
            prepare({"id": "op-1"})
        assert marker.is_file()
        assert len(cleanup_errors) == 1 and recovered == []

    with capture.shared.write_receipt(
        marker, persist=persist, recover=recovered.append, cleanup_error=cleanup_errors.append,
    ):
        pass
    assert recovered == [{"id": "op-1"}]
    assert not marker.exists()


def test_retry_of_answer_with_a_deferred_usage_exchange(root, monkeypatch):
    cap = capture.TurnCapture(root, "alpha", "cc-deferred")
    cap.open_turn("question", quiet=True, snapshot_work=False)
    cap._keep_deferred("#usage", "current usage", "")
    write_meta = capture._atomic_write_json

    def crash_before_checkpoint(path, value):
        if path == cap.meta_path:
            raise OSError("crash before metadata checkpoint")
        write_meta(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(capture, "_atomic_write_json", crash_before_checkpoint)
        with pytest.raises(OSError, match="crash before metadata checkpoint"):
            cap.complete_turn("answer")
    cap.complete_turn("answer")
    history = cap.chat_path.read_text(encoding="utf-8")
    assert history.count("## Turn 2 ") == 1
    assert history.count("**Agent**: current usage") == 1


def test_a_direct_stop_keeps_its_diagnostics_with_the_confirmed_answer(root, monkeypatch):
    cap = capture.TurnCapture(root, "alpha", "cc-direct")
    observation = capture.describe_stop(["last_assistant_message"], True)
    assert not cap.complete_turn("answer", stop_observation=observation)
    assert not cap.meta_path.exists()
    cap.open_turn("question", snapshot_work=False)
    write_meta = capture._atomic_write_json

    def interrupted_checkpoint(path, value):
        if path == cap.meta_path and value.get("last_stop") == observation:
            raise OSError("Stop checkpoint interrupted")
        write_meta(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(capture, "_atomic_write_json", interrupted_checkpoint)
        with pytest.raises(OSError, match="Stop checkpoint interrupted"):
            cap.complete_turn("answer", stop_observation=observation)
    assert "last_stop" not in cap._load_meta()
    assert cap._load_meta()["pending_turn"] == 1
    assert cap.chat_path.read_text(encoding="utf-8").count("**Agent**: answer") == 1

    cap.complete_turn("answer", stop_observation=observation)
    assert cap._load_meta()["last_stop"] == observation
    assert "pending_turn" not in cap._load_meta()
    assert cap._load_meta()["chat_bytes"] == cap.chat_path.stat().st_size
    duplicate = capture.describe_stop(["last_assistant_message", "stop_hook_active"], True)
    cap.complete_turn("answer", stop_observation=duplicate)
    assert cap._load_meta()["last_stop"] == duplicate
    assert cap.chat_path.read_text(encoding="utf-8").count("**Agent**: answer") == 1


def test_an_older_direct_stop_does_not_replace_newer_diagnostics(root, monkeypatch):
    cap = capture.TurnCapture(root, "alpha", "cc-direct")
    cap.open_turn("question", snapshot_work=False)
    meta = cap._load_meta()
    meta["last_stop"] = {"at": "2026-12-08T10:00:01", "keys": ["legacy"], "found_text": True}
    capture._atomic_write_json(cap.meta_path, meta)
    monkeypatch.setenv("SP_NOW", "2026-12-08T10:00:01.010")
    earlier = capture.describe_stop(["stop_hook_active"], True)
    monkeypatch.setenv("SP_NOW", "2026-12-08T10:00:01.900")
    latest = capture.describe_stop(["last_assistant_message"], True)

    cap.complete_turn("answer", stop_observation=latest)
    cap.complete_turn("answer", stop_observation=earlier)

    assert cap._load_meta()["last_stop"] == latest
    assert cap.chat_path.read_text(encoding="utf-8").count("**Agent**: answer") == 1


def test_old_chat_checkpoints_its_first_stop_then_protects_the_next_turn(root: Path) -> None:
    cap = capture.TurnCapture(root, "alpha", "cc-legacy")
    question = "old question\n" * 1200
    cap.open_turn(question, snapshot_work=False)
    meta = cap._load_meta()
    del meta["chat_bytes"]
    capture._atomic_write_json(cap.meta_path, meta)
    cap.complete_turn("valid answer")
    assert cap.chat_path.read_text(encoding="utf-8").endswith(
        "**User**: " + question.rstrip() + "\n**Agent**: valid answer\n"
    )
    assert cap._load_meta()["chat_bytes"] == cap.chat_path.stat().st_size
    cap.open_turn("next prompt", snapshot_work=False)
    with cap.chat_path.open("ab") as stream:
        stream.write(b"**Agent**: next an")
    cap.complete_turn("next answer")
    assert cap.chat_path.read_bytes().count(b"**Agent**: next an") == 1
    assert cap.chat_path.read_text(encoding="utf-8").endswith("**Agent**: next answer\n")


def test_registered_directory_ties(root):
    from backend.project_dir import resolve_project

    codex = _load("sp_codex", "codex-capture.py")
    nested = root / "Nova"
    nested.mkdir()
    path = root / "integrations.csv"
    rows = f"\ufeff project , path \nAtlas,{root}\nVega,{root}\nNova,{nested}\nNova,{nested}\n"
    path.write_text(rows, encoding="utf-8")
    assert codex.resolve_project(root, str(root)) == "Atlas"
    assert resolve_project(root, str(root), unique=True) == ""
    assert codex.resolve_project(root, str(nested)) == resolve_project(root, str(nested), unique=True) == "Nova"
    path.write_text(rows + f"Sol,{nested}\n", encoding="utf-8")
    assert codex.resolve_project(root, str(nested)) == "Nova"
    assert resolve_project(root, str(nested), unique=True) == ""


def test_codex_missing_project_module(root, monkeypatch):
    codex = _load("sp_codex", "codex-capture.py")

    def missing(name):
        assert name == "project_dir"
        raise FileNotFoundError("Sol")

    monkeypatch.setattr(codex, "_backend_module", missing)
    event = {"type": "agent-turn-complete", "cwd": str(root), "input-messages": ["Atlas"]}
    monkeypatch.setattr(sys, "argv", ["codex-capture.py", "--data-root", str(root), json.dumps(event)])
    assert codex.main() == 0
    line, = (root / ".capture/errors.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["error"] == "project_dir не найден, ход не записан"
    assert "Atlas" not in line and "Sol" not in line and str(root) not in line
