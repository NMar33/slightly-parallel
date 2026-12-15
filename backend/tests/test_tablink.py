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

    def shown(self) -> dict[str, str]:
        """Tab → agent, as every page reads it."""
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
    # A link by mark names the tab; it is not the proof a message needs to be typed into it.
    from backend import msgdeliver

    for tab, chat in zip(tabs, chats):
        assert msgdeliver.occupant_why(world.root, chat, world.programs[tab].pid)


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
