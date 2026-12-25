"""The keep-alive scheduler uses the same verified pane and paste as messages."""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from backend import draftdelivery, msgdeliver, pingstate, termlib

AGENT = "cc-p1ng0001"
CODEX = "codex-aabbcc01"
PANE = "t0000aaaa"
NOW = datetime(2030, 4, 12, 23, 0, 0)
CLAUDE = "─────\n❯ \n─────"
CODEX_SCREEN = "› \n  \x1b[2mstatus\x1b[0m"


def _prepare(root: Path, *, agent: str = AGENT, **overrides: object) -> Path:
    folder = root / "projects" / "alpha" / "chats" / agent
    folder.mkdir(parents=True)
    meta = folder / "meta.json"
    tool = "codex" if agent == CODEX else "claude-code"
    data = {"agent_id": agent, "tool": tool, "message_count": 1,
            "terminal": PANE, "last_answer_at": (NOW - timedelta(minutes=55)).isoformat(),
            "prompt_hook": True, **overrides}
    meta.write_text(json.dumps(data), encoding="utf-8")
    pingstate.enroll(root, agent, enabled=True)
    return meta


def _terminal(monkeypatch, root: Path, agent: str, *, screen: str, change: str = "", wrong_cursor: bool = False,
              during_check=None, after_submit=None, on_submit=None, check_reservation: bool = True) -> list[str]:
    output: list[str] = []
    checked = False
    buffers: dict[str, str] = {}
    pane = {
        "fg": "codex" if agent == CODEX else "claude", "dead": "0", "pid": "123", "in_mode": "0",
        "id": "%1", "session": "$1", "active": "1", "window_active": "1", "linked": "0", "attached": "0",
        "clients": "", "cursor_x": "2", "sync": "0", "input_off": "0",
    }
    glyph = "›" if agent == CODEX else "❯"
    pane["cursor_y"] = str(next((n for n, line in enumerate(screen.split("\n")) if line.lstrip().startswith(glyph)), 0))
    pane["width"] = "80"
    if wrong_cursor:
        pane["cursor_y"] = str(int(pane["cursor_y"]) + 1)
    monkeypatch.setattr(termlib, "tmux_path", lambda: "tmux")
    monkeypatch.setattr(termlib, "get", lambda *_: {"backend": "tmux"})
    monkeypatch.setattr(msgdeliver, "_pane", lambda *_: pane)
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_: "")

    def tmux(_root, *args, input=None, timeout=None):
        command = args[0]
        output.append(command)
        if command == "load-buffer":
            buffers[args[2]] = input
        elif command == "if-shell":
            if on_submit is not None:
                on_submit(timeout)
            buf = args[-2].split()[4]
            payload = buffers.pop(buf)
            if check_reservation:
                state = next(
                    state for path in (root / pingstate.DIRECTORY).glob("*.json")
                    if (state := pingstate.read(path)).get("nonce") == buf.removeprefix("sp-")
                )
                assert state["terminal"] == PANE and state["nonce"] in payload
            assert args[3] == "%1" and f"-b {buf} -t %1 ; send-keys -t %1 Enter" in args[-2]
            if after_submit is not None:
                after_submit()
            return subprocess.CompletedProcess(args, 0, "sent\n")
        return subprocess.CompletedProcess(args, 0, "")

    def tmux_read(_root, *args):
        nonlocal checked
        if during_check is not None and not checked and "load-buffer" in output:
            checked = True
            during_check()
        added = change if "load-buffer" in output else ""
        text = screen.replace("❯ ", "❯ " + added).replace("› ", "› " + added)
        if "-S" in args:
            y = int(args[args.index("-S") + 1])
            text = "\n".join(text.split("\n")[y:])
        return subprocess.CompletedProcess(args, 0, text)

    monkeypatch.setattr(termlib, "tmux", tmux)
    monkeypatch.setattr(termlib, "tmux_read", tmux_read)
    return output


@pytest.mark.parametrize(("agent", "screen"), [(AGENT, CLAUDE), (CODEX, CODEX_SCREEN)])
def test_due_ping_is_recorded_before_the_verified_paste(tmp_path, monkeypatch, agent, screen):
    _prepare(tmp_path, agent=agent)
    calls = _terminal(monkeypatch, tmp_path, agent, screen=screen)
    assert msgdeliver.ping_due(tmp_path, now=NOW) == 1
    assert calls == ["load-buffer", "if-shell"]
    state = pingstate.read(pingstate.state_path(tmp_path, agent))
    assert state["sent_at"] <= NOW.timestamp() < state["expires_at"]
    assert msgdeliver.ping_due(tmp_path, now=NOW + timedelta(minutes=1)) == 0
    assert calls.count("if-shell") == 1


@pytest.mark.parametrize("case", [
    "busy", "just-answered", "quiet", "foreign", "unreadable", "codex-legacy",
    "codex-running", "wrong-cursor", "changed-draft", "disabled", "draft",
])
def test_ping_waits_if_the_terminal_or_time_is_not_ready(tmp_path, monkeypatch, case):
    agent = CODEX if case in ("unreadable", "codex-legacy", "codex-running", "wrong-cursor") else AGENT
    meta = _prepare(tmp_path, agent=agent)
    screen = CODEX_SCREEN if agent == CODEX else CLAUDE
    data = json.loads(meta.read_text(encoding="utf-8"))
    if case == "busy":
        data["pending_turn"] = 2
    elif case == "just-answered":
        data["last_answer_at"] = (NOW - timedelta(minutes=54)).isoformat()
    elif case == "quiet":
        (tmp_path / "settings.json").write_text('{"ping":{"quiet_hours":"22:00-08:00"}}', encoding="utf-8")
    elif case == "foreign":
        data.pop("terminal")
    elif case == "unreadable":
        screen = "Codex has no composer on the screen"
    elif case == "codex-legacy":
        data.pop("prompt_hook")
    elif case == "codex-running":
        screen = "Working (1s · esc to interrupt)\n" + screen
    elif case == "disabled":
        pingstate.enroll(tmp_path, agent, enabled=False)
    elif case == "draft":
        screen = "─────\n❯ please wait\n─────"
    meta.write_text(json.dumps(data), encoding="utf-8")
    calls = _terminal(monkeypatch, tmp_path, agent, screen=screen,
                      change=" another instruction" if case == "changed-draft" else "",
                      wrong_cursor=case == "wrong-cursor")
    assert msgdeliver.ping_due(tmp_path, now=NOW) == 0
    assert "if-shell" not in calls


def test_a_slow_sweep_samples_a_new_time_for_each_ping_reservation(tmp_path, monkeypatch):
    other = "cc-p1ng0002"
    _prepare(tmp_path)
    _prepare(tmp_path, agent=other)
    later = NOW + timedelta(seconds=pingstate.WINDOW_SECONDS + 1)
    clock = SimpleNamespace(current=NOW)
    monkeypatch.setattr(msgdeliver, "datetime", SimpleNamespace(now=lambda: clock.current, fromtimestamp=datetime.fromtimestamp))
    _terminal(monkeypatch, tmp_path, AGENT, screen=CLAUDE, after_submit=lambda: setattr(clock, "current", later))

    assert msgdeliver.ping_due(tmp_path) == 2
    first, second = (pingstate.read(pingstate.state_path(tmp_path, agent)) for agent in (AGENT, other))
    assert first["sent_at"] == NOW.timestamp()
    assert second["sent_at"] == later.timestamp()
    assert second["expires_at"] == later.timestamp() + pingstate.WINDOW_SECONDS


@pytest.mark.parametrize("change", ["expired", "quiet-boundary", "quiet-setting", "nonce", "disabled"])
def test_ping_rechecks_the_live_reservation_and_quiet_hours_after_final_pane_check(tmp_path, monkeypatch, change):
    _prepare(tmp_path)
    clock = SimpleNamespace(current=NOW)
    monkeypatch.setattr(msgdeliver, "datetime", SimpleNamespace(now=lambda: clock.current, fromtimestamp=datetime.fromtimestamp))
    state_path = pingstate.state_path(tmp_path, AGENT)
    settings = tmp_path / "settings.json"
    if change == "quiet-boundary":
        settings.write_text('{"ping":{"quiet_hours":"23:01-08:00"}}', encoding="utf-8")

    def change_before_submit():
        if change == "expired":
            clock.current += timedelta(seconds=pingstate.WINDOW_SECONDS)
        elif change == "quiet-boundary":
            clock.current += timedelta(minutes=1)
        elif change == "quiet-setting":
            settings.write_text('{"ping":{"quiet_hours":"22:00-08:00"}}', encoding="utf-8")
        elif change == "nonce":
            with pingstate.edit(state_path) as state:
                state["nonce"] = "different-reservation"
        else:
            pingstate.enroll(tmp_path, AGENT, enabled=False)

    calls = _terminal(monkeypatch, tmp_path, AGENT, screen=CLAUDE, during_check=change_before_submit,
                      check_reservation=False)
    assert msgdeliver.ping_due(tmp_path) == 0
    assert calls == ["load-buffer", "delete-buffer"]


@pytest.mark.parametrize("limit", ["nonce", "quiet-same-day", "quiet-overnight", "quiet-midnight"])
@pytest.mark.parametrize("remaining", [0, 9, 10, 11])
def test_ping_requires_the_time_margin_at_each_submit(tmp_path, monkeypatch, limit, remaining):
    _prepare(tmp_path)
    clock = SimpleNamespace(current=NOW)
    monkeypatch.setattr(msgdeliver, "datetime", SimpleNamespace(now=lambda: clock.current, fromtimestamp=datetime.fromtimestamp))
    if limit == "nonce":
        deadline = NOW + timedelta(seconds=pingstate.WINDOW_SECONDS)
    else:
        start, end = {
            "quiet-same-day": ("23:01", "23:59"),
            "quiet-overnight": ("23:01", "08:00"),
            "quiet-midnight": ("00:00", "08:00"),
        }[limit]
        settings = {"ping": {"quiet_hours": f"{start}-{end}"}}
        (tmp_path / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        if start == "00:00":
            clock.current = NOW + timedelta(minutes=59)
        deadline = clock.current + timedelta(minutes=1)

    def before_final_check():
        clock.current = deadline - timedelta(seconds=remaining)

    calls = _terminal(monkeypatch, tmp_path, AGENT, screen=CLAUDE, during_check=before_final_check)
    assert msgdeliver.ping_due(tmp_path) == (remaining >= 10)
    assert ("if-shell" in calls) == (remaining >= 10)


def test_disabling_waits_for_the_in_flight_ping(tmp_path, monkeypatch):
    _prepare(tmp_path)
    submitting, release_submit, disabling = Event(), Event(), Event()

    def submit(_timeout):
        submitting.set()
        assert release_submit.wait(3)

    def disable():
        disabling.set()
        pingstate.enroll(tmp_path, AGENT, enabled=False)

    calls = _terminal(monkeypatch, tmp_path, AGENT, screen=CLAUDE, on_submit=submit)
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = workers.submit(msgdeliver.ping_due, tmp_path, now=NOW)
        try:
            assert submitting.wait(2)
            stopped = workers.submit(disable)
            assert disabling.wait(2)
            with pytest.raises(FutureTimeout):
                stopped.result(timeout=0.1)
        finally:
            release_submit.set()
        assert pending.result(timeout=2) == 1
        stopped.result(timeout=2)
    assert msgdeliver.ping_due(tmp_path, now=NOW + timedelta(hours=2)) == 0
    assert calls.count("if-shell") == 1


def test_timed_out_submit_is_bounded_and_is_not_replayed(tmp_path, monkeypatch):
    _prepare(tmp_path)

    def timeout_submit(timeout):
        assert timeout is not None and 0 < timeout <= 2
        raise termlib.TmuxError("simulated submit timeout")

    calls = _terminal(monkeypatch, tmp_path, AGENT, screen=CLAUDE, on_submit=timeout_submit)
    assert msgdeliver.ping_due(tmp_path, now=NOW) == 0
    assert calls == ["load-buffer", "if-shell", "delete-buffer"]
    assert msgdeliver.ping_due(tmp_path, now=NOW + timedelta(seconds=1)) == 0
    assert calls.count("if-shell") == 1


@pytest.mark.parametrize(("case", "kind", "delay"), [
    ("ready", "eligible", 0),
    ("recent-answer", "scheduled", 60),
    ("reserved", "scheduled", 55 * 60),
    ("busy", "waiting_idle", None),
    ("codex-unverified", "waiting_input", None),
    ("external", "unavailable", None),
    ("closed", "unavailable", None),
    ("reused", "unavailable", None),
    ("helper", "unavailable", None),
    ("quiet", "quiet_hours", 9 * 3600),
    ("quiet-margin", "quiet_hours", 9 * 3600 + 9),
    ("disabled", None, None),
])
def test_public_ping_status_projects_only_recorded_inputs(tmp_path, monkeypatch, case, kind, delay):
    from backend import pingstatus

    agent = CODEX if case == "codex-unverified" else AGENT
    meta = _prepare(tmp_path, agent=agent)
    obj = json.loads(meta.read_text(encoding="utf-8"))
    now = NOW
    if case == "recent-answer":
        obj["last_answer_at"] = (now - timedelta(minutes=54)).isoformat()
    elif case == "busy":
        obj["pending_turn"] = 3
    elif case == "codex-unverified":
        obj["prompt_hook"] = False
    elif case == "external":
        obj.pop("terminal")
    elif case == "helper":
        obj["helper"] = True
    elif case in ("quiet", "quiet-margin"):
        if case == "quiet-margin":
            now -= timedelta(seconds=9)
            obj["last_answer_at"] = (now - timedelta(minutes=55)).isoformat()
        (tmp_path / "settings.json").write_text('{"ping":{"quiet_hours":"23:00-08:00"}}', encoding="utf-8")
    elif case == "disabled":
        pingstate.enroll(tmp_path, agent, enabled=False)
    meta.write_text(json.dumps(obj), encoding="utf-8")
    state = pingstate.state_path(tmp_path, agent)
    if case == "reserved":
        nonce, _ = pingstate.envelope()
        assert pingstate.reserve(state, nonce, PANE, now.timestamp(), 55 * 60) is not None
    monkeypatch.setattr(termlib, "rows", lambda *_: [{"id": PANE, "backend": "tmux"}])
    monkeypatch.setattr(termlib, "tmux_panes", lambda *_: {} if case == "closed" else {PANE: {"fg": "claude", "pid": "123"}})
    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *_: "newer chat" if case == "reused" else "")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    got = pingstatus.statuses(tmp_path, now=now)
    if kind is None:
        assert agent not in got
    else:
        assert got[agent]["state"] == kind
        at = got[agent]["next_at"]
        assert (datetime.fromisoformat(at).timestamp() if at else None) == (
            now.timestamp() + delay if delay is not None else None)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_ping_status_route_reads_fresh_enrollment(client, data_root):
    _prepare(data_root, terminal="")
    endpoint = "/api/agents/ping-status"
    response = client.get(endpoint)
    assert response.status_code == 200
    assert response.json()[AGENT] == {"state": "unavailable", "next_at": None}
    pingstate.enroll(data_root, AGENT, enabled=False)
    assert AGENT not in client.get(endpoint).json()


@pytest.mark.parametrize("agent", [AGENT, CODEX])
def test_a_due_ping_reports_the_same_draft_wait_across_retries(tmp_path, monkeypatch, agent):
    from backend import pingstatus

    _prepare(tmp_path, agent=agent)
    fixtures = Path(__file__).parent / "fixtures"
    if agent == CODEX:
        frames = json.loads((fixtures / "codex_composers.json").read_text(encoding="utf-8"))
        screen = frames[-1]["screen"].replace("\x1b[2mAsk Codex to do anything\x1b[0m", "a draft", 1)
        empty = frames[-1]["screen"]
    else:
        frames = json.loads((fixtures / "claude_composers.json").read_text(encoding="utf-8"))
        screen = next(frame["screen"] for frame in frames if frame["name"] == "draft")
        empty = next(frame["screen"] for frame in frames if frame["name"] == "empty")
    calls = _terminal(monkeypatch, tmp_path, agent, screen=screen)
    monkeypatch.setattr(termlib, "rows", lambda *_: [{"id": PANE, "backend": "tmux"}])
    monkeypatch.setattr(termlib, "tmux_panes", lambda *_: {PANE: {"fg": "claude", "pid": "123"}})

    for seconds in (0, 65):
        now = NOW + timedelta(seconds=seconds)
        assert msgdeliver.ping_due(tmp_path, now=now) == 0
        assert pingstatus.statuses(tmp_path, now=now)[agent] == {
            "state": "waiting_draft", "next_at": None,
            "waiting_since": NOW.astimezone().isoformat(), "terminal_id": PANE,
        }
    assert not calls
    assert "sent_at" not in pingstate.read(pingstate.state_path(tmp_path, agent))

    refusal = termlib.operator_revision(tmp_path, PANE), "launch"
    draftdelivery.refuse_editor(tmp_path, PANE, *refusal)
    calls = _terminal(monkeypatch, tmp_path, agent, screen=empty)
    now += timedelta(seconds=60)
    assert msgdeliver.ping_due(tmp_path, now=now) == 1
    assert calls == ["load-buffer", "if-shell"]
    assert not draftdelivery.editor_refused(tmp_path, PANE, *refusal), "the refused draft is gone from the field"
    assert pingstatus.statuses(tmp_path, now=now)[agent]["state"] == "scheduled"


def test_draft_appearing_on_final_check_does_not_spend_the_ping(tmp_path, monkeypatch):
    from backend import pingstatus

    _prepare(tmp_path)
    path = pingstate.state_path(tmp_path, AGENT)
    previous = NOW.timestamp() - 55 * 60
    with pingstate.edit(path) as state:
        state["sent_at"] = previous
    calls = _terminal(monkeypatch, tmp_path, AGENT, screen=CLAUDE, change="operator's draft")
    monkeypatch.setattr(termlib, "rows", lambda *_: [{"id": PANE, "backend": "tmux"}])
    monkeypatch.setattr(termlib, "tmux_panes", lambda *_: {PANE: {"fg": "claude", "pid": "123"}})

    assert msgdeliver.ping_due(tmp_path, now=NOW) == 0
    assert calls == ["load-buffer", "delete-buffer"]
    assert pingstate.read(path)["sent_at"] == previous
    assert pingstatus.statuses(tmp_path, now=NOW)[AGENT]["state"] == "waiting_draft"

    calls = _terminal(monkeypatch, tmp_path, AGENT, screen=CLAUDE)
    assert msgdeliver.ping_due(tmp_path, now=NOW + timedelta(seconds=60)) == 1
    assert calls == ["load-buffer", "if-shell"]


def test_ping_status_reads_the_breadcrumbs_once_for_all_chats(tmp_path, monkeypatch):
    """Several enrolled chats in panes: one read of the breadcrumbs per call,
    and each chat still gets its own occupant verdict from them."""
    from backend import pingstatus

    agents = [AGENT, "cc-p1ng0002", "cc-p1ng0003"]
    for agent in agents:
        _prepare(tmp_path, agent=agent)
    monkeypatch.setattr(termlib, "rows", lambda *_: [{"id": PANE, "backend": "tmux"}])
    monkeypatch.setattr(termlib, "tmux_panes", lambda *_: {PANE: {"fg": "claude", "pid": "123"}})
    reads: list[Path] = []
    crumbs = [{"agent_id": AGENT, "pids": [999, 123], "at": 1.0}]
    monkeypatch.setattr(msgdeliver, "process_breadcrumbs", lambda root: reads.append(root) or crumbs)
    seen: list[str] = []

    def verdict(_crumbs, agent, _pid):
        assert _crumbs is crumbs
        seen.append(agent)
        return "" if agent == AGENT else "another chat"

    monkeypatch.setattr(msgdeliver, "occupant_from_breadcrumbs", verdict)
    got = pingstatus.statuses(tmp_path, now=NOW)
    assert reads == [tmp_path]
    assert sorted(seen) == sorted(agents)
    assert got[AGENT]["state"] != "unavailable"
    assert got["cc-p1ng0002"]["state"] == got["cc-p1ng0003"]["state"] == "unavailable"
