"""Programs as participants (tk_b7ef3827): a program — the test hub first —
talks to Slightly Parallel the way an agent does, through the MCP translator
(``python -m backend.mcp``), with an identity of its own and narrow rights.

A program is like a bot account in Slack or an app on GitHub: its id is
``prog-<name>``, the operator issues its key and revokes it with one button
(Settings › Programs, ``sp.py program``).

- The registry, ``<data root>/programs/programs.csv``: one row per program — ``id``,
  ``name``, ``about``, ``key_hash`` (sha256 of the key; the key itself is
  never kept in the data root), ``created_at``, ``revoked_at``.
- The key: a random secret in a file only the operator can read
  (``keys_dir()/<name>.key``, mode 600), shown once. The translator sends it
  in ``X-SP-Program-Key`` on every request (``SP_PROGRAM_KEY_FILE`` or
  ``SP_PROGRAM_KEY`` in its environment).
- The log, ``<data root>/programs/log.csv``, append-only, one line per
  record: every call a program made and every refusal (who, what, when, to
  whom, why), and the operator's add and revoke. Never rewritten. The
  watcher leaves the folder out (watcher.IGNORED_DIRS): a program's call
  rebuilds no view.

What a program may do (server.ProgramGate holds it, then the routes): ask
who it is (``GET /api/whoami``), read its own mailbox
(``POST /api/messages/inbox``), and answer a message addressed to it
(``POST /api/messages`` with ``reply_to``) — within 7 days of that message,
at most 10 answers to one message, at most 30 messages a minute. It never
writes first. Messages to it are kept for its mailbox: no terminal is tried.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import os
import re
import secrets
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from . import csvio, hookshared, msgledger
from .file_safety import atomic_write
from .mcp import PROGRAM_KEY_ENV, PROGRAM_KEY_FILE_ENV, PROGRAM_KEY_HEADER

#: The id of every program starts so; no chat's id does (cc-…, codex-…).
PREFIX = msgledger.PROGRAM_PREFIX
#: A program's name: lowercase letters, digits and inner hyphens, up to 40.
NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
KEY_HEADER = PROGRAM_KEY_HEADER
KEY_FILE_ENV = PROGRAM_KEY_FILE_ENV
KEY_ENV = PROGRAM_KEY_ENV
KEYS_DIR_ENV = "SP_PROGRAM_KEYS_DIR"
#: The folder of the key files under the default data folder; backups leave
#: it out (backup.EXCLUDE_DIRS), as they leave out operator.token.
KEYS_FOLDER = "program-keys"

FOLDER = "programs"
REGISTRY = f"{FOLDER}/programs.csv"
COLUMNS: tuple[str, ...] = ("id", "name", "about", "key_hash", "created_at", "revoked_at")
LOG = f"{FOLDER}/log.csv"
LOG_COLUMNS: tuple[str, ...] = (
    "at", "program", "by", "action", "method", "path", "status", "result",
    "to", "message", "reply_to", "count", "reason",
)

#: The routes a program may call, and the tool each one is.
ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/api/whoami"): "whoami",
    ("POST", "/api/messages/inbox"): "messages",
    ("POST", "/api/messages"): "message",
}
#: A program answers a message within this many days of it being sent.
REPLY_WINDOW_DAYS = 7
#: At most this many answers to one message, from one program.
REPLIES_PER_MESSAGE = 10
#: At most this many messages a minute, from one program.
MESSAGES_PER_MINUTE = 30
ABOUT_MAX = 200


class ProgramError(ValueError):
    """The operator's add or revoke could not be done; the text says why."""


def is_program(agent_id: Any) -> bool:
    return str(agent_id or "").startswith(PREFIX)


def program_id(name: str) -> str:
    return PREFIX + name


def keys_dir(data_root: Path) -> Path:
    """Where the key files go: ``SP_PROGRAM_KEYS_DIR``, else a sandbox's own
    data root (tests and sandboxes leave nothing in the home folder), else
    ``~/.slightly-parallel/program-keys``."""
    named = os.environ.get(KEYS_DIR_ENV, "").strip()
    if named:
        return Path(named).expanduser()
    if os.environ.get("SP_SANDBOX") == "1":
        return Path(data_root) / KEYS_FOLDER
    return Path.home() / ".slightly-parallel" / KEYS_FOLDER


def key_file(data_root: Path, name: str) -> Path:
    return keys_dir(data_root) / f"{name}.key"


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _now() -> str:
    return hookshared.now_dt().strftime("%Y-%m-%dT%H:%M:%S")


def _folder(data_root: Path) -> Path:
    path = Path(data_root) / FOLDER
    path.mkdir(parents=True, exist_ok=True)
    return path


def rows(data_root: Path) -> list[dict[str, str]]:
    return csvio.read_rows(Path(data_root) / REGISTRY)


def find(data_root: Path, who: str) -> dict[str, str] | None:
    """The program named ``who`` (its name or its id), revoked or not."""
    name = who[len(PREFIX):] if is_program(who) else who
    return next((r for r in rows(data_root) if r.get("name") == name), None)


def active(data_root: Path, who: str) -> dict[str, str] | None:
    row = find(data_root, who)
    return row if row is not None and not row.get("revoked_at") else None


def identify(data_root: Path, key: str) -> tuple[dict[str, str] | None, str]:
    """The program a key belongs to: ``(row, "")`` for a live key,
    ``(row, why)`` for a revoked one, ``(None, why)`` for any other."""
    if not key:
        return None, "the program key is empty"
    digest = key_hash(key)
    for row in rows(data_root):
        if hmac.compare_digest(digest.encode(), str(row.get("key_hash") or "").encode()):
            if row.get("revoked_at"):
                return row, f"program {row['id']} was revoked by the operator at {row['revoked_at']}"
            return row, ""
    return None, "this program key is not one Slightly Parallel issued, or it was replaced"


# ---------------------------------------------------------------------------
# The operator's add and revoke
# ---------------------------------------------------------------------------


def add(data_root: Path, name: str, about: str) -> dict[str, Any]:
    """Register ``prog-<name>`` with a new key: every check that can refuse
    runs before any disk write, then under the registry lock the key file is
    written (mode 600) and the row with its hash lands in ``programs.csv``.
    A name revoked before is connected again with a new key. Answers the row,
    the key (shown once) and the key file."""
    name = (name or "").strip()
    about = " ".join((about or "").split())
    if not NAME_RE.fullmatch(name):
        raise ProgramError("a program's name is lowercase letters, digits and inner hyphens, "
                           "up to 40 characters (test-hub)")
    if len(about) > ABOUT_MAX:
        raise ProgramError(f"about is one line of at most {ABOUT_MAX} characters")
    root = Path(data_root)
    registry = root / REGISTRY
    existing = csvio.read_rows_for_write(registry)
    live = next((r for r in existing if r.get("name") == name and not r.get("revoked_at")), None)
    if live is not None:
        raise ProgramError(f"{live['id']} is connected already: revoke it first to issue a new key")
    key = "spk_" + secrets.token_urlsafe(32)
    expected_key = (key + "\n").encode("utf-8")
    path = key_file(root, name)
    at = _now()
    row = {"id": program_id(name), "name": name, "about": about, "key_hash": key_hash(key),
           "created_at": at, "revoked_at": ""}
    prev_key: bytes | None = None
    wrote_key = False

    def put(stored: list[dict[str, str]]) -> bool:
        nonlocal prev_key, wrote_key
        old = next((r for r in stored if r.get("name") == name), None)
        if old is not None and not old.get("revoked_at"):
            raise ProgramError(f"{old['id']} is connected already: revoke it first to issue a new key")
        prev_key = path.read_bytes() if path.is_file() else None
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass  # Windows: the home folder's own permissions hold
        atomic_write(path, expected_key, mode=0o600)
        wrote_key = True
        if old is None:
            stored.append(dict(row))
        else:
            old.update(row)
        return True

    try:
        _folder(root)
        csvio.rewrite_rows(registry, COLUMNS, put)
    except BaseException:
        if wrote_key:
            with suppress(OSError):
                if path.is_file() and path.read_bytes() == expected_key:
                    if prev_key is not None:
                        atomic_write(path, prev_key, mode=0o600)
                    else:
                        path.unlink(missing_ok=True)
        raise
    log(root, program=row["id"], by="operator", action="added", result="ok", reason=about)
    return {**public(row), "key": key, "key_file": str(path)}


def revoke(data_root: Path, name: str) -> dict[str, str]:
    """Revoke a program's key: its next call is refused. Its row, its
    messages and its log stay."""
    root = Path(data_root)
    registry = root / REGISTRY
    target_name = name[len(PREFIX):] if is_program(name) else name
    stored_rows = csvio.read_rows_for_write(registry)
    found = next((r for r in stored_rows if r.get("name") == target_name), None)
    if found is None:
        raise ProgramError(f"no program {name!r}")
    if found.get("revoked_at"):
        return public(found)
    at = _now()

    def mark(stored: list[dict[str, str]]) -> bool:
        for r in stored:
            if r.get("name") == found["name"] and not r.get("revoked_at"):
                r["revoked_at"] = at
                return True
        return False

    _folder(root)
    csvio.rewrite_rows(registry, COLUMNS, mark)
    log(root, program=found["id"], by="operator", action="revoked", result="ok")
    return public(find(root, found["name"]) or found)


def public(row: dict[str, str]) -> dict[str, str]:
    """A row without its key's hash."""
    return {k: str(row.get(k) or "") for k in COLUMNS if k != "key_hash"}


def listing(data_root: Path) -> list[dict[str, str]]:
    """Every program, newest first, with its last call (``last_action_at``,
    ``last_action``) from the log."""
    root = Path(data_root)
    found = rows(root)
    last = last_actions(root, {r["id"] for r in found})
    out = []
    for r in found:
        at, action = last.get(r["id"], ("", ""))
        out.append({**public(r), "last_action_at": at, "last_action": action,
                    "key_file": str(key_file(root, r["name"]))})
    out.sort(key=lambda r: r["created_at"], reverse=True)
    return out


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------


def _cell(value: Any) -> str:
    # One record per line: the last-action read goes backwards by lines.
    return " / ".join(str(value if value is not None else "").splitlines()).strip()


def log(data_root: Path, **fields: Any) -> None:
    """Append one record. ``at`` is now unless given."""
    row = {k: _cell(fields.get(k, "")) for k in LOG_COLUMNS}
    row["at"] = row["at"] or _now()
    _folder(data_root)
    csvio.append_row(Path(data_root) / LOG, LOG_COLUMNS, row)


def log_rows(data_root: Path) -> list[dict[str, str]]:
    return csvio.read_rows(Path(data_root) / LOG)


_TAIL_BLOCK = 64 * 1024


def last_actions(data_root: Path, wanted: Iterable[str]) -> dict[str, tuple[str, str]]:
    """``{program: (at, action)}`` of each program's newest own call, read
    from the end of the log back only as far as needed."""
    want = set(wanted)
    out: dict[str, tuple[str, str]] = {}
    path = Path(data_root) / LOG
    try:
        fh = open(path, "rb")
    except OSError:
        return out
    with fh:
        header = next(csv.reader([fh.readline().decode("utf-8-sig", "replace")]), [])
        start = fh.tell()
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        carry = b""
        while end > start and want - out.keys():
            begin = max(start, end - _TAIL_BLOCK)
            fh.seek(begin)
            chunk = fh.read(end - begin) + carry
            end = begin
            lines = chunk.split(b"\n")
            # The first piece may be a line cut in two: read with the next block.
            carry = lines.pop(0) if begin > start else b""
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                cells = next(csv.reader(io.StringIO(raw.decode("utf-8", "replace"))), [])
                rec = dict(zip(header, cells))
                prog = rec.get("program", "")
                if prog in want and prog not in out and rec.get("by") == "program":
                    out[prog] = (rec.get("at", ""), rec.get("action", ""))
            if begin == start:
                break
    return out


# ---------------------------------------------------------------------------
# A program's answer
# ---------------------------------------------------------------------------


class Refused(Exception):
    """A program's message refused: ``status`` and the reason."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def answer_target(data_root: Path, program: str, reply_to: str, to: str) -> tuple[dict[str, str], str]:
    """``(the message answered, the chat the answer goes to)``, or Refused:
    a program answers a message sent to it, within REPLY_WINDOW_DAYS, and
    only to that message's sender."""
    if not reply_to:
        raise Refused(422, f"a program answers, it never writes first: reply_to is the msg_… of a "
                           f"message sent to {program}, and this message has none")
    original = (msgledger.find(data_root, reply_to) if msgledger.ID_RE.match(reply_to) else None)
    if original is None:
        raise Refused(404, f"reply_to {reply_to!r} is no message (msg_…)")
    if original["to_agent"] != program:
        raise Refused(403, f"{reply_to} was sent to {original['to_agent']}, not to {program}: "
                           "a program answers only the messages addressed to it")
    sender = original["from_agent"]
    if sender == msgledger.OPERATOR:
        raise Refused(422, f"{reply_to} came from the operator's page, which has no chat to answer into: "
                           "a program answers agents' messages")
    try:
        sent = datetime.fromisoformat(original["sent_at"])
    except ValueError:
        raise Refused(422, f"{reply_to} has no readable send time, so its {REPLY_WINDOW_DAYS}-day window "
                           "cannot be checked") from None
    if hookshared.now_dt() - sent > timedelta(days=REPLY_WINDOW_DAYS):
        raise Refused(403, f"{reply_to} was sent at {original['sent_at']}, more than {REPLY_WINDOW_DAYS} "
                           "days ago: a program answers a message within 7 days")
    if to and to != sender:
        raise Refused(403, f"a program answers the sender: {reply_to} came from {sender}, not {to}")
    return original, sender


def limit_refusal(sent: Iterable[tuple[str, str]], reply_to: str) -> str:
    """Why one more message may not go, from this program's sent messages
    (``(sent_at, reply_to)``, the ledger's and the archive's); "" when it may."""
    now = hookshared.now_dt()
    minute_ago = now - timedelta(minutes=1)
    answers = 0
    recent: list[datetime] = []
    for at, answered in sent:
        if answered == reply_to:
            answers += 1
        try:
            when = datetime.fromisoformat(at)
        except ValueError:
            continue
        if when > minute_ago:
            recent.append(when)
    if answers >= REPLIES_PER_MESSAGE:
        return (f"{reply_to} has {answers} answers from this program already: "
                f"a program sends at most {REPLIES_PER_MESSAGE} answers to one message")
    if len(recent) >= MESSAGES_PER_MINUTE:
        wait = max(1, int((min(recent) - minute_ago).total_seconds()) + 1)
        return (f"a program sends at most {MESSAGES_PER_MINUTE} messages a minute: "
                f"this one sent {len(recent)}; try again in {wait} s")
    return ""
