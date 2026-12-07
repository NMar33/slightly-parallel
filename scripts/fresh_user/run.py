#!/usr/bin/env python3
"""The fresh-user test: Slightly Parallel from `git clone` to an agent at work.

    python3 scripts/fresh_user/run.py                       # everything, Claude Code on sonnet
    python3 scripts/fresh_user/run.py --no-agent            # the stages that cost nothing
    python3 scripts/fresh_user/run.py --scenario core       # seven messages instead of eighteen
    python3 scripts/fresh_user/run.py --agent-runs 3        # the chat three times: how steady is it
    python3 scripts/fresh_user/run.py --tools claude-code,codex,opencode
    python3 scripts/fresh_user/run.py --keep                # leave the folder to look at

Everything happens in one temporary folder: a home that has never seen
Slightly Parallel, a clone of this repository's last commit, a data folder and
sample projects. The server runs on a free port. Nothing of yours is read
or written, except: the agent stages copy the tool's login file into the
temporary home so the agent can answer, and delete it at the end.

Run with --help for the supported scenarios.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import scenario  # noqa: E402
import stages  # noqa: E402
from helper_smoke import helper_smoke  # noqa: E402
from interactive import SmokeResult, smoke  # noqa: E402
from agents import Codex, tools  # noqa: E402
from common import REPO, Report, Space, free_port, get, http, redact_diagnostics, wait_for  # noqa: E402

FREE = ["install", "pages", "setup", "wiring", "backup", "report", "terminal", "failures", "disconnect", "restart", "background", "dev", "volume", "upgrade"]
PAID = ["agent", "parallel"]
ALL = ["install", "pages", "setup", "wiring", "agent", "parallel", "backup", "report", "terminal", "failures", "disconnect", "restart", "background", "dev", "volume", "upgrade"]
OUT = REPO / ".sp" / "fresh-user"


def canary(space: Space, report: Report, args: argparse.Namespace, names: list[str], started: float) -> int:
    """One turn through the installed CLI, Setup integration, and the task board."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        passed = os.environ.get("SP_AGENT_PREFLIGHT_RESULT") == "success"
        if not report.add("canary", "L0 provider preflight", passed):
            report.notes["canary layers"] = dict.fromkeys(("L1", "L2", "L3"), "blocked by L0")
            return finish(space, report, args, started, None)
    proc = None
    try:
        space.data.mkdir(parents=True)
        stages.make_sample(space)
        proc = stages.start(space, [sys.executable, "-m", "backend.server"], "canary-server.log", {
            "SP_DATA_ROOT": str(space.data), "SP_SANDBOX": "1", "SP_EXAMPLE": "0",
        }, cwd=REPO / "backend")
        if report.add("canary", "the local server answers", wait_for(space, "/api/health", 30, lambda: proc.poll() is None)):
            known = tools()
            http(space.url + "/api/setup/integrate", {"project_code": "calc", "project_dir": str(space.sample),
                "write_claude_hooks": False, "write_claude_statusline": False,
                **{known[name].integrate_flag: True for name in names}})
            for name in names:
                smoke(space, report, "calc", space.sample, known[name], args.model, Path.home(),
                      args.turn_seconds, one_turn=True)
            totals = get(space, "/api/usage?project=calc&range=today").get("totals", {})
            if totals.get("new", 0) or totals.get("output", 0) or totals.get("cache", 0):
                report.notes["model_cost"] = {key: totals.get(key) for key in ("cost_usd", "unpriced")}
    except Exception as error:  # noqa: BLE001 — report the failure without leaking exception text
        report.add("canary", "the canary finishes", False, type(error).__name__)
    except BaseException:
        try:
            stages.stop(proc)
        finally:
            stages.cleanup(space, args.keep)
        raise
    return finish(space, report, args, started, None, proc)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Test Slightly Parallel the way a new user meets it.")
    ap.add_argument("--stages", default=",".join(ALL), help=f"comma-separated, from: {', '.join(ALL)} (install and setup always run)")
    ap.add_argument("--no-agent", action="store_true", help=f"leave out the stages that start a real agent ({', '.join(PAID)})")
    ap.add_argument("--tools", default="claude-code", help="agent tools: claude-code, codex, opencode")
    ap.add_argument("--model", default="sonnet", help="sonnet, haiku or opus; or a model name passed to the tool as is")
    ap.add_argument("--scenario", default="full", choices=[*sorted(scenario.SCENARIOS), "smoke", "canary"],
                    help="canary: one interactive task, no install or browser; smoke: two turns and a helper; core: release checks")
    ap.add_argument("--agent-runs", type=int, default=1, help="run the agent chat this many times, each in a new project")
    ap.add_argument("--source", default=str(REPO), help="the repository folder to clone")
    ap.add_argument("--upgrade-from", default="", help="the commit an upgrade starts from (default: the newest v* tag, else 5 commits back)")
    ap.add_argument("--keep", action="store_true", help="keep the temporary folder (logins are removed either way)")
    ap.add_argument("--boot-seconds", type=int, default=1200, help="how long the first start may take")
    ap.add_argument("--turn-seconds", type=int, default=900, help="how long one agent turn may take")
    args = ap.parse_args(argv)
    if args.no_agent and args.scenario == "canary":
        ap.error("the canary requires an agent; choose a different scenario with --no-agent")

    wanted = [x.strip() for x in args.stages.split(",") if x.strip()]
    names = [x.strip() for x in args.tools.split(",") if x.strip()]
    known = tools()
    bad_names = [x for x in wanted if x not in ALL] + [n for n in names if n not in known]
    if bad_names:
        ap.error(f"unknown stage or tool: {bad_names}")
    if args.no_agent:
        wanted = [x for x in wanted if x not in PAID]
    interactive = args.scenario in ("smoke", "core")
    if interactive:
        wanted = [x for x in wanted if x != "parallel"]
    on = lambda stage: stage in wanted  # noqa: E731

    # Resolved: on macOS the temp folder is /var/…, a link to /private/var/…, and the server names folders resolved.
    # A space and a non-English letter in every path the run makes — the clone,
    # the home folder, the data folder, the projects — as on many machines.
    # Not the space with OpenCode: it escapes the space in every shell command
    # and then refuses its own project as an outside folder, with nobody to ask.
    prefix = "sp-fresh-ü-" if "opencode" in names else "sp fresh ü-"
    space = Space(Path(tempfile.mkdtemp(prefix=prefix)).resolve(), free_port())
    report = Report()
    report.notes["root"] = str(space.root)          # scripts/machine/run.py takes the built page from here
    if on("agent") or on("parallel") or args.scenario == "canary":
        report.notes["cli_versions"] = {name: known[name].version() for name in names}
        print(f"agent CLI versions: {report.notes['cli_versions']}", flush=True)
    code, second = "calc", "notes"
    shots = space.root / "screens"
    started = time.time()
    print(f"fresh-user test in {space.root} on port {space.port}", flush=True)
    if args.scenario == "canary":
        return canary(space, report, args, names, started)
    proc = None
    states: list[scenario.State | SmokeResult] = []
    try:
        print("\ninstall", flush=True)
        proc = stages.install(space, report, Path(args.source), args.boot_seconds)
        if proc is None:
            return finish(space, report, args, started, shots)
        print("\nreadme", flush=True)
        stages.readme(space, report)
        stages.screens(space, report, "1-first-start", ["/", "/setup", "/kanban", "/guide"], shots)
        if on("pages"):
            print("\npages", flush=True)
            stages.pages(space, report)

        print("\nsetup", flush=True)
        stages.setup(space, report, code, names)
        second_folder = stages.second_project(space, report, second)
        stages.screens(space, report, "2-after-setup", ["/setup", "/", f"/project/{code}", f"/project/{code}#tasks", "/time"], shots)
        if report.failed():
            return finish(space, report, args, started, shots, proc)

        if on("wiring"):
            print("\nwiring", flush=True)
            stages.wiring(space, report, code)
        if on("agent") and not report.failed():
            if args.scenario == "full":
                stages.yesterday(space, report, code)
            for n in names:
                for i in range(args.agent_runs):
                    this, folder = code, space.sample
                    if i > 0:
                        # A run after the first gets its own project, set up the same way.
                        this = f"{code}{i + 1}"
                        folder = space.root / this
                        shutil.copytree(space.sample, folder, ignore=shutil.ignore_patterns(".git", "*.txt", "test_*", "AGENTS.md", "CLAUDE.md", ".claude", ".mcp.json", "__pycache__", ".pytest_cache"))
                        (folder / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                        stages.sh(["git", "init", "-q"], folder, space.env())
                        stages.sh(["git", "config", "user.name", "Fresh User"], folder, space.env())
                        stages.sh(["git", "config", "user.email", "fresh@example.com"], folder, space.env())
                        stages.sh(["git", "add", "-A"], folder, space.env())
                        stages.sh(["git", "commit", "-qm", "first commit"], folder, space.env())
                        http(space.url + "/api/setup/integrate", {"project_code": this, "project_dir": str(folder)})
                    print(f"\nagent · {n} · {args.model} · {args.scenario}" + (f" · run {i + 1} of {args.agent_runs}" if args.agent_runs > 1 else ""), flush=True)
                    if interactive:
                        result = smoke(space, report, this, folder, tools()[n], args.model, Path.home(), args.turn_seconds,
                                       core=args.scenario == "core")
                        if result is not None:
                            states.append(result)
                            helper = tools()[n]
                            if isinstance(helper, Codex):
                                # The operator smoke proved that the real CLI trusted and ran these hooks.
                                helper.hooks_trusted = True
                            helper_smoke(space, report, this, folder, helper, args.model, Path.home(), args.turn_seconds, result.agent)
                        continue
                    plan = args.scenario if i == 0 else ("core" if args.scenario == "full" else args.scenario)
                    stage = "" if i == 0 else f"agent:{n}:run{i + 1}"
                    st = scenario.run(space, report, this, folder, tools()[n], args.model, Path.home(), args.turn_seconds, plan, stage)
                    if st:
                        states.append(st)
            if interactive:
                totals = get(space, f"/api/usage?project={code}&range=today").get("totals", {})
                if totals.get("new", 0) or totals.get("output", 0) or totals.get("cache", 0):
                    report.notes["model_cost"] = {k: totals.get(k) for k in ("cost_usd", "unpriced")}
            if states:
                st = states[0]
                routes = [f"/project/{code}#tasks", f"/agent/{st.agent}"] if interactive else [
                    "/", f"/project/{code}", f"/project/{code}#tasks", f"/project/{code}#activity", f"/agent/{st.agent}",
                    "/kanban", "/chats", "/scans", "/standups", "/decisions", "/rules", "/visions", "/problems",
                    "/skills", "/artifacts", "/architecture", "/files", "/stats", "/important", "/time",
                ]
                stages.screens(space, report, "3-after-agent", routes, shots)
        if on("parallel") and not report.failed():
            print(f"\nparallel · {names[0]}", flush=True)
            scenario.parallel(space, report, (code, space.sample), (second, second_folder), names[0], args.model, Path.home(), args.turn_seconds)
        if on("backup"):
            print("\nbackup", flush=True)
            stages.backup_restore(space, report, code)
        if on("report"):
            print("\nreport", flush=True)
            stages.server_report(space, report, second)
        if on("terminal"):
            print("\nterminal", flush=True)
            st = states[0] if states else None
            stages.terminal(space, report, code, st.agent if st else "cc-f0e1d2c3",
                            st.tool.session if st else "f0e1d2c3-0000-4000-8000-000000000001", st.task if st else "")
        if on("failures"):
            print("\nfailures", flush=True)
            stages.failures(space, report, running_port=proc is not None)
        if on("disconnect"):
            print("\ndisconnect", flush=True)
            stages.disconnect(space, report, second)
            stages.disconnect_own(space, report)
        if on("restart"):
            print("\nrestart", flush=True)
            proc = stages.restart(space, report, proc, [code])
        if on("background"):
            print("\nbackground", flush=True)
            stages.background(space, report, proc)
            proc = None
        if on("dev"):
            print("\ndev", flush=True)
            stages.stop(proc)
            proc = None
            stages.dev(space, report, code)
        if on("volume"):
            print("\nvolume", flush=True)
            stages.stop(proc)
            proc = None
            stages.volume(space, report)
        if on("upgrade"):
            print("\nupgrade", flush=True)
            stages.stop(proc)
            proc = None
            base = args.upgrade_from
            if not base:
                try:
                    base = stages.upgrade_base(Path(args.source))
                except (subprocess.CalledProcessError, ValueError) as error:
                    report.add("upgrade", "select and fetch the earlier release", False, str(error))
                    base = ""
            if base and stages.sh(["git", "rev-parse", "--verify", "--quiet", base + "^{commit}"], Path(args.source)).returncode == 0:
                stages.upgrade(space, report, Path(args.source), base, args.boot_seconds)
            else:
                report.add("upgrade", f"no earlier commit to upgrade from: {base or 'no eligible release'}", False)
    finally:
        aborted = sys.exc_info()[0] is not None
        if aborted:
            # The folder is removed below and finish() is not reached: keep
            # what tells why the run stopped first (a CI run keeps only OUT).
            keep_what_failed(space, report, started, shots, proc, sys.exc_info()[1])
        try:
            stages.stop(proc)
            if (space.clone / "sp.py").is_file():
                stages.sh(stages.sp_sh("down"), space.clone, space.env())
        except BaseException:
            aborted = True
            raise
        finally:
            if aborted:
                stages.cleanup(space, args.keep)
    return finish(space, report, args, started, shots)


def keep_outputs(space: Space, shots: Path | None) -> None:
    """The pictures, and the browser runs' and the servers' own logs, into OUT
    beside the report: a CI run keeps only this folder."""
    OUT.mkdir(parents=True, exist_ok=True)
    if shots is not None and shots.is_dir():
        shutil.rmtree(OUT / "screens", ignore_errors=True)
        shutil.copytree(shots, OUT / "screens")
    logs = OUT / "logs"
    shutil.rmtree(logs, ignore_errors=True)
    logs.mkdir(parents=True, exist_ok=True)
    for directory, prefix in ((space.root, ""), (space.root / "upgrade", "upgrade-")):
        for log in directory.glob("*.log"):
            (logs / f"{prefix}{log.name}").write_text(
                redact_diagnostics(log.read_text(encoding="utf-8", errors="replace")), encoding="utf-8",
            )


#: The last lines of the server's log a stopped run quotes in its report.
FAILED_SERVER_LINES = 60


def keep_what_failed(space: Space, report: Report, started: float, shots: Path | None, proc, error: BaseException | None) -> None:
    """The run stopped on an exception (a server gone after a data-folder
    switch, a refused connection): the report gets one failed check with the
    exception, the server process's exit code and the last lines of its log,
    and the logs and pictures go to OUT as finish() would have put them.
    Never raises: the exception that stopped the run is what CI shows."""
    try:
        import traceback

        if proc is None:
            exit_code = "no server process"
        else:
            code = proc.poll()
            exit_code = "still running" if code is None else str(code)
        log = space.root / "server.log"
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-FAILED_SERVER_LINES:] if log.is_file() else []
        trace = "".join(traceback.format_exception(error)) if error is not None else ""
        report.add("aborted", f"the run stopped: {type(error).__name__ if error is not None else 'unknown'}", False,
                   f"server process exit code: {exit_code}\n{trace[-3000:]}\n--- server.log, last {len(tail)} lines ---\n"
                   + "\n".join(tail))
        report.notes["seconds"] = round(time.time() - started)
        report.notes["aborted"] = True
        keep_outputs(space, shots)
        report.write(OUT / "report.json")
    except Exception as failure:  # noqa: BLE001
        print(f"the stopped run's logs could not be kept: {failure}", flush=True)


def finish(space: Space, report: Report, args: argparse.Namespace, started: float, shots: Path | None, proc=None) -> int:
    try:
        stages.stop(proc)
        keep_outputs(space, shots)
        report.notes["seconds"] = round(time.time() - started)
        report.notes["folder"] = str(space.root) if args.keep else "removed"
        report.write(OUT / "report.json")
    finally:
        stages.cleanup(space, args.keep)

    bad = report.failed()
    soft = [c for c in report.checks if not c.ok and c.soft]
    by_stage: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for c in report.checks:
        by_stage[c.stage.split(":run")[0]][0 if c.ok else (2 if c.soft else 1)] += 1
    print("\nstage                      passed  failed  soft", flush=True)
    for stage, (ok, failed, softn) in by_stage.items():
        print(f"  {stage:<24} {ok:>6}  {failed:>6}  {softn:>4}", flush=True)
    if args.agent_runs > 1:
        # The same check across the runs: which ones hold every time.
        seen: dict[str, list[bool]] = defaultdict(list)
        for c in report.checks:
            if c.stage.startswith("agent:"):
                seen[c.name.split(": the agent answered")[0]].append(c.ok)
        shaky = {k: v for k, v in seen.items() if not all(v)}
        print(f"\nacross {args.agent_runs} runs: {len(seen) - len(shaky)} checks held every time, {len(shaky)} did not", flush=True)
        for k, v in shaky.items():
            print(f"  {sum(v)}/{len(v)}  {k}", flush=True)
        report.notes["shaky"] = {k: f"{sum(v)}/{len(v)}" for k, v in shaky.items()}
        report.write(OUT / "report.json")
    print(f"\n{len(report.checks) - len(bad) - len(soft)} passed, {len(bad)} failed, {len(soft)} soft · {report.notes['seconds']} s"
          f"\nreport: {OUT / 'report.json'} · pictures: {OUT / 'screens'}", flush=True)
    for c in bad:
        print(f"  FAIL [{c.failure_class}] {c.stage}: {c.name}\n      {report.console_detail(c.detail)}", flush=True)
    for c in soft:
        print(f"  soft {c.stage}: {c.name}", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
