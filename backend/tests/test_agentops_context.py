"""The context of each participant, the bounds its team set, and the one warning a zone is worth."""
import json
from datetime import timedelta

import pytest

from backend import clocktime, msgledger
from backend.agentops import commands, context_use, contract as c, delivery, snapshot
from backend.agentops.store import Store
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_overview import own, seats, teams  # noqa: F401
from tests.test_agentops_requests import call

MILLION = 1_000_000


@pytest.fixture(autouse=True)
def nothing_kept(monkeypatch):
    monkeypatch.setattr(context_use, "KEPT_S", -1.0)


def spend(root, agent, *turns, ttl="1h", ago=timedelta(minutes=5)):
    """One message a turn: the context's size, and whether the chat was compacted before it."""
    at = (clocktime.now() - ago).replace(tzinfo=None)
    rows = [{"turn": n, "at": (at + timedelta(seconds=n)).isoformat(), "id": f"m{n}", "tool": "claude-code",
             "model": "claude-opus-5-6", "new": 1000, "cache_write": 1000, "cache": size - 1000, "output": 10,
             "ttl": ttl, **({"compacted": True} if compacted else {})}
            for n, (size, compacted) in enumerate(turns, 1)]
    (root / "projects/app/chats" / agent / "usage.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def warnings(root):
    return [row["text"] for row in msgledger.inbox(root, ATLAS, 0)["unread"] if "context" in row["text"]]


def reading(view, agent=NOVA):
    return seats(own(view, ATLAS, overview=True))[agent]["overview"]["context"]


@pytest.mark.parametrize(("tokens", "zone"), [
    (399_999, "green"), (400_000, "yellow"), (699_999, "yellow"), (700_000, "red")])
def test_the_bounds_belong_to_the_zone_above_them(tokens, zone):
    assert context_use.zone(tokens, c.ContextPolicy()) == zone


def test_a_smaller_window_keeps_the_shares():
    small = context_use.scaled(c.ContextPolicy(), 200_000)
    assert (small.green, small.red) == (80_000, 140_000)
    assert context_use.scaled(c.ContextPolicy(), MILLION) == c.ContextPolicy()
    assert context_use.scaled(c.ContextPolicy(), None) == c.ContextPolicy()
    near = context_use.scaled(c.ContextPolicy(green=400_000, red=400_001), 200_000)
    assert (near.green, near.red) == (80_000, 80_001)


def test_the_window_is_the_one_the_status_line_reported(world, teams):  # noqa: F811
    spend(world.data_root, NOVA, (150_000, False))
    assert reading(world)["zone"] == "green"
    meta = world.data_root / "projects/app/chats" / NOVA / "meta.json"
    saved = json.loads(meta.read_text(encoding="utf-8")) | {"tool": "claude-code"}
    meta.write_text(json.dumps(saved), encoding="utf-8")
    state = world.data_root / ".usage/sessions" / f"claude-code-{saved['session_ref']}.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"context": {"size": 200_000}}), encoding="utf-8")
    shown = reading(world)
    assert (shown["green"], shown["red"], shown["zone"]) == (80_000, 140_000, "red")


def test_a_chat_without_turns_has_no_reading(world, teams):  # noqa: F811
    assert reading(world) is None


def test_a_page_takes_what_the_tick_read(world, teams, monkeypatch):  # noqa: F811
    monkeypatch.setattr(context_use, "KEPT_S", 10.0)
    spend(world.data_root, NOVA, (100_000, False))
    delivery.retry(world)
    monkeypatch.setattr(context_use, "last_turn", lambda *_: pytest.fail("The page read the files itself"))
    assert reading(world)["tokens"] == 100_000


def test_the_overview_shows_the_last_turn(world, teams):  # noqa: F811
    spend(world.data_root, NOVA, (100_000, False), (450_000, False))
    shown = reading(world)
    assert set(shown) == {"tokens", "green", "red", "zone", "cache_cold", "last_turn_at"}
    assert (shown["tokens"], shown["green"], shown["red"], shown["zone"]) == (450_000, 400_000, 700_000, "yellow")
    assert shown["cache_cold"] is False and shown["last_turn_at"]
    operator = snapshot.read(world, "app", overview=True)
    assert seats({"objects": operator.objects})[NOVA]["overview"]["context"] == shown


@pytest.mark.parametrize(("ttl", "minutes", "cold"), [("1h", 59, False), ("1h", 62, True), ("5m", 62, False), ("", 62, False)])
def test_only_an_hours_cache_grows_cold(world, teams, ttl, minutes, cold):  # noqa: F811
    spend(world.data_root, NOVA, (300_000, False), ttl=ttl, ago=timedelta(minutes=minutes))
    assert reading(world)["cache_cold"] is cold


def test_a_place_goes_by_its_own_bounds_then_its_teams_then_the_projects(world, teams):  # noqa: F811
    def team_policy():
        row, = (r for r in snapshot.read(world, "app").objects if r["type"] == "Team" and r["name"] == "Atlas")
        return row["context_policy"]

    assert team_policy() == {"green": 400_000, "red": 700_000}
    call(world, "ops_config", "bounds", settings={"context_policy": {"green": 100_000, "red": 200_000}})
    assert team_policy() == {"green": 100_000, "red": 200_000}
    with Store.open(world.data_root, "operator", world, write=True) as store:
        team = store.get(c.Team, teams[ATLAS].team)
        store.edit(team, "policy", context_policy=c.ContextPolicy(green=300_000, red=500_000))
    assert team_policy() == {"green": 300_000, "red": 500_000}
    with Store.open(world.data_root, "operator", world, write=True) as store:
        hub = store.get(c.Hub, teams[ATLAS].seat.hub_id)
        store.edit(hub, "policy", context_policy=c.ContextPolicy(green=1, red=2))
    spend(world.data_root, NOVA, (450_000, False))
    assert reading(world)["zone"] == "red"


def test_bounds_out_of_order_are_refused(world, teams):  # noqa: F811
    with pytest.raises(Exception) as refused:
        commands.run(world, "operator", "ops_config", {"project": "app", "request_id": "bad", "settings": {
            "context_policy": {"green": 5, "red": 5}}})
    assert getattr(refused.value, "status_code", None) == 422


def test_each_zone_is_told_once_and_again_after_a_compaction(world, teams):  # noqa: F811
    root = world.data_root
    spend(root, NOVA, (100_000, False))
    delivery.retry(world)
    assert warnings(root) == []
    spend(root, NOVA, (100_000, False), (450_000, False))
    for _ in range(3):
        delivery.retry(world)
    told, = warnings(root)
    assert told.startswith("Work: context 450k tokens, past the yellow bound of 400k.")
    spend(root, NOVA, (450_000, False), (710_000, False))
    for _ in range(2):
        delivery.retry(world)
    told, = warnings(root)
    assert "past the red bound of 700k" in told
    spend(root, NOVA, (710_000, False), (50_000, True))
    delivery.retry(world)
    assert warnings(root) == []
    spend(root, NOVA, (710_000, False), (50_000, True), (460_000, False))
    delivery.retry(world)
    assert len(warnings(root)) == 1


def test_a_place_that_jumps_to_red_is_told_of_red_alone(world, teams):  # noqa: F811
    spend(world.data_root, NOVA, (900_000, False))
    delivery.retry(world)
    told, = warnings(world.data_root)
    assert "red" in told
    spend(world.data_root, NOVA, (900_000, False), (500_000, False))
    delivery.retry(world)
    assert warnings(world.data_root) == []


def test_a_paused_team_is_not_warned(world, teams):  # noqa: F811
    call(world, "ops_team", "pause", action="pause", team_id=teams[ATLAS].team, expected_version=1)
    spend(world.data_root, NOVA, (900_000, False))
    delivery.retry(world)
    assert warnings(world.data_root) == []
