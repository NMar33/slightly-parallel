"""Synthetic tests for Stage 2 Wave 2a: memory_scoring, memory_invalidation, and watcher.py.

Covers §2.1, §3.1–3.2, §4.1–4.3, §5.1–5.2, and §8 items 1–4 of the Stage 2 spec.
All records and IDs in this file are 100% synthetic.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from watchdog.events import FileCreatedEvent

from backend import corelib, csvio, marklib
from backend.db import ViewStore
from backend.memory_invalidation import (
    InvalidationRefused,
    collect_revocations,
    compute_p_inv,
    evaluate_invalidation_status,
    is_invalidated_admitted,
    load_project_tasks,
    load_visible_cores,
    next_accepted_at_ns,
    select_anchor_snapshot,
    validate_and_prepare_invalidations,
    validate_operator_patch,
)
from backend.memory_scoring import (
    MATRIX_B,
    MessageMarkupState,
    MessageNode,
    apply_sliding_window,
    chronological_order,
    compute_ages,
    decay_score,
    extract_raw_text_tags,
    fragment_weight,
    is_admitted,
    is_closed_in_core,
    matrix_b,
    message_base_weight,
    parse_message_markup_state,
    resolve_message_tags,
    retro_boost_weight,
    work_decay_score,
)
from backend.watcher import DebouncedHandler

PROJ_A = "SYNTH_A"
CHAT_OLD = "cc-synth101"
CHAT_NEW = "codex-synth202"
CHAT_CHILD = "ag-synth303"
CHAT_SIB = "ag-synth404"
CHAT_GRAND = "ag-synth505"
TK_A = "tk_syntha01"
TK_B = "tk_synthb02"
TK_X = "tk_synthx03"
TK_OTHER = "tk_syntho04"
CR_C = "cr_synthc01"
CR_D = "cr_synthd02"
CR_Z = "cr_synthz03"
CR_HIDDEN = "cr_synthh04"


# ---------------------------------------------------------------------------
# §8.1: Tag extractor, marks.csv reconciliation, Matrix B, retro-boost, #carry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SpanObj:
    start: int
    end: int


def test_extract_raw_text_tags_keeps_pasted_and_code_masks_quote_spans_and_honors_mute_loud() -> None:
    # 1. Tags inside external <pasted_content> AND inside fenced/inline code are PRESERVED (C02 consistency with marks.csv).
    pasted_and_code = (
        '<pasted_content id="1">Design note #vision and #rule</pasted_content>\n'
        "```python\n"
        "#carry\n"
        "```\n"
        "Inline `#pin` also stays active."
    )
    assert extract_raw_text_tags(pasted_and_code) == {"vision", "rule", "carry", "pin"}

    # 2. Confirmed quote_spans are masked across ALL 4 supported shapes: (s, e) tuple, .start/.end obj, {"s","e"}, {"span":[s,e]}.
    quoted_text = "Quoted A: #vision\nQuoted B: #decision\nQuoted C: #carry\nQuoted D: #pin\nOwn note: #rule"
    l0 = quoted_text.index("Quoted B:")
    l1 = quoted_text.index("Quoted C:")
    l2 = quoted_text.index("Quoted D:")
    l3 = quoted_text.index("Own note:")
    assert extract_raw_text_tags(
        quoted_text,
        quote_spans=[(0, l0), _SpanObj(l0, l1), {"s": l1, "e": l2}, {"span": [l2, l3]}],
    ) == {"rule"}

    # 3. Excluded variants: #problem solved, #important-task / -agent (#important-message stars the message per §4.1 & marklib.py).
    excluded = "#problem solved and #important-task #important-agent"
    assert extract_raw_text_tags(excluded) == set()
    assert extract_raw_text_tags("#important-message") == {"important"}
    assert extract_raw_text_tags("Found a real #problem in parser") == {"problem"}
    assert extract_raw_text_tags("Hit #problem with parser, solved separately") == {"problem"}
    assert extract_raw_text_tags("Hit #problem\nsolved old entry") == set()
    assert extract_raw_text_tags("Keep #carry-brief for compaction") == {"carry-brief"}

    # 4. hookshared.command_text semantics: #mute silences everything; ### keeps only ### tags.
    assert extract_raw_text_tags("#vision #rule #carry #mute") == set()
    assert extract_raw_text_tags("###pin #vision #decision") == {"pin"}
    assert extract_raw_text_tags("###now task text #vision #carry") == set()
    assert extract_raw_text_tags("###carry-brief #vision") == {"carry-brief"}


def test_extract_raw_text_tags_delegates_to_unified_chatmarkup_core_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import chatmarkup_core

    seen: dict[str, Any] = {}

    def fake_detect(
        user_text: str,
        *,
        quote_spans: Any = (),
        include_carry: bool = False,
        raw_carry: bool = False,
    ) -> list[str]:
        seen.update(
            user_text=user_text,
            quote_spans=quote_spans,
            include_carry=include_carry,
            raw_carry=raw_carry,
        )
        return ["vision", "carry-brief"]

    monkeypatch.setattr(chatmarkup_core, "detect_operator_tags", fake_detect)
    got = extract_raw_text_tags("Note #vision #carry-brief", quote_spans=[(0, 4)])
    assert got == {"vision", "carry-brief"}
    assert seen == {
        "user_text": "Note #vision #carry-brief",
        "quote_spans": ((0, 4),),
        "include_carry": True,
        "raw_carry": True,
    }


def test_marks_csv_reconciliation_before_carry_canonicalization() -> None:
    target_u = marklib.message_target(CHAT_OLD, 3, "")
    target_a = marklib.message_target(CHAT_OLD, 3, "reply")

    # 1. Fenced #carry is preserved consistently with marks.csv source="tag", while #carry inside quote_spans is suppressed!
    tag_rows = [
        {"kind": "carry", "target": target_u, "source": "tag", "removed_at": ""},
    ]
    tags_fenced, has_carry_fenced = resolve_message_tags(
        CHAT_OLD, 3, "u", user_text="```text\n#carry\n```", marks_rows=tag_rows,
    )
    assert tags_fenced == {"carry"}
    assert has_carry_fenced is True

    quoted_carry = "Earlier chat said: #carry"
    tags_quoted, has_carry_quoted = resolve_message_tags(
        CHAT_OLD, 3, "u", user_text=quoted_carry,
        quote_spans=[{"span": [0, len(quoted_carry)]}], marks_rows=tag_rows,
    )
    assert tags_quoted == set()
    assert has_carry_quoted is False

    # 2. Operator unmark on ("carry", target_u) beats text #carry, while un-removed #carry-brief still counts!
    unmark_rows = [
        {"kind": "carry", "target": target_u, "source": "tag", "removed_at": "2026-12-18T10:00:00"},
    ]
    tags_only_carry, has_carry_only = resolve_message_tags(
        CHAT_OLD, 3, "u", user_text="Keep #carry", marks_rows=unmark_rows,
    )
    assert tags_only_carry == set()
    assert has_carry_only is False

    tags_both, has_carry_both = resolve_message_tags(
        CHAT_OLD, 3, "u", user_text="Keep #carry and #carry-brief", marks_rows=unmark_rows,
    )
    assert tags_both == {"carry"}
    assert has_carry_both is True

    # 3. Both #carry and #carry-brief active collapse into ONE canonical "carry" (tag_count == 1).
    tags_canon, has_carry_canon = resolve_message_tags(
        CHAT_OLD, 3, "u", user_text="#carry #carry-brief", marks_rows=[],
    )
    assert tags_canon == {"carry"}
    assert len(tags_canon) == 1
    assert has_carry_canon is True

    # 4. Manual UI mark (source="operator", removed_at="") ALWAYS counts on /reply and even with #mute!
    op_rows = [
        {"kind": "message", "target": target_u, "source": "operator", "removed_at": ""},
        {"kind": "carry", "target": target_a, "source": "operator", "removed_at": ""},
        {"kind": "pin", "target": target_a, "source": "operator", "removed_at": ""},
    ]
    tags_muted_u, _ = resolve_message_tags(
        CHAT_OLD, 3, "u", user_text="#vision #mute", marks_rows=op_rows,
    )
    assert tags_muted_u == {"important"}

    tags_reply, has_carry_reply = resolve_message_tags(
        CHAT_OLD, 3, "a", user_text="ignored on reply", marks_rows=op_rows,
    )
    assert tags_reply == {"carry", "pin"}
    assert has_carry_reply is True


def test_matrix_b_all_25_cells_retro_boost_and_three_carry_modes() -> None:
    expected = (
        (0, 1, 2, 3, 4),
        (3, 3, 3, 4, 4),
        (4, 4, 4, 4, 5),
        (5, 5, 5, 5, 6),
        (6, 6, 6, 6, 6),
    )
    assert MATRIX_B == expected
    for t_cnt in range(5):
        for w_eff in range(5):
            assert matrix_b(t_cnt, w_eff) == expected[t_cnt][w_eff]
    # 5+ tags clamp to row 4+.
    assert matrix_b(7, 0) == 6

    # Key §8.1 cases:
    # w=0 + imp=4 + 0 tags -> 0 (reviewed_empty without tags stays 0)
    assert retro_boost_weight(0, 4) == 0
    assert message_base_weight(0, 4, 0) == 0
    # w=0 (reviewed_empty) + 1 tag -> W=3 (admitted!)
    assert message_base_weight(0, 0, 1) == 3
    # w=1 + 4 tags -> W=6
    assert message_base_weight(1, 0, 4) == 6
    # w=4 + imp=4 + 0 tags -> 4 (retro-boost capped at 4)
    assert retro_boost_weight(4, 4) == 4
    assert message_base_weight(4, 4, 0) == 4
    # w=2 + imp=3 -> retro-boost to 3
    assert retro_boost_weight(2, 3) == 3
    # unmarked fallback has w_msg = 1
    st_unmarked = parse_message_markup_state(None)
    assert st_unmarked.w_msg == 1 and st_unmarked.is_unmarked_fallback is True
    st_zero = parse_message_markup_state({"reviewed_empty": True, "entries": []})
    assert st_zero.w_msg == 0 and st_zero.is_reviewed_empty is True

    # #carry modes: chat floor = 5 (rises to 6 with extra tags), task/core = ordinary +1 tag.
    assert message_base_weight(0, 0, 1, has_carry=True, target_kind="chat") == 5
    assert message_base_weight(1, 0, 1, has_carry=True, target_kind="chat") == 5
    assert message_base_weight(4, 0, 3, has_carry=True, target_kind="chat") == 6
    assert message_base_weight(1, 0, 1, has_carry=True, target_kind="task") == 3
    assert message_base_weight(1, 0, 1, has_carry=True, target_kind="core") == 3


# ---------------------------------------------------------------------------
# §8.2: 1-pass directed sliding window, per-direction arrows, natural order
# ---------------------------------------------------------------------------


def test_sliding_window_single_pass_per_chat_separate_arrows_and_cutoff() -> None:
    # Separate < and > on the same message: #u(<4; 1) and #u(>2; 3) -> back emits 3, forward emits 0!
    mixed_state = parse_message_markup_state({
        "entries": [
            {"weight": 4, "link": "<", "ranges": [[0, 10]]},
            {"weight": 2, "link": ">", "ranges": [[12, 20]]},
        ],
    })
    assert mixed_state.w_msg == 4
    assert mixed_state.arrow_back_raw == 4
    assert mixed_state.arrow_fwd_raw == 2

    nodes = [
        # Turn 1 in CHAT_OLD (a has w=1; receives 4-1=3 from Turn 2/u's <4, must NOT cascade to Turn 1/u!).
        MessageNode(CHAT_OLD, 1, "u", topic_id="tp_01", fragment_ids=("fr_01",), markup=MessageMarkupState(1)),
        MessageNode(CHAT_OLD, 1, "a", topic_id="tp_01", fragment_ids=("fr_01",), markup=MessageMarkupState(1)),
        # Turn 2/u has <4 and >2: emits 3 back to 1/a, emits NOTHING forward to 2/a (2 < 3).
        MessageNode(CHAT_OLD, 2, "u", topic_id="tp_01", fragment_ids=("fr_02",), markup=mixed_state),
        MessageNode(CHAT_OLD, 2, "a", topic_id="tp_01", fragment_ids=("fr_02",), markup=MessageMarkupState(1)),
        # Turn 3/u has no arrows, W_base=4, soft +-1 inside same topic & fragment boosts 3/a (4-2=2),
        # does NOT cross into Turn 2/a (different fragment) and does NOT boost reviewed_empty 4/u.
        MessageNode(CHAT_OLD, 3, "u", topic_id="tp_01", fragment_ids=("fr_03",), markup=MessageMarkupState(4)),
        MessageNode(CHAT_OLD, 3, "a", topic_id="tp_01", fragment_ids=("fr_03",), markup=MessageMarkupState(1)),
        MessageNode(
            CHAT_OLD, 4, "u", topic_id="tp_01", fragment_ids=("fr_03",),
            markup=MessageMarkupState(0, is_reviewed_empty=True),
        ),
        # Turn 5/u is cancelled (all_fragments_invalidated=True) with <4: MUST NOT emit to 4/a.
        MessageNode(CHAT_OLD, 4, "a", topic_id="tp_01", fragment_ids=("fr_03",), markup=MessageMarkupState(1)),
        MessageNode(
            CHAT_OLD, 5, "u", topic_id="tp_01", fragment_ids=("fr_04",),
            markup=MessageMarkupState(4, arrow_back_raw=4), all_fragments_invalidated=True,
        ),
        # Turn 1/u in CHAT_NEW with <4: MUST NOT leak into CHAT_OLD.
        MessageNode(CHAT_NEW, 1, "u", topic_id="tp_01", fragment_ids=("fr_01",), markup=MessageMarkupState(4, arrow_back_raw=4)),
    ]
    weights = apply_sliding_window(nodes, target_kind="chat")

    assert weights[(CHAT_OLD, 1, "a", "")] == 3  # boosted by 2/u's <4
    assert weights[(CHAT_OLD, 1, "u", "")] == 1  # strictly 1-pass: no cascade from 1/a!
    assert weights[(CHAT_OLD, 2, "a", "")] == 1  # 2/u's >2 did NOT fire (2 < 3) and no soft +-1 on arrowed msg
    assert weights[(CHAT_OLD, 3, "a", "")] == 2  # soft +-1 from 3/u (4 - 2 = 2) within same topic & fragment
    assert weights[(CHAT_OLD, 4, "u", "")] == 0  # reviewed_empty without tags never receives
    assert weights[(CHAT_OLD, 4, "a", "")] == 1  # cancelled 5/u never emits

    # #carry floor 5 on arrow weight in chat mode: raw >2 + #carry -> w_arrow_fwd=5 -> boosts next to 4.
    carry_nodes = [
        MessageNode(
            CHAT_OLD, 1, "u", topic_id="tp_01", fragment_ids=("fr_01",),
            markup=MessageMarkupState(2, arrow_fwd_raw=2), tags=frozenset({"carry"}), has_carry=True,
        ),
        MessageNode(CHAT_OLD, 1, "a", topic_id="tp_01", fragment_ids=("fr_01",), markup=MessageMarkupState(1)),
    ]
    w_chat = apply_sliding_window(carry_nodes, target_kind="chat")
    w_task = apply_sliding_window(carry_nodes, target_kind="task")
    assert w_chat[(CHAT_OLD, 1, "a", "")] == 4
    assert w_task[(CHAT_OLD, 1, "a", "")] == 2  # matrix_b(1, 2) = 3 -> 3 - 1 = 2

    # effective_up_to_turn cuts off post-cutoff turn 11 before window propagation.
    cutoff_nodes = [
        MessageNode(CHAT_OLD, 10, "a", topic_id="tp_01", fragment_ids=("fr_01",), markup=MessageMarkupState(1)),
        MessageNode(CHAT_OLD, 11, "u", topic_id="tp_01", fragment_ids=("fr_02",), markup=MessageMarkupState(4, arrow_back_raw=4)),
    ]
    w_cut = apply_sliding_window(cutoff_nodes, target_kind="chat", effective_up_to_turn={CHAT_OLD: 10})
    assert (CHAT_OLD, 11, "u", "") not in w_cut
    assert w_cut[(CHAT_OLD, 10, "a", "")] == 1

    # Deduplication by (chat, turn, side, msg_id) + natural sorting fr_99 < fr_100 + causal tie-break.
    ordered = chronological_order([
        {"id": "fr_100", "chat_id": CHAT_OLD, "accepted_at_ns": 1000},
        {"id": "fr_99", "chat_id": CHAT_OLD, "accepted_at_ns": 1000},
        {"id": "fr_02", "chat_id": CHAT_OLD, "created_at": "2026-12-18T10:00:00", "invalidates": ["fr_03"]},
        {"id": "fr_03", "chat_id": CHAT_OLD, "created_at": "2026-12-18T10:00:00"},
    ])
    ids = [f["id"] for f in ordered]
    assert ids.index("fr_99") < ids.index("fr_100")
    assert ids.index("fr_03") < ids.index("fr_02")  # causal invalidates tie-break!


# ---------------------------------------------------------------------------
# §8.3: Irreversible decay P(W, d), shelves F, closed Core, P_work
# ---------------------------------------------------------------------------


def test_irreversible_decay_boundaries_closed_core_and_work_priority() -> None:
    # W=0: separate branch, no division by H, never admitted even with huge boost_focus.
    assert decay_score(0, 0) == 0.0
    assert decay_score(0, 50) == 0.0
    assert is_admitted(0, 0.0, boost_focus=10.0) is False

    # W=1: P(1, 6) = 0.500 (alive), P(1, 7) < 0.5 (collapsed).
    assert decay_score(1, 6) == pytest.approx(0.5)
    assert is_admitted(1, decay_score(1, 6)) is True
    assert decay_score(1, 7) < 0.5
    assert is_admitted(1, decay_score(1, 7)) is False

    # W=2: P(2, 36) = 0.500 (alive), P(2, 37) < 0.5 (collapsed).
    assert decay_score(2, 36) == pytest.approx(0.5)
    assert is_admitted(2, decay_score(2, 36)) is True
    assert decay_score(2, 37) < 0.5
    assert is_admitted(2, decay_score(2, 37)) is False

    # W=3 in Core when all tasks inside this Core are done/done-archived (even if open task in another Core!).
    core_c_tasks = {TK_A}
    statuses = {TK_A: "done", TK_OTHER: "doing"}
    assert is_closed_in_core([TK_A, TK_OTHER], [], CR_C, core_c_tasks, statuses) is True
    # Direct taskless binding to CR_C keeps F(3) = 1.
    assert is_closed_in_core([], [CR_C], CR_C, core_c_tasks, statuses) is False
    assert is_closed_in_core([TK_OTHER], [CR_C], CR_C, core_c_tasks, statuses) is False

    assert decay_score(3, 100, closed_in_core=True) == pytest.approx(0.5)
    assert is_admitted(3, decay_score(3, 100, closed_in_core=True)) is True
    assert decay_score(3, 101, closed_in_core=True) < 0.5
    assert is_admitted(3, decay_score(3, 101, closed_in_core=True)) is False
    # Reading the closed task itself keeps F(3) = 1.
    assert decay_score(3, 101, closed_in_core=False) > 1.0

    # P_work = P(min(4, W_frag), d), NOT min(4, P(W_frag, d)).
    assert work_decay_score(6, 30) == pytest.approx(decay_score(4, 30))
    assert work_decay_score(6, 30) == pytest.approx(3.5)
    assert min(4.0, decay_score(6, 30)) == pytest.approx(4.0)  # proves the distinction!

    # Irreversible age d: invalidating a newer draft still counts it, so W=1 at d=7 stays dead.
    frags = [
        {"id": f"fr_{i:02d}", "chat_id": CHAT_OLD, "accepted_at_ns": i * 1000}
        for i in range(1, 9)
    ]
    # Even if fr_08 is invalidated later, all 8 fragments stay in age calculation.
    ages = compute_ages(frags)
    assert ages[f"{CHAT_OLD}/fr_01"] == 7
    assert is_admitted(1, decay_score(1, ages[f"{CHAT_OLD}/fr_01"])) is False

    # fragment_weight honors explicit weight_override (including 0).
    assert fragment_weight({"importance": 4, "weight_override": 0}, [5, 6]) == 0
    assert fragment_weight({"importance": 2, "weight_override": None}, [4, 3]) == 4


# ---------------------------------------------------------------------------
# §8.4: Cross-chat invalidates, scope guard, auto-inheritance, snapshots, PATCH
# ---------------------------------------------------------------------------


def _make_store_with_tasks_and_cores(tmp_path: Path) -> ViewStore:
    csvio.append_row(
        tmp_path / "tasks.csv",
        ("id", "project", "title", "status"),
        {"id": TK_A, "project": PROJ_A, "title": "Task A", "status": "doing"},
    )
    csvio.append_row(
        tmp_path / "tasks.csv",
        ("id", "project", "title", "status"),
        {"id": TK_B, "project": PROJ_A, "title": "Task B", "status": "doing"},
    )
    csvio.append_row(
        tmp_path / "tasks.csv",
        ("id", "project", "title", "status"),
        {"id": TK_X, "project": PROJ_A, "title": "Task X", "status": "doing"},
    )
    for cid, status in ((CR_C, "view"), (CR_D, "view"), (CR_Z, "view"), (CR_HIDDEN, "off")):
        csvio.append_row(
            tmp_path / corelib.CORES_FILE,
            ("id", "project", "name", "type", "status"),
            {"id": cid, "project": PROJ_A, "name": cid, "type": "module", "status": status},
        )
    for idx, (cid, tid) in enumerate(((CR_C, TK_A), (CR_C, TK_X)), start=1):
        csvio.append_row(
            tmp_path / corelib.LINKS_FILE,
            ("id", "core_id", "kind", "target"),
            {"id": f"cl_synth0{idx}", "core_id": cid, "kind": "task", "target": tid},
        )
    return ViewStore(tmp_path)


def test_atomic_invalidation_validation_and_scope_guard_before_auto_inheritance(tmp_path: Path) -> None:
    store = _make_store_with_tasks_and_cores(tmp_path)
    task_ids, task_statuses = load_project_tasks(store, PROJ_A)
    vis_cores, task_to_cores, core_to_tasks = load_visible_cores(store, PROJ_A)
    assert {TK_A, TK_B, TK_X} <= task_ids
    assert CR_C in vis_cores and CR_HIDDEN not in vis_cores

    # Monotonic next_accepted_at_ns.
    t1 = next_accepted_at_ns(0)
    t2 = next_accepted_at_ns(t1)
    assert t2 > t1

    existing = {
        f"{CHAT_OLD}/fr_01": {
            "id": "fr_01", "chat_id": CHAT_OLD, "turns": [1, 2], "importance": 3,
            "tasks": [], "cores": [CR_C, CR_D], "accepted_at_ns": t1, "log": "Old core decision.",
        },
        f"{CHAT_OLD}/fr_02": {
            "id": "fr_02", "chat_id": CHAT_OLD, "turns": [3, 4], "importance": 3,
            "tasks": [TK_X], "cores": [CR_C], "accepted_at_ns": t2, "log": "Old core+task decision.",
        },
    }

    # 1. "why" is refused.
    with pytest.raises(InvalidationRefused, match="why"):
        validate_and_prepare_invalidations(
            from_chat=CHAT_OLD,
            mark_items=[{"id": "fr_03", "turns": [5], "importance": 3, "tasks": [], "cores": [], "invalidates": [{"id": "fr_01", "why": "no"}]}],
            existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
            task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
        )

    # 2. Self-ref, forward-ref, and cycles in mark[] are refused atomically with active hints.
    with pytest.raises(InvalidationRefused, match="fr_01"):
        validate_and_prepare_invalidations(
            from_chat=CHAT_OLD,
            mark_items=[
                {"id": "fr_03", "turns": [5], "importance": 3, "tasks": [], "cores": [], "invalidates": ["fr_04"]},
                {"id": "fr_04", "turns": [6], "importance": 3, "tasks": [], "cores": [], "invalidates": ["fr_03"]},
            ],
            existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
            task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
            active_hints=[f"{CHAT_OLD}/fr_01"],
        )

    # 3. Non-existent task ID in project is refused (not format-only).
    with pytest.raises(InvalidationRefused, match="unknown task"):
        validate_and_prepare_invalidations(
            from_chat=CHAT_NEW,
            mark_items=[{"id": "fr_01", "turns": [1], "importance": 3, "tasks": ["tk_ghost99"], "cores": [], "invalidates": [f"{CHAT_OLD}/fr_01"]}],
            existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
            task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
        )

    # 4. Scope guard runs STRICTLY BEFORE auto-inheritance: unrelated CHAT_NEW with typo fails 422 with hints.
    with pytest.raises(InvalidationRefused) as exc_info:
        validate_and_prepare_invalidations(
            from_chat=CHAT_NEW,
            mark_items=[{"id": "fr_01", "turns": [1], "importance": 3, "tasks": [TK_B], "cores": [], "invalidates": [f"{CHAT_OLD}/fr_01"]}],
            existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
            task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
            active_hints=[f"{CHAT_OLD}/fr_01", f"{CHAT_OLD}/fr_02"],
        )
    assert exc_info.value.status_code == 422
    assert f"{CHAT_OLD}/fr_01" in str(exc_info.value)

    # 5. Independent intersection with CR_C (via TK_A ∈ CR_C) auto-inherits ONLY CR_C, never CR_D!
    prep_core = validate_and_prepare_invalidations(
        from_chat=CHAT_NEW,
        mark_items=[{"id": "fr_01", "turns": [1], "importance": 3, "tasks": [TK_A], "cores": [], "invalidates": [f"{CHAT_OLD}/fr_01"]}],
        existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
        task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
    )
    assert prep_core[0].inherited_cores == [CR_C]
    assert prep_core[0].cores == [CR_C]
    edge_c = prep_core[0].invalidation_edges[0]
    assert edge_c["direct_cores_at_accept"] == [CR_C]
    assert CR_D not in prep_core[0].cores
    assert f"core:{CR_C}" in edge_c["target_snapshot_by_scope"]

    # 6. via_inheritance ALONE passes scope guard (max(turns)=2 <= 4) but does NOT auto-inherit CR_C!
    prep_inh = validate_and_prepare_invalidations(
        from_chat=CHAT_CHILD,
        mark_items=[{"id": "fr_01", "turns": [1], "importance": 3, "tasks": [], "cores": [], "invalidates": [f"{CHAT_OLD}/fr_01"]}],
        existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
        task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
        effective_cutoffs={CHAT_OLD: 4},
    )
    assert prep_inh[0].inherited_cores == []
    assert prep_inh[0].invalidation_edges[0]["via_inheritance"] is True
    assert prep_inh[0].invalidation_edges[0]["direct_cores_at_accept"] == []
    assert f"chat:{CHAT_CHILD}" in prep_inh[0].invalidation_edges[0]["target_snapshot_by_scope"]

    # 7. old has direct CR_C + task TK_X in CR_C; new only on TK_X does NOT auto-inherit CR_C!
    prep_both = validate_and_prepare_invalidations(
        from_chat=CHAT_NEW,
        mark_items=[{"id": "fr_02", "turns": [2], "importance": 3, "tasks": [TK_X], "cores": [], "invalidates": [f"{CHAT_OLD}/fr_02"]}],
        existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
        task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
    )
    assert prep_both[0].inherited_cores == []
    edge_x = prep_both[0].invalidation_edges[0]
    assert edge_x["tasks_at_accept"] == [TK_X]
    assert edge_x["direct_cores_at_accept"] == []
    # Inside CR_C: TK_X is covered, direct CR_C is NOT covered -> fr_02 stays ACTIVE with passive footnote!
    st_core = evaluate_invalidation_status(
        target_frag=existing[f"{CHAT_OLD}/fr_02"],
        target_chat=CHAT_OLD,
        scope_key=f"core:{CR_C}",
        all_edges=[edge_x],
        visible_core_ids=vis_cores,
        core_to_tasks=core_to_tasks,
    )
    assert st_core.suppressed is False
    assert len(st_core.passive_footnotes) == 1
    assert len(st_core.inline_replacements) == 1


def test_contour_isolation_via_inheritance_chains_and_link_fragments_freeze(tmp_path: Path) -> None:
    store = _make_store_with_tasks_and_cores(tmp_path)
    task_ids, task_statuses = load_project_tasks(store, PROJ_A)
    vis_cores, task_to_cores, core_to_tasks = load_visible_cores(store, PROJ_A)

    t1 = next_accepted_at_ns(0)
    t2 = next_accepted_at_ns(t1)
    fr_free = {
        "id": "fr_01", "chat_id": CHAT_OLD, "turns": [1], "importance": 3,
        "tasks": [], "cores": [], "accepted_at_ns": t1, "log": "Free brainstorm.",
    }
    fr_ab = {
        "id": "fr_02", "chat_id": CHAT_OLD, "turns": [2], "importance": 3,
        "tasks": [TK_A, TK_B], "cores": [], "accepted_at_ns": t2, "log": "Shared A+B decision.",
    }
    existing = {f"{CHAT_OLD}/fr_01": fr_free, f"{CHAT_OLD}/fr_02": fr_ab}

    # Case 1: Child cancels taskless fr_01 via_inheritance -> suppressed in child & grandchild,
    # 100% ACTIVE in living parent & sibling with passive footnote EXCLUDED from inline_replacements!
    prep_free = validate_and_prepare_invalidations(
        from_chat=CHAT_CHILD,
        mark_items=[{"id": "fr_01", "turns": [1], "importance": 3, "tasks": [], "cores": [], "invalidates": [f"{CHAT_OLD}/fr_01"]}],
        existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
        task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
        effective_cutoffs={CHAT_OLD: 5},
    )
    edge_free = prep_free[0].invalidation_edges[0]

    st_child = evaluate_invalidation_status(
        target_frag=fr_free, target_chat=CHAT_OLD, scope_key=f"chat:{CHAT_CHILD}",
        all_edges=[edge_free], line_chats={CHAT_CHILD, CHAT_OLD},
    )
    st_grand = evaluate_invalidation_status(
        target_frag=fr_free, target_chat=CHAT_OLD, scope_key=f"chat:{CHAT_GRAND}",
        all_edges=[edge_free], line_chats={CHAT_GRAND, CHAT_CHILD, CHAT_OLD},
    )
    st_parent = evaluate_invalidation_status(
        target_frag=fr_free, target_chat=CHAT_OLD, scope_key=f"chat:{CHAT_OLD}",
        all_edges=[edge_free], line_chats={CHAT_OLD},
    )
    st_sib = evaluate_invalidation_status(
        target_frag=fr_free, target_chat=CHAT_OLD, scope_key=f"chat:{CHAT_SIB}",
        all_edges=[edge_free], line_chats={CHAT_SIB, CHAT_OLD},
    )
    assert st_child.suppressed is True
    assert st_grand.suppressed is True
    assert st_parent.suppressed is False and st_parent.inline_replacements == []
    assert len(st_parent.passive_footnotes) == 1 and st_parent.passive_footnotes[0]["inline_eligible"] is False
    assert st_sib.suppressed is False and st_sib.inline_replacements == []

    # Case 2: Child cancels fr_ab (TK_A+TK_B) via_inheritance with EMPTY task coverage ->
    # suppressed in child, ACTIVE in TK_A & TK_B, ACTIVE in parent with passive-only footnote (no inline log!).
    prep_zero = validate_and_prepare_invalidations(
        from_chat=CHAT_CHILD,
        mark_items=[{"id": "fr_02", "turns": [2], "importance": 3, "tasks": [], "cores": [], "invalidates": [f"{CHAT_OLD}/fr_02"]}],
        existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
        task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
        effective_cutoffs={CHAT_OLD: 5},
    )
    edge_zero = prep_zero[0].invalidation_edges[0]
    assert evaluate_invalidation_status(
        target_frag=fr_ab, target_chat=CHAT_OLD, scope_key=f"task:{TK_A}", all_edges=[edge_zero],
    ).suppressed is False
    assert evaluate_invalidation_status(
        target_frag=fr_ab, target_chat=CHAT_OLD, scope_key=f"task:{TK_B}", all_edges=[edge_zero],
    ).suppressed is False
    st_parent_zero = evaluate_invalidation_status(
        target_frag=fr_ab, target_chat=CHAT_OLD, scope_key=f"chat:{CHAT_OLD}",
        all_edges=[edge_zero], line_chats={CHAT_OLD},
    )
    assert st_parent_zero.suppressed is False and st_parent_zero.inline_replacements == []
    assert len(st_parent_zero.passive_footnotes) == 1 and st_parent_zero.passive_footnotes[0]["inline_eligible"] is False

    # Case 3: Independent chat cancels fr_ab ONLY on TK_A (even if TK_B is later attached via link_fragments,
    # tasks_at_accept stays frozen at [TK_A]): suppressed in TK_A, active in TK_B & CHAT_OLD with inline log!
    prep_a = validate_and_prepare_invalidations(
        from_chat=CHAT_NEW,
        mark_items=[{"id": "fr_01", "turns": [1], "importance": 3, "tasks": [TK_A], "cores": [], "invalidates": [f"{CHAT_OLD}/fr_02"]}],
        existing_fragments=existing, existing_task_ids=task_ids, visible_core_ids=vis_cores,
        task_to_visible_cores=task_to_cores, core_to_tasks=core_to_tasks, task_statuses=task_statuses,
    )
    edge_a = prep_a[0].invalidation_edges[0]
    assert edge_a["tasks_at_accept"] == [TK_A]
    # Simulate link_fragments adding TK_B to fr_new later (edge_a.tasks_at_accept is NOT mutated!).
    fr_new_a = {
        "id": "fr_01", "chat_id": CHAT_NEW, "turns": [1], "importance": 3,
        "tasks": [TK_A, TK_B], "cores": [], "log": "Replacement for TK_A.",
        "invalidation_edges": [edge_a],
    }
    frags_map = {f"{CHAT_OLD}/fr_02": fr_ab, f"{CHAT_NEW}/fr_01": fr_new_a}
    assert evaluate_invalidation_status(
        target_frag=fr_ab, target_chat=CHAT_OLD, scope_key=f"task:{TK_A}",
        all_edges=[edge_a], fragments_by_key=frags_map,
    ).suppressed is True
    st_tk_b = evaluate_invalidation_status(
        target_frag=fr_ab, target_chat=CHAT_OLD, scope_key=f"task:{TK_B}",
        all_edges=[edge_a], fragments_by_key=frags_map,
    )
    assert st_tk_b.suppressed is False
    assert st_tk_b.inline_replacements[0]["log"] == "Replacement for TK_A."

    # Case 4: Chain A <- B <- C does NOT resurrect A and resolves active head C!
    t3 = next_accepted_at_ns(edge_a["accepted_at_ns"])
    edge_c_over_b = {
        "from_chat": CHAT_NEW, "from_frag": "fr_02", "target": f"{CHAT_NEW}/fr_01",
        "tasks_at_accept": [TK_A], "direct_cores_at_accept": [], "same_chat": True,
        "via_inheritance": False, "accepted_at_ns": t3, "target_snapshot_by_scope": {},
    }
    frags_map[f"{CHAT_NEW}/fr_02"] = {"id": "fr_02", "chat_id": CHAT_NEW, "log": "Final active C."}
    st_chain = evaluate_invalidation_status(
        target_frag=fr_ab, target_chat=CHAT_OLD, scope_key=f"task:{TK_A}",
        all_edges=[edge_a, edge_c_over_b], fragments_by_key=frags_map,
    )
    assert st_chain.suppressed is True
    assert st_chain.inline_replacements[0]["chain"] == [f"{CHAT_NEW}/fr_01", f"{CHAT_NEW}/fr_02"]
    assert st_chain.inline_replacements[0]["active_head"] == f"{CHAT_NEW}/fr_02"
    assert st_chain.inline_replacements[0]["log"] == "Final active C."

    # Case 5: Post-cutoff parent cancellation (turn 11 > cutoff 10) does NOT exist in child's chat slice!
    edge_post_cutoff = {
        "from_chat": CHAT_OLD, "from_frag": "fr_11", "target": f"{CHAT_OLD}/fr_01",
        "tasks_at_accept": [], "direct_cores_at_accept": [], "same_chat": True,
        "via_inheritance": False, "accepted_at_ns": next_accepted_at_ns(t3), "target_snapshot_by_scope": {},
    }
    frags_cut = {
        f"{CHAT_OLD}/fr_01": fr_free,
        f"{CHAT_OLD}/fr_11": {"id": "fr_11", "chat_id": CHAT_OLD, "turns": [11], "log": "Late parent turn 11."},
    }
    st_child_cut = evaluate_invalidation_status(
        target_frag=fr_free, target_chat=CHAT_OLD, scope_key=f"chat:{CHAT_CHILD}",
        all_edges=[edge_post_cutoff], line_chats={CHAT_CHILD, CHAT_OLD},
        allowed_cutoffs={CHAT_OLD: 10}, fragments_by_key=frags_cut,
    )
    assert st_child_cut.suppressed is False and st_child_cut.inline_replacements == [] and st_child_cut.passive_footnotes == []


def test_select_anchor_snapshot_all_3_branches_p_inv_and_operator_patch() -> None:
    edge = {
        "from_chat": CHAT_CHILD,
        "from_frag": "fr_02",
        "target": f"{CHAT_OLD}/fr_01",
        "tasks_at_accept": [TK_B, TK_A],
        "direct_cores_at_accept": [],
        "same_chat": False,
        "via_inheritance": True,
        "accepted_at_ns": 5000,
        "target_snapshot_by_scope": {
            f"chat:{CHAT_OLD}": {"w_frag": 3, "f_at_inv": 1, "d_before_inv": 4},
            f"chat:{CHAT_CHILD}": {"w_frag": 5, "f_at_inv": 4, "d_before_inv": 1},
            f"task:{TK_A}": {"w_frag": 4, "f_at_inv": 3, "d_before_inv": 2},
            f"task:{TK_B}": {"w_frag": 4, "f_at_inv": 3, "d_before_inv": 2},
        },
    }
    # Branch 1: exact scope_key hit (survives PATCH / task closure / restart without telemetry).
    assert select_anchor_snapshot(edge, f"task:{TK_A}") == {"w_frag": 4, "f_at_inv": 3, "d_before_inv": 2}
    # Branch 2: descendant chat:<D> with via_inheritance -> chat:<from>.
    assert select_anchor_snapshot(edge, f"chat:{CHAT_GRAND}") == {"w_frag": 5, "f_at_inv": 4, "d_before_inv": 1}
    # Branch 2 (cross-chat non-inheritance): descendant chat:<D> -> chat:<old>.
    edge_cross = {**edge, "via_inheritance": False, "same_chat": False}
    assert select_anchor_snapshot(edge_cross, f"chat:{CHAT_GRAND}") == {"w_frag": 3, "f_at_inv": 1, "d_before_inv": 4}
    # Branch 3: newly linked Core CR_Z picks highest P_at_inv among tasks_at_accept in CR_Z (tie-break task_id asc).
    edge_tie = {
        **edge,
        "target_snapshot_by_scope": {
            **edge["target_snapshot_by_scope"],
            f"task:{TK_B}": {"w_frag": 2, "f_at_inv": 0, "d_before_inv": 5},
        },
    }
    assert select_anchor_snapshot(edge_tie, f"core:{CR_Z}", core_task_ids={TK_A, TK_B}) == {
        "w_frag": 4, "f_at_inv": 3, "d_before_inv": 2,
    }

    # compute_p_inv & is_invalidated_admitted (§5.2).
    assert compute_p_inv({"w_frag": 0, "f_at_inv": 0, "d_before_inv": 0}, 0) is None
    assert is_invalidated_admitted({"w_frag": 0, "f_at_inv": 0, "d_before_inv": 0}, 0, fb_frag=5.0) == (False, 0.0)
    assert compute_p_inv({"w_frag": 2, "f_at_inv": 0, "d_before_inv": 0}, 0) == 0.0
    assert is_invalidated_admitted({"w_frag": 2, "f_at_inv": 0, "d_before_inv": 0}, 0, fb_frag=0.2) == (False, 0.0)
    assert is_invalidated_admitted({"w_frag": 2, "f_at_inv": 0, "d_before_inv": 0}, 0, fb_frag=0.5) == (True, 0.0)

    # W=4, F=3, d_before=0 -> P_at_inv = 4.0; at d_inv = 15 -> 4.0 / (1 + 15/15) = 2.0.
    p_inv = compute_p_inv({"w_frag": 4, "f_at_inv": 3, "d_before_inv": 0}, 15)
    assert p_inv == pytest.approx(2.0)
    assert is_invalidated_admitted({"w_frag": 4, "f_at_inv": 3, "d_before_inv": 0}, 15) == (True, pytest.approx(2.0))

    # Operator PATCH validation (§3.2): weight_override 0..6 | None + persistent revoked_invalidations.
    frag_from: dict[str, Any] = {
        "id": "fr_02", "chat_id": CHAT_CHILD, "importance": 3, "invalidation_edges": [edge],
    }
    upd = validate_operator_patch(
        {"weight_override": 6, "revoked_invalidations": [f"{CHAT_OLD}/fr_01"]},
        frag_from,
        default_chat=CHAT_CHILD,
        stamp="2026-12-18T12:00:00",
    )
    assert upd["weight_override"] == 6
    assert upd["revoked_invalidations"] == [
        {"target": f"{CHAT_OLD}/fr_01", "revoked_at": "2026-12-18T12:00:00", "revoked_by": "operator"},
    ]
    # Applying revocation restores fr_old to active!
    frag_from.update(upd)
    revs = collect_revocations([frag_from])
    assert evaluate_invalidation_status(
        target_frag={"id": "fr_01", "chat_id": CHAT_OLD, "tasks": [TK_A], "cores": []},
        target_chat=CHAT_OLD,
        scope_key=f"task:{TK_A}",
        all_edges=[edge],
        revocations_by_from=revs,
    ).suppressed is False

    # Legacy UI PATCH importance maps to weight_override without overwriting raw agent importance.
    legacy_upd = validate_operator_patch({"importance": 5}, frag_from, default_chat=CHAT_CHILD)
    assert legacy_upd == {"weight_override": 5}
    assert frag_from["importance"] == 3
    assert validate_operator_patch({"weight_override": None}, frag_from, default_chat=CHAT_CHILD) == {
        "weight_override": None,
    }
    with pytest.raises(InvalidationRefused):
        validate_operator_patch({"weight_override": 7}, frag_from, default_chat=CHAT_CHILD)
    with pytest.raises(InvalidationRefused):
        validate_operator_patch({"revoked_invalidations": [f"{CHAT_OLD}/fr_99"]}, frag_from, default_chat=CHAT_CHILD)


# ---------------------------------------------------------------------------
# §2.1: watcher.py already ignores root .lineage.lock (no watcher.py changes in Wave 2a)
# ---------------------------------------------------------------------------


def test_watcher_ignores_lineage_lock(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    lock_path = root / ".lineage.lock"
    assert DebouncedHandler._relevant(str(lock_path), root) is False

    rebuilds: list[int] = []
    handler = DebouncedHandler(lambda: rebuilds.append(1), root=root)
    handler._schedule = lambda: handler._fire()  # type: ignore[method-assign]
    handler.dispatch(FileCreatedEvent(str(lock_path)))
    assert rebuilds == []


def test_memory_index_edges_and_contour_isolated_active_chain(tmp_path: Path) -> None:
    """Edges normalized by `MemoryIndex` carry `from_frag` so post-cutoff filtering,
    inline replacement logs, and revocations work end-to-end; `_resolve_active_chain`
    never follows out-of-contour edges across unrelated tasks or private child forks."""
    from backend import chatmarkup_core, chatstore, memory_index
    from tests.conftest import make_chat

    root = tmp_path / "data"
    chat_p = "synth-idx-parent"
    chat_k = "synth-idx-child"
    chat_f = "synth-idx-fork"
    tk_one = "tk_synth_one"
    tk_two = "tk_synth_two"

    make_chat(root, PROJ_A, chat_p, [("2026-12-10T10:00:00", "u1", "a1"), ("2026-12-10T10:05:00", "u2", "a2")])
    make_chat(root, PROJ_A, chat_k, [("2026-12-10T11:00:00", "u1", "a1")])

    folder_p = chatstore.folder(root, PROJ_A, chat_p)
    chatmarkup_core.atomic_write_json(
        folder_p / "memory" / "topics.json",
        {"seq": 1, "tx_id": "t1", "items": [{"id": "tp_01", "tasks": [tk_one], "cores": []}]},
    )
    chatmarkup_core.atomic_write_json(
        folder_p / "memory" / "fragments.json",
        {
            "seq": 2,
            "tx_id": "t1",
            "items": [
                {
                    "id": "fr_01",
                    "topic": "tp_01",
                    "turns": [1],
                    "importance": 4,
                    "log": "Original parent draft.",
                    "tasks": [tk_one],
                    "cores": [],
                    "accepted_at_ns": 1_700_000_001_000_000_000,
                },
                {
                    "id": "fr_02",
                    "topic": "tp_01",
                    "turns": [2],
                    "importance": 4,
                    "log": "Post-cutoff parent replacement.",
                    "tasks": [tk_one],
                    "cores": [],
                    "accepted_at_ns": 1_700_000_002_000_000_000,
                    "invalidation_edges": [
                        {
                            "from_chat": chat_p,
                            "from_frag": "fr_02",
                            "target": f"{chat_p}/fr_01",
                            "tasks_at_accept": [tk_one],
                            "direct_cores_at_accept": [],
                            "same_chat": True,
                            "via_inheritance": False,
                            "accepted_at_ns": 1_700_000_002_000_000_000,
                            "target_snapshot_by_scope": {},
                        }
                    ],
                },
            ],
        },
    )

    idx = memory_index.get_memory_index(root)
    idx_edges = [ed for group in idx.invalidated_by.values() for ed in group]
    assert len(idx_edges) == 1
    assert idx_edges[0]["from_frag"] == "fr_02"
    frags_map: dict[str, dict[str, Any]] = {
        ifr.qualified_id: {
            "id": ifr.fragment_id,
            "chat_id": ifr.chat_id,
            "turns": list(ifr.turns),
            "tasks": list(ifr.tasks),
            "cores": list(ifr.cores),
            "log": ifr.log,
        }
        for ifr_list in idx.by_chat.values()
        for ifr in ifr_list
    }

    # 1. Post-cutoff ancestor edge (turn 2 > cutoff 1) MUST be filtered when edges come from MemoryIndex.
    st_child_slice = evaluate_invalidation_status(
        target_frag=frags_map[f"{chat_p}/fr_01"],
        target_chat=chat_p,
        scope_key=f"chat:{chat_k}",
        all_edges=idx_edges,
        line_chats={chat_k, chat_p},
        allowed_cutoffs={chat_p: 1},
        fragments_by_key=frags_map,
    )
    assert st_child_slice.suppressed is False

    # 2. Within parent chat itself, replacement log resolves cleanly from MemoryIndex edges, and revocation works.
    st_parent = evaluate_invalidation_status(
        target_frag=frags_map[f"{chat_p}/fr_01"],
        target_chat=chat_p,
        scope_key=f"chat:{chat_p}",
        all_edges=idx_edges,
        fragments_by_key=frags_map,
    )
    assert st_parent.suppressed is True
    assert st_parent.inline_replacements[0]["active_head"] == f"{chat_p}/fr_02"
    assert st_parent.inline_replacements[0]["log"] == "Post-cutoff parent replacement."

    revs = collect_revocations(
        [{"id": "fr_02", "chat_id": chat_p, "revoked_invalidations": [f"{chat_p}/fr_01"]}]
    )
    assert evaluate_invalidation_status(
        target_frag=frags_map[f"{chat_p}/fr_01"],
        target_chat=chat_p,
        scope_key=f"chat:{chat_p}",
        all_edges=idx_edges,
        revocations_by_from=revs,
        fragments_by_key=frags_map,
    ).suppressed is False

    # 3. Contour isolation on A <- B <- C chains:
    # A (tk_one) <- B (tk_one, tk_two) <- C (only tk_two) must keep B as active_head in task:tk_one and chat:chat_p!
    fr_a = {"id": "fr_01", "chat_id": chat_p, "tasks": [tk_one], "cores": [], "log": "Draft A."}
    fr_b = {"id": "fr_01", "chat_id": chat_k, "tasks": [tk_one, tk_two], "cores": [], "log": "Active B for tk_one."}
    fr_c = {"id": "fr_01", "chat_id": chat_f, "tasks": [tk_two], "cores": [], "log": "Unrelated C for tk_two."}
    e_b_to_a = {
        "from_chat": chat_k,
        "from_frag": "fr_01",
        "target": f"{chat_p}/fr_01",
        "tasks_at_accept": [tk_one],
        "direct_cores_at_accept": [],
        "same_chat": False,
        "via_inheritance": False,
        "accepted_at_ns": 100,
        "target_snapshot_by_scope": {},
    }
    e_c_to_b_tk2 = {
        "from_chat": chat_f,
        "from_frag": "fr_01",
        "target": f"{chat_k}/fr_01",
        "tasks_at_accept": [tk_two],
        "direct_cores_at_accept": [],
        "same_chat": False,
        "via_inheritance": False,
        "accepted_at_ns": 200,
        "target_snapshot_by_scope": {},
    }
    chain_frags = {
        f"{chat_p}/fr_01": fr_a,
        f"{chat_k}/fr_01": fr_b,
        f"{chat_f}/fr_01": fr_c,
    }
    st_tk1 = evaluate_invalidation_status(
        target_frag=fr_a,
        target_chat=chat_p,
        scope_key=f"task:{tk_one}",
        all_edges=[e_b_to_a, e_c_to_b_tk2],
        fragments_by_key=chain_frags,
    )
    assert st_tk1.suppressed is True
    assert st_tk1.inline_replacements[0]["active_head"] == f"{chat_k}/fr_01"
    assert st_tk1.inline_replacements[0]["log"] == "Active B for tk_one."

    # Private descendant via_inheritance edge C -> B must NOT leak into parent chat_p's chain!
    fr_b_local = {"id": "fr_02", "chat_id": chat_p, "tasks": [], "cores": [], "log": "Parent B."}
    fr_c_fork = {"id": "fr_01", "chat_id": chat_f, "tasks": [], "cores": [], "log": "Private child fork C."}
    e_local = {
        "from_chat": chat_p,
        "from_frag": "fr_02",
        "target": f"{chat_p}/fr_01",
        "tasks_at_accept": [],
        "direct_cores_at_accept": [],
        "same_chat": True,
        "via_inheritance": False,
        "accepted_at_ns": 100,
        "target_snapshot_by_scope": {},
    }
    e_fork_inh = {
        "from_chat": chat_f,
        "from_frag": "fr_01",
        "target": f"{chat_p}/fr_02",
        "tasks_at_accept": [],
        "direct_cores_at_accept": [],
        "same_chat": False,
        "via_inheritance": True,
        "accepted_at_ns": 200,
        "target_snapshot_by_scope": {},
    }
    fork_map = {
        f"{chat_p}/fr_01": {"id": "fr_01", "chat_id": chat_p, "tasks": [], "cores": [], "log": "Parent A."},
        f"{chat_p}/fr_02": fr_b_local,
        f"{chat_f}/fr_01": fr_c_fork,
    }
    st_living_parent = evaluate_invalidation_status(
        target_frag=fork_map[f"{chat_p}/fr_01"],
        target_chat=chat_p,
        scope_key=f"chat:{chat_p}",
        all_edges=[e_local, e_fork_inh],
        line_chats={chat_p},
        fragments_by_key=fork_map,
    )
    assert st_living_parent.inline_replacements[0]["active_head"] == f"{chat_p}/fr_02"
    assert st_living_parent.inline_replacements[0]["log"] == "Parent B."

    st_reading_fork = evaluate_invalidation_status(
        target_frag=fork_map[f"{chat_p}/fr_01"],
        target_chat=chat_p,
        scope_key=f"chat:{chat_f}",
        all_edges=[e_local, e_fork_inh],
        line_chats={chat_f, chat_p},
        fragments_by_key=fork_map,
    )
    assert st_reading_fork.inline_replacements[0]["active_head"] == f"{chat_f}/fr_01"
    assert st_reading_fork.inline_replacements[0]["log"] == "Private child fork C."
