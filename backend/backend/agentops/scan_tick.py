"""Share one minute loop and one journal snapshot for Registry deadlines and scans."""
import asyncio
import logging
from contextlib import nullcontext
from datetime import datetime
from functools import partial
from typing import NamedTuple

from .. import clocktime, csvio, file_safety, ultralog
from . import registry_expiry, registry_timer, scan_notice
from .contract import ProjectSettings
from .journal import PROJECTIONS, journal, read_projection

log = logging.getLogger(__name__)


class Plan(NamedTuple):
    scan: bool = False
    deadline: datetime | None = None
    notices: bool = False
    reviews: bool = False

    def due(self, now):
        return self.deadline is not None and self.deadline <= now


def _plan(ledger, now):
    path = ledger.path
    try:
        path.parent.stat()
    except FileNotFoundError:
        return Plan()
    # Archives omit lock files. As in Store.open, never create one for a read.
    lock = csvio.lock_path(path)
    guard = file_safety.acquire_flock(lock, mode="r", timeout_s=0)
    with guard if lock.exists() else nullcontext():
        before = ledger.mark
        state = ledger.current()
        latest = state.latest
        notices = bool(state.scan_notices)
        try:
            deadline = registry_expiry.nearest(latest)
        except (ValueError, TypeError, KeyError, OverflowError):
            log.warning("Registry deadline unavailable, checking due resources")
            deadline = now
        rows = latest.get("ProjectSettings", {})
        # A crash after append can leave a valid but stale disabled projection.
        configs = [ProjectSettings.model_validate_json(row) for row in rows.values()]
        scan = any(cfg.scan_active for cfg in configs)
        enabled = {cfg.project for cfg in configs if cfg.registry}
        reviews = bool(state.expiry_notices) or any(project in enabled for _, _, project in state.reviews.values())
        if scan or (before is not None and before == ledger.mark):
            return Plan(scan, deadline, notices, reviews)
        if not rows and not (path.parent / PROJECTIONS["ProjectSettings"]).exists():
            return Plan(False, deadline, notices)
    try:
        records = read_projection(path.parent, "ProjectSettings")
        # A valid projection may also lag a disable. The journal wins both ways.
        for row in records:
            ProjectSettings.model_validate(row)
        return Plan(scan, deadline, notices, reviews)
    except (OSError, TypeError, KeyError, IndexError, ValueError):
        log.warning("Registry settings unavailable, checking the command journal")
        return Plan(True, deadline, notices, reviews)


class Schedule:
    def __init__(self):
        self.key = None
        self.plan = Plan()

    async def run(self, state):
        epoch = getattr(state, "restore_epoch", 0)
        view = state.store
        root = view.data_root
        ledger = journal(root / "agentops" / "commands.csv")
        key = (epoch, ledger, ledger.mark)
        now = clocktime.now()
        if key == self.key and not (self.plan.scan or self.plan.notices or self.plan.reviews or self.plan.due(now)):
            return
        guard = partial(state.run_background_write, expected_root=root, expected_epoch=epoch, blocking=False)

        def check(_root):
            self.plan = _plan(ledger, now)
            self.key = key

        @ultralog.measured("loop", "registry_scans")
        def run():
            try:
                if key != self.key and guard(check) != "ran":
                    return
            except file_safety.FileSafetyError:
                log.debug("Registry journal busy, retrying next minute")
                return
            if self.plan.reviews or self.plan.due(now):
                self.key = None
                try:
                    registry_expiry.tick(view, now, run_current=guard)
                except Exception:  # noqa: BLE001 — independent scans must still run
                    log.exception("Registry deadlines not checked")
            if self.plan.notices:
                scan_notice.send(view, run_current=guard)
            if self.plan.scan:
                registry_timer.tick(view, now, run_current=guard)

        await asyncio.to_thread(run)
