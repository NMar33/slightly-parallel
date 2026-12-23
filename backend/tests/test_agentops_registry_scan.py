"""Manual Registry scan on synthetic folders and a temporary command ledger."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, registry, registry_scan as scan
from backend.agentops.store import Store


def setup_scan(tmp_path):
    root = tmp_path.resolve()
    folder = root / "Vega"
    folder.mkdir()
    with Store.open(root, "operator", write=True) as store:
        store.add(c.ProjectSettings, "configure", project="Atlas", registry=True,
                  scan_roots=[str(folder)], scan_interval_minutes=0)
    return SimpleNamespace(data_root=root), folder, {"project": "Atlas", "request_id": "Sirius", "action": "scan"}


def test_run(tmp_path, monkeypatch):
    view, folder, body = setup_scan(tmp_path)
    (folder / "Sol").mkdir()
    compare = scan.registry_facts.compare
    calls = []

    def probing(roots, known):
        calls.append(roots)
        with pytest.raises(HTTPException) as exc:
            scan.run(view, "operator", {**body, "request_id": "Nova"})
        assert exc.value.status_code == 409
        assert exc.value.detail == {"code": "occupied", "reason": "Scan already running"}
        return compare(roots, known)

    monkeypatch.setattr(scan.registry_facts, "compare", probing)
    preview = scan.run(view, "operator", {**body, "preview": True})
    assert preview["changes"] == [] and not calls
    result = scan.run(view, "operator", body)
    assert scan.run(view, "operator", body) == result
    assert calls == [[str(folder)]]
    with Store.open(view.data_root, "operator") as store:
        assert len(store.all(c.Observation)) == 1
        assert len(registry.scan_state(store, "Atlas")["candidates"]) == 1
    (folder / "Sol").rename(view.data_root / "Astra")
    scan.run(view, "operator", {**body, "request_id": "Vega"})
    with Store.open(view.data_root, "operator") as store:
        assert registry.scan_candidates(store, "Atlas") == []


def test_access(tmp_path, monkeypatch):
    view, folder, body = setup_scan(tmp_path)
    members = set()
    monkeypatch.setattr(scan.commands, "check_actor", lambda *_: None)
    monkeypatch.setattr(registry, "scan_recipients", lambda *_: members)
    with pytest.raises(HTTPException) as denied:
        scan.run(view, "Nova", body)
    assert denied.value.status_code == 403
    members.add("Nova")
    compare = scan.registry_facts.compare

    def revoke(roots, known):
        members.clear()
        return compare(roots, known)

    monkeypatch.setattr(scan.registry_facts, "compare", revoke)
    with pytest.raises(HTTPException) as revoked:
        scan.run(view, "Nova", body)
    assert revoked.value.status_code == 403 and not members
    with Store.open(view.data_root, "operator") as store:
        assert store.all(c.Observation) == []


def test_overflow(tmp_path, monkeypatch):
    view, folder, body = setup_scan(tmp_path)
    (folder / "Sol").mkdir()
    scan.run(view, "operator", body)
    import csv

    original = scan.registry_facts.compare

    def oversized(roots, known):
        result = original(roots, known)
        for i in range(csv.field_size_limit() // 60 + 1):
            result.add(c.ScanCandidate(kind="directory", address=str(folder / f"Nova{i}")))
        return result

    monkeypatch.setattr(scan.registry_facts, "compare", oversized)
    scan.run(view, "operator", {**body, "request_id": "Vega"})
    with Store.open(view.data_root, "operator") as store:
        state = registry.scan_state(store, "Atlas")
        assert state["status"] == "error" and len(state["candidates"]) == 1
        assert len(store.all(c.Observation)) == 2
