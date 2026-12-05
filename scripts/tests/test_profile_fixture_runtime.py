import asyncio
import json
import re
import shutil
import statistics
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS / "perf"), str(SCRIPTS)]
from profile_fixture_runtime import (
    DEFAULT_RUNTIME,
    MINI_RUNTIME,
    runtime_env,
    seed_git,
    terminals,
)

from backend import chatstore, termlib


def project_dirs(work):
    return {f"mini-{index}": work / "repos" / f"mini-{index}" for index in range(3)}


def test_default_runtime_matches_measured_counts_without_generating_it():
    assert len(DEFAULT_RUNTIME.repository_commits) == 12
    assert sum(DEFAULT_RUNTIME.repository_commits) == 4766
    assert statistics.median(DEFAULT_RUNTIME.repository_commits) == 57.5
    assert max(DEFAULT_RUNTIME.repository_commits) == 4189
    assert sum(DEFAULT_RUNTIME.repository_bytes) == 837_011_456
    assert max(DEFAULT_RUNTIME.repository_bytes) == 401_737_728
    assert DEFAULT_RUNTIME.live_count == 35 and DEFAULT_RUNTIME.ended_count == 24
    assert (*DEFAULT_RUNTIME.client_families, DEFAULT_RUNTIME.shell_count) == (15, 13, 2, 5)


def test_miniature_git_is_deterministic_and_measures_object_storage(tmp_path):
    roots = [tmp_path / side for side in ("one", "two")]
    reports, heads = [], []
    for root in roots:
        directories = project_dirs(root)
        reports.append(seed_git(root, directories, spec=MINI_RUNTIME, seed=41))
        heads.append([subprocess.check_output(["git", "-C", str(directory), "rev-parse", "HEAD"],
                                             env=runtime_env(root))
                      for directory in list(directories.values())[:2]])
    assert reports[0] == reports[1]
    assert heads[0] == heads[1]
    assert reports[0]["repositories"] == 2
    assert reports[0]["commits"] == 5
    assert abs(reports[0]["object_bytes"] - 70_000) < 10_000
    assert not (project_dirs(roots[0])["mini-2"] / ".git").exists()
    with pytest.raises(ValueError, match="inside the scratch directory"):
        seed_git(roots[0], project_dirs(roots[1]), spec=MINI_RUNTIME)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="private tmux is required")
def test_miniature_live_panes_emit_bounded_output_and_cleanup_on_interrupt(tmp_path):
    projects = project_dirs(tmp_path)
    for directory in projects.values():
        directory.mkdir(parents=True)
    data = tmp_path / "data"
    agents = {"cc-00000001": "mini-0", "cc-00000002": "mini-1",
              "codex-00000003": "mini-0", "oc-00000004": "mini-1"}
    for agent, project in agents.items():
        chat = chatstore.folder(data, project, agent)
        chat.mkdir(parents=True)
        (chat / "meta.json").write_text(json.dumps({"cwd": str(projects[project])}), encoding="utf-8")

    socket_dir = None
    spec = replace(MINI_RUNTIME, live_count=4, client_families=(1, 1, 1))
    with (
        pytest.raises(KeyboardInterrupt),
        terminals(tmp_path, data, projects, agents, spec=spec,
                  env={"TMPDIR": "/unrelated", "TMUX": "unrelated"}) as fixture,
    ):
        socket_dir = Path(fixture.env["TMUX_TMPDIR"])
        assert socket_dir.is_dir()
        assert socket_dir.parent == tmp_path
        assert "TMUX" not in fixture.env and Path(fixture.env["TMPDIR"]) == tmp_path
        assert fixture.families == {"claude": 1, "codex": 1, "opencode": 1, "sh": 1}
        assert fixture.live_ids == ("tprofile0000", "tprofile0001", "tprofile0002", "tprofile0003")
        assert fixture.expected_links == {"tprofile0000": "cc-00000001", "tprofile0001": "codex-00000003",
                                          "tprofile0002": "oc-00000004", "tprofile0003": "",
                                          "tprofile0004": "cc-00000002"}
        assert len(termlib.rows(data)) == 5
        pids = subprocess.check_output([
            *fixture.tmux, "list-panes", "-a", "-F", "#{pid} #{pane_pid}",
        ], env=fixture.env, text=True, timeout=5)
        processes = [psutil.Process(pid) for pid in set(map(int, pids.split()))]
        for sid, agent in fixture.expected_links.items():
            if agent:
                path = chatstore.folder(data, agents[agent], agent) / "meta.json"
                assert json.loads(path.read_text())["terminal"] == sid

        def screen():
            return subprocess.check_output([
                *fixture.tmux, "capture-pane", "-p", "-J", "-t", termlib.PREFIX + fixture.live_ids[0],
            ], env=fixture.env, text=True, timeout=5)

        def wait_for(text):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                output = screen()
                if text in output:
                    return output
                time.sleep(0.02)
            raise AssertionError("private terminal output did not arrive")

        wait_for("fixture ready")
        asyncio.run(fixture.terminal_output(217))
        output = wait_for("Q" * 217)
        assert re.findall("Q+", output) == ["Q" * 217]
        assert "emit 217" not in output
        asyncio.run(fixture.terminal_output(23, marker="X"))
        assert re.findall("X+", wait_for("X" * 23)) == ["X" * 23]
        asyncio.run(fixture.terminal_output(29, marker="Z", sequence=42))
        tagged = wait_for("MZ000042." + "Z" * 20)
        assert re.findall(r"MZ000042\.Z+", tagged) == ["MZ000042." + "Z" * 20]
        with pytest.raises(ValueError, match="six-digit sequence"):
            asyncio.run(fixture.terminal_output(8, sequence=42))
        with pytest.raises(ValueError, match="six-digit sequence"):
            asyncio.run(fixture.terminal_output(20, sequence=1_000_000))
        with pytest.raises(ValueError, match="unsupported"):
            asyncio.run(fixture.terminal_output(217, marker="!"))
        with pytest.raises(ValueError, match="outside its bound"):
            asyncio.run(fixture.terminal_output(4097))
        raise KeyboardInterrupt
    assert socket_dir is not None and not socket_dir.exists()
    for process in processes:
        try:
            assert not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            pass
    assert subprocess.run([*fixture.tmux, "list-sessions"], check=False, env=fixture.env,
                          capture_output=True, timeout=5).returncode != 0
