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
import shlex
import shutil
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest

from backend import termlib
from tests import test_terminal
from tests.conftest import need

terminal_env = test_terminal.env

# Tab ids as the server makes them ("t" and eight hex digits): the delivery of messages takes no other.
TABS = ("tdae00001", "tdae00002", "tdae00003")


def _codex_home(tmp_path, work, monkeypatch, model_port: int = 1):
    home = tmp_path / "codex-home"
    home.mkdir()
    for name in list(os.environ):
        if name.startswith(("CODEX_", "CLAUDE_", "OPENAI_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "config.toml").write_text(
        'model_provider = "fixture"\nmodel = "fixture"\ncheck_for_update_on_startup = false\n'
        f'[model_providers.fixture]\nname = "fixture"\nbase_url = "http://127.0.0.1:{model_port}/v1"\n'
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
        age = time.time() - float(_meta(found[0]).get("tab_mark_at") or 0)
        got = tablink.settle(root, found[0])
        print(f"tab {tab}: prompt {attempt}, the mark was {age:.1f} s old when looked for, settled as {got!r}")
        assert got in (tab, ""), f"the chat was linked to another tab: {got}\n{_history(root, tab)}"
        if got == tab:
            return found[0], attempt
        spent.add(found[1])
        time.sleep(1.0)
    raise AssertionError(f"not linked in {hookshared.TAB_MARK_TRIES} prompts\n{_history(root, tab)}")


@pytest.fixture
def watching_env(tmp_path, monkeypatch):
    """As test_terminal's environment, with the server's file watcher running: what the hooks
    write is seen by the server itself, as on the operator's machine."""
    from fastapi.testclient import TestClient

    from backend.server import create_app

    monkeypatch.setenv("SHELL", "/bin/sh")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    (root / "integrations.csv").write_text(f"project,path\nalpha,{work}\n", encoding="utf-8")
    with TestClient(create_app(data_root=root, watch=True)) as client:
        yield client, root, work
    termlib.tmux(root, "kill-server")


@pytest.fixture(params=[TABS])
def tabs(request, tmp_path, monkeypatch):
    """Three SP tabs at their shells; Codex is started in those the parameter names, as the
    operator starts it: ``codex``, nothing more. Words before the tabs ask for more: "watching"
    for the server with its file watcher running, "answering" for a model that answers (the
    repository's local stand-in, scripts/ci/stub_responses.py) — without it the model is out of
    reach and no turn ever ends."""
    if termlib.tmux_path() is None:
        need("tmux")
    if not shutil.which("codex"):
        need("Codex CLI")
    asked = {word for word in request.param if word in ("watching", "answering")}
    start = tuple(word for word in request.param if word not in asked)
    client, root, work = request.getfixturevalue("watching_env" if "watching" in asked else "terminal_env")
    test_terminal._on(client)
    model = None
    if "answering" in asked:
        from tests.conftest import free_port

        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "ci"))
        import stub_responses

        model = stub_responses.serve(free_port(), str(tmp_path / "model.log"))
        threading.Thread(target=model.serve_forever, daemon=True).start()
    home = _codex_home(tmp_path, work, monkeypatch, model.server_address[1] if model else 1)
    # The project's own hooks, as Setup writes them, into this test's data folder.
    hook = Path(__file__).resolve().parents[2] / "scripts/hooks/claude-code-capture.py"
    command = f'{json.dumps(sys.executable)} {json.dumps(str(hook))} --project alpha --data-root {json.dumps(str(root))} --tool codex'
    # Stop closes pending_turn before it claims queued messages. Signal only
    # after the real hook exits, without changing its stdout or the product.
    stop = f"{command} && printf . >> {shlex.quote(str(home / 'stops'))}"
    (work / ".codex").mkdir(exist_ok=True)
    (work / ".codex/hooks.json").write_text(json.dumps({"hooks": {
        event: [{"hooks": [{"type": "command", "command": f"{cmd} || exit 0"}]}]
        for event, cmd in (("SessionStart", command), ("UserPromptSubmit", command), ("Stop", stop))
    }}), encoding="utf-8")
    try:
        for tab in TABS:
            monkeypatch.setenv("SP_TERMINAL", tab)
            termlib.put(root, {"id": tab, "backend": "tmux", "kind": "shell", "project": "alpha"})
            started = termlib.tmux(root, "new-session", "-d", "-s", termlib.PREFIX + tab, "-c", str(work), "/bin/sh", "-i")
            assert started.returncode == 0, started.stderr
            if tab in start:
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
        if model is not None:
            model.shutdown()
            model.server_close()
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


def _naming(chats, tab: str) -> list[str]:
    """Every chat whose meta says the tab is its own — the files, not what the pages choose to show."""
    return sorted(path.parent.name for path in (chats.glob("*/meta.json") if chats.is_dir() else [])
                  if tab in (_meta(path).get("terminal"), _meta(path).get("codex_tab")))


def _links(chats: Path) -> dict[str, dict]:
    """For a failure's text: what each chat's meta says of its mark and its tab."""
    keys = (
        "tab_mark", "tab_mark_at", "tab_mark_tries", "terminal", "terminal_by",
        "terminal_mark_at", "terminal_turn_at", "tab_program", "tool",
    )
    return {path.parent.name: {key: _meta(path).get(key) for key in keys if key in _meta(path)}
            for path in sorted(chats.glob("*/meta.json"))}


def _proofs(root: Path, agent: str) -> dict[str, tuple[bool, str]]:
    """For a failure's text: per tab, is the chat proved in it by a mark, and what the processes
    above its hook say (the two proofs the server types by)."""
    from backend import msgdeliver, termlib

    meta, crumbs = msgdeliver.chat_meta(root, agent), msgdeliver.process_breadcrumbs(root)
    return {sid: (msgdeliver.proved_by_mark(meta, int(pane["pid"])),
                  msgdeliver.occupant_from_breadcrumbs(crumbs, agent, int(pane["pid"])))
            for sid, pane in termlib.tmux_panes(root).items() if pane["pid"].isdecimal()}


@pytest.mark.parametrize("tabs", [("watching", "answering", TABS[0], TABS[1])], indirect=True)
def test_the_server_links_a_codex_tab_by_itself_and_types_a_message_into_it(tabs, monkeypatch):
    """The product's own path, nobody calling the link by hand: the hook writes the chat's meta,
    the server's file watcher sees it, the server reads the tabs' screens and links the chat. A
    prompt in the SECOND tab: that tab shows the chat within three prompts, exactly one chat's meta
    names it, and the first tab — Codex in it, no prompt — names nobody. Then a message for the chat
    is typed by the server the way it types every message (a bracketed paste and Enter in one tmux
    command): it comes to that chat as a turn."""
    client, root, work, home = tabs
    if _shared_process(home) is None:
        need("a Codex with the shared process (0.170 or later)")
    from backend import hookshared, tablink

    tab, chats = TABS[1], root / "projects/alpha/chats"

    def shown(which: str) -> str:
        rows = client.get("/api/terminal/sessions", params={"fresh": "1"}).json()["sessions"]
        return next(row["agent_id"] for row in rows if row["id"] == which)

    for attempt in range(1, hookshared.TAB_MARK_TRIES + 1):
        _turn(root, tab, f"probe {attempt}")
        if _wait(lambda: shown(tab), 40):
            break
    agent = shown(tab)
    assert agent, (f"not linked by the server in {hookshared.TAB_MARK_TRIES} prompts; "
                   f"marks it could not look for: {tablink.unread_marks(root, 0)}; the chats: {_links(chats)}\n{_history(root, tab)}")
    print(f"linked by the server itself at prompt {attempt}")
    assert _naming(chats, tab) == [agent] and shown(TABS[0]) == "" and _naming(chats, TABS[0]) == []
    meta = _meta(chats / agent / "meta.json")
    assert (meta["terminal"], meta["terminal_by"], meta["tab_mark"]) == (tab, "mark", "")

    _verify_terminal_delivery(root, home, chats, agent, tab, monkeypatch, turns=attempt)


def _verify_terminal_delivery(root, home, chats, agent, tab, monkeypatch, *, turns: int):
    # The server types into a tab when Codex's own way in (the shared process's socket) cannot be
    # reached; here that is arranged where the server finds the socket, and the rest is the
    # server's own delivery, begun where it begins for every message.
    from backend import codexdelivery, hookshared, msgdeliver, msgledger

    monkeypatch.setattr(codexdelivery, "_control_socket", lambda: home / "no-such-socket.sock")
    # Only the target tab receives prompts in these two probes.
    stops = home / "stops"
    assert turns > 0
    meta_path = chats / agent / "meta.json"
    assert _wait(lambda: _completed_prompt(_meta(meta_path), turns), 60), (
        _links(chats), _meta(meta_path).get("pending_turn"), _screen(root, tab)[-600:])
    assert _wait(lambda: stops.exists() and stops.stat().st_size == turns, 60), _screen(root, tab)

    def idle() -> bool:
        sid, pane, why = msgdeliver._check(root, agent, idle_only=True, terminal_sid=tab)
        return sid == tab and pane is not None and not why

    assert _wait(idle, 60), (_proofs(root, agent), _screen(root, tab)[-600:])
    row = msgledger.add(root, project="alpha", from_agent="cc-0a0a0a0a", to_agent=agent, text="advice for the chat in this tab")
    tries: list[tuple[bool, str]] = []

    def delivered() -> str:
        via = msgledger.find(root, row["id"])["delivered_via"]
        if not via:
            tries.append(msgdeliver.try_delivery(root, row["id"]))
        return via

    assert _wait(delivered, 60) == "terminal", (tries[-3:], _proofs(root, agent), _screen(root, tab)[-300:])
    notice = msgledger.terminal_text(row)
    assert _wait(lambda: stops.stat().st_size > turns, 60), _screen(root, tab)
    received = [
        (path.parent.name, prompt) for path in chats.glob("*/chat.md")
        for _, _, prompt, _ in hookshared.chat_turns(path) if row["id"] in prompt
    ]
    assert received == [(agent, msgledger.wrap(row, notice))], (received, _screen(root, tab)[-600:])
    assert _meta(chats / agent / "meta.json")["message_count"] == turns + 1


def _completed_prompt(meta: dict, expected: int) -> dict:
    # Until the new prompt opens, the previous turn also has no pending_turn.
    return meta if meta.get("message_count") == expected and "pending_turn" not in meta else {}


def test_origin_without_a_pending_turn_does_not_signal_completion():
    origin = {"prompt_hook": True, "message_count": 0}
    assert not _completed_prompt(origin, 1)
    opened = origin | {"message_count": 1, "pending_turn": 1}
    assert not _completed_prompt(opened, 1)
    closed = origin | {"message_count": 1}
    assert _completed_prompt(closed, 1) == closed
    assert not _completed_prompt(closed, 2)
    assert not _completed_prompt({"message_count": 3}, 2)
    assert not _completed_prompt({"message_count": 2, "pending_turn": 2}, 2)
    assert _completed_prompt({"message_count": 2}, 2)


@pytest.mark.parametrize("tabs", [("answering", TABS[0], TABS[1])], indirect=True)
def test_an_unmarked_chat_under_the_shared_process_never_claims_or_types_into_the_first_tab(tabs, monkeypatch):
    """Negative guarantee under a real shared Codex app-server: when a prompt
    runs in the second tab without its mark being accepted, the hook's
    breadcrumb carries ``shared_daemon: true`` and the first tab's ancestry,
    yet no consumer — terminal list, tab strip, occupancy check, or fallback
    terminal typing (even with a stale ``terminal`` / ``codex_tab`` pointing at
    the first tab) — ever attaches the chat to or types into the first tab."""
    client, root, work, home = tabs
    if _shared_process(home) is None:
        need("a Codex with the shared process (0.170 or later)")
    from backend import codexdelivery, hookshared, msgdeliver, msgledger, pingstate, pingstatus, tablink
    from backend.file_safety import atomic_write_json

    chats = root / "projects/alpha/chats"
    _turn(root, TABS[1], "unmarked shared probe")
    meta_path = _wait(
        lambda: next(
            (p for p in (chats.glob("*/meta.json") if chats.is_dir() else []) if _meta(p).get("prompt_hook")),
            None,
        ),
        60,
    )
    assert meta_path, _screen(root, TABS[1])
    meta = _wait(lambda: _completed_prompt(_meta(meta_path), 1), 60)
    assert meta, _screen(root, TABS[1])[-600:]
    agent = str(meta["agent_id"])
    assert meta.get("terminal_by") != "mark"

    crumbs = tablink.process_breadcrumbs(root)
    own = [c for c in crumbs if c.get("agent_id") == agent]
    assert own and all(c.get("shared_daemon") is True for c in own), own

    panes = termlib.tmux_panes(root)
    first_pid = int(panes[TABS[0]]["pid"])
    assert tablink.occupant_why(root, agent, first_pid) == tablink.WHY_SHARED_DAEMON

    # Even if stale metadata points at the first tab, every consumer rejects it.
    with hookshared.locked(meta_path) as held:
        assert held
        stale = _meta(meta_path) | {"terminal": TABS[0], "codex_tab": TABS[0]}
        atomic_write_json(meta_path, stale)
    pingstate.enroll(root, agent, enabled=True)

    sessions = {
        row["id"]: row["agent_id"]
        for row in client.get("/api/terminal/sessions", params={"fresh": "1"}).json()["sessions"]
    }
    assert sessions[TABS[0]] == "" and sessions[TABS[1]] == "", sessions
    strip = client.get("/api/terminal/tabs").json()["tabs"]
    assert strip[TABS[0]]["agent_id"] == "" and strip[TABS[1]]["agent_id"] == "", strip
    assert msgdeliver._codex_terminal(root, agent) == ""
    assert msgdeliver._draft_connection(root, TABS[0], agent, panes[TABS[0]]) is None
    # Record the exact pane observation used by the status check. Another
    # list-panes call after a timeout can already show a healthy terminal.
    with patch.object(pingstatus, "_status", wraps=pingstatus._status) as status:
        state = pingstatus.statuses(root)[agent]["state"]
        observed = status.call_args.args[6].get(TABS[0])
        assert state == "waiting_input", (observed, _meta(meta_path).get("terminal"))

    monkeypatch.setattr(codexdelivery, "_control_socket", lambda: home / "no-such-socket.sock")
    before_first = _screen(root, TABS[0])
    row = msgledger.add(
        root, project="alpha", from_agent="cc-0a0a0a0a", to_agent=agent, text="never type into tab one",
    )
    assert msgdeliver.try_terminal(root, row["id"]) == (False, msgdeliver.WHY_NO_TERMINAL), _proofs(root, agent)
    assert msgdeliver.try_delivery(root, row["id"]) == (False, codexdelivery.SOCKET_UNAVAILABLE), _proofs(root, agent)
    assert msgledger.find(root, row["id"])["delivered_via"] == ""
    assert row["id"] not in _screen(root, TABS[0]) and _screen(root, TABS[0]) == before_first


@pytest.mark.parametrize("tabs", [("watching", "answering", TABS[0], TABS[1])], indirect=True)
def test_the_server_links_a_codex_tab_by_its_turn_when_no_mark_is_printed_and_types_only_there(tabs, monkeypatch):
    """Real Codex under its shared daemon with TAB_MARK_TRIES exhausted: the next operator prompt
    prints zero hook mark line on the screen, yet the server's file watcher reads the real ANSI
    screen (capture-pane -p -e -J -S -200), matches the allowlisted user prompt bubble on the
    second tab, shows the chat on the second tab in both sessions and tab strip (never the first
    tab), stores zero prompt text in meta.json after the turn ends, and delivers only to that chat."""
    client, root, work, home = tabs
    if _shared_process(home) is None:
        need("a Codex with the shared process (0.170 or later)")
    from backend import hookshared, tablink

    tab, chats = TABS[1], root / "projects/alpha/chats"

    def shown(which: str) -> str:
        rows = client.get("/api/terminal/sessions", params={"fresh": "1"}).json()["sessions"]
        return next(row["agent_id"] for row in rows if row["id"] == which)

    _turn(root, tab, "initial warmup prompt")
    assert _wait(lambda: shown(tab), 60), _history(root, tab)
    agent = shown(tab)
    meta_path = chats / agent / "meta.json"
    assert _wait(
        lambda: _completed_prompt(_meta(meta_path), 1).get("terminal_by") == "mark",
        60,
    ), (_links(chats), _screen(root, tab)[-600:])

    # Simulate an unlinked chat that has exhausted its TAB_MARK_TRIES budget (e.g. server was down).
    marks_before = _history(root, tab).count("SP · sp:")
    assert marks_before >= 1
    with hookshared.locked(meta_path):
        exhausted = _meta(meta_path) | {
            "terminal": "",
            "codex_tab": "",
            "terminal_by": "",
            "tab_mark": "",
            "tab_mark_tries": hookshared.TAB_MARK_TRIES,
        }
        meta_path.write_text(json.dumps(exhausted), encoding="utf-8")
    assert _wait(lambda: shown(tab) == "", 20), shown(tab)

    prompt_text = "fourth operator turn without hook mark"
    _turn(root, tab, prompt_text)
    assert _wait(lambda: shown(tab) == agent, 40), (_links(chats), _history(root, tab))
    meta = _wait(lambda: _completed_prompt(_meta(meta_path), 2), 60)
    assert meta, _screen(root, tab)[-600:]

    assert _history(root, tab).count("SP · sp:") == marks_before
    assert (meta["terminal"], meta["codex_tab"], meta["terminal_by"]) == (tab, tab, "turn")
    assert isinstance(meta.get("terminal_turn_at"), (int, float))
    assert prompt_text not in meta_path.read_text(encoding="utf-8")
    assert shown(TABS[0]) == "" and _naming(chats, TABS[0]) == []
    strip = client.get("/api/terminal/tabs").json()["tabs"]
    assert strip[tab]["agent_id"] == agent and strip[TABS[0]]["agent_id"] == "", strip

    panes = termlib.tmux_panes(root)
    assert tablink.TURN_ALLOWS_TYPING is True
    assert tablink.occupant_why(root, agent, int(panes[tab]["pid"]), tid=tab) == ""
    _verify_terminal_delivery(root, home, chats, agent, tab, monkeypatch, turns=2)
