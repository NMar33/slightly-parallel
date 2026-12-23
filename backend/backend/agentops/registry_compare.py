"""Publish one project comparison. Absence requires successful coverage."""
from __future__ import annotations

from pathlib import Path

from . import contract as c, registry
from .registry_facts import Facts, address_key
from .store import Store, refuse


def tracked(store: Store, project: str):
    return [r for r in store.all(c.Resource) if r.project == project and r.kind != "environment"]


def candidates(store: Store, project: str, facts: Facts, resources, roots):
    visible = set(roots)
    scans = registry._scans(store, project, visible_roots=visible)
    previous = registry.scan_candidates(store, project, scans=scans)
    old = {address_key(item): item for item in previous or ()}
    live = {address_key(r) for r in resources if r.status != "released"}
    live.add(("directory", registry.shared_directory(store, project)))
    released = {r.id: address_key(r) for r in resources if r.status == "released"}
    dates = {}
    if released:
        for event in store.events():
            if event.object_id in released:
                dates[released[event.object_id]] = event.at

    # Complete roots replace their previous inventory, even when a new .git
    # marker now excludes the children. Only failed roots need old evidence.
    failed = [str(path) for path in facts.inventory.failures]
    current = {}
    for k, item in old.items():
        location = item.model_copy(update={"repository": None}) if item.kind == "worktree" else item
        if (k not in live and registry.in_scan_roots(item, list(visible))
                and registry.in_scan_roots(location, failed)):
            current[k] = item
    unregistered = 0
    for k, item in facts.found.items():
        if k not in live and registry.in_scan_roots(item, roots):
            current[k] = item.model_copy(update={"released_at": dates.get(k)})
            if k not in old and k not in dates:
                unregistered += 1
    if current == old and previous is not None and all(registry.in_scan_roots(v, list(visible)) for v in old.values()):
        return None, 0
    return sorted(current.values(), key=lambda v: (v.kind, v.repository or "", v.address)), unregistered


def publish(store: Store, project: str, facts: Facts):
    inventory = facts.inventory
    settings = registry.settings(store, project)
    if not settings or not settings.registry or not settings.scan_roots:
        return None
    if set(map(Path, settings.scan_roots)) != inventory.complete | set(inventory.failures):
        refuse(c.ErrorCode.VERSION_CONFLICT, "Scan roots changed", 409)
    resources = tracked(store, project)
    missing = found = 0
    changed, unregistered = candidates(store, project, facts, resources, settings.scan_roots)
    for item in resources:
        if item.status not in c.LIVE_STATUSES:
            continue
        key = address_key(item)
        if key in facts.missing and item.discrepancy is None:
            store.edit(item, c.MISSING, discrepancy=c.MISSING)
            missing += 1
        elif key in facts.found and item.discrepancy == c.MISSING:
            store.edit(item, "found", discrepancy=None)
            found += 1

    notice = None
    if missing or found or unregistered:
        recipients = registry.scan_recipients(store, project)
        if recipients:
            notice = c.ScanNotice(recipients=sorted(recipients), missing=missing,
                                  found=found, unregistered=unregistered)
    return store.add(c.Observation, "scan", source="timer", external_id=project, at=c.timestamp(),
                     fact=f"scan:{inventory.status}:{len(inventory.failures)}", candidates=changed,
                     scan_notice=notice)
