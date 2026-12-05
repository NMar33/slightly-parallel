"""The capture hook runs with no server, so it keeps small copies of server
facts. Each copy is held equal to its original here: a copy that drifts makes
the hook and the server disagree about the same message."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app_settings, sessions, standuplib
from backend.entities import ENTITIES
from backend.integration_text import CLAUDE_EVENTS, CODEX_EVENTS, CURSOR_EVENTS
from backend.task_refs import task_ids

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"


def _hook():
    spec = importlib.util.spec_from_file_location("sp_capture_parity", _HOOKS / "capture.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sp_capture_parity"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_task_ids_are_found_the_same_way() -> None:
    capture = _hook()
    text = "take tk_0e571cfa, then tk_alpha_1.2 and dc_98ae726a; not xtk_nope or tk_a"
    assert capture._TASK_ID_RE.findall(text) == task_ids(text) == ["tk_0e571cfa", "tk_alpha_1"]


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
    """#task / #now braces (tk_d1d25a4d step 3): the hook reads them with the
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


def test_the_shared_module_needs_nothing_but_python() -> None:
    """The hooks load them by path with the operator's own Python: no package
    around them, no third-party import (hookshared; chatstore, where every
    chat folder's path is built; membership_fold, the one reading of an
    agent's projects)."""
    import ast
    import re
    import subprocess

    # Discover path loads in every hook and the standalone bootstrap scripts
    # that also run without backend dependencies (tk_0b8a32d2). Other scripts
    # use backend paths as ordinary data, including checkout validation.
    repo = Path(__file__).resolve().parents[2]
    bootstrap = [
        repo / "scripts" / name
        for name in ("ci/server_address.py", "fresh_user/common.py", "fresh_user/core_mcp.py")
    ]
    hooks = sorted(_HOOKS.rglob("*.py"))
    loaded = set()
    for script in [*hooks, *bootstrap]:
        text = script.read_text(encoding="utf-8")
        loaded |= set(re.findall(r'_backend_module\("([a-z_]+)"\)', text))
        loaded |= set(re.findall(r'"backend" / "backend" / "([a-z_]+)\.py"', text))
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
    packaged = set()
    for hook in hooks:
        for node in ast.walk(ast.parse(hook.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                packaged.update(alias.name for alias in node.names if alias.name.startswith("backend."))
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "backend":
                    packaged.update(f"backend.{alias.name}" for alias in node.names)
                elif node.module.startswith("backend."):
                    packaged.add(node.module)
    assert "backend.agent_roles" in packaged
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
    assert "title and tags only" in capture.format_signals({"commands": ["now"]})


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
    assert "#done" in note and "MCP tool task_done" in note
