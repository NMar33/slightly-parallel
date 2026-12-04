"""Prove Docker limits and daemon cleanup through the real Linux test queue."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

from verify import REPO, QUEUE_TIMEOUT_S


QUEUE_POLL_S = 0.2
DOCKER_POLL_S = 0.1
PROOF_TIMEOUT_S = 90

PROBE = """
from pathlib import Path
import os
group = Path('/sys/fs/cgroup')
quota, period = map(int, (group / 'cpu.max').read_text().split())
if not (quota == period and (group / 'memory.max').read_text().strip() == str(96 * 2**20)
        and (group / 'memory.swap.max').read_text().strip() == '0'
        and (group / 'pids.max').read_text().strip() == '32' and os.environ.get('VERIFY_HUB_SLOT')):
    raise SystemExit('container did not receive the requested limits')
if os.environ.get('EXPECTED_CPUS'):
    assert sorted(os.sched_getaffinity(0)) == list(map(int, os.environ['EXPECTED_CPUS'].split(',')))
print('Container: 96 MiB RAM, zero swap, one CPU, 32 tasks', flush=True)
bytearray(128 * 2**20)
raise SystemExit('over-limit allocation survived')
"""


def workload(mode, name, ready):
    args = [sys.executable, str(REPO / "scripts/fresh_user_docker_run.py"), "--name", name,
            "--pull", "never", "--network", "none", "--read-only"]
    if subprocess.check_output(["docker", "info", "--format", "{{.CPUSet}}"], text=True).strip() == "true":
        args.extend(["--env", "EXPECTED_CPUS=" + ",".join(map(str, sorted(os.sched_getaffinity(0))))])
    script = PROBE if mode == "oom" else "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(90)"
    Path(ready).touch()
    status = subprocess.run([*args, "python:3.9-slim", "python", "-c", script]).returncode
    if mode == "oom":
        state = json.loads(subprocess.check_output(["docker", "inspect", "--format", "{{json .State}}", name]))
        if status != 137 or not state["OOMKilled"] or state["ExitCode"] != 137:
            raise RuntimeError(f"unexpected Docker OOM result {status} {state}")
        print("Docker confirmed OOMKilled and exit 137", flush=True)
        return
    raise RuntimeError(f"idle container unexpectedly returned {status}")


def absent(name):
    if subprocess.check_output(["docker", "ps", "-aq", "--filter", "name=^/" + name + "$"]).strip():
        raise RuntimeError(f"{name} remained after the slot handoff")


def prove():
    if os.environ.get("VERIFY_HUB_SLOT"):
        raise SystemExit("Run this proof outside the queue")
    env = {**os.environ, "VERIFY_CPUS": "1", "VERIFY_MEMORY_MIB": "96", "VERIFY_SWAP_MIB": "0", "VERIFY_TASKS": "32"}
    queue = [sys.executable, str(REPO / "scripts/verify.py"), "queue"]
    with tempfile.TemporaryDirectory() as temp:
        for mode, expected in (("oom", 0), ("timeout", 124), ("kill", -9)):
            name = "sp-hub-proof-" + uuid.uuid4().hex
            ready = Path(temp) / mode
            command = [*queue, "--timeout", "12" if mode == "timeout" else "60", "--",
                       sys.executable, __file__, mode, name, str(ready)]
            with subprocess.Popen(command, env=env) as run:
                while not ready.exists() and run.poll() is None:
                    time.sleep(QUEUE_POLL_S)
                if mode != "oom":
                    end = time.monotonic() + 10
                    while subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}", name],
                                         capture_output=True).stdout.strip() != b"true":
                        if run.poll() is not None or time.monotonic() > end:
                            raise RuntimeError("idle container did not start")
                        time.sleep(DOCKER_POLL_S)
                    if mode == "kill":
                        run.kill()
                if run.wait(timeout=PROOF_TIMEOUT_S) != expected:
                    raise RuntimeError(f"{mode}: unexpected queue exit {run.returncode}")
            subprocess.run([*queue, "--", sys.executable, __file__, "absent", name], env=env,
                           check=True, timeout=QUEUE_TIMEOUT_S + 60)
            print(f"{mode}: next job confirmed container removal", flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        prove()
    elif sys.argv[1] == "absent":
        absent(sys.argv[2])
    else:
        workload(*sys.argv[1:])
