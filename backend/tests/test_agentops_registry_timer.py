"""Synthetic clock, folder and root swap around the shared scan path."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from backend import clocktime
from backend.agentops import commands, contract as c, registry, registry_scan, registry_timer
from backend.agentops.store import Store


def fixture(tmp_path, monkeypatch):
    view = SimpleNamespace(data_root=tmp_path.resolve())
    root = view.data_root
    folder = root / "Atlas"
    (folder / "Sol").mkdir(parents=True)
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(clocktime, "now", lambda: now)
    with Store.open(root, "operator", view, write=True) as store:
        store.add(c.ProjectSettings, "configure", project="Atlas", registry=True, scan_roots=[str(folder)])

    def configure(**updates):
        with Store.open(root, "operator", view, write=True) as store:
            store.edit(registry.settings(store, "Atlas"), "configure", **updates)

    def checks():
        with Store.open(root, "operator", view) as store:
            return len(store.all(c.Observation))

    def current(job):
        job(root)
        return "ran"

    def tick(minutes, guard=current):
        nonlocal now
        now += timedelta(minutes=minutes)
        registry_timer.tick(view, now, run_current=guard)

    return view, configure, checks, tick


def test_schedule(tmp_path, monkeypatch):
    view, configure, checks, tick = fixture(tmp_path, monkeypatch)
    tick(59)
    assert checks() == 0
    tick(1)
    assert checks() == 1
    tick(0)
    assert checks() == 1
    tick(10)
    configure(scan_interval_minutes=15)
    tick(5)
    assert checks() == 2
    configure(scan_interval_minutes=0)
    tick(120)
    assert checks() == 2
    commands.execute(view, "operator", "ops_resource", {"action": "scan", "project": "Atlas", "request_id": "Sol"})
    assert checks() == 3
    configure(scan_interval_minutes=15)
    tick(10)
    commands.execute(view, "operator", "ops_resource", {"action": "scan", "project": "Atlas", "request_id": "Vega"})
    tick(5)
    assert checks() == 4
    tick(10)
    assert checks() == 5
    configure(scan_roots=[])
    tick(60)
    assert checks() == 5
    configure(scan_roots=[str(view.data_root / "Atlas")])
    tick(14)
    assert checks() == 5
    tick(1)
    assert checks() == 6
    configure(registry=False)
    tick(60)
    assert checks() == 6


def test_restore(tmp_path, monkeypatch):
    view, _, checks, tick = fixture(tmp_path, monkeypatch)
    held = False
    switched = False
    original = registry_scan.registry_facts.compare

    def guard(job):
        nonlocal held
        if switched:
            return "stopped"
        held = True
        try:
            job(view.data_root)
        finally:
            held = False
        return "ran"

    def compare(*args):
        nonlocal switched
        assert not held
        switched = True
        return original(*args)

    monkeypatch.setattr(registry_scan.registry_facts, "compare", compare)
    tick(60, guard)
    assert switched and not checks()
    monkeypatch.setattr(registry_scan.registry_facts, "compare", original)
    tick(1)
    assert checks() == 1


def test_busy_stops_round(tmp_path, monkeypatch):
    view, _, checks, tick = fixture(tmp_path, monkeypatch)
    with Store.open(view.data_root, "operator", view, write=True) as store:
        store.add(c.ProjectSettings, "configure", project="Nova", registry=True,
                  scan_roots=[str(view.data_root / "Atlas")])
    calls = []

    def guard(job):
        calls.append(job)
        if len(calls) == 2:
            return "busy"
        job(view.data_root)
        return "ran"

    tick(60, guard)
    assert len(calls) == 2 and checks() == 0
    tick(1)
    assert checks() == 2
