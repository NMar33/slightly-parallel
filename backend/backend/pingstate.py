"""The keep-alive enrollment and delivery state shared by the scheduler and hooks."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import secrets
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    from . import hookshared as shared
except ImportError:  # capture loads this module by file path
    _spec = importlib.util.spec_from_file_location("sp_hookshared_for_ping", Path(__file__).with_name("hookshared.py"))
    assert _spec is not None and _spec.loader is not None
    shared = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(shared)

DIRECTORY = ".ping"
HEADER_SUFFIX = shared.CHAT_PING_SUFFIX
WINDOW_SECONDS = 120
DEFAULT_INTERVAL_MINUTES = 55
INTERVAL_MINIMUM = 1
QUIET_HOURS_DEFAULT = ""
_CLOCK = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
_QUIET_HOURS = re.compile(rf"{_CLOCK}-{_CLOCK}")
_LOCK_TIMEOUT_S = 2
_PROMPT_RE = re.compile(r"\[SP ping\] ([0-9a-f]{32}) Reply with one word\.")
AGENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
COMMAND_RE = re.compile(
    r"(?<![\w#])#ping(?![\w-])(?:[ \t]+([A-Za-z0-9][A-Za-z0-9_.-]{0,79})(?![\w.-])"
    r"(?:[ \t]+(off)(?![\w-]))?)?",
    re.IGNORECASE,
)
# A same-line word token after the tag is still an explicit target when
# the ASCII argument parser could not read it. Another command and closing
# markup delimit a bare tag. The whitespace here excludes line separators.
TARGET_TAIL_RE = re.compile(r"[^\S\n\r\v\f\x1c-\x1e\x85\u2028\u2029]+(?!#|</)\S*\w")


def interval_minutes(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("ping.interval_minutes must be a number")
    try:
        minutes = int(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError("ping.interval_minutes must be a finite number") from exc
    if minutes < INTERVAL_MINIMUM:
        raise ValueError(f"ping.interval_minutes must be >= {INTERVAL_MINIMUM}")
    return minutes


def quiet_hours(value: Any) -> str:
    if not isinstance(value, str) or len(value.strip()) > 200 or "\n" in value:
        raise ValueError("ping.quiet_hours must be one line of text, at most 200 characters")
    text = value.strip()
    if text and not _QUIET_HOURS.fullmatch(text):
        raise ValueError("ping.quiet_hours must use HH:MM-HH:MM")
    return text


def settings(root: Path) -> tuple[int, str]:
    """The standalone hook reads the same saved values and schema as the server."""
    minutes, hours = DEFAULT_INTERVAL_MINUTES, QUIET_HOURS_DEFAULT
    try:
        stored = json.loads((root / "settings.json").read_text(encoding="utf-8")).get("ping")
    except (OSError, ValueError, AttributeError):
        return minutes, hours
    if isinstance(stored, dict):
        try:
            minutes = interval_minutes(stored.get("interval_minutes", minutes))
        except ValueError:
            pass
        try:
            hours = quiet_hours(stored.get("quiet_hours", hours))
        except ValueError:
            pass
    return minutes, hours


def read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("invalid keep-alive state")
    return value


def state_path(root: Path, agent: str) -> Path:
    if AGENT_RE.fullmatch(agent) is None:
        raise ValueError("invalid keep-alive agent id")
    return root / DIRECTORY / f"{agent}.json"


def _write(path: Path, value: dict[str, Any]) -> None:
    fd, name = tempfile.mkstemp(prefix=".ping-", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
        shared.replace_file(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def edit(path: Path, *, timeout: float = _LOCK_TIMEOUT_S) -> Iterator[dict[str, Any]]:
    """Read and replace one agent's state under a strict cross-process lock."""
    with shared.locked(path, timeout_s=timeout) as held:
        if not held:
            raise TimeoutError("keep-alive state is busy")
        state = read(path)
        before = dict(state)
        yield state
        if state != before:
            _write(path, state)


def enroll(root: Path, agent: str, *, enabled: bool | None) -> bool:
    """Set keep-alive, or flip it atomically when no state was requested."""
    path = state_path(root, agent)
    path.parent.mkdir(exist_ok=True)
    with edit(path) as state:
        if enabled is None:
            enabled = state.get("enabled") is not True
        state["enabled"] = enabled
        if not enabled:
            state.pop("draft_wait", None)
        return enabled



def _matches(state: dict[str, Any], nonce: str, terminal: str, now: float) -> bool:
    sent, expires = state.get("sent_at"), state.get("expires_at")
    return (
        state.get("nonce") == nonce and state.get("terminal") == terminal
        and isinstance(sent, (int, float)) and isinstance(expires, (int, float))
        and sent <= now < expires
    )


def reservation_live(state: dict[str, Any], nonce: str, terminal: str, now: float, *, margin: float) -> bool:
    return (state.get("enabled") is True and _matches(state, nonce, terminal, now)
            and state["expires_at"] - now >= margin)


def has_pending(root: Path, agent: str, terminal: str, prompt: str) -> bool:
    """True when ``prompt`` matches an active keep-alive reservation for
    ``(agent, terminal)`` without consuming the nonce."""
    match = _PROMPT_RE.fullmatch(prompt)
    if match is None or not terminal:
        return False
    path = state_path(root, agent)
    if not path.is_file():
        return False
    return _matches(read(path), match.group(1), terminal, shared.now_epoch())


def take(root: Path, agent: str, terminal: str, prompt: str) -> bool:
    """Consume a terminal prompt only for its intended chat, pane and window."""
    match = _PROMPT_RE.fullmatch(prompt)
    if match is None or not terminal:
        return False
    path = state_path(root, agent)
    if not path.is_file():
        return False
    with edit(path) as state:
        if not _matches(state, match.group(1), terminal, shared.now_epoch()):
            return False
        state.pop("nonce")
        return True


def envelope() -> tuple[str, str]:
    nonce = secrets.token_hex(16)
    return nonce, f"[SP ping] {nonce} Reply with one word."


_RESERVATION_FIELDS = ("nonce", "terminal", "sent_at", "expires_at")


def reserve(path: Path, nonce: str, terminal: str, now: float, interval: int) -> dict[str, Any] | None:
    """Record the exact prompt before paste and return the previous reservation."""
    with edit(path) as state:
        if not due(state, now, interval):
            return None
        previous = {key: state[key] for key in _RESERVATION_FIELDS if key in state}
        state.pop("draft_wait", None)
        state.update(nonce=nonce, terminal=terminal, sent_at=now, expires_at=now + WINDOW_SECONDS)
        return previous


def release(path: Path, nonce: str, previous: dict[str, Any]) -> None:
    """Roll back a reservation after a confirmed refusal before terminal input."""
    with edit(path) as state:
        if state.get("nonce") == nonce:
            for key in _RESERVATION_FIELDS:
                state.pop(key, None)
            state.update(previous)


def record_draft_wait(path: Path, terminal: str, ended: float, now: float, interval: int) -> None:
    """Keep the first observation for this due ping, without reserving a send."""
    with edit(path, timeout=0) as state:
        if due(state, now, interval):
            wait = state.get("draft_wait")
            if not isinstance(wait, dict) or (wait.get("terminal"), wait.get("ended")) != (terminal, ended):
                state["draft_wait"] = {"terminal": terminal, "ended": ended, "since": now}


def due(state: dict[str, Any], now: float, interval: int) -> bool:
    sent = state.get("sent_at")
    wait = max(interval, WINDOW_SECONDS) if state.get("nonce") else interval
    return state.get("enabled") is True and (sent is None or now - float(sent) >= wait)
