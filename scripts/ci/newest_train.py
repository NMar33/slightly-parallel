"""Which branch a scheduled Weekly job tests: the newest train, else main.

GitHub runs a schedule on the default branch, main, the release export. The
newest work is on a candidate (ci-candidate-*, ci-try, or ci-pre-release)
whose head is the newest train or ladder commit; main when there is none. A run started by hand
tests its own commit (OWN, the run's SHA). The same rule as series.yml's
SERIES_PICK_TREE (that one runs before any checkout, so it stays inline).

    EVENT=schedule REPO=owner/repo OWN=<sha> GH_TOKEN=… python3 scripts/ci/newest_train.py

Writes ``ref=<branch or commit>`` to $GITHUB_OUTPUT, for actions/checkout.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable


def is_candidate(name: str) -> bool:
    return name.startswith("ci-candidate-") or name in {"ci-try", "ci-pre-release"}


def pick(event: str, own: str, branches: list[dict], commit: Callable[[str], dict]) -> str:
    """``branches``: GitHub's branch list; ``commit(sha)``: a commit's «commit» object."""
    if event != "schedule":
        return own
    newest: tuple[str, str] | None = None
    for branch in branches:
        if not is_candidate(branch["name"]):
            continue
        head = commit(branch["commit"]["sha"])
        date = head["committer"]["date"]
        if head["message"].startswith(("Train ", "test hub ladder:")) and (newest is None or date > newest[0]):
            newest = (date, branch["name"])
    return newest[1] if newest else "main"


def api(path: str):
    done = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True)
    return json.loads(done.stdout)


def main() -> None:
    repo = os.environ["REPO"]
    event, own = os.environ["EVENT"], os.environ["OWN"]
    branches = api(f"repos/{repo}/branches?per_page=100") if event == "schedule" else []
    ref = pick(event, own, branches, lambda sha: api(f"repos/{repo}/commits/{sha}")["commit"])
    print(f"this job tests {ref}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"ref={ref}\n")


if __name__ == "__main__":
    main()
