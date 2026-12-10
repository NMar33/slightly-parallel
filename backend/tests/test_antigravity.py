"""Synthetic Antigravity hook events covering IDE docs and CLI 1.5.27."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/hooks"))
import antigravity_capture as adapter

CONVERSATION = "efca28f1-c074-4e27-9805-4868978e6bdd"


@pytest.mark.parametrize(("client", "filename"), [
    ("antigravity-ide", "transcript.jsonl"), ("antigravity-cli", "transcript_full.jsonl"),
])
def test_session_and_retried_stops_commit_whole_turns(tmp_path, monkeypatch, client, filename):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".gemini" / client / "brain" / CONVERSATION / ".system_generated/logs" / filename
    path.parent.mkdir(parents=True)
    event = {"conversationId": CONVERSATION, "transcriptPath": str(path), "cwd": str(tmp_path),
             "hookEventName": "SessionStart"}
    identity = adapter.handle(event, tmp_path, "alpha")
    assert "ag-efca28f1" in identity["injectSteps"][0]["systemMessage"]["systemMessage"]
    # A resumed CLI process emits PreInvocation without SessionStart. Its
    # per-session breadcrumb must now carry the new process ancestry.
    crumb = next((tmp_path / ".sessions").glob("*/*.json"))
    crumb.unlink()
    assert adapter.handle({**event, "hookEventName": "PreInvocation", "invocationNum": 0}, tmp_path, "alpha") == {}
    assert json.loads(crumb.read_text())["agent_id"] == "ag-efca28f1"
    folder = tmp_path / "projects/alpha/chats/ag-efca28f1"
    prompt = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>hello</USER_REQUEST>"}
    response = {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "answer", "thinking": "private", "status": "DONE"}
    pair = (json.dumps(prompt) + "\n" + json.dumps(response) + "\n").encode()
    path.write_bytes(pair)
    event["hookEventName"] = "Stop"
    if client == "antigravity-cli":
        event["transcriptPath"] = "~/" + path.relative_to(tmp_path).as_posix()
    atomic = adapter.sys.modules["capture"]._atomic_write_json

    def interrupt(target, value):
        if "transcript_pos" in value:
            raise OSError("checkpoint interrupted")
        atomic(target, value)

    with monkeypatch.context() as patch:
        patch.setattr(adapter.sys.modules["capture"], "_atomic_write_json", interrupt)
        with pytest.raises(OSError, match="checkpoint interrupted"):
            adapter.handle(event, tmp_path, "alpha")
    assert adapter.handle(event, tmp_path, "alpha") == {}
    with path.open("ab") as stream:
        stream.write(pair[:-2])
    adapter.handle(event, tmp_path, "alpha")
    assert json.loads((folder / "meta.json").read_text())["transcript_pos"]["pos"] == len(pair)
    with path.open("ab") as stream:
        stream.write(pair[-2:])
    adapter.handle(event, tmp_path, "alpha")
    adapter.handle(event, tmp_path, "alpha")
    text = (folder / "chat.md").read_text(encoding="utf-8")
    assert text.count("**User**: hello") == text.count("**Agent**: answer") == 2
    assert "private" not in text
    assert json.loads((folder / "meta.json").read_text())["transcript_pos"]["pos"] == 2 * len(pair)
    monkeypatch.setattr(adapter.msgs, "stop_notice", lambda *a, **kw: "Read messages {} for msg_example.")
    monkeypatch.setattr(adapter, "terminal_types", lambda *a, **kw: False)
    assert adapter.handle(event, tmp_path, "alpha") == {"decision": "continue", "reason": "Read messages {} for msg_example."}
    assert adapter.handle({**event, "continuationActive": True}, tmp_path, "alpha") == {}
    # When SP's terminal types into this pane, Stop defers to avoid duplicates.
    monkeypatch.setattr(adapter.msgs, "stop_waiting", lambda *a, **kw: True)
    monkeypatch.setattr(adapter, "terminal_types", lambda *a, **kw: True)
    assert adapter.handle(event, tmp_path, "alpha") == {}


def test_an_ide_shared_by_two_chats_has_no_guessed_mcp_author(tmp_path, monkeypatch):
    from backend.routers import schema_api

    monkeypatch.setattr(schema_api, "process_started", lambda _: None)
    for agent, pids in (("ag-aaaa0001", [11, 99]), ("ag-bbbb0002", [22, 99])):
        (tmp_path / f"{agent}.json").write_text(json.dumps({"agent_id": agent, "pids": pids}))
    selected, _ = schema_api._crumb_by_process(tmp_path, "11,99", antigravity=True)
    assert selected["agent_id"] == "ag-aaaa0001"
    assert schema_api._crumb_by_process(tmp_path, "99", antigravity=True) == (None, "ambiguous")


def _agy_screen(prompt_line: str = "> ", *, width: int = 108, history_width: int = 60,
                footer: str = "Gemini 4 Neon · medium", extra_composer_lines: tuple[str, ...] = ()) -> str:
    hist_rule = "─" * history_width
    frame_rule = "─" * width
    lines = [
        hist_rule,
        "> previous operator question",
        "",
        "○ Thought for 3.2s",
        "Done.",
        frame_rule,
        prompt_line,
        *extra_composer_lines,
        frame_rule,
        footer,
    ]
    return "\n".join(lines)


def test_antigravity_input_state_recognizes_framed_composer_with_history():
    from backend import msgdeliver

    # Empty composer with shorter 60-char history rule above it.
    screen = _agy_screen()
    assert msgdeliver._input_state(screen, "antigravity", cursor_row=6, cursor_column=2) is True
    assert msgdeliver.input_empty(screen, "antigravity", cursor_column=2) is True

    # Whitespace-only draft (e.g. three spaces after "> ", cursor_x=5) is a draft, not empty.
    assert msgdeliver._input_state(_agy_screen(">    "), "antigravity", cursor_row=6, cursor_column=5) is False

    # Same-width rule above an earlier "> " line is ambiguous (indistinguishable from a
    # multiline paste containing a rule and "> "): leave unreadable (None), never empty.
    ambiguous = "\n".join(["─" * 60, "> existing draft", "─" * 60, "> ", "─" * 60])
    assert msgdeliver._input_state(ambiguous, "antigravity", cursor_row=3, cursor_column=2) is None
    narrow = _agy_screen(width=60, history_width=60)
    assert msgdeliver._input_state(narrow, "antigravity", cursor_row=6, cursor_column=2) is None

    # Operator draft on prompt line or continuation line blocks delivery.
    assert msgdeliver._input_state(_agy_screen("> wip draft"), "antigravity", cursor_row=6, cursor_column=11) is False
    multiline = _agy_screen("> ", extra_composer_lines=("second line",))
    assert msgdeliver._input_state(multiline, "antigravity", cursor_row=6, cursor_column=2) is False

    # Dim placeholder is empty only when the cursor is proven at column 2.
    dim_screen = _agy_screen("> \x1b[2mAsk anything\x1b[0m")
    assert msgdeliver._input_state(dim_screen, "antigravity", cursor_row=6, cursor_column=2) is True
    assert msgdeliver._input_state(dim_screen, "antigravity", cursor_row=6, cursor_column=5) is False
    assert msgdeliver._input_state(dim_screen, "antigravity", cursor_row=6, cursor_column=None) is False

    # Missing bottom rule is unreadable (None), never empty.
    unframed = "\n".join(_agy_screen().splitlines()[:-2])
    assert msgdeliver._input_state(unframed, "antigravity") is None


def test_antigravity_check_and_stop_leaves_respect_busy_and_draft(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from backend import msgdeliver, termlib

    agent = "ag-efca28f1"
    sid = "t12345678"
    folder = tmp_path / "projects/alpha/chats" / agent
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({
        "agent_id": agent, "project": "alpha", "tool": "antigravity", "terminal": sid,
    }), encoding="utf-8")

    pane = {
        "id": "%300", "session": "$1", "pid": "12345", "fg": "agy",
        "active": "1", "window_active": "1", "linked": "0", "sync": "0",
        "input_off": "0", "in_mode": "0", "dead": "0",
        "cursor_x": "2", "cursor_y": "6", "width": "108",
        "attached": "1", "clients": "",
    }
    state = {"screen": _agy_screen()}

    monkeypatch.setattr(termlib, "tmux_path", lambda: "/usr/bin/tmux")
    monkeypatch.setattr(termlib, "get", lambda _r, _s: {"id": sid, "backend": "tmux"})
    monkeypatch.setattr(termlib, "operator_editing", lambda _r, _s: False)
    monkeypatch.setattr(msgdeliver, "_pane", lambda _r, _s: pane)
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda _r, _a, _p: "")
    monkeypatch.setattr(msgdeliver, "_clients_owned", lambda _r, _s, _p: True)

    def fake_tmux_read(_root, *args):
        if "-S" in args:
            y = int(args[args.index("-S") + 1])
            tail = "\n".join(state["screen"].splitlines()[y:])
            return SimpleNamespace(returncode=0, stdout=tail)
        return SimpleNamespace(returncode=0, stdout=state["screen"])

    monkeypatch.setattr(termlib, "tmux_read", fake_tmux_read)

    # Idle empty composer: terminal delivery and stop_leaves both succeed.
    assert msgdeliver.check(tmp_path, agent) == (sid, "")
    assert msgdeliver.stop_leaves(tmp_path, agent) == (sid, "")

    # Busy indicator ("esc to cancel") blocks idle_only checks (ping / keep-alive).
    state["screen"] = _agy_screen(footer="esc to cancel                                              Gemini 4 Neon · medium")
    assert msgdeliver._check(tmp_path, agent, idle_only=True)[2] == msgdeliver.WHY_WORKING
    # Non-idle delivery (queuing a message) still sees the empty composer.
    assert msgdeliver.check(tmp_path, agent) == (sid, "")

    # Operator draft defers delivery with WHY_INPUT; stop_leaves defers to terminal; _move_draft leaves it untouched.
    state["screen"] = _agy_screen("> drafting")
    assert msgdeliver.check(tmp_path, agent) == (sid, msgdeliver.WHY_INPUT)
    assert msgdeliver.stop_leaves(tmp_path, agent) == (sid, "")
    assert msgdeliver._move_draft(tmp_path, sid, agent) == (None, None)


def test_preinvocation_surfaces_commands_without_writing_chat_before_jsonl(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".gemini/antigravity-cli/brain" / CONVERSATION / ".system_generated/logs/transcript_full.jsonl"
    path.parent.mkdir(parents=True)
    base = {"conversationId": CONVERSATION, "transcriptPath": str(path), "cwd": str(tmp_path)}

    # Resumed session without SessionStart: PreInvocation emits identity + #now-todo notice,
    # does not repeat on invocationNum > 0, and does not write chat.md ahead of JSONL.
    prompt_text = "###now-todo check delayed mcp startup"
    pre = adapter.handle({**base, "hookEventName": "PreInvocation", "invocationNum": 0,
                          "lastUserInput": f"<USER_REQUEST>{prompt_text}</USER_REQUEST>"}, tmp_path, "alpha")
    msg = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "ag-efca28f1" in msg
    assert "#now-todo" in msg
    assert adapter.handle({**base, "hookEventName": "PreInvocation", "invocationNum": 1,
                           "lastUserInput": prompt_text}, tmp_path, "alpha") == {}

    folder = tmp_path / "projects/alpha/chats/ag-efca28f1"
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta["identity_told"] is True
    assert not (folder / "chat.md").exists()

    # Stop commits the complete turn from transcript_full.jsonl once.
    pair = (
        json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                    "content": f"<USER_REQUEST>{prompt_text}</USER_REQUEST>"}) + "\n"
        + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "noted", "status": "DONE"}) + "\n"
    ).encode()
    path.write_bytes(pair)
    assert adapter.handle({**base, "hookEventName": "Stop"}, tmp_path, "alpha") == {}
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat.count(f"**User**: {prompt_text}") == 1
    assert chat.count("**Agent**: noted") == 1

    # Second turn: #mute silences #now-todo and identity is not repeated.
    muted = adapter.handle({**base, "hookEventName": "PreInvocation", "invocationNum": 0,
                            "lastUserInput": "#mute #now-todo plain text"}, tmp_path, "alpha")
    muted_msg = muted["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "#mute" in muted_msg
    assert "#now-todo" not in muted_msg
    assert "ag-efca28f1" not in muted_msg

    # Plain message with no commands produces no injected step.
    plain = adapter.handle({**base, "hookEventName": "PreInvocation", "invocationNum": 0,
                            "lastUserInput": "just a normal message"}, tmp_path, "alpha")
    assert plain == {}


def test_preinvocation_without_input_emits_identity_once_when_session_start_missed(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    base = {"conversationId": CONVERSATION, "cwd": str(tmp_path), "hookEventName": "PreInvocation", "invocationNum": 0}
    first = adapter.handle(base, tmp_path, "alpha")
    assert "ag-efca28f1" in first["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert adapter.handle(base, tmp_path, "alpha") == {}


@pytest.mark.parametrize("turn1_mode", [
    "normal",
    "delayed_stop",
    "missed_stop",
    "canceled",
    "canceled_missed_stop",
    "consecutive_inputs",
    "consecutive_inputs_mid_stop",
])
def test_every_byte_boundary_and_event_order_matches_transcript_exactly(tmp_path, monkeypatch, turn1_mode):
    """Exhaustive class test: every single byte cut of the full JSONL stream (Q1/A1/Q2/A2
    or canceled Q1/Q2/A2) across PreInvocation, Stop (fullyIdle true/false, USER_CANCELED),
    and missed Stop must match the transcript in exact count and order, and transcript_pos
    must never advance into an incomplete line."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("os.fsync", lambda _fd: None)
    monkeypatch.setattr(adapter.importlib.import_module("claude-code-capture"), "write_breadcrumb", lambda *a, **kw: None)
    capture_mod = adapter.sys.modules["capture"]
    monkeypatch.setattr(capture_mod, "_git", lambda *a, **kw: "")

    def row(kind: str, text: str) -> bytes:
        if kind == "user":
            return (json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                                "content": f"<USER_REQUEST>{text}</USER_REQUEST>"}) + "\n").encode()
        return (json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE",
                            "content": text, "status": "DONE"}) + "\n").encode()

    q1, a1, q2, a2 = row("user", "Q1"), row("agent", "A1"), row("user", "Q2"), row("agent", "A2")
    has_a1 = turn1_mode in ("normal", "delayed_stop", "missed_stop")
    full = q1 + (a1 if has_a1 else b"") + q2 + a2
    valid_boundaries = {0} | {i + 1 for i, b in enumerate(full) if b == ord("\n")}

    # Test every single byte boundary in the full stream (including inside Q1, A1, Q2, A2).
    for cut in range(len(full) + 1):
        root = tmp_path / f"cut_{cut}"
        monkeypatch.setattr(Path, "home", lambda r=root: r)
        path = root / ".gemini/antigravity-cli/brain" / CONVERSATION / ".system_generated/logs/transcript_full.jsonl"
        path.parent.mkdir(parents=True)
        base = {"conversationId": CONVERSATION, "transcriptPath": str(path), "cwd": str(root)}
        folder = root / "projects/alpha/chats/ag-efca28f1"

        # PreInvocation(Q1) before any bytes or with an early prefix.
        pre1_cut = min(cut, len(q1) // 2)
        if pre1_cut:
            path.write_bytes(full[:pre1_cut])
        adapter.handle({**base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": "Q1"}, root, "alpha")

        # Optional Stop after turn 1 at cut (which may be mid-Q1, mid-A1, mid-Q2, or complete).
        path.write_bytes(full[:cut])
        if turn1_mode in ("normal", "consecutive_inputs_mid_stop"):
            adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, root, "alpha")
        elif turn1_mode == "delayed_stop":
            adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": False}, root, "alpha")
        elif turn1_mode == "canceled":
            adapter.handle(
                {**base, "hookEventName": "Stop", "fullyIdle": True, "terminationReason": "USER_CANCELED"},
                root, "alpha",
            )

        # PreInvocation(Q2) at the exact byte cut.
        adapter.handle({**base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": "Q2"}, root, "alpha")
        meta_mid = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        pos_mid = (meta_mid.get("transcript_pos") or {}).get("pos", 0)
        assert pos_mid in valid_boundaries and pos_mid <= cut

        # Complete stream and run Stop twice (including idempotent retry).
        path.write_bytes(full)
        assert adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, root, "alpha") == {}
        assert adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, root, "alpha") == {}

        chat = (folder / "chat.md").read_text(encoding="utf-8")
        assert chat.count("**Agent**: A2") == 1, f"cut={cut}"
        if has_a1:
            assert chat.count("**User**: Q1") == 1, f"cut={cut}"
            assert chat.count("**User**: Q2") == 1, f"cut={cut}"
            assert chat.count("**Agent**: A1") == 1, f"cut={cut}"
            assert chat.index("**User**: Q1") < chat.index("**Agent**: A1") < chat.index("**User**: Q2") < chat.index("**Agent**: A2")
        else:
            assert chat.count("**User**: Q1") == 1, f"cut={cut}"
            assert chat.count("Q2") == 1, f"cut={cut}"
            assert chat.count("**Agent**: A1") == 0, f"cut={cut}"
            assert chat.index("**User**: Q1") < chat.index("Q2") < chat.index("**Agent**: A2")
        turns = [json.loads(line) for line in (folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        if has_a1:
            assert [t["turn"] for t in turns] == [1, 2], f"cut={cut}"
        elif turn1_mode in ("consecutive_inputs", "consecutive_inputs_mid_stop"):
            assert [t["turn"] for t in turns] == [1], f"cut={cut}"
            assert "(reply not in transcript)" not in chat, f"cut={cut}"
        else:
            # Canceled Q1 opened by Stop(USER_CANCELED) stays 2 turns; without that Stop it merges into 1.
            assert [t["turn"] for t in turns] in ([1], [1, 2]), f"cut={cut}"
        meta_end = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        assert meta_end["transcript_pos"]["pos"] == len(full)


def test_single_final_canceled_turn_recorded_once_and_pairs_with_late_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".gemini/antigravity-cli/brain" / CONVERSATION / ".system_generated/logs/transcript_full.jsonl"
    path.parent.mkdir(parents=True)
    base = {"conversationId": CONVERSATION, "transcriptPath": str(path), "cwd": str(tmp_path)}
    folder = tmp_path / "projects/alpha/chats/ag-efca28f1"

    q1 = (json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                      "content": "<USER_REQUEST>Q1</USER_REQUEST>"}) + "\n").encode()
    a1 = (json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE",
                      "content": "A1", "status": "DONE"}) + "\n").encode()

    # Single final canceled turn with no Q2: recorded once in chat.md even across repeated Stops.
    adapter.handle({**base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": "Q1"}, tmp_path, "alpha")
    path.write_bytes(q1)
    stop_cancel = {**base, "hookEventName": "Stop", "fullyIdle": True, "terminationReason": "USER_CANCELED"}
    assert adapter.handle(stop_cancel, tmp_path, "alpha") == {}
    assert adapter.handle(stop_cancel, tmp_path, "alpha") == {}
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat.count("**User**: Q1") == 1

    # If a late answer eventually arrives for Q1, it pairs with the same turn without duplicating Q1.
    path.write_bytes(q1 + a1)
    assert adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, tmp_path, "alpha") == {}
    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert chat.count("**User**: Q1") == 1
    assert chat.count("**Agent**: A1") == 1
    assert chat.index("**User**: Q1") < chat.index("**Agent**: A1")
    turns = [json.loads(line) for line in (folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [t["turn"] for t in turns] == [1]


def test_consecutive_user_inputs_merge_and_preserve_created_at_timestamps(tmp_path, monkeypatch):
    from datetime import datetime

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".gemini/antigravity-cli/brain" / CONVERSATION / ".system_generated/logs/transcript_full.jsonl"
    path.parent.mkdir(parents=True)
    base = {"conversationId": CONVERSATION, "transcriptPath": str(path), "cwd": str(tmp_path)}
    folder = tmp_path / "projects/alpha/chats/ag-efca28f1"

    def local_dt(utc: str) -> datetime:
        return datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)

    def local(utc: str) -> str:
        return local_dt(utc).strftime("%Y-%m-%dT%H:%M:%S")

    # First USER_INPUT omits created_at; second supplies 2026-12-08T01:00:00Z (prompt_at = prompt_at or at).
    rows = [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT",
         "content": "<USER_REQUEST>first part</USER_REQUEST>"},
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-08T01:00:00Z",
         "content": "<USER_REQUEST>second part</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-08T01:01:30Z",
         "content": "combined answer"},
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-08T02:00:00Z",
         "content": "<USER_REQUEST>later question</USER_REQUEST>"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-08T02:02:45Z",
         "content": "later answer"},
    ]
    path.write_bytes("".join(json.dumps(r) + "\n" for r in rows).encode())
    assert adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, tmp_path, "alpha") == {}

    chat = (folder / "chat.md").read_text(encoding="utf-8")
    assert "(reply not in transcript)" not in chat
    assert chat.count("first part") == 1
    assert chat.count("second part") == 1
    assert chat.count("**Agent**: combined answer") == 1
    assert chat.count("**User**: later question") == 1
    assert chat.count("**Agent**: later answer") == 1
    assert (chat.index("first part") < chat.index("second part")
            < chat.index("**Agent**: combined answer") < chat.index("**User**: later question")
            < chat.index("**Agent**: later answer"))

    turns = [json.loads(line) for line in (folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [t["turn"] for t in turns] == [1, 2]
    assert turns[0]["start"] == local("2026-12-08T01:00:00Z")
    assert turns[0]["end"] == local("2026-12-08T01:01:30Z")
    assert turns[1]["start"] == local("2026-12-08T02:00:00Z")
    assert turns[1]["end"] == local("2026-12-08T02:02:45Z")

    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    t1_dt, t2_dt = local_dt("2026-12-08T01:00:00Z"), local_dt("2026-12-08T02:00:00Z")
    assert meta["created_date"] == f"{t1_dt:%y%m-%d}"
    assert meta["turns"][0][1] == pytest.approx(t1_dt.timestamp(), abs=1.0)
    assert meta["turns"][1][1] == pytest.approx(t2_dt.timestamp(), abs=1.0)
    assert meta["turns"][1][1] - meta["turns"][0][1] == pytest.approx(3600.0, abs=1.0)
    assert meta["usage_from_t"] <= t1_dt.timestamp()

    # An unanswered USER_CANCELED turn preserves its created_at in meta["last_active"].
    canceled_row = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-08T03:00:00Z",
                    "content": "<USER_REQUEST>aborted</USER_REQUEST>"}
    with path.open("ab") as stream:
        stream.write((json.dumps(canceled_row) + "\n").encode())
    assert adapter.handle(
        {**base, "hookEventName": "Stop", "fullyIdle": True, "terminationReason": "USER_CANCELED"},
        tmp_path, "alpha",
    ) == {}
    meta_after = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta_after["last_active"] == local("2026-12-08T03:00:00Z")


def test_antigravity_dst_transitions_keep_exact_utc_epochs(tmp_path, monkeypatch):
    """DST fall-back (repeated local hour) and spring-forward (skipped local hour)
    keep exact, strictly increasing UTC epochs in meta['turns'] and usage_from_t."""
    import time
    from datetime import datetime

    if not hasattr(time, "tzset"):
        pytest.skip("Windows: a process cannot set its own time zone (no time.tzset)")

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".gemini/antigravity-cli/brain" / CONVERSATION / ".system_generated/logs/transcript_full.jsonl"
    path.parent.mkdir(parents=True)
    # Australia/Melbourne:
    # - Fall-back 2026-04-05 (UTC+11 -> UTC+10): 15:30Z and 16:30Z are both 02:30 local.
    # - Spring-forward 2026-10-04 (UTC+10 -> UTC+11): 15:30Z is 01:30 local, 16:30Z is 03:30 local.
    stamps = [
        ("2026-04-04T15:30:00Z", "2026-04-04T15:35:00Z", "2026-04-05T02:30:00", "2026-04-05T02:35:00"),
        ("2026-04-04T16:30:00Z", "2026-04-04T16:35:00Z", "2026-04-05T02:30:00", "2026-04-05T02:35:00"),
        ("2026-04-05T02:45:00+10:00", "2026-04-05T02:50:00+10:00", "2026-04-05T02:45:00", "2026-04-05T02:50:00"),
        ("2026-10-03T15:30:00Z", "2026-10-03T15:59:00Z", "2026-10-04T01:30:00", "2026-10-04T01:59:00"),
        ("2026-10-03T16:30:00Z", "2026-10-03T16:35:00Z", "2026-10-04T03:30:00", "2026-10-04T03:35:00"),
    ]
    rows = []
    for idx, (u_at, m_at, _u_local, _m_local) in enumerate(stamps, 1):
        rows.append({"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": u_at,
                     "content": f"<USER_REQUEST>q{idx}</USER_REQUEST>"})
        rows.append({"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": m_at,
                     "content": f"a{idx}", "status": "DONE"})
    path.write_bytes(b"".join((json.dumps(r) + "\n").encode() for r in rows))

    base = {"conversationId": CONVERSATION, "transcriptPath": str(path), "cwd": str(tmp_path)}
    try:
        with monkeypatch.context() as zone:
            zone.setenv("TZ", "Australia/Melbourne")
            time.tzset()
            assert adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, tmp_path, "alpha") == {}
    finally:
        time.tzset()

    folder = tmp_path / "projects/alpha/chats" / ("ag-" + CONVERSATION[:8])
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    turns = [json.loads(line) for line in (folder / "turns.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]

    expected_epochs = [datetime.fromisoformat(u_at.replace("Z", "+00:00")).timestamp() for u_at, *_ in stamps]
    actual_epochs = [entry[1] for entry in meta["turns"]]
    assert actual_epochs == [1775316600.0, 1775320200.0, 1775321100.0, 1791041400.0, 1791045000.0]
    assert actual_epochs == expected_epochs
    assert all(a < b for a, b in zip(actual_epochs, actual_epochs[1:]))
    assert meta["usage_from_t"] == pytest.approx(expected_epochs[0] - adapter.shared.HISTORY_SLACK_S)
    assert meta["created_date"] == "2604-05"
    assert [(t["start"], t["end"]) for t in turns] == [(u_l, m_l) for _, _, u_l, m_l in stamps]
