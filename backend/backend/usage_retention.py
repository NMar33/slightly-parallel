"""Bound the detailed diagnostic history while keeping its numeric totals."""

from __future__ import annotations

import json
import logging
import os
import time
from collections import Counter, deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import app_settings, chatstore, usageinsights, usagelib
from .file_safety import acquire_flock, atomic_write, lock_path

log = logging.getLogger(__name__)

FACTS_FILE = "facts.jsonl"
BUSY_RETRY_BUDGET_S = 60.0
BUSY_RETRY_POLL_S = 0.1
TOOLS = frozenset({"Read", "Bash", "Grep", "Glob", "Edit", "Write", "Agent", "Task", "WebFetch", "WebSearch", "MCP"})
BUCKETS = {
    "appended": {"operator", "notices", "agent_text", "agent_tool_calls", "thinking", "images"}
    | {f"result_{name}" for name in TOOLS | {"other"}},
    "tools": TOOLS,
    "warnings": {"compact", "context", "rebuild", "window"},
    "effort": {"", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"},
}


def _add(total: Counter[str], counts: Any, names: set[str] | frozenset[str]) -> None:
    if not isinstance(counts, dict):
        raise ValueError("expected a count by name")
    for name, count in counts.items():
        if type(count) is not int or count < 0:
            raise ValueError("invalid fact count")
        bucket = name if name in names else "MCP" if name.startswith("mcp__") and "MCP" in names else "other"
        total[bucket] += count


def _fold(total: dict[str, Any], row: dict[str, Any]) -> None:
    prior = row.get("rollup")
    if isinstance(prior, dict):
        if set(row) != {"rollup"} or set(prior) != {"rows", "first_at", "last_at", *BUCKETS}:
            raise ValueError("unknown facts rollup")
        count, first, last = prior["rows"], prior["first_at"], prior["last_at"]
        counts = prior
    else:
        if set(row) - {"turn", "at", *BUCKETS} or type(row.get("turn")) is not int or row["turn"] < 1:
            raise ValueError("unknown facts record")
        first = last = row["at"]
        count = 1
        warnings, effort = row.get("warnings", []), row.get("effort", "")
        if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings) or not isinstance(effort, str):
            raise ValueError("invalid warning or effort")
        counts = {**row, "warnings": Counter(warnings), "effort": {effort: 1}}
    if type(count) is not int or count < 1 or not isinstance(first, str) or not first or not isinstance(last, str) or last < first:
        raise ValueError("invalid fact range")
    total["rows"] += count
    total["first_at"] = min(total["first_at"] or first, first)
    total["last_at"] = max(total["last_at"], last)
    for field, names in BUCKETS.items():
        _add(total[field], counts.get(field, {}), names)


def _line(total: dict[str, Any]) -> bytes:
    return (json.dumps({"rollup": total}, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def compact_facts(path: Path, limit: int) -> None:
    if path.is_symlink() or path.stat().st_size <= limit:
        return
    with acquire_flock(lock_path(path), timeout_s=0):
        if path.stat().st_size <= limit:
            return
        total: dict[str, Any] = {"rows": 0, "first_at": "", "last_at": "", **{field: Counter() for field in BUCKETS}}
        tail: deque[bytes] = deque()
        size = 0
        with path.open("rb") as source:
            original = os.fstat(source.fileno())
            for raw in source:
                row = json.loads(raw)
                if not raw.endswith(b"\n") or not isinstance(row, dict):
                    raise ValueError("incomplete facts record")
                if "rollup" in row:
                    _fold(total, row)
                    continue
                tail.append(raw)
                size += len(raw)
                while size > limit:
                    oldest = tail.popleft()
                    size -= len(oldest)
                    _fold(total, json.loads(oldest))
        summary = _line(total)
        while tail and len(summary) + size > limit:
            oldest = tail.popleft()
            size -= len(oldest)
            _fold(total, json.loads(oldest))
            summary = _line(total)
        if total["rows"]:
            def still_current() -> None:
                current = path.stat()
                if (not os.path.samestat(original, current)
                        or (original.st_size, original.st_mtime_ns) != (current.st_size, current.st_mtime_ns)):
                    raise OSError("facts changed during compaction")

            still_current()
            atomic_write(path, summary + b"".join(tail), mode=original.st_mode & 0o777,
                         before_replace=still_current)


def _run_write_step(
    root: Path,
    fn: Callable[[Path], Any],
    write_gate: Callable[..., str] | None,
) -> bool:
    """Run one write step under ``write_gate`` (per item), retrying briefly on busy."""
    if write_gate is None:
        fn(root)
        return True
    deadline = time.monotonic() + BUSY_RETRY_BUDGET_S
    while True:
        status = write_gate(fn, blocking=False, expected_root=root)
        if status == "ran":
            return True
        if status == "stopped":
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(BUSY_RETRY_POLL_S)


def maintain(root: Path, *, write_gate: Callable[..., str] | None = None) -> None:
    settings = app_settings.load(root)
    limit = settings["storage.facts_detail_kib"] * 1024
    canonical_root = root.resolve()
    for _, _, folder in chatstore.iter_chats(root, has=FACTS_FILE, sort=False):
        path = folder / FACTS_FILE
        try:
            if path.resolve().is_relative_to(canonical_root):
                if not _run_write_step(root, lambda _r, p=path: compact_facts(p, limit), write_gate):
                    return
        except (OSError, ValueError, KeyError) as exc:
            log.warning("turn facts not compacted in %s: %s", folder, exc)
    _run_write_step(
        root,
        lambda active_root: usageinsights.prune(active_root, days=settings["storage.insights_days"], ref=usagelib.now()),
        write_gate,
    )
