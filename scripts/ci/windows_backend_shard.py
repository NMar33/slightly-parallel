"""Partition the collected Windows backend tests and verify both reports."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

from check_skips import main as check_skips


def partition(nodeids: list[str]) -> tuple[list[str], list[str]]:
    """Keep files together for xdist loadfile and balance by selected case count."""
    if len(set(nodeids)) != len(nodeids):
        raise ValueError("The full Windows collection contains duplicate node IDs.")
    groups: dict[str, list[str]] = defaultdict(list)
    for nodeid in nodeids:
        groups[nodeid.partition("::")[0]].append(nodeid)
    parts: tuple[list[str], list[str]] = ([], [])
    for path in sorted(groups, key=lambda path: (-len(groups[path]), path)):
        min(parts, key=len).extend(sorted(groups[path]))
    return parts


def pytest_addoption(parser: Any) -> None:
    parser.addoption("--windows-shard", type=int, choices=(1, 2), required=True)
    parser.addoption("--windows-shard-report", type=Path, required=True)


def pytest_configure(config: Any) -> None:
    # The report-only verifier on the aggregate job needs only stdlib.
    import pytest

    class Shard:
        def __init__(self) -> None:
            self.part: int = config.getoption("windows_shard")
            self.full: list[str] = []
            self.completed: list[str] = []
            self.inconsistent = False

        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, items: list[Any]) -> None:
            self.full = sorted(item.nodeid for item in items)
            picked = set(partition(self.full)[self.part - 1])
            dropped = [item for item in items if item.nodeid not in picked]
            items[:] = [item for item in items if item.nodeid in picked]
            config.hook.pytest_deselected(items=dropped)

        @pytest.hookimpl(optionalhook=True)
        def pytest_testnodedown(self, node: Any) -> None:
            full = getattr(node, "workeroutput", {}).get("windows_full_collection")
            if not full or (self.full and full != self.full):
                self.inconsistent = True
            elif not self.full:
                self.full = full

        @pytest.hookimpl(tryfirst=True)
        def pytest_runtest_logreport(self, report: Any) -> None:
            if report.when == "teardown" and not hasattr(config, "workeroutput"):
                self.completed.append(report.nodeid)
                report.user_properties.append(("sp_nodeid", report.nodeid))

        def pytest_sessionfinish(self, session: Any) -> None:
            if hasattr(config, "workeroutput"):
                config.workeroutput["windows_full_collection"] = self.full
                return
            if self.inconsistent:
                session.exitstatus = pytest.ExitCode.TESTS_FAILED
                self.full = []  # The aggregate cannot use inconsistent evidence.
            config.getoption("windows_shard_report").write_text(
                json.dumps({"part": self.part, "full": self.full, "completed": sorted(self.completed)}),
                encoding="utf-8",
            )

    config.pluginmanager.register(Shard())


def verify(first: Path, second: Path, merged: Path, minimum: int) -> int:
    one, two = (json.loads((path / "windows-coverage.json").read_text(encoding="utf-8"))
                for path in (first, second))
    if one["part"] != 1 or two["part"] != 2 or not one["full"] or one["full"] != two["full"]:
        raise ValueError("Windows shards did not report the same full collection and distinct parts.")
    parts = partition(one["full"])
    combined = ET.Element("testsuites")
    actual: list[str] = []
    for path, report, expected in zip((first, second), (one, two), parts):
        if not expected or Counter(report["completed"]) != Counter(expected):
            raise ValueError(f"Windows part {report['part']} did not run exactly its assigned node IDs.")
        cases = list(ET.parse(path / "pytest.xml").iter("testcase"))
        junit_ids = [case.find("properties/property[@name='sp_nodeid']") for case in cases]
        if Counter(prop.get("value") if prop is not None else None for prop in junit_ids) != Counter(expected):
            raise ValueError(f"Windows part {report['part']} has mismatched JUnit node IDs.")
        suite = ET.SubElement(combined, "testsuite")
        suite.extend(cases)
        actual.extend(report["completed"])
    if Counter(actual) != Counter(one["full"]):
        raise ValueError("Windows test IDs are missing or repeated across parts.")
    ET.ElementTree(combined).write(merged, encoding="utf-8", xml_declaration=True)
    print(f"Both Windows parts ran exactly the full {len(actual)}-test selection.")
    return check_skips(["check_skips.py", str(merged), "Windows", "--minimum", str(minimum)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    parser.add_argument("merged", type=Path)
    parser.add_argument("--minimum", type=int, default=2700)
    args = parser.parse_args()
    try:
        raise SystemExit(verify(args.first, args.second, args.merged, args.minimum))
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as exc:
        raise SystemExit(f"Windows backend coverage could not be verified: {exc}") from exc
