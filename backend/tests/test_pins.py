"""Marks on one message: #pin, #carry, #carry-brief, #fork-later.

The tags are adopted into marks.csv like #important; the buttons mark by
hand; an unmark wins over the old tag. After a context compaction the
capture hook gives the chat's carried messages back once, whole ones first,
then briefs, within the budget, and records it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import hookshared, limits, marklib, sessions, termlib
from backend.integration_text import CLAUDE_EVENTS, _upsert_hooks
from backend.server import create_app

AGENT = "cc-aaaa1111"
SID = "aaaa1111-0000-4000-8000-000000000001"
HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"


def _chat(root: Path, turns: list[tuple[str, str]], agent: str = AGENT, **meta: object) -> Path:
    d = root / "projects" / "alpha" / "chats" / agent
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({
        "agent_id": agent, "agent_name": agent, "project": "alpha", "created_date": "2611-16",
        "last_active": "2026-11-16T10:30:00", "message_count": len(turns), **meta,
    }), encoding="utf-8")
    body = [f"# Chat log — {agent}\n"]
    for i, (user, reply) in enumerate(turns, start=1):
        body.append(f"\n## Turn {i} · 2026-11-16T10:{i:02d}:00\n**User**: {user}\n**Agent**: {reply}\n")
    (d / "chat.md").write_text("".join(body), encoding="utf-8")
    return d


@pytest.fixture()
def env(tmp_path: Path):
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    with TestClient(create_app(data_root=root, watch=False)) as c:
        yield c, root


def _items(c: TestClient, which: str, **q: str) -> list[dict]:
    path = {"pin": "pins", "carry": "carries", "fork": "forks"}[which]
    return c.get(f"/api/{path}", params=q).json()["items"]


# ---------------------------------------------------------------------------
# The tags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text,kinds", [
    ("come back to this #pin", ["pin"]), ("#carry this", ["carry"]), ("#carry-brief", ["carry-brief"]),
    ("later #fork-later", ["fork"]), ("#PIN and #carry", ["pin", "carry"]),
    ("#pin #pin", ["pin"]), ("###pin with #carry quoted", ["pin"]),
    ("#mute #pin", []), ("#pinned ##pin x#pin #carry-on #carrying #fork-later-x #fork", []),
])
def test_the_tags(text, kinds):
    assert hookshared.message_mark_kinds(text) == kinds


def test_a_tag_the_tool_wrote_is_no_command():
    assert hookshared.message_mark_kinds("<task-notification> #pin") == []


def test_no_tag_collides_with_another_command():
    """#important-…, the kept tags and the other commands read none of these."""
    for text in ("#pin", "#carry", "#carry-brief", "#fork-later"):
        assert not sessions.IMPORTANT_TAG_RE.search(text) and not sessions.KEEP_TAG_RE.search(text)
        assert not sessions.TASK_CMD_RE.search(text) and not sessions.DONE_TAG_RE.search(text)
    capture = _capture()
    found = [m.group(1) for m in capture._COMMAND_RE.finditer("#carry-brief #carry #pin #fork-later")]
    assert found == ["carry-brief", "carry", "pin", "fork-later"]


def test_the_hook_names_a_mark_by_the_servers_id():
    target = marklib.message_target(AGENT, 3)
    assert hookshared.tag_mark_id("pin", target, AGENT, 3) == marklib._id("pin", target, AGENT, 3)
    assert hookshared.parse_target(f"{AGENT}#3/reply") == (AGENT, 3, "reply")
    assert hookshared.parse_target("nothing") is None


def test_the_hook_reads_a_chat_as_the_server_does(tmp_path: Path):
    d = _chat(tmp_path, [("    one\n\\## Turn 9 · 2026-11-16T10:00:00 quoted", "  two\nlines"), ("three", "")])
    server = [(t.number, t.user_summary, t.agent_summary) for t in sessions.parse_turns(d / "chat.md")]
    assert [(n, u, a) for n, _at, u, a in hookshared.chat_turns(d / "chat.md")] == server
    unstripped = hookshared.chat_turns(d / "chat.md", strip=False)
    assert [(n, u.strip(), a.strip()) for n, _at, u, a in unstripped] == server
    assert unstripped[0][2].startswith("    one") and unstripped[0][3].startswith("  two")


# ---------------------------------------------------------------------------
# Adopted from the chat, listed, unmarked
# ---------------------------------------------------------------------------


def test_each_tag_marks_its_message(env):
    c, root = env
    _chat(root, [("look here #pin", "ok"), ("keep it #carry", "the plan"), ("and #carry-brief", "a"),
                 ("someone else #fork-later", "b"), ("#important", "c")])
    c.app.state.store.rebuild()
    assert [(i["target"], i["excerpt"]) for i in _items(c, "pin")] == [(f"{AGENT}#1", "look here")]
    carried = _items(c, "carry")
    assert {(i["kind"], i["target"]) for i in carried} == {("carry", f"{AGENT}#2"), ("carry-brief", f"{AGENT}#3")}
    assert next(i for i in carried if i["kind"] == "carry")["reply"] == "the plan"
    assert [i["target"] for i in _items(c, "fork")] == [f"{AGENT}#4"]
    # The Important page reads none of them.
    assert {m["kind"] for m in c.get("/api/marks").json()["marks"]} == {"message", "agent"}


def test_a_helper_chat_marks_nothing(env):
    c, root = env
    _chat(root, [("#pin #carry #fork-later", "ok")], helper=True, helper_kind="claude-print")
    c.app.state.store.rebuild()
    assert _items(c, "pin") == [] and _items(c, "carry") == [] and _items(c, "fork") == []


def test_removed_is_not_adopted_again(env):
    c, root = env
    _chat(root, [("look here #pin", "ok")])
    c.app.state.store.rebuild()
    target = f"{AGENT}#1"
    assert c.post("/api/pins/remove", json={"target": target}).json()["removed"] == 1
    assert _items(c, "pin") == []
    c.app.state.store.rebuild()
    assert _items(c, "pin") == []


def test_the_buttons_mark_both_sides_and_one_carry_level(env):
    c, root = env
    _chat(root, [("question", "a long answer")])
    c.app.state.store.rebuild()
    r = c.post("/api/pins", json={"chat_agent": AGENT, "turn": 1, "side": "reply", "project": "alpha"})
    assert r.status_code == 201 and r.json()["mark"]["target"] == f"{AGENT}#1/reply"
    assert _items(c, "pin")[0]["text"] == "a long answer"
    c.post("/api/carries", json={"chat_agent": AGENT, "turn": 1, "level": "carry"})
    c.post("/api/carries", json={"chat_agent": AGENT, "turn": 1, "level": "brief"})
    assert [i["kind"] for i in _items(c, "carry")] == ["carry-brief"]
    assert c.post("/api/carries", json={"chat_agent": AGENT, "turn": 0}).status_code == 422
    # Marking is the operator's.
    assert c.post("/api/pins", json={"chat_agent": AGENT, "turn": 1, "agent_id": "cc-other"}).status_code == 422


def test_search_and_filters(env):
    c, root = env
    _chat(root, [("the login timeout #pin", "ok"), ("the colours #pin", "ok")])
    _chat(root, [("other chat #pin", "ok")], agent="cc-bbbb2222")
    c.app.state.store.rebuild()
    assert [i["turn"] for i in _items(c, "pin", q="LOGIN")] == [1]
    assert {i["agent_id"] for i in _items(c, "pin", agent_id="cc-bbbb2222")} == {"cc-bbbb2222"}
    assert len(_items(c, "pin", project="alpha")) == 3 and _items(c, "pin", project="beta") == []


def test_a_fork_has_its_command_and_a_state(env, monkeypatch):
    c, root = env
    # The bash form, on every system (Windows builds for its own shell:
    # test_fork_command_per_tool and the termlib tests cover those).
    monkeypatch.setattr(termlib, "command_family", lambda: "bash")
    _chat(root, [("write the export, it's #fork-later work", "ok")], tool="claude-code", session_ref=SID,
          cwd="/home/op/my project")
    c.app.state.store.rebuild()
    fork = _items(c, "fork")[0]
    assert fork["command"] == ("cd '/home/op/my project' && claude -r " + SID
                               + " --fork-session $'write the export, it\\'s  work'")
    assert c.post("/api/forks/state", json={"target": fork["target"], "state": "started"}).json()["changed"] == 1
    assert _items(c, "fork")[0]["state"] == "started"
    assert c.post("/api/forks/state", json={"target": fork["target"], "state": "maybe"}).status_code == 422
    assert c.post("/api/forks/state", json={"target": f"{AGENT}#9", "state": "dropped"}).status_code == 404


def test_fork_command_per_tool():
    assert termlib.fork_command("codex", "01a1-x", "/w", "go", family="bash").startswith(
        f"cd /w && {termlib.codex_in_terminal()} fork 01a1-x $'go'")
    assert termlib.fork_command("opencode", "x", "/w", "go") == ""
    assert termlib.fork_command("claude-code", "-rm", "/w", "go") == ""
    assert termlib.fork_command("claude-code", "x", "", "go") == ""


def test_a_brief_is_written_for_a_carry_brief_message_only(env):
    c, root = env
    _chat(root, [("decide the schema #carry-brief", "ok"), ("plain", "ok")])
    c.app.state.store.rebuild()
    r = c.post("/api/carries/brief", json={"target": f"{AGENT}#1", "text": "We chose one CSV per kind.",
                                           "agent_id": AGENT}, headers={"X-SP-Via": "mcp"})
    assert r.status_code == 201, r.text
    item = _items(c, "carry")[0]
    assert item["brief"] == "We chose one CSV per kind." and item["brief_by"] == AGENT
    assert c.post("/api/carries/brief", json={"target": f"{AGENT}#2", "text": "x", "agent_id": AGENT},
                  headers={"X-SP-Via": "mcp"}).status_code == 404
    assert c.post("/api/carries/brief", json={"target": f"{AGENT}#1", "text": "x" * (limits.MAX_CARRY_BRIEF + 1),
                                              "agent_id": AGENT}, headers={"X-SP-Via": "mcp"}).status_code == 422


# ---------------------------------------------------------------------------
# Given back after a compaction
# ---------------------------------------------------------------------------


def test_whole_ones_first_then_briefs_newest_first_within_the_budget(tmp_path: Path):
    root = tmp_path
    long = "x" * 900
    _chat(root, [("old #carry", "r1"), ("brief me #carry-brief", "r2"), (f"new #carry {long}", "r3" * 3000),
                 ("unmarked", "r4")])
    items = hookshared.carried_items(root, AGENT, root / "projects/alpha/chats" / AGENT / "chat.md", reply_cap=100)
    assert [(i["turn"], i["kind"]) for i in items] == [(3, "carry"), (1, "carry"), (2, "carry-brief")]
    assert items[0]["reply"].startswith("r3r3") and "more characters" in items[0]["reply"]
    assert "write the brief now" in hookshared.compose_carried(items, 100_000)[0]  # no brief written yet
    text, given, left = hookshared.compose_carried(items, 1200)
    assert given == [f"{AGENT}#1", f"{AGENT}#2"] and left == [f"{AGENT}#3"]
    assert "old #carry" in text and f"{AGENT}#3 (turn 3, #carry)" in text and "pins" in text
    assert hookshared.compose_carried([], 1000) == ("", [], [])


def test_raw_carry_excludes_marked_ping_turns_on_both_sides(env):
    c, root = env
    d = _chat(root, [("[SP ping] synthetic", "synthetic reply"), ("ordinary [SP ping] quotation", "work reply")])
    chat = d / "chat.md"
    raw = chat.read_text(encoding="utf-8").replace("## Turn 1 · 2026-11-16T10:01:00\n",
                                                   "## Turn 1 · 2026-11-16T10:01:00 · ping\n")
    chat.write_text(raw, encoding="utf-8")
    store = c.app.state.store
    marklib.mark(store, "carry", f"{AGENT}#1", {"agent_id": AGENT, "turn": 1})
    marklib.mark(store, "carry-brief", f"{AGENT}#1/reply", {"agent_id": AGENT, "turn": 1})
    marklib.mark(store, "carry", f"{AGENT}#2", {"agent_id": AGENT, "turn": 2})
    items = hookshared.carried_items(root, AGENT, chat, reply_cap=100)
    assert [(i["turn"], i["text"]) for i in items] == [(2, "ordinary [SP ping] quotation")]


def test_a_removed_carry_is_not_given_back(env):
    c, root = env
    d = _chat(root, [("keep #carry", "r1"), ("this too #carry", "r2")])
    c.app.state.store.rebuild()
    _items(c, "carry")  # adopted
    c.post("/api/carries/remove", json={"target": f"{AGENT}#1"})
    items = hookshared.carried_items(root, AGENT, d / "chat.md", reply_cap=100)
    assert [i["turn"] for i in items] == [2]


def _capture():
    import importlib.util
    spec = importlib.util.spec_from_file_location("sp_capture_pins", HOOKS / "capture.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sp_capture_pins"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_once_per_compaction(tmp_path: Path):
    root = tmp_path
    _chat(root, [("keep #carry", "the answer")])
    cap = _capture().TurnCapture(root, "alpha", AGENT)
    assert cap.compactions_due() == []
    cap.note_compacts([1000.0])
    assert cap.compactions_due() == [1000.0]
    text = cap.give_back_carried("prompt", 1000.0)
    assert "keep #carry" in text and "the answer" in text
    assert cap.compactions_due() == [1000.0]
    cap.acknowledge_output()
    assert cap.compactions_due() == []                 # answered
    cap.note_compacts([1000.0])                        # the same one read again
    assert cap.compactions_due() == []
    rec = hookshared.carried_deliveries(cap.folder)
    assert rec[-1]["given"] == [f"{AGENT}#1"] and rec[-1]["via"] == "prompt"
    import time
    later = time.time() + 120
    cap.note_compacts([later])
    assert cap.compactions_due() == [later]


def _env(**more: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX_THREAD", "OPENCODE"))}
    env.update(more, CLAUDE_CODE_ENTRYPOINT="cli")
    return env


def _hook(root: Path, payload: dict) -> subprocess.CompletedProcess:
    proc = subprocess.run([sys.executable, str(HOOKS / "claude-code-capture.py"), "--project", "alpha",
                           "--data-root", str(root)], input=json.dumps(payload), capture_output=True,
                          text=True, env=_env(), encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    return proc


def test_the_hook_gives_them_back_at_session_start_after_a_compaction(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    base = {"session_id": SID, "cwd": str(tmp_path)}
    out = _hook(root, {**base, "hook_event_name": "UserPromptSubmit", "prompt": "the plan is A then B #carry"})
    assert "[slightly-parallel] #carry — nothing to write" in out.stdout
    _hook(root, {**base, "hook_event_name": "Stop", "last_assistant_message": "Agreed: A, then B."})
    # A new chat or a resume gives nothing back; a compaction does.
    assert _hook(root, {**base, "hook_event_name": "SessionStart", "source": "startup"}).stdout == ""
    out = _hook(root, {**base, "hook_event_name": "SessionStart", "source": "compact"})
    assert out.stdout.startswith("[slightly-parallel] carried") and "the plan is A then B #carry" in out.stdout
    assert "Agreed: A, then B." in out.stdout
    # The next prompt does not give them again.
    out = _hook(root, {**base, "hook_event_name": "UserPromptSubmit", "prompt": "go on"})
    assert "carried" not in out.stdout


def test_a_brief_marked_by_hand_is_asked_for_at_the_next_prompt(env, tmp_path: Path):
    c, root = env
    base = {"session_id": SID, "cwd": str(tmp_path)}
    _hook(root, {**base, "hook_event_name": "UserPromptSubmit", "prompt": "the schema question"})
    _hook(root, {**base, "hook_event_name": "Stop", "last_assistant_message": "ok"})
    c.app.state.store.rebuild()
    assert c.post("/api/carries", json={"chat_agent": AGENT, "turn": 1, "level": "brief"}).status_code == 201
    out = _hook(root, {**base, "hook_event_name": "UserPromptSubmit", "prompt": "next"})
    assert '#carry-brief — the operator marked 1 message' in out.stdout and f'"{AGENT}#1"' in out.stdout
    # The tag in the message itself: one notice, naming this turn.
    out = _hook(root, {**base, "hook_event_name": "UserPromptSubmit", "prompt": "and this #carry-brief"})
    assert out.stdout.count("#carry-brief —") == 1 and f'"{AGENT}#3"' in out.stdout


def test_setup_installs_the_compaction_hook():
    text, _ = _upsert_hooks("", "python3 /x/claude-code-capture.py --project alpha", events=CLAUDE_EVENTS, data_root="/d")
    hooks = json.loads(text)["hooks"]
    assert hooks["SessionStart"][0]["matcher"] == "compact|resume"
    assert "matcher" not in hooks["UserPromptSubmit"][0]


def test_a_pinned_message_says_so_in_search(env):
    c, root = env
    _chat(root, [("the zebra question #pin", "the zebra answer")])
    c.app.state.store.rebuild()
    _items(c, "pin")  # adopted on read, like every tag
    from backend import searchlib
    searchlib.forget()
    hits = {h.id: h.meta for h in searchlib.search(c.app.state.store, "zebra") if h.kind == "turn"}
    assert hits[f"{AGENT}#1.user"].get("pinned") is True and "pinned" not in hits[f"{AGENT}#1.agent"]


@pytest.mark.parametrize("tool", ["claude-code", "codex", "opencode", "antigravity"])
def test_carry_budget_with_neighbors(tmp_path: Path, tool: str):
    capture = _capture()
    _chat(tmp_path, [("keep #carry " + "я" * 18_000, "done")])
    cap = capture.TurnCapture(tmp_path, "alpha", AGENT)
    original = cap.give_back_carried("prompt", 1000.0)
    assert len(original) > 15_000
    out = capture.format_signals({"memory_restore_notice": original}, tool, cap=cap, before="Fork", after="Role")
    assert capture.hook_output_fits(tool, out) and out.endswith("\nRole")
    if tool == "opencode":
        assert original in out
    else:
        assert "я" not in out and f"{AGENT}#1" in out and 'pins {kind: "carry"}' in out
        assert ("-byte budget" if tool == "codex" else "-character budget") in out
    assert not hookshared.carried_deliveries(cap.folder)
    cap.acknowledge_output()
    rec, = hookshared.carried_deliveries(cap.folder)
    assert rec["left_out" if tool != "opencode" else "given"] == [f"{AGENT}#1"]


def test_carry_deferred_until_pins_notice_fits(tmp_path: Path):
    capture = _capture()
    _chat(tmp_path, [("keep #carry " + "я" * 6000, "done")])
    cap = capture.TurnCapture(tmp_path, "alpha", AGENT)
    text = cap.give_back_carried("session-start", 1000.0, delivery_key=["s", "compact"])
    out = capture.format_signals({"memory_restore_notice": text, "capture_warnings": ["界" * 3280]},
                                 "codex", cap=cap, before="Fork", after="Role")
    assert capture.hook_output_fits("codex", out) and "Left out" not in out
    cap.acknowledge_output()
    assert not hookshared.carried_deliveries(cap.folder)
    cap = capture.TurnCapture(tmp_path, "alpha", AGENT)
    retry = cap.handle_compaction_restore(via="prompt", session_id="s", turn_number=2)
    out = capture.format_signals({"memory_restore_notice": retry}, "codex", cap=cap)
    assert "Left out" in out and "pins" in out and "я" not in out
    cap.acknowledge_output()
    assert not cap._has_pending_restore_file()
    assert hookshared.carried_deliveries(cap.folder)[0]["given"] == []


def test_carry_budget_whole_messages_or_named_omissions(tmp_path: Path):
    _chat(tmp_path, [("keep #carry " + "я" * 5000, "done")])
    items = hookshared.carried_items(tmp_path, AGENT, tmp_path / "projects/alpha/chats" / AGENT / "chat.md", reply_cap=100)
    for budget in (0, 40, 300, 9872, 12000):
        text, given, left = hookshared.compose_carried(items, budget, measure=lambda s: len(s.encode()), unit="byte")
        assert len(text.encode()) <= budget
        assert (given or left) == [f"{AGENT}#1"]
        if budget >= 12000:
            assert given and "я" * 5000 in text
        elif budget >= 300:
            assert left and f"{AGENT}#1" in text and "pins" in text and "я" not in text
        else:
            assert not text and not given


def test_pinlib_turns_cache_hits_invalidates_bounds_and_is_immutable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """pinlib reuses file_safety.read_changed for chat.md turns: settled files parse once,
    fresh files follow STAMP_SETTLED_S, mid-read edits do not poison the cache, returned
    mappings are immutable, deleted files return empty, and concurrent listings stay safe."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    from backend import file_safety, pinlib
    from backend.db import ViewStore

    def settle(path: Path) -> None:
        at = time.time() - 60
        os.utime(path, (at, at))

    file_safety._kept_reads.clear()
    try:
        root = tmp_path / "data"
        chat_dir = _chat(root, [("first #pin", "reply-1")], agent=AGENT)
        chat_path = chat_dir / "chat.md"
        store = ViewStore(root)
        store.rebuild()
        marklib.adopt(store)

        parse_calls = 0
        real_parse = pinlib.parse_turns

        def spy_parse(path: Path):
            nonlocal parse_calls
            parse_calls += 1
            return real_parse(path)

        monkeypatch.setattr(pinlib, "parse_turns", spy_parse)

        # 1. Freshly written chat.md (within STAMP_SETTLED_S) is NOT cached prematurely.
        r_fresh = pinlib.listing(store, "pin")
        assert r_fresh["items"][0]["text"] == "first #pin"
        assert parse_calls == 1
        pinlib.listing(store, "pin")
        assert parse_calls == 2

        # 2. Once settled, repeated listings parse only once (cache hit in file_safety.read_changed).
        settle(chat_path)
        r1 = pinlib.listing(store, "pin")
        r2 = pinlib.listing(store, "pin")
        assert r1["items"][0]["text"] == "first #pin"
        assert r2 == r1
        assert parse_calls == 3

        # 3. Returned mapping is immutable (MappingProxyType) — callers cannot corrupt cache.
        turns_map = pinlib._Chats(store).turns(AGENT)
        with pytest.raises(TypeError):
            turns_map[999] = ("", "", "")  # type: ignore[index]

        # 4. Appending a new turn invalidates immediately.
        with chat_path.open("a", encoding="utf-8") as fh:
            fh.write("\n## Turn 2 · 2026-11-16T10:02:00\n**User**: second #pin\n**Agent**: reply-2\n")
        settle(chat_path)
        store.rebuild()
        marklib.adopt(store)
        r3 = pinlib.listing(store, "pin")
        assert parse_calls == 4
        assert {i["text"] for i in r3["items"]} == {"first #pin", "second #pin"}

        # 5. Mid-parse concurrent edit of a settled file (stamp_after != stamp_before) does NOT poison cache.
        file_safety._kept_reads.clear()
        mutated_once = False

        def mutating_parse(path: Path):
            nonlocal mutated_once, parse_calls
            parse_calls += 1
            res = real_parse(path)
            if not mutated_once and path == chat_path:
                mutated_once = True
                with chat_path.open("a", encoding="utf-8") as fh:
                    fh.write("\n## Turn 3 · 2026-11-16T10:03:00\n**User**: third #pin\n**Agent**: reply-3\n")
                settle(chat_path)
            return res

        monkeypatch.setattr(pinlib, "parse_turns", mutating_parse)
        mid_turns = pinlib._Chats(store).turns(AGENT)
        assert 3 not in mid_turns
        after_turns = pinlib._Chats(store).turns(AGENT)
        assert 3 in after_turns and after_turns[3][1] == "third #pin"
        before_hit = parse_calls
        assert pinlib._Chats(store).turns(AGENT) is after_turns
        assert parse_calls == before_hit

        # 6. Deleting chat.md returns empty mapping cleanly (never stale cached turns).
        chat_path.unlink()
        assert dict(pinlib._Chats(store).turns(AGENT)) == {}

        # 7. Concurrent listings across threads stay consistent and thread-safe.
        file_safety._kept_reads.clear()
        monkeypatch.setattr(pinlib, "parse_turns", real_parse)
        for idx in range(4):
            d = _chat(root, [(f"chat-{idx} #pin", "ok")], agent=f"cc-thr000{idx}")
            settle(d / "chat.md")
        store.rebuild()
        marklib.adopt(store)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: pinlib._Chats(store).turns(f"cc-thr000{i % 4}")[1][1], range(40)))
        assert len(results) == 40
        assert all(results[i] == f"chat-{i % 4} #pin" for i in range(40))
    finally:
        file_safety._kept_reads.clear()
