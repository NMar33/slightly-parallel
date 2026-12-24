#!/usr/bin/env python3
"""Build or update the index over the Ultra-log (backend/backend/ultraindex.py).

    backend/.venv/bin/python scripts/perf/ultra_index.py             # take the segments sealed since the last run
    backend/.venv/bin/python scripts/perf/ultra_index.py --status
    backend/.venv/bin/python scripts/perf/ultra_index.py --rebuild   # from the first segment, beside the old index

Reads the segments only; the server can run. The index is <log folder>/analytics/index.duckdb.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from backend import ultraindex, ultralog  # noqa: E402
from backend.db import default_data_root  # noqa: E402

TOLD_EVERY = 25


def told(number: int, total: int) -> None:
    if number % TOLD_EVERY == 0 or number == total:
        print(f"{number} of {total} segments", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--status", action="store_true", help="what the index holds")
    what.add_argument("--rebuild", action="store_true", help="make the index anew and put it in the old one's place")
    parser.add_argument("--log", type=Path, help="the folder of the segments; default: the server's own")
    parser.add_argument("--index", type=Path, help="the index file; default: analytics/index.duckdb in the log folder")
    parser.add_argument("--data-root", type=Path, help="the data folder; default: the server's own")
    args = parser.parse_args(argv)
    path = args.index or ultraindex.index_path()
    try:
        if args.status:
            print(json.dumps(ultraindex.status(path), indent=2))
            return 0
        if hasattr(os, "nice"):
            os.nice(10)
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
