"""The Usage page's analysis (usageanalysis.py): the window's pace, what a
dollar takes of the window, resumes after a long break, replies by context."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import usageanalysis, usagelib


def _reading(at: datetime, used: float, resets: datetime, account: str = "aaaaaaaaaaaa") -> dict[str, Any]:
    return {"at": at.isoformat(), "account": account, "five_hour": {"used": used, "resets_at": resets.isoformat()}}


def _held(row: dict[str, Any]) -> dict[str, Any]:
    return {"five_hour": row["five_hour"], "read_at": row["at"]}


def _slots(start: datetime, minutes: int, model: str, usd_per_slot: float) -> dict[tuple[str, str], int]:
    out = {}
    for i in range(0, minutes, 10):
        at = (start + timedelta(minutes=i)).isoformat()
        out[(at[:15] + "0", model)] = int(usd_per_slot * 1_000_000)
    return out


def test_a_dollar_of_each_model_is_measured_from_windows_it_made() -> None:
    ref = datetime(2026, 11, 10, 12, 0)
    w1 = datetime(2026, 11, 9, 10, 0)
    w2 = datetime(2026, 11, 9, 16, 0)
    series = [_reading(w1, 10, w1 + timedelta(hours=5)), _reading(w1 + timedelta(minutes=60), 4, w1 + timedelta(hours=5)),
              _reading(w1 + timedelta(minutes=120), 40, w1 + timedelta(hours=5)),
              _reading(w2, 0, w2 + timedelta(hours=5)), _reading(w2 + timedelta(minutes=120), 30, w2 + timedelta(hours=5))]
    slots = {**_slots(w1, 120, "claude-opus-5-5", 5.0), **_slots(w2, 120, "claude-fable-5-1", 2.0)}
    got = {m["model"]: m for m in usageanalysis.units(series, slots, ref)["models"]}
    # Opus: 10% to 40% (the 4% is an older reading sent again) over 12 slots of $5.
    assert got["claude-opus-5-5"]["pct_per_usd"] == 0.5
    assert got["claude-fable-5-1"]["windows"] == 1 and got["claude-fable-5-1"]["window_usd"] == 80


def test_a_window_cut_at_the_cap_and_a_mixed_one_give_no_model_its_number() -> None:
    ref = datetime(2026, 11, 10, 12, 0)
    w = datetime(2026, 11, 9, 10, 0)
    series = [_reading(w, 50, w + timedelta(hours=5)), _reading(w + timedelta(minutes=60), 99, w + timedelta(hours=5)),
              _reading(w + timedelta(minutes=120), 100, w + timedelta(hours=5))]
    slots = {**_slots(w, 120, "claude-opus-5-5", 1.0), **_slots(w, 120, "claude-fable-5-1", 1.0)}
    u = usageanalysis.units(series, slots, ref)
    assert u["models"] == [] and u["mixed"] == 1


def test_the_pace_says_when_the_window_runs_out() -> None:
    now = datetime(2026, 11, 10, 12, 0)
    resets = datetime(2026, 11, 10, 15, 0)
    series = [_reading(now - timedelta(minutes=60), 40, resets), _reading(now - timedelta(minutes=30), 55, resets),
              _reading(now, 70, resets)]
    w = usageanalysis.window_now(series, {}, now, reading=_held(series[-1]))
    assert w is not None and w["pace_per_hour"] == 30.0 and w["runs_out_at"] == "2026-11-10T13:00:00" and not w["lasts"]
    slow = [_reading(now - timedelta(minutes=60), 10, resets), _reading(now, 12, resets)]
    w = usageanalysis.window_now(slow, {}, now, reading=_held(slow[-1]))
    assert w is not None and w["lasts"] and w["runs_out_at"] is None
    assert usageanalysis.window_now(slow, {}, resets + timedelta(minutes=1), reading=_held(slow[-1])) is None


@pytest.mark.parametrize("new_account", ["first", "second"])
def test_the_overview_uses_the_held_window_after_an_idle_heartbeat(client: TestClient, data_root: Path,
                                                                  monkeypatch, new_account: str) -> None:
    start = datetime(2026, 11, 10, 10)
    ref = start + timedelta(hours=1)
    old_end = start + timedelta(hours=6)
    new_end = start + timedelta(hours=5, minutes=30)
    fresh = start + timedelta(minutes=30)
    old = {**_reading(start, 80, old_end, "first"), "tool": "claude-code", "session": "idle"}
    rows = [
        old,
        {**_reading(start + timedelta(minutes=20), 90, old_end, "first"), "tool": "claude-code", "session": "live"},
        {**_reading(fresh, 0, new_end, new_account), "tool": "claude-code", "session": "live"},
        {**old, "at": (start + timedelta(minutes=45)).isoformat(), "repeat": True},
    ]
    path = data_root / ".usage" / usagelib.LIMITS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    monkeypatch.setenv("SP_NOW", ref.isoformat())
    card = client.get("/api/usage/limits").json()["limits"]["claude-code"]
    overview = client.get("/api/usage").json()
    held = card["five_hour"]
    assert (held["used"], held["resets_at"], card["read_at"]) == (0, new_end.isoformat(), fresh.isoformat())
    assert overview["limits"]["claude-code"] == card
    window = overview["analysis"]["window_now"]
    assert (window["used"], window["resets_at"], window["read_at"]) == (held["used"], held["resets_at"], card["read_at"])


def _rec(i: int, at: datetime, **kw: Any) -> dict[str, Any]:
    return {"turn": i, "at": at.isoformat(), "id": f"m{i}", "tool": "claude-code", "model": "claude-opus-5-5",
            "new": 0, "cache_write": 0, "cache": 0, "output": 0, "thinking": 0, "ttl": "1h", "helper": "", **kw}


def test_a_resume_after_an_hour_and_the_replies_by_context(tmp_path: Path) -> None:
    t0 = datetime(2026, 11, 9, 10, 0)
    f = tmp_path / "usage.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in [
        _rec(1, t0, new=300_000, cache_write=300_000),
        _rec(2, t0 + timedelta(minutes=30), cache=300_000, new=10_000, cache_write=10_000),
        _rec(3, t0 + timedelta(hours=2), new=310_000, cache_write=310_000),       # back after 90 minutes
        _rec(4, t0 + timedelta(hours=2, minutes=1), cache=310_000, new=600_000, cache_write=600_000),
    ]) + "\n")
    usagelib.use_prices(tmp_path)
    buckets = usagelib.chat_usage(f)["buckets"].values()
    assert sum(b["resumes"]["events"] for b in buckets) == 1
    assert sum(b["resumes"]["context"] for b in buckets) == 310_000
    assert sum(b["resumes"]["cost"] for b in buckets) == 310_000 * 8            # the 1-hour write price, $8
    bands: dict[int, int] = {}
    for b in buckets:
        for k, v in b["ctx"].items():
            bands[k] = bands.get(k, 0) + v[0]
    assert bands == {2: 3, 3: 1}                                                 # 300k, 310k, 310k; then 910k


def test_the_mix_adds_up_and_other_tools_stay_out_of_claude_codes_window() -> None:
    rate = usageanalysis._rate({"claude-opus-5-5": 0.5}, 0.7)
    assert rate("claude-opus-5-5", "claude-code") == 0.5 and rate("claude-fable-5-1", "claude-code") == 0.7
    assert rate("gpt-6.1-sol", "codex") is None and rate("claude-opus-5-5", "opencode") is None
    tools = [{"tool": "claude-code", "models": [
        {"model": "claude-opus-5-5", "cost_usd": 100.0, "turns": 10,
         "cost": {"new": 10.0, "rebuilt": 20.0, "warm": 30.0, "output": 10.0, "helpers": 30.0}}]},
        {"tool": "codex", "models": [{"model": "gpt-6.1-sol", "cost_usd": 50.0, "turns": 5,
                                      "cost": {"new": 50.0, "rebuilt": 0, "warm": 0, "output": 0, "helpers": 0}}]}]
    resumes = {"events": 2, "cost": 10_000_000, "context": 0, "by_model": {"claude-opus-5-5": 10_000_000}}
    bands = {3: [5, 50_000_000, {"claude-opus-5-5": 50_000_000}], 0: [10, 0, {}]}
    got = usageanalysis.mix(tools, {"helpers": {"n": 3}}, resumes, bands, rate)
    parts = {p["key"]: p["pct"] for p in got["parts"]}
    assert got["total_pct"] == 50.0 and got["windows"] == 0.5             # Codex's $50 is not in it
    assert parts["helpers"] == 15.0 and parts["resumes"] == 5.0 and parts["rebuilds"] == 5.0
    assert round(sum(parts.values()), 1) == got["total_pct"]
    priced = usageanalysis.prices(tools, resumes, 5.0, bands, got, rate)
    each = {(p["key"], p.get("model")): p["each_pct"] for p in priced}
    # A helper 15/3, a reply over 500k 25/5, a message 35/10, a resume 5/2: the dearest first; no Codex.
    assert each == {("helper", None): 5.0, ("reply_over_500k", None): 5.0, ("message", "claude-opus-5-5"): 3.5,
                    ("resume", None): 2.5, ("reply_under_100k", None): 0.0}
    assert [p["each_pct"] for p in priced] == sorted(each.values(), reverse=True)


def test_only_claude_codes_replies_count_in_the_bands_and_the_resumes(tmp_path: Path) -> None:
    t0 = datetime(2026, 11, 9, 10, 0)
    f = tmp_path / "usage.jsonl"
    rows = []
    for tool, model in (("codex", "gpt-6.1-sol"), ("opencode", "claude-opus-5-5")):
        rows += [_rec(1, t0, tool=tool, model=model, id=f"{tool}1", new=300_000, cache_write=300_000),
                 _rec(2, t0 + timedelta(hours=2), tool=tool, model=model, id=f"{tool}2",
                      new=310_000, cache_write=310_000)]
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    usagelib.use_prices(tmp_path)
    buckets = list(usagelib.chat_usage(f)["buckets"].values())
    assert buckets and all(b["ctx"] == {} and b["resumes"]["events"] == 0 for b in buckets)


def test_an_opencode_chat_on_a_claude_model_stays_out_of_the_window() -> None:
    rate = usageanalysis._rate({"claude-opus-5-5": 0.5}, 0.7)
    tools = [{"tool": "opencode", "models": [
        {"model": "claude-opus-5-5", "cost_usd": 40.0, "turns": 4,
         "cost": {"new": 40.0, "rebuilt": 0, "warm": 0, "output": 0, "helpers": 0}}]}]
    resumes = {"events": 0, "cost": 0, "context": 0, "by_model": {}}
    got = usageanalysis.mix(tools, {}, resumes, {}, rate)
    assert got["total_pct"] == 0.0
    assert usageanalysis.prices(tools, resumes, None, {}, got, rate) == []


def test_slot_edges_count_each_slot_once() -> None:
    m = "claude-opus-5-5"
    slots = {("2026-11-09T10:00", m): 1, ("2026-11-09T10:10", m): 10, ("2026-11-09T10:20", m): 100}
    at = datetime(2026, 11, 9, 10, 7)
    # From inside the first slot to the start of the third: the first two whole.
    assert usageanalysis._between(slots, at, datetime(2026, 11, 9, 10, 20)) == {m: 11}
    # Two stretches that meet count the slot between them once.
    left = usageanalysis._between(slots, at, datetime(2026, 11, 9, 10, 14))
    right = usageanalysis._between(slots, datetime(2026, 11, 9, 10, 14), datetime(2026, 11, 9, 10, 30))
    assert left == {m: 1} and right == {m: 110}


def test_the_history_of_windows() -> None:
    ref = datetime(2026, 11, 10, 12, 0)
    w1 = datetime(2026, 11, 9, 10, 0)
    end1 = w1 + timedelta(hours=5)
    w2 = datetime(2026, 11, 10, 9, 0)
    end2 = w2 + timedelta(hours=5)
    series = [_reading(w1 + timedelta(minutes=10), 20, end1), _reading(w1 + timedelta(hours=2), 99.5, end1),
              _reading(w2 + timedelta(minutes=30), 10, end2), _reading(w2 + timedelta(hours=2), 30, end2)]
    slots = {**_slots(w1, 60, "claude-fable-5-1", 3.0), **_slots(w1, 60, "claude-opus-5-5", 1.0),
             **_slots(w2, 180, "claude-opus-5-5", 1.0),
             **_slots(datetime(2026, 11, 8, 10, 0), 60, "claude-opus-5-5", 9.0)}   # before both windows
    got = usageanalysis.history(series, slots, ref)
    assert [w["resets_at"] for w in got] == [end1.isoformat(), end2.isoformat()]
    first, now = got
    assert first["start"] == "2026-11-09T10:00:00" and first["peak"] == 99.5 and first["capped"] is True
    assert first["usd"] == 24.0 and first["model"] == "claude-fable-5-1" and first["model_share"] == 0.75
    # The open window: what was spent up to now, the slot under way included.
    assert now["capped"] is False and now["usd"] == 18.0 and now["model"] == "claude-opus-5-5"


def test_a_chat_is_priced_model_by_model() -> None:
    rate = usageanalysis._rate({"claude-opus-5-5": 0.5, "claude-fable-5-1": 2.0}, None)
    chats = [{"agent_id": "cc-a", "title": "A", "model": "claude-fable-5-1", "cost_usd": 75.0,
              "cost": {"helpers": 10.0, "rebuilt": 5.0}, "turns": 3},
             {"agent_id": "cx-b", "title": "B", "model": "gpt-6.1-sol", "cost_usd": 90.0, "cost": {}, "turns": 2}]
    costs = {"cc-a": {("claude-code", "claude-opus-5-5"): 10_000_000, ("claude-code", "claude-fable-5-1"): 10_000_000,
                      ("opencode", "claude-opus-5-5"): 5_000_000, ("codex", "gpt-6.1-sol"): 50_000_000},
             "cx-b": {("codex", "gpt-6.1-sol"): 90_000_000}}
    got = usageanalysis.chats_by_window(chats, costs, rate)
    # $10 of Opus at 0.5 and $10 of Fable at 2.0; OpenCode's and Codex's dollars are not in it.
    assert [(c["agent_id"], c["pct"]) for c in got] == [("cc-a", 25.0)]


def test_with_no_measured_rate_a_resume_is_unknown_not_zero() -> None:
    rate = usageanalysis._rate({}, None)
    assert usageanalysis._pct({"claude-opus-5-5": 4_000_000}, rate) is None
    assert usageanalysis._pct({"claude-opus-5-5": 4_000_000}, usageanalysis._rate({}, 0.5)) == 2.0
    assert usageanalysis._pct({}, rate) == 0.0


def test_units_from_a_real_parse_of_a_usage_file(tmp_path: Path) -> None:
    """The slots units() reads come from chat_usage: Claude Code's dollars only,
    each message in the ten-minute slot of its own time."""
    t0 = datetime(2026, 11, 9, 10, 0)
    f = tmp_path / "usage.jsonl"
    recs = []
    for i in range(12):        # one message every ten minutes for two hours, $4 each (1M new at $4/M)
        recs.append(_rec(i + 1, t0 + timedelta(minutes=10 * i, seconds=30), id=f"c{i}", new=1_000_000, ttl=""))
    recs.append(_rec(20, t0 + timedelta(minutes=30), id="x1", tool="codex", model="gpt-6.1-sol", new=5_000_000))
    f.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    usagelib.use_prices(tmp_path)
    slots = usagelib.chat_usage(f)["slots"]
    assert {m for _s, m in slots} == {"claude-opus-5-5"} and sum(slots.values()) == 48_000_000
    end = t0 + timedelta(hours=5)
    series = [_reading(t0, 10, end), _reading(t0 + timedelta(hours=2), 34, end)]
    u = usageanalysis.units(series, slots, datetime(2026, 11, 10, 12, 0))
    # 24 points over $48: half a point per dollar.
    assert [(m["model"], m["pct_per_usd"]) for m in u["models"]] == [("claude-opus-5-5", 0.5)] and u["fallback"] == 0.5


def test_the_pace_falls_while_the_operator_is_idle() -> None:
    """Readings that did not change count: an hour after the last rise the
    pace is 0 and the window lasts, not the last busy hour's 'runs out'."""
    busy = datetime(2026, 11, 10, 11, 0)
    resets = datetime(2026, 11, 10, 15, 0)
    series = [_reading(busy - timedelta(minutes=60), 40, resets), _reading(busy - timedelta(minutes=30), 55, resets),
              _reading(busy, 70, resets), _reading(busy + timedelta(minutes=40), 70, resets)]
    w = usageanalysis.window_now(series, {}, busy + timedelta(minutes=30), reading=_held(series[2]))
    assert w is not None and w["pace_per_hour"] == 15.0 and w["runs_out_at"] == "2026-11-10T13:30:00"
    w = usageanalysis.window_now(series, {}, busy + timedelta(minutes=90), reading=_held(series[-1]))
    assert w is not None and w["pace_per_hour"] == 0.0 and w["lasts"] and w["runs_out_at"] is None
    assert w["read_at"] == "2026-11-10T11:40:00"
    # No reading at all for 90 minutes: the same.
    w = usageanalysis.window_now(series[:3], {}, busy + timedelta(minutes=90), reading=_held(series[2]))
    assert w is not None and w["pace_per_hour"] == 0.0 and w["lasts"]


def test_compute_units_skips_usage_files_when_no_30d_windows(data_root: Path, monkeypatch) -> None:
    from backend.db import ViewStore
    from tests.conftest import make_chat

    make_chat(data_root, "ALPHA", "cc-nowin001", [("2026-11-01T09:00:00", "hi", "ok")])
    ch = data_root / "projects" / "ALPHA" / "chats" / "cc-nowin001"
    (ch / usagelib.USAGE_FILE).write_text(json.dumps(_rec(1, datetime(2026, 11, 1, 9, 0), new=1_000_000)) + "\n",
                                          encoding="utf-8")
    store = ViewStore(data_root)

    def fail(*_args, **_kwargs):
        raise AssertionError("usage.jsonl must not be read when there are no 30-day windows")

    monkeypatch.setattr(usagelib, "chat_slots", fail)
    monkeypatch.setattr(usagelib, "chat_usage", fail)
    got = usageanalysis.compute_units(store)
    assert got == {"models": [], "windows": 0, "mixed": 0, "days": usageanalysis.UNIT_DAYS, "fallback": None}

    # Also skip usage.jsonl when limits.jsonl only has old (>30d) or <MIN_RISE windows.
    ref = datetime.now().replace(microsecond=0)
    old_start = ref - timedelta(days=usageanalysis.UNIT_DAYS + 5)
    small_start = ref - timedelta(hours=2)
    limits_path = data_root / ".usage" / usagelib.LIMITS_FILE
    limits_path.parent.mkdir(parents=True, exist_ok=True)
    limits_path.write_text(
        "\n".join(json.dumps({**_reading(at, used, end), "tool": "claude-code"}) for at, used, end in (
            (old_start, 10, old_start + timedelta(hours=5)),
            (old_start + timedelta(hours=1), 40, old_start + timedelta(hours=5)),
            (small_start, 10, small_start + timedelta(hours=5)),
            (small_start + timedelta(minutes=20), 11, small_start + timedelta(hours=5)),  # rise 1 < MIN_RISE
        )) + "\n",
        encoding="utf-8",
    )
    assert usageanalysis.compute_units(store) == {"models": [], "windows": 0, "mixed": 0, "days": usageanalysis.UNIT_DAYS, "fallback": None}


def test_compute_units_skips_non_claude_tools_and_old_mtime_and_matches_full_parse(
    data_root: Path, monkeypatch,
) -> None:
    import os
    from backend.db import ViewStore
    from tests.conftest import make_chat

    monkeypatch.delenv("SP_NOW", raising=False)
    ref = datetime.now().replace(microsecond=0)
    w_start = (ref - timedelta(hours=4)).replace(minute=0, second=0)
    w_end = w_start + timedelta(hours=5)

    def write_chat(agent_id: str, tool: str, recs: list[dict[str, Any]], *, age_days: float | None = None) -> Path:
        make_chat(data_root, "ALPHA", agent_id, [(w_start.isoformat(), "hi", "ok")])
        ch = data_root / "projects" / "ALPHA" / "chats" / agent_id
        meta_path = ch / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["tool"] = tool
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        uf = ch / usagelib.USAGE_FILE
        uf.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
        # Stamp mtime against ref (time-machine moves the process clock, not kernel st_mtime).
        ts = (ref - timedelta(days=age_days or 0)).timestamp()
        os.utime(uf, (ts, ts))
        return uf

    # Recent claude-code chat ($4) + legacy empty-tool chat ($4) -> $8 total in window.
    cc_uf = write_chat("cc-live0001", "claude-code", [_rec(1, w_start + timedelta(minutes=5), id="cc1", new=1_000_000, ttl="")])
    legacy_uf = write_chat("cc-legacy01", "", [_rec(1, w_start + timedelta(minutes=15), id="lg1", new=1_000_000, ttl="")])
    codex_uf = write_chat("cx-skip0001", "codex", [_rec(1, w_start + timedelta(minutes=5), id="cx1", tool="codex", model="gpt-6.1-sol", new=2_000_000)])
    oc_uf = write_chat("oc-skip0001", "opencode", [_rec(1, w_start + timedelta(minutes=5), id="oc1", tool="opencode", model="claude-opus-5-5", new=2_000_000)])
    old_uf = write_chat("cc-old00001", "claude-code", [_rec(1, ref - timedelta(days=45), id="old1", new=1_000_000, ttl="")], age_days=40)

    usage_dir = data_root / ".usage"
    usage_dir.mkdir(exist_ok=True)
    (usage_dir / "api-prices.jsonl").write_text(
        json.dumps({"at": (w_start - timedelta(days=1)).isoformat(), "models": {"claude-opus-5-5": {"input": 4.0}}}) + "\n",
        encoding="utf-8",
    )
    (usage_dir / usagelib.LIMITS_FILE).write_text(
        "\n".join(json.dumps({**_reading(at, used, w_end), "tool": "claude-code"})
                  for at, used in ((w_start, 10), (w_start + timedelta(minutes=30), 26))) + "\n",
        encoding="utf-8",
    )
    store = ViewStore(data_root)
    usagelib._usage.clear()
    parsed_bytes: list[bytes] = []
    real_parse = usagelib._parse_usage

    def spy_parse(data: bytes, *args: Any, **kwargs: Any) -> dict[str, Any]:
        parsed_bytes.append(data)
        return real_parse(data, *args, **kwargs)

    monkeypatch.setattr(usagelib, "_parse_usage", spy_parse)
    got = usageanalysis.compute_units(store)

    # 16 pct points over $8 ($4 cc + $4 legacy) -> 2.0 pct/usd.
    assert got["fallback"] == 2.0
    assert [(m["model"], m["pct_per_usd"]) for m in got["models"]] == [("claude-opus-5-5", 2.0)]
    joined = b"".join(parsed_bytes)
    assert b'"cc1"' in joined and b'"lg1"' in joined
    assert b'"cx1"' not in joined and b'"oc1"' not in joined and b'"old1"' not in joined
    # Must match full un-filtered parse bit-for-bit.
    book = usagelib.use_prices(data_root)
    full_slots: dict[tuple[str, str], int] = {}
    for uf in (cc_uf, legacy_uf, codex_uf, oc_uf, old_uf):
        for k, v in real_parse(uf.read_bytes(), with_buckets=True, book=book)["slots"].items():
            full_slots[k] = full_slots.get(k, 0) + v
    assert got == usageanalysis.units(usageanalysis._series(data_root), full_slots, ref)

    # When SP_NOW is set (mocked clock in tests), min_mtime filtering is disabled so old-mtime files still parse.
    monkeypatch.setenv("SP_NOW", ref.isoformat())
    usagelib._usage.clear()
    parsed_bytes.clear()
    assert usageanalysis.compute_units(store) == got
    assert b'"old1"' in b"".join(parsed_bytes)


def test_chat_slots_reuses_checkpoint_readonly_and_preserves_full_cache(tmp_path: Path, monkeypatch) -> None:
    from backend import hookshared, usagecheckpoint

    t0 = datetime(2026, 11, 9, 10, 0)
    uf = tmp_path / usagelib.USAGE_FILE
    # Build a >= MIN_CHECKPOINT_SIZE usage.jsonl with valid append lineage.
    lines = []
    n = 0
    while sum(len(x) for x in lines) < usagecheckpoint.MIN_CHECKPOINT_SIZE + 8192:
        n += 1
        rec = _rec(n, t0 + timedelta(seconds=10 * n), id=f"m{n}", new=1_000, ttl="")
        lines.append(json.dumps(rec) + "\n")
    payload = "".join(lines).encode("utf-8")
    uf.write_bytes(payload)
    # Write a fresh file with NO checkpoint sidecar first (Case D: must stay read-only).
    book = usagelib.use_prices(tmp_path)
    usagelib._usage.clear()
    no_cp_slots = usagelib.chat_slots(uf, book=book)
    assert not usagecheckpoint.has_sidecar(uf, include_pending=True), "chat_slots must never create sidecars"
    expected_initial = usagelib._parse_usage(payload, with_buckets=True, book=book)["slots"]
    assert no_cp_slots == expected_initial

    # Now let _hook_chat_usage build a real checkpoint sidecar on disk.
    prev_lin = usagecheckpoint.before_append(uf, 0)
    usagecheckpoint.after_append(uf, prev_lin, hookshared.replace_file)
    usagelib._usage.clear()
    usagelib._hook_chat_usage(uf, book)
    idx_path = usagecheckpoint._index_path(uf)
    lin_path = usagecheckpoint._lineage_path(uf)
    assert idx_path.is_file() and lin_path.is_file()
    idx_bytes_before = idx_path.read_bytes()
    idx_mtime_before = idx_path.stat().st_mtime_ns

    # Case A: exact checkpoint hit on cold cache -> parses 0 bytes, matches full parse, leaves sidecar untouched.
    usagelib._usage.clear()
    parsed_sizes: list[int] = []
    real_parse = usagelib._parse_usage

    def spy_parse(data: bytes, *args: Any, **kwargs: Any) -> dict[str, Any]:
        parsed_sizes.append(len(data))
        return real_parse(data, *args, **kwargs)

    monkeypatch.setattr(usagelib, "_parse_usage", spy_parse)
    exact_slots = usagelib.chat_slots(uf, book=book)
    assert exact_slots == expected_initial
    assert parsed_sizes == [0], f"exact checkpoint hit should replay 0 bytes, saw {parsed_sizes}"
    assert idx_path.read_bytes() == idx_bytes_before and idx_path.stat().st_mtime_ns == idx_mtime_before

    # Case B: append 1 turn via lineage -> replays only the tiny tail, read-only (does not rewrite sidecar
    # even when tail >= REFRESH_BYTES).
    monkeypatch.setattr(usagecheckpoint, "REFRESH_BYTES", 1)
    extra_rec = _rec(n + 1, t0 + timedelta(seconds=10 * (n + 1)), id=f"m{n + 1}", new=1_000_000, ttl="")
    extra_line = (json.dumps(extra_rec) + "\n").encode("utf-8")
    prev_lin = usagecheckpoint.before_append(uf, len(extra_line))
    with uf.open("ab") as fh:
        fh.write(extra_line)
    usagecheckpoint.after_append(uf, prev_lin, hookshared.replace_file)
    usagelib._usage.clear()
    parsed_sizes.clear()
    tail_slots = usagelib.chat_slots(uf, book=book)
    expected_after = real_parse(uf.read_bytes(), with_buckets=True, book=book)["slots"]
    assert tail_slots == expected_after
    assert parsed_sizes == [len(extra_line)], f"expected tail-only parse of {len(extra_line)}B, saw {parsed_sizes}"
    assert idx_path.read_bytes() == idx_bytes_before and idx_path.stat().st_mtime_ns == idx_mtime_before

    # Case B2: late-correction duplicate turn id triggers Replay inside _parse_usage -> falls back cleanly read-only.
    dup_rec = _rec(1, t0 + timedelta(seconds=10), id="m1", new=500_000, ttl="")
    dup_line = (json.dumps(dup_rec) + "\n").encode("utf-8")
    prev_lin = usagecheckpoint.before_append(uf, len(dup_line))
    with uf.open("ab") as fh:
        fh.write(dup_line)
    usagecheckpoint.after_append(uf, prev_lin, hookshared.replace_file)
    usagelib._usage.clear()
    parsed_sizes.clear()
    replay_slots = usagelib.chat_slots(uf, book=book)
    expected_after = real_parse(uf.read_bytes(), with_buckets=True, book=book)["slots"]
    assert replay_slots == expected_after
    assert parsed_sizes == [len(extra_line) + len(dup_line), uf.stat().st_size]
    assert idx_path.read_bytes() == idx_bytes_before and idx_path.stat().st_mtime_ns == idx_mtime_before

    # Case C: corrupt checkpoint -> falls back cleanly to full parse without rewriting sidecar.
    corrupt_bytes = b"not-a-valid-zlib-checkpoint"
    idx_path.write_bytes(corrupt_bytes)
    usagelib._usage.clear()
    parsed_sizes.clear()
    fallback_slots = usagelib.chat_slots(uf, book=book)
    assert fallback_slots == expected_after
    assert parsed_sizes == [uf.stat().st_size]
    assert idx_path.read_bytes() == corrupt_bytes, "readonly fallback must not rewrite corrupt sidecar"

    # Case E1: warm full (with_buckets=True) cache hit -> no re-parse and full entry preserved
    # for chat_slots, chat_usage(with_buckets=False), and _hook_chat_usage.
    usagelib._usage.clear()
    full_entry = usagelib.chat_usage(uf, with_buckets=True, book=book)
    assert full_entry["buckets"], "sanity check: full entry has buckets"
    parsed_sizes.clear()
    assert usagelib.chat_slots(uf, book=book) == expected_after
    assert usagelib.chat_usage(uf, with_buckets=False, book=book) is full_entry
    assert usagelib._hook_chat_usage(uf, book) is full_entry
    assert parsed_sizes == [], "warm full cache should satisfy bucketless readers without parsing"
    assert usagelib._usage[str(uf)][1] is full_entry and usagelib._usage[str(uf)][1]["buckets"]

    # Case E2: race guard — concurrent full chat_usage arriving during chat_slots parse OR during
    # project_readonly right before fallback (both same sig and newer price sig) is never overwritten.
    real_project_readonly = usagecheckpoint.project_readonly
    for newer_stamp in (book["stamp"], book["stamp"] + "-newer"):
        usagelib._usage.clear()
        injected = False

        def parse_with_concurrent_full(data: bytes, *args: Any, _stamp: str = newer_stamp, **kwargs: Any) -> dict[str, Any]:
            nonlocal injected
            res = real_parse(data, *args, **kwargs)
            if not injected:
                injected = True
                sig = (*usagelib._stat_sig(uf), _stamp)
                usagelib._usage[str(uf)] = (sig, full_entry)
            return res

        monkeypatch.setattr(usagecheckpoint, "project_readonly", real_project_readonly)
        monkeypatch.setattr(usagelib, "_parse_usage", parse_with_concurrent_full)
        assert usagelib.chat_slots(uf, book=book) == expected_after
        assert usagelib._usage[str(uf)][1] is full_entry, "chat_slots must not overwrite a concurrent full cache entry"

        # Inject full_entry inside project_readonly right before fallback to chat_usage(with_buckets=False).
        usagelib._usage.clear()
        fallback_parses: list[int] = []

        def spy_fallback_parse(data: bytes, *args: Any, _out: list[int] = fallback_parses, **kwargs: Any) -> dict[str, Any]:
            _out.append(len(data))
            return real_parse(data, *args, **kwargs)

        def failing_readonly(*_args: Any, _stamp: str = newer_stamp, **_kwargs: Any) -> dict[str, Any]:
            sig = (*usagelib._stat_sig(uf), _stamp)
            usagelib._usage[str(uf)] = (sig, full_entry)
            raise usagecheckpoint.Replay

        monkeypatch.setattr(usagelib, "_parse_usage", spy_fallback_parse)
        monkeypatch.setattr(usagecheckpoint, "project_readonly", failing_readonly)
        assert usagelib.chat_slots(uf, book=book) == expected_after
        assert usagelib._usage[str(uf)][1] is full_entry, "fallback must not overwrite a concurrent full cache entry"
        if newer_stamp == book["stamp"]:
            assert fallback_parses == [], "fallback with matching full entry should not re-parse"
    monkeypatch.setattr(usagecheckpoint, "project_readonly", real_project_readonly)
