"""Stage 2 Chat & Agent Memory scoring layer (§4.1–§4.3 of Stage 2 spec).

Pure, on-the-fly calculation layer (never writes to disk):
- Thin wrapper ``extract_raw_text_tags(user_text, quote_spans=())`` delegating to
  ``chatmarkup_core.detect_operator_tags(user_text, quote_spans=..., include_carry=True, raw_carry=True)``
  (masks only confirmed ``quote_spans``, preserving ``<pasted_content>`` and fenced/inline code
  for strict consistency with ``marks.csv`` ``source="tag"``).
- Exact ``marks.csv`` reconciliation (``source="tag"`` vs ``source="operator"``) strictly
  BEFORE canonicalizing ``{carry, carry-brief} -> "carry"``.
- Matrix B (25 cells), 3 message markup states (1..4 with per-direction arrows,
  ``reviewed_empty`` with operator-tag override, ``unmarked`` fallback = 1), fragment
  retro-boost ``+1`` capped at 4, and 3 ``#carry`` modes (chat floor 5 vs task/core ``+1``).
- Single-pass directed sliding window strictly inside each source chat (``<= effective_up_to_turn``,
  cancelled fragments do not emit, ``reviewed_empty`` without tags does not receive).
- Natural fragment chronology ``(accepted_at_ns, chat_id, natural_int(fr_id))`` with
  ``created_at`` fallback and causal ``invalidates`` tie-breaking, irreversible age ``d``,
  shelves ``F(W)`` (including closed-task ``F(3) = 0`` in ``Core``), half-lives ``H(W)``,
  ``P(W, d)``, ``P_work = P(min(4, W_frag), d)``, and unified admission ``P + boost_focus >= 0.5``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import chatmarkup_core, csvio, marklib

# ---------------------------------------------------------------------------
# Constants (named for refactoring_budget.py compliance)
# ---------------------------------------------------------------------------

MIN_LOG_SCORE = 0.5
MIN_WEIGHT_VALUE = 0
MAX_WEIGHT_VALUE = 6
MAX_AGENT_WEIGHT = 4
MAX_MATRIX_TAG_COUNT = 4
MIN_CARRY_CHAT_WEIGHT = 5
MIN_RETRO_BOOST_IMPORTANCE = 3
MIN_ARROW_PROPAGATION_WEIGHT = 3
MIN_SOFT_WINDOW_WEIGHT = 3
SOFT_WINDOW_DROP_STEPS = 2
FALLBACK_UNMARKED_WEIGHT = 1
NS_PER_SECOND_NS = 1_000_000_000

RAW_MEMORY_TAG_KINDS: frozenset[str] = frozenset({
    "important",
    "decision",
    "vision",
    "rule",
    "problem",
    "pin",
    "carry",
    "carry-brief",
})
MARKS_CSV_RAW_TAGS: frozenset[str] = frozenset({"important", "pin", "carry", "carry-brief"})
TEXT_ONLY_RAW_TAGS: frozenset[str] = frozenset({"decision", "vision", "rule", "problem"})
CLOSED_TASK_STATUSES: frozenset[str] = frozenset({"done", "done-archived"})

#: Matrix B: rows = tag_count (0..4+), cols = w_agent_eff (0..4).
MATRIX_B: tuple[tuple[int, ...], ...] = (
    (0, 1, 2, 3, 4),
    (3, 3, 3, 4, 4),
    (4, 4, 4, 4, 5),
    (5, 5, 5, 5, 6),
    (6, 6, 6, 6, 6),
)

#: Permanent shelf F(W) for W in 0..6 (W=3 drops to 0 when closed inside a Core).
SHELF_BY_WEIGHT: Mapping[int, int] = {
    0: 0,
    1: 0,
    2: 0,
    3: 1,
    4: 3,
    5: 4,
    6: 5,
}

#: Half-life H(W) in fragment steps for W in 1..6 (W=0 never divides by H).
HALF_LIFE_BY_WEIGHT: Mapping[int, int] = {
    1: 6,
    2: 12,
    3: 20,
    4: 30,
    5: 30,
    6: 30,
}

_NATURAL_FRAG_RE = re.compile(r"^fr_(\d+)$")
_TASK_BASE_RE = re.compile(r"^(tk_[A-Za-z0-9_-]+)(?:\.\d+)?$")


# ---------------------------------------------------------------------------
# Helpers: IDs & normalization
# ---------------------------------------------------------------------------


def normalize_task_id(task_id: str) -> str:
    """Normalize ``<task_id>.2`` → ``<task_id>`` (matches Stage 1 Task Thread)."""
    s = (task_id or "").strip()
    m = _TASK_BASE_RE.match(s)
    return m.group(1) if m else s


def natural_frag_id_key(frag_id: str) -> tuple[int, int, str]:
    """Natural sort key for fragment IDs so ``fr_99 < fr_100``."""
    s = (frag_id or "").strip()
    m = _NATURAL_FRAG_RE.match(s)
    if m:
        return (0, int(m.group(1)), s)
    return (1, 0, s)


def canonical_fragment_key(chat_id: str, frag_id: str) -> str:
    return f"{chat_id}/{frag_id}"


# ---------------------------------------------------------------------------
# §4.1: Unified text tag reader (quote_spans only) + marks.csv reconciliation
# ---------------------------------------------------------------------------


def extract_raw_text_tags(user_text: str, quote_spans: Iterable[Any] = ()) -> set[str]:
    """Extract raw memory operator tags via ``chatmarkup_core.detect_operator_tags``.

    Masks ONLY confirmed ``quote_spans`` via ``hookshared.command_text`` / ``message_mark_kinds``
    (preserving ``<pasted_content>`` and fenced/inline code so memory scoring stays 1:1 with
    ``marks.csv`` ``source="tag"``). Accepts ``(start, end)`` tuples, ``QuoteSpan`` records,
    and dicts ``{"s": s, "e": e}`` / ``{"span": [s, e]}``.
    """
    if not user_text:
        return set()
    got = chatmarkup_core.detect_operator_tags(
        user_text,
        quote_spans=tuple(quote_spans or ()),
        include_carry=True,
        raw_carry=True,
    )
    return {str(t) for t in got if str(t) in RAW_MEMORY_TAG_KINDS}


def load_marks_rows(data_root: Path) -> list[dict[str, str]]:
    """Read ``<data_root>/marks.csv`` without writing anything (P10-pure)."""
    path = Path(data_root) / marklib.MARKS_CSV
    if not path.is_file():
        return []
    return csvio.read_rows(path)


def index_marks_rows(marks_rows: Iterable[Mapping[str, Any]] | None) -> dict[tuple[str, str], list[dict[str, str]]]:
    """Group ``marks.csv`` rows by ``(kind, target)`` for O(1) lookup during scoring."""
    grouped: dict[tuple[str, str], list[dict[str, str]]] = {}
    if not marks_rows:
        return grouped
    for row in marks_rows:
        if not isinstance(row, Mapping):
            continue
        kind = str(row.get("kind") or "").strip()
        target = str(row.get("target") or "").strip()
        if not kind or not target:
            continue
        grouped.setdefault((kind, target), []).append({
            "kind": kind,
            "target": target,
            "source": str(row.get("source") or "").strip(),
            "removed_at": str(row.get("removed_at") or "").strip(),
        })
    return grouped


def resolve_message_tags(
    chat_id: str,
    turn: int,
    side: str,
    *,
    user_text: str = "",
    quote_spans: Iterable[Any] = (),
    marks_index: Mapping[tuple[str, str], list[dict[str, str]]] | None = None,
    marks_rows: Iterable[Mapping[str, Any]] | None = None,
    precomputed_raw_text_tags: Iterable[str] | None = None,
) -> tuple[set[str], bool]:
    """Resolve canonical memory tags and ``has_carry`` for ``(chat_id, turn, side)`` (§4.1 step 2).

    Reconciles ``marks.csv`` rows strictly BEFORE canonicalizing ``{carry, carry-brief} -> "carry"``:
    - ``source="tag"`` (on ``side == "u"`` only): allowed ONLY if the raw tag passed
      ``extract_raw_text_tags(user_text, quote_spans=quote_spans)`` AND there is no
      ``removed_at != ""`` row for the exact ``(csv_kind, target)``.
    - ``source="operator"`` (with ``removed_at == ""``): ALWAYS counts on ``<chat>#<turn>``
      and ``<chat>#<turn>/reply``, even when ``#mute`` appears in text.
    """
    idx = marks_index if marks_index is not None else index_marks_rows(marks_rows)
    side_norm = (side or "u").strip().lower()
    if side_norm == "a":
        target = marklib.message_target(chat_id, turn, "reply")
    elif side_norm == "u":
        target = marklib.message_target(chat_id, turn, "")
    else:
        target = ""

    if side_norm != "u":
        raw_text_tags: set[str] = set()
    elif precomputed_raw_text_tags is not None:
        raw_text_tags = set(precomputed_raw_text_tags)
    else:
        raw_text_tags = extract_raw_text_tags(user_text, quote_spans=quote_spans)
    resolved_raw: set[str] = set()

    # Text-only tags (decision, vision, rule, problem) apply only to operator messages (side == "u").
    for raw_tag in TEXT_ONLY_RAW_TAGS:
        if raw_tag in raw_text_tags:
            resolved_raw.add(raw_tag)

    # Marks-ledger-backed tags: message (=important), pin, carry, carry-brief.
    if target:
        for raw_tag in MARKS_CSV_RAW_TAGS:
            csv_kind = "message" if raw_tag == "important" else raw_tag
            matching = idx.get((csv_kind, target), ())
            has_active_operator = any(
                r.get("source") == "operator" and not r.get("removed_at")
                for r in matching
            )
            has_removed = any(bool(r.get("removed_at")) for r in matching)
            if has_active_operator:
                resolved_raw.add(raw_tag)
            elif side_norm == "u" and raw_tag in raw_text_tags and not has_removed:
                resolved_raw.add(raw_tag)

    has_carry = ("carry" in resolved_raw) or ("carry-brief" in resolved_raw)
    canonical = {("carry" if t in ("carry", "carry-brief") else t) for t in resolved_raw}
    return canonical, has_carry


# ---------------------------------------------------------------------------
# §4.2: Message markup states, Matrix B, retro-boost, 1-pass sliding window
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MessageMarkupState:
    """Normalized agent micro-markup state for one message."""

    w_msg: int
    is_reviewed_empty: bool = False
    is_unmarked_fallback: bool = False
    arrow_back_raw: int = 0
    arrow_fwd_raw: int = 0

    @property
    def has_arrows(self) -> bool:
        return self.arrow_back_raw > 0 or self.arrow_fwd_raw > 0


@dataclass(frozen=True)
class MessageNode:
    """Single deduplicated message unit for Stage 2 scoring and sliding-window propagation."""

    chat_id: str
    turn: int
    side: str  # "u" | "a" | "m"
    msg_id: str = ""
    topic_id: str = ""
    fragment_ids: tuple[str, ...] = ()
    max_imp: int = 0
    markup: MessageMarkupState = field(
        default_factory=lambda: MessageMarkupState(w_msg=FALLBACK_UNMARKED_WEIGHT, is_unmarked_fallback=True),
    )
    tags: frozenset[str] = frozenset()
    has_carry: bool = False
    all_fragments_invalidated: bool = False

    @property
    def key(self) -> tuple[str, int, str, str]:
        return (self.chat_id, self.turn, self.side, self.msg_id)

    @property
    def tag_count(self) -> int:
        return len(self.tags)


def parse_message_markup_state(side_rec: Mapping[str, Any] | None) -> MessageMarkupState:
    """Distinguish the 3 message states from ``markup.json``:
    1) weighted entries ``1..4`` (keeping separate per-direction arrow weights ``<`` and ``>``);
    2) explicit zero (``reviewed_empty == True``);
    3) missing markup (unmarked fallback ``w_msg = 1``).
    """
    if not isinstance(side_rec, Mapping):
        return MessageMarkupState(w_msg=FALLBACK_UNMARKED_WEIGHT, is_unmarked_fallback=True)
    raw_entries = side_rec.get("entries")
    entries = raw_entries if isinstance(raw_entries, list) else []

    max_w = 0
    arrow_back = 0
    arrow_fwd = 0
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        w_raw = entry.get("weight")
        if isinstance(w_raw, bool) or not isinstance(w_raw, int):
            continue
        w = max(MIN_WEIGHT_VALUE, min(MAX_AGENT_WEIGHT, w_raw))
        if w <= 0:
            continue
        if w > max_w:
            max_w = w
        link = str(entry.get("link") or "").strip()
        if link == "<" and w > arrow_back:
            arrow_back = w
        elif link == ">" and w > arrow_fwd:
            arrow_fwd = w

    if max_w > 0:
        return MessageMarkupState(
            w_msg=max_w,
            is_reviewed_empty=False,
            is_unmarked_fallback=False,
            arrow_back_raw=arrow_back,
            arrow_fwd_raw=arrow_fwd,
        )
    if bool(side_rec.get("reviewed_empty")):
        return MessageMarkupState(w_msg=0, is_reviewed_empty=True, is_unmarked_fallback=False)
    return MessageMarkupState(w_msg=FALLBACK_UNMARKED_WEIGHT, is_unmarked_fallback=True)


def retro_boost_weight(w_msg: int, max_imp: int) -> int:
    """Apply fragment retro-boost (+1 capped at 4 when ``max_imp in {3, 4}``; 0 stays 0)."""
    if w_msg <= 0:
        return 0
    boost = 1 if max_imp >= MIN_RETRO_BOOST_IMPORTANCE else 0
    return min(MAX_AGENT_WEIGHT, w_msg + boost)


def matrix_b(tag_count: int, w_agent_eff: int) -> int:
    """Lookup Matrix B ``(tag_count, w_agent_eff) -> W_base in 0..6``."""
    r = max(0, min(MAX_MATRIX_TAG_COUNT, int(tag_count)))
    c = max(0, min(MAX_AGENT_WEIGHT, int(w_agent_eff)))
    return MATRIX_B[r][c]


def message_base_weight(
    w_msg: int,
    max_imp: int,
    tag_count: int,
    *,
    has_carry: bool = False,
    target_kind: str = "chat",
) -> int:
    """Compute ``W_base in 0..6`` for a message or arrow range weight (§4.2 steps 2–3)."""
    w_eff = retro_boost_weight(w_msg, max_imp)
    w = matrix_b(tag_count, w_eff)
    if has_carry and target_kind == "chat":
        w = max(MIN_CARRY_CHAT_WEIGHT, w)
    return max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, w))


def _prev_dialogue_key(chat_id: str, turn: int, side: str) -> tuple[str, int, str, str] | None:
    if side == "u":
        return (chat_id, turn - 1, "a", "") if turn > 1 else None
    if side == "a":
        return (chat_id, turn, "u", "")
    if side == "m":
        return (chat_id, turn - 1, "a", "") if turn > 1 else None
    return None


def _next_dialogue_key(chat_id: str, turn: int, side: str) -> tuple[str, int, str, str] | None:
    if side == "u":
        return (chat_id, turn, "a", "")
    if side == "a":
        return (chat_id, turn + 1, "u", "")
    if side == "m":
        return (chat_id, turn, "a", "")
    return None


def apply_sliding_window(
    nodes: Iterable[MessageNode],
    *,
    target_kind: str = "chat",
    effective_up_to_turn: Mapping[str, int] | None = None,
) -> dict[tuple[str, int, str, str], int]:
    """Compute final per-message weights ``W[m]`` with a single-pass directed sliding window (§4.2 step 4).

    Guarantees:
    - Deduplicates by ``(chat_id, turn, side, msg_id)``.
    - Strictly filters out ``turn > effective_up_to_turn[chat_id]`` BEFORE propagation.
    - Strictly per source ``chat_id`` (never leaks across chats).
    - Strictly 1-pass (reads only from immutable ``W_base`` / arrow weights, writes into ``W_out``).
    - Cancelled fragments (``all_fragments_invalidated=True``) NEVER emit.
    - ``reviewed_empty`` messages with ``tag_count == 0`` NEVER accept window boosts.
    - Separate per-direction propagation for ``<`` and ``>`` with floor 5 on ``has_carry`` in ``chat`` mode.
    - Soft symmetric ``±1`` (``W_base - 2``) ONLY when emitter has no arrows, ``W_base >= 3``,
      and neighbor shares the same chat, topic, and at least one fragment and is non-zero.
    """
    deduped: dict[tuple[str, int, str, str], MessageNode] = {}
    for node in nodes:
        if effective_up_to_turn is not None and node.chat_id in effective_up_to_turn:
            if node.turn > effective_up_to_turn[node.chat_id]:
                continue
        deduped[node.key] = node

    w_base: dict[tuple[str, int, str, str], int] = {}
    for key, node in deduped.items():
        w_base[key] = message_base_weight(
            node.markup.w_msg,
            node.max_imp,
            node.tag_count,
            has_carry=node.has_carry,
            target_kind=target_kind,
        )

    w_out = dict(w_base)

    def can_receive(target_key: tuple[str, int, str, str] | None) -> MessageNode | None:
        if target_key is None:
            return None
        nb = deduped.get(target_key)
        if nb is None:
            return None
        if nb.markup.is_reviewed_empty and nb.tag_count == 0:
            return None
        return nb

    for key, node in deduped.items():
        if node.all_fragments_invalidated:
            continue

        if node.markup.has_arrows:
            if node.markup.arrow_back_raw > 0:
                w_arrow_back = message_base_weight(
                    node.markup.arrow_back_raw,
                    node.max_imp,
                    node.tag_count,
                    has_carry=node.has_carry,
                    target_kind=target_kind,
                )
                if w_arrow_back >= MIN_ARROW_PROPAGATION_WEIGHT:
                    prev_key = _prev_dialogue_key(node.chat_id, node.turn, node.side)
                    nb = can_receive(prev_key)
                    if nb is not None and prev_key is not None and nb.chat_id == node.chat_id:
                        w_out[prev_key] = max(w_out[prev_key], w_arrow_back - 1)

            if node.markup.arrow_fwd_raw > 0:
                w_arrow_fwd = message_base_weight(
                    node.markup.arrow_fwd_raw,
                    node.max_imp,
                    node.tag_count,
                    has_carry=node.has_carry,
                    target_kind=target_kind,
                )
                if w_arrow_fwd >= MIN_ARROW_PROPAGATION_WEIGHT:
                    next_key = _next_dialogue_key(node.chat_id, node.turn, node.side)
                    nb = can_receive(next_key)
                    if nb is not None and next_key is not None and nb.chat_id == node.chat_id:
                        w_out[next_key] = max(w_out[next_key], w_arrow_fwd - 1)
        else:
            wb = w_base[key]
            if wb >= MIN_SOFT_WINDOW_WEIGHT:
                soft_boost = wb - SOFT_WINDOW_DROP_STEPS
                node_frags = set(node.fragment_ids)
                for nb_key in (
                    _prev_dialogue_key(node.chat_id, node.turn, node.side),
                    _next_dialogue_key(node.chat_id, node.turn, node.side),
                ):
                    nb = can_receive(nb_key)
                    if nb is None or nb_key is None:
                        continue
                    if nb.chat_id != node.chat_id:
                        continue
                    if w_base.get(nb_key, 0) <= 0:
                        continue
                    if not node.topic_id or nb.topic_id != node.topic_id:
                        continue
                    if not node_frags or not (node_frags & set(nb.fragment_ids)):
                        continue
                    w_out[nb_key] = max(w_out[nb_key], soft_boost)

    return w_out


def fragment_weight(frag: Mapping[str, Any], message_weights: Iterable[int]) -> int:
    """Compute ``W_frag in 0..6`` honoring explicit ``weight_override`` (§4.2 step 5)."""
    override = frag.get("weight_override")
    if override is not None and not isinstance(override, bool):
        return max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, int(override)))
    imp = int(frag.get("importance") or 0)
    best_msg = max((int(w) for w in message_weights), default=0)
    return max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, max(imp, best_msg)))


def work_weight(w_frag: int) -> int:
    """``W_work = min(4, W_frag)`` (§4.2 step 5)."""
    return max(MIN_WEIGHT_VALUE, min(MAX_AGENT_WEIGHT, int(w_frag)))


# ---------------------------------------------------------------------------
# §4.3: Chronology, irreversible age d, shelves F, decay P(W, d)
# ---------------------------------------------------------------------------


def _iso_to_ns(raw: Any) -> int:
    s = str(raw or "").strip()
    if not s:
        return 0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return int(dt.timestamp() * NS_PER_SECOND_NS)


def fragment_timestamp_ns(frag: Mapping[str, Any]) -> int:
    """Return ``accepted_at_ns`` when present, else nanosecond timestamp from ``created_at``."""
    raw_ns = frag.get("accepted_at_ns")
    if isinstance(raw_ns, int) and not isinstance(raw_ns, bool) and raw_ns > 0:
        return raw_ns
    return _iso_to_ns(frag.get("created_at"))


def _invalidation_targets_of(frag: Mapping[str, Any], default_chat: str) -> set[str]:
    targets: set[str] = set()
    for edge in frag.get("invalidation_edges") or ():
        if isinstance(edge, Mapping):
            t = str(edge.get("target") or "").strip()
            if t:
                targets.add(t if "/" in t else canonical_fragment_key(default_chat, t))
    for ref in frag.get("invalidates") or ():
        if isinstance(ref, str) and ref.strip():
            s = ref.strip()
            targets.add(s if "/" in s else canonical_fragment_key(default_chat, s))
    return targets


def chronological_order(
    fragments: Iterable[Mapping[str, Any]],
    *,
    default_chat: str = "",
) -> list[dict[str, Any]]:
    """Order fragments chronologically by ``(accepted_at_ns, chat_id, natural_int(fr_id))`` (§4.3).

    For legacy records lacking ``accepted_at_ns``, falls back to ``created_at`` and enforces
    causal precedence: if fragment B references fragment A in ``invalidates`` / ``invalidation_edges``
    and shares the same timestamp, A is guaranteed to sort strictly before B.
    """
    items: list[tuple[str, tuple[int, str, tuple[int, int, str]], dict[str, Any], set[str]]] = []
    for raw in fragments:
        f = dict(raw)
        cid = str(f.get("chat_id") or f.get("agent_id") or default_chat).strip()
        fid = str(f.get("id") or "").strip()
        key = canonical_fragment_key(cid, fid) if cid else fid
        ts_ns = fragment_timestamp_ns(f)
        base_sort = (ts_ns, cid, natural_frag_id_key(fid))
        inv_targets = _invalidation_targets_of(f, cid)
        items.append((key, base_sort, f, inv_targets))

    items.sort(key=lambda x: x[1])
    if len(items) <= 1:
        return [x[2] for x in items]

    # Causal tie-breaking within equal-timestamp buckets via deterministic Kahn topological sort.
    result: list[dict[str, Any]] = []
    i = 0
    total = len(items)
    while i < total:
        j = i + 1
        ts_i = items[i][1][0]
        while j < total and items[j][1][0] == ts_i:
            j += 1
        bucket = items[i:j]
        if len(bucket) == 1:
            result.append(bucket[0][2])
        else:
            by_key = {k: (bs, f, inv) for k, bs, f, inv in bucket}
            indeg: dict[str, int] = {k: 0 for k in by_key}
            dependents: dict[str, list[str]] = {k: [] for k in by_key}
            for k, (_bs, _f, inv) in by_key.items():
                for tgt in inv:
                    if tgt in by_key and tgt != k:
                        dependents[tgt].append(k)
                        indeg[k] += 1
            ready = sorted((k for k, deg in indeg.items() if deg == 0), key=lambda k: by_key[k][0])
            emitted: set[str] = set()
            while ready:
                cur = ready.pop(0)
                emitted.add(cur)
                result.append(by_key[cur][1])
                for nxt in dependents[cur]:
                    indeg[nxt] -= 1
                    if indeg[nxt] == 0:
                        ready.append(nxt)
                        ready.sort(key=lambda k: by_key[k][0])
            for k, _bs, f, _inv in bucket:
                if k not in emitted:
                    result.append(f)
        i = j
    return result


def compute_ages(
    fragments: Iterable[Mapping[str, Any]],
    *,
    default_chat: str = "",
) -> dict[str, int]:
    """Compute irreversible age ``d >= 0`` for every fragment in a scope (§4.3).

    ``d`` equals the count of ALL strictly newer fragments in this target scope,
    including later-invalidated fragments.
    """
    ordered = chronological_order(fragments, default_chat=default_chat)
    n = len(ordered)
    ages: dict[str, int] = {}
    for idx, f in enumerate(ordered):
        cid = str(f.get("chat_id") or f.get("agent_id") or default_chat).strip()
        fid = str(f.get("id") or "").strip()
        key = canonical_fragment_key(cid, fid) if cid else fid
        ages[key] = (n - 1) - idx
    return ages


def is_closed_in_core(
    frag_tasks: Iterable[str],
    frag_direct_cores: Iterable[str],
    core_id: str,
    core_task_ids: Iterable[str],
    task_statuses: Mapping[str, str],
) -> bool:
    """True when ``F(3)`` drops to ``0`` inside ``core_id`` (§4.3 rule 3).

    - If the fragment has NO tasks inside ``core_id`` (e.g., direct taskless binding to
      ``core_id``) → ``False`` (``F(3) = 1``).
    - If the fragment has >= 1 task inside ``core_id`` and ALL of those tasks inside
      ``core_id`` are in ``done`` / ``done-archived`` (even if the fragment also has an
      open task in another Core) → ``True`` (``F(3) = 0``, collapse at ``d = 101``).
    """
    del frag_direct_cores  # direct binding keeps F(3)=1 iff there are no tasks inside this Core
    core_tasks_set = {normalize_task_id(t) for t in core_task_ids if t}
    tasks_in_core = [normalize_task_id(t) for t in frag_tasks if normalize_task_id(t) in core_tasks_set]
    if not tasks_in_core:
        return False
    return all(str(task_statuses.get(t) or "").strip() in CLOSED_TASK_STATUSES for t in tasks_in_core)


def shelf_for_weight(w: int, *, closed_in_core: bool = False) -> int:
    """Return permanent shelf ``F(W)`` (dropping ``F(3)`` to ``0`` when ``closed_in_core=True``)."""
    clamped = max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, int(w)))
    if clamped == 3 and closed_in_core:
        return 0
    return SHELF_BY_WEIGHT[clamped]


def decay_score(
    w: int,
    d: int,
    *,
    shelf: int | None = None,
    closed_in_core: bool = False,
) -> float:
    """Compute ``P(W, d)`` (§4.3): ``W == 0 -> 0.0``, else ``F + (W - F) / (1 + d / H)``."""
    clamped = max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, int(w)))
    if clamped <= 0:
        return 0.0
    f_val = int(shelf) if shelf is not None else shelf_for_weight(clamped, closed_in_core=closed_in_core)
    h_val = HALF_LIFE_BY_WEIGHT[clamped]
    age = max(0, int(d))
    return f_val + (clamped - f_val) / (1.0 + age / h_val)


def work_decay_score(w_frag: int, d: int, *, closed_in_core: bool = False) -> float:
    """``P_work = P(min(4, W_frag), d)`` (§4.3 rule 2)."""
    return decay_score(work_weight(w_frag), d, closed_in_core=closed_in_core)


def is_admitted(w: int, p_score: float, boost_focus: float = 0.0) -> bool:
    """Unified admission gate (§4.3 rule 1): ``W == 0`` never admitted; else ``P + boost_focus >= 0.5``."""
    if int(w) <= 0:
        return False
    return (float(p_score) + float(boost_focus)) >= MIN_LOG_SCORE


def score_chat_fragments_on_disk(
    data_root: Path,
    chat_folder: Path,
    chat_id: str,
    scope_fragments: Iterable[Mapping[str, Any]],
    *,
    target_kind: str = "chat",
    effective_cutoff: int | None = None,
    invalidated_frag_ids: set[str] | None = None,
    marks_index: Mapping[tuple[str, str], list[dict[str, str]]] | None = None,
) -> dict[str, int]:
    """Compute Stage 2 ``W_frag in 0..6`` for ``scope_fragments`` of ``chat_id`` on disk (P10-pure).

    Evaluates ``max_imp``, ``marks.csv`` + ``spquotes`` tags, ``#carry`` mode (``target_kind``),
    and the 1-pass per-chat directed sliding window strictly over ``turn <= effective_cutoff``
    and active (non-invalidated) fragments in ``scope_fragments``.
    """
    frags_list = [dict(f) for f in scope_fragments]
    if not frags_list:
        return {}

    inv_ids = invalidated_frag_ids or set()
    m_idx = marks_index if marks_index is not None else index_marks_rows(load_marks_rows(data_root))

    raw_turns = chatmarkup_core.parse_chat_turns(chat_folder / "chat.md")
    markup_doc = chatmarkup_core.read_json_dict(chat_folder / chatmarkup_core.MEMORY_DIRNAME / chatmarkup_core.MARKUP_FILENAME)
    raw_by_turn = markup_doc.get("by_turn")
    stored_by_turn: dict[str, Any] = raw_by_turn if isinstance(raw_by_turn, dict) else {}
    quote_spans_map = chatmarkup_core.spquotes.read_quote_detections(chat_folder)

    # Map turn -> containing fragments and active fragments within this scope.
    containing_by_turn: dict[int, list[dict[str, Any]]] = {}
    active_by_turn: dict[int, list[dict[str, Any]]] = {}
    for fr in frags_list:
        fid = str(fr.get("id") or "").strip()
        if not fid:
            continue
        raw_wo = fr.get("weight_override")
        wo_zero = isinstance(raw_wo, int) and not isinstance(raw_wo, bool) and raw_wo == 0
        is_inv = (fid in inv_ids) or (canonical_fragment_key(chat_id, fid) in inv_ids) or wo_zero
        for raw_t in fr.get("turns") or ():
            if isinstance(raw_t, int) and not isinstance(raw_t, bool):
                if effective_cutoff is not None and raw_t > effective_cutoff:
                    continue
                containing_by_turn.setdefault(raw_t, []).append(fr)
                if not is_inv:
                    active_by_turn.setdefault(raw_t, []).append(fr)

    nodes: list[MessageNode] = []
    for t in raw_turns:
        tnum = int(t["turn"])
        if effective_cutoff is not None and tnum > effective_cutoff:
            continue
        u_raw = str(t.get("user") or "").replace("\r\n", "\n").replace("\r", "\n")
        a_raw = str(t.get("agent") or "").replace("\r\n", "\n").replace("\r", "\n")

        t_mark = stored_by_turn.get(str(tnum))
        if not isinstance(t_mark, dict):
            parsed_inline = chatmarkup_core.strip_and_parse_agent_reply(a_raw, u_raw, [])
            t_mark = {}
            if parsed_inline["u"] is not None:
                t_mark["u"] = parsed_inline["u"]
            if parsed_inline["a"] is not None:
                t_mark["a"] = parsed_inline["a"]
            a_clean = str(parsed_inline["clean_agent_text"] or "")
        else:
            parsed_inline = chatmarkup_core.strip_and_parse_agent_reply(a_raw, u_raw, [])
            a_clean = str(parsed_inline["clean_agent_text"] or "")

        all_f = containing_by_turn.get(tnum, [])
        act_f = active_by_turn.get(tnum, [])
        all_inv = bool(all_f) and not bool(act_f)
        max_imp = max((int(f.get("importance") or 0) for f in act_f), default=0)
        act_fids = tuple(str(f.get("id") or "") for f in act_f if f.get("id"))
        act_topics = {str(f.get("topic") or "") for f in act_f if f.get("topic")}
        topic_id = next(iter(act_topics)) if len(act_topics) == 1 else ""

        t_spans = chatmarkup_core.spquotes.memory_spans_for_text(None, tnum, u_raw, cache=quote_spans_map)

        if u_raw or isinstance(t_mark.get("u"), dict):
            u_tags, u_carry = resolve_message_tags(
                chat_id,
                tnum,
                "u",
                user_text=u_raw,
                quote_spans=t_spans,
                marks_index=m_idx,
            )
            nodes.append(
                MessageNode(
                    chat_id=chat_id,
                    turn=tnum,
                    side="u",
                    topic_id=topic_id,
                    fragment_ids=act_fids,
                    max_imp=max_imp,
                    markup=parse_message_markup_state(t_mark.get("u") if isinstance(t_mark.get("u"), dict) else None),
                    tags=frozenset(u_tags),
                    has_carry=u_carry,
                    all_fragments_invalidated=all_inv,
                ),
            )

        raw_m_list = t_mark.get("m")
        if isinstance(raw_m_list, list):
            for idx_m, m_rec in enumerate(raw_m_list):
                if not isinstance(m_rec, dict):
                    continue
                mid = str(m_rec.get("msg_id") or f"m_{idx_m}")
                nodes.append(
                    MessageNode(
                        chat_id=chat_id,
                        turn=tnum,
                        side="m",
                        msg_id=mid,
                        topic_id=topic_id,
                        fragment_ids=act_fids,
                        max_imp=max_imp,
                        markup=parse_message_markup_state(m_rec),
                        tags=frozenset(),
                        has_carry=False,
                        all_fragments_invalidated=all_inv,
                    ),
                )

        if a_clean or isinstance(t_mark.get("a"), dict):
            a_tags, a_carry = resolve_message_tags(
                chat_id,
                tnum,
                "a",
                marks_index=m_idx,
            )
            nodes.append(
                MessageNode(
                    chat_id=chat_id,
                    turn=tnum,
                    side="a",
                    topic_id=topic_id,
                    fragment_ids=act_fids,
                    max_imp=max_imp,
                    markup=parse_message_markup_state(t_mark.get("a") if isinstance(t_mark.get("a"), dict) else None),
                    tags=frozenset(a_tags),
                    has_carry=a_carry,
                    all_fragments_invalidated=all_inv,
                ),
            )

    cutoffs = {chat_id: effective_cutoff} if effective_cutoff is not None else None
    w_by_key = apply_sliding_window(nodes, target_kind=target_kind, effective_up_to_turn=cutoffs)

    out: dict[str, int] = {}
    for fr in frags_list:
        fid = str(fr.get("id") or "").strip()
        if not fid:
            continue
        f_turns = {
            int(t)
            for t in (fr.get("turns") or ())
            if isinstance(t, int) and not isinstance(t, bool) and (effective_cutoff is None or t <= effective_cutoff)
        }
        f_msg_weights = [
            w for (cid, tn, _side, _mid), w in w_by_key.items() if cid == chat_id and tn in f_turns
        ]
        out[fid] = fragment_weight(fr, f_msg_weights)
    return out
