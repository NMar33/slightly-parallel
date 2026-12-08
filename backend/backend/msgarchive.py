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

import csv
import io
import logging
import os
import tempfile
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any, Collection, Iterable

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

#: A copy of the ledger made once, before the first move ever takes ~4500
#: messages out of it; never written over.
FIRST_COPY = "messages.csv.before-archive"


def _month(row: dict[str, str]) -> str:
    return row["sent_at"][:7]


def _write_synced(path: Path, text: str) -> None:
    """The whole file anew: a temp file flushed to disk, then renamed over."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        msgledger._shared.replace_file(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _sync_dir(path.parent)


def _sync_dir(folder: Path) -> None:
    """The rename itself on disk too, where the system lets a folder be synced."""
    if os.name == "nt":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _csv_text(rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=[str(c) for c in msgledger._STORAGE_COLUMNS], extrasaction="ignore",
                       lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def _month_rows(path: Path) -> list[dict[str, str]]:
    """A month file's rows, read strictly: a damaged month is never written over."""
    if not path.exists():
        return []
    try:
        return msgledger._read(path, strict=True)
    except (csv.Error, UnicodeDecodeError) as exc:
        raise msgledger.LedgerDamaged(f"{msgledger.ARCHIVE_DIR}/{path.name} is damaged: the CSV cannot be parsed. "
                                      "Fix the file or restore it from a backup.") from exc


def move(data_root: Any, *, now: datetime | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Move what the rule lets go from the ledger to the archive.

    Under the ledger's lock: the month files are written first (each flushed
    to disk), the ledger last. Cut off between the two, a message is in
    both; reads take the ledger's copy, and the next run finds it already
    archived and only takes it out of the ledger. ``dry_run`` writes
    nothing and says the same numbers. Nothing to move: nothing is written.
    """
    root = Path(data_root)
    path = msgledger.ledger_path(root)
    report: dict[str, Any] = {"moved": 0, "by_month": {}, "stay": 0, "first_copy": False, "dry_run": dry_run}
    if not path.exists():
        return report
    now = now or msgledger._shared.now_dt()
    with msgledger.editing(root) as rows:
        working_ids = {r["id"] for r in rows}
        # What the plan needs of an archived message: when it was sent and
        # to whom (it counts in ranks and working days); it is received.
        archived = [{"id": t[msgledger._I_ID], "sent_at": t[msgledger._I_SENT],
                     "to_agent": t[msgledger._I_TO], "delivered_via": "archive", "read_at": "archive"}
                    for m in msgledger.archive_months(root) for t in m.index]
        everything = rows + [r for r in archived if r["id"] not in working_ids]
        leave = plan(everything, now) & working_ids
        going = sorted((r for r in rows if r["id"] in leave), key=lambda r: (r["sent_at"], r["id"]))
        by_month: dict[str, list[dict[str, str]]] = {}
        for row in going:
            by_month.setdefault(_month(row), []).append(row)
        report.update(moved=len(going), by_month={m: len(v) for m, v in sorted(by_month.items())},
                      stay=len(rows) - len(going))
        if not going or dry_run:
            return report
        first = root / FIRST_COPY
        if not first.exists() and not msgledger.archive_paths(root):
            _write_synced(first, path.read_bytes().decode("utf-8"))
            report["first_copy"] = True
        folder = msgledger.archive_dir(root)
        for month, moving in sorted(by_month.items()):
            target = folder / f"{month}.csv"
            merged = {r["id"]: r for r in _month_rows(target)}
            # The ledger's copy wins: a message left in both by a cut-off
            # move may have changed in the ledger since (read, landed).
            changed = [r for r in moving if merged.get(r["id"]) != r]
            if changed:
                merged.update((r["id"], r) for r in changed)
                _write_synced(target, _csv_text(sorted(merged.values(), key=lambda r: (r["sent_at"], r["id"]))))
        # The ledger last: the editing block writes it back without them.
        rows[:] = [r for r in rows if r["id"] not in leave]
    log.info("message archive: moved %d messages (%s), %d stay in the ledger%s",
             report["moved"], ", ".join(f"{m}: {n}" for m, n in report["by_month"].items()),
             report["stay"], "; first copy kept as " + FIRST_COPY if report["first_copy"] else "")
    return report


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Move old messages between agents to the archive.")
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true", help="say what would move; write nothing")
    args = parser.parse_args(argv)
    print(json.dumps(move(args.data_root, dry_run=args.dry_run), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
