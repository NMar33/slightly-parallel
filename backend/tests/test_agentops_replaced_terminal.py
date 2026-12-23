"""One operator-only projection for the agent list and all terminal rows."""
from fastapi.testclient import TestClient

from backend import app_settings, csvio, file_safety
from backend.agent_roles import SETTING
from backend.agentops import contract as c
from backend.agentops.store import Store
from backend.routers import terminal
from backend.server import create_app, operator_cookie
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import call, setup_team


def test_terminal_membership(world, monkeypatch):  # noqa: F811
    root = world.data_root
    app = create_app(data_root=root, watch=False, run_monitor=False)
    sessions = "/api/terminal/sessions"
    agents = "/api/terminal/project-agents?project=app"
    rows = [{"id": name, "state": "asleep", "project": "app", "agent_id": key}
            for name, key in (("Vega", ATLAS), ("Astra", NOVA))]
    monkeypatch.setattr(terminal, "enabled", lambda _: True)
    monkeypatch.setattr(terminal.notelib, "feed_stamp", lambda _: "Astra")
    with TestClient(app, base_url="http://127.0.0.1:8123") as client:
        monkeypatch.setattr(app.state.terminal_hub, "listing", lambda *a, **kw: rows)
        client.cookies.set(*operator_cookie(app))
        calls = []
        original = Store.open

        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Store, "open", counted)
            off = client.get(sessions)
            assert off.json()["sessions"] == rows
            assert all("active_member" not in r for r in client.get(agents).json()["agents"])
            assert not calls
        _, old = setup_team(world)
        call(world, "ops_replace", "move", participation_id=old, expected_version=1, to=NOVA)
        monkeypatch.setattr(Store, "open", counted)
        reads = []
        all_records = Store.all

        def counted_reads(store, model):
            if model == c.Participation:
                reads.append(1)
            return all_records(store, model)

        monkeypatch.setattr(Store, "all", counted_reads)
        for path, field in ((sessions, "sessions"), (agents, "agents"), (sessions + "?fresh=true", "sessions")):
            calls.clear()
            reads.clear()
            response = client.get(path)
            if field == "sessions":
                assert response.headers["Cache-Control"] == "no-store"
            visible = {r["agent_id"]: r for r in response.json()[field]}
            assert reads == [1]
            assert calls == [1]
            assert visible[ATLAS]["replacement"]["successor_id"] == NOVA
            assert not visible[ATLAS]["active_member"]
            assert visible[NOVA]["active_member"] and visible[NOVA]["replacement"] is None
        assert client.get(sessions).headers["Cache-Control"] == "no-store"
        lock = csvio.lock_path(root / "agentops" / "commands.csv")
        with file_safety.acquire_flock(lock):
            calls.clear()
            busy = client.get(sessions + "?fresh=true")
            assert busy.json()["sessions"] == rows
            assert calls == [1]
        assert client.get(sessions + "?fresh=true").json()["sessions"][0]["replacement"]
        assert all("active_member" not in r for r in rows)
        client.cookies.clear()
        calls.clear()
        assert client.get(sessions).json()["sessions"] == rows
        assert not calls
        client.cookies.set(*operator_cookie(app))
        app_settings.save(root, {SETTING: False})
        after = client.get(sessions)
        assert after.content == off.content
        assert not calls
