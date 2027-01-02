"""Acceptance tests for the 4D task board and Control Center backend.

Covers mandatory tests A–G plus legacy synthesis/retirement, delete/restore,
project archive/restore, backup tar recovery, batch-verdict partial commit,
and MCP round-trips.
"""

from __future__ import annotations

import errno
import json
import multiprocessing
import os
from pathlib import Path
import tarfile
import threading
import time
from typing import Any, cast

from fastapi.testclient import TestClient
import pytest

from backend import backup, csvio, doctorlib, mcp, msgledger, nowlib, project_admin, server, taskreview, thinklib
from backend.csvio import read_rows, rewrite_rows
from backend.db import ViewStore
from backend.entities import ENTITIES, TASK_AGENT_STATE_COLUMNS
from backend.routers import tasks_extra
from backend.server import create_app
from tests.conftest import closed_folder, make_chat, make_task, needs_closed_folders

LOCK_WAIT_TIMEOUT_S = 5.0


def _operator_client(root: Path) -> TestClient:
    app = create_app(data_root=root, watch=False)
    client = TestClient(app)
    name, token = server.operator_cookie(app)
    client.cookies.set(name, token)
    return client


def _store_of(client: TestClient) -> ViewStore:
    return cast(Any, client.app).state.store


def _mcp_headers() -> dict[str, str]:
    return {mcp.VIA_HEADER: mcp.VIA_VALUE}


def _seed_project_and_agents(root: Path, project: str = "ALPHA") -> None:
    make_chat(
        root,
        project,
        "cc-worker1",
        [("2026-12-10T10:00:00", "start working", "ready")],
        session_ref="sess-w1",
        stamp_session=True,
    )
    make_chat(
        root,
        project,
        "ag-critic1",
        [("2026-12-10T10:01:00", "review changes", "ready")],
        session_ref="sess-c1",
        stamp_session=True,
    )


def _hold_domain_lock_in_child(root_str: str, ready_q: Any, release_ev: Any) -> None:
    root = Path(root_str)
    with taskreview.acquire_task_domain_lock(root):
        ready_q.put("locked")
        release_ev.wait(timeout=LOCK_WAIT_TIMEOUT_S)


# ---------------------------------------------------------------------------
# Test A: Reentrant task_domain.lock + cross-process serialization
# ---------------------------------------------------------------------------


def test_a_reentrant_task_domain_lock_and_cross_process_flock(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store: ViewStore = _store_of(client)
        tid = make_task(client, "Reentrant lock target", project="ALPHA")

        # Seed a pending #think chat tag after think.json since-stamp.
        (root / thinklib.STATE).write_text('{"since":"2026-12-10T09:00:00"}', encoding="utf-8")
        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2026-12-10T10:00:00", "start working", "ready"),
                ("2026-12-10T10:05:00", f"#think {tid}", "noted"),
            ],
            session_ref="sess-w1",
            stamp_session=True,
        )
        store.rebuild()

        with taskreview.acquire_task_domain_lock(root):
            assert taskreview.task_domain_depth(root) == 1
            taskreview.resume_task_ops(store, tid)
            adopted = thinklib.adopt(store)
            assert any(r["task_id"] == tid and r["result"] == "set" for r in adopted)
            ent = ENTITIES["task"]

            def bump_pos(rows: list[dict[str, str]]) -> bool:
                for r in rows:
                    if r.get("id") == tid:
                        r["position"] = "42"
                        return True
                return False

            assert rewrite_rows(root / ent.csv, ent.columns, bump_pos)
            assert taskreview.task_domain_depth(root) == 1
        assert taskreview.task_domain_depth(root) == 0

        stored = next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)
        assert stored["think_at"] != ""
        assert stored["position"] == "42"

    # Cross-process flock check: a second process holding task_domain.lock blocks us until release.
    mp_ctx = multiprocessing.get_context("spawn")
    ready_q = mp_ctx.Queue()
    release_ev = mp_ctx.Event()
    proc = mp_ctx.Process(target=_hold_domain_lock_in_child, args=(str(root), ready_q, release_ev))
    proc.start()
    try:
        assert ready_q.get(timeout=LOCK_WAIT_TIMEOUT_S) == "locked"
        order: list[str] = []          # what happened, in the order it happened

        def waiter() -> None:
            with taskreview.acquire_task_domain_lock(root):
                order.append("parent acquired")

        th = threading.Thread(target=waiter)
        th.start()
        time.sleep(0.05)               # a chance to take the lock wrongly; not a limit
        assert not order, "parent acquired task_domain.lock while child process still held flock"
        order.append("child told to release")
        release_ev.set()
        th.join(timeout=LOCK_WAIT_TIMEOUT_S)
        assert order == ["child told to release", "parent acquired"]
    finally:
        release_ev.set()
        proc.join(timeout=LOCK_WAIT_TIMEOUT_S)


# ---------------------------------------------------------------------------
# Test B: #undo vs review_outbox sender race (suppression vs compensation)
# ---------------------------------------------------------------------------


def test_b_undo_vs_review_outbox_sender_race_atomic_in_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import msgdeliver

    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))

    # Case B1: Sender reads review_outbox, pauses BEFORE msgledger.record(K),
    # operator runs #undo (undo_verdict_task), then sender resumes -> 0 delivered messages in inbox.
    root1 = tmp_path / "race_before_record"
    _seed_project_and_agents(root1)
    with _operator_client(root1) as client:
        store: ViewStore = _store_of(client)
        tid = make_task(client, "Outbox race B1", project="ALPHA")

        rep = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-b1",
                "summary": "Initial version ready",
                "leftovers": ["Polish edge case"],
            },
        )
        assert rep.status_code == 200, rep.text
        sub_id = rep.json()["submission_id"]

        # Prevent verdict_task's automatic flush so we can pause flush_review_outbox deterministically.
        real_flush = taskreview.flush_review_outbox
        monkeypatch.setattr(taskreview, "flush_review_outbox", lambda *_a, **_kw: [])
        verdict = client.post(
            f"/api/tasks/{tid}/verdict",
            json={
                "request_id": "verdict-b1",
                "expected_submission_id": sub_id,
                "action": "send_back",
                "comment": "Please handle the leftover item too.",
                "item_resolutions": [],
            },
        )
        assert verdict.status_code == 200, verdict.text
        verdict_op_id = verdict.json()["op_id"]
        monkeypatch.setattr(taskreview, "flush_review_outbox", real_flush)

        paused = threading.Event()
        resume = threading.Event()

        def pause_before(item: dict[str, Any]) -> None:
            if item.get("kind") == "send":
                paused.set()
                resume.wait(timeout=LOCK_WAIT_TIMEOUT_S)

        sender_thread = threading.Thread(
            target=lambda: real_flush(store, tid, before_record=pause_before),
        )
        sender_thread.start()
        assert paused.wait(timeout=LOCK_WAIT_TIMEOUT_S)

        # Operator triggers undo while sender is paused before msgledger.record(K).
        undo_res = client.post(
            f"/api/tasks/{tid}/undo-verdict",
            json={"verdict_op_id": verdict_op_id, "request_id": "undo-b1"},
        )
        assert undo_res.status_code == 200, undo_res.text

        resume.set()
        sender_thread.join(timeout=LOCK_WAIT_TIMEOUT_S)

        inbox = client.post(
            "/api/messages/inbox?recent=20",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1"},
        ).json()
        assert inbox["unread"] == []
        assert inbox["recent"] == []
        row_after = next(r for r in read_rows(root1 / "tasks.csv") if r["id"] == tid)
        assert row_after["review_outbox"] == ""

    # Case B2: Sender writes msgledger.record(K) in sp.sqlite, crashes BEFORE clearing review_outbox,
    # then operator runs #undo -> sp.sqlite holds exactly 2 messages (the verdict + its cancellation).
    root2 = tmp_path / "race_after_record"
    _seed_project_and_agents(root2)
    with _operator_client(root2) as client:
        store2: ViewStore = _store_of(client)
        tid2 = make_task(client, "Outbox race B2", project="ALPHA")

        rep2 = client.post(
            f"/api/tasks/{tid2}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-b2",
                "summary": "Ready for check",
            },
        )
        assert rep2.status_code == 200
        sub_id2 = rep2.json()["submission_id"]

        monkeypatch.setattr(taskreview, "flush_review_outbox", lambda *_a, **_kw: [])
        verdict2 = client.post(
            f"/api/tasks/{tid2}/verdict",
            json={
                "request_id": "verdict-b2",
                "expected_submission_id": sub_id2,
                "action": "send_back",
                "comment": "One more check needed.",
            },
        )
        assert verdict2.status_code == 200
        verdict_op_id2 = verdict2.json()["op_id"]
        monkeypatch.setattr(taskreview, "flush_review_outbox", real_flush)

        def crash_after_record(_item: dict[str, Any], _outcome: dict[str, Any]) -> None:
            raise RuntimeError("simulated crash after sp.sqlite commit before clearing review_outbox")

        with pytest.raises(RuntimeError, match="simulated crash"):
            real_flush(store2, tid2, after_record=crash_after_record)

        # review_outbox is still non-empty on disk.
        assert next(r for r in read_rows(root2 / "tasks.csv") if r["id"] == tid2)["review_outbox"] != ""

        undo_res2 = client.post(
            f"/api/tasks/{tid2}/undo-verdict",
            json={"verdict_op_id": verdict_op_id2, "request_id": "undo-b2"},
        )
        assert undo_res2.status_code == 200, undo_res2.text

        # Retry flush once more to prove idempotency (no third message).
        real_flush(store2, tid2)
        inbox2 = client.post(
            "/api/messages/inbox?recent=20",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1"},
        ).json()
        texts = [m["text"] for m in inbox2["unread"]]
        assert len(texts) == 2
        assert any("sent back to Doing" in t for t in texts)
        assert any("undone by the operator" in t for t in texts)


# ---------------------------------------------------------------------------
# Test C: Clock fallback (CEST -> CET) and TZ shift without double-counting returns_n
# ---------------------------------------------------------------------------


def test_c_returns_n_deduplicates_by_event_id_across_dst_fallback_and_tz_shift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        tid = make_task(client, "DST clock fallback task", project="ALPHA", status="review")

        # Pre-migration legacy return in task_events.csv (no op_id in task_agent_state.csv).
        csvio.append_row(
            root / "task_events.csv",
            ENTITIES["task"].columns[:0] + (
                "event_id", "task_id", "timestamp", "actor", "field", "old_value", "new_value",
            ),
            {
                "event_id": "ev_legacy_ret1",
                "task_id": tid,
                "timestamp": "2027-10-31T02:50:00",  # before DST fallback (CEST +2)
                "actor": "operator",
                "field": "status",
                "old_value": "review",
                "new_value": "doing",
            },
        )

        # Agent submits report at 02:55 CEST, then clocks fall back to 02:20 CET (+1)
        # and TZ shifts to -05:00 when operator sends back via Control Center verdict!
        monkeypatch.setattr(taskreview, "now_iso", lambda: "2027-10-31T02:55:00+02:00")
        rep = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1", "request_id": "rep-dst", "summary": "Done before fallback"},
        )
        assert rep.status_code == 200
        sub_id = rep.json()["submission_id"]

        # Move board status to review, then send back with fallen-back/shifted wall clock.
        assert client.post(f"/api/tasks/{tid}/update", json={"status": "review"}).status_code == 200
        monkeypatch.setattr(taskreview, "now_iso", lambda: "2027-10-30T20:20:00-05:00")
        verdict = client.post(
            f"/api/tasks/{tid}/verdict",
            json={
                "request_id": "verdict-dst",
                "expected_submission_id": sub_id,
                "action": "send_back",
                "comment": "Check timezone handling",
            },
        )
        assert verdict.status_code == 200, verdict.text

        # Both task_agent_state.csv (transition_kind='send_back') AND task_events.csv
        # (review -> doing) recorded this verdict; covered_event_ids deduplicates it
        # without comparing timestamps, yielding 1 (legacy) + 1 (4D send_back) == 2!
        tasks_resp = client.get("/api/tasks", params={"project": "ALPHA"}).json()["tasks"]
        enriched = next(t for t in tasks_resp if t["id"] == tid)
        assert enriched["auto_complexity"]["returns_n"] == 2
        assert enriched["auto_complexity"]["level"] == "complex"

        # Without the legacy event, returns_n is strictly 1 (never 2 from double-counting).
        tid_only_4d = make_task(client, "Pure 4D DST task", project="ALPHA", status="review")
        monkeypatch.setattr(taskreview, "now_iso", lambda: "2027-10-31T02:50:00")
        rep2 = client.post(
            f"/api/tasks/{tid_only_4d}/report",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1", "request_id": "rep-dst-2", "summary": "Done"},
        )
        monkeypatch.setattr(taskreview, "now_iso", lambda: "2027-10-31T02:20:00")
        v2 = client.post(
            f"/api/tasks/{tid_only_4d}/verdict",
            json={
                "request_id": "verdict-dst-2",
                "expected_submission_id": rep2.json()["submission_id"],
                "action": "send_back",
                "comment": "Fallen back clock",
            },
        )
        assert v2.status_code == 200
        detail2 = client.get(f"/api/tasks/{tid_only_4d}").json()["metadata"]
        assert detail2["auto_complexity"]["returns_n"] == 1


# ---------------------------------------------------------------------------
# Test D: Replay ordering (CAS seq) and single-task .corrupt.json quarantine + /api/doctor
# ---------------------------------------------------------------------------


def test_d_replay_ordering_and_corrupt_op_quarantine_in_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        tk_replay = make_task(client, "Replay ordering task", project="ALPHA")
        tk_bad = make_task(client, "Corrupt op task", project="ALPHA")
        tk_good = make_task(client, "Healthy sibling task", project="ALPHA")

        # Simulate crash right after writing committed_intent (before projecting seq=1 to task_agent_state.csv).
        real_apply = taskreview._apply_op_projections

        def crash_before_projection(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(errno.ENOSPC, "simulated crash after committed_intent")

        monkeypatch.setattr(taskreview, "_apply_op_projections", crash_before_projection)
        crashed = client.post(
            f"/api/tasks/{tk_replay}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "move-seq1",
                "agent_status": "doing",
                "agent_substage": "working",
                "reason": "Claiming work",
            },
        )
        assert crashed.status_code == 507
        monkeypatch.setattr(taskreview, "_apply_op_projections", real_apply)
        assert not (root / taskreview.TASK_AGENT_STATE_CSV).exists()

        # Next takeover with stale expected_seq=0 MUST replay seq=1 first and reject with 409 (current_seq=1)!
        stale = client.post(
            f"/api/tasks/{tk_replay}/takeover",
            headers=_mcp_headers(),
            json={
                "agent_id": "ag-critic1",
                "request_id": "take-stale",
                "expected_seq": 0,
                "reason": "Stale takeover",
            },
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["current_seq"] == 1
        assert stale.json()["owner_agent"] == "cc-worker1"

        # Takeover with expected_seq=1 succeeds and writes seq=2.
        fresh = client.post(
            f"/api/tasks/{tk_replay}/takeover",
            headers=_mcp_headers(),
            json={
                "agent_id": "ag-critic1",
                "request_id": "take-fresh",
                "expected_seq": 1,
                "expected_owner": "cc-worker1",
                "reason": "Valid takeover after replay",
            },
        )
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["agent_state"]["seq"] == 2
        assert fresh.json()["agent_state"]["owner_agent"] == "ag-critic1"

        # Corrupt staged op on tk_bad -> quarantined to .corrupt.json, visible in /api/doctor,
        # blocks only tk_bad with 409 while tk_good continues working!
        bad_dir = taskreview.task_ops_root(root) / tk_bad
        bad_dir.mkdir(parents=True, exist_ok=True)
        (bad_dir / "op_broken123456.json").write_text("{corrupt json", encoding="utf-8")

        good_move = client.post(
            f"/api/tasks/{tk_good}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "good-move-1",
                "agent_status": "doing",
                "agent_substage": "verifying",
                "reason": "Sibling task unaffected",
            },
        )
        assert good_move.status_code == 200, good_move.text
        assert (bad_dir / "op_broken123456.corrupt.json").is_file()

        bad_move = client.post(
            f"/api/tasks/{tk_bad}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "bad-move-1",
                "agent_status": "doing",
                "reason": "Blocked by quarantine",
            },
        )
        assert bad_move.status_code == 409
        assert "op_broken123456" in bad_move.json()["detail"]

        doc_report = client.get("/api/doctor").json()
        corrupt_issues = [i for i in doc_report["issues"] if i["kind"] == "corrupt-task-op"]
        assert len(corrupt_issues) == 1
        assert corrupt_issues[0]["id"] == tk_bad


# ---------------------------------------------------------------------------
# Test E (Condition 1): ENOSPC at step 4 of task_report + #think delta-projection
# ---------------------------------------------------------------------------


def test_e_enospc_on_task_report_tasks_csv_then_think_adopt_replays_without_false_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store: ViewStore = _store_of(client)
        tid = make_task(client, "ENOSPC delta projection task", project="ALPHA", status="doing")
        (root / thinklib.STATE).write_text('{"since":"2026-12-10T09:00:00"}', encoding="utf-8")

        # Simulate ENOSPC specifically when _project_task_delta tries to rewrite tasks.csv!
        # At that point: <op_id>.json is in stage 'note_bound', handover note + items + agent_state
        # are already persisted, and tasks.csv has NOT been updated yet.
        real_delta = taskreview._project_task_delta

        def enospc_on_delta(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device during tasks.csv delta projection")

        monkeypatch.setattr(taskreview, "_project_task_delta", enospc_on_delta)
        enospc_resp = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-enospc-1",
                "summary": "Finished work before ENOSPC",
                "leftovers": ["Follow-up cleanup"],
            },
        )
        assert enospc_resp.status_code == 507

        # Verify stage is unfinished ('note_bound') and no .corrupt.json exists.
        op_files = list((taskreview.task_ops_root(root) / tid).glob("op_*.json"))
        assert len(op_files) == 1
        assert json.loads(op_files[0].read_text(encoding="utf-8"))["stage"] == "note_bound"

        # Operator types #think on the same task while ENOSPC on task_ops delta still persists
        # during thinklib.adopt's opportunistic replay attempt, OR after space frees up.
        # Even if thinklib.adopt writes think_at onto tasks.csv BEFORE _project_task_delta succeeds,
        # subsequent global resume_task_ops MUST complete without false quarantine and preserve think_at!
        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2026-12-10T10:00:00", "start working", "ready"),
                ("2026-12-10T10:10:00", f"#think {tid}", "ok"),
            ],
            session_ref="sess-w1",
            stamp_session=True,
        )
        store.rebuild()
        adopted = thinklib.adopt(store)
        assert any(r["task_id"] == tid and r["result"] == "set" for r in adopted)
        assert next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)["think_at"] != ""

        # Now disk space is freed: global resume_task_ops runs!
        monkeypatch.setattr(taskreview, "_project_task_delta", real_delta)
        assert taskreview.resume_task_ops(store) is True

        # Zero false quarantine!
        assert list((taskreview.task_ops_root(root) / tid).glob("*.corrupt.json")) == []
        assert json.loads(op_files[0].read_text(encoding="utf-8"))["stage"] == "projected"

        # Both think_at AND task_report's fields are intact on tasks.csv!
        final_row = next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)
        assert final_row["think_at"] != ""
        assert final_row["agent_done_by"] == "cc-worker1"
        assert final_row["agent_done_note"] == "Finished work before ENOSPC"
        assert final_row["handover_note_id"].startswith("nt_")
        assert doctorlib.check(store)["ok"] is True


# ---------------------------------------------------------------------------
# Test F (Condition 2): Bounded backup.BUSY -> fast 503 + idempotent retry
# ---------------------------------------------------------------------------


def test_f_held_backup_busy_returns_fast_503_and_retry_creates_single_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root)
    monkeypatch.setattr(taskreview, "TASK_BACKUP_BUSY_TIMEOUT_S", 0.05)

    with _operator_client(root) as client:
        tid = make_task(client, "Backup busy target", project="ALPHA", status="doing")

        held = threading.Event()
        release = threading.Event()

        def hold_backup() -> None:
            with backup.BUSY:
                held.set()
                release.wait(timeout=LOCK_WAIT_TIMEOUT_S)

        holder = threading.Thread(target=hold_backup)
        holder.start()
        try:
            assert held.wait(timeout=LOCK_WAIT_TIMEOUT_S)
            r503 = client.post(
                f"/api/tasks/{tid}/report",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": "rep-during-backup",
                    "summary": "Report during active backup",
                },
            )
            # The refusal came while the backup still held BUSY: the write did not wait it out.
            assert holder.is_alive() and not release.is_set()
            assert r503.status_code == 503, r503.text
            assert r503.headers.get("Retry-After") == "2"
        finally:
            release.set()
            holder.join(timeout=LOCK_WAIT_TIMEOUT_S)

        # Client retries twice with the exact same request_id after backup.BUSY is released.
        r1 = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-during-backup",
                "summary": "Report during active backup",
            },
        )
        assert r1.status_code == 200, r1.text
        r2 = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-during-backup",
                "summary": "Report during active backup",
            },
        )
        assert r2.status_code == 200 and r2.json().get("existing") is True
        assert r1.json()["submission_id"] == r2.json()["submission_id"]

        states = [r for r in read_rows(root / taskreview.TASK_AGENT_STATE_CSV) if r["task_id"] == tid]
        assert len(states) == 1


# ---------------------------------------------------------------------------
# Test G: 4D rules — priority normalization & tags, looping Review, asymmetric Human attention
# ---------------------------------------------------------------------------


def test_g_4d_priority_tags_looping_review_and_human_attention_rules(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store: ViewStore = _store_of(client)

        # 1. Legacy high/med/low read-side priority_queue + input normalization.
        t_high = make_task(client, "Legacy high", project="ALPHA", priority="high")
        t_low = make_task(client, "Legacy low", project="ALPHA", priority="low")
        t_empty = make_task(client, "Default empty", project="ALPHA")

        # Write a raw pre-migration 'med' directly into tasks.csv to verify read compatibility.
        ent = ENTITIES["task"]

        def inject_raw_med(rows: list[dict[str, str]]) -> bool:
            for r in rows:
                if r["id"] == t_empty:
                    r["priority"] = "med"
                    return True
            return False

        rewrite_rows(root / ent.csv, ent.columns, inject_raw_med)
        store.rebuild()

        by_id = {t["id"]: t for t in client.get("/api/tasks", params={"project": "ALPHA"}).json()["tasks"]}
        assert by_id[t_high]["priority"] == "p1" and by_id[t_high]["priority_queue"] == "p1"
        assert by_id[t_low]["priority"] == "p3" and by_id[t_low]["priority_queue"] == "p3"
        assert by_id[t_empty]["priority"] == "med" and by_id[t_empty]["priority_queue"] == "p2"
        assert by_id[t_high]["effective_origin"] == "human"

        # 2. #now-todo -> p2, #now-todo-p1 -> p1, #now-todo-p3 -> p3, #now-next -> todo+p1,
        #    #now-backlog -> todo+p3, and short #p1 tk_… tag without conflicting with {lane}.
        (root / nowlib.STATE).write_text('{"since":"2026-12-10T09:00:00"}', encoding="utf-8")
        (root / taskreview.PRIORITY_STATE).write_text('{"since":"2026-12-10T09:00:00"}', encoding="utf-8")
        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2026-12-10T10:00:00", "start working", "ready"),
                ("2026-12-10T10:02:00", "#now-todo {Backend} Plain todo card", "filed"),
                ("2026-12-10T10:03:00", "#now-todo-p1 {Backend} Urgent p1 card", "filed"),
                ("2026-12-10T10:04:00", "#now-todo-p3 Low priority p3 card", "filed"),
                ("2026-12-10T10:05:00", "#now-next Legacy next becomes todo p1", "filed"),
                ("2026-12-10T10:06:00", "#now-backlog Legacy backlog becomes todo p3", "filed"),
                ("2026-12-10T10:07:00", f"#p1 {t_low}", "bumped"),
            ],
            session_ref="sess-w1",
            stamp_session=True,
        )
        store.rebuild()

        board = client.get("/api/tasks", params={"project": "ALPHA"}).json()["tasks"]
        by_title = {t["title"]: t for t in board}
        assert by_title["Plain todo card"]["status"] == "todo"
        assert by_title["Plain todo card"]["priority"] == "p2"
        assert by_title["Plain todo card"]["lane"] == "Backend"
        assert by_title["Plain todo card"]["effective_origin"] == "human"

        assert by_title["Urgent p1 card"]["status"] == "todo"
        assert by_title["Urgent p1 card"]["priority"] == "p1"
        assert by_title["Urgent p1 card"]["lane"] == "Backend"

        assert by_title["Low priority p3 card"]["status"] == "todo"
        assert by_title["Low priority p3 card"]["priority"] == "p3"

        assert by_title["Legacy next becomes todo p1"]["status"] == "todo"
        assert by_title["Legacy next becomes todo p1"]["priority"] == "p1"

        assert by_title["Legacy backlog becomes todo p3"]["status"] == "todo"
        assert by_title["Legacy backlog becomes todo p3"]["priority"] == "p3"

        # #p1 tk_… bumped t_low to p1!
        by_id_after = {t["id"]: t for t in board}
        assert by_id_after[t_low]["priority"] == "p1"

        # Agent's own #task defaults to origin='agent', priority='p2', and agent can update priority on its own card.
        ag_card = client.post(
            "/api/tasks",
            headers=_mcp_headers(),
            json={
                "project": "ALPHA",
                "agent_id": "cc-worker1",
                "created_date": "2612-10",
                "created_time": "10:15",
                "title": "Agent internal refactor",
                "status": "agent",
                "tags": "ag_debt",
            },
        )
        assert ag_card.status_code == 201, ag_card.text
        ag_tid = ag_card.json()["metadata"]["id"]
        assert ag_card.json()["metadata"]["priority"] == "p2"
        assert ag_card.json()["metadata"]["origin"] == "agent"
        upd_own = client.post(
            f"/api/tasks/{ag_tid}/update",
            headers=_mcp_headers(),
            json={"actor": "cc-worker1", "priority": "p3"},
        )
        assert upd_own.status_code == 200, upd_own.text
        assert upd_own.json()["task"]["priority"] == "p3"

        # 3. Looping Review invariant: ball == 'operator' or open questions NEVER stay in 'doing'!
        mv_ball = client.post(
            f"/api/tasks/{t_high}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "mv-loop-1",
                "agent_status": "doing",
                "agent_substage": "working",
                "ball": "operator",
                "reason": "Need product decision on edge case",
                "questions": ["Should expired links redirect or 404?"],
            },
        )
        assert mv_ball.status_code == 200, mv_ball.text
        assert mv_ball.json()["agent_state"]["agent_status"] == "review"
        assert mv_ball.json()["agent_state"]["agent_substage"] == "to_launch"
        assert mv_ball.json()["agent_state"]["ball"] == "operator"
        assert len(mv_ball.json()["open_items"]) == 1

        # 4. Human attention floor ('may_need' for human origin without #easy) & asymmetric escalation.
        assert by_id_after[t_high]["effective_human_attention"] == "may_need"
        ag_meta = client.get(f"/api/tasks/{ag_tid}").json()["metadata"]
        assert ag_meta["effective_human_attention"] == "internal"

        # Agent cannot set human task to 'internal' without #easy.
        floor_refused = client.post(
            f"/api/tasks/{t_high}/assess",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "assess-floor",
                "human_attention": "internal",
            },
        )
        assert floor_refused.status_code == 422

        # Worker sets complexity='simple', critic disputes to 'complex' WITHOUT comment -> 422; WITH comment -> 200 ('critical').
        a1 = client.post(
            f"/api/tasks/{t_high}/assess",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "assess-1",
                "complexity": "simple",
            },
        )
        assert a1.status_code == 200

        dispute_no_comment = client.post(
            f"/api/tasks/{t_high}/assess",
            headers=_mcp_headers(),
            json={
                "agent_id": "ag-critic1",
                "request_id": "assess-dispute-bad",
                "complexity": "complex",
            },
        )
        assert dispute_no_comment.status_code == 422

        dispute_ok = client.post(
            f"/api/tasks/{t_high}/assess",
            headers=_mcp_headers(),
            json={
                "agent_id": "ag-critic1",
                "request_id": "assess-dispute-ok",
                "complexity": "complex",
                "human_attention": "critical",
                "comment": "Touches cross-process migration and public schema.",
            },
        )
        assert dispute_ok.status_code == 200
        assert dispute_ok.json()["effective_human_attention"] == "critical"

        # Agent/critic CANNOT lower critical downward -> 422!
        lower_by_agent = client.post(
            f"/api/tasks/{t_high}/assess",
            headers=_mcp_headers(),
            json={
                "agent_id": "ag-critic1",
                "request_id": "assess-lower-bad",
                "human_attention": "may_need",
                "comment": "Trying to lower critical as critic",
            },
        )
        assert lower_by_agent.status_code == 422

        # Operator CAN lower critical to may_need via Control Center verdict (set_attention)!
        op_lower = client.post(
            f"/api/tasks/{t_high}/verdict",
            json={
                "request_id": "op-set-att",
                "action": "set_attention",
                "human_attention": "may_need",
                "comment": "Reviewed design; normal attention is fine.",
            },
        )
        assert op_lower.status_code == 200, op_lower.text
        assert op_lower.json()["effective_human_attention"] == "may_need"

        # An agent's internal task without a commit does not close itself: this project has no repository.
        ag_rep = client.post(
            f"/api/tasks/{ag_tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "ag-auto-close",
                "summary": "Internal refactor done",
            },
        )
        assert ag_rep.status_code == 200, ag_rep.text
        assert ag_rep.json()["agent_state"]["agent_status"] == "review"
        assert ag_rep.json()["agent_state"]["transition_kind"] == "report_done"


# ---------------------------------------------------------------------------
# Lifecycle & Integration: legacy sub_leg_…, batch-verdict, delete/restore, backup tar
# ---------------------------------------------------------------------------


def test_legacy_submission_retirement_batch_verdict_and_archive_roundtrips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import msgdeliver

    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store: ViewStore = _store_of(client)

        # 1. Pre-migration legacy task in review with agent_done_by (no rows in task_agent_state.csv).
        tk_leg = make_task(client, "Pre-migration handover", project="ALPHA", status="review")
        ent = ENTITIES["task"]

        def stamp_legacy_report(rows: list[dict[str, str]]) -> bool:
            for r in rows:
                if r["id"] == tk_leg:
                    r["agent_done_by"] = "cc-worker1"
                    r["agent_done_at"] = "2026-12-09T18:00:00"
                    r["agent_done_note"] = "Shipped before 4D migration"
                    return True
            return False

        rewrite_rows(root / ent.csv, ent.columns, stamp_legacy_report)
        store.rebuild()

        leg_meta = client.get(f"/api/tasks/{tk_leg}").json()["metadata"]
        assert leg_meta["agent_state"]["seq"] == 0
        leg_sub_id = leg_meta["agent_state"]["submission_id"]
        assert leg_sub_id.startswith("sub_leg_")

        # 2. Second task with structured question + leftover, plus a #think-locked task for batch-verdict.
        tk_items = make_task(client, "Handover with leftovers", project="ALPHA", status="review")
        rep_items = client.post(
            f"/api/tasks/{tk_items}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-items-1",
                "summary": "Core feature complete",
                "leftovers": ["Add CSV export button", "Document CLI flag"],
            },
        )
        assert rep_items.status_code == 200
        sub_items = rep_items.json()["submission_id"]
        open_items = client.get(f"/api/tasks/{tk_items}").json()["metadata"]["open_items"]
        assert len(open_items) == 2

        # Batch verdict: accept tk_leg (retiring sub_leg_…), accept tk_items while spawning
        # a new_task + think_task from its leftovers, and reject a stale submission without aborting!
        tk_stale = make_task(client, "Stale batch item", project="ALPHA", status="review")
        batch = client.post(
            "/api/tasks/batch-verdict",
            json={
                "request_id": "batch-v1",
                "items": [
                    {"task_id": tk_leg, "expected_submission_id": leg_sub_id, "action": "accept_to_done"},
                    {
                        "task_id": tk_items,
                        "expected_submission_id": sub_items,
                        "action": "accept_to_done",
                        "comment": "Great job!",
                        "item_resolutions": [
                            {"item_id": open_items[0]["item_id"], "resolution": "new_task", "comment": "Wave 2"},
                            {"item_id": open_items[1]["item_id"], "resolution": "think_task"},
                        ],
                    },
                    {"task_id": tk_stale, "expected_submission_id": "sub_nonexistent", "action": "accept_to_done"},
                ],
            },
        )
        assert batch.status_code == 200, batch.text
        bdata = batch.json()
        assert bdata["committed_n"] == 2 and bdata["rejected_n"] == 1
        assert bdata["results"][tk_stale]["code"] == "stale_submission"
        spawned = bdata["results"][tk_items]["spawned_tasks"]
        assert len(spawned) == 2

        # Across store.rebuild(), sub_leg_… stays retired (seq=1, agent_status='done', submission_id='').
        store.rebuild()
        leg_after = client.get(f"/api/tasks/{tk_leg}").json()["metadata"]
        assert leg_after["status"] == "done"
        assert leg_after["agent_state"]["seq"] == 1
        assert leg_after["agent_state"]["agent_status"] == "done"
        assert leg_after["agent_state"]["submission_id"] == ""

        # Verify spawned think_task has think_at set.
        sp_think = client.get(f"/api/tasks/{spawned[1]}").json()["metadata"]
        assert sp_think["think_at"] != ""
        assert sp_think["effective_human_attention"] == "critical"

        # 3. Single-task delete + restore preserves 4D state, assessments, handover items, and task_ops!
        del_resp = client.post(f"/api/tasks/{tk_items}/delete")
        assert del_resp.status_code == 200, del_resp.text
        trash_path = Path(del_resp.json()["trash"])
        assert client.get(f"/api/tasks/{tk_items}").status_code == 404
        assert not any(r["task_id"] == tk_items for r in read_rows(root / taskreview.TASK_HANDOVER_ITEMS_CSV))

        tasks_extra.restore_deleted_task(store, trash_path)
        restored_meta = client.get(f"/api/tasks/{tk_items}").json()["metadata"]
        assert restored_meta["agent_state"]["agent_status"] == "done"
        assert any(r["task_id"] == tk_items for r in read_rows(root / taskreview.TASK_HANDOVER_ITEMS_CSV))

        # 4. Backup with an unfinished committed_intent replays it before archiving!
        tk_bkp = make_task(client, "Unfinished op before backup", project="ALPHA")
        op_rec = {
            "op_id": "op_backup_replay_0001",
            "op_kind": "agent_move",
            "task_id": tk_bkp,
            "seq": 1,
            "accepted_at_ns": 100,
            "at": "2026-12-10T12:00:00",
            "payload_hash": "hash1",
            "stage": "committed_intent",
            "state_rows": [{
                **{c: "" for c in taskreview.TASK_AGENT_STATE_COLUMNS},
                "id": taskreview.state_id_for(tk_bkp, "op_backup_replay_0001"),
                "task_id": tk_bkp,
                "seq": "1",
                "op_id": "op_backup_replay_0001",
                "at": "2026-12-10T12:00:00",
                "actor": "cc-worker1",
                "transition_kind": "claim",
                "agent_status": "doing",
                "agent_substage": "working",
                "reason": "Replayed by backup",
                "owner_agent": "cc-worker1",
                "role": "working",
                "ball": "agent",
            }],
            "handover_item_rows": [],
            "assessment_rows": [],
            "spawned_tasks": [],
            "task_changes": {},
            "event_rows": [],
            "response": {"task_id": tk_bkp},
        }
        op_file = taskreview.task_ops_root(root) / tk_bkp / "op_backup_replay_0001.json"
        op_file.parent.mkdir(parents=True, exist_ok=True)
        op_file.write_text(json.dumps(op_rec), encoding="utf-8")

        backup_dir = tmp_path / "backups"
        archive = backup.create(root, backup_dir, kind="manual", label="4d-test")
        assert archive.path is not None and archive.path.is_file()

        extracted = tmp_path / "extracted"
        extracted.mkdir()
        with tarfile.open(archive.path, "r:gz") as tar:
            tar.extractall(extracted, filter="data")
        restored_root = extracted / backup.ARCHIVE_ROOT
        ext_store = ViewStore(restored_root)
        assert doctorlib.check(ext_store)["ok"] is True
        ext_states = [r for r in read_rows(restored_root / taskreview.TASK_AGENT_STATE_CSV) if r["task_id"] == tk_bkp]
        assert len(ext_states) == 1 and ext_states[0]["reason"] == "Replayed by backup"

        # 5. Project delete + restore moves and restores all 4D ledgers and task_ops folders cleanly.
        proj_del = project_admin.delete_project_data(store, "ALPHA")
        assert proj_del["moved"].get("task_agent_state", 0) >= 1
        assert read_rows(root / taskreview.TASK_AGENT_STATE_CSV) == []
        project_admin.restore_project_archive(store, Path(proj_del["trash"]))
        assert any(r["task_id"] == tk_bkp for r in read_rows(root / taskreview.TASK_AGENT_STATE_CSV))
        assert doctorlib.check(store)["ok"] is True


# ---------------------------------------------------------------------------
# Round 2 regression tests: cycle-free lock order + batch-verdict crash replay
# + undo-verdict security/set_attention/staleness + board/chat 1-to-1 sync
# + state SHA attention parity
# ---------------------------------------------------------------------------


def test_lock_order_concurrent_write_adoption_and_board_read_no_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store: ViewStore = _store_of(client)
        tid_think = make_task(client, "Think lock target", project="ALPHA", status="todo")
        tid_move = make_task(client, "Writer move target", project="ALPHA", status="doing")

        (root / thinklib.STATE).write_text('{"since":"2026-12-10T09:00:00"}', encoding="utf-8")
        (root / taskreview.PRIORITY_STATE).write_text('{"since":"2026-12-10T09:00:00"}', encoding="utf-8")
        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2026-12-10T10:00:00", "start working", "ready"),
                ("2026-12-10T10:05:00", f"#think {tid_think}", "noted"),
                ("2026-12-10T10:06:00", f"#p1 {tid_move}", "bumped"),
            ],
            session_ref="sess-w1",
            stamp_session=True,
        )
        store.rebuild()

        writer_in_domain = threading.Event()
        reader_started = threading.Event()
        real_adopt_marks = taskreview._adopt_pending_chat_marks

        def coordinated_adopt_marks(st: ViewStore) -> None:
            writer_in_domain.set()
            reader_started.wait(timeout=0.1)
            real_adopt_marks(st)

        monkeypatch.setattr(taskreview, "_adopt_pending_chat_marks", coordinated_adopt_marks)

        def do_write() -> Any:
            return client.post(
                f"/api/tasks/{tid_move}/agent-move",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": "mv-lock-order",
                    "agent_status": "doing",
                    "agent_substage": "working",
                    "reason": "Testing lock hierarchy",
                },
            )

        def do_read() -> Any:
            assert writer_in_domain.wait(timeout=LOCK_WAIT_TIMEOUT_S)
            reader_started.set()
            return client.get("/api/tasks", params={"project": "ALPHA"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            fw = pool.submit(do_write)
            fr = pool.submit(do_read)
            # A deadlock shows as a future that never answers.
            rw = fw.result(timeout=LOCK_WAIT_TIMEOUT_S)
            rr = fr.result(timeout=LOCK_WAIT_TIMEOUT_S)

        assert rw.status_code == 200, rw.text
        assert rr.status_code == 200, rr.text
        # The read started while the writer was inside the task domain, and both finished.
        assert writer_in_domain.is_set() and reader_started.is_set()


def test_batch_verdict_crash_before_and_after_batch_receipt_replays_cleanly_and_flushes_outbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import msgdeliver

    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))

    # Case 1: ENOSPC right when writing _batches/<batch_op_id>.json (after per-task ops are written).
    root1 = tmp_path / "batch_crash_before_receipt"
    _seed_project_and_agents(root1)
    with _operator_client(root1) as client:
        t1 = make_task(client, "Batch crash T1", project="ALPHA", status="review")
        t2 = make_task(client, "Batch crash T2", project="ALPHA", status="review")
        sub1 = client.post(
            f"/api/tasks/{t1}/report",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1", "request_id": "bcr-1", "summary": "Done 1"},
        ).json()["submission_id"]
        sub2 = client.post(
            f"/api/tasks/{t2}/report",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1", "request_id": "bcr-2", "summary": "Done 2"},
        ).json()["submission_id"]

        real_write_json = taskreview.atomic_write_json

        def fail_on_batch_receipt(path: Path, data: Any, **kwargs: Any) -> None:
            if "_batches" in path.parts:
                raise OSError(errno.ENOSPC, "disk full before batch receipt")
            real_write_json(path, data, **kwargs)

        payload = {
            "request_id": "batch-crash-retry-1",
            "items": [
                {"task_id": t1, "expected_submission_id": sub1, "action": "accept_to_done"},
                {"task_id": t2, "expected_submission_id": sub2, "action": "send_back", "comment": "Please add test"},
            ],
        }
        with monkeypatch.context() as mp:
            mp.setattr(taskreview, "atomic_write_json", fail_on_batch_receipt)
            r_fail = client.post("/api/tasks/batch-verdict", json=payload)
            assert r_fail.status_code == 507

        r_retry = client.post("/api/tasks/batch-verdict", json=payload)
        assert r_retry.status_code == 200, r_retry.text
        body = r_retry.json()
        assert body["committed_n"] == 2 and body["rejected_n"] == 0
        assert body["results"][t1]["ok"] is True
        assert body["results"][t2]["ok"] is True

        inbox = client.post(
            "/api/messages/inbox?recent=20",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1"},
        ).json()
        assert len(inbox["unread"]) == 1
        assert next(r for r in read_rows(root1 / "tasks.csv") if r["id"] == t2)["review_outbox"] == ""

    # Case 2: Crash AFTER _batches/<batch_op_id>.json is written, BEFORE flush_review_outbox runs.
    root2 = tmp_path / "batch_crash_before_flush"
    _seed_project_and_agents(root2)
    with _operator_client(root2) as client:
        t3 = make_task(client, "Batch crash T3", project="ALPHA", status="review")
        sub3 = client.post(
            f"/api/tasks/{t3}/report",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1", "request_id": "bcr-3", "summary": "Done 3"},
        ).json()["submission_id"]

        payload2 = {
            "request_id": "batch-crash-retry-2",
            "items": [
                {"task_id": t3, "expected_submission_id": sub3, "action": "send_back", "comment": "Fix edge case"},
            ],
        }
        with monkeypatch.context() as mp:
            mp.setattr(taskreview, "flush_review_outbox", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom before flush")))
            with pytest.raises(RuntimeError, match="boom before flush"):
                client.post("/api/tasks/batch-verdict", json=payload2)

        assert next(r for r in read_rows(root2 / "tasks.csv") if r["id"] == t3)["review_outbox"] != ""
        r_replay = client.post("/api/tasks/batch-verdict", json=payload2)
        assert r_replay.status_code == 200 and r_replay.json().get("existing") is True
        assert next(r for r in read_rows(root2 / "tasks.csv") if r["id"] == t3)["review_outbox"] == ""
        inbox2 = client.post(
            "/api/messages/inbox?recent=20",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1"},
        ).json()
        assert len(inbox2["unread"]) == 1


def test_undo_verdict_blocks_path_traversal_handles_set_attention_and_refuses_stale_double_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import msgdeliver

    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        tk_victim = make_task(client, "Victim task", project="ALPHA", status="doing")
        tk_other = make_task(client, "Other task", project="ALPHA", status="review")

        # Give tk_victim a task_ops folder so relative '../' path exists on disk.
        client.post(
            f"/api/tasks/{tk_victim}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "vic-mv-1",
                "agent_status": "doing",
                "agent_substage": "working",
                "reason": "Working on victim",
            },
        )
        sub_other = client.post(
            f"/api/tasks/{tk_other}/report",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1", "request_id": "oth-rep-1", "summary": "Other done"},
        ).json()["submission_id"]
        v_other = client.post(
            f"/api/tasks/{tk_other}/verdict",
            json={
                "request_id": "oth-verdict-1",
                "expected_submission_id": sub_other,
                "action": "send_back",
                "comment": "Return other",
            },
        ).json()
        op_other = v_other["op_id"]

        # (a) Path traversal attempt via '../' must be refused with 422 and leave tk_victim untouched.
        trav = client.post(
            f"/api/tasks/{tk_victim}/undo-verdict",
            json={"verdict_op_id": f"../{tk_other}/{op_other}", "request_id": "trav-1"},
        )
        assert trav.status_code == 422
        vic_meta = client.get(f"/api/tasks/{tk_victim}").json()["metadata"]
        assert vic_meta["agent_state"]["agent_status"] == "doing"
        assert vic_meta["agent_state"]["submission_id"] == ""

        # Foreign op file copied into a separate task folder (task_id mismatch) is quarantined/refused (409/422).
        tk_quar = make_task(client, "Quarantined mismatch task", project="ALPHA", status="doing")
        foreign_dir = taskreview.task_ops_root(root) / tk_quar
        foreign_dir.mkdir(parents=True, exist_ok=True)
        (foreign_dir / f"{op_other}.json").write_bytes(
            (taskreview.task_ops_root(root) / tk_other / f"{op_other}.json").read_bytes()
        )
        mismatch = client.post(
            f"/api/tasks/{tk_quar}/undo-verdict",
            json={"verdict_op_id": op_other, "request_id": "mismatch-1"},
        )
        assert mismatch.status_code in (409, 422)

        # (b) Undoing set_attention restores previous attention without writing bogus review state!
        v_att = client.post(
            f"/api/tasks/{tk_victim}/verdict",
            json={
                "request_id": "vic-set-att",
                "action": "set_attention",
                "human_attention": "critical",
                "comment": "Escalate to critical",
            },
        )
        assert v_att.status_code == 200
        att_op_id = v_att.json()["op_id"]
        assert client.get(f"/api/tasks/{tk_victim}").json()["metadata"]["effective_human_attention"] == "critical"

        u_att = client.post(
            f"/api/tasks/{tk_victim}/undo-verdict",
            json={"verdict_op_id": att_op_id, "request_id": "undo-att-1"},
        )
        assert u_att.status_code == 200, u_att.text
        vic_after_att_undo = client.get(f"/api/tasks/{tk_victim}").json()["metadata"]
        assert vic_after_att_undo["agent_state"]["agent_status"] == "doing"
        assert vic_after_att_undo["agent_state"]["submission_id"] == ""
        assert vic_after_att_undo["effective_human_attention"] == "may_need"

        # Second undo of set_attention with a different request_id -> 409!
        u_att_dup = client.post(
            f"/api/tasks/{tk_victim}/undo-verdict",
            json={"verdict_op_id": att_op_id, "request_id": "undo-att-2"},
        )
        assert u_att_dup.status_code == 409

        # (c) Double undo / stale undo on handover verdict:
        u1 = client.post(
            f"/api/tasks/{tk_other}/undo-verdict",
            json={"verdict_op_id": op_other, "request_id": "undo-oth-1"},
        )
        assert u1.status_code == 200
        # Exact same request_id replays idempotently:
        u1_replay = client.post(
            f"/api/tasks/{tk_other}/undo-verdict",
            json={"verdict_op_id": op_other, "request_id": "undo-oth-1"},
        )
        assert u1_replay.status_code == 200 and u1_replay.json().get("existing") is True
        # Second undo with a new request_id -> 409 Conflict!
        u2 = client.post(
            f"/api/tasks/{tk_other}/undo-verdict",
            json={"verdict_op_id": op_other, "request_id": "undo-oth-2"},
        )
        assert u2.status_code == 409


def test_board_accept_send_back_update_done_and_chat_done_sync_4d_agent_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import donelib, msgdeliver

    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *args: (False, "test inbox"))

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store: ViewStore = _store_of(client)

        def make_reported(title: str, req_key: str) -> tuple[str, dict[str, Any]]:
            tid = make_task(client, title, project="ALPHA", status="review")
            rep = client.post(
                f"/api/tasks/{tid}/report",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": req_key,
                    "summary": f"Completed {title}",
                    "leftovers": ["Follow-up item"],
                },
            )
            assert rep.status_code == 200
            row = client.get(f"/api/tasks/{tid}").json()["metadata"]
            stamp = taskreview.versioned_stamp(row)
            return tid, stamp

        # 1. POST /api/tasks/{id}/accept closes 4D agent_state and open_items!
        t_acc, stamp_acc = make_reported("Accept surface", "rep-surf-acc")
        r_acc = client.post(f"/api/tasks/{t_acc}/accept", json={"status": "review", "report": stamp_acc})
        assert r_acc.status_code == 200, r_acc.text
        m_acc = client.get(f"/api/tasks/{t_acc}").json()["metadata"]
        assert m_acc["status"] == "done"
        assert m_acc["agent_state"]["agent_status"] == "done"
        assert m_acc["agent_state"]["ball"] == ""
        assert m_acc["agent_state"]["submission_id"] == ""
        assert m_acc["open_items"] == []

        # 2. POST /api/tasks/{id}/send-back transitions 4D agent_state to doing/working and counts returns_n == 1!
        t_sb, stamp_sb = make_reported("Send-back surface", "rep-surf-sb")
        r_sb = client.post(
            f"/api/tasks/{t_sb}/send-back",
            json={"report": stamp_sb, "reason": "Needs extra check"},
        )
        assert r_sb.status_code == 200, r_sb.text
        m_sb = client.get(f"/api/tasks/{t_sb}").json()["metadata"]
        assert m_sb["status"] == "doing"
        assert m_sb["agent_state"]["agent_status"] == "doing"
        assert m_sb["agent_state"]["agent_substage"] == "working"
        assert m_sb["agent_state"]["ball"] == "agent"
        assert m_sb["agent_state"]["submission_id"] == ""
        assert m_sb["open_items"] == []
        assert m_sb["auto_complexity"]["returns_n"] == 1

        # 3. Dragging to Done on My board (POST /api/tasks/{id}/update) closes 4D agent_state!
        t_upd, _ = make_reported("Board drag Done", "rep-surf-upd")
        r_upd = client.post(f"/api/tasks/{t_upd}/update", json={"actor": "operator", "status": "done"})
        assert r_upd.status_code == 200
        m_upd = client.get(f"/api/tasks/{t_upd}").json()["metadata"]
        assert m_upd["agent_state"]["agent_status"] == "done"
        assert m_upd["agent_state"]["submission_id"] == ""
        assert m_upd["open_items"] == []

        # 4. #done in chat (donelib.adopt) closes 4D agent_state!
        t_chat, _ = make_reported("Chat #done surface", "rep-surf-chat")
        (root / donelib.STATE).write_text('{"since":"2026-12-10T09:00:00"}', encoding="utf-8")
        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2026-12-10T10:00:00", f"working on {t_chat}", "ok"),
                ("2026-12-10T10:30:00", f"#done {t_chat}", "closed"),
            ],
            session_ref="sess-w1",
            stamp_session=True,
        )
        store.rebuild()
        donelib.adopt(store)
        m_chat = client.get(f"/api/tasks/{t_chat}").json()["metadata"]
        assert m_chat["status"] == "done"
        assert m_chat["agent_state"]["agent_status"] == "done"
        assert m_chat["agent_state"]["submission_id"] == ""
        assert m_chat["open_items"] == []


def test_state_sha_claims_propagate_to_write_side_assess_and_report_attention_floor(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        # 1. Human #easy task with unreachable SHA in task_agent_move -> critical on BOTH read and write (assess 422)!
        t_easy = make_task(client, "Easy human with unverified SHA", project="ALPHA", status="doing")
        assert client.post(f"/api/tasks/{t_easy}/easy", json={"actor": "operator", "marked": True}).status_code == 200
        assert client.post(
            f"/api/tasks/{t_easy}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "mv-sha-easy",
                "agent_status": "doing",
                "agent_substage": "verifying",
                "sha": "deadbeef123456",
                "reason": "Sent to critic",
            },
        ).status_code == 200

        meta_easy = client.get(f"/api/tasks/{t_easy}").json()["metadata"]
        assert meta_easy["auto_complexity"]["git_unavailable"] is True
        assert meta_easy["effective_human_attention"] == "critical"

        # Agent attempt to lower critical to internal must be refused with 422!
        r_assess = client.post(
            f"/api/tasks/{t_easy}/assess",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "assess-sha-easy",
                "human_attention": "internal",
            },
        )
        assert r_assess.status_code == 422

        # 2. Agent-origin #task with unreachable SHA in task_agent_move -> critical, so task_report MUST NOT auto_close_internal!
        ag_card = client.post(
            "/api/tasks",
            headers=_mcp_headers(),
            json={
                "project": "ALPHA",
                "agent_id": "cc-worker1",
                "created_date": "2612-10",
                "created_time": "11:00",
                "title": "Agent task with unverified SHA",
                "tags": "ag_bug",
            },
        )
        assert ag_card.status_code == 201
        ag_tid = ag_card.json()["metadata"]["id"]
        assert client.post(
            f"/api/tasks/{ag_tid}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "mv-sha-ag",
                "agent_status": "doing",
                "agent_substage": "working",
                "sha": "cafebabe987654",
                "reason": "Committed on unmerged branch",
            },
        ).status_code == 200

        rep_ag = client.post(
            f"/api/tasks/{ag_tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-sha-ag",
                "summary": "Fixed bug on branch",
            },
        )
        assert rep_ag.status_code == 200, rep_ag.text
        assert rep_ag.json()["agent_state"]["agent_status"] == "review"
        assert rep_ag.json()["agent_state"]["agent_substage"] == "to_accept"
        assert rep_ag.json()["agent_state"]["transition_kind"] == "report_done"


def test_done_then_mandatory_task_report_keeps_card_closed_without_reopening_review(tmp_path: Path) -> None:
    from backend import donelib

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store = _store_of(client)
        donelib.since(store)

        tid = make_task(client, "Operator closes via #done then agent logs task_report", project="ALPHA", status="doing")
        r_pre = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-before-done",
                "summary": "Initial draft",
                "questions": ["Confirm edge behavior?"],
                "leftovers": ["Follow-up cleanup"],
            },
        )
        assert r_pre.status_code == 200, r_pre.text

        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2099-01-01T10:00:00", f"Working on {tid}", "done"),
                ("2099-01-01T10:15:00", f"#done {tid}", "closing"),
            ],
            stamp_session=True,
        )
        store.rebuild()
        done_res = client.get("/api/done-tags", params={"agent_id": "cc-worker1"})
        assert done_res.status_code == 200, done_res.text
        assert tid in [t["id"] for t in done_res.json()["tasks"]]
        assert "op: \"done\"" in done_res.json().get("next", "")

        # Now the agent executes the mandatory post-#done task_report!
        r_post = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-after-done",
                "summary": "Final shipped summary on closed card",
                "questions": ["Should not reopen as question"],
                "leftovers": ["Should not reopen as leftover"],
            },
        )
        assert r_post.status_code == 200, r_post.text
        body = r_post.json()
        assert body["handover_note_id"].startswith("nt_")
        assert body["agent_state"]["agent_status"] == "done"
        assert body["agent_state"]["agent_substage"] == ""
        assert body["agent_state"]["submission_id"] == ""
        assert body["agent_state"]["ball"] == ""
        assert body["agent_state"]["waiting_on"] == ""

        meta = client.get(f"/api/tasks/{tid}").json()["metadata"]
        assert meta["status"] == "done"
        assert meta["agent_state"]["agent_status"] == "done"
        assert meta["agent_state"]["agent_substage"] == ""
        assert meta["agent_state"]["submission_id"] == ""
        assert meta["agent_state"]["ball"] == ""
        assert meta["agent_state"]["waiting_on"] == ""
        assert meta["open_items"] == []

        ev_fields = [
            (r["field"], r["new_value"])
            for r in read_rows(root / "task_events.csv")
            if r["task_id"] == tid
        ]
        assert ("agent_report", "Final shipped summary on closed card") in ev_fields


def test_board_accept_crash_after_tasks_csv_recovers_4d_state_and_unlanded_intent_neutralizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import file_safety

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        # 1. Crash AFTER tasks.csv replaces on /accept (before project_staged_op):
        tid = make_task(client, "Accept crash after tasks.csv", project="ALPHA", status="doing")
        assert client.post(f"/api/tasks/{tid}/update", json={"actor": "operator", "auto_manage": "yes"}).status_code == 200
        rep = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-acc-crash",
                "summary": "Ready",
                "leftovers": ["Leftover item"],
            },
        )
        assert rep.status_code == 200
        sub_id = rep.json()["agent_state"]["submission_id"]
        assert sub_id.startswith("sub_")
        row_before = next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)

        real_project = taskreview.project_staged_op

        def crash_after_csv(store_arg: ViewStore, task_arg: str, op_arg: str) -> None:
            raise RuntimeError("simulated crash between tasks.csv replace and 4D projection")

        monkeypatch.setattr(taskreview, "project_staged_op", crash_after_csv)
        with pytest.raises(RuntimeError, match="simulated crash"):
            client.post(
                f"/api/tasks/{tid}/accept",
                json={
                    "actor": "operator",
                    "status": "review",
                    "report": {
                        "by": row_before["agent_done_by"],
                        "at": row_before["agent_done_at"],
                        "note": row_before["agent_done_note"],
                        "note_id": row_before["handover_note_id"],
                        "version": row_before["handover_note_version"],
                    },
                },
            )
        monkeypatch.setattr(taskreview, "project_staged_op", real_project)

        # Retry /accept returns 409 (already closed), and GET /api/tasks heals 4D state from staged op!
        retry_acc = client.post(
            f"/api/tasks/{tid}/accept",
            json={
                "actor": "operator",
                "status": "review",
                "report": {
                    "by": row_before["agent_done_by"],
                    "at": row_before["agent_done_at"],
                    "note": row_before["agent_done_note"],
                    "note_id": row_before["handover_note_id"],
                    "version": row_before["handover_note_version"],
                },
            },
        )
        assert retry_acc.status_code == 409

        listed = client.get("/api/tasks", params={"project": "ALPHA"}).json()["tasks"]
        item = next(t for t in listed if t["id"] == tid)
        assert item["status"] == "done"
        assert item["agent_state"]["agent_status"] == "done"
        assert item["agent_state"]["submission_id"] == ""
        assert item["open_items"] == []

        # 2. Opposite boundary: crash BEFORE tasks.csv replace must neutralize staged board_sync intent!
        t_unlanded = make_task(client, "Accept crash before tasks.csv replace", project="ALPHA", status="doing")
        assert client.post(f"/api/tasks/{t_unlanded}/update", json={"actor": "operator", "auto_manage": "yes"}).status_code == 200
        rep2 = client.post(
            f"/api/tasks/{t_unlanded}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-unlanded",
                "summary": "Still waiting",
                "questions": ["Keep open on failed replace?"],
            },
        )
        assert rep2.status_code == 200
        sub2 = rep2.json()["agent_state"]["submission_id"]
        row2 = next(r for r in read_rows(root / "tasks.csv") if r["id"] == t_unlanded)

        real_replace = file_safety.replace_file

        def fail_tasks_replace(src: Path, dst: Path, *args: Any, **kwargs: Any) -> None:
            if Path(dst).name == "tasks.csv":
                raise OSError("disk error before tasks.csv replace")
            real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(file_safety, "replace_file", fail_tasks_replace)
        with pytest.raises(OSError, match="disk error before tasks.csv replace"):
            client.post(
                f"/api/tasks/{t_unlanded}/accept",
                json={
                    "actor": "operator",
                    "status": "review",
                    "report": {
                        "by": row2["agent_done_by"],
                        "at": row2["agent_done_at"],
                        "note": row2["agent_done_note"],
                        "note_id": row2["handover_note_id"],
                        "version": row2["handover_note_version"],
                    },
                },
            )
        monkeypatch.setattr(file_safety, "replace_file", real_replace)

        meta2 = client.get(f"/api/tasks/{t_unlanded}").json()["metadata"]
        assert meta2["status"] == "review"
        assert meta2["agent_state"]["agent_status"] == "review"
        assert meta2["agent_state"]["submission_id"] == sub2
        assert len(meta2["open_items"]) == 1


def test_board_update_with_comment_and_request_id_crash_recovers_on_keyed_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        tid = make_task(client, "Keyed comment+done update crash", project="ALPHA", status="review")
        rep = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-keyed-upd",
                "summary": "Handed over",
                "leftovers": ["One leftover"],
            },
        )
        assert rep.status_code == 200
        assert rep.json()["agent_state"]["submission_id"].startswith("sub_")

        real_project = taskreview.project_staged_op

        def crash_on_project(store_arg: ViewStore, task_arg: str, op_arg: str) -> None:
            # Also remove the pre-staged op file to prove even pure replayed_comment heals!
            taskreview._op_path(store_arg.data_root, task_arg, op_arg).unlink(missing_ok=True)
            raise RuntimeError("crash after tasks.csv + comment_receipts before 4D sync")

        monkeypatch.setattr(taskreview, "project_staged_op", crash_on_project)
        payload = {
            "actor": "operator",
            "status": "done",
            "comment": "Closing with operator note",
            "request_id": "op-close-req-1",
        }
        with pytest.raises(RuntimeError, match="crash after tasks.csv"):
            client.post(f"/api/tasks/{tid}/update", json=payload)
        monkeypatch.setattr(taskreview, "project_staged_op", real_project)

        retry = client.post(f"/api/tasks/{tid}/update", json=payload)
        assert retry.status_code == 200, retry.text
        assert retry.json().get("existing") is True

        meta = client.get(f"/api/tasks/{tid}").json()["metadata"]
        assert meta["status"] == "done"
        assert meta["agent_state"]["agent_status"] == "done"
        assert meta["agent_state"]["submission_id"] == ""
        assert meta["open_items"] == []


def test_donelib_adopt_holds_task_domain_lock_and_recovers_after_done_csv_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import donelib

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store = _store_of(client)
        donelib.since(store)

        tid = make_task(client, "Done adopt lock & crash recovery", project="ALPHA", status="doing")
        rep = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-done-crash",
                "summary": "Ready for #done",
                "questions": ["Any note?"],
            },
        )
        assert rep.status_code == 200
        assert rep.json()["agent_state"]["submission_id"].startswith("sub_")

        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2099-01-01T10:00:00", f"Finish {tid}", "done"),
                ("2099-01-01T10:20:00", f"#done {tid}", "closed"),
            ],
            stamp_session=True,
        )
        store.rebuild()

        observed_lock_depths: list[int] = []
        real_csv_rewrite = donelib._csv_rewrite_rows

        def spy_csv_rewrite(path: Path, *args: Any, **kwargs: Any) -> bool:
            if Path(path).name in ("tasks.csv", "done.csv"):
                observed_lock_depths.append(taskreview.task_domain_depth(root))
            return real_csv_rewrite(path, *args, **kwargs)

        monkeypatch.setattr(donelib, "_csv_rewrite_rows", spy_csv_rewrite)

        # Skip immediate projection inside _finish_adopt_locked so done.csv settles while op_done_... stays staged!
        real_resume_if_pending = taskreview.resume_task_ops_if_pending
        skipped_once = False

        def skip_during_finish(store_arg: ViewStore, target_task_id: str = "") -> bool:
            nonlocal skipped_once
            if not skipped_once:
                skipped_once = True
                return False
            return real_resume_if_pending(store_arg, target_task_id=target_task_id)

        monkeypatch.setattr(taskreview, "resume_task_ops_if_pending", skip_during_finish)
        added = donelib.adopt(store)
        assert [r["task_id"] for r in added if r["result"] == "moved"] == [tid]
        assert observed_lock_depths and all(d >= 1 for d in observed_lock_depths)

        # Tag is already settled in done.csv (repeat adopt returns []), yet GET /api/tasks heals 4D state!
        monkeypatch.setattr(taskreview, "resume_task_ops_if_pending", real_resume_if_pending)
        listed = client.get("/api/tasks", params={"project": "ALPHA"}).json()["tasks"]
        card = next(t for t in listed if t["id"] == tid)
        assert card["status"] == "done"
        assert card["agent_state"]["agent_status"] == "done"
        assert card["agent_state"]["submission_id"] == ""
        assert card["open_items"] == []


def test_concurrent_donelib_adopt_preserves_moved_result_and_reopened_flag(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from backend import donelib

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store = _store_of(client)
        donelib.since(store)

        tid = make_task(client, "Concurrent #done adopt readers", project="ALPHA", status="doing")
        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2099-01-01T10:00:00", f"Working on {tid}", "done"),
                ("2099-01-01T10:10:00", f"#done {tid}", "closing"),
            ],
            stamp_session=True,
        )
        store.rebuild()

        barrier = threading.Barrier(2)

        def run_adopt() -> list[dict[str, str]]:
            barrier.wait(timeout=5.0)
            return donelib.adopt(store)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run_adopt(), range(2)))

        done_rows = [r for r in read_rows(root / "done.csv") if r["task_id"] == tid]
        assert [(r["task_id"], r["result"], r["from_status"]) for r in done_rows] == [
            (tid, "moved", "doing"),
        ]
        assert sum(len(batch) for batch in results) == 1

        # Reopening the card on the board must still register donelib.reopened == True!
        assert client.post(f"/api/tasks/{tid}/update", json={"actor": "operator", "status": "doing"}).status_code == 200
        assert donelib.reopened(store, tid) is True


def test_pre_4d_legacy_agent_and_now_cards_preserve_immutable_effective_origin(tmp_path: Path) -> None:
    from backend.entities import TASK_EVENT_COLUMNS

    root = tmp_path / "data"
    _seed_project_and_agents(root)
    with _operator_client(root) as client:
        store = _store_of(client)
        ent = ENTITIES["task"]

        def _blank_legacy_row(tid: str, *, agent_id: str, title: str, status: str) -> dict[str, str]:
            row = {col: "" for col in ent.columns}
            row.update(
                id=tid,
                created_date="2610-01",
                created_time="09:00",
                project="ALPHA",
                agent_id=agent_id,
                title=title,
                status=status,
                origin="",
            )
            return row

        t_ag_quiet = "tk_0000aa01"
        t_ag_comment = "tk_0000aa02"
        t_now_filed = "tk_0000bb01"
        t_now_ledger = "tk_0000bb02"

        for legacy_row in (
            _blank_legacy_row(t_ag_quiet, agent_id="cc-worker1", title="Synthetic legacy agent finding", status="agent"),
            _blank_legacy_row(t_ag_comment, agent_id="cc-worker1", title="Synthetic legacy agent finding with note", status="agent"),
            _blank_legacy_row(t_now_filed, agent_id="cc-worker1", title="Synthetic legacy now filed task", status="todo"),
            _blank_legacy_row(t_now_ledger, agent_id="cc-worker1", title="Synthetic legacy now ledger task", status="doing"),
        ):
            csvio.append_row(root / ent.csv, ent.columns, legacy_row)

        # Late agent comment on t_ag_comment; operator 'filed' birth verb on t_now_filed; now.csv row on t_now_ledger.
        csvio.append_row(
            root / "task_events.csv",
            TASK_EVENT_COLUMNS,
            {
                "event_id": "ev_0000aa0201",
                "task_id": t_ag_comment,
                "timestamp": "2026-10-02T10:00:00",
                "actor": "cc-worker1",
                "field": "comment",
                "old_value": "",
                "new_value": "(added)",
            },
        )
        csvio.append_row(
            root / "task_events.csv",
            TASK_EVENT_COLUMNS,
            {
                "event_id": "ev_0000bb0101",
                "task_id": t_now_filed,
                "timestamp": "2026-10-01T09:00:01",
                "actor": "operator",
                "field": "filed",
                "old_value": "",
                "new_value": "in the chat, with #now-todo (cc-worker1#2; written by cc-worker1)",
            },
        )
        csvio.append_row(
            root / nowlib.NOW_CSV,
            nowlib.NOW_COLUMNS,
            {
                "id": "nw_0000bb02",
                "task_id": t_now_ledger,
                "project": "ALPHA",
                "agent_id": "cc-worker1",
                "session_id": "sess-w1",
                "turn": "1",
                "at": "2026-10-01T09:00:00",
                "applied_at": "2026-10-01T09:00:02",
                "column": "doing",
                "written_by": "server",
                "excerpt": "Synthetic now command",
            },
        )
        store.rebuild()

        # (a) Pre-4D #task cards with origin="" and no birth events resolve to agent / internal
        for tid in (t_ag_quiet, t_ag_comment):
            meta = client.get(f"/api/tasks/{tid}").json()["metadata"]
            assert meta["effective_origin"] == "agent"
            assert meta["effective_human_attention"] == "internal"

        # Moving a pre-4D #task card by the operator (agent -> todo -> done) keeps effective_origin == "agent"!
        for next_st in ("todo", "done"):
            r_mv = client.post(f"/api/tasks/{t_ag_quiet}/update", json={"actor": "operator", "status": next_st})
            assert r_mv.status_code == 200, r_mv.text
            meta_mv = client.get(f"/api/tasks/{t_ag_quiet}").json()["metadata"]
            assert meta_mv["status"] == next_st
            assert meta_mv["effective_origin"] == "agent"
            assert meta_mv["effective_human_attention"] == "internal"

        # (b) Pre-4D #now / #now-todo cards written by an agent stay human / may_need even in status="agent"!
        for tid in (t_now_filed, t_now_ledger):
            r_to_ag = client.post(f"/api/tasks/{tid}/update", json={"actor": "operator", "status": "agent"})
            assert r_to_ag.status_code == 200, r_to_ag.text
            meta_now = client.get(f"/api/tasks/{tid}").json()["metadata"]
            assert meta_now["status"] == "agent"
            assert meta_now["effective_origin"] == "human"
            assert meta_now["effective_human_attention"] == "may_need"


def test_slow_or_timed_out_git_never_blocks_task_reads_or_writes_nor_triggers_false_critical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from backend import gitwork
    from backend.entities import COMMIT_LINK_COLUMNS

    root = tmp_path / "data"
    repo = tmp_path / "synthetic_repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Synthetic Tester"], cwd=repo, check=True)

    _seed_project_and_agents(root, project="ALPHA")
    csvio.append_row(
        root / "integrations.csv",
        ("project", "path", "created_date", "statusline"),
        {"project": "ALPHA", "path": str(repo), "created_date": "2612-10", "statusline": ""},
    )

    with _operator_client(root) as client:
        store = _store_of(client)

        def _make_agent_card(title: str) -> str:
            resp = client.post(
                "/api/tasks",
                headers=_mcp_headers(),
                json={
                    "project": "ALPHA",
                    "agent_id": "cc-worker1",
                    "created_date": "2612-10",
                    "created_time": "12:00",
                    "title": title,
                    "tags": "ag_bug",
                },
            )
            assert resp.status_code == 201, resp.text
            return str(resp.json()["metadata"]["id"])

        t_linked = _make_agent_card("Synthetic agent card linked to real commit")
        t_complex = _make_agent_card("Synthetic agent card touched across nine files")
        t_branch = _make_agent_card("Synthetic agent card with unmerged feature-branch commit")
        t_bogus = _make_agent_card("Synthetic agent card linked to missing commit")

        for idx in range(9):
            (repo / f"mod_{idx}.py").write_text(f"X = {idx}\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", f"Synthetic multi-file commit\n\nTask: {t_complex}\nAgent: cc-worker1"],
            cwd=repo,
            check=True,
        )
        real_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        default_branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        subprocess.run(["git", "checkout", "-q", "-b", "feat/synth-side"], cwd=repo, check=True)
        (repo / "branch_a.py").write_text("A = 1\n", encoding="utf-8")
        (repo / "branch_b.py").write_text("B = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "Synthetic side branch work"], cwd=repo, check=True)
        branch_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        subprocess.run(["git", "checkout", "-q", default_branch], cwd=repo, check=True)

        assert client.post(
            f"/api/tasks/{t_branch}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "mv-side-branch-sha",
                "agent_status": "doing",
                "agent_substage": "verifying",
                "branch": "feat/synth-side",
                "sha": branch_sha[:12],
                "reason": "Sent feature branch to critic",
            },
        ).status_code == 200

        csvio.append_row(
            root / "commit_links.csv",
            COMMIT_LINK_COLUMNS,
            {
                "id": "cl_synth_01",
                "sha": real_sha[:12],
                "task_id": t_linked,
                "agent_id": "cc-worker1",
                "at": "2026-12-10T12:05:00",
                "actor": "cc-worker1",
            },
        )
        csvio.append_row(
            root / "commit_links.csv",
            COMMIT_LINK_COLUMNS,
            {
                "id": "cl_synth_02",
                "sha": "deadbeef9999",
                "task_id": t_bogus,
                "agent_id": "cc-worker1",
                "at": "2026-12-10T12:06:00",
                "actor": "cc-worker1",
            },
        )
        store.rebuild()
        gitwork.forget()

        real_git = gitwork.git
        release_git = threading.Event()
        hung_git_returned = threading.Event()
        simulate_slow_timeout = {"on": True}

        def slow_timing_out_git(r_path: Path, *args: Any, **kwargs: Any) -> str | None:
            if simulate_slow_timeout["on"] and "--numstat" in args:
                release_git.wait(timeout=5.0)
                hung_git_returned.set()
                return None
            return real_git(r_path, *args, **kwargs)

        # Who holds task_domain.lock, read in the request's own thread (the lock's depth is per thread):
        # during the bounded git probe of a write, and when the write reads the task under the lock.
        lock_trace: list[tuple[str, int]] = []
        real_probe = gitwork.probe_task_commits_bounded
        real_load_context = taskreview._load_task_disk_context

        def traced_probe(*args: Any, **kwargs: Any) -> Any:
            lock_trace.append(("probe starts", taskreview.task_domain_depth(root)))
            try:
                return real_probe(*args, **kwargs)
            finally:
                lock_trace.append(("probe ends", taskreview.task_domain_depth(root)))

        def traced_load_context(*args: Any, **kwargs: Any) -> Any:
            lock_trace.append(("task read", taskreview.task_domain_depth(root)))
            return real_load_context(*args, **kwargs)

        monkeypatch.setattr(gitwork, "git", slow_timing_out_git)
        monkeypatch.setattr(gitwork, "probe_task_commits_bounded", traced_probe)
        monkeypatch.setattr(taskreview, "_load_task_disk_context", traced_load_context)
        monkeypatch.setattr(gitwork, "WRITE_GIT_PROBE_TIMEOUT_S", 0.15)
        try:
            # 1. While git log --numstat is hung, GET /api/tasks and GET /api/tasks/{id} answer before
            #    that git call returns and without false critical, while POST /api/tasks/{id}/report
            #    neither holds task_domain.lock during git nor silently downgrades an unconfirmed task
            #    to auto_close_internal (routes to review / inspect instead).
            list_resp = client.get("/api/tasks?project=ALPHA")
            assert list_resp.status_code == 200
            assert not hung_git_returned.is_set(), "the list waited for the hung git call"
            items_by_id = {row["id"]: row for row in list_resp.json()["tasks"]}
            assert items_by_id[t_linked]["auto_complexity"]["git_unavailable"] is False
            assert items_by_id[t_linked]["effective_human_attention"] == "internal"
            assert items_by_id[t_bogus]["auto_complexity"]["git_unavailable"] is False

            detail_resp = client.get(f"/api/tasks/{t_linked}")
            assert detail_resp.status_code == 200
            assert not hung_git_returned.is_set(), "the task's page waited for the hung git call"
            assert detail_resp.json()["metadata"]["auto_complexity"]["git_unavailable"] is False

            lock_trace.clear()
            rep_resp = client.post(
                f"/api/tasks/{t_linked}/report",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": "rep-while-git-warming",
                    "summary": "Completed while git history is unavailable",
                },
            )
            assert rep_resp.status_code == 200, rep_resp.text
            assert not hung_git_returned.is_set(), "the report waited for the hung git call"
            # The git probe ran, start to end, with task_domain.lock not held; the lock was taken
            # only after it, for the read of the task.
            steps = [step for step, _depth in lock_trace]
            assert steps[:2] == ["probe starts", "probe ends"] and "task read" in steps[2:], lock_trace
            assert [depth for step, depth in lock_trace if step.startswith("probe")] == [0, 0], lock_trace
            assert all(depth >= 1 for step, depth in lock_trace if step == "task read"), lock_trace
            assert rep_resp.json()["agent_state"]["transition_kind"] == "report_done"
            assert rep_resp.json()["agent_state"]["agent_status"] == "review"
            assert rep_resp.json()["agent_state"]["agent_substage"] == "to_accept"

            # 2. Release background git failure and allow _warm_git (via integrations.csv) to populate cache.
            simulate_slow_timeout["on"] = False
            release_git.set()
            gitwork.forget()
            # The reads above started background walks that hung in git. Each still owns its repository
            # until its thread has ended, and a walk asked for meanwhile leaves that repository to it and
            # answers «not complete». So the start-up walk below is asked only after those threads have
            # ended: an order of events, not a pause (it failed once in four workers under load).
            for thread in threading.enumerate():
                if thread.name.startswith("sp-git-warm"):
                    thread.join(LOCK_WAIT_TIMEOUT_S)
            assert not gitwork._warming_logs, "a background walk of git still owns a repository"
            assert server._warm_git(store) is True

            warm_linked = client.get(f"/api/tasks/{t_linked}").json()["metadata"]
            assert warm_linked["auto_complexity"]["git_unavailable"] is False
            assert warm_linked["auto_complexity"]["files_touched_n"] == 9
            assert warm_linked["auto_complexity"]["level"] == "complex"
            assert warm_linked["effective_human_attention"] == "internal"

            warm_complex = client.get(f"/api/tasks/{t_complex}").json()["metadata"]
            assert warm_complex["auto_complexity"]["git_unavailable"] is False
            assert warm_complex["auto_complexity"]["files_touched_n"] == 9
            assert warm_complex["auto_complexity"]["level"] == "complex"
            assert warm_complex["effective_human_attention"] == "internal"

            warm_branch = client.get(f"/api/tasks/{t_branch}").json()["metadata"]
            assert warm_branch["auto_complexity"]["git_unavailable"] is False
            assert warm_branch["auto_complexity"]["files_touched_n"] == 2
            assert warm_branch["auto_complexity"]["level"] == "normal"
            assert warm_branch["effective_human_attention"] == "internal"

            warm_bogus = client.get(f"/api/tasks/{t_bogus}").json()["metadata"]
            assert warm_bogus["auto_complexity"]["git_unavailable"] is True
            assert warm_bogus["effective_human_attention"] == "critical"
        finally:
            release_git.set()
            gitwork.forget()


def test_board_update_review_to_done_crash_after_tasks_csv_recovers_all_four_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")
    with _operator_client(root) as client:
        store = _store_of(client)
        tid = make_task(client, "Synthetic review card closed before SIGKILL", project="ALPHA", status="doing")
        rep = client.post(
            f"/api/tasks/{tid}/report",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "rep-crash-sync-1",
                "summary": "Handover ready for board close",
            },
        )
        assert rep.status_code == 200, rep.text
        # Move to review on board while preserving pending agent report stamps.
        pre_row = next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)
        assert pre_row["agent_done_by"] == "cc-worker1"
        assert pre_row["agent_done_note"] == "Handover ready for board close"

        real_project = taskreview.project_staged_op

        def crash_after_tasks_csv(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("simulated SIGKILL immediately after tasks.csv replacement")

        monkeypatch.setattr(taskreview, "project_staged_op", crash_after_tasks_csv)
        with pytest.raises(RuntimeError, match="simulated SIGKILL"):
            client.post(f"/api/tasks/{tid}/update", json={"actor": "operator", "status": "done"})

        # tasks.csv already landed with status='done' and cleared agent_done_* fields.
        after_crash_row = next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)
        assert after_crash_row["status"] == "done"
        assert after_crash_row["agent_done_by"] == ""
        assert after_crash_row["agent_done_at"] == ""
        assert after_crash_row["agent_done_note"] == ""

        monkeypatch.setattr(taskreview, "project_staged_op", real_project)
        # Simulate restart replay followed by client retry of the same status='done' update.
        assert taskreview.resume_task_ops_root(root, store=store) is True
        retry_resp = client.post(f"/api/tasks/{tid}/update", json={"actor": "operator", "status": "done"})
        assert retry_resp.status_code == 200, retry_resp.text

        ev_rows = [r for r in read_rows(root / "task_events.csv") if r.get("task_id") == tid]
        operator_fields = [r["field"] for r in ev_rows if r.get("actor") == "operator"]
        assert operator_fields.count("agent_done_at") == 1
        assert operator_fields.count("agent_done_by") == 1
        assert operator_fields.count("agent_done_note") == 1
        status_done_events = [
            r for r in ev_rows if r.get("actor") == "operator" and r.get("field") == "status" and r.get("new_value") == "done"
        ]
        assert len(status_done_events) == 1

        final_meta = client.get(f"/api/tasks/{tid}").json()["metadata"]
        assert final_meta["status"] == "done"
        assert final_meta["agent_state"]["agent_status"] == "done"
        assert final_meta["agent_state"]["submission_id"] == ""


def test_legacy_outbox_project_startup_quarantine_and_sudo_resurface_state_sync(tmp_path: Path) -> None:
    from backend import msgledger, sudolib, tasklib

    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")
    with _operator_client(root) as client:
        store = _store_of(client)

        # (a) Legacy review_outbox entry without "project" flushes into sp.sqlite with the task's project.
        t_outbox = make_task(client, "Synthetic legacy outbox task", project="ALPHA", status="doing")
        ret_id = "rr_" + "e" * 32

        def seed_legacy_outbox(rows: list[dict[str, str]]) -> bool:
            target = next(r for r in rows if r["id"] == t_outbox)
            taskreview.set_pending_messages(
                target,
                [{"id": ret_id, "to": "cc-worker1", "text": "Synthetic legacy return without project"}],
            )
            return True

        rewrite_rows(root / "tasks.csv", ENTITIES["task"].columns, seed_legacy_outbox)
        flushed = taskreview.flush_review_outbox(store, t_outbox)
        assert len(flushed) == 1
        recorded_msg = msgledger.find_return(root, ret_id)
        assert recorded_msg is not None
        assert recorded_msg["project"] == "ALPHA"

        # (b) Unfinished committed_intent whose note_plan triggers NoteRefused (HTTPException 422)
        #     is quarantined cleanly on server startup without crashing create_app.
        t_quar = make_task(client, "Synthetic startup quarantine task", project="ALPHA", status="doing")
        t_healthy = make_task(client, "Synthetic healthy sibling task", project="ALPHA", status="todo")
        bad_op_id = "op_badnote_000000000001"
        bad_op_dir = taskreview.task_ops_root(root) / t_quar
        bad_op_dir.mkdir(parents=True, exist_ok=True)
        (bad_op_dir / f"{bad_op_id}.json").write_text(
            json.dumps({
                "op_id": bad_op_id,
                "op_kind": "report",
                "task_id": t_quar,
                "seq": 1,
                "accepted_at_ns": 1_700_000_000_000_000_000,
                "at": "2026-12-10T12:10:00",
                "payload_hash": "00" * 16,
                "stage": "committed_intent",
                "note_plan": {
                    "agent_id": "cc-worker1",
                    "project": "ALPHA",
                    "task_id": t_quar,
                    "text": "",
                    "note_request_id": "bad-empty-note",
                    "existing_note_id": "",
                },
                "state_rows": [],
                "handover_item_rows": [],
                "assessment_rows": [],
                "spawned_tasks": [],
                "task_changes": {},
                "event_rows": [],
                "response": {"task_id": t_quar, "op_id": bad_op_id},
            }),
            encoding="utf-8",
        )

    # Restarting create_app on the same root must not raise HTTPException!
    with _operator_client(root) as restarted_client:
        restarted_store = _store_of(restarted_client)
        corrupt_path = taskreview.task_ops_root(root) / t_quar / f"{bad_op_id}.corrupt.json"
        assert corrupt_path.is_file()
        corrupt_doc = json.loads(corrupt_path.read_text(encoding="utf-8"))
        assert "HTTPException(422)" in corrupt_doc["error"]
        # Sibling task remains writable.
        assert restarted_client.post(
            f"/api/tasks/{t_healthy}/update",
            json={"actor": "operator", "status": "doing"},
        ).status_code == 200

        # (c1) #sudo status mutation appends a corresponding transition row in task_agent_state.csv.
        t_sudo = make_task(restarted_client, "Synthetic sudo status sync task", project="ALPHA", status="doing")
        assert restarted_client.post(
            f"/api/tasks/{t_sudo}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "mv-before-sudo",
                "agent_status": "doing",
                "agent_substage": "working",
                "reason": "Working before #sudo close",
            },
        ).status_code == 200
        sudo_chat = sudolib.Chat("cc-worker1", "ALPHA", "sess-w1")
        sudolib.propose(
            restarted_store,
            sudo_chat,
            [{"task": t_sudo, "field": "status", "from": "doing", "to": "done", "reason": "Approved close"}],
        )
        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2026-12-10T10:00:00", "start working", "ready"),
                ("2026-12-10T12:20:00", "#sudo", "applied"),
            ],
            session_ref="sess-w1",
            stamp_session=True,
        )
        restarted_store.rebuild()
        assert sudolib.reconcile(restarted_store) is True
        sudo_states = [r for r in read_rows(root / "task_agent_state.csv") if r.get("task_id") == t_sudo]
        assert len(sudo_states) == 2
        assert sudo_states[-1]["agent_status"] == "done"
        assert restarted_client.get(f"/api/tasks/{t_sudo}").json()["metadata"]["agent_state"]["agent_status"] == "done"

        # (c2) resurface_sweep status mutation appends a corresponding transition row in task_agent_state.csv.
        t_resurf = make_task(restarted_client, "Synthetic resurface status sync task", project="ALPHA", status="parked")
        assert restarted_client.post(
            f"/api/tasks/{t_resurf}/update",
            json={"actor": "operator", "resurface_on": "2020-01-01", "resurface_to": "doing"},
        ).status_code == 200
        assert tasklib.resurface_sweep(restarted_store) == 1
        resurf_states = [r for r in read_rows(root / "task_agent_state.csv") if r.get("task_id") == t_resurf]
        assert len(resurf_states) >= 1
        assert resurf_states[-1]["actor"] == "resurface"
        assert resurf_states[-1]["agent_status"] == "doing"
        assert resurf_states[-1]["transition_kind"] == "move"
        assert restarted_client.get(f"/api/tasks/{t_resurf}").json()["metadata"]["status"] == "doing"


def test_report_right_after_nine_file_commit_or_cold_restart_closes_an_internal_card_and_counts_its_files(
    tmp_path: Path,
) -> None:
    import subprocess
    from backend import gitwork

    def _run_git(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    root = tmp_path / "data"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "synth@example.com")
    _run_git(repo, "config", "user.name", "Synth")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "seed")

    _seed_project_and_agents(root, project="ALPHA")
    csvio.append_row(
        root / "integrations.csv",
        ("project", "path", "created_date", "statusline"),
        {"project": "ALPHA", "path": str(repo), "created_date": "2612-10", "statusline": ""},
    )

    def _make_ag_card(cl: TestClient, title: str) -> str:
        r = cl.post(
            "/api/tasks",
            headers=_mcp_headers(),
            json={
                "project": "ALPHA",
                "agent_id": "cc-worker1",
                "created_date": "2612-10",
                "created_time": "12:00",
                "title": title,
                "tags": "ag_bug",
            },
        )
        assert r.status_code == 201, r.text
        return str(r.json()["metadata"]["id"])

    def _commit_n_files(tag: str, tid: str, count: int) -> None:
        for idx in range(count):
            (repo / f"{tag}_{idx}.py").write_text(f"V = {idx}\n", encoding="utf-8")
        _run_git(repo, "add", "-A")
        _run_git(repo, "commit", "-q", "-m", f"Touch {count} files ({tag})\n\nTask: {tid}\nAgent: cc-worker1")

    try:
        with _operator_client(root) as client:
            store = _store_of(client)
            gitwork.forget()
            assert server._warm_git(store) is True

            # 1. Warm server, 9-file commit: the number of files is a fact on the card and does not call the operator.
            t_nine_now = _make_ag_card(client, "Nine files reported right after commit")
            _commit_n_files("nine_now", t_nine_now, 9)
            rep_nine_now = client.post(
                f"/api/tasks/{t_nine_now}/report",
                headers=_mcp_headers(),
                json={"agent_id": "cc-worker1", "request_id": "rep-nine-now", "summary": "done"},
            )
            assert rep_nine_now.status_code == 200, rep_nine_now.text
            st_nine_now = rep_nine_now.json()["agent_state"]
            assert st_nine_now["transition_kind"] == "auto_close_internal"
            assert st_nine_now["agent_status"] == "done"
            meta_nine = client.get(f"/api/tasks/{t_nine_now}").json()["metadata"]
            assert meta_nine["auto_complexity"]["files_touched_n"] == 9
            assert meta_nine["auto_complexity"]["level"] == "complex"
            assert meta_nine["effective_human_attention"] == "internal"

            # 2. Warm server, 2-file commit: closes the same way.
            t_two_now = _make_ag_card(client, "Two files reported right after commit")
            _commit_n_files("two_now", t_two_now, 2)
            rep_two_now = client.post(
                f"/api/tasks/{t_two_now}/report",
                headers=_mcp_headers(),
                json={"agent_id": "cc-worker1", "request_id": "rep-two-now", "summary": "done"},
            )
            assert rep_two_now.status_code == 200, rep_two_now.text
            st_two_now = rep_two_now.json()["agent_state"]
            assert st_two_now["transition_kind"] == "auto_close_internal"
            assert st_two_now["agent_status"] == "done"

            # Prepare 9-file task before simulated server restart.
            t_nine_boot = _make_ag_card(client, "Nine files reported right after cold restart")
            _commit_n_files("nine_boot", t_nine_boot, 9)

        # 3. Cold process memory (gitwork.forget()): the report reads the commit itself and closes the card.
        gitwork.forget()
        with _operator_client(root) as restarted_client:
            rep_nine_boot = restarted_client.post(
                f"/api/tasks/{t_nine_boot}/report",
                headers=_mcp_headers(),
                json={"agent_id": "cc-worker1", "request_id": "rep-nine-boot", "summary": "done"},
            )
            assert rep_nine_boot.status_code == 200, rep_nine_boot.text
            st_nine_boot = rep_nine_boot.json()["agent_state"]
            assert st_nine_boot["transition_kind"] == "auto_close_internal"
            assert st_nine_boot["agent_status"] == "done"
    finally:
        gitwork.forget()


def test_priority_tag_adoption_scans_chats_outside_task_domain_lock_and_skips_inactive_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from backend import sessions

    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")
    make_chat(
        root,
        "ALPHA",
        "cc-oldchat",
        [("2026-06-01T09:00:00", "historical conversation without task tags", "done")],
        session_ref="sess-old",
        stamp_session=True,
    )
    old_chat_md = root / "projects" / "ALPHA" / "chats" / "cc-oldchat" / "chat.md"
    os.utime(old_chat_md, (1_700_000_000, 1_700_000_000))

    with _operator_client(root) as client:
        store = _store_of(client)
        tid = make_task(client, "Synthetic priority adoption lock check", project="ALPHA", status="todo")
        # Initialize p_queue.json since-stamp to an earlier time so new turns qualify.
        (root / taskreview.PRIORITY_STATE).write_text('{"since":"2026-12-10T10:00:00"}', encoding="utf-8")
        make_chat(
            root,
            "ALPHA",
            "cc-worker1",
            [
                ("2026-12-10T10:00:00", "start working", "ready"),
                ("2026-12-10T10:15:00", f"#p1 {tid}", "bumped"),
            ],
            session_ref="sess-w1",
            stamp_session=True,
        )
        store.rebuild()
        store.command_tag_cache.clear()
        store.__dict__.pop("_adopted_on", None)

        real_chat_prio = sessions.chat_command_tags
        scanned_agents: list[tuple[str, int]] = []

        def tracked_chat_prio(path: Path, project: str, agent: str) -> Any:
            scanned_agents.append((agent, taskreview.task_domain_depth(root)))
            return real_chat_prio(path, project, agent)

        monkeypatch.setattr(sessions, "chat_command_tags", tracked_chat_prio)
        resp = client.get("/api/tasks?project=ALPHA")
        assert resp.status_code == 200
        # Every chat scan ran strictly OUTSIDE task_domain.lock (depth == 0), and inactive old chat was skipped!
        assert scanned_agents
        assert all(depth == 0 for _ag, depth in scanned_agents)
        assert all(ag != "cc-oldchat" for ag, _depth in scanned_agents)
        by_id = {r["id"]: r for r in resp.json()["tasks"]}
        assert by_id[tid]["priority"] == "p1"


@pytest.fixture
def tagged_chats(tmp_path: Path) -> Any:
    """Two tasks, a chat that marks one with #think and puts the other in the first queue, a chat that only
    speaks of the tags, and one that never does; the server knows none of their tags yet, as after a start."""
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")
    with _operator_client(root) as client:
        store = _store_of(client)
        think = make_task(client, "Synthetic task to think over", project="ALPHA", status="todo")
        queued = make_task(client, "Synthetic task for the first queue", project="ALPHA", status="todo")
        for name in (taskreview.PRIORITY_STATE, thinklib.STATE):
            (root / name).write_text('{"since":"2026-12-10T10:00:00"}', encoding="utf-8")
        make_chat(root, "ALPHA", "cc-tags", [
            ("2026-12-10T10:00:00", "start", "ready"),
            ("2026-12-10T10:50:00", f"#think {think}", "marked"),
            ("2026-12-10T10:55:00", f"#p1 {queued}", "queued"),
        ])
        # The first answer ran 45 minutes: by the answers' times it is one session, by the prompts' two.
        chat = root / "projects" / "ALPHA" / "chats" / "cc-tags"
        (chat / "work.jsonl").write_text('{"turn": 1, "at": "2026-12-10T10:45:00"}\n', encoding="utf-8")
        make_chat(root, "ALPHA", "cc-speaks", [("2026-12-10T11:00:00", "hello", "Type #think or #p1 beside a task.")])
        make_chat(root, "ALPHA", "cc-plain", [("2026-12-10T11:00:00", "hello", "hello")])
        store.rebuild()
        store.command_tag_cache.clear()
        store.command_tags_known = False
        store.chat_sessions.clear()
        yield client, store, root, think, queued


def _report(client: TestClient, task_id: str) -> Any:
    return client.post(f"/api/tasks/{task_id}/report", json={"actor": "cc-worker1", "agent_id": "cc-worker1", "summary": "ready"})


def _refused_for_its_mark(answer: Any) -> bool:
    return answer.status_code == 422 and f"«{thinklib.MARK}» mark" in answer.text


def _row_of(root: Path, task_id: str) -> dict[str, str]:
    return next(r for r in read_rows(root / "tasks.csv") if r["id"] == task_id)


def test_the_first_write_after_a_start_reads_each_chat_once_and_outside_the_lock(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import sessions, turntimes

    client, _store, root, think, queued = tagged_chats
    read: list[tuple[str, int]] = []
    timed: list[str] = []
    real, real_times = sessions.chat_command_tags, turntimes.times

    def reads(path: Path, project: str, agent: str) -> Any:
        read.append((agent, taskreview.task_domain_depth(root)))
        return real(path, project, agent)

    with monkeypatch.context() as patch:
        patch.setattr(sessions, "chat_command_tags", reads)
        patch.setattr(turntimes, "times", lambda chat, **kw: timed.append(chat.name) or real_times(chat, **kw))
        # The task's own mark, typed in a chat: the report is refused, and the other tag counts with the next one.
        assert _refused_for_its_mark(_report(client, think))
        assert [agent for agent, _depth in read].count("cc-tags") == 1
        assert len(read) == len({agent for agent, _depth in read}) and {depth for _agent, depth in read} == {0}
        assert {"cc-tags", "cc-speaks", "cc-plain"} <= {agent for agent, _depth in read}
        seen = len(read)
        assert _report(client, queued).status_code == 200
        assert len(read) == seen, "a chat that did not change was read again"
    assert _row_of(root, think)["think_at"] and _row_of(root, queued)["priority"] == "p1"
    # The largest file of a chat is read only where an operator's message carries a tag.
    assert "cc-tags" in timed and not {"cc-speaks", "cc-plain"} & set(timed)


def test_the_tags_of_a_chat_carry_the_session_the_store_gives_them(tagged_chats: Any) -> None:
    from backend import sessions

    _client, store, root, think, queued = tagged_chats
    path = root / "projects" / "ALPHA" / "chats" / "cc-tags" / "chat.md"
    thinks, levels = (sessions.with_session_ids(store, tags) for tags in sessions.chat_command_tags(path, "ALPHA", "cc-tags"))
    stored = store.query("SELECT session_id, turn, at_ts, tasks FROM think_tags WHERE agent_id = 'cc-tags'")
    assert [{k: t[k] for k in ("session_id", "turn", "at_ts", "tasks")} for t in thinks] == stored
    (session,) = store.query("SELECT id FROM sessions WHERE agent_id = 'cc-tags'")
    assert [(t["session_id"], t["turn"], t["tasks"], t["kind"]) for t in levels] == [(session["id"], 3, queued, "p1")]
    assert thinks[0]["tasks"] == think


@pytest.mark.parametrize("how", ["typed while the chats are read", "the read before the lock fails"])
def test_a_report_does_not_depend_on_the_read_before_the_lock(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    client, store, root, think, queued = tagged_chats
    real = taskreview.read_command_tags
    if how == "typed while the chats are read":
        def then_typed(store_: ViewStore) -> None:
            real(store_)
            make_chat(root, "ALPHA", "cc-plain", [
                ("2026-12-10T11:00:00", "hello", "hello"), ("2026-12-10T11:05:00", f"#think {queued}", "marked"),
            ])
        monkeypatch.setattr(taskreview, "read_command_tags", then_typed)
    else:
        def fails(*_a: Any, **_k: Any) -> Any:
            raise OSError("no chat list")
        with monkeypatch.context() as patch:
            patch.setattr(ViewStore, "captured_agents", fails)
            real(store)
        assert not store.command_tags_known and not store.command_tag_cache
        monkeypatch.setattr(taskreview, "read_command_tags", lambda _store: None)
    assert _refused_for_its_mark(_report(client, queued if how.startswith("typed") else think))
    assert _row_of(root, think)["think_at"]


def _type_in_chat(root: Path, text: str) -> None:
    make_chat(root, "ALPHA", "cc-plain", [
        ("2026-12-10T11:00:00", "hello", "hello"), ("2026-12-10T11:05:00", text, "seen"),
    ])


AGENT = {"agent_id": "cc-worker1", "actor": "cc-worker1"}
TAG_WRITERS: dict[str, tuple[str, dict[str, Any]]] = {
    "report": ("{id}/report", {**AGENT, "summary": "ready"}),
    "agent move": ("{id}/agent-move", {**AGENT, "agent_status": "doing", "agent_substage": "working", "reason": "taken"}),
    "takeover": ("{id}/takeover", {**AGENT, "expected_seq": 0, "reason": "taken over"}),
    "thread entry": ("{id}/entries", {**AGENT, "entry_class": "decision", "kind": "question", "headline": "a question"}),
    "note": ("{id}/progress", {**AGENT, "note": "a note"}),     # Open on a #think task, as a comment always was.
    "assessment": ("{id}/assess", {**AGENT, "complexity": "simple"}),
    "verdict": ("{id}/verdict", {"expected_submission_id": "sub_none", "action": "accept_to_done"}),
    "several verdicts": ("batch-verdict", {"items": [{"task_id": "{id}", "expected_submission_id": "sub_none", "action": "accept_to_done"}]}),
    "item comments": ("{id}/comments", {"comments": [{"target_key": "general", "comment": "a remark"}]}),
}


@pytest.mark.parametrize("writer", TAG_WRITERS)
def test_a_think_typed_just_before_a_write_counts_for_that_write(tagged_chats: Any, writer: str) -> None:
    """The chat is on disk and not published; the server has read the chats once already."""
    client, store, root, think, queued = tagged_chats
    taskreview.read_command_tags(store)
    assert store.command_tags_known
    _type_in_chat(root, f"#think {queued}")
    path, body = TAG_WRITERS[writer]
    answer = client.post("/api/tasks/" + path.format(id=queued),
                         json=json.loads(json.dumps({**body, "request_id": "w-1"}).replace("{id}", queued)))
    assert _row_of(root, queued)["think_at"], answer.text
    if writer in ("report", "agent move", "takeover", "thread entry"):
        assert _refused_for_its_mark(answer), answer.text


def test_a_think_typed_while_a_report_looks_at_git_refuses_it(tagged_chats: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _store, root, _think, queued = tagged_chats
    real = taskreview._probe_task_git_outside_lock

    def then_typed(store_: ViewStore, task_id: str) -> Any:
        found = real(store_, task_id)
        _type_in_chat(root, f"#think {queued}")
        return found

    monkeypatch.setattr(taskreview, "_probe_task_git_outside_lock", then_typed)
    assert _refused_for_its_mark(_report(client, queued))


@pytest.mark.parametrize("name", ["quote-spans.jsonl", "work.jsonl", "chat.md"])
def test_tags_wait_while_a_file_of_the_chat_cannot_be_read(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    """A tag is applied once and for good, so nothing is applied from half a reading."""
    client, store, root, think, queued = tagged_chats
    chat = root / "projects" / "ALPHA" / "chats" / "cc-tags"
    (chat / name).touch()
    real_open, real_text = open, Path.read_text

    def refuses(path: Any) -> None:
        if Path(path) == chat / name:
            raise OSError(errno.EMFILE, "too many open files")

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", lambda f, *a, **k: refuses(f) or real_open(f, *a, **k))
        patch.setattr(Path, "read_text", lambda p, *a, **k: refuses(p) or real_text(p, *a, **k))
        assert client.post(f"/api/tasks/{queued}/assess", json={**AGENT, "complexity": "simple", "request_id": "a-1"}).status_code == 200
        assert not read_rows(root / thinklib.THINK_CSV) and not read_rows(root / taskreview.PRIORITY_CSV)
        # The times of the answers matter only to a tag that is applied: the tags themselves are known.
        assert (chat / "chat.md" in store.command_tag_cache) is (name == "work.jsonl")
    assert _refused_for_its_mark(_report(client, think))
    assert _report(client, queued).status_code == 200
    (session,) = store.query("SELECT id FROM sessions WHERE agent_id = 'cc-tags'")
    for ledger in (thinklib.THINK_CSV, taskreview.PRIORITY_CSV):
        assert [r["session_id"] for r in read_rows(root / ledger)] == [session["id"]]


def test_a_queue_tag_counts_beside_a_think_in_chats_not_published_yet(tagged_chats: Any) -> None:
    """Applying #think rebuilds the task tables, which then look newer than a chat they have never seen."""
    client, store, root, _think, _queued = tagged_chats
    marked = make_task(client, "Synthetic task marked in a new chat", project="ALPHA", status="todo")
    raised = make_task(client, "Synthetic task raised in a new chat", project="ALPHA", status="todo")
    _type_in_chat(root, f"#think {marked}")
    make_chat(root, "ALPHA", "cc-unpublished", [("2026-12-10T11:10:00", f"#p1 {raised}", "queued")])
    two_minutes_ago = time.time() - 120
    os.utime(root / "projects" / "ALPHA" / "chats" / "cc-unpublished" / "chat.md", (two_minutes_ago, two_minutes_ago))
    answer = client.post(f"/api/tasks/{raised}/assess", json={**AGENT, "complexity": "simple", "request_id": "a-1"})
    assert answer.status_code == 200, answer.text
    assert _row_of(root, marked)["think_at"] and _row_of(root, raised)["priority"] == "p1"


def test_kept_tags_follow_the_quotes_file_and_the_chats_on_disk(tagged_chats: Any) -> None:
    from backend import sessions

    _client, store, root, _think, _queued = tagged_chats
    chat = root / "projects" / "ALPHA" / "chats" / "cc-tags"
    (meta,) = [a for a in store.captured_agents() if a["agent_id"] == "cc-tags"]
    before = sessions.stored_command_tags(store, meta)
    assert sessions.stored_command_tags(store, meta) is before
    (chat / "quote-spans.jsonl").write_text("{}\n", encoding="utf-8")
    assert sessions.stored_command_tags(store, meta) is not before
    chat.rename(root / "moved-away")
    taskreview._source_priority_tags(store, "2026-12-10T10:00:00")
    assert chat / "chat.md" not in store.command_tag_cache
    plain = root / "projects" / "ALPHA" / "chats" / "cc-plain" / "chat.md"
    taskreview.read_command_tags(store)
    assert plain in store.command_tag_cache
    plain.unlink()   # its description stays
    taskreview._source_priority_tags(store, "2026-12-10T10:00:00")
    assert plain not in store.command_tag_cache


def test_without_a_think_ledger_a_write_reads_only_chats_that_can_hold_a_queue_tag(tagged_chats: Any) -> None:
    client, store, root, _think, queued = tagged_chats
    (root / thinklib.STATE).unlink()
    old = root / "projects" / "ALPHA" / "chats" / "cc-speaks" / "chat.md"
    os.utime(old, (1_000_000_000, 1_000_000_000))
    store.rebuild()
    store.command_tag_cache.clear()
    assert client.post(f"/api/tasks/{queued}/assess", json={**AGENT, "complexity": "simple", "request_id": "a-1"}).status_code == 200
    assert _row_of(root, queued)["priority"] == "p1" and old not in store.command_tag_cache
    # The ledger comes later: every chat is read then, still before the lock.
    assert not store.command_tags_known
    (root / thinklib.STATE).write_text('{"since":"2026-12-10T10:00:00"}', encoding="utf-8")
    taskreview.read_command_tags(store)
    assert store.command_tags_known and old in store.command_tag_cache


def test_the_early_read_writes_no_file(tagged_chats: Any) -> None:
    """It runs outside the locks of a restore, which moves the ledgers away while it works."""
    _client, store, root, _think, _queued = tagged_chats
    for name in (thinklib.STATE, taskreview.PRIORITY_STATE):
        (root / name).unlink()
        before = {p: p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}
        taskreview.read_command_tags(store)
        assert {p: p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("reader", ["the list", "a write without a think ledger"])
def test_a_task_write_does_not_hide_a_queue_tag_not_published_yet(tagged_chats: Any, reader: str) -> None:
    """The task tables are newer than the chat, and know nothing of it."""
    client, store, root, _think, queued = tagged_chats
    make_chat(root, "ALPHA", "cc-late", [("2026-12-10T11:30:00", f"#p3 {queued}", "lowered")])
    two_minutes_ago = time.time() - 120
    os.utime(root / "projects" / "ALPHA" / "chats" / "cc-late" / "chat.md", (two_minutes_ago, two_minutes_ago))
    if reader == "the list":
        make_task(client, "Synthetic task written in between", project="ALPHA", status="todo")
        store.command_tag_cache.clear()
        store.__dict__.pop("_adopted_on", None)
        assert client.get("/api/tasks?project=ALPHA").status_code == 200
    else:
        (root / thinklib.STATE).unlink()
        store.rebuild_tasks()
        body = {**AGENT, "complexity": "simple", "request_id": "a-1"}
        assert client.post(f"/api/tasks/{queued}/assess", json=body).status_code == 200
    assert _row_of(root, queued)["priority"] == "p3"


def test_both_ways_to_list_queue_tags_agree(tagged_chats: Any) -> None:
    from backend import sessions

    _client, store, root, _think, queued = tagged_chats
    start = "2026-12-10T10:00:00"
    passed_by = root / "projects" / "ALPHA" / "chats" / "cc-plain" / "chat.md"
    os.utime(passed_by, (1_000_000_000, 1_000_000_000))
    store.rebuild()
    filtered = taskreview._source_priority_tags(store, start)
    assert [t["tasks"] for t in filtered] == [queued]
    assert passed_by not in store.command_tag_cache, "the filter had nothing to pass by"
    assert taskreview._source_priority_tags(store, start, chats=sessions.command_tags_of_chats(store)) == filtered


def test_a_chat_with_one_turn_number_twice_gives_each_tag_its_own_session(tagged_chats: Any, caplog: Any) -> None:
    from backend import sessions

    _client, store, root, think, _queued = tagged_chats
    make_chat(root, "ALPHA", "cc-again", [("2026-12-10T09:00:00", f"#think {think}", "a"), ("2026-12-10T18:00:00", f"#think {think}", "b")])
    path = root / "projects" / "ALPHA" / "chats" / "cc-again" / "chat.md"
    path.write_text(path.read_text(encoding="utf-8").replace("## Turn 2", "## Turn 1"), encoding="utf-8")
    store.rebuild()
    tags, _levels = sessions.chat_command_tags(path, "ALPHA", "cc-again")
    named = {t["at_ts"]: t["session_id"] for t in sessions.with_session_ids(store, tags)}
    stored = {r["at_ts"]: r["session_id"] for r in store.query("SELECT at_ts, session_id FROM think_tags WHERE agent_id = 'cc-again'")}
    assert named == stored and len(set(named.values())) == 2
    path.unlink()
    assert sessions.with_session_ids(store, tags) == [] and "wait for the next write" in caplog.text


@pytest.mark.parametrize("tags,stays_on", [(("#think", "#think-off"), False), (("#think-off", "#think"), True)])
def test_an_older_think_found_late_does_not_undo_the_newer_one(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, tags: tuple[str, str], stays_on: bool,
) -> None:
    from backend import sessions

    client, store, root, _think, _queued = tagged_chats
    task = make_task(client, "Synthetic task marked in two chats", project="ALPHA", status="todo")
    make_chat(root, "ALPHA", "cc-older", [("2026-12-10T12:00:00", f"{tags[0]} {task}", "seen")])
    make_chat(root, "ALPHA", "cc-newer", [("2026-12-10T12:05:00", f"{tags[1]} {task}", "seen")])
    real = sessions.chat_command_tags

    def refuses(path: Path, project: str, agent: str) -> Any:
        if agent == "cc-older":
            raise OSError(errno.EMFILE, "too many open files")
        return real(path, project, agent)

    def write(n: int) -> None:
        body = {**AGENT, "complexity": "simple", "comment": "again", "request_id": f"a-{n}"}
        assert client.post(f"/api/tasks/{task}/assess", json=body).status_code == 200

    with monkeypatch.context() as patch:
        patch.setattr(sessions, "chat_command_tags", refuses)
        write(1)
    # The older chat is published before the next write: what agents are offered already follows the newer tag.
    store.rebuild()
    assert thinklib.pending_marks(store).get(task, stays_on) is stays_on
    write(2)
    assert bool(_row_of(root, task)["think_at"]) is stays_on
    late = [r["result"] for r in read_rows(root / thinklib.THINK_CSV) if r["agent_id"] == "cc-older"]
    assert late == ["skipped_older"]


def _capture_order(root: Path, agent: str, order: int) -> None:
    """The place in the capture order, as the hook writes it under the header of a turn with #think or #easy.
    A turn with a queue tag alone has none."""
    from backend.hookshared import EASY_ORDER_MARKER

    path = root / "projects" / "ALPHA" / "chats" / agent / "chat.md"
    head, sep, rest = path.read_text(encoding="utf-8").partition("\n**User**")
    path.write_text(f"{head}\n<!-- {EASY_ORDER_MARKER}={order} -->{sep}{rest}", encoding="utf-8")


@pytest.mark.parametrize("tags", [("#think", "#think-off"), ("#think-off", "#think"), ("#p1", "#p3"), ("#p3", "#p1")])
@pytest.mark.parametrize("ordered", [True, False], ids=["order known", "order unknown"])
def test_of_two_tags_in_one_second_the_later_captured_wins_when_the_other_is_found_late(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, tags: tuple[str, str], ordered: bool,
) -> None:
    from backend import sessions

    client, store, root, _think, _queued = tagged_chats
    task = make_task(client, "Synthetic task tagged twice in a second", project="ALPHA", status="todo")
    for agent, tag, order in (("cc-older", tags[0], 100), ("cc-newer", tags[1], 101)):
        beside = f"\n#easy {task}" if ordered and "#p" in tag else ""
        make_chat(root, "ALPHA", agent, [("2026-12-10T12:00:00", f"{tag} {task}{beside}", "seen")])
        if ordered:
            _capture_order(root, agent, order)
    real = sessions.chat_command_tags

    def refuses(path: Path, project: str, agent: str) -> Any:
        if agent == "cc-older":
            raise OSError(errno.EMFILE, "too many open files")
        return real(path, project, agent)

    def write(n: int) -> None:
        body = {**AGENT, "complexity": "simple", "comment": "again", "request_id": f"a-{n}"}
        assert client.post(f"/api/tasks/{task}/assess", json=body).status_code == 200

    with monkeypatch.context() as patch:
        patch.setattr(sessions, "chat_command_tags", refuses)
        write(1)
    wins = tags[1] if ordered else tags[0]
    store.rebuild()
    if "think" in tags[0]:
        marked_now = bool(_row_of(root, task)["think_at"])
        assert thinklib.pending_marks(store).get(task, marked_now) is (wins == "#think")
    write(2)
    row = _row_of(root, task)
    assert (bool(row["think_at"]) is (wins == "#think")) if "think" in tags[0] else (row["priority"] == wins[1:])


def _two_tags_in_one_second(client: TestClient, store: ViewStore, root: Path, older: str, newer: str) -> tuple[str, Any]:
    """The older tag is published and not applied; the newer one of the same second is only on disk. Also
    returns a write that applies tags while the older one's chat cannot be read."""
    from backend import sessions

    task = make_task(client, "Synthetic task tagged twice in a second", project="ALPHA", status="todo")
    other = make_task(client, "Synthetic task written to", project="ALPHA", status="todo")

    def chat(agent: str, tag: str, order: int) -> None:
        beside = f"\n#easy {task}" if "#p" in tag else ""
        make_chat(root, "ALPHA", agent, [("2026-12-10T12:00:00", f"{tag} {task}{beside}", "seen")])
        _capture_order(root, agent, order)

    make_chat(root, "ALPHA", "cc-newer", [("2026-12-10T11:00:00", "hello", "hello")])
    chat("cc-older", older, 100)
    store.rebuild()
    real = sessions.chat_command_tags

    def write(patch: pytest.MonkeyPatch, unreadable: str = "cc-older") -> None:
        def refuses(path: Path, project: str, agent: str) -> Any:
            if agent == unreadable:
                raise OSError(errno.EMFILE, "too many open files")
            return real(path, project, agent)

        chat("cc-newer", newer, 101)
        store.command_tag_cache.clear()
        with patch.context() as only_here:
            only_here.setattr(sessions, "chat_command_tags", refuses)
            body = {**AGENT, "complexity": "simple", "request_id": f"w-{unreadable}"}
            assert client.post(f"/api/tasks/{other}/assess", json=body).status_code == 200

    return task, write


@pytest.mark.parametrize("older,newer", [("#think", "#think-off"), ("#think-off", "#think")])
def test_a_list_read_does_not_apply_a_published_think_over_a_newer_unpublished_one(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, older: str, newer: str,
) -> None:
    client, store, root, _think, _queued = tagged_chats
    task, write = _two_tags_in_one_second(client, store, root, older, newer)
    write(monkeypatch)
    on = newer == "#think"
    assert bool(_row_of(root, task)["think_at"]) is on
    assert thinklib.pending_marks(store).get(task, on) is on
    store.__dict__.pop("_adopted_on", None)
    assert client.get("/api/tasks?project=ALPHA").status_code == 200
    assert bool(_row_of(root, task)["think_at"]) is on
    results = {r["agent_id"]: r["result"] for r in read_rows(root / thinklib.THINK_CSV) if r["task_id"] == task}
    assert results["cc-older"] == "skipped_older"


@pytest.mark.parametrize("older,newer", [("#p1", "#p3"), ("#p3", "#p1")])
def test_a_list_read_sees_a_queue_tag_applied_while_it_waited_for_the_lock(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, older: str, newer: str,
) -> None:
    client, store, root, _think, _queued = tagged_chats
    task, write = _two_tags_in_one_second(client, store, root, older, newer)
    real, calls = taskreview.acquire_task_domain_lock, []

    def then_locked(data_root: Path) -> Any:
        if not calls and threading.current_thread() is main:
            calls.append(1)
            thread = threading.Thread(target=write, args=(monkeypatch,))
            thread.start()
            thread.join(4 * LOCK_WAIT_TIMEOUT_S)
            assert _row_of(root, task)["priority"] == newer[1:]
        return real(data_root)

    main = threading.current_thread()
    monkeypatch.setattr(taskreview, "acquire_task_domain_lock", then_locked)
    taskreview.adopt_priority_tags(store, from_write=False)
    assert calls and _row_of(root, task)["priority"] == newer[1:]


def test_a_restore_that_begins_after_the_think_check_took_its_lock_is_no_missing_mark(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store, root, think, _queued = tagged_chats
    assert _refused_for_its_mark(_report(client, think))
    real, away, back = thinklib.read_task_row, threading.Event(), threading.Event()

    def restore() -> None:
        with backup.BUSY:
            (root / "tasks.csv").rename(root / "tasks.csv.aside")
            away.set()
            back.wait(LOCK_WAIT_TIMEOUT_S)
            (root / "tasks.csv.aside").rename(root / "tasks.csv")

    thread = threading.Thread(target=restore)

    def just_then(data_root: Path, task_id: str) -> Any:
        if not away.is_set():
            thread.start()
            assert away.wait(LOCK_WAIT_TIMEOUT_S)
        return real(data_root, task_id)

    monkeypatch.setattr(thinklib, "read_task_row", just_then)
    try:
        with pytest.raises(Exception, match="backup or restore"):
            thinklib.reason(store, think, "cc-worker1", "archiving it")
    finally:
        back.set()
        thread.join(LOCK_WAIT_TIMEOUT_S)


@pytest.mark.parametrize("write", ["report", "archive", "update", "agent-move"])
def test_a_think_the_board_left_waiting_stops_the_next_write_of_an_agent(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, write: str,
) -> None:
    """The newest applied tag's chat could not be read as the board was opened; then it can, and no file moved."""
    from backend import sessions

    client, store, root, _think, _queued = tagged_chats
    task = make_task(client, "Synthetic task tagged twice in a second", project="ALPHA", status="todo")

    def board(unreadable: str = "") -> None:
        real = sessions.chat_command_tags

        def refuses(path: Path, project: str, agent: str) -> Any:
            if agent == unreadable:
                raise OSError(errno.EMFILE, "too many open files")
            return real(path, project, agent)

        with monkeypatch.context() as patch:
            patch.setattr(sessions, "chat_command_tags", refuses)
            assert client.get("/api/tasks?project=ALPHA").status_code == 200

    for agent, tag, order in (("cc-off", "#think-off", 100), ("cc-on", "#think", 101)):
        make_chat(root, "ALPHA", agent, [("2026-12-10T12:00:00", f"{tag} {task}", "seen")])
        _capture_order(root, agent, order)
        store.rebuild()
        store.command_tag_cache.clear()
        board("cc-off" if agent == "cc-on" else "")
    applied = [r["agent_id"] for r in read_rows(root / thinklib.THINK_CSV) if r["task_id"] == task]
    assert applied == ["cc-off"] and not _row_of(root, task)["think_at"], "the #think waits"
    body = {"report": {"summary": "ready"}, "archive": {}, "update": {"status": "doing"},
            "agent-move": {"agent_status": "doing", "agent_substage": "working", "reason": "taken", "request_id": "m-1"}}[write]
    answer = client.post(f"/api/tasks/{task}/{write}", json={**AGENT, **body})
    assert _refused_for_its_mark(answer), answer.text
    assert _row_of(root, task)["think_at"]


def test_a_restore_that_has_the_files_away_is_no_missing_mark(tagged_chats: Any) -> None:
    client, store, root, think, _queued = tagged_chats
    assert _refused_for_its_mark(_report(client, think))
    away, back = threading.Event(), threading.Event()

    def restore() -> None:
        with backup.BUSY:
            for name in ("tasks.csv", thinklib.STATE):
                (root / name).rename(root / f"{name}.aside")
            away.set()
            back.wait(LOCK_WAIT_TIMEOUT_S)
            for name in ("tasks.csv", thinklib.STATE):
                (root / f"{name}.aside").rename(root / name)

    thread = threading.Thread(target=restore)
    thread.start()
    assert away.wait(LOCK_WAIT_TIMEOUT_S)
    try:
        with pytest.raises(Exception, match="backup or restore"):
            thinklib.reason(store, think, "cc-worker1", "archiving it")
    finally:
        back.set()
        thread.join(LOCK_WAIT_TIMEOUT_S)
    assert thinklib.reason(store, think, "cc-worker1", "archiving it") is not None


def test_a_list_read_after_a_start_reads_the_chats_before_the_lock(tagged_chats: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import sessions

    client, store, root, think, _queued = tagged_chats
    depths: list[int] = []
    real = sessions.chat_command_tags

    def reads(path: Path, project: str, agent: str) -> Any:
        depths.append(taskreview.task_domain_depth(root))
        return real(path, project, agent)

    monkeypatch.setattr(sessions, "chat_command_tags", reads)
    store.__dict__.pop("_adopted_on", None)
    assert client.get("/api/tasks?project=ALPHA").status_code == 200
    assert _row_of(root, think)["think_at"] and len(depths) >= 3 and set(depths) == {0}


@pytest.mark.parametrize("damage", [
    "cannot be opened", "cannot be opened once", "is no JSON", "is no description", "is gone with its chat",
    "is in a folder that cannot be opened", "is in projects that cannot be listed",
])
def test_a_chat_whose_description_cannot_be_read_is_not_taken_for_gone(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    client, store, root, _think, _queued = tagged_chats
    task, write = _two_tags_in_one_second(client, store, root, "#think-off", "#think")
    write(monkeypatch)
    assert _row_of(root, task)["think_at"]
    other = make_task(client, "Synthetic task written to later", project="ALPHA", status="todo")
    beside = make_task(client, "Synthetic task marked in another chat", project="ALPHA", status="todo")
    make_chat(root, "ALPHA", "cc-beside", [("2026-12-10T12:30:00", f"#think {beside}", "seen")])
    chat = root / "projects" / "ALPHA" / "chats" / "cc-newer"
    described, real = (chat / "meta.json").read_bytes(), Path.read_text

    def later(n: int) -> None:
        body = {**AGENT, "complexity": "simple", "comment": "again", "request_id": f"l-{n}"}
        assert client.post(f"/api/tasks/{other}/assess", json=body).status_code == 200

    def refuses(path: Path, *args: Any, **kw: Any) -> str:
        if path == chat / "meta.json":
            raise OSError(errno.EMFILE, "too many open files")
        return real(path, *args, **kw)

    real_open, real_list = open, store.captured_agents
    with monkeypatch.context() as patch:
        if damage == "cannot be opened":
            patch.setattr(Path, "read_text", refuses)
            patch.setattr("builtins.open", lambda f, *a, **k: refuses(Path(f)) if f == chat / "meta.json" else real_open(f, *a, **k))
        elif damage == "cannot be opened once":   # as the list is made; a moment later it could be
            patch.setattr(store, "captured_agents", lambda *a: [m for m in real_list(*a) if m["agent_id"] != "cc-newer"])
        elif damage.startswith("is in "):
            patch.setattr(store, "captured_agents", lambda *a: [m for m in real_list(*a) if m["agent_id"] != "cc-newer"])
            if "folder" in damage:
                real_stat = Path.stat

                def no_right(path: Path, **kw: Any) -> os.stat_result:
                    if path.parent == chat:
                        raise PermissionError(errno.EACCES, "no right to this folder")
                    return real_stat(path, **kw)

                patch.setattr(Path, "stat", no_right)
            else:
                listed: list[bool] = []

                def lists(*args: Any) -> Any:
                    found = [m for m in real_list(*args) if m["agent_id"] != "cc-newer"]
                    listed.extend([True] * (not args))
                    return found

                def full_once(path: Any, real: Any) -> Any:
                    if listed and Path(path) == root / "projects":
                        listed.clear()   # just after the list of chats was made, and only then
                        raise OSError(errno.EMFILE, "too many open files")
                    return real(path)

                patch.setattr(store, "captured_agents", lists)
                for name in ("listdir", "scandir"):
                    patch.setattr(os, name, lambda path=".", real=getattr(os, name): full_once(path, real))
        elif damage == "is no JSON":
            (chat / "meta.json").write_bytes(b"{")
        elif damage == "is no description":
            (chat / "meta.json").write_bytes(b"[]")
        else:
            chat.rename(root / "moved-away")
        later(1)
    assert _row_of(root, beside)["think_at"], "the tags of other chats do not wait"
    if damage == "is gone with its chat":
        assert not _row_of(root, task)["think_at"], "as before: a chat that is gone has no order"
        return
    assert _row_of(root, task)["think_at"], "the older #think-off took the mark away"
    (chat / "meta.json").write_bytes(described)
    later(2)
    assert _row_of(root, task)["think_at"]
    assert [r["result"] for r in read_rows(root / thinklib.THINK_CSV) if r["agent_id"] == "cc-older"] == ["skipped_older"]


def test_a_tag_waits_with_all_its_tasks_while_the_order_cannot_be_told(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store, root, _think, _queued = tagged_chats
    task, write = _two_tags_in_one_second(client, store, root, "#think", "#think-off")
    beside = make_task(client, "Synthetic task named in the same message", project="ALPHA", status="todo")
    make_chat(root, "ALPHA", "cc-older", [("2026-12-10T12:00:00", f"#think {task} {beside}", "seen")])
    _capture_order(root, "cc-older", 100)
    write(monkeypatch)
    write(monkeypatch, "cc-newer")   # now the older one is read, and the applied one's chat is not
    assert not _row_of(root, task)["think_at"] and not _row_of(root, beside)["think_at"]
    assert not [r for r in read_rows(root / thinklib.THINK_CSV) if r["agent_id"] == "cc-older"]
    body = {**AGENT, "complexity": "simple", "comment": "again", "request_id": "w-3"}
    assert client.post(f"/api/tasks/{beside}/assess", json=body).status_code == 200
    assert not _row_of(root, task)["think_at"] and _row_of(root, beside)["think_at"]


def test_a_chat_kept_while_an_older_list_of_chats_is_finished_stays_kept(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import sessions

    _client, store, root, _think, _queued = tagged_chats
    real, listed = store.captured_agents, []

    def then_a_new_chat() -> Any:
        captured = real()
        if not listed:
            listed.append(1)
            make_chat(root, "ALPHA", "cc-new", [("2026-12-10T12:00:00", "hello", "hello")])
            (meta,) = [a for a in real() if a["agent_id"] == "cc-new"]
            assert sessions.stored_command_tags(store, meta) is not None
        return captured

    monkeypatch.setattr(store, "captured_agents", then_a_new_chat)
    sessions.command_tags_of_chats(store)
    assert root / "projects" / "ALPHA" / "chats" / "cc-new" / "chat.md" in store.command_tag_cache


@pytest.mark.parametrize("write", ["assess", "report"])
def test_new_tags_of_both_kinds_in_one_chat_read_its_times_once(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch, write: str,
) -> None:
    from backend import turntimes

    client, _store, root, think, queued = tagged_chats
    timed: list[str] = []
    real = turntimes.times
    monkeypatch.setattr(turntimes, "times", lambda chat, **kw: timed.append(chat.name) or real(chat, **kw))
    other = make_task(client, "Synthetic task written to", project="ALPHA", status="todo")
    timed.clear()
    body = {"complexity": "simple"} if write == "assess" else {"summary": "ready"}
    assert client.post(f"/api/tasks/{other}/{write}", json={**AGENT, **body, "request_id": "a-1"}).status_code == 200
    assert _row_of(root, think)["think_at"] and _row_of(root, queued)["priority"] == "p1"
    assert timed.count("cc-tags") == 1


def test_where_an_open_file_stops_a_restore_the_early_read_takes_turns_with_it(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The switch is on by itself on Windows only."""
    from backend import sessions

    client, store, _root, think, _queued = tagged_chats
    monkeypatch.setattr(taskreview, "OPEN_FILES_STOP_A_RESTORE", True)
    free: list[bool] = []

    def restore_could_run() -> bool:
        got: list[bool] = []

        def tries() -> None:
            if backup.BUSY.acquire(blocking=False):
                got.append(True)
                backup.BUSY.release()

        thread = threading.Thread(target=tries)
        thread.start()
        thread.join(LOCK_WAIT_TIMEOUT_S)
        return bool(got)

    for owner, name in ((ViewStore, "captured_agents"), (sessions, "chat_command_tags")):
        def opens(*args: Any, real: Any = getattr(owner, name), **kw: Any) -> Any:
            # The server's check of who is asking reads that one agent's description: not part of this.
            if not (real.__name__ == "captured_agents" and (args[1:] or kw)):
                free.append(restore_could_run())
            return real(*args, **kw)
        monkeypatch.setattr(owner, name, opens)
    taskreview.read_command_tags(store)
    assert store.command_tags_known and len(free) > 3 and not any(free) and restore_could_run()

    store.command_tags_known = False
    store.command_tag_cache.clear()
    free.clear()
    running, done = threading.Event(), threading.Event()

    def restore() -> None:
        with backup.BUSY:
            running.set()
            done.wait(LOCK_WAIT_TIMEOUT_S)

    thread = threading.Thread(target=restore)
    thread.start()
    assert running.wait(LOCK_WAIT_TIMEOUT_S)
    taskreview.read_command_tags(store)
    assert not free and not store.command_tags_known, "a file was opened beside a restore"
    for path, body in (("report", {"summary": "ready"}), ("update", {"status": "doing"}), ("archive", {})):
        answer = client.post(f"/api/tasks/{think}/{path}", json={**AGENT, **body})
        assert answer.status_code == 503 and "backup or restore" in answer.text, (path, answer.text)
    assert not free, "a file was opened beside a restore"
    done.set()
    thread.join(LOCK_WAIT_TIMEOUT_S)
    assert _refused_for_its_mark(_report(client, think))


def test_a_writer_does_not_wait_for_the_whole_early_read_where_it_takes_turns(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend import sessions

    _client, store, root, _think, _queued = tagged_chats
    for n in range(12):
        make_chat(root, "ALPHA", f"cc-many-{n}", [("2026-12-10T12:00:00", "hello", "hello")])
    monkeypatch.setattr(taskreview, "OPEN_FILES_STOP_A_RESTORE", True)
    monkeypatch.setattr(taskreview, "EARLY_READ_GIVES_WAY_S", LOCK_WAIT_TIMEOUT_S)
    read: list[str] = []
    begun, waits = threading.Event(), threading.Event()
    real = sessions.chat_command_tags

    def reads(path: Path, project: str, agent: str) -> Any:
        read.append(agent)
        begun.set()
        assert waits.wait(LOCK_WAIT_TIMEOUT_S)
        return real(path, project, agent)

    monkeypatch.setattr(sessions, "chat_command_tags", reads)
    reader = threading.Thread(target=taskreview.read_command_tags, args=(store,))
    reader.start()
    assert begun.wait(LOCK_WAIT_TIMEOUT_S)
    seen: list[int] = []

    def writes() -> None:
        with taskreview.task_write_guard(root):
            seen.append(len(read))

    writer = threading.Thread(target=writes)
    writer.start()
    deadline = time.monotonic() + LOCK_WAIT_TIMEOUT_S
    while not taskreview._task_busy_waiting and time.monotonic() < deadline:
        time.sleep(0.001)
    waits.set()
    for thread in (writer, reader):
        thread.join(LOCK_WAIT_TIMEOUT_S)
    assert seen == [1], "the writer goes in after the chat being read"
    assert len(read) > 12 and store.command_tags_known and taskreview._task_busy_waiting == 0


def test_work_that_gives_way_is_not_kept_longer_by_a_backup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(taskreview, "TASK_BACKUP_BUSY_TIMEOUT_S", LOCK_WAIT_TIMEOUT_S)

    def refused_after(**how: float) -> float:
        begun = time.monotonic()
        with pytest.raises(Exception, match="backup or restore"):
            with taskreview.acquire_backup_busy_for_task(**how):
                pass
        return time.monotonic() - begun

    took: list[float] = []

    def write() -> None:
        try:
            with taskreview.task_write_guard(tmp_path):
                pass
        except Exception:  # noqa: BLE001
            pass

    writer = threading.Thread(target=write)
    with backup.BUSY:
        writer.start()
        deadline = time.monotonic() + LOCK_WAIT_TIMEOUT_S
        while not taskreview._task_busy_waiting and time.monotonic() < deadline:
            time.sleep(0.001)
        for how in ({"timeout_s": 0.0, "gives_way_s": 3.0}, {"gives_way_s": 0.05}):
            other = threading.Thread(target=lambda h=how: took.append(refused_after(**h)))
            other.start()
            other.join(LOCK_WAIT_TIMEOUT_S)
    writer.join(LOCK_WAIT_TIMEOUT_S)
    assert len(took) == 2 and max(took) < 1.5, took


def test_a_full_read_by_a_write_ends_the_early_reads(tagged_chats: Any) -> None:
    _client, store, _root, _think, _queued = tagged_chats
    with taskreview.task_write_guard(store):
        taskreview._adopt_pending_chat_marks(store)
    assert store.command_tags_known


def test_a_second_early_read_returns_when_every_chat_is_read(tagged_chats: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Where the read takes turns with a restore. One that gave up would leave the rest to its write, under the lock."""
    _client, store, _root, _think, _queued = tagged_chats
    monkeypatch.setattr(taskreview, "OPEN_FILES_STOP_A_RESTORE", True)
    monkeypatch.setattr(taskreview, "EARLY_READ_GIVES_WAY_S", 0.01)
    listed: list[int] = []
    begun, second_waits = threading.Event(), threading.Event()
    real = store.captured_agents

    def lists() -> Any:
        listed.append(1)
        begun.set()
        assert second_waits.wait(LOCK_WAIT_TIMEOUT_S)
        return real()

    class Turn:
        """The lock of the early read, telling when the second one is at it."""
        lock = store.early_read_lock

        def __enter__(self) -> None:
            if begun.is_set():
                second_waits.set()
            self.lock.acquire()

        def __exit__(self, *_exc: Any) -> None:
            self.lock.release()

    monkeypatch.setattr(store, "captured_agents", lists)
    monkeypatch.setattr(store, "early_read_lock", Turn())
    known: list[bool] = []

    def second() -> None:
        taskreview.read_command_tags(store)
        known.append(store.command_tags_known)
        second_waits.set()   # without the lock it gives up and comes here first

    threads = [threading.Thread(target=taskreview.read_command_tags, args=(store,)), threading.Thread(target=second)]
    threads[0].start()
    assert begun.wait(LOCK_WAIT_TIMEOUT_S)
    threads[1].start()
    for thread in threads:
        thread.join(2 * LOCK_WAIT_TIMEOUT_S)
    assert known == [True] and len(listed) == 1


def test_work_that_gives_way_neither_waits_for_itself_nor_sleeps_past_a_refused_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gives_way() -> float:
        begun = time.monotonic()
        with taskreview.acquire_backup_busy_for_task(timeout_s=LOCK_WAIT_TIMEOUT_S, gives_way_s=LOCK_WAIT_TIMEOUT_S):
            return time.monotonic() - begun

    def waiting(n: int) -> None:
        deadline = time.monotonic() + LOCK_WAIT_TIMEOUT_S
        while taskreview._task_busy_waiting != n and time.monotonic() < deadline:
            time.sleep(0.001)
        assert taskreview._task_busy_waiting == n

    def writes() -> None:
        try:
            with taskreview.task_write_guard(tmp_path):
                pass
        except Exception as exc:  # noqa: BLE001
            refused.append(exc)

    refused: list[Exception] = []
    # Longer than this thread needs to see the writer wait, on a busy machine too.
    monkeypatch.setattr(taskreview, "TASK_BACKUP_BUSY_TIMEOUT_S", 1.5)
    writer = threading.Thread(target=writes)
    with taskreview.acquire_backup_busy_for_task():
        writer.start()
        waiting(1)
        assert gives_way() < LOCK_WAIT_TIMEOUT_S / 2, "it holds the lock the writer waits for"
    writer.join(LOCK_WAIT_TIMEOUT_S)
    assert not refused

    writer = threading.Thread(target=writes)
    took: list[float] = []
    other = threading.Thread(target=lambda: took.append(gives_way()))
    with backup.BUSY:   # a backup: the writer is refused after a moment
        writer.start()
        waiting(1)
        other.start()
        writer.join(LOCK_WAIT_TIMEOUT_S)
    other.join(2 * LOCK_WAIT_TIMEOUT_S)
    assert len(refused) == 1 and took and took[0] < LOCK_WAIT_TIMEOUT_S / 2
    assert taskreview._task_busy_waiting == 0


def test_two_writers_after_a_start_share_one_read(tagged_chats: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import sessions

    _client, store, root, _think, _queued = tagged_chats
    read: list[str] = []
    begun, go_on = threading.Event(), threading.Event()
    real = sessions.chat_command_tags

    def slowly(path: Path, project: str, agent: str) -> Any:
        read.append(agent)
        begun.set()
        assert go_on.wait(LOCK_WAIT_TIMEOUT_S)
        return real(path, project, agent)

    monkeypatch.setattr(sessions, "chat_command_tags", slowly)
    writers = [threading.Thread(target=taskreview.read_command_tags, args=(store,)) for _ in range(2)]
    for writer in writers:
        writer.start()
    assert begun.wait(LOCK_WAIT_TIMEOUT_S)
    # Neither holds the task lock while the chats are read: another write gets it.
    with taskreview.acquire_task_domain_lock(root):
        go_on.set()
    for writer in writers:
        writer.join(LOCK_WAIT_TIMEOUT_S)
    assert not any(writer.is_alive() for writer in writers) and len(read) == len(set(read))


@pytest.mark.parametrize("level", ["p1", "p2", "p3"])
@pytest.mark.parametrize("first", ["the list is read", "a task is written"])
def test_a_priority_tag_of_a_chat_not_published_yet_is_applied_once_whichever_comes_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str, first: str,
) -> None:
    """The class: a chat the store has not published carries #p1…#p3. A read of the list lists chats from the
    published list (no read of every chat's description from disk) and applies the tag after the next
    publication; a task write before that reads the chats from disk and applies it at once; never twice."""
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")
    start_level = "p3" if level == "p1" else "p1"

    with _operator_client(root) as client:
        store = _store_of(client)
        tid = make_task(client, "Synthetic queue tag of a new chat", project="ALPHA", status="todo")
        other = make_task(client, "Synthetic neighbour that is written", project="ALPHA", status="todo")
        assert client.post(f"/api/tasks/{tid}/update", json={"actor": "operator", "priority": start_level}).status_code == 200
        (root / taskreview.PRIORITY_STATE).write_text('{"since":"2026-12-10T10:00:00"}', encoding="utf-8")
        store.rebuild()
        store.command_tag_cache.clear()
        store.__dict__.pop("_adopted_on", None)

        # A chat captured after the last publication: on disk, not in the store's published list.
        make_chat(root, "ALPHA", "cc-newchat", [("2026-12-10T10:20:00", f"#{level} {tid}", "queued")],
                  session_ref="sess-new", stamp_session=True)
        assert all(a["agent_id"] != "cc-newchat" for a in store.agent_snapshot())

        disk_reads: list[int] = []
        real_captured = ViewStore.captured_agents

        def counted_captured(self: ViewStore, agent: str = "") -> list[dict[str, Any]]:
            if not agent:
                disk_reads.append(1)
            return real_captured(self, agent)

        monkeypatch.setattr(ViewStore, "captured_agents", counted_captured)

        def stored() -> str:
            return next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)["priority"]

        def ledger() -> list[dict[str, str]]:
            return [r for r in read_rows(root / taskreview.PRIORITY_CSV) if r.get("task_id") == tid]

        if first == "the list is read":
            assert client.get("/api/tasks?project=ALPHA").status_code == 200
            # The read listed the chats from memory: every chat's description was not read from disk for it.
            assert disk_reads == []
            assert stored() == start_level
            # The next publication, and the read that follows it: the tag is there.
            store.rebuild()
            listed = client.get("/api/tasks?project=ALPHA")
            assert {r["id"]: r for r in listed.json()["tasks"]}[tid]["priority"] == level
        else:
            # A write of any task before the publication reads the chats from disk and applies the tag first.
            moved = client.post(f"/api/tasks/{other}/assess", json={
                "request_id": f"assess-before-publish-{level}", "clarity": "clear", "comment": "written before the publication",
                "actor": "operator"})
            assert moved.status_code == 200, moved.text
            assert disk_reads
        assert stored() == level
        assert [(r["kind"], r["result"]) for r in ledger()] == [(level, "set")]

        # Everything again, in both orders: published, read, written, read. Applied once.
        store.rebuild()
        assert client.get("/api/tasks?project=ALPHA").status_code == 200
        assert client.post(f"/api/tasks/{other}/assess", json={
            "request_id": f"assess-after-{level}-{first[:5]}", "clarity": "needs_answer", "comment": "written again",
            "actor": "operator"}).status_code == 200
        store.rebuild()
        assert client.get("/api/tasks?project=ALPHA").status_code == 200
        assert stored() == level
        assert [(r["kind"], r["result"]) for r in ledger()] == [(level, "set")]
        changes = [e for e in read_rows(root / "task_events.csv")
                   if e.get("task_id") == tid and e.get("field") == "priority" and e.get("new_value") == level]
        assert len(changes) == 1, changes


@pytest.mark.parametrize("first", ["the list is read", "a task is written"])
@pytest.mark.parametrize("new_chat_at, new_chat_level, published_at, published_level", [
    ("10:20", "p3", "10:21", "p1"),      # the chat not published yet holds the older tag
    ("10:22", "p3", "10:21", "p1"),      # … holds the newer tag
    ("10:20", "p1", "10:21", "p3"),
    ("10:22", "p1", "10:21", "p3"),
])
def test_queue_tags_of_a_published_and_an_unpublished_chat_end_as_the_newest_however_they_are_found(
    tmp_path: Path, first: str, new_chat_at: str, new_chat_level: str, published_at: str, published_level: str,
) -> None:
    """The class: two chats tag one task, one of them not published yet. Whichever path finds the tags (a read of
    the list, which lists chats from memory, or a task write, which lists them from disk), and however many
    publications follow, the task ends at the level of the newest tag, and each tag is applied once."""
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")
    newest = new_chat_level if new_chat_at > published_at else published_level

    with _operator_client(root) as client:
        store = _store_of(client)
        tid = make_task(client, "Synthetic task tagged from two chats", project="ALPHA", status="todo")
        other = make_task(client, "Synthetic neighbour that is written", project="ALPHA", status="todo")
        assert client.post(f"/api/tasks/{tid}/update", json={"actor": "operator", "priority": "p2"}).status_code == 200
        (root / taskreview.PRIORITY_STATE).write_text('{"since":"2026-12-10T10:00:00"}', encoding="utf-8")
        store.rebuild()
        store.command_tag_cache.clear()
        store.__dict__.pop("_adopted_on", None)

        # After the publication: a new chat, and one more turn in a chat the store already knows.
        make_chat(root, "ALPHA", "cc-newchat", [(f"2026-12-10T{new_chat_at}:00", f"#{new_chat_level} {tid}", "queued")],
                  session_ref="sess-new", stamp_session=True)
        make_chat(root, "ALPHA", "cc-worker1", [("2026-12-10T10:00:00", "start working", "ready"),
                                                (f"2026-12-10T{published_at}:00", f"#{published_level} {tid}", "queued")],
                  session_ref="sess-w1", stamp_session=True)
        assert all(a["agent_id"] != "cc-newchat" for a in store.agent_snapshot())

        def listed() -> str:
            answer = client.get("/api/tasks?project=ALPHA")
            assert answer.status_code == 200, answer.text
            return {r["id"]: r for r in answer.json()["tasks"]}[tid]["priority"]

        if first == "a task is written":
            assert client.post(f"/api/tasks/{other}/assess", json={
                "request_id": "assess-two-chats", "clarity": "clear", "comment": "written before the publication",
                "actor": "operator"}).status_code == 200
        seen = [listed()]
        for _ in range(2):
            store.rebuild()
            seen.append(listed())
        assert seen == [newest, newest, newest]
        stored = next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)["priority"]
        assert stored == newest
        ledger = sorted((r["agent_id"], r["kind"]) for r in read_rows(root / taskreview.PRIORITY_CSV) if r.get("task_id") == tid)
        assert ledger == sorted([("cc-newchat", new_chat_level), ("cc-worker1", published_level)])


@pytest.mark.parametrize("found_by", ["the list is read", "a task is written"])
def test_an_older_queue_tag_found_after_a_newer_one_was_applied_does_not_stand_over_it(tmp_path: Path, found_by: str) -> None:
    """A tag whose chat reaches the server late (after a newer tag of another chat was applied) is recorded and
    leaves the newer level; the same on both paths and after any number of publications."""
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")
    with _operator_client(root) as client:
        store = _store_of(client)
        tid = make_task(client, "Synthetic task with a late older tag", project="ALPHA", status="todo")
        other = make_task(client, "Synthetic neighbour that is written", project="ALPHA", status="todo")
        (root / taskreview.PRIORITY_STATE).write_text('{"since":"2026-12-10T10:00:00"}', encoding="utf-8")
        make_chat(root, "ALPHA", "cc-worker1", [("2026-12-10T10:00:00", "start working", "ready"),
                                                ("2026-12-10T10:21:00", f"#p1 {tid}", "queued")],
                  session_ref="sess-w1", stamp_session=True)
        store.rebuild()
        store.__dict__.pop("_adopted_on", None)

        def listed() -> str:
            answer = client.get("/api/tasks?project=ALPHA")
            assert answer.status_code == 200, answer.text
            return {r["id"]: r for r in answer.json()["tasks"]}[tid]["priority"]

        assert listed() == "p1"
        # Only now does the chat with the older tag appear.
        make_chat(root, "ALPHA", "cc-latechat", [("2026-12-10T10:20:00", f"#p3 {tid}", "queued")],
                  session_ref="sess-late", stamp_session=True)
        if found_by == "a task is written":
            assert client.post(f"/api/tasks/{other}/assess", json={
                "request_id": "assess-late-chat", "clarity": "clear", "comment": "written before the publication",
                "actor": "operator"}).status_code == 200
        seen = []
        for _ in range(2):
            store.rebuild()
            seen.append(listed())
        assert seen == ["p1", "p1"]
        ledger = sorted((r["agent_id"], r["kind"], r["result"]) for r in read_rows(root / taskreview.PRIORITY_CSV)
                        if r.get("task_id") == tid)
        assert ledger == [("cc-latechat", "p3", "skipped_older"), ("cc-worker1", "p1", "set")]


_QUEUE_TAGS = [("cc-chata", "2026-12-10T10:20:00", "p3"), ("cc-chatb", "2026-12-10T10:21:00", "p1")]


def _queue_tag_cases() -> list[tuple[int, tuple[str, ...]]]:
    """Every sequence: one thing after the first tag, two after the second; every set of chats published before."""
    import itertools

    events = ["read", "write", "rebuild", "none"]
    return [(mask, (e1, "none", e2, e3)) for mask in range(4) for e1, e2, e3 in itertools.product(events, repeat=3)]


@pytest.mark.parametrize("published,events", _queue_tag_cases())
def test_the_latest_queue_tag_wins_whatever_comes_between(tmp_path: Path, published: int, events: tuple[str, ...]) -> None:
    """The data critic's class test. Tags are typed in the order of their times; some chats are already
    published, some are new and not published yet. Whatever comes between (a list read, a task write, a
    publication), the task's queue priority is the one of the latest #p tag by its time."""
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")
    with _operator_client(root) as client:
        store = _store_of(client)
        tid = make_task(client, "Synthetic queue tags of two chats", project="ALPHA", status="todo")
        other = make_task(client, "Synthetic neighbour that is written", project="ALPHA", status="todo")
        (root / taskreview.PRIORITY_STATE).write_text('{"since":"2026-12-10T10:00:00"}', encoding="utf-8")
        old = [("2026-12-10T10:05:00", "an earlier turn", "ok")]
        for idx, (agent, _at, _level) in enumerate(_QUEUE_TAGS):
            if published >> idx & 1:                         # this chat exists and is published before any tag
                make_chat(root, "ALPHA", agent, old, session_ref=f"sess-{agent}", stamp_session=True)
        store.rebuild()
        store.command_tag_cache.clear()
        store.__dict__.pop("_adopted_on", None)
        n = 0

        def do(event: str) -> None:
            nonlocal n
            n += 1
            if event == "read":
                assert client.get("/api/tasks?project=ALPHA").status_code == 200
            elif event == "rebuild":
                store.rebuild()
            elif event == "write":
                r = client.post(f"/api/tasks/{other}/assess", json={"request_id": f"w-{n}", "clarity": "clear",
                                                                      "comment": f"write {n}", "actor": "operator"})
                assert r.status_code == 200, r.text

        steps = iter(events)
        for idx, (agent, at, level) in enumerate(_QUEUE_TAGS):     # the tags are typed in the order of their times
            turns = (old if published >> idx & 1 else []) + [(at, f"#{level} {tid}", "queued")]
            make_chat(root, "ALPHA", agent, turns, session_ref=f"sess-{agent}", stamp_session=True)
            do(next(steps))
            do(next(steps))
        for event in ("rebuild", "read", "write", "rebuild", "read"):   # everything settles
            do(event)
        stored = next(r for r in read_rows(root / "tasks.csv") if r["id"] == tid)["priority"]
        ledger = [(r["kind"], r["result"]) for r in read_rows(root / taskreview.PRIORITY_CSV) if r.get("task_id") == tid]
        was = "".join("P" if published >> i & 1 else "n" for i in range(2))
        assert stored == "p1", f"published before (p3,p1 chats)={was}, events {events}: stored {stored}, ledger in order applied {ledger}"


# ---------------------------------------------------------------------------
# Wave 2: Control Center 3x3, Task Thread Entries, Batch Slices & Comments
# ---------------------------------------------------------------------------


def test_wave2_progress_vs_decision_entries_review_stage_vocab_and_legacy_synthesis(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        store = _store_of(client)
        # 1. Pre-existing legacy pending-report task (0 rows in task_entries.csv) synthesizes on read.
        tk_legacy = make_task(
            client,
            "Legacy billing export cleanup",
            project="ALPHA",
            status="review",
            description="Export invoices as UTF-8 CSV without BOM.",
        )
        ent = ENTITIES["task"]
        csvio.rewrite_rows(
            root / ent.csv,
            ent.columns,
            lambda rows: bool([
                r.update({"agent_done_by": "cc-worker1", "agent_done_at": "2026-12-10T11:00:00", "agent_done_note": "Shipped UTF-8 exporter"})
                for r in rows if r.get("id") == tk_legacy
            ]),
        )
        # Also test legacy CSV row in task_agent_state.csv with 'clarify' -> normalized transparently to 'to_launch'.
        tk_old_state = make_task(client, "Old clarify CSV row", project="ALPHA", status="todo")
        old_state_row = {col: "" for col in TASK_AGENT_STATE_COLUMNS}
        old_state_row.update({
            "id": "tas_legacy000001",
            "task_id": tk_old_state,
            "seq": "1",
            "op_id": "op_legacy000001",
            "at": "2026-12-10T11:05:00",
            "actor": "cc-worker1",
            "transition_kind": "ask_human",
            "agent_status": "review",
            "agent_substage": "clarify",
            "reason": "Legacy clarify row",
            "submission_id": "sub_legacy000001",
            "owner_agent": "cc-worker1",
            "ball": "operator",
        })
        csvio.append_row(root / taskreview.TASK_AGENT_STATE_CSV, TASK_AGENT_STATE_COLUMNS, old_state_row)
        store.rebuild_tasks()

        # 2. Task with ONLY progress entries stays in Task Thread and NEVER projects onto Control Center.
        tk_prog = make_task(client, "Background indexing job", project="ALPHA", status="doing")
        r_prog = client.post(
            f"/api/tasks/{tk_prog}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-prog-1",
                "entry_class": "progress",
                "kind": "critic_round",
                "headline": "Code critic round 1 passed",
                "body_md": "All unit checks green.",
            },
        )
        assert r_prog.status_code == 200, r_prog.text
        assert r_prog.json()["entry"]["status"] == "logged"

        # 3. No-chatter gate: empty headline WITHOUT choices is 422; empty headline WITH choices succeeds!
        tk_q = make_task(client, "Choose webhook retry backoff", project="ALPHA", status="todo")
        r_empty_fail = client.post(
            f"/api/tasks/{tk_q}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-empty-fail",
                "entry_class": "decision",
                "kind": "question",
                "headline": "",
            },
        )
        assert r_empty_fail.status_code == 422

        # Entering review before doing auto-derives stage == 'to_launch'
        r_no_chatter = client.post(
            f"/api/tasks/{tk_q}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-nochatter-ok",
                "entry_class": "decision",
                "kind": "question",
                "choices": [
                    {
                        "question_id": "q_backoff",
                        "prompt": "Which retry schedule should webhooks use?",
                        "options": ["Exponential (1m, 5m, 30m)", "Fixed 5m intervals"],
                        "recommended_idx": 0,
                    },
                ],
            },
        )
        assert r_no_chatter.status_code == 200, r_no_chatter.text
        assert r_no_chatter.json()["entry"]["stage"] == "to_launch"
        assert r_no_chatter.json()["entry"]["headline"] == ""

        # Entering review AFTER doing auto-derives stage == 'doing_blocked', and ball='coordinator' routes to coordinator counts!
        tk_doing_blk = make_task(client, "Database migration lock timeout", project="ALPHA", status="todo")
        client.post(
            f"/api/tasks/{tk_doing_blk}/agent-move",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-start-doing",
                "agent_status": "doing",
                "agent_substage": "working",
                "reason": "Started migration work",
            },
        ).raise_for_status()
        r_blk = client.post(
            f"/api/tasks/{tk_doing_blk}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-coord-blk",
                "entry_class": "decision",
                "kind": "blocker",
                "ball": "coordinator",
                "headline": "Need lock order coordination with sibling worker",
            },
        )
        assert r_blk.status_code == 200, r_blk.text
        assert r_blk.json()["entry"]["stage"] == "doing_blocked"
        assert r_blk.json()["entry"]["ball"] == "coordinator"

        snap = client.get("/api/control-center?project=ALPHA")
        assert snap.status_code == 200, snap.text
        sdata = snap.json()
        card_ids = {c["task_id"]: c for c in sdata["cards"]}

        assert tk_prog not in card_ids  # progress never exits onto Control Center
        assert card_ids[tk_legacy]["stage"] == "to_accept"
        assert card_ids[tk_legacy]["face"] == "delivery"
        assert card_ids[tk_old_state]["stage"] == "to_launch"  # legacy 'clarify' normalized!
        assert card_ids[tk_q]["stage"] == "to_launch"
        assert card_ids[tk_q]["headline"] == "Which retry schedule should webhooks use?"
        assert card_ids[tk_doing_blk]["stage"] == "doing_blocked"
        assert card_ids[tk_doing_blk]["ball"] == "coordinator"
        assert sdata["counts"]["coordinator"]["doing_blocked"]["may_need"] == 1

        prog_thread = client.get(f"/api/tasks/{tk_prog}/thread").json()
        assert prog_thread["active_card"] is None
        assert len(prog_thread["entries"]) == 1
        assert prog_thread["entries"][0]["kind"] == "critic_round"


def test_wave2_single_card_merges_q1_and_q2_while_supersedes_replaces_v1_with_v2_keeping_history(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        tk_merge = make_task(client, "OAuth callback parameters", project="ALPHA", status="doing")
        r_q1 = client.post(
            f"/api/tasks/{tk_merge}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-q1",
                "entry_class": "decision",
                "kind": "question",
                "headline": "State parameter storage",
                "choices": [{"question_id": "q_state", "prompt": "Where to store OAuth state?", "options": ["Cookie", "Session DB"]}],
                "leftovers": ["Clean up legacy OAuth v1 fixture"],
            },
        )
        assert r_q1.status_code == 200, r_q1.text
        e_q1 = r_q1.json()["entry"]["entry_id"]

        # Second open question WITHOUT supersedes_entry_id: both stay open, merged into STRICTLY 1 card!
        r_q2 = client.post(
            f"/api/tasks/{tk_merge}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-q2",
                "entry_class": "decision",
                "kind": "question",
                "headline": "PKCE enforcement",
                "choices": [{"question_id": "q_pkce", "prompt": "Require S256 PKCE for all clients?", "options": ["Yes", "Public clients only"]}],
            },
        )
        assert r_q2.status_code == 200, r_q2.text
        e_q2 = r_q2.json()["entry"]["entry_id"]

        snap1 = client.get("/api/control-center?project=ALPHA").json()
        matching_cards = [c for c in snap1["cards"] if c["task_id"] == tk_merge]
        assert len(matching_cards) == 1
        merged_card = matching_cards[0]
        assert merged_card["entry_ids"] == [e_q1, e_q2]
        assert [c["question_id"] for c in merged_card["choices"]] == ["q_state", "q_pkce"]
        assert len(merged_card["leftovers"]) == 1

        # Now supersede Q1 -> v2: v1 gets status='superseded' & superseded_by_entry_id=v2 in Task Thread;
        # Control Center shows v2 + Q2 (no duplicate v1)!
        r_q1_v2 = client.post(
            f"/api/tasks/{tk_merge}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-q1-v2",
                "entry_class": "decision",
                "kind": "question",
                "supersedes_entry_id": e_q1,
                "headline": "State parameter storage (v2)",
                "choices": [
                    {
                        "question_id": "q_state_v2",
                        "prompt": "Signed cookie TTL for OAuth state?",
                        "options": ["5 minutes", "15 minutes"],
                    }
                ],
            },
        )
        assert r_q1_v2.status_code == 200, r_q1_v2.text
        e_q1_v2 = r_q1_v2.json()["entry"]["entry_id"]

        snap2 = client.get("/api/control-center?project=ALPHA").json()
        cards2 = [c for c in snap2["cards"] if c["task_id"] == tk_merge]
        assert len(cards2) == 1
        assert cards2[0]["entry_ids"] == [e_q2, e_q1_v2]
        assert [c["question_id"] for c in cards2[0]["choices"]] == ["q_pkce", "q_state_v2"]
        assert cards2[0]["leftovers"] == []

        thread = client.get(f"/api/tasks/{tk_merge}/thread").json()
        entries_by_id = {e["entry_id"]: e for e in thread["entries"]}
        assert entries_by_id[e_q1]["status"] == "superseded"
        assert entries_by_id[e_q1]["superseded_by_entry_id"] == e_q1_v2
        assert entries_by_id[e_q1_v2]["supersedes_entry_id"] == e_q1
        assert entries_by_id[e_q1_v2]["status"] == "open"
        assert entries_by_id[e_q2]["status"] == "open"


def test_wave2_batch_summary_packs_cards_and_slices_zero_sibling_lines_into_task_thread(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        t1 = make_task(client, "Auth cookie flags", project="ALPHA", status="review")
        t2 = make_task(client, "CSRF header check", project="ALPHA", status="review")
        t3 = make_task(client, "Session rotation", project="ALPHA", status="review")
        for idx, (tid, msg) in enumerate([(t1, "Cookie flag ready"), (t2, "CSRF ready"), (t3, "Rotation ready")], start=1):
            client.post(
                f"/api/tasks/{tid}/entries",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": f"w2-b-deliv-{idx}",
                    "entry_class": "decision",
                    "kind": "delivery",
                    "stage": "to_accept",
                    "headline": msg,
                },
            ).raise_for_status()

        r_batch = client.post(
            "/api/control-center/batches",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-batch-create-1",
                "project": "ALPHA",
                "stage": "to_accept",
                "human_attention": "may_need",
                "title": "Security wave handover",
                "summary": "Three session hardening deliveries",
                "intro_md": "Shared rollout note: deploy behind flag `AUTH_V2`.",
                "task_ids": [t1, t2, t3],
                "sections": [
                    {"task_id": t1, "slice_md": "UNIQUE_T1_FACT: SameSite=Lax enabled on login cookie."},
                    {"task_id": t2, "slice_md": "SECRET_T2_ONLY: Double-submit token checked on mutations."},
                    {"task_id": t3, "slice_md": "SECRET_T3_ONLY: Session ID rotated after privilege change."},
                ],
            },
        )
        assert r_batch.status_code == 200, r_batch.text
        note_id = r_batch.json()["note_id"]
        assert note_id.startswith("nt_")

        snap = client.get("/api/control-center?project=ALPHA").json()
        assert len(snap["batches"]) == 1
        bview = snap["batches"][0]
        assert bview["note_id"] == note_id
        assert bview["total_n"] == 3
        assert bview["resolved_n"] == 0
        # Packed into 1 batch on My desk: my_desk counts the batch as 1 item, not 3 unpacked + 1!
        assert snap["counts"]["my_desk"]["to_accept"]["may_need"] == 1
        for c in snap["cards"]:
            if c["task_id"] in (t1, t2, t3):
                assert c["packed_in_batch_note_id"] == note_id

        # Check task_thread slice isolation for t1: STRICTLY ZERO lines/mentions of t2 or t3!
        th1 = client.get(f"/api/tasks/{t1}/thread")
        assert th1.status_code == 200, th1.text
        th1_data = th1.json()
        assert len(th1_data["batch_slices"]) == 1
        sl1 = th1_data["batch_slices"][0]
        assert sl1["note_id"] == note_id
        assert "AUTH_V2" in sl1["intro_md"]
        assert "UNIQUE_T1_FACT" in sl1["slice_md"]
        for forbidden in (t2, t3, "SECRET_T2_ONLY", "SECRET_T3_ONLY", "CSRF header", "Session rotation"):
            assert forbidden not in sl1["slice_md"]
            assert forbidden not in sl1["intro_md"]


def test_wave2_item_comments_without_stage_change_and_extended_verdicts_deliver_via_outbox_with_undo(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        tk = make_task(
            client,
            "Export audit trail PDF",
            project="ALPHA",
            status="doing",
            description="Generate A4 PDF with table borders and page numbers.",
        )
        r_entry = client.post(
            f"/api/tasks/{tk}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-cmt-entry",
                "entry_class": "decision",
                "kind": "question",
                "choices": [
                    {
                        "question_id": "q_orientation",
                        "prompt": "Default page orientation?",
                        "options": ["Portrait", "Landscape"],
                        "recommended_idx": 0,
                    }
                ],
                "before_after": {
                    "before": "Plain HTML table",
                    "after": "Paged PDF layout",
                    "images": [{"id": "img_preview", "url": "/static/mock.png", "caption": "Draft A4", "slot": "after"}],
                },
            },
        )
        assert r_entry.status_code == 200, r_entry.text
        entry_id = r_entry.json()["entry"]["entry_id"]
        sub_id = r_entry.json()["submission_id"]

        # 1. Operator posts per-node comments + request_details=True WITHOUT changing task status or Review stage!
        r_cmt = client.post(
            f"/api/tasks/{tk}/comments",
            json={
                "request_id": "w2-op-cmt-1",
                "request_details": True,
                "comments": [
                    {
                        "target_key": "image:img_preview",
                        "target_label": "Draft A4",
                        "entry_id": entry_id,
                        "comment": "Footer margin looks clipped at 12mm.",
                    },
                    {
                        "target_key": "block:before_after",
                        "target_label": "Before / After",
                        "entry_id": entry_id,
                        "comment": "Show row count benchmark too.",
                    },
                ],
            },
        )
        assert r_cmt.status_code == 200, r_cmt.text
        assert r_cmt.json()["detail_requested_at"] != ""

        thread_mid = client.get(f"/api/tasks/{tk}/thread").json()
        assert thread_mid["status"] == "doing"
        assert thread_mid["agent_state"]["agent_status"] == "review"
        assert thread_mid["agent_state"]["agent_substage"] == "doing_blocked"
        assert thread_mid["active_card"]["detail_requested_at"] != ""
        assert len(thread_mid["item_comments"]) == 2

        inbox1 = [m for m in msgledger.read_rows(root) if m["to_agent"] == "cc-worker1"]
        assert len(inbox1) == 1
        assert "[Draft A4 (image:img_preview)] Footer margin looks clipped at 12mm." in inbox1[0]["text"]
        assert "[Before / After (block:before_after)] Show row count benchmark too." in inbox1[0]["text"]

        # 2. Verdict answer_and_resume with choice_answers + item_comments delivers attribution and resolves entry!
        r_verd = client.post(
            f"/api/tasks/{tk}/verdict",
            json={
                "request_id": "w2-ans-resume-1",
                "expected_submission_id": sub_id,
                "action": "answer_and_resume",
                "choice_answers": [{"question_id": "q_orientation", "selected_indices": [1]}],
                "item_comments": [
                    {
                        "target_key": "question:q_orientation",
                        "target_label": "Default page orientation?",
                        "entry_id": entry_id,
                        "comment": "Wide audit tables need Landscape.",
                    }
                ],
            },
        )
        assert r_verd.status_code == 200, r_verd.text
        verdict_op_id = r_verd.json()["op_id"]
        assert r_verd.json()["agent_status"] == "doing"

        inbox2 = [m for m in msgledger.read_rows(root) if m["to_agent"] == "cc-worker1"]
        assert len(inbox2) == 2
        latest_msg = inbox2[-1]["text"]
        assert "Landscape" in latest_msg
        assert "[Default page orientation? (question:q_orientation)] Wide audit tables need Landscape." in latest_msg

        thread_res = client.get(f"/api/tasks/{tk}/thread").json()
        assert thread_res["active_card"] is None
        q_entry = next(e for e in thread_res["entries"] if e["entry_id"] == entry_id)
        assert q_entry["status"] == "resolved"
        assert q_entry["choices"][0]["selected_indices"] == [1]

        # 3. Undo via POST /api/control-center/undo re-opens the decision card!
        r_undo = client.post(
            "/api/control-center/undo",
            json={"request_id": "w2-cc-undo-1", "op_id": verdict_op_id},
        )
        assert r_undo.status_code == 200, r_undo.text
        thread_undone = client.get(f"/api/tasks/{tk}/thread").json()
        assert thread_undone["active_card"] is not None
        q_entry_reopened = next(e for e in thread_undone["entries"] if e["entry_id"] == entry_id)
        assert q_entry_reopened["status"] == "open"

        # 4. Also verify pause_to_todo (priority + think) and archive_proposal!
        reopened_sub = thread_undone["active_card"]["submission_id"]
        r_pause = client.post(
            f"/api/tasks/{tk}/verdict",
            json={
                "request_id": "w2-pause-todo",
                "expected_submission_id": reopened_sub,
                "action": "pause_to_todo",
                "priority": "p1",
                "think": True,
            },
        )
        assert r_pause.status_code == 200, r_pause.text
        tk_meta = client.get(f"/api/tasks/{tk}").json()["metadata"]
        assert tk_meta["status"] == "todo"
        assert tk_meta["priority"] == "p1"
        assert tk_meta["think_at"] != ""

        ag_prop = client.post(
            "/api/tasks",
            headers=_mcp_headers(),
            json={
                "project": "ALPHA",
                "agent_id": "cc-worker1",
                "created_date": "2612-10",
                "created_time": "12:00",
                "title": "Optional telemetry cleanup proposal",
                "tags": "ag_idea",
            },
        ).json()["metadata"]["id"]
        prop_sub = client.post(
            f"/api/tasks/{ag_prop}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-prop-1",
                "entry_class": "decision",
                "kind": "proposal",
                "headline": "Remove unused counter histogram",
            },
        ).json()["submission_id"]
        r_arch = client.post(
            f"/api/tasks/{ag_prop}/verdict",
            json={
                "request_id": "w2-arch-prop",
                "expected_submission_id": prop_sub,
                "action": "archive_proposal",
            },
        )
        assert r_arch.status_code == 200, r_arch.text
        assert client.get(f"/api/tasks/{ag_prop}").json()["metadata"]["archived_at"] != ""


def test_wave2_crash_replay_and_delete_restore_preserve_all_three_new_ledgers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend import project_admin
    from backend.routers.tasks_extra import restore_deleted_task

    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        store = _store_of(client)
        tk1 = make_task(client, "Crash-safe entry task", project="ALPHA", status="doing")
        tk2 = make_task(client, "Crash-safe batch sibling", project="ALPHA", status="review")

        # 1. Simulate SIGKILL right after committed_intent is written (before _apply_op_projections)!
        real_apply = taskreview._apply_op_projections

        def simulated_sigkill(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("SIGKILL_AFTER_COMMITTED_INTENT")

        monkeypatch.setattr(taskreview, "_apply_op_projections", simulated_sigkill)
        with pytest.raises(RuntimeError, match="SIGKILL_AFTER_COMMITTED_INTENT"):
            client.post(
                f"/api/tasks/{tk1}/entries",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": "w2-crash-entry",
                    "entry_class": "decision",
                    "kind": "delivery",
                    "stage": "to_accept",
                    "headline": "Crash-tested delivery",
                },
            )
        assert not (root / taskreview.TASK_ENTRIES_CSV).exists()

        # Restore _apply_op_projections and run recovery -> entry projects cleanly with 0 duplicates!
        monkeypatch.setattr(taskreview, "_apply_op_projections", real_apply)
        assert taskreview.resume_task_ops_root(root, store=store) is True
        entries_on_disk = [r for r in csvio.read_rows(root / taskreview.TASK_ENTRIES_CSV) if r.get("task_id") == tk1]
        assert len(entries_on_disk) == 1
        first_eid = str(entries_on_disk[0]["entry_id"])

        # Add a second entry, 2 comments on first_eid in ONE request, a 3rd comment on first_eid in a
        # separate request, and a 4th comment on the card without entry_id!
        client.post(
            f"/api/tasks/{tk1}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-second-entry",
                "entry_class": "decision",
                "kind": "question",
                "headline": "Follow-up question on same task",
            },
        ).raise_for_status()
        client.post(
            f"/api/tasks/{tk1}/comments",
            json={
                "request_id": "w2-del-cmt-pair",
                "comments": [
                    {
                        "target_key": "choice:opt_a",
                        "target_label": "Option A",
                        "entry_id": first_eid,
                        "comment": "First comment referencing first_eid",
                    },
                    {
                        "target_key": "choice:opt_b",
                        "target_label": "Option B",
                        "entry_id": first_eid,
                        "comment": "Second comment referencing the exact same first_eid",
                    },
                ],
            },
        ).raise_for_status()
        client.post(
            f"/api/tasks/{tk1}/comments",
            json={
                "request_id": "w2-del-cmt-third",
                "comments": [
                    {
                        "target_key": "block:evidence",
                        "target_label": "Evidence",
                        "entry_id": first_eid,
                        "comment": "Third comment referencing first_eid from separate request",
                    },
                ],
            },
        ).raise_for_status()
        client.post(
            f"/api/tasks/{tk1}/comments",
            json={
                "request_id": "w2-del-cmt-card",
                "comments": [{"target_key": f"card:{tk1}", "target_label": "Card", "comment": "Keep across restore"}],
            },
        ).raise_for_status()
        # Create a single-task batch on tk1 and undo it so control_center_batches.csv holds 2 events
        # sharing the exact same batch_id ('open' + 'undone'), plus an active shared batch on [tk1, tk2]!
        single_batch = client.post(
            "/api/control-center/batches",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-del-single-batch",
                "project": "ALPHA",
                "stage": "to_accept",
                "human_attention": "may_need",
                "title": "Undone single-task batch",
                "task_ids": [tk1],
                "sections": [{"task_id": tk1, "slice_md": "Draft slice"}],
            },
        )
        assert single_batch.status_code == 200, single_batch.text
        client.post(
            "/api/control-center/undo",
            json={"request_id": "w2-del-single-batch-undo", "op_id": single_batch.json()["op_id"]},
        ).raise_for_status()
        client.post(
            "/api/control-center/batches",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-del-batch",
                "project": "ALPHA",
                "stage": "to_accept",
                "human_attention": "may_need",
                "title": "Restore test batch",
                "task_ids": [tk1, tk2],
                "sections": [
                    {"task_id": tk1, "slice_md": "Slice 1"},
                    {"task_id": tk2, "slice_md": "Slice 2"},
                ],
            },
        ).raise_for_status()

        from collections import Counter

        checked_ledgers = (
            "tasks.csv",
            "task_events.csv",
            taskreview.TASK_AGENT_STATE_CSV,
            taskreview.TASK_ENTRIES_CSV,
            taskreview.TASK_ITEM_COMMENTS_CSV,
            taskreview.CONTROL_CENTER_BATCHES_CSV,
        )

        def row_multiset(csv_name: str) -> Counter[tuple[tuple[str, str], ...]]:
            return Counter(
                tuple(sorted((k, v) for k, v in r.items() if k and v))
                for r in csvio.read_rows(root / csv_name)
            )

        before_task_del = {name: row_multiset(name) for name in checked_ledgers}
        assert sum(before_task_del[taskreview.TASK_ENTRIES_CSV].values()) == 2
        assert sum(before_task_del[taskreview.TASK_ITEM_COMMENTS_CSV].values()) == 4
        assert sum(before_task_del[taskreview.CONTROL_CENTER_BATCHES_CSV].values()) == 3

        # 2. Task delete -> restore preserves EVERY row 1-to-1 by exact Counter equality!
        del_resp = client.post(f"/api/tasks/{tk1}/delete")
        assert del_resp.status_code == 200, del_resp.text
        trash_dir = del_resp.json()["trash"]
        assert del_resp.json()["moved"]["task_entries"] == 2
        assert del_resp.json()["moved"]["task_item_comments"] == 4
        assert del_resp.json()["moved"]["control_center_batches"] == 2
        for per_task_csv in (
            "tasks.csv",
            "task_events.csv",
            taskreview.TASK_AGENT_STATE_CSV,
            taskreview.TASK_ENTRIES_CSV,
            taskreview.TASK_ITEM_COMMENTS_CSV,
        ):
            assert not [
                r for r in csvio.read_rows(root / per_task_csv)
                if r.get("task_id") == tk1 or r.get("id") == tk1
            ], f"orphan live rows remained in {per_task_csv}"

        restore_deleted_task(store, trash_dir)
        after_task_restore = {name: row_multiset(name) for name in checked_ledgers}
        for name in checked_ledgers:
            assert after_task_restore[name] == before_task_del[name], f"mismatch in {name} after task restore"

        # 3. Project delete -> restore preserves EVERY row 1-to-1 across all ledgers by exact Counter equality!
        proj_del = project_admin.delete_project_data(store, "ALPHA")
        assert not csvio.read_rows(root / taskreview.CONTROL_CENTER_BATCHES_CSV)
        assert not csvio.read_rows(root / taskreview.TASK_ENTRIES_CSV)
        assert not csvio.read_rows(root / taskreview.TASK_ITEM_COMMENTS_CSV)
        project_admin.restore_project_archive(store, Path(proj_del["trash"]))
        after_proj_restore = {name: row_multiset(name) for name in checked_ledgers}
        for name in checked_ledgers:
            assert after_proj_restore[name] == before_task_del[name], f"mismatch in {name} after project restore"


def test_wave2_task_delete_refuses_conflict_before_first_write_with_409_and_resumes_interrupted_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections import Counter
    from backend.entities import TASK_ITEM_COMMENT_COLUMNS
    from backend.routers.tasks_extra import restore_deleted_task

    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        store = _store_of(client)
        tk = make_task(client, "Atomic delete & retry task", project="ALPHA", status="doing")
        e_resp = client.post(
            f"/api/tasks/{tk}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-atomic-e1",
                "entry_class": "decision",
                "kind": "delivery",
                "stage": "to_accept",
                "headline": "Atomic delete check",
            },
        )
        assert e_resp.status_code == 200
        eid = e_resp.json()["entry"]["entry_id"]
        c_resp = client.post(
            f"/api/tasks/{tk}/comments",
            json={
                "request_id": "w2-atomic-c1",
                "comments": [
                    {"target_key": "choice:1", "target_label": "C1", "entry_id": eid, "comment": "Alpha"},
                    {"target_key": "choice:2", "target_label": "C2", "entry_id": eid, "comment": "Beta"},
                ],
            },
        )
        assert c_resp.status_code == 200
        first_cid = c_resp.json()["comments"][0]["comment_id"]

        ledgers = (
            "tasks.csv",
            "task_events.csv",
            taskreview.TASK_AGENT_STATE_CSV,
            taskreview.TASK_ENTRIES_CSV,
            taskreview.TASK_ITEM_COMMENTS_CSV,
        )

        def snap() -> dict[str, Counter[tuple[tuple[str, str], ...]]]:
            return {
                name: Counter(
                    tuple(sorted((k, v) for k, v in r.items() if k and v))
                    for r in csvio.read_rows(root / name)
                )
                for name in ledgers
            }

        baseline = snap()

        # 1. Seed a conflicting unfinished archive row for first_cid -> delete MUST return 409 (not 500)
        #    BEFORE touching a single row in any live CSV!
        conflict_trash = root / ".trash" / "tasks" / f"{tk}-20261214-010101"
        conflict_trash.mkdir(parents=True, exist_ok=True)
        conflict_marker = conflict_trash.with_name(conflict_trash.name + ".unfinished")
        conflict_marker.touch()
        tampered_row = {col: "" for col in TASK_ITEM_COMMENT_COLUMNS}
        tampered_row.update({
            "comment_id": first_cid,
            "task_id": tk,
            "entry_id": eid,
            "target_key": "choice:1",
            "target_label": "C1",
            "comment": "TAMPERED_IN_UNFINISHED_TRASH",
        })
        csvio.append_row(conflict_trash / taskreview.TASK_ITEM_COMMENTS_CSV, TASK_ITEM_COMMENT_COLUMNS, tampered_row)

        quiet = TestClient(client.app, raise_server_exceptions=False, cookies=client.cookies)
        refused = quiet.post(f"/api/tasks/{tk}/delete")
        assert refused.status_code == 409, refused.text
        assert snap() == baseline, "refused delete modified live ledgers!"

        # Remove tampered unfinished marker so clean delete can proceed into a fresh archive.
        conflict_marker.unlink()

        # 2. Simulate an unexpected interruption mid-delete (after task_entries.csv moved, before comments/tasks.csv)
        real_split = tasks_extra.split_rows

        def crash_on_comments(data_root: Path, trash: Path, csv_name: str, *rest: Any) -> int:
            if csv_name == taskreview.TASK_ITEM_COMMENTS_CSV:
                raise OSError("disk hiccup before comments")
            return real_split(data_root, trash, csv_name, *rest)

        with monkeypatch.context() as mp:
            mp.setattr(tasks_extra, "split_rows", crash_on_comments)
            with pytest.raises(OSError, match="disk hiccup"):
                client.post(f"/api/tasks/{tk}/delete")

        # tasks.csv is removed LAST, so the task is still visible (not a half-deleted 404), and retry finishes it!
        assert client.get(f"/api/tasks/{tk}").status_code == 200
        retry_del = client.post(f"/api/tasks/{tk}/delete")
        assert retry_del.status_code == 200, retry_del.text
        for name in ledgers:
            assert not [
                r for r in csvio.read_rows(root / name)
                if r.get("task_id") == tk or r.get("id") == tk
            ]
        restore_deleted_task(store, retry_del.json()["trash"])
        assert snap() == baseline


def test_wave2_batch_create_crash_after_note_write_creates_strictly_one_note_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        t1 = make_task(client, "Batch note idempotency 1", project="ALPHA", status="review")
        t2 = make_task(client, "Batch note idempotency 2", project="ALPHA", status="review")
        payload = {
            "agent_id": "cc-worker1",
            "request_id": "w2-single-note-batch",
            "project": "ALPHA",
            "stage": "to_accept",
            "human_attention": "may_need",
            "title": "Single note crash proof",
            "task_ids": [t1, t2],
            "sections": [
                {"task_id": t1, "slice_md": "One"},
                {"task_id": t2, "slice_md": "Two"},
            ],
        }
        real_bind = taskreview._bind_note_into_op

        def crash_after_note_written(*_a: Any, **_kw: Any) -> None:
            raise RuntimeError("CRASH_AFTER_NOTELIB_WRITE")

        with monkeypatch.context() as mp:
            mp.setattr(taskreview, "_bind_note_into_op", crash_after_note_written)
            with pytest.raises(RuntimeError, match="CRASH_AFTER_NOTELIB_WRITE"):
                client.post("/api/control-center/batches", headers=_mcp_headers(), json=payload)

        # Note was already written to notes.csv before crash, while control_center_batches.csv was not yet projected.
        assert len(csvio.read_rows(root / "notes.csv")) == 1
        assert len(csvio.read_rows(root / "note_versions.csv")) == 1
        assert len(csvio.read_rows(root / taskreview.CONTROL_CENTER_BATCHES_CSV)) == 0
        monkeypatch.setattr(taskreview, "_bind_note_into_op", real_bind)

    # Restart server + retry the exact same request twice -> strictly 1 note and 1 batch row!
    with _operator_client(root) as restarted:
        r1 = restarted.post("/api/control-center/batches", headers=_mcp_headers(), json=payload)
        assert r1.status_code == 200, r1.text
        r2 = restarted.post("/api/control-center/batches", headers=_mcp_headers(), json=payload)
        assert r2.status_code == 200, r2.text
        assert r1.json()["note_id"] == r2.json()["note_id"]
        assert len(csvio.read_rows(root / "notes.csv")) == 1
        assert len(csvio.read_rows(root / "note_versions.csv")) == 1
        assert len(csvio.read_rows(root / taskreview.CONTROL_CENTER_BATCHES_CSV)) == 1


def test_wave2_multi_entry_leftovers_never_resurrect_across_verdict_boardsync_or_supersede(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        # 1A: D1 (leftovers=["L1"], sub_1) + additive Q2 (choices, sub_2) -> /verdict -> undo -> /verdict -> clean D3
        tk_v = make_task(client, "Multi-entry verdict task", project="ALPHA", status="doing")
        client.post(
            f"/api/tasks/{tk_v}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1a-d1",
                "entry_class": "decision",
                "kind": "delivery",
                "stage": "to_accept",
                "headline": "Draft delivery with L1",
                "leftovers": ["L1"],
            },
        ).raise_for_status()
        q2_res = client.post(
            f"/api/tasks/{tk_v}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1a-q2",
                "entry_class": "decision",
                "kind": "question",
                "choices": [{"question_id": "q_1a", "prompt": "Ship migration?", "options": ["Yes", "No"]}],
            },
        )
        assert q2_res.status_code == 200
        sub_2 = q2_res.json()["submission_id"]

        verdict_res = client.post(
            f"/api/tasks/{tk_v}/verdict",
            json={
                "request_id": "w2-r2-1a-v1",
                "expected_submission_id": sub_2,
                "action": "send_back",
                "comment": "Finish L1 first",
            },
        )
        assert verdict_res.status_code == 200, verdict_res.text
        v_op_id = verdict_res.json()["op_id"]
        assert client.get(f"/api/tasks/{tk_v}").json()["metadata"]["open_items"] == []

        # Undo verdict reopens BOTH L1 and Q2 cleanly!
        client.post(
            f"/api/tasks/{tk_v}/undo-verdict",
            json={"request_id": "w2-r2-1a-undo", "verdict_op_id": v_op_id},
        ).raise_for_status()
        reopened_items = client.get(f"/api/tasks/{tk_v}").json()["metadata"]["open_items"]
        assert any(it["item_kind"] == "leftover" and it["text"] == "L1" for it in reopened_items)

        # Apply verdict again, then submit clean D3 (leftovers=[]) -> L1 MUST NOT resurrect!
        client.post(
            f"/api/tasks/{tk_v}/verdict",
            json={
                "request_id": "w2-r2-1a-v2",
                "expected_submission_id": sub_2,
                "action": "send_back",
                "comment": "Finish L1 now",
            },
        ).raise_for_status()
        client.post(
            f"/api/tasks/{tk_v}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1a-d3",
                "entry_class": "decision",
                "kind": "delivery",
                "stage": "to_accept",
                "headline": "Clean final delivery",
                "leftovers": [],
            },
        ).raise_for_status()
        assert client.get(f"/api/tasks/{tk_v}").json()["metadata"]["open_items"] == []
        cc_card_v = next(c for c in client.get("/api/control-center?project=ALPHA").json()["cards"] if c["task_id"] == tk_v)
        assert cc_card_v["leftovers"] == []

        # 1B: D1 (leftovers=["L_board"]) + additive Q2 -> exit Review via board (/send-back) -> clean D3
        tk_b = make_task(client, "Multi-entry board sync task", project="ALPHA", status="review")
        client.post(
            f"/api/tasks/{tk_b}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1b-d1",
                "entry_class": "decision",
                "kind": "delivery",
                "stage": "to_accept",
                "headline": "Board delivery with leftover",
                "leftovers": ["L_board"],
            },
        ).raise_for_status()
        client.post(
            f"/api/tasks/{tk_b}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1b-q2",
                "entry_class": "decision",
                "kind": "question",
                "choices": [{"question_id": "q_1b", "prompt": "Keep flag?", "options": ["Keep", "Drop"]}],
            },
        ).raise_for_status()
        client.post(f"/api/tasks/{tk_b}/update", json={"status": "doing"}).raise_for_status()
        assert client.get(f"/api/tasks/{tk_b}").json()["metadata"]["open_items"] == []

        client.post(
            f"/api/tasks/{tk_b}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1b-d3",
                "entry_class": "decision",
                "kind": "delivery",
                "stage": "to_accept",
                "headline": "Clean delivery after board move",
                "leftovers": [],
            },
        ).raise_for_status()
        assert client.get(f"/api/tasks/{tk_b}").json()["metadata"]["open_items"] == []
        cc_card_b = next(c for c in client.get("/api/control-center?project=ALPHA").json()["cards"] if c["task_id"] == tk_b)
        assert cc_card_b["leftovers"] == []

        # 1C: D1 (leftovers=["L_old"]) + sibling open Q2 -> D2 supersedes D1 with leftovers=[] while Q2 stays open!
        tk_s = make_task(client, "Supersede leftover cleanup task", project="ALPHA", status="doing")
        d1_res = client.post(
            f"/api/tasks/{tk_s}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1c-d1",
                "entry_class": "decision",
                "kind": "delivery",
                "stage": "to_accept",
                "headline": "Delivery v1",
                "leftovers": ["L_old"],
            },
        )
        d1_eid = d1_res.json()["entry"]["entry_id"]
        client.post(
            f"/api/tasks/{tk_s}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1c-q2",
                "entry_class": "decision",
                "kind": "question",
                "choices": [{"question_id": "q_1c", "prompt": "Target branch?", "options": ["master", "next"]}],
            },
        ).raise_for_status()
        client.post(
            f"/api/tasks/{tk_s}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-1c-d2",
                "entry_class": "decision",
                "kind": "delivery",
                "stage": "to_accept",
                "supersedes_entry_id": d1_eid,
                "headline": "Delivery v2 without leftovers",
                "leftovers": [],
            },
        ).raise_for_status()
        cc_card_s = next(c for c in client.get("/api/control-center?project=ALPHA").json()["cards"] if c["task_id"] == tk_s)
        assert cc_card_s["leftovers"] == []
        assert [c["question_id"] for c in cc_card_s["choices"]] == ["q_1c"]
        s_open_items = client.get(f"/api/tasks/{tk_s}").json()["metadata"]["open_items"]
        assert [it["item_kind"] for it in s_open_items] == ["question"]


def test_wave2_agent_batch_enforces_human_attention_floor_and_elevates_on_escalation(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        tk_may = make_task(client, "Human task with may_need floor", project="ALPHA", status="review")
        tk_crit = make_task(client, "Human task with critical floor", project="ALPHA", status="review")
        for idx, tid in enumerate((tk_may, tk_crit), start=1):
            client.post(
                f"/api/tasks/{tid}/entries",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": f"w2-r2-att-e{idx}",
                    "entry_class": "decision",
                    "kind": "question",
                    "stage": "to_launch",
                    "headline": f"Launch check {idx}",
                },
            ).raise_for_status()
        client.post(
            f"/api/tasks/{tk_crit}/assess",
            json={"request_id": "w2-r2-att-crit", "human_attention": "critical"},
        ).raise_for_status()

        # 1. Agent cannot downgrade human may_need + critical tasks into an internal or may_need batch!
        for bad_att in ("internal", "may_need"):
            r_low = client.post(
                "/api/control-center/batches",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": f"w2-r2-batch-{bad_att}-bypass",
                    "project": "ALPHA",
                    "stage": "to_launch",
                    "human_attention": bad_att,
                    "title": f"Attempted {bad_att} downgrade",
                    "task_ids": [tk_may, tk_crit],
                    "sections": [
                        {"task_id": tk_may, "slice_md": "May need slice"},
                        {"task_id": tk_crit, "slice_md": "Critical slice"},
                    ],
                },
            )
            assert r_low.status_code == 422, r_low.text

        # 2. Agent can pack two may_need tasks at may_need; if one later escalates to critical,
        #    GET /api/control-center elevates the batch and my_desk count to critical!
        tk_may2 = make_task(client, "Second may_need task", project="ALPHA", status="review")
        client.post(
            f"/api/tasks/{tk_may2}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-att-e3",
                "entry_class": "decision",
                "kind": "question",
                "stage": "to_launch",
                "headline": "Launch check 3",
            },
        ).raise_for_status()
        r_ok = client.post(
            "/api/control-center/batches",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-batch-may",
                "project": "ALPHA",
                "stage": "to_launch",
                "human_attention": "may_need",
                "title": "Valid may_need batch",
                "task_ids": [tk_may, tk_may2],
                "sections": [
                    {"task_id": tk_may, "slice_md": "Slice A"},
                    {"task_id": tk_may2, "slice_md": "Slice B"},
                ],
            },
        )
        assert r_ok.status_code == 200, r_ok.text
        batch_id = r_ok.json()["batch_id"]

        client.post(
            f"/api/tasks/{tk_may2}/assess",
            headers=_mcp_headers(),
            json={"agent_id": "cc-worker1", "request_id": "w2-r2-att-escalate", "human_attention": "critical"},
        ).raise_for_status()
        snap = client.get("/api/control-center?project=ALPHA").json()
        b_view = next(b for b in snap["batches"] if b["batch_id"] == batch_id)
        assert b_view["human_attention"] == "critical"
        assert snap["counts"]["my_desk"]["to_launch"]["critical"] >= 2


def test_wave2_undo_cc_batch_archives_note_clears_thread_slices_rejects_second_undo_and_recovers_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        t1 = make_task(client, "Batch undo task 1", project="ALPHA", status="review")
        t2 = make_task(client, "Batch undo task 2", project="ALPHA", status="review")
        for idx, tid in enumerate((t1, t2), start=1):
            client.post(
                f"/api/tasks/{tid}/entries",
                headers=_mcp_headers(),
                json={
                    "agent_id": "cc-worker1",
                    "request_id": f"w2-r2-bu-e{idx}",
                    "entry_class": "decision",
                    "kind": "delivery",
                    "stage": "to_accept",
                    "headline": f"Ready {idx}",
                },
            ).raise_for_status()

        # Simulate crash at committed_intent of cc_batch_create, then immediately call /api/control-center/undo!
        real_apply = taskreview._apply_op_projections

        def crash_before_note_bind(*_a: Any, **_kw: Any) -> None:
            raise RuntimeError("CRASH_AT_BATCH_COMMITTED_INTENT")

        with monkeypatch.context() as mp:
            mp.setattr(taskreview, "_apply_op_projections", crash_before_note_bind)
            with pytest.raises(RuntimeError, match="CRASH_AT_BATCH_COMMITTED_INTENT"):
                client.post(
                    "/api/control-center/batches",
                    headers=_mcp_headers(),
                    json={
                        "agent_id": "cc-worker1",
                        "request_id": "w2-r2-bu-create",
                        "project": "ALPHA",
                        "stage": "to_accept",
                        "human_attention": "may_need",
                        "title": "Undoable batch after crash",
                        "task_ids": [t1, t2],
                        "sections": [
                            {"task_id": t1, "slice_md": "T1 summary slice"},
                            {"task_id": t2, "slice_md": "T2 summary slice"},
                        ],
                    },
                )
        monkeypatch.setattr(taskreview, "_apply_op_projections", real_apply)

        # Locate the staged batch op_id on disk (whose note_id is still "" before resume_task_ops)
        op_files = sorted((root / "write_requests" / "task_ops" / t1).glob("op_*.json"))
        batch_op_id = next(
            json.loads(p.read_text(encoding="utf-8"))["op_id"]
            for p in op_files
            if json.loads(p.read_text(encoding="utf-8")).get("op_kind") == "cc_batch_create"
        )

        # Undo resumes cc_batch_create first, binds note_id, archives the note, and marks the batch undone!
        u1 = client.post(
            "/api/control-center/undo",
            json={"request_id": "w2-r2-bu-undo-1", "op_id": batch_op_id},
        )
        assert u1.status_code == 200, u1.text
        archived_nid = u1.json()["archived_note_id"]
        assert archived_nid.startswith("nt_")

        # (a) Summary note is archived in /api/notes
        active_notes = client.get("/api/notes?project=ALPHA").json()["notes"]
        assert all(n["id"] != archived_nid for n in active_notes)

        # (b) Task thread batch_slices no longer includes the undone batch
        assert client.get(f"/api/tasks/{t1}/thread").json()["batch_slices"] == []

        # (c) Same request_id replays idempotently (200 existing=True); new request_id returns 409 Conflict!
        u1_replay = client.post(
            "/api/control-center/undo",
            json={"request_id": "w2-r2-bu-undo-1", "op_id": batch_op_id},
        )
        assert u1_replay.status_code == 200
        assert u1_replay.json()["existing"] is True

        u2_conflict = client.post(
            "/api/control-center/undo",
            json={"request_id": "w2-r2-bu-undo-2", "op_id": batch_op_id},
        )
        assert u2_conflict.status_code == 409, u2_conflict.text


def test_wave2_kanban_tasks_api_exposes_open_questions_from_task_entries_without_polluting_cc_leftovers(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    _seed_project_and_agents(root, project="ALPHA")

    with _operator_client(root) as client:
        tk = make_task(client, "Delivery with open choice for Kanban dot", project="ALPHA", status="review")
        e_res = client.post(
            f"/api/tasks/{tk}/entries",
            headers=_mcp_headers(),
            json={
                "agent_id": "cc-worker1",
                "request_id": "w2-r2-kanban-seam",
                "entry_class": "decision",
                "kind": "delivery",
                "stage": "to_accept",
                "headline": "Shipped endpoint with one rollout question",
                "leftovers": ["Remove feature flag after 7 days"],
                "choices": [
                    {
                        "question_id": "q_rollout",
                        "prompt": "Enable flag by default today?",
                        "options": ["Enable today", "Keep off until Monday"],
                    }
                ],
            },
        )
        assert e_res.status_code == 200, e_res.text
        sub_id = e_res.json()["submission_id"]

        # GET /api/tasks exposes BOTH the leftover AND the synthetic open question for 4D Kanban (fourD.ts)!
        tasks_list = client.get("/api/tasks?project=ALPHA").json()["tasks"]
        t_row = next(r for r in tasks_list if r["id"] == tk)
        kinds_in_tasks_api = [(it["item_kind"], it["status"], it["text"]) for it in t_row["open_items"]]
        assert ("leftover", "open", "Remove feature flag after 7 days") in kinds_in_tasks_api
        assert ("question", "open", "Enable flag by default today?") in kinds_in_tasks_api

        # GET /api/control-center keeps choices in card.choices and strictly leftovers in card.leftovers!
        cc_card = next(c for c in client.get("/api/control-center?project=ALPHA").json()["cards"] if c["task_id"] == tk)
        assert [c["question_id"] for c in cc_card["choices"]] == ["q_rollout"]
        assert [it["item_kind"] for it in cc_card["leftovers"]] == ["leftover"]

        # Accepting verdict closes both leftovers and entry questions in GET /api/tasks!
        client.post(
            f"/api/tasks/{tk}/verdict",
            json={
                "request_id": "w2-r2-kanban-seam-accept",
                "expected_submission_id": sub_id,
                "action": "accept_to_done",
                "choice_answers": [{"question_id": "q_rollout", "selected_indices": [0]}],
            },
        ).raise_for_status()
        assert client.get(f"/api/tasks/{tk}").json()["metadata"]["open_items"] == []


@needs_closed_folders
def test_a_closed_project_folder_does_not_stop_the_tags_of_the_others(
    tagged_chats: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    client, store, root, think, queued = tagged_chats
    waiting = make_task(client, "Synthetic task marked in the closed folder", project="ALPHA", status="todo")
    passed_by = make_task(client, "Synthetic task marked in both folders", project="ALPHA", status="todo")
    make_chat(root, "BETA", "cc-closed", [
        ("2026-12-10T10:00:00", "start", "ready"),
        ("2026-12-10T10:40:00", f"#think {waiting}", "marked"),
        ("2026-12-10T10:41:00", f"#think {passed_by}", "marked"),
    ])
    make_chat(root, "ALPHA", "cc-later", [("2026-12-10T11:30:00", f"#think-off {passed_by}", "free")])
    beta = root / "projects" / "BETA"

    def said() -> int:
        return sum("project folder BETA cannot be opened" in r.getMessage() for r in caplog.records)

    with closed_folder(beta):
        assert _refused_for_its_mark(_report(client, think))
        body = {**AGENT, "complexity": "simple", "request_id": "closed-1"}
        assert client.post(f"/api/tasks/{queued}/assess", json=body).status_code == 200
        assert "cc-tags" in {r["agent_id"] for r in read_rows(root / "p_queue.csv")}, "the #p1 of the open folder"
        assert thinklib.reason(store, think, "cc-worker1", "reporting it")
        assert not _row_of(root, waiting)["think_at"], "nobody can read it now"
        store.rebuild()
        assert said() == 1
    assert _refused_for_its_mark(_report(client, waiting)), "it waited, and is applied at the next write"
    assert _row_of(root, waiting)["think_at"] and not _row_of(root, passed_by)["think_at"], "the newer tag stays"
    with closed_folder(beta):
        store.rebuild()
    assert said() == 2, "opened and closed again: said again"


@needs_closed_folders
def test_a_closed_project_folder_does_not_stop_the_board_and_its_chats_come_back_whole(tagged_chats: Any) -> None:
    client, store, root, think, queued = tagged_chats
    make_chat(root, "BETA", "cc-closed", [
        ("2026-12-10T10:00:00", "start", "ready"), ("2026-12-10T10:40:00", f"about {think}", "seen")])
    (root / "projects" / "BETA" / "goals.csv").write_text("id,project,title\ngl_beta0001,BETA,Synthetic goal\n", encoding="utf-8")
    body = {**AGENT, "complexity": "simple", "request_id": "whole-1"}
    assert client.post(f"/api/tasks/{queued}/assess", json=body).status_code == 200
    assert _row_of(root, think)["think_at"] and _row_of(root, queued)["priority"] == "p1", "no tag is left to apply"
    store.rebuild()

    def board() -> dict[str, Any]:
        tables = {name: sorted(map(repr, store.query(f"SELECT * FROM {name}")))
                  for name in ("sessions", "task_mentions", "think_tags", ENTITIES["goal"].view)}
        return {**tables, "chats": sorted(repr(sorted(a.items())) for a in store.agents()),
                "projects": [p.code for p in store.projects]}

    def files() -> dict[str, bytes]:
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
                if p.is_file() and not p.relative_to(root).parts[0].startswith(".")}

    whole, on_disk = board(), files()
    assert "cc-closed" in str(whole["sessions"]) and "gl_beta0001" in str(whole[ENTITIES["goal"].view])
    with closed_folder(root / "projects" / "BETA"):
        store.rebuild()
        thinklib.adopt(store)
        for page in ("/api/agents", "/api/tasks", "/api/projects/BETA", "/api/memberships"):
            assert client.get(page).status_code < 500, page
        assert not store.load_errors, "the board is built, not kept from before"
        shut = board()
        assert "cc-closed" not in str(shut["chats"]) and "cc-tags" in str(shut["chats"])
        assert shut["projects"] == whole["projects"], "the project itself stays"
    assert files() == on_disk, "nothing is written because chats are missing"
    store.rebuild()
    assert board() == whole


@needs_closed_folders
def test_a_closed_hidden_folder_does_not_make_a_tag_wait(tagged_chats: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, store, root, _think, _queued = tagged_chats
    task, write = _two_tags_in_one_second(client, store, root, "#think-off", "#think")
    write(monkeypatch)
    assert _row_of(root, task)["think_at"]
    (root / "projects" / "ALPHA" / "chats" / "cc-newer").rename(root / "moved-away")   # a chat that is gone has no order
    other = make_task(client, "Synthetic task written to later", project="ALPHA", status="todo")
    hidden = root / "projects" / ".kept"
    hidden.mkdir()
    with closed_folder(hidden):
        body = {**AGENT, "complexity": "simple", "comment": "again", "request_id": "h-1"}
        assert client.post(f"/api/tasks/{other}/assess", json=body).status_code == 200
    assert not _row_of(root, task)["think_at"]


def test_an_agent_id_that_names_no_folder_is_no_chat_on_disk(tagged_chats: Any) -> None:
    _client, store, root, think, _queued = tagged_chats
    at = "2026-12-10T12:00:00"
    for name in ("chat.md", "meta.json"):   # where a path built from ".." would look
        (root / "projects" / "ALPHA" / name).write_text("{}", encoding="utf-8")
    ledger = [{"agent_id": agent, "turn": "1", "task_id": think, "at": at} for agent in ("..", "", "a/b")]
    assert thinklib._not_listed(store, ledger, set(), {at}) == set()


@needs_closed_folders
def test_a_closed_project_folder_is_not_deleted_half(tagged_chats: Any) -> None:
    client, store, root, _think, _queued = tagged_chats
    task = make_task(client, "Synthetic task of the closed project", project="BETA", status="todo")
    make_chat(root, "BETA", "cc-closed", [("2026-12-10T10:00:00", "start", "ready")])
    beta = root / "projects" / "BETA"
    rows = (root / "tasks.csv").read_bytes()
    with closed_folder(beta):
        store.rebuild()
        assert "BETA" in {p["code"] for p in project_admin.known_projects(store)}
        with pytest.raises(project_admin.DeleteRefused):
            project_admin.delete_project_data(store, "BETA")
    assert (beta / "chats" / "cc-closed" / "chat.md").exists() and (root / "tasks.csv").read_bytes() == rows
    store.rebuild()
    assert "cc-closed" in {a["agent_id"] for a in store.agents()} and _row_of(root, task)


@needs_closed_folders
def test_a_closed_project_folder_makes_an_older_tag_of_the_same_second_wait(
    tagged_chats: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store, root, _think, _queued = tagged_chats
    task, write = _two_tags_in_one_second(client, store, root, "#think-off", "#think")
    write(monkeypatch)
    beta = root / "projects" / "BETA" / "chats"
    beta.mkdir(parents=True)
    (root / "projects" / "ALPHA" / "chats" / "cc-newer").rename(beta / "cc-newer")
    other = make_task(client, "Synthetic task written to later", project="ALPHA", status="todo")

    def later(n: int) -> None:
        body = {**AGENT, "complexity": "simple", "comment": "again", "request_id": f"s-{n}"}
        assert client.post(f"/api/tasks/{other}/assess", json=body).status_code == 200

    def older() -> list[str]:
        return [r["result"] for r in read_rows(root / thinklib.THINK_CSV) if r["agent_id"] == "cc-older"]

    with closed_folder(beta.parent):
        later(1)
        assert _row_of(root, task)["think_at"] and older() == [], "it waits: nobody knows now which was later"
    later(2)
    assert _row_of(root, task)["think_at"] and older() == ["skipped_older"]


@pytest.mark.parametrize(("facts", "claimed", "expected"), [
    ({"files_touched_n": 400}, False, "internal"),
    ({"returns_n": 1, "critic_rounds_n": 2}, False, "internal"),
    ({"returns_n": 2}, False, "critical"),
    ({"critic_rounds_n": 3}, False, "critical"),
    ({"git_unavailable": True}, False, "internal"),
    ({"git_unavailable": True}, True, "critical"),
])
def test_attention_rises_from_real_rounds_and_never_from_the_number_of_files(
    facts: dict[str, Any], claimed: bool, expected: str,
) -> None:
    auto = {"level": "complex", "returns_n": 0, "critic_rounds_n": 0, "files_touched_n": 0, "git_unavailable": False, **facts}
    old_axes = {"complexity": "complex", "clarity": "ambiguous", "user_impact": "user_facing"}
    for assessment in (None, old_axes):
        assert taskreview.compute_effective_human_attention(
            {}, eff_origin="agent", latest_assessment=assessment, auto_comp=auto, has_claimed_commits=claimed) == expected
