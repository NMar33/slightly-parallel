"""A slow live packet and a stopped packet under the same clock."""
import pytest

from backend.agentops import contract as c, spawn
from backend.agentops.store import Store
from tests.test_agentops_spawn import setup  # noqa: F401
from tests.test_agentops_spawn_batch import packet, run


@pytest.mark.parametrize("stopped", [False, True])
def test_progress_renews_only_the_live_packet(setup, monkeypatch, stopped):  # noqa: F811
    e = setup
    body = packet(e, monkeypatch)
    now = spawn.clocktime.now()
    tick = spawn.LEASE * 0.7
    monkeypatch.setattr(spawn.clocktime, "now", lambda: now)
    original = e.cli.open
    identify = e.cli.identify
    previews = []

    def slow(*args):
        nonlocal now
        now += tick
        return original(*args)

    def observe(*args):
        nonlocal now
        now += tick
        if len(e.cli.opened) == 1:
            previews.append(run(e, body)["items"])
            if stopped:
                raise KeyboardInterrupt()
        return identify(*args)

    monkeypatch.setattr(e.cli, "open", slow)
    monkeypatch.setattr(e.cli, "identify", observe)
    if stopped:
        with pytest.raises(KeyboardInterrupt):
            run(e, body)
    else:
        result = run(e, body)
        assert all(item["stage"] == "ready" and not item["reason"] for item in result["items"])
        assert len(e.cli.opened) == 3
    first, second, third = previews[0]
    assert first["stage"] == "starting"
    for item in (second, third):
        assert item["stage"] == "planned" and not item["retry"] and "Waiting" in item["reason"]
    if stopped:
        now += spawn.LEASE
        with Store.open(e.root, "operator", e.view, write=True) as store:
            spawn.expire_launches(store)
        items = {item.key: item for item in e.records(c.Item)}
        assert items["V"].reconciliation and not items["V"].retry
        assert all(items[key].stage == "failed" and items[key].retry for key in ("N", "S"))
        assert len(e.cli.opened) == 1
