"""The marts and guards over the Ultra-log's index (backend/ultramarts.py), on invented segments only."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import random
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import duckdb
import pytest

from backend import ultraindex, ultramarts
from backend import ultraindex_schema as schema
from tests.test_ultraindex import BACKEND, CHILD_S, START, log, request, segments, started, watched, write, zone_forms

US = 1_000_000
HOUR = 3600
CORES = 8
TABS = "/api/terminal/tabs"
NAMES = [m.name for m in ultramarts.MARTS]
GUARDS = [m.name for m in ultramarts.GUARDS]


def number(n: int) -> str:
    return f"{n:016x}" + "0" * 16


@contextmanager
def index(folder: Path, rows: Sequence[dict], *, journal: Sequence[dict] = (), sealed: bool = True, **settings) -> Iterator[duckdb.DuckDBPyConnection]:
    """The rows as one segment, indexed, and a connection the marts can be asked on. Not sealed: the index does not have them yet."""
    root, path, data = folder / "ultralog", folder / "analytics/index.duckdb", folder / "data"
    data.mkdir(parents=True, exist_ok=True)
    ordered: list[dict] = sorted(rows, key=lambda r: r["ts"])
    write(root, 1, 11, ordered, sealed=sealed)
    ultraindex.update(root, path)
    for entry in journal:
        ultraindex.journal_add(data, entry)
    with ultraindex.fresh(root, path) as db:
        ultramarts.prepare(db, data, **{"cores": CORES, "until_us": round((START + 1000 * HOUR) * US), **settings})
        yield db


def ask(db: duckdb.DuckDBPyConnection, name: str) -> list[dict]:
    return ultramarts.ask(db, next(m for m in ultramarts.MARTS if m.name == name))


def lives(prices: Sequence[float], route: str = "/api/x", calls: int = 120) -> list[dict]:
    """A server life every two hours; after its first ten minutes the route costs that much."""
    rows = []
    for i, price in enumerate(prices):
        at = START + i * 2 * HOUR
        rows += [started(at), *(request(at + 700 + k, number(1 + i * 1000 + k), price, route) for k in range(calls))]
    return rows


def life_start(i: int) -> int:
    return round((START + i * 2 * HOUR) * US)


def resources(at: float, cpu: float, mb: float) -> dict:
    """``cpu``: percent of one core; the record holds percent of the machine."""
    return {"kind": "resources", "ts": at, "source": "monitor", "cpu_pct": 10.0, "process_cpu_pct": cpu / CORES, "rss_bytes": mb * 1048576}


# ---------------------------------------------------------------- 1. the guards

STEP = [60, 62, 58, 61, 60, 59, 1000, 700, 640]


@pytest.mark.parametrize("sealed", [True, False])
@pytest.mark.parametrize("until", [7, 9])
def test_a_step_in_the_price_of_one_route_is_told_at_the_life_it_began(tmp_path, sealed, until):
    """The first life after the change, while it still runs and nothing of it is stored; the next ones do not tell it again."""
    quiet = [{**r, "trace": number(500_000 + i), "route": "/api/quiet", "ms": 60.0 + i % 9} for i, r in enumerate(lives(STEP[:until])) if r["kind"] == "request"]
    with index(tmp_path, lives(STEP[:until]) + quiet, sealed=sealed) as db:
        jumps = ask(db, "price_jumps")
        assert [(j["owner_key"], j["started_at_us"], j["p50_ms"], j["base_ms"], j["state"]) for j in jumps] == [("GET /api/x", life_start(6), 1000.0, 60.0, "open")]
        assert {g: ask(db, g) for g in GUARDS if g != "price_jumps"} == {g: [] for g in GUARDS if g != "price_jumps"}


def test_a_jump_closes_when_the_price_is_back_and_doubles_under_an_open_one(tmp_path):
    with index(tmp_path, lives([60, 60, 60, 200, 100, 500, 70, 60, 150])) as db:
        assert [(j["started_at_us"], j["base_ms"], j["state"], j["ended_at_us"]) for j in ask(db, "price_jumps")] == [
            (life_start(3), 60.0, "jumped again", life_start(5)), (life_start(5), 60.0, "closed", life_start(6)), (life_start(8), 60.0, "open", None)]


def test_few_calls_or_a_small_rise_are_no_jump(tmp_path):
    # 45 ms over the base; the life of 1 ms makes the whole range wider than 50.
    with index(tmp_path, lives([1, 10, 10, 10, 55]) + [{**r, "route": "/api/rare", "trace": number(900_000 + i)} for i, r in enumerate(lives([60, 60, 900], calls=99)) if r["kind"] == "request"]) as db:
        assert ask(db, "price_jumps") == []


def growing(cpu, mb, ages) -> list[dict]:
    """Four hours of one life: a line of the monitor each minute, and works that stay open up to so many seconds."""
    rows = [started(START)]
    for minute in range(240):
        rows.append(resources(START + 60 * minute + 1, cpu(minute), mb(minute)))
    for n, age in enumerate(ages):
        began = START + 100 * 60 + n * 90
        rows += [{"kind": "open_works", "ts": began + s, "works_cut_count": 0, "works": [
            {"work": number(700 + n), "owner": "m:slow", "work_kind": "request", "age_ms": s * 1000, "waiting_kind": "lock", "waiting_on_work": number(699)}]} for s in range(5, age, 5)]
        rows.append(request(began + age, number(700 + n), age * 1000, "/api/slow"))
    return rows


def test_growing_processor_memory_and_open_work_fire_and_their_quiet_shape_does_not(tmp_path):
    ages = [30, 100, 300, 900]
    with index(tmp_path / "loud", growing(lambda m: 40 + m, lambda m: 1000 + 5 * m, ages)) as db:
        # The mean of the last five minutes is 40 + m - 2: 120 at minute 82.
        minute = round(START) // 60
        assert [(e["from_us"], e["to_us"], e["minutes"]) for e in ask(db, "cpu_guard")] == [((minute + 82) * 60 * US, (minute + 239) * 60 * US, 158)]
        [aged] = ask(db, "age_guard")
        assert (aged["owner_key"], aged["works"], aged["still_open"], aged["waited_for_another"], aged["oldest_s"]) == ("m:slow", 3, 0, 3, 895.0)
        assert aged["first_fired_us"] == round((START + 100 * 60 + 90 + 60) * US)
        assert [e["worst"] > 800 for e in ask(db, "age_guard_hindsight")] == [True]
        [census] = ask(db, "census_fires")
        assert (census["rule"], census["mb_per_h"], census["r2"]) == ("slope", 300.0, 1.0)
        assert [m["mb_per_h"] for m in ask(db, "memory_slopes")] == [300.0]
    with index(tmp_path / "ceiling", [started(START), *(resources(START + 60 * m, 50, 5000) for m in range(30))]) as db:
        # Over the ceiling in its first minute that counts: there is no slope yet, and the answer says so.
        assert [(c["rule"], c["fired_at_us"], c["mb_per_h"]) for c in ask(db, "census_fires")] == [("ceiling", round(START + 600) // 60 * 60 * US, None)]
    with index(tmp_path / "quiet", growing(lambda m: 60 + 40 * (m % 30 == 0), lambda m: 1000 + m % 40, [30, 40, 55])) as db:
        assert {g: ask(db, g) for g in (*GUARDS, "age_guard_hindsight", "census_fires")} == {g: [] for g in (*GUARDS, "age_guard_hindsight", "census_fires")}


def test_the_age_guard_tells_an_open_work_from_one_that_ended(tmp_path):
    def seen(s: float, *works: tuple[int, int]) -> dict:
        return {"kind": "open_works", "ts": START + s, "works": [{"work": number(n), "owner": f"m:f{n}", "age_ms": age} for n, age in works], "works_cut_count": 0}
    both = [started(START), seen(5, (1, 58_000), (2, 70_000), (3, 90_000)), seen(10, (1, 63_000), (3, 95_000))]
    # The third is in the last record, and its own record says that it ended after it.
    ended = {"kind": "work", "ts": START + 12, "work": number(3), "owner": "m:f3", "ms": 97_000}
    with index(tmp_path / "running", [*both, ended]) as db:
        assert {r["owner_key"]: r["still_open"] for r in ask(db, "age_guard")} == {"m:f1": 1, "m:f2": 0, "m:f3": 0}
    # Asked about the moment before the third ended, nobody knows yet that it did.
    with index(tmp_path / "asked about the past", [*both, ended], until_us=round((START + 11) * US)) as db:
        assert {r["owner_key"]: r["still_open"] for r in ask(db, "age_guard")} == {"m:f1": 1, "m:f2": 0, "m:f3": 1}
    with index(tmp_path / "stopped", [*both, started(START + 60)]) as db:
        assert {r["owner_key"]: r["still_open"] for r in ask(db, "age_guard")} == {"m:f1": 0, "m:f2": 0, "m:f3": 0}


def test_a_route_without_a_base_and_a_slow_start_have_budgets(tmp_path):
    def start(at: float, ms: float, job_s: float, first: int) -> list[dict]:
        return [started(at), *(request(at + 130 + k, number(first + k), ms, TABS) for k in range(12)), log(at + job_s, "git logs warm in the background", "sp.server")]
    slow = [{**r, "route": "/api/heavy", "trace": number(800_000 + i)} for i, r in enumerate(lives([3000, 3000], calls=12)) if r["kind"] == "request"]
    late = [{**r, "route": "/api/x", "trace": number(810_000 + i)} for i, r in enumerate(lives([60, 60, 3000])) if r["kind"] == "request"]
    rows = start(START, 200, 100, 1) + start(START + 2 * HOUR, 8000, 100, 101) + start(START + 4 * HOUR, 200, 400, 201)
    with index(tmp_path, rows + slow + late) as db:
        assert [(r["owner_key"], r["lives"], r["calls"], r["worst_p50_ms"]) for r in ask(db, "route_budget")] == [("GET /api/heavy", 2, 24, 3000.0)]
        assert [(r["started_at_us"], r["is_over_latency"], r["is_over_jobs"]) for r in ask(db, "start_budget")] == [(life_start(1), True, False), (life_start(2), False, True)]


# ---------------------------------------------------------------- 2. who made the others wait


def waiting(at: float, name: str, holder: str | None, started_ms: float, wait_ms: float, ms: float = 200, **more) -> dict:
    """A work of 200 ms that ended at ``at`` and waited for ``holder`` from its ``started_ms`` on."""
    ids = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5}
    edge = {"wait_kind": "lock", "resource": "view", "wait_ms": wait_ms, "started_ms": started_ms, **({"holder_work": number(ids[holder]), "holder_owner": f"m:{holder}"} if holder else {})}
    return {"kind": "work", "schema": 1, "ts": at, "work": number(ids[name]), "work_kind": "pool", "owner": f"m:{name}", "ms": ms, "waits": [edge], **more}


def test_the_root_of_a_chain_of_waits_is_named_by_the_overlap(tmp_path):
    """A waits for B over 0-60 ms. B waits for C over 5-100 ms, longer than A waits, and had waited for D before A came."""
    a, b = waiting(START + 0.2, "A", "B", 0, 60), waiting(START + 0.2, "B", "C", 5, 95)
    b_before = {"wait_kind": "lock", "resource": "view", "wait_ms": 50, "started_ms": 0, "holder_work": number(4), "holder_owner": "m:D"}
    b = {**b, "ts": START + 0.2, "ms": 300, "waits": [{**b["waits"][0], "started_ms": 105}, b_before]}
    with index(tmp_path, [a, b]) as db:
        rows = {r["owner_key"]: r for r in ask(db, "root_blockers")}
        assert {k: (r["victims"], r["incoming_ms"], r["passed_on_ms"], r["own_ms"], r["verdict"]) for k, r in rows.items()} == {
            "m:C": (2, 150.0, 0.0, 150.0, "root"), "m:D": (1, 50.0, 0.0, 50.0, "root"), "m:B": (1, 60.0, 55.0, 5.0, "victim")}
        # Of the 500 ms of both works.
        assert [(r["owner_key"], r["ceiling_pct"]) for r in ask(db, "blockers_ranked")] == [("m:C", 30.0), ("m:D", 10.0), ("m:B", 1.0)]


def test_a_holder_nobody_knows_is_not_taken_for_the_one_who_waited(tmp_path):
    with index(tmp_path, [waiting(START + 0.2, "A", "B", 0, 100), waiting(START + 0.2, "B", None, 0, 100)]) as db:
        assert [(r["owner_key"], r["verdict"]) for r in ask(db, "root_blockers")] == [("unknown holder: view", "root"), ("m:B", "victim")]


# ---------------------------------------------------------------- 3. laws of growth

TOLERANCE = 0.05


def test_planted_laws_of_growth_are_found_again(tmp_path):
    rows: list[dict] = [started(START)]
    chance = random.Random(1)
    for i in range(1200):
        chats = 100 * 2 ** (i % 5)
        rows.append({"kind": "snapshot", "ts": START + 10 * i, "version": "v", "span_s": 60, "chats_count": chats})
        for b in (0, 1, 2):
            noise = math.exp(chance.gauss(0, 0.3))
            rows.append({"kind": "work", "schema": 1, "ts": START + 10 * i + 1 + b, "work": number(1 + 3 * i + b), "work_kind": "pool", "owner": f"m:n{b}", "ms": 9000,
                         "cpu_ms": 5 * (chats / 100) ** b * noise})
    with index(tmp_path, rows) as db:
        found = {r["owner_key"]: r for r in ask(db, "scaling")}
        for b in (0, 1, 2):
            law = found[f"m:n{b}"]
            assert abs(law["b"] - b) <= TOLERANCE and law["b_low"] < law["b"] < law["b_high"] < law["b"] + TOLERANCE, law
            assert law["verdict"] == ("grows" if b else "no growth proven"), law
        # 5 ms at 100 chats and the square of their number: 1000 ms at about 1414.
        assert found["m:n2"]["n_at_limit"] == pytest.approx(1414, rel=0.1) and found["m:n0"]["n_at_limit"] is None


def test_a_law_is_not_believed_when_the_volume_hardly_changed(tmp_path):
    rows = [r for i, n in enumerate(range(100, 190, 9)) for r in (
        {"kind": "snapshot", "ts": START + 10 * i, "chats_count": n}, {"kind": "work", "ts": START + 10 * i + 1, "work": number(i + 1), "owner": "m:f", "ms": 50, "cpu_ms": n * n / 1000})]
    with index(tmp_path, rows) as db:
        assert [(r["verdict"], r["n_at_limit"]) for r in ask(db, "scaling")] == [("volume span too small", None)]


# ---------------------------------------------------------------- 4. the journal


def accepted(life: int, route: str = "GET /api/x") -> dict:
    return {"candidate": route, "mart": "price_jumps", "hypothesis": "the answer holds more now", "evidence_sql": "-", "metric": "p50, ms",
            "value_before": 60, "value_forecast": 200, "applied_start_us": life_start(life), "accepted_as_normal": True}


def test_a_price_accepted_as_normal_closes_the_jump_and_is_the_new_base(tmp_path):
    prices = [60, 60, 60, 200, 210, 205, 390, 450]
    with index(tmp_path / "open", lives(prices), journal=[accepted(3, "GET /api/other"), {**accepted(3), "accepted_as_normal": False}]) as db:
        assert [(j["started_at_us"], j["base_ms"], j["state"]) for j in ask(db, "price_jumps")] == [(life_start(3), 60.0, "jumped again"), (life_start(7), 60.0, "open")]
    with index(tmp_path / "accepted", lives(prices), journal=[accepted(3)]) as db:
        # 390 is under twice the new 205, and 450 is over it.
        jumps = ask(db, "price_jumps")
        assert [(j["started_at_us"], j["state"]) for j in jumps] == [(life_start(7), "open")]
        assert jumps[0]["base_ms"] == 207.5     # of 200, 210, 205 and 390
    with index(tmp_path / "later", lives(prices[:6]), journal=[accepted(5)]) as db:
        assert [(j["started_at_us"], j["state"], j["ended_at_us"]) for j in ask(db, "price_jumps")] == [(life_start(3), "closed", life_start(5))]


def test_an_acceptance_waits_for_the_first_life_with_enough_calls(tmp_path):
    """The life after the change was short, or the entry names a moment no life began at: the next full life is the normal one."""
    rows = lives([60, 60, 60, 200, 200, 205, 450])
    of_the_fourth = [r for r in rows if r["kind"] == "request" and life_start(3) <= r["ts"] * US < life_start(4)]
    short = [r for r in rows if r not in of_the_fourth[20:]]
    with index(tmp_path / "short", short, journal=[accepted(3)]) as db:
        jumps = ask(db, "price_jumps")
        assert [(j["started_at_us"], j["base_ms"], j["state"]) for j in jumps] == [(life_start(6), 202.5, "open")]
    with index(tmp_path / "between", rows, journal=[{**accepted(2), "applied_start_us": life_start(2) + 5 * US}]) as db:
        assert [(j["started_at_us"], j["base_ms"], j["state"]) for j in ask(db, "price_jumps")] == [(life_start(6), 200.0, "open")]
    # A moment after the last life accepts nothing.
    with index(tmp_path / "late", lives([60, 60, 60, 200]), journal=[{**accepted(3), "applied_start_us": life_start(3) + 1}]) as db:
        assert [(j["started_at_us"], j["state"]) for j in ask(db, "price_jumps")] == [(life_start(3), "open")]


# ---------------------------------------------------------------- 5. a long work is one work

_PARTS = ("ms", "cpu_ms", "runq_ms", "lock_wait_ms", "write_logical_bytes", "write_physical_bytes", "read_logical_bytes", "minor_faults_count", "pool_queue_ms")


def sliced(row: dict, n: int) -> list[dict]:
    """The same work as ``n`` records: the numbers of each are the difference from the one before."""
    out = []
    for i in range(n):
        part = {**row, "slice": i, "partial": i < n - 1, "ts": row["ts"] - (n - 1 - i) * row["ms"] / n / 1000}
        part.update({k: row[k] / n if k.endswith("ms") else row[k] // n for k in _PARTS if k in row})
        if "waits" in row:
            part["waits"] = [{**w, "wait_ms": w["wait_ms"] / n, "started_ms": 0} for w in row["waits"]]
        out.append(part)
    return out


def everything(split) -> list[dict]:
    """Records for which every mart that counts or sums works has an answer; ``split`` makes records of each work."""
    rows: list[dict] = []
    for i in range(12):
        at = START + i * 2 * HOUR
        ms = 6144 if i in (6, 7) else 64
        rows += [started(at), {"kind": "snapshot", "ts": at + 1, "span_s": 60, "chats_count": 100 * (i + 1), "rss_bytes": 10**9}]
        rows += [resources(at + 60 * m, 50, 1000) for m in range(120)]
        for k in range(112):
            for place, route in enumerate(("/api/x", TABS)):
                rows += split(request(at + 720 + 16 * k + 7 * place, number(1 + i * 1000 + 2 * k + place), ms, route, cpu_ms=ms // 2, runq_ms=8, lock_wait_ms=8, known_agents=100 * (i + 1),
                                      write_logical_bytes=4 * 10**6, write_physical_bytes=2 * 10**6, read_logical_bytes=8 * 10**6, read_physical_bytes=0, minor_faults_count=4096, waits=[]))
        rows += split(request(at + 5000, number(900_000 + i), 128_000, "/api/heavy", waits=[]))
        for k in range(12):
            rows += split(request(at + 300 + k, number(910_000 + 100 * i + k), 6144, TABS, waits=[]))
            rows += split(request(at + 5100 + 8 * k, number(920_000 + 100 * i + k), 2048, "/api/heavy", waits=[]))
        rows += [{"kind": "subprocess", "ts": at + 720 + k / 100, "trace": number(2 + i * 1000), "executable": "git", "phase": "exit", "ms": 10.0, "exit_code": 0} for k in range(4)]
        for n in (1, 2):    # work 1 waits for 2, and 2 for 3
            rows += split({"kind": "work", "ts": at + 6000, "work": number(930_000 + 10 * i + n), "work_kind": "pool", "owner": f"m:w{n}", "ms": 512, "cpu_ms": 128, "read_logical_bytes": 8 * 10**8, "read_physical_bytes": 0, "waits": [
                {"wait_kind": "lock", "resource": "view", "holder_work": number(930_000 + 10 * i + n + 1), "holder_owner": f"m:w{n + 1}", "wait_ms": 512, "started_ms": 0}]})
    at = START + 11 * 2 * HOUR + 5990          # the first of the two works of the last life, before it ended
    rows += split(request(at, number(940_000), 64, TABS, waits=[]))
    rows += [{"kind": "open_works", "ts": at, "works": [{"work": number(930_111), "owner": "m:w1", "age_ms": 70_000}], "works_cut_count": 0},
             {"kind": "reread", "ts": at, "span_s": 10, "rows": [{"work_owner": "m:w1", "file": "chat.md", "opens_count": 4, "unchanged_opens_count": 3, "files_count": 1, "unchanged_bytes": 10**9}]},
             {"kind": "cpu", "ts": at, "span_s": 10, "samples_count": 5, "frames": {"1": "a:b", "2": "c:d"}, "stacks": [{"work": number(930_111), "owner": "m:w1", "frames": ["1", "2"], "weight_ms": 5000}]},
             {"kind": "client", "schema": 1, "ts": at, "t": int(at // 60 * 60), "where": "window",
              "routes": {"/term": {"active_ms": 15_000, "frames": 900, "frames_over_50": 4, "frames_over_200": 2, "frame_max_ms": 320,
                                   "longtasks": 3, "longtask_ms": 640, "longtask_max_ms": 280}},
              "api": {TABS: {"n": 4, "ms": 256, "max": 80}}}]
    return rows


def everything_asked(db: duckdb.DuckDBPyConnection) -> dict[str, list[dict]]:
    return {**{m.name: ultramarts.ask(db, m) for m in ultramarts.MARTS}, **{p.words: ultramarts.ask(db, p) for p in ultramarts.ISSUE}}


def test_slices_change_no_answer_of_any_mart(tmp_path, monkeypatch):
    with index(tmp_path / "whole", everything(lambda row: [row])) as db:
        whole = everything_asked(db)
    assert all(whole[name] for name in ("age_guard", "rereads", "stacks", "client_stalls", ultramarts.ISSUE[-1].words)) and whole["rereads"][0]["owner_cached_gb"] == 9.6
    with index(tmp_path / "sliced", everything(lambda row: sliced(row, 4))) as db:
        for name, rows in everything_asked(db).items():
            assert len(rows) == len(whole[name]), name
            for got, expected in zip(rows, whole[name], strict=True):
                assert got == pytest.approx(expected), name
        # The same log with a row taken for a work: each of these would answer something else, so the comparison above sees it.
        monkeypatch.setattr(schema, "works_sql", lambda source="work_events": f"SELECT * FROM {source}")
        db.execute(ultramarts.VIEWS.replace(ultraindex_works(), "SELECT * FROM events"))
        wrong = {name for name, rows in everything_asked(db).items() if rows != whole[name]}
    assert wrong >= {"start_budget", "age_guard_hindsight", "decomposition", "decomposition_old_records", "scaling", "quiet_polling", "child_bursts"}, wrong


@pytest.mark.parametrize("pieces", [1, 4])
def test_the_works_inside_a_work_have_a_share_of_their_own(tmp_path, pieces):
    def work(n: int, owner: str, began: float, ms: float, **more) -> list[dict]:
        return sliced({"kind": "work", "ts": START + 10 + (began + ms) / 1000, "work": number(n), "owner": owner, "ms": ms, "cpu_ms": 100, **more}, pieces)
    # The first waits for two that overlap, from 100 to 700; a third goes on after it. The second is all children, one longer than itself.
    rows = [*work(1, "m:asks", 0, 1000, lock_wait_ms=100), *work(2, "m:a", 100, 400, parent_work=number(1), after_parent=False),
            *work(3, "m:b", 300, 400, parent_work=number(1), after_parent=False), *work(4, "m:late", 800, 5000, parent_work=number(1), after_parent=True),
            *work(5, "m:gathers", 20_000, 1000), *work(6, "m:c", 20_000, 1000, parent_work=number(5), after_parent=False),
            *work(7, "m:c", 19_900, 1200, parent_work=number(5), after_parent=False)]
    with index(tmp_path, rows) as db:
        shares = {row["owner_key"]: (row["cpu_pct"], row["lock_wait_pct"], row["inner_work_pct"], row["unnamed_pct"]) for row in ask(db, "decomposition")}
    assert shares["m:asks"] == (10, 10, 60, 20)
    assert shares["m:gathers"] == (10, None, 90, 0), "what the parts leave, and not more"
    assert shares["m:late"] == (2, None, 0, 98)


@pytest.mark.parametrize("told, shares", [(True, (40, 20, 40)), (False, (None, 60, 40))], ids=["the request has the queue too", "only the job has it"])
def test_the_queue_of_a_request_s_job_is_counted_once(tmp_path, told, shares):
    # 0..400 in the pool's queue, 400..600 working, 600..1000 a wait nobody counted.
    worker = {"worker": {"queued_ms": 0, "entered_ms": 400}} if told else {}
    rows = [{**request(START + 1, number(1), 1000, cpu_ms=0, **worker), "work": number(1)},
            {"kind": "work", "ts": START + .6, "work": number(2), "owner": "m:job", "work_kind": "pool", "ms": 600, "cpu_ms": 100, "pool_queue_ms": 400,
             "parent_work": number(1), "after_parent": False}]
    with index(tmp_path, rows) as db:
        found = {row["owner_key"]: row for row in ask(db, "decomposition")}
    asked, job = found["GET /api/x"], found["m:job"]
    assert (asked["pool_queue_pct"], asked["inner_work_pct"], asked["unnamed_pct"]) == shares
    assert (job["pool_queue_pct"], job["inner_work_pct"]) == (66.7, 0)


def test_a_question_about_the_past_sees_only_the_slices_written_by_then(tmp_path):
    waits = [{"wait_kind": "lock", "resource": "view", "wait_ms": 400, "started_ms": 0}]
    rows = [*sliced(request(START + 40, number(1), 4000, waits=waits), 4), *sliced({"kind": "work", "ts": START + 40, "work": number(2), "owner": "m:f", "ms": 4000, "cpu_ms": 400, "waits": []}, 4)]
    # The slices end at 37, 38, 39 and 40 s: two of them are there.
    with index(tmp_path, rows, until_us=round((START + 38.5) * US)) as db:
        assert [(r["works"], r["wall_s"], r["cpu_pct"]) for r in ask(db, "decomposition")] == [(1, 2.0, 10.0)]
        assert [(r["slow_requests"], r["lock_pct"]) for r in ask(db, "decomposition_old_records")] == [(1, 10.0)]


@pytest.mark.parametrize("clock", ["fine", "coarse"])
def test_a_request_with_no_job_in_a_pool_waited_for_no_thread(tmp_path, clock):
    """Nothing is known of a queue, so none is named: the time nobody counted stays with nobody."""
    own = {"cpu_ms": 200} if clock == "fine" else {}
    with index(tmp_path, [started(START), request(START + 5, number(1), 2000, **own)]) as db:
        [asked] = [row for row in ask(db, "decomposition" if clock == "fine" else "decomposition_old_records") if row.get("owner_key", "GET /api/x") == "GET /api/x"]
    if clock == "fine":
        assert (asked["pool_queue_pct"], asked["cpu_pct"], asked["unnamed_pct"]) == (None, 10.0, 90.0)
    else:
        assert (asked["pool_pct"], asked["cpu_pct"], asked["unnamed_pct"]) == (0.0, 0.0, 100.0)


@pytest.mark.parametrize("clock", ["fine", "coarse"])
def test_the_wait_for_a_pool_s_thread_is_the_request_s_too_from_its_job_s_record(tmp_path, clock):
    """Old requests said it themselves. ``coarse``: a request has no processor time of its own, as on Windows, and its job has."""
    own = {"cpu_ms": 200} if clock == "fine" else {}
    mart = "decomposition" if clock == "fine" else "decomposition_old_records"
    old = [started(START), request(START + 5, number(1), 2000, **own, worker={"queued_ms": 10, "entered_ms": 510, "thread_cpu_ms": 100})]
    # The job runs in a task of the request, so the request is its root and not its parent.
    new = [started(START), request(START + 5, number(1), 2000, **own), *sliced({
        "kind": "work", "ts": START + 5, "work": number(2), "parent_work": number(3), "root_work": number(1), "work_kind": "pool", "owner": "m:read", "ms": 1900, "cpu_ms": 100, "pool_queue_ms": 500}, 2)]
    answers = []
    for name, rows in (("old", old), ("new", new)):
        with index(tmp_path / name, rows) as db:
            answers.append([row for row in ask(db, mart) if row.get("owner_key", "GET /api/x") == "GET /api/x"])
    assert answers[0] == answers[1] and len(answers[0]) == 1
    assert (answers[0][0]["pool_pct" if clock == "coarse" else "pool_queue_pct"], answers[0][0]["cpu_pct"]) == (25.0, 5.0 if clock == "coarse" else 10.0)


def test_a_request_that_waits_for_a_thread_then_works_then_waits_for_nobody_knows_what(tmp_path):
    """1000 ms: 0..400 in the pool's queue, 400..600 its job at work, 600..1000 not counted. A job's ``ms`` begins when it
    is handed over, so its time in the queue is in it: whoever adds the works inside a work must not add that twice."""
    rows = [started(START), request(START + 5, number(1), 1000, cpu_ms=0),
            {"kind": "work", "ts": START + 4.6, "work": number(2), "parent_work": number(1), "root_work": number(1), "work_kind": "pool", "owner": "m:read",
             "after_parent": False, "ms": 600, "cpu_ms": 200, "pool_queue_ms": 400}]
    with index(tmp_path, rows) as db:
        [asked] = [row for row in ask(db, "decomposition") if row["owner_key"] == "GET /api/x"]
    # Without a column for the works inside it, their 20 % are in the part nobody named.
    expected = (40.0, 20.0, 40.0) if "inner_work_pct" in asked else (40.0, None, 60.0)
    assert (asked["pool_queue_pct"], asked.get("inner_work_pct"), asked["unnamed_pct"]) == expected


def test_the_children_of_a_request_s_stages_are_the_request_s_burst(tmp_path):
    """The same children, named by the request itself and by the stages of its job, one of them inside another. A stage of
    a job of the start counts for that job."""
    def child(at: float, work: int) -> dict:
        return {"kind": "subprocess", "ts": START + at, "work": number(work), "executable": "ps", "phase": "exit", "ms": 100.0, "exit_code": 0}

    def work(n: int, parent: int, root: int, kind: str) -> dict:
        return {"kind": "work", "ts": START + 5, "work": number(n), "parent_work": number(parent), "root_work": number(root), "work_kind": kind, "owner": f"m:w{n}", "ms": 300, "cpu_ms": 1}

    around = [started(START), request(START + 5, number(1), 1000, cpu_ms=0), work(2, 1, 1, "pool"), {**work(9, 0, 0, "start"), "parent_work": None, "root_work": None}]
    stages = [work(3, 2, 1, "stage"), work(4, 3, 1, "stage"), work(5, 2, 1, "stage"), work(10, 9, 9, "stage")]
    answers = []
    for name, by_request, by_start in (("old", (1, 1, 1), 9), ("new", (3, 4, 5), 10)):
        children = [child(4 + i / 10, of) for i, of in enumerate(by_request)] + [child(4.5 + i / 10, by_start) for i in range(3)]
        with index(tmp_path / name, [*around, *(stages if name == "new" else []), *children]) as db:
            answers.append(ask(db, "child_bursts"))
    assert answers[0] == answers[1] and [(row["owner_key"], row["children"]) for row in answers[0]] == [("GET /api/x", 3), ("m:w9", 3)]


def ultraindex_works() -> str:
    """The text of the works query inside the views."""
    found = re.search(r"VIEW all_works AS (.*?);\n", ultramarts.VIEWS, re.S)
    assert found is not None
    return found[1]


# ---------------------------------------------------------------- 6. no zone, no path


def test_neither_the_queries_nor_the_answers_hold_a_time_zone_or_a_path(tmp_path):
    texts = [(BACKEND / "backend/ultramarts.py").read_text(encoding="utf-8"), (BACKEND.parent / "scripts/perf/ultra_index.py").read_text(encoding="utf-8"),
             ultramarts.VIEWS, *(m.sql for m in ultramarts.MARTS), *(p.sql for p in ultramarts.ISSUE)]
    for text in texts:
        assert not re.search(r"/home/|/Users/|[A-Z]:\\\\Users", text)
        for hours in range(2, 15):
            assert not re.search(zone_forms(hours), text), hours
        assert not re.search(r"AT TIME ZONE|SET TimeZone|\btimezone\(|TIMESTAMPTZ|current_date|strftime", text, re.IGNORECASE)
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    segments(root)
    write(root, 5, 33, [watched(START + 15000, "/home/somebody/data/.catalogue/v000013.tmp/sessions.parquet"), request(START + 15001, number(5), 400, TABS)])
    ultraindex.update(root, path)
    said = {}
    for hours in (0, 5):
        with ultraindex.fresh(root, path) as db:
            ultramarts.prepare(db, tmp_path / "data", until_us=round((START + 9 * HOUR) * US), offset_s=hours * HOUR)
            answers = everything_asked(db)
        said[hours] = answers.pop("catalogue_by_day")
        text = json.dumps([answers, said[hours]])
        assert "/home" not in text and "somebody" not in text and "secret" not in text and "private" not in text
        assert not re.search(zone_forms(5), text)
        said[f"others at {hours}"] = answers
    # The offset is a parameter: START is 22:13 of one day in UTC, and the next day five hours ahead.
    assert [r["day"] for r in said[0]] == ["2023-11-14", "2023-11-15"] and [r["day"] for r in said[5]] == ["2023-11-15"]
    assert said["others at 0"] == said["others at 5"]


# ---------------------------------------------------------------- 7. an index that has little


@pytest.mark.parametrize("rows", ["none", "today's"])
def test_every_mart_answers_on_an_index_that_has_little(tmp_path, rows):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    root.mkdir()
    if rows != "none":
        segments(root)
    ultraindex.update(root, path)
    with ultraindex.fresh(root, path) as db:
        ultramarts.prepare(db, tmp_path / "data")
        answers = everything_asked(db)
        assert ultramarts.issue(db) == [] or rows != "none"
    if rows == "none":
        assert answers == {name: [] for name in answers}
    else:
        assert answers["decomposition_old_records"][0]["slow_requests"] == 2 and answers["catalogue_by_day"][0]["versions"] == 1
        # What the old records did not measure is an empty answer, not a row of zeros.
        assert {n: answers[n] for n in ("decomposition", "root_blockers", "scaling", "rereads", "write_amplification", "stacks", "age_guard", "client_stalls")} == {
            n: [] for n in ("decomposition", "root_blockers", "scaling", "rereads", "write_amplification", "stacks", "age_guard", "client_stalls")}


# ---------------------------------------------------------------- 8. many works in little memory

ASKED, CHILDREN, CHILD_MS, LATER_MINUTES, LOOPS, HEAVY = 14_000, 60, 3, 120, 60_000, 20
JOB, STAGE, LOOP, OTHER = 1_000_000, 2_000_000, 3_000_000, 4_000_000      # where the ids of each kind begin


def crowded(folder: Path) -> tuple[Path, Path]:
    """An index with a request a second, its job in a pool, and its equal children: one request in eight starts them from a stage of its job.
    Beside them the steps of a loop, a few calls of a heavy route and one rebuild; then two hours with nothing but children. A step has only its moment
    and a long name: no answer needs either, and a query that keeps all the works keeps the names too."""
    root, path = folder / "ultralog", folder / "analytics/index.duckdb"
    write(root, 1, 11, [started(START)])
    ultraindex.update(root, path)
    at = f"{round(START * US)}+(i%{ASKED}+1)*{US}+200000"       # a request that ends there is open at the full second before

    def works(rows: str, first: int, record_kind: str, work_kind: str, owner_key: str, ms: int | str, more: str = "") -> None:
        db.execute(f"""INSERT INTO work_events BY NAME SELECT {first}+i+1 AS work_id, 0 AS slice, false AS is_partial, '{record_kind}' AS record_kind, '{work_kind}' AS work_kind,
            '{owner_key}' AS owner_key, 11 AS server_pid, {at} AS ended_at_us, {ms} AS ms, 1 AS segment_id {more} FROM range({rows}) t(i)""")

    with ultraindex.open_index(path) as db:
        works(f"{ASKED}", 0, "request", "request", f"GET {TABS}", 400)
        works(f"{ASKED}", JOB, "work", "pool", "m:job", 300, ", 100 AS cpu_ms, i+1 AS parent_work_id, i+1 AS root_work_id")
        works(f"0, {ASKED}, 8", STAGE, "work", "stage", "m:stage", 200, f", {JOB}+i+1 AS parent_work_id, i+1 AS root_work_id")
        works(f"{LOOPS}", LOOP, "loop", "loop", "loop:" + "x" * 1500, "NULL")
        works(f"{ASKED - HEAVY}, {ASKED}", OTHER, "request", "request", "GET /api/heavy", 2000, ", 1 AS cpu_ms, 'work' AS cpu_scope")
        works("1", OTHER, "work", "rebuild", schema.REBUILD_KEY, 50)
        child = f"11 AS server_pid, false AS is_from_hook, 'git' AS executable, 'status' AS operation, 7 AS target_key, 1 AS spawn_ms, {CHILD_MS} AS ms, 0 AS exit_code, 1 AS segment_id"
        db.execute(f"""INSERT INTO child_records BY NAME SELECT CASE WHEN i%8=0 THEN {STAGE} ELSE 0 END+i+1 AS work_id, {at} AS ended_at_us, {child}
            FROM range({ASKED}) t(i), range({CHILDREN})""")
        db.execute(f"INSERT INTO child_records BY NAME SELECT {round(START * US)}+({ASKED}+60*(i+1))*{US} AS ended_at_us, {child} FROM range({LATER_MINUTES}) t(i)")
        first_client_min = round(START) // 60 + 60
        db.execute(f"""INSERT INTO client_minutes BY NAME
            SELECT ({first_client_min}+i)*60*{US}+5*{US} AS at_us, ({first_client_min}+i)*60*{US} AS minute_us, 11 AS server_pid,
              1 AS record_schema, 'window' AS surface, 1 AS segment_id FROM range(120) t(i)""")
        db.execute(f"""INSERT INTO client_routes BY NAME
            SELECT ({first_client_min}+i)*60*{US}+5*{US} AS at_us, ({first_client_min}+i)*60*{US} AS minute_us, 11 AS server_pid,
              '/term' AS route, 20000 AS active_ms, 1200 AS frames_count, 4 AS frames_over_50_count,
              CASE WHEN i%10=0 THEN 2 ELSE 0 END AS frames_over_200_count, CASE WHEN i%10=0 THEN 320 ELSE 90 END AS frame_max_ms,
              CASE WHEN i%10=0 THEN 3 ELSE 0 END AS longtasks_count, CASE WHEN i%10=0 THEN 600 ELSE 0 END AS longtask_ms,
              CASE WHEN i%10=0 THEN 250 ELSE 0 END AS longtask_max_ms, 1 AS segment_id FROM range(120) t(i)""")
    return root, path


def test_the_marts_and_the_issue_answer_in_little_memory(tmp_path):
    """DuckDB may write nothing beside the index, so the limit is what a question holds at once. A mart needs 36-52 MB here and the issue 92; a query that
    keeps all the works or all the children, to join them or to read them twice, needs 190 or more and ends with «out of memory». The limits lie in the
    middle, for a DuckDB or a system that allocates otherwise. The answers say that nothing was left out to get there."""
    root, path = crowded(tmp_path)

    def answered(memory_mb: int, question):
        with ultraindex.fresh(root, path) as db:
            ultramarts.prepare(db, tmp_path / "data", until_us=round((START + 100 * HOUR) * US), cores=CORES)
            db.execute(f"SET memory_limit='{memory_mb}MB'")
            db.execute("SET max_temp_directory_size='0MB'")
            return question(db)

    marts = {name: answered(110, lambda db, name=name: ask(db, name)) for name in (
        "age_guard_hindsight", "quiet_polling", "catalogue_by_day", "child_bursts", "decomposition_old_records", "client_stalls")}
    beyond_min = ASKED * (CHILDREN - 1) * CHILD_MS / 60_000
    # The first request ends in the minute START is in, and the minutes with nothing but children count too.
    minutes = (round(START) % 60 + ASKED) // 60 + 1 + LATER_MINUTES
    assert marts["child_bursts"] == [{"owner_key": f"GET {TABS}", "executable": "git", "operation": "status", "bursts": ASKED, "children": ASKED * CHILDREN,
                                      "largest": CHILDREN, "beyond_one_min": round(beyond_min, 1)}]
    [old] = marts["decomposition_old_records"]
    assert (old["slow_requests"], old["cpu_pct"], old["child_pct"], old["unnamed_pct"]) == (ASKED, 25.0, 45.0, 30.0)
    assert [(row["polls"], row["polls_quiet"]) for row in marts["quiet_polling"]] == [(ASKED, ASKED)] * 2 and marts["age_guard_hindsight"] == []
    assert sum(row["logged_h"] for row in marts["catalogue_by_day"]) == pytest.approx(minutes / 60, abs=0.1)
    assert marts["client_stalls"] == [{"route": "/term", "active_minutes": 120, "stall_minutes": 12, "fast_server_stall_minutes": 12,
                                       "frames_over_200": 24, "worst_frame_ms": 320.0, "worst_longtask_ms": 250.0,
                                       "fast_server_longtask_s": 7.2, "fast_server_stall_s": 7.2}]

    polls, rebuilds, page_stall = "h of wall time", "rebuilds in 24 h of log", "s of page stall"
    issue = {row["unit"]: row for row in answered(142, ultramarts.issue)}
    assert issue["min of child time"]["number"] == pytest.approx(beyond_min) and issue["h of extra wall time beside it"]["candidate"] == "GET /api/heavy"
    assert issue[polls]["number"] == pytest.approx(ASKED * 0.4 / HOUR) and issue[rebuilds]["number"] == pytest.approx(24 * 60 / minutes)
    assert {issue[unit]["days"] for unit in (polls, rebuilds, "min of child time", "s of waiting a start")} == {minutes / (24 * 60)}
    assert (issue[page_stall]["candidate"], issue[page_stall]["number"], issue[page_stall]["days"]) == (
        "page /term", pytest.approx(7.2), pytest.approx((minutes - 60) / (24 * 60)))


def test_client_stalls_tell_a_frozen_page_from_a_slow_or_failing_server(tmp_path):
    """Multiple tabs or flushes in one minute add up by route; minutes where any server request or client API call was slow
    or failed are not blamed on the page; days in the issue count from the first client minute, not from older server history."""
    m0 = int(START // 60 * 60)
    rows: list[dict] = [started(m0 - 24 * HOUR), request(m0 - 12 * HOUR + 5, number(1), 40, TABS)]
    # Minute m0: two client flushes on /term (one frame stall 320 ms, one longtask sum 600 ms / max 180 ms) while server is fast (40 ms).
    rows += [
        *(request(m0 + 2 + k, number(10 + k), 40, TABS) for k in range(25)),
        {"kind": "client", "schema": 1, "ts": m0 + 12, "t": m0, "where": "window",
         "routes": {"/term": {"active_ms": 10_000, "frames": 600, "frames_over_200": 1, "frame_max_ms": 320}},
         "api": {TABS: {"n": 10, "ms": 400, "max": 60}}},
        {"kind": "client", "schema": 1, "ts": m0 + 58, "t": m0, "where": "window",
         "routes": {"/term": {"active_ms": 20_000, "frames": 1200, "frame_max_ms": 90, "longtasks": 4, "longtask_ms": 600, "longtask_max_ms": 180}},
         "api": {TABS: {"n": 15, "ms": 600, "max": 70}}},
    ]
    # Minute m0 + 60: 40 fast polls (30 ms, so p95 is 30 ms < 500 ms!) PLUS one 2500 ms non-screen request GET /api/tasks
    # (from another tab or tool, so this tab's client.api only saw its own fast poll): srv.max_ms >= 2000 must still catch it!
    m1 = m0 + 60
    rows += [
        *(request(m1 + 1 + k, number(100 + k), 30, TABS) for k in range(40)),
        request(m1 + 35, number(199), 2500, "/api/tasks"),
        {"kind": "client", "schema": 1, "ts": m1 + 58, "t": m1, "where": "browser",
         "routes": {"/kanban": {"active_ms": 8000, "frames": 300, "frames_over_200": 2, "frame_max_ms": 410, "longtasks": 10, "longtask_ms": 2000, "longtask_max_ms": 500}},
         "api": {TABS: {"n": 2, "ms": 60, "max": 35}}},
    ]
    # Minute m0 + 120: server requests look fast, but client API saw a failed call (e.g. connection drop): must NOT count as fast server!
    m2 = m0 + 120
    rows += [
        *(request(m2 + 1 + k, number(200 + k), 25, TABS) for k in range(10)),
        {"kind": "client", "schema": 1, "ts": m2 + 58, "t": m2, "where": "browser",
         "routes": {"/notes": {"active_ms": 5000, "frames": 200, "longtasks": 2, "longtask_ms": 520, "longtask_max_ms": 300}},
         "api": {"/api/notes/feed": {"n": 1, "ms": 100, "max": 100, "failed": 1}}},
    ]
    # Minute m0 + 180: server requests look fast (e.g. response parsing / network stall in client API >= 2000 ms): api.max_ms >= 2000 catches it!
    m3 = m0 + 180
    rows += [
        *(request(m3 + 1 + k, number(300 + k), 30, TABS) for k in range(10)),
        {"kind": "client", "schema": 1, "ts": m3 + 58, "t": m3, "where": "browser",
         "routes": {"/agent": {"active_ms": 6000, "frames": 250, "longtasks": 3, "longtask_ms": 550, "longtask_max_ms": 240}},
         "api": {"/api/agents/profiles": {"n": 1, "ms": 2400, "max": 2400}}},
    ]
    # Minute m0 + 240: server p95 >= 500 ms (all calls 600 ms < 2000 ms): must NOT count as fast server!
    m4 = m0 + 240
    rows += [
        *(request(m4 + 1 + k, number(400 + k), 600, TABS) for k in range(10)),
        {"kind": "client", "schema": 1, "ts": m4 + 58, "t": m4, "where": "window",
         "routes": {"/term": {"active_ms": 9000, "frames": 500, "longtasks": 2, "longtask_ms": 450, "longtask_max_ms": 260}},
         "api": {TABS: {"n": 10, "ms": 6000, "max": 620}}},
    ]
    # Minutes m5 and m6 (m0 + 300, m0 + 360): a 90 s request began at m5 + 50 and ended at m5 + 140 (in m7 = m0 + 420);
    # m5 also has 30 fast 30 ms polls, while m6 has 0 finished requests: neither m5 nor m6 is a fast server minute!
    m5, m6 = m0 + 300, m0 + 360
    rows += [
        *(request(m5 + 1 + k, number(500 + k), 30, TABS) for k in range(30)),
        request(m5 + 140, number(599), 90_000, "/api/tasks"),
        {"kind": "client", "schema": 1, "ts": m5 + 58, "t": m5, "where": "browser",
         "routes": {"/standups": {"active_ms": 7000, "frames": 240, "longtasks": 3, "longtask_ms": 580, "longtask_max_ms": 270}},
         "api": {TABS: {"n": 4, "ms": 120, "max": 35}}},
        {"kind": "client", "schema": 1, "ts": m6 + 58, "t": m6, "where": "browser",
         "routes": {"/time": {"active_ms": 7000, "frames": 240, "longtasks": 3, "longtask_ms": 560, "longtask_max_ms": 250}}},
    ]
    # Minute m8 (m0 + 480): silent/restarting server with 0 server requests at all: must NOT count as fast server!
    m8 = m0 + 480
    rows += [
        {"kind": "client", "schema": 1, "ts": m8 + 58, "t": m8, "where": "browser",
         "routes": {"/pins": {"active_ms": 6000, "frames": 180, "frames_over_200": 1, "frame_max_ms": 290}}},
    ]
    with index(tmp_path, rows) as db:
        stalls = ask(db, "client_stalls")
        found = [r for r in ultramarts.issue(db) if r["unit"] == "s of page stall"]
    assert stalls == [
        {"route": "/term", "active_minutes": 2, "stall_minutes": 2, "fast_server_stall_minutes": 1, "frames_over_200": 1,
         "worst_frame_ms": 320.0, "worst_longtask_ms": 180.0, "fast_server_longtask_s": 0.6, "fast_server_stall_s": 0.6},
        {"route": "/agent", "active_minutes": 1, "stall_minutes": 1, "fast_server_stall_minutes": 0, "frames_over_200": None,
         "worst_frame_ms": None, "worst_longtask_ms": None, "fast_server_longtask_s": 0.0, "fast_server_stall_s": 0.0},
        {"route": "/kanban", "active_minutes": 1, "stall_minutes": 1, "fast_server_stall_minutes": 0, "frames_over_200": None,
         "worst_frame_ms": None, "worst_longtask_ms": None, "fast_server_longtask_s": 0.0, "fast_server_stall_s": 0.0},
        {"route": "/notes", "active_minutes": 1, "stall_minutes": 1, "fast_server_stall_minutes": 0, "frames_over_200": None,
         "worst_frame_ms": None, "worst_longtask_ms": None, "fast_server_longtask_s": 0.0, "fast_server_stall_s": 0.0},
        {"route": "/pins", "active_minutes": 1, "stall_minutes": 1, "fast_server_stall_minutes": 0, "frames_over_200": None,
         "worst_frame_ms": None, "worst_longtask_ms": None, "fast_server_longtask_s": 0.0, "fast_server_stall_s": 0.0},
        {"route": "/standups", "active_minutes": 1, "stall_minutes": 1, "fast_server_stall_minutes": 0, "frames_over_200": None,
         "worst_frame_ms": None, "worst_longtask_ms": None, "fast_server_longtask_s": 0.0, "fast_server_stall_s": 0.0},
        {"route": "/time", "active_minutes": 1, "stall_minutes": 1, "fast_server_stall_minutes": 0, "frames_over_200": None,
         "worst_frame_ms": None, "worst_longtask_ms": None, "fast_server_longtask_s": 0.0, "fast_server_stall_s": 0.0},
    ]
    # 7 logged server minutes from m0 on (m0..m5 plus m7 where the 90 s request ended); m6 and m8 had 0 server records.
    assert len(found) == 1
    assert (found[0]["candidate"], found[0]["state"], found[0]["number"], found[0]["critical_h"], found[0]["days"]) == (
        "page /term", "open", pytest.approx(0.6), pytest.approx(0.6 / 3600), pytest.approx(7 / 1440))


def test_the_children_of_a_stage_are_a_request_s_only_through_a_job_of_the_pool(tmp_path):
    """Of a job whose root is no request they are the job's, and of a task the task's. Children outside the period are nobody's."""
    def work(n: int, kind: str, parent: int | None = None, root: int | None = None) -> dict:
        ids = {"parent_work": number(parent), "root_work": number(root)} if parent and root else {}
        return {"kind": "work", "ts": START + 5, "work": number(n), "work_kind": kind, "owner": f"m:w{n}", "ms": 300, "cpu_ms": 1, **ids}

    works = [work(9, "start"), work(2, "pool", 9, 9), work(3, "stage", 2, 9), request(START + 5, number(1), 1000), work(4, "task", 1, 1), work(5, "stage", 4, 1)]
    children = [{"kind": "subprocess", "ts": START + at + i / 10, "work": number(stage), "executable": "ps", "phase": "exit", "ms": 100.0, "exit_code": 0}
                for at in (1, 4, 50) for stage in (3, 5) for i in range(3)]
    with index(tmp_path, [started(START), *works, *children], from_us=round((START + 2) * US), until_us=round((START + 20) * US)) as db:
        assert [(row["owner_key"], row["children"]) for row in ask(db, "child_bursts")] == [("m:w2", 3), ("m:w4", 3)]


# ---------------------------------------------------------------- the rest


def test_a_running_life_is_priced_as_it_will_be_stored(tmp_path):
    slow = [request(START + 1500 + k, number(5000 + k), 9000, TABS) for k in range(12)]
    # A work whose first slices are older than the life in which it ended: it has the length of all of them.
    slow += sliced({"kind": "work", "ts": START + 1000, "work": number(6000), "owner": "m:long", "ms": 2_000_000, "waits": []}, 4)
    query = "SELECT * FROM prices WHERE started_at_us=getvariable('first') ORDER BY owner_key"
    with index(tmp_path / "running", lives([60]) + slow) as db:
        db.execute(f"SET VARIABLE first={life_start(0)}")
        running = db.execute(query).fetchall()
    with index(tmp_path / "stored", lives([60, 60]) + slow) as db:
        db.execute(f"SET VARIABLE first={life_start(0)}")
        assert db.execute("SELECT count(*) FROM server_lives").fetchone() == (1,)
        assert db.execute(query).fetchall() == running
    assert len(running) == 3 and running[0][-1] > 0 and 2_000_000.0 in [price for row in running for price in row]


def test_the_issue_counts_what_a_jump_cost_and_puts_the_dearest_first(tmp_path):
    rows = lives([60, 60, 60, 1060], TABS)
    with index(tmp_path, rows, until_us=life_start(4)) as db:
        issue = ultramarts.issue(db)
    [jump] = [r for r in issue if r["unit"] == "h of extra wall time"]
    # 120 calls, each a second above the healthy lives.
    assert (jump["candidate"], jump["state"], jump["since_us"]) == (f"GET {TABS}", "open", life_start(3)) and jump["number"] == pytest.approx(120 / HOUR)
    per_day = [r["critical_h_per_24h"] or 0 for r in issue if r["state"] == "open"]
    assert per_day == sorted(per_day, reverse=True) and all(r["how"] and r["unit"] for r in issue)


def test_the_issue_tells_what_a_heavy_route_did_to_the_screen_and_whether_it_still_does(tmp_path):
    """While the heavy route runs, a tab's request takes two seconds more. In the last life the heavy one is cheap."""
    def life(i: int, heavy_ms: float, slowed_ms: float) -> list[dict]:
        at = START + i * 2 * HOUR
        return [started(at), *(row for k in range(20) for row in (
            request(at + 1010 + 100 * k, number(1 + 1000 * i + k), heavy_ms, "/api/heavy"), request(at + 1005 + 100 * k + slowed_ms / 1000, number(200 + 1000 * i + k), slowed_ms, TABS),
            request(at + 1050 + 100 * k, number(400 + 1000 * i + k), 100, TABS)))]
    for name, rows, state in (("still", life(0, 10_000, 2100), "open"), ("mended", life(0, 10_000, 2100) + life(1, 50, 100), "past")):
        with index(tmp_path / name, rows) as db:
            [found] = [r for r in ultramarts.issue(db) if r["unit"].endswith("beside it")]
            assert (found["candidate"], found["state"], round(found["number"] * HOUR, 6)) == ("GET /api/heavy", state, 40.0)


def test_the_routes_the_marts_name_are_the_servers_own():
    from backend.server import app
    routes = {f"{method.upper()} {path}" for path, methods in app.openapi()["paths"].items() for method in methods}
    assert {*ultramarts.POLLED_ROUTES, *ultramarts.SCREEN_ROUTES} <= routes


def test_every_polled_route_has_its_call_and_every_call_a_route_of_the_server(data_root):
    from starlette.routing import Match

    from tests.test_route_uniqueness import _routes
    routes = _routes(data_root)         # in the order they are tried

    def key(call: str) -> str:
        """As the log names the route that answers this call."""
        method, _, path = re.sub(r"\{\w+\}", "x", call).partition(" ")
        scope = {"type": "http", "method": method, "path": path.partition("?")[0], "root_path": "", "headers": []}
        return f"{method} {next(route.path for route in routes if route.matches(scope)[0] is Match.FULL)}"
    polled = {key(call) for call in (*ultramarts.POLL_CALLS, *ultramarts.UNBENCHED_POLL_CALLS)}
    assert set(ultramarts.POLLED_ROUTES) <= polled
    served = {f"{method} {route.path}" for route in routes if route.include_in_schema for method in route.methods or ()}
    assert polled | {key(call) for call in ultramarts.PAGE_CALLS} <= served, "and none of them falls to the page"


def test_the_command_asks_the_index_and_changes_nothing(tmp_path):
    root, path = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb"
    write(root, 1, 11, lives(STEP))
    script = BACKEND.parent / "scripts/perf/ultra_index.py"

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(script), "--log", str(root), "--index", str(path), "--data-root", str(tmp_path / "data"), *args],
                              env={**os.environ, "SP_LOG_DIR": str(tmp_path / "logs")}, capture_output=True, text=True, encoding="utf-8", timeout=CHILD_S)

    early = run("--guards")
    assert early.returncode == 1 and "build it first" in early.stderr
    assert run().returncode == 0
    before = path.read_bytes()
    told = run("--guards")
    assert told.returncode == 0, told.stderr
    assert "GET /api/x" in told.stdout and all(f"{g}: " in told.stdout for g in GUARDS) and "nothing" in told.stdout
    [jump] = json.loads(run("--mart", "price_jumps", "--json").stdout)["price_jumps"]
    assert jump["started_at_us"] == life_start(6)
    assert json.loads(run("--mart", "price_jumps", "--json", "--until", "2001-01-01T00:00").stdout) == {"price_jumps": []}
    assert run("--issue").stdout.startswith("issue: ")
    assert path.read_bytes() == before and not (tmp_path / "data").exists()


def test_a_price_is_accepted_from_the_command(tmp_path, capsys):
    root, path, data = tmp_path / "ultralog", tmp_path / "analytics/index.duckdb", tmp_path / "data"
    data.mkdir()
    write(root, 1, 11, lives(STEP))
    ultraindex.update(root, path)
    spec = importlib.util.spec_from_file_location("ultra_index", BACKEND.parent / "scripts/perf/ultra_index.py")
    assert spec is not None and spec.loader is not None
    command = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(command)

    def run(*args: str) -> tuple[int, str, str]:
        code = command.main(["--log", str(root), "--index", str(path), "--data-root", str(data), *args])
        said = capsys.readouterr()
        return code, said.out, said.err

    code, _, err = run("--accept-price", "GET /api/other", "--why", "x")
    assert code == 1 and "no open price jump" in err and "--since" in err
    code, _, err = run("--accept-price", "GET /api/x", "--why", "x", "--since", "2030-01-01")
    assert code == 1 and "no price to accept yet" in err
    with pytest.raises(SystemExit):
        run("--accept-price", "GET /api/x")
    assert "needs --why" in capsys.readouterr().err and not ultraindex.journal_path(data).exists()

    code, out, _ = run("--accept-price", "GET /api/x", "--why", "it reads more now")
    assert code == 0 and "GET /api/x" in out and "1000.0 ms" in out and "it reads more now" in out
    [entry] = [json.loads(line) for line in ultraindex.journal_path(data).read_text(encoding="utf-8").splitlines()]
    assert (entry["candidate"], entry["applied_start_us"], entry["accepted_as_normal"], entry["value_before"], entry["value_forecast"], entry["hypothesis"]) == (
        "GET /api/x", life_start(6), True, 59.0, 1000.0, "it reads more now")
    assert json.loads(run("--mart", "price_jumps", "--json")[1]) == {"price_jumps": []}
    # Without an open jump the operator names the moment.
    assert run("--accept-price", "GET /api/x", "--why", "again")[0] == 1
    assert run("--accept-price", "GET /api/x", "--why", "again", "--since", datetime.fromtimestamp(START + 7 * 2 * HOUR).isoformat())[0] == 0
