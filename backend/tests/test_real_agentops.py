"""AgentOps with the real Claude Code and Codex: an agent launches others, and each receives its assignment.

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
EXPECTED_WORKSPACE = {"project": "project", "copy": "worktree", "folder": "directory", "ready": "existing"}
RETRY_INTERNAL_FIELDS = ("fields", "directory_identity", "model_source", "cli_source")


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
    """Ready means able to work: the agent sees Slightly Parallel's tools and starts when its brief arrives."""
    lead, name = stand.lead, f"{place}-{cli}"
    answers_before = len(stand.agents.answers)
    if place in ("project", "copy"):
        stand.until(lambda: "Done." in stand.screen(lead["terminal"])
                    and stand.terminal(lead["terminal"]).get("state") == "waiting",
                    "the coordinator is ready", 30)
        answers_before = len(stand.agents.answers)
        plan = "spawn_" + place + cli[:2]
        role = lead["role_id"] if place == "project" else "worker"
        stand.agents.plans[plan] = [
            ("team_spawn", {"team_id": lead["team_id"], "name": name, "cli": cli, "role": role, "goal": "Check " + name})
        ]
        stand.type(lead["terminal"], "SP-DO:" + plan)
    else:
        if place == "ready":
            (stand.trees / name).mkdir()
        spec = {"key": name, "name": name, "cli": cli, "mode": "new", "start": "go", "goal": "Check " + name,
                "hub_id": lead["hub_id"], "role_id": lead["role_id"], "workspace": PLACES[place](stand, cli)}
        stand.ops("ops_spawn", "spawn-" + name, team_id=lead["team_id"], items=[spec])

    def launched():
        return next((row for row in stand.objects("Item") if row["name"] == name and row["stage"] in ("ready", "failed")), None)

    item = stand.until(launched, name + " is launched or refused", 60)
    if place in ("project", "copy"):
        stand.until(lambda: any(f'"slot": "{name}"' in a for a in stand.agents.answers[answers_before:])
                    and stand.terminal(lead["terminal"]).get("state") == "waiting",
                    "the coordinator finishes team_spawn", 30)
    asked = item["stage"] == "failed" and item.get("session_id")
    if asked:  # A person answers once for a new folder, then reconciles, and only the card can tell them to.
        assert item["reason_code"] == "cli_asks_trust", (item.get("reason"), stand.screen(asked))
        assert stand.trust(asked), stand.screen(asked)
        stand.until(lambda: stand.terminal(asked).get("agent_id"), name + " is known after the answer", 25)
        current = stand.item(item["id"])
        retry_spec = {k: v for k, v in current["parameters"].items() if k not in RETRY_INTERNAL_FIELDS}
        item = stand.ops("ops_spawn", "again-" + name, team_id=lead["team_id"], retry=item["id"],
                         expected_version=current["version"], items=[retry_spec])["items"][0]
    assert item["stage"] == "ready", (item.get("reason"), stand.screen(item["session_id"]) if item.get("session_id") else "")
    seat = next(row for row in stand.objects("Participation") if row["id"] == item["participation_id"])
    workspace = next(row for row in stand.objects("Workspace") if row["id"] == seat["workspace_id"])
    assert workspace["workspace_type"] == EXPECTED_WORKSPACE[place]

    def taken():
        if not stand.agents.tools.get(item["session_id"], 0):
            return None
        return next((job for job in stand.objects("Assignment")
                     if job["participation_id"] == seat["id"] and job["status"] == "started"), None)

    try:
        stand.until(taken, name + " starts its assignment", 40)
    finally:
        tools = stand.agents.tools.get(item["session_id"], 0)
        print(f"{name}: {tools} Slightly Parallel tools", flush=True)
        stand.close(item["session_id"])
    assert tools


def test_a_new_agent_takes_over_the_assignment(stand):
    """The seat passes to an agent opened by hand, and receiving the handover marks it accepted."""
    lead = stand.lead
    item = stand.ops("ops_spawn", "leaving", team_id=lead["team_id"], items=[{
        "key": "leaving", "name": "Nova", "cli": "claude-code", "mode": "new", "start": "go", "goal": "Hand this over",
        "hub_id": lead["hub_id"], "role_id": lead["role_id"], "workspace": {"type": "project"}}])["items"][0]
    assert item["stage"] == "ready", item.get("reason")
    fresh = None
    try:
        fresh = stand.open("claude 'SP-DO:hello'")
        known = stand.until(lambda: stand.terminal(fresh).get("agent_id"), "the successor is known")
        seat = next(row for row in stand.objects("Participation") if row["id"] == item["participation_id"])
        swapped = stand.ops("ops_replace", "swap", participation_id=seat["id"], expected_version=seat["version"],
                            to=known, transfer=False)
        job, = swapped["assignments"]
        stand.until(lambda: next((row for row in stand.objects("Assignment")
                                  if row["id"] == job and row["status"] in ("accepted", "started")), None),
                    "the successor accepts", 40)
    finally:
        stand.close(item["session_id"])
        if fresh is not None:
            stand.close(fresh)
