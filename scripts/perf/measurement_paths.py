"""Paths and revision recorded by the performance measurements."""

import os
import subprocess
from pathlib import Path

GIT_TIMEOUT_S = 5


def state_directory(name):
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / name


def revision(directory):
    git = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=directory, check=False,
                         capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    return git.stdout.strip() if git.returncode == 0 else ""
