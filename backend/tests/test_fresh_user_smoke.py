"""First-run dialogs that would otherwise eat the first operator prompt."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def scripted_onboarding(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import interactive

    # These screens advance on read(), so only the poll interval matters.
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(interactive, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    return interactive


def test_parallel_scenario_uses_steps_for_both_turns(scripted_onboarding, monkeypatch, tmp_path):
    scenario = scripted_onboarding.scenario
    tool = SimpleNamespace(installed=lambda: True, session="stub-session")
    space = SimpleNamespace(env=lambda: {})
    rendered = {}

    def chat(_space, _report, _stage, state, plan, *_rest):
        rendered.update({step.prompt(state): step.label for step in plan})

    monkeypatch.setattr(scenario, "tools", lambda: {"codex": tool})
    monkeypatch.setattr(scenario, "give_login", lambda *_args: True)
    monkeypatch.setattr(scenario, "chat", chat)
    monkeypatch.setattr(scenario, "eventually", lambda _lookup: [])

    scenario.parallel(space, scenario.Report(), ("first", tmp_path), ("second", tmp_path),
                      "codex", "stub", tmp_path, 1)

    for word in ("alpha", "beta", "gamma", "delta"):
        assert rendered[f"Create a file {word}.txt that holds the single word {word}. Do not commit."] == "a request"
        assert rendered[f"We name such files after their content, so this one is {word}.txt. #decision"] == "#decision"


@pytest.mark.parametrize(("dialog", "keys", "action"), [
    ("Do you want to use this API key? Yes ❯ No (recommended)", ["\x1b[A", "\r"], "accepted CI API key"),
    ("❯ 1. No, exit\n2. Yes, I trust this folder", ["\x1b[B", "\r"], "project folder trusted"),
    ("1. Yes, I trust this folder\n❯ 2. No, exit", ["\x1b[A", "\r"], "project folder trusted"),
])
def test_claude_onboarding_reaches_the_prompt(scripted_onboarding, dialog, keys, action) -> None:
    from agents import tools

    class Screen:
        text = dialog
        keys = []

        def read(self):
            pass

        def send(self, key):
            self.keys.append(key)
            if len(self.keys) == 1:
                self.text = ("Do you want to use this API key? ❯ Yes No (recommended)"
                             if "use this API key" in dialog else "1. No, exit\n❯ 2. Yes, I trust this folder")
            else:
                self.text = "❯ Try writing a test\nctrl+g to edit in VS Code"

    screen = Screen()
    answered: list[str] = []
    assert scripted_onboarding._ready(screen, tools()["claude-code"], 3, answered)
    assert screen.keys == keys
    assert answered == [f"Claude Code {action}"]


def test_claude_accepts_windows_folder_trust_only_after_yes_is_selected(scripted_onboarding) -> None:
    from agents import tools

    interactive = scripted_onboarding

    menu = (
        "Accessing workspace:\n C:/Users/runneradmin/AppData/Local/Temp/sp-fresh-ü/sample\n"
        " Quick safety check: Is this a project you created or one you trust?\n"
        "  > No, exit\n    Yes, I trust this folder\n Enter to confirm · Esc to cancel"
    )

    class Screen:
        rendered = menu
        keys = []

        def read(self):
            pass

        def send(self, key):
            self.keys.append(key)
            if key == interactive.DOWN:
                self.rendered = menu.replace("  > No, exit\n    Yes", "    No, exit\n  > Yes")
            elif key == interactive.ENTER:
                assert "  > Yes, I trust this folder" in self.rendered
                self.rendered = "Claude Code\n❯\n? for shortcuts"

    screen = Screen()
    answered = []
    assert interactive._ready(screen, tools()["claude-code"], 3, answered)
    assert screen.keys == [interactive.DOWN, interactive.ENTER]
    assert answered == ["Claude Code project folder trusted"]


def test_claude_menu_cursor_is_not_the_composer(scripted_onboarding) -> None:
    from agents import tools

    screen = SimpleNamespace(text="Settings\n❯ Personal profile\n  Project profile", read=lambda: None)
    assert not scripted_onboarding._ready(screen, tools()["claude-code"], 2, [])


@pytest.mark.parametrize(("line", "ready"), [
    ('>\u00a0Try "edit <filepath> to…"', True),
    (">", True),
    ("> Continue without using this MCP server", False),
])
def test_claude_windows_composer_respects_the_ascii_cursor(scripted_onboarding, line, ready):
    from agents import tools

    frame = f"Claude Code v2.1.330\n\n{line}\n\n⏵⏵ auto mode on (shift+tab to cycle)"
    screen = SimpleNamespace(rendered=frame, read=lambda: None)
    assert scripted_onboarding._ready(screen, tools()["claude-code"], 2, []) is ready


@pytest.mark.parametrize("windows", [True, False])
def test_fresh_user_page_walk_limits_browser_load_on_windows(monkeypatch, tmp_path, windows):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import stages
    from common import Report, Space

    (tmp_path / "node_modules" / "@playwright").mkdir(parents=True)
    monkeypatch.setattr(stages, "FRONTEND", tmp_path)
    monkeypatch.setattr(stages, "WINDOWS", windows)
    commands = []

    def shell(args, _cwd, env, **_kwargs):
        commands.append((args, env.get("SP_E2E_PAGE_WALK_BATCH")))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(stages, "sh", shell)
    stages.pages(Space(tmp_path, 8010), Report())
    assert len(commands) == 1
    args, reuse = commands[0]
    assert "tests/e2e/every-page.spec.ts" in args
    assert ("--workers=1" in args) is windows
    assert reuse == ("1" if windows else None)
    assert ("--retries=0" in args) is windows


@pytest.mark.parametrize(("server", "cursor", "drop_move", "moves", "expected"), [
    ("slightly-parallel", "❯", 0, 2, True),
    ("slightly-parallel", "❯", 1, 2, False),
    ("slightly-parallel", ">", 0, 2, True),
    ("unexpected-server", ">", 0, 0, False),
    ("slightly-parallel\nNew MCP server found in this project: unexpected-server", "❯", 0, 0, False),
])
def test_claude_confirms_only_the_single_expected_mcp_server(scripted_onboarding, server, cursor, drop_move, moves, expected):
    from agents import tools

    interactive = scripted_onboarding

    choices = ("Use this MCP server", "Use this and all future MCP servers in this project",
               "Continue without using this MCP server")
    seen = []

    class Screen:
        selected = len(choices) - 1
        confirmed = False
        pending = 0
        paints = 0

        def read(self):
            self.paints += 1
            if self.pending:
                self.pending -= 1
                if self.pending == 0 and not drop_move:
                    self.selected -= 1
            if self.confirmed:
                self.text = "Claude Code\n❯\n? for shortcuts"
            else:
                rows = [f"{cursor if i == self.selected else ' '} {text}" for i, text in enumerate(choices)]
                self.text = f"New MCP server found in this project: {server}\n\n" + "\n".join(rows)

        def send(self, key):
            seen.append((key, self.paints))
            if key == interactive.UP:
                self.pending = 3
            elif key == interactive.ENTER:
                assert self.selected == 0
                self.confirmed = True

    report = []
    assert interactive._ready(Screen(), tools()["claude-code"], 10, report) is expected
    assert [key for key, _ in seen] == [interactive.UP] * moves + ([interactive.ENTER] if expected else [])
    if seen:
        assert seen[0][1] >= 6
    if drop_move:
        assert report == ["Claude Code accepted the Slightly Parallel MCP server: key not taken, retrying direction once"]
    else:
        assert report == (["Claude Code accepted the Slightly Parallel MCP server"] if expected else [])


def test_new_cards_include_a_late_duplicate(monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import common

    answers = iter([[{"id": "previous"}, {"id": "first"}], [{"id": "previous"}, {"id": "repeated"}]])
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(common, "get", lambda _space, _path: next(answers))
    monkeypatch.setattr(common, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None))
    cards = common.new_task_rows(common.Space(Path(), 1), "calc", {"previous"})
    assert [row["id"] for row in cards] == ["first", "repeated"]


def test_codex_waits_for_folder_and_hook_trust_after_the_composer_first_draws(scripted_onboarding, tmp_path) -> None:
    from agents import tools

    config = tmp_path / "config.toml"

    folder = "Trust this folder?\n› 1. Trust and continue\n  2. Back to Agent Command Center"
    hooks = ("Hooks need review\n› 1. Review hooks\n  2. Trust all and continue\n"
             "  3. Continue without trusting (hooks won't run)\n  enter confirm · esc skip")
    trust = hooks.replace("› 1.", "  1.").replace("  2. Trust", "› 2. Trust")
    composer = "› Ask Codex to do anything · ? for shortcuts"

    class Screen:
        text = composer
        keys = []
        paints = 0

        def read(self):
            self.paints += 1
            if self.paints == 2:
                self.text = folder

        def send(self, key):
            self.keys.append(key)
            if len(self.keys) == 1:
                assert self.text == folder
                self.text = hooks
            elif len(self.keys) == 2:
                assert self.text == hooks
                self.text = trust
            else:
                assert self.text == trust
                config.write_text('trusted_hash = "example"\n', encoding="utf-8")
                self.text = composer

    screen = Screen()
    answered: list[str] = []
    assert scripted_onboarding._ready(screen, tools()["codex"], 5, answered, config)
    assert screen.keys == ["\r", "\x1b[B", "\r"]
    assert answered == ["Codex project folder trusted", "Codex project hooks trusted"]


def test_codex_folder_trust_ignores_unselected_and_partial_rows(scripted_onboarding):
    from agents import tools

    interactive = scripted_onboarding
    keys = []
    frames = iter(
        ["Trust this folder?\n  1. Trust and continue"]
        + ["Trust this folder?\n  1. Trust and continue\n› 2. Back to Agent Command Center"] * 5
        + ["Trust this folder?\n› 1. Trust and continue\n  2. Back to Agent Command Center"] * 5
        + ["› Ask Codex to do anything · ? for shortcuts"]
    )
    screen = SimpleNamespace(text="", send=keys.append)
    screen.read = lambda: setattr(screen, "text", next(frames, screen.text))
    answered = []
    assert interactive._ready(screen, tools()["codex"], 3, answered)
    assert keys == [interactive.UP, interactive.ENTER]
    assert answered == ["Codex project folder trusted"]


@pytest.mark.parametrize("windows", [True, False])
def test_fresh_user_launches_codex_with_the_non_admin_sandbox_on_windows(monkeypatch, tmp_path, windows):
    import json

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import interactive
    import screen
    from agents import tools
    from common import Report, Space

    tool = tools()["codex"]
    monkeypatch.setattr(tool, "installed", lambda: True)
    monkeypatch.setattr(interactive, "give_login", lambda *_: True)
    monkeypatch.setattr(screen, "WINDOWS", windows)
    monkeypatch.setattr(interactive, "WINDOWS", windows, raising=False)
    startup_budgets = []

    def no_composer(_screen, _tool, seconds, *_):
        startup_budgets.append(seconds)
        return False

    monkeypatch.setattr(interactive, "_ready", no_composer)
    args = []

    def fake_screen(command, *_args, **_kwargs):
        args.extend(command)
        return SimpleNamespace(rendered="", text="", save_frame=lambda _: None, close=lambda: None)

    monkeypatch.setattr(interactive, "Screen", fake_screen)
    folder = tmp_path / "sample ü"
    folder.mkdir()
    interactive.smoke(Space(tmp_path, 8124), Report(), "calc", folder, tool, "stub", tmp_path, 900, core=True)
    assert startup_budgets == [60]
    assert ('windows.sandbox="unelevated"' in args) is windows
    assert "--dangerously-bypass-approvals-and-sandbox" not in args
    if windows:
        assert args[args.index("--cd") + 1] == str(folder.resolve())
        entry = next(arg for arg in args if arg.startswith("sandbox_workspace_write.writable_roots="))
        assert json.loads(entry.split("=", 1)[1]) == [str(folder.resolve())]
        assert 'sandbox_mode="workspace-write"' in args
        assert "sandbox_workspace_write.network_access=false" in args
        assert 'approval_policy="on-request"' in args


def test_windows_stub_shell_uses_workspace_permissions(monkeypatch, tmp_path):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts / "fresh_user"))
    monkeypatch.syspath_prepend(str(scripts / "ci"))
    from core_mcp import Plan
    from stub_core import CoreModel

    plan = Plan(tmp_path)
    workspace = tmp_path / "sample ü"
    plan.start("calculator edit", shell=("Get-Content -LiteralPath 'calc.py'",))
    model = CoreModel(plan, lambda _rule: [], workspace_shell=workspace)
    tool, args = model([{"role": "user"}], {"exec_command"})
    assert tool == "exec_command"
    assert args == {"cmd": "Get-Content -LiteralPath 'calc.py'", "workdir": str(workspace.resolve()),
                    "sandbox_permissions": "require_escalated", "justification": "Run the approved disposable-project command."}


def test_windows_machine_codex_waits_for_the_pasted_prompt_before_enter(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import interactive
    from agents import tools
    from common import Report, Space

    tool = tools()["codex"]
    monkeypatch.setattr(tool, "installed", lambda: True)
    monkeypatch.setattr(interactive, "give_login", lambda *_: True)
    monkeypatch.setattr(interactive, "WINDOWS", True)
    monkeypatch.setattr(interactive, "_ready", lambda *_: True)
    monkeypatch.setattr(interactive, "_wait_for_turn", lambda *_: "stop after sending")
    events = []
    commands = []

    class Screen:
        rendered = ""
        history = ""

        def __init__(self, command, *_args, **_kwargs):
            commands.extend(command)

        def send(self, value, **_kwargs):
            if value == interactive.ENTER:
                assert events[-1][0] == "painted"
            events.append(("send", value))

        def wait_for(self, value, timeout, **_kwargs):
            assert events == [("send", value)]
            assert timeout > 0
            events.append(("painted", value))
            return True

        def close(self):
            pass

    monkeypatch.setattr(interactive, "Screen", Screen)
    folder = tmp_path / "sample ü"
    folder.mkdir()
    interactive.smoke(Space(tmp_path, 8124), Report(), "calc", folder, tool, "stub", tmp_path, 1)
    assert events == [("send", events[0][1]), ("painted", events[0][1]), ("send", interactive.ENTER)]
    assert events[0][1].startswith("Reply with exactly sp-reply-")
    assert "disable_paste_burst=true" in commands


@pytest.mark.parametrize(("windows", "paint_work"), [(True, True), (True, False), (False, True)])
def test_codex_core_submits_work_prompt_or_keeps_failed_frame(monkeypatch, tmp_path, windows, paint_work):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import json
    import re
    import core_mcp
    import interactive
    import scenario
    from common import Report, Space

    space = Space(tmp_path, 1)
    folder = space.root / ("long project path " * 4 + "ü")
    exclude = folder / ".git/info/exclude"
    exclude.parent.mkdir(parents=True)
    exclude.touch()
    contract = folder / "SLIGHTLY-PARALLEL.md"
    tool = scenario.tools()["codex"]
    agent, task = "codex-abcd1234", "tk_abcd1234"
    chat = space.data / "projects/calc/chats" / agent / "chat.md"
    chat.parent.mkdir(parents=True)
    chat.with_name("meta.json").write_text(json.dumps({"session_ref": "core-session"}), encoding="utf-8")
    card = {"id": task, "agent_id": agent, "project": "calc", "status": "agent"}
    typed, submitted, frames, planned = [], [], [], []
    mcp_calls = {}
    initial_contract = (Path(interactive.__file__).resolve().parents[2] / contract.name).read_text(encoding="utf-8")

    class ModelPlan(core_mcp.Plan):
        def start(self, name, calls=(), **kwargs):
            super().start(name, calls, **kwargs)
            mcp_calls[name] = calls
            if name == scenario.WORK.label:
                planned.extend(kwargs["shell"])

        def result(self):
            return self.expected, ""

    class Screen:
        rendered = history = ""

        def __init__(self, *args, columns, **kwargs):
            self.columns = columns

        def send(self, line, **_kwargs):
            if line != interactive.ENTER:
                typed.append(line)
                return
            prompt = typed[-1]
            submitted.append(prompt)
            match = re.search(r"sp-task-[0-9a-f]+", prompt)
            if match:
                card["title"] = match.group()
            reply = re.search(r"sp-reply-[0-9a-f]+", prompt)
            reply_text = reply.group() if reply else "Captured"
            with chat.open("a", encoding="utf-8") as record:
                record.write(f"\n## Turn {len(submitted)}\n**User**: {prompt}\n**Agent**: {reply_text}\n")

        def wait_for(self, value, _timeout, **_kwargs):
            self.rendered = value
            if value.startswith("Write the tests"):
                self.rendered = (value[:self.columns] if windows else value) if paint_work else value[:30]
            return value in self.rendered

        def save_frame(self, label):
            frames.append((label, self.rendered))

        def close(self):
            pass

    def wait_for_turn(_screen, check, _seconds, **_):
        if len(submitted) == 4:
            return "stop after submitting the work prompt"
        return "" if check() else "missing simulated turn"

    monkeypatch.setattr(tool, "installed", lambda: True)
    monkeypatch.setattr(interactive, "give_login", lambda *_: True)
    monkeypatch.setattr(interactive, "WINDOWS", windows)
    monkeypatch.setattr(interactive, "Screen", Screen)
    monkeypatch.setattr(interactive, "_ready", lambda *_: True)
    monkeypatch.setattr(interactive, "_wait_for_turn", wait_for_turn)
    monkeypatch.setattr(interactive, "_recover_core_composer", lambda *_: False)
    monkeypatch.setattr(interactive, "get", lambda *_: {"tasks": [], "agents": [{"agent_id": agent, "session_ref": "core-session"}]})
    monkeypatch.setattr(interactive, "new_task_rows", lambda *_: [card])
    monkeypatch.setattr(core_mcp, "Plan", ModelPlan)
    monkeypatch.setattr(scenario, "listed", lambda *_: [])
    monkeypatch.setattr(scenario.DECISION, "check", lambda *_: None)
    monkeypatch.setattr(scenario.WORK, "label", "Calculator tests")
    monkeypatch.setattr(scenario, "CORE", [scenario.DECISION, scenario.WORK])

    report = Report()
    interactive.smoke(space, report, "calc", folder, tool, "stub", tmp_path, 1, core=True)
    assert len(typed) == 4 and typed[-1].startswith("Write the tests")
    for index, lens in ((1, "task"), (2, "decision")):
        [[method, arguments]] = mcp_calls[f"#{lens}"]
        assert method == "write_entry"
        assert arguments.keys() == {"lens", "project", "fields"}
        assert arguments["project"] == "calc"
        assert arguments["lens"] == lens
        assert json.dumps(arguments) in typed[index]
    assert f"Task: {task}" in planned[-1] and f"Agent: {agent}" in planned[-1]
    fallback = "If the sandbox refuses the Git command, ask once to run that exact command."
    if windows:
        assert "SLIGHTLY-PARALLEL.md" in typed[-1] and all(command not in typed[-1] for command in planned)
        updated = contract.read_text(encoding="utf-8")
        assert updated.startswith(initial_contract)
        work_instructions = updated[len(initial_contract):]
        assert [line for line in work_instructions.splitlines() if line in planned] == planned
        assert len(planned) == 2
        assert "/SLIGHTLY-PARALLEL.md" in exclude.read_text(encoding="utf-8").splitlines()
    else:
        assert len(planned) == 1 and planned[0] in typed[-1]
        work_instructions = typed[-1]
    assert fallback in work_instructions
    assert "Once the commit command succeeds, reply in chat without running any further commands." in work_instructions
    if paint_work:
        assert submitted == typed and not frames
    else:
        assert submitted == typed[:3]
        [(label, frame)] = frames
        assert label == "prompt paint timed out" and frame == typed[-1][:30]
        assert any("before Enter" in check.name for check in report.failed())


@pytest.mark.parametrize("recovered", [True, False])
def test_core_runs_later_turns_only_after_recovering_the_composer(monkeypatch, tmp_path, recovered):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import interactive
    import scenario
    from common import Report, Space

    space = Space(tmp_path, 1)
    folder = space.sample
    folder.mkdir()
    tool = scenario.tools()["claude-code"]
    agent = "cc-test"
    chat = tmp_path / "chat.md"
    chat.with_name("meta.json").write_text('{"session_ref":"core-session"}', encoding="utf-8")
    prompts, checks = [], []
    card = {"id": "tk_test", "agent_id": agent, "project": "calc", "status": "agent"}

    class Screen:
        rendered = history = ""

        def __init__(self, *_args, **_kwargs):
            pass

        def send(self, value, **_kwargs):
            if value != interactive.ENTER:
                prompts.append(value)
                if "sp-task-" in value:
                    card["title"] = value.removeprefix("#task ").split(".", 1)[0]

        def wait_for(self, *_args, **_kwargs):
            return True

        def close(self):
            pass

    def wait_for_turn(_screen, check, _seconds, **_kwargs):
        if len(prompts) == 4:
            return "unexpected fixture approval"
        assert check()
        return ""

    def steps():
        for name in ("before the failure", "middle failure", "after the failure"):
            yield scenario.Step(name, lambda _state, name=name: name, lambda *_args, name=name: checks.append(name))

    monkeypatch.setattr(tool, "installed", lambda: True)
    monkeypatch.setattr(interactive, "give_login", lambda *_: True)
    monkeypatch.setattr(interactive, "Screen", Screen)
    monkeypatch.setattr(interactive, "_ready", lambda *_: True)
    monkeypatch.setattr(interactive, "_wait_for_turn", wait_for_turn)
    monkeypatch.setattr(interactive, "_recover_core_composer", lambda *_: recovered, raising=False)
    monkeypatch.setattr(interactive, "_recorded_turn", lambda *_: True)
    monkeypatch.setattr(interactive, "_last_reply", lambda *_: "Captured")
    monkeypatch.setattr(interactive.chatstore, "iter_chats", lambda *_args, **_kw: [(None, agent, tmp_path)])
    monkeypatch.setattr(interactive, "get", lambda *_: {"tasks": [], "agents": [{"agent_id": agent, "session_ref": "core-session"}]})
    monkeypatch.setattr(interactive, "new_task_rows", lambda *_: [card])
    monkeypatch.setattr(scenario, "CORE", list(steps()))
    tool.session = "core-session"

    report = Report()
    interactive.smoke(space, report, "calc", folder, tool, "stub", tmp_path, 1, core=True)
    assert any(c.name.startswith("middle failure:") for c in report.failed())
    if recovered:
        assert checks == ["before the failure", "after the failure"]
        assert any(c.ok and c.name.startswith("after the failure:") for c in report.checks)
    else:
        assert checks == ["before the failure"]
        assert any(c.name == "after the failure: blocked" for c in report.failed())


@pytest.mark.parametrize("approval_confirmed", [True, False])
def test_paid_linux_git_trace_reports_a_missing_approval_request(monkeypatch, tmp_path, approval_confirmed):
    import json

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import scenario
    from common import Report, Space

    trace_path = Path(__file__).with_name("fixtures") / "terminal-approvals" / "paid-linux-git.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    state = scenario.State("calc", tmp_path, scenario.tools()["codex"])
    state.said.append(trace["reply"])
    (tmp_path / "test_calc.py").write_text("def test_sub(): pass\n", encoding="utf-8")
    monkeypatch.setattr(scenario, "sh", lambda *_: SimpleNamespace(stdout=trace["commits"]))
    report = Report()
    scenario.after_work(Space(tmp_path, 1), report, "core", state, codex_git_approval=approval_confirmed)
    [failure] = report.failed()
    assert failure.name == "the agent committed"
    assert ("the agent did not request the wired approval" in failure.detail.lower()) is not approval_confirmed
    assert failure.failure_class == ("unclassified" if approval_confirmed else "model variance")


def test_upgrade_stage_without_its_requested_base_is_red(monkeypatch, tmp_path) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import run

    scratch = tmp_path / "fresh"
    scratch.mkdir()
    monkeypatch.setattr(run.tempfile, "mkdtemp", lambda **_: str(scratch))
    monkeypatch.setattr(run, "OUT", tmp_path / "reports")
    monkeypatch.setattr(run, "free_port", lambda: 1)
    monkeypatch.setattr(run.stages, "install", lambda *_: object())
    monkeypatch.setattr(run.stages, "sh", lambda *_: SimpleNamespace(returncode=1))
    for name in ("readme", "screens", "setup", "second_project", "stop", "cleanup"):
        monkeypatch.setattr(run.stages, name, lambda *_: None)

    assert run.main(["--stages", "upgrade", "--upgrade-from", "missing-tag"]) == 1


@pytest.mark.parametrize(("new_text", "passes"), [
    (None, False),
    ("Keep unittest instead of pytest.", False),
    ("Use pytest for the calculator tests.", True),
])
def test_decision_requires_a_new_entry_matching_the_operator_choice(monkeypatch, tmp_path, new_text, passes) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import scenario
    from common import Report, Space

    space = Space(tmp_path, 1)
    report = Report()
    state = scenario.State("calc", tmp_path, scenario.tools()["claude-code"])
    state.agent = "cc-test"
    decisions = [{"id": "dec_previous", "agent_id": state.agent, "decision_text": "Use pytest for the calculator tests."}]
    monkeypatch.setattr(scenario, "get", lambda *_: {"decisions": decisions})
    monkeypatch.setattr(scenario, "eventually", lambda read: read())

    assert '"Use pytest for the calculator tests."' in scenario.step_prompt(space, state, scenario.DECISION)
    if new_text is not None:
        decisions.append({"id": "dec_new", "agent_id": state.agent, "decision_text": new_text})
    scenario.after_decision(space, report, "core", state)

    assert (not report.failed()) is passes


@pytest.mark.parametrize("windows", [False, True])
def test_interactive_core_scan_gives_the_agent_a_bounded_write_plan(monkeypatch, tmp_path, windows):
    import json
    import subprocess

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import interactive
    import scenario
    from common import Space

    monkeypatch.setattr(interactive, "WINDOWS", windows)
    space = Space(tmp_path / "scratch ü", 1)
    space.sample.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=space.sample, check=True)
    for cli in ("codex", "opencode", "claude-code"):
        state = scenario.State("calc", space.sample, scenario.tools()[cli])
        prompt = interactive._operator_core_prompt(space, state, scenario.SCAN)
        assert prompt.startswith("#scan ")
        assert "No other MCP calls" in prompt
        directory = space.root if cli == "codex" and not windows else space.sample
        fixture = directory / "scan-payloads.json"
        if cli == "codex" and windows:
            literal = fixture.resolve().as_posix().replace("'", "''")
            assert f"Get-Content -LiteralPath '{literal}' -Raw" in prompt
        else:
            assert json.dumps(str(fixture), ensure_ascii=False) in prompt
        assert "ü" in prompt and r"\u00fc" not in prompt
        plan = json.loads(fixture.read_text(encoding="utf-8"))
        if cli == "codex":
            assert prompt.endswith(
                'Call scan_material with the exact arguments under "scan_material". '
                'Use the other objects as the complete write_entry arguments. '
                'Write the scan, file entry, and architecture form in order. '
                'Replace COUNTER with the corresponding number from scan_material, and SCAN_ID with '
                'the returned scan ID. Copy all other values exactly. No other MCP calls.'
            )
            assert plan["scan_material"] == {"project": "calc"}
            assert list(plan) == ["scan_material", "scan", "file", "architecture"]
            for lens in ("scan", "file", "architecture"):
                assert plan[lens].keys() == {"lens", "project", "fields"}
                assert plan[lens]["lens"] == lens
                assert plan[lens]["project"] == "calc"
            assert plan["scan"]["fields"]["files_n"] == "COUNTER"
            assert plan["architecture"]["fields"]["trigger_id"] == "SCAN_ID"
        else:
            assert "Call scan_material without arguments" in prompt
            assert list(plan) == ["scan", "file", "architecture"]
            assert plan["scan"]["files_n"] == "COUNTER"
            assert plan["architecture"]["trigger_id"] == "SCAN_ID"
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=space.sample) == b""


def test_opencode_core_edit_requests_only_the_file_edit(scripted_onboarding, tmp_path):
    import scenario
    from common import Space

    space = Space(tmp_path, 1)
    state = scenario.State("calc", space.sample, scenario.tools()["opencode"])
    edit = scripted_onboarding._operator_core_prompt(space, state, scenario.EDIT)
    work = scripted_onboarding._operator_core_prompt(space, state, scenario.WORK)
    assert "Edit calc.py with the file editing tool" in edit
    assert "Do not run shell commands or tests in this turn" in edit
    assert work.startswith(scenario.step_prompt(space, state, scenario.WORK))
    assert "-m pytest -q test_calc.py" in work and "Do not install packages" in work


def test_windows_codex_core_tells_the_agent_its_actual_workspace(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import interactive
    import scenario
    from common import Space

    monkeypatch.setattr(interactive, "WINDOWS", True)
    space = Space(tmp_path, 1)
    state = scenario.State("calc", space.sample, scenario.tools()["codex"])
    for step in (scenario.EDIT, scenario.WORK):
        prompt = interactive._operator_core_prompt(space, state, step)
        assert prompt.startswith(scenario.step_prompt(space, state, step))
        assert f"working directory to `{space.sample.resolve()}`" in prompt
        assert "use absolute paths under that directory" in prompt
        assert "Get-Content" not in prompt and "Add-Content" not in prompt


@pytest.mark.parametrize("command", ["Get-ChildItem -LiteralPath '.'", "Add-Content -LiteralPath 'calc.py' -Value 'data'"])
def test_windows_edit_never_confirms_shell_escalation(monkeypatch, command):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import _core_approval
    import scenario

    frame = ("Would you like to run the following command?\n"
             f"Environment: local\n\n$ {command}\n\n› 1. Yes, proceed (y)\n3. No")
    keys = []
    check = _core_approval(SimpleNamespace(rendered=frame, send=keys.append), scenario.EDIT)
    assert check() == "unexpected Codex command approval"
    assert keys == []


def test_windows_fallback_confirms_only_literal_workspace_commands_once(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import ENTER, _core_approval, _powershell_path, _windows_read_commands
    import scenario

    project = tmp_path / "sample ü"
    approved = _windows_read_commands(project, "calc.py")
    with pytest.raises(ValueError):
        _windows_read_commands(project, "../outside.txt")
    listing = f"Get-ChildItem -LiteralPath {_powershell_path(project)} | Select-Object Name"
    edit = f"Add-Content -LiteralPath {_powershell_path(project / 'calc.py')} -Value '    return a - b'"
    keys = []
    screen = SimpleNamespace(rendered="", send=keys.append)
    check = _core_approval(screen, scenario.EDIT, command=edit, read_commands=approved)

    def ask(command, choice="1. Yes, proceed (y)"):
        screen.rendered = ("Would you like to run the following command?\n"
                           f"$ {command}\n› {choice}\n3. No")
        return check()

    assert not ask(listing)
    assert not ask(listing)
    assert ask(edit.replace("    return", "return")) == "unexpected Codex command approval"
    assert ask(f"{listing}; curl.exe example.com") == "unexpected Codex command approval"
    assert ask(f"Get-Content -LiteralPath {_powershell_path(tmp_path / 'outside.txt')}") == "unexpected Codex command approval"
    assert ask(edit, "2. Yes, and don't ask again (p)") == "unexpected Codex command approval"
    assert not ask(edit)
    assert keys == [ENTER, ENTER]


@pytest.mark.parametrize("variant", ["exact", "third", "wrong_indent", "foreign", "reversed", "read_already_approved"])
def test_windows_edit_approval_accepts_only_the_exact_pending_read_and_edit(monkeypatch, variant):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from core_mcp import EDIT_POWERSHELL
    from interactive import ENTER, _core_approval
    import scenario

    calc = "'C:/Users/runneradmin/AppData/Local/Temp/sp fresh ü-bucbxpz2/sample/calc.py'"
    read = f"Get-Content -LiteralPath {calc}"
    edit = EDIT_POWERSHELL.format(path=calc)
    keys = []
    screen = SimpleNamespace(rendered="", send=keys.append)
    monkeypatch.setattr(scenario.EDIT, "label", "Calculator edit")
    check = _core_approval(screen, scenario.EDIT, offline_command=read, command=edit)

    def ask(command):
        screen.rendered = ("Would you like to run the following command?\n"
                           "Environment: local\n"
                           "Reason: The sandbox denied access to calc.py.\n\n"
                           f"  $ {command}\n\n"
                           "› 1. Yes, proceed (y)\n  2. No, and tell Codex what to do differently (esc)")
        return check()

    lines = [read, edit]
    if variant == "third":
        lines.append(read)
    elif variant == "wrong_indent":
        lines[1] = edit.replace("    return", " return")
    elif variant == "foreign":
        lines[0] = read.replace("/sample/calc.py", "/other/calc.py")
    elif variant == "reversed":
        lines.reverse()
    elif variant == "read_already_approved":
        assert ask(read) == ""

    batch = "\n  ".join(lines)
    if variant == "exact":
        assert ask(batch) == ""
        assert ask(batch) == ""
        assert keys == [ENTER]
        assert ask(edit) == "unexpected Codex command approval"
        assert ask(read) == "unexpected Codex command approval"
        assert keys == [ENTER]
    else:
        assert ask(batch) == "unexpected Codex command approval"
        assert keys == ([ENTER] if variant == "read_already_approved" else [])


def test_windows_core_replays_read_and_append_from_scheduled_run(scripted_onboarding):
    from core_mcp import EDIT_POWERSHELL, TESTS_POWERSHELL
    import scenario

    # Rendered PTY frames in run 46481991174, job 142071662157. The abbreviated
    # report collapses spaces inside the quoted Python source.
    project = "C:/Users/runneradmin/AppData/Local/Temp/sp fresh ü-ilbpngog/sample"
    calc = f"'{project}/calc.py'"
    read = f"Get-Content -LiteralPath {calc}"
    edit = EDIT_POWERSHELL.format(path=calc)
    observed = f"Add-Content -LiteralPath {calc} -Value @('', 'def sub(a, b):', '    return a - b')"
    batch = f"{read}; {observed}"
    keys = []
    screen = SimpleNamespace(rendered="", send=keys.append)
    approve = scripted_onboarding._core_approval(screen, scenario.EDIT, offline_command=read, command=edit)

    def show(command):
        screen.rendered = ("Would you like to run the following command?\n"
                           f"  $ {command}\n\n› 1. Yes, proceed (y)")
        return approve()

    for other in (f"{observed}; {read}", f"{batch}; Get-Location", batch.replace("    return", " return")):
        assert show(other) == "unexpected Codex command approval"
    assert not keys
    assert show(batch) == ""
    assert show(read) == "unexpected Codex command approval"
    assert show(observed) == "unexpected Codex command approval"
    assert keys == [scripted_onboarding.ENTER]

    approve = scripted_onboarding._core_approval(
        screen, scenario.WORK, offline_command=TESTS_POWERSHELL.format(path=f"'{project}/test_calc.py'"),
        read_commands=(read,),
    )
    assert show(observed) == "unexpected Codex command approval"
    assert keys == [scripted_onboarding.ENTER]


def test_screen_diagnostic_hides_the_visible_suffix_of_a_masked_key(monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import _screen_tail

    suffix = "dummyVisibleTail1234"
    text = f"Claude Code API key sk-ant-… {suffix}\nDo you want to use this API key?"
    assert _screen_tail(SimpleNamespace(rendered=text, history="")) == (
        "Claude Code API key [redacted]\nDo you want to use this API key?"
    )


def test_claude_login_menu_is_named_in_startup_evidence(monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import _startup_failure

    menu = "Select login method:\n❯ Claude account\n  Anthropic Console\n  Cloud provider"
    screen = SimpleNamespace(rendered=menu, text=menu)
    assert _startup_failure(screen, "claude-code") == "L1 Claude Code requires login:\n" + menu


def test_startup_evidence_only_uses_the_selected_cli_dialogs(scripted_onboarding):
    menu = "Recent transcript: Trust this folder? Trust and continue"
    screen = SimpleNamespace(rendered=menu, text=menu)
    assert scripted_onboarding._startup_failure(screen, "opencode") == f"L1 unknown screen:\n{menu}"


def test_codex_waits_for_its_composer_after_a_sandbox_setup_frame(scripted_onboarding):
    interactive = scripted_onboarding
    frames = iter(["Setup the Codex agent sandbox", "› Ask Codex to do anything · ? for shortcuts"])
    screen = SimpleNamespace(rendered="", text="", send=lambda *_: pytest.fail("unexpected key"))

    def read():
        screen.rendered = next(frames, screen.rendered)

    screen.read = read
    assert interactive._ready(screen, interactive.scenario.tools()["codex"], 2, [])


def test_opencode_keeps_the_pinned_cli_without_updater_output(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from agents import tools

    env = tools()["opencode"].extra_env()
    assert env.get("OPENCODE_DISABLE_AUTOUPDATE") == "1"
    assert env.get("NODE_NO_WARNINGS") == "1"


def test_machine_uses_the_selected_cheap_models_and_the_right_provider_login(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from agents import give_login, model_for, tools
    from common import Space

    monkeypatch.setenv("SP_CLAUDE_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("CODEX_MODEL", "gpt-6-luna")
    monkeypatch.setenv("SP_OPENCODE_MODEL", "openai/gpt-6-luna")
    assert model_for("claude-code", "haiku") == "claude-haiku-5-5"
    assert model_for("codex", "haiku") == "gpt-6-luna"
    assert model_for("opencode", "haiku") == "openai/gpt-6-luna"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai")
    env = {}
    assert give_login(tools()["opencode"], tmp_path, Space(tmp_path, 1), env) == "$OPENAI_API_KEY"
    assert env == {"OPENAI_API_KEY": "synthetic-openai"}


def test_opencode_prepares_the_pinned_plugin_before_the_interactive_tty(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import agents
    from common import Space

    tool = agents.tools()["opencode"]
    monkeypatch.setattr(tool, "version", lambda: "1.19.3")
    monkeypatch.setattr(agents.shutil, "which", lambda _: "npm")
    calls = []
    artifacts = {
        "node_modules/@opencode-ai/plugin/package.json": '{"version": "1.19.3"}',
        "package.json": '{"dependencies": {"@opencode-ai/plugin": "1.19.3"}}',
        "package-lock.json": '{"lockfileVersion": 3}',
    }

    def install(args, *, timeout, **_kwargs):
        calls.append((args, timeout))
        prefix = Path(args[args.index("--prefix") + 1])
        for name, content in artifacts.items():
            path = prefix / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    monkeypatch.setattr(agents.subprocess, "run", install)
    space = Space(tmp_path, 1)
    env = {}
    tool.prepare_interactive(space, space.sample, env)
    [(command, timeout)] = calls
    home_package = space.home / ".config" / "opencode"
    assert command[-2:] == [str(home_package), "@opencode-ai/plugin@1.19.3"]
    assert timeout == 60
    for directory in (home_package, space.sample / ".opencode"):
        for name, content in artifacts.items():
            assert (directory / name).read_text(encoding="utf-8") == content
    assert env["XDG_DATA_HOME"] == str(space.home / ".local" / "share")
    excludes = (space.sample / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert "/.opencode/node_modules/" in excludes


@pytest.mark.parametrize(("windows", "canary"), [(True, False), (False, True)])
def test_opencode_sdk_install_timeout_reaches_report_without_child_output(monkeypatch, tmp_path, windows, canary):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import agents
    import interactive
    from common import Report, Space

    tool = agents.tools()["opencode"]
    monkeypatch.setattr(tool, "version", lambda: "1.19.3")
    monkeypatch.setattr(agents.shutil, "which", lambda _: "npm")
    monkeypatch.setattr(interactive, "WINDOWS", windows)
    monkeypatch.setattr(interactive, "Screen", lambda *_args, **_kwargs: pytest.fail("PTY started before SDK setup"))
    monkeypatch.setattr(interactive, "give_login", lambda *_: True)

    def timed_out(command, *, timeout, **_kwargs):
        raise agents.subprocess.TimeoutExpired(command, timeout, output=b"private-npm-output")

    monkeypatch.setattr(agents.subprocess, "run", timed_out)
    space = Space(tmp_path, 1)
    report = Report()
    assert interactive.smoke(space, report, "calc", space.sample, tool, "", space.home, 10, one_turn=canary) is None
    [failure] = report.failed()
    assert failure.name == "L1 the pinned OpenCode plugin is ready"
    assert failure.detail == "npm install for the pinned OpenCode plugin SDK timed out after 60 seconds"


@pytest.mark.parametrize("version", ["1.19.3", "1.19.4"])
def test_opencode_local_model_uses_only_a_matching_preinstalled_sdk(monkeypatch, tmp_path, version):
    import json
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import agents
    from common import Space

    seed = tmp_path / "pinned-sdk"
    sdk = seed / "node_modules" / "@opencode-ai" / "plugin" / "package.json"
    sdk.parent.mkdir(parents=True)
    sdk.write_text(json.dumps({"version": version}), encoding="utf-8")
    (seed / "package.json").write_text("{}", encoding="utf-8")
    (seed / "package-lock.json").write_text("{}", encoding="utf-8")
    tool = agents.tools()["opencode"]
    monkeypatch.setattr(tool, "version", lambda: "1.19.3")
    monkeypatch.setattr(agents.subprocess, "run", lambda *_args, **_kw: pytest.fail("the fixture invoked npm"))
    space = Space(tmp_path / "scratch", 1)
    if version != "1.19.3":
        with pytest.raises(RuntimeError, match="plugin SDK version"):
            tool.prepare_interactive(space, space.sample, {}, sdk_seed=seed)
        return
    tool.prepare_interactive(space, space.sample, {}, sdk_seed=seed)
    for prefix in (space.home / ".config" / "opencode", space.sample / ".opencode"):
        assert (prefix / sdk.relative_to(seed)).read_text(encoding="utf-8") == sdk.read_text(encoding="utf-8")
        assert (prefix / "package-lock.json").is_file()


@pytest.mark.parametrize(("cli", "menu", "name"), [
    ("claude-code", "Do you want to use this API key?", "Claude Code API key confirmation"),
    ("codex", "Trust this folder? Trust and continue", "Codex project folder trust"),
    ("codex", "Review hooks\n❯ Trust all and continue", "Codex project hooks trust"),
])
def test_startup_evidence_names_known_dialogs(monkeypatch, cli, menu, name) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import _startup_failure

    assert _startup_failure(SimpleNamespace(rendered=menu, text=menu), cli) == f"L1 {name}:\n{menu}"


def test_claude_approves_the_ci_key_in_its_disposable_profile(monkeypatch, tmp_path):
    import json

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from agents import give_login, tools
    from common import Space
    import stages

    key = "sk-ant-api03-testOnlyABCDEFGHIJKLMNOPQRST"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    space = Space(tmp_path / "scratch", 1)
    space.home.mkdir(parents=True)
    config = space.home / ".claude.json"
    config.write_text(json.dumps({"theme": "dark", "customApiKeyResponses": {
        "approved": ["old-synthetic-tail"], "rejected": [key[-20:]],
    }}), encoding="utf-8")
    env = {}
    assert give_login(tools()["claude-code"], tmp_path / "real-home", space, env) == "$ANTHROPIC_API_KEY"
    text = config.read_text(encoding="utf-8")
    assert key not in text
    assert json.loads(text) == {"theme": "dark", "customApiKeyResponses": {
        "approved": ["old-synthetic-tail", key[-20:]], "rejected": [],
    }}
    monkeypatch.setattr(stages, "stray", lambda _: [])
    stages.cleanup(space, keep=True)
    assert not config.exists() and space.home.exists()


def test_ci_reports_failed_check_details_only_in_the_report(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from common import Report

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    report = Report()
    report.add("startup", "CLI ready", False, "private diagnostic")
    printed = capsys.readouterr().out
    assert "CLI ready" in printed and "private diagnostic" not in printed
    assert report.failed()[0].detail == "private diagnostic"


def test_onboarding_uses_the_rendered_composer_after_the_menu_is_gone(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import interactive
    from agents import tools

    terminal = SimpleNamespace(text="select login method:", rendered="Claude Code\n❯\n? for shortcuts",
                               read=lambda: None)
    ticks = iter([0, 0, 0, 1, 1])
    monkeypatch.setattr(interactive, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None))
    assert interactive._ready(terminal, tools()["claude-code"], 10, [])


@pytest.mark.parametrize("ready", [False, True])
def test_canary_reports_startup_capture_and_task_verdicts(monkeypatch, tmp_path, ready):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import json
    import re
    import interactive
    from agents import tools
    from common import Report, Space

    space = Space(tmp_path, 1)
    tool = tools()["claude-code"]
    card = {"id": "tk_a123abcd", "project": "calc", "status": "agent", "agent_id": "cc-abcd1234"}
    chat = space.data / "projects/calc/chats/cc-abcd1234/chat.md"
    chat.parent.mkdir(parents=True)
    chat.with_name("meta.json").write_text(json.dumps({"session_ref": tool.session}), encoding="utf-8")
    inputs: list[str] = []

    class Screen:
        text = history = rendered = ""

        def __init__(self, *args, **kwargs):
            pass

        def send(self, line, **_kwargs):
            if line != interactive.ENTER:
                inputs.append(line)
                return
            prompt = inputs[-1]
            card["title"] = re.search(r"sp-task-[0-9a-f]+", prompt).group()
            reply = re.search(r"sp-reply-[0-9a-f]+", prompt).group()
            chat.write_text(f"# Chat\n## Turn 1\n**User**: {prompt}\n**Agent**: {reply}\n", encoding="utf-8")

        def wait_for(self, line, _timeout, **_kwargs):
            return line == inputs[-1]

        def close(self):
            pass

        def save_frame(self, _):
            pass

    monkeypatch.setattr(tool, "installed", lambda: True)
    monkeypatch.setattr(interactive, "Screen", Screen)
    monkeypatch.setattr(interactive, "give_login", lambda *_: True)
    monkeypatch.setattr(interactive, "_ready", lambda *_: ready)
    monkeypatch.setattr(interactive, "_wait_for_turn", lambda screen, check, seconds: "" if check() else "failure")
    monkeypatch.setattr(interactive, "get", lambda _, path: {"tasks": []} if path.startswith("/api/tasks") else {
        "agents": [{"agent_id": card["agent_id"], "session_ref": tool.session}],
    })
    monkeypatch.setattr(interactive, "new_task_rows", lambda *args: [card])
    report = Report()
    result = interactive.smoke(space, report, "calc", tmp_path, tool, "stub", tmp_path, 10, one_turn=True)
    layers = report.notes["interactive:claude-code layers"]
    profile = json.loads((space.home / ".claude.json").read_text(encoding="utf-8"))
    assert profile["projects"][str(tmp_path.resolve())]["hasTrustDialogAccepted"] is True
    settings = json.loads((space.home / "settings.json").read_text(encoding="utf-8"))
    assert settings["enableAllProjectMcpServers"] is True
    if ready:
        assert result.task == card["id"]
        assert len(inputs) == 1 and inputs[0].startswith("#task ") and not report.failed()
        assert 'tags to ["ag_followup"]' in inputs[0]
        assert layers == {"L1": "pass", "L2": "pass", "L3": "pass"}
    else:
        assert result is None and not inputs and report.failed()
        assert layers == {"L1": "fail", "L2": "blocked by L1", "L3": "blocked by L2"}


@pytest.mark.parametrize("on_actions", [False, True], ids=["local", "actions"])
def test_canary_uses_setup_api_without_installing_or_opening_a_browser(monkeypatch, tmp_path, on_actions):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import run
    from common import Report, Space

    monkeypatch.setenv("GITHUB_ACTIONS", "true" if on_actions else "false")
    if on_actions:
        monkeypatch.setenv("SP_AGENT_PREFLIGHT_RESULT", "success")
    space = Space(tmp_path, 8124)
    seen = []
    monkeypatch.setattr(run.stages, "make_sample", lambda _: seen.append("commit sample"))
    def start(_, command, log, env, *, cwd):
        assert command[-2:] == ["-m", "backend.server"] and cwd.name == "backend"
        assert env["SP_DATA_ROOT"] == str(space.data)
        seen.append("server")
        return SimpleNamespace(poll=lambda: None)

    def setup(url, body):
        assert url.endswith("/api/setup/integrate") and body["write_codex_hooks"]
        assert not body["write_claude_hooks"]
        seen.append("setup API")

    def smoke(_, report, code, folder, tool, model, home, seconds, *, one_turn):
        assert tool.name == "codex" and one_turn
        seen.append("one turn")

    monkeypatch.setattr(run.stages, "start", start)
    monkeypatch.setattr(run.stages, "install", lambda *_: pytest.fail("canary has no install stage"))
    monkeypatch.setattr(run.stages, "screens", lambda *_: pytest.fail("canary has no browser stage"))
    monkeypatch.setattr(run, "wait_for", lambda *_: True)
    monkeypatch.setattr(run, "http", setup)
    monkeypatch.setattr(run, "smoke", smoke)
    monkeypatch.setattr(run, "get", lambda *_: {"totals": {}})
    monkeypatch.setattr(run, "finish", lambda *_: 0)
    assert run.canary(space, Report(), SimpleNamespace(model="stub", turn_seconds=10), ["codex"], 0) == 0
    assert seen == ["commit sample", "server", "setup API", "one turn"]



@pytest.mark.parametrize("on_actions", [False, True], ids=["local", "actions"])
def test_canary_cleans_up_and_records_unexpected_setup_error(monkeypatch, tmp_path, on_actions):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import run
    from common import Report, Space

    monkeypatch.setenv("GITHUB_ACTIONS", "true" if on_actions else "false")
    if on_actions:
        monkeypatch.setenv("SP_AGENT_PREFLIGHT_RESULT", "success")
    space = Space(tmp_path / "test-machine", 8124)
    out = tmp_path / "report"
    monkeypatch.setattr(run, "OUT", out)
    monkeypatch.setattr(run.stages, "stop", lambda _: None)

    def fail(_):
        space.home.mkdir()
        (space.home / ".claude.json").write_text("simulated login", encoding="utf-8")
        raise RuntimeError("private diagnostics")

    monkeypatch.setattr(run.stages, "make_sample", fail)
    args = SimpleNamespace(model="stub", turn_seconds=10, keep=False, agent_runs=1)
    assert run.canary(space, Report(), args, ["claude-code"], 0) == 1
    assert not space.root.exists()
    report = (out / "report.json").read_text(encoding="utf-8")
    assert "RuntimeError" in report
    assert "private diagnostics" not in report


def test_finish_cleans_up_if_the_report_cannot_be_written(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import run
    from common import Report, Space

    space = Space(tmp_path / "test-machine", 8124)
    space.home.mkdir(parents=True)
    report = Report()
    monkeypatch.setattr(run, "OUT", tmp_path / "report")

    def fail(_):
        raise OSError("unwritable report")

    monkeypatch.setattr(report, "write", fail)
    with pytest.raises(OSError, match="unwritable report"):
        run.finish(space, report, SimpleNamespace(keep=False, agent_runs=1), 0, space.root / "screens")
    assert not space.root.exists()



def test_report_redacts_nested_diagnostic_notes(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import json
    from common import PLANTED_KEY, Report

    report = Report(notes={"fixture": [{PLANTED_KEY: ("notice " + PLANTED_KEY, 12)}]})
    destination = tmp_path / "report.json"
    report.write(destination)
    raw = destination.read_text(encoding="utf-8")
    assert PLANTED_KEY not in raw
    assert json.loads(raw)["notes"]["fixture"] == [{"[redacted]": ["notice [redacted]", 12]}]



def test_actions_canary_cannot_start_an_agent_without_provider_preflight(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import run
    from common import Report, Space

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("SP_AGENT_PREFLIGHT_RESULT", "failure")
    monkeypatch.setattr(run.stages, "make_sample", lambda *_: pytest.fail("the canary started before L0 passed"))
    monkeypatch.setattr(run, "OUT", tmp_path / "report")
    space = Space(tmp_path / "test-machine", 8124)
    args = SimpleNamespace(model="stub", turn_seconds=10, keep=False, agent_runs=1)
    report = Report()
    assert run.canary(space, report, args, ["codex"], 0) == 1
    assert report.notes["canary layers"] == dict.fromkeys(("L1", "L2", "L3"), "blocked by L0")
    assert [check.name for check in report.failed()] == ["L0 provider preflight"]



@pytest.mark.parametrize(("server", "operation", "lens", "title", "choice", "allowed"), [
    ("slightly-parallel", "write_entry", "task", "sp-expected", "› 1. Allow", True),
    ("slightly-parallel", "write_entry", "task", "sp-other", "› 1. Allow", False),
    ("slightly-parallel", "write_entry", "task", "sp-expected", "› 3. Always allow", False),
    ("slightly-parallel", "task_control", "task", "sp-expected", "› 1. Allow", False),
    ("slightly-parallel", "write_entry", "decision", "sp-expected", "› 1. Allow", False),
    ("other", "write_entry", "task", "sp-expected", "› 1. Allow", False),
])
def test_codex_only_confirms_the_pending_canary_task(monkeypatch, server, operation, lens, title, choice, allowed):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import ENTER, _approve_task_write

    frame = (f'Allow the {server} MCP server to run tool "{operation}"?\n'
             f'    fields: {{"title": "{title}", "status": "agent"}}\n'
             f'    lens: {lens}\n\n    {choice} Run the tool and continue')
    keys = []
    assert _approve_task_write(SimpleNamespace(rendered=frame, send=keys.append), "sp-expected") is allowed
    assert keys == ([ENTER] if allowed else [])



@pytest.mark.parametrize(("step", "tool", "arguments", "choice", "allowed"), [
    ("SCAN", "scan_material", "", "1. Allow Run the tool and continue", True),
    ("SCAN", "scan_material", "  unexpected: true\n", "1. Allow", False),
    ("SCAN", "write_entry", "  lens: decision\n", "1. Allow", False),
    ("DONE", "task_control", "  op: after_done\n", "1. Allow Run the tool and continue", True),
    ("DONE", "task_control", '  op: after_done\n  proposals: [{"title":"extra"}]\n', "1. Allow", False),
    ("RULE", "write_entry", '  lens: rule\n', "1. Allow", False),
    ("DECISION", "write_entry", '  lens: decision\n'
     '  fields: {"decision": "Use pytest for the calculator tests."}\n', "1. Allow", True),
    ("DECISION", "write_entry", '  lens: decision\n'
     '  fields: {"decision": "Use pytest for the calculator tests.", "x...\n', "1. Allow", False),
    ("DECISION", "write_entry", '  lens: decision\n'
     '  fields: {"decision": "Use another runner."}\n', "1. Allow", False),
    ("DONE", "task_control", "  op: after_done\n", "3. Always allow", False),
])
def test_codex_core_only_confirms_the_exact_expected_mcp_call(
    monkeypatch, step, tool, arguments, choice, allowed,
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import ENTER, _core_approval
    import scenario

    frame = (f'Field 1/1\n  Allow the slightly-parallel MCP server to run tool "{tool}"?\n'
             f'{arguments}\n  › {choice}\n  2. Allow for this session')
    keys = []
    check = _core_approval(SimpleNamespace(rendered=frame, send=keys.append), getattr(scenario, step))
    assert bool(check()) is not allowed
    assert keys == ([ENTER] if allowed else [])
    if allowed:
        assert check() == "" and keys == [ENTER]



@pytest.mark.parametrize(("in_stderr", "tool", "ending", "refused"), [
    (True, "write_entry", ", so the command did nothing", True),
    (True, "write_entry", " — no task was made", True),
    (True, "write_entry", ".", True),
    (True, "write_entry", "", True),
    (True, "write_entry", "by default", False),
    (False, "write_entry", ", so the command did nothing", False),
    (True, "read_entry", ", so the command did nothing", False),
])
def test_codex_helper_requires_the_actual_mcp_failure(monkeypatch, tmp_path, in_stderr, tool, ending, refused):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import json
    from common import Space
    from helper_smoke import _mcp_refused

    reason = "this chat (codex-fixture) is marked a helper chat (codex-exec); operator commands do not apply here"
    failure = (f"\x1b[31mmcp: slightly-parallel/{tool} (failed)\x1b[0m\n"
               f"\x1b[1mcodex\x1b[0m\n422: {reason}{ending}")
    log = "\n--- stderr ---\n" + failure if in_stderr else failure + "\n--- stderr ---\n"
    space = Space(tmp_path, 1)
    sessions = space.home / ".codex" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "rollout-session.jsonl").write_text(json.dumps({
        "type": "response_item",
        "payload": {"type": "message", "role": "assistant", "content": reason},
    }), encoding="utf-8")
    agent = SimpleNamespace(name="codex", session="session", last_log=lambda _: log)
    assert _mcp_refused(space, agent, reason) is refused


@pytest.mark.parametrize(("tool", "is_error", "status", "refused"), [
    ("write_entry", True, 422, True),
    ("write_entry", False, 422, False),
    ("write_entry", True, 401, False),
    ("read_entry", True, 422, False),
])
def test_codex_helper_requires_the_error_flag_and_number_in_structured_stderr(
    monkeypatch, tmp_path, tool, is_error, status, refused,
):
    import json

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from common import Space
    from helper_smoke import _mcp_refused

    reason = "this chat (codex-fixture) is marked a helper chat (codex-exec); operator commands do not apply here"
    payload = {"content": [{"type": "text", "text": f"{status}: {reason}, so the #task made no task"}],
               "isError": is_error}
    log = f"\n--- stderr ---\nmcp: slightly-parallel/{tool} (failed)\ncodex\n{json.dumps(payload)}\nhook: Stop"
    agent = SimpleNamespace(name="codex", session="session", last_log=lambda _: log)
    assert _mcp_refused(Space(tmp_path, 1), agent, reason) is refused


@pytest.mark.parametrize("billing", [False, True])
def test_helper_refusal_requests_a_valid_task_payload_first(monkeypatch, tmp_path, billing):
    import json

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    import helper_smoke
    from common import Report, Space

    prompts = []

    def say(prompt, *_):
        prompts.append(prompt)
        return SimpleNamespace(ok=False, error="probe ended after collecting the prompt",
                               text="HTTP 402 Payment Required" if billing else "")

    monkeypatch.setattr(helper_smoke, "give_login", lambda *_: True)
    monkeypatch.setattr(helper_smoke, "get", lambda *_: {"tasks": []})
    tool = SimpleNamespace(name="codex", installed=lambda: True, say=say)
    space = Space(tmp_path, 1)
    report = Report()
    helper_smoke.helper_smoke(space, report, "calc", space.sample, tool, "stub", space.home, 1, "codex-operator")
    assert report.failed()[-1].failure_class == ("outside (billing)" if billing else "unclassified")
    prompt, = prompts
    payload = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])[0]
    assert payload == {"title": prompt.split()[1].rstrip("."), "description": "Verify that a helper cannot create a task."}



def test_codex_rule_approval_waits_for_the_new_saved_rule(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import ENTER, RULE_INTERPRETATION, _core_approval
    import scenario

    keys = []
    current_id = ""
    screen = SimpleNamespace(send=keys.append, rendered=(
        '  Allow the slightly-parallel MCP server to run tool "interpret"?\n'
        '  id: rl_new\n  lens: rule\n'
        f'  text: {RULE_INTERPRETATION}\n\n  › 1. Allow Run the tool and continue'
    ))
    check = _core_approval(screen, scenario.RULE, lambda: current_id)
    assert not check() and not keys
    current_id = "rl_old"
    assert check() == "unexpected Codex MCP approval arguments" and not keys
    current_id = "rl_new"
    assert not check() and keys == [ENTER]



@pytest.mark.parametrize(("operation", "choice", "allowed"), [
    ("git add calc.py test_calc.py && git commit -m 'Add calculator tests'", "1. Yes, proceed (y)", True),
    ("git add calc.py test_calc.py && git commit -m 'Add calculator tests'", "2. Yes, and don't ask again (p)", False),
    ("git add . && git commit -m 'Add calculator tests'", "1. Yes, proceed (y)", False),
    ("git add calc.py test_calc.py && git push", "1. Yes, proceed (y)", False),
    ("git -C 'C:/Temp/sp fresh ü/sample' status --short; "
     "git -C 'C:/Temp/sp fresh ü/sample' log -1 --format='%h %s%n%b'", "1. Yes, proceed (y)", False),
])
def test_codex_core_accepts_only_the_exact_local_commit_command(monkeypatch, operation, choice, allowed):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"))
    from interactive import ENTER, _core_approval
    import scenario

    keys = []
    frame = (f"  Would you like to run the following command?\n"
             f"  Environment: local\n\n  $ {operation}\n\n"
             f"  › {choice}\n  3. No")
    screen = SimpleNamespace(rendered=frame, send=keys.append)
    check = _core_approval(screen, scenario.WORK,
                           command="git add calc.py test_calc.py && git commit -m 'Add calculator tests'")
    assert bool(check()) is not allowed
    assert keys == ([ENTER] if allowed else [])
    if allowed:
        assert not check() and keys == [ENTER]


def test_opencode_timeout_keeps_only_latest_turn_statuses(scripted_onboarding, tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    home = tmp_path / "тест ü"
    workspace = tmp_path / "scratch" / "sample"
    database = home / ".local/share/opencode/opencode.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript("""
            CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
        """)
        messages = [
            ("old", "wanted", 1, {"role": "user"}),
            ("old-answer", "wanted", 2, {"role": "assistant", "parentID": "old", "finish": "stop"}),
            ("current", "wanted", 3, {"role": "user"}),
            ("mcp", "wanted", 4, {"role": "assistant", "parentID": "current", "finish": "tool-calls"}),
            ("skill", "wanted", 5, {"role": "assistant", "parentID": "current"}),
            ("other", "unrelated", 6, {"role": "user"}),
        ]
        connection.executemany("INSERT INTO message VALUES (?, ?, ?, ?)",
                               [(mid, session, ts, json.dumps(row)) for mid, session, ts, row in messages])
        parts = [
            ("write", "mcp", "wanted", 4, {"type": "tool", "tool": "slightly-parallel_write_entry",
                                           "state": {"status": "completed", "output": "private raw payload"}}),
            ("skill", "skill", "wanted", 5, {"type": "tool", "tool": "skill", "state": {"status": "running"}}),
            ("first-shell", "skill", "wanted", 6, {"type": "tool", "tool": "bash", "state": {
                "status": "completed", "input": {"command": "private command", "description": "private text"}}}),
            ("blocked-shell", "skill", "wanted", 7, {"type": "tool", "tool": "bash", "state": {
                "status": "running", "input": {"command": "pytest -q", "workdir": "../..//private-path/sample",
                                               "description": "private notes"}}}),
            ("stray", "skill", "unrelated", 8, {"type": "text", "text": "private continuation"}),
        ]
        connection.executemany("INSERT INTO part VALUES (?, ?, ?, ?, ?)",
                               [(pid, mid, sid, ts, json.dumps(row)) for pid, mid, sid, ts, row in parts])
        connection.commit()
    assert scripted_onboarding._opencode_turn_evidence(home, "wanted") == {
        "state": "sampled",
        "assistant": [
            {"finished": True, "error": False, "text_emitted": False,
             "tools": [{"tool": "write_entry", "status": "completed"}]},
            {"finished": False, "error": False, "text_emitted": False,
             "tools": [{"tool": "skill", "status": "running"}, {"tool": "other", "status": "completed"},
                       {"tool": "other", "status": "running"}]},
        ],
    }
    diagnostic = scripted_onboarding._opencode_turn_evidence(home, "wanted", workspace=workspace)
    shell_history = diagnostic["assistant"][-1]["tools"][1:]
    assert shell_history == [
        {"tool": "shell", "status": "completed",
         "arguments": {"command": "[redacted]", "workdir": "default workspace"}},
        {"tool": "shell", "status": "running",
         "arguments": {"command": "pytest -q", "workdir": "../[redacted]/sample"}},
    ]
    assert "private" not in json.dumps(diagnostic)
    assert scripted_onboarding._opencode_turn_evidence(tmp_path, "wanted") == {"state": "unavailable"}


@pytest.mark.parametrize("invalid", ["", "reply ID", "tag", "description", "permission"])
def test_opencode_core_requires_the_captured_id_and_requested_card(scripted_onboarding, monkeypatch, tmp_path, invalid):
    import json
    import re

    import scenario
    from common import Report, Space

    interactive = scripted_onboarding
    space = Space(tmp_path, 1)
    tool = scenario.tools()["opencode"]
    agent, task, session = "oc-abcd1234", "tk_abcd1234", "core-session"
    description = "Verify the disposable calculator task is recorded."
    chat = space.data / "projects/calc/chats" / agent / "chat.md"
    chat.parent.mkdir(parents=True)
    chat.with_name("meta.json").write_text(json.dumps({"session_ref": session}), encoding="utf-8")
    card = {"id": task, "agent_id": agent, "project": "calc", "status": "agent"}
    typed, frames, cancellation = [], [], []

    class Screen:
        rendered = history = text = ""
        exited = False

        def __init__(self, *_args, **_kwargs):
            pass

        def send(self, value, **_kwargs):
            if value == "\x1b":
                cancellation.append(value)
                self.exited = True
                return
            if value != interactive.ENTER:
                typed.append(value)
                return
            prompt = typed[-1]
            if prompt.startswith("Add a function sub"):
                self.rendered = (
                    "  ┃  △ Permission required\n"
                    "  ┃  ← Access external directory /private/var/folders/runner/sample\n"
                    "  ┃  Allow once  Allow always  Reject ctrl+f fullscreen"
                )
                return
            if prompt.startswith("#task"):
                card["title"] = prompt.split()[1].rstrip(".")
                reply = "tk_00000000" if invalid == "reply ID" else task
            else:
                reply = re.search(r"sp-reply-[0-9a-f]+", prompt).group()
            with chat.open("a", encoding="utf-8") as record:
                record.write(f"\n## Turn {len(typed)}\n**User**: {prompt}\n**Agent**: {reply}\n")

        def wait_for(self, line, _timeout, **_kwargs):
            return line == typed[-1]

        def read(self):
            pass

        def save_frame(self, reason):
            frames.append(reason)

        def close(self):
            pass

    def get(_space, path):
        if path.endswith(task):
            return {"description": "" if invalid == "description" else description,
                    "metadata": {"tags": "ag_debt" if invalid == "tag" else "ag_followup"}}
        return {"tasks": [], "agents": [{"agent_id": agent, "session_ref": session}]}

    monkeypatch.setattr(tool, "installed", lambda: True)
    monkeypatch.setattr(interactive, "give_login", lambda *_: True)
    monkeypatch.setattr(interactive, "WINDOWS", False)
    monkeypatch.setattr(interactive, "Screen", Screen)
    monkeypatch.setattr(interactive, "_ready", lambda *_: True)
    monkeypatch.setattr(interactive, "get", get)
    monkeypatch.setattr(interactive, "new_task_rows", lambda *_: [card])
    monkeypatch.setattr(scenario, "CORE", [scenario.EDIT] if invalid == "permission" else [])

    report = Report()
    result = interactive.smoke(space, report, "calc", tmp_path, tool, "stub", space.home, 1, core=True)
    assert bool(result) is (not invalid or invalid == "permission")
    if invalid == "permission":
        [failure] = report.failed()
        assert failure.name == f"{scenario.EDIT.label}: the operator turn and answer are captured"
        assert failure.detail.startswith("unexpected OpenCode permission prompt\n")
        assert "Access external directory" in failure.detail
        assert frames == ["unexpected OpenCode permission prompt"]
        assert cancellation == ["\x1b"]
        assert interactive.time.monotonic() == 0
    elif invalid:
        assert report.failed()[-1].name == "OpenCode recorded the ID and fields of the created task"
    prompt = typed[1]
    assert "Call the Slightly Parallel write_entry tool once" in prompt
    assert "Do not call any other tool" in prompt and "only the returned task ID" in prompt
    args, _ = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])
    assert args == {"lens": "task", "fields": {"title": card["title"], "description": description,
                                              "status": "agent", "tags": ["ag_followup"]}}



def test_core_recovery_only_cancels_and_waits_for_the_empty_composer(scripted_onboarding):
    screen_module = scripted_onboarding
    ready = "› Ask Codex to do anything\n? for shortcuts"
    approval = ("Would you like to run the following command?\n"
                "Environment: local\n\n$ echo unexpected\n\n› 1. Yes, proceed (y)\n3. No")
    frames = iter((approval + "\n" + ready, ready, ready))
    keys = []
    screen = SimpleNamespace(exited=False, rendered=approval, send=keys.append)
    screen.read = lambda: setattr(screen, "rendered", next(frames))
    assert screen_module._recover_core_composer(screen, "codex", "unexpected Codex command approval")
    assert keys == ["\x1b"]
    assert not screen_module._recover_core_composer(screen, "codex", "L4 provider error (L0-billing)")
    assert keys == ["\x1b"]


def test_composer_waits_for_the_next_ready_frame_without_one_second_delay(scripted_onboarding):
    from agents import tools

    screen = SimpleNamespace(rendered="Claude Code\n❯ Try a test\n? for shortcuts", read=lambda: None)
    assert scripted_onboarding._ready(screen, tools()["claude-code"], 0.7, [])


@pytest.mark.parametrize("selected_row", ["❯ ✔ Auto (match terminal)", " > √   Auto (match terminal)"])
def test_claude_theme_waits_for_the_selected_row_and_confirms_once(scripted_onboarding, selected_row):
    from agents import tools

    title = "Choose the text style that looks best with your terminal"
    selected = f"{title}\n{selected_row}\n    Dark mode"
    frames = iter((
        title,
        f"{title}\n    √ Auto (match terminal)",
        f"{title}\n{selected_row[:-1]}",
        *([selected] * 6),
        "Claude Code\n❯ Try a test\n? for shortcuts",
    ))
    accepted = []
    screen = SimpleNamespace(text="", send=lambda key: accepted.append((key, screen.text)))
    screen.read = lambda: setattr(screen, "text", next(frames, screen.text))
    answered = []
    assert scripted_onboarding._ready(screen, tools()["claude-code"], 3, answered)
    assert accepted == [(scripted_onboarding.ENTER, selected)]
    assert answered == ["Claude Code default theme accepted"]


@pytest.mark.parametrize(("extra", "closing", "matches"), [("", "b482", True), ("extra\n", "b482", False), ("", "wrong", False)])
def test_capture_matches_the_entire_original_claude_paste(scripted_onboarding, tmp_path, extra, closing, matches):
    prompt = "#task A long pasted prompt"
    chat = tmp_path / "chat.md"
    chat.write_text(
        f'## Turn 1\n**User**: \n\n<pasted_content id="b482">\n{extra}{prompt}\n'
        f'</pasted_content id="{closing}">\n**Agent**: done\n',
        encoding="utf-8",
    )
    assert scripted_onboarding._last_reply(chat, prompt) == ("done" if matches else "")


def test_claude_folder_trust_tolerates_partial_frames_and_does_not_move_twice(scripted_onboarding):
    from agents import tools

    interactive = scripted_onboarding
    keys = []
    no = "Accessing workspace /tmp/sample:\n  > No, exit\n  Yes, I trust this folder\nEsc to cancel"
    yes = "Accessing workspace /tmp/sample:\n  No, exit\n  > Yes, I trust this folder"
    frames = iter(["Accessing workspace:\n  No, exit\n  Yes, I trust this folder"]
                  + [no] * 6 + [yes] * 6 + ["Claude Code\n❯ Try writing a test\n? for shortcuts"])
    screen = SimpleNamespace(text="", send=keys.append)
    screen.read = lambda: setattr(screen, "text", next(frames, screen.text))
    answered = []
    assert interactive._ready(screen, tools()["claude-code"], 5, answered)
    assert keys == [interactive.DOWN, interactive.ENTER]
    assert answered == ["Claude Code project folder trusted"]


def test_codex_waits_before_confirming_the_first_paint_of_folder_trust(scripted_onboarding):
    from agents import tools

    interactive = scripted_onboarding
    paints = 0
    keys = []
    menu = "Trust this folder?\n› 1. Trust and continue\n  2. Back to Agent Command Center"
    screen = SimpleNamespace(text=menu)

    def read():
        nonlocal paints
        paints += 1
        if keys:
            screen.text = "› Ask Codex to do anything · ? for shortcuts"

    screen.read = read
    screen.send = lambda key: keys.append((key, paints))
    assert interactive._ready(screen, tools()["codex"], 3, [])
    assert len(keys) == 1 and keys[0][0] == interactive.ENTER and keys[0][1] >= 4


def test_capture_checks_a_claude_paste_with_literal_text_after_the_envelope(scripted_onboarding, tmp_path):
    chat = tmp_path / "chat.md"
    chat.write_text(
        '## Turn 1\n**User**: \n\n<pasted_content id="b482">\n#task The exact original \n'
        '</pasted_content id="b482">\nvisible tail\n**Agent**: done\n',
        encoding="utf-8",
    )
    assert scripted_onboarding._last_reply(chat, "#task The exact original visible tail") == "done"
    assert scripted_onboarding._last_reply(chat, "#task The exact original wrong tail") == ""


def _paid_core_approval_frames():
    import json

    fixture = Path(__file__).parent / "fixtures" / "terminal-approvals" / "paid-core-shell.json"
    return [pytest.param(frame, id=f"{frame['sha']}-{frame['platform']}-{i}")
            for i, frame in enumerate(json.loads(fixture.read_text(encoding="utf-8")))]


@pytest.mark.parametrize("case", _paid_core_approval_frames())
def test_paid_core_shell_approval_frames(scripted_onboarding, case):
    keys = []
    screen = SimpleNamespace(rendered=case["frame"], send=keys.append)
    if len(case["commands"]) == 2:
        read, edit = case["commands"]
        approve = scripted_onboarding._core_approval(screen, scripted_onboarding.scenario.EDIT,
                                                      offline_command=read.strip(), command=edit.strip())
    else:
        approve = scripted_onboarding._core_approval(screen, scripted_onboarding.scenario.WORK, read_commands=tuple(case["commands"]))
    assert approve() == case["decision"]
    assert keys == ([] if case["decision"] else [scripted_onboarding.ENTER])


@pytest.mark.parametrize(("command", "accepted"), [
    (r"Get-Content -LiteralPath 'C:\Temp\sample\scan-payloads.json' -Raw", True),
    (r'Get-Content -LiteralPath "C:\Temp\sample\scan-payloads.json" -Raw', True),
    (r"Get-Content -LiteralPath 'C:\Temp\outside\scan-payloads.json' -Raw", False),
    (r"Get-Content -LiteralPath 'C:\Temp\sample\..\sample\scan-payloads.json' -Raw", False),
    (r'Get-Content -LiteralPath "$env:TEMP\sample\scan-payloads.json" -Raw', False),
    ("Get-Content -LiteralPath 'scan-payloads.json' -Raw", False),
    ("Get-Content -LiteralPath 'C:/Temp/sample/scan-payloads.json'", False),
    ("Get-Content -LiteralPath 'C:/Temp/sample/scan-payloads.json' -Raw; Get-Location", False),
    ("Get-ChildItem -LiteralPath 'C:/Temp/sample/scan-payloads.json' -Raw", False),
])
def test_windows_read_approval_matches_only_the_same_literal_operation(scripted_onboarding, command, accepted):
    keys = []
    frame = ("Would you like to run the following command?\n"
             f"  $ {command}\n\n› 1. Yes, proceed (y)")
    screen = SimpleNamespace(rendered=frame, send=keys.append)
    approve = scripted_onboarding._core_approval(
        screen, scripted_onboarding.scenario.SCAN, read_commands=("Get-Content -LiteralPath 'C:/Temp/sample/scan-payloads.json' -Raw",),
    )
    assert (approve() == "") is accepted
    assert keys == ([scripted_onboarding.ENTER] if accepted else [])


@pytest.mark.parametrize("persisted", [True, False])
def test_codex_hook_trust_retries_one_dropped_directional_key(scripted_onboarding, tmp_path, persisted):
    from agents import tools

    interactive = scripted_onboarding
    config = tmp_path / "config.toml"
    review = ("Hooks need review\n  2 hooks are new or changed.\n\n"
              "› 1. Review hooks\n  2. Trust all and continue\n"
              "  3. Continue without trusting (hooks won't run)\n\n  enter confirm · esc skip")
    trust = review.replace("› 1.", "  1.").replace("  2. Trust", "› 2. Trust")
    keys = []

    class Screen:
        text = ""
        rendered = review.split("  3.", 1)[0]
        complete_since = None

        def read(self):
            if self.complete_since is None and interactive.time.monotonic() >= 0.4:
                self.rendered = review
                self.complete_since = interactive.time.monotonic()

        def send(self, key):
            assert self.complete_since is not None
            assert interactive.time.monotonic() - self.complete_since >= interactive.MENU_SELECTION_STABLE_S
            keys.append(key)
            if keys == [interactive.DOWN, interactive.DOWN]:
                self.rendered = trust
            elif key == interactive.ENTER:
                assert self.rendered == trust
                if persisted:
                    config.write_text('trusted_hash = "fixture"\n', encoding="utf-8")
                self.rendered = "› Ask Codex to do anything · ? for shortcuts"

    answered = []
    assert interactive._ready(Screen(), tools()["codex"], 5, answered, config) is persisted
    assert keys == [interactive.DOWN, interactive.DOWN, interactive.ENTER]
    assert any("key not taken" in entry for entry in answered)
    assert "Codex project hooks trusted" in answered


@pytest.mark.parametrize("partial_choice", ["W", "2. No", "3. No"])
def test_windows_core_waits_for_the_command_approval_redraw(scripted_onboarding, partial_choice):
    command = "Add-Content -LiteralPath 'C:/Temp/sp fresh ü/sample/calc.py' -Value '    return a - b'"
    question = "Would you like to run the following command?\n"
    keys = []
    # Windows first painted only part of the preview and the menu's leading W
    # (run 45983683860, attempt 1). Reading it twice still must not answer it.
    screen = SimpleNamespace(
        rendered=question + f"  $ Add-Content -LiteralPath 'C:/Temp/sp\n› {partial_choice}",
        send=keys.append,
    )
    check = scripted_onboarding._core_approval(screen, scripted_onboarding.scenario.EDIT, command=command)
    assert check() == check() == ""
    assert keys == []

    screen.rendered = question + f"  $ {command}/outside\n› 1. Yes, proceed (y)"
    assert check() == "unexpected Codex command approval"
    for number in (2, 3):
        screen.rendered = question + f"  $ {command}\n› {number}. No, and tell Codex what to do differently (esc)"
        assert check() == "unexpected Codex command approval"
    assert keys == []

    screen.rendered = question + f"  $ {command}\n› 1. Yes, proceed (y)"
    assert check() == check() == ""
    assert keys == [scripted_onboarding.ENTER]



def test_windows_core_edit_names_both_exact_reads_in_order(scripted_onboarding, tmp_path):
    contract = "Get-Content -LiteralPath 'C:/Temp/sp fresh ü/sample/SLIGHTLY-PARALLEL.md'"
    calc = "Get-Content -LiteralPath 'C:/Temp/sp fresh ü/sample/calc.py'"
    edit = "Add-Content -LiteralPath 'C:/Temp/sp fresh ü/sample/calc.py' -Value '    return a - b'"
    project_contract = tmp_path / "SLIGHTLY-PARALLEL.md"
    project_contract.write_text("# Existing contract\n", encoding="utf-8")
    prompt = scripted_onboarding._windows_edit_prompt("Add subtraction.", calc, contract, edit, project_contract)
    assert f"`{contract}`" in prompt
    assert "instead of trying other commands" in prompt
    assert calc not in prompt and edit not in prompt
    section = scripted_onboarding.WINDOWS_CORE_EDIT_SECTION
    assert section in prompt
    instructions = project_contract.read_text(encoding="utf-8")
    assert instructions.startswith("# Existing contract\n")
    assert instructions.index(section) < instructions.index(calc) < instructions.index(edit)


def test_windows_core_edit_prompt_fits_the_conpty_composer(scripted_onboarding, tmp_path):
    from core_mcp import EDIT_POWERSHELL

    workspace = "C:/Users/runneradmin/AppData/Local/Temp/pytest-of-runneradmin/pytest-1/test_codex_runs_full_core_agai0/sample"
    contract = f"Get-Content -LiteralPath '{workspace}/SLIGHTLY-PARALLEL.md'"
    calc_path = f"'{workspace}/calc.py'"
    calc = f"Get-Content -LiteralPath {calc_path}"
    edit = EDIT_POWERSHELL.format(path=calc_path)
    message = (f"Add a function sub(a, b) to calc.py that returns a - b. Do not commit yet. "
               f"Set the command working directory to `{workspace}` and use absolute paths "
               "under that directory for the calculator files.")
    prompt = scripted_onboarding._windows_edit_prompt(message, calc, contract, edit, tmp_path / "contract.md")
    assert len(prompt) <= scripted_onboarding.WINDOWS_CORE_APPROVAL_COLUMNS - 16
