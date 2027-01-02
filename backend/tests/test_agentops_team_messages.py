"""A team's work moves by messages: a task is given, a commit handed over, a review answered. The server finds
the work, the round and the revision itself, and never guesses."""
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import app_settings, mcp, msgdeliver, msgledger, termlib
from backend.agent_roles import SETTING
from backend.agentops import commands, contract as c, delivery, snapshot, team_messages
from backend.agentops.store import Store
from tests.conftest import make_chat
from tests.test_agentops_commands import page  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import call
from tests.test_codex_identity import _Api

VEGA, SOL = "ag-00000011", "ag-00000012"
SESSIONS = {ATLAS: "Atlas", NOVA: "Nova", VEGA: "Vega", SOL: "Sol"}


def git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=Nova", "-c", "user.email=nova@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(folder, name):
    (folder / name).write_text(name + "\n", encoding="utf-8")
    git(folder, "add", name)
    git(folder, "commit", "-qm", name)
    return git(folder, "rev-parse", "HEAD")


@pytest.fixture
def team(world, tmp_path, monkeypatch):  # noqa: F811
    """Atlas leads, Nova works in a copy of her own, Vega reviews."""
    root = world.data_root
    for agent in (VEGA, SOL):
        make_chat(root, "app", agent, [], session_ref=SESSIONS[agent])
    app_settings.save(root, {SETTING: True})
    repo = tmp_path / "code" / "app"
    repo.mkdir(parents=True)
    git(repo, "init", "-qb", "master")
    base = commit(repo, "first.txt")
    copy = tmp_path / "code" / "copy"
    git(repo, "worktree", "add", "-qb", "work/nova", str(copy))
    monkeypatch.setattr(termlib, "registered_project_dirs", lambda _root: {"app": repo})
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (False, "waiting"))
    made = call(world, "ops_graph", "team", name="Atlas", changes=[
        {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Lead"},
        {"op": "join", "hub_id": "lead", "to": ATLAS},
        {"op": "hub", "key": "backend", "purpose": "work", "name": "backend", "manager_id": "lead"},
        {"op": "join", "hub_id": "backend", "to": NOVA},
        {"op": "hub", "key": "critic", "purpose": "review", "name": "critic", "manager_id": "lead"},
        {"op": "join", "hub_id": "critic", "to": VEGA}])
    with Store.open(root, "operator", world, write=True) as store:
        seat, = (p for p in store.all(c.Participation) if p.agent_id == NOVA)
        place = store.add(c.Workspace, "planned", project="app", workspace_type="worktree", directory=str(copy),
                          writer_id=NOVA, repository=str(repo), ref="refs/heads/work/nova", base_sha=base)
        store.edit(seat, "workspace", workspace_id=place.id)
    return SimpleNamespace(view=world, root=root, repo=repo, copy=copy, base=base, id=made["team_id"], ids=made["ids"])


def say(team, agent, kind, text="", **more):
    return team_messages.run(team.view, agent, {"kind": kind, "text": text, "session_id": SESSIONS[agent], **more})


def judge(team, agent, kind, text, **more):
    """A critic answers what it has read."""
    msgledger.inbox(team.root, agent, 0)
    return say(team, agent, kind, text, **more)


def refused(team, agent, kind, text="", **more):
    with pytest.raises(HTTPException) as caught:
        say(team, agent, kind, text, **more)
    return caught.value


def unread(team, agent):
    return [row["text"] for row in msgledger.inbox(team.root, agent, 0)["unread"]]


def records(team, kind):
    with Store.open(team.root, "operator", team.view) as store:
        return store.all(kind)


def test_a_task_starts_at_once_and_ends_what_was_open(team):
    first = say(team, ATLAS, "task", "Build it for tk_00000001", to="Backend")
    assert (first["slot"], first["to"], first["status"]) == ("backend", NOVA, "started")
    told, = unread(team, NOVA)
    assert told.startswith("Build it for tk_00000001\n") and first["assignment"] in told
    second = say(team, ATLAS, "task", "Now this", to="backend")
    jobs = {job.id: job.status for job in records(team, c.Assignment)}
    assert jobs == {first["assignment"]: "completed", second["assignment"]: "started"}
    assert {w.goal: (w.status, w.task_id) for w in records(team, c.Work)} == {
        "Build it for tk_00000001": ("completed", "tk_00000001"), "Now this": ("open", None)}


def test_the_same_request_gives_one_task_and_one_message(team):
    sent = [say(team, ATLAS, "task", "Once", to="backend", request_id="one") for _ in range(2)]
    assert sent[0] == sent[1]
    assert len(records(team, c.Work)) == 1 and len(unread(team, NOVA)) == 1


def test_only_who_may_arrange_the_team_gives_tasks(team):
    assert refused(team, NOVA, "task", "Do mine", to="critic").status_code == 403
    assert records(team, c.Work) == []


def test_a_commit_goes_to_the_critic_back_and_to_the_coordinator(team):
    say(team, ATLAS, "task", "Build it", to="backend")
    unread(team, NOVA)
    one = commit(team.copy, "one.txt")
    sent = say(team, NOVA, "submit", "Look at the lock")
    assert (sent["slot"], sent["status"], sent["round"], sent["sha"], sent["branch"]) == (
        "critic", "assigned", 1, one, "work/nova")
    asked, = unread(team, VEGA)
    assert f"R1 · work/nova · {one}" in asked and "Goal: Build it" in asked and "one.txt" in asked
    assert "Look at the lock" in asked and "first.txt" not in asked

    back = judge(team, VEGA, "changes", "The lock is never freed\nNo test")
    assert (back["status"], back["round"], back["slot"]) == ("returned", 1, "backend")
    told, = unread(team, NOVA)
    assert told.count("The lock is never freed") == 1 and "No test" in told and unread(team, ATLAS) == []

    two = commit(team.copy, "two.txt")
    assert say(team, NOVA, "submit")["round"] == 2
    assert f"R2 · work/nova · {two}" in unread(team, VEGA)[0]
    assert judge(team, VEGA, "pass", "Good")["status"] == "passed"
    accepted, = unread(team, ATLAS)
    assert accepted.startswith("Every check passed.") and two in accepted and "Goal: Build it" in accepted


def test_the_third_changes_stop_the_line_and_tell_the_coordinator(team):
    say(team, ATLAS, "task", "Build it", to="backend")
    for number in (1, 2, 3):
        commit(team.copy, f"{number}.txt")
        assert say(team, NOVA, "submit")["round"] == number
        row = judge(team, VEGA, "changes", f"Finding {number}")
    assert row["status"] == "stopped"
    told = unread(team, ATLAS)
    assert len(told) == 1 and "Finding 3" in told[0]
    commit(team.copy, "4.txt")
    assert refused(team, NOVA, "submit").status_code == 409
    assert len(records(team, c.Request)) == 3
    say(team, ATLAS, "task", "Another way", to="backend")
    commit(team.copy, "5.txt")
    assert say(team, NOVA, "submit")["round"] == 1


@pytest.mark.parametrize("state", ["changed", "untracked", "renamed"])
def test_uncommitted_work_is_not_handed_over(team, state):
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    if state == "renamed":
        git(team.copy, "mv", "one.txt", "other.txt")
    else:
        (team.copy / ("one.txt" if state == "changed" else "new.txt")).write_text("more", encoding="utf-8")
    error = refused(team, NOVA, "submit")
    assert error.status_code == 409 and ".txt" in error.detail["detail"]
    assert records(team, c.Request) == [] and unread(team, VEGA) == []


def test_a_branch_without_a_commit_of_its_own_is_not_handed_over(team):
    say(team, ATLAS, "task", "Build it", to="backend")
    assert refused(team, NOVA, "submit").status_code == 409
    commit(team.repo, "master.txt")
    git(team.copy, "merge", "-q", "master")
    assert refused(team, NOVA, "submit").status_code == 409


def test_what_master_brought_in_is_not_in_the_diff(team):
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "mine.txt")
    commit(team.repo, "theirs.txt")
    git(team.copy, "merge", "-q", "--no-edit", "master")
    say(team, NOVA, "submit")
    asked, = unread(team, VEGA)
    assert "mine.txt" in asked and "theirs.txt" not in asked


def test_a_newer_commit_replaces_the_one_under_review_in_the_same_round(team):
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    two = commit(team.copy, "two.txt")
    assert say(team, NOVA, "submit")["round"] == 1
    judge(team, VEGA, "pass", "Good")
    done = [r for r in records(team, c.Request) if r.status == "completed"]
    assert [r.revision.sha for r in done] == [two]


def test_without_a_critic_the_commit_goes_to_the_coordinator(team):
    with Store.open(team.root, "operator", team.view, write=True) as store:
        seat, = (p for p in store.all(c.Participation) if p.agent_id == VEGA)
        store.edit(store.get(c.Hub, seat.hub_id), "purpose", purpose="work")
    say(team, ATLAS, "task", "Build it", to="backend")
    sha = commit(team.copy, "one.txt")
    sent = say(team, NOVA, "submit", "Ready")
    assert (sent["slot"], sent["to"], sent["status"]) == ("Lead", ATLAS, "sent")
    told, = unread(team, ATLAS)
    assert sha in told and "Goal: Build it" in told and "Ready" in told


def test_a_critic_with_a_task_of_its_own_still_gets_reviews(team):
    say(team, ATLAS, "task", "Review everything of Nova", to="critic")
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    assert say(team, NOVA, "submit")["status"] == "assigned"


def test_an_answer_without_a_review_changes_nothing(team):
    before = len(records(team, c.Observation))
    assert refused(team, VEGA, "pass", "Good").status_code == 409
    assert refused(team, NOVA, "submit").status_code == 409
    assert len(records(team, c.Observation)) == before


def test_two_open_reviews_are_told_apart_never_guessed(team):
    with Store.open(team.root, "operator", team.view, write=True) as store:
        hub = store.add(c.Hub, "created", team_id=team.id, name="frontend", purpose="work", manager_id=team.ids["lead"])
        store.add(c.Participation, "joined", hub_id=hub.id, agent_id=SOL, session_ref="Sol", joined_at=c.timestamp())
        seat, = (p for p in store.all(c.Participation) if p.agent_id == VEGA)
        store.edit(seat, "capacity", capacity=2)
    other = team.copy.parent / "other"
    git(team.repo, "worktree", "add", "-qb", "work/sol", str(other))
    with Store.open(team.root, "operator", team.view, write=True) as store:
        seat, = (p for p in store.all(c.Participation) if p.agent_id == SOL)
        place = store.add(c.Workspace, "planned", project="app", workspace_type="worktree", directory=str(other),
                          writer_id=SOL, repository=str(team.repo), base_sha=team.base)
        store.edit(seat, "workspace", workspace_id=place.id)
    for agent, slot, folder in ((NOVA, "backend", team.copy), (SOL, "frontend", other)):
        say(team, ATLAS, "task", "Build " + slot, to=slot)
        commit(folder, slot + ".txt")
        say(team, agent, "submit")
    unread(team, VEGA)
    error = refused(team, VEGA, "pass", "Good")
    assert error.status_code == 409 and "backend, frontend" in error.detail["detail"]
    assert judge(team, VEGA, "changes", "No", to="frontend")["slot"] == "frontend"
    assert judge(team, VEGA, "pass", "Good")["slot"] == "backend"


def test_a_name_finds_only_the_senders_own_team(team):
    make = [{"op": "hub", "key": "x", "purpose": "work", "name": "elsewhere"}, {"op": "join", "hub_id": "x", "to": SOL}]
    call(team.view, "ops_graph", "second", name="Vega", changes=make)
    assert team_messages.recipient(team.view, NOVA, "CRITIC") == VEGA
    assert team_messages.recipient(team.view, NOVA, "coordinator") == ATLAS
    with pytest.raises(HTTPException) as caught:
        team_messages.recipient(team.view, NOVA, "elsewhere")
    assert caught.value.status_code == 404


def test_through_the_real_client(team, page, monkeypatch):  # noqa: F811
    def client(agent):
        made = mcp.Translator(_Api(page), cwd=str(team.root))
        monkeypatch.setattr(made, "_ask_identity", lambda: {
            "agent_id": agent, "session_id": SESSIONS[agent], "project": "app", "identity_source": "thread"})
        return made

    atlas, nova, vega = client(ATLAS), client(NOVA), client(VEGA)
    atlas.ensure()
    shape = next(t for t in atlas._tool_definitions() if t["name"] == "message")["inputSchema"]
    assert shape["required"] == ["text"] and "submit" in shape["properties"]["kind"]["enum"]
    plain = atlas.call("message", {"to": "backend", "text": "Hello"})
    assert plain["message"]["to_agent"] == NOVA and "hint" not in plain
    assert atlas.call("message", {"to": "backend", "kind": "task", "text": "Build it"})["status"] == "started"
    sha = commit(team.copy, "one.txt")
    assert 'kind: "submit"' in nova.call("message", {"to": "critic", "text": "Done"})["hint"]
    assert nova.call("message", {"kind": "submit", "text": ""})["sha"] == sha
    assert '"pass" | "changes"' in vega.call("message", {"to": "backend", "text": "Hm"})["hint"]
    vega.call("messages", {})
    assert vega.call("message", {"kind": "pass", "text": "Good"})["status"] == "passed"
    with pytest.raises(mcp.ApiError, match="no open review"):
        vega.call("message", {"kind": "pass", "text": "Good"})


def test_an_answer_lost_by_a_crash_is_sent_once_by_the_tick(team, monkeypatch):
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    unread(team, NOVA)
    with monkeypatch.context() as broken:
        broken.setattr(delivery, "flush", lambda *_: None)
        judge(team, VEGA, "changes", "Once")
    assert unread(team, NOVA) == []
    for _ in range(2):
        delivery.retry(team.view)
    assert len(unread(team, NOVA)) == 1


def test_words_about_an_older_commit_never_settle_the_newer(team):
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    first, = msgledger.inbox(team.root, VEGA, 0)["unread"]
    commit(team.copy, "two.txt")
    say(team, NOVA, "submit")
    assert refused(team, VEGA, "pass", "one is good").status_code == 409            # The second one is not read yet.
    unread(team, VEGA)
    assert refused(team, VEGA, "pass", "one is good", reply_to=first["id"]).status_code == 409
    assert refused(team, VEGA, "pass", "Good", to="frontend").status_code == 409
    assert unread(team, ATLAS) == []
    assert say(team, VEGA, "pass", "Good", to="coordinator")["status"] == "passed"


def test_a_task_outlives_a_stop_before_its_message(team, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(delivery, "flush", lambda *_: None)
        say(team, ATLAS, "task", "Build it", to="backend")
    assert unread(team, NOVA) == []
    for _ in range(3):
        delivery.retry(team.view)
    told, = msgledger.inbox(team.root, NOVA, 0)["unread"]
    assert told["text"].startswith("Build it") and told["from_agent"] == ATLAS


def test_on_the_trunk_only_what_came_after_the_task_is_handed_over(team, monkeypatch):
    """Nova sits in the project's own folder: no copy, no recorded base."""
    with Store.open(team.root, "operator", team.view, write=True) as store:
        seat, = (p for p in store.all(c.Participation) if p.agent_id == NOVA)
        store.edit(seat, "workspace", workspace_id=None)
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00")
    commit(team.repo, "others.txt")
    say(team, ATLAS, "task", "Build it", to="backend")
    assert refused(team, NOVA, "submit").status_code == 409
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    sha = commit(team.repo, "mine.txt")
    assert say(team, NOVA, "submit")["sha"] == sha
    asked, = unread(team, VEGA)
    assert "mine.txt" in asked and "others.txt" not in asked


def test_an_answer_for_one_team_leaves_the_other_teams_review(team):
    other = call(team.view, "ops_graph", "second", name="Vega", changes=[
        {"op": "hub", "key": "review", "purpose": "review", "name": "judge"}, {"op": "join", "hub_id": "review", "to": VEGA}])
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    unread(team, VEGA)
    assert refused(team, VEGA, "pass", "Good", team_id=other["team_id"]).status_code == 409
    assert say(team, VEGA, "pass", "Good", team_id=team.id)["status"] == "passed"


def consult(team, key):
    """A question to the critic about the very commit, asked with the page's command as the worker."""
    work, = (w for w in records(team, c.Work) if w.status == "open")
    sha = git(team.copy, "rev-parse", "HEAD")
    return commands.run(team.view, NOVA, "ops_request", {
        "project": "app", "request_id": key, "session_id": "Nova", "work": work.id, "to": "critic", "type_id": "consult",
        "revision": {"kind": "code", "repository": str(team.repo), "sha": sha}})["request"]


@pytest.mark.parametrize("answered", [True, False])
def test_a_consultation_never_stands_for_the_review(team, answered):
    with Store.open(team.root, "operator", team.view, write=True) as store:
        seat, = (p for p in store.all(c.Participation) if p.agent_id == VEGA)
        store.edit(seat, "capacity", capacity=2)
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    asked = consult(team, "ask")
    if answered:
        assert judge(team, VEGA, "pass", "Looks fine")["status"] == "answered"
    sent = say(team, NOVA, "submit")
    assert (sent["slot"], sent["status"], sent["round"]) == ("critic", "assigned", 1) and sent["request"] != asked
    kinds = {r.id: (r.rules.purpose, r.status) for r in records(team, c.Request)}
    assert kinds == {asked: ("consult", "completed" if answered else "assigned"), sent["request"]: ("review", "assigned")}
    assert unread(team, ATLAS) == []
    if not answered:        # Two are open: nothing is guessed.
        unread(team, VEGA)
        assert refused(team, VEGA, "pass", "Good").status_code == 409
        with Store.open(team.root, "operator", team.view) as store:
            letters = {a.request_id: a.message_id for a in store.all(c.Attempt)}
        assert say(team, VEGA, "pass", "An answer", reply_to=letters[asked])["status"] == "answered"
        assert unread(team, ATLAS) == []
    assert judge(team, VEGA, "pass", "Good")["status"] == "passed"
    told, = unread(team, ATLAS)
    assert told.startswith("Every check passed.")


def test_a_consultation_beside_a_review_neither_resets_the_rounds_nor_hides_the_pass(team):
    with Store.open(team.root, "operator", team.view, write=True) as store:
        seat, = (p for p in store.all(c.Participation) if p.agent_id == VEGA)
        store.edit(seat, "capacity", capacity=2)
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    say(team, NOVA, "submit")
    judge(team, VEGA, "changes", "More")
    commit(team.copy, "two.txt")
    consult(team, "first")
    question, = (row["id"] for row in msgledger.inbox(team.root, VEGA, 0)["unread"])
    assert say(team, NOVA, "submit")["round"] == 2
    review, = (row["id"] for row in msgledger.inbox(team.root, VEGA, 0)["unread"])
    assert say(team, VEGA, "pass", "An answer", reply_to=question)["status"] == "answered"
    assert unread(team, ATLAS) == []
    judge(team, VEGA, "changes", "Still not", reply_to=review)
    commit(team.copy, "three.txt")
    consult(team, "second")
    judge(team, VEGA, "pass", "An answer")
    assert say(team, NOVA, "submit")["round"] == 3         # An answered question does not start the count over.
    assert judge(team, VEGA, "pass", "Good")["status"] == "passed"
    assert unread(team, ATLAS)[0].startswith("Every check passed.")


def test_an_answered_question_never_shows_the_work_as_ready(team):
    """A check holds the first gate, so no review to the critic exists yet."""
    team.view.view_mtime, team.view.projects = 1, [SimpleNamespace(code="app")]

    def shown():
        seen = [snapshot.read(team.view, "app").objects,
                commands.read_own(team.view, NOVA, {"project": "app", "session_id": "Nova"})["objects"]]
        rows = [next(r for r in objects if r["type"] == "Work" and r["status"] == "open") for objects in seen]
        critic = team.ids["critic"]
        assert rows[0]["ready"] == rows[1]["ready"] and rows[0]["checks"] == rows[1]["checks"]
        return rows[0]["ready"], rows[0]["checks"][critic]

    with Store.open(team.root, "operator", team.view, write=True) as store:
        store.add(c.Hub, "created", team_id=team.id, name="tests", purpose="check", argv=["true"], manager_id=team.ids["lead"])
    say(team, ATLAS, "task", "Build it", to="backend")
    commit(team.copy, "one.txt")
    consult(team, "ask")
    judge(team, VEGA, "pass", "Looks fine")
    assert say(team, NOVA, "submit")["slot"] == "tests"
    assert shown() == (False, "unknown")
    with Store.open(team.root, "operator", team.view, write=True) as store:
        bot, = (r for r in store.all(c.Request) if r.status == "queued")
        store.edit(bot, "result", status="completed", reason="pass")
    assert shown() == (False, "unknown")
    assert say(team, NOVA, "submit")["slot"] == "critic"
    assert shown() == (False, "pending")
    judge(team, VEGA, "pass", "Good")
    assert shown() == (True, "pass")
