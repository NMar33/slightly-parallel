"""A measurement, not a check: how long two pages of a team wait on a machine that is busy
with other work as well. It always fails, so that the numbers stand in the run's log. Never merged."""
import os
import subprocess
import sys
from statistics import median

import pytest

from backend import termlib
from backend.agentops import snapshot
from tests.test_agentops_cost import CHATS, TABS, beside_a_busy_thread, big  # noqa: F401


@pytest.mark.parametrize("others", [0, 1, 2], ids=["alone", "a process per core", "two processes per core"])
def test_how_long_two_pages_wait(big, others):  # noqa: F811
    import time
    burn = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(others * (os.cpu_count() or 1))]
    lines = []
    try:
        for recent, limit in ((TABS, 4), (CHATS, 8)):
            for i, meta in enumerate(sorted(big.data_root.glob("projects/app/chats/*/meta.json"))):
                at = time.time() - (5 if i < recent else 86400)
                os.utime(meta, (at, at))
            termlib.agent_links(big.data_root, fresh=True)
            waits = []
            for _ in range(7):
                snapshot.read(big, "app", overview=True)
                for name in ("_link_cache", "_link_recent_cache"):
                    root, at, links = getattr(termlib, name)
                    setattr(termlib, name, (root, at - 60, links))
                waits.append(beside_a_busy_thread(lambda: snapshot.read(big, "app", overview=True),
                                                  lambda: snapshot.read(big, "app", overview=True)))
            lines.append(f"PAGES {sys.platform} cpus {os.cpu_count()}, burners {len(burn)}, recent {recent}: median {median(waits):.2f} "
                         f"worst {max(waits):.2f} of {limit} s, all {[round(w, 2) for w in waits]}")
    finally:
        for process in burn:
            process.kill()
            process.wait()
    pytest.fail("\n" + "\n".join(lines), pytrace=False)
