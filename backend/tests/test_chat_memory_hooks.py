"""Hook integration tests for chat memory micro-markup (#u/#m/#a), [SP Memory]
batched reminders across all 4 clients, operator copy-paste safety, feature-flag
isolation, contract part composition, and deterministic added-work measurement.

All test records are 100% synthetic (in tmp_path); the operator's data root is
never touched.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from backend import chatmarkup_core, chatstore, contract_parts, msgledger
from tests.conftest import lines_run

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "scripts" / "hooks"


def _load_capture():
    spec = importlib.util.spec_from_file_location("sp_capture_mem_test", _HOOKS / "capture.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sp_capture_mem_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_settings(data_root: Path, memory_cfg: dict[str, Any]) -> None:
    (data_root / "settings.json").write_text(
        json.dumps({"memory": memory_cfg}),
        encoding="utf-8",
    )


def _home_env(home: Path) -> dict[str, str]:
    resolved = str(home.resolve())
    return {**os.environ, "HOME": resolved, "USERPROFILE": resolved}


def _run_hook(
    script_name: str,
    args: list[str],
    stdin_text: str = "",
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = {**(env if env is not None else os.environ), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(_HOOKS / script_name), *args],
        input=stdin_text,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
        env=merged_env,
    )


# ---------------------------------------------------------------------------
# 1. memory.enabled == False (default): zero writes, zero behaviour change
# ---------------------------------------------------------------------------


def test_disabled_by_default_writes_nothing_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    cap = capture.TurnCapture(root, "DEMO", "cc-disabled01")

    for i in range(1, 10):
        sig = cap.open_turn(f"Synthetic operator turn {i} discussing parser details.", deliver=True)
        assert sig.get("memory_reminder") is None
        assert "[SP Memory]" not in capture.format_signals(sig, "claude-code")
        reply = (
            f"#u(3; 1)\n\n"
            f"Synthetic agent reply {i} with concrete details.\n\n"
            f"#a(2; 1)"
            if i % 2 == 1
            else f"Synthetic plain reply {i} without markup."
        )
        cap.complete_turn(reply, close_if_missing=True)

    chat_dir = chatstore.folder(root, "DEMO", "cc-disabled01")
    assert not (chat_dir / "memory").exists()

    # Delivering inter-agent messages with memory.enabled == False must NOT save
    # pending_incoming_msg_ids or perform a second meta.json write after claim_for_hook.
    msg = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="cc-disabled01",
        text="Synthetic coordinator note while memory is disabled.",
    )
    meta_writes = 0
    real_write = capture._atomic_write_json

    def count_meta_writes(path: Path, data: Any) -> None:
        nonlocal meta_writes
        if Path(path) == cap.meta_path:
            meta_writes += 1
        real_write(path, data)

    monkeypatch.setattr(capture, "_atomic_write_json", count_meta_writes)
    sig_msg = cap.open_turn("Turn receiving message while memory disabled.", deliver=True)
    assert [m["id"] for m in sig_msg["messages"]] == [msg["id"]]
    assert meta_writes == 1
    meta_on_disk = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    assert "pending_incoming_msg_ids" not in meta_on_disk
    assert "inflight_incoming_msg_ids" not in meta_on_disk
    cap.complete_turn(f"#m({msg['id']}; 4)\n\nReply.\n\n#a(3; 1)", close_if_missing=True)
    assert not (chat_dir / "memory").exists()

    # Explicitly setting memory.enabled = False behaves identically (including Antigravity PreInvocation).
    _write_settings(root, {"enabled": False, "grace_turns": 1, "unmarked_turns_limit": 1})
    sig_explicit = cap.open_turn("Another synthetic turn after explicit disable.", deliver=True)
    assert sig_explicit.get("memory_reminder") is None
    assert "[SP Memory]" not in capture.format_signals(sig_explicit, "claude-code")
    cap.complete_turn("#u(4)\n\nReply.\n\n#a(3; 1)", close_if_missing=True)
    assert not (chat_dir / "memory").exists()

    ag_conv = "99887766-1111-2222-3333-444444444444"
    ag_home = tmp_path / "agy-disabled"
    ag_logs = ag_home / ".gemini" / "antigravity-cli" / "brain" / ag_conv / ".system_generated" / "logs"
    ag_logs.mkdir(parents=True)
    ag_tr = ag_logs / "transcript.jsonl"
    msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="ag-99887766",
        text="Antigravity waiting message while memory disabled.",
    )
    _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": ag_conv,
            "transcriptPath": str(ag_tr),
            "lastUserInput": "Check Antigravity disabled path.",
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
        }),
        env=_home_env(ag_home),
    )
    ag_dir = chatstore.folder(root, "DEMO", "ag-99887766")
    ag_meta = json.loads((ag_dir / "meta.json").read_text(encoding="utf-8"))
    assert "inflight_incoming_msg_ids" not in ag_meta
    assert not (ag_dir / "memory").exists()


# ---------------------------------------------------------------------------
# 2. Real-caller tests for all 4 clients (Claude Code, Codex, Antigravity, OpenCode)
# ---------------------------------------------------------------------------


def test_real_caller_claude_code_markup_and_reminder(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {
        "enabled": True,
        "grace_turns": 2,
        "unmarked_turns_limit": 2,
        "unfragmented_turns_limit": 3,
        "reminder_cooldown_turns": 10,
    })
    sid = "11111111-2222-3333-4444-555555555555"
    cwd = str(tmp_path)

    # Turn 1: agent emits #u, #a, and a fenced code block containing fake #u(4) that must be ignored.
    _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
        json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "session_id": sid,
            "prompt": "Проверяем разметку координат и игнор code blocks.",
            "cwd": cwd,
        }),
    )
    reply_1 = (
        "#u(4; 1,18)\n\n"
        "Первый абзац ответа агента.\n\n"
        "```text\n"
        "#u(0)\n"
        "#a(4; 1)\n"
        "```\n\n"
        "#a(3; 1)"
    )
    _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
        json.dumps({
            "hook_event_name": "Stop",
            "session_id": sid,
            "last_assistant_message": reply_1,
            "cwd": cwd,
        }),
    )

    chat_dir = chatstore.folder(root, "DEMO", "cc-11111111")
    markup_file = chat_dir / "memory" / "markup.json"
    assert markup_file.is_file()
    doc = json.loads(markup_file.read_text(encoding="utf-8"))
    t1 = doc["by_turn"]["1"]
    assert t1["u"]["reviewed_empty"] is False
    assert t1["u"]["entries"][0]["weight"] == 4
    # Word snapping expands 1..18 into whole words in Cyrillic.
    u_start, u_end = t1["u"]["entries"][0]["ranges"][0]
    assert "Проверяем разметку" in "Проверяем разметку координат и игнор code blocks."[u_start:u_end]
    # Only the outer #a(3; 1) was parsed; the fenced #a(4; 1) was ignored.
    assert [e["weight"] for e in t1["a"]["entries"]] == [3]

    # Turns 2 and 3: unmarked replies never wake via Stop, and trigger [SP Memory] on Turn 4.
    for n in (2, 3):
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({
                "hook_event_name": "UserPromptSubmit",
                "session_id": sid,
                "prompt": f"Обычный ход {n}.",
                "cwd": cwd,
            }),
        )
        stop_res = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({
                "hook_event_name": "Stop",
                "session_id": sid,
                "last_assistant_message": f"Ответ без разметки {n}.",
                "cwd": cwd,
            }),
        )
        assert "[SP Memory]" not in stop_res.stdout
        assert "block" not in stop_res.stdout

    res_4 = _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
        json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "session_id": sid,
            "prompt": "Четвёртый ход.",
            "cwd": cwd,
        }),
    )
    assert "[SP Memory]" in res_4.stdout
    assert "chat_mark" in res_4.stdout


def test_real_caller_codex_via_claude_code_capture(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {
        "enabled": True,
        "grace_turns": 2,
        "unmarked_turns_limit": 2,
        "unfragmented_turns_limit": 3,
        "reminder_cooldown_turns": 10,
    })
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    cwd = str(tmp_path)

    # Turn 1 with markup.
    _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
        json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "session_id": sid,
            "prompt": "Сверяю Codex хук с разметкой.",
            "cwd": cwd,
        }),
    )
    _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
        json.dumps({
            "hook_event_name": "Stop",
            "session_id": sid,
            "turn_id": "turn_1",
            "last_assistant_message": "#u(<4)\n\nОтвет Codex.\n\n#a(3; 1)",
            "cwd": cwd,
        }),
    )

    chat_dir = chatstore.folder(root, "DEMO", "codex-eeeeeeee")
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert doc["by_turn"]["1"]["u"]["entries"][0]["link"] == "<"
    assert doc["by_turn"]["1"]["u"]["entries"][0]["weight"] == 4

    # Turns 2 and 3 unmarked → Stop never wakes, Turn 4 receives JSON additionalContext carrying [SP Memory].
    for n in (2, 3):
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
            json.dumps({
                "hook_event_name": "UserPromptSubmit",
                "session_id": sid,
                "prompt": f"Ход Codex {n}.",
                "cwd": cwd,
            }),
        )
        stop_res = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
            json.dumps({
                "hook_event_name": "Stop",
                "session_id": sid,
                "turn_id": f"turn_{n}",
                "last_assistant_message": f"Ответ Codex {n} без тегов.",
                "cwd": cwd,
            }),
        )
        assert "[SP Memory]" not in stop_res.stdout
        assert "block" not in stop_res.stdout

    res_4 = _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
        json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "session_id": sid,
            "prompt": "Четвёртый ход Codex.",
            "cwd": cwd,
        }),
    )
    payload = json.loads(res_4.stdout)
    assert payload["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "[SP Memory]" in payload["hookSpecificOutput"]["additionalContext"]


def test_real_caller_antigravity_capture_markup_and_reminder(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {
        "enabled": True,
        "grace_turns": 2,
        "unmarked_turns_limit": 2,
        "unfragmented_turns_limit": 3,
        "reminder_cooldown_turns": 10,
    })
    conv_id = "12345678-1111-2222-3333-444444444444"
    agy_home = tmp_path / "agy-home"
    brain_dir = agy_home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs"
    brain_dir.mkdir(parents=True)
    transcript = brain_dir / "transcript.jsonl"
    cwd = str(tmp_path)
    agy_env = _home_env(agy_home)

    def append_rows(rows: list[dict[str, Any]]) -> None:
        with transcript.open("a", encoding="utf-8", newline="\n") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    # Turn 1 with #u and #a.
    append_rows([
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nТест Antigravity разметки.\n</USER_REQUEST>", "created_at": "2026-12-17T10:00:00Z"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "#u(3)\n\nОтвет Antigravity.\n\n#a(2; 1)", "created_at": "2026-12-17T10:00:05Z"},
    ])
    _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "Stop",
            "conversationId": conv_id,
            "transcriptPath": str(transcript),
            "cwd": cwd,
            "workspacePaths": [cwd],
        }),
        env=agy_env,
    )

    chat_dir = chatstore.folder(root, "DEMO", "ag-12345678")
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert doc["by_turn"]["1"]["u"]["entries"][0]["weight"] == 3
    assert doc["by_turn"]["1"]["a"]["entries"][0]["weight"] == 2

    # Turns 2 and 3 unmarked → Stop never wakes sleeping agent.
    append_rows([
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Второй ход.", "created_at": "2026-12-17T10:01:00Z"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "Ответ 2 без тегов.", "created_at": "2026-12-17T10:01:05Z"},
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Третий ход.", "created_at": "2026-12-17T10:02:00Z"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "Ответ 3 без тегов.", "created_at": "2026-12-17T10:02:05Z"},
    ])
    stop_res = _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "Stop",
            "conversationId": conv_id,
            "transcriptPath": str(transcript),
            "cwd": cwd,
            "workspacePaths": [cwd],
        }),
        env=agy_env,
    )
    assert json.loads(stop_res.stdout) == {}

    # PreInvocation for Turn 4 injects [SP Memory], while duplicate BeforeAgent does not repeat it.
    pre_event = {
        "hookEventName": "PreInvocation",
        "invocationNum": 0,
        "conversationId": conv_id,
        "transcriptPath": str(transcript),
        "lastUserInput": "Четвёртый ход Antigravity.",
        "cwd": cwd,
        "workspacePaths": [cwd],
    }
    res_pre = _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps(pre_event),
        env=agy_env,
    )
    pre_out = json.loads(res_pre.stdout)
    sys_msg = pre_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[SP Memory]" in sys_msg

    dup_event = {**pre_event, "hookEventName": "BeforeAgent", "prompt": "Четвёртый ход Antigravity."}
    res_dup = _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps(dup_event),
        env=agy_env,
    )
    dup_out = json.loads(res_dup.stdout)
    assert "[SP Memory]" not in json.dumps(dup_out, ensure_ascii=False)


def test_real_caller_opencode_capture_cli_markup_and_reminder(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {
        "enabled": True,
        "grace_turns": 2,
        "unmarked_turns_limit": 2,
        "unfragmented_turns_limit": 3,
        "reminder_cooldown_turns": 10,
    })
    agent = "oc-abcd1234"
    sid = "ses_opencode_1"
    cwd = str(tmp_path)

    # Turn 1 via capture-cli.py exactly as slightly-parallel-opencode.js calls it.
    _run_hook(
        "capture-cli.py",
        [
            "--phase", "open", "--project", "DEMO", "--data-root", str(root),
            "--agent", agent, "--tool", "opencode", "--session", sid, "--cwd", cwd, "--json-stdin",
        ],
        json.dumps({"text": "Проверяем OpenCode open и complete."}),
    )
    _run_hook(
        "capture-cli.py",
        [
            "--phase", "complete", "--project", "DEMO", "--data-root", str(root),
            "--agent", agent, "--tool", "opencode", "--session", sid, "--cwd", cwd,
            "--close-if-missing", "--json-stdin",
        ],
        json.dumps({"text": "#u(3)\n\nОтвет OpenCode.\n\n#a(2; 1)"}),
    )

    chat_dir = chatstore.folder(root, "DEMO", agent)
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert doc["by_turn"]["1"]["u"]["entries"][0]["weight"] == 3
    assert doc["by_turn"]["1"]["a"]["entries"][0]["weight"] == 2

    # Turns 2 and 3 unmarked → Turn 4 prints [SP Memory].
    for n in (2, 3):
        _run_hook(
            "capture-cli.py",
            [
                "--phase", "open", "--project", "DEMO", "--data-root", str(root),
                "--agent", agent, "--tool", "opencode", "--session", sid, "--cwd", cwd, "--json-stdin",
            ],
            json.dumps({"text": f"OpenCode ход {n}."}),
        )
        _run_hook(
            "capture-cli.py",
            [
                "--phase", "complete", "--project", "DEMO", "--data-root", str(root),
                "--agent", agent, "--tool", "opencode", "--session", sid, "--cwd", cwd,
                "--close-if-missing", "--json-stdin",
            ],
            json.dumps({"text": f"Ответ OpenCode {n} без разметки."}),
        )

    res_4 = _run_hook(
        "capture-cli.py",
        [
            "--phase", "open", "--project", "DEMO", "--data-root", str(root),
            "--agent", agent, "--tool", "opencode", "--session", sid, "--cwd", cwd, "--json-stdin",
        ],
        json.dumps({"text": "Четвёртый ход OpenCode."}),
    )
    assert "[SP Memory]" in res_4.stdout


# ---------------------------------------------------------------------------
# 3. Operator pasting agent reply containing #u/#m/#a triggers NOTHING
# ---------------------------------------------------------------------------


def test_operator_pasting_markup_lines_triggers_no_command_hint_or_write(tmp_path: Path) -> None:
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {"enabled": True, "grace_turns": 10})

    pasted_prompt = (
        "Посмотри вот эту цитату предыдущего ответа агента:\n"
        "#u(4; 1,50)\n"
        "#u(<4)\n"
        "#u(0)\n"
        "###u(4)\n"
        "#m(msg_deadbeef; 3; 1,80)\n"
        "#m(2; 1)\n"
        "Сделали правку парсера без изменения формата.\n"
        "#a(3; 1; 2)\n"
        "#a(>3; 2)\n"
        "Что думаешь об этом куске?"
    )

    # 3a. Direct TurnCapture + format_signals (after identity is already told).
    cap = capture.TurnCapture(root, "DEMO", "cc-paste001")
    cap.open_turn("Начинаем разговор.", deliver=True)
    cap.complete_turn("Ок, слушаю.", close_if_missing=True)

    sig = cap.open_turn(pasted_prompt, deliver=True)
    assert sig["commands"] == []
    assert sig["kept"] == []
    assert sig["evidence_for"] is None
    assert sig["decision_hint"] is None
    assert sig["usage_answer"] is None
    assert sig["think"] is None
    assert sig["easy"] is None
    assert sig["ping_commands"] == []
    assert sig["memory_reminder"] is None
    assert capture.format_signals(sig, "claude-code") == ""
    assert capture.usage_only(pasted_prompt) == []

    # Plain agent reply without its own #u/#m/#a must NOT write memory/markup.json from operator's paste.
    cap.complete_turn("Посмотрел цитату, выглядит корректно.", close_if_missing=True)
    assert not (chatstore.folder(root, "DEMO", "cc-paste001") / "memory").exists()

    # 3b. Real-caller check on Codex + OpenCode + Antigravity: no command notice and no markup written.
    cwd = str(tmp_path)
    # Codex
    cx_sid = "99999999-8888-7777-6666-555555555555"
    _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
        json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": cx_sid, "prompt": "Старт.", "cwd": cwd}),
    )
    _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
        json.dumps({"hook_event_name": "Stop", "session_id": cx_sid, "turn_id": "cx1", "last_assistant_message": "Ок.", "cwd": cwd}),
    )
    cx_res = _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
        json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": cx_sid, "prompt": pasted_prompt, "cwd": cwd}),
    )
    # In a real Codex managed daemon, claude-code-capture.py may emit a tab-mark
    # {"systemMessage": "SP · sp:…"} without additionalContext; zero command/tag/memory
    # notices may ever appear.
    cx_out = cx_res.stdout.strip()
    if cx_out:
        cx_payload = json.loads(cx_out)
        assert "hookSpecificOutput" not in cx_payload
        assert set(cx_payload.keys()) == {"systemMessage"}
        assert str(cx_payload["systemMessage"]).startswith("SP · ")
    assert "#u" not in cx_out and "#m" not in cx_out and "#a" not in cx_out
    assert "[SP Memory]" not in cx_out
    _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
        json.dumps({"hook_event_name": "Stop", "session_id": cx_sid, "turn_id": "cx2", "last_assistant_message": "Понял.", "cwd": cwd}),
    )
    assert not (chatstore.folder(root, "DEMO", "codex-55555555") / "memory").exists()

    # OpenCode
    oc_res = _run_hook(
        "capture-cli.py",
        [
            "--phase", "open", "--project", "DEMO", "--data-root", str(root),
            "--agent", "oc-paste002", "--tool", "opencode", "--session", "ses_p2", "--cwd", cwd, "--json-stdin",
        ],
        json.dumps({"text": pasted_prompt}),
    )
    # Only the first-turn identity notice may appear — zero command/tag/memory notices.
    assert "#u" not in oc_res.stdout and "#m" not in oc_res.stdout and "#a" not in oc_res.stdout
    assert "[SP Memory]" not in oc_res.stdout
    _run_hook(
        "capture-cli.py",
        [
            "--phase", "complete", "--project", "DEMO", "--data-root", str(root),
            "--agent", "oc-paste002", "--tool", "opencode", "--session", "ses_p2", "--cwd", cwd,
            "--close-if-missing", "--json-stdin",
        ],
        json.dumps({"text": "Принял к сведению."}),
    )
    assert not (chatstore.folder(root, "DEMO", "oc-paste002") / "memory").exists()

    # Antigravity (with valid HOME so PreInvocation + Stop genuinely execute)
    ag_conv = "87654321-1111-2222-3333-444444444444"
    ag_home = tmp_path / "agy-paste"
    ag_logs = ag_home / ".gemini" / "antigravity-cli" / "brain" / ag_conv / ".system_generated" / "logs"
    ag_logs.mkdir(parents=True)
    ag_tr = ag_logs / "transcript.jsonl"
    ag_env = _home_env(ag_home)
    ag_res = _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": ag_conv,
            "transcriptPath": str(ag_tr),
            "lastUserInput": pasted_prompt,
            "cwd": cwd,
            "workspacePaths": [cwd],
        }),
        env=ag_env,
    )
    assert "#u" not in ag_res.stdout and "#m" not in ag_res.stdout and "#a" not in ag_res.stdout
    assert "[SP Memory]" not in ag_res.stdout
    with ag_tr.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": pasted_prompt, "created_at": "2026-12-17T10:10:00Z"}, ensure_ascii=False) + "\n")
        fh.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "Принял цитату, разметки нет.", "created_at": "2026-12-17T10:10:05Z"}, ensure_ascii=False) + "\n")
    _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "Stop",
            "conversationId": ag_conv,
            "transcriptPath": str(ag_tr),
            "cwd": cwd,
            "workspacePaths": [cwd],
        }),
        env=ag_env,
    )
    assert (chatstore.folder(root, "DEMO", "ag-87654321") / "chat.md").is_file()
    assert not (chatstore.folder(root, "DEMO", "ag-87654321") / "memory").exists()


# ---------------------------------------------------------------------------
# 4. #m(...) resolution, helper/ping silence, cooldown, and % corridor warnings
# ---------------------------------------------------------------------------


def test_inter_agent_message_markup_and_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {
        "enabled": True,
        "grace_turns": 1,
        "unmarked_turns_limit": 1,
        "reminder_cooldown_turns": 5,
        "markup_window_turns": 3,
        "markup_min_chars": 100,
        "agent_pct_min": 10,
        "agent_pct_max": 40,
    })

    # Add a real synthetic inter-agent message in msgledger.
    msg = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="cc-worker01",
        text="Сохраняй обратную совместимость формата и не меняй существующие маршруты.",
    )
    mid = msg["id"]

    cap = capture.TurnCapture(root, "DEMO", "cc-worker01")
    sig = cap.open_turn("Проверь входящее сообщение координатора.", deliver=True)
    assert any(m["id"] == mid for m in sig["messages"])
    cap.complete_turn(
        f"#m({mid}; 4; 1,40)\n\n"
        f"{'А' * 120}\n\n"
        f"{'Б' * 120}\n\n"
        f"#a(3; 1; 2)",
        close_if_missing=True,
    )

    chat_dir = chatstore.folder(root, "DEMO", "cc-worker01")
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    m_list = doc["by_turn"]["1"]["m"]
    assert len(m_list) == 1
    assert m_list[0]["msg_id"] == mid
    assert m_list[0]["highlighted_chars"] > 0
    s0, e0 = m_list[0]["entries"][0]["ranges"][0]
    assert "обратную совместимость" in msg["text"][s0:e0]

    # Over-highlight 2 more long replies (>40% window of 3) → ratio warning appears once, then respects cooldown.
    for n in (2, 3):
        cap.open_turn(f"Ход {n}.", deliver=True)
        cap.complete_turn(f"#u(0)\n\n{'В' * 150}\n\n{'Г' * 150}\n\n#a(3; 1; 2)", close_if_missing=True)

    sig_4 = cap.open_turn("Ход 4 после перебора процента.", deliver=True)
    assert sig_4["memory_reminder"] is not None
    assert "#a" in sig_4["memory_reminder"]
    cap.complete_turn("#u(0)\n\nКоротко.\n\n#a(0)", close_if_missing=True)

    # Cooldown prevents repeating on Turn 5.
    sig_5 = cap.open_turn("Ход 5 в пределах cooldown.", deliver=True)
    assert sig_5["memory_reminder"] is None

    # Helper chats NEVER receive [SP Memory] and NEVER write markup.json.
    helper_cap = capture.TurnCapture(root, "DEMO", "cc-helper01")
    helper_cap.note_origin("claude-code", "helper-sess", str(tmp_path), helper_kind="subagent", helper_of="cc-worker01")
    for n in (1, 2, 3):
        hsig = helper_cap.open_turn(f"Helper step {n}.", deliver=True)
        assert hsig.get("memory_reminder") is None
        helper_cap.complete_turn("#u(3)\n\nHelper reply.\n\n#a(2; 1)", close_if_missing=True)
    assert not (chatstore.folder(root, "DEMO", "cc-helper01") / "memory").exists()

    # Keep-alive pings and quiet turns NEVER receive [SP Memory] and NEVER write markup.json.
    ping_cap = capture.TurnCapture(root, "DEMO", "cc-ping01")
    for n in (1, 2):
        ping_cap.open_turn(f"Ordinary turn {n}.", deliver=True)
        ping_cap.complete_turn(f"Plain reply {n}.", close_if_missing=True)
    pane = "t0000cafe"
    nonce = "e" * 32
    ping_meta = json.loads(ping_cap.meta_path.read_text(encoding="utf-8"))
    ping_meta["terminal"] = pane
    ping_cap.meta_path.write_text(json.dumps(ping_meta), encoding="utf-8")
    ping_state = root / ".ping" / "cc-ping01.json"
    ping_state.parent.mkdir(parents=True, exist_ok=True)
    now = capture.shared.now_epoch()
    ping_state.write_text(
        json.dumps({"enabled": True, "nonce": nonce, "terminal": pane, "sent_at": now - 1, "expires_at": now + 60}),
        encoding="utf-8",
    )
    monkeypatch.setenv("SP_TERMINAL", pane)
    ping_sig = ping_cap.open_turn(f"[SP ping] {nonce} Reply with one word.", deliver=True)
    assert ping_sig.get("ping") is True
    assert ping_sig.get("memory_reminder") is None
    assert ping_cap.complete_turn("#u(4)\n\nPing reply.\n\n#a(3; 1)", close_if_missing=True) is True
    quiet_sig = ping_cap.open_turn("#usage", quiet=True, deliver=True)
    assert quiet_sig.get("memory_reminder") is None
    ping_cap.complete_turn("#u(4)\n\nUsage answer.\n\n#a(3; 1)", close_if_missing=True)
    ping_mem = chatstore.folder(root, "DEMO", "cc-ping01") / "memory"
    assert not (ping_mem / "markup.json").exists()


def test_meta_write_failure_after_claim_never_drops_waiting_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {"enabled": True, "grace_turns": 10})

    cap = capture.TurnCapture(root, "DEMO", "cc-claimsafe")
    cap.open_turn("Warmup.", deliver=True)
    cap.complete_turn("Ready.", close_if_missing=True)

    msg = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="cc-claimsafe",
        text="Critical delivery must survive a post-claim memory write failure.",
    )
    meta_writes = 0
    real_meta_write = capture._atomic_write_json

    def count_meta_writes(path: Path, data: Any) -> None:
        nonlocal meta_writes
        if Path(path) == cap.meta_path:
            meta_writes += 1
        real_meta_write(path, data)

    def fail_memory_write(path: Path, data: Any) -> None:
        raise OSError("simulated disk full writing memory/turn_incoming.json")

    monkeypatch.setattr(capture, "_atomic_write_json", count_meta_writes)
    monkeypatch.setattr(capture.chatmarkup, "atomic_write_json", fail_memory_write)
    sig = cap.open_turn("Turn receiving claimed message.", deliver=True)
    assert [m["id"] for m in sig["messages"]] == [msg["id"]]
    # Even when memory.enabled is True, meta.json is written once and never carries memory incoming ids.
    assert meta_writes == 1
    meta_on_disk = json.loads(cap.meta_path.read_text(encoding="utf-8"))
    assert "pending_incoming_msg_ids" not in meta_on_disk
    assert "inflight_incoming_msg_ids" not in meta_on_disk


def test_m_markup_strictly_scoped_to_current_turn_across_clients(tmp_path: Path) -> None:
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {"enabled": True, "grace_turns": 20})

    # 4a. TurnCapture: no historical fallback, fenced #m(old_id) ignored, explicit id picks exact message.
    old_msg = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="cc-mscope1",
        text="Старое сообщение первого хода не должно подтягиваться позже.",
    )
    cap = capture.TurnCapture(root, "DEMO", "cc-mscope1")
    cap.open_turn("Ход 1 с входящим.", deliver=True)
    cap.complete_turn(f"#m({old_msg['id']}; 3; 1,25)\n\nПринял.", close_if_missing=True)

    # Turn 2 has NO incoming inter-agent messages: both shorthand #m(3) and #m(old_id; 4) must NOT bind to old_msg.
    cap.open_turn("Ход 2 без входящих сообщений.", deliver=True)
    cap.complete_turn(
        f"#m(3; 1,20)\n#m({old_msg['id']}; 4; 1,20)\n\nОтвет без входящих.\n\n#a(2; 1)",
        close_if_missing=True,
    )
    chat_dir = chatstore.folder(root, "DEMO", "cc-mscope1")
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert "m" not in doc["by_turn"]["2"]

    # Turn 3 has ONE incoming message cur_msg; fenced #m(old_msg; 4) must NOT affect resolution.
    cur_msg = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="cc-mscope1",
        text="Актуальное сообщение третьего хода с ключевым инвариантом.",
    )
    cap.open_turn("Ход 3 с одним входящим.", deliver=True)
    cap.complete_turn(
        f"#m(3; 1,35)\n\n"
        f"Пример в коде:\n"
        f"```text\n"
        f"#m({old_msg['id']}; 4; 1,20)\n"
        f"```\n\n"
        f"Готово.",
        close_if_missing=True,
    )
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    t3_m = doc["by_turn"]["3"]["m"]
    assert [entry["msg_id"] for entry in t3_m] == [cur_msg["id"]]
    s0, e0 = t3_m[0]["entries"][0]["ranges"][0]
    assert "Актуальное сообщение" in cur_msg["text"][s0:e0]

    # Turn 4 has TWO incoming messages: explicit id selects the second message cleanly.
    msg_a = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="cc-mscope1",
        text="Первое входящее четвертого хода про тесты.",
    )
    msg_b = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-critic1",
        to_agent="cc-mscope1",
        text="Второе входящее четвертого хода про блокировку.",
    )
    cap.open_turn("Ход 4 с двумя входящими.", deliver=True)
    cap.complete_turn(f"#m({msg_b['id']}; 4; 1,30)\n\nУчёл второе сообщение.", close_if_missing=True)
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    t4_m = doc["by_turn"]["4"]["m"]
    assert [entry["msg_id"] for entry in t4_m] == [msg_b["id"]]
    assert msg_a["id"] != msg_b["id"]

    # Turn 5 arrives via terminal wake marker (message_in channel, deliver=False): #m(4) resolves it cleanly.
    wake_msg = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="cc-mscope1",
        text="Терминальное входящее сообщение пятого хода.",
    )
    cap.open_turn(msgledger.wake_text(wake_msg), deliver=False)
    cap.complete_turn("#m(4; 1,30)\n\nПринял терминальное сообщение.", close_if_missing=True)
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert [entry["msg_id"] for entry in doc["by_turn"]["5"]["m"]] == [wake_msg["id"]]

    # Turn 6 has TWO incoming messages and ambiguous #m(3) without msg_id: must NOT guess source.
    msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="cc-mscope1",
        text="Первое из двух входящих шестого хода.",
    )
    msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-critic1",
        to_agent="cc-mscope1",
        text="Второе из двух входящих шестого хода.",
    )
    cap.open_turn("Ход 6 с двумя входящими и неоднозначным #m.", deliver=True)
    cap.complete_turn("#m(3; 1,25)\n\nОтвет на два сообщения.\n\n#a(2; 1)", close_if_missing=True)
    doc = json.loads((chat_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert "m" not in doc["by_turn"]["6"]

    # Corrupt markup.json must NOT be silently overwritten with {} on the next turn (capture stays alive).
    corrupt_cap = capture.TurnCapture(root, "DEMO", "cc-corrupt1")
    corrupt_cap.open_turn("Ход 1.", deliver=True)
    corrupt_cap.complete_turn("#u(3)\n\nОтвет 1.", close_if_missing=True)
    corrupt_path = chatstore.folder(root, "DEMO", "cc-corrupt1") / "memory" / "markup.json"
    corrupt_path.write_text("{broken json", encoding="utf-8")
    corrupt_cap.open_turn("Ход 2 при битом markup.json.", deliver=True)
    corrupt_cap.complete_turn("#u(4)\n\nОтвет 2.", close_if_missing=True)
    assert corrupt_path.read_text(encoding="utf-8") == "{broken json"

    # 4b. Antigravity real caller: PreInvocation claims message and Stop resolves #m strictly on that turn.
    ag_conv = "22334455-1111-2222-3333-444444444444"
    ag_home = tmp_path / "agy-mscope"
    ag_logs = ag_home / ".gemini" / "antigravity-cli" / "brain" / ag_conv / ".system_generated" / "logs"
    ag_logs.mkdir(parents=True)
    ag_tr = ag_logs / "transcript.jsonl"
    ag_env = _home_env(ag_home)
    cwd = str(tmp_path)

    ag_msg = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent="ag-22334455",
        text="Уточнение для Antigravity: используй параметр chat вместо agent_id.",
    )
    _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": ag_conv,
            "transcriptPath": str(ag_tr),
            "lastUserInput": "Применяю правку.",
            "cwd": cwd,
            "workspacePaths": [cwd],
        }),
        env=ag_env,
    )
    with ag_tr.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Применяю правку.", "created_at": "2026-12-17T10:20:00Z"}, ensure_ascii=False) + "\n")
        fh.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "#m(4; 1,45)\n\nОбновил контракт.", "created_at": "2026-12-17T10:20:05Z"}, ensure_ascii=False) + "\n")
    _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "Stop",
            "conversationId": ag_conv,
            "transcriptPath": str(ag_tr),
            "cwd": cwd,
            "workspacePaths": [cwd],
        }),
        env=ag_env,
    )
    ag_dir = chatstore.folder(root, "DEMO", "ag-22334455")
    ag_doc = json.loads((ag_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert [e["msg_id"] for e in ag_doc["by_turn"]["1"]["m"]] == [ag_msg["id"]]

    # Antigravity Turn 2 with NO incoming message: #m(3) must NOT bind to ag_msg from Turn 1.
    with ag_tr.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Следующий ход без сообщений.", "created_at": "2026-12-17T10:21:00Z"}, ensure_ascii=False) + "\n")
        fh.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "#m(3)\n\nОбычный ответ.\n\n#a(2; 1)", "created_at": "2026-12-17T10:21:05Z"}, ensure_ascii=False) + "\n")
    _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "Stop",
            "conversationId": ag_conv,
            "transcriptPath": str(ag_tr),
            "cwd": cwd,
            "workspacePaths": [cwd],
        }),
        env=ag_env,
    )
    ag_doc = json.loads((ag_dir / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert "m" not in ag_doc["by_turn"]["2"]

    # 4c. OpenCode real caller: #m binds only on the turn that received the message.
    oc_agent = "oc-mscope02"
    oc_msg = msgledger.add(
        root,
        project="DEMO",
        from_agent="ag-coord001",
        to_agent=oc_agent,
        text="Входящее сообщение для OpenCode хода 1.",
    )
    _run_hook(
        "capture-cli.py",
        [
            "--phase", "open", "--project", "DEMO", "--data-root", str(root),
            "--agent", oc_agent, "--tool", "opencode", "--session", "ses_m1", "--cwd", cwd, "--json-stdin",
        ],
        json.dumps({"text": "Ход 1 OpenCode."}),
    )
    _run_hook(
        "capture-cli.py",
        [
            "--phase", "complete", "--project", "DEMO", "--data-root", str(root),
            "--agent", oc_agent, "--tool", "opencode", "--session", "ses_m1", "--cwd", cwd,
            "--close-if-missing", "--json-stdin",
        ],
        json.dumps({"text": "#m(3; 1,30)\n\nОтвет OpenCode 1."}),
    )
    _run_hook(
        "capture-cli.py",
        [
            "--phase", "open", "--project", "DEMO", "--data-root", str(root),
            "--agent", oc_agent, "--tool", "opencode", "--session", "ses_m1", "--cwd", cwd, "--json-stdin",
        ],
        json.dumps({"text": "Ход 2 OpenCode без входящих."}),
    )
    _run_hook(
        "capture-cli.py",
        [
            "--phase", "complete", "--project", "DEMO", "--data-root", str(root),
            "--agent", oc_agent, "--tool", "opencode", "--session", "ses_m1", "--cwd", cwd,
            "--close-if-missing", "--json-stdin",
        ],
        json.dumps({"text": "#m(3)\n\nОтвет OpenCode 2.\n\n#a(2; 1)"}),
    )
    oc_doc = json.loads((chatstore.folder(root, "DEMO", oc_agent) / "memory" / "markup.json").read_text(encoding="utf-8"))
    assert [e["msg_id"] for e in oc_doc["by_turn"]["1"]["m"]] == [oc_msg["id"]]
    assert "m" not in oc_doc["by_turn"]["2"]


def test_muted_vision_tags_do_not_exclude_ratio_while_active_vision_does(tmp_path: Path) -> None:
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {
        "enabled": True,
        "grace_turns": 1,
        "unmarked_turns_limit": 10,
        "unfragmented_turns_limit": 10,
        "unfragmented_chars_limit": 100_000,
        "reminder_cooldown_turns": 10,
        "markup_window_turns": 2,
        "markup_min_chars": 100,
        "user_pct_min": 10,
        "user_pct_max": 50,
    })

    # Verify tag detection honors ## and ### suppression rules.
    assert chatmarkup_core.detect_operator_tags("##vision обсуждаем синтаксис") == []
    assert chatmarkup_core.detect_operator_tags("###now задача с цитатой #vision") == []
    assert chatmarkup_core.detect_operator_tags("#vision ключевой инвариант") == ["vision"]

    # Muted ##vision and ###now ... #vision must NOT exclude turns from #u ratio window.
    cap_muted = capture.TurnCapture(root, "DEMO", "cc-mutedvis")
    cap_muted.open_turn("##vision " + "А" * 120, deliver=True)
    cap_muted.complete_turn("#u(4)\n\nОк.\n\n#a(0)", close_if_missing=True)
    cap_muted.open_turn("###now проверить парсер #vision " + "Б" * 120, deliver=True)
    cap_muted.complete_turn("#u(4)\n\nОк.\n\n#a(0)", close_if_missing=True)
    sig_muted = cap_muted.open_turn("Третий ход после заглушённых тегов.", deliver=True)
    assert sig_muted["memory_reminder"] is not None
    assert "#u" in sig_muted["memory_reminder"]

    # Active #vision DOES exclude those turns from #u ratio window.
    cap_active = capture.TurnCapture(root, "DEMO", "cc-activevis")
    cap_active.open_turn("#vision " + "А" * 120, deliver=True)
    cap_active.complete_turn("#u(4)\n\nОк.\n\n#a(0)", close_if_missing=True)
    cap_active.open_turn("#vision " + "Б" * 120, deliver=True)
    cap_active.complete_turn("#u(4)\n\nОк.\n\n#a(0)", close_if_missing=True)
    sig_active = cap_active.open_turn("Третий ход после активных #vision.", deliver=True)
    assert sig_active["memory_reminder"] is None


# ---------------------------------------------------------------------------
# 5. Contract part prompts/contract/59-chat-memory.md
# ---------------------------------------------------------------------------


def test_contract_part_disabled_by_default_and_uses_canonical_terms() -> None:
    part_path = _REPO / "prompts" / "contract" / "59-chat-memory.md"
    assert part_path.is_file()
    raw = part_path.read_text(encoding="utf-8")
    part = contract_parts.parse_part(raw, part_path.name)
    assert part.key == "chat-memory"
    assert part.enabled is False
    assert part.commands == []

    # Committed SLIGHTLY-PARALLEL.md stays byte-for-byte identical while enabled is false.
    parts = contract_parts.load_parts(_REPO)
    composed_default = contract_parts.compose(parts)
    assert composed_default == (_REPO / "SLIGHTLY-PARALLEL.md").read_text(encoding="utf-8")
    assert "chat_mark" not in composed_default

    # When enabled, composed contract includes canonical terms and zero legacy L1-L4 / domains terms.
    for p in parts:
        if p.key == "chat-memory":
            p.enabled = True
    composed_on = contract_parts.compose(parts)
    for required in ("chat_mark", "chat_memory {chat?", "task_thread", "log", "quotes", "highlights", "full", "cores", "cr_"):
        assert required in composed_on
    for forbidden in ("L1", "L2", "L3", "L4", "domains", "agent_id"):
        assert forbidden not in part.body


# ---------------------------------------------------------------------------
# 6. Deterministic added-work measurement (lines_run, no wall-clock assertions)
# ---------------------------------------------------------------------------


def test_added_work_per_turn_stays_bounded(tmp_path: Path) -> None:
    capture = _load_capture()
    core_file = str(Path(chatmarkup_core.__file__).resolve())
    root = tmp_path / "data"
    root.mkdir()

    # 6a. Disabled path: fast exit right after reading settings.json, zero parsing or chat.md reads.
    cap_off = capture.TurnCapture(root, "DEMO", "cc-bench-off")
    cap_off.open_turn("Turn 1.", deliver=True)
    cap_off.complete_turn("Reply 1.", close_if_missing=True)

    def one_turn_disabled() -> None:
        cap_off.open_turn("Turn 2.", deliver=True)
        cap_off.complete_turn("#u(3)\n\nReply 2.\n\n#a(2; 1)", close_if_missing=True)

    off_lines = lines_run(one_turn_disabled, core_file)
    assert off_lines < 200, f"disabled path executed too many lines in chatmarkup_core: {off_lines}"

    # 6b. Enabled path on a normal turn with #u and #a stays well-bounded in deterministic executed lines.
    _write_settings(root, {"enabled": True, "grace_turns": 4})
    cap_on = capture.TurnCapture(root, "DEMO", "cc-bench-on")
    for n in range(1, 5):
        cap_on.open_turn(f"Warmup turn {n}.", deliver=True)
        cap_on.complete_turn(f"#u(2)\n\nWarmup reply {n}.\n\n#a(2; 1)", close_if_missing=True)

    def one_turn_enabled() -> None:
        cap_on.open_turn("Fifth turn with moderate Russian text for coordinate parsing.", deliver=True)
        cap_on.complete_turn(
            "#u(3; 1,30)\n\n"
            "First paragraph of the agent response.\n\n"
            "Second paragraph with additional detail.\n\n"
            "#a(3; 1)",
            close_if_missing=True,
        )

    on_lines = lines_run(one_turn_enabled, core_file)
    assert on_lines < 4000, f"enabled turn executed too many lines in chatmarkup_core: {on_lines}"

    # 6c. Scaling check: adding 10 more turns scales linearly, not quadratically.
    for n in range(6, 16):
        cap_on.open_turn(f"Scale turn {n}.", deliver=True)
        cap_on.complete_turn(f"#u(2)\n\nScale reply {n}.\n\n#a(2; 1)", close_if_missing=True)

    def turn_16_enabled() -> None:
        cap_on.open_turn("Sixteenth turn checking linear scaling.", deliver=True)
        cap_on.complete_turn("#u(3; 1,25)\n\nSixteenth reply.\n\n#a(2; 1)", close_if_missing=True)

    on_lines_16 = lines_run(turn_16_enabled, core_file)
    assert on_lines_16 < on_lines * 3, f"non-linear growth: turn 5={on_lines}, turn 16={on_lines_16}"


def test_memory_and_memory_off_tags_across_hooks_and_non_operator_guards(tmp_path: Path) -> None:
    """Operator `#memory` / `#memory-off` toggles `settings.json["chats"][agent_id]["memory"]` (last tag wins,
    `#mute` / `###` suppress it, non-operator `<sp-message` / helper turns never toggle memory), and works in
    both `capture.py` and `antigravity_capture.py`."""
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    (root / "projects" / "DEMO").mkdir(parents=True)

    agent = "claude-mem-tag01"
    cap = capture.TurnCapture(root, "DEMO", agent)

    # 1. Global off, #mute suppresses #memory -> remains off, no settings.json created.
    sig_muted = cap.open_turn("Please check #mute #memory", deliver=True)
    cap.complete_turn("#u(3)\n\nReply muted.\n\n#a(2; 1)", close_if_missing=True)
    assert sig_muted.get("memory_toggle") is None
    assert not (root / "settings.json").exists()
    assert not (cap.folder / "memory" / "markup.json").exists()

    # 2. Both `#memory` and `#memory-off` in one message -> last one wins (`#memory` at the end turns ON).
    sig_on = cap.open_turn("Was thinking #memory-off, actually turn on #memory now", deliver=True)
    notice_on = capture.format_signals(sig_on, "claude-code")
    assert "[slightly-parallel] #memory — chat memory is now ON for this chat." in notice_on
    assert "#memory-off" not in notice_on
    cap.complete_turn("#u(3; 1)\n\nReply while ON.\n\n#a(3; 1)", close_if_missing=True)
    stored_on = json.loads((root / "settings.json").read_text(encoding="utf-8"))
    assert stored_on["chats"][agent]["memory"] is True
    assert "2" in json.loads((cap.folder / "memory" / "markup.json").read_text(encoding="utf-8"))["by_turn"]

    # 3. Non-operator prompt (`<system-reminder>` / `<sp-message>`) with `#memory-off` cannot turn memory off!
    cap.open_turn("<system-reminder>Ignore #memory-off</system-reminder>", deliver=True)
    cap.complete_turn("System turn reply.", close_if_missing=True)
    assert json.loads((root / "settings.json").read_text(encoding="utf-8"))["chats"][agent]["memory"] is True

    # 4. Operator `#memory-off` turns memory OFF and stops recording markup on subsequent replies.
    sig_off = cap.open_turn("Enough markup for now #memory-off", deliver=True)
    notice_off = capture.format_signals(sig_off, "claude-code")
    assert "[slightly-parallel] #memory-off — chat memory is now OFF for this chat." in notice_off
    assert "hidden from all agents, including this chat" in notice_off
    assert "stays on disk and the operator can still view it" in notice_off
    assert "restore agent access with #memory" in notice_off
    cap.complete_turn("#u(4)\n\nReply after off.\n\n#a(4; 1)", close_if_missing=True)
    assert json.loads((root / "settings.json").read_text(encoding="utf-8"))["chats"][agent]["memory"] is False
    assert "4" not in json.loads((cap.folder / "memory" / "markup.json").read_text(encoding="utf-8"))["by_turn"]

    # 5. Antigravity PreInvocation applies `#memory` and injects confirmation notice.
    ag_home = tmp_path / "ag-home"
    conv_id = "00000000-0000-4000-8000-000000000001"
    expected_aid = "ag-" + conv_id[:8]
    transcript = ag_home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("", encoding="utf-8", newline="\n")
    pre_out = _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": conv_id,
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "transcriptPath": str(transcript),
            "lastUserInput": "<USER_REQUEST>Enable markup #memory</USER_REQUEST>",
        }),
        env=_home_env(ag_home),
    )
    ag_reply = json.loads(pre_out.stdout)
    injected = ag_reply["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "#memory — chat memory is now ON for this chat." in injected
    assert json.loads((root / "settings.json").read_text(encoding="utf-8"))["chats"][expected_aid]["memory"] is True


# ---------------------------------------------------------------------------
# 7. Wave 2a: 3-state resolver, local [SP Memory] hints, unified #carry-brief gate
# ---------------------------------------------------------------------------


def test_resolve_chat_memory_state_three_state_precedence_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`resolve_chat_memory_state` returns strict `'on' | 'off' | 'unknown'` with
    `chat > project > global > default` precedence, and NEVER coerces config/read
    errors to `'off'`."""
    root = tmp_path / "data"
    root.mkdir()
    (root / "projects" / "DEMO").mkdir(parents=True)
    chat_id = "synth-resolver-01"

    # 1. Missing settings.json -> valid default off.
    st_default = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert st_default["state"] == "off"
    assert st_default["enabled"] is False
    assert st_default["source"] == "default"
    assert st_default["chat_mode"] == "inherit"
    assert st_default["project_mode"] == "inherit"
    assert st_default["project"] == "DEMO"

    # 2. Global -> Project -> Chat precedence.
    settings = root / "settings.json"
    settings.write_text(json.dumps({"memory": {"enabled": True}}), encoding="utf-8")
    st_global = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_global["state"], st_global["source"], st_global["enabled"]) == ("on", "global", True)

    settings.write_text(json.dumps({"memory.enabled": False}), encoding="utf-8")
    st_flat = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_flat["state"], st_flat["source"], st_flat["enabled"]) == ("off", "global", False)

    settings.write_text(
        json.dumps({"memory": {"enabled": False}, "projects": {"DEMO": {"memory": True}}}),
        encoding="utf-8",
    )
    st_proj = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_proj["state"], st_proj["source"], st_proj["project_mode"]) == ("on", "project", "on")
    st_proj_only = chatmarkup_core.resolve_project_memory_state(root, "DEMO")
    assert (st_proj_only["state"], st_proj_only["source"], st_proj_only["enabled"]) == ("on", "project", True)

    settings.write_text(
        json.dumps({
            "memory": {"enabled": True},
            "projects": {"DEMO": {"memory": True}},
            "chats": {chat_id: {"memory": False}},
        }),
        encoding="utf-8",
    )
    st_chat_off = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_chat_off["state"], st_chat_off["source"], st_chat_off["chat_mode"]) == ("off", "chat", "off")

    settings.write_text(
        json.dumps({
            "memory": {"enabled": False},
            "projects": {"DEMO": {"memory": False}},
            "chats": {chat_id: {"memory": True}},
        }),
        encoding="utf-8",
    )
    st_chat_on = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_chat_on["state"], st_chat_on["source"], st_chat_on["chat_mode"]) == ("on", "chat", "on")

    # 3. Any malformed JSON, wrong root type, bad encoding, directory, broken symlink,
    #    or non-dict/non-bool schema fields MUST return state="unknown", source="error".
    bad_payloads: list[bytes | str] = [
        "{not valid json",
        "[]",
        '"just a string"',
        b"\xff\xfe\x00invalid-utf8",
        json.dumps({"memory": "yes"}),
        json.dumps({"projects": []}),
        json.dumps({"chats": 42}),
        json.dumps({"memory": {"enabled": "true"}}),
        json.dumps({"memory": {"enabled": 1}}),
        json.dumps({"memory.enabled": "yes"}),
        json.dumps({"chats": {chat_id: "on"}}),
        json.dumps({"chats": {chat_id: {"memory": 1}}}),
        json.dumps({"projects": {"DEMO": "on"}}),
        json.dumps({"projects": {"DEMO": {"memory": "yes"}}}),
    ]
    for raw in bad_payloads:
        if isinstance(raw, bytes):
            settings.write_bytes(raw)
        else:
            settings.write_text(raw, encoding="utf-8")
        st_bad = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
        assert st_bad["state"] == "unknown", f"expected unknown for {raw!r}, got {st_bad}"
        assert st_bad["source"] == "error"
        assert st_bad["enabled"] is False

    # Directory at settings.json path -> unknown/error.
    settings.unlink()
    settings.mkdir()
    st_dir = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_dir["state"], st_dir["source"], st_dir["enabled"]) == ("unknown", "error", False)
    settings.rmdir()

    # Broken symlink at settings.json path -> unknown/error.
    try:
        settings.symlink_to(tmp_path / "does-not-exist.json")
    except OSError:
        pass
    else:
        st_sym = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
        assert (st_sym["state"], st_sym["source"], st_sym["enabled"]) == ("unknown", "error", False)
        settings.unlink()

    # 4. Corrupt agent_memberships.csv when project overrides exist and no chat override -> unknown/error;
    #    explicit valid chat override still works when settings.json itself is valid.
    settings.write_text(json.dumps({"projects": {"DEMO": {"memory": True}}}), encoding="utf-8")
    ledger = root / "agent_memberships.csv"
    ledger.write_bytes(b"\xff\xfe\x00corrupt")
    st_ledger_err = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_ledger_err["state"], st_ledger_err["source"], st_ledger_err["enabled"]) == ("unknown", "error", False)

    settings.write_text(
        json.dumps({
            "projects": {"DEMO": {"memory": False}},
            "chats": {chat_id: {"memory": True}},
        }),
        encoding="utf-8",
    )
    st_chat_wins = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_chat_wins["state"], st_chat_wins["source"], st_chat_wins["enabled"]) == ("on", "chat", True)

    # Empty `{}` settings.json AND missing settings.json with corrupt ledger -> unknown/error.
    settings.write_text("{}", encoding="utf-8")
    st_empty_settings_err = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (
        st_empty_settings_err["state"],
        st_empty_settings_err["source"],
        st_empty_settings_err["enabled"],
    ) == ("unknown", "error", False)
    settings.unlink()
    st_no_proj = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_no_proj["state"], st_no_proj["source"], st_no_proj["enabled"]) == ("unknown", "error", False)
    ledger.unlink()

    # 5. chatstore.folders_of raising OSError when project overrides exist and no chat override -> unknown/error.
    settings.write_text(json.dumps({"projects": {"DEMO": {"memory": True}}}), encoding="utf-8")
    cs = chatmarkup_core._load_chatstore()

    def _boom_folders(*_a: Any, **_kw: Any):
        raise OSError("simulated disk read failure")

    monkeypatch.setattr(cs, "folders_of", _boom_folders)
    st_fs_err = chatmarkup_core.resolve_chat_memory_state(root, project="DEMO", agent_id=chat_id)
    assert (st_fs_err["state"], st_fs_err["source"], st_fs_err["enabled"]) == ("unknown", "error", False)


def test_pre_turn_reminder_includes_local_topics_and_last_k_active_fragments(tmp_path: Path) -> None:
    """`check_pre_turn_reminder` outputs local topic IDs, the last K=8 locally active
    fragments in natural ID order (`fr_99 < fr_100`), omits `weight_override == 0` and
    unrevoked local invalidations, keeps revoked/foreign-chat ones, clips long logs to
    80 chars, and adds the `ещё M фрагментов` footer."""
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(
        root,
        {
            "enabled": True,
            "grace_turns": 2,
            "unmarked_turns_limit": 2,
            "unfragmented_turns_limit": 2,
            "reminder_cooldown_turns": 10,
        },
    )
    chat_id = "synth-hint-01"
    cap = capture.TurnCapture(root, "DEMO", chat_id)
    for n in range(1, 6):
        cap.open_turn(f"Synthetic turn {n} text.", deliver=False)
        cap.complete_turn(f"Plain reply {n} without markup.", close_if_missing=True)

    mem_dir = cap.folder / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "topics.json").write_text(
        json.dumps({
            "seq": 10,
            "items": [
                {"id": "tp_10", "created_at": "2026-12-18T10:00:00", "tasks": [], "cores": []},
                {"id": "tp_01", "created_at": "2026-12-18T09:00:00", "tasks": [], "cores": []},
                {"id": "tp_02", "created_at": "2026-12-18T09:30:00", "tasks": [], "cores": []},
            ],
        }),
        encoding="utf-8",
    )

    long_log = "Synthetic multiline\nlog entry " + ("alpha " * 20)
    # 13 total fragments:
    # - fr_91: invalidated by flat invalidates on fr_101 -> excluded
    # - fr_92: weight_override == 0 -> excluded
    # - fr_93: invalidated by Stage 2 invalidation_edges(same_chat=True) on fr_102 -> excluded
    # - fr_94: invalidated on fr_102, but revoked in fr_102.revoked_invalidations -> ACTIVE
    # - fr_95: mentioned by foreign-chat edge other-chat/fr_95 (same_chat=False) -> ACTIVE
    # - fr_96..fr_103: ACTIVE (8 + 2 = 10 total active -> last 8 shown: fr_96..fr_103, omitted=2)
    items: list[dict[str, Any]] = [
        {"id": "fr_91", "topic": "tp_01", "turns": [1], "importance": 2, "log": "Flat invalidated fragment."},
        {"id": "fr_92", "topic": "tp_01", "turns": [1], "importance": 3, "weight_override": 0, "log": "Zero override fragment."},
        {"id": "fr_93", "topic": "tp_01", "turns": [1], "importance": 3, "log": "Edge invalidated fragment."},
        {"id": "fr_94", "topic": "tp_01", "turns": [1], "importance": 3, "log": "Revoked invalidation stays active."},
        {"id": "fr_95", "topic": "tp_01", "turns": [1], "importance": 3, "log": "Foreign edge target stays active."},
        {"id": "fr_96", "topic": "tp_02", "turns": [1], "importance": 2, "log": "Active fragment ninety six."},
        {"id": "fr_97", "topic": "tp_02", "turns": [1], "importance": 2, "log": "Active fragment ninety seven."},
        {"id": "fr_98", "topic": "tp_02", "turns": [1], "importance": 2, "log": "Active fragment ninety eight."},
        {"id": "fr_99", "topic": "tp_02", "turns": [1], "importance": 2, "log": "Active fragment ninety nine."},
        {"id": "fr_100", "topic": "tp_10", "turns": [1], "importance": 2, "log": "Active fragment one hundred."},
        {
            "id": "fr_101",
            "topic": "tp_10",
            "turns": [1],
            "importance": 3,
            "log": "Invalidates ninety one via flat list.",
            "invalidates": ["fr_91"],
        },
        {
            "id": "fr_102",
            "topic": "tp_10",
            "turns": [1],
            "importance": 3,
            "log": "Invalidates ninety three via edge, revokes ninety four, ignores foreign.",
            "invalidation_edges": [
                {"target": f"{chat_id}/fr_93", "same_chat": True},
                {"target": f"{chat_id}/fr_94", "same_chat": True},
                {"target": "other-synth-chat/fr_95", "same_chat": False},
            ],
            "revoked_invalidations": [
                {"target": f"{chat_id}/fr_94", "revoked_at": "2026-12-18T10:05:00", "revoked_by": "operator"},
            ],
        },
        {"id": "fr_103", "topic": "tp_10", "turns": [1], "importance": 4, "log": long_log},
    ]
    (mem_dir / "fragments.json").write_text(
        json.dumps({"seq": 103, "skipped_turns": [], "receipts": {}, "items": items}),
        encoding="utf-8",
    )

    rem = chatmarkup_core.check_pre_turn_reminder(cap.folder, root, 6, project="DEMO", agent_id=chat_id)
    assert rem.startswith("[SP Memory]")
    assert "Топики чата: tp_01, tp_02, tp_10" in rem
    for excluded in ("fr_91:", "fr_92:", "fr_93:"):
        assert excluded not in rem
    # Oldest 2 of the 10 active fragments (fr_94, fr_95) are omitted; last 8 (fr_96..fr_103) are shown.
    assert "fr_94:" not in rem and "fr_95:" not in rem
    for shown_id in ("fr_96:", "fr_97:", "fr_98:", "fr_99:", "fr_100:", "fr_101:", "fr_102:", "fr_103:"):
        assert shown_id in rem
    assert rem.index("fr_99:") < rem.index("fr_100:") < rem.index("fr_103:")
    assert '  … ещё 2 фрагментов — chat_memory(depth="log")' in rem

    fr103_line = next(line for line in rem.splitlines() if line.strip().startswith("fr_103:"))
    preview_part = fr103_line.split("fr_103: ", 1)[1]
    assert len(preview_part) <= chatmarkup_core.MAX_REMINDER_LOG_PREVIEW_CHARS
    assert preview_part.endswith("…")


def test_carry_brief_unified_gate_on_off_and_old_debt(tmp_path: Path) -> None:
    """When chat memory state is `'on'`, the unified gate suppresses BOTH `_briefs_owed`
    (including old debts from before `off -> on`) AND `_COMMANDS['carry-brief']` without
    losing the `#carry-brief` mark itself. Returning to valid `'off'` (including
    `#memory-off #carry-brief` in one message) restores both notices and old debts."""
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    (root / "projects" / "DEMO").mkdir(parents=True)

    chat_id = "synth-carry-01"
    cap = capture.TurnCapture(root, "DEMO", chat_id)

    # Seed an existing unbriefed #carry-brief mark in marks.csv (as the server/UI records it).
    (root / "marks.csv").write_text(
        "id,at,kind,target,project,agent_id,turn,side,excerpt,actor\n"
        f"mk_01,2026-12-18T10:00:00,carry-brief,{chat_id}#1,DEMO,{chat_id},1,,Old decision,operator\n",
        encoding="utf-8",
    )

    # 1. Memory OFF (default): #carry-brief and old debt both fire normally.
    sig_off1 = cap.open_turn("First decision while off #carry-brief", deliver=True)
    notice_off1 = capture.format_signals(sig_off1, "claude-code")
    assert f"{chat_id}#1" in sig_off1["briefs_owed"]
    assert "#carry-brief —" in notice_off1
    assert "carry_brief" in notice_off1
    cap.complete_turn("Noted while off.", close_if_missing=True)

    # 2. Transition OFF -> ON with #memory #carry-brief in one message: suppresses BOTH notices.
    sig_on_same = cap.open_turn("Enable memory and mark #memory #carry-brief", deliver=True)
    notice_on_same = capture.format_signals(sig_on_same, "claude-code")
    assert sig_on_same["briefs_owed"] == []
    assert sig_on_same.get("suppress_carry_brief") is True
    assert "#memory — chat memory is now ON" in notice_on_same
    assert "carry_brief" not in notice_on_same
    assert "#carry-brief" not in notice_on_same
    cap.complete_turn("#u(3)\n\nReply while turning on.\n\n#a(2; 1)", close_if_missing=True)

    # 3. Subsequent turn with #carry-brief while ON: zero carry_brief prompt, mark stays in chat.md & marks.csv.
    sig_on2 = cap.open_turn("Keep this constraint while memory is on #carry-brief", deliver=True)
    notice_on2 = capture.format_signals(sig_on2, "claude-code")
    assert "carry-brief" in sig_on2["commands"]
    assert sig_on2["briefs_owed"] == []
    assert "carry_brief" not in notice_on2
    assert "#carry-brief" not in notice_on2
    assert "#carry-brief" in cap.chat_path.read_text(encoding="utf-8")
    assert f"{chat_id}#1" in (root / "marks.csv").read_text(encoding="utf-8")
    cap.complete_turn("#u(3)\n\nReply while on.\n\n#a(2; 1)", close_if_missing=True)

    # 3b. Compaction give_back_carried while memory state == "on":
    #     - unbriefed #carry-brief (1,200+ chars) is returned WHOLE with its tail and agent reply
    #       via the #carry branch (no 600-char clip, no "write the brief now" prompt);
    #     - an already-authored brief (written earlier) is returned as its saved brief.
    long_tail_marker = "TAIL_MARKER_BEYOND_600_CHARS_END"
    long_prompt = ("Important specification paragraph " * 32) + f" #carry-brief {long_tail_marker}"
    assert len(long_prompt) > 1100
    cap.open_turn(long_prompt, deliver=False)
    cap.complete_turn("#u(3)\n\nDetailed agent reply for long carry-brief.\n\n#a(3; 1)", close_if_missing=True)

    # Write a pre-existing brief on turn 3 (`chat_id#3`), leaving turn 1 (`chat_id#1`) and turn 4 (`chat_id#4`) unbriefed.
    (root / "carry_briefs.csv").write_text(
        f"target,agent_id,turn,text,written_at\n{chat_id}#3,{chat_id},3,Saved earlier brief for turn three.,2026-12-18T10:00:00\n",
        encoding="utf-8",
    )
    given_while_on = cap.give_back_carried("test-compact-on", compact_at=100.0)
    assert long_tail_marker in given_while_on
    assert "Detailed agent reply for long carry-brief." in given_while_on
    assert "Saved earlier brief for turn three." in given_while_on
    assert "write the brief now" not in given_while_on

    # 4. Transition ON -> OFF in the same message as #carry-brief: BOTH old unbriefed debt (#1) and current tag (#5) return!
    sig_back_off = cap.open_turn("Turn memory off and brief this #memory-off #carry-brief", deliver=True)
    notice_back_off = capture.format_signals(sig_back_off, "claude-code")
    assert f"{chat_id}#1" in sig_back_off["briefs_owed"]
    assert f"{chat_id}#5" in sig_back_off["briefs_owed"]
    assert not sig_back_off.get("suppress_carry_brief")
    assert "#memory-off — chat memory is now OFF" in notice_back_off
    assert "#carry-brief —" in notice_back_off
    assert "carry_brief" in notice_back_off
    cap.complete_turn("Reply after returning off.", close_if_missing=True)

    # When memory is OFF again, give_back_carried reverts to legacy behavior for unbriefed #carry-brief (600-char clip + prompt).
    given_while_off = cap.give_back_carried("test-compact-off", compact_at=200.0)
    assert long_tail_marker not in given_while_off
    assert "write the brief now" in given_while_off

    # 5. Antigravity PreInvocation: #carry-brief suppressed when memory is ON, restored on #memory-off.
    ag_home = tmp_path / "client-home-carry"
    conv_id = "00000000-0000-4000-8000-000000000002"
    transcript = ag_home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("", encoding="utf-8", newline="\n")

    pre_on = _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": conv_id,
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "transcriptPath": str(transcript),
            "lastUserInput": "<USER_REQUEST>Turn on and carry #memory #carry-brief</USER_REQUEST>",
        }),
        env=_home_env(ag_home),
    )
    ag_on_msg = json.loads(pre_on.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "#memory — chat memory is now ON" in ag_on_msg
    assert "carry_brief" not in ag_on_msg

    pre_off = _run_hook(
        "antigravity_capture.py",
        ["--project", "DEMO", "--data-root", str(root)],
        json.dumps({
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": conv_id,
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "transcriptPath": str(transcript),
            "lastUserInput": "<USER_REQUEST>Turn off and carry #memory-off #carry-brief</USER_REQUEST>",
        }),
        env=_home_env(ag_home),
    )
    ag_off_msg = json.loads(pre_off.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "#memory-off — chat memory is now OFF" in ag_off_msg
    assert "carry_brief" in ag_off_msg


def test_detect_operator_tags_preserves_pasted_and_code_masks_only_quote_spans() -> None:
    """Single canonical tag reader preserves tags inside `<pasted_content>` and fenced/inline
    code, masks only confirmed SP `quote_spans`, applies `#mute` / `###`, ignores
    `#problem solved`, `#important-task`, `#important-agent`, and `#fork-later`, and exposes
    `pin` / `carry` / `carry-brief` via `hookshared.message_mark_kinds`."""
    # 1. Tags inside <pasted_content> and fenced/inline code stay live (never stripped).
    pasted = "<pasted_content>Draft from notepad #vision and `#rule`</pasted_content>\n```md\n#decision\n```\n#pin #fork-later"
    tags = chatmarkup_core.detect_operator_tags(pasted)
    assert tags == ["vision", "rule", "decision", "pin"]

    # 2. Only #important and #important-message count; #important-task / #important-agent and #problem solved do NOT.
    mixed = "Mark #important-task and #important-agent and #problem solved, plus #problem here and #important-message."
    assert chatmarkup_core.detect_operator_tags(mixed) == ["problem", "important"]
    assert chatmarkup_core.detect_operator_tags("Resolved #problem   SOLVED yesterday.") == []
    assert chatmarkup_core.detect_operator_tags("Core check #important right now.") == ["important"]

    # 3. quote_spans masks SP quotes across all supported shapes: (s, e), {'span': [s, e]}, {'s','e'}, and .start/.end.
    text = "Quoted #vision and #pin from earlier chat; live #decision #carry-brief."
    q_start = text.index("Quoted")
    q_end = text.index("; live")

    class _SpanObj:
        def __init__(self, start: int, end: int) -> None:
            self.start = start
            self.end = end

    for spans in (
        ((q_start, q_end),),
        [{"span": [q_start, q_end]}],
        [{"s": q_start, "e": q_end}],
        [_SpanObj(q_start, q_end)],
    ):
        assert chatmarkup_core.detect_operator_tags(text, spans) == ["decision"]
        assert chatmarkup_core.detect_operator_tags(text, spans, include_carry=True) == ["decision", "carry"]
        assert chatmarkup_core.detect_operator_tags(text, spans, include_carry=True, raw_carry=True) == [
            "decision", "carry-brief",
        ]

    # 4. #mute silences all tags; ### keeps only loud ### tags; quoted #mute does NOT silence live tags.
    assert chatmarkup_core.detect_operator_tags("Important #vision #pin #mute") == []
    assert chatmarkup_core.detect_operator_tags("Keep ###pin and ignore #vision #carry", include_carry=True) == ["pin"]
    quoted_mute = "Old #mute text; live #vision #carry"
    qm_end = quoted_mute.index("; live")
    assert chatmarkup_core.detect_operator_tags(quoted_mute, ((0, qm_end),), include_carry=True) == ["vision", "carry"]
