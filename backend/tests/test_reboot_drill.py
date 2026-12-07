"""Process-level reboot rehearsal. Run with pytest tests/test_reboot_drill.py."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import msgdeliver, msgledger, termlib
from backend.server import create_app

pytestmark = pytest.mark.skipif(termlib.tmux_path() is None or os.name != "posix",
                                reason="tmux is not installed")
PROCESS = Path(__file__).parent / "fixtures" / "reboot_drill_process.py"
BACKEND = PROCESS.parents[2]
BEFORE = "2026-12-01T11:45:00"
AFTER = "2026-12-01T11:59:00"
LOOPBACK = build_opener(ProxyHandler({}))


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _eventually(check, explanation, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            value = check()
        except (OSError, ValueError):
            value = None
        if value:
            return value
        time.sleep(0.10)
    pytest.fail(explanation())


def _stop(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def _request(address, path, body=None):
    name, cookie = address["cookie"]
    headers = {"Cookie": f"{name}={cookie}", "Content-Type": "application/json"}
    payload = None if body is None else json.dumps(body).encode()
    with LOOPBACK.open(Request(f"http://127.0.0.1:{address['port']}{path}", data=payload, headers=headers),
                 timeout=45) as response:
        return json.load(response)


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Reboot drill",
               GIT_AUTHOR_EMAIL="drill@example.invalid", GIT_COMMITTER_NAME="Reboot drill",
               GIT_COMMITTER_EMAIL="drill@example.invalid")
    return subprocess.check_output(["git", "-C", str(cwd), *args], env=env, text=True, stderr=subprocess.PIPE).strip()


def _save_wip(persist: Path) -> tuple[Path, Path, str]:
    repo = persist / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "--allow-empty", "-qm", "before the worker")
    branch = persist / ".worktrees" / "worker"
    branch.parent.mkdir()
    _git(repo, "worktree", "add", "-qb", "drill-worker", str(branch))
    (branch / "implemented.txt").write_text("committed WIP", encoding="utf-8")
    _git(branch, "add", "implemented.txt")
    _git(branch, "commit", "-qm", "record WIP")
    (branch / "ongoing.txt").write_text("uncommitted WIP", encoding="utf-8")
    evidence = persist / "evidence.json"
    evidence.write_text('{"checks": ["before reboot"]}', encoding="utf-8")
    return branch, evidence, _git(branch, "rev-parse", "HEAD")


def _add_chat(root: Path, work: Path, tool: str, mode: str, reboot: Path) -> dict:
    session = str(uuid4())
    agent = ("codex-" if tool == "codex" else "cc-") + session[-8:]
    folder = root / "projects" / "drill" / "chats" / agent
    folder.mkdir(parents=True)
    crumb = root / ".sessions" / "drill" / f"{agent}.json"
    meta = {"agent_id": agent, "project": "drill", "cwd": str(work), "tool": tool,
            "session_ref": session, "prompt_hook": True, "last_active": BEFORE}
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (folder / "chat.md").write_text(
        f"# Chat log\n\n---\n\n## Turn 1 · {BEFORE}\n**User**: fixture\n**Agent**: ready\n", encoding="utf-8")
    return {"id": agent, "tool": tool, "session": session, "name": mode, "fail": mode == "missing chat",
            "prompts": str(work / f"{agent}.prompts"), "crumb": str(crumb), "reboot": str(reboot),
            "meta": str(folder / "meta.json")}


def test_reboot_drill_restores_or_reports_tabs_messages_services_and_wip(monkeypatch):
    # macOS AF_UNIX paths cannot fit a typical pytest directory. This short
    # parent is owned by this test alone. Only its "tmp" child gets wiped.
    with TemporaryDirectory(prefix="sp-reboot-", dir="/tmp") as directory, ExitStack() as stack:
        base = Path(directory).resolve()
        persist, volatile = base / "persist", base / "tmp"
        persist.mkdir()
        volatile.mkdir()
        root, work = persist / "data", persist / "project"
        root.mkdir()
        work.mkdir()
        (root / "integrations.csv").write_text(f"project,path\ndrill,{work}\n", encoding="utf-8")
        branch, evidence, head = _save_wip(persist)
        witness = volatile / "discard-me"
        witness.write_text("volatile", encoding="utf-8")
        reboot = persist / "rebooted"
        plan = persist / "launch.json"
        chats = [_add_chat(root, work, "claude-code", "Claude", reboot),
                 _add_chat(root, work, "codex", "Codex", reboot),
                 _add_chat(root, work, "claude-code", "missing chat", reboot)]
        # The fake Codex process still uses the real hook to establish the
        # live tab association that the terminal listing needs.
        chats[1].update(capture_event="SessionStart", root=str(root))
        plan.write_text(json.dumps(chats), encoding="utf-8")

        codex = persist / "codex" / "app-server-control" / "app-server-control.sock"
        codex.parent.mkdir(parents=True)
        codex.symlink_to(volatile / "codex.sock")
        trace = persist / "control-rpc.log"
        profile = persist / "home"
        profile.mkdir()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("SP_", "CODEX_", "CLAUDE", "ANTHROPIC_", "OPENAI_", "TMUX"))}
        env.update(HOME=str(profile), PYTHONPATH=str(BACKEND), CODEX_HOME=str(codex.parents[1]), SHELL="/bin/sh")
        # termlib calculates the real tmux socket from this scratch data root.
        stack.callback(termlib.tmux_read, root, "kill-server")
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("TMUX_PANE", raising=False)

        def launch(label, *args, settings=None):
            log = persist / f"{label}.log"
            with log.open("wb") as out:
                process = subprocess.Popen([sys.executable, str(PROCESS), *map(str, args)],
                                           cwd=BACKEND, env=settings or env,
                                           stdout=out, stderr=subprocess.STDOUT)
            stack.callback(_stop, process)
            return process, log

        def boot(label, clock, shell="/bin/bash"):
            address = persist / f"{label}.json"
            process, log = launch(label, "dashboard", root, address, plan,
                                  settings={**env, "SP_NOW": clock, "SHELL": shell})
            def ready():
                found = json.loads(_read(address))
                return found if _request(found, "/api/health") else None
            return process, _eventually(ready, lambda: _read(log))

        control, control_log = launch("control", "control", volatile / "codex.sock", trace)
        _eventually(codex.is_socket, lambda: _read(control_log))
        before, first = boot("before", BEFORE)
        cfg = _request(first, "/api/settings", {"values": {
            "terminal.enabled": True, "agent.message_wait_minutes": 1,
        }})
        assert cfg
        tabs = {}
        for chat in chats:
            row = _request(first, "/api/terminal/sessions", {
                "kind": "resume", "agent": chat["id"], "label": chat["name"],
            })["session"]
            tabs[chat["id"]] = row["id"]
            if chat["tool"] == "claude-code":
                meta_path = Path(chat["meta"])
                meta = json.loads(_read(meta_path))
                meta["terminal"] = row["id"]
                meta_path.write_text(json.dumps(meta), encoding="utf-8")
            _eventually(Path(chat["crumb"]).is_file,
                        lambda sid=row["id"]: termlib.capture(root, sid)["text"])
            if chat["tool"] == "codex":
                assert json.loads(_read(Path(chat["meta"])))["codex_tab"] == row["id"]

        service_ready = volatile / "dev-port"
        service_site = work / "index.html"
        service_site.write_text("service from the saved tab", encoding="utf-8")
        service_log = persist / "dev-service.log"
        service_script = persist / "start-dev.sh"
        run_service = shlex.join(["exec", sys.executable, "-u", str(PROCESS), "dev-service", str(service_ready), str(work)])
        service_script.write_text(f"#!/bin/sh\nexec >> {shlex.quote(str(service_log))} 2>&1\n"
                                  f"printf '%s\\n' 'dev service: shell starting Python'\n{run_service}\n",
                                  encoding="utf-8")
        command = shlex.join(["/bin/sh", str(service_script)])

        # Seed a running service by confirming its command after the shell has
        # drawn it. The reboot still tests the normal unattended restore path.
        _request(first, "/api/settings", {"values": {"terminal.launch": "type"}})
        service = _request(first, "/api/terminal/sessions", {
            "kind": "shell", "role": "server", "project": "drill", "label": "dev service", "command": command,
        })["session"]
        sid = service["id"]

        def dev_is_live():
            port = int(_read(service_ready))
            with LOOPBACK.open(f"http://127.0.0.1:{port}/", timeout=0.8) as response:
                return response.read().decode() == "service from the saved tab"

        def service_diagnostics():
            target = termlib.PREFIX + sid
            pane = termlib.tmux_read(root, "display-message", "-p", "-t", target,
                                     "#{pane_current_command} pid=#{pane_pid} cursor=#{cursor_x}:#{cursor_y}")
            return (f"ready file: {_read(service_ready)!r}\n"
                    f"service process: {pane.stdout or pane.stderr}\n"
                    f"service output: {_read(service_log)}\n"
                    f"service pane:\n{termlib.capture(root, sid)['text']}")

        _eventually(lambda: termlib.capture(root, sid)["text"].rstrip().endswith(command), service_diagnostics)
        started = time.monotonic()
        termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + sid, "C-m").check_returncode()
        _eventually(dev_is_live, lambda: (f"dev service did not start before the reboot"
                                         f" after {time.monotonic() - started:.3f}s\n{service_diagnostics()}"))
        seed_elapsed = time.monotonic() - started
        _request(first, "/api/settings", {"values": {"terminal.launch": "run"}})

        def services(address):
            return {row["id"]: row for row in _request(address, "/api/terminal/services")["services"]}

        active = services(first)
        assert active["codex-app-server"]["state"] == active[service["id"]]["state"] == "up"
        queued = {}
        for chat in chats:
            response = _request(first, "/api/messages", {"to": chat["id"], "text": f"for {chat['name']}"})
            assert not response["delivered_via"]
            # The control socket hosts no thread, so Codex also reaches its
            # terminal and waits on the draft visible in the input line.
            assert response["message"]["wait_reason"] == "draft", response
            queued[chat["id"]] = response["message"]
        assert "thread/loaded/list" in _read(trace)
        tmux_before = termlib.tmux_server_pid(root)
        assert tmux_before

        _stop(before)
        _stop(control)
        assert termlib.tmux(root, "kill-server").returncode == 0
        _eventually(lambda: not termlib.tmux_server_pid(root), lambda: "old drill tmux is still up")
        shutil.rmtree(volatile)
        assert not witness.exists() and not codex.exists()
        volatile.mkdir()
        reboot.touch()

        # A blocked profile for exactly the saved chat tabs. A separate
        # pre-flight here keeps the saved HTTP service in the same drill.
        script = persist / "blocking-shell"
        captured = persist / "password-input"
        chat_tabs = "|".join(shlex.quote(sid) for sid in (*tabs.values(), service["id"]))
        script.write_text("#!/bin/sh\ncase \"$SP_TERMINAL\" in\n"
                          f"{chat_tabs}) printf '[sudo] password for drill: '; "
                          f"IFS= read -r input && printf '%s' \"$input\" >> {shlex.quote(str(captured))};;\n"
                          "esac\nexec /bin/sh -l\n", encoding="utf-8")
        script.chmod(0o755)
        _, after = boot("after", AFTER, str(script))
        down = services(after)
        assert down["codex-app-server"]["state"] == "down"
        assert down["codex-app-server"]["reason"] == "socket_missing"
        assert down["codex-app-server"]["terminal_fallback"] is True
        assert down[service["id"]]["state"] == "down"
        assert down[service["id"]]["reason"] == "terminal_lost"
        offer = _request(after, "/api/terminal/restore")
        assert {r["id"] for r in offer["sessions"]} == {*tabs.values(), service["id"]}
        restore_started = time.monotonic()
        restored = _request(after, "/api/terminal/restore", {})
        assert not captured.exists(), "restore typed a command into a password prompt"
        results = {row["label"]: row for row in restored["results"]}
        assert set(results) == {"Claude", "Codex", "missing chat", "dev service"}
        assert results["Claude"]["status"] == results["Codex"]["status"] == "restored", restored
        assert results["missing chat"]["status"] == "failed", restored
        assert "saved drill session is missing" in results["missing chat"]["error"]
        assert results["dev service"]["ok"], restored
        assert termlib.tmux_server_pid(root) not in ("", tmux_before)
        _eventually(dev_is_live, service_diagnostics)
        print(f"reboot drill dev service HTTP: initial={seed_elapsed:.3f}s, "
              f"restore request through HTTP={time.monotonic() - restore_started:.3f}s\n{_read(service_log)}")

        active = services(after)
        assert active[service["id"]]["state"] == "up"
        assert active["codex-app-server"] == down["codex-app-server"]

        failed = chats[-1]["id"]
        assert {r["id"] for r in _request(after, "/api/terminal/restore")["sessions"]} == {tabs[failed]}
        live_codex = _request(after, "/api/terminal/sessions", {"kind": "resume", "agent": chats[1]["id"]})
        assert live_codex.get("existing") and live_codex["session"]["id"] == tabs[chats[1]["id"]]
        assert not codex.exists()

        def codex_tab():
            rows = _request(after, "/api/terminal/sessions")["sessions"]
            return next(row for row in rows if row["id"] == tabs[chats[1]["id"]])

        # The pane list can cache the previous process until its new
        # breadcrumb is read. Keep the state check after the tab reuse check.
        _eventually(lambda: codex_tab()["state"] in ("working", "waiting"), lambda: repr(codex_tab()))

        def ledger():
            return {m["id"]: m for m in _request(after, "/api/messages")["messages"]}

        def delivered():
            rows = ledger()
            return all(rows[queued[chat["id"]]["id"]]["delivered_via"] == "terminal" for chat in chats[:2])

        _eventually(delivered, lambda: repr(ledger()))
        for chat in chats[:2]:
            wake = msgledger.wake_text(queued[chat["id"]])
            prompts = Path(chat["prompts"])
            _eventually(lambda prompts=prompts, wake=wake: _read(prompts).splitlines() == [wake],
                        lambda prompts=prompts: _read(prompts))
        blocked = queued[failed]["id"]
        def waiting():
            return _request(after, "/api/messages/waiting")["messages"]

        _eventually(lambda: any(m["id"] == blocked and m["reason"] == "terminal" for m in waiting()),
                    lambda: repr(waiting()))
        assert ledger()[blocked]["delivered_via"] == ""
        assert not _read(Path(chats[-1]["prompts"]))

        assert _git(branch, "rev-parse", "HEAD") == head
        assert _git(branch, "show", "HEAD:implemented.txt") == "committed WIP"
        assert _read(branch / "ongoing.txt") == "uncommitted WIP"
        assert json.loads(_read(evidence)) == {"checks": ["before reboot"]}


@pytest.mark.parametrize("stage", ["running", "restoring"])
def test_manually_started_codex_tab_is_linked(tmp_path, monkeypatch, stage):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("HOME", str(tmp_path))
    root, work = tmp_path / "data", tmp_path / "project"
    work.mkdir()
    reboot = tmp_path / "rebooted"
    chat = _add_chat(root, work, "codex", "manual Codex", reboot)
    plan = tmp_path / "launch.json"
    plan.write_text(json.dumps([{**chat, "capture_event": "UserPromptSubmit", "root": str(root)}]), encoding="utf-8")
    (root / "integrations.csv").write_text(f"project,path\ndrill,{work}\n", encoding="utf-8")
    command = shlex.join([sys.executable, str(PROCESS), "agent", str(plan), chat["id"]])

    try:
        with TestClient(create_app(data_root=root, watch=True, run_monitor=False, autoinstall_skills=False)) as api:
            assert api.post("/api/settings", json={"values": {"terminal.enabled": True}}).is_success
            opened = api.post("/api/terminal/sessions", json={
                "kind": "shell", "project": "drill", "command": command,
            })
            assert opened.status_code == 201, opened.text
            sid = opened.json()["session"]["id"]

            def occupied():
                pane = msgdeliver._pane(root, sid)
                return (pane and Path(chat["crumb"]).is_file() and pane["pid"].isdecimal()
                        and not msgdeliver.occupant_why(root, chat["id"], int(pane["pid"])))

            _eventually(occupied, lambda: termlib.capture(root, sid)["text"])
            if stage == "running":
                rows = api.get("/api/terminal/sessions").json()["sessions"]
                linked = next(row for row in rows if row["id"] == sid)
                assert linked["agent_id"] == chat["id"], linked
                assert linked["state"] in ("working", "waiting"), linked
            else:
                termlib.tmux(root, "kill-server")
                offered = api.get("/api/terminal/restore").json()["sessions"]
                tab = next(row for row in offered if row["id"] == sid)
                assert tab["wake"] and chat["session"] in tab["wake"], tab
                reboot.touch()
                original_resume = termlib.resume_command
                monkeypatch.setattr(termlib, "resume_command", lambda tool, session: command
                                    if (tool, session) == ("codex", chat["session"])
                                    else original_resume(tool, session))
                restored = api.post("/api/terminal/restore", json={"ids": [sid]})
                assert restored.is_success, restored.text
                assert restored.json()["results"][0]["status"] == "restored"
                _eventually(occupied, lambda: termlib.capture(root, sid)["text"])
    finally:
        termlib.tmux_read(root, "kill-server")
