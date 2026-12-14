"""/task — an agent's own card, gated.

1. An agent's create lands in the `agent` column: any other status is a
   422, no status means `agent`.
2. Tags: 1–3 from the closed ``ag_*`` set; the title is ≤ 80 characters.
3. Everything the operator owns is dropped and named back as ``ignored``.
4. The board (house actors) passes untouched.
5. "Drop it": the creating agent may archive its own `agent` card; every
   other status change by an agent stays refused.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.server import create_app


@pytest.fixture()
def client(tmp_path: Path):
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        yield c


def _post(client: TestClient, expect: int = 201, **over) -> dict:
    body = {
        "created_date": "2609-01", "created_time": "21:10", "project": "alpha",
        "agent_id": "cc-a", "title": "Require an inspection ID in the greenhouse log",
        "tags": "ag_followup",
        "description": "The greenhouse log accepts a blank inspection ID.\nAdd a validation check for a missing ID.",
    }
    body.update(over)
    r = client.post("/api/tasks", json=body)
    assert r.status_code == expect, r.text
    return r.json()


def test_an_agent_task_lands_in_the_agent_column(client: TestClient) -> None:
    out = _post(client)
    assert out["metadata"]["status"] == "agent"
    assert out["metadata"]["tags"] == "ag_followup"
    assert out["description"].startswith("The greenhouse log")
    assert "ignored" not in out
    explicit = _post(client, created_time="21:11", status="agent")
    assert explicit["metadata"]["status"] == "agent"
    wrong = _post(client, expect=422, created_time="21:12", status="todo")
    # This agent has no captured chat: no #now can be read, so the refusal
    # says retry, never "write it in `agent`" (tk_1cb0324a).
    assert "not captured yet" in wrong["detail"] and "todo" in wrong["detail"]
    assert "`agent` column" not in wrong["detail"]


def test_tags_come_from_the_closed_set_one_to_three(client: TestClient) -> None:
    none = _post(client, expect=422, tags="")
    assert "ag_debt" in none["detail"]
    unknown = _post(client, expect=422, tags="ag_followup, urgent")
    assert "urgent" in unknown["detail"]
    many = _post(client, expect=422, tags="ag_debt,ag_bug,ag_idea,ag_decision")
    assert "at most 3" in many["detail"]
    three = _post(client, tags="ag_debt, ag_decision ,ag_idea")
    assert three["metadata"]["tags"] == "ag_debt,ag_decision,ag_idea"


def test_title_is_required_and_short(client: TestClient) -> None:
    assert "title" in _post(client, expect=422, title="")["detail"]
    long = _post(client, expect=422, title="x" * 81)
    assert "80" in long["detail"]


def test_operator_metadata_is_dropped_and_named(client: TestClient) -> None:
    out = _post(
        client, priority="high", impact="high", effort="L", sprint_id="sp_1",
        due_date="2609-09", position="7", auto_manage="yes", remember="yes",
    )
    assert out["ignored"] == [
        "auto_manage", "due_date", "effort", "impact", "position",
        "remember", "sprint_id",
    ]
    meta = out["metadata"]
    assert meta["priority"] == "p1" and meta["sprint_id"] in ("", None)
    assert str(meta.get("auto_manage") or "") == ""


# ---------------------------------------------------------- the operator's message
# The column and the lane come from what the operator typed in the chat:
# ``#task`` → the agent column, ``#now`` → doing; ``{lane}`` names a lane the
# board has. The agent's own lane or assignee is dropped and named back.


def _chat(root: Path, agent: str, user_text: str, **meta: object) -> None:
    d = root / "projects" / "alpha" / "chats" / agent
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({
        "agent_id": agent, "agent_name": "lead", "project": "alpha",
        "created_date": "2609-01", "last_active": "2026-09-01T11:00:00", **meta,
    }), encoding="utf-8")
    (d / "chat.md").write_text(
        f"# Chat log — {agent}\n\n## Turn 1 · 2026-09-01T10:01:00\n**User**: hello\n**Agent**: hi\n"
        f"\n## Turn 2 · 2026-09-01T10:02:00\n**User**: {user_text}\n", encoding="utf-8")


def _board(root: Path, user_text: str, lanes: tuple[str, ...] = ("Bugs", "Kanban Board"),
           **meta: object) -> TestClient:
    _chat(root, "cc-a", user_text, **meta)
    c = TestClient(create_app(data_root=root, watch=False))
    c.__enter__()
    for i, lane in enumerate(lanes):
        c.post("/api/tasks", json={"created_date": "2609-01", "created_time": f"08:0{i}", "project": "alpha",
                                   "agent_id": "operator", "title": f"a {lane} card", "status": "todo", "assignee": lane})
    return c


def test_task_takes_the_lane_the_operator_named_in_braces(tmp_path: Path) -> None:
    root = tmp_path / "data"
    c = _board(root, "#task {bugs} the form accepts an empty trigger_id")
    out = _post(c, assignee="Infra")
    meta = out["metadata"]
    assert meta["status"] == "agent"
    assert meta["lane"] == "Bugs" and meta["assignee"] == "Bugs"     # the board's spelling
    assert "assignee" in out["ignored"]                               # the agent's own naming is dropped
    c.__exit__(None, None, None)


def test_a_lane_the_board_does_not_have_is_a_new_lane(tmp_path: Path) -> None:
    # Braces that name no project and no live lane name a new lane
    # (tk_d1d25a4d step 3, note nt_258a7ed7 §3; before it, refused).
    root = tmp_path / "data"
    c = _board(root, "#task {ux} the form accepts an empty trigger_id")
    r = c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "21:10", "project": "alpha",
                                   "agent_id": "cc-a", "title": "x", "tags": "ag_bug"})
    assert r.status_code == 201, r.text
    assert r.json()["metadata"]["lane"] == "ux"
    c.__exit__(None, None, None)


def test_an_agent_can_create_its_own_lane_or_use_a_board_lane(tmp_path: Path) -> None:
    root = tmp_path / "data"
    c = _board(root, "look into the form, it accepts an empty trigger_id")
    r = c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "21:10", "project": "alpha",
                                   "agent_id": "cc-a", "title": "x", "tags": "ag_bug", "lane": "brand-new"})
    assert r.status_code == 201, r.text
    assert r.json()["metadata"]["lane_kind"] == "agent"
    r = c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "21:11", "project": "alpha",
                                   "agent_id": "cc-a", "title": "y", "tags": "ag_bug", "lane": "Bugs"})
    assert r.status_code == 201, r.text
    assert r.json()["metadata"]["lane"] == "Bugs"
    assert not r.json()["metadata"].get("lane_kind")
    c.__exit__(None, None, None)
    # The operator's own braces with a new lane: the card is made in it.
    c = _board(tmp_path / "data2", "#task {ux} the form accepts an empty trigger_id")
    r = c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "21:10", "project": "alpha",
                                   "agent_id": "cc-a", "title": "x", "tags": "ag_bug", "lane": "ux"})
    assert r.status_code == 201 and r.json()["metadata"]["lane"] == "ux", r.text
    c.__exit__(None, None, None)


def test_a_near_miss_of_a_board_lane_leaves_a_choice_on_the_card(tmp_path: Path) -> None:
    # The card is made in the default lane. Its chip offers the new spelling
    # and the existing board lane.
    root = tmp_path / "data"
    c = _board(root, "#task {bug} the form accepts an empty trigger_id")
    r = c.post("/api/tasks", json={"created_date": "2609-01", "created_time": "21:10", "project": "alpha",
                                   "agent_id": "cc-a", "title": "x", "tags": "ag_bug"})
    assert r.status_code == 201, r.text
    assert not r.json()["metadata"].get("lane")
    assert r.json()["lane_notice"] == (
        "Card created, lane not chosen: use its lane chip to create new „bug“ or pick one of: Bugs."
    )
    c.__exit__(None, None, None)


def test_now_starts_the_task_in_doing_in_its_own_lane_today(tmp_path: Path) -> None:
    from datetime import date
    root = tmp_path / "data"
    c = _board(root, "#now fix the login timeout")
    wrong = _post(c, expect=422, status="agent", description="")
    assert "doing" in wrong["detail"]
    today = date.today().isoformat()
    out = _post(c, created_time="21:11", description="")
    meta = out["metadata"]
    # The text is the operator's message, as written; the agent only titles it.
    assert out["description"] == "#now fix the login timeout"
    assert meta["status"] == "doing" and meta["lane"] == "Now" and meta["assignee"] == "Now"
    assert meta["today_on"] in (today, date.today().isoformat())
    events = c.get(f"/api/tasks/{meta['id']}/events").json()
    started = [e for e in (events.get("events") if isinstance(events, dict) else events) if e.get("field") == "started"]
    assert started and "#now" in started[0]["new_value"] and "cc-a" in started[0]["new_value"]
    c.__exit__(None, None, None)


@pytest.mark.parametrize("interrupted_write", ["empty", "complete_prefix", "torn_row", "padded_torn_row"])
def test_retried_now_completes_the_missing_start_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted_write: str,
) -> None:
    """Replay an unfinished create. After the #now receipt lands, a new
    create in the same turn follows the ordinary agent-card gate.
    """
    from backend import taskevents
    from backend.csvio import read_rows

    root = tmp_path / "data"
    _chat(root, "cc-a", "#now #think fix the login timeout")
    append = taskevents.append_rows_raw
    torn: list[str] = []
    neighbour = ["ev_neighbour", "tk_other", "2026-09-01T21:00:00", "operator", "note", "", "Keep this"]

    def fail_once(path, columns, rows, **kwargs):
        monkeypatch.setattr(taskevents, "append_rows_raw", append)
        if interrupted_write != "empty":
            append(path, columns, rows[:1], **kwargs)
        if interrupted_write in ("torn_row", "padded_torn_row"):
            torn.extend(rows[-1][:3])
            # A rewrite for another task can pad missing cells with empties.
            incomplete = [*torn, "", "", "", ""] if interrupted_write == "padded_torn_row" else torn
            append(path, columns, [incomplete, neighbour])
        raise OSError("injected failure writing task history")

    monkeypatch.setattr(taskevents, "append_rows_raw", fail_once)
    with TestClient(create_app(data_root=root, watch=False), raise_server_exceptions=False) as c:
        body = {"created_date": "2609-01", "created_time": "21:11", "project": "alpha",
                "agent_id": "cc-a", "title": "Fix timeout", "tags": "ag_bug"}
        assert c.post("/api/tasks", json=body).status_code == 500
    # The retry can reach a fresh server after the connection dropped.
    with TestClient(create_app(data_root=root, watch=False)) as c:
        retry = c.post("/api/tasks", json=body)
        assert retry.status_code == 200 and retry.json()["existing"] is True
        task_id = retry.json()["metadata"]["id"]
        events = c.get(f"/api/tasks/{task_id}/events").json()
        history = events["events"] if isinstance(events, dict) else events
        started = [event for event in history if event["field"] == "started"]
        assert len(started) == 1 and "cc-a#2" in started[0]["new_value"]
        assert sum(event["field"] == "think" for event in history) == 1
    if torn:
        rows = read_rows(root / "task_events.csv")
        assert [[row[k] for k in ("event_id", "task_id", "timestamp")] for row in rows if row["field"] == "started"] == [torn]
        assert [list(row.values()) for row in rows if row["task_id"] == "tk_other"] == [neighbour]


def test_now_with_a_lane_and_the_lane_from_settings(tmp_path: Path) -> None:
    from backend import app_settings
    root = tmp_path / "data"
    c = _board(root, "#now {kanban board} the cards do not sort")
    assert _post(c, description="")["metadata"]["lane"] == "Kanban Board"
    c.__exit__(None, None, None)
    # A second board (the first chat's turn 1 already has its card: a chat
    # rewritten in place would read the new #now as written).
    root = tmp_path / "data2"
    root.mkdir()
    app_settings.save(root, {"tasks.now_lane": "Chat"})
    c = _board(root, "#now fix the login timeout", lanes=())
    assert _post(c, created_time="21:12", description="")["metadata"]["lane"] == "Chat"
    c.__exit__(None, None, None)


def test_a_now_task_text_written_by_the_agent_is_refused(tmp_path: Path) -> None:
    c = _board(tmp_path / "data", "#now fix the login timeout, it drops after ten minutes")
    r = _post(c, expect=422)            # the helper sends a description of its own
    assert "operator's message" in r["detail"] and "title and tags only" in r["detail"]
    c.__exit__(None, None, None)


@pytest.mark.parametrize(("command", "column", "expected_prio"), [
    ("#now-todo", "todo", "p2"),
    ("#now-to-do", "todo", "p2"),
    ("#now-todo-p1", "todo", "p1"),
    ("#now-todo-p3", "todo", "p3"),
    ("#now-next", "todo", "p1"),
    ("#now-backlog", "todo", "p3"),
    ("#now-review", "review", ""),
    ("#now-parked", "parked", ""),
    ("#now-done", "done", ""),
    ("#now-doing", "doing", ""),
])
def test_now_with_a_column_files_the_message_there(
    tmp_path: Path, command: str, column: str, expected_prio: str,
) -> None:
    message = f"the login drops after ten minutes, look later {command}"
    c = _board(tmp_path / "data", message)
    wrong = _post(c, expect=422, status="doing" if column != "doing" else "todo", description="")
    assert column in wrong["detail"]
    out = _post(c, description="", created_time="21:13")
    meta = out["metadata"]
    assert meta["status"] == column and meta["lane"] == "Now" and out["description"] == message
    assert str(meta.get("priority") or "") == expected_prio
    # Only the task the chat starts on is marked for today.
    assert bool(meta.get("today_on")) == (column == "doing")
    events = c.get(f"/api/tasks/{meta['id']}/events").json()
    events = events.get("events") if isinstance(events, dict) else events
    verb = "started" if column == "doing" else "filed"
    assert any(e.get("field") == verb for e in events)
    c.__exit__(None, None, None)


def test_without_a_command_the_agent_can_pick_an_existing_board_lane(tmp_path: Path) -> None:
    root = tmp_path / "data"
    c = _board(root, "a plain message, no command")
    out = _post(c, assignee="Bugs")
    assert out["metadata"]["status"] == "agent" and out["metadata"]["lane"] == "Bugs"
    assert not out["metadata"].get("lane_kind")
    c.__exit__(None, None, None)


def test_a_second_card_after_the_now_card_is_refused_for_the_real_reason(tmp_path: Path) -> None:
    """The #now card is written; a second card in todo is refused, and the
    refusal never says the message had no #now when it had one."""
    c = _board(tmp_path / "data", "#now-todo the note ids come back wrong")
    assert _post(c, description="")["metadata"]["status"] == "todo"
    r = _post(c, expect=422, created_time="21:14", status="todo", title="Another finding")
    assert "already has its card" in r["detail"] and "starts a task in" not in r["detail"]
    # A message with no #now still says how one starts.
    c2 = _board(tmp_path / "data2", "a plain message")
    r = _post(c2, expect=422, status="todo")
    assert "starts a task in `doing`" in r["detail"]
    c.__exit__(None, None, None)
    c2.__exit__(None, None, None)


HELPER = {"helper": True, "helper_kind": "codex-subagent", "helper_of": ""}


@pytest.mark.parametrize("status", [None, "todo", "agent"])
def test_a_command_in_a_chat_marked_a_helper_is_refused_by_name(tmp_path: Path, status: str | None) -> None:
    """tk_2484f160: the operator's chat was marked a helper by mistake; its
    #now-todo made no task, and the agent's card went quietly to `agent`
    without the message. Now the write is refused and says why."""
    c = _board(tmp_path / "data", "#now-todo the note ids come back wrong", **HELPER)
    before = c.get("/api/tasks", params={"project": "alpha"}).json()
    over = {"description": ""} if status is None else {"status": status, "description": ""}
    r = _post(c, expect=422, **over)
    assert r["detail"].startswith("this chat (cc-a) is marked a helper chat (codex-subagent); "
                                  "operator commands do not apply here")
    assert "#now-todo" in r["detail"] and "tell the operator" in r["detail"]
    assert "starts a task in" not in r["detail"]
    assert c.get("/api/tasks", params={"project": "alpha"}).json() == before
    c.__exit__(None, None, None)


@pytest.mark.parametrize("text", ["a brief with no command", "a pasted #now-todo the operator muted #mute"])
def test_a_helper_without_a_command_still_files_its_card_in_agent(tmp_path: Path, text: str) -> None:
    c = _board(tmp_path / "data", text, **HELPER)
    out = _post(c)
    assert out["metadata"]["status"] == "agent"
    c.__exit__(None, None, None)


def test_the_board_passes_untouched(client: TestClient) -> None:
    board = _post(client, agent_id="operator", status="todo", tags="", priority="high")
    assert board["metadata"]["status"] == "todo" and board["metadata"]["priority"] == "p1"
    assert "ignored" not in board


def test_drop_it_archives_only_the_agents_own_agent_card(client: TestClient) -> None:
    tid = _post(client)["metadata"]["id"]
    # the creating agent may not move it anywhere else
    r = client.post(f"/api/tasks/{tid}/update", json={"status": "todo", "actor": "cc-a"})
    assert r.status_code == 422
    # another agent may not archive it
    r = client.post(f"/api/tasks/{tid}/update", json={"status": "done-archived", "actor": "cc-b"})
    assert r.status_code == 422
    # the creator may
    r = client.post(f"/api/tasks/{tid}/update", json={"status": "done-archived", "actor": "cc-a"})
    assert r.status_code == 200, r.text
    assert client.get(f"/api/tasks/{tid}").json()["metadata"]["status"] == "done-archived"
    # once the operator has classified it, the exception is gone
    other = _post(client, created_time="21:30")["metadata"]["id"]
    client.post(f"/api/tasks/{other}/update", json={"status": "todo", "actor": "operator"})
    r = client.post(f"/api/tasks/{other}/update", json={"status": "done-archived", "actor": "cc-a"})
    assert r.status_code == 422


def test_agent_is_a_known_status_for_the_operator_too(client: TestClient) -> None:
    out = _post(client, agent_id="operator", status="agent", tags="")
    assert out["metadata"]["status"] == "agent"
    r = client.post(f"/api/tasks/{out['metadata']['id']}/update", json={"status": "next", "actor": "operator"})
    assert r.status_code == 200


def test_the_sprint_is_the_operators_on_update_too(client: TestClient) -> None:
    """The create gate drops `sprint_id` and the contract says sprints are the
    operator's; the update gate used to take it from an agent."""
    tid = _post(client)["metadata"]["id"]
    r = client.post(f"/api/tasks/{tid}/update", json={"sprint_id": "sp_1", "actor": "cc-a"})
    assert r.status_code == 422 and "task_report" in r.json()["detail"]
    assert client.get(f"/api/tasks/{tid}").json()["metadata"].get("sprint_id", "") in ("", None)
    # the operator still plans
    assert client.post(f"/api/tasks/{tid}/update",
                       json={"sprint_id": "sp_1", "actor": "operator"}).status_code == 200


def test_a_column_suffix_belongs_to_now_only() -> None:
    """#task-done is not a #task: only #now takes a column."""
    from backend.sessions import task_command
    assert task_command("look later #task-done") == ("", "", "")
    assert task_command("look later #now-done {ui}") == ("now", "ui", "done")
    assert task_command("#task {ui} the cards") == ("task", "ui", "agent")


def test_comments_go_after_the_operators_text_which_stays_as_written(tmp_path: Path) -> None:
    c = _board(tmp_path / "data", "#now fix the login timeout")
    tid = _post(c, description="", title="Login timeout")["metadata"]["id"]
    up = lambda body: c.post(f"/api/tasks/{tid}/update", json={"actor": "cc-a", **body})  # noqa: E731
    assert up({"comment": "the timeout is in auth/session.py"}).status_code == 200
    assert up({"comment": "fixed: 30 min, a test added"}).status_code == 200
    assert c.get(f"/api/tasks/{tid}").json()["description"] == (
        "#now fix the login timeout\n\n--- comment from agent:\nthe timeout is in auth/session.py"
        "\n\n--- comment from agent:\nfixed: 30 min, a test added")
    refused = up({"description": "my own words"})
    assert refused.status_code == 422 and "comment" in refused.json()["detail"]
    assert up({"comment": "  "}).status_code == 422
    c.__exit__(None, None, None)


def test_the_same_task_twice_is_one_task_answered_200(client: TestClient) -> None:
    """tasklib.create_task: a repeat finds the task (existing, 200), for the
    board and for an agent's /task alike."""
    board = {"created_date": "2609-01", "created_time": "09:00", "project": "alpha",
             "agent_id": "operator", "title": "Same", "status": "todo"}
    first = client.post("/api/tasks", json=board)
    again = client.post("/api/tasks", json=board)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["existing"] is True and again.json()["metadata"]["id"] == first.json()["metadata"]["id"]
    mine = _post(client)
    assert _post(client, expect=200)["metadata"]["id"] == mine["metadata"]["id"]


# ---------------------------------------------------------- tags as agents send them
# Claude Code sent ``"tags": ["ag_followup"]`` eight times in two paid runs
# and was told ``unknown tag(s) ['ag_followup'] — 1–3 of: …, ag_followup, …``
# (round 5, the test suite case 5). A list of names is the same tags; any
# other shape is refused by its shape, and no refusal names a refused value
# among the allowed ones.


def _refusal_contradicts(detail: str, sent: object) -> bool:
    allowed = detail.split(" of: ", 1)[1] if " of: " in detail else ""
    names = sent if isinstance(sent, list) else [sent]
    return any(isinstance(n, str) and n and n in detail.split(" of: ")[0] and n in allowed for n in names)


def test_tags_as_a_list_of_names_are_the_same_tags(client: TestClient) -> None:
    one = _post(client, tags=["ag_followup"])
    assert one["metadata"]["tags"] == "ag_followup"
    two = _post(client, created_time="21:11", tags=["ag_bug", " ag_debt"])
    assert two["metadata"]["tags"] == "ag_bug,ag_debt"


@pytest.mark.parametrize("tags", [["ag_followup", 5], 5, {"ag_bug": 1}, True, [["ag_bug"]]])
def test_tags_of_another_shape_are_refused_by_their_shape(client: TestClient, tags: object) -> None:
    before = client.get("/api/tasks?project=alpha").json()
    out = _post(client, expect=422, tags=tags)
    assert "tags is text" in out["detail"], out
    assert "unknown tag" not in out["detail"]
    assert client.get("/api/tasks?project=alpha").json() == before


@pytest.mark.parametrize("tags", [["urgent"], "urgent", ["ag_followup", "urgent"], "AG_BUG"])
def test_a_tag_refusal_never_lists_the_refused_tag_as_allowed(client: TestClient, tags: object) -> None:
    out = _post(client, expect=422, tags=tags)
    assert not _refusal_contradicts(out["detail"], tags), out["detail"]


def test_an_agent_changes_its_tags_with_a_list(client: TestClient) -> None:
    tid = _post(client)["metadata"]["id"]
    r = client.post(f"/api/tasks/{tid}/update", json={"agent_id": "cc-a", "tags": ["ag_bug"]})
    assert r.status_code == 200, r.text
    assert client.get(f"/api/tasks/{tid}").json()["metadata"]["tags"] == "ag_bug"
    bad = client.post(f"/api/tasks/{tid}/update", json={"agent_id": "cc-a", "tags": ["ag_bug", 3]})
    assert bad.status_code == 422 and "tags is text" in bad.json()["detail"]
    unknown = client.post(f"/api/tasks/{tid}/update", json={"agent_id": "cc-a", "tags": ["urgent"]})
    assert unknown.status_code >= 400 and "unknown tag(s) urgent" in unknown.json()["detail"]
    assert client.get(f"/api/tasks/{tid}").json()["metadata"]["tags"] == "ag_bug"
