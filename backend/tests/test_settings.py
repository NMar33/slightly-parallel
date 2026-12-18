"""Operator settings: schema-driven API + the logger script honoring them."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.server import create_app

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"


def _capture(data_root: Path, agent: str = "test-agent"):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sp_capture_settings_test", _HOOKS / "capture.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sp_capture_settings_test"] = mod
    spec.loader.exec_module(mod)
    return mod.TurnCapture(data_root, "alpha", agent)


@pytest.fixture()
def env(tmp_path: Path):
    data_root = tmp_path / "data"
    data_root.mkdir()
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        yield client, data_root


def test_get_settings_returns_grouped_schema_with_defaults(env) -> None:
    client, _root = env
    body = client.get("/api/settings").json()
    groups = {g["name"]: g["settings"] for g in body["groups"]}
    assert "Agent signals" in groups and "Dashboard" in groups
    by_key = {s["key"]: s for g in body["groups"] for s in g["settings"]}
    assert {s["key"]: s["value"] for s in groups["Storage"] if s["key"].startswith("storage.message_")} == {
        "storage.message_csv": True, "storage.message_csv_limit_mb": 50,
        "storage.message_db_limit_mb": 100, "storage.message_protected_workdays": 90}
    spec = by_key["agent.contract_refresh_turns"]
    assert spec["value"] == spec["default"] == 25
    assert spec["minimum"] == 0 and spec["maximum"] == 500
    assert by_key["ui.poll_seconds"]["value"] == 5


def test_retention_settings_and_protected_typing_size(env):
    client, root = env
    body = client.get("/api/settings").json()
    values = {s["key"]: s["value"] for g in body["groups"] if g["name"] == "Storage" for s in g["settings"]}
    assert (values["storage.limits_high_mb"], values["storage.limits_low_mb"]) == (36, 24)
    assert (values["storage.typing_high_mb"], values["storage.typing_low_mb"], values["storage.typing_months"]) == (200, 150, 14)
    assert (values["storage.trash_days"], values["storage.trash_floor_mb"], values["storage.write_request_hours"]) == (31, 64, 24)
    assert (values["storage.facts_detail_kib"], values["storage.insights_days"]) == (256, 90)
    assert client.post("/api/settings", json={"values": {"storage.insights_days": 6}}).status_code == 422
    assert client.post("/api/settings", json={"values": {"storage.typing_months": 13}}).status_code == 422
    assert client.post("/api/settings", json={"values": {"storage.limits_low_mb": 36}}).status_code == 422
    updates = {"storage.typing_high_mb": 3, "storage.typing_low_mb": 2}
    assert client.post("/api/settings", json={"values": updates}).status_code == 200
    path = root / "terminal" / "typing.csv"
    path.parent.mkdir(exist_ok=True)
    with path.open("wb") as stream:
        stream.truncate(3 * 1024**2 + 1)
    assert client.get("/api/settings").json()["typing_history_bytes"] == path.stat().st_size


def test_update_persists_and_round_trips(env) -> None:
    client, data_root = env
    r = client.post(
        "/api/settings",
        json={"values": {"agent.contract_refresh_turns": 40, "ui.poll_seconds": 10}},
    )
    assert r.status_code == 200
    assert r.json()["values"]["agent.contract_refresh_turns"] == 40

    stored = json.loads((data_root / "settings.json").read_text())
    assert stored["agent"]["contract_refresh_turns"] == 40
    assert stored["ui"]["poll_seconds"] == 10

    by_key = {
        s["key"]: s["value"]
        for g in client.get("/api/settings").json()["groups"]
        for s in g["settings"]
    }
    assert by_key["agent.contract_refresh_turns"] == 40
    # Untouched settings keep their defaults.
    assert by_key["agent.standup_enabled"] is True


def test_settings_round_trip_a_utf8_bom_without_setting_the_file_aside(env) -> None:
    client, data_root = env
    path = data_root / "settings.json"
    path.write_text(json.dumps({"ping": {"interval_minutes": 90}}), encoding="utf-8-sig")
    values = {setting["key"]: setting["value"] for group in client.get("/api/settings").json()["groups"]
              for setting in group["settings"]}
    assert values["ping.interval_minutes"] == 90
    saved = client.post("/api/settings", json={"values": {"ui.poll_seconds": 10}})
    assert saved.status_code == 200
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["ping"]["interval_minutes"] == 90 and data["ui"]["poll_seconds"] == 10
    assert list(data_root.glob("settings.json.unreadable-*")) == []


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_message_wait_and_diagnostics_read_the_same_utf8_settings(tmp_path: Path, encoding: str) -> None:
    from backend import diagnostics, msgledger

    (tmp_path / "settings.json").write_text(json.dumps({"agent": {"message_wait_minutes": 7}}), encoding=encoding)
    assert (msgledger._wait_seconds(tmp_path), diagnostics.settings_section(tmp_path)) == (
        420, ["agent.message_wait_minutes = 7"],
    )


def test_update_rejects_invalid_values_atomically(env) -> None:
    client, data_root = env
    for bad in (
        {"agent.contract_refresh_turns": -1},
        {"agent.contract_refresh_turns": "lots"},
        {"agent.standup_enabled": "yes"},
        {"unknown.key": 1},
        {"ui.poll_seconds": 1},  # below minimum
    ):
        r = client.post("/api/settings", json={"values": bad})
        assert r.status_code == 422, bad
    assert not (data_root / "settings.json").exists()


def test_settings_save_preserves_unedited_keys_and_values(env) -> None:
    client, data_root = env
    path = data_root / "settings.json"
    original = {
        "ui": {"poll_seconds": 5, "future_mode": ["a", {"flag": True}]},
        "agent": {"contract_refresh_turns": "45"},
        "future_section": {"flag": True},
        "future_scalar": "on",
    }
    path.write_text(json.dumps(original), encoding="utf-8")

    response = client.post("/api/settings", json={"values": {"ui.poll_seconds": 10}})
    assert response.status_code == 200
    values = response.json()["values"]
    assert values["ui.poll_seconds"] == 10
    assert values["agent.contract_refresh_turns"] == 25
    assert "ui.future_mode" not in values and "future_section.flag" not in values
    assert json.loads(path.read_text(encoding="utf-8")) == {
        **original, "ui": {**original["ui"], "poll_seconds": 10},
    }

    saved = path.read_bytes()
    bad = client.post("/api/settings", json={"values": {"ui.poll_seconds": 15, "ui.future_mode": False}})
    assert bad.status_code == 422
    assert path.read_bytes() == saved


def test_unreadable_settings_file_degrades_to_defaults(env) -> None:
    client, data_root = env
    (data_root / "settings.json").write_text("{not json", encoding="utf-8")
    by_key = {
        s["key"]: s["value"]
        for g in client.get("/api/settings").json()["groups"]
        for s in g["settings"]
    }
    assert by_key["agent.contract_refresh_turns"] == 25


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_script_contract_refresh_follows_settings(tmp_path: Path, encoding: str) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "settings.json").write_text(
        json.dumps({"agent": {"contract_refresh_turns": 2}}), encoding=encoding
    )
    cap = _capture(data_root)
    results = []
    for _ in range(3):
        results.append(cap.open_turn("hello"))
        cap.complete_turn("done")
    assert [r["turn_number"] for r in results] == [1, 2, 3]
    assert [r["contract_refresh_due"] for r in results] == [False, True, False]


def test_script_disabled_triggers(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "settings.json").write_text(
        json.dumps(
            {
                "agent": {
                    "contract_refresh_turns": 0,
                    "decision_hint_enabled": False,
                }
            }
        ),
        encoding="utf-8",
    )
    signals = _capture(data_root).open_turn("we decided to use X")
    assert signals["decision_hint"] is None
    assert signals["contract_refresh_due"] is False


def test_script_defaults_without_settings_file(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    result = _capture(data_root).open_turn("hello")
    assert result["turn_number"] == 1
    assert result["contract_refresh_due"] is False
    assert "standup_due" in result


def test_choice_setting_validates_membership(env) -> None:
    client, _root = env
    ok = client.post(
        "/api/settings",
        json={"values": {"ui.default_project_tab": "terminals"}},
    )
    assert ok.status_code == 200
    bad = client.post(
        "/api/settings",
        json={"values": {"ui.default_project_tab": "nonsense"}},
    )
    assert bad.status_code == 422


def test_settings_payload_includes_environment(env) -> None:
    client, _root = env
    body = client.get("/api/settings").json()
    labels = {e["label"] for e in body["environment"]}
    assert {"Data root", "Bind address", "Terminal"} <= labels


def test_snapshot_capabilities_and_no_daily_activity(env) -> None:
    client, _root = env
    snap = client.get("/api/snapshot").json()
    # The Overview no longer draws an activity heatmap; the server no longer counts one.
    assert "daily_activity" not in snap
    # Terminal env vars are unset in tests → capability off.
    assert snap["capabilities"] == {"terminal_enabled": False}


def test_a_retired_setting_in_settings_json_still_loads(env) -> None:
    """A retired setting stays in the file without appearing in the schema."""
    client, data_root = env
    (data_root / "settings.json").write_text(
        json.dumps({"overview": {"daily_activity_days": 14, "recent_activity_limit": 9}}),
        encoding="utf-8",
    )
    body = client.get("/api/settings").json()
    by_key = {s["key"]: s["value"] for g in body["groups"] for s in g["settings"]}
    assert "overview.daily_activity_days" not in by_key
    assert by_key["overview.recent_activity_limit"] == 9
    assert client.get("/api/snapshot").status_code == 200
    r = client.post("/api/settings", json={"values": {"overview.open_tasks_limit": 5}})
    assert r.status_code == 200
    stored = json.loads((data_root / "settings.json").read_text(encoding="utf-8"))
    assert stored["overview"]["daily_activity_days"] == 14
    assert stored["overview"]["recent_activity_limit"] == 9


def test_terminal_scheme_round_trips_and_refuses_an_unknown_one(env) -> None:
    """Settings › Terminal › Colour scheme: sp-graphite on the whole window
    until the operator picks; a pick and its scope are stored and read back;
    an unknown id or scope is refused and changes nothing."""
    client, data_root = env
    by_key = lambda: {s["key"]: s["value"] for g in client.get("/api/settings").json()["groups"] for s in g["settings"]}  # noqa: E731
    assert by_key()["terminal.scheme"] == "sp-graphite"
    assert by_key()["terminal.scheme_scope"] == "window"
    r = client.post("/api/settings", json={"values": {"terminal.scheme": "catppuccin-latte", "terminal.scheme_scope": "window"}})
    assert r.status_code == 200
    assert by_key()["terminal.scheme"] == "catppuccin-latte"
    assert by_key()["terminal.scheme_scope"] == "window"
    stored = json.loads((data_root / "settings.json").read_text(encoding="utf-8"))
    assert stored["terminal"]["scheme"] == "catppuccin-latte"
    before = (data_root / "settings.json").read_text(encoding="utf-8")
    for bad in ({"terminal.scheme": "solarized"}, {"terminal.scheme_scope": "everything"}, {"terminal.scheme": ["nord"]}):
        assert client.post("/api/settings", json={"values": bad}).status_code == 422
    assert (data_root / "settings.json").read_text(encoding="utf-8") == before


def test_terminal_resource_settings_persist_with_ordered_thresholds(env) -> None:
    client, data_root = env
    defaults = {
        "terminal.resource_meter": True, "terminal.resource_color": True,
        "terminal.resource_yellow": 75, "terminal.resource_red": 90,
        "terminal.resource_green_enabled": True, "terminal.resource_yellow_enabled": True,
        "terminal.resource_red_enabled": True,
    }

    def read_values():
        return {
            s["key"]: s["value"] for g in client.get("/api/settings").json()["groups"]
            for s in g["settings"] if s["key"] in defaults
        }

    assert read_values() == defaults
    updates = {
        **defaults,
        "terminal.resource_meter": False, "terminal.resource_color": False,
        "terminal.resource_yellow": 45, "terminal.resource_red": 60,
        "terminal.resource_red_enabled": False,
    }
    assert client.post("/api/settings", json={"values": updates}).status_code == 200
    assert read_values() == updates
    stored = (data_root / "settings.json").read_bytes()

    for bad in ({"terminal.resource_yellow": 61}, {"terminal.resource_red": 45}, {"terminal.resource_red": 101}):
        values = {**bad, "terminal.resource_meter": True}
        assert client.post("/api/settings", json={"values": values}).status_code == 422
        assert (data_root / "settings.json").read_bytes() == stored

    # A bad pair written by hand must not affect visibility or color controls.
    (data_root / "settings.json").write_text(json.dumps({"terminal": {
        "resource_meter": False, "resource_color": False, "resource_yellow": 60, "resource_red": 45,
    }}), encoding="utf-8")
    assert read_values() == {**defaults, "terminal.resource_meter": False, "terminal.resource_color": False}
    assert client.post("/api/settings", json={"values": {"terminal.resource_meter": True}}).status_code == 200
    path = data_root / "settings.json"
    saved = path.read_bytes()
    assert json.loads(saved)["terminal"]["resource_yellow"] == 60
    assert json.loads(saved)["terminal"]["resource_red"] == 45
    assert client.post("/api/settings", json={"values": {"terminal.resource_yellow": 50}}).status_code == 422
    assert path.read_bytes() == saved
    assert client.post("/api/settings", json={"values": {"terminal.resource_yellow": 40}}).status_code == 200
    assert read_values()["terminal.resource_yellow"] == 40
    assert read_values()["terminal.resource_red"] == 45


def test_terminal_restore_windows_defaults_to_restore_and_takes_the_three_choices(env) -> None:
    """Settings › Terminal › On start, which the terminal window reads at start
    (desktop/main.js, a plain GET without the operator's cookie): restore
    until the operator picks; ask and main are stored; anything else is
    refused."""
    client, data_root = env
    by_key = lambda: {s["key"]: s["value"] for g in client.get("/api/settings").json()["groups"] for s in g["settings"]}  # noqa: E731
    assert by_key()["terminal.restore_windows"] == "restore"
    for choice in ("ask", "main", "restore"):
        assert client.post("/api/settings", json={"values": {"terminal.restore_windows": choice}}).status_code == 200
        assert by_key()["terminal.restore_windows"] == choice
    assert client.post("/api/settings", json={"values": {"terminal.restore_windows": "all"}}).status_code == 422


def test_new_terminal_defaults_reach_only_those_who_never_chose(env) -> None:
    """The four terminal defaults of 6 Dec 2026 (tk_93a0c343): someone who
    never set them gets them; a stored value stays, also one equal to the old
    default; reading rewrites nothing."""
    from backend import app_settings

    client, data_root = env
    file = data_root / "settings.json"
    new = {"terminal.font_size": 19, "terminal.max_sessions": 32,
           "terminal.scheme": "sp-graphite", "terminal.scheme_scope": "window"}
    old = {"terminal.font_size": 13, "terminal.max_sessions": 36,
           "terminal.scheme": "sp-now", "terminal.scheme_scope": "terminal"}
    by_key = lambda: {s["key"]: s["value"] for g in client.get("/api/settings").json()["groups"] for s in g["settings"]}  # noqa: E731

    assert {key: by_key()[key] for key in new} == new      # a fresh install
    assert not file.exists()
    file.write_text(json.dumps({"terminal": {"agent": "codex"}, "ui": {"clock": "local"}}), encoding="utf-8")
    before = file.read_bytes()
    assert {key: by_key()[key] for key in new} == new      # settings of their own, none of the four
    assert {key: app_settings.load(data_root)[key] for key in new} == new
    assert file.read_bytes() == before

    file.write_text(json.dumps({"terminal": {name.split(".")[1]: value for name, value in old.items()}}), encoding="utf-8")
    before = file.read_bytes()
    assert {key: by_key()[key] for key in old} == old      # chosen before, the old values among them
    assert file.read_bytes() == before
    assert client.post("/api/settings", json={"values": {"terminal.agent": "codex"}}).status_code == 200
    stored = json.loads(file.read_text(encoding="utf-8"))["terminal"]
    assert stored == {"font_size": 13, "max_sessions": 36, "scheme": "sp-now", "scheme_scope": "terminal", "agent": "codex"}


def test_settings_save_refuses_damaged_or_unreadable_file_without_losing_projects_and_chats(env, tmp_path: Path) -> None:
    """app_settings.save and POST /api/settings share hookshared.edit_settings_doc's strict rule:
    broken JSON, non-object docs/sections, symlinks, directories, or permission errors refuse
    with a clear reason and file path, never creating .unreadable-* or dropping projects/chats;
    once repaired, saving succeeds and preserves projects/chats."""
    import os
    from backend import app_settings, example

    client, data_root = env
    path = data_root / "settings.json"

    # 1. Corrupt JSON carrying projects and chats: refuse with path + reason, preserve bytes, no .unreadable-*.
    broken = '{"projects": {"alpha": {"memory": false}}, "chats": {"cc-synth-01": {"memory": true}}'
    path.write_text(broken, encoding="utf-8")
    r_bad = client.post("/api/settings", json={"values": {"ui.poll_seconds": 10}})
    assert r_bad.status_code == 422
    detail_bad = r_bad.json()["detail"]
    assert str(path) in detail_bad
    assert "not valid JSON" in detail_bad
    assert path.read_text(encoding="utf-8") == broken
    assert list(data_root.glob("settings.json.unreadable-*")) == []
    assert list(data_root.glob("settings.json.corrupt-*")) == []

    # After manual repair, saving works and preserves projects + chats.
    path.write_text(broken + "}\n", encoding="utf-8")
    r_ok = client.post("/api/settings", json={"values": {"ui.poll_seconds": 10}})
    assert r_ok.status_code == 200
    repaired_doc = json.loads(path.read_text(encoding="utf-8"))
    assert repaired_doc["ui"]["poll_seconds"] == 10
    assert repaired_doc["projects"] == {"alpha": {"memory": False}}
    assert repaired_doc["chats"] == {"cc-synth-01": {"memory": True}}

    # 2. Empty file, non-object JSON, and non-object target section refuse without touching disk.
    for raw_body, expected_phrase in (
        ("", "not valid JSON"),
        ("[]\n", "not a JSON object"),
        ("null\n", "not a JSON object"),
        (json.dumps({"ui": "broken", "projects": {"alpha": {"memory": False}}}), "ui section is not a JSON object"),
    ):
        path.write_text(raw_body, encoding="utf-8")
        r = client.post("/api/settings", json={"values": {"ui.poll_seconds": 12}})
        assert r.status_code == 422, (raw_body, r.text)
        assert str(path) in r.json()["detail"]
        assert expected_phrase in r.json()["detail"]
        assert path.read_text(encoding="utf-8") == raw_body
        assert list(data_root.glob("settings.json.unreadable-*")) == []

    # 3. Symlink (POSIX) refuses with 409 and never follows or replaces the link.
    if os.name != "nt":
        target = tmp_path / "external-settings.json"
        target.write_text(json.dumps({"projects": {"alpha": {"memory": False}}}), encoding="utf-8")
        path.unlink()
        path.symlink_to(target)
        r_link = client.post("/api/settings", json={"values": {"ui.poll_seconds": 12}})
        assert r_link.status_code == 409
        assert str(path) in r_link.json()["detail"]
        assert "symbolic link" in r_link.json()["detail"]
        assert path.is_symlink()
        assert json.loads(target.read_text(encoding="utf-8")) == {"projects": {"alpha": {"memory": False}}}
        path.unlink()

    # 4. Directory at settings.json refuses with 409 and leaves directory intact.
    path.mkdir()
    r_dir = client.post("/api/settings", json={"values": {"ui.poll_seconds": 12}})
    assert r_dir.status_code == 409
    assert str(path) in r_dir.json()["detail"]
    assert "directory" in r_dir.json()["detail"]
    assert path.is_dir()
    path.rmdir()

    # 5. Unreadable settings.json (chmod 000 on POSIX non-root) refuses with 409 + path + permission denied.
    if os.name != "nt" and os.geteuid() != 0:
        guarded = json.dumps({"projects": {"alpha": {"memory": False}}, "chats": {"cc-synth-01": {"memory": True}}}) + "\n"
        path.write_text(guarded, encoding="utf-8")
        path.chmod(0o000)
        try:
            r_perm = client.post("/api/settings", json={"values": {"ui.poll_seconds": 15}})
            assert r_perm.status_code == 409
            assert str(path) in r_perm.json()["detail"]
            assert "permission denied" in r_perm.json()["detail"]
        finally:
            path.chmod(0o644)
        assert path.read_text(encoding="utf-8") == guarded
        assert client.post("/api/settings", json={"values": {"ui.poll_seconds": 15}}).status_code == 200
        assert json.loads(path.read_text(encoding="utf-8"))["projects"] == {"alpha": {"memory": False}}

    # 6. example.on_start on an empty data root with broken settings.json skips safely without touching the file.
    path.write_text(broken, encoding="utf-8")
    old_env = os.environ.get("SP_EXAMPLE")
    os.environ["SP_EXAMPLE"] = "1"
    try:
        example.on_start(client.app)
    finally:
        if old_env is None:
            os.environ.pop("SP_EXAMPLE", None)
        else:
            os.environ["SP_EXAMPLE"] = old_env
    assert path.read_text(encoding="utf-8") == broken
    assert not example.present(data_root)
    with pytest.raises(ValueError, match=r"not valid JSON"):
        app_settings.save(data_root, {"ui.poll_seconds": 20})

    # 7. example.replay on broken settings.json returns an error string and leaves settings.json untouched.
    replay_err = example.replay(client.app)
    assert str(path) in replay_err
    assert "not valid JSON" in replay_err
    assert path.read_text(encoding="utf-8") == broken

    # 8. POST /api/terminal/log/mode maps strict settings refusals to 422 (bad JSON) / 409 (symlink)
    #    with path + reason, and termlog.accept() survives expired Full when settings.json is a symlink.
    r_tl_bad = client.post("/api/terminal/log/mode", json={"mode": "full", "hours": 1})
    assert r_tl_bad.status_code == 422
    assert str(path) in r_tl_bad.json()["detail"]
    assert "not valid JSON" in r_tl_bad.json()["detail"]
    assert path.read_text(encoding="utf-8") == broken

    if os.name != "nt":
        import time as _time
        from backend import termlog

        ext = tmp_path / "symlink-full-settings.json"
        ext.write_text(json.dumps({"terminal": {"log": "full"}}), encoding="utf-8")
        path.unlink()
        path.symlink_to(ext)
        r_tl_link = client.post("/api/terminal/log/mode", json={"mode": "light"})
        assert r_tl_link.status_code == 409
        assert str(path) in r_tl_link.json()["detail"]
        assert "symbolic link" in r_tl_link.json()["detail"]
        assert path.is_symlink()

        now = _time.time()
        termlog.log_dir(data_root).mkdir(parents=True, exist_ok=True)
        (termlog.log_dir(data_root) / "state.json").write_text(
            json.dumps({"full_until": now - 60.0}), encoding="utf-8"
        )
        res_acc = termlog.accept(data_root, {"page": "w1", "rows": [{"t": int(now // 60 * 60)}], "events": [[1, "key", "t-1", 1, None]]}, now)
        assert res_acc["mode"] == "light"
        assert res_acc["kept"] == 1
        assert path.is_symlink()
        # full_until stays expired (was not cleared to trigger a fresh 2-hour Full window).
        assert termlog.mode(data_root, now + 5.0)["mode"] == "light"
        path.unlink()
