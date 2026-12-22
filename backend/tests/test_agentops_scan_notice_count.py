"""Store only new Registry discrepancies, together with the committed scan."""
from backend.agentops import contract as c, registry
from backend.agentops.store import Store
from tests.test_agentops_registry_compare import check


def test_counts(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    folder = root / "Atlas"
    sol = folder / "Sol"
    vega = folder / "Vega"
    vega.mkdir(parents=True)
    with Store.open(root, "operator", write=True) as store:
        store.add(c.ProjectSettings, "configure", project="Atlas", registry=True, scan_roots=[str(folder)])
        item = registry.register(store, None, "directory", str(sol), project="Atlas",
                                 creator="Nova", owner="Nova", purpose="Sol")
    monkeypatch.setattr(registry, "scan_recipients", lambda *_: {"Sirius", "Astra"})
    first = check(root, folder)
    assert first.scan_notice == c.ScanNotice(recipients=["Astra", "Sirius"], missing=1, found=0, unregistered=1)
    with Store.open(root, "operator") as store:
        assert store.get(c.Observation, first.id).scan_notice == first.scan_notice
        assert "scan_notice" not in registry.scan_state(store, "Atlas")
    assert check(root, folder).scan_notice is None
    folder.rename(root / "Nova")
    assert check(root, folder).scan_notice is None
    (root / "Nova").rename(folder)
    assert check(root, folder).scan_notice is None
    vega.rename(sol)
    assert check(root, folder).scan_notice == c.ScanNotice(
        recipients=["Astra", "Sirius"], missing=0, found=1, unregistered=0)
    sol.rename(vega)
    assert check(root, folder).scan_notice == first.scan_notice
    with Store.open(root, "operator", write=True) as store:
        store.edit(store.get(c.Resource, item.id), "released", status="released")
    sol.mkdir()
    assert check(root, folder).scan_notice is None


def test_no_recipient(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    folder = root / "Atlas"
    (folder / "Sol").mkdir(parents=True)
    with Store.open(root, "operator", write=True) as store:
        store.add(c.ProjectSettings, "configure", project="Atlas", registry=True, scan_roots=[str(folder)])
    assert check(root, folder).scan_notice is None
    monkeypatch.setattr(registry, "scan_recipients", lambda *_: {"Nova"})
    assert check(root, folder).scan_notice is None
