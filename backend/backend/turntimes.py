"""When each turn of a chat ended — the agent's working time.

``chat.md`` stamps when a turn *starts* (the prompt). When the agent's
answer *ended* is kept beside it, from three sources, best first:

- ``turns.jsonl`` — the capture hook writes ``{turn, start, end}`` at every
  answer (source ``hook``), and the backfill below writes the same for
  older chats (source ``transcript``);
- ``work.jsonl`` — the git stamp, written at every answer in a repository
  (its ``at`` is the answer's end), for chats older than the hook's line.

A turn's *working* time is not its span: ``active_sec`` sums the
stretches between the turn's messages and tool results, leaving out any
silence over ``ACTIVE_GAP_SEC`` — a laptop asleep, or the agent waiting on
a helper, is not working. The hook writes it; the backfill computes it.
A turn with no end anywhere is unknown; sessions.py counts it as an
estimate and says so.

**Backfill.** Claude Code keeps its own transcript of every session, one
JSON record per message with a timestamp. For every turn the hook did not
time, the answer's end is the last assistant record after the turn's prompt
and before whatever came next — the next captured turn, or a prompt in the
transcript the capture skipped (a task notification): work the agent does
for a notification is not the turn's (background helpers are agents of
their own). The backfill's own lines are recomputed each run; the hook's
are never touched.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

log = logging.getLogger("sp.turntimes")

BACKFILL_TURN_LOCK_TIMEOUT_S = 2.0
BUSY_RETRY_BUDGET_S = 60.0
BUSY_RETRY_POLL_S = 0.1
BACKFILL_CHECKPOINT = ".turntimes-backfill.json"
_BACKFILL_VERSION = "turntimes/1"

FILE = "turns.jsonl"
#: The one number: the capture hook loads this file by path and reads it here.
ACTIVE_GAP_SEC = 20 * 60


def _parse(ts: Any) -> datetime | None:
    try:
        # A copy of hookshared.parse_iso_z, held equal by test_one_of_each.py.
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is not None:
        d = d.astimezone().replace(tzinfo=None)
    return d


def _lines(path: Path, *, strict: bool = False, missing_ok: bool = False) -> Iterator[dict[str, Any]]:
    """Each JSON object of a JSON-lines file, read one line at a time. A
    Claude Code transcript runs to hundreds of MB: read whole and parsed into
    one list it took the server from 200 MB to 2.5 GB at every start, and
    glibc kept most of it after (docs/running.md)."""
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError as exc:
        if strict and not (missing_ok and isinstance(exc, FileNotFoundError)):
            raise
        return
    with fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                yield rec


class Timed:
    """What is known of one turn's answer."""
    __slots__ = ("end", "active_sec", "busy", "helper_sec")

    def __init__(self, end: datetime, active_sec: int | None = None,
                 busy: list[tuple[datetime, datetime]] | None = None, helper_sec: int = 0):
        self.end, self.active_sec, self.busy, self.helper_sec = end, active_sec, busy, helper_sec


def times(chat_dir: Path, *, strict: bool = False) -> dict[int, Timed]:
    """turn → what is known of its answer, from the best source there is.
    ``strict``: a file that is there and cannot be opened raises."""
    out: dict[int, Timed] = {}
    for rec in _lines(chat_dir / "work.jsonl", strict=strict, missing_ok=True):
        at = _parse(rec.get("at"))
        if at is not None and isinstance(rec.get("turn"), int):
            out[rec["turn"]] = Timed(at)
    for rec in _lines(chat_dir / FILE, strict=strict, missing_ok=True):   # the hook's own stamp wins
        if rec.get("ping"):
            n = rec.get("turn")
            if isinstance(n, int):
                out.pop(n, None)
            continue
        at = _parse(rec.get("end"))
        if at is None or not isinstance(rec.get("turn"), int):
            continue
        active = rec.get("active_sec")
        busy = None
        if isinstance(rec.get("busy"), list):
            pairs = ((_parse(x[0]), _parse(x[1])) for x in rec["busy"] if isinstance(x, list) and len(x) == 2)
            busy = [(a, b) for a, b in pairs if a and b]
        timed = Timed(at, int(active) if isinstance(active, (int, float)) else None,
                      busy, int(rec.get("helper_sec") or 0))
        before = out.get(rec["turn"])
        if before is not None and before.busy is not None and before.end <= at:
            # A second hook stamp for the turn: the reply after the tool woke
            # the agent itself (a helper's report). The turn's answer ran on:
            # its stretches add up, its end is the later one.
            timed.busy = before.busy + (busy or [])
            if before.active_sec is not None or timed.active_sec is not None:
                timed.active_sec = (before.active_sec or 0) + (timed.active_sec or 0)
            timed.helper_sec += before.helper_sec
        out[rec["turn"]] = timed
    return out


def active_seconds(points: list[datetime], start: datetime, end: datetime) -> int:
    """Seconds between the turn's message times, long silences left out."""
    inside = sorted(p for p in points if start <= p <= end)
    edge = [start, *inside, end]
    return int(sum(g for g in ((b - a).total_seconds() for a, b in zip(edge, edge[1:])) if g <= ACTIVE_GAP_SEC))


def signature(chat_dir: Path) -> tuple:
    """Changes when an end is added — part of a chat's cache key."""
    sig = []
    for name in (FILE, "work.jsonl"):
        try:
            st = (chat_dir / name).stat()
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


# ---------------------------------------------------------------------------
# Busy: the main agent and its helpers
# ---------------------------------------------------------------------------
#
# A chat is busy for the person while its agent works — and while the
# helpers it started work (Claude Code keeps each helper's transcript in
# <session>/subagents/agent-*.jsonl). ``measure`` reads both and answers,
# for the window since the chat's previous answer:
#   busy        — the merged stretches when anyone was active (a silence
#                 over ACTIVE_GAP_SEC splits them: a laptop asleep is not
#                 busy); three helpers in the same hour are one hour;
#   helper_sec  — each helper's own active time, added up: the work done;
#   active_sec  — the main agent's own working time inside the turn.
# The capture hook loads this file by path, so it stays standard-library.


Interval = tuple[datetime, datetime]


_FileVersion = tuple[int, int, int, int, int]


def _file_version(path: Path) -> _FileVersion:
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


_points_cache: dict[str, tuple[_FileVersion, list[datetime]]] = {}
# Kept by the number of times held, not of files: a chat had 174 helper
# transcripts, each asked for on every turn, and a cache of fewer files than
# that is emptied in a cycle. 500 000 times is about 30 MB; a 330 MB
# transcript holds about 5 000.
POINTS_KEPT = 500_000
#: And at most this many files, so files with no times in them pile up too.
FILES_KEPT = 2_000


def points_of(transcript: Path, *, strict: bool = False) -> list[datetime]:
    """The time of every message and tool result in a transcript (read once
    per file version: the backfill asks for the same helpers turn after turn)."""
    try:
        version = _file_version(transcript)
    except OSError:
        if strict:
            raise
        return []
    key = str(transcript)
    hit = _points_cache.pop(key, None)
    if hit and hit[0] == version:
        _points_cache[key] = hit       # asked for again: kept longest
        return hit[1]
    out = []
    try:
        for rec in _lines(transcript, strict=True):
            if rec.get("type") in _ACTIVITY:
                at = _parse(rec.get("timestamp"))
                if at is not None:
                    out.append(at)
    except OSError:
        if strict:
            raise
        return []
    if len(out) > POINTS_KEPT // 4:
        return out          # one file this large is read again when asked, not kept
    _points_cache[key] = (version, out)
    held = sum(len(v[1]) for v in _points_cache.values())
    while (held > POINTS_KEPT or len(_points_cache) > FILES_KEPT) and len(_points_cache) > 1:
        held -= len(_points_cache.pop(next(iter(_points_cache)))[1])
    return out


#: Record types that are activity: Claude Code's messages and tool results,
#: Codex's rollout items and events (its session file, one line per event).
_ACTIVITY = frozenset({"user", "assistant", "response_item", "event_msg"})


def helper_transcripts(transcript: Path) -> list[Path]:
    """The helpers' transcripts of a Claude Code session."""
    folder = transcript.with_suffix("") / "subagents"
    return sorted(folder.glob("agent-*.jsonl")) if folder.is_dir() else []


def stretches(points: Iterable[datetime]) -> list[Interval]:
    """Points closer than ACTIVE_GAP_SEC joined into stretches."""
    out: list[list[datetime]] = []
    for p in sorted(points):
        if out and (p - out[-1][1]).total_seconds() <= ACTIVE_GAP_SEC:
            out[-1][1] = p
        else:
            out.append([p, p])
    return [(a, b) for a, b in out]


def union(ivs: Iterable[Interval]) -> list[Interval]:
    out: list[list[datetime]] = []
    for a, b in sorted(ivs):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def length(ivs: Iterable[Interval]) -> float:
    return sum((b - a).total_seconds() for a, b in ivs)


def clip(ivs: Iterable[Interval], lo: datetime, hi: datetime) -> list[Interval]:
    return [(max(a, lo), min(b, hi)) for a, b in ivs if b > lo and a < hi]


def measure(transcript: Path, start: datetime, end: datetime, since: datetime | None = None,
            main: Iterable[datetime] | None = None, *, strict: bool = False) -> dict[str, Any]:
    """Busy stretches, helper seconds and the turn's own working seconds for
    the window from the previous answer (``since``) to this one's ``end``,
    read from a Claude Code or Codex session file and its helpers'.
    ``main``: the session file's own activity times, from a caller that has
    read them already (the capture hook reads the end of the file once) —
    the file is then not read again here."""
    lo = min(since, start) if since else start
    helpers = []
    for f in helper_transcripts(transcript):
        try:
            if datetime.fromtimestamp(f.stat().st_mtime) < lo:
                continue   # finished before this window: nothing of it here
        except OSError:
            if strict:
                raise
            continue
        helpers.append(points_of(f, strict=strict))
    return measure_points(points_of(transcript, strict=strict) if main is None else main, helpers, start, end, since)


def measure_points(main: Iterable[datetime], helpers: Iterable[Iterable[datetime]],
                   start: datetime, end: datetime, since: datetime | None = None) -> dict[str, Any]:
    """The same, from activity times a tool hands over itself (OpenCode's
    plugin reads its messages' and child sessions' times)."""
    lo = min(since, start) if since else start
    main = [p for p in main if lo <= p <= end]
    ivs = stretches([start, *main, end])
    helper = 0.0
    for points in helpers:
        mine = stretches(p for p in points if lo <= p <= end)
        helper += length(mine)
        ivs += mine
    return {
        "active_sec": active_seconds(main, start, end),
        "helper_sec": int(helper),
        "busy": [[a.replace(microsecond=0).isoformat(), b.replace(microsecond=0).isoformat()]
                 for a, b in union(ivs) if b > a],
    }


# ---------------------------------------------------------------------------
# Backfill from Claude Code's transcripts
# ---------------------------------------------------------------------------

def _is_prompt(rec: dict[str, Any], noise: tuple[str, ...]) -> bool:
    """A user record that starts a new exchange: typed text or a task
    notification — not a tool result, not the tool's own bookkeeping
    (``noise``: hookshared.TRANSCRIPT_NOISE)."""
    if rec.get("type") != "user" or rec.get("isMeta"):
        return False
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return not content.lstrip().startswith(noise)
    if isinstance(content, list):
        return not any(isinstance(p, dict) and p.get("type") == "tool_result" for p in content)
    return False


Exchanges = tuple[list[datetime], list[datetime], list[datetime]]


def read_exchanges(transcript: Path, *, strict: bool = False) -> Exchanges:
    """The times of the prompts, of the answers and of all the activity in a
    Claude Code transcript, from one read of the file."""
    # Imported here, not at the top: the hook loads this file by path, with
    # no package around it, and never comes this way.
    from .hookshared import TRANSCRIPT_NOISE

    prompts: list[datetime] = []
    answers: list[datetime] = []
    points: list[datetime] = []
    for rec in _lines(transcript, strict=strict):
        at = _parse(rec.get("timestamp"))
        if at is None or rec.get("type") not in ("user", "assistant"):
            continue
        points.append(at)
        if _is_prompt(rec, TRANSCRIPT_NOISE):
            prompts.append(at)
        elif rec.get("type") == "assistant":
            answers.append(at)
    return sorted(prompts), sorted(answers), points


def from_transcript(transcript: Path, starts: dict[int, datetime],
                    every_start: Iterable[datetime] = (), *,
                    strict: bool = False, read: Exchanges | None = None) -> dict[int, tuple[datetime, int]]:
    """turn → (end, working seconds), for the turns whose start is given.
    ``every_start``: all the chat's turn starts — a turn ends before the next.
    ``read``: the transcript, from a caller that has read it already."""
    prompts, answers, points = read or read_exchanges(transcript, strict=strict)
    captured = sorted(set(every_start) | set(starts.values()))
    out: dict[int, tuple[datetime, int]] = {}
    for turn, start in starts.items():
        # The prompt behind this turn is stamped a moment before the hook's
        # header; the next prompt after it bounds the answer.
        nxt_prompt = next((p for p in prompts if (p - start).total_seconds() > 2), None)
        nxt_turn = next((s for s in captured if s > start), None)
        nxt = min((x for x in (nxt_prompt, nxt_turn) if x is not None), default=None)
        last = None
        for a in answers:
            if a < start:
                continue
            if nxt is not None and a >= nxt:
                break
            last = a
        if last is not None:
            out[turn] = (last, active_seconds(points, start, last))
    return out


def _transcript_of(meta: dict[str, Any], claude_dir: Path) -> Path | None:
    ref = str(meta.get("session_ref") or "")
    if not ref or not claude_dir.is_dir():
        return None
    hits = list(claude_dir.glob(f"*/{ref}.jsonl"))
    return hits[0] if hits else None


def _current(folder: Path, transcript: Path) -> bool:
    """turns.jsonl written after the transcript and its helpers last moved:
    nothing new to read (the backfill runs at every start)."""
    try:
        mine = (folder / FILE).stat().st_mtime
        theirs = max([transcript.stat().st_mtime, *(f.stat().st_mtime for f in helper_transcripts(transcript))])
    except OSError:
        return False
    return mine > theirs


def _backfill_inputs(folder: Path, transcript: Path) -> tuple[tuple[str, _FileVersion], ...]:
    paths = [folder / "meta.json", folder / "chat.md", transcript, *helper_transcripts(transcript)]
    return tuple((str(path), _file_version(path)) for path in paths)


def _output_version(path: Path) -> _FileVersion | None:
    try:
        return _file_version(path)
    except FileNotFoundError:
        return None


def _backfill_key(inputs: tuple, pending: Any) -> str:
    # A transcript's timestamp is converted to the machine's local time.
    # The transcript path already captures the selected session. Other
    # metadata, including the usage marker, does not affect answer timing.
    data = json.dumps((inputs[1:], pending, os.environ.get("TZ"), time.tzname))
    return hashlib.sha256(data.encode()).hexdigest()


def _backfill_checkpoint(path: Path) -> dict[str, Any]:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict) or saved.get("version") != _BACKFILL_VERSION:
        return {}
    key, stamp = saved.get("inputs"), saved.get("checked_at")
    if not isinstance(key, str) or not isinstance(stamp, str) or "output" not in saved:
        return {}
    try:
        # This field is provenance, not a time to convert to the local zone.
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return {}
    if at.tzinfo is None or at.replace(tzinfo=None) > datetime.now():
        return {}
    output = saved["output"]
    if output is not None and (not isinstance(output, list) or len(output) != 5
                               or any(type(value) is not int for value in output)):
        return {}
    return saved


def _settled(turns: list[Any], rows: list[dict[str, Any]], pending: Any, inputs: tuple, upto: int) -> dict[str, Any] | None:
    """What the times of the first ``upto`` turns were made from. Each of them
    is followed by another captured turn, which bounds its answer: what the
    transcript gains later cannot change them. None when a row belongs to
    none of these turns."""
    first = {t.number for t in turns[:upto]}
    timed = [r for r in rows if r.get("source") == "transcript" or r.get("turn") in first]
    if any(r.get("turn") not in first for r in timed):
        return None
    made_from = [[(t.number, t.at.isoformat()) for t in turns[:upto + 1]], timed,
                 pending if pending in first else None, os.environ.get("TZ"), time.tzname]
    return {"turns": upto, "digest": hashlib.sha256(json.dumps(made_from, default=str).encode()).hexdigest(),
            "logs": {path: list(version[:3]) for path, version in inputs[2:]}}


def _still_settled(saved: Any, turns: list[Any], rows: list[dict[str, Any]], pending: Any, inputs: tuple) -> bool:
    """Whether the transcript need not be read: every turn after the settled
    ones was timed by its hook, and the logs only gained lines."""
    if not isinstance(saved, dict) or type(saved.get("turns")) is not int or not isinstance(saved.get("logs"), dict):
        return False
    upto, logs = saved["turns"], saved["logs"]
    now = _settled(turns, rows, pending, inputs, upto) if 0 < upto < len(turns) else None
    if now is None or now["digest"] != saved.get("digest"):
        return False
    for path, was in logs.items():
        got = now["logs"].get(path)
        if got is None or not isinstance(was, list) or got[:2] != was[:2] or got[2] < was[2]:
            return False
    # A helper's log that is new counts from its first record on.
    for path in now["logs"].keys() - logs.keys():
        began = next((at for rec in _lines(Path(path), strict=True) if (at := _parse(rec.get("timestamp")))), None)
        if began is None or began < turns[upto].at:
            return False
    timed = {r.get("turn") for r in rows if r.get("source") == "hook" and ("busy" in r or r.get("ping"))}
    return all(t.number in timed or t.number == pending for t in turns[upto:])


def _timing_rows(path: Path) -> list[dict[str, Any]]:
    try:
        return list(_lines(path, strict=True))
    except FileNotFoundError:
        return []


def _backfill_chat(
    folder: Path, transcript: Path, pending: Any, output: _FileVersion | None, *, inputs: tuple,
    settled: Any = None, captured: list[Any] | None = None,
) -> tuple[int, _FileVersion | None]:
    """``settled``: what the last check knew (_settled). ``captured`` takes the
    chat's turns, for the next one."""
    from .file_safety import acquire_flock, lock_path, replace_file
    from .sessions import parse_chat

    path = folder / FILE
    lines = _timing_rows(path)
    # A hook line from before busy stretches were measured is measured again.
    hook = [r for r in lines if r.get("source") == "hook" and ("busy" in r or r.get("ping"))]
    timed = {r.get("turn") for r in hook}
    turns, line_count = parse_chat(folder / "chat.md")
    if not line_count:
        raise OSError("chat could not be read")
    if captured is not None:
        captured.extend(turns)
    measured = timed | {r.get("turn") for r in lines if r.get("source") == "transcript" and "busy" in r}
    starts = {t.number: t.at for t in turns if t.number not in timed and t.number != pending}
    if starts and _still_settled(settled, turns, lines, pending, inputs):
        return 0, output
    read = read_exchanges(transcript, strict=True) if starts else None
    got = from_transcript(transcript, starts, (t.at for t in turns), read=read) if read else {}
    # Each answer's window opens at the previous answer's end: helpers
    # still working between turns land in the next one.
    ended = {int(r["turn"]): _parse(r.get("end")) for r in hook if isinstance(r.get("turn"), int)}
    ended.update({n: e for n, (e, _) in got.items()})
    fresh = []
    for n in sorted(got):
        end = got[n][0]
        since = ended.get(n - 1)
        m = measure(transcript, starts[n], end, since if since and since < starts[n] else None,
                    main=read[2] if read else None, strict=True)
        fresh.append({"turn": n, "start": starts[n].isoformat(),
                      "end": end.replace(microsecond=0).isoformat(), **m, "source": "transcript"})
    old = [r for r in lines if r.get("source") == "transcript" or (r.get("source") == "hook" and "busy" not in r and not r.get("ping"))]
    if fresh == old:
        return 0, output
    # The old fast path kept historical rows shadowed by a hook stamp or a
    # pending turn. Keep those bytes when the recalculated rows still agree.
    if (all(t.number in measured or t.number == pending for t in turns) and _current(folder, transcript)
            and fresh == [r for r in old if r.get("turn") not in timed and r.get("turn") != pending]):
        return 0, output

    # A hook may have timed a turn meanwhile. Reread its lines under the same
    # lock it appends with, then capture the identity of the file we wrote.
    with acquire_flock(lock_path(path), timeout_s=BACKFILL_TURN_LOCK_TIMEOUT_S):
        now = [r for r in _timing_rows(path) if r.get("source") == "hook"]
        hook = [r for r in now if "busy" in r or r.get("ping")]
        fresh = [r for r in fresh if r["turn"] not in {h.get("turn") for h in hook}]
        replaced = {r["turn"] for r in fresh}
        kept = [r for r in now if "busy" not in r and not r.get("ping") and r.get("turn") not in replaced]
        body = "".join(json.dumps(r) + "\n" for r in [*hook, *kept, *fresh])
        tmp = folder / (FILE + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        try:
            if _backfill_inputs(folder, transcript) != inputs:
                return 0, output
            replace_file(tmp, path)
            output = _file_version(path)
        finally:
            tmp.unlink(missing_ok=True)
    return len(fresh), output


def backfill(data_root: Path, claude_dir: Path | None = None, *, write_gate: Any = None,
             rest: Callable[[], None] | None = None) -> int:
    """Time Claude turns from their logs; remember checked inputs across starts.
    ``rest``: called after each chat, outside the write gate, for a background
    run that gives way to requests."""
    from . import chatstore
    from .file_safety import atomic_write_json

    data_root = Path(data_root)
    claude_dir = claude_dir or Path.home() / ".claude" / "projects"
    written = 0
    deferred: list[Path] = []

    def _process_folder(folder: Path) -> str:
        nonlocal written
        meta_path = folder / "meta.json"
        try:
            meta_version = _file_version(meta_path)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "ran"
        if not isinstance(meta, dict) or meta.get("tool", "claude-code") != "claude-code":
            return "ran"
        transcript = _transcript_of(meta, claude_dir)
        if transcript is None:
            return "ran"
        checkpoint = folder / BACKFILL_CHECKPOINT
        path = folder / FILE
        try:
            inputs = _backfill_inputs(folder, transcript)
            if inputs[0][1] != meta_version:
                return "ran"  # the session identity or pending turn may have changed
            output = _output_version(path)
            pending = meta.get("pending_turn")
            key = _backfill_key(inputs, pending)
            saved = _backfill_checkpoint(checkpoint)
            if saved.get("inputs") == key and saved.get("output") == (list(output) if output else None):
                return "ran"

            def do_write(_active_root: Path) -> None:
                nonlocal written
                turns: list[Any] = []
                count, updated_output = _backfill_chat(folder, transcript, pending, output, inputs=inputs,
                                                       settled=saved.get("settled"), captured=turns)
                written += count
                # Cache only a completed check of exactly these inputs and output.
                # A concurrent writer after this comparison invalidates the key
                # on the next start. A failed lock or failed read never writes it.
                settled = _settled(turns, _timing_rows(path), pending, inputs, len(turns) - 1) if len(turns) > 1 else None
                if _backfill_inputs(folder, transcript) == inputs and _output_version(path) == updated_output:
                    atomic_write_json(checkpoint, {"version": _BACKFILL_VERSION, "inputs": key, "output": updated_output,
                                                   "settled": settled,
                                                   "checked_at": datetime.now().astimezone().isoformat()}, fsync=False)

            if write_gate is None:
                do_write(data_root)
                return "ran"
            return write_gate(do_write, blocking=False, expected_root=data_root)
        except OSError as exc:
            log.info("turn times for %s: %s", folder, exc)
            return "ran"

    for _p, _a, folder in chatstore.iter_chats(data_root, has="chat.md", sort=False):
        status = _process_folder(folder)
        if rest is not None:
            rest()
        if status == "stopped":
            return written
        if status == "busy":
            deferred.append(folder)
    deadline = time.monotonic() + BUSY_RETRY_BUDGET_S
    while deferred and time.monotonic() < deadline:
        time.sleep(BUSY_RETRY_POLL_S)
        still_busy: list[Path] = []
        for folder in deferred:
            status = _process_folder(folder)
            if status == "stopped":
                return written
            if status == "busy":
                still_busy.append(folder)
        deferred = still_busy
    return written
