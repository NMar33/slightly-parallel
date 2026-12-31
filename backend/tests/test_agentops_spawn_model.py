"""Model selection is shared by the read-only projection and the actual launch."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, spawn
from backend.agentops.store import Store
from tests.test_agentops_spawn import ATLAS, VEGA, setup  # noqa: F401


def configure(e, layer):
    fields = {"model": "Astra"}
    with Store.open(e.root, "operator", write=True) as store:
        settings = store.all(c.ProjectSettings)[0]
        store.edit(settings, "settings", tiers={"Sol": {"model": "Nova", "cli": "codex"}},
                   model_defaults={} if layer == "cli_default" else fields)
        if layer in ("team", "role", "individual", "defaults", "direct"):
            store.edit(store.all(c.Team)[0], "settings", model_defaults={"tier": "Sol"})
        if layer in ("role", "individual", "defaults", "direct"):
            store.edit(store.all(c.Role)[0], "settings", fields={"model": "Vega"})
    e.spec["cli"] = "codex"
    if layer in ("individual", "defaults", "direct"):
        e.spec["overrides"] = {"model": "Atlas"}
    if layer in ("defaults", "direct"):
        e.body["defaults"] = {"model": "Sirius"}
    if layer == "direct":
        e.spec["model"] = "Sol"


CASES = [("cli_default", ""), ("project", "Astra"), ("team", "Nova"), ("role", "Vega"),
         ("individual", "Atlas"), ("defaults", "Sirius"), ("direct", "Sol")]


@pytest.mark.parametrize("layer,model", CASES)
def test_preview_and_run(setup, layer, model):  # noqa: F811
    e = setup
    configure(e, layer)
    if layer == "team":
        e.spec.pop("cli")
    log = e.root / "agentops" / "commands.csv"
    before = log.read_bytes()
    preview = e.run(preview=True)
    assert not e.cli.opened and not e.cli.briefs and log.read_bytes() == before
    assert not e.records(c.Item) and not e.records(c.Workspace)
    received = e.run()
    assert received["stage"] == "ready"
    params = received["parameters"]
    assert preview["parameters"] == params
    assert params["cli"] == "codex" and params["model"] == model and params["model_source"] == layer
    if layer == "team":
        assert params["tier"] == "Sol"


def test_restrict_final_model(setup):  # noqa: F811
    e = setup
    configure(e, "team")
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "grant", issuer="operator", session_ref="session-Atlas", agent_id=ATLAS,
                  actions=["spawn", "connect", "graph"], scope=c.Scope(projects=["app"], models=["Astra"]))
    for preview in (True, False):
        item = spawn.run(e.view, ATLAS, e.body | {"preview": preview}, hub=None)["items"][0]
        assert item["error"] == "forbidden"
    assert not e.cli.opened and not e.records(c.Workspace)


def test_no_tier_fallback(setup):  # noqa: F811
    e = setup
    configure(e, "project")
    e.spec.update(tier="Vega")
    for preview in (True, False):
        item = e.run(preview=preview)
        assert item["error"] == "cli_unavailable" and "tier" in item["reason"]
        assert not item["parameters"]["model"]
    assert not e.cli.opened and not e.records(c.Workspace)


def test_recheck_before_preparing(setup, monkeypatch):  # noqa: F811
    e = setup
    configure(e, "team")

    prepare = spawn.Runner.prepare

    def change(runner):
        with Store.open(e.root, "operator", write=True) as store:
            store.edit(store.all(c.Team)[0], "settings", model_defaults={"model": "Vega"})

        return prepare(runner)

    monkeypatch.setattr(spawn.Runner, "prepare", change)
    assert e.run()["error"] == "version_conflict"
    assert not e.cli.opened and not e.records(c.Workspace)


def grant(e):
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "grant", issuer="operator", session_ref="session-Atlas", agent_id=ATLAS,
                  actions=["spawn", "connect", "graph"], scope=c.Scope(projects=["app"], models=["Nova"]))


def test_agent_mixed_models(setup):  # noqa: F811
    e = setup
    configure(e, "team")
    grant(e)
    e.body["items"] = [e.spec | dict(key="s", name="Sirius", model="Vega"), e.spec,
                       e.spec | dict(key="a", name="Astra", tier="Vega")]
    for preview in (True, False):
        bad, good, missing = spawn.run(e.view, ATLAS, e.body | {"preview": preview}, hub=None)["items"]
        assert bad["error"] == "forbidden" and missing["error"] == "cli_unavailable"
        assert good["parameters"]["model"] == "Nova" and not good.get("error")
    assert len(e.cli.opened) == len(e.records(c.Workspace)) == 1
    assert [i.stage for i in e.records(c.Item)].count("ready") == 1


@pytest.mark.parametrize("bound", [True, False])
def test_cross_cli(setup, bound):  # noqa: F811
    e = setup
    with Store.open(e.root, "operator", write=True) as store:
        pair = {"cli": "codex", "model": "Astra"}
        store.edit(store.all(c.ProjectSettings)[0], "settings", tiers={"Sol": pair},
                   model_defaults=pair if bound else {"model": "Astra"})
    for preview in (True, False):
        item = e.run(preview=preview)
        assert item["error"] == "cli_unavailable"
        assert "direct" in item["reason"] and "project" in item["reason"]
        assert item["parameters"]["cli_source"] == "direct"
    assert not e.cli.opened and not e.records(c.Workspace)


def test_receipt_before_permissions_and_settings(setup):  # noqa: F811
    e = setup
    configure(e, "team")
    grant(e)
    first = spawn.run(e.view, ATLAS, e.body, hub=None)
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.Team)[0], "settings", model_defaults={"model": "Vega"})
        store.edit(store.all(c.Grant)[0], "revoke", revoked_at=c.timestamp())
    log = e.root / "agentops" / "commands.csv"
    before = log.read_bytes()
    for preview in (True, False):
        result = spawn.run(e.view, ATLAS, e.body | {"preview": preview}, hub=None)
        assert result["items"] == first["items"]
    e.spec.update(start="wait")
    with pytest.raises(HTTPException) as exc:
        spawn.run(e.view, ATLAS, e.body, hub=None)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        spawn.run(e.view, ATLAS, e.body | {"request_id": "Sol"}, hub=None)
    assert exc.value.status_code == 403
    assert len(e.cli.opened) == 1 and log.read_bytes() == before


EFFORT = {"claude-code": ["low", "medium", "high", "xhigh", "max"],
          "codex": ["low", "medium", "high", "xhigh", "max", "ultra"],
          "antigravity": ["none", "low", "medium", "high", "xhigh", "max"], "opencode": []}


@pytest.mark.parametrize("cli", EFFORT)
def test_a_cli_takes_its_own_levels_only(setup, monkeypatch, cli):  # noqa: F811
    from backend.agentops import spawn_terminal

    monkeypatch.setattr(spawn_terminal.shutil, "which", lambda name: name)
    terminal = spawn_terminal.Terminal(setup.view, None)
    for level in {"", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "High", "low; ls"}:
        if level in ("", *EFFORT[cli]):
            terminal.check(cli, "Nova", level)
        else:
            with pytest.raises(spawn_terminal.Unavailable, match="reasoning"):
                terminal.check(cli, "Nova", level)


@pytest.mark.parametrize("place", ["the project's own folder", "a folder beside it"])
@pytest.mark.parametrize("cli, option", [("claude-code", ["--effort", "high"]), ("codex", ["-c", 'model_reasoning_effort="high"']),
                                         ("antigravity", ["--effort", "high"])])
def test_the_level_reaches_the_program_wherever_it_starts(setup, monkeypatch, place, cli, option):  # noqa: F811
    """A critic starts in the project's own folder, where Setup adds nothing to the command."""
    import shlex

    from backend import termlib
    from backend.agentops import spawn_terminal

    e, opened = setup, []
    monkeypatch.setattr(termlib, "command_family", lambda *_: "bash")
    monkeypatch.setattr(termlib, "codex_in_terminal", lambda: "codex --no-daemon")
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _: {"app": e.repo})
    folder = e.repo
    if place != "the project's own folder":
        folder = e.trees / "Vega"
        folder.mkdir()
    terminal = spawn_terminal.Terminal(e.view, SimpleNamespace(open_agent=lambda *a, **k: opened.append(a[-1])), "http://127.0.0.1:8123")
    for level in ("", "high"):
        terminal.open("Vega", "app", "Vega", folder, cli, "Nova", level)
    # ansi_quote writes $'...': the shell drops the dollar, shlex does not.
    plain, chosen = (shlex.split(line.replace("$'", "'")) for line in opened)
    at = next(i for i in range(len(chosen)) if chosen[i:i + 2] == option)
    assert chosen[:at] + chosen[at + 2:] == plain and option[0] not in (plain if cli != "codex" else ())
    assert plain[0] == termlib.TOOL_EXECUTABLE[cli] and "Nova" in plain


@pytest.mark.parametrize("family, told", [("bash", "$'model_reasoning_effort=\"ultra\"'"),
                                          ("powershell", "'model_reasoning_effort=" + "'" * 2 + "ultra" + "'" * 3),
                                          ("cmd", "\"model_reasoning_effort='ultra'\"")])
def test_codex_gets_its_level_as_toml_in_every_shell(monkeypatch, family, told):
    from backend import termlib

    monkeypatch.setattr(termlib, "codex_in_terminal", lambda: "codex --no-daemon")
    line = termlib.start_command("codex", None, family, reasoning="ultra")
    assert line.startswith(f"codex --no-daemon -c {told} ")
    task = {"id": "tk_00000001", "title": "Atlas"}      # A task's own start keeps the operator's settings.
    assert "effort" not in termlib.start_command("codex", task, family, reasoning="ultra")


@pytest.mark.parametrize("reasoning", ["Nova", 0, False])
def test_real_terminal_rejects_unsupported_reasoning(setup, monkeypatch, reasoning):  # noqa: F811
    from backend.agentops import spawn_terminal

    monkeypatch.setattr(spawn_terminal.shutil, "which", lambda _: "codex")
    with pytest.raises(spawn_terminal.Unavailable, match="reasoning"):
        spawn_terminal.Terminal(setup.view, None).check("codex", "Nova", reasoning)
    with pytest.raises(spawn_terminal.Unavailable, match="reasoning"):
        spawn_terminal.Terminal(setup.view, None).check("antigravity", "Nova", reasoning)
    for effort in ("none", "low", "medium", "high", "xhigh", "max"):
        spawn_terminal.Terminal(setup.view, None).check("antigravity", "Nova", effort)


def test_preview_frees_expired_reservation_only_in_snapshot(setup, monkeypatch):  # noqa: F811
    e = setup
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "grant", issuer="operator", session_ref="session-Atlas", agent_id=ATLAS,
                  actions=["spawn", "connect", "graph"], scope=c.Scope(projects=["app"], limits={"spawn": 1}))
    with monkeypatch.context() as patch:
        def stop(_):
            raise KeyboardInterrupt()

        patch.setattr(spawn.Runner, "launch", stop)
        with pytest.raises(KeyboardInterrupt):
            spawn.run(e.view, ATLAS, e.body, hub=None)
    later = spawn.clocktime.now() + 2 * spawn.LEASE
    monkeypatch.setattr(spawn.clocktime, "now", lambda: later)
    body = e.body | {"request_id": "Nova"}
    before = e.records(c.Item)
    result = spawn.run(e.view, ATLAS, body | {"preview": True}, hub=None)
    assert not result["changes"] and not result["items"][0].get("error")
    assert before == e.records(c.Item) and not e.cli.opened
    assert spawn.run(e.view, ATLAS, body, hub=None)["items"][0]["stage"] == "ready"


def test_unavailable_cli_does_not_take_last_slot(setup, monkeypatch):  # noqa: F811
    from backend.agentops import spawn_terminal

    e = setup
    configure(e, "team")
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "grant", issuer="operator", session_ref="session-Atlas", agent_id=ATLAS,
                  actions=["spawn", "connect", "graph"], scope=c.Scope(projects=["app"], limits={"spawn": 1}))
    e.body["items"] = [e.spec | dict(key="s", name="Sirius"), e.spec | dict(cli="claude-code", model="Astra")]
    monkeypatch.setattr(spawn_terminal.shutil, "which", lambda name: None if name == "codex" else name)
    monkeypatch.setattr(e.cli, "check", spawn_terminal.Terminal(e.view, None).check)
    for preview in (True, False):
        bad, good = spawn.run(e.view, ATLAS, e.body | {"preview": preview}, hub=None)["items"]
        assert bad["error"] == "cli_unavailable" and not good.get("error")
    assert good["stage"] == "ready" and len(e.cli.opened) == 1


@pytest.mark.parametrize("added", ["Ask Nova", ["Ask Nova", "Tell Sol"]])
def test_added_duties_reach_the_launched_agent(setup, added):  # noqa: F811
    """From the preview, through the launch, to what the new agent reads as its role."""
    from backend.agent_roles import current_role

    e = setup
    with Store.open(e.root, "operator", write=True) as store:
        store.edit(store.all(c.Role)[0], "settings", fields={"duties": ["Read"], "model": "Vega"})
    e.spec["overrides"] = {"added_duties": added, "model": "Atlas"}
    preview = e.run(preview=True)
    ready = e.run()
    assert preview["parameters"] == ready["parameters"] and ready["stage"] == "ready"
    assert ready["parameters"]["model"] == "Atlas"
    role = current_role(e.root, VEGA, "app", "session-Vega")
    assert role["duties"] == ("Read", *([added] if isinstance(added, str) else added))


@pytest.mark.parametrize("overrides", [{"added_duties": 3}, {"added_duties": ["Ask", 3]}, {"added_duties": None},
                                       {"duties": ["Replace"]}, {"added_duties": "Ask", "purpose": "Sol"}])
def test_other_personal_values_are_refused_as_before(setup, overrides):  # noqa: F811
    e = setup
    e.spec["overrides"] = overrides
    with pytest.raises(HTTPException) as refused:
        e.run(preview=True)
    assert refused.value.status_code == 422 and not e.cli.opened
