"""Serial performance gate for the five terminal reads on a populated dashboard."""

import json
import os
from pathlib import Path
import statistics
import subprocess
from tempfile import TemporaryDirectory
import time

import pytest
from fastapi.testclient import TestClient

from backend import termlib
from backend.server import create_app
from tests.conftest import make_chat


@pytest.fixture(name="tmp_path")
def _benchmark_scratch():
    # This serial gate follows the full pytest run in CI. Its autouse
    # fixtures must also avoid initializing pytest's shared numbered root,
    # which can sweep thousands of files from that earlier run on exit.
    with TemporaryDirectory(prefix="sp-terminal-reads-") as directory:
        yield Path(directory)


def test_terminal_read_budgets(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "data"
    agents = [f"codex-{i:08x}" for i in range(300)]
    sessions = []
    panes = {}
    breadcrumbs = root / ".sessions" / "fixture"
    breadcrumbs.mkdir(parents=True)
    for i, agent in enumerate(agents):
        sid = f"term-{i % 50}"
        project = f"project-{i % 5}"
        turns = [("2026-11-20T10:00:00", f"Turn {n}", "Response") for n in range(9)]
        if i == 0:
            turns[4] = (turns[4][0], turns[4][1], "A" * 4_000_000)
        make_chat(root, project, agent, turns)
        path = root / "projects" / project / "chats" / agent / "meta.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**meta, "tool": "codex", "terminal": sid}), encoding="utf-8")
        # Each old chat may claim a pane that now has a different occupant.
        (breadcrumbs / f"{i}.json").write_text(json.dumps({
            "agent_id": agent, "at": time.time(), "pids": [1_000_000 + i],
        }), encoding="utf-8")
        if i < 50:
            sessions.append({"id": sid, "agent_id": agent, "backend": "tmux", "project": project,
                             "server": "previous", "kind": "resume"})
            if i < 45:
                panes[sid] = {"fg": "sh", "activity": 0, "dead": False, "pid": str(os.getpid())}
    registry = termlib.registry_path(root)
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(json.dumps({"sessions": sessions}), encoding="utf-8")
    # Replay pane discovery across hosts. The routes still read real files, run
    # the view queries, sample process memory, and serialize their HTTP answers.
    monkeypatch.setattr(termlib, "tmux_panes", lambda _: panes)
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "current")
    monkeypatch.setattr(termlib, "tmux_read", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    routes = {"tabs": 150, "sessions": 150, "limit": 300, "sessions/term-0/excerpts": 150, "restore": 150}
    failures = []
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as client:
        for path, budget in routes.items():
            times = []
            for _ in range(21):
                termlib._link_cache = (None, 0, {})  # include the periodic link refresh
                started = time.perf_counter()
                response = client.get(f"/api/terminal/{path}")
                times.append((time.perf_counter() - started) * 1000)
                assert response.status_code == 200
            data = response.json()
            if path == "tabs":
                assert len(data["tabs"]) == 50
            elif path == "sessions":
                assert len(data["sessions"]) == 50
            elif path == "limit":
                assert data["count"] == 45
            elif path == "restore":
                assert data["needed"] == 5
            else:
                assert [item["text"] for item in data["last"]] == ["Turn 6", "Turn 7", "Turn 8"]
            samples = times[1:]
            p95 = sorted(samples)[18]
            print(f"{path}: first={times[0]:.1f} p50={statistics.median(samples):.1f} p95={p95:.1f} ms")
            if p95 > budget:
                failures.append(f"{path}: p95 {p95:.1f} ms exceeds {budget} ms")
    assert not failures, failures
