"""The server's own network check.

Once a minute the server opens a TCP connection to each address of the
setting ``agent.network_check_hosts`` (2 seconds each). The network is down
when none answers on two checks in a row; it is up again at the first check
one answers. The setting ``agent.network_check`` off: no connection is made
and the network is never said to be down.

Its answer is one fact for the whole server — since when it has failed — and
stall.reason turns it into «no network» on each running agent's tab; the
page shows one band for all of them. A screen's own error line («Unable to
connect…», «Reconnecting…») is only shown as the evidence, never the test.

The same on Linux, macOS and Windows (a plain socket).
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from pathlib import Path
from typing import Callable

from . import ultralog

log = logging.getLogger("sp.netcheck")

INTERVAL_S = 60.0
TIMEOUT_S = 2.0
#: Checks in a row with no address answering before the network is said to be down.
DOWN_AFTER = 2

_state_lock = threading.Lock()
_failed_in_row = 0
_down_since: float | None = None
_checked_at: float | None = None
_gen = 0


def hosts_of(text: str) -> list[tuple[str, int]]:
    out = []
    for part in str(text or "").split(","):
        host, _, port = part.strip().rpartition(":")
        if host and port.isdigit():
            out.append((host.strip("[]"), int(port)))
    return out


def reachable(
    hosts: list[tuple[str, int]],
    connect: Callable[..., object] = socket.create_connection,
    *,
    should_continue: Callable[[], bool] | None = None,
) -> bool | None:
    """Try each address in turn. Returns ``None`` if ``should_continue`` becomes
    false before an attempt (aborting without dialing any remaining address)."""
    for host, port in hosts:
        if should_continue is not None and not should_continue():
            return None
        try:
            conn = connect((host, port), timeout=TIMEOUT_S)
        except OSError:
            continue
        close = getattr(conn, "close", None)
        if callable(close):
            close()
        return True
    return False


def record(ok: bool, now: float | None = None, *, expected_gen: int | None = None) -> None:
    """One check's result. Ignored if ``reset()`` ran since ``expected_gen``."""
    global _failed_in_row, _down_since, _checked_at
    now = time.time() if now is None else now
    with _state_lock:
        if expected_gen is not None and _gen != expected_gen:
            return
        _checked_at = now
        if ok:
            _failed_in_row, _down_since = 0, None
            return
        _failed_in_row += 1
        if _failed_in_row == 1:
            _first_failed[0] = now
        if _failed_in_row >= DOWN_AFTER and _down_since is None:
            _down_since = _first_failed[0]


_first_failed: list[float] = [0.0]


def down_since() -> float | None:
    """When the network went down, or None while it is up (or not checked)."""
    with _state_lock:
        return _down_since


def status() -> dict[str, object]:
    with _state_lock:
        return {"down_since": _down_since, "checked_at": _checked_at}


def reset() -> None:
    """Tests, root switches, and a switched-off check: the network is not said to be down."""
    global _failed_in_row, _down_since, _checked_at, _gen
    with _state_lock:
        _gen += 1
        _failed_in_row, _down_since, _checked_at = 0, None, None


def _settings(data_root: Path) -> tuple[bool, list[tuple[str, int]]]:
    from . import app_settings
    values = app_settings.load(data_root)
    return bool(values.get("agent.network_check", True)), hosts_of(str(values.get("agent.network_check_hosts") or ""))


@ultralog.measured("loop", "network_check")
def step(
    current_root: Callable[[], Path | None],
    *,
    connect: Callable[..., object] = socket.create_connection,
) -> bool | None:
    """Run one network check against whichever data root is currently active.

    Takes a getter owned by the server (never a fixed startup path): after
    ``swap_data_root`` the next step reads the new root's setting, and a
    ``reset()`` mid-connect discards the stale probe result.
    """
    with _state_lock:
        gen = _gen
    root = current_root()
    if root is None:
        reset()
        return None
    on, hosts = _settings(root)
    if not on or not hosts:
        reset()
        return None
    def still_active() -> bool:
        with _state_lock:
            if _gen != gen:
                return False
        if current_root() != root:
            return False
        still_on, still_hosts = _settings(root)
        return still_on and bool(still_hosts)

    ok = reachable(hosts, connect=connect, should_continue=still_active)
    # Re-check active root, setting and generation before writing back so an
    # in-flight probe from an earlier root or disabled check never records.
    if ok is None or not still_active():
        return None
    record(ok, expected_gen=gen)
    return ok


def loop(
    current_root: Callable[[], Path | None],
    stop: threading.Event,
    *,
    connect: Callable[..., object] = socket.create_connection,
    interval_s: float = INTERVAL_S,
) -> None:
    """The server's thread: one check per interval against the active data root."""
    while not stop.is_set():
        try:
            step(current_root, connect=connect)
        except Exception:  # noqa: BLE001 — a failed check must not stop the server
            log.exception("network check failed to run")
        stop.wait(interval_s)
