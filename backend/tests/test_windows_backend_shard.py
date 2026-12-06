"""Windows shards cover precisely the full collection and keep skip checks."""

import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

CI = Path(__file__).resolve().parents[2] / "scripts" / "ci"
NODES = ["tests/test_a.py::test_a[1]", "tests/test_a.py::test_a[2]",
         "tests/test_b.py::TestB::test_b", "tests/test_c.py::test_c[has :: and /]"]


@pytest.fixture()
def shard(monkeypatch):
    monkeypatch.syspath_prepend(str(CI))
    import windows_backend_shard

    return windows_backend_shard


def test_every_collected_file_is_owned_by_exactly_one_part(shard):
    full = [*NODES, "tests/test_new.py::test_new"]
    first, second = shard.partition(full)
    assert sorted(first + second) == sorted(full)
    assert tuple(shard.partition(list(reversed(full)))) == (first, second)
    assert all(sum(any(case.partition("::")[0] == file for case in part) for part in (first, second)) == 1
               for file in {case.partition("::")[0] for case in full})
    with pytest.raises(ValueError, match="duplicate node IDs"):
        shard.partition([*full, full[0]])


def evidence(root, part, full, completed, *, junit=None, skip_reason=None):
    root.mkdir()
    (root / "windows-coverage.json").write_text(json.dumps({
        "part": part, "full": full, "completed": completed,
    }), encoding="utf-8")
    suite = ET.Element("testsuite")
    for nodeid in completed if junit is None else junit:
        case = ET.SubElement(suite, "testcase", name=nodeid)
        props = ET.SubElement(case, "properties")
        ET.SubElement(props, "property", name="sp_nodeid", value=nodeid)
    if skip_reason:
        ET.SubElement(suite[-1], "skipped", message=skip_reason)
    ET.ElementTree(suite).write(root / "pytest.xml")


@pytest.mark.parametrize(("reason", "minimum", "expected"), [
    (None, 4, 0), ("a Unix pty", 3, 0), ("unexplained", 3, 1), ("a Unix pty", 4, 1),
])
def test_combined_check_uses_all_cases_and_windows_skip_rules(shard, tmp_path, reason, minimum, expected):
    one, two = shard.partition(NODES)
    first, second, merged = (tmp_path / name for name in ("first", "second", "merged.xml"))
    evidence(first, 1, NODES, one)
    evidence(second, 2, NODES, two, skip_reason=reason)
    assert shard.verify(first, second, merged, minimum) == expected
    assert len(list(ET.parse(merged).iter("testcase"))) == len(NODES)


@pytest.mark.parametrize("error", ["missing", "duplicate", "wrong-junit", "different-collection"])
def test_aggregate_rejects_incomplete_or_overlapping_evidence(shard, tmp_path, error):
    one, two = shard.partition(NODES)
    first, second = tmp_path / "first", tmp_path / "second"
    evidence(first, 1, NODES, one)
    full = NODES[:-1] if error == "different-collection" else NODES
    completed = [two[0], two[0]] if error == "duplicate" else two[:-1] if error == "missing" else two
    evidence(second, 2, full, completed, junit=one if error == "wrong-junit" else None)
    with pytest.raises(ValueError):
        shard.verify(first, second, tmp_path / "merged.xml", 1)
