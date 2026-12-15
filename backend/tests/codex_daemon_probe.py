"""Real Codex under its shared process (Codex 0.170 and later), in tmux.

Run by name: ``pytest -o addopts= -q tests/codex_daemon_probe.py``. Not part
of the ordinary run and not yet called by the window suite: CI installs a
Codex from before the shared process (tk_d7f5c7e3).

What the shared process changes, and what ``codex_tmux_probe.py`` — which
starts Codex with ``--no-daemon`` — cannot see: every chat's writer lock is
held by one ``codex app-server`` that the FIRST tab started, and the Codex
in a tab holds none. The server's proof by process looks for the lock in
the tab, so no tab gets its chat.
"""

import json
import os
import shutil
import sys
import time
from pathlib import Path

import psutil
import pytest

from backend import termlib
from tests import test_terminal
from tests.conftest import need

terminal_env = test_terminal.env

TABS = ("tdaemon01", "tdaemon02")


def _codex_home(tmp_path, work, monkeypatch):
    home = tmp_path / "codex-home"
    home.mkdir()
    for name in list(os.environ):
        if name.startswith(("CODEX_", "CLAUDE_", "OPENAI_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "config.toml").write_text(
        'model_provider = "fixture"\nmodel = "fixture"\ncheck_for_update_on_startup = false\n'
        '[model_providers.fixture]\nname = "fixture"\nbase_url = "http://127.0.0.1:1/v1"\n'
        'wire_api = "responses"\n[features]\nplugins = false\n'
        f'[projects.{json.dumps(str(work))}]\ntrust_level = "trusted"\n', encoding="utf-8")
    return home


def _ours(home) -> list[psutil.Process]:
    """Every Codex process of this test: started with this home, wherever it now hangs."""
    found = []
    for process in psutil.process_iter():
        try:
            if process.name() == "codex" and process.environ().get("CODEX_HOME") == str(home):
                found.append(process)
        except (psutil.Error, OSError):
            continue
    return found


def _locks(process: psutil.Process) -> set[str]:
    try:
        return {os.path.basename(file.path)[:-5] for file in process.open_files()
                if os.path.basename(os.path.dirname(file.path)) == "thread-writer-locks"
                and not os.path.basename(file.path).startswith(".")}
    except (psutil.Error, OSError):
        return set()


def _thread_locks(home) -> list:
    """The writer locks of chats (the folder also holds a lock of its own)."""
    return sorted((home / "thread-writer-locks").glob("????????-*.lock"))


def _wait(what, seconds: float = 30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        got = what()
        if got:
            return got
        time.sleep(0.1)
    return what()


@pytest.fixture
def two_tabs(terminal_env, tmp_path, monkeypatch):
    """Two SP tabs, each running Codex as the operator starts it: ``codex``, nothing more."""
    if termlib.tmux_path() is None:
        need("tmux")
    if not shutil.which("codex"):
        need("Codex CLI")
    client, root, work = terminal_env
    test_terminal._on(client)
    home = _codex_home(tmp_path, work, monkeypatch)
    # The project's own hooks, as Setup writes them, into this test's data folder.
    hook = Path(__file__).resolve().parents[2] / "scripts/hooks/claude-code-capture.py"
    command = f'{json.dumps(sys.executable)} {json.dumps(str(hook))} --project alpha --data-root {json.dumps(str(root))} --tool codex || exit 0'
    (work / ".codex").mkdir(exist_ok=True)
    (work / ".codex/hooks.json").write_text(json.dumps({"hooks": {
        event: [{"hooks": [{"type": "command", "command": command}]}] for event in ("SessionStart", "UserPromptSubmit", "Stop")}}), encoding="utf-8")
    try:
        for tab in TABS:
            monkeypatch.setenv("SP_TERMINAL", tab)
            termlib.put(root, {"id": tab, "backend": "tmux", "kind": "shell", "project": "alpha"})
            started = termlib.tmux(root, "new-session", "-d", "-s", termlib.PREFIX + tab, "-c", str(work), "/bin/sh", "-i")
            assert started.returncode == 0, started.stderr
            before = len(_thread_locks(home))
            termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, "codex --no-alt-screen", "Enter")
            # One tab at a time: the second starts under the shared process the first one made.

            def ready(tab=tab, before=before):
                screen = _screen(root, tab)
                if "Trust all" in screen:        # Codex asks once about hooks it has not seen
                    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, "2")
                    time.sleep(0.5)
                    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, "Enter")
                    time.sleep(1.0)
                    return False
                return len(_thread_locks(home)) > before and "Ask Codex" in screen

            assert _wait(ready), _screen(root, tab)
        yield client, root, work, home
    finally:
        for tab in TABS:
            termlib.tmux(root, "kill-session", "-t", termlib.PREFIX + tab)
        # The shared process outlives its tabs, and a helper of it starts late: both are this test's to stop.
        deadline = time.monotonic() + 10
        while (left := _ours(home)) and time.monotonic() < deadline:
            for process in left:
                try:
                    process.terminate()
                except psutil.Error:
                    pass
            time.sleep(0.5)
        time.sleep(1.0)
        for process in _ours(home):
            try:
                process.terminate()
            except psutil.Error:
                pass


def _screen(root, tab: str) -> str:
    return termlib.tmux_read(root, "capture-pane", "-p", "-J", "-t", termlib.PREFIX + tab).stdout


def _turn(root, tab: str, text: str) -> None:
    """A prompt as a person types it: the text, then Enter apart (Codex takes
    an Enter that comes with the text for a part of a paste)."""
    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, "-l", text)
    time.sleep(0.6)
    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, "Enter")


def _shared_process(home) -> psutil.Process | None:
    return next((p for p in _ours(home) if "app-server" in p.cmdline() and "--listen" in p.cmdline()), None)


def test_under_the_shared_process_no_tab_holds_its_chats_lock(two_tabs):
    """The fact the server's proof by process breaks on: who holds the writer locks."""
    client, root, work, home = two_tabs
    shared = _shared_process(home)
    if shared is None:
        need("a Codex with the shared process (0.170 or later)")
    threads = {file.stem for file in _thread_locks(home)}
    assert len(threads) == 2
    assert _locks(shared) == threads                              # one process holds every chat's lock
    panes = termlib.tmux_panes(root)
    in_tabs = [child for tab in TABS for child in psutil.Process(int(panes[tab]["pid"])).children(recursive=True)
               if child.name() == "codex" and "app-server" not in child.cmdline()]
    assert len(in_tabs) == 2 and all(not _locks(process) for process in in_tabs)   # and no tab holds any
    # The shared process carries the first tab's SP_TERMINAL into every chat's hooks.
    assert shared.environ().get("SP_TERMINAL") == TABS[0]


def test_each_codex_tab_under_the_shared_process_shows_its_own_chat(two_tabs):
    """The promise: after its first prompt a chat is linked to the tab it was typed in, both
    ways — the tab names the chat and the chat's meta names the tab — and never to the other
    tab, though one process runs both chats' hooks with the first tab's environment. The
    prompt goes into the SECOND tab first."""
    client, root, work, home = two_tabs
    if _shared_process(home) is None:
        need("a Codex with the shared process (0.170 or later)")
    from backend import tablink

    chats = root / "projects/alpha/chats"
    linked: dict[str, str] = {}
    for tab in reversed(TABS):
        known = set(chats.glob("*/meta.json")) if chats.is_dir() else set()
        _turn(root, tab, f"probe from {tab}")

        def marked(known=known):
            new = [path for path in chats.glob("*/meta.json") if path not in known] if chats.is_dir() else []
            return next((path for path in new if json.loads(path.read_text(encoding="utf-8")).get("tab_mark")), None)

        meta_path = _wait(marked)
        assert meta_path, _screen(root, tab)
        assert tablink.settle(root, meta_path) == tab, _screen(root, tab)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert (meta["terminal"], meta["codex_tab"], meta["terminal_by"], meta["tab_mark"]) == (tab, tab, "mark", "")
        linked[tab] = meta["agent_id"]
    assert len(set(linked.values())) == 2
    shown = {row["id"]: row["agent_id"] for row in client.get("/api/terminal/sessions", params={"fresh": "1"}).json()["sessions"]}
    assert shown == linked
    # A linked chat's next prompt prints no mark: the line is seen once.
    _turn(root, TABS[1], "second prompt")
    time.sleep(3)
    assert _screen(root, TABS[1]).count("SP · sp:") == 1
    assert not json.loads((chats / linked[TABS[1]] / "meta.json").read_text(encoding="utf-8"))["tab_mark"]
