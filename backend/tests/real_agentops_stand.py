"""A throwaway machine for AgentOps: the real server in its own process, real CLIs in its own terminals, local models.

The server starts with a temporary home, so the terminals it opens see that home too: no login, no chats and
no settings of the person running the test. The models are scripts/ci/stub_model.py and stub_responses.py, in
this process, so a test reads what each CLI sent and decides what its agent does next.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
LAUNCH = re.compile(r"Launch (t[0-9a-f]{8})")
DO = re.compile(r"SP-DO:(\w+)")
# Both spellings: the brief of a launch, and the message about a later assignment.
ASSIGNMENT = re.compile(r"Assignment:? (aoa_\w+).*?(Accept[^.]*)", re.DOTALL)


class Agents:
    """What the stand-in models do: a named plan the test wrote, or reading messages and taking an assignment."""

    def __init__(self):
        import stub_agent_turn  # Stand put scripts/ci on the path

        self.stub = stub_agent_turn
        self.plans: dict[str, list] = {}
        self.calls: list[tuple[str, dict]] = []
        self.answers: list[str] = []
        self.tools: dict[str, int] = {}  # Slightly Parallel's tools each launched agent had, by its terminal

    def __call__(self, items, tools):
        said, outputs, _ = self.stub.last_turn(items, lambda text: DO.search(text) or "Read messages" in text)
        if tools and (launched := LAUNCH.findall("\n".join(self.stub.texts(items)))):
            count = sum("slightly" in (name or "") for name in tools)
            self.tools[launched[0]] = max(count, self.tools.get(launched[0], 0))
        if outputs:
            self.answers.append(outputs[-1])
        steps = self.plans.get(found[1], []) if (found := DO.search(said)) else INBOX if said else []
        if len(outputs) >= len(steps):
            return None
        wanted = steps[len(outputs)]
        chosen = wanted(outputs) if callable(wanted) else wanted
        name = chosen and self.stub.named(tools, chosen[0])
        if not name:
            return None
        self.calls.append(chosen)
        return name, chosen[1]

    @staticmethod
    def reply(_items):
        return "Done."


def mine(outputs):
    """The assignment named in the messages, at the version ops_read shows."""
    if not (found := ASSIGNMENT.search(outputs[0])):
        return None
    version = re.search(r'"id":\s*"' + found[1] + r'",\s*"version":\s*(\d+)', outputs[1].replace('\\"', '"'))
    return found[1], int(version[1]) if version else 0, "start now" in found[2]


def accept(outputs):
    got = mine(outputs)
    return got and ("ops_work", {"action": "accept", "assignment": got[0], "expected_version": got[1]})


def start(outputs):
    """The version comes from the answer to accept: the delivery mark may have moved it since ops_read."""
    got, answer = mine(outputs), re.search(r'"version":\s*(\d+)', outputs[-1].replace('\\"', '"'))
    return got and got[2] and answer and (
        "ops_work", {"action": "start", "assignment": got[0], "expected_version": int(answer[1])})


INBOX = [("messages", {}), lambda outputs: ("ops_read", {}) if ASSIGNMENT.search(outputs[0]) else None, accept, start]


class Refused(AssertionError):
    """The server said no. Its answer is the message."""


class Busy(Refused):
    """The journal did not open in time. A page asks again."""


class Stand:
    project = "calc"
    lead: dict[str, str]  # what team() made

    def __init__(self, root: Path, stack, shell="/bin/bash"):
        for folder in ("ci", "fresh_user"):
            sys.path.insert(0, str(REPO / "scripts" / folder))
        stack.callback(lambda: [sys.path.remove(str(REPO / "scripts" / f)) for f in ("ci", "fresh_user")])
        import stub_model
        import stub_responses
        from common import Space, free_port, http, wait_for
        from stages import make_sample

        self.http, self.agents, self.stack = http, Agents(), stack
        self.space = space = Space(root, free_port())
        self.trees = root / "trees"
        for folder in (space.home, space.data, self.trees):
            folder.mkdir()
        make_sample(space)
        self.logs = {}
        ports = {}
        for cli, provider in (("claude-code", stub_model), ("codex", stub_responses)):
            self.logs[cli] = root / f"model-{cli}.jsonl"
            server = provider.serve(0, str(self.logs[cli]), interactive=True, core=self.agents)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            stack.callback(server.server_close)
            stack.callback(server.shutdown)
            ports[cli] = server.server_address[1]
        # tmux keeps its socket here: a pytest folder's path is too long for one.
        sockets = stack.enter_context(tempfile.TemporaryDirectory(prefix="sp-real-"))
        self.env = space.env() | {
            "SP_DATA_ROOT": str(space.data), "HOST": "127.0.0.1", "TMUX_TMPDIR": sockets, "CLAUDE_CONFIG_DIR": str(space.home),
            "ANTHROPIC_API_KEY": "sp-local-model-test-credential", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{ports['claude-code']}",
            "DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "ENABLE_TOOL_SEARCH": "false",
            "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "127.0.0.1,localhost", "TERM": "xterm-256color", "SHELL": shell}
        self.env.pop("FRESH_PLANTED_API_KEY", None)
        # WORKAROUND: Claude Code replaces its own file when it updates, and a launch in those seconds fails.
        programs = root / "bin"
        programs.mkdir()
        shutil.copy2(Path(shutil.which("claude") or "claude").resolve(), programs / "claude")
        self.env["PATH"] = f"{programs}{os.pathsep}{self.env['PATH']}"
        self.codex_port = ports["codex"]
        from backend import app_settings
        from backend.agentops import mode

        app_settings.save(space.data, {mode.SETTING: True, "terminal.enabled": True})
        self.log = (root / "server.log").open("w")
        stack.callback(self.log.close)
        self.server = subprocess.Popen([sys.executable, "-m", "backend.server"], cwd=REPO / "backend", env=self.env,
                                       stdout=self.log, stderr=self.log, start_new_session=True)
        stack.callback(self.stop)
        assert wait_for(space, "/api/health", 90, lambda: self.server.poll() is None), (root / "server.log").read_text()[-2000:]

    def stop(self):
        from backend import termlib

        try:
            for row in self.terminals():
                self.close(row["id"])
        except (OSError, Refused):
            pass  # The server may have failed to start. Its process and tmux still end below.
        finally:
            self.server.terminate()
            self.server.wait(15)
            subprocess.run(["tmux", "-L", termlib.socket_of(self.space.data), "kill-server"], env=self.env,
                           capture_output=True, check=False)

    def post(self, path, **body) -> Any:
        try:
            # A launch answers after the agent is known, or after half a minute for each one that is not.
            return self.http(self.space.url + path, body, timeout=150)
        except urllib.error.HTTPError as error:
            said = f"{path}: {error.code} {error.read().decode()[:1500]}"
            if error.code == 503:  # Worth a look of its own: something held the journal too long.
                log = (self.space.root / "server.log").read_text(encoding="utf-8", errors="replace")
                print(f"{said}\n{log[-1500:]}", flush=True)
                raise Busy(said) from None
            raise Refused(said) from None

    def ops(self, op, key="", *, project="", **body) -> Any:
        request = {} if op == "ops_read" else {"request_id": key or f"{op}-{time.monotonic_ns()}"}
        return self.post(f"/api/agentops/{op}", project=project or self.project, **request, **body)

    def objects(self, kind) -> list[dict]:
        return [row for row in self.ops("ops_read")["objects"] if row["type"] == kind]

    def terminals(self) -> list[dict]:
        return self.http(self.space.url + "/api/terminal/sessions")["sessions"]

    def terminal(self, sid) -> dict:
        return next(row for row in self.terminals() if row["id"] == sid)

    def screen(self, sid) -> str:
        try:
            return "\n".join(self.agents.stub.texts(self.post(f"/api/terminal/sessions/{sid}/capture", mode="screen")))
        except Refused as error:
            return f"<no screen: {error}>"

    def type(self, sid, text="", enter=True):
        self.post(f"/api/terminal/sessions/{sid}/type", text=text, enter=enter)

    def key(self, sid, *names):
        """Keys as a person presses them in the open terminal."""
        from backend import termlib

        subprocess.run(["tmux", "-L", termlib.socket_of(self.space.data), "send-keys", "-t", termlib.PREFIX + sid, *names],
                       env=self.env, check=True, capture_output=True)

    def until(self, check, what, seconds=45):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if got := check():
                    return got
            except Busy:
                pass
            time.sleep(0.4)
        screens = "\n".join(f"--- {row['id']} {row.get('state')} {row.get('startup_question') or ''}\n{self.screen(row['id'])}"
                            for row in self.terminals())
        raise AssertionError(f"Timed out: {what}\n{screens}\ncalls: {self.agents.calls[-6:]}\nanswers: "
                             f"{[a[:600] for a in self.agents.answers[-3:]]}")

    def connect(self, *, keep_in_git=False):
        """What Setup and a person's first start of each CLI leave behind."""
        from agents import give_login, tools

        self.post("/api/setup/integrate", project_code=self.project, project_dir=str(self.space.sample),
                  write_claude_hooks=True, write_claude_statusline=False, write_codex_hooks=True,
                  write_codex_tool_approvals=True)
        home, sample = self.space.home, self.space.sample.resolve()
        old, os.environ["ANTHROPIC_API_KEY"] = os.environ.get("ANTHROPIC_API_KEY"), self.env["ANTHROPIC_API_KEY"]
        try:
            give_login(tools()["claude-code"], home, self.space, dict(self.env))
        finally:
            os.environ.pop("ANTHROPIC_API_KEY") if old is None else os.environ.update(ANTHROPIC_API_KEY=old)
        profile = home / ".claude.json"
        values = json.loads(profile.read_text(encoding="utf-8"))
        values.update(theme="dark", hasCompletedOnboarding=True, projects={str(sample): {"hasTrustDialogAccepted": True}})
        profile.write_text(json.dumps(values), encoding="utf-8")
        (home / "settings.json").write_text(json.dumps({
            "enableAllProjectMcpServers": True, "permissions": {"allow": ["mcp__slightly-parallel"]}}), encoding="utf-8")
        config = home / ".codex" / "config.toml"
        config.write_text('model = "stub-model"\nmodel_provider = "stub"\ncheck_for_update_on_startup = false\n'
                          '[model_providers.stub]\nname = "stub"\nwire_api = "responses"\n'
                          f'base_url = "http://127.0.0.1:{self.codex_port}/v1"\n\n' + config.read_text(encoding="utf-8"),
                          encoding="utf-8")
        if keep_in_git:  # Most projects keep these files out of Git, so a separate copy has none of them.
            for command in (["add", "-f", ".mcp.json", "AGENTS.md", "CLAUDE.md"], ["commit", "-qm", "Connect Slightly Parallel"]):
                subprocess.run(["git", *command], cwd=self.space.sample, env=self.env, check=True)
        sid = self.open("codex --no-daemon")
        self.trust_codex(sid)
        self.close(sid)

    def trust_codex(self, sid):
        """The first start of Codex in the project, as a person does it once: the folder, then its hooks."""
        config = self.space.home / ".codex" / "config.toml"
        self.until(lambda: self.trust(sid) and "trusted_hash" in config.read_text(encoding="utf-8"),
                   "Codex trusts the folder and its hooks", 60)

    #: What a person presses on each CLI's own question about a folder or its hooks. The selected line decides.
    ANSWERS = (
        (r"❯ *No, exit", "Down"),  # Claude Code starts on the answer that ends it.
        (r"❯ *Yes, I trust this folder", "Enter"),
        (r"› *1\. *Trust and continue", "Enter"),
        (r"› *1\. *Review hooks", "Down"),
        (r"› *2\. *Trust all and continue", "Enter"))

    def trust(self, sid):
        """Answer every startup question until the CLI asks no more. True if it asked at all."""
        asked, quiet = False, 0

        def settled():
            nonlocal asked, quiet
            shown = self.screen(sid)
            key = next((key for line, key in self.ANSWERS if re.search(line, shown)), None)
            quiet = 0 if key else quiet + 1
            if key:
                asked = True
                self.key(sid, key)
            return quiet > 5  # Codex asks about the folder first, and about the hooks a moment later.

        self.until(settled, "the CLI has no more questions", 40)
        return asked

    def close(self, sid):
        self.post(f"/api/terminal/sessions/{sid}/close", confirmed=True)

    def open(self, command) -> str:
        return self.post("/api/terminal/sessions", project=self.project, cwd=str(self.space.sample), command=command)["session"]["id"]


    def team(self) -> dict[str, str]:
        """A coordinator on real Claude Code with the rights to launch, and a hub for the workers."""
        lead = self.open("claude 'SP-DO:hello'")
        row = self.until(lambda: (r := self.terminal(lead)).get("agent_id") and r, "the coordinator is known")
        self.ops("ops_config", settings={"registry": True, "create_roots": [str(self.trees)], "base": "HEAD"})
        role = self.ops("ops_access", catalog={"name": "Worker", "fields": {}})["role_id"]
        team = self.ops("ops_graph", name="Atlas", changes=[
            {"op": "hub", "key": "lead", "name": "Atlas", "purpose": "coordinate"},
            {"op": "join", "hub_id": "lead", "to": row["agent_id"]},
            {"op": "hub", "key": "work", "name": "Vega", "purpose": "work", "manager_id": "lead"}])
        self.ops("ops_access", to=row["agent_id"], grant={
            "actions": ["spawn", "connect", "create_resource", "graph"], "scope": {"projects": [self.project]}})
        return {"terminal": lead, "agent": row["agent_id"], "team_id": team["team_id"], "hub_id": team["ids"]["work"], "role_id": role}

    def item(self, key) -> dict:
        return next(row for row in self.objects("Item") if row["id"] == key)


def versions(home: Path) -> str:
    """Which programs ran, from what each wrote itself: the tab's PATH may find another one than this process does."""
    found = set()
    for log in home.rglob("*.jsonl"):
        with log.open(encoding="utf-8", errors="replace") as lines:
            head = lines.read(65536)
        found |= {"Codex " + v for v in re.findall(r'"cli_version": ?"([^"]+)"', head)}
        found |= {"Claude Code " + v for v in re.findall(r'"version": ?"(2\.[^"]+)"', head)}
    return ", ".join(sorted(found)) or "no version recorded"


def missing() -> str:
    """Why this machine cannot run the stand, or an empty string."""
    absent = [name for name in ("claude", "codex", "tmux") if not shutil.which(name)]
    return "" if not absent else "requires " + ", ".join(absent)
