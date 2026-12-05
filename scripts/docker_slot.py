"""Keep the Linux machine lock until the admitted Docker workload is gone."""
import os
from pathlib import Path
import select
import subprocess
import sys
import time


from verify import stop_process, stop_scope


GUARD_POLL_S = 0.1
CLEANUP_RETRY_S = 2
LABEL = "io.slightly-parallel.test-hub"


def reap(receipt: Path) -> None:
    if not receipt.exists():
        return
    daemon = subprocess.check_output(["docker", "info", "--format", "{{.ID}}"], text=True).strip()
    if not daemon or receipt.read_text() != daemon:
        raise RuntimeError("Docker daemon differs from the one that owns the container")
    containers = subprocess.check_output(
        ["docker", "ps", "-aq", "--filter", f"label={LABEL}={receipt.stem}"], text=True,
    ).split()
    if containers:
        subprocess.run(["docker", "rm", "-f", *containers], check=True)
    receipt.unlink()


def guard(lock: int, owner: int, timeout: float, launch: list[str]) -> int:
    receipt = Path(os.environ["VERIFY_DOCKER_RECEIPT"])
    deadline = time.monotonic() + timeout
    try:
        child = subprocess.Popen(launch, start_new_session=True)
        try:
            while child.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    print(f"Queued command timed out after {timeout:g}s.", file=sys.stderr, flush=True)
                    return 124
                if select.select([owner], [], [], min(GUARD_POLL_S, remaining))[0]:
                    return 130
            return child.returncode if child.returncode >= 0 else 128 - child.returncode
        finally:
            if child.poll() is None:
                stop_process(child)
    finally:
        while True:
            try:
                stop_scope(os.environ["VERIFY_SCOPE_NAME"])
                reap(receipt)
                break
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Holding the test slot for cleanup: {error}", file=sys.stderr, flush=True)
                time.sleep(CLEANUP_RETRY_S)
        os.close(lock)


if __name__ == "__main__":
    sys.exit(guard(int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), sys.argv[4:]))
