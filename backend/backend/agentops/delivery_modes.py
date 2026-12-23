"""Hard authorizes a terminal attempt only. Natural reads require no wake right."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

from .. import csvio, file_safety, hookshared
from . import access, contract as c, mode
from .journal import journal, stamp
from .store import Store


def refusal(store, project, recipient, team_id):
    try:
        access.require(store, project, "hard", team_id=team_id or None)
        if team_id and store.get(c.Team, team_id).status != "active":
            return "hard_unavailable"
        return "" if access.member(store.view_store, recipient, project) else "hard_unavailable"
    except HTTPException as exc:
        return "hard_busy" if exc.status_code >= 500 else "hard_unavailable"


def decision(stack, root, project, sender, recipient, team_id, sending):
    path = root / "agentops" / "commands.csv"
    view = SimpleNamespace(data_root=root, captured_agents=lambda _: [])
    if not mode.team_enabled(root) or not Store.exists(root):
        return "hard_unavailable"
    # Only initial admission waits, before SQLite. A wake may already hold SQLite.
    timeout = file_safety.FILE_LOCK_TIMEOUT_S if sending else 0
    _, held = stack.enter_context(hookshared.lock_file(csvio.lock_path(path), mode="r",
                                                       shared=True, timeout_s=timeout))
    ledger = journal(path)
    if held:
        return refusal(Store(ledger.current(), sender, view), project, recipient, team_id)
    # A matching published snapshot may prove absence, never authorize a send.
    if sending:
        mark = ledger.mark
        if mark is not None and mark == stamp(path):
            reason = refusal(Store(ledger.fold, sender, view), project, recipient, team_id)
            if reason and mark == ledger.mark == stamp(path):
                return reason
    return "hard_busy"


@contextmanager
def admission(root, project, sender, recipient, team_id, *, sending=False):
    with ExitStack() as stack:
        try:
            reason = decision(stack, Path(root), project, sender, recipient, team_id, sending)
        except (OSError, ValueError, TypeError, KeyError):
            reason = "hard_busy"
        yield reason
