"""Synthetic acceptance tests for Stage 2c `memory_telemetry.py` (§7.1–§7.4, §8.8).

Covers:
1. Gating (`resolve_chat_memory_state != "on"` and `telemetry.enabled == False` write 0 files/folders),
   P10 read purity, non-unlinked `telemetry.lock`, fault-tolerant write errors, and retention cleanup.
2. Textless pre-threshold `memory_replay/<read_id>.json.gz` snapshot (0 bytes of chat/log/quote/header/tail
   text) and exact Offline Replay (`replay_memory_read`) reproducing identical addresses, levels, and
   `tokens_est` AFTER task closure, fragment `PATCH`, lineage removal, and `chat.md` deletion, plus
   alternative `half_life_scale` (reviving pre-threshold collapsed items), `focus_boost`, `focus_count`,
   `gamma`, `d_log`, `budget`, and missing-file `replay_unavailable`.
3. `read` / `ack` `(delivery_key, read_id)` retry deduplication (unacked first attempt marked
   `delivery_unknown` and excluded from metrics), and `expand` analytical `0..3` auto-binding & repeat dedup.
4. 3-level Recall (`Parent Map Recall`, `Addr Map Recall`, `Target Depth Hit` — truncated quote is NEVER
   a hit for `full`, empty `Needed` -> `None`) and post-window `window_observability` (`full` vs `partial`
   on missing `Stop`) + `bypass_severity 0/1/2` (including `turn_offset == 0` post-read bypasses).
5. Online experiment `resolve_experiment_arm` (`SHA-256` 3-arm assignment, `max_chats` under concurrent
   threads, 50 re-reads = 1 slot, config-change refusal on same `exp_id`, `freeze` / critical task, and
   per-field `profile -> exp_arm -> explicit` priority with `validate_memory_context_request`).
6. `doctor_memory_health` (single-chat vs multi-chat `N >= 50` `< 1%` and `> 30%` `invalidates` pulse,
   `Core` `> 3500` warning / `> 5250` error + `budget = 15000` missed `W >= 4` share, `(model, cli, effort)`
   weight profile separating `reviewed_empty` from `unmarked`, `check_weight_calibration_hint` default OFF
   + 15-turn cooldown, `unfragmented_tail_p90 > 15`, and broken `#u/#m/#a` syntax `%`).

All identifiers, names, and texts in this file are 100% synthetic.
"""

from __future__ import annotations

from collections import Counter
import csv
import gzip
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any

from fastapi.testclient import TestClient
import pytest

from backend import (
    chatmarkup_core,
    chatmemory,
    chatstore,
    corelib,
    mcp_memory_context,
    membership_fold,
    memberships,
    memory_index,
    memory_lineage,
    memory_pack_candidates as mpc,
    memory_pack_engine as mpe,
    memory_telemetry as mt,
)
from backend.db import ViewStore
from backend.server import create_app, operator_cookie
from tests.conftest import make_chat

PROJ_HOME = "SYNTH_TEL"
CHAT_MAIN = "synth-tel-main"
CHAT_PARENT = "synth-tel-parent"
CHAT_PEER = "synth-tel-peer"


def _disk_snapshot(root: Path) -> dict[str, str]:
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
    base_minute: int = 0,
    prefix: str = "Turn",
    body_repeat: int = 1,
) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for idx in range(1, count + 1):
        mm = (base_minute + idx) % 60
        hh = 10 + ((base_minute + idx) // 60)
        u_txt = " ".join([f"{prefix} user question {idx} synthetic text."] * body_repeat)
        a_txt = " ".join([f"{prefix} agent answer {idx} synthetic text."] * body_repeat)
        out.append((f"2026-11-12T{hh:02d}:{mm:02d}:00", u_txt, a_txt))
    return out


def _enable_memory(
    data_root: Path,
    *,
    telemetry_enabled: bool = True,
    replay_snapshots: bool = True,
    replay_retention_days: int = 90,
    reads_retention_days: int = 365,
    weight_calibration_hints: bool = False,
    experiment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mem_block: dict[str, Any] = {
        "enabled": True,
        "compact_budget": 15000,
        "compact_focus_count": 35,
        "compact_focus_boost": 1.5,
        "weight_calibration_hints": weight_calibration_hints,
        "telemetry": {
            "enabled": telemetry_enabled,
            "replay_snapshots": replay_snapshots,
            "replay_retention_days": replay_retention_days,
            "reads_retention_days": reads_retention_days,
        },
    }
    if experiment is not None:
        mem_block["experiment"] = experiment
    doc = {"memory": mem_block}
    chatmarkup_core.atomic_write_json(data_root / "settings.json", doc)
    return doc


def _write_chat_memory_docs(
    chat_folder: Path,
    *,
    topics: list[dict[str, Any]],
    fragments: list[dict[str, Any]],
    skipped_turns: list[int] | None = None,
    markup_by_turn: dict[str, Any] | None = None,
) -> None:
    mem_dir = chat_folder / "memory"
    tx_id = "tx_synth_tel"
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


def test_gating_memory_off_telemetry_disabled_p10_fault_tolerance_and_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero files/folders written when memory is `off` or `telemetry.enabled=False`; I/O errors never raise;
    `telemetry.lock` is never unlinked; retention prunes old `.json.gz` and `.jsonl` records."""
    data_root = tmp_path / "gate-root"
    data_root.mkdir()
    monkeypatch.setenv("SP_EXAMPLES", "0")

    make_chat(data_root, PROJ_HOME, CHAT_MAIN, _make_turns(3))

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app):
        store: ViewStore = app.state.store
        memory_index.get_memory_index(data_root)

        # 1. Default memory state is `off`: ALL telemetry/experiment calls must be 100% no-op (0 files/dirs)!
        snap_off = _disk_snapshot(data_root)
        assert mt.record_memory_read(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            read_id="mr_synth_off_1",
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=2000,
        )["recorded"] is False
        assert mt.record_memory_expand(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            requested_addrs=["1/u"],
        )["recorded"] is False
        assert mt.record_memory_bypass(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            event_kind="mcp_search",
        )["recorded"] is False
        assert mt.record_stop_observation(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            turn=1,
        )["recorded"] is False
        assert mt.resolve_experiment_arm(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            settings_doc={
                "memory": {
                    "enabled": True,
                    "experiment": {
                        "enabled": True,
                        "id": "exp_synth_1",
                        "knob": "focus_boost",
                        "arms": {"low": 0.0, "mid": 1.5, "high": 3.0},
                    },
                }
            },
        )["active"] is False
        assert not mt.project_memory_dir(data_root, PROJ_HOME).exists()
        assert _disk_snapshot(data_root) == snap_off

        # 1b. Global memory `on`, but project-level `off` OR chat-level `off` -> zero `memory_reads.jsonl`,
        #     zero `memory_replay/`, zero `experiment_state.json`; default experiment (omitted) is `enabled=False`!
        for off_doc in (
            {"memory": {"enabled": True}, "projects": {PROJ_HOME: {"memory": False}}},
            {"memory": {"enabled": True}, "chats": {CHAT_MAIN: {"memory": False}}},
        ):
            chatmarkup_core.atomic_write_json(data_root / "settings.json", off_doc)
            snap_scoped_off = _disk_snapshot(data_root)
            assert mt.record_memory_read(
                data_root,
                project=PROJ_HOME,
                caller_chat=CHAT_MAIN,
                read_id="mr_scoped_off",
                target={"kind": "chat", "chat": CHAT_MAIN},
                budget=2000,
            )["reason"] == "memory_off"
            assert mt.resolve_experiment_arm(
                data_root,
                project=PROJ_HOME,
                caller_chat=CHAT_MAIN,
                settings_doc={
                    **off_doc,
                    "memory": {
                        "enabled": True,
                        "experiment": {
                            "enabled": True,
                            "id": "exp_synth_off_check",
                            "knob": "focus_boost",
                            "arms": {"low": 0.0, "mid": 1.5, "high": 3.0},
                        },
                    },
                },
            )["active"] is False
            assert not mt.reads_log_path(data_root, PROJ_HOME).exists()
            assert not (mt.project_memory_dir(data_root, PROJ_HOME) / mt.REPLAY_DIRNAME).exists()
            assert not mt.experiment_state_path(data_root, PROJ_HOME).exists()
            assert _disk_snapshot(data_root) == snap_scoped_off

        # Default experiment state when `memory.experiment` is omitted (`enabled` defaults to False -> 0 files!).
        _enable_memory(data_root, telemetry_enabled=True)
        snap_default_exp = _disk_snapshot(data_root)
        default_exp_res = mt.resolve_experiment_arm(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
        )
        assert default_exp_res["active"] is False and default_exp_res["exp_arm"] is None
        assert not mt.experiment_state_path(data_root, PROJ_HOME).exists()
        assert _disk_snapshot(data_root) == snap_default_exp

        # 2. Memory `on`, but `telemetry.enabled == False`: still 0 telemetry files/folders created!
        _enable_memory(data_root, telemetry_enabled=False)
        snap_tel_disabled = _disk_snapshot(data_root)
        assert mt.record_memory_read(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            read_id="mr_synth_disabled_1",
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=2000,
        )["reason"] == "telemetry_disabled"
        assert _disk_snapshot(data_root) == snap_tel_disabled

        # 3. Pure GET `read_chat_memory` and `doctor_memory_health` are P10-pure even when telemetry is `on`!
        _enable_memory(data_root, telemetry_enabled=True, replay_retention_days=90, reads_retention_days=365)
        snap_p10 = _disk_snapshot(data_root)
        chatmemory.read_chat_memory(store, CHAT_MAIN, project=PROJ_HOME, depth="highlights")
        mt.doctor_memory_health(store)
        mt.read_telemetry_events(data_root, PROJ_HOME)
        assert _disk_snapshot(data_root) == snap_p10

        # 4. Fault tolerance: simulated write failure returns `recorded: False` and never crashes!
        with monkeypatch.context() as mp:
            def _boom(*_a: Any, **_kw: Any) -> None:
                raise OSError("simulated disk full")

            mp.setattr(mt, "_append_jsonl_locked", _boom)
            res_err = mt.record_memory_read(
                data_root,
                project=PROJ_HOME,
                caller_chat=CHAT_MAIN,
                read_id="mr_synth_fail",
                target={"kind": "chat", "chat": CHAT_MAIN},
                budget=2000,
            )
            assert res_err["recorded"] is False and "simulated disk full" in res_err["error"]

        # 5. Retention cleanup (`90d` snapshots, `365d` reads) + non-unlinked `telemetry.lock`!
        base_now = 1_800_000_000.0
        bundle = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_MAIN,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=2000,
        )
        packed = mpe.pack_and_render_bundle(bundle)

        # Old read #1 (400 days old -> both snapshot and JSONL row expire!)
        mt.record_memory_read(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            read_id="mr_old_400d",
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=2000,
            bundle=bundle,
            packed=packed,
            now_ts=base_now - (400 * 86_400),
        )
        # Medium read #2 (120 days old -> snapshot expires at 90d, JSONL row survives 365d!)
        mt.record_memory_read(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            read_id="mr_mid_120d",
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=2000,
            bundle=bundle,
            packed=packed,
            now_ts=base_now - (120 * 86_400),
        )
        # Fresh read #3 (5 days old -> both survive!)
        mt.record_memory_read(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            read_id="mr_fresh_5d",
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=2000,
            bundle=bundle,
            packed=packed,
            now_ts=base_now - (5 * 86_400),
        )

        lock_file = mt.project_memory_dir(data_root, PROJ_HOME) / "telemetry.lock"
        assert lock_file.is_file()

        pruned = mt.prune_telemetry_retention(data_root, PROJ_HOME, now_ts=base_now)
        assert pruned == {"removed_snapshots": 2, "removed_events": 1}
        assert not mt.replay_snapshot_path(data_root, PROJ_HOME, "mr_old_400d").exists()
        assert not mt.replay_snapshot_path(data_root, PROJ_HOME, "mr_mid_120d").exists()
        assert mt.replay_snapshot_path(data_root, PROJ_HOME, "mr_fresh_5d").is_file()
        remaining_rids = [e["read_id"] for e in mt.read_telemetry_events(data_root, PROJ_HOME)]
        assert remaining_rids == ["mr_mid_120d", "mr_fresh_5d"]
        assert lock_file.is_file(), "telemetry.lock must never be unlinked"


def test_only_expiry_removes_events_and_snapshots(tmp_path: Path) -> None:
    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    _enable_memory(tmp_path, replay_retention_days=360, reads_retention_days=360)
    now = 1_800_000_000
    boundary = now - 360 * mt.SECONDS_PER_DAY_S
    replay = mt.project_memory_dir(tmp_path, PROJ_HOME) / mt.REPLAY_DIRNAME
    replay.mkdir(parents=True)
    # Cross both former limits with small, valid gzip members.
    payload = json.dumps({"ts_epoch": boundary, "padding": "x" * 34000}).encode()
    snapshot = gzip.compress(payload, compresslevel=0)
    for index in range(2001):
        dest = replay / f"sample_{index}.json.gz"
        dest.write_bytes(snapshot)
        os.utime(dest, (boundary, boundary))
    log_path = mt.reads_log_path(tmp_path, PROJ_HOME)
    line = json.dumps({"ts_epoch": boundary}).encode() + b" " * 32768 + b"\n"
    with log_path.open("wb") as log:
        for _ in range(1024):
            log.write(line)
    assert mt.record_memory_read(
        tmp_path, project=PROJ_HOME, caller_chat=CHAT_MAIN, read_id="mr_recent",
        target={"kind": "chat", "chat": CHAT_MAIN}, budget=2000, bundle={}, packed={}, now_ts=now,
    )["recorded"]
    assert len(list(replay.glob("*.json.gz"))) == 2002
    assert log_path.stat().st_size > 1024 * len(line)
    with log_path.open("ab") as log:
        log.write(b"unparseable\n")
    result = mt.prune_telemetry_retention(tmp_path, PROJ_HOME, now_ts=now + 1)
    assert result == {"removed_snapshots": 2001, "removed_events": 1024}
    assert mt.replay_snapshot_path(tmp_path, PROJ_HOME, "mr_recent").is_file()
    assert log_path.read_bytes().endswith(b"unparseable\n")


def test_textless_offline_replay_exact_after_task_close_patch_lineage_and_alt_knobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Textless `.json.gz` contains 0 chat/log/quote/tail strings and reproduces exact addresses, levels,
    and `tokens_est` EVEN AFTER task closure, fragment `PATCH`, lineage removal, and `chat.md` deletion;
    alternative `half_life_scale` revives pre-threshold `P < 0.5` items."""
    data_root = tmp_path / "replay-root"
    data_root.mkdir()
    monkeypatch.setenv("SP_EXAMPLES", "0")
    _enable_memory(data_root)

    canary_agent_name = "КАНАРЕЙКА_ИМЯ_АГЕНТА_ЧАТА_ЗЕТА"
    secret_phrases = [
        "СЕКРЕТ_ВОПРОС_РОДИТЕЛЯ_АЛЬФА",
        "СЕКРЕТ_ОТВЕТ_РОДИТЕЛЯ_БЕТА",
        "СЕКРЕТ_ЛОГ_СТАРОГО_ФРАГМЕНТА",
        "СЕКРЕТ_ЛОГ_АКТИВНОГО_ФРАГМЕНТА",
        "СЕКРЕТ_РАБОТА_ОПИСАНИЕ_ДЕЛЬТА",
        "СЕКРЕТ_НАХОДКА_ЭПСИЛОН",
        "СЕКРЕТ_ГОРЯЧИЙ_ХВОСТ_ОМЕГА",
        "СЕКРЕТ_ОПИСАНИЕ_ЗАДАЧИ_СИГМА",
        canary_agent_name,
    ]

    make_chat(
        data_root,
        PROJ_HOME,
        CHAT_PARENT,
        [
            ("2026-11-12T09:01:00", f"{secret_phrases[0]} подробности.", f"{secret_phrases[1]} решение."),
            *(
                (f"2026-11-12T09:{i:02d}:00", f"Промежуточный вопрос {i}.", f"Промежуточный ответ {i} длинный текст. " * 12)
                for i in range(2, 10)
            ),
        ],
    )
    make_chat(
        data_root,
        PROJ_HOME,
        CHAT_MAIN,
        [
            ("2026-11-12T10:01:00", "Главный вопрос потомка.", "Главный ответ потомка с деталями. " * 15),
            ("2026-11-12T10:02:00", f"{secret_phrases[6]} хвост.", "Ответ горячего хвоста потомка."),
        ],
    )

    parent_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_PARENT)
    main_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_MAIN)
    # Write model/cli/effort + canary `agent_name` / `title` metadata to verify zero text/name leaks!
    chatmarkup_core.atomic_write_json(
        main_folder / "meta.json",
        {
            "project": PROJ_HOME,
            "agent_name": canary_agent_name,
            "title": canary_agent_name,
            "name": canary_agent_name,
            "model": "synth-model-v2",
            "tool": "claude-code",
            "effort": "high",
            "role": "worker",
        },
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        op_client.cookies.set(*operator_cookie(app))
        store: ViewStore = app.state.store

        synth_task = op_client.post(
            "/api/tasks",
            json={
                "project": PROJ_HOME,
                "actor": "operator",
                "title": "Synthetic replay task",
                "text": secret_phrases[7],
                "status": "doing",
            },
        ).json()["metadata"]["id"]

        # Parent has 8 fragments: fr_01 has W=1 at age d >= 7 (collapsed at H=6, revives when half_life_scale=5.0!).
        p_frags: list[dict[str, Any]] = [
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [1],
                "importance": 1,
                "weight_override": 1,
                "log": secret_phrases[2],
                "tasks": [synth_task],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 6_000_000_001,
                "created_at": "2026-11-12T09:01:00",
            }
        ]
        for idx in range(2, 9):
            p_frags.append({
                "id": f"fr_{idx:02d}",
                "topic": "tp_01",
                "turns": [idx],
                "importance": 3 if idx == 8 else 2,
                "log": f"{secret_phrases[3]} #{idx}",
                "tasks": [synth_task],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "work": (
                    {
                        "desc": secret_phrases[4],
                        "where": ["backend/synth_mod.py"],
                        "findings": [secret_phrases[5]],
                    }
                    if idx == 8
                    else None
                ),
                "accepted_at_ns": 6_000_000_000 + idx,
                "created_at": f"2026-11-12T09:{idx:02d}:00",
            })

        _write_chat_memory_docs(
            parent_folder,
            topics=[{"id": "tp_01", "created_at": "2026-11-12T09:01:00", "tasks": [synth_task], "cores": []}],
            fragments=p_frags,
            markup_by_turn={
                "1": {"u": {"entries": [{"weight": 1, "ranges": [[0, 20]]}]}},
                "8": {
                    "u": {"entries": [{"weight": 3, "ranges": [[0, 18]]}]},
                    "a": {"entries": [{"weight": 3, "link": "<", "ranges": [[0, 25]]}]},
                },
            },
        )
        _write_chat_memory_docs(
            main_folder,
            topics=[{"id": "tp_01", "created_at": "2026-11-12T10:01:00", "tasks": [synth_task], "cores": []}],
            fragments=[
                {
                    "id": "fr_01",
                    "topic": "tp_01",
                    "turns": [1],
                    "importance": 4,
                    "log": f"{secret_phrases[3]} child",
                    "tasks": [synth_task],
                    "tasks_explicit": True,
                    "cores": [],
                    "cores_explicit": True,
                    "accepted_at_ns": 6_000_000_050,
                    "created_at": "2026-11-12T10:01:00",
                }
            ],
            markup_by_turn={
                "1": {
                    "u": {"entries": [{"weight": 4, "ranges": [[0, 20]]}]},
                    "a": {"entries": [{"weight": 3, "ranges": [[0, 24]]}]},
                }
            },
        )

        memory_lineage.apply_inherit(
            data_root,
            self_agent_id=CHAT_MAIN,
            self_project=PROJ_HOME,
            specs=[(CHAT_PARENT, 8)],
            source="command",
        )

        bundle = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_MAIN,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=2400,
            explore=0.25,
            entry_mode="compact",
            exp_badge="[exp:synth_exp:mid]",
        )
        packed = mpe.pack_and_render_bundle(bundle)
        assert f"{CHAT_PARENT}/fr_01" not in packed["selected_fragments"], "W=1 at d=8 is collapsed at baseline H=6"

        read_id = "mr_synth_replay_exact"
        # Pass `bundle["target"]` (which carries `title=canary_agent_name` and `summary`) directly as `target=`
        # to prove `_sanitize_target_ids` strips human titles/names/summaries from `memory_reads.jsonl`!
        rec_res = mt.record_memory_read(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            read_id=read_id,
            target=bundle["target"],
            budget=2400,
            explore=0.25,
            entry_mode="compact",
            bundle=bundle,
            packed=packed,
        )
        assert rec_res["recorded"] is True

        # Verify recorded read metadata & strict BYTE-LEVEL zero-text / zero-text-hash proof on BOTH
        # decompressed `memory_replay/<read_id>.json.gz` AND `memory_reads.jsonl`!
        events = mt.read_telemetry_events(data_root, PROJ_HOME)
        assert events[0]["model_id"] == "synth-model-v2"
        assert events[0]["cli"] == "claude-code"
        assert events[0]["effort"] == "high"
        assert events[0]["role"] == "worker"
        assert "title" not in events[0]["target"] and "summary" not in events[0]["target"]

        gz_path = mt.replay_snapshot_path(data_root, PROJ_HOME, read_id)
        raw_snap_bytes = gzip.decompress(gz_path.read_bytes())
        snapshot = json.loads(raw_snap_bytes)
        assert isinstance(snapshot["header_tokens"], int)
        assert not {"header_text", "transfer", "transfer_sources"}.intersection(snapshot)
        raw_jsonl_bytes = mt.reads_log_path(data_root, PROJ_HOME).read_bytes()

        for canary in secret_phrases:
            canary_bytes = canary.encode("utf-8")
            canary_sha256 = hashlib.sha256(canary_bytes).hexdigest().encode("ascii")
            assert canary_bytes not in raw_snap_bytes, f"canary bytes leaked into replay snapshot: {canary}"
            assert canary_bytes not in raw_jsonl_bytes, f"canary bytes leaked into memory_reads.jsonl: {canary}"
            assert canary_sha256 not in raw_snap_bytes, f"SHA-256 of short text leaked into replay snapshot: {canary}"
            assert canary_sha256 not in raw_jsonl_bytes, f"SHA-256 of short text leaked into memory_reads.jsonl: {canary}"

        # Now mutate the world heavily AFTER `read`: close task, zero-out fragments, sever lineage, delete chat.md!
        op_client.patch(f"/api/tasks/{synth_task}", json={"actor": "operator", "status": "done"})
        memory_lineage.apply_inherit_off(
            data_root,
            self_agent_id=CHAT_MAIN,
            self_project=PROJ_HOME,
            target_parent=None,
        )
        _write_chat_memory_docs(parent_folder, topics=[], fragments=[])
        (parent_folder / "chat.md").unlink()
        (main_folder / "chat.md").unlink()
        memory_index.invalidate_chat(data_root)

        # Baseline Offline Replay MUST reproduce the EXACT addresses, levels, and `tokens_est`!
        rep_base = mt.replay_memory_read(data_root, project=PROJ_HOME, read_id=read_id)
        assert rep_base["status"] == "ok"
        assert rep_base["exact_match"] is True
        assert rep_base["tokens_est"] == packed["tokens_est"]
        assert rep_base["selected_fragments"] == packed["selected_fragments"]
        assert rep_base["selected_messages"] == packed["selected_messages"]
        assert [o["addr"] for o in rep_base["footer_offers"]] == [o["addr"] for o in packed["footer_offers"]]

        # Alternative `half_life_scale=5.0` (with roomy `budget=6000`) revives pre-threshold collapsed `CHAT_PARENT/fr_01`!
        rep_alt = mt.replay_memory_read(
            data_root,
            project=PROJ_HOME,
            read_id=read_id,
            override_params={"half_life_scale": 5.0, "budget": 6000, "explore": 0.0, "gamma": 0.6, "d_log": 2.5},
        )
        assert rep_alt["status"] == "ok"
        assert f"{CHAT_PARENT}/fr_01" in rep_alt["selected_fragments"]

        # Missing snapshot returns `replay_unavailable`.
        assert mt.replay_memory_read(data_root, project=PROJ_HOME, read_id="mr_nonexistent") == {
            "status": "replay_unavailable",
            "read_id": "mr_nonexistent",
        }


def test_delivery_ack_retry_dedup_expand_auto_bind_and_three_level_recall_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers `(delivery_key, read_id)` retry dedup, `expand` analytical `0..3` auto-binding & repeat dedup,
    3-level Recall (truncated quote != full Hit, empty Needed -> None), and post-window `bypass_severity 0/1/2`."""
    data_root = tmp_path / "metrics-root"
    data_root.mkdir()
    monkeypatch.setenv("SP_EXAMPLES", "0")
    _enable_memory(data_root)

    make_chat(data_root, PROJ_HOME, CHAT_MAIN, _make_turns(6, body_repeat=12))
    make_chat(data_root, PROJ_HOME, CHAT_PEER, _make_turns(2))
    main_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_MAIN)

    _write_chat_memory_docs(
        main_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:02:00", "tasks": [], "cores": []}],
        fragments=[
            {
                "id": "fr_01",
                "topic": "tp_01",
                "turns": [1],
                "importance": 4,
                "log": "Первый фрагмент с обрезанной цитатой и работой.",
                "tasks": [],
                "cores": [],
                "work": {"desc": "Описание работы", "where": ["backend/a.py"], "findings": ["Подробная находка " * 25]},
                "accepted_at_ns": 7_000_000_001,
                "created_at": "2026-11-12T10:01:00",
            },
            {
                "id": "fr_02",
                "topic": "tp_01",
                "turns": [2],
                "importance": 4,
                "log": "Второй фрагмент.",
                "tasks": [],
                "cores": [],
                "accepted_at_ns": 7_000_000_002,
                "created_at": "2026-11-12T10:02:00",
            },
        ],
        markup_by_turn={
            "1": {"a": {"entries": [{"weight": 3, "ranges": [[0, 22]]}]}},
            "2": {"u": {"entries": [{"weight": 4, "ranges": [[0, 5000]]}]}},  # auto-full!
        },
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app):
        store: ViewStore = app.state.store
        bundle = mpc.build_candidate_bundle(
            store,
            caller_chat=CHAT_MAIN,
            project=PROJ_HOME,
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=1600,
        )
        # Force deterministic known selection for exact 3-level Recall assertions:
        # - `fr_01`: log shown, `work_level=1` (`work.desc` shown, `work.full` NOT shown!), `1/a` shown at level 1 (truncated highlight!)
        # - `fr_02`: log shown, `2/u` shown at level 1 (`is_auto_full == True`, so full text WAS shown!)
        packed_custom = {
            "packet": "synthetic packet",
            "tokens_est": 900,
            "selected_fragments": {
                f"{CHAT_MAIN}/fr_01": {"log": True, "work_level": 1},
                f"{CHAT_MAIN}/fr_02": {"log": True, "work_level": 0},
            },
            "selected_messages": {
                f"{CHAT_MAIN}/1/a": 1,
                f"{CHAT_MAIN}/2/u": 1,
            },
            "collapsed_count": 0,
            "footer_offers": [
                {"chat_id": CHAT_MAIN, "addr": "1/u", "level": "quotes", "extra_tokens": 80, "call": 'chat_memory(expand=["1/u"])'},
            ],
            "bare_log_tokens": 0,
        }

        dk = ["sess_synth_1", "boundary_42"]
        # Attempt 1 (`hook_compact`) fails before delivery (no ack):
        mt.record_memory_read(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            read_id="mr_attempt_1_unacked",
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=1600,
            entry_mode="compact",
            source_tool="hook_compact",
            delivery_key=dk,
            turn=2,
            bundle=bundle,
            packed=packed_custom,
        )
        # Attempt 2 (`hook_compact`) succeeds and gets acked strictly for `(dk, mr_attempt_2_acked)`:
        mt.record_memory_read(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            read_id="mr_attempt_2_acked",
            target={"kind": "chat", "chat": CHAT_MAIN},
            budget=1600,
            entry_mode="compact",
            source_tool="hook_compact",
            delivery_key=dk,
            turn=2,
            bundle=bundle,
            packed=packed_custom,
        )
        assert mt.ack_memory_delivery(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            delivery_key=dk,
            read_id="mr_wrong_id",
        )["acked"] is False
        assert mt.ack_memory_delivery(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            delivery_key=dk,
            read_id="mr_attempt_2_acked",
        )["acked"] is True

        folded = mt.fold_project_reads(mt.read_telemetry_events(data_root, PROJ_HOME))
        assert folded["reads_by_id"]["mr_attempt_1_unacked"]["effective_delivery_status"] == "delivery_unknown"
        assert folded["reads_by_id"]["mr_attempt_2_acked"]["effective_delivery_status"] == "delivered"
        assert [r["read_id"] for r in folded["logical_delivered_reads"]] == ["mr_attempt_2_acked"]

        # Attempt 1 is excluded from Recall/metrics!
        assert mt.evaluate_read_metrics(
            data_root,
            project=PROJ_HOME,
            read_id="mr_attempt_1_unacked",
        )["status"] == "excluded_undelivered"

        # Empty Needed -> Recall fields are `None` ("N/A"), and incomplete Stop window -> `partial`!
        m_empty = mt.evaluate_read_metrics(
            data_root,
            project=PROJ_HOME,
            read_id="mr_attempt_2_acked",
            current_max_turn=3,
        )
        assert m_empty["parent_map_recall"] is None
        assert m_empty["addr_map_recall"] is None
        assert m_empty["target_depth_hit"] is None
        assert m_empty["window_observability"] == "partial"
        assert m_empty["bypass_severity"] == "partial"

        # Analytical `expand` auto-binding without `read_id` (within 0..3 turns) + repeat deduplication:
        exp1 = mt.record_memory_expand(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            requested_addrs=["1/a", "fr_01/work"],
            tokens_added=200,
            turn=2,  # turn_offset == 0!
        )
        assert exp1["read_id"] == "mr_attempt_2_acked" and exp1["turn_offset"] == 0
        assert exp1["tokens_added"] == 200

        # Duplicate expand of `1/a` adds 0 newly expanded addresses and 0 deduplicated tokens!
        exp_dup = mt.record_memory_expand(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            requested_addrs=["1/a"],
            tokens_added=120,
            turn=3,
        )
        assert exp_dup["read_id"] == "mr_attempt_2_acked"
        assert exp_dup["expanded_unique_addrs"] == []
        assert exp_dup["tokens_added"] == 0

        # Vacuum expand (5 addresses) on turn 4 (`turn_offset == 2`) + out-of-window expand on turn 7 (`turn_offset == 5 -> None`):
        mt.record_memory_expand(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            requested_addrs=["2/u", "1/u", "3/u", "3/a", "4/u"],
            tokens_added=500,
            turn=4,
        )
        exp_far = mt.record_memory_expand(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            requested_addrs=["5/u"],
            tokens_added=90,
            turn=7,
        )
        assert exp_far["read_id"] is None

        # Verify 3-level Recall on explicit `needed` = `["1/a" (truncated quote!), "2/u" (auto-full!), "fr_01/work" (work.desc!), "1/u" (footer menu!)]`:
        # - Parent Map Recall: all 4 belong to fr_01 / fr_02 whose logs are shown -> 4/4 = 1.0!
        # - Addr Map Recall: 1/a (shown quote), 2/u (shown auto-full), fr_01/work (shown work.desc), 1/u (footer menu) -> 4/4 = 1.0!
        # - Target Depth Hit: ONLY `2/u` (auto-full) was already at full depth; truncated `1/a`, `work.desc`, and menu `1/u` are MISSES -> 1/4 = 0.25!
        m_recall = mt.evaluate_read_metrics(
            data_root,
            project=PROJ_HOME,
            read_id="mr_attempt_2_acked",
            needed=["1/a", "2/u", "fr_01/work", "1/u"],
            current_max_turn=5,
        )
        assert m_recall["parent_map_recall"] == pytest.approx(1.0)
        assert m_recall["addr_map_recall"] == pytest.approx(1.0)
        assert m_recall["target_depth_hit"] == pytest.approx(0.25)
        assert m_recall["expand_calls"]["targeted_1_2"] == 2
        assert m_recall["expand_calls"]["vacuum_5_plus"] == 1
        # Stops for turns 2..5 haven't all arrived yet -> still `partial`!
        assert m_recall["window_observability"] == "partial"
        assert m_recall["bypass_severity"] == "partial"

        # Unsupported legacy bypass kinds (`task_story`, `task_thread_full`) and `#problem solved` are rejected!
        assert mt.record_memory_bypass(
            data_root, project=PROJ_HOME, caller_chat=CHAT_MAIN, event_kind="task_story", turn=2,
        )["recorded"] is False
        assert mt.record_memory_bypass(
            data_root, project=PROJ_HOME, caller_chat=CHAT_MAIN, event_kind="task_thread_full", turn=2,
        )["recorded"] is False
        assert mt.record_memory_bypass(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            event_kind="operator_problem",
            prompt_text="Всё починили #problem solved!",
            turn=2,
        )["recorded"] is False

        # Record Stops for turns 2, 3, 5 (missing turn 4 Stop!) -> 0 bypasses still stays `"partial"`, NEVER `0`!
        for st_turn in (2, 3, 5):
            mt.record_stop_observation(data_root, project=PROJ_HOME, caller_chat=CHAT_MAIN, turn=st_turn)
        m_missing_stop = mt.evaluate_read_metrics(
            data_root, project=PROJ_HOME, read_id="mr_attempt_2_acked", current_max_turn=5,
        )
        assert m_missing_stop["window_observability"] == "partial"
        assert m_missing_stop["bypass_severity"] == "partial"

        # Add missing Stop on turn 4 -> window `2..5` (`0..3`) is now `full` with `bypass_severity == 0`!
        mt.record_stop_observation(data_root, project=PROJ_HOME, caller_chat=CHAT_MAIN, turn=4)
        # Operator `#problem` is `ambiguity="high"` in its own category (does not inflate confirmed `bypass_severity`!).
        byp_prob = mt.record_memory_bypass(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            event_kind="operator_problem",
            prompt_text="Агент потерял контекст #problem",
            turn=3,
        )
        assert byp_prob["ambiguity"] == "high"
        m_sev0 = mt.evaluate_read_metrics(
            data_root, project=PROJ_HOME, read_id="mr_attempt_2_acked", current_max_turn=5,
        )
        assert m_sev0["window_observability"] == "full"
        assert m_sev0["bypass_severity"] == 0
        assert m_sev0["operator_problem_count"] == 1

        # Add 1 confirmed bypass at `turn_offset == 0` (turn 2, strictly after read!) -> `bypass_severity == 1`.
        mt.record_memory_bypass(
            data_root, project=PROJ_HOME, caller_chat=CHAT_MAIN, event_kind="mcp_search", target_ref="query", turn=2,
        )
        assert mt.evaluate_read_metrics(
            data_root, project=PROJ_HOME, read_id="mr_attempt_2_acked", current_max_turn=5,
        )["bypass_severity"] == 1

        # Add 2nd confirmed bypass via Stop hook raw foreign `chat.md` read on turn 5 (`turn_offset == 3`) -> `bypass_severity == 2`!
        mt.record_stop_observation(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            turn=5,
            raw_chat_md_targets=[f"projects/{PROJ_HOME}/chats/{CHAT_PEER}/chat.md"],
        )
        assert mt.evaluate_read_metrics(
            data_root, project=PROJ_HOME, read_id="mr_attempt_2_acked", current_max_turn=5,
        )["bypass_severity"] == 2


def test_online_experiment_sha256_max_chats_concurrency_immutability_freeze_and_priority(
    tmp_path: Path,
) -> None:
    """Verifies SHA-256 3-arm determinism, `max_chats` under 12 concurrent threads, 50 re-reads = 1 slot,
    config-change refusal on same `exp_id`, `freeze`, and `profile -> exp_arm -> explicit` field priority."""
    data_root = tmp_path / "exp-root"
    data_root.mkdir()

    exp_cfg = {
        "enabled": True,
        "freeze": False,
        "id": "exp_synth_focus_boost",
        "knob": "focus_boost",
        "arms": {"low": 0.5, "mid": 1.75, "high": 3.0},
        "max_chats": 4,
    }
    settings_doc = _enable_memory(data_root, experiment=exp_cfg)

    for idx in range(12):
        make_chat(data_root, PROJ_HOME, f"synth-exp-reader-{idx:02d}", _make_turns(1))

    # 1. Parallel assignment across 12 distinct chats with `max_chats = 4` -> strictly 4 enrolled, 8 `quota_exhausted`!
    barrier = threading.Barrier(12)
    results: dict[str, dict[str, Any]] = {}
    res_lock = threading.Lock()

    def _enroll(cid: str) -> None:
        barrier.wait()
        r = mt.resolve_experiment_arm(
            data_root,
            project=PROJ_HOME,
            caller_chat=cid,
            settings_doc=settings_doc,
        )
        with res_lock:
            results[cid] = r

    threads = [threading.Thread(target=_enroll, args=(f"synth-exp-reader-{i:02d}",)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    enrolled = [cid for cid, r in results.items() if r["active"]]
    exhausted = [cid for cid, r in results.items() if r["quota_exhausted"]]
    assert len(enrolled) == 4
    assert len(exhausted) == 8

    # 2. 50 re-reads of an enrolled chat keep the exact SHA-256 arm without consuming another slot!
    chosen_chat = enrolled[0]
    expected_arm = mt.deterministic_experiment_arm("exp_synth_focus_boost", chosen_chat)
    for _ in range(50):
        again = mt.resolve_experiment_arm(
            data_root,
            project=PROJ_HOME,
            caller_chat=chosen_chat,
            settings_doc=settings_doc,
        )
        assert again["active"] is True
        assert again["exp_arm"] == expected_arm

    # 3. `is_critical_task=True` or `freeze=True` returns `exp_arm=None, frozen=True`!
    crit = mt.resolve_experiment_arm(
        data_root,
        project=PROJ_HOME,
        caller_chat=chosen_chat,
        settings_doc=settings_doc,
        is_critical_task=True,
    )
    assert crit["active"] is False and crit["exp_arm"] is None and crit["frozen"] is True

    # 4. Per-field priority `profile -> exp_arm -> explicit` in `validate_memory_context_request`:
    # Explicit `focus.count=12` does NOT block `exp_arm` `focus_boost`, while explicit `focus.boost=4.0` overrides `exp_arm`!
    arm_res = results[chosen_chat]
    val_partial_explicit = mcp_memory_context.validate_memory_context_request(
        {"entry_mode": "compact", "focus": {"mode": "last", "count": 12}},
        default_caller_chat=chosen_chat,
        default_project=PROJ_HOME,
        settings_doc=settings_doc,
        exp_arm_overrides=arm_res["exp_arm_overrides"],
        is_hook_endpoint=True,
        url_agent_id=chosen_chat,
    )
    assert val_partial_explicit["focus"]["count"] == 12
    assert val_partial_explicit["focus"]["boost"] == pytest.approx(float(arm_res["arm_value"]))

    val_full_explicit = mcp_memory_context.validate_memory_context_request(
        {"entry_mode": "compact", "focus": {"mode": "last", "count": 12, "boost": 4.0}},
        default_caller_chat=chosen_chat,
        default_project=PROJ_HOME,
        settings_doc=settings_doc,
        exp_arm_overrides=arm_res["exp_arm_overrides"],
        is_hook_endpoint=True,
        url_agent_id=chosen_chat,
    )
    assert val_full_explicit["focus"]["boost"] == pytest.approx(4.0)

    # 5. Mutating `arms` under the SAME `exp_id` raises `ExperimentConfigError`!
    mutated_settings = _enable_memory(
        data_root,
        experiment={**exp_cfg, "arms": {"low": 0.1, "mid": 1.75, "high": 3.0}},
    )
    with pytest.raises(mt.ExperimentConfigError):
        mt.resolve_experiment_arm(
            data_root,
            project=PROJ_HOME,
            caller_chat=chosen_chat,
            settings_doc=mutated_settings,
        )


def test_doctor_memory_health_and_weight_calibration_hint_cooldown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `doctor_memory_health` thresholds (single-chat vs multi-chat `<1%` at `N>=50`, `Core` `>3500` / `>5250`
    + `budget=15000` missed `W>=4` share, `(model, cli, effort)` weight profile, tail `p90 > 15`, broken `#u(` syntax)
    and `check_weight_calibration_hint` default OFF + 15-turn cooldown."""
    data_root = tmp_path / "doctor-root"
    data_root.mkdir()
    monkeypatch.setenv("SP_EXAMPLES", "0")
    _enable_memory(data_root, weight_calibration_hints=False)

    # Create 60 single-chat tasks in one chat (`0` invalidations -> MUST NOT trigger `memory-invalidates-low`!).
    make_chat(data_root, PROJ_HOME, CHAT_MAIN, _make_turns(60))
    main_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_MAIN)
    tasks_rows = [
        {
            "id": f"tk_synth_solo_{i:03d}",
            "project": PROJ_HOME,
            "title": f"Solo {i}",
            "text": "",
            "status": "doing",
            "created_at": "2026-11-12T09:00:00",
            "updated_at": "2026-11-12T09:00:00",
        }
        for i in range(1, 61)
    ]
    tasks_rows.append({
        "id": "tk_synth_shared_multi",
        "project": PROJ_HOME,
        "title": "Shared multi-chat task",
        "text": "",
        "status": "doing",
        "created_at": "2026-11-12T09:00:00",
        "updated_at": "2026-11-12T09:00:00",
    })
    with (data_root / "tasks.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["id", "project", "title", "text", "status", "created_at", "updated_at"])
        writer.writeheader()
        writer.writerows(tasks_rows)

    _write_chat_memory_docs(
        main_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T10:01:00", "tasks": [], "cores": []}],
        fragments=[
            {
                "id": f"fr_{i:02d}",
                "topic": "tp_01",
                "turns": [i],
                "importance": 2,
                "log": f"Одиночная задача {i}.",
                "tasks": [f"tk_synth_solo_{i:03d}"],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "accepted_at_ns": 8_000_000_000 + i,
                "created_at": "2026-11-12T10:01:00",
            }
            for i in range(1, 61)
        ],
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        op_client.cookies.set(*operator_cookie(app))
        store: ViewStore = app.state.store

        # Check 1: 60 single-chat tasks with 0 invalidations -> 0 `memory-invalidates-low` issues!
        rep_solo = mt.doctor_memory_health(store)
        assert rep_solo["metrics"]["invalidates"]["multi_chat_window_n"] == 0
        assert not any(i["kind"] == "memory-invalidates-low" for i in rep_solo["issues"])

        # Now build 5 chats (`>= 5` chats, `22` turns each = `110 >= 100` marked turns!) sharing `(synth-m, codex, high)`,
        # all contributing eternal W>=4 logs to `core_overfull` + multi-chat `tk_synth_shared_multi` with 0 invalidations,
        # heavy `w=4` spam (`w4_share > 0.25`), an unfragmented tail > 15 turns, and 1 broken `#u(bad_syntax)` line!
        core_over = corelib.create(
            store,
            {"project": PROJ_HOME, "name": "Overfull core", "type": "internals", "text": "Core", "actor": "operator"},
        )["core"]["id"]
        corelib.link(store, core_over, {"kind": "task", "target": "tk_synth_shared_multi", "actor": "operator"})

        heavy_log = "Вечный важный архитектурный лог ядра для проверки переполнения бюджета. " * 14
        for c_idx in range(1, 6):
            cid = f"synth-calib-chat-{c_idx}"
            turns = _make_turns(40, prefix=f"Calib{c_idx}")
            # Inject 1 broken `#u(broken` line into turn 1's agent reply!
            turns[0] = (turns[0][0], turns[0][1], turns[0][2] + "\n#u(broken_unclosed_tag\n")
            make_chat(data_root, PROJ_HOME, cid, turns)
            cfolder = chatstore.folder(data_root, PROJ_HOME, cid)
            chatmarkup_core.atomic_write_json(
                cfolder / "meta.json",
                {"project": PROJ_HOME, "model": "synth-calib-model", "tool": "codex", "effort": "high"},
            )
            c_frags = [
                {
                    "id": f"fr_{t_i:02d}",
                    "topic": "tp_01",
                    "turns": [t_i],
                    "importance": 4,
                    "log": f"{heavy_log} ({cid}/{t_i})",
                    "tasks": ["tk_synth_shared_multi"],
                    "tasks_explicit": True,
                    "cores": [],
                    "cores_explicit": True,
                    "accepted_at_ns": 9_000_000_000 + (c_idx * 100) + t_i,
                    "created_at": "2026-11-12T10:05:00",
                }
                for t_i in range(1, 13)  # 5 * 12 = 60 multi-chat fragments, leaving 28 unfragmented tail turns (> 15)!
            ]
            c_markup = {
                str(t_i): {
                    "u": {"entries": [{"weight": 4, "ranges": [[0, 20]]}]},
                    "a": (
                        {"reviewed_empty": True, "entries": []}
                        if t_i % 5 == 0
                        else {"entries": [{"weight": 4, "ranges": [[0, 20]]}]}
                    ),
                }
                for t_i in range(1, 23)  # 5 * 22 = 110 marked turns!
            }
            _write_chat_memory_docs(
                cfolder,
                topics=[{"id": "tp_01", "created_at": "2026-11-12T10:05:00", "tasks": ["tk_synth_shared_multi"], "cores": []}],
                fragments=c_frags,
                markup_by_turn=c_markup,
            )

        rep_full = mt.doctor_memory_health(store, now_ts=9.0)
        kinds = {i["kind"]: i["severity"] for i in rep_full["issues"]}
        assert kinds.get("memory-invalidates-low") == "warning"
        assert kinds.get("memory-core-overfull") == "error"
        assert kinds.get("memory-weight-calibration") == "warning"
        assert kinds.get("memory-unfragmented-tail-high") == "warning"

        core_metric = rep_full["metrics"]["cores"][core_over]
        assert core_metric["eternal_log_tokens"] > mt.DOCTOR_CORE_ERROR_TOKENS_LIMIT
        assert core_metric["important_w4_n"] == 60
        assert 0.0 <= core_metric["missed_w4_share"] <= 1.0

        syn_metric = rep_full["metrics"]["tail_and_syntax"]["syntax_by_model"]["synth-calib-model"]
        assert syn_metric["broken_lines"] == 5 and syn_metric["broken_pct"] == pytest.approx(100.0)

        # Calibration hint toggle: OFF by default -> None; ON -> fires once, then 15-turn cooldown suppresses until +15!
        target_calib_chat = "synth-calib-chat-1"
        assert mt.check_weight_calibration_hint(
            data_root, project=PROJ_HOME, agent_id=target_calib_chat, current_turn=25,
        ) is None

        _enable_memory(data_root, weight_calibration_hints=True)
        from backend import msgledger

        calib_dir = chatstore.folder(data_root, PROJ_HOME, target_calib_chat)
        (calib_dir / msgledger.STOP_TOKEN_FILE).write_text('{"token":"synth-stop"}', encoding="utf-8")
        before_hint = _disk_snapshot(calib_dir)
        with monkeypatch.context() as mp:
            calls = []
            collect = mt._collect_weight_profiles_and_syntax

            def counted(root):
                calls.append(root)
                return collect(root)

            mp.setattr(mt, "_collect_weight_profiles_and_syntax", counted)
            for turn in (24, 25):
                ack = op_client.post(
                    f"/api/chats/{target_calib_chat}/memory/ack",
                    headers={msgledger.STOP_PROOF_HEADER: msgledger.stop_proof(data_root, "synth-stop")},
                    json={"agent_id": target_calib_chat, "project": PROJ_HOME, "kind": "stop_observed", "turn": turn},
                )
                assert ack.status_code == 200, ack.text
                assert "[SP Memory]" in ack.json()["calibration_hint"]
            assert calls == [data_root]
        assert _disk_snapshot(calib_dir) == before_hint
        hint_1 = mt.check_weight_calibration_hint(
            data_root, project=PROJ_HOME, agent_id=target_calib_chat, current_turn=25,
        )
        assert hint_1 is not None and "[SP Memory]" in hint_1
        assert mt.check_weight_calibration_hint(
            data_root, project=PROJ_HOME, agent_id=target_calib_chat, current_turn=35,
        ) is None, "must stay silent inside 15-turn cooldown"
        hint_2 = mt.check_weight_calibration_hint(
            data_root, project=PROJ_HOME, agent_id=target_calib_chat, current_turn=40,
        )
        assert hint_2 is not None


def test_corrupt_replay_gz_malformed_reads_jsonl_and_online_hl_dlog_experiments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression coverage for P16/P17/online-bundle overrides:
    - Truncated `.json.gz` (`EOFError`) and non-dict/scalar snapshot fields return `replay_unavailable` cleanly.
    - Malformed `memory_reads.jsonl` fields do not crash `evaluate_read_metrics` or `record_memory_expand`.
    - `NaN` / negative / out-of-range experiment arms raise `ExperimentConfigError` without creating files.
    - Online `half_life_scale` experiment via `chatmemory.assemble_memory_context` revives aged fragments and replays identically.
    """
    import json
    data_root = tmp_path / "hardening-root"
    data_root.mkdir()
    monkeypatch.setenv("SP_EXAMPLES", "0")
    _enable_memory(data_root)

    make_chat(data_root, PROJ_HOME, CHAT_MAIN, _make_turns(10))
    main_folder = chatstore.folder(data_root, PROJ_HOME, CHAT_MAIN)
    frags = [
        {
            "id": f"fr_{i:02d}",
            "topic": "tp_01",
            "turns": [i],
            "importance": 1 if i == 1 else 3,
            "log": f"Синтетический лог устойчивости {i}",
            "tasks": [],
            "tasks_explicit": True,
            "cores": [],
            "cores_explicit": True,
            "accepted_at_ns": 8_000_000_000 + i,
            "created_at": f"2026-11-12T11:{i:02d}:00",
        }
        for i in range(1, 10)
    ]
    _write_chat_memory_docs(
        main_folder,
        topics=[{"id": "tp_01", "created_at": "2026-11-12T11:01:00", "tasks": [], "cores": []}],
        fragments=frags,
    )

    # 1. Invalid experiment arms (NaN, negative half_life_scale, budget < 1500) fail closed with 0 files created!
    for bad_knob, bad_val in (("half_life_scale", -1.0), ("gamma", float("nan")), ("budget", 200)):
        with pytest.raises(mt.ExperimentConfigError):
            mt.resolve_experiment_arm(
                data_root,
                project=PROJ_HOME,
                caller_chat=CHAT_MAIN,
                settings_doc={
                    "memory": {
                        "enabled": True,
                        "experiment": {
                            "enabled": True,
                            "id": "exp_bad",
                            "knob": bad_knob,
                            "arms": {"low": bad_val, "mid": 1.0, "high": 2.0},
                        },
                    }
                },
            )
    assert not mt.experiment_state_path(data_root, PROJ_HOME).exists()

    # 2. Online half_life_scale=6.0 experiment revives aged W=1 fr_01 (d=8) and replays identically!
    chatmarkup_core.atomic_write_json(
        data_root / "settings.json",
        {
            "memory": {
                "enabled": True,
                "experiment": {
                    "enabled": True,
                    "id": "exp_hl_online",
                    "knob": "half_life_scale",
                    "arms": {"low": 6.0, "mid": 6.0, "high": 6.0},
                    "max_chats": 5,
                },
            }
        },
    )
    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as client:
        store = app.state.store
        env_out = chatmemory.assemble_memory_context(
            store,
            CHAT_MAIN,
            {"actor": "operator", "target": {"kind": "chat"}, "budget": 4000, "explore": 0.0},
        )
        assert "[exp:exp_hl_online:" in env_out["packet"]
        assert "Синтетический лог устойчивости 1" in env_out["packet"]
        rid_exp = env_out["read_id"]

        rep_exp = mt.replay_memory_read(data_root, project=PROJ_HOME, read_id=rid_exp)
        assert rep_exp["status"] == "ok" and rep_exp["exact_match"] is True
        assert f"{CHAT_MAIN}/fr_01" in rep_exp["selected_fragments"]

        # Partial budget override on an arm with half_life_scale=6.0 preserves eff_snap half_life_scale=6.0!
        rep_partial = mt.replay_memory_read(
            data_root,
            project=PROJ_HOME,
            read_id=rid_exp,
            override_params={"budget": 4200, "explore": 0.0},
        )
        assert rep_partial["status"] == "ok"
        assert f"{CHAT_MAIN}/fr_01" in rep_partial["selected_fragments"]

        # 3. Truncated .json.gz (EOFError) and non-dict / scalar-collection .json.gz return replay_unavailable!
        gz_file = mt.replay_snapshot_path(data_root, PROJ_HOME, rid_exp)
        valid_gz = gz_file.read_bytes()
        gz_file.write_bytes(valid_gz[:12])
        assert mt.replay_memory_read(data_root, project=PROJ_HOME, read_id=rid_exp)["status"] == "replay_unavailable"

        with gzip.open(gz_file, "wt", encoding="utf-8") as fh:
            json.dump([1, 2, 3], fh)
        assert mt.replay_memory_read(data_root, project=PROJ_HOME, read_id=rid_exp)["status"] == "replay_unavailable"

        with gzip.open(gz_file, "wt", encoding="utf-8") as fh:
            json.dump({"budget": 2500, "tail_items": 42, "messages": "bad"}, fh)
        assert mt.replay_memory_read(data_root, project=PROJ_HOME, read_id=rid_exp)["status"] == "replay_unavailable"

        # 4. Malformed line in memory_reads.jsonl does not crash evaluate_read_metrics or record_memory_expand!
        with mt.reads_log_path(data_root, PROJ_HOME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "kind": "expand",
                "caller_chat": CHAT_MAIN,
                "read_id": rid_exp,
                "turn": "bad_turn",
                "requested_addrs": 42,
                "expanded_unique_addrs": True,
            }) + "\n")
        metrics_res = mt.evaluate_read_metrics(data_root, project=PROJ_HOME, read_id=rid_exp)
        assert metrics_res["status"] == "ok"
        exp_res = mt.record_memory_expand(
            data_root,
            project=PROJ_HOME,
            caller_chat=CHAT_MAIN,
            target_chat=CHAT_MAIN,
            requested_addrs=["1/u"],
            expanded_unique_addrs=["1/u"],
            read_id=rid_exp,
            turn=10,
            tokens_added=25,
        )
        assert exp_res["recorded"] is True
        _ = client


def test_settings_only_experiment_defaults_and_disabled_telemetry(tmp_path: Path) -> None:
    from backend import app_settings

    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(2))
    _enable_memory(tmp_path)
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app) as client:
        client.cookies.set(*operator_cookie(app))
        response = client.post("/api/settings", json={"values": {"memory.experiment.enabled": True}})
        assert response.status_code == 200, response.text
        ctx = chatmemory.assemble_memory_context(
            app.state.store, CHAT_MAIN, {"actor": "operator", "target": {"kind": "chat"}, "budget": 2500},
        )
        assert "[exp:exp_focus_2612:" in ctx["packet"]
        state = mt.experiment_state_path(tmp_path, PROJ_HOME)
        rec = json.loads(state.read_text(encoding="utf-8"))["experiments"]["exp_focus_2612"]
        assert rec["knob"] == "focus_boost"
        assert rec["arms"] == {"low": 0, "mid": 1.5, "high": 3}
        for invalid in (True, [1], "malformed"):
            rec["config_hash"] = invalid
            state.write_text(json.dumps({"experiments": {"exp_focus_2612": rec}}), encoding="utf-8")
            before = _disk_snapshot(tmp_path)
            with pytest.raises(chatmemory.ChatMemoryRefused) as err:
                chatmemory.assemble_memory_context(
                    app.state.store, CHAT_MAIN, {"actor": "operator", "target": {"kind": "chat"}, "budget": 2500},
                )
            assert err.value.status_code == 409
            assert _disk_snapshot(tmp_path) == before
        state.write_text("{broken", encoding="utf-8")
        before = _disk_snapshot(tmp_path)
        with pytest.raises(chatmemory.ChatMemoryRefused) as err:
            chatmemory.assemble_memory_context(
                app.state.store, CHAT_MAIN, {"actor": "operator", "target": {"kind": "chat"}, "budget": 2500},
            )
        assert err.value.status_code == 409
        assert _disk_snapshot(tmp_path) == before

        for switches in (
            {},
            {"telemetry.enabled": False},
            {"telemetry": {"enabled": False}},
            {"telemetry.enabled": "false"},
        ):
            chatmarkup_core.atomic_write_json(tmp_path / "settings.json", {
                **({} if switches else {"memory.telemetry.enabled": "false"}),
                "memory": {"enabled": True, "experiment": {"enabled": True}, **switches},
            })
            before = _disk_snapshot(tmp_path)
            assert not app_settings.load(tmp_path)["memory.telemetry.enabled"]
            result = chatmemory.assemble_memory_context(
                app.state.store, CHAT_MAIN, {"actor": "operator", "target": {"kind": "chat"}, "budget": 2500},
            )
            assert "[exp:" not in result["packet"]
            assert _disk_snapshot(tmp_path) == before
        app_settings.save(tmp_path, {"memory.telemetry.enabled": True})
        assert app_settings.load(tmp_path)["memory.telemetry.enabled"] is True
        assert "telemetry.enabled" not in json.loads((tmp_path / "settings.json").read_text())["memory"]


def test_experiment_switches_never_coerce_strings_or_write_if_disabled(tmp_path: Path) -> None:
    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    for memory in (
        {"experiment": {"enabled": "false"}},
        {"experiment.enabled": True, "telemetry.enabled": False},
        {"experiment": {"enabled": True, "freeze": True}},
        {"experiment": {"enabled": True, "freeze": "true"}},
        {"experiment": {"enabled": True}, "telemetry": False},
    ):
        chatmarkup_core.atomic_write_json(tmp_path / "settings.json", {"memory": {"enabled": True, **memory}})
        assert not mt.resolve_experiment_arm(tmp_path, project=PROJ_HOME, caller_chat=CHAT_MAIN)["active"]
        assert not mt.project_memory_dir(tmp_path, PROJ_HOME).exists()
    _enable_memory(tmp_path, experiment={"enabled": True, "freeze": "false"})
    result = mt.resolve_experiment_arm(tmp_path, project=PROJ_HOME, caller_chat=CHAT_MAIN)
    assert result["frozen"] and not result["active"]
    with pytest.raises(mt.ExperimentConfigError):
        mt._validate_experiment_arm_value("focus_boost", "low", 10**400)


def test_incremental_delivery_index_and_log_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    _enable_memory(tmp_path, replay_snapshots=False)
    scope: dict[str, Any] = {"project": PROJ_HOME, "caller_chat": CHAT_MAIN}
    log_path = mt.reads_log_path(tmp_path, PROJ_HOME)
    assert mt.record_memory_read(
        tmp_path, **scope, read_id="mr_first", target={"kind": "chat", "chat": CHAT_MAIN}, budget=2000,
        turn=1, source_tool="hook_compact", delivery_key="delivery",
    )["recorded"]
    monkeypatch.setattr(mt, "read_telemetry_events", lambda *_: pytest.fail("full telemetry scan on append"))
    monkeypatch.setattr(mt, "fold_project_reads", lambda *_: pytest.fail("full telemetry fold on append"))
    assert mt.ack_memory_delivery(tmp_path, **scope, delivery_key="delivery", read_id="mr_first")["acked"]
    first = mt.record_memory_expand(tmp_path, **scope, turn=2, requested_addrs=["1/u"], tokens_added=10)
    assert first["read_id"] == "mr_first"
    assert mt.record_stop_observation(tmp_path, **scope, turn=3)["recorded"]
    index = mt._delivery_index(log_path)
    offset = index.offset
    assert offset > 0
    assert mt.record_memory_bypass(tmp_path, **scope, turn=4, event_kind="mcp_search")["read_id"] == "mr_first"
    assert index.offset > offset
    assert mt.record_memory_bypass(tmp_path, **scope, turn=5, event_kind="mcp_search")["read_id"] is None

    rows = [json.dumps({"kind": "stop", "turn": i}) + "\n" for i in range(100)]
    replacement = tmp_path / "new.jsonl"
    replacement.write_bytes("".join(rows).encode())
    replacement.replace(log_path)
    assert mt._sync_index(log_path).link(CHAT_MAIN, 2) == (None, None)


def test_retention_settings_take_effect_on_next_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import app_settings

    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    _enable_memory(tmp_path)
    now = 1_800_000_000.0
    scope: dict[str, Any] = {"project": PROJ_HOME, "caller_chat": CHAT_MAIN}
    assert mt.record_memory_read(
        tmp_path, **scope, read_id="mr_expired", target={"kind": "chat", "chat": CHAT_MAIN},
        budget=2000, bundle={}, packed={}, now_ts=now - 3 * mt.SECONDS_PER_DAY_S,
    )["recorded"]
    snapshot = mt.replay_snapshot_path(tmp_path, PROJ_HOME, "mr_expired")
    assert snapshot.is_file()
    app_settings.save(tmp_path, {"memory.telemetry.reads_retention_days": 1, "memory.telemetry.replay_retention_days": 1})
    from contextlib import nullcontext

    with monkeypatch.context() as mp:
        mp.setattr(mt, "_project_lock", lambda folder: nullcontext(False))
        assert not mt.record_stop_observation(tmp_path, **scope, turn=2, now_ts=now)["recorded"]
        assert snapshot.exists()
    assert mt.record_stop_observation(tmp_path, **scope, turn=2, now_ts=now)["recorded"]
    assert not snapshot.exists()
    assert [row["kind"] for row in mt.read_telemetry_events(tmp_path, PROJ_HOME)] == ["stop"]


def test_telemetry_does_not_restore_a_removed_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    _enable_memory(tmp_path, experiment={"enabled": True})
    project_dir = mt.project_memory_dir(tmp_path, PROJ_HOME).parent
    original = mt.hookshared.locked

    from contextlib import contextmanager

    @contextmanager
    def remove_while_waiting(path, **kwargs):
        if path.name != mt.TELEMETRY_LOCK_STEM:
            with original(path, **kwargs) as held:
                yield held
            return
        # The project disappears between mkdir and the lock being granted.
        project_dir.rename(tmp_path / "removed")
        yield True

    monkeypatch.setattr(mt.hookshared, "locked", remove_while_waiting)
    assert not mt.record_stop_observation(tmp_path, project=PROJ_HOME, caller_chat=CHAT_MAIN, turn=1)["recorded"]
    assert not project_dir.exists()
    assert not mt.resolve_experiment_arm(tmp_path, project=PROJ_HOME, caller_chat=CHAT_MAIN)["active"]
    assert not project_dir.exists()



def test_runtime_metadata_bounds_jsonl_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    folder = chatstore.folder(tmp_path, PROJ_HOME, CHAT_MAIN)
    monkeypatch.setattr(mt, "RUNTIME_TAIL_BYTES", 128)
    for filename in ("usage.jsonl", "turns.jsonl"):
        (folder / filename).write_bytes(
            b'{"turn":9999,"model":"old"}\n' + b'{"turn":41}\n' * 1000 + b'{"turn":42,"model":"current"}\n'
        )
    profile = mt.extract_chat_runtime_metadata(tmp_path, PROJ_HOME, CHAT_MAIN)
    assert profile["latest_turn"] == 42
    assert profile["model_id"] == "current"


def test_partial_experiment_warns_and_keeps_memory_available(tmp_path: Path) -> None:
    from backend import app_settings

    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(2))
    _enable_memory(tmp_path)
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app) as client:
        client.cookies.set(*operator_cookie(app))
        for partial in (
            {"id": "exp_sample"}, {"knob": "gamma"}, {"arms": {"low": 0, "mid": 1}}, {"max_chats": 0},
        ):
            _enable_memory(tmp_path, experiment={"enabled": True, **partial})
            result = chatmemory.assemble_memory_context(
                app.state.store, CHAT_MAIN, {"actor": "operator", "target": {"kind": "chat"}, "budget": 2500},
            )
            assert "[exp:" not in result["packet"]
            assert not mt.experiment_state_path(tmp_path, PROJ_HOME).exists()
            health = mt.doctor_memory_health(app.state.store)
            assert any(i["kind"] == "memory_experiment" and i["severity"] == "warning" for i in health["issues"])
            with pytest.raises(ValueError):
                app_settings.save(tmp_path, {"memory.experiment.enabled": True})
        _enable_memory(tmp_path, experiment={"enabled": True, "max_chats": "12"})
        assert app_settings.load(tmp_path)["memory.experiment.max_chats"] == 12
        assert mt.resolve_experiment_arm(tmp_path, project=PROJ_HOME, caller_chat=CHAT_MAIN)["active"]


def test_maintenance_failure_preserves_append_and_backs_off(tmp_path: Path, monkeypatch) -> None:
    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    _enable_memory(tmp_path)
    path = mt.reads_log_path(tmp_path, PROJ_HOME)
    path.parent.mkdir(exist_ok=True)
    mt._append_jsonl_locked(path, {"kind": "stop", "turn": 0, "ts_epoch": 1})
    attempts = []

    def deny_replace(src, dest):
        attempts.append(dest)
        raise PermissionError("busy reader")

    monkeypatch.setattr(mt.hookshared, "replace_file", deny_replace)
    for turn in (1, 2):
        assert mt.record_stop_observation(tmp_path, project=PROJ_HOME, caller_chat=CHAT_MAIN, turn=turn)["recorded"]
    assert attempts == [path]
    assert len(path.read_bytes().splitlines()) == 3


def test_replay_symlink_is_never_pruned_or_written(tmp_path: Path) -> None:
    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    _enable_memory(tmp_path)
    outside = tmp_path / "other"
    outside.mkdir()
    marker = outside / "foreign.json.gz"
    marker.write_bytes(b"other")
    replay = mt.project_memory_dir(tmp_path, PROJ_HOME) / mt.REPLAY_DIRNAME
    replay.parent.mkdir(exist_ok=True)
    try:
        replay.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    mt.prune_telemetry_retention(tmp_path, PROJ_HOME, now_ts=marker.stat().st_mtime + 1000 * 86400)
    mt.record_memory_read(
        tmp_path, project=PROJ_HOME, caller_chat=CHAT_MAIN, read_id="mr_sample",
        target={"kind": "chat", "chat": CHAT_MAIN}, budget=2000, bundle={}, packed={},
    )
    assert list(outside.iterdir()) == [marker]
    assert marker.read_bytes() == b"other"


def test_replay_retention_skips_linked_file(tmp_path: Path) -> None:
    _enable_memory(tmp_path)
    replay = mt.project_memory_dir(tmp_path, PROJ_HOME) / mt.REPLAY_DIRNAME
    replay.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_bytes(b"data")
    link = replay / "sample.json.gz"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("file symlinks unavailable")
    mt.prune_telemetry_retention(tmp_path, PROJ_HOME, now_ts=outside.stat().st_mtime + 1000 * 86400)
    assert link.is_symlink() and outside.read_bytes() == b"data"


def test_gamma_uses_same_packer_for_online_and_replay(tmp_path: Path, monkeypatch) -> None:
    make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(2))
    _enable_memory(tmp_path, experiment={
        "enabled": True, "id": "exp_sample", "knob": "gamma", "arms": {"low": 0.7, "mid": 0.7, "high": 0.7},
    })
    pack = mpe.pack_and_render_bundle
    calls = []

    def tracked(bundle, **kwargs):
        calls.append(kwargs.get("gamma"))
        return pack(bundle, **kwargs)

    monkeypatch.setattr(mpe, "pack_and_render_bundle", tracked)
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app):
        result = chatmemory.assemble_memory_context(
            app.state.store, CHAT_MAIN, {"actor": "operator", "target": {"kind": "chat"}, "budget": 2500},
        )
        read_id = result["read_id"]
        assert mt.replay_memory_read(tmp_path, project=PROJ_HOME, read_id=read_id)["exact_match"]
        mt.replay_memory_read(tmp_path, project=PROJ_HOME, read_id=read_id, override_params={"gamma": 0.2})
        assert calls == [0.7, 0.7, 0.2]


@pytest.mark.parametrize("live_count", [1, 500])
def test_retention_does_not_decode_live_history(tmp_path: Path, monkeypatch, live_count: int) -> None:
    _enable_memory(tmp_path)
    now = 1_800_000_000
    cutoff = now - 365 * mt.SECONDS_PER_DAY_S
    replay = mt.project_memory_dir(tmp_path, PROJ_HOME) / mt.REPLAY_DIRNAME
    replay.mkdir(parents=True)
    snapshot = gzip.compress(json.dumps({"ts_epoch": now}).encode())
    for index in range(live_count):
        file = replay / f"recent_{index}.json.gz"
        file.write_bytes(snapshot)
        os.utime(file, (now, now))

    log = mt.reads_log_path(tmp_path, PROJ_HOME)
    expired = json.dumps({"ts_epoch": cutoff - 1}).encode() + b"\n"
    live = json.dumps({"ts_epoch": cutoff}).encode() + b"\n"
    log.write_bytes(expired + live * live_count)
    inspected = []
    parse = mt._row_timestamp

    def counted(line):
        inspected.append(line)
        return parse(line)

    monkeypatch.setattr(mt, "_row_timestamp", counted)
    monkeypatch.setattr(gzip, "open", lambda *args, **kwargs: pytest.fail("opened a live snapshot"))
    assert mt.prune_telemetry_retention(tmp_path, PROJ_HOME, now_ts=now)["removed_events"] == 1
    assert inspected == [expired, live]
    assert log.read_bytes() == live * live_count
    inspected.clear()
    assert mt.prune_telemetry_retention(tmp_path, PROJ_HOME, now_ts=now)["removed_events"] == 0
    assert inspected == [live]
    assert len(list(replay.iterdir())) == live_count


def test_busy_snapshot_does_not_block_retention_of_other_data(tmp_path: Path, monkeypatch) -> None:
    _enable_memory(tmp_path)
    folder = mt.project_memory_dir(tmp_path, PROJ_HOME)
    replay = folder / mt.REPLAY_DIRNAME
    replay.mkdir(parents=True)
    busy = replay / "busy.json.gz"
    other = replay / "other.json.gz"
    for snapshot in (busy, other):
        snapshot.write_bytes(gzip.compress(b'{"ts_epoch":1}'))
        os.utime(snapshot, (1, 1))
    log = mt.reads_log_path(tmp_path, PROJ_HOME)
    log.write_bytes(b'{"ts_epoch":1}\n')
    unlink = Path.unlink

    def deny_busy(path, *args, **kwargs):
        if path == busy:
            raise PermissionError("busy snapshot")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_busy)
    result = mt.prune_telemetry_retention(tmp_path, PROJ_HOME, now_ts=1_800_000_000)
    assert result == {"removed_snapshots": 1, "removed_events": 1}
    assert busy.is_file() and not other.exists() and not log.read_bytes()
    assert not mt._maintenance_ready(folder)
    assert folder not in mt._last_sweep


@pytest.mark.parametrize("position", [0, 1])
def test_clock_jump_cannot_stop_ledger_retention(tmp_path: Path, monkeypatch, position: int) -> None:
    _enable_memory(tmp_path, reads_retention_days=1)
    now = 1_800_000_000
    stamps = [now - days * 86400 for days in (4, 3, 2)]
    stamps.insert(position, 2_100_000_000)
    log = mt.reads_log_path(tmp_path, PROJ_HOME)
    log.parent.mkdir(parents=True)

    def row(ts):
        return json.dumps({"ts_epoch": ts}).encode() + b"\r\n"

    malformed = b"{unreadable\r\n"
    live = row(now - 1) + row(now) * 500 + b'{"incomplete"'
    log.write_bytes(row(stamps[0]) + malformed + b"".join(map(row, stamps[1:])) + live)
    inspected = []
    parse = mt._row_timestamp

    def counted(line):
        inspected.append(line)
        return parse(line)

    monkeypatch.setattr(mt, "_row_timestamp", counted)
    result = mt.prune_telemetry_retention(tmp_path, PROJ_HOME, now_ts=now)
    assert result["removed_events"] == 3
    assert len(inspected) == 6 and inspected[-1] == row(now - 1)
    future = row(2_100_000_000)
    prefix = future + malformed if position == 0 else malformed + future
    assert log.read_bytes() == prefix + live


def test_snapshot_clock_jump_checks_event_time_only_outside_window(tmp_path: Path, monkeypatch) -> None:
    _enable_memory(tmp_path, replay_retention_days=1)
    now = 1_800_000_000
    old = now - 2 * 86400
    future = 2_100_000_000
    latest = now + mt.RETENTION_CLOCK_SKEW_S
    folder = mt.project_memory_dir(tmp_path, PROJ_HOME) / mt.REPLAY_DIRNAME
    folder.mkdir(parents=True)
    for name, mtime, stamp in (
        ("future", future, future), ("expired", future, old), ("valid", future, now),
        ("restored", old, now), ("slack", latest, latest), ("outside", latest + 1, latest + 1),
    ):
        path = folder / (name + ".json.gz")
        path.write_bytes(gzip.compress(json.dumps({"ts_epoch": stamp}).encode()))
        os.utime(path, (mtime, mtime))

    corrupt = folder / "undated.json.gz"
    corrupt.write_bytes(gzip.compress(b"{}")[:10] + b"\xff" * 16)
    os.utime(corrupt, (future, future))
    opened = []
    original = gzip.open

    def tracked(path, *args, **kwargs):
        opened.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(gzip, "open", tracked)
    result = mt.prune_telemetry_retention(tmp_path, PROJ_HOME, now_ts=now)
    assert result["removed_snapshots"] == 1
    assert "slack.json.gz" not in opened
    assert {p.name for p in folder.iterdir()} == {
        "valid.json.gz", "restored.json.gz", "slack.json.gz", "undated.json.gz", "future.json.gz", "outside.json.gz",
    }


def _seed_doctor_chat(root: Path, aid: str, count: int) -> None:
    make_chat(root, PROJ_HOME, aid, _make_turns(max(1, count)))
    _write_chat_memory_docs(
        chatstore.folder(root, PROJ_HOME, aid),
        topics=[{"id": "tp_01", "tasks": ["tk_synth_health"], "cores": []}],
        fragments=[{
            "id": f"fr_{n:02d}", "topic": "tp_01", "turns": [n], "importance": 3,
            "log": f"Sample {n}", "tasks": ["tk_synth_health"], "tasks_explicit": True,
            "accepted_at_ns": n, "created_at": "2026-11-12T10:05:00",
        } for n in range(1, count + 1)],
    )


def test_disabled_doctor_never_discovers_chats(tmp_path: Path, monkeypatch) -> None:
    from backend import doctorlib

    _seed_doctor_chat(tmp_path, CHAT_MAIN, 3)
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app):
        store = app.state.store
        for warm in (False, True):
            if warm:
                assert memory_index.get_memory_index(tmp_path).by_chat
            for doc in ({}, {"memory": {"enabled": False}}, {"memory": {"enabled": "bad"}}):
                chatmarkup_core.atomic_write_json(tmp_path / "settings.json", doc)
                with monkeypatch.context() as mp:
                    def unexpected(*args, **kwargs):
                        pytest.fail("disabled doctor attempted to discover chats")

                    mp.setattr(chatstore, "iter_chats", unexpected)
                    mp.setattr(memory_index, "get_memory_index", unexpected)
                    with mp.context() as disabled:
                        disabled.setattr(membership_fold, "read", unexpected)
                        disabled.setattr(memory_lineage, "read_lineage_strict", unexpected)
                        assert mt.doctor_memory_health(store) == {"ok": True, "issues": [], "metrics": {}}
                    doctorlib.check(store)
                    for call in (
                        lambda: chatmemory.read_chat_memory(store, CHAT_MAIN, project=PROJ_HOME),
                        lambda: chatmemory.assemble_memory_context(
                            store, CHAT_MAIN, {"actor": CHAT_MAIN, "project": PROJ_HOME, "target": {"kind": "chat"}},
                        ),
                    ):
                        with pytest.raises(chatmemory.ChatMemoryRefused) as refused:
                            call()
                        assert refused.value.status_code == 409


@pytest.mark.parametrize(("level", "chats", "fragments", "core_count"), [
    ("global", 3, 1, 2),
    ("global", 6, 5, 5),
    ("project", 3, 4, 3),
    ("chat", 3, 4, 3),
])
def test_doctor_and_live_reads_share_one_walk_per_request(
    tmp_path: Path, monkeypatch, level: str, chats: int, fragments: int, core_count: int,
) -> None:
    from backend import doctorlib, taskreview

    settings = {
        "global": {"memory": {"enabled": True}},
        "project": {"projects": {PROJ_HOME: {"memory": True}}},
        "chat": {"chats": {CHAT_MAIN: {"memory": True}}},
    }
    chatmarkup_core.atomic_write_json(tmp_path / "settings.json", settings[level])
    (tmp_path / "tasks.csv").write_text(
        "id,project,title,text,status,created_at,updated_at\n"
        f"tk_synth_health,{PROJ_HOME},Sample,,doing,2026-11-12T09:00:00,2026-11-12T09:00:00\n",
        encoding="utf-8",
    )
    for n in range(chats):
        aid = CHAT_MAIN if n == 0 else f"synth-extra-{n}"
        _seed_doctor_chat(tmp_path, aid, fragments)
        folder = chatstore.folder(tmp_path, PROJ_HOME, aid)
        chatmarkup_core.atomic_write_json(folder / "memory" / "lineage.json", memory_lineage.default_lineage_doc())
        if n % 2:
            (folder / "meta.json").rename(folder / "saved-meta.json")
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app):
        store = app.state.store
        cores = []
        for number in range(core_count):
            cid = corelib.create(store, {
                "project": PROJ_HOME, "name": f"Sample {number}", "type": "internals",
                "text": "Sample", "actor": "operator",
            })["core"]["id"]
            corelib.link(store, cid, {"kind": "task", "target": "tk_synth_health", "actor": "operator"})
            cores.append(cid)

        reads: Counter[Path] = Counter()
        read_ledger = membership_fold.read
        read_lineage = memory_lineage.read_lineage_strict

        def ledger(path):
            reads[Path(path)] += 1
            return read_ledger(path)

        def lineage(folder):
            reads[Path(folder) / "memory" / "lineage.json"] += 1
            return read_lineage(folder)

        walks = []
        folds = []
        original = chatstore.iter_chats
        build_fold = memory_lineage._build_membership_fold

        def counted(*args, **kwargs):
            walks.append(args)
            return original(*args, **kwargs)

        def counted_fold(*args, **kwargs):
            folds.append(args)
            return build_fold(*args, **kwargs)

        def once(call, *args, **kwargs):
            reads.clear()
            walks.clear()
            folds.clear()
            result = call(*args, **kwargs)
            assert len(walks) <= 1, call
            assert len(folds) <= 1, call
            assert max(reads.values(), default=0) <= 1, (call, reads)
            if call is mt.doctor_memory_health:
                assert len(walks) == len(folds) == reads[tmp_path / membership_fold.LEDGER] == 1
            return result

        monkeypatch.setattr(membership_fold, "read", ledger)
        monkeypatch.setattr(memory_lineage, "read_lineage_strict", lineage)
        monkeypatch.setattr(chatstore, "iter_chats", counted)
        monkeypatch.setattr(memory_lineage, "_build_membership_fold", counted_fold)
        memory_index.invalidate_chat(tmp_path)
        report = once(mt.doctor_memory_health, store)
        assert len([path for path in reads if path.name == "lineage.json"]) == chats
        assert report["metrics"]["invalidates"]["multi_chat_window_n"] == chats * fragments
        once(mt.doctor_memory_health, store)
        assert not any(path.name == "lineage.json" for path in reads)
        assert set(report["metrics"]["cores"]) == set(cores)
        once(doctorlib.check, store)
        bundle = once(mpc.build_candidate_bundle, store, caller_chat=CHAT_MAIN, project=PROJ_HOME,
                      target={"kind": "core", "core": cores[0]}, budget=2500)
        assert len(bundle["fragments"]) == (fragments if level == "chat" else chats * fragments)
        once(chatmemory.assemble_memory_context, store, CHAT_MAIN,
             {"actor": CHAT_MAIN, "project": PROJ_HOME, "target": {"kind": "chat"}, "budget": 2500})
        result = once(chatmemory.assemble_memory_context, store, CHAT_MAIN,
                      {"actor": "operator", "target": {"kind": "chat"}, "budget": 2500})
        once(chatmemory.read_chat_memory, store, CHAT_MAIN, project=PROJ_HOME,
             read_id=result["read_id"], caller_chat=CHAT_MAIN)
        thread = once(taskreview.get_task_thread, store, "tk_synth_health")
        assert any(row["kind"] == "chat_fragment" for row in thread["entries"])

        def fail(*args, **kwargs):
            raise TimeoutError("synthetic timeout")

        monkeypatch.setattr(mpc, "build_candidate_bundle", fail)
        with pytest.raises(TimeoutError, match="synthetic timeout"):
            mt.doctor_memory_health(store)


@pytest.mark.parametrize("empty_pair", [True, False])
def test_doctor_without_fragments_skips_index_and_packing(tmp_path: Path, monkeypatch, empty_pair: bool) -> None:
    _enable_memory(tmp_path)
    if empty_pair:
        _seed_doctor_chat(tmp_path, CHAT_MAIN, 0)
    else:
        make_chat(tmp_path, PROJ_HOME, CHAT_MAIN, _make_turns(1))
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app):
        store = app.state.store
        with monkeypatch.context() as mp:
            mp.setattr(chatstore, "iter_chats", lambda *a, **kw: pytest.fail("empty index scan"))
            mp.setattr(mpc, "build_candidate_bundle", lambda *a, **kw: pytest.fail("empty bundle"))
            assert mt.doctor_memory_health(store) == {"ok": True, "issues": [], "metrics": {}}

@pytest.mark.parametrize("keep_chat", [True, False])
def test_doctor_discovers_memory_without_any_indexed_metadata(tmp_path: Path, keep_chat: bool) -> None:
    _enable_memory(tmp_path)
    for aid in (CHAT_MAIN, CHAT_PEER):
        _seed_doctor_chat(tmp_path, aid, 2)
        folder = chatstore.folder(tmp_path, PROJ_HOME, aid)
        (folder / "meta.json").rename(folder / "saved-meta.json")
        if not keep_chat:
            (folder / "chat.md").rename(folder / "saved-chat.md")
    store = ViewStore(tmp_path)
    store.rebuild()
    assert not store.agents()
    report = mt.doctor_memory_health(store)
    assert report["metrics"]["invalidates"]["multi_chat_window_n"] == 4

def test_damaged_lineage_is_refused_after_one_index_read(tmp_path: Path, monkeypatch) -> None:
    _enable_memory(tmp_path)
    _seed_doctor_chat(tmp_path, CHAT_MAIN, 1)
    folder = chatstore.folder(tmp_path, PROJ_HOME, CHAT_MAIN)
    (folder / "memory" / "lineage.json").write_text("{broken", encoding="utf-8")
    store = ViewStore(tmp_path)
    store.rebuild()
    reads = []
    read = memory_lineage.read_lineage_strict

    def counted(path):
        reads.append(path)
        return read(path)

    monkeypatch.setattr(memory_lineage, "read_lineage_strict", counted)
    with pytest.raises(chatmarkup_core.MemoryStorageError, match="lineage"):
        mpc.build_candidate_bundle(store, caller_chat=CHAT_MAIN, project=PROJ_HOME,
                                   target={"kind": "chat", "chat": CHAT_MAIN}, budget=2500)
    assert reads == [folder]


def test_snapshot_origin_matches_chatstore_for_bom_metadata(tmp_path: Path) -> None:
    _seed_doctor_chat(tmp_path, CHAT_MAIN, 1)
    folder = chatstore.folder(tmp_path, PROJ_HOME, CHAT_MAIN)
    chatstore.project_dir(tmp_path, "other").mkdir()
    (folder / "meta.json").write_text('{"project":"other"}', encoding="utf-8-sig")
    snapshot = memory_index.read_snapshot(tmp_path)
    assert snapshot.locations[CHAT_MAIN][0] == chatstore.project_of(folder)
    assert snapshot.lineage.allowed(CHAT_MAIN) == memory_lineage.allowed_projects_for_chat(tmp_path, CHAT_MAIN)

def test_joined_memory_read_reuses_ledger_and_rejects_a_stale_grant(tmp_path: Path, monkeypatch) -> None:
    _enable_memory(tmp_path)
    _seed_doctor_chat(tmp_path, CHAT_MAIN, 1)
    chatstore.project_dir(tmp_path, "other").mkdir()
    memberships.write(tmp_path, CHAT_MAIN, "join", "other")
    store = ViewStore(tmp_path)
    store.rebuild()
    reads = []
    read = membership_fold.read

    def counted(path):
        reads.append(Path(path))
        return read(path)

    with monkeypatch.context() as mp:
        mp.setattr(membership_fold, "read", counted)
        result = chatmemory.read_chat_memory(store, CHAT_MAIN, project="other")
        assert result["project"] == "other"
        assert reads == [memberships.ledger(tmp_path)]
    request = memberships.RequestMembership(store)
    assert memberships.may_write(store, CHAT_MAIN, "other", request=request)[0]
    memberships.write(tmp_path, CHAT_MAIN, "leave", "other")
    with pytest.raises(memberships.Refused, match="membership changed"):
        memberships.may_write(store, CHAT_MAIN, "other", request=request)
    assert not memberships.may_write(store, CHAT_MAIN, "other", for_write=True, request=request)[0]
    with pytest.raises(LookupError):
        chatmemory.read_chat_memory(store, CHAT_MAIN, project="other")


@pytest.mark.parametrize("joined", [False, True])
def test_membership_change_before_authorization_is_a_memory_conflict(tmp_path: Path, monkeypatch, joined: bool) -> None:
    _enable_memory(tmp_path)
    _seed_doctor_chat(tmp_path, CHAT_MAIN, 1)
    chatstore.project_dir(tmp_path, "other").mkdir()
    memberships.write(tmp_path, CHAT_MAIN, "join", "other")
    store = ViewStore(tmp_path)
    store.rebuild()
    signatures = iter([(1,), (2,)])
    monkeypatch.setattr(memberships, "_sig", lambda path: next(signatures))
    with pytest.raises(chatmemory.ChatMemoryRefused, match="membership changed") as refused:
        if joined:
            chatmemory.read_chat_memory(store, CHAT_MAIN, project="other")
        else:
            chatmemory.assemble_memory_context(
                store, CHAT_MAIN, {"actor": CHAT_MAIN, "project": PROJ_HOME, "target": {"kind": "chat"}},
            )
    assert refused.value.status_code == 409
