"""What the repository saw a task's turns do.

A task is named in captured turns (``task_mentions``); those turns sit in
sessions. Gitwork reads the commits, dirty paths and edit evidence captured
for each turn.

The span is the part worth getting right. A task is usually named once —
the operator hands it over — and every turn after that is its work, until
another task is named. So a span opens on a turn that names this task and
closes on the first later turn that names a different one, or at the end of
the session. Counting only the turns that said the id would find almost
nothing, which is what it did.

A commit is the task's in one of three ways, each kept on the commit as
``how``: ``signed`` — its message carries ``Task: tk_…`` (the contract asks
the agent to write it); ``linked`` — the agent linked it afterwards with the
MCP tool task_commits; ``chat`` — no word either way, so it is the one the
task's stretch of the chat made, as before. A commit signed or linked for
other tasks is never taken by a stretch, and a turn where the operator only
filed a task (``#task``, ``#now-todo`` …) opens no stretch: the work on it
has not started.

This never replaces what the agent says. Evidence is the agent's account;
this is the repository's. The two are shown side by side, and the difference
is the part worth looking at.

Each file says whether it was committed. An uncommitted file needs edit
evidence from one of the task's turns. Competing claims stay outside the
task's totals.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import gitwork, sessions
from .csvio import as_int, read_rows
from .db import ViewStore
from .hookshared import command_text

MAX_FILES = 400
LINKS_FILE = "commit_links.csv"
_UNDO_RE = re.compile(r"(?<![\w#])#undo(?:-yes)?(?![\w-])", re.IGNORECASE)


def _add(
    per_path: dict[str, dict[str, Any]], path: str, add: int, dele: int,
    *, committed: bool,
) -> None:
    if not path:
        return
    rec = per_path.setdefault(
        path, {"lines_add": 0, "lines_del": 0, "committed": False, "_dirty": (0, 0)}
    )
    if committed:
        rec["lines_add"] += max(0, add)
        rec["lines_del"] += max(0, dele)
        rec["committed"] = True
    else:
        # The working tree is a snapshot, the same edit seen again at every
        # turn: the latest one stands, it is never summed.
        rec["_dirty"] = (max(0, add), max(0, dele))


LAST_TURN = 1 << 30


def _spans(rows: list[dict[str, Any]], task_id: str) -> dict[str, list[tuple[int, int]]]:
    """Per session, the turn ranges this task owns.

    ``rows`` is every mention in the sessions this task appears in, of any
    task. A range opens where this task is named and closes just before the
    next turn naming another one.
    """
    by_session: dict[str, dict[int, set[str]]] = {}
    for r in rows:
        sid = str(r.get("session_id") or "")
        if not sid:
            continue
        by_session.setdefault(sid, {}).setdefault(as_int(r.get("turn")), set()).add(
            str(r.get("task_id") or "")
        )

    return _ranges_by_task(by_session).get(task_id, {})


def _ranges_by_task(by_session):
    spans = {}
    for sid, marks in by_session.items():
        active = {}
        for turn, named in sorted(marks.items()):
            for tid in active.keys() - named:
                spans.setdefault(tid, {}).setdefault(sid, []).append((active.pop(tid), turn - 1))
            for tid in named:
                active.setdefault(tid, turn)
        for tid, start in active.items():
            spans.setdefault(tid, {}).setdefault(sid, []).append((start, LAST_TURN))
    return spans


def _with_done(store: ViewStore, task_id: str, spans: dict[str, list[tuple[int, int]]]) -> dict[str, list[tuple[int, int]]]:
    """The operator's #done is the better boundary: the task owns its stretch
    (donelib.py), and a span guessed from the mentions stops at the #done."""
    from . import donelib

    for agent, lo, hi in donelib.stretches_raw(store, task_id):
        bounds = []
        for s in store.query("SELECT id, turns_json FROM sessions WHERE agent_id = ?", (agent,)):
            try:
                ns = [int(t.get("n") or 0) for t in json.loads(s.get("turns_json") or "[]")]
            except ValueError:
                continue
            if ns:
                bounds.append((str(s["id"]), min(ns), max(ns)))
        _apply_done(spans, lo, hi, bounds)
    return spans


def _apply_done(spans, lo, hi, bounds):
    for sid, first, last in bounds:
        ranges = [(a, hi if a <= hi < b else b) for a, b in spans.get(sid, [])]
        if first <= hi and last >= lo:
            ranges.append((lo, hi))
        if ranges:
            spans[sid] = ranges


def task_work(store: ViewStore, task_id: str, batch=None) -> dict[str, Any]:
    """``{files, commits, add, del, sessions, commit_list, signed, chat}`` —
    git's account of the task.

    ``files`` is one record per path, biggest change first. ``commit_list``
    is every commit once, oldest first, each with ``how``. Empty when no
    commit names the task and no captured turn worked on it, or when its
    chats are not in a repository.
    """

    per_path: dict[str, dict[str, Any]] = {}
    listed: dict[str, dict[str, Any]] = {}
    owned_turns: dict[Path, set[tuple[Path, int]]] = {}

    def take(commit: dict[str, Any], how: str) -> None:
        sha = str(commit.get("sha") or "")[:7]
        if not sha or sha in listed:
            return  # a commit inside two spans, or signed and in a span, is still one commit
        listed[sha] = {"sha": sha, "at": str(commit.get("at") or ""), "subject": str(commit.get("subject") or ""),
                       "how": how, "files": [str(f.get("path") or "") for f in (commit.get("files") or [])][:60],
                       "agent": str(commit.get("agent") or ""), "tasks": list(commit.get("tasks") or [])}
        for f in commit.get("files") or []:
            _add(per_path, str(f.get("path") or ""), int(f.get("add") or 0), int(f.get("del") or 0), committed=True)

    # The agent's word first: commits signed or linked for this task.
    links = commit_links(store) if batch is None else batch.links
    mine_linked = {sha for sha, tasks in links.items() if task_id in tasks}
    others = {sha for sha, tasks in links.items() if task_id not in tasks}
    for c in (task_commits(store, task_id) if batch is None else batch.repo_log(task_id)):
        short = c.sha[:7]
        if task_id in c.tasks:
            take(c.as_dict(), "signed")
        elif short in mine_linked:
            take(c.as_dict(), "linked")
        elif c.tasks:
            others.add(short)

    if batch is None:
        spans, session_rows = _work_sessions(store, task_id)
    else:
        spans, session_rows = batch.work_sessions(task_id), batch.sessions

    for commit in _stretch_rows(store, spans, session_rows, owned_turns, others, batch, task_id):
        take(commit, "chat")
    attributable, unattributed = _dirty_paths(store, owned_turns, batch)
    for (_repo, path), item in attributable.items():
        _add(per_path, path, item.add, item.deleted, committed=False)

    return _aggregate(listed, per_path, unattributed, len(spans))


def _stretch_rows(store, spans, session_rows, owned_turns, others, batch, task_id=""):
    """Collect owned turns and yield their commits in session order."""
    for sid, ranges in spans.items():
        row = session_rows.get(sid) or store.query_one("SELECT * FROM sessions WHERE id = ?", (sid,))
        if row is None:
            continue
        try:
            turns = json.loads(row.get("turns_json") or "[]") if batch is None else row["turns"]
        except json.JSONDecodeError:
            continue
        chat = sessions.chat_path(store, str(row.get("agent_id") or ""))
        if chat is None or not turns:
            continue
        repo = gitwork.repo_for_chat(chat) if batch is None else batch.chat_repo(chat)
        if batch is not None and chat in batch._failed_chats:
            batch.mark_incomplete(task_id)
        if repo is None:
            continue
        owned = owned_turns.setdefault(repo, set())
        for turn in turns:
            n = as_int(turn.get("n"))
            if any(lo <= n <= hi for lo, hi in ranges):
                owned.add((chat, n))
        try:
            if batch is None:
                work, _ = gitwork.session_work(chat, str(row.get("created_date") or ""),
                                               str(row.get("end_time") or ""), turns)
            else:
                work = batch.session_work(sid, chat)
                if sid in batch._failed_sessions:
                    batch.mark_incomplete(task_id)
        except Exception:  # noqa: BLE001 — git is best effort; evidence stands without it
            if batch is not None:
                batch.mark_incomplete(task_id)
            continue
        for turn, done in zip(turns, work):
            n = as_int(turn.get("n"))
            if done is None or not any(lo <= n <= hi for lo, hi in ranges):
                continue
            for commit in done.get("commits") or []:
                sha = str(commit.get("sha") or "")[:7]
                tasks = commit.get("tasks") or []
                if tasks or sha in others:
                    # Signed or linked: for this task it was taken above,
                    # for another it is that task's, never this stretch's.
                    continue
                # Found by the chat: the chat's agent made it, unless the line says otherwise.
                yield {**commit, "agent": commit.get("agent") or str(row.get("agent_id") or "")}


def _aggregate(listed, per_path, unattributed, session_count):
    for rec in per_path.values():
        dirty_add, dirty_del = rec.pop("_dirty")
        rec["lines_add"] += dirty_add
        rec["lines_del"] += dirty_del
    files = sorted(
        ({"path": p, **v} for p, v in per_path.items()),
        key=lambda f: (-(f["lines_add"] + f["lines_del"]), f["path"]),
    )[:MAX_FILES]
    commit_list = sorted(listed.values(), key=lambda c: c["at"])
    return {
        "files": files,
        **({"unattributed": [{"path": path} for path in sorted(unattributed)[:MAX_FILES]]} if unattributed else {}),
        "commits": len(commit_list),
        "add": sum(f["lines_add"] for f in files),
        "del": sum(f["lines_del"] for f in files),
        "sessions": session_count,
        "commit_list": commit_list,
        "signed": sum(1 for c in commit_list if c["how"] in ("signed", "linked")),
        "chat": sum(1 for c in commit_list if c["how"] == "chat"),
    }


def _dirty_paths(
    store: ViewStore, owned: dict[Path, set[tuple[Path, int]]], batch=None,
) -> tuple[dict[tuple[Path, str], gitwork.DirtyClaim], set[str]]:
    """A tool edit outranks a tree observation that may have seen that edit."""
    wanted: dict[Path, set[str]] = {}
    claims: dict[tuple[Path, str], list[gitwork.DirtyClaim]] = {}
    read: set[Path] = set()
    for repo, turns in owned.items():
        for chat in sorted({chat for chat, _turn in turns}):
            read.add(chat)
            source = gitwork.dirty_claims(chat, repo) if batch is None else batch.claims(chat, repo)
            for path, entries in source.items():
                claims.setdefault((repo, path), []).extend(entries)
                if any((entry.chat, entry.turn) in turns for entry in entries):
                    wanted.setdefault(repo, set()).add(path)
    if not wanted:
        return {}, set()
    if batch is None:
        for agent in store.agents():
            cwd = agent.get("cwd")
            chat = agent.get("_chat_path")
            if not cwd or not chat or not Path(cwd).is_absolute() or Path(chat) in read:
                continue
            try:
                folder = Path(cwd).resolve()
            except (OSError, RuntimeError):
                continue
            if not any(folder.is_relative_to(repo) for repo in wanted):
                continue
            chat_path = Path(chat)
            repo = gitwork.repo_for_chat(chat_path)
            if repo is None or repo not in wanted:
                continue
            for path, entries in gitwork.dirty_claims(chat_path, repo, wanted[repo]).items():
                claims.setdefault((repo, path), []).extend(entries)

    else:
        for repo, paths in wanted.items():
            for path in paths:
                claims[(repo, path)].extend(c for c in batch.competitors(repo).get(path, ()) if c.chat not in read)

    mine, unknown = {}, set()
    for (repo, path), entries in claims.items():
        in_task = owned[repo]
        own = [c for c in entries if (c.chat, c.turn) in in_task]
        if not own:
            continue
        best = max(own, key=lambda c: (c.explicit, c.ended, c.order))
        competing = [c for c in entries if (c.chat, c.turn) not in in_task and gitwork.same_uncommitted_work(best, c)]
        if not best.explicit and any(c.explicit for c in competing):
            continue
        if any(c.explicit == best.explicit for c in competing):
            unknown.add(path)
        else:
            mine[(repo, path)] = best
    return mine, unknown


def _filing_turns(row: dict[str, Any]) -> set[int]:
    """The turns of a session where a task is named but not worked on: the
    operator filed one (``#task``, ``#now-todo`` and the like — the work has
    not started), or asked to undo a mistake (``#undo``: the agent lists
    candidates by id). A task named there opens no stretch and closes none."""
    try:
        turns = json.loads(row.get("turns_json") or "[]")
    except json.JSONDecodeError:
        return set()
    return _filing_numbers(turns)


def _filing_numbers(turns):
    out: set[int] = set()
    for t in turns:
        raw_spans = t.get("quote_spans") or ()
        spans = tuple((int(sp[0]), int(sp[1])) for sp in raw_spans if isinstance(sp, (list, tuple)) and len(sp) == 2)
        said = command_text(str(t.get("user") or ""), quote_spans=spans)
        command, _lane, column = sessions.task_command(said)
        if command == "task" or (command == "now" and column != "doing") or _UNDO_RE.search(said):
            out.add(int(t.get("n") or 0))
    return out


def commit_links(store: ViewStore) -> dict[str, set[str]]:
    """sha (its first 7 hex, as every list here shows it) → the tasks an agent linked it to."""
    out: dict[str, set[str]] = {}
    for r in read_rows(store.data_root / LINKS_FILE):
        sha = str(r.get("sha") or "").strip().lower()[:7]
        if sha and r.get("task_id"):
            out.setdefault(sha, set()).add(str(r["task_id"]))
    return out


def task_repos(store: ViewStore, task_id: str) -> list[Path]:
    """Every repository a task's commits may be in (tk_d1d25a4d step 3,
    note nt_258a7ed7 §3): its project's first, then those of the codes in its
    ``projects``, of the projects it was moved from (its history's
    ``project`` rows), and of the chats that named it (the git repository of
    each chat's folder). Each once, by its resolved path."""
    from .entitylib import project_codes
    from .file_entries import project_repo
    from .sessions import chat_path

    row = store.query_one("SELECT project, projects FROM tasks_mutual WHERE id = ?", (task_id,))
    if row is None:
        return []
    codes = [str(row.get("project") or ""), *project_codes(row.get("projects"))]
    codes += [str(r.get("old_value") or "") for r in store.query(
        "SELECT old_value FROM task_events_mutual WHERE task_id = ? AND field = 'project' ORDER BY timestamp",
        (task_id,))]
    repos: list[Path] = []
    for code in dict.fromkeys(c for c in codes if c):
        repo = project_repo(store, code)
        if repo is not None:
            repos.append(repo)
    for r in store.query("SELECT DISTINCT agent_id FROM task_mentions WHERE task_id = ? ORDER BY agent_id", (task_id,)):
        chat = chat_path(store, str(r.get("agent_id") or ""))
        repo = gitwork.repo_for_chat(chat) if chat is not None else None
        if repo is not None:
            repos.append(repo)
    out: dict[str, Path] = {}
    for repo in repos:
        try:
            key = str(repo.resolve())
        except OSError:
            key = str(repo)
        out.setdefault(key, repo)
    return list(out.values())


def task_repo_log(store: ViewStore, task_id: str, *, retry_once: bool = False) -> list[tuple[gitwork.Commit, Path]]:
    """The commits of every repository of the task (task_repos), each read
    once per HEAD, merged newest first; a commit in two of them (a clone)
    once, with the first repository that has it."""
    seen: dict[str, tuple[gitwork.Commit, Path]] = {}
    for repo in task_repos(store, task_id):
        try:
            got = gitwork.commits(repo, retry_once=retry_once)
        except Exception:  # noqa: BLE001 — git is best effort
            continue
        for c in got:
            seen.setdefault(c.sha, (c, repo))
    return sorted(seen.values(), key=lambda cr: cr[0].at, reverse=True)


def task_commits(store: ViewStore, task_id: str) -> list[gitwork.Commit]:
    """The commits of the task's repositories (task_repo_log), newest first."""
    return [c for c, _repo in task_repo_log(store, task_id, retry_once=True)]


def _work_sessions(store: ViewStore, task_id: str):
    # The operator opens and closes a task's stretch: a message of theirs
    # that names the task, or the #now that started it. The next such
    # message naming another task closes it. An agent naming a task in its
    # answer (a list, "filed tk_…") links the turn to the task (task_mentions
    # keeps it) but opens and closes nothing.
    # A stretch runs across the chat, not one session of it: a chat is cut
    # into sessions by pauses, and the work may go on after a pause without
    # the operator naming the task again. Turn numbers count the whole chat.
    from . import nowlib
    writer = store.query_one("SELECT agent_id FROM tasks_mutual WHERE id = ?", (task_id,))
    chats = {str(r["agent_id"] or "") for r in store.query(
        "SELECT DISTINCT agent_id FROM task_mentions WHERE task_id = ?", (task_id,))}
    chats |= {str(n.get("agent_id") or "") for n in nowlib.rows(store) if n.get("task_id") == task_id}
    if writer and writer.get("agent_id"):
        chats.add(str(writer["agent_id"]))
    chats -= {""}
    session_rows: dict[str, dict[str, Any]] = {}
    turns_of: dict[str, set[int]] = {}
    if chats:
        marks = ",".join("?" for _ in chats)
        for row in store.query(f"SELECT * FROM sessions WHERE agent_id IN ({marks})", tuple(chats)):
            sid = str(row["id"])
            session_rows[sid] = row
            try:
                turns_of[sid] = {int(t.get("n") or 0) for t in json.loads(row.get("turns_json") or "[]")}
            except (json.JSONDecodeError, ValueError):
                turns_of[sid] = set()
    filing = {sid: _filing_turns(row) for sid, row in session_rows.items()}

    def session_of(agent: str, turn: int) -> str:
        return next((sid for sid, row in session_rows.items()
                     if row.get("agent_id") == agent and turn in turns_of.get(sid, set())), "")
    rows: list[dict[str, Any]] = []
    if chats:
        rows = store.query(
            f"SELECT agent_id, session_id, turn, task_id, role FROM task_mentions WHERE agent_id IN ({marks})",
            tuple(chats))
    # Every #now in these chats opens the stretch of the card it started, and
    # so closes the one running: the card the server wrote (now.csv, exact)
    # and the card the agent wrote in that turn (its "started" event).
    for n in nowlib.rows(store):
        if n.get("agent_id") in chats and n.get("column") == "doing" and n.get("task_id"):
            turn = as_int(n.get("turn"))
            rows.append({"agent_id": n["agent_id"], "session_id": n.get("session_id") or session_of(n["agent_id"], turn),
                         "turn": turn, "task_id": n["task_id"], "role": "user"})
    for agent, turn, tid in nowlib.card_turns(store, chats, ("started",), skip_server=True):
        rows.append({"agent_id": agent, "session_id": session_of(agent, turn), "turn": turn, "task_id": tid, "role": "user"})
    # A turn that only filed a task (#task, #now-todo) or asked #undo names
    # tasks without working on them: it opens, closes and carries nothing.
    rows = [r for r in rows if as_int(r.get("turn")) not in filing.get(str(r.get("session_id") or ""), set())]
    # After a pause the stretch goes on only into a session that names the
    # task again, by anyone: an agent's mention keeps it, never opens it.
    named_in = {str(r.get("session_id") or "") for r in rows if r.get("task_id") == task_id}
    rows = [{**r, "session_id": r["agent_id"]} for r in rows if str(r.get("role") or "") == "user"]
    by_chat = _spans(rows, task_id)

    def held(row: dict[str, Any], ranges: list[tuple[int, int]]) -> bool:
        try:
            ns = [int(t.get("n") or 0) for t in json.loads(row.get("turns_json") or "[]")]
        except (json.JSONDecodeError, ValueError):
            return False
        return any(lo <= n <= hi for n in ns for lo, hi in ranges)
    spans = _with_done(store, task_id, {
        sid: by_chat[str(row.get("agent_id") or "")] for sid, row in session_rows.items()
        if str(row.get("agent_id") or "") in by_chat and sid in named_in and held(row, by_chat[str(row.get("agent_id") or "")])})

    return spans, session_rows
