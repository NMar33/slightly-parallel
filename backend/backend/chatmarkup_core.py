"""Shared chat markup parser, settings loader, lock, and pre-turn reminder core.

Standard library only and no relative imports: ``scripts/hooks/capture.py``
loads this file directly by path via ``_backend_module("chatmarkup_core")``,
while the backend imports it as ``backend.chatmarkup_core``.

All disk mutations inside ``<chat_folder>/memory/`` serialize under
``hookshared.locked(chat_folder / "memory" / "state")``. Pure reads never create
directories, lockfiles, or state files on disk (audit rule P10).
"""

from __future__ import annotations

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
MEMORY_SETTING_DEFINITIONS: tuple[tuple[str, str, str, str, Any, str, int | None, int | None], ...] = (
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
)

DEFAULT_MEMORY_SETTINGS: dict[str, Any] = {
    key: default for key, _label, _desc, _typ, default, _unit, _lo, _hi in MEMORY_SETTING_DEFINITIONS
}

MEMORY_SETTING_BOUNDS: dict[str, tuple[str, Any, int | None, int | None]] = {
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
_PARA_GAP_RE = re.compile(r"\n[ \t]*\n+")

_EXCLUDED_RATIO_TAG_RE = re.compile(r"(?<![\w#])#(?:important(?:-(?:agent|task|message))?|vision)(?![\w-])", re.IGNORECASE)
_OPERATOR_TAG_DETECT_RE = re.compile(
    r"(?<![\w#])#(important(?:-(?:agent|task|message))?|vision|decision|rule|problem|pin)(?![\w-])",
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


def _resolve_home_project(data_root: Path, fallback_project: str, agent_id: str) -> str:
    """Resolve ``agent_id``'s home project from ``agent_memberships.csv`` (P10-pure, stdlib-only)."""
    clean_fallback = (fallback_project or "").strip()
    aid = (agent_id or "").strip()
    if not aid:
        return clean_fallback
    cs = _load_chatstore()
    codes: set[str] = {name for name in cs.folder_names(str(data_root / cs.PROJECTS)) if not name.startswith(".")}
    origins: list[str] = []
    try:
        for _proj_name, folder in cs.folders_of(data_root, aid, has="meta.json"):
            m_proj = str(cs.project_of(folder) or "").strip()
            if m_proj and m_proj not in origins:
                origins.append(m_proj)
    except OSError:
        pass
    if clean_fallback:
        codes.add(clean_fallback)
        if not origins:
            origins.append(clean_fallback)
    try:
        mf = _load_membership_fold()
        rows, cut = mf.read(mf.path(data_root))
        agent_rows = [r for r in rows if str(r.get("agent_id") or "").strip() == aid]
        if agent_rows or origins:
            folded = mf.fold(agent_rows, codes or None, {aid: tuple(origins) or (clean_fallback,)}, cut)
            home = folded.home(aid)
            if home:
                return home
    except (OSError, ValueError):
        pass
    return origins[0] if origins else clean_fallback


def resolve_chat_memory_state(
    data_root: Path,
    *,
    project: str = "",
    agent_id: str = "",
) -> dict[str, Any]:
    """Single source of truth for 3-level chat memory activation (``chats -> projects -> memory.enabled``).

    Reads ``<data_root>/settings.json`` once (P10-pure, zero writes) and resolves:
    - ``enabled``: effective boolean
    - ``source``: ``"chat"`` | ``"project"`` | ``"global"``
    - ``chat_mode``: ``"inherit"`` | ``"on"`` | ``"off"``
    - ``project_mode``: ``"inherit"`` | ``"on"`` | ``"off"``
    - ``global_enabled``: boolean ``memory.enabled``
    - ``project``: resolved home project code for this chat (or ``project`` when ``agent_id`` is omitted)
    """
    root = Path(data_root)
    home = _resolve_home_project(root, project, agent_id) if agent_id else (project or "").strip()
    stored = read_json_dict(root / SETTINGS_FILENAME)

    global_enabled = bool(DEFAULT_MEMORY_SETTINGS["memory.enabled"])
    mem_sec = stored.get("memory")
    if isinstance(mem_sec, dict) and isinstance(mem_sec.get("enabled"), bool):
        global_enabled = mem_sec["enabled"]
    elif isinstance(stored.get("memory.enabled"), bool):
        global_enabled = stored["memory.enabled"]

    proj_choice: bool | None = None
    if home:
        projects_sec = stored.get("projects")
        if isinstance(projects_sec, dict):
            proj_entry = projects_sec.get(home)
            if isinstance(proj_entry, dict) and isinstance(proj_entry.get("memory"), bool):
                proj_choice = proj_entry["memory"]

    chat_choice: bool | None = None
    aid = (agent_id or "").strip()
    if aid:
        chats_sec = stored.get("chats")
        if isinstance(chats_sec, dict):
            chat_entry = chats_sec.get(aid)
            if isinstance(chat_entry, dict) and isinstance(chat_entry.get("memory"), bool):
                chat_choice = chat_entry["memory"]

    if chat_choice is not None:
        enabled = chat_choice
        source = "chat"
    elif proj_choice is not None:
        enabled = proj_choice
        source = "project"
    else:
        enabled = global_enabled
        source = "global"

    return {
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
        "enabled": st["enabled"],
        "source": st["source"],
        "global_enabled": st["global_enabled"],
    }


def memory_tag_notice(enabled: bool) -> str:
    """Hook confirmation notice emitted when the operator types ``#memory`` or ``#memory-off``."""
    if enabled:
        return (
            "[slightly-parallel] #memory — chat memory is now ON for this chat. "
            "Emit standalone micro-markup lines outside code blocks: #u(<weight>; <coords>) at the top of your reply "
            "(and #m(...) when inter-agent messages arrived) and #a(<weight>; <coords>) at the end (weights 0–4; "
            "< links back, > links forward). Group settled stretches of turns into immutable fragments with MCP tool "
            "chat_mark {mark: [{topic, turns, importance, log, tasks?, cores?, work?}], skipped_turns?}."
        )
    return (
        "[slightly-parallel] #memory-off — chat memory is now OFF for this chat. "
        "Existing topics and fragments stay readable; stop emitting #u/#m/#a micro-markup and do not call chat_mark."
    )


def load_memory_settings(data_root: Path) -> dict[str, Any]:
    """Load ``memory.*`` settings from ``<data_root>/settings.json`` with safe fallback."""
    out = dict(DEFAULT_MEMORY_SETTINGS)
    path = Path(data_root) / SETTINGS_FILENAME
    stored = read_json_dict(path)
    if not stored:
        return out
    candidates: dict[str, Any] = {}
    mem_sec = stored.get("memory")
    if isinstance(mem_sec, dict):
        for k, v in mem_sec.items():
            full = f"memory.{k}"
            if full in _SETTING_BOUNDS:
                candidates[full] = v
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
        except OSError as exc:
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


def _operator_command_text(user_text: str, *, quote_spans: Sequence[tuple[int, int]] = ()) -> str:
    """Return ``shared.command_text`` for operator-authored non-pasted text, or ``""``."""
    if not user_text or not shared.operator_wrote(user_text):
        return ""
    masked = shared.command_text(user_text, quote_spans=quote_spans)
    return _PASTE_TAG_RE.sub("", masked)


def detect_operator_tags(user_text: str, *, quote_spans: Sequence[tuple[int, int]] = ()) -> list[str]:
    """Extract canonical operator tags (#important, #vision, #decision, #rule, #problem, #pin) from user text."""
    said = _operator_command_text(user_text, quote_spans=quote_spans)
    if not said:
        return []
    found: list[str] = []
    for m in _OPERATOR_TAG_DETECT_RE.finditer(said):
        raw = m.group(1).lower()
        base = "important" if raw.startswith("important") else raw
        if base not in found:
            found.append(base)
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
    turns = parse_chat_turns(folder / "chat.md")
    completed = [t for t in turns if int(t["turn"]) < current_turn and (t["user"] or t["agent"])]
    if len(completed) < cfg["memory.grace_turns"]:
        return ""

    excluded_tag_turns: set[int] = set(operator_tagged_turns or set())
    dialogue_chars_by_turn: dict[int, int] = {}
    quote_spans_map = spquotes.read_quote_spans(folder)
    for t in completed:
        tnum = int(t["turn"])
        user_txt = t["user"] or ""
        t_spans = spquotes.spans_for_text(None, tnum, user_txt, cache=quote_spans_map)
        if _EXCLUDED_RATIO_TAG_RE.search(_operator_command_text(user_txt, quote_spans=t_spans)):
            excluded_tag_turns.add(tnum)
        dialogue_chars_by_turn[tnum] = clean_dialogue_char_count(t["user"], t["agent"])

    mem_dir = folder / MEMORY_DIRNAME
    with memory_lock(folder) as held:
        if not held:
            return ""
        try:
            markup_doc = read_json_strict(mem_dir / MARKUP_FILENAME)
            pending_doc = read_json_strict(mem_dir / PENDING_WRITE_FILENAME)
            staged_frags = pending_doc.get("fragments")
            frag_doc = staged_frags if isinstance(staged_frags, dict) else read_json_strict(mem_dir / FRAGMENTS_FILENAME)
            rem_state = read_json_strict(mem_dir / REMINDER_STATE_FILENAME)
        except MemoryStorageError:
            return ""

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
        for t in completed:
            tnum = int(t["turn"])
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
            for t in reversed(completed):
                tnum = int(t["turn"])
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

        if not debt_can_fire and not ratio_warnings:
            return ""

        lines_out: list[str] = ["[SP Memory]"]
        if debt_can_fire:
            if unmarked_due:
                preview = _format_turn_span(unmarked_turns)
                lines_out.append(
                    f"Без микроразметки (#u / #a): {len(unmarked_turns)} ход. ({preview}). Добавляй #u(...) в начале и #a(...) в конце ответа."
                )
            if unfrag_due:
                preview = _format_turn_span(unfragmented_turns)
                lines_out.append(
                    f"Вне фрагментов: {len(unfragmented_turns)} ход. · {unfragmented_chars:,} знаков ({preview}). Оформи смысловые участки пакетным вызовом MCP chat_mark.".replace(",", " ")
                )
        for _side, msg in ratio_warnings:
            lines_out.append(msg)

        new_last_rem = max(last_rem, current_turn) if debt_can_fire else last_rem
        new_ratio = dict(ratio_state)
        for side, _msg in ratio_warnings:
            new_ratio[side] = max(new_ratio[side], current_turn)
        atomic_write_json(
            mem_dir / REMINDER_STATE_FILENAME,
            {"last_reminded_turn": new_last_rem, "last_ratio_warn_turn": new_ratio},
        )
        return "\n".join(lines_out)


def _format_turn_span(turns: list[int]) -> str:
    if not turns:
        return ""
    nums = sorted(set(turns))
    if len(nums) == 1:
        return f"ход {nums[0]}"
    if nums[-1] - nums[0] + 1 == len(nums):
        return f"ходы {nums[0]}–{nums[-1]}"
    if len(nums) <= 6:
        return "ходы " + ", ".join(str(x) for x in nums)
    return f"ходы {nums[0]}..{nums[-1]}"
