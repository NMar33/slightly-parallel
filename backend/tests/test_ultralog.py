from __future__ import annotations

import gzip
import logging
import sys

from backend import ultralog


def test_opt_in_preserves_earlier_segments_and_reports_request_percentiles(tmp_path):
    root = tmp_path / "ultralog"
    assert not ultralog.status(root)["enabled"]
    assert not root.exists()
    for i in range(3):
        with ultralog.Recorder(root, segment_bytes=220) as recorder:
            recorder.emit("request", route="/api/terminal/tabs", method="GET", status=200, ms=(i + 1) * 10)
            recorder.emit("process_table", ms=2)
    segments = list(root.glob("*.jsonl.gz"))
    assert len(segments) >= 3
    assert all(gzip.decompress(path.read_bytes()).endswith(b"\n") for path in segments)
    report = ultralog.request_stats(root, 0, float("inf"))
    assert report["paths"] == [{
        "path": "GET /api/terminal/tabs", "n": 3, "p50_ms": 20, "p95_ms": 30, "max_ms": 30,
    }]
    assert report["slowest"][0]["ms"] == 30
    stats = ultralog.status(root)
    assert stats["first_ts"] <= stats["last_ts"] and stats["bytes"] > 0


def test_debug_and_process_telemetry_retain_no_subprocess_arguments(tmp_path):
    import subprocess

    with ultralog.Recorder(tmp_path) as recorder:
        with ultralog.configured(recorder):
            logging.getLogger("sp.test.ultralog").debug("test DEBUG")
            subprocess.run([sys.executable, "-c", "print('private argument')"], capture_output=True, check=True)
    events = list(ultralog.read(tmp_path))
    assert any(e["kind"] == "log" and e["level"] == "DEBUG" for e in events)
    assert any(e["kind"] == "subprocess" and e.get("status") == 0 for e in events)
    assert "private argument" not in str(events)


def test_settings_switch_and_diagnostics_keep_request_breakdowns(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.server import create_app

    logs = tmp_path / "logs"
    data = tmp_path / "data"
    monkeypatch.setenv("SP_LOG_DIR", str(logs))
    with TestClient(create_app(data_root=data, watch=False, run_monitor=False)) as client:
        assert client.get("/api/logs/ultra").json()["archive"]["enabled"] is False
        assert not (logs / "ultralog").exists()
        assert client.post("/api/settings", json={"values": {ultralog.KEY: True}}).is_success
        assert client.get("/api/logs/text").is_success
        assert client.get("/api/logs").json()["summary"]["ultra_log"]["enabled"]
        assert client.post("/api/settings", json={"values": {ultralog.KEY: False}}).is_success
        report = client.get("/api/logs/ultra").json()
        assert report["archive"]["enabled"] is False
        assert report["archive"]["segments"] >= 1
        request = next(row for row in report["slowest"] if row["route"] == "/api/logs/text")
        assert request["trace"] and request["dispatch_ms"] >= 0
        assert request["view_hold_ms"] >= 0 and request["file_lock_wait_ms"] >= 0


def test_hook_spool_is_flushed_into_archive(tmp_path):
    import json

    spool = tmp_path / "hook-spool"
    spool.mkdir()
    event = {"kind": "hook", "ts": 2, "tool": "codex", "ms": 12}
    (spool / "event.json").write_text(json.dumps(event), encoding="utf-8")
    with ultralog.Recorder(tmp_path):
        pass
    assert list(ultralog.read(tmp_path)) == [event]
    assert not list(spool.glob("*.json"))


def test_process_death_keeps_synced_open_segment(tmp_path):
    import os
    import subprocess
    import time
    from pathlib import Path

    src = Path(ultralog.__file__).resolve().parents[1]
    statement = (
        "import time; from pathlib import Path; from backend.ultralog import Recorder; "
        "import sys; recorder = Recorder(Path(sys.argv[1])); recorder.emit('probe', data='synced'); "
        "time.sleep(30)"
    )
    with subprocess.Popen([sys.executable, "-c", statement, str(tmp_path)],
                          env={**os.environ, "PYTHONPATH": str(src)}) as child:
        try:
            until = time.monotonic() + 8
            while time.monotonic() < until and not list(ultralog.read(tmp_path)):
                time.sleep(0.05)
            assert [row["data"] for row in ultralog.read(tmp_path)] == ["synced"]
        finally:
            child.kill()
            child.wait(timeout=5)
    assert list(tmp_path.glob("*.jsonl"))
    with ultralog.Recorder(tmp_path):
        pass
    assert list(tmp_path.glob("*.jsonl.gz"))
    assert [row["data"] for row in ultralog.read(tmp_path)] == ["synced"]


def test_damaged_hook_spool_keeps_bad_file_and_preserves_healthy_neighbor(tmp_path):
    import json

    spool = tmp_path / "hook-spool"
    spool.mkdir()
    bad = spool / "01-partial.json"
    bad.write_text('{"kind":', encoding="utf-8")
    good = spool / "02-complete.json"
    event = {"kind": "hook", "ts": 2, "tool": "codex", "ms": 12}
    good.write_text(json.dumps(event), encoding="utf-8")
    with ultralog.Recorder(tmp_path) as recorder:
        pass
    assert list(ultralog.read(tmp_path)) == [event]
    assert bad.read_text(encoding="utf-8") == '{"kind":'
    assert not good.exists()
    assert "01-partial.json" in recorder.error


def test_git_telemetry_keeps_project_code_and_private_fallback_labels(tmp_path, monkeypatch):
    import csv
    import subprocess
    from datetime import datetime

    from backend import gitwork
    from tests.conftest import git_repo
    from tests.test_commit_tasks import _commit

    data = tmp_path / "private-data-root"
    logs = tmp_path / "private-log-dir"
    known = git_repo(tmp_path / "private-known-repo")
    unknown = git_repo(tmp_path / "private-unregistered-repo")
    another = git_repo(tmp_path / "private-another-repo")
    subdir = known / "private-subdir"
    subdir.mkdir()
    data.mkdir()
    with (data / "integrations.csv").open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([
            ("project", "path"), ("ALPHA", known), ("EMPTY", ""), ("RELATIVE", "  .  "),
        ])
    _commit(known, "a.txt", "fixture", datetime.now(), tmp_path)
    assert len(gitwork.commits(known)) == 1
    monkeypatch.setenv("SP_LOG_DIR", str(logs))
    monkeypatch.chdir(known)
    assert ultralog._git_projects(data) == {known.resolve(): "ALPHA"}
    monkeypatch.setenv("PRIVATE_GIT_CONFIG", "private-environment-value")
    ultralog.configure(True, data_root=data)
    try:
        commands = [
            (["git", "-c", "user.name=private-config-value", "log", "-1", "--format=format:private-format"], known),
            (["git", "-C", str(subdir), "--literal-pathspecs", "rev-parse", "--show-toplevel"], None),
            (["git", "rev-parse", "--show-toplevel"], unknown),
            (["git", "rev-parse", "--show-toplevel"], unknown),
            (["git", "rev-parse", "--show-toplevel"], another),
            (["git", "rev-parse", "--show-toplevel"], None),
            (["git", "--no-pager", "rev-parse", "--show-toplevel"], None),
            (["git", "-P", "rev-parse", "--show-toplevel"], None),
            (["git", "-p", "rev-parse", "--show-toplevel"], None),
            (["git", "--config-env=user.name=PRIVATE_GIT_CONFIG", "rev-parse", "--show-toplevel"], None),
            (["git", "private-unknown-subcommand"], another),
            (["git", "private-unknown-subcommand"], known),
        ]
        for i, (argv, cwd) in enumerate(commands):
            trace = ultralog.trace_id.set(str(i))
            try:
                subprocess.run(argv, cwd=cwd, capture_output=True, check=i < len(commands) - 2)
            finally:
                ultralog.trace_id.reset(trace)
    finally:
        ultralog.configure(False)

    events = [row for row in ultralog.read(logs / "ultralog") if row["kind"] == "subprocess"]
    spawn = [row for row in events if row["phase"] == "spawn"]
    exits = [row for row in events if row["phase"] == "exit"]
    git_fields = ("git_subcommand", "git_repo", "git_history_size")
    assert len(spawn) == len(exits) == len(commands)
    for spawned, ended in zip(spawn, exits):
        assert {key: spawned.get(key) for key in git_fields} == {key: ended.get(key) for key in git_fields}
    assert exits[0]["git_subcommand"] == "log"
    assert exits[0]["git_repo"] == exits[1]["git_repo"] == "ALPHA"
    assert exits[0]["git_history_size"] == "small"
    assert "git_history_size" not in exits[1]
    assert exits[2]["git_repo"] == exits[3]["git_repo"] != exits[4]["git_repo"]
    assert exits[2]["git_repo"].startswith("repo-")
    assert "git_history_size" not in exits[2]
    assert exits[5]["git_repo"] == "ALPHA"
    expected = {key: exits[5][key] for key in git_fields}
    assert all({key: row.get(key) for key in git_fields} == expected for row in exits[6:10])
    assert exits[10]["git_subcommand"] == exits[11]["git_subcommand"] == "unknown"
    assert exits[10]["git_repo"] == exits[4]["git_repo"]
    assert exits[11]["git_repo"] == "ALPHA"
    assert "private-" not in str(events)
    assert "PRIVATE_GIT_CONFIG" not in str(events)


def test_git_process_does_not_depend_on_metadata_lookup(tmp_path, monkeypatch):
    import subprocess
    from concurrent.futures import ThreadPoolExecutor

    from backend import gitwork
    from tests.conftest import git_repo

    repo = git_repo(tmp_path / "repo")

    def child():
        return subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=repo,
                              capture_output=True, text=True, check=True).stdout.rstrip("\r\n")

    with ultralog.Recorder(tmp_path / "archive") as recorder, ultralog.configured(recorder):
        with ThreadPoolExecutor(1) as executor:
            with gitwork._log_lock:
                assert repo.samefile(executor.submit(child).result(timeout=5))

        def fail(_repo):
            raise RuntimeError("telemetry lookup failed")

        monkeypatch.setattr(gitwork, "cached_history_count", fail)
        assert repo.samefile(child())


def test_registered_git_folder_labels_only_the_exact_directory(tmp_path, monkeypatch):
    import csv
    import subprocess

    from tests.conftest import git_repo

    # Windows normalizes a trailing space in a directory name.
    registered_name = "project-known" if sys.platform == "win32" else "project "
    known = git_repo(tmp_path / registered_name)
    sibling = git_repo(tmp_path / "project")
    with (tmp_path / "integrations.csv").open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([("project", "path"), ("ALPHA", known)])

    logs = tmp_path / "logs"
    monkeypatch.setenv("SP_LOG_DIR", str(logs))
    ultralog.configure(True, data_root=tmp_path)
    try:
        for cwd in (known, sibling):
            subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, check=True)
    finally:
        ultralog.configure(False)

    events = [entry for entry in ultralog.read(logs / "ultralog")
              if entry["kind"] == "subprocess" and entry["phase"] == "exit"]
    registered, unregistered = (entry["git_repo"] for entry in events)
    assert registered == "ALPHA"
    assert unregistered.startswith("repo-")
