"""Resource ceilings for the dashboard's warmed server paths."""
import gc
import tracemalloc

from backend import analytics
from backend.db import ViewStore
from tests.conftest import make_chat


def test_warmed_store_and_analytics_memory_on_300_chats(tmp_path):
    root = tmp_path / "data"
    for i in range(300):
        turns = [(f"2026-09-01T10:{n:02}:00", f"Question {i}/{n}", f"Answer {i}/{n} " * 128)
                 for n in range(4)]
        make_chat(root, f"project-{i % 17}", f"cc-budget-{i}", turns)
    # Import-time allocations and fixture generation are outside the server budget.
    already_tracing = tracemalloc.is_tracing()
    if not already_tracing:
        tracemalloc.start(1)
    try:
        gc.collect()
        before = tracemalloc.get_traced_memory()[0]
        store = ViewStore(root)
        assert analytics.schema(store)["tables"]
        assert store.query_one("SELECT SUM(turns_n) AS n FROM sessions") == {"n": 1200}
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - before
        assert retained < 32 * 1024**2, f"warmed Python allocations: {retained:,} bytes"
    finally:
        if not already_tracing:
            tracemalloc.stop()


def test_warmed_dashboard_request_counts(client, data_root, monkeypatch):
    import builtins
    import io
    import os
    import subprocess
    from collections import Counter
    from pathlib import Path

    from backend import termlib

    store = client.app.state.store
    for i in range(4):
        agent = f"cc-budget-{i}"
        make_chat(data_root, "alpha", agent, [("2026-09-01T10:00:00", "Question", "Answer")])
        termlib.put(data_root, {"id": f"budget-{i}", "project": "alpha", "agent_id": agent,
                                "kind": "shell", "backend": "plain", "asleep": True})
    store.rebuild()
    # Maximum data-root file reads, ViewStore fetches, tmux calls and subprocesses.
    budgets = {
        "/api/terminal/tabs": (1, 2, 0, 0),
        "/api/terminal/sessions": (1, 0, 1, 1),
        "/api/sessions": (0, 1, 0, 0),
        "/api/tasks": (0, 1, 0, 0),
        "/api/messages": (2, 0, 0, 0),
        "/api/messages/waiting": (2, 0, 0, 0),
        "/api/terminal/sessions/budget-0/excerpts": (2, 0, 0, 0),
        "/api/terminal/limit": (1, 0, 1, 1),
        "/api/terminal/usage": (1, 0, 1, 1),
    }
    for path in budgets:
        assert client.get(path).status_code == 200, path

    counts = Counter()

    def count_call(fn, key):
        def call(*args, **kwargs):
            counts[key] += 1
            return fn(*args, **kwargs)
        return call

    def count_open(fn):
        def opened(file, mode="r", *args, **kwargs):
            if "r" in mode and isinstance(file, (str, os.PathLike)) and Path(file).is_relative_to(data_root):
                counts["reads"] += 1
            return fn(file, mode, *args, **kwargs)
        return opened

    class WriterLock:
        def __enter__(self):
            counts["writer_lock"] += 1
            return lock.__enter__()

        def __exit__(self, *args):
            return lock.__exit__(*args)

        def acquire(self, *args, **kwargs):
            counts["writer_lock"] += 1
            return lock.acquire(*args, **kwargs)

        def release(self):
            return lock.release()

    lock = store._lock
    monkeypatch.setattr(store, "_lock", WriterLock())
    monkeypatch.setattr(store, "_fetch", count_call(store._fetch, "sql"))
    monkeypatch.setattr(termlib, "_tmux", count_call(termlib._tmux, "tmux"))
    monkeypatch.setattr(subprocess, "Popen", count_call(subprocess.Popen, "processes"))
    monkeypatch.setattr(builtins, "open", count_open(builtins.open))
    monkeypatch.setattr(io, "open", count_open(io.open))
    for path in budgets:
        counts.clear()
        assert client.get(path).status_code == 200
        assert counts["writer_lock"] == 0, (path, counts)
        for key, ceiling in zip(("reads", "sql", "tmux", "processes"), budgets[path], strict=True):
            assert counts[key] <= ceiling, (path, key, counts[key], ceiling)
