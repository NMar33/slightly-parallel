"""Start a fresh-user container with the admitted job's resource limits."""
import os
from pathlib import Path
import subprocess
import sys

from docker_slot import LABEL
from verify import local_linux, resource_limits


def main(args: list[str]) -> None:
    slot = os.environ.get("VERIFY_HUB_SLOT")
    if not slot and os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use scripts/fresh_user/docker.sh to enter the machine test queue.")
    capabilities = "{{.MemoryLimit}} {{.SwapLimit}} {{.CPUCfsQuota}} {{.PidsLimit}} {{.CPUSet}} {{.ID}}"
    info = subprocess.check_output(["docker", "info", "--format", capabilities], text=True).split()
    if len(info) != 6 or info[:4] != ["true"] * 4:
        raise SystemExit("Docker must support memory, swap, CPU quota and PID limits.")
    cores = sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else []
    limits = resource_limits(min(12, len(cores) or os.cpu_count() or 1))
    flags = ["--cpus", str(limits.cpus), "--memory", f"{limits.memory_mib}m",
             "--memory-swap", f"{limits.memory_mib + limits.swap_mib}m",
             "--pids-limit", str(limits.pids), "--env", f"VERIFY_HUB_SLOT={slot or 'ci'}"]
    if info[4] == "true" and cores:
        flags.extend(["--cpuset-cpus", ",".join(map(str, cores[:limits.cpus]))])
    if local_linux():
        if not os.environ.get("VERIFY_DOCKER_RECEIPT"):
            raise SystemExit("Use the Docker-aware scripts/verify.py to enter the test queue.")
        receipt = Path(os.environ["VERIFY_DOCKER_RECEIPT"])
        if receipt.exists() and receipt.read_text() != info[5]:
            raise SystemExit("The job switched Docker daemons")
        tmp = receipt.with_suffix(".docker-tmp")
        tmp.write_text(info[5])
        tmp.replace(receipt)
        flags.extend(["--label", f"{LABEL}={receipt.stem}"])
    container = subprocess.check_output(["docker", "create", *flags, *args], text=True).strip()
    os.execvp("docker", ["docker", "start", "--attach", container])


if __name__ == "__main__":
    main(sys.argv[1:])
