"""Is capture working? — the watchdog behind the top bar's warning.

Capture fails in two ways, and neither says much on its own:

- **loudly**: the hook runs and throws. It prints the failure into the
  agent's chat and exits 0 (a session must never break), and records it in
  ``<data root>/.capture/errors.jsonl`` (scripts/hooks/capture.py
  ``record_failure``). Here: every error of the last day.
- **silently**: the hook never runs — not installed in that folder, Python
  missing, a path moved. Nothing is written anywhere. Claude Code keeps its
  own log of every session in ``~/.claude/projects/<folder>/<session>.jsonl``;
  for each project folder registered in Setup, a session whose last message
  from the person is newer than Slightly Parallel's last captured turn of that session
  (or that Slightly Parallel never saw at all) is a turn that was not recorded.

Only sessions active in the last hour are judged, and only the person's own
messages count — a turn that runs for an hour is not a gap. Read-only: the
home folder is read, never written; tests pass their own ``claude_root``.

**Lost** (``lost``): a session of the last week, in a registered folder,
after its integration, with a message from the person, that Slightly
Parallel never recorded at all — Claude Code's log as above, Codex's in
``~/.codex/sessions/<y>/<m>/<d>/rollout-*.jsonl`` (its first line names the
session and the folder it ran in). A missed turn is gone from the top bar an
hour later; a lost session stays until the operator connects the tool or
says it is not needed (``.capture/ignored.json``, project:tool).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import chatstore
from .csvio import read_rows
from .db import ViewStore
from .hookshared import codex_home, is_claude_transcript_prompt, prompt_record, session_key, tool_wrote

ERRORS = Path(".capture") / "errors.jsonl"
IGNORED = Path(".capture") / "ignored.json"
WEEK_SECONDS = 7 * 86400       # how far back a session never recorded is looked for
ACTIVE_SECONDS = 3600          # a session untouched this long is not judged
GRACE_SECONDS = 120            # a prompt this much newer than the capture is a missed turn
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def folder_slug(path: str) -> str:
    """Claude Code's name for a working folder: every other character a dash."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _utc(ts: str) -> float | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def _local(ts: str) -> float | None:
    """A captured time: local, without a zone."""
    try:
        d = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None
    return d.timestamp() if d.tzinfo is None else d.astimezone(timezone.utc).timestamp()


def last_prompt(transcript: Path, tail_bytes: int = 400_000) -> float | None:
    """When the person last wrote in this session, from the end of its log."""
    try:
        with open(transcript, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            # At the newline only: str.splitlines also splits at U+2028
            # and \x85, which a JSON string may hold unescaped.
            lines = fh.read().decode("utf-8", "replace").split("\n")
    except OSError:
        return None
    for line in reversed(lines):
        squeezed = line.replace(" ", "")
        # A message typed while the agent worked is a queued_command
        # attachment, not a "user" record (hookshared.queued_prompt).
        if '"type":"user"' not in squeezed and "queued_command" not in squeezed:
            continue
        try:
            rec = prompt_record(json.loads(line))
        except ValueError:
            continue
        if rec is None or tool_wrote(rec) or rec.get("isSidechain") or rec.get("forkedFrom"):
            continue
        msg = rec.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            text = " ".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
        else:
            text = str(content or "")
        if not is_claude_transcript_prompt(rec, text):
            continue
        return _utc(str(rec.get("timestamp") or ""))
    return None


def errors_since(data_root: Path, since: float) -> list[dict[str, Any]]:
    path = Path(data_root) / ERRORS
    out: list[dict[str, Any]] = []
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return out
    with fh:
        for line in fh:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue  # valid JSON, not a record: a hand edit or a torn line
            at = _local(str(e.get("at") or ""))
            if at is not None and at >= since:
                e.pop("text", None)     # a turn that is in no chat: it stays in the file, no page shows it
                out.append({**e, "ts": at})
    return out


def ignored(data_root: Path) -> set[str]:
    """The project:tool pairs the operator said need no recording."""
    try:
        got = json.loads((Path(data_root) / IGNORED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(x) for x in got} if isinstance(got, list) else set()


def set_ignored(data_root: Path, project: str, tool: str, on: bool) -> set[str]:
    from .file_safety import atomic_write
    pairs = ignored(data_root)
    key = f"{project}:{tool}"
    (pairs.add if on else pairs.discard)(key)
    path = Path(data_root) / IGNORED
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(sorted(pairs)))
    _cache.clear()
    return pairs


def _since(created_date: str) -> float:
    """The start of an integration's day, from its YYMM-DD; 0 when unreadable."""
    m = re.fullmatch(r"(\d\d)(\d\d)-(\d\d)", created_date.strip())
    if not m:
        return 0.0
    try:
        return datetime(2000 + int(m[1]), int(m[2]), int(m[3])).timestamp()
    except ValueError:
        return 0.0


def _codex_prompt(rollout: Path, tail_bytes: int = 400_000) -> float | None:
    """When the person last wrote in a Codex session: its last user message
    that is not the context Codex adds itself (those start with '<')."""
    try:
        with open(rollout, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            # At the newline only: str.splitlines also splits at U+2028
            # and \x85, which a JSON string may hold unescaped.
            lines = fh.read().decode("utf-8", "replace").split("\n")
    except OSError:
        return None
    for line in reversed(lines):
        if '"role":"user"' not in line.replace(" ", ""):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        pl = rec.get("payload") if isinstance(rec, dict) else None
        if not isinstance(pl, dict) or pl.get("type") != "message" or pl.get("role") != "user":
            continue
        text = " ".join(str(c.get("text") or "") for c in pl.get("content") or [] if isinstance(c, dict))
        # What Codex adds itself: context in tags, and the AGENTS.md it read.
        if not text.strip() or text.lstrip().startswith(("<", "# AGENTS.md instructions")):
            continue
        return _utc(str(rec.get("timestamp") or ""))
    return None


_codex_rollout_lock = threading.Lock()
_codex_rollout_cache: tuple[Path | None, dict[Path, tuple[tuple[int, ...], tuple[str, str] | None]]] = (None, {})


def _recent_rollouts(root: Path, since: float) -> Iterator[tuple[Path, os.stat_result]]:
    # Codex appends resumes to the original date folder. Check mtime before
    # constructing a path or opening a rollout, including under old dates.
    for day in root.glob("*/*/*"):
        try:
            with os.scandir(day) as entries:
                for entry in entries:
                    if not entry.name.startswith("rollout-") or not entry.name.endswith(".jsonl"):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    if st.st_mtime >= since:
                        yield day / entry.name, st
        except OSError:
            continue


def _codex_rollout_header(rollout: Path) -> tuple[str, str] | None:
    try:
        with open(rollout, encoding="utf-8", errors="replace") as fh:
            first = json.loads(fh.readline() or "{}")
    except ValueError:
        return None
    pl = first.get("payload") if isinstance(first, dict) else None
    if (not isinstance(pl, dict) or not pl.get("id") or not pl.get("cwd")
            or pl.get("thread_source", "user") != "user"):
        return None
    return str(pl["id"]), str(pl["cwd"])


def codex_sessions(root: Path, since: float) -> list[dict[str, Any]]:
    """Codex sessions touched since ``since``, including resumed old rollouts."""
    global _codex_rollout_cache
    out = []
    with _codex_rollout_lock:
        cached_root, cache = _codex_rollout_cache
        if cached_root != root:
            cache = {}
        next_cache = {}
        for rollout, st in sorted(_recent_rollouts(root, since)):
            stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            cached = cache.get(rollout)
            try:
                header = cached[1] if cached is not None and cached[0] == stamp else _codex_rollout_header(rollout)
            except OSError:
                continue
            next_cache[rollout] = (stamp, header)
            if header is not None:
                session, cwd = header
                out.append({"session": session, "cwd": cwd, "rollout": rollout})
        _codex_rollout_cache = (root, next_cache)
    return out


def _norm(path: str) -> str:
    """A folder as one string to compare: resolved, case folded where the system folds it."""
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (OSError, ValueError):
        return os.path.normcase(path.rstrip("/\\"))


def _owner(cwd: str, folders: list[tuple[int, str]]) -> int:
    """The registered row (its index) whose folder holds cwd, the longest
    folder winning and the first on a tie — as the hook decides; -1 if none.
    Every row counts, so a project in two folders owns the sessions of both."""
    c = _norm(cwd)
    best, size = -1, -1
    for i, folder in folders:
        if (c == folder or c.startswith(folder.rstrip(os.sep) + os.sep)) and len(folder) > size:
            best, size = i, len(folder)
    return best


#: The file each tool's capture lives in, in a project folder: once it is
#: written, only sessions after it count as lost — older ones were before the fix.
_WIRED = {"claude": Path(".claude") / "settings.local.json", "codex": Path(".codex") / "hooks.json"}


def _wired_at(path: str, tool: str) -> float:
    try:
        return (Path(path) / _WIRED[tool]).stat().st_mtime
    except OSError:
        return 0.0


def unrecorded(store: ViewStore, claude_root: Path, codex_root: Path, now: float) -> list[dict[str, Any]]:
    """Every session of the last week, in an integrated folder, after its
    integration, with a message from the person, that nothing recorded: one
    row each — project, tool, session id, its log file, the folder it ran
    in, its last message, and whether it ran after the tool was wired there
    (``after_wiring``; before it, the session was lost for want of a hook)."""
    since = now - WEEK_SECONDS
    codex = codex_sessions(codex_root, since) if codex_root.is_dir() else []
    rows_ = [r for r in read_rows(store.data_root / "integrations.csv") if r.get("project") and r.get("path")]
    folders = [(i, _norm(str(r["path"]))) for i, r in enumerate(rows_)]
    owners = [_owner(c["cwd"], folders) for c in codex]
    out: list[dict[str, Any]] = []
    for i, row in enumerate(rows_):
        code, path = str(row.get("project") or ""), str(row.get("path") or "").rstrip("/\\")
        base = max(since, _since(str(row.get("created_date") or "")))
        wired = {tool: _wired_at(path, tool) for tool in _WIRED}
        folder = claude_root / folder_slug(path)
        for transcript in folder.glob("*.jsonl") if folder.is_dir() else []:
            try:
                if transcript.stat().st_mtime < base:
                    continue
            except OSError:
                continue
            if (chatstore.folder(store.data_root, code, f"cc-{transcript.stem[:8]}") / "meta.json").exists():
                continue
            at = last_prompt(transcript)
            if at is not None and at >= base:
                out.append({"project": code, "tool": "claude", "session": transcript.stem, "file": transcript,
                            "cwd": path, "last_at": at, "wired": wired["claude"] > 0, "after_wiring": at >= wired["claude"] > 0})
        for c, owner in zip(codex, owners):
            if owner != i:
                continue
            # Recorded under its name now, or under the first 8 characters of
            # its id as it was before 17 October 2026.
            names = (f"codex-{session_key('codex', c['session'])}", f"codex-{c['session'][:8]}")
            if any((chatstore.folder(store.data_root, code, n) / "meta.json").exists() for n in names):
                continue
            at = _codex_prompt(c["rollout"])
            if at is not None and at >= base:
                out.append({"project": code, "tool": "codex", "session": c["session"], "file": c["rollout"],
                            "cwd": c["cwd"], "last_at": at, "wired": wired["codex"] > 0, "after_wiring": at >= wired["codex"] > 0})
    return out


def lost(store: ViewStore, claude_root: Path, codex_root: Path, now: float) -> list[dict[str, Any]]:
    """Per project and tool: the sessions nothing recorded. ``sessions``
    counts what warns (all of them while the tool is not wired there; once
    it is, only those after); ``earlier`` the ones before the wiring, which
    no longer warn but can still be imported."""
    skip = ignored(store.data_root)
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for r in unrecorded(store, claude_root, codex_root, now):
        g = groups.setdefault((r["project"], r["tool"]), {"project": r["project"], "tool": r["tool"], "sessions": 0,
                                                          "earlier": 0, "last_at": 0.0,
                                                          "ignored": f"{r['project']}:{r['tool']}" in skip})
        g["sessions" if r["after_wiring"] or not r["wired"] else "earlier"] += 1
        g["last_at"] = max(g["last_at"], r["last_at"])
    return list(groups.values())


def check(store: ViewStore, claude_root: Path | None = None, now: float | None = None,
          codex_root: Path | None = None) -> dict[str, Any]:
    """Every capture problem now: turns not recorded, hook errors of the last day."""
    now = now or time.time()
    key = f"{store.data_root}|{claude_root}"
    hit = _cache.get(key)
    if hit and now - hit[0] < 30 and claude_root is None:
        return hit[1]
    root = claude_root or Path.home() / ".claude" / "projects"
    missed: list[dict[str, Any]] = []
    watched = 0
    skip = ignored(store.data_root)
    for row in read_rows(store.data_root / "integrations.csv"):
        code, path = str(row.get("project") or ""), str(row.get("path") or "").rstrip("/\\")
        if not code or not path or f"{code}:claude" in skip:
            continue
        folder = root / folder_slug(path)
        if not folder.is_dir():
            continue
        for transcript in folder.glob("*.jsonl"):
            try:
                if now - transcript.stat().st_mtime > ACTIVE_SECONDS:
                    continue
            except OSError:
                continue
            watched += 1
            prompt = last_prompt(transcript)
            if prompt is None or now - prompt > ACTIVE_SECONDS:
                continue
            session = transcript.stem
            meta = chatstore.folder(store.data_root, code, f"cc-{session[:8]}") / "meta.json"
            captured: float | None = None
            try:
                m = json.loads(meta.read_text(encoding="utf-8"))
                captured = _local(str(m.get("last_active") or "")) if isinstance(m, dict) else None
            except (OSError, ValueError):
                captured = None
            if captured is None or prompt - captured > GRACE_SECONDS:
                missed.append({
                    "project": code, "session": session, "agent_id": f"cc-{session[:8]}",
                    "prompt_at": prompt, "captured_at": captured,
                    "why": "this session was never captured" if captured is None
                           else "its latest messages were not captured",
                })
    errors = errors_since(store.data_root, now - 86400)
    # A test passes its own Claude root and no Codex one: then there is none.
    croot = codex_root or (codex_home() / "sessions" if claude_root is None else root / "__no_codex__")
    gone = lost(store, root, croot, now)
    out = {"ok": not missed and not errors and not any(g["sessions"] and not g["ignored"] for g in gone),
           "missed": missed, "lost": gone, "errors": errors[-50:],
           "errors_n": len(errors), "watched": watched, "at": now}
    if claude_root is None:
        _cache[key] = (now, out)
    return out
