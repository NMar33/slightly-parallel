"""Count cold dashboard work on a real, small data root."""

import builtins
import csv
import functools
import io
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event

import duckdb
import pytest

from backend import analytics
from backend.db import ViewStore
from backend.server import _warm_startup, create_app
from tests.conftest import git_repo
from tests.test_commit_tasks import _chat, _commit

pytestmark = [
    pytest.mark.heavy,
    pytest.mark.skipif(
        sys.platform != "linux" or sys.version_info[:2] != (3, 12),
        reason="startup work counts run on Linux Python 3.12",
    ),
]


def test_startup_work_stays_bounded(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    repo = git_repo(tmp_path / "repo")
    (root / "integrations.csv").write_text(f"project,path\nALPHA,{repo}\n", encoding="utf-8")
    when = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0) - timedelta(days=1)
    task_ids = [f"tk_{i:08x}" for i in range(32)]
    with (root / "tasks.csv").open("w", encoding="utf-8", newline="") as file:
        rows = csv.writer(file)
        rows.writerow(("id", "project", "agent_id", "title", "status", "created_date", "created_time"))
        rows.writerows((tid, "ALPHA", "cc-budget", f"Work item {i}", "doing", when.strftime("%y%m-%d"), "09:00")
                       for i, tid in enumerate(task_ids))
    _chat(root, "cc-budget", repo, [
        (when + timedelta(minutes=i * 2 + offset), text)
        for i, tid in enumerate(task_ids)
        for offset, text in enumerate((f"Work on {tid}", "Continue with the change"))
    ])
    _commit(repo, "work.txt", "Synthetic change", when + timedelta(minutes=1), tmp_path)

    counts = Counter()

    def count(fn, key):
        @functools.wraps(fn)
        def called(*args, **kwargs):
            counts[key] += 1
            return fn(*args, **kwargs)
        return called

    def count_open(fn):
        @functools.wraps(fn)
        def opened(file, mode="r", *args, **kwargs):
            if "r" in mode and isinstance(file, (str, Path)) and Path(file).is_relative_to(root):
                counts["reads"] += 1
            return fn(file, mode, *args, **kwargs)
        return opened

    popen = subprocess.Popen
    publish = ViewStore._commit_publication

    def launch(args, *more, **kwargs):
        if isinstance(args, (list, tuple)) and Path(args[0]).name == "git":
            counts["git"] += 1
        return popen(args, *more, **kwargs)

    def publish_tables(store, publication, swaps, *, aliases=False):
        counts["tables"] += len(swaps)
        return publish(store, publication, swaps, aliases=aliases)

    monkeypatch.setattr(builtins, "open", count_open(builtins.open))
    monkeypatch.setattr(io, "open", count_open(io.open))
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(duckdb.DuckDBPyConnection, "execute", count(duckdb.DuckDBPyConnection.execute, "sql"))
    monkeypatch.setattr(ViewStore, "_fetch", staticmethod(count(ViewStore._fetch, "queries")))
    monkeypatch.setattr(ViewStore, "_build_once", count(ViewStore._build_once, "builds"))
    monkeypatch.setattr(ViewStore, "_commit_publication", publish_tables)
    monkeypatch.setattr(analytics, "_load", count(analytics._load, "analytics_copies"))
    store = create_app(data_root=root, watch=False, run_monitor=False).state.store

    cold = counts.copy()
    # Run the same target as the startup thread, synchronously, to stop at
    # cache readiness without counting unrelated background jobs or polling.
    _warm_startup(store, Event(), Event())
    warmup = counts.copy()
    tables = {row["name"]: row["rows"] for row in analytics.schema(store)["tables"]}
    assert tables["tasks"] == len(task_ids) and tables["messages"] == 64
    assert counts == warmup and counts["analytics_copies"] == 1
    assert cold["builds"] > 0 and cold["tables"] > 0 and counts["git"] > 0
    print("cold", dict(cold), "warm-up", dict(warmup - cold), "total", dict(counts))
    # Usual counts are 223 DuckDB calls including 25 view queries,
    # 3 Git processes, 189 Python reads, 2 builds and 75 published tables.
    budgets = {"queries": 36, "sql": 270, "git": 4, "reads": 220, "builds": 3, "tables": 84}
    assert all(counts[key] <= limit for key, limit in budgets.items()), (dict(counts), budgets)
    # The batch must share attribution reads across all 32 tasks.
    assert warmup["queries"] - cold["queries"] <= 12, (dict(cold), dict(warmup))


def test_the_heavy_start_work_waits_for_a_quiet_server_and_runs_one_at_a_time(tmp_path, monkeypatch):
    from backend import helperbackfill, server

    order: list[str] = []
    monkeypatch.setattr(helperbackfill, "run_once", lambda *a, **k: order.append("helpers"))
    monkeypatch.setattr(server, "_when_quiet", lambda stop: order.append("quiet") or not stop.is_set())

    def work(name):
        def run(root, rest=None):
            assert server._startup_work.locked() and rest is not None
            order.append(name)
        return run

    monkeypatch.setattr(server, "_backfill_turn_times", work("turn times"))
    monkeypatch.setattr(server, "_backfill_usage", work("usage"))
    server._backfill_from_logs(tmp_path, stop=Event())
    assert order == ["helpers", "quiet", "turn times", "usage"]
    stopped = Event()
    stopped.set()
    order.clear()
    server._backfill_from_logs(tmp_path, stop=stopped)
    assert order == ["helpers", "quiet"]


def test_a_busy_server_is_not_quiet_until_two_calm_samples_or_the_limit(monkeypatch):
    from types import SimpleNamespace

    from backend import server

    clock = SimpleNamespace(now=0.0, used=0.0)
    load = iter([1.2, 0.2, 1.0, 0.1, 0.3])
    samples: list[float] = []

    class Stop:
        def is_set(self):
            return False

        def wait(self, seconds):
            share = next(load, 1.0)
            samples.append(share)
            clock.now += seconds
            clock.used += share * seconds
            return False

    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: clock.now, process_time=lambda: clock.used))
    assert server._when_quiet(Stop()) and samples == [1.2, 0.2, 1.0, 0.1, 0.3]
    began = clock.now
    assert server._when_quiet(Stop()) and clock.now - began == server.STARTUP_QUIET_LIMIT_S


def test_the_backfill_rests_outside_the_write_gate(tmp_path):
    from backend import turntimes
    from tests.conftest import make_chat

    for n in range(3):
        make_chat(tmp_path, "app", f"cc-{n:08x}", [], session_ref=f"sess-{n}", tool="claude-code")
        log = tmp_path / "claude" / "p" / f"sess-{n}.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")
    steps: list[str] = []

    def gate(write, *, blocking, expected_root):
        steps.append("gate")
        return "ran"

    turntimes.backfill(tmp_path, claude_dir=tmp_path / "claude", write_gate=gate, rest=lambda: steps.append("rest"))
    assert steps == ["gate", "rest"] * 3
