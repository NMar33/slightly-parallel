"""A per-test coverage map for the test hub: test → backend files → lines run.

Weekly's «Coverage map» job runs the Linux Python 3.12 backend suite with
``pytest --cov=backend --cov-context=test``: coverage.py then records, for
each test's setup, run and teardown, the lines each measured file executed.
This reads that data file (SQLite, coverage.py's schema 7; the version is
pinned in backend/requirements-dev.txt) with the standard library and writes
a compact JSON map:

    {"format": "sp-coverage-map/1", "commit": SHA, "coverage": "7.18.0",
     "test_root": "backend",
     "files": ["backend/backend/store.py", ...],
     "tests": {"tests/test_x.py::test_y": [[file index, lines run], ...]},
     "outside_tests": [[file index, lines run], ...]}

A test ID is pytest's node ID from ``test_root`` (as in the JUnit reports).
A test's lines in a file are the union of its three phases. Lines run while
no test ran (imports during collection) are in ``outside_tests``. Code a test
runs in another process (a server it starts) is not measured.

    python ../scripts/ci/coverage_map.py .coverage coverage-map.json --root ..
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

FORMAT = "sp-coverage-map/1"
SCHEMA = 7
PHASES = ("|setup", "|run", "|teardown")


def test_of(context: str) -> str:
    """The test a dynamic context belongs to ("" when none ran)."""
    for phase in PHASES:
        if context.endswith(phase):
            return context[: -len(phase)]
    return context


def relative(path: str, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(root).as_posix()
    except ValueError:
        return Path(path).as_posix()


def build(data: Path, root: Path) -> tuple[str, list[str], dict[str, dict[int, int]]]:
    """coverage.py's version, the measured files, and each test's lines per file as bits."""
    if not data.is_file():
        raise ValueError(f"no coverage data at {data}")
    con = sqlite3.connect(f"{data.resolve().as_uri()}?mode=ro", uri=True)
    try:
        schema = con.execute("SELECT version FROM coverage_schema").fetchone()
        if schema != (SCHEMA,):
            raise ValueError(f"coverage data schema {schema and schema[0]}, this reads {SCHEMA}")
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("has_arcs") not in (None, "0"):
            raise ValueError("branch data (--cov-branch): the map reads line data only")
        rows = con.execute("SELECT file.path, context.context, line_bits.numbits FROM line_bits"
                           " JOIN file ON file.id = line_bits.file_id"
                           " JOIN context ON context.id = line_bits.context_id").fetchall()
    finally:
        con.close()
    root = root.resolve()
    paths = {path: relative(path, root) for path in {row[0] for row in rows}}
    files = sorted(set(paths.values()))
    index = {path: number for number, path in enumerate(files)}
    tests: dict[str, dict[int, int]] = {}
    for path, context, numbits in rows:
        # numbits: bit i of byte j is line 8 * j + i (coverage.numbits).
        lines = tests.setdefault(test_of(context), {})
        number = index[paths[path]]
        lines[number] = lines.get(number, 0) | int.from_bytes(numbits, "little")
    return str(meta.get("version", "")), files, tests


def counts(lines: dict[int, int]) -> list[list[int]]:
    return [[number, bits.bit_count()] for number, bits in sorted(lines.items()) if bits]


def coverage_map(data: Path, root: Path, test_root: str, commit: str) -> dict:
    version, files, tests = build(data, root)
    outside = tests.pop("", {})
    return {
        "format": FORMAT,
        "commit": commit,
        "coverage": version,
        "test_root": test_root,
        "files": files,
        "tests": {test: counts(lines) for test, lines in sorted(tests.items())},
        "outside_tests": counts(outside),
    }


def head(root: Path) -> str:
    done = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 else ""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("data", type=Path, help="coverage.py's data file (.coverage)")
    parser.add_argument("output", type=Path, help="the map, JSON")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="the repository; paths are relative to it")
    parser.add_argument("--test-root", default="backend", help="the folder pytest ran from, relative to --root")
    parser.add_argument("--commit", help="the commit mapped (default: --root's HEAD)")
    parser.add_argument("--minimum", type=int, default=1, help="refuse a map with fewer tests")
    args = parser.parse_args(argv[1:])
    try:
        result = coverage_map(args.data, args.root, args.test_root, args.commit or head(args.root))
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"No coverage map: {exc}", file=sys.stderr)
        return 1
    args.output.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
    line = (f"Coverage map: {len(result['tests'])} tests, {len(result['files'])} files, "
            f"{args.output.stat().st_size // 1024} KiB in {args.output.name}")
    print(line)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(line + "\n")
    if len(result["tests"]) < args.minimum:
        print(f"Expected at least {args.minimum} tests: the contexts were not recorded per test.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
