"""The title row's timer and alarm in the terminal window (tk_79327ab4).

The session-timer place in the title row switches between four modes:
«Авто» (the health counter, as before), «Таймер» (a countdown),
«Будильник» (a clock time) and «Помодоро» (the health settings' pomodoro).
Which mode a window shows and whether a call sounds are window
preferences; the server keeps only what must outlive a window: the timer
and the alarm, in ``timer/reminders.json`` beside break.json, so a running
one survives a restart of the window and of the server. A timer and an
alarm only remind; they never touch work time. (``timer/modes.json`` is
the smart timer's: each project's auto/manual/remind mode. Not this.)

- ``timer`` — ``end`` (ms since the epoch, or null when stopped), ``min``
  (the length last set) and ``label``;
- ``alarm`` — ``at`` ("HH:MM"), ``on``, ``next`` (the moment it calls, ms,
  worked out by the window when it was switched on) and ``label``.

Only absolute moments are stored: the window works out what is left from
them, so a laptop that slept, a window reopened or a server restarted all
find an expired timer at once. The server does not call anything itself.

A change names what it saw (``seen``: the timer's ``end``, the alarm's
``next``). Several windows answer the same call; when the stored moment is
no longer the one seen, the change is not applied and the answer says so
(``applied: false``) with the state as it is — so «+5» in a window that did
not hear of an «OK» elsewhere cannot start a stopped timer again.

Read and written like break.json: through the smart timer's ``_read``
(a file that is there and cannot be read raises DamagedFile, 409, and is
never overwritten), under its lock, with an atomic write.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .file_safety import atomic_write

FILE = "reminders.json"
LABEL_MAX = 80
#: The timer's length before one is set, in minutes; the window's TIMER_DEFAULT_MIN.
DEFAULT_MIN = 20
MAX_MIN = 1440
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
#: What ``seen`` may name: the moment each part's answer depends on.
SEEN = {"timer": "end", "alarm": "next"}


def default() -> dict[str, Any]:
    return {
        "timer": {"end": None, "min": DEFAULT_MIN, "label": ""},
        "alarm": {"at": "", "on": False, "next": None, "label": ""},
    }


def _moment(v: Any) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        return None
    return int(v)


def _label(v: Any) -> str:
    return v.strip()[:LABEL_MAX] if isinstance(v, str) else ""


def clean(raw: Any) -> dict[str, Any]:
    """Whatever was stored, made whole: a missing or wrong field takes its default."""
    out = default()
    if not isinstance(raw, dict):
        return out
    t = raw.get("timer") if isinstance(raw.get("timer"), dict) else {}
    m = t.get("min")
    out["timer"] = {
        "end": _moment(t.get("end")),
        "min": int(m) if isinstance(m, (int, float)) and not isinstance(m, bool) and 1 <= m <= MAX_MIN else DEFAULT_MIN,
        "label": _label(t.get("label")),
    }
    a = raw.get("alarm") if isinstance(raw.get("alarm"), dict) else {}
    at = a.get("at") if isinstance(a.get("at"), str) and _HHMM.match(a.get("at") or "") else ""
    out["alarm"] = {
        "at": at, "on": a.get("on") is True and bool(at),
        "next": _moment(a.get("next")), "label": _label(a.get("label")),
    }
    if not out["alarm"]["on"]:
        out["alarm"]["next"] = None
    return out


def _is_moment_or_null(v: Any) -> bool:
    return v is None or _moment(v) is not None


def _check(patch: Any) -> None:
    """A change that names a field with a wrong value is refused (422 by the route), not quietly dropped."""
    if not isinstance(patch, dict):
        raise ValueError("the body must be an object")
    unknown = set(patch) - {"timer", "alarm", "seen"}
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    for part in ("timer", "alarm", "seen"):
        if part in patch and not isinstance(patch[part], dict):
            raise ValueError(f"{part} must be an object")
    t = patch.get("timer") or {}
    if "end" in t and not _is_moment_or_null(t["end"]):
        raise ValueError("timer.end must be a moment in ms or null")
    if "min" in t and (isinstance(t["min"], bool) or not isinstance(t["min"], (int, float)) or not 1 <= t["min"] <= MAX_MIN):
        raise ValueError(f"timer.min must be 1 to {MAX_MIN}")
    a = patch.get("alarm") or {}
    if "at" in a and not (isinstance(a["at"], str) and (a["at"] == "" or _HHMM.match(a["at"]))):
        raise ValueError("alarm.at must be HH:MM")
    if "on" in a and not isinstance(a["on"], bool):
        raise ValueError("alarm.on must be true or false")
    if "next" in a and not _is_moment_or_null(a["next"]):
        raise ValueError("alarm.next must be a moment in ms or null")
    for part in (t, a):
        if "label" in part and not isinstance(part["label"], str):
            raise ValueError("label must be text")
    seen = patch.get("seen") or {}
    if set(seen) - set(SEEN):
        raise ValueError("seen may name only timer and alarm")
    for part, v in seen.items():
        if not _is_moment_or_null(v):
            raise ValueError(f"seen.{part} must be the {SEEN[part]} moment in ms or null")


def read(timer: Any) -> dict[str, Any]:
    """The stored timer and alarm; the default when there is no file."""
    with timer._lock:
        return clean(timer._read(FILE))


def change(timer: Any, patch: Any) -> dict[str, Any]:
    """Apply a partial change (fields of ``timer`` and ``alarm``) when what
    it saw (``seen``) is still so, and write the whole state; returns it
    with ``applied``. The file is read again first, so a file that cannot
    be read is never written over."""
    _check(patch)
    with timer._lock:
        cur = clean(timer._read(FILE))
        seen = patch.get("seen") or {}
        if any(cur[part][SEEN[part]] != _moment(v) for part, v in seen.items()):
            return {**cur, "applied": False}
        out = clean({part: {**cur[part], **patch.get(part, {})} for part in ("timer", "alarm")})
        timer.folder.mkdir(parents=True, exist_ok=True)
        atomic_write(timer.folder / FILE, json.dumps(out, indent=1))
        return {**out, "applied": True}
