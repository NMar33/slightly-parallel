"""Day summaries survive restarts, retries and out-of-order windows."""

from concurrent.futures import ThreadPoolExecutor
import threading

from fastapi.testclient import TestClient
import pytest

from backend import timeauto, timehealth
from backend.server import create_app

URL = "/api/time/health-days"
DAY = dict(date="2026-04-05", green_min=90, yellow_min=10, red_min=0,
           longest_min=100, stretch_min=100, stretches=1, breaks=1, break_min=5, actions={"water": 1})


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(data_root=tmp_path, watch=False)) as client:
        yield client


def test_merge_and_restart(client, tmp_path):
    assert client.get(URL).json() == {"days": []}
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda row: client.post(URL, json=row), [
            DAY, {**DAY, "yellow_min": 1, "break_min": 8, "actions": {"stretch": 2}},
        ]))
    assert all(answer.status_code == 200 for answer in answers)
    expected = {**DAY, "break_min": 8, "actions": {"stretch": 2, "water": 1}}
    assert client.post(URL, json=DAY).json() == expected
    later = {**DAY, "date": "2026-04-10"}
    assert client.post(URL, json=later).status_code == 200
    with TestClient(create_app(data_root=tmp_path, watch=False)) as reopened:
        assert reopened.get(URL).json() == {"days": [expected, later]}
        assert reopened.get(URL, params={"days": 1}).json() == {"days": [later]}


@pytest.mark.parametrize("patch", [
    {"date": "2026-02-30"}, {"breaks": True}, {"stretches": -1},
    {"green_min": 2.5}, {"actions": {"other": 2}}, {"actions": []},
    {"action_events": []},
    {"action_events": {"other": ["e1"]}, "actions": {"other": 1}},
    {"action_events": {"water": [""]}},
    {"action_events": {"water": ["x" * 129]}},
    {"action_events": {"water": ["dup", "dup"]}, "actions": {"water": 2}},
    {"action_events": {"water": ["e1", "e2"]}, "actions": {"water": 1}},
    {"action_events": {"water": ["e1"]}, "actions": {}},
])
def test_invalid_summary_is_refused_whole(client, tmp_path, patch):
    path = tmp_path / "timer" / "health-days.json"
    assert client.post(URL, json=DAY).status_code == 200
    before = path.read_bytes()
    assert client.post(URL, json={**DAY, **patch}).status_code == 422
    assert path.read_bytes() == before
    assert client.get(URL).json() == {"days": [DAY]}


def test_unreadable_file_survives_write(client, tmp_path):
    path = tmp_path / "timer" / "health-days.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("{damaged", encoding="utf-8")
    assert client.post(URL, json=DAY).status_code == 409
    assert path.read_text(encoding="utf-8") == "{damaged"


def test_old_window_cannot_restore_an_overnight_absence(client):
    legacy = {**DAY, "breaks": 5, "break_min": 1254}
    clean = {**DAY, "breaks_version": 2, "breaks": 4, "break_min": 24}
    assert client.post(URL, json=legacy).json() == legacy
    assert client.post(URL, json=clean).json() == clean
    assert client.post(URL, json={**legacy, "green_min": 100}).json() == {**clean, "green_min": 100}
    later = {**clean, "green_min": 100, "breaks": 5, "break_min": 34}
    assert client.post(URL, json=later).json() == later
    assert client.post(URL, json=clean).json() == later


def test_independent_window_actions_add_up_without_duplicating_retries(client, tmp_path):
    win_a = {
        **DAY,
        "actions": {"water": 1, "stretch": 1},
        "action_events": {"water": ["win-a-water-1"], "stretch": ["win-a-stretch-1"]},
    }
    win_b = {
        **DAY,
        "green_min": 95,
        "actions": {"water": 1, "eat": 1, "far": 1, "walk": 1},
        "action_events": {
            "water": ["win-b-water-1"],
            "eat": ["win-b-eat-1"],
            "far": ["win-b-far-1"],
            "walk": ["win-b-walk-1"],
        },
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda row: client.post(URL, json=row), [win_a, win_b]))
    assert all(r.status_code == 200 for r in replies)
    expected_actions = {"water": 2, "stretch": 1, "eat": 1, "far": 1, "walk": 1}
    merged = client.get(URL).json()["days"][0]
    assert merged["actions"] == expected_actions
    assert "action_events" not in merged

    # Periodic re-sends or retries from either window must neither double nor shrink the counts.
    assert client.post(URL, json={**win_a, "green_min": 110}).json()["actions"] == expected_actions
    assert client.post(URL, json=win_b).json()["actions"] == expected_actions

    # A detached window inheriting an earlier event ID and adding a new one merges by set union.
    win_b_next = {
        **DAY,
        "green_min": 115,
        "actions": {"water": 2},
        "action_events": {"water": ["win-a-water-1", "win-b-water-2"]},
    }
    assert client.post(URL, json=win_b_next).json()["actions"]["water"] == 3

    # Drop between sends: window A's intermediate mark never reached the server; its next
    # snapshot carries both the dropped and new event IDs while window B replays an older snapshot.
    win_a_after_drop = {
        **DAY,
        "green_min": 120,
        "actions": {"water": 3, "stretch": 2},
        "action_events": {
            "water": ["win-a-water-1", "win-a-water-dropped", "win-a-water-after-drop"],
            "stretch": ["win-a-stretch-1", "win-a-stretch-2"],
        },
    }
    assert client.post(URL, json=win_a_after_drop).json()["actions"] == {
        "water": 5, "stretch": 2, "eat": 1, "far": 1, "walk": 1,
    }
    assert client.post(URL, json=win_b).json()["actions"] == {
        "water": 5, "stretch": 2, "eat": 1, "far": 1, "walk": 1,
    }

    # Event deduplication survives a server restart.
    with TestClient(create_app(data_root=tmp_path, watch=False)) as reopened:
        assert reopened.post(URL, json=win_a_after_drop).json()["actions"]["water"] == 5
        assert reopened.get(URL).json()["days"][0]["actions"] == {
            "water": 5, "stretch": 2, "eat": 1, "far": 1, "walk": 1,
        }


def test_event_tracked_actions_preserve_untracked_legacy_baseline(client, tmp_path):
    # Pre-upgrade state on the server: water=1, stretch=2 without action_events.
    legacy = {**DAY, "date": "2026-04-06", "actions": {"water": 1, "stretch": 2}}
    assert client.post(URL, json=legacy).json()["actions"] == {"water": 1, "stretch": 2}

    # Client upgrades with its stored pre-upgrade day and performs NO new actions:
    # resending the un-ID'd day (with or without an empty action_events map) keeps water=1.
    assert client.post(URL, json=legacy).json()["actions"] == {"water": 1, "stretch": 2}
    assert client.post(URL, json={**legacy, "action_events": {}}).json()["actions"] == {"water": 1, "stretch": 2}

    # Upgraded window A still holds its 1 legacy un-ID'd water and adds 1 new post-upgrade water.
    upgraded_win_a = {
        **legacy,
        "actions": {"water": 2, "stretch": 2},
        "action_events": {"water": ["post-upgrade-a1"]},
    }
    assert client.post(URL, json=upgraded_win_a).json()["actions"] == {"water": 2, "stretch": 2}
    assert client.post(URL, json=upgraded_win_a).json()["actions"] == {"water": 2, "stretch": 2}

    # Fresh window B (no legacy actions in its memory) adds 1 new post-upgrade water.
    fresh_win_b = {
        **legacy,
        "actions": {"water": 1},
        "action_events": {"water": ["post-upgrade-b1"]},
    }
    assert client.post(URL, json=fresh_win_b).json()["actions"] == {"water": 3, "stretch": 2}

    # Upgraded window C (which also held the same 1 pre-upgrade water) adds 1 new post-upgrade water.
    upgraded_win_c = {
        **legacy,
        "actions": {"water": 2},
        "action_events": {"water": ["post-upgrade-c1"]},
    }
    assert client.post(URL, json=upgraded_win_c).json()["actions"] == {"water": 4, "stretch": 2}

    # Replaying any earlier payload or restarting the server keeps the exact total (1 baseline + 3 events = 4).
    assert client.post(URL, json=legacy).json()["actions"] == {"water": 4, "stretch": 2}
    assert client.post(URL, json=upgraded_win_a).json()["actions"] == {"water": 4, "stretch": 2}
    with TestClient(create_app(data_root=tmp_path, watch=False)) as reopened:
        assert reopened.post(URL, json=upgraded_win_c).json()["actions"] == {"water": 4, "stretch": 2}
        days = {row["date"]: row for row in reopened.get(URL).json()["days"]}
        assert days["2026-04-06"]["actions"] == {"water": 4, "stretch": 2}


def test_cold_start_creates_one_shared_timer_before_two_simultaneous_first_requests(tmp_path, monkeypatch):
    app = create_app(data_root=tmp_path, watch=False)
    # The shared timer already exists on the cold app before any request arrives.
    assert app.state.timer is not None
    assert timeauto.of(app) is app.state.timer

    entered = threading.Barrier(2, timeout=5)
    real_record = timehealth.record
    seen_timers: list[int] = []

    def synced_record(timer, body):
        seen_timers.append(id(timer))
        entered.wait()
        return real_record(timer, body)

    monkeypatch.setattr(timehealth, "record", synced_record)
    first_a = {**DAY, "actions": {"water": 1}, "action_events": {"water": ["cold-a"]}}
    first_b = {**DAY, "actions": {"water": 1}, "action_events": {"water": ["cold-b"]}}
    with TestClient(app) as cold_client:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_a = pool.submit(cold_client.post, URL, json=first_a)
            f_b = pool.submit(cold_client.post, URL, json=first_b)
            r_a, r_b = f_a.result(), f_b.result()
        assert r_a.status_code == 200 and r_b.status_code == 200
        assert len(set(seen_timers)) == 1
        assert cold_client.get(URL).json()["days"][0]["actions"] == {"water": 2}

    # Even if app.state.timer is cleared, concurrent first callers of timeauto.of(app) share one instance.
    app_lazy = create_app(data_root=tmp_path / "lazy", watch=False)
    app_lazy.state.timer = None
    gate = threading.Barrier(4, timeout=5)
    created = 0
    real_cls = timeauto.AutoTimer

    def counting_timer(*args, **kwargs):
        nonlocal created
        created += 1
        return real_cls(*args, **kwargs)

    monkeypatch.setattr(timeauto, "AutoTimer", counting_timer)
    with ThreadPoolExecutor(max_workers=4) as pool:
        def grab(_i: int):
            gate.wait()
            return timeauto.of(app_lazy)

        instances = list(pool.map(grab, range(4)))
    assert created == 1
    assert len({id(inst) for inst in instances}) == 1
