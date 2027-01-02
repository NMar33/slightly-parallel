"""What an agent does with a task, through the routes the MCP tools call: steps of a task, who works on it, the
context pack, start, progress, done and park."""

from __future__ import annotations

from itertools import count
import json
from pathlib import Path
import subprocess
from typing import Any

from fastapi.testclient import TestClient
import pytest

from backend import csvio, gitwork, server, taskteam
from backend.entities import ENTITIES
from tests.conftest import make_chat, make_task
from tests.test_task_4d_control_center import _mcp_headers, _operator_client, _seed_project_and_agents

ME, OTHER = "cc-worker1", "ag-critic1"
_keys = count(1)


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    _seed_project_and_agents(tmp_path / "data")
    return tmp_path / "data"


@pytest.fixture()
def client(root: Path):
    with _operator_client(root) as made:
        yield made


def act(client: TestClient, path: str, expect: int = 200, agent: str = ME, **body: Any) -> dict[str, Any]:
    body = {"agent_id": agent, "request_id": f"k{next(_keys)}", **body}
    answer = client.post(f"/api/tasks{path}", headers=_mcp_headers(), json=body)
    assert answer.status_code == expect, answer.text
    return answer.json()


def card(client: TestClient, title: str, expect: int = 201, **body: Any) -> Any:
    got = act(client, "", expect, project="ALPHA", title=title, created_date="2612-10", created_time="12:00", **body)
    return got["metadata"]["id"] if expect == 201 else got["detail"]


def committed(root: Path, *tasks: str) -> None:
    """The project gets a repository with one commit of each of these tasks."""
    repo = root.parent / "repo"
    git = ["git", "-C", str(repo), "-c", "user.name=Nova", "-c", "user.email=nova@example.com"]
    if not repo.exists():
        repo.mkdir()
        subprocess.run([*git, "init", "-q"], check=True)
        csvio.append_row(root / "integrations.csv", ("project", "path", "created_date", "statusline"),
                         {"project": "ALPHA", "path": str(repo), "created_date": "2612-10", "statusline": ""})
    for tid in tasks or ("",):
        (repo / f"{tid or 'seed'}.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", f"Change\n\nTask: {tid}" if tid else "Seed"], check=True)


def row(client: TestClient, tid: str) -> dict[str, Any]:
    listed = client.get("/api/tasks?project=ALPHA").json()["tasks"]
    return next(one for one in listed if one["id"] == tid)


def test_a_parent_counts_its_steps_and_a_card_without_steps_says_none(client: TestClient, root: Path) -> None:
    parent = make_task(client, "Water the greenhouse", project="ALPHA")
    steps = [card(client, f"Step {n}", part_of=parent) for n in range(4)]
    assert row(client, steps[0])["part_of"] == parent
    assert row(client, steps[0])["subtasks_summary"] is None
    act(client, f"/{steps[0]}/start")
    committed(root, steps[1])
    act(client, f"/{steps[1]}/report", summary="Done")
    act(client, f"/{steps[2]}/park", reason="Not needed", drop=True)
    assert row(client, parent)["subtasks_summary"] == {"total": 3, "done": 1, "active": 1}
    assert client.get(f"/api/tasks/{parent}").json()["metadata"]["subtasks_summary"] == {"total": 3, "done": 1, "active": 1}
    assert client.get(f"/api/tasks/{parent}/thread").json()["subtasks_summary"] == {"total": 3, "done": 1, "active": 1}


def test_steps_have_one_level_and_no_circles(client: TestClient, root: Path) -> None:
    parent = make_task(client, "Parent", project="ALPHA")
    step = card(client, "Step", part_of=parent)
    before = (root / "tasks.csv").read_bytes()
    assert f"name {parent} instead" in card(client, "Deeper", 422, part_of=step)
    assert "names no task" in card(client, "Nowhere", 422, part_of="tk_00000000")
    assert "as text" in card(client, "Shape", 422, part_of=[parent])
    for target, above, words in ((parent, parent, "itself"), (parent, step, "itself a step"),
                                 (parent, make_task(client, "Third", project="ALPHA"), "steps of its own")):
        refused = client.post(f"/api/tasks/{target}/update", json={"part_of": above})
        assert refused.status_code == 422 and words in refused.json()["detail"]
    assert (root / "tasks.csv").read_bytes().startswith(before)
    assert client.post(f"/api/tasks/{step}/update", json={"part_of": ""}).status_code == 200
    assert row(client, parent)["subtasks_summary"] is None


def test_an_agent_does_not_move_a_card_under_another(client: TestClient) -> None:
    parent, mine = make_task(client, "Parent", project="ALPHA"), card(client, "Mine")
    assert "operator's switch" in act(client, f"/{mine}/update", 422, part_of=parent)["detail"]


def test_old_files_read_without_the_new_column_and_file(client: TestClient, root: Path) -> None:
    tid = make_task(client, "From before", project="ALPHA")
    path, columns = root / "tasks.csv", ENTITIES["task"].columns
    rows = csvio.read_rows(path)
    path.write_text(",".join(c for c in columns if c != "part_of") + "\n", encoding="utf-8")
    for old in rows:
        csvio.append_row(path, [c for c in columns if c != "part_of"], {k: v for k, v in old.items() if k != "part_of"})
    client.app.state.store.rebuild()  # type: ignore[attr-defined]
    assert not (root / taskteam.PARTICIPANTS_CSV).exists()
    seen = row(client, tid)
    assert (seen["part_of"], seen["subtasks_summary"], seen["participants"]) == ("", None, [])
    act(client, f"/{tid}/start")
    assert [one["agent_id"] for one in row(client, tid)["participants"]] == [ME]


def test_start_records_who_where_and_on_what(client: TestClient, root: Path, tmp_path: Path) -> None:
    tid = make_task(client, "Fix the pump", project="ALPHA")
    copy = tmp_path / "copy"
    copy.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "batch/pump", str(copy)], check=True)
    usage = root / "projects" / "ALPHA" / "chats" / ME / "usage.jsonl"
    usage.write_text("".join(json.dumps(line) + "\n" for line in (
        {"id": "a", "model": "opus-old", "effort": "low", "helper": ""},
        {"id": "b", "model": "opus-new", "effort": "high", "helper": ""},
        {"id": "c", "model": "small", "effort": "", "helper": "h1"},
        {"id": "d", "model": "<synthetic>", "effort": "", "helper": ""})), encoding="utf-8")
    got = act(client, f"/{tid}/start", cwd=str(copy))
    assert got["id"] == tid and got["board"]["my"] == "todo"
    state = row(client, tid)["agent_state"]
    assert (state["agent_status"], state["agent_substage"], state["owner_agent"]) == ("doing", "working", ME)
    assert (state["branch"], Path(state["worktree"])) == ("batch/pump", copy.resolve())
    person, = row(client, tid)["participants"]
    assert person.pop("updated_at") and Path(person.pop("worktree")) == copy.resolve()
    assert person == {"agent_id": ME, "slot": "", "role": "working", "model": "opus-new", "effort": "high",
                      "substage": "working", "branch": "batch/pump", "sha": "", "critic_round": 0, "active": True}


def test_a_second_agent_joins_and_a_takeover_replaces_the_first(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import taskdesk

    monkeypatch.setattr(taskdesk, "gone", lambda _root, _agent: False)
    tid = make_task(client, "Shared work", project="ALPHA")
    act(client, f"/{tid}/start")
    act(client, f"/{tid}/start", agent=OTHER, role="reviewing")
    seen = row(client, tid)
    assert {(one["agent_id"], one["role"], one["active"]) for one in seen["participants"]} == {
        (ME, "working", True), (OTHER, "reviewing", True)}
    assert seen["agent_state"]["owner_agent"] == ME
    act(client, f"/{tid}/start", agent=OTHER, takeover=True)
    seen = row(client, tid)
    assert {(one["agent_id"], one["active"]) for one in seen["participants"]} == {(ME, False), (OTHER, True)}
    assert seen["agent_state"]["owner_agent"] == OTHER


def test_start_takes_an_easy_task_once_and_leaves_think_alone(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import taskdesk

    monkeypatch.setattr(taskdesk, "gone", lambda _root, _agent: False)
    easy, think = (make_task(client, name, project="ALPHA") for name in ("Easy one", "Think one"))
    assert client.post(f"/api/tasks/{easy}/easy", json={"marked": True}).status_code == 200
    assert client.post(f"/api/tasks/{think}/update", json={"think": True}).status_code == 200
    ready = client.get("/api/tasks/board?project=ALPHA&ready=true").json()
    assert [one["id"] for one in ready["tasks"]] == [easy]
    act(client, f"/{easy}/start")
    assert client.get("/api/tasks/board?project=ALPHA&ready=true").json()["total"] == 0
    assert "already taken" in act(client, f"/{easy}/start", 409, agent=OTHER)["detail"]
    act(client, f"/{think}/start", 422)
    assert row(client, think)["participants"] == [] and row(client, think)["agent_state"] is None


def test_a_repeated_start_is_one_start(client: TestClient, root: Path) -> None:
    tid = make_task(client, "Once", project="ALPHA")
    for _ in range(2):
        act(client, f"/{tid}/start", request_id="same")
    assert len(csvio.read_rows(root / taskteam.PARTICIPANTS_CSV)) == 1


def test_the_pack_holds_the_task_whole_and_says_nothing_twice(client: TestClient) -> None:
    parent = make_task(client, "Parent", project="ALPHA")
    tid = make_task(client, "The step", project="ALPHA", description="Every word of the operator", part_of=parent)
    beside = make_task(client, "Beside", project="ALPHA", part_of=parent)
    act(client, f"/{tid}/progress", note="Half way\nThe valve is out")
    act(client, f"/{tid}/entries", entry_class="decision", kind="question", headline="Which valve?")
    got = client.get(f"/api/tasks/{tid}/pack").json()
    assert [turn["text"] for turn in got["turns"]] == ["Every word of the operator"]
    assert got["part_of"]["id"] == parent and [one["id"] for one in got["siblings"]] == [beside]
    assert [(e["headline"], e["body_md"]) for e in got["thread"]][0] == ("Half way", "The valve is out")
    assert got["card"]["headline"] == "Which valve?"
    assert json.dumps(got).count("Every word of the operator") == 1
    assert client.get("/api/tasks/tk_00000000/pack").status_code == 404


def test_progress_raises_attention_and_never_lowers_it(client: TestClient) -> None:
    tid = card(client, "Internal work")
    assert row(client, tid)["effective_human_attention"] == "internal"
    act(client, f"/{tid}/progress", human_attention="may_need", note="Touches the schema")
    act(client, f"/{tid}/progress", human_attention="critical")
    assert row(client, tid)["effective_human_attention"] == "critical"
    act(client, f"/{tid}/progress", 422, human_attention="internal")
    act(client, f"/{tid}/progress", 422)


def test_a_card_may_ask_for_attention_when_it_is_made(client: TestClient) -> None:
    tid = card(client, "Risky", human_attention="critical")
    assert row(client, tid)["effective_human_attention"] == "critical"
    assert "human_attention is" in card(client, "Wrong", 422, human_attention="loud")


def test_done_closes_an_internal_card_and_brings_the_operators_to_their_desk(client: TestClient, root: Path) -> None:
    mine, theirs, left = card(client, "Internal"), make_task(client, "Operator's", project="ALPHA"), card(client, "Left")
    for tid in (mine, theirs, left):
        act(client, f"/{tid}/start")
    committed(root, mine, left)
    act(client, f"/{mine}/report", summary="Done")
    act(client, f"/{theirs}/report", summary="Done", evidence=[{"label": "Tests", "value": "12 passed", "kind": "test"}])
    act(client, f"/{left}/report", summary="Almost", leftovers=["The second pump"])
    assert row(client, mine)["agent_state"]["agent_status"] == "done"
    assert [one["active"] for one in row(client, mine)["participants"]] == [False]
    for tid in (theirs, left):
        state = row(client, tid)["agent_state"]
        assert (state["agent_status"], state["agent_substage"], state["ball"]) == ("review", "to_accept", "operator")
    assert row(client, theirs)["status"] == "todo"      # The operator's board is the operator's.
    shown = client.get(f"/api/tasks/{theirs}/pack").json()["card"]["evidence"]
    assert {"label": "Tests", "value": "12 passed", "kind": "test"} in shown


def test_an_open_question_keeps_an_internal_card_from_closing_and_from_a_second_start(client: TestClient) -> None:
    tid = card(client, "Has a question")
    act(client, f"/{tid}/start")
    act(client, f"/{tid}/entries", entry_class="decision", kind="question", headline="Which one?")
    assert "operator's answer" in act(client, f"/{tid}/start", 409, agent=OTHER)["detail"]
    act(client, f"/{tid}/report", summary="Done anyway")
    assert row(client, tid)["agent_state"]["agent_status"] == "review"


def test_park_stops_everybody_and_drop_takes_only_the_agents_own_card(client: TestClient) -> None:
    theirs, mine = make_task(client, "Operator's", project="ALPHA"), card(client, "Mine")
    act(client, f"/{theirs}/start")
    assert "without drop" in act(client, f"/{theirs}/park", 422, reason="No", drop=True)["detail"]
    assert row(client, theirs)["agent_state"]["agent_status"] == "doing"
    act(client, f"/{theirs}/park", reason="Blocked by the supplier")
    assert row(client, theirs)["agent_state"]["agent_status"] == "parked" and row(client, theirs)["status"] == "todo"
    assert [one["active"] for one in row(client, theirs)["participants"]] == [False]
    for _ in range(2):
        act(client, f"/{mine}/park", reason="Not needed", drop=True, request_id="drop-once")
    assert client.get(f"/api/tasks/{mine}").json()["metadata"]["status"] == "done-archived"


def test_the_board_slice_filters_by_layer_step_words_and_queue(client: TestClient) -> None:
    parent = make_task(client, "Water pump", project="ALPHA", priority="p1")
    step = card(client, "Pump valve", part_of=parent)
    act(client, f"/{parent}/start")

    def ids(**query: Any) -> set[str]:
        got = client.get("/api/tasks/board", params={"project": "ALPHA", **query})
        assert got.status_code == 200, got.text
        return {one["id"] for one in got.json()["tasks"]}

    assert ids() == {parent, step} and ids(layer="my") == {parent}
    assert ids(layer="my", status="agent") == set() and ids(layer="agent", status="todo") == {step}
    raised = card(client, "Needs a look", human_attention="may_need")
    assert ids(layer="my", status="agent") == {raised}
    act(client, f"/{raised}/park", reason="Seen", drop=True)
    assert ids(layer="agent", status="doing") == {parent} and ids(layer="my", status="todo") == {parent}
    assert ids(part_of=parent) == {step} and ids(q="valve PUMP") == {step} and ids(priority="p1") == {parent}
    assert ids(ready=True) == {step} and len(ids(limit=1)) == 1
    assert client.get("/api/tasks/board?project=ALPHA&layer=both").status_code == 422


def test_a_chat_without_a_terminal_that_is_silent_for_a_day_has_left(root: Path) -> None:
    from backend.taskdesk import gone

    make_chat(root, "ALPHA", "cc-old", [("2026-01-01T10:00:00", "start", "ok")], session_ref="old")
    assert gone(root, "cc-old") and gone(root, "cc-unknown")


def test_deleting_a_task_takes_its_participants_along(client: TestClient, root: Path) -> None:
    tid = make_task(client, "Short life", project="ALPHA")
    act(client, f"/{tid}/start")
    deleted = client.post(f"/api/tasks/{tid}/delete")
    assert deleted.status_code == 200 and deleted.json()["moved"]["task_participants"] == 1
    assert csvio.read_rows(root / taskteam.PARTICIPANTS_CSV) == []


def easy(client: TestClient, title: str) -> str:
    tid = make_task(client, title, project="ALPHA")
    assert client.post(f"/api/tasks/{tid}/easy", json={"marked": True}).status_code == 200
    return tid


def holder(client: TestClient, tid: str) -> str:
    return client.get(f"/api/tasks/{tid}").json()["metadata"]["easy_taken_by"] or ""


def test_a_refused_or_repeated_start_leaves_the_claim_where_it_is(client: TestClient) -> None:
    tid = easy(client, "Claimed")
    act(client, f"/{tid}/start", request_id="mine")
    act(client, f"/{tid}/entries", entry_class="decision", kind="question", headline="Which?")
    act(client, f"/{tid}/start", 409, agent=OTHER, takeover=True)
    assert holder(client, tid) == ME
    other = easy(client, "Taken over")
    act(client, f"/{other}/start", request_id="first")
    act(client, f"/{other}/start", agent=OTHER, takeover=True)
    assert act(client, f"/{other}/start", request_id="first")["existing"] and holder(client, other) == OTHER


def test_a_parked_easy_task_is_free_again(client: TestClient) -> None:
    tid = easy(client, "Parked")
    act(client, f"/{tid}/start")
    act(client, f"/{tid}/park", reason="Later")
    assert holder(client, tid) == ""
    act(client, f"/{tid}/start", agent=OTHER)
    assert holder(client, tid) == OTHER


def test_only_who_asked_may_park_over_an_open_question(client: TestClient) -> None:
    tid = make_task(client, "Asked", project="ALPHA")
    act(client, f"/{tid}/entries", entry_class="decision", kind="question", headline="Which?")
    assert "another agent" in act(client, f"/{tid}/park", 409, agent=OTHER, reason="Stop")["detail"]
    act(client, f"/{tid}/park", reason="Not needed any more")


def test_a_refused_note_changes_no_field(client: TestClient) -> None:
    tid = card(client, "Old title")
    act(client, f"/{tid}/progress", 422, title="New title", note="First line\n" + "x" * 32_001)
    act(client, f"/{tid}/progress", note="One", request_id="used")
    act(client, f"/{tid}/progress", 409, note="Two", title="New title", request_id="used")
    assert row(client, tid)["title"] == "Old title"
    act(client, f"/{tid}/progress", note="One", title="New title", request_id="both")
    act(client, f"/{tid}/progress", note="One", title="New title", request_id="both")
    assert row(client, tid)["title"] == "New title"


def test_a_repeated_create_finds_its_card_whatever_became_of_the_parent(client: TestClient) -> None:
    parent = make_task(client, "Parent", project="ALPHA")
    step = card(client, "Step", part_of=parent, request_id="step")
    assert client.post(f"/api/tasks/{parent}/archive", json={}).status_code == 200
    again = act(client, "", 200, project="ALPHA", title="Step", created_date="2612-10", created_time="12:00",
                part_of=parent, request_id="step")
    assert again["metadata"]["id"] == step


def test_a_now_card_takes_one_title_without_tags_and_names_a_dropped_parent(client: TestClient, root: Path) -> None:
    parent = make_task(client, "Parent", project="ALPHA")
    (root / "now.json").write_text('{"since": "2026-01-01T00:00:00"}', encoding="utf-8")
    make_chat(root, "ALPHA", ME, [("2026-12-10T10:00:00", "start", "ok"), ("2026-12-10T10:05:00", "#now mend the gate", "")],
              session_ref="sess-w1", stamp_session=True)
    client.app.state.store.rebuild()  # type: ignore[attr-defined]
    sent = {"project": "ALPHA", "status": "doing", "created_date": "2612-10", "created_time": "10:05"}
    first = client.post("/api/tasks", headers=_mcp_headers(), json={
        **sent, "agent_id": ME, "request_id": "n1", "title": "Mend the gate", "part_of": parent})
    assert first.status_code in (200, 201), first.text
    assert "part_of" in first.json()["ignored"] and not first.json()["metadata"]["part_of"]
    second = client.post("/api/tasks", headers=_mcp_headers(), json={**sent, "agent_id": ME, "request_id": "n2", "title": "Another"})
    assert second.status_code == 422 and "already has its card" in second.text


@pytest.mark.parametrize("history", ["no repository", "none of this task"])
def test_an_internal_card_without_a_commit_waits_for_the_operator(client: TestClient, root: Path, history: str) -> None:
    if history == "none of this task":
        committed(root)
    parent = make_task(client, "Parent", project="ALPHA")
    tid = card(client, "No commit", part_of=parent)
    act(client, f"/{tid}/start")
    act(client, f"/{tid}/report", summary="Done")
    assert row(client, tid)["agent_state"]["agent_substage"] == "to_accept"
    assert row(client, parent)["subtasks_summary"]["done"] == 0


def test_a_linked_commit_closes_an_internal_card_too(client: TestClient, root: Path) -> None:
    committed(root)
    tid = card(client, "Linked")
    sha = subprocess.run(["git", "-C", str(root.parent / "repo"), "rev-parse", "HEAD"], check=True, capture_output=True,
                         text=True).stdout.strip()
    act(client, f"/{tid}/commits", shas=[sha])
    act(client, f"/{tid}/report", summary="Done")
    assert row(client, tid)["agent_state"]["agent_status"] == "done"


@pytest.mark.parametrize("history", ["read before", "read for this report", "new since it was read"])
def test_an_empty_commit_that_names_the_task_closes_its_card(client: TestClient, root: Path, history: str) -> None:
    committed(root)
    tid, other = card(client, "Checkpoint"), card(client, "Another")
    repo, store = root.parent / "repo", client.app.state.store  # type: ignore[attr-defined]
    gitwork.forget()
    if history == "new since it was read":
        assert server._warm_git(store)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Nova", "-c", "user.email=nova@example.com", "commit", "-q",
                    "--allow-empty", "-m", "Checkpoint", "-m", f"Task: {tid}"], check=True)
    if history == "read before":
        gitwork.forget()
        assert server._warm_git(store)
    act(client, f"/{tid}/report", summary="Done")
    act(client, f"/{other}/report", summary="Done")
    state = row(client, tid)["agent_state"]
    assert (state["agent_status"], state["sha"]) == ("done", "")
    assert row(client, other)["agent_state"]["agent_status"] == "review"
    gitwork.forget()


def test_a_commit_of_a_repository_that_was_replaced_closes_nothing(
    client: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = card(client, "From the old repository")
    committed(root, tid)
    gitwork.forget()
    assert server._warm_git(client.app.state.store)  # type: ignore[attr-defined]
    repo = root.parent / "repo"
    repo.rename(root.parent / "previous")
    (root / "integrations.csv").rename(root / "kept.csv")
    committed(root)
    (root / "kept.csv").replace(root / "integrations.csv")
    monkeypatch.setattr(gitwork, "_background_warm_repo", lambda *_: None)
    act(client, f"/{tid}/report", summary="Done")
    state = row(client, tid)["agent_state"]
    assert (state["agent_status"], state["agent_substage"]) == ("review", "to_accept")
    gitwork.forget()
