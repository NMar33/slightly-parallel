"""AgentOps with the real Claude Code and Codex: an agent launches others, and each takes its assignment through MCP.

Every other AgentOps test uses a stand-in for the CLI. This one finds what a stand-in cannot: a question the CLI asks,
a tool that is not there, a terminal read wrongly. The models are local, so no tokens are spent.
"""
from __future__ import annotations

import os
import sys
from contextlib import ExitStack

import pytest

from tests.real_agentops_stand import Stand, missing, versions

pytestmark = [
    pytest.mark.skipif(os.environ.get("SP_REAL_CODEX") != "1",
                       reason="the real Codex runs in its own CI job (SP_REAL_CODEX=1)"),
    pytest.mark.skipif(sys.platform == "win32", reason="a Unix pty: launches in this test use tmux"),
]
PLACES = {
    "project": lambda _stand, _cli: {"type": "project"},
    "copy": lambda _stand, cli: {"type": "worktree", "branch": f"feat/{cli}", "path": f"copy-{cli}"},
    "folder": lambda _stand, cli: {"type": "directory", "path": f"folder-{cli}"},
    "ready": lambda stand, cli: {"type": "existing", "access": "reader", "root": str(stand.trees), "path": f"ready-{cli}",
                                 "purpose": "Notes"},
}


@pytest.fixture(scope="module")
def stand(tmp_path_factory):
    if absent := missing():
        pytest.skip(absent)
    with ExitStack() as stack:
        made = Stand(tmp_path_factory.mktemp("real"), stack, os.environ.get("SP_REAL_SHELL") or "/bin/bash")
        made.connect()
        made.lead = made.team()
        yield made
        print(versions(made.space.home), flush=True)


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("cli", ["claude-code", "codex"])
def test_a_launched_agent_has_its_tools_and_takes_the_assignment(stand, cli, place):
    """Ready means able to work: the agent sees Slightly Parallel's tools and accepts through them."""
    lead, name = stand.lead, f"{place}-{cli}"
    if place == "ready":
        (stand.trees / name).mkdir()
    spec = {"key": name, "name": name, "cli": cli, "mode": "new", "start": "go", "goal": "Check " + name,
            "hub_id": lead["hub_id"], "role_id": lead["role_id"], "workspace": PLACES[place](stand, cli)}
    stand.agents.plans["spawn_" + place + cli[:2]] = [("ops_spawn", {"team_id": lead["team_id"], "items": [spec]})]
    stand.type(lead["terminal"], "SP-DO:spawn_" + place + cli[:2])

    def launched():
        return next((row for row in stand.objects("Item") if row["name"] == name and row["stage"] in ("ready", "failed")), None)

    item = stand.until(launched, name + " is launched or refused", 60)
    asked = item["stage"] == "failed" and item.get("session_id")
    if asked:  # A person answers once for a new folder, then reconciles, and only the card can tell them to.
        assert item["reason_code"] == "cli_asks_trust", (item.get("reason"), stand.screen(asked))
        assert stand.trust(asked), stand.screen(asked)
        stand.until(lambda: stand.terminal(asked).get("agent_id"), name + " is known after the answer", 25)
        item = stand.ops("ops_spawn", "again-" + name, team_id=lead["team_id"], retry=item["id"],
                         expected_version=stand.item(item["id"])["version"], items=[spec])["items"][0]
    assert item["stage"] == "ready", (item.get("reason"), stand.screen(item["session_id"]) if item.get("session_id") else "")

    def taken():
        seat = item["participation_id"]
        return next((job for job in stand.objects("Assignment")
                     if job["participation_id"] == seat and job["status"] == "started"), None)

    try:
        stand.until(taken, name + " starts its assignment", 40)
    finally:
        tools = stand.agents.tools.get(item["session_id"], 0)
        print(f"{name}: {tools} Slightly Parallel tools", flush=True)
        stand.close(item["session_id"])
    assert tools


def test_a_new_agent_takes_over_the_assignment(stand):
    """The seat passes to an agent opened by hand, and that agent accepts what was left through MCP."""
    lead = stand.lead
    item = stand.ops("ops_spawn", "leaving", team_id=lead["team_id"], items=[{
        "key": "leaving", "name": "Nova", "cli": "claude-code", "mode": "new", "start": "go", "goal": "Hand this over",
        "hub_id": lead["hub_id"], "role_id": lead["role_id"], "workspace": {"type": "project"}}])["items"][0]
    assert item["stage"] == "ready", item.get("reason")
    fresh = stand.open("claude 'SP-DO:hello'")
    known = stand.until(lambda: stand.terminal(fresh).get("agent_id"), "the successor is known")
    seat = next(row for row in stand.objects("Participation") if row["id"] == item["participation_id"])
    swapped = stand.ops("ops_replace", "swap", participation_id=seat["id"], expected_version=seat["version"], to=known,
                        transfer=False)
    job, = swapped["assignments"]
    stand.until(lambda: next((row for row in stand.objects("Assignment")
                              if row["id"] == job and row["status"] in ("accepted", "started")), None), "the successor accepts", 40)
    stand.close(item["session_id"])
    stand.close(fresh)
