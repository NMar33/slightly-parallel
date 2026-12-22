"""Replacement stops automatic terminal input. Operator intent retains priority."""
import asyncio
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException
from typing import NoReturn

from .. import termlib
from ..file_safety import FileSafetyError, acquire_flock


# In-process only, like the hub and operator revisions. Publish transitions under
# the existing terminal lock. No lock or filesystem read on the operator's path.
_active: dict[tuple[Path, str], str] = {}
_sockets: dict[tuple[Path, str], int] = {}


def replacing(root, sid):
    return (root, sid) in _active


@contextmanager
def socket_delivery(root, sid):
    """A Codex socket can bypass the PTY. Never hold its lock during network I/O."""
    if not sid:
        yield True
        return
    key = root, sid
    with termlib._input_state_lock:
        available = key not in _active
        if available:
            _sockets[key] = _sockets.get(key, 0) + 1
    try:
        yield available
    finally:
        if available:
            with termlib._input_state_lock:
                _sockets[key] -= 1
                if not _sockets[key]:
                    del _sockets[key]


def blocked(reason="Verify terminal identity and input before replacement") -> NoReturn:
    from . import contract as c
    from .store import refuse
    refuse(c.ErrorCode.RECONCILIATION_REQUIRED, reason, 409)


def notify(room, active):
    if room:
        try:
            room.loop.call_soon_threadsafe(lambda: asyncio.create_task(room.broadcast(replacing=active)))
        except RuntimeError:
            pass  # The event loop has already shut down.


@contextmanager
def freeze(hub, sid, project, *, root):
    """Return the operator revision for commit_operator_action at publication."""
    if not termlib.SAFE_ID.fullmatch(sid):
        blocked()
    views = getattr(hub, "mirrors", None)
    room = views.rooms.get(sid) if views else None
    if views and sid in views.legacy:
        blocked()
    if room:
        try:
            row = hub.listed(root, sid, fresh_links=True)
        except (HTTPException, RuntimeError, OSError, ValueError):
            blocked()
        if (not room.agent or row.get("agent_id") != room.agent or room.invalid
                or room.connections != len(room.peers)
                or any(peer.view.project != project or not peer.valid() for peer in room.peers.copy())):
            blocked()
    key = root, sid
    revision = termlib.operator_revision(root, sid)
    try:
        with acquire_flock(termlib.input_lock(root, sid), timeout_s=0):
            with termlib._input_state_lock:
                if key in _active or key in _sockets:
                    blocked()
                _active[key] = project
    except FileSafetyError:
        blocked()
    acquired = False
    try:
        if views and (sid in views.legacy or views.rooms.get(sid) is not room):
            blocked()
        if not hub:
            blocked()
        change = hub.session_change(sid)
        acquired = change.acquire(blocking=False)
        if not acquired:
            blocked("Terminal session is changing")
        notify(room, True)
        yield revision
    finally:
        with termlib._input_state_lock:
            _active.pop(key, None)
            if acquired:
                change.release()
                notify(room, False)
