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

    def open(self, sid, project, name, directory, cli, model, reasoning=""):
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
    monkeypatch.setattr(spawn.access, "member",
                        lambda _, agent="", *__: {"session_ref": "session-Vega" if agent == VEGA else "session-Atlas"})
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
    view = SimpleNamespace(data_root=root, agents=lambda: [])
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


def test_external_brief_names_only_missing_project_rules(setup, monkeypatch):
    from backend.agentops import spawn_mcp

    e = setup
    for name in ("CLAUDE.md", "SLIGHTLY-PARALLEL.md", "AGENTS.md"):
        (e.repo / name).write_text("Sirius", encoding="utf-8")
    assert not spawn_mcp.contract_hint(e.root, "app", e.repo, "claude-code")
    (e.trees / "AGENTS.md").write_text("Sol", encoding="utf-8")
    hint = spawn_mcp.contract_hint(e.root, "app", e.trees, "codex")
    assert "SLIGHTLY-PARALLEL.md" in hint and "CLAUDE.md" not in hint and "AGENTS.md" not in hint
    with monkeypatch.context() as denied:
        kind = type(e.repo)
        is_file = kind.is_file

        def check(path):
            if path == e.trees / "SLIGHTLY-PARALLEL.md":
                raise PermissionError
            return is_file(path)

        denied.setattr(kind, "is_file", check)
        assert "CLAUDE.md" in spawn_mcp.contract_hint(e.root, "app", e.trees, "claude-code")
    e.spec["workspace"] = dict(type="directory", root=str(e.trees), path="Nova")
    assert e.run()["stage"] == "ready"
    brief, = e.cli.briefs
    assert all(name in brief for name in ("CLAUDE.md", "SLIGHTLY-PARALLEL.md", "AGENTS.md"))
    assert "Sirius" not in brief and not list((e.trees / "Nova").iterdir())


def test_project_needs_no_git_and_no_repeated_launch(setup):
    e = setup
    result = e.run()
    assert result["stage"] == "ready" and result["delivery_status"] == "delivered"
    assert e.run() == result and len(e.cli.opened) == 1
    assert e.cli.opened[0][1] == e.repo and not e.records(c.Resource)
    assert "Start now" in e.cli.briefs[0]
    assert e.records(c.Assignment)[0].status == "started"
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
    assert "Wait for the coordinator" in e.cli.briefs[0]
    assert len(e.cli.opened) == len(e.cli.briefs) == 1
    assert e.records(c.Assignment)[0].status == "delivered"
    assert git(e.trees / "Vega", "symbolic-ref", "HEAD") == "refs/heads/feat/vega"


def test_partial_git_does_not_take_racing_path(setup, monkeypatch):
    e = setup
    worktree(e)
    e.spec["workspace"].update(temporary=True, expires_at="2031-01-01T12:00:00Z")
    create = spawn.Worktree.create_branch

    def raced(plan):
        create(plan)
        plan.path.mkdir()
        (plan.path / "Nova").write_text("Nova")

    monkeypatch.setattr(spawn.Worktree, "create_branch", raced)
    result = e.run()
    assert result["failed_step"] == "worktree" and result["error"] == "occupied"
    assert [(r.kind, r.owner) for r in e.records(c.Resource)] == [("branch", ATLAS)]
    assert e.records(c.Resource)[0].expires_at.year == 2031
    assert e.records(c.Workspace)[0].temporary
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
    assert all(r.expires_at.year == 2031 for r in e.records(c.Resource) if r.owner == VEGA)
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
        assert result["error"] == "cli_unavailable" and not result["retry"] and not e.records(c.Resource)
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
                  agent_id=ATLAS, actions=["spawn", "connect", "graph"],
                  scope=c.Scope(projects=["app"], limits={"spawn": 1}))
    e.cli.fail = "identity"
    assert spawn.run(e.view, ATLAS, e.body, hub=None)["items"][0]["stage"] == "failed"
    result = spawn.run(e.view, ATLAS, e.body | {"request_id": "L8"}, hub=None)
    assert result["items"][0]["error"] == "forbidden"
    assert len(e.cli.opened) == 1


def test_executable_returns_after_update(setup, monkeypatch):
    from backend.agentops.spawn_terminal import Terminal

    e = setup
    monkeypatch.setattr(e.cli, "check", Terminal(e.view, None).check)
    monkeypatch.setenv("PATH", str(e.repo))
    failed = e.run()
    assert failed["reason_code"] == "cli_unavailable" and failed["retry"]
    assert not e.cli.opened and not e.records(c.Workspace)

    def retry(item, key):
        return e.run(request_id=key, expected_version=item["version"], retry=item["id"])

    missing = retry(failed, "Sol")
    assert missing["retry"] and not e.cli.opened
    program = e.repo / ("claude.exe" if os.name == "nt" else "claude")
    program.write_bytes(b"Vega")
    program.chmod(0o700)
    ready = retry(missing, "Nova")
    assert ready["id"] == failed["id"] and ready["stage"] == "ready"
    assert retry(missing, "Nova") == ready and len(e.cli.opened) == 1


def test_a_page_never_searches_the_path_itself(monkeypatch):
    """On Windows a search is some 3000 file calls, and beside a busy server each waits a turn."""
    import threading

    from backend.agentops import spawn_terminal

    searched, go = [], threading.Event()

    def launchable(cli):
        searched.append(threading.get_ident())
        assert go.wait(5)
        return cli in here

    here, now = {"codex"}, [1000.0]
    monkeypatch.setattr(spawn_terminal, "_found", spawn_terminal.Found())
    monkeypatch.setattr(spawn_terminal, "launchable", launchable)
    monkeypatch.setattr(spawn_terminal.time, "monotonic", lambda: now[0])

    def settled():
        go.set()
        spawn_terminal._found.searching.join(5)
        go.clear()

    assert spawn_terminal.clis() == list(termlib.TOOL_EXECUTABLE)  # Not known yet: a launch looks for itself.
    assert spawn_terminal.clis() == list(termlib.TOOL_EXECUTABLE)  # And one search at a time.
    settled()
    assert spawn_terminal.clis() == ["codex"] and len(searched) == 4
    here.add("claude-code")
    now[0] += 61
    assert spawn_terminal.clis() == ["codex"]  # The minute is over: the page still does not wait.
    settled()
    assert spawn_terminal.clis() == ["claude-code", "codex"]
    assert threading.get_ident() not in searched and len(searched) == 8


@pytest.mark.parametrize("absent", ["cursor", "opencode"])  # Unknown, and known but not on this computer.
def test_a_launch_without_its_cli_can_take_another(setup, monkeypatch, absent):
    """The form may offer an absent one for the first seconds of the server. The launch itself refuses it."""
    from backend.agentops import spawn_terminal

    e = setup
    monkeypatch.setattr(e.cli, "check", spawn_terminal.Terminal(e.view, None).check)
    monkeypatch.setenv("PATH", str(e.repo))
    program = e.repo / ("codex.exe" if os.name == "nt" else "codex")
    program.write_bytes(b"Vega")
    program.chmod(0o700)
    assert list(filter(spawn_terminal.launchable, termlib.TOOL_EXECUTABLE)) == ["codex"]
    e.spec["cli"] = absent
    failed = e.run()
    assert failed["reason_code"] == "cli_unavailable" and failed["retry"]

    def retry(key, **changed):
        with monkeypatch.context() as now:
            for field, value in changed.items():
                now.setitem(e.spec, field, value)
            return e.run(request_id=key, expected_version=failed["version"], retry=failed["id"])

    with pytest.raises(HTTPException) as other:
        retry("Sol", cli="codex", name="Sirius")
    assert other.value.status_code == 409 and not e.cli.opened
    ready = retry("Nova", cli="codex", model="gpt-vega")
    assert ready["id"] == failed["id"] and ready["stage"] == "ready"
    saved = e.records(c.Item)[0].parameters
    assert (saved["cli"], saved["model"]) == ("codex", "gpt-vega") and len(e.cli.opened) == 1


@pytest.mark.parametrize("kind", ["directory", "worktree", "existing"])
def test_external_antigravity_sets_up_worktree_hooks_and_mcp(setup, kind):
    import json
    from unittest.mock import Mock

    from backend import setup_work
    from backend.agentops import spawn_mcp
    from backend.agentops.spawn_terminal import Terminal

    e = setup
    if kind == "worktree":
        worktree(e)
        place = dict(type="worktree", branch="feat/agy", path="Vega")
    elif kind == "directory":
        place = dict(type="directory", path="Vega", root=str(e.trees))
    else:
        (e.trees / "Vega").mkdir()
        place = dict(type="existing", path="Vega", root=str(e.trees), access="writer", purpose="Vega")
    e.spec.update(cli="antigravity", reasoning="high", workspace=place)
    preview = e.run(preview=True)
    assert "error" not in preview and "failure" not in preview
    assert preview["parameters"]["reasoning"] == "high"

    url = "http://127.0.0.1:8123"
    opened_cmds = []
    hub = Mock()
    hub.open_agent.side_effect = lambda *args, **kw: opened_cmds.append(args[-1])
    adapter = Terminal(e.view, hub, url)
    e.cli.open = lambda sid, project, name, directory, cli, model, reasoning="": (
        e.cli.opened.append((sid, directory)),
        adapter.open(sid, project, name, directory, cli, model, reasoning),
    )

    ready = e.run()
    assert ready["stage"] == "ready", ready
    target = e.trees / "Vega"
    assert opened_cmds and opened_cmds[0].startswith("agy --no-server --effort ")
    assert "high" in opened_cmds[0] and "--prompt-interactive " in opened_cmds[0]
    hooks_file = target / ".agents" / "hooks.json"
    mcp_file = target / ".agents" / "mcp_config.json"
    assert hooks_file.is_file() and mcp_file.is_file()
    assert not (e.repo / ".agents").exists()

    mcp_cfg = json.loads(mcp_file.read_text(encoding="utf-8"))
    sp_entry = mcp_cfg["mcpServers"]["slightly-parallel"]
    assert sp_entry["cwd"] == str(target)
    assert sp_entry["env"]["SP_MCP_TOOL"] == "antigravity"
    assert sp_entry["env"]["SP_API"] == url
    assert setup_work.is_setup_artifact(target, ".agents/hooks.json")
    assert setup_work.is_setup_artifact(target, ".agents/mcp_config.json")

    # Idempotent re-run preserves other MCP servers and refuses conflicting project hooks.
    mcp_cfg["mcpServers"]["custom"] = {"command": "echo"}
    mcp_file.write_text(json.dumps(mcp_cfg), encoding="utf-8")
    command = termlib.start_command("antigravity", None, reasoning="medium", launch_sid="Vega")
    assert spawn_mcp.command_for(e.root, "app", target, command, url) == (command, "")
    assert "custom" in json.loads(mcp_file.read_text(encoding="utf-8"))["mcpServers"]
    assert spawn_mcp.command_for(e.root, "app", e.repo, command, url) == (command, "")
    assert not (e.repo / ".agents").exists()

    original_hooks = hooks_file.read_text(encoding="utf-8")
    hooks_file.write_text(original_hooks.replace("--project app", "--project nova"), encoding="utf-8")
    with pytest.raises(Unavailable) as conflict:
        adapter.open("Vega", "app", "Vega", target, "antigravity", "", "high")
    assert spawn.reasons.of(str(conflict.value)) == {
        "reason_code": "hooks_conflict",
        "reason_args": {"cli": "Antigravity"},
    }


def test_external_opencode_has_its_own_setup(setup, monkeypatch):
    import json

    from backend.agentops import spawn_mcp
    from backend import setup_commands as integration

    e = setup
    url = "http://127.0.0.1:8123"
    command = termlib.start_command("opencode", None, launch_sid="Vega")
    monkeypatch.setenv("OPENCODE_CONFIG", "Sirius")
    e.spec.update(cli="opencode", workspace={"type": "directory", "path": "Vega"})
    assert e.run(preview=True)["error"] == "cli_unavailable"
    assert not list(e.trees.iterdir())
    assert spawn_mcp.command_for(e.root, "app", e.repo, command, url) == (command, "")
    assert os.environ["OPENCODE_CONFIG"] == "Sirius"
    monkeypatch.delenv("OPENCODE_CONFIG")
    data = e.root / "Atlas & Vega's"
    data.mkdir()
    result = spawn_mcp.command_for(data, "app", e.trees, command, url)
    config = data / ".setup" / "agentops-opencode-app.json"
    plugin = config.with_suffix(".js")
    assert result == (command, str(config))
    from unittest.mock import Mock

    from backend.agentops.spawn_terminal import Terminal

    hub = Mock()
    adapter = Terminal(SimpleNamespace(data_root=data), hub, url)
    adapter.open("Vega", "app", "Vega", e.trees, "opencode", "")
    assert hub.open_agent.call_args.kwargs == {"opencode_config": str(config)}
    assert hub.open_agent.call_args.args[-1] == command
    assert json.loads(config.read_text(encoding="utf-8")) == {
        "mcp": {"slightly-parallel": integration.opencode_mcp_entry(integration.mcp_server_entry(url))},
        "plugin": [plugin.as_uri()],
    }
    assert plugin.read_text(encoding="utf-8") == integration.compose_opencode_plugin("app", data)
    assert "OPENCODE_CONFIG" not in os.environ and not list(e.trees.iterdir())
    if os.name != "nt":
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in (plugin, config))


@pytest.mark.parametrize("enabled", [True, False])
def test_opencode_environment_is_per_terminal(setup, monkeypatch, enabled):
    from unittest.mock import Mock

    from backend.terminal_hub import TerminalHub

    e = setup
    config = str(e.root / "Atlas & Vega.json") if enabled else ""
    opening = Mock()
    monkeypatch.setattr(termlib, "uses_tmux", lambda _: True)
    monkeypatch.setattr(termlib, "tmux_starting", opening)
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda _: "1")
    folder = termlib.confirm_folder(str(e.trees))
    row = termlib.open_session(e.root, {}, kind="shell", project="app", cwd=folder.path,
                               expected_cwd=folder, agent_folder=folder, opencode_config=config)
    argv = opening.call_args.args
    assert (f"OPENCODE_CONFIG={config}" in argv) == enabled
    assert "OPENCODE_CONFIG" not in str(row)
    pty = Mock(return_value=Mock(pid=0))
    hub = TerminalHub(pty, Mock())
    hub.hold_plain(e.root, dict(row, backend="plain"), limit=1, opencode_config=config)
    assert pty.call_args.args[5].get("OPENCODE_CONFIG") == (config or None)
@pytest.mark.parametrize("confirmation", ["read", "accept", "hook", "stop", "land", "other"])
def test_delayed_brief_is_confirmed_without_resending(setup, monkeypatch, confirmation):
    from backend import msgledger
    from backend.agentops import delivery, work
    from backend.agentops.spawn_terminal import Terminal

    e = setup
    monkeypatch.setattr(spawn.roles.msgdeliver, "try_delivery", lambda *_: None)
    monkeypatch.setattr(e.cli, "brief", Terminal(e.view, None).brief)
    assert e.run()["delivery_status"] == "pending"
    delivery.retry(e.view)
    item, = e.records(c.Item)
    job, = e.records(c.Assignment)
    assert item.delivery_status == "pending" and job.status == "sent"
    from backend.agentops.journal import load

    path = e.root / "agentops" / "commands.csv"
    with Store.open(e.root, "operator") as store:
        assert load(path).pending_briefs == store._state.pending_briefs
        assert item.id in store._state.pending_briefs
    message, = msgledger.read_rows(e.root)
    if confirmation == "read":
        assert msgledger.inbox(e.root, VEGA)["unread"][0]["id"] == message["id"]
    elif confirmation == "hook":
        assert msgledger.claim_for_hook(e.root, VEGA)[0]["id"] == message["id"]
    elif confirmation == "stop":
        assert msgledger.stop_notice(e.root, VEGA)
    elif confirmation == "land":
        assert msgledger.take_marker(e.root, VEGA, msgledger.wake_text(message))
    elif confirmation == "accept":
        with Store.open(e.root, VEGA, e.view, write=True) as store:
            work.advance(store, "app", job, "accept", {})
    else:
        row = dict(message, to_agent=ATLAS, read_at=message["sent_at"])
        monkeypatch.setattr(msgledger, "find_many", lambda *_: {message["id"]: row})
    with monkeypatch.context() as off:
        off.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: False})
        delivery.retry(e.view)
        assert e.records(c.Item) == [item]
    delivery.retry(e.view)
    after, = e.records(c.Item)
    assignment, = e.records(c.Assignment)
    if confirmation == "other":
        assert (item, job) == (after, assignment)
    else:
        assert after.delivery_status == "delivered"
        assert not load(path).pending_briefs
        assert assignment.status == ("accepted" if confirmation == "accept" else "started")
    delivery.retry(e.view)
    assert e.records(c.Item) == [after] and e.records(c.Assignment) == [assignment]
    assert len(msgledger.read_rows(e.root)) == 1


def test_brief_index_follows_committed_records():
    from backend.agentops.journal import Fold, encode

    seat = dict(id="Atlas", version=1, hub_id="Sirius", agent_id=VEGA)
    item = dict(id="Vega", version=1, stage="ready", delivery_status="pending", participation_id="Atlas")
    effect = dict(id="Nova", version=1, object_id="Vega", operation="brief", status="done", result_id="Sol")

    def apply(state, *records):
        changes = [(f"Astra-{state.rows}-{i}", kind, row, "brief") for i, (kind, row) in enumerate(records)]
        state.apply(("operator", c.timestamp(), "", "", "", "", encode(changes), "brief"))

    for status in ("pending", "delivered"):
        for reverse in (False, True):
            state = Fold()
            records = [("Item", dict(item, delivery_status=status)), ("Effect", effect)]
            apply(state, ("Participation", seat), *(reversed(records) if reverse else records))
            assert state.pending_briefs == ({"Vega": ("Nova", "Atlas")} if status == "pending" else {})
    state = Fold()
    apply(state, ("Participation", seat), ("Item", item), ("Effect", effect))
    apply(state, ("Effect", dict(effect, id="Sol", result_id=None)),
          ("Effect", dict(effect, id="Sirius", operation="session")))
    assert state.pending_briefs == {"Vega": ("Nova", "Atlas")}
    apply(state, ("Effect", dict(effect, id="Astra")))
    assert state.pending_briefs == {"Vega": ("Astra", "Atlas")}
    apply(state, ("Participation", dict(seat, version=2, left_at=c.timestamp())))
    assert not state.pending_briefs


def test_external_codex_uses_setup_hooks(setup, monkeypatch):
    import json
    import tomllib

    from backend import integration_text
    from backend.agentops import spawn_mcp
    from backend.setup_commands import hook_command

    e = setup
    data = e.root / "Atlas & Vega's"
    data.mkdir()
    url = "http://127.0.0.1:8123"
    monkeypatch.setattr(termlib, "command_family", lambda: "bash")
    monkeypatch.setattr(termlib, "codex_in_terminal", lambda: "codex --no-daemon")
    flags = spawn_mcp._codex_flags(data, "app", e.trees)
    expected, _ = integration_text._upsert_hooks(
        "", hook_command("app", data, tool="codex"), label=".codex/hooks.json",
        events=integration_text.CODEX_EVENTS, data_root=str(data))
    assert tomllib.loads("\n".join(flags)) == json.loads(expected)
    commands = (termlib.start_command("codex", None, launch_sid="Vega"),
                termlib.fork_command("codex", "Astra", ""))
    for command in commands:
        assert spawn_mcp.command_for(data, "app", e.repo, command, url) == (command, "")
        external, config = spawn_mcp.command_for(data, "app", e.trees, command, url)
        assert not config and external.count(" -c ") == len(flags)
        assert external.endswith(command.removeprefix("codex"))
        assert all(termlib.ansi_quote(flag) in external for flag in flags)
    assert not list(e.trees.iterdir()) and not list(data.iterdir())
    tracked = e.trees / ".codex" / "hooks.json"
    tracked.parent.mkdir()
    mixed = json.loads(expected)
    mixed["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "Sol"}]})
    tracked.write_text(json.dumps(mixed), encoding="utf-8")
    assert not spawn_mcp._codex_flags(data, "app", e.trees)
    del mixed["hooks"]["UserPromptSubmit"]
    tracked.write_text(json.dumps(mixed), encoding="utf-8")
    extra, = spawn_mcp._codex_flags(data, "app", e.trees)
    assert extra.startswith("hooks.UserPromptSubmit=") and "Sol" not in extra
    assert json.loads(tracked.read_text(encoding="utf-8")) == mixed
    from backend.agentops.spawn_terminal import Terminal

    adapter = Terminal(SimpleNamespace(data_root=data), SimpleNamespace(), url)
    for local in (expected.replace("--project app", "--project nova"), "{"):
        tracked.write_text(local, encoding="utf-8")
        with pytest.raises(Unavailable) as failure:
            adapter.open("Vega", "app", "Vega", e.trees, "codex", "")
        assert spawn.reasons.of(str(failure.value)) == {"reason_code": "hooks_conflict", "reason_args": {"cli": "Codex"}}
        assert tracked.read_text(encoding="utf-8") == local
    monkeypatch.setattr(termlib, "command_family", lambda: "powershell")
    arguments = [spawn_mcp._codex_argument(flag) for flag in flags]
    decoded = "\n".join(arg[1:-1].replace("''", "'") for arg in arguments)
    assert tomllib.loads(decoded) == json.loads(expected)
    from backend import setup_commands as integration

    monkeypatch.setattr(integration, "hook_command", lambda *a, **kw: "Vega\x7f")
    special = spawn_mcp._codex_flags(data, "app", e.repo)
    assert all(r"\u007f" in flag for flag in special)
    assert tomllib.loads("\n".join(special))["hooks"]["Stop"][0]["hooks"][0]["command"] == "Vega\x7f"


def test_external_claude_inherits_the_registered_worktree_hooks(setup):
    from backend.agentops import spawn_mcp
    from backend.integration_text import CLAUDE_EVENTS, _upsert_hooks
    from backend.setup_commands import hook_command

    e = setup
    worktree(e)
    copy = e.trees / "Vega"
    git(e.repo, "worktree", "add", "-b", "Vega", str(copy))
    settings = e.repo / ".claude/settings.local.json"
    settings.parent.mkdir()
    hooks, _ = _upsert_hooks("", hook_command("app", e.root), events=CLAUDE_EVENTS, data_root=str(e.root))
    settings.write_text(hooks, encoding="utf-8")
    command, _ = spawn_mcp.command_for(e.root, "app", copy, "claude", "http://127.0.0.1:8123")
    assert "--settings" not in command and "--mcp-config" in command
    assert not (copy / ".claude").exists()


def test_external_claude_adds_only_missing_setup_hooks(setup, monkeypatch):
    import json

    from backend.agentops import spawn_mcp
    from backend.integration_text import CLAUDE_EVENTS

    e = setup
    data = e.root / "Vega"
    data.mkdir()
    monkeypatch.setattr(termlib, "command_family", lambda: "bash")
    entry = {"command": "Atlas"}

    def options():
        return spawn_mcp._claude_options(data, "mcp", e.trees, entry)

    full = options()
    assert "--settings" in full
    assert json.loads(spawn_mcp.config_path(data).read_text(encoding="utf-8")) == {"mcpServers": {"slightly-parallel": entry}}
    original, = (data / ".setup").glob("agentops-claude-settings-*.json")
    settings = json.loads(original.read_text(encoding="utf-8"))
    assert set(settings["hooks"]) == set(CLAUDE_EVENTS)
    local = e.trees / ".claude/settings.local.json"
    local.parent.mkdir()
    settings["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "Sirius"}]})
    local.write_text(json.dumps(settings), encoding="utf-8")
    assert "--settings" not in options()
    del settings["hooks"]["UserPromptSubmit"]
    local.write_text(json.dumps(settings), encoding="utf-8")
    partial = options()
    assert "--settings" in partial and partial != full
    extra, = set(original.parent.glob("agentops-claude-settings-*.json")) - {original}
    assert set(json.loads(extra.read_text(encoding="utf-8"))["hooks"]) == {"UserPromptSubmit"}
    assert "Sirius" not in extra.read_text(encoding="utf-8")
    assert json.loads(local.read_text(encoding="utf-8")) == settings
    assert options() == partial
    local.write_text(original.read_text(encoding="utf-8").replace("--project mcp", "--project nova"), encoding="utf-8")
    with pytest.raises(Unavailable) as failure:
        options()
    assert spawn.reasons.of(str(failure.value)) == {"reason_code": "hooks_conflict", "reason_args": {"cli": "Claude Code"}}


def test_external_claude_uses_project_setup_without_copying_files(setup, monkeypatch):
    import json

    from backend.agentops.spawn_terminal import Terminal
    from backend.setup_commands import mcp_server_entry

    e = setup
    source = e.repo / "Atlas & Vega's"
    source.mkdir()
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": source})
    settings = source / ".mcp.json"
    url = "http://127.0.0.1:8123"
    entry = mcp_server_entry(url)
    settings.write_text(json.dumps({"mcpServers": {"Sirius": entry}}), encoding="utf-8")
    commands = []
    data = e.root / "Atlas & Vega's"
    data.mkdir()
    adapter = Terminal(SimpleNamespace(data_root=data), SimpleNamespace(open_agent=lambda *args: commands.append(args[-1])), url)
    adapter.open("Vega", "app", "Vega", source, "claude-code", "")
    adapter.open("Vega", "app", "Vega", e.trees, "codex", "")
    assert all("--mcp-config" not in line for line in commands)
    adapter.open("Vega", "app", "Vega", e.trees, "claude-code", "Sol")
    fork = termlib.fork_command("claude-code", "Astra", "")
    adapter.start("Vega", "app", "Vega", e.trees, fork)
    from backend.agentops.spawn_mcp import config_path
    config = config_path(data)
    assert json.loads(config.read_text(encoding="utf-8")) == {"mcpServers": {"slightly-parallel": entry}}
    suffix = " --mcp-config " + termlib.quote_for(termlib.command_family(), str(config.resolve()))
    from backend.integration_text import CLAUDE_EVENTS, _upsert_hooks
    from backend.setup_commands import hook_command

    hooks = config_path(data, f"agentops-claude-settings-app-{'1' * len(CLAUDE_EVENTS)}.json")
    suffix += " --settings " + termlib.quote_for(termlib.command_family(), str(hooks.resolve()))
    expected, _ = _upsert_hooks("", hook_command("app", data), events=CLAUDE_EVENTS, data_root=str(data))
    assert hooks.read_text(encoding="utf-8") == expected
    assert "--settings" not in commands[0]
    assert commands[2] == termlib.start_command("claude-code", None, model="Sol", launch_sid="Vega") + suffix
    assert commands[3].startswith(fork + " ") and commands[3].endswith(suffix)
    assert not list(e.trees.iterdir())
    tracked = e.trees / ".mcp.json"
    tracked.write_bytes(config.read_bytes())
    adapter.open("Vega", "app", "Vega", e.trees, "claude-code", "")
    assert commands[-1] == commands[0] + suffix
    assert tracked.read_bytes() == config.read_bytes()
    if os.name != "nt":
        from backend.agentops.spawn_terminal import Unavailable

        other = e.root / "Sol"
        other.mkdir()
        (other / ".setup").symlink_to(e.trees, target_is_directory=True)
        unsafe = Terminal(SimpleNamespace(data_root=other), adapter.hub, url)
        with pytest.raises(Unavailable):
            unsafe.open("Vega", "app", "Vega", e.trees, "claude-code", "")
        assert list(e.trees.iterdir()) == [tracked]


@pytest.mark.parametrize(("cursor", "footer"), [(46, ""), (48, " · ^c quit")], ids=["0.167.0", "0.179.0"])
def test_wrapped_codex_trust(setup, monkeypatch, cursor, footer):
    from backend.agentops.spawn_terminal import Terminal

    e = setup
    screen = (
        "\n  Folder access\n  Atlas\n\n"
        "  Trust this folder? Codex can read, edit, and run files here, subject to your permission settings. "
        "Folder settings can run code automatically, even without a model request. Continue only if you\n"
        "  trust these files. Your trust decision will be saved.\n\n"
        "› 1. Trust and continue\n  2. Back to Agent Command Center\n\n  enter continue · esc back" + footer
    )
    frame = [str(cursor), "1", screen + "\n" * 40]
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda root, sids: {"Vega": frame})

    def question(activity):
        return termlib._startup_questions(e.root, [("Vega", "codex", "1", activity)])["Vega"]

    assert question(1) == "trust"
    hub = SimpleNamespace(listed=lambda *a, **kw: {"startup_question": question(1)})
    monkeypatch.setattr(e.cli, "identify", Terminal(e.view, hub).identify)
    e.spec["cli"] = "codex"
    result = e.run()
    assert (result["reason_code"], result["reason_args"]) == ("cli_asks_trust", {"cli": "Codex"}) and result["session_id"]
    assert not e.cli.briefs and len(e.cli.opened) == 1
    with monkeypatch.context() as off:
        off.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: False})
        assert not question(1)
    frame[:] = ["12", "4", screen + "\n\n› Vega"]
    assert not question(2)
    frame[:] = ["2", "1", "Trust this folder?\n  Select login method\n› 1. Trust and continue\n  2. Back"]
    assert question(3) == "login"


@pytest.mark.parametrize(("asked", "row", "footer"), [
    (" Trust this folder?\n\n /tmp/trees/Astra\n\n Files here can run code without asking. Learn more\n\n", 6,
     "enter to confirm · esc to cancel"),
    # Claude Code 2.1.312, the version CI pins.
    (" Accessing workspace:\n\n /tmp/trees/Astra\n\n Quick safety check: Is this a project you created or one you trust? "
     "(Like your own code, a well-known open source project, or work from your team). If not, take a moment to review "
     "what's in this\n folder first.\n\n Claude Code'll be able to read, edit, and execute files here.\n\n Security guide\n\n",
     11, "Enter to confirm · Esc to cancel"),
], ids=["new", "2.1.312"])
def test_claude_trust_with_exit_selected(setup, monkeypatch, asked, row, footer):
    screen = asked + " ❯ No, exit\n   Yes, I trust this folder\n\n " + footer
    frame = [str(row), "1", screen]
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda *_: {"Vega": frame})

    def question(stamp):
        return termlib._startup_questions(setup.root, [("Vega", "claude-code", "1", stamp)])["Vega"]

    assert question(1) == "trust"
    with monkeypatch.context() as off:
        off.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: False})
        assert not question(1)
    frame[:] = [str(row + 1), "1", screen.replace("❯ No", "  No").replace("  Yes", "❯ Yes")]
    assert question(2) == "trust"
    frame[:] = [str(row), "1", screen + "\n❯ Vega"]
    assert not question(3)
    frame[2] = screen.replace("❯", " ")
    assert not question(4)


def test_codex_hooks_need_review(setup, monkeypatch):
    menu = (
        "Hooks need review\n  1 hook is new or changed.\n"
        "  Hooks can run outside the sandbox after you trust them.\n\n\n"
        "› 1. Review hooks\n  2. Trust all and continue\n  3. Continue without trusting (hooks won't run)\n\n"
        "  enter confirm · esc skip"
    )
    frame = ["5", "1", menu]
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda *_: {"Vega": frame})

    def question(stamp):
        return termlib._startup_questions(setup.root, [("Vega", "codex", "1", stamp)])["Vega"]

    assert question(1) == "trust"
    with monkeypatch.context() as off:
        off.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: False})
        assert not question(1)
    frame[2] = menu.replace("1 hook is", "3 hooks are").replace("› 1.", "  1.").replace("  2.", "› 2.")
    assert question(2) == "trust"
    frame[2] = menu.replace("trusting (hooks", "trusting\n     (hooks")
    assert question(3) == "trust"
    for stamp, screen in enumerate((menu + "\n› Vega", menu.replace("›", " "), menu.replace("Review hooks", "Sol")), 4):
        frame[2] = screen
        assert not question(stamp)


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
    e.spec["workspace"] = {"type": "directory", "path": "Vega"}
    with pytest.raises(HTTPException) as error:
        e.run()
    assert error.value.status_code == 409 and "Registry is off" in str(error.value.detail)
    assert not (e.trees / "Vega").exists()
    worktree(e)
    monkeypatch.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: False})
    with pytest.raises(HTTPException):
        e.run(request_id="L8")
    assert not e.records(c.Item) and not e.records(c.Resource)
    assert not git(e.repo, "branch", "--list", "feat/vega") and not e.cli.opened


def test_zero_config_worktree_auto_enables_registry_and_defaults(tmp_path, monkeypatch):
    from backend.agentops import spawn_repository, spawn_terminal

    root = tmp_path / "data"
    root.mkdir()
    repo = tmp_path / "app"
    repo.mkdir()
    git(repo, "init", "-b", "master")
    git(repo, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
        "commit", "--allow-empty", "-m", "Initial master")
    master_sha = git(repo, "rev-parse", "master")
    assert spawn_repository.default_base(repo) == "master"

    monkeypatch.setattr(spawn.roles.msgdeliver, "chat_meta",
                        lambda *_: {"agent_id": VEGA, "session_ref": "session-Vega"})
    monkeypatch.setattr(app_settings, "load", lambda _: {agent_roles.SETTING: True, "terminal.agent": "codex"})
    monkeypatch.setattr(spawn.access, "member",
                        lambda _, agent="", *__: {"session_ref": "session-Vega" if agent == VEGA else "session-Atlas"})
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": repo})
    monkeypatch.setattr(spawn_terminal, "launchable", lambda name: name in ("claude-code", "codex"))
    cli = CLI()
    monkeypatch.setattr(spawn, "Terminal", lambda *_: cli)
    view = SimpleNamespace(data_root=root, agents=lambda: [])

    with Store.open(root, "operator", write=True) as store:
        team = store.add(c.Team, "team", name="Atlas", projects=["app"])
        lead = store.add(c.Hub, "hub", team_id=team.id, name="Atlas", purpose="coordinate")
        store.add(c.Participation, "join", hub_id=lead.id, agent_id=ATLAS, session_ref="session-Atlas",
                  joined_at=c.timestamp())

    # Zero ProjectSettings, zero work hubs in the team, no .worktrees folder on disk,
    # and minimal item (no hub_id/mode/start/cli/branch/path/base/root).
    default_trees = repo.parent / ".worktrees"
    assert not default_trees.exists()
    body = {
        "project": "app",
        "team_id": team.id,
        "request_id": "zero-cfg",
        "items": [{
            "key": "w1",
            "name": "Vega",
            "role_id": "worker",
            "goal": "Zero Config Feature",
            "workspace": {"type": "worktree"},
        }],
    }
    preview = spawn.run(view, "operator", body | {"preview": True}, hub=None)["items"][0]
    assert not default_trees.exists()
    assert preview["parameters"]["cli"] == "codex" and not preview["parameters"]["hub_id"]
    assert preview["parameters"]["mode"] == "new" and preview["parameters"]["start"] == "go"
    assert preview["names"] == {
        "branch": {"name": "batch/atlas/zero-config-feature"},
        "path": {"name": "atlas-zero-config-feature"},
    }
    assert preview["base_sha"] == master_sha

    launched = spawn.run(view, "operator", body, hub=None)["items"][0]
    assert launched["stage"] == "ready", launched
    assert launched["hub_id"] and launched["hub_id"] != lead.id
    assert default_trees.is_dir()
    wt_dir = default_trees / "atlas-zero-config-feature"
    assert git(wt_dir, "branch", "--show-current") == "batch/atlas/zero-config-feature"
    assert git(wt_dir, "rev-parse", "HEAD") == master_sha

    with Store.open(root, "operator") as store:
        work_hubs = [h for h in store.all(c.Hub) if h.purpose == "work"]
        assert len(work_hubs) == 1 and work_hubs[0].id == launched["hub_id"] and work_hubs[0].manager_id == lead.id
        cfg, = store.all(c.ProjectSettings)
        assert cfg.registry is True and cfg.create_roots == [str(default_trees)]
        resources = {r.kind: r for r in store.all(c.Resource)}
        assert set(resources) == {"branch", "worktree"}
        assert resources["branch"].address == "refs/heads/batch/atlas/zero-config-feature"
        assert resources["worktree"].address == str(wt_dir)
        assert all(r.owner == VEGA for r in resources.values())
        seat = next(p for p in store.all(c.Participation) if p.agent_id == VEGA)
        assert seat.hub_id == work_hubs[0].id
        assert seat.availability == "available" and seat.idle_since is not None
        job, = store.all(c.Assignment)
        assert job.start == "go" and job.go_at is not None

    # Each further agent gets a place of its own under its name. Only a named one is shared.
    def launch(key, *items, **more):
        return spawn.run(view, "operator", {"project": "app", "team_id": team.id, "request_id": key, "items": [
            {"key": f"w{n}", "role_id": "worker"} | row for n, row in enumerate(items)], **more}, hub=None)["items"]

    fresh, = launch("free", {"name": "Sirius"}, preview=True)
    assert not fresh["parameters"]["hub_id"] and "pool" not in fresh["parameters"]
    for named in ({"pool": "vega"}, {"hub_id": launched["hub_id"]}):
        shared, = launch("shared", {"name": "Sirius"} | named, preview=True)
        assert shared["parameters"]["hub_id"] == launched["hub_id"] and "pool" not in shared["parameters"]
    for preview in (True, False):
        for key, status, items in (("taken", 409, [{"name": "VEGA"}]), ("twice", 409, [{"name": "Sol"}, {"name": "sol"}]),
                                   ("like-id", 422, [{"name": VEGA}]), ("none", 404, [{"name": "Sol", "pool": "Astra"}]),
                                   ("both", 422, [{"name": "Sol", "pool": "Vega", "hub_id": launched["hub_id"]}])):
            with pytest.raises(HTTPException) as refused:
                launch(key, *items, preview=preview)
            assert refused.value.status_code == status, (key, refused.value.detail)
    opened = len(cli.opened)
    cli.fail = "open"
    failed = launch("three", {"name": "Sol"}, {"name": "Lyra", "role_id": "critic"},
                    {"name": "Rigel", "role_id": "coordinator"})
    with Store.open(root, "operator") as store:
        hubs = {h.name: h for h in store.all(c.Hub)}
        assert {n: (hubs[n].purpose, hubs[n].manager_id) for n in ("Sol", "Lyra", "Rigel")} == {
            "Sol": ("work", lead.id), "Lyra": ("review", lead.id), "Rigel": ("coordinate", lead.id)}
        assert [i["hub_id"] for i in failed] == [hubs[n].id for n in ("Sol", "Lyra", "Rigel")]
        before = len(hubs)
    # A launch that failed leaves its place: a retry goes on in it, and another launch may name it.
    retried = failed[0]
    if retried["retry"]:
        launch("again", {"name": "Sol", "key": retried["key"]}, retry=retried["id"], expected_version=retried["version"])
    with pytest.raises(HTTPException) as refused:
        launch("new-sol", {"name": "Sol"})
    assert "pool" in str(refused.value.detail)
    joined, = launch("into", {"name": "Sol", "pool": "Sol"})
    assert joined["hub_id"] == retried["hub_id"] and len(cli.opened) >= opened
    with Store.open(root, "operator") as store:
        assert len(store.all(c.Hub)) == before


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


@pytest.mark.skipif(os.name == "nt", reason="no tmux on Windows")
@pytest.mark.parametrize("shell", ["sh", "fish", "zsh", "bash"])
def test_spawn_only_replaces_the_child_bash(tmp_path, shell):
    import base64
    import shlex

    folder = termlib.confirm_folder(str(tmp_path.resolve()))
    command = termlib.start_command("claude-code", None, launch_sid="Vega")
    ordinary = termlib.session_command(command, shell, folder, tmux=True)
    spawn_line = termlib.session_command(command, shell, folder, tmux=True, spawn_cli=True)
    if shell in ("bash", "zsh"):
        assert ordinary == spawn_line and "&& (claude " in spawn_line
        return

    def inner(line):
        script = shlex.split(line)[-1]
        if shell == "fish":
            return base64.b64decode(script.split("echo ")[1].split()[0]).decode()
        return script

    assert inner(ordinary).endswith(f"&& ({command})")
    assert inner(spawn_line).endswith(f"&& exec {command}")
    assert "builtin pwd -P" in inner(spawn_line)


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
    ("antigravity", "agy --no-server", "--prompt-interactive "),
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
    if tool == "antigravity":
        effort = termlib.quote_for("bash", "high")
        assert termlib.start_command(tool, None, "bash", model="Vega", reasoning="high") == (
            f"{exe} --model {model} --effort {effort} {flag}{wait}"
        )


def test_a_launch_can_bring_its_first_assignment_and_grants(setup, monkeypatch):
    e = setup
    sessions = {ATLAS: "session-Atlas", VEGA: "session-Vega"}
    monkeypatch.setattr(spawn.access, "member", lambda _, agent, __: {"session_ref": sessions[agent]})
    wanted = {"actions": ["spawn", "graph"], "duration_seconds": 60, "scope": {"projects": ["app"], "limits": {"spawn": 2}}}
    e.spec.pop("work")
    e.spec.update(goal=" Sirius ", grants=[wanted])
    result = e.run(request_id="full")
    assert result["stage"] == "ready", (result["failed_step"], result["reason"], result["error"])
    (job,), (grant,) = e.records(c.Assignment), e.records(c.Grant)
    work = next(w for w in e.records(c.Work) if w.id == job.work_id)
    assert work.goal == "Sirius" and "Sirius" in e.cli.briefs[0]
    # The brief says to start, so the assignment has to allow it.
    assert job.go_at is not None
    assert (grant.agent_id, grant.session_ref, grant.issuer) == (VEGA, "session-Vega", "operator")
    assert grant.actions == ["spawn", "graph"] and grant.expires_at is not None
    assert e.run(request_id="full") == result and len(e.records(c.Grant)) == 1


def test_a_coordinator_gives_a_newcomer_no_more_than_their_own_grant(setup, monkeypatch):
    e = setup
    sessions = {ATLAS: "session-Atlas", VEGA: "session-Vega"}
    monkeypatch.setattr(spawn.access, "member", lambda _, agent, __: {"session_ref": sessions[agent]})
    with Store.open(e.root, "operator", write=True) as store:
        own = store.add(c.Grant, "granted", agent_id=ATLAS, session_ref="session-Atlas", issuer="operator",
                        scope=c.Scope(projects=["app"], limits={"spawn": 5}), delegable=["graph"],
                        actions=["spawn", "connect", "graph", "delegate"])
    e.spec.pop("work")

    def launch(key, **grant):
        e.spec.update(key=key, goal="Sirius", grants=[{"scope": {"projects": ["app"], "limits": {"spawn": 1}}} | grant])
        try:
            return spawn.run(e.view, ATLAS, e.body | {"request_id": key}, hub=None)["items"][0]
        except HTTPException as exc:
            return {"stage": "refused", "status": exc.status_code}

    for key, grant in (("more", {"actions": ["spawn"], "parent_id": own.id}), ("orphan", {"actions": ["graph"]})):
        assert launch(key, **grant)["stage"] != "ready"
        assert not e.cli.opened and len(e.records(c.Grant)) == 1 and len(e.records(c.Work)) == 1
    result = launch("fits", actions=["graph"], parent_id=own.id)
    assert result["stage"] == "ready", (result["failed_step"], result["reason"], result["error"])
    given, = (g for g in e.records(c.Grant) if g.id != own.id)
    assert (given.agent_id, given.issuer, given.parent_id, given.actions) == (VEGA, ATLAS, own.id, ["graph"])


@pytest.mark.parametrize(("change", "stage"), [
    ({"start": "go"}, "refused"), ({"start": "wait"}, "ready"),
    ({"start": "wait", "work": None, "goal": "Sirius"}, "refused"),
])
def test_only_a_graph_grant_gives_new_work_or_a_go_in_a_launch(setup, monkeypatch, change, stage):
    e = setup
    sessions = {ATLAS: "session-Atlas", VEGA: "session-Vega"}
    monkeypatch.setattr(spawn.access, "member", lambda _, agent, __: {"session_ref": sessions[agent]})
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "granted", agent_id=ATLAS, session_ref="session-Atlas", issuer="operator",
                  scope=c.Scope(projects=["app"], limits={"spawn": 5}), actions=["spawn", "connect"])
    e.spec.update(change)
    item = spawn.run(e.view, ATLAS, e.body, hub=None)["items"][0]
    assert (item["stage"] == "ready") == (stage == "ready") and bool(e.cli.opened) == (stage == "ready")
    if stage == "refused":
        assert item["error"] == "forbidden" and not e.records(c.Assignment)


def test_a_launch_without_the_new_options_reads_as_before(setup):
    e = setup
    e.spec.pop("work")
    result = e.run()
    assert result["stage"] == "ready" and not {"goal", "grants"} & result["parameters"].keys()
    assert len(e.records(c.Work)) == 1 and not e.records(c.Assignment) and not e.records(c.Grant)


@pytest.mark.parametrize("change", [
    {"goal": "Sirius"},  # beside existing work
    {"grants": [{"actions": ["graph"], "scope": {"projects": ["app"]}, "participation_id": "Sol"}]},
    {"grants": [{"actions": ["graph"], "scope": {"projects": ["other"]}}]},
    {"grants": [{"actions": [], "scope": {"projects": ["app"]}}]},
])
def test_a_wrong_first_assignment_or_grant_starts_nothing(setup, change):
    e = setup
    e.spec.update(change)
    with pytest.raises(HTTPException) as error:
        e.run()
    assert error.value.status_code == 422
    assert not e.cli.opened and not e.records(c.Item) and not e.records(c.Grant)


def test_expiry_during_checkout(setup, monkeypatch):
    from datetime import datetime, timezone
    from backend.agentops import registry_expiry

    e = setup
    worktree(e)
    e.spec["workspace"].update(temporary=True, expires_at="2031-01-01T12:00:00Z")
    checkout = spawn.Worktree.create_tree

    def expire(plan, reserved):
        registry_expiry.tick(e.view, datetime(2031, 1, 2, tzinfo=timezone.utc), run_current=lambda fn: fn(e.root))
        assert [r.status for r in e.records(c.Resource)] == ["review", "review"]
        checkout(plan, reserved)

    monkeypatch.setattr(spawn.Worktree, "create_tree", expire)
    e.cli.fail = "open"
    failed = e.run()
    assert failed["retry"] and sorted(r.kind for r in e.records(c.Resource)) == ["branch", "worktree"]
    e.cli.fail = ""
    ready = e.run(request_id="Sol", retry=failed["id"], expected_version=failed["version"])
    assert ready["stage"] == "ready"
    assert all(r.owner == VEGA and r.expires_at.year == 2031 for r in e.records(c.Resource))


def test_codex_tool_permission_is_a_live_question(tmp_path, monkeypatch):
    import time

    from backend.agentops import mode

    title = 'Allow the slightly-parallel MCP server to run tool "messages"?'
    menu = (
        "\n" * 43 + "  Field 1/1\n  " + title + "\n"
        "  › 1. Allow                   Run the tool and continue\n"
        "    2. Allow for this session  Run the tool and remember this choice for this session\n"
        "    3. Always allow            Run the tool and remember this choice for future tool calls\n"
        "    4. Cancel                  Cancel this tool call\n"
        "  enter to submit | esc to cancel\n"
    )
    pane = dict(fg="codex", pid="1", activity=time.time(), dead=False)
    session = dict(id="Vega", kind="shell", backend="tmux", role="chat", project="Atlas")
    frame = ["49", "200", menu]
    monkeypatch.setattr(termlib, "_registered", lambda *_: ([session], {}, set(), {"Vega": pane}))
    monkeypatch.setattr(termlib, "agent_links", lambda *a, **kw: {"Vega": {"agent_id": "codex-00000001"}})
    monkeypatch.setattr(termlib, "_codex_tui_agent", lambda *a, **kw: "")
    monkeypatch.setattr(termlib, "_read_startup_screens", lambda *a: {"Vega": frame})
    monkeypatch.setattr(mode, "team_enabled", lambda root: True)
    row, = termlib.listing(tmp_path)
    assert row["state"] == "waiting" and row["agent_permission"]["text"] == title
    assert row["stall"]["code"] == "question" and row["stall"]["question"] == "permission"
    with monkeypatch.context() as off:
        off.setattr(mode, "team_enabled", lambda root: False)
        assert "agent_permission" not in termlib.listing(tmp_path)[0]
    pane["activity"] += 1
    narrow = menu.replace('tool "messages"', 'tool\n  "messages"').replace("for future", "for\n  future")
    frame[:] = ["51", "60", narrow]
    assert termlib.listing(tmp_path)[0]["agent_permission"]["text"] == title
    for screen in (menu + "› Nova", menu.replace("›", " "), menu.replace("Field 1/1", "Sol")):
        pane["activity"] += 1
        frame[:] = ["50", "5", screen]
        assert "agent_permission" not in termlib.listing(tmp_path)[0]


def test_a_needed_reconciliation_has_one_code_whenever_it_was_saved(setup):  # noqa: F811
    """A journal keeps the Russian text of earlier versions beside the text written now."""
    from backend.agentops import reasons, snapshot

    e = setup
    ready = e.run()
    with Store.open(e.root, "operator", e.view, write=True) as store:
        first = store.get(c.Item, ready["id"])
        store.edit(first, "reconcile", reconciliation="Требуется сверка")
        second = store.add(c.Item, "reconcile", **first.model_dump(exclude={"id", "version", "reconciliation"}),
                           reconciliation=reasons.text("reconciliation_needed"))
    shown = {item.id: snapshot.wire(item) for item in e.records(c.Item)}  # What every page and tool gets of a record.
    assert {key: shown[key]["reconciliation_code"] for key in (first.id, second.id)} == dict.fromkeys(
        (first.id, second.id), "reconciliation_needed")
    assert shown[first.id]["reconciliation"] == "Требуется сверка"
