"""The weekly per-test coverage map: coverage.py's data file → test → files → lines."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import coverage_map as cm  # noqa: E402
import newest_train as nt  # noqa: E402

# coverage.py's schema 7, the tables the map reads (coverage/sqldata.py).
SCHEMA = """
CREATE TABLE coverage_schema (version integer);
CREATE TABLE meta (key text, value text, unique (key));
CREATE TABLE file (id integer primary key, path text, unique (path));
CREATE TABLE context (id integer primary key, context text, unique (context));
CREATE TABLE line_bits (file_id integer, context_id integer, numbits blob, unique (file_id, context_id));
"""


def numbits(*lines: int) -> bytes:
    value = sum(1 << line for line in set(lines))
    return value.to_bytes((value.bit_length() + 7) // 8, "little")


def data_file(path: Path, root: Path, rows: dict[tuple[str, str], tuple[int, ...]], *, schema=7, arcs="0") -> Path:
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.execute("INSERT INTO coverage_schema VALUES (?)", (schema,))
    con.executemany("INSERT INTO meta VALUES (?, ?)", [("version", "7.18.0"), ("has_arcs", arcs)])
    for (file, context), lines in rows.items():
        con.execute("INSERT OR IGNORE INTO file (path) VALUES (?)", (str(root / file),))
        con.execute("INSERT OR IGNORE INTO context (context) VALUES (?)", (context,))
        con.execute("INSERT INTO line_bits SELECT file.id, context.id, ? FROM file, context"
                    " WHERE file.path = ? AND context.context = ?", (numbits(*lines), str(root / file), context))
    con.commit()
    con.close()
    return path


def test_a_test_owns_the_union_of_its_phases_per_file(tmp_path):
    store, util = "backend/backend/store.py", "backend/backend/util.py"
    data = data_file(tmp_path / ".coverage", tmp_path, {
        (store, "tests/test_a.py::test_one|setup"): (1, 2, 3),
        (store, "tests/test_a.py::test_one|run"): (3, 4, 400),
        (util, "tests/test_a.py::test_one|teardown"): (7,),
        (util, "tests/test_a.py::TestB::test_two[x|y]|run"): (8, 9),
        (store, ""): (1, 2, 5),
    })
    result = cm.coverage_map(data, tmp_path, "backend", "c" * 40)
    assert result["format"] == "sp-coverage-map/1" and result["commit"] == "c" * 40
    assert result["coverage"] == "7.18.0" and result["test_root"] == "backend"
    assert result["files"] == [store, util]
    assert result["tests"] == {
        "tests/test_a.py::test_one": [[0, 5], [1, 1]],  # lines 1-4 and 400: 3 is counted once
        "tests/test_a.py::TestB::test_two[x|y]": [[1, 2]],
    }
    assert result["outside_tests"] == [[0, 3]]  # run while no test ran: the imports


def test_the_command_writes_compact_json_and_refuses_a_map_without_tests(tmp_path, monkeypatch):
    data = data_file(tmp_path / ".coverage", tmp_path, {
        ("backend/backend/store.py", "tests/test_a.py::test_one|run"): (1,),
    })
    output = tmp_path / "coverage-map.json"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    argv = ["coverage_map.py", str(data), str(output), "--root", str(tmp_path), "--commit", "abc"]
    assert cm.main(argv) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["tests"] == {"tests/test_a.py::test_one": [[0, 1]]}
    assert " " not in output.read_text(encoding="utf-8")
    assert summary.read_text(encoding="utf-8").startswith("Coverage map: 1 tests, 1 files")
    # Only the imports recorded (contexts were not switched per test): refused.
    assert cm.main([*argv, "--minimum", "2"]) == 1


@pytest.mark.parametrize("schema, arcs, message", [
    (6, "0", "coverage data schema 6, this reads 7"),
    (7, "1", "branch data (--cov-branch)"),
])
def test_data_it_cannot_read_is_refused_by_name(tmp_path, capsys, schema, arcs, message):
    data = data_file(tmp_path / ".coverage", tmp_path, {("a.py", "t|run"): (1,)}, schema=schema, arcs=arcs)
    assert cm.main(["coverage_map.py", str(data), str(tmp_path / "out.json"), "--root", str(tmp_path)]) == 1
    assert message in capsys.readouterr().err
    assert cm.main(["coverage_map.py", str(tmp_path / "missing"), str(tmp_path / "out.json")]) == 1


def test_the_map_reads_what_the_pinned_coverage_writes(tmp_path):
    """The real coverage.py (requirements-dev.txt): a schema change fails here."""
    import importlib.util

    coverage = pytest.importorskip("coverage")
    source = tmp_path / "backend" / "mapped" / "shapes.py"
    source.parent.mkdir(parents=True)
    source.write_text("def area(w, h):\n    if w < 0:\n        return 0\n    return w * h\n", encoding="utf-8")
    cov = coverage.Coverage(data_file=str(tmp_path / ".coverage"), source=[str(source.parent)], config_file=False)
    # Python 3.14 defaults to sys.monitoring, which drops switched contexts;
    # the weekly job runs 3.12, whose default is this one.
    cov.set_option("run:core", "ctrace")
    cov.start()
    try:
        spec = importlib.util.spec_from_file_location("sp_coverage_map_shapes", source)
        assert spec and spec.loader
        shapes = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(shapes)  # under "": outside any test
        cov.switch_context("tests/test_shapes.py::test_area|run")
        shapes.area(2, 3)
        cov.switch_context("tests/test_shapes.py::test_negative|run")
        shapes.area(-1, 3)
    finally:
        cov.stop()
    cov.save()
    result = cm.coverage_map(tmp_path / ".coverage", tmp_path, "backend", "abc")
    assert result["files"] == ["backend/mapped/shapes.py"]
    assert result["tests"] == {
        "tests/test_shapes.py::test_area": [[0, 2]],      # the if, the product
        "tests/test_shapes.py::test_negative": [[0, 2]],  # the if, the early return
    }
    assert result["outside_tests"] == [[0, 1]]  # the def, run at import


COMMITS = {
    "1": {"message": "Train 23: four branches", "committer": {"date": "2026-12-06T10:00:00Z"}},
    "2": {"message": "Train 24: two branches", "committer": {"date": "2026-12-07T09:00:00Z"}},
    "3": {"message": "Merge something", "committer": {"date": "2026-12-07T11:00:00Z"}},
    "4": {"message": "Train 25: newer but not a candidate", "committer": {"date": "2026-12-07T12:00:00Z"}},
}


def branch(name: str, sha: str) -> dict:
    return {"name": name, "commit": {"sha": sha}}


def test_monday_maps_the_newest_train_and_a_run_by_hand_its_own_commit():
    branches = [branch("ci-candidate-1", "1"), branch("ci-try", "2"), branch("ci-candidate-2", "3"),
                branch("feature", "4"), branch("main", "4")]
    assert nt.pick("schedule", "sha", branches, COMMITS.__getitem__) == "ci-try"
    assert nt.pick("schedule", "sha", [branch("ci-candidate-2", "3")], COMMITS.__getitem__) == "main"
    assert nt.pick("workflow_dispatch", "sha", branches, COMMITS.__getitem__) == "sha"


@pytest.mark.parametrize("message", ["Train 26: full checks", "test hub ladder: abc full candidate"])
def test_both_schedulers_pick_the_newest_pre_release(tmp_path, monkeypatch, message):
    import yaml

    branches = [branch("ci-pre-release", "5"), branch("ci-try", "2"), branch("ci-hub", "6")]
    commits = {
        **COMMITS,
        "5": {"message": message, "committer": {"date": "2026-12-07T13:00:00Z"}},
        "6": {"message": message, "committer": {"date": "2026-12-07T14:00:00Z"}},
    }
    assert nt.pick("schedule", "sha", branches, commits.__getitem__) == "ci-pre-release"

    def api(argv, **_kwargs):
        path = argv[-1]
        data = branches if "/branches?" in path else {"commit": commits[path.rsplit("/", 1)[-1]]}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data))

    output = tmp_path / "output"
    for name, value in {"OWN": "sha", "EVENT": "schedule", "REPO": "owner/repo", "GITHUB_OUTPUT": str(output)}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(subprocess, "run", api)
    series = yaml.load((ROOT / ".github/workflows/series.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    exec(series["env"]["SERIES_PICK_TREE"], {})
    assert output.read_text(encoding="utf-8") == "ref=ci-pre-release\n"


def test_the_weekly_job_runs_on_monday_or_when_asked_and_alone_when_asked():
    import yaml

    weekly = yaml.load((ROOT / ".github/workflows/weekly.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    inputs = weekly["on"]["workflow_dispatch"]["inputs"]
    assert inputs["coverage_map"] == {"description": inputs["coverage_map"]["description"],
                                      "type": "boolean", "default": "false"}
    monday = next(entry["cron"] for entry in weekly["on"]["schedule"] if entry["cron"].endswith("* * 1"))
    job = weekly["jobs"]["coverage"]
    assert job["if"] == ("${{ github.event.schedule == '%s' || inputs.coverage_map || inputs.expect_failure }}"
                         % monday)
    assert job["runs-on"] == "ubuntu-latest"
    for job_id in ("heavy", "properties", "codex-latest", "claude-latest"):
        assert weekly["jobs"][job_id]["if"].endswith("&& !inputs.coverage_map }}"), job_id
    assert "(inputs.coverage_map && 'Coverage map' || 'Weekly')" in weekly["run-name"]
    suite = next(step for step in job["steps"] if step.get("id") == "suite")
    assert "--cov=backend --cov-context=test --cov-report=" in suite["run"]
    assert suite["run"].split()[-1] == "tests" and "heavy" not in suite["run"]  # the whole suite, as Linux 3.12
    upload = next(step for step in job["steps"] if step.get("uses") == "actions/upload-artifact@v7")
    assert upload["with"]["name"] == "coverage-map-attempt-${{ github.run_attempt }}"
    assert upload["with"]["path"].split() == ["backend/coverage-map.json", "backend/pytest.xml"]
    assert upload["with"]["retention-days"] == "90"
    # The pins the map's reader was written for.
    pins = (ROOT / "backend/requirements-dev.txt").read_text(encoding="utf-8").splitlines()
    assert {"pytest-cov==7.1.0", "coverage==7.18.0"} <= set(pins)
