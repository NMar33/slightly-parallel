"""Stage 2 Wave 2b: Memory Context packing engine, stateless explore=δ, renderer, and read_id registry.

Implements §6.1 (operational ``read_id`` slice registry), §6.3 (items 3–5: unified
``S² / (Δtokens)^0.4`` heap with reverse dependency index, ``bare_log_cap`` freeing,
inline replacement collapsing, and stateless 2-bucket ``explore = δ``), and §6.4
(chronological render, ``expand`` footer offers, and atomic step rollback to guarantee
``estimate_tokens(packet) <= budget``).

Does NOT import ``memory_pack_candidates``; accepts a pre-built ``bundle: Mapping[str, Any]``.
"""

from __future__ import annotations

import hashlib
import heapq
import math
import secrets
import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import chatmemory, chatstore, memory_index

# ---------------------------------------------------------------------------
# Constants (named for refactoring_budget.py compliance)
# ---------------------------------------------------------------------------

MIN_BUDGET_TOKENS = 1500
MIN_RANK_DELTA_TOKENS = 1
BARE_LOG_CAP_RATIO = 0.35
RANK_COST_EXPONENT = 0.4

DELTA_LEVEL_LOG = 2.0
DELTA_LEVEL_QUOTES = 1.0
DELTA_LEVEL_HIGHLIGHTS = 0.5
DELTA_LEVEL_WORK_DESC = 0.5
DELTA_LEVEL_FULL = 0.0
DELTA_LEVEL_WORK_FULL = 0.0

B1_JITTER_BASE = 0.85
B1_JITTER_SPAN = 0.30
B2_RANK_EXPONENT = 0.35
B2_JITTER_BASE = 0.15

MAX_FOOTER_OFFER_ITEMS = 8
MAX_OPERATIONAL_READ_SLICES = 2048
HTTP_CONFLICT_CODE = 409
HTTP_FORBIDDEN_CODE = 403
HTTP_UNPROCESSABLE_CODE = 422
READ_ID_RANDOM_BYTES = 6
SHA256_U01_BYTES = 8
DISCLAIMER_AGENT = chatmemory.DISCLAIMER_AGENT

STEP_KIND_FRAG_LOG = "frag_log"
STEP_KIND_MSG_HL = "msg_hl"
STEP_KIND_MSG_FULL = "msg_full"
STEP_KIND_WORK_DESC = "work_desc"
STEP_KIND_WORK_FULL = "work_full"


class SliceExpiredError(ValueError):
    """Raised when an operational ``read_id`` slice is missing, expired, or invalidated."""

    def __init__(self, message: str, *, status_code: int = HTTP_CONFLICT_CODE) -> None:
        super().__init__(message)
        self.status_code = status_code


class SliceAccessError(SliceExpiredError):
    """Raised when another chat attempts to use a ``read_id`` owned by a different caller (HTTP 403)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=HTTP_FORBIDDEN_CODE)


class SliceOutOfBoundsError(SliceExpiredError):
    """Raised when ``expand`` requests turns or a fragment beyond the ``read_id`` historical cutoff (HTTP 422)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=HTTP_UNPROCESSABLE_CODE)


# ---------------------------------------------------------------------------
# §6.1: Operational read_id registry (bounded thread-safe LRU, decoupled from telemetry)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OperationalReadSlice:
    """Short-lived operational slice record for ``chat_memory(expand=..., read_id=...)``."""

    read_id: str
    caller_chat: str
    project: str
    target_kind: str
    access_epoch: int
    allowed_cutoffs: dict[str, int]


_slices_lock = threading.Lock()
_slices_by_root: dict[Path, OrderedDict[str, OperationalReadSlice]] = {}


def _root_key(data_root: str | Path) -> Path:
    return Path(data_root).resolve()


def clear_read_slices(data_root: str | Path | None = None) -> None:
    """Clear stored operational read slices (all roots or one root; useful for tests/restarts)."""
    with _slices_lock:
        if data_root is None:
            _slices_by_root.clear()
        else:
            _slices_by_root.pop(_root_key(data_root), None)


def register_read_slice(
    data_root: str | Path,
    *,
    caller_chat: str,
    project: str,
    target_kind: str,
    access_epoch: int,
    allowed_cutoffs: Mapping[str, int] | None,
    read_id: str = "",
) -> str:
    """Register an operational ``read_id`` (``mr_<12 hex>``) in the bounded LRU store."""
    rid = (read_id or "").strip() or f"mr_{secrets.token_hex(READ_ID_RANDOM_BYTES)}"
    cutoffs = {
        str(k).strip(): int(v)
        for k, v in (allowed_cutoffs or {}).items()
        if str(k).strip() and isinstance(v, int) and not isinstance(v, bool)
    }
    entry = OperationalReadSlice(
        read_id=rid,
        caller_chat=str(caller_chat or "").strip(),
        project=str(project or "").strip(),
        target_kind=str(target_kind or "chat").strip(),
        access_epoch=int(access_epoch),
        allowed_cutoffs=cutoffs,
    )
    rkey = _root_key(data_root)
    with _slices_lock:
        lru = _slices_by_root.setdefault(rkey, OrderedDict())
        if rid in lru:
            lru.move_to_end(rid)
        lru[rid] = entry
        while len(lru) > MAX_OPERATIONAL_READ_SLICES:
            lru.popitem(last=False)
    return rid


def _evict_read_slice(rkey: Path, read_id: str) -> None:
    with _slices_lock:
        lru = _slices_by_root.get(rkey)
        if lru is not None:
            lru.pop(read_id, None)


def validate_expand_read_slice(
    data_root: str | Path,
    *,
    read_id: str,
    caller_chat: str,
    target_chat: str,
    requested_turns: Iterable[int] = (),
    fragment_max_turn: int | None = None,
    snapshot: memory_index.MemorySnapshot | None = None,
) -> dict[str, Any]:
    """Validate ``read_id`` on ``expand`` against owner, ``access_epoch``, project rights, and cutoffs (§6.1).

    Raises:
    - ``SliceExpiredError`` (HTTP 409) when the slice is missing/evicted, ``access_epoch`` changed,
      or the target chat was deleted/moved outside allowed projects;
    - ``SliceAccessError`` (HTTP 403) when ``caller_chat != stored.caller_chat``;
    - ``SliceOutOfBoundsError`` (HTTP 422) when any requested turn or ``fragment_max_turn``
      exceeds the historical cutoff ``T = stored.allowed_cutoffs[target_chat]`` (or target chat
      is outside the ``read_id`` chat lineage slice).
    """
    rid = (read_id or "").strip()
    caller = (caller_chat or "").strip()
    t_chat = (target_chat or "").strip()
    rkey = _root_key(data_root)
    with _slices_lock:
        lru = _slices_by_root.get(rkey)
        stored = lru.get(rid) if lru is not None else None
        if stored is not None and lru is not None:
            lru.move_to_end(rid)

    if stored is None:
        raise SliceExpiredError(
            f"slice_expired: read_id '{rid}' is unknown or expired — call memory_context again",
        )

    if not caller or caller != stored.caller_chat:
        raise SliceAccessError(
            f"slice_expired: read_id '{rid}' belongs to another chat, not '{caller}'",
        )

    # Check global access_epoch first: any chatmove/deletion/membership mutation invalidates read_id.
    snapshot = snapshot or memory_index.read_snapshot(rkey)
    current_epoch = snapshot.access_epoch
    if current_epoch != stored.access_epoch:
        _evict_read_slice(rkey, rid)
        raise SliceExpiredError(
            f"slice_expired: access_epoch changed ({stored.access_epoch} -> {current_epoch}) — call memory_context again",
        )

    # For target_kind == "chat", allowed_cutoffs is the complete whitelist {target_chat: MAX_TURN, **ancestors}.
    # Checking whitelist + cutoff BEFORE disk/project checks prevents an out-of-slice probe from evicting a valid read_id.
    if stored.target_kind == "chat":
        if t_chat not in stored.allowed_cutoffs:
            raise SliceOutOfBoundsError(
                f"slice_out_of_bounds: chat '{t_chat}' is outside read_id '{rid}' lineage slice",
            )
        cutoff = stored.allowed_cutoffs[t_chat]
        for turn in requested_turns:
            if int(turn) > cutoff:
                raise SliceOutOfBoundsError(
                    f"slice_out_of_bounds: turn {turn} exceeds read_id cutoff {cutoff} for {t_chat}",
                )
        if fragment_max_turn is not None and int(fragment_max_turn) > cutoff:
            raise SliceOutOfBoundsError(
                f"slice_out_of_bounds: fragment max turn {fragment_max_turn} exceeds read_id cutoff {cutoff} for {t_chat}",
            )

    # Verify target chat still exists and stays within caller's allowed projects.
    live_matches = [
        (proj, folder)
        for proj, folder in chatstore.folders_of(rkey, t_chat)
        if folder.is_dir()
        and not folder.is_symlink()
        and ((folder / "chat.md").is_file() or (folder / "meta.json").is_file())
    ]
    if not live_matches:
        if stored.target_kind == "chat":
            _evict_read_slice(rkey, rid)
        raise SliceExpiredError(
            f"slice_expired: chat '{t_chat}' was deleted or moved — call memory_context again",
        )
    allowed_projects = snapshot.lineage.allowed(stored.caller_chat, stored.project)
    target_projects = snapshot.lineage.allowed(t_chat)
    if not target_projects:
        target_projects = {chatstore.project_of(folder) or proj for proj, folder in live_matches}
    if not (target_projects & allowed_projects):
        if stored.target_kind == "chat":
            _evict_read_slice(rkey, rid)
        raise SliceExpiredError(
            f"slice_expired: project access to '{t_chat}' is no longer permitted — call memory_context again",
        )

    return {
        "read_id": stored.read_id,
        "caller_chat": stored.caller_chat,
        "project": stored.project,
        "target_kind": stored.target_kind,
        "access_epoch": stored.access_epoch,
        "allowed_cutoffs": dict(stored.allowed_cutoffs),
    }


# ---------------------------------------------------------------------------
# Internal normalized bundle structures & deterministic hashing
# ---------------------------------------------------------------------------


def u01(seed: str, key: str) -> float:
    """Deterministic uniform ``[0.0, 1.0)`` hash via ``SHA-256(f"{seed}|{key}")`` (§6.3 item 5)."""
    digest = hashlib.sha256(f"{seed}|{key}".encode("utf-8")).digest()
    val = int.from_bytes(digest[:SHA256_U01_BYTES], "big")
    return val / float(1 << (SHA256_U01_BYTES * 8))


@dataclass(frozen=True)
class _StepSpec:
    step_id: str
    kind: str  # STEP_KIND_*
    chat_id: str
    level_label: str  # "log" | "quotes" | "highlights" | "full" | "work_desc" | "work_full"
    target_addr: str  # qual_id | addr_key | f"{qual_id}/work"
    target_level: int  # 1 or 2
    p_base: float
    s_score: float
    chrono_sort: tuple[Any, ...]
    canonical_key: str
    frag_qual_id: str | None = None
    msg_addr_key: str | None = None

    @property
    def explore_key(self) -> str:
        return f"{self.chat_id}|{self.level_label}|{self.target_addr}"


@dataclass
class _PackState:
    frag_log: set[str] = field(default_factory=set)
    work_level: dict[str, int] = field(default_factory=dict)
    msg_level: dict[str, int] = field(default_factory=dict)
    attached_live: dict[str, tuple[str, int]] = field(default_factory=dict)
    attached_soft: dict[str, tuple[str, int]] = field(default_factory=dict)
    attached_notes: dict[tuple[str, int], tuple[str, int]] = field(default_factory=dict)
    accepted_steps: list[_StepSpec] = field(default_factory=list)

    def copy(self) -> _PackState:
        return _PackState(
            frag_log=set(self.frag_log),
            work_level=dict(self.work_level),
            msg_level=dict(self.msg_level),
            attached_live=dict(self.attached_live),
            attached_soft=dict(self.attached_soft),
            attached_notes=dict(self.attached_notes),
            accepted_steps=list(self.accepted_steps),
        )

    def level_of(self, target_addr: str, kind: str) -> int:
        if kind == STEP_KIND_FRAG_LOG:
            return 1 if target_addr in self.frag_log else 0
        if kind in (STEP_KIND_WORK_DESC, STEP_KIND_WORK_FULL):
            qid = target_addr[:-5] if target_addr.endswith("/work") else target_addr
            return self.work_level.get(qid, 0)
        return self.msg_level.get(target_addr, 0)

    def canonical_max_levels(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for qid in self.frag_log:
            out[qid] = 1
        for qid, lvl in self.work_level.items():
            out[f"{qid}/work"] = lvl
        for ak, lvl in self.msg_level.items():
            out[ak] = lvl
        return out


class _BundleContext:
    """Indexed read-only view of a candidate ``bundle`` with exact cost & reverse dependency graph."""

    def __init__(self, bundle: Mapping[str, Any], *, gamma: float = RANK_COST_EXPONENT) -> None:
        self.gamma = gamma
        self.bundle = bundle
        self.transfer: dict[str, list[dict[str, Any]]] = {}
        self.caller_chat = str(bundle.get("caller_chat") or "").strip()
        self.budget = int(bundle.get("budget") or MIN_BUDGET_TOKENS)
        self.explore = max(0.0, min(1.0, float(bundle.get("explore") or 0.0)))
        self.header_tokens = max(0, int(bundle.get("header_tokens") or 0))
        self.overhead_reserve = max(0, int(bundle.get("overhead_reserve") or 0))
        self.tail_tokens = max(0, int(bundle.get("tail_tokens") or 0))
        raw_bare = bundle.get("bare_log_cap")
        self.bare_log_cap = (
            max(0, int(raw_bare))
            if raw_bare is not None
            else int(self.budget * BARE_LOG_CAP_RATIO)
        )
        self.rem = max(0, self.budget - self.header_tokens - self.overhead_reserve - self.tail_tokens)

        self.frags: dict[str, dict[str, Any]] = {}
        self.frag_order: list[str] = []
        for raw_f in bundle.get("fragments") or ():
            if not isinstance(raw_f, Mapping):
                continue
            f = dict(raw_f)
            qid = str(f.get("qual_id") or f"{f.get('chat_id', '')}/{f.get('frag_id', '')}").strip()
            if not qid:
                continue
            f["qual_id"] = qid
            self.frags[qid] = f
            self.frag_order.append(qid)

        # Deterministic chronological fragment ordering (natural fr_99 < fr_100).
        self.frag_order.sort(key=self._frag_chrono_key)

        self.msgs: dict[str, dict[str, Any]] = {}
        self.msg_order: list[str] = []
        self.msgs_by_frag: dict[str, list[str]] = {}
        self.uncovered_msgs: list[str] = []
        for raw_m in bundle.get("messages") or ():
            if not isinstance(raw_m, Mapping):
                continue
            m = dict(raw_m)
            ak = str(m.get("addr_key") or "").strip()
            if not ak:
                continue
            self.msgs[ak] = m
            self.msg_order.append(ak)
            pq = m.get("parent_frag_qual_id")
            if isinstance(pq, str) and pq.strip() and pq.strip() in self.frags:
                self.msgs_by_frag.setdefault(pq.strip(), []).append(ak)
            else:
                self.uncovered_msgs.append(ak)

        self.msg_order.sort(key=self._msg_chrono_key)
        for qid in self.msgs_by_frag:
            self.msgs_by_frag[qid].sort(key=self._msg_chrono_key)
        self.uncovered_msgs.sort(key=self._msg_chrono_key)

        # Build candidate steps and reverse dependency index.
        self._attachments_cache: dict[
            str,
            tuple[list[tuple[str, str, int]], list[tuple[str, str, int]], list[tuple[tuple[str, int], str, int]]],
        ] = {}
        self.old_frags_by_head: dict[str, set[str]] = {}
        self.steps: dict[str, _StepSpec] = {}
        self._build_steps()
        self.rev_by_frag_log: dict[str, set[str]] = {}
        self.rev_by_msg_addr: dict[str, set[str]] = {}
        self.rev_by_attached_addr: dict[str, set[str]] = {}
        self.rev_by_work_frag: dict[str, set[str]] = {}
        self.bare_log_step_ids: list[str] = []
        self._build_reverse_index()

    def _frag_chrono_key(self, qid: str) -> tuple[Any, ...]:
        f = self.frags[qid]
        raw_cidx = f.get("chrono_idx")
        cidx = int(raw_cidx) if raw_cidx is not None else 0
        return (
            cidx,
            int(f.get("accepted_at_ns") or 0),
            str(f.get("chat_id") or ""),
            memory_index.natural_fragment_key(str(f.get("frag_id") or "")),
            qid,
        )

    def _msg_chrono_key(self, ak: str) -> tuple[Any, ...]:
        m = self.msgs[ak]
        raw_ct = m.get("chrono_tuple")
        if isinstance(raw_ct, (list, tuple)) and raw_ct:
            return (*raw_ct, ak)
        side = str(m.get("side") or "")
        side_rank = 0 if side == "u" else (1 if side == "m" else 2)
        return (
            0,
            str(m.get("chat_id") or ""),
            int(m.get("turn") or 0),
            side_rank,
            str(m.get("msg_id") or ""),
            ak,
        )

    def _build_steps(self) -> None:
        # 1. Fragment log + work steps.
        for qid in self.frag_order:
            f = self.frags[qid]
            cid = str(f.get("chat_id") or "")
            f_chrono = (0, *self._frag_chrono_key(qid))
            if bool(f.get("admitted_log")):
                p_focused = float(f.get("p_focused") or 0.0)
                p_base = float(f.get("p_base") or 0.0)
                sid = f"frag_log:{qid}"
                self.steps[sid] = _StepSpec(
                    step_id=sid,
                    kind=STEP_KIND_FRAG_LOG,
                    chat_id=cid,
                    level_label="log",
                    target_addr=qid,
                    target_level=1,
                    p_base=p_base,
                    s_score=p_focused + DELTA_LEVEL_LOG,
                    chrono_sort=f_chrono,
                    canonical_key=sid,
                    frag_qual_id=qid,
                )

            if bool(f.get("has_work")) and bool(f.get("admitted_work")) and not bool(f.get("suppressed")):
                p_work_focused = float(f.get("p_work_focused") or 0.0)
                p_work = float(f.get("p_work") or 0.0)
                w_addr = f"{qid}/work"
                sid_wd = f"work_desc:{qid}"
                self.steps[sid_wd] = _StepSpec(
                    step_id=sid_wd,
                    kind=STEP_KIND_WORK_DESC,
                    chat_id=cid,
                    level_label="work_desc",
                    target_addr=w_addr,
                    target_level=1,
                    p_base=p_work,
                    s_score=p_work_focused + DELTA_LEVEL_WORK_DESC,
                    chrono_sort=f_chrono,
                    canonical_key=sid_wd,
                    frag_qual_id=qid,
                )
                sid_wf = f"work_full:{qid}"
                self.steps[sid_wf] = _StepSpec(
                    step_id=sid_wf,
                    kind=STEP_KIND_WORK_FULL,
                    chat_id=cid,
                    level_label="work_full",
                    target_addr=w_addr,
                    target_level=2,
                    p_base=p_work,
                    s_score=p_work_focused + DELTA_LEVEL_WORK_FULL,
                    chrono_sort=f_chrono,
                    canonical_key=sid_wf,
                    frag_qual_id=qid,
                )

        # 2. Message hl (quotes/highlights) + full steps.
        for ak in self.msg_order:
            m = self.msgs[ak]
            cid = str(m.get("chat_id") or "")
            pq_raw = m.get("parent_frag_qual_id")
            pq = str(pq_raw).strip() if isinstance(pq_raw, str) and pq_raw.strip() in self.frags else None
            # Suppressed parent fragment never admits message steps.
            if pq is not None and bool(self.frags[pq].get("suppressed")):
                continue
            m_chrono = (1, *self._msg_chrono_key(ak))
            p_focused = float(m.get("p_focused") or 0.0)
            p_base = float(m.get("p_base") or 0.0)
            hl_kind = str(m.get("hl_kind") or "highlights").strip()
            delta_hl = DELTA_LEVEL_QUOTES if hl_kind == "quotes" else DELTA_LEVEL_HIGHLIGHTS

            if bool(m.get("admitted_hl")):
                sid_hl = f"msg_hl:{ak}"
                self.steps[sid_hl] = _StepSpec(
                    step_id=sid_hl,
                    kind=STEP_KIND_MSG_HL,
                    chat_id=cid,
                    level_label="quotes" if hl_kind == "quotes" else "highlights",
                    target_addr=ak,
                    target_level=1,
                    p_base=p_base,
                    s_score=p_focused + delta_hl,
                    chrono_sort=m_chrono,
                    canonical_key=sid_hl,
                    frag_qual_id=pq,
                    msg_addr_key=ak,
                )

            if bool(m.get("admitted_full")):
                sid_full = f"msg_full:{ak}"
                self.steps[sid_full] = _StepSpec(
                    step_id=sid_full,
                    kind=STEP_KIND_MSG_FULL,
                    chat_id=cid,
                    level_label="full",
                    target_addr=ak,
                    target_level=2,
                    p_base=p_base,
                    s_score=p_focused + DELTA_LEVEL_FULL,
                    chrono_sort=m_chrono,
                    canonical_key=sid_full,
                    frag_qual_id=pq,
                    msg_addr_key=ak,
                )

    def _msg_attachments(self, ak: str, *, for_full_or_auto: bool) -> tuple[list[tuple[str, str, int]], list[tuple[str, str, int]], list[tuple[tuple[str, int], str, int]]]:
        """Return ``(live_arrows, soft_neighbors, arrow_notes)`` pulled by message ``ak``."""
        if not for_full_or_auto:
            return [], [], []
        cached = self._attachments_cache.get(ak)
        if cached is not None:
            return cached
        m = self.msgs[ak]
        live_arrows: list[tuple[str, str, int]] = []
        arrow_notes: list[tuple[tuple[str, int], str, int]] = []
        for idx, pa in enumerate(m.get("paired_arrows") or ()):
            if not isinstance(pa, Mapping):
                continue
            pkind = str(pa.get("kind") or "").strip()
            if pkind == "note":
                txt = str(pa.get("text") or "")
                tok = max(0, int(pa.get("tokens") or 0))
                if txt or tok:
                    arrow_notes.append(((ak, idx), txt, tok))
            elif pkind == "live":
                tak = str(pa.get("target_addr_key") or "").strip()
                txt = str(pa.get("context_text") or "")
                tok = max(0, int(pa.get("context_tokens") or 0))
                if tak and tak != ak:
                    live_arrows.append((tak, txt, tok))

        soft_nbs: list[tuple[str, str, int]] = []
        for nb in m.get("soft_neighbors") or ():
            if not isinstance(nb, Mapping):
                continue
            tak = str(nb.get("target_addr_key") or "").strip()
            txt = str(nb.get("text") or "")
            tok = max(0, int(nb.get("tokens") or 0))
            if tak and tak != ak:
                soft_nbs.append((tak, txt, tok))
        res = (live_arrows, soft_nbs, arrow_notes)
        self._attachments_cache[ak] = res
        return res

    def _step_pulls_attachments(self, step: _StepSpec) -> bool:
        if step.kind == STEP_KIND_MSG_FULL:
            return True
        if step.kind == STEP_KIND_MSG_HL and step.msg_addr_key is not None:
            return bool(self.msgs[step.msg_addr_key].get("is_auto_full"))
        return False

    def _build_reverse_index(self) -> None:
        # Map active_head -> set of old fragment qual_ids referencing it as inline replacement.
        old_frags_by_head: dict[str, set[str]] = {}
        heads_by_old_frag: dict[str, set[str]] = {}
        for qid, f in self.frags.items():
            for rep in f.get("inline_replacements") or ():
                if not isinstance(rep, Mapping):
                    continue
                head = str(rep.get("active_head") or "").strip()
                if head:
                    old_frags_by_head.setdefault(head, set()).add(qid)
                    heads_by_old_frag.setdefault(qid, set()).add(head)
        self.old_frags_by_head = old_frags_by_head

        for sid, step in self.steps.items():
            if step.kind == STEP_KIND_FRAG_LOG:
                self.bare_log_step_ids.append(sid)
            if step.frag_qual_id is not None:
                fq = step.frag_qual_id
                self.rev_by_frag_log.setdefault(fq, set()).add(sid)
                # If buying head_qid collapses fq's inline replacement, buying head_qid changes sid's delta!
                for head in heads_by_old_frag.get(fq, ()):
                    self.rev_by_frag_log.setdefault(head, set()).add(sid)
                # Conversely, if fq IS an active_head of some old_qid, buying old_qid changes sid's delta!
                for old_q in old_frags_by_head.get(fq, ()):
                    self.rev_by_frag_log.setdefault(old_q, set()).add(sid)
            if step.kind in (STEP_KIND_WORK_DESC, STEP_KIND_WORK_FULL) and step.frag_qual_id is not None:
                self.rev_by_work_frag.setdefault(step.frag_qual_id, set()).add(sid)
            if step.msg_addr_key is not None:
                ak = step.msg_addr_key
                self.rev_by_msg_addr.setdefault(ak, set()).add(sid)
                self.rev_by_attached_addr.setdefault(ak, set()).add(sid)
                live_a, soft_n, _notes = self._msg_attachments(ak, for_full_or_auto=self._step_pulls_attachments(step))
                for tak, _txt, _tok in live_a:
                    self.rev_by_msg_addr.setdefault(tak, set()).add(sid)
                    self.rev_by_attached_addr.setdefault(tak, set()).add(sid)
                for tak, _txt, _tok in soft_n:
                    self.rev_by_msg_addr.setdefault(tak, set()).add(sid)
                    self.rev_by_attached_addr.setdefault(tak, set()).add(sid)

    # -- Exact state token calculation & step application -------------------

    def frag_effective_log_tokens(self, qid: str, frag_log_set: set[str], *, extra_head: str | None = None) -> int:
        f = self.frags[qid]
        total = max(0, int(f.get("log_tokens") or 0))
        for rep in f.get("inline_replacements") or ():
            if not isinstance(rep, Mapping):
                continue
            head = str(rep.get("active_head") or "").strip()
            if head and (head in frag_log_set or head == extra_head):
                total += max(0, int(rep.get("short_tokens") or 0))
            else:
                total += max(0, int(rep.get("inline_tokens") or 0))
        return total

    def state_tokens(self, state: _PackState) -> int:
        total = 0
        for qid in state.frag_log:
            total += self.frag_effective_log_tokens(qid, state.frag_log)
        for qid, wlvl in state.work_level.items():
            f = self.frags[qid]
            wd_tok = max(0, int(f.get("work_desc_tokens") or 0))
            if wlvl == 1:
                total += wd_tok
            elif wlvl >= 2:
                wf_tok = max(0, int(f.get("work_full_tokens") or 0))
                total += max(wd_tok, wf_tok)
        for ak, mlvl in state.msg_level.items():
            m = self.msgs[ak]
            hl_tok = max(0, int(m.get("hl_tokens") or 0))
            if mlvl == 1:
                total += hl_tok
            elif mlvl >= 2:
                full_tok = max(0, int(m.get("full_tokens") or 0))
                total += max(hl_tok, full_tok)
        attached_keys = (state.attached_live.keys() | state.attached_soft.keys()) - state.msg_level.keys()
        for tak in attached_keys:
            l_tok = state.attached_live[tak][1] if tak in state.attached_live else 0
            s_tok = state.attached_soft[tak][1] if tak in state.attached_soft else 0
            total += max(l_tok, s_tok)
        for _txt, n_tok in state.attached_notes.values():
            total += n_tok
        return total

    def is_frag_bare(self, qid: str, state: _PackState) -> bool:
        if qid not in state.frag_log:
            return False
        if qid in state.work_level:
            return False
        for ak in self.msgs_by_frag.get(qid, ()):
            if ak in state.msg_level:
                return False
        return True

    def bare_log_tokens(self, state: _PackState) -> int:
        return sum(
            self.frag_effective_log_tokens(qid, state.frag_log)
            for qid in state.frag_log
            if self.is_frag_bare(qid, state)
        )

    def is_noop(self, step: _StepSpec, state: _PackState) -> bool:
        return state.level_of(step.target_addr, step.kind) >= step.target_level

    def apply_step_into(self, step: _StepSpec, state: _PackState, *, record: bool = True) -> set[str]:
        """Mutate ``state`` in-place by applying ``step`` and its atomic dependencies.

        Returns the set of candidate ``step_id``s whose ``delta_spent`` may have changed.
        """
        affected: set[str] = set()
        added_frags: list[str] = []
        changed_msgs: list[str] = []
        changed_attached: list[str] = []
        changed_work: list[str] = []

        if step.frag_qual_id is not None and step.frag_qual_id not in state.frag_log:
            state.frag_log.add(step.frag_qual_id)
            added_frags.append(step.frag_qual_id)

        if step.kind == STEP_KIND_WORK_DESC and step.frag_qual_id is not None:
            if state.work_level.get(step.frag_qual_id, 0) < 1:
                state.work_level[step.frag_qual_id] = 1
                changed_work.append(step.frag_qual_id)
        elif step.kind == STEP_KIND_WORK_FULL and step.frag_qual_id is not None:
            if state.work_level.get(step.frag_qual_id, 0) < 2:
                state.work_level[step.frag_qual_id] = 2
                changed_work.append(step.frag_qual_id)
        elif step.kind in (STEP_KIND_MSG_HL, STEP_KIND_MSG_FULL) and step.msg_addr_key is not None:
            ak = step.msg_addr_key
            new_lvl = 2 if step.kind == STEP_KIND_MSG_FULL else 1
            if state.msg_level.get(ak, 0) < new_lvl:
                state.msg_level[ak] = new_lvl
                changed_msgs.append(ak)
            # Attach paired_arrows + soft_neighbors (strictly 1-hop, non-recursive!).
            if self._step_pulls_attachments(step):
                live_a, soft_n, notes = self._msg_attachments(ak, for_full_or_auto=True)
                for tak, txt, tok in live_a:
                    prev = state.attached_live.get(tak)
                    if prev is None or tok > prev[1]:
                        state.attached_live[tak] = (txt, tok)
                        changed_attached.append(tak)
                for tak, txt, tok in soft_n:
                    prev = state.attached_soft.get(tak)
                    if prev is None or tok > prev[1]:
                        state.attached_soft[tak] = (txt, tok)
                        changed_attached.append(tak)
                for nkey, txt, tok in notes:
                    state.attached_notes[nkey] = (txt, tok)

        if record:
            state.accepted_steps.append(step)

        for fq in added_frags:
            affected.update(self.rev_by_frag_log.get(fq, ()))
        for ak in changed_msgs:
            affected.update(self.rev_by_msg_addr.get(ak, ()))
        for tak in changed_attached:
            affected.update(self.rev_by_attached_addr.get(tak, ()))
        for fq in changed_work:
            affected.update(self.rev_by_work_frag.get(fq, ()))
        return affected

    def step_delta_tokens(self, step: _StepSpec, state: _PackState) -> int:
        """O(1) exact incremental ``state_tokens(state ∪ step) - state_tokens(state)`` without copying ``state``."""
        delta = 0
        fq = step.frag_qual_id
        if fq is not None and fq not in state.frag_log:
            delta += self.frag_effective_log_tokens(fq, state.frag_log, extra_head=fq)
            for old_q in self.old_frags_by_head.get(fq, ()):
                if old_q in state.frag_log and old_q != fq:
                    delta += (
                        self.frag_effective_log_tokens(old_q, state.frag_log, extra_head=fq)
                        - self.frag_effective_log_tokens(old_q, state.frag_log)
                    )

        if step.kind in (STEP_KIND_WORK_DESC, STEP_KIND_WORK_FULL) and fq is not None:
            old_wl = state.work_level.get(fq, 0)
            new_wl = max(old_wl, 1 if step.kind == STEP_KIND_WORK_DESC else 2)
            if new_wl != old_wl:
                f = self.frags[fq]
                wd_tok = max(0, int(f.get("work_desc_tokens") or 0))
                wf_tok = max(0, int(f.get("work_full_tokens") or 0))
                old_wt = 0 if old_wl == 0 else (wd_tok if old_wl == 1 else max(wd_tok, wf_tok))
                new_wt = wd_tok if new_wl == 1 else max(wd_tok, wf_tok)
                delta += new_wt - old_wt
        elif step.kind in (STEP_KIND_MSG_HL, STEP_KIND_MSG_FULL) and step.msg_addr_key is not None:
            ak = step.msg_addr_key
            req_ml = 2 if step.kind == STEP_KIND_MSG_FULL else 1
            new_ml_map: dict[str, int] = {}
            if state.msg_level.get(ak, 0) < req_ml:
                new_ml_map[ak] = req_ml
            new_live_map: dict[str, int] = {}
            new_soft_map: dict[str, int] = {}
            if self._step_pulls_attachments(step):
                live_a, soft_n, notes = self._msg_attachments(ak, for_full_or_auto=True)
                for tak, _txt, tok in live_a:
                    cur_l = new_live_map.get(tak, state.attached_live[tak][1] if tak in state.attached_live else 0)
                    if tok > cur_l:
                        new_live_map[tak] = tok
                for tak, _txt, tok in soft_n:
                    cur_s = new_soft_map.get(tak, state.attached_soft[tak][1] if tak in state.attached_soft else 0)
                    if tok > cur_s:
                        new_soft_map[tak] = tok
                if notes:
                    new_notes_map: dict[tuple[str, int], int] = {}
                    for nkey, _txt, tok in notes:
                        new_notes_map[nkey] = tok
                    for nkey, n_tok in new_notes_map.items():
                        old_n = state.attached_notes[nkey][1] if nkey in state.attached_notes else 0
                        delta += n_tok - old_n

            for addr in new_ml_map.keys() | new_live_map.keys() | new_soft_map.keys():
                old_ml = state.msg_level.get(addr, 0)
                if old_ml > 0:
                    m0 = self.msgs[addr]
                    hl0 = max(0, int(m0.get("hl_tokens") or 0))
                    before_tok = hl0 if old_ml == 1 else max(hl0, max(0, int(m0.get("full_tokens") or 0)))
                else:
                    l0 = state.attached_live[addr][1] if addr in state.attached_live else 0
                    s0 = state.attached_soft[addr][1] if addr in state.attached_soft else 0
                    before_tok = max(l0, s0)

                after_ml = new_ml_map.get(addr, old_ml)
                if after_ml > 0:
                    m1 = self.msgs[addr]
                    hl1 = max(0, int(m1.get("hl_tokens") or 0))
                    after_tok = hl1 if after_ml == 1 else max(hl1, max(0, int(m1.get("full_tokens") or 0)))
                else:
                    l1 = new_live_map.get(addr, state.attached_live[addr][1] if addr in state.attached_live else 0)
                    s1 = new_soft_map.get(addr, state.attached_soft[addr][1] if addr in state.attached_soft else 0)
                    after_tok = max(l1, s1)
                delta += after_tok - before_tok

        return delta

    def delta_spent(self, step: _StepSpec, state: _PackState, base_tokens: int) -> tuple[int, _PackState]:
        """Return exact ``(delta_tokens, candidate_state)`` for applying ``step`` on ``state``."""
        trial = state.copy()
        self.apply_step_into(step, trial, record=False)
        return self.state_tokens(trial) - base_tokens, trial

    def step_rank(self, step: _StepSpec, delta_tokens: int) -> float:
        denom = float(max(MIN_RANK_DELTA_TOKENS, delta_tokens)) ** self.gamma
        return (step.s_score * step.s_score) / denom


# ---------------------------------------------------------------------------
# §6.3 items 4–5: Reverse-indexed heap + stateless 2-bucket explore=δ
# ---------------------------------------------------------------------------


def _run_heap_pass(
    ctx: _BundleContext,
    state: _PackState,
    cap_tokens: int,
    *,
    eligible_fn: Callable[[_StepSpec, _PackState], bool],
    score_fn: Callable[[_StepSpec, float], float],
) -> None:
    """Run one greedy heap pass with reverse dependency index up to ``cap_tokens``."""
    spent = ctx.state_tokens(state)
    bare_spent = ctx.bare_log_tokens(state)
    version: dict[str, int] = {}
    deferred_bare: set[str] = set()
    skipped_oversized: set[str] = set()
    heap: list[tuple[float, float, tuple[Any, ...], str, int, str]] = []

    def push_step(sid: str) -> None:
        step = ctx.steps.get(sid)
        if step is None or ctx.is_noop(step, state) or not eligible_fn(step, state):
            return
        delta = ctx.step_delta_tokens(step, state)
        if spent + delta > cap_tokens:
            skipped_oversized.add(sid)
            return
        skipped_oversized.discard(sid)
        base_r = ctx.step_rank(step, delta)
        r = score_fn(step, base_r)
        v = version.get(sid, 0) + 1
        version[sid] = v
        heapq.heappush(heap, (-r, -step.p_base, step.chrono_sort, step.canonical_key, v, sid))

    for sid in ctx.steps:
        push_step(sid)

    while heap:
        _neg_r, _neg_p, _chrono, _ckey, popped_v, sid = heapq.heappop(heap)
        if version.get(sid) != popped_v:
            continue
        step = ctx.steps[sid]
        if ctx.is_noop(step, state) or not eligible_fn(step, state):
            continue
        delta = ctx.step_delta_tokens(step, state)
        if spent + delta > cap_tokens:
            # Skip oversized step and keep trying smaller steps in the heap.
            skipped_oversized.add(sid)
            continue
        if step.kind == STEP_KIND_FRAG_LOG:
            _d_check, trial = ctx.delta_spent(step, state, spent)
            trial_bare = ctx.bare_log_tokens(trial)
            if trial_bare > ctx.bare_log_cap:
                deferred_bare.add(sid)
                continue

        # Accept step atomically and recompute affected steps via reverse index.
        was_bare = step.frag_qual_id is not None and ctx.is_frag_bare(step.frag_qual_id, state)
        affected = ctx.apply_step_into(step, state, record=True)
        spent += delta
        new_bare = ctx.bare_log_tokens(state)
        freed_bare = (new_bare < bare_spent) or (was_bare and step.frag_qual_id is not None and not ctx.is_frag_bare(step.frag_qual_id, state))
        bare_spent = new_bare

        to_refresh = set(affected)
        if delta < 0 and skipped_oversized:
            to_refresh.update(skipped_oversized)
            skipped_oversized.clear()
        if freed_bare and deferred_bare:
            to_refresh.update(deferred_bare)
            deferred_bare.clear()
        for ref_sid in to_refresh:
            push_step(ref_sid)


def _pack_steps(ctx: _BundleContext) -> _PackState:
    """Execute §6.3 Step 2 (canonical δ=0 or stateless 2-bucket explore=δ with Bucket 1 top-up)."""
    def always_eligible(_step: _StepSpec, _st: _PackState) -> bool:
        return True

    def identity_score(_step: _StepSpec, base_rank: float) -> float:
        return base_rank

    if ctx.explore <= 0.0:
        state = _PackState()
        _run_heap_pass(ctx, state, ctx.rem, eligible_fn=always_eligible, score_fn=identity_score)
        return state

    # 1. Canonical run (δ = 0) -> canonical_max_level[addr].
    canonical_state = _PackState()
    _run_heap_pass(ctx, canonical_state, ctx.rem, eligible_fn=always_eligible, score_fn=identity_score)
    canonical_max = canonical_state.canonical_max_levels()

    # 2. Bucket 1 up to floor(rem * (1 - δ)).
    cap_1 = math.floor(ctx.rem * (1.0 - ctx.explore))
    seed_b1 = f"{ctx.caller_chat}|b1"
    seed_b2 = f"{ctx.caller_chat}|b2"

    def b1_score(step: _StepSpec, base_rank: float) -> float:
        return base_rank * (B1_JITTER_BASE + B1_JITTER_SPAN * u01(seed_b1, step.explore_key))

    state = _PackState()
    if cap_1 > 0:
        _run_heap_pass(ctx, state, cap_1, eligible_fn=always_eligible, score_fn=b1_score)

    # 3. Bucket 2 up to rem: ONLY steps raising their OWN target_addr strictly above canonical_max[addr]
    #    AND above current state level (shared dependencies log/hl never count as novelty!).
    def b2_eligible(step: _StepSpec, st: _PackState) -> bool:
        canon_lvl = canonical_max.get(step.target_addr, 0)
        cur_lvl = st.level_of(step.target_addr, step.kind)
        return step.target_level > canon_lvl and step.target_level > cur_lvl

    def b2_score(step: _StepSpec, base_rank: float) -> float:
        return (max(0.0, base_rank) ** B2_RANK_EXPONENT) * (B2_JITTER_BASE + u01(seed_b2, step.explore_key))

    _run_heap_pass(ctx, state, ctx.rem, eligible_fn=b2_eligible, score_fn=b2_score)

    # 4. Top-up from remaining canonical Bucket-1 steps if Bucket 2 exhausted before rem (§6.3.5.4).
    def b1_canonical_only(step: _StepSpec, _st: _PackState) -> bool:
        return step.target_level <= canonical_max.get(step.target_addr, 0)

    if ctx.state_tokens(state) < ctx.rem:
        _run_heap_pass(ctx, state, ctx.rem, eligible_fn=b1_canonical_only, score_fn=b1_score)

    return state


# ---------------------------------------------------------------------------
# §6.4: Chronological render, expand offers, and atomic rollback to <= budget
# ---------------------------------------------------------------------------


def _format_expand_call(caller_chat: str, chat_id: str, addr: str) -> str:
    if chat_id and chat_id != caller_chat:
        return f'chat_memory(chat="{chat_id}", expand=["{addr}"])'
    return f'chat_memory(expand=["{addr}"])'


def _compute_footer_offers(ctx: _BundleContext, state: _PackState) -> list[dict[str, Any]]:
    """Compute top unbought addressable expand offers (up to ``MAX_FOOTER_OFFER_ITEMS``)."""
    scored: list[tuple[float, float, tuple[Any, ...], str, dict[str, Any]]] = []
    seen_addrs: set[str] = set()

    for step in ctx.steps.values():
        if ctx.is_noop(step, state):
            continue
        delta = ctx.step_delta_tokens(step, state)
        rank = ctx.step_rank(step, delta)

        if step.kind == STEP_KIND_FRAG_LOG and step.frag_qual_id is not None:
            f = ctx.frags[step.frag_qual_id]
            cid = str(f.get("chat_id") or "")
            exp_addr = str(f.get("frag_id") or step.frag_qual_id)
            extra = max(0, int(f.get("log_tokens") or 0))
            label = "fragment"
        elif step.kind in (STEP_KIND_WORK_DESC, STEP_KIND_WORK_FULL) and step.frag_qual_id is not None:
            f = ctx.frags[step.frag_qual_id]
            cid = str(f.get("chat_id") or "")
            exp_addr = f"{f.get('frag_id')}/work"
            extra = max(0, int(f.get("work_expand_extra_tokens") or f.get("work_full_tokens") or 0))
            label = "work"
        elif step.msg_addr_key is not None:
            m = ctx.msgs[step.msg_addr_key]
            cid = str(m.get("chat_id") or "")
            exp_addr = str(m.get("expand_addr") or f"{m.get('turn')}/{m.get('side')}")
            cur_lvl = state.msg_level.get(step.msg_addr_key, 0)
            if cur_lvl >= 1:
                extra = max(0, int(m.get("full_tokens") or 0) - int(m.get("hl_tokens") or 0))
            else:
                extra = max(0, int(m.get("full_tokens") or m.get("hl_tokens") or 0))
            label = "full" if step.kind == STEP_KIND_MSG_FULL else step.level_label
        else:
            continue

        dedup_key = f"{cid}:{exp_addr}"
        if dedup_key in seen_addrs:
            continue
        seen_addrs.add(dedup_key)
        offer = {
            "chat_id": cid,
            "addr": exp_addr,
            "level": label,
            "extra_tokens": extra,
            "call": _format_expand_call(ctx.caller_chat, cid, exp_addr),
        }
        scored.append((-rank, -step.p_base, step.chrono_sort, step.canonical_key, offer))

    scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    return [x[4] for x in scored[:MAX_FOOTER_OFFER_ITEMS]]


MAX_HEADER_SOURCES = 5
EMPTY_SOURCE = "0 элементов прошли отсечку/порог/бюджет"


def _transfer_summary(
    ctx: _BundleContext, state: _PackState, tail: list[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    # Count each inline replacement once, even when several suppressed logs reference it.
    logs = set(state.frag_log)
    for qid in state.frag_log:
        for rep in ctx.frags[qid].get("inline_replacements") or ():
            if rep.get("active_head") and (rep.get("inline_block") or rep.get("log")):
                logs.add(rep["active_head"])
    fragments = Counter(key.split("/", 1)[0] for key in logs)
    turns = Counter(t["chat_id"] for t in tail if t.get("text"))
    messages = Counter(ctx.msgs[k]["chat_id"] for k in ctx.uncovered_msgs if k in state.msg_level)
    sent: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    sources = dict(ctx.bundle["transfer_sources"])
    for cid in sorted(fragments):
        sources.setdefault(cid, "")
    for cid, reason in sources.items():
        if not (fragments[cid] or turns[cid] or messages[cid]):
            skipped.append({"chat_id": cid, "reason": reason or EMPTY_SOURCE})
            continue
        item = {"chat_id": cid, "fragments": fragments[cid], "tail_turns": turns[cid], "messages": messages[cid]}
        if cid != ctx.bundle["target"]["id"] and cid in ctx.bundle["allowed_cutoffs"]:
            item["up_to_turn"] = ctx.bundle["allowed_cutoffs"][cid]
        sent.append(item)
    return {"transferred": sent, "not_transferred": skipped}


def _source_label(item: Mapping[str, Any]) -> str:
    cid = item["chat_id"]
    if "reason" in item:
        return f"{cid} не передан: {item['reason']}"
    if "up_to_turn" in item:
        cid += f"<={item['up_to_turn']}"
    counts = (("fragments", "фрагм."), ("tail_turns", "ход. хвоста"), ("messages", "сообщ."))
    detail = ", ".join(f"{item[key]} {label}" for key, label in counts if item[key])
    return f"{cid} ({detail})"


def _transfer_header(ctx: _BundleContext, original: str) -> str:
    cap = int(ctx.bundle["header_cap"])
    sent = ctx.transfer["transferred"]
    skipped = ctx.transfer["not_transferred"]

    def listing(rows: list[dict[str, Any]], count: int) -> str:
        labels = [_source_label(row) for row in rows[:count]]
        if len(rows) > count:
            labels.append(f"(+{len(rows) - count})")
        return ", ".join(labels)

    # Preserve the expand instruction by shortening the passport first.
    passport, _, instructions = original.partition("\n")
    badge = str(ctx.bundle.get("exp_badge") or "").strip()
    lines = ""
    for count in range(MAX_HEADER_SOURCES, -1, -1):
        delivered = listing(sent, count) or "0 элементов (в активных чатах мишени нет подходящих фрагментов или помеченных ходов)"
        lines = f"Передано: {delivered}.\nНе передано: {listing(skipped, count) or 'нет'}."
        suffix = f"\n{instructions}\n{lines}"
        if chatmemory.estimate_tokens(suffix) >= cap:
            suffix = f"\n{badge}\n{lines}" if badge else f"\n{lines}"
            if chatmemory.estimate_tokens(suffix) >= cap:
                continue
        low, high = 0, len(passport)
        while low < high:
            mid = (low + high + 1) // 2
            if chatmemory.estimate_tokens(passport[:mid] + suffix) <= cap:
                low = mid
            else:
                high = mid - 1
        return (passport[:low] + suffix).strip()
    return lines


def _render_packet(
    ctx: _BundleContext,
    state: _PackState,
    footer_offers: list[dict[str, Any]],
    *,
    include_tail_count: int | None = None,
) -> tuple[str, int]:
    """Render chronological packet from ``state`` and return ``(packet_text, collapsed_count)``."""
    sections: list[str] = []

    # 1. Header (+ optional experiment badge).
    header_text = str(ctx.bundle.get("header_text") or "").strip()
    exp_badge = str(ctx.bundle.get("exp_badge") or "").strip()
    raw_tail = [t for t in (ctx.bundle.get("tail_items") or ()) if isinstance(t, Mapping)]
    if include_tail_count is not None:
        raw_tail = raw_tail[:include_tail_count]
    if "transfer_sources" in ctx.bundle:
        ctx.transfer = _transfer_summary(ctx, state, raw_tail)
        header_text = _transfer_header(ctx, header_text)
    if header_text:
        if exp_badge and exp_badge not in header_text and "transfer_sources" not in ctx.bundle:
            sections.append(f"{header_text}\n{exp_badge}")
        else:
            sections.append(header_text)
    elif exp_badge:
        sections.append(exp_badge)

    # 2. Chronological body: fragments + uncovered messages.
    rendered_attached: set[str] = set()
    body_lines: list[str] = []
    collapsed_run = 0
    total_collapsed = 0

    def flush_collapsed() -> None:
        nonlocal collapsed_run
        if collapsed_run > 0:
            noun = "fragment" if collapsed_run == 1 else "fragments"
            body_lines.append(f"[… {collapsed_run} collapsed {noun} …]")
            collapsed_run = 0

    def render_message_block(ak: str) -> list[str]:
        m = ctx.msgs[ak]
        lvl = state.msg_level[ak]
        cid = str(m.get("chat_id") or "")
        exp_addr = str(m.get("expand_addr") or f"{m.get('turn')}/{m.get('side')}")
        is_full = (lvl >= 2) or bool(m.get("is_auto_full"))
        lines: list[str] = []
        if is_full:
            body = (
                str(m.get("full_text") or m.get("hl_text") or "").strip()
                if lvl >= 2
                else str(m.get("hl_text") or m.get("full_text") or "").strip()
            )
            lines.append(f"- {exp_addr} [full]: {body}")
        else:
            body = str(m.get("hl_text") or "").strip()
            extra = max(0, int(m.get("full_tokens") or 0) - int(m.get("hl_tokens") or 0))
            call = _format_expand_call(ctx.caller_chat, cid, exp_addr)
            lines.append(f"- {exp_addr}: {body} [{call} → +{extra} tok]")

        if is_full:
            live_a, soft_n, notes = ctx._msg_attachments(ak, for_full_or_auto=True)
            for _nkey, ntxt, _ntok in notes:
                if ntxt:
                    lines.append(f"  {ntxt}")
            for tak, txt, _tok in live_a:
                if tak not in state.msg_level and tak not in rendered_attached and txt:
                    rendered_attached.add(tak)
                    lines.append(f"  {txt}")
            for tak, txt, _tok in soft_n:
                if tak not in state.msg_level and tak not in rendered_attached and txt:
                    rendered_attached.add(tak)
                    lines.append(f"  {txt}")
        return lines

    # Build chronological stream of ("frag", qid) and ("uncovered", ak).
    timeline: list[tuple[tuple[Any, ...], str, str]] = []
    for qid in ctx.frag_order:
        f = ctx.frags[qid]
        ts = int(f.get("accepted_at_ns") or 0)
        timeline.append(((ts, 0, ctx._frag_chrono_key(qid)), "frag", qid))
    for ak in ctx.uncovered_msgs:
        if ak not in state.msg_level:
            continue
        m = ctx.msgs[ak]
        raw_ct = m.get("chrono_tuple")
        ts = int(raw_ct[0]) if isinstance(raw_ct, (list, tuple)) and raw_ct and isinstance(raw_ct[0], int) else 0
        timeline.append(((ts, 1, ctx._msg_chrono_key(ak)), "uncovered", ak))
    timeline.sort(key=lambda x: x[0])

    for _sort_key, item_kind, ident in timeline:
        if item_kind == "frag":
            if ident not in state.frag_log:
                collapsed_run += 1
                total_collapsed += 1
                continue
            flush_collapsed()
            f = ctx.frags[ident]
            cid = str(f.get("chat_id") or "")
            fid = str(f.get("frag_id") or ident)
            banner = str(f.get("status_banner") or "").strip()
            head_line = f"### {ident}" + (f" {banner}" if banner else "")
            frag_lines = [head_line]
            log_txt = str(f.get("log_text") or "").strip()
            if log_txt:
                frag_lines.append(log_txt)

            # Inline replacements: collapse to short_ptr when active_head is in packet.
            for rep in f.get("inline_replacements") or ():
                if not isinstance(rep, Mapping):
                    continue
                head = str(rep.get("active_head") or "").strip()
                raw_short = str(rep.get("short_ptr") or "").rstrip()
                raw_inline = str(rep.get("inline_block") or "").rstrip()
                rep_log = str(rep.get("log") or "").strip()
                if head and head in state.frag_log:
                    if raw_short:
                        frag_lines.append(raw_short if raw_short.startswith("  ") else f"  {raw_short}")
                elif raw_inline:
                    frag_lines.append(raw_inline)
                else:
                    if rep_log:
                        frag_lines.append(f"  ↳ {head or 'replacement'}: {rep_log}")
                    if raw_short:
                        frag_lines.append(raw_short if raw_short.startswith("  ") else f"    {raw_short}")

            # Messages inside this fragment (chronological).
            for ak in ctx.msgs_by_frag.get(ident, ()):
                if ak in state.msg_level:
                    frag_lines.extend(render_message_block(ak))

            # Work block (desc or full with single agent interpretation disclaimer).
            wlvl = state.work_level.get(ident, 0)
            if wlvl == 1:
                wdesc = str(f.get("work_desc_text") or "").strip()
                wextra = max(0, int(f.get("work_expand_extra_tokens") or 0))
                wcall = _format_expand_call(ctx.caller_chat, cid, f"{fid}/work")
                frag_lines.append(f"- {fid}/work: {wdesc} [{wcall} → +{wextra} tok]")
            elif wlvl >= 2:
                wfull = str(f.get("work_full_text") or "").strip()
                dup_prefix = f"[{DISCLAIMER_AGENT}]"
                if wfull.startswith(dup_prefix):
                    wfull = wfull[len(dup_prefix) :].lstrip("\n")
                frag_lines.append(f"- {fid}/work [{DISCLAIMER_AGENT}]:\n{wfull}")

            body_lines.append("\n".join(frag_lines))
        else:
            flush_collapsed()
            body_lines.extend(render_message_block(ident))

    flush_collapsed()
    if body_lines:
        sections.append("\n\n".join(body_lines))

    # 3. Hot tail (unfragmented_turns from Step 1).
    if raw_tail:
        tail_lines: list[str] = ["## Recent turns"]
        for item in raw_tail:
            txt = str(item.get("text") or "").strip()
            exp_c = str(item.get("expand_call") or "").strip()
            note = (
                " [unconfirmed tail]"
                if item.get("unconfirmed_target_tail") and "нефрагментированный хвост" not in txt
                else ""
            )
            trunc = (
                f" ({exp_c})"
                if item.get("truncated") and exp_c and exp_c not in txt
                else ""
            )
            if txt:
                tail_lines.append(f"{txt}{note}{trunc}")
        if len(tail_lines) > 1:
            sections.append("\n".join(tail_lines))

    # 4. Footer expand menu (top unbought offers).
    if footer_offers:
        foot_lines = ["## Expand"]
        for off in footer_offers:
            foot_lines.append(f"- {off['call']} (+{off['extra_tokens']} tok, {off['level']})")
        sections.append("\n".join(foot_lines))

    return "\n\n".join(sections), total_collapsed


def _rebuild_state(ctx: _BundleContext, steps: list[_StepSpec]) -> _PackState:
    rebuilt = _PackState()
    for step in steps:
        ctx.apply_step_into(step, rebuilt, record=True)
    return rebuilt


def pack_and_render_bundle(
    bundle: Mapping[str, Any],
    *,
    estimate_tokens_fn: Callable[[str], int] | None = None,
    gamma: float = RANK_COST_EXPONENT,
) -> dict[str, Any]:
    """Pack a candidate ``bundle`` under ``budget``, render chronologically, and enforce ``<= budget``.

    Returns ``{packet, tokens_est, selected_fragments, selected_messages, collapsed_count,
    footer_offers, bare_log_tokens}``.
    """
    est_fn = estimate_tokens_fn if estimate_tokens_fn is not None else chatmemory.estimate_tokens
    ctx = _BundleContext(bundle, gamma=gamma)
    state = _pack_steps(ctx)
    footer_offers = _compute_footer_offers(ctx, state)

    packet, collapsed_count = _render_packet(ctx, state, footer_offers)
    tokens_est = est_fn(packet)

    # Hard budget invariant (§6.4): first trim footer offers, then atomically roll back last accepted steps.
    if tokens_est > ctx.budget and footer_offers:
        trimmed = list(footer_offers)
        while trimmed and tokens_est > ctx.budget:
            trimmed.pop()
            packet, collapsed_count = _render_packet(ctx, state, trimmed)
            tokens_est = est_fn(packet)
        footer_offers = trimmed

    if tokens_est > ctx.budget and state.accepted_steps:
        kept_steps = list(state.accepted_steps)
        while kept_steps and tokens_est > ctx.budget:
            kept_steps.pop()
            state = _rebuild_state(ctx, kept_steps)
            footer_offers = []
            packet, collapsed_count = _render_packet(ctx, state, footer_offers)
            tokens_est = est_fn(packet)

    # Defensive fallback if header + tail alone exceeded budget.
    if tokens_est > ctx.budget:
        raw_tail_len = len([t for t in (ctx.bundle.get("tail_items") or ()) if isinstance(t, Mapping)])
        while raw_tail_len > 0 and tokens_est > ctx.budget:
            raw_tail_len -= 1
            packet, collapsed_count = _render_packet(ctx, state, [], include_tail_count=raw_tail_len)
            tokens_est = est_fn(packet)

    selected_fragments = {
        qid: {
            "log": True,
            "work_level": state.work_level.get(qid, 0),
        }
        for qid in ctx.frag_order
        if qid in state.frag_log
    }
    selected_messages = {
        ak: state.msg_level[ak]
        for ak in ctx.msg_order
        if ak in state.msg_level
    }

    return {
        "packet": packet,
        "transfer": ctx.transfer,
        "tokens_est": tokens_est,
        "selected_fragments": selected_fragments,
        "selected_messages": selected_messages,
        "collapsed_count": collapsed_count,
        "footer_offers": footer_offers,
        "bare_log_tokens": ctx.bare_log_tokens(state),
    }
