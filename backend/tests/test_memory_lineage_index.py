"""Synthetic acceptance tests for Stage 2a chat lineage (`memory_lineage.py`) and `MemoryIndex` (`memory_index.py`).

Covers:
- `read_lineage_strict` missing default vs damaged JSON / wrong types (`MemoryStorageError`, P17) and P10 read purity;
- Root `<data_root>/.lineage.lock` contention (`503`), no `.lock` unlink, and strict parent-folder non-mutation;
- `apply_inherit` P24 atomic validation (`0` completed turns, out-of-range `:turn`, self-ref, duplicate parent with
  conflicting `:turn`, project privacy via `allowed_projects_for_chat` and `memberships`);
- Versioned `(chat_id, snapshot_id)` `frozen_edges` diamond (`A -> (P, snap1):5`, `B -> (P, snap2):12 -> X`,
  `D -> C -> {A, B}`) + `chatmove(B)` to a foreign project -> `D` resolves only `P:5` without `X`;
- DAG cycle detection (`A <-> B`, cross-project 3-cycle, frozen-subgraph cycle, and multi-threaded race under `.lineage.lock`);
- Idempotent `command_key` freeze (no `up_to_turn` expansion), `suppressed_auto_forks` (`apply_inherit_off` targeted & `"*"`),
  `auto_fork` refusal to expand manual `P:3`, `set_lineage_operator`, and `ancestor_order` tie-breaking;
- `MemoryIndex` P10 incremental `mtime_ns` refresh, zero reads of `chat.md` / `markup.json` / `marks.csv` / `msgledger`,
  `.pending_write.json` + `tx_id` consistency, single-topic inheritance vs `tasks_explicit`, subtask normalization,
  active `invalidation_edges` minus `revoked_invalidations`, `fragments_for_core` (`status == "view"` only), and `access_epoch`.

All identifiers and records in this file are 100% synthetic.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from backend import chatmarkup_core, chatmove, chatstore, corelib, hookshared, memberships, memory_index, memory_lineage
from backend.db import ViewStore
from backend.server import create_app, operator_cookie
from tests.conftest import make_chat

PROJ_HOME = "SYNTH_HOME"
PROJ_JOINED = "SYNTH_JOINED"
PROJ_FOREIGN = "SYNTH_FOREIGN"

CHAT_P = "synth-parent-p"
CHAT_X = "synth-leaf-x"
CHAT_A = "synth-branch-a"
CHAT_B = "synth-branch-b"
CHAT_C = "synth-merge-c"
CHAT_D = "synth-reader-d"
CHAT_G = "synth-grand-g"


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


def _make_turns(count: int, *, base_minute: int = 0, prefix: str = "Turn") -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for idx in range(1, count + 1):
        mm = (base_minute + idx) % 60
        hh = 10 + (base_minute + idx) // 60
        out.append((
            f"2026-11-12T{hh:02d}:{mm:02d}:00",
            f"{prefix} user question {idx}",
            f"{prefix} agent answer {idx}",
        ))
    return out


def test_read_lineage_strict_missing_vs_damaged_and_standalone_loader(tmp_path: Path) -> None:
    """Missing `lineage.json` returns default doc P10-purely; damaged JSON/schema raises `MemoryStorageError` (P17)."""
    make_chat(tmp_path, PROJ_HOME, CHAT_A, _make_turns(2))
    make_chat(tmp_path, PROJ_HOME, CHAT_P, _make_turns(3))
    folder_a = chatstore.folder(tmp_path, PROJ_HOME, CHAT_A)

    snap_before = _disk_snapshot(tmp_path)
    doc = memory_lineage.read_lineage_strict(folder_a)
    assert doc == {
        "snapshot_id": 0,
        "inherited_from": [],
        "suppressed_auto_forks": [],
    }
    cutoffs = memory_lineage.resolve_effective_cutoffs(
        tmp_path,
        reader_chat=CHAT_A,
        reader_project=PROJ_HOME,
    )
    assert cutoffs["ancestors"] == {}
    assert cutoffs["ancestor_order"] == []
    assert _disk_snapshot(tmp_path) == snap_before

    # P13 AST & fresh-process standalone check: `memory_lineage.py` has 0 relative imports and 0 non-stdlib imports,
    # and loads cleanly by file path in a bare Python interpreter when `backend` is NOT on `sys.path`!
    mod_path = Path(memory_lineage.__file__).resolve()
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    allowed_top = sys.stdlib_module_names | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"P13 violation: relative import at line {node.lineno}"
            assert (node.module or "").split(".")[0] in allowed_top, f"non-stdlib import {node.module!r}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed_top, f"non-stdlib import {alias.name!r}"

    spec = importlib.util.spec_from_file_location("standalone_memory_lineage", mod_path)
    assert spec is not None and spec.loader is not None
    standalone_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(standalone_mod)
    assert standalone_mod.read_lineage_strict(folder_a)["snapshot_id"] == 0

    isolated_code = (
        "import importlib.util, pathlib\n"
        f"p = pathlib.Path({str(mod_path)!r})\n"
        "spec = importlib.util.spec_from_file_location('hook_memory_lineage', p)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        f"doc = mod.read_lineage_strict(pathlib.Path({str(folder_a)!r}))\n"
        "assert doc['snapshot_id'] == 0\n"
        f"cut = mod.resolve_effective_cutoffs(pathlib.Path({str(tmp_path)!r}), reader_chat={CHAT_A!r}, reader_project={PROJ_HOME!r})\n"
        "assert cut['ancestors'] == {}\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", isolated_code],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # Damaged JSON / non-object / wrong field types raise `MemoryStorageError` and refuse writes with 409 without overwriting!
    lineage_file = folder_a / "memory" / "lineage.json"
    lineage_file.parent.mkdir(parents=True, exist_ok=True)
    bad_payloads = [
        b'{"snapshot_id": 1, "inherited_from": [',
        b"[]",
        b'{"snapshot_id": true, "inherited_from": [], "suppressed_auto_forks": []}',
        b'{"snapshot_id": -1, "inherited_from": [], "suppressed_auto_forks": []}',
        b'{"snapshot_id": 1, "inherited_from": "bad", "suppressed_auto_forks": []}',
        b'{"snapshot_id": 1, "inherited_from": [{"chat": "synth-parent-p", "up_to_turn": 0, "source": "command", "frozen_edges": []}], "suppressed_auto_forks": []}',
    ]
    for raw_bytes in bad_payloads:
        lineage_file.write_bytes(raw_bytes)
        with pytest.raises(chatmarkup_core.MemoryStorageError):
            memory_lineage.read_lineage_strict(folder_a)
        with pytest.raises(memory_lineage.LineageRefused) as exc_info:
            memory_lineage.apply_inherit(
                tmp_path,
                self_agent_id=CHAT_A,
                self_project=PROJ_HOME,
                specs=[(CHAT_P, 2)],
                source="command",
            )
        assert exc_info.value.status_code == 409
        assert lineage_file.read_bytes() == raw_bytes


def test_lineage_lock_contention_503_no_unlink_and_parent_folder_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Busy `.lineage.lock` raises `LineageRefused(503)`, lockfile is never unlinked, and parent folder is never written."""
    make_chat(tmp_path, PROJ_HOME, CHAT_P, _make_turns(4))
    make_chat(tmp_path, PROJ_HOME, CHAT_A, _make_turns(1))
    parent_folder = chatstore.folder(tmp_path, PROJ_HOME, CHAT_P)
    parent_snap_before = _disk_snapshot(parent_folder)

    # Hold the real OS lock on `<data_root>/.lineage.lock` via `hookshared.locked` to verify real contention -> 503.
    monkeypatch.setattr(memory_lineage, "LINEAGE_LOCK_TIMEOUT_S", 0.02)
    with hookshared.locked(tmp_path / ".lineage", timeout_s=1.0) as held:
        assert held is True
        with pytest.raises(memory_lineage.LineageRefused) as exc_info:
            memory_lineage.apply_inherit(
                tmp_path,
                self_agent_id=CHAT_A,
                self_project=PROJ_HOME,
                specs=[(CHAT_P, 3)],
                source="command",
            )
        assert exc_info.value.status_code == 503

    # Real lock acquisition creates `<data_root>/.lineage.lock`, never unlinks it, and never writes into parent folder!
    res = memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_A,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, 3)],
        source="command",
    )
    assert res["applied"] is True
    assert (tmp_path / ".lineage.lock").is_file()
    assert _disk_snapshot(parent_folder) == parent_snap_before


def test_apply_inherit_validation_zero_turns_bounds_duplicates_self_and_privacy_p24(tmp_path: Path) -> None:
    """P24 atomic validation: 0 completed turns, out-of-range `:turn`, self-ref, conflicting duplicate parent,
    and cross-project privacy boundary all refuse with 422 and zero partial writes."""
    make_chat(tmp_path, PROJ_HOME, CHAT_P, _make_turns(5))
    make_chat(tmp_path, PROJ_HOME, CHAT_A, _make_turns(2))
    # Empty parent (0 turns) and open-only parent (1 turn still marked `pending_turn` in `meta.json`).
    make_chat(tmp_path, PROJ_HOME, "synth-empty", [])
    make_chat(tmp_path, PROJ_HOME, "synth-open-only", _make_turns(1))
    open_meta_path = chatstore.folder(tmp_path, PROJ_HOME, "synth-open-only") / "meta.json"
    open_meta = chatmarkup_core.read_json_strict(open_meta_path)
    open_meta["pending_turn"] = {"turn": 1}
    chatmarkup_core.atomic_write_json(open_meta_path, open_meta)

    # Foreign project parent outside `allowed_projects_for_chat`.
    make_chat(tmp_path, PROJ_FOREIGN, CHAT_X, _make_turns(4))

    folder_a = chatstore.folder(tmp_path, PROJ_HOME, CHAT_A)

    invalid_cases: list[list[tuple[str, int | None]]] = [
        [(CHAT_A, 1)],                            # self-reference
        [("synth-empty", None)],                  # 0 turns
        [("synth-open-only", None)],              # 0 completed turns (turn 1 still pending)
        [(CHAT_P, 0)],                            # turn < 1
        [(CHAT_P, 6)],                            # turn > max_completed_turn (5)
        [(CHAT_P, 2), (CHAT_P, 4)],               # duplicate parent with different :turn
        [(CHAT_P, 3), ("synth-empty", None)],     # P24 batch: 1st valid, 2nd invalid -> 0 writes!
        [(CHAT_X, 2)],                            # foreign project without membership
    ]
    for bad_specs in invalid_cases:
        with pytest.raises(memory_lineage.LineageRefused) as exc_info:
            memory_lineage.apply_inherit(
                tmp_path,
                self_agent_id=CHAT_A,
                self_project=PROJ_HOME,
                specs=bad_specs,
                source="command",
            )
        assert exc_info.value.status_code == 422
        assert not (folder_a / "memory" / "lineage.json").exists()

    # Grant cross-project membership (`CHAT_A` joins `PROJ_FOREIGN`) -> now `CHAT_X` becomes allowed!
    assert memory_lineage.allowed_projects_for_chat(tmp_path, CHAT_A, PROJ_HOME) == {PROJ_HOME}
    memberships.write(tmp_path, CHAT_A, "join", PROJ_FOREIGN)
    assert memory_lineage.allowed_projects_for_chat(tmp_path, CHAT_A, PROJ_HOME) == {PROJ_HOME, PROJ_FOREIGN}

    ok = memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_A,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, None), (CHAT_X, 3)],
        source="command",
    )
    assert ok["applied"] is True
    inh = {e["chat"]: e["up_to_turn"] for e in ok["lineage"]["inherited_from"]}
    assert inh == {CHAT_P: 5, CHAT_X: 3}


def test_diamond_versioned_frozen_edges_and_chatmove_pruning(tmp_path: Path) -> None:
    """Spec §2.2 / §3.4 п. 3 / §8 п. 7 diamond:
    `A -> (P, snap0):5` (before `P` inherited `X`), then `P -> X:8` (`snap1`), then `B -> (P, snap1):12`,
    `C -> {A, B}`, `D -> C`. After `chatmove` moves `B` to `PROJ_FOREIGN`, `D` resolves strictly `P:5`
    and never sees `B` or `X`!"""
    make_chat(tmp_path, PROJ_HOME, CHAT_P, _make_turns(12, base_minute=0, prefix="P"))
    make_chat(tmp_path, PROJ_HOME, CHAT_X, _make_turns(8, base_minute=0, prefix="X"))
    make_chat(tmp_path, PROJ_HOME, CHAT_A, _make_turns(3, base_minute=15, prefix="A"))
    make_chat(tmp_path, PROJ_HOME, CHAT_B, _make_turns(4, base_minute=20, prefix="B"))
    make_chat(tmp_path, PROJ_HOME, CHAT_C, _make_turns(2, base_minute=30, prefix="C"))
    make_chat(tmp_path, PROJ_HOME, CHAT_D, _make_turns(1, base_minute=40, prefix="D"))
    chatstore.chats_root(tmp_path, PROJ_FOREIGN).mkdir(parents=True, exist_ok=True)

    # 1. A inherits P:5 while P has no parents (P is at snapshot 0).
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_A,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, 5)],
        source="command",
    )

    # 2. P later inherits X:8 (P advances to snapshot 1). Verify A's frozen subgraph does NOT leak X!
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_P,
        self_project=PROJ_HOME,
        specs=[(CHAT_X, 8)],
        source="command",
    )
    cut_a = memory_lineage.resolve_effective_cutoffs(tmp_path, reader_chat=CHAT_A, reader_project=PROJ_HOME)
    assert cut_a["ancestors"] == {CHAT_P: 5}
    assert CHAT_X not in cut_a["ancestors"]

    # 3. B inherits P:12 (freezing `(P, snap 1) -> (X, snap 0):8`).
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_B,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, 12)],
        source="command",
    )

    # 4. C inherits A and B; D inherits C.
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        specs=[(CHAT_A, None), (CHAT_B, None)],
        source="command",
    )
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_D,
        self_project=PROJ_HOME,
        specs=[(CHAT_C, None)],
        source="command",
    )

    idx = memory_index.get_memory_index(tmp_path)
    epoch_before_move = idx.access_epoch

    cut_d_before = memory_lineage.resolve_effective_cutoffs(tmp_path, reader_chat=CHAT_D, reader_project=PROJ_HOME)
    assert cut_d_before["ancestors"] == {
        CHAT_C: 2,
        CHAT_A: 3,
        CHAT_B: 4,
        CHAT_P: 12,
        CHAT_X: 8,
    }

    # 5. Move B to PROJ_FOREIGN via real `chatmove.move`!
    memberships.write(tmp_path, CHAT_B, "join", PROJ_FOREIGN)
    folder_b_home = chatstore.folder(tmp_path, PROJ_HOME, CHAT_B)
    aged_ts = time.time() - (chatmove.QUIET_S + 120)
    for f in folder_b_home.rglob("*"):
        if f.is_file():
            os.utime(f, (aged_ts, aged_ts))
    chatmove.move(tmp_path, CHAT_B, PROJ_FOREIGN)

    # P10 check on `resolve_effective_cutoffs`: 0 disk writes, B pruned, P drops from 12 to 5, X disappears!
    snap_after_move = _disk_snapshot(tmp_path)
    cut_d_after = memory_lineage.resolve_effective_cutoffs(tmp_path, reader_chat=CHAT_D, reader_project=PROJ_HOME)
    assert _disk_snapshot(tmp_path) == snap_after_move
    assert cut_d_after["ancestors"] == {
        CHAT_C: 2,
        CHAT_A: 3,
        CHAT_P: 5,
    }
    assert CHAT_B not in cut_d_after["ancestors"]
    assert CHAT_X not in cut_d_after["ancestors"]
    assert idx.access_epoch > epoch_before_move

    # 6. Deleting A's folder prunes the remaining path to P as well.
    shutil.rmtree(chatstore.folder(tmp_path, PROJ_HOME, CHAT_A))
    cut_d_after_del = memory_lineage.resolve_effective_cutoffs(tmp_path, reader_chat=CHAT_D, reader_project=PROJ_HOME)
    assert cut_d_after_del["ancestors"] == {CHAT_C: 2}


def test_dag_cycle_detection_and_concurrent_race_under_lineage_lock(tmp_path: Path) -> None:
    """Direct, cross-project transitive, frozen-subgraph, and concurrent `A <-> B` races never form a cycle."""
    make_chat(tmp_path, PROJ_HOME, CHAT_A, _make_turns(3))
    make_chat(tmp_path, PROJ_JOINED, CHAT_B, _make_turns(3))
    make_chat(tmp_path, PROJ_HOME, CHAT_C, _make_turns(3))

    memberships.write(tmp_path, CHAT_A, "join", PROJ_JOINED)
    memberships.write(tmp_path, CHAT_B, "join", PROJ_HOME)

    # Cross-project chain: B -> C first, then A -> B (so A freezes A -> B -> C); C -> A is refused as a 3-cycle!
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_B,
        self_project=PROJ_JOINED,
        specs=[(CHAT_C, 2)],
        source="command",
    )
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_A,
        self_project=PROJ_HOME,
        specs=[(CHAT_B, 2)],
        source="command",
    )
    with pytest.raises(memory_lineage.LineageRefused, match="cycle"):
        memory_lineage.apply_inherit(
            tmp_path,
            self_agent_id=CHAT_C,
            self_project=PROJ_HOME,
            specs=[(CHAT_A, 2)],
            source="command",
        )
    # Even after B detaches C (`#inherit-off`), A's frozen subgraph still reaches C, so C -> A remains refused!
    memory_lineage.apply_inherit_off(
        tmp_path,
        self_agent_id=CHAT_B,
        self_project=PROJ_JOINED,
        target_parent=CHAT_C,
    )
    with pytest.raises(memory_lineage.LineageRefused, match="cycle"):
        memory_lineage.apply_inherit(
            tmp_path,
            self_agent_id=CHAT_C,
            self_project=PROJ_HOME,
            specs=[(CHAT_A, 2)],
            source="command",
        )

    # Concurrent multi-threaded `R1 <-> R2` race under `.lineage.lock`: strictly 1 succeeds and 1 gets 422!
    for round_idx in range(5):
        r1 = f"synth-race-left-{round_idx}"
        r2 = f"synth-race-right-{round_idx}"
        make_chat(tmp_path, PROJ_HOME, r1, _make_turns(2))
        make_chat(tmp_path, PROJ_HOME, r2, _make_turns(2))
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        out_lock = threading.Lock()

        def _worker(
            self_chat: str,
            parent_chat: str,
            b: threading.Barrier = barrier,
            lk: threading.Lock = out_lock,
            out: list[str] = outcomes,
        ) -> None:
            b.wait()
            try:
                memory_lineage.apply_inherit(
                    tmp_path,
                    self_agent_id=self_chat,
                    self_project=PROJ_HOME,
                    specs=[(parent_chat, 1)],
                    source="command",
                )
                res_kind = "ok"
            except memory_lineage.LineageRefused as exc:
                res_kind = f"refused:{exc.status_code}"
            with lk:
                out.append(res_kind)

        t1 = threading.Thread(target=_worker, args=(r1, r2))
        t2 = threading.Thread(target=_worker, args=(r2, r1))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert sorted(outcomes) == ["ok", "refused:422"]


def test_command_key_idempotency_suppressed_auto_forks_operator_set_and_order(tmp_path: Path) -> None:
    """Covers `command_key` freeze, `auto_fork` non-expansion & `suppressed_auto_forks`, `set_lineage_operator`,
    and §6.2 `ancestor_order`."""
    make_chat(tmp_path, PROJ_HOME, CHAT_G, _make_turns(4, base_minute=0, prefix="G"))
    make_chat(tmp_path, PROJ_HOME, CHAT_P, _make_turns(4, base_minute=10, prefix="P"))
    make_chat(tmp_path, PROJ_HOME, CHAT_X, _make_turns(4, base_minute=10, prefix="X"))
    make_chat(tmp_path, PROJ_HOME, CHAT_C, _make_turns(2, base_minute=25, prefix="C"))

    # Chain G <- P, then C inherits P without `:turn` under `command_key="c#1:0"` -> freezes `up_to_turn = 4`.
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_P,
        self_project=PROJ_HOME,
        specs=[(CHAT_G, 3)],
        source="command",
    )
    first = memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, None)],
        source="command",
        command_key="synth-merge-c#1:0",
    )
    assert first["applied"] is True and first["existing"] is False
    assert first["lineage"]["inherited_from"][0]["up_to_turn"] == 4
    snap_1 = first["lineage"]["snapshot_id"]

    # Append turns 5 and 6 to P; replaying same `command_key` MUST return frozen `up_to_turn == 4` without writing!
    make_chat(tmp_path, PROJ_HOME, CHAT_P, _make_turns(6, base_minute=10, prefix="P"))
    replay = memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, None)],
        source="command",
        command_key="synth-merge-c#1:0",
    )
    assert replay["applied"] is False and replay["existing"] is True
    assert replay["lineage"]["snapshot_id"] == snap_1
    assert replay["lineage"]["inherited_from"][0]["up_to_turn"] == 4

    # Reusing the same `command_key` for a different parent set fails 409.
    with pytest.raises(memory_lineage.LineageRefused) as conflict_exc:
        memory_lineage.apply_inherit(
            tmp_path,
            self_agent_id=CHAT_C,
            self_project=PROJ_HOME,
            specs=[(CHAT_X, None)],
            source="command",
            command_key="synth-merge-c#1:0",
        )
    assert conflict_exc.value.status_code == 409

    # `auto_fork` must NOT expand an already-recorded manual cutoff (`P:4` stays `4`, not `6`!).
    auto_expand = memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, 6)],
        source="auto_fork",
    )
    assert auto_expand["applied"] is False
    assert auto_expand["lineage"]["inherited_from"][0]["up_to_turn"] == 4

    # Verify `ancestor_order` on `C <- P <- G`: P's last slice turn (10:14) is newer than G's (10:03) -> `[P, G]`.
    cut_chain = memory_lineage.resolve_effective_cutoffs(tmp_path, reader_chat=CHAT_C, reader_project=PROJ_HOME)
    assert cut_chain["ancestor_order"] == [CHAT_P, CHAT_G]

    # Add second direct parent `X:4` (equal timestamp 10:14 to `P:4`) -> reverse `inherited_from` tie-break puts `X` before `P`!
    memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        specs=[(CHAT_X, 4)],
        source="command",
    )
    cut_two = memory_lineage.resolve_effective_cutoffs(tmp_path, reader_chat=CHAT_C, reader_project=PROJ_HOME)
    assert cut_two["ancestor_order"] == [CHAT_X, CHAT_P, CHAT_G]

    # Targeted `#inherit-off P` suppresses `auto_fork` for P, while explicit `#inherit P:5` clears suppression.
    off_p = memory_lineage.apply_inherit_off(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        target_parent=CHAT_P,
    )
    assert CHAT_P in off_p["lineage"]["suppressed_auto_forks"]
    assert [e["chat"] for e in off_p["lineage"]["inherited_from"]] == [CHAT_X]
    assert memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, 5)],
        source="auto_fork",
    )["applied"] is False

    readd_p = memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        specs=[(CHAT_P, 5)],
        source="command",
    )
    assert readd_p["applied"] is True
    assert CHAT_P not in readd_p["lineage"]["suppressed_auto_forks"]

    # Operator UI `set_lineage_operator` declaratively replaces parents and records removed ones in `suppressed_auto_forks`.
    ui_res = memory_lineage.set_lineage_operator(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        parents=[{"chat": CHAT_P, "up_to_turn": 5}],
    )
    assert [e["chat"] for e in ui_res["lineage"]["inherited_from"]] == [CHAT_P]
    assert CHAT_X in ui_res["lineage"]["suppressed_auto_forks"]

    # Global `#inherit-off` (`target_parent=None`) clears all and writes `"*"` suppression.
    off_all = memory_lineage.apply_inherit_off(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        target_parent=None,
    )
    assert off_all["lineage"]["inherited_from"] == []
    assert "*" in off_all["lineage"]["suppressed_auto_forks"]
    assert CHAT_P in off_all["lineage"]["suppressed_auto_forks"]
    assert memory_lineage.apply_inherit(
        tmp_path,
        self_agent_id=CHAT_C,
        self_project=PROJ_HOME,
        specs=[(CHAT_G, 2)],
        source="auto_fork",
    )["applied"] is False


def test_memory_index_p10_incremental_mtime_subtasks_invalidations_pending_and_live_cores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MemoryIndex` indexes fragments/lineage incrementally by `mtime_ns`, never reads `chat.md` / `markup.json` /
    `marks.csv` / `msgledger`, resolves `.pending_write.json`, normalizes `<task>.2 -> <task>`, honors `tasks_explicit`,
    filters `revoked_invalidations`, and computes `fragments_for_core` strictly for `status == 'view'` cores."""
    data_root = tmp_path / "idx-root"
    data_root.mkdir()
    monkeypatch.setenv("SP_EXAMPLES", "0")

    make_chat(data_root, PROJ_HOME, CHAT_A, _make_turns(4))
    make_chat(data_root, PROJ_HOME, CHAT_B, _make_turns(4))
    folder_a = chatstore.folder(data_root, PROJ_HOME, CHAT_A)
    folder_b = chatstore.folder(data_root, PROJ_HOME, CHAT_B)

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        op_client.cookies.set(*operator_cookie(app))
        store: ViewStore = app.state.store

        # Mint synthetic task and two synthetic cores (`core_view` active, `core_hidden` turned off).
        task_main = op_client.post(
            "/api/tasks",
            json={"project": PROJ_HOME, "actor": "operator", "title": "Synthetic memory index task"},
        ).json()["metadata"]["id"]
        subtask_ref = f"{task_main}.2"

        core_view = corelib.create(
            store,
            {"project": PROJ_HOME, "name": "Visible core", "type": "internals", "text": "Active core", "actor": "operator"},
        )["core"]["id"]
        core_hidden = corelib.create(
            store,
            {"project": PROJ_HOME, "name": "Hidden core", "type": "internals", "text": "Turned off core", "actor": "operator"},
        )["core"]["id"]
        corelib.link(store, core_view, {"kind": "task", "target": task_main, "actor": "operator"})
        corelib.link(store, core_hidden, {"kind": "task", "target": task_main, "actor": "operator"})
        corelib.off(store, core_hidden, {"actor": "operator"})

        # Seed CHAT_A via `.pending_write.json` (simulating an uncommitted staged write) with natural IDs fr_2, fr_99, fr_100:
        # - fr_2: inherits single task/core from tp_01
        # - fr_99: explicit detach `tasks_explicit=True, tasks=[]` + direct `core_view` and `core_hidden`
        # - fr_100: subtask `<task_main>.2`
        topics_a = {
            "seq": 1,
            "tx_id": "tx_a_1",
            "items": [{"id": "tp_01", "created_at": "2026-11-12T10:05:00", "tasks": [task_main], "cores": [core_view]}],
        }
        frags_a = {
            "seq": 100,
            "tx_id": "tx_a_1",
            "skipped_turns": [3],
            "items": [
                {
                    "id": "fr_100",
                    "topic": "tp_01",
                    "turns": [4],
                    "importance": 4,
                    "log": "Сотый фрагмент с подзадачей.",
                    "tasks": [subtask_ref],
                    "tasks_explicit": True,
                    "cores": [],
                    "cores_explicit": True,
                    "created_at": "2026-11-12T10:08:00",
                },
                {
                    "id": "fr_2",
                    "topic": "tp_01",
                    "turns": [1],
                    "importance": 3,
                    "log": "Второй фрагмент наследует единственную задачу и ядро топика.",
                    "tasks": [],
                    "cores": [],
                    "created_at": "2026-11-12T10:06:00",
                },
                {
                    "id": "fr_99",
                    "topic": "tp_01",
                    "turns": [2],
                    "importance": 3,
                    "weight_override": 5,
                    "log": "Девяносто девятый фрагмент явно отвязан от задачи, привязан напрямую к ядрам.",
                    "tasks": [],
                    "tasks_explicit": True,
                    "cores": [core_view, core_hidden],
                    "cores_explicit": True,
                    "created_at": "2026-11-12T10:07:00",
                },
            ],
        }
        chatmarkup_core.atomic_write_json(
            folder_a / "memory" / ".pending_write.json",
            {"tx_id": "tx_a_1", "topics": topics_a, "fragments": frags_a},
        )

        # Seed CHAT_B with two invalidation edges (`fr_2` active, `fr_99` revoked) + lineage `CHAT_B -> CHAT_A:2`.
        topics_b = {
            "seq": 1,
            "tx_id": "tx_b_1",
            "items": [{"id": "tp_01", "created_at": "2026-11-12T10:10:00", "tasks": [task_main], "cores": []}],
        }
        frags_b = {
            "seq": 1,
            "tx_id": "tx_b_1",
            "skipped_turns": [],
            "items": [
                {
                    "id": "fr_01",
                    "topic": "tp_01",
                    "turns": [1, 2],
                    "importance": 4,
                    "log": "Пересмотрели решение второго фрагмента.",
                    "tasks": [task_main],
                    "tasks_explicit": True,
                    "cores": [],
                    "cores_explicit": True,
                    "created_at": "2026-11-12T10:12:00",
                    "invalidation_edges": [
                        {
                            "target": f"{CHAT_A}/fr_2",
                            "tasks_at_accept": [subtask_ref],
                            "direct_cores_at_accept": [],
                            "same_chat": False,
                            "via_inheritance": False,
                            "accepted_at_ns": 1794478320000000000,
                            "target_snapshot_by_scope": {f"task:{task_main}": {"w_frag": 3, "f_at_inv": 1, "d_before_inv": 0}},
                        },
                        {
                            "target": f"{CHAT_A}/fr_99",
                            "tasks_at_accept": [],
                            "direct_cores_at_accept": [core_view],
                            "same_chat": False,
                            "via_inheritance": False,
                            "accepted_at_ns": 1794478320000000000,
                            "target_snapshot_by_scope": {},
                        },
                    ],
                    "revoked_invalidations": [
                        {"target": f"{CHAT_A}/fr_99", "revoked_at": "2026-11-12T10:15:00", "revoked_by": "operator"}
                    ],
                }
            ],
        }
        chatmarkup_core.atomic_write_json(folder_b / "memory" / "topics.json", topics_b)
        chatmarkup_core.atomic_write_json(folder_b / "memory" / "fragments.json", frags_b)
        memory_lineage.apply_inherit(
            data_root,
            self_agent_id=CHAT_B,
            self_project=PROJ_HOME,
            specs=[(CHAT_A, 2)],
            source="command",
        )

        # Also create dummy `markup.json` and `marks.csv` to prove `MemoryIndex` NEVER reads them or `chat.md`!
        chatmarkup_core.atomic_write_json(folder_a / "memory" / "markup.json", {"by_turn": {"1": {}}})
        (data_root / "marks.csv").write_text("id,kind,target\n", encoding="utf-8")

        forbidden_names = {"chat.md", "markup.json", "marks.csv", "messages.db", "messages.csv"}
        real_read_text = Path.read_text
        real_open = Path.open

        def _guarded_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            assert self.name not in forbidden_names, f"MemoryIndex must never read {self.name}"
            return real_read_text(self, *args, **kwargs)

        def _guarded_open(self: Path, *args: Any, **kwargs: Any):
            if self.name in forbidden_names:
                raise AssertionError(f"MemoryIndex must never open {self.name}")
            return real_open(self, *args, **kwargs)

        snap_before_index = _disk_snapshot(data_root)
        with monkeypatch.context() as mp:
            mp.setattr(Path, "read_text", _guarded_read_text)
            mp.setattr(Path, "open", _guarded_open)

            idx = memory_index.get_memory_index(data_root)
            parsed_initial = idx.chats_parsed_count
            assert parsed_initial == 2

            # Natural sort: fr_2 < fr_99 < fr_100!
            assert [f.fragment_id for f in idx.by_chat[CHAT_A]] == ["fr_2", "fr_99", "fr_100"]
            assert idx.by_chat[CHAT_A][1].weight_override == 5

            # Subtask `<task_main>.2` normalized to `task_main`, `fr_2` inherited `task_main`, `fr_99` explicitly detached!
            task_frags = [(f.chat_id, f.fragment_id) for f in idx.by_task[task_main]]
            assert (CHAT_A, "fr_2") in task_frags
            assert (CHAT_A, "fr_100") in task_frags
            assert (CHAT_B, "fr_01") in task_frags
            assert (CHAT_A, "fr_99") not in task_frags

            # Direct core index & lineage index:
            assert [(f.chat_id, f.fragment_id) for f in idx.by_direct_core[core_view]] == [
                (CHAT_A, "fr_2"),
                (CHAT_A, "fr_99"),
            ]
            assert idx.inherited_from[CHAT_B]["inherited_from"][0]["chat"] == CHAT_A

            # `invalidated_by` keeps active `CHAT_A/fr_2` (with normalized `tasks_at_accept`) and excludes revoked `CHAT_A/fr_99`!
            inv_map = idx.invalidated_by
            assert f"{CHAT_A}/fr_2" in inv_map
            assert inv_map[f"{CHAT_A}/fr_2"][0]["tasks_at_accept"] == [task_main]
            assert f"{CHAT_A}/fr_99" not in inv_map

            # Second refresh with 0 disk changes parses 0 chats (`mtime_ns` incremental cache hit!).
            idx.refresh()
            assert idx.chats_parsed_count == parsed_initial

        # P10 check: indexing and querying wrote 0 bytes / 0 lockfiles to disk (`.pending_write.json` still untouched!).
        assert (folder_a / "memory" / ".pending_write.json").is_file()
        assert _disk_snapshot(data_root) == snap_before_index

        # Modify ONLY CHAT_B's `fragments.json` -> incremental refresh re-parses strictly 1 chat!
        frags_b["skipped_turns"] = [3]
        chatmarkup_core.atomic_write_json(folder_b / "memory" / "fragments.json", frags_b)
        idx.refresh()
        assert idx.chats_parsed_count == parsed_initial + 1

        # `fragments_for_core`: unites `by_direct_core[core_view]` (`fr_2`, `fr_99`) + `by_task[task_main]` (`fr_2`, `fr_100`, `B/fr_01`)!
        core_view_frags = [(f.chat_id, f.fragment_id) for f in idx.fragments_for_core(store, PROJ_HOME, core_view)]
        assert set(core_view_frags) == {
            (CHAT_A, "fr_2"),
            (CHAT_A, "fr_99"),
            (CHAT_A, "fr_100"),
            (CHAT_B, "fr_01"),
        }
        assert len(core_view_frags) == 4, "duplicate direct + task hits must be deduplicated"

        # Hidden core (`status == 'off'`) MUST return `[]` even though `fr_99` and `task_main` link to it!
        assert idx.fragments_for_core(store, PROJ_HOME, core_hidden) == []

        # Monotonic `bump_access_epoch`.
        ep0 = idx.access_epoch
        ep1 = memory_index.bump_access_epoch(data_root)
        assert ep1 == ep0 + 1
        assert idx.access_epoch == ep1


def test_a_bump_that_waits_is_known_and_the_memorys_own_epoch_moves_after_the_refresh(tmp_path: Path) -> None:
    """Terminals learn of an access change at once. The memory's epoch and content still move together."""
    from threading import Thread

    index = memory_index.get_memory_index(tmp_path)
    epoch, known = index.access_epoch, index.known_access_epoch()
    index.refresh()
    assert index.known_access_epoch() == known
    writer = Thread(target=index.bump_access_epoch)
    with index._lock:
        writer.start()
        deadline = time.monotonic() + 5
        while index.known_access_epoch() == known and time.monotonic() < deadline:
            time.sleep(0.01)
        assert index.known_access_epoch() != known
        assert index.access_epoch == epoch
    writer.join()
    assert index.access_epoch == epoch + 1


def test_local_timestamp_epoch_parity_and_pruned_branch_tiebreak_isolation(tmp_path: Path) -> None:
    """Naive local ISO timestamps convert identically across `memory_index`, `memory_lineage`,
    and `memory_scoring` (P02), and a pruned (`chatmove`d) direct parent never leaks its
    `inherited_from` branch index onto a shared transitive ancestor's `ancestor_order` tie-break."""
    from datetime import datetime
    from backend import memory_scoring

    local_naive = datetime.now().replace(microsecond=0).isoformat()
    expected_ns = int(datetime.fromisoformat(local_naive).timestamp() * 1_000_000_000)
    assert memory_index._iso_to_ns(local_naive) == expected_ns
    assert memory_lineage._iso_to_epoch_ns(local_naive) == expected_ns
    assert memory_scoring._iso_to_ns(local_naive) == expected_ns
    # Must match wall-clock `time.time_ns()` within a few seconds regardless of host timezone!
    assert abs(time.time_ns() - expected_ns) < 10_000_000_000

    # Pruned direct parent branch-index isolation:
    # X and Z tie on last-turn timestamp (`2026-11-12T10:01:00`).
    # P inherits X; A inherits P; B ALSO inherits P; D inherits `[A (branch 0), Z (branch 1), B (branch 2)]`.
    # After `chatmove(B)` moves B to `PROJ_FOREIGN`, X is reachable ONLY via A (`branch 0`),
    # so Z (`branch 1`) MUST precede X in reverse `inherited_from` tie-breaking!
    chat_z = "synth-tie-z"
    tied_turn = [("2026-11-12T10:01:00", "Tied user", "Tied agent")]
    make_chat(tmp_path, PROJ_HOME, CHAT_X, tied_turn)
    make_chat(tmp_path, PROJ_HOME, chat_z, tied_turn)
    make_chat(tmp_path, PROJ_HOME, CHAT_P, [("2026-11-12T10:02:00", "P u", "P a")])
    make_chat(tmp_path, PROJ_HOME, CHAT_A, [("2026-11-12T10:03:00", "A u", "A a")])
    make_chat(tmp_path, PROJ_HOME, CHAT_B, [("2026-11-12T10:04:00", "B u", "B a")])
    make_chat(tmp_path, PROJ_HOME, CHAT_D, [("2026-11-12T10:05:00", "D u", "D a")])
    (tmp_path / "projects" / PROJ_FOREIGN / "chats").mkdir(parents=True, exist_ok=True)

    memory_lineage.apply_inherit(
        tmp_path, self_agent_id=CHAT_P, self_project=PROJ_HOME,
        specs=[(CHAT_X, 1)], source="command", command_key="p:1",
    )
    memory_lineage.apply_inherit(
        tmp_path, self_agent_id=CHAT_A, self_project=PROJ_HOME,
        specs=[(CHAT_P, 1)], source="command", command_key="a:1",
    )
    memory_lineage.apply_inherit(
        tmp_path, self_agent_id=CHAT_B, self_project=PROJ_HOME,
        specs=[(CHAT_P, 1)], source="command", command_key="b:1",
    )
    memory_lineage.set_lineage_operator(
        tmp_path,
        self_agent_id=CHAT_D,
        self_project=PROJ_HOME,
        parents=[
            {"chat": CHAT_A, "up_to_turn": 1},
            {"chat": chat_z, "up_to_turn": 1},
            {"chat": CHAT_B, "up_to_turn": 1},
        ],
    )

    # Before moving B: B (`branch 2`) is live, so X inherits branch 2 > Z (`branch 1`) -> X precedes Z.
    before_move = memory_lineage.resolve_effective_cutoffs(tmp_path, reader_chat=CHAT_D, reader_project=PROJ_HOME)
    order_before = before_move["ancestor_order"]
    assert order_before.index(CHAT_X) < order_before.index(chat_z)

    # Move B to foreign project -> B is pruned at hop 1; X now comes ONLY from A (`branch 0`), so Z (`branch 1`) precedes X!
    memberships.write(tmp_path, CHAT_B, "join", PROJ_FOREIGN)
    folder_b_home = chatstore.folder(tmp_path, PROJ_HOME, CHAT_B)
    aged_ts = time.time() - (chatmove.QUIET_S + 120)
    for f in folder_b_home.rglob("*"):
        if f.is_file():
            os.utime(f, (aged_ts, aged_ts))
    chatmove.move(tmp_path, CHAT_B, PROJ_FOREIGN)
    after_move = memory_lineage.resolve_effective_cutoffs(tmp_path, reader_chat=CHAT_D, reader_project=PROJ_HOME)
    order_after = after_move["ancestor_order"]
    assert CHAT_B not in after_move["ancestors"]
    assert order_after.index(chat_z) < order_after.index(CHAT_X)
