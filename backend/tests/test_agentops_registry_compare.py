"""Reopen the journal after each comparison, including checks with no changes."""
import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, registry, registry_compare, registry_facts
from backend.agentops.store import Store


def check(root, folder):
    with Store.open(root, "operator") as store:
        items = registry_compare.tracked(store, "Atlas")
        old = registry.scan_candidates(store, "Atlas") or []
    facts = registry_facts.compare([str(folder)], [*items, *old])
    with Store.open(root, "operator", write=True) as store:
        return registry_compare.publish(store, "Atlas", facts)


def test_reopen(tmp_path):
    root = tmp_path.resolve()
    folder = root / "Atlas"
    vega = folder / "Vega"
    sol = folder / "Sol"
    vega.mkdir(parents=True)
    with Store.open(root, "operator", write=True) as store:
        store.add(c.ProjectSettings, "configure", project="Atlas", registry=True, scan_roots=[str(folder)])
        item = registry.register(store, None, "directory", str(sol), project="Atlas", owner="Nova",
                                 creator="Nova", purpose="Sol")
    first = check(root, folder)
    assert first.candidates == [c.ScanCandidate(kind="directory", address=str(vega))]
    assert check(root, folder).candidates is None
    with Store.open(root, "operator") as store:
        assert len(store.all(c.Resource)) == 1
        current = store.get(c.Resource, item.id)
        assert current.discrepancy == c.MISSING and current.version == 2
        assert current.status == "active" and current.owner == "Nova"
        assert registry.scan_candidates(store, "Atlas") == first.candidates
    folder.rename(root / "Astra")
    failed = check(root, folder)
    assert failed.fact == "scan:error:1" and failed.candidates is None
    (root / "Astra").rename(folder)
    sol.mkdir()
    vega.rename(root / "Sirius")
    assert check(root, folder).candidates == []
    with Store.open(root, "operator", write=True) as store:
        current = store.get(c.Resource, item.id)
        assert current.discrepancy is None and current.version == 3
        store.edit(current, "released", status="released")
    released = check(root, folder)
    assert released.candidates
    assert len(released.candidates) == 1 and released.candidates[0].released_at
    assert check(root, folder).candidates is None and sol.is_dir()


def test_settings(tmp_path):
    root = tmp_path.resolve()
    folder = root / "Atlas"
    folder.mkdir()
    assert check(root, folder) is None
    with Store.open(root, "operator", write=True) as store:
        settings = store.add(c.ProjectSettings, "configure", project="Atlas", registry=True)
    assert check(root, folder) is None
    with Store.open(root, "operator", write=True) as store:
        store.edit(settings, "configure", scan_roots=[str(root / "Vega")])
    with pytest.raises(HTTPException) as exc:
        check(root, folder)
    assert exc.value.status_code == 409
    with Store.open(root, "operator") as store:
        assert not store.all(c.Observation)
