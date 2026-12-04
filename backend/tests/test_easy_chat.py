from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend import app_settings
from backend.server import create_app
from tests.conftest import make_chat, make_task

AGENT = "cc-easy123"


@pytest.mark.parametrize("roles_enabled", [False, True])
def test_captured_operator_easy_commands_reach_the_board_and_do_not_replay(data_root, roles_enabled) -> None:
    app_settings.save(data_root, {"agents.multi_agent_development": roles_enabled})
    with TestClient(create_app(data_root=data_root, watch=True, run_monitor=False)) as client:
        task = make_task(client, "Explicit easy tag", project="ALPHA")
        other = make_task(client, "Other easy task", project="ALPHA")
        muted = make_task(client, "Muted easy tag", project="ALPHA")
        start = datetime.now().replace(microsecond=0) + timedelta(seconds=2)
        turns = [("2000-01-01T00:00:00", f"#easy {muted}", "A historical tag")]

        def turn(user: str, agent: str = "") -> None:
            at = start + timedelta(seconds=len(turns))
            turns.append((at.isoformat(), user, agent))
            make_chat(data_root, "ALPHA", AGENT, turns)

        def listed() -> set[str]:
            reply = client.get("/api/tasks/easy", params={"project": "ALPHA"})
            assert reply.status_code == 200, reply.text
            return {row["id"] for row in reply.json()["tasks"]}

        def wait_for(expected: set[str]) -> None:
            deadline = time.monotonic() + 15
            found = listed()
            while found != expected and time.monotonic() < deadline:
                time.sleep(0.05)
                found = listed()
            assert found == expected

        turn(f"Please keep ##easy {muted} as text.", f"An agent reply: #easy {muted}")
        turn(f"<sp-message>Another agent says #easy {muted}</sp-message>")
        turn(f"#mute #easy {muted}")
        turn(f"This is ready. #easy {task}")
        wait_for({task})

        assert client.post(f"/api/tasks/{task}/easy", json={"marked": False}).status_code == 200
        turn(f"#easy {other}")
        wait_for({other})
        turn(f"Please #easy-off {other}")
        wait_for(set())


def test_easy_chat_commands_in_one_watcher_batch_apply_in_order(client, data_root, monkeypatch) -> None:
    from backend import easychat, easylib

    task = make_task(client, "Off then on", project="ALPHA")
    make_chat(data_root, "ALPHA", AGENT, [("2026-11-20T12:00:00", "Work", "")])
    store = client.app.state.store
    store.rebuild()
    easylib.mark(store, task, True)
    assert easylib.take(store, task, AGENT)["easy_taken_by"] == AGENT

    query = store.query

    def captured(sql, params=()):
        if "FROM easy_tags" not in sql:
            return query(sql, params)
        return [{"agent_id": AGENT, "session_id": "session", "turn": n,
                 "at_ts": f"2026-11-20T12:00:0{n}", "marked": mark, "tasks": task}
                for n, mark in ((2, False), (3, True))]

    monkeypatch.setattr(store, "query", captured)
    assert easychat.adopt(store, "2026-11-20T00:00:00")
    store.rebuild()
    row = client.get(f"/api/tasks/{task}").json()["metadata"]
    assert row["easy_at"] == "2026-11-20T12:00:03"
    assert not row["easy_taken_by"]
    assert not easychat.adopt(store, "2026-11-20T00:00:00")


def test_easy_tags_use_the_operator_command_grammar() -> None:
    from backend import hookshared

    def targets(message: str):
        return hookshared.easy_targets(hookshared.command_text(message))

    assert targets("Earlier tk_other1. Please #easy tk_ready1, tk_ready2") == {
        "easy": ["tk_ready1", "tk_ready2"],
    }
    assert targets("tk_ready1 #easy; then #easy-off tk_ready1") == {
        "easy": [], "easy-off": ["tk_ready1"],
    }
    assert targets("##easy tk_ready1 #easytask tk_ready2") == {}
    assert targets("#mute #easy tk_ready1") == {}
    assert targets("###think tk_ready1 #easy tk_ready2") == {}


@pytest.mark.parametrize("capture", [{"helper": True}, {"capture": "import"}])
def test_helper_and_imported_easy_tags_are_read_without_acting(client, data_root, capture) -> None:
    from backend import easychat

    task = make_task(client, "Never mark from a helper or history", project="ALPHA")
    make_chat(data_root, "ALPHA", AGENT, [("2026-11-20T12:00:00", f"#easy {task}", "Recorded")])
    meta = data_root / "projects" / "ALPHA" / "chats" / AGENT / "meta.json"
    metadata = json.loads(meta.read_text(encoding="utf-8"))
    meta.write_text(json.dumps({**metadata, **capture}), encoding="utf-8")
    store = client.app.state.store
    store.rebuild()
    assert store.query("SELECT tasks FROM easy_tags") == []
    assert not easychat.adopt(store, "2026-11-20T00:00:00")
    assert not client.get(f"/api/tasks/{task}").json()["metadata"].get("easy_at")


def test_session_regrouping_does_not_replay_a_cleared_easy_mark(client, data_root) -> None:
    from hashlib import sha256

    from backend import easychat

    task = make_task(client, "Keep a manual clear", project="ALPHA")
    agent = "cc-easyreplay"
    store = client.app.state.store

    def regroup(gap: int) -> str:
        app_settings.save(data_root, {"sessions.gap_minutes": gap})
        make_chat(data_root, "ALPHA", agent, [
            ("2026-11-20T12:00:00", "Start the chat", ""),
            ("2026-11-20T12:10:00", f"#easy {task}", ""),
            (f"2026-11-20T12:11:{gap:02d}", "A later turn", ""),
        ])
        store.rebuild()
        [tag] = store.query("SELECT agent_id, session_id FROM easy_tags")
        return sha256(f"{tag['agent_id']}/{tag['session_id']}".encode()).hexdigest()

    gaps = sorted((5, 30), key=regroup)
    assert regroup(gaps[0]) != regroup(gaps[1])
    regroup(gaps[0])
    assert easychat.adopt(store, "2026-11-20T00:00:00")
    store.rebuild()
    assert client.post(f"/api/tasks/{task}/easy", json={"marked": False}).status_code == 200

    regroup(gaps[1])
    assert not easychat.adopt(store, "2026-11-20T00:00:00")
    assert not client.get(f"/api/tasks/{task}").json()["metadata"].get("easy_at")


def test_an_unseen_same_second_easy_off_applies_even_when_its_chat_sorts_first(client, data_root) -> None:
    from hashlib import sha256

    from backend import easychat

    task = make_task(client, "Clear the recent Easy mark", project="ALPHA")
    at = "2026-11-20T12:00:00"
    store = client.app.state.store
    agents = ("cc-easyfirst", "cc-easysecond")
    for agent in agents:
        make_chat(data_root, "ALPHA", agent, [(at, "Start the chat", "")])
    store.rebuild()
    records = store.query("SELECT id, agent_id FROM sessions WHERE agent_id IN (?, ?)", agents)
    earlier, later = [row["agent_id"] for row in sorted(
        records, key=lambda row: sha256(f"{row['agent_id']}/{row['id']}".encode()).hexdigest(),
        reverse=True,
    )]

    make_chat(data_root, "ALPHA", earlier, [(at, f"#easy {task}", "")])
    store.rebuild()
    assert easychat.adopt(store, "2026-11-20T00:00:00")
    make_chat(data_root, "ALPHA", later, [(at, f"#easy-off {task}", "")])
    store.rebuild()
    assert easychat.adopt(store, "2026-11-20T00:00:00")
    store.rebuild()
    assert not client.get(f"/api/tasks/{task}").json()["metadata"].get("easy_at")


def test_same_second_hook_commands_keep_their_capture_order_in_one_batch(client, data_root, monkeypatch) -> None:
    from backend import easychat
    from tests.test_capture import capture

    task = make_task(client, "Last captured tag wins", project="ALPHA")
    at = "2026-11-20T12:00:00"
    monkeypatch.setattr(capture, "now_iso", lambda: at)
    clock = Mock(wraps=time)
    clock.time_ns.side_effect = (1000, 999)
    monkeypatch.setattr(capture, "time", clock)
    capture.TurnCapture(data_root, "ALPHA", "cc-easyzzz").open_turn(f"#easy {task}")
    capture.TurnCapture(data_root, "ALPHA", "cc-easyaaa").open_turn(f"#easy-off {task}")

    store = client.app.state.store
    store.rebuild()
    tags = store.query("SELECT marked, capture_order FROM easy_tags ORDER BY capture_order")
    assert [(tag["marked"], tag["capture_order"]) for tag in tags] == [(True, 1000), (False, 1001)]
    assert easychat.adopt(store, "2026-11-20T00:00:00")
    store.rebuild()
    assert not client.get(f"/api/tasks/{task}").json()["metadata"].get("easy_at")
    assert not easychat.adopt(store, "2026-11-20T00:00:00")


class _UnexpectedEasyOwner(AssertionError):
    """The claim order is wrong after replaying the delayed command."""


@pytest.mark.parametrize(("taken_after_remark", "same_second", "hidden_remark"), [
    pytest.param(False, False, False, id="old_claim-different_seconds"),
    pytest.param(True, False, False, id="new_claim-different_seconds"),
    pytest.param(False, False, True, id="old_claim-hidden_remark"),
    pytest.param(True, False, True, id="new_claim-hidden_remark"),
    pytest.param(False, True, False, id="old_claim-same_second", marks=pytest.mark.xfail(
        strict=True, raises=_UnexpectedEasyOwner,
        reason="tk_6d379f4c: a late #easy-off cannot date an existing claim within the same second",
    )),
    pytest.param(True, True, False, id="new_claim-same_second"),
])
def test_late_easy_off_releases_only_a_claim_from_before_the_remark(
        data_root, tmp_path, monkeypatch, taken_after_remark, same_second, hidden_remark):
    from backend import easychat, easylib
    from tests.test_capture import capture

    at = "2026-11-20T12:00:00"
    stamp = at
    (data_root / easychat.STATE).write_text('{"since": "2026-11-20T00:00:00"}', encoding="utf-8")
    monkeypatch.setattr(capture, "now_iso", lambda: stamp)
    monkeypatch.setattr(easylib, "now_iso", lambda: stamp)
    clock = Mock(wraps=time)
    clock.time_ns.return_value = 1000
    monkeypatch.setattr(capture, "time", clock)

    def op(command: str, agent: str):
        hook = capture.TurnCapture(data_root, "ALPHA", agent)
        hook.open_turn(f"{command} {task}")
        return hook.folder

    def start():
        return TestClient(create_app(data_root=data_root, watch=False, run_monitor=False))

    with start() as client:
        task = make_task(client, "Still offered after the later mark", project="ALPHA")
        store = client.app.state.store
        sync = easychat.after_watch(store)
        assert sync is not None
        op("#easy", AGENT)
        sync()
        if not taken_after_remark and not hidden_remark:
            assert easylib.take(store, task, AGENT)["easy_taken_by"] == AGENT

        if not same_second:
            stamp = "2026-11-20T12:00:01"
        delayed = op("#easy-off", "cc-easyoff")
        parked = delayed.rename(tmp_path / "delayed-easy-off")
        if hidden_remark and not taken_after_remark:
            stamp = "2026-11-20T12:00:02"
            assert easylib.take(store, task, AGENT)["easy_taken_by"] == AGENT
        claimed_at = stamp if hidden_remark else at
        if not same_second:
            stamp = "2026-11-20T12:00:03"
        remark = op("#easy", "cc-easyagain")
        sync()
        assert store.query("SELECT capture_order FROM easy_tags ORDER BY capture_order") == [
            {"capture_order": 1000}, {"capture_order": 1002},
        ]
        if taken_after_remark:
            if not same_second:
                stamp = "2026-11-20T12:00:04"
            assert easylib.take(store, task, AGENT)["easy_taken_by"] == AGENT
            claimed_at = stamp
        row = client.get(f"/api/tasks/{task}").json()["metadata"]
        assert row["easy_taken_at"] == claimed_at
        assert row["easy_last_capture"] == "1002"
        seen = row["easy_seen_commands"]

    parked.rename(delayed)
    if hidden_remark:
        hidden = remark.rename(tmp_path / "hidden-remark")
        with start() as client:
            store = client.app.state.store
            sync = easychat.after_watch(store)
            assert sync is not None
            sync()
            assert store.query("SELECT capture_order FROM easy_tags ORDER BY capture_order") == [
                {"capture_order": 1000}, {"capture_order": 1001},
            ]
            row = client.get(f"/api/tasks/{task}").json()["metadata"]
            assert (row["easy_taken_by"], row["easy_taken_at"]) == (AGENT, claimed_at)
            assert row["easy_seen_commands"] == seen
        hidden.rename(remark)

    expected = (AGENT, claimed_at) if taken_after_remark else ("", "")
    observed = []
    for _ in range(2):
        with start() as client:
            store = client.app.state.store
            sync = easychat.after_watch(store)
            assert sync is not None
            sync()
            row = client.get(f"/api/tasks/{task}").json()["metadata"]
            assert row["easy_at"]
            claim = (row["easy_taken_by"] or "", row["easy_taken_at"] or "")
            if same_second and not taken_after_remark:
                assert claim in (expected, (AGENT, claimed_at))
            else:
                assert claim == expected
            observed.append(claim)
            before = (data_root / "tasks.csv").read_bytes()
            assert not easychat.adopt(store, "2026-11-20T00:00:00")
            assert (data_root / "tasks.csv").read_bytes() == before

    with start() as client:
        store = client.app.state.store
        sync = easychat.after_watch(store)
        assert sync is not None
        op("#easy-off", "cc-easyfinal")
        sync()
        row = client.get(f"/api/tasks/{task}").json()["metadata"]
        assert not row["easy_at"] and not row["easy_taken_by"] and not row["easy_taken_at"]

    assert observed[0] == observed[1]
    if observed[0] != expected:
        raise _UnexpectedEasyOwner(f"expected claim {expected!r}, got {observed[0]!r}")
