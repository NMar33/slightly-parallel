"""Codex's plan limits read through codex app-server (codexlimits.py)."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import app_settings, codexlimits, hookshared, usagelib
from tests.conftest import need

LIMITS_RESULT: dict[str, Any] = {
    "ordinaryUsageAllowed": True,
    "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": 1793813098},
                   "secondary": {"usedPercent": 0, "windowDurationMins": 10080, "resetsAt": 1794399898},
                   "planType": "plus", "rateLimitReachedType": None},
    "rateLimitsByLimitId": {"codex": {"limitId": "codex",
                                      "primary": {"usedPercent": 37, "windowDurationMins": 300, "resetsAt": 1793813098},
                                      "secondary": {"usedPercent": 12, "windowDurationMins": 10080, "resetsAt": 1794399898},
                                      "planType": "plus"}},
    "accountId": "f01e811e-5bb8-43a8-b34d-04c284101f1f",
}
USAGE_RESULT: dict[str, Any] = {
    "summary": {"lifetimeTokens": 232245512, "peakDailyTokens": 33340739},
    "dailyUsageBuckets": [{"startDate": "2026-09-21", "tokens": 324645}, {"startDate": "2026-09-22", "tokens": None}],
    "threadUsage": None,
}

FAKE = r'''
import json, sys, time
sys.stderr.write("warning: Codex's Linux sandbox uses bubblewrap\n"); sys.stderr.flush()
mode = %(mode)r
limits = json.loads(%(limits)r)
usage = json.loads(%(usage)r)
if mode == "old":
    sys.exit(2)
if mode == "tree":
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(%(pidfile)r, "w").write(str(child.pid))
    time.sleep(60)
for raw in sys.stdin:
    msg = json.loads(raw)
    if "id" not in msg:
        continue
    i, m = msg["id"], msg["method"]
    if mode == "silent":
        time.sleep(30)
    if m == "initialize":
        print(json.dumps({"id": i, "result": {"userAgent": "fake/0.163.0", "codexHome": "/x"}}))
        print(json.dumps({"method": "account/updated", "params": {"authMode": "chatgpt"}}))
    elif m == "account/read":
        if msg.get("params") != {"refreshToken": False}:
            print(json.dumps({"id": i, "error": {"code": -32600, "message": "Invalid request: missing field `params`"}}))
        elif mode == "out":
            print(json.dumps({"id": i, "result": {"account": None, "requiresOpenaiAuth": True}}))
        elif mode in ("api-key", "api-key-neterr"):
            print(json.dumps({"id": i, "result": {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}}))
        else:
            print(json.dumps({"id": i, "result": {"account": {"type": "chatgpt", "planType": "plus"}}}))
    elif m == "account/rateLimits/read":
        if mode == "neterr":
            print(json.dumps({"id": i, "error": {"code": -32000, "message": "failed to fetch usage: dns error for me@example.com"}}))
        elif mode == "api-key":
            print(json.dumps({"id": i, "error": {"code": -32600, "message": "chatgpt authentication required to read rate limits"}}))
        elif mode == "api-key-neterr":
            print(json.dumps({"id": i, "error": {"code": -32000, "message": "failed to fetch usage: connection timed out contacting https://auth.openai.com"}}))
        else:
            print(json.dumps({"id": i, "result": limits}))
    elif m == "account/usage/read":
        if mode != "nousage":
            print(json.dumps({"id": i, "result": usage}))
    sys.stdout.flush()
'''


def fake_codex(tmp_path: Path, mode: str = "ok", limits: dict[str, Any] | None = None) -> str:
    """A ``codex`` on disk that speaks the app-server protocol; its path."""
    script = tmp_path / "fake_codex.py"
    script.write_text(FAKE % {"mode": mode, "limits": json.dumps(limits or LIMITS_RESULT), "usage": json.dumps(USAGE_RESULT),
                              "pidfile": str(tmp_path / "child.pid")})
    if os.name == "nt":
        exe = tmp_path / "codex.cmd"
        exe.write_text(f'@"{sys.executable}" -I "{script}" %*\r\n')
        return str(exe)
    exe = tmp_path / "codex"
    exe.write_text(f"#!/bin/sh\nexec '{sys.executable}' -I '{script}' \"$@\"\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


def test_the_limits_line_takes_the_codex_bucket_by_window_length() -> None:
    line = codexlimits.limits_line(LIMITS_RESULT, "2026-11-05T01:00:00")
    assert line is not None
    assert line["tool"] == "codex" and line["source"] == "app-server" and line["plan"] == "plus"
    assert line["five_hour"]["used"] == 37.0 and line["five_hour"]["span_s"] == 300 * 60
    assert line["seven_day"]["used"] == 12.0 and line["seven_day"]["span_s"] == 10080 * 60
    assert line["five_hour"]["resets_at"] == hookshared.epoch_local(1793813098)
    assert line["account_id"] == "f01e811e-5bb8-43a8-b34d-04c284101f1f"
    assert line["model"] == "" and line["session"] == "" and len(line["account"]) == 12


def test_a_window_of_another_length_is_not_written_as_a_known_one() -> None:
    odd = {"rateLimits": {"primary": {"usedPercent": 5, "windowDurationMins": 60, "resetsAt": 1793813098},
                          "secondary": {"usedPercent": 9, "windowDurationMins": 10080, "resetsAt": 1794399898}}}
    line = codexlimits.limits_line(odd, "2026-11-05T01:00:00")
    assert line is not None and "five_hour" not in line and line["seven_day"]["used"] == 9.0
    only_odd = {"rateLimits": {"primary": {"usedPercent": 5, "windowDurationMins": 60, "resetsAt": 1}}}
    assert codexlimits.limits_line(only_odd, "2026-11-05T01:00:00") is None


def test_read_speaks_to_a_codex_on_disk(tmp_path: Path) -> None:
    got = codexlimits.read(timeout=10, exe=fake_codex(tmp_path), at="2026-11-05T01:00:00")
    assert got["ok"], got
    assert got["limits_line"]["five_hour"]["used"] == 37.0
    assert got["account_id"].startswith("f01e811e")
    assert got["usage"]["days"] == [{"date": "2026-09-21", "tokens": 324645}, {"date": "2026-09-22", "tokens": None}]
    assert got["usage"]["summary"]["lifetimeTokens"] == 232245512


def test_read_names_its_causes(tmp_path: Path) -> None:
    assert codexlimits.read(exe="")["cause"] == "codex is not on this machine"
    (tmp_path / "old").mkdir()
    assert codexlimits.read(timeout=10, exe=fake_codex(tmp_path / "old", mode="old"))["cause"] == "codex has no app-server (older version)"
    (tmp_path / "out").mkdir()
    assert codexlimits.read(timeout=10, exe=fake_codex(tmp_path / "out", mode="out"))["cause"] == "not signed in"
    (tmp_path / "neterr").mkdir()
    assert codexlimits.read(timeout=10, exe=fake_codex(tmp_path / "neterr", mode="neterr"))["cause"] == "failed to fetch usage: dns error for <address>"
    (tmp_path / "silent").mkdir()
    t0 = time.monotonic()
    assert codexlimits.read(timeout=1.5, exe=fake_codex(tmp_path / "silent", mode="silent"))["cause"] == "no answer in 1.5 s"
    assert time.monotonic() - t0 < 10   # the process was killed, not waited for


def test_an_api_key_login_explains_why_plan_limits_are_unavailable(tmp_path: Path) -> None:
    got = codexlimits.read(timeout=10, exe=fake_codex(tmp_path, mode="api-key"))
    assert got == {"ok": False, "cause": "plan limits need a ChatGPT login"}


def test_an_api_key_login_keeps_the_fallback_for_other_auth_errors(tmp_path: Path) -> None:
    got = codexlimits.read(timeout=10, exe=fake_codex(tmp_path, mode="api-key-neterr"))
    assert got == {"ok": False, "cause": "not signed in"}


def test_a_hung_usage_read_keeps_the_limits(tmp_path: Path) -> None:
    got = codexlimits.read(timeout=3, exe=fake_codex(tmp_path, mode="nousage"))
    assert got["ok"] and got["limits_line"]["five_hour"]["used"] == 37.0 and got["usage"] is None


def test_a_read_that_times_out_ends_what_the_wrapper_started(tmp_path: Path) -> None:
    try:
        import psutil
    except ImportError:
        need("psutil")
    assert codexlimits.read(timeout=8, exe=fake_codex(tmp_path, mode="tree"))["cause"] == "no answer in 8 s"
    child = int((tmp_path / "child.pid").read_text())
    for _ in range(50):
        try:
            if psutil.Process(child).status() == psutil.STATUS_ZOMBIE:
                return
        except psutil.NoSuchProcess:   # gone, also between two looks
            return
        time.sleep(0.1)
    raise AssertionError("the program the wrapper started is still running")


def test_codex_is_found_outside_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(codexlimits.Path, "home", lambda: tmp_path)
    assert codexlimits.find_codex() == ""
    for version in ("v9.1.0", "v24.15.0"):
        folder = tmp_path / ".nvm" / "versions" / "node" / version / "bin"
        folder.mkdir(parents=True)
        fake_codex(folder)
    if os.name != "nt":
        assert "v24.15.0" in codexlimits.find_codex()


def _values(**over: Any) -> dict[str, Any]:
    return {**app_settings.defaults(), **over}


def test_poll_writes_the_reading_the_account_file_and_the_state(tmp_path: Path) -> None:
    now = datetime(2026, 11, 5, 1, 0, 0).timestamp()
    exe = fake_codex(tmp_path)
    st = codexlimits.poll(tmp_path, _values(), now=now, reader=lambda: codexlimits.read(exe=exe, at="2026-11-05T01:00:00"))
    assert st["written"] and st["failures"] == 0 and st["cause"] == ""
    assert st["last_success"] == "2026-11-05T01:00:00" and st["next_attempt"] == "2026-11-05T07:00:00"
    rows, _bad = usagelib.limit_history(tmp_path)
    assert rows["codex"][-1]["source"] == "app-server" and rows["codex"][-1]["five_hour"]["used"] == 37.0
    account = json.loads((tmp_path / ".usage" / "codex-account.json").read_text())
    assert account["days"][0] == {"date": "2026-09-21", "tokens": 324645}
    state = codexlimits.state(tmp_path, _values())
    assert state["last_success"] == "2026-11-05T01:00:00" and state["every_hours"] == 6 and state["enabled"]
    # Fresh: not due before the next attempt; due after it.
    assert not codexlimits.due(tmp_path, _values(), now=now + 3600) or not codexlimits.detect()["found"]
    assert codexlimits.due(tmp_path, _values(), now=now + 7 * 3600) == codexlimits.detect()["found"]


def test_a_failing_poll_backs_off_and_keeps_its_cause(tmp_path: Path) -> None:
    now = datetime(2026, 11, 5, 1, 0, 0).timestamp()
    bad = lambda: {"ok": False, "cause": "not signed in"}  # noqa: E731
    st = codexlimits.poll(tmp_path, _values(), now=now, reader=bad)
    assert st["failures"] == 1 and st["cause"] == "not signed in" and st["next_attempt"] == "2026-11-05T01:15:00"
    st = codexlimits.poll(tmp_path, _values(), now=now + 900, reader=bad)
    assert st["failures"] == 2 and st["next_attempt"] == "2026-11-05T02:15:00"
    st = codexlimits.poll(tmp_path, _values(), now=now + 4500, reader=bad)
    assert st["failures"] == 3 and st["next_attempt"] == "2026-11-05T08:15:00"
    # The backoff never passes the setting's interval.
    st = codexlimits.poll(tmp_path, _values(**{"usage.codex_poll_hours": 1}), now=now + 4500, reader=bad)
    assert st["next_attempt"] == "2026-11-05T03:15:00"
    assert not (tmp_path / ".usage" / "limits.jsonl").exists()
    assert codexlimits.state(tmp_path, _values())["cause"] == "not signed in"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(("old_hours", "new_hours"), [(6, 1), (1, 6)])
def test_interval_change_takes_effect_on_the_next_poller_tick(tmp_path, monkeypatch, legacy, old_hours, new_hours):
    monkeypatch.setattr(codexlimits, "detect", lambda: {"found": True})
    at = datetime(2026, 1, 15, 12).timestamp()

    def read_ok():
        return {"ok": True, "limits_line": codexlimits.limits_line(LIMITS_RESULT, hookshared.epoch_local(at))}

    codexlimits.poll(tmp_path, _values(**{"usage.codex_poll_hours": old_hours}), now=at, reader=read_ok)
    app_settings.save(tmp_path, {"usage.codex_poll_hours": old_hours})
    path = tmp_path / ".usage" / "codex-poll.json"
    if legacy:
        saved = json.loads(path.read_text(encoding="utf-8"))
        del saved["next_epoch"]
        path.write_text(json.dumps(saved), encoding="utf-8")
    before = path.read_bytes()
    scheduled = codexlimits.Poller(tmp_path)
    calls = []
    monkeypatch.setattr(codexlimits, "poll", lambda root, values: calls.append((root, values["usage.codex_poll_hours"])))

    app_settings.save(tmp_path, {"usage.codex_poll_hours": new_hours})
    deadline = at + new_hours * 3600
    assert codexlimits.state(tmp_path)["next_attempt"] == hookshared.epoch_local(deadline)
    if new_hours > old_hours:
        assert not codexlimits.due(tmp_path, app_settings.load(tmp_path), now=at + old_hours * 3600)
    monkeypatch.setenv("SP_NOW", hookshared.epoch_local(deadline - 60))
    assert not scheduled.tick()
    assert not calls
    monkeypatch.setenv("SP_NOW", hookshared.epoch_local(deadline))
    assert scheduled.tick()
    assert calls == [(tmp_path, new_hours)]
    assert path.read_bytes() == before


def test_interval_changes_keep_an_existing_failure_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(codexlimits, "detect", lambda: {"found": True})
    at = datetime(2026, 1, 15, 12).timestamp()
    codexlimits.poll(tmp_path, _values(), now=at, reader=lambda: {
        "ok": True, "limits_line": codexlimits.limits_line(LIMITS_RESULT, hookshared.epoch_local(at)),
    })
    failed = codexlimits.poll(tmp_path, _values(), now=at + 6 * 3600,
                             reader=lambda: {"ok": False, "cause": "dns error"})
    for hours in (1, 12):
        values = _values(**{"usage.codex_poll_hours": hours})
        assert not codexlimits.due(tmp_path, values, now=failed["next_epoch"] - 1)
        assert codexlimits.due(tmp_path, values, now=failed["next_epoch"])
        assert codexlimits.state(tmp_path, values)["next_attempt"] == failed["next_attempt"]


def test_changed_interval_keeps_the_successful_attempts_subseconds(tmp_path, monkeypatch):
    monkeypatch.setattr(codexlimits, "detect", lambda: {"found": True})
    at = datetime(2026, 1, 15, 12).timestamp() + 0.125
    codexlimits.poll(tmp_path, _values(), now=at, reader=lambda: {
        "ok": True, "limits_line": codexlimits.limits_line(LIMITS_RESULT, hookshared.epoch_local(at)),
    })
    values = _values(**{"usage.codex_poll_hours": 1})
    assert not codexlimits.due(tmp_path, values, now=at + 3600 - 0.0625)
    assert codexlimits.due(tmp_path, values, now=at + 3600)


def test_saved_deadline_can_disambiguate_a_success_in_the_repeated_hour(tmp_path, monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("Windows: a process cannot set its own time zone (no time.tzset)")
    monkeypatch.setattr(codexlimits, "detect", lambda: {"found": True})
    try:
        with monkeypatch.context() as zone:
            zone.setenv("TZ", "Europe/Berlin")
            time.tzset()
            at = datetime(2025, 10, 26, 2, 30, 0, 125000, fold=0).timestamp()
            codexlimits.poll(tmp_path, _values(**{"usage.codex_poll_hours": 1}), now=at, reader=lambda: {
                "ok": True, "limits_line": codexlimits.limits_line(LIMITS_RESULT, hookshared.epoch_local(at)),
            })
            values = _values(**{"usage.codex_poll_hours": 6})
            assert not codexlimits.due(tmp_path, values, now=at + 6 * 3600 - 1)
            assert codexlimits.due(tmp_path, values, now=at + 6 * 3600)
            assert codexlimits.state(tmp_path, values)["next_attempt"] == "2025-10-26T07:30:00"
    finally:
        time.tzset()


def test_another_cause_starts_the_backoff_over(tmp_path: Path) -> None:
    now = datetime(2026, 11, 5, 9, 0, 0).timestamp()
    codexlimits.poll(tmp_path, _values(), now=now, reader=lambda: {"ok": False, "cause": "not signed in"})
    st = codexlimits.poll(tmp_path, _values(), now=now + 60, reader=lambda: {"ok": False, "cause": "dns error"})
    assert st["failures"] == 1 and st["next_attempt"] == "2026-11-05T09:16:00"


def test_the_poller_waits_for_the_network_after_the_machine_slept(tmp_path: Path) -> None:
    p = codexlimits.Poller(tmp_path)
    assert p._settled(1000.0)                     # the first look
    assert p._settled(1060.0)                     # a minute later
    assert not p._settled(30000.0)                # the clock jumped: it slept
    assert not p._settled(30060.0)
    assert p._settled(30000.0 + codexlimits.SETTLE_S)


def test_the_poll_is_off_by_the_setting(tmp_path: Path) -> None:
    assert not codexlimits.due(tmp_path, _values(**{"usage.codex_poll": False}))


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    from backend.server import create_app
    root = tmp_path / "root"
    root.mkdir()
    (root / "projects").mkdir()
    app = create_app(root, watch=False)
    return TestClient(app)


def test_the_limits_answer_carries_the_poll_state(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codexlimits, "find_codex", lambda: "/usr/bin/codex")
    got = client.get("/api/usage/limits").json()
    assert got["codex_poll"]["found"] and got["codex_poll"]["every_hours"] == 6 and got["codex_poll"]["cause"] == ""


def test_refresh_is_the_operators_and_keeps_a_fresh_reading(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codexlimits, "find_codex", lambda: "")
    assert client.post("/api/usage/limits/refresh", json={}).json() == {"refreshed": False, "why": "absent"}
    monkeypatch.setattr(codexlimits, "find_codex", lambda: "/usr/bin/codex")
    r = client.post("/api/usage/limits/refresh", json={"agent_id": "codex-abc"})
    assert r.status_code == 422 and "operator" in r.json()["detail"]
    root = Path(client.app.state.settings.data_root)
    (root / ".usage").mkdir(exist_ok=True)
    at = datetime.now().replace(microsecond=0).isoformat()
    (root / ".usage" / "limits.jsonl").write_text(json.dumps(
        {"at": at, "tool": "codex", "account": "aaaaaaaaaaaa", "model": "", "session": "",
         "five_hour": {"used": 3.0, "resets_at": at}, "source": "app-server"}) + "\n")
    assert client.post("/api/usage/limits/refresh", json={}).json() == {"refreshed": False, "why": "fresh"}
    ran: list[Any] = []
    monkeypatch.setattr(codexlimits, "refresh_wanted", lambda _root, now=None: True)
    monkeypatch.setattr(codexlimits, "poll", lambda root, *a, **k: ran.append(root))
    assert client.post("/api/usage/limits/refresh", json={}).json() == {"refreshed": True}
    for _ in range(50):
        if ran:
            break
        time.sleep(0.02)
    assert ran == [root]


def test_the_poller_thread_starts_and_stops(tmp_path: Path) -> None:
    p = codexlimits.Poller(tmp_path)
    p.start()
    p.stop(wait=2)
    assert p._thread is not None and not p._thread.is_alive()


def test_limits_append_keeps_the_series_with_rollout_lines(tmp_path: Path) -> None:
    """An app-server reading and a rollout reading of the same CODEX_HOME are one series."""
    from backend import hookshared
    rollout = hookshared.limits_line_codex({"primary": {"used_percent": 20, "window_minutes": 300, "resets_at": 1793813098}},
                                           "2026-11-05T00:50:00")
    hookshared.limits_append(tmp_path, rollout, now=datetime(2026, 11, 5, 0, 50).timestamp())
    line = codexlimits.limits_line(LIMITS_RESULT, "2026-11-05T01:00:00")
    assert line is not None and line["account"] == rollout["account"]
    assert hookshared.limits_append(tmp_path, line, now=datetime(2026, 11, 5, 1, 0).timestamp())
    got = usagelib.limits(tmp_path, datetime(2026, 11, 5, 1, 1))["codex"]
    assert got["accounts_n"] == 1 and got["source"] == "app-server" and got["five_hour"]["used"] == 37.0


def test_no_tmp_files_left(tmp_path: Path) -> None:
    codexlimits.poll(tmp_path, _values(), now=time.time(), reader=lambda: {"ok": False, "cause": "x"})
    assert not [p for p in (tmp_path / ".usage").iterdir() if p.suffix == ".tmp"]


def test_the_poll_reads_one_clock_sp_now(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``due`` and the reading's age follow SP_NOW like ``poll`` does (one clock)."""
    monkeypatch.setattr(codexlimits, "detect", lambda: {"found": True})
    monkeypatch.setenv("SP_NOW", "2026-11-05T01:00:00")
    codexlimits.poll(tmp_path, _values(), reader=lambda: {"ok": False, "cause": "x"})
    assert codexlimits._read_state(tmp_path)["next_attempt"] == "2026-11-05T01:15:00"
    assert not codexlimits.due(tmp_path, _values())
    monkeypatch.setenv("SP_NOW", "2026-11-05T01:16:00")
    assert codexlimits.due(tmp_path, _values())
    line = {"at": "2026-11-05T01:00:00", "tool": "codex", "account": "a", "five_hour": {"used": 3.0}}
    hookshared.limits_append(tmp_path, line, now=datetime(2026, 11, 5, 1, 0).timestamp())
    assert codexlimits.newest_reading_age_s(tmp_path) == 16 * 60


RECORDED = json.loads((Path(__file__).resolve().parents[2] / "testdata" / "codex" / "app-server-chatgpt.json")
                      .read_text(encoding="utf-8"))


def test_a_recorded_answer_from_a_chatgpt_login_is_read() -> None:
    """Codex's own answer to account/rateLimits/read with a Plus plan
    (credits, reset credits and the rest kept as they came)."""
    result = RECORDED["rate_limits_read"]["result"]
    line = codexlimits.limits_line(result, "2026-11-10T16:20:00")
    assert line is not None and line["plan"] == "plus" and line["source"] == "app-server"
    assert line["five_hour"] == {"used": 1.0, "resets_at": hookshared.epoch_local(1794306054), "span_s": 300 * 60}
    assert line["seven_day"] == {"used": 64.0, "resets_at": hookshared.epoch_local(1794399898), "span_s": 10080 * 60}
    assert line["account_id"] == "00000000-0000-0000-0000-000000000000"
    assert "@" not in json.dumps(RECORDED).replace("user@example.com", "")


def test_read_takes_the_recorded_answer_through_the_protocol(tmp_path: Path) -> None:
    got = codexlimits.read(timeout=10, exe=fake_codex(tmp_path, limits=RECORDED["rate_limits_read"]["result"]),
                           at="2026-11-10T16:20:00")
    assert got["ok"], got
    assert got["limits_line"]["seven_day"]["used"] == 64.0 and got["limits_line"]["plan"] == "plus"


def _make_exe(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (f"{name}.cmd" if os.name == "nt" else name)
    target.write_text("@echo off\r\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        target.chmod(0o755)
    return target


def test_find_program_finds_agents_under_nvm_and_local_bin_outside_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(codexlimits.Path, "home", lambda: tmp_path)
    for name in ("claude", "codex", "opencode", "agy"):
        assert codexlimits.find_program(name) == ""
    for version in ("v18.19.0", "v24.15.0"):
        nvm_bin = tmp_path / ".nvm" / "versions" / "node" / version / "bin"
        for name in ("claude", "codex", "opencode"):
            _make_exe(nvm_bin, name)
    _make_exe(tmp_path / ".local" / "bin", "agy")
    for name in ("claude", "codex", "opencode"):
        found = codexlimits.find_program(name)
        assert "v24.15.0" in found and Path(found).stem.lower() == name
    found_agy = codexlimits.find_program("agy")
    assert ".local" in found_agy and Path(found_agy).stem.lower() == "agy"


def test_antigravity_resume_start_and_running_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    import psutil
    from backend import termlib

    assert "agy" in termlib.AGENT_PROGRAMS
    assert termlib.resume_command("antigravity", "00000000-0000-4000-8000-000000000001") == (
        "agy --conversation 00000000-0000-4000-8000-000000000001"
    )
    assert termlib.resume_command("antigravity", "--dangerously-skip-permissions") == ""
    assert termlib.resume_command("antigravity", "abc; rm -rf /") == ""
    cmd = termlib.start_command("antigravity", {"id": "tk_1", "title": "Fix restore"}, "bash")
    assert cmd.startswith("agy --no-server --prompt-interactive ") and "tk_1" in cmd

    procs = [
        SimpleNamespace(info={"cmdline": ["/home/u/.local/bin/agy", "--conversation", "ref-1"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["agy", "-r", "ref-2"], "status": "sleeping"}),
        SimpleNamespace(info={"cmdline": ["agy", "--resume", "ref-3"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["agy", "--conversation=ref-eq1"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["claude", "--resume=ref-eq2"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["claude", "-r=ref-eq3"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["opencode", "--session", "ref-oc1"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["opencode", "-s", "ref-oc2"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["opencode", "--session=ref-oc3"], "status": "running"}),
        SimpleNamespace(info={"cmdline": [r"C:\Users\u\AppData\Roaming\npm\codex.cmd", "resume", "ref-win1"], "status": "running"}),
        SimpleNamespace(info={"cmdline": [r"C:\Tools\AGY.EXE", "--conversation", "ref-win2"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["/home/u/.nvm/versions/node/v24.15.0/bin/node", "/home/u/.nvm/versions/node/v24.15.0/bin/claude", "-r", "ref-node1"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["node.exe", r"C:\nvm\codex.js", "resume", "ref-node2"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["node", "/opt/opencode.mjs", "--session=ref-node3"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["node", "/opt/agy.cjs", "--conversation", "ref-node4"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["agy", "--conversation", "ref-z"], "status": psutil.STATUS_ZOMBIE}),
        SimpleNamespace(info={"cmdline": ["python", "--resume", "ref-other"], "status": "running"}),
        SimpleNamespace(info={"cmdline": ["node", "/opt/app.js", "--resume", "ref-other"], "status": "running"}),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: procs)
    wanted = {
        "ref-1", "ref-2", "ref-3", "ref-eq1", "ref-eq2", "ref-eq3",
        "ref-oc1", "ref-oc2", "ref-oc3", "ref-win1", "ref-win2",
        "ref-node1", "ref-node2", "ref-node3", "ref-node4", "ref-z", "ref-other",
    }
    assert termlib.running_resume_refs(wanted) == wanted - {"ref-z", "ref-other"}


def test_start_restored_resolves_nvm_and_local_agents_with_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import drafteditor, termlib

    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(codexlimits.Path, "home", lambda: tmp_path)
    nvm_bin = tmp_path / ".nvm" / "versions" / "node" / "v24.15.0" / "bin"
    local_bin = tmp_path / ".local" / "bin"
    exes = {
        "claude": _make_exe(nvm_bin, "claude"),
        "opencode": _make_exe(nvm_bin, "opencode"),
        "codex": _make_exe(nvm_bin, "codex"),
        "agy": _make_exe(local_bin, "agy"),
    }
    monkeypatch.setattr(termlib, "_codex_has_no_daemon", lambda _exe: False)
    monkeypatch.setattr(drafteditor, "for_restore", lambda *_a, **_kw: [])

    cases = [
        ("claude -r ses-1", "cc-11111111", "claude-code", exes["claude"]),
        ("opencode --session ses-2", "oc-22222222", "opencode", exes["opencode"]),
        ("agy --conversation ses-3", "ag-33333333", "antigravity", exes["agy"]),
        ("codex resume ses-4", "codex-44444444", "codex", exes["codex"]),
    ]
    seen: dict[str, Any] = {}
    monkeypatch.setattr(termlib, "tmux_starting", lambda _root, *args: seen.setdefault("tmux", args))
    monkeypatch.setattr(termlib, "tmux", lambda _root, *args, **_kw: None)
    monkeypatch.setattr(
        termlib, "_verify_restored_agent",
        lambda _root, _sid, argv, tool, service=False: (seen.update(argv=argv, tool=tool) or ("restored", "")),
    )
    for command, agent_id, expected_tool, expected_exe in cases:
        seen.clear()
        status, reason = termlib._start_restored(tmp_path, "t12345678", ["new-session"], command, agent_id)
        assert (status, reason) == ("restored", "")
        assert seen["tool"] == expected_tool
        assert os.path.normcase(seen["argv"][0]) == os.path.normcase(str(expected_exe))
        tmux_args = list(seen["tmux"])
        env_idx = tmux_args.index("/usr/bin/env")
        assert os.path.normcase(tmux_args[env_idx + 1]).startswith(
            os.path.normcase(f"PATH={expected_exe.parent}{os.pathsep}")
        )
        assert os.path.normcase(tmux_args[env_idx + 2]) == os.path.normcase(str(expected_exe))

    # Empty PATH must not gain a trailing pathsep (which means "." in POSIX PATH).
    monkeypatch.setenv("PATH", "")
    seen.clear()
    status, reason = termlib._start_restored(tmp_path, "t12345678", ["new-session"], "agy --conversation ses-3", "ag-33333333")
    assert (status, reason) == ("restored", "")
    tmux_args = list(seen["tmux"])
    env_idx = tmux_args.index("/usr/bin/env")
    assert os.path.normcase(tmux_args[env_idx + 1]) == os.path.normcase(f"PATH={exes['agy'].parent}")

    # Missing executable raises a clear TmuxError naming the agent.
    exes["agy"].unlink()
    with pytest.raises(termlib.TmuxError, match="Antigravity could not be found for restore"):
        termlib._start_restored(tmp_path, "t12345678", ["new-session"], "agy --conversation ses-3", "ag-33333333")


def _real_node_binary() -> Path | None:
    """Resolve the actual Node executable (skipping shell shims)."""
    import shutil
    import subprocess

    node = shutil.which("node") or codexlimits.find_program("node")
    if not node:
        return None
    got = subprocess.run([node, "-p", "process.execPath"], capture_output=True, text=True, timeout=5, check=False)
    candidate = Path(got.stdout.strip()).resolve() if got.returncode == 0 and got.stdout.strip() else None
    return candidate if candidate and candidate.is_file() and candidate.name == "node" else None


def test_real_tmux_restore_and_resume_in_window_with_minimal_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real tmux end-to-end check: both _start_restored (agy in ~/.local/bin)
    and resume_in_window (nvm claude requiring its bin dir on PATH) pass
    unmocked _verify_restored_agent on Linux and macOS when PATH is empty."""
    from tempfile import TemporaryDirectory
    from backend import termlib

    real_tmux = termlib.tmux_path()
    if os.name == "nt" or real_tmux is None:
        pytest.skip("tmux is not installed")
    real_node = _real_node_binary()
    if real_node is None:
        pytest.skip("node is not installed")

    rule = "─" * 40
    # Short /tmp dir + TMUX_TMPDIR stay within macOS's 104-byte AF_UNIX limit.
    with TemporaryDirectory(prefix="sp-ag-res-", dir="/tmp") as directory:
        scratch = Path(directory)
        home = scratch / "home"
        sockets = scratch / "sock"
        data_root = scratch / "root"
        work = scratch / "work"
        local_bin = home / ".local" / "bin"
        nvm_bin = home / ".nvm" / "versions" / "node" / "v24.15.0" / "bin"
        for folder in (sockets, data_root, work, local_bin, nvm_bin):
            folder.mkdir(parents=True, mode=0o700)

        (local_bin / "node").symlink_to(real_node)
        (nvm_bin / "node").symlink_to(real_node)

        # Sentinel inside nvm's bin dir proves PATH injection reached the tmux pane.
        sentinel = nvm_bin / "sp-nvm-node-sentinel"
        sentinel.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        sentinel.chmod(0o755)

        agy_composer = f"\x1b[H{rule}\n> \n{rule}\x1b[2;3H"
        agy_exe = local_bin / "agy"
        agy_exe.write_text(
            "#!/usr/bin/env node\n"
            f"if (process.env.PATH !== {json.dumps(str(local_bin))}) process.exit(43);\n"
            f"process.stdout.write({json.dumps(agy_composer)});\n"
            "setInterval(() => {}, 60000);\n",
            encoding="utf-8",
        )
        agy_exe.chmod(0o755)

        claude_composer = f"\x1b[H{rule}\n❯ \n{rule}\x1b[2;3H"
        claude_exe = nvm_bin / "claude"
        claude_exe.write_text(
            "#!/usr/bin/env node\n"
            "const { execFileSync } = require('child_process');\n"
            f"if (process.env.PATH !== {json.dumps(str(nvm_bin))}) process.exit(43);\n"
            "execFileSync('sp-nvm-node-sentinel');\n"
            f"process.stdout.write({json.dumps(claude_composer)});\n"
            "setInterval(() => {}, 60000);\n",
            encoding="utf-8",
        )
        claude_exe.chmod(0o755)

        monkeypatch.setenv("PATH", "")
        monkeypatch.setenv("TMUX_TMPDIR", str(sockets))
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("TMUX_PANE", raising=False)
        monkeypatch.setattr(codexlimits.Path, "home", lambda: home)
        monkeypatch.setattr(termlib, "tmux_path", lambda: real_tmux)

        sid_restore = "tag000001"
        sid_resume = "tcc000002"
        try:
            opening = [
                "new-session", "-d", "-s", termlib.PREFIX + sid_restore,
                "-x", "80", "-y", "24", "-c", str(work),
            ]
            status, reason = termlib._start_restored(
                data_root, sid_restore, opening,
                "agy --conversation 00000000-0000-4000-8000-000000000002", "ag-11111111",
            )
            assert (status, reason) == ("restored", "")

            # Seed a live tmux tab, then open a resumed nvm agent in a new window.
            seeded = termlib.tmux(
                data_root, "new-session", "-d", "-s", termlib.PREFIX + sid_resume,
                "-x", "80", "-y", "24", "-c", str(work),
                "/bin/sh", "-c", "while IFS= read -r _; do :; done",
            )
            assert seeded.returncode == 0, seeded.stderr
            row = {"id": sid_resume, "cwd": str(work)}
            status2, reason2 = termlib.resume_in_window(
                data_root, row,
                "claude -r 00000000-0000-4000-8000-000000000003", "claude-code", "cc-22222222",
            )
            assert (status2, reason2) == ("restored", "")
        finally:
            termlib.tmux_read(data_root, "kill-server")
