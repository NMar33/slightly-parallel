"""The pinned agent CLIs, driven through their actual interactive PTYs."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from contextlib import ExitStack, closing
from pathlib import Path

import pytest
import uvicorn

from backend import setup_commands
from backend import skilllib
from backend.routers import setup
from backend.server import create_app

REPO = Path(__file__).resolve().parents[2]
_REAL_INTERACTIVE_ONLY = pytest.mark.skipif(
    os.environ.get("SP_REAL_INTERACTIVE") != "1",
    reason="the pinned interactive CLI CI job owns this check",
)


@pytest.fixture(autouse=True)
def prepared_opencode_sdk(request: pytest.FixtureRequest, monkeypatch) -> Path | None:
    """Setup installs the pinned SDK before these offline CLI tests run."""
    callspec = getattr(request.node, "callspec", None)
    cli = callspec.params.get("cli") if callspec is not None else None
    if cli not in {"opencode", "opencode-run"}:
        return None
    seed = os.environ.get("SP_OPENCODE_SDK_SEED")
    if not seed or not Path(seed).is_dir():
        pytest.skip("offline OpenCode test needs a prepared SDK directory in SP_OPENCODE_SDK_SEED")
    monkeypatch.syspath_prepend(str(REPO / "scripts" / "fresh_user"))
    from agents import OpenCodeSDKError, tools, validate_opencode_sdk

    try:
        validate_opencode_sdk(Path(seed), tools()["opencode"].version())
    except OpenCodeSDKError as exc:
        pytest.skip(f"offline OpenCode test needs a prepared SP_OPENCODE_SDK_SEED: {exc}")
    return Path(seed)


def _serve(stack, server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stack.callback(server.server_close)
    stack.callback(server.shutdown)
    return server.server_address[1]


@_REAL_INTERACTIVE_ONLY
@pytest.mark.parametrize("cli", ["claude-code", "codex", "opencode", "opencode-run"])
def test_interactive_cli_captures_turns_and_board_commands(cli, prepared_opencode_sdk, monkeypatch, tmp_path):
    for folder in (REPO / "scripts" / "ci", REPO / "scripts" / "fresh_user"):
        monkeypatch.syspath_prepend(str(folder))
    import stub_agent_turn as plan
    import stub_model
    import stub_responses
    from agents import give_login, tools
    from common import Space, chatstore, eventually, free_port, get, http, wait_for
    from interactive import CLAUDE_MCP_ACCEPTED, _last_reply, _ready, _wait_for_turn
    from screen import COLS, ENTER, Screen, codex_pty_args
    from stages import make_sample

    headless = cli == "opencode-run"
    if headless:
        cli = "opencode"
        adapter = tmp_path / "slow-capture.py"
        adapter.write_text(
            "import runpy, sys, time\n"
            "if sys.argv[sys.argv.index('--phase') + 1] == 'complete':\n"
            "    time.sleep(2)\n"
            f"sys.argv[0] = {str(setup_commands._CAPTURE_CLI)!r}\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n", encoding="utf-8",
        )
        monkeypatch.setattr(setup_commands, "_CAPTURE_CLI", adapter)
    drive_trust = cli == "claude-code" and os.environ.get("SP_TEST_CLAUDE_TRUST") == "1"
    space = Space(tmp_path, free_port())
    space.home.mkdir()
    space.data.mkdir()
    make_sample(space)
    tool = tools()[cli]
    binary = shutil.which(tool.binary)
    assert binary, f"{cli} must be installed for this test"
    monkeypatch.setenv("SP_PORT", str(space.port))
    # Setup's global Codex path must stay in the throwaway profile even when
    # the product server and the test share the same interpreter.
    codex_config = space.home / ".codex" / "config.toml"
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", codex_config)
    monkeypatch.setattr(setup_commands, "_MCP_PYTHON", Path(sys.executable))
    monkeypatch.setenv("CODEX_HOME", str(codex_config.parent))
    model_log, trace = tmp_path / "model.jsonl", tmp_path / "terminal.log"
    with ExitStack() as stack:
        provider = stub_responses if cli == "codex" else stub_model
        port = _serve(stack, provider.serve(0, str(model_log), interactive=True))
        endpoint = f"http://127.0.0.1:{port}"
        app = create_app(data_root=space.data, watch=True, run_monitor=False)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=space.port, log_level="error"))
        web = threading.Thread(target=server.run, daemon=True)
        web.start()

        def stop_app():
            server.should_exit = True
            web.join(timeout=10)

        stack.callback(stop_app)
        assert wait_for(space, "/api/health", 15), "Slightly Parallel did not start"
        http(space.url + "/api/setup/integrate", {"project_code": "cli", "project_dir": str(space.sample),
                                                tool.integrate_flag: True, "write_claude_hooks": cli == "claude-code",
                                                "write_claude_statusline": False})
        env = space.env()
        env.update(HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", ALL_PROXY="http://127.0.0.1:9",
                   NO_PROXY="127.0.0.1,localhost")
        args = [binary]
        if cli == "codex":
            codex_config.parent.mkdir(exist_ok=True)
            mcp = codex_config.read_text(encoding="utf-8")
            codex_config.write_text('model = "stub-model"\nmodel_provider = "stub"\n'
                                    'disable_paste_burst = true\n'
                                    '[model_providers.stub]\nname = "stub"\nwire_api = "responses"\n'
                                    f'base_url = "{endpoint}/v1"\n\n{mcp}',
                                    encoding="utf-8")
            args = codex_pty_args(binary)
        elif cli == "claude-code":
            monkeypatch.setenv("ANTHROPIC_API_KEY", "sp-local-model-test-credential")
            give_login(tool, space.home, space, env)
            profile = space.home / ".claude.json"
            values = json.loads(profile.read_text(encoding="utf-8"))
            project = space.sample.resolve()
            values.update(theme="dark", hasCompletedOnboarding=True, projects={})
            if not drive_trust:
                values["projects"] = {path: {"hasTrustDialogAccepted": True}
                                      for path in {str(project), project.as_posix()}}
            profile.write_text(json.dumps(values), encoding="utf-8")
            if not drive_trust:
                (space.home / "settings.json").write_text('{"enableAllProjectMcpServers":true}', encoding="utf-8")
            env.update(CLAUDE_CONFIG_DIR=str(space.home), ANTHROPIC_BASE_URL=endpoint, DISABLE_TELEMETRY="1",
                       CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", ENABLE_TOOL_SEARCH="false")
            args += ["--session-id", tool.session, "--mcp-config", ".mcp.json", "--permission-mode", "default",
                     "--allowedTools", "mcp__slightly-parallel"]
        else:
            tool.prepare_interactive(space, space.sample, env, sdk_seed=prepared_opencode_sdk)
            if not headless:
                version = skilllib.read_version(app.state.store, skilllib.builtin_id("write-a-task"))
                assert version is not None, "the shipped write-a-task skill was not seeded"
                skill = space.sample / ".opencode/skills/write-a-task/SKILL.md"
                skill.parent.mkdir(parents=True)
                skill.write_text(version["skill_md"], encoding="utf-8")
            model = "anthropic/claude-sonnet-4-5"
            path = space.sample / "opencode.json"
            config = json.loads(path.read_text(encoding="utf-8"))
            config.update(provider={"anthropic": {"options": {"baseURL": f"{endpoint}/v1"}}},
                          enabled_providers=["anthropic"], autoupdate=False, model=model, small_model=model)
            path.write_text(json.dumps(config), encoding="utf-8")
            env.update(ANTHROPIC_API_KEY="sp-local-model-test-credential", OPENCODE_DISABLE_MODELS_FETCH="1")
            env.update(tool.extra_env())
            args += ["--model", model]

        if headless:
            prompt = "Say hello for sp-stub-hello."
            turn = tool.say(prompt, model, space, env, 40)
            assert turn.ok and turn.text == plan.REPLY, turn.error or turn.text
            agent = f"oc-{tool.session[-8:].lower()}"
            chat = chatstore.folder(space.data, "cli", agent) / "chat.md"
            assert _last_reply(chat, prompt) == plan.REPLY
            assert chat.read_text(encoding="utf-8").count("\n## Turn ") == 1
            meta = json.loads(chat.with_name("meta.json").read_text(encoding="utf-8"))
            assert meta["helper_kind"] == "opencode-run"
            # Capture uses OpenCode's parent link to distinguish subagents.
            # This top-level session must exist and have no parent.
            db = Path(env["XDG_DATA_HOME"]) / "opencode" / "opencode.db"
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
                parent = connection.execute("SELECT parent_id FROM session WHERE id = ?", (tool.session,)).fetchone()
            assert parent == (None,), f"unexpected parent for OpenCode session {tool.session}: {parent}"
            return

        terminal = Screen(args, space.sample, env, trace=trace, reply_to_kitty_query=cli != "claude-code")
        stack.callback(terminal.close)
        layer = "L1"
        verdicts: dict[str, str] = {}
        try:
            answered: list[str] = []
            assert _ready(terminal, tool, 40, answered, codex_config if cli == "codex" else None), terminal.rendered
            if drive_trust:
                assert "Claude Code project folder trusted" in answered, answered
                assert CLAUDE_MCP_ACCEPTED in answered, answered
            verdicts[layer] = "pass"
            layer = "L2"
            chats = space.data / "projects/cli/chats"
            chat = None

            def prompt(text):
                nonlocal chat
                terminal.send(text, paste=cli == "claude-code" and len(text) > COLS)
                assert terminal.wait_for(text, 8, tool=cli), f"{cli} did not display the prompt: {terminal.rendered}"
                terminal.send(ENTER)
                approved = False

                def captured():
                    nonlocal chat, approved
                    frame = terminal.rendered if cli == "codex" and not approved else ""
                    if ("› 1. Allow" in frame and any(
                        f'Allow the slightly-parallel MCP server to run tool "{name}"?' in frame
                        for name in ("write_entry", "task_done")
                    )):
                        approved = True
                        terminal.send(ENTER)
                        return False
                    matches = [path for path in chats.glob(f"{tool.id_prefix}*/chat.md")
                               if _last_reply(path, text) == plan.REPLY]
                    if len(matches) != 1 or (chat is not None and matches[0] != chat):
                        return False
                    chat = matches[0]
                    return True

                error = _wait_for_turn(terminal, captured, 40)
                if error and cli == "claude-code" and chat and len(text) > COLS:
                    from common import redact_diagnostics

                    turn = chat.read_text(encoding="utf-8").rsplit("\n## Turn ", 1)[-1]
                    user = turn.partition("\n**User**: ")[2].partition("\n**Agent**: ")[0]
                    print(f"Claude paste: bracketed={terminal.bracketed_paste}, captured={redact_diagnostics(user[:2000])!r}")
                assert not error, f"{error}: {text}\n{terminal.rendered}"

            prompt("Say hello for sp-stub-hello.")
            verdicts[layer] = "pass"
            layer = "L3"
            marker = "sp-stub-task-skill" if cli == "opencode" else "sp-stub-task"
            task = f"#task {plan.TITLE}. {marker}"
            if cli in {"opencode", "claude-code"}:
                repeats = 8 if cli == "opencode" else 28
                task += " " + " ".join(f"Keep the captured prompt intact through wrap {index}." for index in range(repeats))
            prompt(task)
            cards = get(space, "/api/tasks?project=cli")["tasks"]
            assert len(cards) == 1 and cards[0]["title"] == plan.TITLE and cards[0]["agent_id"] == chat.parent.name
            if cli == "opencode":
                # At this point there have been only two turns. The task's
                # Messages requests send back first the MCP result, then both
                # results in order before the final text captured by prompt().
                requests = [json.loads(line) for line in model_log.read_text(encoding="utf-8").splitlines()]
                receipts = [row["tool_results"] for row in requests if row.get("tool_results")]
                assert len(receipts) == 2, receipts
                created, loaded = receipts
                assert len(created) == 1 and len(loaded) == 2 and loaded[:1] == created, receipts
                assert cards[0]["status"] == "agent"
                for field in ("id", "title", "agent_id", "status"):
                    assert f'"{field}": {json.dumps(cards[0][field])}' in created[0], created[0]
                assert loaded[1].startswith('<skill_content name="write-a-task">'), loaded[1]
                assert "# Skill: write-a-task" in loaded[1], loaded[1]
            prompt(f"#decision {plan.DECISION} sp-stub-decision")
            decisions = get(space, "/api/decisions?project=cli")["decisions"]
            assert len(decisions) == 1 and decisions[0]["decision_text"] == plan.DECISION
            assert decisions[0]["agent_id"] == chat.parent.name
            rules_before = {row["id"] for row in get(space, "/api/rules?project=cli")["rules"]}
            prompt(f"#rule {plan.RULE}")
            rules = eventually(lambda: [row for row in get(space, "/api/rules?project=cli")["rules"]
                                        if row["id"] not in rules_before], seconds=8)
            assert len(rules) == 1 and rules[0]["l1"] == plan.RULE, rules
            # The operator's prompt hook moves the task. The MCP call reads
            # the result and acknowledges it, without moving another task.
            prompt(f"#done {cards[0]['id']} sp-stub-done {cards[0]['id']}")
            final = get(space, "/api/tasks?project=cli")["tasks"]
            assert len(final) == 1 and final[0]["id"] == cards[0]["id"] and final[0]["status"] == "done"
            assert sum('"method": "POST"' in line for line in model_log.read_text(encoding="utf-8").splitlines()) >= 5
            # These real clients wrote into this test's temporary home. Apply
            # the format checks to their output as well as the example records.
            if cli == "claude-code":
                from tests.test_injected_prompts import check_typed_claude_prompts
                from tests.test_queued_messages import queued_prompt_markers

                transcripts = list((Path(env["CLAUDE_CONFIG_DIR"]) / "projects").glob("*/*.jsonl"))
                check_typed_claude_prompts(transcripts)
                for transcript in transcripts:
                    queued_prompt_markers(transcript)
            if cli == "codex":
                from tests.test_injected_prompts import check_codex_rollout

                rollouts = list((Path(env["CODEX_HOME"]) / "sessions").rglob("rollout-*.jsonl"))
                assert rollouts
                for rollout in rollouts:
                    check_codex_rollout(rollout)
            verdicts[layer] = "pass"
        except BaseException:
            verdicts[layer] = "fail"
            for later in ("L1", "L2", "L3"):
                verdicts.setdefault(later, f"blocked by {layer}")
            raise
        finally:
            print(f"{cli}: {json.dumps(verdicts)}", flush=True)
            terminal.save_frame("last frame")
            if output := os.environ.get("SP_INTERACTIVE_ARTIFACTS"):
                folder = Path(output) / cli
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "layers.json").write_text(json.dumps(verdicts, indent=2) + "\n", encoding="utf-8")
                for path in (trace, model_log):
                    if path.is_file():
                        shutil.copy2(path, folder / path.name)


@_REAL_INTERACTIVE_ONLY
@pytest.mark.parametrize("cli", ["claude-code", "codex", "opencode"])
def test_cli_runs_full_core_against_the_local_model(cli, monkeypatch, tmp_path):
    for folder in (REPO / "scripts" / "ci", REPO / "scripts" / "fresh_user"):
        monkeypatch.syspath_prepend(str(folder))
    import stub_model
    import stub_responses
    from agents import tools
    from common import Report, Space, free_port, get, http, wait_for
    from core_mcp import FIXTURE_TOOL, Plan
    from interactive import smoke
    from stages import make_sample

    space = Space(tmp_path, free_port())
    space.home.mkdir()
    space.data.mkdir()
    if os.name == "nt":
        space.clone.mkdir()
        shutil.copy2(REPO / "SLIGHTLY-PARALLEL.md", space.clone / "SLIGHTLY-PARALLEL.md")
    make_sample(space)
    tool = tools()[cli]
    config = space.home / ".codex" / "config.toml"
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", config)
    monkeypatch.setattr(setup_commands, "_MCP_PYTHON", Path(sys.executable))
    monkeypatch.setenv("SP_PORT", str(space.port))
    monkeypatch.setenv("CODEX_HOME", str(config.parent))

    from stub_core import CoreModel

    with ExitStack() as stack:
        app = create_app(data_root=space.data, watch=True, run_monitor=False)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=space.port, log_level="error"))
        web = threading.Thread(target=server.run, daemon=True)
        web.start()

        def stop():
            server.should_exit = True
            web.join(timeout=10)

        stack.callback(stop)
        assert wait_for(space, "/api/health", 15)
        http(space.url + "/api/setup/integrate", {"project_code": "calc", "project_dir": str(space.sample),
                                                 tool.integrate_flag: True, "write_claude_hooks": cli == "claude-code",
                                                 "write_claude_statusline": False})
        policy = Plan(space.root)
        model = CoreModel(policy, lambda rule: get(space, f"/api/rules?project={rule['project']}")["rules"],
                          workspace_shell=space.sample if os.name == "nt" else None)
        provider = stub_responses if cli == "codex" else stub_model
        port = _serve(stack, provider.serve(0, str(tmp_path / "stub-core.jsonl"), interactive=True, core=model))
        report = Report()
        result = smoke(space, report, "calc", space.sample, tool, "stub-model", space.home,
                       40, core=True, offline_provider=f"http://127.0.0.1:{port}/v1")
        if output := os.environ.get("SP_INTERACTIVE_ARTIFACTS"):
            from common import redact_diagnostics

            target = Path(output) / f"{cli}-core"
            target.mkdir(parents=True, exist_ok=True)
            for log in (*space.root.glob(f"terminal-{cli}-*.log"), policy.trace):
                if log.is_file():
                    (target / log.name).write_text(redact_diagnostics(log.read_text(encoding="utf-8", errors="replace")),
                                                   encoding="utf-8")
        assert result and not report.failed(), [(c.name, c.detail) for c in report.failed()]
        messages = [json.loads(line) for line in policy.trace.read_text(encoding="utf-8").splitlines()]
        fixture = [] if cli == "codex" else [FIXTURE_TOOL]
        assert [row["request"]["params"]["name"] for row in messages] == [
            "write_entry", *fixture, "write_entry", "interpret", *fixture, "scan_material", "write_entry",
            "write_entry", "write_entry", "checkup", "task_done", "task_report",
        ]
        assert all(row["result"] == "accepted" for row in messages)
        commit = subprocess.run(
            ["git", "log", "-1", "--format=%B"], cwd=space.sample, env=space.env(),
            check=True, capture_output=True, text=True, encoding="utf-8",
        ).stdout.splitlines()
        assert f"Task: {result.task}" in commit and f"Agent: {result.agent}" in commit
        task = messages[0]["request"]["params"]["arguments"]
        assert task["lens"] == "task"
        assert set(task["fields"]) == {"title", "description", "status", "tags"}
        assert task["fields"]["status"] == "agent"
        assert task["fields"]["description"] == "Verify the disposable calculator task is recorded."


def _await_terminal_delivery(
    data_root: Path,
    msg_id: str,
    *,
    timeout_s: float = 10.0,
    try_fn=None,
) -> tuple[bool, str]:
    """Wait for ``msg_id`` to be delivered via terminal either by ``try_fn`` or by a
    concurrent ``server._message_loop`` (``msgdeliver.retry_waiting``)."""
    import time

    from backend import msgdeliver, msgledger

    runner = msgdeliver.try_delivery if try_fn is None else try_fn
    why = ""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        stored = msgledger.find(data_root, msg_id)
        if stored and stored.get("delivered_via") == "terminal":
            return True, ""
        ok, why = runner(data_root, msg_id)
        if ok and why == "":
            return True, ""
        after = msgledger.find(data_root, msg_id)
        if after and after.get("delivered_via") == "terminal":
            return True, ""
        in_flight_terminal = bool(
            after and not after.get("delivered_via") and after.get("terminal_state") == "sending"
        )
        if why != msgdeliver.WHY_BUSY and not in_flight_terminal:
            return False, why
        time.sleep(0.05)
    after = msgledger.find(data_root, msg_id)
    if after and after.get("delivered_via") == "terminal":
        return True, ""
    return False, why


def _restore_draft_with_concurrent_loop(data_root: Path, sid: str) -> bool:
    """Attempt one automatic draft restore step serialized with ``server._message_loop``."""
    from backend import draftdelivery, msgdeliver, termlib
    from backend.file_safety import FileSafetyError, acquire_flock

    if draftdelivery.saved(data_root, sid) is None:
        return True
    try:
        with acquire_flock(termlib.delivery_lock(data_root, sid), timeout_s=0):
            if draftdelivery.saved(data_root, sid) is None:
                return True
            for w_sid, auto in draftdelivery.awaiting_automatic_restore(data_root):
                if w_sid == sid and msgdeliver.restore_draft(data_root, sid, automatic=auto):
                    return True
    except FileSafetyError:
        return draftdelivery.saved(data_root, sid) is None
    return draftdelivery.saved(data_root, sid) is None


@_REAL_INTERACTIVE_ONLY
@pytest.mark.skipif(os.name == "nt", reason="no tmux on Windows")
@pytest.mark.parametrize("cli", ["claude-code", "codex", "opencode"])
def test_interactive_cli_delivers_over_untracked_cyrillic_draft(cli, prepared_opencode_sdk, monkeypatch, tmp_path):
    """Real pinned CLI in a real tmux tab with NO SP_DRAFT_EDITOR:
    a Cyrillic draft typed outside SP is copied from screen, cleared, the waiting
    SP message is delivered and answered, and the exact draft is pasted back."""
    import re
    import time

    from backend import app_settings, codexdelivery, draftdelivery, msgdeliver, msgledger, termlib

    if termlib.tmux_path() is None:
        pytest.skip("tmux is not installed")
    for folder in (REPO / "scripts" / "ci", REPO / "scripts" / "fresh_user"):
        monkeypatch.syspath_prepend(str(folder))
    import stub_model
    import stub_responses
    from agents import give_login, tools
    from common import Space, free_port, http, redact_diagnostics, wait_for
    from interactive import STARTUP_TIMEOUT_S, UP, _ready, _startup_failure
    from screen import COLS, DOWN, ENTER, ROWS, codex_pty_args
    from stages import make_sample

    space = Space(tmp_path, free_port())
    space.home.mkdir()
    space.data.mkdir()
    make_sample(space)
    tool = tools()[cli]
    binary = shutil.which(tool.binary)
    assert binary, f"{cli} must be installed for this test"
    monkeypatch.setenv("SP_PORT", str(space.port))
    codex_config = space.home / ".codex" / "config.toml"
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", codex_config)
    monkeypatch.setattr(setup_commands, "_MCP_PYTHON", Path(sys.executable))
    monkeypatch.setenv("CODEX_HOME", str(codex_config.parent))
    if cli == "codex":
        monkeypatch.setattr(codexdelivery, "try_delivery", lambda *_a, **_k: (_ for _ in ()).throw(codexdelivery.SocketUnavailable()))

    sid = "t1234abcd"
    model_log = tmp_path / "draft-model.jsonl"
    app_settings.save(space.data, {"agent.draft_idle_seconds": 1, "agent.draft_force_delivery": False})
    with ExitStack() as stack:
        provider = stub_responses if cli == "codex" else stub_model
        port = _serve(stack, provider.serve(0, str(model_log), interactive=True))
        endpoint = f"http://127.0.0.1:{port}"
        app = create_app(data_root=space.data, watch=True, run_monitor=False)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=space.port, log_level="error"))
        web = threading.Thread(target=server.run, daemon=True)
        web.start()

        def stop_app():
            server.should_exit = True
            web.join(timeout=10)

        stack.callback(stop_app)
        assert wait_for(space, "/api/health", 15), "Slightly Parallel did not start"
        http(space.url + "/api/setup/integrate", {
            "project_code": "cli", "project_dir": str(space.sample),
            tool.integrate_flag: True, "write_claude_hooks": cli == "claude-code",
            "write_claude_statusline": False,
        })
        env = space.env()
        env.update(
            HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
            ALL_PROXY="http://127.0.0.1:9", NO_PROXY="127.0.0.1,localhost",
            SP_TERMINAL=sid, TERM="xterm-256color",
        )
        env.pop("SP_DRAFT_EDITOR", None)
        args = [binary]
        if cli == "codex":
            codex_config.parent.mkdir(exist_ok=True)
            mcp = codex_config.read_text(encoding="utf-8")
            codex_config.write_text(
                'model = "stub-model"\nmodel_provider = "stub"\ndisable_paste_burst = true\n'
                '[model_providers.stub]\nname = "stub"\nwire_api = "responses"\n'
                f'base_url = "{endpoint}/v1"\n\n{mcp}',
                encoding="utf-8",
            )
            args = codex_pty_args(binary)
        elif cli == "claude-code":
            monkeypatch.setenv("ANTHROPIC_API_KEY", "sp-local-model-test-credential")
            give_login(tool, space.home, space, env)
            profile = space.home / ".claude.json"
            values = json.loads(profile.read_text(encoding="utf-8"))
            project = space.sample.resolve()
            values.update(
                theme="dark", hasCompletedOnboarding=True,
                projects={p: {"hasTrustDialogAccepted": True} for p in {str(project), project.as_posix()}},
            )
            profile.write_text(json.dumps(values), encoding="utf-8")
            (space.home / "settings.json").write_text('{"enableAllProjectMcpServers":true}', encoding="utf-8")
            env.update(
                CLAUDE_CONFIG_DIR=str(space.home), ANTHROPIC_BASE_URL=endpoint, DISABLE_TELEMETRY="1",
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", ENABLE_TOOL_SEARCH="false",
            )
            args += ["--session-id", tool.session, "--mcp-config", ".mcp.json", "--permission-mode", "default",
                     "--allowedTools", "mcp__slightly-parallel"]
        else:
            tool.prepare_interactive(space, space.sample, env, sdk_seed=prepared_opencode_sdk)
            model = "anthropic/claude-sonnet-4-5"
            path = space.sample / "opencode.json"
            config = json.loads(path.read_text(encoding="utf-8"))
            config.update(
                provider={"anthropic": {"options": {"baseURL": f"{endpoint}/v1"}}},
                enabled_providers=["anthropic"], autoupdate=False, model=model, small_model=model,
            )
            path.write_text(json.dumps(config), encoding="utf-8")
            env.update(ANTHROPIC_API_KEY="sp-local-model-test-credential", OPENCODE_DISABLE_MODELS_FETCH="1")
            env.update(tool.extra_env())
            args += ["--model", model]

        termlib.put(space.data, {
            "id": sid, "backend": "tmux", "kind": "shell", "project": "cli",
            "label": f"CLI-{cli}", "agent_id": "", "created": "1",
        })
        sess = termlib.PREFIX + sid
        tmux_cmd = ["new-session", "-d", "-s", sess, "-x", str(COLS), "-y", str(ROWS), "-c", str(space.sample)]
        for key, val in env.items():
            tmux_cmd += ["-e", f"{key}={val}"]
        tmux_cmd += args
        opened = termlib.tmux(space.data, *tmux_cmd)
        assert opened.returncode == 0, opened.stderr
        stack.callback(lambda: termlib.tmux(space.data, "kill-server"))

        class _TmuxReadyScreen:
            def __init__(self) -> None:
                self.exited = False
                self.rendered = ""
                self.text = ""
                self.history = ""
                self.pane_id = ""

            def read(self) -> None:
                p = msgdeliver._pane(space.data, sid)
                if p is None or p.get("dead") == "1":
                    self.exited = True
                    return
                self.pane_id = p["id"]
                cap = termlib.tmux_read(space.data, "capture-pane", "-p", "-J", "-t", self.pane_id)
                if cap.returncode == 0:
                    self.rendered = (cap.stdout or "").strip("\n")
                    self.text = self.rendered

            def send(self, keys: str) -> None:
                target = self.pane_id or f"={sess}:"
                key_name = {ENTER: "Enter", DOWN: "Down", UP: "Up"}.get(keys)
                if key_name is not None:
                    termlib.tmux(space.data, "send-keys", "-t", target, key_name)
                else:
                    termlib.tmux(space.data, "send-keys", "-t", target, "-l", keys)

        tmux_screen = _TmuxReadyScreen()
        answered: list[str] = []

        def tmux_snapshot() -> str:
            p = msgdeliver._pane(space.data, sid)
            target = p["id"] if p else (tmux_screen.pane_id or f"={sess}:")
            cap = termlib.tmux_read(space.data, "capture-pane", "-p", "-J", "-S", "-80", "-t", target)
            raw = cap.stdout if cap.returncode == 0 and cap.stdout else tmux_screen.rendered
            return redact_diagnostics(raw or "<empty tmux capture>")

        def tmux_diag(headline: str) -> str:
            trusted = (
                "n/a" if cli != "codex"
                else str(codex_config.is_file() and "trusted_hash" in codex_config.read_text(encoding="utf-8"))
            )
            reqs = len(model_log.read_text(encoding="utf-8").splitlines()) if model_log.is_file() else 0
            return (
                f"{headline}\n"
                f"answered={answered!r} codex_trusted={trusted} exited={tmux_screen.exited} model_lines={reqs}\n"
                f"--- tmux capture ({sess}) ---\n{tmux_snapshot()}"
            )

        def wait_pane_text(needle: str, seconds: float = 8.0) -> bool:
            want = re.sub(r"\s+", "", needle)
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                tmux_screen.read()
                if want in re.sub(r"\s+", "", tmux_screen.rendered):
                    return True
                time.sleep(0.15)
            return False

        try:
            # Wait for readiness via the shared _ready(..., codex_config) dialog & trusted_hash check.
            assert _ready(
                tmux_screen, tool, STARTUP_TIMEOUT_S, answered, codex_config if cli == "codex" else None,
            ), tmux_diag(_startup_failure(tmux_screen, cli))

            pane = None
            end = time.monotonic() + 10.0
            while time.monotonic() < end:
                p = msgdeliver._pane(space.data, sid)
                if p:
                    cap = termlib.tmux_read(space.data, "capture-pane", "-peJ", "-t", p["id"])
                    if cap.returncode == 0 and msgdeliver._input_state(
                        cap.stdout or "", cli, cursor_column=int(p["cursor_x"]),
                    ) is True:
                        pane = p
                        break
                time.sleep(0.2)
            assert pane is not None, tmux_diag(f"{cli} did not reach empty allowlisted composer in tmux")

            # Turn 1: establishes chat capture, meta.json, and process breadcrumb.
            hello = "Say hello for sp-stub-hello."
            assert termlib.tmux(space.data, "load-buffer", "-b", "t1", "-", input=hello).returncode == 0
            assert termlib.tmux(space.data, "paste-buffer", "-p", "-d", "-b", "t1", "-t", pane["id"]).returncode == 0
            assert wait_pane_text("sp-stub-hello", 8.0), tmux_diag(f"{cli} did not display pasted Turn 1 prompt")
            assert termlib.tmux(space.data, "send-keys", "-t", pane["id"], "Enter").returncode == 0

            chats_dir = space.data / "projects/cli/chats"
            chat_path = None
            end = time.monotonic() + 35.0
            while time.monotonic() < end:
                matches = [
                    p for p in chats_dir.glob(f"{tool.id_prefix}*/chat.md")
                    if "## Turn 1" in (body := p.read_text(encoding="utf-8")) and "**Agent**:" in body
                ]
                if matches:
                    chat_path = matches[0]
                    break
                time.sleep(0.3)
            assert chat_path is not None, tmux_diag(f"{cli} did not complete Turn 1")
            agent = chat_path.parent.name

            # Wait until the CLI composer is idle & empty again.
            idle_pane = None
            last_why = ""
            end = time.monotonic() + 15.0
            while time.monotonic() < end:
                _, ready_pane, last_why = msgdeliver._check(
                    space.data, agent, idle_only=True, terminal_sid=sid if cli == "codex" else "",
                )
                if ready_pane is not None and last_why == "":
                    idle_pane = ready_pane
                    break
                time.sleep(0.25)
            assert idle_pane is not None, tmux_diag(
                f"{cli} did not return to idle empty composer after Turn 1 (why={last_why!r})",
            )
            pane = idle_pane

            # Paste untracked Cyrillic draft "abвг" outside SP with NO SP_DRAFT_EDITOR.
            draft_text = "abвг"
            assert termlib.tmux(space.data, "load-buffer", "-b", "dr", "-", input=draft_text).returncode == 0
            assert termlib.tmux(space.data, "paste-buffer", "-p", "-d", "-b", "dr", "-t", pane["id"]).returncode == 0
            assert wait_pane_text(draft_text, 8.0), tmux_diag(f"{cli} did not display pasted Cyrillic draft")

            msg = msgledger.add(space.data, project="cli", from_agent="cc-00001111", to_agent=agent,
                                text="Draft delivery check sp-stub-hello.")
            ok1, why1 = False, msgdeliver.WHY_BUSY
            busy_deadline = time.monotonic() + 0.8
            while why1 == msgdeliver.WHY_BUSY and time.monotonic() < busy_deadline:
                ok1, why1 = msgdeliver.try_delivery(space.data, msg["id"])
                if why1 == msgdeliver.WHY_BUSY:
                    time.sleep(0.05)
            assert not ok1 and why1 == msgdeliver.WHY_INPUT, tmux_diag(
                f"{cli} expected WHY_INPUT on fresh draft, got ok={ok1} why={why1!r}",
            )
            time.sleep(1.2)
            delivered, why2 = _await_terminal_delivery(space.data, msg["id"], timeout_s=10.0)
            assert delivered, tmux_diag(f"{cli} delivery over draft failed: {why2}")

            # The background loop may restore first. Require the notice and
            # its reply in Turn 2 even if the saved draft is already gone.
            end = time.monotonic() + 35.0
            while time.monotonic() < end:
                body = chat_path.read_text(encoding="utf-8")
                turn = body.partition("\n## Turn 2 ")[2].partition("\n## Turn ")[0]
                prompt, _, reply = turn.partition("\n**Agent**: ")
                if msg["id"] in prompt and reply.strip():
                    if _restore_draft_with_concurrent_loop(space.data, sid):
                        break
                time.sleep(0.3)
            else:
                pytest.fail(tmux_diag(f"{cli} did not complete Turn 2 and restore the draft"))
            assert draftdelivery.saved(space.data, sid) is None, tmux_diag(
                f"{cli} did not automatically restore saved draft after Turn 2",
            )
            # History can contain the same text. Check the active input.
            end = time.monotonic() + 8.0
            while time.monotonic() < end:
                current = msgdeliver._draft_check(space.data, sid, agent, draft_probe=True)
                if current and msgdeliver._extract_pane_screen_draft(current, cli) == (draft_text, True):
                    break
                time.sleep(0.15)
            else:
                pytest.fail(tmux_diag(f"{cli} did not restore exactly {draft_text!r} in the composer"))
        finally:
            if output := os.environ.get("SP_INTERACTIVE_ARTIFACTS"):
                folder = Path(output) / f"{cli}-draft"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "last-tmux-frame.txt").write_text(tmux_snapshot() + "\n", encoding="utf-8")
                if model_log.is_file():
                    shutil.copy2(model_log, folder / model_log.name)


def test_await_terminal_delivery_handles_concurrent_message_loop(tmp_path: Path) -> None:
    """Verify TOCTOU safety when server._message_loop finishes or holds terminal delivery
    between msgledger.find and try_delivery, while rejecting non-terminal delivery."""
    from backend import draftdelivery, msgdeliver, msgledger, termlib
    from backend.file_safety import acquire_flock

    # 1. _message_loop finishes terminal send between initial find() and try_delivery():
    #    real try_delivery returns (False, "already delivered (terminal)").
    m1 = msgledger.add(tmp_path, project="cli", from_agent="cc-00001111", to_agent="cc-00002222", text="race-1")

    def loop_finishes_before_try_terminal(root: Path, mid: str) -> tuple[bool, str]:
        assert msgledger.claim_terminal(root, mid, "t1234abcd", "sending") is not None
        msgledger.finish_terminal(root, mid, sent=True)
        return msgdeliver.try_delivery(root, mid)

    assert _await_terminal_delivery(
        tmp_path, m1["id"], timeout_s=1.0, try_fn=loop_finishes_before_try_terminal,
    ) == (True, "")

    # 2. _message_loop finishes between outer _try_delivery check and _try_in_pane:
    #    try_delivery returns (False, "taken by another way meanwhile").
    m2 = msgledger.add(tmp_path, project="cli", from_agent="cc-00001111", to_agent="codex-00002222", text="race-2")

    def loop_finishes_before_try_in_pane(root: Path, mid: str) -> tuple[bool, str]:
        assert msgledger.claim_terminal(root, mid, "t1234abcd", "sending") is not None
        msgledger.finish_terminal(root, mid, sent=True)
        return False, "taken by another way meanwhile"

    assert _await_terminal_delivery(
        tmp_path, m2["id"], timeout_s=1.0, try_fn=loop_finishes_before_try_in_pane,
    ) == (True, "")

    # 3. _message_loop currently has terminal_state == "sending" on pass 1, finishes on pass 2.
    m3 = msgledger.add(tmp_path, project="cli", from_agent="cc-00001111", to_agent="cc-00002222", text="race-3")
    calls = 0

    def loop_sending_then_done(root: Path, mid: str) -> tuple[bool, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            assert msgledger.claim_terminal(root, mid, "t1234abcd", "sending") is not None
            return False, "this message already has a terminal send"
        msgledger.finish_terminal(root, mid, sent=True)
        return msgdeliver.try_delivery(root, mid)

    assert _await_terminal_delivery(
        tmp_path, m3["id"], timeout_s=1.0, try_fn=loop_sending_then_done,
    ) == (True, "")

    # 4. Non-terminal delivery (e.g. inbox) must NEVER be accepted as terminal draft delivery.
    m4 = msgledger.add(tmp_path, project="cli", from_agent="cc-00001111", to_agent="cc-00003333", text="race-4")

    def taken_by_inbox(root: Path, mid: str) -> tuple[bool, str]:
        msgledger.inbox(root, "cc-00003333")
        return msgdeliver.try_delivery(root, mid)

    ok4, why4 = _await_terminal_delivery(tmp_path, m4["id"], timeout_s=0.5, try_fn=taken_by_inbox)
    assert not ok4 and "inbox" in why4

    # 5. _restore_draft_with_concurrent_loop must not enter restore_draft without delivery_lock.
    sid = "t1234abcd"
    pane = {
        "id": "%1", "session": "$1", "pid": "100", "fg": "codex", "dead": "0",
        "width": "160", "height": "45", "cursor_x": "6", "cursor_y": "1",
        "attached": "0", "clients": "", "draft_row": "0:6\n› abвг",
    }
    cand = draftdelivery.Candidate("codex-00002222", "codex", draftdelivery.pane_identity(pane), 0, "abвг", 0)
    draftdelivery.save(tmp_path, sid, cand, pane, frame=pane["draft_row"], method="screen")
    draftdelivery.keep_for_automatic_restore(tmp_path, sid, cand)
    entered_unlocked = False
    real_restore = msgdeliver.restore_draft

    def fail_if_called_while_locked(*_a, **_k) -> bool:
        nonlocal entered_unlocked
        entered_unlocked = True
        return False

    msgdeliver.restore_draft = fail_if_called_while_locked  # type: ignore[assignment]
    try:
        with acquire_flock(termlib.delivery_lock(tmp_path, sid), timeout_s=0):
            assert not _restore_draft_with_concurrent_loop(tmp_path, sid)
            assert not entered_unlocked
    finally:
        msgdeliver.restore_draft = real_restore  # type: ignore[assignment]
