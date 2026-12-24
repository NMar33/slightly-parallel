"""Team mode on a big project: what one answer reads must not grow with chats times chats.

The operator had 353 chats. Every participant was looked up through all of them, a page took
minutes, and terminals lost their connection. Reads are counted, not seconds: a count is the
same on every machine."""
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

from backend import app_settings, memberships
from backend.agent_roles import SETTING
from backend.agentops import access, contract as c, delivery, mirrors, snapshot
from backend.agentops.store import Store
from backend.server import create_app

CHATS, TABS, SEATS = 350, 60, 6
_counted: list[Counter] = []


def _count(event, args):
    # An audit hook cannot be removed. It counts only between reads.start and its end.
    if _counted and event == "open" and isinstance(args[0], str):
        _counted[-1][Path(args[0]).name] += 1
    elif _counted and event == "sqlite3.connect":
        _counted[-1]["sqlite"] += 1
    elif _counted and event == "subprocess.Popen":
        _counted[-1]["process"] += 1


sys.addaudithook(_count)


def reads(run):
    _counted.append(Counter())
    try:
        run()
    finally:
        found = _counted.pop()
    return found


@pytest.fixture(scope="module", params=["no team", "team"])
def big(request, tmp_path_factory):
    """The mode alone was enough: the operator had not made a team."""
    root = tmp_path_factory.mktemp("big")
    for i in range(CHATS):
        folder = root / "projects" / "app" / "chats" / f"cc-{i:08x}"
        folder.mkdir(parents=True)
        (folder / "meta.json").write_text(json.dumps({
            "agent_id": folder.name, "project": "app", "session_ref": f"s{i}", "agent_name": f"Vega {i}",
            "tool": "claude-code", "terminal": f"t{i:08x}" if i < TABS else ""}), encoding="utf-8")
    (root / "projects" / "app" / "goals.csv").write_text("id,goal_text\n", encoding="utf-8")
    (root / "terminal").mkdir()
    (root / "terminal" / "sessions.json").write_text(json.dumps({"sessions": [
        {"id": f"t{i:08x}", "agent_id": f"cc-{i:08x}", "backend": "plain", "project": "app", "cwd": str(root),
         "kind": "resume", "label": str(i)} for i in range(TABS)]}), encoding="utf-8")
    app_settings.save(root, {SETTING: True, "terminal.enabled": True})
    view = create_app(data_root=root, watch=False, run_monitor=False).state.store
    if request.param == "team":
        with Store.open(root, "operator", view, write=True) as store:
            team = store.add(c.Team, "create", projects=["app"], name="Vega")
            head = store.add(c.Hub, "hub", team_id=team.id, name="Head", purpose="coordinate")
            hub = store.add(c.Hub, "hub", team_id=team.id, name="Work", purpose="work", manager_id=head.id)
            for i in range(SEATS):
                store.add(c.Participation, "join", agent_id=f"cc-{i:08x}", session_ref=f"s{i}", joined_at=c.timestamp(),
                          hub_id=(head if i == 0 else hub).id, availability="available")
    return view


@pytest.mark.parametrize("overview", [False, True])
def test_a_page_reads_each_chat_a_few_times(big, overview):
    got = []
    found = reads(lambda: got.append(snapshot.read(big, "app", overview=overview)))
    assert len(got[0].agents) == CHATS and len(got[0].sessions) == TABS
    assert found["meta.json"] <= 4 * CHATS, found
    assert found["agent_memberships.csv"] <= 4 and found["settings.json"] <= 60, found
    assert found["sqlite"] <= 4 and not found["process"], found


def test_sending_messages_reads_no_chats_when_there_is_nothing_to_send(big):
    for run in (lambda: delivery.flush(big, "app"), lambda: delivery.retry(big)):
        found = reads(run)
        assert found["meta.json"] <= 4 * SEATS and not found["process"], found


def test_a_window_asks_only_about_its_own_agent(big):
    answers = []
    found = reads(lambda: answers.append(mirrors.member(big, "cc-00000001", "app")))
    assert answers == [True] and found["meta.json"] <= 4, found


def test_one_reading_gives_each_agent_the_projects_a_write_would_check(tmp_path):
    def chat(filed, folder, **meta):
        path = tmp_path / "projects" / filed / "chats" / folder
        path.mkdir(parents=True)
        (path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    chat("app", "cc-00000001", agent_id="cc-00000001", project="app")
    chat("site", "copy", agent_id="cc-00000001", project="site")          # its own folder wins
    chat("app", "renamed", agent_id="cc-00000002", project="app")         # no folder of its own
    chat("site", "renamed-2", agent_id="cc-00000002", project="site")
    chat("app", "cc-00000003", agent_id="cc-00000003", project="app")     # the same id in two projects
    chat("site", "cc-00000003", agent_id="cc-00000003", project="site")
    chat("app", "cc-00000004")                                            # nothing but the folder's name
    chat("app", "cc-00000005", agent_id="cc-00000005", project="")
    chat("app", "cc-00000006")                                            # whose, it does not say: every chat is asked
    chat("site", "copy-6", agent_id="cc-00000006", project="site")
    chat("app", "broken", agent_id=["cc-00000001"], project="app")
    view = create_app(data_root=tmp_path, watch=False, run_monitor=False).state.store
    once = access.OneReading(view)
    got = {}
    for i in range(1, 8):
        agent = f"cc-{i:08x}"
        checked = memberships.agent_view(view, agent, for_write=True)
        got[i] = access.projects_of(once, agent)
        assert list(got[i]) == list(checked.members if checked else ()), agent
    assert list(got[1]) == ["app"] and set(got[2]) == set(got[3]) == {"app", "site"} and list(got[4]) == ["app"]
    assert set(got[6]) == {"app", "site"}
