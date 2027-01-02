"""AST and contract guard: every background writer into ``data_root`` must
participate in the single restore-pause mechanism.

Adding a new background task, thread, timer, worker process, executor, or
watcher in ``backend/backend/`` fails this test until it is either:

1. Connected to the shared ``data_root_swap_lock`` gate
   (``_run_storage_job`` / ``_run_background_write`` / ``write_gate``), or to
   ``backup.BUSY`` / ``ready_for_restore`` / ``pause_for_restore`` for
   dedicated backup/build/external-process participants, and listed in
   ``PAUSED_BACKGROUND_WRITERS``; OR
2. Explicitly justified in ``NON_DATA_ROOT_EXEMPT`` because it is read-only,
   writes only outside ``data_root``, or writes only to a folder in
   ``backup.EXCLUDE_DIRS``.
"""

from __future__ import annotations

import ast
from pathlib import Path

from backend import backup

REPO = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO / "backend" / "backend"

# (rel_path, enclosing_qualname, spawn_kind) -> required pause symbol(s) verified in AST
PAUSED_BACKGROUND_WRITERS: dict[tuple[str, str, str], tuple[str, ...]] = {
    # server.py asyncio loops started in _running_app
    ("backend/backend/server.py", "_running_app", "create_task:_backup_loop"): ("BUSY",),
    ("backend/backend/server.py", "_running_app", "create_task:_full_walk_loop"): ("_run_background_write",),
    ("backend/backend/server.py", "_full_walk_loop.walked", "create_task:asyncio.to_thread"): ("_run_background_write",),
    ("backend/backend/server.py", "_running_app", "create_task:_message_loop"): ("_run_storage_job",),
    ("backend/backend/server.py", "_running_app", "create_task:_ping_loop"): ("_run_storage_job",),
    ("backend/backend/server.py", "_running_app", "create_task:_archive_loop"): ("_run_storage_job", "run_background_write"),
    ("backend/backend/server.py", "_running_app", "create_task:_resurface_loop"): ("_run_background_write",),
    ("backend/backend/server.py", "_running_app", "create_task:_usage_units_loop"): ("_run_background_write",),
    # server.py startup backfill thread
    ("backend/backend/server.py", "_running_app", "Thread:_backfill_from_logs"): ("run_background_write",),
    # Standalone threads / child processes writing non-excluded data_root paths
    ("backend/backend/timeauto.py", "AutoTimer.start", "Thread:run"): ("_write_gate",),
    ("backend/backend/codexlimits.py", "Poller.start", "Thread:self._run"): ("_write_gate",),
    ("backend/backend/routers/usage.py", "usage_limits_refresh", "Thread:codexlimits.poll"): ("write_gate",),
    ("backend/backend/toolwaits.py", "Collector.__init__", "Process:_collect"): ("pause_for_restore",),
    ("backend/backend/tablink.py", "meta_changed", "Thread:run"): ("write_gate",),
    ("backend/backend/agentops/check_bot.py", "tick", "Thread:run"): ("write_gate",),
    ("backend/backend/example.py", "example.build", "Thread:run"): ("ready_for_restore",),
    # File watcher driving _watch_commands (easychat.adopt, sudolib.reconcile) and tablink.meta_changed
    ("backend/backend/watcher.py", "DebouncedHandler._schedule", "Timer:self._fire"): ("_write_gate",),
    ("backend/backend/watcher.py", "DebouncedHandler._fire", "Timer:self._fire"): ("_write_gate",),
    ("backend/backend/watcher.py", "_new_observer", "Observer:_ClosingInotifyObserver"): ("_write_gate",),
    ("backend/backend/watcher.py", "_new_observer", "Observer:Observer"): ("_write_gate",),
    ("backend/backend/watcher.py", "Watcher.start", "Observer:PollingObserver"): ("_write_gate",),
}

# (rel_path, enclosing_qualname, spawn_kind) -> (reason, optional EXCLUDE_DIRS folder name)
NON_DATA_ROOT_EXEMPT: dict[tuple[str, str, str], tuple[str, str | None]] = {
    ("backend/backend/server.py", "_running_app", "create_task:_mirror_loop"): (
        "writes only to git-backup store folder (excluded from restore)",
        "git-backup",
    ),
    ("backend/backend/server.py", "_running_app", "create_task:_memory_loop"): (
        "writes server resource samples only to logbook log_dir outside data_root",
        None,
    ),
    ("backend/backend/server.py", "_running_app", "create_task:_trim_loop"): (
        "calls malloc_trim only, no disk writes",
        None,
    ),
    ("backend/backend/server.py", "_running_app", "Thread:ensure_statuslines"): (
        "writes hook settings only inside external project directories",
        None,
    ),
    ("backend/backend/server.py", "_running_app", "Thread:netcheck.loop"): (
        "in-memory network probe only, no disk writes",
        None,
    ),
    ("backend/backend/server.py", "_running_app", "Thread:_warm_startup"): (
        "reads git history and caches only under .catalogue",
        ".catalogue",
    ),
    ("backend/backend/sysmon.py", "Monitor.start", "Thread:self._run"): (
        "writes only to monitor/ folder (excluded from restore)",
        "monitor",
    ),
    ("backend/backend/disk_catalogue.py", "warm_in_background", "Thread:run"): (
        "writes only to .catalogue/ folder (excluded from restore)",
        ".catalogue",
    ),
    ("backend/backend/disk_catalogue.py", "catch_up", "Thread:run"): (
        "writes only to .catalogue/ folder (excluded from restore)",
        ".catalogue",
    ),
    ("backend/backend/disk_catalogue.py", "DiskCatalogue.start", "Thread:self._run"): (
        "writes only to .catalogue/ folder (excluded from restore)",
        ".catalogue",
    ),
    ("backend/backend/gitwork.py", "peek_commit_history", "Thread:_background_warm_repo"): (
        "writes git history cache only under .catalogue/",
        ".catalogue",
    ),
    ("backend/backend/gitwork.py", "peek_short_shas_status", "Thread:_background_resolve_shas"): (
        "writes git history cache only under .catalogue/",
        ".catalogue",
    ),
    ("backend/backend/gitwork.py", "probe_task_commits_bounded", "Thread:worker"): (
        "in-memory git probe cache only",
        None,
    ),
    ("backend/backend/terminal_hub.py", "TerminalHub.note_opened", "create_task:self._persist_opened"): (
        "writes only to terminal/ folder (excluded from restore)",
        "terminal",
    ),
    ("backend/backend/rhythm.py", "TabRhythm.start", "Thread:self._work"): (
        "read-only terminal rhythm poll",
        None,
    ),
    ("backend/backend/logbook.py", "ArchivingFileHandler.start_keeper", "Thread:self._keep"): (
        "archives server logs only in log_dir outside data_root",
        None,
    ),
    ("backend/backend/ultralog.py", "Recorder.__init__", "Thread:self._run"): (
        "writes telemetry segments only under log_dir outside data_root",
        None,
    ),
    ("backend/backend/cpuprofile.py", "Sampler.__init__", "Thread:self._run"): (
        "looks at the threads' stacks and hands records to the ultra-log, no disk writes",
        None,
    ),
    ("backend/backend/agentops/spawn_terminal.py", "clis", "Thread:_found.search"): (
        "searches PATH for the CLIs and keeps the names in memory, no disk writes",
        None,
    ),
    ("backend/backend/codexlimits.py", "_rpc", "Thread:pump"): (
        "stdout reader helper for codex app-server subprocess, no disk writes",
        None,
    ),
    ("backend/backend/terminal_pty.py", "PtySession.close", "Thread:self._process.wait"): (
        "reaps PTY child process, no disk writes",
        None,
    ),
    ("backend/backend/conpty.py", "ConPty.release", "Thread:held.clear"): (
        "releases Windows ConPTY handle, no disk writes",
        None,
    ),
    ("backend/backend/conpty_host.py", "_serve", "Thread:pump"): (
        "PTY I/O pump inside conpty host process, no disk writes",
        None,
    ),
    ("backend/backend/conpty_host.py", "HostedConPty.__init__", "Process:_serve"): (
        "Windows ConPTY host process for terminal PTY I/O, no data_root writes",
        None,
    ),
    ("backend/backend/routers/terminal.py", "_run_plain", "create_task:_pump"): (
        "terminal websocket I/O pump, no non-excluded data_root writes",
        None,
    ),
    ("backend/backend/routers/terminal.py", "_run_plain", "create_task:type_later"): (
        "types initial command into PTY, no data_root writes",
        None,
    ),
    ("backend/backend/agentops/freeze.py", "notify", "create_task:room.broadcast"): ("Owner event over WebSocket, access refresh touches only the excluded terminal registry", "terminal"),
    ("backend/backend/routers/terminal.py", "_register_terminal_socket.stream", "create_task:_pump"): (
        "tmux websocket I/O pump, no non-excluded data_root writes",
        None,
    ),
    ("backend/backend/routers/terminal.py", "_pump", "ThreadPoolExecutor:pty"): (
        "blocking PTY read helper, no data_root writes",
        None,
    ),
    ("backend/backend/routers/stats.py", "stats_tasks", "create_task:_rows"): (
        "request-scoped read-only SQL query",
        None,
    ),
    ("backend/backend/request_profile.py", "install_loop_pool", "ThreadPoolExecutor:loop default"): (
        "the event loop's own pool (asyncio.to_thread): what it runs is handed over by the tasks and routes listed here",
        None,
    ),
    ("backend/backend/request_profile.py", "detached_task", "create_task:coro"): (
        "starts what it is given: each caller is listed here by the coroutine it hands over",
        None,
    ),
    ("backend/backend/entrypointlib.py", "check_ports", "ThreadPoolExecutor:probes"): (
        "request-scoped read-only entrypoint probe",
        None,
    ),
    ("backend/backend/analytics.py", "run", "Timer:cur.interrupt"): (
        "DuckDB query timeout interrupt timer, no disk writes",
        None,
    ),
    ("backend/backend/testhub.py", "PeakWatch.__init__", "Thread:self._run"): (
        "test-only helper not started by the server",
        None,
    ),
}


def _dotted(node: ast.AST | None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    return type(node).__name__


def _kwarg(call: ast.Call, name: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _spawn_descriptor(call: ast.Call) -> str | None:
    func = _dotted(call.func)
    if func in ("asyncio.create_task", "asyncio.ensure_future", "request_profile.detached_task", "detached_task") or func.endswith(".create_task"):
        target = _dotted(call.args[0]) if call.args else ""
        return f"create_task:{target}"
    if func in ("threading.Thread", "Thread"):
        target_node = _kwarg(call, "target") or (call.args[1] if len(call.args) > 1 else None)
        return f"Thread:{_dotted(target_node)}"
    if func in ("threading.Timer", "Timer"):
        target_node = _kwarg(call, "function") or (call.args[1] if len(call.args) > 1 else None)
        return f"Timer:{_dotted(target_node)}"
    if func == "multiprocessing.Process" or (func.endswith(".Process") and not func.endswith("psutil.Process") and func != "ps.Process"):
        target_node = _kwarg(call, "target") or (call.args[1] if len(call.args) > 1 else None)
        return f"Process:{_dotted(target_node)}"
    if func in ("concurrent.futures.ThreadPoolExecutor", "ThreadPoolExecutor", "request_profile.WorkPool", "WorkPool"):
        prefix = _kwarg(call, "thread_name_prefix")
        if isinstance(prefix, ast.Constant) and isinstance(prefix.value, str):
            return f"ThreadPoolExecutor:{prefix.value}"
        if prefix is not None:
            return "ThreadPoolExecutor:loop default"
        return "ThreadPoolExecutor:probes"
    if func in ("concurrent.futures.ProcessPoolExecutor", "ProcessPoolExecutor"):
        return "ProcessPoolExecutor"
    if func in ("BackgroundTasks", "fastapi.BackgroundTasks"):
        return "BackgroundTasks"
    if func in ("Observer", "_ClosingInotifyObserver", "PollingObserver"):
        return f"Observer:{func}"
    return None


class _SpawnerVisitor(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.scope: list[str] = []
        self.found: list[tuple[str, str, str, int]] = []

    def _qual(self) -> str:
        if not self.scope:
            return "<module>"
        if len(self.scope) == 1 and self.rel == "backend/backend/example.py":
            return f"example.{self.scope[0]}"
        return ".".join(self.scope)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for base in node.bases:
            bname = _dotted(base)
            if bname in ("threading.Thread", "Thread", "multiprocessing.Process", "Process"):
                self.found.append((self.rel, node.name, f"subclass:{bname}", node.lineno))
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _visit_fn
    visit_AsyncFunctionDef = _visit_fn

    def visit_Call(self, node: ast.Call) -> None:
        desc = _spawn_descriptor(node)
        if desc is not None:
            self.found.append((self.rel, self._qual(), desc, node.lineno))
        self.generic_visit(node)


def _discover_spawners() -> dict[tuple[str, str, str], list[int]]:
    discovered: dict[tuple[str, str, str], list[int]] = {}
    for path in sorted(BACKEND_DIR.rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        visitor = _SpawnerVisitor(rel)
        visitor.visit(tree)
        for file_rel, qual, desc, lineno in visitor.found:
            discovered.setdefault((file_rel, qual, desc), []).append(lineno)
    return discovered


def _symbols_in_file(rel: str) -> set[str]:
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"), filename=rel)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
    return names


def _function_node(rel: str, func_name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"), filename=rel)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return node
    return None


def _names_in_node(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            out.add(child.id)
        elif isinstance(child, ast.Attribute):
            out.add(child.attr)
    return out


def test_every_background_spawner_is_classified_and_paused() -> None:
    discovered = _discover_spawners()
    known = set(PAUSED_BACKGROUND_WRITERS) | set(NON_DATA_ROOT_EXEMPT)

    overlap = set(PAUSED_BACKGROUND_WRITERS) & set(NON_DATA_ROOT_EXEMPT)
    assert not overlap, f"spawners listed in both paused and exempt registries: {sorted(overlap)}"

    unclassified = sorted(set(discovered) - known)
    assert not unclassified, (
        "Unclassified background worker(s) found! Connect each writer into data_root "
        "to app.state.run_background_write / data_root_swap_lock (or pause_for_restore) "
        "and register it in test_restore_pause_guard.py:\n"
        + "\n".join(f"  {item} at line(s) {discovered[item]}" for item in unclassified)
    )

    stale = sorted(known - set(discovered))
    assert not stale, (
        "Stale entries in background worker registry (code moved or removed):\n"
        + "\n".join(f"  {item}" for item in stale)
    )


def test_every_paused_background_writer_wires_its_pause_gate() -> None:
    cache: dict[str, set[str]] = {}
    for (rel, qual, desc), required_symbols in PAUSED_BACKGROUND_WRITERS.items():
        if desc.startswith("create_task:_") and rel == "backend/backend/server.py":
            loop_fn_name = desc.split(":", 1)[1]
            fn_node = _function_node(rel, loop_fn_name)
            assert fn_node is not None, f"missing loop function {loop_fn_name} in {rel}"
            seen = _names_in_node(fn_node)
            # Also include helper functions invoked directly inside the loop (e.g. _scheduled_backup).
            for helper_name in ("_scheduled_backup", "_clean_backup_leftovers"):
                if helper_name in seen:
                    helper_node = _function_node(rel, helper_name)
                    if helper_node is not None:
                        seen |= _names_in_node(helper_node)
        else:
            seen = cache.setdefault(rel, _symbols_in_file(rel))
        missing = [sym for sym in required_symbols if sym not in seen]
        assert not missing, (
            f"{rel}:{qual} ({desc}) is registered as a paused background writer but "
            f"no longer references required pause symbol(s): {missing}"
        )


def test_excluded_exempt_workers_reference_real_backup_exclude_dirs() -> None:
    excluded = set(backup.EXCLUDE_DIRS)
    for key, (reason, folder) in NON_DATA_ROOT_EXEMPT.items():
        assert reason.strip(), f"exempt entry {key} must document why it cannot break restore"
        if folder is not None:
            assert folder in excluded, (
                f"exempt entry {key} claims folder {folder!r} is excluded from restore, "
                f"but it is not in backup.EXCLUDE_DIRS ({sorted(excluded)})"
            )


def test_server_background_loops_do_not_bypass_swap_lock() -> None:
    """Every asyncio.to_thread call inside server.py's data-writing loops must
    go through _run_storage_job / _run_background_write / write_gate (except
    read-only refresh/rebuild calls)."""
    rel = "backend/backend/server.py"
    allowed_readonly = {"store.storage_sync.refresh", "store.rebuild"}
    loop_names = (
        "_message_loop",
        "_archive_loop",
        "_ping_loop",
        "_resurface_loop",
        "_usage_units_loop",
        "_full_walk_loop",
    )
    for loop_name in loop_names:
        fn_node = _function_node(rel, loop_name)
        assert fn_node is not None, f"missing {loop_name} in {rel}"
        inner_funcs = {
            n.name: n
            for n in ast.walk(fn_node)
            if isinstance(n, ast.FunctionDef)
        }
        for call in ast.walk(fn_node):
            if not isinstance(call, ast.Call):
                continue
            if _dotted(call.func) != "asyncio.to_thread" or not call.args:
                continue
            target = _dotted(call.args[0])
            if target in allowed_readonly:
                continue
            if target in ("_run_storage_job", "_run_background_write"):
                continue
            if any(kw.arg == "write_gate" for kw in call.keywords):
                continue
            if target in inner_funcs:
                inner_names = _names_in_node(inner_funcs[target])
                assert inner_names & {"_run_background_write", "_run_storage_job", "run_background_write"}, (
                    f"{loop_name} runs helper {target}() via asyncio.to_thread without using "
                    "the shared data_root_swap_lock gate"
                )
                continue
            raise AssertionError(
                f"{loop_name} calls asyncio.to_thread({target}, ...) directly without "
                "_run_storage_job / _run_background_write / write_gate"
            )


def test_data_root_swap_lock_is_never_acquired_inside_backup_busy() -> None:
    """Strict lock ordering invariant: data_root_swap_lock must ALWAYS be
    acquired outside backup.BUSY, never inside it."""
    violations: list[str] = []
    for path in sorted(BACKEND_DIR.rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)

        class _OrderVisitor(ast.NodeVisitor):
            def __init__(self, current_rel: str) -> None:
                self.current_rel = current_rel
                self.in_busy = 0

            def visit_With(self, node: ast.With) -> None:
                entered_busy = any(
                    _dotted(item.context_expr).endswith(".BUSY") or _dotted(item.context_expr) == "BUSY"
                    for item in node.items
                )
                if entered_busy:
                    self.in_busy += 1
                try:
                    for stmt in node.body:
                        self.visit(stmt)
                finally:
                    if entered_busy:
                        self.in_busy -= 1

            def visit_Attribute(self, node: ast.Attribute) -> None:
                if self.in_busy and node.attr == "data_root_swap_lock":
                    violations.append(f"{self.current_rel}:{node.lineno}")
                self.generic_visit(node)

        _OrderVisitor(rel).visit(tree)
    assert not violations, f"data_root_swap_lock referenced inside backup.BUSY: {violations}"
