"""An advisory after wake cannot block operator actions or expose a hidden writer."""
import pytest

from backend.agentops import contract as c, wake_warning as wake
from backend.agentops.store import Store
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401


@pytest.mark.parametrize("case", ["off", "disabled", "hidden", "error", "transferred", "same", "other_session"])
def test_manual_batch(world, monkeypatch, case, caplog):  # noqa: F811
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.add(c.ProjectSettings, "configure", project="app", registry=case != "disabled")
        team = store.add(c.Team, "create", projects=["app"], name="Atlas")
        hub = store.add(c.Hub, "hub", team_id=team.id, name="Sol", purpose="work")
        place = store.add(c.Workspace, "ready", project="app", directory="Vega",
                          writer_id=ATLAS if case == "same" else NOVA)
        store.add(c.Participation, "join", agent_id=ATLAS, hub_id=hub.id,
                  session_ref="Sol" if case == "other_session" else "Atlas",
                  workspace_id=place.id, joined_at=c.timestamp(), left_at=c.timestamp())

    calls = []
    opening, read, member = Store.open, Store.all, wake.access.member

    def open_store(*args):
        calls.append("open")
        if case == "error":
            raise OSError("Sirius")
        return opening(*args)

    def reading(store, model):
        calls.append(model)
        return read(store, model)

    monkeypatch.setattr(Store, "open", open_store)
    monkeypatch.setattr(Store, "all", reading)
    monkeypatch.setattr(wake.mode, "team_enabled", lambda _: case != "off")
    if case == "hidden":
        monkeypatch.setattr(wake.access, "member", lambda v, a, p: None if a == NOVA else member(v, a, p))
    first, second = {"ok": True}, {"ok": True}
    wake.warn_transfers(world, [(ATLAS, first), (NOVA, second)])
    assert calls.count("open") == int(case != "off")
    assert calls.count(c.Workspace) == int(case not in {"disabled", "off", "error"})
    assert second == {"ok": True}
    expected = {"workspace_transferred_to": NOVA} if case == "transferred" else {}
    assert first == {"ok": True, **expected}
    if case == "error":
        assert "workspace ownership" in caplog.text and "Sirius" not in caplog.text


def test_listing_and_manual_actions(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.routers import terminal
    from backend.server import create_app

    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app) as client:
        hub = app.state.terminal_hub
        monkeypatch.setattr(terminal, "enabled", lambda _: True)
        monkeypatch.setattr(hub, "listing", lambda *a, **kw: [])
        monkeypatch.setattr(hub, "wake", lambda *a: {"agent_id": ATLAS})
        monkeypatch.setattr(hub, "resume_tab_agent", lambda *a: {"status": "restored"})
        monkeypatch.setattr(hub, "lost", lambda *a: [dict(id=sid, agent_id=ATLAS) for sid in ("Sol", "Vega")])
        monkeypatch.setattr(hub, "restore", lambda *a: {"restore_status": "restored"})
        calls = []

        def warn(view, results):
            calls.append(len(results))
            for aid, result in results:
                assert aid == ATLAS
                result["workspace_transferred_to"] = NOVA

        monkeypatch.setattr(terminal, "warn_transfers", warn)
        sessions = "/api/terminal/sessions"
        assert client.get(sessions).status_code == 200
        assert not calls
        body = dict(actor="operator", agent=ATLAS)
        for action in ("wake", "resume-agent"):
            reply = client.post(f"{sessions}/Sol/{action}", json=body)
            assert reply.json()["workspace_transferred_to"] == NOVA
        restored = client.post("/api/terminal/restore", json={"actor": "operator"}).json()
        assert [r["workspace_transferred_to"] for r in restored["results"]] == [NOVA, NOVA]
        assert calls == [1, 1, 2]
        monkeypatch.setattr(hub, "resume_tab_agent", lambda *a: {"status": "failed"})
        reply = client.post(f"{sessions}/Sol/resume-agent", json=body)
        assert reply.json() == {"status": "failed"}
        rows = [dict(id="Sol", agent_id=ATLAS, role="server"), dict(id="Vega", agent_id=ATLAS)]
        monkeypatch.setattr(hub, "lost", lambda *a: rows)
        monkeypatch.setattr(hub, "restore", lambda *args: {} if args[2]["id"] == "Sol" else None)
        restored = client.post("/api/terminal/restore", json={"actor": "operator"}).json()
        assert all("workspace_transferred_to" not in row for row in restored["results"])
