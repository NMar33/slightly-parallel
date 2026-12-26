"""Count the work of a call: the files Python opens, the folders it lists, the paths it looks at with a
stat, the programs and SQLite connections it starts.

A count is the same on every machine; seconds are not. ``counted(run)`` counts in this process, in
every thread. ``counted(run, own=True)`` counts only what runs for the call: the call's context goes with
a request into the server's event loop and into the worker thread that serves it, and not into the
server's own loops and threads. What other threads did meanwhile is in ``strays``, by thread name: a
request that hands its work to a plain thread or a raw executor shows there, not as no work.
``counted(run, within=(f,))`` counts only what is done under a call of these functions, or of one written inside
them, in the thread that runs it; with ``own=True`` too, only where that also runs for the call. It is for a
server's start: the loops begun there inherit its context, and would count as its own. Its limit: a function
written elsewhere, handed to a pool or a thread and waited for, is a stray, as the work of the loops is.
Counts nest: work of an inner count is the outer one's too.

``python work_count.py REPORT SCRIPT ARG...`` runs a script as its own process and leaves its count in
REPORT. That start imports nothing of the backend, so the count is the script's. ``chars_read`` of the
report (Linux) holds what it and the programs it waited for have read.

Not seen: files that DuckDB, SQLite, git or tmux open or look at themselves; a stat through an
``os.DirEntry`` or on an open file; on Windows, ``os.path.exists`` and its kin, which do not call ``os.stat``."""
from __future__ import annotations

import functools
import inspect
import os
import sys
import threading
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from types import CodeType

#: Python's audit events that are work, and the name each is counted under.
KINDS = {"open": "open", "os.scandir": "list", "os.listdir": "list", "subprocess.Popen": "start",
         "sqlite3.connect": "sqlite"}
#: The counts whose calls this code runs for, the outer one first.
_own: ContextVar[tuple[Work, ...]] = ContextVar("work_count_own", default=())
_running: list["Work"] = []
#: Two counts may begin and end in two threads: the wrapped looks stay while any of them runs.
_counting = threading.Lock()
#: Calls that look at a path and raise no audit event. pathlib and os.path call them through ``os``.
_LOOKS = {name: getattr(os, name) for name in ("stat", "lstat", "access", "readlink")}


def _slashes(path: str | Path) -> str:
    return str(path).replace("\\", "/")


def inside(path: str, folder: str | Path) -> bool:
    """Is this the folder or something in it, with either separator? ``/data-old`` is not in ``/data``, and
    nothing is in a folder without a name."""
    whole, base = _slashes(path), _slashes(folder).rstrip("/")
    return str(folder) != "" and (whole.startswith(base + "/") or whole == base != "")


def _program(path: str) -> str:
    name = _slashes(path).rsplit("/", 1)[-1]
    return name[:-len(".exe")] if name.lower().endswith(".exe") else name


def _what(event: str, args: tuple) -> str | None:
    """The path or the program an audit event names; None for an open file's number, or nothing."""
    named = args[0] if args else None
    if named is None and event == "subprocess.Popen" and len(args) > 1:
        # Windows names no program apart: it is the first word of the command line.
        line = args[1] if isinstance(args[1], str) else " ".join(map(os.fsdecode, args[1]))
        named = line[1:].partition('"')[0] if line.startswith('"') else line.partition(" ")[0]
    return os.fsdecode(named) if isinstance(named, (str, bytes, os.PathLike)) else None


def _codes(code: CodeType) -> set[CodeType]:
    """A function's code and that of every function written inside it."""
    return {code}.union(*(_codes(inner) for inner in code.co_consts if isinstance(inner, CodeType)))


class Work(list[tuple[str, str]]):
    """What was done, in order: (kind, the path or the program)."""

    def __init__(self, items=(), *, own: bool = False, within: tuple[Callable, ...] = ()) -> None:
        super().__init__(items)
        self.own = own
        self.within = frozenset().union(*(_codes(inspect.unwrap(function).__code__) for function in within))
        #: The threads whose work was counted, by their number.
        self.threads: set[int] = set()
        #: With ``own`` or ``within``: the work of other threads and tasks meanwhile, as (thread, kind, what).
        self.strays: list[tuple[str, str, str]] = []

    def paths(self, kind: str, under: str | Path = "") -> list[str]:
        """What was done of this kind, only in the folder ``under`` when it is given, with either separator."""
        return [what for name, what in self if name == kind and (not str(under) or inside(what, under))]

    def starts(self, program: str = "") -> int:
        """How many programs were started, or how many times ``program``, named without Windows' ``.exe``."""
        return sum(1 for what in self.paths("start") if not program or _program(what) == program)


def _belongs(work: Work) -> bool:
    """Is what this thread does now the counted call's? Asked under ``note``."""
    if work.within:
        frame = sys._getframe(2)
        while frame is not None and frame.f_code not in work.within:
            frame = frame.f_back
        if frame is None:
            return False
    return not work.own or any(count is work for count in _own.get())


def note(kind: str, what: str) -> None:
    """Add one piece of work to the counts it belongs to. A test calls it for work that is no audit event."""
    for work in tuple(_running):
        if _belongs(work):
            work.append((kind, what))
            work.threads.add(threading.get_ident())
        else:
            work.strays.append((threading.current_thread().name, kind, what))


def _seen(event: str, args: tuple) -> None:
    # An audit hook cannot be removed. It counts only while a count is running.
    if _running and event in KINDS and (what := _what(event, args)) is not None:
        note(KINDS[event], what)


sys.addaudithook(_seen)


def _looking(real):
    @functools.wraps(real)
    def look(path, *args, **kwargs):
        if isinstance(path, (str, bytes, os.PathLike)):
            note("stat", os.fsdecode(path))
        return real(path, *args, **kwargs)
    # shutil asks these sets whether the function it holds can do a thing.
    for able in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks, os.supports_effective_ids):
        if real in able:
            able.add(look)
    return look


_SEEN_LOOKS = {name: _looking(real) for name, real in _LOOKS.items()}


def _begin(work: Work) -> None:
    with _counting:
        if not _running:
            for name, look in _SEEN_LOOKS.items():
                setattr(os, name, look)
        _running.append(work)


def _end(work: Work) -> None:
    with _counting:
        _running[:] = [other for other in _running if other is not work]     # two empty counts are equal
        if not _running:
            for name, real in _LOOKS.items():
                setattr(os, name, real)


def counted(run, *, own: bool = False, within: tuple[Callable, ...] = ()) -> Work:
    work = Work(own=own, within=within)
    _begin(work)
    token = _own.set((*_own.get(), work) if own else _own.get())
    try:
        run()
    finally:
        _own.reset(token)
        _end(work)
    return work


def _chars() -> dict[str, int]:
    """Bytes this process and the children it waited for have read and written so far (Linux). Empty where the
    system does not say: the report then has 0, which no real run has."""
    try:
        lines = Path("/proc/self/io").read_text(encoding="ascii").splitlines()
    except OSError:
        return {}
    return {name: int(value) for name, value in (line.split(": ") for line in lines)}


def _main(report: str, script: str, *argv: str) -> None:
    import json
    import runpy

    sys.argv = [script, *argv]
    sys.path[0] = str(Path(script).parent)
    before = _chars()
    work = Work()
    _begin(work)
    try:
        runpy.run_path(script, run_name="__main__")
    finally:
        _end(work)
        after = _chars()
        Path(report).write_text(json.dumps({
            "work": work, "chars_read": after.get("rchar", 0) - before.get("rchar", 0),
            "chars_written": after.get("wchar", 0) - before.get("wchar", 0)}), encoding="utf-8")


if __name__ == "__main__":
    _main(*sys.argv[1:])
