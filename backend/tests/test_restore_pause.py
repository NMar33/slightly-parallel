"""Restore vs background writers: reproduction, timeout, non-lossy retry, and
cross-process collector pause tests."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend import (
    backup,
    codexlimits,
    helperbackfill,
    hookshared,
    msgdeliver,
    notesubs,
    server,
    tablink,
    timeauto,
    toolwaits,
    turntimes,
    usageanalysis,
    usagebackfill,
    usagewarn,
)
from backend.db import ViewStore
from backend.routers import backup as backup_routes
from backend.watcher import DebouncedHandler


def _make_client_app(tmp_path: Path) -> tuple[Path, Any]:
    data_root = tmp_path / "data"
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "projects.csv").write_text("code,name\nalpha,Alpha\n", encoding="utf-8")
    (data_root / "tasks.csv").write_text(
        "id,project,title,status,priority\n"
        "task_keep_01,alpha,Kept task,todo,p1\n",
        encoding="utf-8",
    )
    app = server.create_app(data_root=data_root, watch=False, run_monitor=False)
    return data_root, app


def _seed_due_note_dispatch(data_root: Path) -> None:
    """Plant one confirmed note mark whose quiet window has already elapsed so
    notesubs.flush_due_root writes into notes-delivery/dispatches.csv."""
    (data_root / "notes.csv").write_text(
        "id,project,title,author,created_at,archived_at\n"
        "note_demo_01,alpha,Demo note,operator,2026-01-01T00:00:00,\n",
        encoding="utf-8",
    )
    (data_root / "note_marks.csv").write_text(
        "id,note_id,kind,item,version,value,at\n"
        "mark_demo_01,note_demo_01,tick,item-1,1,1,2026-01-01T00:00:01\n",
        encoding="utf-8",
    )
    notesubs.queue_act(
        data_root,
        act_id="mark_demo_01",
        note_id="note_demo_01",
        kind="tick",
        item="item-1",
        version=1,
        at="2026-01-01T00:00:01",
        value="1",
    )


def _run_loop_in_thread(coro_factory) -> tuple[threading.Event, threading.Thread]:
    """Run an asyncio background loop in a helper thread until stopped."""
    stop_flag = threading.Event()
    started = threading.Event()

    def runner() -> None:
        async def main() -> None:
            task = asyncio.create_task(coro_factory())
            started.set()
            try:
                while not stop_flag.is_set():
                    await asyncio.sleep(0.01)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(main())

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    assert started.wait(5.0)
    return stop_flag, thread


def test_restore_route_blocks_usage_units_loop_from_writing_dot_usage(tmp_path, monkeypatch):
    """Real POST /api/backup/{name}/restore with live _usage_units_loop writing
    .usage/units.json must succeed (200) instead of failing 409."""
    data_root, app = _make_client_app(tmp_path)
    monkeypatch.setattr(server, "USAGE_UNITS_INTERVAL_SECONDS", 0.01)

    with TestClient(app) as client:
        client.cookies.set(*server.operator_cookie(app))
        # Seed a units.json inside the archive so incoming archive contains .usage,
        # then remove .usage from live data_root so a concurrent write during
        # _finish_restore triggers ".usage was written into the data root while
        # the restore ran" whenever restore does not hold data_root_swap_lock.
        usagewarn.write_units(
            data_root,
            {"models": [{"model": "claude-sonnet-4", "pct_per_usd": 1.2}], "fallback": 1.2, "days": 30},
        )
        archive = client.post("/api/backup/run", json={"label": "with usage"}).json()["archive"]["name"]

        usage_dir = data_root / ".usage"
        for child in list(usage_dir.iterdir()):
            child.unlink()
        usage_dir.rmdir()

        in_finish = threading.Event()
        release_finish = threading.Event()
        real_finish = backup._finish_restore

        def slow_finish(*args, **kwargs):
            in_finish.set()
            release_finish.wait(5.0)
            return real_finish(*args, **kwargs)

        monkeypatch.setattr(backup, "_finish_restore", slow_finish)
        monkeypatch.setattr(
            usageanalysis,
            "units",
            lambda _series, _slots, _ref: {
                "models": [{"model": "claude-sonnet-4", "pct_per_usd": 1.5}],
                "fallback": 1.5,
                "days": 30,
            },
        )

        stop_async = asyncio.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                client.post, f"/api/backup/{archive}/restore", json={"confirm": archive},
            )
            assert in_finish.wait(5.0)
            # Start the real _usage_units_loop RIGHT while _finish_restore is mid-swap.
            stop_flag, thread = _run_loop_in_thread(lambda: server._usage_units_loop(app, stop_async))
            try:
                time.sleep(0.15)
                release_finish.set()
                response = future.result(timeout=10.0)
                assert response.status_code == 200, response.text
            finally:
                release_finish.set()
                stop_flag.set()
                thread.join(timeout=5.0)


def test_restore_route_blocks_message_loop_notes_delivery_write(tmp_path, monkeypatch):
    """Real POST /api/backup/{name}/restore with live _message_loop
    (notesubs.flush_due_root) ticking concurrently must succeed (200)."""
    data_root, app = _make_client_app(tmp_path)
    monkeypatch.setattr(server, "MESSAGE_TICK_SECONDS", 0.01)

    with TestClient(app) as client:
        client.cookies.set(*server.operator_cookie(app))
        archive = client.post("/api/backup/run", json={"label": "clean baseline"}).json()["archive"]["name"]

        # Seed a due note dispatch in live data_root so notesubs.flush_due_root
        # wants to append to notes-delivery/dispatches.csv right while restore
        # is between plan["old"] fingerprinting and child.rename(stored).
        _seed_due_note_dispatch(data_root)

        in_finish = threading.Event()
        release_finish = threading.Event()
        real_finish = backup._finish_restore

        def slow_finish(*args, **kwargs):
            in_finish.set()
            release_finish.wait(5.0)
            return real_finish(*args, **kwargs)

        monkeypatch.setattr(backup, "_finish_restore", slow_finish)
        monkeypatch.setattr(msgdeliver, "retry_waiting", lambda _root: 0)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                client.post, f"/api/backup/{archive}/restore", json={"confirm": archive},
            )
            assert in_finish.wait(5.0)
            # Start the real _message_loop RIGHT while _finish_restore is mid-swap.
            stop_flag, thread = _run_loop_in_thread(lambda: server._message_loop(app))
            try:
                time.sleep(0.15)
                release_finish.set()
                response = future.result(timeout=10.0)
                assert response.status_code == 200, response.text
                assert not (data_root / "notes-delivery").exists()
            finally:
                release_finish.set()
                stop_flag.set()
                thread.join(timeout=5.0)


def test_restore_still_refuses_409_on_external_write_during_swap(tmp_path, monkeypatch):
    """External writers (e.g. out-of-process hooks) still trigger the safe 409
    refusal and roll back live data intact."""
    data_root, app = _make_client_app(tmp_path)
    with TestClient(app) as client:
        client.cookies.set(*server.operator_cookie(app))
        archive = client.post("/api/backup/run", json={"label": "safe check"}).json()["archive"]["name"]
        (data_root / "tasks.csv").write_text("id,project,title\ntask_live,alpha,Live edit\n", encoding="utf-8")

        real_finish = backup._finish_restore

        def inject_external_write(root, receipt, plan, *args, **kwargs):
            # Mutate a live entry after plan["old"] was fingerprinted.
            (root / "tasks.csv").write_text("id,project,title\ntask_ext,alpha,External\n", encoding="utf-8")
            return real_finish(root, receipt, plan, *args, **kwargs)

        monkeypatch.setattr(backup, "_finish_restore", inject_external_write)
        refused = client.post(f"/api/backup/{archive}/restore", json={"confirm": archive})
        assert refused.status_code == 409
        assert "changed" in refused.json()["detail"]
        assert "External" in (data_root / "tasks.csv").read_text(encoding="utf-8")


def test_restore_timeout_returns_clear_409_without_touching_live_data(tmp_path, monkeypatch):
    """If data_root_swap_lock stays busy past RESTORE_LOCK_WAIT_SECONDS, restore
    returns a clear 409 without mutating live data or creating a safety archive."""
    data_root, app = _make_client_app(tmp_path)
    monkeypatch.setattr(backup_routes, "RESTORE_LOCK_WAIT_SECONDS", 0.05)

    with TestClient(app) as client:
        client.cookies.set(*server.operator_cookie(app))
        archive = client.post("/api/backup/run", json={"label": "baseline"}).json()["archive"]["name"]
        tasks_path = data_root / "tasks.csv"
        tasks_path.write_text("id,project,title\ntask_live,alpha,Keep me\n", encoding="utf-8")

        acquired = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            with app.state.data_root_swap_lock:
                acquired.set()
                release.wait(5.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        try:
            assert acquired.wait(5.0)
            refused = client.post(f"/api/backup/{archive}/restore", json={"confirm": archive})
        finally:
            release.set()
            holder.join(timeout=5.0)

        assert refused.status_code == 409
        assert refused.json()["detail"] == backup_routes.RESTORE_BUSY_DETAIL
        assert "Keep me" in tasks_path.read_text(encoding="utf-8")
        assert [a.name for a in backup.list_archives(backup.backup_root_for(data_root))] == [archive]


def test_watch_commands_retries_and_applies_when_swap_lock_was_temporarily_busy(tmp_path, monkeypatch):
    """When data_root_swap_lock is held by a normal background loop, watcher
    commands (#easy / #sudo) must retry instead of dropping the change."""
    data_root, app = _make_client_app(tmp_path)
    store = app.state.store
    applied = threading.Event()
    attempts = 0

    def fake_reconcile(_store: ViewStore) -> bool:
        nonlocal attempts
        attempts += 1
        applied.set()
        return False

    monkeypatch.setattr(server.sudolib, "reconcile", fake_reconcile)
    sync = server._watch_commands(store, write_gate=app.state.run_background_write)
    assert sync is not None
    handler = DebouncedHandler(lambda: sync(build=False), delay_ms=20, root=data_root,
                               write_gate=app.state.run_background_write)

    with app.state.data_root_swap_lock:
        # Fire while the shared lock is busy: must not block and must schedule retry.
        handler._fire()
        assert attempts == 0

    try:
        assert applied.wait(5.0), "watcher command should have retried after swap lock was released"
        assert attempts == 1
    finally:
        handler.close()


def test_tablink_does_not_hold_swap_lock_during_look_and_retries_busy_write(tmp_path):
    """sp-tab-link must never hold data_root_swap_lock while polling screens,
    and must retry writing meta.json if the lock was temporarily busy."""
    data_root, app = _make_client_app(tmp_path)
    (data_root / "terminal").mkdir(parents=True, exist_ok=True)
    chat_dir = data_root / "projects" / "alpha" / "chats" / "chat_demo_01"
    chat_dir.mkdir(parents=True, exist_ok=True)
    meta_path = chat_dir / "meta.json"
    raw_mark = hookshared.tab_mark_new()
    mark = hookshared.tab_mark_print(raw_mark)
    frame = hookshared.TAB_MARK_TOOLS["claude-code"][0]
    screen_line = f"{frame}{hookshared.tab_mark_line(raw_mark)}"
    now_t = 1_700_000_000.0
    meta_path.write_text(
        json.dumps({"tool": "claude-code", "tab_mark": mark, "tab_mark_at": now_t}),
        encoding="utf-8",
    )

    look_count = 0
    screen_saw_lock_free = []

    def fake_screens(_root: Path, _tool: str) -> dict[str, str | None]:
        nonlocal look_count
        look_count += 1
        # The lock must NEVER be held while screens are being read.
        screen_saw_lock_free.append(not app.state.data_root_swap_lock.locked())
        return {"t11111111": screen_line}

    def fake_program(_root: Path, _tab: str, _tool: str) -> tuple[int, float]:
        return (4242, now_t - 10.0)

    # Hold swap lock during the first write attempt, release on the second.
    write_calls = 0

    def gate(fn, *, blocking: bool = True, expected_root: Path | None = None) -> str:
        nonlocal write_calls
        write_calls += 1
        if write_calls == 1:
            return "busy"
        return app.state.run_background_write(fn, blocking=blocking, expected_root=expected_root)

    chosen = tablink.settle(
        data_root,
        meta_path,
        screens=fake_screens,
        program=fake_program,
        now=lambda: now_t + 0.5,
        sleep=lambda _s: None,
        write_gate=gate,
    )
    assert chosen == "t11111111"
    assert all(screen_saw_lock_free), "tablink must not hold data_root_swap_lock while reading screens"
    assert write_calls >= 2
    saved = json.loads(meta_path.read_text(encoding="utf-8"))
    assert saved["terminal"] == "t11111111"


def test_codexlimits_poll_skips_pre_and_post_subprocess_when_swap_lock_held(tmp_path):
    """codexlimits.poll skips before launching subprocess when lock is busy,
    and also drops the write if the lock becomes busy mid-subprocess."""
    data_root, app = _make_client_app(tmp_path)

    # 1. Busy before subprocess -> reader is not even called.
    reader_called = False

    def should_not_run():
        nonlocal reader_called
        reader_called = True
        return {"ok": True, "limits_line": {"tool": "codex", "at": "2026-01-01T00:00:00"}}

    with app.state.data_root_swap_lock:
        res = codexlimits.poll(data_root, reader=should_not_run, write_gate=app.state.run_background_write)
    assert res == {"skipped": "busy"}
    assert not reader_called
    assert not (data_root / ".usage").exists()

    # 2. Free before subprocess, busy when subprocess finishes -> skips disk write.
    lock_acquired = threading.Event()
    release_lock = threading.Event()
    holder_started = threading.Event()

    def slow_reader():
        def hold():
            with app.state.data_root_swap_lock:
                lock_acquired.set()
                release_lock.wait(5.0)

        t = threading.Thread(target=hold, daemon=True)
        t.start()
        holder_started.set()
        assert lock_acquired.wait(5.0)
        return {"ok": True, "limits_line": {"tool": "codex", "at": "2026-01-01T00:00:00"}}

    try:
        res2 = codexlimits.poll(data_root, reader=slow_reader, write_gate=app.state.run_background_write)
    finally:
        release_lock.set()
    assert res2 == {"skipped": "busy"}
    assert not (data_root / ".usage").exists()


def test_backfills_retry_deferred_chats_when_swap_lock_was_busy(tmp_path, monkeypatch):
    """Per-chat backfill gate retries a deferred chat after temporary busy lock
    and stops cleanly when the gate reports stopped."""
    data_root, app = _make_client_app(tmp_path)
    (data_root / "integrations.csv").write_text(f"project,path\nalpha,{tmp_path}\n", encoding="utf-8")
    chat_dir = data_root / "projects" / "alpha" / "chats" / "chat_demo_01"
    chat_dir.mkdir(parents=True, exist_ok=True)
    meta_path = chat_dir / "meta.json"
    meta_path.write_text(json.dumps({"tool": "claude-code", "session_ref": "sess-1"}), encoding="utf-8")

    # Helper backfill: busy once, then succeeds on retry.
    calls = 0

    def flaky_gate(fn, *, blocking: bool = True, expected_root: Path | None = None) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "busy"
        return app.state.run_background_write(fn, blocking=blocking, expected_root=expected_root)

    monkeypatch.setattr(helperbackfill.time, "sleep", lambda _s: None)
    got = helperbackfill.backfill(data_root, claude_root=tmp_path / "no-claude",
                                  codex_dir=tmp_path / "no-codex", write_gate=flaky_gate)
    assert calls >= 2
    assert sum(got.values()) >= 1
    assert helperbackfill.MARKER in json.loads(meta_path.read_text(encoding="utf-8"))

    # Stopped gate: exits immediately without writing.
    usage_calls = 0

    def stopped_gate(_fn, *, blocking: bool = True, expected_root: Path | None = None) -> str:
        nonlocal usage_calls
        usage_calls += 1
        return "stopped"

    got_usage = usagebackfill.backfill(data_root, claude_root=tmp_path / "no-claude",
                                       codex_dir=tmp_path / "no-codex", write_gate=stopped_gate)
    assert got_usage == {}
    assert usage_calls == 1

    # Turntimes backfill: accepts write_gate cleanly on empty transcript dir.
    assert turntimes.backfill(data_root, claude_dir=tmp_path / "no-claude", write_gate=stopped_gate) == 0


def test_timeauto_and_ping_respect_swap_lock(tmp_path, monkeypatch):
    """AutoTimer background tick skips cleanly when swap lock is held, and
    _ping_loop dispatches ping_due under data_root_swap_lock."""
    data_root, app = _make_client_app(tmp_path)
    ticks = 0

    timer = timeauto.AutoTimer(app.state.store, write_gate=app.state.run_background_write)

    def count_tick():
        nonlocal ticks
        ticks += 1

    monkeypatch.setattr(timer, "tick", count_tick)
    monkeypatch.setattr(timeauto, "TICK_SEC", 0.01)

    with app.state.data_root_swap_lock:
        timer.start()
        time.sleep(0.08)
        assert ticks == 0, "AutoTimer must not run tick while data_root_swap_lock is held"
    # Once released, tick runs normally.
    deadline = time.monotonic() + 2.0
    while ticks == 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    timer.stop()
    assert ticks >= 1

    # _ping_loop routes through _run_storage_job -> data_root_swap_lock.
    ping_ran = threading.Event()
    monkeypatch.setattr(server, "PING_TICK_SECONDS", 0.01)
    monkeypatch.setattr(msgdeliver, "ping_due", lambda _root: (ping_ran.set(), 0)[1])

    with app.state.data_root_swap_lock:
        stop_flag, thread = _run_loop_in_thread(lambda: server._ping_loop(app))
        try:
            assert not ping_ran.wait(0.08), "_ping_loop must wait for data_root_swap_lock"
        finally:
            pass
    try:
        assert ping_ran.wait(2.0), "_ping_loop must run after data_root_swap_lock is released"
    finally:
        stop_flag.set()
        thread.join(timeout=5.0)


def test_toolwaits_collector_pause_for_restore_and_timeout(tmp_path, monkeypatch):
    """Cross-process toolwaits.Collector pauses cleanly on restore and surfaces
    clear 409 RESTORE_BUSY_DETAIL if it fails to pause within timeout."""
    data_root, app = _make_client_app(tmp_path)
    collector = toolwaits.Collector(data_root)
    collector.start()
    try:
        # Wait briefly for child process to start up and create .usage/tool-waits.sqlite
        deadline = time.monotonic() + 10.0
        while not (data_root / ".usage" / "tool-waits.json").exists() and time.monotonic() < deadline:
            time.sleep(0.05)

        app.state.wait_collector = collector
        with TestClient(app) as client:
            client.cookies.set(*server.operator_cookie(app))
            archive = client.post("/api/backup/run", json={"label": "with collector"}).json()["archive"]["name"]

            # Normal restore pauses collector cleanly and returns 200.
            ok = client.post(f"/api/backup/{archive}/restore", json={"confirm": archive})
            assert ok.status_code == 200, ok.text

            # Simulated busy collector -> clear 409 without mutating live data.
            monkeypatch.setattr(backup_routes, "RESTORE_LOCK_WAIT_SECONDS", 0.05)
            assert collector.io_lock.acquire(timeout=2.0)
            try:
                refused = client.post(f"/api/backup/{archive}/restore", json={"confirm": archive})
            finally:
                collector.io_lock.release()
            assert refused.status_code == 409
            assert refused.json()["detail"] == backup_routes.RESTORE_BUSY_DETAIL
    finally:
        app.state.wait_collector = None
        collector.stop()


def test_usage_units_write_skips_stale_compute_after_restore_epoch_bump(tmp_path):
    """A compute_units pass that ran before restore must not write stale units
    after restore bumps restore_epoch."""
    data_root, app = _make_client_app(tmp_path)
    before_epoch = app.state.restore_epoch
    app.state.restore_epoch += 1

    def write_if_current(active_root: Path) -> None:
        if app.state.restore_epoch != before_epoch:
            return
        usagewarn.write_units(active_root, {"models": [{"model": "claude-sonnet-4", "pct_per_usd": 1.0}], "days": 30})

    status = app.state.run_background_write(write_if_current, expected_root=data_root)
    assert status == "ran"
    assert not (data_root / ".usage" / "units.json").exists()


def test_restore_refuses_409_when_store_swapped_while_waiting_for_swap_lock(tmp_path, monkeypatch):
    """If app.state.store swaps from A to B while a restore request waits for
    data_root_swap_lock after resolving _roots(A), restore must refuse with 409
    without calling _restore, bumping restore_epoch, or rebuilding B."""
    data_a, app = _make_client_app(tmp_path / "a")
    data_b = tmp_path / "b" / "data"
    data_b.mkdir(parents=True)
    (data_b / "projects.csv").write_text("code,name\nbeta,Beta\n", encoding="utf-8")
    store_b = ViewStore(data_root=data_b, build=False)
    store_b.rebuild()

    roots_entered = threading.Event()
    real_roots = backup_routes._roots
    restore_called = False
    rebuild_b_called = False

    def observed_roots(s):
        roots_entered.set()
        return real_roots(s)

    def forbidden_restore(*_args, **_kwargs):
        nonlocal restore_called
        restore_called = True
        return {"restored": {"name": "unexpected"}, "safety": {"name": "unexpected"}}

    def track_rebuild_b(*_args, **_kwargs):
        nonlocal rebuild_b_called
        rebuild_b_called = True

    monkeypatch.setattr(backup_routes, "_roots", observed_roots)
    monkeypatch.setattr(backup_routes, "_restore", forbidden_restore)
    monkeypatch.setattr(store_b, "rebuild", track_rebuild_b)

    with TestClient(app) as client:
        client.cookies.set(*server.operator_cookie(app))
        archive = client.post("/api/backup/run", json={"label": "for A"}).json()["archive"]["name"]
        epoch_before = app.state.restore_epoch
        roots_entered.clear()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with app.state.data_root_swap_lock:
                future = pool.submit(
                    client.post, f"/api/backup/{archive}/restore", json={"confirm": archive},
                )
                assert roots_entered.wait(5.0)
                # Swap active store to B while restore waits on data_root_swap_lock.
                app.state.store = store_b
                time.sleep(0.05)
            response = future.result(timeout=10.0)

    assert response.status_code == 409
    assert "active data folder changed" in response.json()["detail"]
    assert not restore_called
    assert not rebuild_b_called
    assert app.state.restore_epoch == epoch_before


def test_codexlimits_poll_skips_write_when_restore_completed_during_reader(tmp_path):
    """If a full restore completes while codexlimits.poll is inside reader(),
    neither failure state nor success readings may overwrite the restored root."""
    data_root, app = _make_client_app(tmp_path)
    usage_dir = data_root / ".usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    poll_file = usage_dir / codexlimits.POLL_FILE
    poll_file.write_text(json.dumps({"cause": "synthetic", "failures": 2}), encoding="utf-8")

    def fail_reader_with_restore():
        with app.state.data_root_swap_lock:
            app.state.restore_epoch += 1
        return {"ok": False, "cause": "synthetic"}

    res_fail = codexlimits.poll(
        data_root, reader=fail_reader_with_restore, write_gate=app.state.run_background_write,
    )
    assert res_fail == {"skipped": "restore"}
    assert json.loads(poll_file.read_text(encoding="utf-8"))["failures"] == 2

    def ok_reader_with_restore():
        with app.state.data_root_swap_lock:
            app.state.restore_epoch += 1
        return {
            "ok": True,
            "limits_line": {"tool": "codex", "at": "2026-01-01T00:00:00", "five_hour": {"used": 10}},
            "usage": {"plan": "pro"},
        }

    res_ok = codexlimits.poll(
        data_root, reader=ok_reader_with_restore, write_gate=app.state.run_background_write,
    )
    assert res_ok == {"skipped": "restore"}
    assert not (usage_dir / "limits.jsonl").exists()
    assert not (usage_dir / codexlimits.ACCOUNT_FILE).exists()
    assert json.loads(poll_file.read_text(encoding="utf-8"))["failures"] == 2


def test_app_startup_wires_watcher_write_gate_through_contextvar(tmp_path, monkeypatch):
    """Startup wires run_background_write into Watcher and _watch_commands via
    ContextVar so one-arg _watch_commands wrappers still get the live write_gate."""
    data_root = tmp_path / "data"
    data_root.mkdir(parents=True)
    (data_root / "projects.csv").write_text("code,name\nalpha,Alpha\n", encoding="utf-8")
    monkeypatch.setenv("SP_EXAMPLES", "0")
    monkeypatch.setenv("SP_SMART_TIMER", "0")
    monkeypatch.setenv("SP_BACKUP_ROOT", str(tmp_path / "backups"))
    monkeypatch.setattr(server, "_warm_git", lambda *_: None)

    seen_gates: list[object] = []
    real_after_watch = server.after_watch

    def spy_after_watch(store, *, write_gate=None):
        seen_gates.append(write_gate)
        return real_after_watch(store, write_gate=write_gate)

    real_commands = server._watch_commands

    def one_arg_wrapper(store):
        return real_commands(store)

    monkeypatch.setattr(server, "after_watch", spy_after_watch)
    monkeypatch.setattr(server, "_watch_commands", one_arg_wrapper)

    app = server.create_app(data_root=data_root, watch=True, run_monitor=False)
    with TestClient(app):
        assert len(app.state.watchers) == 1
        assert app.state.watchers[0]._handler._write_gate is app.state.run_background_write
        assert seen_gates == [app.state.run_background_write]
    assert server._WATCH_WRITE_GATE.get() is None
