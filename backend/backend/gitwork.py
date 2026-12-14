"""What a turn changed — commits attributed to the turns they landed in.

The chat log says what was asked and what was answered; git says what
actually changed. This joins them, per turn: each chat's ``meta.json``
carries the ``cwd`` the agent ran in, that folder's repository is read once
per HEAD, and a commit belongs to the turn whose window contains it — from
that turn's start until the next turn's, the last turn stretching a little
past the session's end, because the commit usually lands after the reply
that describes it.

Two sources, one shape. When the capture hook stamped the turn
(``work.jsonl`` beside ``chat.md``: HEAD, the commits since the previous
stamp, the uncommitted change), the turn's commits are exact — by ancestry,
whoever else was committing — and its uncommitted edits are visible. When
it did not (chats captured before the stamp existed), commits are attributed
by clock inside the repository: exact when one agent works a repo,
approximate when several do at once. A turn says which it was.
"""

from __future__ import annotations

import json
import os as _os
import re as _re
import subprocess
import sys as _sys
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from . import chatstore
from .csvio import as_int
from .file_safety import given_path
from .hookshared import git_read as git
from .hookshared import GIT_CANCEL_POLL_INTERVAL_S, git_worktree, numstat_path
from .setup_work import is_setup_artifact
from .task_refs import task_ids

# How long after the last turn a commit still counts as that turn's. The
# reply that says "committed" is written before the commit exists.
TAIL = timedelta(minutes=45)

# How far back a repo is read. A chat older than this still renders; its
# turns simply carry no work, and the number is one line to change.
HORIZON_DAYS = 120

# The trailers a commit carries: the Claude-Session one, and the two the
# contract asks agents to write — ``Task: tk_…`` (one line per task) and
# ``Agent: <agent_id>``. Each comes out on one line, comma-separated.
# Then the subject and the raw message: git reads trailers from the last
# paragraph only, so a ``Co-Authored-By:`` paragraph after the Task lines
# hid them (tk_035f5b19); see _block_trailers.
#
# Every field is cut by NUL, which no commit, author name or trailer can
# hold — so no byte a message carries can move a boundary. A commit is
# exactly _FIELD_COUNT fields: the nine below and the numstat text after them.
_FORMAT = ("%x00%H%x00%aI%x00%cI%x00%an%x00%(trailers:key=Claude-Session,valueonly,separator=%x2C)"
           "%x00%(trailers:key=Task,valueonly,separator=%x2C)%x00%(trailers:key=Agent,valueonly,separator=%x2C)"
           "%x00%s%x00%B%x00")
_FIELD_COUNT = 10
_FULL_SHA_RE = _re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


@dataclass
class Commit:
    sha: str
    at: datetime                      # local, naive — comparable to turn stamps
    author: str
    subject: str
    session: str                      # the Claude-Session trailer, if any
    files: list[tuple[str, int, int]] = field(default_factory=list)  # path, +, −
    tasks: list[str] = field(default_factory=list)   # its ``Task:`` lines: the agent's word on what it is for
    agent: str = ""                                   # its ``Agent:`` line: the chat that made it

    # When the commit object was made (the committer date): a cherry-pick,
    # rebase or amend keeps the old author date in ``at``.
    made: datetime | None = None
    made_epoch: float | None = None

    @property
    def add(self) -> int:
        return sum(a for _, a, _ in self.files)

    @property
    def dele(self) -> int:
        return sum(d for _, _, d in self.files)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sha": self.sha[:7], "at": self.at.strftime("%Y-%m-%dT%H:%M:%S"),
            "author": self.author, "subject": self.subject,
            "files": [{"path": p, "add": a, "del": d} for p, a, d in self.files],
            "files_n": len(self.files), "add": self.add, "del": self.dele,
            "tasks": list(self.tasks), "agent": self.agent,
        }


# ---------------------------------------------------------------------------
# Repositories
# ---------------------------------------------------------------------------

_repo_of_chat: dict[str, Path | None] = {}
# chat → when "no repository" was found. Kept for a while, not for good: a
# git that timed out once on a busy disk, or a `git init` after the chat
# began, left the chat with no commits until the server restarted.
_no_repo_at: dict[str, float] = {}
NO_REPO_RETRY_S = 300.0
class _CachedHistory(NamedTuple):
    sha: str
    commits: list[Commit]
    day: str
    expires: float


# (repo, horizon) → last confirmed log.
_log_cache: dict[tuple[Path, int], _CachedHistory] = {}
_History = tuple[list[Commit], bool]
_HistoryKey = tuple[Path, int, str]
_pending_logs: dict[_HistoryKey, Future[_History]] = {}
_warming_logs: dict[Path, threading.Event] = {}
_discovering_logs: set[threading.Event] = set()
_WARM_HISTORY_TIMEOUT_S = 30
_WARM_HISTORY_BACKOFF_S = 2
_log_lock = threading.Lock()


@dataclass
class _HistoryRequest:
    heads: dict[Path, str] = field(default_factory=dict)
    unborn: dict[Path, bool] = field(default_factory=dict)
    logs: dict[_HistoryKey, Future[_History]] = field(default_factory=dict)
    repositories: dict[Path, tuple[Path | None, bool]] = field(default_factory=dict)
    directories: dict[Path, tuple[Path | None, bool]] = field(default_factory=dict)
    confirmed: dict[Path, tuple[str, int]] = field(default_factory=dict)
    complete: bool = True
    git_pending: bool = False


_history_request: ContextVar[_HistoryRequest | None] = ContextVar("git_history_request", default=None)


@contextmanager
def history_request():
    """One HEAD and one history result per repo and horizon for this read."""
    existing = _history_request.get()
    if existing is not None:
        yield existing
        return
    with _log_lock:
        request = _HistoryRequest(git_pending=bool(_discovering_logs))
    token = _history_request.set(request)
    try:
        yield request
    finally:
        _history_request.reset(token)


def history_dependencies() -> tuple[tuple[Path, str, int], ...]:
    request = _history_request.get()
    return tuple(sorted((repo, sha, n) for repo, (sha, n) in request.confirmed.items())) if request else ()


def history_without_repo() -> tuple[Path, ...]:
    request = _history_request.get()
    return tuple(sorted(chat for chat, result in request.repositories.items() if result == (None, True))) if request else ()


def history_warming() -> bool:
    request = _history_request.get()
    with _log_lock:
        return request is not None and not request.complete and (request.git_pending or bool(_discovering_logs))


def history_complete() -> bool:
    request = _history_request.get()
    return request is None or request.complete


def mark_history_incomplete() -> None:
    request = _history_request.get()
    if request is not None:
        request.complete = False


def dir_repository(path: Path | None) -> tuple[Path | None, bool]:
    """Return the repository containing ``path`` and whether discovery is confirmed.

    ``(None, True)`` is a confirmed non-Git folder (or absent path);
    ``(None, False)`` means Git failed or timed out and must not be cached.
    """
    if path is None:
        return None, True
    request = _history_request.get()
    if request is not None and path in request.directories:
        return request.directories[path]
    try:
        if not path.is_dir():
            result: tuple[Path | None, bool] = (None, True)
        else:
            top = git_worktree(path)
            if top is None:
                result = (None, False)
            elif top:
                result = (Path(top), True)
            else:
                result = (None, True)
    except OSError:
        result = (None, False)
    if request is not None:
        request.directories[path] = result
        if not result[1]:
            request.complete = False
    return result


# work.jsonl path → (its time and size, its stamps); see read_stamps.
_WorkLog = tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]
_stamps_cache: dict[str, tuple[tuple[int, int], _WorkLog]] = {}


def repo_for_chat(chat_path: Path) -> Path | None:
    """The repository the agent ran in, from the capture's own cwd."""
    return chat_repository(chat_path)[0]


def chat_repository(chat_path: Path) -> tuple[Path | None, bool]:
    """Return the repository and whether its discovery is confirmed."""
    request = _history_request.get()
    if request is None:
        return _discover_repo(chat_path)
    if chat_path not in request.repositories:
        result = request.repositories.setdefault(chat_path, _discover_repo(chat_path))
        if not result[1]:
            request.complete = False
    return request.repositories[chat_path]


def _discover_repo(chat_path: Path) -> tuple[Path | None, bool]:
    key = str(chat_path)
    if key in _repo_of_chat:
        if _repo_of_chat[key] is not None or time.monotonic() - _no_repo_at.get(key, 0.0) < NO_REPO_RETRY_S:
            return _repo_of_chat[key], True
    repo = None
    try:
        meta = json.loads((chat_path.parent / "meta.json").read_text(encoding="utf-8"))
        cwd = given_path(meta.get("cwd")) if isinstance(meta, dict) else None
        if cwd is not None and cwd.is_dir():
            top = git_worktree(cwd)
            if top is None:
                return None, False
            if top:
                repo = Path(top)
    except (OSError, ValueError):
        return None, False
    _repo_of_chat[key] = repo
    if repo is None:
        _no_repo_at[key] = time.monotonic()
    return repo, True


def forget() -> None:
    """Drop every cache — for tests, and for a data root swap."""
    _repo_of_chat.clear()
    _no_repo_at.clear()
    with _log_lock:
        _log_cache.clear()
        for stop in _discovering_logs | set(_warming_logs.values()):
            stop.set()
    _metadata_logs.clear()
    _stamps_cache.clear()
    _owners_cache.clear()


def head(repo: Path) -> str:
    """HEAD's sha, read from the repository's own files when they say it
    plainly; git answers when they do not (a packed ref, a worktree).

    Every session's turns ask for it, and a process per ask made the whole
    history — 261 sessions — a three-second request.
    """
    dot = repo / ".git"
    try:
        if dot.is_dir():
            ref = (dot / "HEAD").read_text(encoding="utf-8").strip()
            if ref.startswith("ref: "):
                target = dot / ref[5:]
                if target.is_file():
                    sha = target.read_text(encoding="utf-8").strip()
                    if len(sha) in (40, 64):
                        return sha
            elif len(ref) in (40, 64):
                return ref
    except (OSError, UnicodeDecodeError):
        pass
    return (git(repo, "rev-parse", "HEAD") or "").strip()


def cached_history_count(repo: Path) -> int | None:
    """Number of commits in a previously read standard-horizon log."""
    # This optional telemetry must never wait for a history reader.
    cached = _log_cache.get((repo, HORIZON_DAYS))
    return len(cached[1]) if cached is not None else None


def _is_unborn_head(repo: Path) -> bool:
    """True when ``repo`` is a confirmed Git repository with no commits yet."""
    request = _history_request.get()
    if request is not None and repo in request.unborn:
        return request.unborn[repo]
    from .hookshared import GIT_READ_TIMEOUT_S, _git_run
    proc = _git_run(
        repo, ("rev-parse", "--verify", "HEAD"), GIT_READ_TIMEOUT_S,
        env={**_os.environ, "LC_ALL": "C"},
    )
    unborn = bool(proc is not None and proc.returncode == 128 and "Needed a single revision" in proc.stderr)
    if request is not None:
        request.unborn[repo] = unborn
    return unborn


def history_head(repo: Path) -> str:
    request = _history_request.get()
    if request is None:
        return head(repo)
    if repo not in request.heads:
        resolved = request.heads.setdefault(repo, head(repo))
        if not resolved and not _is_unborn_head(repo):
            request.complete = False
    return request.heads[repo]


def commits(repo: Path, since_days: int = HORIZON_DAYS, *,
            snapshot: dict[Path, list[Commit]] | None = None, retry_once: bool = False) -> list[Commit]:
    """Read history, recording only confirmed results in an optional board snapshot."""
    history, confirmed = commit_history(repo, since_days, retry_once=retry_once)
    if confirmed and snapshot is not None:
        snapshot[repo] = history
    return history


def _history_attempt(key: _HistoryKey, retry_once: bool) -> _History:
    result = _shared_history(key)
    if retry_once and not result[1] and key[2]:
        return _shared_history(key)
    return result


def commit_history(repo: Path, since_days: int = HORIZON_DAYS, *, sha: str | None = None,
                   retry_once: bool = False) -> _History:
    """Return the commits and whether they describe the requested HEAD.

    Board statistics can retry once before publishing the request's result.
    Other readers share the first attempt, including a temporary failure.
    """
    sha = history_head(repo) if sha is None else sha
    key = (repo, since_days, sha)
    request = _history_request.get()
    if request is None:
        return _history_attempt(key, retry_once)
    existing = request.logs.get(key)
    if existing is not None:
        return existing.result()
    pending: Future[_History] = Future()
    existing = request.logs.setdefault(key, pending)
    if existing is not pending:
        return existing.result()
    try:
        result = _history_attempt(key, retry_once)
    except BaseException as exc:
        request.complete = False
        pending.set_exception(exc)
        raise
    if not result[1]:
        request.complete = False
        if since_days == HORIZON_DAYS:
            # Startup may have reserved the repo while this foreground
            # attempt was still running.
            with _log_lock:
                request.git_pending |= bool(_discovering_logs) or repo in _warming_logs
    elif since_days == HORIZON_DAYS:
        request.confirmed[repo] = (sha, len(result[0]))
    pending.set_result(result)
    return result


_GIT_DAY_SECONDS = 24 * 60 * 60


def _git_now() -> int:
    fake = _os.environ.get("GIT_TEST_DATE_NOW", "")
    return int(fake) if fake.isascii() and fake.isdecimal() else int(time.time())


def _history_expiry(commits: list[Commit], days: int) -> float:
    return min(((c.made_epoch or 0) + days * _GIT_DAY_SECONDS for c in commits), default=float("inf"))


def history_cache_current(repo: Path, sha: str, count: int) -> bool:
    """Whether a conditional response can still use this confirmed history."""
    cached = _log_cache.get((repo, HORIZON_DAYS))
    return (cached is not None and cached.sha == sha and len(cached.commits) == count
            and _git_now() <= cached.expires)


def begin_history_discovery(stop: threading.Event) -> None:
    with _log_lock:
        _discovering_logs.add(stop)


def end_history_discovery(stop: threading.Event) -> None:
    with _log_lock:
        _discovering_logs.discard(stop)


def warm_histories(repos: list[Path], stop: threading.Event) -> bool:
    """Run the startup reads in order, then retry failures once after a delay."""
    with _log_lock:
        owned = [repo for repo in repos if repo not in _warming_logs]
        # The discovery signal passes directly to the reserved repo slots.
        _warming_logs.update((repo, stop) for repo in owned)
        _discovering_logs.discard(stop)
    retry: dict[Path, float] = {}
    complete = len(owned) == len(repos)
    try:
        for repo in owned:
            if stop.is_set():
                return False
            if _warm_history(repo, stop):
                with _log_lock:
                    del _warming_logs[repo]
            else:
                retry[repo] = time.monotonic() + _WARM_HISTORY_BACKOFF_S
        for repo, due in retry.items():
            if stop.wait(max(0.0, due - time.monotonic())):
                return False
            if not _warm_history(repo, stop):
                complete = False
            with _log_lock:
                del _warming_logs[repo]
        return complete
    finally:
        with _log_lock:
            for repo in owned:
                if _warming_logs.get(repo) is stop:
                    del _warming_logs[repo]


def _warm_history(repo: Path, stop: threading.Event) -> bool:
    key = (repo, HORIZON_DAYS)
    # A foreground read may already own this repo when startup discovers it.
    # The reserved startup slot prevents any new reads while we wait for that one.
    with _log_lock:
        pending = [future for request, future in _pending_logs.items() if request[:2] == key]
    for future in pending:
        while not future.done():
            if stop.wait(GIT_CANCEL_POLL_INTERVAL_S):
                return False
    if stop.is_set():
        return False
    sha = head(repo)
    if not sha:
        return False
    with _log_lock:
        cached = _log_cache.get(key)
        if cached is not None and cached.sha == sha and _git_now() <= cached.expires:
            return True
    commits = _log_commits(repo, f"--since={HORIZON_DAYS} days ago", sha, cancel=stop)
    if commits is None or stop.is_set() or head(repo) != sha:
        return False
    entry = _CachedHistory(sha, commits, datetime.now().date().isoformat(), _history_expiry(commits, HORIZON_DAYS))
    with _log_lock:
        if stop.is_set():
            return False
        _log_cache[key] = entry
    return True


def _shared_history(key: _HistoryKey) -> _History:
    repo, since_days, sha = key
    cache_key = (repo, since_days)
    if not sha and _is_unborn_head(repo):
        return [], True
    with _log_lock:
        cached = _log_cache.get(cache_key)
        if cached and cached.sha == sha and _git_now() <= cached.expires:
            return cached.commits, True
        # Discovery protects the cold history until the warm-up reserves each repo.
        if since_days == HORIZON_DAYS and (_discovering_logs or repo in _warming_logs):
            request = _history_request.get()
            if request is not None:
                request.git_pending = True
            return (cached.commits if cached else []), False
        if not sha:
            return (cached.commits if cached else []), False
        pending = _pending_logs.get(key)
        owner = pending is None
        if pending is None:
            pending = _pending_logs[key] = Future()
    if not owner:
        return pending.result()
    today = datetime.now().date().isoformat()
    try:
        result = _read_commits(repo, since_days, sha, today, cached)
        entry = _CachedHistory(sha, result[0], today, _history_expiry(result[0], since_days)) if result[1] else None
    except BaseException as exc:
        with _log_lock:
            del _pending_logs[key]
        pending.set_exception(exc)
        raise
    with _log_lock:
        if entry is not None and _log_cache.get(cache_key) is cached:
            _log_cache[cache_key] = entry
        del _pending_logs[key]
    pending.set_result(result)
    return result


def _read_commits(repo: Path, since_days: int, sha: str, today: str, cached: _CachedHistory | None) -> _History:
    """Reuse history only when it agrees with Git's date-limited walk."""
    if cached is None:
        full = _log_range(repo, since_days, sha)
        return ([], False) if full is None else (full, True)

    held = cached.commits
    if held and cached.sha != sha:
        # Git uses the current attributes even when diffing old commits.
        # Compare the tracked attribute files before reusing any numstat.
        attributes = git(repo, "diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r",
                         cached.sha, sha, "--", ".gitattributes", ":(glob)**/.gitattributes")
        if attributes is None:
            return held, False
        if attributes:
            full = _log_range(repo, since_days, sha)
            return (held, False) if full is None else (full, True)

    if (cached.sha != sha and cached.day == today and _git_now() <= cached.expires
            and held and held[0].sha == cached.sha):
        rev = f"{cached.sha}..{sha}"
        parents = git(repo, "rev-list", "--first-parent", "--parents", rev)
        if parents is None:
            return held, False
        extension = _linear_extension(parents, sha, cached.sha)
        if extension is not None:
            newer = _log_range(repo, since_days, rev)
            if newer is None:
                return held, False
            if ([commit.sha for commit in newer] == extension and _git_now() <= cached.expires
                    and _can_prepend(newer, held)):
                return newer + held, True
            full = _log_range(repo, since_days, sha)
            return (held, False) if full is None else (full, True)

    return _reuse_ordered_history(repo, since_days, sha, held)


def _linear_extension(parents: str, head: str, base: str) -> list[str] | None:
    """Prove every new commit has exactly one parent, ending at the cached HEAD."""
    expected = head
    commits: list[str] = []
    for line in parents.splitlines():
        parts = line.split()
        if len(parts) != 2 or parts[0] != expected:
            return None
        commits.append(expected)
        expected = parts[1]
    return commits if expected == base else None


# Leave room under the Windows command-line limit even for SHA-256 repositories.
_MAX_EXPLICIT_HISTORY_SHAS = 384


def _reuse_ordered_history(repo: Path, since_days: int, sha: str, held: list[Commit]) -> _History:
    # A merge can make an already reachable ancestor visible again by going
    # around a too-old commit. Ask Git for the actual walk and keep its order.
    raw = git(repo, "rev-list", f"--since={since_days} days ago", sha)
    if raw is None:
        return held, False
    order = raw.splitlines()
    by_sha = {commit.sha: commit for commit in held}
    missing = [commit for commit in order if commit not in by_sha]
    if len(missing) > _MAX_EXPLICIT_HISTORY_SHAS:
        full = _log_range(repo, since_days, sha)
        return (held, False) if full is None else (full, True)
    if missing:
        found = _log_commits(repo, "--no-walk=unsorted", *missing)
        if found is None:
            return held, False
        by_sha.update((commit.sha, commit) for commit in found)
        if any(commit not in by_sha for commit in missing):
            return held, False
    return [by_sha[commit] for commit in order], True


def _can_prepend(newer: list[Commit], held: list[Commit]) -> bool:
    if not newer or not held:
        return True
    newest_held = max(c.made_epoch or 0 for c in held)
    # Git can interleave the sides of a merge according to committer time.
    # At an equal timestamp we cannot assume which side Git visits first.
    return all(c.made_epoch is not None and c.made_epoch > newest_held and c.at >= held[0].at for c in newer)


def _log_range(repo: Path, since_days: int, rev: str) -> list[Commit] | None:
    return _log_commits(repo, f"--since={since_days} days ago", rev)


def _log_commits(repo: Path, *args: str, cancel: threading.Event | None = None) -> list[Commit] | None:
    command = ("log", "--date=iso-strict", "--numstat", f"--format={_FORMAT}", *args)
    raw = (git(repo, *command) if cancel is None
           else git(repo, *command, timeout=_WARM_HISTORY_TIMEOUT_S, cancel=cancel))
    return None if raw is None else _parse_log(raw)


# The tab dots need trailers and dates, without calculating file diffs.
_metadata_logs: dict[Path, tuple[str, str, list[Commit]]] = {}


def commit_metadata(repo: Path) -> list[Commit]:
    sha = head(repo)
    day = datetime.now().date().isoformat()
    cached = _metadata_logs.get(repo)
    if sha and cached and cached[:2] == (sha, day):
        return cached[2]
    raw = git(repo, "log", f"--since={HORIZON_DAYS} days ago", f"--format={_FORMAT}", sha or "HEAD")
    if raw is None:
        return cached[2] if cached else []
    entries = _parse_log(raw)
    _metadata_logs[repo] = sha, day, entries
    return entries


# A trailer-shaped line: ``Key: value``, the key as git spells one.
_TRAILER_LINE_RE = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:[ \t]*\S")


def _block_trailers(message: str) -> tuple[list[str], list[str]]:
    """The Task ids and Agent values of the trailer paragraphs *before* the
    last one, in message order — the last one git reads itself.

    The scan walks back from the end of the message over paragraphs whose
    every line is ``Key: value`` and stops at the first that is not (prose,
    a mixed paragraph) or at the subject's paragraph. So a ``Task:`` in the
    middle of the body never counts, and a message whose trailers sit in
    its last paragraph reads exactly as before.
    """
    text = message.replace("\r\n", "\n").replace("\r", "\n")
    paras = [p for p in _re.split(r"\n[ \t]*\n", text.strip("\n")) if p.strip()]
    block: list[list[str]] = []
    for para in reversed(paras[1:]):          # never the subject's paragraph
        lines = [ln.strip() for ln in para.split("\n") if ln.strip()]
        if not all(_TRAILER_LINE_RE.match(ln) for ln in lines):
            break
        block.append(lines)
    tasks: list[str] = []
    agents: list[str] = []
    for lines in reversed(block[1:]):          # block[0] is the last paragraph
        for ln in lines:
            key, _, value = ln.partition(":")
            if key.lower() == "task":
                tasks += task_ids(value)
            elif key.lower() == "agent" and value.strip():
                agents.append(value.strip())
    return tasks, agents


def _parse_log(raw: str) -> list[Commit]:
    out: list[Commit] = []
    tokens = raw.split("\x00")
    for i in range(1, len(tokens) - _FIELD_COUNT + 1, _FIELD_COUNT):
        parts = tokens[i:i + _FIELD_COUNT]
        sha, at_iso, made_iso, author, session = parts[0], parts[1], parts[2], parts[3], parts[4].strip()
        if not _FULL_SHA_RE.match(sha):
            break        # out of step: nothing after this can be read safely
        early_tasks, early_agents = _block_trailers(parts[8])
        tasks = list(dict.fromkeys([*early_tasks, *task_ids(parts[5])]))
        agent = (parts[6] if parts[6].strip() else ",".join(early_agents)).split(",")[0].strip()[:64]
        subject, body = parts[7], parts[9]
        try:
            at = datetime.fromisoformat(at_iso).astimezone().replace(tzinfo=None)
        except ValueError:
            continue
        try:
            committer_date = datetime.fromisoformat(made_iso).astimezone()
            made = committer_date.replace(tzinfo=None)
            made_epoch = committer_date.timestamp()
        except ValueError:
            made = at
            made_epoch = None
        files: list[tuple[str, int, int]] = []
        for line in body.split("\n"):
            cols = line.split("\t")
            if len(cols) != 3:
                continue
            a, d, path = cols
            files.append((numstat_path(path), int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0))
        out.append(Commit(sha=sha, at=at, author=author, subject=subject.strip(),
                          session=session, files=files, tasks=tasks, agent=agent, made=made, made_epoch=made_epoch))
    return out


# ---------------------------------------------------------------------------
# Attribution
# ---------------------------------------------------------------------------


def turn_stamps(created_date: str, turns: list[dict[str, Any]]) -> list[datetime | None]:
    """A turn's clock as a datetime, from the session's YYMM-DD and its HH:MM.

    A session that crosses midnight has later turns with earlier clocks; a
    turn whose time reads below the previous one is taken as the next day.
    """
    try:
        yy, mm, dd = int(created_date[:2]), int(created_date[2:4]), int(created_date[5:7])
        day = datetime(2000 + yy, mm, dd)
    except (ValueError, IndexError):
        return [None] * len(turns)
    out: list[datetime | None] = []
    prev: datetime | None = None
    for t in turns:
        try:
            hh, mi = str(t.get("at") or "").split(":")
            at = day.replace(hour=int(hh), minute=int(mi))
        except ValueError:
            out.append(None)
            continue
        if prev and at < prev:
            day = day + timedelta(days=1)
            at = at + timedelta(days=1)
        out.append(at)
        prev = at
    return out


def attribute(
    log: list[Commit], stamps: list[datetime | None], end: datetime | None,
) -> list[list[Commit]]:
    """Per turn, the commits that landed in its window, oldest first."""
    per: list[list[Commit]] = [[] for _ in stamps]
    if not log or not stamps:
        return per
    known = [(i, s) for i, s in enumerate(stamps) if s is not None]
    if not known:
        return per
    last_i, last_at = known[-1]
    close = (end if end and end > last_at else last_at) + TAIL
    for c in sorted(log, key=lambda c: c.at):
        if c.at < known[0][1] or c.at >= close:
            continue
        # The last known turn at or before the commit.
        owner = known[0][0]
        for i, s in known:
            if s <= c.at:
                owner = i
            else:
                break
        per[owner].append(c)
    return per


def read_stamps(chat_path: Path) -> dict[int, dict[str, Any]]:
    """The hook's per-turn stamps, by turn number. Absent file, no stamps.

    Parsed once per version of the file: every session of a chat asks for
    all of it, and a long chat's work.jsonl is megabytes. Read-only for the
    caller — the answer is the cached one.
    """
    return _read_work_log(chat_path)[0]


def _read_work_log(chat_path: Path) -> _WorkLog:
    """Keep latest stamps for commit readers and each edit-backed snapshot."""
    path = chat_path.parent / "work.jsonl"
    latest: dict[int, dict[str, Any]] = {}
    edits: list[dict[str, Any]] = []
    edited_turns: set[int] = set()
    try:
        st = path.stat()
        version = (st.st_mtime_ns, st.st_size)
        hit = _stamps_cache.get(str(path))
        if hit is not None and hit[0] == version:
            return hit[1]
        # On "\n" only, since a subject may contain U+2028.
        with open(path, encoding="utf-8", errors="replace", newline="\n") as fh:
            for line in fh:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("turn"), int):
                    turn = obj["turn"]
                    latest[turn] = obj
                    if isinstance(obj.get("dirty"), dict):
                        if obj.get("touched") or obj.get("dirty_changed"):
                            edited_turns.add(turn)
                        if turn in edited_turns:
                            # A later clean snapshot closes earlier edit evidence.
                            edits.append(obj)
    except OSError:
        return {}, []
    out = (latest, edits)
    _stamps_cache[str(path)] = (version, out)
    return out


class DirtyClaim(NamedTuple):
    """Evidence that one captured turn edited a still-dirty path."""
    chat: Path
    turn: int
    started: str
    ended: str
    head: str
    explicit: bool
    add: int
    deleted: int
    order: int


def dirty_claims(chat: Path, repo: Path, wanted: set[str] | None = None) -> dict[str, list[DirtyClaim]]:
    """Read evidence for exact repository paths, independent of commit attribution."""
    if wanted is not None and not wanted:
        return {}
    try:
        meta = json.loads((chat.parent / "meta.json").read_text(encoding="utf-8"))
        cwd = given_path(meta.get("cwd")) if isinstance(meta, dict) else None
    except (OSError, ValueError):
        return {}
    if cwd is None:
        return {}
    try:
        cwd = cwd.resolve()
    except (OSError, RuntimeError):
        return {}
    active: dict[int, dict[str, DirtyClaim]] = {}
    setup_artifacts: dict[str, bool] = {}
    for order, stamp in enumerate(_read_work_log(chat)[1]):
        turn = int(stamp["turn"])
        edits = active.setdefault(turn, {})
        dirty = stamp["dirty"]
        if (remaining := _complete_dirty_paths(stamp)) is not None:
            for path in edits.keys() - remaining:
                del edits[path]
        touched = {_repo_path(repo, cwd, name) for name in stamp.get("touched") or [] if isinstance(name, str)}
        changed = {name for name in stamp.get("dirty_changed") or [] if isinstance(name, str)}
        possible = touched | changed
        if wanted is not None:
            possible &= wanted
        for item in dirty.get("paths") or []:
            if not isinstance(item, dict) or (path := str(item.get("path") or "")) not in possible:
                continue
            if item.get("new"):
                if path not in setup_artifacts:
                    setup_artifacts[path] = is_setup_artifact(repo, path)
                if setup_artifacts[path]:
                    continue
            edits[path] = DirtyClaim(
                chat, turn, str(stamp.get("started") or ""), str(stamp.get("at") or ""),
                str(stamp.get("head") or ""), path in touched, as_int(item.get("add")),
                as_int(item.get("del")), order,
            )
    claims: dict[str, list[DirtyClaim]] = {}
    for edits in active.values():
        for path, claim in edits.items():
            claims.setdefault(path, []).append(claim)
    return claims


def _complete_dirty_paths(stamp: dict) -> set[str] | None:
    """A complete, later snapshot can establish that a path became clean."""
    dirty = stamp.get("dirty")
    if not isinstance(dirty, dict):
        return None
    paths = dirty.get("paths")
    count = dirty.get("files")
    if not isinstance(paths, list) or not isinstance(count, int) or count != len(paths):
        return None
    return {str(item.get("path") or "") for item in paths if isinstance(item, dict)}


def _repo_path(repo: Path, cwd: Path, name: str) -> str:
    if not name:
        return ""
    # A tool's relative paths are from the chat's cwd. A suffix match
    # invents evidence for a different file in another directory.
    try:
        path = Path(_os.path.abspath(cwd / name))
        return path.relative_to(repo).as_posix()
    except (OSError, ValueError):
        return ""


def same_uncommitted_work(a: DirtyClaim, b: DirtyClaim) -> bool:
    """Two claims can describe parts of the same uncommitted change."""
    if a.head and a.head == b.head:
        return True
    return bool(a.started and a.ended and b.started and b.ended
                and a.started <= b.ended and b.started <= a.ended)


def _path_matches(commit_path: str, touched: str) -> bool:
    """A repository path and a path a tool named, relative to the chat's
    folder (which may be a subfolder of the repository)."""
    t = touched.strip("/")
    return bool(t) and (commit_path == t or commit_path.endswith("/" + t))


class Claim(NamedTuple):
    """One chat's stamp that lists a commit: the chat, when the turn began and
    ended, the files its tools touched (None: not recorded), and its shell
    calls that may make a commit (None: the tool cannot tell)."""
    folder: str
    started: str
    at: str
    touched: list[str] | None
    calls: list[list[str]] | None


_owners_cache: dict[str, tuple[tuple, dict[str, list[Claim]]]] = {}
_owners_checked: dict[str, float] = {}
OWNERS_RECHECK_S = 2.0
# A commit made by a call: its time between the call's start and end, give or
# take this (the commit's time is whole seconds, the call's is not).
CALL_SLACK_S = 2
# A commit in a turn: between its start (a little earlier: the prompt hook
# runs after the agent may already have started) and its end.
TURN_SLACK_BEFORE_S = 60
TURN_SLACK_AFTER_S = 5


def _turn_starts(chat: Path) -> dict[int, str]:
    """Turn → when it began, from turns.jsonl (stamps written before they
    carried ``started``)."""
    out: dict[int, str] = {}
    try:
        with open(chat / "turns.jsonl", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and not r.get("ping") and isinstance(r.get("turn"), int) and r.get("start"):
                    # The first stamp of a turn is its start; a later one is
                    # the reply after the tool woke the agent (a continuation).
                    out.setdefault(r["turn"], str(r["start"]))
    except OSError:
        pass
    return out


def _stamp_files(chats: Path) -> tuple[list[Path], tuple]:
    """Every chat's work.jsonl of one project and the key that changes when
    any of them does (path, mtime, size)."""
    files = sorted(chats.glob("*/work.jsonl"))
    try:
        key = tuple((str(f), (st := f.stat()).st_mtime_ns, st.st_size) for f in files)
    except OSError:
        key = ()
    return files, key


def stamps_signature(chat_path: Path) -> str:
    """What ``_stamped_by`` reads for this chat's project: an answer built
    from a chat's work depends on the other chats' stamps too (a commit they
    claim is not this chat's), so its ETag carries this."""
    # The key of the snapshot the answer will read (read within the same
    # recheck window), not a fresher one: a tag over newer stamps than the
    # body would pin a stale body to it.
    _stamped_by(chat_path)
    hit = _owners_cache.get(str(chatstore.chats_root_of(chat_path.parent)))
    return repr(hit[0]) if hit is not None else ""


def _stamped_by(chat_path: Path) -> dict[str, list[Claim]]:
    """sha → every chat of the same project whose stamps list it. Read once
    per change of any work.jsonl in the project."""
    chats = chatstore.chats_root_of(chat_path.parent)
    # One pass over a task's sessions asks for every commit: the folder is
    # listed again only after OWNERS_RECHECK_S, not once per commit (a
    # thousand listings of a hundred chats made the cores' timeline slow).
    hit = _owners_cache.get(str(chats))
    now = time.monotonic()
    if hit is not None and now - _owners_checked.get(str(chats), 0.0) < OWNERS_RECHECK_S:
        return hit[1]
    _owners_checked[str(chats)] = now
    files, key = _stamp_files(chats)
    if hit is not None and hit[0] == key:
        return hit[1]
    out: dict[str, list[Claim]] = {}
    for f in files:
        starts: dict[int, str] | None = None
        for turn, st in read_stamps(f.parent / "chat.md").items():
            listed = [sha for sha in st.get("commits") or [] if isinstance(sha, str) and sha]
            if not listed:
                continue
            started = str(st.get("started") or "")
            if not started:
                if starts is None:
                    starts = _turn_starts(f.parent)
                started = starts.get(int(turn), "")
            touched = st.get("touched")
            calls = st.get("commit_calls")
            claim = Claim(f.parent.name, started, str(st.get("at") or ""),
                          touched if isinstance(touched, list) else None,
                          calls if isinstance(calls, list) else None)
            for sha in listed:
                out.setdefault(sha, []).append(claim)
    _owners_cache[str(chats)] = (key, out)
    return out


def _secs(stamp: str) -> float | None:
    try:
        return datetime.fromisoformat(str(stamp)[:19]).timestamp()
    except ValueError:
        return None


def maker_of(commit: "Commit", claims: list[Claim]) -> str | None:
    """The chat that made a commit several chats saw appear, or None when the
    evidence does not tell. Each test narrows the chats still in question;
    the first that leaves one decides:

    1. its shell call that may make a commit was running when the commit was
       made (Claude Code, Codex and OpenCode report these);
    2. its tools touched one of the commit's files;
    3. its turn was running when the commit was made.

    Measured on the operator's data (429 commits several chats saw): the
    call matched in every case it could be read; the files agreed with it
    38 times out of 38, the turn 222 times out of 232. The chat that stamped
    first, the rule before this one, was wrong in 60 of 375; it stays only
    for stamps from before the calls were recorded.
    """
    folders = list(dict.fromkeys(c.folder for c in claims))
    if len(folders) <= 1:
        return folders[0] if folders else None
    made = (commit.made or commit.at).timestamp()
    paths = [p for p, _a, _d in commit.files]

    def by_call(c: Claim) -> bool:
        for call in c.calls or []:
            a, b = (_secs(call[0]), _secs(call[1])) if len(call) == 2 else (None, None)
            if a is not None and b is not None and a - CALL_SLACK_S <= made <= b + CALL_SLACK_S:
                return True
        return False

    def by_files(c: Claim) -> bool:
        return bool(c.touched) and any(_path_matches(p, t) for p in paths for t in c.touched or [])

    def by_turn(c: Claim) -> bool:
        a, b = _secs(c.started), _secs(c.at)
        return a is not None and b is not None and a - TURN_SLACK_BEFORE_S <= made <= b + TURN_SLACK_AFTER_S

    left = folders
    for test in (by_call, by_files, by_turn):
        hits = [f for f in left if any(test(c) for c in claims if c.folder == f)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            left = hits
    # Stamps written before the calls were recorded cannot tell: the chat
    # still in question that stamped it first keeps it, as it always did (a
    # change of rule must not take history's commits away). A commit the
    # calls could have told about stays nobody's.
    if not any(c.calls is not None for c in claims):
        return min((c for c in claims if c.folder in left), key=lambda c: c.at or "9999").folder
    return None


def owns_commit(chat_path: Path, commit: "Commit", stamp: dict[str, Any]) -> bool:
    """Whether a commit listed in this chat's stamp was made by this chat.

    A stamp lists every commit HEAD gained during the turn, another agent's
    in the same repository too. A commit only this chat saw is its own. One
    several chats saw goes to the chat maker_of names; when the evidence
    does not tell, to none of them: the commit is then linked by hand
    (task_commits), never guessed.
    """
    me = chat_path.parent.name
    # Signed by its agent: the line says whose it is, nothing to guess.
    if commit.agent:
        return commit.agent == me
    claims = _stamped_by(chat_path).get(commit.sha, [])
    if not claims:
        return True
    return maker_of(commit, claims) == me


def session_work(
    chat_path: Path, created_date: str, end_time: str, turns: list[dict[str, Any]],
    *, history: list[Commit] | None = None,
) -> tuple[list[dict[str, Any] | None], dict[str, Any]]:
    """(per-turn work or None, session totals) for one session's turns.

    A stamped turn takes its commits from the stamp (exact) and carries its
    uncommitted change; an unstamped one falls back to the clock. Commits a
    stamp claimed are not offered to a clock-attributed turn as well.
    """
    repo = repo_for_chat(chat_path)
    empty = {"commits": 0, "files": 0, "add": 0, "del": 0}
    if repo is None or not turns:
        return [None] * len(turns), empty
    stamps = read_stamps(chat_path)
    turn_clock = turn_stamps(created_date, turns)
    end: datetime | None = None
    last = next((s for s in reversed(turn_clock) if s is not None), None)
    if last is not None:
        try:
            hh, mi = end_time.split(":")
            end = last.replace(hour=int(hh), minute=int(mi))
            if end < last:
                end = end + timedelta(days=1)
        except ValueError:
            end = None
    if history is None:
        log, confirmed = commit_history(repo)
        if not confirmed:
            log = []
    else:
        log = history
    by_sha = {c.sha: c for c in log}
    claimed: set[str] = set()
    exact: dict[int, list[Commit]] = {}
    for i, t in enumerate(turns):
        st = stamps.get(int(t.get("n") or 0))
        if st is None:
            continue
        listed = [by_sha[sha] for sha in st.get("commits") or [] if sha in by_sha]
        exact[i] = [c for c in listed if owns_commit(chat_path, c, st)]
        claimed.update(c.sha for c in listed)   # another chat's are not offered to the clock either
    # The clock places what no stamp of this chat listed — never a commit
    # signed by another agent, nor one another chat's stamp listed: those
    # are known to be someone else's (two agents in one repository).
    me = chat_path.parent.name
    elsewhere = {sha for sha, owners in _stamped_by(chat_path).items() if any(c.folder != me for c in owners)}
    per = attribute([c for c in log if c.sha not in claimed and c.sha not in elsewhere and not (c.agent and c.agent != me)],
                    turn_clock, end)
    for i, cs in exact.items():
        # The stamp is written when the answer ends and lists the commits
        # since the previous stamp. A commit no stamp claimed — made after
        # the chat's last answer, or in a turn that was never stamped — is
        # still placed by the clock: take the stamp's commits and whatever
        # else the clock puts in this turn's window. Replacing one with the
        # other used to drop every commit an agent made after its own stamp.
        known = {c.sha for c in cs}
        per[i] = cs + [c for c in per[i] if c.sha not in known]

    work: list[dict[str, Any] | None] = []
    total = dict(empty)
    seen: set[str] = set()
    setup_artifacts: dict[str, bool] = {}
    for i, cs in enumerate(per):
        st = stamps.get(int(turns[i].get("n") or 0))
        dirty = (st or {}).get("dirty") or {}
        uncommitted = None
        files_n = int(dirty.get("files") or 0)
        if st is not None and files_n > 0:
            paths = []
            add, deleted = int(dirty.get("add") or 0), int(dirty.get("del") or 0)
            for item in (dirty.get("paths") or [])[:200]:
                path = str(item.get("path") or "")
                new = bool(item.get("new"))
                if new and path not in setup_artifacts:
                    setup_artifacts[path] = is_setup_artifact(repo, path)
                if new and setup_artifacts[path]:
                    files_n -= 1
                    add -= int(item.get("add") or 0)
                    deleted -= int(item.get("del") or 0)
                    continue
                paths.append({"path": path, "add": int(item.get("add") or 0),
                              "del": int(item.get("del") or 0), "new": new})
            if files_n > 0:
                uncommitted = {"files_n": files_n, "add": max(0, add), "del": max(0, deleted), "paths": paths}
        if not cs and uncommitted is None:
            work.append(None)
            continue
        files = {p for c in cs for p, _, _ in c.files}
        work.append({
            "commits": [c.as_dict() for c in cs],
            "files_n": len(files),
            "add": sum(c.add for c in cs), "del": sum(c.dele for c in cs),
            "uncommitted": uncommitted,
            # Exact when the hook stamped the turn; by the clock otherwise.
            "exact": st is not None,
        })
        for c in cs:
            if c.sha not in seen:
                seen.add(c.sha)
                total["commits"] += 1
                total["add"] += c.add
                total["del"] += c.dele
    total["files"] = len({p for cs in per for c in cs for p, _, _ in c.files})
    return work, total


# ---------------------------------------------------------------------------
# The change itself — a diff, and a way to open the file
# ---------------------------------------------------------------------------

_SHA_RE = _re.compile(r"^[0-9a-f]{4,40}$")

#: A hash a reader may name: 7 to 40 hex digits, never an option or a ref name.
_ONE_SHA_RE = _re.compile(r"^[0-9a-f]{7,40}$")


def one_commit(repo: Path, sha: str) -> Commit | None:
    """One commit of ``repo`` by its hash (short or full), with its files.

    ``None`` when ``sha`` is not a hash, names no commit of this repository
    (a blob or tree id is no commit), or is a prefix of two. Whatever its
    age: the terminal names a hash it printed, not one inside the log's
    horizon.
    """
    if not _ONE_SHA_RE.match(sha or ""):
        return None
    full = (git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}") or "").strip()
    if not _SHA_RE.match(full) or not full.startswith(sha):
        return None
    got = _parse_log(git(repo, "log", "-1", "--date=iso-strict", "--numstat", f"--format={_FORMAT}", full) or "")
    return got[0] if got else None


def _inside(repo: Path, rel: str) -> Path | None:
    """The file's absolute path, refused if it escapes the repository."""
    if not rel or rel.startswith("/") or "\x00" in rel:
        return None
    full = (repo / rel).resolve()
    try:
        full.relative_to(repo.resolve())
    except ValueError:
        return None
    return full


def diff(repo: Path, sha: str | None, path: str | None) -> dict[str, Any] | None:
    """A unified diff: one commit's file, one whole commit, or the live tree.

    With ``sha`` the diff is what that commit did — to one ``path`` or to
    everything — and it is exact forever. Without ``sha`` it is the working
    tree against HEAD *right now*: the only diff an uncommitted edit can
    have, and stale the moment the file changes again, which the response
    says with ``live``.
    """
    args: list[str]
    if sha:
        if not _SHA_RE.match(sha):
            return None
        args = ["show", "--no-color", "--no-ext-diff", "--no-textconv", "--format=", sha]
    else:
        args = ["diff-index", "-p", "-M", "--no-color", "HEAD"]
    if path:
        full = _inside(repo, path)
        if full is None:
            return None
        args += ["--", path]
    text = git(repo, *args)
    if text is None:
        return None
    if not sha and path and not text.strip():
        # An untracked file has no diff against HEAD: the whole file is new.
        full = _inside(repo, path)
        if full is not None and full.is_file() and full.stat().st_size <= 1_000_000:
            try:
                body = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                body = ""
            lines = body.splitlines()
            text = (f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
                    + "".join(f"+{ln}\n" for ln in lines))
    return {"sha": (sha or "")[:7], "path": path or "", "live": not sha, "diff": text}


#: Files the desktop would run rather than show. An agent writes the files
#: of its repository, so one of these is shown in its folder, never opened.
#: Per desktop, because they differ: Linux opens a script in an editor,
#: Windows runs it.
_RUNS_WHEN_OPENED = {
    "win": frozenset({
        ".exe", ".bat", ".cmd", ".com", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".msi", ".scr",
        ".lnk", ".jar", ".hta", ".cpl", ".reg", ".py", ".pyw", ".ps1", ".url",
    }),
    "darwin": frozenset({".command", ".app", ".workflow", ".action", ".jar", ".pkg", ".terminal", ".tool"}),
    "linux": frozenset({".desktop", ".appimage", ".run", ".jar"}),
}


def runs_when_opened(full: Path, platform: str = "") -> bool:
    platform = platform or _sys.platform
    kind = "win" if platform.startswith("win") else "darwin" if platform == "darwin" else "linux"
    if full.is_dir() or full.suffix.lower() in _RUNS_WHEN_OPENED[kind]:
        return True
    # macOS runs a file with no extension in Terminal when it is executable.
    return kind == "darwin" and not full.suffix and _os.access(full, _os.X_OK)


def open_file(repo: Path, path: str, editor: str = "") -> tuple[bool, str]:
    """Show the file on this laptop: in the operator's editor when one is
    set, else with what the desktop opens it with. A file the desktop would
    run is shown in its folder instead."""
    full = _inside(repo, path)
    if full is None or not full.exists():
        return False, f"{path} is not in the repository"
    if editor:
        from . import termlib
        try:
            termlib.open_in_editor(editor, full)
        except (OSError, ValueError, KeyError) as exc:
            return False, f"could not start {editor}: {exc}"
        return True, str(full)
    if runs_when_opened(full):
        from .backup import reveal
        ok, why = reveal(full)
        return ok, str(full) if ok else why
    try:
        if _sys.platform.startswith("win"):
            # The shell's own "open", with no command line for a name to break.
            _os.startfile(str(full))  # type: ignore[attr-defined]
            return True, str(full)
        argv = ["open", str(full)] if _sys.platform == "darwin" else ["xdg-open", str(full)]
        subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except (OSError, ValueError) as exc:
        return False, f"could not open {full.name}: {exc}"
    return True, str(full)
