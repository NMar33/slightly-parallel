"""The CI rerun of failed tests: once, as data, from the JUnit report the step wrote."""

import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import rerun_failed as rf  # noqa: E402

PROJECT = '''
import os
from pathlib import Path

import pytest

SEEN = Path(__file__).with_name("seen")


def test_passes():
    pass


def test_always_fails():
    assert False


def test_flaky():
    first = not SEEN.exists()
    SEEN.write_text("once")
    assert not first


class TestGroup:
    @pytest.mark.parametrize("value", ["has :: and /", "b"])
    def test_param(self, value):
        assert value == "b"


def test_slow():
    if os.environ.get("RERUN_SLOW"):
        import time
        time.sleep(30)
'''


@pytest.fixture
def project(tmp_path):
    (tmp_path / "tests" / "deep").mkdir(parents=True)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")  # the rootdir, as backend/ in CI
    (tmp_path / "tests" / "test_sample.py").write_text(PROJECT, encoding="utf-8")
    (tmp_path / "tests" / "deep" / "test_other.py").write_text("def test_x():\n    assert False\n", encoding="utf-8")
    return tmp_path


def first_run(project: Path) -> Path:
    report = project / "pytest.xml"
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report}", "tests"],
                   cwd=project, capture_output=True, check=False)
    return report


def case(classname: str, name: str, *children: str, nodeid: str = "") -> ET.Element:
    element = ET.Element("testcase", classname=classname, name=name)
    for tag in children:
        ET.SubElement(element, tag, message="x")
    if nodeid:
        ET.SubElement(ET.SubElement(element, "properties"), "property", name="sp_nodeid", value=nodeid)
    return element


def test_node_ids_come_from_the_module_file_then_the_classes(project):
    assert rf.nodeid(case("tests.test_sample.TestGroup", "test_param[has :: and /]"), project) == (
        "tests/test_sample.py::TestGroup::test_param[has :: and /]")
    assert rf.nodeid(case("tests.deep.test_other", "test_x"), project) == "tests/deep/test_other.py::test_x"
    # The Windows parts record the node ID; a collection error has no class.
    assert rf.nodeid(case("ignored", "ignored", nodeid="tests/a.py::t"), project) == "tests/a.py::t"
    assert rf.nodeid(case("", "tests.test_broken", "error"), project) is None
    assert rf.nodeid(case("tests.test_gone", "test_y"), project) is None


def test_only_the_failed_tests_are_rerun_and_a_pass_reads_flaky(project, tmp_path):
    report = first_run(project)
    output = project / "pytest-rerun.xml"
    lines = rf.report(report, output, project, limit=50, timeout=120)
    rows = {row.split(" | ")[0].strip("| `"): row for row in lines if row.startswith("| `")}
    assert set(rows) == {
        "tests/test_sample.py::test_always_fails",
        "tests/test_sample.py::test_flaky",
        "tests/test_sample.py::TestGroup::test_param[has :: and /]",
        "tests/deep/test_other.py::test_x",
    }
    assert rows["tests/test_sample.py::test_flaky"].endswith("| failed | passed: flaky |")
    assert rows["tests/test_sample.py::test_always_fails"].endswith("| failed | failed again |")
    second, _ = rf.read(output, project)
    assert set(second) == set(rows)  # the passing tests did not run again
    assert ET.parse(output).getroot().find("testsuite").get("name") == rf.SUITE_NAME


def test_more_failures_than_the_limit_rerun_nothing(project):
    output = project / "pytest-rerun.xml"
    lines = rf.report(first_run(project), output, project, limit=3, timeout=120)
    assert lines[-1] == "4 tests failed in pytest.xml, more than 3: none was rerun."
    assert not output.exists()


def test_a_collection_error_is_named_and_not_rerun(project):
    (project / "tests" / "test_broken.py").write_text("import no_such_module\n", encoding="utf-8")
    report = first_run(project)
    lines = rf.report(report, project / "pytest-rerun.xml", project, limit=50, timeout=120)
    assert any(line.startswith("Failed with no test to rerun (a collection error; 1): `tests.test_broken`")
               for line in lines)
    assert not any("test_broken" in line for line in lines if line.startswith("| `"))


def test_a_rerun_past_its_time_is_stopped_and_said(project, monkeypatch):
    report = project / "pytest.xml"
    suite = ET.Element("testsuite")
    suite.append(case("tests.test_sample", "test_slow", "failure"))
    ET.ElementTree(suite).write(report)
    monkeypatch.setenv("RERUN_SLOW", "1")
    lines = rf.report(report, project / "pytest-rerun.xml", project, limit=50, timeout=2)
    assert "rerun once (stopped after 2 s" in "\n".join(lines)
    assert lines[-1] == "| `tests/test_sample.py::test_slow` | failed | no result |"


@pytest.mark.parametrize("content", [None, "<testsuites><testsuite>", "<testsuites/>"])
def test_no_report_or_no_failure_reruns_nothing_and_exits_0(tmp_path, monkeypatch, content):
    report = tmp_path / "pytest.xml"
    if content is not None:
        report.write_text(content, encoding="utf-8")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert rf.main(["rerun_failed.py", str(report), str(tmp_path / "out.xml"), "--root", str(tmp_path)]) == 0
    text = summary.read_text(encoding="utf-8")
    assert "nothing rerun" in text and not (tmp_path / "out.xml").exists()


def test_the_rerun_never_changes_the_jobs_result(project, monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    report = first_run(project)
    argv = ["rerun_failed.py", str(report), str(project / "pytest-rerun.xml"), "--root", str(project)]
    assert rf.main(argv) == 0  # tests failed again: the first run is the verdict
    assert "failed again" in summary.read_text(encoding="utf-8")


# The CI jobs that rerun: every backend pytest job of CI (full), as data.
RERUN_JOBS = {
    "backend": ("pytest.xml", "backend-rerun-${{ matrix.os }}-py${{ matrix.python }}"
                "${{ matrix.shard && format('-part-{0}', matrix.shard) || '' }}-attempt-${{ github.run_attempt }}"),
    "backend-macos": ("pytest.xml", "backend-rerun-${{ matrix.os }}-py${{ matrix.python }}"
                      "${{ matrix.shard && format('-part-{0}', matrix.shard) || '' }}-attempt-${{ github.run_attempt }}"),
    "zones": ("pytest.xml", "backend-rerun-tz-${{ steps.rerun.outputs.name }}-attempt-${{ github.run_attempt }}"),
    "clock": ("clock.xml", "backend-rerun-clock-${{ steps.rerun.outputs.name }}-attempt-${{ github.run_attempt }}"),
}


@pytest.mark.parametrize("job_id", sorted(RERUN_JOBS))
def test_ci_reruns_each_backend_job_once_after_its_tests_and_keeps_the_report(job_id):
    import yaml

    config = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = config["jobs"][job_id]["steps"]
    by_id = {step["id"]: index for index, step in enumerate(steps) if "id" in step}
    tests, rerun, upload = steps[by_id["tests"]], steps[by_id["rerun"]], steps[by_id["rerun"] + 1]
    first, artifact = RERUN_JOBS[job_id]
    assert by_id["rerun"] == by_id["tests"] + 1
    assert f"--junitxml={first}" in tests["run"]
    assert rerun["if"] == "${{ failure() && !inputs.expect_failure && steps.tests.outcome == 'failure' }}"
    assert 0 < int(rerun["timeout-minutes"]) <= 10 and "continue-on-error" not in rerun
    assert rerun["run"].splitlines()[-1] == f"python ../scripts/ci/rerun_failed.py {first} pytest-rerun.xml"
    # The same clock and zone as the first run.
    assert rerun.get("env", {}) == tests.get("env", {})
    assert upload["uses"] == "actions/upload-artifact@v7"
    assert upload["if"] == "${{ !cancelled() && !inputs.expect_failure && steps.rerun.outcome != 'skipped' }}"
    assert upload["with"] == {"name": artifact, "path": "backend/pytest-rerun.xml",
                              "retention-days": "90", "if-no-files-found": "ignore"}


def test_the_artifact_names_have_no_character_github_refuses():
    import re

    import yaml

    config = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    refused = set('"\':<>|*?\\/\r\n')
    for job_id, key in (("zones", "tz"), ("clock", "at")):
        rerun = next(step for step in config["jobs"][job_id]["steps"] if step.get("id") == "rerun")
        found = re.fullmatch(r'echo "name=\$\{(\w+)//(\\?.)/-\}" >> "\$GITHUB_OUTPUT"', rerun["run"].splitlines()[0])
        assert found, rerun["run"]
        variable, replaced = found[1], found[2][-1]
        assert rerun["env"][variable] == "${{ matrix.%s }}" % key
        values = config["jobs"][job_id]["strategy"]["matrix"][key]
        assert any(replaced in value for value in values)
        assert not any(refused & set(value.replace(replaced, "-")) for value in values), values
