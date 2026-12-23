"""Coverage of the old inventory must not grow when a root moves."""
from types import SimpleNamespace

from backend.agentops import contract as c, registry, registry_scan
from backend.agentops.store import Store


def configure(root, *folders):
    with Store.open(root, "operator", write=True) as store:
        settings = registry.settings(store, "Atlas")
        roots = list(map(str, folders))
        if settings:
            store.edit(settings, "configured", scan_roots=roots)
        else:
            store.add(c.ProjectSettings, "configured", project="Atlas", registry=True, scan_roots=roots)


def scan(root, key):
    registry_scan.run(SimpleNamespace(data_root=root), "operator",
                      {"action": "scan", "project": "Atlas", "request_id": key})
    with Store.open(root, "operator") as store:
        return {v.address for v in registry.scan_candidates(store, "Atlas") or []}


def test_new_marker(tmp_path):
    root = tmp_path.resolve()
    folder = root / "Atlas"
    sol = folder / "Sol"
    sol.mkdir(parents=True)
    configure(root, folder)
    assert scan(root, "Vega") == {str(sol)}
    git = folder / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs/heads").mkdir(parents=True)
    (git / "HEAD").write_bytes(b"ref: refs/heads/Sol\n")
    assert scan(root, "Nova") == {str(folder)}
    with Store.open(root, "operator", write=True) as store:
        item = registry.register(store, None, "directory", str(sol), project="Atlas",
                                 creator="Nova", owner="Nova", purpose="Sol")
    nested = sol / ".git"
    (nested / "objects").mkdir(parents=True)
    (nested / "refs/heads").mkdir(parents=True)
    (nested / "HEAD").write_bytes(b"ref: refs/heads/Vega\n")
    (nested / "refs/heads/Vega").write_bytes(b"a" * 40)
    assert scan(root, "Sirius") == {str(folder)}
    with Store.open(root, "operator") as store:
        assert store.get(c.Resource, item.id).discrepancy is None


def test_revoked(tmp_path):
    root = tmp_path.resolve()
    atlas, sol = root / "Atlas", root / "Sol"
    (atlas / "Nova").mkdir(parents=True)
    sol.mkdir()
    configure(root, atlas, sol)
    assert scan(root, "Vega") == {str(atlas / "Nova")}
    atlas.rename(root / "Astra")
    assert scan(root, "Sirius") == {str(atlas / "Nova")}
    configure(root, sol)
    configure(root, sol, atlas)
    (sol / "Vega").mkdir()
    assert scan(root, "Nova") == {str(sol / "Vega")}
    (root / "Astra").rename(atlas)
    assert scan(root, "Sol") == {str(sol / "Vega"), str(atlas / "Nova")}
