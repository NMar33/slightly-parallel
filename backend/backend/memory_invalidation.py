"""Stage 2 Chat & Agent Memory invalidation, scope guard, snapshots, and operator PATCH (§3.1–3.2, §5.1–5.2).

Pure validation and calculation helpers (never writes directly to foreign chat folders):
- Monotonic ``next_accepted_at_ns(prev_max_ns=0)``.
- Atomic ``invalidates`` validation (existence, no self/forward/cycle refs, real task
  existence in project, ``scope guard`` STRICTLY BEFORE direct ``Core`` auto-inheritance).
- Direct ``Core`` auto-inheritance strictly after ``scope guard`` (§5.1.1).
- Per-scope frozen ``target_snapshot_by_scope`` capture at accept time BEFORE excluding
  the invalidated fragment from ``max_imp`` / sliding window / ``d``.
- Total ``select_anchor_snapshot(edge, scope_key, *, core_task_ids=None)`` covering all
  3 branches of §3.1 without recomputing ``P_at_inv`` from mutated live features.
- Per-contour invalidation status (§5.1.2–5.1.4) with one-way parent/sibling isolation
  for ``via_inheritance`` and separation of inline-log replacements from passive
  descendant-only footnotes.
- ``compute_p_inv`` (§5.2) and operator ``PATCH`` validation (``weight_override: 0..6 | None``,
  persistent ``revoked_invalidations``).
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import corelib, csvio
from .db import ViewStore
from .memory_scoring import (
    MAX_WEIGHT_VALUE,
    MIN_LOG_SCORE,
    MIN_WEIGHT_VALUE,
    canonical_fragment_key,
    chronological_order,
    decay_score,
    fragment_timestamp_ns,
    is_closed_in_core,
    normalize_task_id,
    shelf_for_weight,
)

# ---------------------------------------------------------------------------
# Constants (named for refactoring_budget.py compliance)
# ---------------------------------------------------------------------------

INV_DECAY_HALF_LIFE_STEPS = 15
MIN_INV_DECAY_WEIGHT = 3
MAX_INLINE_REPLACEMENTS_COUNT = 2
MAX_ERROR_HINT_ITEMS = 12
MIN_ACTIVE_HINT_ITEMS = 1
HTTP_UNPROCESSABLE_CODE = 422

_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_FRAG_ID_RE = re.compile(r"^fr_\d{2,6}$")
_TASK_ID_RE = re.compile(r"^tk_[A-Za-z0-9_-]{4,64}(?:\.\d+)?$")
_CORE_ID_RE = re.compile(r"^cr_[A-Za-z0-9_-]{4,64}$")

_ns_lock = threading.Lock()
_last_accepted_ns = 0


class InvalidationRefused(ValueError):
    """A 422 validation refusal for ``invalidates`` or operator ``PATCH`` leaving disk untouched."""

    def __init__(self, message: str, *, status_code: int = HTTP_UNPROCESSABLE_CODE) -> None:
        super().__init__(message)
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Monotonic accepted_at_ns
# ---------------------------------------------------------------------------


def next_accepted_at_ns(prev_max_ns: int = 0) -> int:
    """Return a strictly monotonic nanosecond acceptance timestamp."""
    global _last_accepted_ns
    floor = max(0, int(prev_max_ns or 0))
    with _ns_lock:
        now = time.time_ns()
        candidate = max(now, floor + 1, _last_accepted_ns + 1)
        _last_accepted_ns = candidate
        return candidate


# ---------------------------------------------------------------------------
# Reference parsing & project lookup helpers
# ---------------------------------------------------------------------------


def parse_invalidation_ref(raw: Any, default_chat: str) -> tuple[str, str]:
    """Parse ``"fr_04"`` or ``"<chat>/fr_06"`` into ``(chat_id, frag_id)`` (no ``"why"`` allowed)."""
    if isinstance(raw, Mapping):
        if "why" in raw:
            raise InvalidationRefused("invalidates must be a plain list of fragment IDs without 'why'")
        raise InvalidationRefused("invalidates entries must be strings ('fr_04' or '<chat>/fr_06')")
    if not isinstance(raw, str):
        raise InvalidationRefused("invalidates entries must be strings ('fr_04' or '<chat>/fr_06')")
    s = raw.strip()
    if not s:
        raise InvalidationRefused("invalidates cannot contain empty fragment IDs")
    if "/" in s:
        parts = s.split("/")
        if len(parts) != 2:
            raise InvalidationRefused(f"invalid fragment reference in invalidates: {s}")
        chat_part, frag_part = parts[0].strip(), parts[1].strip()
        if not _AGENT_ID_RE.fullmatch(chat_part) or ".." in chat_part or not _FRAG_ID_RE.fullmatch(frag_part):
            raise InvalidationRefused(f"invalid fragment reference in invalidates: {s}")
        return chat_part, frag_part
    if not _FRAG_ID_RE.fullmatch(s):
        raise InvalidationRefused(f"invalid fragment ID in invalidates: {s}")
    if not default_chat or not _AGENT_ID_RE.fullmatch(default_chat) or ".." in default_chat:
        raise InvalidationRefused(f"invalid chat ID: {default_chat}")
    return default_chat, s


def load_project_tasks(store: ViewStore, project: str) -> tuple[set[str], dict[str, str]]:
    """Load real project task IDs (normalized base IDs) and statuses from ``tasks_mutual`` and fresh ``tasks.csv``."""
    task_ids: set[str] = set()
    statuses: dict[str, str] = {}
    proj = (project or "").strip()
    try:
        db_rows = store.query(
            "SELECT id, project, status FROM tasks_mutual WHERE project = ?",
            (proj,),
        )
    except Exception:  # noqa: BLE001 — fallback for minimal synthetic stores
        db_rows = []
    for row in db_rows:
        tid = normalize_task_id(str(row.get("id") or ""))
        if tid:
            task_ids.add(tid)
            statuses[tid] = str(row.get("status") or "").strip()

    # Overlay fresh on-disk CSV ledgers so newly created/closed tasks never hit P22 rebuild lag.
    for tasks_csv in (
        store.data_root / "tasks.csv",
        store.data_root / "projects" / proj / "tasks.csv",
    ):
        if tasks_csv.is_file():
            for row in csvio.read_rows(tasks_csv):
                if str(row.get("project") or "").strip() != proj:
                    continue
                tid = normalize_task_id(str(row.get("id") or ""))
                if tid:
                    task_ids.add(tid)
                    statuses[tid] = str(row.get("status") or "").strip()
    return task_ids, statuses


def load_visible_cores(store: ViewStore, project: str) -> tuple[set[str], dict[str, set[str]], dict[str, set[str]]]:
    """Load visible project cores (``status == "view"``), ``task -> cores`` and ``core -> tasks``."""
    proj = (project or "").strip()
    cores_path = store.data_root / corelib.CORES_FILE
    core_rows = csvio.read_rows(cores_path) if cores_path.is_file() else []
    visible: set[str] = {
        str(r.get("id") or "").strip()
        for r in core_rows
        if str(r.get("project") or "").strip() == proj and str(r.get("status") or "").strip() == "view" and r.get("id")
    }
    raw_idx = corelib.task_index(store, proj)
    task_to_cores: dict[str, set[str]] = {}
    core_to_tasks: dict[str, set[str]] = {c: set() for c in visible}
    for raw_tid, core_entries in raw_idx.items():
        tid = normalize_task_id(str(raw_tid))
        if not tid:
            continue
        for entry in core_entries:
            cid = str(entry.get("id") or "").strip()
            if cid in visible:
                task_to_cores.setdefault(tid, set()).add(cid)
                core_to_tasks.setdefault(cid, set()).add(tid)
    return visible, task_to_cores, core_to_tasks


# ---------------------------------------------------------------------------
# §3.1 & §5.1.1: Atomic validation, scope guard, auto-inheritance, snapshots
# ---------------------------------------------------------------------------


def _frag_chat_and_id(frag: Mapping[str, Any], default_chat: str = "") -> tuple[str, str]:
    cid = str(frag.get("chat_id") or frag.get("agent_id") or default_chat).strip()
    fid = str(frag.get("id") or "").strip()
    return cid, fid


def _frag_tasks(frag: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for t in frag.get("tasks") or ():
        if isinstance(t, str) and t.strip():
            nt = normalize_task_id(t)
            if nt and nt not in out:
                out.append(nt)
    return out


def _frag_cores(frag: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for c in frag.get("cores") or ():
        if isinstance(c, str) and c.strip():
            cs = c.strip()
            if cs not in out:
                out.append(cs)
    return out


def _frag_turns(frag: Mapping[str, Any]) -> list[int]:
    return [int(t) for t in (frag.get("turns") or ()) if isinstance(t, int) and not isinstance(t, bool)]


def _scope_fragments(
    scope_key: str,
    all_fragments: Iterable[Mapping[str, Any]],
    *,
    core_to_tasks: Mapping[str, set[str]],
    effective_cutoffs_by_chat: Mapping[str, Mapping[str, int]] | None = None,
) -> list[dict[str, Any]]:
    """Collect fragments belonging to ``scope_key`` for computing ``d_before_inv``."""
    kind, _, ident = scope_key.partition(":")
    matched: list[dict[str, Any]] = []
    if kind == "chat":
        cutoffs = (effective_cutoffs_by_chat or {}).get(ident) or {}
        for f in all_fragments:
            cid, _ = _frag_chat_and_id(f)
            if cid == ident:
                matched.append(dict(f))
            elif cid in cutoffs:
                turns = _frag_turns(f)
                if turns and max(turns) <= cutoffs[cid]:
                    matched.append(dict(f))
    elif kind == "task":
        base_tk = normalize_task_id(ident)
        for f in all_fragments:
            if base_tk in _frag_tasks(f):
                matched.append(dict(f))
    elif kind == "core":
        c_tasks = core_to_tasks.get(ident) or set()
        for f in all_fragments:
            if ident in _frag_cores(f) or (set(_frag_tasks(f)) & c_tasks):
                matched.append(dict(f))
    return matched


def compute_d_before_inv(
    target_key: str,
    accepted_at_ns: int,
    scope_frags: Iterable[Mapping[str, Any]],
) -> int:
    """Count fragments in ``scope_frags`` strictly chronologically between ``target_key`` and ``accepted_at_ns``."""
    ordered = chronological_order(scope_frags)
    target_idx = -1
    for idx, f in enumerate(ordered):
        cid, fid = _frag_chat_and_id(f)
        if canonical_fragment_key(cid, fid) == target_key:
            target_idx = idx
            break
    if target_idx < 0:
        return 0
    count = 0
    for f in ordered[target_idx + 1 :]:
        if fragment_timestamp_ns(f) < accepted_at_ns:
            count += 1
    return count


def compute_target_snapshot_by_scope(
    *,
    target_chat: str,
    target_frag: Mapping[str, Any],
    from_chat: str,
    same_chat: bool,
    via_inheritance: bool,
    tasks_at_accept: list[str],
    affected_cores: list[str],
    accepted_at_ns: int,
    all_fragments: Iterable[Mapping[str, Any]],
    core_to_tasks: Mapping[str, set[str]],
    task_statuses: Mapping[str, str],
    w_frag_resolver: Callable[[str, Mapping[str, Any], Sequence[Mapping[str, Any]]], int] | None = None,
    effective_cutoffs_by_chat: Mapping[str, Mapping[str, int]] | None = None,
) -> dict[str, dict[str, int]]:
    """Capture frozen ``{scope_key: {w_frag, f_at_inv, d_before_inv}}`` BEFORE excluding ``target_frag``."""
    target_fid = str(target_frag.get("id") or "").strip()
    target_key = canonical_fragment_key(target_chat, target_fid)
    all_list = [dict(f) for f in all_fragments]
    # Ensure target_frag itself is present in the snapshot pool (e.g., same-batch earlier fragment).
    if not any(canonical_fragment_key(*_frag_chat_and_id(f)) == target_key for f in all_list):
        t_copy = dict(target_frag)
        t_copy.setdefault("chat_id", target_chat)
        all_list.append(t_copy)

    scope_keys: list[str] = [f"chat:{target_chat}"]
    if via_inheritance and f"chat:{from_chat}" not in scope_keys:
        scope_keys.append(f"chat:{from_chat}")
    for tk in tasks_at_accept:
        sk = f"task:{tk}"
        if sk not in scope_keys:
            scope_keys.append(sk)
    for cr in affected_cores:
        sk = f"core:{cr}"
        if sk not in scope_keys:
            scope_keys.append(sk)

    old_tasks = _frag_tasks(target_frag)
    old_direct_cores = _frag_cores(target_frag)

    def default_w_frag(sk: str, frag: Mapping[str, Any]) -> int:
        if w_frag_resolver is not None:
            return max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, int(w_frag_resolver(sk, frag, all_list))))
        override = frag.get("weight_override")
        if override is not None and not isinstance(override, bool):
            return max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, int(override)))
        w_val = frag.get("w_frag")
        if isinstance(w_val, int) and not isinstance(w_val, bool):
            return max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, w_val))
        return max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, int(frag.get("importance") or 0)))

    snapshots: dict[str, dict[str, int]] = {}
    for sk in scope_keys:
        w_val = default_w_frag(sk, target_frag)
        closed_core = False
        if sk.startswith("core:"):
            cid = sk.split(":", 1)[1]
            closed_core = is_closed_in_core(
                old_tasks,
                old_direct_cores,
                cid,
                core_to_tasks.get(cid) or (),
                task_statuses,
            )
        f_val = shelf_for_weight(w_val, closed_in_core=closed_core)
        s_frags = _scope_fragments(
            sk,
            all_list,
            core_to_tasks=core_to_tasks,
            effective_cutoffs_by_chat=effective_cutoffs_by_chat,
        )
        d_before = compute_d_before_inv(target_key, accepted_at_ns, s_frags)
        snapshots[sk] = {
            "w_frag": w_val,
            "f_at_inv": f_val,
            "d_before_inv": d_before,
        }
    return snapshots


@dataclass
class PreparedMarkItem:
    """Validated ``chat_mark`` item enriched with auto-inherited cores, ``accepted_at_ns``, and edges."""

    frag_id: str
    accepted_at_ns: int
    cores: list[str]
    inherited_cores: list[str]
    invalidation_edges: list[dict[str, Any]]


def _format_active_hints(active_hints: Iterable[str] | None) -> str:
    hints = [str(h).strip() for h in (active_hints or ()) if str(h).strip()]
    if not hints:
        return ""
    shown = hints[:MAX_ERROR_HINT_ITEMS]
    suffix = f" (+{len(hints) - len(shown)} more)" if len(hints) > len(shown) else ""
    return f" Active fragments in current chat/task: {', '.join(shown)}{suffix}."


def validate_and_prepare_invalidations(
    *,
    from_chat: str,
    mark_items: list[dict[str, Any]],
    existing_fragments: Mapping[str, Mapping[str, Any]],
    existing_task_ids: set[str],
    visible_core_ids: set[str],
    task_to_visible_cores: Mapping[str, set[str]],
    core_to_tasks: Mapping[str, set[str]],
    task_statuses: Mapping[str, str],
    effective_cutoffs: Mapping[str, int] | None = None,
    effective_cutoffs_by_chat: Mapping[str, Mapping[str, int]] | None = None,
    w_frag_resolver: Callable[[str, Mapping[str, Any], Sequence[Mapping[str, Any]]], int] | None = None,
    active_hints: Iterable[str] | None = None,
    prev_max_ns: int = 0,
) -> list[PreparedMarkItem]:
    """Atomically validate all ``invalidates`` entries across ``mark_items`` (§3.1 & §5.1.1).

    Checks in strict order before mutating anything:
    1. Reject ``"why"`` or malformed refs; verify target exists (earlier in project or earlier in batch).
    2. Forbid self-references, forward references, and cycles inside ``mark_items``.
    3. Verify every task ID in ``mark_items`` exists in ``existing_task_ids`` (not format-only).
    4. Run ``scope guard`` STRICTLY BEFORE direct ``Core`` auto-inheritance.
    5. Apply direct ``Core`` auto-inheritance STRICTLY AFTER ``scope guard`` (only on independent
       intersection with that specific ``cr_C``, never via ``via_inheritance`` alone, never touching ``cr_D``).
    6. Capture ``target_snapshot_by_scope`` BEFORE excluding the invalidated fragment.
    """
    cutoffs = dict(effective_cutoffs or {})
    cutoffs_map = dict(effective_cutoffs_by_chat or {})
    if cutoffs and from_chat not in cutoffs_map:
        cutoffs_map[from_chat] = cutoffs

    # Index existing fragments under canonical "<chat>/<fr_id>" keys.
    known: dict[str, dict[str, Any]] = {}
    max_ns_seen = max(0, int(prev_max_ns or 0))
    for raw_key, frag in existing_fragments.items():
        cid, fid = _frag_chat_and_id(frag)
        if not cid and "/" in raw_key:
            cid, fid = raw_key.split("/", 1)
        key = canonical_fragment_key(cid, fid) if cid else raw_key
        f_copy = dict(frag)
        if cid:
            f_copy["chat_id"] = cid
        known[key] = f_copy
        ts = fragment_timestamp_ns(f_copy)
        if ts > max_ns_seen:
            max_ns_seen = ts

    # Pre-collect batch keys to detect self/forward/cycle references cleanly.
    batch_keys: list[str] = []
    batch_index: dict[str, int] = {}
    for idx, item in enumerate(mark_items):
        if not isinstance(item, Mapping):
            raise InvalidationRefused(f"mark[{idx}] must be an object")
        if "why" in item:
            raise InvalidationRefused("mark items must not include 'why' — put rationale in log")
        fid = str(item.get("id") or "").strip()
        if not _FRAG_ID_RE.fullmatch(fid):
            raise InvalidationRefused(f"mark[{idx}] has invalid fragment ID: {fid}")
        key = canonical_fragment_key(from_chat, fid)
        batch_keys.append(key)
        batch_index[key] = idx

    hint_tail = _format_active_hints(active_hints)
    prepared: list[PreparedMarkItem] = []
    # Simulated pool of fragments as batch items are accepted in order (atomic: only returned if all pass).
    pool: dict[str, dict[str, Any]] = dict(known)

    for idx, item in enumerate(mark_items):
        item_fid = str(item["id"]).strip()
        item_key = batch_keys[idx]

        raw_tasks = item.get("tasks") or []
        if not isinstance(raw_tasks, list):
            raise InvalidationRefused(f"mark[{idx}].tasks must be a list of task IDs")
        new_tasks_list: list[str] = []
        for raw_t in raw_tasks:
            if not isinstance(raw_t, str) or not _TASK_ID_RE.fullmatch(raw_t.strip()):
                raise InvalidationRefused(f"invalid task ID in mark[{idx}].tasks: {raw_t}")
            base_t = normalize_task_id(raw_t)
            if base_t not in existing_task_ids:
                raise InvalidationRefused(f"unknown task in project: {base_t}.{hint_tail}")
            if base_t not in new_tasks_list:
                new_tasks_list.append(base_t)
        new_tasks_set = set(new_tasks_list)

        raw_cores = item.get("cores") or []
        if not isinstance(raw_cores, list):
            raise InvalidationRefused(f"mark[{idx}].cores must be a list of core IDs")
        new_direct_cores_list: list[str] = []
        for raw_c in raw_cores:
            if not isinstance(raw_c, str) or not _CORE_ID_RE.fullmatch(raw_c.strip()):
                raise InvalidationRefused(f"invalid core ID in mark[{idx}].cores: {raw_c}")
            cid = raw_c.strip()
            if cid not in visible_core_ids:
                raise InvalidationRefused(f"unknown or hidden core in project: {cid}")
            if cid not in new_direct_cores_list:
                new_direct_cores_list.append(cid)

        raw_inv = item.get("invalidates")
        inv_refs: list[tuple[str, str]] = []
        if raw_inv is not None:
            if not isinstance(raw_inv, list):
                raise InvalidationRefused(f"mark[{idx}].invalidates must be a list of fragment IDs")
            seen_targets: set[str] = set()
            for entry in raw_inv:
                t_chat, t_fid = parse_invalidation_ref(entry, from_chat)
                t_key = canonical_fragment_key(t_chat, t_fid)
                if t_key == item_key:
                    raise InvalidationRefused(
                        f"fragment {item_fid} cannot invalidate itself ({t_key}).{hint_tail}",
                    )
                if t_key in batch_index:
                    if batch_index[t_key] >= idx:
                        raise InvalidationRefused(
                            f"fragment {item_fid} cannot invalidate a later or cyclic batch item ({t_key}).{hint_tail}",
                        )
                elif t_key not in known:
                    raise InvalidationRefused(
                        f"invalidation target does not exist in project: {t_key}.{hint_tail}",
                    )
                if t_key not in seen_targets:
                    seen_targets.add(t_key)
                    inv_refs.append((t_chat, t_fid))

        accepted_ns = next_accepted_at_ns(max_ns_seen)
        max_ns_seen = accepted_ns

        # Preserve pre-inheritance direct cores so scope guard runs STRICTLY BEFORE auto-inheritance.
        initial_new_direct_cores = set(new_direct_cores_list)
        initial_new_task_cores: set[str] = set()
        for t in new_tasks_set:
            initial_new_task_cores.update(task_to_visible_cores.get(t, ()))
        initial_new_all_cores = initial_new_direct_cores | initial_new_task_cores

        effective_cores = list(new_direct_cores_list)
        inherited_cores: list[str] = []
        edges: list[dict[str, Any]] = []

        for t_chat, t_fid in inv_refs:
            t_key = canonical_fragment_key(t_chat, t_fid)
            old_frag = pool[t_key]

            old_tasks = set(_frag_tasks(old_frag)) & existing_task_ids
            old_direct_cores = {c for c in _frag_cores(old_frag) if c in visible_core_ids}
            old_task_cores: set[str] = set()
            for t in old_tasks:
                old_task_cores.update(task_to_visible_cores.get(t, ()))
            old_all_cores = old_direct_cores | old_task_cores

            same_chat = from_chat == t_chat
            shared_tasks = sorted(old_tasks & new_tasks_set)
            shared_visible_cores = sorted(old_all_cores & initial_new_all_cores)
            old_turns = _frag_turns(old_frag)
            via_inheritance = (
                (not same_chat)
                and (t_chat in cutoffs)
                and bool(old_turns)
                and (max(old_turns) <= cutoffs[t_chat])
            )

            # Scope guard STRICTLY BEFORE direct Core auto-inheritance (§3.1).
            if not (same_chat or shared_tasks or shared_visible_cores or via_inheritance):
                raise InvalidationRefused(
                    f"scope guard refused invalidation of {t_key}: no shared chat, existing task, "
                    f"visible core, or inherited slice.{hint_tail}",
                )

            # Direct Core auto-inheritance STRICTLY AFTER scope guard (§5.1.1).
            edge_inherited_cores: list[str] = []
            for cr_c in sorted(old_direct_cores):
                old_has_task_in_c = any(cr_c in task_to_visible_cores.get(t, ()) for t in old_tasks)
                if old_has_task_in_c:
                    continue
                # Independent intersection specifically with cr_c (via_inheritance alone does NOT qualify).
                indep_with_c = (
                    same_chat
                    or (cr_c in initial_new_direct_cores)
                    or any(cr_c in task_to_visible_cores.get(t, ()) for t in new_tasks_set)
                )
                if indep_with_c:
                    if cr_c not in effective_cores:
                        effective_cores.append(cr_c)
                    if cr_c not in inherited_cores:
                        inherited_cores.append(cr_c)
                    edge_inherited_cores.append(cr_c)

            direct_cores_at_accept = sorted(
                old_direct_cores & (initial_new_direct_cores | set(edge_inherited_cores)),
            )
            tasks_at_accept = shared_tasks

            affected_cores_set: set[str] = set(direct_cores_at_accept)
            for tk in tasks_at_accept:
                affected_cores_set.update(task_to_visible_cores.get(tk, ()))
            if same_chat:
                affected_cores_set.update(old_all_cores)
            affected_cores = sorted(affected_cores_set & visible_core_ids)

            snapshots = compute_target_snapshot_by_scope(
                target_chat=t_chat,
                target_frag=old_frag,
                from_chat=from_chat,
                same_chat=same_chat,
                via_inheritance=via_inheritance,
                tasks_at_accept=tasks_at_accept,
                affected_cores=affected_cores,
                accepted_at_ns=accepted_ns,
                all_fragments=pool.values(),
                core_to_tasks=core_to_tasks,
                task_statuses=task_statuses,
                w_frag_resolver=w_frag_resolver,
                effective_cutoffs_by_chat=cutoffs_map,
            )

            edges.append({
                "from_chat": from_chat,
                "from_frag": item_fid,
                "target": t_key,
                "tasks_at_accept": tasks_at_accept,
                "direct_cores_at_accept": direct_cores_at_accept,
                "same_chat": same_chat,
                "via_inheritance": via_inheritance,
                "accepted_at_ns": accepted_ns,
                "target_snapshot_by_scope": snapshots,
            })

        prepared.append(
            PreparedMarkItem(
                frag_id=item_fid,
                accepted_at_ns=accepted_ns,
                cores=effective_cores,
                inherited_cores=inherited_cores,
                invalidation_edges=edges,
            ),
        )
        # Add newly validated item to simulated pool for subsequent items in the same batch.
        sim_item = dict(item)
        sim_item["chat_id"] = from_chat
        sim_item["tasks"] = new_tasks_list
        sim_item["cores"] = effective_cores
        sim_item["accepted_at_ns"] = accepted_ns
        sim_item["invalidation_edges"] = edges
        pool[item_key] = sim_item

    return prepared


# ---------------------------------------------------------------------------
# §3.1: Total select_anchor_snapshot (all 3 branches)
# ---------------------------------------------------------------------------


def _normalize_snap(raw: Mapping[str, Any]) -> dict[str, int]:
    return {
        "w_frag": max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, int(raw.get("w_frag") or 0))),
        "f_at_inv": max(MIN_WEIGHT_VALUE, min(MAX_WEIGHT_VALUE, int(raw.get("f_at_inv") or 0))),
        "d_before_inv": max(0, int(raw.get("d_before_inv") or 0)),
    }


def select_anchor_snapshot(
    edge: Mapping[str, Any],
    scope_key: str,
    *,
    core_task_ids: Iterable[str] | None = None,
) -> dict[str, int]:
    """Total selector of the frozen anchor snapshot ``{w_frag, f_at_inv, d_before_inv}`` (§3.1).

    Never recomputes ``P_at_inv`` from mutated live features:
    1. Exact ``scope_key`` in ``target_snapshot_by_scope`` → direct hit.
    2. Descendant ``chat:<D>`` without exact key:
       - ``same_chat`` or ``via_inheritance`` → ``chat:<from>`` (fallback ``chat:<old>``);
       - cross-chat task/core invalidation → ``chat:<old>``.
    3. ``core:<cr_Z>`` linked to task ``tk_X`` *after* invalidation:
       - pick ONE whole frozen ``task:<tk>`` snapshot among ``tasks_at_accept`` belonging
         to ``cr_Z`` maximizing ``P_at_inv``, tie-break ``task_id asc``.
    """
    raw_snaps = edge.get("target_snapshot_by_scope")
    snaps: Mapping[str, Any] = raw_snaps if isinstance(raw_snaps, Mapping) else {}

    # Branch 1: exact match.
    direct = snaps.get(scope_key)
    if isinstance(direct, Mapping):
        return _normalize_snap(direct)

    target_ref = str(edge.get("target") or "").strip()
    target_chat = target_ref.split("/", 1)[0] if "/" in target_ref else ""
    from_chat = str(edge.get("from_chat") or "").strip()

    # Branch 2: descendant chat:<D> without exact key.
    if scope_key.startswith("chat:"):
        if edge.get("same_chat") or edge.get("via_inheritance"):
            for cand_key in (f"chat:{from_chat}", f"chat:{target_chat}"):
                cand = snaps.get(cand_key)
                if isinstance(cand, Mapping):
                    return _normalize_snap(cand)
        else:
            for cand_key in (f"chat:{target_chat}", f"chat:{from_chat}"):
                cand = snaps.get(cand_key)
                if isinstance(cand, Mapping):
                    return _normalize_snap(cand)

    # Branch 3: core:<cr_Z> linked after invalidation.
    if scope_key.startswith("core:"):
        allowed_tasks = (
            {normalize_task_id(t) for t in core_task_ids if t}
            if core_task_ids is not None
            else None
        )
        candidates: list[tuple[float, str, dict[str, int]]] = []
        for raw_tk in edge.get("tasks_at_accept") or ():
            tk = normalize_task_id(str(raw_tk))
            if not tk:
                continue
            if allowed_tasks is not None and tk not in allowed_tasks:
                continue
            snap_raw = snaps.get(f"task:{tk}")
            if isinstance(snap_raw, Mapping):
                snap = _normalize_snap(snap_raw)
                p_at_inv = decay_score(snap["w_frag"], snap["d_before_inv"], shelf=snap["f_at_inv"])
                candidates.append((-p_at_inv, tk, snap))
        if candidates:
            candidates.sort(key=lambda x: (x[0], x[1]))
            return candidates[0][2]

    # Defensive total fallback (deterministic order).
    for cand_key in (f"chat:{target_chat}", f"chat:{from_chat}"):
        cand = snaps.get(cand_key)
        if isinstance(cand, Mapping):
            return _normalize_snap(cand)
    for k in sorted(snaps):
        cand = snaps.get(k)
        if isinstance(cand, Mapping):
            return _normalize_snap(cand)
    return {"w_frag": 0, "f_at_inv": 0, "d_before_inv": 0}


# ---------------------------------------------------------------------------
# §5.2: P_inv decay and admission gate
# ---------------------------------------------------------------------------


def compute_p_inv(anchor_snapshot: Mapping[str, Any], d_inv: int) -> float | None:
    """Compute invalidated decay score ``P_inv(d_inv)`` (§5.2).

    - ``W_frag_at_inv == 0`` → ``None`` (permanently excluded, even inside ``focus``).
    - ``W_frag_at_inv in {1, 2}`` → ``0.0``.
    - ``W_frag_at_inv in {3, 4, 5, 6}`` → ``P_at_inv / (1 + d_inv / 15)`` (shelf dropped to 0).
    """
    snap = _normalize_snap(anchor_snapshot)
    w_at_inv = snap["w_frag"]
    if w_at_inv <= 0:
        return None
    if w_at_inv < MIN_INV_DECAY_WEIGHT:
        return 0.0
    p_at_inv = decay_score(w_at_inv, snap["d_before_inv"], shelf=snap["f_at_inv"])
    return p_at_inv / (1.0 + max(0, int(d_inv)) / INV_DECAY_HALF_LIFE_STEPS)


def is_invalidated_admitted(
    anchor_snapshot: Mapping[str, Any],
    d_inv: int,
    fb_frag: float = 0.0,
) -> tuple[bool, float]:
    """Check unified admission ``P_inv + fb_frag >= 0.5`` for a suppressed fragment (§5.2).

    Returns ``(admitted, p_inv_value)``. ``W == 0`` always returns ``(False, 0.0)``.
    """
    p_inv = compute_p_inv(anchor_snapshot, d_inv)
    if p_inv is None:
        return False, 0.0
    return (p_inv + float(fb_frag)) >= MIN_LOG_SCORE, p_inv


# ---------------------------------------------------------------------------
# §5.1.2–5.1.4: Contour invalidation status & footnote / inline-log separation
# ---------------------------------------------------------------------------


@dataclass
class InvalidationStatus:
    """Evaluated invalidation state of one fragment in a specific reading scope."""

    suppressed: bool
    completing_edge: dict[str, Any] | None = None
    t_inv_ns: int = 0
    inline_replacements: list[dict[str, Any]] = field(default_factory=list)
    passive_footnotes: list[dict[str, Any]] = field(default_factory=list)


def _edge_from_frag(edge: Mapping[str, Any]) -> str:
    return str(edge.get("from_frag") or edge.get("from_fragment") or "").strip()


def _is_edge_revoked(edge: Mapping[str, Any], revocations_by_from: Mapping[str, set[str]]) -> bool:
    from_chat = str(edge.get("from_chat") or "").strip()
    from_frag = _edge_from_frag(edge)
    target = str(edge.get("target") or "").strip()
    if not from_chat or not from_frag or not target:
        return False
    from_key = canonical_fragment_key(from_chat, from_frag)
    return target in revocations_by_from.get(from_key, set())


def collect_revocations(fragments: Iterable[Mapping[str, Any]], *, default_chat: str = "") -> dict[str, set[str]]:
    """Map ``"<from_chat>/<from_frag>" -> {canonical_target, ...}`` for all operator revocations."""
    out: dict[str, set[str]] = {}
    for frag in fragments:
        cid, fid = _frag_chat_and_id(frag, default_chat)
        if not cid or not fid:
            continue
        rev_list = frag.get("revoked_invalidations") or ()
        if not isinstance(rev_list, list):
            continue
        from_key = canonical_fragment_key(cid, fid)
        targets: set[str] = set()
        for entry in rev_list:
            raw_t = entry.get("target") if isinstance(entry, Mapping) else entry
            if isinstance(raw_t, str) and raw_t.strip():
                t = raw_t.strip()
                targets.add(t if "/" in t else canonical_fragment_key(cid, t))
        if targets:
            out[from_key] = targets
    return out


def _resolve_active_chain(
    start_key: str,
    suppressing_edges_fn: Callable[[str], list[dict[str, Any]]],
) -> list[str]:
    """Follow ``A <- B <- C`` chains to active head(s) strictly within the evaluated contour."""
    chain = [start_key]
    visited = {start_key}
    cur = start_key
    while True:
        nxt_edges = suppressing_edges_fn(cur)
        if not nxt_edges:
            break
        nxt_key = ""
        for e in sorted(nxt_edges, key=lambda x: int(x.get("accepted_at_ns") or 0)):
            fc = str(e.get("from_chat") or "").strip()
            ff = _edge_from_frag(e)
            cand = canonical_fragment_key(fc, ff) if fc and ff else ""
            if cand and cand not in visited:
                nxt_key = cand
                break
        if not nxt_key:
            break
        visited.add(nxt_key)
        chain.append(nxt_key)
        cur = nxt_key
    return chain


def _earliest_covering_edge(edges: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not edges:
        return None
    return min(
        edges,
        key=lambda e: (
            int(e.get("accepted_at_ns") or 0),
            str(e.get("from_chat") or ""),
            _edge_from_frag(e),
        ),
    )


def evaluate_invalidation_status(
    *,
    target_frag: Mapping[str, Any],
    target_chat: str,
    scope_key: str,
    all_edges: Iterable[Mapping[str, Any]],
    revocations_by_from: Mapping[str, set[str]] | None = None,
    visible_core_ids: set[str] | None = None,
    core_to_tasks: Mapping[str, set[str]] | None = None,
    line_chats: set[str] | None = None,
    allowed_cutoffs: Mapping[str, int] | None = None,
    fragments_by_key: Mapping[str, Mapping[str, Any]] | None = None,
    suppressed_in_scope: set[str] | None = None,
) -> InvalidationStatus:
    """Evaluate suppression, completing edge, inline replacements, and passive footnotes (§5.1.2–5.1.4).

    - ``scope_key``: ``"task:<tk>"``, ``"core:<cr>"``, or ``"chat:<ag_target>"``.
    - ``line_chats``: for ``scope_key == "chat:<ag_target>"``, set containing ``ag_target`` and
      every ancestor chat reachable in its lineage slice (so ``via_inheritance`` from a descendant
      suppresses ONLY when reading that descendant or its descendants, NEVER the living parent or sibling!).
    - ``allowed_cutoffs``: for ``scope_key == "chat:<ag_target>"``, ``{chat_id: effective_up_to_turn}``
      used to filter out post-cutoff edges from ancestor chats.
    """
    rev = revocations_by_from or {}
    vis_cores = visible_core_ids if visible_core_ids is not None else set(_frag_cores(target_frag))
    c2t = core_to_tasks or {}
    frags_map = fragments_by_key or {}
    sup_set = suppressed_in_scope

    target_fid = str(target_frag.get("id") or "").strip()
    target_key = canonical_fragment_key(target_chat, target_fid)
    scope_kind, _, scope_id = scope_key.partition(":")

    # Filter non-revoked edges pointing to any target (for chain resolution) and to target_key.
    active_by_target: dict[str, list[dict[str, Any]]] = {}
    for raw_e in all_edges:
        e = dict(raw_e)
        if _is_edge_revoked(e, rev):
            continue
        # For chat scope, filter out edges emitted by fragments beyond ancestor cutoff.
        if scope_kind == "chat" and allowed_cutoffs is not None:
            fc = str(e.get("from_chat") or "").strip()
            ff = _edge_from_frag(e)
            if fc in allowed_cutoffs and fc != scope_id:
                src_frag = frags_map.get(canonical_fragment_key(fc, ff))
                if src_frag is not None:
                    src_turns = _frag_turns(src_frag)
                    if src_turns and max(src_turns) > allowed_cutoffs[fc]:
                        continue
        tgt = str(e.get("target") or "").strip()
        if tgt:
            active_by_target.setdefault(tgt, []).append(e)

    incoming = active_by_target.get(target_key, [])
    if not incoming:
        return InvalidationStatus(suppressed=False)

    old_tasks = _frag_tasks(target_frag)
    old_direct_cores = [c for c in _frag_cores(target_frag) if c in vis_cores]
    reader_line = line_chats if line_chats is not None else {scope_id}

    def _suppressing_edges_for_node(node_key: str) -> list[dict[str, Any]]:
        if sup_set is not None and node_key not in sup_set:
            return []
        inc = active_by_target.get(node_key, [])
        if not inc:
            return []
        node_frag = frags_map.get(node_key)
        if scope_kind == "task":
            btk = normalize_task_id(scope_id)
            return [ed for ed in inc if btk in (ed.get("tasks_at_accept") or ())]
        if scope_kind == "core":
            cr_y = scope_id
            cr_tasks = c2t.get(cr_y) or set()
            if node_frag is not None:
                n_tasks = [t for t in _frag_tasks(node_frag) if t in cr_tasks]
                n_has_direct = cr_y in [c for c in _frag_cores(node_frag) if c in vis_cores]
                if n_tasks or n_has_direct:
                    cov_out: list[dict[str, Any]] = []
                    for tk in n_tasks:
                        cov_tk = [ed for ed in inc if tk in (ed.get("tasks_at_accept") or ())]
                        if not cov_tk:
                            return []
                        cov_out.extend(cov_tk)
                    if n_has_direct:
                        cov_d = [
                            ed for ed in inc
                            if (cr_y in (ed.get("direct_cores_at_accept") or ())) or bool(ed.get("same_chat"))
                        ]
                        if not cov_d:
                            return []
                        cov_out.extend(cov_d)
                    return cov_out
            return [
                ed for ed in inc
                if (cr_y in (ed.get("direct_cores_at_accept") or ()))
                or any(t in cr_tasks for t in (ed.get("tasks_at_accept") or ()))
            ]
        # scope_kind == "chat"
        sc_edges = [ed for ed in inc if bool(ed.get("same_chat"))]
        lin_edges = [
            ed for ed in inc
            if bool(ed.get("via_inheritance")) and str(ed.get("from_chat") or "").strip() in reader_line
        ]
        if node_frag is not None:
            n_tasks = _frag_tasks(node_frag)
            n_direct_cores = [c for c in _frag_cores(node_frag) if c in vis_cores]
            if not n_tasks and not n_direct_cores:
                return sc_edges + lin_edges
            cov_all: list[dict[str, Any]] = []
            all_n_cov = True
            for tk in n_tasks:
                cov_tk = [ed for ed in inc if tk in (ed.get("tasks_at_accept") or ())]
                if not cov_tk:
                    all_n_cov = False
                    break
                cov_all.extend(cov_tk)
            if all_n_cov:
                for cr in n_direct_cores:
                    cov_c = [
                        ed for ed in inc
                        if (cr in (ed.get("direct_cores_at_accept") or ())) or bool(ed.get("same_chat"))
                    ]
                    if not cov_c:
                        all_n_cov = False
                        break
                    cov_all.extend(cov_c)
            if sc_edges or lin_edges or all_n_cov:
                return sc_edges + lin_edges + (cov_all if all_n_cov else [])
            return []
        if sup_set is not None and node_key in sup_set:
            return sc_edges + lin_edges + [
                ed for ed in inc if ed.get("tasks_at_accept") or ed.get("direct_cores_at_accept")
            ]
        return sc_edges + lin_edges

    def make_replacement_info(edge: dict[str, Any], *, reason: str, inline_eligible: bool) -> dict[str, Any]:
        fc = str(edge.get("from_chat") or "").strip()
        ff = _edge_from_frag(edge)
        fkey = canonical_fragment_key(fc, ff)
        chain = _resolve_active_chain(fkey, _suppressing_edges_for_node)
        head_key = chain[-1]
        head_frag = frags_map.get(head_key)
        return {
            "from_key": fkey,
            "active_head": head_key,
            "chain": chain,
            "log": str(head_frag.get("log") or "") if head_frag is not None else "",
            "reason": reason,
            "inline_eligible": inline_eligible,
            "accepted_at_ns": int(edge.get("accepted_at_ns") or 0),
        }

    # --- Scope 1: task:<tk_X> ---
    if scope_kind == "task":
        base_tk = normalize_task_id(scope_id)
        covering = [e for e in incoming if base_tk in (e.get("tasks_at_accept") or ())]
        if covering:
            comp = _earliest_covering_edge(covering)
            assert comp is not None
            inlines = [
                make_replacement_info(e, reason=f"task:{base_tk}", inline_eligible=True)
                for e in sorted(covering, key=lambda x: int(x.get("accepted_at_ns") or 0))[:MAX_INLINE_REPLACEMENTS_COUNT]
            ]
            return InvalidationStatus(
                suppressed=True,
                completing_edge=comp,
                t_inv_ns=int(comp.get("accepted_at_ns") or 0),
                inline_replacements=inlines,
            )
        # Active in tk_X, but check if cancelled in a sibling task tk_A.
        other_task_edges = [e for e in incoming if e.get("tasks_at_accept")]
        inlines = []
        passive = []
        for e in sorted(other_task_edges, key=lambda x: int(x.get("accepted_at_ns") or 0)):
            other_tk = str((e.get("tasks_at_accept") or ("",))[0])
            info = make_replacement_info(e, reason=f"sibling_task:{other_tk}", inline_eligible=True)
            passive.append(info)
            if len(inlines) < MAX_INLINE_REPLACEMENTS_COUNT:
                inlines.append(info)
        return InvalidationStatus(suppressed=False, inline_replacements=inlines, passive_footnotes=passive)

    # --- Scope 2: core:<cr_Y> ---
    if scope_kind == "core":
        cr_y = scope_id
        cr_tasks = c2t.get(cr_y) or set()
        req_tasks = [t for t in old_tasks if t in cr_tasks]
        has_direct = cr_y in old_direct_cores

        contour_best: list[dict[str, Any]] = []
        covered_edges: list[dict[str, Any]] = []
        all_covered = bool(req_tasks or has_direct)

        for tk in req_tasks:
            cov = [e for e in incoming if tk in (e.get("tasks_at_accept") or ())]
            best = _earliest_covering_edge(cov)
            if best is None:
                all_covered = False
            else:
                contour_best.append(best)
                covered_edges.append(best)
        if has_direct:
            cov_d = [
                e for e in incoming
                if (cr_y in (e.get("direct_cores_at_accept") or ())) or bool(e.get("same_chat"))
            ]
            best_d = _earliest_covering_edge(cov_d)
            if best_d is None:
                all_covered = False
            else:
                contour_best.append(best_d)
                covered_edges.append(best_d)

        if all_covered and contour_best:
            comp = max(
                contour_best,
                key=lambda e: (
                    int(e.get("accepted_at_ns") or 0),
                    str(e.get("from_chat") or ""),
                    _edge_from_frag(e),
                ),
            )
            seen_fk: set[str] = set()
            inlines = []
            for e in sorted(covered_edges, key=lambda x: int(x.get("accepted_at_ns") or 0)):
                fk = canonical_fragment_key(str(e.get("from_chat") or ""), _edge_from_frag(e))
                if fk not in seen_fk and len(inlines) < MAX_INLINE_REPLACEMENTS_COUNT:
                    seen_fk.add(fk)
                    inlines.append(make_replacement_info(e, reason=f"core:{cr_y}", inline_eligible=True))
            return InvalidationStatus(
                suppressed=True,
                completing_edge=comp,
                t_inv_ns=int(comp.get("accepted_at_ns") or 0),
                inline_replacements=inlines,
            )

        # Partial coverage inside core: active with passive footnote + inline log of covering replacement.
        seen_fk = set()
        inlines = []
        passive = []
        for e in sorted(covered_edges, key=lambda x: int(x.get("accepted_at_ns") or 0)):
            fk = canonical_fragment_key(str(e.get("from_chat") or ""), _edge_from_frag(e))
            if fk in seen_fk:
                continue
            seen_fk.add(fk)
            info = make_replacement_info(e, reason=f"partial_core:{cr_y}", inline_eligible=True)
            passive.append(info)
            if len(inlines) < MAX_INLINE_REPLACEMENTS_COUNT:
                inlines.append(info)
        return InvalidationStatus(suppressed=False, inline_replacements=inlines, passive_footnotes=passive)

    # --- Scope 3: chat:<ag_target> ---
    same_chat_edges = [e for e in incoming if bool(e.get("same_chat"))]
    lineage_in_line = [
        e for e in incoming
        if bool(e.get("via_inheritance")) and str(e.get("from_chat") or "").strip() in reader_line
    ]
    descendant_only_edges = [
        e for e in incoming
        if bool(e.get("via_inheritance")) and str(e.get("from_chat") or "").strip() not in reader_line
    ]

    # Case 1: fr_old has NO tasks and NO direct visible cores (free brainstorm).
    if not old_tasks and not old_direct_cores:
        direct_suppressors = same_chat_edges + lineage_in_line
        if direct_suppressors:
            comp = _earliest_covering_edge(direct_suppressors)
            assert comp is not None
            inlines = [
                make_replacement_info(e, reason="chat", inline_eligible=True)
                for e in sorted(direct_suppressors, key=lambda x: int(x.get("accepted_at_ns") or 0))[:MAX_INLINE_REPLACEMENTS_COUNT]
            ]
            return InvalidationStatus(
                suppressed=True,
                completing_edge=comp,
                t_inv_ns=int(comp.get("accepted_at_ns") or 0),
                inline_replacements=inlines,
            )
        # Reading living parent or sibling fork: 100% ACTIVE; descendant-only note is strictly excluded from inline log!
        passive = [
            make_replacement_info(e, reason="descendant_only", inline_eligible=False)
            for e in sorted(descendant_only_edges, key=lambda x: int(x.get("accepted_at_ns") or 0))
        ]
        return InvalidationStatus(suppressed=False, inline_replacements=[], passive_footnotes=passive)

    # Case 2: fr_old is bound to tasks and/or direct visible cores.
    contour_best = []
    any_contour_edges: list[dict[str, Any]] = []
    all_contours_covered = True
    for tk in old_tasks:
        cov = [e for e in incoming if tk in (e.get("tasks_at_accept") or ())]
        best = _earliest_covering_edge(cov)
        if best is None:
            all_contours_covered = False
        else:
            contour_best.append(best)
            any_contour_edges.append(best)
    for cr in old_direct_cores:
        cov_c = [
            e for e in incoming
            if (cr in (e.get("direct_cores_at_accept") or ())) or bool(e.get("same_chat"))
        ]
        best_c = _earliest_covering_edge(cov_c)
        if best_c is None:
            all_contours_covered = False
        else:
            contour_best.append(best_c)
            any_contour_edges.append(best_c)

    suppressing_candidates: list[dict[str, Any]] = []
    if same_chat_edges:
        best_sc = _earliest_covering_edge(same_chat_edges)
        if best_sc is not None:
            suppressing_candidates.append(best_sc)
    if lineage_in_line:
        best_lin = _earliest_covering_edge(lineage_in_line)
        if best_lin is not None:
            suppressing_candidates.append(best_lin)
    if all_contours_covered and contour_best:
        completing_all = max(
            contour_best,
            key=lambda e: (
                int(e.get("accepted_at_ns") or 0),
                str(e.get("from_chat") or ""),
                _edge_from_frag(e),
            ),
        )
        suppressing_candidates.append(completing_all)

    if suppressing_candidates:
        comp = _earliest_covering_edge(suppressing_candidates)
        assert comp is not None
        rep_pool = same_chat_edges + lineage_in_line + any_contour_edges
        seen_fk = set()
        inlines = []
        for e in sorted(rep_pool, key=lambda x: int(x.get("accepted_at_ns") or 0)):
            fk = canonical_fragment_key(str(e.get("from_chat") or ""), _edge_from_frag(e))
            if fk not in seen_fk and len(inlines) < MAX_INLINE_REPLACEMENTS_COUNT:
                seen_fk.add(fk)
                inlines.append(make_replacement_info(e, reason="chat", inline_eligible=True))
        return InvalidationStatus(
            suppressed=True,
            completing_edge=comp,
            t_inv_ns=int(comp.get("accepted_at_ns") or 0),
            inline_replacements=inlines,
        )

    # Active in living parent / sibling (partial coverage or zero-coverage via_inheritance).
    seen_fk = set()
    inlines = []
    passive = []
    for e in sorted(any_contour_edges, key=lambda x: int(x.get("accepted_at_ns") or 0)):
        fk = canonical_fragment_key(str(e.get("from_chat") or ""), _edge_from_frag(e))
        if fk in seen_fk:
            continue
        seen_fk.add(fk)
        tks = e.get("tasks_at_accept") or ()
        crs = e.get("direct_cores_at_accept") or ()
        label = f"task:{tks[0]}" if tks else (f"core:{crs[0]}" if crs else "partial")
        info = make_replacement_info(e, reason=label, inline_eligible=True)
        passive.append(info)
        if len(inlines) < MAX_INLINE_REPLACEMENTS_COUNT:
            inlines.append(info)

    # Zero-coverage descendant-only edges (tasks_at_accept == [] and direct_cores_at_accept == [])
    # get at most a 1-line passive footnote STRICTLY EXCLUDED from inline_replacements (§5.1.2-5.1.3).
    for e in sorted(descendant_only_edges, key=lambda x: int(x.get("accepted_at_ns") or 0)):
        if e.get("tasks_at_accept") or e.get("direct_cores_at_accept"):
            continue
        fk = canonical_fragment_key(str(e.get("from_chat") or ""), _edge_from_frag(e))
        if fk in seen_fk:
            continue
        seen_fk.add(fk)
        passive.append(make_replacement_info(e, reason="descendant_only_empty_coverage", inline_eligible=False))

    return InvalidationStatus(suppressed=False, inline_replacements=inlines, passive_footnotes=passive)


# ---------------------------------------------------------------------------
# §3.2: Operator-only PATCH validation (weight_override & revoked_invalidations)
# ---------------------------------------------------------------------------


def validate_operator_patch(
    body: Mapping[str, Any],
    fragment: Mapping[str, Any],
    *,
    default_chat: str,
    stamp: str = "",
) -> dict[str, Any]:
    """Validate Stage 2 operator-only PATCH fields (``weight_override``, ``revoked_invalidations``) (§3.2).

    - ``weight_override``: ``int`` in ``0..6`` or ``None`` (never mutates raw agent ``importance``).
    - Legacy UI ``importance``: when ``weight_override`` is omitted and ``importance`` is supplied,
      maps ``importance`` (``0..6``) onto ``weight_override`` while leaving raw ``fragment["importance"]`` intact.
    - ``revoked_invalidations``: list of targets (``"fr_04"`` / ``"<chat>/fr_06"`` or
      ``{"target": ..., "revoked_by"?: ...}``) that MUST match existing ``invalidation_edges``
      of ``fragment``; merged idempotently with any existing revocations.
    """
    updates: dict[str, Any] = {}

    if "weight_override" in body:
        raw_wo = body["weight_override"]
        if raw_wo is None:
            updates["weight_override"] = None
        elif isinstance(raw_wo, bool) or not isinstance(raw_wo, int) or raw_wo < MIN_WEIGHT_VALUE or raw_wo > MAX_WEIGHT_VALUE:
            raise InvalidationRefused(
                f"weight_override must be an integer {MIN_WEIGHT_VALUE}..{MAX_WEIGHT_VALUE} or null",
            )
        else:
            updates["weight_override"] = raw_wo
    elif "importance" in body:
        # Backward-compatibility mapping for legacy UI PATCH: writes weight_override, preserves raw importance.
        raw_imp = body["importance"]
        if isinstance(raw_imp, bool) or not isinstance(raw_imp, int) or raw_imp < MIN_WEIGHT_VALUE or raw_imp > MAX_WEIGHT_VALUE:
            raise InvalidationRefused(
                f"importance override must be an integer {MIN_WEIGHT_VALUE}..{MAX_WEIGHT_VALUE}",
            )
        updates["weight_override"] = raw_imp

    if "revoked_invalidations" in body:
        raw_rev = body["revoked_invalidations"]
        if not isinstance(raw_rev, list):
            raise InvalidationRefused("revoked_invalidations must be a list")

        edge_targets: set[str] = set()
        for e in fragment.get("invalidation_edges") or ():
            if isinstance(e, Mapping) and e.get("target"):
                t = str(e["target"]).strip()
                edge_targets.add(t if "/" in t else canonical_fragment_key(default_chat, t))
        for r in fragment.get("invalidates") or ():
            if isinstance(r, str) and r.strip():
                t = r.strip()
                edge_targets.add(t if "/" in t else canonical_fragment_key(default_chat, t))

        existing_map: dict[str, dict[str, str]] = {}
        for prev in fragment.get("revoked_invalidations") or ():
            if isinstance(prev, Mapping) and prev.get("target"):
                pt = str(prev["target"]).strip()
                pt_canon = pt if "/" in pt else canonical_fragment_key(default_chat, pt)
                existing_map[pt_canon] = {
                    "target": pt_canon,
                    "revoked_at": str(prev.get("revoked_at") or stamp),
                    "revoked_by": str(prev.get("revoked_by") or "operator"),
                }

        for entry in raw_rev:
            if isinstance(entry, Mapping):
                raw_t = entry.get("target")
                revoked_by = str(entry.get("revoked_by") or "operator").strip() or "operator"
                revoked_at = str(entry.get("revoked_at") or stamp)
            else:
                raw_t = entry
                revoked_by = "operator"
                revoked_at = stamp
            t_chat, t_fid = parse_invalidation_ref(raw_t, default_chat)
            canon = canonical_fragment_key(t_chat, t_fid)
            if canon not in edge_targets:
                raise InvalidationRefused(
                    f"cannot revoke invalidation of {canon}: not present in fragment invalidation_edges",
                )
            if canon not in existing_map:
                existing_map[canon] = {
                    "target": canon,
                    "revoked_at": revoked_at,
                    "revoked_by": revoked_by,
                }

        updates["revoked_invalidations"] = [existing_map[k] for k in sorted(existing_map)]

    return updates
