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
    # Usual counts are 376 DuckDB calls including 25 view queries,
    # 3 Git processes, 184 Python reads, 2 builds and 69 published tables.
    budgets = {"queries": 36, "sql": 455, "git": 4, "reads": 220, "builds": 3, "tables": 84}
    assert all(counts[key] <= limit for key, limit in budgets.items()), (dict(counts), budgets)
    # The batch must share attribution reads across all 32 tasks.
    assert warmup["queries"] - cold["queries"] <= 12, (dict(cold), dict(warmup))
