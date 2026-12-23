"""The server minute loop must not keep settings or write access across restore."""
import asyncio
from unittest.mock import Mock

import pytest

from backend.agentops import scan_tick
from backend.agentops.store import Store
from tests.test_agentops_commands import page, post, world  # noqa: F401


def configure(client, version, **settings):
    body = {"expected_version": version} if version else {}
    response = post(client, "ops_config", f"Atlas-{version}", settings=settings, **body)
    assert response.is_success, response.text


def test_skip_and_resume(page, monkeypatch):  # noqa: F811
    state = page.app.state
    root = state.store.data_root
    scans = scan_tick.Schedule()
    tick = Mock()
    monkeypatch.setattr(scan_tick.registry_timer, "tick", tick)

    def skipped():
        with monkeypatch.context() as patch:
            opened = Mock(side_effect=AssertionError)
            patch.setattr(Store, "open", opened)
            asyncio.run(scans.run(state))
            patch.setattr(scan_tick.asyncio, "to_thread", Mock(side_effect=AssertionError))
            asyncio.run(scans.run(state))
            opened.assert_not_called()
            tick.assert_not_called()

    skipped()
    assert not (root / "agentops").exists()
    configure(page, 0, registry=True, scan_roots=[])
    skipped()
    configure(page, 1, scan_roots=[str(root)], scan_interval_minutes=0)
    skipped()
    configure(page, 2, registry=False, scan_interval_minutes=60)
    skipped()
    configure(page, 3, registry=True)
    with state.data_root_swap_lock:
        asyncio.run(scans.run(state))
    tick.assert_not_called()
    asyncio.run(scans.run(state))
    tick.assert_called_once()
    tick.reset_mock()
    configure(page, 4, registry=False)
    skipped()


@pytest.mark.parametrize("enabled", [True, False])
def test_restore(page, monkeypatch, enabled):  # noqa: F811
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    state = page.app.state
    scans = scan_tick.Schedule()
    tick = Mock()
    monkeypatch.setattr(scan_tick.registry_timer, "tick", tick)
    configure(page, 0, registry=enabled, scan_roots=[str(state.store.data_root)])
    asyncio.run(scans.run(state))
    assert tick.called == enabled
    name = page.post("/api/backup/run", json={"label": "Atlas"}).json()["archive"]["name"]
    configure(page, 1, registry=not enabled)
    asyncio.run(scans.run(state))
    tick.assert_called_once()
    previous = tick.call_args.kwargs["run_current"]
    tick.reset_mock()
    response = page.post(f"/api/backup/{name}/restore", json={"confirm": name})
    assert response.is_success, response.text
    assert previous(Mock(side_effect=AssertionError)) == "stopped"
    asyncio.run(scans.run(state))
    assert tick.called == enabled
    if enabled:
        current = tick.call_args.kwargs["run_current"]
        monkeypatch.setattr(state, "message_storage_stopped", True, raising=False)
        assert current(Mock(side_effect=AssertionError)) == "stopped"


def test_damaged_projection(page, monkeypatch, caplog):  # noqa: F811
    state = page.app.state
    folder = state.store.data_root / "agentops"
    folder.mkdir(exist_ok=True)
    (folder / "settings.json").write_text("{", encoding="utf-8")
    tick = Mock()
    monkeypatch.setattr(scan_tick.registry_timer, "tick", tick)
    scans = scan_tick.Schedule()
    asyncio.run(scans.run(state))
    asyncio.run(scans.run(state))
    assert tick.call_count == 2
    assert caplog.messages.count("Registry settings unavailable, checking the command journal") == 1


@pytest.mark.parametrize("enabled", [True, False])
def test_stale_projection(page, monkeypatch, enabled):  # noqa: F811
    state = page.app.state
    root = state.store.data_root
    settings = root / "agentops" / "settings.json"
    configure(page, 0, registry=not enabled, scan_roots=[str(root)])
    old = settings.read_bytes()
    configure(page, 1, registry=enabled)
    settings.write_bytes(old)
    from backend.agentops.journal import Journal
    cold = Journal(root / "agentops" / "commands.csv")
    monkeypatch.setattr(scan_tick, "journal", lambda path: cold)
    tick = Mock()
    monkeypatch.setattr(scan_tick.registry_timer, "tick", tick)
    asyncio.run(scan_tick.Schedule().run(state))
    assert tick.called == enabled


@pytest.mark.parametrize("roots, interval", [(False, 60), (True, 0), (True, 60)])
def test_expiry_without_scans(page, monkeypatch, roots, interval):  # noqa: F811
    from datetime import timedelta

    from backend.agentops import contract as c

    state = page.app.state
    root = state.store.data_root
    schedule = scan_tick.Schedule()
    now = scan_tick.clocktime.now()
    deadline = now + timedelta(minutes=1)
    configure(page, 0, registry=True, scan_roots=[str(root)] if roots else [], scan_interval_minutes=interval)
    with Store.open(root, "operator", state.store, write=True) as store:
        saved = store.add(c.Resource, "created", project="app", kind="directory", address="Atlas",
                          purpose="Vega", creator=None, owner=None, created_at=now,
                          expires_at=deadline, status="active")
    scan = Mock()
    expire = Mock(wraps=scan_tick.registry_expiry.tick)
    monkeypatch.setattr(scan_tick.registry_timer, "tick", scan)
    monkeypatch.setattr(scan_tick.registry_expiry, "tick", expire)
    monkeypatch.setattr(scan_tick.clocktime, "now", lambda: now)
    with monkeypatch.context() as patch:
        patch.setattr(Store, "open", Mock(side_effect=AssertionError))
        asyncio.run(schedule.run(state))
        asyncio.run(schedule.run(state))
    expire.assert_not_called()
    now = deadline
    asyncio.run(schedule.run(state))
    expire.assert_called_once()
    if roots and interval:
        assert scan.call_args == expire.call_args
    else:
        scan.assert_not_called()
    with Store.open(root, "operator") as store:
        assert store.get(c.Resource, saved.id).status == "review"
    with monkeypatch.context() as patch:
        patch.setattr(Store, "open", Mock(side_effect=AssertionError))
        asyncio.run(schedule.run(state))
        asyncio.run(schedule.run(state))
    expire.assert_called_once()
