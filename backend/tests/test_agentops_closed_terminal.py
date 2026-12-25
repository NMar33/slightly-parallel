"""An agent whose terminal was closed has stopped, until it is seen again."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest
from fastapi import HTTPException

from backend import clocktime, msgdeliver, tablink, termlib
from backend.agentops import contract as c, registry_transfer as handoff, spawn_reconcile
from backend.agentops.store import Store
from backend.terminal_hub import TerminalHub
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import call, prepare, setup_team


def moment(seconds):
    return (clocktime.now() + timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def seat(world, monkeypatch):  # noqa: F811
    ids, seat = setup_team(world)
    meta = {"agent_id": ATLAS, "session_ref": "Atlas", "project": "app", "tool": "claude-code", "terminal": "t1",
            "last_active": moment(-60)}
    saved = tablink.chat_meta
    monkeypatch.setattr(tablink, "chat_meta", lambda root, agent: meta if agent == ATLAS else saved(root, agent))
    monkeypatch.setattr(termlib, "running_resume_refs", lambda refs: set())
    monkeypatch.setattr(termlib, "agent_links", lambda *_, **__: {})
    proof = {"exit": True}
    hub = TerminalHub(Mock(), Mock())
    monkeypatch.setattr(hub, "exit_confirmed", lambda *_: proof["exit"])
    monkeypatch.setattr(hub, "confirmed_stopped", lambda *_, **__: False)
    monkeypatch.setattr(hub, "listing", lambda *_, **__: [])

    def known():
        with Store.open(world.data_root, "operator", world) as store:
            place = store.get(c.Participation, seat)
            return handoff.stopped(world.data_root, hub, place, "app", handoff.last_seen(store, place))

    def close(sid="t1"):
        spawn_reconcile.closed(hub, world.data_root, sid, {"id": sid, "backend": "tmux", "server": "42"}, None)

    return SimpleNamespace(view=world, ids=ids, id=seat, meta=meta, proof=proof, hub=hub, known=known, close=close)


def test_a_closed_terminal_is_a_confirmed_stop(seat):
    assert not seat.known()
    seat.close()
    assert seat.known()


@pytest.mark.parametrize("change", ["exit not confirmed", "another terminal", "another session", "helper"])
def test_a_close_that_proves_nothing_is_not_recorded(seat, change):
    if change == "exit not confirmed":
        seat.proof["exit"] = False
    if change == "another session":
        seat.meta["session_ref"] = "Earlier"
    if change == "helper":
        seat.meta["helper"] = True
    seat.close("t2" if change == "another terminal" else "t1")
    seat.meta.update(session_ref="Atlas", helper=False)
    assert not seat.known()


def test_a_later_turn_cancels_the_record(seat):
    seat.close()
    seat.meta["last_active"] = moment(2)
    assert not seat.known()
    seat.meta.update(last_active=moment(-60), pending_started=moment(300))
    assert not seat.known()
    seat.meta.update(last_active="yesterday", pending_started="")
    assert not seat.known()


def test_a_chat_continued_anywhere_is_not_stopped_even_before_its_first_prompt(seat, monkeypatch):
    seat.close()
    monkeypatch.setattr(termlib, "running_resume_refs", lambda refs: refs & {"Atlas"})
    assert not seat.known()
    # The same for a terminal put to sleep, whose chat was continued elsewhere.
    monkeypatch.setattr(seat.hub, "confirmed_stopped", lambda *_, **__: True)
    assert not seat.known()


def test_operator_input_and_a_close_count_in_their_order(seat):
    def note(fact):
        with Store.open(seat.view.data_root, "operator", seat.view, write=True) as store:
            store.add(c.Observation, "note", source="cli", at=c.timestamp(), external_id=seat.id, fact=fact)

    note(handoff.OPERATOR_INPUT)
    seat.close()
    assert seat.known()
    note(handoff.OPERATOR_INPUT)
    assert not seat.known()


def test_a_busy_journal_does_not_stop_a_close(seat, monkeypatch, caplog):
    monkeypatch.setattr(spawn_reconcile, "closed_launch", lambda *_: (_ for _ in ()).throw(OSError("busy")))
    seat.close()
    assert seat.known() and "closed terminal" in caplog.text


def test_the_replacement_preview_shows_it(seat):
    from backend.agentops import commands

    body = {"project": "app", "request_id": "look", "participation_id": seat.id, "expected_version": 1, "to": NOVA,
            "transfer": False, "preview": True}
    assert commands.run(seat.view, "operator", "ops_replace", body, hub=seat.hub)["session_stopped"] is None
    seat.close()
    assert commands.run(seat.view, "operator", "ops_replace", body, hub=seat.hub)["session_stopped"] is True


def test_an_access_preview_lists_a_grant_once(world):  # noqa: F811
    setup_team(world)
    shown = call(world, "ops_access", "look", to=ATLAS, preview=True, grant={"scope": {"projects": ["app"]}, "actions": ["graph"]})
    assert len(shown["grants"]) == 1
    assert [row["type"] for row in shown.get("changes", [])].count("Grant") == 1


def test_registry_is_needed_only_where_the_workspace_is(world):  # noqa: F811
    from backend.agentops import access

    ids, _ = setup_team(world)
    with Store.open(world.data_root, "operator", world) as store:
        team = store.get(c.Hub, ids["Vega"]).team_id
        with pytest.raises(HTTPException) as refused:
            access.require(store, "app", "transfer", team_id=team)
    assert refused.value.detail["reason"] == "Registry is off in app"


def test_the_folder_goes_over_only_after_a_confirmed_close(seat, monkeypatch):
    from backend.agentops import commands

    prepare(seat.view, seat.ids, seat.id, "Atlas")
    call(seat.view, "ops_config", "config", settings={"registry": True})
    with Store.open(seat.view.data_root, "operator", seat.view, write=True) as store:
        folder = store.add(c.Resource, "register", project="app", kind="directory", address="/trees/Vega", creator="operator",
                           owner="operator", purpose="Search", created_at=c.timestamp(), status="active")
        place = store.add(c.Workspace, "existing", project="app", workspace_type="existing", directory="/trees/Vega",
                          shared=[folder.id], writer_id=ATLAS)
        store.edit(store.get(c.Participation, seat.id), "ready", workspace_id=place.id)
        store.add(c.Use, "ready", resource_id=folder.id, workspace_id=place.id, agent_id=ATLAS)

    def replace(key, **more):
        return commands.run(seat.view, "operator", "ops_replace", {
            "project": "app", "request_id": key, "participation_id": seat.id, "expected_version": 2, "workspace_version": 1,
            "to": NOVA, **more}, hub=seat.hub)

    shown = replace("look", preview=True)
    assert shown["stop_required"] and shown["next_step_code"] == "use_separate_copy"
    seat.close()
    running = {"Atlas"}
    monkeypatch.setattr(termlib, "running_resume_refs", lambda refs: refs & running)
    assert replace("again", preview=True)["session_stopped"] is False
    with pytest.raises(HTTPException) as refused:  # The page offers no button here. The server refuses by itself.
        replace("early")
    assert refused.value.status_code == 409 and refused.value.detail["reason"] == "Stop unconfirmed"
    running.clear()
    shown = replace("ready", preview=True)
    assert shown["session_stopped"] and shown["next_step"] is None and "next_step_code" not in shown
    replace("move")
    with Store.open(seat.view.data_root, "operator", seat.view) as store:
        assert store.get(c.Workspace, place.id).writer_id == NOVA


@pytest.fixture
def shell(seat, monkeypatch):
    """The agent left its CLI with /exit, and the terminal's shell stays open."""
    kept = {"id": "t1", "backend": "tmux", "server": "42"}
    # The terminal keeps the agent's id after the agent left.
    row = kept | {"state": "shell", "program": "bash", "agent_id": ATLAS, "idle_shell": True, "project": "app"}
    tabs = {"t1": kept}
    monkeypatch.setattr(termlib, "get", lambda _root, sid, **_: tabs.get(sid))
    monkeypatch.setattr(termlib, "close", lambda _root, sid: tabs.pop(sid))
    monkeypatch.setattr(seat.hub, "listing", lambda *_, **__: [row] if tabs else [])
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: {"t1": {"pid": "42", "dead": False}})
    here = {"why": "the program the chat ran in has quit"}

    def occupant(_root, agent, pid):
        assert (agent, pid) == (ATLAS, 42)
        if here["why"] is None:
            raise OSError("no process table")
        return here["why"]

    monkeypatch.setattr(msgdeliver, "occupant_why", occupant)
    here["jobs"] = 1

    class Shell:
        def __init__(self, pid):
            assert pid == 42

        def name(self):
            return "bash"

        def children(self):
            return list(range(here["jobs"]))

    monkeypatch.setattr(psutil, "Process", Shell)
    return SimpleNamespace(row=row, tabs=tabs, here=here)


def stop(seat, version=1):
    from backend.agentops import replacement

    return replacement.stop(seat.view, {"project": "app", "participation_id": seat.id, "expected_version": version}, seat.hub)


def offered(seat):
    from backend.agentops import commands

    return commands.run(seat.view, "operator", "ops_replace", {
        "project": "app", "request_id": "look", "participation_id": seat.id, "expected_version": 1, "to": NOVA,
        "transfer": False, "preview": True}, hub=seat.hub)["stop_agent"]


def test_an_agent_that_left_its_open_shell_is_stopped_only_at_the_operators_word(seat, shell):
    assert not seat.known() and offered(seat) == {"participation_id": seat.id, "version": 1}
    assert stop(seat) == {"stopped": True}
    assert not shell.tabs and seat.known() and offered(seat) is None
    assert stop(seat) == {"stopped": True}  # A second press finds nothing to close.


def test_a_close_without_a_proven_exit_is_not_a_stop(seat, shell):
    seat.proof["exit"] = False
    assert stop(seat) == {"stopped": False, "reason": "Stop unconfirmed", "reason_code": "stop_unconfirmed"}
    assert not shell.tabs and not seat.known()


def test_the_working_agent_is_stopped_at_the_operators_word(seat, shell):
    shell.row.update(program="claude", state="working", idle_shell=False)
    shell.here["why"] = ""
    assert stop(seat) == {"stopped": True} and not shell.tabs


@pytest.mark.parametrize("change", [
    "another agent", "the operator's build", "a new chat that has not spoken", "a build beside a suspended agent",
    "a build in the background", "no process table", "unknown program", "outside tmux", "seat changed", "changed before the close"])
def test_nothing_is_closed_when_the_terminal_is_not_what_was_seen(seat, shell, monkeypatch, change):
    if change == "another agent":
        shell.row["agent_id"] = NOVA
    if change == "the operator's build":
        shell.row.update(program="make", state="working", idle_shell=False)
    if change == "a new chat that has not spoken":  # The same CLI, but not the process the agent ran in.
        shell.row.update(program="claude", state="waiting", idle_shell=False)
    if change == "a build beside a suspended agent":
        shell.row.update(program="make", state="working", idle_shell=False)
        shell.here["why"] = ""
    if change == "a build in the background":  # The same count shows a new chat over a suspended agent.
        shell.row.update(program="claude", state="working", idle_shell=False)
        shell.here.update(why="", jobs=2)
    if change == "no process table":
        shell.row.update(program="claude", state="working", idle_shell=False)
        shell.here["why"] = None
    if change == "unknown program":
        shell.row.update(program="", state="unknown", idle_shell=False)
        shell.here["why"] = ""
    if change == "outside tmux":
        shell.row.update(backend="plain", idle_shell=False)
    if change == "changed before the close":
        states = iter(["bash", "claude"])
        monkeypatch.setattr(seat.hub, "listing", lambda *_, **__: [shell.row | {"program": next(states)}])
    with pytest.raises(HTTPException) as refused:
        stop(seat, 9 if change == "seat changed" else 1)
    assert refused.value.status_code == 409 and shell.tabs and not seat.known()


def test_a_chat_recorded_in_another_session_offers_no_stop(seat, shell):
    seat.meta["session_ref"] = "Later"
    assert offered(seat) is None and stop(seat)["stopped"] is False
    assert shell.tabs


def test_a_failed_launch_names_the_later_one_that_took_its_place(world):  # noqa: F811
    from backend.agentops import snapshot

    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    ids, _ = setup_team(world)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        launch = store.add(c.Launch, "spawn", request_id="L7", project="app", team_id=store.get(c.Hub, ids["Vega"]).team_id,
                           initiator="operator", defaults={})

        def item(name, stage, **more):
            return store.add(c.Item, "planned", launch_id=launch.id, coordinator_id="operator", parameters={}, key=name,
                             name=name, mode="new", start="wait", hub_id=ids["Vega"], stage=stage, **more).id

        failed, open_tab = item("Sirius", "failed"), item("Sirius", "failed", session_id="t7")
        ready = item("Sirius", "ready")
        newer, other = item("Sirius", "failed"), item("Polaris", "failed")
    rows = {row["id"]: row for row in snapshot.read(world, "app").objects if row["type"] == "Item"}
    assert rows[failed]["later_ready"] == ready
    assert not [key for key in (open_tab, ready, newer, other) if "later_ready" in rows[key]]
