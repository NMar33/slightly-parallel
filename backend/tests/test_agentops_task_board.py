"""A team's messages move the card of the task they are for: once each, after the command, and never instead of it."""
import json

import pytest
from fastapi import HTTPException

from backend import csvio, taskreview, taskteam
from backend.agentops import delivery, task_board
from backend.agentops.store import Store
from backend.db import ViewStore
from backend.entities import ENTITIES
from tests.test_agentops_commands import page  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_team_actions import bot, cli, control, replace, settle, start  # noqa: F401
from tests.test_agentops_team_messages import VEGA, commit, judge, say, team  # noqa: F401

TASK, OTHER = "tk_00000001", "tk_00000002"


@pytest.fixture
def card(team):  # noqa: F811
    for key in (TASK, OTHER):
        csvio.append_row(team.root / "tasks.csv", ENTITIES["task"].columns, {
            "id": key, "project": "app", "title": f"Card {key[-1]}", "status": "todo", "agent_id": "operator",
            "created_date": "2612-10", "created_time": "10:00"})
    team.view = ViewStore(team.root)
    team.view.rebuild()
    return team


def seen(team, key=TASK):  # noqa: F811
    row = next(dict(r) for r in csvio.read_rows(team.root / "tasks.csv") if r["id"] == key)
    return taskreview.enrich_task_rows(team.view, [row])[0]


def stands(team, key=TASK):  # noqa: F811
    state = seen(team, key)["agent_state"] or {}
    return state.get("agent_status"), state.get("agent_substage"), state.get("ball")


def people(team, key=TASK):  # noqa: F811
    return {one["agent_id"]: one for one in seen(team, key)["participants"]}


def thread(team):  # noqa: F811
    return [(e["kind"], e["headline"], e["body_md"]) for e in taskreview._fold_task_entries(
        csvio.read_rows(team.root / taskreview.TASK_ENTRIES_CSV))]


def test_a_commit_moves_the_card_from_work_to_review_and_to_the_coordinator(card):
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    assert stands(card) == ("doing", "working", "agent")
    nova = people(card)[NOVA]
    assert (nova["slot"], nova["role"], nova["branch"], nova["worktree"], nova["active"]) == (
        "backend", "working", "work/nova", str(card.copy), True)

    sha = commit(card.copy, "one.txt")
    say(card, NOVA, "submit", "Look at the lock")
    assert stands(card) == ("doing", "verifying", "critic")
    assert people(card)[NOVA]["sha"] == sha and people(card)[VEGA]["role"] == "reviewing"
    kind, headline, body = thread(card)[-1]
    assert kind == "handoff" and sha[:9] in headline and "Look at the lock" in body and "one.txt" in body

    judge(card, VEGA, "changes", "The lock is never freed\nNo test")
    assert stands(card) == ("doing", "working", "agent")
    assert people(card)[NOVA]["critic_round"] == 1 and not people(card)[VEGA]["active"]
    assert thread(card)[-1] == ("critic_round", "R1 changes from critic", "The lock is never freed\nNo test")
    assert seen(card)["auto_complexity"]["critic_rounds_n"] == 1

    commit(card.copy, "two.txt")
    say(card, NOVA, "submit")
    judge(card, VEGA, "pass", "Good")
    assert stands(card) == ("doing", "integrating", "coordinator")
    assert thread(card)[-1] == ("critic_round", "R2 passed by critic", "Good")
    assert seen(card)["status"] == "todo" and seen(card)["auto_complexity"]["critic_rounds_n"] == 1


def test_three_rounds_call_the_coordinator_and_new_work_answers(card):
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    for number in (1, 2, 3):
        commit(card.copy, f"{number}.txt")
        say(card, NOVA, "submit")
        judge(card, VEGA, "changes", f"Wrong {number}")
    assert stands(card) == ("review", "doing_blocked", "coordinator")
    row = seen(card)
    assert row["auto_complexity"]["level"] == "complex" and row["effective_human_attention"] == "critical"
    counts = taskreview.get_control_center_snapshot(card.view, project="app")["counts"]
    assert sum(counts["coordinator"]["doing_blocked"].values()) == 1
    say(card, ATLAS, "task", f"Another way for {TASK}", to="backend")
    assert stands(card) == ("doing", "working", "agent")
    assert sum(taskreview.get_control_center_snapshot(card.view, project="app")["counts"]["coordinator"]["doing_blocked"].values()) == 0


def test_new_work_takes_the_participant_to_the_other_card(card):
    say(card, ATLAS, "task", f"First {TASK}", to="backend")
    say(card, ATLAS, "task", f"Now {OTHER}", to="backend")
    assert not people(card)[NOVA]["active"] and people(card, OTHER)[NOVA]["active"]
    say(card, ATLAS, "task", f"Both {TASK} and {OTHER}", to="backend")
    assert not people(card, OTHER)[NOVA]["active"]


def test_a_card_that_cannot_be_written_waits_and_the_message_still_goes(card, monkeypatch):
    real = taskreview._marks_write_guard

    def busy(*_):
        raise HTTPException(503, "busy")

    monkeypatch.setattr(taskreview, "_marks_write_guard", busy)
    sent = say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    assert sent["status"] == "started" and seen(card)["participants"] == []
    monkeypatch.setattr(taskreview, "_marks_write_guard", real)
    with Store.open(card.root, "operator", card.view) as store:
        assert task_board.behind(store)
    delivery.retry(card.view)
    assert stands(card) == ("doing", "working", "agent")
    with Store.open(card.root, "operator", card.view) as store:
        assert not task_board.behind(store)


def test_a_lost_position_after_the_write_doubles_nothing(card):
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    commit(card.copy, "one.txt")
    say(card, NOVA, "submit")
    files = [card.root / name for name in (taskteam.PARTICIPANTS_CSV, taskreview.TASK_ENTRIES_CSV, taskreview.TASK_AGENT_STATE_CSV)]
    before = [path.read_bytes() for path in files]
    (card.root / "agentops" / task_board.POSITION).write_text(json.dumps({"events": 0}), encoding="utf-8")
    delivery.retry(card.view)
    assert [path.read_bytes() for path in files] == before


def test_a_team_from_before_keeps_its_old_cards(card):
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    rows = len(csvio.read_rows(card.root / taskteam.PARTICIPANTS_CSV))
    (card.root / "agentops" / task_board.POSITION).unlink()
    delivery.retry(card.view)
    say(card, ATLAS, "task", "No card for this one", to="backend")
    left = csvio.read_rows(card.root / taskteam.PARTICIPANTS_CSV)
    assert len(left) == rows + 1 and left[-1]["active"] == ""       # Only what happened since: the work that ended.


@pytest.mark.parametrize("closed", [{"status": "done"}, {"think_at": "2026-12-10T10:00:00"}, {"archived_at": "2612-10"}])
def test_a_closed_card_and_one_to_think_through_stay_still(card, closed):
    ent = ENTITIES["task"]

    def change(rows):
        rows[0].update(closed)
        return True

    csvio.rewrite_rows(card.root / ent.csv, ent.columns, change)
    card.view.rebuild()
    assert say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")["status"] == "started"
    assert not (card.root / taskteam.PARTICIPANTS_CSV).exists()
    say(card, ATLAS, "task", f"Then {OTHER}", to="backend")
    assert stands(card, OTHER) == ("doing", "working", "agent")


def test_the_operators_open_question_stays_on_their_desk(card):
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    taskreview.write_task_entry(card.view, TASK, {"agent_id": NOVA, "request_id": "q", "entry_class": "decision",
                                                  "kind": "question", "headline": "Which one?"})
    sha = commit(card.copy, "one.txt")
    say(card, NOVA, "submit")
    assert stands(card) == ("review", "doing_blocked", "operator") and people(card)[NOVA]["sha"] == sha


def test_a_replacement_and_a_stop_move_the_participant_and_tell_the_successor(card, cli):  # noqa: F811
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    commit(card.copy, "one.txt")
    say(card, NOVA, "submit", "First try")
    row = replace(card, "swap", slot="backend")
    delivery.retry(card.view)
    now = people(card)
    assert not now[NOVA]["active"] and now[row["agent_id"]]["active"]
    assert now[row["agent_id"]]["branch"] == "work/nova-r2" and now[row["agent_id"]]["slot"] == "backend"
    brief = cli.briefs[row["agent_id"]]
    assert f'task_read {{id: "{TASK}"}}' in brief and "Submitted for review" in brief
    control(card, "stop", op="stop", slot="backend")
    delivery.retry(card.view)
    assert not any(one["active"] and one["role"] == "working" for one in people(card).values())


def test_a_launch_for_one_task_puts_its_agent_on_the_card(card, cli):  # noqa: F811
    row, = start(card, "one", name="frontend", goal=f"Draw it for {TASK}", model="opus", reasoning="high")
    delivery.retry(card.view)
    assert stands(card) == ("doing", "working", "agent")
    made = people(card)[row["agent_id"]]
    assert (made["slot"], made["model"], made["effort"]) == ("frontend", cli.opened[0].model, "high") and made["model"]
    assert f'task_read {{id: "{TASK}"}}' in cli.briefs[row["agent_id"]]


def test_a_failed_check_returns_the_work_with_its_output(card):
    bot(card, "print('two tests failed'); raise SystemExit(3)")
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    commit(card.copy, "one.txt")
    say(card, NOVA, "submit")
    assert stands(card) == ("doing", "verifying", "ci")
    settle(card)
    assert stands(card) == ("doing", "working", "agent") and people(card)[NOVA]["critic_round"] == 1
    kind, headline, body = thread(card)[-1]
    assert (kind, headline) == ("critic_round", "R1 changes from tests") and "two tests failed" in body
    assert set(people(card)) == {NOVA}      # A program is nobody's participant.


def test_a_card_of_another_project_is_not_moved(card):
    def elsewhere(rows):
        rows[0]["project"] = rows[0]["projects"] = "secret"
        return True

    csvio.rewrite_rows(card.root / "tasks.csv", ENTITIES["task"].columns, elsewhere)
    card.view.rebuild()
    assert say(card, ATLAS, "task", f"Do the same as {TASK} did", to="backend")["status"] == "started"
    assert not (card.root / taskteam.PARTICIPANTS_CSV).exists()


def test_a_replaced_critic_leaves_the_card(card, cli, monkeypatch):  # noqa: F811
    from tests.test_agentops_team_messages import SESSIONS
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    commit(card.copy, "one.txt")
    say(card, NOVA, "submit")
    row = replace(card, "swap", slot="critic")
    monkeypatch.setitem(SESSIONS, row["agent_id"], row["agent_id"])
    delivery.retry(card.view)
    assert not people(card)[VEGA]["active"] and people(card)[row["agent_id"]]["active"]
    judge(card, row["agent_id"], "pass", "Good")
    assert [key for key, one in people(card).items() if one["active"]] == [NOVA]


def test_an_unexpected_error_on_the_card_never_fails_the_command(card, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(card.view, "rebuild_tasks", lambda *_, **__: 1 / 0)
        assert say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")["status"] == "started"
    delivery.retry(card.view)
    assert stands(card) == ("doing", "working", "agent")


def test_a_damaged_card_gets_its_steps_once_repaired_and_holds_nobody_up(card, monkeypatch):
    real = taskreview._quarantined_op
    with monkeypatch.context() as damaged:
        damaged.setattr(taskreview, "_quarantined_op", lambda root, key: "op_x" if key == TASK else real(root, key))
        say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
        commit(card.copy, "one.txt")
        say(card, NOVA, "submit")
        say(card, ATLAS, "task", f"Then {OTHER}", to="backend")
        assert stands(card, OTHER) == ("doing", "working", "agent") and people(card) == {}
        with Store.open(card.root, "operator", card.view) as store:
            assert not task_board.behind(store)
    delivery.retry(card.view)
    assert not people(card)[NOVA]["active"] and people(card)[NOVA]["sha"]
    assert len([e for e in thread(card) if e[0] == "handoff"]) == 1
    with Store.open(card.root, "operator", card.view) as store:
        assert not task_board.behind(store)


def test_rounds_add_up_over_all_the_work_of_a_task(card):
    for work in (1, 2):
        say(card, ATLAS, "task", f"Part {work} of {TASK}", to="backend")
        commit(card.copy, f"{work}.txt")
        say(card, NOVA, "submit")
        judge(card, VEGA, "changes", "Wrong")
    assert seen(card)["auto_complexity"]["critic_rounds_n"] == 2


def test_a_think_just_typed_stops_the_team_too(card, monkeypatch):
    def adopt(store):
        def mark(rows):
            rows[0]["think_at"] = "2026-12-10T10:00:00"
            return True
        csvio.rewrite_rows(card.root / "tasks.csv", ENTITIES["task"].columns, mark)

    monkeypatch.setattr(taskreview, "_adopt_pending_chat_marks", adopt)
    say(card, ATLAS, "task", f"Build it for {TASK}", to="backend")
    assert not (card.root / taskteam.PARTICIPANTS_CSV).exists()
