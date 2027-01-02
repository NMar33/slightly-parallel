"""The coordinator's tools: start agents, replace one, end one, and the one tool for the rest. Real Git, an
invented CLI, the real journal."""
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import app_settings, msgdeliver
from backend.agentops import (check_bot, context_use, contract as c, delivery, spawn, team_actions, team_control,
                              team_digest, team_models, tools)
from backend.agentops.spawn_terminal import Unavailable
from backend.agentops.store import Store
from tests.conftest import make_chat
from tests.test_agentops_commands import page  # noqa: F401
from tests.test_agentops_context import spend
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import call
from tests.test_agentops_team_messages import (  # noqa: F401
    SESSIONS, SOL, VEGA, commit, git, judge, records, refused as refused_message, say, team, unread)


class CLI:
    """Each launch is a new chat of its own."""
    def __init__(self, root):
        self.root, self.opened, self.briefs, self.fail = root, [], {}, False

    def check(self, *_):
        pass

    def open(self, sid, project, name, directory, cli, model, reasoning=""):
        if self.fail:
            raise Unavailable("CLI missing")
        self.opened.append(SimpleNamespace(name=name, directory=directory, cli=cli, model=model, reasoning=reasoning))

    def identify(self, sid, project, cli):
        agent = f"ag-000001{len(self.opened):02x}"
        make_chat(self.root, project, agent, [], session_ref=agent, tool=cli)
        return c.Agent(agent_id=agent, session_ref=agent, home=project)

    def confirm(self, agent, sid):
        pass

    def brief(self, actor, agent, item_id, text):
        self.briefs[agent.agent_id] = text
        return "msg_00000001", True


@pytest.fixture
def cli(team, monkeypatch):  # noqa: F811
    made = CLI(team.root)
    monkeypatch.setattr(spawn, "Terminal", lambda *_: made)
    return made


def do(team, run, key, agent=ATLAS, **body):  # noqa: F811
    return run(team.view, agent, {"project": "app", "request_id": key, "session_id": SESSIONS[agent], **body},
               hub=None, api_url="")


def start(team, key, **body):  # noqa: F811
    return do(team, team_actions.run_spawn, key, **body)["agents"]


def control(team, key, **body):  # noqa: F811
    return do(team, team_control.run, key, **body)


def status(run, *args, **body):
    with pytest.raises(HTTPException) as caught:
        run(*args, **body)
    return caught.value.status_code


def seated(team):  # noqa: F811
    names = {hub.id: hub.name for hub in records(team, c.Hub)}
    return {names[seat.hub_id]: seat.agent_id for seat in records(team, c.Participation) if not seat.left_at}


# -- team_spawn ----------------------------------------------------------------------

def test_a_writer_gets_a_copy_and_the_critic_and_a_reader_does_not(team, cli):  # noqa: F811
    frontend, historian = start(team, "two", agents=[
        {"name": "frontend", "goal": "Draw it", "model": "opus", "reasoning": "ultra"}, {"role": "historian"}])
    assert (frontend["slot"], frontend["role"], frontend["status"], frontend["reviewer"]) == (
        "frontend", "worker", "ready", "critic")
    assert (frontend["cli"], frontend["model"], frontend["reasoning"]) == ("claude-code", "opus", "max")
    assert frontend["branch"] and git(frontend["worktree"], "rev-parse", "HEAD") == git(team.repo, "rev-parse", "HEAD")
    assert historian["slot"] == "historian" and "worktree" not in historian
    brief = cli.briefs[frontend["agent_id"]]
    assert "Draw it" in brief and 'kind: "submit"' in brief and "Accept" not in brief and "my_role" not in brief
    job, = records(team, c.Assignment)
    assert job.status == "started" and job.started_at


def test_a_launched_worker_hands_over_at_once(team, cli, monkeypatch):  # noqa: F811
    row, = start(team, "one", name="frontend", goal="Draw it")
    commit(Path(row["worktree"]), "drawn.txt")
    monkeypatch.setitem(SESSIONS, row["agent_id"], row["agent_id"])
    sent = say(team, row["agent_id"], "submit")
    assert (sent["slot"], sent["round"]) == ("critic", 1)


def test_the_same_request_starts_nobody_twice(team, cli):  # noqa: F811
    first = start(team, "same", role="critic")
    assert first[0]["slot"] == "critic-2"
    assert start(team, "same", role="critic") == first and len(cli.opened) == 1


def test_a_critic_that_comes_last_is_linked_too(team, cli):  # noqa: F811
    with Store.open(team.root, "operator", team.view, write=True) as store:
        store.edit(store.get(c.Hub, team.ids["critic"]), "off", purpose="consult")
    row, = start(team, "worker", name="frontend")
    assert "reviewer" not in row
    start(team, "critic", role="critic", name="judge")
    edges = {(edge.from_hub, edge.to_hub) for edge in records(team, c.Connection)}
    names = {hub.name: hub.id for hub in records(team, c.Hub)}
    assert edges == {(names["backend"], names["judge"]), (names["frontend"], names["judge"])}
    start(team, "second", role="critic", name="other")
    assert len(records(team, c.Connection)) == 2


def test_only_a_coordinator_starts_agents_and_a_taken_name_is_refused(team, cli):  # noqa: F811
    assert status(do, team, team_actions.run_spawn, "no", agent=NOVA, name="mine") == 403
    assert status(start, team, "taken", name="BACKEND") == 409
    assert status(start, team, "both", name="x", agents=[{"name": "y"}]) == 422
    assert status(start, team, "pool", agents=[{"name": "y", "pool": "backend"}]) == 422
    assert cli.opened == []


def test_a_coordinator_without_a_team_gets_one(world, cli, team):  # noqa: F811
    call(world, "ops_access", "right", to=SOL, grant={"scope": {"projects": ["app"]}, "actions": ["graph", "spawn", "create_resource"]})
    row, = do(team, team_actions.run_spawn, "first", agent=SOL, role="historian")["agents"]
    assert row["status"] == "ready"
    made, = (t for t in records(team, c.Team) if t.id != team.id)
    lead, = (h for h in records(team, c.Hub) if h.team_id == made.id and h.purpose == "coordinate")
    assert any(p.hub_id == lead.id and p.agent_id == SOL for p in records(team, c.Participation))


@pytest.mark.parametrize(("model", "cli_name", "found"), [
    ("opus", "", {"cli": "claude-code", "model": "opus"}),
    ("claude-opus-5-6", "", {"cli": "claude-code", "model": "claude-opus-5-6"}),
    ("gpt-6.1-sol", "", {"cli": "codex", "model": "gpt-6.1-sol"}),
    ("codex", "", {"cli": "codex"}), ("agy", "", {"cli": "antigravity"}),
    ("openai/gpt-6-luna", "", {"cli": "opencode", "model": "openai/gpt-6-luna"}),
    ("fast", "", {"tier": "fast"}), ("", "", {}), ("", "codex", {"cli": "codex"}),
    ("astra", "", {"cli": "codex", "model": "gpt-6-astra"}), ("luna", "", {"cli": "codex", "model": "gpt-6-luna"}),
])
def test_a_model_says_its_cli(tmp_path, model, cli_name, found):
    view = SimpleNamespace(data_root=tmp_path, agents=lambda: [
        {"tool": "codex", "model": "gpt-5-astra", "last_active": "2026-01-01T00:00:00"},
        {"tool": "codex", "model": "gpt-6-astra", "last_active": "2026-12-01T00:00:00"}])
    settings = c.ProjectSettings(id="aops_1", project="app", tiers={"fast": {"cli": "codex", "model": "gpt-6-luna"}})
    assert team_models.resolve(view, settings, model, cli_name) == found


def test_an_unknown_model_is_refused_not_guessed(tmp_path):
    view = SimpleNamespace(data_root=tmp_path, agents=lambda: [])
    for model, cli_name in (("zephyr", ""), ("helium", ""), ("opus", "vim")):
        assert status(team_models.resolve, view, None, model, cli_name) == 422


@pytest.mark.parametrize(("name", "wanted", "taken"), [
    ("claude-code", "ultra", "max"), ("codex", "ultra", "ultra"), ("codex", "High", "high"), ("opencode", "high", ""),
    ("claude-code", "minimal", "low"), ("claude-code", "", "")])
def test_the_effort_fits_the_cli(name, wanted, taken):
    assert team_models.effort(name, wanted) == taken


# -- team_replace and stop -----------------------------------------------------------

def replace(team, key, **body):  # noqa: F811
    return do(team, team_actions.run_replace, key, **body)


def test_a_successor_goes_on_from_the_last_commit(team, cli, monkeypatch):  # noqa: F811
    say(team, ATLAS, "task", "Build it", to="backend")
    done = commit(team.copy, "one.txt")
    row = replace(team, "swap", slot="backend")
    assert row["replaced"] and row["slot"] == "backend" and seated(team)["backend"] == row["agent_id"]
    assert git(row["worktree"], "rev-parse", "HEAD") == done and row["worktree"] != str(team.copy)
    assert "Build it" in cli.briefs[row["agent_id"]]
    assert [w.status for w in records(team, c.Work)] == ["open"]
    assert replace(team, "swap", slot="backend")["agent_id"] == row["agent_id"] and len(cli.opened) == 1
    monkeypatch.setitem(SESSIONS, row["agent_id"], row["agent_id"])
    commit(Path(row["worktree"]), "two.txt")
    say(team, row["agent_id"], "submit")
    asked = unread(team, VEGA)[-1]
    assert "one.txt" in asked and "two.txt" in asked


def test_a_failed_launch_keeps_the_old_agent(team, cli):  # noqa: F811
    say(team, ATLAS, "task", "Build it", to="backend")
    cli.fail = True
    row = replace(team, "swap", slot="backend")
    assert row["replaced"] is False and row["status"] == "failed"
    assert seated(team)["backend"] == NOVA
    assert [job.status for job in records(team, c.Assignment)] == ["started"]


def test_uncommitted_work_needs_force(team, cli):  # noqa: F811
    (team.copy / "loose.txt").write_text("x", encoding="utf-8")
    assert status(replace, team, "swap", slot="backend") == 409
    assert status(control, team, "stop", op="stop", slot="backend") == 409
    assert seated(team)["backend"] == NOVA and cli.opened == []
    assert replace(team, "forced", slot="backend", force=True)["replaced"]
    assert (team.copy / "loose.txt").exists()


def test_a_replaced_critic_hands_its_review_to_the_next(team, cli, monkeypatch):  # noqa: F811
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    row = replace(team, "swap", slot="critic")
    monkeypatch.setitem(SESSIONS, row["agent_id"], row["agent_id"])
    assert refused_message(team, VEGA, "pass", "Good").status_code in (403, 409)
    delivery.retry(team.view)
    assert judge(team, row["agent_id"], "pass", "Good")["status"] == "passed"


def test_stop_ends_the_seat_its_work_and_its_copy(team, cli):  # noqa: F811
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    assert control(team, "stop", op="stop", slot="backend")["status"] == "stopped"
    assert "backend" not in seated(team)
    assert [w.status for w in records(team, c.Work)] == ["cancelled"]
    assert all(place.writer_id is None for place in records(team, c.Workspace))
    assert team.copy.is_dir()


def test_an_old_request_never_removes_who_sits_there_now(team, cli):  # noqa: F811
    say(team, ATLAS, "task", "Build it", to="backend")
    first = replace(team, "one", slot="backend")
    second = replace(team, "two", slot="backend")
    assert replace(team, "one", slot="backend")["agent_id"] == first["agent_id"]
    assert seated(team)["backend"] == second["agent_id"] and len(cli.opened) == 2
    assert [w.status for w in records(team, c.Work)] == ["open"]


def test_an_idle_place_is_replaced_again_and_again(team, cli):  # noqa: F811
    rows = [replace(team, f"r{n}", slot="backend") for n in range(3)]
    assert [row["branch"] for row in rows] == ["work/nova-r2", "work/nova-r3", "work/nova-r4"]


def limited(team, *actions):  # noqa: F811
    """Sol arranges this team with these rights alone."""
    call(team.view, "ops_access", "limited", to=SOL, grant={
        "scope": {"projects": ["app"], "team_ids": [team.id]}, "actions": list(actions)})


def test_handing_over_open_work_needs_the_transfer_right(team, cli):  # noqa: F811
    limited(team, "graph", "spawn", "create_resource")
    say(team, ATLAS, "task", "Build it", to="backend")
    assert status(do, team, team_actions.run_replace, "swap", agent=SOL, team_id=team.id, slot="backend") == 403
    assert seated(team)["backend"] == NOVA and cli.opened == []


def test_stop_gives_nobody_a_branch_without_the_right(team, cli):  # noqa: F811
    limited(team, "graph")
    row, = start(team, "one", name="frontend")
    do(team, team_control.run, "stop", agent=SOL, team_id=team.id, op="stop", slot="frontend")
    assert {r.owner for r in records(team, c.Resource)} == {row["agent_id"]}


def test_a_successor_without_its_brief_does_not_push_the_old_one_out(team, cli, monkeypatch):  # noqa: F811
    say(team, ATLAS, "task", "Build it", to="backend")

    def broken(*_):
        raise OSError

    monkeypatch.setattr(cli, "brief", broken)
    row = replace(team, "swap", slot="backend")
    assert (row["replaced"], row["status"]) == (False, "failed") and row["reason"]
    assert seated(team)["backend"] == NOVA
    assert [w.status for w in records(team, c.Work)] == ["open"]


def test_a_copy_that_is_gone_goes_on_from_its_branch(team, cli):  # noqa: F811
    done = commit(team.copy, "one.txt")
    team.copy.rename(team.copy.parent / "moved")
    row = replace(team, "swap", slot="backend")
    assert row["replaced"] and git(row["worktree"], "rev-parse", "HEAD") == done


# -- team_control ----------------------------------------------------------------------

def test_help_names_every_op_and_field(team):  # noqa: F811
    words = control(team, "h", op="help")["help"]
    for op, fields in tools.CONTROL.items():
        assert op == "help" or f"`{op}`" in words
        assert all(field in words for field in fields), op


def test_an_unknown_op_or_field_changes_nothing(team):  # noqa: F811
    assert status(control, team, "a", op="resolve") == 422
    assert status(control, team, "b", op="route", slot="backend", to="critic", argv=["x"]) == 422


def test_routes_are_drawn_and_removed(team):  # noqa: F811
    for _ in range(2):
        assert control(team, "on", op="route", slot="backend", to="critic")["status"] == "done"
    assert len(records(team, c.Connection)) == 1
    control(team, "off", op="route", slot="backend", to="critic", off=True)
    assert [edge.enabled for edge in records(team, c.Connection)] == [False]


def test_one_more_agent_in_a_place(team, cli):  # noqa: F811
    row, = control(team, "more", op="pool_add", slot="backend")["agents"]
    assert row["slot"] == "backend-2" and row["worktree"]
    hub, = (h for h in records(team, c.Hub) if h.name == "backend")
    assert len([p for p in records(team, c.Participation) if p.hub_id == hub.id]) == 2
    assert control(team, "more", op="pool_add", slot="backend")["agents"] == [row]


def test_the_bounds_of_a_place_and_a_team(team):  # noqa: F811
    control(team, "team", op="policy", context_green=100, context_red=200)
    control(team, "slot", op="policy", slot="backend", context_green=1, context_red=2)
    assert status(control, team, "bad", op="policy", context_green=3, context_red=3) == 422
    with Store.open(team.root, "operator", team.view) as store:
        row, hub = store.get(c.Team, team.id), store.get(c.Hub, team.ids["backend"])
        assert context_use.policy(store, "app", row).green == 100
        assert context_use.policy(store, "app", row, hub).red == 2


def test_a_worker_arranges_nothing(team, cli):  # noqa: F811
    for key, body in enumerate(({"op": "policy", "context_green": 1, "context_red": 2}, {"op": "stop", "slot": "critic"},
                                {"op": "route", "slot": "backend", "to": "critic"}, {"op": "compact", "slot": "critic"},
                                {"op": "check_bot", "slot": "tests", "argv": ["true"]},
                                {"op": "team", "action": "archive"}, {"op": "pool_add", "slot": "critic"})):
        assert status(do, team, team_control.run, f"k{key}", agent=NOVA, **body) == 403, body
    assert seated(team) == {"Lead": ATLAS, "backend": NOVA, "critic": VEGA} and cli.opened == []


def test_a_compact_is_typed_once_and_a_cold_one_needs_force(team, monkeypatch):  # noqa: F811
    typed = []
    monkeypatch.setattr(msgdeliver, "type_command", lambda root, agent, text: (typed.append((agent, text)), (True, ""))[1])
    from datetime import timedelta
    spend(team.root, NOVA, (300_000, False), ago=timedelta(hours=2))
    assert status(control, team, "cold", op="compact", slot="backend") == 409 and typed == []
    assert control(team, "forced", op="compact", slot="backend", force=True)["status"] == "sent"
    spend(team.root, NOVA, (300_000, False))
    assert status(control, team, "lines", op="compact", slot="backend", focus="a\n/exit") == 422
    assert status(control, team, "other", op="compact", slot="backend", focus="Keep the plan") == 422    # Nova is Codex.
    assert typed == [(NOVA, "/compact")]
    monkeypatch.setattr(msgdeliver, "type_command", lambda *_: (False, "the agent is working"))
    assert status(control, team, "busy", op="compact", slot="backend") == 409


# -- check_bot ---------------------------------------------------------------------------

def settle(team):  # noqa: F811
    """Until no check is open. Each round waits for the commands themselves, never for a time."""
    while True:
        check_bot.tick(team.view)
        for one in list(check_bot._running.values()):
            assert one.thread
            one.thread.join()
        with Store.open(team.root, "operator", team.view) as store:
            bots = {hub.id for hub in store.all(c.Hub) if hub.purpose == "check"}
            if not any(r.to_hub in bots and r.status in ("queued", "assigned") for r in store.all(c.Request)):
                return


def bot(team, code, **more):  # noqa: F811
    return control(team, "bot", op="check_bot", slot="tests", argv=[sys.executable, "-c", code], **more)


def test_a_check_runs_before_the_critic(team):  # noqa: F811
    bot(team, "import os; assert os.path.exists('one.txt')")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    assert say(team, NOVA, "submit")["slot"] == "tests"
    assert unread(team, VEGA) == []
    settle(team)
    assert "one.txt" in unread(team, VEGA)[0]
    judge(team, VEGA, "pass", "Good")
    assert unread(team, ATLAS)[-1].startswith("Every check passed.")


def test_a_failed_check_goes_back_with_the_end_of_its_output(team):  # noqa: F811
    bot(team, "print('x' * 9000); print('two tests failed'); raise SystemExit(3)")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    unread(team, NOVA)
    settle(team)
    told, = unread(team, NOVA)
    assert "exit code 3" in told and "two tests failed" in told and len(told) < 6000
    assert unread(team, VEGA) == []
    commit(team.copy, "two.txt")
    assert say(team, NOVA, "submit")["slot"] == "tests"


@pytest.mark.parametrize(("argv", "limit", "words"), [
    ([sys.executable, "-c", "import time; time.sleep(60)"], 1, "stopped after 1 s"),
    (["no-such-program-here"], None, "did not start")])
def test_a_broken_check_is_the_coordinators_to_settle(team, argv, limit, words):  # noqa: F811
    control(team, "bot", op="check_bot", slot="tests", argv=argv, **({"timeout_s": limit} if limit else {}))
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    settle(team)
    assert words in unread(team, ATLAS)[-1]


def test_a_check_cut_by_a_restart_runs_again(team, monkeypatch):  # noqa: F811
    bot(team, "pass")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    with monkeypatch.context() as stopped:
        stopped.setattr(check_bot, "run", lambda *_: None)
        say(team, NOVA, "submit")
        check_bot.tick(team.view)
    assert len(check_bot._running) == 1
    check_bot._running.clear()
    settle(team)
    outcomes = [a.outcome for a in records(team, c.Attempt) if a.executor == check_bot.ACTOR]
    assert sorted(outcomes) == ["lost", "pass"]


def test_a_check_takes_a_list_and_never_a_shell_line(team):  # noqa: F811
    for argv in ("pytest -q", [], [1], [""]):
        assert status(control, team, "x", op="check_bot", slot="tests", argv=argv) == 422
    assert status(control, team, "y", op="check_bot", slot="critic", argv=["true"]) == 409


# -- team_status ---------------------------------------------------------------------------

def test_the_digest_is_short_and_says_who_does_what(team):  # noqa: F811
    say(team, ATLAS, "task", "Build it\nwith many\nlines", to="backend")
    sha = commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    spend(team.root, NOVA, (450_000, False))
    context_use._kept.clear()
    body = {"project": "app", "session_id": "Atlas"}
    shown = team_digest.read(team.view, ATLAS, body)
    row, = (r for r in shown["slots"] if r["slot"] == "backend")
    assert (row["status"], row["goal"], row["branch"], row["sha"]) == ("started", "Build it", "work/nova", sha)
    assert row["context"] == {"tokens": 450_000, "zone": "yellow", "cache_cold": False}
    assert [(r["from"], r["to"], r["round"]) for r in shown["reviews"]] == [("backend", "critic", 1)]
    assert shown["me"]["slots"] == ["Lead"] and "full" not in shown
    assert team_digest.read(team.view, ATLAS, body | {"full": True})["full"]["objects"]


def test_members_see_one_team_tool_and_a_coordinator_all(team, cli):  # noqa: F811
    assert team_digest.tools(team.view, ATLAS, "") is None
    assert team_digest.tools(team.view, NOVA, "") == team_digest.tools(team.view, VEGA, "") == ["team_status"]
    assert team_digest.tools(team.view, SOL, "") is None      # In no team: may be made a coordinator.
    start(team, "one", role="historian")
    item, = records(team, c.Item)
    assert team_digest.tools(team.view, "", item.session_id) == ["team_status"]


def test_the_mode_switch_stops_it_all(team):  # noqa: F811
    from backend.agent_roles import SETTING
    app_settings.save(team.root, {SETTING: False})
    assert refused_message(team, ATLAS, "task", "x", to="backend").status_code == 409


# -- the routes ------------------------------------------------------------------------------

def test_the_page_sends_what_was_agreed(team, page, monkeypatch):  # noqa: F811
    typed = []
    monkeypatch.setattr(msgdeliver, "type_command", lambda root, agent, text: (typed.append(text), (True, ""))[1])
    for path in ("team_control", "ops_control"):
        answer = page.post(f"/api/agentops/{path}", json={
            "project": "app", "op": "policy", "team_id": team.id, "slot": None, "context_green": 10, "context_red": 20})
        assert answer.status_code == 200, answer.text
        assert answer.json()["context_policy"] == {"green": 10, "red": 20}
    whole = page.post("/api/agentops/team_control", json={
        "project": "app", "op": "policy", "context_green": 30, "context_red": 40})
    assert whole.status_code == 200, whole.text
    sent = page.post("/api/agentops/team_control", json={"project": "app", "op": "compact", "team_id": team.id, "slot": "backend"})
    assert sent.status_code == 200 and typed == ["/compact"]
    role = page.post("/api/agentops/team_control", json={
        "project": "app", "op": "role", "team_id": team.id, "slot": "backend", "role": "worker"})
    assert role.status_code == 200, role.text


def test_an_agent_reaches_the_tools_through_its_client(team, page, cli, monkeypatch):  # noqa: F811
    from backend import mcp
    from tests.test_codex_identity import _Api

    def client(agent):
        made = mcp.Translator(_Api(page), cwd=str(team.root))
        monkeypatch.setattr(made, "_ask_identity", lambda: {
            "agent_id": agent, "session_id": SESSIONS[agent], "project": "app", "identity_source": "thread"})
        made.ensure()
        return made

    lead, worker = client(ATLAS), client(NOVA)
    listed = {made: {t["name"] for t in made._tool_definitions() if t["name"].startswith("team_")} for made in (lead, worker)}
    assert listed == {lead: {"team_status", "team_spawn", "team_replace", "team_control"}, worker: {"team_status"}}
    assert lead.call("team_spawn", {"role": "historian"})["agents"][0]["status"] == "ready"
    assert "route" in lead.call("team_control", {"op": "help"})["help"]
    assert lead.read_resource("sp://team-control")[0] == tools.CONTROL_GUIDE
    assert worker.call("team_status", {})["me"]["slots"] == ["backend"]
    with pytest.raises(mcp.ApiError, match="403"):
        worker.call("team_spawn", {"role": "critic"})
    with pytest.raises(mcp.ApiError, match="does not take"):
        lead.call("team_control", {"op": "stop", "slot": "backend", "argv": ["x"]})
    with pytest.raises(mcp.ApiError, match="unknown tool"):
        lead.call("ops_read", {})


def test_an_idle_round_opens_the_journal_once(team, monkeypatch):  # noqa: F811
    delivery.retry(team.view)
    opened, original = [], Store.open.__func__
    monkeypatch.setattr(Store, "open", classmethod(lambda cls, *a, **k: opened.append(k) or original(cls, *a, **k)))
    delivery.retry(team.view)
    assert opened == [{}]


@pytest.mark.parametrize(("idle", "sent", "answer", "kept"), [
    (True, True, (True, ""), True), (True, False, (False, "busy"), False), (False, None, (False, msgdeliver.WHY_WORKING), None)])
def test_a_line_is_typed_only_into_an_idle_terminal(tmp_path, monkeypatch, idle, sent, answer, kept):
    calls = []
    (tmp_path / "terminal").mkdir()
    monkeypatch.setattr(msgdeliver, "terminal_of", lambda *_: "t00000001")
    monkeypatch.setattr(msgdeliver, "_check", lambda root, agent, idle_only: (
        ("t00000001", {"id": "%1"}, "") if idle and idle_only else ("", None, msgdeliver.WHY_WORKING)))
    monkeypatch.setattr(msgdeliver, "_submit_checked", lambda *a, idle_only: (sent, "" if sent else "busy"))
    monkeypatch.setattr(msgdeliver.termlib, "tmux", lambda root, *args, **more: (
        calls.append((args[0], more.get("input"))), SimpleNamespace(returncode=0))[1])
    assert msgdeliver.type_command(tmp_path, NOVA, "/compact") == answer
    assert calls == ([] if kept is None else [("load-buffer", "/compact")] + ([] if kept else [("delete-buffer", None)]))


def test_a_route_turned_off_stays_off_and_readers_get_none(team, cli):  # noqa: F811
    control(team, "on", op="route", slot="backend", to="critic")
    control(team, "off", op="route", slot="backend", to="critic", off=True)
    row, = start(team, "one", role="historian")
    assert "reviewer" not in row and [edge.enabled for edge in records(team, c.Connection)] == [False]


def test_a_route_to_a_check_keeps_the_critic(team):  # noqa: F811
    bot(team, "pass")
    control(team, "route", op="route", slot="backend", to="tests")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    assert say(team, NOVA, "submit")["slot"] == "tests"
    settle(team)
    assert unread(team, ATLAS) == [] and len(unread(team, VEGA)) == 1


def test_a_check_sees_the_commit_and_nothing_else(team):  # noqa: F811
    """Loose files, a later edit and what the check writes itself stay out of the verdict and of the author's copy."""
    bot(team, "import os; assert open('one.txt').read() == 'one.txt\\n'; assert not os.path.exists('fix.txt'); "
              "open('made.txt', 'w').close()")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    (team.copy / "one.txt").write_text("edited", encoding="utf-8")
    (team.copy / "fix.txt").write_text("x", encoding="utf-8")
    settle(team)
    assert len(unread(team, VEGA)) == 1 and not (team.copy / "made.txt").exists()
    assert git(team.repo, "worktree", "list").count("\n") == 1


def test_a_replaced_commits_check_is_stopped_before_the_next(team, tmp_path, monkeypatch):  # noqa: F811
    log, running = tmp_path / "log", threading.Event()
    bot(team, "import os, time; time.sleep(0 if os.path.exists('two.txt') else 600); "
              f"open({str(log)!r}, 'a').write('done ')")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    remember = check_bot.remember
    monkeypatch.setattr(check_bot, "remember", lambda *a: (remember(*a), running.set()))
    check_bot.tick(team.view)
    running.wait()
    commit(team.copy, "two.txt")
    say(team, NOVA, "submit")
    settle(team)
    assert log.read_text() == "done " and len(unread(team, VEGA)) == 1


def test_a_check_is_turned_off_only_when_it_is_idle(team):  # noqa: F811
    bot(team, "pass")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    assert status(control, team, "off", op="check_bot", slot="tests", off=True) == 409
    settle(team)
    control(team, "off2", op="check_bot", slot="tests", off=True)
    assert control(team, "on", op="check_bot", slot="tests", argv=["true"])["status"] == "done"


def test_a_check_turned_off_leaves_the_line_open(team):  # noqa: F811
    bot(team, "pass")
    control(team, "route", op="route", slot="backend", to="tests")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    assert say(team, NOVA, "submit")["slot"] == "tests"
    settle(team)
    judge(team, VEGA, "changes", "More")
    control(team, "off", op="check_bot", slot="tests", off=True)
    commit(team.copy, "two.txt")
    sent = say(team, NOVA, "submit")
    assert (sent["slot"], sent["status"]) == ("critic", "assigned")


def test_no_name_goes_around_the_checks_or_the_critic(team):  # noqa: F811
    bot(team, "pass")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    assert say(team, NOVA, "submit", to="coordinator")["slot"] == "tests"
    settle(team)
    assert unread(team, ATLAS) == [] and len(unread(team, VEGA)) == 1


def test_a_repeated_stop_never_reaches_the_next_agent(team, cli):  # noqa: F811
    row = replace(team, "swap", slot="backend")
    assert control(team, "halt", op="stop", slot="backend")["agent_id"] == row["agent_id"]
    with Store.open(team.root, "operator", team.view, write=True) as store:
        store.add(c.Participation, "joined", hub_id=team.ids["backend"], agent_id=SOL, session_ref="Sol", joined_at=c.timestamp())
    assert control(team, "halt", op="stop", slot="backend")["agent_id"] == row["agent_id"]
    assert seated(team)["backend"] == SOL
    assert status(control, team, "halt", op="stop", slot="critic") == 409


@pytest.mark.parametrize("cut", [True, False], ids=["the launch died", "it still runs"])
def test_a_successor_whose_brief_never_left_changes_nobody(team, cli, monkeypatch, cut):  # noqa: F811
    """The server stops between the new seat and the brief."""
    from backend.agentops.spawn import Runner

    class Stopped(BaseException):
        pass

    begin = Runner.begin

    def stop(self, operation, **changes):
        begin(self, operation, **changes)
        if operation == "brief":
            raise Stopped

    with monkeypatch.context() as broken:
        broken.setattr(Runner, "begin", stop)
        with pytest.raises(Stopped):
            replace(team, "swap", slot="backend")
    if cut:
        monkeypatch.setattr(Store, "needs_reconciliation", lambda *_: True)
    else:
        monkeypatch.setattr(Store, "needs_reconciliation", lambda *_: False)
    row = replace(team, "swap", slot="backend")
    assert (row["replaced"], row["status"]) == (False, "failed" if cut else "pending")
    hub = team.ids["backend"]
    here = {p.agent_id for p in records(team, c.Participation) if p.hub_id == hub and not p.left_at}
    assert NOVA in here and len(here) == (1 if cut else 2)


def test_a_command_left_by_a_restart_is_ended(tmp_path):
    import json
    import subprocess

    import psutil
    left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    began = psutil.Process(left.pid).create_time()

    def attempt(at):
        return c.Attempt(id="aoat_1", request_id="r", executor="x", round=1, status="started", assigned_at=c.timestamp(),
                         revision=c.Code(repository="app", sha="a" * 40), evidence=json.dumps({"pid": left.pid, "began": at}))

    check_bot.end_leftover(attempt(began - 5))      # The number is another program's now.
    assert left.poll() is None
    check_bot.end_leftover(attempt(began))
    assert left.wait(10) != 0


def test_a_repeated_pause_answers_the_same(team):  # noqa: F811
    for action in ("pause", "archive"):
        first = control(team, action, op="team", action=action)
        assert control(team, action, op="team", action=action) == first


def test_an_agent_launched_to_coordinate_sees_every_tool(team, cli):  # noqa: F811
    start(team, "lead", role="coordinator", name="second")
    item, = records(team, c.Item)
    assert team_digest.tools(team.view, "", item.session_id) is None


def test_the_page_never_stops_whom_it_did_not_show(team, cli, page, monkeypatch):  # noqa: F811
    typed = []
    monkeypatch.setattr(msgdeliver, "type_command", lambda root, agent, text: (typed.append(agent), (True, ""))[1])

    def press(op, seat, slot="backend", **more):
        return page.post("/api/agentops/team_control", json={
            "project": "app", "op": op, "team_id": team.id, "slot": slot, "participation_id": seat, **more})

    shown, = (p.id for p in records(team, c.Participation) if p.agent_id == NOVA)
    assert press("compact", shown).status_code == 200
    assert press("compact", shown, slot="critic").status_code == 409
    row = replace(team, "swap", slot="backend")
    for op in ("stop", "compact"):
        answer = press(op, shown, force=True)
        assert answer.status_code == 409 and answer.json()["reason_code"] == "participation_ended"
    assert seated(team)["backend"] == row["agent_id"] and typed == [NOVA]
    more, = control(team, "more", op="pool_add", slot="backend")["agents"]
    chosen, = (p.id for p in records(team, c.Participation) if p.agent_id == more["agent_id"])
    assert press("stop", None).status_code == 409           # Two sit there: one of them has to be named.
    assert press("stop", chosen).json()["agent_id"] == more["agent_id"]
    assert seated(team)["backend"] == row["agent_id"]
    assert status(control, team, "agent", op="stop", slot="backend", participation_id=chosen) == 422


def test_a_repeated_stop_still_spares_new_uncommitted_work(team, cli, monkeypatch):  # noqa: F811
    """The server stops after the request is tied to Nova and before her terminal is closed."""
    with monkeypatch.context() as broken:
        broken.setattr(team_actions, "close_terminal", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            control(team, "halt", op="stop", slot="backend")
    (team.copy / "draft.txt").write_text("x", encoding="utf-8")
    assert status(control, team, "halt", op="stop", slot="backend") == 409
    assert seated(team)["backend"] == NOVA
    (team.copy / "draft.txt").rename(team.copy.parent / "draft.txt")
    assert control(team, "halt", op="stop", slot="backend")["status"] == "stopped"
    assert "backend" not in seated(team)


def test_a_check_of_a_project_inside_a_repository_runs_in_its_folder(team):  # noqa: F811
    src = team.copy / "src"
    src.mkdir()
    with Store.open(team.root, "operator", team.view, write=True) as store:
        place, = store.all(c.Workspace)
        store.edit(place, "moved", directory=str(src))
    bot(team, "import os; assert os.path.exists('inner.txt') and os.path.exists('../first.txt')")
    say(team, ATLAS, "task", "Build it", to="backend")
    (src / "inner.txt").write_text("x", encoding="utf-8")
    git(team.copy, "add", "src/inner.txt")
    git(team.copy, "commit", "-qm", "inner")
    assert say(team, NOVA, "submit")["slot"] == "tests"
    settle(team)
    assert len(unread(team, VEGA)) == 1


def test_a_consultation_is_no_gate_and_hides_none(team):  # noqa: F811
    bot(team, "pass")
    for to in ("tests", "critic"):
        control(team, "ask " + to, op="route", slot="backend", to=to, type="consult")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    assert say(team, NOVA, "submit")["slot"] == "tests"
    settle(team)
    assert len(unread(team, VEGA)) == 1
    assert {r.rules.id for r in records(team, c.Request)} == {"review"}
    assert judge(team, VEGA, "pass", "Good")["status"] == "passed"
