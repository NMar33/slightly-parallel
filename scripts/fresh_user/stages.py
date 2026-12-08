"""The stages of the fresh-user test, in the order a new user meets them:

install   clone the repository and start it the way the README says
pages     every page of the app opens, the example project among the projects
setup     the Setup page: a data folder, then a project, in the browser
wiring    what Setup wrote works with no agent: the hook captures a
          message, the MCP server starts, lists its tools and writes
agent     a real agent in the project: messages and # commands, each
          checked through the API (scenario.py)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from common import API_REQUEST_TIMEOUT_S, PLANTED_KEY, REPO, WINDOWS, Report, Space, chatstore, eventually, fetch_bytes, get, http, rows, wait_for

COMMAND_TIMEOUT_S = 600
SERVER_RETRY_DELAY_S = 3
SERVER_EXIT_TIMEOUT_S = 15
BROWSER_TEST_TIMEOUT_S = 1200
CAPTURE_HOOK_TIMEOUT_S = 60
CODEX_HOOK_CHECK_TIMEOUT_S = 60
BACKUP_ACTION_TIMEOUT_S = 300
FRESH_START_TIMEOUT_S = 900
VITE_PROBE_TIMEOUT_S = 3
DIAGNOSTIC_COMMAND_TIMEOUT_S = 90
WINDOW_PROBE_TIMEOUT_S = 60
DEV_DEPENDENCY_INSTALL_TIMEOUT_S = 900
DEMO_BUILD_TIMEOUT_S = 1800
DEMO_STRETCH_TIMEOUT_S = 900
DEMO_PAGE_REQUEST_TIMEOUT_S = 60

FRONTEND = REPO / "frontend"
#: npx is npx.cmd on Windows, which a program list does not find by its bare name.
NPX = shutil.which("npx") or "npx"
#: The server and everything it starts in a group of its own, for stop().
SPAWN: dict = {"creationflags": cast(Any, subprocess).CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}


def run_sh(*args: str) -> list[str]:
    """The README's start: ./run.sh on Linux and macOS, `sp run` on Windows."""
    return ["cmd", "/c", "sp.cmd", "run", *args] if WINDOWS else ["./run.sh", *args]


def sp_sh(*args: str) -> list[str]:
    """The launcher: ./sp.sh on Linux and macOS, sp.cmd on Windows."""
    return ["cmd", "/c", "sp.cmd", *args] if WINDOWS else ["./sp.sh", *args]


def venv_python(clone: Path) -> Path:
    return clone / "backend" / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")


def sh(args: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = COMMAND_TIMEOUT_S) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


# ------------------------------------------------------------------ the README

def readme(space: Space, report: Report) -> None:
    """The README's own words against the clone: what it names exists."""
    import re
    s = "readme"
    root = space.clone
    text = (root / "README.md").read_text(encoding="utf-8")
    code = "\n".join(re.findall(r"```(?:bash)?\n(.*?)```", text, re.S))

    links = [m for m in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", text) if "://" not in m]
    gone = [m for m in links if not (root / m).exists()]
    report.add(s, f"every file the README links to exists ({len(links)})", not gone, ", ".join(gone))

    scripts = sorted(set(re.findall(r"(?m)^\s*(\./[\w./-]+)", code)))
    bad = [x for x in scripts if not (root / x).is_file() or not os.access(root / x, os.X_OK)]
    report.add(s, f"every script it tells you to run is there and can be run ({', '.join(scripts)})", bool(scripts) and not bad, ", ".join(bad))

    launcher = (root / "sp.py").read_text(encoding="utf-8")
    known = set(re.findall(r'"([a-z_]+)": cmd_', launcher))
    used = set(re.findall(r"(?m)^\s*\./sp\.sh (\w+)", code)) | set(re.findall(r"`sp (\w+)", text))
    report.add(s, f"every launcher command it names exists ({', '.join(sorted(used))})", bool(used) and used <= known, f"unknown: {sorted(used - known)}")

    package = json.loads((root / "frontend" / "package.json").read_text(encoding="utf-8")).get("scripts", {})
    npm_used = set(re.findall(r"npm run ([\w:-]+)", code)) | ({"test"} if re.search(r"npm test", code) else set())
    report.add(s, f"every npm script it names exists ({', '.join(sorted(npm_used))})", npm_used <= set(package), f"unknown: {sorted(npm_used - set(package))}")

    shipped = {p.name for p in (root / "templates" / "skills").iterdir() if p.is_dir()}
    # The skills are listed in docs/integration.md; the README links to it.
    text = text + (root / "docs" / "integration.md").read_text(encoding="utf-8")
    named = set(re.findall(r"`([a-z]+(?:-[a-z]+)+)`", text)) & (shipped | {w for w in re.findall(r"`([a-z]+(?:-[a-z]+)+)`", text) if w.split("-")[0] in ("make", "keep", "map", "update", "daily", "log", "write", "task", "finish", "sp")})
    report.add(s, "the skills it lists are the skills shipped", named == shipped, f"README only: {sorted(named - shipped)}; shipped only: {sorted(shipped - named)}")

    sources = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in [root / "sp.py", root / "frontend" / "vite.config.ts", *(root / "backend" / "backend").glob("*.py")])
    variables = set(re.findall(r"`((?:SP|SCAN|VITE)_[A-Z_]+|HOST|PORT)`", text))
    unread = sorted(v for v in variables if v not in sources)
    report.add(s, f"every setting it names is read by the code ({len(variables)})", not unread, ", ".join(unread))

    report.add(s, "it says what you need before the first command", bool(re.search(r"Python 3\.11\+", text)) and bool(re.search(r"Node 20\+", text))
               and text.index("Python 3.11+") < text.index("git clone"), "Python 3.11+ is not named before `git clone`, or Node 20+ nowhere")
    report.add(s, "the launcher asks for the same versions", "Python 3.11+" in launcher and "Node 20+" in launcher)


# ------------------------------------------------------------------ install

def install(space: Space, report: Report, source: Path, boot_seconds: int) -> subprocess.Popen | None:
    """A fresh clone, started with ./run.sh --prod in a home that has never
    seen Slightly Parallel. Returns the server process, or None when it did not start."""
    s = "install"
    dirty = sh(["git", "status", "--porcelain"], source).stdout.strip()
    if dirty:
        report.notes["uncommitted"] = "the working tree has uncommitted changes; the clone tests the last commit only"
        print("  note: uncommitted changes are not in the clone", flush=True)
    space.home.mkdir(parents=True)
    cloned = sh(["git", "clone", "--quiet", "--no-hardlinks", str(source), str(space.clone)], space.root)
    if not report.add(s, "git clone", cloned.returncode == 0, cloned.stderr.strip()[-300:]):
        return None
    report.notes["commit"] = sh(["git", "rev-parse", "--short", "HEAD"], space.clone).stdout.strip()
    # A file that names a folder of the machine it was committed on is wrong on every other machine.
    mine = sh(["git", "grep", "-l", "-F", str(Path.home()), "--", ".", ":!*.test.*", ":!*/tests/*"],
              space.clone).stdout.split()
    report.add(s, "no committed file names a folder of this machine", not mine, f"{Path.home()} is in: {', '.join(mine)}")
    report.add(s, "the clone has no leftovers of a previous install",
               not (space.clone / "backend" / ".venv").exists() and not (space.clone / "frontend" / "node_modules").exists()
               and not (space.clone / ".env").exists())

    log = open(space.root / "server.log", "w", encoding="utf-8")
    start = time.time()
    proc = subprocess.Popen(run_sh("--prod"), cwd=space.clone, env=space.env(), stdout=log,
                            stderr=subprocess.STDOUT, **SPAWN)
    up = wait_for(space, "/api/health", boot_seconds, alive=lambda: proc.poll() is None)
    took = round(time.time() - start)
    report.notes["boot_seconds"] = took
    # On a failure the build's own error sits above the launcher's traceback: keep enough of the log to see it.
    tail = (space.root / "server.log").read_text(encoding="utf-8", errors="replace")[-4000:]
    if not report.add(s, f"./run.sh --prod answers on its port ({took} s)", up, tail):
        stop(proc)
        return None
    health = get(space, "/api/health")
    report.add(s, "the server is healthy", health.get("ok") is True and not health.get("load_errors"), json.dumps(health)[:300])
    # A new install keeps its data outside the clone, and plays the example
    # project into it in the background.
    report.add(s, "it starts in a new data folder, outside the clone", Path(str(health.get("data_root", ""))).name == ".slightly-parallel", str(health.get("data_root")))
    page = http(space.url + "/")
    report.add(s, "the built app is served at /", isinstance(page, str) and 'id="root"' in page and "/assets/" in page, str(page)[:200])
    t0 = time.time()
    state: dict = {}
    while time.time() - t0 < 300:
        state = get(space, "/api/example")
        if not state.get("building"):
            break
        time.sleep(SERVER_RETRY_DELAY_S)
    report.notes["example_seconds"] = round(time.time() - t0)
    report.add(s, f"the example project is played ({report.notes['example_seconds']} s)",
               state.get("present") is True and not state.get("error"), json.dumps(state)[:300])
    snap = get(space, "/api/snapshot")
    report.add(s, "the example project is in the app", state.get("project") in {p.get("code") for p in rows(snap, "projects")})
    standups = rows(get(space, f"/api/standups?project={state.get('project')}&limit=200"), "standups")
    newest = max((str(r.get("for_date") or r.get("created_date") or "") for r in standups), default="")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%y%m-%d")
    before = (datetime.now() - timedelta(days=3)).strftime("%y%m-%d")
    report.add(s, "its newest standup is from the last days, not from the month it was written in",
               before <= newest <= yesterday, f"newest {newest}, yesterday {yesterday}")
    return proc


def start(space: Space, args: list[str], log_name: str, extra: dict[str, str] | None = None,
          *, cwd: Path | None = None) -> subprocess.Popen:
    with (space.root / log_name).open("w", encoding="utf-8") as log:
        return subprocess.Popen(args, cwd=cwd or space.clone, env={**space.env(), **(extra or {})}, stdout=log,
                                stderr=subprocess.STDOUT, **SPAWN)


def stop(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    if WINDOWS:
        # No process groups to signal: end the tree under the started process.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        try:
            proc.wait(timeout=SERVER_EXIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=SERVER_EXIT_TIMEOUT_S)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# ----------------------------------------------------- the browser (Playwright)

PAGE_WALK_SPEC = "tests/e2e/every-page.spec.ts"


def playwright(space: Space, report: Report, stage: str, name: str, args: list[str], extra: dict[str, str] | None = None) -> bool:
    """Run browser tests from this repository against the server under test.
    The browser belongs to whoever runs the test, so it keeps the real home."""
    if not (FRONTEND / "node_modules" / "@playwright").is_dir():
        return report.add(stage, name, False, "Playwright is not installed here: cd frontend && npm install && npx playwright install chromium")
    env = {**os.environ, "SP_E2E_URL": space.url, **(extra or {})}
    options = []
    if WINDOWS and PAGE_WALK_SPEC in args:
        # Reuse one browser context per theme/language, including the asset
        # cache. Three complete walks can otherwise exhaust Windows buffers.
        env["SP_E2E_PAGE_WALK_BATCH"] = "1"
        options = ["--workers=1", "--retries=0"]
    p = sh([NPX, "playwright", "test", *args, *options, "--reporter=line"], FRONTEND, env, timeout=BROWSER_TEST_TIMEOUT_S)
    out = (p.stdout + p.stderr).strip()
    spec = next((a for a in reversed(args) if a.endswith(".ts")), "run").split("/")[-1].removesuffix(".spec.ts")
    (space.root / f"playwright-{stage.replace(':', '-')}-{spec}.log").write_text(out, encoding="utf-8")
    lines = [line for line in out.splitlines() if line.strip()]
    # A failure's own error first (the line reporter prints it where it
    # happened, long before the summary), then the summary.
    first = next((i for i, line in enumerate(lines) if re.match(r"\s+1\) ", line)), None)
    shown = (lines[first:first + 30] + ["…"] if first is not None and p.returncode != 0 else []) + lines[-12:]
    return report.add(stage, name, p.returncode == 0, "\n      ".join(shown))


def pages(space: Space, report: Report) -> None:
    playwright(space, report, "pages", "every page opens without a crash", [PAGE_WALK_SPEC])


# -------------------------------------------------------------------- setup

def make_sample(space: Space) -> None:
    """The user's own project: a small git repository."""
    space.sample.mkdir(parents=True, exist_ok=True)
    (space.sample / "README.md").write_text("# calc\n\nA small calculator module.\n", encoding="utf-8")
    (space.sample / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    env = space.env()
    sh(["git", "init", "-q"], space.sample, env)
    # The identity is the repository's own: an agent's commits need one.
    sh(["git", "config", "user.name", "Fresh User"], space.sample, env)
    sh(["git", "config", "user.email", "fresh@example.com"], space.sample, env)
    sh(["git", "add", "-A"], space.sample, env)
    sh(["git", "commit", "-qm", "first commit"], space.sample, env)


def setup(space: Space, report: Report, code: str, tool_names: list[str]) -> None:
    s = "setup"
    space.data.mkdir(parents=True, exist_ok=True)
    make_sample(space)
    playwright(space, report, s, "the Setup page: data folder, then the project", ["--config", "playwright.fresh.config.ts", "setup.spec.ts"], {
        "FRESH_DATA": str(space.data), "FRESH_PROJECT": str(space.sample), "FRESH_CODE": code,
        "FRESH_TOOLS": ",".join(tool_names),
        # Playing the example into a second folder is slower on Windows (many small files).
        "FRESH_EXAMPLE_SECONDS": "900" if WINDOWS else "240",
    })
    started = report.notes.get("example_seconds")
    report.notes["example_in_new_folder"] = get(space, "/api/example")
    if started is not None:
        report.notes["example_seconds_first"] = started
    health = get(space, "/api/health")
    report.add(s, "the server reads the new data folder", health.get("data_root") == str(space.data), str(health.get("data_root")))
    envfile = space.clone / ".env"
    saved = envfile.read_text(encoding="utf-8") if envfile.is_file() else ""
    report.add(s, "the data folder is remembered in .env", "SP_DATA_ROOT=" in saved and str(space.data) in saved, saved[:200])
    info = get(space, "/api/setup/info")
    mine = [i for i in info.get("integrations", []) if i.get("project") == code]
    report.add(s, "Setup lists the project as integrated, with hooks",
               bool(mine) and mine[0].get("status") == "fresh" and mine[0].get("hooks") is True, json.dumps(mine)[:300])
    report.add(s, "the project is in the app", any(p.get("code") == code for p in rows(get(space, "/api/snapshot"), "projects")))

    agents_md = (space.sample / "AGENTS.md").read_text(encoding="utf-8") if (space.sample / "AGENTS.md").is_file() else ""
    report.add(s, "AGENTS.md has the Slightly Parallel section", "slightly-parallel:begin" in agents_md and f"`{code}`" in agents_md)
    report.add(s, "the contract it points at exists", Path(info.get("contract_path", "/nonexistent")).is_file() and str(info.get("contract_path")) in agents_md)
    report.add(s, "AGENTS.md names this server", space.url in agents_md, f"expected {space.url}")
    claude_md = space.sample / "CLAUDE.md"
    report.add(s, "CLAUDE.md imports AGENTS.md", claude_md.is_file() and "@AGENTS.md" in claude_md.read_text(encoding="utf-8"))
    report.add(s, "the README's first line still stands", (space.sample / "README.md").read_text(encoding="utf-8").startswith("# calc"))
    skills = sorted(p.name for p in (space.home / ".claude" / "skills").glob("*") if p.is_dir()) if (space.home / ".claude" / "skills").is_dir() else []
    report.notes["skills_in_home"] = skills
    report.add(s, "the built-in skills are in the home folder", "make-a-scan" in skills and "write-a-task" in skills, f"found {skills}")
    installs = rows(json.loads((space.data / "skill_installs.json").read_text(encoding="utf-8")) if (space.data / "skill_installs.json").is_file() else {}, "installs")
    report.add(s, "the new data folder knows where they are installed", any(i.get("path") == str(space.home) for i in installs), json.dumps(installs)[:200])
    changed = sh(["git", "status", "--porcelain"], space.clone).stdout.strip()
    report.add(s, "installing and setting up changed no file of the repository", not changed, changed[:400])


# ------------------------------------------------------------------- wiring

def hook_command(space: Space, folder: Path | None = None) -> str:
    cfg = json.loads(((folder or space.sample) / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    return cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]


def fire_hook(space: Space, event: dict, days_ago: int = 0, folder: Path | None = None) -> subprocess.CompletedProcess:
    """Run the capture hook as the tool would. `days_ago` moves that one
    process's clock back (shifted/sitecustomize.py)."""
    env = space.env()
    if days_ago:
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent / "shifted")
        env["FRESH_SHIFT_SECONDS"] = str(-86400 * days_ago)
    return subprocess.run(hook_command(space, folder), shell=True, cwd=folder or space.sample, env=env,
                          input=json.dumps(event), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=CAPTURE_HOOK_TIMEOUT_S)


YESTERDAY_SESSION = "0a1b2c3d-0000-4000-8000-000000000002"


def yesterday(space: Space, report: Report, code: str) -> bool:
    """A chat that happened yesterday, so today's first message owes a standup."""
    turns = [
        ("Set up the repository: one module, calc.py, with add(a, b).", "calc.py is in place with add(a, b), and the first commit is made."),
        ("Should add accept floats as well as integers?", "Yes: add works on any numbers, so it stays as written. No change was needed."),
        ("Write down in the README what the module is.", "The README now says: a small calculator module."),
    ]
    for asked, answered in turns:
        fire_hook(space, {"hook_event_name": "UserPromptSubmit", "session_id": YESTERDAY_SESSION, "cwd": str(space.sample), "prompt": asked}, days_ago=1)
        fire_hook(space, {"hook_event_name": "Stop", "session_id": YESTERDAY_SESSION, "cwd": str(space.sample), "last_assistant_message": answered}, days_ago=1)
    chat = chatstore.folder(space.data, code, f"cc-{YESTERDAY_SESSION[:8]}") / "chat.md"
    text = chat.read_text(encoding="utf-8") if chat.is_file() else ""
    day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    return report.add("wiring", "a chat dated yesterday is captured (for the standup)", text.count(f"· {day}T") >= 3, text[:300])


def mcp_call(space: Space, messages: list[dict]) -> list[dict]:
    """Start the MCP server the way a tool does (from .mcp.json, in the
    project folder), send the requests, return the answers."""
    entry = json.loads((space.sample / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["slightly-parallel"]
    env = {**space.env(), **entry.get("env", {})}
    text = "".join(json.dumps(m) + "\n" for m in messages)
    p = subprocess.run([entry["command"], *entry["args"]], cwd=space.sample, env=env, input=text,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=CODEX_HOOK_CHECK_TIMEOUT_S)
    out = [json.loads(line) for line in p.stdout.splitlines() if line.strip().startswith("{")]
    if not out and p.stderr:
        raise RuntimeError(p.stderr.strip()[-400:])
    return out


def wiring(space: Space, report: Report, code: str) -> None:
    s = "wiring"
    session = "f0e1d2c3-0000-4000-8000-000000000001"
    agent = f"cc-{session[:8]}"
    try:
        command = hook_command(space)
    except (OSError, KeyError, ValueError) as exc:
        report.add(s, "the hook is in .claude/settings.local.json", False, str(exc))
        return
    parts = [p.strip('"') for p in shlex.split(command, posix=not WINDOWS)]
    script = next((part for part in parts if part.endswith("claude-code-capture.py")), "")
    report.add(s, "the hook script is inside the clone", Path(script).is_file() and space.clone.resolve() in Path(script).resolve().parents, script)

    def fire(event: dict) -> subprocess.CompletedProcess:
        return fire_hook(space, event)

    asked = "Wiring check: please read calc.py."
    first = fire({"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(space.sample), "prompt": asked})
    report.add(s, "the hook runs on a message", first.returncode == 0, (first.stderr or first.stdout)[-300:])
    report.add(s, "it tells the agent its project and id", f"project {code}" in first.stdout and agent in first.stdout, first.stdout[:300])
    chat = chatstore.folder(space.data, code, agent) / "chat.md"
    report.add(s, "the message is in the chat file", chat.is_file() and asked in chat.read_text(encoding="utf-8"), str(chat))
    fire({"hook_event_name": "Stop", "session_id": session, "cwd": str(space.sample),
          "last_assistant_message": "calc.py has one function, add."})
    report.add(s, "the reply is in the chat file", chat.is_file() and "one function, add" in chat.read_text(encoding="utf-8"))
    shown = eventually(lambda: any(a.get("agent_id") == agent for a in rows(get(space, f"/api/project/{code}"), "agents")))
    report.add(s, "the app shows the chat as an agent", shown, json.dumps(get(space, f"/api/project/{code}"))[:300])

    try:
        answers = mcp_call(space, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fresh-user", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "write_entry", "arguments": {
                "lens": "decision", "fields": {"decision": "The wiring check writes one decision.", "why": "To prove an entry reaches the ledger.", "weight": "minor"}}}},
        ])
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        report.add(s, "the MCP server starts from .mcp.json", False, str(exc))
        return
    by_id = {a.get("id"): a for a in answers}
    report.add(s, "the MCP server starts from .mcp.json", 1 in by_id and "result" in by_id[1], json.dumps(answers)[:300])
    names = [t.get("name") for t in by_id.get(2, {}).get("result", {}).get("tools", [])]
    report.add(s, "it offers its tools", {"write_entry", "task_report", "task_done", "interpret"} <= set(names), f"{len(names)} tools: {names[:8]}")
    wrote = by_id.get(3, {}).get("result", {})
    said = " ".join(c.get("text", "") for c in wrote.get("content", []))
    report.add(s, "write_entry writes a decision", wrote.get("isError") is False, said[:400])
    decisions = rows(get(space, f"/api/decisions?project={code}"), "decisions")
    report.add(s, "the decision is in the ledger, stamped with the agent",
               any(d.get("agent_id") == agent and "wiring check" in str(d.get("decision_text", "")).lower() for d in decisions),
               json.dumps(decisions)[:300])
    direct = None
    try:
        http(space.url + "/api/decisions", {"project": code, "agent_id": agent, "decision_text": "Written around MCP."})
        direct = "accepted"
    except Exception as exc:  # the refusal is the pass
        direct = str(exc)
    report.add(s, "a write that names an agent and skips MCP is refused", direct != "accepted", str(direct)[:200])


# ----------------------------------------------------------------- terminal

def terminal(space: Space, report: Report, code: str, agent: str, session: str, task: str) -> None:
    """Resume and Start, in Slightly Parallel's own terminal. The command is typed and
    left waiting for Enter, so no agent is started and nothing is spent."""
    s = "terminal"
    if not shutil.which("tmux"):
        report.notes[s] = "skipped: tmux is not installed"
        print("  skipped: tmux is not installed", flush=True)
        return
    try:
        http(space.url + "/api/settings", {"values": {"terminal.enabled": True, "terminal.launch": "type"}})
    except Exception as exc:
        report.add(s, "the terminal can be switched on in Settings", False, str(exc))
        return
    state = get(space, "/api/terminal/state")
    report.add(s, "the terminal is on, kept in tmux", state.get("enabled") is True and bool(state.get("tmux")), json.dumps(state)[:200])

    def opened(body: dict) -> dict:
        try:
            return http(space.url + "/api/terminal/sessions", body).get("session", {})
        except Exception as exc:
            return {"error": str(exc)}

    def screen(sid: str) -> str:
        try:
            got = http(space.url + f"/api/terminal/sessions/{sid}/capture", {})
            return str(got.get("text") or got.get("lines") or got)
        except Exception as exc:
            return str(exc)

    shell = opened({"kind": "shell", "project": code})
    if report.add(s, "a shell opens in the project's folder", shell.get("cwd") == str(space.sample), json.dumps(shell)[:300]):
        http(space.url + f"/api/terminal/sessions/{shell['id']}/type", {"text": "echo fresh-$((6*7))", "enter": True})
        seen = eventually(lambda: "fresh-42" in screen(shell["id"]), 10)
        report.add(s, "a command typed in it runs, and its output can be copied", bool(seen), screen(shell["id"])[-300:])

    if agent:
        resume = opened({"kind": "resume", "agent": agent})
        report.add(s, "Resume opens where the chat started", resume.get("cwd") == str(space.sample), json.dumps(resume)[:300])
        report.add(s, "Resume uses the chat's own tool and session", session in str(resume.get("command", "")), str(resume.get("command")))
        if resume.get("id"):
            seen = eventually(lambda: session[:13] in screen(resume["id"]), 10)
            report.add(s, "the resume command is typed into the terminal", bool(seen), screen(resume["id"])[-300:])
            again = opened({"kind": "resume", "agent": agent})
            report.add(s, "a second Resume reuses the terminal", again.get("id") == resume.get("id"))
    if task:
        st = opened({"kind": "start", "project": code, "task_id": task})
        cmd = str(st.get("command", ""))
        report.add(s, "Start on a task opens an agent with the task as its first message",
                   task in cmd and cmd.startswith("claude") and st.get("cwd") == str(space.sample), json.dumps(st)[:300])
    listing = rows(get(space, "/api/terminal/sessions"), "sessions")
    for row in listing:
        try:
            http(space.url + f"/api/terminal/sessions/{row['id']}/close", {})
        except Exception:
            pass
    left = eventually(lambda: not [r for r in rows(get(space, "/api/terminal/sessions"), "sessions") if r.get("state") != "ended"], 10)
    report.add(s, "closing the terminals leaves none running", bool(left))


# ------------------------------------------------- the second project, and leaving

def second_project(space: Space, report: Report, code: str) -> Path:
    """A second project, integrated through the API the page calls, with a
    note of what its folder held before."""
    folder = space.root / code
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "notes.md").write_text("# notes\n\nA folder of notes.\n", encoding="utf-8")
    env = space.env()
    sh(["git", "init", "-q"], folder, env)
    sh(["git", "config", "user.name", "Fresh User"], folder, env)
    sh(["git", "config", "user.email", "fresh@example.com"], folder, env)
    sh(["git", "add", "-A"], folder, env)
    sh(["git", "commit", "-qm", "first commit"], folder, env)
    try:
        http(space.url + "/api/setup/integrate", {"project_code": code, "project_dir": str(folder)})
        ok = (folder / "AGENTS.md").is_file() and (folder / ".mcp.json").is_file()
    except Exception as exc:
        ok = False
        print(f"      {exc}", flush=True)
    report.add("setup", f"a second project ({code}) is integrated", ok)
    return folder


def disconnect(space: Space, report: Report, code: str) -> None:
    """Setup's Disconnect: the folder is as it was before Setup, the data stays."""
    s = "disconnect"
    folder = space.root / code
    playwright(space, report, s, "the Setup page: Disconnect the project", ["--config", "playwright.fresh.config.ts", "disconnect.spec.ts"], {"FRESH_CODE": code})
    info = get(space, "/api/setup/info")
    report.add(s, "Setup no longer lists it", not any(i.get("project") == code for i in info.get("integrations", [])))
    # Nothing Setup wrote is left; what the user or an agent made since stays.
    wrote = ("AGENTS.md", "CLAUDE.md", ".claude", ".mcp.json", ".codex", ".opencode", "opencode.json")
    left = [name for name in wrote if (folder / name).exists()]
    report.add(s, "nothing Setup wrote is left in its folder", not left, ", ".join(left))
    report.add(s, "the files that were there are untouched", (folder / "notes.md").read_text(encoding="utf-8").startswith("# notes"))
    report.add(s, "its data is kept", (space.data / "projects" / code).is_dir())


# ------------------------------------------------- backup, report, own files

def _contents(space: Space) -> dict[str, list]:
    """What a person checks after a restore: the projects, their chats and tasks."""
    projects = sorted(str(p.get("code")) for p in rows(get(space, "/api/snapshot"), "projects"))
    chats = sorted([str(c.get("project")), str(c.get("agent_id")), str(c.get("id")), int(c.get("turns_n") or 0)]
                   for code in projects for c in rows(get(space, f"/api/sessions?project={urllib.parse.quote(code)}&limit=5000"), "sessions"))
    tasks = sorted([str(t.get("id")), str(t.get("project")), str(t.get("title")), str(t.get("status"))]
                   for t in rows(get(space, "/api/stats/tasks"), "tasks"))
    return {"projects": projects, "chats": chats, "tasks": tasks}


def _said(exc: Exception) -> str:
    """A failed request as the server put it: «HTTP Error 409: Conflict —
    <its detail>», not the bare status (a Windows restore 409 said nothing)."""
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        try:
            detail = json.loads(exc.read() or b"{}").get("detail", "")
        except (ValueError, OSError, AttributeError):
            detail = ""
        return f"{exc} — {detail}" if detail else str(exc)
    return str(exc)


def backup_restore(space: Space, report: Report, code: str) -> None:
    """Settings › Backups › Back up now, the archive downloaded, then
    restored into a new data folder: the projects, chats and tasks are there.
    Leaves the server on the data folder Setup chose."""
    s = "backup"
    http(space.url + "/api/tasks", {"project": code, "title": "Kept by the backup", "status": "todo", "actor": "operator"})
    before = _contents(space)
    report.add(s, "there is something to keep: projects, chats and tasks",
               bool(before["projects"]) and bool(before["chats"]) and bool(before["tasks"]),
               f"{len(before['projects'])} projects, {len(before['chats'])} chats, {len(before['tasks'])} tasks")
    try:
        taken = http(space.url + "/api/backup/run", {"label": "fresh user"}, timeout=BACKUP_ACTION_TIMEOUT_S)
        name = str(taken["archive"]["name"])
    except Exception as exc:
        report.add(s, "Back up now makes an archive", False, str(exc)[:300])
        return
    report.add(s, f"Back up now makes an archive ({name})", bool(name))

    # A new data folder, as on another machine: the archive is downloaded and
    # put where that folder's backups are kept (beside it, "<name>-backups").
    fresh = space.root / "restored data"
    fresh.mkdir()
    shelf = fresh.parent / f"{fresh.name}-backups"
    shelf.mkdir()
    archive = fetch_bytes(f"{space.url}/api/backup/{urllib.parse.quote(name)}/download")
    metadata = fetch_bytes(f"{space.url}/api/backup/{urllib.parse.quote(name)}/download?metadata=true")
    (shelf / f"{name}.tar.gz").write_bytes(archive)
    (shelf / f"{name}.json").write_bytes(metadata)
    report.add(s, f"the archive downloads ({len(archive) // 1024} KB)", len(archive) > 1024)
    try:
        http(space.url + "/api/setup/data-root", {"path": str(fresh)})
        done = http(space.url + f"/api/backup/{urllib.parse.quote(name)}/restore", {"confirm": name}, timeout=BACKUP_ACTION_TIMEOUT_S)
        report.add(s, "it restores into the new data folder", bool(done.get("restored")), json.dumps(done.get("restored"))[:300])
        health = get(space, "/api/health")
        report.add(s, "the server reads the new folder", health.get("data_root") == str(fresh), str(health.get("data_root")))
        # The views follow the files through a watcher.
        eventually(lambda: _contents(space) == before, 30)
        after = _contents(space)
        for what in ("projects", "chats", "tasks"):
            missing = [x for x in before[what] if x not in after[what]]
            extra = [x for x in after[what] if x not in before[what]]
            report.add(s, f"the {what} are the same ({len(before[what])})", not missing and not extra,
                       f"missing {missing[:5]}; not there before {extra[:5]}")
        report.add(s, "the data check finds nothing damaged", not get(space, "/api/health").get("load_errors"),
                   json.dumps(get(space, "/api/health").get("load_errors"))[:300])
    except Exception as exc:
        report.add(s, "it restores into the new data folder", False, _said(exc)[:300])
    finally:
        http(space.url + "/api/setup/data-root", {"path": str(space.data)})
    report.add(s, "the server is back on the data folder Setup chose", get(space, "/api/health").get("data_root") == str(space.data))


def server_report(space: Space, report: Report, code: str) -> None:
    """Monitor › Server › Download report: no chat text, no secrets, the
    home folder written as ~. `code` is the second project. A chat that holds a key and a marked sentence,
    a search for the sentence and a key in the server's environment
    (common.PLANTED_KEY) are planted first."""
    s = "report"
    words = "fresh-report-sentinel-91c3"
    in_chat = "sk-ant-api03-freshChatKey55d0b7e2"
    session = "f0e1d2c3-0000-4000-8000-000000000009"
    # In the second project: the first one's newest chat is the one the terminal stage resumes.
    folder = space.root / code
    fire_hook(space, {"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(folder),
                      "prompt": f"Keep this in mind: {words}. My key is {in_chat}."}, folder=folder)
    fire_hook(space, {"hook_event_name": "Stop", "session_id": session, "cwd": str(folder),
                      "last_assistant_message": f"Noted: {words}."}, folder=folder)
    chat = chatstore.folder(space.data, code, f"cc-{session[:8]}") / "chat.md"
    report.add(s, "the planted chat is recorded", chat.is_file() and words in chat.read_text(encoding="utf-8"), str(chat))
    try:
        get(space, f"/api/search?q={words}")
    except Exception:
        pass
    text = str(get(space, "/api/diagnostics/report"))
    report.add(s, f"the report downloads ({len(text) // 1024} KB)", "## Machine" in text and "## Data" in text and "## Server log" in text, text[:300])
    # The data folder a new install starts in is in the home folder
    # (~/.slightly-parallel): the report is read there too, then the server
    # goes back to the folder Setup chose.
    first = space.home / ".slightly-parallel"
    if first.is_dir():
        try:
            http(space.url + "/api/setup/data-root", {"path": str(first)})
            text += str(get(space, "/api/diagnostics/report"))
        finally:
            http(space.url + "/api/setup/data-root", {"path": str(space.data)})
    (space.root / "server-report.md").write_text(text, encoding="utf-8")
    report.add(s, "no chat text in it", words not in text and "Keep this in mind" not in text)
    leaked = [k for k in (PLANTED_KEY, in_chat) if k in text]
    report.add(s, "no secret in it: the key in the environment, the key in a chat", not leaked, ", ".join(leaked))
    home = str(space.home)
    report.add(s, "paths in the home folder start from ~", home not in text and ("~/" in text or "~\\" in text),
               f"{home} is written in full" if home in text else "no path starts from ~")


def disconnect_own(space: Space, report: Report) -> None:
    """Disconnect through the API, in a folder with the user's own files that
    Setup also writes: AGENTS.md, CLAUDE.md, a hook of their own and an MCP
    server of their own. Their text and hooks are kept; the folder is
    otherwise as it was before Setup."""
    s = "disconnect"
    code = "own"
    folder = space.root / "own files"
    (folder / ".claude").mkdir(parents=True)
    (folder / "README.md").write_text("# own\n\nA project that had its own agent files.\n", encoding="utf-8")
    (folder / "AGENTS.md").write_text("# Our agents\n\nRun the tests before every commit.\n", encoding="utf-8")
    (folder / "CLAUDE.md").write_text("# Notes for Claude\n\nKeep commits small.\n", encoding="utf-8")
    own_hooks = {
        "permissions": {"allow": ["Bash(ls:*)"]},
        "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo own-prompt-hook"}]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo own-tool-hook"}]}],
        },
    }
    (folder / ".claude" / "settings.local.json").write_text(json.dumps(own_hooks, indent=2) + "\n", encoding="utf-8")
    (folder / ".mcp.json").write_text(json.dumps({"mcpServers": {"own": {"command": "own-mcp"}}}, indent=2) + "\n", encoding="utf-8")
    env = space.env()
    for args in (["git", "init", "-q"], ["git", "config", "user.name", "Fresh User"], ["git", "config", "user.email", "fresh@example.com"],
                 ["git", "add", "-A"], ["git", "commit", "-qm", "first commit"]):
        sh(args, folder, env)

    def files() -> dict[str, bytes]:
        return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*"))
                if p.is_file() and ".git" not in p.relative_to(folder).parts}

    was = files()
    try:
        http(space.url + "/api/setup/integrate", {"project_code": code, "project_dir": str(folder)})
    except Exception as exc:
        report.add(s, "a folder with its own agent files is integrated", False, str(exc)[:300])
        return
    settings = json.loads((folder / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    commands = json.dumps(settings.get("hooks", {}))
    agents_md = (folder / "AGENTS.md").read_text(encoding="utf-8")
    report.add(s, "a folder with its own agent files is integrated: ours added beside theirs",
               "own-prompt-hook" in commands and "own-tool-hook" in commands and "claude-code-capture" in commands
               and "Run the tests before every commit." in agents_md and "slightly-parallel:begin" in agents_md
               and '"own"' in (folder / ".mcp.json").read_text(encoding="utf-8"), commands[:300])

    row = next((i for i in get(space, "/api/setup/info").get("integrations", []) if i.get("project") == code), {})
    try:
        gone = http(space.url + "/api/setup/forget", {"project_code": code, "path": row.get("path") or str(folder)})
    except Exception as exc:
        report.add(s, "Disconnect through the API", False, str(exc)[:300])
        return
    report.add(s, "Disconnect through the API", gone.get("forgotten") == code, json.dumps(gone)[:300])
    now = files()
    changed = sorted(k for k in set(was) | set(now) if was.get(k) != now.get(k))
    report.add(s, "their own hooks, AGENTS.md and CLAUDE.md text and MCP server are kept, byte for byte",
               not changed, "; ".join(f"{k}: {'gone' if k not in now else 'new' if k not in was else now[k].decode('utf-8', 'replace')[:200]}"
                                      for k in changed))
    status = sh(["git", "status", "--porcelain", "--untracked-files=all"], folder, env).stdout.strip()
    report.add(s, "git sees the folder as it was before Setup", not status, status[:300])


# ---------------------------------------------------- stopping and starting again

def restart(space: Space, report: Report, proc: subprocess.Popen | None, codes: list[str]) -> subprocess.Popen | None:
    """Stop the server and start it the same way: everything is still there."""
    s = "restart"
    before = get(space, "/api/health")
    stop(proc)
    time.sleep(1)
    start_at = time.time()
    proc = start(space, run_sh("--prod"), "server-2.log")
    up = wait_for(space, "/api/health", 600, alive=lambda: proc.poll() is None)
    took = round(time.time() - start_at)
    report.notes["second_boot_seconds"] = took
    if not report.add(s, f"./run.sh --prod starts again ({took} s)", up, (space.root / "server-2.log").read_text(encoding="utf-8", errors="replace")[-500:]):
        return None
    after = get(space, "/api/health")
    report.add(s, "it opens the data folder Setup chose, not the first one", after.get("data_root") == str(space.data), str(after.get("data_root")))
    report.add(s, "the projects and the agents are all there",
               after.get("projects") == before.get("projects") and after.get("agents") == before.get("agents"),
               f"before {before.get('projects')}/{before.get('agents')}, after {after.get('projects')}/{after.get('agents')}")
    have = {cast(str, p.get("code")) for p in rows(get(space, "/api/snapshot"), "projects")}
    report.add(s, "each project is still in the app", set(codes) <= have, f"{sorted(have)}")
    report.add(s, "the second start changed no file of the repository", not sh(["git", "status", "--porcelain"], space.clone).stdout.strip())
    return proc


def background(space: Space, report: Report, proc: subprocess.Popen | None) -> None:
    """`sp up`, `status`, `down`: the way to keep it running. Leaves the server stopped."""
    s = "background"
    stop(proc)
    time.sleep(1)
    env = space.env()
    up = sh(sp_sh("up"), space.clone, env, timeout=FRESH_START_TIMEOUT_S)
    report.add(s, "sp up starts it and says healthy", up.returncode == 0 and "healthy" in up.stdout, (up.stdout + up.stderr)[-400:])
    status = sh(sp_sh("status"), space.clone, env)
    report.add(s, "sp status says running and healthy", status.returncode == 0 and "running" in status.stdout and "healthy" in status.stdout, status.stdout[-300:])
    report.add(s, "the app answers", wait_for(space, "/api/health", 5))
    again = sh(sp_sh("up"), space.clone, env)
    report.add(s, "a second sp up refuses, and says why", again.returncode != 0 and "already running" in (again.stdout + again.stderr), (again.stdout + again.stderr)[-300:])
    if up.returncode == 0:
        restarted = sh(sp_sh("restart"), space.clone, env, timeout=FRESH_START_TIMEOUT_S)
        report.add(s, "sp restart stops and starts the background server",
                   restarted.returncode == 0 and "stopped" in restarted.stdout and "healthy" in restarted.stdout,
                   (restarted.stdout + restarted.stderr)[-400:])
        report.add(s, "the restarted server answers", wait_for(space, "/api/health", 5))
    down = sh(sp_sh("down"), space.clone, env)
    report.add(s, "sp down stops it", down.returncode == 0 and "stopped" in down.stdout, (down.stdout + down.stderr)[-300:])
    report.add(s, "nothing answers on the port afterwards", not wait_for(space, "/api/health", 3))
    status = sh(sp_sh("status"), space.clone, env)
    report.add(s, "sp status fails when nothing runs", status.returncode != 0, status.stdout[-200:])


def dev(space: Space, report: Report, code: str) -> None:
    """`./run.sh` with no flag: the backend and the hot-reload UI. Expects the port free; leaves it free."""
    from common import free_port
    s = "dev"
    vite = free_port()
    proc = start(space, run_sh(), "server-dev.log", {"VITE_PORT": str(vite)})
    try:
        up = wait_for(space, "/api/health", 600, alive=lambda: proc.poll() is None)
        if not report.add(s, "./run.sh starts the backend", up, (space.root / "server-dev.log").read_text(encoding="utf-8", errors="replace")[-500:]):
            return
        page = ""
        for _ in range(60):
            try:
                page = str(http(f"http://127.0.0.1:{vite}/", timeout=VITE_PROBE_TIMEOUT_S))
                break
            except Exception:
                time.sleep(1)
        report.add(s, "the hot-reload UI answers on its port", "/@vite/client" in page or "/src/main" in page, page[:200] or "no answer")
        playwright(space, report, s, "the app works through the hot-reload UI", ["--config", "playwright.fresh.config.ts", "dev.spec.ts"],
                   {"SP_E2E_URL": f"http://127.0.0.1:{vite}", "FRESH_CODE": code})
    finally:
        stop(proc)
        time.sleep(1)


# ------------------------------------------------------------ when things are wrong

def path_without(space: Space, *missing: str) -> str:
    """A PATH that has everything this machine has, except the named programs."""
    if WINDOWS:
        # Links need rights a user may not have: leave out every folder that holds one of them.
        exts = [e.lower() for e in os.environ.get("PATHEXT", ".EXE;.CMD;.BAT").split(";") if e] + [""]
        return os.pathsep.join(f for f in os.environ.get("PATH", "").split(os.pathsep)
                               if f and not any((Path(f) / (m + e)).is_file() for m in missing for e in exts))
    shim = space.root / ("path-without-" + "-".join(missing))
    if not shim.is_dir():
        shim.mkdir()
        for folder in os.environ.get("PATH", "").split(os.pathsep):
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                target, link = Path(folder) / name, shim / name
                if name in missing or link.exists() or link.is_symlink() or not os.access(target, os.X_OK) or target.is_dir():
                    continue
                try:
                    link.symlink_to(target)
                except OSError:
                    pass
    return str(shim)


def failures(space: Space, report: Report, running_port: bool) -> None:
    """What a new user can get wrong, or lack: each must end in words that
    say what to do, not in a stack trace or a silent wrong state."""
    from common import free_port
    import urllib.error
    s = "failures"
    env = space.env()

    def launcher(extra: dict[str, str], *args: str) -> tuple[int, str, float]:
        start_at = time.time()
        try:
            p = sh(run_sh(*args), space.clone, {**env, **extra}, timeout=DIAGNOSTIC_COMMAND_TIMEOUT_S)
            return p.returncode, (p.stdout + p.stderr).strip(), time.time() - start_at
        except subprocess.TimeoutExpired as exc:
            return -1, f"still running after 90 s: {str(exc.stdout or '')[-200:]}", 90.0

    def plain(code: int, out: str, took: float, *words: str) -> tuple[bool, str]:
        ok = code not in (0, -1) and took < 30 and all(w in out for w in words) and "Traceback" not in out
        return ok, f"exit {code} after {round(took)} s: {out[-400:]}"

    if running_port:
        report.add(s, "a start on a port in use says so, with the way out", *plain(*launcher({}, "--prod"), "already in use", "SP_PORT"))
    other = str(free_port())
    no_node = {"PATH": path_without(space, "node", "npm", "npx", "corepack"), "SP_PORT": other, "PORT": other}
    if (space.clone / "frontend" / "dist" / "index.html").is_file():
        # A release ships the UI built: a start with no Node serves it. Its
        # own data folder (the default one in the test's home): the running
        # server holds the one .env names, and a second server there stops.
        log = open(space.root / "server-no-node.log", "w", encoding="utf-8")
        dotenv, aside = space.clone / ".env", space.clone / ".env.aside"
        if dotenv.is_file():
            dotenv.rename(aside)
        try:
            proc = subprocess.Popen(run_sh("--prod"), cwd=space.clone, env={**env, **no_node}, stdout=log, stderr=subprocess.STDOUT, **SPAWN)
            up = wait_for(Space(space.root, int(other)), "/api/health", 60, alive=lambda: proc.poll() is None)
            stop(proc)
        finally:
            if aside.is_file():
                aside.rename(dotenv)
        out = (space.root / "server-no-node.log").read_text(encoding="utf-8", errors="replace")
        report.add(s, "a start with no Node serves the UI the release ships", up and "frontend/dist" in out.replace("\\", "/"), out[-400:])
    else:
        report.add(s, "a start with no Node says to install it", *plain(*launcher(no_node, "--prod"), "not found", "Node"))

    # A second server of the same clone, on a machine with no tmux, with a
    # data folder and a project whose names have spaces and non-Latin letters.
    odd_data = space.root / "данные и пробел"
    odd_project = space.root / "мой проект (2)"
    odd_data.mkdir(exist_ok=True)
    odd_project.mkdir(exist_ok=True)
    (odd_project / "заметки.md").write_text("# заметки\n", encoding="utf-8")
    port = free_port()
    second = Space(space.root, port)
    saved_env = (space.clone / ".env").read_text(encoding="utf-8") if (space.clone / ".env").is_file() else None
    py = venv_python(space.clone)
    log = open(space.root / "server-odd.log", "w", encoding="utf-8")
    proc = subprocess.Popen([str(py), "-m", "backend.server"], cwd=space.clone / "backend", stdout=log, stderr=subprocess.STDOUT,
                            **SPAWN,
                            env={**env, "PATH": path_without(space, "tmux"), "SP_PORT": str(port), "PORT": str(port),
                                 "HOST": "127.0.0.1", "SP_DATA_ROOT": str(odd_data)})
    try:
        up = wait_for(second, "/api/health", 60, alive=lambda: proc.poll() is None)
        if not report.add(s, "the server starts on a data folder with spaces and non-Latin letters", up,
                          (space.root / "server-odd.log").read_text(encoding="utf-8", errors="replace")[-400:]):
            return

        def refused(path: str, body: dict) -> tuple[bool, str]:
            """True when the server said no, in words."""
            try:
                got = http(second.url + path, body)
                return False, f"accepted: {json.dumps(got)[:200]}"
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", "replace")
                return 400 <= exc.code < 500 and len(text) > 20, f"{exc.code}: {text[:200]}"

        # Without tmux the terminal still works, and says what it is.
        http(second.url + "/api/settings", {"values": {"terminal.enabled": True}})
        state = get(second, "/api/terminal/state")
        report.add(s, "with no tmux the terminal says so", state.get("enabled") is True and not state.get("tmux"), json.dumps(state)[:200])
        # Every system opens one: a plain terminal (Windows: a ConPTY, pywinpty).
        try:
            shell = http(second.url + "/api/terminal/sessions", {"kind": "shell"}).get("session", {})
        except Exception as exc:
            shell = {"error": str(exc)}
        report.add(s, "and still opens a shell", shell.get("backend") == "plain", json.dumps(shell)[:200])

        # Setup, given wrong things.
        report.add(s, "Setup refuses a project folder that does not exist", *refused("/api/setup/integrate", {"project_code": "x", "project_dir": str(space.root / "nowhere")}))
        report.add(s, "Setup refuses a relative folder", *refused("/api/setup/integrate", {"project_code": "x", "project_dir": "some/folder"}))
        report.add(s, "Setup refuses a file given as the folder", *refused("/api/setup/integrate", {"project_code": "x", "project_dir": str(odd_project / "заметки.md")}))
        report.add(s, "Setup refuses a project code with spaces or capitals", *refused("/api/setup/integrate", {"project_code": "My App", "project_dir": str(odd_project)}))
        report.add(s, "Setup refuses a data folder that does not exist", *refused("/api/setup/data-root", {"path": str(space.root / "no-such-data")}))
        if WINDOWS:
            # A folder's mode does not stop a write on Windows; this one is checked on Linux and macOS.
            report.notes["unwritable_data_folder"] = "not checked on Windows"
        else:
            locked = space.root / "locked"
            locked.mkdir(exist_ok=True)
            locked.chmod(0o555)
            report.add(s, "Setup refuses a data folder it cannot write to", *refused("/api/setup/data-root", {"path": str(locked)}))
            locked.chmod(0o755)

        # The odd names, all the way through: integrate, the hook, the MCP server.
        try:
            http(second.url + "/api/setup/integrate", {"project_code": "odd", "project_dir": str(odd_project)})
            integrated = True
        except Exception as exc:
            integrated = False
            print(f"      {exc}", flush=True)
        if report.add(s, "a project in a folder with spaces and non-Latin letters is integrated", integrated):
            session = "0dd00000-0000-4000-8000-000000000003"
            asked = "Проверка: прочитай заметки."
            fired = fire_hook(space, {"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(odd_project), "prompt": asked}, folder=odd_project)
            chat = chatstore.folder(odd_data, "odd", f"cc-{session[:8]}") / "chat.md"
            report.add(s, "its hook captures a message in another alphabet", fired.returncode == 0 and chat.is_file() and asked in chat.read_text(encoding="utf-8"),
                       (fired.stderr or fired.stdout)[-300:])
            try:
                entry = json.loads((odd_project / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["slightly-parallel"]
                text = "".join(json.dumps(m) + "\n" for m in [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fresh-user", "version": "1"}}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "write_entry", "arguments": {
                        "lens": "decision", "fields": {"decision": "Заметки остаются в одном файле.", "why": "Проверка записи.", "weight": "minor"}}}},
                ])
                p = subprocess.run([entry["command"], *entry["args"]], cwd=odd_project, env={**env, **entry.get("env", {})}, input=text,
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=WINDOW_PROBE_TIMEOUT_S)
                wrote = '"isError": false' in p.stdout or '"isError":false' in p.stdout
                detail = (p.stdout + p.stderr)[-300:]
            except Exception as exc:
                wrote, detail = False, str(exc)
            report.add(s, "its MCP server writes an entry in another alphabet", wrote, detail)
            got = rows(get(second, "/api/decisions?project=odd"), "decisions")
            report.add(s, "the entry reads back as written", any("Заметки остаются" in str(d.get("decision_text")) for d in got), json.dumps(got, ensure_ascii=False)[:200])
    finally:
        stop(proc)
        # The second server shares the clone: put its .env back as Setup left it.
        if saved_env is not None:
            (space.clone / ".env").write_text(saved_env, encoding="utf-8")


# ------------------------------------------------------------------- volume

def volume(space: Space, report: Report, tasks_n: int = 400, turns_n: int = 1500) -> None:
    """A month of work on three projects (the demo builder), then one very
    long chat and hundreds of tasks on top: the pages still open, the server
    still answers quickly, and a write does not get slower as the data grows."""
    from common import free_port
    s = "volume"
    env = space.env()
    py = venv_python(space.clone)
    target = space.root / "month"
    # The demo builder is a developer's tool: it needs the development packages.
    dev = sh([str(py), "-m", "pip", "install", "-q", "-r", str(space.clone / "backend" / "requirements-dev.txt")], space.clone, env, timeout=DEV_DEPENDENCY_INSTALL_TIMEOUT_S)
    if not report.add(s, "the development packages install in the fresh environment", dev.returncode == 0, (dev.stdout + dev.stderr)[-400:]):
        return
    start_at = time.time()
    built = sh([str(py), str(space.clone / "scripts" / "demo" / "build_demo.py"), str(target), "--force"], space.clone, env, timeout=DEMO_BUILD_TIMEOUT_S)
    if not report.add(s, f"a month of work is built ({round(time.time() - start_at)} s)", built.returncode == 0, (built.stdout + built.stderr)[-400:]):
        return
    data = target / "data"

    # One chat far longer than any in the month, written by the capture hook's own code.
    long_session = "10ng0000-0000-4000-8000-000000000004"
    writer = (
        "import sys; sys.path.insert(0, sys.argv[1]);\n"
        "from capture import TurnCapture\n"
        "cap = TurnCapture(sys.argv[2], 'shopfront', 'cc-' + sys.argv[3][:8])\n"
        "cap.note_origin('claude-code', sys.argv[3], sys.argv[4])\n"
        "for i in range(int(sys.argv[5])):\n"
        "    cap.full_turn(f'Step {i}: look at the order list again and say what changed. ' + 'detail ' * 40,\n"
        "                  f'Step {i}: the order list has a new column. ' + 'explanation ' * 120)\n"
    )
    wrote = sh([str(py), "-c", writer, str(space.clone / "scripts" / "hooks"), str(data), long_session,
                str(target / "repos" / "shopfront"), str(turns_n)], space.clone, env, timeout=DEMO_STRETCH_TIMEOUT_S)
    chat = chatstore.folder(data, "shopfront", f"cc-{long_session[:8]}") / "chat.md"
    size = chat.stat().st_size if chat.is_file() else 0
    report.add(s, f"a chat of {turns_n} turns is captured ({size // 1024} KB)", wrote.returncode == 0 and size > 500_000, (wrote.stderr or wrote.stdout)[-400:])

    port = free_port()
    big = Space(space.root, port)
    log = open(space.root / "server-volume.log", "w", encoding="utf-8")
    start_at = time.time()
    proc = subprocess.Popen([str(py), "-m", "backend.server"], cwd=space.clone / "backend", stdout=log, stderr=subprocess.STDOUT,
                            **SPAWN,
                            env={**env, "SP_PORT": str(port), "PORT": str(port), "HOST": "127.0.0.1",
                                 "SP_DATA_ROOT": str(data), "SP_SANDBOX": "1"})
    try:
        up = wait_for(big, "/api/health", 120, alive=lambda: proc.poll() is None)
        took = time.time() - start_at
        report.notes["volume_start_seconds"] = round(took, 1)
        if not report.add(s, f"the server starts on it ({took:.1f} s)", up and took < 30,
                          (space.root / "server-volume.log").read_text(encoding="utf-8", errors="replace")[-400:]):
            return

        # Hundreds of tasks through the API: the last writes are as quick as the first.
        times: list[float] = []
        for i in range(tasks_n):
            t0 = time.time()
            http(big.url + "/api/tasks", {"project": "shopfront", "title": f"Volume task {i}: check order {i}", "status": "todo", "actor": "operator"})
            times.append(time.time() - t0)
        first, last = sum(times[:30]) / 30, sum(times[-30:]) / 30
        report.notes["volume_task_write_ms"] = {"first_30": round(first * 1000), "last_30": round(last * 1000)}
        report.add(s, f"{tasks_n} tasks are written (a write: {first * 1000:.0f} ms at first, {last * 1000:.0f} ms at the end)", True)
        report.add(s, "a write stays under a second", last < 1.0, f"{last * 1000:.0f} ms")
        report.add(s, "a write does not get three times slower as the tasks grow", last < max(0.15, first * 3), f"{first * 1000:.0f} ms → {last * 1000:.0f} ms", soft=True)

        health = get(big, "/api/health")
        report.notes["volume"] = {"projects": health.get("projects"), "agents": health.get("agents"), "tasks": tasks_n + 75, "long_chat_kb": size // 1024}
        agent = f"cc-{long_session[:8]}"
        reads = {
            "the overview": "/api/snapshot",
            "the board's tasks": "/api/tasks?project=shopfront&limit=2000",
            "the project": "/api/project/shopfront",
            "the long chat": f"/api/chat/{agent}",
            "the long chat's agent": f"/api/agent/{agent}",
            "the statistics": "/api/stats/tasks",
            "the search": "/api/search?q=order",
            "the calendar": "/api/calendar?project=shopfront&from=2026-09-01&to=2026-09-30",
            "the time entries": "/api/time-entries?limit=5000",
        }
        slow: dict[str, int] = {}
        for name, path in reads.items():
            best = 99.0
            failed = ""
            for _ in range(3):
                t0 = time.time()
                try:
                    http(big.url + path, timeout=DEMO_PAGE_REQUEST_TIMEOUT_S)
                except Exception as exc:
                    failed = str(exc)
                best = min(best, time.time() - t0)
            slow[name] = round(best * 1000)
            report.add(s, f"{name} answers in {best * 1000:.0f} ms", not failed and best < 2.0, failed or f"{best * 1000:.0f} ms")
        report.notes["volume_read_ms"] = slow

        playwright(big, report, s, "every page opens on a month of data", [PAGE_WALK_SPEC])
        playwright(big, report, s, "the heavy pages show their content in time", ["--config", "playwright.fresh.config.ts", "volume.spec.ts"],
                   {"FRESH_AGENT": agent, "FRESH_CODE": "shopfront"})
    finally:
        stop(proc)


# ------------------------------------------------------------------ upgrade

def upgrade_git(repo: Path, *args: str) -> str:
    result = sh(["git", *args], repo)
    result.check_returncode()
    return result.stdout.strip()


def upgrade_base(source: Path) -> str:
    head = upgrade_git(source, "rev-parse", "HEAD")
    if upgrade_git(source, "ls-files", "--", "frontend/dist/index.html"):
        refs = upgrade_git(source, "-c", "versionsort.suffix=-", "ls-remote", "--refs",
                           "--sort=-version:refname", "origin", "refs/tags/v*")
        for row in refs.splitlines():
            tag_object, ref = row.split()
            if not re.fullmatch(r"refs/tags/v\d+\.\d+\.\d+(?:-[\w.-]+)?", ref):
                continue
            upgrade_git(source, "fetch", "--no-tags", "origin", ref)
            if upgrade_git(source, "rev-parse", "FETCH_HEAD") != tag_object:
                raise ValueError("the published release tag changed during fetch")
            commit = upgrade_git(source, "rev-parse", "FETCH_HEAD^{commit}")
            if commit != head:
                return commit
        raise ValueError("no distinct public release tag to upgrade from")
    tags = upgrade_git(source, "tag", "--list", "v*", "--sort=-creatordate").split()
    for tag in tags:
        commit = upgrade_git(source, "rev-parse", tag + "^{commit}")
        if commit != head and sh(["git", "merge-base", "--is-ancestor", commit, head], source).returncode == 0:
            return commit
    return "" if tags else "HEAD~5"


def upgrade_remote(source: Path, remote: Path, base: str) -> tuple[str, str, str]:
    """Stage the candidate as a fast-forward release in a disposable bare repository."""
    candidate = upgrade_git(source, "rev-parse", "HEAD")
    previous = upgrade_git(source, "rev-parse", "--verify", base + "^{commit}")
    upgrade_git(remote.parent, "init", "--bare", str(remote))
    upgrade_git(remote, "fetch", "--no-tags", str(source), previous, candidate)
    tree = upgrade_git(remote, "rev-parse", candidate + "^{tree}")
    target = candidate
    ancestry = sh(["git", "merge-base", "--is-ancestor", previous, candidate], remote)
    if ancestry.returncode == 1:
        target = upgrade_git(remote, "-c", "user.name=Upgrade test", "-c", "user.email=test@example.invalid",
                             "commit-tree", tree, "-p", previous, "-m", "Install the candidate release tree")
    else:
        ancestry.check_returncode()
    upgrade_git(remote, "update-ref", "refs/heads/main", target)
    upgrade_git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    return previous, target, tree


def upgrade(space: Space, report: Report, source: Path, base: str, boot_seconds: int) -> None:
    """Someone installed an earlier commit and used it; now they `git pull`.
    Their data, their project and their chat are all still there."""
    from common import free_port
    s = "upgrade"
    old = Space(space.root / "upgrade", free_port())
    old.root.mkdir()
    old.home.mkdir()
    env = {**old.env(), "HOME": str(space.home)}
    release = old.root / "release.git"
    previous, head, tree = upgrade_remote(source, release, base)
    upgrade_git(old.root, "clone", "--quiet", "--no-hardlinks", str(release), str(old.clone))
    upgrade_git(old.clone, "reset", "--hard", "--quiet", previous)
    was = upgrade_git(old.clone, "rev-parse", "HEAD")
    if not report.add(s, f"the earlier release is installed ({was[:12]})", was == previous and was != head):
        return
    report.notes["upgrade"] = f"{was} → {head}, candidate tree {tree}"

    def boot(log_name: str) -> subprocess.Popen | None:
        log = open(old.root / log_name, "w", encoding="utf-8")
        proc = subprocess.Popen(run_sh("--prod"), cwd=old.clone, env=env, stdout=log, stderr=subprocess.STDOUT, **SPAWN)
        if wait_for(old, "/api/health", boot_seconds, alive=lambda: proc.poll() is None):
            return proc
        stop(proc)
        return None

    proc = boot("server-old.log")
    if not report.add(s, "the earlier commit starts", proc is not None, (old.root / "server-old.log").read_text(encoding="utf-8", errors="replace")[-400:]):
        return
    try:
        old.data.mkdir()
        old.sample.mkdir()
        (old.sample / "app.py").write_text("print('hello')\n", encoding="utf-8")
        http(old.url + "/api/setup/data-root", {"path": str(old.data)})
        http(old.url + "/api/setup/integrate", {"project_code": "kept", "project_dir": str(old.sample)})
        session = "0ead0000-0000-4000-8000-000000000005"
        fire_hook(old, {"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(old.sample), "prompt": "Before the upgrade: say hello."}, folder=old.sample)
        fire_hook(old, {"hook_event_name": "Stop", "session_id": session, "cwd": str(old.sample), "last_assistant_message": "Hello, before the upgrade."}, folder=old.sample)
        task = http(old.url + "/api/tasks", {"project": "kept", "title": "A task made before the upgrade", "status": "todo", "actor": "operator"})
        before = eventually(lambda: get(old, "/api/health") if get(old, "/api/health").get("agents") else None, 20) or get(old, "/api/health")
        report.add(s, "it is set up and used: a project, a chat, a task", before.get("agents", 0) >= 1 and bool(task), json.dumps(before)[:200])
    finally:
        stop(proc)
        time.sleep(1)

    dirty = sh(["git", "status", "--porcelain"], old.clone).stdout.strip()
    report.add(s, "using it changed no file of the repository", not dirty, dirty[:300])
    pulled = sh(["git", "pull", "--ff-only", "--quiet"], old.clone, env)
    now = upgrade_git(old.clone, "rev-parse", "HEAD")
    installed_tree = upgrade_git(old.clone, "rev-parse", "HEAD^{tree}")
    if not report.add(s, f"git pull brings the newest commit ({now})", pulled.returncode == 0 and now == head and installed_tree == tree, (pulled.stdout + pulled.stderr)[-400:]):
        return

    proc = boot("server-new.log")
    if not report.add(s, "the new commit starts on the old install", proc is not None, (old.root / "server-new.log").read_text(encoding="utf-8", errors="replace")[-600:]):
        return
    try:
        after = get(old, "/api/health")
        report.add(s, "it opens the same data folder", after.get("data_root") == str(old.data), str(after.get("data_root")))
        report.add(s, "the project and the chat are there", after.get("projects") == before.get("projects") and after.get("agents") == before.get("agents"),
                   f"before {before.get('projects')}/{before.get('agents')}, after {after.get('projects')}/{after.get('agents')}")
        tasks = rows(get(old, "/api/tasks?project=kept"), "tasks")
        report.add(s, "the task is there", any("before the upgrade" in str(t.get("title")) for t in tasks))
        chat = chatstore.folder(old.data, "kept", f"cc-{session[:8]}") / "chat.md"
        report.add(s, "the chat reads as it was", chat.is_file() and "Hello, before the upgrade." in chat.read_text(encoding="utf-8"))
        info = get(old, "/api/setup/info")
        mine = [i for i in info.get("integrations", []) if i.get("project") == "kept"]
        report.add(s, "the project is still integrated; Setup says whether its files need a refresh",
                   bool(mine) and mine[0].get("status") in ("fresh", "stale"), json.dumps(mine)[:200])
        fired = fire_hook(old, {"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(old.sample), "prompt": "After the upgrade: still here."}, folder=old.sample)
        report.add(s, "the old project's hook still captures", fired.returncode == 0 and "After the upgrade" in chat.read_text(encoding="utf-8"), (fired.stderr or fired.stdout)[-300:])
        playwright(old, report, s, "every page opens after the upgrade", [PAGE_WALK_SPEC])
        # The new release's own parts reach an old install: the built-in
        # skills in the home folder, a refreshed integration, and #sp.
        skills = space.home / ".claude" / "skills"
        got = eventually(lambda: (skills / "sp-checkup" / "SKILL.md").is_file(), 20)
        report.add(s, "the new built-in skills are installed in the home folder", bool(got),
                   ", ".join(sorted(p.name for p in skills.iterdir())) if skills.is_dir() else "no skills folder")
        # The new server hands its own pages a cookie of its own: the old one's,
        # kept for this address, is not it.
        import common
        common._COOKIES.pop("/".join(old.url.split("/")[:3]), None)
        http(old.url + "/api/setup/integrate", {"project_code": "kept", "project_dir": str(old.sample)})
        info = get(old, "/api/setup/info")
        mine = [i for i in info.get("integrations", []) if i.get("project") == "kept"]
        report.add(s, "integrating again makes the project's files current", bool(mine) and mine[0].get("status") == "fresh", json.dumps(mine)[:200])
        check = get(old, "/api/checkup?" + urllib.parse.urlencode({"cwd": str(old.sample)}))
        by = {f.get("id"): f for f in check.get("findings", [])}
        report.add(s, "#sp after the upgrade: the folder, the contract and the hooks are fine",
                   all(by.get(k, {}).get("status") == "ok" for k in ("folder", "contract", "hooks")),
                   json.dumps({k: by.get(k, {}).get("title") for k in ("folder", "contract", "hooks")})[:300])
        membership_after_upgrade(old, report, s, session, chat)
    finally:
        stop(proc)


def membership_after_upgrade(old: Space, report: Report, s: str, session: str, chat: Path) -> None:
    """An install from before the membership ledger (tk_d1d25a4d step 2): the
    chat joins a second project through the API, is listed there, and its
    next hook turn lands in the folder it always had."""
    import urllib.error
    agent = f"cc-{session[:8]}"
    report.add(s, "the upgraded install starts with no membership ledger", not (old.data / "agent_memberships.csv").exists())
    second = old.root / "second-app"
    second.mkdir(exist_ok=True)
    (second / "app.py").write_text("print('two')\n", encoding="utf-8")
    http(old.url + "/api/setup/integrate", {"project_code": "second", "project_dir": str(second)})
    other = "0eae0000-0000-4000-8000-000000000006"  # its own agent id (cc-0eae0000)
    fire_hook(old, {"hook_event_name": "UserPromptSubmit", "session_id": other, "cwd": str(second), "prompt": "The second project's own chat."}, folder=second)
    fire_hook(old, {"hook_event_name": "Stop", "session_id": other, "cwd": str(second), "last_assistant_message": "Its own reply."}, folder=second)
    try:
        joined = http(old.url + f"/api/agents/{agent}/membership", {"op": "join", "project": "second"})
    except urllib.error.HTTPError as exc:
        joined = {"error": exc.code, "detail": exc.read().decode("utf-8", "replace")[:300]}
    report.add(s, "a join through the API makes the chat a member of a second project",
               isinstance(joined, dict) and joined.get("members") == ["kept", "second"], json.dumps(joined)[:300])
    listed = eventually(lambda: [r for r in rows(get(old, "/api/sessions?project=second"), "sessions")
                                 if r.get("agent_id") == agent] or None, 20) or []
    report.add(s, "the chat is listed in the second project, filed under its own",
               bool(listed) and all(r.get("project") == "kept" and r.get("projects") == "kept,second" for r in listed),
               json.dumps(listed)[:300])
    fired = fire_hook(old, {"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(old.sample), "prompt": "After the join: filed where it was."}, folder=old.sample)
    report.add(s, "a hook turn after the join lands where it did before",
               fired.returncode == 0 and "After the join" in chat.read_text(encoding="utf-8")
               and not chatstore.folder(old.data, "second", agent).exists(), (fired.stderr or fired.stdout)[-300:])
    routing_after_upgrade(old, report, s, session, agent, second)


def _says(out: str | None, text: str) -> bool:
    """The hook's notice holds ``text``, printed as is or inside JSON."""
    out = out or ""
    return text in out or json.dumps(text)[1:-1] in out


def _mcp_post(url: str, body: dict) -> tuple[int, Any]:
    """A write as the MCP translator sends it (the agent stamped, the mark set)."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-SP-Via": "mcp"})
    try:
        with urllib.request.urlopen(req, timeout=API_REQUEST_TIMEOUT_S) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def routing_after_upgrade(old: Space, report: Report, s: str, session: str, agent: str, second: Path) -> None:
    """tk_d1d25a4d step 3 (note nt_258a7ed7 §8): the joined chat's task goes to
    the member project, its `Task:` commit is the task's, the hook notice
    names where the task went, and #done closes it."""
    said = fire_hook(old, {"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(old.sample),
                           "prompt": "#task {second} check the second app"}, folder=old.sample)
    report.add(s, "the hook's notice names the member project the braces name",
               said.returncode == 0 and _says(said.stdout, "→ second"), (said.stdout or said.stderr)[-400:])
    status, made = _mcp_post(old.url + "/api/tasks", {"agent_id": agent, "project": "second",
                                                      "title": "Check the second app", "tags": "ag_bug"})
    tid = str(((made or {}).get("metadata") or {}).get("id") or "")
    report.add(s, "the agent's task goes to the member project",
               status == 201 and bool(tid) and made["metadata"].get("project") == "second", json.dumps(made)[:300])
    status, refused = _mcp_post(old.url + "/api/tasks", {"agent_id": agent, "project": "nowhere",
                                                         "title": "x", "tags": "ag_bug"})
    report.add(s, "a project the chat is not in is refused in one line", status == 403, json.dumps(refused)[:300])
    fire_hook(old, {"hook_event_name": "Stop", "session_id": session, "cwd": str(old.sample),
                    "last_assistant_message": f"Filed {tid} → second."}, folder=old.sample)
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    sh(["git", "init", "-q", "-b", "main"], second, env)
    sh(["git", "add", "app.py"], second, env)
    sh(["git", "commit", "-q", "-m", f"check the second app\n\nTask: {tid}\nAgent: {agent}"], second, env)
    work = eventually(lambda: [c for c in rows(get(old, f"/api/tasks/{tid}/work").get("work") or {}, "commit_list")
                               if c.get("how") == "signed"] or None, 20) or []
    report.add(s, "its Task: commit in the member project's repository is the task's", bool(work), json.dumps(work)[:300])
    told = fire_hook(old, {"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(old.sample),
                           "prompt": f"#done {tid}"}, folder=old.sample)
    report.add(s, "the next notice says where the task went",
               _says(told.stdout, f"{tid} → second"), (told.stdout or told.stderr)[-400:])
    fire_hook(old, {"hook_event_name": "Stop", "session_id": session, "cwd": str(old.sample),
                    "last_assistant_message": "Closed."}, folder=old.sample)
    done = eventually(lambda: [t for t in rows(get(old, f"/api/done-tags?agent_id={agent}"), "tasks")
                               if t.get("id") == tid and t.get("result") == "moved"] or None, 20) or []
    report.add(s, "#done with its id closes the task in the member project", bool(done), json.dumps(done)[:300])


def screens(space: Space, report: Report, moment: str, routes: list[str], out: Path) -> None:
    """Pictures of what a person sees at this moment, for a human to look at."""
    out.mkdir(parents=True, exist_ok=True)
    playwright(space, report, "screens", f"pictures: {moment} ({len(routes)} pages)", ["--config", "playwright.fresh.config.ts", "screens.spec.ts"],
               {"FRESH_SHOTS": str(out), "FRESH_MOMENT": moment, "FRESH_ROUTES": "\n".join(routes)})


def stray(space: Space) -> list[int]:
    """Processes started from the test's folder that outlived it: a tool's
    background server (Codex's app-server daemon) among them."""
    if WINDOWS:
        return []
    got = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True).stdout
    return [int(line.split(None, 1)[0]) for line in got.splitlines()
            if str(space.root) in line and int(line.split(None, 1)[0]) != os.getpid()]


def cleanup(space: Space, keep: bool) -> None:
    """Logins first, always; the rest unless the run asked to keep it."""
    for pid in stray(space):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    for rel in (".claude/.credentials.json", ".claude.json", ".codex/auth.json", ".local/share/opencode/auth.json"):
        try:
            (space.home / rel).unlink()
        except OSError:
            pass
    if not keep:
        shutil.rmtree(space.root, ignore_errors=True)
