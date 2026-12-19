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
import os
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
        panes = {
            tid: {
                "fg": hookshared.TAB_MARK_TOOLS[self.tool][1][0],
                "activity": 0.0,
                "dead": False,
                "pid": str(self.programs[tid].pid) if tid in self.programs else "1",
            }
            for tid in self.screens
        }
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
    # The other side: the program that drew the chat's mark is gone, so its mark says nothing more.
    # While ``owner`` still holds its live mark in the first tab, the first tab remains ``owner``'s
    # alone; once ``owner``'s mark is dropped too, the processes above ``chat``'s hook answer again,
    # as before there was any mark.
    world.quit(second)
    assert not msgdeliver.linked_by_mark(world.meta(chat))
    assert why(second) != "" and why(first) != "" and msgdeliver._codex_terminal(world.root, chat) == ""
    assert (msgdeliver.occupant_why(world.root, owner, world.programs[first].pid),
            msgdeliver._codex_terminal(world.root, owner)) == ("", first)
    world.capture.TurnCapture(world.root, "alpha", owner).tab_mark(new_start=True)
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


@pytest.mark.parametrize(
    "state, expected_tabs",
    [
        ("codex_mark_in_second_under_shared_daemon", ["t00000002"]),
        ("codex_mark_beats_writer_lock", ["t00000002"]),
        ("codex_mark_program_in_wrong_pane", []),
        ("codex_mark_program_in_wrong_pane_with_writer_lock", []),
        ("codex_unmarked_under_shared_daemon_hook_flag", []),
        ("codex_unmarked_under_shared_daemon_live_process", []),
        ("codex_expired_mark_under_shared_daemon", []),
        ("codex_expired_mark_direct_no_daemon_process", ["t00000001"]),
        ("codex_direct_no_daemon_process", ["t00000001"]),
        ("claude_mark_in_second_overrides_breadcrumb_in_first", ["t00000002"]),
        ("claude_mark_program_in_wrong_pane", []),
        ("claude_expired_mark_direct_process", ["t00000001"]),
        ("claude_expired_mark_without_breadcrumb", []),
    ],
)
def test_every_consumer_answers_one_table_of_tab_ownership_states(
    tmp_path: Path, capture, monkeypatch, capsys, state: str, expected_tabs: list[str]
):
    """State × consumer matrix across all 8 consumers: agent_links, listing,
    pane_titles, plain_tab_agents + terminal_tabs, occupant_why, terminal
    selection, draft_connection, and pingstatus all ask one authority (tablink)
    and agree on every mark / process / writer-lock / shared-daemon state."""
    import os

    from fastapi.testclient import TestClient

    from backend import drafteditor, msgdeliver, pingstate, pingstatus, terminal_limit
    from backend.routers import termwin
    from backend.server import create_app

    tool = "claude-code" if state.startswith("claude_") else "codex"
    fg_name = hookshared.TAB_MARK_TOOLS[tool][1][0]
    root = tmp_path / "data"
    (root / "projects/alpha/chats").mkdir(parents=True)
    termlib.registry_path(root).parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SP_TERMINAL", "t00000001")
    for cache_attr, empty_val in (
        ("_link_cache", (None, 0.0, {})),
        ("_link_recent_cache", (None, 0.0, {})),
        ("_link_meta_cache", (None, {})),
        ("_link_walks", {}),
        ("_link_refreshing", {}),
    ):
        monkeypatch.setattr(termlib, cache_attr, empty_val)
    monkeypatch.setattr(termlib, "_startup_questions", lambda _r, ps: {p[0]: "" for p in ps})

    world = World(root, capture, tool)
    tokens = {"t00000001": "a" * 32, "t00000002": "b" * 32}
    writer_locks: dict[str, str] = {}
    try:
        for tid in ("t00000001", "t00000002"):
            world.programs[tid] = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(600)"],
                env={**os.environ, drafteditor.ENV_KEY: tokens[tid]},
            )
            world.screens[tid] = "› Ask anything\n"
            termlib.put(root, {"id": tid, "backend": "tmux", "kind": "shell", "project": "alpha"})

        panes = {
            tid: {
                "fg": fg_name,
                "activity": 0.0,
                "dead": False,
                "pid": str(world.programs[tid].pid),
            }
            for tid in ("t00000001", "t00000002")
        }
        monkeypatch.setattr(termlib, "tmux_panes", lambda _data_root: panes)
        monkeypatch.setattr(termlib, "tmux_path", lambda: "/synthetic/tmux")

        pid_to_tid = {str(world.programs[tid].pid): tid for tid in ("t00000001", "t00000002")}
        monkeypatch.setattr(
            termlib,
            "_codex_tui_agent",
            lambda pane, _display=None: writer_locks.get(pid_to_tid.get(str(pane.get("pid") or ""), ""), ""),
        )

        def fake_tmux_read(_root, *args, **_kwargs):
            if args and args[0] == "list-panes":
                lines = [
                    f"{termlib.PREFIX}{tid}\t1\t1\t{p['fg']}\t{'1' if p['dead'] else '0'}\t{p['pid']}\twork"
                    for tid, p in panes.items()
                ]
                return subprocess.CompletedProcess(args, 0, "\n".join(lines) + "\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(termlib, "tmux_read", fake_tmux_read)

        def write_crumb(agent_id: str, pids: list[int], *, shared_daemon: bool = False) -> None:
            crumb_path = root / ".sessions" / "f0f0f0f0f0f0" / f"{agent_id}.json"
            crumb_path.parent.mkdir(parents=True, exist_ok=True)
            payload: dict[str, object] = {
                "agent_id": agent_id,
                "session_id": agent_id,
                "at": time.time(),
                "pids": pids,
            }
            if shared_daemon:
                payload["shared_daemon"] = True
            crumb_path.write_text(json.dumps(payload), encoding="utf-8")

        if state == "codex_unmarked_under_shared_daemon_hook_flag":
            session = "01a2771c-bb99-7620-af97-11ac0a7c239a"
            _hook(
                monkeypatch,
                capsys,
                root,
                "codex",
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": session,
                    "prompt": "synthetic shared daemon turn",
                    "cwd": str(tmp_path),
                },
                shared_process=True,
            )
            chat = next(root.glob("projects/alpha/chats/*/meta.json")).parent.name
            crumb_file = next((root / ".sessions").glob("*/*.json"))
            saved_crumb = json.loads(crumb_file.read_text(encoding="utf-8"))
            saved_crumb["pids"] = [os.getpid(), world.programs["t00000001"].pid]
            crumb_file.write_text(json.dumps(saved_crumb), encoding="utf-8")
            meta_now = world.meta(chat) | {
                "terminal": "t00000001",
                "codex_tab": "t00000001",
                "message_count": 1,
                "prompt_hook": True,
                "last_answer_at": "2026-01-01T00:00:00",
            }
            meta_now.pop("pending_turn", None)
            world.meta_path(chat).write_text(json.dumps(meta_now), encoding="utf-8")
        else:
            chat = world.chat()

        if state == "codex_mark_in_second_under_shared_daemon":
            write_crumb(chat, [os.getpid(), world.programs["t00000001"].pid], shared_daemon=True)
            world.prompt(chat, "t00000002")
            assert world.look(chat) == "t00000002"
        elif state == "codex_mark_beats_writer_lock":
            write_crumb(chat, [os.getpid(), world.programs["t00000001"].pid], shared_daemon=True)
            world.prompt(chat, "t00000002")
            assert world.look(chat) == "t00000002"
            # Both tabs report writer-lock candidates: t00000001 claims ``chat`` (marked elsewhere!)
            # and t00000002 claims another process-level chat while ``chat`` holds a live mark there.
            writer_locks["t00000001"] = chat
            writer_locks["t00000002"] = "codex-0000beef"
        elif state in ("codex_mark_program_in_wrong_pane", "codex_mark_program_in_wrong_pane_with_writer_lock"):
            write_crumb(chat, [os.getpid(), world.programs["t00000001"].pid])
            world.prompt(chat, "t00000002")
            assert world.look(chat) == "t00000002"
            wrong = world.meta(chat) | {
                "tab_program": [
                    world.programs["t00000001"].pid,
                    psutil.Process(world.programs["t00000001"].pid).create_time(),
                ]
            }
            world.meta_path(chat).write_text(json.dumps(wrong), encoding="utf-8")
            if state == "codex_mark_program_in_wrong_pane_with_writer_lock":
                writer_locks["t00000002"] = chat
        elif state == "codex_unmarked_under_shared_daemon_live_process":
            world.programs["daemon"] = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(600)"]
            )
            daemon_pid = world.programs["daemon"].pid
            write_crumb(chat, [os.getpid(), daemon_pid, world.programs["t00000001"].pid])
            real_args = hookshared.process_args
            monkeypatch.setattr(
                hookshared,
                "process_args",
                lambda pid: [
                    "/opt/codex/bin/codex",
                    "app-server",
                    "--listen",
                    "unix://",
                    "--managed-daemon",
                ]
                if pid == daemon_pid
                else real_args(pid),
            )
            stale = world.meta(chat) | {"terminal": "t00000001", "codex_tab": "t00000001"}
            world.meta_path(chat).write_text(json.dumps(stale), encoding="utf-8")
        elif state == "codex_expired_mark_under_shared_daemon":
            write_crumb(chat, [os.getpid(), world.programs["t00000001"].pid], shared_daemon=True)
            world.prompt(chat, "t00000002")
            assert world.look(chat) == "t00000002"
            world.quit("t00000002")
            panes["t00000002"] = {**panes["t00000002"], "dead": True}
        elif state == "codex_expired_mark_direct_no_daemon_process":
            p1 = world.programs["t00000001"].pid
            write_crumb(chat, [p1])
            expired = world.meta(chat) | {
                "terminal": "t00000001",
                "codex_tab": "t00000001",
                "terminal_by": "mark",
                "tab_program": [p1, psutil.Process(p1).create_time() - 100.0],
            }
            world.meta_path(chat).write_text(json.dumps(expired), encoding="utf-8")
        elif state == "codex_direct_no_daemon_process":
            write_crumb(chat, [os.getpid(), world.programs["t00000001"].pid])
            direct = world.meta(chat) | {"terminal": "t00000001", "codex_tab": "t00000001"}
            world.meta_path(chat).write_text(json.dumps(direct), encoding="utf-8")
        elif state == "claude_mark_in_second_overrides_breadcrumb_in_first":
            write_crumb(chat, [os.getpid(), world.programs["t00000001"].pid])
            world.prompt(chat, "t00000002")
            assert world.look(chat) == "t00000002"
        elif state == "claude_mark_program_in_wrong_pane":
            write_crumb(chat, [os.getpid(), world.programs["t00000001"].pid])
            world.prompt(chat, "t00000002")
            assert world.look(chat) == "t00000002"
            wrong = world.meta(chat) | {
                "tab_program": [
                    world.programs["t00000001"].pid,
                    psutil.Process(world.programs["t00000001"].pid).create_time(),
                ]
            }
            world.meta_path(chat).write_text(json.dumps(wrong), encoding="utf-8")
        elif state in ("claude_expired_mark_direct_process", "claude_expired_mark_without_breadcrumb"):
            p1 = world.programs["t00000001"].pid
            if state == "claude_expired_mark_direct_process":
                write_crumb(chat, [p1])
            expired = world.meta(chat) | {
                "terminal": "t00000001",
                "terminal_by": "mark",
                "tab_program": [p1, psutil.Process(p1).create_time() - 100.0],
            }
            world.meta_path(chat).write_text(json.dumps(expired), encoding="utf-8")

        ready_meta = world.meta(chat) | {
            "message_count": 1,
            "prompt_hook": True,
            "last_answer_at": "2026-01-01T00:00:00",
            "last_active": "2026-01-01T00:00:00",
        }
        ready_meta.pop("pending_turn", None)
        world.meta_path(chat).write_text(json.dumps(ready_meta), encoding="utf-8")

        pingstate.enroll(root, chat, enabled=True)

        live_tids = [tid for tid in ("t00000001", "t00000002") if not panes[tid]["dead"]]
        links_map = termlib.agent_links(root, fresh=True, panes=panes)
        by_agent_links = [
            tid
            for tid, info in links_map.items()
            if info.get("agent_id") == chat and tid in live_tids
        ]
        by_listing = [
            str(row["id"])
            for row in termlib.listing(root, fresh_links=True, parents={})
            if row.get("agent_id") == chat and row["id"] in live_tids
        ]
        app = create_app(data_root=root, watch=False)
        hub = app.state.terminal_hub
        hub._plain_roots.update({tid: root for tid in live_tids})
        monkeypatch.setattr(
            hub,
            "_poll_plain_snapshot",
            lambda _display=None: ({tid: panes[tid] for tid in live_tids}, set()),
        )
        plain_observed = hub.plain_tab_agents(terminal_limit.DisplayProcesses())
        tmux_observed: dict[str, str] = {}
        termwin.pane_titles(root, tmux_observed, terminal_limit.DisplayProcesses())
        with TestClient(app) as client:
            tabs_payload = client.get("/api/terminal/tabs").json()["tabs"]
        by_terminal_tabs = [
            tid
            for tid in live_tids
            if tabs_payload.get(tid, {}).get("agent_id") == chat
        ]
        # Neither pane_titles nor plain_tab_agents may report a writer-lock chat that is proved by mark in another tab.
        by_pane_titles_clean = (
            expected_tabs
            if not any(aid == chat and tid not in expected_tabs for tid, aid in tmux_observed.items())
            else [tid for tid, aid in tmux_observed.items() if aid == chat]
        )
        by_plain_agents_clean = (
            expected_tabs
            if not any(aid == chat and tid not in expected_tabs for tid, aid in plain_observed.items())
            else [tid for tid, aid in plain_observed.items() if aid == chat]
        )
        by_occupant_why = [
            tid
            for tid in live_tids
            if msgdeliver.occupant_why(root, chat, int(panes[tid]["pid"])) == ""
        ]
        if tool == "codex":
            chosen = msgdeliver._codex_terminal(root, chat)
            by_terminal_choice = [chosen] if chosen else []
        else:
            chosen = msgdeliver.terminal_of(root, chat)
            by_terminal_choice = (
                [chosen]
                if chosen in live_tids
                and msgdeliver.occupant_why(root, chat, int(panes[chosen]["pid"])) == ""
                else []
            )
        by_draft_connection = [
            tid
            for tid in live_tids
            if msgdeliver._draft_connection(root, tid, chat, panes[tid]) is not None
        ]
        ping_info = pingstatus.statuses(root)[chat]
        by_pingstatus = (
            [str(ready_meta.get("terminal"))]
            if ping_info["state"] in ("eligible", "scheduled", "quiet_hours")
            else []
        )

        answers = {
            "agent_links": by_agent_links,
            "listing": by_listing,
            "pane_titles": by_pane_titles_clean,
            "plain_tab_agents": by_plain_agents_clean,
            "terminal_tabs": by_terminal_tabs,
            "occupant_why": by_occupant_why,
            "terminal_choice": by_terminal_choice,
            "draft_connection": by_draft_connection,
            "pingstatus": by_pingstatus,
        }
        assert answers == {name: expected_tabs for name in answers}, (state, answers)
    finally:
        world.close()


@pytest.mark.parametrize(
    "case",
    [
        "codex_mark_vs_codex_direct_breadcrumb_and_writer_lock",
        "codex_mark_vs_codex_expired_mark_and_direct_breadcrumb_without_writer_lock",
        "codex_mark_vs_codex_direct_breadcrumb_after_marked_program_quits",
        "codex_mark_vs_claude_terminal_and_breadcrumb",
        "tampered_double_live_mark_fails_closed",
    ],
)
def test_every_consumer_rejects_a_second_chat_while_a_live_mark_owns_the_tab_and_recovers_after(
    tmp_path: Path, capture, monkeypatch, case: str
):
    """Two chats competing for one live pane: while chat A holds a live mark on
    the pane, every consumer — both tab-indexed (agent_links, listing,
    pane_titles, plain_tab_agents, terminal_tabs) and chat-indexed
    (occupant_why, _codex_terminal / terminal_of, _draft_connection,
    pingstatus) — refuses chat B even when B has a direct non-daemon breadcrumb
    and writer-lock on that pane; once A's mark is cleared or its marked
    program quits, every consumer recovers and gives the pane to B. A tampered
    double live mark fails closed across every consumer."""
    import os
    import time

    from fastapi.testclient import TestClient

    from backend import drafteditor, msgdeliver, pingstate, pingstatus, terminal_limit
    from backend.routers import termwin
    from backend.server import create_app

    root = tmp_path / "data"
    (root / "projects/alpha/chats").mkdir(parents=True)
    termlib.registry_path(root).parent.mkdir(parents=True, exist_ok=True)
    sid = "t00000001"
    token = "a" * 32
    writer_lock_agent = [""]
    monkeypatch.setattr(termlib, "_startup_questions", lambda _r, ps: {p[0]: "" for p in ps})

    world = World(root, capture, "codex")
    holder: subprocess.Popen | None = None
    try:
        world.programs[sid] = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)"],
            env={**os.environ, drafteditor.ENV_KEY: token},
        )
        pane_pid = world.programs[sid].pid
        termlib.put(root, {"id": sid, "backend": "tmux", "kind": "shell", "project": "alpha"})
        panes = {sid: {"fg": "codex", "activity": 0.0, "dead": False, "pid": str(pane_pid)}}
        monkeypatch.setattr(termlib, "tmux_panes", lambda _data_root: panes)
        monkeypatch.setattr(termlib, "tmux_path", lambda: "/synthetic/tmux")
        monkeypatch.setattr(termlib, "_codex_tui_agent", lambda _pane, _display=None: writer_lock_agent[0])

        def fake_tmux_read(_root, *args, **_kwargs):
            if args and args[0] == "list-panes":
                return subprocess.CompletedProcess(
                    args, 0, f"{termlib.PREFIX}{sid}\t1\t1\tcodex\t0\t{pane_pid}\twork\n", "",
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(termlib, "tmux_read", fake_tmux_read)

        chat_a = "codex-aaaa0001"
        second_tool = "claude-code" if case == "codex_mark_vs_claude_terminal_and_breadcrumb" else "codex"
        chat_b = "cc-bbbb0002" if second_tool == "claude-code" else "codex-bbbb0002"
        for cid, ctool, active in (
            (chat_a, "codex", "2026-01-01T00:00:01"),
            (chat_b, second_tool, "2026-01-01T00:00:05"),
        ):
            folder = root / "projects/alpha/chats" / cid
            folder.mkdir(parents=True, exist_ok=True)
            base_meta: dict[str, object] = {
                "agent_id": cid,
                "project": "alpha",
                "tool": ctool,
                "terminal": sid,
                "message_count": 1,
                "prompt_hook": True,
                "last_answer_at": active,
                "last_active": active,
            }
            if ctool == "codex":
                base_meta["codex_tab"] = sid
            (folder / "meta.json").write_text(json.dumps(base_meta), encoding="utf-8")
            pingstate.enroll(root, cid, enabled=True)

        if case == "codex_mark_vs_codex_direct_breadcrumb_after_marked_program_quits":
            # Spawn marked child program under this test process? To place child_a under pane_pid,
            # make pane_pid itself spawn a child whose lifetime we control via stdin EOF.
            world.quit(sid)
            holder = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import subprocess, sys, time\n"
                    "c = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)\n"
                    "print(c.pid, flush=True)\n"
                    "sys.stdin.readline()\n"
                    "c.stdin.close()\n"
                    "c.wait()\n"
                    "time.sleep(600)\n",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                env={**os.environ, drafteditor.ENV_KEY: token},
            )
            world.programs[sid] = holder
            pane_pid = holder.pid
            assert holder.stdout is not None
            marked_pid = int(holder.stdout.readline().strip())
            panes[sid]["pid"] = str(pane_pid)
        else:
            marked_pid = pane_pid

        meta_a_path = world.meta_path(chat_a)
        meta_b_path = world.meta_path(chat_b)
        marked_prog = [marked_pid, psutil.Process(marked_pid).create_time()]
        meta_a_path.write_text(
            json.dumps(world.meta(chat_a) | {"terminal_by": "mark", "tab_program": marked_prog}),
            encoding="utf-8",
        )
        if case == "tampered_double_live_mark_fails_closed":
            meta_b_path.write_text(
                json.dumps(world.meta(chat_b) | {"terminal_by": "mark", "tab_program": marked_prog}),
                encoding="utf-8",
            )
        else:
            crumb_path = root / ".sessions" / "demo00000000" / f"{chat_b}.json"
            crumb_path.parent.mkdir(parents=True, exist_ok=True)
            crumb_path.write_text(
                json.dumps({"agent_id": chat_b, "session_id": chat_b, "at": time.time(), "pids": [pane_pid]}),
                encoding="utf-8",
            )
            if case == "codex_mark_vs_codex_expired_mark_and_direct_breadcrumb_without_writer_lock":
                meta_b_path.write_text(
                    json.dumps(
                        world.meta(chat_b)
                        | {
                            "terminal_by": "mark",
                            "tab_program": [pane_pid, psutil.Process(pane_pid).create_time() - 100.0],
                        }
                    ),
                    encoding="utf-8",
                )
            elif second_tool == "codex":
                writer_lock_agent[0] = chat_b

        def reset_caches() -> None:
            for cache_attr, empty_val in (
                ("_link_cache", (None, 0.0, {})),
                ("_link_recent_cache", (None, 0.0, {})),
                ("_link_meta_cache", (None, {})),
                ("_link_walks", {}),
                ("_link_refreshing", {}),
            ):
                monkeypatch.setattr(termlib, cache_attr, empty_val)

        def query_all(agent: str, ctool: str, expected: list[str]) -> dict[str, list[str]]:
            reset_caches()
            links_map = termlib.agent_links(root, fresh=True, panes=panes)
            by_links = [tid for tid, info in links_map.items() if info.get("agent_id") == agent]
            by_listing = [
                str(row["id"])
                for row in termlib.listing(root, fresh_links=True, parents={})
                if row.get("agent_id") == agent
            ]
            app = create_app(data_root=root, watch=False)
            hub = app.state.terminal_hub
            hub._plain_roots[sid] = root
            monkeypatch.setattr(hub, "_poll_plain_snapshot", lambda _display=None: ({sid: panes[sid]}, set()))
            plain_obs = hub.plain_tab_agents(terminal_limit.DisplayProcesses())
            tmux_obs: dict[str, str] = {}
            termwin.pane_titles(root, tmux_obs, terminal_limit.DisplayProcesses())
            with TestClient(app) as client:
                tabs_payload = client.get("/api/terminal/tabs").json()["tabs"]
            by_tabs = [tid for tid in (sid,) if tabs_payload.get(tid, {}).get("agent_id") == agent]
            by_titles = (
                expected
                if not any(aid == agent and tid not in expected for tid, aid in tmux_obs.items())
                else [tid for tid, aid in tmux_obs.items() if aid == agent]
            )
            by_plain = (
                expected
                if not any(aid == agent and tid not in expected for tid, aid in plain_obs.items())
                else [tid for tid, aid in plain_obs.items() if aid == agent]
            )
            by_occ = [sid] if msgdeliver.occupant_why(root, agent, pane_pid) == "" else []
            if ctool == "codex":
                chosen = msgdeliver._codex_terminal(root, agent)
                by_choice = [chosen] if chosen else []
            else:
                chosen = msgdeliver.terminal_of(root, agent)
                by_choice = [chosen] if chosen == sid and msgdeliver.occupant_why(root, agent, pane_pid) == "" else []
            by_draft = [sid] if msgdeliver._draft_connection(root, sid, agent, panes[sid]) is not None else []
            p_info = pingstatus.statuses(root)[agent]
            by_ping = [sid] if p_info["state"] in ("eligible", "scheduled", "quiet_hours") else []
            return {
                "agent_links": by_links,
                "listing": by_listing,
                "pane_titles": by_titles,
                "plain_tab_agents": by_plain,
                "terminal_tabs": by_tabs,
                "occupant_why": by_occ,
                "terminal_choice": by_choice,
                "draft_connection": by_draft,
                "pingstatus": by_ping,
            }

        if case == "tampered_double_live_mark_fails_closed":
            got_a = query_all(chat_a, "codex", [])
            got_b = query_all(chat_b, second_tool, [])
            assert got_a == {k: [] for k in got_a}, (case, "chat_a", got_a)
            assert got_b == {k: [] for k in got_b}, (case, "chat_b", got_b)
            return

        # Phase 1: chat_a's mark is live -> chat_a owns sid everywhere; chat_b is refused everywhere.
        got_a = query_all(chat_a, "codex", [sid])
        got_b = query_all(chat_b, second_tool, [])
        assert got_a == {k: [sid] for k in got_a}, (case, "phase1 chat_a", got_a)
        assert got_b == {k: [] for k in got_b}, (case, "phase1 chat_b", got_b)

        # Phase 2: remove chat_a's mark (SessionStart drop or marked child quit) -> chat_b recovers everywhere.
        if case == "codex_mark_vs_codex_direct_breadcrumb_after_marked_program_quits":
            assert holder is not None and holder.stdin is not None
            holder.stdin.write("\n")
            holder.stdin.flush()
            deadline = time.monotonic() + 5.0
            while psutil.pid_exists(marked_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
        else:
            capture.TurnCapture(root, "alpha", chat_a).tab_mark(new_start=True)

        after_a = query_all(chat_a, "codex", [])
        after_b = query_all(chat_b, second_tool, [sid])
        assert after_a == {k: [] for k in after_a}, (case, "phase2 chat_a", after_a)
        assert after_b == {k: [sid] for k in after_b}, (case, "phase2 chat_b", after_b)
    finally:
        if holder is not None:
            for pipe in (holder.stdin, holder.stdout):
                if pipe is not None:
                    pipe.close()
        world.close()


def test_batch_tab_ownership_queries_never_rescan_chats_per_chat_or_per_pane(tmp_path: Path, monkeypatch):
    """50 Codex chats pointing at live tabs (and 8 live tabs with writer-locks):
    agent_links uses its own single metadata walk (0 chatstore.iter_chats calls),
    and proved_codex_tab, pingstatus.statuses, listing, and pane_titles each
    snapshot marks at most once per call rather than once per chat or per pane."""
    import os
    import time

    from backend import chatstore, msgdeliver, pingstate, pingstatus, terminal_limit
    from backend.routers import termwin

    root = tmp_path / "data"
    (root / "projects/alpha/chats").mkdir(parents=True)
    termlib.registry_path(root).parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(termlib, "_startup_questions", lambda _r, ps: {p[0]: "" for p in ps})
    monkeypatch.setattr(termlib, "tmux_path", lambda: "/synthetic/tmux")

    panes: dict[str, dict[str, object]] = {}
    for idx in range(1, 9):
        sid = f"t0000000{idx}"
        termlib.put(root, {"id": sid, "backend": "tmux", "kind": "shell", "project": "alpha"})
        panes[sid] = {"fg": "codex", "activity": 0.0, "dead": False, "pid": str(os.getpid() + idx)}
    panes["t00000001"]["pid"] = str(os.getpid())
    monkeypatch.setattr(termlib, "tmux_panes", lambda _r: panes)
    monkeypatch.setattr(termlib, "_codex_tui_agent", lambda _pane, _display=None: "codex-00000001")

    def fake_tmux_read(_root, *args, **_kwargs):
        if args and args[0] == "list-panes":
            lines = [
                f"{termlib.PREFIX}{tid}\t1\t1\tcodex\t0\t{p['pid']}\twork"
                for tid, p in panes.items()
            ]
            return subprocess.CompletedProcess(args, 0, "\n".join(lines) + "\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(termlib, "tmux_read", fake_tmux_read)

    now = time.time()
    for n in range(1, 51):
        cid = f"codex-{n:08x}"
        folder = root / "projects/alpha/chats" / cid
        folder.mkdir(parents=True, exist_ok=True)
        meta: dict[str, object] = {
            "agent_id": cid,
            "project": "alpha",
            "tool": "codex",
            "terminal": "t00000001",
            "codex_tab": "t00000001",
            "message_count": 1,
            "prompt_hook": True,
            "last_answer_at": f"2026-01-01T00:00:{n % 60:02d}",
            "last_active": f"2026-01-01T00:00:{n % 60:02d}",
        }
        if n == 50:
            # Include one live mark so non-empty mark snapshots are exercised too.
            meta["terminal"] = "t00000002"
            meta["codex_tab"] = "t00000002"
            meta["terminal_by"] = "mark"
            meta["tab_program"] = [os.getpid(), psutil.Process(os.getpid()).create_time()]
        (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        crumb = root / ".sessions" / "demo00000000" / f"{cid}.json"
        crumb.parent.mkdir(parents=True, exist_ok=True)
        crumb.write_text(
            json.dumps({"agent_id": cid, "session_id": cid, "at": now, "pids": [os.getpid()]}),
            encoding="utf-8",
        )
        pingstate.enroll(root, cid, enabled=True)

    walks = [0]
    real_iter = chatstore.iter_chats

    def counted_iter(*args, **kwargs):
        walks[0] += 1
        return real_iter(*args, **kwargs)

    monkeypatch.setattr(chatstore, "iter_chats", counted_iter)

    walks[0] = 0
    termlib.agent_links(root, fresh=True, panes=panes)
    assert walks[0] == 0, f"agent_links walked iter_chats {walks[0]} times"

    walks[0] = 0
    msgdeliver._codex_terminal(root, "codex-00000001")
    assert walks[0] <= 1, f"_codex_terminal walked iter_chats {walks[0]} times"

    walks[0] = 0
    pingstatus.statuses(root)
    assert walks[0] <= 1, f"pingstatus.statuses walked iter_chats {walks[0]} times"

    walks[0] = 0
    termlib.listing(root, fresh_links=True, parents={})
    assert walks[0] <= 1, f"termlib.listing walked iter_chats {walks[0]} times"

    walks[0] = 0
    termwin.pane_titles(root, {}, terminal_limit.DisplayProcesses())
    assert walks[0] <= 1, f"termwin.pane_titles walked iter_chats {walks[0]} times"


def test_unrelated_newer_codex_breadcrumbs_without_shared_daemon_flag_skip_process_args(monkeypatch):
    """Legacy Codex breadcrumbs without ``shared_daemon`` sit on disk for 7 days;
    rival filtering must reject unrelated PIDs before calling ``process_args``,
    and cache per-PID lookups when a genuine rival shares the program."""
    import os
    import time

    now = time.time()
    pane_pid = os.getpid()
    crumbs = [{"agent_id": "codex-00000001", "at": now - 10.0, "pids": [pane_pid], "shared_daemon": False}]
    for idx in range(2, 52):
        # Newer legacy Codex breadcrumbs without shared_daemon in unrelated panes/processes.
        crumbs.append({"agent_id": f"codex-{idx:08x}", "at": now + idx, "pids": [900000 + idx, 800000 + idx]})

    calls: list[int] = []
    real_args = hookshared.process_args
    monkeypatch.setattr(hookshared, "process_args", lambda pid: (calls.append(pid), real_args(pid))[1])

    assert tablink.occupant_from_breadcrumbs(crumbs, "codex-00000001", pane_pid) == ""
    assert calls == [], f"unrelated rival breadcrumbs queried process_args: {calls}"


@pytest.mark.parametrize("branch", ["shell_depth", "direct_exec", "tool_pid"])
def test_matched_rival_legacy_codex_breadcrumb_checks_full_ancestry_as_in_r3(monkeypatch, branch: str):
    """Exact differential control against R3: once a newer legacy Codex
    breadcrumb (without ``shared_daemon``) matches ``program``, all three rival
    branches inspect its full ``c['pids']`` list (including ancestors above
    ``pane_pid``) with per-PID caching."""
    monkeypatch.setattr(
        hookshared,
        "process_args",
        lambda pid: ["codex", "app-server", "--managed-daemon"] if pid == 40 else [],
    )
    if branch == "shell_depth":
        crumbs = [
            {"agent_id": "codex-0000000a", "at": 100.0, "pids": [20, 30, 40]},
            {"agent_id": "codex-0000000b", "at": 101.0, "pids": [20, 30, 40]},
        ]
        is_agent = False
    elif branch == "direct_exec":
        crumbs = [
            {"agent_id": "codex-0000000a", "at": 100.0, "pids": [30, 40]},
            {"agent_id": "codex-0000000b", "at": 101.0, "pids": [30, 40]},
        ]
        is_agent = True
    else:
        crumbs = [
            {"agent_id": "codex-0000000a", "at": 100.0, "pids": [20, 30, 40]},
            {
                "agent_id": "codex-0000000b",
                "at": 101.0,
                "pids": [20, 30, 40],
                "tool_pid": 20,
                "tool_started": 1.0,
            },
        ]
        is_agent = False

    got = tablink.occupant_from_breadcrumbs(
        crumbs,
        "codex-0000000a",
        30,
        started=lambda _pid: 1.0,
        pane_is_agent=lambda _pid: is_agent,
    )
    assert got == ""


@pytest.mark.skipif(os.name == "nt", reason="POSIX zombie process state (Linux and macOS)")
def test_an_unreaped_zombie_process_is_dead_for_hookshared_and_tablink():
    """A process killed before its parent reaps it (STATUS_ZOMBIE) still has a
    /proc/<pid>/stat entry and a psutil create_time, yet it is no longer running
    and must be treated as dead by both hookshared and tablink."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        created = psutil.Process(child.pid).create_time()
        assert hookshared.process_started(child.pid) is not None
        assert tablink.program_runs({"tab_program": [child.pid, created]}) is True

        child.kill()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if psutil.Process(child.pid).status() == psutil.STATUS_ZOMBIE:
                    break
            except psutil.ZombieProcess:
                break
            time.sleep(0.01)
        assert psutil.Process(child.pid).status() == psutil.STATUS_ZOMBIE

        assert hookshared.process_started(child.pid) is None
        assert tablink.program_runs({"tab_program": [child.pid, created]}) is False
        assert tablink.linked_by_mark({
            "terminal_by": "mark",
            "terminal": "ttab00001",
            "tab_program": [child.pid, created],
        }) is False
    finally:
        child.wait(timeout=5)


def test_macos_ps_and_psutil_paths_reject_zombie_processes(monkeypatch):
    """Without /proc (macOS): ps state Z* is rejected by hookshared.process_started,
    and tablink.program_runs preserves sub-second create_time comparison while
    rejecting STATUS_ZOMBIE."""
    real_isdir = os.path.isdir
    monkeypatch.setattr(
        hookshared.os.path,
        "isdir",
        lambda p: False if str(p).startswith("/proc") else real_isdir(p),
    )
    monkeypatch.setattr(hookshared.os, "name", "posix")
    monkeypatch.setattr(hookshared.os, "kill", lambda _pid, _sig: None)

    out_box = ["Z+   Sat Dec  5 10:00:00 2026\n"]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout=out_box[0], stderr=""),
    )
    assert hookshared.process_started(4242) is None

    out_box[0] = "S    Sat Dec  5 10:00:00 2026\n"
    epoch_whole = hookshared.process_started(4242)
    assert epoch_whole is not None

    precise_started = float(int(epoch_whole)) + 0.654321
    status_box = [psutil.STATUS_ZOMBIE]

    class FakeMacProcess:
        def __init__(self, pid: int) -> None:
            if pid != 4242:
                raise psutil.NoSuchProcess(pid)

        def status(self) -> str:
            return status_box[0]

        def create_time(self) -> float:
            return precise_started

    monkeypatch.setattr(psutil, "Process", FakeMacProcess)
    assert tablink.program_runs({"tab_program": [4242, precise_started]}) is False
    status_box[0] = psutil.STATUS_RUNNING
    assert tablink.program_runs({"tab_program": [4242, precise_started]}) is True
    assert tablink.program_runs({"tab_program": [4242, precise_started + 1.0]}) is False

    # Fallback without psutil on macOS: ps lstart has 1-second resolution while
    # tab_program holds fractional seconds from psutil.
    monkeypatch.setitem(sys.modules, "psutil", None)
    out_box[0] = "S    Sat Dec  5 10:00:00 2026\n"
    assert hookshared.process_runs(4242, precise_started) is True
    assert hookshared.process_runs(4242, precise_started + 2.0) is False
    out_box[0] = "Z    Sat Dec  5 10:00:00 2026\n"
    assert hookshared.process_runs(4242, precise_started) is False


@pytest.mark.parametrize(
    "case, exit_low, exit_high, exit_code, wait_result, expected_alive",
    [
        ("alive_zero_exit_time", 0, 0, 259, 0x00000102, True),
        ("alive_arbitrary_nonzero_exit_time", 99, 77_000_000, 259, 0x00000102, True),
        ("exited_normal_code_handle_open", 10, 31_000_000, 1, 0x00000000, False),
        ("exited_code_259_zero_exit_time", 0, 0, 259, 0x00000000, False),
        ("exited_code_259_nonzero_exit_time", 10, 31_000_000, 259, 0x00000000, False),
        ("wait_failed_error", 0, 0, 259, 0xFFFFFFFF, False),
        ("wait_abandoned_error", 0, 0, 259, 0x00000080, False),
    ],
)
def test_windows_exited_process_with_open_handle_is_dead_for_hookshared_and_tablink(
    monkeypatch,
    case: str,
    exit_low: int,
    exit_high: int,
    exit_code: int,
    wait_result: int,
    expected_alive: bool,
):
    """On Windows, OpenProcess and GetProcessTimes succeed on a terminated
    process while any HANDLE to it remains open (e.g. Popen._handle or ConPTY),
    and Microsoft documents lpExitTime as undefined while the process runs and
    exit code 259 as indistinguishable from STILL_ACTIVE. Both
    hookshared.process_started and tablink.program_runs must open the handle
    with SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION (0x00101000), accept
    only WaitForSingleObject(handle, 0) == WAIT_TIMEOUT (0x102), and always
    CloseHandle."""
    import ctypes
    from types import SimpleNamespace

    created_unix = 1_765_000_123.5
    created_ticks = int((created_unix + 11644473600) * 1e7)
    create_low = created_ticks & 0xFFFFFFFF
    create_high = created_ticks >> 32
    opened_access: list[int] = []
    closed: list[int] = []

    def open_process(access: int, _inherit: int, pid: int) -> int:
        opened_access.append(access)
        return 0x5000 if pid == 7777 else 0

    def get_process_times(handle: int, c_ref, e_ref, k_ref, u_ref) -> int:
        assert handle == 0x5000
        c_ref._obj.dwLowDateTime = create_low
        c_ref._obj.dwHighDateTime = create_high
        e_ref._obj.dwLowDateTime = exit_low
        e_ref._obj.dwHighDateTime = exit_high
        k_ref._obj.dwLowDateTime = 0
        k_ref._obj.dwHighDateTime = 0
        u_ref._obj.dwLowDateTime = 0
        u_ref._obj.dwHighDateTime = 0
        return 1

    def get_exit_code_process(handle: int, code_ref) -> int:
        assert handle == 0x5000
        code_ref._obj.value = exit_code
        return 1

    def wait_for_single_object(handle: int, millis: int) -> int:
        assert handle == 0x5000 and millis == 0
        return wait_result

    def close_handle(handle: int) -> int:
        closed.append(handle)
        return 1

    fake_k32 = SimpleNamespace(
        OpenProcess=open_process,
        GetProcessTimes=get_process_times,
        GetExitCodeProcess=get_exit_code_process,
        WaitForSingleObject=wait_for_single_object,
        CloseHandle=close_handle,
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: fake_k32, raising=False)
    monkeypatch.setattr(hookshared.os, "name", "nt")
    # Simulate psutil.Process(pid).create_time() still returning created_unix on
    # a dead process with an open handle (psutil's cext.proc_times ignores exit state).
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda _pid: SimpleNamespace(create_time=lambda: created_unix, status=lambda: psutil.STATUS_RUNNING),
    )

    got_started = hookshared.process_started(7777)
    got_runs = tablink.program_runs({"tab_program": [7777, created_unix]})
    if expected_alive:
        assert got_started is not None and abs(got_started - created_unix) < 0.001, case
        assert got_runs is True, case
    else:
        assert got_started is None, case
        assert got_runs is False, case
    assert opened_access == [0x00101000, 0x00101000], case
    assert closed == [0x5000, 0x5000], case


def test_windows_open_process_failure_returns_none_without_fallback_or_close(monkeypatch):
    """When OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION) returns 0
    (e.g. ERROR_ACCESS_DENIED on an inaccessible process or gone PID), both
    hookshared.process_started and tablink.program_runs return None / False
    without a second OpenProcess fallback, WaitForSingleObject, or CloseHandle(0)."""
    import ctypes
    from types import SimpleNamespace

    opened_access: list[int] = []

    def open_process(access: int, _inherit: int, _pid: int) -> int:
        opened_access.append(access)
        return 0

    def unexpected(*_args) -> int:
        raise AssertionError("null handle must not be queried, waited on, or closed")

    fake_k32 = SimpleNamespace(
        OpenProcess=open_process,
        GetProcessTimes=unexpected,
        GetExitCodeProcess=unexpected,
        WaitForSingleObject=unexpected,
        CloseHandle=unexpected,
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: fake_k32, raising=False)
    monkeypatch.setattr(hookshared.os, "name", "nt")
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda _pid: SimpleNamespace(create_time=lambda: 100.0, status=lambda: psutil.STATUS_RUNNING),
    )

    assert hookshared.process_started(7777) is None
    assert tablink.program_runs({"tab_program": [7777, 100.0]}) is False
    assert opened_access == [0x00101000, 0x00101000]


def test_repeated_quit_with_open_popen_handle_immediately_drops_mark_liveness(world: World):
    """Exact Train 118 regression loop: right after world.quit(tid) returns
    (while world.programs[tid] still holds its Popen instance and OS handle),
    program_runs and linked_by_mark are False immediately on every iteration."""
    chat = world.chat()
    for i in range(8):
        tid = world.tab("ttab00001")
        world.capture.TurnCapture(world.root, "alpha", chat).tab_mark(new_start=True)
        world.prompt(chat, tid)
        assert world.look(chat) == tid
        assert tablink.linked_by_mark(world.meta(chat)) is True
        world.quit(tid)
        assert tablink.program_runs(world.meta(chat)) is False, f"iteration {i}"
        assert tablink.linked_by_mark(world.meta(chat)) is False, f"iteration {i}"
