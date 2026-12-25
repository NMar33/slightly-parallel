"""Recheck a single synthetic identity failure without opening a second CLI."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend import termlib
from backend.agentops import contract as c, mode, spawn, spawn_reconcile as reconcile
from backend.agentops.spawn_terminal import Unconfirmed
from backend.agentops.store import Store
from backend.terminal_hub import TerminalHub
from tests.test_agentops_spawn import setup  # noqa: F401


def failed(e):
    e.cli.fail = "identity"
    e.run()
    item, = e.records(c.Item)
    assert reconcile.candidate(item) and not item.retry
    return item


def test_hub_close(setup, monkeypatch):  # noqa: F811
    e = setup
    item = failed(e)
    sid = item.session_id
    hub = TerminalHub(Mock(), Mock())
    row = dict(id=sid, backend="tmux", server="42", project=e.body["project"], cwd=str(e.repo))
    termlib.put(e.root, row)
    monkeypatch.setattr(termlib, "tmux_ended", lambda *_: True)
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "42")
    kill = Mock()
    monkeypatch.setattr(termlib, "_kill_tmux_session", kill)
    hub.close(e.root, sid)
    kill.assert_called_once_with(e.root, sid)
    assert not termlib.get(e.root, sid)
    latest, = e.records(c.Item)
    assert latest.version == item.version + 1 and latest.retry
    assert latest.session_id is None and latest.error is None and latest.stage == "failed"
    assert len(e.cli.opened) == 1 and not e.cli.briefs


def test_disabled(tmp_path, monkeypatch):
    row = dict(id="Sol", backend="plain", project="Atlas")
    termlib.put(tmp_path, row)
    monkeypatch.setattr(mode, "team_enabled", lambda _: False)
    forbidden = Mock(side_effect=AssertionError)
    monkeypatch.setattr(reconcile, "closed", forbidden)
    monkeypatch.setattr(Store, "exists", forbidden)
    monkeypatch.setattr(Store, "open", forbidden)
    TerminalHub(Mock(), Mock()).close(tmp_path, "Sol")
    forbidden.assert_not_called()
    assert not termlib.get(tmp_path, "Sol")


def test_plain_handle(setup, monkeypatch):  # noqa: F811
    import psutil
    e = setup
    item = failed(e)
    sid = item.session_id
    row = dict(id=sid, backend="plain", project=e.body["project"])
    monkeypatch.setattr(psutil, "pid_exists", lambda _: True)
    session = SimpleNamespace(pid=1234)
    reconcile.closed(None, e.root, sid, row, session)
    assert e.records(c.Item) == [item]
    monkeypatch.setattr(psutil, "pid_exists", lambda _: False)
    reconcile.closed(None, e.root, sid, row, session)
    assert e.records(c.Item)[0].retry


def test_terminal_evidence(setup, monkeypatch):  # noqa: F811
    e = setup
    item = failed(e)
    place, = e.records(c.Workspace)
    hub = TerminalHub(Mock(), Mock())
    terminal = SimpleNamespace(hub=hub, root=e.root, identify=Mock(), confirm=Mock())
    row = dict(id=item.session_id, backend="tmux", project=place.project, cwd=place.directory,
               server="42", state="ended")
    monkeypatch.setattr(hub, "listing", lambda *a, **k: [row])
    monkeypatch.setattr(termlib, "tmux_ended", lambda *_: True)
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "42")

    def check():
        return reconcile.inspect(terminal, item, place.project, place, "codex")

    assert check() is None
    for key, value in (("state", "asleep"), ("state", "waiting"), ("state", "unknown"),
                       ("server", "43"), ("project", "Astra"), ("cwd", "Vega")):
        with monkeypatch.context() as patch:
            patch.setitem(row, key, value)
            with pytest.raises(Unconfirmed):
                check()
    terminal.identify.assert_not_called()
    row.update(state="waiting", agent_id="ag-00000002", program="codex")
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **k: {row["id"]: row})
    terminal.identify.return_value = SimpleNamespace(agent_id=row["agent_id"], session_ref="session-Vega")
    monkeypatch.setattr(reconcile.tablink, "chat_meta", lambda *_: {"_spawn_origin": [item.session_id, "session-Vega"]})
    assert check() is terminal.identify.return_value
    terminal.confirm.assert_called_once_with(terminal.identify.return_value, item.session_id)


def test_missing_record(setup, monkeypatch):  # noqa: F811
    import psutil
    e = setup
    item = failed(e)
    sid = item.session_id
    hub = TerminalHub(Mock(), Mock())
    terminal = SimpleNamespace(hub=hub, root=e.root)
    monkeypatch.setattr(termlib, "tmux_ended", lambda *_: True)
    assert not reconcile.missing(terminal, item)
    data = {"terminal_identity": {"backend": "tmux", "server": "42"}}
    saved = item.model_copy(update={"parameters": data})
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "")
    assert not reconcile.missing(terminal, saved)
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "42")
    assert reconcile.missing(terminal, saved)
    hub.opening.add(sid)
    assert not reconcile.missing(terminal, saved)
    hub.opening.clear()
    monkeypatch.setattr(termlib, "tmux_ended", lambda *_: False)
    assert not reconcile.missing(terminal, saved)
    marker = {"backend": "plain", "shell_pid": 1234, "shell_pid_started": 1.25}
    saved = item.model_copy(update={"parameters": {"terminal_identity": marker}})
    monkeypatch.setattr(reconcile.hookshared, "process_runs", lambda *_: True)
    assert not reconcile.missing(terminal, saved)
    monkeypatch.setattr(reconcile.hookshared, "process_runs", lambda *_: False)
    monkeypatch.setattr(reconcile.hookshared, "process_run_start", lambda *_: None)
    monkeypatch.setattr(psutil, "pid_exists", lambda _: True)
    assert not reconcile.missing(terminal, saved)
    monkeypatch.setattr(psutil, "pid_exists", lambda _: False)
    assert reconcile.missing(terminal, saved)
    termlib.put(e.root, {"id": sid, **marker})
    assert not reconcile.missing(terminal, saved)
    assert reconcile.capture(e.root, sid) is None
    monkeypatch.setattr(reconcile.hookshared, "process_runs", lambda *_: True)
    assert reconcile.capture(e.root, sid) == marker


def linked(e, item, monkeypatch):
    from tests.test_agentops_spawn import VEGA
    place, = e.records(c.Workspace)
    row = dict(id=item.session_id, backend="tmux", project=place.project, cwd=place.directory,
               server="42", state="waiting", agent_id=VEGA, program="claude")
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **k: {row["id"]: row})
    hub = TerminalHub(Mock(), Mock())
    monkeypatch.setattr(hub, "listing", lambda *a, **k: [row])
    monkeypatch.setattr(termlib, "tmux_ended", lambda *_: True)
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "42")
    monkeypatch.setattr(reconcile.tablink, "chat_meta", lambda *_: {"_spawn_origin": [item.session_id, "session-Vega"]})
    identify = e.cli.identify
    monkeypatch.setattr(e.cli, "identify", lambda *a, wait=True: identify(*a))
    e.cli.root, e.cli.hub, e.cli.fail = e.root, hub, ""
    return row


def retry(item, key="Nova"):
    return dict(request_id=key, expected_version=item.version, retry=item.id)


def test_resume(setup, monkeypatch):  # noqa: F811
    from fastapi import HTTPException
    from backend.agentops import snapshot

    e = setup
    item = failed(e)
    row = linked(e, item, monkeypatch)
    place, = e.records(c.Workspace)
    with Store.open(e.root, "operator", e.view) as store:
        actions = {item.id: snapshot.retry_actions(store, item)}
    assert actions[item.id].allowed == ["reconcile"]
    assert actions[item.id].blocked["retry"].code == c.ErrorCode.RECONCILIATION_REQUIRED
    objects = [snapshot.wire(item), snapshot.wire(place)]
    reconcile.terminals(e.root, e.cli.hub, place.project, [item], objects, actions)
    assert actions[item.id].allowed == ["reconcile", "open_terminal"]
    assert objects[0]["session_id"] == item.session_id
    row["project"] = "Sol"
    actions[item.id].allowed.clear()
    reconcile.terminals(e.root, e.cli.hub, place.project, [item], objects, actions)
    assert not actions[item.id].allowed and "session_id" not in objects[0]
    for state in ("waiting", "asleep", "unknown", "shell"):
        row["state"] = state
        response = e.run(**retry(item))
        assert response["reason"] != item.reason and e.records(c.Item) == [item]
        row["project"] = place.project
    row["state"] = "waiting"
    assert len(e.cli.opened) == 1 and not e.cli.briefs
    result = e.run(**retry(item))
    assert result["stage"] == "ready" and result["session_id"] == item.session_id
    assert result == e.run(**retry(item))
    with pytest.raises(HTTPException) as exc:
        e.run(**retry(item, "Sol"))
    assert exc.value.detail["code"] == "version_conflict"
    assert len(e.cli.briefs) == len(e.cli.opened) == len(e.records(c.Assignment)) == 1


@pytest.mark.parametrize(("reason", "project", "told"), [
    ("No confirmed SP identity", "app", True), ("No confirmed SP identity", "Sol", False),  # Sol: not its terminal now.
    ("Codex asks whether to trust this folder or its hooks. Open the terminal, answer, then reconcile the launch", "app", False),
    ("CLI stopped or failed", "app", False)])
def test_a_launch_without_an_answer_says_to_look_at_its_terminal(setup, monkeypatch, reason, project, told):  # noqa: F811
    from backend.agentops import snapshot

    e = setup
    item = failed(e).model_copy(update={"reason": reason})
    linked(e, item, monkeypatch)["project"] = project
    place, = e.records(c.Workspace)
    actions, objects = {item.id: c.Actions(allowed=["reconcile"])}, [snapshot.wire(item), snapshot.wire(place)]
    reconcile.terminals(e.root, e.cli.hub, place.project, [item], objects, actions)
    step = {"next_step": "Open the existing terminal to check the CLI", "next_step_code": "open_existing_terminal_check"}
    assert {k: v for k, v in objects[0].items() if k.startswith("next_step")} == (step if told else {})
    assert objects[0]["reason"] == reason and ("open_terminal" in actions[item.id].allowed) == (project == "app")
    answer = {k: v for k, v in spawn.item_result(item).items() if k.startswith("next_step")}
    assert answer == (step if reason == "No confirmed SP identity" else {})


def test_ended_then_retry(setup, monkeypatch):  # noqa: F811
    from tests.test_agentops_spawn import worktree
    e = setup
    worktree(e)
    item = failed(e)
    row = linked(e, item, monkeypatch)
    row["state"] = "ended"
    result = e.run(**retry(item))
    assert result["retry"] and result["session_id"] is None and result["error"] is None
    assert result == e.run(**retry(item)) and len(e.cli.opened) == 1
    latest, = e.records(c.Item)
    ready = e.run(**retry(latest, "Sol"))
    assert ready["stage"] == "ready" and ready["session_id"] != item.session_id
    assert len(e.cli.opened) == 2 and len(e.records(c.Resource)) == 2
    assert {x.operation for x in e.records(c.Effect) if x.operation.startswith("session")} == {"session", "session:2"}


def test_marker(setup, monkeypatch):  # noqa: F811
    e = setup
    monkeypatch.setattr(termlib, "get", lambda *_: {"backend": "tmux", "server": "42"})
    item = failed(e)
    assert item.parameters["terminal_identity"] == {"backend": "tmux", "server": "42"}
    assert "terminal_identity" not in str(e.run())


def test_folder_changed(setup, monkeypatch):  # noqa: F811
    from fastapi import HTTPException
    e = setup
    e.spec.update(workspace={"type": "directory", "path": "Vega"})
    item = failed(e)
    linked(e, item, monkeypatch)
    with pytest.raises(HTTPException) as conflict:
        e.run(**retry(item), items=[e.spec | {"start": "wait"}])
    assert conflict.value.detail["code"] == "request_conflict"
    folder = e.trees / "Vega"
    folder.rename(e.trees / "Sol")
    folder.mkdir()
    with pytest.raises(HTTPException) as changed:
        e.run(**retry(item))
    assert changed.value.detail["code"] == "reconciliation_required"
    assert e.records(c.Item) == [item] and len(e.cli.opened) == 1 and not e.cli.briefs
    assert len(e.records(c.Resource)) == 1


def test_single_grant(setup, monkeypatch):  # noqa: F811
    from backend.agentops import spawn
    from tests.test_agentops_spawn import ATLAS, VEGA, worktree
    from fastapi import HTTPException

    e = setup
    worktree(e)
    monkeypatch.setattr(spawn.access, "member", lambda _, aid, project: {
        "session_ref": "session-Atlas" if aid == ATLAS else "session-Vega"})
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "grant", issuer="operator", agent_id=ATLAS, session_ref="session-Atlas",
                  actions=["spawn", "connect", "create_resource"],
                  scope=c.Scope(projects=["app"], limits={"spawn": 1}))
    e.cli.fail = "identity"
    spawn.run(e.view, ATLAS, e.body, hub=None)
    item, = e.records(c.Item)
    linked(e, item, monkeypatch)
    body = e.body | retry(item)
    with pytest.raises(HTTPException) as denied:
        spawn.run(e.view, VEGA, body, hub=None)
    assert denied.value.status_code == 403 and e.records(c.Item) == [item]
    ready = spawn.run(e.view, ATLAS, body, hub=None)["items"][0]
    assert ready["stage"] == "ready" and len(e.cli.opened) == 1
    assert [r.owner for r in e.records(c.Resource)] == [VEGA, VEGA]
    assert len(e.cli.briefs) == 1


def test_existing_resume(setup, monkeypatch):  # noqa: F811
    from tests.test_agentops_existing_spawn import select
    e = setup
    path = select(e)
    item = failed(e)
    linked(e, item, monkeypatch)
    result = e.run(**retry(item))
    assert result["stage"] == "ready" and e.cli.opened == [(item.session_id, path)]
    assert len(e.records(c.Resource)) == len(e.records(c.Use)) == 1
    assert e.records(c.Resource)[0].owner == "operator"


def test_reaped_plain(setup, monkeypatch):  # noqa: F811
    import psutil
    e = setup
    marker = {"backend": "plain", "shell_pid": 1234, "shell_pid_started": 1.25}
    monkeypatch.setattr(reconcile, "capture", lambda *_: marker)
    item = failed(e)
    row = linked(e, item, monkeypatch)
    row.update(backend="plain", shell_pid=1235, shell_pid_started=1.5)
    assert e.run(**retry(item))["reason"] == "Terminal process changed"
    row.update(state="ended", shell_pid=0, shell_pid_started=0.0)
    monkeypatch.setattr(reconcile.hookshared, "process_runs", lambda *_: False)
    monkeypatch.setattr(reconcile.hookshared, "process_run_start", lambda *_: None)
    monkeypatch.setattr(psutil, "pid_exists", lambda _: True)
    assert not e.run(**retry(item))["retry"] and e.records(c.Item) == [item]
    monkeypatch.setattr(psutil, "pid_exists", lambda _: False)
    assert e.run(**retry(item))["retry"] and not e.cli.briefs


def test_an_unreadable_live_shell_has_not_ended(monkeypatch):
    """macOS: ps prints whole seconds, and the system may refuse the state."""
    import math
    import os

    import psutil

    shared, pid = reconcile.hookshared, os.getpid()
    if os.name != "nt":
        exact = shared.process_started
        monkeypatch.setattr(shared, "_has_procfs", lambda: False)
        monkeypatch.setattr(shared, "process_started", lambda n: (got := exact(n)) and float(math.floor(got)) - 1)
    start = shared.process_run_start(pid)

    def ended(at):
        return reconcile.plain_ended({"backend": "plain", "shell_pid": pid, "shell_pid_started": at})

    assert not ended(start)
    monkeypatch.setattr(psutil.Process, "status", Mock(side_effect=psutil.AccessDenied(pid)))
    assert not ended(start)
    assert ended(start - 5)      # the number now belongs to another process
    monkeypatch.setattr(shared, "process_run_start", lambda _: None)
    assert not ended(start - 5)      # nothing says which process it is


def test_lost_socket_and_stale_agent(setup, monkeypatch):  # noqa: F811
    e = setup
    monkeypatch.setattr(reconcile, "capture", lambda *_: {"backend": "tmux", "server": "42"})
    item = failed(e)
    row = linked(e, item, monkeypatch)
    for key, value in (("server", "43"), ("backend", "plain"), ("program", "git")):
        with monkeypatch.context() as patch:
            patch.setitem(row, key, value)
            assert not e.run(**retry(item))["retry"] and e.records(c.Item) == [item]
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **k: {})
    assert not e.run(**retry(item))["retry"] and e.records(c.Item) == [item]
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "")
    monkeypatch.setattr(termlib, "_kill_tmux_session", Mock())
    termlib.put(e.root, row)
    e.cli.hub.close(e.root, item.session_id)
    assert e.records(c.Item) == [item] and not e.cli.briefs


@pytest.mark.parametrize("history", ["joined", "left", "grant", "role"])
def test_occupied_before_join(setup, monkeypatch, history):  # noqa: F811
    from fastapi import HTTPException
    from backend.agentops import spawn

    e = setup
    item = failed(e)
    row = linked(e, item, monkeypatch)
    with Store.open(e.root, "operator", write=True) as store:
        if history == "grant":
            store.add(c.Grant, "grant", issuer="operator", agent_id=row["agent_id"], session_ref="Sirius",
                      actions=["spawn"], scope=c.Scope(projects=["app"]), revoked_at=c.timestamp())
        elif history == "role":
            role = store.add(c.Role, "role", name="Sirius")
            store.add(c.AgentRole, "role", agent_id=row["agent_id"], session_ref="Sirius",
                      role_id=role.id, role_version=role.version)
        else:
            store.add(c.Participation, "join", hub_id=item.hub_id, agent_id=row["agent_id"],
                      session_ref="session-Vega", joined_at=c.timestamp(),
                      left_at=c.timestamp() if history == "left" else None)
    join = Mock(side_effect=AssertionError)
    monkeypatch.setattr(spawn.Runner, "join", join)
    with pytest.raises(HTTPException) as error:
        e.run(**retry(item))
    assert error.value.detail["code"] == "occupied"
    assert e.records(c.Item) == [item] and not e.cli.briefs
    join.assert_not_called()


def test_remembered_link(tmp_path, monkeypatch):
    sid = "Vega"
    row = dict(id=sid, backend="plain", program="codex", shell_pid=1234, shell_pid_started=1.25,
               agent_id="ag-00000002", by="remembered", state="waiting")
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **k: {sid: row})
    monkeypatch.setattr(reconcile.hookshared, "process_runs", lambda *_: True)
    monkeypatch.setattr(reconcile.tablink, "chat_meta", lambda *_: {"terminal": sid, "tool": "codex"})
    proof = Mock(return_value="remembered")
    monkeypatch.setattr(reconcile.tablink, "recorded_tab_holds", proof)
    assert not reconcile.live_link(tmp_path, sid, row, "codex")
    proof.return_value = "process"
    assert reconcile.live_link(tmp_path, sid, row, "codex")
    assert proof.call_args.kwargs["pane"]["pid"] == row["shell_pid"]


def test_missing_or_replaced_origin(setup, monkeypatch):  # noqa: F811
    e = setup
    item = failed(e)
    linked(e, item, monkeypatch)
    for origin in (None, {}, {"_spawn_origin": [item.session_id, "Sirius"]},
                   {"_spawn_origin": ["t00000000", "session-Vega"]}):
        monkeypatch.setattr(reconcile.tablink, "chat_meta", Mock(return_value=origin))
        e.run(**retry(item))
        assert e.records(c.Item) == [item] and not e.cli.briefs and len(e.cli.opened) == 1
