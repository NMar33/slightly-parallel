"""Check local pytest admission before xdist starts any workers."""
import os
from pathlib import Path
import shlex
import sys

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return
    if os.environ.get("VERIFY_HUB_SLOT"):
        workers = getattr(config.option, "numprocesses", None)
        if isinstance(workers, int) and workers > 4:
            config.option.numprocesses = 4
            config.option.tx = config.option.tx[:4]
        return
    paths = [Path(str(arg).split("::")[0]) for arg in config.args]
    focused = 0 < len(paths) <= 4 and all(path.is_file() for path in paths)
    workers = getattr(config.option, "numprocesses", None)
    if focused and workers and not any(arg.startswith(("-n", "--numprocesses")) for arg in config.invocation_params.args):
        config.option.numprocesses = 0
        config.option.tx = []
        config.option.dist = "no"
        workers = 0
    if focused and workers in (None, 0, 1, 2, 3, 4):
        return
    command = [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/verify.py"),
               "queue", "--", sys.executable, "-m", "pytest", *config.invocation_params.args]
    raise pytest.UsageError("Heavy local run. Use the machine test hub:\n" + shlex.join(command))


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session):
    if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("VERIFY_HUB_SLOT") or session.config.option.collectonly:
        return
    if any(item.get_closest_marker("heavy") for item in session.items):
        raise pytest.UsageError("Heavy local test. Run python ../scripts/verify.py queue -- python -m pytest " +
                                shlex.join(session.config.invocation_params.args))
