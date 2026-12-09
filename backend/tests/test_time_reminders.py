"""The title row's timer and alarm (timereminders.py, /api/time/reminders,
tk_79327ab4): one timer and one alarm with labels, kept in
timer/reminders.json so they survive a server restart — beside, never in,
the smart timer's per-project modes (timer/modes.json)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.server import create_app

END = 1_900_000_000_000
URL = "/api/time/reminders"


@pytest.fixture()
def env(tmp_path: Path):
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    (root / "projects" / "beta").mkdir(parents=True)
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        yield c, root


def _stored(root: Path) -> dict:
    return json.loads((root / "timer" / "reminders.json").read_text(encoding="utf-8"))


def test_defaults_without_a_file(env):
    c, root = env
    got = c.get(URL).json()
    assert got == {
        "timer": {"end": None, "min": 20, "label": ""},
        "alarm": {"at": "", "on": False, "next": None, "label": ""},
    }
    assert not (root / "timer" / "reminders.json").exists()


def test_a_change_is_kept_and_read_by_a_new_server(env):
    c, root = env
    c.post(URL, json={"timer": {"end": END, "min": 20, "label": "чайник"}})
    got = c.post(URL, json={"alarm": {"at": "07:30", "on": True, "next": END + 1, "label": "встать"}}).json()
    assert got.pop("applied") is True
    assert got["timer"] == {"end": END, "min": 20, "label": "чайник"}
    assert got["alarm"] == {"at": "07:30", "on": True, "next": END + 1, "label": "встать"}
    assert _stored(root) == got
    with TestClient(create_app(data_root=root, watch=False)) as again:
        assert again.get(URL).json() == got


def test_a_partial_change_keeps_the_other_fields(env):
    c, _ = env
    c.post(URL, json={"timer": {"end": END, "label": "чай"}})
    got = c.post(URL, json={"timer": {"end": None}}).json()
    assert got["timer"] == {"end": None, "min": 20, "label": "чай"}


def test_an_alarm_switched_off_forgets_its_moment(env):
    c, _ = env
    c.post(URL, json={"alarm": {"at": "07:30", "on": True, "next": END}})
    got = c.post(URL, json={"alarm": {"on": False}}).json()
    assert got["alarm"] == {"at": "07:30", "on": False, "next": None, "label": ""}


@pytest.mark.parametrize("body", [
    {"mode": "timer"},
    {"timer": {"end": "soon"}},
    {"timer": {"min": 0}},
    {"alarm": {"at": "25:00"}},
    {"alarm": {"on": 1}},
    {"timer": "x"},
    {"alarm": {"label": 5}},
    {"seen": {"timer": "x"}},
    {"seen": {"pomo": None}},
    {"seen": []},
])
def test_a_wrong_value_is_refused_and_nothing_written(env, body):
    c, root = env
    r = c.post(URL, json=body)
    assert r.status_code == 422
    assert not (root / "timer" / "reminders.json").exists()


def test_a_damaged_file_is_not_overwritten(env):
    c, root = env
    (root / "timer").mkdir(parents=True, exist_ok=True)
    (root / "timer" / "reminders.json").write_text("{half", encoding="utf-8")
    assert c.get(URL).status_code == 409
    assert c.post(URL, json={"timer": {"end": None}}).status_code == 409
    assert (root / "timer" / "reminders.json").read_text(encoding="utf-8") == "{half"


# ------------------------------------------------------------ two windows answer one call


def test_an_answer_applies_while_what_it_saw_is_still_so(env):
    c, _ = env
    c.post(URL, json={"timer": {"end": END}})
    got = c.post(URL, json={"timer": {"end": END + 300_000}, "seen": {"timer": END}}).json()
    assert got["applied"] is True and got["timer"]["end"] == END + 300_000


def test_a_stale_snooze_does_not_start_a_stopped_timer(env):
    c, root = env
    c.post(URL, json={"timer": {"end": END, "label": "чай"}})
    # window A: OK
    assert c.post(URL, json={"timer": {"end": None}, "seen": {"timer": END}}).json()["applied"] is True
    # window B never heard of it: +5 on the call it still shows
    got = c.post(URL, json={"timer": {"end": END + 300_000}, "seen": {"timer": END}}).json()
    assert got["applied"] is False
    assert got["timer"]["end"] is None
    assert _stored(root)["timer"]["end"] is None


def test_a_stale_answer_on_the_alarm_changes_nothing(env):
    c, root = env
    c.post(URL, json={"alarm": {"at": "07:30", "on": True, "next": END}})
    c.post(URL, json={"alarm": {"on": False}, "seen": {"alarm": END}})
    got = c.post(URL, json={"alarm": {"next": END + 300_000}, "seen": {"alarm": END}}).json()
    assert got["applied"] is False and got["alarm"]["on"] is False
    assert _stored(root)["alarm"] == {"at": "07:30", "on": False, "next": None, "label": ""}


# ------------------------------------------------------------ the smart timer's modes are another file


def test_reminders_never_touch_the_projects_timer_modes(env):
    c, root = env
    assert c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"}).status_code == 200
    assert c.post("/api/time/auto/mode", json={"project": "beta", "mode": "manual"}).status_code == 200
    c.post(URL, json={"timer": {"end": END}})
    modes = json.loads((root / "timer" / "modes.json").read_text(encoding="utf-8"))
    assert modes == {"alpha": "auto", "beta": "manual"}
    assert c.get("/api/time/auto").json()["modes"] == {"alpha": "auto", "beta": "manual"}


def test_a_projects_mode_never_touches_the_reminders(env):
    c, root = env
    c.post(URL, json={"timer": {"end": END, "label": "чай"}, "alarm": {"at": "07:30", "on": True, "next": END}})
    before = _stored(root)
    assert c.post("/api/time/auto/mode", json={"project": "alpha", "mode": "auto"}).status_code == 200
    assert _stored(root) == before
    assert c.get(URL).json() == before
