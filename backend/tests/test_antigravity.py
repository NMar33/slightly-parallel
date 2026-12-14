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

    # Busy indicator ("esc to cancel") defers both idle_only and normal checks with WHY_WORKING (tk_91e72c49).
    state["screen"] = _agy_screen(footer="esc to cancel                                              Gemini 4 Neon · medium")
    assert msgdeliver._check(tmp_path, agent, idle_only=True)[2] == msgdeliver.WHY_WORKING
    assert msgdeliver.check(tmp_path, agent) == (sid, msgdeliver.WHY_WORKING)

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


def test_agy_now_midturn_writes_card_and_stop_commits_without_duplicate(tmp_path, monkeypatch):
    """Live agy 1.5.27 PreInvocation/BeforeAgent payload: #now and #now-todo create
    their board cards mid-turn before chat.md is written, chat.md matches on Stop,
    and nowlib.adopt creates no duplicate; non-operator and SP-message prompts are
    rejected by the same rule as chat.md (tk_9de24ead)."""
    from fastapi.testclient import TestClient
    from backend import msgledger, nowlib
    from backend.server import create_app

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    data_root = tmp_path / "data"
    (data_root / "projects" / "alpha").mkdir(parents=True)
    (data_root / "now.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")

    transcript = (
        tmp_path / ".gemini/antigravity-cli/brain" / CONVERSATION
        / ".system_generated/logs/transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    agent = "ag-" + CONVERSATION[:8]
    folder = data_root / "projects/alpha/chats" / agent
    base = {
        "conversationId": CONVERSATION,
        "transcriptPath": "~/" + transcript.relative_to(tmp_path).as_posix(),
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
    }

    with TestClient(create_app(data_root=data_root, watch=False)) as client:
        store = client.app.state.store

        # Turn 1: live agy 1.5.27 SessionStart + PreInvocation(invocationNum=0) with #now
        # before chat.md exists at all.
        turn1_text = "#now fix delayed #now handling in Antigravity"
        adapter.handle({**base, "hookEventName": "SessionStart"}, data_root, "alpha")
        pre1 = adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0, "initialNumSteps": 1,
            "lastUserInput": f"<USER_REQUEST>\n{turn1_text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>",
        }, data_root, "alpha")
        assert "#now" in pre1["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert not (folder / "chat.md").exists()

        # Mid-turn 1: agent writes the #now card (status="doing") — succeeds 201, NOT 422!
        r1 = client.post("/api/tasks", json={
            "created_date": "2612-11", "created_time": "02:30", "project": "alpha",
            "agent_id": agent, "title": "Fix mid-turn #now in Antigravity", "tags": "ag_bug",
            "status": "doing",
        })
        assert r1.status_code == 201, r1.text
        card1 = r1.json()
        assert card1["metadata"]["status"] == "doing"
        assert card1["metadata"]["id"] == nowlib.task_id_for(agent, 1)
        assert card1["description"].strip() == turn1_text

        # A follow-up finding task written mid-turn 1 after the #now card lands in `agent`.
        r_extra = client.post("/api/tasks", json={
            "created_date": "2612-11", "created_time": "02:31", "project": "alpha",
            "agent_id": agent, "title": "Follow-up cleanup", "description": "detail",
            "tags": "ag_idea", "status": "agent",
        })
        assert r_extra.status_code == 201, r_extra.text
        assert r_extra.json()["metadata"]["status"] == "agent"

        # End of Turn 1: Stop commits Turn 1 to chat.md and clears inflight_prompt.
        t1_rows = (
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                        "content": f"<USER_REQUEST>\n{turn1_text}\n</USER_REQUEST>"}) + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE",
                          "content": "Card created.", "status": "DONE"}) + "\n"
        ).encode()
        transcript.write_bytes(t1_rows)
        assert adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha") == {}
        meta1 = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        assert "inflight_prompt" not in meta1
        chat1 = (folder / "chat.md").read_text(encoding="utf-8")
        assert chat1.count(f"**User**: {turn1_text}") == 1

        # Rebuild + nowlib.adopt: sees the agent's Turn 1 card and writes ZERO duplicate.
        store.rebuild()
        assert nowlib.adopt(store) == []
        doing_cards = [t for t in client.get("/api/tasks?project=alpha").json()["tasks"] if t["status"] == "doing"]
        assert [t["id"] for t in doing_cards] == [card1["metadata"]["id"]]

        # Turn 2: BeforeAgent payload with #now-todo while chat.md only has Turn 1.
        turn2_text = "#now-todo check IDE hook payload"
        pre2 = adapter.handle({
            **base, "hookEventName": "BeforeAgent", "prompt": turn2_text,
        }, data_root, "alpha")
        assert "#now-todo" in pre2["injectSteps"][0]["systemMessage"]["systemMessage"]
        r2 = client.post("/api/tasks", json={
            "created_date": "2612-11", "created_time": "02:35", "project": "alpha",
            "agent_id": agent, "title": "Check IDE hook payload", "tags": "ag_idea",
            "status": "todo",
        })
        assert r2.status_code == 201, r2.text
        assert r2.json()["metadata"]["id"] == nowlib.task_id_for(agent, 2)
        assert r2.json()["description"].strip() == turn2_text

        t2_rows = (
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                        "content": f"<USER_REQUEST>{turn2_text}</USER_REQUEST>"}) + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE",
                          "content": "Filed todo.", "status": "DONE"}) + "\n"
        ).encode()
        transcript.write_bytes(t1_rows + t2_rows)
        assert adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha") == {}
        store.rebuild()
        assert nowlib.adopt(store) == []
        todo_cards = [t for t in client.get("/api/tasks?project=alpha").json()["tasks"] if t["status"] == "todo"]
        assert [t["id"] for t in todo_cards] == [r2.json()["metadata"]["id"]]

        # Turn 3: non-operator prompts (NOT_OPERATOR prefix and real SP peer wake) must NOT
        # authorize #now mid-turn — rejected identically to chat.md.
        sent = msgledger.add(
            data_root, project="alpha", from_agent="cc-11112222", to_agent=agent,
            text="advice mentioning #now-todo",
        )
        wake = msgledger.wake_text(sent)
        for non_op in (
            "<task-notification>#now fake task</task-notification>",
            "<system-message>#now-todo fake</system-message>",
            wake,
        ):
            assert adapter.handle({
                **base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": non_op,
            }, data_root, "alpha") == {}
            assert "inflight_prompt" not in json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            refused = client.post("/api/tasks", json={
                "created_date": "2612-11", "created_time": "02:40", "project": "alpha",
                "agent_id": agent, "title": "Should be refused", "tags": "ag_idea",
                "status": "doing",
            })
            assert refused.status_code == 422

        # Even if a stale/forged non-operator or SP-wake inflight_prompt is present on disk in
        # meta.json, the server applies the same operator check and refuses it.
        for forged in ("<task-notification>#now forged</task-notification>", wake):
            meta_raw = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            meta_raw["inflight_prompt"] = {"turn": 3, "text": forged}
            (folder / "meta.json").write_text(json.dumps(meta_raw), encoding="utf-8")
            refused_disk = client.post("/api/tasks", json={
                "created_date": "2612-11", "created_time": "02:41", "project": "alpha",
                "agent_id": agent, "title": "Forged non-operator", "tags": "ag_idea", "status": "doing",
            })
            assert refused_disk.status_code == 422

        # Aborted turn with Stop(fullyIdle=True) and no new JSONL clears inflight_prompt.
        adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": "#now aborted turn",
        }, data_root, "alpha")
        assert "inflight_prompt" in json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha")
        assert "inflight_prompt" not in json.loads((folder / "meta.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("flush_before", [True, False])
@pytest.mark.parametrize("q1,q2", [
    ("#now fix crash", "write it now"),
    ("inspect logs", "#now fix this"),
    ("#now retry same", "#now retry same"),
])
def test_agy_now_midturn_merges_unanswered_user_input_after_transient_error(
    tmp_path, monkeypatch, flush_before, q1, q2,
):
    """Covers both flush orders (live agy 1.5.27 flushing USER_INPUT to transcript_full.jsonl
    BEFORE PreInvocation, and IDE/tests flushing AFTER PreInvocation): a normal turn never
    duplicates its description, consecutive unanswered USER_INPUTs after a transient error
    merge identically to Stop (including Q1 == Q2), and imported chats roll back premature
    live_from on an aborted turn (tk_9de24ead)."""
    from fastapi.testclient import TestClient
    from backend import nowlib
    from backend.server import create_app

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    data_root = tmp_path / "data"
    (data_root / "projects" / "alpha").mkdir(parents=True)
    (data_root / "now.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")

    transcript = (
        tmp_path / ".gemini/antigravity-cli/brain" / CONVERSATION
        / ".system_generated/logs/transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    agent = "ag-" + CONVERSATION[:8]
    folder = data_root / "projects/alpha/chats" / agent
    base = {
        "conversationId": CONVERSATION,
        "transcriptPath": "~/" + transcript.relative_to(tmp_path).as_posix(),
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
    }

    with TestClient(create_app(data_root=data_root, watch=False)) as client:
        store = client.app.state.store
        adapter.handle({**base, "hookEventName": "SessionStart"}, data_root, "alpha")
        # Simulate an imported chat to also verify live_from rollback on aborted turn.
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        meta["capture"] = "import"
        (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

        q1_row = (json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                              "content": f"<USER_REQUEST>{q1}</USER_REQUEST>"}) + "\n").encode()
        if flush_before:
            transcript.write_bytes(q1_row)
        adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0,
            "lastUserInput": f"<USER_REQUEST>{q1}</USER_REQUEST>",
        }, data_root, "alpha")
        meta_mid1 = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        assert meta_mid1.get("live_from") == 1
        # Single normal turn must NEVER duplicate q1 even when already flushed before PreInvocation.
        assert meta_mid1["inflight_prompt"]["text"] == q1

        if not flush_before:
            transcript.write_bytes(q1_row)
        # Transient API error: Stop does not write chat.md, clears inflight_prompt, rolls back live_from.
        adapter.handle({
            **base, "hookEventName": "Stop", "fullyIdle": True, "terminationReason": "ERROR",
        }, data_root, "alpha")
        meta_after_err = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        assert "inflight_prompt" not in meta_after_err
        assert "live_from" not in meta_after_err
        assert not (folder / "chat.md").exists()

        q2_row = (json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                              "content": f"<USER_REQUEST>{q2}</USER_REQUEST>"}) + "\n").encode()
        if flush_before:
            transcript.write_bytes(q1_row + q2_row)
        # Operator sends follow-up Q2: PreInvocation merges unanswered Q1 + Q2 without duplicating Q2.
        pre2 = adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0,
            "lastUserInput": f"<USER_REQUEST>{q2}</USER_REQUEST>",
        }, data_root, "alpha")
        assert "#now" in pre2["injectSteps"][0]["systemMessage"]["systemMessage"]

        expected_desc = f"{q1}\n\n{q2}"
        r = client.post("/api/tasks", json={
            "created_date": "2612-13", "created_time": "12:15", "project": "alpha",
            "agent_id": agent, "title": "Merged mid-turn #now", "tags": "ag_bug",
            "status": "doing",
        })
        assert r.status_code == 201, r.text
        card = r.json()
        assert card["metadata"]["id"] == nowlib.task_id_for(agent, 1)
        assert card["description"].strip() == expected_desc

        a2_row = (json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE",
                              "content": "Done.", "status": "DONE"}) + "\n").encode()
        transcript.write_bytes(q1_row + q2_row + a2_row)
        adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha")
        meta_done = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        assert "inflight_prompt" not in meta_done
        assert "unanswered_pos" not in meta_done
        store.rebuild()
        assert nowlib.adopt(store) == []
        doing = [t for t in client.get("/api/tasks?project=alpha").json()["tasks"] if t["status"] == "doing"]
        assert [t["id"] for t in doing] == [card["metadata"]["id"]]


def test_agy_now_midturn_matches_open_turn_sp_marker_classification(tmp_path, monkeypatch):
    """preview_operator_prompt mirrors capture.open_turn across stacked wakes,
    quoted read/hook/landed markers, stray markers with/without operator text,
    non-late vs late terminal wakes, and pending message-receipts (tk_9de24ead)."""
    from fastapi.testclient import TestClient
    from backend import msgledger, nowlib
    from backend.server import create_app

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    data_root = tmp_path / "data"
    (data_root / "projects" / "alpha").mkdir(parents=True)
    (data_root / "now.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")

    transcript = (
        tmp_path / ".gemini/antigravity-cli/brain" / CONVERSATION
        / ".system_generated/logs/transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    agent = "ag-" + CONVERSATION[:8]
    folder = data_root / "projects/alpha/chats" / agent
    base = {
        "conversationId": CONVERSATION,
        "transcriptPath": "~/" + transcript.relative_to(tmp_path).as_posix(),
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
    }

    with TestClient(create_app(data_root=data_root, watch=False)) as client:
        store = client.app.state.store
        adapter.handle({**base, "hookEventName": "SessionStart"}, data_root, "alpha")

        # 2(a): Stacked pure wakes and stacked wakes + legacy peer message with #now-todo
        # must NEVER write inflight_prompt, advance live_from, claim inbox, or allow POST /api/tasks.
        m1 = msgledger.add(data_root, project="alpha", from_agent="cc-11112222", to_agent=agent, text="first")
        m2 = msgledger.add(data_root, project="alpha", from_agent="cc-11112222", to_agent=agent, text="second")
        m3 = msgledger.add(data_root, project="alpha", from_agent="cc-11112222", to_agent=agent, text="third")
        for mid in (m1["id"], m2["id"]):
            msgledger.claim_terminal(data_root, mid, "term_1", state="sending")
            msgledger.finish_terminal(data_root, mid, sent=True)
        w1, w2 = msgledger.wake_text(m1), msgledger.wake_text(m2)
        legacy_m3 = f"{msgledger.marker('cc-11112222', m3['id'])} advice mentioning #now-todo"

        for batch_prompt in (f"{w1}\n{w2}", f"{w1}\n{w2}\n{legacy_m3}"):
            assert adapter.handle({
                **base, "hookEventName": "PreInvocation", "invocationNum": 0,
                "lastUserInput": batch_prompt,
            }, data_root, "alpha") == {}
            assert "inflight_prompt" not in json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            refused = client.post("/api/tasks", json={
                "created_date": "2612-13", "created_time": "12:20", "project": "alpha",
                "agent_id": agent, "title": "Stacked wake must fail", "tags": "ag_idea", "status": "todo",
            })
            assert refused.status_code == 422

        # 2(b): Quoted already-delivered (inbox) marker + operator #now-todo IS operator text;
        # stray marker alone is rejected, while stray marker + operator #now-todo IS operator text.
        m_old = msgledger.add(data_root, project="alpha", from_agent="cc-11112222", to_agent=agent, text="old")
        msgledger.inbox(data_root, agent)  # delivers m_old via inbox
        quoted_prompt = f"{msgledger.marker('cc-11112222', m_old['id'])} why failed? #now-todo check quoted"
        pre_q = adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0,
            "lastUserInput": quoted_prompt,
        }, data_root, "alpha")
        assert "#now-todo" in pre_q["injectSteps"][0]["systemMessage"]["systemMessage"]
        r_q = client.post("/api/tasks", json={
            "created_date": "2612-13", "created_time": "12:21", "project": "alpha",
            "agent_id": agent, "title": "Quoted marker task", "tags": "ag_idea", "status": "todo",
        })
        assert r_q.status_code == 201, r_q.text
        assert r_q.json()["description"].strip() == quoted_prompt
        raw_log = (
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": quoted_prompt}) + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ok", "status": "DONE"}) + "\n"
        ).encode()
        transcript.write_bytes(raw_log)
        adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha")
        store.rebuild()
        assert nowlib.adopt(store) == []

        # Stray marker addressed to another agent: alone -> rejected, with operator #now-todo -> accepted.
        m_other = msgledger.add(data_root, project="alpha", from_agent="cc-11112222", to_agent="cc-99999999", text="other")
        msgledger.claim_terminal(data_root, m_other["id"], "term_2", state="sending")
        msgledger.finish_terminal(data_root, m_other["id"], sent=True)
        w_other = msgledger.wake_text(m_other)
        assert adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": w_other,
        }, data_root, "alpha") == {}
        stray_with_op = f"{w_other}\n#now-todo track stray"
        pre_s = adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": stray_with_op,
        }, data_root, "alpha")
        assert "#now-todo" in pre_s["injectSteps"][0]["systemMessage"]["systemMessage"]
        r_s = client.post("/api/tasks", json={
            "created_date": "2612-13", "created_time": "12:22", "project": "alpha",
            "agent_id": agent, "title": "Stray plus operator", "tags": "ag_idea", "status": "todo",
        })
        assert r_s.status_code == 201, r_s.text
        assert r_s.json()["description"].strip() == stray_with_op
        raw_log += (
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": stray_with_op}) + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ok", "status": "DONE"}) + "\n"
        ).encode()
        transcript.write_bytes(raw_log)
        adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha")
        store.rebuild()
        assert nowlib.adopt(store) == []

        # 2(c): Non-late terminal wake + operator #now keeps wake in description (matches chat.md);
        # late uncertain wake (delivered via inbox) + operator #now strips wake (matches strip_late_notice).
        m_norm = msgledger.add(data_root, project="alpha", from_agent="cc-11112222", to_agent=agent, text="norm")
        msgledger.claim_terminal(data_root, m_norm["id"], "term_3", state="sending")
        msgledger.finish_terminal(data_root, m_norm["id"], sent=True)
        norm_prompt = f"{msgledger.wake_text(m_norm)}\n#now fix X"
        pre_n = adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": norm_prompt,
        }, data_root, "alpha")
        assert "#now" in pre_n["injectSteps"][0]["systemMessage"]["systemMessage"]
        r_n = client.post("/api/tasks", json={
            "created_date": "2612-13", "created_time": "12:23", "project": "alpha",
            "agent_id": agent, "title": "Non-late wake with #now", "tags": "ag_bug", "status": "doing",
        })
        assert r_n.status_code == 201, r_n.text
        assert r_n.json()["description"].strip() == norm_prompt
        raw_log += (
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": norm_prompt}) + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ok", "status": "DONE"}) + "\n"
        ).encode()
        transcript.write_bytes(raw_log)
        adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha")
        store.rebuild()
        assert nowlib.adopt(store) == []

        m_late = msgledger.add(data_root, project="alpha", from_agent="cc-11112222", to_agent=agent, text="late")
        msgledger.claim_terminal(data_root, m_late["id"], "term_4", state="sending")
        msgledger.finish_terminal(data_root, m_late["id"], sent=False, untouched=False)  # -> uncertain
        msgledger.inbox(data_root, agent)  # delivered via inbox while uncertain -> late notice
        late_prompt = f"{msgledger.wake_text(m_late)}\n#now-todo fix Y"
        pre_l = adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": late_prompt,
        }, data_root, "alpha")
        assert "#now-todo" in pre_l["injectSteps"][0]["systemMessage"]["systemMessage"]
        r_l = client.post("/api/tasks", json={
            "created_date": "2612-13", "created_time": "12:24", "project": "alpha",
            "agent_id": agent, "title": "Late wake stripped", "tags": "ag_idea", "status": "todo",
        })
        assert r_l.status_code == 201, r_l.text
        assert r_l.json()["description"].strip() == "#now-todo fix Y"
        raw_log += (
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": late_prompt}) + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ok", "status": "DONE"}) + "\n"
        ).encode()
        transcript.write_bytes(raw_log)
        adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha")
        store.rebuild()
        assert nowlib.adopt(store) == []

        # Pending folder/message-receipts (unreconciled hook delivery) is overlaid read-only
        # so quoting that marker with #now-todo is recognized as operator text mid-turn.
        m_rcpt = msgledger.add(data_root, project="alpha", from_agent="cc-11112222", to_agent=agent, text="rcpt")
        rcpt_dir = folder / "message-receipts"
        rcpt_dir.mkdir(exist_ok=True)
        (rcpt_dir / "0001-hook.json").write_text(json.dumps({
            "id": m_rcpt["id"],
            "attempt": 0,
            "kind": "hook",
            "changes": {"delivered_via": "hook", "delivered_at": "2026-12-13T12:25:00"},
        }), encoding="utf-8")
        rcpt_prompt = f"{msgledger.marker('cc-11112222', m_rcpt['id'])} see above #now-todo check receipt"
        pre_r = adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": rcpt_prompt,
        }, data_root, "alpha")
        assert "#now-todo" in pre_r["injectSteps"][0]["systemMessage"]["systemMessage"]
        r_r = client.post("/api/tasks", json={
            "created_date": "2612-13", "created_time": "12:25", "project": "alpha",
            "agent_id": agent, "title": "Receipt overlaid quoted marker", "tags": "ag_idea", "status": "todo",
        })
        assert r_r.status_code == 201, r_r.text
        assert r_r.json()["description"].strip() == rcpt_prompt


@pytest.mark.parametrize("flush_before", [True, False])
@pytest.mark.parametrize("repeat_event", ["PreInvocation", "BeforeAgent"])
def test_agy_now_midturn_repeated_signals_and_consecutive_turns(
    tmp_path, monkeypatch, flush_before, repeat_event,
):
    """Repeating PreInvocation(0) or BeforeAgent x1/x2/x3 on the same turn
    (whether USER_INPUT flushed before x1 or between signals) must keep
    inflight_prompt and the #now card description equal to T, matching chat.md;
    two consecutive turns produce two separate cards (tk_9de24ead)."""
    from fastapi.testclient import TestClient
    from backend import nowlib
    from backend.server import create_app

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    data_root = tmp_path / "data"
    (data_root / "projects" / "alpha").mkdir(parents=True)
    (data_root / "now.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")

    transcript = (
        tmp_path / ".gemini/antigravity-cli/brain" / CONVERSATION
        / ".system_generated/logs/transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    agent = "ag-" + CONVERSATION[:8]
    folder = data_root / "projects/alpha/chats" / agent
    base = {
        "conversationId": CONVERSATION,
        "transcriptPath": "~/" + transcript.relative_to(tmp_path).as_posix(),
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
    }

    def signal(ev_name: str, text: str) -> dict:
        if ev_name == "BeforeAgent":
            return adapter.handle({**base, "hookEventName": "BeforeAgent", "prompt": text}, data_root, "alpha")
        return adapter.handle({
            **base, "hookEventName": "PreInvocation", "invocationNum": 0,
            "lastUserInput": f"<USER_REQUEST>{text}</USER_REQUEST>",
        }, data_root, "alpha")

    with TestClient(create_app(data_root=data_root, watch=False)) as client:
        store = client.app.state.store
        adapter.handle({**base, "hookEventName": "SessionStart"}, data_root, "alpha")

        t1 = "#now fix delayed handling"
        u1 = (json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                          "content": f"<USER_REQUEST>{t1}</USER_REQUEST>"}) + "\n").encode()
        a1 = (json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE",
                          "content": "First done.", "status": "DONE"}) + "\n").encode()

        if flush_before:
            transcript.write_bytes(u1)

        # Signal x1, x2 (possibly after mid-turn flush), and x3: description stays T.
        signal("PreInvocation", t1)
        assert json.loads((folder / "meta.json").read_text(encoding="utf-8"))["inflight_prompt"]["text"] == t1
        if not flush_before:
            transcript.write_bytes(u1)
        signal(repeat_event, t1)
        assert json.loads((folder / "meta.json").read_text(encoding="utf-8"))["inflight_prompt"]["text"] == t1
        signal("PreInvocation", t1)
        assert json.loads((folder / "meta.json").read_text(encoding="utf-8"))["inflight_prompt"]["text"] == t1

        r1 = client.post("/api/tasks", json={
            "created_date": "2612-14", "created_time": "12:30", "project": "alpha",
            "agent_id": agent, "title": "First mid-turn task", "tags": "ag_bug", "status": "doing",
        })
        assert r1.status_code == 201, r1.text
        c1 = r1.json()
        assert c1["description"].strip() == t1

        transcript.write_bytes(u1 + a1)
        adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha")
        store.rebuild()
        assert nowlib.adopt(store) == []
        chat1 = (folder / "chat.md").read_text(encoding="utf-8")
        assert chat1.count(f"**User**: {t1}") == 1

        # Turn 2: a second, different operator prompt (also signalled x2) creates a second card.
        t2 = "#now-todo follow-up check"
        u2 = (json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT",
                          "content": f"<USER_REQUEST>{t2}</USER_REQUEST>"}) + "\n").encode()
        a2 = (json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE",
                          "content": "Second done.", "status": "DONE"}) + "\n").encode()

        if flush_before:
            transcript.write_bytes(u1 + a1 + u2)
        signal("PreInvocation", t2)
        if not flush_before:
            transcript.write_bytes(u1 + a1 + u2)
        signal(repeat_event, t2)
        assert json.loads((folder / "meta.json").read_text(encoding="utf-8"))["inflight_prompt"]["text"] == t2

        r2 = client.post("/api/tasks", json={
            "created_date": "2612-14", "created_time": "12:31", "project": "alpha",
            "agent_id": agent, "title": "Second mid-turn task", "tags": "ag_idea", "status": "todo",
        })
        assert r2.status_code == 201, r2.text
        c2 = r2.json()
        assert c2["description"].strip() == t2
        assert c2["metadata"]["id"] != c1["metadata"]["id"]

        transcript.write_bytes(u1 + a1 + u2 + a2)
        adapter.handle({**base, "hookEventName": "Stop", "fullyIdle": True}, data_root, "alpha")
        store.rebuild()
        assert nowlib.adopt(store) == []

        tasks = client.get("/api/tasks?project=alpha").json()["tasks"]
        by_id = {t["id"]: t for t in tasks}
        assert set(by_id) == {c1["metadata"]["id"], c2["metadata"]["id"]}
        assert by_id[c1["metadata"]["id"]]["status"] == "doing"
        assert by_id[c2["metadata"]["id"]]["status"] == "todo"
        chat2 = (folder / "chat.md").read_text(encoding="utf-8")
        assert chat2.count(f"**User**: {t1}") == 1 and chat2.count(f"**User**: {t2}") == 1
