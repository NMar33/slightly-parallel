"""Registry fields for the common snapshot."""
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
