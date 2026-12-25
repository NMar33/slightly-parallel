"""The smart timer: time that counts itself while you work, and a clock
that stops while you are away.

Two jobs, one background tick (every 15 s):

**Away.** The server reads how long the computer has had no keyboard or
mouse (idle.py — any app, not only Slightly Parallel). Past the Away setting
(10 min), every running manual timer pauses *back-dated to the last
input*, so the idle minutes never count. A laptop asleep does not tick,
and on wake the idle reading says seconds: a gap since the last tick
longer than the Away setting is an absence too, back-dated to that tick
(only for timers running unchanged since it; tk_4b371500). On return a timer away for up
to three hours resumes by itself and the page says "Away 23 min, not
counted · Count it anyway"; a longer absence stays paused and asks.

**Working.** At any moment auto time goes to at most ONE project — the one
where the operator is actually working, so the sum of human time across all
projects never exceeds time at the computer (tk_cdad52a7):
- explicit signals come first, checked across EVERY project regardless of its
  timer mode:
  - a Slightly Parallel page or task window of the project is in front with
    input (``beat(…, "page")``);
  - the terminal window (/term, the desktop app) is in front on a tab of
    the project with input — keys, a paste, a click or the wheel
    (``beat(…, "window")``);
  - you type in one of its terminals (``beat(…, "terminal")``, from the
    terminal's socket, whichever page or window it is in);
  the project with the newest explicit signal within the grace (60 s) holds
  the operator's attention; if its mode is ``auto`` (and it is not on a break)
  it counts, and any other open auto span closes with no overlap; if its mode
  is ``remind`` or ``manual`` nothing steals the slot;
- files changing in a project's folder while you are at the keyboard (git
  status, read each tick — editors outside Slightly Parallel) count ONLY when
  no project has had an explicit signal for ``FILE_FALLBACK_QUIET_SEC`` (5 min),
  and again go to at most one ``auto`` project at a time.
A pause shorter than the grace (60 s) does not break the span. The span is
a time entry of its own, ``source: auto``, whose share is the *top-up*
above the manual timers running on that project: with a manual 10 %, auto
time adds 90 %, so every sum over entries stays right without knowing
about auto time at all. The span lands on the task in focus.

State that must survive a restart (open spans, timers this paused, the
notices) lives in ``timer/`` in the data root, which the watcher ignores.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import app_settings, clocktime, idle, timebreak
from .csvio import DamagedFile
from .db import ViewStore
from .file_safety import atomic_write

log = logging.getLogger("sp.timeauto")

TIMER_FILE_READ_RETRY_DELAY_S = 0.05
#: Tries of a timer file that is there but cannot be read (Windows holds a
#: file another program has open; an antivirus scan lasts a moment).
READ_TRIES = 4

TICK_SEC = 15
MODES = ("remind", "auto", "manual")
#: Who may send a beat through the route: the app's pages and the terminal window.
PAGE_SOURCES = ("page", "window")
#: Away this long or less: the timer resumes by itself on return.
RESUME_WITHIN_SEC = 3 * 3600
#: Files changing count only while someone is at the keyboard.
AT_KEYBOARD_SEC = 120
#: Files changing (editors outside SP) count only when no explicit beat arrived
#: in ANY project for at least this long (tk_cdad52a7).
FILE_FALLBACK_QUIET_SEC = 5 * 60
#: A task named this recently is still the one files and pages work on.
FOCUS_KEEP_SEC = 30 * 60


# Every moment kept carries its UTC offset (clocktime.py): in the hour the
# clocks go back a naive later moment read earlier (tk_3a363c87).
_iso = clocktime.iso
_parse = clocktime.parse


def suspended_seconds() -> float | None:
    """How long the machine has been suspended since boot, all told: a
    clock that counts through sleep minus one that stands still in it.
    A stalled tick or a wall-clock step (NTP) moves neither apart, so
    only a real sleep reads as one. Linux: CLOCK_BOOTTIME − CLOCK_MONOTONIC;
    macOS: CLOCK_MONOTONIC (counts asleep) − CLOCK_UPTIME_RAW (does not).
    Elsewhere (Windows: its monotonic clock may keep counting through
    sleep) None, and no sleep is ever seen: a running timer keeps counting,
    as before tk_4b371500 — the safe direction."""
    pairs = (("CLOCK_BOOTTIME", "CLOCK_MONOTONIC"), ("CLOCK_MONOTONIC", "CLOCK_UPTIME_RAW"))
    for counts, stands in pairs:
        a, b = getattr(time, counts, None), getattr(time, stands, None)
        if a is None or b is None:
            continue
        try:
            return max(0.0, time.clock_gettime(a) - time.clock_gettime(b))
        except OSError:
            continue
    return None


def _banked(row: dict[str, Any]) -> int:
    """A row's paused_total_sec as a number: the view reads 0, the CSV "0"."""
    try:
        return int(float(row.get("paused_total_sec") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


@dataclass
class Span:
    """An auto entry being written: its row, the top-up it carries, the
    task it counts for, and the last moment a signal was seen."""
    entry_id: str
    project: str
    top: int
    task_id: str
    last: str


class AutoTimer:
    def __init__(self, store: ViewStore, *, read_idle: Callable[[], tuple[float | None, str]] = idle.reading,
                 clock: Callable[[], float] = time.time,
                 read_suspended: Callable[[], float | None] = suspended_seconds,
                 write_gate: Callable[..., str] | None = None):
        self.store = store
        self.root = Path(store.data_root)
        self.read_idle = read_idle
        self.clock = clock   # tests move time by hand
        self.read_suspended = read_suspended
        self._write_gate = write_gate
        self._lock = threading.RLock()
        # In-memory beats, focus and sequence only. When nested, take _lock first.
        self._signals_lock = threading.Lock()
        self._beats: dict[str, dict[str, Any]] = {}      # project → {at, seq, task_id, source}
        self._seq = 0                                    # shared monotonic order for beats & file changes
        self._closed_seq = 0                             # watermark: new spans need sig_seq > _closed_seq
        self._focus: dict[str, tuple[str, float]] = {}   # project → (task_id, at)
        self._files: dict[str, tuple[str, float, int]] = {}  # project → (fingerprint, changed at, rev)
        self._file_sig_seen: dict[str, tuple[float, int]] = {}
        self._file_sig_seq: dict[str, int] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.spans: dict[str, Span] = {}
        self.paused: dict[str, str] = {}                  # entry id → paused_at this wrote
        self.away: dict[str, dict[str, Any]] = {}         # entry id → the notice
        # The last tick (Unix time, and suspended_seconds() then) and the
        # manual timers running then (entry id → paused_total_sec): a sleep
        # since it longer than Away is an absence. In memory only: a gap
        # while the server was stopped is not seen.
        self._last_tick: float | None = None
        self._last_suspended: float | None = None
        self._ticked_running: dict[str, int] = {}
        # modes.json as last read or written (None: never). Its lock keeps a
        # slow read from putting back what a write replaced; taken after _lock.
        self._modes_seen: dict[str, str] | None = None
        self._modes_lock = threading.RLock()
        self._load()

    # ------------------------------------------------------------ storage

    @property
    def folder(self) -> Path:
        return self.root / "timer"

    def _read(self, name: str) -> dict:
        """One of the timer's files: {} when it is not there; a file that is
        there and cannot be read (held open by another program on Windows,
        damaged) raises DamagedFile after a few tries, so no caller takes it
        as empty and writes the empty state back over it (P17)."""
        path = self.folder / name
        last: Exception | None = None
        for attempt in range(READ_TRIES):
            try:
                got = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(got, dict):
                    raise ValueError("not an object")
                return got
            except FileNotFoundError:
                return {}
            except (OSError, ValueError) as exc:
                last = exc
                if attempt + 1 < READ_TRIES:
                    time.sleep(TIMER_FILE_READ_RETRY_DELAY_S)
        raise DamagedFile(f"the timer's {name} cannot be read ({last}); nothing was changed")

    def _load(self) -> None:
        try:
            raw = self._read("state.json")
            self._unread = False
        except DamagedFile as exc:
            log.warning("%s", exc)
            raw, self._unread = {}, True
        self.spans = {k: Span(**v) for k, v in (raw.get("spans") or {}).items()}
        self.paused = dict(raw.get("paused") or {})
        self.away = dict(raw.get("away") or {})

    def _save(self) -> None:
        if getattr(self, "_unread", False):
            # The file was there and could not be read at start: read it
            # again before writing over it, or keep it and write nothing.
            try:
                kept = self._read("state.json")
            except DamagedFile as exc:
                log.warning("not saved: %s", exc)
                return
            self._unread = False
            for k, v in (kept.get("spans") or {}).items():
                self.spans.setdefault(k, Span(**v))
            for k, v in (kept.get("paused") or {}).items():
                self.paused.setdefault(k, v)
            for k, v in (kept.get("away") or {}).items():
                self.away.setdefault(k, v)
        self.folder.mkdir(parents=True, exist_ok=True)
        state = {"spans": {k: asdict(v) for k, v in self.spans.items()},
                 "paused": self.paused, "away": self.away}
        atomic_write(self.folder / "state.json", json.dumps(state, indent=1))

    def modes(self) -> dict[str, str]:
        """project → mode. A file that cannot be read now gives the modes
        last read, not none: none closed every open auto span on the tick."""
        with self._modes_lock:
            try:
                got = self._read("modes.json")
            except DamagedFile as exc:
                log.warning("%s", exc)
                return dict(self._modes_seen or {})
            self._modes_seen = {k: v for k, v in got.items() if v in MODES}
            return dict(self._modes_seen)

    def mode_of(self, project: str, cfg: dict[str, Any] | None = None) -> str:
        modes, default = self._modes_and_default(cfg or self._cfg())
        return modes.get(project) or default

    def _modes_and_default(self, cfg: dict[str, Any]) -> tuple[dict[str, str], str]:
        """The modes, and the mode of a project without one. While modes.json
        is there but was never read, that is ``remind``: under ``auto`` a
        project set to manual would start counting."""
        with self._modes_lock:
            modes = self.modes()
            return modes, "remind" if self._modes_seen is None else str(cfg["time.default_mode"])

    def set_mode(self, project: str, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        with self._lock:
            # Read strictly: a file that cannot be read is refused (409),
            # never written back holding this one project.
            with self._modes_lock:
                modes = {k: v for k, v in self._read("modes.json").items() if v in MODES}
                modes[project] = mode
                # Whole or not at all: a half-written file reads as "no modes",
                # and the tick then closes every auto span that was open.
                atomic_write(self.folder / "modes.json", json.dumps(modes, indent=1, sort_keys=True))
                self._modes_seen = modes
            if mode != "auto":
                self.suppress()
                if project in self.spans:
                    self._close(project, _parse(self.spans[project].last) or clocktime.now())
                    self._save()

    def _cfg(self) -> dict[str, Any]:
        try:
            return app_settings.load(self.root)
        except Exception:  # noqa: BLE001 — a bad settings file must not stop the clock
            return app_settings.defaults()

    # ------------------------------------------------------------ signals

    def suppress(self) -> None:
        """Advance the monotonic watermark so signals already seen cannot reopen
        an auto span until a strictly newer signal arrives (tk_cdad52a7)."""
        with self._lock, self._signals_lock:
            self._suppress_through(self._seq)

    def _suppress_through(self, seq: int) -> None:
        self._closed_seq = max(self._closed_seq, seq)

    def beat(self, project: str, task_id: str = "", source: str = "page") -> None:
        """Someone is working on `project` right now (and on `task_id`)."""
        if not project:
            return
        now = self.clock()
        with self._signals_lock:
            self._seq += 1
            self._beats[project] = {"at": now, "seq": self._seq, "task_id": task_id, "source": source}
            if task_id:
                self._focus[project] = (task_id, now)

    @staticmethod
    def _task_in_focus(focus: dict[str, tuple[str, float]], project: str, now: float) -> str:
        got = focus.get(project)
        return got[0] if got and now - got[1] <= FOCUS_KEEP_SEC else ""

    def _files_changed_at(self, project: str, folder: Path) -> float:
        """When files in the project's folder last changed (0: not seen)."""
        from .gitwork import git
        out = git(folder, "status", "--porcelain=v1", "-uall")
        if out is None:
            return 0.0
        h = hashlib.sha1()
        for line in out.splitlines()[:500]:
            h.update(line.encode())
            try:
                h.update(str((folder / line[3:].split(" -> ")[-1].strip('"')).stat().st_mtime_ns).encode())
            except OSError:
                pass
        fp = h.hexdigest()
        prev = self._files.get(project)
        at = prev[1] if prev else 0.0
        rev = prev[2] if prev else 0
        if prev is not None and prev[0] != fp:
            at = self.clock()
            rev += 1
        self._files[project] = (fp, at, rev)
        return at

    def _file_signals(self, cfg: dict[str, Any], idle_sec: float | None) -> dict[str, float]:
        """project → when its files last changed, across every registered
        project folder (so edits in a remind/manual folder still outrank older
        changes in an auto folder) while someone is at the keyboard and at
        least one project uses auto mode. Asked of git, so never under the
        lock: a page's beat waits on that lock, and git may take seconds."""
        from .termlib import registered_project_dirs
        if idle_sec is None or idle_sec >= AT_KEYBOARD_SEC:
            return {}
        folders = registered_project_dirs(self.root)
        if not folders:
            return {}
        modes, default = self._modes_and_default(cfg)
        if not any((modes.get(project) or default) == "auto" for project in folders):
            return {}
        return {project: self._files_changed_at(project, folder) for project, folder in folders.items()}

    # ------------------------------------------------------------ the rows

    def _running_manual(self, project: str = "") -> list[dict[str, Any]]:
        from .entities import ENTITIES
        view = ENTITIES["time_entry"].view
        where = "COALESCE(ended_at, '') = '' AND COALESCE(CAST(source AS VARCHAR), '') <> 'auto'"
        if project:
            return self.store.query(f"SELECT * FROM {view} WHERE {where} AND project = ?", (project,))
        return self.store.query(f"SELECT * FROM {view} WHERE {where}")

    def _sprint_of(self, task_id: str) -> str:
        if not task_id:
            return ""
        from .entities import ENTITIES
        rows = self.store.query(f"SELECT sprint_id FROM {ENTITIES['task'].view} WHERE id = ?", (task_id,))
        return str((rows[0].get("sprint_id") if rows else "") or "")

    def _open(self, project: str, top: int, task_id: str, start: datetime) -> None:
        from .date_utils import today_yymm_dd
        from .entities import ENTITIES
        from .entitylib import create_entity
        payload = {
            "created_date": today_yymm_dd(), "created_time": start.strftime("%H:%M"),
            "project": project, "agent_id": "operator",
            "started_at": _iso(start), "ended_at": "", "paused_at": "",
            "paused_total_sec": 0, "duration_min": 0, "share_pct": top,
            "goal_id": "", "sprint_id": self._sprint_of(task_id), "note": "",
            "task_id": task_id, "source": "auto",
        }
        made = create_entity(self.store, ENTITIES["time_entry"], payload)
        self.spans[project] = Span(str(made["metadata"]["id"]), project, top, task_id, _iso(start))

    def _close(self, project: str, end: datetime) -> None:
        from .timelib import _delete, _patch
        span = self.spans.pop(project, None)
        if span is None:
            return
        rows = self._rows(span.entry_id)
        if not rows or str(rows[0].get("ended_at") or ""):
            return
        start = _parse(str(rows[0].get("started_at") or ""))
        mins = round(max(0.0, (end - start).total_seconds()) / 60) if start else 0
        try:
            if mins < 1:
                _delete(self.store, span.entry_id)   # a glance is not work
            else:
                _patch(self.store, span.entry_id, {"ended_at": _iso(end), "duration_min": str(mins)})
        except Exception as exc:  # noqa: BLE001 — a vanished row is closed already
            log.info("auto span %s: %s", span.entry_id, exc)

    def _rows(self, entry_id: str) -> list[dict[str, Any]]:
        from .entities import ENTITIES
        return self.store.query(f"SELECT * FROM {ENTITIES['time_entry'].view} WHERE id = ?", (entry_id,))

    def recover(self) -> None:
        """After a restart: spans left open close where they were last seen;
        an auto row nobody holds any more is removed (it cannot be timed)."""
        from .entities import ENTITIES
        from .timelib import _delete
        with self._lock:
            for project, span in list(self.spans.items()):
                self._close(project, _parse(span.last) or clocktime.now())
            held = {s.entry_id for s in self.spans.values()}
            for r in self.store.query(
                f"SELECT id FROM {ENTITIES['time_entry'].view} WHERE COALESCE(ended_at, '') = '' "
                "AND CAST(source AS VARCHAR) = 'auto'"
            ):
                if r["id"] not in held:
                    try:
                        _delete(self.store, str(r["id"]))
                    except Exception:  # noqa: BLE001
                        pass
            self._save()

    # ------------------------------------------------------------ the tick

    def tick(self, now: datetime | None = None) -> None:
        now = clocktime.aware(now) if now else clocktime.at(self.clock())
        cfg = self._cfg()
        idle_sec, _how = self.read_idle()
        changed = self._file_signals(cfg, idle_sec)
        with self._lock:
            before = json.dumps([{k: asdict(v) for k, v in self.spans.items()}, self.paused, self.away], sort_keys=True)
            self._away(now, cfg, idle_sec)
            self._working(now, cfg, idle_sec, changed)
            after = json.dumps([{k: asdict(v) for k, v in self.spans.items()}, self.paused, self.away], sort_keys=True)
            if before != after:
                self._save()

    def _away(self, now: datetime, cfg: dict[str, Any], idle_sec: float | None) -> None:
        if not cfg.get("time.idle_pause", True) or idle_sec is None:
            self._last_tick, self._last_suspended, self._ticked_running = None, None, {}
            return
        suspended = self.read_suspended()
        self._away_rule(now, cfg, idle_sec, suspended)
        # Remembered after the pauses and the resumes of this tick: a timer
        # resumed just now is running, and a sleep before the next tick is
        # measured from here.
        self._last_tick, self._last_suspended = now.timestamp(), suspended
        self._ticked_running = {str(r["id"]): _banked(r)
                                for r in self._running_manual() if not str(r.get("paused_at") or "")}

    def _away_rule(self, now: datetime, cfg: dict[str, Any], idle_sec: float,
                   suspended: float | None) -> None:
        from .timelib import _patch, time_resume_row
        limit = int(cfg.get("time.idle_minutes") or 10) * 60
        last_tick, ticked = self._last_tick, self._ticked_running
        # Asleep, not only a late tick: the suspended time since the last
        # tick, not the wall gap, must pass the limit.
        was = self._last_suspended
        slept = (last_tick is not None and suspended is not None and was is not None
                 and suspended - was > limit)
        if idle_sec >= limit or slept:
            away_sec = max(idle_sec, now.timestamp() - last_tick) if slept and last_tick is not None else idle_sec
            last_input = now - timedelta(seconds=int(away_sec))
            for r in self._running_manual():
                entry_id = str(r["id"])
                if str(r.get("paused_at") or "") or entry_id in self.paused:
                    continue
                seen = ticked.get(entry_id) if idle_sec < limit else None
                if idle_sec < limit and seen != _banked(r):
                    continue   # started, or paused and resumed, during the gap: the user's
                started = _parse(str(r.get("started_at") or "")) or last_input
                at = _iso(max(last_input, started))
                got = _patch(self.store, entry_id, lambda row, at=at, seen=seen: (
                    {} if str(row.get("ended_at") or "") or str(row.get("paused_at") or "")
                    or (seen is not None and _banked(row) != seen)
                    else {"paused_at": at}))
                if got.get("paused_at") == at:
                    self.paused[entry_id] = at
        if idle_sec >= limit:
            return
        if idle_sec >= 60 or not self.paused:
            return
        back = now - timedelta(seconds=int(idle_sec))
        for entry_id, at in list(self.paused.items()):
            self.paused.pop(entry_id)
            rows = self._rows(entry_id)
            if not rows or str(rows[0].get("ended_at") or "") or str(rows[0].get("paused_at") or "") != at:
                continue   # stopped, resumed or moved by hand meanwhile
            gap = int((back - (_parse(at) or back)).total_seconds())
            long = gap > RESUME_WITHIN_SEC
            if not long:
                time_resume_row(self.store, rows[0], now)
            self.away[entry_id] = {"entry_id": entry_id, "project": rows[0].get("project"),
                                   "from": at, "to": _iso(back), "sec": gap, "long": long}

    def _span_start(self, span: Span) -> datetime | None:
        rows = self._rows(span.entry_id)
        return _parse(str(rows[0].get("started_at") or "")) if rows else None

    def _covered_by_recent_manual(self, project: str, seen: datetime, wall: float) -> bool:
        """True if a completed manual timer on `project` already ran after
        `seen` (e.g. started and stopped within grace with no tick in between):
        a pre-manual beat must not retroactively open an auto span over it."""
        from .entities import ENTITIES
        view = ENTITIES["time_entry"].view
        rows = self.store.query(
            f"SELECT started_at, ended_at FROM {view} "
            "WHERE project = ? AND COALESCE(ended_at, '') <> '' "
            "AND COALESCE(CAST(source AS VARCHAR), '') <> 'auto'",
            (project,),
        )
        for r in rows:
            ended = _parse(str(r.get("ended_at") or ""))
            started = _parse(str(r.get("started_at") or ""))
            if ended is not None and ended > seen and (started is None or started.timestamp() <= wall):
                return True
        return False

    def _pick_active(
        self,
        wall: float,
        grace: int,
        modes: dict[str, str],
        default: str,
        folders: dict[str, Path],
        changed: dict[str, float],
        beats: dict[str, dict[str, Any]],
        focus: dict[str, tuple[str, float]],
    ) -> tuple[str, float, str, int] | None:
        """Pick the single project (if any) receiving auto-time right now:
        ``(project, signal_ts, task_id, sig_seq)`` or ``None`` (tk_cdad52a7).

        Ordering uses monotonic ``seq`` (not wall-clock ``at``) so a backward
        clock jump never lets an old beat or file edit block newer work; any
        timestamp in the future (``at > wall``) is treated as stale. Both
        explicit beats and file changes pick the newest project across ALL
        projects BEFORE checking ``mode == "auto"`` or ``timebreak.held``.
        """
        latest_explicit: tuple[int, str, float, dict[str, Any]] | None = None
        for project, beat in beats.items():
            seq = int(beat.get("seq") or 0)
            at = float(beat["at"])
            if latest_explicit is None or (seq, project) > (latest_explicit[0], latest_explicit[1]):
                latest_explicit = (seq, project, at, beat)

        file_quiet = max(grace, FILE_FALLBACK_QUIET_SEC)
        latest_explicit_at = 0.0
        if latest_explicit is not None:
            beat_seq, project, beat_at, beat = latest_explicit
            age = wall - beat_at
            if beat_at > 0 and age >= 0:
                latest_explicit_at = beat_at
                if age <= grace:
                    if (modes.get(project) or default) != "auto" or timebreak.held(self, project):
                        return None
                    task = str(beat.get("task_id") or "") or self._task_in_focus(focus, project, wall)
                    return (project, beat_at, task, beat_seq)
                if age < file_quiet:
                    return None

        best_file: tuple[int, int, str, float] | None = None
        for project in sorted(set(folders) | set(changed)):
            at = float(changed.get(project, 0.0))
            age = wall - at
            if at <= 0 or age < 0 or age > grace:
                continue
            if latest_explicit_at > 0 and at - latest_explicit_at < file_quiet:
                continue
            seq = self._file_sig_seq.get(project, 0)
            keep = 1 if project in self.spans else 0
            cand = (seq, keep, project, at)
            if best_file is None or (cand[0], cand[1]) > (best_file[0], best_file[1]):
                best_file = cand
        if best_file is None:
            return None
        file_seq, _keep, project, file_at = best_file
        if (modes.get(project) or default) != "auto" or timebreak.held(self, project):
            return None
        return (project, file_at, self._task_in_focus(focus, project, wall), file_seq)

    def _working(self, now: datetime, cfg: dict[str, Any], idle_sec: float | None,
                 changed: dict[str, float] | None = None) -> None:
        from .termlib import registered_project_dirs
        grace = int(cfg.get("time.grace_seconds") or 60)
        limit = int(cfg.get("time.idle_minutes") or 10) * 60
        present = idle_sec is None or idle_sec < limit
        if changed is None:
            changed = self._file_signals(cfg, idle_sec)
        # Stamp newly observed file changes with one monotonic seq per tick so
        # later-tick changes always outrank earlier ones (even after a clock jump)
        # while same-tick changes tie on seq and preserve an already-open span.
        new_files: list[tuple[str, tuple[float, int]]] = []
        for p, at in sorted(changed.items()):
            at_f = float(at)
            rec = self._files.get(p)
            rev = rec[2] if rec is not None and rec[1] == at_f else 0
            sig = (at_f, rev)
            if at_f > 0 and self._file_sig_seen.get(p) != sig:
                new_files.append((p, sig))
        with self._signals_lock:
            wall = self.clock()
            beats, focus = self._beats.copy(), self._focus.copy()
            if new_files:
                self._seq += 1
                for p, sig in new_files:
                    self._file_sig_seen[p] = sig
                    self._file_sig_seq[p] = self._seq

            # A beat during disk I/O belongs to the next tick, even if this one closes a span.
            observed_seq = self._seq

        modes, default = self._modes_and_default(cfg)
        folders = registered_project_dirs(self.root)
        active = (
            self._pick_active(wall, grace, modes, default, folders, changed, beats, focus)
            if present else None
        )
        winner = active[0] if active is not None else ""
        seen = clocktime.at(active[1]) if active is not None else None
        sig_seq = active[3] if active is not None else 0

        for project in sorted(list(self.spans)):
            if project == winner:
                continue
            span = self.spans[project]
            span_start = self._span_start(span)
            end = _parse(span.last) or now
            # Preserve a real beat on the leaving project that arrived between
            # 15 s ticks before the switch (only while present, not on away).
            if present:
                b = beats.get(project)
                if b is not None:
                    b_at = float(b["at"])
                    if 0 < b_at <= wall and b_at > end.timestamp():
                        end = clocktime.at(b_at)
            # Clamp end <= seen on normal forward switches so spans never overlap,
            # but never clamp across a backward wall-clock jump (seen < span_start).
            if seen is not None and end > seen and (span_start is None or seen >= span_start):
                end = seen
            self._close(project, end)
            if sig_seq > 0:
                self._closed_seq = max(self._closed_seq, sig_seq - 1)

        if active is None:
            self._suppress_through(observed_seq)
            return
        project, _signal_ts, task, sig_seq = active
        assert seen is not None
        base = sum(int(r.get("share_pct") or 100) for r in self._running_manual(project)
                   if not str(r.get("paused_at") or ""))
        top = max(0, 100 - base)
        span = self.spans.get(project)
        span_start = self._span_start(span) if span is not None else None
        if span and span_start is not None and seen < span_start:
            self._close(project, _parse(span.last) or now)
            span = None
        elif span and (span.top != top or (task and task != span.task_id)):
            self._close(project, seen)
            span = None
        if top <= 0:
            self._suppress_through(observed_seq)
            return
        if span is None:
            if sig_seq <= self._closed_seq:
                return
            if self._covered_by_recent_manual(project, seen, wall):
                self._suppress_through(observed_seq)
                return
            self._open(project, top, task, seen)
        else:
            span.last = _iso(max(seen, _parse(span.last) or seen))

    # ------------------------------------------------------------ reading

    def status(self) -> dict[str, Any]:
        cfg = self._cfg()
        modes, default = self._modes_and_default(cfg)
        idle_sec, how = self.read_idle()
        grace = int(cfg.get("time.grace_seconds") or 60)
        with self._lock:
            with self._signals_lock:
                beats = self._beats.copy()
            return {
                "idle_sec": None if idle_sec is None else int(idle_sec),
                "idle_source": how,
                "idle_pause": bool(cfg.get("time.idle_pause", True)),
                "idle_minutes": int(cfg.get("time.idle_minutes") or 10),
                "grace_seconds": grace,
                "default_mode": default,
                "modes": modes,
                "working": [{"project": s.project, "entry_id": s.entry_id, "task_id": s.task_id, "top": s.top}
                            for s in self.spans.values()],
                "away": list(self.away.values()),
                # The last beat per project: where it came from and how long ago.
                "signals": [{"project": p, "source": b["source"], "task_id": b["task_id"],
                             "sec_ago": max(0, int(self.clock() - b["at"]))}
                            for p, b in sorted(beats.items())],
            }

    def dismiss(self, entry_id: str) -> dict[str, Any] | None:
        with self._lock:
            got = self.away.pop(entry_id, None)
            if got is not None:   # an unknown entry is a 404 that writes nothing
                self._save()
            return got

    # ------------------------------------------------------------ the thread

    def start(self) -> None:
        self.recover()

        def run() -> None:
            while not self._stop.wait(TICK_SEC):
                try:
                    if self._write_gate is None:
                        self.tick()
                    else:
                        self._write_gate(lambda _root: self.tick(), blocking=False, expected_root=self.root)
                except Exception:  # noqa: BLE001 — the clock keeps going
                    log.exception("time tick failed")

        self._thread = threading.Thread(target=run, name="sp-timeauto", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            closed = False
            for project, span in list(self.spans.items()):
                self._close(project, _parse(span.last) or clocktime.now())
                closed = True
            if closed or self._thread is not None:
                self._save()


_of_lock = threading.Lock()


def of(app: Any) -> AutoTimer:
    """The app's shared timer (create_app makes it before the first request;
    the lock keeps concurrent first asks on a reset app from making two)."""
    timer = getattr(app.state, "timer", None)
    if timer is None:
        with _of_lock:
            timer = getattr(app.state, "timer", None)
            if timer is None:
                timer = AutoTimer(
                    app.state.store,
                    write_gate=getattr(app.state, "run_background_write", None),
                )
                app.state.timer = timer
    return timer
