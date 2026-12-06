"""Real Codex and tmux, selected by the Linux Terminal window checks."""

import json
import os
import shutil
import time

import psutil

from backend import termlib
from backend.db import ViewStore
from tests import test_terminal
from tests.conftest import need

terminal_env = test_terminal.env


def test_new_codex_tab_holds_its_chat_before_any_prompt(terminal_env, tmp_path, monkeypatch):
    if termlib.tmux_path() is None:
        need("tmux")
    if not shutil.which("codex"):
        need("Codex CLI")
    client, root, work = terminal_env
    test_terminal._on(client)
    sid = "t1234abcd"
    pane = termlib.PREFIX + sid
    home = tmp_path / "codex-home"
    home.mkdir()
    for name in list(os.environ):
        if name.startswith(("CODEX_", "CLAUDE_", "OPENAI_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("SP_TERMINAL", sid)
    (home / "config.toml").write_text(
        'model_provider = "fixture"\nmodel = "fixture"\ncheck_for_update_on_startup = false\n'
        '[model_providers.fixture]\nname = "fixture"\nbase_url = "http://127.0.0.1:1/v1"\n'
        'wire_api = "responses"\n[features]\nplugins = false\n'
        f'[projects.{json.dumps(str(work))}]\ntrust_level = "trusted"\n', encoding="utf-8")
    termlib.put(root, {"id": sid, "backend": "tmux", "kind": "shell", "project": "alpha"})
    result = termlib.tmux(root, "new-session", "-d", "-s", pane, "-c", str(work), "/bin/sh", "-i")
    assert result.returncode == 0, result.stderr
    assert not client.get("/api/terminal/sessions").json()["sessions"][0]["agent_id"]
    termlib.tmux(root, "send-keys", "-t", pane, "codex --no-daemon --no-alt-screen", "Enter")
    deadline = time.monotonic() + 20
    locks = home / "thread-writer-locks"
    while time.monotonic() < deadline and not list(locks.glob("????????-*.lock")):
        time.sleep(0.05)
    files = list(locks.glob("????????-*.lock"))
    assert len(files) == 1, termlib.tmux_read(root, "capture-pane", "-pt", pane).stdout
    thread = files[0].stem
    aid = "codex-" + thread[-8:]
    meta = {"agent_id": aid, "session_ref": thread, "tool": "codex", "cwd": str(work), "project": "alpha"}
    chat = root / "projects/alpha/chats" / aid
    chat.mkdir(parents=True)
    (chat / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr(ViewStore, "agents", lambda _: [meta])
    assert client.get("/api/terminal/sessions").json()["sessions"][0]["agent_id"] == aid
    assert client.get("/api/terminal/tabs").json()["tabs"][sid]["agent_id"] == aid

    def resumable():
        chats = client.get("/api/terminal/resumable", params={"project": "alpha"}).json()["chats"]
        return {row["agent_id"] for row in chats}

    assert aid not in resumable()
    response = client.post("/api/terminal/sessions", json={"kind": "resume", "agent": aid})
    assert response.json().get("existing") and response.json()["session"]["id"] == sid, response.text
    assert len(termlib.rows(root)) == 1
    shell = psutil.Process(int(termlib.tmux_panes(root)[sid]["pid"]))
    tui = next(p for p in shell.children(recursive=True) if p.name() == "codex")
    tui.terminate()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and termlib.tmux_panes(root)[sid]["fg"] not in termlib.SHELLS:
        time.sleep(0.1)
    assert termlib.tmux_panes(root)[sid]["fg"] in termlib.SHELLS
    assert aid in resumable()
    termlib.tmux(root, "kill-session", "-t", pane)
    assert aid in resumable()
