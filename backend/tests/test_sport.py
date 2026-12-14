"""Exercise entry and history against an invented journal and local calendar."""

import json

import pytest
from fastapi.testclient import TestClient

from backend import sport
from backend.server import create_app

URL = "/api/time/sport"


@pytest.mark.parametrize(("kind", "values", "sets"), [
    ("reps", "10,10,10", [10, 10, 10]), ("reps", " 10, 10, 10 ", [10, 10, 10]),
    ("duration", "1:00, 0:45", [60, 45]),
])
def test_comma_sets(kind, values, sets):
    assert sport.parse_sets(kind, values) == (sets, None)


@pytest.mark.parametrize(("kind", "values", "reason"), [
    ("duration", "1:60", "m:ss"), ("duration", "0:00", "m:ss"),
    ("reps", "10, ", "whole repetitions"), ("reps", "5.5", "whole repetitions"),
    ("distance_time", "10", "kilometres"),
])
def test_bad_sets(kind, values, reason):
    with pytest.raises(ValueError, match=reason):
        sport.parse_sets(kind, values)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(sport, "now_iso", lambda: "2031-04-08T10:00:00")
    with TestClient(create_app(data_root=tmp_path, watch=False)) as client:
        yield client, tmp_path


def test_entry_stats_and_rate_history(env, monkeypatch):
    c, root = env
    initial = c.get(URL).json()
    assert len(initial["exercises"]) == 5 and not (root / "timer" / sport.FILE).exists()
    definition = dict(name="Test press", group="Bench", input_kind="reps",
                      weight_kind="bodyweight", rate=2, daily_goal=35)
    created = c.post(URL + "/exercises", json={**definition, "request_id": "press-create"}).json()
    exercise = created["id"]
    assert c.post(URL + "/exercises", json={**definition, "request_id": "press-create"}).json() == created
    assert sum(ex["id"] == exercise for ex in c.get(URL).json()["exercises"]) == 1
    c.post(URL + "/settings", json={"body_weight": 65, "daily_goal": 200})
    def log(ex, values, **fields):
        response = c.post(URL + "/entries", json=dict(exercise=ex, values=values, **fields))
        assert response.status_code == 201, response.text
        return response.json()

    first = log(exercise, "10, 10, 10", weight=20, request_id="repeat")
    assert first["sets"] == [10, 10, 10] and first["weight"] == 20 and first["body_weight"] == 65
    assert log(exercise, "10, 10, 10", weight=20, request_id="repeat") == first
    c.post(URL + "/exercises/" + exercise, json={**definition, "rate": 3})
    monkeypatch.setattr(sport, "now_iso", lambda: "2031-04-14T10:00:00")
    log(exercise, "12", weight=15)
    log("plank", "1:00, 0:45")
    run = log("treadmill", "15", km=2.5)
    assert run["minutes"] == 15 and run["units"] == 125
    got = c.get(URL).json()
    assert got["settings"] == {"body_weight": 65, "daily_goal": 200}
    assert got["last_exercise"] == "treadmill"
    assert [entry["exercise"] for entry in got["entries"]] == ["treadmill", "plank", exercise]
    assert got["units_by_day"]["2031-04-08"] == 60
    assert got["units_by_day"]["2031-04-14"] == 178.5
    assert got["stats"][exercise] == dict(today=12, week=42, best_day=30, best_set=12,
                                          volume_today=960, volume_week=3510, best_load={"kg": 85, "reps": 10})
    assert len(got["units_history"]) == 28 and got["units_history"]["2031-03-18"] == 0
    assert len(got["units_by_day"]) == 7
    assert dict(list(got["units_history"].items())[-7:]) == got["units_by_day"]
    assert c.get(URL + "?day=2031-04-15").json()["stats"][exercise]["week"] == 12
    assert c.get(URL + "?day=not-a-date").status_code == 422
    assert c.get(URL + "?day=2031-02-30").status_code == 422
    assert c.delete(URL + "/entries/" + run["id"]).status_code == 200
    assert c.post(URL + "/exercises/" + exercise, json={**definition, "hidden": True}).status_code == 200
    assert c.post(URL + "/entries", json=dict(exercise=exercise, values="10", weight=20)).status_code == 422
    with TestClient(create_app(data_root=root, watch=False)) as again:
        assert again.get(URL).json()["units_by_day"]["2031-04-14"] == 53.5


@pytest.mark.parametrize("bad", ["{half", "{}", '{"entries":"bad"}'])
def test_damaged_file_refused(env, bad):
    c, root = env
    path = root / "timer" / sport.FILE
    path.parent.mkdir(exist_ok=True)
    path.write_text(bad, encoding="utf-8")
    assert c.get(URL).status_code == 409
    assert c.post(URL + "/settings", json={"daily_goal": 12}).status_code == 409
    assert path.read_text(encoding="utf-8") == bad


def test_body_weight_is_optional_and_never_backfills_old_load(env):
    c, _ = env
    for weight in (None, 20):
        body = dict(exercise="push-ups", values="10,10,10")
        if weight is not None:
            body["weight"] = weight
        assert c.post(URL + "/entries", json=body).status_code == 201
    first = c.get(URL).json()["stats"]["push-ups"]
    assert first["today"] == 60 and first["volume_today"] is None and first["best_load"] is None
    c.post(URL + "/settings", json={"body_weight": 75})
    c.post(URL + "/entries", json={"exercise": "push-ups", "values": "10", "weight": 5})
    got = c.get(URL).json()
    stats = got["stats"]["push-ups"]
    assert stats["today"] == 70 and stats["volume_today"] == 800 and stats["best_load"] == {"kg": 80, "reps": 10}
    assert got["units_by_day"][got["day"]] == 140
    ex = c.post(URL + "/exercises", json=dict(name="Press", group="strength", input_kind="reps",
                                               weight_kind="weight_only", rate=2)).json()["id"]
    assert c.post(URL + "/entries", json={"exercise": ex, "values": "10"}).status_code == 422
    c.post(URL + "/entries", json={"exercise": ex, "values": "8, 10", "weight": 20})
    assert c.get(URL).json()["stats"][ex]["volume_today"] == 360


def test_legacy_added_weight_survives_read_and_next_write(env):
    c, root = env
    old = sport.defaults().model_dump()
    old["exercises"][0]["weight_kind"] = "bodyweight_plus"
    old["entries"] = [dict(id="old", exercise="push-ups", at="2031-04-08T09:00:00", sets=[10, 10, 10],
                           weight=20, body_weight=70, weight_kind="bodyweight_plus", minutes=None, units=60)]
    path = root / "timer" / sport.FILE
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(old), encoding="utf-8")
    day = c.get(URL).json()
    assert day["exercises"][0]["weight_kind"] == "bodyweight"
    assert day["entries"][0] == {**old["entries"][0], "weight_kind": "bodyweight"}
    assert day["stats"]["push-ups"]["volume_today"] == 2700
    assert c.post(URL + "/entries", json={"exercise": "push-ups", "values": "5"}).status_code == 201
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["entries"][0] == day["entries"][0] and len(stored["entries"]) == 2


def test_progress_week_boundary_records_month_and_streak(env, monkeypatch):
    c, _ = env
    for day, values in [("2031-01-12", "9"), ("2031-03-14", "10"), ("2031-04-10", "10"),
                        ("2031-04-12", "9, 10"), ("2031-04-13", "12"), ("2031-04-14", "15, 6")]:
        monkeypatch.setattr(sport, "now_iso", lambda day=day: day + "T09:00:00")
        assert c.post(URL + "/entries", json={"exercise": "push-ups", "values": values}).status_code == 201
    assert "progress" not in c.get(URL).json()
    row = c.get(URL + "?progress=true").json()["progress"]["push-ups"]
    assert len(row["weeks"]) == 8 and row["weeks"][0]["start"] == "2031-02-24"
    assert row["weeks"][-2] == dict(start="2031-04-07", value=12, volume=41, pace=None)
    assert row["weeks"][-1] == dict(start="2031-04-14", value=15, volume=21, pace=None)
    assert row["change_pct"] == 25 and row["streak"] == 3  # Friday was missed.
    assert row["best"] == 15 and row["month_best"] == 10
    assert [p["day"] for p in row["days"] if p["record"]] == ["2031-03-14", "2031-04-13", "2031-04-14"]
    assert row["last_record"] == "2031-04-14"
    assert c.get(URL + "?progress=true&day=2031-04-16").json()["progress"]["push-ups"]["streak"] == 0


def test_progress_compares_only_matching_loads_and_uses_distance_weighted_pace(env):
    c, _ = env
    get = lambda ex: c.get(URL + "?progress=true").json()["progress"][ex]
    for values, kg in [("30", None), ("10, 15", 20)]:
        c.post(URL + "/entries", json=dict(exercise="push-ups", values=values, weight=kg))
    row = get("push-ups")
    assert row["measure"] == "added_1rm" and row["best"] == 30
    assert row["weeks"][-1]["volume"] is None and row["change_pct"] is None
    c.post(URL + "/settings", json={"body_weight": 70})
    c.post(URL + "/entries", json=dict(exercise="push-ups", values="10", weight=20))
    row = get("push-ups")
    assert row["measure"] == "total_1rm" and row["best"] == 120 and row["weeks"][-1]["volume"] == 900
    press = c.post(URL + "/exercises", json=dict(name="Press", group="strength", input_kind="reps",
                                                  weight_kind="weight_only", rate=1)).json()["id"]
    c.post(URL + "/entries", json=dict(exercise=press, values="6", weight=40))
    assert get(press)["measure"] == "external_1rm" and get(press)["best"] == 48
    c.post(URL + "/entries", json=dict(exercise="plank", values="1:30, 0:45"))
    assert get("plank")["best"] == 90 and get("plank")["weeks"][-1]["volume"] == 135
    for minutes, km in [("4", 1), ("20", 3)]:
        c.post(URL + "/entries", json=dict(exercise="treadmill", values=minutes, km=km))
    run = get("treadmill")
    assert run["best"] == 3 and run["weeks"][-1] == dict(start="2031-04-07", value=4, volume=4, pace=6)


def test_sport_day_query_schema_declares_date_format(env):
    c, _ = env
    spec = c.get("/openapi.json").json()
    params = spec["paths"][URL]["get"]["parameters"]
    day_param = next(p for p in params if p["name"] == "day")
    assert {"type": "string", "format": "date"} in day_param["schema"]["anyOf"]
    bad = c.get(URL + "?day=20310408")
    assert bad.status_code == 422
    assert bad.json()["detail"] == "day must be YYYY-MM-DD"
