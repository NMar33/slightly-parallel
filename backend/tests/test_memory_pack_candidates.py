"""Synthetic acceptance tests for Stage 2b `memory_pack_candidates.build_candidate_bundle` (§6.1–§6.3, §8.5–8.7).

Covers:
1. Input/target refusals (`budget < 1500`, invalid `explore`/`entry_mode`/`focus`, missing/hidden targets) & P10 purity.
2. Unified slice filter BEFORE all math (`max(f.turns) <= T` mixed-fragment exclusion leaving pre-fork turns
   unfragmented, complete invisibility of post-cutoff `< / >` arrows and post-cutoff `invalidates` in `chat` slice
   vs live visibility in `task` slice, and `{target_chat: 999_999_999, **ancestors}` vs `{}` `allowed_cutoffs`).
3. Step 1 caps, header passport without `#vision/#decision` dumps, `tail_items` ordering (`self` backwards ->
   `ancestor_order` backwards), single-turn `> tail_cap` truncation, `topic` filter (`tail_items == []` & 0 uncovered
   Step-2 replies), `task`/`core` unconfirmed tail banner, and empty `frags == []` handling.
4. Step 2 uncovered `#carry` overflow without fake `log`, `turns.jsonl` `start -> end -> chat.md at` chronology,
   strict `u < m < a` (`side_rank` 0, 1, 2) ordering, ~150-token unmarked fallback, and UI-tagged `#a` (`marks.csv`
   `source="operator"`) routed strictly to `hl_kind == "quotes"` without duplication in `"highlights"`.
5. `focus` (`last` excluding `tail_items` & `range` with linear `±shoulder`), unified `P + boost_focus >= 0.5`
   admission before `Δ_level`, suppressed fragments locked at `log` (`W_at_inv == 0` permanently excluded,
   `W_at_inv in {1, 2}` collapsed at weak focus `fb_frag = 0.2 < 0.5` and admitted at `fb_frag >= 0.5`),
   `inline_replacements` vs 0-coverage descendant-only passive footnote isolation, and closed-task `F(3) = 0` in `Core`.
6. `paired_arrows` absence priority 1..5 (`invalidated` footnote without text, `reviewed_empty`/`skipped_turns` skip,
   dead `P_focused < 0.5` `expand` footnote, live 1-hop `paired_context` on `A <- B <- C`), and non-recursive `±1`
   `soft_neighbors` for both `full` and `is_auto_full` (`hl_tokens >= full_tokens`) within same `chat_id` & `topic_id`.
7. Strict project isolation (`SYNTH_FOREIGN` never leaks) and memory-mode `off` hides own-project fragments.

All identifiers, names, and texts in this file are 100% synthetic.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from backend import (
    chatmarkup_core,
    chatmemory,
    chatstore,
    corelib,
    marklib,
    memberships,
    memory_index,
    memory_lineage,
    memory_pack_candidates as mpc,
    memory_pack_engine,
    msgledger,
)
from backend.db import ViewStore
from backend.server import create_app, operator_cookie
from tests.conftest import make_chat

PROJ_HOME = "SYNTH_HOME"
PROJ_JOINED = "SYNTH_JOINED"
PROJ_FOREIGN = "SYNTH_FOREIGN"

CHAT_SELF = "synth-chat-self"
CHAT_PARENT = "synth-chat-parent"
CHAT_PARENT_TWO = "synth-chat-parent-two"
CHAT_GRAND = "synth-chat-grand"
CHAT_PEER = "synth-chat-peer"
CHAT_CHILD = "synth-chat-child"
CHAT_JOINED = "synth-chat-joined"
CHAT_FOREIGN = "synth-chat-foreign"

TASK_SYNTH_A = "tk_synth_alpha"
TASK_SYNTH_B = "tk_synth_beta"
TASK_SYNTH_CLOSED = "tk_synth_closed"
TASK_SYNTH_FOREIGN = "tk_synth_foreign"

CORE_SYNTH_VIEW = "cr_synth_visible"
CORE_SYNTH_OFF = "cr_synth_hidden"
CORE_SYNTH_FOREIGN = "cr_synth_foreign"


def _disk_snapshot(root: Path) -> dict[str, str]:
    """Snapshot every directory and file (including `.lock` files) under `root`, excluding `logs/`."""
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if rel.startswith("logs/"):
            continue
        if p.is_dir():
            snap[f"dir:{rel}"] = "dir"
        elif p.is_file():
            snap[f"file:{rel}"] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def _make_turns(
    count: int,
    *,
    base_hour: int = 10,
    base_minute: int = 0,
    prefix: str = "Turn",
    body_repeat: int = 1,
) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for idx in range(1, count + 1):
        total_min = base_minute + idx
        hh = base_hour + (total_min // 60)
        mm = total_min % 60
        u_txt = (" ".join([f"{prefix} user prompt {idx} synthetic detail."] * body_repeat)).strip()
        a_txt = (" ".join([f"{prefix} agent answer {idx} synthetic explanation."] * body_repeat)).strip()
        out.append((f"2026-11-12T{hh:02d}:{mm:02d}:00", u_txt, a_txt))
    return out


def _write_csv_rows(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _seed_tasks_csv(data_root: Path, rows: list[dict[str, str]]) -> None:
    path = data_root / "tasks.csv"
    fieldnames = ["id", "project", "title", "text", "status", "created_at", "updated_at"]
    normalized: list[dict[str, str]] = []
    for r in rows:
        normalized.append({
            "id": r["id"],
            "project": r["project"],
            "title": r.get("title", r["id"]),
            "text": r.get("text", ""),
            "status": r.get("status", "doing"),
            "created_at": r.get("created_at", "2026-11-12T09:00:00"),
            "updated_at": r.get("updated_at", "2026-11-12T09:00:00"),
        })
    _write_csv_rows(path, fieldnames, normalized)


def _write_chat_memory_docs(
    chat_folder: Path,
    *,
    topics: list[dict[str, Any]],
    fragments: list[dict[str, Any]],
    skipped_turns: list[int] | None = None,
    markup_by_turn: dict[str, Any] | None = None,
) -> None:
    mem_dir = chat_folder / "memory"
    tx_id = "tx_synth_seed"
    chatmarkup_core.atomic_write_json(
        mem_dir / "topics.json",
        {"seq": len(topics), "tx_id": tx_id, "items": topics},
    )
    chatmarkup_core.atomic_write_json(
        mem_dir / "fragments.json",
        {
            "seq": len(fragments),
            "tx_id": tx_id,
            "skipped_turns": list(skipped_turns or []),
            "items": fragments,
        },
    )
    if markup_by_turn is not None:
        chatmarkup_core.atomic_write_json(
            mem_dir / "markup.json",
            {"by_turn": markup_by_turn},
        )
    memory_index.invalidate_chat(chat_folder.parents[2])


def test_validation_refusals_and_p10_read_purity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuses malformed inputs/targets with 422/404 and never writes a single byte or lockfile to disk (P10)."""
    data_root = tmp_path / "p10-root"
    data_root.mkdir()
    chatmarkup_core.atomic_write_json(data_root / "settings.json", {"memory": {"enabled": True}})
    monkeypatch.setenv("SP_EXAMPLES", "0")

    make_chat(data_root, PROJ_HOME, CHAT_SELF, _make_turns(3))
    _seed_tasks_csv(
        data_root,
        [{"id": TASK_SYNTH_A, "project": PROJ_HOME, "title": "Synthetic task alpha", "status": "doing"}],
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        op_client.cookies.set(*operator_cookie(app))
        store: ViewStore = app.state.store

        core_v = corelib.create(
            store,
            {"project": PROJ_HOME, "name": "Visible core", "type": "internals", "text": "Active", "actor": "operator"},
        )["core"]["id"]
        core_off = corelib.create(
            store,
            {"project": PROJ_HOME, "name": "Off core", "type": "internals", "text": "Hidden", "actor": "operator"},
        )["core"]["id"]
        corelib.off(store, core_off, {"actor": "operator"})

        # Warm index once, then take exact disk snapshot for P10 verification.
        memory_index.get_memory_index(data_root)
        snap_before = _disk_snapshot(data_root)

        # 422 refusals: budget < 1500, bool budget, explore out of range, bad entry_mode, bad focus.
        bad_calls: list[dict[str, Any]] = [
            {"target": {"kind": "chat", "chat": CHAT_SELF}, "budget": 1499},
            {"target": {"kind": "chat", "chat": CHAT_SELF}, "budget": True},
            {"target": {"kind": "chat", "chat": CHAT_SELF}, "budget": 2000, "explore": -0.1},
            {"target": {"kind": "chat", "chat": CHAT_SELF}, "budget": 2000, "explore": 1.1},
            {"target": {"kind": "chat", "chat": CHAT_SELF}, "budget": 2000, "entry_mode": "bogus"},
            {"target": {"kind": "unknown", "chat": CHAT_SELF}, "budget": 2000},
            {
                "target": {"kind": "chat", "chat": CHAT_SELF},
                "budget": 2000,
                "focus": {"mode": "last", "count": 0},
            },
            {
                "target": {"kind": "chat", "chat": CHAT_SELF},
                "budget": 2000,
                "focus": {"mode": "range", "turns": [1, 2]},  # missing explicit focus.chat
            },
            {
                "target": {"kind": "chat", "chat": CHAT_SELF},
                "budget": 2000,
                "focus": {"mode": "range", "chat": CHAT_SELF},  # missing selector
            },
            {
                "target": {"kind": "chat", "chat": CHAT_SELF, "topic": "synth-uninherited/tp_01"},
                "budget": 2000,
            },
        ]
        for kwargs in bad_calls:
            with pytest.raises(mpc.MemoryContextRefused) as exc_info:
                mpc.build_candidate_bundle(
                    store,
                    caller_chat=CHAT_SELF,
                    project=PROJ_HOME,
                    **kwargs,
                )
            assert exc_info.value.status_code == 422

        # 404 refusals: nonexistent chat, nonexistent task, hidden/off core, nonexistent topic.
        not_found_targets = [
            {"kind": "chat", "chat": "synth-missing-chat"},
            {"kind": "task", "task": "tk_synth_missing"},
            {"kind": "core", "core": core_off},
            {"kind": "chat", "chat": CHAT_SELF, "topic": "tp_99"},
        ]
        for tgt in not_found_targets:
            with pytest.raises(mpc.MemoryContextRefused) as exc_404:
                mpc.build_candidate_bundle(
                    store,
                    caller_chat=CHAT_SELF,
                    project=PROJ_HOME,
                    target=tgt,
                    budget=2000,
                )
            assert exc_404.value.status_code == 404

        # Valid reads across chat, task (subtask normalized!), and visible core are 100% P10-pure.
        b_chat = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=2000,
        )
        assert b_chat["target"]["id"] == CHAT_SELF

        b_task = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "task", "task": f"{TASK_SYNTH_A}.3"},
            budget=2000,
        )
        assert b_task["target"]["id"] == TASK_SYNTH_A
        assert b_task["allowed_cutoffs"] == {}

        b_core = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "core", "core": core_v},
            budget=2000,
        )
        assert b_core["target"]["id"] == core_v
        assert b_core["allowed_cutoffs"] == {}

        assert _disk_snapshot(data_root) == snap_before


def test_unified_slice_filter_mixed_fragments_post_cutoff_invisibility_and_allowed_cutoffs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`max(f.turns) <= T` excludes mixed fragments completely (leaving turns `<= T` unfragmented),
    hides post-cutoff arrows & invalidations in `chat` slice, and keeps them live in `task` slice."""
    data_root = tmp_path / "slice-root"
    data_root.mkdir()
    chatmarkup_core.atomic_write_json(data_root / "settings.json", {"memory": {"enabled": True}})
    monkeypatch.setenv("SP_EXAMPLES", "0")

    make_chat(data_root, PROJ_HOME, CHAT_PARENT, _make_turns(11, prefix="Parent"))
    make_chat(data_root, PROJ_HOME, CHAT_SELF, _make_turns(2, base_minute=30, prefix="Child"))
    _seed_tasks_csv(
        data_root,
        [{"id": TASK_SYNTH_A, "project": PROJ_HOME, "title": "Slice task", "status": "doing"}],
    )

    parent_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_PARENT)
    # Seed parent with:
    # - fr_01 (turns [1, 2], max_turn=2 <= 5) on TASK_SYNTH_A
    # - fr_02 (turns [4, 6], mixed across T=5 -> excluded completely, turns 4 & 5 become unfragmented in child!)
    # - fr_03 (turn [11] > 5) invalidating fr_01 on TASK_SYNTH_A
    # - Post-cutoff arrows: turn 5/a has `>` to 6/u (weight 4), turn 6/u has `<` to 5/a (weight 4).
    _write_chat_memory_docs(
        parent_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:02:00", "tasks": [TASK_SYNTH_A], "cores": []}],
        fragments=[
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [1, 2],
                "importance": 3,
                "log": "Раннее архитектурное решение родителя.",
                "tasks": [TASK_SYNTH_A],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 1_000_000_001,
                "created_at": "2026-11-12T10:02:00",
            },
            {
                "id": "fr_02",
                "topic": "tp_01",
                "turns": [4, 6],
                "importance": 4,
                "log": "Смешанный фрагмент через границу форка.",
                "tasks": [TASK_SYNTH_A],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 1_000_000_002,
                "created_at": "2026-11-12T10:06:00",
            },
            {
                "id": "fr_03",
                "topic": "tp_01",
                "turns": [11],
                "importance": 4,
                "log": "Поздняя отмена после форка на одиннадцатом ходе.",
                "tasks": [TASK_SYNTH_A],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 1_000_000_003,
                "created_at": "2026-11-12T10:11:00",
                "invalidates": ["fr_01"],
                "invalidation_edges": [
                    {
                        "from_chat": CHAT_PARENT,
                        "from_frag": "fr_03",
                        "target": f"{CHAT_PARENT}/fr_01",
                        "tasks_at_accept": [TASK_SYNTH_A],
                        "direct_cores_at_accept": [],
                        "same_chat": True,
                        "via_inheritance": False,
                        "accepted_at_ns": 1_000_000_003,
                        "target_snapshot_by_scope": {
                            f"chat:{CHAT_PARENT}": {"w_frag": 3, "f_at_inv": 1, "d_before_inv": 1},
                            f"task:{TASK_SYNTH_A}": {"w_frag": 3, "f_at_inv": 1, "d_before_inv": 1},
                        },
                    }
                ],
            },
        ],
        markup_by_turn={
            "5": {"a": {"entries": [{"weight": 1, "link": ">", "ranges": [[0, 20]]}]}},
            "6": {"u": {"entries": [{"weight": 4, "link": "<", "ranges": [[0, 20]]}]}},
        },
    )

    memory_lineage.apply_inherit(
        data_root,
        self_agent_id=CHAT_SELF,
        self_project=PROJ_HOME,
        specs=[(CHAT_PARENT, 5)],
        source="command",
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app):
        store: ViewStore = app.state.store

        # Force tiny tail_cap relative to body or inspect tail_items + Step-2 messages on CHAT_SELF slice (T=5).
        chat_bundle = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=4000,
        )

        # 1) Exact allowed_cutoffs whitelist: target_chat unbounded + ancestor cutoff 5.
        assert chat_bundle["allowed_cutoffs"] == {
            CHAT_SELF: mpc.UNBOUNDED_SELF_TURN_LIMIT,
            CHAT_PARENT: 5,
        }

        # 2) Only fr_01 enters fragments; mixed fr_02 (turns [4, 6]) and post-cutoff fr_03 (turn [11]) do NOT exist!
        assert [f["qual_id"] for f in chat_bundle["fragments"]] == [f"{CHAT_PARENT}/fr_01"]
        fr01_chat = chat_bundle["fragments"][0]
        assert fr01_chat["suppressed"] is False
        assert fr01_chat["status_banner"] == ""
        assert fr01_chat["inline_replacements"] == []

        # 3) Mixed fragment's pre-fork turns 4 and 5 (plus turn 3) remain unfragmented in slice!
        unfrag_seen = {(it["chat_id"], it["turn"]) for it in chat_bundle["tail_items"]} | {
            (m["chat_id"], m["turn"]) for m in chat_bundle["messages"] if m["parent_frag_qual_id"] is None
        }
        assert (CHAT_PARENT, 4) in unfrag_seen
        assert (CHAT_PARENT, 5) in unfrag_seen
        assert all(it["turn"] <= 5 for it in chat_bundle["tail_items"] if it["chat_id"] == CHAT_PARENT)
        assert all(m["turn"] <= 5 for m in chat_bundle["messages"] if m["chat_id"] == CHAT_PARENT)

        # 4) Post-cutoff 6/u `<` weight 4 does NOT boost 5/a, and 5/a `>` to 6/u emits ZERO paired_arrows!
        # Rebuild with small tail_cap (via long child turns) so parent turn 5 enters Step-2 messages for direct arrow check.
        make_chat(data_root, PROJ_HOME, CHAT_SELF, _make_turns(3, base_minute=30, prefix="ChildLong", body_repeat=25))
        memory_index.invalidate_chat(data_root, PROJ_HOME, CHAT_SELF)
        chat_bundle_2 = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=1600,
        )
        m_5a = next(m for m in chat_bundle_2["messages"] if m["addr_key"] == f"{CHAT_PARENT}/5/a")
        assert m_5a["w"] == 1, "post-cutoff 6/u `<4` must never leak weight back across cutoff T=5"
        assert m_5a["paired_arrows"] == [], "post-cutoff `>` arrow target 6/u must not exist (no text and no note)"

        # 5) Live task reading sees fr_03 and marks fr_01 as suppressed!
        task_bundle = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "task", "task": TASK_SYNTH_A},
            budget=4000,
        )
        assert task_bundle["allowed_cutoffs"] == {}
        t_frags = {f["qual_id"]: f for f in task_bundle["fragments"]}
        assert f"{CHAT_PARENT}/fr_03" in t_frags
        assert t_frags[f"{CHAT_PARENT}/fr_01"]["suppressed"] is True
        assert f"{CHAT_PARENT}/fr_03" in t_frags[f"{CHAT_PARENT}/fr_01"]["status_banner"]


def test_step1_caps_header_no_tag_dump_tail_ordering_truncation_topic_and_empty_frags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies Step-1 caps, no `#vision/#decision` dump in header, `C <- {P, P2} <- G` tail order,
    single-turn `> tail_cap` truncation, `topic` & `task`/`core` tail rules, and `frags == []`."""
    data_root = tmp_path / "step1-root"
    data_root.mkdir()
    chatmarkup_core.atomic_write_json(data_root / "settings.json", {"memory": {"enabled": True}})
    monkeypatch.setenv("SP_EXAMPLES", "0")

    make_chat(data_root, PROJ_HOME, CHAT_GRAND, _make_turns(2, base_minute=0, prefix="Grand"))
    make_chat(data_root, PROJ_HOME, CHAT_PARENT, _make_turns(2, base_minute=10, prefix="ParentOne"))
    make_chat(data_root, PROJ_HOME, CHAT_PARENT_TWO, _make_turns(2, base_minute=10, prefix="ParentTwo"))
    make_chat(
        data_root,
        PROJ_HOME,
        CHAT_SELF,
        [
            ("2026-11-12T10:25:00", "Секретный #vision текст, который нельзя дампить в шапку!", "Принято."),
            ("2026-11-12T10:26:00", "Второй #decision ход ребёнка.", "Ответ второго хода."),
        ],
    )
    grand_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_GRAND)
    _write_chat_memory_docs(
        grand_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:01:00", "tasks": [], "cores": []}],
        fragments=[
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [1],
                "importance": 3,
                "log": "Единственный фрагмент дедушки.",
                "tasks": [],
                "cores": [],
                "accepted_at_ns": 1_000_000_010,
                "created_at": "2026-11-12T10:01:00",
            }
        ],
    )

    # Chain: ParentOne -> Grand:2, then Self -> ParentOne:2 and Self -> ParentTwo:2 (equal slice timestamp 10:12 -> P2 before P1!).
    memory_lineage.apply_inherit(
        data_root,
        self_agent_id=CHAT_PARENT,
        self_project=PROJ_HOME,
        specs=[(CHAT_GRAND, 2)],
        source="command",
    )
    memory_lineage.apply_inherit(
        data_root,
        self_agent_id=CHAT_SELF,
        self_project=PROJ_HOME,
        specs=[(CHAT_PARENT, 2), (CHAT_PARENT_TWO, 2)],
        source="command",
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app):
        store: ViewStore = app.state.store

        b = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=6000,
            exp_badge="[exp: focus_boost=mid]",
        )

        # Caps check:
        assert b["header_cap"] == 500
        assert b["overhead_reserve"] == 300
        assert b["tail_cap"] == 1500
        assert b["bare_log_cap"] == 2100
        assert b["header_tokens"] <= b["header_cap"]
        assert "[exp: focus_boost=mid]" in b["header_text"]
        assert "chat_memory" in b["header_text"]
        assert "Секретный" not in b["header_text"] and "#vision" not in b["header_text"]
        assert "#decision" not in b["header_text"]

        # Tail ordering: Self (2, 1) -> ParentTwo (2, 1) -> ParentOne (2, 1) -> Grand (2; turn 1 is fragmented!).
        assert [(it["chat_id"], it["turn"]) for it in b["tail_items"]] == [
            (CHAT_SELF, 2),
            (CHAT_SELF, 1),
            (CHAT_PARENT_TWO, 2),
            (CHAT_PARENT_TWO, 1),
            (CHAT_PARENT, 2),
            (CHAT_PARENT, 1),
            (CHAT_GRAND, 2),
        ]
        # Self expand_call omits `chat=`, ancestor expand_call includes explicit `chat="<anc>"`!
        assert 'chat="' not in b["tail_items"][0]["expand_call"]
        assert f'chat="{CHAT_PARENT_TWO}"' in b["tail_items"][2]["expand_call"]

        # `topic` filter (`synth-chat-grand/tp_01`): 0 tail_items AND 0 uncovered Step-2 messages!
        b_topic = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF, "topic": f"{CHAT_GRAND}/tp_01"},
            budget=4000,
        )
        assert b_topic["tail_items"] == []
        assert b_topic["tail_tokens"] == 0
        assert [f["qual_id"] for f in b_topic["fragments"]] == [f"{CHAT_GRAND}/fr_01"]
        assert all(m["parent_frag_qual_id"] == f"{CHAT_GRAND}/fr_01" for m in b_topic["messages"])

        # Huge single unfragmented turn > tail_cap is truncated to <= tail_cap with notice, and frags == [] works!
        make_chat(
            data_root,
            PROJ_HOME,
            CHAT_PEER,
            [
                ("2026-11-12T11:01:00", "Первый ранний ход без фрагментов.", "Ответ первого раннего хода."),
                (
                    "2026-11-12T11:02:00",
                    "Огромный вопрос оператора. " * 120,
                    "Огромный ответ агента. " * 120,
                ),
            ],
        )
        memory_index.invalidate_chat(data_root, PROJ_HOME, CHAT_PEER)
        b_empty_frags = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_PEER},
            budget=1600,
        )
        assert b_empty_frags["fragments"] == []
        assert len(b_empty_frags["tail_items"]) == 1
        only_tail = b_empty_frags["tail_items"][0]
        assert only_tail["turn"] == 2
        assert only_tail["truncated"] is True
        assert only_tail["tokens"] <= b_empty_frags["tail_cap"]
        assert "[ход усечён," in only_tail["text"]
        assert f'chat="{CHAT_PEER}"' in only_tail["text"]
        assert 'expand=["2/u", "2/a"]' in only_tail["text"]

        # Turn 1 spilled into Step-2 `messages` with `u` strictly before `a` and untagged `#a` in `highlights`!
        assert [m["expand_addr"] for m in b_empty_frags["messages"]] == ["1/u", "1/a"]
        assert b_empty_frags["messages"][0]["parent_frag_qual_id"] is None
        assert b_empty_frags["messages"][0]["hl_kind"] == "quotes"
        assert b_empty_frags["messages"][1]["hl_kind"] == "highlights"

        # `task` target: attached chat gets unconfirmed tail in Step 1, and ZERO uncovered messages in Step 2!
        _seed_tasks_csv(
            data_root,
            [{"id": TASK_SYNTH_A, "project": PROJ_HOME, "title": "Tail task", "status": "doing"}],
        )
        peer_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_PEER)
        peer_meta = chatmarkup_core.read_json_dict(peer_folder / "meta.json")
        peer_meta["task_id"] = TASK_SYNTH_A
        chatmarkup_core.atomic_write_json(peer_folder / "meta.json", peer_meta)
        chatmarkup_core.atomic_write_json(data_root / "settings.json", {"memory": {"enabled": True}})
        memory_index.invalidate_chat(data_root, PROJ_HOME, CHAT_PEER)

        b_task_tail = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "task", "task": TASK_SYNTH_A},
            budget=1600,
        )
        assert len(b_task_tail["tail_items"]) == 1
        assert b_task_tail["tail_items"][0]["unconfirmed_target_tail"] is True
        assert f"[нефрагментированный хвост {CHAT_PEER}, принадлежность не подтверждена chat_mark]" in b_task_tail["tail_items"][0]["text"]
        assert b_task_tail["messages"] == [], "task target must never admit unconfirmed unfragmented turns into Step 2"


def test_step2_uncovered_carry_overflow_levels_ui_tagged_agent_and_turns_jsonl_timestamps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uncovered `#carry` on turn 1 enters Step 2 without fake `log`, `turns.jsonl` `start` governs `d`,
    `u < m < a` order holds, unmarked messages get ~150-token fallback, and UI-tagged `#a` goes strictly to `quotes`."""
    data_root = tmp_path / "step2-levels-root"
    data_root.mkdir()
    chatmarkup_core.atomic_write_json(data_root / "settings.json", {"memory": {"enabled": True}})
    monkeypatch.setenv("SP_EXAMPLES", "0")

    long_carry_u = "#carry Важнейший контекст переноса на первом ходе. " * 35
    long_agent_a1 = "Подробный ответ агента на первом ходе без микроразметки. " * 35
    make_chat(
        data_root,
        PROJ_HOME,
        CHAT_SELF,
        [
            ("2026-11-12T09:00:00", long_carry_u, long_agent_a1),
            ("2026-11-12T10:00:00", "Вопрос второго фрагментированного хода.", "Ответ агента с ручной UI-меткой. " * 20),
            ("2026-11-12T11:00:00", "Горячий нефрагментированный хвост. " * 40, "Ответ горячего хвоста. " * 40),
        ],
    )
    make_chat(data_root, PROJ_HOME, CHAT_PEER, _make_turns(1))

    self_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_SELF)
    # Write turns.jsonl so turn 1's `start` timestamp is 2026-11-12T09:05:00 (strictly older than fr_01 at 10:05:00).
    (self_folder / "turns.jsonl").write_text(
        json.dumps({"turn": 1, "start": "2026-11-12T09:05:00", "end": "2026-11-12T09:06:00"}) + "\n"
        + json.dumps({"turn": 2, "start": "2026-11-12T10:00:00", "end": "2026-11-12T10:02:00"}) + "\n",
        encoding="utf-8",
    )

    # Mint a verified incoming inter-agent message on turn 2 (`side == "m"`) and an operator UI mark on `2/reply` (`#a`)!
    sent = msgledger.add(
        data_root,
        project=PROJ_HOME,
        from_agent=CHAT_PEER,
        to_agent=CHAT_SELF,
        text="Входящее межчатовое письмо от коллеги на втором ходе.",
    )
    mid_in = str(sent["id"])
    chatmarkup_core.atomic_write_json(
        self_folder / "memory" / "turn_incoming.json",
        {"by_turn": {"2": [mid_in]}},
    )

    frag_ts_ns = chatmemory.memory_scoring._iso_to_ns("2026-11-12T10:05:00")
    _write_chat_memory_docs(
        self_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:05:00", "tasks": [], "cores": []}],
        fragments=[
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [2],
                "importance": 2,
                "log": "Второй ход оформлен фрагментом.",
                "tasks": [],
                "cores": [],
                "accepted_at_ns": frag_ts_ns,
                "created_at": "2026-11-12T10:05:00",
            }
        ],
        markup_by_turn={
            "2": {
                "u": {"entries": [{"weight": 2, "ranges": [[0, 38]]}]},
                "m": [{"msg_id": mid_in, "entries": [{"weight": 3, "ranges": [[0, 30]]}]}],
                "a": {"entries": [{"weight": 1, "ranges": [[0, 32]]}]},
            }
        },
    )

    # Operator UI pin on `CHAT_SELF#2/reply` (agent reply `#a`!).
    _write_csv_rows(
        data_root / marklib.MARKS_CSV,
        ["id", "project", "kind", "target", "source", "created_at", "removed_at"],
        [
            {
                "id": "mk_synth_ui_1",
                "project": PROJ_HOME,
                "kind": "pin",
                "target": marklib.message_target(CHAT_SELF, 2, "reply"),
                "source": "operator",
                "created_at": "2026-11-12T10:06:00",
                "removed_at": "",
            }
        ],
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app):
        store: ViewStore = app.state.store

        bundle = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=1600,
        )

        # Turn 3 filled tail_cap (400 tok), so Turn 1 (`#carry`) spilled cleanly into Step-2 `messages` without fake fragment!
        assert [it["turn"] for it in bundle["tail_items"]] == [3]
        assert len(bundle["fragments"]) == 1

        msgs = {m["expand_addr"]: m for m in bundle["messages"]}
        assert [m["expand_addr"] for m in bundle["messages"]] == [
            "1/u",
            "1/a",
            "2/u",
            f"2/m:{mid_in}",
            "2/a",
        ], "flat_msgs must preserve chronological order with strict u < m < a (0 < 1 < 2)"

        # Uncovered `#carry` on 1/u: no parent fragment, floor 5 in chat mode, d == 1 (fr_01 accepted after 09:05:00), ~150-tok fallback!
        m_1u = msgs["1/u"]
        assert m_1u["parent_frag_qual_id"] is None
        assert m_1u["w"] >= 5
        assert m_1u["d"] == 1
        assert m_1u["hl_kind"] == "quotes"
        assert m_1u["hl_tokens"] <= mpc.FALLBACK_SLICE_MAX_TOKENS
        assert m_1u["full_tokens"] > m_1u["hl_tokens"]
        assert m_1u["is_auto_full"] is False
        assert m_1u["admitted_full"] is True

        # UI-tagged `#a` (`2/a` with `pin` in `marks.csv`) goes STRICTLY to `hl_kind == "quotes"` (no duplicate in highlights)!
        m_2a = msgs["2/a"]
        assert m_2a["tags"] == ["pin"]
        assert m_2a["tag_count"] == 1
        assert m_2a["hl_kind"] == "quotes"
        assert sum(1 for m in bundle["messages"] if m["expand_addr"] == "2/a") == 1

        # Verified `#m` also uses `hl_kind == "quotes"`.
        assert msgs[f"2/m:{mid_in}"]["hl_kind"] == "quotes"


def test_focus_last_and_range_unified_admission_suppressed_p_inv_and_closed_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tests `W == 0` pre-focus drop, `P + boost_focus >= 0.5` before `Δ_level`, suppressed `W=2` weak vs strong
    focus (`fb_frag = 0.2 < 0.5` vs `>= 0.5`) locked at `log`, 0-coverage descendant isolation, and `Core` `F(3)=0`."""
    data_root = tmp_path / "focus-inv-root"
    data_root.mkdir()
    chatmarkup_core.atomic_write_json(data_root / "settings.json", {"memory": {"enabled": True}})
    monkeypatch.setenv("SP_EXAMPLES", "0")

    # Build 10 turns in CHAT_SELF:
    # - Turn 1: fr_01 (suppressed W_at_inv = 2 -> P_inv = 0.0, with work that MUST stay suppressed!)
    # - Turn 2: fr_02 (active W = 1, age d = 7 -> P(1, 7) = 6/13 < 0.5, plus a reviewed_empty W=0 agent reply!)
    # - Turns 3..9: fr_03..fr_09 (7 newer fragments so fr_02 has d == 7; fr_03 invalidates fr_01!)
    # - Turn 10: unfragmented hot tail (goes to Step-1 tail_items, excluded from focus:last k!)
    make_chat(data_root, PROJ_HOME, CHAT_SELF, _make_turns(10, prefix="Focus"))
    make_chat(data_root, PROJ_HOME, CHAT_CHILD, _make_turns(2, base_minute=30, prefix="Descendant"))
    self_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_SELF)
    child_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_CHILD)

    frags_list: list[dict[str, Any]] = [
        {
            "id": "fr_01",
            "topic": "tp_01",
            "turns": [1],
            "importance": 2,
            "log": "Отменённый черновик веса два.",
            "tasks": [],
            "cores": [],
            "work": {"desc": "Старая работа отменённого фрагмента", "where": ["backend/old.py"], "findings": ["Тупик"]},
            "accepted_at_ns": 2_000_000_001,
            "created_at": "2026-11-12T10:01:00",
        },
        {
            "id": "fr_02",
            "topic": "tp_01",
            "turns": [2],
            "importance": 1,
            "log": "Остывший рабочий фрагмент веса один на возрасте семь.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 2_000_000_002,
            "created_at": "2026-11-12T10:02:00",
        },
    ]
    markup_map: dict[str, Any] = {
        "1": {
            "u": {"entries": [{"weight": 2, "ranges": [[0, 20]]}]},
            "a": {"reviewed_empty": True, "entries": []},  # W == 0 noise!
        },
        "2": {
            "u": {"entries": [{"weight": 1, "ranges": [[0, 20]]}]},
            "a": {"reviewed_empty": True, "entries": []},  # W == 0 noise!
        },
    }
    for idx in range(3, 10):
        fid = f"fr_{idx:02d}"
        fr_entry: dict[str, Any] = {
            "id": fid,
            "topic": "tp_01",
            "turns": [idx],
            "importance": 2,
            "log": f"Более новый фрагмент номер {idx} с подробным сухим логом замены.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 2_000_000_000 + idx,
            "created_at": f"2026-11-12T10:{idx:02d}:00",
        }
        if idx == 3:
            fr_entry["invalidates"] = ["fr_01"]
            fr_entry["invalidation_edges"] = [
                {
                    "from_chat": CHAT_SELF,
                    "from_frag": "fr_03",
                    "target": f"{CHAT_SELF}/fr_01",
                    "tasks_at_accept": [],
                    "direct_cores_at_accept": [],
                    "same_chat": True,
                    "via_inheritance": False,
                    "accepted_at_ns": 2_000_000_003,
                    "target_snapshot_by_scope": {
                        f"chat:{CHAT_SELF}": {"w_frag": 2, "f_at_inv": 0, "d_before_inv": 1},
                    },
                }
            ]
        frags_list.append(fr_entry)
        # Single non-zero message `u` per turn (and `a` reviewed_empty) so there are exactly 9 non-zero flat_msgs (turns 1..9)!
        markup_map[str(idx)] = {
            "u": {"entries": [{"weight": 2, "ranges": [[0, 20]]}]},
            "a": {"reviewed_empty": True, "entries": []},
        }

    _write_chat_memory_docs(
        self_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:01:00", "tasks": [], "cores": []}],
        fragments=frags_list,
        markup_by_turn=markup_map,
    )

    # Descendant CHAT_CHILD inherits CHAT_SELF:9 and cancels fr_09 via taskless `via_inheritance` (0-coverage in parent!).
    memory_lineage.apply_inherit(
        data_root,
        self_agent_id=CHAT_CHILD,
        self_project=PROJ_HOME,
        specs=[(CHAT_SELF, 9)],
        source="command",
    )
    _write_chat_memory_docs(
        child_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:31:00", "tasks": [], "cores": []}],
        fragments=[
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [1],
                "importance": 4,
                "log": "Локальный эксперимент наследника без общих задач.",
                "tasks": [],
                "cores": [],
                "accepted_at_ns": 2_000_000_050,
                "created_at": "2026-11-12T10:31:00",
                "invalidates": [f"{CHAT_SELF}/fr_09"],
                "invalidation_edges": [
                    {
                        "from_chat": CHAT_CHILD,
                        "from_frag": "fr_01",
                        "target": f"{CHAT_SELF}/fr_09",
                        "tasks_at_accept": [],
                        "direct_cores_at_accept": [],
                        "same_chat": False,
                        "via_inheritance": True,
                        "accepted_at_ns": 2_000_000_050,
                        "target_snapshot_by_scope": {
                            f"chat:{CHAT_SELF}": {"w_frag": 2, "f_at_inv": 0, "d_before_inv": 0},
                            f"chat:{CHAT_CHILD}": {"w_frag": 2, "f_at_inv": 0, "d_before_inv": 0},
                        },
                    }
                ],
            }
        ],
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        op_client.cookies.set(*operator_cookie(app))
        store: ViewStore = app.state.store

        # A) Without focus: W=1, d=7 (`fr_02`) and suppressed W=2 (`fr_01`) are BOTH collapsed (`admitted_log == False`),
        # and reviewed_empty `a` replies never appear in `messages`!
        b_no_focus = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=4000,
        )
        assert all(m["side"] == "u" for m in b_no_focus["messages"]), "W == 0 reviewed_empty replies must be dropped pre-focus"
        assert all(m["chat_id"] != CHAT_SELF or m["turn"] != 1 for m in b_no_focus["messages"]), "suppressed fr_01 must emit 0 message candidates"
        f_no = {f["frag_id"]: f for f in b_no_focus["fragments"]}
        assert f_no["fr_01"]["suppressed"] is True and f_no["fr_01"]["admitted_log"] is False
        assert f_no["fr_01"]["admitted_work"] is False and f_no["fr_01"]["p_work"] == 0.0
        assert f_no["fr_02"]["d"] == 7 and f_no["fr_02"]["admitted_log"] is False

        # One-way parent isolation on `fr_09`: active in parent, passive descendant banner, 0 inline_replacements!
        assert f_no["fr_09"]["suppressed"] is False
        assert f"[в наследнике {CHAT_CHILD} отменено → {CHAT_CHILD}/fr_01]" in f_no["fr_09"]["status_banner"]
        assert f_no["fr_09"]["inline_replacements"] == []

        # B) Weak focus tail (`last`, `count=9`, `boost=2.0`): `fr_01` is at `k=8` -> `fb_frag = 2*(1 - 8/9) = 0.222 < 0.5` -> STILL collapsed,
        # while `fr_02` (`k=7`, `fb_frag = 0.444`, `P(1,7) = 0.461` -> `0.905 >= 0.5`) REVIVES!
        b_weak_last = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=4000,
            focus={"mode": "last", "count": 9, "boost": 2.0},
        )
        f_weak = {f["frag_id"]: f for f in b_weak_last["fragments"]}
        assert f_weak["fr_01"]["fb_frag"] == pytest.approx(2.0 * (1.0 - 8.0 / 9.0))
        assert f_weak["fr_01"]["admitted_log"] is False, "P_inv(0) + 0.222 < 0.5 must stay collapsed"
        assert f_weak["fr_02"]["admitted_log"] is True, "P(1,7)=0.461 + 0.444 >= 0.5 must revive"

        # C) Strong `range` focus on `fr_01` (`shoulder=1`, `boost=1.0`):
        # - `fr_01` (`dist=0`, `fb_frag=1.0 >= 0.5`) admits at `log` ONLY (0 messages, `admitted_work=False`),
        #   with `inline_replacements` pointing to `fr_03` (`inline_tokens > short_tokens`)!
        # - `fr_02` (`dist=1`, `shoulder=1` -> `fb_frag = 0.5`, `P_focused = 0.961 >= 0.5`) also revives via linear shoulder!
        b_range = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=4000,
            focus={"mode": "range", "chat": CHAT_SELF, "turns": [1, 1], "boost": 1.0, "shoulder": 1},
        )
        f_rng = {f["frag_id"]: f for f in b_range["fragments"]}
        assert f_rng["fr_01"]["admitted_log"] is True
        assert f_rng["fr_01"]["admitted_work"] is False
        assert all(m["turn"] != 1 for m in b_range["messages"])
        assert len(f_rng["fr_01"]["inline_replacements"]) == 1
        rep0 = f_rng["fr_01"]["inline_replacements"][0]
        assert rep0["active_head"] == f"{CHAT_SELF}/fr_03"
        assert rep0["inline_tokens"] > rep0["short_tokens"] > 0
        assert f_rng["fr_02"]["fb_frag"] == pytest.approx(0.5)
        assert f_rng["fr_02"]["admitted_log"] is True

        # D) Closed task in `Core`: W=3 at d=101 collapses in `Core` (`F(3)=0`, `P(3,101) < 0.5`), stays alive in `Task` (`F(3)=1`)!
        closed_task_id = op_client.post(
            "/api/tasks",
            json={"project": PROJ_HOME, "actor": "operator", "title": "Closed task", "status": "done"},
        ).json()["metadata"]["id"]
        core_closed = corelib.create(
            store,
            {"project": PROJ_HOME, "name": "Closed task core", "type": "internals", "text": "Core", "actor": "operator"},
        )["core"]["id"]
        corelib.link(store, core_closed, {"kind": "task", "target": closed_task_id, "actor": "operator"})

        make_chat(data_root, PROJ_HOME, CHAT_PEER, _make_turns(102, prefix="CoreAge"))
        peer_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_PEER)
        many_frags = [
            {
                "id": f"fr_{i:03d}",
                "topic": "tp_01",
                "turns": [i],
                "importance": 3 if i == 1 else 1,
                "weight_override": 3 if i == 1 else 1,
                "log": f"Фрагмент истории ядра {i}.",
                "tasks": [closed_task_id],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 3_000_000_000 + i,
                "created_at": "2026-11-12T11:00:00",
            }
            for i in range(1, 103)
        ]
        _write_chat_memory_docs(
            peer_folder,
            topics=[{"id": "tp_01", "created_at": "2026-11-12T11:00:00", "tasks": [closed_task_id], "cores": []}],
            fragments=many_frags,
        )

        b_core_closed = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "core", "core": core_closed},
            budget=4000,
        )
        fr_001_core = b_core_closed["fragments"][0]
        assert fr_001_core["frag_id"] == "fr_001" and fr_001_core["d"] == 101
        assert fr_001_core["admitted_log"] is False, "closed task W=3 in Core must drop shelf F(3)=0 and collapse at d=101"

        b_task_closed = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "task", "task": closed_task_id},
            budget=4000,
        )
        fr_001_task = b_task_closed["fragments"][0]
        assert fr_001_task["d"] == 101 and fr_001_task["admitted_log"] is True, "reading closed task itself keeps F(3)=1"


def test_paired_arrows_priority_1_to_5_one_hop_and_soft_neighbors_no_recursion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `paired_arrows` priority 1..5 (invalidated note, reviewed_empty skip, dead expand note,
    live 1-hop on `A <- B <- C`) and non-recursive `±1` `soft_neighbors` within same `chat_id` & `topic_id`."""
    data_root = tmp_path / "arrows-soft-root"
    data_root.mkdir()
    chatmarkup_core.atomic_write_json(data_root / "settings.json", {"memory": {"enabled": True}})
    monkeypatch.setenv("SP_EXAMPLES", "0")

    # 14 turns in CHAT_SELF so turn 3 (`W=1`) can reach age `d >= 7` (dead `P_focused < 0.5`)!
    turns_data = _make_turns(14, prefix="Dialog")
    # Make turn 5 and 6 have distinct marker phrases for 1-hop `A <- B <- C` verification:
    turns_data[4] = ("2026-11-12T10:05:00", "Звено A уникальный маркер альфа.", "Ответ звена B уникальный маркер бета.")
    turns_data[5] = ("2026-11-12T10:06:00", "Звено C ссылается назад на B.", "Короткий авто-фулл ответ шестого хода.")
    turns_data[6] = ("2026-11-12T10:07:00", "Седьмой вопрос другого топика.", "Седьмой ответ другого топика.")
    make_chat(data_root, PROJ_HOME, CHAT_SELF, turns_data)
    self_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_SELF)

    # Fragments:
    # - fr_01 (turn 1, tp_01): invalidated by fr_02 -> Priority 1 for `2/u <`!
    # - fr_02 (turn 2, tp_01): `2/u` has `<` (points to invalidated `1/a` -> Priority 1 note!) and `>` (points to `2/a` reviewed_empty -> Priority 2 skip!)
    # - fr_03 (turn 3, tp_01, W=1 -> aged to d >= 7 by fr_04..fr_13 -> dead!)
    # - fr_04 (turn 4, tp_01): `4/u` has `<` (points to dead `3/a` -> Priority 4 note with expand!)
    # - fr_05 (turns [5, 6], tp_01, W=3): `5/a` (`B`) has `<` to `5/u` (`A`), and `6/u` (`C`) has `<` to `5/a` (`B`) -> 1-hop pulls `B` without `A`!
    #   Also `6/a` is short auto-full (`hl_tokens == full_tokens`) in `tp_01`, while turn 7 (`fr_06`) is in `tp_02` -> `6/a`'s `±1` pulls `6/u` (same `tp_01`) and NEVER crosses into `7/u` (`tp_02`), and `6/u`'s `soft_neighbors` NEVER recursively chains `5/u` into `6/a`!
    frags: list[dict[str, Any]] = [
        {
            "id": "fr_01",
            "topic": "tp_01",
            "turns": [1],
            "importance": 2,
            "log": "Отменённый первый ход.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 4_000_000_001,
            "created_at": "2026-11-12T10:01:00",
        },
        {
            "id": "fr_02",
            "topic": "tp_01",
            "turns": [2],
            "importance": 3,
            "log": "Второй ход отменяет первый.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 4_000_000_002,
            "created_at": "2026-11-12T10:02:00",
            "invalidates": ["fr_01"],
            "invalidation_edges": [
                {
                    "from_chat": CHAT_SELF,
                    "from_frag": "fr_02",
                    "target": f"{CHAT_SELF}/fr_01",
                    "tasks_at_accept": [],
                    "direct_cores_at_accept": [],
                    "same_chat": True,
                    "via_inheritance": False,
                    "accepted_at_ns": 4_000_000_002,
                    "target_snapshot_by_scope": {
                        f"chat:{CHAT_SELF}": {"w_frag": 2, "f_at_inv": 0, "d_before_inv": 0},
                    },
                }
            ],
        },
        {
            "id": "fr_03",
            "topic": "tp_01",
            "turns": [3],
            "importance": 1,
            "weight_override": 1,
            "log": "Умерший третий ход.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 4_000_000_003,
            "created_at": "2026-11-12T10:03:00",
        },
        {
            "id": "fr_04",
            "topic": "tp_01",
            "turns": [4],
            "importance": 3,
            "log": "Четвёртый ход ссылается на умерший третий.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 4_000_000_004,
            "created_at": "2026-11-12T10:04:00",
        },
        {
            "id": "fr_05",
            "topic": "tp_01",
            "turns": [5, 6],
            "importance": 3,
            "log": "Цепочка стрелок и авто-фулл соседей.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 4_000_000_005,
            "created_at": "2026-11-12T10:06:00",
        },
        {
            "id": "fr_06",
            "topic": "tp_02",
            "turns": [7],
            "importance": 3,
            "log": "Соседний второй топик.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 4_000_000_006,
            "created_at": "2026-11-12T10:07:00",
        },
    ]
    for extra_i in range(8, 15):
        frags.append({
            "id": f"fr_{extra_i:02d}",
            "topic": "tp_02",
            "turns": [extra_i],
            "importance": 2,
            "log": f"Дополнительный фрагмент {extra_i} для старения хода три.",
            "tasks": [],
            "cores": [],
            "accepted_at_ns": 4_000_000_000 + extra_i,
            "created_at": "2026-11-12T10:14:00",
        })

    _write_chat_memory_docs(
        self_folder,
        topics=[
            {"id": "tp_01", "created_at": "2026-11-12T10:01:00", "tasks": [], "cores": []},
            {"id": "tp_02", "created_at": "2026-11-12T10:07:00", "tasks": [], "cores": []},
        ],
        fragments=frags,
        markup_by_turn={
            "2": {
                "u": {
                    "entries": [
                        {"weight": 3, "link": "<", "ranges": [[0, 15]]},
                        {"weight": 3, "link": ">", "ranges": [[0, 15]]},
                    ]
                },
                "a": {"reviewed_empty": True, "entries": []},
            },
            "3": {
                "u": {"entries": [{"weight": 1, "ranges": [[0, 10]]}]},
                "a": {"entries": [{"weight": 1, "ranges": [[0, 10]]}]},
            },
            "4": {
                "u": {"entries": [{"weight": 1, "link": "<", "ranges": [[0, 15]]}]},
                "a": {"entries": [{"weight": 2, "ranges": [[0, 15]]}]},
            },
            "5": {
                "u": {"entries": [{"weight": 3, "ranges": [[0, 34]]}]},
                "a": {"entries": [{"weight": 3, "link": "<", "ranges": [[0, 41]]}]},
            },
            "6": {
                "u": {"entries": [{"weight": 3, "link": "<", "ranges": [[0, 29]]}]},
                "a": {"entries": [{"weight": 3, "ranges": [[0, 39]]}]},
            },
        },
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app):
        store: ViewStore = app.state.store

        bundle = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_SELF,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_SELF},
            budget=4000,
        )
        msgs = {m["expand_addr"]: m for m in bundle["messages"]}

        # Priority 1 (`<` to invalidated `1/a`) -> note only, no text; Priority 2 (`>` to reviewed_empty `2/a`) -> skipped!
        arrows_2u = msgs["2/u"]["paired_arrows"]
        assert len(arrows_2u) == 1
        assert arrows_2u[0]["kind"] == "note"
        assert "1/a отменён" in arrows_2u[0]["text"]
        assert f"{CHAT_SELF}/fr_02" in arrows_2u[0]["text"]

        # Priority 4 (`<` from `4/u` to dead `3/a`, where `3/a` has W=1 and d=10 -> P < 0.5) -> note with `expand` call!
        assert msgs["3/a"]["admitted_hl"] is False
        arrows_4u = msgs["4/u"]["paired_arrows"]
        assert len(arrows_4u) == 1
        assert arrows_4u[0]["kind"] == "note"
        assert "3/a свёрнут" in arrows_4u[0]["text"]
        assert 'expand=["3/a"]' in arrows_4u[0]["text"]

        # Priority 5 (`6/u <` -> `5/a` which has `<` -> `5/u`): strict 1-hop pulls `5/a` ("маркер бета") WITHOUT `5/u` ("маркер альфа")!
        arrows_6u = msgs["6/u"]["paired_arrows"]
        assert len(arrows_6u) == 1
        assert arrows_6u[0]["kind"] == "live"
        assert arrows_6u[0]["target_addr_key"] == f"{CHAT_SELF}/5/a"
        assert "[контекст из fr_05 · 5/a]" in arrows_6u[0]["context_text"]
        assert "маркер бета" in arrows_6u[0]["context_text"]
        assert "маркер альфа" not in arrows_6u[0]["context_text"]

        # `soft_neighbors` on auto-full `6/a`: pulls ONLY `6/u` (same `tp_01`), does NOT cross into `7/u` (`tp_02`),
        # and does NOT recursively include `5/a` or `5/u`!
        m_6a = msgs["6/a"]
        assert m_6a["is_auto_full"] is True
        assert [sn["target_addr_key"] for sn in m_6a["soft_neighbors"]] == [f"{CHAT_SELF}/6/u"]
        assert "маркер бета" not in m_6a["soft_neighbors"][0]["text"]


@pytest.mark.parametrize("missing_meta", [False, True])
def test_project_isolation_and_memory_mode_off_visibility(
    missing_meta: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unjoined foreign project chats/fragments never leak into `chat`, `task`, or `core` bundles,
    and disabled chats contribute neither fragments nor tails."""
    data_root = tmp_path / "isolation-root"
    data_root.mkdir()
    monkeypatch.setenv("SP_EXAMPLES", "0")

    make_chat(data_root, PROJ_HOME, CHAT_SELF, _make_turns(2, prefix="HomeSelf"))
    make_chat(data_root, PROJ_JOINED, CHAT_JOINED, _make_turns(2, prefix="JoinedMember"))
    make_chat(data_root, PROJ_FOREIGN, CHAT_FOREIGN, _make_turns(2, prefix="ForeignSecret"))

    memberships.write(data_root, CHAT_JOINED, "join", PROJ_HOME)

    _seed_tasks_csv(
        data_root,
        [
            {"id": TASK_SYNTH_A, "project": PROJ_HOME, "title": "Home shared task", "status": "doing"},
            {"id": TASK_SYNTH_FOREIGN, "project": PROJ_FOREIGN, "title": "Foreign task", "status": "doing"},
        ],
    )

    self_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_SELF)
    joined_folder = chatstore.folder(data_root, PROJ_JOINED, CHAT_JOINED)
    foreign_folder = chatstore.folder(data_root, PROJ_FOREIGN, CHAT_FOREIGN)

    _write_chat_memory_docs(
        self_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:01:00", "tasks": [TASK_SYNTH_A], "cores": []}],
        fragments=[
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [1],
                "importance": 3,
                "log": "Домашний фрагмент своего проекта.",
                "tasks": [TASK_SYNTH_A],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 5_000_000_001,
                "created_at": "2026-11-12T10:01:00",
            }
        ],
    )
    _write_chat_memory_docs(
        joined_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:02:00", "tasks": [TASK_SYNTH_A], "cores": []}],
        fragments=[
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [1],
                "importance": 3,
                "log": "Легитимный фрагмент присоединённого участника.",
                "tasks": [TASK_SYNTH_A],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 5_000_000_002,
                "created_at": "2026-11-12T10:02:00",
            }
        ],
    )
    # Foreign chat even maliciously references `TASK_SYNTH_A` and tries an invalidation edge against `CHAT_SELF/fr_01`:
    # project isolation MUST block `CHAT_FOREIGN` completely!
    _write_chat_memory_docs(
        foreign_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:03:00", "tasks": [TASK_SYNTH_A], "cores": []}],
        fragments=[
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [1],
                "importance": 4,
                "log": "СЕКРЕТНЫЙ ЧУЖОЙ ЛОГ НЕПРИСОЕДИНЁННОГО ПРОЕКТА.",
                "tasks": [TASK_SYNTH_A],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 5_000_000_003,
                "created_at": "2026-11-12T10:03:00",
                "invalidation_edges": [
                    {
                        "from_chat": CHAT_FOREIGN,
                        "from_frag": "fr_01",
                        "target": f"{CHAT_SELF}/fr_01",
                        "tasks_at_accept": [TASK_SYNTH_A],
                        "direct_cores_at_accept": [],
                        "same_chat": False,
                        "via_inheritance": False,
                        "accepted_at_ns": 5_000_000_003,
                        "target_snapshot_by_scope": {
                            f"task:{TASK_SYNTH_A}": {"w_frag": 3, "f_at_inv": 1, "d_before_inv": 0},
                        },
                    }
                ],
            }
        ],
    )

    if missing_meta:
        for folder in (self_folder, joined_folder, foreign_folder):
            (folder / "meta.json").rename(folder / "saved-meta.json")

    # Sibling chat in PROJ_HOME whose memory is explicitly OFF (bound to TASK_SYNTH_A in meta.json):
    # its raw unfragmented chat.md tail must NEVER enter task/core bundles!
    off_sibling_id = "synth-home-off"
    make_chat(
        data_root,
        PROJ_HOME,
        off_sibling_id,
        [("2026-11-12T10:04:00", "СЫРОЙ ХВОСТ ВЫКЛЮЧЕННОГО ЧАТА #important", "Ответ выключенного чата.")],
    )
    off_folder = chatstore.folder(data_root, PROJ_HOME, off_sibling_id)
    off_meta = chatmarkup_core.read_json_dict(off_folder / "meta.json")
    off_meta["task_id"] = TASK_SYNTH_A
    chatmarkup_core.atomic_write_json(off_folder / "meta.json", off_meta)

    # Configure Train 109 top-level settings: PROJ_HOME off by project, CHAT_SELF explicitly ON,
    # off_sibling_id and CHAT_JOINED off.
    chatmarkup_core.atomic_write_json(
        data_root / "settings.json",
        {
            "memory": {"enabled": False},
            "projects": {PROJ_HOME: {"memory": False}},
            "chats": {
                CHAT_SELF: {"memory": True},
                off_sibling_id: {"memory": False},
            },
        },
    )
    assert chatmarkup_core.resolve_chat_memory_state(data_root, project=PROJ_HOME, agent_id=CHAT_SELF)["state"] == "on"
    assert chatmarkup_core.resolve_chat_memory_state(data_root, project=PROJ_HOME, agent_id=off_sibling_id)["state"] == "off"
    assert chatmarkup_core.resolve_chat_memory_state(data_root, project=PROJ_JOINED, agent_id=CHAT_JOINED)["state"] == "off"

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        op_client.cookies.set(*operator_cookie(app))
        store: ViewStore = app.state.store

        core_home = corelib.create(
            store,
            {"project": PROJ_HOME, "name": "Home core", "type": "internals", "text": "Home", "actor": "operator"},
        )["core"]["id"]
        corelib.link(store, core_home, {"kind": "task", "target": TASK_SYNTH_A, "actor": "operator"})

        # 1) Direct read of foreign unjoined chat or foreign task is refused with 404.
        with pytest.raises(mpc.MemoryContextRefused) as exc_fc:
            mpc.build_candidate_bundle(
                store,
                caller_chat=CHAT_SELF,
                project=PROJ_HOME,
                target={"kind": "chat", "chat": CHAT_FOREIGN},
                budget=3000,
            )
        assert exc_fc.value.status_code == 404

        with pytest.raises(mpc.MemoryContextRefused) as exc_ft:
            mpc.build_candidate_bundle(
                store,
                caller_chat=CHAT_SELF,
                project=PROJ_HOME,
                target={"kind": "task", "task": TASK_SYNTH_FOREIGN},
                budget=3000,
            )
        assert exc_ft.value.status_code == 404

        # A broken fragment store on an inactive chat cannot block the active project.
        broken = off_folder / "memory" / "fragments.json"
        broken.parent.mkdir(exist_ok=True)
        broken.write_text("{broken", encoding="utf-8")

        # Disabled members can appear only in the explanation of omitted sources.
        for tgt in (
            {"kind": "chat", "chat": CHAT_SELF},
            {"kind": "task", "task": TASK_SYNTH_A},
            {"kind": "core", "core": core_home},
        ):
            b = mpc.build_candidate_bundle(
                store,
                caller_chat=CHAT_SELF,
                project=PROJ_HOME,
                target=tgt,
                budget=3000,
            )
            frag_chats = {f["chat_id"] for f in b["fragments"]}
            assert CHAT_SELF in frag_chats
            if tgt["kind"] in ("task", "core"):
                assert b["transfer_sources"][CHAT_JOINED] == mpc.OFF_REASON
                assert b["transfer_sources"][off_sibling_id] == mpc.OFF_REASON
            assert CHAT_JOINED not in frag_chats
            assert CHAT_FOREIGN not in frag_chats
            assert all(f["suppressed"] is False for f in b["fragments"]), "foreign edge must never suppress home fragment"
            serialized = json.dumps(b, ensure_ascii=False)
            assert "СЕКРЕТНЫЙ ЧУЖОЙ ЛОГ" not in serialized
            assert "СЫРОЙ ХВОСТ ВЫКЛЮЧЕННОГО ЧАТА" not in serialized
            assert CHAT_FOREIGN not in serialized
            assert all(t["chat_id"] not in (CHAT_JOINED, off_sibling_id) for t in b["tail_items"])

        # A joined chat keeps the membership from the ledger even without
        # metadata. The other project's unjoined fragment stays invisible.
        chatmarkup_core.atomic_write_json(data_root / "settings.json", {
            "memory": {"enabled": True}, "chats": {off_sibling_id: {"memory": False}},
        })
        for target in ({"kind": "task", "task": TASK_SYNTH_A}, {"kind": "core", "core": core_home}):
            bundle = mpc.build_candidate_bundle(
                store, caller_chat=CHAT_SELF, project=PROJ_HOME, target=target, budget=3000,
            )
            assert {fr["chat_id"] for fr in bundle["fragments"]} == {CHAT_SELF, CHAT_JOINED}
            assert CHAT_FOREIGN not in json.dumps(bundle)


def test_disabled_path_stops_before_grandparent_and_direct_path_keeps_own_cutoff(tmp_path: Path) -> None:
    for cid in (CHAT_SELF, CHAT_PARENT, CHAT_GRAND):
        make_chat(tmp_path, PROJ_HOME, cid, _make_turns(2, prefix=f"secret-{cid}"))
    for child, parent in ((CHAT_PARENT, CHAT_GRAND), (CHAT_SELF, CHAT_PARENT)):
        memory_lineage.apply_inherit(
            tmp_path, self_agent_id=child, self_project=PROJ_HOME, specs=[(parent, 2)], source="command",
        )
    chatmarkup_core.atomic_write_json(tmp_path / "settings.json", {
        "memory": {"enabled": True}, "chats": {CHAT_PARENT: {"memory": False}},
    })
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app):
        def resolve():
            return mpc.build_candidate_bundle(
                app.state.store, caller_chat=CHAT_SELF, project=PROJ_HOME,
                target={"kind": "chat", "chat": CHAT_SELF}, budget=6000,
            )

        before = _disk_snapshot(tmp_path)
        bundle = resolve()
        assert set(bundle["allowed_cutoffs"]) == {CHAT_SELF}
        packed = memory_pack_engine.pack_and_render_bundle(bundle)
        reason = f"путь идёт через чат {CHAT_PARENT} с выключенной памятью; унаследуй {CHAT_GRAND} прямо, если он нужен"
        assert f"{CHAT_GRAND} не передан: {reason}" in packed["packet"]
        assert {"chat_id": CHAT_GRAND, "reason": reason} in packed["transfer"]["not_transferred"]
        for cid in (CHAT_PARENT, CHAT_GRAND):
            assert f"secret-{cid}" not in str(packed)
        assert _disk_snapshot(tmp_path) == before

        memory_lineage.apply_inherit(
            tmp_path, self_agent_id=CHAT_SELF, self_project=PROJ_HOME, specs=[(CHAT_GRAND, 1)], source="command",
        )
        direct = resolve()
        assert direct["allowed_cutoffs"][CHAT_GRAND] == 1
        packet = memory_pack_engine.pack_and_render_bundle(direct)["packet"]
        assert f"secret-{CHAT_GRAND} user prompt 1" in packet
        assert f"secret-{CHAT_GRAND} user prompt 2" not in packet
        assert f"{CHAT_GRAND} не передан" not in packet
