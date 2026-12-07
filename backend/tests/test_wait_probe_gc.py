"""Run the disposable probe in a child process because it instruments backend imports."""

import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent


def test_gc_callbacks_belong_to_the_profiling_server(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    (tmp_path / "wait-profile.marker").touch()
    backend = Path(__file__).resolve().parents[1]
    check = dedent("""
        import gc
        import json
        import sys
        from pathlib import Path
        from starlette.applications import Starlette
        from starlette.testclient import TestClient

        sys.path.insert(0, str(Path.cwd().parent / "scripts/perf"))
        import wait_probe as probe
        probe.backend_app = Starlette()
        initial = list(gc.callbacks)
        trace = probe.output / "trace.json"
        with TestClient(probe.app) as left, TestClient(probe.app) as right:
            assert gc.callbacks == initial
            for _ in range(2):
                left.get("/__profile_start").raise_for_status()
            assert len(gc.callbacks) == len(initial) + 1
            right.get("/__profile_start").raise_for_status()
            assert len(gc.callbacks) == len(initial) + 2
            gc.collect(2)
            left.get("/__profile_stop").raise_for_status()
            assert len(gc.callbacks) == len(initial) + 1
            first = json.loads(trace.read_text())["gc_pauses"]
            gc.collect(2)
            left.get("/__profile_stop").raise_for_status()
            assert json.loads(trace.read_text())["gc_pauses"] == first
            assert len(gc.callbacks) == len(initial) + 1
            right.get("/__profile_stop").raise_for_status()
            last = json.loads(trace.read_text())["gc_pauses"]
            assert sum(gen == 2 for _, _, gen in last) > sum(gen == 2 for _, _, gen in first) >= 1
            assert all(end >= start for start, end, _ in last)
            assert gc.callbacks == initial
            right.get("/__profile_start").raise_for_status()
        assert gc.callbacks == initial
    """)
    env = {**os.environ, "SP_DATA_ROOT": str(root), "SP_SANDBOX": "1", "SP_EXAMPLES": "0",
           "SP_LOG_DIR": str(tmp_path / "logs")}
    subprocess.run([sys.executable, "-c", check], cwd=backend, env=env, timeout=30, check=True)
