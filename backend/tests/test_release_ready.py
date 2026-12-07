"""scripts/release-ready.sh: a release needs CI (ci.yml) and the Terminal
window (terminal.yml) green on their first attempt for the branch's head
commit. The terminal bench must also prove its Windows Get-Content paths.

The publish folder is a real git repository with a "github" remote (a bare
one); gh is a stub that answers from files and logs what it was asked.
"""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.conftest import git_env

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release-ready.sh"

# Recorded from gh run list for the ci-next21 dispatch on 4 December 2026.
RECORDED_BENCH_FAILURE = [{
    "conclusion": "failure",
    "databaseId": 47237318344,
    "displayTitle": "Terminal bench",
    "event": "workflow_dispatch",
    "headSha": "bfe040e7968a97919d2ec1e9691a9b966817d4e2",
    "status": "completed",
}]

pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"),
                                reason="a bash script, run on Linux and macOS")

GH = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_GH/calls"
if [[ $1 == run && $2 == list ]]; then
  while [[ $# -gt 0 ]]; do [[ $1 == --workflow ]] && wf=$2; shift; done
  cat "$FAKE_GH/$wf" 2>/dev/null
  exit 0
fi
if [[ $1 == run && $2 == download ]]; then
  id=$3
  while [[ $# -gt 0 ]]; do
    [[ $1 == --dir ]] && dest=$2
    [[ $1 == --name ]] && artifact=$2
    shift
  done
  [[ $artifact == output-trials-windows ]] || exit 1
  cp "$FAKE_GH/trials_$id" "$dest/output-trials.json"
  exit $?
fi
if [[ $1 == api ]]; then
  if [[ $2 == */check-runs/*/annotations ]]; then
    job=${2%/annotations}
    [[ ! -e "$FAKE_GH/annotations_fail_${job##*/}" ]] || exit 1
    cat "$FAKE_GH/annotations_${job##*/}" 2>/dev/null || echo '[]'
    exit 0
  fi
  if [[ $* == *'/attempts/1/jobs?'* || $* == *'/jobs?'* ]]; then
    path=${*: -1}
    path=${path%/jobs*}
    path=${path%/attempts*}
    cat "$FAKE_GH/jobs_${path##*/}"
    exit $?
  fi
  id=${2##*/}
  if [[ $* == *'--jq .created_at'* ]]; then
    cat "$FAKE_GH/created_$id"
    exit $?
  fi
  cat "$FAKE_GH/attempt_$id" 2>/dev/null || echo 1
  exit 0
fi
exit 1
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=git_env(), check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def world(tmp_path):
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    publish = tmp_path / "publish"
    publish.mkdir()
    _git(publish, "init", "-q", "-b", "master")
    (publish / "a").write_text("a")
    _git(publish, "add", "a")
    _git(publish, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "a")
    _git(publish, "branch", "ci-windows")
    _git(publish, "remote", "add", "github", str(remote))
    _git(publish, "push", "-q", "github", "ci-windows")
    fake = tmp_path / "gh"
    fake.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(GH)
    (bin_dir / "gh").chmod(0o755)
    sha = _git(publish, "rev-parse", "HEAD")
    required_jobs = runpy.run_path(str(SCRIPT.parent / "ci" / "release_jobs.py"))["required_jobs"]

    bench_runs = [{
        "databaseId": 88, "headSha": sha, "status": "completed",
        "conclusion": "success", "event": "workflow_dispatch", "displayTitle": "Terminal bench",
    }]
    bench_steps = {
        "Bench (windows)": ("Benchmark output paths on one runner", "Raw output trials"),
        "output-report": ("Require measured trials for the selected output paths",),
    }
    trials = [
        {"case": case, "os": "win32", "status": "ok", "round": round_, "warmup": round_ == 0,
         **integrity}
        for case, integrity in (
            ("pty_powershell", {"record_count": 238304, "records_in_order": True, "reader_ms": 39000}),
            ("ws_powershell", {"record_count": 238304, "records_in_order": True, "reader_ms": 40200}),
            ("window_powershell", {"record_count": 238304, "records_in_order": True,
                                  "reader_ms": 41000, "visible_ms": 43700}),
            ("conhost", {}), ("windows_terminal", {}),
        )
        for round_ in range(3)
    ]
    for filename, rows in (
        ("terminal-bench.yml", bench_runs),
        ("jobs_88", {"total_count": 2, "jobs": [
            {"name": name, "head_sha": sha, "conclusion": "success",
             "steps": [{"name": step, "conclusion": "success"} for step in steps]}
            for name, steps in bench_steps.items()
        ]}),
        ("trials_88", trials),
    ):
        (fake / filename).write_text(json.dumps(rows))

    def run(*, proof_days_old: int = 1, benchmark_run: str = "", **workflows: str) -> subprocess.CompletedProcess:
        for name, line in workflows.items():
            filename = name.replace("_", "-").replace("-yml", ".yml")
            (fake / filename).write_text(line + "\n")
            path = fake / f"jobs_{line.split()[0]}"
            if not path.exists():
                try:
                    matrix = required_jobs(filename)
                except ValueError:
                    # The old release gate did not ask for these new workflows.
                    matrix = {}
                if filename == "pipeline-self-test.yml":
                    created = datetime.now(UTC) - timedelta(days=proof_days_old)
                    (fake / f"created_{line.split()[0]}").write_text(created.isoformat())
                if filename == "ci.yml":
                    matrix.update({f"CI job {i}": () for i in range(40 - len(matrix))})
                path.write_text(json.dumps({"total_count": len(matrix), "jobs": [
                    {"name": job, "head_sha": sha, "conclusion": "success",
                     "steps": [{"name": step, "conclusion": "success"} for step in steps]}
                    for job, steps in matrix.items()
                ]}))
        env = {**git_env(), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
               "FAKE_GH": str(fake), "SP_PUBLISH": str(publish), "SP_PUBLISH_REPO": "o/r",
               "SP_TERMINAL_BENCH_RUN": benchmark_run}
        return subprocess.run(["bash", str(SCRIPT), "ci-windows", "v9.9.9"], env=env,
                              capture_output=True, text=True, timeout=60)

    run.fake = fake  # type: ignore[attr-defined]
    return run


def test_both_green_prints_the_release_commands(world) -> None:
    r = world(ci_yml="11 completed success", terminal_yml="22 completed success",
              weekly_yml="33 completed success", agents_yml="44 completed success", machine_yml="55 completed success",
              user_profiles_yml="66 completed success", pipeline_self_test_yml="77 completed success")
    assert r.returncode == 0, r.stderr
    assert "CI run 11 passed" in r.stdout and "Machine full run 55 passed" in r.stdout
    assert "git tag -a v9.9.9" in r.stdout


GREEN = dict(ci_yml="11 completed success", terminal_yml="22 completed success",
             weekly_yml="33 completed success", agents_yml="44 completed success", machine_yml="55 completed success",
             user_profiles_yml="66 completed success", pipeline_self_test_yml="77 completed success")
# As GitHub answers for a job of run 47671477150 (7 Dec 2026): one test failed and passed on Playwright's retry.
FLAKY_SUMMARY = [{
    "annotation_level": "notice", "title": "🎭 Playwright Run Summary", "path": ".github", "start_line": 567,
    "message": "  1 flaky\n    e2e/tab-split.spec.ts:56:5 › a tab starts a new shell immediately to its right without splitting the window \n"
               "  9 skipped\n  150 passed (9.0m)",
}]
CLEAN_SUMMARY = [{"annotation_level": "notice", "title": "🎭 Playwright Run Summary", "path": ".github",
                  "start_line": 567, "message": "  4 skipped\n  156 passed (9.5m)"},
                 {"annotation_level": "notice", "title": "", "path": ".github", "start_line": 1,
                  "message": "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."}]


def _number_jobs(fake: Path, run_id: int) -> list[int]:
    """Give the run's jobs ids, as GitHub's answer has them."""
    path = fake / f"jobs_{run_id}"
    payload = json.loads(path.read_text())
    for n, job in enumerate(payload["jobs"]):
        job["id"] = run_id * 1000 + n
    path.write_text(json.dumps(payload))
    return [job["id"] for job in payload["jobs"]]


@pytest.mark.parametrize("workflow,run_id,label", [("ci_yml", 11, "CI"), ("terminal_yml", 22, "Terminal window")])
def test_a_test_that_passed_only_on_playwrights_retry_stops_the_release(world, workflow, run_id, label) -> None:
    """For a train such a run is green (failOnFlakyTests is off); for a release only first attempts count."""
    assert world(**GREEN).returncode == 0                       # writes the runs' jobs
    for run in (11, 22):
        for job in _number_jobs(world.fake, run):
            (world.fake / f"annotations_{job}").write_text(json.dumps(CLEAN_SUMMARY))
    clean = world(**GREEN)
    assert clean.returncode == 0, clean.stderr                  # summaries with no flaky test: released
    assert "/check-runs/11000/annotations" in (world.fake / "calls").read_text()

    flaky_job = run_id * 1000 + 1
    (world.fake / f"annotations_{flaky_job}").write_text(json.dumps(FLAKY_SUMMARY))
    r = world(**GREEN)
    assert r.returncode == 1
    assert f"{label} run {run_id}" in r.stderr and "passed only on Playwright's retry" in r.stderr
    assert "e2e/tab-split.spec.ts:56:5 › a tab starts a new shell immediately to its right" in r.stderr
    assert "git tag" not in r.stdout


def test_annotations_that_cannot_be_read_stop_the_release(world) -> None:
    assert world(**GREEN).returncode == 0
    job = _number_jobs(world.fake, 22)[0]
    (world.fake / f"annotations_fail_{job}").write_text("")
    r = world(**GREEN)
    assert r.returncode == 1
    assert "could not be read, so flaky tests cannot be ruled out" in r.stderr and "git tag" not in r.stdout


def test_release_selects_full_workflow_profiles_for_the_candidate(world) -> None:
    r = world(ci_yml="11 completed success", terminal_yml="22 completed success",
              weekly_yml="33 completed success", agents_yml="44 completed success", machine_yml="55 completed success",
              user_profiles_yml="66 completed success", pipeline_self_test_yml="77 completed success")
    assert r.returncode == 0, r.stderr
    rows = (world.fake / "calls").read_text(encoding="utf-8").splitlines()
    for workflow in ("terminal.yml", "user-profiles.yml"):
        invocation = next(line for line in rows if line.startswith("run list") and f"--workflow {workflow} " in line)
        assert 'startswith("Pipeline probe ")' in invocation
    # Weekly: exactly «Weekly», never a run titled «Store series» (the series
    # alone, weekly.yml's run-name) that GitHub lists for the same commit.
    for workflow, profile in (("ci.yml", "CI (full)"), ("agents.yml", "Agents (core, pinned)"),
                              ("machine.yml", "Machine (full)"), ("weekly.yml", "Weekly")):
        invocation = next(line for line in rows if line.startswith("run list") and f"--workflow {workflow} " in line)
        assert f'.displayTitle == "{profile}"' in invocation
        assert "--commit " in invocation


def test_a_red_window_stops_the_release(world) -> None:
    r = world(ci_yml="11 completed success", terminal_yml="22 completed failure")
    assert r.returncode == 1
    assert "Terminal window run 22" in r.stderr and "ended: failure" in r.stderr
    assert "git tag" not in r.stdout


def test_no_window_run_says_how_to_start_one(world) -> None:
    r = world(ci_yml="11 completed success")
    assert r.returncode == 1
    assert "no Terminal window run for" in r.stderr
    assert "gh workflow run terminal.yml --repo o/r --ref ci-windows" in r.stderr


def test_no_ci_run_says_so_and_not_still_null(world) -> None:
    r = world(terminal_yml="22 completed success")
    assert r.returncode == 1
    assert "no CI run for" in r.stderr and "null" not in r.stderr


def test_a_window_green_only_on_a_rerun_does_not_count(world) -> None:
    (world.fake / "attempt_22").write_text("2\n")
    r = world(ci_yml="11 completed success", terminal_yml="22 completed success")
    assert r.returncode == 1
    assert "Terminal window run 22" in r.stderr and "attempt 2" in r.stderr


def test_a_candidate_without_an_agents_run_cannot_release(world) -> None:
    r = world(ci_yml="11 completed success", terminal_yml="22 completed success",
              weekly_yml="33 completed success", machine_yml="55 completed success",
              user_profiles_yml="66 completed success", pipeline_self_test_yml="77 completed success")
    assert r.returncode == 1
    assert "no Agents run for" in r.stderr
    assert "git tag" not in r.stdout


def test_machine_cannot_release_without_measuring_all_model_costs(world) -> None:
    expected = dict(ci_yml="11 completed success", terminal_yml="22 completed success",
                    weekly_yml="33 completed success", agents_yml="44 completed success", machine_yml="55 completed success",
              user_profiles_yml="66 completed success", pipeline_self_test_yml="77 completed success")
    assert world(**expected).returncode == 0
    machine = world.fake / "jobs_55"
    page = json.loads(machine.read_text())
    job = next(job for job in page["jobs"] if job["name"] == "Machine full (ubuntu-latest)")
    job["steps"] = [step for step in job["steps"] if step["name"] != "Report CLI version and model cost"]
    machine.write_text(json.dumps(page))
    r = world(**expected)
    assert r.returncode == 1
    assert "Report CLI version and model cost" in r.stderr


@pytest.mark.parametrize(("change", "reason"), [
    ("missing", "no run"),
    ("failure", "run 47237318344 ended: failure"),
    ("cancelled", "run 88 ended: cancelled"),
    ("running", "run 88 is still in_progress"),
    ("other commit", "run 47237318344 is for bfe040e"),
    ("pipeline probe", "no run"),
    ("scheduled", "no run"),
    ("missing report", "required job missing: output-report"),
    ("red report", "job did not pass: output-report"),
    ("skipped report check", "Require measured trials for the selected output paths (skipped)"),
    ("missing trials", "did not prove the required output paths"),
    ("other profile", "expected all Windows Get-Content paths"),
    ("failed path", "pty_powershell round 0 is failed"),
    ("unavailable required path", "pty_powershell round 0 is unavailable"),
    ("lost record", "did not deliver all 238304 records in order"),
    ("out of order", "did not deliver all 238304 records in order"),
    ("missing reader time", "pty_powershell round 1 is missing a positive reader_ms"),
    ("invalid reader time", "ws_powershell round 1 is missing a positive reader_ms"),
    ("missing visible time", "window_powershell round 1 is missing a positive visible_ms"),
    ("invalid visible time", "window_powershell round 2 is missing a positive visible_ms"),
    ("missing round", "expected all Windows Get-Content paths"),
])
def test_terminal_bench_blocks_release_without_matching_proof(world, change, reason):
    runs_path = world.fake / "terminal-bench.yml"
    jobs_path = world.fake / "jobs_88"
    trials_path = world.fake / "trials_88"
    runs = json.loads(runs_path.read_text())
    jobs = json.loads(jobs_path.read_text())
    trials = json.loads(trials_path.read_text())
    if change == "missing":
        runs.clear()
    elif change == "failure":
        runs = [dict(RECORDED_BENCH_FAILURE[0], headSha=runs[0]["headSha"])]
    elif change == "cancelled":
        runs[0]["conclusion"] = "cancelled"
    elif change == "running":
        runs[0].update(status="in_progress", conclusion="")
    elif change == "other commit":
        runs = RECORDED_BENCH_FAILURE
    elif change == "pipeline probe":
        runs[0]["displayTitle"] = "Pipeline probe 777 / Terminal bench"
    elif change == "scheduled":
        runs[0]["event"] = "schedule"
    elif change == "missing report":
        jobs["jobs"].pop()
        jobs["total_count"] -= 1
    elif change == "red report":
        jobs["jobs"][1]["conclusion"] = "failure"
    elif change == "skipped report check":
        jobs["jobs"][1]["steps"][0]["conclusion"] = "skipped"
    elif change == "missing trials":
        trials_path.unlink()
    elif change == "other profile":
        trials[0]["case"] = "pty_console_write"
    elif change == "failed path":
        trials[0]["status"] = "failed"
    elif change == "unavailable required path":
        trials[0]["status"] = "unavailable"
    elif change == "lost record":
        trials[0]["record_count"] -= 1
    elif change == "out of order":
        trials[0]["records_in_order"] = False
    elif change == "missing reader time":
        trials[1].pop("reader_ms")
    elif change == "invalid reader time":
        trials[4]["reader_ms"] = True
    elif change == "missing visible time":
        trials[7].pop("visible_ms")
    elif change == "invalid visible time":
        trials[8]["visible_ms"] = float("inf")
    else:
        trials[0]["round"] = 1
    runs_path.write_text(json.dumps(runs))
    jobs_path.write_text(json.dumps(jobs))
    if trials_path.exists():
        trials_path.write_text(json.dumps(trials))

    r = world(**BASE_RUNS, user_profiles_yml="66 completed success",
              pipeline_self_test_yml="77 completed success")
    assert r.returncode == 1
    assert "git merge" not in r.stdout and "git tag" not in r.stdout
    assert len(r.stderr.splitlines()) == 1
    assert "Terminal bench" in r.stderr
    assert reason in r.stderr
    assert "gh workflow run terminal-bench.yml --repo o/r --ref ci-windows -f output_ladder=true -f output_content=true" in r.stderr


def test_terminal_bench_selects_the_candidate_and_allows_optional_native_comparisons(world):
    runs_path = world.fake / "terminal-bench.yml"
    candidate, = json.loads(runs_path.read_text())
    runs_path.write_text(json.dumps([
        dict(candidate, databaseId=89, displayTitle="Pipeline probe 777 / Terminal bench"),
        dict(candidate, databaseId=90, headSha="a" * 40),
        candidate,
    ]))
    trials_path = world.fake / "trials_88"
    trials = json.loads(trials_path.read_text())
    for row in trials:
        if row["case"] in ("conhost", "windows_terminal"):
            row["status"] = "unavailable"
    trials_path.write_text(json.dumps(trials))

    r = world(**BASE_RUNS, user_profiles_yml="66 completed success",
              pipeline_self_test_yml="77 completed success")
    assert r.returncode == 0, r.stderr
    assert "Terminal bench run 88 passed" in r.stdout
    assert "Compare" in r.stdout and "manual" in r.stdout
    assert "git tag -a v9.9.9" in r.stdout


def test_release_can_select_an_older_focused_dispatch(world):
    path = world.fake / "terminal-bench.yml"
    candidate, = json.loads(path.read_text())
    path.write_text(json.dumps([
        dict(candidate, databaseId=89),
        dict(candidate, databaseId=90, displayTitle="Pipeline probe 777 / Terminal bench"),
        candidate,
    ]))
    ordinary_jobs = json.loads((world.fake / "jobs_88").read_text())
    ordinary_jobs["jobs"] += [
        dict(ordinary_jobs["jobs"][0], name=f"Bench ({system})")
        for system in ("linux", "macos")
    ]
    ordinary_jobs["total_count"] = 4
    (world.fake / "jobs_89").write_text(json.dumps(ordinary_jobs))
    workflows = dict(BASE_RUNS, user_profiles_yml="66 completed success",
                     pipeline_self_test_yml="77 completed success")
    assert world(**workflows).returncode == 1
    selected = world(benchmark_run="88", **workflows)
    assert selected.returncode == 0, selected.stderr
    assert "Terminal bench run 88 passed" in selected.stdout
    rejected = world(benchmark_run="90", **workflows)
    assert rejected.returncode == 1
    assert "run 90 is not a Terminal bench dispatch" in rejected.stderr


@pytest.mark.parametrize("variant", ["one tool", "no key", "smoke instead of core", "different SHA"])
def test_green_workflow_with_incomplete_agents_evidence_is_blocked(world, variant) -> None:
    expected = dict(ci_yml="11 completed success", terminal_yml="22 completed success",
                    weekly_yml="33 completed success", agents_yml="44 completed success", machine_yml="55 completed success",
              user_profiles_yml="66 completed success", pipeline_self_test_yml="77 completed success")
    assert world(**expected).returncode == 0
    agents_file = world.fake / "jobs_44"
    page = json.loads(agents_file.read_text())
    if variant == "one tool":
        page["jobs"] = page["jobs"][:3]
        page["total_count"] = 3
    elif variant == "no key":
        page["jobs"][0]["steps"][0]["conclusion"] = "skipped"
    elif variant == "smoke instead of core":
        page["jobs"][0]["steps"][0]["name"] = "An agent from clone to its work on the pages (smoke, pinned)"
    else:
        page["jobs"][0]["head_sha"] = "a" * 40
    agents_file.write_text(json.dumps(page))
    r = world(**expected)
    assert r.returncode == 1
    assert "Agents run 44" in r.stderr
    assert "git tag" not in r.stdout


BASE_RUNS = dict(ci_yml="11 completed success", terminal_yml="22 completed success",
                 weekly_yml="33 completed success", agents_yml="44 completed success",
                 machine_yml="55 completed success")


def test_all_old_gates_green_without_profiles_cannot_release(world):
    r = world(**BASE_RUNS, pipeline_self_test_yml="77 completed success")
    assert r.returncode == 1
    assert "no User profiles run" in r.stderr
    assert "git tag" not in r.stdout


def test_all_positive_runs_without_a_pipeline_self_test_cannot_release(world):
    r = world(**BASE_RUNS, user_profiles_yml="66 completed success")
    assert r.returncode == 1
    assert "no Pipeline self-test run" in r.stderr
    assert "git tag" not in r.stdout


@pytest.mark.parametrize("age", [9, -1])
def test_pipeline_self_test_must_be_recent(world, age):
    r = world(**BASE_RUNS, user_profiles_yml="66 completed success",
              pipeline_self_test_yml="77 completed success", proof_days_old=age)
    assert r.returncode == 1
    assert "Pipeline self-test run 77 is outside" in r.stderr
    assert "git tag" not in r.stdout


@pytest.mark.parametrize(("run_id", "text"), [(22, "ConPTY"), (66, "Cyrillic"), (77, "native probe")])
def test_release_needs_the_named_coverage_in_each_new_gate(world, run_id, text):
    expected = dict(BASE_RUNS, user_profiles_yml="66 completed success",
                    pipeline_self_test_yml="77 completed success")
    assert world(**expected).returncode == 0
    path = world.fake / f"jobs_{run_id}"
    page = json.loads(path.read_text())
    target = next(step for job in page["jobs"] for step in job["steps"] if text in step["name"])
    target["conclusion"] = "skipped"
    path.write_text(json.dumps(page))
    result = world(**expected)
    assert result.returncode == 1
    assert text in result.stderr
    assert "git tag" not in result.stdout


@pytest.mark.parametrize("change", ["missing", "skipped", "cancelled", "duplicated", "renamed", "wrong SHA",
                                    "skipped suite", "extra suite"])
@pytest.mark.parametrize("linux_job", ["Terminal window (ubuntu-latest)", "Terminal window plain (ubuntu-latest)"])
def test_terminal_release_rejects_incomplete_split(linux_job, change):
    checker = runpy.run_path(str(SCRIPT.parent / "ci" / "release_jobs.py"))
    required = checker["required_jobs"]("terminal.yml")
    jobs = [{"name": name, "head_sha": "abc", "conclusion": "success",
             "steps": [{"name": step, "conclusion": "success"} for step in steps]}
            for name, steps in required.items()]
    evidence = {"jobs": jobs, "total_count": len(jobs)}
    assert not checker["problem"]("terminal.yml", evidence, "abc")
    target = next(job for job in jobs if job["name"] == linux_job)
    if change == "missing":
        jobs.remove(target)
    elif change == "duplicated":
        jobs.append(target)
    elif change == "renamed":
        target["name"] += " renamed"
    elif change == "wrong SHA":
        target["head_sha"] = "def"
    elif change == "skipped suite":
        target["steps"][0]["conclusion"] = "skipped"
    elif change == "extra suite":
        other = next(job for job in jobs if "ubuntu-latest" in job["name"] and job != target)
        other["steps"].append(target["steps"][0].copy())
    else:
        target["conclusion"] = change
    evidence["total_count"] = len(jobs)
    assert checker["problem"]("terminal.yml", evidence, "abc")
