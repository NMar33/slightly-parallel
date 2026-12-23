"""The server's minute loop supplies the clock and the root/restore guard."""
from __future__ import annotations

from datetime import datetime

from fastapi import HTTPException

from . import contract as c, registry, registry_scan
from .store import Store


def due(store, settings, now: datetime) -> bool:
    """An interval edit changes the deadline without restarting the clock."""
    if not settings.scan_active:
        return False
    last = registry.scan_state(store, settings.project)["at"]
    previous_scan = datetime.fromisoformat(last) if last else None
    for event in reversed(store.events()):
        if event.object_id != settings.id:
            continue
        previous = store.find(c.ProjectSettings, settings.id, event.version - 1)
        if previous and previous.scan_active and set(previous.scan_roots) == set(settings.scan_roots):
            continue
        base = max(previous_scan, event.at) if previous_scan else event.at
        return (now - base).total_seconds() >= settings.scan_interval_minutes * 60
    return False


def tick(view, now: datetime, *, run_current):
    """Retry conflicts on the next tick. A busy or restored server cancels the turn."""
    pending = []

    def collect(root):
        if not Store.exists(root):
            return
        with Store.open(root, "operator", view) as store:
            for settings in store.all(c.ProjectSettings):
                if settings.scan_active:
                    pending.append({"project": settings.project, "action": "scan",
                                    "request_id": f"scan:{settings.id}:{store.cursor}"})

    if run_current(collect) != "ran":
        return
    for body in pending:
        try:
            registry_scan.run(view, "operator", body, run_current=run_current,
                              scheduled=lambda store, config: due(store, config, now))
        except registry_scan.ScanInterrupted:
            return
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
