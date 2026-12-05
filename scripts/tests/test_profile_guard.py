import json
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS / "perf"))
from profile_guard import run_sample

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="profile guard requires Linux")


@pytest.fixture
def worker(tmp_path):
    script = tmp_path / "worker.py"
    script.write_text("""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("action")
p.add_argument("--witness", type=Path)
p.add_argument("--mode")
p.add_argument("--scratch", type=Path, required=True)
args = p.parse_args()
root = args.scratch
if args.action in ("detach", "wait"):
    child = subprocess.Popen([sys.executable, "-c",
        "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)"],
        start_new_session=True)
    args.witness.write_text(json.dumps({"folder": str(root), "worker": os.getpid(), "child": child.pid}))
if args.action == "disk":
    for i in range(3):
        (root / f"block{i}").write_bytes(b"a" * 32768)
if args.action in ("wait", "disk"):
    time.sleep(60)
if args.action == "symlink":
    (root / "result.json").symlink_to(args.witness)
    sys.exit()
(root / "result.json").write_text(json.dumps({"worker_pid": os.getpid(), "synthetic": True}))
""")
    return script


def witness(path, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text())
        except (FileNotFoundError, ValueError):
            time.sleep(0.02)
    raise AssertionError("scratch worker did not reach the test synchronization point")


def gone(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def controller(worker, *args):
    # A separate caller lets the test signal the caller without signalling pytest.
    invoke = """
import sys
sys.path.insert(0, sys.argv[1])
from profile_guard import run_sample
run_sample(sys.argv[2], sys.argv[3:], timeout_s=20)
"""
    return subprocess.Popen([sys.executable, "-c", invoke, str(SCRIPTS / "perf"), str(worker), *args],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


@pytest.mark.parametrize("args", [("--mode=full",), ("--mode", "full")])
def test_full_mode_requires_verified_hub_before_start(worker, monkeypatch, args):
    monkeypatch.setenv("VERIFY_HUB_SLOT", "123")
    monkeypatch.setenv("VERIFY_SCOPE_NAME", "sp-test-hub-0123456789abcdef.scope")
    with pytest.raises(RuntimeError, match="hub"):
        run_sample(worker, ["done", *args], timeout_s=2)


def test_sample_result_cannot_read_a_link_outside_the_work_directory(worker, tmp_path):
    witness_file = tmp_path / "external.json"
    witness_file.write_text('{"external": true}')
    with pytest.raises(RuntimeError, match="not a private file"):
        run_sample(worker, ["symlink", "--witness", str(witness_file)], timeout_s=5)
    assert witness_file.read_text() == '{"external": true}'


def test_success_cleans_detached_child_without_touching_callers_other_child(worker, tmp_path):
    marker = tmp_path / "owned.json"
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        result = run_sample(worker, ["detach", "--witness", str(marker)], timeout_s=5)
        identities = witness(marker)
        assert result["synthetic"]
        assert result["resources"]["scratch_peak_bytes"] > 0
        assert not Path(identities["folder"]).exists()
        assert gone(identities["child"])
        assert unrelated.poll() is None
    finally:
        if unrelated.poll() is None:
            unrelated.kill()
        unrelated.wait(timeout=5)


def test_timeout_reaps_detached_child_and_scratch(worker, tmp_path):
    marker = tmp_path / "owned.json"
    with pytest.raises(TimeoutError, match="time budget"):
        run_sample(worker, ["wait", "--witness", str(marker)], timeout_s=0.7)
    identities = witness(marker)
    assert not Path(identities["folder"]).exists()
    assert gone(identities["worker"]) and gone(identities["child"])


def test_caller_sigterm_reaps_orphaned_worker_and_scratch(worker, tmp_path):
    marker = tmp_path / "owned.json"
    parent = controller(worker, "wait", "--witness", str(marker))
    try:
        identities = witness(marker)
        parent.send_signal(signal.SIGTERM)
        assert parent.wait(timeout=5) == -signal.SIGTERM
        deadline = time.monotonic() + 8
        while Path(identities["folder"]).exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not Path(identities["folder"]).exists()
        assert gone(identities["worker"]) and gone(identities["child"])
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=5)


@pytest.mark.parametrize(("action", "limits", "message"), [
    ("disk", {"disk_limit": 65_536}, "disk budget"),
    ("wait", {"memory_limit": 2_097_152}, "memory budget"),
    ("wait", {"process_limit": 1}, "process budget"),
])
def test_resource_budgets(worker, tmp_path, action, limits, message):
    marker = tmp_path / "owned.json"
    with pytest.raises(RuntimeError, match=message):
        run_sample(worker, [action, "--witness", str(marker)], timeout_s=5, **limits)
    if marker.exists():
        identities = witness(marker)
        assert not Path(identities["folder"]).exists()
        assert gone(identities["child"])
