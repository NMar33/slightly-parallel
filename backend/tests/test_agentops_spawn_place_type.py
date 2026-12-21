"""A planned workspace carries the explicit choice, even before its agent is ready."""
import pytest

from backend.agentops import contract as c
from tests.test_agentops_spawn import setup, worktree  # noqa: F401


@pytest.mark.parametrize("kind", ["project", "worktree"])
def test_place_type(setup, kind):  # noqa: F811
    if kind == "worktree":
        worktree(setup)
    setup.cli.fail = "open"
    item = setup.run()
    assert item["stage"] == "failed" and item["retry"]
    [place] = setup.records(c.Workspace)
    assert place.workspace_type == kind
    setup.cli.fail = ""
    retry = setup.run(request_id="L8", expected_version=item["version"], retry=item["id"])
    assert retry["stage"] == "ready"
    [resumed] = setup.records(c.Workspace)
    assert resumed.id == place.id and resumed.workspace_type == kind
