"""A measurement, not a check: where a page with a team spends its time beside a busy thread.
It always fails, so that the numbers stand in the run's log. Never merged."""
import json
import os
import sys
import threading
import time
from contextlib import contextmanager

import pytest

from backend import app_settings, termlib
from backend.agent_roles import SETTING
from backend.agentops import contract as c, overview, session_facts, snapshot, store as journal_store
from backend.agentops.store import Store
from backend.server import create_app

CHATS, TABS, SEATS = 350, 60, 6


def build(root, idle):
    for i in range(CHATS):
        folder = root / "projects" / "app" / "chats" / f"cc-{i:08x}"
        folder.mkdir(parents=True)
        meta = folder / "meta.json"
        meta.write_text(json.dumps({"agent_id": folder.name, "project": "app", "session_ref": f"s{i}", "tool": "claude-code",
                                    "terminal": f"t{i:08x}" if i < TABS else ""}), encoding="utf-8")
        if idle:
            os.utime(meta, (time.time() - 86400,) * 2)
    (root / "projects" / "app" / "goals.csv").write_text("id,goal_text\n", encoding="utf-8")
    app_settings.save(root, {SETTING: True})
    view = create_app(data_root=root, watch=False, run_monitor=False).state.store
    with Store.open(root, "operator", view, write=True) as store:
        team = store.add(c.Team, "create", projects=["app"], name="Vega")
        head = store.add(c.Hub, "hub", team_id=team.id, name="Head", purpose="coordinate")
        hub = store.add(c.Hub, "hub", team_id=team.id, name="Work", purpose="work", manager_id=head.id)
        for i in range(SEATS):
            store.add(c.Participation, "join", agent_id=f"cc-{i:08x}", session_ref=f"s{i}", joined_at=c.timestamp(),
                      hub_id=(head if i == 0 else hub).id, availability="available")
    return view


@contextmanager
def busy():
    stop = threading.Event()

    def count():
        x = 0
        while not stop.is_set():
            for i in range(20_000):
                x += i * i

    threading.Thread(target=count, daemon=True).start()
    try:
        yield
    finally:
        stop.set()


def expire():
    for name in ("_link_cache", "_link_recent_cache"):
        root, at, links = getattr(termlib, name)
        setattr(termlib, name, (root, at - 5, links))


def test_where_the_time_goes(tmp_path, monkeypatch):
    lines, spent = [f"{sys.platform} python {sys.version.split()[0]} switch {sys.getswitchinterval()} cpus {os.cpu_count()}"], []

    def timed(owner, name, label):
        real = getattr(owner, name)

        def run(*args, **kwargs):
            began = time.perf_counter()
            try:
                return real(*args, **kwargs)
            finally:
                spent.append((threading.get_ident(), label, time.perf_counter() - began))

        monkeypatch.setattr(owner, name, run)

    timed(termlib, "agent_links", "links")
    timed(overview.Overview, "complete", "overview after the lock")
    timed(session_facts, "session_for", "sessions")
    real_watched = journal_store.watched

    @contextmanager
    def watched(*args, **kwargs):
        with real_watched(*args, **kwargs):
            began = time.perf_counter()
            yield
            spent.append((threading.get_ident(), "under the lock", time.perf_counter() - began))

    monkeypatch.setattr(journal_store, "watched", watched)
    stats = [0]
    real_stat = os.stat

    def stat(*args, **kwargs):
        stats[0] += 1
        return real_stat(*args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    probe = tmp_path / "one.json"
    probe.write_text("{}", encoding="utf-8")
    for label, call in (("os.stat", lambda: real_stat(probe)), ("open and read", lambda: probe.read_bytes()),
                        ("nothing", lambda: None), ("sleep(0)", lambda: time.sleep(0))):
        for beside in (False, True):
            with busy() if beside else monkeypatch.context():
                began = time.perf_counter()
                for _ in range(60):
                    call()
                lines.append(f"60 x {label}, {'busy' if beside else 'quiet'}: {time.perf_counter() - began:.3f} s")
    for idle in (False, True):
        root = tmp_path / ("idle" if idle else "fresh")
        root.mkdir()
        view = build(root, idle)
        snapshot.read(view, "app", overview=True)
        for expired in (False, True):
            for pages in (1, 2):
                snapshot.read(view, "app", overview=True)
                if expired:
                    expire()
                spent.clear()
                stats[0], took = 0, []

                def page(view=view, took=took):
                    began = time.perf_counter()
                    snapshot.read(view, "app", overview=True)
                    took.append(time.perf_counter() - began)

                threads = [threading.Thread(target=page) for _ in range(pages)]
                with busy():
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join(120)
                parts = {}
                for _, name, seconds in spent:
                    parts.setdefault(name, []).append(round(seconds, 2))
                sums = {name: (values if len(values) <= 4 else f"{len(values)} calls {sum(values):.2f}") for name, values in parts.items()}
                lines.append(f"{'idle' if idle else 'fresh'} chats, links {'expired' if expired else 'kept'}, {pages} page(s): "
                             f"{max(took):.2f} s, os.stat {stats[0]}, {sums}")
    pytest.fail("\n" + "\n".join(lines), pytrace=False)
