"""One packet, three independent outcomes and a targeted retry with real Git."""
import pytest
from fastapi import HTTPException

from backend.agentops import contract as c, spawn
from backend.agentops.store import Store
from tests.test_agentops_spawn import ATLAS, setup, worktree  # noqa: F401


def packet(e, monkeypatch):
    worktree(e)
    defaults = {k: v for k, v in e.spec.items() if k not in ("key", "name", "work", "workspace")}
    defaults.update(start="go", workspace={"type": "project"})
    names = ["Vega", "Nova", "Sirius"]
    with Store.open(e.root, "operator", write=True) as store:
        items = [{"key": name[0], "name": name,
                  "work": store.add(c.Work, "work", project="app", goal=name).id} for name in names]
    items[1]["start"] = "wait"

    def identify(sid, project, cli):
        number = len(e.cli.opened)
        aid = f"ag-{number + 1:08d}"
        return c.Agent(agent_id=aid, session_ref=aid, home=project)

    monkeypatch.setattr(e.cli, "identify", identify)
    monkeypatch.setattr(spawn.roles.msgdeliver, "chat_meta",
                        lambda _, aid: {"agent_id": aid, "session_ref": aid})
    return e.body | {"defaults": defaults, "items": items}


def run(e, body):
    return spawn.run(e.view, "operator", body, hub=None)


def test_three_outcomes_and_retry(setup, monkeypatch):  # noqa: F811
    e = setup
    body = packet(e, monkeypatch)
    (e.trees / "Sol").mkdir()
    last = body["items"][2] | {"workspace": {"type": "worktree", "branch": "feat/sirius", "path": "Sol"}}
    body["items"][2] = last
    result = run(e, body)
    assert result == run(e, body)
    vega, nova, failed = result["items"]
    assert [vega["stage"], nova["stage"], failed["stage"]] == ["ready", "ready", "failed"]
    assert failed["error"] == "occupied" and failed["retry"]
    assert "Start now" in e.cli.briefs[0] and "Wait for the coordinator" in e.cli.briefs[1]
    retry = body | {"retry": failed["id"], "expected_version": failed["version"], "request_id": "L8",
                    "items": [last | {"workspace": last["workspace"] | {"path": "Sirius"}}]}
    fixed = run(e, retry)
    assert fixed == run(e, retry)
    assert fixed["launch_id"] == result["launch_id"]
    assert fixed["items"][0]["id"] == failed["id"] and fixed["items"][0]["stage"] == "ready"
    assert run(e, body)["items"] == [vega, nova, fixed["items"][0]]
    assert len(e.cli.opened) == len(e.cli.briefs) == len(e.records(c.Item)) == 3
    assert len([p for p in e.records(c.Participation) if p.agent_id != ATLAS]) == 3
    assert len(e.records(c.Assignment)) == 3 and len(e.records(c.Launch)) == 1


def test_unavailable_before_resources(setup, monkeypatch):  # noqa: F811
    e = setup
    body = packet(e, monkeypatch)
    body["defaults"].update(tier="Sol")
    body["items"][0].update(cli="", workspace=e.spec["workspace"])
    body["items"][1].update(mode="fork", workspace=e.spec["workspace"])
    body["items"][2].update(cli="codex", model="Astra")
    prepare = spawn.Runner.prepare

    def only_sirius(runner):
        assert runner.spec.name == "Sirius"
        return prepare(runner)

    monkeypatch.setattr(spawn.Runner, "prepare", only_sirius)
    vega, nova, sirius = run(e, body)["items"]
    for item, why in ((vega, "tier"), (nova, "fork")):
        assert item["error"] == "cli_unavailable" and why in item["reason"]
        assert not item["workspace_id"] and not item["resource_ids"]
    assert sirius["stage"] == "ready" and len(e.cli.opened) == 1
    assert sirius["parameters"]["model"] == "Astra" and not sirius["parameters"]["tier"]
    assert not e.records(c.Resource)


@pytest.mark.parametrize("cause", ["duplicate", "reference", "limit", "defaults"])
def test_whole_packet_preflight(setup, monkeypatch, cause):  # noqa: F811
    e = setup
    body = packet(e, monkeypatch)
    actor = "operator"
    if cause == "duplicate":
        body["items"][2]["key"] = body["items"][0]["key"]
    elif cause == "reference":
        body["items"][2]["hub_id"] = "Sol"
    elif cause == "defaults":
        body["defaults"]["start"] = "Sol"
        for item in body["items"]:
            item["start"] = "go"
    else:
        actor = ATLAS
        with Store.open(e.root, "operator", write=True) as store:
            store.add(c.Grant, "grant", issuer="operator", session_ref="session-Atlas",
                      agent_id=ATLAS, actions=["spawn", "connect", "graph"],
                      scope=c.Scope(projects=["app"], limits={"spawn": 2}))
    if cause == "limit":
        items = spawn.run(e.view, actor, body, hub=None)["items"]
        assert [i["stage"] for i in items] == ["ready", "ready", "failed"]
        assert items[-1]["error"] == "forbidden" and len(e.cli.opened) == 2
        return
    with pytest.raises(HTTPException):
        spawn.run(e.view, actor, body, hub=None)
    assert not e.cli.opened and not e.records(c.Item) and not e.records(c.Launch)


def test_replay_keeps_successful_siblings_visible(setup, monkeypatch):  # noqa: F811
    e = setup
    body = packet(e, monkeypatch)
    original = e.cli.open

    def uncertain(*args):
        original(*args)
        if len(e.cli.opened) == 2:
            raise OSError("Session confirmation lost")

    monkeypatch.setattr(e.cli, "open", uncertain)
    result = run(e, body)
    first, middle, last = result["items"]
    assert first["stage"] == last["stage"] == "ready"
    assert middle["error"] == "reconciliation_required" and not middle["retry"]
    assert run(e, body) == result
    with pytest.raises(HTTPException) as exc:
        run(e, body | {"items": body["items"][1:2], "retry": middle["id"],
                       "request_id": "L8", "expected_version": middle["version"]})
    assert "reconciliation_required" in str(exc.value.detail)
    assert len(e.cli.opened) == 3


def grant(e):
    with Store.open(e.root, "operator", write=True) as store:
        store.add(c.Grant, "grant", issuer="operator", session_ref="session-Atlas",
                  agent_id=ATLAS, actions=["spawn", "connect", "graph", "create_resource"],
                  scope=c.Scope(projects=["app"], limits={"spawn": 3}))


STEPS = ("preflight", "workspace", "branch", "worktree", "checkout", "session",
         "identity", "participation", "brief")


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("index", range(3))
def test_exception_is_local(setup, monkeypatch, index, step):  # noqa: F811
    e = setup
    body = packet(e, monkeypatch)
    grant(e)
    target = body["items"][index]
    target["workspace"] = e.spec["workspace"]
    finish = spawn.Runner.finish
    check, prepare, identify = e.cli.check, spawn.Runner.prepare, e.cli.identify
    checks = 0

    def fault():
        raise RuntimeError("Sol")

    def checking(*args):
        nonlocal checks
        checks += 1
        if step == "preflight" and checks == index + 1:
            fault()
        check(*args)

    def preparing(runner):
        if step == "workspace" and runner.spec.key == target["key"]:
            fault()
        return prepare(runner)

    def identifying(*args):
        if step == "identity" and len(e.cli.opened) == index + 1:
            fault()
        return identify(*args)

    def finishing(runner, store, result, status="done"):
        if status == "done" and runner.spec.key == target["key"] and runner.step == step:
            fault()
        return finish(runner, store, result, status)

    monkeypatch.setattr(e.cli, "check", checking)
    monkeypatch.setattr(spawn.Runner, "prepare", preparing)
    monkeypatch.setattr(e.cli, "identify", identifying)
    monkeypatch.setattr(spawn.Runner, "finish", finishing)
    items = spawn.run(e.view, ATLAS, body, hub=None)["items"]
    failed = items[index]
    assert all(i["stage"] == "ready" and not i["retry"] for i in items if i is not failed)
    assert len([p for p in e.records(c.Participation) if p.agent_id != ATLAS]) == 2 + int(step == "brief")
    assert failed["reason"] and "Sol" not in failed["reason"]
    extra = body | {"request_id": "L9", "items": [{"key": "A", "name": "Astra"}]}
    if step in ("preflight", "workspace"):
        assert failed["retry"] and failed["failed_step"] == step
        assert spawn.run(e.view, ATLAS, extra, hub=None)["items"][0]["stage"] == "ready"
    else:
        assert failed["error"] == "reconciliation_required" and not failed["retry"]
        assert spawn.run(e.view, ATLAS, extra, hub=None)["items"][0]["error"] == "forbidden"


def test_abandoned_plan_releases_capacity(setup, monkeypatch):  # noqa: F811
    e = setup
    body = packet(e, monkeypatch)
    grant(e)
    now = spawn.clocktime.now()

    def interrupted(*args):
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(e.cli, "open", interrupted)
        with pytest.raises(KeyboardInterrupt):
            spawn.run(e.view, ATLAS, body, hub=None)
    monkeypatch.setattr(spawn.clocktime, "now", lambda: now + 2 * spawn.LEASE)
    first, second, third = spawn.run(e.view, ATLAS, body, hub=None)["items"]
    assert first["error"] == "reconciliation_required" and not first["retry"]
    for i, item in enumerate((second, third), 1):
        assert item["stage"] == "failed" and item["retry"]
        retry = body | {"items": body["items"][i:i+1], "retry": item["id"],
                        "request_id": f"Sol{i}", "expected_version": item["version"]}
        assert spawn.run(e.view, ATLAS, retry, hub=None)["items"][0]["stage"] == "ready"
    extra = body | {"request_id": "Astra", "items": body["items"][:1]}
    assert spawn.run(e.view, ATLAS, extra, hub=None)["items"][0]["error"] == "forbidden"


def test_expiry_in_failure_handler(setup, monkeypatch):  # noqa: F811
    e = setup
    body = packet(e, monkeypatch)
    finish = Store.finish
    original = e.cli.open

    def interrupted(*args):
        original(*args)
        if len(e.cli.opened) == 1:
            raise RuntimeError("Sol")

    def expire(store, effect, status, result):
        if status == "reconcile":
            with monkeypatch.context() as patch:
                patch.setattr(spawn.clocktime, "now", lambda: effect.lease_until + spawn.LEASE)
                return finish(store, effect, status, result)
        return finish(store, effect, status, result)

    monkeypatch.setattr(e.cli, "open", interrupted)
    monkeypatch.setattr(Store, "finish", expire)
    first, second, third = run(e, body)["items"]
    assert first["error"] == "reconciliation_required" and not first["retry"]
    assert second["stage"] == third["stage"] == "ready"
