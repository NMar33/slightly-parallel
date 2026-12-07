"""Keep native command failures visible in GitHub Actions."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml


ACTION_EXPRESSION = re.compile(r"\$\{\{[^}\n]*\}\}")
BENCHMARK_EXCEPTION = "${{ !inputs.expect_failure }}"
BACKEND_JUNIT_INPUTS = {
    "name": "backend-junit-${{ matrix.os }}-py${{ matrix.python }}-attempt-${{ github.run_attempt }}",
    "path": "backend/pytest.xml",
    "retention-days": 90,
    "if-no-files-found": "ignore",
}
MASKED_FAILURE = re.compile(r"\|\||(?:^|[;{])\s*exit\s+0\b", re.I)
BASH_OVERRIDE = re.compile(
    r"(?:^|[;{(&|]|\b(?:if|elif|then|else|do|while|until)\s+)\s*!\s"
    r"|(?:^|[;{])\s*set\s+\+(?:[a-z]*e[a-z]*\b|o\s+(?:errexit|pipefail)\b)"
)
PWSH_PREFERENCE = r"(?:ErrorActionPreference|PSNativeCommandUseErrorActionPreference)"
PWSH_OVERRIDE = re.compile(
    rf"\$\{{?(?:(?:global|local|script|private|variable):)*{PWSH_PREFERENCE}\}}?\s*(?:[-+*/%]?=|\+\+|--)"
    rf"|(?:^|[;{{])\s*(?:(?:Set|New|Clear|Remove)-(?:Variable|Item)|sv|nv|clv|rv)\s+[^;\n]*\b{PWSH_PREFERENCE}\b"
    r"|\$PSDefaultParameterValues\s*\[\s*['\"][^'\"]*:ErrorAction['\"]\s*\]\s*="
    r"|\s-(?:ErrorAction|ea)(?:\s+|:)\s*['\"]?(?:SilentlyContinue|Ignore|Continue)\b",
    re.I,
)
#: Where a job's local reusable workflow must sit to count as reviewed.
WORKFLOWS_DIR = "./.github/workflows/"
PWSH_GUARDS = {"$erroractionpreference = 'stop'", "$psnativecommanduseerroractionpreference = $true"}


def unsafe_steps(workflow: dict, *, workflow_name: str = "", reviewed: frozenset[str] = frozenset()) -> list[str]:
    """``reviewed``: the workflow files this run checks itself; a job may call
    one of those (``uses: ./.github/workflows/<name>``), since its own steps
    are checked here too. Any other local reusable workflow fails closed."""
    problems = []
    workflow_run = workflow.get("defaults", {}).get("run", {})
    for name, job in workflow.get("jobs", {}).items():
        continue_on_error = job.get("continue-on-error", False)
        benchmark = workflow_name == "terminal-bench.yml" and name == "bench"
        if continue_on_error is not False and not (benchmark and continue_on_error == BENCHMARK_EXCEPTION):
            problems.append(f"{name}: continue-on-error can hide a required job failure")
        uses = job.get("uses", "")
        if uses.startswith("./") and not (uses.startswith(WORKFLOWS_DIR) and uses[len(WORKFLOWS_DIR):] in reviewed):
            problems.append(f"{name}: review local reusable workflows before using them")
        # Job run defaults replace the workflow run defaults as a group.
        job_run = job.get("defaults", {}).get("run", workflow_run)
        junit_upload_seen = False
        for index, step in enumerate(job.get("steps", []), 1):
            label = f"{name} / {step.get('name', index)}"
            continue_on_error = step.get("continue-on-error", False)
            optional_junit_upload = (
                workflow_name == "ci.yml"
                and name in {"backend", "backend-macos"}
                and step.get("name") == "Upload backend JUnit report"
                and step.get("uses") == "actions/upload-artifact@v7"
                and step.get("with") == BACKEND_JUNIT_INPUTS
                and not junit_upload_seen
                and "run" not in step
                and continue_on_error is True
            )
            if optional_junit_upload:
                junit_upload_seen = True
            elif continue_on_error is not False:
                problems.append(f"{label}: continue-on-error can hide a required step failure")
            if step.get("uses", "").startswith("./"):
                problems.append(f"{label}: review local actions before using them")
            if "run" not in step:
                continue
            shell = step.get("shell") or job_run.get("shell")
            if shell == "python":
                continue
            lines = [
                line.strip() for line in step["run"].splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            if shell == "pwsh":
                if {line.lower() for line in lines[:2]} != PWSH_GUARDS:
                    problems.append(f"{label}: start pwsh with both native failure guards")
                    continue
                overrides = PWSH_OVERRIDE
                lines = lines[2:]
            elif shell == "bash":
                overrides = BASH_OVERRIDE
            else:
                problems.append(f"{label}: use bash, python or guarded pwsh")
                continue
            commands = (ACTION_EXPRESSION.sub("", line) for line in lines)
            if any(overrides.search(line) or MASKED_FAILURE.search(line) for line in commands):
                problems.append(f"{label}: shell code overrides fail-fast or masks command failures")
    return problems


def check(directory: Path) -> list[str]:
    issues = []
    for path in sorted(directory.iterdir()):
        if path.suffix not in {".yml", ".yaml"}:
            continue
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, job in workflow.get("jobs", {}).items():
            timeout = job.get("timeout-minutes")
            if "uses" not in job and (type(timeout) is not int or timeout <= 0):
                issues.append(f"{path.name}: {name}: set a positive timeout-minutes")
        reviewed = frozenset(p.name for p in directory.iterdir() if p.suffix in {".yml", ".yaml"})
        issues.extend(f"{path.name}: {problem}"
                      for problem in unsafe_steps(workflow, workflow_name=path.name, reviewed=reviewed))
    return issues


if __name__ == "__main__":
    issues = check(Path(sys.argv[1]))
    if issues:
        sys.exit("\n".join(issues))
    print("Workflow jobs have time limits and steps preserve native command failures.")
