"""Deliver committed Registry discrepancies without waking a coordinator."""
import logging

from .. import chatstore, memberships, msgdeliver
from . import contract as c, lifecycle, registry
from .store import Store

log = logging.getLogger(__name__)


def summary(notice: c.ScanNotice) -> str:
    return (f"Registry check. Missing {notice.missing}, found again {notice.found}, "
            f"unregistered {notice.unregistered}. "
            "Agents can check Registry with team_status. Operators can open the Registry tab.")


def _unconfirmed(store, target, project):
    # Eligibility fails closed when capture metadata cannot be read. That
    # alone is not evidence that the coordinator left.
    if not any(p.agent_id == target and not p.left_at for p in store.all(c.Participation)):
        return False
    current = memberships.agent_view(store.view_store, target, for_write=True)
    if not current:
        return False
    if project not in current.members:   # another folder of the chat may be in a project that is closed now
        return chatstore.may_have_chat(store.view_store.data_root, target, unseen=True)
    return (not msgdeliver.chat_meta(store.view_store.data_root, target)
            or target in registry.scan_recipients(store, project))


def _deliver(view, root, observation):
    with memberships.locked(root), Store.open(root, "operator", view, write=True) as store:
        eligible = {}
        pending = store._state.scan_notices.items()
        selected = (pair for pair in pending if observation is None or pair[1][0] == observation)
        remaining = 50
        for key, (scan_id, target) in selected:
            if not remaining:
                break
            scan = store.get(c.Observation, scan_id)
            project = scan.external_id
            if project not in eligible:
                eligible[project] = registry.scan_recipients(store, project)
            if target not in eligible[project] and _unconfirmed(store, target, project):
                continue
            remaining -= 1
            if target not in eligible[project]:
                # An old notice must not become actionable again on rejoining.
                store.add(c.Observation, "scan recipient unavailable", source="timer", at=c.timestamp(),
                          fact="scan_notice_skipped", notification_key=key)
                continue
            assert scan.scan_notice is not None
            lifecycle.record(store, project, target, summary(scan.scan_notice), key, delivery="soft")


def send(view, *, run_current=None, observation=None):
    """A failed message write cannot undo the scan. The next minute retries its key."""
    try:
        if run_current is None:
            _deliver(view, view.data_root, observation)
        else:
            run_current(lambda root: _deliver(view, root, observation))
    except Exception:  # noqa: BLE001 — independent delivery after the scan committed
        log.warning("Registry notice delivery interrupted, retrying next minute")
