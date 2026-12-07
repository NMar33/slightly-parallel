"""Rerun the tests a CI pytest step failed, once, as data for the test hub.

After a backend pytest step fails, this reads the JUnit report that step
wrote, takes the node IDs of its failed and errored tests and runs exactly
those once more, writing a second JUnit report. The job stays red: the first
run is the verdict. A test that passes here failed and passed on the same
commit, runner and Python; the hub marks it flaky (spec 6.7).

Bounded: at most --max tests (more, and nothing is rerun) and --timeout
seconds. A collection error is no test and is not rerun. Once its arguments
are read it always exits 0: what it found goes to the step summary and the
second report, never into the job's result.

    python ../scripts/ci/rerun_failed.py pytest.xml pytest-rerun.xml
"""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_TESTS = 50
TIMEOUT_S = 8 * 60
SUITE_NAME = "pytest-rerun"


def nodeid(case: ET.Element, root: Path) -> str | None:
    """pytest's node ID of a JUnit <testcase>, or None when it names no test.

    The Windows parts record it (property sp_nodeid). Otherwise the dotted
    classname holds the module path, then the classes; the module is the
    longest prefix that is a file under ``root`` (the pytest rootdir).
    """
    given = case.find("properties/property[@name='sp_nodeid']")
    if given is not None and given.get("value"):
        return given.get("value")
    classname, name = case.get("classname") or "", case.get("name") or ""
    if not classname or not name:
        return None  # a collection error: the name is the module, dotted
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        module = "/".join(parts[:end]) + ".py"
        if (root / module).is_file():
            return "::".join([module, *parts[end:], name])
    return None


def outcome(case: ET.Element) -> str:
    for tag, word in (("failure", "failed"), ("error", "error")):
        if case.find(tag) is not None:
            return word
    skipped = case.find("skipped")
    if skipped is not None:
        return "xfailed" if skipped.get("type") == "pytest.xfail" else "skipped"
    return "passed"


def read(report: Path, root: Path) -> tuple[dict[str, str], list[str]]:
    """Each test's outcome (the worst of its entries) and the collection errors."""
    rank = ("passed", "xfailed", "skipped", "error", "failed")
    tests: dict[str, str] = {}
    unnamed: list[str] = []
    for case in ET.parse(report).getroot().iter("testcase"):
        word = outcome(case)
        test = nodeid(case, root)
        if test is None:
            if word in {"failed", "error"}:
                unnamed.append(case.get("name") or case.get("classname") or "?")
            continue
        if rank.index(word) >= rank.index(tests.get(test, "passed")):
            tests[test] = word
    return tests, unnamed


def rerun(ids: list[str], output: Path, root: Path, timeout: float) -> str:
    """Run the tests once more from ``root``; pytest's exit status, or why there is none."""
    command = [sys.executable, "-m", "pytest", "-rs", f"--junitxml={output.resolve()}",
               "-o", f"junit_suite_name={SUITE_NAME}", *ids]
    try:
        return f"pytest exit {subprocess.run(command, cwd=root, timeout=timeout, check=False).returncode}"
    except subprocess.TimeoutExpired:
        return f"stopped after {timeout:.0f} s"


def verdict(first: str, again: str | None) -> str:
    if again is None:
        return "no result"
    if again == "passed":
        return "passed: flaky"
    return f"{again} again" if again == first else again


def cell(text: str) -> str:
    return "`" + text.replace("|", "\\|").replace("`", "'") + "`"


def report(report_path: Path, output: Path, root: Path, *, limit: int, timeout: float) -> list[str]:
    """Rerun what failed; the lines of the step summary."""
    lines = ["### Rerun of the failed tests, once (data only: the first run is the verdict)", ""]
    try:
        first, unnamed = read(report_path, root)
    except (OSError, ET.ParseError) as exc:
        return [*lines, f"No readable JUnit report at {report_path} ({exc}): nothing rerun."]
    failed = [test for test, word in first.items() if word in {"failed", "error"}]
    if unnamed:
        lines += [f"Failed with no test to rerun (a collection error; {len(unnamed)}): "
                  + ", ".join(cell(name) for name in unnamed), ""]
    if not failed:
        return [*lines, f"No failed test in {report_path.name}: nothing rerun."]
    if len(failed) > limit:
        return [*lines, f"{len(failed)} tests failed in {report_path.name}, more than {limit}: none was rerun."]
    started = time.monotonic()
    status = rerun(failed, output, root, timeout)
    elapsed = time.monotonic() - started
    try:
        second = read(output, root)[0]
    except (OSError, ET.ParseError):
        second = {}
    lines += [f"{len(failed)} failed in {report_path.name}; rerun once ({status}, {elapsed:.0f} s), "
              f"report {output.name}.", "", "| Test | First run | Rerun |", "| --- | --- | --- |"]
    for test in failed:
        lines.append(f"| {cell(test)} | {first[test]} | {verdict(first[test], second.get(test))} |")
    return lines


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", type=Path, help="the JUnit report of the failed step")
    parser.add_argument("output", type=Path, help="the rerun's JUnit report")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="pytest's rootdir (default: here)")
    parser.add_argument("--max", type=int, default=MAX_TESTS, dest="limit", help="rerun nothing above this many")
    parser.add_argument("--timeout", type=float, default=TIMEOUT_S, help="seconds the rerun may take")
    args = parser.parse_args(argv[1:])
    if args.limit < 1 or args.timeout <= 0:
        parser.error("--max and --timeout must be positive")
    if isinstance(sys.stdout, io.TextIOWrapper):  # a Windows console's code page
        sys.stdout.reconfigure(errors="backslashreplace")
    lines = report(args.report, args.output, args.root, limit=args.limit, timeout=args.timeout)
    text = "\n".join(lines) + "\n"
    print(text, end="", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
