"""Single New launch. Real local Git, synthetic CLI and invented captures."""
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import agent_roles, app_settings, termlib
from backend.agentops import contract as c, spawn
from backend.agentops.spawn_terminal import Unavailable, Unconfirmed
from backend.agentops.store import Store
from backend.agentops.workspace import git

ATLAS = "ag-00000001"
VEGA = "ag-00000002"


class CLI:
    fail = ""

    def __init__(self):
        self.opened = []
        self.briefs = []

    def check(self, cli, model, reasoning):
        if self.fail == "check":
            raise Unavailable("Unsupported")

    def open(self, sid, project, name, directory, cli, model):
        if self.fail == "open":
            raise Unavailable("CLI missing")
        self.opened.append((sid, directory))

    def identify(self, sid, project, cli):
        if self.fail == "identity":
            raise Unconfirmed("CLI question")
        return c.Agent(agent_id=VEGA, session_ref="session-Vega", home=project)

    def confirm(self, agent, sid):
        assert self.opened[-1][0] == sid

    def brief(self, actor, agent, item_id, text):
        if self.fail == "brief":
            raise OSError()
        self.briefs.append(text)
        return "msg_00000001", True


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    repo = tmp_path / "app"
    repo.mkdir()
    trees = tmp_path / "trees"
    trees.mkdir()
    monkeypatch.setattr(spawn.roles.msgdeliver, "chat_meta",
                        lambda *_: {"agent_id": VEGA, "session_ref": "session-Vega"})
    monkeypatch.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: True})
    monkeypatch.setattr(spawn.access, "member", lambda *_: {"session_ref": "session-Atlas"})
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": repo})
    with Store.open(root, "operator", write=True) as s:
        team = s.add(c.Team, "team", name="Atlas", projects=["app"])
        lead = s.add(c.Hub, "hub", team_id=team.id, name="Atlas", purpose="coordinate")
        s.add(c.Participation, "join", hub_id=lead.id, agent_id=ATLAS, session_ref="session-Atlas",
              joined_at=c.timestamp())
        hub = s.add(c.Hub, "hub", team_id=team.id, name="Vega", purpose="work", manager_id=lead.id)
        role = s.add(c.Role, "role", name="Worker")
        work = s.add(c.Work, "work", project="app", goal="Vega")
        s.add(c.ProjectSettings, "settings", project="app", registry=True, create_roots=[str(trees)], base="trunk")
    spec = dict(name="Vega", key="v", role_id=role.id, hub_id=hub.id, work=work.id,
                start="go", mode="new", cli="claude-code", workspace={"type": "project"})
    body = dict(project="app", team_id=team.id, request_id="L7", items=[spec])
    view = SimpleNamespace(data_root=root)
    cli = CLI()
    monkeypatch.setattr(spawn, "Terminal", lambda *_: cli)

    def run(**changes):
        return spawn.run(view, "operator", body | changes, hub=None)["items"][0]

    def records(model):
        with Store.open(root, "operator") as store:
            return store.all(model)

    return SimpleNamespace(repo=repo, root=root, trees=trees, cli=cli, spec=spec, view=view,
                           body=body, run=run, records=records)


def worktree(env):
    git(env.repo, "init", "-b", "trunk")
    git(env.repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
        "commit", "--allow-empty", "-m", "Atlas")
    env.spec.update(start="wait", workspace=dict(type="worktree", branch="feat/vega", path="Vega"))


def test_project_needs_no_git_and_no_repeated_launch(setup):
    e = setup
    result = e.run()
    assert result["stage"] == "ready" and result["delivery_status"] == "delivered"
    assert e.run() == result and len(e.cli.opened) == 1
    assert e.cli.opened[0][1] == e.repo and not e.records(c.Resource)
    assert "Start now" in e.cli.briefs[0]
    assert e.records(c.Assignment)[0].started_at is None
    e.spec.update(start="wait")
    with pytest.raises(HTTPException) as error:
        e.run()
    assert "request_conflict" in str(error.value.detail)


def test_failed_cli_then_wait_transfers_once(setup):
    e = setup
    worktree(e)
    e.cli.fail = "open"
    item = e.run()
    assert item["stage"] == "failed" and item["retry"]
    assert [r.owner for r in e.records(c.Resource)] == [ATLAS, ATLAS]
    assert not e.cli.briefs
    e.cli.fail = ""
    retry = dict(request_id="L8", expected_version=item["version"], retry=item["id"])
    result = e.run(**retry)
    assert result["stage"] == "ready" and e.run(**retry) == result
    assert {r.kind: (r.owner, r.version) for r in e.records(c.Resource)} == {
        "branch": (VEGA, 2), "worktree": (VEGA, 3)}
    assert "Wait for an explicit go" in e.cli.briefs[0]
    assert len(e.cli.opened) == len(e.cli.briefs) == 1
    assert e.records(c.Assignment)[0].status == "delivered"
    assert git(e.trees / "Vega", "symbolic-ref", "HEAD") == "refs/heads/feat/vega"


def test_partial_git_does_not_take_racing_path(setup, monkeypatch):
    e = setup
    worktree(e)
    create = spawn.Worktree.create_branch

    def raced(plan):
        create(plan)
        plan.path.mkdir()
        (plan.path / "Nova").write_text("Nova")

    monkeypatch.setattr(spawn.Worktree, "create_branch", raced)
    result = e.run()
    assert result["failed_step"] == "worktree" and result["error"] == "occupied"
    assert [(r.kind, r.owner) for r in e.records(c.Resource)] == [("branch", ATLAS)]
    assert (e.trees / "Vega/Nova").read_text() == "Nova"
    assert not e.cli.opened and git(e.repo, "rev-parse", "feat/vega")
    e.spec["workspace"]["path"] = "Astra/Sirius"
    with Store.open(e.root, "operator", write=True) as store:
        spawn.registry.register(store, store.get(c.Item, result["id"]), "directory", str(e.trees / "Astra/Sirius"))
    result = e.run(request_id="L9", retry=result["id"], expected_version=result["version"])
    assert result["retry"] and result["error"] == "occupied"
    e.spec["workspace"]["path"] = "Sirius"
    other_root = e.trees.parent / "Sol"
    other_root.mkdir()
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.ProjectSettings)[0], "reorder", create_roots=[str(other_root), str(e.trees)])
    new = e.run(request_id="L8", retry=result["id"], expected_version=result["version"])
    assert new["stage"] == "ready" and new["id"] == result["id"]
    assert e.cli.opened[0][1] == e.trees / "Sirius"
    assert {r.kind: r.owner for r in e.records(c.Resource)} == {
        "branch": VEGA, "worktree": VEGA, "directory": ATLAS}


@pytest.mark.parametrize("fail", ["check", "identity", "brief"])
def test_failed_effect_stays_separate_from_readiness(setup, fail):
    e = setup
    worktree(e)
    e.cli.fail = fail
    result = e.run()
    assert not e.cli.briefs
    if fail == "check":
        assert result["error"] == "cli_unavailable" and not e.records(c.Resource)
        assert not git(e.repo, "branch", "--list", "feat/vega")
    elif fail == "identity":
        assert result["failure"] == "identity_unconfirmed" and result["session_id"]
        assert all(r.owner == ATLAS for r in e.records(c.Resource))
        assert e.run() == result and len(e.cli.opened) == 1
    else:
        assert result["stage"] == "ready" and result["delivery_status"] == "failed"
        assert all(r.owner == VEGA for r in e.records(c.Resource))


def test_no_escape_or_replacement(setup):
    e = setup
    worktree(e)
    e.spec["workspace"]["path"] = "../Nova"
    assert e.run()["failure"] == "invalid_workspace"
    assert not (e.trees.parent / "Nova").exists()
    git(e.repo, "branch", "feat/vega")
    e.spec["workspace"]["path"] = "Vega"
    assert e.run(request_id="L8")["error"] == "occupied"
    assert not e.records(c.Resource) and not e.cli.opened


def link_directory(link, target, kind):
    if os.name == "nt" and kind == "junction":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("a symlink needs privileges on Windows")
        raise


def test_symlink_outside_root(setup):
    e = setup
    worktree(e)
    link_directory(e.trees / "Nova", e.repo, "symlink")
    e.spec["workspace"]["path"] = "Nova/Vega"
    assert e.run()["failure"] == "invalid_workspace"
    assert not (e.repo / "Vega").exists() and not e.records(c.Resource)


def test_initial_occupied_path_retries_same_item(setup):
    e = setup
    worktree(e)
    (e.trees / "Vega").mkdir()
    result = e.run()
    assert result["error"] == "occupied" and result["retry"] and not e.records(c.Resource)
    e.spec["workspace"]["path"] = "Nova"
    result2 = e.run(request_id="L8", retry=result["id"], expected_version=result["version"])
    assert result2["id"] == result["id"] and result2["stage"] == "ready"
    assert (e.trees / "Vega").is_dir()


def test_coordinator_seat_is_not_a_worker_slot(setup):
    e = setup
    e.spec["hub_id"] = e.records(c.Participation)[0].hub_id
    assert e.run()["error"] == "forbidden"
    assert not e.cli.opened


def test_work_cancelled_during_launch_blocks_ready(setup, monkeypatch):
    e = setup
    worktree(e)
    identify = e.cli.identify

    def cancel(*args):
        with Store.open(e.root, "operator", write=True) as s:
            s.edit(s.get(c.Work, e.spec["work"]), "cancel", status="cancelled")
        return identify(*args)

    monkeypatch.setattr(e.cli, "identify", cancel)
    assert e.run()["stage"] == "failed"
    assert not e.cli.briefs and all(r.owner == ATLAS for r in e.records(c.Resource))


def test_unconfirmed_live_session_still_consumes_capacity(setup):
    e = setup
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "grant", issuer="operator", session_ref="session-Atlas",
                  agent_id=ATLAS, actions=["spawn", "connect"],
                  scope=c.Scope(projects=["app"], limits={"spawn": 1}))
    e.cli.fail = "identity"
    assert spawn.run(e.view, ATLAS, e.body, hub=None)["items"][0]["stage"] == "failed"
    result = spawn.run(e.view, ATLAS, e.body | {"request_id": "L8"}, hub=None)
    assert result["items"][0]["error"] == "forbidden"
    assert len(e.cli.opened) == 1


def test_real_terminal_capacity_refusal_allows_retry(setup, monkeypatch):
    from backend.agentops.spawn_terminal import Terminal
    e = setup

    def full(*args):
        raise HTTPException(429, "Terminal limit reached")

    adapter = Terminal(e.view, SimpleNamespace(open_agent=full))
    monkeypatch.setattr(e.cli, "open", adapter.open)
    result = e.run()
    assert result["retry"] and result["session_id"] is None
    assert result["reason"] == "Terminal limit reached"


def test_failed_checkout_keeps_reserved_directory_with_coordinator(setup, monkeypatch):
    e = setup
    worktree(e)

    def fail(*_):
        raise OSError("checkout failed")

    monkeypatch.setattr(spawn.Worktree, "create_tree", fail)
    result = e.run()
    assert result["failed_step"] == "checkout" and not result["retry"]
    assert result["error"] == "reconciliation_required"
    assert {r.kind: r.owner for r in e.records(c.Resource)} == {"branch": ATLAS, "directory": ATLAS}
    assert (e.trees / "Vega").is_dir() and not e.cli.opened


def test_disabled_mode_and_registry_make_no_changes_to_git(setup, monkeypatch):
    e = setup
    worktree(e)
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.ProjectSettings)[0], "disable", registry=False)
    with pytest.raises(HTTPException) as error:
        e.run()
    assert error.value.status_code == 409 and "Registry is off" in str(error.value.detail)
    monkeypatch.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: False})
    with pytest.raises(HTTPException):
        e.run(request_id="L8")
    assert not e.records(c.Item) and not e.records(c.Resource)
    assert not git(e.repo, "branch", "--list", "feat/vega") and not e.cli.opened


def test_capture_and_brief_with_real_ledger(setup, monkeypatch):
    from backend.agentops import spawn_terminal as adapter
    e = setup
    row = {"agent_id": VEGA, "state": "waiting"}
    meta = dict(tool="claude-code", agent_id=VEGA, session_ref="session-Vega", project="app", terminal="Vega")
    view = SimpleNamespace(home="app", members={"app"})
    hub = SimpleNamespace(listed=lambda *args, **kwargs: row)
    terminal = adapter.Terminal(e.view, hub)
    monkeypatch.setattr(adapter.tablink, "chat_meta", lambda *_: meta)
    monkeypatch.setattr(adapter.memberships, "agent_view", lambda *args, **kwargs: view)
    monkeypatch.setattr(adapter.msgdeliver, "try_delivery", lambda *_: None)
    agent = terminal.identify("Vega", "app", "claude-code")
    terminal.confirm(agent, "Vega")
    mid, delivered = terminal.brief(ATLAS, agent, "Vega", "Wait")
    assert not delivered and terminal.brief(ATLAS, agent, "Vega", "Wait") == (mid, False)
    assert adapter.msgledger.find(e.root, mid)["to_agent"] == VEGA
    row["state"] = "ended"
    with pytest.raises(Unconfirmed):
        terminal.confirm(agent, "Vega")
    row["state"] = "working"
    meta["session_ref"] = "session-Nova"
    with pytest.raises(Unconfirmed):
        terminal.confirm(agent, "Vega")


def test_internal_terminal_uses_reserved_id_and_external_worktree_without_goal(setup, monkeypatch):
    from backend.agentops.spawn_terminal import Terminal
    from backend.terminal_hub import TerminalHub
    e = setup
    worktree(e)
    opened = []
    hub = TerminalHub(lambda *_: pytest.fail("Unexpected PTY"), lambda *_: pytest.fail("Unexpected launch"))
    monkeypatch.setattr(hub, "start_plain", lambda root, sid, limit: opened.append(sid))
    monkeypatch.setattr(termlib, "uses_tmux", lambda _: False)
    monkeypatch.setattr(termlib, "live_ids", lambda *_: set())
    monkeypatch.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: True,
                                                        app_settings.TERMINAL_SESSION_LIMIT: 1})
    monkeypatch.setattr(e.cli, "open", Terminal(e.view, hub).open)
    monkeypatch.setattr(e.cli, "confirm", lambda agent, sid: None)
    item = e.run()
    assert item["stage"] == "ready" and opened == [item["session_id"]]
    row = termlib.get(e.root, item["session_id"])
    assert row and row["strict_cwd"] and row["cwd"] == str(e.trees / "Vega")
    assert row["role"] == "chat" and row["kind"] == "shell"
    assert "Vega" not in row["command"] and "Wait" in row["command"]


@pytest.mark.parametrize(("field", "value"), [("branch", "-f"), ("base", "--all"), ("branch", "a..b")])
def test_git_rejects_options_and_invalid_refs_before_creation(setup, field, value):
    e = setup
    worktree(e)
    e.spec["workspace"][field] = value
    assert e.run()["failure"] == "invalid_workspace"
    assert not e.records(c.Resource) and not e.cli.opened
    assert git(e.repo, "branch", "--format=%(refname:short)") == "trunk"


@pytest.mark.parametrize("step", ["branch", "worktree", "checkout", "session", "participation", "brief"])
def test_crash_after_effect_requires_reconciliation(setup, monkeypatch, step):
    e = setup
    worktree(e)
    finish = spawn.Runner.finish
    now = spawn.clocktime.now()

    def interrupted(runner, store, result, status="done"):
        if runner.step == step:
            raise SystemExit()
        finish(runner, store, result, status)

    monkeypatch.setattr(spawn.Runner, "finish", interrupted)
    with pytest.raises(SystemExit):
        e.run()
    item = e.records(c.Item)[0]
    assert git(e.repo, "rev-parse", "refs/heads/feat/vega")
    assert (e.trees / "Vega").exists() == (step != "branch")
    if step not in ("worktree", "branch"):
        assert git(e.trees / "Vega", "symbolic-ref", "HEAD") == "refs/heads/feat/vega"
    if step in ("session", "participation", "brief"):
        assert e.cli.opened == [(item.session_id, e.trees / "Vega")]
    assert len(e.cli.briefs) == int(step == "brief")
    monkeypatch.setattr(spawn.clocktime, "now", lambda: now + 2 * spawn.LEASE)
    with Store.open(e.root, "operator") as store:
        assert store.needs_reconciliation(store.get(c.Item, item.id))
    with pytest.raises(HTTPException) as replay:
        e.run()
    assert "reconciliation_required" in str(replay.value.detail)
    with Store.open(e.root, "operator") as store:
        item = store.get(c.Item, item.id)
        assert store.needs_reconciliation(item)
        assert item.reconciliation and item.reason and step in item.reason
        if step == "branch":
            assert "branch at planned SHA" in item.reason
        if step in ("worktree", "checkout"):
            assert "directory present" in item.reason
    for changes in ({}, dict(request_id="L8", retry=item.id, expected_version=item.version)):
        with pytest.raises(HTTPException) as error:
            e.run(**changes)
        assert "reconciliation_required" in str(error.value.detail)
    assert e.records(c.Item)[0] == item


@pytest.mark.parametrize("kind", ["junction", "symlink"] if os.name == "nt" else ["symlink"])
def test_parent_replaced_before_mkdir(setup, monkeypatch, kind):
    from backend.agentops import workspace
    e = setup
    worktree(e)
    parent = e.trees / "Nova"
    parent.mkdir()
    e.spec["workspace"]["path"] = "Nova/Vega"
    destination = workspace.destination
    calls = 0

    def swapped(*args):
        nonlocal calls
        path = destination(*args)
        calls += 1
        if calls == 3:
            parent.rename(e.trees / "Sol")
            link_directory(parent, e.repo, kind)
        return path

    monkeypatch.setattr(workspace, "destination", swapped)
    item = e.run()
    assert not (e.repo / "Vega").exists()
    assert item["error"] == "reconciliation_required"
    assert not e.cli.opened
    assert [(r.kind, r.owner) for r in e.records(c.Resource)] == [("branch", ATLAS)]


def test_registry_remains_independent_when_team_mode_is_off(setup, monkeypatch):
    e = setup
    monkeypatch.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: False})
    assert spawn.registry.registry_enabled(e.root, "app")
    empty = e.root / "Nova"
    assert not spawn.registry.registry_enabled(empty, "app")
    with pytest.raises(HTTPException):
        spawn.run(SimpleNamespace(data_root=empty), "operator", e.body, hub=None)
    assert not Store.exists(empty) and not empty.exists()


def test_occupied_after_git_needs_reconciliation(setup, monkeypatch):
    e = setup
    worktree(e)

    def occupied(*_):
        raise spawn.Occupied("Occupied")

    monkeypatch.setattr(spawn.registry, "register", occupied)
    item = e.run()
    assert git(e.repo, "rev-parse", "feat/vega")
    assert item["error"] == "reconciliation_required" and not item["retry"]
    assert e.records(c.Effect)[0].status == "reconcile"


def test_nested_branch_conflict_is_not_an_exact_match(setup):
    e = setup
    worktree(e)
    git(e.repo, "branch", "feat/vega")
    e.spec["workspace"]["branch"] = "feat"
    item = e.run()
    assert item["error"] == "occupied" and "nested" in item["reason"]
    assert not e.records(c.Resource)


@pytest.mark.parametrize("tool,exe,flag", [
    ("claude-code", "claude", ""),
    ("codex", "codex --no-daemon", ""),
    ("opencode", "opencode", "--prompt "),
    ("antigravity", "agy", "--prompt-interactive "),
])
def test_task_and_new_commands(monkeypatch, tool, exe, flag):
    monkeypatch.setattr(termlib, "codex_in_terminal", lambda: "codex --no-daemon")
    task = {"id": "tk_00000001", "title": "Atlas"}
    brief = termlib.quote_for("bash", termlib.task_prompt(task))
    wait = termlib.quote_for("bash", "Connect to Slightly Parallel. Wait for your assignment in messages {}.")
    model = termlib.quote_for("bash", "Vega")
    assert termlib.start_command(tool, task, "bash") == f"{exe} {flag}{brief}"
    assert termlib.start_command(tool, None, "bash") == f"{exe} {flag}{wait}"
    assert termlib.start_command(tool, None, "bash", model="Vega") == f"{exe} --model {model} {flag}{wait}"
