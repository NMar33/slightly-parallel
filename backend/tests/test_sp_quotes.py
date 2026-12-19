"""Tests for SP direct-quote detection and tag silencing (Part 1)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from backend import (
    backup,
    chatmarkup_core,
    chatmove,
    chatstore,
    db,
    entrypointask,
    hookshared,
    memberships,
    nextlib,
    nowlib,
    sessions,
    spquotes,
    tasklib,
    taskwork,
    undolib,
)

REPO = Path(__file__).resolve().parents[2]
HOOKS_DIR = REPO / "scripts" / "hooks"


def _load_capture():
    if str(HOOKS_DIR) not in sys.path:
        sys.path.insert(0, str(HOOKS_DIR))
    path = HOOKS_DIR / "capture.py"
    spec = importlib.util.spec_from_file_location("sp_capture_quotes_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.spquotes is not None
    return mod


def _make_capture(cap_mod, data_root: Path, project: str, agent: str):
    return cap_mod.TurnCapture(
        data_root=data_root,
        project=project,
        agent_name=agent,
    )


def _setup_project(tmp_path: Path, project: str = "demo") -> Path:
    root = tmp_path / "data"
    (root / "projects" / project / "chats").mkdir(parents=True)
    return root


def test_quoted_tags_silenced_across_formatting_while_external_and_added_tags_stay_live(tmp_path: Path):
    """Quotes from SP chats silence every quoted #tag (including #mute and ###),
    while external pastes and operator-added tags beside or inside a quote fire."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)
    cap = _make_capture(cap_mod, root, "demo", "ag-alpha001")

    source_reply = (
        "We checked the archive pipeline and noted #vision on retention defaults, "
        "plus #done and #mute and ###task should not fire when quoted later."
    )
    cap.open_turn("Please inspect the archive pipeline behavior carefully", snapshot_work=False)
    cap.complete_turn(source_reply)

    # 1. Formatted quote with markdown '> ', box '│ ', bullets '• ', line wraps, case change:
    quoted_prompt = (
        "Look at what you wrote earlier:\n"
        "> We checked the archive pipeline and noted #vision\n"
        "│ on retention defaults, plus #done and #mute\n"
        "• and ###task should not fire when quoted later.\n"
        "Please file this now #now-todo"
    )
    spans = spquotes.find_sp_quotes(
        quoted_prompt, data_root=root, project="demo", agent="ag-alpha001", current_turn=2, require_hash=True,
    )
    assert len(spans) == 1
    assert spans[0].agent == "ag-alpha001" and spans[0].turn == 1 and spans[0].role == "agent"
    raw_spans = [(s.start, s.end) for s in spans]
    cmd = hookshared.command_text(quoted_prompt, quote_spans=raw_spans)
    assert "##vision" in cmd
    assert "##done" in cmd
    assert "##mute" in cmd
    assert "##task" in cmd
    # Real operator tag outside the quote fires (not muted by quoted #mute or ###task!).
    assert "#now-todo" in cmd and "##now-todo" not in cmd

    # 2. Operator inserts a NEW tag (#p1) right inside the pasted quote (absent in original):
    inserted_prompt = (
        "Commenting on this excerpt:\n"
        "We checked the archive pipeline and noted #vision on retention defaults, "
        "#p1 "
        "plus #done and #mute and ###task should not fire when quoted later."
    )
    spans_ins = spquotes.find_sp_quotes(
        inserted_prompt, data_root=root, project="demo", agent="ag-alpha001", current_turn=2, require_hash=True,
    )
    assert len(spans_ins) == 2
    cmd_ins = hookshared.command_text(inserted_prompt, quote_spans=[(s.start, s.end) for s in spans_ins])
    assert "##vision" in cmd_ins and "##done" in cmd_ins
    assert "#p1" in cmd_ins and "##p1" not in cmd_ins

    # 3. External paste (not in any SP chat, including inside <pasted_content>) stays 100% live:
    external_prompt = (
        "<pasted_content id=\"1\">\n"
        "External notes from a text editor discussing #vision and #now-todo for our roadmap.\n"
        "</pasted_content>"
    )
    spans_ext = spquotes.find_sp_quotes(
        external_prompt, data_root=root, project="demo", agent="ag-alpha001", current_turn=2, require_hash=True,
    )
    assert spans_ext == []
    assert hookshared.command_text(external_prompt, quote_spans=()) == external_prompt

    # 4. Short match (< 8 words or < 50 normalized chars) never silences:
    short_prompt = "Again: noted #vision on retention defaults"
    assert spquotes.find_sp_quotes(
        short_prompt, data_root=root, project="demo", agent="ag-alpha001", current_turn=2, require_hash=True,
    ) == []


def test_terminal_chrome_bridges_only_confirmed_sp_spans_never_operator_tags(tmp_path: Path):
    """Terminal chrome lines glue two confirmed SP spans, never confirm a quote
    alone and never swallow a plain operator line or tag placed in between."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)
    cap = _make_capture(cap_mod, root, "demo", "ag-chrome01")

    part_a = "First paragraph from the agent explaining the lock discipline and #vision rule carefully."
    part_b = "Second paragraph from the agent confirming that #done stays quiet inside quotes."
    cap.open_turn("Explain the lock discipline and quote behavior", snapshot_work=False)
    cap.complete_turn(part_a + "\n\n" + part_b)

    # Chrome between two confirmed spans -> glued into one span.
    with_chrome = (
        "Here is the transcript:\n"
        + part_a
        + "\n○ Thought for 4s\n● Ran pytest tests/test_logbook.py\n────────\n"
        + part_b
    )
    spans = spquotes.find_sp_quotes(
        with_chrome, data_root=root, project="demo", agent="ag-chrome01", current_turn=2, require_hash=True,
    )
    assert len(spans) == 1
    cmd = hookshared.command_text(with_chrome, quote_spans=[(s.start, s.end) for s in spans])
    assert "##vision" in cmd and "##done" in cmd

    # Chrome alone without SP source -> zero spans, tag fires.
    chrome_only = "○ Thought for 2s\n● Ran something\n────────\nPlease create #vision for our design"
    assert spquotes.find_sp_quotes(
        chrome_only, data_root=root, project="demo", agent="ag-chrome01", current_turn=2, require_hash=True,
    ) == []

    # Plain operator line with #now-todo between two confirmed spans -> NOT bridged, #now-todo fires!
    with_operator_tag = (
        "Checking both:\n"
        + part_a
        + "\n○ Thought for 2s\n#now-todo make a card for this\n"
        + part_b
    )
    spans_mid = spquotes.find_sp_quotes(
        with_operator_tag, data_root=root, project="demo", agent="ag-chrome01", current_turn=2, require_hash=True,
    )
    assert len(spans_mid) == 2
    cmd_mid = hookshared.command_text(with_operator_tag, quote_spans=[(s.start, s.end) for s in spans_mid])
    assert "##vision" in cmd_mid and "##done" in cmd_mid
    assert "#now-todo" in cmd_mid and "##now-todo" not in cmd_mid


def test_real_hook_now_todo_with_quoted_vision_preserves_full_text_and_skips_vision(tmp_path: Path):
    """Mandatory product-path guarantee: #now-todo + pasted quote containing #vision
    keeps the 100% full message (including the quote) in chat.md and on the task card,
    while #vision does NOT fire in the hook or on server rebuild."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)
    store = db.ViewStore(root)
    nowlib.since(store)
    cap = _make_capture(cap_mod, root, "demo", "ag-full0001")

    earlier_reply = (
        "During the review we discussed #vision about keeping every chat file inside the data folder "
        "and keeping #pin and #important quiet when quoted."
    )
    cap.open_turn("Summarize the storage review notes please", snapshot_work=False)
    cap.complete_turn(earlier_reply)

    operator_msg = (
        "#now-todo Follow up on this exact note from earlier:\n"
        f"> {earlier_reply}"
    )
    signals = cap.open_turn(operator_msg, snapshot_work=False)
    cap.complete_turn("Got it, tracked.")

    # Hook saw #now-todo and did NOT fire #vision / #pin / #important.
    assert "now-todo" in signals["commands"]
    assert "vision" not in signals["commands"]
    assert "pin" not in signals["commands"]
    assert "important" not in signals["commands"]
    assert not any(k.get("kind") == "vision" for k in signals["kept"])

    # chat.md keeps the complete, unaltered message including the quote and #vision.
    chat_md = (root / "projects" / "demo" / "chats" / "ag-full0001" / "chat.md").read_text(encoding="utf-8")
    assert operator_msg in chat_md
    assert earlier_reply in chat_md

    # Server rebuild + nowlib adoption: task created with FULL text; zero vision/important/mark rows!
    store.rebuild()
    assert store.query("SELECT * FROM keep_marks") == []
    assert store.query("SELECT * FROM important_tags") == []
    now_rows = store.query("SELECT * FROM now_tags")
    assert len(now_rows) == 1
    assert now_rows[0]["column_"] == "todo"
    assert now_rows[0]["body"] == operator_msg

    created = nowlib.adopt(store)
    assert len(created) == 1
    task_row = store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (created[0]["task_id"],))
    assert task_row is not None
    assert task_row["status"] == "todo"
    md_ref = Path(root) / str(task_row["md_ref"])
    task_text = md_ref.read_text(encoding="utf-8")
    assert earlier_reply in task_text
    assert "#vision" in task_text


def test_operator_whole_message_repeat_stays_live_across_same_chat_other_chat_and_prompt_library(tmp_path: Path):
    """Re-sending one's own prompt (same chat, another chat, or from the prompt
    library, even after an agent echoed it) is a repeat — tags stay 100% live."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)

    own_prompt = "#now-todo Audit every lock acquisition order across storage modules and report any deadlock risk"
    cap_a = _make_capture(cap_mod, root, "demo", "ag-rep00001")
    cap_a.open_turn(own_prompt, snapshot_work=False)
    # Even if the agent echoed the operator's prompt verbatim in turn 1:
    cap_a.complete_turn(f"Understood, repeating task: {own_prompt}")

    # 1. Repeat in the SAME chat -> #now-todo stays LIVE!
    sig_same = cap_a.open_turn(own_prompt, snapshot_work=False)
    cap_a.complete_turn("Done again.")
    assert "now-todo" in sig_same["commands"]

    # 2. Repeat in ANOTHER chat -> #now-todo stays LIVE!
    cap_b = _make_capture(cap_mod, root, "demo", "ag-rep00002")
    sig_other = cap_b.open_turn(own_prompt, snapshot_work=False)
    cap_b.complete_turn("Started in chat B.")
    assert "now-todo" in sig_other["commands"]

    # 3. Saved prompt from the prompt library (originally sent with #prompt, re-sent without #prompt):
    lib_body = "Run the full verification suite on storage writers and file #task for any torn tail issue"
    cap_lib = _make_capture(cap_mod, root, "demo", "ag-rep00003")
    cap_lib.open_turn(f"#prompt {lib_body}", snapshot_work=False)
    cap_lib.complete_turn("Saved to library.")

    cap_c = _make_capture(cap_mod, root, "demo", "ag-rep00004")
    sig_lib = cap_c.open_turn(lib_body, snapshot_work=False)
    cap_c.complete_turn("Running library prompt.")
    assert "task" in sig_lib["commands"]

    # 4. Contrast: quoting own prompt WITH extra commentary IS a quote -> tag inside quote is silenced!
    comment_on_own = f"Look at what I asked yesterday:\n> {own_prompt}"
    sig_quoted = cap_c.open_turn(comment_on_own, snapshot_work=False)
    assert "now-todo" not in sig_quoted["commands"]


def test_documented_edge_cases_whole_agent_template_and_edited_first_line(tmp_path: Path, monkeypatch):
    """Pin both documented fail-open defaults (0 false silences until operator decides):
    (a) whole message matching only an agent reply stays live by default
        (SILENCE_WHOLE_AGENT_MATCH=False) and silences when toggled True;
    (b) re-sending an earlier operator prompt with a different first line stays
        live by default (SILENCE_PARTIAL_USER_MATCH=False) and silences the
        repeated tail when toggled True."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)

    # (a) Agent writes a ready-made prompt template with #now-todo.
    agent_template = "#now-todo Verify backup archive rotation and confirm every lock file stays excluded cleanly"
    cap_src = _make_capture(cap_mod, root, "demo", "ag-edge0001")
    cap_src.open_turn("Draft a prompt I can paste into another chat", snapshot_work=False)
    cap_src.complete_turn(agent_template)

    # Default SILENCE_WHOLE_AGENT_MATCH=False -> tag stays live.
    assert spquotes.SILENCE_WHOLE_AGENT_MATCH is False
    assert spquotes.find_sp_quotes(
        agent_template, data_root=root, project="demo", agent="ag-edge0002", current_turn=1, require_hash=True,
    ) == []

    # Single-flag toggle SILENCE_WHOLE_AGENT_MATCH=True -> treated as quote (silenced).
    monkeypatch.setattr(spquotes, "SILENCE_WHOLE_AGENT_MATCH", True)
    spans_toggled = spquotes.find_sp_quotes(
        agent_template, data_root=root, project="demo", agent="ag-edge0002", current_turn=1, require_hash=True,
    )
    assert len(spans_toggled) == 1
    assert "##now-todo" in hookshared.command_text(agent_template, quote_spans=[(s.start, s.end) for s in spans_toggled])
    monkeypatch.setattr(spquotes, "SILENCE_WHOLE_AGENT_MATCH", False)

    # (b) Earlier operator prompt re-sent with a DIFFERENT first line:
    shared_tail = "Inspect every storage writer module and check whether #vision rules still hold across restarts."
    cap_p = _make_capture(cap_mod, root, "demo", "ag-edge0003")
    cap_p.open_turn("Module alpha:\n" + shared_tail, snapshot_work=False)
    cap_p.complete_turn("Checked alpha.")

    edited_prompt = "Module beta #now-todo:\n" + shared_tail
    # Default SILENCE_PARTIAL_USER_MATCH=False -> both tags stay live.
    assert spquotes.SILENCE_PARTIAL_USER_MATCH is False
    assert spquotes.find_sp_quotes(
        edited_prompt, data_root=root, project="demo", agent="ag-edge0003", current_turn=2, require_hash=True,
    ) == []

    # Single-flag toggle SILENCE_PARTIAL_USER_MATCH=True -> tail silenced, new first line live.
    monkeypatch.setattr(spquotes, "SILENCE_PARTIAL_USER_MATCH", True)
    spans_edited = spquotes.find_sp_quotes(
        edited_prompt, data_root=root, project="demo", agent="ag-edge0003", current_turn=2, require_hash=True,
    )
    assert len(spans_edited) == 1
    cmd_edited = hookshared.command_text(edited_prompt, quote_spans=[(s.start, s.end) for s in spans_edited])
    assert "#now-todo" in cmd_edited and "##now-todo" not in cmd_edited
    assert "##vision" in cmd_edited


def test_priority_order_legacy_fallback_and_fail_open_guards(tmp_path: Path):
    """Scan priority (current chat -> same task -> recent <= 72h, ignoring stale > 72h),
    legacy chat without index, and fail-open on corrupt index / budget 0 / hash mismatch."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)

    # Stale chat (> 72h old, different task) -> NOT scanned.
    stale_cap = _make_capture(cap_mod, root, "demo", "ag-stale001")
    stale_text = "Stale conversation from five days ago mentioning #vision on old storage architecture."
    stale_cap.open_turn("Old discussion", snapshot_work=False)
    stale_cap.complete_turn(stale_text)
    old_mtime = time.time() - 5 * 86400
    for f in (root / "projects" / "demo" / "chats" / "ag-stale001").iterdir():
        os.utime(f, (old_mtime, old_mtime))

    # Sibling chat on same task tk_aabb1122 (even if older than 72h!).
    task_cap = _make_capture(cap_mod, root, "demo", "ag-task0001")
    task_text = "Sibling task chat discussing tk_aabb1122 and noting #vision for the index layout."
    task_cap.open_turn("Working on tk_aabb1122 today", snapshot_work=False)
    task_cap.complete_turn(task_text)
    for f in (root / "projects" / "demo" / "chats" / "ag-task0001").iterdir():
        os.utime(f, (old_mtime, old_mtime))

    # Legacy chat (only chat.md, no quote-index.jsonl, recent):
    legacy_folder = root / "projects" / "demo" / "chats" / "ag-legacy01"
    legacy_folder.mkdir(parents=True)
    legacy_text = "Legacy captured answer from before indexing mentioning #rule on backup folders."
    (legacy_folder / "chat.md").write_text(
        f"# Chat log — ag-legacy01\n\n---\n\n## Turn 1 · 2026-12-18T10:00:00\n**User**: hi\n**Agent**: {legacy_text}\n",
        encoding="utf-8",
    )

    # Current chat linked to tk_aabb1122:
    cur_cap = _make_capture(cap_mod, root, "demo", "ag-cur00001")
    cur_cap.open_turn("Starting work on tk_aabb1122 now", snapshot_work=False)
    cur_cap.complete_turn("Ready.")

    # Stale unrelated chat is ignored -> tag stays live.
    assert spquotes.find_sp_quotes(
        "Quoting old chat:\n" + stale_text, data_root=root, project="demo", agent="ag-cur00001", current_turn=2, require_hash=True,
    ) == []

    # Sibling same-task chat IS found even though mtime > 72h!
    task_spans = spquotes.find_sp_quotes(
        "Quoting sibling task:\n" + task_text, data_root=root, project="demo", agent="ag-cur00001", current_turn=2, require_hash=True,
    )
    assert len(task_spans) == 1 and task_spans[0].agent == "ag-task0001"

    # Legacy chat without quote-index.jsonl IS found via bounded tail fallback!
    leg_spans = spquotes.find_sp_quotes(
        "Quoting legacy chat:\n" + legacy_text, data_root=root, project="demo", agent="ag-cur00001", current_turn=2, require_hash=True,
    )
    assert len(leg_spans) == 1 and leg_spans[0].agent == "ag-legacy01"

    # Fail-open: budget_ms=0.0 returns [] without raising.
    assert spquotes.find_sp_quotes(
        "Quoting sibling task:\n" + task_text,
        data_root=root, project="demo", agent="ag-cur00001", current_turn=2, budget_ms=0.0, require_hash=True,
    ) == []

    # Fail-open: corrupt quote-index.jsonl and mismatched sha in quote-spans.jsonl never raise or mis-mask.
    cur_folder = root / "projects" / "demo" / "chats" / "ag-cur00001"
    (cur_folder / spquotes.QUOTE_INDEX_FILE).write_text("{corrupt json\n{\"t\":1,\"s\":\"!!!\"}\n", encoding="utf-8")
    (cur_folder / spquotes.QUOTE_SPANS_FILE).write_text(
        json.dumps({"turn": 2, "sha": "0000000000000000", "spans": [{"s": 0, "e": 5}]}) + "\n",
        encoding="utf-8",
    )
    assert spquotes.spans_for_text(cur_folder, 2, "#now-todo real command") == ()


def test_chatmove_and_backup_preserve_quote_index_and_spans(tmp_path: Path):
    """Both quote-index.jsonl and quote-spans.jsonl are in chatmove.LOCKED_FILES,
    survive moving a chat to another project, and survive backup + restore."""
    assert spquotes.QUOTE_INDEX_FILE in chatmove.LOCKED_FILES
    assert spquotes.QUOTE_SPANS_FILE in chatmove.LOCKED_FILES

    cap_mod = _load_capture()
    root = _setup_project(tmp_path, "proj-a")
    (root / "projects" / "proj-b" / "chats").mkdir(parents=True)
    cap = _make_capture(cap_mod, root, "proj-a", "ag-move0001")

    reply = "Architecture summary covering #vision and #rule for chat migration integrity."
    cap.open_turn("Summarize chat migration rules", snapshot_work=False)
    cap.complete_turn(reply)
    cap.open_turn("Reviewing this quote:\n" + reply, snapshot_work=False)
    cap.complete_turn("Reviewed.")

    src_folder = chatstore.folder(root, "proj-a", "ag-move0001")
    assert (src_folder / spquotes.QUOTE_INDEX_FILE).is_file()
    assert (src_folder / spquotes.QUOTE_SPANS_FILE).is_file()

    # Backup before move and verify both sidecars are included in archive and restore.
    backup_dir = tmp_path / "backups"
    created = backup.create(root, backup_dir, kind="manual", label="quotes-test", now=datetime(2026, 12, 18, 12, 0))
    restored = tmp_path / "restored"
    restored.mkdir()
    backup.restore(backup_dir, created.name, restored)
    restored_folder = chatstore.folder(restored, "proj-a", "ag-move0001")
    assert (restored_folder / spquotes.QUOTE_INDEX_FILE).is_file()
    assert (restored_folder / spquotes.QUOTE_SPANS_FILE).is_file()
    store_restored = db.ViewStore(restored)
    store_restored.rebuild()
    assert store_restored.query("SELECT * FROM keep_marks") == []

    # Age files past chatmove.QUIET_S, join proj-b, and move chat to proj-b.
    memberships.write(root, "ag-move0001", "join", "proj-b")
    past = time.time() - chatmove.QUIET_S - 30
    for f in src_folder.iterdir():
        os.utime(f, (past, past))
    chatmove.move(root, "ag-move0001", "proj-b")
    dst_folder = chatstore.folder(root, "proj-b", "ag-move0001")
    assert (dst_folder / spquotes.QUOTE_INDEX_FILE).is_file()
    assert (dst_folder / spquotes.QUOTE_SPANS_FILE).is_file()
    store_moved = db.ViewStore(root)
    store_moved.rebuild()
    assert store_moved.query("SELECT * FROM keep_marks") == []


def test_carry_marks_and_antigravity_before_agent_honor_quote_spans(tmp_path: Path):
    """Unadopted #carry inside a quote does not carry across compaction, and
    Antigravity's BeforeAgent preview silences quoted tags in signals and inflight_prompt."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)
    cap = _make_capture(cap_mod, root, "demo", "ag-carry001")

    reply = "Detailed summary mentioning #carry and #vision that must stay silent when quoted."
    cap.open_turn("Give me a detailed summary please", snapshot_work=False)
    cap.complete_turn(reply)
    cap.open_turn("Looking back at that answer:\n> " + reply, snapshot_work=False)
    cap.complete_turn("Noted.")

    chat_md = chatstore.folder(root, "demo", "ag-carry001") / "chat.md"
    assert hookshared.carried_items(root, "ag-carry001", chat_md, reply_cap=200) == []

    # Antigravity BeforeAgent preview: quoted #vision silenced, real #now-todo fires,
    # and inflight_prompt carries quote_spans for tasklib._operator_turns.
    ag_path = HOOKS_DIR / "antigravity_capture.py"
    spec = importlib.util.spec_from_file_location("sp_ag_capture_quotes_test", ag_path)
    assert spec is not None and spec.loader is not None
    ag_mod = importlib.util.module_from_spec(spec)
    sys.modules["capture"] = cap_mod
    spec.loader.exec_module(ag_mod)

    ag_id = "ag-11111111"
    ag_cap = _make_capture(cap_mod, root, "demo", ag_id)
    ag_cap.open_turn("Initial question for antigravity chat", snapshot_work=False)
    ag_cap.complete_turn(reply)

    preview_prompt = f"#now-todo Follow up on:\n> {reply}"
    sig = ag_mod._pre_turn_signals(ag_cap, preview_prompt, root, "demo", ag_id)
    assert "now-todo" in sig["commands"]
    assert "vision" not in sig["commands"]
    assert "carry" not in sig["commands"]

    store = db.ViewStore(root)
    store.rebuild()
    cmd, _lane, col, msg = tasklib.operator_command(store, ag_id)
    assert cmd == "now" and col == "todo"
    assert reply in msg


def test_server_readers_and_chatmarkup_core_honor_quote_spans(tmp_path: Path):
    """All server command readers (sessions, taskwork, nextlib, entrypointask,
    undolib, tasklib, chatmarkup_core) silence tags inside quote spans."""
    quote = "Quoted text containing #vision #done #undo #task #now-todo #p1 #think #pin #important here."
    msg = "Here is the reply: " + quote + " — 1"
    s = msg.index(quote)
    spans = ((s, s + len(quote)),)

    assert hookshared.message_mark_kinds(msg, quote_spans=spans) == []
    assert sessions.task_command_priority(msg, quote_spans=spans) == ""
    assert sessions.task_command_legacy_column(msg, quote_spans=spans) == ""
    assert nextlib.read_answer(msg, 3, quote_spans=spans)["kind"] != "command"
    assert entrypointask.read_choice(msg, 3, quote_spans=spans)["kind"] != "command"
    assert chatmarkup_core.detect_operator_tags(msg, quote_spans=spans) == []
    assert taskwork._filing_numbers([{"n": 2, "user": msg, "quote_spans": [list(spans[0])]}]) == set()

    turn = sessions.Turn(number=2, at=datetime(2026, 12, 18, 12, 0), line=1, user_summary=msg, quote_spans=spans)
    assert undolib._tags(turn) == set()
    assert sessions.turn_command_text(turn).count("##vision") == 1

    # Verify tasklib.task_braces ignores quoted #now braces.
    root = _setup_project(tmp_path)
    store = db.ViewStore(root)
    assert tasklib.task_braces(store, "ag-x", msg, quote_spans=spans)["project"] == ""


def test_partial_agent_echo_does_not_hide_operator_whole_message_repeat(tmp_path: Path):
    """When an agent echoes only the tagged tail of an operator prompt, re-sending
    the full operator prompt must NOT early-stop on the agent echo and silence the tag."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)
    cap = _make_capture(cap_mod, root, "demo", "ag-echo0001")

    tail = "Audit every lock acquisition order across storage modules and report any deadlock risk #now-todo"
    own = "Please take this task today. " + tail

    sig1 = cap.open_turn(own, snapshot_work=False)
    assert "now-todo" in sig1["commands"]
    cap.complete_turn("I will do it. " + tail)

    # Re-sending own prompt in the same chat: must stay live!
    sig2 = cap.open_turn(own, snapshot_work=False)
    assert "now-todo" in sig2["commands"]
    cap.complete_turn("Still on it.")

    # Same across two different chats: chat B has only the partial agent echo,
    # while chat A (older) has the operator's original prompt.
    cap_a = _make_capture(cap_mod, root, "demo", "ag-echo0002")
    cap_a.open_turn(own, snapshot_work=False)
    cap_a.complete_turn("Noted in chat A.")
    older = time.time() - 60
    for f in chatstore.folder(root, "demo", "ag-echo0002").iterdir():
        os.utime(f, (older, older))

    cap_b = _make_capture(cap_mod, root, "demo", "ag-echo0003")
    cap_b.open_turn("What should I check next?", snapshot_work=False)
    cap_b.complete_turn("I will do it. " + tail)

    cap_c = _make_capture(cap_mod, root, "demo", "ag-echo0004")
    sig_cross = cap_c.open_turn(own, snapshot_work=False)
    assert "now-todo" in sig_cross["commands"]

    # With SILENCE_WHOLE_AGENT_MATCH=False, a newer partial agent echo must NOT
    # hide an earlier full agent template (both indexed and legacy chat) in an
    # isolated data root where no operator turn ever sent ``own``.
    for legacy in (False, True):
        tpl_root = tmp_path / f"tpl_{legacy}"
        (tpl_root / "projects" / "demo" / "chats").mkdir(parents=True)
        ag = "ag-echo0006" if legacy else "ag-echo0005"
        cap_tpl = _make_capture(cap_mod, tpl_root, "demo", ag)
        cap_tpl.open_turn("Short question one", snapshot_work=False)
        cap_tpl.complete_turn(own)
        cap_tpl.open_turn("Short question two", snapshot_work=False)
        cap_tpl.complete_turn("Echo: " + tail)
        if legacy:
            idx = chatstore.folder(tpl_root, "demo", ag) / spquotes.QUOTE_INDEX_FILE
            if idx.exists():
                idx.unlink()
        sig_tpl = cap_tpl.open_turn(own, snapshot_work=False)
        assert "now-todo" in sig_tpl["commands"], f"failed for legacy={legacy}: {sig_tpl['commands']}"


def test_partially_indexed_upgraded_chat_still_finds_unindexed_earlier_turns(tmp_path: Path):
    """When an older pre-upgrade chat gains a quote-index.jsonl only on later turns,
    quotes from the unindexed earlier turns in chat.md are still detected via bounded fallback."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)
    cap = _make_capture(cap_mod, root, "demo", "ag-upgr0001")

    tail = "Audit every lock acquisition order across storage modules and report #vision risks cleanly."
    cap.open_turn("Initial pre-upgrade question about storage locks", snapshot_work=False)
    cap.complete_turn("Summary from turn one: " + tail)

    # Simulate an upgraded chat: remove quote-index.jsonl created by turn 1.
    folder = chatstore.folder(root, "demo", "ag-upgr0001")
    (folder / spquotes.QUOTE_INDEX_FILE).unlink()

    # Turn 2 creates a partial quote-index.jsonl covering ONLY turn 2.
    cap.open_turn("Unrelated second question covering frontend styling tokens and layout spacing details", snapshot_work=False)
    cap.complete_turn("Unrelated second reply discussing button spacing, borders, themes and typography tokens.")
    assert (folder / spquotes.QUOTE_INDEX_FILE).is_file()

    # Turn 3 quotes Turn 1 (which sits before the indexed offset in chat.md):
    spans = spquotes.find_sp_quotes(
        "Excerpt from turn one: " + tail,
        data_root=root, project="demo", agent="ag-upgr0001", current_turn=3, require_hash=True, budget_ms=500.0,
    )
    assert len(spans) == 1 and spans[0].turn == 1 and spans[0].role == "agent"


def test_repetitive_ngrams_stay_fast_and_respect_budget_deadline(tmp_path: Path):
    """Highly repetitive 4-grams (e.g. 'testing ' * 1700) must not go quadratic
    and must respect the monotonic deadline inside _match_against_source."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)
    cap = _make_capture(cap_mod, root, "demo", "ag-repfast1")

    big = ("testing " * 1700) + "#vision"
    cap.open_turn("Generate a long repetitive test payload please", snapshot_work=False)
    cap.complete_turn(big)

    t0 = time.perf_counter()
    spans = spquotes.find_sp_quotes(
        "excerpt " + big,
        data_root=root, project="demo", agent="ag-repfast1", current_turn=2, require_hash=True, budget_ms=30.0,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 30.0, f"expected < 30 ms, took {elapsed_ms:.1f} ms"
    assert len(spans) == 1 and spans[0].turn == 1

    # Adversarial near-match that forces scanning across repetitive tokens under a tiny budget:
    adversarial_src = ("alpha " * 6000) + "tail_one"
    adversarial_prompt = "prefix " + ("alpha " * 6000) + "#vision tail_two"
    adv_tok = spquotes._tokenize(adversarial_prompt)
    assert adv_tok is not None
    t1 = time.perf_counter()
    _ = spquotes._match_against_source(
        adv_tok,
        adversarial_src,
        project="demo",
        agent="ag-repfast1",
        turn=1,
        role="agent",
        occupied=[False] * (6003),
        deadline=time.monotonic() + 0.005,
    )
    adv_ms = (time.perf_counter() - t1) * 1000.0
    assert adv_ms < 25.0, f"deadline was not enforced inside _match_against_source ({adv_ms:.1f} ms)"


def test_preparation_enforces_budget_from_entry_on_huge_prompts(tmp_path: Path, monkeypatch):
    """Budget is measured from entry to find_sp_quotes and enforced during
    tokenization and n-gram preparation — both deterministically (mocked clock
    and _ngram_hash counter) and on a 60,000-word prompt."""
    root = _setup_project(tmp_path)
    huge = ("x " * 60_000) + "#vision"

    # 1. Deterministic check: clock expires during preparation, _ngram_hash stops early and returns [].
    cap_mod = _load_capture()
    cap = _make_capture(cap_mod, root, "demo", "ag-huge0001")
    cap.open_turn("Short setup turn for deterministic budget check", snapshot_work=False)
    cap.complete_turn("Setup reply with enough words to exist as a candidate chat folder on disk.")

    now = [100.0]
    calls = [0]

    def fake_monotonic() -> float:
        calls[0] += 1
        if calls[0] > 4:
            now[0] += 1.0  # jump 1000 ms past the 30 ms deadline
        return now[0]

    ngram_calls = [0]
    orig_ngram = spquotes._ngram_hash

    def counted_ngram(words, start):
        ngram_calls[0] += 1
        return orig_ngram(words, start)

    monkeypatch.setattr(spquotes.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(spquotes, "_ngram_hash", counted_ngram)
    got = spquotes.find_sp_quotes(
        huge, data_root=root, project="demo", agent="ag-huge0001", current_turn=2, require_hash=True, budget_ms=30.0,
    )
    assert got == []
    assert ngram_calls[0] < 1000, f"preparation did not abort on deadline: {ngram_calls[0]} _ngram_hash calls"

    # Restore real clock and check wall-clock bound on huge input (empty project & with chat).
    monkeypatch.undo()
    empty_root = tmp_path / "empty_data"
    empty_root.mkdir()
    t0 = time.perf_counter()
    got_empty = spquotes.find_sp_quotes(
        huge, data_root=empty_root, project="demo", agent="ag-empty001", current_turn=2, require_hash=True, budget_ms=5.0,
    )
    empty_ms = (time.perf_counter() - t0) * 1000.0
    assert got_empty == []
    assert empty_ms < 20.0, f"huge input on empty dir exceeded budget: {empty_ms:.1f} ms"

    t1 = time.perf_counter()
    got_nonempty = spquotes.find_sp_quotes(
        huge, data_root=root, project="demo", agent="ag-huge0001", current_turn=2, require_hash=True, budget_ms=5.0,
    )
    nonempty_ms = (time.perf_counter() - t1) * 1000.0
    assert got_nonempty == []
    assert nonempty_ms < 25.0, f"huge input with chat exceeded 5 ms budget: {nonempty_ms:.1f} ms"


def test_all_command_text_callers_account_for_quote_spans():
    """AST guard: every production call to ``command_text(...)``,
    ``message_mark_kinds(...)``, or ``memory_tag_command(...)`` in
    backend/backend/ and scripts/hooks/ must pass ``quote_spans=...``
    explicitly (no forgotten caller silently drifting from the hook),
    except documented non-chat helpers listed here."""
    # Legitimate exceptions where the input is not a multi-word chat message
    # or is already masked before calling.
    allowed_without_quote_spans: dict[tuple[str, str], str] = {
        # None required: every production caller passes quote_spans= explicitly!
    }

    violations: list[str] = []
    roots = [REPO / "backend" / "backend", REPO / "scripts" / "hooks"]
    for base in roots:
        for py in sorted(base.rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func_name = ""
                if isinstance(node.func, ast.Name):
                    func_name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    func_name = node.func.attr
                if func_name not in ("command_text", "message_mark_kinds", "memory_tag_command"):
                    continue
                has_kw = any(kw.arg == "quote_spans" for kw in node.keywords)
                if has_kw:
                    continue
                if (rel, func_name) in allowed_without_quote_spans:
                    continue
                violations.append(f"{rel}:{node.lineno} calls {func_name}() without quote_spans=")

    assert not violations, "Production callers missing quote_spans=:\n" + "\n".join(violations)


def test_quoted_memory_tag_does_not_toggle_chat_memory(tmp_path: Path):
    """A ``#memory`` or ``#memory-off`` pasted inside an SP quote must not toggle chat memory,
    nor override an operator's own earlier ``#memory`` tag in the same message."""
    cap_mod = _load_capture()
    root = _setup_project(tmp_path)
    quoted = (
        "Earlier agent summary explaining the #memory-off workflow when verifying "
        "captured turns across sessions without altering chat memory."
    )
    cap_src = _make_capture(cap_mod, root, "demo", "ag-memsrc01")
    cap_src.open_turn("Summarize the memory tag rules please", snapshot_work=False)
    cap_src.complete_turn(quoted)

    cap = _make_capture(cap_mod, root, "demo", "ag-memdst01")
    sig_only_quote = cap.open_turn(f"Quoted earlier reply:\n> {quoted}", snapshot_work=False)
    assert sig_only_quote.get("memory_toggle") is None
    assert "memory-off" not in (sig_only_quote.get("commands") or [])
    cap.complete_turn("Noted.")

    sig_real_then_quoted = cap.open_turn(f"Please enable #memory for this chat.\n> {quoted}", snapshot_work=False)
    assert sig_real_then_quoted.get("memory_toggle") is True
    assert "memory" in (sig_real_then_quoted.get("commands") or [])
    assert "memory-off" not in (sig_real_then_quoted.get("commands") or [])
    assert "_quote_spans" not in sig_real_then_quoted


def test_quote_detection_separated_from_silencing_policy_and_memory_weights_invariant(
    tmp_path: Path,
    monkeypatch,
):
    """Quote detection always finds partial user-turn quotes and whole agent-turn templates
    regardless of SILENCE_*, and toggling SILENCE_* never alters memory_spans_for_text or W."""
    from backend import memory_scoring

    cap_mod = _load_capture()
    root = _setup_project(tmp_path)

    # 1. Agent writes a ready-made prompt template containing #important.
    tpl_text = "Inspect every lock order across storage writers and record #important findings carefully."
    cap_tpl = _make_capture(cap_mod, root, "demo", "synth-tpl-src")
    cap_tpl.open_turn("Draft a prompt template for the storage check", snapshot_work=False)
    cap_tpl.complete_turn(tpl_text)

    # 2. Chat B: Turn 1 sends an operator prompt with #vision; Turn 2 quotes part of Turn 1 user text
    #    with a new first line; Turn 3 pastes the whole agent prompt template verbatim.
    shared_user_tail = "Review archive rotation boundaries and keep #vision notes consistent across modules."
    cap_b = _make_capture(cap_mod, root, "demo", "synth-mem-chat")
    cap_b.open_turn("First module:\n" + shared_user_tail, snapshot_work=False)
    cap_b.complete_turn("Reviewed first module.")

    edited_user_prompt = "Second module:\n" + shared_user_tail
    det_partial_user = spquotes.detect_sp_quotes(
        edited_user_prompt,
        data_root=root,
        project="demo",
        agent="synth-mem-chat",
        current_turn=2,
        require_hash=False,
    )
    assert len(det_partial_user) == 1 and det_partial_user[0].role == "user"
    assert spquotes.find_sp_quotes(
        edited_user_prompt,
        data_root=root,
        project="demo",
        agent="synth-mem-chat",
        current_turn=2,
        require_hash=False,
        apply_silence_policy=False,
    ) == det_partial_user

    # Capture Turn 2 (partial user quote) and Turn 3 (whole agent prompt template) with default SILENCE_* = False.
    sig_t2 = cap_b.open_turn(edited_user_prompt, snapshot_work=False)
    cap_b.complete_turn("Reviewed second module.")
    assert any(k.get("kind") == "vision" for k in (sig_t2.get("kept") or []))  # default SILENCE_PARTIAL_USER_MATCH=False

    cap_b.open_turn(tpl_text, snapshot_work=False)
    cap_b.complete_turn("Executed pasted template.")

    folder_b = chatstore.folder(root, "demo", "synth-mem-chat")
    # quote-spans.jsonl recorded BOTH detected quotes at capture time!
    detections = spquotes.read_quote_detections(folder_b)
    assert 2 in detections and detections[2][1][0].role == "user"
    assert 3 in detections and detections[3][2] is True  # whole_agent=True

    frags = [
        {"id": "fr_01", "topic": "tp_01", "turns": [2], "importance": 1, "log": "Turn 2."},
        {"id": "fr_02", "topic": "tp_01", "turns": [3], "importance": 1, "log": "Turn 3."},
    ]
    baseline_weights = memory_scoring.score_chat_fragments_on_disk(
        root, folder_b, "synth-mem-chat", frags, target_kind="chat",
    )
    # In memory scoring: Turn 2 quoted #vision from earlier user turn is masked (W=1),
    # while Turn 3 pasted agent prompt template keeps #important live (W=3)!
    assert baseline_weights == {"fr_01": 1, "fr_02": 3}

    # Flipping command tag-silencing flags SILENCE_* changes spans_for_text,
    # while leaving memory_spans_for_text and memory weights 100% invariant!
    for s_whole in (False, True):
        for s_partial in (False, True):
            monkeypatch.setattr(spquotes, "SILENCE_WHOLE_AGENT_MATCH", s_whole)
            monkeypatch.setattr(spquotes, "SILENCE_PARTIAL_USER_MATCH", s_partial)
            assert bool(spquotes.spans_for_text(folder_b, 2, edited_user_prompt)) is s_partial
            assert bool(spquotes.spans_for_text(folder_b, 3, tpl_text)) is s_whole
            assert bool(spquotes.memory_spans_for_text(folder_b, 2, edited_user_prompt)) is True
            assert spquotes.memory_spans_for_text(folder_b, 3, tpl_text) == ()
            w_now = memory_scoring.score_chat_fragments_on_disk(
                root, folder_b, "synth-mem-chat", frags, target_kind="chat",
            )
            assert w_now == baseline_weights

    # Multi-snippet agent paste (2 distinct agent turns pasted back-to-back with 0 unquoted words)
    # is NOT a single whole-turn template repeat, so both quoted #tag spans stay masked!
    monkeypatch.setattr(spquotes, "SILENCE_WHOLE_AGENT_MATCH", False)
    snip_a = "First agent snippet checks storage lock order and mentions #important invariant."
    snip_b = "Second agent snippet checks archive rotation and mentions #good coverage."
    cap_tpl.open_turn("Ask for two separate outputs", snapshot_work=False)
    cap_tpl.complete_turn(snip_a)
    cap_tpl.open_turn("Ask for second separate output", snapshot_work=False)
    cap_tpl.complete_turn(snip_b)
    two_snippets = f"{snip_a}\n\n{snip_b}"
    det_multi = spquotes.detect_sp_quotes_result(
        two_snippets,
        data_root=root,
        project="demo",
        agent="synth-mem-chat",
        current_turn=4,
        require_hash=False,
    )
    assert det_multi.whole_agent is False and len(det_multi.spans) == 2
    assert len(spquotes.silenced_quote_spans(two_snippets, det_multi.spans, whole_agent=det_multi.whole_agent)) == 2
    assert len(spquotes.memory_quote_spans(two_snippets, det_multi.spans, whole_agent=det_multi.whole_agent)) == 2

    # Partial newer agent turn + full older agent turn (stored span w < prompt words, "wa": true)
    # stays exempted in hookshared.carry_marks and sessions._fill_quote_spans via read_quote_detections!
    from backend import hookshared, sessions

    carry_tpl = "Verify lineage snapshot freeze boundaries carefully and keep #carry note intact."
    partial_newer = "Verify lineage snapshot freeze boundaries carefully and keep #carry"
    cap_tpl.open_turn("Full carry template", snapshot_work=False)
    cap_tpl.complete_turn(carry_tpl)
    cap_tpl.open_turn("Partial echo of template", snapshot_work=False)
    cap_tpl.complete_turn(partial_newer)
    cap_b.open_turn(carry_tpl, snapshot_work=False)
    cap_b.complete_turn("Applied carry template.")
    det_t4 = spquotes.read_quote_detections(folder_b)[4]
    assert det_t4[2] is True and sum(sp.words for sp in det_t4[1]) < len(carry_tpl.split())
    marks = hookshared.carry_marks(
        root,
        "synth-mem-chat",
        turns=[(4, "2026-12-18T12:00:00", carry_tpl, "Applied carry template.")],
        chat_folder=folder_b,
    )
    assert any(m.get("turn") == "4" and m.get("kind") == "carry" for m in marks)
    parsed_turns, _total = sessions.parse_chat(folder_b / "chat.md")
    t4_obj = next(t for t in parsed_turns if t.number == 4)
    assert t4_obj.quote_spans == ()
