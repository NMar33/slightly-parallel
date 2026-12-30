"""Verify that a successful GitHub run actually exercised the release matrix."""

from __future__ import annotations

import json
import sys

SYSTEMS = ("ubuntu-latest", "macos-latest", "windows-latest")
TOOLS = ("claude-code", "codex", "opencode")
CORE_TOOLCHAIN = "Prepare core Python, pytest and Git identity (60-second install limit)"
OFFLINE_TOOLCHAIN = "Check core Python, pytest and Git identity"
AGENTS_CORE = "An agent from clone to its work on the pages (core, pinned)"
AGENTS_PREFLIGHT = "Check provider access, authentication and model errors"
PREFLIGHT_JOBS = {f"L0 {label} key": (AGENTS_PREFLIGHT,) for label in ("anthropic", "openai/codex", "openai/opencode")}
OFFLINE_CORE = "Run full Codex core through the guarded MCP on a local stub"
INTERACTIVE_STUB = "Capture a real PTY turn, task, decision, rule and done on a local stub"
OPENCODE_SDK = "Prepare pinned OpenCode SDK (60-second npm limit)"
HEADLESS_OPENCODE = "Save the headless OpenCode reply before the process exits"
MACHINE_COST = "Report CLI version and model cost"
CODEX_LIMITS = ("Codex limits RPC rejects a signed-out account",
                "The real server reports the signed-out Codex limits response")


def required_jobs(workflow: str) -> dict[str, tuple[str, ...]]:
    if workflow == "terminal-bench.yml":
        return {
            "Bench (windows)": ("Benchmark output paths on one runner", "Raw output trials"),
            "output-report": ("Require measured trials for the selected output paths",),
        }
    if workflow == "agents.yml":
        return {
            "L0 CLI versions": ("Record the CLI package versions",),
            **PREFLIGHT_JOBS,
            **{f"{tool} ({os})": (CORE_TOOLCHAIN, AGENTS_CORE) for tool in TOOLS for os in SYSTEMS},
        }
    if workflow == "machine.yml":
        return {
            **PREFLIGHT_JOBS,
            **{f"Machine full ({os})": ("The kit, Windows" if os.startswith("windows") else "The kit, Linux and macOS", MACHINE_COST)
               for os in SYSTEMS},
        }
    if workflow == "pipeline-self-test.yml":
        return {"Verify pipeline failure propagation": ("Require every native probe to fail and prove why",)}
    if workflow == "user-profiles.yml":
        return {
            "Dashboard without Node (ubuntu-latest)": (
                "Run the shipped dashboard and native agent CLIs in a container with no Node",
            ),
            **{f"Dashboard without Node ({os})": ("Run the shipped dashboard with Node removed from PATH",)
               for os in SYSTEMS[1:]},
            "Windows redirected Cyrillic home (PowerShell)": (
                "Redirect the user and temporary folders to Cyrillic paths", "Record Windows profile coverage",
            ),
        }
    if workflow == "terminal.yml":
        return {
            "Terminal window (ubuntu-latest)": (
                "End to end, Linux: an X11 window under Xvfb (no GPU there)",
                "End to end, Linux: no display at all (Chromium's headless Ozone, as on a laptop with SP_E2E_HEADLESS=1)",
            ),
            "Terminal window plain (ubuntu-latest)": (
                "End to end, Linux, plain terminals (no tmux, what Windows has): restore skips, named",
            ),
            "Terminal window (macos-latest)": ("End to end, macOS",),
            "Terminal window checks (ubuntu-latest)": ("Frontend build (typecheck-gated)", "The window's unit tests"),
            "Terminal window (windows-latest)": (
                "Windows: the ConPTY and the terminal's routes (pywinpty, from requirements.lock)",
                "End to end, Windows",
            ),
        }
    if workflow == "weekly.yml":
        return {f"{name} ({os})": steps for os in SYSTEMS for name, steps in {
            "Heavy tests": ("The heavy tests (-rs: a skipped test is named)",),
            "Property tests, deep": ("3 000 examples each (SP_HYPOTHESIS=deep); a failure prints the example to replay",),
            "Newest Codex": CODEX_LIMITS,
            "Real Claude Code latest against a stub model": (
                "One turn: the hooks record it, the MCP server writes a decision (scripts/ci/stub_model.py; no tokens)",),
        }.items()}
    if workflow == "ci.yml":
        backend_steps = (
            "Run tests (-rs: a skipped test is named, never silent)",
            "Only the skips expected on this system (scripts/ci/check_skips.py: a new skip fails, named)",
        )
        frontend_steps = ("Build (typecheck-gated)", "Unit tests")
        zones = ("America/Los_Angeles", "Asia/Kolkata")
        clocks = ("2026-11-30T23:59:58", "2026-12-31T23:59:58", "2026-11-01T01:59:58")
        return {
            **{f"Backend ({os}, Python 3.12)": backend_steps for os in SYSTEMS if os != "windows-latest"},
            "Backend (windows-latest, Python 3.12)": (
                backend_steps[0], "Terminal response budgets (50 tabs and 300 chats, serial)", "Upload Windows backend part",
            ),
            "Backend (windows-latest, Python 3.12) / part 2": (backend_steps[0], "Upload Windows backend part"),
            "Backend (Windows combined coverage)": ("Verify both Windows parts and all skips", "Upload combined Windows JUnit report"),
            **{f"Backend (ubuntu-latest, Python {version})": backend_steps for version in ("3.11", "3.13", "3.14")},
            **{f"Backend (TZ={zone})": (f"Run tests in {zone} (-rs: a skipped test is named)",
                                       "Only the skips expected on this system") for zone in zones},
            **{f"Backend (clock at {clock})": (f"The date-heavy tests at {clock}, Los Angeles time",
                                              "Check that the clock suite actually ran") for clock in clocks},
            "Python checks (ruff, pyright)": (
                "Lint (ruff — pyflakes and bugbear's bug classes; settings in pyproject.toml)",
                "Types (pyright, basic; settings in pyproject.toml)",
            ),
            "Dependency audit": ("Python (the versions users get)", "npm (what ships; high and critical fail, moderate is listed)"),
            "Frontend (Node 20)": frontend_steps,
            "Frontend (Node 22)": (*frontend_steps, "Unit tests with the clock behind UTC (a day's edge, a date read as UTC)"),
            "End to end (Playwright)": ("Happy path against the demo data",),
            "End to end (Playwright, macOS)": ("Every page and the flows",),
            **{f"Fresh user ({os})": ("From clone to a working setup",) for os in SYSTEMS},
            **{f"Launcher ({os})": ("Healthy", "Nothing left serving",
                                    "Start at login and the shortcut, for real (the runner's own login entry, its shortcut, then off)")
               for os in SYSTEMS},
            **{f"Real Claude Code 2.1.312 and Codex 0.167.0 against stub models ({os})": (
                "One turn: the hooks record it, the MCP server writes a decision (scripts/ci/stub_model.py; no tokens)",
                "codex exec against a stub of the Responses API: recorded as a helper of the chat in its environment, "
                "with its effort (scripts/ci/stub_responses.py; no tokens, no key)",
            ) for os in SYSTEMS},
            **{f"Real Codex ({os})": CODEX_LIMITS for os in SYSTEMS},
            **{f"Interactive agent ({tool}, {os})": (INTERACTIVE_STUB,) for tool in TOOLS for os in SYSTEMS},
            **{f"Interactive agent (opencode, {os})": (OPENCODE_SDK, INTERACTIVE_STUB, HEADLESS_OPENCODE) for os in SYSTEMS},
            **{f"Interactive agent (codex, {os})": (INTERACTIVE_STUB, OFFLINE_TOOLCHAIN, OFFLINE_CORE) for os in SYSTEMS},
            **{f"Interactive agent (claude-code, {os}, trust dialog)": (INTERACTIVE_STUB,) for os in SYSTEMS},
        }
    raise ValueError(f"unknown workflow: {workflow}")


#: Called jobs that run only when an input asks for them (weekly.yml
#: «Store series»: the nightly cron, probe_id "series", or the probe;
#: «Batch»: batch_tests, or the probe; «Quick»: quick_label, or the probe).
#: On a release run nothing asks, so
#: GitHub lists the caller once, skipped, with no steps: that and only that
#: is not required. Run (any other conclusion) it is an extra job and fails
#: the count like any other.
OPTIONAL_CALLED = {"weekly.yml": ("Store series", "Batch", "Quick")}
#: Jobs that are no evidence either way, excused whatever their conclusion:
#: weekly.yml «Coverage map» is data for the test hub (Monday's cron runs it
#: inside the run titled «Weekly»); a red map is read, never a gate.
OPTIONAL_ANY = {"weekly.yml": ("Coverage map (ubuntu-latest, Python 3.12)",)}


def _asked_for_nothing(job: dict) -> bool:
    return (job.get("conclusion") == "skipped" and job.get("status", "completed") == "completed"
            and all(step.get("conclusion") == "skipped" for step in job.get("steps", [])))


def problem(workflow: str, payload: dict, sha: str) -> str:
    jobs = payload["jobs"]
    if len(jobs) != payload["total_count"]:
        return "GitHub did not return the complete job list"
    optional, excused = OPTIONAL_CALLED.get(workflow, ()), OPTIONAL_ANY.get(workflow, ())
    jobs = [job for job in jobs
            if job["name"] not in excused and not (job["name"] in optional and _asked_for_nothing(job))]
    by_name = {job["name"]: job for job in jobs}
    if len(by_name) != len(jobs):
        return "duplicate job names"
    required = required_jobs(workflow)
    for name, steps in required.items():
        job = by_name.get(name)
        if job is None:
            return f"required job missing: {name}"
        for step in steps:
            matches = [row.get("conclusion") for row in job.get("steps", []) if row["name"] == step]
            if len(matches) > 1:
                return f"duplicate required step: {name} / {step}"
            if matches != ["success"]:
                conclusion = matches[0] if matches else "missing"
                return f"required step did not pass: {name} / {step} ({conclusion})"
    if workflow == "ci.yml":
        other_part = by_name["Backend (windows-latest, Python 3.12) / part 2"]
        if any(step["name"] == "Terminal response budgets (50 tabs and 300 chats, serial)"
               and step.get("conclusion") != "skipped" for step in other_part.get("steps", [])):
            return "Windows terminal response budgets ran in both parts"
    if workflow == "terminal.yml":
        linux_steps = {step: owner for owner, steps in required.items() if "ubuntu-latest" in owner for step in steps}
        for job in jobs:
            for row in job.get("steps", []):
                owner = linux_steps.get(row["name"])
                if owner and owner != job["name"] and row.get("conclusion") != "skipped":
                    return f"Linux terminal step ran in an extra job: {row['name']} / {job['name']}"
    if len(jobs) != len(required):
        return f"{workflow}: expected {len(required)} jobs, got {len(jobs)}"
    for name, job in by_name.items():
        if job.get("head_sha") != sha:
            return f"job ran on a different SHA: {name}"
        if job.get("conclusion") != "success":
            return f"job did not pass: {name} ({job.get('conclusion')})"
    return ""


PLAYWRIGHT_SUMMARY = "Playwright Run Summary"


def flaky_tests(annotations: object) -> list[str]:
    """The tests Playwright's summary names as flaky: failed, then passed on its own retry.

    `annotations` is a job's annotations (GET check-runs/ID/annotations). Playwright's
    GitHub reporter leaves one notice, «🎭 Playwright Run Summary», whose text is the
    run's tally: under «N flaky» one indented line per test, then the other counts.
    """
    found: list[str] = []
    for note in annotations if isinstance(annotations, list) else []:
        if not isinstance(note, dict) or PLAYWRIGHT_SUMMARY not in str(note.get("title") or ""):
            continue
        listing = False
        for line in str(note.get("message") or "").splitlines():
            head = line.strip().split()
            if len(head) == 2 and head[0].isdigit():        # «  3 flaky», «  150 passed (9.0m)» is longer
                listing = head[1] == "flaky"
            elif len(head) >= 2 and head[0].isdigit() and not line.startswith("    "):
                listing = False                              # another count of the tally
            elif listing and line.strip():
                found.append(line.strip())
    return found


def job_ids(payload: object) -> list[tuple[str, str]]:
    """(job id, job name) of a run's jobs payload, for the jobs that have an id."""
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    return [(str(job["id"]), str(job.get("name") or "")) for job in jobs or []
            if isinstance(job, dict) and isinstance(job.get("id"), int)]


if __name__ == "__main__":
    if sys.argv[1:2] == ["--job-ids"]:
        try:
            for job, name in job_ids(json.load(sys.stdin)):
                print(f"{job}\t{name}")
        except ValueError as exc:
            sys.exit(f"cannot read the run's jobs: {exc}")
        sys.exit(0)
    if sys.argv[1:2] == ["--flaky"]:
        # One job's annotations on stdin; prints «JOB: TEST» per flaky test.
        try:
            tests = flaky_tests(json.load(sys.stdin))
        except ValueError as exc:
            sys.exit(f"cannot read the annotations of {sys.argv[2]}: {exc}")
        for test in tests:
            print(f"{sys.argv[2]}: {test}")
        sys.exit(0)
    try:
        issue = problem(sys.argv[1], json.load(sys.stdin), sys.argv[2])
    except (ValueError, KeyError, TypeError) as exc:
        issue = f"cannot verify job evidence: {exc}"
    if issue:
        sys.exit(issue)
