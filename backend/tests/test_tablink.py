"""A chat is linked to its tab by a one-time mark on the tab's screen (tk_d7f5c7e3).

The class: no process of the chat is under its tab — one shared process runs
every chat's hooks, with the first tab's environment. Whatever the processes
look like, the chat that made a prompt in a tab is linked to THAT tab, and to
no other.

Here the tool is played by the test: the hook side is the real one
(TurnCapture.tab_mark), the "tool" draws the hook's line in its frame on the
screen of the tab the chat is in, and the server side is the real one
(tablink.look, termlib.agent_links). Real Codex under its shared process is
in codex_daemon_probe.py.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from backend import hookshared, tablink, termlib

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
TOOLS = sorted(hookshared.TAB_MARK_TOOLS)
AGENT = {"codex": "codex-{:08x}", "claude-code": "cc-{:08x}"}


@pytest.fixture(scope="module")
def capture():
    spec = importlib.util.spec_from_file_location("sp_capture_tablink", _HOOKS / "capture.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class World:
    """Tabs with a program in each, and the screens the server reads."""

    def __init__(self, root: Path, capture, tool: str):
        self.root, self.capture, self.tool = root, capture, tool
        self.frame = hookshared.TAB_MARK_TOOLS[tool][0]
        self.screens: dict[str, str] = {}
        self.programs: dict[str, subprocess.Popen] = {}
        self.now = 1_800_000_000.0
        self.chats = 0
        self.reads = 0
        self.before_read = None

    def tab(self, tid: str) -> str:
        """A tab with the tool started in it (a new process: a new run of the program)."""
        if tid in self.programs:
            self.quit(tid)
        self.programs[tid] = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.screens[tid] = "› Ask anything\n"
        return tid

    def quit(self, tid: str) -> None:
        self.programs[tid].kill()
        self.programs[tid].wait()

    def close(self) -> None:
        for tid in list(self.programs):
            self.quit(tid)

    def chat(self) -> str:
        self.chats += 1
        agent = AGENT[self.tool].format(self.chats)
        cap = self.capture.TurnCapture(self.root, "alpha", agent)
        folder = self.root / "projects/alpha/chats" / agent
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "meta.json").write_text(json.dumps({"agent_id": agent, "project": "alpha", "tool": self.tool}), encoding="utf-8")
        assert cap.meta_path == folder / "meta.json"
        return agent

    def meta_path(self, agent: str) -> Path:
        return self.root / "projects/alpha/chats" / agent / "meta.json"

    def meta(self, agent: str) -> dict:
        return json.loads(self.meta_path(agent).read_text(encoding="utf-8"))

    def prompt(self, agent: str, tab: str | None, *, framed: bool = True, at: float | None = None) -> str:
        """The chat's prompt hook runs (in a process that is under no tab) and
        the tool draws what it printed on the screen of ``tab``. The line."""
        self.now += 1.0                 # a prompt is a later moment than the one before it
        line = self.capture.TurnCapture(self.root, "alpha", agent).tab_mark()
        if line:
            meta = self.meta(agent)
            meta["tab_mark_at"] = self.now if at is None else at
            self.meta_path(agent).write_text(json.dumps(meta), encoding="utf-8")
            if tab:
                self.draw(tab, line, framed=framed)
        return line

    def prompt_again(self, agent: str, tab: str) -> str:
        """The chat's program is started in another tab (SessionStart drops its link) and it prompts there."""
        self.capture.TurnCapture(self.root, "alpha", agent).tab_mark(new_start=True)
        return self.prompt(agent, tab)

    def draw(self, tab: str, line: str, *, framed: bool = True) -> None:
        self.screens[tab] += f"› a prompt\n  {self.frame if framed else 'the reply says: '}{line}\n"

    def look(self, agent: str) -> str | None:
        return tablink.look(self.root, self.meta_path(agent), now=lambda: self.now, screens=self.read_screens,
                            program=self.program)

    def read_screens(self, root: Path, tool: str) -> dict[str, str]:
        """One snapshot of every tab's screen, as the server reads them; ``before_read`` (the
        number of the read) lets a test change the world between two reads of one look."""
        self.reads += 1
        if self.before_read is not None:
            self.before_read(self.reads)
        return dict(self.screens) if tool == self.tool else {}

    def named(self, tab: str) -> list[str]:
        """Every chat whose meta says the tab is its own — whatever the pages would show."""
        return sorted(path.parent.name for path in (self.root / "projects/alpha/chats").glob("*/meta.json")
                      if tab in (json.loads(path.read_text(encoding="utf-8")).get(key) for key in ("terminal", "codex_tab")))

    def program(self, root: Path, tab: str, tool: str) -> tuple[int, float] | None:
        process = self.programs.get(tab)
        if process is None or process.poll() is not None:
            return None
        return process.pid, psutil.Process(process.pid).create_time()

    def marked_in(self) -> dict[str, list[str]]:
        """Tab → the chats whose own meta says a mark proved them in it: what is on disk, whoever reads it."""
        out: dict[str, list[str]] = {}
        for path in sorted((self.root / "projects/alpha/chats").glob("*/meta.json")):
            meta = json.loads(path.read_text(encoding="utf-8"))
            if meta.get("terminal_by") == "mark" and meta.get("terminal"):
                out.setdefault(str(meta["terminal"]), []).append(path.parent.name)
        return out

    def shown(self) -> dict[str, str]:
        """Tab → agent, as every page reads it. And at every such look, by the metas themselves:
        no tab is named by two chats' marks — whatever order the looks came in, whatever broke."""
        marked = self.marked_in()
        assert all(len(chats) == 1 for chats in marked.values()), marked
        panes = {tid: {"fg": hookshared.TAB_MARK_TOOLS[self.tool][1][0], "activity": 0.0, "dead": False, "pid": "1"}
                 for tid in self.screens}
        return {tid: link["agent_id"] for tid, link in termlib.agent_links(self.root, fresh=True, panes=panes).items()}


@pytest.fixture(params=TOOLS)
def world(request, tmp_path: Path, capture, monkeypatch):
    root = tmp_path / "data"
    (root / "projects/alpha/chats").mkdir(parents=True)
    termlib.registry_path(root).parent.mkdir(parents=True, exist_ok=True)   # the folder the tabs are listed in
    # The hook's own process tree proves nothing here: it is the shared process's.
    monkeypatch.setenv("SP_TERMINAL", "tfirst001")
    made = World(root, capture, request.param)
    yield made
    made.close()


def test_every_tab_gets_its_own_chat_whatever_process_ran_the_hook(world: World):
    """Three tabs, three chats, prompts in an order that is not the tabs': each tab names the
    chat that prompted in it, each chat's meta names its tab and how it was proved."""
    tabs = [world.tab(f"ttab0000{n}") for n in (1, 2, 3)]
    chats = [world.chat() for _ in tabs]
    for index in (2, 0, 1):
        line = world.prompt(chats[index], tabs[index])
        assert line.startswith("SP · sp:") and line not in json.dumps(world.meta(chats[index]))   # the mark is on the screen only
        assert world.look(chats[index]) == tabs[index]
    assert world.shown() == dict(zip(tabs, chats))
    for tab, chat in zip(tabs, chats):
        meta = world.meta(chat)
        assert (meta["terminal"], meta["terminal_by"], meta["tab_mark"]) == (tab, "mark", "") and meta["terminal_at"]
        assert world.prompt(chat, tab) == ""                                                     # linked: the hook is silent
    assert sum(screen.count("SP · sp:") for screen in world.screens.values()) == 3              # one line a chat, ever
    # A link by mark is a proof a message may be typed by: for the chat's own tab, and for no other.
    from backend import msgdeliver

    for tab, chat in zip(tabs, chats):
        assert msgdeliver.occupant_why(world.root, chat, world.programs[tab].pid) == ""
        for other in tabs:
            if other != tab:
                assert msgdeliver.occupant_why(world.root, chat, world.programs[other].pid)


@pytest.mark.parametrize("case", ["on two screens", "older than ten seconds", "not in the hook's line",
                                  "in another tool's frame", "on no screen", "the program is gone"])
def test_a_mark_that_does_not_prove_one_tab_links_nothing(world: World, case):
    """Every way a mark can be on a screen without proving the chat's tab: no tab is written,
    no tab names the chat — and the next prompt prints a new mark, which links."""
    first, second = world.tab("ttab00001"), world.tab("ttab00002")
    chat = world.chat()
    other_tool = next(tool for tool in TOOLS if tool != world.tool)
    if case == "on two screens":            # somebody shows the first tab's screen in the second
        line = world.prompt(chat, first)
        world.draw(second, line)
    elif case == "older than ten seconds":
        world.prompt(chat, first, at=world.now - hookshared.TAB_MARK_S - 0.5)
    elif case == "not in the hook's line":  # the reply, a paste or a command's output repeats it
        world.prompt(chat, first, framed=False)
    elif case == "in another tool's frame":
        line = world.prompt(chat, None)
        world.screens[first] += f"  {hookshared.TAB_MARK_TOOLS[other_tool][0]}{line}\n"
    elif case == "on no screen":            # a chat that runs outside the tabs
        world.prompt(chat, None)
    else:
        world.prompt(chat, first)
        world.quit(first)
    spent = world.meta(chat)["tab_mark"]
    assert not world.look(chat)
    assert not world.meta(chat).get("terminal") and world.shown() == {}
    if case in ("on two screens",):
        assert world.meta(chat)["tab_mark"] == ""      # seen and refused: spent
        assert world.look(chat) == ""                  # and not accepted when the second screen clears
    # The next prompt: a new mark, in the tab the chat is in.
    world.tab(first)
    world.screens[second] = "› Ask anything\n"
    assert world.prompt(chat, first) and world.meta(chat)["tab_mark"] != spent
    assert world.look(chat) == first and world.shown() == {first: chat}


def test_a_mark_is_accepted_once(world: World):
    """The line stays on the screen for the life of the tab: it links nothing a second time —
    the print leaves the meta with the first look that settles it, and a link dropped later
    is not made again by the old line."""
    tab = world.tab("ttab00001")
    chat = world.chat()
    world.prompt(chat, tab)
    assert world.look(chat) == tab and world.meta(chat)["tab_mark"] == "" and world.look(chat) == ""
    world.capture.TurnCapture(world.root, "alpha", chat).tab_mark(new_start=True)
    assert world.look(chat) == "" and not world.meta(chat).get("terminal") and world.shown() == {}


def test_a_tab_that_names_a_chat_names_the_next_one_proved_in_it(world: World):
    """/new or a resume inside the tab: the new chat's mark takes the tab, the older chat is a chat
    without a tab — and does not take the tab back with a later turn made anywhere."""
    tab = world.tab("ttab00001")
    old, new = world.chat(), world.chat()
    world.prompt(old, tab)
    assert world.look(old) == tab and world.shown() == {tab: old}
    world.prompt(new, tab)
    assert world.look(new) == tab and world.shown() == {tab: new}
    assert not world.meta(old).get("terminal") and not world.meta(old).get("codex_tab")
    late = world.meta(old) | {"last_active": "2099-01-01T00:00:00"}
    world.meta_path(old).write_text(json.dumps(late), encoding="utf-8")
    assert world.shown() == {tab: new}


def test_the_later_prompt_keeps_the_tab_whatever_order_the_looks_come_in(world: World):
    """Two chats prompt in one tab, one after the other, and both lines are on its screen. The tab
    is the later prompt's — when its look comes first too: the look for the older mark, coming
    second, must not put the older chat back."""
    tab = world.tab("ttab00001")
    older, later = world.chat(), world.chat()
    world.prompt(older, tab)
    world.prompt(later, tab)
    assert world.look(later) == tab and world.shown() == {tab: later}
    assert world.look(older) == "" and world.shown() == {tab: later}
    assert world.meta(later)["terminal"] == tab and not world.meta(older).get("terminal")
    assert world.meta(older)["tab_mark"] == ""                       # refused: spent, not looked for again


def test_two_looks_at_once_for_one_tab_leave_it_with_the_later_prompt(world: World):
    """The same two marks, the two looks in parallel, many times over: never a tab that names
    nobody, never the older chat — one owner, the later prompt's."""
    tab = world.tab("ttab00001")
    for _ in range(12):
        older, later = world.chat(), world.chat()
        world.prompt(older, tab)
        world.prompt(later, tab)
        start = threading.Barrier(2)
        said: dict[str, str | None] = {}

        def looks(chat: str, start=start, said=said) -> None:
            start.wait(timeout=10)
            said[chat] = world.look(chat)

        threads = [threading.Thread(target=looks, args=(chat,)) for chat in (older, later)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)
        # The older look may come first and hold the tab for a moment; the later prompt's always takes it.
        assert said[later] == tab and said[older] in ("", tab), said
        assert world.shown() == {tab: later}
        assert world.meta(later)["terminal"] == tab and not world.meta(older).get("terminal")


def test_two_chats_in_two_tabs_looked_for_crosswise_at_once_both_get_their_own(world: World):
    """The order of the locks is one — the tabs' owners, then a chat's meta: two looks that each
    unseat the other's former chat finish, and each tab names its own."""
    first, second = world.tab("ttab00001"), world.tab("ttab00002")
    one, two = world.chat(), world.chat()
    world.prompt(one, first)
    world.prompt(two, second)
    assert world.look(one) == first and world.look(two) == second
    for _ in range(8):                      # the chats swap tabs: each look takes a tab from the other chat
        first, second = second, first
        world.prompt_again(one, first)
        world.prompt_again(two, second)
        start = threading.Barrier(2)
        threads = [threading.Thread(target=lambda chat=chat, start=start: (start.wait(timeout=10), world.look(chat)))
                   for chat in (one, two)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)
        assert world.shown() == {first: one, second: two}


@pytest.mark.parametrize("when", ["before the first look", "while the screen is read"])
def test_a_mark_of_an_earlier_run_of_the_program_links_nothing(world: World, when):
    """The chat prompts, its line is in the tab's history — and the program in the tab is started
    again before the server looks, or changes while it looks. The process now in the tab did not
    draw that mark: it is not given the chat, and no link is written."""
    tab = world.tab("ttab00001")
    chat = world.chat()
    world.now = time.time()
    world.prompt(chat, tab, at=time.time())
    drawn = world.screens[tab]
    if when == "before the first look":
        world.tab(tab)                      # a new process, started after the mark was made
        world.screens[tab] = drawn          # the old line is still in the tab's history
        assert world.look(chat) == ""
    else:
        seen = iter([world.program(world.root, tab, world.tool), (1, 1.0)])
        world.program = lambda root, tid, tool: next(seen)   # one process before the screen is read, another after
        assert world.look(chat) is None
    assert not world.meta(chat).get("terminal") and "tab_program" not in world.meta(chat) and world.shown() == {}


@pytest.mark.parametrize("busy", ["the chat the tab names", "the chat that prompted"])
def test_a_change_of_owner_is_all_or_nothing_when_a_meta_is_busy(world: World, busy):
    """The tab names one chat and another prompts in it, while somebody holds the lock of one of
    the two metas past the wait. Nothing is written: the tab still names the first chat, alone,
    and the mark still waits. When the lock is free the look gives the tab to the prompt — and the
    first chat does not come back to the tab when the second moves on."""
    first, second = world.tab("ttab00001"), world.tab("ttab00002")
    held_chat, prompted = world.chat(), world.chat()
    world.prompt(held_chat, first)
    assert world.look(held_chat) == first
    world.prompt(prompted, first)
    waiting = world.meta(prompted)["tab_mark"]
    with hookshared.locked(world.meta_path(held_chat if busy == "the chat the tab names" else prompted)) as held:
        assert held
        assert world.look(prompted) is None
        assert world.named(first) == [held_chat] and world.shown() == {first: held_chat}
        assert world.meta(prompted)["tab_mark"] == waiting and not world.meta(prompted).get("terminal")
    assert world.look(prompted) == first
    assert world.named(first) == [prompted] and world.shown() == {first: prompted}
    world.prompt_again(prompted, second)
    assert world.look(prompted) == second
    assert world.named(first) == [] and world.shown() == {second: prompted}       # the older link is not back


@pytest.mark.parametrize("read", [1, 2, 3])
def test_a_mark_that_is_on_a_second_screen_by_any_read_of_the_look_changes_nothing(world: World, read):
    """A look reads the screens more than once. The mark is on one screen at first and on a second
    one by the first, second or last read: it is refused and spent — the snapshot that decides is
    looked at whole — and the chat the tab names keeps it."""
    tab, other = world.tab("ttab00001"), world.tab("ttab00002")
    owner, prompted = world.chat(), world.chat()
    world.prompt(owner, tab)
    assert world.look(owner) == tab
    line = world.prompt(prompted, tab)
    world.reads = 0
    world.before_read = lambda number: world.draw(other, line) if number == read else None
    assert world.look(prompted) == ""
    assert world.reads >= read
    world.before_read = None
    assert world.meta(prompted)["tab_mark"] == "" and not world.meta(prompted).get("terminal")
    assert world.named(tab) == [owner] and world.named(other) == [] and world.shown() == {tab: owner}


@pytest.mark.parametrize("fails", [1, 2])
def test_a_write_that_fails_in_a_change_of_owner_never_leaves_two_owners_or_the_old_one_back(world: World, monkeypatch, fails):
    """The change writes the chat that loses the tab, then the chat that gets it. The first or the
    second write fails (a full disk): the tab names the old chat still, or nobody — never both
    chats — and the next look finishes the change; the old chat is not back after it."""
    tab = world.tab("ttab00001")
    old, new = world.chat(), world.chat()
    world.prompt(old, tab)
    assert world.look(old) == tab
    world.prompt(new, tab)
    written, real = [], tablink.atomic_write_json

    def failing(path, value, *args, **kwargs):
        written.append(Path(path).parent.name)
        if len(written) == fails:
            raise OSError(28, "No space left on device", str(path))
        return real(path, value, *args, **kwargs)

    monkeypatch.setattr(tablink, "atomic_write_json", failing)
    with pytest.raises(OSError):
        world.look(new)
    assert written == [old, new][:fails]                                     # the loser first, the new owner last
    assert world.named(tab) == ([old] if fails == 1 else []) and world.shown() == ({tab: old} if fails == 1 else {})
    monkeypatch.setattr(tablink, "atomic_write_json", real)
    assert world.look(new) == tab and world.named(tab) == [new] and world.shown() == {tab: new}


def test_a_refused_mark_that_cannot_be_spent_now_is_looked_for_again_and_then_spent(world: World):
    """The mark is on two screens and the chat's meta is busy: the refusal cannot be written, so the
    look says "again" — not "done" with a mark left waiting for the second screen to clear."""
    tab, other = world.tab("ttab00001"), world.tab("ttab00002")
    chat = world.chat()
    line = world.prompt(chat, tab)
    world.draw(other, line)
    with hookshared.locked(world.meta_path(chat)) as held:
        assert held and world.look(chat) is None
    assert world.meta(chat)["tab_mark"] != ""
    assert world.look(chat) == "" and world.meta(chat)["tab_mark"] == "" and world.named(tab) == []


def test_a_message_may_be_typed_by_a_link_by_mark_only_while_the_mark_proves_the_tab(world: World):
    """The proof for typing into a tab (msgdeliver.occupant_why) takes a link by mark — under the
    tab's shell too, where the program is a child of the pane's process — and stops taking it the
    moment the link is not good: the program quit or was started again, the chat was unseated by a
    later prompt, the link was dropped by a new start, or the meta only says "mark" with no program."""
    import os

    from backend import msgdeliver

    tab, elsewhere = world.tab("ttab00001"), world.tab("ttab00002")
    chat, later = world.chat(), world.chat()
    another_pane = world.programs[elsewhere].pid                 # a process that is not above the tab's program

    def may_type(agent: str, pane: int | None = None) -> bool:
        return msgdeliver.occupant_why(world.root, agent, world.programs[tab].pid if pane is None else pane) == ""

    assert not may_type(chat)                                    # no proof yet
    world.prompt(chat, tab)
    assert world.look(chat) == tab
    assert may_type(chat) and may_type(chat, os.getpid())        # the pane's own process, or a process under the pane's shell
    assert not may_type(later) and not may_type(chat, another_pane)   # not another chat; not another pane
    said_only = world.chat()
    world.meta_path(said_only).write_text(json.dumps(world.meta(said_only) | {"terminal": tab, "terminal_by": "mark"}), encoding="utf-8")
    assert not may_type(said_only)                               # "mark" with no program that drew it proves nothing
    world.prompt(later, tab)
    assert world.look(later) == tab
    assert may_type(later) and not may_type(chat)                # the later prompt took the tab: the first chat may not be typed to there
    world.capture.TurnCapture(world.root, "alpha", later).tab_mark(new_start=True)
    assert not may_type(later)                                   # a new start dropped the link
    world.prompt(later, tab)
    assert world.look(later) == tab and may_type(later)
    old = world.programs[tab].pid
    world.tab(tab)                                               # the program was started again in the tab
    assert not may_type(later) and not may_type(later, old)


def test_a_mark_says_alone_where_its_chat_runs_whatever_the_processes_above_its_hook_say(world: World, monkeypatch):
    """Codex's shared process, started from the first tab, runs the hooks of every chat: the
    processes above a chat's hook are the first tab's, whichever tab the chat is in. On their own
    they name the first tab. Once a mark proves the chat in the second tab, the mark alone
    answers — for the question "may it be typed here" and for the choice of the one tab to type
    into: the second tab, never the first, and never "two tabs, so none". (Either proof was enough:
    with both tabs passing, nothing could be typed at all, and one tab less would have been the
    wrong one.)"""
    import os
    import time

    from backend import msgdeliver

    first, second = world.tab("ttab00001"), world.tab("ttab00002")
    panes = {tid: {"fg": "codex", "activity": 0.0, "dead": False, "pid": str(world.programs[tid].pid)} for tid in (first, second)}
    for tid in panes:
        termlib.put(world.root, {"id": tid, "backend": "tmux", "kind": "shell", "project": "alpha"})
    monkeypatch.setattr(termlib, "tmux_panes", lambda data_root: panes)
    chat = world.chat()
    crumb = world.root / ".sessions" / "f0f0f0f0f0f0" / f"{chat}.json"
    crumb.parent.mkdir(parents=True, exist_ok=True)
    crumb.write_text(json.dumps({"agent_id": chat, "session_id": chat, "at": time.time(),
                                 "pids": [os.getpid(), world.programs[first].pid]}), encoding="utf-8")

    def why(tid: str) -> str:
        return msgdeliver.occupant_why(world.root, chat, world.programs[tid].pid)

    assert (why(first), msgdeliver._codex_terminal(world.root, chat)) == ("", first)   # the processes alone: the first tab
    world.prompt(chat, second)
    assert world.look(chat) == second
    assert why(second) == "" and why(first) == msgdeliver.WHY_MARKED_ELSEWHERE
    assert msgdeliver._codex_terminal(world.root, chat) == second
    # Another chat with a mark of its own in the first tab: the first tab is its owner's alone.
    owner = world.chat()
    world.prompt(owner, first)
    assert world.look(owner) == first
    assert msgdeliver.occupant_why(world.root, owner, world.programs[first].pid) == ""
    assert msgdeliver.occupant_why(world.root, owner, world.programs[second].pid) == msgdeliver.WHY_MARKED_ELSEWHERE
    assert why(first) == msgdeliver.WHY_MARKED_ELSEWHERE and why(second) == ""
    assert (msgdeliver._codex_terminal(world.root, owner), msgdeliver._codex_terminal(world.root, chat)) == (first, second)
    # The other side: the program that drew the chat's mark is gone, the mark says nothing more,
    # and the processes above its hook answer again, as before there was a mark.
    world.quit(second)
    assert not msgdeliver.linked_by_mark(world.meta(chat))
    assert why(second) != "" and (why(first), msgdeliver._codex_terminal(world.root, chat)) == ("", first)


def test_the_link_lasts_as_long_as_the_program_that_drew_the_mark(world: World):
    """The program quits, or is started again in the tab: the tab names nobody until a mark
    proves a chat again. A new start of the chat's program (SessionStart) drops the link at once."""
    tab = world.tab("ttab00001")
    chat = world.chat()
    world.prompt(chat, tab)
    assert world.look(chat) == tab and world.shown() == {tab: chat}
    world.tab(tab)                                             # another run of the program in the tab
    assert world.shown() == {}
    world.capture.TurnCapture(world.root, "alpha", chat).tab_mark(new_start=True)
    assert not world.meta(chat).get("terminal")
    assert world.prompt(chat, tab) and world.look(chat) == tab and world.shown() == {tab: chat}


def test_a_chat_outside_the_tabs_prints_a_few_marks_and_then_is_silent(world: World):
    """No screen will ever show them: three lines for one start of the program, not one a turn for ever."""
    chat = world.chat()
    lines = [world.prompt(chat, None) for _ in range(hookshared.TAB_MARK_TRIES + 3)]
    assert all(lines[: hookshared.TAB_MARK_TRIES]) and len(set(lines[: hookshared.TAB_MARK_TRIES])) == hookshared.TAB_MARK_TRIES
    assert lines[hookshared.TAB_MARK_TRIES:] == [""] * 3
    world.capture.TurnCapture(world.root, "alpha", chat).tab_mark(new_start=True)
    assert world.prompt(chat, None)
    # It has no tab, so it is no "tab without a chat": Checkup counts tabs, and there is none.
    from types import SimpleNamespace

    from backend import checkup

    assert checkup.codex_tabs(SimpleNamespace(data_root=world.root))["status"] == "ok"


def test_a_new_start_inside_the_same_program_drops_the_link_until_the_next_prompt(world: World):
    """/new or /resume inside the program: SessionStart comes and the process is the same. The
    link is dropped at once — the tab may hold another chat now — so between that and the next
    prompt no tab is the chat's: nothing can be typed for it into a tab. The next prompt links."""
    tab = world.tab("ttab00001")
    chat = world.chat()
    world.prompt(chat, tab)
    assert world.look(chat) == tab
    program = world.programs[tab].pid
    world.capture.TurnCapture(world.root, "alpha", chat).tab_mark(new_start=True)
    meta = world.meta(chat)
    assert not meta.get("terminal") and not meta.get("codex_tab") and not meta.get("terminal_by")
    assert world.shown() == {} and world.look(chat) == ""          # the old line on the screen links nothing
    assert world.prompt(chat, tab) and world.look(chat) == tab and world.shown() == {tab: chat}
    assert world.programs[tab].pid == program and world.meta(chat)["tab_program"][0] == program


def test_a_helpers_chat_prints_no_mark(world: World):
    chat = world.chat()
    world.meta_path(chat).write_text(json.dumps(world.meta(chat) | {"helper": True}), encoding="utf-8")
    assert world.prompt(chat, None) == ""
    tab = world.tab("ttab00001")
    forged = world.meta(chat) | {"tab_mark": hookshared.tab_mark_print("a" * 16), "tab_mark_at": world.now}
    world.meta_path(chat).write_text(json.dumps(forged), encoding="utf-8")
    world.draw(tab, hookshared.tab_mark_line("a" * 16))
    assert world.look(chat) == "" and world.shown() == {}


def _hook(monkeypatch, capsys, root: Path, tool: str, payload: dict, *, shared_process: bool) -> list[dict | str]:
    """Run the prompt hook itself, as the tool does; what it printed, line by line (JSON read)."""
    import io

    spec = importlib.util.spec_from_file_location("sp_cc_tablink", _HOOKS / "claude-code-capture.py")
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = hook
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook.shared, "codex_daemon_above", lambda *a, **k: shared_process)
    monkeypatch.setattr(sys, "argv", ["hook", "--project", "alpha", "--data-root", str(root), "--tool", tool])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    capsys.readouterr()
    assert hook.main() == 0
    said: list[dict | str] = []
    for line in capsys.readouterr().out.splitlines():
        try:
            said.append(json.loads(line))
        except ValueError:
            said.append(line)
    return said


@pytest.mark.parametrize("tool, shared_process, marked", [("codex", True, True), ("codex", False, False), ("claude-code", True, False)])
def test_the_prompt_hook_prints_the_mark_only_where_no_process_proves_the_tab(tmp_path: Path, monkeypatch, capsys,
                                                                             tool, shared_process, marked):
    """Codex under its shared process: the hook's answer is ONE JSON object and carries the line for
    the user; the meta keeps the print of that very mark. Codex started in the tab itself, and
    Claude Code, are proved by their processes: no line."""
    root = tmp_path / "data"
    (root / "projects/alpha/chats").mkdir(parents=True)
    monkeypatch.delenv("SP_TERMINAL", raising=False)
    session = "01a2771c-bb99-7620-af97-11ac0a7c239a"
    prompt = {"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": "a first prompt", "cwd": str(tmp_path)}
    said = _hook(monkeypatch, capsys, root, tool, prompt, shared_process=shared_process)
    lines = [answer["systemMessage"] for answer in said if isinstance(answer, dict) and "systemMessage" in answer]
    metas = [json.loads(path.read_text(encoding="utf-8")) for path in root.glob("projects/alpha/chats/*/meta.json")]
    assert len(metas) == 1
    if not marked:
        assert lines == [] and not metas[0].get("tab_mark") and "SP · sp:" not in json.dumps(said)
        return
    assert len(said) == 1 and len(lines) == 1                       # Codex reads one JSON answer
    mark = lines[0].removeprefix("SP · sp:")
    assert lines[0] == hookshared.tab_mark_line(mark) and metas[0]["tab_mark"] == hookshared.tab_mark_print(mark)
    assert mark not in json.dumps(metas[0])
    # The server reads it from the tab's screen, in Codex's frame, and nowhere else.
    assert hookshared.tab_marks_on(f"› a first prompt\n  ↳ Hook · {lines[0]}\n", "codex") == {metas[0]["tab_mark"]}
    # A second prompt before the first mark was found: a new mark, the old print gone.
    again = _hook(monkeypatch, capsys, root, tool, prompt | {"prompt": "a second prompt"}, shared_process=True)
    assert again[0]["systemMessage"] != lines[0]


def test_the_servers_own_watcher_links_the_chat_with_nobody_calling_the_link(tmp_path: Path, capture, monkeypatch):
    """The product's path, whole: the hook writes the chat's meta on the disk, the server's file
    watcher sees the file change, and the server looks at the tabs' screens OF ITS DATA FOLDER
    and links the chat. No look and no settle is called here — only the screens and the tab's
    program are the test's. (The link was right in every test that called it by hand and never
    happened on the server: the watcher's call worked the data folder out of the file's path,
    wrongly.)"""
    import functools
    import time

    from fastapi.testclient import TestClient

    from backend.server import create_app

    root = tmp_path / "data"
    (root / "projects/alpha/chats").mkdir(parents=True)
    termlib.registry_path(root).parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SP_TERMINAL", "tfirst001")
    made = World(root, capture, "codex")
    asked: list[Path] = []

    def screens(data_root: Path, tool: str) -> dict[str, str]:
        asked.append(Path(data_root))
        return dict(made.screens) if tool == made.tool else {}

    # The server's own settle, looking at the test's screens: everything before it is the server's.
    monkeypatch.setattr(tablink, "settle", functools.partial(tablink.settle, screens=screens, program=made.program))
    try:
        with TestClient(create_app(data_root=root, watch=True)):
            tab = made.tab("ttab00001")
            chat = made.chat()
            time.sleep(tablink.PROGRAM_START_SLACK_S + 0.3)          # the program runs for a second before its chat prompts
            line = capture.TurnCapture(root, "alpha", chat).tab_mark()   # the hook: the file on the disk, nothing else
            assert line
            made.draw(tab, line)                                         # the tool draws the hook's line in the chat's tab
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not made.meta(chat).get("terminal"):
                time.sleep(0.1)
            meta = made.meta(chat)
            assert (meta.get("terminal"), meta.get("terminal_by"), meta.get("tab_mark")) == (tab, "mark", ""), (meta, asked)
            assert asked and set(asked) == {root}                        # the screens asked for are this data folder's
            assert made.named(tab) == [chat] and made.shown() == {tab: chat}
    finally:
        made.close()


@pytest.mark.parametrize("fault, said", [
    ("tmux is gone", "tmux answers with no tab of this data folder (2 are listed)"),
    ("tmux is not installed", "tmux is not installed, and 2 tab(s) are kept by it"),
    ("no fault: the chat runs outside the tabs", ""),
    ("no fault: no tab is kept by tmux", ""),
])
def test_a_mark_that_could_not_be_looked_for_is_said_and_one_nobody_drew_is_not(world: World, monkeypatch, fault, said):
    """The server looked for a mark until it grew old. When the tabs' screens could not be read at
    all that is a fault of the machine: the log has it and Checkup says it, with the reason. When
    the screens were read and the mark was on none — a chat outside the tabs — nothing is wrong."""
    from types import SimpleNamespace

    from backend import checkup

    store = SimpleNamespace(data_root=world.root)
    tabs = [] if fault == "no fault: no tab is kept by tmux" else ["ttab00001", "ttab00002"]
    for tab in tabs:
        termlib.put(world.root, {"id": tab, "backend": "tmux", "kind": "shell", "project": "alpha"})
    monkeypatch.setattr(termlib, "tmux_path", lambda: None if fault == "tmux is not installed" else "/usr/bin/tmux")
    live = {tab: {"fg": "codex", "activity": 0.0, "dead": False, "pid": "1"} for tab in tabs}
    monkeypatch.setattr(termlib, "tmux_panes", lambda data_root: {} if fault == "tmux is gone" else live)
    monkeypatch.setattr(tablink, "_unread", type(tablink._unread)(maxlen=50))
    chat = world.chat()
    assert world.prompt(chat, None)
    settled = tablink.settle(world.root, world.meta_path(chat), now=lambda: world.now, sleep=lambda seconds: None,
                             screens=lambda data_root, tool: {}, program=world.program)
    assert settled == "" and not world.meta(chat).get("terminal")
    unread = tablink.unread_marks(world.root, 0)
    line = checkup.tab_marks(store, tablink.time.time())
    if said:
        assert [(row["chat"], row["why"]) for row in unread] == [(chat, said)]
        assert (line["status"], line["reason"], line["evidence"]) == ("concern", "marks.unread", said)
        found = {f["id"]: f for f in checkup.run(store)["findings"]}
        assert "Do not restart" in found["marks"]["recipe"]
    else:
        assert unread == [] and line["status"] == "ok"
    assert tablink.unread_marks(world.root.parent, 0) == []          # another data folder's marks are not this one's


class Server:
    """The real server with its file watcher over a data folder, and a World whose screens and
    programs the server's own settle looks at. Nothing of the link is called by the tests that use it."""

    def __init__(self, tmp_path: Path, capture, monkeypatch):

        from fastapi.testclient import TestClient

        from backend.server import create_app

        self.root = tmp_path / "data"
        (self.root / "projects/alpha/chats").mkdir(parents=True)
        termlib.registry_path(self.root).parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("SP_TERMINAL", "tfirst001")
        self.world = World(self.root, capture, "codex")
        self.capture = capture
        self.settles: list[str] = []          # the mark each settle of the server began with
        self.before_screens = None            # called with the number of each read of the screens
        self.before_settle = None             # called with the number of each settle the server begins
        self.reads = 0
        real = tablink.settle

        def screens(data_root: Path, tool: str):
            self.reads += 1
            if self.before_screens is not None:
                self.before_screens(self.reads)
            return dict(self.world.screens) if tool == self.world.tool else {}

        def settle(data_root: Path, meta_path: Path):
            self.settles.append(str(json.loads(meta_path.read_text(encoding="utf-8")).get("tab_mark")))
            if self.before_settle is not None:
                self.before_settle(len(self.settles))
            return real(data_root, meta_path, screens=screens, program=self.world.program)

        monkeypatch.setattr(tablink, "settle", settle)
        self.client = TestClient(create_app(data_root=self.root, watch=True))

    def __enter__(self):
        self.client.__enter__()
        return self

    def __exit__(self, *exc):
        self.world.close()
        return self.client.__exit__(*exc)

    def prompt(self, chat: str, tab: str) -> str:
        """The hook writes the chat's meta on the disk (a real mark, the real time) and the tool draws its line."""
        line = self.capture.TurnCapture(self.root, "alpha", chat).tab_mark()
        if line:
            self.world.draw(tab, line)
        return line

    def wait(self, what, seconds: float = 15):
        import time

        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not what():
            time.sleep(0.05)
        return what()


def test_a_mark_written_while_the_server_looks_for_the_one_before_is_looked_for_too(tmp_path: Path, capture, monkeypatch):
    """The server's first read of the screens for the first mark is held. Meanwhile the chat
    prompts twice more: two new marks, the last of its three, each a change of the meta the
    watcher reports while the chat's thread is at work. The held read is let go: the first mark
    is not the waiting one any more — and the thread does not end there. The last mark is looked
    for and the chat is linked. (It ended there: the changes were dropped, the three tries were
    spent, and the tab stayed nobody's though the mark was on its screen.)"""
    import threading
    import time

    with Server(tmp_path, capture, monkeypatch) as server:
        tab, chat = server.world.tab("ttab00001"), server.world.chat()
        time.sleep(tablink.PROGRAM_START_SLACK_S + 0.3)
        held, let_go = threading.Event(), threading.Event()

        def hold_the_first_read(number: int) -> None:
            if number == 1:
                held.set()
                assert let_go.wait(20)

        server.before_screens = hold_the_first_read
        first = server.prompt(chat, tab)
        assert first and held.wait(10)
        second, third = server.prompt(chat, tab), server.prompt(chat, tab)
        assert second and third and len({first, second, third}) == 3
        assert server.prompt(chat, tab) == ""                           # the three tries are spent
        key = tablink.os.path.normcase(str(server.world.meta_path(chat)))
        assert server.wait(lambda: tablink._settling.get(key) is True)  # the watcher's later changes were noted, not dropped
        let_go.set()
        assert server.wait(lambda: server.world.meta(chat).get("terminal") == tab), (server.world.meta(chat), server.settles)
        meta = server.world.meta(chat)
        assert (meta["terminal_by"], meta["tab_mark"]) == ("mark", "") and server.world.shown() == {tab: chat}
        assert server.wait(lambda: key not in tablink._settling)        # and the thread is gone
        assert len(server.settles) == len(set(server.settles)) <= 3     # no mark was settled twice


def test_one_mark_is_looked_for_once_however_often_its_meta_changes(tmp_path: Path, capture, monkeypatch):
    """The other side of "no change is lost": the meta of a chat changes many times with the same
    mark in it (every hook of a turn writes it) — one settle, while the chat's thread works and after."""
    import time

    with Server(tmp_path, capture, monkeypatch) as server:
        server.world.tab("ttab00001")
        chat = server.world.chat()
        assert server.capture.TurnCapture(server.root, "alpha", chat).tab_mark()      # drawn on no screen: it will grow old
        path = server.world.meta_path(chat)
        assert server.wait(lambda: len(server.settles) == 1)
        for turn in range(6):
            path.write_text(json.dumps(server.world.meta(chat) | {"last_active": f"turn {turn}"}), encoding="utf-8")
            time.sleep(0.3)
        key = tablink.os.path.normcase(str(path))
        assert server.wait(lambda: key not in tablink._settling, 20)
        for turn in range(3):
            path.write_text(json.dumps(server.world.meta(chat) | {"last_active": f"later {turn}"}), encoding="utf-8")
            time.sleep(0.3)
        time.sleep(1.0)
        assert len(server.settles) == 1 and key not in tablink._settling


@pytest.mark.parametrize("fault", ["a screen cannot be read", "the list of terminals cannot be read",
                                   "the mark was old before the server saw it", "seen in time, on no screen",
                                   "old from before anybody could care"])
def test_every_way_the_server_cannot_look_for_a_mark_reaches_checkup(world: World, monkeypatch, fault):
    """"Could not read" is not "read, and nothing there": a tab whose screen capture fails, a list
    of terminals that cannot be read, a mark the server first sees when it is already too old —
    each is said in Checkup with its reason. A mark looked for in time and drawn on no screen, and
    one hours old, are not."""
    from subprocess import CompletedProcess
    from types import SimpleNamespace

    from backend import checkup

    monkeypatch.setattr(tablink, "_unread", type(tablink._unread)(maxlen=50))
    tab = "ttab00001"
    termlib.put(world.root, {"id": tab, "backend": "tmux", "kind": "shell", "project": "alpha"})
    monkeypatch.setattr(termlib, "tmux_path", lambda: "/usr/bin/tmux")
    program = hookshared.TAB_MARK_TOOLS[world.tool][1][0]
    monkeypatch.setattr(termlib, "tmux_panes", lambda data_root: {tab: {"fg": program, "activity": 0.0, "dead": False, "pid": "1"}})
    chat = world.chat()
    assert world.prompt(chat, None)
    said = ""
    if fault == "a screen cannot be read":
        # The tab is listed and alive; reading its screen fails, every time.
        monkeypatch.setattr(termlib, "tmux_read", lambda *args, **kwargs: CompletedProcess(args, 1, "", "can't find pane"))
        assert tablink.tmux_screens(world.root, world.tool) == {tab: None}
        tablink.settle(world.root, world.meta_path(chat), now=lambda: world.now, sleep=lambda seconds: None, program=world.program)
        said = f"the screen of tab {tab} could not be read"
    elif fault == "the list of terminals cannot be read":
        termlib.registry_path(world.root).write_text("{ not json", encoding="utf-8")
        tablink.settle(world.root, world.meta_path(chat), now=lambda: world.now, sleep=lambda seconds: None,
                       screens=lambda data_root, tool: {}, program=world.program)
        said = "the list of terminals cannot be read"
    elif fault == "seen in time, on no screen":
        tablink.settle(world.root, world.meta_path(chat), now=lambda: world.now, sleep=lambda seconds: None,
                       screens=lambda data_root, tool: {tab: "› Ask anything\n"}, program=world.program)
    else:
        # The watcher's change comes late: the server was down or busy when the hook made the mark.
        age = 30.0 if fault == "the mark was old before the server saw it" else tablink.NOT_LOOKED_FOR_S + 60
        late = world.meta(chat) | {"tab_mark_at": tablink.time.time() - age}
        world.meta_path(chat).write_text(json.dumps(late), encoding="utf-8")
        tablink._deal_with(world.root, world.meta_path(chat))
        tablink._deal_with(world.root, world.meta_path(chat))           # the same mark again: said once
        said = "the server first saw it 30 s after it was made" if age == 30.0 else ""
    unread = tablink.unread_marks(world.root, 0)
    line = checkup.tab_marks(SimpleNamespace(data_root=world.root), tablink.time.time())
    if said:
        assert len(unread) == 1 and unread[0]["chat"] == chat and said in unread[0]["why"], unread
        assert (line["status"], line["reason"]) == ("concern", "marks.unread") and said in line["evidence"]
    else:
        assert unread == [] and line["status"] == "ok"
    assert not world.meta(chat).get("terminal")


def test_a_pass_that_breaks_loses_neither_the_change_that_came_meanwhile_nor_the_chats_turn(tmp_path: Path, capture, monkeypatch):
    """The server's look for the first mark breaks (the disk, a permission) after the chat has
    prompted again and the watcher has reported it. The thread does not die with what waits behind
    it: the second mark is looked for and the chat is linked; the break is said; nothing is left
    that says the chat is being dealt with."""
    import time

    monkeypatch.setattr(tablink, "_unread", type(tablink._unread)(maxlen=50))
    with Server(tmp_path, capture, monkeypatch) as server:
        tab, chat = server.world.tab("ttab00001"), server.world.chat()
        time.sleep(tablink.PROGRAM_START_SLACK_S + 0.3)
        key = tablink.os.path.normcase(str(server.world.meta_path(chat)))

        def break_the_first(number: int) -> None:
            if number == 1:
                assert server.prompt(chat, tab)                                   # a new mark, written while the first is dealt with
                assert server.wait(lambda: tablink._settling.get(key) is True)    # the watcher reported it
                raise OSError(5, "Input/output error")

        server.before_settle = break_the_first
        assert server.prompt(chat, tab)
        assert server.wait(lambda: server.world.meta(chat).get("terminal") == tab), (server.world.meta(chat), server.settles)
        assert len(server.settles) == 2 and server.world.shown() == {tab: chat}
        assert server.wait(lambda: key not in tablink._settling)
        assert [row["why"] for row in tablink.unread_marks(server.root, 0)] == ["the look for it failed (OSError)"]


def test_no_thread_to_be_had_leaves_nothing_behind_and_the_next_change_starts_afresh(world: World, monkeypatch):
    """The machine is out of threads when the watcher reports a chat's mark. The watcher is not
    broken by it, it is said, and no note stays that the chat is being dealt with — the next
    change of its meta starts a thread and the mark is looked for. (A note left behind turned
    every later change into "already being dealt with", for good.)"""
    import threading
    import time

    monkeypatch.setattr(tablink, "_unread", type(tablink._unread)(maxlen=50))
    settled: list[Path] = []
    monkeypatch.setattr(tablink, "settle", lambda data_root, meta_path: settled.append(Path(meta_path)) or "")
    chat = world.chat()
    assert world.capture.TurnCapture(world.root, "alpha", chat).tab_mark()        # a real mark, the real time
    path = world.meta_path(chat)
    key = tablink.os.path.normcase(str(path))

    class NoThread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(tablink.threading, "Thread", NoThread)
    tablink.meta_changed(world.root, str(path))                                   # does not raise into the watcher
    assert key not in tablink._settling and settled == []
    assert [row["why"] for row in tablink.unread_marks(world.root, 0)] == ["no thread could be started to look for it (RuntimeError)"]
    monkeypatch.undo()
    monkeypatch.setattr(tablink, "settle", lambda data_root, meta_path: settled.append(Path(meta_path)) or "")
    tablink.meta_changed(world.root, str(path))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and (not settled or key in tablink._settling):
        time.sleep(0.05)
    assert settled == [path] and key not in tablink._settling


def test_screens_that_fail_slowly_are_said_though_the_mark_grows_old_before_the_last_look(world: World, monkeypatch):
    """Every read of the tab's screen fails and takes half a second: the mark is older than ten
    seconds before the looks run out, and the last look ends on "too old" without reading
    anything. The reads that did fail are still the reason, and Checkup says it. (The reason was
    forgotten with every new look: slow failures were green, fast ones red.)"""
    from subprocess import CompletedProcess
    from types import SimpleNamespace

    from backend import checkup

    monkeypatch.setattr(tablink, "_unread", type(tablink._unread)(maxlen=50))
    tab = "ttab00001"
    termlib.put(world.root, {"id": tab, "backend": "tmux", "kind": "shell", "project": "alpha"})
    program = hookshared.TAB_MARK_TOOLS[world.tool][1][0]
    monkeypatch.setattr(termlib, "tmux_path", lambda: "/usr/bin/tmux")
    monkeypatch.setattr(termlib, "tmux_panes", lambda data_root: {tab: {"fg": program, "activity": 0.0, "dead": False, "pid": "1"}})
    reads = []

    def slow_and_failing(*args, **kwargs):
        reads.append(world.now)
        world.now += 0.5
        return CompletedProcess(args, 1, "", "no server running")

    monkeypatch.setattr(termlib, "tmux_read", slow_and_failing)

    def pass_time(seconds: float) -> None:
        world.now += max(0.0, seconds)

    chat = world.chat()
    assert world.prompt(chat, None)
    made = world.now
    assert tablink.settle(world.root, world.meta_path(chat), now=lambda: world.now, sleep=pass_time, program=world.program) == ""
    assert reads and world.now - made > hookshared.TAB_MARK_S         # the mark did grow old before the looks ran out
    unread = tablink.unread_marks(world.root, 0)
    assert [row["why"] for row in unread] == [f"the screen of tab {tab} could not be read"]
    assert checkup.tab_marks(SimpleNamespace(data_root=world.root), tablink.time.time())["status"] == "concern"
