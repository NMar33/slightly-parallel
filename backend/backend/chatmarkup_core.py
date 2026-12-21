"""Shared chat markup parser, settings loader, lock, and pre-turn reminder core.

Standard library only and no relative imports: ``scripts/hooks/capture.py``
loads this file directly by path via ``_backend_module("chatmarkup_core")``,
while the backend imports it as ``backend.chatmarkup_core``.

All disk mutations inside ``<chat_folder>/memory/`` serialize under
``hookshared.locked(chat_folder / "memory" / "state")``. Pure reads never create
directories, lockfiles, or state files on disk (audit rule P10).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence


def _load_sibling(mod_key: str, filename: str) -> Any:
    for mod_name in (f"backend.{mod_key}", f"sp_{mod_key}"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            return mod
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(f"sp_{mod_key}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"sp_{mod_key}"] = mod
    spec.loader.exec_module(mod)
    return mod


shared = _load_sibling("hookshared", "hookshared.py")
frontmatter = _load_sibling("frontmatter", "frontmatter.py")
spquotes = _load_sibling("spquotes", "spquotes.py")

SETTINGS_FILENAME = "settings.json"
MEMORY_DIRNAME = "memory"
MARKUP_FILENAME = "markup.json"
TOPICS_FILENAME = "topics.json"
FRAGMENTS_FILENAME = "fragments.json"
REMINDER_STATE_FILENAME = "reminder_state.json"
PENDING_WRITE_FILENAME = ".pending_write.json"
LOCK_STEM = "state"

# (key, label, description, type, default, unit, minimum, maximum)
MEMORY_SETTING_DEFINITIONS: tuple[tuple[str, str, str, str, Any, str, int | float | None, int | float | None], ...] = (
    (
        "memory.enabled",
        "Enable chat markup and reminders",
        "Parse #u/#m/#a micro-markup on completed turns and attach [SP Memory] reminders on natural turns.",
        "bool",
        False,
        "",
        None,
        None,
    ),
    (
        "memory.grace_turns",
        "Initial grace turns",
        "Completed turns in a new chat before [SP Memory] reminders start.",
        "int",
        4,
        "turns",
        0,
        50,
    ),
    (
        "memory.unmarked_turns_limit",
        "Unmarked turns reminder threshold",
        "Remind the agent when this many completed turns lack #u/#a micro-markup.",
        "int",
        5,
        "turns",
        1,
        100,
    ),
    (
        "memory.unfragmented_turns_limit",
        "Unfragmented turns reminder threshold",
        "Remind the agent when this many completed turns are outside fragments and not skipped.",
        "int",
        8,
        "turns",
        1,
        200,
    ),
    (
        "memory.unfragmented_chars_limit",
        "Unfragmented characters reminder threshold",
        "Remind the agent when unfragmented dialogue reaches this many characters.",
        "int",
        20000,
        "chars",
        1000,
        500000,
    ),
    (
        "memory.reminder_cooldown_turns",
        "Reminder cooldown",
        "Turns to wait before repeating the same [SP Memory] reminder.",
        "int",
        10,
        "turns",
        1,
        100,
    ),
    (
        "memory.log_pct",
        "Fragment log relative limit",
        "Maximum fragment log length as a percentage of the fragment's dialogue characters (clamped to min/max).",
        "int",
        5,
        "%",
        1,
        50,
    ),
    (
        "memory.log_min_chars",
        "Fragment log minimum allowance",
        "Minimum character limit allowed for a fragment's dry factual log.",
        "int",
        250,
        "chars",
        50,
        2000,
    ),
    (
        "memory.log_max_chars",
        "Fragment log maximum allowance",
        "Maximum character limit allowed for a fragment's dry factual log.",
        "int",
        1000,
        "chars",
        250,
        10000,
    ),
    (
        "memory.markup_window_turns",
        "Micro-markup ratio window",
        "Number of recent substantive marked messages used to check highlight percentage corridors.",
        "int",
        5,
        "messages",
        2,
        50,
    ),
    (
        "memory.markup_min_chars",
        "Minimum message length for ratio check",
        "Messages shorter than this many characters are excluded from percentage corridor checks.",
        "int",
        200,
        "chars",
        50,
        5000,
    ),
    (
        "memory.user_pct_min",
        "User highlight corridor minimum",
        "Recommended minimum percentage of user message text highlighted in #u.",
        "int",
        20,
        "%",
        0,
        100,
    ),
    (
        "memory.user_pct_max",
        "User highlight corridor maximum",
        "Recommended maximum percentage of user message text highlighted in #u.",
        "int",
        80,
        "%",
        1,
        100,
    ),
    (
        "memory.agent_pct_min",
        "Agent highlight corridor minimum",
        "Recommended minimum percentage of agent reply text highlighted in #a.",
        "int",
        10,
        "%",
        0,
        100,
    ),
    (
        "memory.agent_pct_max",
        "Agent highlight corridor maximum",
        "Recommended maximum percentage of agent reply text highlighted in #a.",
        "int",
        40,
        "%",
        1,
        100,
    ),
    (
        "memory.msg_pct_min",
        "Inter-agent message corridor minimum",
        "Recommended minimum percentage of incoming agent message text highlighted in #m.",
        "int",
        10,
        "%",
        0,
        100,
    ),
    (
        "memory.msg_pct_max",
        "Inter-agent message corridor maximum",
        "Recommended maximum percentage of incoming agent message text highlighted in #m.",
        "int",
        50,
        "%",
        1,
        100,
    ),
    (
        "memory.compact_budget",
        "Compaction memory budget",
        "Default token budget used by memory_context on compact and handover.",
        "int",
        15000,
        "tokens",
        1500,
        200000,
    ),
    (
        "memory.compact_focus_count",
        "Compaction focus message count",
        "Default number of recent dialogue units boosted on compact and handover.",
        "int",
        35,
        "messages",
        1,
        500,
    ),
    (
        "memory.compact_focus_boost",
        "Compaction focus boost",
        "Default score boost applied to recent dialogue units on compact and handover.",
        "float",
        1.5,
        "",
        0.0,
        10.0,
    ),
    (
        "memory.telemetry.enabled",
        "Memory read telemetry",
        "Record operational memory_context read, expand, and bypass events (contains zero chat text).",
        "bool",
        True,
        "",
        None,
        None,
    ),
    (
        "memory.telemetry.reads_retention_days",
        "Keep memory telemetry events for",
        "Retention horizon in days for operational memory_reads.jsonl events.",
        "int",
        365,
        "days",
        1,
        3650,
    ),
    (
        "memory.telemetry.replay_snapshots",
        "Save textless Offline Replay snapshots",
        "Save compact numeric feature snapshots (.json.gz, zero chat text, excluded from backups) for Offline Replay.",
        "bool",
        True,
        "",
        None,
        None,
    ),
    (
        "memory.telemetry.replay_retention_days",
        "Keep Offline Replay snapshots for",
        "Retention horizon in days for textless memory_replay snapshots.",
        "int",
        90,
        "days",
        1,
        3650,
    ),
    (
        "memory.weight_calibration_hints",
        "Weight calibration hints",
        "Show an [SP Memory] hint when a model over-assigns weight 4 without invalidations or zeroes most turns (15-turn cooldown).",
        "bool",
        False,
        "",
        None,
        None,
    ),
    (
        "memory.experiment.enabled",
        "Memory online experiment",
        "Enable the deterministic 3-arm online memory parameter experiment configured in settings.json.",
        "bool",
        False,
        "",
        None,
        None,
    ),
    (
        "memory.experiment.freeze",
        "Freeze memory experiment",
        "Temporarily freeze experiment arm overrides and serve default memory parameters.",
        "bool",
        False,
        "",
        None,
        None,
    ),
    (
        "memory.experiment.max_chats",
        "Memory experiment reader limit",
        "Maximum unique reader chats enrolled in an active memory experiment.",
        "int",
        50,
        "chats",
        1,
        5000,
    ),
)

DEFAULT_MEMORY_SETTINGS: dict[str, Any] = {
    key: default for key, _label, _desc, _typ, default, _unit, _lo, _hi in MEMORY_SETTING_DEFINITIONS
}

MEMORY_SETTING_BOUNDS: dict[str, tuple[str, Any, int | float | None, int | float | None]] = {
    key: (typ, default, lo, hi)
    for key, _label, _desc, typ, default, _unit, lo, hi in MEMORY_SETTING_DEFINITIONS
}
_SETTING_BOUNDS = MEMORY_SETTING_BOUNDS

MEMORY_MIN_MAX_PAIRS: tuple[tuple[str, str], ...] = (
    ("memory.log_min_chars", "memory.log_max_chars"),
    ("memory.user_pct_min", "memory.user_pct_max"),
    ("memory.agent_pct_min", "memory.agent_pct_max"),
    ("memory.msg_pct_min", "memory.msg_pct_max"),
)
_MIN_MAX_PAIRS = MEMORY_MIN_MAX_PAIRS

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_CMD_LINE_RE = re.compile(r"^[ \t]*#([uam])\(([^()\r\n]*)\)[ \t]*$")
_WEIGHT_TOKEN_RE = re.compile(r"^(?:([<>])?([0-4])|([0-4])([<>])?)$")
_MSG_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,79}$")
_INT_RE = re.compile(r"^[0-9]{1,9}$")
_NATURAL_ID_RE = re.compile(r"([0-9]+)")
_PARA_GAP_RE = re.compile(r"\n[ \t]*\n+")

MAX_REMINDER_ACTIVE_FRAGMENTS = 8
MAX_REMINDER_LOG_PREVIEW_CHARS = 80
MAX_REMINDER_HINT_CHARS = 1200

_EXCLUDED_RATIO_TAG_RE = re.compile(r"(?<![\w#])#(?:important(?:-(?:agent|task|message))?|vision)(?![\w-])", re.IGNORECASE)
_OPERATOR_TAG_DETECT_RE = re.compile(
    r"(?<![\w#])#(important(?:-message)?|vision|decision|rule|problem(?!\s+solved\b))(?![\w-])",
    re.IGNORECASE,
)
_, _PASTE_TAG_RE = shared.pasted_content_patterns(exact_name=False)


def _coerce_setting(key: str, raw: Any) -> Any:
    typ, _default, lo, hi = _SETTING_BOUNDS[key]
    if typ == "bool":
        if isinstance(raw, bool):
            return raw
        raise ValueError(f"{key} must be a boolean")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{key} must be a number")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError(f"{key} must be finite")
    if typ == "float":
        fval = float(raw)
        if lo is not None and fval < float(lo):
            raise ValueError(f"{key} must be >= {lo}")
        if hi is not None and fval > float(hi):
            raise ValueError(f"{key} must be <= {hi}")
        return fval
    try:
        val = int(raw)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{key} is out of integer range") from exc
    if lo is not None and val < lo:
        raise ValueError(f"{key} must be >= {lo}")
    if hi is not None and val > hi:
        raise ValueError(f"{key} must be <= {hi}")
    return val


_MF_CACHE: Any = None
_CS_CACHE: Any = None


def _load_membership_fold() -> Any:
    global _MF_CACHE
    if _MF_CACHE is not None:
        return _MF_CACHE
    for mod_name in ("backend.membership_fold", "sp_membership_fold"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            _MF_CACHE = mod
            return mod
    path = Path(__file__).with_name("membership_fold.py")
    spec = importlib.util.spec_from_file_location("sp_membership_fold", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sp_membership_fold"] = mod
    spec.loader.exec_module(mod)
    _MF_CACHE = mod
    return mod


def _load_chatstore() -> Any:
    global _CS_CACHE
    if _CS_CACHE is not None:
        return _CS_CACHE
    for mod_name in ("backend.chatstore", "sp_chatstore"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            _CS_CACHE = mod
            return mod
    path = Path(__file__).with_name("chatstore.py")
    spec = importlib.util.spec_from_file_location("sp_chatstore", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sp_chatstore"] = mod
    spec.loader.exec_module(mod)
    _CS_CACHE = mod
    return mod


def _resolve_home_project_strict(
    data_root: Path, fallback_project: str, agent_id: str, *, ledger: Any = None,
) -> tuple[str, bool]:
    """Resolve ``agent_id``'s home project from ``agent_memberships.csv`` (P10-pure, stdlib-only).

    Returns ``(home_project, had_error)`` where ``had_error`` is ``True`` when
    reading ``agent_memberships.csv`` or scanning chat folders failed with an
    I/O, encoding, or parse error.
    """
    clean_fallback = (fallback_project or "").strip()
    aid = (agent_id or "").strip()
    if not aid:
        return clean_fallback, False
    had_error = False
    cs = _load_chatstore()
    codes: set[str] = {name for name in cs.folder_names(str(data_root / cs.PROJECTS)) if not name.startswith(".")}
    origins: list[str] = []
    try:
        for _proj_name, folder in cs.folders_of(data_root, aid, has="meta.json"):
            m_proj = str(cs.project_of(folder) or "").strip()
            if m_proj and m_proj not in origins:
                origins.append(m_proj)
    except OSError:
        had_error = True
    if clean_fallback:
        codes.add(clean_fallback)
        if not origins:
            origins.append(clean_fallback)
    try:
        mf = _load_membership_fold()
        ledger_path = Path(mf.path(data_root))
        if ledger_path.is_symlink() and not ledger_path.exists():
            had_error = True
        else:
            if ledger is None:
                rows, cut = mf.read(ledger_path)
            else:
                rows, cut = ledger.rows, ledger.cut
                had_error = had_error or ledger.unreadable
            agent_rows = [r for r in rows if str(r.get("agent_id") or "").strip() == aid]
            if agent_rows or origins:
                folded = mf.fold(agent_rows, codes or None, {aid: tuple(origins) or (clean_fallback,)}, cut)
                home = folded.home(aid)
                if home:
                    return home, had_error
    except (OSError, UnicodeError, ValueError):
        had_error = True
    return (origins[0] if origins else clean_fallback), had_error


def _resolve_home_project(data_root: Path, fallback_project: str, agent_id: str) -> str:
    """Resolve ``agent_id``'s home project from ``agent_memberships.csv`` (P10-pure, stdlib-only)."""
    home, _had_error = _resolve_home_project_strict(data_root, fallback_project, agent_id)
    return home


def _unknown_memory_state(home: str = "", global_enabled: bool | None = None) -> dict[str, Any]:
    return {
        "state": "unknown",
        "enabled": False,
        "source": "error",
        "chat_mode": "inherit",
        "project_mode": "inherit",
        "global_enabled": bool(DEFAULT_MEMORY_SETTINGS["memory.enabled"]) if global_enabled is None else global_enabled,
        "project": home,
    }


def resolve_chat_memory_state(
    data_root: Path,
    *,
    project: str = "",
    agent_id: str = "",
    resolved_home: tuple[str, bool] | None = None,
) -> dict[str, Any]:
    """Single source of truth for 3-level chat memory activation (``chats -> projects -> memory.enabled``).

    Reads ``<data_root>/settings.json`` strictly via ``hookshared.strict_settings_sections``
    (P10-pure, zero writes) and resolves:
    - ``state``: ``"on"`` | ``"off"`` | ``"unknown"`` (any config read/parse/schema error returns ``"unknown"``)
    - ``enabled``: effective boolean (``state == "on"``)
    - ``source``: ``"chat"`` | ``"project"`` | ``"global"`` | ``"default"`` | ``"error"``
    - ``chat_mode``: ``"inherit"`` | ``"on"`` | ``"off"``
    - ``project_mode``: ``"inherit"`` | ``"on"`` | ``"off"``
    - ``global_enabled``: boolean ``memory.enabled``
    - ``project``: resolved home project code for this chat (or ``project`` when ``agent_id`` is omitted)
    """
    root = Path(data_root)
    clean_project = (project or "").strip()
    aid = (agent_id or "").strip()

    top_doc_holder: list[dict[str, Any]] = []

    def _read_doc(path: Path) -> Any:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(doc, dict):
            top_doc_holder.append(doc)
        return doc

    res = shared.strict_settings_sections(
        root,
        ("memory", "projects", "chats"),
        lock_held=False,
        read_json=_read_doc,
    )
    if not res.known:
        return _unknown_memory_state(clean_project)

    global_enabled = bool(DEFAULT_MEMORY_SETTINGS["memory.enabled"])
    if not res.present:
        if aid:
            home, home_err = resolved_home or _resolve_home_project_strict(root, clean_project, aid)
            if home_err:
                return _unknown_memory_state(home, global_enabled)
        else:
            home = clean_project
        return {
            "state": "off",
            "enabled": False,
            "source": "default",
            "chat_mode": "inherit",
            "project_mode": "inherit",
            "global_enabled": global_enabled,
            "project": home,
        }

    stored = top_doc_holder[0] if top_doc_holder else {}
    mem_sec = res.sections.get("memory") or {}
    projects_sec = res.sections.get("projects") or {}
    chats_sec = res.sections.get("chats") or {}

    global_set = False
    if "enabled" in mem_sec and mem_sec["enabled"] is not None:
        if not isinstance(mem_sec["enabled"], bool):
            return _unknown_memory_state(clean_project)
        global_enabled = mem_sec["enabled"]
        global_set = True
    if "memory.enabled" in stored and stored["memory.enabled"] is not None:
        if not isinstance(stored["memory.enabled"], bool):
            return _unknown_memory_state(clean_project)
        if not global_set:
            global_enabled = stored["memory.enabled"]
            global_set = True

    chat_choice: bool | None = None
    if aid and aid in chats_sec:
        chat_entry = chats_sec[aid]
        if not isinstance(chat_entry, dict):
            return _unknown_memory_state(clean_project, global_enabled)
        if "memory" in chat_entry and chat_entry["memory"] is not None:
            if not isinstance(chat_entry["memory"], bool):
                return _unknown_memory_state(clean_project, global_enabled)
            chat_choice = chat_entry["memory"]

    if aid:
        home, home_err = resolved_home or _resolve_home_project_strict(root, clean_project, aid)
    else:
        home, home_err = clean_project, False

    if home_err and chat_choice is None:
        return _unknown_memory_state(home, global_enabled)

    proj_choice: bool | None = None
    if home and home in projects_sec:
        proj_entry = projects_sec[home]
        if not isinstance(proj_entry, dict):
            return _unknown_memory_state(home, global_enabled)
        if "memory" in proj_entry and proj_entry["memory"] is not None:
            if not isinstance(proj_entry["memory"], bool):
                return _unknown_memory_state(home, global_enabled)
            proj_choice = proj_entry["memory"]

    if chat_choice is not None:
        enabled = chat_choice
        source = "chat"
    elif proj_choice is not None:
        enabled = proj_choice
        source = "project"
    elif global_set:
        enabled = global_enabled
        source = "global"
    else:
        enabled = global_enabled
        source = "default"

    return {
        "state": "on" if enabled else "off",
        "enabled": enabled,
        "source": source,
        "chat_mode": "inherit" if chat_choice is None else ("on" if chat_choice else "off"),
        "project_mode": "inherit" if proj_choice is None else ("on" if proj_choice else "off"),
        "global_enabled": global_enabled,
        "project": home,
    }


def resolve_project_memory_state(data_root: Path, project: str) -> dict[str, Any]:
    """Resolve project-level memory setting for ``project`` from ``settings.json`` (P10-pure)."""
    st = resolve_chat_memory_state(Path(data_root), project=project, agent_id="")
    own: bool | None = None
    if st["project_mode"] == "on":
        own = True
    elif st["project_mode"] == "off":
        own = False
    return {
        "project": (project or "").strip(),
        "own": own,
        "mode": st["project_mode"],
        "state": st["state"],
        "enabled": st["enabled"],
        "source": st["source"],
        "global_enabled": st["global_enabled"],
    }


MEMORY_GUIDE_UNAVAILABLE = "Chat memory guide unavailable. Check prompts/contract/59-chat-memory.md."


@lru_cache(maxsize=1)
def _read_memory_guide(path: Path) -> str:
    """Share one successful read across a hook invocation. Hooks cannot import PyYAML."""
    text = path.read_text(encoding="utf-8-sig")
    body = frontmatter.body_of(text)
    if frontmatter.end_of(text) < 0 or not body.strip():
        raise ValueError("missing memory contract header or body")
    return body


def memory_markup_guide() -> str:
    """Leave failed reads uncached so the next natural turn can retry."""
    try:
        return _read_memory_guide(Path(__file__).resolve().parents[2] / "prompts" / "contract" / "59-chat-memory.md")
    except (OSError, ValueError):
        return ""


def memory_tag_notice(enabled: bool, *, guide: str | None = None) -> str:
    """Hook confirmation notice emitted when the operator types ``#memory`` or ``#memory-off``."""
    if enabled:
        if guide is None:
            guide = memory_markup_guide() or MEMORY_GUIDE_UNAVAILABLE
        return "[slightly-parallel] #memory — chat memory is now ON for this chat.\n" + guide
    return (
        "[slightly-parallel] #memory-off — chat memory is now OFF for this chat. "
        "This chat's memory is hidden from all agents, including this chat. "
        "The data stays on disk and the operator can still view it on Slightly Parallel pages. "
        "The operator can restore agent access with #memory. "
        "Stop emitting #u/#m/#a micro-markup and do not call chat_mark."
    )


def load_memory_settings(data_root: Path) -> dict[str, Any]:
    """Load ``memory.*`` settings from ``<data_root>/settings.json`` with safe fallback."""
    out = dict(DEFAULT_MEMORY_SETTINGS)
    path = Path(data_root) / SETTINGS_FILENAME
    stored = read_json_dict(path)
    if not stored:
        return out
    candidates: dict[str, Any] = {}

    def _collect_nested(prefix: str, obj: dict[str, Any]) -> None:
        for k, v in obj.items():
            full = f"{prefix}.{k}"
            if full in _SETTING_BOUNDS:
                candidates[full] = v
            elif isinstance(v, dict):
                _collect_nested(full, v)

    mem_sec = stored.get("memory")
    if isinstance(mem_sec, dict):
        _collect_nested("memory", mem_sec)
    for k, v in stored.items():
        if k in _SETTING_BOUNDS:
            candidates[k] = v
    for key, raw in candidates.items():
        try:
            out[key] = _coerce_setting(key, raw)
        except ValueError:
            out[key] = DEFAULT_MEMORY_SETTINGS[key]
    for lo_key, hi_key in _MIN_MAX_PAIRS:
        if out[lo_key] > out[hi_key]:
            out[lo_key] = DEFAULT_MEMORY_SETTINGS[lo_key]
            out[hi_key] = DEFAULT_MEMORY_SETTINGS[hi_key]
    return out


MAX_QUESTION_TAIL_CHARS = 600
READ_RETRY_DELAY_S = 0.01
_READ_RETRY_DELAY_S = READ_RETRY_DELAY_S


class MemoryStorageError(RuntimeError):
    """Raised on write paths when an existing memory JSON file is corrupt or unreadable."""


def read_json_strict(path: Path) -> dict[str, Any]:
    """Read a JSON object for a read-modify-write cycle.

    Returns ``{}`` ONLY when the file does not exist (``FileNotFoundError``).
    Raises ``MemoryStorageError`` if an existing file cannot be read or is not a JSON object,
    so a transient read error or damaged file is never overwritten with empty history.
    """
    p = Path(path)
    last_err: Exception | None = None
    for attempt in (0, 1):
        try:
            raw = p.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError) as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(_READ_RETRY_DELAY_S)
                continue
            raise MemoryStorageError(f"cannot read {p.name}: {exc}") from exc
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(_READ_RETRY_DELAY_S)
                continue
            raise MemoryStorageError(f"corrupt JSON in {p.name}: {exc}") from exc
        if not isinstance(parsed, dict):
            if attempt == 0:
                time.sleep(_READ_RETRY_DELAY_S)
                continue
            raise MemoryStorageError(f"expected JSON object in {p.name}, got {type(parsed).__name__}")
        return parsed
    raise MemoryStorageError(f"cannot read {p.name}: {last_err}")


def read_json_dict(path: Path) -> dict[str, Any]:
    """Read a JSON object without creating directories or lockfiles (P10-safe, UTF-8 BOM tolerant).

    Best-effort reader for read-only views and ``settings.json``; write paths must call ``read_json_strict``.
    """
    try:
        return read_json_strict(path)
    except MemoryStorageError:
        return {}


def _validate_str_list_field(obj: dict[str, Any], field: str, where: str) -> None:
    if field not in obj:
        return
    val = obj[field]
    if not isinstance(val, list) or any(not isinstance(x, str) or not x.strip() for x in val):
        raise MemoryStorageError(f"{where}.{field} must be a list of non-empty strings")


def validate_memory_store_doc_strict(doc: Any, *, label: str, is_fragments: bool) -> dict[str, Any]:
    """Strictly validate ``topics.json`` / ``fragments.json`` structure (P17: explicit null is never absence)."""
    if not isinstance(doc, dict):
        raise MemoryStorageError(f"{label} must be a JSON object")
    if not doc:
        return doc
    if "seq" in doc:
        raw_seq = doc["seq"]
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 0:
            raise MemoryStorageError(f"{label} has invalid 'seq' field")
    if "tx_id" in doc:
        raw_tx = doc["tx_id"]
        if not isinstance(raw_tx, str) or not raw_tx.strip():
            raise MemoryStorageError(f"{label} has invalid 'tx_id' field")
    if "items" not in doc or not isinstance(doc["items"], list):
        raise MemoryStorageError(f"{label} must contain an 'items' list")
    for idx, item in enumerate(doc["items"]):
        where = f"{label} items[{idx}]"
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not str(item["id"]).strip():
            raise MemoryStorageError(f"{where} must be an object with string 'id'")
        _validate_str_list_field(item, "tasks", where)
        _validate_str_list_field(item, "cores", where)
        for str_key in ("created_at", "updated_at"):
            if str_key in item and item[str_key] is not None and not isinstance(item[str_key], str):
                raise MemoryStorageError(f"{where}.{str_key} must be a string")
        if is_fragments:
            tp_val = item.get("topic")
            if not isinstance(tp_val, str) or not tp_val.strip():
                raise MemoryStorageError(f"{where} must specify a non-empty string 'topic'")
            if "turns" not in item:
                raise MemoryStorageError(f"{where} must specify a 'turns' list")
            t_list = item["turns"]
            if not isinstance(t_list, list) or any(isinstance(x, bool) or not isinstance(x, int) or x < 1 for x in t_list):
                raise MemoryStorageError(f"{where}.turns must be a list of positive integers")
            for exp_key in ("tasks_explicit", "cores_explicit"):
                if exp_key in item and not isinstance(item[exp_key], bool):
                    raise MemoryStorageError(f"{where}.{exp_key} must be a boolean")
            if "importance" in item:
                raw_imp = item["importance"]
                if isinstance(raw_imp, bool) or not isinstance(raw_imp, int):
                    raise MemoryStorageError(f"{where}.importance must be an integer")
            if "weight_override" in item and item["weight_override"] is not None:
                raw_wo = item["weight_override"]
                if isinstance(raw_wo, bool) or not isinstance(raw_wo, int):
                    raise MemoryStorageError(f"{where}.weight_override must be an integer or null")
            for str_key in ("log", "git_sha"):
                if str_key in item and item[str_key] is not None and not isinstance(item[str_key], str):
                    raise MemoryStorageError(f"{where}.{str_key} must be a string")
            if "accepted_at_ns" in item and item["accepted_at_ns"] is not None:
                raw_ans = item["accepted_at_ns"]
                if isinstance(raw_ans, bool) or not isinstance(raw_ans, int):
                    raise MemoryStorageError(f"{where}.accepted_at_ns must be an integer")
            if "work" in item and item["work"] is not None:
                w_obj = item["work"]
                if not isinstance(w_obj, dict):
                    raise MemoryStorageError(f"{where}.work must be an object or null")
                extra_w = sorted(set(w_obj) - {"desc", "where", "findings"})
                if extra_w:
                    raise MemoryStorageError(f"{where}.work has unexpected key(s): {', '.join(extra_w)}")
                w_desc = w_obj.get("desc")
                if not isinstance(w_desc, str) or not w_desc.strip() or len(w_desc.strip()) > 200:
                    raise MemoryStorageError(f"{where}.work.desc must be a non-empty string (<= 200 chars)")
                for w_list_key in ("where", "findings"):
                    if w_list_key in w_obj and w_obj[w_list_key] is not None:
                        wl = w_obj[w_list_key]
                        if not isinstance(wl, list) or any(not isinstance(x, str) for x in wl):
                            raise MemoryStorageError(f"{where}.work.{w_list_key} must be a list of strings")
            _validate_str_list_field(item, "invalidates", where)
            if "revoked_invalidations" in item:
                revs = item["revoked_invalidations"]
                if not isinstance(revs, list):
                    raise MemoryStorageError(f"{where}.revoked_invalidations must be a list")
                for r_idx, rev in enumerate(revs):
                    ok_rev = (isinstance(rev, str) and bool(rev.strip())) or (
                        isinstance(rev, dict) and isinstance(rev.get("target"), str) and bool(rev["target"].strip())
                    )
                    if not ok_rev:
                        raise MemoryStorageError(f"{where}.revoked_invalidations[{r_idx}] must name a non-empty target")
            if "invalidation_edges" in item:
                edges = item["invalidation_edges"]
                if not isinstance(edges, list):
                    raise MemoryStorageError(f"{where}.invalidation_edges must be a list")
                for e_idx, ed in enumerate(edges):
                    ewhere = f"{where}.invalidation_edges[{e_idx}]"
                    if not isinstance(ed, dict) or not isinstance(ed.get("target"), str) or not ed["target"].strip():
                        raise MemoryStorageError(f"{ewhere} must be an object with non-empty string 'target'")
                    for efield in ("tasks_at_accept", "raw_tasks_at_accept", "direct_cores_at_accept"):
                        _validate_str_list_field(ed, efield, ewhere)
                    for bfield in ("same_chat", "via_inheritance"):
                        if bfield in ed and not isinstance(ed[bfield], bool):
                            raise MemoryStorageError(f"{ewhere}.{bfield} must be a boolean")
                    if "accepted_at_ns" in ed and ed["accepted_at_ns"] is not None:
                        e_ans = ed["accepted_at_ns"]
                        if isinstance(e_ans, bool) or not isinstance(e_ans, int):
                            raise MemoryStorageError(f"{ewhere}.accepted_at_ns must be an integer")
                    if "target_snapshot_by_scope" in ed and ed["target_snapshot_by_scope"] is not None:
                        snaps_obj = ed["target_snapshot_by_scope"]
                        if not isinstance(snaps_obj, dict):
                            raise MemoryStorageError(f"{ewhere}.target_snapshot_by_scope must be an object")
                        for sk, sv in snaps_obj.items():
                            if not isinstance(sk, str) or not isinstance(sv, dict):
                                raise MemoryStorageError(f"{ewhere}.target_snapshot_by_scope[{sk!r}] must be an object")
                            for snap_k in ("w_frag", "f_at_inv", "d_before_inv"):
                                if snap_k in sv and sv[snap_k] is not None:
                                    if isinstance(sv[snap_k], bool) or not isinstance(sv[snap_k], int):
                                        raise MemoryStorageError(f"{ewhere}.target_snapshot_by_scope[{sk!r}].{snap_k} must be an integer")
    if is_fragments:
        if "skipped_turns" in doc:
            st = doc["skipped_turns"]
            if not isinstance(st, list) or any(isinstance(x, bool) or not isinstance(x, int) or x < 1 for x in st):
                raise MemoryStorageError(f"{label} 'skipped_turns' must be a list of positive integers")
        if "receipts" in doc and not isinstance(doc["receipts"], dict):
            raise MemoryStorageError(f"{label} 'receipts' must be an object")
    return doc


def validate_memory_pair_strict(
    t_doc: Any,
    f_doc: Any,
    *,
    label: str,
    outer_tx_id: Any = None,
    has_outer_tx_id: bool = False,
    require_both_present: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate individual schemas AND cross-document consistency of ``(topics_doc, frags_doc)``."""
    v_t = validate_memory_store_doc_strict(t_doc, label=f"{label}:topics", is_fragments=False)
    v_f = validate_memory_store_doc_strict(f_doc, label=f"{label}:fragments", is_fragments=True)
    if require_both_present and (not v_t or not v_f):
        raise MemoryStorageError(f"{label} must contain non-empty 'topics' and 'fragments' objects")

    t_has_tx = "tx_id" in v_t
    f_has_tx = "tx_id" in v_f
    if has_outer_tx_id:
        if not isinstance(outer_tx_id, str) or not outer_tx_id.strip():
            raise MemoryStorageError(f"{label} has invalid outer 'tx_id'")
        p_tx = outer_tx_id.strip()
        if not t_has_tx or not f_has_tx or v_t["tx_id"].strip() != p_tx or v_f["tx_id"].strip() != p_tx:
            raise MemoryStorageError(
                f"{label} requires both nested documents to carry 'tx_id' equal to outer 'tx_id'"
            )
    else:
        if t_has_tx != f_has_tx:
            raise MemoryStorageError(f"{label} has mismatched 'tx_id' presence across topics and fragments")
        if t_has_tx and v_t["tx_id"].strip() != v_f["tx_id"].strip():
            raise MemoryStorageError(f"{label} has mismatched 'tx_id' across topics and fragments")

    if bool(v_t) != bool(v_f) and (v_t.get("items") or v_f.get("items")):
        raise MemoryStorageError(f"{label} has missing partner document for non-empty items")

    t_ids = {str(x["id"]).strip() for x in (v_t.get("items") or [])}
    for fr in v_f.get("items") or []:
        if str(fr["topic"]).strip() not in t_ids:
            raise MemoryStorageError(
                f"{label} fragment {fr['id']} references missing topic {fr['topic']}"
            )
    return dict(v_t), dict(v_f)


def read_pending_memory_pair_strict(pending_path: Path) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    """Strictly read and validate ``.pending_write.json`` if present on disk."""
    if not pending_path.exists():
        return None
    pending = read_json_strict(pending_path)
    if not pending:
        if not pending_path.exists():
            return None
        raise MemoryStorageError(f"{pending_path} must contain 'topics' and 'fragments' objects")
    has_outer = "tx_id" in pending
    outer_tx = pending.get("tx_id")
    v_t, v_f = validate_memory_pair_strict(
        pending.get("topics"),
        pending.get("fragments"),
        label=str(pending_path),
        outer_tx_id=outer_tx,
        has_outer_tx_id=has_outer,
        require_both_present=True,
    )
    resolved_tx = str(outer_tx or v_t.get("tx_id") or v_f.get("tx_id") or "").strip()
    return v_t, v_f, resolved_tx


def memory_pair_consistent(t_doc: Any, f_doc: Any) -> bool:
    """Pure boolean check sharing the exact schema and ``tx_id`` rules of ``validate_memory_pair_strict``."""
    try:
        validate_memory_pair_strict(t_doc, f_doc, label="memory")
        return True
    except MemoryStorageError:
        return False


def pending_memory_pair_consistent(pending: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Pure validation of a ``.pending_write.json`` dict; returns ``(topics, fragments)`` or ``None``."""
    if not isinstance(pending, dict) or not pending:
        return None
    try:
        return validate_memory_pair_strict(
            pending.get("topics"),
            pending.get("fragments"),
            label="pending",
            outer_tx_id=pending.get("tx_id"),
            has_outer_tx_id=("tx_id" in pending),
            require_both_present=True,
        )
    except MemoryStorageError:
        return None


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write ``data`` to ``path`` (caller holds ``memory_lock``)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fresh = not p.exists()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{p.stem}-", suffix=".tmp", dir=str(p.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        shared.replace_file(tmp, p)
        if fresh:
            shared.sync_directory(p.parent)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def memory_lock(chat_folder: Path, timeout_s: float | None = None) -> Iterator[bool]:
    """Hold ``hookshared.locked(chat_folder / 'memory' / 'state')``."""
    mem_dir = Path(chat_folder) / MEMORY_DIRNAME
    mem_dir.mkdir(parents=True, exist_ok=True)
    wait = shared.HOOK_LOCK_TIMEOUT_S if timeout_s is None else timeout_s
    with shared.locked(mem_dir / LOCK_STEM, timeout_s=wait) as held:
        yield bool(held)


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def snap_to_words(text: str, start: int, end: int, bound_start: int = 0, bound_end: int | None = None) -> tuple[int, int]:
    """Expand ``[start, end)`` outward to whole word boundaries within ``[bound_start, bound_end)``."""
    limit = len(text) if bound_end is None else min(len(text), bound_end)
    lo = max(0, min(bound_start, limit))
    s = max(lo, min(start, limit))
    e = max(s, min(end, limit))
    if s == e:
        return s, e
    while s > lo and s < limit and _is_word_char(text[s - 1]) and _is_word_char(text[s]):
        s -= 1
    while e < limit and e > lo and _is_word_char(text[e - 1]) and _is_word_char(text[e]):
        e += 1
    return s, e


def extract_paragraphs(text: str) -> list[tuple[int, int]]:
    """1-based paragraphs as 0-based ``(start, end)`` slices in ``text`` separated by blank lines outside code fences."""
    if not text or not text.strip():
        return []
    lines = text.split("\n")
    in_fence = False
    fence_char = ""
    fence_len = 0

    spans: list[tuple[int, int]] = []
    para_start: int | None = None
    para_end: int = 0
    offset = 0

    def flush_para() -> None:
        nonlocal para_start, para_end
        if para_start is not None:
            s, e = para_start, para_end
            while s < e and text[s] in " \t\r\n":
                s += 1
            while e > s and text[e - 1] in " \t\r\n":
                e -= 1
            if s < e:
                spans.append((s, e))
            para_start = None

    for line in lines:
        line_start = offset
        line_end = offset + len(line)
        offset = line_end + 1  # +1 for '\n'

        m_fence = _FENCE_OPEN_RE.match(line)
        if not in_fence:
            if m_fence:
                marker, info = m_fence.group(1), m_fence.group(2)
                if marker[0] == "~" or "`" not in info:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    if para_start is None:
                        para_start = line_start
                    para_end = line_end
                    continue
            if not line.strip():
                flush_para()
            else:
                if para_start is None:
                    para_start = line_start
                para_end = line_end
        else:
            if para_start is None:
                para_start = line_start
            para_end = line_end
            if m_fence:
                marker, rest = m_fence.group(1), m_fence.group(2)
                if marker[0] == fence_char and len(marker) >= fence_len and not rest.strip():
                    in_fence = False
                    fence_char = ""
                    fence_len = 0

    flush_para()
    return spans


def union_ranges(ranges: Iterable[tuple[int, int] | list[int]]) -> list[list[int]]:
    """Sort and merge overlapping or touching ``[start, end)`` intervals."""
    cleaned = sorted((int(r[0]), int(r[1])) for r in ranges if int(r[1]) > int(r[0]))
    if not cleaned:
        return []
    merged: list[list[int]] = [[cleaned[0][0], cleaned[0][1]]]
    for s, e in cleaned[1:]:
        if s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1][1] = e
        else:
            merged.append([s, e])
    return merged


def _parse_weight_token(tok: str) -> tuple[int, str] | None:
    m = _WEIGHT_TOKEN_RE.fullmatch(tok)
    if m is None:
        return None
    g2 = m.group(2)
    if g2 is not None:
        return int(g2), m.group(1) or ""
    g3 = m.group(3)
    assert g3 is not None
    return int(g3), m.group(4) or ""


def _parse_command_line(line: str) -> dict[str, Any] | None:
    """Parse one standalone ``#u(...)`` / ``#m(...)`` / ``#a(...)`` line, or ``None`` if invalid."""
    m = _CMD_LINE_RE.fullmatch(line)
    if m is None:
        return None
    side = m.group(1)
    inner = m.group(2).strip()
    if not inner:
        return None
    parts = [p.strip() for p in inner.split(";")]
    if any(not p for p in parts):
        return None

    msg_id = ""
    idx = 0
    if side == "m" and len(parts) >= 2 and _parse_weight_token(parts[0]) is None:
        if not _MSG_ID_RE.fullmatch(parts[0]):
            return None
        msg_id = parts[0]
        idx = 1

    wt = _parse_weight_token(parts[idx])
    if wt is None:
        return None
    weight, link = wt
    sel_tokens = parts[idx + 1 :]
    if weight == 0 and sel_tokens:
        return None

    selectors: list[tuple[int, ...]] = []
    for tok in sel_tokens:
        nums_raw = [x.strip() for x in tok.split(",")]
        if len(nums_raw) not in (1, 2, 3) or any(not _INT_RE.fullmatch(x) for x in nums_raw):
            return None
        nums = tuple(int(x) for x in nums_raw)
        if len(nums) == 1 and nums[0] < 1:
            return None
        if len(nums) == 3 and nums[0] < 1:
            return None
        selectors.append(nums)

    return {
        "side": side,
        "msg_id": msg_id,
        "weight": weight,
        "link": link,
        "selectors": selectors,
        "raw": line.strip(),
    }


def _resolve_selectors(text: str, selectors: list[tuple[int, ...]]) -> list[list[int]]:
    """Resolve parsed coordinate selectors against ``text`` into 0-based ``[[start, end), ...]``."""
    if not text:
        return []
    n = len(text)
    if not selectors:
        # Whole message (trimmed of leading/trailing whitespace if non-empty).
        s, e = 0, n
        while s < e and text[s] in " \t\r\n":
            s += 1
        while e > s and text[e - 1] in " \t\r\n":
            e -= 1
        return [[s, e]] if s < e else []

    paras = extract_paragraphs(text)
    raw_ranges: list[tuple[int, int]] = []
    for sel in selectors:
        if len(sel) == 1:
            p_idx = sel[0]
            if not paras:
                continue
            # Clamp out-of-range paragraph index to last paragraph if model overcounted by 1-2,
            # only when p_idx >= 1.
            if p_idx > len(paras):
                continue
            p_start, p_end = paras[p_idx - 1]
            raw_ranges.append((p_start, p_end))
        elif len(sel) == 2:
            s1, e1 = sel
            if s1 > e1:
                s1, e1 = e1, s1
            s0 = max(0, (s1 - 1) if s1 > 0 else 0)
            e0 = min(n, e1)
            if s0 < e0:
                snapped = snap_to_words(text, s0, e0, 0, n)
                if snapped[0] < snapped[1]:
                    raw_ranges.append(snapped)
        elif len(sel) == 3:
            p_idx, s1, e1 = sel
            if not paras or p_idx > len(paras):
                continue
            p_start, p_end = paras[p_idx - 1]
            p_len = p_end - p_start
            if s1 > e1:
                s1, e1 = e1, s1
            rel_s = max(0, (s1 - 1) if s1 > 0 else 0)
            rel_e = min(p_len, e1)
            if rel_s < rel_e:
                snapped = snap_to_words(text, p_start + rel_s, p_start + rel_e, p_start, p_end)
                if snapped[0] < snapped[1]:
                    raw_ranges.append(snapped)
    return union_ranges(raw_ranges)


def _normalize_clean_lines(kept_lines: list[str], stripped_indices: set[int]) -> str:
    """Join lines remaining after stripping command lines, collapsing blank gaps created by stripping."""
    if not stripped_indices:
        return "\n".join(kept_lines).rstrip()
    # Remove leading and trailing empty lines left adjacent to stripped top/bottom markup lines,
    # and collapse runs of >1 consecutive blank lines into a single blank line where markup sat.
    # Leading horizontal indentation on the first non-blank line is preserved.
    out: list[str] = []
    blank_run = 0
    for ln in kept_lines:
        if not ln.strip():
            blank_run += 1
            if blank_run <= 1:
                out.append("")
        else:
            blank_run = 0
            out.append(ln)
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out).rstrip()


def _build_side_record(commands: list[dict[str, Any]], target_text: str, *, msg_id: str = "", at: str = "") -> dict[str, Any]:
    norm_text = (target_text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip()
    total_chars = len(norm_text.strip())
    entries: list[dict[str, Any]] = []
    saw_zero = False
    all_ranges: list[list[int]] = []
    for cmd in commands:
        w = int(cmd["weight"])
        if w == 0:
            saw_zero = True
            continue
        resolved = _resolve_selectors(norm_text, cmd["selectors"])
        entries.append({
            "weight": w,
            "link": cmd["link"],
            "ranges": resolved,
            "raw": cmd["raw"],
        })
        all_ranges.extend(resolved)
    merged = union_ranges(all_ranges)
    highlighted_chars = min(total_chars, sum(r[1] - r[0] for r in merged)) if total_chars > 0 else 0
    rec: dict[str, Any] = {
        "reviewed_empty": bool(saw_zero and not entries),
        "total_chars": total_chars,
        "highlighted_chars": highlighted_chars,
        "entries": entries,
    }
    if msg_id:
        rec["msg_id"] = msg_id
    if at:
        rec["at"] = at
    return rec


def strip_and_parse_agent_reply(
    agent_text: str,
    user_text: str = "",
    incoming_messages: list[dict[str, Any]] | None = None,
    *,
    at: str = "",
) -> dict[str, Any]:
    """Strip standalone ``#u/#m/#a`` lines outside fenced code blocks and resolve coordinates."""
    norm_agent = (agent_text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = norm_agent.split("\n")

    in_fence = False
    fence_char = ""
    fence_len = 0

    kept_lines: list[str] = []
    stripped_indices: set[int] = set()
    u_cmds: list[dict[str, Any]] = []
    a_cmds: list[dict[str, Any]] = []
    m_cmds: list[dict[str, Any]] = []

    for idx, line in enumerate(lines):
        m_fence = _FENCE_OPEN_RE.match(line)
        if not in_fence:
            if m_fence:
                marker, info = m_fence.group(1), m_fence.group(2)
                if marker[0] == "~" or "`" not in info:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    kept_lines.append(line)
                    continue
            parsed = _parse_command_line(line)
            if parsed is not None:
                stripped_indices.add(idx)
                if parsed["side"] == "u":
                    u_cmds.append(parsed)
                elif parsed["side"] == "a":
                    a_cmds.append(parsed)
                else:
                    m_cmds.append(parsed)
                continue
            kept_lines.append(line)
        else:
            if m_fence:
                marker, rest = m_fence.group(1), m_fence.group(2)
                if marker[0] == fence_char and len(marker) >= fence_len and not rest.strip():
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
            kept_lines.append(line)

    clean_agent = _normalize_clean_lines(kept_lines, stripped_indices)

    u_rec = _build_side_record(u_cmds, user_text, at=at) if u_cmds else None
    a_rec = _build_side_record(a_cmds, clean_agent, at=at) if a_cmds else None

    valid_incoming = [item for item in (incoming_messages or []) if isinstance(item, dict)]
    msg_lookup: dict[str, str] = {}
    for item in valid_incoming:
        mid = str(item.get("id") or item.get("msg_id") or "").strip()
        mtxt = str(item.get("text") or "")
        if mid:
            msg_lookup[mid] = mtxt

    sole_msg_id = ""
    sole_msg_text = ""
    if len(valid_incoming) == 1:
        sole_msg_id = str(valid_incoming[0].get("id") or valid_incoming[0].get("msg_id") or "").strip()
        sole_msg_text = str(valid_incoming[0].get("text") or "")

    m_grouped: dict[str, list[dict[str, Any]]] = {}
    for cmd in m_cmds:
        mid = str(cmd["msg_id"] or "").strip()
        if not mid:
            # Resolve unlabelled #m(...) ONLY when there is strictly 1 incoming message.
            # With 0 or 2+ incoming messages, never guess the source message.
            if len(valid_incoming) != 1 or not (sole_msg_id or sole_msg_text):
                continue
            mid = sole_msg_id
        elif incoming_messages is not None and mid not in msg_lookup:
            continue
        m_grouped.setdefault(mid, []).append(cmd)

    m_records: list[dict[str, Any]] = []
    for mid, cmds in m_grouped.items():
        mtxt = msg_lookup.get(mid, sole_msg_text if (not mid and len(valid_incoming) == 1) else "")
        rec = _build_side_record(cmds, mtxt, msg_id=mid, at=at)
        if "msg_id" not in rec:
            rec["msg_id"] = mid
        m_records.append(rec)

    return {
        "clean_agent_text": clean_agent,
        "u": u_rec,
        "a": a_rec,
        "m": m_records,
        "has_u": u_rec is not None,
        "has_a": a_rec is not None,
    }


def record_turn_markup(
    chat_folder: Path,
    turn: int,
    user_text: str,
    agent_text: str,
    incoming_messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse ``agent_text`` and atomically persist any ``#u/#m/#a`` records into ``memory/markup.json``."""
    stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    parsed = strip_and_parse_agent_reply(agent_text, user_text, incoming_messages, at=stamp)
    if not parsed["has_u"] and not parsed["has_a"] and not parsed["m"]:
        return parsed

    folder = Path(chat_folder)
    markup_path = folder / MEMORY_DIRNAME / MARKUP_FILENAME
    with memory_lock(folder) as held:
        if not held:
            raise TimeoutError(f"could not lock memory state in {folder.name}")
        doc = read_json_strict(markup_path)
        by_turn = doc.get("by_turn")
        if not isinstance(by_turn, dict):
            by_turn = {}
        turn_entry: dict[str, Any] = {}
        existing = by_turn.get(str(turn))
        if isinstance(existing, dict):
            turn_entry.update(existing)
        if parsed["u"] is not None:
            turn_entry["u"] = parsed["u"]
        if parsed["a"] is not None:
            turn_entry["a"] = parsed["a"]
        if parsed["m"]:
            turn_entry["m"] = parsed["m"]
        by_turn[str(turn)] = turn_entry
        atomic_write_json(markup_path, {"by_turn": by_turn})
    return parsed


def parse_chat_turns(chat_path: Path) -> list[dict[str, Any]]:
    """Parse ``chat.md`` work turns (excluding keep-alive pings) via ``hookshared.chat_turns``."""
    pings = shared.ping_turn_numbers(chat_path)
    return [
        {"turn": n, "at": at, "user": u, "agent": a, "session_ref": ""}
        for n, at, u, a in shared.chat_turns(chat_path, strip=False)
        if n not in pings
    ]


def _normalize_quote_spans(text_len: int, quote_spans: Sequence[Any] = ()) -> tuple[tuple[int, int], ...]:
    """Normalize SP quote spans from `(start, end)`, `.start/.end`, or `{'s','e'}` / `{'span':[s,e]}`."""
    if not quote_spans or text_len <= 0:
        return ()
    out: list[tuple[int, int]] = []
    for item in quote_spans:
        raw_s: Any = None
        raw_e: Any = None
        if isinstance(item, dict):
            span = item.get("span")
            if isinstance(span, (list, tuple)) and len(span) >= 2:
                raw_s, raw_e = span[0], span[1]
            elif "s" in item and "e" in item:
                raw_s, raw_e = item["s"], item["e"]
            elif "start" in item and "end" in item:
                raw_s, raw_e = item["start"], item["end"]
        elif isinstance(item, (list, tuple)):
            if len(item) >= 2:
                raw_s, raw_e = item[0], item[1]
        else:
            raw_s = getattr(item, "start", None)
            raw_e = getattr(item, "end", None)
        if (
            isinstance(raw_s, int)
            and not isinstance(raw_s, bool)
            and isinstance(raw_e, int)
            and not isinstance(raw_e, bool)
        ):
            lo = max(0, min(raw_s, text_len))
            hi = max(lo, min(raw_e, text_len))
            if hi > lo:
                out.append((lo, hi))
    return tuple(out)


def _operator_command_text(user_text: str, quote_spans: Sequence[Any] = ()) -> str:
    """Return ``shared.command_text`` for operator-authored text with only SP ``quote_spans`` masked.

    Never strips ``<pasted_content>``, fenced code blocks, or inline code.
    """
    if not user_text or not shared.operator_wrote(user_text):
        return ""
    spans = _normalize_quote_spans(len(user_text), quote_spans)
    return str(shared.command_text(user_text, quote_spans=spans))


def detect_operator_tags(
    user_text: str,
    quote_spans: Sequence[Any] = (),
    *,
    include_carry: bool = False,
    raw_carry: bool = False,
) -> list[str]:
    """Single canonical operator-tag reader for Task Thread and Stage 2 memory weights.

    Preserves live tags inside ``<pasted_content>`` and code blocks; masks only
    confirmed SP ``quote_spans`` via ``shared.command_text`` (``#mute`` / ``###``).
    - ``#important`` / ``#important-message`` -> ``"important"`` (excludes ``#important-agent`` / ``#important-task``)
    - ``#vision``, ``#decision``, ``#rule``, ``#problem`` (excludes ``#problem solved``)
    - ``pin``, ``carry``, ``carry-brief`` via ``shared.message_mark_kinds`` (``fork`` ignored):
      ``pin`` is always included; ``carry`` / ``carry-brief`` are added only when ``include_carry=True``
      (raw when ``raw_carry=True``, canonical ``"carry"`` otherwise).
    """
    if not user_text or not shared.operator_wrote(user_text):
        return []
    spans = _normalize_quote_spans(len(user_text), quote_spans)
    said = _operator_command_text(user_text, quote_spans=spans)
    if not said:
        return []
    found: list[str] = []
    for m in _OPERATOR_TAG_DETECT_RE.finditer(said):
        raw = m.group(1).lower()
        base = "important" if raw.startswith("important") else raw
        if base not in found:
            found.append(base)
    mark_kinds = shared.message_mark_kinds(user_text, quote_spans=spans)
    for kind in mark_kinds:
        if kind == "pin":
            if "pin" not in found:
                found.append("pin")
        elif kind in ("carry", "carry-brief") and include_carry:
            tag = kind if raw_carry else "carry"
            if tag not in found:
                found.append(tag)
    return found


def clean_dialogue_char_count(user_text: str, agent_text: str) -> int:
    """Count dialogue characters of a turn excluding pasted wrappers and #u/#m/#a lines."""
    u_clean = _PASTE_TAG_RE.sub("", user_text or "").strip()
    a_clean = strip_and_parse_agent_reply(agent_text or "")["clean_agent_text"].strip()
    return len(u_clean) + len(a_clean)


def _clip_tail_span(text: str, s: int, e: int, max_chars: int = MAX_QUESTION_TAIL_CHARS) -> tuple[int, int]:
    """Clip ``text[s:e]`` to at most ``max_chars`` from the end, snapping to a sentence or word boundary."""
    if e - s <= max_chars:
        return s, e
    win_start = e - max_chars
    window = text[win_start:e]
    # Prefer starting after a sentence boundary if one exists before the final question/prompt.
    sent_breaks = list(re.finditer(r"(?<=[.!?…])\s+|\n+", window))
    if sent_breaks:
        # Pick the earliest sentence break in the window that still leaves non-empty text.
        for m in sent_breaks:
            cand = win_start + m.end()
            if cand < e and text[cand:e].strip():
                return cand, e
    # Otherwise advance to the first whitespace boundary inside the window so we never cut mid-word.
    m_ws = re.search(r"\s+", window)
    if m_ws and win_start + m_ws.end() < e:
        return win_start + m_ws.end(), e
    return win_start, e


def extract_question_tail(clean_agent_text: str, excluded_ranges: list[list[int]] | None = None) -> str:
    """Return the trailing question/choice block of ``clean_agent_text`` (bounded to ``MAX_QUESTION_TAIL_CHARS``)
    if not already covered by ``excluded_ranges``."""
    if not clean_agent_text:
        return ""
    paras = extract_paragraphs(clean_agent_text)
    if not paras:
        return ""
    covered = union_ranges(excluded_ranges or [])

    def is_covered(s: int, e: int) -> bool:
        for cs, ce in covered:
            if cs <= s and ce >= e:
                return True
        return False

    candidates: list[tuple[int, int]] = []
    last_s, last_e = paras[-1]
    last_txt = clean_agent_text[last_s:last_e]
    if "?" in last_txt or len(paras) == 1:
        candidates.append((last_s, last_e))
        if len(paras) >= 2:
            prev_s, prev_e = paras[-2]
            prev_txt = clean_agent_text[prev_s:prev_e]
            if len(last_txt) < 300 and ("?" in prev_txt or prev_txt.rstrip().endswith(":")):
                candidates.insert(0, (prev_s, prev_e))
    else:
        # Last paragraph has no '?' (e.g. numbered options "1) А\n2) Б"): check penultimate for the question!
        prev_s, prev_e = paras[-2]
        prev_txt = clean_agent_text[prev_s:prev_e]
        if "?" in prev_txt or prev_txt.rstrip().endswith(":"):
            candidates.append((prev_s, prev_e))
            if "?" not in prev_txt and len(paras) >= 3 and len(prev_txt) < 300:
                p3_s, p3_e = paras[-3]
                if "?" in clean_agent_text[p3_s:p3_e]:
                    candidates.insert(0, (p3_s, p3_e))
            if len(last_txt) <= MAX_QUESTION_TAIL_CHARS:
                candidates.append((last_s, last_e))
        else:
            candidates.append((last_s, last_e))

    pieces: list[str] = []
    for raw_s, raw_e in candidates:
        s, e = raw_s, raw_e
        if is_covered(s, e):
            continue
        # Trim any prefix/suffix already covered by excluded_ranges.
        for cs, ce in covered:
            if cs <= s < ce < e:
                s = ce
            elif s < cs < e <= ce:
                e = cs
        while s < e and clean_agent_text[s].isspace():
            s += 1
        while e > s and clean_agent_text[e - 1].isspace():
            e -= 1
        if s >= e or is_covered(s, e):
            continue
        cs_clip, ce_clip = _clip_tail_span(clean_agent_text, s, e, MAX_QUESTION_TAIL_CHARS)
        if cs_clip < ce_clip and not is_covered(cs_clip, ce_clip):
            piece = clean_agent_text[cs_clip:ce_clip].strip()
            if piece:
                pieces.append(piece)

    joined = "\n\n".join(pieces)
    if len(joined) > MAX_QUESTION_TAIL_CHARS:
        ts, te = _clip_tail_span(joined, 0, len(joined), MAX_QUESTION_TAIL_CHARS)
        return joined[ts:te].strip()
    return joined


CALIBRATION_HINT_COOLDOWN_STEPS = 15


def store_calibration_hint(folder: Path, turn: int, hint: str) -> None:
    """Queue the server's Stop hint locally without scanning other chats on the prompt path."""
    if not hint.startswith("[SP Memory]") or not hint.strip():
        return
    with memory_lock(folder) as held:
        if not held:
            return
        path = folder / MEMORY_DIRNAME / REMINDER_STATE_FILENAME
        doc = read_json_strict(path)
        last = doc.get("last_calibration_hint_turn")
        if type(last) is int and turn - last < CALIBRATION_HINT_COOLDOWN_STEPS:
            return
        doc["calibration_hint"] = {"turn": turn, "text": hint}
        atomic_write_json(path, doc)


_TURN_INDEX_FORMAT = 1
_REMINDER_TAIL = 256 * 1024
_ANCHOR_BYTES = 256
_TURN_LINE = re.compile(rb"(?m)^## Turn ([^ \r\n]+) \xc2\xb7 ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})[^\n]*")


def _valid_headers(raw: bytes) -> Iterator[re.Match[bytes]]:
    for match in _TURN_LINE.finditer(raw.replace(b"\r", b"\n")):
        try:
            datetime.fromisoformat(match[2].decode("ascii"))
            number = match[1].decode("utf-8", "replace")
            # Use the same legacy number grammar as the full chat parser.
            if not shared._CHAT_TURN_RE.match(match[0].decode("utf-8", "replace")):
                continue
            int(number)
        except ValueError:
            continue
        yield match


def _summary_rows(folder: Path, old: Any, *, rebuild: bool) -> dict | None:
    """Reparse the last (possibly continued) turn and the newly appended bytes."""
    path = folder / "chat.md"
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        identity = [stat.st_dev, stat.st_ino]
        size = stat.st_size
        old = old if isinstance(old, dict) else {}
        offset = old.get("offset")
        rows = old.get("rows")

        def anchor(pos: int) -> str:
            stream.seek(max(0, pos - _ANCHOR_BYTES))
            return hashlib.sha256(stream.read(min(pos, _ANCHOR_BYTES))).hexdigest()

        if not (
            type(old.get("format")) is int and old["format"] == _TURN_INDEX_FORMAT
            and old.get("file") == identity and type(offset) is int and 0 <= offset <= size
            and old.get("anchor") == anchor(offset)
            and (old.get("size") != size or old.get("mtime") == stat.st_mtime_ns)
            and isinstance(rows, list) and all(
                isinstance(row, list) and len(row) == 3 and type(row[0]) is int
                and type(row[1]) is int and type(row[2]) is bool for row in rows
            )
        ):
            offset, rows = 0, []
        else:
            rows = rows.copy()
            prior_size = old.get("size")
            final_row = old.get("final")
            if (type(prior_size) is int and offset <= prior_size < size
                    and isinstance(final_row, list) and len(final_row) <= 1
                    and all(isinstance(r, list) and len(r) == 3 and type(r[0]) is int
                            and type(r[1]) is int and type(r[2]) is bool for r in final_row)
                    and old.get("end") == anchor(prior_size)):
                stream.seek(prior_size)
                first = next(_valid_headers(stream.read(128).lstrip(b"\r\n")), None)
                if first is not None and first.start() == 0:
                    offset = prior_size
                    rows.extend(final_row)
        if size - offset > _REMINDER_TAIL and not rebuild:
            return None
        stream.seek(offset)
        raw = stream.read(size - offset)
        if len(raw) != size - offset:
            return None
        headers = list(_valid_headers(raw))
        if not headers:
            return None
        last = offset + headers[-1].start()
        digest = anchor(last)
        end_digest = anchor(size)
    # Match ping_turn_numbers, which reads physical lines delimited by LF.
    pings = {
        int(m[1].decode()) for m in headers
        if (not m.start() or raw[m.start() - 1:m.start()] == b"\n")
        and m[0].endswith(shared.CHAT_PING_SUFFIX.encode())
        and (m.end() == len(raw) or raw[m.end():m.end() + 2].startswith((b"\n", b"\r\n")))
    }
    quotes = spquotes.read_quote_detections(folder)
    turns = shared.parse_chat_text(raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n"), strip=False)
    final = []
    for index, (number, _, user, agent) in enumerate(turns):
        if number in pings or not (user or agent):
            continue
        spans = spquotes.memory_spans_for_text(None, number, user, cache=quotes)
        excluded = bool(_EXCLUDED_RATIO_TAG_RE.search(_operator_command_text(user, quote_spans=spans)))
        row = [number, clean_dialogue_char_count(user, agent), excluded]
        (final if index == len(turns) - 1 else rows).append(row)
    return {"format": _TURN_INDEX_FORMAT, "file": identity, "offset": last, "anchor": digest,
            "size": size, "mtime": stat.st_mtime_ns, "rows": rows, "final": final, "end": end_digest}


def prime_reminder_cache(folder: Path) -> None:
    """Only Stop may bootstrap a large existing history. No text is cached."""
    try:
        if (folder / "chat.md").stat().st_size <= _REMINDER_TAIL:
            return
        path = folder / MEMORY_DIRNAME / REMINDER_STATE_FILENAME
        with memory_lock(folder) as held:
            if not held:
                return
            state = read_json_strict(path)
            cache = _summary_rows(folder, state.get("turn_index"), rebuild=True)
            if cache:
                atomic_write_json(path, {**state, "turn_index": cache})
    except (OSError, MemoryStorageError):
        return


def check_pre_turn_reminder(
    chat_folder: Path,
    data_root: Path,
    current_turn: int,
    *,
    operator_tagged_turns: set[int] | None = None,
    project: str = "",
    agent_id: str = "",
) -> str:
    """Return a single batched ``[SP Memory]`` reminder for a natural turn, or ``""``.

    Strictly performs read -> decide -> write under ``memory_lock(chat_folder)``;
    if the lock cannot be acquired or a state file is damaged, returns ``""`` without writing.
    """
    folder = Path(chat_folder)
    aid = (agent_id or folder.name).strip()
    proj = (project or (folder.parents[1].name if len(folder.parents) >= 2 else "")).strip()
    state = resolve_chat_memory_state(data_root, project=proj, agent_id=aid)
    if not state["enabled"]:
        return ""
    cfg = load_memory_settings(data_root)
    if current_turn <= cfg["memory.grace_turns"]:
        return ""
    mem_dir = folder / MEMORY_DIRNAME
    with memory_lock(folder) as held:
        if not held:
            return ""
        try:
            markup_doc = read_json_strict(mem_dir / MARKUP_FILENAME)
            pending_pair = read_pending_memory_pair_strict(mem_dir / PENDING_WRITE_FILENAME)
            if pending_pair is not None:
                topics_doc, frag_doc, _ = pending_pair
            else:
                topics_doc, frag_doc = validate_memory_pair_strict(
                    read_json_strict(mem_dir / TOPICS_FILENAME),
                    read_json_strict(mem_dir / FRAGMENTS_FILENAME),
                    label=str(mem_dir),
                )
            rem_state = read_json_strict(mem_dir / REMINDER_STATE_FILENAME)
        except MemoryStorageError:
            return ""

        try:
            cache = _summary_rows(folder, rem_state.get("turn_index"), rebuild=False)
            if cache is None:
                return ""
            if cache != rem_state.get("turn_index"):
                rem_state["turn_index"] = cache
                atomic_write_json(mem_dir / REMINDER_STATE_FILENAME, rem_state)
        except OSError:
            return ""
        completed = [row for row in cache["rows"] + cache["final"] if row[0] < current_turn]
        if len(completed) < cfg["memory.grace_turns"]:
            return ""
        excluded_tag_turns = set(operator_tagged_turns or set())
        excluded_tag_turns.update(n for n, _, excluded in completed if excluded)
        dialogue_chars_by_turn = {n: chars for n, chars, _ in completed}

        raw_by_turn = markup_doc.get("by_turn")
        by_turn: dict[str, Any] = raw_by_turn if isinstance(raw_by_turn, dict) else {}

        raw_frag_items = frag_doc.get("items")
        frag_items: list[Any] = raw_frag_items if isinstance(raw_frag_items, list) else []
        skipped_set: set[int] = set()
        for x in frag_doc.get("skipped_turns") or []:
            if isinstance(x, int) and not isinstance(x, bool):
                skipped_set.add(x)

        covered_turns: set[int] = set(skipped_set)
        for fr in frag_items:
            if isinstance(fr, dict):
                for tn in fr.get("turns") or []:
                    if isinstance(tn, int) and not isinstance(tn, bool):
                        covered_turns.add(tn)

        unmarked_turns: list[int] = []
        unfragmented_turns: list[int] = []
        unfragmented_chars = 0
        for tnum, _, _ in completed:
            t_mark = by_turn.get(str(tnum))
            is_marked = isinstance(t_mark, dict) and ("u" in t_mark or "a" in t_mark or bool(t_mark.get("m")))
            if not is_marked:
                unmarked_turns.append(tnum)
            if tnum not in covered_turns:
                unfragmented_turns.append(tnum)
                unfragmented_chars += dialogue_chars_by_turn[tnum]

        cooldown = int(cfg["memory.reminder_cooldown_turns"])
        raw_last_rem = rem_state.get("last_reminded_turn")
        last_rem = int(raw_last_rem) if isinstance(raw_last_rem, int) and not isinstance(raw_last_rem, bool) else 0
        raw_ratio_state = rem_state.get("last_ratio_warn_turn")
        ratio_state: dict[str, int] = {"u": 0, "a": 0, "m": 0}
        if isinstance(raw_ratio_state, dict):
            for s in ("u", "a", "m"):
                v = raw_ratio_state.get(s)
                if isinstance(v, int) and not isinstance(v, bool):
                    ratio_state[s] = v

        unmarked_due = len(unmarked_turns) >= int(cfg["memory.unmarked_turns_limit"])
        unfrag_due = (
            len(unfragmented_turns) >= int(cfg["memory.unfragmented_turns_limit"])
            or unfragmented_chars >= int(cfg["memory.unfragmented_chars_limit"])
        )
        debt_can_fire = (
            (unmarked_due or unfrag_due)
            and current_turn > last_rem
            and (last_rem == 0 or (current_turn - last_rem) >= cooldown)
        )

        win_n = int(cfg["memory.markup_window_turns"])
        min_len = int(cfg["memory.markup_min_chars"])
        corridors = {
            "u": (int(cfg["memory.user_pct_min"]), int(cfg["memory.user_pct_max"]), "#u"),
            "a": (int(cfg["memory.agent_pct_min"]), int(cfg["memory.agent_pct_max"]), "#a"),
            "m": (int(cfg["memory.msg_pct_min"]), int(cfg["memory.msg_pct_max"]), "#m"),
        }
        ratio_warnings: list[tuple[str, str]] = []
        for side, (pct_lo, pct_hi, label) in corridors.items():
            if current_turn <= ratio_state[side]:
                continue
            if ratio_state[side] != 0 and (current_turn - ratio_state[side]) < cooldown:
                continue
            samples: list[tuple[int, int]] = []
            for tnum, _, _ in reversed(completed):
                if tnum in excluded_tag_turns:
                    continue
                t_mark = by_turn.get(str(tnum))
                if not isinstance(t_mark, dict):
                    continue
                recs: list[dict[str, Any]] = []
                if side in ("u", "a") and isinstance(t_mark.get(side), dict):
                    recs.append(t_mark[side])
                elif side == "m" and isinstance(t_mark.get("m"), list):
                    recs.extend(x for x in t_mark["m"] if isinstance(x, dict))
                for rec in recs:
                    if rec.get("reviewed_empty"):
                        continue
                    tot = int(rec.get("total_chars") or 0)
                    hi = int(rec.get("highlighted_chars") or 0)
                    if tot >= min_len:
                        samples.append((hi, tot))
                        if len(samples) >= win_n:
                            break
                if len(samples) >= win_n:
                    break
            if len(samples) >= win_n:
                tot_sum = sum(tot for _hi, tot in samples)
                hi_sum = sum(hi for hi, _tot in samples)
                if tot_sum > 0:
                    pct = round(100 * hi_sum / tot_sum)
                    if pct < pct_lo or pct > pct_hi:
                        ratio_warnings.append((
                            side,
                            f"Доля выделений {label} за последние {win_n} сообщ.: {pct}% (рекомендуемый коридор {pct_lo}–{pct_hi}%).",
                        ))

        calib_hint = ""
        queued = rem_state.get("calibration_hint")
        if cfg.get("memory.weight_calibration_hints") is True and isinstance(queued, dict):
            last = rem_state.get("last_calibration_hint_turn")
            ready = type(last) is not int or current_turn - last >= CALIBRATION_HINT_COOLDOWN_STEPS
            hint = queued.get("text")
            due = queued.get("turn")
            if ready and type(due) is int and 0 < due <= current_turn and isinstance(hint, str):
                calib_hint = hint.removeprefix("[SP Memory]").strip()

        if not debt_can_fire and not ratio_warnings and not calib_hint:
            return ""

        lines_out: list[str] = ["[SP Memory]"]
        if debt_can_fire:
            if unmarked_due:
                preview = _debt_preview(unmarked_turns)
                lines_out.append(
                    f"Без микроразметки (#u / #a): {len(unmarked_turns)} ход. ({preview}). Добавляй #u(...) в начале и #a(...) в конце ответа."
                )
            if unfrag_due:
                preview = _debt_preview(unfragmented_turns)
                lines_out.append(
                    f"Вне фрагментов: {len(unfragmented_turns)} ход. · {unfragmented_chars:,} знаков ({preview}). Оформи смысловые участки пакетным вызовом MCP chat_mark.".replace(",", " ")
                )
        for _side, msg in ratio_warnings:
            lines_out.append(msg)
        if calib_hint:
            lines_out.append(calib_hint)
        lines_out.extend(_build_local_reminder_hints(topics_doc, frag_items, aid))

        new_last_rem = max(last_rem, current_turn) if debt_can_fire else last_rem
        new_ratio = dict(ratio_state)
        for side, _msg in ratio_warnings:
            new_ratio[side] = max(new_ratio[side], current_turn)
        next_rem_doc: dict[str, Any] = {
            **rem_state,
            "last_reminded_turn": new_last_rem,
            "last_ratio_warn_turn": new_ratio,
        }
        if calib_hint:
            next_rem_doc.pop("calibration_hint", None)
            next_rem_doc["last_calibration_hint_turn"] = current_turn
        atomic_write_json(
            mem_dir / REMINDER_STATE_FILENAME,
            next_rem_doc,
        )
        return "\n".join(lines_out)


def _natural_id_key(item_id: str) -> tuple[tuple[int, int | str], ...]:
    parts: list[tuple[int, int | str]] = []
    for piece in _NATURAL_ID_RE.split(item_id):
        if not piece:
            continue
        if piece.isascii() and piece.isdigit():
            parts.append((0, int(piece)))
        else:
            parts.append((1, piece))
    return tuple(parts)


def _local_target_frag_id(target: str, agent_id: str) -> str | None:
    clean = target.strip()
    if not clean:
        return None
    if "/" not in clean:
        return clean
    chat_part, _, frag_part = clean.partition("/")
    if frag_part and (not agent_id or chat_part == agent_id):
        return frag_part.strip() or None
    return None


def _locally_invalidated_ids(frag_dicts: list[dict[str, Any]], agent_id: str) -> set[str]:
    """Return local fragment IDs invalidated by an unrevoked same-chat edge."""
    invalidated: set[str] = set()
    for src in frag_dicts:
        revoked_raw: set[str] = set()
        revoked_local: set[str] = set()
        raw_rev = src.get("revoked_invalidations")
        if isinstance(raw_rev, list):
            for entry in raw_rev:
                rt = str(entry.get("target") if isinstance(entry, dict) else entry or "").strip()
                if not rt:
                    continue
                revoked_raw.add(rt)
                loc = _local_target_frag_id(rt, agent_id)
                if loc:
                    revoked_local.add(loc)

        raw_edges = src.get("invalidation_edges")
        if isinstance(raw_edges, list):
            for edge in raw_edges:
                if not isinstance(edge, dict):
                    continue
                raw_target = str(edge.get("target") or "").strip()
                if not raw_target:
                    continue
                if bool(edge.get("same_chat")):
                    local_fid = raw_target.rsplit("/", 1)[-1].strip()
                else:
                    local_fid = _local_target_frag_id(raw_target, agent_id) or ""
                if not local_fid:
                    continue
                if raw_target in revoked_raw or local_fid in revoked_local or local_fid in revoked_raw:
                    continue
                invalidated.add(local_fid)

        raw_flat = src.get("invalidates")
        if isinstance(raw_flat, list):
            for item in raw_flat:
                if not isinstance(item, str):
                    continue
                rt = item.strip()
                local_fid = _local_target_frag_id(rt, agent_id)
                if not local_fid:
                    continue
                if rt in revoked_raw or local_fid in revoked_local or local_fid in revoked_raw:
                    continue
                invalidated.add(local_fid)
    return invalidated


def _clip_reminder_log(raw_log: Any) -> str:
    one_line = " ".join(str(raw_log or "").split())
    if len(one_line) <= MAX_REMINDER_LOG_PREVIEW_CHARS:
        return one_line
    return one_line[: MAX_REMINDER_LOG_PREVIEW_CHARS - 1].rstrip() + "…"


def _build_local_reminder_hints(
    topics_doc: dict[str, Any],
    frag_items: list[Any],
    agent_id: str,
) -> list[str]:
    """Build compact local topic IDs and last ``MAX_REMINDER_ACTIVE_FRAGMENTS`` active fragments."""
    frag_dicts = [fr for fr in frag_items if isinstance(fr, dict) and str(fr.get("id") or "").strip()]
    invalidated = _locally_invalidated_ids(frag_dicts, agent_id)

    active: list[dict[str, Any]] = []
    for fr in frag_dicts:
        fid = str(fr.get("id") or "").strip()
        if fid in invalidated:
            continue
        w_ov = fr.get("weight_override")
        if isinstance(w_ov, int) and not isinstance(w_ov, bool) and w_ov == 0:
            continue
        active.append(fr)

    topic_ids: set[str] = set()
    raw_topics = topics_doc.get("items")
    if isinstance(raw_topics, list):
        for tp in raw_topics:
            if isinstance(tp, dict):
                tid = str(tp.get("id") or "").strip()
                if tid:
                    topic_ids.add(tid)
    for fr in active:
        tid = str(fr.get("topic") or "").strip()
        if tid:
            topic_ids.add(tid)

    active.sort(key=lambda fr: _natural_id_key(str(fr.get("id") or "").strip()))
    shown = active[-MAX_REMINDER_ACTIVE_FRAGMENTS:]
    omitted = max(0, len(active) - len(shown))

    hint_lines: list[str] = []
    used_chars = 0
    if topic_ids:
        sorted_topics = sorted(topic_ids, key=_natural_id_key)
        topic_line = "Топики чата: " + ", ".join(sorted_topics)
        if len(topic_line) > MAX_REMINDER_HINT_CHARS:
            topic_line = topic_line[: MAX_REMINDER_HINT_CHARS - 1].rstrip() + "…"
        hint_lines.append(topic_line)
        used_chars += len(topic_line) + 1

    if not active:
        return hint_lines

    rendered_frags: list[str] = []
    for fr in shown:
        fid = str(fr.get("id") or "").strip()
        preview = _clip_reminder_log(fr.get("log"))
        rendered_frags.append(f"  {fid}: {preview}" if preview else f"  {fid}")

    # Enforce MAX_REMINDER_HINT_CHARS while keeping the newest active fragments.
    footer_sample = f'  … ещё {len(active)} фрагментов — chat_memory(depth="log")'
    kept_rev: list[str] = []
    budget = MAX_REMINDER_HINT_CHARS - used_chars - (len(footer_sample) + 1 if omitted > 0 else 0)
    for idx, line in enumerate(reversed(rendered_frags)):
        needed = len(line) + 1
        reserve_footer = 0 if omitted > 0 else len(footer_sample) + 1
        has_older = idx < len(rendered_frags) - 1
        if kept_rev and needed + (reserve_footer if has_older else 0) > budget:
            omitted += len(rendered_frags) - idx
            break
        kept_rev.append(line)
        budget -= needed

    hint_lines.extend(reversed(kept_rev))
    if omitted > 0:
        hint_lines.append(f'  … ещё {omitted} фрагментов — chat_memory(depth="log")')
    return hint_lines


TURN_RANGES_LIMIT = 16


def _format_turn_span(turns: list[int], page: int = 1) -> dict[str, Any]:
    """Page runs rather than individual turns, including exact outstanding debt."""
    nums = sorted(set(turns))
    offset = (page - 1) * TURN_RANGES_LIMIT
    ranges: list[str] = []
    runs = remaining = 0
    start = 0
    for i, n in enumerate(nums):
        if i + 1 < len(nums) and nums[i + 1] == n + 1:
            continue
        if offset <= runs < offset + TURN_RANGES_LIMIT:
            ranges.append(str(n) if start == i else f"{nums[start]}-{n}")
        elif runs >= offset + TURN_RANGES_LIMIT:
            remaining += i - start + 1
        runs += 1
        start = i + 1
    result: dict[str, Any] = {"ranges": ranges, "count": len(nums)}
    if remaining:
        result.update(remaining_ranges=runs - offset - TURN_RANGES_LIMIT,
                      remaining_turns=remaining, next_turn_page=page + 1)
    return result


def _debt_preview(turns: list[int]) -> str:
    span = _format_turn_span(turns)
    preview = "ходы " + ", ".join(span["ranges"])
    if "next_turn_page" in span:
        preview += (f" и ещё {span['remaining_ranges']} диапазонов, {span['remaining_turns']} ходов"
                    " — заново с chat_memory(turn_page=1), затем next_turn_page")
    return preview
