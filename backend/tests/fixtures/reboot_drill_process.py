"""Subprocess roles for the scratch reboot drill."""

from __future__ import annotations

import json
import os
import runpy
import shlex
import socket
import subprocess
import sys
import time
from functools import partial
from pathlib import Path

HERE = Path(__file__).resolve()


def dashboard(root: Path, address: Path, plan: Path) -> None:
    import uvicorn

    from backend import termlib
    from backend.server import create_app, operator_cookie

    # Only the two external agent clients are replaced. Launch, restore,
    # terminal detection, authorization and delivery go through real SP.
    chats = json.loads(plan.read_text(encoding="utf-8"))
    terminal_command = termlib.resume_command

    def resume(tool: str, session_ref: str) -> str:
        for chat in chats:
            if (tool, session_ref) == (chat["tool"], chat["session"]):
                return shlex.join([sys.executable, str(HERE), "agent", str(plan), chat["id"]])
        return terminal_command(tool, session_ref)

    termlib.resume_command = resume
    app = create_app(data_root=root, watch=True, run_monitor=False, autoinstall_skills=False)
    with socket.socket() as http:
        http.bind(("127.0.0.1", 0))
        address.write_text(json.dumps({"port": http.getsockname()[1], "cookie": operator_cookie(app)}),
                           encoding="utf-8")
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        server.run(sockets=[http])


def control(path: Path, seen: Path) -> None:
    from websockets.sync.server import unix_serve

    def handle(peer):
        for raw in peer:
            request = json.loads(raw)
            if "id" not in request:
                continue
            with seen.open("a", encoding="utf-8") as trace:
                print(request["method"], file=trace)
            # Nothing is loaded in this standalone server; the local TUI
            # owns its conversation. Leave its message pending.
            value = {"data": []} if request["method"] == "thread/loaded/list" else {}
            peer.send(json.dumps({"id": request["id"], "result": value}))

    with unix_serve(handle, str(path)) as service:
        service.serve_forever()


def agent(plan: Path, agent_id: str) -> None:
    chat = next(chat for chat in json.loads(plan.read_text(encoding="utf-8")) if chat["id"] == agent_id)
    rebooted = Path(chat["reboot"]).exists()
    if (event := chat.get("capture_event")) and not rebooted:
        hook = HERE.parents[3] / "scripts" / "hooks" / "claude-code-capture.py"
        session = chat["session"]
        payload = {"hook_event_name": event, "session_id": session, "cwd": os.getcwd()}
        if event == "SessionStart":
            rollout = plan.with_name(f"rollout-{session}.jsonl")
            rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": session}}) + "\n",
                               encoding="utf-8")
            payload.update(source="resume", transcript_path=str(rollout))
        else:
            payload["prompt"] = "remember the tab"
        subprocess.run([sys.executable, str(hook), "--project", "drill", "--data-root", chat["root"], "--tool", "codex"],
                       input=json.dumps(payload), text=True, capture_output=True, check=True)
    if rebooted and chat.get("fail"):
        print("The saved drill session is missing.", flush=True)
        # Make the diagnostic observable independently of the exit status.
        time.sleep(0.20)
        raise SystemExit(7)
    os.environ.update(SP_FAKE_CRUMB=chat["crumb"], SP_FAKE_AGENT=agent_id, SP_FAKE_LIVE_INPUT="1")
    sys.argv = [str(HERE.with_name("fake_agent_prompt.py")), chat["prompts"], chat["tool"],
                "" if rebooted else "unfinished operator draft"]
    runpy.run_path(sys.argv[0], run_name="__main__")


def dev_service(ready: Path, directory: Path) -> None:
    started = time.monotonic()
    print("dev service: entered Python, importing HTTP handler", flush=True)
    from http.server import SimpleHTTPRequestHandler
    from socketserver import TCPServer

    def elapsed() -> str:
        return f"{time.monotonic() - started:.3f}s"

    address = ("127.0.0.1", 0)
    print(f"dev service: binding {address[0]}:{address[1]} after {elapsed()}", flush=True)
    # HTTPServer.server_bind resolves the hostname before returning. This
    # scratch service only needs a socket and the static HTTP handler.
    try:
        service = TCPServer(address, partial(SimpleHTTPRequestHandler, directory=str(directory)))
    except OSError as exc:
        print(f"dev service: bind/listen failed after {elapsed()}: {exc}", flush=True)
        raise
    with service:
        port = service.server_address[1]
        print(f"dev service: listening on {address[0]}:{port} after {elapsed()}", flush=True)
        ready.write_text(str(port), encoding="utf-8")
        print(f"dev service: ready file written after {elapsed()}", flush=True)
        service.serve_forever()


if __name__ == "__main__":
    role = sys.argv[1]
    if role == "dashboard":
        dashboard(*(Path(value) for value in sys.argv[2:]))
    elif role == "control":
        control(Path(sys.argv[2]), Path(sys.argv[3]))
    elif role == "dev-service":
        dev_service(Path(sys.argv[2]), Path(sys.argv[3]))
    elif role == "agent":
        agent(Path(sys.argv[2]), sys.argv[3])
    else:
        raise SystemExit(f"unknown drill role: {role}")
