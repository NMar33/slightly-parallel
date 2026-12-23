"""Why an agent's tab stands still (stall.py): every state of a
tab against every fact that makes a reason, from one table. The control the
table holds: an agent that finished its turn and waits for the operator, with
nothing waiting for it, is never a stall. Every record is invented."""

from __future__ import annotations

import itertools
from datetime import datetime

import pytest

from backend import stall

NOW = datetime(2026, 12, 17, 12, 0, 0).timestamp()
HOUR = 3600.0


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


@pytest.fixture(autouse=True)
def _fresh():
    stall.forget()
    yield
    stall.forget()


def item(state: str, **more) -> dict:
    return {"id": "t1", "agent_id": "cc-aaaa0001", "state": state, "last_output": NOW - HOUR, **more}


TURN_OVER = {"last_active": iso(NOW - 2 * HOUR), "last_stop": iso(NOW - HOUR)}
IN_TURN = {"last_active": iso(NOW - 10), "last_stop": iso(NOW - HOUR)}


def expected(state: str, screen: str, offline: bool, link: dict | None, message: bool, work: bool) -> str | None:
    """The rule, written from the guarantee alone."""
    if state in ("ended", "asleep"):
        return None
    if state == "shell":
        return "not_running"
    if screen == "login":
        return "signin"
    if screen in ("update", "trust", "permission"):
        return "question"
    if offline:
        return "offline"
    if state != "waiting" or link is not TURN_OVER or work:
        return None
    return "asleep" if message else None


CASES = list(itertools.product(
    ["working", "waiting", "running", "shell", "ended", "asleep"],      # the tab's state
    ["", "login", "update", "trust", "permission"],                     # what its screen asks
    [False, True],                                                      # the network check fails
    [None, TURN_OVER, IN_TURN],                                         # the chat's turn
    [False, True],                                                      # a message waits 2 h
    [False, True],                                                      # work of the turn still runs
))


@pytest.mark.parametrize(("state", "screen", "offline", "link", "message", "work"), CASES)
def test_every_state_against_every_reason(state, screen, offline, link, message, work) -> None:
    extra = {}
    if screen == "permission":
        extra["agent_permission"] = {"text": "Run tests?", "kind": "permission"}
    elif screen:
        extra["startup_question"] = screen
    # «work of the turn still runs» means a process started during the turn (not an unrelated post-Stop process).
    turn_proc_at = (NOW - 2 * HOUR + 60) if link is TURN_OVER else (NOW - 60)
    got = stall.reason(item(state, **extra), link=link, now=NOW,
                       offline_since=NOW - 300 if offline else None,
                       waiting_since=NOW - 2 * HOUR if message else None,
                       processes=lambda _since, _until=None: {4242: turn_proc_at} if work else {})
    want = expected(state, screen, offline, link, message, work)
    assert (got or {}).get("code") == want, (state, screen, offline, link, message, work, got)


def test_ordinary_waiting_for_the_operator_is_never_a_stall() -> None:
    """The turn is over, nothing runs, nothing waits for the agent — for a day."""
    got = stall.reason(item("waiting", last_output=NOW - 24 * HOUR), link=TURN_OVER, now=NOW,
                       offline_since=None, waiting_since=None, processes=lambda _s: {})
    assert got is None


def test_a_message_waits_but_the_tab_moved_lately_is_not_yet_a_stall() -> None:
    got = stall.reason(item("waiting", last_output=NOW - 60), link=TURN_OVER, now=NOW,
                       offline_since=None, waiting_since=NOW - 2 * HOUR, processes=lambda _s: {})
    assert got is None
    got = stall.reason(item("waiting", last_output=NOW - stall.QUIET_S - 1), link=TURN_OVER, now=NOW,
                       offline_since=None, waiting_since=NOW - stall.QUIET_S - 1, processes=lambda _s: {})
    assert got is not None and got["code"] == "asleep" and got["why"] == "message_waits"


def test_background_work_the_turn_ended_on_finished_and_no_turn_began(monkeypatch) -> None:
    """The 10 Dec case: the agent ended its turn on «waiting for the tests»;
    the tests started inside the turn, were observed before/at Stop, ended,
    and no turn came. With nothing waiting for it."""
    turn_start = NOW - 2 * HOUR
    turn_stop = NOW - HOUR
    running = {"pids": {4242: turn_start + 300}}
    alive = {"yes": True}
    monkeypatch.setattr(stall, "_alive", lambda _left: alive["yes"])

    def probe(_since: float, _until: float | None = None) -> dict:
        return dict(running["pids"])

    def ask(at: float, link: dict = TURN_OVER, state: str = "waiting") -> dict | None:
        return stall.reason(item(state), link=link, now=at, offline_since=None, waiting_since=None, processes=probe)

    # Observed alive during the turn before Stop.
    assert ask(turn_stop - 10, {"last_active": iso(turn_start), "last_stop": ""}, state="working") is None
    # Still running after Stop -> not asleep.
    assert ask(NOW) is None
    running["pids"], alive["yes"] = {}, False
    assert ask(NOW + 60) is None  # ended a minute ago
    got = ask(NOW + 60 + stall.WOKE_S)
    assert got is not None and got["code"] == "asleep" and got["why"] == "background_ended"
    # A new turn (Claude Code and Codex start one themselves when their work ends): not asleep.
    assert ask(NOW + 60 + stall.WOKE_S, {"last_active": iso(NOW + 120), "last_stop": iso(NOW + 180)}) is None


def test_a_tab_with_no_agent_has_no_reason() -> None:
    assert stall.reason({"id": "t1", "state": "shell"}, link=None, now=NOW, offline_since=NOW,
                        waiting_since=None) is None


def test_the_order_of_reasons_on_one_tab() -> None:
    """Not running before sign-in before a question before no network before asleep."""
    both = item("waiting", startup_question="login", agent_permission={"text": "x"})
    assert stall.reason(both, link=TURN_OVER, now=NOW, offline_since=NOW, waiting_since=NOW - 2 * HOUR)["code"] == "signin"
    asked = item("waiting", agent_permission={"text": "Allow?"})
    assert stall.reason(asked, link=TURN_OVER, now=NOW, offline_since=NOW, waiting_since=None)["code"] == "question"
    assert stall.reason(item("waiting"), link=TURN_OVER, now=NOW, offline_since=NOW - 10,
                        waiting_since=NOW - 2 * HOUR, processes=lambda _s: {})["code"] == "offline"


def test_a_message_just_sent_to_a_quiet_tab_is_not_yet_a_stall() -> None:
    """The tab has been quiet for two hours, but the message came five minutes ago: it waits half an hour first."""
    got = stall.reason(item("waiting", last_output=NOW - 2 * HOUR), link=TURN_OVER, now=NOW,
                       offline_since=None, waiting_since=NOW - 300, processes=lambda _s: {})
    assert got is None


def test_process_started_after_stop_or_first_seen_late_never_causes_asleep(tmp_path) -> None:
    """A real child process started AFTER Stop (or first seen long
    after Stop without an in-turn observation) must never trigger asleep/background_ended."""
    import os
    import subprocess
    import sys

    now = datetime.now().timestamp()
    link = {"last_active": iso(now - 3600), "last_stop": iso(now - 1800)}
    tab = {"id": "t-r1", "agent_id": "cc-r1000001", "state": "waiting", "last_output": now - 3600}
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        items_1 = [dict(tab)]
        stall.annotate(tmp_path, items_1, {"t-r1": link}, {"t-r1": os.getpid()}, now)
        assert "stall" not in items_1[0]
    finally:
        child.terminate()
        child.wait(timeout=5)
    items_2 = [dict(tab)]
    stall.annotate(tmp_path, items_2, {"t-r1": link}, {"t-r1": os.getpid()}, now + 1)
    assert "stall" not in items_2[0]
    items_3 = [dict(tab)]
    stall.annotate(tmp_path, items_3, {"t-r1": link}, {"t-r1": os.getpid()}, now + 1 + stall.WOKE_S + 2)
    assert "stall" not in items_3[0], items_3[0]

    # Even if a process had create_time inside [began, stopped], a FIRST inspection
    # 30 minutes after Stop with no in-turn observation cannot claim it was left at Stop.
    stall.forget()
    procs = {9991: now - 2400}
    assert stall.reason(tab, link=link, now=now, offline_since=None, waiting_since=None,
                        processes=lambda _s, _u=None: dict(procs)) is None
    procs.clear()
    assert stall.reason(tab, link=link, now=now + 1, offline_since=None, waiting_since=None,
                        processes=lambda _s, _u=None: dict(procs)) is None
    assert stall.reason(tab, link=link, now=now + 1 + stall.WOKE_S + 2, offline_since=None, waiting_since=None,
                        processes=lambda _s, _u=None: dict(procs)) is None


def test_unknown_process_table_never_causes_asleep() -> None:
    """processes=None or probe returning None means unknown — never asleep."""
    for probe in (None, lambda _s, _u=None: None):
        got = stall.reason(
            item("waiting", last_output=NOW - 2 * HOUR),
            link=TURN_OVER,
            now=NOW,
            offline_since=None,
            waiting_since=NOW - 2 * HOUR,
            processes=probe,
        )
        assert got is None


def test_random_schedules_only_mark_asleep_when_positively_proven(monkeypatch) -> None:
    """Generative schedule test: random sequences of turn start, processes created
    before/during/after Stop, in-turn/at-stop/late inspections, unknown probes,
    and waiting messages. «asleep» is reported ONLY when positively proven."""
    import random

    rng = random.Random(20261217)
    for trial in range(80):
        stall.forget()
        t0 = NOW - 10_000.0
        began = t0 + rng.randint(100, 500)
        stopped = began + rng.randint(20, 600)
        # Build 0..3 processes with start/end across before-turn, in-turn, after-stop.
        procs: list[tuple[int, float, float]] = []
        for idx in range(rng.randint(0, 3)):
            kind = rng.choice(["before", "during", "after"])
            if kind == "before":
                ps = began - rng.randint(50, 500)
            elif kind == "during":
                ps = rng.uniform(began, stopped)
            else:
                ps = stopped + rng.randint(5, 1200)
            pe = ps + rng.randint(10, 1500)
            procs.append((5000 + idx, ps, pe))

        has_msg = rng.choice([True, False])
        msg_at = (stopped + rng.randint(0, 200)) if has_msg else None
        probe_fails = rng.choice([False, False, False, True])

        in_turn_inspected = rng.choice([True, False])
        at_stop_inspected = rng.choice([True, False])
        late_times = sorted(stopped + rng.randint(120, 4000) for _ in range(4))

        cur_time = [began]

        def live_at(ts: float, since: float, _procs=procs) -> dict[int, float]:
            return {pid: ps for pid, ps, pe in _procs if ps >= since - 1 and ps <= ts < pe}

        monkeypatch.setattr(
            stall,
            "_alive",
            lambda left, _procs=procs, _cur=cur_time: any(
                ps <= _cur[0] < pe for pid, ps, pe in _procs if pid in left
            ),
        )

        def probe(since: float, until: float | None = None, _fails=probe_fails, _cur=cur_time, _live=live_at):
            if _fails:
                return None
            out = _live(_cur[0], since)
            if until is not None:
                out = {pid: ps for pid, ps in out.items() if ps <= until + 1}
            return out

        observed_in_turn: set[int] = set()
        if in_turn_inspected:
            t_in = rng.uniform(began, stopped)
            cur_time[0] = t_in
            stall.reason(
                item("working", last_output=t_in),
                link={"last_active": iso(began), "last_stop": ""},
                now=t_in,
                offline_since=None,
                waiting_since=None,
                processes=probe,
            )
            if not probe_fails:
                observed_in_turn = {pid for pid, ps, pe in procs if began - 1 <= ps <= t_in < pe}

        inspections: list[float] = []
        if at_stop_inspected:
            inspections.append(stopped + rng.uniform(1, stall.STOP_OBSERVE_WINDOW_S - 1))
        inspections.extend(late_times)
        inspections.sort()

        # Independent oracle from the guarantee alone.
        oracle_left: set[int] | None = None
        oracle_gone: float | None = None
        link = {"last_active": iso(began), "last_stop": iso(stopped)}
        for t in inspections:
            cur_time[0] = t
            got = stall.reason(
                item("waiting", last_output=stopped),
                link=link,
                now=t,
                offline_since=None,
                waiting_since=msg_at if (msg_at is not None and msg_at <= t) else None,
                processes=probe,
            )
            if probe_fails:
                assert got is None, (trial, t, got)
                continue
            any_live_now = live_at(t, began)
            turn_live_now = {pid for pid, ps in any_live_now.items() if began - 1 <= ps <= stopped + 1}
            if oracle_left is None:
                if in_turn_inspected:
                    oracle_left = {
                        pid for pid in turn_live_now
                        if pid in observed_in_turn or (t - stopped <= stall.STOP_OBSERVE_WINDOW_S)
                    }
                elif t - stopped <= stall.STOP_OBSERVE_WINDOW_S:
                    oracle_left = set(turn_live_now)
                else:
                    oracle_left = set()
            if oracle_left and oracle_gone is None:
                if not any(ps <= t < pe for pid, ps, pe in procs if pid in oracle_left):
                    oracle_gone = t
            if any_live_now:
                want_why = None
            elif oracle_left and oracle_gone is not None and t - oracle_gone >= stall.WOKE_S:
                want_why = "background_ended"
            elif msg_at is not None and t - msg_at >= stall.QUIET_S and t - stopped >= stall.QUIET_S:
                want_why = "message_waits"
            else:
                want_why = None
            assert (got or {}).get("why") == want_why, (trial, t, procs, got, want_why)


def test_startup_question_decides_by_active_form_at_cursor_not_history_or_order() -> None:
    """Active form at cursor wins over scrollback history and check order."""
    from backend import termlib

    both = "Welcome to Codex\nSign in with ChatGPT\nUpdate available\nUpdate now\nSkip until next version"
    # Cursor inside the update block -> update; cursor inside the login block -> login.
    assert termlib.startup_question(both, "codex", 3, 2) == "update"
    assert termlib.startup_question(both, "codex", 1, 2) == "login"

    # Reversed order on screen: login below update, cursor in login -> login (not update).
    flipped = "Update available\nUpdate now\nSkip until next version\nWelcome to Codex\nSign in with ChatGPT"
    assert termlib.startup_question(flipped, "codex", 4, 2) == "login"
    assert termlib.startup_question(flipped, "codex", 1, 2) == "update"

    # Login banner left in scrollback history above an active composer with a draft -> NOT login.
    with_draft = "Welcome to Codex\nSign in with ChatGPT\n" + "history\n" * 12 + "› my draft"
    assert termlib.startup_question(with_draft, "codex", 14, 10) == ""

    # Login banner left in history above plain output (no active form at cursor) -> NOT login.
    in_history = "Welcome to Codex\nSign in with ChatGPT\n" + "history\n" * 12 + "done"
    assert termlib.startup_question(in_history, "codex", 14, 4) == ""

    # Real Codex sign-in screen (cursor parked below blank lines -> clamps into the form).
    real_codex_signin = (
        "  Welcome to Codex, OpenAI's command-line coding agent\n\n"
        "  Choose how you want to use Codex.\n\n"
        "> 1. Sign in with ChatGPT\n"
        "     Usage included with Plus, Pro, Business, and Enterprise plans\n"
        "  2. Sign in with Device Code\n"
        "  3. Sign in another way\n\n"
        "  Press enter to continue\n"
        + "\n" * 10
    )
    assert termlib.startup_question(real_codex_signin, "codex", 18, 2) == "login"
    # Single-line weakening: drop the choice phrase -> no login.
    assert termlib.startup_question(real_codex_signin.replace("Sign in with ChatGPT", "Hello"), "codex", 18, 2) == ""

    # Real Claude Code 2.1 sign-in screen: active -> login; moved into history -> "".
    claude_login = "Use the URL below to sign in:\nhttps://example.invalid/login\nPaste code here >"
    assert termlib.startup_question(claude_login, "claude-code", 2, 17) == "login"
    assert termlib.startup_question(claude_login + "\n" + "output\n" * 8 + "❯ my draft", "claude-code", 11, 10) == ""


def test_delivery_and_listing_agree_across_transitions_and_initial_send(tmp_path, monkeypatch) -> None:
    """_LAST drops vanished agents immediately, retry_waiting and
    POST /api/messages both refresh from the single stall source without requiring
    anyone to open the tab list, and transport's specific prompt codes stay intact."""
    from fastapi.testclient import TestClient

    from backend import msgdeliver, msgledger, termlib
    from backend.server import create_app

    root = tmp_path / "data"
    root.mkdir()
    agent = "cc-deliv001"

    # 1. annotate([]) clears a vanished agent immediately (no 120s lingering).
    shell_item = {"id": "ts1", "agent_id": agent, "state": "shell", "last_output": NOW}
    stall.annotate(root, [dict(shell_item)], {}, {}, NOW)
    assert stall.wait_code(root, agent, now_s=NOW + 1) == "stall_not_running"
    stall.annotate(root, [], {}, {}, NOW + 2)
    assert stall.wait_code(root, agent, now_s=NOW + 3) == ""

    # 2. retry_waiting refreshes via the same listing source across [] -> shell -> [] -> waiting.
    msgledger.messagedb.initialize(root)
    msg_row = msgledger.add(root, project="alpha", from_agent="operator", to_agent=agent, text="check delivery")
    phase = {"items": []}

    def fake_listing(data_root, **_options):
        items = [dict(x) for x in phase["items"]]
        stall.annotate(data_root, items, {}, {}, NOW + 10)
        return items

    monkeypatch.setattr(termlib, "listing", fake_listing)
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda _r, _mid: (False, msgdeliver.WHY_INPUT))
    msgdeliver._backoff.clear()

    expected_seq = [
        ([], "draft"),
        ([shell_item], "stall_not_running"),
        ([], "draft"),
        ([{"id": "ts1", "agent_id": agent, "state": "waiting", "last_output": NOW}], "draft"),
    ]
    for rows, want in expected_seq:
        phase["items"] = rows
        msgdeliver.retry_waiting(root)
        found = msgledger.find(root, msg_row["id"])
        assert found is not None and found["wait_reason"] == want, (rows, found)

    # 3. Initial POST /api/messages carries the fresh stall reason right away (no prior UI open).
    stall.forget()
    phase["items"] = [shell_item]
    app = create_app(data_root=root, watch=False, run_monitor=False)
    monkeypatch.setattr(msgdeliver, "chat_meta", lambda _r, a: {"agent_id": a, "project": "alpha"})
    with TestClient(app) as client:
        resp = client.post("/api/messages", json={"to": agent, "text": "hello on shell"})
        assert resp.status_code == 201, resp.text
        assert resp.json()["message"]["wait_reason"] == "stall_not_running"

    # 4. Specific transport codes (startup/permission/action) are not overwritten by stall_*.
    assert msgdeliver.delivery_wait_reason(root, agent, msgdeliver.WHY_STARTUP) == "startup"
    assert msgdeliver.delivery_wait_reason(root, agent, msgdeliver.WHY_PERMISSION) == "permission"
    assert msgdeliver.delivery_wait_reason(root, agent, msgdeliver.WHY_ACTION) == "action"


def test_network_check_defaults_on_and_follows_active_root_across_swap(tmp_path) -> None:
    """Network check defaults and data-root swap behaviour:
    - agent.network_check defaults to True;
    - netcheck.step reads whichever root is currently active on the server;
    - swap_data_root(root_b) resets offline state immediately and stops probing when B is off;
    - an in-flight probe interrupted by swap_data_root cannot write back stale offline state."""
    from fastapi.testclient import TestClient

    from backend import app_settings, netcheck
    from backend.server import create_app

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    netcheck.reset()

    # Default is ON on a fresh root.
    assert app_settings.load(root_b)["agent.network_check"] is True
    app_settings.save(root_a, {"agent.network_check": True, "agent.network_check_hosts": "example.invalid:443"})
    app_settings.save(root_b, {"agent.network_check": False, "agent.network_check_hosts": "example.invalid:443"})

    calls: list[tuple[str, int]] = []

    def fail_connect(addr, timeout=2.0):
        calls.append(addr)
        raise OSError("network unreachable (stub)")

    app = create_app(data_root=root_a, watch=False, run_monitor=False)
    with TestClient(app):
        current_root = lambda: app.state.store.data_root  # noqa: E731
        netcheck.step(current_root, connect=fail_connect)
        assert netcheck.down_since() is None  # DOWN_AFTER = 2
        netcheck.step(current_root, connect=fail_connect)
        assert netcheck.down_since() is not None
        assert len(calls) == 2

        # Swap to root_b (where network_check is OFF) -> state resets immediately, 0 probes after swap.
        app.state.swap_data_root(root_b)
        assert netcheck.down_since() is None
        for _ in range(5):
            assert netcheck.step(current_root, connect=fail_connect) is None
        assert len(calls) == 2, f"unexpected probes after swap to disabled root_b: {calls}"
        assert netcheck.down_since() is None

        # Swap back to root_a, start a probe that swaps to root_b mid-connect -> stale result discarded.
        app.state.swap_data_root(root_a)
        netcheck.step(current_root, connect=fail_connect)  # 1st failure
        def swap_mid_connect(addr, timeout=2.0):
            calls.append(addr)
            app.state.swap_data_root(root_b)
            raise OSError("network unreachable (stub)")

        assert netcheck.step(current_root, connect=swap_mid_connect) is None
        assert netcheck.down_since() is None
    netcheck.reset()


def test_network_check_aborts_remaining_hosts_on_mid_probe_swap_or_disable(tmp_path) -> None:
    """Re-check generation, active root and enabled setting before
    EVERY individual connect so a swap_data_root or POST /api/settings disable
    during host 1 never dials host 2."""
    from fastapi.testclient import TestClient

    from backend import app_settings, netcheck
    from backend.server import create_app

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    netcheck.reset()

    hosts = "one.invalid:443,two.invalid:443"
    app_settings.save(root_a, {"agent.network_check": True, "agent.network_check_hosts": hosts})
    app_settings.save(root_b, {"agent.network_check": False, "agent.network_check_hosts": hosts})

    app = create_app(data_root=root_a, watch=False, run_monitor=False)
    with TestClient(app) as client:
        current_root = lambda: app.state.store.data_root  # noqa: E731

        # (a) swap_data_root(B) during first connect -> second host MUST NOT be dialed.
        calls_a: list[tuple[str, int]] = []

        def swap_on_first(addr, timeout=2.0):
            calls_a.append(addr)
            if len(calls_a) == 1:
                app.state.swap_data_root(root_b)
            raise OSError("stub failure")

        assert netcheck.step(current_root, connect=swap_on_first) is None
        assert calls_a == [("one.invalid", 443)], f"dialed remaining host after swap_data_root: {calls_a}"
        assert netcheck.down_since() is None

        # (b) POST /api/settings disabling network_check during first connect -> second host MUST NOT be dialed.
        app.state.swap_data_root(root_a)
        calls_b: list[tuple[str, int]] = []

        def disable_on_first(addr, timeout=2.0):
            calls_b.append(addr)
            if len(calls_b) == 1:
                resp = client.post("/api/settings", json={"values": {"agent.network_check": False}})
                assert resp.status_code == 200, resp.text
            raise OSError("stub failure")

        assert netcheck.step(current_root, connect=disable_on_first) is None
        assert calls_b == [("one.invalid", 443)], f"dialed remaining host after settings disable: {calls_b}"
        assert netcheck.down_since() is None
    netcheck.reset()


def test_numbered_composer_drafts_never_trigger_startup_question() -> None:
    """Numbered drafts in the composer (between horizontal rules or
    alone with cursor at end) must never be mistaken for startup menus."""
    from backend import termlib

    rule = "─" * 40
    for tool, line in (
        ("codex", "› 1. Select login method"),
        ("codex", "› 1. Welcome to Codex. Sign in with ChatGPT"),
        ("codex", "› 1. Update available · Update now · Skip until next version"),
        ("codex", "› 1. Do you trust the files in this folder?"),
        ("claude-code", "❯ 1. Select login method"),
    ):
        boxed = f"{rule}\n{line}\n{rule}"
        assert termlib.startup_question(boxed, tool, 1, len(line)) == "", (tool, line)
        assert termlib.startup_question(line, tool, 0, len(line)) == "", (tool, line)

    # A real multi-line «Select login method» menu still triggers login.
    real_menu = "Select login method:\n❯ 1. Claude account with subscription\n  2. Anthropic Console account"
    assert termlib.startup_question(real_menu, "claude-code", 1, 2) == "login"


def test_unrelated_post_stop_process_does_not_suppress_message_waits_asleep() -> None:
    """A process started AFTER Stop does not belong to the finished
    turn and must not hide message_waits asleep."""
    stall._LEFT.clear()
    stall._TURN_SEEN.clear()
    now = 1_750_000_000.0
    began = now - 3900
    stopped = now - 3600
    link = {"last_active": stall._iso(began), "last_stop": stall._iso(stopped)}
    tab = item("waiting", last_output=stopped)

    # Unrelated process created 120s ago (well after Stop): turn_live is empty -> asleep (message_waits),
    # whether the process callback honors `until` or returns all processes since `began`.
    for i, probe in enumerate((
        lambda since, until=None: {999: now - 120},
        lambda since: {999: now - 120},
    )):
        got = stall.reason(
            tab, link=link, now=now, offline_since=None, waiting_since=now - 7200,
            processes=probe,
            root=f"/tmp/r2-post-stop-{i}",
        )
        assert got is not None and got["code"] == "asleep" and got["why"] == "message_waits", (i, got)

    # Contrast: a process started DURING [began, stopped] is still alive -> NOT asleep.
    still_working = stall.reason(
        tab, link=link, now=now, offline_since=None, waiting_since=now - 7200,
        processes=lambda since, until=None: {555: began + 30},
        root="/tmp/r2-in-turn",
    )
    assert still_working is None, still_working


def test_draft_stuck_priority_and_clear() -> None:
    root = "/tmp/draft-stuck-state"
    stall.note_draft_stuck(root, "t1", "cc-aaaa0001", "no_editor_connection", since=NOW - 120)
    shown = stall.reason(item("waiting"), link=None, now=NOW, offline_since=None, waiting_since=None, root=root)
    assert shown is not None and shown["code"] == "draft_stuck" and shown["screen"] == "" and shown["why"] == "no_editor_connection"
    # Higher-priority states still win over draft_stuck.
    shell = stall.reason(item("shell"), link=None, now=NOW, offline_since=None, waiting_since=None, root=root)
    assert shell is not None and shell["code"] == "not_running"
    ended = stall.reason(item("ended"), link=None, now=NOW, offline_since=None, waiting_since=None, root=root)
    assert ended is None
    stall.clear_draft_stuck(root, "t1")
    cleared = stall.reason(item("waiting"), link=None, now=NOW, offline_since=None, waiting_since=None, root=root)
    assert cleared is None


def test_display_processes_share_one_snapshot_and_fail_closed(monkeypatch):
    import os

    import psutil

    from backend import terminal_limit

    root = os.getpid()
    reads = []

    def parents(*, fallback):
        reads.append(fallback)
        return {root: os.getppid()}

    monkeypatch.setattr(terminal_limit, "_process_parents", parents)
    display = terminal_limit.DisplayProcesses()
    for _ in range(3):
        assert stall.turn_processes(root, 0, display=display) == {}
    assert reads == [False]
    display.children.clear()
    assert stall.turn_processes(root, 0, display=display) is None
    display.children[root] = [os.getppid()]
    create_time = psutil.Process.create_time

    def restricted(process):
        if process.pid != root:
            raise psutil.AccessDenied(process.pid)
        return create_time(process)

    monkeypatch.setattr(psutil.Process, "create_time", restricted)
    assert stall.turn_processes(root, 0, display=display) is None
    assert display.descendants(psutil.Process(root), recursive=True) == []


def test_stall_checks_share_one_pane_observation(monkeypatch):
    calls = []

    def observe(pid, since, *, display):
        calls.append(pid)
        return {42: NOW - 100}

    monkeypatch.setattr(stall, "turn_processes", observe)
    probe = stall._turn_probe(1, None)
    assert probe(NOW - 500) == probe(NOW - 200, NOW) == {42: NOW - 100}
    assert calls == [1]


def test_a_list_without_a_process_table_reads_one_for_all_its_tabs(tmp_path, monkeypatch):
    """Restore, the shared views and Close ask for the list without a table."""
    import os

    import psutil

    from backend import terminal_limit

    tables, walks = [], []
    parents, children = terminal_limit._process_parents, psutil.Process.children
    monkeypatch.setattr(terminal_limit, "_process_parents", lambda **k: tables.append(1) or parents(**k))
    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive=False: walks.append(1) or children(self, recursive))
    asked = []
    monkeypatch.setattr(stall, "reason", lambda item, *, processes, **k: asked.append(processes(0)) or None)

    def listed():
        tabs = [{"id": f"t{n:07x}", "agent_id": f"cc-{n:08x}", "state": "waiting"} for n in range(30)]
        stall.annotate(tmp_path, tabs, {}, {tab["id"]: os.getpid() for tab in tabs}, NOW)

    listed()
    assert len(asked) == 30 and None not in asked
    assert (len(tables), walks) == (1, [])
    listed()
    assert len(tables) == 2      # each list reads its own
