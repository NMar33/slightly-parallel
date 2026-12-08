"""Client-side parts of the test hub's /api/admit protocol."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
import urllib.request
from http.client import HTTPException

ADMIT_TIMEOUT_S = 1
OUTPUT_POLL_S = 0.25


class Suite(NamedTuple):
    kind: str
    args: list[str]
    cwd: Path
    allow_redirect: bool


def local_settings(kind: str, cwd: Path, args: list[str]) -> bool:
    """Runner and project test settings outside the hub's command/result key."""
    common = {"CI", "TZ", "SP_SANDBOX", "SP_JUNIT_DIR", "SP_DATA_ROOT", "SP_INTERACTIVE_ARTIFACTS"}
    prefixes = ("SP_TEST_", "SP_REAL_", "SP_E2E_", "SP_DESKTOP_E2E_")
    if kind == "pytest":
        prefixes += ("PYTEST_", "HYPOTHESIS_", "COVERAGE_", "COV_CORE_")
        names = {"PYTHONPATH", "PYTHONHOME", "PYTHONWARNINGS", "PYTHONOPTIMIZE",
                 "PYTHONHASHSEED", "SP_HYPOTHESIS", "SP_CRASH_SEED", "SP_GOLDEN_WRITE", "SP_UPDATE_GOLDEN",
                 "SP_OPENCODE_SDK_SEED"}
    else:
        prefixes += ("NODE_", "VITE_", "VITEST_", "PLAYWRIGHT_", "PWTEST_", "PW_", "ELECTRON_")
        names = {"VITEST", "PWDEBUG", "PWDEBUGIMPL", "PWPAUSE", "BROWSER", "SP_API"}
    if any(key in common or key in names or key.startswith(prefixes) for key in os.environ):
        return True
    config_flags = {"--config", "--config-file", "--configLoader", "--workspace", "--env-file",
                    "--env-file-if-exists", "--override-ini", "-o", "--mode", "--require", "--import",
                    "--loader", "--test-global-setup"}
    if any(a.startswith(("-c", "@")) or a.partition("=")[0] in config_flags for a in args):
        return True
    if kind == "pytest":
        # A nearer ini file can override backend/pyproject.toml even when an
        # ignored local file leaves the Git tree clean.
        configs = ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "setup.cfg", "tox.ini")
        folders = {cwd}
        for arg in args:
            path = cwd / arg.split("::", 1)[0]
            if arg.startswith("-") or not path.exists():
                continue
            path = path.resolve()
            if not path.is_relative_to(cwd):
                return True
            folder = path if path.is_dir() else path.parent
            while folder != cwd:
                folders.add(folder)
                folder = folder.parent
        standard = cwd / "pyproject.toml"
        return (not standard.is_file() or standard.is_symlink()
                or any((folder / cfg).exists() for folder in folders for cfg in configs)
                or any((folder / "pyproject.toml").exists() for folder in folders - {cwd}))
    if kind == "vitest":
        return (any((cwd / file).exists() for file in (".env", ".env.local", ".env.test", ".env.test.local"))
                or any(cwd.glob("vitest.config.*")) or any(cwd.glob("vitest.workspace.*"))
                or any(path.name != "vite.config.ts" or path.is_symlink() for path in cwd.glob("vite.config.*")))
    if kind in ("playwright", "electron"):
        folder = cwd / "e2e" if kind == "electron" else cwd
        return any(path.name != "playwright.config.ts" or path.is_symlink()
                   for path in folder.glob("playwright.config.*"))
    return False


def suite(command: list[str], root: Path) -> Suite | None:
    """Recognize runner arguments without guessing what a shell or npm script does."""
    cwd = Path.cwd()
    name, args = Path(command[0]).name, command[1:]
    if name in ("npm", "npx") and args[:1] == ["--prefix"] and len(args) > 2:
        cwd, args = (cwd / args[1]).resolve(), args[2:]
    if name == "npx":
        if args[:1] not in (["vitest"], ["playwright"], ["vite"]):
            return None
        name, args = args[0], args[1:]
    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?", name) and args[:2] == ["-m", "pytest"]:
        name, args = "pytest", args[2:]
    redirect = True
    if name == "npm":
        if args[:1] == ["run"]:
            args = args[1:]
        if not args:
            return None
        script, args = args[0], args[1:]
        if args and args[0] != "--":
            return None
        args = args[1:]
        try:
            scripts = json.loads((cwd / "package.json").read_bytes())["scripts"]
            launched = scripts[script]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        runners = {"vitest run": ("vitest", ["run"]), "vitest": ("vitest", []),
                   "playwright test": ("playwright", ["test"]),
                   "node ../scripts/test-hub-guard.cjs desktop": ("node-test", []),
                   "node e2e/run.mjs": ("electron", []),
                   "node e2e/run.mjs --private-x11": ("electron", ["--private-x11"])}
        if script == "build":
            return Suite("build", args, cwd, False)
        if not isinstance(launched, str) or launched not in runners:
            return None
        name, prefix = runners[launched]
        args = [*prefix, *args]
        redirect = not any(key in scripts for key in ("pre" + script, "post" + script))
    elif name == "vite" and args[:1] == ["build"]:
        return Suite("build", args, cwd, False)
    elif name == "node" and args[:1] == ["--test"]:
        name, args = "node-test", args[1:]
    elif name == "node" and args[:1] == ["e2e/run.mjs"]:
        name, args = "electron", args[1:]
    elif name == "py.test":
        name = "pytest"
    elif name not in ("vitest", "playwright", "pytest"):
        return None
    areas = {"pytest": "backend", "vitest": "frontend", "playwright": "frontend",
             "electron": "desktop", "node-test": "desktop"}
    # Local files (JUnit for prereview, coverage, snapshots, etc.) belong to the caller.
    outputs = ("--junit", "--output", "--log-file", "--cov", "--report", "--basetemp", "--snapshot", "--update",
               "--test-reporter", "--private-x11", "--collect-only", "--collectonly", "--list")
    local_options = {"-u", "--co", "--pdb", "--trace", "--lf", "--last-failed", "--ff", "--failed-first",
                     "--sw", "--stepwise", "--stepwise-skip", "--sw-skip", "-f", "--looponfail", "--new-first",
                     "--nf", "--cache-clear", "--cache-show", "--rootdir", "--headed", "--debug", "--watch", "--ui"}
    # queue may be invoked from another worktree using the main checkout's script.
    canonical = cwd == root / areas[name] or (cwd.name == areas[name] and (cwd.parent / ".git").exists())
    redirect = redirect and canonical and not any(
        a.startswith(outputs) or a.partition("=")[0] in local_options or os.path.isabs(a) for a in args)
    if redirect:
        try:
            redirect = not local_settings(name, cwd, args)
        except (OSError, RuntimeError):
            redirect = False  # resolve errors and symlink loops belong to the original command
    return Suite(name, args, cwd, redirect)


def slot(answer: dict) -> dict | None:
    if answer.get("run") == "now" and isinstance(answer.get("slot"), dict):
        given = answer["slot"]
        if (isinstance(given.get("id"), str) and isinstance(given.get("env"), dict)
                and given["env"].get("VERIFY_HUB_SLOT")):
            return {**given, "state": "granted"}
    if answer.get("wait") is True and isinstance(answer.get("slot_request"), str):
        return {"id": answer["slot_request"], "state": "waiting", "reason": answer.get("reason")}
    return None


@contextmanager
def reuse_command(command: list[str], env: dict, answer: dict, enabled: bool):
    """Only the collection knows which of the hub's node IDs the user's filters selected."""
    verdicts = {}
    if enabled and (answer.get("reused") or answer.get("reused_failed")):
        # A waiter may have been edited since admission. Reuse only the
        # clean tree the hub actually identified, including untracked tests.
        try:
            tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], timeout=ADMIT_TIMEOUT_S).decode().strip()
            clean = not subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=normal"],
                                                timeout=ADMIT_TIMEOUT_S)
            enabled = clean and tree == (answer.get("key") or {}).get("tree")
        except (OSError, subprocess.SubprocessError):
            enabled = False
    if enabled:
        for field, verdict in (("reused", "pass"), ("reused_failed", "fail")):
            for group in answer.get(field) or []:
                tests = group.get("tests") if isinstance(group, dict) else None
                if isinstance(tests, list):
                    verdicts.update((test, verdict) for test in tests if isinstance(test, str))
    if not verdicts:
        yield command, None
        return
    with tempfile.TemporaryDirectory(prefix="verify-reuse-") as folder:
        plan = Path(folder) / "plan"
        plan.write_text(json.dumps(verdicts), encoding="utf-8")
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(Path(__file__).resolve().parent),
                                                          env.get("PYTHONPATH"))))
        # Add before the user's arguments, which may end in '--' and literal paths.
        position = 3 if command[1:3] == ["-m", "pytest"] else 1
        opts = ["-p", "queue_admit", f"--sp-queue-reuse={plan}"]
        yield [*command[:position], *opts, *command[position:]], Path(folder)


def pytest_addoption(parser):
    parser.addoption("--sp-queue-reuse", help="queue's file of previously recorded pytest node IDs")


def pytest_configure(config):
    import pytest
    plan = config.getoption("--sp-queue-reuse")
    if not plan:
        return
    verdicts = json.loads(Path(plan).read_bytes())

    class Reuse:
        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, config, items):
            gone = [item for item in items if item.nodeid in verdicts]
            if not gone:
                return
            items[:] = [item for item in items if item.nodeid not in verdicts]
            config.hook.pytest_deselected(items=gone)
            failed = sum(verdicts[item.nodeid] == "fail" for item in gone)
            # xdist workers collect independently and own one file each.
            Path(plan).with_name(f"used-{os.getpid()}").write_text(json.dumps([len(gone), failed, len(items)]),
                                                                    encoding="utf-8")

    config.pluginmanager.register(Reuse())


def reuse_exit(code: int, folder: Path | None) -> int:
    if folder is None:
        return code
    seen = [json.loads(path.read_bytes()) for path in folder.glob("used-*")]
    if seen:
        reused, failed, remaining = seen[0]  # xdist requires identical collections
        print(f"Test hub reused {reused} pytest result(s), including {failed} confirmed failure(s).", flush=True)
        if code == 0 or (code == 5 and remaining == 0):
            return int(bool(failed))
    return code


def follow(url: str, run: str, timeout: float) -> int | None:
    """Relay raw bytes. After a quiet or interrupted stream, resume at the emitted byte offset."""
    base = f"{url}/api/runs/{run}"
    end, offset = time.monotonic() + timeout, 0
    streamed = False
    try:
        with urllib.request.urlopen(base + "/log?follow=1", timeout=min(ADMIT_TIMEOUT_S, timeout)) as stream:
            while time.monotonic() < end:
                data = stream.read1(65536)
                if not data:
                    streamed = True
                    break
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
                offset += len(data)
    except (OSError, HTTPException):
        pass
    try:
        while time.monotonic() < end:
            if streamed:
                with urllib.request.urlopen(base, timeout=ADMIT_TIMEOUT_S) as response:
                    result = json.load(response)
                if type(result.get("exit")) is int:
                    if result.get("notice"):
                        print(result["notice"], flush=True)
                    return result["exit"]
                if result.get("state") in ("error", "cancelled", "done", "reused"):
                    return None
                streamed = False
            with urllib.request.urlopen(base + f"/output?offset={offset}", timeout=ADMIT_TIMEOUT_S) as response:
                chunk = json.load(response)
            sys.stdout.buffer.write(chunk["data"].encode())
            sys.stdout.buffer.flush()
            offset = chunk["next"]
            streamed = chunk["eof"]
            if not chunk["data"]:
                time.sleep(OUTPUT_POLL_S)
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        return None
    return 124
