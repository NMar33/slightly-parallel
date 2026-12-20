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


def _guide_body() -> str:
    path = _REPO / "prompts" / "contract" / "59-chat-memory.md"
    return contract_parts.parse_part(path.read_text(encoding="utf-8"), path.name).body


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


def test_first_prompt_announces_project_memory_once_before_grace(tmp_path: Path) -> None:
    capture = _load_capture()
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "projects": {"DEMO": {"memory": True}}, "chats": {"synth-off": {"memory": False}},
    }), encoding="utf-8")
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-start")
    sig = cap.open_turn("First prompt.", deliver=True)
    notice = sig["memory_reminder"]
    assert notice in capture.format_signals(sig, cap=cap)
    cap.acknowledge_memory_guide()
    assert notice.startswith("[SP Memory] chat memory is ON for this chat.")
    assert notice == capture.MEMORY_START_NOTICE + _guide_body()
    cap.complete_turn("#u(0)\n\nDone.\n\n#a(0)", close_if_missing=True)
    assert not cap.open_turn("Next prompt.", deliver=True)["memory_reminder"]

    for agent, prompt in (("synth-off", "First prompt."), ("synth-disable", "#memory-off"), ("synth-enable", "#memory")):
        other = capture.TurnCapture(tmp_path, "DEMO", agent)
        out = capture.format_signals(other.open_turn(prompt, deliver=True), "claude-code")
        assert capture.MEMORY_START_NOTICE not in out
        assert out.count(_guide_body()) == int(prompt == "#memory")
        if prompt != "#memory":
            assert "[SP Memory]" not in out

    settings.write_text("{", encoding="utf-8")
    unknown = capture.TurnCapture(tmp_path, "DEMO", "synth-unknown")
    assert not unknown.open_turn("First prompt.", deliver=True)["memory_reminder"]


def test_first_visible_memory_guide_can_coincide_with_contract_refresh(tmp_path: Path) -> None:
    capture = _load_capture()
    (tmp_path / "settings.json").write_text(json.dumps({
        "agent": {"contract_refresh_turns": 2}, "memory": {"enabled": True},
    }), encoding="utf-8")
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-refresh")
    for turn in range(1, 5):
        sig = cap.open_turn(f"Prompt {turn}", quiet=turn == 1, deliver=True)
        capture.format_signals(sig, cap=cap)
        cap.acknowledge_memory_guide()
        assert bool(sig.get("contract_refresh_due")) == (turn in (2, 4))
        assert ("chat memory is ON" in (sig.get("memory_reminder") or "")) == (turn == 2)
        cap.complete_turn("#u(0)\n\nDone.\n\n#a(0)", close_if_missing=True)


@pytest.mark.parametrize("scope", ["projects", "chats"])
def test_memory_guide_follows_operator_setting_changes(tmp_path: Path, scope: str) -> None:
    capture = _load_capture()
    agent = "synth-interval"
    key = "DEMO" if scope == "projects" else agent
    for turn in range(1, 14):
        enabled = turn in (8, 9, 11, 12, 13)
        (tmp_path / "settings.json").write_text(json.dumps({
            scope: {key: {"memory": enabled}},
        }), encoding="utf-8")
        cap = capture.TurnCapture(tmp_path, "DEMO", agent)
        sig = cap.open_turn(f"Turn {turn}", deliver=True)
        out = capture.format_signals(sig, "claude-code", cap=cap)
        cap.acknowledge_memory_guide()
        assert out.count(capture.MEMORY_START_NOTICE) == int(turn in (8, 11))
        cap.complete_turn("Done.", close_if_missing=True)


def test_memory_guide_survives_spooling_and_failed_output(tmp_path: Path) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-delivery", lock_timeout_s=0.01)
    cap.folder.mkdir(parents=True)
    with capture.shared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        sig = cap.open_turn("First prompt.", deliver=True)
        assert sig["spooled"] and not sig.get("memory_reminder")
    for n in range(3):
        cap = capture.TurnCapture(tmp_path, "DEMO", "synth-delivery")
        sig = cap.open_turn(f"Retry {n}", deliver=True)
        assert (capture.MEMORY_START_NOTICE in capture.format_signals(sig, cap=cap)) == (n < 2)
        if n == 1:
            cap.acknowledge_memory_guide()
        cap.complete_turn("Done.", close_if_missing=True)


def test_unknown_memory_state_preserves_delivered_guide(tmp_path: Path) -> None:
    capture = _load_capture()
    for turn, raw in enumerate(('{"memory":{"enabled":true}}', "{", '{"memory":{"enabled":true}}'), start=1):
        (tmp_path / "settings.json").write_text(raw, encoding="utf-8")
        cap = capture.TurnCapture(tmp_path, "DEMO", "synth-transient")
        out = capture.format_signals(cap.open_turn(f"Turn {turn}", deliver=True), cap=cap)
        cap.acknowledge_memory_guide()
        assert (capture.MEMORY_START_NOTICE in out) == (turn == 1)
        cap.complete_turn("Done.", close_if_missing=True)


def test_stray_first_message_does_not_consume_memory_guide(tmp_path: Path) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    row = msgledger.add(tmp_path, project="DEMO", from_agent="ag-source", to_agent="cc-other", text="Advice")
    assert msgledger.claim_terminal(tmp_path, row["id"], "t0000aaaa")
    assert msgledger.begin_terminal(tmp_path, row["id"])
    msgledger.finish_terminal(tmp_path, row["id"], sent=True)
    cap = capture.TurnCapture(tmp_path, "DEMO", "codex-stray")
    sig = cap.open_turn(msgledger.terminal_text(row), deliver=True)
    assert sig["message_stray"] and not sig.get("memory_reminder")
    cap.complete_turn("Acknowledged.", close_if_missing=True)
    assert capture.MEMORY_START_NOTICE in capture.format_signals(cap.open_turn("Proceed.", deliver=True))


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
    first = _run_hook(
        "claude-code-capture.py",
        ["--project", "DEMO", "--data-root", str(root), "--tool", "codex"],
        json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "session_id": sid,
            "prompt": "Сверяю Codex хук с разметкой.",
            "cwd": cwd,
        }),
    )
    assert "[SP Memory] chat memory is ON for this chat." in json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"]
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
    capture.format_signals(cap.open_turn("Начинаем разговор.", deliver=True), cap=cap)
    cap.acknowledge_memory_guide()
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
    # A first prompt always gets the same startup guide, independent of the pasted markup.
    assert oc_res.stdout.count("[SP Memory] chat memory is ON for this chat.") == 1
    assert "#u(4; 1,50)" not in oc_res.stdout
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
    assert ag_res.stdout.count("[SP Memory] chat memory is ON for this chat.") == 1
    assert "#u(4; 1,50)" not in ag_res.stdout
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
    capture.format_signals(sig, cap=cap)
    cap.acknowledge_memory_guide()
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
    capture.format_signals(cap_muted.open_turn("##vision " + "А" * 120, deliver=True), cap=cap_muted)
    cap_muted.acknowledge_memory_guide()
    cap_muted.complete_turn("#u(4)\n\nОк.\n\n#a(0)", close_if_missing=True)
    cap_muted.open_turn("###now проверить парсер #vision " + "Б" * 120, deliver=True)
    cap_muted.complete_turn("#u(4)\n\nОк.\n\n#a(0)", close_if_missing=True)
    sig_muted = cap_muted.open_turn("Третий ход после заглушённых тегов.", deliver=True)
    assert sig_muted["memory_reminder"] is not None
    assert "#u" in sig_muted["memory_reminder"]

    # Active #vision DOES exclude those turns from #u ratio window.
    cap_active = capture.TurnCapture(root, "DEMO", "cc-activevis")
    capture.format_signals(cap_active.open_turn("#vision " + "А" * 120, deliver=True), cap=cap_active)
    cap_active.acknowledge_memory_guide()
    cap_active.complete_turn("#u(4)\n\nОк.\n\n#a(0)", close_if_missing=True)
    cap_active.open_turn("#vision " + "Б" * 120, deliver=True)
    cap_active.complete_turn("#u(4)\n\nОк.\n\n#a(0)", close_if_missing=True)
    sig_active = cap_active.open_turn("Третий ход после активных #vision.", deliver=True)
    assert sig_active["memory_reminder"] is None


# ---------------------------------------------------------------------------
# 5. Contract part prompts/contract/59-chat-memory.md
# ---------------------------------------------------------------------------


def test_hook_reads_full_guide_without_pyyaml() -> None:
    script = """
import sys
sys.modules["yaml"] = None
sys.path.insert(0, sys.argv[1])
import capture
sys.stdout.buffer.write(capture.chatmarkup.memory_markup_guide().encode("utf-8"))
"""
    output = subprocess.check_output([sys.executable, "-I", "-S", "-B", "-c", script, str(_HOOKS)])
    assert output == _guide_body().encode("utf-8")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("bom", ["", "\ufeff"])
def test_memory_guide_preserves_body(tmp_path: Path, monkeypatch, newline: str, bom: str) -> None:
    monkeypatch.setattr(chatmarkup_core, "__file__", str(tmp_path / "backend/backend/chatmarkup_core.py"))
    path = tmp_path / "prompts/contract/59-chat-memory.md"
    path.parent.mkdir(parents=True)
    body = "Guard\n---\n正文 ３ < >\n\n"
    header = "---\nenabled: false\n---"
    for raw, expected in ((body, ""), ("---\nenabled: false\n", ""), (header, ""), (header + "\n\n" + body, body)):
        path.write_bytes((bom + raw.replace("\n", newline)).encode())
        assert chatmarkup_core.memory_markup_guide() == expected


@pytest.mark.parametrize("prompt", ["Start", "#memory"])
def test_failed_guide_read_retries_after_recovery(tmp_path: Path, monkeypatch, prompt: str) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": prompt != "#memory"})
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-retry-guide")
    path = tmp_path / "prompts/contract/59-chat-memory.md"
    monkeypatch.setattr(capture.chatmarkup, "__file__", str(tmp_path / "backend/backend/chatmarkup_core.py"))
    signals = cap.open_turn(prompt, deliver=True)
    path.parent.mkdir(parents=True)
    path.write_text("---\nenabled: false\n---\nRecovered\n", encoding="utf-8")
    first = capture.format_signals(signals)
    assert first.count("Chat memory guide unavailable") == 1
    cap.complete_turn("Done.", close_if_missing=True)
    second = cap.open_turn("Next", deliver=True)
    assert second["memory_reminder"] == capture.MEMORY_START_NOTICE + "Recovered\n"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("guide reread"))
        assert "Recovered" not in capture.format_signals({
            "commands": ["memory-off"], "memory_toggle": False,
            "memory_restore_notice": "Packet", "memory_reminder": second["memory_reminder"],
        })


@pytest.mark.parametrize("toggle", [True, False, None])
def test_compact_and_start_share_one_guide_and_keep_debt(toggle: bool | None) -> None:
    capture = _load_capture()
    guide = capture.MEMORY_START_NOTICE + _guide_body()
    out = capture.format_signals({
        "commands": [] if toggle is None else ["memory" if toggle else "memory-off"],
        "memory_toggle": toggle,
        "memory_restore_notice": "Packet",
        "memory_reminder": guide + "\nDebt" if toggle is not False else "",
    })
    assert out.count(_guide_body()) == int(toggle is not False)
    assert out.count(capture.MEMORY_START_NOTICE) == int(toggle is None)
    assert out.count("Debt") == int(toggle is not False)
    assert "Packet" in out
    if toggle is not False:
        assert out.index(_guide_body()) < out.index("Packet")


@pytest.mark.parametrize("prompt", ["Start", "#memory"])
@pytest.mark.parametrize("extra", [-1, 0, 1])
def test_guide_budget_includes_neighboring_notices(tmp_path: Path, prompt: str, extra: int) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-limit")
    sig = cap.open_turn(prompt, deliver=True)
    sig["capture_warnings"] = ["Notice"]
    baseline = capture.format_signals(sig, "codex", cap=cap, before="Fork", after="Role")
    assert baseline.count(_guide_body()) == 1
    limit = 10_000 - capture.HOOK_OUTPUT_RESERVE
    pad = "x" * (limit - len(baseline.encode()) + extra)
    out = capture.format_signals(sig, "codex", cap=cap, before="Fork", after="Role" + pad)
    assert out.startswith("Fork\n") and out.endswith("Role" + pad)
    assert "Notice" in out
    assert out.count(_guide_body()) == int(extra <= 0)
    if prompt == "#memory":
        assert "chat memory is now ON" in out
    if extra <= 0:
        assert len(out.encode()) == limit + extra
    assert not cap._load_meta().get("memory_guide_told")
    cap.acknowledge_memory_guide()
    assert bool(cap._load_meta().get("memory_guide_told")) == (extra <= 0)
    cap.complete_turn("Done.", close_if_missing=True)
    retry = capture.format_signals(cap.open_turn("Next", deliver=True), cap=cap)
    assert retry.count(_guide_body()) == int(extra > 0)
    assert len(retry) < 10_000
    cap.acknowledge_memory_guide()
    assert cap._load_meta()["memory_guide_told"]


@pytest.mark.parametrize("session_start", [True, False])
def test_large_compact_uses_read_id_and_repeats_until_read(tmp_path: Path, session_start: bool) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    sid = "syntheti-0000-4000-8000-000000000001"
    cap = capture.TurnCapture(tmp_path, "DEMO", "cc-" + sid[:8])
    args = ["--project", "DEMO", "--data-root", str(tmp_path), "--tool", "claude-code"]
    packet = "P" * 15_000
    with _StubMemoryServer() as srv:
        srv.context_handler = lambda _: (200, {"read_id": "mr_synth_large", "packet": packet})

        def run(event: str, **kwargs: Any) -> str:
            return _run_hook(
                "claude-code-capture.py", args,
                json.dumps({"hook_event_name": event, "session_id": sid, "cwd": str(tmp_path), **kwargs}),
                env={**_home_env(tmp_path), "SP_PORT": str(srv.port)},
            ).stdout

        assert _guide_body() in run("UserPromptSubmit", prompt="Begin")
        run("Stop", last_assistant_message="Done.")
        assert cap._load_meta()["memory_guide_told"]
        if session_start:
            restored = run("SessionStart", source="compact", compact_event_id="cmp-large")
        else:
            cap.enqueue_memory_restore(
                delivery_key=[sid, "cmp-large"], entry_mode="compact", source_tool="hook_compact",
                session_id=sid, boundary_key="cmp-large",
            )
            restored = run("UserPromptSubmit", prompt="Restore")
            run("Stop", last_assistant_message="Restored.")
        assert packet not in restored and "mr_synth_large" in restored
        assert len(restored) < 10_000
        assert (_guide_body() in restored) != session_start
        assert bool(cap._load_meta().get("memory_guide_told")) != session_start
        next_out = run("UserPromptSubmit", prompt="Continue")
        assert packet not in next_out and next_out.count(_guide_body()) == int(session_start)
        assert "mr_synth_large" in next_out
        assert all(call["body"]["kind"] != "delivery_ack" for call in srv.ack_calls)
        assert len(next_out) <= 10_000
        assert cap._load_meta()["memory_guide_told"]


def test_contract_part_disabled_by_default_and_uses_canonical_terms() -> None:
    part_path = _REPO / "prompts" / "contract" / "59-chat-memory.md"
    assert part_path.is_file()
    raw = part_path.read_text(encoding="utf-8")
    part = contract_parts.parse_part(raw, part_path.name)
    assert part.key == "chat-memory"
    assert part.enabled is False
    assert "`invalidates`" in part.body
    assert chatmarkup_core.memory_tag_notice(True) == (
        "[slightly-parallel] #memory — chat memory is now ON for this chat.\n" + part.body
    )
    assert part.commands == []
    guard = part.body.strip().splitlines()[0]
    for term in ("only when", "[SP Memory]", "this chat", "do not write", "#u(", "#m(", "#a(", "do not call", "chat_mark"):
        assert term in guard

    parts = contract_parts.load_parts(_REPO)
    default = contract_parts.compose(parts)
    assert default == (_REPO / "SLIGHTLY-PARALLEL.md").read_text(encoding="utf-8")
    assert guard not in default
    next(p for p in parts if p.key == part.key).enabled = True
    composed_on = contract_parts.compose(parts)
    assert guard in composed_on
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
    assert _guide_body().splitlines()[0] not in rem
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
    notice_on_same = capture.format_signals(sig_on_same, "claude-code", cap=cap)
    cap.acknowledge_memory_guide()
    assert sig_on_same["briefs_owed"] == []
    assert sig_on_same.get("suppress_carry_brief") is True
    assert "#memory — chat memory is now ON" in notice_on_same
    notice_on_same = notice_on_same.replace(_guide_body(), "")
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

    # 3b. Compaction restore while memory state == "on" routes through memory_context (never legacy give_back_carried
    #     or "write the brief now" prompts), while preserving turn 4 in chat history for later off -> legacy check.
    long_tail_marker = "TAIL_MARKER_BEYOND_600_CHARS_END"
    long_prompt = ("Important specification paragraph " * 32) + f" #carry-brief {long_tail_marker}"
    assert len(long_prompt) > 1100
    cap.open_turn(long_prompt, deliver=False)
    cap.complete_turn("#u(3)\n\nDetailed agent reply for long carry-brief.\n\n#a(3; 1)", close_if_missing=True)
    (root / "carry_briefs.csv").write_text(
        f"target,agent_id,turn,text,written_at\n{chat_id}#3,{chat_id},3,Saved earlier brief for turn three.,2026-12-18T10:00:00\n",
        encoding="utf-8",
    )
    with _StubMemoryServer() as stub_srv:
        prev_port = os.environ.get("SP_PORT")
        os.environ["SP_PORT"] = str(stub_srv.port)
        try:
            restored_on = cap.handle_compaction_restore(via="session-start", session_id="ses-carry-on", event_id="ev-carry-on")
        finally:
            if prev_port is None:
                os.environ.pop("SP_PORT", None)
            else:
                os.environ["SP_PORT"] = prev_port
    assert _guide_body() not in restored_on
    assert "chat_memory" in restored_on and "Synthetic memory packet" not in restored_on
    assert "write the brief now" not in restored_on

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
    assert ag_on_msg.count(_guide_body()) == 1
    assert "carry_brief" not in ag_on_msg.replace(_guide_body(), "")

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


# ---------------------------------------------------------------------------
# 8. Wave 2c: #inherit / #inherit-off, conservative auto_fork, unified
#    auto-compact restore (pending_restore.json), and Stop raw chat.md bypass
# ---------------------------------------------------------------------------


def _seed_completed_chat(
    root: Path,
    agent_id: str,
    turns: list[tuple[str, str]],
    *,
    project: str = "DEMO",
    session_id: str = "",
    transcript_path: Path | None = None,
) -> Path:
    folder = chatstore.folder(root, project, agent_id)
    folder.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "agent_id": agent_id,
        "agent_name": agent_id,
        "project": project,
        "created_date": "2612-18",
        "last_active": "2026-12-18T10:00:00",
        "message_count": len(turns),
        "schema_version": 2,
        "capture": "hooks",
    }
    if session_id:
        meta["session_id"] = session_id
        meta["sessions"] = [session_id]
    if transcript_path is not None:
        meta["transcript_pos"] = {"path": str(transcript_path), "pos": 0}
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    lines = [f"# Chat log — {agent_id}\n*Started 2026-12-18T10:00:00.*\n\n---\n"]
    for idx, (u_text, a_text) in enumerate(turns, start=1):
        lines.append(f"\n## Turn {idx} · 2026-12-18T10:{idx:02d}:00\n**User**: {u_text}\n**Agent**: {a_text}\n")
    (folder / "chat.md").write_text("".join(lines), encoding="utf-8")
    return folder


class _StubMemoryServer:
    """Tiny local loopback HTTP server for Wave 2c hook integration tests."""

    def __init__(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        self.context_calls: list[dict[str, Any]] = []
        self.ack_calls: list[dict[str, Any]] = []
        self.context_handler: Any = None
        self.ack_status: int = 200
        self.ack_hint: str | None = None
        self._seq = 0
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = {"_raw": raw}
                record = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": parsed,
                }
                if self.path.endswith("/memory/context"):
                    owner.context_calls.append(record)
                    if owner.context_handler is not None:
                        status, payload = owner.context_handler(record)
                    else:
                        owner._seq += 1
                        status = 200
                        payload = json.dumps({
                            "read_id": f"mr_synth_{owner._seq}",
                            "packet": f"Synthetic memory packet #{owner._seq}",
                            "meta": {"entry_mode": parsed.get("entry_mode", "compact")},
                        })
                    data = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
                    self.send_response(int(status))
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.path.endswith("/memory/ack"):
                    owner.ack_calls.append(record)
                    data = json.dumps({"ok": True, "calibration_hint": owner.ack_hint}).encode()
                    self.send_response(int(owner.ack_status))
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(404)
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _StubMemoryServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def test_inherit_commands_atomicity_suppression_idempotency_and_off_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`#inherit` / `#inherit-off` honors `command_text` suppression (`#mute`, `###`, `sp_quote`,
    keeping `<pasted_content>` and code live), refuses atomically on invalid/conflicting targets,
    freezes `up_to_turn` per `command_key`, and records lineage without HTTP when `state == 'off'`."""
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _seed_completed_chat(root, "synth-par-alpha", [("Alpha q1", "Alpha a1"), ("Alpha q2", "Alpha a2")])
    _seed_completed_chat(root, "synth-par-beta", [("Beta q1", "Beta a1"), ("Beta q2", "Beta a2"), ("Beta q3", "Beta a3")])
    _seed_completed_chat(root, "synth-par-empty", [])

    # Memory OFF by default: zero HTTP calls must ever fire.
    http_calls: list[Any] = []
    monkeypatch.setattr(
        capture.TurnCapture,
        "_post_memory_endpoint",
        lambda self, suffix, body, *, timeout_s: (http_calls.append((suffix, body)) or (200, {})),
    )

    cap = capture.TurnCapture(root, "DEMO", "synth-child-01")
    lineage_file = cap.folder / "memory" / "lineage.json"

    # 1. Suppressed commands (#mute, ###, sp_quote) write nothing.
    cap.open_turn("Please check #mute #inherit synth-par-alpha", deliver=True)
    cap.complete_turn("Muted reply.", close_if_missing=True)
    assert not lineage_file.exists()

    cap.open_turn("###now task note #inherit synth-par-alpha", deliver=True)
    cap.complete_turn("Loud-only reply.", close_if_missing=True)
    assert not lineage_file.exists()

    quoted_text = "Quoted #inherit synth-par-alpha from earlier."
    q_end = quoted_text.index(" from")
    assert cap.apply_inherit_commands(quoted_text, turn_number=3, quote_spans=((0, q_end),)) == []
    assert not lineage_file.exists()

    # 2. Atomic refusal on empty parent or conflicting duplicates -> ZERO partial writes!
    sig_bad_empty = cap.open_turn("#inherit synth-par-alpha synth-par-empty", deliver=True)
    notice_bad_empty = capture.format_signals(sig_bad_empty, "claude-code")
    assert "#inherit refused" in notice_bad_empty
    assert not lineage_file.exists()
    cap.complete_turn("Ack refusal.", close_if_missing=True)

    sig_conflict = cap.open_turn("#inherit synth-par-alpha:1 synth-par-alpha:2", deliver=True)
    assert "#inherit refused" in capture.format_signals(sig_conflict, "claude-code")
    assert not lineage_file.exists()
    cap.complete_turn("Ack conflict.", close_if_missing=True)

    # 2b. Atomic refusal on malformed secondary tokens in #inherit -> ZERO partial writes (alpha NOT written)!
    for bad_inherit in (
        "#inherit synth-par-alpha synth-par-beta:1:2",
        "#inherit synth-par-alpha @synth-par-beta",
        "#inherit synth-par-alpha ..",
        "#inherit synth-par-alpha synth-par-beta:0",
        "#inherit synth-par-alpha synth-par-beta:",
        "#inherit synth-par-alpha :2",
        "#inherit synth-par-alpha ../beta",
        "#inherit synth-par-alpha <bad>",
        "#inherit synth-par-alpha continue @beta",
        "#inherit",
    ):
        sig_mal = cap.open_turn(bad_inherit, deliver=True)
        assert "#inherit refused" in capture.format_signals(sig_mal, "claude-code"), bad_inherit
        assert not lineage_file.exists(), bad_inherit
        cap.complete_turn("Ack malformed #inherit.", close_if_missing=True)

    # 3. <pasted_content> and fenced code KEEP #inherit live (C02 parity with command_text).
    #    With memory OFF, lineage.json is saved with max_completed_turn=2 and ZERO HTTP calls occur.
    sig_live = cap.open_turn("<pasted_content>#inherit synth-par-alpha</pasted_content>", deliver=True)
    notice_live = capture.format_signals(sig_live, "claude-code")
    assert "#inherit — linked synth-par-alpha:2" in notice_live
    assert "chat memory is off" in notice_live
    assert http_calls == []
    assert not (cap.folder / "memory" / "pending_restore.json").exists()
    saved = json.loads(lineage_file.read_text(encoding="utf-8"))
    assert [(e["chat"], e["up_to_turn"], e["source"]) for e in saved["inherited_from"]] == [
        ("synth-par-alpha", 2, "command"),
    ]
    live_turn = int(sig_live["turn_number"])
    cap.complete_turn("Linked while off.", close_if_missing=True)

    # 4. Idempotent command_key replay NEVER expands up_to_turn even after parent grows!
    _seed_completed_chat(
        root,
        "synth-par-alpha",
        [("Alpha q1", "Alpha a1"), ("Alpha q2", "Alpha a2"), ("Alpha q3", "Alpha a3")],
    )
    cap.apply_inherit_commands("#inherit synth-par-alpha", turn_number=live_turn)
    saved_replay = json.loads(lineage_file.read_text(encoding="utf-8"))
    assert [(e["chat"], e["up_to_turn"]) for e in saved_replay["inherited_from"]] == [("synth-par-alpha", 2)]

    # 5. #inherit-off <parent> (even with trailing prose) removes that parent and suppresses auto_fork for it.
    sig_off_one = cap.open_turn("#inherit-off synth-par-alpha continue work", deliver=True)
    assert "removed synth-par-alpha" in capture.format_signals(sig_off_one, "claude-code")
    saved_off_one = json.loads(lineage_file.read_text(encoding="utf-8"))
    assert saved_off_one["inherited_from"] == []
    assert "synth-par-alpha" in saved_off_one["suppressed_auto_forks"]
    cap.complete_turn("Unlinked one.", close_if_missing=True)

    # 6. Multi-parent #inherit; malformed #inherit-off or malformed #inherit leaves lineage.json BYTE-FOR-BYTE UNCHANGED!
    sig_multi = cap.open_turn("#inherit synth-par-alpha:1 synth-par-beta:2", deliver=True)
    assert "synth-par-alpha:1, synth-par-beta:2" in capture.format_signals(sig_multi, "claude-code")
    saved_multi = json.loads(lineage_file.read_text(encoding="utf-8"))
    assert [(e["chat"], e["up_to_turn"]) for e in saved_multi["inherited_from"]] == [
        ("synth-par-alpha", 1),
        ("synth-par-beta", 2),
    ]
    cap.complete_turn("Linked two.", close_if_missing=True)

    frozen_lineage_bytes = lineage_file.read_bytes()
    for bad_off in (
        "#inherit-off @synth-par-alpha",
        "#inherit-off synth-par-alpha:1",
        "#inherit-off ..",
        "#inherit-off <bad>",
        "#inherit-off synth-par-alpha synth-par-beta",
        "#inherit-off synth-par-alpha @bad",
        "#inherit-off typo",
    ):
        sig_bad_off = cap.open_turn(bad_off, deliver=True)
        assert "#inherit-off refused" in capture.format_signals(sig_bad_off, "claude-code"), bad_off
        assert lineage_file.read_bytes() == frozen_lineage_bytes, bad_off
        cap.complete_turn("Ack malformed #inherit-off.", close_if_missing=True)

    # Also verify memory_lineage.apply_inherit_off core guard refuses empty string (never global-clears)!
    from backend import memory_lineage

    with pytest.raises(memory_lineage.LineageRefused, match="non-empty"):
        memory_lineage.apply_inherit_off(
            root,
            self_agent_id="synth-child-01",
            self_project="DEMO",
            target_parent="   ",
        )
    assert lineage_file.read_bytes() == frozen_lineage_bytes

    # Malformed multi-arg #inherit against existing lineage.json leaves it BYTE-FOR-BYTE UNCHANGED!
    sig_bad_inh2 = cap.open_turn("#inherit synth-par-alpha:3 synth-par-beta:1:2", deliver=True)
    assert "#inherit refused" in capture.format_signals(sig_bad_inh2, "claude-code")
    assert lineage_file.read_bytes() == frozen_lineage_bytes
    cap.complete_turn("Ack bad inherit on existing lineage.", close_if_missing=True)

    # Bare #inherit-off (including inside known closing wrappers) still clears all cleanly!
    sig_off_all = cap.open_turn("<pasted_content>#inherit-off</pasted_content>", deliver=True)
    assert "cleared inherited_from" in capture.format_signals(sig_off_all, "claude-code")
    saved_off_all = json.loads(lineage_file.read_text(encoding="utf-8"))
    assert saved_off_all["inherited_from"] == []
    assert "*" in saved_off_all["suppressed_auto_forks"]


def test_inherit_parser_generative_boundary_and_unicode_digit_fuzz(tmp_path: Path) -> None:
    """Combinatorial generative check over glue prefixes x malformed tails for both
    `#inherit-off` and `#inherit` (single-arg and second-arg after valid parent), plus
    known closing wrappers (`</pasted_content…>`, `</USER_REQUEST>`) and ASCII-only turn
    digits in both `capture.py` and `memory_telemetry.py`."""
    from backend import memory_telemetry

    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _seed_completed_chat(root, "synth-par-alpha", [("A1", "AR1"), ("A2", "AR2")])
    _seed_completed_chat(root, "synth-par-beta", [("B1", "BR1"), ("B2", "BR2")])

    cap = capture.TurnCapture(root, "DEMO", "synth-fuzz-child")
    lineage_file = cap.folder / "memory" / "lineage.json"
    sig_seed = cap.open_turn("#inherit synth-par-alpha:1 synth-par-beta:2", deliver=True)
    assert "synth-par-alpha:1, synth-par-beta:2" in capture.format_signals(sig_seed, "claude-code")
    cap.complete_turn("Seeded.", close_if_missing=True)
    frozen_lineage_bytes = lineage_file.read_bytes()

    prefixes = ["", " ", "  \t "]
    bad_tails = [
        "#synth-par-alpha",
        "##synth-par-alpha",
        "###synth-par-alpha",
        "#pin",
        "</bad>",
        "<bad>",
        "<pasted_content>",
        "@synth-par-alpha",
        "..",
        "../alpha",
        ",",
        ".",
        ")",
        "''",
        ":1",
        ":0",
        ":-1",
        ":1:2",
        ":²",
        ":³",
        ":٢",
        ":０",
        "synth-par-alpha:²",
        "synth-par-alpha #synth-par-beta",
        "synth-par-alpha </bad>",
        "synth-par-alpha#synth-par-beta",
    ]

    turn_seq = 100
    for sep in prefixes:
        for tail in bad_tails:
            word_glued = sep == "" and (tail[0].isalnum() or tail[0] in ("_", "-"))

            # 1) #inherit-off with glued/spaced malformed tail must NEVER clear or modify lineage.json!
            cmd_off = f"#inherit-off{sep}{tail}"
            said_off = capture.shared.command_text(cmd_off)
            notices_off = cap.apply_inherit_commands(cmd_off, turn_number=turn_seq)
            turn_seq += 1
            if word_glued:
                assert notices_off == [], (cmd_off, notices_off)
            elif capture._INHERIT_TAG_RE.search(said_off):
                assert any("#inherit-off refused" in n for n in notices_off), (cmd_off, notices_off)
            else:
                # Loud-only ### tail muted single-# #inherit-off; verify loud ###inherit-off also refuses!
                loud_off = f"###inherit-off{sep}{tail}"
                loud_notices = cap.apply_inherit_commands(loud_off, turn_number=turn_seq)
                turn_seq += 1
                assert any("#inherit-off refused" in n for n in loud_notices), (loud_off, loud_notices)
            assert lineage_file.read_bytes() == frozen_lineage_bytes, cmd_off

            # 2) #inherit with single malformed tail must NEVER mutate lineage.json!
            cmd_inh1 = f"#inherit{sep}{tail}"
            said_inh1 = capture.shared.command_text(cmd_inh1)
            notices_inh1 = cap.apply_inherit_commands(cmd_inh1, turn_number=turn_seq)
            turn_seq += 1
            if word_glued:
                assert notices_inh1 == [], (cmd_inh1, notices_inh1)
            elif capture._INHERIT_TAG_RE.search(said_inh1):
                assert any("#inherit refused" in n for n in notices_inh1), (cmd_inh1, notices_inh1)
            else:
                loud_inh1 = f"###inherit{sep}{tail}"
                loud_notices1 = cap.apply_inherit_commands(loud_inh1, turn_number=turn_seq)
                turn_seq += 1
                assert any("#inherit refused" in n for n in loud_notices1), (loud_inh1, loud_notices1)
            assert lineage_file.read_bytes() == frozen_lineage_bytes, cmd_inh1

            # 3) #inherit with malformed second token after valid synth-par-alpha must NEVER write partial alpha!
            #    Skip valid SP tag '#pin' after whitespace and single trailing sentence punctuation glued to token 0.
            if (tail == "#pin" and sep != "") or (sep == "" and tail in (",", ".", ")")):
                continue
            cmd_inh2 = f"#inherit synth-par-alpha:2{sep}{tail}"
            said_inh2 = capture.shared.command_text(cmd_inh2)
            notices_inh2 = cap.apply_inherit_commands(cmd_inh2, turn_number=turn_seq)
            turn_seq += 1
            if capture._INHERIT_TAG_RE.search(said_inh2):
                assert any("#inherit refused" in n for n in notices_inh2), (cmd_inh2, notices_inh2)
            else:
                loud_inh2 = f"###inherit synth-par-alpha:2{sep}{tail}"
                loud_notices2 = cap.apply_inherit_commands(loud_inh2, turn_number=turn_seq)
                turn_seq += 1
                assert any("#inherit refused" in n for n in loud_notices2), (loud_inh2, loud_notices2)
            assert lineage_file.read_bytes() == frozen_lineage_bytes, cmd_inh2

    # Verify Unicode digits in memory_telemetry expand/turn helpers never crash with ValueError.
    assert memory_telemetry._canonicalize_expand_addr("synth-a", "synth-a", "²/u") == "²/u"
    parsed_uni = memory_telemetry._parse_needed_item("synth-a/²/u", default_chat="synth-a", msg_parent_frags={})
    assert parsed_uni is not None and parsed_uni["turn"] == 0

    # Positive cases: genuine SP tag after valid #inherit and known closing wrappers for bare #inherit-off.
    cap_pos = capture.TurnCapture(root, "DEMO", "synth-pos-wrappers")
    sig_tag = cap_pos.open_turn("#inherit synth-par-alpha #pin", deliver=True)
    assert "#inherit — linked synth-par-alpha:2" in capture.format_signals(sig_tag, "claude-code")
    cap_pos.complete_turn("Linked with #pin.", close_if_missing=True)

    for wrapper_off in (
        "<pasted_content>#inherit-off</pasted_content>",
        '<pasted_content id="a1">#inherit-off</pasted_content id="a1">',
        "<USER_REQUEST>#inherit-off</USER_REQUEST>",
    ):
        cap_pos.apply_inherit_commands("#inherit synth-par-alpha:1", turn_number=turn_seq)
        turn_seq += 1
        out_off = cap_pos.apply_inherit_commands(wrapper_off, turn_number=turn_seq)
        turn_seq += 1
        assert any("cleared inherited_from" in n for n in out_off), (wrapper_off, out_off)
        doc_after = json.loads((cap_pos.folder / "memory" / "lineage.json").read_text(encoding="utf-8"))
        assert doc_after["inherited_from"] == [] and "*" in doc_after["suppressed_auto_forks"]


def test_inherit_warm_fork_vs_cold_handover_retry_and_same_turn_compact_collapse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Warm `/fork` confirms in 1 line without HTTP; compacted fork or mixed warm+cold parent
    runs cold handover; delivery failure preserves `lineage.json` + durable debt and retries on
    the next turn without expanding `up_to_turn`; same-turn `#inherit` + compaction collapses
    into one `entry_mode='compact'` delivery."""
    from backend import mcp_memory_context

    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {"enabled": True, "grace_turns": 20})

    _seed_completed_chat(
        root, "synth-warm-par", [("W1", "WA1"), ("W2", "WA2")], session_id="ses-warm-par-01",
    )
    _seed_completed_chat(
        root, "synth-cold-par", [("C1", "CA1"), ("C2", "CA2")], session_id="ses-cold-par-01",
    )

    with _StubMemoryServer() as srv:
        monkeypatch.setenv("SP_PORT", str(srv.port))

        # 1. Warm /fork (uncompacted transcript carrying 2 copied turns from synth-warm-par): ZERO HTTP calls!
        warm_tr = tmp_path / "warm-fork.jsonl"
        warm_tr.write_text(
            "\n".join([
                json.dumps({"type": "user", "forkedFrom": {"sessionId": "ses-warm-par-01", "messageUuid": "u1"}, "message": {"content": "W1"}}),
                json.dumps({"type": "assistant", "forkedFrom": {"sessionId": "ses-warm-par-01", "messageUuid": "a1"}, "message": {"content": "WA1"}}),
                json.dumps({"type": "user", "forkedFrom": {"sessionId": "ses-warm-par-01", "messageUuid": "u2"}, "message": {"content": "W2"}}),
                json.dumps({"type": "assistant", "forkedFrom": {"sessionId": "ses-warm-par-01", "messageUuid": "a2"}, "message": {"content": "WA2"}}),
            ]) + "\n",
            encoding="utf-8",
        )
        warm_cap = capture.TurnCapture(root, "DEMO", "synth-warm-child")
        sig_warm = warm_cap.open_turn("#inherit synth-warm-par:2", deliver=True, transcript_path=str(warm_tr))
        warm_notice = capture.format_signals(sig_warm, "claude-code")
        assert "warm fork window already holds parent turns" in warm_notice
        assert srv.context_calls == []
        warm_cap.complete_turn("Continuing warm fork.", close_if_missing=True)

        # 2. Compacted transcript OR multi-parent (1 warm + 1 cold) is NOT warm -> triggers cold handover!
        sig_mixed = warm_cap.open_turn(
            "#inherit synth-warm-par:2 synth-cold-par:2", deliver=True, transcript_path=str(warm_tr),
        )
        mixed_notice = capture.format_signals(sig_mixed, "claude-code")
        assert "Memory ready (handover)" in mixed_notice
        assert "Synthetic memory packet #1" not in mixed_notice
        assert "[SP read_id: mr_synth_1]" in mixed_notice
        assert len(srv.context_calls) == 1
        req1 = srv.context_calls[0]["body"]
        assert req1["entry_mode"] == "handover"
        assert req1["source_tool"] == "hook_handover"
        assert "budget" not in req1 and "focus" not in req1
        # Confirm exact schema acceptance by Wave 2b contract validator and X-SP-Stop-Proof auth (NO X-SP-Via: mcp)!
        ctx_hdrs = srv.context_calls[0]["headers"]
        assert "x-sp-via" not in ctx_hdrs
        stop_tok_file = warm_cap.folder / msgledger.STOP_TOKEN_FILE
        stop_tok = json.loads(stop_tok_file.read_text(encoding="utf-8"))["token"]
        expected_proof = msgledger.stop_proof(root, stop_tok)
        assert ctx_hdrs.get(msgledger.STOP_PROOF_HEADER.lower()) == expected_proof
        validated = mcp_memory_context.validate_memory_context_request(
            {k: v for k, v in req1.items() if k != "agent_id"},
            default_caller_chat="synth-warm-child",
            default_project="DEMO",
            is_hook_endpoint=True,
            url_agent_id="synth-warm-child",
        )
        assert validated["entry_mode"] == "handover"
        assert not srv.ack_calls
        warm_cap.complete_turn("Got mixed handover.", close_if_missing=True)

        # Compacted fork transcript with only warm parent still triggers cold handover.
        with warm_tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cmp-warm-1", "timestamp": "2026-12-18T11:00:00Z"}) + "\n")
        compacted_fork_cap = capture.TurnCapture(root, "DEMO", "synth-compacted-fork")
        sig_cf = compacted_fork_cap.open_turn("#inherit synth-warm-par:2", deliver=True, transcript_path=str(warm_tr))
        assert "mr_synth_2" in capture.format_signals(sig_cf, "claude-code")
        assert len(srv.context_calls) == 2

        # 3. Cold handover delivery failure (HTTP 500) keeps lineage.json + durable debt;
        #    next turn retries with same delivery_key and frozen up_to_turn!
        srv.context_handler = lambda _rec: (500, {"detail": "boom"})
        cold_cap = capture.TurnCapture(root, "DEMO", "synth-cold-child")
        sig_fail = cold_cap.open_turn("#inherit synth-cold-par", deliver=True)
        fail_notice = capture.format_signals(sig_fail, "claude-code")
        assert capture.MEMORY_RESTORE_FAILED_NOTICE in fail_notice
        lin_after_fail = json.loads((cold_cap.folder / "memory" / "lineage.json").read_text(encoding="utf-8"))
        assert [(e["chat"], e["up_to_turn"]) for e in lin_after_fail["inherited_from"]] == [("synth-cold-par", 2)]
        pr_after_fail = json.loads((cold_cap.folder / "memory" / "pending_restore.json").read_text(encoding="utf-8"))
        assert len(pr_after_fail["pending"]) == 1
        assert pr_after_fail["pending"][0]["in_flight_pid"] is None
        first_dk = pr_after_fail["pending"][0]["delivery_key"]
        cold_cap.complete_turn("Blocked waiting for SP.", close_if_missing=True)

        # Parent grows to 3 turns while SP is recovering; retry must keep up_to_turn=2 and same delivery_key.
        _seed_completed_chat(
            root, "synth-cold-par", [("C1", "CA1"), ("C2", "CA2"), ("C3", "CA3")], session_id="ses-cold-par-01",
        )
        srv.context_handler = None
        sig_retry = cold_cap.open_turn("Try again now that server is up.", deliver=True)
        retry_notice = capture.format_signals(sig_retry, "claude-code")
        assert "Synthetic memory packet #3" not in retry_notice
        assert "[SP read_id: mr_synth_3]" in retry_notice
        assert srv.context_calls[-1]["body"]["delivery_key"] == first_dk
        lin_after_retry = json.loads((cold_cap.folder / "memory" / "lineage.json").read_text(encoding="utf-8"))
        assert [(e["chat"], e["up_to_turn"]) for e in lin_after_retry["inherited_from"]] == [("synth-cold-par", 2)]
        pr_after_retry = json.loads((cold_cap.folder / "memory" / "pending_restore.json").read_text(encoding="utf-8"))
        assert len(pr_after_retry["pending"]) == 1
        assert any(d["delivery_key"] == first_dk and d["read_id"] == "mr_synth_3" for d in pr_after_retry["pending"])

        # 4. Same-turn #inherit + compaction collapse into ONE compact delivery via real claude-code-capture.py!
        calls_before = len(srv.context_calls)
        sid_col = "synthcol-0000-4000-8000-000000000001"
        col_tr = tmp_path / f"{sid_col}.jsonl"
        col_tr.write_text(
            json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cmp-same-turn", "timestamp": "2026-12-18T12:00:00Z"}) + "\n",
            encoding="utf-8",
        )
        sub_env = {**os.environ, "SP_PORT": str(srv.port)}
        res_col = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({
                "hook_event_name": "UserPromptSubmit",
                "session_id": sid_col,
                "transcript_path": str(col_tr),
                "prompt": "#inherit synth-warm-par:1 continue work",
                "cwd": str(tmp_path),
            }),
            env=sub_env,
        )
        assert len(srv.context_calls) == calls_before + 1
        assert srv.context_calls[-1]["body"]["entry_mode"] == "compact"
        assert "Synthetic memory packet #4" not in res_col.stdout
        assert "[SP read_id: mr_synth_4]" in res_col.stdout
        col_pr = json.loads(
            (chatstore.folder(root, "DEMO", "cc-synthcol") / "memory" / "pending_restore.json").read_text(encoding="utf-8"),
        )
        assert len(col_pr["pending"]) == 2
        assert not col_pr["delivered_boundaries"]


@pytest.mark.parametrize("kind", ["ordinary", "fork", "ambiguous", "oversize", "deferred", "removed", "torn", "sidechain", "long", "busy", "storage", "io", "exact", "over", "byte_cap", "line_cap"])
def test_auto_fork_bounded_once_after_memory_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    import builtins

    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    parent = tmp_path / "parent.jsonl"
    rows = [{"type": role, "uuid": str(n), "message": {"content": "Copied"}}
            for n, role in enumerate(("user", "assistant", "user", "assistant"), 1)]
    parent.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    _seed_completed_chat(root, "synth-parent", [("Q", "A"), ("Q2", "A2")], session_id="parent", transcript_path=parent)
    tr = tmp_path / "child.jsonl"
    copied = [dict(r, forkedFrom={"sessionId": "parent", "messageUuid": r["uuid"]}) for r in rows]
    if kind in ("ambiguous", "deferred"):
        copied[-1]["forkedFrom"]["sessionId"] = "different"
    text = "".join(json.dumps(r) + "\r\n" for r in copied) if kind != "ordinary" else ""
    if kind in ("exact", "over"):
        monkeypatch.setattr(capture, "AUTO_FORK_COPY_ROWS", len(copied) - int(kind == "over"))
        text = '\n{"type":"system"}\n' + text + json.dumps(dict(copied[0], isSidechain=True)) + "\n"
    if kind == "torn":
        text += '{"type":"user","forkedFrom":'
    if kind == "sidechain":
        text = json.dumps(dict(copied[0], isSidechain=True)) + "\n"
    if kind == "long":
        copied[0]["message"]["content"] = "x" * (2 * 1024 * 1024)
        text = json.dumps(copied[0]) + "\n" + (json.dumps(copied[1]) + "\n") * 1500 + text
    if kind == "oversize":
        text += "x" * (capture.AUTO_FORK_PREFIX_BYTES + 10)
    mention = {"type": "assistant", "message": {"content": ["forkedFrom", {"forkedFrom": {"sessionId": "noise"}}]}}
    tail = "" if kind == "torn" else (json.dumps(mention) + "\n") * 12000
    if kind == "byte_cap":
        monkeypatch.setattr(capture, "AUTO_FORK_PREFIX_BYTES", 64)
        text = json.dumps({"type": "user", "message": {"content": "x" * 128}}) + "\n"
    if kind == "line_cap":
        monkeypatch.setattr(capture, "AUTO_FORK_MAX_PHYSICAL_LINES", 3)
        text, tail = '{"type":"system"}\n' * 3, ""
    tr.write_text(text + tail, encoding="utf-8")
    positions: list[int] = []
    original, original_builtin = Path.open, builtins.open

    class Probe:
        def __enter__(self):
            self.fh = original(tr, "rb")
            return self.fh

        def __exit__(self, *args):
            positions.append(self.fh.tell())
            self.fh.close()

    monkeypatch.setattr(Path, "open", lambda path, *a, **kw: Probe() if path == tr else original(path, *a, **kw))
    monkeypatch.setattr(builtins, "open", lambda path, *a, **kw: Probe() if str(path) == str(tr) else original_builtin(path, *a, **kw))

    def check(sid: str = "child", deliver: bool = True) -> str:
        cap = capture.TurnCapture(root, "DEMO", "synth-child")
        return cap.maybe_auto_fork(str(tr), session_id=sid, deliver=deliver)

    for raw in ('{"memory":{"enabled":false}}', "{"):
        (root / "settings.json").write_text(raw, encoding="utf-8")
        assert not check() and not positions
        assert not chatstore.folder(root, "DEMO", "synth-child").exists()
    _write_settings(root, {"enabled": True})
    if kind in ("storage", "io"):
        def unavailable(*args: Any, **kwargs: Any) -> None:
            if kind == "storage":
                raise capture.lineage_mod.chatmarkup_core.MemoryStorageError("transient")
            raise OSError("temporary read failure")

        with monkeypatch.context() as patch:
            patch.setattr(capture.lineage_mod, "read_lineage_strict", unavailable)
            assert not check()
        assert len(positions) == 1
        positions.clear()
    if kind == "busy":
        monkeypatch.setattr(capture.lineage_mod, "LINEAGE_LOCK_TIMEOUT_S", 0.01)
        with capture.shared.locked(root / ".lineage", timeout_s=1.0) as held:
            assert held
            assert not check()
        assert len(positions) == 1
        positions.clear()
    if kind in ("deferred", "removed"):
        assert not check(deliver=False)
    if kind == "removed":
        cap = capture.TurnCapture(root, "DEMO", "synth-child")
        assert "cleared" in " ".join(cap.apply_inherit_commands("#inherit-off", turn_number=2))
    result = check()
    if kind in ("ordinary", "removed", "sidechain", "byte_cap", "line_cap"):
        assert result == ""
    elif kind in ("fork", "long", "busy", "storage", "io", "exact"):
        assert "linked synth-parent:2" in result
    else:
        assert "auto-fork skipped" in result
        assert "#inherit synth-parent:<turn>" in result
    assert not check()
    assert len(positions) == 1 and 0 < positions[0] <= capture.AUTO_FORK_COPY_BYTES
    if kind == "ordinary":
        assert positions[0] < 1024 < tr.stat().st_size
    if kind == "long":
        assert positions[0] > 2 * 1024 * 1024
    check("another")
    assert not check()
    assert len(positions) == 2


@pytest.mark.parametrize("preamble", ["", '{"type":"system","subtype":"init"}\n{"type":"file-history-snapshot"}\n'])
def test_auto_fork_waits_for_first_flushed_message(tmp_path: Path, preamble: str, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    parent = tmp_path / "parent.jsonl"
    parent.write_text('{"type":"user","uuid":"q"}\n{"type":"assistant","uuid":"a"}\n', encoding="utf-8")
    _seed_completed_chat(tmp_path, "synth-parent", [("Q", "A")], session_id="parent", transcript_path=parent)
    tr = tmp_path / "child.jsonl"
    tr.write_text(preamble, encoding="utf-8")
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-child")
    assert not cap.maybe_auto_fork(str(tr), session_id="child")
    assert not (cap.folder / "memory" / "auto_fork.json").exists()
    with tr.open("a", encoding="utf-8") as fh:
        fh.write('{"type":"assistant","forkedFrom":{"sessionId":"parent","messageUuid":"a"}}\n')
    assert "linked synth-parent:1" in cap.maybe_auto_fork(str(tr), session_id="child")
    original = Path.open

    def no_reopen(path: Path, *args: Any, **kwargs: Any) -> Any:
        assert path != tr
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", no_reopen)
    assert not cap.maybe_auto_fork(str(tr), session_id="child")


def test_auto_fork_checkpoint_survives_interrupted_chat_move(tmp_path: Path) -> None:
    from contextlib import ExitStack
    from shutil import copytree

    from backend import chatmove

    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-moving")
    tr = tmp_path / "native.jsonl"
    tr.write_text('{"type":"user","message":{"content":"Hello"}}\n', encoding="utf-8")
    assert not cap.maybe_auto_fork(str(tr), session_id="first")
    memory = cap.folder / "memory"
    assert (memory / "auto_fork.lock").is_file()
    assert (memory / "auto_fork.json").is_file()
    target = copytree(cap.folder, tmp_path / "target")
    assert not cap.maybe_auto_fork(str(tr), session_id="second")
    assert chatmove.newer(cap.folder, target) == "original"
    with capture.shared.locked(memory / "auto_fork", timeout_s=0) as held, ExitStack() as stack:
        assert held
        with pytest.raises(chatmove.MoveRefused, match="memory/auto_fork lock"):
            chatmove._hold_chat_locks(stack, cap.folder, cap.agent_name)


def test_auto_fork_follows_first_prompt_commands(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    parent = tmp_path / "parent.jsonl"
    parent.write_text('{"type":"user","uuid":"q"}\n{"type":"assistant","uuid":"a"}\n', encoding="utf-8")
    _seed_completed_chat(root, "synth-parent", [("Q", "A")], session_id="parent", transcript_path=parent)
    tr = tmp_path / "child.jsonl"
    tr.write_text('{"type":"assistant","forkedFrom":{"sessionId":"parent","messageUuid":"a"}}\n', encoding="utf-8")

    def prompt(session: str, text: str) -> str:
        return _run_hook("claude-code-capture.py", ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
                         json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": text,
                                     "transcript_path": str(tr), "cwd": str(tmp_path)})).stdout

    assert "auto-fork — linked synth-parent:1" in prompt("enabled-chat", "#memory")
    assert "auto-fork" not in prompt("enabled-chat", "Next")
    _write_settings(root, {"enabled": True})
    assert "auto-fork" not in prompt("disabled-chat", "#memory-off")
    suppressed = prompt("suppress-chat", "#inherit-off")
    assert "auto-fork — linked" not in suppressed
    assert "suppressed all parents" in suppressed


def test_auto_fork_conservative_resolution_suppression_and_ambiguity_hint(tmp_path: Path) -> None:
    """`maybe_auto_fork` writes `source='auto_fork'` ONLY when both `sessionId -> parent_id`
    and `messageUuid -> parent completed turn` are unambiguous; never overwrites manual
    `#inherit`; respects `suppressed_auto_forks`; never guesses `max_turn` on ambiguity and
    emits 1 concise hint once."""
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    _write_settings(root, {"enabled": True})
    parent_sid = "ses-autofork-parent-01"
    parent_tr = tmp_path / f"{parent_sid}.jsonl"
    parent_tr.write_text(
        "\n".join([
            json.dumps({"type": "user", "uuid": "u-t1", "message": {"content": "Turn 1 user"}}),
            json.dumps({"type": "assistant", "uuid": "a-t1", "message": {"id": "msg-a1", "content": "Turn 1 reply"}}),
            json.dumps({"type": "user", "uuid": "u-t2", "message": {"content": "Turn 2 user"}}),
            json.dumps({"type": "assistant", "uuid": "a-t2", "message": {"id": "msg-a2", "content": "Turn 2 reply"}}),
            json.dumps({"type": "user", "uuid": "u-t3", "message": {"content": "Turn 3 user"}}),
            json.dumps({"type": "assistant", "uuid": "a-t3", "message": {"id": "msg-a3", "content": "Turn 3 reply"}}),
        ]) + "\n",
        encoding="utf-8",
    )
    _seed_completed_chat(
        root,
        "synth-af-parent",
        [("Turn 1 user", "Turn 1 reply"), ("Turn 2 user", "Turn 2 reply"), ("Turn 3 user", "Turn 3 reply")],
        session_id=parent_sid,
        transcript_path=parent_tr,
    )

    # 1. Unambiguous forkedFrom (pointing to turn 2, even though parent now has 3 turns!) -> up_to_turn == 2!
    child_tr = tmp_path / "child-af-ok.jsonl"
    child_tr.write_text(
        json.dumps({"type": "assistant", "forkedFrom": {"sessionId": parent_sid, "messageUuid": "a-t2"}, "message": {"content": "Turn 2 reply"}}) + "\n",
        encoding="utf-8",
    )
    cap_ok = capture.TurnCapture(root, "DEMO", "synth-af-child-ok")
    assert "auto-fork — linked synth-af-parent:2" in cap_ok.maybe_auto_fork(str(child_tr), session_id="ses-child-ok")
    lin_ok = json.loads((cap_ok.folder / "memory" / "lineage.json").read_text(encoding="utf-8"))
    assert [(e["chat"], e["up_to_turn"], e["source"]) for e in lin_ok["inherited_from"]] == [
        ("synth-af-parent", 2, "auto_fork"),
    ]

    # 2. Manual #inherit synth-af-parent:1 is NEVER overwritten or expanded by auto_fork!
    cap_man = capture.TurnCapture(root, "DEMO", "synth-af-child-man")
    cap_man.open_turn("#inherit synth-af-parent:1", deliver=True)
    cap_man.complete_turn("Manual link.", close_if_missing=True)
    assert "already linked" in cap_man.maybe_auto_fork(str(child_tr), session_id="ses-child-man")
    lin_man = json.loads((cap_man.folder / "memory" / "lineage.json").read_text(encoding="utf-8"))
    assert [(e["chat"], e["up_to_turn"], e["source"]) for e in lin_man["inherited_from"]] == [
        ("synth-af-parent", 1, "command"),
    ]

    # 3. #inherit-off suppresses auto_fork permanently for that parent.
    cap_man.open_turn("#inherit-off synth-af-parent", deliver=True)
    cap_man.complete_turn("Unlinked.", close_if_missing=True)
    assert cap_man.maybe_auto_fork(str(child_tr), session_id="ses-child-man") == ""
    lin_sup = json.loads((cap_man.folder / "memory" / "lineage.json").read_text(encoding="utf-8"))
    assert lin_sup["inherited_from"] == []

    # 4. Ambiguous forkedFrom (no messageUuid) NEVER guesses max_turn and emits 1 hint ONCE!
    ambig_tr = tmp_path / "child-af-ambig.jsonl"
    ambig_tr.write_text(
        json.dumps({"type": "user", "forkedFrom": {"sessionId": parent_sid}, "message": {"content": "Copied"}}) + "\n",
        encoding="utf-8",
    )
    cap_ambig = capture.TurnCapture(root, "DEMO", "synth-af-child-ambig")
    cap_ambig.open_turn("First turn.", deliver=False)
    cap_ambig.complete_turn("Reply.", close_if_missing=True)
    hint1 = cap_ambig.maybe_auto_fork(str(ambig_tr), session_id="ses-child-ambig")
    assert "auto-fork skipped for synth-af-parent" in hint1
    assert "#inherit synth-af-parent:<turn>" in hint1
    assert not (cap_ambig.folder / "memory" / "lineage.json").exists()
    # Second call does not repeat the hint.
    assert cap_ambig.maybe_auto_fork(str(ambig_tr), session_id="ses-child-ambig") == ""


def test_unified_compaction_restore_three_states_two_within_60s_pos0_lease_and_no_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unified auto-compact handler covers: SessionStart(resume) silent; state=off legacy;
    state=unknown fail-closed keeping debt without give_back_carried; state=on delivering 2
    compactions within 60s and pos==0 without Stop; strict no-fallback across 500/422/malformed-200/
    connection-refused with next-turn retry & best-effort ack; and PID lease anti-race."""
    capture = _load_capture()
    root = tmp_path / "data"
    root.mkdir()
    cwd = str(tmp_path)

    with _StubMemoryServer() as srv:
        sub_env = {**os.environ, "SP_PORT": str(srv.port)}
        monkeypatch.setenv("SP_PORT", str(srv.port))

        # 1. state == "off": SessionStart(compact) runs legacy give_back_carried with ZERO HTTP calls.
        sid_off = "synthoff-0000-4000-8000-000000000001"
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_off, "prompt": "Keep rule #carry", "cwd": cwd}),
            env=sub_env,
        )
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "Stop", "session_id": sid_off, "last_assistant_message": "Saved rule.", "cwd": cwd}),
            env=sub_env,
        )
        off_cmp = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": sid_off, "cwd": cwd}),
            env=sub_env,
        )
        assert "Keep rule #carry" in off_cmp.stdout
        assert srv.context_calls == []
        assert not (chatstore.folder(root, "DEMO", "cc-synthoff") / "memory").exists()

        # 2. state == "unknown" (corrupt settings.json): NEVER falls back to give_back_carried,
        #    keeps durable debt in pending_restore.json, releases lease, emits exact notice;
        #    then repairing settings.json to off resolves debt via legacy once!
        (root / "settings.json").write_text("{corrupt json", encoding="utf-8")
        unk_cmp = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": sid_off, "cwd": cwd}),
            env=sub_env,
        )
        assert capture.MEMORY_RESTORE_FAILED_NOTICE in unk_cmp.stdout
        assert "Keep rule #carry" not in unk_cmp.stdout
        assert srv.context_calls == []
        unk_pr = json.loads((chatstore.folder(root, "DEMO", "cc-synthoff") / "memory" / "pending_restore.json").read_text(encoding="utf-8"))
        assert len(unk_pr["pending"]) == 1
        assert unk_pr["pending"][0]["in_flight_pid"] is None

        # Transition unknown -> valid off clears debt once via give_back_carried.
        _write_settings(root, {"enabled": False})
        off_recover = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_off, "prompt": "Proceed.", "cwd": cwd}),
            env=sub_env,
        )
        assert "Keep rule #carry" in off_recover.stdout
        rec_pr = json.loads((chatstore.folder(root, "DEMO", "cc-synthoff") / "memory" / "pending_restore.json").read_text(encoding="utf-8"))
        assert rec_pr["pending"] == []

        # 3. state == "on":
        #    - SessionStart(resume) injects NOTHING and makes ZERO HTTP calls.
        #    - 2 distinct compactions within 60 seconds BOTH deliver (no 60s grace loss!).
        _write_settings(root, {"enabled": True, "grace_turns": 20})
        sid_on = "synthon1-0000-4000-8000-000000000001"
        on_tr = tmp_path / f"{sid_on}.jsonl"
        on_tr.write_text("", encoding="utf-8")
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_on, "transcript_path": str(on_tr), "prompt": "Important spec #carry", "cwd": cwd}),
            env=sub_env,
        )
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "Stop", "session_id": sid_on, "transcript_path": str(on_tr), "last_assistant_message": "Recorded spec.", "cwd": cwd}),
            env=sub_env,
        )
        res_resume = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "SessionStart", "source": "resume", "session_id": sid_on, "transcript_path": str(on_tr), "cwd": cwd}),
            env=sub_env,
        )
        assert res_resume.stdout.strip() == ""
        assert srv.context_calls == []

        # Compaction #1 at t=10:00:00Z via SessionStart(compact)
        with on_tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cmp-one", "timestamp": "2026-12-18T10:00:00Z"}) + "\n")
        res_c1 = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": sid_on, "transcript_path": str(on_tr), "cwd": cwd}),
            env=sub_env,
        )
        assert "Memory ready (compact)" in res_c1.stdout
        assert capture.MEMORY_START_NOTICE not in res_c1.stdout
        assert "Synthetic memory packet #1" not in res_c1.stdout
        assert "[SP read_id: mr_synth_1]" in res_c1.stdout
        assert len(srv.context_calls) == 1
        assert srv.context_calls[0]["body"]["entry_mode"] == "compact"
        assert srv.context_calls[0]["body"]["source_tool"] == "hook_compact"
        assert "budget" not in srv.context_calls[0]["body"] and "focus" not in srv.context_calls[0]["body"]

        # Prompt immediately after Compaction #1 does NOT double-deliver!
        res_p1 = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_on, "transcript_path": str(on_tr), "prompt": "After first compact.", "cwd": cwd}),
            env=sub_env,
        )
        assert "Synthetic memory packet" not in res_p1.stdout
        assert res_p1.stdout.count(_guide_body()) == 1
        assert len(res_p1.stdout) <= 10_000
        assert len(srv.context_calls) == 1

        # Compaction #2 only 15 seconds later -> MUST deliver!
        with on_tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cmp-two", "timestamp": "2026-12-18T10:00:15Z"}) + "\n")
        res_c2 = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_on, "transcript_path": str(on_tr), "prompt": "After second compact.", "cwd": cwd}),
            env=sub_env,
        )
        assert res_c2.stdout.index(_guide_body()) < res_c2.stdout.index("Memory ready")
        assert "[SP read_id: mr_synth_2]" in res_c2.stdout
        assert len(srv.context_calls) == 2

        # 4. pos == 0 without Stop: transcript has a compact boundary on a chat that never ran Stop.
        sid_pos0 = "synthp00-0000-4000-8000-000000000001"
        pos0_tr = tmp_path / f"{sid_pos0}.jsonl"
        pos0_tr.write_text(
            json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cmp-pos0", "timestamp": "2026-12-18T10:05:00Z"}) + "\n",
            encoding="utf-8",
        )
        res_pos0 = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_pos0, "transcript_path": str(pos0_tr), "prompt": "First prompt after pos0 compact.", "cwd": cwd}),
            env=sub_env,
        )
        assert "Synthetic memory packet #3" not in res_pos0.stdout
        assert "[SP read_id: mr_synth_3]" in res_pos0.stdout

        # 5. Failure modes (timeout, 500, 422, malformed 200, empty packet, connection refused):
        #    NEVER call give_back_carried, keep debt, release lease, then retry cleanly (even if /ack fails!).
        import time as _time

        assert 1.0 <= capture.MEMORY_RESTORE_HTTP_TIMEOUT_S <= 5.0
        cap_fail = capture.TurnCapture(root, "DEMO", "synth-fail-retry")
        calls_before_ordinary = len(srv.context_calls)
        cap_fail.open_turn("Critical invariant #carry", deliver=True)
        cap_fail.complete_turn("Noted invariant.", close_if_missing=True)
        assert len(srv.context_calls) == calls_before_ordinary

        fail_tr = tmp_path / "fail-retry.jsonl"
        fail_tr.write_text(
            json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cmp-fail-1", "timestamp": "2026-12-18T10:10:00Z"}) + "\n",
            encoding="utf-8",
        )
        # Timeout failure: short hook HTTP timeout fails fast without falling back to give_back_carried.
        monkeypatch.setattr(capture, "MEMORY_RESTORE_HTTP_TIMEOUT_S", 0.15)
        srv.context_handler = lambda _r: (_time.sleep(0.4) or (200, {"read_id": "mr_late", "packet": "Too late"}))
        out_timeout = cap_fail.handle_compaction_restore(
            via="prompt", session_id="ses-fail-1", transcript_path=str(fail_tr), turn_number=2,
        )
        assert capture.MEMORY_RESTORE_FAILED_NOTICE in out_timeout
        assert "Critical invariant" not in out_timeout
        monkeypatch.setattr(capture, "MEMORY_RESTORE_HTTP_TIMEOUT_S", 5.0)

        bad_responses: list[Any] = [
            lambda _r: (500, {"detail": "internal"}),
            lambda _r: (422, {"detail": "validation"}),
            lambda _r: (200, "not-json"),
            lambda _r: (200, {"read_id": "mr_invalid\nnotice"}),
            lambda _r: (200, {"packet": "Missing read_id"}),
        ]
        for handler in bad_responses:
            srv.context_handler = handler
            out_fail = cap_fail.handle_compaction_restore(
                via="prompt", session_id="ses-fail-1", transcript_path=str(fail_tr), turn_number=2,
            )
            assert capture.MEMORY_RESTORE_FAILED_NOTICE in out_fail
            assert "Critical invariant" not in out_fail
            pr_doc = json.loads((cap_fail.folder / "memory" / "pending_restore.json").read_text(encoding="utf-8"))
            assert len(pr_doc["pending"]) == 1
            assert pr_doc["pending"][0]["in_flight_pid"] is None

        # Connection refused (unreachable loopback port)
        monkeypatch.setenv("SP_PORT", "1")
        out_conn = cap_fail.handle_compaction_restore(
            via="prompt", session_id="ses-fail-1", transcript_path=str(fail_tr), turn_number=2,
        )
        assert capture.MEMORY_RESTORE_FAILED_NOTICE in out_conn
        monkeypatch.setenv("SP_PORT", str(srv.port))

        # Concurrent hook PID lease: alive other PID (parent process) holds active lease -> skips duplicate HTTP!
        pr_path = cap_fail.folder / "memory" / "pending_restore.json"
        pr_doc = json.loads(pr_path.read_text(encoding="utf-8"))
        pr_doc["pending"][0]["in_flight_pid"] = os.getppid()
        pr_doc["pending"][0]["lease_until_ts"] = capture.shared.now_epoch() + 60.0
        pr_path.write_text(json.dumps(pr_doc), encoding="utf-8")
        calls_before_lease = len(srv.context_calls)
        srv.context_handler = None
        assert cap_fail.run_pending_memory_restore(via="prompt", turn_number=2) == ""
        assert len(srv.context_calls) == calls_before_lease

        # Stale/expired lease is reclaimed; ack HTTP 500 does NOT break delivery!
        pr_doc["pending"][0]["lease_until_ts"] = capture.shared.now_epoch() - 5.0
        pr_path.write_text(json.dumps(pr_doc), encoding="utf-8")
        srv.ack_status = 500
        recovered = cap_fail.run_pending_memory_restore(via="prompt", turn_number=3)
        assert "Synthetic memory packet #" not in recovered
        assert "[SP read_id: mr_synth_" in recovered
        pr_done = json.loads(pr_path.read_text(encoding="utf-8"))
        assert pr_done["pending"][0]["delivery_key"] == ["ses-fail-1", "uuid:cmp-fail-1"]
        assert not pr_done["delivered_boundaries"]
        assert not capture.shared.carried_deliveries(cap_fail.folder)
        from backend import memory_delivery
        item = memory_delivery.Packet(
            expires=0, cursors=("",), meta={}, read_id=pr_done["pending"][0]["read_id"], key=tuple(pr_done["pending"][0]["delivery_key"]),
            pages=("Synthetic",), chars=len("Synthetic"), root=root, caller=cap_fail.agent_name, project="DEMO",
        )
        with monkeypatch.context() as patch:
            patch.setattr(memory_delivery, "_authorize", lambda *_: cap_fail.folder)
            memory_delivery._finish(cap_fail.folder, item, memory_delivery.ViewStore(root))

        # 6. Unified sync with carried.jsonl & compactions_due on `on -> off`:
        #    A compaction already served while `state == "on"` MUST NOT be delivered a second time
        #    by legacy `give_back_carried` after switching memory OFF!
        carried_rows = capture.shared.carried_deliveries(cap_fail.folder)
        assert any(r.get("source") == "memory_context" and r.get("read_id") for r in carried_rows)
        cmp_ts = capture.shared.epoch_of("2026-12-18T10:10:00Z")
        assert cmp_ts is not None
        cap_fail.note_compacts([float(cmp_ts)])
        _write_settings(root, {"enabled": False})
        assert cap_fail.compactions_due(str(fail_tr)) == []
        assert cap_fail.handle_compaction_restore(via="prompt", session_id="ses-fail-1", transcript_path=str(fail_tr), turn_number=4) == ""
        assert cap_fail.handle_compaction_restore(via="session-start", session_id="ses-fail-1", transcript_path=str(fail_tr)) == ""
        # A brand-new compaction AFTER switching to OFF IS delivered once via legacy give_back_carried.
        future_ts = max(capture.shared.now_epoch(), float(cmp_ts)) + 300.0
        cap_fail.note_compacts([future_ts])
        assert cap_fail.compactions_due(str(fail_tr)) == [future_ts]
        legacy_after_off = cap_fail.handle_compaction_restore(via="prompt", session_id="ses-fail-1", transcript_path=str(fail_tr), turn_number=5)
        assert "Critical invariant #carry" in legacy_after_off


def test_stop_hook_raw_chat_md_bypass_detector_and_antigravity_handover(
    tmp_path: Path,
) -> None:
    """Claude Code `Stop` reports foreign `*/chats/<other>/chat.md` reads via best-effort
    `stop_observed` when memory is ON (excluding self, silent when OFF); Antigravity
    `PreInvocation` delivers cold `#inherit` handover."""
    root = tmp_path / "data"
    root.mkdir()
    cwd = str(tmp_path)
    _seed_completed_chat(root, "synth-ag-par", [("AG par q1", "AG par a1")])

    with _StubMemoryServer() as srv:
        sub_env = {**os.environ, "SP_PORT": str(srv.port)}

        # 1. Stop bypass detector when memory == "on"
        _write_settings(root, {"enabled": True, "grace_turns": 20})
        sid = "synthstp-0000-4000-8000-000000000001"
        tr = tmp_path / f"{sid}.jsonl"
        tr.write_text(
            "\n".join([
                json.dumps({"type": "user", "message": {"content": "Check other chats."}}),
                json.dumps({
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"file_path": "/data/projects/DEMO/chats/synth-foreign-a/chat.md"}},
                            {"type": "tool_use", "id": "tu2", "name": "Bash", "input": {"command": "cat projects/DEMO/chats/synth-foreign-b/chat.md projects/DEMO/chats/cc-synthstp/chat.md"}},
                            {"type": "text", "text": "Done reading."},
                        ],
                    },
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid, "transcript_path": str(tr), "prompt": "Check other chats.", "cwd": cwd}),
            env=sub_env,
        )
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "Stop", "session_id": sid, "transcript_path": str(tr), "last_assistant_message": "Done reading.", "cwd": cwd}),
            env=sub_env,
        )
        stop_acks = [c for c in srv.ack_calls if c["body"].get("kind") == "stop_observed"]
        assert len(stop_acks) == 1
        assert stop_acks[0]["body"]["turn"] == 1
        assert stop_acks[0]["body"]["raw_chat_md_targets"] == ["synth-foreign-a", "synth-foreign-b"]

        # 2. Stop bypass detector is silent when memory == "off"
        _write_settings(root, {"enabled": False})
        acks_before = len(srv.ack_calls)
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid, "transcript_path": str(tr), "prompt": "Second check while off.", "cwd": cwd}),
            env=sub_env,
        )
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "Stop", "session_id": sid, "transcript_path": str(tr), "last_assistant_message": "Done off.", "cwd": cwd}),
            env=sub_env,
        )
        assert len(srv.ack_calls) == acks_before

        # 3. Antigravity PreInvocation cold #inherit handover when memory == "on"
        _write_settings(root, {"enabled": True, "grace_turns": 20})
        ag_home = tmp_path / "agy-inherit"
        ag_conv = "00000000-0000-4000-8000-000000000009"
        ag_tr = ag_home / ".gemini" / "antigravity-cli" / "brain" / ag_conv / ".system_generated" / "logs" / "transcript.jsonl"
        ag_tr.parent.mkdir(parents=True, exist_ok=True)
        ag_tr.write_text("", encoding="utf-8")
        ag_env = {**_home_env(ag_home), "SP_PORT": str(srv.port)}
        ag_res = _run_hook(
            "antigravity_capture.py",
            ["--project", "DEMO", "--data-root", str(root)],
            json.dumps({
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": ag_conv,
                "cwd": cwd,
                "workspacePaths": [cwd],
                "transcriptPath": str(ag_tr),
                "lastUserInput": "<USER_REQUEST>Continue #inherit synth-ag-par</USER_REQUEST>",
            }),
            env=ag_env,
        )
        ag_msg = json.loads(ag_res.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "#inherit — linked synth-ag-par:1" in ag_msg
        assert "Synthetic memory packet #" not in ag_msg
        assert "[SP read_id: mr_synth_" in ag_msg

        # 4. OFF -> ON transition: a compaction already served by give_back_carried while OFF
        #    must NOT trigger a phantom memory_context packet when memory is later switched ON!
        _write_settings(root, {"enabled": False})
        sid_offon = "synthoff-0000-4000-8000-000000000002"
        tr_offon = tmp_path / f"{sid_offon}.jsonl"
        tr_offon.write_text(
            "\n".join([
                json.dumps({"type": "user", "message": {"content": "#carry Keep this note."}}),
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Noted while off."}]}}),
            ]) + "\n",
            encoding="utf-8",
        )
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_offon, "transcript_path": str(tr_offon), "prompt": "#carry Keep this note.", "cwd": cwd}),
            env=sub_env,
        )
        _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "Stop", "session_id": sid_offon, "transcript_path": str(tr_offon), "last_assistant_message": "Noted while off.", "cwd": cwd}),
            env=sub_env,
        )
        with tr_offon.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cmp-while-off", "timestamp": "2026-12-18T11:30:00Z"}) + "\n",
            )
        off_compact_res = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_offon, "transcript_path": str(tr_offon), "prompt": "Post-compact while off.", "cwd": cwd}),
            env=sub_env,
        )
        assert "Keep this note." in off_compact_res.stdout
        ctx_before_on = len(srv.context_calls)
        _write_settings(root, {"enabled": True, "grace_turns": 20})
        on_after_res = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_offon, "transcript_path": str(tr_offon), "prompt": "Turn after enabling memory.", "cwd": cwd}),
            env=sub_env,
        )
        assert len(srv.context_calls) == ctx_before_on
        assert "Synthetic memory packet #" not in on_after_res.stdout

        # 5. Malformed pending_restore.json entries (scalar/unhashable delivery_key, non-numeric lease_until_ts)
        #    must fail visibly without dropping any part of the ledger.
        mal_folder = chatstore.folder(root, "DEMO", "cc-synthoff")
        (mal_folder / "memory").mkdir(parents=True, exist_ok=True)
        (mal_folder / "memory" / "pending_restore.json").write_text(
            json.dumps({
                "delivered_boundaries": [{"delivery_key": 123}, {"delivery_key": [{"bad": 1}, "x"]}],
                "pending": [
                    {"delivery_key": "not-a-pair", "lease_until_ts": "bad"},
                    {
                        "delivery_key": [sid_offon, "cmp-valid-after-on"],
                        "entry_mode": "compact",
                        "source_tool": "hook_compact",
                        "session_id": sid_offon,
                        "boundary_key": "cmp-valid-after-on",
                        "lease_until_ts": "not-a-float",
                    },
                ],
            }),
            encoding="utf-8",
        )
        damaged = mal_folder / "memory" / "pending_restore.json"
        original = damaged.read_bytes()
        mal_res = _run_hook(
            "claude-code-capture.py",
            ["--project", "DEMO", "--data-root", str(root), "--tool", "claude-code"],
            json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": sid_offon, "transcript_path": str(tr_offon), "prompt": "Keep damaged debt intact.", "cwd": cwd}),
            env=sub_env,
        )
        assert "memory-restore-failed" in mal_res.stdout
        assert damaged.read_bytes() == original


def test_inherit_whole_turn_refusal_and_scope(tmp_path: Path) -> None:
    capture = _load_capture()
    root = tmp_path
    _write_settings(root, {"enabled": True})
    _seed_completed_chat(root, "synth-par-alpha", [("Question", "Answer")])
    _seed_completed_chat(root, "synth-foreign", [("Question", "Answer")], project="OTHER")
    _seed_completed_chat(root, "synth-child", [("Question", "Answer")])
    cap = capture.TurnCapture(root, "DEMO", "synth-child")
    cap.apply_inherit_commands("(see #inherit synth-par-alpha).", turn_number=2)
    path = cap.folder / "memory" / "lineage.json"
    pending = path.with_name("pending_restore.json")
    frozen = path.read_bytes(), pending.read_bytes()
    cases = [
        "#inherit-off</pasted_content @bad>",
        "#inherit #inherit-off", "#inherit @bad #inherit-off", "#inherit-off synth-par-alpa",
        "#inherit-off synth-child", "#inherit-off synth-foreign", "#inherit-off synth-par-alpha.,",
        "#inherit-off</pasted_content>@synth-par-alpha",
        "<pasted_content>#inherit synth-par-alpha</pasted_content> synth-par-beta:1:2",
        "#inherit synth-par-alpha:" + "1" * 5000,
    ]
    cases.extend(f"#inherit-off</pasted_content{suffix}>" for suffix in ("-bad", ":bad", "@bad"))
    cases.extend(f"<pasted_content>#inherit-off</pasted_content> {arg}" for arg in ("synth-par-alpha", "@synth-par-alpha"))
    for sep in (" ", "\t", "\n", "\r\n"):
        for bad in ("#inherit @bad", "#inherit synth-missing", "#inherit-off synth-foreign"):
            cases.append(f"#inherit synth-par-alpha{sep}{bad}")
    for text in cases:
        result = cap.apply_inherit_commands(text, turn_number=3)
        assert "refused" in " ".join(result), (text, result)
        assert (path.read_bytes(), pending.read_bytes()) == frozen, text
    # The first removal must not leak out if a later command targets a now inaccessible chat.
    parent = chatstore.folder(root, "DEMO", "synth-par-alpha")
    parent.rename(tmp_path / "outside")
    for first in ("#inherit-off", "#inherit-off synth-par-alpha"):
        result = cap.apply_inherit_commands(first + "\n#inherit-off synth-par-alpha", turn_number=4)
        assert "refused" in " ".join(result)
        assert (path.read_bytes(), pending.read_bytes()) == frozen
    cap.apply_inherit_commands("Please #inherit-off synth-par-alpha.", turn_number=4)
    assert json.loads(path.read_bytes())["suppressed_auto_forks"] == ["synth-par-alpha"]
    for digit in ("²", "٣", "３", "⁴"):
        assert chatmarkup_core._natural_id_key("tp_1" + digit)[-1] == (1, digit)


def test_spooled_inherit_off_parent_and_empty_compact(tmp_path: Path) -> None:
    capture = _load_capture()
    parent = "synth-par-alpha"
    _seed_completed_chat(tmp_path, parent, [("Question", "Answer")])
    _seed_completed_chat(tmp_path, "synth-par-beta", [("Question", "Answer")])
    _seed_completed_chat(tmp_path, "synth-child", [("Question", "Answer")])
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-child")
    (tmp_path / "settings.json").write_text(json.dumps({
        "memory": {"enabled": True}, "chats": {parent: {"memory": False}},
    }), encoding="utf-8")
    with capture.shared.locked(cap.meta_path, timeout_s=1.0) as held:
        assert held
        sig = cap.open_turn("#inherit synth-par-alpha", deliver=True)
        assert sig.get("spooled")
        assert "state=off" in " ".join(sig["inherit_notices"])
        assert not (cap.folder / "memory" / "pending_restore.json").exists()
        second = cap.open_turn("#inherit synth-par-beta", deliver=True, defer_restore=True)
        assert second["turn_number"] == sig["turn_number"]
        assert "linked synth-par-beta:1" in " ".join(second["inherit_notices"])
        off = cap.open_turn("#inherit-off synth-par-alpha", deliver=True, defer_restore=True)
        assert "removed synth-par-alpha" in " ".join(off["inherit_notices"])
    _write_settings(tmp_path, {"enabled": False})
    cap.run_pending_memory_restore(via="prompt", turn_number=2)
    cap.note_compacts([capture.shared.now_epoch()])
    ledger = cap.folder / "carried.jsonl"

    def check_once(expected: int, **kwargs: str) -> None:
        for _ in range(2):
            assert not cap.handle_compaction_restore(**kwargs)
            lines = ledger.read_text(encoding="utf-8").splitlines()
            assert len(lines) == expected
            assert json.loads(lines[-1])["chars"] == 0

    check_once(1, via="prompt", session_id="child", transcript_path="")
    for count, key in enumerate(("first", "second"), start=2):
        check_once(count, via="session-start", event_id=key, session_id="child")

    transcript = tmp_path / "compact.jsonl"
    transcript.write_text('{"subtype":"compact_boundary"}\n', encoding="utf-8")
    check_once(4, via="prompt", transcript_path=str(transcript))


def test_restore_lease_uses_shared_process_check(monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _load_capture()
    other = os.getpid() + 1
    starts = {other: 0.0, other + 1: None}
    monkeypatch.setattr(capture.shared, "process_started", starts.__getitem__)
    assert not capture._pid_is_alive_other(os.getpid())
    assert capture._pid_is_alive_other(other)
    assert not capture._pid_is_alive_other(other + 1)


def test_inherit_masked_commands_wrappers_and_missing_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _load_capture()
    for tail in ("##pin", "##now", "###pin"):
        text = f"#inherit synth-par-alpha {tail}"
        if tail.startswith("###"):
            text = "#" * 2 + text
        assert capture._parse_inherit_commands(text) == [("inherit", ["synth-par-alpha"], None)]
    text = "#inherit synth-par-alpha #pin"
    for said, spans in (("###inherit synth-par-alpha #now", ()), (text, ((text.index("#pin"), len(text)),))):
        assert capture._parse_inherit_commands(said, quote_spans=spans) == [("inherit", ["synth-par-alpha"], None)]
    for count in (1, 4000, 20000):
        wrappers = "</pasted_content>" * count
        assert capture._strip_closing_wrappers("prefix" + wrappers) == "prefix"
        assert capture._strip_closing_wrappers(wrappers + "x") == wrappers + "x"
    assert len(capture._parse_inherit_commands("#inherit synth-a " * 4000)) == 4000
    long_args = capture._parse_inherit_commands("#inherit synth-a " + "a " * 4000 + "synth-b")
    assert len(long_args[0][1]) == 4002
    monkeypatch.setattr(capture, "lineage_mod", None)
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-child")
    signals = cap.open_turn("#inherit synth-par-alpha", deliver=True)
    assert "#inherit not applied: lineage module unavailable" in capture.format_signals(signals)


def test_damaged_restore_doc_never_replaced(tmp_path: Path) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    folder = _seed_completed_chat(tmp_path, "synth-child", [("Question", "Answer")])
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-child")
    path = folder / "memory" / "pending_restore.json"
    path.parent.mkdir(exist_ok=True)
    invalid_pid = json.dumps({"delivered_boundaries": [], "pending": [{
        "entry_mode": "compact", "source_tool": "hook_compact", "delivery_key": ["s", "k"],
        "session_id": "s", "boundary_key": "k", "in_flight_pid": 1 << 32, "lease_until_ts": 1e12,
    }]}).encode()
    duplicate = b'{"pending":[{}],"pending":[],"delivered_boundaries":[]}'
    for raw in (invalid_pid, duplicate, b'{"pending":[],}', b'[]', b'{}', b'\xff', b'{"pending":{},"delivered_boundaries":[]}'):
        path.write_bytes(raw)
        assert "memory-restore-failed" in cap.handle_compaction_restore(via="session-start", event_id="synth")
        assert "memory-restore-failed" in cap.run_pending_memory_restore(via="prompt")
        assert "memory-restore-failed" in cap.apply_inherit_commands("#inherit-off", turn_number=2)[0]
        assert path.read_bytes() == raw
        assert set(path.parent.iterdir()) == {path}


def test_inherit_reports_pruned_path(tmp_path: Path) -> None:
    capture = _load_capture()
    for name in ("synth-child", "synth-parent", "synth-grand"):
        _seed_completed_chat(tmp_path, name, [("Question", "Answer")])
    parent = capture.TurnCapture(tmp_path, "DEMO", "synth-parent")
    parent.apply_inherit_commands("#inherit synth-grand", turn_number=2)
    (tmp_path / "settings.json").write_text(json.dumps({
        "memory": {"enabled": True}, "chats": {"synth-parent": {"memory": False}},
    }), encoding="utf-8")
    child = capture.TurnCapture(tmp_path, "DEMO", "synth-child")
    notices = child.apply_inherit_commands("#inherit synth-parent", turn_number=2)
    assert "synth-grand не передан: путь идёт через чат synth-parent с выключенной памятью; унаследуй synth-grand прямо, если он нужен" in " ".join(notices)
    assert not child._pending_restore_path().exists()


def test_stop_calibration_reaches_prompt_once_per_interval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True, "weight_calibration_hints": True, "grace_turns": 1})
    _seed_completed_chat(tmp_path, "synth-child", [("Question", "Answer")] * 20)
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-child")
    monkeypatch.setenv("SP_PORT", "1")
    monkeypatch.setattr(cap, "_post_memory_endpoint", lambda *_a, **_kw: (
        200, {"calibration_hint": "[SP Memory] Weight calibration hint: synthetic"},
    ))
    for turn, expected in ((20, True), (21, False), (34, False), (35, True)):
        cap.report_stop_bypass_reads(turn_number=turn, raw_chat_targets=[])
        assert ("Weight calibration hint" in cap.memory_reminder(turn + 1)) is expected
        assert "Weight calibration hint" not in cap.memory_reminder(turn + 1)
    cap.report_stop_bypass_reads(turn_number=50, raw_chat_targets=[])
    assert "Weight calibration hint" in cap.memory_reminder(53)
    assert "Weight calibration hint" not in cap.memory_reminder(54)


def test_empty_role_session_waits_for_compact_boundary(tmp_path: Path) -> None:
    capture = _load_capture()
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-empty")
    cap.folder.mkdir(parents=True)
    cap.meta_path.write_text('{"session_ref":"empty"}', encoding="utf-8")
    assert not cap.handle_compaction_restore(via="session-start", session_id="empty", after_turn=0)
    assert not (cap.folder / "carried.jsonl").exists()
    notice = cap.handle_compaction_restore(via="session-start", session_id="empty", event_id="explicit")
    assert not notice
    assert json.loads((cap.folder / "carried.jsonl").read_text(encoding="utf-8"))["chars"] == 0


def test_deep_inherit_state_and_restore_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _load_capture()
    for cid in ("synth-root", "synth-active", "synth-disabled", "synth-grand"):
        _seed_completed_chat(tmp_path, cid, [("Question", "Answer")])
    for cid, pid in (("synth-disabled", "synth-grand"), ("synth-active", "synth-disabled")):
        cap = capture.TurnCapture(tmp_path, "DEMO", cid)
        cap.apply_inherit_commands(f"#inherit {pid}", turn_number=2)
    root = capture.TurnCapture(tmp_path, "DEMO", "synth-root")
    for state in ("off", "unknown"):
        monkeypatch.setattr(root, "_memory_state", lambda cid="", mode=state: mode if cid == "synth-disabled" else "on")
        msg = " ".join(root.apply_inherit_commands("#inherit synth-active", turn_number=2))
        if state == "off":
            assert "synth-disabled не передан: память чата выключена" in msg
            assert "synth-grand не передан: путь идёт через чат synth-disabled с выключенной памятью; унаследуй synth-grand прямо, если он нужен" in msg
        else:
            assert "synth-grand не передан: memory not transferred: chat memory state is unknown for synth-disabled" in msg
            assert "выключенной" not in msg

    def failed_read(*args: Any, **kwargs: Any) -> None:
        raise capture.lineage_mod.chatmarkup_core.MemoryStorageError("damaged lineage")

    with monkeypatch.context() as scoped:
        scoped.setattr(capture.lineage_mod, "resolve_effective_cutoffs", failed_read)
        msg = " ".join(root.apply_inherit_commands("#inherit synth-active", turn_number=3))
        assert "could not verify ancestor paths after linking" in msg
        assert "linked synth-active:1" in msg
        debt = json.loads(root._pending_restore_path().read_bytes())["pending"]
        assert any(entry["turn"] == 3 for entry in debt)

    original = root.enqueue_memory_restore

    def damage(**kwargs: Any) -> bool:
        root._pending_restore_path().write_bytes(b"[")
        return original(**kwargs)

    monkeypatch.setattr(root, "enqueue_memory_restore", damage)
    sig = root.open_turn("#inherit synth-active", deliver=True)
    assert "memory-restore-failed" in capture.format_signals(sig)
    assert root._pending_restore_path().read_bytes() == b"["


@pytest.mark.parametrize("tool", ["codex", "antigravity"])
def test_calibration_stop_callers(tmp_path: Path, tool: str) -> None:
    _write_settings(tmp_path, {"enabled": True, "grace_turns": 0, "weight_calibration_hints": True})
    with _StubMemoryServer() as srv:
        srv.ack_hint = "[SP Memory] Weight calibration hint: synthetic"
        env = {**_home_env(tmp_path), "SP_PORT": str(srv.port)}
        sid = "00000000-0000-4000-8000-000000000039"
        args = ["--project", "DEMO", "--data-root", str(tmp_path)]
        tr = tmp_path / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        if tool == "codex":
            args.extend(["--tool", tool])
            script = "claude-code-capture.py"
            prompt = {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "First", "cwd": str(tmp_path)}
            stop = {"hook_event_name": "Stop", "session_id": sid, "turn_id": "cx1", "last_assistant_message": "Answer", "cwd": str(tmp_path)}
            follow = {**prompt, "prompt": "Next"}
        else:
            script = "antigravity_capture.py"
            tr.parent.mkdir(parents=True)
            tr.write_text("", encoding="utf-8")
            prompt = {"hookEventName": "PreInvocation", "conversationId": sid, "cwd": str(tmp_path),
                      "transcriptPath": str(tr), "lastUserInput": "First"}
            stop = {**prompt, "hookEventName": "Stop"}
            follow = {**prompt, "lastUserInput": "Next"}
        _run_hook(script, args, json.dumps(prompt), env=env)
        if tool == "antigravity":
            tr.write_text('{"type":"USER_INPUT","source":"USER_EXPLICIT","content":"First"}\n'
                          '{"type":"PLANNER_RESPONSE","source":"MODEL","status":"DONE","content":"Answer"}\n', encoding="utf-8")
        _run_hook(script, args, json.dumps(stop), env=env)
        assert any(c["body"]["kind"] == "stop_observed" for c in srv.ack_calls)
        result = _run_hook(script, args, json.dumps(follow), env=env)
        assert "Weight calibration hint: synthetic" in result.stdout


@pytest.mark.parametrize("size", [0, 1, 4_950, 5_000, 9_800, 10_001, 15_000, 765_800])
def test_adapter_output_units(size: int) -> None:
    capture = _load_capture()
    for char in ("x", "я", "界", "🙂", "\n"):
        text = char * size
        assert capture.hook_output_fits("codex", text) == (len(text.encode()) <= 9872)
        assert capture.hook_output_fits("opencode", text)
        assert capture.hook_output_fits("antigravity", text) == (len(text) <= 14872)
        plain = (text + "\n").replace("\n", os.linesep)
        assert capture.hook_output_fits("claude-code", text) == (len(plain.encode("utf-16-le")) <= 19744)


def test_codex_guide_retries_after_multibyte_notice(tmp_path: Path) -> None:
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-cyrillic")
    sig = cap.open_turn("#memory", deliver=True)
    out = capture.format_signals(sig, "codex", cap=cap, after="я" * 3000)
    assert _guide_body() not in out and "chat memory is now ON" in out
    cap.acknowledge_output()
    assert not cap._load_meta().get("memory_guide_told")
    cap.complete_turn("Done.", close_if_missing=True)
    assert _guide_body() in capture.format_signals(cap.open_turn("Next", deliver=True), "codex", cap=cap)


def test_restore_link_requires_a_committed_checkpoint(tmp_path: Path, monkeypatch) -> None:
    from contextlib import nullcontext

    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-checkpoint")
    cap.enqueue_memory_restore(
        delivery_key=["session", "boundary"], entry_mode="compact", source_tool="hook_compact",
        session_id="session", boundary_key="boundary",
    )
    original = cap._restore_lock

    def busy(*a, **kw):
        monkeypatch.setattr(cap, "_restore_lock", lambda: nullcontext(False))
        return 200, {"read_id": "mr_retry"}

    monkeypatch.setattr(cap, "_post_memory_endpoint", busy)
    out = cap.run_pending_memory_restore(via="prompt")
    assert "mr_retry" not in out and "checkpoint busy" in out
    monkeypatch.setattr(cap, "_restore_lock", original)
    doc = cap._read_pending_restore_doc()
    assert "read_id" not in doc["pending"][0]
    doc["pending"][0].update(lease_until_ts=0, read_id="mr_retry", refresh_at=None)
    cap._write_pending_restore_doc(doc)
    assert "unreadable" in cap.run_pending_memory_restore(via="prompt")


def test_off_restore_keeps_carry_on_busy_meta_and_bad_timestamp(tmp_path: Path) -> None:
    capture = _load_capture()
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-carry-lock", lock_timeout_s=0.01)
    cap.open_turn("Keep #carry intact.", deliver=True)
    cap.complete_turn("Done.", close_if_missing=True)
    cap.enqueue_memory_restore(
        delivery_key=["s", "boundary"], entry_mode="compact", source_tool="hook_compact",
        session_id="s", boundary_key="boundary",
    )
    with capture.shared.locked(cap.meta_path) as held:
        assert held
        assert not cap.run_pending_memory_restore(via="prompt")
    assert cap._read_pending_restore_doc()["pending"]
    assert not capture.shared.carried_deliveries(cap.folder)
    assert "Keep #carry" in cap.run_pending_memory_restore(via="prompt")
    assert cap._read_pending_restore_doc()["pending"]
    cap.acknowledge_output()
    assert not cap._read_pending_restore_doc()["pending"]
    for bad in ("yesterday", [], True, -1):
        assert not cap.give_back_carried("prompt", bad)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_legacy_pending_restore_without_read_id_or_refresh_at(tmp_path: Path, monkeypatch, newline: str) -> None:
    capture = _load_capture()
    monkeypatch.setattr(capture.os, "linesep", newline)
    _write_settings(tmp_path, {"enabled": True})
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-legacy")
    cap.enqueue_memory_restore(
        delivery_key=["s", "compact"], entry_mode="compact", source_tool="hook_compact",
        session_id="s", boundary_key="compact",
    )
    old = cap._read_pending_restore_doc()["pending"][0]
    assert "read_id" not in old and "refresh_at" not in old
    rid = "mr_" + "a" * 32
    monkeypatch.setattr(cap, "_post_memory_endpoint", lambda *a, **kw: (200, {"read_id": rid}))
    notice = cap.run_pending_memory_restore(via="prompt")
    assert rid in notice
    # Two separators and print's trailing newline are translated by text stdout.
    fixed = len("Fork[slightly-parallel] Role") + 3 * len(newline)
    room = 10_000 - capture.HOOK_OUTPUT_RESERVE - fixed
    for tool, warning in (("codex", "界" * 3280), ("claude-code", "x" * room)):
        for guide in ("", capture.MEMORY_START_NOTICE + _guide_body()):
            signals = {"memory_restore_notice": notice, "capture_warnings": [warning],
                       "memory_reminder": guide, "session_start": True}
            out = capture.format_signals(signals, tool, cap=cap, before="Fork", after="Role")
            assert warning in out and rid not in out and capture.hook_output_fits(tool, out)
            cap.acknowledge_output()
            pending = cap._read_pending_restore_doc()["pending"][0]
            assert pending["read_id"] == rid and pending["refresh_at"] > 0
            retry = cap.run_pending_memory_restore(via="prompt")
            assert notice == retry
            assert notice in capture.format_signals({"memory_restore_notice": retry}, tool, cap=cap)


def test_late_carry_flush_preserves_new_memory_read(tmp_path: Path) -> None:
    capture = _load_capture()
    cap = capture.TurnCapture(tmp_path, "DEMO", "synth-late")
    cap.open_turn("Keep #carry intact.", deliver=True)
    cap.complete_turn("Done.", close_if_missing=True)
    cap.enqueue_memory_restore(
        delivery_key=["s", "event"], entry_mode="compact", source_tool="hook_compact",
        session_id="s", boundary_key="event",
    )
    assert cap.run_pending_memory_restore(via="prompt")
    with cap._restore_lock() as held:
        assert held
        doc = cap._read_pending_restore_doc()
        doc["pending"][0]["read_id"] = "mr_new"
        cap._write_pending_restore_doc(doc)
    cap.acknowledge_output()
    assert cap._read_pending_restore_doc()["pending"][0]["read_id"] == "mr_new"


def _count_reads(monkeypatch, target: Path) -> list[int]:
    import builtins
    import io

    counts = []

    class Meter:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, *args):
            data = self.stream.read(*args)
            counts.append(len(data))
            return data

        def readline(self, *args):
            data = self.stream.readline(*args)
            counts.append(len(data))
            return data

        def __iter__(self):
            for line in self.stream:
                counts.append(len(line))
                yield line

    def wrap(opener):
        def measured(file, mode="r", *args, **kwargs):
            f = opener(file, mode, *args, **kwargs)
            return Meter(f) if str(file) == str(target) and "r" in mode else f
        return measured

    for module in (io, builtins):
        monkeypatch.setattr(module, "open", wrap(module.open))
    return counts


@pytest.mark.parametrize("enabled", [False, True])
def test_compact_tail_byte_budget_before_and_after_stop(tmp_path: Path, monkeypatch, enabled: bool):
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": enabled})
    tr = tmp_path / "transcript.jsonl"
    tr.write_bytes((b'{"text":"' + b"x" * 4096 + b'"}\n') * 512)
    _seed_completed_chat(tmp_path, "sample", [("ask", "reply")], transcript_path=tr)
    cap = capture.TurnCapture(tmp_path, "DEMO", "sample")
    monkeypatch.setattr(cap, "_post_memory_endpoint", lambda *a, **kw: (200, {"read_id": "mr_sample"}))
    counts = _count_reads(monkeypatch, tr)

    def run(via="prompt"):
        counts.clear()
        cap.handle_compaction_restore(via=via, transcript_path=str(tr), session_id="sample", after_turn=1)
        return sum(counts)

    assert run() < capture.COMPACT_TAIL_BYTES + 32_768
    assert cap.transcript_pos(str(tr)) == 0
    assert run() < 32_768
    with tr.open("ab") as out:
        out.write(b"{}\n" * 400_000)
    cap.note_stop([], found_text=True, transcript=(str(tr), tr.stat().st_size))
    cap.note_compacts([100.0], keys=[("uuid:stop", 100.0)], session="sample", path=str(tr))
    assert run() < 32_768
    if enabled:
        assert cap._read_pending_restore_doc()["pending"][0]["delivery_key"] == ["sample", "uuid:stop"]
    assert run("session-start") < 32_768
    assert run() < 32_768


def test_compact_tail_partial_line_rotation_and_busy_checkpoint(tmp_path: Path, monkeypatch):
    from contextlib import nullcontext

    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    tr = tmp_path / "session.jsonl"
    tr.write_bytes(b'{}\n{"type":"system","subtype":"compact_boundary","uuid":"first"}')
    _seed_completed_chat(tmp_path, "sample", [("ask", "reply")], transcript_path=tr)
    cap = capture.TurnCapture(tmp_path, "DEMO", "sample")
    monkeypatch.setattr(cap, "_post_memory_endpoint", lambda *a, **kw: (200, {"read_id": "mr_sample"}))

    def run():
        cap.handle_compaction_restore(via="prompt", transcript_path=str(tr), session_id="sample")
        return [r["delivery_key"][1] for r in cap._read_pending_restore_doc()["pending"]]

    assert run() == [] and cap._load_meta()["compact_scan"]["pos"] == 3
    with tr.open("ab") as f:
        f.write(b'\n')
    with monkeypatch.context() as patch:
        patch.setattr(cap, "_restore_lock", lambda: nullcontext(False))
        assert run() == [] and cap._load_meta()["compact_scan"]["pos"] == 3
    assert run() == ["uuid:first"]
    for key in ("other", "x", "third"):
        tr.write_text(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": key}) + "\n")
        assert "uuid:" + key in run()


def test_reminder_tail_byte_budget_and_rebuild(tmp_path: Path, monkeypatch):
    _write_settings(tmp_path, {"enabled": True, "grace_turns": 1, "unmarked_turns_limit": 1})
    folder = _seed_completed_chat(tmp_path, "sample", [("ask", "я" * 5000)] * 40)
    path = folder / "chat.md"
    counts = _count_reads(monkeypatch, path)
    assert not chatmarkup_core.check_pre_turn_reminder(folder, tmp_path, 41)
    assert sum(counts) < 1024
    chatmarkup_core.prime_reminder_cache(folder)
    assert sum(counts) >= path.stat().st_size
    counts.clear()
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n## Turn 41 · 2026-12-18T10:41:00\n**User**: new\n")
    notice = chatmarkup_core.check_pre_turn_reminder(folder, tmp_path, 41)
    assert "[SP Memory]" in notice
    assert sum(counts) < 16_384
    doc = json.loads((folder / "memory" / "reminder_state.json").read_text())
    cache = doc["turn_index"]
    assert len(cache["rows"]) == 40 and "ask" not in json.dumps(cache)
    for suffix in ("**Agent**: reply\n", "\n## Turn 42 · 2026-12-18T10:42:00 · ping\n**User**: ping\n"):
        with path.open("a", encoding="utf-8") as stream:
            stream.write(suffix)
        updated = chatmarkup_core._summary_rows(folder, cache, rebuild=False)
        assert updated == chatmarkup_core._summary_rows(folder, {}, rebuild=True)
        cache = updated


def test_compact_tail_reply_checkpoint_survives_session_start(tmp_path: Path):
    capture = _load_capture()
    tr = tmp_path / "s.jsonl"
    tr.write_bytes(b"{}\n" * 500_000)
    cap = capture.TurnCapture(tmp_path, "DEMO", "sample")
    cap.open_turn("first", deliver=True, transcript_path=str(tr), defer_restore=True)
    start = tr.stat().st_size
    with tr.open("ab") as f:
        f.write(b'{"type":"assistant","message":{"content":"reply"}}\n')
        f.write(b'{"type":"system","subtype":"compact_boundary","uuid":"new"}\n')
    cap.handle_compaction_restore(via="session-start", session_id="s", transcript_path=str(tr))
    assert capture._overtaken_pos(cap._load_meta(), str(tr)) == start
    assert cap.compact_floor(str(tr), "s") == tr.stat().st_size


def test_compact_tail_giant_record_and_busy_meta(tmp_path: Path):
    capture = _load_capture()
    tr = tmp_path / "s.jsonl"
    tr.write_text(json.dumps({"isCompactSummary": True, "uuid": "long", "content": "x" * 530_000}))
    cap = capture.TurnCapture(tmp_path, "DEMO", "sample", lock_timeout_s=0.01)
    cap.open_turn("first", deliver=True)
    with capture.shared.locked(cap.meta_path) as held:
        assert held
        assert not cap.handle_compaction_restore(via="prompt", session_id="s", transcript_path=str(tr))
    cap.handle_compaction_restore(via="prompt", session_id="s", transcript_path=str(tr))
    with tr.open("ab") as stream:
        stream.write(b"\n")
    cap.handle_compaction_restore(via="prompt", session_id="s", transcript_path=str(tr))
    assert cap.compact_floor(str(tr), "s") == 0  # Stop must still process the whole record.


@pytest.mark.parametrize("separator", ["\r", "\n", "\r\n"])
def test_reminder_tail_header_parity(tmp_path: Path, separator: str):
    path = tmp_path / "chat.md"
    data = [
        "## Turn 01 · 2026-01-01T00:00:00 · ping", "**User**: ignored",
        "## Turn ٢ · 2026-01-01T00:00:00", "**User**: abc",
        "## Turn 3 · 2026-99-99T00:00:00", "**Agent**: xyz",
    ]
    path.write_bytes(separator.join(data).encode())
    index = chatmarkup_core._summary_rows(tmp_path, None, rebuild=True)
    assert index and index["final"][0][0] == 2
    assert [r[0] for r in index["rows"] + index["final"]] == [
        row["turn"] for row in chatmarkup_core.parse_chat_turns(path)
    ]
    assert chatmarkup_core._summary_rows(tmp_path, index, rebuild=False) == index


def test_compact_tail_old_stop_cannot_skip_events_after_rotation(tmp_path: Path):
    capture = _load_capture()
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(b"{}\n" * 100)
    meta = {"transcript_pos": {"path": str(path), "pos": 300}}
    _, meta["compact_scan"] = capture._scan_compacts(str(path), "s", meta)
    path.write_bytes(b"{}\n")
    _, meta["compact_scan"] = capture._scan_compacts(str(path), "s", meta)
    with path.open("ab") as stream:
        stream.write(b'{"subtype":"compact_boundary","uuid":"keep"}\n' + b"{}\n" * 110)
    found, _ = capture._scan_compacts(str(path), "s", meta)
    assert [key for key, _ in found] == ["uuid:keep"]


def test_compact_tail_overtaken_never_bootstraps(tmp_path: Path, monkeypatch):
    capture = _load_capture()
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(b'{}\n{"content":"' + b"x" * 10000)
    cap = capture.TurnCapture(tmp_path, "DEMO", "sample")
    cap.open_turn("first", defer_restore=True, transcript_path=str(path))
    assert capture._overtaken_pos(cap._load_meta(), str(path)) == 3
    monkeypatch.setattr(cap, "prime_reminders", lambda: pytest.fail("bootstrap during a prompt"))
    assert cap.close_open_turn(reason="overtaken", incoming_prompt="next")


def test_compact_tail_legacy_meta_replaced_transcript(tmp_path: Path, monkeypatch):
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(b"{}\n" * 100)
    folder = _seed_completed_chat(tmp_path, "sample", [("ask", "reply")], transcript_path=path)
    meta_path = folder / "meta.json"
    old = json.loads(meta_path.read_text())
    assert {"compact_scan", "compact_keys", "pending_claude_pos"}.isdisjoint(old)
    old["transcript_pos"]["pos"] = path.stat().st_size
    meta_path.write_text(json.dumps(old))
    path.write_bytes(b'{"type":"system","subtype":"compact_boundary","uuid":"keep"}\n' + b"{}\n" * 110)
    cap = capture.TurnCapture(tmp_path, "DEMO", "sample")
    monkeypatch.setattr(cap, "_post_memory_endpoint", lambda *a, **kw: (200, {"read_id": "mr_kept"}))
    for _ in range(2):
        assert "mr_kept" in cap.handle_compaction_restore(via="prompt", session_id="s", transcript_path=str(path))
        pending, = cap._read_pending_restore_doc()["pending"]
        assert pending["delivery_key"] == ["s", "uuid:keep"]
        assert cap._load_meta()["transcript_pos"] == old["transcript_pos"]


def test_reminder_tail_legacy_state_and_format_rebuild(tmp_path: Path):
    _write_settings(tmp_path, {"enabled": True, "grace_turns": 1})
    folder = _seed_completed_chat(tmp_path, "sample", [("ask", "answer")] * 3)
    path = folder / "memory" / "reminder_state.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"last_reminded_turn": 3}))
    chatmarkup_core.check_pre_turn_reminder(folder, tmp_path, 4)
    state = json.loads(path.read_text())
    expected = state["turn_index"]
    assert expected["format"] == 1 and expected["rows"]
    for version in ({}, {"format": 2}, {"format": True}):
        stale = {k: v for k, v in expected.items() if k != "format"}
        stale.update(version, rows=[[99, 0, True]])
        path.write_text(json.dumps({**state, "turn_index": stale}))
        chatmarkup_core.check_pre_turn_reminder(folder, tmp_path, 4)
        rebuilt = json.loads(path.read_text())
        assert rebuilt["turn_index"] == expected
        assert rebuilt["last_reminded_turn"] == state["last_reminded_turn"]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_claude_warning_budget_on_text_stdout(tmp_path: Path, monkeypatch, newline: str):
    import io

    capture = _load_capture()
    monkeypatch.setattr(capture.os, "linesep", newline)
    path = tmp_path / "59-chat-memory.md"
    path.write_bytes(("---\nenabled: false\n---\n\n" + _guide_body()).replace("\n", "\r\n").encode())
    assert capture.chatmarkup._read_memory_guide(path) == _guide_body()
    for count in (9838, 9839, 9840, 10_001):
        warning = "x" * count
        out = capture.format_signals({"capture_warnings": [warning], "memory_restore_notice": "R" * 200},
                                     "claude-code", before="Fork", after="Role")
        assert warning in out and "R" * 200 not in out
        assert out.startswith("Fork\n") and out.endswith("\nRole")
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="utf-8", newline=newline)
        print(out, file=stream, flush=True)
        units = len(raw.getvalue().decode().encode("utf-16-le")) // 2
        fits = units + capture.HOOK_OUTPUT_RESERVE <= 10_000
        assert capture.hook_output_fits("claude-code", out) == fits
        # The entire mandatory warning survives even when the neighboring
        # notices alone use up the safety margin. The read_id stays deferred.
        assert "[slightly-parallel] " + warning in out
        assert fits == (count <= (9838 if newline == "\r\n" else 9841))
        if count == 9840:
            assert units == (9874 if newline == "\r\n" else 9871)
            assert units <= 10_000
