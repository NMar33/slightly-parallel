"""Helper chats recorded before the hooks marked them — once, at start.

The hooks mark a helper chat (a codex exec, a Codex subagent, a claude -p)
in its meta.json since 2026-11-11 (hookshared.HELPER_KINDS). A chat
recorded before is marked here from the tool's own log: Codex's session
file's first line (``source``, ``originator``), the ``entrypoint`` of Claude
Code's transcript. OpenCode keeps no log this reads: its chats are left.

The parent: Codex's subagents name their parent thread. Any other old
helper has no environment to read any more; its parent is the Claude Code
or Codex chat of the same project (the same registered folder tree) that
was in a turn — from its prompt to its answer's end — when the helper's
first message came, and only when exactly one chat was (``helper_of_by:
"time"``). Two or none: no parent, never a guess.

Each chat once: meta.json ``helper_backfill`` says what was found
(``{"at", "result": "helper" | "not a helper" | "no log", "version"}``),
written with the helper fields under the lock the hook takes for meta.json,
only when meta.json is still the one read. A chat the hook marked already
is left. Nothing raises into the server; nothing is archived or deleted:
what the helpers' commands made before stays for the operator to decide.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from . import chatstore
from .file_safety import acquire_flock, atomic_write_json
from .hookshared import (
    antigravity_transcript_parent, claude_entrypoint, claude_helper_kind,
    codex_helper_kind, codex_home, codex_session_meta, session_key,
)
from .sessions import parse_chat
from .usagebackfill import _tool_of, find_transcript

log = logging.getLogger("sp.helperbackfill")

MARKER = "helper_backfill"
BUSY_RETRY_BUDGET_S = 60.0
BUSY_RETRY_POLL_S = 0.1
VERSION = 2
#: An answer with no recorded end is taken to run until the next prompt, or
#: this long after its own (the last turn of a chat).
OPEN_TURN = timedelta(minutes=30)


def _read_meta(folder: Path) -> Any:
    return json.loads((folder / "meta.json").read_text(encoding="utf-8"))


def _windows(folder: Path) -> list[tuple[datetime, datetime]]:
    """When a chat was in a turn: each prompt to its answer's end (the hook's
    stamp), else to the next prompt, at most OPEN_TURN."""
    from . import turntimes
    turns, _n = parse_chat(folder / "chat.md")
    known = turntimes.times(folder)
    out = []
    for i, t in enumerate(turns):
        nxt = turns[i + 1].at if i + 1 < len(turns) else None
        got = known.get(t.number)
        end = got.end if got is not None and got.end is not None else min(nxt or t.at + OPEN_TURN, t.at + OPEN_TURN)
        out.append((t.at, max(end, t.at)))
    return out


def _first_at(folder: Path) -> datetime | None:
    turns, _n = parse_chat(folder / "chat.md")
    return turns[0].at if turns else None


def _find_antigravity_transcript(meta: dict[str, Any], roots: tuple[Path, ...]) -> Path | None:
    ref = str(meta.get("session_ref") or "").strip()
    if not ref:
        return None
    try:
        cid = str(UUID(ref))
    except ValueError:
        return None
    for root in roots:
        log_dir = root / "brain" / cid / ".system_generated" / "logs"
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            hit = log_dir / name
            if hit.is_file():
                return hit
    return None


def signal(meta: dict[str, Any], agent_id: str, claude_root: Path, codex_dir: Path,
           project_path: str = "", antigravity_roots: tuple[Path, ...] | None = None) -> tuple[str, str, str]:
    """(result, helper kind, the parent session a Codex or Antigravity subagent
    names) from the chat's own log."""
    tool = _tool_of(meta, agent_id)
    if tool == "antigravity":
        roots = antigravity_roots if antigravity_roots is not None else (
            Path.home() / ".gemini" / "antigravity-cli",
            Path.home() / ".gemini" / "antigravity-ide",
        )
        log_path = _find_antigravity_transcript(meta, roots)
        if log_path is None:
            return "no log", "", ""
        parent = antigravity_transcript_parent(log_path, str(meta.get("session_ref") or ""))
        return ("helper", "antigravity-subagent", parent) if parent else ("not a helper", "", "")
    if tool not in ("claude-code", "codex"):
        return "no log", "", ""
    log_path = find_transcript(meta, tool, claude_root, codex_dir, project_path)
    if log_path is None:
        return "no log", "", ""
    if tool == "codex":
        kind, parent = codex_helper_kind(codex_session_meta(log_path))
    else:
        kind, parent = claude_helper_kind(claude_entrypoint(log_path)), ""
    return ("helper" if kind else "not a helper"), kind, parent


def _parent_by_time(helper: Path, others: dict[Path, list[tuple[datetime, datetime]]]) -> str:
    at = _first_at(helper)
    if at is None:
        return ""
    hits = [f.name for f, wins in others.items() if f != helper and any(a <= at <= b for a, b in wins)]
    return hits[0] if len(hits) == 1 else ""


def _mark(folder: Path, value: dict[str, Any], helper: dict[str, Any], used: dict[str, Any]) -> bool:
    """Write the marker and the helper fields only when meta.json is still
    the one read (``used``); False, nothing written, when it changed."""
    meta_path = folder / "meta.json"
    with acquire_flock(meta_path.with_name("meta.json.lock")):
        meta = _read_meta(folder)
        if meta != used:
            return False
        meta.update(helper)
        meta[MARKER] = value
        atomic_write_json(meta_path, meta)
    return True


def backfill(data_root: Path, claude_root: Path | None = None, codex_dir: Path | None = None,
             antigravity_roots: tuple[Path, ...] | None = None, *, write_gate: Any = None) -> dict[str, int]:
    """Mark every old helper chat of every project. Answers {result: chats}
    of this run, and ``parent`` (how many got a parent)."""
    from .csvio import read_rows
    data_root = Path(data_root)
    claude_root = claude_root or Path.home() / ".claude" / "projects"
    codex_dir = codex_dir or codex_home()
    paths = {str(r.get("project") or "").strip(): str(r.get("path") or "").strip()
             for r in read_rows(data_root / "integrations.csv")}
    counts: dict[str, int] = {}
    projects = data_root / "projects"
    try:
        codes = sorted(p.name for p in projects.iterdir() if p.is_dir() and not p.is_symlink()) if projects.is_dir() else []
    except OSError:
        codes = []
    deferred: list[tuple[str, Path, dict[str, Any], dict[str, Any], dict[str, Any], str]] = []

    def _apply_one(code: str, folder: Path, marker: dict[str, Any], helper: dict[str, Any],
                   meta: dict[str, Any], result: str) -> str:
        marked = False

        def do_write(_active_root: Path) -> None:
            nonlocal marked
            marked = _mark(folder, marker, helper, meta)

        try:
            if write_gate is None:
                do_write(data_root)
                status = "ran"
            else:
                status = write_gate(do_write, blocking=False, expected_root=data_root)
        except Exception:  # noqa: BLE001
            log.exception("helper backfill: %s/%s not marked", code, folder.name)
            return "ran"
        if status == "ran" and marked:
            counts[result] = counts.get(result, 0) + 1
            if helper.get("helper_of"):
                counts["parent"] = counts.get("parent", 0) + 1
        return status

    for code in codes:
        try:
            folders = chatstore.folders_in(chatstore.chats_root(data_root, code), skip_symlinks=True)
        except OSError:
            continue
        found: list[tuple[Path, dict[str, Any], str, str, str]] = []
        kinds: dict[Path, bool] = {}
        for folder in folders:
            try:
                meta = _read_meta(folder)
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            kinds[folder] = bool(meta.get("helper"))
            marker_val = meta.get(MARKER)
            done_ver = marker_val.get("version") if isinstance(marker_val, dict) else 0
            needed = VERSION if _tool_of(meta, folder.name) == "antigravity" else 1
            if meta.get("helper") or (isinstance(done_ver, int) and done_ver >= needed):
                continue
            try:
                result, kind, parent_thread = signal(
                    meta, folder.name, claude_root, codex_dir, paths.get(code, ""),
                    antigravity_roots=antigravity_roots,
                )
            except Exception:  # noqa: BLE001 — one chat never stops the rest
                log.exception("helper backfill: %s/%s not read", code, folder.name)
                continue
            kinds[folder] = bool(kind)
            found.append((folder, meta, result, kind, parent_thread))
        # Only an unmarked helper without a recorded parent needs the
        # project's chat histories. In particular, a second start needs none.
        windows: dict[Path, list[tuple[datetime, datetime]]] = {}
        if any(kind and not parent_thread for _, _, _, kind, parent_thread in found):
            for folder, is_helper in kinds.items():
                if not is_helper:
                    try:
                        windows[folder] = _windows(folder)
                    except Exception:  # noqa: BLE001
                        continue
        for folder, meta, result, kind, parent_thread in found:
            helper: dict[str, Any] = {}
            if kind:
                if parent_thread:
                    if kind == "antigravity-subagent":
                        parent, by = f"ag-{parent_thread[:8]}", "session"
                    else:
                        parent, by = f"codex-{session_key('codex', parent_thread)}", "session"
                else:
                    parent = _parent_by_time(folder, windows)
                    by = "time" if parent else ""
                helper = {"helper": True, "helper_kind": kind, "helper_of": parent}
                if by:
                    helper["helper_of_by"] = by
                if meta.get("terminal"):
                    helper["terminal"] = ""
            marker = {"at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "result": result, "version": VERSION}
            status = _apply_one(code, folder, marker, helper, meta, result)
            if status == "stopped":
                return counts
            if status == "busy":
                deferred.append((code, folder, marker, helper, meta, result))
    deadline = time.monotonic() + BUSY_RETRY_BUDGET_S
    while deferred and time.monotonic() < deadline:
        time.sleep(BUSY_RETRY_POLL_S)
        still_busy: list[tuple[str, Path, dict[str, Any], dict[str, Any], dict[str, Any], str]] = []
        for item in deferred:
            status = _apply_one(*item)
            if status == "stopped":
                return counts
            if status == "busy":
                still_busy.append(item)
        deferred = still_busy
    return counts


def run_once(data_root: Path, *, write_gate: Any = None) -> None:
    """The server's start (the thread of the other backfills): never raises."""
    try:
        t = time.monotonic()
        got = backfill(Path(data_root), write_gate=write_gate)
        if got:
            log.info("helper backfill (%.1f s): %s", time.monotonic() - t,
                     ", ".join(f"{k} {v}" for k, v in sorted(got.items())))
    except Exception:  # noqa: BLE001 — an unmarked helper shows on the board as a chat
        log.exception("helpers not backfilled")


__all__ = ["backfill", "run_once", "signal", "MARKER", "VERSION"]
