"""Contract schemas, strict validation, profile defaults, and response envelope
for Stage 2 ``memory_context`` and ``chat_memory(..., read_id=...)``.

Pure stdlib module (no FastAPI/store imports) so MCP, HTTP routers, hooks, and
contract tests share one authoritative validator and schema definition.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

MIN_CONTEXT_BUDGET_TOKENS = 1500
MAX_CONTEXT_BUDGET_TOKENS = 200_000
DEFAULT_COMPACT_BUDGET_TOKENS = 15_000
DEFAULT_COMPACT_FOCUS_COUNT = 35
DEFAULT_COMPACT_FOCUS_BOOST = 1.5
DEFAULT_FOCUS_BOOST_MAX = 2.0
DEFAULT_RANGE_SHOULDER_COUNT = 10
MAX_FOCUS_BOOST_LIMIT = 10.0
MIN_EXPLORE_RATIO = 0.0
MAX_EXPLORE_RATIO = 1.0

VALID_ENTRY_MODES: tuple[str, ...] = ("fresh", "resume", "compact", "handover", "unknown")
VALID_TARGET_KINDS: tuple[str, ...] = ("chat", "task", "core")
VALID_HOOK_SOURCE_TOOLS: tuple[str, ...] = ("hook_compact", "hook_handover", "mcp_memory_context")
COMPACT_ENTRY_MODES: frozenset[str] = frozenset(("compact", "handover"))

_MCP_TOP_KEYS: frozenset[str] = frozenset(("target", "budget", "focus", "explore", "entry_mode", "project"))
_HOOK_TOP_KEYS: frozenset[str] = _MCP_TOP_KEYS | frozenset(
    ("caller_chat", "source_tool", "delivery_key", "session_id", "turn", "after_turn")
)
_CHAT_TARGET_KEYS: frozenset[str] = frozenset(("kind", "chat", "topic"))
_TASK_TARGET_KEYS: frozenset[str] = frozenset(("kind", "task"))
_CORE_TARGET_KEYS: frozenset[str] = frozenset(("kind", "core"))
_LAST_FOCUS_KEYS: frozenset[str] = frozenset(("mode", "count", "boost"))
_RANGE_FOCUS_KEYS: frozenset[str] = frozenset(("mode", "chat", "turns", "fragments", "topic", "boost", "shoulder"))
_EXP_OVERRIDE_KEYS: frozenset[str] = frozenset(
    ("budget", "compact_budget", "focus_count", "compact_focus_count", "focus_boost", "compact_focus_boost", "focus")
)

_CHAT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
_TOPIC_ID_RE = re.compile(r"^tp_[A-Za-z0-9_-]{1,40}$")
_FRAG_ID_RE = re.compile(r"^fr_[A-Za-z0-9_-]{1,40}$")
_TASK_ID_RE = re.compile(r"^tk_[A-Za-z0-9][A-Za-z0-9_-]{1,60}(?:\.\d{1,3})?$")
_CORE_ID_RE = re.compile(r"^cr_[A-Za-z0-9][A-Za-z0-9_-]{1,60}$")


class MemoryContextValidationError(ValueError):
    """Raised when a ``memory_context`` request or envelope violates the contract."""

    def __init__(self, detail: str, status_code: int = 422) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def _reject_unknown_keys(obj: Mapping[str, Any], allowed: frozenset[str], context: str) -> None:
    unknown = sorted(str(k) for k in obj.keys() if k not in allowed)
    if unknown:
        raise MemoryContextValidationError(f"unknown field(s) in {context}: {', '.join(unknown)}", 422)


def _require_int(value: Any, field: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MemoryContextValidationError(f"{field} must be an integer", 422)
    if minimum is not None and value < minimum:
        raise MemoryContextValidationError(f"{field} must be >= {minimum}", 422)
    if maximum is not None and value > maximum:
        raise MemoryContextValidationError(f"{field} must be <= {maximum}", 422)
    return value


def _require_float(value: Any, field: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MemoryContextValidationError(f"{field} must be a number", 422)
    num = float(value)
    if not math.isfinite(num):
        raise MemoryContextValidationError(f"{field} must be finite", 422)
    if minimum is not None and num < minimum:
        raise MemoryContextValidationError(f"{field} must be >= {minimum}", 422)
    if maximum is not None and num > maximum:
        raise MemoryContextValidationError(f"{field} must be <= {maximum}", 422)
    return num


def _require_non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MemoryContextValidationError(f"{field} must be a non-empty string", 422)
    return value.strip()


def _validate_chat_id(value: Any, field: str) -> str:
    cid = _require_non_empty_str(value, field)
    if not _CHAT_ID_RE.fullmatch(cid):
        raise MemoryContextValidationError(f"{field} has invalid chat id format: {cid!r}", 422)
    return cid


def _validate_topic_ref(value: Any, field: str) -> str:
    ref = _require_non_empty_str(value, field)
    if "/" in ref:
        parts = ref.split("/")
        if len(parts) != 2 or not _CHAT_ID_RE.fullmatch(parts[0]) or not _TOPIC_ID_RE.fullmatch(parts[1]):
            raise MemoryContextValidationError(f"{field} must be 'tp_...' or '<chat>/tp_...'", 422)
        return ref
    if not _TOPIC_ID_RE.fullmatch(ref):
        raise MemoryContextValidationError(f"{field} must be 'tp_...' or '<chat>/tp_...'", 422)
    return ref


def _validate_frag_ref(value: Any, field: str) -> str:
    ref = _require_non_empty_str(value, field)
    if "/" in ref:
        parts = ref.split("/")
        if len(parts) != 2 or not _CHAT_ID_RE.fullmatch(parts[0]) or not _FRAG_ID_RE.fullmatch(parts[1]):
            raise MemoryContextValidationError(f"{field} must be 'fr_...' or '<chat>/fr_...'", 422)
        return ref
    if not _FRAG_ID_RE.fullmatch(ref):
        raise MemoryContextValidationError(f"{field} must be 'fr_...' or '<chat>/fr_...'", 422)
    return ref


def _extract_compact_profile(settings_doc: Mapping[str, Any] | None) -> dict[str, Any]:
    profile: dict[str, Any] = {
        "compact_budget": DEFAULT_COMPACT_BUDGET_TOKENS,
        "compact_focus_count": DEFAULT_COMPACT_FOCUS_COUNT,
        "compact_focus_boost": DEFAULT_COMPACT_FOCUS_BOOST,
    }
    if not settings_doc:
        return profile
    mem_sec = settings_doc.get("memory")
    mem_map: Mapping[str, Any] = mem_sec if isinstance(mem_sec, Mapping) else {}

    def _pick(nested_key: str, flat_key: str) -> Any:
        if nested_key in mem_map and mem_map[nested_key] is not None:
            return mem_map[nested_key]
        if flat_key in settings_doc and settings_doc[flat_key] is not None:
            return settings_doc[flat_key]
        return None

    raw_budget = _pick("compact_budget", "memory.compact_budget")
    if raw_budget is not None:
        profile["compact_budget"] = _require_int(
            raw_budget,
            "settings.memory.compact_budget",
            minimum=MIN_CONTEXT_BUDGET_TOKENS,
            maximum=MAX_CONTEXT_BUDGET_TOKENS,
        )
    raw_count = _pick("compact_focus_count", "memory.compact_focus_count")
    if raw_count is not None:
        profile["compact_focus_count"] = _require_int(
            raw_count,
            "settings.memory.compact_focus_count",
            minimum=1,
        )
    raw_boost = _pick("compact_focus_boost", "memory.compact_focus_boost")
    if raw_boost is not None:
        profile["compact_focus_boost"] = _require_float(
            raw_boost,
            "settings.memory.compact_focus_boost",
            minimum=0.0,
            maximum=MAX_FOCUS_BOOST_LIMIT,
        )
    return profile


def _extract_exp_overrides(exp_arm_overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not exp_arm_overrides:
        return out
    _reject_unknown_keys(exp_arm_overrides, _EXP_OVERRIDE_KEYS, "exp_arm_overrides")
    nested_focus = exp_arm_overrides.get("focus")
    if nested_focus is not None and not isinstance(nested_focus, Mapping):
        raise MemoryContextValidationError("exp_arm_overrides.focus must be an object", 422)
    focus_map: Mapping[str, Any] = nested_focus if isinstance(nested_focus, Mapping) else {}
    if focus_map:
        _reject_unknown_keys(focus_map, frozenset(("count", "boost")), "exp_arm_overrides.focus")

    raw_budget = exp_arm_overrides.get("budget")
    if raw_budget is None:
        raw_budget = exp_arm_overrides.get("compact_budget")
    if raw_budget is not None:
        out["budget"] = _require_int(
            raw_budget,
            "exp_arm_overrides.budget",
            minimum=MIN_CONTEXT_BUDGET_TOKENS,
            maximum=MAX_CONTEXT_BUDGET_TOKENS,
        )

    raw_count = exp_arm_overrides.get("focus_count")
    if raw_count is None:
        raw_count = exp_arm_overrides.get("compact_focus_count")
    if raw_count is None:
        raw_count = focus_map.get("count")
    if raw_count is not None:
        out["focus_count"] = _require_int(raw_count, "exp_arm_overrides.focus_count", minimum=1)

    raw_boost = exp_arm_overrides.get("focus_boost")
    if raw_boost is None:
        raw_boost = exp_arm_overrides.get("compact_focus_boost")
    if raw_boost is None:
        raw_boost = focus_map.get("boost")
    if raw_boost is not None:
        out["focus_boost"] = _require_float(
            raw_boost,
            "exp_arm_overrides.focus_boost",
            minimum=0.0,
            maximum=MAX_FOCUS_BOOST_LIMIT,
        )
    return out


def _validate_target(raw_target: Any, *, caller_chat: str) -> dict[str, Any]:
    if not isinstance(raw_target, Mapping):
        raise MemoryContextValidationError("target must be an object", 422)
    kind = raw_target.get("kind")
    if not isinstance(kind, str) or kind not in VALID_TARGET_KINDS:
        raise MemoryContextValidationError(
            f"target.kind must be one of: {', '.join(VALID_TARGET_KINDS)}", 422,
        )
    if kind == "chat":
        _reject_unknown_keys(raw_target, _CHAT_TARGET_KEYS, "target")
        raw_chat = raw_target.get("chat")
        if raw_chat is None:
            if not caller_chat:
                raise MemoryContextValidationError("target.chat is required when caller_chat is unknown", 422)
            chat_id = _validate_chat_id(caller_chat, "target.chat")
        else:
            chat_id = _validate_chat_id(raw_chat, "target.chat")
        out: dict[str, Any] = {"kind": "chat", "chat": chat_id}
        raw_topic = raw_target.get("topic")
        if raw_topic is not None:
            out["topic"] = _validate_topic_ref(raw_topic, "target.topic")
        return out

    if kind == "task":
        _reject_unknown_keys(raw_target, _TASK_TARGET_KEYS, "target")
        task_id = _require_non_empty_str(raw_target.get("task"), "target.task")
        if not _TASK_ID_RE.fullmatch(task_id):
            raise MemoryContextValidationError(f"target.task must start with 'tk_': {task_id!r}", 422)
        return {"kind": "task", "task": task_id}

    _reject_unknown_keys(raw_target, _CORE_TARGET_KEYS, "target")
    core_id = _require_non_empty_str(raw_target.get("core"), "target.core")
    if not _CORE_ID_RE.fullmatch(core_id):
        raise MemoryContextValidationError(f"target.core must start with 'cr_': {core_id!r}", 422)
    return {"kind": "core", "core": core_id}


def _validate_focus(
    raw_focus: Any,
    *,
    target: Mapping[str, Any],
    entry_mode: str,
    profile: Mapping[str, Any],
    exp_overrides: Mapping[str, Any],
    explicit_fields: list[str],
) -> dict[str, Any] | None:
    is_compact = entry_mode in COMPACT_ENTRY_MODES
    if raw_focus is None:
        if not is_compact:
            return None
        count = exp_overrides["focus_count"] if "focus_count" in exp_overrides else profile["compact_focus_count"]
        boost = exp_overrides["focus_boost"] if "focus_boost" in exp_overrides else profile["compact_focus_boost"]
        return {"mode": "last", "count": int(count), "boost": float(boost)}

    if not isinstance(raw_focus, Mapping):
        raise MemoryContextValidationError("focus must be an object or null", 422)

    raw_mode = raw_focus.get("mode")
    if raw_mode is None:
        if is_compact:
            mode = "last"
        else:
            raise MemoryContextValidationError("focus.mode must be 'last' or 'range'", 422)
    elif isinstance(raw_mode, str) and raw_mode in ("last", "range"):
        mode = raw_mode
    else:
        raise MemoryContextValidationError("focus.mode must be 'last' or 'range'", 422)

    if mode == "last":
        _reject_unknown_keys(raw_focus, _LAST_FOCUS_KEYS, "focus")
        raw_count = raw_focus.get("count")
        if raw_count is not None:
            count = _require_int(raw_count, "focus.count", minimum=1)
            explicit_fields.append("focus.count")
        elif is_compact:
            count = int(exp_overrides["focus_count"] if "focus_count" in exp_overrides else profile["compact_focus_count"])
        else:
            raise MemoryContextValidationError("focus.count is required (>= 1) for mode='last'", 422)

        raw_boost = raw_focus.get("boost")
        if raw_boost is not None:
            boost = _require_float(raw_boost, "focus.boost", minimum=0.0, maximum=MAX_FOCUS_BOOST_LIMIT)
            explicit_fields.append("focus.boost")
        elif "focus_boost" in exp_overrides:
            boost = float(exp_overrides["focus_boost"])
        elif is_compact:
            boost = float(profile["compact_focus_boost"])
        else:
            boost = DEFAULT_FOCUS_BOOST_MAX

        return {"mode": "last", "count": count, "boost": boost}

    _reject_unknown_keys(raw_focus, _RANGE_FOCUS_KEYS, "focus")
    raw_chat = raw_focus.get("chat")
    if raw_chat is not None:
        focus_chat = _validate_chat_id(raw_chat, "focus.chat")
    elif target.get("kind") == "chat":
        focus_chat = str(target["chat"])
    else:
        raise MemoryContextValidationError("focus.chat is required for mode='range' unless target.kind == 'chat'", 422)

    raw_turns = raw_focus.get("turns")
    raw_frags = raw_focus.get("fragments")
    raw_topic = raw_focus.get("topic")
    provided_bounds = [k for k, v in (("turns", raw_turns), ("fragments", raw_frags), ("topic", raw_topic)) if v is not None]
    if len(provided_bounds) != 1:
        raise MemoryContextValidationError(
            "focus mode='range' requires exactly one of turns, fragments, or topic", 422,
        )

    out_focus: dict[str, Any] = {"mode": "range", "chat": focus_chat}
    if raw_turns is not None:
        if not isinstance(raw_turns, (list, tuple)) or len(raw_turns) != 2:
            raise MemoryContextValidationError("focus.turns must be a [start, end] pair of integers", 422)
        start = _require_int(raw_turns[0], "focus.turns[0]", minimum=1)
        end = _require_int(raw_turns[1], "focus.turns[1]", minimum=start)
        out_focus["turns"] = [start, end]
    elif raw_frags is not None:
        if not isinstance(raw_frags, (list, tuple)) or not raw_frags:
            raise MemoryContextValidationError("focus.fragments must be a non-empty list of fragment ids", 422)
        cleaned_frags: list[str] = []
        for idx, item in enumerate(raw_frags):
            fid = _validate_frag_ref(item, f"focus.fragments[{idx}]")
            if fid not in cleaned_frags:
                cleaned_frags.append(fid)
        out_focus["fragments"] = cleaned_frags
    else:
        out_focus["topic"] = _validate_topic_ref(raw_topic, "focus.topic")

    raw_boost = raw_focus.get("boost")
    if raw_boost is not None:
        boost = _require_float(raw_boost, "focus.boost", minimum=0.0, maximum=MAX_FOCUS_BOOST_LIMIT)
        explicit_fields.append("focus.boost")
    elif "focus_boost" in exp_overrides:
        boost = float(exp_overrides["focus_boost"])
    elif is_compact:
        boost = float(profile["compact_focus_boost"])
    else:
        boost = DEFAULT_FOCUS_BOOST_MAX
    out_focus["boost"] = boost

    raw_shoulder = raw_focus.get("shoulder")
    if raw_shoulder is not None:
        shoulder = _require_int(raw_shoulder, "focus.shoulder", minimum=0)
        explicit_fields.append("focus.shoulder")
    else:
        shoulder = DEFAULT_RANGE_SHOULDER_COUNT
    out_focus["shoulder"] = shoulder
    return out_focus


def _validate_delivery_key(value: Any) -> str | list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        clean = value.strip()
        if not clean:
            raise MemoryContextValidationError("delivery_key must not be empty", 422)
        return clean
    if isinstance(value, (list, tuple)) and len(value) == 2:
        part0 = _require_non_empty_str(value[0], "delivery_key[0]")
        part1 = _require_non_empty_str(value[1], "delivery_key[1]")
        return [part0, part1]
    raise MemoryContextValidationError("delivery_key must be a non-empty string or [session_id, boundary_key]", 422)


def validate_memory_context_request(
    raw_body: Any,
    *,
    default_caller_chat: str = "",
    default_project: str = "",
    settings_doc: Mapping[str, Any] | None = None,
    exp_arm_overrides: Mapping[str, Any] | None = None,
    is_hook_endpoint: bool = False,
    url_agent_id: str = "",
) -> dict[str, Any]:
    """Strictly validate and normalize a ``memory_context`` request.

    Enforces:
    - P23 unknown-field refusal on top-level, ``target``, and ``focus``;
    - ``budget >= 1500`` everywhere an explicit budget is supplied (including ``compact`` / ``handover``),
      and requires ``budget`` outside ``compact`` / ``handover``;
    - per-field priority ``settings profile -> exp_arm_overrides -> explicit`` for ``budget``,
      ``focus.count``, and ``focus.boost`` in ``compact`` / ``handover``;
    - hook self-only identity guard (``caller_chat == url_agent_id``) on trusted hook endpoint.
    """
    if not isinstance(raw_body, Mapping):
        raise MemoryContextValidationError("request body must be a JSON object", 422)
    _reject_unknown_keys(raw_body, _HOOK_TOP_KEYS if is_hook_endpoint else _MCP_TOP_KEYS, "request")

    raw_project = raw_body.get("project")
    if raw_project is None:
        resolved_project = (default_project or "").strip()
    elif isinstance(raw_project, str):
        resolved_project = raw_project.strip() or (default_project or "").strip()
    else:
        raise MemoryContextValidationError("project must be a string", 422)

    raw_entry_mode = raw_body.get("entry_mode")
    raw_source_tool = raw_body.get("source_tool") if is_hook_endpoint else None
    if raw_source_tool is not None:
        if not isinstance(raw_source_tool, str) or raw_source_tool not in VALID_HOOK_SOURCE_TOOLS:
            raise MemoryContextValidationError(
                f"source_tool must be one of: {', '.join(VALID_HOOK_SOURCE_TOOLS)}", 422,
            )

    if raw_entry_mode is None:
        if is_hook_endpoint and raw_source_tool == "hook_compact":
            entry_mode = "compact"
        elif is_hook_endpoint and raw_source_tool == "hook_handover":
            entry_mode = "handover"
        else:
            entry_mode = "unknown"
    elif isinstance(raw_entry_mode, str) and raw_entry_mode in VALID_ENTRY_MODES:
        entry_mode = raw_entry_mode
    else:
        raise MemoryContextValidationError(
            f"entry_mode must be one of: {', '.join(VALID_ENTRY_MODES)}", 422,
        )

    source_tool = ""
    delivery_key: str | list[str] | None = None
    session_id = ""
    turn: int | None = None
    after_turn: int | None = None

    if is_hook_endpoint:
        url_aid = _validate_chat_id(url_agent_id, "url_agent_id")
        if "caller_chat" in raw_body and raw_body["caller_chat"] is not None:
            caller_chat = _validate_chat_id(raw_body["caller_chat"], "caller_chat")
        elif default_caller_chat.strip():
            caller_chat = _validate_chat_id(default_caller_chat, "caller_chat")
        else:
            raise MemoryContextValidationError("caller_chat is required on hook endpoint", 422)
        if caller_chat != url_aid:
            raise MemoryContextValidationError(
                "caller_chat must match url_agent_id: a chat hook may only assemble context for itself",
                status_code=403,
            )
        if raw_source_tool is not None:
            source_tool = raw_source_tool
        elif entry_mode == "compact":
            source_tool = "hook_compact"
        elif entry_mode == "handover":
            source_tool = "hook_handover"
        else:
            source_tool = "mcp_memory_context"

        delivery_key = _validate_delivery_key(raw_body.get("delivery_key"))
        raw_sid = raw_body.get("session_id")
        if raw_sid is not None:
            if not isinstance(raw_sid, str):
                raise MemoryContextValidationError("session_id must be a string", 422)
            session_id = raw_sid.strip()
        raw_turn = raw_body.get("turn")
        if raw_turn is not None:
            turn = _require_int(raw_turn, "turn", minimum=1)
        raw_after = raw_body.get("after_turn")
        if raw_after is not None:
            after_turn = _require_int(raw_after, "after_turn", minimum=0)
    else:
        caller_chat = (default_caller_chat or "").strip()

    raw_target = raw_body.get("target")
    if raw_target is None and is_hook_endpoint:
        target: dict[str, Any] = {"kind": "chat", "chat": caller_chat}
    else:
        target = _validate_target(raw_target, caller_chat=caller_chat)

    profile = _extract_compact_profile(settings_doc)
    exp_overrides = _extract_exp_overrides(exp_arm_overrides)
    explicit_fields: list[str] = []

    raw_budget = raw_body.get("budget")
    if raw_budget is not None:
        budget = _require_int(
            raw_budget,
            "budget",
            minimum=MIN_CONTEXT_BUDGET_TOKENS,
            maximum=MAX_CONTEXT_BUDGET_TOKENS,
        )
        explicit_fields.append("budget")
    elif entry_mode in COMPACT_ENTRY_MODES:
        budget = int(exp_overrides["budget"] if "budget" in exp_overrides else profile["compact_budget"])
    else:
        raise MemoryContextValidationError(
            f"budget is required (>= {MIN_CONTEXT_BUDGET_TOKENS}) outside compact/handover", 422,
        )

    focus = _validate_focus(
        raw_body.get("focus"),
        target=target,
        entry_mode=entry_mode,
        profile=profile,
        exp_overrides=exp_overrides,
        explicit_fields=explicit_fields,
    )

    raw_explore = raw_body.get("explore")
    if raw_explore is None:
        explore = MIN_EXPLORE_RATIO
    else:
        explore = _require_float(
            raw_explore,
            "explore",
            minimum=MIN_EXPLORE_RATIO,
            maximum=MAX_EXPLORE_RATIO,
        )
        explicit_fields.append("explore")

    result: dict[str, Any] = {
        "target": target,
        "budget": budget,
        "focus": focus,
        "explore": explore,
        "entry_mode": entry_mode,
        "project": resolved_project,
        "caller_chat": caller_chat,
        "explicit_fields": explicit_fields,
    }
    if is_hook_endpoint:
        result["source_tool"] = source_tool
        result["delivery_key"] = delivery_key
        result["session_id"] = session_id
        result["turn"] = turn
        result["after_turn"] = after_turn
    return result


READ_ID_PARAM_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": (
        "Use the hook read_id alone to fetch a restore page. A memory_context read_id binds expand to that "
        "read's historical cutoff slice and fails with `slice_expired` if access or the slice expired."
    ),
}

MEMORY_CONTEXT_TOOL_SCHEMA: dict[str, Any] = {
    "name": "memory_context",
    "description": (
        "Assemble a budget-bounded memory context packet for a chat (including inherited lineage), "
        "a task (`tk_...`), or a core (`cr_...`). Returns `{read_id, packet, meta}` where `packet` "
        "stays KV-cache stable (no dynamic `read_id` prefix) and lists exact `chat_memory(expand=...)` "
        "addresses. `meta.transfer` lists transferred sources and counts, plus skipped chats and reasons. "
        "Disabled chats supply no memory. `budget` (>= 1500 tokens) is required outside `compact` / `handover`."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "target": {
                "type": "object",
                "additionalProperties": False,
                "description": (
                    "What to assemble memory for: `{kind: 'chat', chat?, topic?}`, "
                    "`{kind: 'task', task: 'tk_...'}`, or `{kind: 'core', core: 'cr_...'}`."
                ),
                "properties": {
                    "kind": {"type": "string", "enum": list(VALID_TARGET_KINDS)},
                    "chat": {"type": "string", "description": "Chat id (defaults to caller chat when kind='chat')"},
                    "topic": {"type": "string", "description": "Optional topic filter ('tp_...' or '<chat>/tp_...')"},
                    "task": {"type": "string", "description": "Task id ('tk_...') when kind='task'"},
                    "core": {"type": "string", "description": "Core id ('cr_...') when kind='core'"},
                },
                "required": ["kind"],
            },
            "budget": {
                "type": "integer",
                "minimum": MIN_CONTEXT_BUDGET_TOKENS,
                "maximum": MAX_CONTEXT_BUDGET_TOKENS,
                "description": (
                    "Token budget (>= 1500). Required outside `entry_mode` in {'compact', 'handover'}; "
                    "omitting it in compact/handover uses server profile defaults."
                ),
            },
            "focus": {
                "type": "object",
                "additionalProperties": False,
                "description": (
                    "Optional attention lens: `{mode: 'last', count, boost?}` or "
                    "`{mode: 'range', chat?, turns|fragments|topic, boost?, shoulder?}`."
                ),
                "properties": {
                    "mode": {"type": "string", "enum": ["last", "range"]},
                    "count": {"type": "integer", "minimum": 1},
                    "boost": {"type": "number", "minimum": 0.0, "maximum": MAX_FOCUS_BOOST_LIMIT},
                    "chat": {"type": "string"},
                    "turns": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "minItems": 2,
                        "maxItems": 2,
                    },
                    "fragments": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "topic": {"type": "string"},
                    "shoulder": {"type": "integer", "minimum": 0},
                },
            },
            "explore": {
                "type": "number",
                "minimum": MIN_EXPLORE_RATIO,
                "maximum": MAX_EXPLORE_RATIO,
                "description": "Stateless exploration fraction in [0.0, 1.0] (default 0.0).",
            },
            "entry_mode": {
                "type": "string",
                "enum": list(VALID_ENTRY_MODES),
                "description": "Lifecycle context: fresh, resume, compact, handover, or unknown.",
            },
            "project": {
                "type": "string",
                "description": "Optional project code; leave out for this chat's home project.",
            },
        },
        "required": ["target"],
    },
}


def _strip_leading_read_id(packet: str, read_id: str) -> str:
    """Ensure the dynamic ``read_id`` is never placed at the start of ``packet`` (KV-cache safety)."""
    if not packet or not read_id:
        return packet
    lines = packet.splitlines(keepends=True)
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and read_id in lines[idx]:
        rest = lines[idx + 1 :]
        while rest and not rest[0].strip():
            rest = rest[1:]
        return "".join(rest)
    return packet


def build_memory_context_envelope(
    *,
    read_id: str,
    packet: str,
    target: Mapping[str, Any],
    budget: int,
    tokens_est: int,
    entry_mode: str,
    explore: float,
    exp_arm: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the structured ``{read_id, packet, meta}`` response envelope for ``memory_context``.

    Keeps the dynamic ``read_id`` strictly outside the start of ``packet`` so repeated
    calls preserve KV-cache prefixes (§6.1).
    """
    clean_read_id = _require_non_empty_str(read_id, "read_id")
    if not isinstance(packet, str):
        raise MemoryContextValidationError("packet must be a string", 422)
    clean_packet = _strip_leading_read_id(packet, clean_read_id)
    meta: dict[str, Any] = {
        "target": dict(target),
        "budget": _require_int(budget, "budget", minimum=MIN_CONTEXT_BUDGET_TOKENS, maximum=MAX_CONTEXT_BUDGET_TOKENS),
        "tokens_est": _require_int(tokens_est, "tokens_est", minimum=0),
        "entry_mode": str(entry_mode),
        "explore": _require_float(explore, "explore", minimum=MIN_EXPLORE_RATIO, maximum=MAX_EXPLORE_RATIO),
    }
    clean_arm = str(exp_arm or "").strip()
    if clean_arm:
        meta["exp_arm"] = clean_arm
    if extra_meta:
        for key, val in extra_meta.items():
            if key in meta or val is None or val == "" or val == [] or val == {}:
                continue
            meta[key] = val
    return {
        "read_id": clean_read_id,
        "packet": clean_packet,
        "meta": meta,
    }


def compact_turns(reply: Any, page: int = 1) -> Any:
    """Project only MCP turn lists. Leave HTTP responses and write receipts intact."""
    from .chatmarkup_core import _format_turn_span

    if not isinstance(reply, dict):
        return reply
    out = reply.copy()

    def project(turns: list[int]) -> dict[str, Any]:
        span = _format_turn_span(turns, page)
        # Reads verify messages and parse inline tags. Restart after a write
        # because stored markup can give different range boundaries.
        if "skipped_turns" in out and "next_turn_page" in span:
            span["next_turn_page"] = 1
        return span

    coverage = out.get("coverage")
    if isinstance(coverage, dict):
        out["coverage"] = {
            key: project(value) if key in (
                "unmarked_turns", "unfragmented_turns", "skipped_turns"
            ) and isinstance(value, list) else value
            for key, value in coverage.items()
        }
    if isinstance(out.get("skipped_turns"), list):
        out["skipped_turns"] = project(out["skipped_turns"])

    def fragment(item: Any) -> Any:
        if isinstance(item, dict) and isinstance(item.get("turns"), list):
            return {**item, "turns": project(item["turns"])}
        return item

    if isinstance(out.get("fragments"), list):
        out["fragments"] = [fragment(item) for item in out["fragments"]]
    if isinstance(out.get("expanded"), dict):
        out["expanded"] = {addr: fragment(item) for addr, item in out["expanded"].items()}
    return out
