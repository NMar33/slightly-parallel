"""Observe a single terminal for an explicit operator request."""
from pathlib import Path

from fastapi import HTTPException

from .. import msgdeliver, termlib


def observed(root, hub, sid, agent_id) -> str | None:
    if not hub or not agent_id or not isinstance(sid, str) or not termlib.SAFE_ID.fullmatch(sid):
        return None

    def bound_pid():
        row = hub.listed(root, sid, fresh_links=True)
        if (row.get("backend") != "tmux" or row.get("agent_id") != agent_id or termlib.role_of(row) == "server"
                or row.get("state") not in ("working", "waiting", "running")):
            return None
        pane = termlib.tmux_panes(root).get(sid)
        if not pane or pane.get("dead") is not False:
            return None
        pid = int(pane.get("pid") or 0)
        # listed can also report a remembered agent after its process left.
        if pid > 0 and not msgdeliver.occupant_why(root, agent_id, pid):
            return pid
        return None

    try:
        pid = bound_pid()
        if not pid:
            return None
        cwd = termlib.observed_cwd(root, sid, expected_pid=pid)
        if cwd and Path(cwd).is_absolute() and Path(cwd).is_dir() and bound_pid() == pid:
            return cwd
    except (HTTPException, OSError, RuntimeError, ValueError):
        return None
    return None
