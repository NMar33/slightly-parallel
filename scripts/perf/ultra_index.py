#!/usr/bin/env python3
"""Build or update the index over the Ultra-log (backend/backend/ultraindex.py), and ask it.

    backend/.venv/bin/python scripts/perf/ultra_index.py             # take the segments sealed since the last run
    backend/.venv/bin/python scripts/perf/ultra_index.py --status
    backend/.venv/bin/python scripts/perf/ultra_index.py --rebuild   # from the first segment, beside the old index
    backend/.venv/bin/python scripts/perf/ultra_index.py --guards    # what the guards of the server's speed found
    backend/.venv/bin/python scripts/perf/ultra_index.py --issue     # what makes the screen wait, the dearest first
    backend/.venv/bin/python scripts/perf/ultra_index.py --mart NAME [--since 2026-01-31T18:00] [--until …] [--json]
    backend/.venv/bin/python scripts/perf/ultra_index.py --accept-price 'GET /api/x' --why 'the answer holds more now'

Reads the segments only; the server can run. The index is <log folder>/analytics/index.duckdb. A question also reads the
segments that are not in the index yet, and changes nothing. Only --accept-price writes into the data folder: an entry of
the optimizer's journal that closes the route's open price jump. Moments are printed in the local time of this machine.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from backend import ultraindex, ultralog, ultramarts  # noqa: E402
from backend.db import default_data_root  # noqa: E402

TOLD_EVERY = 25
WAIT_S = 30.0                           # for a run that writes the index


def told(number: int, total: int) -> None:
    if number % TOLD_EVERY == 0 or number == total:
        print(f"{number} of {total} segments", file=sys.stderr, flush=True)


def moment(text: str) -> int:
    """A moment in local time, or with its own offset, as epoch microseconds."""
    return round(datetime.fromisoformat(text).timestamp() * 1e6)


def shown(name: str, value: Any) -> str:
    if value is None:
        return "-"
    if name.endswith("_us"):
        return f"{datetime.fromtimestamp(value / 1e6):%Y-%m-%d %H:%M}"
    return f"{value:.2f}" if isinstance(value, float) else str(value)


def show(title: str, words: str, rows: list[dict[str, Any]]) -> None:
    print(f"{title}: {words}")
    if not rows:
        print("  nothing\n")
        return
    table = [list(rows[0]), *([shown(name, value) for name, value in row.items()] for row in rows)]
    widths = [max(map(len, column)) for column in zip(*table, strict=True)]
    for line in table:
        print("  " + "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip())
    print()


def answer(args: argparse.Namespace, path: Path) -> None:
    offset = datetime.now().astimezone().utcoffset()
    with ultraindex.fresh(args.log or ultralog.directory(), path, data_root=args.data_root or default_data_root(), wait_s=WAIT_S) as db:
        ultramarts.prepare(db, args.data_root or default_data_root(), from_us=args.since or 0, until_us=args.until,
                           offset_s=round(offset.total_seconds()) if offset else 0, cores=args.cores or os.cpu_count() or 1)
        if args.issue:
            told_rows = {"issue": ultramarts.issue(db)}
            words = {"issue": "hours the screen waited because of each alone, in a day of log; they overlap and do not add up"}
        else:
            marts = ultramarts.GUARDS if args.guards else [m for m in ultramarts.MARTS if m.name == args.mart]
            told_rows = {m.name: ultramarts.ask(db, m) for m in marts}
            words = {m.name: m.words for m in marts}
    if args.json:
        print(json.dumps(told_rows, indent=2, ensure_ascii=False))
        return
    for name, rows in told_rows.items():
        show(name, words[name], rows)


def accept(args: argparse.Namespace, path: Path) -> None:
    data_root = args.data_root or default_data_root()
    with ultraindex.fresh(args.log or ultralog.directory(), path, data_root=data_root, wait_s=WAIT_S) as db:
        ultramarts.prepare(db, data_root)
        entry = ultramarts.acceptance(db, args.accept_price, args.why, args.since)
    number = ultraindex.journal_add(data_root, entry)
    print(f"entry {number} of {ultraindex.journal_path(data_root)}: {entry['candidate']}, {entry['value_forecast']:.1f} ms is normal from "
          f"{shown('since_us', entry['applied_start_us'])} on (before: {entry['value_before']:.1f} ms): {entry['hypothesis']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--status", action="store_true", help="what the index holds")
    what.add_argument("--rebuild", action="store_true", help="make the index anew and put it in the old one's place")
    what.add_argument("--guards", action="store_true", help="what each guard found: " + ", ".join(m.name for m in ultramarts.GUARDS))
    what.add_argument("--issue", action="store_true", help="the candidates for the next speed work, by the waiting they cost")
    what.add_argument("--mart", choices=[m.name for m in ultramarts.MARTS], help="one question")
    what.add_argument("--accept-price", metavar="ROUTE", help="take the price of a route, as --guards names it, for normal from its open jump on, or from --since")
    parser.add_argument("--why", help="the reason, for --accept-price")
    parser.add_argument("--since", type=moment, help="the beginning of the period of a question, local time; default: the whole log")
    parser.add_argument("--until", type=moment, help="its end; default: now")
    parser.add_argument("--cores", type=int, help="the server's processors, for records that do not say it; default: this machine's")
    parser.add_argument("--json", action="store_true", help="the answer as JSON, moments as epoch microseconds")
    parser.add_argument("--log", type=Path, help="the folder of the segments; default: the server's own")
    parser.add_argument("--index", type=Path, help="the index file; default: analytics/index.duckdb in the log folder")
    parser.add_argument("--data-root", type=Path, help="the data folder; default: the server's own")
    args = parser.parse_args(argv)
    if bool(args.accept_price) != bool(args.why):
        parser.error("--accept-price needs --why, and --why belongs to it")
    if args.accept_price and args.until:
        parser.error("--accept-price looks at the whole log: leave --until out")
    path = args.index or ultraindex.index_path()
    try:
        if args.status:
            print(json.dumps(ultraindex.status(path), indent=2))
            return 0
        if hasattr(os, "nice"):
            os.nice(10)
        if args.guards or args.issue or args.mart:
            answer(args, path)
            return 0
        if args.accept_price:
            accept(args, path)
            return 0
        run = ultraindex.rebuild if args.rebuild else ultraindex.update
        done = run(args.log or ultralog.directory(), path, data_root=args.data_root or default_data_root(), told=told)
    except ultraindex.IndexProblem as exc:
        print(f"ultra_index: {exc}", file=sys.stderr)
        return 1
    print(f"{len(done.added)} segments added in {done.seconds:.1f} s, {done.lives} finished server lives priced"
          + (f", {done.skipped_lines} lines left out: not a record" if done.skipped_lines else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
