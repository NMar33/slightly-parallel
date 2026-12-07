"""The Windows workflow shell guard rejects a masked native failure."""

from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
PWSH_GUARD = "$ErrorActionPreference = 'Stop'\n$PSNativeCommandUseErrorActionPreference = $true\n"


@pytest.fixture
def issues(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts" / "ci"))
    from check_windows_shells import unsafe_steps

    return unsafe_steps


def test_every_windows_workflow_guards_native_failures(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts" / "ci"))
    from check_windows_shells import check

    assert check(ROOT / ".github" / "workflows") == []


def test_workflow_check_requires_a_positive_job_timeout(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "scripts" / "ci"))
    from check_windows_shells import check

    (tmp_path / "ci.yml").write_text(
        "jobs:\n  missing: {}\n  zero: {timeout-minutes: 0}\n"
        "  bounded: {timeout-minutes: 15}\n  reusable: {uses: owner/repo/.github/workflows/ci.yml@v1}\n",
        encoding="utf-8",
    )
    assert check(tmp_path) == [
        "ci.yml: missing: set a positive timeout-minutes",
        "ci.yml: zero: set a positive timeout-minutes",
    ]


@pytest.mark.parametrize(("shell", "script", "unsafe"), [
    ("", "python -m pytest\npython validate.py", True),
    ("pwsh", "$ErrorActionPreference = 'Stop'\npython -m pytest\npython validate.py", True),
    ("pwsh", "python -m pytest\n$ErrorActionPreference = 'Stop'\n$PSNativeCommandUseErrorActionPreference = $true", True),
    ("pwsh -File {0}", "$ErrorActionPreference = 'Stop'\n$PSNativeCommandUseErrorActionPreference = $true", True),
    ("pwsh", "$ErrorActionPreference = 'Stop'\n$PSNativeCommandUseErrorActionPreference = $true\npython -m pytest", False),
    ("bash", "python -m pytest\npython validate.py", False),
])
def test_windows_matrix_rejects_unsafe_shells(monkeypatch, shell, script, unsafe):
    monkeypatch.syspath_prepend(str(ROOT / "scripts" / "ci"))
    from check_windows_shells import unsafe_steps

    workflow = {"jobs": {"test": {
        "runs-on": "${{ matrix.host }}",
        "strategy": {"matrix": {"host": ["ubuntu-latest"], "include": [{"host": "windows-latest"}]}},
        "defaults": {"run": {"shell": shell}},
        "steps": [{"name": "test suite", "run": script}],
    }}}
    assert bool(unsafe_steps(workflow)) is unsafe


@pytest.mark.parametrize("source", ["workflow", "job", "step"])
@pytest.mark.parametrize("runner", ["ubuntu-latest", "macos-latest"])
def test_pwsh_is_guarded_on_every_runner(issues, source, runner):
    step = {"run": "python -m pytest\npython validate.py"}
    job = {"runs-on": runner, "steps": [step]}
    workflow = {"jobs": {"test": job}}
    if source == "step":
        step["shell"] = "pwsh"
    else:
        (workflow if source == "workflow" else job)["defaults"] = {"run": {"shell": "pwsh"}}
    assert issues(workflow)
    step["run"] = PWSH_GUARD + step["run"]
    assert issues(workflow) == []


@pytest.mark.parametrize("script", [
    "$script:ErrorActionPreference = 'Continue'",
    "$global:PSNativeCommandUseErrorActionPreference=$false",
    "Set-Variable -Name ErrorActionPreference -Value SilentlyContinue",
    "Remove-Variable PSNativeCommandUseErrorActionPreference",
    "Set-Item variable:ErrorActionPreference Continue",
    "$PSDefaultParameterValues['*:ErrorAction'] = 'SilentlyContinue'",
    "Write-Error 'bad' -ErrorAction SilentlyContinue",
    "python -m pytest || exit 0",
    "python -m pytest || Write-Host 'tests failed'",
    "exit 0\npython -m pytest",
])
def test_pwsh_cannot_undo_the_guard(issues, script):
    assert issues({"jobs": {"test": {
        "runs-on": "windows-latest", "steps": [{"shell": "pwsh", "run": PWSH_GUARD + script}],
    }}})


@pytest.mark.parametrize(("script", "unsafe"), [
    ("set +e\npython -m pytest\npython validate.py", True),
    ("set +o pipefail; python -m pytest | tee pytest.log", True),
    ("python -m pytest || true\npython validate.py", True),
    ("python -m pytest || echo failed", True),
    ("python -m pytest || :\npython validate.py", True),
    ("python -m pytest || :; python validate.py", True),
    ("! command -v node\npython validate.py", True),
    ("exit 0\npython -m pytest", True),
    ("if ! python -m pytest; then echo failed; fi", True),
    ("if command -v node; then :; elif ! python -m pytest; then echo failed; fi", True),
    ("python prepare.py && ! python -m pytest", True),
    ("if command -v node; then echo 'unexpected node'; exit 1; fi", False),
    ("python -m pytest && python validate.py", False),
    ("set +x\npython -m pytest", False),
    ("set -euo pipefail\npython -m pytest", False),
    ("tool ${{ runner.os == 'Linux' && '--abc' || '' }}", False),
])
def test_bash_cannot_mask_standalone_failures(issues, script, unsafe):
    assert bool(issues({"jobs": {"test": {
        "runs-on": "ubuntu-latest", "steps": [{"shell": "bash", "run": script}],
    }}})) is unsafe


@pytest.mark.parametrize(("value", "unsafe"), [(True, True), (False, False), ("${{ matrix.optional }}", True)])
@pytest.mark.parametrize("scope", ["job", "step"])
def test_continue_on_error_is_rejected_for_required_work(issues, value, unsafe, scope):
    step = {"run": "python -m pytest", "shell": "bash"}
    job = {"runs-on": "ubuntu-latest", "steps": [step]}
    (step if scope == "step" else job)["continue-on-error"] = value
    assert bool(issues({"jobs": {"test": job}})) is unsafe


def test_only_the_named_benchmark_job_can_continue_on_error(issues):
    step = {"run": "npm run bench", "shell": "bash"}
    job = {"runs-on": "windows-latest", "steps": [step], "continue-on-error": "${{ !inputs.expect_failure }}"}
    assert issues({"jobs": {"bench": job}}, workflow_name="terminal-bench.yml") == []
    assert issues({"jobs": {"other": job}}, workflow_name="terminal-bench.yml")
    assert issues({"jobs": {"bench": job}}, workflow_name="ci.yml")
    step["continue-on-error"] = True
    assert issues({"jobs": {"bench": job}}, workflow_name="terminal-bench.yml")
    del step["continue-on-error"]
    job["continue-on-error"] = True  # The native failure probe must still fail this job.
    assert issues({"jobs": {"bench": job}}, workflow_name="terminal-bench.yml")


def test_only_the_named_backend_junit_upload_can_continue_on_error(issues):
    upload = {
        "name": "Upload backend JUnit report",
        "uses": "actions/upload-artifact@v7",
        "continue-on-error": True,
        "with": {
            "name": "backend-junit-${{ matrix.os }}-py${{ matrix.python }}-attempt-${{ github.run_attempt }}",
            "path": "backend/pytest.xml",
            "retention-days": 90,
            "if-no-files-found": "ignore",
        },
    }
    backend = {"steps": [upload]}
    assert issues({"jobs": {"backend": backend}}, workflow_name="ci.yml") == []
    assert issues({"jobs": {"backend": backend}}, workflow_name="weekly.yml")
    assert issues({"jobs": {"other": backend}}, workflow_name="ci.yml")

    for other_step in (
        dict(upload),
        dict(upload, name="Upload required evidence"),
        dict(upload, uses="actions/checkout@v7"),
        dict(upload, run="python -m pytest", shell="bash"),
        dict(upload, **{"continue-on-error": "${{ matrix.optional }}"}),
    ):
        assert len(issues({"jobs": {"backend": {"steps": [upload, other_step]}}}, workflow_name="ci.yml")) == 1

    for changed_input in (
        {"name": "required-evidence"},
        {"path": "backend/required.xml"},
        {"retention-days": 30},
        {"if-no-files-found": "error"},
        {"overwrite": True},
    ):
        changed_upload = dict(upload, **{"with": {**upload["with"], **changed_input}})
        assert issues({"jobs": {"backend": {"steps": [changed_upload]}}}, workflow_name="ci.yml")

    backend["continue-on-error"] = True
    assert len(issues({"jobs": {"backend": backend}}, workflow_name="ci.yml")) == 1


@pytest.mark.parametrize("runner", [
    ["self-hosted", "win32"],
    {"group": "ci", "labels": ["win32"]},
])
def test_win32_runner_labels_require_an_explicit_guarded_shell(issues, runner):
    assert issues({"jobs": {"test": {"runs-on": runner, "steps": [{"run": "python -m pytest"}]}}})


@pytest.mark.parametrize("shell", ["${{ matrix.shell }}", "powershell", "pwsh -File {0}"])
def test_unreviewed_powershell_templates_are_rejected_even_on_linux(issues, shell):
    assert issues({"jobs": {"test": {
        "runs-on": "ubuntu-latest", "steps": [{"shell": shell, "run": PWSH_GUARD + "python -m pytest"}],
    }}})


def test_unreviewed_local_composite_and_reusable_actions_fail_closed(issues):
    workflow = {"jobs": {
        "test": {"runs-on": "ubuntu-latest", "steps": [
            {"uses": "actions/checkout@v7"},
            {"uses": "./.github/actions/test-tool"},
        ]},
        "reuse": {"uses": "./.github/workflows/reuse.yml"},
    }}
    assert len(issues(workflow)) == 2


def test_a_reusable_workflow_the_same_check_reviews_may_be_called(issues):
    """weekly.yml calls series.yml: check() reads both files, so series.yml's
    own steps are held to the same rules; a file outside the checked folder
    is not."""
    workflow = {"jobs": {"series": {"uses": "./.github/workflows/series.yml"}}}
    assert issues(workflow, reviewed=frozenset({"series.yml"})) == []
    assert issues(workflow, reviewed=frozenset({"other.yml"}))
    outside = {"jobs": {"x": {"uses": "./elsewhere/series.yml"}}}
    assert issues(outside, reviewed=frozenset({"series.yml"}))


@pytest.mark.parametrize("runner", ["ubuntu-latest", "macos-latest", "windows-latest"])
def test_job_run_defaults_replace_the_workflow_shell(issues, runner):
    job = {"runs-on": runner, "defaults": {"run": {"working-directory": "backend"}},
           "steps": [{"run": "python -m pytest | tee test.log"}]}
    workflow = {"defaults": {"run": {"shell": "bash"}}, "jobs": {"test": job}}
    assert issues(workflow)
    job["defaults"]["run"]["shell"] = "bash"
    assert issues(workflow) == []


@pytest.mark.parametrize("runner", ["ubuntu-latest", "macos-latest", "windows-latest"])
def test_runner_implicit_shell_is_not_a_fail_fast_contract(issues, runner):
    assert issues({"jobs": {"test": {"runs-on": runner, "steps": [{"run": "python -m pytest | tee test.log"}]}}})
