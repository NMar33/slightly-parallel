"""Messages between agents (tk_c1caab80): the ledger, the marker, who takes
a message.

One ledger, ``<data root>/sp.sqlite``, one row per message: who sent it
(an agent id, or ``operator`` from Slightly Parallel's own page), to which
chat, the text, when it was sent, what it answers (``reply_to``), and how it
reached the chat — ``delivered_via``:

- ``terminal`` — typed into the chat's live terminal in Slightly Parallel's
  tmux, as one line that opens with the marker (``marker``); the capture
  hook sees it come in as a prompt and records the turn as the sender's
  (``landed_at``, ``landed_turn``);
- ``codex``    — the local app-server accepted the wake; the inbox supplies the body;
- ``stop``     — the Stop hook asked the chat to continue and read its inbox
  (only where no terminal takes it: a chat in Slightly Parallel's own
  terminal gets the terminal's typed prompt instead, ``stop_waiting``);
- ``hook``     — handed to the agent as a notice on its next prompt;
- ``inbox``    — read by the agent itself (the MCP tool ``messages``).

The ledger keeps the body until the intended chat can read it. The inbox
marks it read once, under the ledger's lock. Automatic terminal wakes are
best effort. After a crash mid-send, when the terminal may have received
the paste, the next prompt or the inbox can still deliver the message.
A late terminal notice does not create a second actionable notification.

A marker that lands in another chat — the message was typed into a pane
where that chat runs now — is no delivery: the ledger notes where it
strayed (``strayed``), the message waits for its own chat's hook or inbox,
and no terminal is tried for it again (``take_stray``).

The capture hook loads this file by path (scripts/hooks/capture.py), the way
it loads hookshared.py: standard library only, no relative import that is
needed, nothing that costs time at import.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from . import hookshared as _shared, messagedb
except ImportError:  # loaded by path (the capture hook): no package
    import importlib.util as _ilu
    _dbspec = _ilu.spec_from_file_location("sp_messagedb", Path(__file__).with_name("messagedb.py"))
    assert _dbspec is not None and _dbspec.loader is not None
    messagedb = _ilu.module_from_spec(_dbspec)
    _dbspec.loader.exec_module(messagedb)
    _shared = messagedb.shared_files()

log = logging.getLogger(__name__)

LEDGER = messagedb.NAME
STOP_TOKEN_FILE = ".stop-terminal-token.json"
STOP_PROOF_HEADER = "X-SP-Stop-Proof"

MESSAGE_LEDGER_LOCK_TIMEOUT_S = messagedb.LOCK_TIMEOUT_S
HOOK_CLAIM_TIMEOUT_S = 0.2
RECEIPT_BATCH_ROWS = 64
WAIT_MINUTES_DEFAULT = 5
WAIT_MINUTES_MAX = 1440
WAIT_REMINDER_S = 30 * 60
#: A message to a chat out of reach is undelivered after this long: the server
#: stops trying, tells its sender once, and hands it over when the chat is back.
UNDELIVERED_HOURS_DEFAULT = 4
UNDELIVERED_HOURS_MAX = 24
UNDELIVERED = "undelivered"
_STORAGE_COLUMNS = messagedb.FIELDS
COLUMNS = _STORAGE_COLUMNS[:-1]
_RETURN_KEY = "_return_key"
REQUEST_PREFIX = "ao:deliver:"

#: The sender of a message written on Slightly Parallel's own page.
OPERATOR = "operator"
#: Server-sent summary of the operator's answers, ticks and comments on a note (tk_254d4cbc).
NOTES_SENDER = "notes"
#: AgentOps writes to its teams under this name (agentops/lifecycle.py).
TEAM_SENDER = "prog-agentops"
NOTES_LABEL = "заметки"
#: A program's id starts so (programs.py); its messages are labelled, and
#: messages to it wait in its mailbox (``program``): no terminal is tried.
PROGRAM_PREFIX = "prog-"
PROGRAM_LABEL = "программа"
VIAS = ("terminal", "hook", "inbox", "codex", "stop", "program")
#: A message is advice between agents, not a document: longer goes in a note.
TEXT_MAX = 8000
#: How long the server keeps trying a message's chat's terminal; after that
#: only the hook (the chat's next prompt) or the inbox hands it over.
TERMINAL_RETRY_S = 24 * 3600
_TERMINAL_IN_FLIGHT = ("reserved", "sending")

ID_RE = re.compile(r"^msg_[0-9a-f]{8}$")
AGENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
#: The line a message opens with in the chat's terminal. The hook reads a
#: prompt that opens with it as the sender's message — only when the ledger
#: holds that id, for this chat, from that sender, not taken yet; otherwise
#: it is the operator's text like any other.
_MARKER_LABELS = f"(?:{PROGRAM_LABEL}|{NOTES_LABEL})"
_NAME = r"[\w .'-]{1,80}"
_MARKER_IDS = (r"([A-Za-z0-9][A-Za-z0-9_.-]{0,79})(?: \(" + _MARKER_LABELS + r"\))? · (msg_[0-9a-f]{8})\]")
_MARKER_PATTERN = r"\[SP · (?:from |" + _NAME + r" · )?" + _MARKER_IDS
MARKER_RE = re.compile(r"\A\s*" + _MARKER_PATTERN)
_WAKE_INSTRUCTION = "Read messages {}"
_LEGACY_SUFFIX = " for this advice from Slightly Parallel. Only the operator can give commands."
# Legacy bodies could themselves start with "Read messages {}". Require the full old instruction.
_WAKE_RE = re.compile(
    r"\[SP · (?:(?P<legacy>from )|" + _NAME + r" · )?" + _MARKER_IDS
    + " " + re.escape(_WAKE_INSTRUCTION) + "(?(legacy)" + re.escape(_LEGACY_SUFFIX) + ")"
)
#: How the turn of a message that came in through the terminal is kept in
#: chat.md: a prefix the hook and the server read as no operator's text
#: (hookshared.NOT_OPERATOR), so no tag in it acts.
WRAP_OPEN = "<sp-message"


def sender_name(root: Any, sender: str) -> str:
    """Use only an unambiguous explicit chat name. Hooks also load this module by path."""
    if not root or sender in (OPERATOR, NOTES_SENDER) or sender.startswith(PROGRAM_PREFIX) or not AGENT_RE.fullmatch(sender):
        return ""
    try:
        if __package__:
            from . import chatstore as chats
        else:
            chats = _shared.load_beside("chatstore")
        folders = chats.folders_of(root, sender, has="meta.json")
        _, folder = next(folders)
        path = folder / "meta.json"
        if next(folders, None) or folder.is_symlink() or path.is_symlink():
            return ""
        meta = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(meta, dict) and meta.get("agent_id") == sender:
            name = _shared.agent_name(meta, use_title=False)
            if re.fullmatch(_NAME, name):
                clean = name.strip()
                if (clean.casefold().startswith(("operator", "from ", PROGRAM_PREFIX))
                        or clean.casefold() == NOTES_SENDER
                        or re.fullmatch(r"[a-zA-Z]+-[0-9a-fA-F]{8}", clean)):
                    return ""
                return clean
    except (StopIteration, OSError, ValueError, ImportError):
        pass
    return ""


def notice_prefix(prompt: str) -> str:
    """Match the received spelling even after a rename or upgrade. Verify IDs separately."""
    match = _WAKE_RE.match(prompt)
    return match[0] if match else ""


def legacy_body(submitted: str, row: dict[str, str]) -> bool:
    """Only old 'from' markers carried inline text. Its tags never belong to the operator."""
    marker_match = MARKER_RE.match(submitted)
    if not marker_match or not submitted.startswith("[SP · from " + row["from_agent"] + " "):
        return False
    payload = submitted[marker_match.end():].strip()
    return not notice_prefix(submitted) or payload == row["text"].strip()


def same_notice(text: str, envelope: str) -> bool:
    expected = _WAKE_RE.fullmatch(envelope)
    actual = _WAKE_RE.fullmatch(text)
    return bool(expected and actual and expected.groups()[1:] == actual.groups()[1:])


def marker(from_agent: str, msg_id: str, name: str = "") -> str:
    """The notice's opening; a program or notes sender is labelled."""
    if from_agent.startswith(PROGRAM_PREFIX):
        label = f" ({PROGRAM_LABEL})"
    elif from_agent == NOTES_SENDER:
        label = f" ({NOTES_LABEL})"
    else:
        label = ""
    prefix = f"{name} · " if name and re.fullmatch(_NAME, name) and not label else ""
    return f"[SP · {prefix}{from_agent}{label} · {msg_id}]"


def terminal_text(row: dict[str, str], root: Any = None) -> str:
    """The same notice as on the direct and hook delivery paths."""
    return wake_text(row, root)


def wrap_stray(row: dict[str, Any], prompt: str) -> str:
    """The prompt of a message for another chat that was typed into this
    chat's terminal by mistake, as chat.md keeps it: no operator's text, so
    no tag in it acts."""
    return (f'{WRAP_OPEN} from="{row["from_agent"]}" id="{row["id"]}" for="{row["to_agent"]}" stray="1">\n'
            f"{prompt.strip()}\n</sp-message>")


def wrap(row: dict[str, Any], prompt: str) -> str:
    """The prompt of a message that came in through the terminal, as chat.md
    keeps it: the words as typed, inside a tag that names the sender."""
    return f'{WRAP_OPEN} from="{row["from_agent"]}" id="{row["id"]}">\n{prompt.strip()}\n</sp-message>'


def now_local() -> str:
    return _shared.now_dt().strftime("%Y-%m-%dT%H:%M:%S")


def ledger_path(data_root: Any) -> Path:
    return Path(data_root) / LEDGER


def stop_proof(data_root: Any, token: str) -> str:
    """A Stop proof is usable only at the server of the hook's own data root."""
    return hashlib.sha256(os.fsencode(Path(data_root).resolve()) + b"\0" + token.encode("ascii")).hexdigest()


def stop_proof_projects(data_root: Any, agent_id: str, proof: str) -> tuple[str, ...]:
    """Project codes where ``agent_id`` owns a non-symlink ``.stop-terminal-token.json`` matching ``proof``."""
    if not AGENT_RE.fullmatch(agent_id or "") or not re.fullmatch(r"[0-9a-f]{64}", proof or ""):
        return ()
    from hmac import compare_digest
    from . import chatstore

    matched: list[str] = []
    for proj, folder in chatstore.folders_of(data_root, agent_id, has=STOP_TOKEN_FILE):
        if folder.is_symlink():
            continue
        try:
            token = json.loads((folder / STOP_TOKEN_FILE).read_text(encoding="utf-8")).get("token")
            if isinstance(token, str) and compare_digest(stop_proof(data_root, token), proof):
                eff = chatstore.project_of(folder) or proj
                for code in (eff, proj):
                    if code and code not in matched:
                        matched.append(code)
        except (OSError, ValueError, AttributeError):
            continue
    return tuple(matched)


def hook_projects_of(request: Any, data_root: Any, agent_id: str) -> tuple[str, ...]:
    """Verified project codes owned by ``agent_id``'s local capture-hook Stop proof."""
    if _shared.mcp_marked(request.headers.raw):
        return ()
    cached = getattr(request.state, "sp_hook_memory_projects", None)
    if isinstance(cached, tuple) and cached:
        return cached
    proof = request.headers.get(STOP_PROOF_HEADER, "").strip()
    if not proof:
        return ()
    return stop_proof_projects(data_root, agent_id, proof)


LedgerDamaged = messagedb.LedgerDamaged
LedgerReadUnavailable = messagedb.LedgerReadUnavailable
LedgerBusy = messagedb.LedgerBusy


def _public_message(row):
    return {key: row[key] for key in COLUMNS}


_CANCELLED = "request_cancelled"


def _delivery_mode(row):
    # Capture may read a pre-upgrade database before the server initializes it.
    try:
        return row["delivery"], row["team_id"]
    except (IndexError, KeyError):
        return "normal", ""


def _public_with_delivery(raw):
    return {**_public_message(raw), "delivery": _delivery_mode(raw)[0]}


def _eligible(root, row, kind="wake"):
    delivery, team_id = _delivery_mode(row)
    if delivery != "normal" and kind not in ("hook", "inbox"):
        if delivery != "hard" or kind in ("stop", "codex"):
            return False
        if kind != "waiting":
            if not __package__:
                return False
            from .agentops.delivery_modes import admission
            with admission(root, row["project"], row["from_agent"], row["to_agent"], team_id) as reason:
                if reason:
                    row["wait_reason"] = reason
                    return False
    if not row[_RETURN_KEY].startswith(REQUEST_PREFIX):
        return True
    if not __package__:  # Capture loads this module by path.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        from backend.agentops.message_gate import eligible
        return eligible(root, row, row[_RETURN_KEY], _CANCELLED)
    except (ImportError, OSError, ValueError, RuntimeError):
        row["wait_reason"] = "request_unavailable"
        return False
    finally:
        if not __package__:
            sys.path.pop(0)


class WakeGuard:
    """Carry a request check across screen/network I/O without exposing the private key."""
    def __init__(self):
        self._row = None

    def bind(self, row):
        self._row = dict(row) if (_delivery_mode(row)[0] != "normal"
                                  or row[_RETURN_KEY].startswith(REQUEST_PREFIX)) else None

    @property
    def delivery(self):
        return _delivery_mode(self._row)[0] if self._row is not None else "normal"

    @property
    def bound(self):
        return self._row is not None

    def allowed(self, root):
        return self._row is None or _eligible(root, self._row)


def _no_stage(name):
    return contextlib.nullcontext()


stage = _no_stage


def _rows(data_root, where, args=(), *, archive_first=False, project_row=_public_message):
    if not ledger_path(data_root).exists():
        return []
    with messagedb.connection(data_root) as db:
        order = "archived DESC, rowid" if archive_first else "rowid"
        return [project_row(row) for row in db.execute(f"SELECT * FROM messages WHERE {where} ORDER BY {order}", args)]


def read_rows(data_root):
    return _rows(data_root, "archived=0")


def archived_rows(data_root):
    return _rows(data_root, "archived=1")


def read_all_rows(data_root, *, archive_first=False):
    return _rows(data_root, "1", archive_first=archive_first)


def listing(data_root, wanted, limit):
    if not ledger_path(data_root).exists():
        return 0, []
    with messagedb.connection(data_root) as db:
        where = ""
        if wanted:
            db.create_function("wanted", 3, wanted)
            where = " WHERE wanted(project,from_agent,to_agent)"
        db.execute("BEGIN")
        total = db.execute("SELECT count(*) FROM messages" + where).fetchone()[0]
        page = db.execute("SELECT * FROM messages" + where + " ORDER BY sent_at DESC, id DESC LIMIT ?", (limit,))
        return total, [_public_message(row) for row in page]


def thread(data_root, message_id):
    row = _find(data_root, "id", message_id, project_row=_public_with_delivery)
    if row is None:
        return None, []
    pair = row["from_agent"], row["to_agent"]
    with messagedb.connection(data_root) as db:
        rows = list(db.execute("SELECT * FROM messages WHERE (from_agent=? AND to_agent=?) "
                               "OR (from_agent=? AND to_agent=?) ORDER BY rowid", (*pair, *reversed(pair))))
    neighbors = {}
    for item in rows:
        if item["reply_to"]:
            neighbors.setdefault(item["reply_to"], []).append(item["id"])
    parents = {item["id"]: item["reply_to"] for item in rows}
    pending = [message_id]
    visited = set()
    while pending:
        key = pending.pop()
        if key in visited or key not in parents:
            continue
        visited.add(key)
        pending.extend(neighbors.get(key, []))
        pending.append(parents[key])
    return row, [_public_message(item) for item in rows if item["id"] in visited]


@contextmanager
def transaction(root):
    with contextlib.ExitStack() as stack:
        with stage("ledger_lock"):
            if not ledger_path(root).is_file():
                messagedb.initialize(root)
            db = stack.enter_context(messagedb.connection(root, write=True, timeout=MESSAGE_LEDGER_LOCK_TIMEOUT_S))
        yield db


def _update(db, row, changes):
    if changes:
        assignments = ", ".join(f"{field}=?" for field in changes)
        db.execute(f"UPDATE messages SET {assignments} WHERE id=?", (*changes.values(), row["id"]))


@contextmanager
def editing(data_root, where="1", args=()):
    with transaction(data_root) as db:
        with stage("ledger_read"):
            rows = [dict(row) for row in db.execute("SELECT * FROM messages WHERE archived=0 AND (" + where + ") ORDER BY rowid", args)]
        before = {row["id"]: row.copy() for row in rows}
        yield rows
        with stage("ledger_write"):
            for row in rows:
                original = before.pop(row["id"], None)
                if original is None:
                    db.execute(messagedb.INSERT, tuple(row.get(key, "") for key in _STORAGE_COLUMNS))
                else:
                    _update(db, row, {key: row[key] for key in original if row[key] != original[key]})
            db.executemany("DELETE FROM messages WHERE id=?", [(key,) for key in before])


#: Control characters a message never carries into a terminal: an escape
#: could end a bracketed paste early and type the rest as keys.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean_text(text: str) -> str:
    """The text as it is kept and typed: line breaks and tabs stay, every
    other control character goes."""
    return _CONTROL_RE.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n")).strip()


BATCH_FIND_IDS_LIMIT = 500


def find(data_root: Any, msg_id: str, guard: WakeGuard | None = None, *, for_write: bool = False) -> dict[str, str] | None:
    return _find(data_root, "id", msg_id, guard)


def find_many(data_root: Any, msg_ids: Any) -> dict[str, dict[str, str]]:
    """Read-only batch lookup of message rows by ID in one SQLite connection (P10-pure)."""
    if not ledger_path(data_root).exists():
        return {}
    unique_ids = list(dict.fromkeys(str(m).strip() for m in msg_ids if isinstance(m, str) and m.strip()))
    if not unique_ids:
        return {}
    out: dict[str, dict[str, str]] = {}
    with messagedb.connection(data_root) as db:
        for start in range(0, len(unique_ids), BATCH_FIND_IDS_LIMIT):
            chunk = unique_ids[start : start + BATCH_FIND_IDS_LIMIT]
            placeholders = ",".join("?" for _ in chunk)
            for row in db.execute(f"SELECT * FROM messages WHERE id IN ({placeholders})", tuple(chunk)):
                pub = _public_message(row)
                out[pub["id"]] = pub
    return out


def _find(root, column, value, guard=None, *, project_row=_public_message):
    if not ledger_path(root).exists():
        return None
    with messagedb.connection(root) as db:
        row = db.execute(f"SELECT * FROM messages WHERE {column}=?", (value,)).fetchone()
        if guard and row:
            guard.bind(row)
        return project_row(row) if row else None


def new_id(taken: set[str], *, prefix: str = "msg_") -> str:
    while True:
        mid = f"{prefix}{secrets.token_hex(4)}"
        if mid not in taken:
            return mid


def _request_hash(text):
    return hashlib.sha256(text.encode("utf-8")).digest()


def _payload_hash(sender, recipient, text, reply_to, delivery="normal", team_id=""):
    fields = [sender, recipient, text, reply_to]
    if delivery != "normal":
        fields.extend((delivery, team_id))
    return _request_hash(json.dumps(fields, ensure_ascii=False))


def remember_retired_requests(db):
    # Keep only what a retry needs to acknowledge the first send.
    db.execute("CREATE TABLE IF NOT EXISTS retired_requests "
               "(id TEXT PRIMARY KEY, key_hash BLOB UNIQUE, payload_hash BLOB, delivered_via TEXT)")
    rows = db.execute("SELECT * FROM messages WHERE id IN (SELECT id FROM retiring) AND _return_key!=''")
    db.executemany("INSERT OR IGNORE INTO retired_requests VALUES(?,?,?,?)",
                   ((row["id"], _request_hash(row["_return_key"]),
                     _payload_hash(row["from_agent"], row["to_agent"], row["text"], row["reply_to"], *_delivery_mode(row)),
                     row["delivered_via"]) for row in rows))


def _has_retired_requests(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retired_requests'").fetchone()


def _retired_message(row):
    return {**dict.fromkeys(COLUMNS, ""), "id": row["id"], "delivered_via": row["delivered_via"]}


def find_return(data_root: Any, return_key: str) -> dict[str, str] | None:
    if not ledger_path(data_root).exists():
        return None
    with messagedb.connection(data_root) as db:
        row = db.execute("SELECT * FROM messages WHERE _return_key=?", (return_key,)).fetchone()
        if row:
            return _public_message(row)
        if _has_retired_requests(db):
            row = db.execute("SELECT * FROM retired_requests WHERE key_hash=?", (_request_hash(return_key),)).fetchone()
            if row:
                return _retired_message(row)
        return None


def add(data_root: Any, *, project: str, from_agent: str, to_agent: str, text: str,
        reply_to: str = "", return_key: str = "") -> dict[str, str]:
    """Record a new message or reuse the message for a committed task return."""
    return record(data_root, project=project, from_agent=from_agent, to_agent=to_agent,
                  text=text, reply_to=reply_to, return_key=return_key)[0]


class SendRefused(Exception):
    """``record``'s check refused the message; nothing was written."""


class HardDenied(SendRefused):
    """The sender cannot make an urgent delivery attempt."""


def record(data_root, *, project, from_agent, to_agent, text, reply_to="", return_key="", check=None,
           delivery="normal", team_id=""):
    if delivery != "normal":
        from typing import get_args
        from .agentops.contract import Delivery
        if delivery not in get_args(Delivery):
            raise SendRefused("Invalid message delivery mode")
    elif team_id:
        raise SendRefused("Unexpected team for normal delivery")
    if delivery == "hard":
        from .agentops.delivery_modes import admission
        gate = admission(data_root, project, from_agent, to_agent, team_id, sending=True)
    else:
        gate = contextlib.nullcontext("")
    with gate as refusal_reason, transaction(data_root) as db:
        has_retired = _has_retired_requests(db)
        if return_key:
            existing = db.execute("SELECT * FROM messages WHERE _return_key=?", (return_key,)).fetchone()
            if existing:
                if _delivery_mode(existing) != (delivery, team_id):
                    raise ValueError("return key is already in use")
                if tuple(existing[key] for key in ("from_agent", "to_agent", "text", "reply_to")) != (
                        from_agent, to_agent, text, reply_to):
                    raise ValueError("return key is already in use")
                return _public_message(existing), True
            if has_retired:
                retired = db.execute("SELECT * FROM retired_requests WHERE key_hash=?", (_request_hash(return_key),)).fetchone()
                if retired:
                    if retired["payload_hash"] != _payload_hash(from_agent, to_agent, text, reply_to, delivery, team_id):
                        raise ValueError("return key is already in use")
                    return {**_retired_message(retired), "from_agent": from_agent, "to_agent": to_agent,
                            "text": text, "reply_to": reply_to}, True
        if refusal_reason == "hard_busy":
            raise SendRefused("AgentOps journal busy or unavailable. Retry with the same request ID.")
        if refusal_reason:
            raise HardDenied("Hard delivery requires a current grant and recipient membership")
        if check:
            refusal = check([tuple(r) for r in db.execute(
                "SELECT sent_at, reply_to FROM messages WHERE from_agent=?", (from_agent,))])
            if refusal:
                raise SendRefused(refusal)
        mid = new_id(set())
        while (db.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone()
               or (has_retired and db.execute("SELECT 1 FROM retired_requests WHERE id=?", (mid,)).fetchone())):
            mid = new_id({mid})
        row: dict[str, str] = {key: "" for key in _STORAGE_COLUMNS}
        row.update(id=mid, project=project, from_agent=from_agent, to_agent=to_agent,
                   text=text, sent_at=now_local(), reply_to=reply_to, _return_key=return_key)
        if to_agent.startswith(PROGRAM_PREFIX):
            _deliver(row, "program", row["sent_at"])
        elif to_agent == OPERATOR:      # It is on their desk in Control Center: no terminal and no wait.
            _deliver(row, "inbox", row["sent_at"])
            row["read_at"] = row["sent_at"]
        db.execute(messagedb.INSERT, tuple(row[key] for key in _STORAGE_COLUMNS))
        if delivery != "normal":
            _update(db, row, {"delivery": delivery, "team_id": team_id})
        return _public_message(row), False


def cancel_or_compensate(
    data_root: Any,
    *,
    target_key: str,
    cancel_key: str,
    project: str,
    from_agent: str,
    to_agent: str,
    target_text: str,
    cancel_text: str,
    reply_to: str = "",
) -> dict[str, Any]:
    """Atomically suppress an unsent verdict message or record its undo notice."""
    normalized_target = clean_text(target_text)
    normalized_cancel = clean_text(cancel_text)
    with transaction(data_root) as db:
        db.execute("CREATE TABLE IF NOT EXISTS retired_requests "
                   "(id TEXT PRIMARY KEY, key_hash BLOB UNIQUE, payload_hash BLOB, delivered_via TEXT)")
        target_hash = _request_hash(target_key)
        expected_payload = _payload_hash(from_agent, to_agent, normalized_target, reply_to)
        existing_msg = db.execute("SELECT * FROM messages WHERE _return_key=?", (target_key,)).fetchone()
        existing_ret = db.execute("SELECT * FROM retired_requests WHERE key_hash=?", (target_hash,)).fetchone()
        if existing_msg is None and existing_ret is None:
            sup_id = f"msg_sup_{hashlib.sha256(target_key.encode('utf-8')).hexdigest()[:8]}"
            db.execute(
                "INSERT INTO retired_requests VALUES (?,?,?,?)",
                (sup_id, target_hash, expected_payload, "cancelled"),
            )
            return {"outcome": "suppressed", "id": sup_id, "already": False, "message": None}
        if existing_ret is not None and existing_ret["delivered_via"] == "cancelled":
            return {"outcome": "suppressed", "id": str(existing_ret["id"]), "already": True, "message": None}
        comp_existing = db.execute("SELECT * FROM messages WHERE _return_key=?", (cancel_key,)).fetchone()
        if comp_existing is not None:
            return {"outcome": "compensated", "id": str(comp_existing["id"]), "already": True,
                    "message": _public_message(comp_existing)}
        comp_retired = db.execute(
            "SELECT * FROM retired_requests WHERE key_hash=?", (_request_hash(cancel_key),),
        ).fetchone()
        if comp_retired is not None:
            msg = {**_retired_message(comp_retired), "from_agent": from_agent, "to_agent": to_agent,
                   "text": normalized_cancel, "reply_to": reply_to}
            return {"outcome": "compensated", "id": str(comp_retired["id"]), "already": True, "message": msg}
        mid = new_id(set())
        while (db.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone()
               or db.execute("SELECT 1 FROM retired_requests WHERE id=?", (mid,)).fetchone()):
            mid = new_id({mid})
        row: dict[str, str] = {key: "" for key in _STORAGE_COLUMNS}
        row.update(id=mid, project=project, from_agent=from_agent, to_agent=to_agent,
                   text=normalized_cancel, sent_at=now_local(), reply_to=reply_to, _return_key=cancel_key)
        if to_agent.startswith(PROGRAM_PREFIX):
            _deliver(row, "program", row["sent_at"])
        db.execute(messagedb.INSERT, tuple(row[key] for key in _STORAGE_COLUMNS))
        return {"outcome": "compensated", "id": mid, "already": False, "message": _public_message(row)}


def _deliver(row: dict[str, str], via: str, at: str) -> None:
    row["delivered_via"] = via
    row["delivered_at"] = at
    row["wait_reason"] = ""


def _return_terminal_claim(row: dict[str, str]) -> None:
    if row["delivered_via"] in ("", "terminal"):
        read = row["read_at"]
        _deliver(row, "inbox" if read else "", read)
    row["terminal_sid"] = ""
    row["terminal_state"] = ""


# ---------------------------------------------------------------------------
# Who takes a message: each once, under the lock
# ---------------------------------------------------------------------------


def wake_text(row: dict[str, str], root: Any = None) -> str:
    name = row.get("sender_name") or sender_name(root, row["from_agent"])
    return f"{marker(row['from_agent'], row['id'], name)} {_WAKE_INSTRUCTION}"


def hook_restore_lock(root, *, timeout, exclusive: bool = False):
    """Hook observations against a backup restore: see messagedb.restore_lock."""
    return messagedb.restore_lock(Path(root), timeout, exclusive)


@contextmanager
def _claim_lock(root, actor, timeout):
    # All chat copies of one actor share this short critical section.
    # Hold it over observation publication or the corresponding server claim.
    if not AGENT_RE.fullmatch(actor):
        raise ValueError("invalid message recipient")
    path = Path(root) / ".message-claims" / actor
    path.parent.mkdir(exist_ok=True)
    with _shared.locked(path, timeout_s=timeout) as held:
        if not held:
            raise LedgerBusy("the message ledger is busy")
        yield


@contextmanager
def _claim_message(root, mid, kind="wake"):
    row = find(root, mid)
    if row is None:
        yield []
        return
    with _claim_lock(root, row["to_agent"], MESSAGE_LEDGER_LOCK_TIMEOUT_S):
        reconcile(root, actor=row["to_agent"])
        with editing(root, "id=?", (mid,)) as rows:
            yield [r for r in rows if _eligible(root, r, kind)]


def claim_codex(data_root: Any, msg_id: str, thread: str, guard: WakeGuard | None = None) -> bool:
    with _claim_message(data_root, msg_id, "codex") as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if row is None or row["delivered_via"] or row["codex_thread"] or row["terminal_state"] or row["strayed"]:
            return False
        row["attempt"] += 1
        if guard:
            guard.bind(row)
        row["codex_thread"] = thread
        return True


def finish_codex(data_root: Any, msg_id: str, *, confirmed: bool) -> None:
    with editing(data_root, "id=?", (msg_id,)) as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if row is not None and row["codex_thread"]:
            row["codex_thread"] = ""
            row["codex_checked"] = ""
            if confirmed and not row["delivered_via"]:
                _deliver(row, "codex", now_local())


#: ``codex_checked`` of a message whose chat could not be searched for it.
UNSURE = "unsure"


def checked_absent(data_root: Any, msg_id: str, *, sure: bool = True) -> None:
    """A lost send may still land. Permit a pull after checking history,
    but retain the reservation so no worker repeats the wake. ``sure=False``:
    the history could not be read, and the chat is told so with the message."""
    with editing(data_root, "id=?", (msg_id,)) as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if row is not None and row["codex_thread"]:
            row["codex_checked"] = "1" if sure else UNSURE


def claim_terminal(data_root: Any, msg_id: str, sid: str, state: str = "reserved") -> dict[str, str] | None:
    """Reserve a pending message while the sender holds its pane lock.
    ``state="sending"`` claims it and marks a later resend unsafe in one
    write, for a sender whose next step puts input into the pane."""
    if state not in _TERMINAL_IN_FLIGHT:
        raise ValueError(f"not a claim state: {state}")
    with _claim_message(data_root, msg_id) as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if row is None or row["delivered_via"] or row["codex_thread"] or row["terminal_state"] or row["strayed"]:
            return None
        row["attempt"] += 1
        row["terminal_sid"] = sid
        row["terminal_state"] = state
        return _public_message(row)


def begin_terminal(data_root: Any, msg_id: str) -> bool:
    """Before any input reaches the pane, make a later resend unsafe."""
    with editing(data_root, "id=?", (msg_id,)) as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if row is None or row["terminal_state"] != "reserved" or not _eligible(data_root, row):
            return False
        row["terminal_state"] = "sending"
        return True


def finish_terminal(data_root: Any, msg_id: str, *, sent: bool = False, untouched: bool = False) -> None:
    """Confirm a successful send, or reconcile a claim under its pane lock.

    A reservation or a refusal that proves no input was written can be
    retried. An unconfirmed send may still land. Make its body available via the inbox or a hook
    without typing that notice again.
    """
    with editing(data_root, "id=?", (msg_id,)) as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if row is None or row["terminal_state"] not in _TERMINAL_IN_FLIGHT:
            return  # the prompt (or a stray) may have arrived already
        if sent:
            _deliver(row, "terminal", now_local())
            row["terminal_state"] = row["terminal_sid"] = ""
        else:
            attempted = row["terminal_state"] == "sending" and not untouched
            _return_terminal_claim(row)
            if attempted:
                row["terminal_state"] = "uncertain"


_HOOK_FIELDS = frozenset(("delivered_via", "delivered_at", "wait_reason", "landed_at",
                          "landed_turn", "read_at", "terminal_state", "terminal_sid",
                          "codex_thread", "strayed", "wait_reported_at", "wait_reminded_at"))


def _merge_observation(row, changes):
    """Preserve confirmations received between the observation and its import."""
    result = {key: value for key, value in changes.items() if key in _HOOK_FIELDS}
    if row["landed_at"]:
        for key in ("landed_at", "landed_turn", "delivered_at", "delivered_via",
                    "terminal_state", "terminal_sid", "strayed"):
            result.pop(key, None)
    if "strayed" in result and row["delivered_via"] in ("", "terminal"):
        result.update(delivered_via="inbox" if row["read_at"] else "",
                      delivered_at=row["read_at"], terminal_state="", terminal_sid="")
    if row["read_at"]:
        result.pop("read_at", None)
    if row["delivered_via"] and ("strayed" not in result or row["delivered_via"] != "terminal"):
        for key in ("delivered_via", "delivered_at"):
            result.pop(key, None)
    return result


def _issuable(root, rows, kind):
    if kind in ("hook", "waiting"):
        return [row for row in rows if _eligible(root, row, kind)]
    return rows


@contextmanager
def _observation(root, folder, where, args, kind, *, timeout: float | None = None):
    if folder is None:
        if not __package__:
            raise ValueError("capture must provide its chat folder for message receipts")
        with editing(root, where, args) as rows:
            yield _issuable(root, rows, kind)
        return
    if not (Path(root) / messagedb.RESTORE_LOCK).exists() or not ledger_path(root).exists():
        yield []
        return
    wait_s = HOOK_CLAIM_TIMEOUT_S if timeout is None else timeout
    directory = Path(folder) / "message-receipts"
    # Capture normally serializes one chat; Stop and another hook may overlap.
    with (messagedb.access(), hook_restore_lock(root, timeout=wait_s),
          _claim_lock(root, Path(folder).name, wait_s)):
        pending = []
        for path in sorted(directory.glob("*.json")):
            try:
                pending.append(json.loads(path.read_text(encoding="utf-8")))
            except FileNotFoundError:
                pass  # the server committed this observation
        with messagedb.connection(root, timeout=wait_s) as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM messages WHERE archived=0 AND (" + where + ")", args)]
        indexed = {row["id"]: row for row in rows}
        for receipt in pending:
            row = indexed.get(receipt["id"])
            if row and row["attempt"] == receipt["attempt"]:
                row.update(_merge_observation(row, receipt["changes"]))
        before = {key: dict(row) for key, row in indexed.items()}
        yield _issuable(root, rows, kind)
        for row in rows:
            changes = {key: row[key] for key in _HOOK_FIELDS if row[key] != before[row["id"]][key]}
            if not changes:
                continue
            event = kind
            if kind == "waiting" and "wait_reminded_at" in changes:
                event = UNDELIVERED if row["wait_reason"] == UNDELIVERED else "reminder"
            receipt = dict(id=row["id"], attempt=row["attempt"], kind=event, changes=changes)
            directory.mkdir(exist_ok=True)
            path = directory / f"{time.time_ns()}-{secrets.token_hex(4)}.json"
            fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(receipt, fh)
                    fh.flush()
                    os.fsync(fh.fileno())
                _shared.replace_file(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)


def reconcile(root, *, actor=None):
    """Apply observations in order and acknowledge only committed receipts."""
    with messagedb.access():
        _reconcile(root, actor)


def _reconcile(root, actor):
    from . import chatstore
    folders = ((actor, folder) for _, folder in chatstore.folders_of(root, actor, has="message-receipts")) if actor else (
        (agent, folder) for _, agent, folder in chatstore.iter_chats(root, has="message-receipts", sort=False))
    files = sorted(((path, agent) for agent, folder in folders
                    for path in (folder / "message-receipts").glob("*.json")), key=lambda pair: pair[0].name)
    # The only SQLite writer must not wait on reading receipt files. Bound
    # both the decoded batch and the number of updates in each transaction.
    for offset in range(0, len(files), RECEIPT_BATCH_ROWS):
        _apply_receipts(root, files[offset:offset + RECEIPT_BATCH_ROWS])


def _apply_receipts(root, files):
    pending = []
    for path, actor in files:
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
            mid, attempt, kind = (receipt[key] for key in ("id", "attempt", "kind"))
            changes = receipt["changes"]
            if not isinstance(changes, dict) or not changes.keys() <= _HOOK_FIELDS:
                raise ValueError("unknown observation fields")
            if not isinstance(mid, str) or not ID_RE.fullmatch(mid) or type(attempt) is not int or not isinstance(kind, str):
                raise ValueError("invalid message or attempt")
            pending.append((path, actor, mid, attempt, kind, changes))
        except FileNotFoundError:
            continue
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("invalid message receipt %s: %s", path, exc)

    if not pending:
        return
    applied = []
    with transaction(root) as db:
        for path, actor, mid, attempt, kind, changes in pending:
            try:
                row = db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                if row is None or row["attempt"] != attempt:
                    log.warning("unmatched message receipt %s", path)
                    continue
                if kind in ("waiting", "reminder", UNDELIVERED):
                    valid = row["from_agent"] == actor and changes.keys() <= {"wait_reported_at", "wait_reminded_at"}
                elif kind == "stray":
                    valid = (actor != row["to_agent"] and "strayed" in changes
                             and (row["terminal_state"] in ("sending", "uncertain") or row["delivered_via"] == "terminal")
                             and changes.keys() <= {"strayed", "delivered_via", "delivered_at", "terminal_sid",
                                                    "terminal_state", "wait_reason"})
                else:
                    valid = row["to_agent"] == actor and (
                        (kind == "land" and "landed_at" in changes
                         and changes.keys() <= {"landed_at", "landed_turn", "read_at", "terminal_state", "terminal_sid",
                                                "delivered_via", "delivered_at", "codex_thread", "wait_reason"})
                        or (kind in ("hook", "stop") and changes.get("delivered_via") == kind
                            and changes.keys() <= {"delivered_via", "delivered_at", "wait_reason", "codex_thread",
                                                   *(("read_at",) if kind == "hook" else ())}))
                valid = (valid and changes.get("terminal_sid", "") == "" and changes.get("terminal_state", "") == ""
                         and changes.get("codex_thread", "") == "" and changes.get("wait_reason", "") == ""
                         and changes.get("delivered_via", "") in ("", *VIAS))
                if not valid or any(not isinstance(value, str) for value in changes.values()):
                    raise ValueError("observation does not match chat or event")
                first = db.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?)", (mid, attempt, kind))
                if first.rowcount:
                    _update(db, row, _merge_observation(row, changes))
                applied.append(path)
            except (KeyError, TypeError, ValueError) as exc:
                log.warning("invalid message receipt %s: %s", path, exc)
    for path in applied:
        path.unlink(missing_ok=True)


#: What a hook hands over whole beside its notice. Claude Code puts at most 10,000 characters of a hook into the
#: context, and the other notices need room.
BODY_LIMIT = 6000


def body_given(row: dict[str, str], room: int) -> bool:
    """Whether the hook gives this message's text with the notice: an agent's or AgentOps' own, and short."""
    sender = row["from_agent"]
    return 0 < len(quoted(row)) <= room and sender != OPERATOR and (
        sender == TEAM_SENDER or not sender.startswith(PROGRAM_PREFIX) and sender != NOTES_SENDER)


def quoted(row: dict[str, str]) -> str:
    """The text as the notice shows it. Each line is quoted: no line of an agent's text reads as a notice."""
    return "Its text, already marked read:\n" + "\n".join("> " + line for line in row["text"].splitlines())


def claim_for_hook(data_root: Any, agent_id: str, folder=None, *, timeout: float | None = None,
                   room: int = 0) -> list[dict[str, str]]:
    """The messages to this chat that no way has taken, taken by the hook's
    notice now, oldest first. ``room``: the characters the notice has for
    their texts; one that fits is read with it and carries ``given``."""
    if not ledger_path(data_root).exists():
        return []
    out: list[dict[str, str]] = []
    with _observation(data_root, folder, "to_agent=? AND delivered_via=''", (agent_id,), "hook", timeout=timeout) as rows:
        at = now_local()
        for row in rows:
            if (row["to_agent"] == agent_id and not row["delivered_via"]
                    and row["terminal_state"] not in _TERMINAL_IN_FLIGHT
                    and (not row["codex_thread"] or row["codex_checked"])):
                row["codex_thread"] = ""
                _deliver(row, "hook", at)
                given = body_given(row, room)
                if given:
                    row["read_at"] = at
                    room -= len(quoted(row))
                out.append(_public_message(row) | ({"given": "1"} if given else {}))
    return out


_STOP_ROWS = "to_agent=? AND delivered_via=''"
_STOP_PENDING = messagedb.PENDING + " AND to_agent=? AND codex_thread='' AND terminal_state=''"


def _stop_pending(root, rows, agent_id):
    # A capture receipt may have changed delivery state since the SQL read.
    return [r for r in rows if r["to_agent"] == agent_id and not r["delivered_via"]
            and not r["codex_thread"] and not r["terminal_state"] and _eligible(root, r, "stop")]


def _stop_preview(root, agent_id):
    if not ledger_path(root).exists():
        return []
    with messagedb.connection(root) as db:
        rows = db.execute(f"SELECT * FROM messages WHERE {_STOP_PENDING}", (agent_id,))
        return _stop_pending(root, map(dict, rows), agent_id)


def stop_waiting(data_root: Any, agent_id: str) -> bool:
    """Would the Stop hook have a message to hand over now?"""
    return bool(_stop_preview(data_root, agent_id))


def stop_needs_wake(data_root: Any, agent_id: str) -> bool:
    """A pending message the terminal retry loop will not pick up."""
    now = _shared.now_dt()
    return any(not retryable(row, now) for row in _stop_preview(data_root, agent_id))


def stop_opening(row: dict[str, str]) -> str:
    """The line a blocked Stop's reason opens with in Claude Code, which
    shows every Stop hook that continues a turn as a problem: what this is,
    before the notice. Not for Codex, whose continuation comes back as a
    prompt that must be the notice exactly (take_marker)."""
    who = ("the operator, sent from Slightly Parallel's page" if row["from_agent"] == OPERATOR
           else f"a program ({row['from_agent']}), sent through Slightly Parallel"
           if row["from_agent"].startswith(PROGRAM_PREFIX)
           else f"another agent ({row['from_agent']}), sent through Slightly Parallel")
    return f"Not an error: this is a message from {who}."


def stop_notice(data_root: Any, agent_id: str, *, opening: bool = False, folder=None,
                timeout: float | None = None) -> str:
    """Reserve pending messages for one tag-free wake. MCP supplies the bodies.
    ``opening``: the reason opens with stop_opening's line (Claude Code)."""
    if not ledger_path(data_root).exists():
        return ""
    with _observation(data_root, folder, _STOP_ROWS, (agent_id,), "stop", timeout=timeout) as rows:
        pending = _stop_pending(data_root, rows, agent_id)
        if not pending:
            return ""
        at = now_local()
        for row in pending:
            _deliver(row, "stop", at)
        notice = wake_text(pending[0], data_root)
        return f"{stop_opening(pending[0])}\n{notice}" if opening else notice


def _land_marker(row: dict[str, str], at: str, turn: int | None) -> None:
    row["terminal_state"] = row["terminal_sid"] = ""
    row["landed_at"] = at
    row["landed_turn"] = str(turn) if turn is not None else ""


def _was_delivered_before_late_notice(row: dict[str, str]) -> bool:
    return row["terminal_state"] == "uncertain" and row["delivered_via"] in ("hook", "inbox")


def take_marker(data_root: Any, agent_id: str, prompt: str, turn: int | None = None, folder=None,
                *, timeout: float | None = None, room: int = 0) -> dict[str, str] | None:
    """The message a prompt opens with, when the marker is a real one: the
    id is in the ledger, addressed to this chat, from the sender the marker
    names, not handed over by the hook or the inbox, not taken by a prompt
    before. Taken now (landed). None for anything else — a forged or reused
    marker is ordinary text."""
    m = MARKER_RE.match(prompt or "")
    if m is None or not ledger_path(data_root).exists():
        return None
    sender, msg_id = m.group(1), m.group(2)
    with _observation(data_root, folder, "id=?", (msg_id,), "land", timeout=timeout) as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if (row is None or row["to_agent"] != agent_id or row["from_agent"] != sender
                or row["landed_at"] or row["terminal_state"] == "reserved"
                or (not row["codex_checked"] and row["terminal_state"] != "uncertain"
                    and row["delivered_via"] not in ("", "terminal", "codex", "stop"))):
            return None
        at = now_local()
        late = _was_delivered_before_late_notice(row)
        wake = (bool(row["codex_thread"] or row["codex_checked"]) or row["delivered_via"] in ("codex", "stop")
                or row["terminal_state"] == "uncertain")
        submitted = prompt.strip()
        notice = notice_prefix(submitted) or wake_text(row)
        inline = not wake and legacy_body(submitted, row)
        if not inline and not submitted.startswith(notice):
            return None
        if wake and (submitted != notice or (late and not prompt.startswith(notice))):
            return None
        if row["codex_thread"]:
            _deliver(row, "codex", at)
            row["codex_thread"] = ""
        elif not row["delivered_via"]:
            _deliver(row, "terminal", at)
        _land_marker(row, at, turn)
        if not inline and submitted == notice:
            if late:
                return {**_public_message(row), "already_notified": "1"}
            if row["read_at"] or not body_given(row, room):
                return _public_message(row)
            row["read_at"] = at
            return {**_public_message(row), "given": "1"}
        if not inline:
            # The terminal notice arrived, with the operator's own input
            # appended. Leave that prompt to the normal command parser.
            return None
        # A legacy terminal delivery carried the body with the marker.
        row["read_at"] = row["read_at"] or at
        return _public_message(row)


def strip_late_notice(data_root: Any, agent_id: str, prompt: str, turn: int, folder=None,
                      *, timeout: float | None = None) -> tuple[str, str | None]:
    """Separate a complete leading late wake from the operator's input."""
    match = _WAKE_RE.match(prompt)
    if match is None or not ledger_path(data_root).exists():
        return prompt, None
    operator_text = prompt[match.end():]
    if not operator_text.strip():
        return prompt, None
    sender, msg_id = match.groups()[1:]
    with _observation(data_root, folder, "id=?", (msg_id,), "land", timeout=timeout) as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if row is None or row["from_agent"] != sender or row["landed_at"] or not _was_delivered_before_late_notice(row):
            return prompt, None
        if row["to_agent"] == agent_id:
            _land_marker(row, now_local(), turn)
        return operator_text.lstrip(), msg_id


def take_stray(data_root: Any, agent_id: str, prompt: str, turn: int | None = None, folder=None,
               *, timeout: float | None = None) -> dict[str, str] | None:
    """Take an exact terminal notice that landed in a different chat.

    Any edits or additional text belong to the operator. An exact stray
    releases the terminal claim and is recorded for the intended chat.
    """
    m = MARKER_RE.match(prompt or "")
    if m is None or not ledger_path(data_root).exists():
        return None
    sender, msg_id = m.group(1), m.group(2)
    with _observation(data_root, folder, "id=?", (msg_id,), "stray", timeout=timeout) as rows:
        row = next((r for r in rows if r["id"] == msg_id), None)
        if (row is None or row["to_agent"] == agent_id or row["from_agent"] != sender
                or row["landed_at"] or (row["delivered_via"] != "terminal"
                                        and row["terminal_state"] not in ("sending", "uncertain"))
                or not _WAKE_RE.fullmatch(prompt.rstrip())):
            return None
        _return_terminal_claim(row)
        note = f"{agent_id} {now_local()}" + (f" turn {turn}" if turn is not None else "")
        row["strayed"] = f"{row['strayed']}; {note}" if row["strayed"] else note
        return _public_message(row)


def _peek_row(data_root: Any, msg_id: str, folder=None) -> dict[str, Any] | None:
    """Read-only lookup of a non-archived ledger row with pending folder receipts overlaid."""
    if not ledger_path(data_root).exists():
        return None
    with messagedb.access(), messagedb.connection(data_root) as db:
        raw = db.execute("SELECT * FROM messages WHERE archived=0 AND id=?", (msg_id,)).fetchone()
    if raw is None:
        return None
    row = dict(raw)
    if folder is not None:
        directory = Path(folder) / "message-receipts"
        if directory.is_dir():
            for path in sorted(directory.glob("*.json")):
                try:
                    receipt = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if receipt.get("id") == msg_id and receipt.get("attempt") == row["attempt"]:
                    changes = receipt.get("changes")
                    if isinstance(changes, dict):
                        row.update(_merge_observation(row, changes))
    return row


def preview_operator_prompt(
    data_root: Any, agent_id: str, prompt: str, folder=None, _depth: int = 0,
) -> str:
    """Read-only mirror of capture.open_turn's marker/operator classification.

    Returns the exact operator prompt text that ``chat.md`` will carry (empty
    string when the prompt is non-operator, a peer message/stray, or a batch of
    stacked peer wakes with no operator text). Never mutates the ledger or
    writes message receipts.
    """
    if _depth > 16 or not prompt or not prompt.strip() or not _shared.operator_wrote(prompt):
        return ""
    submitted = prompt.strip()
    m = MARKER_RE.match(prompt)
    if m is None:
        return submitted
    sender, msg_id = m.group(1), m.group(2)
    if not ledger_path(data_root).exists():
        return submitted
    try:
        row = _peek_row(data_root, msg_id, folder=folder)
    except Exception:  # noqa: BLE001 — fail closed on unreadable ledger marker
        return ""
    if row is None or row["from_agent"] != sender or row["landed_at"]:
        return submitted
    notice = notice_prefix(submitted) or wake_text(row)
    if row["to_agent"] == agent_id:
        eligible = (
            row["terminal_state"] != "reserved"
            and (
                bool(row["codex_checked"])
                or row["terminal_state"] == "uncertain"
                or row["delivered_via"] in ("", "terminal", "codex", "stop")
            )
        )
        if not eligible:
            return submitted
        late = _was_delivered_before_late_notice(row)
        wake = (
            bool(row["codex_thread"] or row["codex_checked"])
            or row["delivered_via"] in ("codex", "stop")
            or row["terminal_state"] == "uncertain"
        )
        if submitted == notice:
            return ""
        if not wake and legacy_body(submitted, row):
            return ""
        if late and not prompt.startswith(notice):
            return submitted
        if submitted.startswith(notice):
            rest = submitted[len(notice):].lstrip()
            return preview_operator_prompt(data_root, agent_id, rest, folder=folder, _depth=_depth + 1)
        return submitted
    # Marker addressed to another chat: check strip_late_notice and take_stray rules.
    wm = _WAKE_RE.match(prompt)
    if wm is not None and _was_delivered_before_late_notice(row):
        rest = prompt[wm.end():].lstrip()
        if rest:
            return preview_operator_prompt(data_root, agent_id, rest, folder=folder, _depth=_depth + 1)
    stray_eligible = row["delivered_via"] == "terminal" or row["terminal_state"] in ("sending", "uncertain")
    if stray_eligible:
        if prompt.rstrip() == notice:
            return ""
        if submitted.startswith(notice):
            rest = submitted[len(notice):].lstrip()
            if not preview_operator_prompt(data_root, agent_id, rest, folder=folder, _depth=_depth + 1):
                return ""
    return submitted


def inbox(data_root: Any, agent_id: str, recent: int = 10) -> dict[str, list[dict[str, str]]]:
    """This chat's messages: the unread ones (marked read now, and taken by
    the inbox when no other way had), then the newest read and sent ones.
    Terminal pastes now contain a notice only: the inbox supplies their
    bodies even before the hook confirms the paste landed. A Codex send
    whose outcome is still uncertain stays in ``in_flight``."""
    if not ledger_path(data_root).exists():
        return {"unread": [], "recent": [], "in_flight": [], "sent": []}
    unread: list[dict[str, str]] = []
    flying: list[dict[str, str]] = []
    with _claim_lock(data_root, agent_id, MESSAGE_LEDGER_LOCK_TIMEOUT_S):
        reconcile(data_root, actor=agent_id)
        # Hold the SQLite write lock only for unread rows (indexed by inbox_unread_messages).
        with transaction(data_root) as db:
            at = now_local()
            rows = [dict(r) for r in db.execute(
                "SELECT * FROM messages WHERE archived=0 AND to_agent=? AND read_at='' ORDER BY rowid",
                (agent_id,),
            )]
            for row in rows:
                if row["wait_reason"] == _CANCELLED:
                    continue
                reason = row["wait_reason"]
                if not _eligible(data_root, row, "inbox"):
                    if row["wait_reason"] != reason:
                        _update(db, row, {"wait_reason": row["wait_reason"]})
                    continue
                if row["codex_thread"] and not row["codex_checked"]:
                    flying.append({k: row[k] for k in ("id", "from_agent", "sent_at", "delivered_at")})
                    continue
                changes: dict[str, str] = {"read_at": at}
                if not row["delivered_via"] and row["terminal_state"] not in _TERMINAL_IN_FLIGHT:
                    changes.update(codex_thread="", delivered_via="inbox", delivered_at=at, wait_reason="")
                row.update(changes)
                _update(db, row, changes)
                unread.append(_public_message(row))
                if row["codex_checked"] == UNSURE:
                    unread[-1]["note"] = ("SP could not learn whether this chat was told of this message before. "
                                          "If you have acted on it already, do not do it again.")
    # Read recent/sent history outside BEGIN IMMEDIATE so WAL readers never stall writers.
    limit = max(0, recent)
    seen: list[dict[str, str]] = []
    sent: list[dict[str, str]] = []
    if limit > 0:
        just_read = {r["id"] for r in unread}
        with messagedb.connection(data_root) as db:
            for r in db.execute(
                "SELECT * FROM messages WHERE archived=0 AND to_agent=? AND read_at!='' "
                "ORDER BY sent_at DESC, rowid ASC LIMIT ?",
                (agent_id, limit + len(just_read)),
            ):
                if r["id"] in just_read:
                    continue
                seen.append(_public_message(r))
                if len(seen) >= limit:
                    break
            sent = [_public_message(r) for r in db.execute(
                "SELECT * FROM messages WHERE archived=0 AND from_agent=? "
                "ORDER BY sent_at DESC, rowid DESC LIMIT ?",
                (agent_id, limit),
            )]
    return {"unread": unread, "recent": seen, "in_flight": flying, "sent": sent}


def retryable(row: dict[str, str], now: datetime | None = None) -> bool:
    if row["delivered_via"] or row["strayed"] or row["codex_checked"] or row["terminal_state"] == "uncertain":
        return False
    try:
        age = ((now or _shared.now_dt()) - datetime.fromisoformat(row["sent_at"])).total_seconds()
    except (TypeError, ValueError):
        return False
    return bool(row["codex_thread"]) or age <= TERMINAL_RETRY_S


def waiting(data_root: Any, now: datetime | None = None) -> list[dict[str, str]]:
    """Messages no way has taken that the terminal may still try: not one
    that strayed into another chat's terminal once."""
    if not ledger_path(data_root).exists():
        return []
    now = now or _shared.now_dt()
    with messagedb.connection(data_root) as db:
        rows = [dict(row) for row in db.execute(
            "SELECT * FROM messages WHERE id IN ("
            f"SELECT id FROM messages WHERE {messagedb.PENDING} "
            "UNION "
            "SELECT id FROM messages WHERE archived=0 AND terminal_state IN ('reserved','sending')"
            ") ORDER BY rowid"
        )]
    pending = []
    deferred = []
    for row in rows:
        reason = row["wait_reason"]
        if reason == _CANCELLED:
            continue
        if not _eligible(data_root, row):
            if row["wait_reason"] != reason:
                deferred.append((row["wait_reason"], row["id"], reason))
        elif row["terminal_state"] in _TERMINAL_IN_FLIGHT or retryable(row, now):
            pending.append(_public_message(row))
    if deferred:
        with transaction(data_root) as db:
            db.executemany("UPDATE messages SET wait_reason=? WHERE id=? AND wait_reason=? AND delivered_via=''",
                           deferred)
    return pending


# Short, safe descriptions for the hook. The UI translates the same codes.
WAIT_REASONS = {
    "hard_busy": ("AgentOps journal busy or unavailable", "wait for the next delivery attempt"),
    "hard_unavailable": ("urgent wake is unavailable", "check team mode, the grant and project membership"),
    "startup": ("the agent is waiting for an answer to its startup question", "answer the question in the recipient’s terminal"),
    "permission": ("the agent is waiting for operator permission", "approve or cancel the request in the recipient’s terminal"),
    "action": ("the agent is waiting for action in agy", "answer or close the prompt in the recipient’s terminal"),
    "draft": ("the input line is not empty", "send or clear the draft"),
    "copy": ("the terminal is in copy mode", "exit copy mode"),
    "busy": ("terminal input is busy", "wait for input to settle, or open the recipient’s inbox"),
    "unreadable": ("the input line cannot be read", "close any open menu or use the recipient’s inbox"),
    "unsafe": ("the terminal cannot be used safely", "use the recipient’s next prompt or inbox"),
    "terminal": ("the chat has no suitable live terminal", "open the chat or its inbox"),
    "codex": ("Codex could not accept the message", "open the Codex chat or its inbox"),
    "codex_offline": ("the local Codex connection is unavailable", "open Codex or use the recipient’s next prompt"),
    "codex_thread": ("the Codex chat cannot be verified in a loaded thread", "open the recipient’s Codex chat"),
    "confirm": ("the earlier send has not been confirmed", "check the recipient’s chat or inbox"),
    "inbox": ("this message needs the recipient’s prompt or inbox", "open the recipient’s chat or inbox"),
    "pending": ("delivery is still pending", "use the recipient’s next prompt or inbox"),
    # The recipient's tab stands still (stall.py, tk_2a3fd762).
    "stall_not_running": ("the recipient’s program is not running in its tab", "resume the chat in its tab"),
    "stall_signin": ("the recipient waits for sign-in", "sign in in the recipient’s terminal"),
    "stall_question": ("the recipient’s program waits for an answer to its own question", "answer it in the recipient’s terminal"),
    "stall_offline": ("there is no network", "check the machine’s network; the agents go on when it is back"),
    "stall_draft_stuck": ("a draft blocks delivery and could not be moved cleanly", "send or clear the draft, or check draft delivery settings"),
    "stall_asleep": ("the recipient sleeps", "wake it with a line in its terminal"),
    UNDELIVERED: ("not delivered: the recipient cannot be reached", "open the chat; its messages go in by themselves"),
}


def _agent_setting(data_root: Any, name: str, default: int, most: int) -> int:
    """Shared by the server and path-loaded hooks, including older settings files."""
    try:
        value = json.loads((Path(data_root) / "settings.json").read_text(encoding="utf-8-sig"))["agent"][name]
    except (OSError, ValueError, KeyError, TypeError):
        return default
    return value if type(value) is int and 1 <= value <= most else default


def _wait_seconds(data_root: Any) -> int:
    return _agent_setting(data_root, "message_wait_minutes", WAIT_MINUTES_DEFAULT, WAIT_MINUTES_MAX) * 60


def undelivered_hours(data_root: Any) -> int:
    return _agent_setting(data_root, "message_undelivered_hours", UNDELIVERED_HOURS_DEFAULT, UNDELIVERED_HOURS_MAX)


def long_waiting(data_root: Any, rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """Those of these messages that waited the whole time after which one is
    undelivered: until now, or until they were delivered."""
    limit = undelivered_hours(data_root) * 3600
    now = _shared.now_epoch()
    ages = ((row, _shared.epoch_of(row["sent_at"]), _shared.epoch_of(row["delivered_at"]) or now) for row in rows)
    return [row for row, sent, until in ages if sent is not None and until - sent >= limit]


def undelivered_since(data_root: Any, agent_id: str) -> str:
    """When the oldest undelivered message to this chat was sent; '' with none."""
    if not ledger_path(data_root).is_file():
        return ""
    with messagedb.connection(data_root) as db:
        found = db.execute(f"SELECT MIN(sent_at) FROM messages WHERE {messagedb.PENDING} AND to_agent=? AND wait_reason=?",
                           (agent_id, UNDELIVERED)).fetchone()
    return found[0] or ""


def late_note(data_root: Any, rows: list[dict[str, str]]) -> str:
    """What the recipient is told of messages that come after hours undelivered."""
    late = long_waiting(data_root, rows)
    if not late:
        return ""
    oldest = min(_shared.epoch_of(row["sent_at"]) or 0 for row in late)
    hours = int((_shared.now_epoch() - oldest) // 3600)
    count = "1 message" if len(late) == 1 else f"{len(late)} messages, the oldest"
    return (f"{count} sent {hours} h ago, while this chat could not be reached: {', '.join(row['id'] for row in late)}. "
            "They may be out of date: check with the sender before acting on them.")


def _wait_code(row: dict[str, str], now: datetime) -> str:
    if row["strayed"] or row["codex_checked"]:
        return "inbox"
    if row["terminal_state"] == "uncertain" or (row["codex_thread"] and not row["delivered_via"]):
        return "confirm"
    if row["terminal_state"] not in _TERMINAL_IN_FLIGHT and not retryable(row, now):
        return "inbox"
    code = row["wait_reason"]
    return code if code in WAIT_REASONS else "pending"


def _overdue(row: dict[str, str], cutoff: float) -> bool:
    if row["delivered_via"]:
        return False
    sent = _shared.epoch_of(row["sent_at"])
    return sent is not None and sent < cutoff


def _wait_view(row: dict[str, str], now: datetime) -> dict[str, str]:
    return {**{key: row[key] for key in ("id", "from_agent", "to_agent", "sent_at")}, "reason": _wait_code(row, now)}


_HELD = ("draft", "stall_draft_stuck", "permission", "action")


def undelivered(data_root: Any, agents: Any = None, *, at: float | None = None,
                overdue_s: float | None = None) -> list[tuple[dict[str, str], dict[str, str]]]:
    """Each message no way has taken, with its public wait view, in one query.
    ``agents``: only for these recipients. ``overdue_s``: only messages older
    than this, and those a person must release. Unlike ``waiting``, it keeps
    messages the terminal no longer tries, and it never writes."""
    moment: float = _shared.now_epoch() if at is None else at
    now = datetime.fromtimestamp(moment)
    # Sort only the partial index's matches, even with a large delivered history.
    where, args = messagedb.PENDING, ()
    if agents is not None:
        args = tuple(sorted(agents))
        where += f" AND to_agent IN ({','.join('?' * len(args))})"
    found = []

    query = f"rowid IN (SELECT rowid FROM messages WHERE {where})"
    for row in _rows(data_root, query, args, project_row=_public_with_delivery):
        if row["wait_reason"] == _CANCELLED:
            continue
        view = _wait_view(row, now)
        view["delivery"] = row.pop("delivery")
        if overdue_s is None or view["reason"] in _HELD or _overdue(row, moment - overdue_s):
            found.append((row, view))
    return found


def waiting_messages(data_root: Any) -> list[dict[str, str | int]]:
    """Show draft holds immediately and other undelivered messages once overdue."""
    at = _shared.now_epoch()
    waiting: list[dict[str, str | int]] = []
    for row, view in undelivered(data_root, at=at, overdue_s=_wait_seconds(data_root)):
        if view["reason"] in _HELD:
            sent = _shared.epoch_of(row["sent_at"])
            waiting.append({**view, "age_seconds": max(0, int(at - sent)) if sent is not None else 0})
        else:
            waiting.append({**view})
    return waiting


def remember_waiting(data_root: Any, reasons: dict[str, str]) -> None:
    changes = [{"id": mid, "reason": code} for mid, code in reasons.items() if code in WAIT_REASONS]
    if not changes:
        return
    with transaction(data_root) as db:
        db.executemany("UPDATE messages SET wait_reason=:reason "
                       "WHERE id=:id AND archived=0 AND delivered_via='' AND wait_reason<>:reason "
                       "AND wait_reason<>:cancelled", (dict(change, cancelled=_CANCELLED) for change in changes))


def claim_wait_notices(data_root: Any, sender: str, folder=None, *, timeout: float | None = None) -> list[dict[str, str]]:
    """Pick overdue sends once for this chat, including across concurrent hooks."""
    if not ledger_path(data_root).is_file():
        return []
    due: list[dict[str, str]] = []
    at = _shared.now_epoch()
    cutoff = at - _wait_seconds(data_root)
    limit = undelivered_hours(data_root) * 3600
    now = datetime.fromtimestamp(at)
    stamp = now.astimezone().isoformat()

    def due_now(row: dict[str, str]) -> bool:
        if row["from_agent"] != sender or not _overdue(row, cutoff):
            return False
        earlier = _shared.epoch_of(row["wait_reported_at"])
        return earlier is None or (not row["wait_reminded_at"] and at - earlier >= WAIT_REMINDER_S)

    with _observation(data_root, folder, "from_agent=? AND delivered_via=''", (sender,), "waiting", timeout=timeout) as rows:
        for row in rows:
            if row["from_agent"] != sender or not _overdue(row, cutoff):
                continue
            if row["wait_reason"] == UNDELIVERED:
                # Told once, when its time is over; one sent to a chat already
                # out of reach said so in the answer to its sender.
                over = (_shared.epoch_of(row["sent_at"]) or 0) + limit
                if at < over or (_shared.epoch_of(row["wait_reminded_at"]) or 0) >= over:
                    continue
                row["wait_reminded_at"] = stamp
                due.append({**_wait_view(row, now), "reason": UNDELIVERED})
                continue
            earlier = _shared.epoch_of(row["wait_reported_at"])
            if earlier is None:
                row["wait_reported_at"] = stamp
            elif not row["wait_reminded_at"] and at - earlier >= WAIT_REMINDER_S:
                row["wait_reminded_at"] = stamp
            else:
                continue
            due.append(_wait_view(row, now))
    return due


def wait_notices(data_root: Any, claimed: list[dict[str, str]]) -> list[str]:
    """The claimed notices as lines: one for each message that waits, and one
    for all that are undelivered."""
    lost: dict[str, list[str]] = {}
    for row in claimed:
        if row["reason"] == UNDELIVERED:
            lost.setdefault(row["to_agent"], []).append(row["id"])
    lines = [wait_notice(row) for row in claimed if row["reason"] != UNDELIVERED]
    if lost:
        chats = "; ".join(f"{agent} ({len(ids)}: {', '.join(ids)})" for agent, ids in lost.items())
        lines.append(f"[slightly-parallel] not delivered in {undelivered_hours(data_root)} h, the recipient cannot be reached: {chats}. "
                     f"The messages are kept and go in when the chat is back. To clear: {WAIT_REASONS[UNDELIVERED][1]}.")
    return lines


def wait_notice(row: dict[str, str]) -> str:
    reason, action = WAIT_REASONS[row["reason"]]
    sent = _shared.epoch_of(row["sent_at"])
    at = datetime.fromtimestamp(sent).strftime("%H:%M") if sent is not None else row["sent_at"]
    return f"[slightly-parallel] {row['id']} to {row['to_agent']} still waiting since {at}: {reason}. To clear: {action}."
