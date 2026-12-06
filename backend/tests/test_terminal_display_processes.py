"""Only the display routes can reuse a process table within one request."""
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from backend import logbook, request_profile, termlib, ultralog
from backend.routers import terminal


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
def test_display_timings_are_only_in_slow_archive_rows(client, monkeypatch, tmp_path, caplog, route):
    real_links = termlib.agent_links
    fixture = ProcessFixture(monkeypatch, "macos", count=3)
    monkeypatch.setattr(termlib, "agent_links", real_links)
    monkeypatch.setattr(termlib, "_scan_agent_links", lambda *_: ({}, {}))
    monkeypatch.setattr(terminal, "PLAIN_POLL_CACHE_S", 0)
    client.post("/api/settings", json={"values": {request_profile.KEY: True}}).raise_for_status()
    caplog.set_level("INFO", logger="sp.profile")
    timings = []

    def read_map():
        timings.append(request_profile.terminal_timings())
        return fixture.parents()

    monkeypatch.setattr(psutil, "_ppid_map", read_map)
    path = f"/api/terminal/{route}"
    unarchived = client.get(path)
    unarchived.raise_for_status()
    assert timings == [None]

    directory = tmp_path / "terminal-archive"
    with ultralog.Recorder(directory) as recorder, ultralog.configured(recorder):
        monkeypatch.setattr(logbook, "SLOW_REQUEST_MS", 0)
        slow = client.get(path)
        slow.raise_for_status()
        monkeypatch.setattr(logbook, "SLOW_REQUEST_MS", float("inf"))
        fast = client.get(path)
        fast.raise_for_status()

    assert slow.json() == fast.json() == unarchived.json()
    assert len(timings) == 3 and timings[1] is not timings[2]
    assert timings[1] is not None and timings[2] is not None
    slow_row, fast_row = [r for r in ultralog.read(directory) if r["kind"] == "request" and r["route"] == path]
    assert 0 < slow_row["agent_links_ms"] <= slow_row["ms"]
    assert 0 < slow_row["pid_walk"]["ms"] <= slow_row["ms"]
    assert slow_row["pid_walk"]["full_map_attempts"] == 1
    assert "agent_links_ms" not in fast_row and "pid_walk" not in fast_row
    assert "worker" not in fast_row and "rebuild_stages" not in fast_row
    if route == "sessions":
        worker = slow_row["worker"]
        assert 0 <= worker["queued_ms"] <= worker["entered_ms"] <= worker["returned_ms"]
        assert worker["returned_ms"] <= worker["resumed_ms"] <= slow_row["headers_ms"]
        resolution = slow_row["thread_cpu_resolution_ms"]
        assert resolution > 0
        if worker["thread_cpu_ms"] is None:
            assert worker["wall_ms"] <= resolution
        else:
            assert worker["wall_ms"] + 0.001 >= resolution
            assert 0 <= worker["thread_cpu_ms"] <= worker["wall_ms"] + resolution + 0.01
        assert worker["loop_ready_delay_ms"] >= 0
    detailed_rows = [r.profile for r in caplog.records if r.name == "sp.profile" and r.profile["route"] == path]
    assert len(detailed_rows) == 3
    assert all(not {"agent_links_ms", "pid_walk", "worker", "rebuild_stages"} & row.keys()
               for row in detailed_rows)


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
