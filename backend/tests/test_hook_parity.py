"""The capture hook runs with no server, so it keeps small copies of server
facts. Each copy is held equal to its original here: a copy that drifts makes
the hook and the server disagree about the same message."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app_settings, sessions, standuplib
from backend.entities import ENTITIES
from backend.integration_text import CLAUDE_EVENTS, CODEX_EVENTS, CURSOR_EVENTS
from backend.task_refs import task_ids
from tests.test_hook_python import imported_modules, named_modules

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "scripts" / "hooks"


def _hook():
    spec = importlib.util.spec_from_file_location("sp_capture_parity", _HOOKS / "capture.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sp_capture_parity"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_task_ids_are_found_the_same_way() -> None:
    capture = _hook()
    text = "take tk_e0001002, then tk_alpha_1.2 and dc_e0001001; not xtk_nope or tk_a"
    assert capture._TASK_ID_RE.findall(text) == task_ids(text) == ["tk_e0001002", "tk_alpha_1"]


def test_the_standup_claim_lasts_the_same_time() -> None:
    assert _hook().STANDUP_CLAIM_S == standuplib.CLAIM_MINUTES * 60
    assert _hook().STANDUP_STATE == standuplib.STATE_FILE


def test_setting_defaults_match() -> None:
    capture = _hook()
    specs = {s.key: s for s in app_settings.SPECS}
    for key, default in capture._SETTING_DEFAULTS.items():
        assert specs[f"agent.{key}"].default == default, key
    for key, default in capture._USAGE_SETTING_DEFAULTS.items():
        assert specs[f"usage.{key}"].default == default, key
    assert specs["standup.model"].default == "opus" and specs["standup.ask"].default is True


def test_ping_notice_and_scheduler_share_setting_defaults_and_validation(tmp_path: Path) -> None:
    pings = _hook().pings
    settings = tmp_path / app_settings.SETTINGS_FILENAME
    for ping in ({}, {"interval_minutes": 17.5, "quiet_hours": " 23:10-08:20 "},
                 {"interval_minutes": True, "quiet_hours": "29:00-08:20"},
                 {"interval_minutes": 0, "quiet_hours": ""}):
        settings.write_text(json.dumps({"ping": ping}), encoding="utf-8")
        values = app_settings.load(tmp_path)
        assert pings.settings(tmp_path) == (values["ping.interval_minutes"], values["ping.quiet_hours"])


def test_kept_tags_go_to_the_servers_routes() -> None:
    capture = _hook()
    for kind, (prefix, route) in capture._KEEP_ROUTES.items():
        ent = ENTITIES[kind]
        assert ent.id_prefix == prefix and ent.list_key.replace("_", "-") == route, kind


def test_both_agree_whether_yesterday_is_owed(client: TestClient) -> None:
    capture = _hook()
    store = client.app.state.store
    root = Path(store.data_root)
    then = datetime.now() - timedelta(days=1)
    day = standuplib.yymm_dd(then)
    chat = root / "projects" / "ALPHA" / "chats" / "cc-parity01"
    chat.mkdir(parents=True, exist_ok=True)
    (chat / "meta.json").write_text(json.dumps({"agent_id": "cc-parity01"}), encoding="utf-8")
    (chat / "chat.md").write_text(
        f"# Chat log\n\n---\n\n## Turn 1 · {then:%Y-%m-%d}T09:00:00\n**User**: hi\n**Agent**: hello\n", encoding="utf-8")
    store.rebuild()

    def server_owed() -> bool:
        st = standuplib.state(store, "ALPHA", day)
        return not (st["standup_id"] or st["claimed_by"] or st["postponed"])

    assert server_owed() and capture._standup_owed(root, "ALPHA") is not None
    standuplib.claim(store, "ALPHA", day, "cc-other")
    assert not server_owed() and capture._standup_owed(root, "ALPHA") is None
    (root / standuplib.STATE_FILE).unlink()
    standuplib.postpone(store, "ALPHA", day, 2)
    assert not server_owed() and capture._standup_owed(root, "ALPHA") is None
    (root / standuplib.STATE_FILE).unlink()
    client.post("/api/standups", json={"created_date": standuplib.yymm_dd(datetime.now()), "project": "ALPHA",
                                       "agent_id": "cc-x", "summary": "Done.", "for_date": day})
    store.rebuild()
    assert not server_owed() and capture._standup_owed(root, "ALPHA") is None


def test_every_command_of_the_contract_has_a_notice() -> None:
    """A command added to the contract without a hook notice fails here."""
    import re as _re

    capture = _hook()
    parts = Path(__file__).resolve().parents[2] / "prompts" / "contract"
    commands = set()
    for path in parts.glob("*.md"):
        for line in _re.findall(r"^command:\s*(.+)$", path.read_text(encoding="utf-8"), _re.M):
            tag = _re.sub(r"<[^>]*>", " ", line.partition("|")[0]).strip().lstrip("#")
            commands.add(" ".join(tag.split()))
    noticed = set(capture._COMMANDS) | set(capture._KEEP_ROUTES) | {"evidence"}
    assert commands <= noticed, sorted(commands - noticed)
    skills = {p.name for p in (Path(__file__).resolve().parents[2] / "templates" / "skills").iterdir()}
    assert {s for s, _ in capture._COMMANDS.values() if s} <= skills     # a named skill exists

    note = capture.format_signals({"commands": ["scan", "problem solved"]})
    assert "#scan — the skill make-a-scan holds the steps. Start with MCP tool scan_material." in note
    assert "#problem solved — MCP tool update_entry" in note


def test_every_notice_names_itself_first() -> None:
    """One shape for every notice: `[slightly-parallel] #<command> — …`, so an agent
    can match a notice to the section that teaches it. A notice with no
    command of its own names itself instead (the refresh)."""
    capture = _hook()
    note = capture.format_signals({
        "standup_due": {"date": "2609-21", "messages_n": 2, "chats_n": 1, "model": "sonnet"},
        "decision_hint": "we go with the translator",
        "contract_refresh_due": True,
        "files_due": "sn_1", "architecture_due": "sn_1",
        "kept": [{"kind": "artifact", "id": "ar_1", "folder": "/root/projects/alpha/artifacts"}],
    })
    named = [line.split(" — ")[0] for line in note.splitlines()]
    assert named == ["[slightly-parallel] #standup", "[slightly-parallel] #decision", "[slightly-parallel] refresh",
                     "[slightly-parallel] #scan", "[slightly-parallel] #architecture", "[slightly-parallel] #artifact",
                     "[slightly-parallel] tools"]
    # And it reads on in lower case after the dash, so the sentence is one.
    for line in note.splitlines():
        after = line.split(" — ", 1)
        if len(after) == 2 and after[1][:1].isalpha():
            assert after[1][0].islower(), line[:60]
    # #artifact has a skill like every other command, and the notice names it.
    assert "make-an-artifact" in note
    assert "/projects/alpha/artifacts/<name>/" in note


def test_a_skill_named_in_the_contract_exists() -> None:
    """A part that hands its steps to a skill must name a skill that ships."""
    import re as _re

    root = Path(__file__).resolve().parents[2]
    skills = {p.name for p in (root / "templates" / "skills").iterdir() if p.is_dir()}
    named = set()
    for path in (root / "prompts" / "contract").glob("*.md"):
        named |= set(_re.findall(r"skill[s]? `?([a-z][a-z0-9-]+)`? holds the steps",
                                 path.read_text(encoding="utf-8")))
    assert named and named <= skills, sorted(named - skills)
    assert "make-an-artifact" in named


def test_a_command_is_found_like_a_tag_and_once(tmp_path) -> None:
    capture = _hook()
    cap = capture.TurnCapture(tmp_path, "alpha", "cc-cmd00001")
    got = cap.open_turn("ok let's #scan, and then #page. #scan again; see docs#scan-notes")
    assert got["commands"] == ["scan", "page"]
    cap.complete_turn("done")
    assert cap.open_turn("#problem solved pb_1")["commands"] == ["problem solved"]


# ---------------------------------------------------------------------------
# What is shared is one copy (hookshared.py); what is copied is held equal
# ---------------------------------------------------------------------------


def test_the_hook_and_the_server_use_one_shared_module(tmp_path: Path) -> None:
    from backend import capturewatch, hookshared, mcp, skilllib

    capture = _hook()
    assert capture.shared.__file__ == hookshared.__file__
    sys.modules.setdefault("capture", capture)
    spec = importlib.util.spec_from_file_location("sp_cc_parity", _HOOKS / "claude-code-capture.py")
    cc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cc)
    # The hook's own names are the shared objects, not copies of them.
    shared = cc.shared
    assert cc._SYSTEM_PREFIXES is shared.NOT_OPERATOR
    assert cc._BUILTINS is shared.BUILTIN_COMMANDS
    assert cc.ancestors is shared.ancestors and cc._is_human_prompt is shared.is_human_prompt
    # And so are the server's.
    assert mcp.ancestors is hookshared.ancestors
    assert skilllib.uses_in_record is hookshared.skill_uses and skilllib.local_iso is hookshared.local_iso
    assert sessions._NOT_OPERATOR is hookshared.NOT_OPERATOR
    # One escape for chat.md: the hook writes a message as an import does.
    from backend import sessionimport
    assert capture.escape_content is capture.shared.escape_content
    assert sessionimport.escape_content is hookshared.escape_content
    # Both transcript readers classify records with the shared predicate.
    assert capturewatch.is_claude_transcript_prompt is hookshared.is_claude_transcript_prompt
    assert sessionimport.is_claude_transcript_prompt is hookshared.is_claude_transcript_prompt
    assert shared.NOT_OPERATOR == hookshared.NOT_OPERATOR

    # Every non-operator prefix used by the hook must also be skipped by both readers.
    prompt_at = "2026-11-11T10:00:00Z"
    texts = [("Operator prompt", prompt_at)]
    texts.extend((f"{prefix} example", "2026-11-11T10:01:00Z") for prefix in cc._SYSTEM_PREFIXES)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("".join(json.dumps({
        "type": "user", "timestamp": at, "message": {"role": "user", "content": text},
    }) + "\n" for text, at in texts), encoding="utf-8")
    assert capturewatch.last_prompt(transcript) == capturewatch._utc(prompt_at)
    assert [turn["user"] for turn in sessionimport.claude_turns(transcript)] == ["Operator prompt"]


def test_the_copied_patterns_are_equal() -> None:
    capture = _hook()
    assert capture._BOILERPLATE_RE.pattern == sessions._BOILERPLATE_RE.pattern
    assert capture._TASK_CMD_RE.pattern == sessions.TASK_CMD_RE.pattern
    assert capture._BOILERPLATE_RE.flags == sessions._BOILERPLATE_RE.flags
    # The server's pattern also captures the name in the brackets; the same otherwise.
    assert capture._KEEP_TAG_RE.pattern == sessions.KEEP_TAG_RE.pattern.replace("(?:\\(([^)\\n]{1,80})\\))", "(?:\\([^)\\n]{1,80}\\))")
    assert capture._EVIDENCE_RE.flags == sessions.DONE_TAG_RE.flags


def test_the_braces_and_the_membership_fold_are_one_copy() -> None:
    """#task / #now braces: the hook reads them with the
    server's functions, loaded from the same files, and the same pattern
    picks the tag (tests/test_membership_braces.py runs one table through both)."""
    from backend import hookshared, membership_fold
    capture = _hook()
    for name in ("task_braces", "resolve_braces", "pick_task_hit"):
        assert getattr(capture.shared, name).__code__.co_code == getattr(hookshared, name).__code__.co_code, name
    fold = capture._membership_fold()
    assert Path(fold.__file__).resolve() == Path(membership_fold.__file__).resolve()
    for name in ("fold", "aliases", "read"):
        assert getattr(fold, name).__code__.co_code == getattr(membership_fold, name).__code__.co_code, name
    assert sessions.task_hit("#task {a} x #now {b} y").group(1) == "now"


def test_team_tags_share_one_parser_across_hook_and_server() -> None:
    from backend import hookshared
    from backend.agentops import team_tags

    capture = _hook()
    assert set(hookshared.TEAM_COMMANDS) <= set(capture._COMMANDS)
    assert team_tags.TEAM_COMMANDS == hookshared.TEAM_COMMANDS
    assert capture.shared.parse_team_tag.__code__.co_code == hookshared.parse_team_tag.__code__.co_code
    assert team_tags.parse_team_tag is hookshared.parse_team_tag
    assert capture.shared.team_tag_only.__code__.co_code == hookshared.team_tag_only.__code__.co_code

    assert hookshared.parse_team_tag("#team {Atlas}") == {"cmd": "team", "team_name": "Atlas"}
    assert hookshared.parse_team_tag("#team Atlas") == {"cmd": "team", "team_name": "Atlas"}
    assert hookshared.parse_team_tag("check status #team in this chat") == {"cmd": "team", "team_name": ""}
    assert hookshared.parse_team_tag("join #team {Atlas} please") == {"cmd": "team", "team_name": "Atlas"}
    assert hookshared.parse_team_tag("#team-role") == {"cmd": "team-role", "team_name": ""}
    assert hookshared.parse_team_tag("#team-permissions") == {"cmd": "team-permissions", "team_name": ""}
    assert hookshared.team_tag_only("#team {Atlas}") is True
    assert hookshared.team_tag_only("#team Atlas") is True
    assert hookshared.team_tag_only("join #team {Atlas} please") is False


def test_the_shared_module_needs_nothing_but_python() -> None:
    """The hooks load them by path with the operator's own Python: no package
    around them, no third-party import (hookshared; chatstore, where every
    chat folder's path is built; membership_fold, the one reading of an
    agent's projects)."""
    import ast
    import subprocess

    # Discover path loads in every hook and the standalone bootstrap scripts
    # that also run without backend dependencies. Other scripts
    # use backend paths as ordinary data, including checkout validation.
    repo = Path(__file__).resolve().parents[2]
    bootstrap = [
        repo / "scripts" / name
        for name in ("ci/server_address.py", "fresh_user/common.py", "fresh_user/core_mcp.py")
    ]
    hooks = sorted(_HOOKS.rglob("*.py"))
    loaded = {path.stem for script in [*hooks, *bootstrap]
              for path in named_modules(ast.parse(script.read_text(encoding="utf-8")))}
    assert {"hookshared", "chatstore", "membership_fold", "mcp_args"} <= loaded, loaded
    for name in sorted(loaded):
        path = repo / "backend" / "backend" / f"{name}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = set()
        for node in tree.body:     # what loading the file runs (a function's own imports wait)
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names.add((node.module or "").split(".")[0])
        assert names <= set(sys.stdlib_module_names), (name, names - set(sys.stdlib_module_names))
        # And it loads by path, as the hook loads it: no package around it,
        # no site-packages at all (-S), the operator's own Python.
        code = ("import importlib.util, sys; p = sys.argv[1]; "
                "s = importlib.util.spec_from_file_location('probe', p); m = importlib.util.module_from_spec(s); "
                "s.loader.exec_module(m)")
        got = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(path)], capture_output=True, text=True, timeout=10)
        assert got.returncode == 0, (name, got.stderr[-400:])

    # Hooks also import package modules inside event handlers. Walk the
    # full syntax tree so imports in functions are included, then let Python
    # load the transitive runtime dependencies with site-packages disabled.
    packaged = imported_modules()
    assert {"backend.agent_roles", "backend.agentops.message_gate"} <= packaged
    code = "import importlib, sys; sys.path.insert(0, sys.argv[1]); importlib.import_module(sys.argv[2])"
    for name in sorted(packaged):
        got = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(repo / "backend"), name],
                             capture_output=True, text=True, timeout=10)
        assert got.returncode == 0, (name, got.stderr)


@pytest.mark.parametrize(("tool", "events"), [
    ("claude-code", CLAUDE_EVENTS),
    ("codex", CODEX_EVENTS),
    ("cursor", CURSOR_EVENTS),
])
def test_capture_events_need_nothing_but_python(tmp_path: Path, tool: str, events: tuple[str, ...]) -> None:
    import subprocess

    root = tmp_path / "data"
    root.mkdir()
    session = "11111111-0000-4000-8000-222222222222"
    transcript = tmp_path / (f"rollout-{session}.jsonl" if tool == "codex" else f"{session}.jsonl")
    transcript.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": session}}) + "\n" if tool == "codex" else "",
        encoding="utf-8",
    )
    payload = {
        "session_id": session, "conversation_id": session, "transcript_path": str(transcript),
        "cwd": str(tmp_path), "workspace_roots": [str(tmp_path)],
        "prompt": "The isolated hook prompt", "last_assistant_message": "The isolated hook reply",
        "source": "resume",
    }
    if tool == "cursor":
        script, args = "cursor-capture.py", []
    else:
        script, args = "claude-code-capture.py", ["--tool", tool]
    errors = root / ".capture" / "errors.jsonl"
    for event in events:
        got = subprocess.run(
            [sys.executable, "-I", "-S", "-X", "utf8", str(_HOOKS / script),
             "--project", "alpha", "--data-root", str(root), *args],
            input=json.dumps({**payload, "hook_event_name": event}), capture_output=True,
            encoding="utf-8", timeout=15,
        )
        assert got.returncode == 0, (event, got.stdout, got.stderr)
        assert not errors.exists(), (event, errors.read_text(encoding="utf-8"))
    [chat] = root.glob("projects/*/chats/*/chat.md")
    captured = chat.read_text(encoding="utf-8")
    assert payload["prompt"] in captured and payload["last_assistant_message"] in captured


def test_the_model_settings_take_a_typed_model_name() -> None:
    from backend import app_settings
    assert app_settings.coerce("standup.model", "opus") == "opus"
    assert app_settings.coerce("standup.model", " claude-opus-5-5 ") == "claude-opus-5-5"
    assert app_settings.coerce("map.model", "gpt-5.1-codex") == "gpt-5.1-codex"
    for bad in ("", "two words", "x" * 90, "rm -rf /"):
        try:
            app_settings.coerce("standup.model", bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")
    try:
        app_settings.coerce("terminal.agent", "something")   # an ordinary choice stays strict
    except ValueError:
        pass
    else:
        raise AssertionError("an ordinary choice took a free value")


def test_now_with_a_column_is_one_command_with_its_own_notice(tmp_path) -> None:
    """#now-todo is noticed as itself, not as #now: the agent files the
    message there and does not start on it."""
    capture = _hook()
    cap = capture.TurnCapture(tmp_path, "alpha", "cc-nowcol01")
    assert cap.open_turn("the login drops, look later #now-todo")["commands"] == ["now-todo"]
    note = capture.format_signals({"commands": ["now-todo"]})
    assert "#now-todo — the skill write-a-task" in note and "status todo" in note and "not started" in note
    assert "title, tags and status todo, no description" in note and "status agent, with a description" in note
    assert "title, tags and status doing, no description" in capture.format_signals({"commands": ["now"]})


def test_done_notice_shows_confirmed_tasks_and_doubt_with_the_copyable_command(monkeypatch) -> None:
    capture = _hook()
    seen = []

    def read(root, agent, turn):
        seen.append((root, agent, turn))
        return {
            "turn": turn, "tasks": [{"id": "tk_closed", "result": "moved"}],
            "doubt": [{"id": "tk_foreign", "reason": "other_project"}, {"id": "tk_paste", "reason": "mentioned"}],
            "confirmation": "#done tk_foreign tk_paste",
        }

    monkeypatch.setattr(capture, "_read_done_outcome", read, raising=False)
    note = capture.format_signals({"commands": ["done"], "done_lookup": ("/sandbox", "cc-test"), "turn_number": 8})
    assert seen == [("/sandbox", "cc-test", 8)]
    assert "Closed tk_closed." in note
    assert "tk_foreign (not a project of this agent)" in note
    assert "tk_paste (mentioned outside the explicit list)" in note
    assert "\n#done tk_foreign tk_paste\n" in note


def test_done_notice_can_fall_back_to_the_mcp_tool(monkeypatch) -> None:
    capture = _hook()
    monkeypatch.setattr(capture, "_read_done_outcome", lambda *_args: {}, raising=False)
    note = capture.format_signals({"commands": ["done"], "done_lookup": ("/sandbox", "cc-test"), "turn_number": 8})
    assert "#done" in note and "MCP tool task_control {op: \"after_done\"}" in note


# ---------------------------------------------------------------------------
# Canonical agent ID prefix matrix & guards
# ---------------------------------------------------------------------------

_AGENT_ID_SAMPLES: list[tuple[str, str, str, str, str]] = [
    ("cc", "cc-1111aaaa", "claude-code", "Claude Code", "claude"),
    ("codex", "codex-2222bbbb", "codex", "Codex", "codex"),
    ("oc", "oc-3333c4d5", "opencode", "OpenCode", "opencode"),
    ("cursor", "cursor-4444dddd", "cursor", "Cursor", "cursor"),
    ("ag", "ag-5555eeee", "antigravity", "Antigravity", "antigravity"),
]


def test_agent_id_samples_cover_every_declared_prefix() -> None:
    from backend import hookshared

    assert [row[0] for row in _AGENT_ID_SAMPLES] == list(hookshared.AGENT_PREFIXES)


@pytest.mark.parametrize("prefix,sample,tool,label,kind", _AGENT_ID_SAMPLES)
def test_every_agent_prefix_across_backend_places(
    prefix: str, sample: str, tool: str, label: str, kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import checkup, hookshared, logbook, msgdeliver, terminal_limit, usagebackfill, usagelib

    assert hookshared.agent_prefix_of(sample) == prefix
    assert hookshared.agent_tool_of(sample) == tool
    assert hookshared.agent_label_of(sample) == label
    assert hookshared.agent_terminal_kind_of(sample) == kind
    assert hookshared.is_agent_id(sample) is True
    assert hookshared.AGENT_ID_LOOSE_RE.fullmatch(sample) is not None

    assert logbook.shape(f"/api/agent/{sample}/meta") == "/api/agent/{id}/meta"
    assert terminal_limit.kind_of({"agent_id": sample}) == kind
    assert kind in terminal_limit.KINDS
    assert usagebackfill._tool_of({}, sample) == tool
    assert msgdeliver._tool_of_agent(sample) == tool
    assert checkup.TOOL_OF[prefix] == kind
    assert usagelib.TOOL_LABELS[tool] == label

    scripts_dir = str(_REPO / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import verify  # noqa: PLC0415

    monkeypatch.setenv("SP_AGENT_ID", sample)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    assert verify.hub_identity()["agent_id"] == sample


def test_terminal_limit_program_fallback_covers_antigravity_and_cursor() -> None:
    from backend import terminal_limit

    assert terminal_limit.kind_of({"program": "agy"}) == "antigravity"
    assert terminal_limit.kind_of({"command": "antigravity --chat"}) == "antigravity"
    assert terminal_limit.kind_of({"command": "cursor-agent -p"}) == "cursor"
    assert terminal_limit.kind_of({"program": "zsh"}) == "shell"


def test_empty_meta_tool_falls_back_to_agent_prefix_for_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agentlist.project_agents, terminal_hub._resume_agent/_resume_of, and
    /api/terminal/resumable infer tool from prefix when meta.tool is blank."""
    from backend import agentlist, terminal_hub
    from backend.server import create_app

    proj = tmp_path / "projects" / "demo"
    chat = proj / "chats" / "ag-5555eeee"
    chat.mkdir(parents=True)
    (chat / "meta.json").write_text(
        '{"agent_id": "ag-5555eeee", "agent_name": "agy-chat", "project": "demo", '
        '"tool": "", "session_ref": "conv-5555eeee", "cwd": "/tmp", "last_active": "2026-12-01T10:00:00"}',
        encoding="utf-8",
    )
    (chat / "chat.md").write_text("# demo · ag-5555eeee\n", encoding="utf-8")

    monkeypatch.setenv("SP_TERMINAL_ENABLED", "1")
    app = create_app(tmp_path, watch=False, run_monitor=False)
    with TestClient(app) as client:
        store = app.state.store
        listed = agentlist.project_agents(store, "demo")
        assert len(listed) == 1
        assert listed[0]["tool"] == "antigravity"
        assert listed[0]["resumable"] is True

        _, cmd = terminal_hub._resume_agent(store, "ag-5555eeee")
        assert cmd == "agy --conversation conv-5555eeee"
        assert terminal_hub._resume_of(store, {"agent_id": "ag-5555eeee"}) == "agy --conversation conv-5555eeee"

        resp = client.get("/api/terminal/resumable", params={"project": "demo"})
        assert resp.status_code == 200, resp.text
        chats = resp.json()["chats"]
        assert len(chats) == 1
        assert chats[0]["agent_id"] == "ag-5555eeee"
        assert chats[0]["tool"] == "antigravity"


@pytest.mark.parametrize("bad,logbook_unchanged", [
    ("", False),
    (None, False),
    ("oc-assigned", True),
    ("ag-zzzzzzzz", True),
    ("cc-1111AAAA", True),
    ("ag-1234", True),
    ("ag-123456789", False),
    ("unknown-1111aaaa", True),
    ("ag_1111aaaa", False),
])
def test_invalid_agent_ids_rejected(bad: str | None, logbook_unchanged: bool) -> None:
    from backend import hookshared, logbook

    assert hookshared.is_agent_id(bad) is False
    if bad and logbook_unchanged:
        assert logbook.shape(f"/api/agent/{bad}") == f"/api/agent/{bad}"


def test_frontend_desktop_and_backend_prefix_lists_stay_in_sync() -> None:
    from backend import hookshared

    ts_text = (_REPO / "frontend" / "src" / "utils" / "agentLabel.ts").read_text(encoding="utf-8")
    ts_prefixes = re.findall(r"prefix:\s*'([a-z]+)'", ts_text)
    assert ts_prefixes == list(hookshared.AGENT_PREFIXES)

    desktop_text = (_REPO / "desktop" / "agent-terminal.js").read_text(encoding="utf-8")
    m = re.search(r"const AGENT = /\^(.+)\$/", desktop_text)
    assert m is not None, "desktop/agent-terminal.js AGENT regex missing"
    desktop_re = re.compile(rf"^{m.group(1)}$")
    for _, sample, *_ in _AGENT_ID_SAMPLES:
        assert desktop_re.match(sample), f"desktop/agent-terminal.js missed {sample}"
    for bad in ("oc-assigned", "ag-zzzzzzzz", "bad-1111aaaa"):
        assert desktop_re.match(bad) is None


_PRIVATE_PREFIX_ALT_RE = re.compile(r"(?:\b(?:cc|codex|oc|cursor|ag)\|(?:cc|codex|oc|cursor|ag)\b)")
_PRIVATE_STARTSWITH_CHAIN_RE = re.compile(
    r"""startswith\(["'](?:cc|codex|oc|cursor|ag)-["']\)[^\n]{0,200}startswith\(["'](?:cc|codex|oc|cursor|ag)-["']\)"""
)
_PRIVATE_PREFIX_MAP_RE = re.compile(
    r"""["'](?:(?:cc|oc|ag)-?|(?:codex|cursor)-)["']\s*:\s*["'](?:claude-code|claude|codex|opencode|cursor|antigravity)["']"""
)


def test_no_private_agent_prefix_lists_in_backend_or_scripts() -> None:
    offenders: list[str] = []
    skip_dirs = {"tests", "demo", "fresh_user", "hooks"}
    skip_files = {
        _REPO / "backend" / "backend" / "hookshared.py",
        _REPO / "scripts" / "tmp_cleanup.py",
    }
    for base in (_REPO / "backend" / "backend", _REPO / "scripts"):
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if path in skip_files or any(part in skip_dirs for part in path.relative_to(base).parts):
                continue
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(_REPO).as_posix()
            for lineno, line in enumerate(text.splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if _PRIVATE_PREFIX_ALT_RE.search(line) or _PRIVATE_STARTSWITH_CHAIN_RE.search(line):
                    offenders.append(f"{rel}:{lineno}: {line.strip()}")
            if len(_PRIVATE_PREFIX_MAP_RE.findall(text)) >= 2:
                offenders.append(f"{rel}: private prefix→tool mapping (use backend.hookshared)")
    assert offenders == [], "private agent id prefix list found outside backend/backend/hookshared.py:\n" + "\n".join(offenders)
