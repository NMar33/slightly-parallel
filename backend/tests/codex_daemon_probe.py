"""Real Codex under its shared process (Codex 0.170 and later), in tmux.

Run by name: ``pytest -o addopts= -q tests/codex_daemon_probe.py``. Not part
of the ordinary run; the window suite calls it where a real Codex is
installed (desktop/e2e/codex-cursor.spec.ts, SP_E2E_REAL_CODEX=1).

What the shared process changes, and what ``codex_tmux_probe.py`` — which
starts Codex with ``--no-daemon`` — cannot see: every chat's writer lock is
held by one ``codex app-server`` that the FIRST tab started, and the Codex
in a tab holds none; the hooks of every chat run under that process, with
the first tab's environment. A chat is linked to its tab by a mark its
prompt hook prints on the tab's screen (backend/tablink.py).

Codex here is the real program with a model that does not answer: a turn
fails after its hooks ran, which is all these tests need. Everything is
waited for as an event on the screen or in a file, with long waits — a
loaded machine takes Codex's keys tens of seconds late.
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

TABS = ("tdaemon01", "tdaemon02", "tdaemon03")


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


def _wait(what, seconds: float = 120):
    """Look until ``what`` answers something. A loaded machine takes Codex's keys late: the
    waits are long, the looks short."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        got = what()
        if got:
            return got
        time.sleep(0.1)
    return what()


def _screen(root, tab: str) -> str:
    return termlib.tmux_read(root, "capture-pane", "-p", "-J", "-t", termlib.PREFIX + tab).stdout


def _history(root, tab: str) -> str:
    return termlib.tmux_read(root, "capture-pane", "-p", "-J", "-S", "-500", "-t", termlib.PREFIX + tab).stdout


def _key(root, tab: str, name: str) -> None:
    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, name)
    time.sleep(0.7)


def _start_codex(root, home, tab: str, how: str = "") -> None:
    """Type ``codex`` into the tab's shell, as the operator does, and wait for its input line."""
    before = len(_thread_locks(home))
    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, " ".join(filter(None, ("codex", how, "--no-alt-screen"))), "Enter")
    acted = [0.0]

    def ready():
        screen = _screen(root, tab)
        asks = screen.rfind("Ask Codex")
        # Codex asks once about hooks it has not seen. The question stays on the screen after it
        # is answered, so it is answered only while it is the last thing there, and not twice in
        # a row: a key that comes after the answer would go to Codex as a prompt.
        if time.monotonic() - acted[0] > 3:
            if screen.rfind("t trust all") > asks:               # the page that lists the hooks: Enter met "Review hooks"
                acted[0] = time.monotonic()
                _key(root, tab, "t")
                _key(root, tab, "Escape")
                return False
            if screen.rfind("Trust all and continue") > asks:
                acted[0] = time.monotonic()
                _key(root, tab, "2")
                now = _screen(root, tab)
                if now.rfind("Trust all and continue") > now.rfind("Ask Codex"):
                    _key(root, tab, "Enter")
                return False
        return len(_thread_locks(home)) > before and asks >= 0 and time.monotonic() - acted[0] > 1.5

    assert _wait(ready), _screen(root, tab)


def _quit_codex(root, tab: str) -> None:
    """End the Codex in the tab as a person does: Esc stops a turn that is still working, then
    Ctrl-C, twice. (A signal would leave the tab's terminal in the state Codex put it in.)"""
    def gone():
        if termlib.tmux_panes(root)[tab]["fg"] in termlib.SHELLS:
            return True
        for name in ("Escape", "C-c", "C-c"):
            _key(root, tab, name)
        return False

    assert _wait(gone), _screen(root, tab)
    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, "clear", "Enter")
    time.sleep(0.5)


def _turn(root, tab: str, text: str) -> None:
    """A prompt as a person types it: the text, then Enter apart (Codex takes an Enter that
    comes with typed keys for a part of a paste)."""
    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, "-l", text)
    time.sleep(0.6)
    termlib.tmux(root, "send-keys", "-t", termlib.PREFIX + tab, "Enter")


def _meta(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _prompt_until_linked(root, chats, tab: str, text: str):
    """Prompt in the tab until the chat is linked to it — the first prompt on a machine that is
    not overloaded; a mark that grew old before it was drawn (ten seconds) is followed by a new
    one with the next prompt, as the hook promises, three at most. The chat's meta file and how
    many marks it took."""
    from backend import hookshared, tablink

    known = set(chats.glob("*/meta.json")) if chats.is_dir() else set()
    spent: set[str] = set()
    for attempt in range(1, hookshared.TAB_MARK_TRIES + 1):
        _turn(root, tab, text if attempt == 1 else f"{text}, again {attempt}")

        def marked():
            for path in (chats.glob("*/meta.json") if chats.is_dir() else []):
                mark = _meta(path).get("tab_mark")
                if path not in known and mark and mark not in spent:
                    return path, mark
            return None

        found = _wait(marked)
        assert found, _screen(root, tab)
        if tablink.settle(root, found[0]) == tab:
            return found[0], attempt
        spent.add(found[1])
        time.sleep(1.0)
    raise AssertionError(f"not linked in {hookshared.TAB_MARK_TRIES} prompts\n{_history(root, tab)}")


@pytest.fixture(params=[TABS])
def tabs(request, terminal_env, tmp_path, monkeypatch):
    """Three SP tabs at their shells; Codex is started in those the parameter names, as the
    operator starts it: ``codex``, nothing more."""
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
            if tab in request.param:
                # One tab at a time: the second starts under the shared process the first one made.
                _start_codex(root, home, tab)
        yield client, root, work, home
    finally:
        for tab in TABS:
            termlib.tmux(root, "kill-session", "-t", termlib.PREFIX + tab)
        # The shared process outlives its tabs, and a helper of it starts late: both are this
        # test's to stop. Asked to end first; what does not within five seconds is killed.
        started_at, quiet = time.monotonic(), 0
        while quiet < 3 and time.monotonic() - started_at < 20:      # three looks in a row with nothing left
            left = _ours(home)
            quiet = 0 if left else quiet + 1
            for process in left:
                try:
                    process.kill() if time.monotonic() - started_at > 5 else process.terminate()
                except psutil.Error:
                    pass
            time.sleep(0.5)
        assert not _ours(home), [process.cmdline() for process in _ours(home)]   # nothing of Codex is left behind


def _shared_process(home) -> psutil.Process | None:
    return next((p for p in _ours(home) if "app-server" in p.cmdline() and "--listen" in p.cmdline()), None)


def test_under_the_shared_process_no_tab_holds_its_chats_lock(tabs):
    """The fact the server's proof by process breaks on: who holds the writer locks."""
    client, root, work, home = tabs
    shared = _shared_process(home)
    if shared is None:
        need("a Codex with the shared process (0.170 or later)")
    threads = {file.stem for file in _thread_locks(home)}
    assert len(threads) == len(TABS)
    assert _locks(shared) == threads                              # one process holds every chat's lock
    panes = termlib.tmux_panes(root)
    in_tabs = [child for tab in TABS for child in psutil.Process(int(panes[tab]["pid"])).children(recursive=True)
               if child.name() == "codex" and "app-server" not in child.cmdline()]
    assert len(in_tabs) == len(TABS) and all(not _locks(process) for process in in_tabs)   # and no tab holds any
    # The shared process carries the first tab's SP_TERMINAL into every chat's hooks.
    assert shared.environ().get("SP_TERMINAL") == TABS[0]


def test_each_codex_tab_under_the_shared_process_shows_its_own_chat(tabs):
    """The promise: after its prompt a chat is linked to the tab it was typed in, both ways — the
    tab names the chat and the chat's meta names the tab — and never to another tab, though one
    process runs every chat's hooks with the first tab's environment. The prompt goes into the
    SECOND tab first; no prompt is made in the third, and it names nobody."""
    client, root, work, home = tabs
    if _shared_process(home) is None:
        need("a Codex with the shared process (0.170 or later)")
    chats = root / "projects/alpha/chats"
    linked: dict[str, str] = {}
    marks: dict[str, int] = {}
    for tab in (TABS[1], TABS[0]):
        meta_path, marks[tab] = _prompt_until_linked(root, chats, tab, f"probe from {tab}")
        meta = _meta(meta_path)
        assert (meta["terminal"], meta["codex_tab"], meta["terminal_by"], meta["tab_mark"]) == (tab, tab, "mark", "")
        linked[tab] = meta["agent_id"]
    assert len(set(linked.values())) == 2
    shown = {row["id"]: row["agent_id"] for row in client.get("/api/terminal/sessions", params={"fresh": "1"}).json()["sessions"]}
    assert shown == linked | {TABS[2]: ""}          # Codex runs in the third tab too: nobody prompted there, it names nobody
    assert not [path for path in chats.glob("*/meta.json") if TABS[2] in path.read_text(encoding="utf-8")]
    # A linked chat's next prompt prints no mark: no line more than it took to link.
    _turn(root, TABS[1], "one more prompt")
    again = chats / linked[TABS[1]] / "meta.json"
    assert _wait(lambda: _meta(again).get("pending_user_text") == "one more prompt"), _screen(root, TABS[1])
    time.sleep(2)
    assert not _meta(again)["tab_mark"]
    assert _history(root, TABS[1]).count("SP · sp:") == marks[TABS[1]]


@pytest.mark.parametrize("tabs", [()], indirect=True)
def test_a_tab_names_one_chat_when_codex_with_and_without_the_shared_process_follow_each_other(tabs):
    """The two proofs of a tab's chat do not pass through one lock: a Codex started without the
    shared process is proved by its processes (its hook writes its own meta), one under the shared
    process by its mark. In one tab, one after the other, both ways round: the tab names exactly
    one chat — the one that runs in it now — and when that one ends the tab names nobody: the
    chat before it is not back."""
    client, root, work, home = tabs
    tab, chats = TABS[0], root / "projects/alpha/chats"

    def shown() -> str:
        rows = client.get("/api/terminal/sessions", params={"fresh": "1"}).json()["sessions"]
        return next(row["agent_id"] for row in rows if row["id"] == tab)

    def prompt(how: str) -> str:
        """Start Codex ``how`` in the tab and prompt in it; the chat's agent id."""
        known = set(chats.glob("*/meta.json")) if chats.is_dir() else set()
        _start_codex(root, home, tab, how)
        if not how:
            return _meta(_prompt_until_linked(root, chats, tab, "probe shared")[0])["agent_id"]
        _turn(root, tab, f"probe {how}")
        meta_path = _wait(lambda: next((path for path in (chats.glob("*/meta.json") if chats.is_dir() else [])
                                        if path not in known and _meta(path).get("prompt_hook")), None))
        assert meta_path, _screen(root, tab)
        return _meta(meta_path)["agent_id"]

    seen: list[str] = []
    for how in ("--no-daemon", "", "--no-daemon", ""):
        chat = prompt(how)
        assert chat not in seen
        assert _wait(lambda chat=chat: shown() == chat), (how, shown(), seen)
        seen.append(chat)
        _quit_codex(root, tab)
        assert _wait(lambda: shown() == ""), (how, shown(), seen)      # nobody: not this chat, not one before it
