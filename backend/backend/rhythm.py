"""A chat's rhythm for the terminal window's tabs.

Six dots on each tab are the chat's last six clock hours, oldest first; the
current hour, still running, is the last. For each hour this counts what
Slightly Parallel already keeps for the chat, read cheaply:

* ``msgs`` — messages: the operator's (a turn's start) and the agent's
  answers (a turn's end), from ``turns.jsonl`` (the capture hook's stamp);
  an answer only ``work.jsonl`` timed counts its end;
* ``commits`` — commits in the chat's repository tied to the chat: signed
  ``Agent: <this chat>``, or unsigned and naming one of the chat's tasks in
  ``Task:``, or listed in the chat's own per-turn stamps (``work.jsonl``)
  and signed by no other agent; by author time;
* ``tasks`` — the chat's tasks (named in its turns) moved to done in the
  hour (``task_events``: a status change to done);
* ``tokens`` — the main agent's new input + output of the turns whose last
  message fell in the hour (``usage.jsonl``, the Usage page's sums).

What the dots draw from these (the weights) is the page's business. Files
are read once per change: every answer is kept per file version, the
commits per HEAD (gitwork's log cache), so a poll every 5 s costs a stat
per file.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from . import gitwork, turntimes, usagelib
from .app_settings import MAX_TERMINAL_SESSIONS
from .db import ViewStore
from .entities import DONE_STATUSES
from .hookshared import ping_turn_numbers
from .viewrows import JOINED_IDS, joined_ids, rows_or_empty

#: How many periods, and how long each is.
PERIODS = 6
PERIOD = timedelta(hours=1)

_lock = threading.Lock()
# folder → (file versions, [(kind, moment)]) — kind "msg" or "tok:<n>".
_points: dict[str, tuple[tuple, list[tuple[str, datetime, int]]]] = {}
# chat_path → (cached read_stamps dict object, frozenset of non-empty stamped SHAs).
_stamped: dict[str, tuple[dict[int, dict[str, Any]], frozenset[str]]] = {}
_RepoSlice = tuple[dict[str, list[tuple[int, datetime]]], list[tuple[int, str, frozenset[str], datetime]]]


def _moment(v: Any) -> datetime | None:
    return usagelib._moment(v)


def periods(now: datetime) -> list[datetime]:
    """The starts of the six periods, oldest first: clock hours, the last
    the hour ``now`` is in."""
    top = now.replace(minute=0, second=0, microsecond=0)
    return [top - PERIOD * (PERIODS - 1 - i) for i in range(PERIODS)]


def slot(starts: list[datetime], at: datetime | None) -> int | None:
    """The period ``at`` falls in, or None (before the first, or after the last's end)."""
    if at is None or at < starts[0] or at >= starts[-1] + PERIOD:
        return None
    return min(int((at - starts[0]) / PERIOD), PERIODS - 1)


def _version(folder: Path) -> tuple:
    out = []
    for name in ("chat.md", turntimes.FILE, "work.jsonl", usagelib.USAGE_FILE):
        try:
            st = (folder / name).stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _folder_points(folder: Path) -> list[tuple[str, datetime, int]]:
    """Every message moment and every turn's tokens of a chat folder, kept per file version."""
    key = str(folder)
    ver = _version(folder)
    with _lock:
        hit = _points.get(key)
    if hit is not None and hit[0] == ver:
        return hit[1]
    pts: list[tuple[str, datetime, int]] = []
    hooked: set[int] = set()
    pings = ping_turn_numbers(folder / "chat.md")
    for rec in turntimes._lines(folder / turntimes.FILE):
        n = rec.get("turn")
        if not isinstance(n, int) or n in hooked:
            continue          # a second stamp of a turn (a helper's report): one answer
        hooked.add(n)
        if rec.get("ping"):
            pings.add(n)
        if n in pings:
            continue
        for k in ("start", "end"):
            at = _moment(rec.get(k))
            if at is not None:
                pts.append(("msg", at, 1))
    for rec in turntimes._lines(folder / "work.jsonl"):
        n = rec.get("turn")
        if isinstance(n, int) and n not in hooked and n not in pings:
            hooked.add(n)
            at = _moment(rec.get("at"))
            if at is not None:
                pts.append(("msg", at, 1))
    cu = usagelib.chat_usage(folder / usagelib.USAGE_FILE, with_buckets=False)
    for n, t in (cu.get("turns") or {}).items():
        if n in pings:
            continue
        at = _moment(t.get("at"))
        main = t.get("main") or {}
        tok = int(main.get("new") or 0) + int(main.get("output") or 0)
        if at is not None and tok > 0:
            pts.append(("tok", at, tok))
    with _lock:
        _points[key] = (ver, pts)
        if len(_points) > 2000:
            _points.pop(next(iter(_points)))
    return pts


def _stamped_shas(chat_path: Path) -> frozenset[str]:
    """Non-empty commit SHAs from ``work.jsonl``, cached by the identity of
    ``gitwork.read_stamps(chat_path)``'s cached dict (0 extra stat() calls and
    automatic invalidation on work.jsonl change, gitwork.forget(), or test stubs)."""
    stamps = gitwork.read_stamps(chat_path)
    key = str(chat_path)
    with _lock:
        hit = _stamped.get(key)
        if hit is not None and hit[0] is stamps:
            return hit[1]
    shas = frozenset(
        sha
        for st in stamps.values()
        for sha in (st.get("commits") or [])
        if isinstance(sha, str) and sha
    )
    with _lock:
        _stamped[key] = (stamps, shas)
        if len(_stamped) > 2000:
            _stamped.pop(next(iter(_stamped)))
    return shas


def _build_repo_slice(repo: Path, since: datetime) -> _RepoSlice:
    by_agent: dict[str, list[tuple[int, datetime]]] = {}
    unsigned: list[tuple[int, str, frozenset[str], datetime]] = []
    for idx, c in enumerate(gitwork.commit_metadata(repo)):   # commit order can differ from author time
        if c.at < since:
            continue
        if c.agent:
            by_agent.setdefault(c.agent, []).append((idx, c.at))
        else:
            unsigned.append((idx, c.sha, frozenset(c.tasks), c.at))
    return by_agent, unsigned


def _commits(
    chat_path: Path,
    aid: str,
    tasks: set[str],
    since: datetime,
    *,
    repo_slices: dict[tuple[Path, datetime], _RepoSlice] | None = None,
) -> list[datetime]:
    """When each commit tied to the chat was made, since ``since``."""
    repo = gitwork.repo_for_chat(chat_path)
    if repo is None:
        return []
    if repo_slices is None:
        by_agent, unsigned = _build_repo_slice(repo, since)
    else:
        slice_key = (repo, since)
        sl = repo_slices.get(slice_key)
        if sl is None:
            sl = _build_repo_slice(repo, since)
            repo_slices[slice_key] = sl
        by_agent, unsigned = sl
    signed = by_agent.get(aid, ())
    if not unsigned:
        return [at for _, at in signed]
    matched = list(signed)
    had_signed = bool(signed)
    added_unsigned = False
    stamped: frozenset[str] | None = None
    for idx, sha, c_tasks, at in unsigned:
        if tasks and not tasks.isdisjoint(c_tasks):
            matched.append((idx, at))
            added_unsigned = True
            continue
        if stamped is None:
            stamped = _stamped_shas(chat_path)
        if stamped and any(sha.startswith(s) or s.startswith(sha) for s in stamped):
            matched.append((idx, at))
            added_unsigned = True
    if had_signed and added_unsigned:
        matched.sort(key=lambda item: item[0])
    return [at for _, at in matched]


def closed_at(store: Any, task_ids: Iterable[str], since: datetime) -> dict[str, list[datetime]]:
    """task → the moments it was moved to done since ``since``. One query for every chat."""
    ids = sorted({t for t in task_ids if t})
    if not ids:
        return {}
    done = ",".join("?" * len(DONE_STATUSES))
    out: dict[str, list[datetime]] = {}
    for r in rows_or_empty(
        store,
        "SELECT task_id, timestamp FROM task_events_mutual WHERE field = 'status' "
        f"AND lower(trim(new_value)) IN ({done}) AND timestamp >= ? AND task_id IN ({JOINED_IDS})",
        (*DONE_STATUSES, since.strftime("%Y-%m-%dT%H:%M:%S"), joined_ids(ids)),
    ):
        at = _moment(r.get("timestamp"))
        if at is not None:
            out.setdefault(str(r["task_id"]), []).append(at)
    return out


def rhythm(
    agent: dict[str, Any],
    tasks: set[str],
    closed: dict[str, list[datetime]],
    now: datetime,
    *,
    _repo_slices: dict[tuple[Path, datetime], _RepoSlice] | None = None,
) -> dict[str, Any]:
    """``{period_min, periods: [{start, end, msgs, commits, tasks, tokens}] × 6}``, oldest first."""
    starts = periods(now)
    rows = [{"start": usagelib._iso(s), "end": usagelib._iso(s + PERIOD), "msgs": 0, "commits": 0, "tasks": 0, "tokens": 0}
            for s in starts]
    folder = usagelib.chat_folder(agent)
    if folder is not None:
        for kind, at, n in _folder_points(folder):
            i = slot(starts, at)
            if i is None:
                continue
            if kind == "msg":
                rows[i]["msgs"] += n
            else:
                rows[i]["tokens"] += n
        for at in _commits(
            folder / "chat.md",
            str(agent.get("agent_id") or ""),
            tasks,
            starts[0],
            repo_slices=_repo_slices,
        ):
            i = slot(starts, at)
            if i is not None:
                rows[i]["commits"] += 1
    for tid in tasks:
        # A task moved to done twice in the window (reopened, closed again) counts once, at its last close.
        moments = [at for at in closed.get(tid, []) if slot(starts, at) is not None]
        if moments:
            rows[slot(starts, max(moments))]["tasks"] += 1  # type: ignore[index]
    return {"period_min": int(PERIOD.total_seconds() // 60), "periods": rows}


def forget() -> None:
    """Drop the cache — for tests."""
    with _lock:
        _points.clear()
        _stamped.clear()


log = logging.getLogger("backend.rhythm")
_REFRESH_SECONDS = 5.0
_RETRY_SECONDS = 10.0
_BATCH_SECONDS = 15.0
_RhythmKey = tuple[str, str, str]
_RhythmSubject = tuple[dict[str, Any], set[str]]
_RhythmValue = dict[str, Any]
_RhythmBatch = dict[_RhythmKey, _RhythmSubject]


class TabRhythm:
    """The last completed rhythm for each current tab, owned by one app.

    A poll may schedule a refresh, but only the worker runs history reads.
    Each run has at most the terminal session limit of subjects and yields
    between chats once its time budget is spent. A later poll puts the
    least recently refreshed chat first.
    """

    def __init__(self, store: ViewStore) -> None:
        self._store = store
        self._condition = threading.Condition()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._pending: tuple[ViewStore, _RhythmBatch] | None = None
        self._values: dict[_RhythmKey, _RhythmValue] = {}
        self._next_refresh: dict[_RhythmKey, float] = {}

    def start(self) -> None:
        with self._condition:
            if self._thread is not None:
                return
            self._stopped.clear()
            self._thread = threading.Thread(target=self._work, name="sp-terminal-rhythm", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._condition:
            worker = self._thread
            self._stopped.set()
            self._pending = None
            self._condition.notify()
        if worker is not None:
            worker.join()
        with self._condition:
            self._thread = None

    def reset(self, store: ViewStore) -> None:
        with self._condition:
            self._store = store
            self._values.clear()
            self._pending = None
            self._next_refresh.clear()

    def for_tabs(self, store: ViewStore, subjects: dict[str, _RhythmSubject]) -> dict[str, _RhythmValue]:
        keys = {
            sid: (str(agent.get("project") or ""), str(agent.get("agent_id") or ""), str(agent.get("_chat_path") or ""))
            for sid, (agent, _) in subjects.items()
        }
        with self._condition:
            if store is not self._store or self._stopped.is_set():
                return {}
            ready = {sid: self._values[key] for sid, key in keys.items() if key in self._values}
            if self._thread is not None and not self._running and self._pending is None:
                active = {key: subjects[sid] for sid, key in keys.items()}
                self._values = {key: value for key, value in self._values.items() if key in active}
                self._next_refresh = {key: due for key, due in self._next_refresh.items() if key in active}
                now = time.monotonic()
                due = sorted(
                    (key for key in active if self._next_refresh.get(key, 0.0) <= now),
                    key=lambda key: self._next_refresh.get(key, 0.0),
                )
                if due:
                    self._pending = store, {key: active[key] for key in due[:MAX_TERMINAL_SESSIONS]}
                    self._condition.notify()
            return ready

    def _work(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending is not None or self._stopped.is_set())
                if self._stopped.is_set():
                    return
                assert self._pending is not None
                store, batch = self._pending
                self._pending = None
                self._running = True
            try:
                values, failed = self._calculate(store, batch)
            except Exception:  # noqa: BLE001 — keep published values while a shared read is unavailable
                log.warning("terminal rhythm refresh failed", exc_info=True)
                values, failed = {}, set(batch)
            with self._condition:
                self._running = False
                if store is self._store and not self._stopped.is_set():
                    finished = time.monotonic()
                    self._values.update(values)
                    self._next_refresh.update({key: finished + _REFRESH_SECONDS for key in values})
                    self._next_refresh.update({key: finished + _RETRY_SECONDS for key in failed})

    def _calculate(
        self, store: ViewStore, batch: _RhythmBatch,
    ) -> tuple[dict[_RhythmKey, _RhythmValue], set[_RhythmKey]]:
        deadline = time.monotonic() + _BATCH_SECONDS
        now = usagelib.now()
        since = periods(now)[0]
        values: dict[_RhythmKey, _RhythmValue] = {}
        failed: set[_RhythmKey] = set()
        with store.read_request():
            closed = closed_at(store, {task for _, tasks in batch.values() for task in tasks}, since)
            repo_slices: dict[tuple[Path, datetime], _RepoSlice] = {}
            for key, (agent, tasks) in batch.items():
                if self._stopped.is_set() or store is not self._store:
                    break
                if (values or failed) and time.monotonic() >= deadline:
                    break
                try:
                    values[key] = rhythm(agent, tasks, closed, now, _repo_slices=repo_slices)
                except Exception:  # noqa: BLE001 — defer this chat and continue the batch
                    log.warning("terminal rhythm refresh failed for %s/%s", key[0], key[1], exc_info=True)
                    failed.add(key)
        return values, failed
