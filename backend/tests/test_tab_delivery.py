"""A message reaches the tab its chat runs in: the tool's own hook, from a
process in a real tmux tab, then the server, then the text on that tab's
screen. Only the program is a stand-in: it draws the tool's composer
(test_draft_delivery) and runs the hooks the tool would."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import codexdelivery, drafteditor, mcp, msgdeliver, setup_commands, stall, termlib
from backend.server import create_app
from tests.conftest import need
from tests.test_draft_delivery import _TUI_HARNESS

pytestmark = pytest.mark.skipif(os.name == "nt", reason="no tmux on Windows")

HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
TOOLS = ["claude-code", "codex", "antigravity", "opencode"]
SENDER = "cc-99990000"

# The program's own thread runs each hook it is given, so the hook has the program and its tab above it.
_PROGRAM = r"""
import glob as _g, json as _j, os as _o, subprocess as _s, sys as _y, threading as _t, time as _w
def _hooks(folder):
    while True:
        for f in sorted(_g.glob(folder + "/*.json")):
            cmd, given = _j.load(open(f))
            r = _s.run(cmd, input=given, capture_output=True, text=True)
            with open(f + ".part", "w") as out:
                _j.dump([r.returncode, r.stdout, r.stderr], out)
            _o.replace(f, f + ".ran"); _o.replace(f + ".part", f + ".done")
        _w.sleep(0.02)
_t.Thread(target=_hooks, args=(_y.argv[3],), daemon=True).start()
""" + (_TUI_HARNESS.replace("prefix + ln", "prefix + wide(ln)").replace('┃  " + ln', '┃  " + wide(ln)')
       .replace("+ cur_c\n", "+ len(wide(lines[cur_r][:cur_c]))\n")
       .replace("def render():", 'def wide(text):\n    return text.replace("\\t", "    ")    # a tab is four cells, as Claude Code draws it\n\n\ndef render():'))

# OpenCode loads the plugin SP writes; what it calls of its host is stood in for.
_OPENCODE = r"""
import { execFileSync } from 'node:child_process'
import { pathToFileURL } from 'node:url'
const [plugin, directory, sessionID, text] = process.argv.slice(1)
const { SlightlyParallelCapture } = await import(pathToFileURL(plugin))
const shell = (strings, ...values) => ({ quiet: async () => {
  const words = []
  for (let i = 0; i < values.length - 1; i++) words.push(...strings[i].trim().split(/\s+/).filter(Boolean), ...[values[i]].flat())
  const [exe, ...args] = words
  const out = execFileSync(exe, args, { input: await values.at(-1).text(), encoding: 'utf8' })
  return { text: () => out }
} })
const said = [{ info: { role: 'assistant', id: 'm-' + Date.now() }, parts: [{ type: 'text', text: 'said' }] }]
const session = { messages: async () => said, children: async () => [] }
const hooks = await SlightlyParallelCapture({ client: { session }, directory, $: shell })
await hooks['chat.message']({ sessionID }, { message: { id: 'u-' + Date.now() }, parts: [{ type: 'text', text }] })
await hooks.event({ event: { type: 'session.idle', properties: { sessionID } } })
process.exit(0)
"""


class World:
    """One data folder, its server, its tmux, and programs in its tabs."""

    def __init__(self, base: Path, tool: str) -> None:
        self.base, self.root, self.work, self.tool = base, base / "data", base / "work", tool
        (self.root / "projects" / "alpha").mkdir(parents=True)
        self.work.mkdir()
        (base / "home").mkdir()
        (base / "program.py").write_text(_PROGRAM, encoding="utf-8")
        # The tool by its own name: SP starts it so when it wakes a tab.
        self.program = base / "bin" / {"claude-code": "claude", "antigravity": "agy"}.get(tool, tool)
        self.program.parent.mkdir()
        # A framework Python on macOS starts itself again and loses the name: its inner program does not.
        inner = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
        python = str(inner) if inner.is_file() else sys.executable
        words = " ".join(map(shlex.quote, (self.program.name, python, str(base / "program.py"), tool)))
        self.program.write_text(f'#!/usr/bin/env bash\nmkdir -p "{base}/$SP_TERMINAL"\n'
                                f'exec -a {words} "{base}/$SP_TERMINAL.log" "{base}/$SP_TERMINAL" "$@"\n', encoding="utf-8")
        self.program.chmod(0o755)
        (self.root / "integrations.csv").write_text(f"project,path\nalpha,{self.work}\n", encoding="utf-8")
        self.steps = 0
        self.why = ""               # why the server last did not type (reached)
        self.tabs: list[str] = []
        self.serve()

    def serve(self) -> None:
        self.client = TestClient(create_app(data_root=self.root, watch=False, run_monitor=False))
        self.client.__enter__()

    def close(self) -> None:
        self.client.__exit__(None, None, None)
        termlib.tmux(self.root, "kill-server")

    def tab(self) -> str:
        """A new tab with the program in it."""
        if not self.tabs:
            assert self.client.post("/api/settings", json={"values": {"terminal.enabled": True}}).status_code == 200
        got = self.client.post("/api/terminal/sessions", json={
            "kind": "shell", "project": "alpha", "label": f"tab {len(self.tabs)}", "command": f"exec {shlex.quote(str(self.program))}"})
        assert got.status_code == 201, got.text
        self.tabs.append(got.json()["session"]["id"])
        return self.tabs[-1]

    def _run(self, tab: str, cmd: list[str], given: str = "") -> None:
        self.steps += 1
        step = self.base / tab / f"{self.steps:03d}.json"
        step.parent.mkdir(exist_ok=True)
        step.with_suffix(".new").write_text(json.dumps([cmd, given]), encoding="utf-8")
        os.replace(step.with_suffix(".new"), step)
        done, end = Path(f"{step}.done"), time.monotonic() + 30
        while not done.exists():
            assert time.monotonic() < end, f"the hook did not run in {tab}: {termlib.capture(self.root, tab)['text']!r}"
            time.sleep(0.02)
        code, out, err = json.loads(done.read_text(encoding="utf-8"))
        assert code == 0 and "Traceback" not in err, (cmd, out, err)

    def restart(self) -> None:
        """SP stops and starts; the tabs run on in tmux."""
        self.client.__exit__(None, None, None)
        termlib._link_cache = termlib._link_recent_cache = (None, 0.0, {})
        termlib._link_meta_cache = (None, {})
        termlib._link_walks.clear()
        msgdeliver._backoff.clear()
        self.serve()

    def end(self, tab: str) -> None:
        """The program in the tab ends, and its shell with it."""
        os.kill(int(termlib.tmux_panes(self.root)[tab]["pid"]), signal.SIGKILL)

    def sleep_and_wake(self, tab: str, session: str) -> None:
        """The operator puts the tab to sleep and wakes it: SP resumes the
        chat's program. Claude Code then runs its SessionStart hook; the
        others run no hook until the next prompt."""
        self.client.app.state.store.rebuild()       # type: ignore[attr-defined]  # as the file watcher does
        assert self.client.post(f"/api/terminal/sessions/{tab}/sleep", json={}).status_code == 200
        got = self.client.post(f"/api/terminal/sessions/{tab}/wake", json={})
        assert got.status_code == 200, got.text
        self.started(tab, session)

    def started(self, tab: str, session: str) -> None:
        if self.tool == "claude-code":
            self._run(tab, [sys.executable, str(HOOKS / "claude-code-capture.py"), "--data-root", str(self.root), "--project", "alpha",
                            "--tool", self.tool], json.dumps({"hook_event_name": "SessionStart", "source": "resume",
                                                              "session_id": session, "cwd": str(self.work)}))

    def lose_and_restore(self, tab: str, session: str) -> None:
        """The machine restarts: tmux is gone, and SP opens its tabs again,
        each with the chat's program in place of a shell."""
        self.client.app.state.store.rebuild()       # type: ignore[attr-defined]
        termlib.tmux(self.root, "kill-server")
        got = self.client.post("/api/terminal/restore", json={"ids": [tab]})
        assert got.status_code == 200, got.text
        end = time.monotonic() + 10
        while not (self.base / tab).is_dir() or termlib.tmux_panes(self.root).get(tab) is None:
            assert time.monotonic() < end, got.text
            time.sleep(0.05)
        self.started(tab, session)

    def turn(self, tab: str, session: str) -> None:
        """The operator asks in the tab and the program answers: its prompt and its stop hook."""
        where = ["--data-root", str(self.root), "--project", "alpha"]
        if self.tool == "opencode":
            node = shutil.which("node")
            if not node:
                need("node")
            plugin = self.base / "plugin.mjs"
            plugin.write_text(setup_commands.compose_opencode_plugin("alpha", self.root), encoding="utf-8")
            self._run(tab, [str(node), "--input-type=module", "-e", _OPENCODE, str(plugin), str(self.work), session, "hello"])
        elif self.tool == "antigravity":
            log = self.base / "home/.gemini/antigravity-cli/brain" / session / ".system_generated/logs/transcript_full.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.touch()
            for name in ("PreInvocation", "Stop"):
                self._run(tab, [sys.executable, str(HOOKS / "antigravity_capture.py"), *where], json.dumps({
                    "hookEventName": name, "conversationId": session, "cwd": str(self.work), "workspacePaths": [str(self.work)],
                    "invocationNum": 0, "lastUserInput": "hello", "transcriptPath": str(log)}))
        else:
            for name in ("UserPromptSubmit", "Stop"):
                self._run(tab, [sys.executable, str(HOOKS / "claude-code-capture.py"), *where, "--tool", self.tool], json.dumps({
                    "hook_event_name": name, "session_id": session, "cwd": str(self.work), "prompt": "hello",
                    "transcript_path": "", "last_assistant_message": "said"}))

    def late(self, tab: str, session: str) -> None:
        """The same turn while tmux gives no answer, as on a busy machine."""
        server = int(termlib.tmux(self.root, "display-message", "-p", "#{pid}").stdout)
        os.kill(server, signal.SIGSTOP)
        try:
            self.turn(tab, session)
        finally:
            os.kill(server, signal.SIGCONT)

    def agent(self, session: str) -> str:
        for meta in (self.root / "projects/alpha/chats").glob("*/meta.json"):
            got = json.loads(meta.read_text(encoding="utf-8"))
            if got.get("session_ref") == session:
                return got["agent_id"]
        raise AssertionError(f"no chat of {session}")

    def typed(self, message: str) -> list[str]:
        """The tabs whose program got this message on its input line."""
        return [tab for tab in self.tabs if (log := self.base / f"{tab}.log").exists() and message in log.read_text(encoding="utf-8")]

    def send(self, session: str) -> str:
        got = self.client.post("/api/messages", headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
                               json={"to": self.agent(session), "text": "look at the lock", "agent_id": SENDER})
        assert got.status_code == 201, got.text
        return got.json()["message"]["id"]

    def reached(self, session: str, wait: float = 30.0) -> list[str]:
        """Where a message to this chat is typed, as the server's own rounds
        deliver it: a round leaves a chat alone for ten seconds after a few refusals."""
        message, end = self.send(session), time.monotonic() + wait
        while not self.typed(message) and time.monotonic() < end:
            msgdeliver.retry_waiting(self.root)
            time.sleep(0.1)
        if not (where := self.typed(message)):
            self.why = msgdeliver.try_delivery(self.root, message)[1]
        return where


@pytest.fixture(params=TOOLS)
def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    if termlib.tmux_path() is None:
        need("tmux")
    # tmux's socket path must stay short.
    with tempfile.TemporaryDirectory(prefix="sp-tab-", dir="/tmp") as folder:
        base = Path(folder).resolve()
        for key in [k for k in os.environ if k.startswith(("SP_", "TMUX", "CLAUDE", "CODEX"))]:
            monkeypatch.delenv(key)
        monkeypatch.setenv("TMUX_TMPDIR", folder)
        monkeypatch.setenv("HOME", str(base / "home"))
        monkeypatch.setenv("SHELL", "/bin/sh")
        monkeypatch.setenv("PATH", f"{base / 'bin'}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(setup_commands, "_plugin_python", lambda: [sys.executable])

        def no_socket(*_a: Any, **_k: Any) -> Any:
            raise codexdelivery.SocketUnavailable

        monkeypatch.setattr(codexdelivery, "try_delivery", no_socket)     # Codex without its shared process: its tab
        stall.forget()
        made = World(base, request.param)
        try:
            yield made
        finally:
            made.close()
            stall.forget()


def _session(world: World) -> str:
    return "ses_" + uuid.uuid4().hex[:16] if world.tool == "opencode" else str(uuid.uuid4())


def test_a_program_started_in_a_tab(world: World) -> None:
    world.tab()
    tab, session = world.tab(), _session(world)
    world.turn(tab, session)
    assert world.reached(session) == [tab], world.why


def test_a_new_conversation_in_the_running_program(world: World) -> None:
    tab, first, second = world.tab(), _session(world), _session(world)
    world.turn(tab, first)
    world.turn(tab, second)
    assert world.reached(second) == [tab], world.why


def test_a_chat_resumed_in_another_tab(world: World) -> None:
    old, session = world.tab(), _session(world)
    world.turn(old, session)
    world.end(old)
    new = world.tab()
    world.turn(new, session)
    assert world.reached(session) == [new], world.why


def test_the_conversation_left_behind_waits(world: World) -> None:
    """Its program shows another one now: its message is not typed to that one."""
    tab, first, second = world.tab(), _session(world), _session(world)
    world.turn(tab, first)
    world.turn(tab, second)
    assert world.reached(first, wait=5) == []
    assert world.reached(second) == [tab], world.why
    world.turn(tab, first)                      # and back to it
    assert world.reached(first) == [tab], world.why


def test_a_tab_that_outlived_a_restart_of_sp(world: World) -> None:
    tab, session = world.tab(), _session(world)
    world.turn(tab, session)
    world.restart()
    assert world.reached(session) == [tab], world.why


def test_a_tab_that_slept_and_woke(world: World) -> None:
    tab, session = world.tab(), _session(world)
    world.turn(tab, session)
    world.sleep_and_wake(tab, session)
    assert world.reached(session) == [tab], world.why


def test_a_tab_restored_after_the_machine_restarted(world: World) -> None:
    tab, session = world.tab(), _session(world)
    world.turn(tab, session)
    world.lose_and_restore(tab, session)
    assert world.reached(session) == [tab], world.why


def test_a_program_started_to_fork_a_chat_is_not_that_chat(world: World) -> None:
    from backend import tablink

    ref = _session(world)
    words = {"claude-code": ["claude", "-r", ref], "codex": ["codex", "--no-daemon", "resume", ref],
             "opencode": ["opencode", "--session", ref], "antigravity": ["agy", "--conversation", ref]}[world.tool]
    name = tablink.hookshared.agent_id_of(world.tool, ref)

    def why(argv: list[str], agent: str = name, crumbs: list[dict[str, Any]] | None = None) -> str:
        return tablink.occupant_from_breadcrumbs(crumbs or [], agent, 4242, started=lambda _pid: 100.0, args_cache={4242: argv})

    # The start is known to about a second: this chat's last hook, from the tab
    # it slept in, may look a little newer. One well after it is newer.
    old = {"agent_id": name, "pids": [5, 9, 7], "at": 100.9}
    assert why(words, crumbs=[old]) == "" and why(words, crumbs=[{**old, "at": 103.0}])
    newer = {"agent_id": "cc-0000000f", "pids": [5, 4242, 7], "at": 200.0}
    assert why(words, crumbs=[old, {**newer, "at": 99.5}])
    assert why(words) == ""
    assert why([*words, "--fork-session"]) and why([words[0], "fork", *words[1:]])
    assert why(words, "cc-0000000e") and why(["vim", *words[1:]]) and why(words[:1])
    assert why(words, crumbs=[newer]) and why(words, crumbs=[{**newer, "at": 50.0}]) == ""


@pytest.mark.parametrize("typed,name", [("/usr/bin/node", "node"), ("-bash", "bash"), ("C:\\Windows\\bash.exe", "bash"),
                                        ("/x/codex.js", "codex"), ("agy", "agy"), ("claude.cmd", "claude")])
def test_a_program_by_its_bare_name(typed: str, name: str) -> None:
    assert termlib.program_stem(typed) == name


@pytest.mark.parametrize("tool", TOOLS)
def test_the_command_that_resumes_a_chat_is_read_back(tool: str) -> None:
    ref = "11112222-0000-4000-8000-000000000001"
    assert termlib.resumed_sessions(termlib.resume_command(tool, ref).split()) == [(tool, ref)]


def test_a_woken_tab_that_went_on_to_another_conversation(world: World) -> None:
    tab, first, second = world.tab(), _session(world), _session(world)
    world.turn(tab, first)
    world.sleep_and_wake(tab, first)
    world.turn(tab, second)
    assert world.reached(first, wait=5) == []
    assert world.reached(second) == [tab], world.why


def _forget_tab(world: World, session: str) -> Path:
    """What a hook that could not see its tab left behind."""
    path = world.root / "projects/alpha/chats" / world.agent(session) / "meta.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "terminal": ""}), encoding="utf-8")
    return path


def test_a_chat_whose_tab_was_forgotten_is_found_in_the_tab_sp_keeps_for_it(world: World) -> None:
    world.tab()
    tab, session = world.tab(), _session(world)
    world.turn(tab, session)
    world.sleep_and_wake(tab, session)
    meta = _forget_tab(world, session)
    assert world.reached(session) == [tab], world.why
    world.turn(tab, session)                    # the message ran the chat's hook
    assert json.loads(meta.read_text(encoding="utf-8"))["terminal"] == tab


def test_a_forgotten_tab_with_another_conversation_in_it_is_not_typed_into(world: World) -> None:
    tab, first, second = world.tab(), _session(world), _session(world)
    world.turn(tab, first)
    world.sleep_and_wake(tab, first)
    world.turn(tab, second)
    _forget_tab(world, first)
    assert world.reached(first, wait=5) == []


def test_two_tabs_kept_for_one_chat_name_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"id": sid, "backend": "tmux", "agent_id": "cc-0000000a"} for sid in ("t0000000a", "t0000000b")]
    panes = {row["id"]: {"dead": False, "pid": "10"} for row in rows}
    monkeypatch.setattr(termlib, "rows", lambda _root: rows)
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: panes)
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_a: "")
    chat = {"agent_id": "cc-0000000a", "tool": "claude-code", "terminal": ""}

    assert msgdeliver._tab_of(tmp_path, "cc-0000000a", chat) == ""
    panes["t0000000b"]["dead"] = True
    assert msgdeliver._tab_of(tmp_path, "cc-0000000a", chat) == "t0000000a"
    assert msgdeliver._tab_of(tmp_path, "cc-0000000a", {**chat, "terminal": "t0000000c"}) == "t0000000c"
    assert msgdeliver._tab_of(tmp_path, "cc-0000000a", {**chat, "helper": True}) == ""
    assert msgdeliver._tab_of(tmp_path, "cc-0000000f", chat) == ""
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_a: "another program")
    assert msgdeliver._tab_of(tmp_path, "cc-0000000a", chat) == ""


def test_a_late_tmux_does_not_take_the_tab_from_a_waiting_chat(world: World) -> None:
    tab, session = world.tab(), _session(world)
    world.turn(tab, session)
    world.late(tab, session)
    assert world.reached(session) == [tab], world.why


def test_a_chat_that_begins_while_tmux_is_late_has_its_tab(world: World) -> None:
    world.tab()
    tab, session = world.tab(), _session(world)
    world.late(tab, session)
    assert world.reached(session) == [tab], world.why


SIMPLE = {"a space": " ", "two spaces": "  ", "a letter": "x", "a short word": "abc", "a word and a space": "abc ",
          "a word and spaces": "abc   ", "a phrase": "and then", "Cyrillic": "да, но"}


def _draft(world: World, text: str, *keys: str) -> tuple[str, str]:
    """A tab whose chat waits, with this draft on its input line."""
    from backend import app_settings

    app_settings.save(world.root, {"agent.draft_idle_seconds": 1, "agent.draft_force_delivery": False})
    tab, session = world.tab(), _session(world)
    world.turn(tab, session)
    pane = termlib.PREFIX + tab
    assert termlib.tmux(world.root, "load-buffer", "-b", "typed", "-", input=text).returncode == 0
    assert termlib.tmux(world.root, "paste-buffer", "-p", "-d", "-b", "typed", "-t", pane).returncode == 0
    for key in keys:
        assert termlib.tmux(world.root, "send-keys", "-t", pane, key).returncode == 0
    time.sleep(0.3)
    return tab, session


def _sent(world: World, tab: str, *keys: str) -> list[str]:
    """What the program got: the message, and what the line held when the operator went on and pressed Enter."""
    from backend import draftdelivery

    end = time.monotonic() + 10
    while draftdelivery.saved(world.root, tab) and time.monotonic() < end:
        msgdeliver.retry_waiting(world.root)
        time.sleep(0.1)
    log = world.base / f"{tab}.log"
    before = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
    for key in (*keys, "Enter"):
        assert termlib.tmux(world.root, "send-keys", "-t", termlib.PREFIX + tab, key).returncode == 0
    while time.monotonic() < end + 5:
        typed = [json.loads(line)["submitted"] for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        if len(typed) > before:
            return typed
        time.sleep(0.05)
    raise AssertionError("the line was not submitted")


@pytest.mark.parametrize("draft", SIMPLE)
def test_a_simple_draft_steps_aside_for_a_message_and_comes_back(world: World, draft: str) -> None:
    """A key hit by chance must not hold a message. Spaces at the end may be lost: the screen does not show them."""
    text = SIMPLE[draft]
    tab, session = _draft(world, text)
    assert world.reached(session, wait=20) == [tab], world.why
    came_back = _sent(world, tab)[1:]
    if world.tool == "claude-code":
        # It puts the line away itself, whole; spaces alone are an empty line to it.
        assert came_back in ([text], [text.strip()])
    else:
        assert came_back == [text.rstrip()]


@pytest.mark.parametrize("text,left", [("abc", 1), ("abc", 3), ("abc  ", 4), ("да, но", 2), ("a\tb", 1)])
def test_a_line_is_read_whole_wherever_the_cursor_is(world: World, text: str, left: int) -> None:
    """It comes back with the cursor at its end; a tab is seen as spaces, and comes back as them."""
    tab, session = _draft(world, text, *["Left"] * left)
    assert world.reached(session, wait=20) == [tab], world.why
    seen = text if world.tool == "claude-code" else text.replace("\t", "    ").rstrip()
    assert _sent(world, tab, "!")[1:] == [seen + "!"]


@pytest.mark.parametrize("text,up", [("abc\n", 1), ("abc\n  ", 1), ("\nabc", 0), (" \n ", 0), (" \n ", 1), ("abc\n\n", 2),
                                     (" \t\n", 1), ("\nabc\n", 1), ("  \nabc\n  ", 1)])
def test_a_line_that_shows_nothing_above_or_below_is_still_a_line(world: World, text: str, up: int) -> None:
    """The field is higher than one row: the draft must not lose the other line, nor get the message typed into it."""
    if world.tool == "claude-code":
        return          # it puts the draft away itself, all lines of it
    # Up from an empty line comes to the start of the one above: blanks look empty there.
    tab, session = _draft(world, text, *["Up"] * up, *["C-e"] * (not text.strip()))
    assert world.reached(session, wait=5) == []
    assert _sent(world, tab) == [text]


@pytest.mark.parametrize("first", ["first line", "   ", ""])
def test_a_rule_inside_a_draft_does_not_end_the_field(world: World, first: str) -> None:
    if world.tool == "claude-code":
        return          # it puts the draft away itself, all lines of it
    text = f"{first}\n" + "─" * 30 + "\nthird line"
    tab, session = _draft(world, text, "Up", "Up", "C-e")
    assert world.reached(session, wait=5) == []
    assert _sent(world, tab) == [text]


def test_a_line_misread_as_the_whole_draft_is_still_in_the_copy(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever makes one line look like the whole field: it is cleared, more is there, and
    delivery stops. No message goes in, and the copy keeps the line."""
    from backend import draftdelivery

    if world.tool == "claude-code":
        return
    tab, session = _draft(world, "first line\nsecond line", "Up", "C-e")
    monkeypatch.setattr(msgdeliver, "_screen_draft", lambda *_a: ("first line", True))
    assert world.reached(session, wait=5) == []
    pressed: list[str] = []
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *a, **_k: pressed.append(a[3]))
    for _ in range(3):          # each try after the field stood still long enough, with no pause left over
        msgdeliver.clear_backoff(world.root, world.agent(session))
        time.sleep(1.1)
        msgdeliver.retry_waiting(world.root)
    assert pressed == []
    assert (draftdelivery.saved(world.root, tab) or {})["text"] == "first line"
    assert [r["id"] for r in draftdelivery.recoveries(world.root)] == [tab]


def test_a_copy_left_from_an_earlier_delivery_makes_room_for_the_new_draft(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """One copy a tab: an old one that SP no longer brings back moves among the
    saved drafts first. If it cannot, no key clears what is typed now."""
    from backend import draftdelivery

    tab, session = _draft(world, "a new draft")
    old = draftdelivery.Candidate("cc-0ld00001", "codex", ("%9", "$9", "9", "codex", ""), 0, "an old draft", 0)
    draftdelivery.save(world.root, tab, old, dict(zip(draftdelivery._PANE_FIELDS, old.pane)))
    draftdelivery.keep_for_automatic_restore(world.root, tab, old)
    draftdelivery.manual(world.root, tab)
    pressed: list[str] = []
    act = msgdeliver._guarded_pane_action
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *a, **k: pressed.append(a[3]) or act(*a, **k))

    def full(*_a: Any, **_k: Any) -> None:
        raise OSError("no space left")

    with monkeypatch.context() as broken:
        broken.setattr(draftdelivery, "replace_file", full)
        assert world.reached(session, wait=5) == []
        # Nor the key that opens an external editor, which comes before the draft is read.
        msgdeliver.clear_backoff(world.root, world.agent(session))
        broken.setattr(msgdeliver, "_screen_draft", lambda *_a: None)      # as with a draft of many lines
        broken.setattr(msgdeliver, "_draft_connection", lambda *_a: (world.base, "token"))
        broken.setattr(drafteditor, "transfer", lambda *_a, **_k: pressed.append("editor"))
        assert world.reached(session, wait=5) == []
    assert pressed == []
    assert (draftdelivery.saved(world.root, tab) or {})["text"] == "an old draft"

    # Nobody dismissed the old copy: the messages go in, the new draft is back after them, the old one is listed in full.
    assert world.reached(session, wait=20) == [tab], world.why
    assert _sent(world, tab)[-1] == "a new draft"
    [kept] = draftdelivery.recoveries(world.root)
    assert kept["terminal_id"] == tab and kept["lossy"] is False
    assert (draftdelivery.read_recovery(world.root, kept["id"]) or {})["text"] == "an old draft"


def _force_at_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The time for a delivery over the draft has come at the first round."""
    from backend import app_settings

    app_settings.save(world.root, {"agent.draft_force_delivery": True})
    monkeypatch.setattr(msgdeliver, "_SECONDS_PER_MINUTE", 0)


def test_rows_of_spaces_wait_and_no_key_clears_them(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tool's frame is all there is to read there, and it is no draft."""
    if world.tool == "claude-code":
        return          # spaces are an empty field to it
    tab, session = _draft(world, " \n ")
    pressed: list[str] = []
    act = msgdeliver._guarded_pane_action
    monkeypatch.setattr(msgdeliver, "_guarded_pane_action", lambda *a, **k: pressed.append(a[3]) or act(*a, **k))
    assert world.reached(session, wait=5) == [] and pressed == []
    assert _sent(world, tab) == [" \n "]


@pytest.mark.parametrize("text", ["first line\nsecond line\n" + "─" * 30 + "\nfourth line", "\nsecond line\n", " \n "])
def test_a_forced_delivery_keeps_the_text_and_pastes_nothing_back(world: World, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    from backend import draftdelivery

    if world.tool == "claude-code":
        return
    tab, session = _draft(world, text, *["Up"] * (2 if "first" in text else 0))
    _force_at_once(world, monkeypatch)
    assert world.reached(session, wait=20) == [tab], world.why
    kept = [draftdelivery.read_recovery(world.root, one["id"]) or {} for one in draftdelivery.recoveries(world.root)]
    # Rows that show nothing at the end are not seen; OpenCode shows none at the top either.
    seen = text.rstrip().lstrip("\n" if world.tool == "opencode" else "")
    assert [one.get("text") for one in kept] == ([seen] if seen else [])
    assert draftdelivery.saved(world.root, tab) is None and draftdelivery.awaiting_automatic_restore(world.root) == []
    assert _sent(world, tab, "!")[1:] == ["!"]          # the field is empty: no copy, no frame of the tool in it
