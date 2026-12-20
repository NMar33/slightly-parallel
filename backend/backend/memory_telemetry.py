"""Stage 2c Chat & Agent Memory telemetry, textless Offline Replay, online experiments, and doctor health.

Implements §7.1–§7.4 of the Stage 2 specification:
- Project-scoped telemetry ledger ``projects/<project>/memory/memory_reads.jsonl``, textless
  pre-threshold snapshots ``projects/<project>/memory/memory_replay/<read_id>.json.gz``, and
  experiment state ``projects/<project>/memory/experiment_state.json`` serialized under
  ``hookshared.locked(proj_mem_dir / "telemetry")`` (never unlinking ``.lock`` files).
- Strict P10 & mode gating: zero files/directories written when ``resolve_chat_memory_state != "on"``
  or ``telemetry.enabled == False``, and pure read/replay/metrics/doctor calls never write to disk.
- Fault-tolerant event writers (``record_memory_read``, ``ack_memory_delivery``,
  ``record_memory_expand``, ``record_memory_bypass``, ``record_stop_observation``) that never
  crash memory reads on I/O errors, plus retention cleanup (``replay_retention_days`` default 90,
  ``reads_retention_days`` default 365).
- Exact textless Offline Replay (``replay_memory_read``) storing zero chat/log/quote text and
  using exact ``(ascii_chars, non_ascii_chars)`` synthetic token stubs to reproduce identical
  selected addresses, levels, and ``tokens_est`` even after task closure, ``PATCH``, or lineage edits,
  while supporting alternative ``half_life_scale``, ``focus_boost``, ``focus_count``, ``gamma``,
  ``d_log``, ``budget``, and ``explore`` overrides.
- 3-level Recall (``Parent Map Recall``, ``Addr Map Recall``, ``Target Depth Hit``) and
  post-window ``window_observability`` / ``bypass_severity 0/1/2`` over ``turn_offset in 0..3``.
- Deterministic ``SHA-256`` 3-arm online experiment assignment with ``max_chats`` quota,
  config immutability per ``exp_id``, and ``freeze`` / critical-task bypass.
- Read-only ``doctor_memory_health`` and ``check_weight_calibration_hint`` (cooldown 15 turns,
  disabled by default).
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import gzip
import hashlib
import json
import logging
import math
from contextlib import contextmanager
from functools import lru_cache
import threading
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import time
import zlib
from typing import Any, Iterable, Iterator, Mapping, Sequence

from . import (
    app_settings,
    chatmarkup_core,
    chatmemory,
    chatstore,
    corelib,
    csvio,
    hookshared,
    memory_index,
    memory_invalidation,
    memory_lineage,
    memory_pack_candidates,
    memory_pack_engine,
    memory_scoring,
)
from .db import ViewStore

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants (named for refactoring_budget.py compliance)
# ---------------------------------------------------------------------------

ALGO_VERSION = "stage2.v1"
ESTIMATOR_VERSION = "bpe_cyr_ascii.v1"

PROJECT_MEMORY_DIRNAME = "memory"
TELEMETRY_LOCK_STEM = "telemetry"
READS_LOG_FILENAME = "memory_reads.jsonl"
REPLAY_DIRNAME = "memory_replay"
EXPERIMENT_STATE_FILENAME = "experiment_state.json"

TELEMETRY_LOCK_TIMEOUT_S = 5.0
SECONDS_PER_DAY_S = 86_400
RETENTION_CLOCK_SKEW_S = 300
DEFAULT_READS_RETENTION_DAYS = 365
DEFAULT_REPLAY_RETENTION_DAYS = 90
DEFAULT_EXPERIMENT_MAX_CHATS_LIMIT = 50
EVENT_ID_RANDOM_BYTES = 6
EXPERIMENT_HASH_BYTES = 8
OBSERVATION_WINDOW_MAX_OFFSET_STEPS = 3
TARGETED_EXPAND_MAX_ITEMS = 2
VACUUM_EXPAND_MIN_ITEMS = 5
BYPASS_SEVERITY_HIGH_MIN_COUNT = 2

DOCTOR_INV_WINDOW_MAX_ITEMS = 100
DOCTOR_INV_LOW_MIN_SAMPLE_COUNT = 50
DOCTOR_INV_HIGH_MIN_SAMPLE_COUNT = 5
DOCTOR_INV_LOW_RATE_LIMIT = 0.01
DOCTOR_INV_HIGH_RATE_LIMIT = 0.30

DOCTOR_CORE_REF_BUDGET_LIMIT = 15_000
DOCTOR_CORE_RECENT_DAYS = 30
DOCTOR_CORE_WARN_TOKENS_LIMIT = 3_500
DOCTOR_CORE_ERROR_TOKENS_LIMIT = 5_250
DOCTOR_IMPORTANT_MIN_WEIGHT_LIMIT = 4

DOCTOR_CALIB_MIN_TURNS_COUNT = 100
DOCTOR_CALIB_MIN_CHATS_COUNT = 5
DOCTOR_CALIB_W4_SHARE_LIMIT = 0.25
DOCTOR_CALIB_EMPTY_SHARE_LIMIT = 0.60
CALIBRATION_HINT_COOLDOWN_STEPS = 15

DOCTOR_TAIL_P90_WARN_STEPS = 15
PERCENT_SCALE_LIMIT = 100.0
P90_QUANTILE_RATIO_LIMIT = 0.90

EXPERIMENT_ARMS: tuple[str, ...] = ("low", "mid", "high")
CORE_CLOSED_SHELF_WEIGHT = 3
EXP_MAX_BUDGET_TOKENS = 200_000
EXP_MAX_FOCUS_COUNT = 500
EXP_MAX_FOCUS_BOOST = 10.0
EXP_MIN_POSITIVE_SCALE = 0.05
EXP_MAX_HALF_LIFE_SCALE = 100.0
EXP_MAX_GAMMA_LIMIT = 5.0
EXP_MAX_D_LOG_LIMIT = 20.0
VALID_EXPERIMENT_KNOBS: frozenset[str] = frozenset({
    "focus_boost",
    "focus_count",
    "budget",
    "compact_budget",
    "half_life_scale",
    "gamma",
    "d_log",
})
VALID_BYPASS_EVENT_KINDS: frozenset[str] = frozenset({
    "mcp_search",
    "task_thread_detail",
    "raw_chat_memory",
    "read_raw_chat_md",
    "operator_problem",
})
VALID_ROLES: frozenset[str] = frozenset({"worker", "critic", "coordinator", "unknown"})

_RAW_MARKUP_ATTEMPT_RE = re.compile(r"(?m)^\s*#[uma]\(")
_PROBLEM_SOLVED_RE = re.compile(r"(?<![\w#])#problem\s+solved\b", re.IGNORECASE)


class ExperimentConfigError(ValueError):
    """Raised when an active experiment attempts to mutate ``knob`` or ``arms`` under an existing ``exp_id``."""

    def __init__(self, detail: str, *, status_code: int = 409) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Settings, paths, locking, and atomic I/O helpers
# ---------------------------------------------------------------------------


def project_memory_dir(data_root: str | Path, project: str) -> Path:
    return chatstore.project_dir(Path(data_root), str(project).strip()) / PROJECT_MEMORY_DIRNAME


def reads_log_path(data_root: str | Path, project: str) -> Path:
    return project_memory_dir(data_root, project) / READS_LOG_FILENAME


def replay_snapshot_path(data_root: str | Path, project: str, read_id: str) -> Path:
    return project_memory_dir(data_root, project) / REPLAY_DIRNAME / f"{str(read_id).strip()}.json.gz"


def experiment_state_path(data_root: str | Path, project: str) -> Path:
    return project_memory_dir(data_root, project) / EXPERIMENT_STATE_FILENAME


def _now_iso(now_ts: float | None = None) -> tuple[float, str]:
    ts = float(time.time() if now_ts is None else now_ts)
    return ts, datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_ts_epoch(raw_ts: Any, fallback_epoch: Any = None) -> float | None:
    if isinstance(fallback_epoch, (int, float)) and not isinstance(fallback_epoch, bool):
        return float(fallback_epoch)
    s = str(raw_ts or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _normalize_delivery_key(raw_dk: Any) -> str | None:
    if raw_dk is None:
        return None
    if isinstance(raw_dk, str):
        clean = raw_dk.strip()
        return clean or None
    if isinstance(raw_dk, (list, tuple)) and len(raw_dk) == 2:
        p0 = str(raw_dk[0] or "").strip()
        p1 = str(raw_dk[1] or "").strip()
        if p0 and p1:
            return f"{p0}::{p1}"
    return None


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return default
        try:
            return int(s)
        except ValueError:
            return default
    return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else default
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return default
        try:
            f = float(s)
            return f if math.isfinite(f) else default
        except ValueError:
            return default
    return default


def _safe_seq(val: Any) -> Sequence[Any]:
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes, bytearray)):
        return val
    return ()


def _safe_mapping(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def _read_raw_settings_doc(data_root: Path, settings_doc: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(settings_doc, Mapping):
        return dict(settings_doc)
    return chatmarkup_core.read_json_strict(data_root / chatmarkup_core.SETTINGS_FILENAME)


def _extract_telemetry_config(raw_settings: Mapping[str, Any]) -> dict[str, Any]:
    opts = app_settings.memory_options(dict(raw_settings))
    return {
        **{k.removeprefix("memory.telemetry."): v for k, v in opts.items() if k.startswith("memory.telemetry.")},
        "weight_calibration_hints": opts["memory.weight_calibration_hints"],
        "experiment": {k.removeprefix("memory.experiment."): v for k, v in opts.items() if k.startswith("memory.experiment.")},
    }


def _is_chat_memory_on(data_root: Path, project: str, agent_id: str,
                       snapshot: memory_index.MemorySnapshot | None = None) -> bool:
    if snapshot is not None:
        return snapshot.mode(agent_id, project) == "on"
    state_info = chatmarkup_core.resolve_chat_memory_state(
        data_root,
        project=project,
        agent_id=agent_id,
    )
    return str(state_info.get("state") or "") == "on"


def _atomic_write_gzip_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(exist_ok=True)
    fresh = not path.exists()
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as raw_fh:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh:
                gz_fh.write(raw_bytes)
            raw_fh.flush()
            os.fsync(raw_fh.fileno())
        # Publish the event time with the snapshot, including historical imports.
        stamp = payload.get("ts_epoch")
        if isinstance(stamp, (int, float)):
            os.utime(tmp_path, (stamp, stamp))
        hookshared.replace_file(tmp_path, path)
        if fresh:
            hookshared.sync_directory(path.parent)
    finally:
        tmp_path.unlink(missing_ok=True)


def _append_jsonl_locked(log_path: Path, event: Mapping[str, Any]) -> None:
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    with open(log_path, "ab") as fh:
        if fh.tell() > 0:
            with open(log_path, "rb") as rfh:
                rfh.seek(-1, os.SEEK_END)
                if rfh.read(1) != b"\n":
                    fh.write(b"\n")
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _rewrite_jsonl_locked(log_path: Path, events: Sequence[Mapping[str, Any]]) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".memory_reads-", suffix=".tmp", dir=str(log_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for ev in events:
                fh.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        hookshared.replace_file(tmp_path, log_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def read_telemetry_events(data_root: str | Path, project: str) -> list[dict[str, Any]]:
    """P10-pure reader of ``projects/<project>/memory/memory_reads.jsonl`` (0 writes, 0 locks)."""
    path = reads_log_path(data_root, project)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    obj.setdefault("_seq", idx)
                    out.append(obj)
    except OSError:
        return []
    return out


def _sanitize_target_ids(target: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep strictly structural target IDs (never ``title``, ``summary``, ``agent_name``, or ``text``)."""
    if not isinstance(target, Mapping):
        return {}
    kind = str(target.get("kind") or "").strip()
    out: dict[str, str] = {"kind": kind} if kind else {}
    if kind == "chat":
        cid = str(target.get("chat") or target.get("id") or "").strip()
        if cid:
            out["chat"] = cid
        tp = str(target.get("topic") or "").strip()
        if tp:
            out["topic"] = tp
    elif kind == "task":
        tid = str(target.get("task") or target.get("id") or "").strip()
        if tid:
            out["task"] = tid
    elif kind == "core":
        crid = str(target.get("core") or target.get("id") or "").strip()
        if crid:
            out["core"] = crid
    else:
        ident = str(target.get("id") or "").strip()
        if ident:
            out["id"] = ident
    return out


def _safe_replay_folder(folder: Path) -> bool:
    memory = folder.parent
    try:
        return (
            folder.name == REPLAY_DIRNAME and not folder.is_symlink() and not memory.is_symlink()
            and not memory.parent.is_symlink() and folder.is_dir()
            and folder.resolve(strict=True) == memory.resolve(strict=True) / REPLAY_DIRNAME
        )
    except (OSError, RuntimeError):
        return False


def _row_timestamp(line: bytes) -> float | None:
    try:
        row = json.loads(line)
        if isinstance(row, dict):
            stamp = _parse_ts_epoch(row.get("ts"), row.get("ts_epoch"))
            return stamp if stamp is not None and math.isfinite(stamp) else None
    except (ValueError, RecursionError, OverflowError):
        pass
    return None


def _prune_expired_rows_locked(path: Path, cutoff: float, latest: float) -> int:
    """Drop expired prefix events, copying the live tail without parsing it.

    Concurrent or backdated appends after a live row wait until that row
    expires. Unknown and far-future timestamps survive without stopping the scan.
    """
    removed = 0
    temp = None
    try:
        with path.open("rb") as source:
            first = source.readline()
            if not first:
                return 0
            timestamp = _row_timestamp(first)
            if timestamp is not None and cutoff <= timestamp <= latest:
                return 0
            fd, name = tempfile.mkstemp(prefix=".memory_reads-", suffix=".tmp", dir=str(path.parent))
            temp = Path(name)
            with os.fdopen(fd, "wb") as output:
                line = first
                while line:
                    if timestamp is None or timestamp > latest:
                        output.write(line)
                    elif timestamp < cutoff:
                        removed += 1
                    else:
                        output.write(line)
                        shutil.copyfileobj(source, output)
                        break
                    line = source.readline()
                    if line:
                        timestamp = _row_timestamp(line)
                if not removed:
                    return 0
                output.flush()
                os.fsync(output.fileno())
        hookshared.replace_file(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return removed


def _snapshot_outside_retention(path: Path, mtime: float, cutoff: float, latest: float) -> bool:
    """Only open a snapshot when the filesystem clock puts it outside the retention window."""
    if cutoff <= mtime <= latest:
        return False
    try:
        with gzip.open(path, "rb") as snapshot:
            stamp = _row_timestamp(snapshot.read())
    except (gzip.BadGzipFile, EOFError, zlib.error):
        stamp = None
    # Filesystem timestamps alone never authorize deletion.
    return stamp is not None and stamp < cutoff


def prune_telemetry_retention(
    data_root: str | Path,
    project: str,
    *,
    settings_doc: Mapping[str, Any] | None = None,
    now_ts: float | None = None,
) -> dict[str, int]:
    """Prune expired replay snapshots and telemetry JSONL rows under ``telemetry.lock``."""
    root = Path(data_root)
    proj = str(project or "").strip()
    proj_mem = project_memory_dir(root, proj)
    if not proj_mem.is_dir():
        return {"removed_snapshots": 0, "removed_events": 0}

    cfg = _extract_telemetry_config(_read_raw_settings_doc(root, settings_doc))
    if not cfg["enabled"]:
        return {"removed_snapshots": 0, "removed_events": 0}
    cur_ts, _iso = _now_iso(now_ts)
    latest = cur_ts + RETENTION_CLOCK_SKEW_S
    replay_cutoff = cur_ts - (cfg["replay_retention_days"] * SECONDS_PER_DAY_S)
    reads_cutoff = cur_ts - (cfg["reads_retention_days"] * SECONDS_PER_DAY_S)

    removed_snaps = 0
    removed_events = 0
    snapshot_error: OSError | None = None

    try:
        with _project_lock(proj_mem) as held:
            if not held:
                return {"removed_snapshots": 0, "removed_events": 0}

            rep_dir = proj_mem / REPLAY_DIRNAME
            if _safe_replay_folder(rep_dir):
                with os.scandir(rep_dir) as entries:
                    for entry in entries:
                        if not entry.name.endswith(".json.gz"):
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            path = Path(entry.path)
                            if not _snapshot_outside_retention(path, info.st_mtime, replay_cutoff, latest):
                                continue
                            if not _safe_replay_folder(rep_dir):
                                break
                            path.unlink()
                            removed_snaps += 1
                        except FileNotFoundError:
                            continue
                        except OSError as exc:
                            snapshot_error = exc

            log_file = proj_mem / READS_LOG_FILENAME
            if log_file.is_file() and not log_file.is_symlink():
                removed_events = _prune_expired_rows_locked(log_file, reads_cutoff, latest)
            if snapshot_error is not None:
                _delay_maintenance(proj_mem, snapshot_error)
                return {"removed_snapshots": removed_snaps, "removed_events": removed_events}
    except Exception as exc:  # noqa: BLE001
        _delay_maintenance(proj_mem, exc)
    else:
        with _MAINTENANCE_LOCK:
            _last_sweep[proj_mem] = (time.monotonic(), cfg["reads_retention_days"], cfg["replay_retention_days"])

    return {"removed_snapshots": removed_snaps, "removed_events": removed_events}


# ---------------------------------------------------------------------------
# Writer / chat metadata resolver (model_id, cli, effort, role, turn)
# ---------------------------------------------------------------------------


def _locate_chat_folder(data_root: Path, project: str, agent_id: str) -> Path | None:
    if not agent_id:
        return None
    direct = chatstore.folder(data_root, project, agent_id)
    if direct.is_dir() and not direct.is_symlink():
        return direct
    for _p, folder in chatstore.folders_of(data_root, agent_id):
        if folder.is_dir() and not folder.is_symlink():
            return folder
    return None


RUNTIME_TAIL_BYTES = 65536


def _runtime_tail(path: Path) -> Iterator[dict[str, Any]]:
    """Bound the work of looking up recent usage and turns regardless of chat age."""
    try:
        with path.open("rb") as fh:
            start = max(0, fh.seek(0, os.SEEK_END) - RUNTIME_TAIL_BYTES)
            fh.seek(start)
            if start:
                fh.readline()
            for line in fh:
                try:
                    item = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(item, dict):
                    yield item
    except OSError:
        return


def extract_chat_runtime_metadata(data_root: str | Path, project: str, agent_id: str) -> dict[str, Any]:
    """Extract ``(model_id, cli, effort, role, session_id, latest_turn)`` P10-purely from disk."""
    root = Path(data_root)
    folder = _locate_chat_folder(root, project, agent_id)
    out: dict[str, Any] = {
        "model_id": "unknown",
        "cli": "unknown",
        "effort": "unknown",
        "role": "unknown",
        "session_id": "",
        "latest_turn": 0,
    }
    if folder is None:
        return out

    meta = chatmarkup_core.read_json_dict(folder / "meta.json")
    if isinstance(meta.get("model"), str) and meta["model"].strip():
        out["model_id"] = meta["model"].strip()
    for cli_key in ("tool", "cli", "client"):
        if isinstance(meta.get(cli_key), str) and meta[cli_key].strip():
            out["cli"] = meta[cli_key].strip()
            break
    if isinstance(meta.get("effort"), str) and meta["effort"].strip():
        out["effort"] = meta["effort"].strip()
    if isinstance(meta.get("session_id"), str) and meta["session_id"].strip():
        out["session_id"] = meta["session_id"].strip()

    raw_role = str(meta.get("role") or "").strip().lower()
    if raw_role in VALID_ROLES:
        out["role"] = raw_role
    elif "critic" in raw_role:
        out["role"] = "critic"
    elif "coord" in raw_role or "lead" in raw_role:
        out["role"] = "coordinator"
    elif "worker" in raw_role:
        out["role"] = "worker"

    mc = meta.get("message_count")
    if isinstance(mc, int) and not isinstance(mc, bool) and mc > out["latest_turn"]:
        out["latest_turn"] = mc

    for rec in _runtime_tail(folder / "usage.jsonl"):
        if rec.get("helper"):
            continue
        for key, field in (("model", "model_id"), ("tool", "cli"), ("effort", "effort")):
            val = rec.get(key)
            if isinstance(val, str) and val.strip():
                out[field] = val.strip()
        out["latest_turn"] = max(out["latest_turn"], _safe_int(rec.get("turn")))

    for rec in _runtime_tail(folder / "turns.jsonl"):
        if not rec.get("ping"):
            out["latest_turn"] = max(out["latest_turn"], _safe_int(rec.get("turn")))
    if not out["latest_turn"]:
        try:
            with (folder / "chat.md").open("rb") as fh:
                fh.seek(max(0, fh.seek(0, os.SEEK_END) - RUNTIME_TAIL_BYTES))
                turns = re.findall(rb"^## Turn ([0-9]{1,9})\b", fh.read(), re.MULTILINE)
                if turns:
                    out["latest_turn"] = int(turns[-1])
        except OSError:
            pass

    return out


# ---------------------------------------------------------------------------
# §7.1: Textless pre-threshold snapshot builder & Offline Replay
# ---------------------------------------------------------------------------


def _char_stats(text: str) -> dict[str, int]:
    """Exact ``(ascii_chars, non_ascii_chars, tokens)`` storing ZERO source text."""
    if not text:
        return {"ascii_chars": 0, "non_ascii_chars": 0, "tokens": 0}
    ascii_n = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_n = len(text) - ascii_n
    return {
        "ascii_chars": ascii_n,
        "non_ascii_chars": non_ascii_n,
        "tokens": chatmemory.estimate_tokens(text),
    }


def _stub_from_stats(stats: Mapping[str, Any] | None) -> str:
    """Synthesize a non-whitespace textless placeholder with exact ``(ascii_chars, non_ascii_chars)``."""
    if not isinstance(stats, Mapping):
        return ""
    a_n = max(0, int(stats.get("ascii_chars") or 0))
    na_n = max(0, int(stats.get("non_ascii_chars") or 0))
    if a_n == 0 and na_n == 0:
        return ""
    return ("x" * a_n) + ("я" * na_n)


def _selection_checksum(
    selected_fragments: Mapping[str, Any],
    selected_messages: Mapping[str, Any],
    footer_offers: Sequence[Mapping[str, Any]],
    tokens_est: int,
) -> str:
    canon = {
        "selected_fragments": {
            str(k): {"log": bool(v.get("log")), "work_level": int(v.get("work_level") or 0)}
            for k, v in sorted(selected_fragments.items())
        },
        "selected_messages": {str(k): int(v) for k, v in sorted(selected_messages.items())},
        "footer_addrs": [
            f"{off.get('chat_id', '')}:{off.get('addr', '')}:{off.get('level', '')}"
            for off in footer_offers
        ],
        "tokens_est": int(tokens_est),
    }
    raw = json.dumps(canon, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _lookup_raw_message_w_msg(data_root: Path, project: str, chat_id: str, turn: int, side: str, msg_id: str) -> int:
    folder = _locate_chat_folder(data_root, project, chat_id)
    if folder is None:
        return 1
    markup_doc = chatmarkup_core.read_json_dict(folder / chatmarkup_core.MEMORY_DIRNAME / chatmarkup_core.MARKUP_FILENAME)
    by_turn = markup_doc.get("by_turn")
    if not isinstance(by_turn, Mapping):
        return 1
    t_rec = by_turn.get(str(turn))
    if not isinstance(t_rec, Mapping):
        return 1
    if side in ("u", "a"):
        s_rec = t_rec.get(side)
        st = memory_scoring.parse_message_markup_state(s_rec if isinstance(s_rec, Mapping) else None)
        return st.w_msg
    if side == "m" and isinstance(t_rec.get("m"), list):
        for mr in t_rec["m"]:
            if isinstance(mr, Mapping) and str(mr.get("msg_id") or "") == msg_id:
                return memory_scoring.parse_message_markup_state(mr).w_msg
    return 1


def _load_core_task_ids(data_root: Path, target_kind: str, target_id: str) -> set[str]:
    core_tasks_set: set[str] = set()
    links_path = data_root / corelib.LINKS_FILE
    if target_kind == "core" and links_path.is_file():
        for lrow in csvio.read_rows(links_path):
            if str(lrow.get("core_id") or "") == target_id and str(lrow.get("kind") or "") == "task":
                btk = memory_scoring.normalize_task_id(str(lrow.get("target") or ""))
                if btk:
                    core_tasks_set.add(btk)
    return core_tasks_set


def _infer_closed_in_core(
    item: Mapping[str, Any],
    *,
    w_frag: int,
    d_val: int,
    p_base: float,
    suppressed: bool,
    target_kind: str,
) -> bool:
    if "closed_in_core" in item:
        return bool(item["closed_in_core"])
    if not suppressed and w_frag == CORE_CLOSED_SHELF_WEIGHT and target_kind == "core":
        p_open = memory_scoring.decay_score(CORE_CLOSED_SHELF_WEIGHT, d_val, closed_in_core=False)
        p_closed = memory_scoring.decay_score(CORE_CLOSED_SHELF_WEIGHT, d_val, closed_in_core=True)
        return abs(p_base - p_closed) < abs(p_base - p_open)
    return False


def _resolve_suppressed_inv_params(
    *,
    qid: str,
    w_frag: int,
    wo_val: int | None,
    suppressed: bool,
    closed_in_core: bool,
    scope_key: str,
    inv_by: Mapping[str, Sequence[Mapping[str, Any]]],
    core_tasks_set: set[str],
    chrono_by_qual: Mapping[str, int],
    total_frags: int,
    frag_ts_list: Sequence[int],
) -> tuple[int, int, int, int]:
    if not suppressed:
        return 0, 0, 0, 0
    edges = inv_by.get(qid, ())
    if not edges:
        return w_frag, memory_scoring.shelf_for_weight(w_frag, closed_in_core=closed_in_core), 0, 0
    best_edge = min(edges, key=lambda e: int(e.get("accepted_at_ns") or 0))
    snap = memory_invalidation.select_anchor_snapshot(
        best_edge,
        scope_key,
        core_task_ids=core_tasks_set or None,
    )
    w_at_inv = 0 if (wo_val is not None and wo_val == 0) else int(snap.get("w_frag") or w_frag)
    f_at_inv = int(snap.get("f_at_inv") or 0)
    d_before_inv = int(snap.get("d_before_inv") or 0)
    fc = str(best_edge.get("from_chat") or "").strip()
    ff = str(best_edge.get("from_frag") or best_edge.get("from_fragment") or "").strip()
    comp_q = f"{fc}/{ff}"
    if comp_q in chrono_by_qual:
        d_inv = (total_frags - 1) - chrono_by_qual[comp_q]
    else:
        e_ns = int(best_edge.get("accepted_at_ns") or 0)
        d_inv = sum(1 for fns in frag_ts_list if fns > e_ns)
    return w_at_inv, f_at_inv, d_before_inv, d_inv


def _compute_suppressed_decay_scores(
    *,
    w_at_inv: int,
    f_at_inv: int,
    d_before_inv: int,
    d_inv: int,
    fb_frag: float,
    closed_f: bool,
    hl_scale: float,
) -> tuple[float, float, bool]:
    if w_at_inv <= 0:
        return 0.0, 0.0, False
    if w_at_inv < memory_invalidation.MIN_INV_DECAY_WEIGHT:
        p_foc = fb_frag
        return 0.0, p_foc, (p_foc >= memory_scoring.MIN_LOG_SCORE)
    p_at_inv = _scaled_decay_score(
        w_at_inv,
        d_before_inv,
        closed_in_core=closed_f,
        half_life_scale=hl_scale,
        shelf=f_at_inv,
    )
    inv_hl = float(memory_invalidation.INV_DECAY_HALF_LIFE_STEPS) * max(EXP_MIN_POSITIVE_SCALE, hl_scale)
    p_base = p_at_inv / (1.0 + max(0, d_inv) / inv_hl)
    p_foc = p_base + fb_frag
    return p_base, p_foc, (p_foc >= memory_scoring.MIN_LOG_SCORE)


def apply_experiment_bundle_overrides(
    data_root: str | Path,
    bundle: dict[str, Any],
    engine_overrides: Mapping[str, Any],
    snapshot: memory_index.MemorySnapshot | None = None,
) -> dict[str, Any]:
    """Apply online experiment ``half_life_scale`` and/or ``d_log`` overrides to ``bundle``."""
    if not engine_overrides:
        return bundle
    has_hl = "half_life_scale" in engine_overrides
    has_dlog = "d_log" in engine_overrides
    if not has_hl and not has_dlog:
        return bundle

    root = Path(data_root)
    mutated = dict(bundle)
    hl_scale = float(engine_overrides.get("half_life_scale", 1.0))
    d_log = float(engine_overrides.get("d_log", memory_pack_engine.DELTA_LEVEL_LOG))
    d_log_shift = (d_log - memory_pack_engine.DELTA_LEVEL_LOG) if has_dlog else 0.0

    target_obj = dict(mutated.get("target") or {})
    target_kind = str(target_obj.get("kind") or "chat")
    target_id = str(target_obj.get("id") or "")
    scope_key = f"{target_kind}:{target_id}"

    idx = snapshot or memory_index.read_snapshot(root)
    inv_by = idx.invalidated_by
    ifr_by_qual = {ifr.qualified_id: ifr for flist in idx.by_chat.values() for ifr in flist}
    core_tasks_set = _load_core_task_ids(root, target_kind, target_id)

    frags_raw = mutated.get("fragments")
    frag_closed_by_qual: dict[str, bool] = {}
    if isinstance(frags_raw, list):
        raw_frags_dicts = [f for f in frags_raw if isinstance(f, dict)]
        total_frags = len(raw_frags_dicts)
        chrono_by_qual = {
            str(f.get("qual_id") or ""): int(f.get("chrono_idx") or idx_f)
            for idx_f, f in enumerate(raw_frags_dicts)
        }
        frag_ts_list = [int(f.get("accepted_at_ns") or 0) for f in raw_frags_dicts]

        new_frags: list[Any] = []
        for f_raw in frags_raw:
            if not isinstance(f_raw, dict):
                new_frags.append(f_raw)
                continue
            fc = dict(f_raw)
            qid = str(fc.get("qual_id") or "")
            w_frag = int(fc.get("w_frag") or 0)
            d_val = int(fc.get("d") or 0)
            orig_p_base = float(fc.get("p_base") or 0.0)
            fb_frag = float(fc.get("fb_frag") or 0.0)
            suppressed = bool(fc.get("suppressed"))

            closed_f = _infer_closed_in_core(
                fc, w_frag=w_frag, d_val=d_val, p_base=orig_p_base, suppressed=suppressed, target_kind=target_kind,
            )
            fc["closed_in_core"] = closed_f
            frag_closed_by_qual[qid] = closed_f

            if has_hl:
                if suppressed:
                    ifr = ifr_by_qual.get(qid)
                    wo_val = ifr.weight_override if ifr is not None else None
                    w_inv, f_inv, d_bef, d_i = _resolve_suppressed_inv_params(
                        qid=qid,
                        w_frag=w_frag,
                        wo_val=wo_val,
                        suppressed=True,
                        closed_in_core=closed_f,
                        scope_key=scope_key,
                        inv_by=inv_by,
                        core_tasks_set=core_tasks_set,
                        chrono_by_qual=chrono_by_qual,
                        total_frags=total_frags,
                        frag_ts_list=frag_ts_list,
                    )
                    p_base, p_foc, adm_log = _compute_suppressed_decay_scores(
                        w_at_inv=w_inv,
                        f_at_inv=f_inv,
                        d_before_inv=d_bef,
                        d_inv=d_i,
                        fb_frag=fb_frag,
                        closed_f=closed_f,
                        hl_scale=hl_scale,
                    )
                else:
                    if w_frag <= 0:
                        p_base, p_foc, adm_log = 0.0, 0.0, False
                    else:
                        p_base = _scaled_decay_score(w_frag, d_val, closed_in_core=closed_f, half_life_scale=hl_scale)
                        p_foc = p_base + fb_frag
                        adm_log = memory_scoring.is_admitted(w_frag, p_base, fb_frag)
                    if bool(fc.get("has_work")) and w_frag > 0:
                        w_wk = memory_scoring.work_weight(w_frag)
                        p_work = _scaled_decay_score(w_wk, d_val, closed_in_core=closed_f, half_life_scale=hl_scale)
                        fc["p_work"] = p_work
                        fc["p_work_focused"] = p_work + fb_frag
                        fc["admitted_work"] = memory_scoring.is_admitted(w_wk, p_work, fb_frag)
                fc["p_base"] = p_base
                fc["p_focused"] = p_foc
                fc["admitted_log"] = adm_log
            else:
                adm_log = bool(fc.get("admitted_log"))
                p_foc = float(fc.get("p_focused") or 0.0)

            if adm_log and d_log_shift != 0.0:
                fc["p_focused"] = p_foc + d_log_shift
            new_frags.append(fc)
        mutated["fragments"] = new_frags

    if has_hl and isinstance(mutated.get("messages"), list):
        new_msgs: list[Any] = []
        for m_raw in mutated["messages"]:
            if not isinstance(m_raw, dict):
                new_msgs.append(m_raw)
                continue
            mc = dict(m_raw)
            w_val = int(mc.get("w") or 0)
            d_val = int(mc.get("d") or 0)
            pq = mc.get("parent_frag_qual_id")
            pq_str = str(pq).strip() if isinstance(pq, str) and pq.strip() else None
            closed_m = (
                frag_closed_by_qual.get(pq_str, False)
                if pq_str is not None and "closed_in_core" not in mc
                else _infer_closed_in_core(
                    mc,
                    w_frag=w_val,
                    d_val=d_val,
                    p_base=float(mc.get("p_base") or 0.0),
                    suppressed=False,
                    target_kind=target_kind,
                )
            )
            mc["closed_in_core"] = closed_m
            new_p = _scaled_decay_score(w_val, d_val, closed_in_core=closed_m, half_life_scale=hl_scale)
            b_foc_m = float(mc.get("boost_focus") or 0.0)
            adm_hl = memory_scoring.is_admitted(w_val, new_p, b_foc_m)
            mc["p_base"] = new_p
            mc["p_focused"] = new_p + b_foc_m
            mc["admitted_hl"] = adm_hl
            mc["admitted_full"] = (
                w_val >= memory_pack_candidates.MIN_FULL_ADMISSION_WEIGHT
                and adm_hl
                and int(mc.get("full_tokens") or 0) > int(mc.get("hl_tokens") or 0)
            )
            new_msgs.append(mc)
        mutated["messages"] = new_msgs

    return mutated


def build_textless_replay_snapshot(
    data_root: str | Path,
    *,
    read_id: str,
    project: str,
    caller_chat: str,
    bundle: Mapping[str, Any],
    packed: Mapping[str, Any],
    focus: Mapping[str, Any] | None = None,
    explicit_fields: Sequence[str] = (),
    effective_params: Mapping[str, Any] | None = None,
    exp_id: str | None = None,
    exp_arm: str | None = None,
    ts: str = "",
    ts_epoch: float = 0.0,
    snapshot: memory_index.MemorySnapshot | None = None,
) -> dict[str, Any]:
    """Build a 100% textless pre-threshold replay snapshot (§7.1, fork #5A)."""
    root = Path(data_root)
    idx = snapshot or memory_index.read_snapshot(root)
    by_chat = idx.by_chat
    inv_by = idx.invalidated_by
    ifr_by_qual: dict[str, memory_index.IndexedFragment] = {
        ifr.qualified_id: ifr
        for flist in by_chat.values()
        for ifr in flist
    }

    target_obj = dict(bundle.get("target") or {})
    target_kind = str(target_obj.get("kind") or "chat")
    target_id = str(target_obj.get("id") or "")
    scope_key = f"{target_kind}:{target_id}"

    # Effective header folded with exp_badge so textless replay never mismatches substring checks.
    raw_header = str(bundle.get("header_text") or "").strip()
    raw_badge = str(bundle.get("exp_badge") or "").strip()
    if "transfer_sources" in bundle and packed.get("transfer"):
        # Record only numeric statistics of the final, source-aware header.
        ctx = memory_pack_engine._BundleContext(bundle)
        ctx.transfer = dict(packed["transfer"])
        eff_header = memory_pack_engine._transfer_header(ctx, raw_header)
    elif raw_header:
        eff_header = f"{raw_header}\n{raw_badge}" if (raw_badge and raw_badge not in raw_header) else raw_header
    else:
        eff_header = raw_badge
    header_stats = _char_stats(eff_header)

    tail_snaps: list[dict[str, Any]] = []
    for raw_t in _safe_seq(bundle.get("tail_items")):
        if not isinstance(raw_t, Mapping):
            continue
        t_txt = str(raw_t.get("text") or "").strip()
        exp_c = str(raw_t.get("expand_call") or "").strip()
        t_note = (
            " [unconfirmed tail]"
            if raw_t.get("unconfirmed_target_tail") and "нефрагментированный хвост" not in t_txt
            else ""
        )
        t_trunc = (
            f" ({exp_c})"
            if raw_t.get("truncated") and exp_c and exp_c not in t_txt
            else ""
        )
        eff_tail_txt = f"{t_txt}{t_note}{t_trunc}" if t_txt else ""
        tail_snaps.append({
            "chat_id": str(raw_t.get("chat_id") or ""),
            "turn": int(raw_t.get("turn") or 0),
            "turn_ts_ns": int(raw_t.get("turn_ts_ns") or 0),
            "tokens": int(raw_t.get("tokens") or 0),
            "text_stats": _char_stats(t_txt),
            "rendered_stats": _char_stats(eff_tail_txt),
            "truncated": bool(raw_t.get("truncated")),
            "unconfirmed_target_tail": bool(raw_t.get("unconfirmed_target_tail")),
            "expand_call": exp_c,
        })

    # Pre-scan fragment timestamps for d_inv recovery when needed.
    raw_frags_list = [dict(f) for f in (bundle.get("fragments") or ()) if isinstance(f, Mapping)]
    total_frags = len(raw_frags_list)
    chrono_by_qual = {
        str(f.get("qual_id") or ""): int(f.get("chrono_idx") or idx_f)
        for idx_f, f in enumerate(raw_frags_list)
    }
    frag_ts_list = [int(f.get("accepted_at_ns") or 0) for f in raw_frags_list]

    # Collect linked tasks of a core target directly from core_links.csv (P10-pure).
    core_tasks_set = _load_core_task_ids(root, target_kind, target_id)

    frag_snaps: list[dict[str, Any]] = []
    frag_imp_by_qual: dict[str, int] = {}
    frag_closed_by_qual: dict[str, bool] = {}

    for f in raw_frags_list:
        qid = str(f.get("qual_id") or "")
        ifr = ifr_by_qual.get(qid)
        imp_val = ifr.importance if ifr is not None else int(f.get("w_frag") or 0)
        wo_val = ifr.weight_override if ifr is not None else None
        frag_imp_by_qual[qid] = imp_val

        w_frag = int(f.get("w_frag") or 0)
        d_val = int(f.get("d") or 0)
        p_base = float(f.get("p_base") or 0.0)
        suppressed = bool(f.get("suppressed"))

        closed_in_core = _infer_closed_in_core(f, w_frag=w_frag, d_val=d_val, p_base=p_base, suppressed=suppressed, target_kind=target_kind)
        frag_closed_by_qual[qid] = closed_in_core

        w_at_inv, f_at_inv, d_before_inv, d_inv = _resolve_suppressed_inv_params(
            qid=qid,
            w_frag=w_frag,
            wo_val=wo_val,
            suppressed=suppressed,
            closed_in_core=closed_in_core,
            scope_key=scope_key,
            inv_by=inv_by,
            core_tasks_set=core_tasks_set,
            chrono_by_qual=chrono_by_qual,
            total_frags=total_frags,
            frag_ts_list=frag_ts_list,
        )

        rep_snaps: list[dict[str, Any]] = []
        for rep in _safe_seq(f.get("inline_replacements")):
            if not isinstance(rep, Mapping):
                continue
            raw_short_r = str(rep.get("short_ptr") or "").rstrip()
            short_stripped = raw_short_r.lstrip(" ")
            short_indent = len(raw_short_r) - len(short_stripped)
            raw_inline_r = str(rep.get("inline_block") or "").rstrip()
            rep_snaps.append({
                "active_head": str(rep.get("active_head") or ""),
                "chain": [str(c) for c in _safe_seq(rep.get("chain"))],
                "inline_tokens": int(rep.get("inline_tokens") or 0),
                "short_tokens": int(rep.get("short_tokens") or 0),
                "log_stats": _char_stats(str(rep.get("log") or "").strip()),
                "short_indent": short_indent,
                "short_ptr_stats": _char_stats(short_stripped),
                "inline_block_stats": _char_stats(raw_inline_r),
            })

        raw_wfull = str(f.get("work_full_text") or "").strip()
        dup_disc = f"[{memory_pack_engine.DISCLAIMER_AGENT}]"
        if raw_wfull.startswith(dup_disc):
            raw_wfull = raw_wfull[len(dup_disc) :].lstrip("\n")

        frag_snaps.append({
            "qual_id": qid,
            "chat_id": str(f.get("chat_id") or ""),
            "frag_id": str(f.get("frag_id") or ""),
            "topic_id": str(f.get("topic_id") or ""),
            "turns": [int(t) for t in (f.get("turns") or ())],
            "chrono_idx": int(f.get("chrono_idx") or 0),
            "accepted_at_ns": int(f.get("accepted_at_ns") or 0),
            "imp": imp_val,
            "weight_override": wo_val,
            "w_frag": w_frag,
            "d": d_val,
            "p_base": p_base,
            "fb_frag": float(f.get("fb_frag") or 0.0),
            "p_focused": float(f.get("p_focused") or 0.0),
            "admitted_log": bool(f.get("admitted_log")),
            "suppressed": suppressed,
            "invalidated": suppressed,
            "closed_in_core": closed_in_core,
            "w_at_inv": w_at_inv,
            "f_at_inv": f_at_inv,
            "d_before_inv": d_before_inv,
            "d_inv": d_inv,
            "log_tokens": int(f.get("log_tokens") or 0),
            "log_stats": _char_stats(str(f.get("log_text") or "").strip()),
            "status_banner_stats": _char_stats(str(f.get("status_banner") or "").strip()),
            "inline_replacements": rep_snaps,
            "has_work": bool(f.get("has_work")),
            "p_work": float(f.get("p_work") or 0.0),
            "p_work_focused": float(f.get("p_work_focused") or 0.0),
            "admitted_work": bool(f.get("admitted_work")),
            "work_desc_tokens": int(f.get("work_desc_tokens") or 0),
            "work_desc_stats": _char_stats(str(f.get("work_desc_text") or "").strip()),
            "work_full_tokens": int(f.get("work_full_tokens") or 0),
            "work_full_stats": _char_stats(raw_wfull),
            "work_expand_extra_tokens": int(f.get("work_expand_extra_tokens") or 0),
        })

    msg_snaps: list[dict[str, Any]] = []
    for raw_m in bundle.get("messages") or ():
        if not isinstance(raw_m, Mapping):
            continue
        cid = str(raw_m.get("chat_id") or "")
        tn = int(raw_m.get("turn") or 0)
        side = str(raw_m.get("side") or "u")
        mid = str(raw_m.get("msg_id") or "")
        pq = raw_m.get("parent_frag_qual_id")
        pq_str = str(pq).strip() if isinstance(pq, str) and pq.strip() else None
        tags_list = [str(t) for t in (raw_m.get("tags") or ())]
        has_carry = "carry" in tags_list
        w_val = int(raw_m.get("w") or 0)
        d_val = int(raw_m.get("d") or 0)
        p_base_m = float(raw_m.get("p_base") or 0.0)
        closed_m = frag_closed_by_qual.get(pq_str, False) if pq_str else False
        w_msg = _lookup_raw_message_w_msg(root, project, cid, tn, side, mid)

        pa_snaps: list[dict[str, Any]] = []
        for pa in raw_m.get("paired_arrows") or ():
            if not isinstance(pa, Mapping):
                continue
            pk = str(pa.get("kind") or "")
            if pk == "note":
                pa_snaps.append({
                    "kind": "note",
                    "target_addr_key": str(pa.get("target_addr_key") or ""),
                    "tokens": int(pa.get("tokens") or 0),
                    "text_stats": _char_stats(str(pa.get("text") or "")),
                })
            elif pk == "live":
                pa_snaps.append({
                    "kind": "live",
                    "target_addr_key": str(pa.get("target_addr_key") or ""),
                    "context_tokens": int(pa.get("context_tokens") or 0),
                    "context_text_stats": _char_stats(str(pa.get("context_text") or "")),
                })

        sn_snaps: list[dict[str, Any]] = []
        for sn in raw_m.get("soft_neighbors") or ():
            if not isinstance(sn, Mapping):
                continue
            sn_snaps.append({
                "target_addr_key": str(sn.get("target_addr_key") or ""),
                "tokens": int(sn.get("tokens") or 0),
                "text_stats": _char_stats(str(sn.get("text") or "")),
            })

        raw_ct = raw_m.get("chrono_tuple")
        ct_list = list(raw_ct) if isinstance(raw_ct, (list, tuple)) else [0, cid, tn, 0, mid]

        msg_snaps.append({
            "addr_key": str(raw_m.get("addr_key") or ""),
            "chat_id": cid,
            "turn": tn,
            "side": side,
            "msg_id": mid,
            "expand_addr": str(raw_m.get("expand_addr") or ""),
            "parent_frag_qual_id": pq_str,
            "topic_id": str(raw_m.get("topic_id") or ""),
            "chrono_tuple": ct_list,
            "w_msg": w_msg,
            "imp": frag_imp_by_qual.get(pq_str, 0) if pq_str else 0,
            "tag_count": int(raw_m.get("tag_count") or len(tags_list)),
            "tags": tags_list,
            "has_carry": has_carry,
            "w": w_val,
            "d": d_val,
            "closed_in_core": closed_m,
            "p_base": p_base_m,
            "boost_focus": float(raw_m.get("boost_focus") or 0.0),
            "p_focused": float(raw_m.get("p_focused") or 0.0),
            "admitted_hl": bool(raw_m.get("admitted_hl")),
            "hl_kind": str(raw_m.get("hl_kind") or "highlights"),
            "hl_tokens": int(raw_m.get("hl_tokens") or 0),
            "hl_stats": _char_stats(str(raw_m.get("hl_text") or "").strip()),
            "is_auto_full": bool(raw_m.get("is_auto_full")),
            "admitted_full": bool(raw_m.get("admitted_full")),
            "full_tokens": int(raw_m.get("full_tokens") or 0),
            "full_stats": _char_stats(str(raw_m.get("full_text") or "").strip()),
            "paired_arrows": pa_snaps,
            "soft_neighbors": sn_snaps,
        })

    budget_val = int(bundle.get("budget") or memory_pack_engine.MIN_BUDGET_TOKENS)
    header_tok = int(bundle.get("header_tokens") or 0)
    overhead_tok = int(bundle.get("overhead_reserve") or 0)
    tail_tok = int(bundle.get("tail_tokens") or 0)
    bare_cap = int(bundle.get("bare_log_cap") or int(budget_val * memory_pack_engine.BARE_LOG_CAP_RATIO))
    rem_val = max(0, budget_val - header_tok - overhead_tok - tail_tok)

    sel_frags = dict(packed.get("selected_fragments") or {})
    sel_msgs = dict(packed.get("selected_messages") or {})
    foot_offers = list(packed.get("footer_offers") or ())
    used_tok = int(packed.get("tokens_est") or 0)

    target_clean = {
        "kind": target_kind,
        "id": target_id,
        "topic": str(target_obj.get("topic") or ""),
    }

    eff_params = (
        dict(effective_params)
        if isinstance(effective_params, Mapping)
        else {
            "budget": budget_val,
            "focus": dict(focus) if isinstance(focus, Mapping) else None,
            "explore": float(bundle.get("explore") or 0.0),
            "half_life_scale": 1.0,
            "gamma": memory_pack_engine.RANK_COST_EXPONENT,
            "d_log": memory_pack_engine.DELTA_LEVEL_LOG,
        }
    )

    return {
        "schema": "sp.memory_replay.v1",
        "algo_version": ALGO_VERSION,
        "estimator_version": ESTIMATOR_VERSION,
        "read_id": str(read_id),
        "project": str(project),
        "caller_chat": str(caller_chat),
        "seed": str(caller_chat),
        "ts": ts,
        "ts_epoch": ts_epoch,
        "target": target_clean,
        "access_epoch": int(bundle.get("access_epoch") or 0),
        "allowed_cutoffs": dict(bundle.get("allowed_cutoffs") or {}),
        "budget": budget_val,
        "explore": float(bundle.get("explore") or 0.0),
        "entry_mode": str(bundle.get("entry_mode") or "fresh"),
        "focus": dict(focus) if isinstance(focus, Mapping) else None,
        "explicit_fields": list(explicit_fields),
        "effective_params": eff_params,
        "exp_id": exp_id,
        "exp_arm": exp_arm,
        "header_cap": int(bundle.get("header_cap") or 0),
        "overhead_reserve": overhead_tok,
        "tail_cap": int(bundle.get("tail_cap") or 0),
        "bare_log_cap": bare_cap,
        "header_tokens": header_tok,
        "header_stats": header_stats,
        "tail_tokens": tail_tok,
        "tail_items": tail_snaps,
        "rem": rem_val,
        "fragments": frag_snaps,
        "messages": msg_snaps,
        "expected": {
            "tokens_est": used_tok,
            "collapsed_count": int(packed.get("collapsed_count") or 0),
            "selected_fragments": sel_frags,
            "selected_messages": sel_msgs,
            "footer_offers": [
                {
                    "chat_id": str(o.get("chat_id") or ""),
                    "addr": str(o.get("addr") or ""),
                    "level": str(o.get("level") or ""),
                    "extra_tokens": int(o.get("extra_tokens") or 0),
                }
                for o in foot_offers
                if isinstance(o, Mapping)
            ],
            "checksum": _selection_checksum(sel_frags, sel_msgs, foot_offers, used_tok),
        },
    }


def _scaled_decay_score(w: int, d: int, *, closed_in_core: bool, half_life_scale: float, shelf: int | None = None) -> float:
    clamped = max(memory_scoring.MIN_WEIGHT_VALUE, min(memory_scoring.MAX_WEIGHT_VALUE, int(w)))
    if clamped <= 0:
        return 0.0
    f_val = int(shelf) if shelf is not None else memory_scoring.shelf_for_weight(clamped, closed_in_core=closed_in_core)
    h_val = float(memory_scoring.HALF_LIFE_BY_WEIGHT[clamped]) * max(1e-6, float(half_life_scale))
    return f_val + (clamped - f_val) / (1.0 + max(0, int(d)) / h_val)


def replay_memory_read(
    data_root: str | Path,
    *,
    project: str,
    read_id: str,
    override_params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically replay ``read_id`` from its textless ``.json.gz`` snapshot (§7.1, fork #5A).

    Never reads ``chat.md``, ``fragments.json``, ``lineage.json``, ``tasks.csv``, or ``cores.csv``,
    so subsequent task closures, ``PATCH`` mutations, or lineage edits cannot alter the replay.
    """
    snap_path = replay_snapshot_path(data_root, project, read_id)
    if not snap_path.is_file():
        return {
            "status": "replay_unavailable",
            "read_id": str(read_id),
        }

    try:
        with gzip.open(snap_path, "rt", encoding="utf-8") as gz_fh:
            snap = json.load(gz_fh)
    except (OSError, ValueError, EOFError) as exc:
        return {
            "status": "replay_unavailable",
            "read_id": str(read_id),
            "error": str(exc),
        }
    if not isinstance(snap, Mapping):
        return {
            "status": "replay_unavailable",
            "read_id": str(read_id),
            "error": "snapshot root is not a JSON object",
        }
    try:
        return _replay_loaded_snapshot(snap, project=project, read_id=read_id, override_params=override_params)
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        return {
            "status": "replay_unavailable",
            "read_id": str(read_id),
            "error": str(exc),
        }


def _replay_loaded_snapshot(
    snap: Mapping[str, Any],
    *,
    project: str,
    read_id: str,
    override_params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:

    overrides = dict(override_params or {})
    is_baseline = not bool(overrides)

    budget = int(overrides.get("budget", snap.get("budget") or memory_pack_engine.MIN_BUDGET_TOKENS))
    explore = float(overrides.get("explore", snap.get("explore") or 0.0))
    eff_snap = snap.get("effective_params") if isinstance(snap.get("effective_params"), Mapping) else {}
    hl_scale = float(overrides.get("half_life_scale", eff_snap.get("half_life_scale", 1.0)))
    gamma = float(overrides.get("gamma", eff_snap.get("gamma", memory_pack_engine.RANK_COST_EXPONENT)))
    d_log = float(overrides.get("d_log", eff_snap.get("d_log", memory_pack_engine.DELTA_LEVEL_LOG)))

    orig_focus = snap.get("focus") if isinstance(snap.get("focus"), Mapping) else None
    has_focus_override = ("focus_boost" in overrides) or ("focus_count" in overrides) or ("focus" in overrides)
    has_decay_override = ("half_life_scale" in overrides) or has_focus_override or ("d_log" in overrides)

    if is_baseline:
        header_cap = int(snap.get("header_cap") or 0)
        overhead_reserve = int(snap.get("overhead_reserve") or 0)
        tail_cap = int(snap.get("tail_cap") or 0)
        bare_log_cap = int(snap.get("bare_log_cap") or 0)
    else:
        header_cap = min(
            memory_pack_candidates.MAX_HEADER_CAP_TOKENS,
            int(budget * memory_pack_candidates.HEADER_BUDGET_RATIO),
        )
        overhead_reserve = min(
            memory_pack_candidates.MAX_OVERHEAD_RESERVE_TOKENS,
            int(budget * memory_pack_candidates.OVERHEAD_BUDGET_RATIO),
        )
        tail_cap = int(budget * memory_pack_candidates.TAIL_BUDGET_RATIO)
        bare_log_cap = int(budget * memory_pack_candidates.BARE_LOG_BUDGET_RATIO)

    # Reconstruct textless tail items (trimming if an overridden smaller budget reduced tail_cap).
    raw_tail_seq = snap.get("tail_items")
    if raw_tail_seq is not None and (not isinstance(raw_tail_seq, Sequence) or isinstance(raw_tail_seq, (str, bytes))):
        raise TypeError("tail_items must be a list")
    tail_items: list[dict[str, Any]] = []
    tail_tokens = 0
    for ts_item in raw_tail_seq or ():
        if not isinstance(ts_item, Mapping):
            continue
        tok = int(ts_item.get("tokens") or 0)
        if not is_baseline and tail_items and (tail_tokens + tok > tail_cap):
            break
        rendered_st = ts_item.get("rendered_stats")
        has_rendered_st = isinstance(rendered_st, Mapping)
        tail_items.append({
            "chat_id": str(ts_item.get("chat_id") or ""),
            "turn": int(ts_item.get("turn") or 0),
            "turn_ts_ns": int(ts_item.get("turn_ts_ns") or 0),
            "text": _stub_from_stats(rendered_st if has_rendered_st else ts_item.get("text_stats")),
            "tokens": tok,
            "truncated": False if has_rendered_st else bool(ts_item.get("truncated")),
            "unconfirmed_target_tail": False if has_rendered_st else bool(ts_item.get("unconfirmed_target_tail")),
            "expand_call": str(ts_item.get("expand_call") or ""),
        })
        tail_tokens += tok
    if is_baseline:
        tail_tokens = int(snap.get("tail_tokens") or tail_tokens)

    # Reconstruct message boosts under optional focus overrides.
    raw_msgs_seq = snap.get("messages")
    if raw_msgs_seq is not None and (not isinstance(raw_msgs_seq, Sequence) or isinstance(raw_msgs_seq, (str, bytes))):
        raise TypeError("messages must be a list")
    raw_msg_snaps = [dict(m) for m in (raw_msgs_seq or ()) if isinstance(m, Mapping)]
    raw_msg_snaps.sort(key=lambda m: tuple(_safe_seq(m.get("chrono_tuple"))))

    new_boost_by_addr: dict[str, float] = {}
    focus_scale_ratio: float | None = None
    eff_focus = dict(overrides["focus"]) if isinstance(overrides.get("focus"), Mapping) else (dict(orig_focus) if orig_focus else None)
    if eff_focus is None and ("focus_count" in overrides):
        eff_focus = {
            "mode": "last",
            "count": int(overrides["focus_count"]),
            "boost": float(overrides.get("focus_boost", memory_pack_candidates.DEFAULT_FOCUS_BOOST)),
        }
    elif eff_focus is not None:
        if "focus_count" in overrides and eff_focus.get("mode") == "last":
            eff_focus["count"] = int(overrides["focus_count"])
        if "focus_boost" in overrides:
            eff_focus["boost"] = float(overrides["focus_boost"])

    if has_focus_override:
        if eff_focus is None:
            for ms in raw_msg_snaps:
                new_boost_by_addr[str(ms.get("addr_key") or "")] = 0.0
            focus_scale_ratio = 0.0
        elif eff_focus.get("mode") == "last":
            r_cnt = max(1, int(eff_focus.get("count") or 1))
            b_val = max(0.0, float(eff_focus.get("boost") or 0.0))
            for k_idx, ms in enumerate(reversed(raw_msg_snaps)):
                ak = str(ms.get("addr_key") or "")
                new_boost_by_addr[ak] = (b_val * (1.0 - k_idx / r_cnt)) if k_idx < r_cnt else 0.0
        else:
            orig_b = float((orig_focus or {}).get("boost") or memory_pack_candidates.DEFAULT_FOCUS_BOOST)
            new_b = max(0.0, float(eff_focus.get("boost") or 0.0))
            focus_scale_ratio = (new_b / orig_b) if orig_b > 0 else 0.0
            for ms in raw_msg_snaps:
                ak = str(ms.get("addr_key") or "")
                new_boost_by_addr[ak] = float(ms.get("boost_focus") or 0.0) * focus_scale_ratio

    # Reconstruct message dicts with synthetic textless stubs.
    rebuilt_msgs: list[dict[str, Any]] = []
    msg_boosts_by_frag: dict[str, list[float]] = {}
    for ms in raw_msg_snaps:
        ak = str(ms.get("addr_key") or "")
        w_val = int(ms.get("w") or 0)
        d_val = int(ms.get("d") or 0)
        closed_m = bool(ms.get("closed_in_core"))
        hl_tok = int(ms.get("hl_tokens") or 0)
        full_tok = int(ms.get("full_tokens") or 0)

        if has_decay_override:
            p_base_m = _scaled_decay_score(w_val, d_val, closed_in_core=closed_m, half_life_scale=hl_scale)
            b_foc_m = new_boost_by_addr[ak] if has_focus_override else float(ms.get("boost_focus") or 0.0)
            p_foc_m = p_base_m + b_foc_m
            adm_hl = memory_scoring.is_admitted(w_val, p_base_m, b_foc_m)
            adm_full = (w_val >= memory_pack_candidates.MIN_FULL_ADMISSION_WEIGHT) and adm_hl and (full_tok > hl_tok)
        else:
            p_base_m = float(ms.get("p_base") or 0.0)
            b_foc_m = float(ms.get("boost_focus") or 0.0)
            p_foc_m = float(ms.get("p_focused") or 0.0)
            adm_hl = bool(ms.get("admitted_hl"))
            adm_full = bool(ms.get("admitted_full"))

        pq = ms.get("parent_frag_qual_id")
        if isinstance(pq, str) and pq:
            msg_boosts_by_frag.setdefault(pq, []).append(b_foc_m)

        pa_list: list[dict[str, Any]] = []
        for pa in _safe_seq(ms.get("paired_arrows")):
            if not isinstance(pa, Mapping):
                continue
            if pa.get("kind") == "note":
                pa_list.append({
                    "kind": "note",
                    "target_addr_key": str(pa.get("target_addr_key") or ""),
                    "tokens": int(pa.get("tokens") or 0),
                    "text": _stub_from_stats(pa.get("text_stats")),
                })
            elif pa.get("kind") == "live":
                pa_list.append({
                    "kind": "live",
                    "target_addr_key": str(pa.get("target_addr_key") or ""),
                    "context_tokens": int(pa.get("context_tokens") or 0),
                    "context_text": _stub_from_stats(pa.get("context_text_stats")),
                })

        sn_list: list[dict[str, Any]] = []
        for sn in _safe_seq(ms.get("soft_neighbors")):
            if not isinstance(sn, Mapping):
                continue
            sn_list.append({
                "target_addr_key": str(sn.get("target_addr_key") or ""),
                "tokens": int(sn.get("tokens") or 0),
                "text": _stub_from_stats(sn.get("text_stats")),
            })

        rebuilt_msgs.append({
            "addr_key": ak,
            "chat_id": str(ms.get("chat_id") or ""),
            "turn": int(ms.get("turn") or 0),
            "side": str(ms.get("side") or "u"),
            "msg_id": str(ms.get("msg_id") or ""),
            "expand_addr": str(ms.get("expand_addr") or ""),
            "parent_frag_qual_id": pq if isinstance(pq, str) and pq else None,
            "topic_id": str(ms.get("topic_id") or ""),
            "chrono_tuple": tuple(_safe_seq(ms.get("chrono_tuple"))),
            "w": w_val,
            "tag_count": int(ms.get("tag_count") or 0),
            "tags": [str(t) for t in _safe_seq(ms.get("tags"))],
            "d": d_val,
            "p_base": p_base_m,
            "boost_focus": b_foc_m,
            "p_focused": p_foc_m,
            "admitted_hl": adm_hl,
            "hl_kind": str(ms.get("hl_kind") or "highlights"),
            "hl_text": _stub_from_stats(ms.get("hl_stats")),
            "hl_tokens": hl_tok,
            "is_auto_full": bool(ms.get("is_auto_full")),
            "admitted_full": adm_full,
            "full_text": _stub_from_stats(ms.get("full_stats")),
            "full_tokens": full_tok,
            "paired_arrows": pa_list,
            "soft_neighbors": sn_list,
        })

    # Reconstruct fragment dicts with synthetic textless stubs.
    raw_frags_seq = snap.get("fragments")
    if raw_frags_seq is not None and (not isinstance(raw_frags_seq, Sequence) or isinstance(raw_frags_seq, (str, bytes))):
        raise TypeError("fragments must be a list")
    d_log_shift = d_log - memory_pack_engine.DELTA_LEVEL_LOG
    rebuilt_frags: list[dict[str, Any]] = []
    for fs in raw_frags_seq or ():
        if not isinstance(fs, Mapping):
            continue
        qid = str(fs.get("qual_id") or "")
        w_frag = int(fs.get("w_frag") or 0)
        d_val = int(fs.get("d") or 0)
        suppressed = bool(fs.get("suppressed"))
        closed_f = bool(fs.get("closed_in_core"))
        has_work = bool(fs.get("has_work"))

        if has_focus_override:
            if qid in msg_boosts_by_frag:
                fb_frag = max(msg_boosts_by_frag[qid], default=0.0)
            elif focus_scale_ratio is not None:
                fb_frag = float(fs.get("fb_frag") or 0.0) * focus_scale_ratio
            elif eff_focus is not None and eff_focus.get("mode") == "last":
                orig_fb = float(fs.get("fb_frag") or 0.0)
                orig_b = float((orig_focus or {}).get("boost") or memory_pack_candidates.DEFAULT_FOCUS_BOOST)
                new_b = max(0.0, float(eff_focus.get("boost") or 0.0))
                fb_frag = (orig_fb * (new_b / orig_b)) if (orig_fb > 0 and orig_b > 0) else 0.0
            else:
                fb_frag = 0.0
        else:
            fb_frag = float(fs.get("fb_frag") or 0.0)

        if has_decay_override:
            if suppressed:
                p_base, p_foc, adm_log = _compute_suppressed_decay_scores(
                    w_at_inv=int(fs.get("w_at_inv") or 0),
                    f_at_inv=int(fs.get("f_at_inv") or 0),
                    d_before_inv=int(fs.get("d_before_inv") or 0),
                    d_inv=int(fs.get("d_inv") or 0),
                    fb_frag=fb_frag,
                    closed_f=closed_f,
                    hl_scale=hl_scale,
                )
                p_work = 0.0
                p_work_foc = 0.0
                adm_work = False
            else:
                if w_frag <= 0:
                    p_base = 0.0
                    p_foc = 0.0
                    adm_log = False
                else:
                    p_base = _scaled_decay_score(w_frag, d_val, closed_in_core=closed_f, half_life_scale=hl_scale)
                    p_foc = p_base + fb_frag
                    adm_log = memory_scoring.is_admitted(w_frag, p_base, fb_frag)
                if has_work and w_frag > 0:
                    w_wk = memory_scoring.work_weight(w_frag)
                    p_work = _scaled_decay_score(w_wk, d_val, closed_in_core=closed_f, half_life_scale=hl_scale)
                    p_work_foc = p_work + fb_frag
                    adm_work = memory_scoring.is_admitted(w_wk, p_work, fb_frag)
                else:
                    p_work = 0.0
                    p_work_foc = 0.0
                    adm_work = False
            if adm_log and d_log_shift != 0.0:
                p_foc = p_foc + d_log_shift
        else:
            p_base = float(fs.get("p_base") or 0.0)
            p_foc = float(fs.get("p_focused") or 0.0)
            adm_log = bool(fs.get("admitted_log"))
            p_work = float(fs.get("p_work") or 0.0)
            p_work_foc = float(fs.get("p_work_focused") or 0.0)
            adm_work = bool(fs.get("admitted_work"))

        reps_out: list[dict[str, Any]] = []
        for rep in _safe_seq(fs.get("inline_replacements")):
            if not isinstance(rep, Mapping):
                continue
            s_indent = max(0, _safe_int(rep.get("short_indent"), 0))
            s_stub = _stub_from_stats(rep.get("short_ptr_stats"))
            reps_out.append({
                "active_head": str(rep.get("active_head") or ""),
                "chain": [str(c) for c in _safe_seq(rep.get("chain"))],
                "log": _stub_from_stats(rep.get("log_stats")),
                "inline_tokens": int(rep.get("inline_tokens") or 0),
                "short_ptr": ((" " * s_indent) + s_stub) if s_stub else "",
                "short_tokens": int(rep.get("short_tokens") or 0),
                "inline_block": _stub_from_stats(rep.get("inline_block_stats")),
            })

        rebuilt_frags.append({
            "qual_id": qid,
            "chat_id": str(fs.get("chat_id") or ""),
            "frag_id": str(fs.get("frag_id") or ""),
            "topic_id": str(fs.get("topic_id") or ""),
            "turns": [int(t) for t in _safe_seq(fs.get("turns"))],
            "chrono_idx": int(fs.get("chrono_idx") or 0),
            "accepted_at_ns": int(fs.get("accepted_at_ns") or 0),
            "w_frag": w_frag,
            "d": d_val,
            "p_base": p_base,
            "fb_frag": fb_frag,
            "p_focused": p_foc,
            "admitted_log": adm_log,
            "suppressed": suppressed,
            "log_text": _stub_from_stats(fs.get("log_stats")),
            "log_tokens": int(fs.get("log_tokens") or 0),
            "status_banner": _stub_from_stats(fs.get("status_banner_stats")),
            "inline_replacements": reps_out,
            "has_work": has_work,
            "p_work": p_work,
            "p_work_focused": p_work_foc,
            "admitted_work": adm_work,
            "work_desc_text": _stub_from_stats(fs.get("work_desc_stats")),
            "work_desc_tokens": int(fs.get("work_desc_tokens") or 0),
            "work_full_text": _stub_from_stats(fs.get("work_full_stats")),
            "work_full_tokens": int(fs.get("work_full_tokens") or 0),
            "work_expand_extra_tokens": int(fs.get("work_expand_extra_tokens") or 0),
        })

    synthetic_bundle: dict[str, Any] = {
        "caller_chat": str(snap.get("caller_chat") or ""),
        "project": str(snap.get("project") or project),
        "target": dict(snap.get("target") or {}),
        "budget": budget,
        "explore": explore,
        "entry_mode": str(snap.get("entry_mode") or "fresh"),
        "exp_badge": "",  # already folded into header_stats at snapshot time
        "access_epoch": int(snap.get("access_epoch") or 0),
        "allowed_cutoffs": dict(snap.get("allowed_cutoffs") or {}),
        "header_cap": header_cap,
        "overhead_reserve": overhead_reserve,
        "tail_cap": tail_cap,
        "bare_log_cap": bare_log_cap,
        "header_text": _stub_from_stats(snap.get("header_stats")),
        "header_tokens": int(snap.get("header_tokens") or 0),
        "tail_items": tail_items,
        "tail_tokens": tail_tokens,
        "fragments": rebuilt_frags,
        "messages": rebuilt_msgs,
    }

    packed_res = memory_pack_engine.pack_and_render_bundle(
        synthetic_bundle, estimate_tokens_fn=chatmemory.estimate_tokens, gamma=gamma,
    )

    replayed_checksum = _selection_checksum(
        packed_res["selected_fragments"],
        packed_res["selected_messages"],
        packed_res["footer_offers"],
        int(packed_res["tokens_est"]),
    )
    expected = snap.get("expected") if isinstance(snap.get("expected"), Mapping) else {}
    expected_checksum = str(expected.get("checksum") or "")

    return {
        "status": "ok",
        "read_id": str(read_id),
        "is_baseline": is_baseline,
        "exact_match": (replayed_checksum == expected_checksum) if is_baseline and expected_checksum else None,
        "checksum": replayed_checksum,
        "expected_checksum": expected_checksum,
        "tokens_est": int(packed_res["tokens_est"]),
        "selected_fragments": packed_res["selected_fragments"],
        "selected_messages": packed_res["selected_messages"],
        "collapsed_count": int(packed_res["collapsed_count"]),
        "footer_offers": packed_res["footer_offers"],
        "bare_log_tokens": int(packed_res["bare_log_tokens"]),
    }


# ---------------------------------------------------------------------------
# §7.1: Event folding (delivered vs delivery_unknown) & event writers
# ---------------------------------------------------------------------------


def fold_project_reads(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Resolve effective delivery statuses, deduplicating retries by ``delivery_key`` (§7.1).

    - ``mcp_memory_context`` reads are ``delivered`` immediately.
    - ``hook_compact`` / ``hook_handover`` reads start ``assembled`` and become ``delivered``
      ONLY when an ``ack`` event matches the exact ``(caller_chat, delivery_key, read_id)`` tuple.
    - Any unacked hook attempt (including an earlier timed-out attempt whose ``delivery_key``
      was later delivered under a newer ``read_id``) resolves to ``delivery_unknown`` and is
      excluded from Replay, Recall, and experiment metrics.
    """
    acked_pairs: set[tuple[str, str, str]] = set()
    for ev in events:
        if ev.get("kind") == "ack":
            c_chat = str(ev.get("caller_chat") or "").strip()
            dk = _normalize_delivery_key(ev.get("delivery_key")) or ""
            rid = str(ev.get("read_id") or "").strip()
            if c_chat and dk and rid:
                acked_pairs.add((c_chat, dk, rid))

    reads_by_id: dict[str, dict[str, Any]] = {}
    delivered_reads: list[dict[str, Any]] = []
    logical_by_delivery_key: dict[tuple[str, str], dict[str, Any]] = {}

    for ev in events:
        if ev.get("kind") != "read":
            continue
        rid = str(ev.get("read_id") or "").strip()
        if not rid:
            continue
        c_chat = str(ev.get("caller_chat") or "").strip()
        dk = _normalize_delivery_key(ev.get("delivery_key"))
        src = str(ev.get("source_tool") or "mcp_memory_context").strip()

        rec = dict(ev)
        if src == "mcp_memory_context" or rec.get("delivery_status") == "delivered":
            eff_status = "delivered"
        elif dk and (c_chat, dk, rid) in acked_pairs:
            eff_status = "delivered"
        else:
            eff_status = "delivery_unknown"

        rec["effective_delivery_status"] = eff_status
        reads_by_id[rid] = rec
        if eff_status == "delivered":
            delivered_reads.append(rec)
            if dk:
                logical_by_delivery_key[(c_chat, dk)] = rec

    # Deduplicated logical deliveries: 1 per (caller_chat, delivery_key), plus reads without delivery_key.
    deduped_logical: list[dict[str, Any]] = []
    seen_dks: set[tuple[str, str]] = set()
    for r in delivered_reads:
        c_chat = str(r.get("caller_chat") or "").strip()
        dk = _normalize_delivery_key(r.get("delivery_key"))
        if dk:
            pair = (c_chat, dk)
            if pair in seen_dks:
                continue
            seen_dks.add(pair)
            deduped_logical.append(logical_by_delivery_key[pair])
        else:
            deduped_logical.append(r)

    return {
        "reads_by_id": reads_by_id,
        "delivered_reads": delivered_reads,
        "logical_delivered_reads": deduped_logical,
        "acked_pairs": acked_pairs,
    }


MAX_CACHED_PROJECTS = 16


class _DeliveryIndex:
    """Derived in memory under telemetry.lock. Catch up only appended bytes, including other processes."""

    def __init__(self) -> None:
        self.offset = 0
        self.identity: tuple[int, int] | None = None
        self.mtime = 0
        self.reads: dict[str, tuple[str, str | None, int, int]] = {}
        self.acked: set[str] = set()
        self.latest: dict[tuple[str, int], tuple[int, str]] = {}
        self.expanded: dict[str, set[str]] = {}

    def add(self, event: dict[str, Any], position: int) -> None:
        rid = str(event.get("read_id") or "")
        if not rid:
            return
        caller = str(event.get("caller_chat") or "")
        kind = event.get("kind")
        dk = _normalize_delivery_key(event.get("delivery_key"))
        if kind == "read":
            turn = _safe_int(event.get("turn"), _safe_int(event.get("after_turn")))
            self.reads[rid] = (caller, dk, turn, position)
            if event.get("source_tool", "mcp_memory_context") != "mcp_memory_context" and event.get("delivery_status") != "delivered":
                return
        elif kind == "ack":
            read = self.reads.get(rid)
            if not read or read[:2] != (caller, dk):
                return
            self.acked.add(rid)
            turn, position = read[2:]
        else:
            if kind == "expand" and event.get("success", True):
                self.expanded.setdefault(rid, set()).update(str(a) for a in _safe_seq(event.get("expanded_unique_addrs")))
            return
        key = (caller, turn)
        self.latest[key] = max(self.latest.get(key, (-1, "")), (position, rid))

    def link(self, caller: str, turn: int, explicit: str = "") -> tuple[str | None, int | None]:
        if explicit:
            rec = self.reads.get(explicit)
            return (explicit, max(0, turn - rec[2])) if rec and rec[0] == caller else (None, None)
        pos, rid = max(
            self.latest.get((caller, turn - delta), (-1, ""))
            for delta in range(OBSERVATION_WINDOW_MAX_OFFSET_STEPS + 1)
        )
        return (rid, turn - self.reads[rid][2]) if pos >= 0 else (None, None)


@lru_cache(maxsize=MAX_CACHED_PROJECTS)
def _delivery_index(path: Path) -> _DeliveryIndex:
    return _DeliveryIndex()


def _sync_index(path: Path) -> _DeliveryIndex:
    index = _delivery_index(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        index.__init__()
        return index
    identity = st.st_dev, st.st_ino
    if index.identity != identity or st.st_size < index.offset or (
        st.st_size == index.offset and st.st_mtime_ns != index.mtime
    ):
        index.__init__()
    index.identity, index.mtime = identity, st.st_mtime_ns
    if st.st_size > index.offset:
        with path.open("rb") as fh:
            fh.seek(index.offset)
            for line in fh:
                index.offset += len(line)
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict):
                    index.add(event, index.offset)
    return index


@contextmanager
def _project_lock(folder: Path) -> Iterator[bool]:
    """Never recreate a project removed while waiting for the file lock."""
    if folder.is_symlink() or folder.parent.is_symlink() or not folder.parent.is_dir():
        yield False
        return
    try:
        folder.mkdir(exist_ok=True)
        original = folder.stat()
    except FileNotFoundError:
        yield False
        return
    with hookshared.locked(folder / TELEMETRY_LOCK_STEM, timeout_s=TELEMETRY_LOCK_TIMEOUT_S) as held:
        yield bool(held and not folder.is_symlink() and folder.is_dir() and os.path.samestat(original, folder.stat()))


_MAINTENANCE_LOCK = threading.Lock()
MAINTENANCE_RETRY_S = 60
_retry_after: dict[Path, float] = {}
_last_sweep: dict[Path, tuple[float, int, int]] = {}


def _delay_maintenance(folder: Path, error: Exception) -> None:
    with _MAINTENANCE_LOCK:
        _retry_after[folder] = time.monotonic() + MAINTENANCE_RETRY_S
    log.warning("telemetry maintenance deferred for %s: %s", folder.name, error)


def _maintenance_ready(folder: Path) -> bool:
    with _MAINTENANCE_LOCK:
        if time.monotonic() < _retry_after.get(folder, 0):
            return False
        _retry_after.pop(folder, None)
        return True


@contextmanager
def _writer(
    root: Path, proj: str, cfg: Mapping[str, Any], settings_doc: Mapping[str, Any] | None, now: float,
) -> Iterator[bool]:
    folder = project_memory_dir(root, proj)
    limits = (cfg["reads_retention_days"], cfg["replay_retention_days"])
    tick = time.monotonic()
    with _MAINTENANCE_LOCK:
        previous = _last_sweep.get(folder)
        due = not previous or previous[1:] != limits or tick - previous[0] >= SECONDS_PER_DAY_S
        if due and not folder.exists():
            # A new log has no history to expire.
            _last_sweep[folder] = (tick, *limits)
            due = False
    # The sweep owns telemetry.lock itself, so run it outside the append's lock.
    if due and folder.is_dir() and not folder.is_symlink() and _maintenance_ready(folder):
        try:
            prune_telemetry_retention(root, proj, settings_doc=settings_doc, now_ts=now)
        except OSError as exc:
            _delay_maintenance(folder, exc)
    with _project_lock(folder) as held:
        yield held


def record_memory_read(
    data_root: str | Path,
    *,
    project: str,
    caller_chat: str,
    read_id: str,
    target: Mapping[str, Any],
    budget: int,
    focus: Mapping[str, Any] | None = None,
    explore: float = 0.0,
    entry_mode: str = "unknown",
    source_tool: str = "mcp_memory_context",
    delivery_key: str | Sequence[str] | None = None,
    session_id: str = "",
    turn: int | None = None,
    after_turn: int | None = None,
    explicit_fields: Sequence[str] = (),
    exp_id: str | None = None,
    exp_arm: str | None = None,
    exp_frozen: bool = False,
    effective_params: Mapping[str, Any] | None = None,
    default_params: Mapping[str, Any] | None = None,
    bundle: Mapping[str, Any] | None = None,
    packed: Mapping[str, Any] | None = None,
    settings_doc: Mapping[str, Any] | None = None,
    now_ts: float | None = None,
    snapshot: memory_index.MemorySnapshot | None = None,
) -> dict[str, Any]:
    """Record a ``kind='read'`` event and optional textless ``.json.gz`` snapshot (fault-tolerant)."""
    root = Path(data_root)
    proj = str(project or "").strip()
    caller = str(caller_chat or "").strip()
    if not proj or not _is_chat_memory_on(root, proj, caller, snapshot):
        return {"recorded": False, "reason": "memory_off"}

    raw_settings = _read_raw_settings_doc(root, settings_doc)
    tel_cfg = _extract_telemetry_config(raw_settings)
    if not tel_cfg["enabled"]:
        return {"recorded": False, "reason": "telemetry_disabled"}

    try:
        cur_ts, iso_ts = _now_iso(now_ts)
        runtime_meta = extract_chat_runtime_metadata(root, proj, caller)
        eff_turn = (
            int(turn)
            if turn is not None
            else (int(after_turn) if after_turn is not None else int(runtime_meta["latest_turn"]))
        )
        eff_session = str(session_id or runtime_meta["session_id"] or "")
        norm_dk = _normalize_delivery_key(delivery_key)
        src_clean = str(source_tool or "mcp_memory_context").strip()
        delivery_status = "delivered" if src_clean == "mcp_memory_context" else "assembled"

        sel_frags = dict((packed or {}).get("selected_fragments") or {})
        sel_msgs = dict((packed or {}).get("selected_messages") or {})
        foot_offers = list((packed or {}).get("footer_offers") or ())
        used_tokens = int((packed or {}).get("tokens_est") or 0)

        # Build compact summary of shown depths (distinguishing auto-full and untruncated tail turns for Recall).
        auto_full_addrs: list[str] = []
        frag_of_msg: dict[str, str] = {}
        if isinstance(bundle, Mapping):
            for m in bundle.get("messages") or ():
                if isinstance(m, Mapping):
                    ak = str(m.get("addr_key") or "")
                    if ak and m.get("is_auto_full") and sel_msgs.get(ak, 0) >= 1:
                        auto_full_addrs.append(ak)
                    pq = m.get("parent_frag_qual_id")
                    if ak and isinstance(pq, str) and pq:
                        frag_of_msg[ak] = pq

        tail_summary: list[dict[str, Any]] = []
        if isinstance(bundle, Mapping):
            for ti in bundle.get("tail_items") or ():
                if isinstance(ti, Mapping):
                    tail_summary.append({
                        "chat_id": str(ti.get("chat_id") or ""),
                        "turn": int(ti.get("turn") or 0),
                        "truncated": bool(ti.get("truncated")),
                    })

        menu_addrs = [
            f"{off.get('chat_id')}/{off.get('addr')}" if off.get("chat_id") else str(off.get("addr") or "")
            for off in foot_offers
            if isinstance(off, Mapping) and off.get("addr")
        ]

        write_snapshot = bool(tel_cfg["replay_snapshots"] and bundle is not None and packed is not None)
        replay_ref = f"{REPLAY_DIRNAME}/{read_id}.json.gz" if write_snapshot else None

        profile_defaults = chatmarkup_core.load_memory_settings(root)
        def_params = (
            dict(default_params)
            if isinstance(default_params, Mapping)
            else {
                "compact_budget": profile_defaults.get("memory.compact_budget", profile_defaults.get("compact_budget", 15_000)),
                "compact_focus_count": profile_defaults.get("memory.compact_focus_count", profile_defaults.get("compact_focus_count", 35)),
                "compact_focus_boost": profile_defaults.get("memory.compact_focus_boost", profile_defaults.get("compact_focus_boost", 1.5)),
            }
        )
        eff_params = (
            dict(effective_params)
            if isinstance(effective_params, Mapping)
            else {
                "budget": int(budget),
                "focus": dict(focus) if isinstance(focus, Mapping) else None,
                "explore": float(explore),
            }
        )

        event_id = f"mev_{secrets.token_hex(EVENT_ID_RANDOM_BYTES)}"
        event: dict[str, Any] = {
            "kind": "read",
            "event_id": event_id,
            "read_id": str(read_id),
            "delivery_key": norm_dk,
            "delivery_status": delivery_status,
            "ts": iso_ts,
            "ts_epoch": cur_ts,
            "project": proj,
            "caller_chat": caller,
            "session_id": eff_session,
            "turn": eff_turn,
            "after_turn": int(after_turn) if after_turn is not None else None,
            "source_tool": src_clean,
            "model_id": runtime_meta["model_id"],
            "cli": runtime_meta["cli"],
            "effort": runtime_meta["effort"],
            "role": runtime_meta["role"],
            "entry_mode": str(entry_mode or "unknown"),
            "target": _sanitize_target_ids(target),
            "budget": int(budget),
            "focus": dict(focus) if isinstance(focus, Mapping) else None,
            "explore": float(explore),
            "explicit_fields": list(explicit_fields),
            "exp_id": exp_id,
            "exp_arm": None if exp_frozen else exp_arm,
            "frozen": bool(exp_frozen),
            "effective_params": eff_params,
            "default_params": def_params,
            "algo_version": ALGO_VERSION,
            "estimator_version": ESTIMATOR_VERSION,
            "shown_levels_summary": {
                "selected_fragments": sel_frags,
                "selected_messages": sel_msgs,
                "auto_full_messages": auto_full_addrs,
                "msg_parent_frags": frag_of_msg,
                "tail_turns": tail_summary,
                "collapsed_count": int((packed or {}).get("collapsed_count") or 0),
            },
            "menu_addrs": menu_addrs,
            "used_tokens": used_tokens,
            "replay_ref": replay_ref,
            "observability": "full" if runtime_meta["latest_turn"] > 0 else "partial_no_stop",
        }

        snap_payload: dict[str, Any] | None = None
        if write_snapshot and bundle is not None and packed is not None:
            snap_payload = build_textless_replay_snapshot(
                root,
                snapshot=snapshot,
                read_id=str(read_id),
                project=proj,
                caller_chat=caller,
                bundle=bundle,
                packed=packed,
                focus=focus,
                explicit_fields=explicit_fields,
                effective_params=eff_params,
                exp_id=exp_id,
                exp_arm=None if exp_frozen else exp_arm,
                ts=iso_ts,
                ts_epoch=cur_ts,
            )

        proj_mem = project_memory_dir(root, proj)
        with _writer(root, proj, tel_cfg, settings_doc, cur_ts) as held:
            if not held:
                return {"recorded": False, "reason": "lock_busy"}
            if snap_payload is not None:
                snap_dest = replay_snapshot_path(root, proj, read_id)
                snap_dest.parent.mkdir(exist_ok=True)
                if not _safe_replay_folder(snap_dest.parent):
                    return {"recorded": False, "reason": "unsafe_replay_folder"}
                _atomic_write_gzip_json(snap_dest, snap_payload)
            log_dest = proj_mem / READS_LOG_FILENAME
            _append_jsonl_locked(log_dest, event)

        return {"recorded": True, "event_id": event_id, "read_id": str(read_id), "replay_ref": replay_ref}
    except Exception as exc:  # noqa: BLE001
        log.warning("record_memory_read failed (non-fatal): %s", exc)
        return {"recorded": False, "error": str(exc)}


def ack_memory_delivery(
    data_root: str | Path,
    *,
    project: str,
    caller_chat: str,
    delivery_key: str | Sequence[str],
    read_id: str,
    settings_doc: Mapping[str, Any] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Confirm hook delivery strictly for ``(caller_chat, delivery_key, read_id)`` (§6.5 & §7.1)."""
    root = Path(data_root)
    proj = str(project or "").strip()
    caller = str(caller_chat or "").strip()
    rid = str(read_id or "").strip()
    norm_dk = _normalize_delivery_key(delivery_key)
    if not proj or not caller or not rid or not norm_dk:
        return {"acked": False, "reason": "invalid_ack_params"}
    if not _is_chat_memory_on(root, proj, caller):
        return {"acked": False, "reason": "memory_off"}

    tel_cfg = _extract_telemetry_config(_read_raw_settings_doc(root, settings_doc))
    if not tel_cfg["enabled"]:
        return {"acked": False, "reason": "telemetry_disabled"}

    try:
        proj_mem = project_memory_dir(root, proj)
        if not (proj_mem / READS_LOG_FILENAME).is_file():
            return {"acked": False, "reason": "matching_read_not_found"}

        cur_ts, iso_ts = _now_iso(now_ts)
        with _writer(root, proj, tel_cfg, settings_doc, cur_ts) as held:
            if not held:
                return {"acked": False, "reason": "lock_busy"}
            index = _sync_index(proj_mem / READS_LOG_FILENAME)
            record = index.reads.get(rid)
            if not record or record[:2] != (caller, norm_dk):
                return {"acked": False, "reason": "matching_read_not_found"}
            already_acked = rid in index.acked
            if already_acked:
                return {"acked": True, "existing": True, "read_id": rid, "delivery_key": norm_dk}

            ack_ev = {
                "kind": "ack",
                "event_id": f"mev_{secrets.token_hex(EVENT_ID_RANDOM_BYTES)}",
                "ts": iso_ts,
                "ts_epoch": cur_ts,
                "project": proj,
                "caller_chat": caller,
                "delivery_key": norm_dk,
                "read_id": rid,
                "delivery_status": "delivered",
            }
            _append_jsonl_locked(proj_mem / READS_LOG_FILENAME, ack_ev)
            return {"acked": True, "existing": False, "read_id": rid, "delivery_key": norm_dk}
    except Exception as exc:  # noqa: BLE001
        log.warning("ack_memory_delivery failed (non-fatal): %s", exc)
        return {"acked": False, "error": str(exc)}


def _canonicalize_expand_addr(target_chat: str, caller_chat: str, raw_addr: str) -> str:
    s = str(raw_addr or "").strip()
    if not s:
        return ""
    if "/" in s:
        first = s.split("/", 1)[0]
        if not (first.isascii() and first.isdigit()) and not first.startswith("fr_") and not first.startswith("msg:"):
            return s
    owner = target_chat or caller_chat
    return f"{owner}/{s}" if owner else s


def record_memory_expand(
    data_root: str | Path,
    *,
    project: str,
    caller_chat: str,
    read_id: str = "",
    target_chat: str = "",
    requested_addrs: Sequence[str] = (),
    expanded_unique_addrs: Sequence[str] | None = None,
    tokens_added: int = 0,
    turn: int | None = None,
    success: bool = True,
    settings_doc: Mapping[str, Any] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Record a ``kind='expand'`` event without creating a new ``read``, deduplicating repeats (§7.1)."""
    root = Path(data_root)
    proj = str(project or "").strip()
    caller = str(caller_chat or "").strip()
    if not proj or not caller or not _is_chat_memory_on(root, proj, caller):
        return {"recorded": False, "reason": "memory_off"}

    tel_cfg = _extract_telemetry_config(_read_raw_settings_doc(root, settings_doc))
    if not tel_cfg["enabled"]:
        return {"recorded": False, "reason": "telemetry_disabled"}

    try:
        cur_ts, iso_ts = _now_iso(now_ts)
        eff_turn = int(turn) if turn is not None else extract_chat_runtime_metadata(root, proj, caller)["latest_turn"]
        owner_chat = str(target_chat or caller).strip()

        req_norm: list[str] = []
        for ra in requested_addrs:
            ca = _canonicalize_expand_addr(owner_chat, caller, ra)
            if ca:
                req_norm.append(ca)

        raw_unique_src = expanded_unique_addrs if expanded_unique_addrs is not None else requested_addrs
        batch_unique: list[str] = []
        for ua in raw_unique_src:
            ca = _canonicalize_expand_addr(owner_chat, caller, ua)
            if ca and ca not in batch_unique:
                batch_unique.append(ca)

        proj_mem = project_memory_dir(root, proj)
        with _writer(root, proj, tel_cfg, settings_doc, cur_ts) as held:
            if not held:
                return {"recorded": False, "reason": "lock_busy"}

            index = _sync_index(proj_mem / READS_LOG_FILENAME)
            linked_rid, turn_offset = index.link(caller, eff_turn, str(read_id or "").strip())
            prior_expanded = index.expanded.get(linked_rid or "", set())
            newly_expanded = [a for a in batch_unique if a not in prior_expanded] if success else []
            raw_tok = max(0, int(tokens_added))
            if not success or not newly_expanded:
                dedup_tokens = 0
            elif len(newly_expanded) == len(batch_unique):
                dedup_tokens = raw_tok
            else:
                dedup_tokens = int(round(raw_tok * (len(newly_expanded) / max(1, len(batch_unique)))))

            batch_n = len( set(req_norm) )
            if batch_n <= TARGETED_EXPAND_MAX_ITEMS:
                profile_kind = "targeted"
            elif batch_n >= VACUUM_EXPAND_MIN_ITEMS:
                profile_kind = "vacuum"
            else:
                profile_kind = "medium"

            event_id = f"mev_{secrets.token_hex(EVENT_ID_RANDOM_BYTES)}"
            ev_doc = {
                "kind": "expand",
                "event_id": event_id,
                "ts": iso_ts,
                "ts_epoch": cur_ts,
                "project": proj,
                "caller_chat": caller,
                "read_id": linked_rid,
                "turn": eff_turn,
                "turn_offset": turn_offset,
                "requested_addrs": req_norm,
                "expanded_unique_addrs": newly_expanded if linked_rid is not None else batch_unique,
                "batch_unique_addrs": batch_unique,
                "expand_profile": profile_kind,
                "success": bool(success),
                "tokens_added": dedup_tokens,
                "raw_tokens_added": raw_tok,
            }
            _append_jsonl_locked(proj_mem / READS_LOG_FILENAME, ev_doc)
            return {
                "recorded": True,
                "event_id": event_id,
                "read_id": linked_rid,
                "turn_offset": turn_offset,
                "expanded_unique_addrs": ev_doc["expanded_unique_addrs"],
                "tokens_added": dedup_tokens,
            }
    except Exception as exc:  # noqa: BLE001
        log.warning("record_memory_expand failed (non-fatal): %s", exc)
        return {"recorded": False, "error": str(exc)}


def record_memory_bypass(
    data_root: str | Path,
    *,
    project: str,
    caller_chat: str,
    event_kind: str,
    target_ref: str = "",
    turn: int | None = None,
    read_id: str = "",
    ambiguity: str = "low",
    prompt_text: str = "",
    settings_doc: Mapping[str, Any] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Record a ``kind='bypass'`` event (strictly allowed ``VALID_BYPASS_EVENT_KINDS`` only, §7.1)."""
    root = Path(data_root)
    proj = str(project or "").strip()
    caller = str(caller_chat or "").strip()
    ekind = str(event_kind or "").strip()
    if ekind not in VALID_BYPASS_EVENT_KINDS:
        return {"recorded": False, "reason": f"unsupported_bypass_kind:{ekind}"}
    if ekind == "operator_problem" and prompt_text and _PROBLEM_SOLVED_RE.search(prompt_text):
        return {"recorded": False, "reason": "problem_solved_excluded"}
    if not proj or not caller or not _is_chat_memory_on(root, proj, caller):
        return {"recorded": False, "reason": "memory_off"}

    tel_cfg = _extract_telemetry_config(_read_raw_settings_doc(root, settings_doc))
    if not tel_cfg["enabled"]:
        return {"recorded": False, "reason": "telemetry_disabled"}

    eff_ambiguity = "high" if ekind == "operator_problem" else str(ambiguity or "low").strip()

    try:
        cur_ts, iso_ts = _now_iso(now_ts)
        eff_turn = int(turn) if turn is not None else extract_chat_runtime_metadata(root, proj, caller)["latest_turn"]

        proj_mem = project_memory_dir(root, proj)
        with _writer(root, proj, tel_cfg, settings_doc, cur_ts) as held:
            if not held:
                return {"recorded": False, "reason": "lock_busy"}

            index = _sync_index(proj_mem / READS_LOG_FILENAME)
            linked_rid, turn_offset = index.link(caller, eff_turn, str(read_id or "").strip())
            event_id = f"mev_{secrets.token_hex(EVENT_ID_RANDOM_BYTES)}"
            ev_doc = {
                "kind": "bypass",
                "event_id": event_id,
                "read_id": linked_rid,
                "ts": iso_ts,
                "ts_epoch": cur_ts,
                "project": proj,
                "caller_chat": caller,
                "event_kind": ekind,
                "target_ref": str(target_ref or ""),
                "turn": eff_turn,
                "turn_offset": turn_offset,
                "ambiguity": eff_ambiguity,
            }
            _append_jsonl_locked(proj_mem / READS_LOG_FILENAME, ev_doc)
            return {
                "recorded": True,
                "event_id": event_id,
                "read_id": linked_rid,
                "turn_offset": turn_offset,
                "ambiguity": eff_ambiguity,
            }
    except Exception as exc:  # noqa: BLE001
        log.warning("record_memory_bypass failed (non-fatal): %s", exc)
        return {"recorded": False, "error": str(exc)}


def record_stop_observation(
    data_root: str | Path,
    *,
    project: str,
    caller_chat: str,
    turn: int,
    raw_chat_md_targets: Sequence[str] = (),
    settings_doc: Mapping[str, Any] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Record a ``Stop`` hook turn completion marker and any ``read_raw_chat_md`` bypasses (§7.1)."""
    root = Path(data_root)
    proj = str(project or "").strip()
    caller = str(caller_chat or "").strip()
    if not proj or not caller or not _is_chat_memory_on(root, proj, caller):
        return {"recorded": False, "reason": "memory_off"}

    tel_cfg = _extract_telemetry_config(_read_raw_settings_doc(root, settings_doc))
    if not tel_cfg["enabled"]:
        return {"recorded": False, "reason": "telemetry_disabled"}

    try:
        cur_ts, iso_ts = _now_iso(now_ts)
        eff_turn = max(0, int(turn))
        foreign_targets: list[str] = []
        for raw_t in raw_chat_md_targets:
            t_clean = str(raw_t or "").strip()
            if not t_clean:
                continue
            # Ignore reading caller's own chat.md; flag reads of other chats' chat.md!
            norm_parts = Path(t_clean.replace("\\", "/")).parts
            is_own_chat_md = (
                os.path.normcase(t_clean) == os.path.normcase(caller)
                or (len(norm_parts) >= 2 and norm_parts[-1] == "chat.md" and os.path.normcase(norm_parts[-2]) == os.path.normcase(caller))
            )
            if is_own_chat_md:
                continue
            if len(norm_parts) >= 2 and norm_parts[-1] == "chat.md":
                t_clean = norm_parts[-2]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", t_clean):
                continue
            if t_clean not in foreign_targets:
                foreign_targets.append(t_clean)

        proj_mem = project_memory_dir(root, proj)
        with _writer(root, proj, tel_cfg, settings_doc, cur_ts) as held:
            if not held:
                return {"recorded": False, "reason": "lock_busy"}

            index = _sync_index(proj_mem / READS_LOG_FILENAME)
            linked_rid, turn_offset = index.link(caller, eff_turn)
            stop_id = f"mev_{secrets.token_hex(EVENT_ID_RANDOM_BYTES)}"
            stop_doc = {
                "kind": "stop",
                "event_id": stop_id,
                "ts": iso_ts,
                "ts_epoch": cur_ts,
                "project": proj,
                "caller_chat": caller,
                "turn": eff_turn,
                "raw_chat_md_targets": foreign_targets,
            }
            _append_jsonl_locked(proj_mem / READS_LOG_FILENAME, stop_doc)

            for tgt in foreign_targets:
                byp_doc = {
                    "kind": "bypass",
                    "event_id": f"mev_{secrets.token_hex(EVENT_ID_RANDOM_BYTES)}",
                    "read_id": linked_rid,
                    "ts": iso_ts,
                    "ts_epoch": cur_ts,
                    "project": proj,
                    "caller_chat": caller,
                    "event_kind": "read_raw_chat_md",
                    "target_ref": tgt,
                    "turn": eff_turn,
                    "turn_offset": turn_offset,
                    "ambiguity": "low",
                }
                _append_jsonl_locked(proj_mem / READS_LOG_FILENAME, byp_doc)

        return {"recorded": True, "event_id": stop_id, "bypasses_recorded": len(foreign_targets)}
    except Exception as exc:  # noqa: BLE001
        log.warning("record_stop_observation failed (non-fatal): %s", exc)
        return {"recorded": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# §7.2: 3-level Recall & bypass_severity 0/1/2 after closing 0..3 window
# ---------------------------------------------------------------------------


def _parse_needed_item(raw_item: Any, default_chat: str, msg_parent_frags: Mapping[str, str]) -> dict[str, Any] | None:
    if isinstance(raw_item, Mapping):
        raw_addr = str(raw_item.get("addr") or "").strip()
        req_depth = str(raw_item.get("depth") or "").strip()
        explicit_parent = str(raw_item.get("parent_frag") or "").strip()
    elif isinstance(raw_item, str):
        raw_addr = raw_item.strip()
        req_depth = ""
        explicit_parent = ""
    else:
        return None

    if not raw_addr:
        return None
    canon = _canonicalize_expand_addr(default_chat, default_chat, raw_addr)
    parts = canon.split("/")
    if len(parts) < 2:
        return None
    cid = parts[0]
    rest = "/".join(parts[1:])

    if rest.endswith("/work") and rest[:-5].startswith("fr_"):
        fid = rest[:-5]
        return {
            "kind": "work",
            "addr": f"{cid}/{fid}/work",
            "chat_id": cid,
            "parent_frag": f"{cid}/{fid}",
            "depth": req_depth or "work_full",
        }
    if rest.startswith("fr_") and "/" not in rest:
        return {
            "kind": "fragment",
            "addr": f"{cid}/{rest}",
            "chat_id": cid,
            "parent_frag": f"{cid}/{rest}",
            "depth": req_depth or "full",
        }
    turn_part = rest.split("/", 1)[0]
    turn_num = int(turn_part) if (turn_part.isascii() and turn_part.isdigit()) else 0
    ak = f"{cid}/{rest}"
    return {
        "kind": "message",
        "addr": ak,
        "chat_id": cid,
        "turn": turn_num,
        "parent_frag": explicit_parent or msg_parent_frags.get(ak, ""),
        "depth": req_depth or "full",
    }


def evaluate_read_metrics(
    data_root: str | Path,
    *,
    project: str,
    read_id: str,
    needed: Iterable[Any] | None = None,
    current_max_turn: int | None = None,
    chat_closed: bool = False,
) -> dict[str, Any]:
    """Evaluate ``window_observability``, ``bypass_severity``, and 3-level Recall for ``read_id`` (§7.2)."""
    root = Path(data_root)
    proj = str(project or "").strip()
    rid = str(read_id or "").strip()
    events = read_telemetry_events(root, proj)
    folded = fold_project_reads(events)

    read_ev = folded["reads_by_id"].get(rid)
    if read_ev is None:
        return {"status": "not_found", "read_id": rid}

    eff_delivery = str(read_ev.get("effective_delivery_status") or "delivery_unknown")
    if eff_delivery != "delivered":
        return {
            "status": "excluded_undelivered",
            "read_id": rid,
            "delivery_status": eff_delivery,
        }

    caller = str(read_ev.get("caller_chat") or "").strip()
    read_seq = _safe_int(read_ev.get("_seq"), 0)
    read_turn = _safe_int(read_ev.get("turn"), _safe_int(read_ev.get("after_turn"), 0))
    window_end_turn = read_turn + OBSERVATION_WINDOW_MAX_OFFSET_STEPS

    runtime_meta = extract_chat_runtime_metadata(root, proj, caller)
    max_turn_seen = int(current_max_turn) if current_max_turn is not None else int(runtime_meta["latest_turn"])
    for ev in events:
        if str(ev.get("caller_chat") or "") == caller:
            ev_t = ev.get("turn")
            if isinstance(ev_t, int) and not isinstance(ev_t, bool) and ev_t > max_turn_seen:
                max_turn_seen = ev_t

    # Collect causal post-read events (strictly _seq > read_seq, including turn_offset == 0 after packet issue!).
    stop_turns_after_read: set[int] = set()
    window_expands: list[dict[str, Any]] = []
    confirmed_bypasses: list[dict[str, Any]] = []
    operator_problems: list[dict[str, Any]] = []

    for ev in events:
        seq = _safe_int(ev.get("_seq"), 0)
        if seq <= read_seq or str(ev.get("caller_chat") or "") != caller:
            continue
        ek = ev.get("kind")
        ev_turn = _safe_int(ev.get("turn"), -1)
        if ev_turn < 0:
            continue
        offset = ev_turn - read_turn

        if ek == "stop" and read_turn <= ev_turn <= window_end_turn:
            stop_turns_after_read.add(ev_turn)
        elif ek == "expand":
            if ev.get("read_id") == rid and 0 <= offset <= OBSERVATION_WINDOW_MAX_OFFSET_STEPS and ev.get("success", True):
                window_expands.append(ev)
        elif ek == "bypass":
            linked_match = (ev.get("read_id") == rid) or (ev.get("read_id") is None)
            if linked_match and 0 <= offset <= OBSERVATION_WINDOW_MAX_OFFSET_STEPS:
                if ev.get("event_kind") == "operator_problem" or ev.get("ambiguity") == "high":
                    operator_problems.append(ev)
                else:
                    confirmed_bypasses.append(ev)

    # Window observability is evaluated AFTER the 0..3 window closes:
    # requires full 4-turn window (or explicit chat_closed with >=1 turn) AND a recorded Stop for every turn in window!
    if max_turn_seen >= window_end_turn:
        required_turns = set(range(read_turn, window_end_turn + 1))
        window_closed = True
    elif chat_closed and max_turn_seen >= read_turn:
        required_turns = set(range(read_turn, max_turn_seen + 1))
        window_closed = True
    else:
        required_turns = set()
        window_closed = False

    if window_closed and required_turns and required_turns.issubset(stop_turns_after_read):
        window_observability = "full"
        byp_n = len(confirmed_bypasses)
        bypass_severity: int | str = (
            0 if byp_n == 0 else (1 if byp_n == 1 else BYPASS_SEVERITY_HIGH_MIN_COUNT)
        )
    else:
        window_observability = "partial"
        bypass_severity = "partial"

    # Separate targeted (1..2) vs vacuum (5+) expand calls.
    targeted_calls = sum(1 for e in window_expands if len(set(_safe_seq(e.get("requested_addrs")))) <= TARGETED_EXPAND_MAX_ITEMS)
    vacuum_calls = sum(1 for e in window_expands if len(set(_safe_seq(e.get("requested_addrs")))) >= VACUUM_EXPAND_MIN_ITEMS)
    medium_calls = len(window_expands) - targeted_calls - vacuum_calls

    # Load shown summary (enriched by snapshot if present for parent-fragment & message lists).
    shown = dict(_safe_mapping(read_ev.get("shown_levels_summary")))
    sel_frags: dict[str, Any] = dict(_safe_mapping(shown.get("selected_fragments")))
    sel_msgs: dict[str, int] = {
        str(k): _safe_int(v, 0) for k, v in _safe_mapping(shown.get("selected_messages")).items()
    }
    auto_full_set: set[str] = {str(x) for x in _safe_seq(shown.get("auto_full_messages"))}
    msg_parent_frags: dict[str, str] = {
        str(k): str(v) for k, v in _safe_mapping(shown.get("msg_parent_frags")).items()
    }
    tail_turns_map: dict[tuple[str, int], bool] = {
        (str(t.get("chat_id") or ""), _safe_int(t.get("turn"), 0)): bool(t.get("truncated"))
        for t in _safe_seq(shown.get("tail_turns"))
        if isinstance(t, Mapping)
    }
    menu_set: set[str] = {str(a) for a in _safe_seq(read_ev.get("menu_addrs"))}

    # Enrich msg_parent_frags / frag_msgs from replay snapshot when available.
    frag_msgs_all: dict[str, list[str]] = {}
    frag_has_work: dict[str, bool] = {}
    snap_file = replay_snapshot_path(root, proj, rid)
    if snap_file.is_file():
        try:
            with gzip.open(snap_file, "rt", encoding="utf-8") as gzf:
                snap_doc = json.load(gzf)
            if isinstance(snap_doc, Mapping):
                for fs in _safe_seq(snap_doc.get("fragments")):
                    if isinstance(fs, Mapping):
                        fq = str(fs.get("qual_id") or "")
                        frag_has_work[fq] = bool(fs.get("has_work"))
                for ms in _safe_seq(snap_doc.get("messages")):
                    if isinstance(ms, Mapping):
                        ak = str(ms.get("addr_key") or "")
                        pq = ms.get("parent_frag_qual_id")
                        if ak and isinstance(pq, str) and pq:
                            msg_parent_frags.setdefault(ak, pq)
                            frag_msgs_all.setdefault(pq, []).append(ak)
                        if ak and ms.get("is_auto_full") and sel_msgs.get(ak, 0) >= 1:
                            auto_full_set.add(ak)
        except (OSError, ValueError, EOFError):
            pass

    # Build Needed set (explicit or derived from unique expanded addresses in 0..3 window).
    raw_needed_list: list[Any] = []
    if needed is not None:
        raw_needed_list = list(needed)
    else:
        seen_exp: set[str] = set()
        for ex in window_expands:
            addrs_src = (
                _safe_seq(ex.get("batch_unique_addrs"))
                or _safe_seq(ex.get("expanded_unique_addrs"))
                or _safe_seq(ex.get("requested_addrs"))
            )
            for ea in addrs_src:
                s_ea = str(ea)
                if s_ea and s_ea not in seen_exp:
                    seen_exp.add(s_ea)
                    raw_needed_list.append(s_ea)

    parsed_needed: list[dict[str, Any]] = []
    seen_needed_keys: set[tuple[str, str]] = set()
    for item in raw_needed_list:
        p_item = _parse_needed_item(item, caller, msg_parent_frags)
        if p_item is not None:
            nk = (p_item["addr"], p_item["depth"])
            if nk not in seen_needed_keys:
                seen_needed_keys.add(nk)
                parsed_needed.append(p_item)

    if not parsed_needed:
        parent_recall: float | None = None
        addr_recall: float | None = None
        depth_hit: float | None = None
    else:
        p_hits = 0
        a_hits = 0
        d_hits = 0
        for nd in parsed_needed:
            nkind = nd["kind"]
            naddr = nd["addr"]
            pfrag = nd["parent_frag"]
            req_d = nd["depth"]

            if nkind == "message":
                t_key = (nd["chat_id"], int(nd.get("turn") or 0))
                in_tail = t_key in tail_turns_map
                tail_trunc = tail_turns_map.get(t_key, True)
                mlvl = sel_msgs.get(naddr, 0)
                is_full_shown = (mlvl >= 2) or (mlvl == 1 and naddr in auto_full_set) or (in_tail and not tail_trunc)

                # 1. Parent Map Recall: parent fragment log shown (or message/tail itself shown if uncovered).
                if (pfrag and pfrag in sel_frags) or (not pfrag and (mlvl >= 1 or in_tail)):
                    p_hits += 1
                # 2. Addr Map Recall: shown at quote/highlight/full, in tail, or in footer menu!
                if mlvl >= 1 or in_tail or naddr in menu_set:
                    a_hits += 1
                # 3. Target Depth Hit: truncated quote (mlvl==1 and not auto_full) is NEVER a hit for full!
                if req_d in ("hl", "quotes", "highlights"):
                    if mlvl >= 1 or (in_tail and not tail_trunc):
                        d_hits += 1
                else:
                    if is_full_shown:
                        d_hits += 1

            elif nkind == "work":
                f_entry = sel_frags.get(pfrag)
                wlvl = int(f_entry.get("work_level") or 0) if isinstance(f_entry, Mapping) else 0
                if pfrag in sel_frags:
                    p_hits += 1
                if wlvl >= 1 or naddr in menu_set:
                    a_hits += 1
                if req_d == "work_desc":
                    if wlvl >= 1:
                        d_hits += 1
                else:
                    if wlvl >= 2:
                        d_hits += 1

            else:
                # fragment
                in_sel = pfrag in sel_frags
                if in_sel:
                    p_hits += 1
                if in_sel or naddr in menu_set:
                    a_hits += 1
                if req_d == "log":
                    if in_sel:
                        d_hits += 1
                else:
                    f_msgs = frag_msgs_all.get(pfrag, [])
                    all_m_full = bool(f_msgs) and all(
                        (sel_msgs.get(ak, 0) >= 2) or (sel_msgs.get(ak, 0) == 1 and ak in auto_full_set)
                        for ak in f_msgs
                    )
                    f_entry = sel_frags.get(pfrag)
                    wlvl = int(f_entry.get("work_level") or 0) if isinstance(f_entry, Mapping) else 0
                    work_ok = (not frag_has_work.get(pfrag, False)) or (wlvl >= 2)
                    if in_sel and all_m_full and work_ok:
                        d_hits += 1

        denom = float(len(parsed_needed))
        parent_recall = p_hits / denom
        addr_recall = a_hits / denom
        depth_hit = d_hits / denom

    return {
        "status": "ok",
        "read_id": rid,
        "caller_chat": caller,
        "window_observability": window_observability,
        "bypass_severity": bypass_severity,
        "confirmed_bypass_count": len(confirmed_bypasses),
        "operator_problem_count": len(operator_problems),
        "needed_count": len(parsed_needed),
        "parent_map_recall": parent_recall,
        "addr_map_recall": addr_recall,
        "target_depth_hit": depth_hit,
        "expand_calls": {
            "total": len(window_expands),
            "targeted_1_2": targeted_calls,
            "medium_3_4": medium_calls,
            "vacuum_5_plus": vacuum_calls,
        },
    }


# ---------------------------------------------------------------------------
# §7.3: Online experiment resolver (SHA-256, 3 arms, max_chats, freeze)
# ---------------------------------------------------------------------------


def _experiment_config_hash(knob: str, arms: Mapping[str, Any]) -> str:
    payload = {
        "knob": knob,
        "arms": {arm: arms[arm] for arm in EXPERIMENT_ARMS},
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def deterministic_experiment_arm(exp_id: str, caller_chat: str) -> str:
    """Assign ``caller_chat`` to ``('low', 'mid', 'high')`` via ``SHA-256(f'{exp_id}|{caller_chat}')``."""
    digest = hashlib.sha256(f"{exp_id}|{caller_chat}".encode("utf-8")).digest()
    idx = int.from_bytes(digest[:EXPERIMENT_HASH_BYTES], "big") % len(EXPERIMENT_ARMS)
    return EXPERIMENT_ARMS[idx]


def _validate_experiment_arm_value(knob: str, arm_name: str, val: Any) -> float | int:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ExperimentConfigError(f"memory.experiment.arms.{arm_name} must be a finite number")
    try:
        fval = float(val)
    except OverflowError as exc:
        raise ExperimentConfigError(f"memory.experiment.arms.{arm_name} must be a finite number") from exc
    if not math.isfinite(fval):
        raise ExperimentConfigError(f"memory.experiment.arms.{arm_name} must be a finite number")
    if knob in ("budget", "compact_budget"):
        if fval < memory_pack_engine.MIN_BUDGET_TOKENS or fval > EXP_MAX_BUDGET_TOKENS:
            raise ExperimentConfigError(
                f"memory.experiment.arms.{arm_name} for {knob} must be in {memory_pack_engine.MIN_BUDGET_TOKENS}..{EXP_MAX_BUDGET_TOKENS}",
            )
        return int(fval)
    if knob == "focus_count":
        if fval < 1 or fval > EXP_MAX_FOCUS_COUNT:
            raise ExperimentConfigError(
                f"memory.experiment.arms.{arm_name} for focus_count must be in 1..{EXP_MAX_FOCUS_COUNT}",
            )
        return int(fval)
    if knob == "focus_boost":
        if fval < 0.0 or fval > EXP_MAX_FOCUS_BOOST:
            raise ExperimentConfigError(
                f"memory.experiment.arms.{arm_name} for focus_boost must be in 0..{EXP_MAX_FOCUS_BOOST}",
            )
        return fval
    if knob == "half_life_scale":
        if fval < EXP_MIN_POSITIVE_SCALE or fval > EXP_MAX_HALF_LIFE_SCALE:
            raise ExperimentConfigError(
                f"memory.experiment.arms.{arm_name} for half_life_scale must be in {EXP_MIN_POSITIVE_SCALE}..{EXP_MAX_HALF_LIFE_SCALE}",
            )
        return fval
    if knob == "gamma":
        if fval < EXP_MIN_POSITIVE_SCALE or fval > EXP_MAX_GAMMA_LIMIT:
            raise ExperimentConfigError(
                f"memory.experiment.arms.{arm_name} for gamma must be in {EXP_MIN_POSITIVE_SCALE}..{EXP_MAX_GAMMA_LIMIT}",
            )
        return fval
    if knob == "d_log":
        if fval < 0.0 or fval > EXP_MAX_D_LOG_LIMIT:
            raise ExperimentConfigError(
                f"memory.experiment.arms.{arm_name} for d_log must be in 0..{EXP_MAX_D_LOG_LIMIT}",
            )
        return fval
    return fval


def validate_experiment_settings(raw_settings: Mapping[str, Any]) -> tuple[str, str, dict[str, float | int]]:
    if not app_settings.memory_options(dict(raw_settings))["memory.experiment.max_chats"]:
        raise ExperimentConfigError("memory.experiment.max_chats must be between 1 and 5000")
    mem_map = _safe_mapping(raw_settings.get("memory"))
    exp_sec = _safe_mapping(mem_map.get("experiment"))
    exp_id = str(exp_sec.get("id") or "").strip()
    knob = str(exp_sec.get("knob") or "").strip()
    raw_arms = exp_sec.get("arms")
    if not exp_id and not knob and raw_arms in (None, {}):
        exp_id, knob = "exp_focus_2612", "focus_boost"
        raw_arms = {"low": 0.0, "mid": 1.5, "high": 3.0}
    if not exp_id or knob not in VALID_EXPERIMENT_KNOBS or not isinstance(raw_arms, Mapping):
        raise ExperimentConfigError("invalid memory.experiment configuration (requires id, valid knob, and arms)")
    arms_clean: dict[str, float | int] = {
        arm_name: _validate_experiment_arm_value(knob, arm_name, raw_arms.get(arm_name))
        for arm_name in EXPERIMENT_ARMS
    }
    return exp_id, knob, arms_clean


class ExperimentStateError(ExperimentConfigError):
    """Existing experiment storage is unreadable or malformed."""


def _parse_experiment_state_strict(state_file: Path, exp_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    if not state_file.exists():
        return {}, {}, {}
    try:
        state_doc = chatmarkup_core.read_json_strict(state_file)
    except chatmarkup_core.MemoryStorageError as exc:
        raise ExperimentStateError(f"corrupt experiment_state.json: {exc}") from exc
    raw_exps = state_doc.get("experiments")
    if not isinstance(raw_exps, Mapping):
        raise ExperimentStateError("corrupt experiment_state.json: 'experiments' must be an object")
    exps_map = dict(raw_exps) if isinstance(raw_exps, Mapping) else {}
    raw_rec = exps_map.get(exp_id)
    if exp_id in exps_map and not isinstance(raw_rec, Mapping):
        raise ExperimentStateError(f"corrupt experiment_state.json: experiment '{exp_id}' must be an object")
    rec = dict(raw_rec) if isinstance(raw_rec, Mapping) else {}
    raw_assigned = rec.get("assigned_chats")
    config_hash = rec.get("config_hash")
    if exp_id in exps_map and (not isinstance(config_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", config_hash)):
        raise ExperimentStateError("corrupt experiment_state.json: invalid config_hash")
    if exp_id in exps_map and not isinstance(raw_assigned, Mapping):
        raise ExperimentStateError(f"corrupt experiment_state.json: 'assigned_chats' for '{exp_id}' must be an object")
    assigned: dict[str, str] = {}
    if isinstance(raw_assigned, Mapping):
        for k, v in raw_assigned.items():
            if not isinstance(k, str) or not isinstance(v, str) or v not in EXPERIMENT_ARMS:
                raise ExperimentStateError(
                    f"corrupt experiment_state.json: invalid arm assignment for '{k}' in '{exp_id}'",
                )
            assigned[k] = v
    return exps_map, rec, assigned


def resolve_experiment_arm(
    data_root: str | Path,
    *,
    project: str,
    caller_chat: str,
    settings_doc: Mapping[str, Any] | None = None,
    is_critical_task: bool = False,
    persist: bool = True,
    snapshot: memory_index.MemorySnapshot | None = None,
) -> dict[str, Any]:
    """Resolve the active experiment arm for ``caller_chat`` under ``telemetry.lock`` (§7.3).

    When ``persist=False``, validates experiment config & existing ``experiment_state.json`` strictly
    with zero disk writes or lockfiles (preventing P24 write-before-refusal).
    """
    root = Path(data_root)
    proj = str(project or "").strip()
    caller = str(caller_chat or "").strip()

    inactive_base: dict[str, Any] = {
        "active": False,
        "exp_id": None,
        "knob": None,
        "exp_arm": None,
        "arm_value": None,
        "frozen": False,
        "quota_exhausted": False,
        "needs_persist": False,
        "exp_arm_overrides": {},
        "engine_overrides": {},
        "exp_badge": "",
    }
    if not proj or not caller or not _is_chat_memory_on(root, proj, caller, snapshot):
        return inactive_base

    raw_settings = _read_raw_settings_doc(root, settings_doc)
    cfg = _extract_telemetry_config(raw_settings)
    switches = cfg["experiment"]
    if not cfg["enabled"] or not switches["enabled"]:
        return inactive_base

    exp_id, knob, arms_clean = validate_experiment_settings(raw_settings)
    max_chats = switches["max_chats"]

    if switches["freeze"] or is_critical_task:
        return {
            **inactive_base,
            "exp_id": exp_id,
            "knob": knob,
            "frozen": True,
        }

    cfg_hash = _experiment_config_hash(knob, arms_clean)
    proj_mem = project_memory_dir(root, proj)
    state_file = proj_mem / EXPERIMENT_STATE_FILENAME
    needs_persist = False

    def _inspect_state() -> tuple[dict[str, Any], dict[str, str], str | None, bool]:
        exps_m, rec_m, assigned_m = _parse_experiment_state_strict(state_file, exp_id)
        if rec_m:
            prev_h = str(rec_m.get("config_hash") or "")
            if prev_h and prev_h != cfg_hash:
                raise ExperimentConfigError(
                    f"experiment '{exp_id}' knob/arms configuration changed; mint a new experiment id",
                )
        if caller in assigned_m:
            return exps_m, assigned_m, assigned_m[caller], False
        if len(assigned_m) >= max_chats:
            return exps_m, assigned_m, None, False
        return exps_m, assigned_m, deterministic_experiment_arm(exp_id, caller), True

    if not persist:
        _exps_map, _assigned, resolved_arm, needs_persist = _inspect_state()
        if resolved_arm is None:
            return {**inactive_base, "exp_id": exp_id, "knob": knob, "quota_exhausted": True}
        arm_name = resolved_arm
    else:
        with _project_lock(proj_mem) as held:
            if not held:
                return {**inactive_base, "exp_id": exp_id, "knob": knob}
            exps_map, assigned, resolved_arm, newly_assigned = _inspect_state()
            if resolved_arm is None:
                return {**inactive_base, "exp_id": exp_id, "knob": knob, "quota_exhausted": True}
            arm_name = resolved_arm
            if newly_assigned:
                assigned[caller] = arm_name
                exps_map[exp_id] = {
                    "exp_id": exp_id,
                    "config_hash": cfg_hash,
                    "knob": knob,
                    "arms": arms_clean,
                    "assigned_chats": assigned,
                }
                # A single JSON object with a trailing newline. Unlike the chat
                # writer this atomic replace never creates missing parents.
                _rewrite_jsonl_locked(state_file, [{"experiments": exps_map}])

    arm_val = arms_clean[arm_name]
    req_overrides: dict[str, Any] = {}
    eng_overrides: dict[str, Any] = {}
    if knob == "focus_boost":
        req_overrides["focus_boost"] = float(arm_val)
    elif knob == "focus_count":
        req_overrides["focus_count"] = int(arm_val)
    elif knob in ("budget", "compact_budget"):
        req_overrides["budget"] = int(arm_val)
    else:
        eng_overrides[knob] = float(arm_val)

    return {
        "active": True,
        "exp_id": exp_id,
        "knob": knob,
        "exp_arm": arm_name,
        "arm_value": arm_val,
        "frozen": False,
        "quota_exhausted": False,
        "needs_persist": needs_persist,
        "exp_arm_overrides": req_overrides,
        "engine_overrides": eng_overrides,
        "exp_badge": f"[exp:{exp_id}:{arm_name}]",
    }


# ---------------------------------------------------------------------------
# §7.4: Doctor memory health diagnostics & weight calibration hints
# ---------------------------------------------------------------------------


def _append_doctor_issue(
    issues: list[dict[str, Any]],
    severity: str,
    kind: str,
    file: str,
    detail: str,
    *,
    row_id: str = "",
) -> None:
    entry: dict[str, Any] = {
        "severity": severity,
        "kind": kind,
        "file": file,
        "detail": detail,
    }
    if row_id:
        entry["id"] = row_id
    issues.append(entry)


def _p90_int(values: Sequence[int]) -> int:
    if not values:
        return 0
    ordered = sorted(int(v) for v in values)
    idx = max(0, min(len(ordered) - 1, math.ceil(P90_QUANTILE_RATIO_LIMIT * len(ordered)) - 1))
    return ordered[idx]


def _collect_weight_profiles_and_syntax(
    data_root: Path, snapshot: memory_index.MemorySnapshot | None = None,
) -> tuple[dict[tuple[str, str, str], dict[str, Any]], dict[str, dict[str, Any]], list[int]]:
    """Scan chats P10-purely for weight distributions, unfragmented tails, and broken #u/#m/#a syntax."""
    idx = snapshot or memory_index.read_snapshot(data_root)
    by_chat = idx.by_chat

    profiles: dict[tuple[str, str, str], dict[str, Any]] = {}
    syntax_by_model: dict[str, dict[str, int]] = {}
    tail_lengths: list[int] = []

    for (_, agent_id), chat in idx.chats.items():
        folder = chat.folder
        eff_proj = chat.origin
        mem_dir = folder / chatmarkup_core.MEMORY_DIRNAME
        has_mem_files = (mem_dir / chatmarkup_core.FRAGMENTS_FILENAME).is_file() or (mem_dir / chatmarkup_core.MARKUP_FILENAME).is_file()
        is_on = idx.mode(agent_id, eff_proj) == "on"
        if not is_on and not has_mem_files:
            continue

        runtime = extract_chat_runtime_metadata(data_root, eff_proj, agent_id)
        model_id = str(runtime["model_id"])
        cli = str(runtime["cli"])
        effort = str(runtime["effort"])
        pkey = (model_id, cli, effort)

        bucket = profiles.setdefault(
            pkey,
            {
                "model_id": model_id,
                "cli": cli,
                "effort": effort,
                "chats": set(),
                "marked_turns_n": 0,
                "u_weights": Counter(),
                "a_weights": Counter(),
                "m_weights": Counter(),
                "frag_importance": Counter(),
                "reviewed_empty_count": 0,
                "unmarked_count": 0,
                "weighted_items_count": 0,
                "w4_items_count": 0,
                "fragments_n": 0,
                "active_inv_edges_n": 0,
            },
        )

        raw_turns = chatmarkup_core.parse_chat_turns(folder / "chat.md")
        skipped = chat.skipped_turns
        chat_frags = by_chat.get(agent_id, [])
        covered: set[int] = set(skipped)
        for fr in chat_frags:
            covered.update(fr.turns)
            bucket["fragments_n"] += 1
            bucket["frag_importance"][fr.importance] += 1
            bucket["active_inv_edges_n"] += len(fr.invalidation_edges)

        if is_on and raw_turns:
            unfrag_n = sum(1 for t in raw_turns if int(t["turn"]) not in covered)
            tail_lengths.append(unfrag_n)

        # Broken #u/#m/#a syntax check on raw chat.md agent replies.
        syn_bucket = syntax_by_model.setdefault(model_id, {"broken_lines": 0, "total_tag_lines": 0})
        for t in raw_turns:
            a_raw = str(t.get("agent") or "")
            u_raw = str(t.get("user") or "")
            attempts = len(_RAW_MARKUP_ATTEMPT_RE.findall(a_raw))
            if attempts > 0:
                parsed = chatmarkup_core.strip_and_parse_agent_reply(a_raw, u_raw, [])
                leftover = len(_RAW_MARKUP_ATTEMPT_RE.findall(str(parsed.get("clean_agent_text") or "")))
                syn_bucket["total_tag_lines"] += attempts
                syn_bucket["broken_lines"] += min(attempts, leftover)

        # Micro-markup weight distributions (separating reviewed_empty from unmarked).
        markup_doc = chatmarkup_core.read_json_dict(mem_dir / chatmarkup_core.MARKUP_FILENAME)
        by_turn = markup_doc.get("by_turn") if isinstance(markup_doc.get("by_turn"), Mapping) else {}
        if by_turn:
            bucket["chats"].add(agent_id)
        for t in raw_turns:
            tn = int(t["turn"])
            t_rec = by_turn.get(str(tn))
            if not isinstance(t_rec, Mapping):
                if t.get("user"):
                    bucket["unmarked_count"] += 1
                if t.get("agent"):
                    bucket["unmarked_count"] += 1
                continue
            bucket["marked_turns_n"] += 1
            for side_name, counter_key in (("u", "u_weights"), ("a", "a_weights")):
                s_rec = t_rec.get(side_name)
                if not isinstance(s_rec, Mapping):
                    bucket["unmarked_count"] += 1
                    continue
                st = memory_scoring.parse_message_markup_state(s_rec)
                if st.is_reviewed_empty:
                    bucket["reviewed_empty_count"] += 1
                    bucket[counter_key][0] += 1
                elif st.is_unmarked_fallback:
                    bucket["unmarked_count"] += 1
                else:
                    bucket["weighted_items_count"] += 1
                    bucket[counter_key][st.w_msg] += 1
                    if st.w_msg >= DOCTOR_IMPORTANT_MIN_WEIGHT_LIMIT:
                        bucket["w4_items_count"] += 1
            if isinstance(t_rec.get("m"), list):
                for mr in t_rec["m"]:
                    if isinstance(mr, Mapping):
                        mst = memory_scoring.parse_message_markup_state(mr)
                        if mst.is_reviewed_empty:
                            bucket["reviewed_empty_count"] += 1
                            bucket["m_weights"][0] += 1
                        elif not mst.is_unmarked_fallback:
                            bucket["weighted_items_count"] += 1
                            bucket["m_weights"][mst.w_msg] += 1
                            if mst.w_msg >= DOCTOR_IMPORTANT_MIN_WEIGHT_LIMIT:
                                bucket["w4_items_count"] += 1

    syntax_summary: dict[str, dict[str, Any]] = {}
    for mid, sb in sorted(syntax_by_model.items()):
        tot = sb["total_tag_lines"]
        brk = sb["broken_lines"]
        syntax_summary[mid] = {
            "broken_lines": brk,
            "total_tag_lines": tot,
            "sample_n": tot,
            "broken_pct": (brk * PERCENT_SCALE_LIMIT / tot) if tot > 0 else 0.0,
        }

    return profiles, syntax_summary, tail_lengths


def _memory_configured(settings: Mapping[str, Any]) -> bool:
    """All activation switches live in settings.json, never in a chat directory."""
    memory = settings.get("memory", {})
    projects = settings.get("projects", {})
    chats = settings.get("chats", {})
    if not isinstance(memory, dict) or not isinstance(projects, dict) or not isinstance(chats, dict):
        return False
    nested = memory.get("enabled")
    flat = settings.get("memory.enabled")
    if any(value is not None and not isinstance(value, bool) for value in (nested, flat)):
        return False
    return (nested if nested is not None else flat) is True or any(
        isinstance(entry, dict) and entry.get("memory") is True
        for section in (projects, chats) for entry in section.values()
    )


def _has_fragment_source(store: ViewStore) -> bool:
    """Probe known chats first. A folder can hold memory before the store has metadata."""
    def has_items(folder: Path) -> bool:
        mem = folder / chatmarkup_core.MEMORY_DIRNAME
        if not any((mem / name).is_file() for name in (
            chatmarkup_core.FRAGMENTS_FILENAME, chatmarkup_core.PENDING_WRITE_FILENAME,
        )):
            return False
        _, fragments = memory_index._read_chat_memory_pair_pure(mem)
        return bool(fragments.get("items"))

    known: set[Path] = set()
    for agent in store.agents():
        path = agent.get("_chat_path")
        if not path:
            continue
        folder = Path(path).parent
        known.add(folder)
        if not folder.is_symlink() and has_items(folder):
            return True
    # Without complete metadata a negative answer from store.agents() is
    # inconclusive. Let the index validate any unlisted memory folders.
    for project in memory_lineage._existing_project_codes(store.data_root):
        chats = chatstore.chats_in(chatstore.project_dir(store.data_root, project))
        for name in chatstore.folder_names(str(chats)):
            folder = chats / name
            if folder not in known and not folder.is_symlink() and has_items(folder):
                return True
    return False


def doctor_memory_health(
    store: ViewStore, *, now_ts: float | None = None, ledger: memory_lineage.MembershipLedger | None = None,
) -> dict[str, Any]:
    """Read-only Stage 2 memory health check returning ``doctorlib``-compatible ``issues`` and ``metrics`` (§7.4)."""
    root = store.data_root
    cur_ts, _iso = _now_iso(now_ts)
    issues: list[dict[str, Any]] = []

    empty = {"ok": True, "issues": issues, "metrics": {}}
    proj_codes = {pf.code for pf in store.projects if pf.code}
    try:
        settings = _read_raw_settings_doc(root)
        if not _memory_configured(settings):
            return empty
        config = _extract_telemetry_config(settings)
        if config["enabled"] and config["experiment"]["enabled"]:
            exp_id, knob, arms = validate_experiment_settings(settings)
            for project in sorted(proj_codes):
                state_path = experiment_state_path(root, project)
                try:
                    _, record, _ = _parse_experiment_state_strict(state_path, exp_id)
                    if record and record["config_hash"] != _experiment_config_hash(knob, arms):
                        raise ExperimentConfigError("Experiment settings changed under an existing id")
                except ExperimentConfigError as exc:
                    _append_doctor_issue(issues, "warning", "memory_experiment", str(state_path.relative_to(root)), str(exc))
    except chatmarkup_core.MemoryStorageError as exc:
        _append_doctor_issue(issues, "warning", "memory_experiment", "settings.json", str(exc))
        return empty
    except ExperimentConfigError as exc:
        _append_doctor_issue(issues, "warning", "memory_experiment", "settings.json", str(exc))

    if not _has_fragment_source(store):
        return empty

    idx = memory_index.read_snapshot(root, ledger)
    if not any(idx.mode(aid, chat.origin) == "on" for (_, aid), chat in idx.chats.items() if chat.fragments):
        return empty
    context = memory_pack_candidates.CandidateContext(store, idx)
    by_chat = idx.by_chat
    by_task = idx.by_task
    inv_by = idx.invalidated_by

    all_frags: list[memory_index.IndexedFragment] = [
        fr for flist in by_chat.values() for fr in flist
    ]
    active_edges_all = [ed for elist in inv_by.values() for ed in elist]
    local_active_n = sum(1 for ed in active_edges_all if ed.get("same_chat"))
    cross_active_n = len(active_edges_all) - local_active_n
    revoked_n = sum(len(fr.revoked_targets) for fr in all_frags)

    # 1. Invalidates pulse in multi-chat tasks and visible cores (suppressing <1% warning when N < 50).
    proj_codes.update(proj for proj, _ in idx.chats if not proj.startswith(".") and chatstore.is_code(proj))
    fragments_by_id = {fr.qualified_id: fr for fr in all_frags}
    multi_chat_frags_map: dict[str, memory_index.IndexedFragment] = {}
    for _tk, t_frags in by_task.items():
        if len({f.chat_id for f in t_frags}) >= 2:
            for f in t_frags:
                multi_chat_frags_map[f.qualified_id] = f

    visible_cores_list: list[tuple[str, str]] = []
    for proj in sorted(proj_codes):
        vis_c, _t2c, _c2t = context.cores(proj)
        for cid in sorted(vis_c):
            visible_cores_list.append((proj, cid))
            c_frags = context.core_fragments(proj, cid)
            if len({f.chat_id for f in c_frags}) >= 2:
                for f in c_frags:
                    multi_chat_frags_map[f.qualified_id] = f

    ordered_multi = memory_scoring.chronological_order([f.to_dict() for f in multi_chat_frags_map.values()])
    window_multi = ordered_multi[-DOCTOR_INV_WINDOW_MAX_ITEMS:]
    multi_n = len(window_multi)
    inv_in_window = 0
    for fd in window_multi:
        qid = f"{fd['chat_id']}/{fd['id']}"
        if qid in inv_by or bool(fd.get("invalidation_edges")):
            inv_in_window += 1
    inv_rate_100 = (inv_in_window / float(multi_n)) if multi_n > 0 else 0.0

    if multi_n >= DOCTOR_INV_LOW_MIN_SAMPLE_COUNT and inv_rate_100 < DOCTOR_INV_LOW_RATE_LIMIT:
        _append_doctor_issue(
            issues,
            "warning",
            "memory-invalidates-low",
            chatmarkup_core.FRAGMENTS_FILENAME,
            f"multi-chat invalidates rate is {inv_in_window}/{multi_n} ({inv_rate_100:.1%} < 1.0%, N={multi_n})",
        )
    elif multi_n >= DOCTOR_INV_HIGH_MIN_SAMPLE_COUNT and inv_rate_100 > DOCTOR_INV_HIGH_RATE_LIMIT:
        _append_doctor_issue(
            issues,
            "warning",
            "memory-invalidates-high",
            chatmarkup_core.FRAGMENTS_FILENAME,
            f"multi-chat invalidates rate is {inv_in_window}/{multi_n} ({inv_rate_100:.1%} > 30.0%, N={multi_n})",
        )

    # 2. Core saturation & reference budget = 15000 missed W >= 4 share.
    recent_cutoff_ns = int((cur_ts - DOCTOR_CORE_RECENT_DAYS * SECONDS_PER_DAY_S) * memory_scoring.NS_PER_SECOND_NS)
    core_reports: dict[str, dict[str, Any]] = {}
    for proj, cid in visible_cores_list:
        try:
            c_bundle = memory_pack_candidates.build_candidate_bundle(
                store,
                caller_chat="",
                project=proj,
                target={"kind": "core", "core": cid},
                budget=DOCTOR_CORE_REF_BUDGET_LIMIT,
                context=context,
            )
            c_packed = memory_pack_engine.pack_and_render_bundle(
                c_bundle,
                estimate_tokens_fn=chatmemory.estimate_tokens,
            )
        except (memory_pack_candidates.MemoryContextRefused, chatmarkup_core.MemoryStorageError):
            continue

        _, task_statuses = context.tasks(proj)
        _, _, c2t = context.cores(proj)
        core_tasks = c2t.get(cid) or set()

        eternal_tok = 0
        net_30d_frags = 0
        net_30d_tokens = 0
        important_active: list[str] = []
        c_qual_set: set[str] = set()

        for fd in c_bundle["fragments"]:
            qid = str(fd["qual_id"])
            c_qual_set.add(qid)
            if fd.get("suppressed"):
                continue
            wf = int(fd.get("w_frag") or 0)
            ltok = int(fd.get("log_tokens") or 0)
            ifr = fragments_by_id.get(qid)
            closed_c = (
                memory_scoring.is_closed_in_core(ifr.tasks, ifr.cores, cid, core_tasks, task_statuses)
                if ifr is not None
                else False
            )
            if memory_scoring.shelf_for_weight(wf, closed_in_core=closed_c) >= 1:
                eternal_tok += ltok
            if wf >= DOCTOR_IMPORTANT_MIN_WEIGHT_LIMIT:
                important_active.append(qid)
            if int(fd.get("accepted_at_ns") or 0) >= recent_cutoff_ns:
                net_30d_frags += 1
                net_30d_tokens += ltok

        cancels_30d = sum(
            1
            for qid in c_qual_set
            for ed in inv_by.get(qid, ())
            if int(ed.get("accepted_at_ns") or 0) >= recent_cutoff_ns
        )
        sel_f = c_packed["selected_fragments"]
        missed_w4 = [q for q in important_active if q not in sel_f]
        imp_n = len(important_active)
        missed_share = (len(missed_w4) / float(imp_n)) if imp_n > 0 else 0.0

        core_reports[cid] = {
            "project": proj,
            "core_id": cid,
            "sample_n": len(c_bundle["fragments"]),
            "eternal_log_tokens": eternal_tok,
            "net_30d_frags": net_30d_frags,
            "net_30d_tokens": net_30d_tokens,
            "cancellations_30d": cancels_30d,
            "ref_budget": DOCTOR_CORE_REF_BUDGET_LIMIT,
            "important_w4_n": imp_n,
            "missed_w4_count": len(missed_w4),
            "missed_w4_share": missed_share,
        }

        if eternal_tok > DOCTOR_CORE_ERROR_TOKENS_LIMIT:
            _append_doctor_issue(
                issues,
                "error",
                "memory-core-overfull",
                corelib.CORES_FILE,
                f"core {cid} eternal_log_tokens={eternal_tok} (> {DOCTOR_CORE_ERROR_TOKENS_LIMIT}), "
                f"missed W>=4 at budget={DOCTOR_CORE_REF_BUDGET_LIMIT}: {len(missed_w4)}/{imp_n} ({missed_share:.1%})",
                row_id=cid,
            )
        elif eternal_tok > DOCTOR_CORE_WARN_TOKENS_LIMIT and cancels_30d == 0:
            _append_doctor_issue(
                issues,
                "warning",
                "memory-core-growing",
                corelib.CORES_FILE,
                f"core {cid} eternal_log_tokens={eternal_tok} (> {DOCTOR_CORE_WARN_TOKENS_LIMIT}) with 0 cancellations in 30d; "
                f"missed W>=4 at budget={DOCTOR_CORE_REF_BUDGET_LIMIT}: {len(missed_w4)}/{imp_n} ({missed_share:.1%})",
                row_id=cid,
            )

    # 3. Weight profiles by (model_id, cli, effort) + 4. Tail p90 & broken syntax %.
    raw_profiles, syntax_summary, tail_lengths = _collect_weight_profiles_and_syntax(root, idx)
    profile_reports: list[dict[str, Any]] = []

    for (_m, _c, _e), pb in sorted(raw_profiles.items()):
        chats_n = len(pb["chats"])
        turns_n = int(pb["marked_turns_n"])
        marked_items_denom = int(pb["weighted_items_count"]) + int(pb["reviewed_empty_count"])
        w4_share = (pb["w4_items_count"] / float(marked_items_denom)) if marked_items_denom > 0 else 0.0
        empty_share = (pb["reviewed_empty_count"] / float(marked_items_denom)) if marked_items_denom > 0 else 0.0
        frags_n = int(pb["fragments_n"])
        inv_rate = (pb["active_inv_edges_n"] / float(frags_n)) if frags_n > 0 else 0.0

        eligible = (turns_n >= DOCTOR_CALIB_MIN_TURNS_COUNT) and (chats_n >= DOCTOR_CALIB_MIN_CHATS_COUNT)
        flagged_w4 = eligible and (w4_share > DOCTOR_CALIB_W4_SHARE_LIMIT) and (inv_rate < DOCTOR_INV_LOW_RATE_LIMIT)
        flagged_empty = eligible and (empty_share > DOCTOR_CALIB_EMPTY_SHARE_LIMIT)

        rep = {
            "model_id": pb["model_id"],
            "cli": pb["cli"],
            "effort": pb["effort"],
            "chats_n": chats_n,
            "turns_n": turns_n,
            "marked_items_denom": marked_items_denom,
            "unmarked_count": int(pb["unmarked_count"]),
            "reviewed_empty_count": int(pb["reviewed_empty_count"]),
            "reviewed_empty_share": empty_share,
            "w4_items_count": int(pb["w4_items_count"]),
            "w4_share": w4_share,
            "fragments_n": frags_n,
            "inv_rate": inv_rate,
            "u_weights": {str(k): int(v) for k, v in sorted(pb["u_weights"].items())},
            "a_weights": {str(k): int(v) for k, v in sorted(pb["a_weights"].items())},
            "m_weights": {str(k): int(v) for k, v in sorted(pb["m_weights"].items())},
            "frag_importance": {str(k): int(v) for k, v in sorted(pb["frag_importance"].items())},
            "flagged": bool(flagged_w4 or flagged_empty),
        }
        profile_reports.append(rep)

        if flagged_w4 or flagged_empty:
            reason = (
                f"w4_share={pb['w4_items_count']}/{marked_items_denom} ({w4_share:.1%}) with inv_rate={inv_rate:.1%}"
                if flagged_w4
                else f"reviewed_empty_share={pb['reviewed_empty_count']}/{marked_items_denom} ({empty_share:.1%})"
            )
            _append_doctor_issue(
                issues,
                "warning",
                "memory-weight-calibration",
                chatmarkup_core.MARKUP_FILENAME,
                f"weight profile ({pb['model_id']}, {pb['cli']}, {pb['effort']}) over N={turns_n} turns / {chats_n} chats: {reason}",
            )

    tail_p90 = _p90_int(tail_lengths)
    if tail_lengths and tail_p90 > DOCTOR_TAIL_P90_WARN_STEPS:
        _append_doctor_issue(
            issues,
            "warning",
            "memory-unfragmented-tail-high",
            chatmarkup_core.FRAGMENTS_FILENAME,
            f"unfragmented_tail_p90={tail_p90} turns (> {DOCTOR_TAIL_P90_WARN_STEPS}, N={len(tail_lengths)} chats)",
        )

    return {
        "ok": not any(i["severity"] == "error" for i in issues),
        "issues": issues,
        "metrics": {
            "invalidates": {
                "active_total": len(active_edges_all),
                "active_local_same_chat": local_active_n,
                "active_cross_chat": cross_active_n,
                "revoked_total": revoked_n,
                "attempted_total": len(active_edges_all) + revoked_n,
                "multi_chat_window_numerator": inv_in_window,
                "multi_chat_window_n": multi_n,
                "multi_chat_total_n": len(ordered_multi),
                "inv_rate_100": inv_rate_100,
            },
            "cores": core_reports,
            "weight_profiles": profile_reports,
            "tail_and_syntax": {
                "chats_n": len(tail_lengths),
                "unfragmented_tail_p90": tail_p90,
                "syntax_by_model": syntax_summary,
            },
        },
    }


CALIBRATION_REFRESH_SECONDS = 300
_profile_cache: dict[Path, tuple[float, dict[tuple[str, str, str], dict[str, Any]]]] = {}


def _calibration_profiles(root: Path) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Only one stop per root refreshes profiles in a five-minute window."""
    tick = time.monotonic()
    with _MAINTENANCE_LOCK:
        previous = _profile_cache.get(root)
        if previous and tick - previous[0] < CALIBRATION_REFRESH_SECONDS:
            return previous[1]
        _profile_cache[root] = (tick, {})
    profiles, _, _ = _collect_weight_profiles_and_syntax(root)
    with _MAINTENANCE_LOCK:
        _profile_cache[root] = (tick, profiles)
    return profiles


def check_weight_calibration_hint(
    data_root: str | Path,
    *,
    project: str,
    agent_id: str,
    current_turn: int,
    settings_doc: Mapping[str, Any] | None = None,
    persist_cooldown: bool = True,
) -> str | None:
    """Return an optional ``[SP Memory]`` weight calibration hint (default OFF, 15-turn cooldown, §7.4)."""
    root = Path(data_root)
    proj = str(project or "").strip()
    aid = str(agent_id or "").strip()
    if not proj or not aid or not _is_chat_memory_on(root, proj, aid):
        return None

    tel_cfg = _extract_telemetry_config(_read_raw_settings_doc(root, settings_doc))
    if not tel_cfg["enabled"] or not tel_cfg["weight_calibration_hints"]:
        return None

    folder = _locate_chat_folder(root, proj, aid)
    if folder is None:
        return None
    mem_dir = folder / chatmarkup_core.MEMORY_DIRNAME
    rem_path = mem_dir / chatmarkup_core.REMINDER_STATE_FILENAME
    rem_state = chatmarkup_core.read_json_strict(rem_path)
    last_turn = rem_state.get("last_calibration_hint_turn")
    if isinstance(last_turn, int) and not isinstance(last_turn, bool):
        if int(current_turn) - last_turn < CALIBRATION_HINT_COOLDOWN_STEPS:
            return None

    runtime = extract_chat_runtime_metadata(root, proj, aid)
    pkey = (str(runtime["model_id"]), str(runtime["cli"]), str(runtime["effort"]))
    pb = _calibration_profiles(root).get(pkey)
    if pb is None:
        return None

    chats_n = len(pb["chats"])
    turns_n = int(pb["marked_turns_n"])
    if turns_n < DOCTOR_CALIB_MIN_TURNS_COUNT or chats_n < DOCTOR_CALIB_MIN_CHATS_COUNT:
        return None

    denom = int(pb["weighted_items_count"]) + int(pb["reviewed_empty_count"])
    if denom <= 0:
        return None
    w4_share = pb["w4_items_count"] / float(denom)
    empty_share = pb["reviewed_empty_count"] / float(denom)
    frags_n = int(pb["fragments_n"])
    inv_rate = (pb["active_inv_edges_n"] / float(frags_n)) if frags_n > 0 else 0.0

    hint: str | None = None
    if w4_share > DOCTOR_CALIB_W4_SHARE_LIMIT and inv_rate < DOCTOR_INV_LOW_RATE_LIMIT:
        hint = (
            f"[SP Memory] Weight calibration hint: weight-4 share is {w4_share:.0%} ({pb['w4_items_count']}/{denom}) "
            "with <1% invalidations — reserve weight 4 for key turning points and use 1..3 for routine steps."
        )
    elif empty_share > DOCTOR_CALIB_EMPTY_SHARE_LIMIT:
        hint = (
            f"[SP Memory] Weight calibration hint: reviewed_empty share is {empty_share:.0%} ({pb['reviewed_empty_count']}/{denom}) "
            "— avoid zeroing substantive turns unless they are pure noise."
        )

    if hint and persist_cooldown:
        try:
            with chatmarkup_core.memory_lock(folder) as held:
                if held:
                    cur_rem = chatmarkup_core.read_json_strict(rem_path)
                    cur_rem["last_calibration_hint_turn"] = int(current_turn)
                    chatmarkup_core.atomic_write_json(rem_path, cur_rem)
        except Exception:  # noqa: BLE001
            pass

    return hint
