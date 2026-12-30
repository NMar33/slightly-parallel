"""Offline evidence and dispatch checks for the deliberate CI failure probe."""

import json
import os
import re
import shutil
import subprocess
import sys
from itertools import product
from pathlib import Path
from urllib.error import HTTPError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ci"))
import pipeline_probe as pp

SHA = "c" * 40
RUN_ID = 199
PROBE = pp.Probe("ci-probe", SHA, "101")


def step(number, name, conclusion="success"):
    return {"number": number, "name": name, "status": "completed", "conclusion": conclusion}


def job(job_id, label):
    windows = label.casefold().startswith("windows")
    return {
        "id": job_id,
        "name": f"Runner ({label})",
        "labels": ["github-hosted", label],
        "run_id": RUN_ID,
        "head_sha": SHA,
        "status": "completed",
        "conclusion": "failure",
        "steps": [
            step(1, "Set up job"),
            step(2, pp.START_STEP),
            step(3, pp.NATIVE_STEP, "failure"),
            step(4, pp.POWERSHELL_STEP, "failure" if windows else "skipped"),
            step(5, "Run normal tests", "skipped"),
            step(10, "Complete job"),
        ],
    }


def run_payload(workflow="windows.yml", **overrides):
    return {
        "id": RUN_ID,
        "head_branch": PROBE.branch,
        "head_sha": SHA,
        "event": "workflow_dispatch",
        "run_attempt": 1,
        "path": f".github/workflows/{workflow}@refs/heads/{PROBE.branch}",
        "display_title": f"Pipeline probe {PROBE.id} / {workflow}",
        "status": "completed",
        "conclusion": "failure",
        **overrides,
    }


def payload(jobs):
    return {"jobs": jobs, "total_count": len(jobs)}


def output(text):
    return "2026-11-25T08:03:19.4000210Z " + text + "\r\n"


def log(windows=False):
    contents = output(f"\x1b[36;1mecho '{pp.NATIVE}'\x1b[0m")
    contents += output(f"\x1b[36;1mecho '{pp.UNREACHABLE}'\x1b[0m")
    contents += output(pp.NATIVE) + output("##[error]Process completed with exit code 1.")
    if windows:
        contents += output(pp.POWERSHELL)
    return contents


def test_checks_each_runner_and_ignores_commands_written_to_the_log():
    jobs = [job(1, "ubuntu-latest"), job(2, "macos-15"), job(3, "WINDOWS-2025"), job(4, "ubuntu-24.04"),
            job(5, "ubuntu-22.04")]
    assert pp.check_jobs("terminal.yml", payload(jobs), SHA, RUN_ID) == jobs
    for row in jobs:
        pp.check_log(row, log(windows=row["id"] == 3))


def test_gated_probe_refuses_macos_runtime_after_linux_and_windows_fail():
    prerequisites = [job(1, "ubuntu-latest"), job(3, "windows-latest"), job(4, "ubuntu-24.04"), job(5, "ubuntu-22.04")]
    mac = job(2, "macos-15")
    dormant = dict(mac, name="Terminal window (macos-latest)", labels=[], steps=[], conclusion="skipped")
    assert pp.check_jobs("terminal.yml", payload([*prerequisites, dormant]), SHA, RUN_ID,
                         macos_phase=False) == prerequisites
    with pytest.raises(pp.ProbeError):
        pp.check_jobs("terminal.yml", payload([*prerequisites, mac]), SHA, RUN_ID, macos_phase=False)


def test_gated_probe_requires_all_skipped_macos_variants():
    expanded = sorted(name for name in pp.required_jobs("ci.yml") if "macos" in name.casefold())
    assert len(expanded) == 10
    skipped = [dict(job(index, "macos-latest"), name=name, steps=[], conclusion="skipped")
               for index, name in enumerate(expanded)]
    pp.check_skipped_macos("ci.yml", skipped)
    with pytest.raises(pp.ProbeError, match="missing skipped macOS jobs"):
        pp.check_skipped_macos("ci.yml", skipped[:-1])
    collapsed = [dict(job(index, "macos-latest"), name=name, steps=[], conclusion="skipped")
                 for index, name in enumerate(pp.MACOS_MATRIX_JOBS["ci.yml"])]
    pp.check_skipped_macos("ci.yml", collapsed)


def test_macos_probe_needs_successful_prerequisites_and_its_own_native_failure():
    prerequisites = [
        dict(job(number, label), conclusion="success", steps=[
            step(1, "Set up job"),
            step(2, "Pipeline probe prerequisites passed"),
            step(3, "Run normal tests", "skipped"),
            step(10, "Complete job"),
        ])
        for number, label in ((1, "ubuntu-latest"), (2, "ubuntu-24.04"), (3, "windows-latest"), (5, "ubuntu-22.04"))
    ]
    mac = job(4, "macos-15")
    assert pp.check_jobs("terminal.yml", payload([*prerequisites, mac]), SHA, RUN_ID,
                         macos_phase=True) == [mac]
    prerequisites[0]["steps"][1]["conclusion"] = "skipped"
    with pytest.raises(pp.ProbeError, match="prerequisite"):
        pp.check_jobs("terminal.yml", payload([*prerequisites, mac]), SHA, RUN_ID, macos_phase=True)


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda rows: rows.pop(), "expected 5 jobs"),
        (lambda rows: rows[1].update(id=rows[0]["id"]), "duplicate job"),
        (lambda rows: rows[1].update(name=rows[0]["name"]), "duplicate job"),
        (lambda rows: rows[1].update(head_sha="b" * 40), "wrong run or SHA"),
        (lambda rows: rows[1].update(run_id=999), "wrong run or SHA"),
        (lambda rows: rows[1].update(conclusion="cancelled"), "expected job failure"),
        (lambda rows: rows[1].update(conclusion="success"), "expected job failure"),
        (lambda rows: rows[1].update(labels=["github-hosted"]), "runner OS label"),
        (lambda rows: rows[1].update(labels=["ubuntu-latest"]), "expected Linux, macOS, Windows counts"),
        (lambda rows: rows[1]["steps"][1].update(number=1), "duplicate step numbers"),
        (lambda rows: rows[1]["steps"][1].update(conclusion="failure"), "unexpected probe steps"),
        (lambda rows: rows[2]["steps"][3].update(conclusion="skipped"), "unexpected probe steps"),
        (lambda rows: rows[1]["steps"][2].update(conclusion="success"), "unexpected probe steps"),
        (lambda rows: rows[1]["steps"][3].update(conclusion="failure"), "duplicate probe step"),
        (lambda rows: rows[1]["steps"][4].update(number=0), "unexpected probe steps"),
        (lambda rows: rows[1]["steps"][4].update(conclusion="success"), "regular step ran"),
        (lambda rows: rows[1]["steps"][4].update(conclusion="failure"), "regular step ran"),
    ],
)
def test_job_evidence_rejects_bad_runs(mutate, reason):
    jobs = [job(1, "ubuntu-latest"), job(2, "macos-latest"), job(3, "windows-latest"), job(4, "ubuntu-24.04"),
            job(5, "ubuntu-22.04")]
    mutate(jobs)
    with pytest.raises(pp.ProbeError, match=reason):
        pp.check_jobs("terminal.yml", payload(jobs), SHA, RUN_ID)


@pytest.mark.parametrize(
    "contents",
    [
        output(f"\x1b[36;1mWrite-Output '{pp.NATIVE}'\x1b[0m"),
        log(),
        log(windows=True) + output(pp.UNREACHABLE),
        log(windows=True) + output(pp.NATIVE),
        output(pp.POWERSHELL) + log(),
    ],
)
def test_log_evidence_requires_the_actual_commands_to_hit_their_failure_paths(contents):
    with pytest.raises(pp.ProbeError, match="expected runtime evidence"):
        pp.check_log(job(1, "windows-latest"), contents)


class FakeGitHub:
    def __init__(self, dispatch_result, runs=(), *, workflow="windows.yml", runner="windows-latest"):
        self.workflow = workflow
        self.runner = runner
        self.dispatch_result = dispatch_result
        self.runs = list(runs)
        self.calls = []

    def json(self, path, data=None):
        self.calls.append((path, data))
        if path.startswith(f"workflows/{self.workflow}/runs?"):
            return {"total_count": len(self.runs), "workflow_runs": self.runs}
        if path == f"workflows/{self.workflow}/dispatches":
            self.runs.append(run_payload(self.workflow))
            return self.dispatch_result
        if path == f"runs/{RUN_ID}":
            return self.runs[-1]
        if path == f"runs/{RUN_ID}/attempts/1/jobs?per_page=100":
            jobs = [job(1, self.runner)]
            if self.workflow == "dashboard-ab.yml":
                jobs.append(dict(job(2, self.runner), name="profile", conclusion="skipped", steps=[]))
            return payload(jobs)
        raise AssertionError(path)

    def request(self, path):
        assert path == "jobs/1/logs"
        return log(windows=self.runner.startswith("windows")).encode()

    def wait(self, seconds):
        raise AssertionError("fixture did not finish immediately")


@pytest.fixture
def windows_workflow(monkeypatch):
    monkeypatch.setattr(pp, "WORKFLOWS", {"windows.yml": (0, 0, 1)})


@pytest.mark.parametrize("dispatch_result", [{"workflow_run_id": RUN_ID}, {}])
def test_dispatch_response_with_or_without_run_id(dispatch_result, windows_workflow):
    # Other workflow_dispatch runs on the same branch are ordinary background noise.
    old_run = run_payload(display_title="Pipeline probe 202 / windows.yml")
    api = FakeGitHub(dispatch_result, [old_run])
    pp.verify(api, PROBE)
    assert [data for _, data in api.calls if data is not None] == [
        {"ref": PROBE.branch, "inputs": {"expect_failure": True, "probe_id": PROBE.id}},
    ]


def test_dashboard_probe_dispatches_once_with_required_candidate_ref(monkeypatch):
    workflow = "dashboard-ab.yml"
    monkeypatch.setattr(pp, "WORKFLOWS", {workflow: (1, 0, 0)})
    api = FakeGitHub({"workflow_run_id": RUN_ID}, workflow=workflow, runner="ubuntu-latest")
    pp.verify(api, PROBE)
    assert [(path, data) for path, data in api.calls if data is not None] == [
        (f"workflows/{workflow}/dispatches", {
            "ref": PROBE.branch,
            "inputs": {"expect_failure": True, "probe_id": PROBE.id, "candidate_ref": PROBE.branch},
        }),
    ]


def test_existing_dispatch_rejected_before_sending_a_post(windows_workflow):
    api = FakeGitHub({}, [run_payload()])
    with pytest.raises(pp.ProbeError, match="already dispatched"):
        pp.verify(api, PROBE)
    assert all(data is None for _, data in api.calls)


def test_duplicate_dispatch_evidence_is_rejected(windows_workflow):
    api = FakeGitHub({}, [run_payload(), run_payload(id=RUN_ID + 1)])
    with pytest.raises(pp.ProbeError, match="duplicate runs"):
        pp.verify(api, PROBE)


@pytest.mark.parametrize(
    "changed",
    [
        {"head_branch": "other-branch"},
        {"head_sha": "b" * 40},
        {"event": "push"},
        {"run_attempt": 2},
        {"path": ".github/workflows/terminal.yml"},
        {"display_title": "Pipeline probe 1011 / windows.yml"},
    ],
)
def test_wrong_workflow_run_cannot_supply_evidence(changed):
    assert not PROBE.matches(run_payload(**changed), "windows.yml")


def test_ambiguous_dispatch_uses_title_lookup_instead_of_retrying_post(monkeypatch):
    calls = []

    def unreachable(request, *, timeout):
        calls.append(request)
        raise HTTPError(request.full_url, 503, "service unavailable", {}, None)

    monkeypatch.setattr(pp, "urlopen", unreachable)
    api = pp.GitHub("org/project", "dummy", float("inf"))
    assert api.json("workflows/windows.yml/dispatches", {"ref": PROBE.branch}) == {}
    assert len(calls) == 1
    assert calls[0].get_method() == "POST"


def condition(value):
    return " ".join(value.removeprefix("${{").removesuffix("}}").split())


@pytest.mark.parametrize("workflow", pp.WORKFLOWS)
def test_production_jobs_accept_the_probe_and_isolate_normal_steps(workflow):
    import yaml

    path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / workflow
    config = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    inputs = config["on"]["workflow_dispatch"]["inputs"]
    assert inputs["expect_failure"]["type"] == "boolean"
    assert inputs["expect_failure"]["default"] == "false"
    assert "Pipeline probe {0} /" in config["run-name"]
    assert config["defaults"]["run"]["shell"] == "bash"
    for job_id, job in config["jobs"].items():
        if "matrix" in job.get("strategy", {}):
            assert job["strategy"]["fail-fast"] == "false"
        assert all("secrets." not in str(value) or "!inputs.expect_failure" in str(value)
                   for value in job.get("env", {}).values())
        if (workflow, job_id) == ("terminal-bench.yml", "output-report"):
            # This job consumes artifacts from the normal benchmark. Its
            # job-level guard blocks every step, even after a probe failure.
            assert condition(job["if"]) == "always() && !inputs.expect_failure && inputs.output_ladder"
            assert job["needs"] == "bench"
            continue
        if "uses" in job:
            # A called workflow (weekly.yml «Store series» → series.yml): its
            # own jobs carry the probe steps, checked below.
            continue
        start, native, powershell, *production = job["steps"]
        assert [step["name"] for step in (start, native, powershell)] == [
            pp.START_STEP, pp.NATIVE_STEP, pp.POWERSHELL_STEP,
        ]
        assert all("inputs.expect_failure" in step["if"] for step in (start, native, powershell))
        assert pp.NATIVE in native["run"] and pp.UNREACHABLE in native["run"]
        assert pp.POWERSHELL in powershell["run"] and pp.UNREACHABLE in powershell["run"]
        assert powershell["shell"] == "pwsh" and "failure()" in powershell["if"]
        if workflow in {"ci.yml", "terminal.yml"}:
            prerequisite = production.pop(0)
            assert prerequisite["name"] == "Pipeline probe prerequisites passed"
            assert condition(prerequisite["if"]) == "inputs.expect_failure && inputs.probe_macos && runner.os != 'macOS'"
        assert all("!inputs.expect_failure" in step["if"] for step in production)


@pytest.mark.parametrize("ladder, profile, content", list(product((False, True), repeat=3)))
def test_terminal_bench_runner_matrix_and_output_steps(ladder, profile, content):
    import yaml

    path = Path(__file__).resolve().parents[2] / ".github/workflows/terminal-bench.yml"
    config = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    inputs = config["on"]["workflow_dispatch"]["inputs"]
    for name in ("output_ladder", "output_profile", "output_content"):
        assert inputs[name]["type"] == "boolean" and inputs[name]["default"] == "false"
    bench = config["jobs"]["bench"]
    # The probe uses these same rows. Its dispatch leaves all three inputs
    # at their defaults, which must give one job on every runner OS.
    expression = condition(bench["strategy"]["matrix"]["include"])
    branches = re.fullmatch(
        r"fromJSON\(inputs\.output_ladder && \(inputs\.output_content \|\| inputs\.output_profile\) "
        r"&& '([^']+)' \|\| '([^']+)'\)",
        expression,
    )
    assert branches is not None, expression
    windows = {"os": "windows-latest", "name": "windows"}
    focused = ladder and (profile or content)
    assert json.loads(branches[1 if focused else 2]) == ([windows] if focused else [
        {"os": "ubuntu-latest", "name": "linux"},
        {"os": "macos-latest", "name": "macos"},
        windows,
    ])
    assert pp.WORKFLOWS["terminal-bench.yml"] == (1, 1, 1)

    assert bench["continue-on-error"] == "${{ !inputs.expect_failure }}"
    gates = {step.get("name"): condition(step["if"]) for step in bench["steps"]}
    assert gates["Try to install the official Windows Terminal MSIX bundle"] == (
        "!inputs.expect_failure && inputs.output_ladder && "
        "(!inputs.output_profile || inputs.output_content) && runner.os == 'Windows'"
    )
    assert gates["Benchmark output paths on one runner"] == "!inputs.expect_failure && inputs.output_ladder"
    assert gates["Raw output trials"] == "always() && !inputs.expect_failure && inputs.output_ladder"

    report = config["jobs"]["output-report"]
    downloads = [step for step in report["steps"] if step.get("uses", "").startswith("actions/download-artifact@")]
    assert [condition(step["if"]) for step in downloads] == [
        "inputs.output_profile || inputs.output_content",
        "!inputs.output_profile && !inputs.output_content",
    ]


def test_probe_registry_matches_the_exported_workflows():
    repo = Path(__file__).resolve().parents[2]
    workflow_dir = repo / ".github" / "workflows"
    exclusions = repo / "scripts" / "release-exclude.txt"
    excluded = set(exclusions.read_text(encoding="utf-8").splitlines()) if exclusions.is_file() else set()
    exported = {path.name for path in workflow_dir.glob("*.yml") if path.relative_to(repo).as_posix() not in excluded}
    assert set(pp.WORKFLOWS) == exported - {"pipeline-self-test.yml"} - pp.CALLED_ONLY


def test_called_only_workflows_are_called_and_never_dispatched():
    """series.yml runs inside Weekly («Store series»): GitHub takes a called
    workflow from the caller's own commit, so it works on a branch before it
    is on main, and the probe counts its jobs under weekly.yml."""
    import yaml

    root = Path(__file__).resolve().parents[2] / ".github" / "workflows"
    for name in pp.CALLED_ONLY:
        config = yaml.load((root / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        assert set(config["on"]) == {"workflow_call"}
        assert config["on"]["workflow_call"]["inputs"]["expect_failure"]["type"] == "boolean"
        assert config["defaults"]["run"]["shell"] == "bash"
        for job in config["jobs"].values():
            start, native, powershell, *production = job["steps"]
            assert [step["name"] for step in (start, native, powershell)] == [
                pp.START_STEP, pp.NATIVE_STEP, pp.POWERSHELL_STEP,
            ]
            assert powershell["shell"] == "pwsh" and "failure()" in powershell["if"]
            assert all("!inputs.expect_failure" in step["if"] for step in production)
    weekly = yaml.load((root / "weekly.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    series = weekly["jobs"]["series"]
    assert series["uses"] == "./.github/workflows/series.yml"
    assert "inputs.expect_failure" in series["if"] and "inputs.probe_id == 'series'" in series["if"]
    assert series["with"]["expect_failure"] == "${{ inputs.expect_failure == true }}"
    others = [job for job_id, job in weekly["jobs"].items() if job_id not in {"series", "batch", "coverage", "quick"}]
    assert others and all("inputs.probe_id != 'series'" in job["if"] for job in others)
    callers = {job["uses"].removeprefix("./.github/workflows/") for job in weekly["jobs"].values() if "uses" in job}
    assert callers == pp.CALLED_ONLY
    for job in weekly["jobs"].values():
        if "uses" in job:
            assert "inputs.expect_failure" in job["if"]
            assert job["with"]["expect_failure"] == "${{ inputs.expect_failure == true }}"


def test_quick_dispatch_reaches_all_fast_jobs_and_keeps_their_reports():
    import yaml

    root = Path(__file__).resolve().parents[2] / ".github" / "workflows"
    weekly = yaml.load((root / "weekly.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    quick = yaml.load((root / "quick.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    fields = ("macos_tests", "windows_tests", "compat_tests")
    inputs = weekly["on"]["workflow_dispatch"]["inputs"]
    assert all(inputs[key]["type"] == "string" and inputs[key]["default"] == "" for key in ("quick_label", *fields))
    assert "format('Quick {0}', inputs.quick_label)" in weekly["run-name"]
    assert all("!inputs.quick_label && !inputs.coverage_map" in weekly["jobs"][key]["if"]
               for key in ("heavy", "properties", "codex-latest", "claude-latest"))
    caller = weekly["jobs"]["quick"]
    assert caller["if"] == "${{ inputs.quick_label != '' || inputs.expect_failure }}"
    assert caller["uses"] == "./.github/workflows/quick.yml"
    assert caller["with"] == {**{field: f"${{{{ inputs.{field} }}}}" for field in fields},
                               "expect_failure": "${{ inputs.expect_failure == true }}"}

    jobs = quick["jobs"]
    assert {name: job["runs-on"] for name, job in jobs.items()} == {
        "macos-fast": "macos-latest", "windows-fast": "windows-latest", "linux-compat-fast": "ubuntu-latest",
        "frontend-fast": "ubuntu-latest", "playwright-fast": "ubuntu-latest", "window-plain-fast": "ubuntu-latest",
    }
    assert jobs["linux-compat-fast"]["strategy"] == {
        "fail-fast": "false", "matrix": {"python": ["3.11", "3.14"]},
    }
    assert pp.WORKFLOWS["weekly.yml"] == (13, 7, 7)
    assert quick["permissions"] == {"contents": "read"}
    families = {
        "macos-fast": "backend-junit-macos-latest-py3.12",
        "windows-fast": "backend-junit-windows-latest-py3.12",
        "linux-compat-fast": "backend-junit-ubuntu-latest-py${{ matrix.python }}",
        "frontend-fast": "junit-vitest-node22",
        "playwright-fast": "junit-e2e-linux",
        "window-plain-fast": "junit-terminal-window-ubuntu-latest-plain",
    }
    attempt = "-attempt-${{ github.run_attempt }}"
    for name, job in jobs.items():
        assert "needs" not in job and int(job["timeout-minutes"]) > 0
        upload = next(step for step in job["steps"] if step.get("name") == "Upload JUnit reports")
        assert upload["uses"] == "actions/upload-artifact@v7"
        assert upload["with"]["name"] == families[name] + attempt
        assert upload["if"] == "${{ !cancelled() && !inputs.expect_failure }}"
        assert upload["with"]["retention-days"] == "90"
        assert upload["with"]["if-no-files-found"] == "ignore"

    for name, field in zip(("macos-fast", "windows-fast", "linux-compat-fast"), fields, strict=True):
        assert jobs[name]["if"] == f"${{{{ inputs.expect_failure || inputs.{field} != 'none' }}}}"
        steps = jobs[name]["steps"]
        setup = next(index for index, step in enumerate(steps) if step.get("uses") == "actions/setup-python@v7")
        validate = steps[setup + 1]
        assert validate["run"] == f"python scripts/ci/batch_plan.py --pytest-only {field} > backend/quick-tests.txt"
        fallback = validate["env"]["QUICK_TESTS"]
        assert "github.event_name != 'workflow_dispatch'" in fallback and f"inputs.{field}" in fallback
        index = next(i for i, step in enumerate(steps) if step.get("id") == "tests")
        first, rerun, report = steps[index:index + 3]
        assert first["run"] == "python -m pytest -vv -rs -n 4 --durations=25 --junitxml=pytest.xml @quick-tests.txt"
        assert "PYTHONUTF8" not in first.get("env", {})
        assert rerun.get("env", {}) == first.get("env", {})
        assert rerun["id"] == "rerun" and rerun["timeout-minutes"] == "8"
        assert rerun["if"] == "${{ failure() && !inputs.expect_failure && steps.tests.outcome == 'failure' }}"
        assert rerun["run"] == "python ../scripts/ci/rerun_failed.py pytest.xml pytest-rerun.xml"
        assert report["uses"] == "actions/upload-artifact@v7"
        assert report["with"]["name"] == families[name].replace("backend-junit", "backend-rerun") + attempt
        assert report["with"]["path"] == "backend/pytest-rerun.xml"
        assert report["if"] == "${{ !cancelled() && !inputs.expect_failure && steps.rerun.outcome != 'skipped' }}"

    budgets = next(step for step in jobs["frontend-fast"]["steps"] if step.get("name") == "Refactoring budgets")
    assert budgets["run"].splitlines() == [
        "git fetch --no-tags --depth=1 origin refs/heads/main",
        "python3 scripts/ci/refactoring_budget.py --base FETCH_HEAD",
    ]
    for name, directory in (
        ("playwright-fast", "frontend/test-results"),
        ("window-plain-fast", "desktop/e2e/test-results"),
    ):
        traces = jobs[name]["steps"][-1]
        assert traces["if"] == "${{ !inputs.expect_failure && failure() }}"
        assert traces["uses"] == "actions/upload-artifact@v7"
        assert directory in traces["with"]["path"].splitlines()


@pytest.mark.parametrize("workflow,job_id", [("ci.yml", "codex"), ("weekly.yml", "codex-latest")])
def test_codex_checks_use_a_clean_profile_in_a_step_context(workflow, job_id):
    import yaml

    root = Path(__file__).resolve().parents[2]
    config = yaml.safe_load((root / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    job = config["jobs"][job_id]
    assert "CODEX_HOME" not in job["env"], "GitHub has no runner context in a job env"
    setup, rpc, server = job["steps"][-3:]
    assert "with an empty profile" in setup["name"]
    assert rpc["run"].endswith("--expect-signed-out") and server["run"].endswith("--expect-signed-out")
    for step in (setup, rpc, server):
        assert step["env"]["CODEX_HOME"] == "${{ runner.temp }}/sp-signed-out-codex"


def test_dispatched_run_is_resolved_from_the_workflow_listing(windows_workflow):
    class LaggingGitHub(FakeGitHub):
        def json(self, path, data=None):
            if path == f"runs/{RUN_ID}":
                # The run ID exists before all fields from the dispatch reach this endpoint.
                return {"id": RUN_ID, "status": "queued", "display_title": "Windows"}
            return super().json(path, data)

    api = LaggingGitHub({"workflow_run_id": RUN_ID}, [])
    pp.verify(api, PROBE)


def test_exact_listing_must_match_the_returned_dispatch_id(windows_workflow):
    api = FakeGitHub({"workflow_run_id": RUN_ID + 1}, [])
    with pytest.raises(pp.ProbeError, match="listed probe run 199 does not match dispatch 200"):
        pp.verify(api, PROBE)


@pytest.mark.parametrize("workflow", ["agents", "ci", "weekly"])
def test_live_and_test_workflows_default_to_read_only_repository_access(workflow):
    import re

    path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / f"{workflow}.yml"
    policy = re.search(r"(?m)^permissions:\n((?:  [a-z-]+: [a-z-]+\n)+)", path.read_text(encoding="utf-8"))
    assert policy and policy[1].strip() == "contents: read"


def test_live_agent_checkout_does_not_leave_credentials_in_git():
    import re

    path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "agents.yml"
    blocks = re.findall(r"(?m)^      - uses: actions/checkout@[^\n]+\n((?:        [^\n]+\n)+)", path.read_text(encoding="utf-8"))
    assert blocks and all("          persist-credentials: false\n" in block for block in blocks)


@pytest.mark.parametrize(("workflow", "job"), [
    ("ci", "real-cli"), ("ci", "codex"),
    ("weekly", "codex-latest"), ("weekly", "claude-latest"),
])
def test_stub_cli_jobs_discard_checkout_credentials(workflow, job):
    import re

    path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / f"{workflow}.yml"
    body = re.search(rf"(?ms)^  {job}:\n(.*?)(?=^  [a-z-]+:\n|\Z)", path.read_text(encoding="utf-8"))
    assert body
    checkout = re.search(r"(?m)^      - uses: actions/checkout@[^\n]+\n((?:        [^\n]+\n)+)", body[1])
    assert checkout and "          persist-credentials: false\n" in checkout[1]


def test_live_openai_credentials_are_routed_to_separate_tools():
    import yaml

    root = Path(__file__).resolve().parents[2]
    agents = yaml.safe_load((root / ".github/workflows/agents.yml").read_text(encoding="utf-8"))
    machine = yaml.safe_load((root / ".github/workflows/machine.yml").read_text(encoding="utf-8"))
    codex = "CODEX_OPENAI_API_KEY"
    opencode = "OPENAI_API_KEY"
    login = next(step for step in agents["jobs"]["agent"]["steps"] if step.get("name") == "Codex, logged in with the key")
    assert login["env"].get(codex) == "${{ secrets.CODEX_OPENAI_API_KEY }}"
    assert opencode not in login["env"]
    assert f"printenv {codex}" in login["run"]
    agent_steps = agents["jobs"]["agent"]["steps"]
    for step in agent_steps:
        for name, tool in ((codex, "codex"), (opencode, "opencode")):
            if name not in step.get("env", {}) or step is login:
                continue
            assert f"matrix.tool == '{tool}' && secrets.{name}" in step["env"][name]
    assert machine["jobs"]["machine"]["needs"] == "preflight"
    assert "needs.preflight.result == 'success'" in machine["jobs"]["machine"]["if"]
    for workflow in (agents, machine):
        job = workflow["jobs"]["preflight"]
        probe = next(step for step in job["steps"] if step.get("name") == "Check provider access, authentication and model errors")
        assert "uses" not in probe
        assert "scripts/ci/agent_preflight.py" in probe["run"]
        for name, profile in ((codex, "openai-codex"), (opencode, "openai-opencode")):
            assert f"matrix.provider == '{profile}' && secrets.{name}" in probe["env"][name]
    for name, bootstrap in (("bootstrap.sh", f"printenv {codex}"), ("bootstrap.ps1", "$env:CODEX_OPENAI_API_KEY | codex.cmd")):
        source = (root / "scripts/machine" / name).read_text(encoding="utf-8")
        assert bootstrap in source
        assert f"printenv {opencode} | codex" not in source
        assert "$env:OPENAI_API_KEY | codex" not in source


def test_ci_snapshot_pushes_do_not_enqueue_workflows():
    import yaml

    workflow_dir = Path(__file__).resolve().parents[2] / ".github" / "workflows"
    events = {
        path.name: yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["on"]
        for path in sorted(workflow_dir.iterdir())
        if path.suffix in {".yml", ".yaml"}
    }
    assert {name: event["push"].get("branches") for name, event in events.items() if "push" in event} == {
        "ci.yml": ["main", "master"],
        "terminal-bench.yml": ["ci-bench"],
    }
    for workflow in ("weekly.yml", "pipeline-self-test.yml"):
        assert set(events[workflow]) == {"schedule", "workflow_dispatch"}
    for workflow in ("ci.yml", "terminal.yml"):
        assert "workflow_dispatch" in events[workflow]


def dashboard_ab_workflow():
    import yaml

    path = Path(__file__).resolve().parents[2] / ".github/workflows/dashboard-ab.yml"
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_dashboard_ab_only_runs_the_paired_comparison_on_manual_dispatch():
    config = dashboard_ab_workflow()
    assert set(config["on"]) == {"workflow_dispatch"}
    inputs = config["on"]["workflow_dispatch"]["inputs"]
    mode = inputs["mode"]
    assert mode["type"] == "choice"
    assert mode["default"] == "quick"
    assert mode["options"] == ["quick", "profile"]
    assert config["permissions"] == {"contents": "read"}
    assert set(config["jobs"]) == {"compare", "profile"}
    compare = config["jobs"]["compare"]
    profile = config["jobs"]["profile"]
    assert profile["steps"] == compare["steps"]
    assert profile["runs-on"] == compare["runs-on"]
    assert compare["runs-on"] == "ubuntu-latest"
    assert (compare["timeout-minutes"], profile["timeout-minutes"]) == ("15", "165")
    assert condition(compare["if"]) == "inputs.expect_failure || inputs.mode != 'profile'"
    assert condition(profile["if"]) == "!inputs.expect_failure && inputs.mode == 'profile'"
    assert "needs" not in compare and "strategy" not in compare and "continue-on-error" not in compare
    steps = compare["steps"]
    checkouts = [s["with"] for s in steps if s.get("uses", "").startswith("actions/checkout@")]
    assert [s["path"] for s in checkouts] == ["harness", "baseline", "candidate"]
    assert all(s["persist-credentials"] == "false" for s in checkouts)
    assert [s["ref"] for s in checkouts[1:]] == ["${{ inputs.base_ref }}", "${{ inputs.candidate_ref }}"]
    assert pp.WORKFLOWS["dashboard-ab.yml"] == (1, 0, 0)


def test_dashboard_ab_modes_run_separate_comparators_and_publish_separate_evidence():
    compare = dashboard_ab_workflow()["jobs"]["compare"]
    steps = compare["steps"]
    quick, = [s for s in steps if "scripts/perf/compare.py baseline candidate --report-only" in s.get("run", "")]
    profile, = [s for s in steps if "scripts/perf/profile_compare.py" in s.get("run", "")]
    assert condition(quick["if"]) in {
        "!inputs.expect_failure && inputs.mode == 'quick'",
        "!inputs.expect_failure && inputs.mode != 'profile'",
    }
    assert condition(profile["if"]) == "!inputs.expect_failure && inputs.mode == 'profile'"
    assert all("continue-on-error" not in step for step in (quick, profile))
    commands = profile["run"]
    assert "env -i " in commands
    assert re.search(r"scripts/verify\.py queue --timeout 9300(?:\s|$)", commands)
    assert "baseline candidate --full" in commands
    summary, = [s for s in steps if "GITHUB_STEP_SUMMARY" in s.get("run", "")]
    artifact, = [s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")]
    assert all(condition(step["if"]) == "always() && !inputs.expect_failure" for step in (summary, artifact))
    assert "profile.json" in artifact["with"]["path"].splitlines()
    assert "comparison.txt" in artifact["with"]["path"].splitlines()
    assert summary["env"]["MEASUREMENT"] == "${{ steps.measurement.outcome }}"
    assert summary["env"]["PROFILE"] == "${{ steps.profile.outcome }}"


def dashboard_shell(*, windows):
    git = shutil.which("git")
    if not windows:
        return shutil.which("bash"), git
    roots = []
    if git:
        roots.extend(Path(git).parents[:3])
    for folder in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if value := os.environ.get(folder):
            roots.append(Path(value) / "Git")
    # PATH can resolve bash.exe to the WSL launcher before Git for Windows.
    for root in roots:
        for path in (root / "bin/bash.exe", root / "usr/bin/bash.exe"):
            if path.is_file():
                bundled_git = root / "cmd/git.exe"
                return str(path), str(bundled_git) if bundled_git.is_file() else git
    return None, git


@pytest.fixture(scope="module")
def dashboard_tools():
    bash, git = dashboard_shell(windows=sys.platform == "win32")
    if not bash:
        pytest.skip("dashboard profile shell test requires Git Bash on Windows or Bash on Unix")
    if not git:
        pytest.skip("dashboard profile shell test requires Git")
    env = {**os.environ, "PATH": os.pathsep.join((str(Path(git).parent), os.environ["PATH"]))}
    shell = [bash, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c"]
    # An explicit non-login Git Bash needs its own Unix tools on PATH.
    prefix = 'export PATH="/usr/bin:$PATH"\n' if sys.platform == "win32" else ""
    probe = subprocess.run(
        [*shell, prefix + 'for tool in git jq; do command -v "$tool" >/dev/null || printf "%s\n" "$tool"; done'],
        env=env, check=True, capture_output=True, text=True,
    )
    if missing := probe.stdout.split():
        pytest.skip(f"dashboard profile shell is missing required tools: {', '.join(missing)}")
    return shell, git, env, prefix


def test_dashboard_shell_prefers_git_bash_over_system32(tmp_path, monkeypatch):
    git = tmp_path / "Git" / "cmd" / "git.exe"
    bash = git.parent.parent / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.touch()
    wsl = tmp_path / "Windows" / "System32" / "bash.exe"
    monkeypatch.setattr(shutil, "which", lambda tool: str(git if tool == "git" else wsl))
    assert dashboard_shell(windows=True) == (str(bash), str(git))


def test_dashboard_shell_finds_standard_windows_install_without_git_on_path(tmp_path, monkeypatch):
    git = tmp_path / "Git" / "cmd" / "git.exe"
    bash = git.parent.parent / "usr" / "bin" / "bash.exe"
    for program in (git, bash):
        program.parent.mkdir(parents=True)
        program.touch()
    monkeypatch.setenv("ProgramW6432", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda tool: None)
    assert dashboard_shell(windows=True) == (str(bash), str(git))


def test_dashboard_shell_rejects_system32_when_git_bash_is_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("ProgramW6432", raising=False)
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.setattr(shutil, "which", lambda tool: str(tmp_path / "System32" / f"{tool}.exe"))
    assert dashboard_shell(windows=True)[0] is None


def make_dashboard_checkout(path, label, git):
    subprocess.run([git, "init", "--quiet", str(path)], capture_output=True, check=True)
    checkout = [git, "-C", str(path)]
    subprocess.run(
        [*checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
         "commit", "--allow-empty", "--quiet", "-m", label],
        capture_output=True,
        check=True,
    )
    return subprocess.check_output([*checkout, "rev-parse", "--verify", "HEAD^{commit}"], text=True).strip()


def decisive_dashboard_sample():
    return {
        "miniature": False,
        "resources": {"tree_rss_peak_bytes": 3 * 2**30, "scratch_peak_bytes": 2 * 2**30},
        "seed": {"version": 1, "observed": {"tasks": 1170}, "differences": {}},
        "readback": {"projects": 17, "chats": 284, "tasks": 1170, "turns": 12514},
        "telemetry": {"segments": 1, "invalid_records": 0,
                      "readiness": {"git_ready_ms": 35024, "analytics_ready_ms": 216061}},
        "windows": {
            name: {"counts": {"tabs": {"planned": 4, "started": 4, "completed": 4, "missed": 0}},
                   "missing": [], "violations": []}
            for name in ("cold", "ordinary", "peak")
        },
    }


@pytest.mark.parametrize(
    ("exit_status", "verdict", "defect", "successful"),
    [
        (1, "regression", "", True),
        (0, "within limit", "", True),
        (0, "not proven", "", True),
        (2, "not proven", "", False),
        (1, "not proven", "", False),
        (0, "regression", "", False),
        (1, "regression", "miniature", False),
        (1, "regression", "worker-error", False),
        (1, "regression", "abbreviated-sha", False),
        (1, "regression", "wrong-sha", False),
        (1, "regression", "experiment-verdict", False),
        (1, "regression", "seven-runs", False),
        (1, "regression", "eight-characters", False),
        (1, "regression", "eight-empty-objects", False),
        (1, "regression", "eight-duplicate-base-runs", False),
        (1, "regression", "missing-window", False),
        (1, "regression", "incomplete-window", False),
        (1, "regression", "no-regressed-metric", False),
        (1, "regression", "missing-verdict", False),
        (1, "regression", "malformed-json", False),
        (1, "regression", "missing-file", False),
    ],
)
def test_dashboard_profile_shell_only_accepts_matching_exit_and_valid_report(
    tmp_path, dashboard_tools, exit_status, verdict, defect, successful,
):
    shell, git, env, prefix = dashboard_tools
    compare = dashboard_ab_workflow()["jobs"]["compare"]
    profile, = [step for step in compare["steps"] if step.get("id") == "profile"]
    base_sha = make_dashboard_checkout(tmp_path / "baseline", "baseline fixture commit", git)
    candidate_sha = make_dashboard_checkout(tmp_path / "candidate", "candidate fixture commit", git)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "python"
    fake = tmp_path / "fake-profile.json"
    runs = [{"pair": pair, "side": side, "sample": decisive_dashboard_sample()}
            for pair in range(1, 5) for side in ("base", "candidate")]
    measurement = {"verdict": verdict, "runs": runs[:1] if verdict == "not proven" else runs,
                   "metrics": {"cold.tabs.p95_ms": {"verdict": verdict, "ratios": [1.4] * 4}}}
    payload = {"mode": "full", "verdict": verdict, "base_sha": base_sha, "candidate_sha": candidate_sha,
               "experiments": {"full": measurement}}
    if defect == "miniature":
        payload["mode"] = "miniature"
    elif defect == "worker-error":
        payload["error"] = "worker failed"
    elif defect == "abbreviated-sha":
        payload["base_sha"] = base_sha[:7]
    elif defect == "wrong-sha":
        payload["candidate_sha"] = base_sha
    elif defect == "experiment-verdict":
        measurement["verdict"] = "within limit"
    elif defect == "seven-runs":
        runs.pop()
    elif defect == "eight-characters":
        measurement["runs"] = "abcdefgh"
    elif defect == "eight-empty-objects":
        measurement["runs"] = [{}] * 8
    elif defect == "eight-duplicate-base-runs":
        measurement["runs"] = [runs[0]] * 8
    elif defect == "missing-window":
        runs[0]["sample"]["windows"].pop("peak")
    elif defect == "incomplete-window":
        runs[0]["sample"]["windows"]["ordinary"]["missing"].append("expected receipt")
    elif defect == "no-regressed-metric":
        measurement["metrics"]["cold.tabs.p95_ms"]["verdict"] = "within limit"
    elif defect == "missing-verdict":
        del payload["verdict"]
    report = None if defect == "missing-file" else "{malformed" if defect == "malformed-json" else json.dumps(payload)
    if report is not None:
        fake.write_text(report, encoding="utf-8")
    command = "/bin/cp ./fake-profile.json profile.json\n" if report is not None else ""
    shim.write_text(
        "#!/bin/bash\n"
        '[[ -z "${SP_TEST_TOKEN+x}" ]] || exit 97\n'
        'printf "%s\\n" "$@" > called.txt\n'
        + command
        + f"exit {exit_status}\n",
        encoding="utf-8",
        newline="\n",
    )
    shim.chmod(0o700)
    result = subprocess.run(
        [*shell, prefix + 'export PATH="$PWD/bin:$PATH" RUNNER_TEMP="$PWD"\n' + profile["run"]],
        cwd=tmp_path,
        env={**env, "SP_TEST_TOKEN": "synthetic"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == successful, result.stderr
    assert (tmp_path / "called.txt").read_text(encoding="utf-8").splitlines() == [
        "harness/scripts/verify.py", "queue", "--timeout", "9300", "--", "python",
        "harness/scripts/perf/profile_compare.py", "baseline", "candidate", "--full", "--output", "profile.json",
    ]
    if successful:
        summary = (tmp_path / "comparison.txt").read_text(encoding="utf-8")
        assert "Synthetic profile:" in summary and "Base:" in summary and "Candidate:" in summary


# What the macOS jobs wait for. CI (full): the fast checks only:
# frontend (lint, types, build, budgets,
# case clash), clock; not the dependency audit, which a new advisory turns
# red whatever the change. The interactive macOS job also waits for its own
# Linux and Windows run. Terminal window: its checks job (case clash, build,
# the window's unit tests), not the whole window matrix.
MACOS_WAITS_FOR = {"ci.yml": {"python-checks", "frontend", "clock"}, "terminal.yml": {"window-checks"}}


@pytest.mark.parametrize("workflow", ["ci.yml", "terminal.yml"])
def test_macos_waits_for_the_named_linux_and_windows_jobs(workflow):
    import yaml

    path = Path(__file__).resolve().parents[2] / ".github/workflows" / workflow
    config = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert "concurrency" not in config
    jobs = config["jobs"]
    macos = set()
    for name, job in jobs.items():
        assert "concurrency" not in job
        matrix = job.get("strategy", {}).get("matrix", {})
        systems = matrix.get("os", [job["runs-on"]])
        if "macos-latest" in systems:
            assert systems == ["macos-latest"], f"{name} mixes macOS with jobs it must wait for"
            macos.add(name)
    assert macos
    for name in macos:
        fast = MACOS_WAITS_FOR[workflow]
        expected = set(jobs) - macos if fast is None else fast | ({"interactive-cli"} if name == "interactive-cli-macos" else set())
        assert set(jobs[name]["needs"]) == expected, name
        # The pipeline probe skips macOS by failing what it waits for: each
        # of those jobs runs the probe's failing step.
        for need in expected:
            assert any(step.get("name") == "Pipeline probe rejects a failed native command" for step in jobs[need]["steps"]), need
        statement = condition(jobs[name].get("if", ""))
        assert "always()" not in statement
        assert "inputs.expect_failure ||" not in statement


# A result per test, kept for the test hub's history: every
# JUnit artifact is uploaded whatever the tests' outcome and kept 90 days.
JUNIT_UPLOADS = {
    "ci.yml": {
        "backend-junit-${{ matrix.os }}-py${{ matrix.python }}-attempt-${{ github.run_attempt }}",
        "windows-backend-part-${{ matrix.shard }}",
        "backend-junit-windows-latest-py3.12-attempt-${{ github.run_attempt }}",
        "junit-vitest-node${{ matrix.node }}-attempt-${{ github.run_attempt }}",
        "junit-e2e-linux-attempt-${{ github.run_attempt }}",
        "junit-e2e-macos-attempt-${{ github.run_attempt }}",
    },
    "terminal.yml": {
        "junit-terminal-window-${{ matrix.os }}${{ matrix.suite == 'plain' && '-plain' || '' }}-attempt-${{ github.run_attempt }}",
        "junit-terminal-window-checks-attempt-${{ github.run_attempt }}",
    },
    "batch.yml": {"junit-batch-${{ matrix.kind }}-${{ matrix.os }}-attempt-${{ github.run_attempt }}"},
}


@pytest.mark.parametrize("workflow", sorted(JUNIT_UPLOADS))
def test_per_test_results_are_uploaded_whatever_the_outcome_and_kept_90_days(workflow):
    import yaml

    path = Path(__file__).resolve().parents[2] / ".github/workflows" / workflow
    config = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    uploads = {}
    for job in config["jobs"].values():
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/upload-artifact@"):
                name = step["with"]["name"]
                if "junit" in name or name.startswith("windows-backend-part-"):
                    uploads.setdefault(name, []).append(step)
    assert set(uploads) == JUNIT_UPLOADS[workflow]
    for name, steps in uploads.items():
        for step in steps:
            assert step["uses"] == "actions/upload-artifact@v7", name
            assert step["with"]["retention-days"] == "90", name
            statement = condition(step["if"])
            # The combined report runs only after its check passed.
            assert statement.startswith("!cancelled() && !inputs.expect_failure") or (
                statement == "!inputs.expect_failure" and step["with"]["if-no-files-found"] == "error"), name
            if name.startswith("junit-"):
                assert step["with"]["if-no-files-found"] == "ignore", name
