"""Which messages between agents stay in the working ledger.

The operator's rule (tk_bb6b0378, decision dc_568ff8bf). Time is counted in
working days of the system: a day counts when at least ``ACTIVE_DAY_MIN``
messages were sent on it (read from the ledger and its archive); a day
without work does not exist for the rule. A message stays when any holds:
the delivery still needs it (``must_stay``); it is younger than 3 working
days; it is among its recipient's newest 35 and younger than 30 working
days; it is among its recipient's newest 5 and younger than 180 working
days. ``KEEP`` and ``ACTIVE_DAY_MIN`` hold the numbers.

Away for a weekend or a holiday: nothing changes on return. Agents left
working for days: the file does not grow. A quiet chat next to a busy one
keeps its last messages by count, not by time.

``plan`` is a pure function of the messages and the moment. The rank of a
message among its recipient's, and the working days, are counted over all
messages, kept and gone, so a plan made today names the same messages
whether or not a plan ran yesterday.
"""

from __future__ import annotations

import logging
import csv
import io
import os
from pathlib import Path
from collections import Counter
from datetime import date, datetime
from typing import Collection, Iterable

from . import msgledger

log = logging.getLogger(__name__)

#: (working days, newest N per recipient): a message younger than that many
#: working days stays if it is among its recipient's newest N; None: all.
KEEP: tuple[tuple[int, int | None], ...] = (
    (3, None),
    (30, 35),
    (180, 5),
)
#: A day is a working day when at least this many messages were sent on it.
ACTIVE_DAY_MIN = 20

#: Terminal claims a send still holds (msgledger._TERMINAL_IN_FLIGHT, and
#: one whose outcome is not known).
_IN_FLIGHT = ("reserved", "sending", "uncertain")
#: Ways that hand the message's text to the chat itself.
_RECEIVED_VIA = ("hook", "stop", "inbox")


def must_stay(row: dict[str, str]) -> str:
    """Why the message stays whatever its age, or "" when the rule decides."""
    if not row.get("delivered_via"):
        return "not delivered"
    if row.get("terminal_state") in _IN_FLIGHT:
        return "send in flight"
    if row.get("codex_thread") and not row.get("codex_checked") and not row.get("read_at"):
        return "Codex send not confirmed"
    if not (row.get("read_at") or row.get("landed_at") or row.get("delivered_via") in _RECEIVED_VIA):
        return "not received by the chat"
    return ""


def _sent(row: dict[str, str]) -> datetime | None:
    try:
        return datetime.fromisoformat(row["sent_at"])
    except (KeyError, TypeError, ValueError):
        return None


def kept_by_rule(age: int, rank: int, keep: tuple[tuple[int, int | None], ...] = KEEP) -> bool:
    """``age`` in working days (``age_of``); ``rank`` 1 for the recipient's
    newest message."""
    return any(age < days and (n is None or rank <= n) for days, n in keep)


def working_days(rows: Iterable[dict[str, str]], minimum: int = ACTIVE_DAY_MIN) -> set[date]:
    """The days on which at least ``minimum`` messages were sent."""
    sent = Counter(d.date() for d in (_sent(r) for r in rows) if d is not None)
    return {day for day, n in sent.items() if n >= minimum}


def age_of(sent: datetime, now: datetime, days: Collection[date]) -> int:
    """How old a message is: one for each working day after the day it was
    sent, up to and including today."""
    first, last = sent.date(), now.date()
    return sum(1 for d in days if first < d <= last)


def plan(rows: Iterable[dict[str, str]], now: datetime,
         keep: tuple[tuple[int, int | None], ...] = KEEP,
         days: Collection[date] | None = None) -> set[str]:
    """The ids of the messages that leave the working ledger at ``now``.

    ``rows``: every message the program knows, in the ledger and already in
    the archive; ranks and working days are counted over all of them. Only
    messages that must not stay are named; a message with no readable
    sent_at stays. ``days``: the working days, by default those of ``rows``
    up to ``now``; any calendar that only gains days as time passes keeps
    the properties — daily runs end where one run would, and what left never
    comes back.
    """
    rows = list(rows)
    if days is None:
        days = {d for d in working_days(rows) if d <= now.date()}
    by_recipient: dict[str, list[tuple[datetime, str, dict[str, str]]]] = {}
    for row in rows:
        sent = _sent(row)
        if sent is not None:
            by_recipient.setdefault(row.get("to_agent", ""), []).append((sent, row["id"], row))
    leave: set[str] = set()
    for messages in by_recipient.values():
        messages.sort(key=lambda m: (m[0], m[1]), reverse=True)
        for rank, (sent, msg_id, row) in enumerate(messages, start=1):
            if must_stay(row) or kept_by_rule(age_of(sent, now, days), rank, keep):
                continue
            leave.add(msg_id)
    return leave


# -- moving ------------------------------------------------------------------

#: The server's daily move is off until the operator's word on the merge;
#: by hand and with --dry-run it runs.
AUTOMATIC = False

def move(data_root, *, now=None, dry_run=False):
    """Keep historical rows in the same database and outside the active inbox."""
    report = {"moved": 0, "by_month": {}, "stay": 0, "first_copy": False, "dry_run": dry_run}
    if not msgledger.ledger_path(data_root).exists():
        return report
    with msgledger.messagedb.connection(data_root, write=not dry_run) as db:
        rows = list(db.execute("SELECT * FROM messages"))
        eligible = plan([dict(row) for row in rows], now or msgledger._shared.now_dt())
        going = [row for row in rows if not row["archived"] and row["id"] in eligible]
        report.update(moved=len(going), stay=sum(not row["archived"] for row in rows) - len(going),
                      by_month=dict(Counter(row["sent_at"][:7] for row in going)))
        if not dry_run:
            db.executemany("UPDATE messages SET archived=1 WHERE id=?", [(row["id"],) for row in going])
    return report


CSV_MB = 1_000_000


def _database_bytes(db):
    # page_count includes committed WAL pages, even before checkpoint.
    return db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]


def prune_database(data_root):
    """Remove the oldest eligible read dates until the compacted database fits."""
    from . import app_settings, backup
    root = Path(data_root)
    with backup.BUSY, msgledger.messagedb.connection(root, write=True) as db:
        settings = app_settings.load(root)
        limit = settings[app_settings.MESSAGE_DB_MB] * CSV_MB
        if _database_bytes(db) <= limit:
            return 0
        db.commit()
        # Page fragmentation alone can put a database over its limit.
        db.execute("VACUUM")
        if _database_bytes(db) <= limit:
            db.execute("PRAGMA wal_checkpoint(PASSIVE)")
            return 0
        db.execute("CREATE TABLE IF NOT EXISTS removed_message_days (day TEXT PRIMARY KEY, sent INTEGER NOT NULL)")
        cutoff = db.execute(
            "SELECT day FROM (SELECT substr(sent_at,1,10) AS day,count(*) AS sent FROM messages "
            "WHERE datetime(sent_at) IS NOT NULL GROUP BY day UNION ALL SELECT day,sent FROM removed_message_days) "
            "WHERE day<=? GROUP BY day HAVING sum(sent)>=? ORDER BY day DESC LIMIT 1 OFFSET ?",
            (msgledger._shared.now_dt().date().isoformat(), ACTIVE_DAY_MIN, settings[app_settings.MESSAGE_PROTECTED_DAYS] - 1),
        ).fetchone()
        if cutoff is None:
            return 0
        # Recheck delivery and read state under the write lock for each date.
        # The view contains only established transport names from the ledger schema.
        vias = ",".join(f"'{via}'" for via in msgledger.VIAS)
        db.execute("CREATE TEMP VIEW eligible AS SELECT id,substr(read_at,1,10) AS day FROM messages "
                   "WHERE datetime(read_at) IS NOT NULL AND datetime(delivered_at) IS NOT NULL "
                   f"AND delivered_via IN ({vias}) "
                   "AND terminal_state='' AND terminal_sid='' AND codex_thread='' AND strayed='' AND wait_reason=''")
        db.execute("CREATE TEMP TABLE retiring (id TEXT PRIMARY KEY)")
        deleted = 0
        while _database_bytes(db) > limit:
            db.execute("BEGIN IMMEDIATE")
            day = db.execute("SELECT min(day) FROM eligible WHERE day<?", (cutoff[0],)).fetchone()[0]
            if day is None:
                db.commit()
                break
            db.execute("DELETE FROM retiring")
            count = db.execute("INSERT INTO retiring SELECT id FROM eligible WHERE day=?", (day,)).rowcount
            db.execute("INSERT INTO removed_message_days SELECT substr(sent_at,1,10),count(*) FROM messages "
                       "WHERE id IN (SELECT id FROM retiring) AND datetime(sent_at) IS NOT NULL GROUP BY substr(sent_at,1,10) "
                       "ON CONFLICT(day) DO UPDATE SET sent=sent+excluded.sent")
            log.warning("Deleting %d messages from SQLite, read dates %s through %s", count, day, day)
            msgledger.remember_retired_requests(db)
            db.execute("DELETE FROM receipts WHERE id IN (SELECT id FROM retiring)")
            db.execute("DELETE FROM messages WHERE id IN (SELECT id FROM retiring)")
            db.commit()
            deleted += count
            db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        return deleted


def export_filename(project):
    # Encode capital letters as well: project names stay distinct on Windows.
    name = "".join(chr(byte) if chr(byte) in "abcdefghijklmnopqrstuvwxyz0123456789-_."
                   else f"%{byte:02X}" for byte in project.encode("utf-8"))
    return f"project-{name}.csv"


def _csv_bytes(rows, header=False):
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    if header:
        writer.writerow(msgledger.COLUMNS)
    writer.writerows([row[field] for field in msgledger.COLUMNS] for row in rows)
    return buf.getvalue().encode("utf-8")


def _plan_export(db, project, cap, root):
    db.execute("INSERT OR IGNORE INTO csv_exports(project) VALUES (?)", (project,))
    state = db.execute("SELECT * FROM csv_exports WHERE project=?", (project,)).fetchone()
    rows = list(db.execute("SELECT * FROM messages WHERE project=? AND exported=0 AND read_at!='' "
                           "AND delivered_via!='' AND terminal_state NOT IN ('reserved','sending') "
                           "AND codex_thread='' ORDER BY read_at,id", (project,)))
    payload = _csv_bytes(rows, header=not state["written"]) if rows else b""
    db.executemany("UPDATE messages SET exported=2 WHERE id=?", [(r["id"],) for r in rows])
    replace = bool(cap and state["written"] + len(payload) > cap)
    removed = 0
    cutoff = ""
    if replace:
        # The copy contains only rows marked 2. Legacy and previously
        # trimmed messages stay in SQLite and remain available to full export.
        header = _csv_bytes([], header=True)
        size = len(header)
        keep = []
        # A retained CSV can outlive a message deleted by database retention.
        # Preserve those rows until the copy reaches its own limit.
        copied = {}
        target = root / "message-exports" / export_filename(project)
        if target.exists():
            with target.open(encoding="utf-8", newline="") as fh:
                copied.update((row["id"], row) for row in csv.DictReader(fh))
        for row in db.execute("SELECT * FROM messages WHERE project=? AND exported=2", (project,)):
            copied[row["id"]] = row
        for row in sorted(copied.values(), key=lambda row: (row["sent_at"], row["id"]), reverse=True):
            line = _csv_bytes([row])
            if removed or size + len(line) > cap:
                if not removed:
                    cutoff = row["sent_at"]
                    last_id = row["id"]
                removed += 1
            else:
                size += len(line)
                keep.append(line)
        if removed:
            db.execute("UPDATE messages SET exported=3 WHERE project=? AND exported=2 AND (sent_at,id)<=(?,?)",
                       (project, cutoff, last_id))
        payload = header + b"".join(reversed(keep))
    if payload:
        db.execute("UPDATE csv_exports SET pending=?, rewrite=?, removed=?, cutoff=? WHERE project=?",
                   (payload, replace, removed, cutoff, project))


def _flush_export(root, state):
    project, offset, payload = state["project"], state["written"], state["pending"]
    target = root / "message-exports" / export_filename(project)
    target.parent.mkdir(exist_ok=True)
    if state["rewrite"]:
        from .file_safety import atomic_write
        atomic_write(target, payload, mode=0o600)
        end = len(payload)
    else:
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "ab") as fh:
            size = os.fstat(fh.fileno()).st_size
            if not offset <= size <= offset + len(payload):
                raise ValueError(f"{target.name}: unexpected length during message export")
            fh.write(payload[size - offset:])
            fh.flush()
            os.fsync(fh.fileno())
        end = offset + len(payload)
    with msgledger.transaction(root) as db:
        db.execute("UPDATE csv_exports SET written=?, pending=X'', rewrite=0, removed=0, cutoff='' WHERE project=?",
                   (end, project))
    if state["removed"]:
        log.info("Trimmed %s: removed %d messages through %s", target.name, state["removed"], state["cutoff"])


def export_completed(data_root):
    """Commit the bytes and offset before appending to the human-readable copy."""
    from . import app_settings, backup

    root = Path(data_root)
    with backup.BUSY:
        settings = app_settings.load(root)
        if not settings[app_settings.MESSAGE_CSV]:
            return
        cap = settings[app_settings.MESSAGE_CSV_MB] * CSV_MB
        with msgledger.transaction(root) as db:
            for state in db.execute("SELECT project,written,length(pending) AS extra FROM csv_exports WHERE rewrite=0"):
                project = state["project"]
                target = root / "message-exports" / export_filename(project)
                try:
                    size = target.stat().st_size
                except FileNotFoundError:
                    size = 0
                if state["written"] <= size <= state["written"] + state["extra"]:
                    continue
                rows = db.execute("SELECT * FROM messages WHERE project=? AND exported=2 ORDER BY read_at,id",
                                  (project,))
                db.execute("UPDATE csv_exports SET rewrite=1,pending=? WHERE project=?",
                           (_csv_bytes(rows, header=True), project))
            pending = list(db.execute("SELECT * FROM csv_exports WHERE length(pending)>0"))
        for state in pending:
            _flush_export(root, state)
        with msgledger.transaction(root) as db:
            projects = db.execute("SELECT DISTINCT project FROM messages WHERE exported=0 AND read_at!='' "
                                  "AND delivered_via!='' AND terminal_state NOT IN ('reserved','sending') "
                                  "AND codex_thread='' UNION SELECT project FROM csv_exports WHERE ?>0 AND written>?",
                                  (cap, cap)).fetchall()
            for item in projects:
                _plan_export(db, item["project"], cap, root)
            pending = list(db.execute("SELECT * FROM csv_exports WHERE length(pending)>0"))
        for state in pending:
            _flush_export(root, state)


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Move old messages between agents to the archive.")
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true", help="say what would move; write nothing")
    args = parser.parse_args(argv)
    if not args.dry_run:
        parser.error("message history is now retained in sp.sqlite; use --dry-run to inspect retention")
    print(json.dumps(move(args.data_root, dry_run=args.dry_run), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
