"""Plan a Batch run: which tests, of which runner, on which systems.

The «Batch» workflow (.github/workflows/batch.yml) runs chosen tests on
chosen systems. Its plan job calls this with the dispatch inputs in
BATCH_TESTS and BATCH_SYSTEMS and writes the run job's matrix to
GITHUB_OUTPUT: a row per runner and system, with the runner's arguments
one per line.

Tests: a JSON list of strings, or items separated by white space. Each is a
repository path, with a pytest node id or a Playwright line after it:

    backend/tests/test_x.py[::test_y[param]]   pytest, run from backend/
    scripts/tests/test_x.py[::test_y]          pytest, run from backend/
    frontend/src/.../x.test.ts[x]              vitest
    frontend/tests/e2e/x.spec.ts[:line]        the browser suite (Playwright)
    desktop/e2e/x.spec.ts[:line]               the terminal window's suite
    desktop/x.test.js                          the window's unit tests (node --test)

Systems: ubuntu, windows, macos (also linux, mac and the -latest names),
as a JSON list or separated by white space or commas.

    BATCH_TESTS='backend/tests/test_a.py::test_b' BATCH_SYSTEMS='ubuntu macos' python3 scripts/ci/batch_plan.py

Quick jobs use `--pytest-only INPUT` to read one dispatch input from
GITHUB_EVENT_PATH, using QUICK_TESTS if that input is absent. The output
is a pytest argument file, one test per line. Local runs can read
QUICK_TESTS directly with `--pytest-only`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path, PurePosixPath

# The order the rows run in: each runner once per system.
KINDS = ("pytest", "vitest", "playwright", "electron", "node")
SYSTEMS = {
    "ubuntu": "ubuntu-latest", "linux": "ubuntu-latest", "ubuntu-latest": "ubuntu-latest",
    "windows": "windows-latest", "windows-latest": "windows-latest",
    "macos": "macos-latest", "mac": "macos-latest", "macos-latest": "macos-latest",
}
# (kind, the file's pattern, the folder the runner starts in, a :line after the file)
RUNNERS = (
    ("pytest", re.compile(r"(backend/tests|scripts/tests)/.+\.py"), "backend", False),
    ("vitest", re.compile(r"frontend/src/.+\.test\.tsx?"), "frontend", False),
    ("playwright", re.compile(r"frontend/tests/e2e/.+\.spec\.ts"), "frontend", True),
    ("electron", re.compile(r"desktop/e2e/.+\.spec\.ts"), "desktop", True),
    ("node", re.compile(r"desktop/(?!e2e/|node_modules/).+\.test\.[cm]?js"), "desktop", False),
)
LINE = re.compile(r"(.+):(\d+)")
CONTROL_CHAR = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class PlanError(ValueError):
    """The inputs name something this workflow cannot run."""


def items(text: str, *, commas: bool = False, strict: bool = False) -> list[str]:
    if strict and CONTROL_CHAR.search(text):
        raise PlanError("a control character in the test selection")
    text = text.strip()
    if text.startswith("["):
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PlanError(f"not a JSON list: {exc}") from None
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise PlanError("a JSON list of strings is expected")
        if strict and any(not item.strip() or CONTROL_CHAR.search(item) for item in value):
            raise PlanError("an empty test or a control character in the JSON list")
        found = [item.strip() for item in value]
    else:
        found = (text.replace(",", " ") if commas else text).split()
    return [item for item in found if item]


def argument(item: str, root: Path) -> tuple[str, str]:
    """The runner of one test and the argument it takes, from its own folder."""
    if any(ord(char) < 32 for char in item):
        raise PlanError(f"a control character in {item!r}")
    if item.startswith("-"):
        raise PlanError(f"{item}: an option, not a test")
    item = item.removeprefix("./")
    path, node, rest = item.partition("::")
    line = ""
    if not node and (match := LINE.fullmatch(path)):
        path, line = match[1], f":{match[2]}"
    pure = PurePosixPath(path)
    if "\\" in path or pure.is_absolute() or ".." in pure.parts:
        raise PlanError(f"{item}: a path inside the repository, with /, is expected")
    for kind, pattern, folder, takes_line in RUNNERS:
        if not pattern.fullmatch(path):
            continue
        if (node and kind != "pytest") or (line and not takes_line):
            raise PlanError(f"{item}: {kind} takes the file{' and a :line' if takes_line else ''} only")
        if not (root / path).is_file():
            raise PlanError(f"{item}: no such file in this commit")
        local = path.removeprefix(folder + "/") if path.startswith(folder + "/") else "../" + path
        return kind, local + node + rest + line
    raise PlanError(f"{item}: not a test this workflow runs (see scripts/ci/batch_plan.py)")


def plan(tests: list[str], systems: list[str], root: Path) -> dict[str, list[dict[str, str]]]:
    if not tests:
        raise PlanError("no tests given")
    chosen = []
    for name in systems:
        system = SYSTEMS.get(name.lower())
        if system is None:
            raise PlanError(f"{name}: not a system (ubuntu, windows, macos)")
        if system not in chosen:
            chosen.append(system)
    if not chosen:
        raise PlanError("no systems given")
    by_kind: dict[str, list[str]] = {}
    for item in tests:
        kind, arg = argument(item, root)
        if arg not in by_kind.setdefault(kind, []):
            by_kind[kind].append(arg)
    return {"include": [{"kind": kind, "os": system, "args": "\n".join(by_kind[kind])}
                        for kind in KINDS if kind in by_kind for system in chosen]}


def quick_pytest_args(text: str, root: Path) -> list[str]:
    tests = items(text, strict=True)
    if not tests:
        raise PlanError("no tests given")
    test_dir = root.resolve() / "backend" / "tests"
    selected = []
    for item in tests:
        path, separator, node = item.partition("::")
        if "\\" in item or (separator and not node):
            raise PlanError(f"{item}: expected a backend test file with an optional pytest node ID")
        kind, arg = argument(item, root)
        if (kind != "pytest" or not arg.startswith("tests/")
                or not (root / path).resolve().is_relative_to(test_dir)):
            raise PlanError(f"{item}: expected a file in backend/tests")
        selected.append(arg)
    return selected


def quick_input(field: str) -> str:
    # The event file avoids putting a potentially large input into a Windows
    # environment variable or passing it as a process argument.
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if event_path:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        inputs = event.get("inputs") if isinstance(event, dict) else None
        if isinstance(inputs, dict) and field in inputs:
            value = inputs[field]
            if not isinstance(value, str):
                raise PlanError(f"{field}: expected a dispatch input string")
            return value
    return os.environ.get("QUICK_TESTS", "")


def main(argv: list[str] | None = None) -> None:
    root = Path(__file__).resolve().parents[2]
    if argv and argv[0] == "--pytest-only":
        if len(argv) > 2:
            sys.exit("usage: batch_plan.py --pytest-only [INPUT]")
        try:
            text = quick_input(argv[1]) if len(argv) == 2 else os.environ.get("QUICK_TESTS", "")
            selected = quick_pytest_args(text, root)
        except (OSError, ValueError) as exc:
            sys.exit(f"Quick plan: {exc}")
        print("\n".join(selected))
        return
    if argv:
        sys.exit("usage: batch_plan.py [--pytest-only [INPUT]]")
    try:
        matrix = plan(items(os.environ.get("BATCH_TESTS", "")),
                      items(os.environ.get("BATCH_SYSTEMS", ""), commas=True), root)
    except PlanError as exc:
        sys.exit(f"Batch plan: {exc}")
    for row in matrix["include"]:
        print(f"{row['kind']} on {row['os']}: " + " ".join(row["args"].splitlines()))
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            stream.write("matrix=" + json.dumps(matrix, separators=(",", ":")) + "\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write("| Runner | System | Tests |\n| --- | --- | --- |\n")
            for row in matrix["include"]:
                tests = "<br>".join(f"`{arg}`" for arg in row["args"].splitlines())
                stream.write(f"| {row['kind']} | {row['os']} | {tests} |\n")


if __name__ == "__main__":
    main(sys.argv[1:])
