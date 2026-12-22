"""Registry commits before the message and can recover either side of a lost receipt."""
import asyncio
from types import SimpleNamespace

import pytest

from backend import messagedb, msgledger
from backend.agentops import journal, registry, registry_scan, scan_notice, scan_tick
from backend.agentops.store import Store
from tests.test_agentops_org import ATLAS, world  # noqa: F401
from tests.test_agentops_registry_scan import setup_scan
from tests.test_agentops_registry_timer import fixture


def restart(view):
    journal.journal.cache_clear()

    def guard(job, **kwargs):
        job(view.data_root)
        return "ran"

    state = SimpleNamespace(store=view, run_background_write=guard)
    asyncio.run(scan_tick.Schedule().run(state))


def test_manual(tmp_path, monkeypatch):
    view, folder, body = setup_scan(tmp_path)
    root = view.data_root
    monkeypatch.setattr(registry, "scan_recipients", lambda *_: {"Astra", "Sirius"})
    (folder / "Sol").mkdir()
    (folder / "Nova").mkdir()
    registry_scan.run(view, "operator", body | {"preview": True})
    assert msgledger.read_rows(root) == []
    result = registry_scan.run(view, "operator", body)
    assert result == registry_scan.run(view, "operator", body)
    registry_scan.run(view, "operator", body | {"request_id": "Vega"})
    restart(view)
    assert msgledger.waiting(root) == []
    with messagedb.connection(root) as db:
        rows = db.execute("SELECT to_agent, delivery, text FROM messages ORDER BY to_agent").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("Astra", "soft"), ("Sirius", "soft")]
    text = rows[0][2]
    assert "unregistered 2" in text and "ops_read" in text and "Registry" in text
    assert all(name not in text for name in ("Sol", "Nova", "Vega", "Astra", "Sirius", str(root)))
    assert len(msgledger.claim_for_hook(root, "Astra")) == 1
    assert msgledger.claim_for_hook(root, "Astra") == []


@pytest.mark.parametrize("written", [False, True])
def test_interrupted(tmp_path, monkeypatch, written):
    view, folder, body = setup_scan(tmp_path)
    root = view.data_root
    (folder / "Sol").mkdir()
    monkeypatch.setattr(registry, "scan_recipients", lambda *_: {"Astra"})
    original = msgledger.record

    def interrupted(*args, **kwargs):
        if written:
            original(*args, **kwargs)
        raise OSError("Sirius")

    with monkeypatch.context() as patch:
        patch.setattr(msgledger, "record", interrupted)
        result = registry_scan.run(view, "operator", body)
    assert len(msgledger.read_rows(root)) == int(written)
    restart(view)
    restart(view)
    assert registry_scan.run(view, "operator", body) == result
    assert len(msgledger.read_rows(root)) == 1
    with Store.open(root, "operator") as store:
        assert not store._state.scan_notices


def test_departure(tmp_path, monkeypatch):
    view, folder, body = setup_scan(tmp_path)
    (folder / "Sol").mkdir()
    recipients = {"Astra"}
    monkeypatch.setattr(registry, "scan_recipients", lambda *_: recipients)
    with monkeypatch.context() as patch:
        patch.setattr(scan_notice, "send", lambda *a, **k: None)
        registry_scan.run(view, "operator", body)
    recipients.clear()
    restart(view)
    recipients.add("Astra")
    restart(view)
    assert not msgledger.read_rows(view.data_root)


def test_hourly(tmp_path, monkeypatch):
    view, _, _, tick = fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(registry, "scan_recipients", lambda *_: {"Astra"})
    tick(59)
    assert not msgledger.read_rows(view.data_root)
    tick(1)
    assert len(msgledger.read_rows(view.data_root)) == 1
    tick(60)
    assert len(msgledger.read_rows(view.data_root)) == 1
    (view.data_root / "Atlas" / "Sol").rename(view.data_root / "Sol")
    tick(60)
    (view.data_root / "Sol").rename(view.data_root / "Atlas" / "Sol")
    tick(60)
    assert len(msgledger.read_rows(view.data_root)) == 2


def test_temporary_metadata_failure(world, monkeypatch):  # noqa: F811
    from backend import app_settings, msgdeliver
    from backend.agent_roles import SETTING
    from backend.agentops import contract as c

    view = world
    root = view.data_root
    app_settings.save(root, {SETTING: True})
    folder = root / "Vega"
    (folder / "Sol").mkdir(parents=True)
    with Store.open(root, "operator", view, write=True) as store:
        store.add(c.ProjectSettings, "configure", project="app", registry=True,
                  scan_roots=[str(folder)], scan_interval_minutes=0)
        team = store.add(c.Team, "create", projects=["app"], name="Atlas")
        hub = store.add(c.Hub, "hub", team_id=team.id, name="Atlas", purpose="coordinate")
        store.add(c.Participation, "join", hub_id=hub.id, agent_id=ATLAS, session_ref="Atlas", joined_at=c.timestamp())
    with monkeypatch.context() as patch:
        patch.setattr(scan_notice, "send", lambda *a, **k: None)
        registry_scan.run(view, "operator", {"project": "app", "request_id": "Sirius", "action": "scan"})
    with monkeypatch.context() as patch:
        patch.setattr(msgdeliver, "chat_meta", lambda *_: None)
        restart(view)
    assert not msgledger.read_rows(root)
    restart(view)
    assert [r["to_agent"] for r in msgledger.read_rows(root)] == [ATLAS]
