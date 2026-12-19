"""Read-only keep-alive status for the operator's cards."""

from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import app_settings, msgdeliver, pingstate, tablink, termlib
from .hookshared import epoch_of

_MINUTE_SECONDS = 60


def _next_check(quiet_hours: str, earliest: float) -> float:
    """First time outside quiet hours with the sender's required lead time."""
    def quiet(at: float) -> bool:
        return msgdeliver._quiet_at(quiet_hours, datetime.fromtimestamp(at))

    # Quiet-hour settings use local minute boundaries. Work on the epoch
    # timeline so skipped or repeated minutes at DST changes are respected.
    while quiet(earliest) or quiet(earliest + msgdeliver._PING_SUBMIT_MARGIN_S - 0.000001):
        earliest = (math.floor(earliest / _MINUTE_SECONDS) + 1) * _MINUTE_SECONDS
    return earliest


def _status(root: Path, agent: str, state: dict[str, Any], now: float, seconds: int,
            quiet_hours: str, terminals: dict[str, dict[str, Any]],
            crumbs: Callable[[], list[dict[str, Any]]]) -> dict[str, str | None]:
    meta = tablink.chat_meta(root, agent) or {}
    tool = meta.get("tool")
    sid = str(meta.get("terminal") or "")
    pane = terminals.get(sid, {})
    program = str(pane.get("fg") or "").split("/")[-1].lstrip("-")
    if (tool not in msgdeliver.TOOLS or not program or program in termlib.SHELLS
            or pane.get("dead") or not re.fullmatch(r"t[0-9a-f]{8}", sid)):
        return {"state": "unavailable", "next_at": None}
    if meta.get("helper"):
        return {"state": "unavailable", "next_at": None}
    if tool == "codex" and not meta.get("prompt_hook"):
        return {"state": "waiting_input", "next_at": None}
    pid = str(pane.get("pid") or "")
    screen_linked = tablink.linked_by_mark(meta) or tablink.linked_by_turn(meta)
    unproved = (
        not pid.isdecimal()
        or bool(tablink.occupant_why(root, agent, int(pid), crumbs, tid=sid)
                if screen_linked else msgdeliver.occupant_why(root, agent, int(pid), crumbs()))
    )
    if unproved:
        kind = "waiting_input" if tool == "codex" else "unavailable"
        return {"state": kind, "next_at": None}
    ended = epoch_of(meta.get("last_answer_at", meta.get("last_active")))
    if not meta.get("message_count") or ended is None or meta.get("pending_turn") is not None:
        return {"state": "waiting_idle", "next_at": None}
    wait = max(seconds, pingstate.WINDOW_SECONDS) if state.get("nonce") else seconds
    sent = state.get("sent_at")
    earliest = max(now, ended + seconds, float(sent) + wait if sent is not None else now)
    next_at = _next_check(quiet_hours, earliest)
    kind = "quiet_hours" if next_at > earliest else "scheduled" if next_at > now else "eligible"
    wait = state.get("draft_wait")
    if kind == "eligible" and isinstance(wait, dict) and (wait.get("terminal"), wait.get("ended")) == (sid, ended):
        since = wait.get("since")
        if isinstance(since, (int, float)) and since <= now:
            return {"state": "waiting_draft", "next_at": None, "terminal_id": sid,
                    "waiting_since": datetime.fromtimestamp(since).astimezone().isoformat()}
    return {"state": kind, "next_at": datetime.fromtimestamp(next_at).astimezone().isoformat()}


def statuses(root: Path, *, now: datetime | None = None) -> dict[str, dict[str, str | None]]:
    """Return enrolled chats' status and an estimate, without probing input or updating state."""
    states = {}
    out: dict[str, dict[str, str | None]] = {}
    for path in (root / pingstate.DIRECTORY).glob("*.json"):
        if not pingstate.AGENT_RE.fullmatch(path.stem):
            continue
        try:
            state = pingstate.read(path)
        except (OSError, ValueError):
            out[path.stem] = {"state": "unknown", "next_at": None, "enrollment": "unknown"}
            continue
        if state.get("enabled") is True:
            states[path.stem] = state
    if not states:
        return out

    tmux_ids = {str(row.get("id")) for row in termlib.rows(root) if row.get("backend") == "tmux"}
    terminals = {sid: pane for sid, pane in termlib.tmux_panes(root).items() if sid in tmux_ids} if tmux_ids else {}
    settings = app_settings.load(root)
    seconds = int(settings["ping.interval_minutes"]) * _MINUTE_SECONDS
    timestamp = (now if now is not None else datetime.now()).timestamp()
    # The breadcrumbs are read once per call, on the first chat that needs
    # them, instead of once per enrolled chat.
    read: list[list[dict[str, Any]]] = []

    def crumbs() -> list[dict[str, Any]]:
        if not read:
            read.append(msgdeliver.process_breadcrumbs(root))
        return read[0]

    with tablink.using_mark_snapshot(root, panes=terminals):
        for agent, state in states.items():
            try:
                out[agent] = _status(root, agent, state, timestamp, seconds, settings["ping.quiet_hours"], terminals, crumbs)
            except (OSError, ValueError, TypeError, OverflowError):
                out[agent] = {"state": "unknown", "next_at": None}
    return out
