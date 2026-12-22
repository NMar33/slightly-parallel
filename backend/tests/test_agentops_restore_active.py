"""The operator can restore only active team participants, or still restore everything."""
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import app_settings
from backend.agent_roles import SETTING
from backend.agentops import contract as c
from backend.agentops.store import Store
from backend.routers import terminal
from backend.server import create_app, operator_cookie
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401

PATH = "/api/terminal/restore"


def test_active_restore(world, monkeypatch):  # noqa: F811
    root = world.data_root
    app = create_app(data_root=root, watch=False, run_monitor=False)
    with TestClient(app, base_url="http://127.0.0.1:8123") as client:
        hub = app.state.terminal_hub
        rows = [dict(id="Sol", project="app", agent_id=ATLAS),
                dict(id="Vega", project="app", agent_id=NOVA),
                dict(id="Astra", project="app", role="server", agent_id=NOVA)]
        starts = []

        def restore(root, cfg, store, row, **kwargs):
            starts.append(row["id"])
            return {"restore_status": "restored"}

        monkeypatch.setattr(terminal, "enabled", lambda _: True)
        monkeypatch.setattr(hub, "lost", lambda *_: rows)
        monkeypatch.setattr(hub, "_wake_locked", restore)
        client.cookies.set(*operator_cookie(app))
        active = {"actor": "operator", "active_only": True}
        with monkeypatch.context() as off:
            off.setattr(Store, "open", lambda *_a, **_kw: pytest.fail("Store opened while off"))
            assert all("active_member" not in row for row in client.get(PATH).json()["sessions"])
            assert client.post(PATH, json=active).status_code == 409
            assert client.post(PATH, json={}).json()["restored"] == 3
        assert starts == ["Sol", "Vega", "Astra"]
        starts.clear()
        app_settings.save(root, {SETTING: True})
        with Store.open(root, "operator", app.state.store, write=True) as store:
            team = store.add(c.Team, "create", projects=["app"], name="Atlas", status="paused")
            room = store.add(c.Hub, "hub", team_id=team.id, name="Atlas", purpose="work")
            seat = store.add(c.Participation, "join", agent_id=ATLAS, session_ref="Atlas",
                             joined_at=c.timestamp(), hub_id=room.id)
            store.add(c.Participation, "replacement", agent_id=NOVA, session_ref="Nova",
                      joined_at=c.timestamp(), hub_id=room.id)
            store.edit(seat, "replaced", left_at=c.timestamp())
        saved = client.get(PATH).json()["sessions"]
        assert [row["active_member"] for row in saved] == [False, True, False], saved
        assert saved[0]["replacement"]["successor_id"] == NOVA
        assert client.post(PATH, json={"active_only": 1}).status_code == 422
        result = client.post(PATH, json=active).json()
        assert starts == ["Vega"] and result["restored"] == 1
        assert [r.get("reason") for r in result["results"]] == ["replaced", None, "not_member"]
        assert [r["status"] for r in result["results"]] == ["skipped", "restored", "skipped"]
        with monkeypatch.context() as changed:
            calls = []

            def lost(*args):
                calls.append(True)
                if len(calls) == 2:
                    with Store.open(root, "operator", app.state.store, write=True) as store:
                        store.edit(team, "archive", status="archived")
                return rows

            changed.setattr(hub, "lost", lost)
            [skipped] = client.post(PATH, json=active | {"ids": ["Vega"]}).json()["results"]
            assert len(calls) == 2 and skipped["reason"] == "not_member"
        assert client.post(PATH, json=active | {"ids": ["Vega"]}).json()["restored"] == 0
        with monkeypatch.context() as broken:
            def unavailable(*args, **kwargs):
                raise HTTPException(503, "Unavailable")
            broken.setattr(Store, "open", unavailable)
            listing = client.get(PATH).json()
            assert listing["needed"] == 3 and "active_member" not in listing["sessions"][0]
            rejected = client.post(PATH, json=active).json()
            assert rejected["restored"] == 0
            assert [r["reason"] for r in rejected["results"]] == ["membership_unavailable"] * 3
        client.cookies.clear()
        assert client.post(PATH, json=active).status_code == 403
        assert "replacement" not in client.get(PATH).json()["sessions"][0]
        assert starts == ["Vega"]
