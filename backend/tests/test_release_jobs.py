from pathlib import Path
from runpy import run_path

import pytest


@pytest.mark.parametrize("workflow", ["agents.yml", "machine.yml"])
@pytest.mark.parametrize("bad_provider", [None, "anthropic", "openai/codex", "openai/opencode"])
def test_release_gate_requires_each_provider_preflight(workflow, bad_provider):
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "a" * 40
    jobs = [
        {"name": name, "head_sha": sha, "conclusion": "success",
         "steps": [{"name": step, "conclusion": "success"} for step in steps]}
        for name, steps in module["required_jobs"](workflow).items() if not name.endswith(" key")
    ]
    for provider in ("anthropic", "openai/codex", "openai/opencode"):
        jobs.append({"name": f"L0 {provider} key", "head_sha": sha, "conclusion": "success", "steps": [
            {"name": "Check provider access, authentication and model errors",
             "conclusion": "skipped" if provider == bad_provider else "success"},
        ]})
    problem = module["problem"](workflow, {"jobs": jobs, "total_count": len(jobs)}, sha)
    if bad_provider is None:
        assert not problem
    else:
        assert f"required step did not pass: L0 {bad_provider}" in problem


@pytest.mark.parametrize("missing", [
    "Interactive agent (opencode, windows-latest)",
    "Interactive agent (claude-code, ubuntu-latest, trust dialog)",
    "Interactive agent (claude-code, macos-latest, trust dialog)",
    "Interactive agent (claude-code, windows-latest, trust dialog)",
])
def test_full_ci_cannot_release_with_a_missing_interactive_stub_job(missing):
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "b" * 40
    jobs = [
        {"name": name, "head_sha": sha, "conclusion": "success",
         "steps": [{"name": step, "conclusion": "success"} for step in steps]}
        for name, steps in module["required_jobs"]("ci.yml").items() if name != missing
    ]
    issue = module["problem"]("ci.yml", {"jobs": jobs, "total_count": len(jobs)}, sha)
    assert issue == f"required job missing: {missing}"


@pytest.mark.parametrize("os", ["macos-latest", "windows-latest"])
def test_full_ci_requires_the_offline_codex_core_on_all_systems(os):
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "c" * 40
    job_name = f"Interactive agent (codex, {os})"
    step_name = module["OFFLINE_CORE"]
    jobs = [
        {"name": name, "head_sha": sha, "conclusion": "success", "steps": [
            {"name": step, "conclusion": "success"} for step in steps if name != job_name or step != step_name
        ]}
        for name, steps in module["required_jobs"]("ci.yml").items()
    ]
    issue = module["problem"]("ci.yml", {"jobs": jobs, "total_count": len(jobs)}, sha)
    assert issue == f"required step did not pass: {job_name} / {step_name} (missing)"


def test_pipeline_proof_rejects_a_duplicate_named_step():
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    workflow = "pipeline-self-test.yml"
    name, (step,) = next(iter(module["required_jobs"](workflow).items()))
    sha = "d" * 40
    payload = {"total_count": 1, "jobs": [
        {"name": name, "head_sha": sha, "conclusion": "success",
         "steps": [{"name": step, "conclusion": "failure"}, {"name": step, "conclusion": "success"}]},
    ]}
    assert module["problem"](workflow, payload, sha) == f"duplicate required step: {name} / {step}"


@pytest.mark.parametrize(("name", "step"), [
    ("Backend (windows-latest, Python 3.12)", "Run tests (-rs: a skipped test is named, never silent)"),
    ("Backend (windows-latest, Python 3.12) / part 2", "Run tests (-rs: a skipped test is named, never silent)"),
    ("Backend (Windows combined coverage)", "Verify both Windows parts and all skips"),
    ("Backend (TZ=Asia/Kolkata)", "Only the skips expected on this system"),
    ("Backend (clock at 2026-11-30T23:59:58)", "Check that the clock suite actually ran"),
    ("Frontend (Node 22)", "Unit tests"),
    ("Fresh user (windows-latest)", "From clone to a working setup"),
    ("End to end (Playwright, macOS)", "Every page and the flows"),
    ("Launcher (ubuntu-latest)", "Nothing left serving"),
    ("Dependency audit", "Python (the versions users get)"),
])
def test_full_ci_rejects_a_green_job_when_its_test_step_was_skipped(name, step):
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "e" * 40
    required = module["required_jobs"]("ci.yml")
    jobs = [
        {"name": job, "head_sha": sha, "conclusion": "success",
         "steps": [{"name": action, "conclusion": "skipped" if (job, action) == (name, step) else "success"}
                   for action in steps]}
        for job, steps in required.items()
    ]
    assert module["problem"]("ci.yml", {"jobs": jobs, "total_count": len(jobs)}, sha) == (
        f"required step did not pass: {name} / {step} (skipped)"
    )



def test_full_ci_requires_the_windows_terminal_budget_only_once():
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "f" * 40
    required = module["required_jobs"]("ci.yml")
    jobs = [
        {"name": job, "head_sha": sha, "conclusion": "success",
         "steps": [{"name": action, "conclusion": "success"} for action in steps]}
        for job, steps in required.items()
    ]
    part_two = next(job for job in jobs if job["name"] == "Backend (windows-latest, Python 3.12) / part 2")
    budget = {"name": "Terminal response budgets (50 tabs and 300 chats, serial)", "conclusion": "skipped"}
    part_two["steps"].append(budget)
    assert not module["problem"]("ci.yml", {"jobs": jobs, "total_count": len(jobs)}, sha)
    budget["conclusion"] = "success"
    assert module["problem"]("ci.yml", {"jobs": jobs, "total_count": len(jobs)}, sha) == (
        "Windows terminal response budgets ran in both parts"
    )


def _weekly(module, sha, *, series=None, weekly_conclusion="success"):
    jobs = [
        {"name": name, "head_sha": sha, "conclusion": weekly_conclusion, "status": "completed",
         "steps": [{"name": step, "conclusion": weekly_conclusion} for step in steps]}
        for name, steps in module["required_jobs"]("weekly.yml").items()
    ]
    return jobs + (series or [])


def test_weekly_release_run_passes_with_the_store_series_skipped():
    """A normal Weekly run (the Monday cron or a plain dispatch): GitHub lists
    the called «Store series» once, skipped, no steps. Not required."""
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "a" * 40
    skipped = {"name": "Store series", "head_sha": sha, "conclusion": "skipped", "status": "completed", "steps": []}
    jobs = _weekly(module, sha, series=[skipped])
    assert module["problem"]("weekly.yml", {"jobs": jobs, "total_count": len(jobs)}, sha) == ""


def test_a_weekly_run_of_the_series_alone_is_no_release_evidence():
    """Dispatched with probe_id «series»: the weekly jobs skip and the called
    ones run — the gate refuses it."""
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "a" * 40
    called = [{"name": f"Store series / Series, {kind} ({os})", "head_sha": sha, "conclusion": "success",
               "status": "completed", "steps": [{"name": "The series", "conclusion": "success"}]}
              for kind, os in (("full", "ubuntu-latest"), ("short", "macos-latest"), ("short", "windows-latest"))]
    jobs = _weekly(module, sha, series=called, weekly_conclusion="skipped")
    assert "required step did not pass" in module["problem"]("weekly.yml", {"jobs": jobs, "total_count": len(jobs)}, sha)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "success"])
def test_the_store_series_is_excused_only_when_skipped(conclusion):
    """Run in a release run (any conclusion but skipped), the caller is an
    extra job: the count fails, as for any unexpected job."""
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "a" * 40
    ran = {"name": "Store series", "head_sha": sha, "conclusion": conclusion, "status": "completed",
           "steps": [{"name": "The series", "conclusion": conclusion}]}
    jobs = _weekly(module, sha, series=[ran])
    assert module["problem"]("weekly.yml", {"jobs": jobs, "total_count": len(jobs)}, sha)


def test_another_skipped_weekly_job_still_fails_the_gate():
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "a" * 40
    jobs = _weekly(module, sha)
    jobs[0] = {**jobs[0], "conclusion": "skipped", "steps": [{"name": s["name"], "conclusion": "skipped"} for s in jobs[0]["steps"]]}
    assert module["problem"]("weekly.yml", {"jobs": jobs, "total_count": len(jobs)}, sha)


def test_flaky_tests_are_read_from_playwrights_summary_notice():
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    flaky = module["flaky_tests"]
    summary = lambda text: [{"title": "🎭 Playwright Run Summary", "message": text}]  # noqa: E731
    # Recorded from two jobs of 6–7 December 2026.
    assert flaky(summary("  1 flaky\n    e2e/tab-split.spec.ts:56:5 › a tab starts a new shell immediately to its right without splitting the window \n"
                         "  9 skipped\n  150 passed (9.0m)")) == [
        "e2e/tab-split.spec.ts:56:5 › a tab starts a new shell immediately to its right without splitting the window"]
    assert flaky(summary("  1 flaky\n    [chromium] › tests/e2e/easy.spec.ts:3:1 › the operator can mark and filter an easy task from the board \n"
                         "  150 passed (3.9m)")) == [
        "[chromium] › tests/e2e/easy.spec.ts:3:1 › the operator can mark and filter an easy task from the board"]
    assert flaky(summary("  4 skipped\n  156 passed (9.5m)")) == []
    # Failed tests are listed the same way and are not flaky; two flaky ones are both named.
    assert flaky(summary("  1 failed\n    a.spec.ts:1:1 › never passes \n  2 flaky\n    b.spec.ts:2:2 › first \n    c.spec.ts:3:3 › second \n"
                         "  1 interrupted\n    d.spec.ts:4:4 › cut \n  7 passed (1.0m)")) == ["b.spec.ts:2:2 › first", "c.spec.ts:3:3 › second"]
    # Other notices, and answers that are not a list of annotations, name nothing.
    assert flaky([{"title": "", "message": "  1 flaky\n    x.spec.ts:1:1 › not Playwright's summary"}]) == []
    for other in (None, 1, {}, "text", [None, 3]):
        assert flaky(other) == []
    assert module["job_ids"]({"jobs": [{"id": 5, "name": "A"}, {"name": "no id"}, {"id": "7"}]}) == [("5", "A")]


COVERAGE_MAP = "Coverage map (ubuntu-latest, Python 3.12)"


def _skipped(name, sha):
    """How GitHub lists a job whose «if» was false: skipped, no steps."""
    return {"name": name, "head_sha": sha, "conclusion": "skipped", "status": "completed", "steps": []}


def _ran(name, sha, conclusion):
    return {"name": name, "head_sha": sha, "conclusion": conclusion, "status": "completed",
            "steps": [{"name": "A step", "conclusion": conclusion}]}


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled"])
def test_a_monday_weekly_run_passes_whatever_the_coverage_map_did(conclusion):
    """Monday's cron runs the coverage map inside the run titled «Weekly»: data
    for the test hub, never evidence; Batch and the series are skipped."""
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "b" * 40
    jobs = _weekly(module, sha, series=[_skipped("Store series", sha), _skipped("Batch", sha),
                                        _ran(COVERAGE_MAP, sha, conclusion)])
    assert module["problem"]("weekly.yml", {"jobs": jobs, "total_count": len(jobs)}, sha) == ""


def test_a_release_weekly_run_passes_with_optional_jobs_skipped():
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "b" * 40
    jobs = _weekly(module, sha, series=[_skipped(name, sha) for name in ("Store series", "Batch", "Quick", COVERAGE_MAP)])
    assert module["problem"]("weekly.yml", {"jobs": jobs, "total_count": len(jobs)}, sha) == ""


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "success"])
@pytest.mark.parametrize("name", ["Batch", "Quick"])
def test_optional_called_jobs_are_excused_only_when_skipped(conclusion, name):
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "b" * 40
    jobs = _weekly(module, sha, series=[_skipped("Store series", sha), _ran(name, sha, conclusion)])
    assert module["problem"]("weekly.yml", {"jobs": jobs, "total_count": len(jobs)}, sha)


def test_the_coverage_map_excuses_nothing_but_itself():
    """A required weekly job that failed still fails the gate beside a map."""
    module = run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "ci" / "release_jobs.py"))
    sha = "b" * 40
    jobs = _weekly(module, sha, series=[_ran(COVERAGE_MAP, sha, "success")])
    jobs[0] = {**jobs[0], "conclusion": "failure"}
    assert module["problem"]("weekly.yml", {"jobs": jobs, "total_count": len(jobs)}, sha).startswith("job did not pass")


def test_the_excused_names_are_weekly_job_names():
    """A renamed job would stop being excused: the names are read from weekly.yml."""
    import yaml

    root = Path(__file__).resolve().parents[2]
    module = run_path(str(root / "scripts" / "ci" / "release_jobs.py"))
    weekly = yaml.load((root / ".github/workflows/weekly.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    names = {job.get("name") for job in weekly["jobs"].values()}
    excused = {*module["OPTIONAL_CALLED"]["weekly.yml"], *module["OPTIONAL_ANY"]["weekly.yml"]}
    assert excused == {"Store series", "Batch", "Quick", COVERAGE_MAP} and excused <= names
    callers = {weekly["jobs"][job_id]["name"] for job_id in ("series", "batch", "quick")}
    assert set(module["OPTIONAL_CALLED"]["weekly.yml"]) == callers
