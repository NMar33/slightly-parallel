"""The terminal window's «Agents» page (tk_9eaeace2): every chat of a project.

The «Resume…» row of the window's "+" menu opens a page that lists every
chat Slightly Parallel recorded for a project — not only the sleeping tabs
and the closed ones. Two reads, both read-only:

* ``project_agents`` — one row per chat of the project (helpers left out):
  name, tool, agent id, whether a terminal can resume it (its tool and
  session are known: ``termlib.resume_command``; a Codex chat whose meta
  has no ``terminal`` is still resumable through its ``session_ref``), when
  it was last active, and the moments of the operator's turns of the last
  ``TIMES_DAYS`` days. The moments come from the ``turn_prints`` table the
  store already derived (one row per operator turn), so the list reads no
  chat file. The page computes the activity index from them
  (frontend ``pages/activity.ts``); which chats run now it takes from the
  window's own live terminal list.
* ``preview`` — the first and the last few messages of one chat, for the
  page's expandable row. It reads the head and the tail of chat.md only,
  each a window that grows while it holds too few messages: at most
  2 × ``PREVIEW_MAX_BYTES`` (8 MiB) whatever the chat's size, usually a
  few hundred kilobytes (the promises are in the block above ``preview``).

Libraries never import routers (tests/test_layers.py): the endpoints that
serve these live in routers/termwin.py.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import hookshared, memberships, termlib
from .pingstate import HEADER_SUFFIX
from .sessions import is_helper

#: The operator's turns of this many days come with each row: the activity
#: index looks at the last week, the «busy N days ago» rule a little further.
TIMES_DAYS = 14
#: Messages shown at each end of a chat.
PREVIEW_COUNT = 3
#: A message is clipped to this many characters in the preview.
PREVIEW_CHARS = 600
#: The first window read at each end of chat.md, and the most it grows to.
PREVIEW_FIRST_BYTES = 64 * 1024
PREVIEW_MAX_BYTES = 4 * 1024 * 1024

_TURN_RE = re.compile(r"^## Turn (\d+) · (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")
_USER_RE = re.compile(r"^\*\*User\*\*: ?(.*)")
_AGENT_RE = re.compile(r"^\*\*Agent\*\*: ?(.*)")
_ESCAPED_RE = re.compile(r"^\\(## Turn \d+ · |\*\*User\*\*: ?|\*\*Agent\*\*: ?)")


#: Codex's own thread names: ``<codex home>/session_index.jsonl``, one JSON
#: line per rename, ``{id, thread_name, updated_at}``; the newest
#: ``updated_at`` wins. Read-only, cached by the file's (size, mtime).
CODEX_INDEX = "session_index.jsonl"
_codex_lock = threading.Lock()
_codex_cache: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


def codex_thread_names(home: Path | None = None) -> dict[str, str]:
    """Codex thread id (a chat's ``session_ref``) → its latest name. A
    missing or unreadable index, or a bad line, gives no names: never an error."""
    path = (home or hookshared.codex_home()) / CODEX_INDEX
    try:
        st = path.stat()
    except OSError:
        return {}
    key, ver = str(path), (st.st_size, st.st_mtime_ns)
    with _codex_lock:
        hit = _codex_cache.get(key)
    if hit is not None and hit[0] == ver:
        return hit[1]
    best: dict[str, tuple[str, str]] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                tid, name, at = rec.get("id"), rec.get("thread_name"), str(rec.get("updated_at") or "")
                if not isinstance(tid, str) or not isinstance(name, str) or not name.strip():
                    continue
                if tid not in best or at >= best[tid][0]:
                    best[tid] = (at, name.strip())
    except OSError:
        return {}
    names = {tid: name for tid, (_, name) in best.items()}
    with _codex_lock:
        _codex_cache[key] = (ver, names)
    return names


def _name_of(a: dict[str, Any]) -> str:
    aid = str(a.get("agent_id") or "")
    name = str(a.get("agent_name") or "")
    if name and name != aid:
        return name
    return str(a.get("chat_title") or "")


def _stamp(value: str) -> float | None:
    """A local, naive ``YYYY-MM-DDTHH:MM:SS`` (how chat.md stamps a turn) as epoch seconds."""
    try:
        d = datetime.fromisoformat(value)
    except ValueError:
        return None
    return d.timestamp()


def turn_times(store: Any, agent_ids: list[str], since: datetime) -> dict[str, list[float]]:
    """agent → the epoch seconds of each operator turn since ``since``, oldest first."""
    if not agent_ids:
        return {}
    ph = ",".join("?" * len(agent_ids))
    try:
        rows = store.query(
            f"SELECT agent_id, at_ts FROM turn_prints WHERE at_ts >= ? AND agent_id IN ({ph})",  # noqa: S608
            (since.strftime("%Y-%m-%dT%H:%M:%S"), *agent_ids),
        )
    except Exception:  # noqa: BLE001 — a store built before the table exists has no turns to give
        return {}
    out: dict[str, list[float]] = {}
    for r in rows:
        at = _stamp(str(r.get("at_ts") or ""))
        if at is not None:
            out.setdefault(str(r.get("agent_id") or ""), []).append(at)
    for v in out.values():
        v.sort()
    return out


def project_agents(store: Any, project: str, now: datetime | None = None) -> list[dict[str, Any]]:
    """Every chat of ``project`` the operator can come back to, newest first."""
    now = now or datetime.now()
    listed = memberships.listing(store, project)
    agents = [a for a in store.agents()
              if listed.has(a.get("project"), str(a.get("agent_id") or "")) and not is_helper(a)]
    ids = [str(a.get("agent_id") or "") for a in agents]
    times = turn_times(store, ids, now - timedelta(days=TIMES_DAYS))
    week = (now - timedelta(days=7)).timestamp()
    codex = codex_thread_names() if any((str(a.get("tool") or "") or hookshared.agent_tool_of(str(a.get("agent_id") or ""))) == "codex" for a in agents) else {}
    out: list[dict[str, Any]] = []
    for a, aid in zip(agents, ids):
        tool = str(a.get("tool") or "") or hookshared.agent_tool_of(aid)
        thread = codex.get(str(a.get("session_ref") or "")) if tool == "codex" else None
        mine = times.get(aid, [])
        last = _stamp(str(a.get("last_active") or "")[:19])
        if mine:
            last = max(last or 0.0, mine[-1])
        out.append({
            "agent_id": aid,
            # A Codex chat: its latest thread name in Codex's own index (its meta has no title).
            "name": thread or _name_of(a),
            "tool": tool,
            "resumable": bool(termlib.resume_command(tool, str(a.get("session_ref") or ""))),
            "last_active": last,
            "turns_7d": sum(1 for x in mine if x >= week),
            "times": mine,
        })
    out.sort(key=lambda x: x["last_active"] or 0.0, reverse=True)
    return out


# ------------------------------------------------------------------ preview
#
# What the preview promises, and what it costs:
#
# * It reads chat.md at its two ends only. The head grows forward from byte 0
#   and the tail backward from the end, each by doubling (64 KiB, 128 KiB …),
#   and each step reads only the bytes it adds. Each end stops at
#   PREVIEW_MAX_BYTES, so one preview reads at most 2 × PREVIEW_MAX_BYTES
#   (8 MiB) whatever the chat's size, and holds at most that in memory.
# * ``first`` is the first PREVIEW_COUNT messages; ``last`` the last
#   PREVIEW_COUNT, never one of ``first`` again (messages are told apart by
#   their byte offset, not their turn number).
# * ``last`` is never empty when the chat has a message that ``first`` does
#   not show. Two shapes could leave the tail window without a message: the
#   end of the chat is all pings (agents' messages delivered into it) — then
#   the last pings stand in; or the last message alone is longer than the
#   window — then its end stands in, role "" (not known) and the text
#   starting with "…".

_HEADER = re.compile(r"## Turn \d+ · ".encode())
_MARK = re.compile(r"(## Turn \d+ · |\*\*User\*\*:|\*\*Agent\*\*:)".encode())


def _read_at(path: Path, offset: int, size: int) -> bytes:
    """``size`` bytes of ``path`` from ``offset``: the one way this module reads a chat."""
    with open(path, "rb") as fh:
        fh.seek(offset)
        return fh.read(size)


def _messages(buf: bytes, base: int) -> list[dict[str, Any]]:
    """The messages of ``buf`` (chat.md from byte ``base``, starting at a line
    start): ``{pos, ping, turn, at, role, text}`` in order. A User/Agent line
    before any turn header in ``buf`` opens a message of an unknown turn."""
    out: list[dict[str, Any]] = []
    turn: dict[str, Any] = {"turn": None, "at": "", "ping": False}
    cur: dict[str, Any] | None = None
    pos = base
    for raw in buf.split(b"\n"):
        here, pos = pos, pos + len(raw) + 1
        # A chat written with Windows line ends: the line is read without its \r.
        line = raw.decode("utf-8", errors="replace").removesuffix("\r")
        m = _TURN_RE.match(line)
        if m:
            turn = {"turn": int(m.group(1)), "at": m.group(2), "ping": line.rstrip().endswith(HEADER_SUFFIX)}
            cur = None
            continue
        mu = _USER_RE.match(line)
        hit = mu or _AGENT_RE.match(line)
        if hit is not None:
            cur = {**turn, "pos": here, "role": "user" if mu else "agent", "lines": [hit.group(1)]}
            out.append(cur)
            continue
        if cur is not None:
            cur["lines"].append(line[1:] if _ESCAPED_RE.match(line) else line)
    return out


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS].rstrip() + "…"


def _shown(m: dict[str, Any]) -> dict[str, Any]:
    return {"turn": m["turn"], "at": m["at"], "role": m["role"], "text": _clip("\n".join(m["lines"]))}


def _head(path: Path, size: int) -> tuple[list[dict[str, Any]], bool]:
    """(the messages read, whether that was the whole file). Grows until the
    first PREVIEW_COUNT are whole: one more message after them has begun."""
    buf = b""
    want = PREVIEW_FIRST_BYTES
    while True:
        buf += _read_at(path, len(buf), min(want, size) - len(buf))
        msgs = [m for m in _messages(buf, 0) if not m["ping"]]
        if len(msgs) > PREVIEW_COUNT or len(buf) >= size or len(buf) >= PREVIEW_MAX_BYTES:
            return msgs, len(buf) >= size
        want = min(want * 2, PREVIEW_MAX_BYTES)


def _tail(path: Path, size: int) -> list[dict[str, Any]]:
    """The last messages, from a window at the end that grows backward."""
    buf = b""
    want = PREVIEW_FIRST_BYTES
    while True:
        start = max(0, size - want)
        buf = _read_at(path, start, size - len(buf) - start) + buf
        if start > 0:
            # The window may begin inside a turn: parse from its first turn
            # header; from its first User/Agent line only when it holds no
            # header (one message longer than the window).
            starts = list(_line_starts(buf))
            cut = next((i for i in starts if _HEADER.match(buf, i)), None)
            if cut is None:
                cut = next((i for i in starts if _MARK.match(buf, i)), len(buf))
            body, base = buf[cut:], start + cut
        else:
            body, base = buf, 0
        msgs = _messages(body, base)
        plain = [m for m in msgs if not m["ping"] and m["turn"] is not None]
        if len(plain) >= PREVIEW_COUNT or start == 0 or len(buf) >= PREVIEW_MAX_BYTES:
            if plain or start == 0:
                return plain[-PREVIEW_COUNT:]
            if msgs and all(m["turn"] is None for m in msgs):
                return msgs[-PREVIEW_COUNT:]    # one over-long message: its known lines
            if msgs:            # the end is all pings: they stand in
                return msgs[-PREVIEW_COUNT:]
            # One message longer than the window: its end stands in.
            end = buf.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()[-(PREVIEW_CHARS - 1):]
            return [{"turn": None, "at": "", "role": "", "pos": size, "ping": False, "lines": ["…" + end.lstrip()]}]
        want = min(want * 2, PREVIEW_MAX_BYTES)


def _line_starts(buf: bytes):
    """The offsets of the lines in ``buf`` after its first (maybe partial) one."""
    i = buf.find(b"\n")
    while i != -1:
        yield i + 1
        i = buf.find(b"\n", i + 1)


def preview(chat_path: Path | None) -> dict[str, Any]:
    """``{first, last, more}``: the first and the last ``PREVIEW_COUNT``
    messages of a chat (see the block above for the promises and the cost);
    ``more`` when messages lie between them, or may."""
    if chat_path is None:
        return {"first": [], "last": [], "more": False}
    try:
        size = os.stat(chat_path).st_size
    except OSError:
        return {"first": [], "last": [], "more": False}
    msgs, whole = _head(chat_path, size)
    if whole:
        return {"first": [_shown(m) for m in msgs[:PREVIEW_COUNT]],
                "last": [_shown(m) for m in msgs[PREVIEW_COUNT:][-PREVIEW_COUNT:]],
                "more": len(msgs) > 2 * PREVIEW_COUNT}
    first = msgs[:PREVIEW_COUNT]
    seen = {m["pos"] for m in first}
    last = [m for m in _tail(chat_path, size) if m["pos"] not in seen]
    return {"first": [_shown(m) for m in first], "last": [_shown(m) for m in last], "more": True}
