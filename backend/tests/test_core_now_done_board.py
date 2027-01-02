"""The operator types #now, #now-todo or #done in an agent's chat: does the board show it?

The whole chain, with nothing called by hand and no agent CLI: the hook line
Setup writes, run by the shell the tool uses → the chat on disk → a real
server with its watcher → the agent's side through the real MCP server
process → ``GET /api/tasks``, the list the board page reads.

Red here means that what the operator typed did not reach the board: no card,
two cards, the wrong column, or a task that ``#done`` left open.

- Claude Code and Codex: the hook line of ``setup_commands.hook_command``,
  given the prompt and Stop events on stdin.
- OpenCode: the plugin Setup composes, run by Node; only its host (the shell
  template and the session's messages) is stood in for.

The hooks get an environment written out whole in ``Chat``, the time zone of
this run with it: with another one than the server's their local times would
not compare. The clock of every process is the machine's, also when the run's
own is moved (SP_TEST_CLOCK); no test compares the two. The server and
the MCP process inherit this run's environment, which conftest.py has cleared
of every SP and agent variable, with this test's data folder, port and server
address set on top. So nothing here reaches the data or the server of the
machine it runs on.

The tests run the product with everything on, so one lost watcher event can
be healed as it is there: each hook names the chat it wrote to the server, a
``#done`` hook asks for the outcome, and the server walks its whole folder
now and then. One test alone guards the watcher, on a server of its own
where none of that can bring a turn.

Every wait is for an event (the card, the recorded answer); WAIT_S only
bounds a hang. A red wait names the time of each step and the end of the
server's log; a test slower than SLOW_S says the same in a warning.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import psutil
import pytest

from backend import setup_commands
from backend.hookshared import _stop_git_process
from backend.sessions import parse_turns
from tests.conftest import free_port, need
from tests.test_agent_message_hook import OPENCODE_SHELL
from tests.test_backup_under_load import Server
from tests.test_hook_concurrency import _get, _turns_of
from tests.test_hook_lines_in_shells import _env, _shells
from tests.test_mcp import OWN_GROUP, Lines, Stdio, _text
from tests.test_queued_messages import HUMAN, _reply, _user, _utc

TOOLS = ("claude-code", "codex", "opencode")
#: How long an event may take before the run counts as hung. No test asserts a duration.
WAIT_S = 60
#: The product's server without its full walk, which finds what the watcher lost. The walk's 120 s are longer than
#: WAIT_S today; were they ever shorter, a lost event would turn green. Without that name there is no start: red.
WATCHER_ONLY = ("-c", "import runpy; from backend.db import ViewStore; assert ViewStore.FULL_WALK_EVERY_S; "
                      "ViewStore.FULL_WALK_EVERY_S = float('inf'); "
                      "runpy.run_module('backend.server', run_name='__main__')")
#: The name the operator gave the chat in Claude Code (/rename): kept in the session file, sent in no event.
CHAT_TITLE = "The pear trees"
#: A green test slower than this names its steps in a warning.
SLOW_S = 30

# OpenCode's side: one process and one plugin for the whole session, as the
# tool keeps them. Each line on stdin is an event; the messages grow with it.
_OPENCODE_HOST = OPENCODE_SHELL + r"""
import { createInterface } from 'node:readline'
import { pathToFileURL } from 'node:url'
const [plugin, directory, sessionID] = process.argv.slice(1)
const { SlightlyParallelCapture } = await import(pathToFileURL(plugin))
const messages = []
const session = { get: async () => ({ data: {} }), children: async () => ({ data: [] }),
                  messages: async () => ({ data: messages }) }
const hooks = await SlightlyParallelCapture({ client: { session }, directory, $: shell })
for await (const line of createInterface({ input: process.stdin })) {
  const { kind, text } = JSON.parse(line)
  const n = messages.length + 1
  const created = Date.now()
  const parts = [{ id: `prt_${n}`, type: 'text', text }]
  if (kind === 'prompt') {
    // The person's message, before it is sent: the plugin adds its notice as a part of it.
    const message = { id: `msg_${n}`, sessionID, role: 'user', time: { created } }
    await hooks['chat.message']({ sessionID }, { message, parts })
    messages.push({ info: message, parts })
  } else {
    messages.push({ info: { id: `msg_${n}`, sessionID, role: 'assistant', time: { created, completed: created } }, parts })
    await hooks.event({ event: { type: 'session.idle', properties: { sessionID } } })
  }
  process.stdout.write(JSON.stringify({ notice: parts.slice(1).map((p) => p.text).join('\n') }) + '\n')
}
process.exit(0)
"""


def _run(args: list[str], stdin: str, *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """A hook run to its end. One that hangs is stopped with everything its shell started."""
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=cwd, env=env, text=True, encoding="utf-8", errors="replace", **OWN_GROUP)
    try:
        out, err = proc.communicate(stdin, timeout=WAIT_S)
    except subprocess.TimeoutExpired:
        _stop_git_process(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = "", "(its pipes are still held)"
        pytest.fail(f"the hook did not end in {WAIT_S} s\nstdout: {out}\nstderr: {err}")
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


class Chat:
    """One chat of the operator's with one agent, as the tool runs it."""

    def __init__(self, server: Server, root: Path, tmp: Path, tool: str, project: str, *, silent: bool = False) -> None:
        """``silent``: the hooks tell the server nothing, no «chat changed» signal and no question at #done."""
        self.server, self.root, self.tool, self.project = server, root, tool, project
        self.work = tmp / "work"
        self.work.mkdir()
        self.session = "ses_" + uuid4().hex if tool == "opencode" else str(uuid4())
        self.steps: list[tuple[str, float]] = []
        self.in_step = False
        # The session file the tool writes beside the chat; its hook is given the path.
        self.transcript = tmp / (f"rollout-{self.session}.jsonl" if tool == "codex" else f"{self.session}.jsonl")
        if tool == "codex":
            self._log({"timestamp": _utc(self._now()), "type": "session_meta",
                       "payload": {"id": self.session, "cwd": str(self.work), "source": "cli"}})
        elif tool == "claude-code":
            self._log({"type": "custom-title", "customTitle": CHAT_TITLE, "sessionId": self.session})
        # Written out whole. A hook asks the server on SP_PORT, and without it the one on
        # 8123, the operator's own: every hook here is given this test's port.
        self.env = {**_env(tmp), "SP_PORT": str(server.port), "SP_SANDBOX": "1", "SP_LOG_DIR": str(tmp / "logs"),
                    "SP_FSYNC": "0"}
        # The zone is the tool's, and so the server's: both write local times without one, and compare them.
        self.env.update({name: os.environ[name] for name in ("TZ", "TZDIR") if name in os.environ})
        if silent:
            self.env.update(SP_CHAT_SIGNAL="0", SP_PORT=str(free_port()))       # and nobody listens there
        self.mcp: Stdio | None = None
        self.opencode: Lines | None = None
        #: The cards of every board before this chat said anything.
        self.before = {c["id"] for c in _get(server, "/api/tasks")["tasks"]}
        if tool == "opencode":
            node = shutil.which("node")
            if not node:
                need("node")
            # OpenCode is started from the operator's own shell, with its whole PATH.
            self.env["PATH"] = os.environ["PATH"]
            plugin = tmp / "slightly-parallel.mjs"
            plugin.write_text(setup_commands.compose_opencode_plugin(project, root), encoding="utf-8")
        if os.name != "nt" and not shutil.which("python3", path=self.env["PATH"]):
            need(f"python3 on {self.env['PATH']} (the hook line's interpreter)")
        if tool == "opencode":
            self.opencode = Lines([node, "--input-type=module", "-e", _OPENCODE_HOST, str(plugin), str(self.work),
                                   self.session], cwd=self.work, env=self.env, hang_s=WAIT_S)
        else:
            shell, argv = _shells(tool)[0]
            if not argv:
                need(f"{shell} for the {tool} hook line")
            self.hook = [*argv, setup_commands.hook_command(project, root, tool)]

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        """One step of the chain, timed; a failure inside it says where the time went."""
        if self.in_step:                      # a read inside a wait is the wait's time
            yield
            return
        started, self.in_step = time.monotonic(), True
        try:
            yield
        except BaseException as failed:
            self.steps.append((f"{name} (failed)", time.monotonic() - started))
            log = (self.root.parent / "server.log").read_text(encoding="utf-8", errors="replace")
            failed.add_note(f"{self.times()}\nserver.log ends:\n{log[-3000:]}")
            raise
        finally:
            self.in_step = False
        self.steps.append((name, time.monotonic() - started))

    def times(self) -> str:
        return "steps: " + ", ".join(f"{name} {took:.1f} s" for name, took in self.steps)

    # The operator and the tool ------------------------------------------------

    def _now(self) -> float:
        """The machine's clock, as the hooks and the server read it: the run's own may be moved (SP_TEST_CLOCK)."""
        self.transcript.touch()
        return self.transcript.stat().st_mtime

    def _log(self, record: dict[str, Any]) -> None:
        with open(self.transcript, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    def _said(self, kind: str, text: str) -> None:
        """The record the tool writes into its session file before the event."""
        now = self._now()
        if self.tool == "claude-code":
            self._log(_user(text, now, sessionId=self.session, **HUMAN) if kind == "prompt"
                      else {**_reply(text, now), "sessionId": self.session})
        elif self.tool == "codex":
            role, part = ("user", "input_text") if kind == "prompt" else ("assistant", "output_text")
            self._log({"timestamp": _utc(now), "type": "response_item", "payload": {
                "type": "message", "role": role, "content": [{"type": part, "text": text}]}})

    def _failures(self) -> list[str]:
        """What the hooks of this server's chats wrote down as failed. A hook's exit code is always 0."""
        path = self.root / ".capture" / "errors.jsonl"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def _event(self, kind: str, text: str) -> str:
        """One event, as the tool sends it to its hook; what the hook wrote for the tool (its stdout)."""
        self._said(kind, text)
        failures = len(self._failures())
        with self.step(f"{kind} hook"):
            if self.opencode:
                out = json.loads(self.opencode.exchange(json.dumps({"kind": kind, "text": text}), kind))["notice"]
                err = ""
            else:
                event = ({"hook_event_name": "UserPromptSubmit", "prompt": text} if kind == "prompt" else
                         {"hook_event_name": "Stop", "last_assistant_message": text, "stop_hook_active": False})
                done = _run(self.hook, json.dumps({"session_id": self.session, "cwd": str(self.work),
                                                   "transcript_path": str(self.transcript), **event}),
                            cwd=self.work, env=self.env)
                out, err = done.stdout, done.stderr
            failed = self._failures()[failures:]
            # Every message with a tag in it, #mute too, gets a notice.
            silent = kind == "prompt" and "#" in text and not out.strip()
            assert not failed and not silent, (
                f"the {kind} hook {'failed' if failed else 'said nothing'}\nstdout: {out}\nstderr: {err}\n"
                f"errors.jsonl: {failed}")
        return out

    def types(self, message: str) -> str:
        """The operator sends a message; the notice the agent reads with it."""
        out = self._event("prompt", message)
        if self.tool != "codex" or not out.strip():
            return out
        # Codex reads one JSON object and drops anything else without a word.
        said = json.loads(out).get("hookSpecificOutput") or {"hookEventName": "UserPromptSubmit", "additionalContext": ""}
        assert said["hookEventName"] == "UserPromptSubmit", out
        return said["additionalContext"]

    def answers(self, reply: str) -> None:
        """The agent's turn ends with ``reply``, and the watcher has brought it to the server."""
        self._event("stop", reply)
        self.until("the server reads the answer", lambda: reply in self.on_the_server("agent"))

    def until(self, what: str, read: Callable[[], Any]) -> None:
        """Wait until ``read`` answers something."""
        with self.step(what):
            deadline = time.monotonic() + WAIT_S
            while not read():
                assert time.monotonic() < deadline, f"{WAIT_S} s and still not: {what}"
                time.sleep(0.05)

    def on_the_server(self, who: str) -> list[str]:
        """The messages of ``who`` (user or agent) in this chat, as the chat page gets them."""
        return [str(t.get(who) or "").strip() for a in self._agents() for t in _turns_of(self.server, self.project, a)]

    def _agents(self) -> list[str]:
        return [p.parent.name for p in (self.root / "projects" / self.project / "chats").glob("*/chat.md")]

    # The agent ------------------------------------------------------------------

    def calls(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The agent calls an MCP tool: the server process its tool started, over stdio."""
        params: dict[str, Any] = {"name": name, "arguments": arguments}
        client = self.tool
        if self.tool == "codex":
            client, params["_meta"] = "codex-mcp-client", {"threadId": self.session}
        if self.mcp is None:
            with self.step("MCP start"):
                self.mcp = Stdio(self.server.url, self.work, hang_s=WAIT_S)
                self.mcp.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": client, "version": "0"}})
        with self.step(f"MCP {name}"):
            reply = self.mcp.request("tools/call", params)
        assert reply["result"]["isError"] is False, _text(reply)
        return json.loads(_text(reply))

    def linked_to_its_session(self) -> None:
        """Every turn names its session, and Claude Code's chat has the name only its session file holds."""
        (agent,) = self._agents()
        folder = self.root / "projects" / self.project / "chats" / agent
        turns = parse_turns(folder / "chat.md")
        assert turns and {t.session_ref for t in turns} == {self.session}
        if self.tool == "claude-code":
            assert json.loads((folder / "meta.json").read_text(encoding="utf-8")).get("chat_title") == CHAT_TITLE

    def writes_card(self, title: str, status: str) -> str:
        """The agent titles the operator's message as the hook's notice says: title, tags and status, no description; the card's id."""
        made = self.calls("write_entry", {"lens": "task", "fields": {"title": title, "status": status, "tags": "ag_idea"}})
        return made["metadata"]["id"]

    # The board --------------------------------------------------------------------

    def board(self, project: str = "") -> list[dict[str, Any]]:
        """Every card of the project (this chat's), in any column, as the page gets them."""
        with self.step("board"):
            return _get(self.server, f"/api/tasks?project={project or self.project}")["tasks"]

    def columns(self, project: str = "") -> dict[str, str]:
        return {c["id"]: c["status"] for c in self.board(project)}

    def everywhere(self) -> dict[str, str]:
        """Every card made since this chat began, on any board and under any name: a stray one counts too."""
        with self.step("all boards"):
            cards = _get(self.server, "/api/tasks")["tasks"]
        return {c["id"]: c["status"] for c in cards if c["id"] not in self.before}

    def message_on(self, card: str) -> str:
        return _get(self.server, f"/api/tasks/{card}")["description"]

    def one_card(self, status: str, message: str) -> dict[str, Any]:
        """One card was made, and it is on the chat's board: in this column, with the operator's message as its text."""
        cards = self.board()
        assert [c["status"] for c in cards] == [status], cards
        assert self.everywhere() == {cards[0]["id"]: status}
        assert self.message_on(cards[0]["id"]) == message
        return cards[0]


@contextmanager
def _serving(tmp: Path, *program: str) -> Iterator[tuple[Server, Path]]:
    """A server on a new data folder; the product's own start line unless ``program`` is another."""
    started = time.monotonic()
    root = tmp / "data"
    (root / "projects").mkdir(parents=True)
    server = Server(root, tmp, program) if program else Server(root, tmp)
    try:
        if (took := time.monotonic() - started) > SLOW_S:
            warnings.warn(f"slow: server start {took:.1f} s", stacklevel=1)
        yield server, root
    finally:
        server.stop()


@contextmanager
def _chatting(server: Server, root: Path, tmp: Path, tool: str, name: str, *, silent: bool = False) -> Iterator[Chat]:
    """A chat in a project of its own: the server may be shared, a board is not."""
    project = f"orchard-{uuid4().hex[:8]}"
    (root / "projects" / project).mkdir()
    made = Chat(server, root, tmp, tool, project, silent=silent)
    try:
        yield made
    finally:
        try:
            if made.mcp:
                with made.step("MCP close"):
                    made.mcp.close()
        finally:
            if made.opencode:
                made.opencode.close()
    if sum(took for _name, took in made.steps) > SLOW_S:
        warnings.warn(f"slow: {name}: {made.times()}", stacklevel=1)


@pytest.fixture(scope="module")
def running(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Server, Path]]:
    with _serving(tmp_path_factory.mktemp("server")) as served:
        yield served


@pytest.fixture()
def chat(running: tuple[Server, Path], tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Chat]:
    with _chatting(*running, tmp_path, getattr(request, "param", "claude-code"), request.node.name) as made:
        yield made


@pytest.fixture()
def watched(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Chat]:
    """A chat only the watcher can tell the server of."""
    with (_serving(tmp_path_factory.mktemp("watched"), *WATCHER_ONLY) as served,
          _chatting(*served, tmp_path, "claude-code", request.node.name, silent=True) as made):
        yield made


every_tool = pytest.mark.parametrize("chat", TOOLS, indirect=True)


@every_tool
def test_now_the_agent_titles_at_once_is_one_card_in_doing(chat: Chat) -> None:
    message = "#now water the young pear trees before noon"
    notice = chat.types(message)
    # The agent titles the card because the hook tells it to: the notice's #now line names the tool and the fields.
    (told,) = [line for line in notice.splitlines() if "#now —" in line]
    assert not [word for word in ("write_entry", "title", "status", "doing") if word not in told], notice
    card = chat.writes_card("Water the young pear trees", "doing")
    assert chat.one_card("doing", message)["id"] == card
    # The turn ends: the server's own card for an unwritten #now must not join it.
    chat.answers("Watered.")
    shown = chat.one_card("doing", message)
    assert (shown["id"], shown["title"], shown["lane"]) == (card, "Water the young pear trees", "Now")
    chat.linked_to_its_session()


@every_tool
def test_now_the_agent_never_titles_is_one_card_the_server_writes(chat: Chat) -> None:
    message = "#now prune the plum hedge along the north wall"
    chat.types(message)
    chat.answers("Pruned.")
    chat.until("the server's card is on the board", chat.board)
    first = chat.one_card("doing", message)
    assert first["title"] == "prune the plum hedge along the north wall" and first["lane"] == "Now"
    # The chat goes on: later turns are read and make no second card.
    chat.types("and sweep the path")
    chat.answers("Swept.")
    assert chat.one_card("doing", message)["id"] == first["id"]


@every_tool
def test_now_titled_after_the_servers_card_stays_one_card(chat: Chat) -> None:
    message = "#now count the apple crates in the cold store"
    chat.types(message)
    chat.answers("Counting.")
    chat.until("the server's card is on the board", chat.board)
    servers = chat.one_card("doing", message)
    late = chat.writes_card("Count the apple crates", "doing")
    shown = chat.one_card("doing", message)
    assert shown["id"] == servers["id"] == late and shown["title"] == "Count the apple crates"


def test_now_todo_after_a_now_is_its_own_card_in_to_do_not_started(chat: Chat) -> None:
    chat.types("#now graft the cherry saplings")
    started = chat.writes_card("Graft the cherry saplings", "doing")
    chat.answers("Grafted.")
    # The agent files the new message at once, before the server has read it from the chat.
    message = "#now-todo order new grafting tape"
    chat.types(message)
    filed = chat.writes_card("Order grafting tape", "todo")
    chat.answers("Filed.")
    assert chat.columns() == chat.everywhere() == {started: "doing", filed: "todo"}
    assert chat.message_on(filed) == message
    history = _get(chat.server, f"/api/tasks/{filed}/events")["events"]
    assert [e["field"] for e in history if e["field"] in ("started", "filed")] == ["filed"], history


@every_tool
def test_done_closes_the_now_card_and_a_second_done_changes_nothing(chat: Chat) -> None:
    def by_hand(title: str, status: str, project: str) -> str:
        return chat.server.post("/api/tasks", {"project": project, "title": title, "status": status,
                                               "actor": "operator"})["metadata"]["id"]

    gate = by_hand("Repair the gate", "todo", chat.project)
    stands = by_hand("Mend the hive stands", "doing", chat.project)       # in work too, and not this chat's
    next_door = f"{chat.project}-next-door"
    (chat.root / "projects" / next_door).mkdir()
    fence = by_hand("Mend the shared fence", "doing", next_door)

    def boards() -> tuple[dict[str, str], dict[str, str]]:
        return chat.columns(), chat.columns(next_door)

    chat.types("#now paint the beehives white")
    card = chat.writes_card("Paint the beehives", "doing")
    chat.answers("Painted.")
    before = boards()
    assert before == ({card: "doing", gate: "todo", stands: "doing"}, {fence: "doing"})

    # Another project's task is only mentioned: it stays open.
    chat.types(f"Compare with {fence} next door, that one goes on. The beehives are fine #done")
    chat.until("#done moves a task", lambda: boards() != before)
    assert boards() == ({card: "done", gate: "todo", stands: "doing"}, {fence: "doing"})
    assert chat.everywhere() == {card: "done", gate: "todo", stands: "doing", fence: "doing"}
    # What the agent is told, and the stretch of the chat the task keeps.
    moved = chat.calls("task_control", {"op": "after_done"})
    assert [(t["id"], t["result"]) for t in moved["tasks"]] == [(card, "moved")]
    chat.answers("Closed.")
    closed = _get(chat.server, f"/api/tasks/{card}/done")
    assert [(s["start"], s["end"]) for s in closed["stretches"]] == [(1, 2)], closed

    history = _get(chat.server, f"/api/tasks/{card}/events")
    chat.types("#done")
    again = chat.calls("task_control", {"op": "after_done"})
    assert (again["turn"], again["tasks"]) == (3, [])
    chat.answers("Nothing to close.")
    assert boards() == ({card: "done", gate: "todo", stands: "doing"}, {fence: "doing"})
    assert chat.everywhere() == {card: "done", gate: "todo", stands: "doing", fence: "doing"}
    assert _get(chat.server, f"/api/tasks/{card}/events") == history
    assert _get(chat.server, f"/api/tasks/{card}/done") == closed


def test_a_muted_now_makes_no_card(chat: Chat) -> None:
    notice = chat.types("#mute the sign says #now picking and #done packing")
    # The agent is told of the mute and of no other command, and to call nothing.
    commands = [line for line in notice.splitlines() if line.startswith("[slightly-parallel] #")]
    assert len(commands) == 1 and commands[0].startswith("[slightly-parallel] #mute —"), notice
    assert "write_entry" not in notice and "after_done" not in notice, notice
    chat.answers("Read.")
    assert chat.board() == [] and chat.everywhere() == {}
    # The same chat, unmuted: the empty board above was the mute, not a broken chain.
    message = "#now hang the sign by the gate"
    chat.types(message)
    chat.answers("Hung.")
    chat.until("the server's card is on the board", chat.board)
    chat.one_card("doing", message)


def test_the_watcher_alone_brings_every_turn_of_a_new_chat(watched: Chat) -> None:
    """The one test of the watcher itself; the tests above run the product as the operator does.

    Two things are off here: what the hooks tell the server, and the server's full walk. Each of them can
    bring a turn whose watcher event was lost, and then a watcher that loses events would pass. For the same
    reason the agent writes nothing, and each write of the hooks is seen on the server before the next: the
    next one would bring the lost one with it.
    """
    chat = watched
    message = "#now net the currant bushes"
    chat.types(message)                         # the first write into a new project and a new chat folder
    chat.until("the server reads the message", lambda: message in chat.on_the_server("user"))
    chat.answers("Netted.")
    chat.until("the server's card is on the board", chat.board)
    card = chat.one_card("doing", message)["id"]
    chat.types("#done")
    chat.until("#done closes the task", lambda: chat.columns() == {card: "done"})
    assert chat.one_card("done", message)["id"] == card


def test_a_case_that_fails_leaves_no_process(running: tuple[Server, Path], tmp_path: Path) -> None:
    pids: list[int] = []
    with pytest.raises(ZeroDivisionError), _chatting(*running, tmp_path, "opencode", "failing") as chat:
        chat.types("the ladder is back in the shed")
        chat.calls("task_read", {})
        assert chat.opencode and chat.mcp
        pids = [chat.opencode.proc.pid, chat.mcp.proc.pid]
        assert all(psutil.pid_exists(pid) for pid in pids)
        raise ZeroDivisionError
    assert len(pids) == 2 and not [pid for pid in pids if psutil.pid_exists(pid)]
