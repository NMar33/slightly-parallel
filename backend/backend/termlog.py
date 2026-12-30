"""The terminal's own log: how the terminal window works, to find its bugs
and slowdowns (tk_f89e84c4).

Three modes, Settings › System monitor › Terminal and page log
(``terminal.log``):

- ``off``   — nothing is kept.
- ``light`` — the default. The page counts (frame times as a histogram,
  bytes, pastes, wheel paths, reconnects, errors, memory) and sends one row
  a minute when something happened; the server adds a row of its own (tmux
  call times and timeouts, slow writes to a terminal, slow sends to a
  view). One small JSONL file a day, ``light-YYYY-MM-DD.jsonl``, 14 days.
- ``full``  — everything of light, plus a stream of events with their times
  (each key, paste, wheel, frame, socket message: its kind and size), kept
  in rotating ``full-*.jsonl`` files with a size cap. Full turns itself back
  to light after its hours (two by default; the Monitor's button gives one).

The page's half runs on every page of the application, with a terminal on
it or not: a row also says how smoothly each page moved and how long its
requests took. While the ultra-log is on, the numbers of a page's row go
into it too (``client_record``).

What is never kept: what was typed, pasted or printed. Rows hold kinds,
sizes, counts and times only; strings are short names (a route, a kind, a
project code, an error's first words) cut at 120 characters.

Everything lives under ``<data root>/terminal/log/``: this machine's record,
left out of backups with the rest of ``terminal/`` (backup.EXCLUDE_DIRS).
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import platform
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from . import app_settings, ultralog
from .file_safety import (
    APPEND_RECEIPT_GLOB,
    acquire_flock,
    append_range_matches,
    append_receipt_path,
    append_receipt_target_name,
    atomic_write_json,
    inspect_append_receipt,
    safe_read_json,
    settle_append_receipt,
    write_append_receipt,
)
from .hookshared import _append_bytes

MODES = ("off", "light", "full")
LIGHT_KEEP_DAYS = 14
FULL_KEEP_DAYS = 3
FULL_FILE_BYTES = 5_000_000
FULL_TOTAL_BYTES = 40_000_000
FULL_HOURS = 2.0
#: A batch the page sends: its body, its rows, its events.
MAX_BATCH_BYTES = 2_000_000
MAX_ROWS = 20
MAX_EVENTS = 20_000
#: A row is small: a minute of counters.
MAX_ROW_BYTES = 64_000
MAX_TEXT = 120
MAX_MINUTE_S = 32_503_680_000
#: Frame-time buckets, in ms: a frame falls in the first bucket whose edge is
#: above it; the last bucket is "over 1000". The page uses the same edges.
EDGES = (8, 12, 17, 20, 25, 34, 50, 75, 100, 150, 200, 300, 500, 1000)
#: A frame over budget, and a stall.
SLOW_FRAME_MS = 50
STALL_MS = 200
#: A tmux call or a write slower than this is a stall on the server.
SLOW_CALL_MS = 500
SLOW_SEND_MS = 100
#: The pages of the application, as its router writes them (frontend/src/App.tsx). A page's
#: row names its pages from this list and nothing else: an address can hold a user's words.
PAGE_ROUTES = frozenset({
    "/", "/about", "/activity", "/agent", "/agent/:id", "/agentops", "/architecture", "/artifacts", "/backups",
    "/calendar", "/chats", "/decisions", "/entrypoints", "/files", "/guide", "/handover", "/health",
    "/important", "/internals", "/kanban", "/messages", "/monitor", "/notes", "/pins", "/problems",
    "/project/:code", "/prompts", "/prompts/:id", "/publish", "/rules", "/scans", "/search", "/sessions",
    "/settings", "/settings/appearance", "/settings/prompts", "/settings/sidebar", "/setup", "/skills",
    "/sprints", "/standups", "/stats", "/term", "/terminal", "/time", "/timelapse", "/tour", "/tour/custom",
    "/usage", "/visions",
})
#: Whatever is not in a closed list of names.
OTHER = "other"
#: The names a row may have, "other" beside them. The page sends no more than these.
MAX_PAGE_ROUTES = 10
MAX_API_ROUTES = 20
#: What is counted on a page and for a route of the API. The ones in _HIGHEST do not add up.
_PAGE_COUNTS = ("active_ms", "frames", "frames_over_50", "frames_over_200", "frame_max_ms",
                "longtasks", "longtask_ms", "longtask_max_ms")
_API_COUNTS = ("n", "ms", "max", "failed")
_HIGHEST = frozenset({"frame_max_ms", "longtask_max_ms", "max"})
#: The ``client`` record of the ultra-log: its version, and its closed lists.
CLIENT_SCHEMA = 1
_WHERE = ("window", "browser")
_DOING = ("scroll", "output", "paste", "typing", "idle")
_CLIENT_COUNTS = {
    "longtasks": ("n", "max", "ms"), "errors": ("js", "fetch", "xterm"),
    "mem": ("heap", "heap_limit", "app_kb"), "self": ("ms", "events"),
}

_lock = threading.RLock()
_log = logging.getLogger(__name__)


# ------------------------------------------------------------------ places

def log_dir(data_root: Path) -> Path:
    return Path(data_root) / "terminal" / "log"


_DEFAULT_STAGED_FOLDER = Path(".")


def _staged_folder(data_root: Path | None) -> Path | None:
    return log_dir(data_root).resolve() if data_root is not None else None


def _state_path(data_root: Path) -> Path:
    return log_dir(data_root) / "state.json"


def _light_path(data_root: Path, day: str) -> Path:
    return log_dir(data_root) / f"light-{day}.jsonl"


def _inflight_path(path: Path) -> Path:
    return append_receipt_path(path)


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


# -------------------------------------------------------------------- mode

def _state(data_root: Path) -> dict[str, Any]:
    p = _state_path(data_root)
    if not p.exists():
        return {}
    try:
        got = safe_read_json(p)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _setting(data_root: Path) -> str:
    try:
        v = app_settings.load(data_root).get("terminal.log", "light")
    except Exception:  # noqa: BLE001 — a bad settings file: the default
        v = "light"
    return v if v in MODES else "light"


def mode(data_root: Path, now: float | None = None) -> dict[str, Any]:
    """The mode in force, read only: Full whose hours are over reads as Light
    (the next batch writes it back, housekeep)."""
    now = time.time() if now is None else now
    setting = _setting(data_root)
    until = _state(data_root).get("full_until")
    until = float(until) if isinstance(until, (int, float)) else None
    effective = setting
    if setting == "full" and until is not None and until <= now:
        effective = "light"
    if setting != "full":
        until = None
    REC.mode = effective
    return {"mode": effective, "setting": setting, "full_until": until, "full_hours": FULL_HOURS}


def set_mode(data_root: Path, new: str, hours: float | None = None, now: float | None = None) -> dict[str, Any]:
    """Switch the log; Full gets its hours (FULL_HOURS unless given)."""
    if new not in MODES:
        raise ValueError(f"mode is one of {', '.join(MODES)}")
    now = time.time() if now is None else now
    app_settings.save(data_root, {"terminal.log": new})
    st = _state(data_root)
    if new == "full":
        st["full_until"] = now + 3600 * float(hours if hours else FULL_HOURS)
    else:
        st.pop("full_until", None)
    log_dir(data_root).mkdir(parents=True, exist_ok=True)
    atomic_write_json(_state_path(data_root), st)
    return mode(data_root, now)


def housekeep(data_root: Path, now: float | None = None) -> None:
    """On a batch: give a Full switched on in Settings its hours, turn a Full
    whose hours are over back to Light, and drop old files."""
    now = time.time() if now is None else now
    setting = _setting(data_root)
    st = _state(data_root)
    until = st.get("full_until")
    if setting == "full" and not isinstance(until, (int, float)):
        st["full_until"] = now + 3600 * FULL_HOURS
        log_dir(data_root).mkdir(parents=True, exist_ok=True)
        atomic_write_json(_state_path(data_root), st)
    elif setting == "full" and isinstance(until, (int, float)) and until <= now:
        try:
            app_settings.save(data_root, {"terminal.log": "light"})
        except (OSError, ValueError, TimeoutError) as exc:
            _log.warning("terminal log could not switch expired full mode back to light: %s", exc)
        else:
            st.pop("full_until", None)
            st["full_ended"] = now
            atomic_write_json(_state_path(data_root), st)
    _prune(data_root, now)


def _is_protected_from_prune(path: Path) -> bool:
    marker = _inflight_path(path)
    return marker.exists() or marker.is_symlink() or _inspect_path_recovery(path) is not None


def _prune(data_root: Path, now: float) -> None:
    d = log_dir(data_root)
    if not d.exists():
        return
    oldest_light = _day(now - LIGHT_KEEP_DAYS * 86400)
    fulls: list[tuple[float, Path, int]] = []
    for p in d.iterdir():
        name = p.name
        if name.startswith("light-") and name.endswith(".jsonl"):
            if name[6:16] < oldest_light and not _is_protected_from_prune(p):
                p.unlink(missing_ok=True)
        elif name.startswith("full-") and name.endswith(".jsonl"):
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < now - FULL_KEEP_DAYS * 86400:
                if not _is_protected_from_prune(p):
                    p.unlink(missing_ok=True)
            else:
                fulls.append((st.st_mtime, p, st.st_size))
    # The newest files up to the cap; older ones go.
    total = 0
    for _, p, size in sorted(fulls, key=lambda x: -x[0]):
        total += size
        if total > FULL_TOTAL_BYTES and not _is_protected_from_prune(p):
            p.unlink(missing_ok=True)


# --------------------------------------------------------- what is accepted

def _clean(v: Any, depth: int = 0) -> Any:
    """A value of a row as it may be stored: numbers, short strings, small
    lists and dicts. Anything longer is cut, anything else dropped."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v if v == v and abs(v) < 1e15 else 0
    if isinstance(v, str):
        return v[:MAX_TEXT]
    if depth >= 5:
        return None
    if isinstance(v, list):
        return [_clean(x, depth + 1) for x in v[:200]]
    if isinstance(v, dict):
        return {str(k)[:64]: _clean(x, depth + 1) for k, x in list(v.items())[:200]}
    return None


ROW_KEYS = ("t", "src", "page", "where", "frames", "longtasks", "terms", "scroll", "paste", "sock",
            "errors", "mem", "findings", "self", "keys", "inputs", "terminal")
_FETCH_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def _number(raw: Any) -> int | float | None:
    got = _clean(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
    return got if isinstance(got, (int, float)) else None


def _numbers(raw: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    """Of an object, the counters that have one of these names and are numbers."""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k in keys if (v := _number(raw.get(k))) is not None}


def _by_name(raw: Any, name_of: Callable[[str], str], counts: tuple[str, ...] | None, limit: int) -> dict[str, Any]:
    """Counters by a name of a closed list. Two names that are one in the list are one here."""
    out: dict[str, dict[str, Any]] = {}
    for sent, value in list(raw.items())[:200] if isinstance(raw, dict) else ():
        numbers = ({"": v} if (v := _number(value)) is not None else {}) if counts is None else _numbers(value, counts)
        if not numbers:
            continue
        name = name_of(str(sent)[:MAX_TEXT])
        if name not in out and len(out.keys() - {OTHER}) >= limit:
            name = OTHER
        into = out.setdefault(name, {})
        for k, v in numbers.items():
            into[k] = max(into.get(k, 0), v) if k in _HIGHEST else round(into.get(k, 0) + v, 1)
    return {k: v[""] for k, v in out.items()} if counts is None else out


def _fetch_route(api_route: Callable[[str], str]) -> Callable[[str], str]:
    def name_of(sent: str) -> str:
        parts = sent.split(" ")
        if len(parts) != 3:
            return OTHER
        method, address, status = parts
        method_name = method.upper() if method.upper() in _FETCH_METHODS else OTHER
        status_name = str(int(status)) if status.isascii() and status.isdigit() and int(status) < 600 else OTHER
        return f"{method_name} {api_route(address)} {status_name}"

    return name_of


def _page_route(sent: str) -> str:
    return sent if sent in PAGE_ROUTES else OTHER


def _no_route(_sent: str) -> str:
    return OTHER


def _row(raw: Any, default_page: str = "", api_route: Callable[[str], str] = _no_route) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("a row is an object")
    t = raw.get("t")
    if not isinstance(t, (int, float)) or isinstance(t, bool) or not math.isfinite(t) or not (0 <= t <= MAX_MINUTE_S):
        raise ValueError("a row needs its minute, t")
    row = {k: _clean(raw[k]) for k in ROW_KEYS if k in raw}
    for key, got in (("routes", _by_name(raw.get("routes"), _page_route, _PAGE_COUNTS, MAX_PAGE_ROUTES)),
                     ("api", _by_name(raw.get("api"), api_route, _API_COUNTS, MAX_API_ROUTES)),
                     ("fetch", _by_name(raw.get("fetch"), _fetch_route(api_route), None, MAX_API_ROUTES))):
        if got:
            row[key] = got
    if "page" not in row and default_page:
        row["page"] = default_page
    row["src"] = "page"
    if len(json.dumps(row)) > MAX_ROW_BYTES:
        raise ValueError(f"a row is at most {MAX_ROW_BYTES // 1000} KB")
    return row


def client_record(row: dict[str, Any]) -> dict[str, Any]:
    """An accepted row as the ultra-log keeps it: numbers under names of closed lists.
    Not the row's terminals, findings or failed addresses: those hold a project's code
    and an error's own words."""
    out: dict[str, Any] = {"schema": CLIENT_SCHEMA, "t": int(row["t"])}
    if row.get("where") in _WHERE:
        out["where"] = row["where"]
    frames = {}
    sent = row.get("frames")
    for doing in _DOING:
        got = sent.get(doing) if isinstance(sent, dict) else None
        if isinstance(got, dict):
            h = [0] * (len(EDGES) + 1)
            _hist_add(h, got.get("h"))
            frames[doing] = {"h": h, **_numbers(got, ("max",))}
    parts = {"frames": frames, "routes": row.get("routes"), "api": row.get("api"),
             **{key: _numbers(row.get(key), names) for key, names in _CLIENT_COUNTS.items()}}
    return {**out, **{key: got for key, got in parts.items() if got}}


def _event(raw: Any) -> list[Any]:
    """[t_ms, kind, sid, a, b]: a time, a kind, a terminal, two numbers (or a short word)."""
    if not isinstance(raw, list) or len(raw) < 2:
        raise ValueError("an event is [t, kind, sid, a, b]")
    t, kind = raw[0], raw[1]
    if not isinstance(t, (int, float)) or isinstance(t, bool) or not isinstance(kind, str):
        raise ValueError("an event is [t, kind, sid, a, b]")
    out: list[Any] = [round(float(t), 1), kind[:24]]
    for x in raw[2:5]:
        out.append(_clean(x) if isinstance(x, (int, float, str)) and not isinstance(x, bool) else None)
    return out


def validate(
    batch: Any, api_route: Callable[[str], str] = _no_route,
) -> tuple[list[dict[str, Any]], list[list[Any]], str]:
    """The rows and events of a batch, or ValueError: nothing is written
    for a batch that is refused. ``api_route`` gives the server's own name of
    a request's address (route_table.py); without it every one is "other"."""
    if not isinstance(batch, dict):
        raise ValueError("a batch is an object")
    rows = batch.get("rows") or []
    events = batch.get("events") or []
    if not isinstance(rows, list) or not isinstance(events, list):
        raise ValueError("rows and events are lists")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"at most {MAX_ROWS} rows a batch")
    if len(events) > MAX_EVENTS:
        raise ValueError(f"at most {MAX_EVENTS} events a batch")
    page = str(batch.get("page") or "")[:24]
    return [_row(r, page, api_route) for r in rows], [_event(e) for e in events], page


# ------------------------------------------------------------------ writing

def _interprocess_lock(data_root: Path):
    lock_file = log_dir(data_root) / ".accept.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    return acquire_flock(lock_file, mode="a")


def _ends_with_newline(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                return True
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) == b"\n"
    except FileNotFoundError:
        return True


def _unterminated_tail_exceeds_limit(path: Path) -> bool:
    try:
        if path.stat().st_size < MAX_BATCH_BYTES:
            return False
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_bytes = fh.tell()
            if file_bytes < MAX_BATCH_BYTES:
                return False
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) == b"\n":
                return False
            fh.seek(file_bytes - MAX_BATCH_BYTES)
            chunk = fh.read(MAX_BATCH_BYTES)
    except FileNotFoundError:
        return False
    return chunk.rfind(b"\n") < 0


def _inspect_path_recovery(path: Path) -> str | None:
    """Read-only check whether recovery of ``path`` is refused."""
    err = inspect_append_receipt(path, max_rollback_bytes=MAX_BATCH_BYTES)
    if err is not None:
        return err
    marker = _inflight_path(path)
    if not (marker.exists() or marker.is_symlink()) and path.is_file():
        try:
            exceeded = _unterminated_tail_exceeds_limit(path)
        except OSError as exc:
            return f"failed to inspect {path.name}: {exc}"
        if exceeded:
            return f"refused to truncate {path.name}: unterminated tail reaches {MAX_BATCH_BYTES} byte limit without marker"
    return None


def _recover_inflight(path: Path) -> str | None:
    """Recover only an explicitly marked incomplete write within (start, end]."""
    settled = settle_append_receipt(
        path, max_rollback_bytes=MAX_BATCH_BYTES, strict=True, force_fsync=True
    )
    if settled.status == "committed":
        REC.commit_chunk(path, settled.start, settled.end, settled.sha256)
    elif settled.status in ("clean", "rolled_back", "stale"):
        REC.abandon_chunk(path, settled.start, settled.end, settled.sha256)
    if settled.status == "refused":
        return settled.error
    if settled.status == "none" and path.is_file():
        try:
            exceeded = _unterminated_tail_exceeds_limit(path)
        except OSError as exc:
            return f"failed to inspect {path.name}: {exc}"
        if exceeded:
            return f"refused to truncate {path.name}: unterminated tail reaches {MAX_BATCH_BYTES} byte limit without marker"
    return None


def _reconcile_pending_chunks(data_root: Path) -> None:
    """Verify any unconfirmed in-memory chunks for ``data_root`` against disk under the lock."""
    for chunk_path, start, end, digest in REC.pending_chunks_for(log_dir(data_root)):
        if append_range_matches(chunk_path, start, end, digest):
            REC.commit_chunk(chunk_path, start, end, digest)
        else:
            REC.abandon_chunk(chunk_path, start, end, digest)


def _recover_all_receipts(data_root: Path) -> dict[Path, str]:
    refusals: dict[Path, str] = {}
    d = log_dir(data_root)
    if not d.exists():
        return refusals
    for receipt in sorted(d.glob(APPEND_RECEIPT_GLOB)):
        target_name = append_receipt_target_name(receipt)
        if not target_name:
            continue
        target = d / target_name
        err = _recover_inflight(target)
        if err is not None:
            refusals[target] = err
    return refusals


def _read_recent_lines(path: Path, min_bytes: int = MAX_BATCH_BYTES) -> list[str]:
    """Read complete JSONL lines from the tail window without mutating the file."""
    read_span = max(MAX_BATCH_BYTES, min_bytes)
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_bytes = fh.tell()
            if file_bytes == 0:
                return []
            start = max(0, file_bytes - read_span)
            fh.seek(start)
            chunk = fh.read()
    except FileNotFoundError:
        return []
    if not chunk:
        return []
    if not chunk.endswith(b"\n"):
        last_nl = chunk.rfind(b"\n")
        chunk = b"" if last_nl < 0 else chunk[: last_nl + 1]
    if not chunk:
        return []
    if start > 0:
        first_nl = chunk.find(b"\n")
        chunk = b"" if first_nl < 0 else chunk[first_nl + 1 :]
    out: list[str] = []
    for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
        if not raw_line:
            continue
        try:
            json.loads(raw_line)
        except ValueError:
            continue
        out.append(raw_line)
    return out


def _read_recent_stream(
    files: list[Path],
    span: int,
    refusals: dict[Path, str],
    errors: list[str],
) -> tuple[list[str], set[Path]]:
    """Walk stream files newest-first up to ``span`` bytes; let read OSErrors propagate."""
    recent_segments: list[list[str]] = []
    covered_bytes = 0
    inspected: set[Path] = set()
    for prev in reversed(files):
        inspected.add(prev)
        prev_err = refusals.get(prev) or _recover_inflight(prev)
        if prev_err is not None:
            refusals[prev] = prev_err
            if prev_err not in errors:
                errors.append(prev_err)
            continue
        try:
            prev_bytes = prev.stat().st_size
        except FileNotFoundError:
            prev_bytes = 0
        recent_segments.append(_read_recent_lines(prev, span))
        covered_bytes += prev_bytes
        if covered_bytes >= span:
            break
    out: list[str] = []
    for seg_lines in reversed(recent_segments):
        out.extend(seg_lines)
    return out, inspected


def _recent_light_for_pages(raw_lines: list[str], pages: set[str]) -> list[str]:
    out: list[str] = []
    for line in raw_lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("src") == "page" and str(obj.get("page") or "") in pages:
            out.append(line)
    return out


def _recent_full_for_page(raw_lines: list[str], page: str) -> list[str]:
    out: list[str] = []
    for line in raw_lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("src") != "server" and str(obj.get("page") or "") == page:
            out.append(line)
    return out


def _uncommitted_batch_lines(recent: list[str], incoming: list[str]) -> list[str]:
    if not incoming or not recent:
        return incoming
    width = len(incoming)
    first = incoming[0]
    if width <= len(recent):
        for idx in range(len(recent) - width, -1, -1):
            if recent[idx] == first and recent[idx : idx + width] == incoming:
                return []
    last_recent = recent[-1]
    for overlap in range(min(width - 1, len(recent)), 0, -1):
        if incoming[overlap - 1] == last_recent and recent[-overlap] == first and recent[-overlap:] == incoming[:overlap]:
            return incoming[overlap:]
    return incoming


def _append(path: Path, entries: Sequence[str | tuple[str, str, int]]) -> None:
    if not entries:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        idx = 0
        while idx < len(entries):
            start = path.stat().st_size if path.exists() else 0
            prefix = b"\n" if (start > 0 and not _ends_with_newline(path)) else b""
            budget = MAX_BATCH_BYTES - len(prefix)
            chunk_parts: list[str] = []
            chunk_server: list[tuple[str, int]] = []
            chunk_len = 0
            while idx < len(entries):
                raw_item = entries[idx]
                if isinstance(raw_item, tuple):
                    line_text, item_kind, item_seq = raw_item
                else:
                    line_text, item_kind, item_seq = raw_item, "", 0
                entry = line_text + "\n"
                entry_len = len(entry.encode("utf-8"))
                if chunk_parts and chunk_len + entry_len > budget:
                    break
                chunk_parts.append(entry)
                if item_kind:
                    chunk_server.append((item_kind, item_seq))
                chunk_len += entry_len
                idx += 1
            text = "".join(chunk_parts)
            expected = prefix + text.encode("utf-8")
            end = start + len(expected)
            digest = hashlib.sha256(expected).hexdigest()
            if chunk_server:
                REC.note_pending_chunk(path, start, end, digest, chunk_server)
            try:
                receipt = write_append_receipt(path, start, expected)
            except BaseException:
                if chunk_server:
                    REC.abandon_chunk(path, start, end, digest)
                raise
            _append_bytes(path, text)
            actual = path.stat().st_size if path.is_file() else 0
            if actual == end:
                receipt.unlink(missing_ok=True)
                if chunk_server:
                    REC.commit_chunk(path, start, end, digest)
            else:
                raise OSError(
                    errno.EIO,
                    f"short terminal log append to {path.name}: expected {end} bytes, got {actual}",
                )


def _full_file(data_root: Path, now: float) -> Path:
    """The full file being written: the newest, until it passes its size."""
    d = log_dir(data_root)
    d.mkdir(parents=True, exist_ok=True)
    newest = sorted(d.glob("full-*.jsonl"))
    if newest and newest[-1].stat().st_size < FULL_FILE_BYTES:
        return newest[-1]
    return d / f"full-{datetime.fromtimestamp(now).strftime('%Y%m%d-%H%M%S')}.jsonl"


def _scan_disk_recovery_errors(data_root: Path) -> list[str]:
    errors: list[str] = []
    d = log_dir(data_root)
    if not d.exists():
        return errors
    seen: set[Path] = set()
    for receipt in sorted(d.glob(APPEND_RECEIPT_GLOB)):
        target_name = append_receipt_target_name(receipt)
        if target_name:
            target = d / target_name
            seen.add(target)
            err = _inspect_path_recovery(target)
            if err and err not in errors:
                errors.append(err)
    for p in sorted(list(d.glob("light-*.jsonl")) + list(d.glob("full-*.jsonl"))):
        if p in seen:
            continue
        err = _inspect_path_recovery(p)
        if err and err not in errors:
            errors.append(err)
    return errors


def _inspect_recovery_error(data_root: Path) -> str:
    errors: list[str] = []
    rec_err = REC.error_for(data_root)
    if rec_err:
        errors.append(rec_err)
    for err in _scan_disk_recovery_errors(data_root):
        if err not in errors:
            errors.append(err)
    return " · ".join(errors)


def accept(
    data_root: Path, batch: Any, now: float | None = None, *, api_route: Callable[[str], str] = _no_route,
) -> dict[str, Any]:
    """Store a page's batch (validated first: a refused one writes nothing),
    the server's own minute with it, and answer the mode in force."""
    now = time.time() if now is None else now
    rows, events, page = validate(batch, api_route)
    with _interprocess_lock(data_root), _lock:
        refusals = _recover_all_receipts(data_root)
        _reconcile_pending_chunks(data_root)
        housekeep(data_root, now)
        m = mode(data_root, now)
        if m["mode"] == "off":
            REC.clear_all(now, data_root=data_root)
            return {**m, "kept": 0}
        errors: list[str] = []
        for err in refusals.values():
            if err not in errors:
                errors.append(err)
        d = log_dir(data_root)
        light_path = _light_path(data_root, _day(now))
        light_err = refusals.get(light_path) or _recover_inflight(light_path)
        light_page_lines: list[str] = []
        if light_err is not None:
            if light_err not in errors:
                errors.append(light_err)
        else:
            light_page_lines = [json.dumps(r, separators=(",", ":")) for r in rows]
            light_span = sum(len(s.encode("utf-8")) + 1 for s in light_page_lines) + MAX_BATCH_BYTES
            prev_lights = sorted(d.glob("light-*.jsonl")) if d.exists() else []
            raw_recent_light, light_inspected = _read_recent_stream(prev_lights, light_span, refusals, errors)
            if light_path not in light_inspected:
                raw_recent_light.extend(_read_recent_lines(light_path, light_span))
            if light_page_lines:
                row_pages = {str(r.get("page") or "") for r in rows}
                recent_light = _recent_light_for_pages(raw_recent_light, row_pages)
                light_page_lines = _uncommitted_batch_lines(recent_light, light_page_lines)

        full_path: Path | None = None
        full_refused = False
        page_evs: list[list[Any]] = []
        page_full_lines: list[str] = []
        want_full = False
        if m["mode"] == "full":
            page_evs = [[e[0], e[1], e[2] if len(e) > 2 else None, *(e[3:5])] for e in events]
            if page_evs or REC.has_events(data_root):
                want_full = True
                page_full_lines = [
                    json.dumps({"page": page, "e": e} if page else {"e": e}, separators=(",", ":"))
                    for e in page_evs
                ]
                full_span = sum(len(s.encode("utf-8")) + 1 for s in page_full_lines) + MAX_BATCH_BYTES
                prev_fulls = sorted(d.glob("full-*.jsonl")) if d.exists() else []
                raw_recent_full, full_inspected = _read_recent_stream(prev_fulls, full_span, refusals, errors)
                full_path = _full_file(data_root, now)
                full_refused = full_path in refusals
                if not full_refused and full_path not in full_inspected:
                    cur_err = _recover_inflight(full_path)
                    if cur_err is not None:
                        if cur_err not in errors:
                            errors.append(cur_err)
                        full_refused = True
                    else:
                        raw_recent_full.extend(_read_recent_lines(full_path, full_span))
                if not full_refused and page_full_lines:
                    recent_full = _recent_full_for_page(raw_recent_full, page)
                    page_full_lines = _uncommitted_batch_lines(recent_full, page_full_lines)

        if m["mode"] == "full" and (want_full or REC.has_events(data_root)):
            REC.stage_events(data_root)

        kept = 0
        if light_err is None:
            light_entries: list[str | tuple[str, str, int]] = list(light_page_lines)
            for seq, server_row in REC.stage_rows(now, data_root):
                light_entries.append((json.dumps(server_row, separators=(",", ":")), "light", seq))
            _append(light_path, light_entries)
            kept += len(rows)
            # After the check for a batch sent twice, which leaves the end of the batch: each row is told once.
            if light_page_lines and ultralog.enabled():
                for row in rows[-len(light_page_lines):]:
                    ultralog.emit("client", **client_record(row))
        else:
            REC.stage_rows(now, data_root)

        if m["mode"] == "full":
            if want_full and not full_refused and full_path is not None:
                staged_evs = REC.stage_events(data_root)
                full_entries: list[str | tuple[str, str, int]] = list(page_full_lines)
                for seq, ev in staged_evs:
                    full_entries.append((json.dumps({"src": "server", "e": ev}, separators=(",", ":")), "full", seq))
                _append(full_path, full_entries)
                kept += len(page_evs) + len(staged_evs)
        else:
            REC.drain_events(data_root)
        for err in _scan_disk_recovery_errors(data_root):
            if err not in errors:
                errors.append(err)
        err_text = " · ".join(errors)
        REC.set_error(data_root, err_text)
        if err_text:
            _log.warning("terminal log recovery refused: %s", err_text)
        out: dict[str, Any] = {**m, "kept": kept}
        if err_text:
            out["error"] = err_text
        return out


# --------------------------------------------------------- the server's own

class Recorder:
    """The server's half of the light log: tmux calls, writes to a terminal,
    sends to a view. Counted per minute in memory; taken with a page's batch.
    In Full also a bounded stream of events."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.mode = "light"
        self.error = ""
        self._errors_by_root: dict[Path, str] = {}
        self.events: deque[list[Any]] = deque(maxlen=20_000)
        self._staged_rows_by_folder: dict[Path, deque[tuple[int, dict[str, Any]]]] = {}
        self._staged_events_by_folder: dict[Path, deque[tuple[int, list[Any]]]] = {}
        self._pending_chunks: dict[tuple[Path, int, int, str], list[tuple[str, int]]] = {}
        self._next_seq = 1
        self._reset(time.time())

    def set_error(self, data_root: Path, msg: str) -> None:
        key = Path(data_root).resolve()
        with self.lock:
            self.error = msg
            if msg:
                self._errors_by_root[key] = msg
            else:
                self._errors_by_root.pop(key, None)

    def error_for(self, data_root: Path) -> str:
        key = Path(data_root).resolve()
        with self.lock:
            return self._errors_by_root.get(key, "")

    def _reset(self, now: float) -> None:
        self.since = now
        self.tmux: dict[str, list[float]] = {}  # cmd → [n, total ms, max ms, timeouts, slow]
        self.writes = [0, 0.0, 0.0, 0]          # n, total ms, max ms, slow
        self.sends = [0, 0, 0.0, 0]             # n, bytes, max ms, slow
        self.terms: dict[str, list[int]] = {}   # sid → [bytes out to the views, bytes written]

    def _event(self, kind: str, sid: str, a: float, b: Any = None) -> None:
        if self.mode == "full":
            self.events.append([round(time.time() * 1000, 1), kind, sid, round(a, 2), b])

    def tmux_call(self, cmd: str, ms: float, timed_out: bool = False) -> None:
        if self.mode == "off":
            return
        with self.lock:
            s = self.tmux.setdefault(cmd[:24], [0, 0.0, 0.0, 0, 0])
            s[0] += 1
            s[1] += ms
            s[2] = max(s[2], ms)
            s[3] += 1 if timed_out else 0
            s[4] += 1 if ms >= SLOW_CALL_MS else 0
            self._event("tmux", "", ms, cmd[:24] + (" timeout" if timed_out else ""))

    def write(self, sid: str, ms: float, n: int) -> None:
        if self.mode == "off":
            return
        with self.lock:
            w = self.writes
            w[0] += 1
            w[1] += ms
            w[2] = max(w[2], ms)
            w[3] += 1 if ms >= SLOW_CALL_MS else 0
            self.terms.setdefault(sid, [0, 0])[1] += n
            self._event("write", sid, ms, n)

    def send(self, sid: str, ms: float, n: int) -> None:
        if self.mode == "off":
            return
        with self.lock:
            s = self.sends
            s[0] += 1
            s[1] += n
            s[2] = max(s[2], ms)
            s[3] += 1 if ms >= SLOW_SEND_MS else 0
            self.terms.setdefault(sid, [0, 0])[0] += n
            if ms >= SLOW_SEND_MS or self.mode == "full":
                self._event("send", sid, ms, n)

    def _build_active_row_locked(self, now: float) -> dict[str, Any] | None:
        if not self.tmux and not self.writes[0] and not self.sends[0]:
            self.since = now
            return None
        findings = []
        for cmd, s in self.tmux.items():
            if s[3]:
                findings.append({"t": round(now * 1000), "kind": "tmux-timeout", "sid": "", "p": "",
                                 "doing": "server", "n": s[3], "what": cmd})
        if self.writes[3]:
            findings.append({"t": round(now * 1000), "kind": "write-stall", "sid": "", "p": "",
                             "doing": "typing", "n": round(self.writes[2]), "what": "ConPTY" if os.name == "nt" else "pty"})
        row = {
            "t": int(self.since // 60 * 60), "src": "server",
            "tmux": {k: {"n": int(v[0]), "ms": round(v[1], 1), "max": round(v[2], 1), "timeouts": int(v[3]), "slow": int(v[4])}
                     for k, v in self.tmux.items()},
            "writes": {"n": self.writes[0], "ms": round(self.writes[1], 1), "max": round(self.writes[2], 1), "slow": self.writes[3]},
            "sends": {"n": self.sends[0], "bytes": self.sends[1], "max": round(self.sends[2], 1), "slow": self.sends[3]},
            "terms": {k: {"out": v[0], "in": v[1]} for k, v in list(self.terms.items())[:50]},
            "findings": findings,
        }
        self._reset(now)
        return row

    def take(self, now: float | None = None, data_root: Path | None = None) -> dict[str, Any] | None:
        """The minute so far as a row, or None when nothing happened; reset."""
        now = time.time() if now is None else now
        folder = _staged_folder(data_root)
        with self.lock:
            row = self._build_active_row_locked(now)
            if folder is None:
                if row is None:
                    for q in self._staged_rows_by_folder.values():
                        if q:
                            _, row = q[-1]
                self._staged_rows_by_folder.clear()
            else:
                staged = self._staged_rows_by_folder.pop(folder, None)
                if row is None and staged:
                    _, row = staged[-1]
            self._drop_pending_kind_locked("light", folder=folder)
            return row

    def stage_rows(self, now: float | None = None, data_root: Path | None = None) -> list[tuple[int, dict[str, Any]]]:
        """Atomically detach active minute counters into an immutable staged row for ``data_root``."""
        now = time.time() if now is None else now
        folder = _staged_folder(data_root) or _DEFAULT_STAGED_FOLDER
        with self.lock:
            row = self._build_active_row_locked(now)
            if row is not None:
                seq = self._next_seq
                self._next_seq += 1
                q = self._staged_rows_by_folder.setdefault(folder, deque(maxlen=1_440))
                q.append((seq, row))
            return list(self._staged_rows_by_folder.get(folder, ()))

    def stage_events(self, data_root: Path | None = None) -> list[tuple[int, list[Any]]]:
        """Atomically detach active full-mode events into immutable staged items for ``data_root``."""
        folder = _staged_folder(data_root) or _DEFAULT_STAGED_FOLDER
        with self.lock:
            if self.events:
                q = self._staged_events_by_folder.setdefault(folder, deque())
                while self.events:
                    seq = self._next_seq
                    self._next_seq += 1
                    q.append((seq, self.events.popleft()))
                while len(q) > 20_000:
                    q.popleft()
            return list(self._staged_events_by_folder.get(folder, ()))

    def note_pending_chunk(
        self, path: Path, start: int, end: int, sha256: str, items: list[tuple[str, int]]
    ) -> None:
        key = (Path(path).resolve(), start, end, sha256)
        with self.lock:
            self._pending_chunks[key] = list(items)
            while len(self._pending_chunks) > 256:
                self._pending_chunks.pop(next(iter(self._pending_chunks)))

    def pending_chunks_for(self, folder: Path) -> list[tuple[Path, int, int, str]]:
        with self.lock:
            if not self._pending_chunks:
                return []
            keys = list(self._pending_chunks.keys())
        resolved_folder = Path(folder).resolve()
        return [key for key in keys if key[0].parent == resolved_folder]

    def _drop_pending_kind_locked(self, kind: str, folder: Path | None = None) -> None:
        if not self._pending_chunks:
            return
        for key in list(self._pending_chunks.keys()):
            if folder is not None and key[0].parent != folder:
                continue
            kept = [item for item in self._pending_chunks[key] if item[0] != kind]
            if kept:
                self._pending_chunks[key] = kept
            else:
                self._pending_chunks.pop(key, None)

    def _drop_committed_items_locked(self, folder: Path, items: list[tuple[str, int]]) -> None:
        light_seqs = {seq for kind, seq in items if kind == "light"}
        full_seqs = {seq for kind, seq in items if kind == "full"}
        if light_seqs and folder in self._staged_rows_by_folder:
            kept_rows = deque(
                ((s, r) for s, r in self._staged_rows_by_folder[folder] if s not in light_seqs),
                maxlen=1_440,
            )
            if kept_rows:
                self._staged_rows_by_folder[folder] = kept_rows
            else:
                self._staged_rows_by_folder.pop(folder, None)
        if full_seqs and folder in self._staged_events_by_folder:
            kept_events = deque(
                (s, e) for s, e in self._staged_events_by_folder[folder] if s not in full_seqs
            )
            if kept_events:
                self._staged_events_by_folder[folder] = kept_events
            else:
                self._staged_events_by_folder.pop(folder, None)

    def commit_chunk(self, path: Path, start: int, end: int, sha256: str) -> None:
        resolved = Path(path).resolve()
        key = (resolved, start, end, sha256)
        with self.lock:
            items = self._pending_chunks.pop(key, None)
            if items:
                self._drop_committed_items_locked(resolved.parent, items)

    def abandon_chunk(self, path: Path, start: int, end: int, sha256: str) -> None:
        key = (Path(path).resolve(), start, end, sha256)
        with self.lock:
            self._pending_chunks.pop(key, None)

    def clear_all(self, now: float | None = None, data_root: Path | None = None) -> None:
        now = time.time() if now is None else now
        folder = _staged_folder(data_root)
        with self.lock:
            self._reset(now)
            self.events.clear()
            if folder is None:
                self._staged_rows_by_folder.clear()
                self._staged_events_by_folder.clear()
                self._pending_chunks.clear()
            else:
                self._staged_rows_by_folder.pop(folder, None)
                self._staged_events_by_folder.pop(folder, None)
                for key in [k for k in self._pending_chunks if k[0].parent == folder]:
                    self._pending_chunks.pop(key, None)

    def peek(self, data_root: Path | None = None) -> dict[str, Any]:
        """The minute so far, without taking it."""
        folder = _staged_folder(data_root)
        with self.lock:
            if folder is None:
                staged_events = sum(len(q) for q in self._staged_events_by_folder.values())
            else:
                staged_events = len(self._staged_events_by_folder.get(folder, ()))
            return {
                "since": self.since,
                "tmux": {k: list(v) for k, v in self.tmux.items()},
                "writes": list(self.writes),
                "sends": list(self.sends),
                "events": len(self.events) + staged_events,
            }

    def has_events(self, data_root: Path | None = None) -> bool:
        folder = _staged_folder(data_root)
        with self.lock:
            if folder is None:
                return bool(self.events or any(self._staged_events_by_folder.values()))
            return bool(self.events or self._staged_events_by_folder.get(folder))

    def drain_events(self, data_root: Path | None = None) -> list[list[Any]]:
        folder = _staged_folder(data_root)
        with self.lock:
            if folder is None:
                out = [ev for q in self._staged_events_by_folder.values() for _, ev in q] + list(self.events)
                self._staged_events_by_folder.clear()
            else:
                staged = self._staged_events_by_folder.pop(folder, ())
                out = [ev for _, ev in staged] + list(self.events)
            self.events.clear()
            self._drop_pending_kind_locked("full", folder=folder)
            return out


REC = Recorder()


class timed:
    """``with termlog.timed("write", sid, n):`` — how long a write to a
    terminal took, into the recorder. Costs two clock reads."""

    def __init__(self, what: str, sid: str = "", n: int = 0) -> None:
        self.what, self.sid, self.n = what, sid, n

    def __enter__(self) -> "timed":
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *exc: Any) -> None:
        ms = (time.perf_counter() - self.t0) * 1000
        if self.what == "write":
            REC.write(self.sid, ms, self.n)
        elif self.what == "send":
            REC.send(self.sid, ms, self.n)


# ----------------------------------------------------------------- reading

def _read_rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                out.append(r)
    return out


def _hist_add(into: list[int], h: Any) -> None:
    if isinstance(h, list):
        for i, n in enumerate(h[: len(EDGES) + 1]):
            if isinstance(n, (int, float)):
                into[i] += int(n)


def percentile(hist: list[int], q: float, top: float = 0.0) -> float:
    """The bucket edge under which q of the frames fall (the max for the last bucket)."""
    total = sum(hist)
    if not total:
        return 0.0
    need = q * total
    run = 0
    for i, n in enumerate(hist):
        run += n
        if run >= need:
            return float(EDGES[i]) if i < len(EDGES) else max(top, float(EDGES[-1]))
    return top


def _over(hist: list[int], ms: float) -> int:
    """Frames in the buckets above `ms` (an edge)."""
    i = EDGES.index(ms) + 1 if ms in EDGES else len(EDGES)
    return sum(hist[i:])


def summary(data_root: Path, day: str = "", now: float | None = None) -> dict[str, Any]:
    """A day of the light log for the Monitor: the day in one line, per hour,
    the recent findings, the server's tmux calls. Read only."""
    now = time.time() if now is None else now
    day = day or _day(now)
    rows = _read_rows(_light_path(data_root, day))
    # The server's minute so far, not yet written (read only: not taken).
    hist = [0] * (len(EDGES) + 1)
    top = 0.0
    hours = [{"h": h, "frames": 0, "slow": 0, "stalls": 0, "errors": 0, "reconnects": 0, "findings": 0,
              "in": 0, "out": 0, "hist": [0] * (len(EDGES) + 1)} for h in range(24)]
    totals = {"frames": 0, "slow": 0, "stalls": 0, "errors": 0, "reconnects": 0, "findings": 0, "in": 0, "out": 0,
              "pastes": 0, "keys": 0, "wheels": 0, "longtasks": 0, "fetch_errors": 0}
    tmux: dict[str, dict[str, float]] = {}
    writes = {"n": 0, "max": 0.0, "slow": 0}
    sends = {"n": 0, "max": 0.0, "slow": 0}
    findings: list[dict[str, Any]] = []
    by_kind: dict[str, int] = {}
    scroll: dict[str, int] = {}
    paste: dict[str, int] = {}
    mem: dict[str, Any] = {}
    self_ms = 0.0
    page_minutes = 0
    for r in rows:
        t = r.get("t")
        if not isinstance(t, (int, float)) or r.get("terminal") is False:
            continue        # a page that never had a terminal says nothing of the terminal's day
        hr = hours[datetime.fromtimestamp(t).hour]
        for f in r.get("findings") or []:
            if isinstance(f, dict):
                findings.append(f)
                k = str(f.get("kind") or "")
                by_kind[k] = by_kind.get(k, 0) + 1
                hr["findings"] += 1
                totals["findings"] += 1
                if k == "scroll-stall":
                    hr["stalls"] += 1
                    totals["stalls"] += 1
                if k == "reconnect":
                    hr["reconnects"] += 1
                    totals["reconnects"] += 1
        if r.get("src") == "server":
            for cmd, s in (r.get("tmux") or {}).items():
                if not isinstance(s, dict):
                    continue
                a = tmux.setdefault(cmd, {"n": 0, "ms": 0.0, "max": 0.0, "timeouts": 0, "slow": 0})
                a["n"] += s.get("n", 0)
                a["ms"] += s.get("ms", 0)
                a["max"] = max(a["max"], s.get("max", 0))
                a["timeouts"] += s.get("timeouts", 0)
                a["slow"] += s.get("slow", 0)
            for into, got in ((writes, r.get("writes")), (sends, r.get("sends"))):
                if isinstance(got, dict):
                    into["n"] += got.get("n", 0)
                    into["max"] = max(into["max"], got.get("max", 0))
                    into["slow"] += got.get("slow", 0)
            continue
        page_minutes += 1
        for fr in (r.get("frames") or {}).values():
            if not isinstance(fr, dict):
                continue
            h = [0] * (len(EDGES) + 1)
            _hist_add(h, fr.get("h"))
            _hist_add(hist, h)
            _hist_add(hr["hist"], h)
            top = max(top, float(fr.get("max") or 0))
            n = sum(h)
            hr["frames"] += n
            totals["frames"] += n
            slow = _over(h, SLOW_FRAME_MS)
            hr["slow"] += slow
            totals["slow"] += slow
        errs = r.get("errors") or {}
        if isinstance(errs, dict):
            e = sum(v for v in errs.values() if isinstance(v, (int, float)))
            hr["errors"] += int(e)
            totals["errors"] += int(e)
            totals["fetch_errors"] += int(errs.get("fetch") or 0)
        for tm in (r.get("terms") or {}).values():
            if isinstance(tm, dict):
                for k in ("in", "out"):
                    v = int(tm.get(k) or 0)
                    hr[k] += v
                    totals[k] += v
                totals["pastes"] += int(tm.get("pastes") or 0)
                totals["keys"] += int(tm.get("keys") or 0)
                totals["wheels"] += int(tm.get("wheels") or 0)
        lt = r.get("longtasks") or {}
        if isinstance(lt, dict):
            totals["longtasks"] += int(lt.get("n") or 0)
        for src, into in ((r.get("scroll"), scroll), (r.get("paste"), paste)):
            if isinstance(src, dict):
                for k, v in src.items():
                    if isinstance(v, (int, float)):
                        into[k] = into.get(k, 0) + int(v)
        if isinstance(r.get("mem"), dict) and r["mem"]:
            mem = {**r["mem"], "t": t}
        if isinstance(r.get("self"), dict):
            self_ms += float(r["self"].get("ms") or 0)
    out_hours = []
    for hr in hours:
        h = hr.pop("hist")
        hr["p95"] = percentile(h, 0.95)
        out_hours.append(hr)
    findings.sort(key=lambda f: -(f.get("t") or 0))
    files = _files(data_root)
    recovery_err = _inspect_recovery_error(data_root)
    out: dict[str, Any] = {
        "day": day,
        **mode(data_root, now),
        "totals": {**totals, "p50": percentile(hist, 0.5), "p95": percentile(hist, 0.95), "max": round(top, 1),
                   "page_minutes": page_minutes, "self_ms": round(self_ms, 1)},
        "edges": list(EDGES),
        "hist": hist,
        "hours": out_hours,
        "findings": findings[:60],
        "by_kind": by_kind,
        "scroll": scroll,
        "paste": paste,
        "mem": mem,
        "server": {"tmux": {k: {**v, "avg": round(v["ms"] / v["n"], 1) if v["n"] else 0} for k, v in tmux.items()},
                   "writes": writes, "sends": sends},
        "files": files,
    }
    if recovery_err:
        out["error"] = recovery_err
    return out


def _files(data_root: Path) -> dict[str, Any]:
    d = log_dir(data_root)
    light = full = 0
    n_full = 0
    if d.exists():
        for p in d.iterdir():
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if p.name.startswith("light-"):
                light += size
            elif p.name.startswith("full-"):
                full += size
                n_full += 1
    return {"folder": str(d), "light_bytes": light, "full_bytes": full, "full_files": n_full}


def report(data_root: Path, now: float | None = None, tmux_version: str = "") -> dict[str, Any]:
    """The bundle for a bug report: the day's light rows, the last hour of
    the full log (when it was on), versions, the system, the terminal's
    settings. Bounded, and with no text anyone typed or the terminal printed."""
    from . import __version__
    now = time.time() if now is None else now
    try:
        cfg = app_settings.load(data_root)
    except Exception:  # noqa: BLE001
        cfg = {}
    full: list[Any] = []
    d = log_dir(data_root)
    if d.exists():
        since_ms = (now - 3600) * 1000
        for p in sorted(d.glob("full-*.jsonl"), reverse=True):
            try:
                if p.stat().st_mtime < now - 3600:
                    break
            except OSError:
                continue
            got = []
            for r in _read_rows(p):
                e = r.get("e")
                if isinstance(e, list) and e and isinstance(e[0], (int, float)) and e[0] >= since_ms:
                    got.append(r)
            full = got + full
            if len(full) > 200_000:
                full = full[-200_000:]
                break
    today = _day(now)
    yesterday = _day(now - 86400)
    recovery_err = _inspect_recovery_error(data_root)
    out: dict[str, Any] = {
        "made": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "what": "Slightly Parallel terminal log: counts, sizes and times only — no typed, pasted or printed text.",
        "versions": {"slightly_parallel": __version__, "python": platform.python_version(), "tmux": tmux_version},
        "system": {"os": platform.system(), "release": platform.release(), "machine": platform.machine(),
                   "platform": sys.platform, "cpus": os.cpu_count()},
        "settings": {k: v for k, v in cfg.items() if k.startswith("terminal.")},
        "mode": mode(data_root, now),
        "summary": summary(data_root, today, now),
        "light": {yesterday: _read_rows(_light_path(data_root, yesterday)), today: _read_rows(_light_path(data_root, today))},
        "full_last_hour": full,
        "server_now": REC.peek(data_root),
    }
    if recovery_err:
        out["error"] = recovery_err
    return out


def days_kept(data_root: Path) -> list[str]:
    d = log_dir(data_root)
    if not d.exists():
        return []
    return sorted(p.name[6:16] for p in d.glob("light-*.jsonl"))


__all__ = ["MODES", "EDGES", "REC", "Recorder", "accept", "housekeep", "log_dir", "mode", "percentile",
           "report", "set_mode", "summary", "timed", "validate", "days_kept",
           "PAGE_ROUTES", "client_record"]
