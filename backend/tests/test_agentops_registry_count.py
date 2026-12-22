"""Registry fields for the common snapshot."""
import pytest

from backend import app_settings
from backend.agent_roles import SETTING
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401

from backend import clocktime
from backend.agentops import contract as c, registry
from backend.agentops.store import Store


def test_users():
    uses = [c.Use(id="Sol", resource_id="Vega", agent_id="Atlas"),
            c.Use(id="Sirius", resource_id="Vega", agent_id="Atlas", workspace_id="Nova"),
            c.Use(id="Nova", resource_id="Vega", agent_id="Sol"),
            c.Use(id="Astra", resource_id="Sirius", agent_id="Atlas", ended_at=clocktime.now())]
    assert registry.remaining_users(uses) == {"Vega": 2}


def test_scan_state(tmp_path):
    at = c.timestamp()
    with Store.open(tmp_path, "operator", write=True) as store:
        assert registry.scan_state(store, "Atlas") == {"at": None, "status": "not_run", "errors": 0}
        for project, fact in [("Atlas", "scan:ok:0"), ("Atlas", "scan:partial:2"), ("Nova", "scan:error:1"),
                              ("Atlas", "notice_recorded")]:
            store.add(c.Observation, "observed", source="timer", at=at, external_id=project, fact=fact)
        store.add(c.Observation, "observed", source="cli", at=at, external_id="Atlas", fact="scan:error:1")
    with Store.open(tmp_path, "operator") as store:
        assert registry.scan_state(store, "Atlas") == {"at": at, "status": "partial", "errors": 2}
        assert registry.scan_state(store, "Nova") == {"at": at, "status": "error", "errors": 1}


def test_scan_candidate_contract():
    with pytest.raises(ValueError):
        c.ScanCandidate.model_validate({"kind": "environment", "address": "Sol"})
    old = c.Observation(id="Sol", source="timer", fact="scan:ok:0", external_id="app", at=clocktime.now())
    assert old.candidates is None
    for fields in ({"source": "parent"}, {"intent_id": "Vega"}, {"external_id": None}, {"fact": "notice"}):
        with pytest.raises(ValueError):
            c.Observation.model_validate(old.model_dump() | fields | {"candidates": []})


def test_scan_visibility(world):  # noqa: F811
    root = world.data_root
    at = clocktime.now()
    found = c.ScanCandidate(kind="branch", address="Sol", repository=str(root / "Sirius"), released_at=at)
    with Store.open(root, "operator", world, write=True) as store:
        config = store.add(c.ProjectSettings, "configure", project="app", registry=True, scan_roots=[str(root)])
        team = store.add(c.Team, "create", projects=["app"], name="Atlas", status="paused")
        hub = store.add(c.Hub, "hub", team_id=team.id, name="Atlas", purpose="coordinate")
        store.add(c.Participation, "join", hub_id=hub.id, agent_id=ATLAS, session_ref="Atlas", joined_at=at)
        store.add(c.Observation, "observed", source="timer", external_id="app", at=at,
                  fact="scan:ok:0", candidates=[found])
        store.add(c.Observation, "observed", source="timer", external_id="app", at=at, fact="scan:partial:1")
        store.add(c.Observation, "observed", source="timer", external_id="Astra", at=at,
                  fact="scan:ok:0", candidates=[])

    def read(actor):
        with Store.open(root, actor, world) as reader:
            return registry.scan_state(reader, "app")

    assert "candidates" not in read(ATLAS)
    assert read("operator")["candidates"] == [found.model_dump(mode="json")]
    app_settings.save(root, {SETTING: True})
    assert read(ATLAS) == read("operator")
    assert read(ATLAS)["status"] == "partial"
    assert "candidates" not in read(NOVA)
    with Store.open(root, "operator", world, write=True) as store:
        assert registry.scan_candidates(store, "app") == [found]
        assert registry.scan_recipients(store, "app") == {ATLAS}
        config = store.edit(config, "configured", scan_roots=[str(root / "Sirius")])
    assert read(ATLAS)["candidates"] == []
    with Store.open(root, "operator", world, write=True) as store:
        store.edit(config, "configured", scan_roots=[])
    assert read("operator")["candidates"] == []
    with Store.open(root, "operator", world, write=True) as store:
        store.edit(team, "archive", status="archived")
        store.add(c.Observation, "observed", source="timer", external_id="app", at=at,
                  fact="scan:ok:0", candidates=[])
    assert "candidates" not in read(ATLAS)
    assert read("operator")["candidates"] == []


def test_candidate_roots(tmp_path):
    roots = [str(tmp_path)]
    item = c.ScanCandidate(kind="worktree", address=str(tmp_path / "Sol"), repository=str(tmp_path / "Nova"))
    assert registry.in_scan_roots(item, roots)
    assert not registry.in_scan_roots(item, [item.address])
    assert not registry.in_scan_roots(item.model_copy(update={"address": str(tmp_path / ".." / "Sol")}), roots)
    assert not registry.in_scan_roots(item.model_copy(update={"repository": str(tmp_path / "Nova" / "Sol")}), roots)
    assert not registry.in_scan_roots(c.ScanCandidate(kind="branch", address="Sol"), roots)


def test_scan_notice(tmp_path):
    from backend.agentops.snapshot import wire

    notice = c.ScanNotice(recipients=["Atlas"], missing=1, found=0, unregistered=0)
    with Store.open(tmp_path, "operator", write=True) as store:
        row = store.add(c.Observation, "scan", source="timer", external_id="Sol",
                        at=c.timestamp(), fact="scan:ok:0", scan_notice=notice)
    with Store.open(tmp_path, "operator") as store:
        saved = store.get(c.Observation, row.id)
        assert saved.scan_notice == notice
        assert "scan_notice" not in wire(saved)
        assert "scan_notice" not in registry.scan_state(store, "Sol")
        for fields in ({"intent_id": "Nova"}, {"source": "cli"}, {"external_id": None}, {"fact": "notice"}):
            with pytest.raises(ValueError):
                c.Observation.model_validate(saved.model_dump() | fields)
    for fields in ({"recipients": []}, {"recipients": ["Sol", "Sol"]}, {"missing": 0}, {"found": -1}):
        with pytest.raises(ValueError):
            c.ScanNotice.model_validate(notice.model_dump() | fields)
