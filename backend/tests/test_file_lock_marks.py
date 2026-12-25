"""Who holds a lock file, told between processes through a table in memory."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import file_safety, hookshared, request_profile, ultralog, watcher
from tests.test_work_locks import Job, of, until
from tests.test_work_records import Clock

HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="lock marks need Linux's runtime folder")
#: Takes a lock file as its process kind does, says so, and lets it go on a word.
HOLDS = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("holder", sys.argv[1]); module = importlib.util.module_from_spec(spec)
sys.modules["holder"] = module; spec.loader.exec_module(module)
shared = getattr(module, "shared", module)
if sys.argv[3] != "hook":
    shared.mark_locks("server", lambda: sys.argv[3])
with shared.lock_file(sys.argv[2]) as (_, held):
    print("held" if held else "refused", flush=True)
    sys.stdin.readline()
"""


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    """A runtime folder of the test's own. The tests' folder may be on a disk."""
    folder = tmp_path / "runtime"
    folder.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(folder))
    monkeypatch.setattr(hookshared, "_in_memory", lambda _info: True)
    return folder


@pytest.fixture
def rows(monkeypatch):
    kept: list[dict] = []
    monkeypatch.setattr(ultralog, "_recorder", SimpleNamespace(emit=lambda kind, **fields: kept.append({**fields, "kind": kind})))
    monkeypatch.setattr(request_profile, "_long", {})
    return kept


@pytest.fixture
def server(rows, runtime, monkeypatch):
    """This process is a server with the ultra-log on."""
    marks = hookshared.LockMarks("server", ultralog.work_id)
    monkeypatch.setattr(hookshared, "lock_marks", marks)
    marks.lend()
    return marks


@pytest.fixture
def lock(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    return folder / "tasks.csv.lock"


class Process:
    def __init__(self, lock: Path, *, work: str = "hook", env: dict[str, str] | None = None) -> None:
        script = HOOKS / "capture.py" if work == "hook" else Path(hookshared.__file__)
        self.process = subprocess.Popen([sys.executable, "-B", "-c", HOLDS, str(script), str(lock), work], text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={**os.environ, **(env or {})})
        assert self.process.stdout is not None
        self.said = self.process.stdout.readline().strip()
        self.pid = self.process.pid

    def end(self) -> None:
        self.process.communicate("\n", timeout=30)

    def die(self) -> None:
        self.process.kill()
        self.process.communicate(timeout=30)


def waits(lock: Path, refused: list[float]) -> Job:
    """A work waiting for the lock file when this returns."""
    def body(_job):
        real = hookshared.lock_holder

        def looks(handle):
            found = real(handle)
            refused.append(time.perf_counter())
            return found
        hookshared.lock_holder = looks
        try:
            with file_safety.acquire_flock(lock):
                pass
        finally:
            hookshared.lock_holder = real
    job = Job("waiter", body)
    until(lambda: refused)
    return job


@linux
def test_a_wait_for_a_hook_s_lock_names_the_hook_s_process(server, rows, lock):
    hook = Process(lock)
    assert hook.said == "held"
    refused: list[float] = []
    began = time.perf_counter()
    waiter = waits(lock, refused)
    until(lambda: len(refused) > 3)
    freed = time.perf_counter()
    hook.end()
    waiter.end()
    ended = time.perf_counter()
    row = of(rows, "waiter")
    wait, = row["waits"]
    assert {key: wait[key] for key in ("wait_kind", "resource", "holder_owner", "holder_pid")} == {
        "wait_kind": "file", "resource": "tasks.csv", "holder_owner": "process:hook", "holder_pid": hook.pid}
    assert "holder_work" not in wait
    assert wait["wait_ms"] == row["file_wait_ms"] == row["file_lock_wait_ms"]
    assert 1000 * (freed - refused[0]) - 0.001 <= wait["wait_ms"] <= 1000 * (ended - began)


@pytest.fixture
def slow(rows, monkeypatch):
    """The real way to a lock on a clock of the test's own: each try takes ``slow.tries`` ms, and a sleep ends 0.1 ms early."""
    clock = Clock()
    fake = SimpleNamespace(perf_counter=lambda: clock.now, monotonic=lambda: clock.now, thread_time=lambda: 0.0,
                           sleep=lambda seconds: clock.pass_ms(1000 * seconds - 0.1), get_clock_info=time.get_clock_info)
    for module in (hookshared, file_safety, request_profile):
        monkeypatch.setattr(module, "time", fake)
    held = SimpleNamespace(tries=0.0, refusals=1)

    def try_lock(_lock) -> bool:
        clock.pass_ms(held.tries)
        held.refusals -= 1
        return held.refusals < 0

    monkeypatch.setattr(hookshared, "try_lock", try_lock)
    monkeypatch.setattr(hookshared, "lock_holder", lambda _lock: hookshared.LockMark("hook", 77, clock.now - 1, ""))
    return held


@linux
@pytest.mark.parametrize("timeout_s", [5, float("inf"), None], ids=["a limit", "an endless one", "none"])
def test_a_sleep_that_ends_a_little_early_was_a_wait(slow, rows, lock, timeout_s):
    def body(_job):
        with file_safety.acquire_flock(lock, timeout_s=timeout_s):
            pass
    Job("waiter", body).end()
    row = of(rows, "waiter")
    wait, = row["waits"]
    assert wait["wait_ms"] == row["file_wait_ms"] == 9.9 and wait["holder_pid"] == 77


@linux
def test_a_call_that_may_not_wait_did_not_wait(slow, rows, lock):
    slow.tries = 30

    def body(_job):
        with pytest.raises(file_safety.FileSafetyError), file_safety.acquire_flock(lock, timeout_s=0):
            pass
    Job("asks", body).end()
    row = of(rows, "asks")
    assert row["waits"] == [] and row["file_wait_ms"] == 0 and row["file_lock_wait_ms"] == 30


@linux
def test_another_server_is_named_with_its_work(server, rows, lock):
    other = Process(lock, work="ab" * 16)
    waiter = waits(lock, refused := [])
    until(lambda: len(refused) > 1)
    other.end()
    waiter.end()
    wait, = of(rows, "waiter")["waits"]
    assert (wait["holder_owner"], wait["holder_pid"], wait["holder_work"]) == ("process:server", other.pid, "ab" * 16)


@linux
def test_a_work_of_this_server_is_named_as_in_any_other_lock(server, rows, lock):
    def holds(job):
        with file_safety.acquire_flock(lock):
            job.pause()
    holder = Job("holder", holds)
    assert holder.there.wait(10)
    waiter = waits(lock, refused := [])
    until(lambda: len(refused) > 1)
    holder.end()
    waiter.end()
    held = of(rows, "holder")
    wait, = of(rows, "waiter")["waits"]
    assert (wait["holder_work"], wait["holder_owner"]) == (held["work"], "invented:holder") and "holder_pid" not in wait


@linux
def test_marks_write_nothing_in_the_data_folder_and_the_watcher_hears_nothing(server, runtime, lock):
    heard: list[str] = []

    class Ear(logging.Handler):
        def emit(self, record):
            if (text := record.getMessage()).startswith("in-event"):
                heard.append(text)

    said = logging.getLogger("watchdog.observers.inotify_buffer")
    ear, level = Ear(), said.level
    data = lock.parent
    watching = watcher.Watcher(data, lambda: None)
    with lock.open("a") as fh:
        before = [(path.name, path.stat().st_size, path.stat().st_mtime_ns) for path in sorted(data.iterdir())]
        said.addHandler(ear)
        said.setLevel(logging.DEBUG)
        watching.start()
        try:
            for _ in range(200):
                mark = server.put(fh)
                assert mark is not None and hookshared.lock_holder(fh) is not None
                server.clear(mark)
            assert [(path.name, path.stat().st_size, path.stat().st_mtime_ns) for path in sorted(data.iterdir())] == before
            (data / "last.csv").write_text("it does hear", encoding="utf-8")
            until(lambda: any("last.csv" in text for text in heard))
        finally:
            watching.stop()
            said.removeHandler(ear)
            said.setLevel(level)
    assert all("last.csv" in text for text in heard), "not one event before the file that is there to be heard"
    assert [path.name for path in runtime.iterdir()] == [hookshared.LOCK_TABLE]


def no_folder(monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)


def another_system(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(hookshared, "sys", SimpleNamespace(platform="invented"))


def a_relative_name(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "runtime")


def a_folder_that_is_gone(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "nowhere"))


def a_folder_others_can_read(monkeypatch, tmp_path):
    (tmp_path / "open").mkdir()
    (tmp_path / "open").chmod(0o755)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "open"))
    monkeypatch.setattr(hookshared, "_in_memory", lambda _info: True)


def a_folder_on_a_disk(monkeypatch, tmp_path):
    a_folder_others_can_read(monkeypatch, tmp_path)
    (tmp_path / "open").chmod(0o700)
    monkeypatch.setattr(hookshared, "_in_memory", lambda _info: False)


def a_table_that_is_a_link(monkeypatch, tmp_path):
    a_folder_on_a_disk(monkeypatch, tmp_path)
    monkeypatch.setattr(hookshared, "_in_memory", lambda _info: True)
    (tmp_path / "elsewhere").write_bytes(b"")
    (tmp_path / "open" / hookshared.LOCK_TABLE).symlink_to(tmp_path / "elsewhere")


def a_table_of_another_size(monkeypatch, tmp_path):
    a_folder_on_a_disk(monkeypatch, tmp_path)
    monkeypatch.setattr(hookshared, "_in_memory", lambda _info: True)
    (tmp_path / "open" / hookshared.LOCK_TABLE).write_bytes(b"something else")
    (tmp_path / "open" / hookshared.LOCK_TABLE).chmod(0o600)


@pytest.mark.parametrize("without", [
    no_folder, another_system, a_relative_name, a_folder_that_is_gone,
    *(pytest.param(case, marks=linux) for case in (
        a_folder_others_can_read, a_folder_on_a_disk, a_table_that_is_a_link, a_table_of_another_size)),
], ids=lambda case: case.__name__)
def test_without_a_folder_of_ones_own_in_memory_there_are_no_marks_and_the_locks_work(rows, monkeypatch, tmp_path, lock, without):
    without(monkeypatch, tmp_path)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    monkeypatch.setattr(hookshared, "lock_marks", marks := hookshared.LockMarks("server", ultralog.work_id))
    marks.lend()
    with lock.open("a") as fh:
        assert marks.put(fh) is None and hookshared.lock_holder(fh) is None
    with hookshared.lock_file(lock) as (_, held):
        assert held
        waiter = waits(lock, refused := [])
        until(lambda: len(refused) > 1)
    waiter.end()
    wait, = of(rows, "waiter")["waits"]
    assert wait["resource"] == "tasks.csv" and not any(key.startswith("holder") for key in wait)
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file() and path != lock} == before


@linux
def test_only_a_folder_in_memory_counts_as_one():
    kinds = {}
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        fields, _, kind = line.partition(" - ")
        kinds[fields.split()[4]] = kind.split()[0]
    assert hookshared._in_memory(os.lstat("/proc")) is False
    if kinds.get("/dev/shm") == "tmpfs":
        assert hookshared._in_memory(os.lstat("/dev/shm")) is True


@linux
def test_a_holder_that_died_is_not_named_for_the_next_one(server, rows, lock):
    dead = Process(lock)
    with lock.open("a") as fh:
        mark = hookshared.lock_holder(fh)
        assert mark is not None and (mark.kind, mark.pid) == ("hook", dead.pid)
        dead.die()
        assert hookshared.try_lock(fh)          # taken by one that writes no marks: the dead one's is still there
        assert os.pread(table := os.open(os.environ["XDG_RUNTIME_DIR"] + "/" + hookshared.LOCK_TABLE, os.O_RDONLY),
                        64, hookshared._lock_place(os.fstat(fh.fileno()))) != bytes(64)
        os.close(table)
        waiter = waits(lock, refused := [])
        until(lambda: len(refused) > 1)
    waiter.end()
    wait, = of(rows, "waiter")["waits"]
    assert not any(key.startswith("holder") for key in wait)


@linux
def test_a_process_that_let_the_lock_go_is_not_named_for_the_next_one(server, runtime, lock):
    """It lives on, so only its own clearing tells."""
    with lock.open("a") as fh:
        with hookshared.lock_file(lock) as (_, held):
            assert held and hookshared.lock_holder(fh) is not None
        assert hookshared.try_lock(fh) and hookshared.lock_holder(fh) is None
    assert not any((runtime / hookshared.LOCK_TABLE).read_bytes()[hookshared._LOCK_PLACE_BYTES:])


@linux
def test_a_number_given_to_a_new_process_is_not_the_old_one(server, lock, monkeypatch):
    with lock.open("a") as fh:
        server.me = os.getpid(), 1           # the same number, another start
        mark = server.put(fh)
        assert mark is not None and hookshared.lock_holder(fh) is None
        server.clear(mark)


@linux
def test_two_locks_in_one_place_lose_a_mark_and_no_lock(server, tmp_path, monkeypatch):
    monkeypatch.setattr(hookshared, "_lock_place", lambda _info: 64)
    one, other = tmp_path / "one.lock", tmp_path / "other.lock"
    with hookshared.lock_file(one) as (first, held), hookshared.lock_file(other) as (second, held_too):
        assert held and held_too
        assert hookshared.lock_holder(first) is None, "replaced: unknown, and not the other lock's holder"
        assert (found := hookshared.lock_holder(second)) is not None and found.pid == os.getpid()
        for path in (one, other):
            with hookshared.lock_file(path, timeout_s=0) as (_, again):
                assert not again
    for path in (one, other):
        with hookshared.lock_file(path, timeout_s=0) as (_, again):
            assert again


@linux
@pytest.mark.parametrize("shared", [False, True], ids=["two locks in one place", "two readers of one lock"])
def test_who_lets_go_first_leaves_the_mark_of_the_other(server, runtime, tmp_path, monkeypatch, shared):
    monkeypatch.setattr(hookshared, "_lock_place", lambda _info: 64)
    one, other = tmp_path / "one.lock", tmp_path / ("one.lock" if shared else "other.lock")
    first, second = (hookshared.lock_file(path, shared=shared, timeout_s=0) for path in (one, other))
    assert first.__enter__()[1]
    with second as (fh, held):
        assert held
        first.__exit__(None, None, None)
        assert (found := hookshared.lock_holder(fh)) is not None and found.pid == os.getpid()
    assert not any((runtime / hookshared.LOCK_TABLE).read_bytes()[hookshared._LOCK_PLACE_BYTES:])


@linux
def test_nothing_of_a_name_reaches_a_mark_or_an_edge(server, rows, runtime, tmp_path):
    agent = f"{hookshared.AGENT_PREFIXES[0]}-0a1b2c3d"
    folder = tmp_path / "Zebra quilts" / agent
    folder.mkdir(parents=True)
    lock = folder / f"Zebra title of {agent}.md.lock"
    hook = Process(lock, env={"SP_TERMINAL": "t0a1b2c3", "SP_AGENT_NAME": "Zebra"})
    table = (runtime / hookshared.LOCK_TABLE).read_bytes()
    waiter = waits(lock, refused := [])
    until(lambda: len(refused) > 1)
    hook.end()
    waiter.end()
    row = of(rows, "waiter")
    assert row["waits"] == [{"wait_kind": "file", "resource": "other", "holder_owner": "process:hook", "holder_pid": hook.pid,
                             "started_ms": row["waits"][0]["started_ms"], "wait_ms": row["file_wait_ms"]}]
    for text in ("ebra", "quilt", "title", agent, "0a1b2c3", str(tmp_path)):
        assert text.encode() not in table and text not in repr(row)
    place = hookshared._LOCK_PLACE_BYTES
    marks = [table[at:at + place] for at in range(place, len(table), place) if any(table[at:at + place])]
    inode, device, _start, _since, pid, work, kind = hookshared._LOCK_MARK.unpack_from(marks[0])
    info = lock.stat()
    assert len(marks) == 1 and (inode, device, pid, work, kind) == (info.st_ino, info.st_dev, hook.pid, bytes(16), 1)
    assert not any(marks[0][hookshared._LOCK_MARK.size + 4:]), "and nothing after the numbers"


def test_with_the_log_off_a_server_does_not_look_at_the_table(monkeypatch, lock):
    looked = []
    monkeypatch.setattr(hookshared, "_open_lock_table", lambda **_options: looked.append(True))
    monkeypatch.setattr(hookshared, "lock_marks", None)
    recorder = SimpleNamespace(emit=lambda *_a, **_k: None)
    with ultralog.configured(recorder):
        marks = hookshared.lock_marks
        assert marks is not None and marks.work is ultralog.work_id and marks.kind == hookshared.LOCK_PROCESS_KINDS.index("server")
        for _ in range(3):
            request_profile.write_slices(recorder, False)
        assert looked == [True], "on: its writer asks all processes for marks"
        request_profile.write_slices(recorder, True)
    looked.clear()
    assert hookshared.lock_marks is None
    request_profile.write_slices(recorder, False)
    count = request_profile.Counts()
    token = request_profile.counts.set(count)
    try:
        with hookshared.lock_file(lock) as (_, held):
            assert held
            with pytest.raises(file_safety.FileSafetyError), file_safety.acquire_flock(lock, timeout_s=0.03):
                pass
    finally:
        request_profile.counts.reset(token)
    assert looked == [] and count.file_lock_wait_ms > 0


@linux
def test_a_hook_marks_only_while_a_server_asks_for_it(runtime, lock, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(hookshared, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=time.sleep))
    opened = []
    real = hookshared._open_lock_table
    monkeypatch.setattr(hookshared, "_open_lock_table", lambda **options: opened.append(options) or real(**options))
    hook, asks = hookshared.LockMarks("hook"), hookshared.LockMarks("server")

    def marked(fh) -> bool:
        if (mark := hook.put(fh)) is not None:
            hook.clear(mark)
        return mark is not None

    with lock.open("a") as fh:
        assert [marked(fh) for _ in range(3)] == [False] * 3 and len(opened) == 1, "one look, not one for each lock"
        assert not (runtime / hookshared.LOCK_TABLE).exists(), "a hook makes no table"
        asks.lend()
        assert not marked(fh)
        clock.pass_ms(1000 * hookshared.LOCK_LOOK_AGAIN_S)
        assert marked(fh)
        clock.pass_ms(1000 * hookshared.LOCK_LEASE_S)
        assert not marked(fh), "the server is gone, or its log is off"
        asks.lend()
        clock.pass_ms(1000 * hookshared.LOCK_LOOK_AGAIN_S)
        assert marked(fh)
    opened.clear()
    for _ in range(20):
        asks.lend()
    assert len(opened) <= 1, "asked often, written seldom"
    info = (runtime / hookshared.LOCK_TABLE).stat()
    assert info.st_mode & 0o777 == 0o600 and info.st_size == hookshared._LOCK_TABLE_BYTES


@linux
def test_a_lock_behaves_as_without_marks(server, tmp_path, monkeypatch):
    """Exclusive and shared, twice by one process, a time that runs out, a hook's own deadline, an error inside."""
    def answers(path: Path) -> list:
        said = []
        with hookshared.lock_file(path) as (fh, held):
            said.append((held, fh.mode))
            for options in ({"timeout_s": 0}, {"timeout_s": 0.02}, {"timeout_s": 0, "shared": True}):
                with hookshared.lock_file(path, **options) as (_, again):
                    said.append(again)
            with hookshared.hook_lock_budget(time.monotonic()), hookshared.lock_file(path, timeout_s=60) as (_, again):
                said.append(again)
            with pytest.raises(file_safety.FileSafetyError) as refused, file_safety.acquire_flock(path, timeout_s=0):
                pass
            said.append(str(refused.value).replace(path.name, ""))
        with hookshared.lock_file(path, shared=True) as (_, one), hookshared.lock_file(path, shared=True, timeout_s=0) as (_, two):
            said.append((one, two))
            with hookshared.lock_file(path, timeout_s=0) as (_, alone):
                said.append(alone)
        with pytest.raises(KeyError), file_safety.acquire_flock(path):
            raise KeyError("inside")
        with file_safety.acquire_flock(path, timeout_s=0) as fh:
            said.append(fh.mode)
        return said

    marked = answers(tmp_path / "marked.lock")
    monkeypatch.setattr(hookshared, "lock_marks", None)
    assert marked == answers(tmp_path / "plain.lock")
    assert marked[0] == (True, "a") and marked[1:5] == [False] * 4 and marked[6:] == [(True, True), False, "a"]


@linux
def test_a_mark_that_fails_leaves_the_lock_alone(server, lock, monkeypatch):
    monkeypatch.setattr(hookshared, "_lock_place", lambda _info: 1 / 0)
    descriptors = len(os.listdir("/proc/self/fd"))
    with hookshared.lock_file(lock) as (_, held):
        assert held
    monkeypatch.undo()
    assert len(os.listdir("/proc/self/fd")) == descriptors


@linux
@pytest.mark.parametrize("without, holders", [(1, [77]), (2, [77, None])], ids=["for a moment", "for longer"])
def test_a_lock_whose_mark_goes_first_is_still_its_holder_s(slow, rows, lock, monkeypatch, without, holders):
    """The mark is cleared before the lock is let go, and the holder can lose its turn between the two."""
    marked = hookshared.lock_holder(None)
    looks = iter([marked, marked, *[None] * without])
    monkeypatch.setattr(hookshared, "lock_holder", lambda _lock: next(looks))
    slow.refusals, slow.tries = 2 + without, 5      # with it a round is longer than the sleep it asked for

    def body(_job):
        with file_safety.acquire_flock(lock):
            pass
    Job("waiter", body).end()
    row = of(rows, "waiter")
    assert next(looks, "none left") == "none left"
    assert [wait.get("holder_pid") for wait in row["waits"]] == holders
    assert round(sum(wait["wait_ms"] for wait in row["waits"]), 3) == row["file_wait_ms"], "all of the wait is told"


def test_a_wait_is_divided_among_the_processes_that_held_the_file(monkeypatch):
    clock = Clock()
    fake = SimpleNamespace(perf_counter=lambda: clock.now, monotonic=lambda: clock.now - 500)       # two clocks
    monkeypatch.setattr(file_safety, "time", fake)
    began = clock.now
    found: list[hookshared.LockMark | None] = []
    monkeypatch.setattr(hookshared, "lock_holder", lambda _lock: found[-1])

    def hook(pid: int, at: float) -> hookshared.LockMark:
        return hookshared.LockMark("hook", pid, at - 500, "")

    def look(mark, ms: float = 10) -> None:
        found.append(mark)
        holders(None)
        clock.pass_ms(ms)

    holders = file_safety._FileHolders(began)
    look(first := hook(1, began - 3))
    look(first)
    look(hook(1, began + 0.015))                        # the same process again: one wait
    look(hook(2, began + 0.026))              # since a moment between two looks
    look(None)
    look(hook(3, began + 0.047))
    ended = clock.now
    parts = holders.parts(ended)
    assert [holder and holder[1] for _, _, holder in parts] == [1, 2, None, 3]
    assert [round(1000 * (since - began)) for since, _, _ in parts] == [0, 26, 40, 47]
    assert parts[-1][1] == ended and all(a[1] == b[0] for a, b in zip(parts, parts[1:], strict=False))

    late = file_safety._FileHolders(began)              # nobody had marked it yet at the first look
    found.append(None)
    late(None)
    found.append(hook(4, began - 1))
    late(None)
    assert [(since, holder and holder[1]) for since, _, holder in late.parts(ended)] == [(began, 4)]
    assert file_safety._FileHolders(began).parts(ended) == [(began, ended, None)]
