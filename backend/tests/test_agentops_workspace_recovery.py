"""A lost tab may resume only its own managed workspace."""
from unittest.mock import Mock

from backend.agentops import contract as c, restore_active, workspace_recovery as recovery
from backend.terminal_hub import TerminalHub
from tests.test_agentops_spawn import VEGA, setup, worktree  # noqa: F401
from tests.test_agentops_spawn_directory import new_folder

REFS = {VEGA: "session-Vega"}


def launch(e, monkeypatch):
    e.spec["workspace"].update(temporary=True, expires_at="2031-01-01T12:00:00Z")
    assert e.run()["stage"] == "ready"
    monkeypatch.setattr(recovery.access, "active_member", lambda *_a, **_kw: True)
    item, = e.records(c.Item)
    return dict(id=item.session_id, project="app", agent_id=VEGA, cwd=str(e.trees / "Vega"), state="ended")


def test_lost_temporary(setup, monkeypatch):  # noqa: F811
    e = setup
    worktree(e)
    row = launch(e, monkeypatch)
    hub = TerminalHub(Mock(), Mock())
    wake = Mock(return_value={"restore_status": "restored"})
    monkeypatch.setattr(hub, "_wake_locked", wake)
    monkeypatch.setattr(hub, "lost", lambda *_: [row])
    assert hub.restore(e.root, {}, row, e.view, REFS) == wake.return_value
    restore_active.annotate(e.view, [row], REFS)
    assert "workspace_check" not in row
    (e.trees / "Vega").rename(e.trees / "Nova")
    restore_active.annotate(e.view, [row], REFS, places=True)
    check = row["workspace_check"]
    place, = e.records(c.Workspace)
    assert check["state"] == "missing" and check["temporary"] and check["reason_code"] == "temporary_workspace_lost" and check["last_sha"] == place.base_sha
    assert check["ref"] == place.ref and check["work_id"] == e.spec["work"]
    assert hub.restore(e.root, {}, row, e.view, REFS)["restore_status"] == "failed"
    wake.assert_called_once()
    e.trees.rename(e.trees.parent / "Astra")
    restore_active.annotate(e.view, [row], REFS, places=True)
    assert row["workspace_check"]["state"] == "unknown"


def test_changed_directory(setup, monkeypatch):  # noqa: F811
    e = setup
    path = new_folder(e, monkeypatch)
    row = launch(e, monkeypatch)
    path.rename(e.trees / "Sol")
    path.mkdir()
    assert recovery.check_restore(e.view, row, REFS)["restore_status"] == "failed"
    assert recovery.check_restore(e.view, dict(row, agent_id="ag-00000003"), REFS) is None
    candidates = [{}]
    recovery.closing(e.root, [row], candidates)
    assert candidates[0]["workspace_check"]["reason_code"] == "saved_workspace_changed"
    monkeypatch.setattr(recovery.mode, "team_enabled", lambda _: False)
    monkeypatch.setattr(recovery.Store, "open", Mock(side_effect=AssertionError))
    assert recovery.check_restore(e.view, row, REFS) is None
    candidates = [{}]
    recovery.closing(e.root, [row], candidates)
    assert candidates == [{}]


def test_recheck_after_inspection(setup, monkeypatch):  # noqa: F811
    e = setup
    new_folder(e, monkeypatch)
    row = launch(e, monkeypatch)
    inspect = recovery.inspect

    def leave(root, saved):
        result = inspect(root, saved)
        with recovery.Store.open(root, "operator", write=True, timeout_s=0) as store:
            store.edit(saved.seat, "left", left_at=c.timestamp())
        return result

    monkeypatch.setattr(recovery, "inspect", leave)
    result = recovery.check_restore(e.view, row, REFS)
    assert result["restore_reason"] == "no_membership"


def test_previews(setup, monkeypatch):  # noqa: F811
    from backend.agentops import commands

    e = setup
    new_folder(e, monkeypatch)
    row = launch(e, monkeypatch)
    place, = e.records(c.Workspace)
    monkeypatch.setattr(commands, "execute", lambda *_a, **_kw: {"workspace": {"id": place.id}, "stop_required": False})
    result = commands.run(e.view, "operator", "ops_replace",
                          {"project": "app", "preview": True, "participation_id": e.records(c.Participation)[0].id})
    restore_active.annotate(e.view, [row], REFS, places=True)
    closing = [{}]
    recovery.closing(e.root, [row], closing)
    assert result["workspace_check"] == row["workspace_check"] == closing[0]["workspace_check"]
    assert result["workspace_check"]["state"] == "present"
    with recovery.Store.open(e.root, "operator", write=True) as store:
        store.edit(place, "stopped", writer_id=None)
    assert recovery.check_restore(e.view, row, REFS)["restore_reason"] == "no_membership"


def test_external_folder_reaches_open(setup, monkeypatch):  # noqa: F811
    import pytest
    from fastapi import HTTPException
    from backend import app_settings, terminal_hub, termlib

    e = setup
    new_folder(e, monkeypatch)
    row = launch(e, monkeypatch)
    row.update(strict_cwd=True, backend="plain")
    hub = TerminalHub(Mock(), Mock())
    monkeypatch.setattr(hub, "lost", lambda *_: [row])
    monkeypatch.setattr(hub, "_reserve_capacity", lambda *_: ([], 0))
    monkeypatch.setattr(hub, "_release_capacity", lambda *_: None)
    monkeypatch.setattr(termlib, "update", Mock())
    monkeypatch.setattr(terminal_hub, "_resume_of", lambda *_: "Vega")
    monkeypatch.setattr(termlib, "get", lambda *_: row)
    monkeypatch.setattr(termlib, "resolve_cwd", Mock(side_effect=AssertionError))
    # Stop inside open_session, after checking the path and before creating a process.
    boundary = Mock(side_effect=RuntimeError("Sol"))
    monkeypatch.setattr(termlib, "uses_tmux", boundary)
    with pytest.raises(HTTPException) as error:
        hub.restore(e.root, {app_settings.TERMINAL_SESSION_LIMIT: 0}, row, e.view, REFS)
    assert "Sol" in error.value.detail
    boundary.assert_called_once()
    termlib.resolve_cwd.assert_not_called()


def test_existing_stopped_writer(setup, monkeypatch):  # noqa: F811
    from tests.test_agentops_existing_spawn import select

    e = setup
    path = select(e)
    result = e.run()
    row = dict(id=result["session_id"], project="app", agent_id=VEGA, cwd=str(path))
    monkeypatch.setattr(recovery.access, "active_member", lambda *_a, **_kw: True)
    assert recovery.check_restore(e.view, row, REFS).path == str(path)
    place, = e.records(c.Workspace)
    with recovery.Store.open(e.root, "operator", write=True) as store:
        store.edit(place, "stopped", writer_id=None)
    assert recovery.check_restore(e.view, row, REFS)["restore_status"] == "failed"


def test_ordinary_chat_no_journal(setup, monkeypatch):  # noqa: F811
    row = dict(id="Sol", project="app", agent_id=VEGA, cwd=str(setup.repo))
    monkeypatch.setattr(recovery.Store, "open", Mock(side_effect=OSError))
    assert recovery.check_restore(setup.view, row, REFS) is None
    row["strict_cwd"] = True
    assert recovery.check_restore(setup.view, row, REFS) is None
    row["spawn_workspace"] = True
    assert recovery.check_restore(setup.view, row, REFS)["restore_status"] == "failed"


def test_only_internal_launch_sets_marker(setup, monkeypatch):  # noqa: F811
    from backend import termlib

    folder = termlib.confirm_folder(str(setup.repo))
    monkeypatch.setattr(termlib, "uses_tmux", lambda *_: False)
    monkeypatch.setattr(termlib, "put", lambda _, row: row)
    monkeypatch.setattr(termlib, "resolve_cwd", lambda *_: setup.repo)
    args = dict(kind="shell", project="app", cwd=folder.path, expected_cwd=folder)
    ordinary = termlib.open_session(setup.root, {}, **args)
    spawned = termlib.open_session(setup.root, {}, agent_folder=folder, **args)
    assert ordinary["strict_cwd"] and "spawn_workspace" not in ordinary
    assert spawned["strict_cwd"] and spawned["spawn_workspace"]
