"""Synthetic tests for Stage 2 Wave 2b: memory_pack_engine.py.

Covers §6.1 (operational read_id registry & slice_expired), §6.3 items 3–5 (unified
S²/(Δtokens)^0.4 heap with reverse dependency index, oracle equivalence, bare_log_cap
freeing, inline replacement collapsing with delta_spent <= 0, auto-full ±1 non-recursion,
stateless 2-bucket explore=δ with Bucket 1 top-up), §6.4 (chronological render, natural
fr_99 < fr_100 order, collapsed counter, explicit foreign chat expand, hard atomic
rollback <= budget), and §8 items 5–6.

All records and IDs in this file are 100% synthetic (zero live IDs or user paths).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from backend import chatmemory, memory_index, memory_pack_engine
from backend.memory_pack_engine import (
    DISCLAIMER_AGENT,
    SliceAccessError,
    SliceExpiredError,
    SliceOutOfBoundsError,
    _BundleContext,
    _PackState,
    _pack_steps,
    clear_read_slices,
    pack_and_render_bundle,
    register_read_slice,
    u01,
    validate_expand_read_slice,
)

PROJ_ONE = "SYNTH_ONE"
PROJ_TWO = "SYNTH_TWO"
CHAT_SELF = "synth-chat-self"
CHAT_PARENT = "synth-chat-parent"
CHAT_OTHER = "synth-chat-other"
CHAT_READER_A = "synth-reader-alpha"
CHAT_READER_B = "synth-reader-beta"


def _make_frag(
    chat_id: str,
    frag_id: str,
    *,
    chrono_idx: int = 0,
    accepted_at_ns: int = 1000,
    w_frag: int = 3,
    p_base: float = 2.5,
    p_focused: float | None = None,
    admitted_log: bool = True,
    suppressed: bool = False,
    log_text: str = "",
    log_tokens: int = 40,
    status_banner: str = "",
    inline_replacements: list[dict[str, Any]] | None = None,
    has_work: bool = False,
    p_work: float = 2.0,
    p_work_focused: float | None = None,
    admitted_work: bool = False,
    work_desc_text: str = "",
    work_desc_tokens: int = 25,
    work_full_text: str = "",
    work_full_tokens: int = 90,
    work_expand_extra_tokens: int = 65,
    turns: list[int] | None = None,
) -> dict[str, Any]:
    qual_id = f"{chat_id}/{frag_id}"
    return {
        "qual_id": qual_id,
        "chat_id": chat_id,
        "frag_id": frag_id,
        "topic_id": "tp_01",
        "turns": turns if turns is not None else [chrono_idx + 1],
        "chrono_idx": chrono_idx,
        "accepted_at_ns": accepted_at_ns,
        "w_frag": w_frag,
        "d": 0,
        "p_base": p_base,
        "fb_frag": 0.0,
        "p_focused": p_base if p_focused is None else p_focused,
        "admitted_log": admitted_log,
        "suppressed": suppressed,
        "log_text": log_text or f"Dry factual log for {qual_id}.",
        "log_tokens": log_tokens,
        "status_banner": status_banner,
        "inline_replacements": inline_replacements or [],
        "has_work": has_work,
        "p_work": p_work,
        "p_work_focused": p_work if p_work_focused is None else p_work_focused,
        "admitted_work": admitted_work,
        "work_desc_text": work_desc_text,
        "work_desc_tokens": work_desc_tokens,
        "work_full_text": work_full_text,
        "work_full_tokens": work_full_tokens,
        "work_expand_extra_tokens": work_expand_extra_tokens,
    }


def _make_msg(
    chat_id: str,
    turn: int,
    side: str = "u",
    *,
    parent_frag_qual_id: str | None = None,
    w: int = 3,
    p_base: float = 2.5,
    p_focused: float | None = None,
    admitted_hl: bool = True,
    hl_kind: str = "quotes",
    hl_text: str = "",
    hl_tokens: int = 50,
    is_auto_full: bool = False,
    admitted_full: bool = True,
    full_text: str = "",
    full_tokens: int = 120,
    paired_arrows: list[dict[str, Any]] | None = None,
    soft_neighbors: list[dict[str, Any]] | None = None,
    ts_ns: int = 1000,
) -> dict[str, Any]:
    addr_key = f"{chat_id}:{turn}/{side}"
    expand_addr = f"{turn}/{side}"
    side_rank = 0 if side == "u" else 1
    return {
        "addr_key": addr_key,
        "chat_id": chat_id,
        "turn": turn,
        "side": side,
        "msg_id": "",
        "expand_addr": expand_addr,
        "parent_frag_qual_id": parent_frag_qual_id,
        "topic_id": "tp_01",
        "chrono_tuple": (ts_ns, chat_id, turn, side_rank),
        "w": w,
        "tag_count": 1 if hl_kind == "quotes" else 0,
        "tags": ["decision"] if hl_kind == "quotes" else [],
        "d": 0,
        "p_base": p_base,
        "boost_focus": 0.0,
        "p_focused": p_base if p_focused is None else p_focused,
        "admitted_hl": admitted_hl,
        "hl_kind": hl_kind,
        "hl_text": hl_text or f"Highlight {addr_key}.",
        "hl_tokens": hl_tokens,
        "is_auto_full": is_auto_full,
        "admitted_full": admitted_full,
        "full_text": full_text or f"Full verbatim message body for {addr_key}.",
        "full_tokens": full_tokens,
        "paired_arrows": paired_arrows or [],
        "soft_neighbors": soft_neighbors or [],
    }


def _make_bundle(
    *,
    caller_chat: str = CHAT_SELF,
    budget: int = 2000,
    explore: float = 0.0,
    header_text: str = "# Memory context",
    header_tokens: int = 20,
    overhead_reserve: int = 60,
    tail_items: list[dict[str, Any]] | None = None,
    tail_tokens: int = 0,
    bare_log_cap: int | None = None,
    fragments: list[dict[str, Any]] | None = None,
    messages: list[dict[str, Any]] | None = None,
    exp_badge: str = "",
) -> dict[str, Any]:
    return {
        "caller_chat": caller_chat,
        "project": PROJ_ONE,
        "target": {"kind": "chat", "id": caller_chat, "topic": "", "title": "Synth", "summary": "Test"},
        "budget": budget,
        "explore": explore,
        "entry_mode": "fresh",
        "exp_badge": exp_badge,
        "access_epoch": 1,
        "allowed_cutoffs": {},
        "header_cap": 200,
        "overhead_reserve": overhead_reserve,
        "tail_cap": 500,
        "bare_log_cap": bare_log_cap,
        "header_text": header_text,
        "header_tokens": header_tokens,
        "tail_items": tail_items or [],
        "tail_tokens": tail_tokens,
        "fragments": fragments or [],
        "messages": messages or [],
    }


def _oracle_pack_canonical(ctx: _BundleContext) -> _PackState:
    """Reference brute-force full-recompute oracle for verifying heap + reverse-index equivalence."""
    state = _PackState()
    while True:
        spent = ctx.state_tokens(state)
        best_key: tuple[float, float, tuple[Any, ...], str] | None = None
        best_step = None
        for step in ctx.steps.values():
            if ctx.is_noop(step, state):
                continue
            delta, trial = ctx.delta_spent(step, state, spent)
            if spent + delta > ctx.rem:
                continue
            if step.kind == memory_pack_engine.STEP_KIND_FRAG_LOG:
                if ctx.bare_log_tokens(trial) > ctx.bare_log_cap:
                    continue
            r = ctx.step_rank(step, delta)
            cand_key = (-r, -step.p_base, step.chrono_sort, step.canonical_key)
            if best_key is None or cand_key < best_key:
                best_key = cand_key
                best_step = step
        if best_step is None:
            break
        ctx.apply_step_into(best_step, state, record=True)
    return state


# ---------------------------------------------------------------------------
# §8.5: Heap + reverse index equivalence vs brute-force full-recompute oracle
# ---------------------------------------------------------------------------


def test_heap_with_reverse_index_matches_brute_force_oracle() -> None:
    f1 = _make_frag(
        CHAT_SELF, "fr_01", chrono_idx=0, accepted_at_ns=100, p_base=3.8, log_tokens=60,
        status_banner="[cancelled]",
        inline_replacements=[{
            "active_head": f"{CHAT_OTHER}/fr_02",
            "chain": [f"{CHAT_OTHER}/fr_02"],
            "log": "New replacement full log explaining the new rule.",
            "inline_tokens": 180,
            "short_ptr": f"[replaced -> {CHAT_OTHER}/fr_02]",
            "short_tokens": 12,
        }],
    )
    f2 = _make_frag(
        CHAT_OTHER, "fr_02", chrono_idx=1, accepted_at_ns=200, p_base=2.2, log_tokens=110,
        has_work=True, admitted_work=True, p_work=2.1,
        work_desc_text="Checked module boundaries.", work_desc_tokens=30,
        work_full_text="Where: engine.py\nFindings: verified lock order.", work_full_tokens=95,
    )
    f3 = _make_frag(
        CHAT_SELF, "fr_03", chrono_idx=2, accepted_at_ns=300, p_base=3.0, log_tokens=90,
    )
    f4 = _make_frag(
        CHAT_SELF, "fr_04", chrono_idx=3, accepted_at_ns=400, p_base=2.6, log_tokens=85,
    )

    m1 = _make_msg(
        CHAT_SELF, 3, "u", parent_frag_qual_id=f"{CHAT_SELF}/fr_03",
        p_base=3.1, hl_kind="quotes", hl_tokens=45, full_tokens=120,
        paired_arrows=[
            {"kind": "live", "target_addr_key": f"{CHAT_SELF}:3/a", "context_text": "Paired reply 3/a.", "context_tokens": 35},
            {"kind": "note", "text": "[partner 2/a cancelled]", "tokens": 10},
        ],
        soft_neighbors=[{"target_addr_key": f"{CHAT_SELF}:3/a", "text": "Soft neighbor 3/a.", "tokens": 20}],
        ts_ns=300,
    )
    m2 = _make_msg(
        CHAT_SELF, 3, "a", parent_frag_qual_id=f"{CHAT_SELF}/fr_03",
        p_base=2.0, hl_kind="highlights", hl_tokens=40, full_tokens=95, ts_ns=310,
    )
    m3 = _make_msg(
        CHAT_SELF, 4, "u", parent_frag_qual_id=f"{CHAT_SELF}/fr_04",
        p_base=2.8, hl_kind="quotes", hl_tokens=30, full_tokens=30, is_auto_full=True, admitted_full=False,
        soft_neighbors=[{"target_addr_key": f"{CHAT_SELF}:4/a", "text": "Auto-full neighbor 4/a.", "tokens": 25}],
        ts_ns=400,
    )
    m_uncovered = _make_msg(
        CHAT_SELF, 1, "u", parent_frag_qual_id=None,
        p_base=4.5, hl_kind="quotes", hl_tokens=35, full_tokens=80, ts_ns=50,
    )

    # Tight bare_log_cap (260) and tight rem (750) to trigger replacement collapse,
    # bare_log_cap deferral/freeing, oversized skips, and attachment promotion.
    bundle = _make_bundle(
        budget=830, header_tokens=20, overhead_reserve=60, bare_log_cap=260,
        fragments=[f1, f2, f3, f4],
        messages=[m1, m2, m3, m_uncovered],
    )
    ctx = _BundleContext(bundle)
    heap_state = _pack_steps(ctx)
    oracle_state = _oracle_pack_canonical(ctx)

    assert [s.step_id for s in heap_state.accepted_steps] == [s.step_id for s in oracle_state.accepted_steps]
    assert heap_state.frag_log == oracle_state.frag_log
    assert heap_state.msg_level == oracle_state.msg_level
    assert heap_state.work_level == oracle_state.work_level
    assert ctx.state_tokens(heap_state) == ctx.state_tokens(oracle_state)
    assert ctx.bare_log_tokens(heap_state) == ctx.bare_log_tokens(oracle_state)


# ---------------------------------------------------------------------------
# §8.5: Replacement collapse (delta <= 0), oversized skip, bare_log_cap freeing
# ---------------------------------------------------------------------------


def test_inline_replacement_collapse_negative_delta_and_oversized_skip() -> None:
    # Old suppressed frag pays log(50) + inline(350) = 400.
    # Buying replacement frag costs log(200) and collapses 350 -> 15 => delta_spent = -135 <= 0!
    # That frees 135 tokens, allowing a 120-token uncovered message (initially oversized at 400+120>460) to fit!
    f_old = _make_frag(
        CHAT_SELF, "fr_01", chrono_idx=0, accepted_at_ns=100, p_base=5.0,
        suppressed=True, log_tokens=50, status_banner="[cancelled -> synth-chat-other/fr_02]",
        inline_replacements=[{
            "active_head": f"{CHAT_OTHER}/fr_02",
            "chain": [f"{CHAT_OTHER}/fr_02"],
            "log": "VERY LONG INLINE REPLACEMENT LOG THAT COLLAPSES ONCE BOUGHT.",
            "inline_tokens": 350,
            "short_ptr": f"[replaced -> {CHAT_OTHER}/fr_02]",
            "short_tokens": 15,
        }],
    )
    f_rep = _make_frag(
        CHAT_OTHER, "fr_02", chrono_idx=1, accepted_at_ns=200, p_base=3.0,
        log_text="Canonical replacement log in its own section.", log_tokens=200,
    )
    m_giant = _make_msg(
        CHAT_SELF, 2, "u", parent_frag_qual_id=None,
        p_base=6.0, hl_kind="quotes", hl_tokens=900, admitted_full=False, ts_ns=250,
    )
    m_small = _make_msg(
        CHAT_SELF, 3, "u", parent_frag_qual_id=None,
        p_base=2.5, hl_kind="quotes", hl_tokens=120, admitted_full=False, ts_ns=300,
    )

    bundle = _make_bundle(
        budget=540, header_tokens=20, overhead_reserve=60, bare_log_cap=460,
        fragments=[f_old, f_rep],
        messages=[m_giant, m_small],
    )
    # rem = 460: m_giant (900) is skipped; f_old (400) + f_rep (-135 => 265) + m_small (+120 => 385) all fit!
    res = pack_and_render_bundle(bundle)
    assert f"{CHAT_SELF}/fr_01" in res["selected_fragments"]
    assert f"{CHAT_OTHER}/fr_02" in res["selected_fragments"]
    assert f"{CHAT_SELF}:2/u" not in res["selected_messages"]
    assert f"{CHAT_SELF}:3/u" in res["selected_messages"]
    # Collapsed inline log must NOT be duplicated in rendered output; short_ptr appears instead.
    assert "VERY LONG INLINE REPLACEMENT LOG" not in res["packet"]
    assert f"[replaced -> {CHAT_OTHER}/fr_02]" in res["packet"]
    assert res["tokens_est"] <= 540


def test_bare_log_cap_freeing_and_dependency_bypass() -> None:
    # bare_log_cap = 100. f1 log=90 fills bare_log_cap. f2 log=90 is deferred by bare_log_cap!
    # Buying m1 inside f1 makes f1 non-bare -> frees 90 of bare_log_cap -> f2 log=90 enters!
    # Meanwhile m3 inside f3 (log=120 > bare_log_cap=100) pulls f3's log as a dependency (bypasses bare_log_cap)!
    f1 = _make_frag(CHAT_SELF, "fr_01", chrono_idx=0, accepted_at_ns=100, p_base=4.0, log_tokens=90)
    f2 = _make_frag(CHAT_SELF, "fr_02", chrono_idx=1, accepted_at_ns=200, p_base=3.5, log_tokens=90)
    f3 = _make_frag(CHAT_SELF, "fr_03", chrono_idx=2, accepted_at_ns=300, p_base=3.0, log_tokens=120)
    m1 = _make_msg(CHAT_SELF, 1, "u", parent_frag_qual_id=f"{CHAT_SELF}/fr_01", p_base=2.8, hl_tokens=40, admitted_full=False)
    m3 = _make_msg(CHAT_SELF, 3, "u", parent_frag_qual_id=f"{CHAT_SELF}/fr_03", p_base=4.5, hl_tokens=30, admitted_full=False)

    bundle = _make_bundle(
        budget=1500, header_tokens=20, overhead_reserve=60, bare_log_cap=100,
        fragments=[f1, f2, f3],
        messages=[m1, m3],
    )
    res = pack_and_render_bundle(bundle)
    assert f"{CHAT_SELF}/fr_01" in res["selected_fragments"]
    assert f"{CHAT_SELF}/fr_02" in res["selected_fragments"]  # unblocked after f1 became non-bare!
    assert f"{CHAT_SELF}/fr_03" in res["selected_fragments"]  # pulled as dependency of m3 despite log > bare_log_cap!
    assert res["bare_log_tokens"] <= 100


# ---------------------------------------------------------------------------
# §8.5: Auto-full ±1 non-recursion, uncovered messages, suppressed clamp, work disclaimer
# ---------------------------------------------------------------------------


def test_auto_full_soft_neighbors_non_recursive_uncovered_and_suppressed() -> None:
    f1 = _make_frag(
        CHAT_SELF, "fr_01", chrono_idx=0, accepted_at_ns=100, p_base=3.5, log_tokens=40,
        has_work=True, admitted_work=True, p_work=3.5,
        work_desc_text="Audited queue.", work_desc_tokens=20,
        work_full_text="Where: queue.py\nFindings: bounded heap.", work_full_tokens=50,
    )
    f_sup = _make_frag(
        CHAT_SELF, "fr_02", chrono_idx=1, accepted_at_ns=200, p_base=3.0, log_tokens=40,
        suppressed=True, has_work=True, admitted_work=True,
    )
    # m1 is auto_full and pulls neighbor m2 via soft_neighbors; m2 is ALSO auto_full with soft_neighbors -> m3,
    # but m2 is NOT bought as primary (admitted_hl=False), so m3 MUST NOT be pulled recursively!
    m1 = _make_msg(
        CHAT_SELF, 1, "u", parent_frag_qual_id=f"{CHAT_SELF}/fr_01",
        p_base=4.0, hl_tokens=30, full_tokens=30, is_auto_full=True, admitted_full=False,
        hl_text="Short decisive user answer.",
        soft_neighbors=[{"target_addr_key": f"{CHAT_SELF}:1/a", "text": "Neighbor 1/a snippet.", "tokens": 20}],
    )
    m2 = _make_msg(
        CHAT_SELF, 1, "a", parent_frag_qual_id=f"{CHAT_SELF}/fr_01",
        admitted_hl=False, admitted_full=False, is_auto_full=True,
        soft_neighbors=[{"target_addr_key": f"{CHAT_SELF}:2/u", "text": "SECOND HOP MUST NOT APPEAR.", "tokens": 20}],
    )
    m_sup_child = _make_msg(
        CHAT_SELF, 2, "u", parent_frag_qual_id=f"{CHAT_SELF}/fr_02",
        p_base=5.0, admitted_hl=True, admitted_full=True, hl_text="MUST STAY CLAMPED.",
    )
    m_uncovered = _make_msg(
        CHAT_SELF, 9, "u", parent_frag_qual_id=None,
        p_base=4.5, hl_tokens=25, full_tokens=25, is_auto_full=True, admitted_full=False,
        hl_text="Uncovered carry prompt.", ts_ns=900,
    )

    bundle = _make_bundle(
        budget=1800, fragments=[f1, f_sup], messages=[m1, m2, m_sup_child, m_uncovered],
    )
    res = pack_and_render_bundle(bundle)
    pkt = res["packet"]
    assert "[full]: Short decisive user answer." in pkt
    assert "Neighbor 1/a snippet." in pkt
    assert "SECOND HOP MUST NOT APPEAR." not in pkt
    assert "MUST STAY CLAMPED." not in pkt
    assert res["selected_fragments"][f"{CHAT_SELF}/fr_02"]["work_level"] == 0
    assert DISCLAIMER_AGENT in pkt
    assert "Uncovered carry prompt." in pkt
    assert res["selected_messages"][f"{CHAT_SELF}:9/u"] == 1


# ---------------------------------------------------------------------------
# §6.4: Chronological render (fr_99 < fr_100), collapsed counter, foreign expand, empty frags
# ---------------------------------------------------------------------------


def test_chronological_render_collapsed_counter_foreign_expand_and_empty_frags() -> None:
    # Natural sort fr_99 < fr_100 + consecutive collapsed fragments grouped into one counter line.
    f99 = _make_frag(CHAT_PARENT, "fr_99", chrono_idx=0, accepted_at_ns=1000, p_base=4.0, log_tokens=30)
    f_col_1 = _make_frag(CHAT_PARENT, "fr_97", chrono_idx=1, accepted_at_ns=1001, admitted_log=False)
    f_col_2 = _make_frag(CHAT_PARENT, "fr_98", chrono_idx=2, accepted_at_ns=1002, admitted_log=False)
    f100 = _make_frag(CHAT_SELF, "fr_100", chrono_idx=3, accepted_at_ns=1003, p_base=4.0, log_tokens=30)

    # Foreign message (CHAT_PARENT != CHAT_SELF) MUST include explicit chat="synth-chat-parent" in expand hint.
    m_foreign = _make_msg(
        CHAT_PARENT, 5, "a", parent_frag_qual_id=f"{CHAT_PARENT}/fr_99",
        p_base=3.0, hl_tokens=30, full_tokens=2000, admitted_full=False, ts_ns=1000,
    )
    # Local message (CHAT_SELF == caller_chat) omits chat= in expand hint.
    m_local = _make_msg(
        CHAT_SELF, 12, "a", parent_frag_qual_id=f"{CHAT_SELF}/fr_100",
        p_base=3.0, hl_tokens=30, full_tokens=2000, admitted_full=False, ts_ns=1003,
    )

    bundle = _make_bundle(
        caller_chat=CHAT_SELF, budget=1600,
        fragments=[f100, f_col_2, f_col_1, f99],
        messages=[m_foreign, m_local],
    )
    res = pack_and_render_bundle(bundle)
    pkt = res["packet"]
    assert pkt.index(f"{CHAT_PARENT}/fr_99") < pkt.index(f"{CHAT_SELF}/fr_100")
    assert res["collapsed_count"] == 2
    assert "2 collapsed fragments" in pkt
    assert f'chat_memory(chat="{CHAT_PARENT}", expand=["5/a"])' in pkt
    assert 'chat_memory(expand=["12/a"])' in pkt

    # Empty fragments=[] with tail + uncovered message works without error.
    empty_bundle = _make_bundle(
        budget=1500, fragments=[],
        messages=[_make_msg(CHAT_SELF, 1, "u", parent_frag_qual_id=None, hl_tokens=20, admitted_full=False)],
        tail_items=[{"chat_id": CHAT_SELF, "turn": 2, "text": "Latest turn text.", "tokens": 10}],
        tail_tokens=10,
    )
    empty_res = pack_and_render_bundle(empty_bundle)
    assert empty_res["selected_fragments"] == {}
    assert empty_res["collapsed_count"] == 0
    assert empty_res["tokens_est"] <= 1500


# ---------------------------------------------------------------------------
# §6.4: Hard budget invariant & atomic step rollback
# ---------------------------------------------------------------------------


def test_atomic_rollback_guarantees_rendered_tokens_within_budget() -> None:
    # Deliberately underestimate candidate token counts vs real rendered text length so Step 3
    # triggers footer trimming AND atomic step rollback, including rolling back a replacement
    # whose rollback re-expands an inline log until rendered tokens_est <= budget!
    long_log = "Detailed technical findings about transactional locking and replay snapshots. " * 25
    f1 = _make_frag(
        CHAT_SELF, "fr_01", chrono_idx=0, accepted_at_ns=100, p_base=5.0,
        log_text=long_log, log_tokens=20,
        inline_replacements=[{
            "active_head": f"{CHAT_OTHER}/fr_02",
            "chain": [f"{CHAT_OTHER}/fr_02"],
            "log": "Expanded replacement log " * 40,
            "inline_tokens": 30,
            "short_ptr": f"[replaced -> {CHAT_OTHER}/fr_02]",
            "short_tokens": 5,
        }],
    )
    f2 = _make_frag(
        CHAT_OTHER, "fr_02", chrono_idx=1, accepted_at_ns=200, p_base=4.0,
        log_text=long_log, log_tokens=20,
    )
    m1 = _make_msg(
        CHAT_SELF, 1, "u", parent_frag_qual_id=f"{CHAT_SELF}/fr_01",
        p_base=4.5, hl_text="Quote text " * 30, hl_tokens=15,
        full_text="Full text " * 80, full_tokens=25,
    )

    tight_budget = 350
    bundle = _make_bundle(
        budget=tight_budget, header_tokens=10, overhead_reserve=10,
        fragments=[f1, f2], messages=[m1],
    )
    res = pack_and_render_bundle(bundle, estimate_tokens_fn=chatmemory.estimate_tokens)
    assert res["tokens_est"] <= tight_budget
    assert chatmemory.estimate_tokens(res["packet"]) == res["tokens_est"]
    # Atomic invariant: if a message of fr_01 survived, fr_01's log MUST also be present.
    if f"{CHAT_SELF}:1/u" in res["selected_messages"]:
        assert f"{CHAT_SELF}/fr_01" in res["selected_fragments"]


# ---------------------------------------------------------------------------
# §8.6: Stateless 2-bucket explore=δ (determinism, no false novelty, top-up, 22-chat divergence)
# ---------------------------------------------------------------------------


def test_stateless_explore_determinism_no_false_novelty_topup_and_rich_divergence() -> None:
    assert 0.0 <= u01(CHAT_READER_A, "k") < 1.0
    assert u01(CHAT_READER_A, "k") == u01(CHAT_READER_A, "k")

    # 1. Short chat / δ = 1.0: everything fits in canonical -> Bucket 2 has 0 novel steps ->
    #    Bucket 1 top-up fills all items cleanly (no empty packet!).
    short_frags = [
        _make_frag(CHAT_SELF, f"fr_{i:02d}", chrono_idx=i, accepted_at_ns=i * 100, p_base=3.0, log_tokens=35)
        for i in range(1, 4)
    ]
    short_msgs = [
        _make_msg(CHAT_SELF, i, "u", parent_frag_qual_id=f"{CHAT_SELF}/fr_{i:02d}", p_base=3.0, hl_tokens=30, full_tokens=60)
        for i in range(1, 4)
    ]
    short_bundle = _make_bundle(
        caller_chat=CHAT_READER_A, budget=1800, explore=1.0,
        fragments=short_frags, messages=short_msgs,
    )
    short_res = pack_and_render_bundle(short_bundle)
    assert len(short_res["selected_fragments"]) == 3
    assert len(short_res["selected_messages"]) == 3

    # 2. Rich 22-chat pool under constrained budget: byte-for-byte determinism per caller,
    #    distinct selections across different callers at δ = 0.35, and no false novelty on already-canonical addrs.
    frags_22: list[dict[str, Any]] = []
    msgs_22: list[dict[str, Any]] = []
    for idx in range(22):
        cid = f"synth-pool-{idx:02d}"
        fid = f"fr_{idx + 1:02d}"
        qid = f"{cid}/{fid}"
        frags_22.append(
            _make_frag(
                cid, fid, chrono_idx=idx, accepted_at_ns=(idx + 1) * 1000,
                p_base=2.5 + (idx % 5) * 0.2, log_tokens=65,
                log_text=f"Pool fragment {idx:02d} summary.",
            ),
        )
        msgs_22.append(
            _make_msg(
                cid, 1, "u", parent_frag_qual_id=qid,
                p_base=2.4 + (idx % 4) * 0.25, hl_tokens=55, full_tokens=150,
                hl_text=f"Pool quote {idx:02d}.", full_text=f"Pool full body {idx:02d}.",
                ts_ns=(idx + 1) * 1000,
            ),
        )

    b_a1 = _make_bundle(caller_chat=CHAT_READER_A, budget=1500, explore=0.35, fragments=frags_22, messages=msgs_22)
    b_a2 = _make_bundle(caller_chat=CHAT_READER_A, budget=1500, explore=0.35, fragments=frags_22, messages=msgs_22)
    b_b = _make_bundle(caller_chat=CHAT_READER_B, budget=1500, explore=0.35, fragments=frags_22, messages=msgs_22)
    b_canon = _make_bundle(caller_chat=CHAT_READER_A, budget=1500, explore=0.0, fragments=frags_22, messages=msgs_22)

    res_a1 = pack_and_render_bundle(b_a1)
    res_a2 = pack_and_render_bundle(b_a2)
    res_b = pack_and_render_bundle(b_b)
    res_canon = pack_and_render_bundle(b_canon)

    # Byte-for-byte determinism for same caller.
    assert res_a1["packet"] == res_a2["packet"]
    assert res_a1["selected_fragments"] == res_a2["selected_fragments"]
    assert res_a1["selected_messages"] == res_a2["selected_messages"]
    # Budget respected everywhere.
    assert res_a1["tokens_est"] <= 1500 and res_b["tokens_est"] <= 1500
    # Divergence on rich 22-chat pool (between callers and vs canonical).
    assert (res_a1["selected_fragments"], res_a1["selected_messages"]) != (
        res_b["selected_fragments"], res_b["selected_messages"],
    )
    assert (res_a1["selected_fragments"], res_a1["selected_messages"]) != (
        res_canon["selected_fragments"], res_canon["selected_messages"],
    )


# ---------------------------------------------------------------------------
# §6.1: Operational read_id registry (mr_<12 hex>, access_epoch, cutoffs, LRU)
# ---------------------------------------------------------------------------


def _mk_chat_dir(root: Path, project: str, agent_id: str) -> Path:
    d = root / "projects" / project / "chats" / agent_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "chat.md").write_text("## Turn 1 · 2026-12-19T00:00:00\n**User**: hi\n**Agent**: ok\n", encoding="utf-8")
    return d


def test_operational_read_slice_registry_epoch_access_cutoff_and_lru(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "data"
    root.mkdir()
    clear_read_slices(root)
    _mk_chat_dir(root, PROJ_ONE, CHAT_SELF)
    parent_dir = _mk_chat_dir(root, PROJ_ONE, CHAT_PARENT)
    _mk_chat_dir(root, PROJ_TWO, CHAT_OTHER)

    idx = memory_index.get_memory_index(root)
    epoch0 = idx.access_epoch

    rid = register_read_slice(
        root,
        caller_chat=CHAT_SELF,
        project=PROJ_ONE,
        target_kind="chat",
        access_epoch=epoch0,
        allowed_cutoffs={CHAT_SELF: 999_999_999, CHAT_PARENT: 5},
    )
    assert re.fullmatch(r"mr_[0-9a-f]{12}", rid)

    # Allowed: own chat and ancestor turns <= 5 and fragment_max_turn <= 5.
    ok_self = validate_expand_read_slice(
        root, read_id=rid, caller_chat=CHAT_SELF, target_chat=CHAT_SELF, requested_turns=(1, 9),
    )
    assert ok_self["read_id"] == rid
    ok_parent = validate_expand_read_slice(
        root, read_id=rid, caller_chat=CHAT_SELF, target_chat=CHAT_PARENT, requested_turns=(3, 5), fragment_max_turn=5,
    )
    assert ok_parent["allowed_cutoffs"][CHAT_PARENT] == 5

    # Refused (422 SliceOutOfBoundsError): turn > cutoff or fragment_max_turn > cutoff (e.g., after late PATCH).
    with pytest.raises(SliceOutOfBoundsError, match="slice_out_of_bounds") as exc_turn:
        validate_expand_read_slice(
            root, read_id=rid, caller_chat=CHAT_SELF, target_chat=CHAT_PARENT, requested_turns=(6,),
        )
    assert exc_turn.value.status_code == 422

    with pytest.raises(SliceOutOfBoundsError, match="slice_out_of_bounds"):
        validate_expand_read_slice(
            root, read_id=rid, caller_chat=CHAT_SELF, target_chat=CHAT_PARENT, fragment_max_turn=7,
        )

    # Refused (422 SliceOutOfBoundsError): chat outside allowed_cutoffs whitelist (e.g. later #inherit Q) without evicting rid!
    with pytest.raises(SliceOutOfBoundsError, match="slice_out_of_bounds"):
        validate_expand_read_slice(
            root, read_id=rid, caller_chat=CHAT_SELF, target_chat=CHAT_OTHER, requested_turns=(1,),
        )

    # Refused (403 SliceAccessError): caller chat mismatch (foreign chat cannot use another chat's read_id!).
    with pytest.raises(SliceAccessError, match="belongs to another chat") as exc_owner:
        validate_expand_read_slice(
            root, read_id=rid, caller_chat=CHAT_PARENT, target_chat=CHAT_SELF,
        )
    assert exc_owner.value.status_code == 403

    # target_kind == "task" uses allowed_cutoffs={} (no fork cutoffs; enforces caller, epoch, existence & project rights).
    rid_task = register_read_slice(
        root, caller_chat=CHAT_SELF, project=PROJ_ONE, target_kind="task",
        access_epoch=epoch0, allowed_cutoffs={},
    )
    validate_expand_read_slice(
        root, read_id=rid_task, caller_chat=CHAT_SELF, target_chat=CHAT_PARENT, requested_turns=(99,),
    )
    with pytest.raises(SliceExpiredError, match="slice_expired"):
        validate_expand_read_slice(
            root, read_id=rid_task, caller_chat=CHAT_SELF, target_chat=CHAT_OTHER, requested_turns=(1,),
        )

    # Refused & evicted immediately when access_epoch bumps (e.g. chatmove / membership change).
    memory_index.bump_access_epoch(root)
    with pytest.raises(SliceExpiredError, match="slice_expired") as exc_epoch:
        validate_expand_read_slice(
            root, read_id=rid, caller_chat=CHAT_SELF, target_chat=CHAT_PARENT, requested_turns=(1,),
        )
    assert exc_epoch.value.status_code == 409

    # Register fresh slice at new epoch, then delete target chat -> slice_expired.
    epoch1 = idx.access_epoch
    rid2 = register_read_slice(
        root, caller_chat=CHAT_SELF, project=PROJ_ONE, target_kind="chat",
        access_epoch=epoch1, allowed_cutoffs={CHAT_SELF: 999_999_999, CHAT_PARENT: 5},
    )
    (parent_dir / "chat.md").unlink()
    parent_dir.rmdir()
    with pytest.raises(SliceExpiredError, match="slice_expired"):
        validate_expand_read_slice(
            root, read_id=rid2, caller_chat=CHAT_SELF, target_chat=CHAT_PARENT, requested_turns=(1,),
        )

    # Server restart / clear_read_slices -> slice_expired.
    epoch2 = idx.access_epoch
    rid3 = register_read_slice(
        root, caller_chat=CHAT_SELF, project=PROJ_ONE, target_kind="chat",
        access_epoch=epoch2, allowed_cutoffs={CHAT_SELF: 999_999_999},
    )
    clear_read_slices(root)
    with pytest.raises(SliceExpiredError, match="slice_expired"):
        validate_expand_read_slice(root, read_id=rid3, caller_chat=CHAT_SELF, target_chat=CHAT_SELF)

    # Bounded LRU eviction works cleanly.
    monkeypatch.setattr(memory_pack_engine, "MAX_OPERATIONAL_READ_SLICES", 2)
    r_a = register_read_slice(
        root, caller_chat=CHAT_SELF, project=PROJ_ONE, target_kind="chat",
        access_epoch=epoch2, allowed_cutoffs={CHAT_SELF: 999_999_999},
    )
    r_b = register_read_slice(
        root, caller_chat=CHAT_SELF, project=PROJ_ONE, target_kind="chat",
        access_epoch=epoch2, allowed_cutoffs={CHAT_SELF: 999_999_999},
    )
    # Touch r_a so r_b becomes LRU, then insert r_c -> r_b evicted, r_a and r_c stay!
    validate_expand_read_slice(root, read_id=r_a, caller_chat=CHAT_SELF, target_chat=CHAT_SELF)
    r_c = register_read_slice(
        root, caller_chat=CHAT_SELF, project=PROJ_ONE, target_kind="chat",
        access_epoch=epoch2, allowed_cutoffs={CHAT_SELF: 999_999_999},
    )
    validate_expand_read_slice(root, read_id=r_a, caller_chat=CHAT_SELF, target_chat=CHAT_SELF)
    validate_expand_read_slice(root, read_id=r_c, caller_chat=CHAT_SELF, target_chat=CHAT_SELF)
    with pytest.raises(SliceExpiredError, match="slice_expired"):
        validate_expand_read_slice(root, read_id=r_b, caller_chat=CHAT_SELF, target_chat=CHAT_SELF)
    clear_read_slices(root)


def test_gamma_is_local_to_each_pack_and_changes_cost_ranking() -> None:
    bundle = _make_bundle(
        budget=500, bare_log_cap=420, fragments=[
            _make_frag(CHAT_SELF, "fr_01", p_base=4.0, log_tokens=400, log_text="long"),
            _make_frag(CHAT_SELF, "fr_02", p_base=2.5, log_tokens=100, log_text="short"),
        ],
    )
    default = pack_and_render_bundle(bundle)
    assert f"{CHAT_SELF}/fr_01" in default["selected_fragments"]
    alternate = pack_and_render_bundle(bundle, gamma=1.0)
    assert f"{CHAT_SELF}/fr_02" in alternate["selected_fragments"]
    assert alternate["tokens_est"] <= bundle["budget"]
    assert pack_and_render_bundle(bundle, gamma=memory_pack_engine.RANK_COST_EXPONENT) == default
    assert pack_and_render_bundle(bundle) == default
