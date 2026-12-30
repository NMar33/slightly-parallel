"""Only the display routes can reuse a process table within one request."""
import builtins
import io
import os
import re
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

import psutil
import pytest

from backend import hookshared, request_profile, stall, terminal_limit, termlib, ultralog
from backend.routers import terminal
from tests.test_request_profile import PROFILE


THREAD = "01876543-2100-7000-abcd-123412345678"
OWNER = "codex-12345678"
SHELL = 100_000_000
WINDOW = 100_001_000


@dataclass
class ProcessState:
    parent: int
    birth: float
    name: str
    group: int


class ProcessFixture:
    def __init__(self, monkeypatch, platform, count):
        self.rows = {}
        self.panes = {}
        self.processes = {}
        self.count = 0
        self.group_reads = 0
        self.on_open = None
        self.windows = platform == "windows"
        for i in range(count):
            node = WINDOW + 3 * i
            worker = node + 1
            parent = node if not self.windows else node + 2
            self.processes[node] = ProcessState(SHELL, 1, "node", node)
            self.processes[worker] = ProcessState(parent, 3, "codex", node)
            if self.windows:
                self.processes[parent] = ProcessState(node, 2, "console", node)
            self.add(f"t{i + 1:08x}", node, "node")
        self.processes[SHELL] = ProcessState(0, 1, "sh", SHELL)
        self.add("t00000000", SHELL, "bash")

        original_os = termlib.os
        original_file = Path.is_file
        original_output = termlib.subprocess.check_output

        class MockOS:
            name = "nt" if self.windows else "posix"

            def __getattr__(_, name):
                return getattr(original_os, name)

            def getpgid(_, pid):
                return self.processes[pid].group

        def mock_file(path):
            if path.name == "stat" and str(path).startswith("/proc/"):
                return False  # macOS's per-process ps fallback
            return original_file(path)

        def output(args, *rest, **kwargs):
            if args[:3] == ["ps", "-o", "tpgid="]:
                self.group_reads += 1
                return str(self.processes[int(args[-1])].group)
            return original_output(args, *rest, **kwargs)

        monkeypatch.setattr(termlib, "os", MockOS())
        monkeypatch.setattr(termlib, "WINDOWS", self.windows)
        monkeypatch.setattr(Path, "is_file", mock_file)
        monkeypatch.setattr(termlib.subprocess, "check_output", output)
        monkeypatch.setattr(psutil, "Process", self.process)
        monkeypatch.setattr(psutil, "_ppid_map", self.parents)
        monkeypatch.setattr(termlib, "rows", lambda *_: list(self.rows.values()))
        monkeypatch.setattr(termlib, "agent_links", lambda *args, **kwargs: {})
        monkeypatch.setattr(termlib, "tmux_path", lambda: "/synthetic/tmux")
        monkeypatch.setattr(termlib, "tmux_read", self.tmux_read)
        monkeypatch.setattr(termlib, "tmux_panes", lambda _: self.panes)
        monkeypatch.setattr(termlib, "_startup_questions", lambda _, panes: {pane[0]: "" for pane in panes})

    def add(self, sid, pid, fg):
        self.rows[sid] = {"id": sid, "backend": "tmux", "project": "ALPHA"}
        self.panes[sid] = {"pid": pid, "fg": fg, "dead": False, "activity": 0}

    def parents(self):
        self.count += 1
        return {pid: state.parent for pid, state in self.processes.items()}

    def process(self, pid):
        if pid not in self.processes:
            raise psutil.NoSuchProcess(pid)
        return FakeProcess(self, pid)

    def tmux_read(self, root, *args):
        lines = [f"{termlib.PREFIX}{sid}\t1\t1\t{row['fg']}\t0\t{row['pid']}\tSynthetic tab"
                 for sid, row in self.panes.items()]
        return SimpleNamespace(stdout="\n".join(lines), returncode=0)


class FakeProcess:
    def __init__(self, fixture, pid):
        self.fixture = fixture
        self.pid = pid
        self.observed = fixture.processes[pid]

    def create_time(self):
        return self.observed.birth

    def is_running(self):
        return self.fixture.processes.get(self.pid) is self.observed

    def ppid(self):
        assert not self.fixture.windows, "Windows ppid would read the entire process table"
        return self.fixture.processes[self.pid].parent

    def exe(self):
        return self.fixture.processes[self.pid].name

    def children(self, recursive=False):
        parents = self.fixture.parents()
        frontier = [self.pid]
        children = []
        while frontier:
            parent = frontier.pop()
            pids = [pid for pid, ppid in parents.items() if ppid == parent]
            children.extend(self.fixture.process(pid) for pid in pids)
            if recursive:
                frontier.extend(pids)
        return children

    def cmdline(self):
        return [self.exe()]

    def open_files(self):
        if self.fixture.on_open:
            self.fixture.on_open(self.pid)
        return [SimpleNamespace(path=f"/synthetic/thread-writer-locks/{THREAD}.lock")]


@pytest.mark.parametrize("route", ["tabs", "sessions"])
@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_display_reads_one_process_map(client, monkeypatch, route, platform):
    fixture = ProcessFixture(monkeypatch, platform, count=9)
    response = client.get(f"/api/terminal/{route}")
    response.raise_for_status()
    payload = response.json()
    rows = payload["tabs"] if route == "tabs" else {row["id"]: row for row in payload["sessions"]}
    assert {row["agent_id"] for sid, row in rows.items() if sid != "t00000000"} == {OWNER}
    if route == "sessions":
        assert rows["t00000000"]["idle_shell"] is False
    assert fixture.count == 1


@pytest.mark.parametrize("route", ["tabs", "sessions"])
def test_a_display_names_its_walks_as_stages(client, monkeypatch, tmp_path, route):
    real_links = termlib.agent_links
    fixture = ProcessFixture(monkeypatch, "macos", count=3)
    monkeypatch.setattr(termlib, "agent_links", real_links)
    monkeypatch.setattr(termlib, "_scan_agent_links", lambda *_: ({}, {}))
    monkeypatch.setattr(terminal, "PLAIN_POLL_CACHE_S", 0)
    monkeypatch.setattr(request_profile, "FOLD_BELOW_MS", 0)
    path = f"/api/terminal/{route}"
    unarchived = client.get(path)
    unarchived.raise_for_status()
    for name in ("_link_cache", "_link_recent_cache"):
        monkeypatch.setattr(termlib, name, (None, 0.0, {}))
    with ultralog.Recorder(tmp_path / "archive") as recorder, ultralog.configured(recorder):
        answers = [client.get(path)]
        kept_root, _, kept = termlib._link_cache
        monkeypatch.setattr(termlib, "_link_cache", (kept_root, float("inf"), kept))    # however long the first one took
        answers.append(client.get(path))
    assert [answer.json() for answer in answers] == [unarchived.json()] * 2
    found = list(ultralog.read(tmp_path / "archive"))
    asked = [row for row in found if row["kind"] == "request" and row["route"] == path]
    named = [[row["owner"].partition(":")[2] for row in found if row.get("work_kind") == "stage" and row["root_work"] == one["work"]] for one in asked]
    walks = ["_codex_writer"] * 3 + ["_process_parents"]        # a pane that may run Codex each, and one read of the table for all
    assert [sorted(names) for names in named] == [sorted([*walks, "agent_links"]), sorted(walks)]
    assert fixture.count == 3
    assert not any({"worker", "pid_walk", "agent_links_ms", "rebuild_stages"} & row.keys() for row in asked)
    # What a request's record says of the request does not depend on what it walked.
    assert len(asked) == 2 and all(PROFILE <= row.keys() for row in asked)


@pytest.mark.parametrize("route", ["tabs", "sessions"])
@pytest.mark.parametrize("backend", ["tmux", "plain"])
def test_windows_display_does_not_rescan_after_process_map_failure(client, monkeypatch, route, backend):
    fixture = ProcessFixture(monkeypatch, "windows", count=3)
    foreground_calls = []

    if backend == "plain":
        def foreground(children):
            foreground_calls.append(children)
            return "powershell"

        plain = {}
        for sid, row in fixture.rows.items():
            row["backend"] = "plain"
            plain[sid] = SimpleNamespace(pid=fixture.panes[sid]["pid"], last_output=0, closed=False,
                                         alive=lambda: True, foreground=foreground, display_starting_until=0,
                                         close=lambda: None)
        monkeypatch.setattr(client.app.state.terminal_hub, "sessions", plain)

    def snapshot():
        parents = fixture.parents()
        if fixture.count == 1:
            raise OSError("temporary process table failure")
        return parents

    monkeypatch.setattr(psutil, "_ppid_map", snapshot)
    monkeypatch.setattr(psutil, "process_iter", lambda: [psutil.Process(pid) for pid in fixture.processes])
    monkeypatch.setattr(FakeProcess, "ppid", lambda self: psutil._ppid_map()[self.pid])

    response = client.get(f"/api/terminal/{route}")
    response.raise_for_status()
    assert fixture.count == 1
    payload = response.json()
    rows = payload["tabs"] if route == "tabs" else {row["id"]: row for row in payload["sessions"]}
    assert all(row["agent_id"] == "" for row in rows.values())
    assert not foreground_calls
    if route == "sessions":
        assert rows["t00000000"]["idle_shell"] is False
        if backend == "plain":
            assert all(row["program"] == "" for row in rows.values())


@pytest.mark.parametrize("change", ["reuse", "reparent"])
def test_display_rechecks_the_identified_process_after_reading_its_writer_lock(client, monkeypatch, change):
    fixture = ProcessFixture(monkeypatch, "macos", count=1)

    def change_process(pid):
        state = fixture.processes[pid]
        if change == "reuse":
            fixture.processes[pid] = ProcessState(state.parent, state.birth + 1, state.name, state.group)
        else:
            state.parent = SHELL

    fixture.on_open = change_process
    response = client.get("/api/terminal/tabs")
    response.raise_for_status()
    assert response.json()["tabs"]["t00000001"]["agent_id"] == ""


@pytest.mark.parametrize("route", ["tabs", "sessions"])
def test_windows_plain_display_reuses_foreground_snapshot_for_agent_ownership(client, monkeypatch, route):
    fixture = ProcessFixture(monkeypatch, "windows", count=9)
    supplied = []

    def foreground(children):
        supplied.append(children)
        return "node"

    plain = {}
    for sid, row in fixture.rows.items():
        pane = fixture.panes[sid]
        if pane["fg"] == "bash":
            row["asleep"] = True
            continue
        row["backend"] = "plain"
        plain[sid] = SimpleNamespace(pid=pane["pid"], last_output=0, closed=False, alive=lambda: True,
                                     foreground=foreground, display_starting_until=0, close=lambda: None)
    monkeypatch.setattr(client.app.state.terminal_hub, "sessions", plain)

    response = client.get(f"/api/terminal/{route}")
    response.raise_for_status()
    payload = response.json()
    rows = payload["tabs"] if route == "tabs" else {row["id"]: row for row in payload["sessions"]}
    assert {row["agent_id"] for sid, row in rows.items() if sid in plain} == {OWNER}
    assert len(supplied) == 9
    assert all(snapshot is supplied[0] for snapshot in supplied)
    assert fixture.count == 1


def test_fresh_listing_still_reads_each_process_tree(client, monkeypatch):
    fixture = ProcessFixture(monkeypatch, "macos", count=3)
    response = client.get("/api/terminal/sessions", params={"fresh": "1"})
    response.raise_for_status()
    assert {row["agent_id"] for row in response.json()["sessions"] if row["id"] != "t00000000"} == {OWNER}
    assert fixture.count == 4


linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
HZ = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
TABS, UNDER = 30, 5
FIRST = 200_000_000     # above any number the kernel gives


@dataclass
class ProcRow:
    parent: int
    ticks: int
    group: int
    front: int
    name: str = "work"
    denied: bool = False


class ProcFiles:
    """Invented processes behind /proc/<pid>/stat, and every opening of such a file by this thread."""

    def __init__(self, monkeypatch, tabs=TABS):
        self.now = time.time()
        self.boot = int(self.now) - 100_000
        self.opened = Counter()
        self.on_open_files: Callable[[], None] | None = None
        self.table: dict[int, int] | None = None           # what ps said, when it differs from the files
        self.rows = {FIRST - 1: ProcRow(1, self.ticks(-9000), FIRST - 1, FIRST - 1, "stranger")}
        self.tabs = {}
        for i in range(tabs):
            root = FIRST + 10 * i
            sid = f"t{i + 1:07x}"
            front = root + 1
            self.tabs[sid] = root
            self.rows[root] = ProcRow(1, self.ticks(-9000), root, front, "bash")
            self.rows[front] = ProcRow(root, self.ticks(-8000), front, front, "node")
            self.rows[root + 2] = ProcRow(front, self.ticks(-7999), front, front, "codex" if i == 0 else "mcp) (server")
            for n in range(3, UNDER + 1):
                self.rows[root + n] = ProcRow(root + n - 1, self.ticks(-7000), front, front)
        self.links = {}
        me, real_open, real_file, real_group = threading.get_ident(), builtins.open, Path.is_file, os.getpgid

        def opened(file, mode="r", *args, **kwargs):
            asked = re.fullmatch(r"/proc/(?:(\d+)/)?stat", str(file))
            if not asked or threading.get_ident() != me or asked[1] and int(asked[1]) < FIRST - 1:
                return real_open(file, mode, *args, **kwargs)
            self.opened[int(asked[1] or 0)] += 1
            data = self.text(int(asked[1])) if asked[1] else f"cpu 1 2 3\nbtime {self.boot}\nprocesses 9\n"
            return io.BytesIO(data.encode()) if "b" in mode else io.StringIO(data)

        monkeypatch.setattr(builtins, "open", opened)
        monkeypatch.setattr(io, "open", opened)
        monkeypatch.setattr(Path, "is_file", lambda path: True if re.fullmatch(rf"/proc/{str(FIRST)[:3]}\d+/stat", str(path)) else real_file(path))
        monkeypatch.setattr(os, "getpgid", lambda pid: self.rows[pid].group if pid in self.rows else real_group(pid))
        monkeypatch.setattr(psutil.Process, "exe", lambda process: f"/opt/{self.rows[process.pid].name}")
        monkeypatch.setattr(psutil.Process, "cmdline", lambda process: [self.rows[process.pid].name])
        monkeypatch.setattr(psutil.Process, "open_files", lambda process: self.open_files())
        monkeypatch.setattr(terminal_limit, "_ps_parents", lambda: self.table or {pid: row.parent for pid, row in self.rows.items()})
        monkeypatch.setattr(termlib, "rows", lambda *_: [{"id": sid, "backend": "tmux", "project": "ALPHA", "agent_id": self.agent(sid)}
                                                         for sid in self.tabs])
        monkeypatch.setattr(termlib, "agent_links", lambda *_, **__: self.links)
        monkeypatch.setattr(termlib, "tmux_panes", lambda _: {
            sid: {"pid": str(root), "fg": "node", "dead": False, "activity": self.now - 7200} for sid, root in self.tabs.items()})
        monkeypatch.setattr(termlib, "_startup_questions", lambda _, panes: {pane[0]: "" for pane in panes})
        monkeypatch.setattr(stall, "waiting_since", lambda _: {self.agent(sid): self.now - 7200 for sid in self.tabs} | {OWNER: self.now - 7200})
        stall.forget()

    @staticmethod
    def agent(sid):
        return f"cc-{int(sid[1:], 16):08x}"

    def ticks(self, since_now):
        """The start of a process ``since_now`` seconds from the listing, in the kernel's ticks."""
        return int((self.now + since_now - self.boot) * HZ)

    def text(self, pid):
        row = self.rows.get(pid)
        if row is None:
            raise FileNotFoundError(pid)
        if row.denied:
            raise PermissionError(pid)
        return f"{pid} ({row.name}) S {row.parent} {row.group} {row.group} 0 {row.front} " + "0 " * 13 + f"{row.ticks} " + "0 " * 30

    def open_files(self):
        if self.on_open_files:
            self.on_open_files()
        return [SimpleNamespace(path=f"/synthetic/thread-writer-locks/{THREAD}.lock")]

    def turn(self, began, stopped):
        """Every chat's last turn, in seconds from the listing."""
        at = [datetime.fromtimestamp(self.now + seconds).isoformat(timespec="seconds") for seconds in (began, stopped)]
        self.links = {sid: {"agent_id": self.agent(sid), "last_active": at[0], "last_stop": at[1]} for sid in self.tabs}

    def listing(self, root):
        self.opened.clear()
        return {row["id"]: row for row in termlib.listing(root, display=terminal_limit.DisplayProcesses())}


@linux
def test_a_listing_opens_each_process_of_its_tabs_once(tmp_path, monkeypatch):
    files = ProcFiles(monkeypatch)
    files.turn(-7500, -30)
    shown = files.listing(tmp_path)
    assert len(shown) == TABS and shown["t0000001"]["agent_id"] == OWNER
    holder = {FIRST, FIRST + 1, FIRST + 2}      # the lock's holder and the two above it: once more, after open_files()
    under_tabs = {root + n for root in files.tabs.values() for n in range(UNDER + 1)}
    assert files.opened == Counter({0: 1} | {pid: 2 if pid in holder else 1 for pid in under_tabs})

    # The next listing asks for what the turn left running: gone, or moved out from under its tab.
    for root in files.tabs.values():
        del files.rows[root + 3], files.rows[root + 5]
        files.rows[root + 4].parent = 1
    files.listing(tmp_path)
    assert files.opened[0] == 1 and files.opened[FIRST - 1] == 0
    assert {pid: n for pid, n in files.opened.items() if pid and n > (2 if pid in holder else 1)} == {}
    assert files.opened[FIRST + 13] == files.opened[FIRST + 14] == 1


# What became of a process → is it seen under its tab (None: the tab's processes are not known), and the reason told.
CHANGES = {
    "alive": ({4: {}}, True, None),
    "gone after the table": ({4: None}, False, "asleep"),
    "number passed to a later process": ({4: {"since": 500}}, None, None),
    "number passed to an older process": ({4: {"since": -9500}}, None, None),
    "access denied": ({4: {"denied": True}}, None, None),
    "started in its parent's second": ({4: {"tick": 1}}, True, "asleep"),
    "started in its parent's tick": ({4: {"tick": 0}}, True, "asleep"),
    "a tick before its parent": ({4: {"tick": -1}}, None, None),
    "the shell gone": ({0: None}, None, None),
    "the shell's number passed on": ({0: {"since": 500}}, None, None),
    "the shell denied": ({0: {"denied": True}}, None, None),
}


@linux
@pytest.mark.parametrize("change", CHANGES)
def test_a_listing_says_of_a_changed_process_what_psutil_said(tmp_path, monkeypatch, change):
    files = ProcFiles(monkeypatch, tabs=2)
    files.turn(-7500, -3600)
    files.table = {pid: row.parent for pid, row in files.rows.items()}
    root = files.tabs["t0000002"]
    files.rows[root + 3].ticks = files.ticks(-8990) // HZ * HZ     # the first tick of a second, before the turn
    files.rows[root + 2].ticks = files.rows[root + 1].ticks = files.rows[root].ticks
    del files.rows[root + 5]
    work, runs, code = CHANGES[change]
    for n, how in work.items():
        if how is None:
            files.rows.pop(root + n, None)
        elif "since" in how:
            files.rows[root + n].ticks = files.ticks(how["since"])
        elif "tick" in how:
            files.rows[root + n].ticks = files.rows[root + 3].ticks + how["tick"]
        else:
            files.rows[root + n].denied = how.get("denied", False)
    ours = files.listing(tmp_path)
    seen = stall.turn_processes(root, 0, display=terminal_limit.DisplayProcesses())
    monkeypatch.setattr(terminal_limit, "_proc_reads", lambda: None, raising=False)
    stall.forget()
    assert ours == files.listing(tmp_path)
    assert seen == stall.turn_processes(root, 0, display=terminal_limit.DisplayProcesses())
    assert (None if seen is None else root + 4 in seen) is runs
    assert ours["t0000002"].get("stall", {}).get("code") == code


@linux
@pytest.mark.parametrize("fate,code", [("alive", None), ("denied", None), ("gone", "asleep"), ("reused", "asleep")])
def test_work_that_left_its_tab_is_asked_for_through_the_listing(tmp_path, monkeypatch, fate, code):
    files = ProcFiles(monkeypatch, tabs=1)
    files.turn(-7500, -30)
    left = FIRST + 5
    del files.rows[FIRST + 4], files.rows[FIRST + 3]
    files.rows[left].parent = FIRST + 2
    assert "stall" not in files.listing(tmp_path)["t0000001"]
    files.rows[left].parent = 1
    if fate == "gone":
        del files.rows[left]
    elif fate == "reused":
        files.rows[left].ticks = files.ticks(-20)
    files.rows.get(left, files.rows[FIRST]).denied = fate == "denied"
    found = files.listing(tmp_path)["t0000001"].get("stall")
    assert (found and found["code"]) == code
    assert files.opened[left] == 1 and files.opened[0] == 1


@linux
@pytest.mark.parametrize(
    "change",
    ["none", "holder reused", "intermediate reused", "shell reused", "holder's parent", "holder pgid", "front program", "holder gone"],
)
def test_a_lock_holder_is_read_again_after_its_files(tmp_path, monkeypatch, change):
    files = ProcFiles(monkeypatch, tabs=1)

    def during():
        rows = files.rows
        if change == "holder reused":
            rows[FIRST + 2].ticks += 1
        elif change == "intermediate reused":
            rows[FIRST + 1].ticks += 1
        elif change == "shell reused":
            rows[FIRST].ticks += 1
        elif change == "holder's parent":
            rows[FIRST + 2].parent = 1
        elif change == "holder pgid":
            rows[FIRST + 2].group = FIRST + 2
        elif change == "front program":
            rows[FIRST].front = FIRST
        elif change == "holder gone":
            del rows[FIRST + 2]

    files.on_open_files = during
    shown = files.listing(tmp_path)["t0000001"]["agent_id"]
    assert shown == (OWNER if change == "none" else files.agent("t0000001"))
    assert files.opened[0] == 1


@linux
def test_without_a_boot_time_psutil_is_asked(tmp_path, monkeypatch):
    files = ProcFiles(monkeypatch, tabs=1)
    # Forces _proc_reads() -> None so DisplayProcesses falls back to psutil directly.
    monkeypatch.setattr(psutil, "boot_time", lambda: (_ for _ in ()).throw(RuntimeError("no btime")))
    assert files.listing(tmp_path)["t0000001"]["agent_id"] == OWNER
    assert files.opened[0] > 1


@linux
def test_a_name_cut_inside_a_letter_is_still_read(monkeypatch):
    real = builtins.open

    def cut(file, mode="r", **kwargs):
        if str(file) != f"/proc/{FIRST}/stat":
            return real(file, mode, **kwargs)
        return io.TextIOWrapper(io.BytesIO(f"{FIRST} (".encode() + "программа".encode()[:15] + b") S 7 8"), **kwargs)

    monkeypatch.setattr(builtins, "open", cut)
    assert hookshared._proc_fields(FIRST) == ["S", "7", "8"]


@linux
@pytest.mark.parametrize("raw", ["", f"{FIRST} no-parens", f"{FIRST} (x) S 1 2", f"{FIRST} (x) S " + " ".join(["1"] * 18) + " bad"])
def test_malformed_proc_stat_fails_conservatively(monkeypatch, raw):
    real = builtins.open
    bad_pid = FIRST + 99

    def fake_open(file, mode="r", *args, **kwargs):
        if str(file) == f"/proc/{bad_pid}/stat":
            return io.StringIO(raw)
        return real(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    display = terminal_limit.DisplayProcesses()
    me = os.getpid()
    display._children = {me: [bad_pid]}
    assert display.births(me) is None
    assert display.descendants(display.process(me), recursive=True, strict=False) == []
    assert stall._alive({bad_pid: 100.0}, display) is True
    fake_proc = terminal_limit._ReadProcess(bad_pid, 100, HZ, display._reads.boot if display._reads else 0.0)
    assert display.look_again().current(fake_proc) is False


@linux
def test_read_process_matches_psutil_process_identity():
    me = os.getpid()
    real = psutil.Process(me)
    display = terminal_limit.DisplayProcesses()
    cached = display.process(me)
    assert cached == real and hash(cached) == hash(real)
    assert cached.create_time() == real.create_time()
    assert cached.is_running() is True and cached.ppid() == real.ppid()
