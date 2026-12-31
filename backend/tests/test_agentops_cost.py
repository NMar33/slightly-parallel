"""Team mode on a big project: what one answer reads must not grow with chats times chats.

The operator had 353 chats. Every participant was looked up through all of them, a page took
minutes, and terminals lost their connection. Reads are counted, not seconds: a count is the
same on every machine."""
import json
import logging
import os
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi import HTTPException

from backend import app_settings, file_safety, memberships, termlib
from backend.agent_roles import SETTING
from backend.agentops import access, commands, contract as c, delivery, mirrors, restore_active, snapshot, spawn_terminal, store as journal_store
from backend.agentops.store import Store
from backend.server import create_app
from tests.work_count import counted

CHATS, TABS, SEATS = 350, 60, 6


def reads(run):
    """The names of the files a call opened, and how many databases and programs. What was not done is not in it:
    a call that did nothing gives an empty Counter."""
    work = counted(run)
    found = Counter(Path(path).name for path in work.paths("open"))
    found.update(sqlite=len(work.paths("sqlite")), process=work.starts())
    return +found


def test_a_call_that_does_nothing_reads_nothing():
    found = reads(lambda: None)
    assert not found and found["sqlite"] == 0


def world(root, chats, tabs, team):
    for i in range(chats):
        folder = root / "projects" / "app" / "chats" / f"cc-{i:08x}"
        folder.mkdir(parents=True)
        (folder / "meta.json").write_text(json.dumps({
            "agent_id": folder.name, "project": "app", "session_ref": f"s{i}", "agent_name": f"Vega {i}",
            "tool": "claude-code", "terminal": f"t{i:08x}" if i < tabs else ""}), encoding="utf-8")
    (root / "projects" / "app" / "goals.csv").write_text("id,goal_text\n", encoding="utf-8")
    (root / "terminal").mkdir()
    (root / "terminal" / "sessions.json").write_text(json.dumps({"sessions": [
        {"id": f"t{i:08x}", "agent_id": f"cc-{i:08x}", "backend": "plain", "project": "app", "cwd": str(root),
         "kind": "resume", "label": str(i)} for i in range(tabs)]}), encoding="utf-8")
    app_settings.save(root, {SETTING: True, "terminal.enabled": True})
    view = create_app(data_root=root, watch=False, run_monitor=False).state.store
    if team:
        with Store.open(root, "operator", view, write=True) as store:
            team = store.add(c.Team, "create", projects=["app"], name="Vega")
            head = store.add(c.Hub, "hub", team_id=team.id, name="Head", purpose="coordinate")
            hub = store.add(c.Hub, "hub", team_id=team.id, name="Work", purpose="work", manager_id=head.id)
            for i in range(SEATS):
                store.add(c.Participation, "join", agent_id=f"cc-{i:08x}", session_ref=f"s{i}", joined_at=c.timestamp(),
                          hub_id=(head if i == 0 else hub).id, availability="available")
    return view


@pytest.fixture(scope="module", params=["no team", "team"])
def big(request, tmp_path_factory):
    """The mode alone was enough: the operator had not made a team."""
    return world(tmp_path_factory.mktemp("big"), CHATS, TABS, request.param == "team")


@pytest.mark.parametrize("overview", [False, True])
def test_a_page_reads_the_files_of_team_members_only(big, overview):
    got = []
    snapshot.read(big, "app")  # The first look at the terminals reads every chat once for the whole server.
    found = reads(lambda: got.append(snapshot.read(big, "app", overview=overview)))
    assert len(got[0].agents) == CHATS and len(got[0].sessions) == TABS
    assert found["meta.json"] <= SEATS and sum(found.values()) <= 20 + 2 * SEATS, found
    assert found["sqlite"] <= 4 and not found["process"], found


def test_sending_messages_reads_no_chats_when_there_is_nothing_to_send(big):
    for run in (lambda: delivery.flush(big, "app"), lambda: delivery.retry(big)):
        found = reads(run)
        assert found["meta.json"] <= 4 * SEATS and not found["process"], found


def test_a_window_asks_only_about_its_own_agent(big):
    answers = []
    found = reads(lambda: answers.append(mirrors.member(big, "cc-00000001", "app")))
    assert answers == [True] and found["meta.json"] <= 4, found


@pytest.mark.parametrize("members", ["", "unlisted", "listed"])
def test_one_reading_binds_each_agent_as_its_files_do(tmp_path, members):
    def chat(filed, folder, **meta):
        path = tmp_path / "projects" / filed / "chats" / folder
        path.mkdir(parents=True)
        (path / "meta.json").write_text(json.dumps({"session_ref": "Sol", **meta}), encoding="utf-8")

    chat("app", "cc-00000001", agent_id="cc-00000001", project="app")
    chat("site", "copy", agent_id="cc-00000001", project="site")          # its own folder wins
    chat("app", "renamed", agent_id="cc-00000002", project="app")         # no folder of its own
    chat("site", "renamed-2", agent_id="cc-00000002", project="site")
    chat("app", "cc-00000003", agent_id="cc-00000003", project="app")     # the same id in two projects
    chat("site", "cc-00000003", agent_id="cc-00000003", project="site")
    chat("app", "cc-00000004")                                            # nothing but the folder's name
    chat("app", "cc-00000005", agent_id="cc-00000005", project="")
    chat("app", "cc-00000006")                                            # whose, it does not say
    chat("site", "copy-6", agent_id="cc-00000006", project="site")
    chat("app", "cc-00000007", agent_id="cc-00000007", project="app", helper=True)
    chat("app", "cc-00000008", agent_id="cc-00000008", project="app", session_ref="")
    chat("app", "cc-00000009", agent_id="cc-00000001", project="app")     # the first folder is another's
    chat("site", "cc-00000009", agent_id="cc-00000009", project="site")
    chat("app", "broken", agent_id=["cc-00000001"], project="app")
    chat("app", "Vega 1", agent_id="Vega 1", project="app")               # no id of ours
    view = create_app(data_root=tmp_path, watch=False, run_monitor=False).state.store
    chat(".trash", "cc-0000000a", agent_id="cc-0000000a", project="app")
    chat("app", "cc-0000000b", agent_id="cc-0000000b", project=" app ")
    chat("app", "cc-0000000c", agent_id="cc-0000000c", project="app")     # filed in one project, says another
    chat("site", "cc-0000000d", agent_id="cc-0000000d", project="app")
    once, bound = access.OneReading(view), set()
    if members:  # A team's members are read from their files, with the same answer.
        once.exact = frozenset(f"cc-{i:08x}" for i in range(1, 15))
    if members != "unlisted":  # The last ones are not in the server's list yet.
        view.rebuild()
    assert not access.member(view, "Vega 1", "app") and not access.member(once, "Vega 1", "app")
    for i in range(1, 15):
        agent = f"cc-{i:08x}"
        for project in ("app", "site"):
            disk, memory = access.member_binding(view, agent, project), access.member_binding(once, agent, project)
            assert bool(disk) == bool(memory), (agent, project)
            if disk and memory:
                bound.add((i, project))
                assert list(disk[1]) == list(memory[1]) and disk[0]["session_ref"] == memory[0]["session_ref"]
    assert bound >= {(1, "app"), (3, "app"), (3, "site"), (5, "app"), (12, "app"), (13, "app")}


def test_team_members_are_read_from_their_files(big):
    """What the page says about them decides what the operator may press."""
    seen = access.OneReading(big)
    with Store.open(big.data_root, "operator", big) as store:
        seats = {p.agent_id for p in store.all(c.Participation)}
    seen.exact = frozenset(seats)
    for agent in seats:
        (big.data_root / "projects/app/chats" / agent / "meta.json").touch()
    found = reads(lambda: [access.member(seen, f"cc-{i:08x}", "app") for i in range(CHATS)])
    assert found["meta.json"] == len(seats) and found["agent_memberships.csv"] == 1


def test_a_stale_list_shows_the_old_chat_and_a_command_reads_the_new_one(tmp_path):
    path = tmp_path / "projects" / "app" / "chats" / "cc-00000001" / "meta.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"agent_id": "cc-00000001", "project": "app", "session_ref": "Sol"}), encoding="utf-8")
    app_settings.save(tmp_path, {SETTING: True})
    view = create_app(data_root=tmp_path, watch=False, run_monitor=False).state.store

    def join(key):
        return commands.run(view, "operator", "ops_graph", {
            "project": "app", "request_id": key, "name": "Vega", "changes": [
                {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Lead"},
                {"op": "join", "hub_id": "lead", "to": "cc-00000001"}]})

    path.write_text(json.dumps({"agent_id": "cc-00000001", "project": "app", "session_ref": "Sol", "helper": True}),
                    encoding="utf-8")
    assert [a.agent_id for a in snapshot.read(view, "app").agents] == ["cc-00000001"]
    with pytest.raises(HTTPException) as refused:
        join("stale")
    assert refused.value.status_code in (403, 409)
    path.write_text(json.dumps({"agent_id": "cc-00000001", "project": "app", "session_ref": "Sol"}), encoding="utf-8")
    assert join("true")["team_id"]


def beside_a_busy_thread(*run):
    """Seconds until all of them end, begun together while another request computes."""
    stop, took, usual = threading.Event(), [], sys.getswitchinterval()
    sys.setswitchinterval(0.0156)  # Windows waits as long as this. The other systems show it here too.

    def busy():
        x = 0
        while not stop.is_set():
            for i in range(20_000):
                x += i * i

    def timed(one):
        began = time.perf_counter()
        one()
        took.append(time.perf_counter() - began)

    others = [threading.Thread(target=timed, args=(one,)) for one in run]
    threading.Thread(target=busy, daemon=True).start()
    try:
        for thread in others:
            thread.start()
        for thread in others:
            thread.join(60)
    finally:
        stop.set()
        sys.setswitchinterval(usual)
    assert len(took) == len(run)
    return max(took)


#: Python's own ways to the disk, the views and other programs, and a sleep: each call gives the interpreter away. psutil's modules
#: count as well, whatever the system calls them. Not what only works on a path's text.
AWAY = {"posix", "nt", "_io", "_sqlite3", "sqlite3", "fcntl", "msvcrt", "_winapi", "_posixsubprocess", "select",
        "duckdb", "_duckdb"}
ONLY_TEXT = {"fspath", "getpid", "_path_normpath", "_path_splitroot", "_path_splitroot_ex"}


@contextmanager
def counting():
    """How often the code inside gives the interpreter away, as Python sees it: ``stat`` too, which no audit event names.
    What a library does inside one call (SQLite, a buffered read) is one call. Threads it begins count too,
    but for the search for the CLIs: nobody waits for it, and how far it gets in the meantime is chance.
    ``reads`` above counts files by name instead."""
    found = Counter()

    def seen(_frame, event, function):
        # At its end, answered or failed: DuckDB does not tell of a call's beginning.
        if (event in ("c_return", "c_exception") and function.__name__ not in ONLY_TEXT
                and threading.current_thread() is not spawn_terminal._found.searching):
            module = getattr(function, "__module__", None) or type(function.__self__).__module__
            if module in AWAY or "_psutil_" in module or function is time.sleep:
                found[function.__name__] += 1

    threading.setprofile(seen)
    sys.setprofile(seen)
    try:
        yield found
    finally:
        sys.setprofile(None)
        threading.setprofile(None)


def calls(run):
    with counting() as found:
        run()
    return found


def settled(view, recent):
    """The first ``recent`` chats wrote five seconds ago, nobody else today, and the server has seen it."""
    root, now = view.data_root, time.time()
    for path in [root, *root.rglob("*")]:
        os.utime(path, (now - 60, now - 60))
    for i, meta in enumerate(sorted(root.glob("projects/app/chats/*/meta.json"))):
        at = now - (5 if i < recent else 86400)
        os.utime(meta, (at, at))
    termlib.agent_links(root, fresh=True)


def look_again(monkeypatch):
    """What is known of the terminals lives three seconds, and of the CLIs a minute. They have passed: the
    minute ended inside a counted page once in sixty runs, and on Windows that page made 3939 calls."""
    monkeypatch.setattr(spawn_terminal._found, "at", float("-inf"))
    for name in ("_link_cache", "_link_recent_cache"):
        root, at, links = getattr(termlib, name)
        monkeypatch.setattr(termlib, name, (root, at - 5, links))


def price(view, recent, monkeypatch):
    """The calls of a page: with the terminals known, and when it is the one to look at them again."""
    def page():
        snapshot.read(view, "app", overview=True)

    settled(view, recent)
    page()
    known = calls(page)
    look_again(monkeypatch)
    page()                   # The first look by recency may still list what has just been made.
    look_again(monkeypatch)
    return known, calls(page)


@pytest.mark.parametrize("recent", [TABS, CHATS], ids=["the open tabs wrote", "every chat wrote"])
@pytest.mark.parametrize("team", [False, True], ids=["no team", "team"])
def test_the_price_of_a_page(tmp_path, monkeypatch, record_property, team, recent):
    """The promise to the operator: a page does not stand still while the server is busy. On 23 December it did,
    and the cause was this number. It is the same on every machine, so ten more calls are red at once.
    Raise it only with a reason, and with a measurement on a busy server.

    A chat that wrote lately is looked at once more, whoever has a tab: one call for each, and no second.
    Its own data folder: in ``big`` another test may have left a journal, and a page reads it."""
    _, again = price(world(tmp_path, CHATS, TABS, team), recent, monkeypatch)
    record_property("calls", sum(again.values()))
    assert sum(again.values()) <= (104 if team else 78) + recent - TABS, again


@pytest.mark.parametrize("everybody", [False, True], ids=["the open tabs wrote", "every chat wrote"])
@pytest.mark.parametrize("team", [False, True], ids=["no team", "team"])
def test_the_price_of_a_page_does_not_grow_with_the_chats(tmp_path, monkeypatch, team, everybody):
    """Beside the one look at each chat that wrote lately, 350 chats cost what 35 do."""
    prices = []
    for chats in (35, 350):
        wrote = chats if everybody else 30
        known, again = price(world(tmp_path / str(chats), chats, 30, team), wrote, monkeypatch)
        again["stat"] -= wrote
        prices.append((known, again))
    assert prices[0] == prices[1]


def test_the_price_of_a_search_for_the_clis(tmp_path, monkeypatch):
    """The page does not wait for it (test_a_page_never_searches_the_path_itself, with its once a minute), but it is
    paid: at most a look or two at each spelling of each CLI in each folder of PATH. It opens no file."""
    folders = [tmp_path / f"bin{i}" for i in range(20)]
    for folder in folders:
        folder.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, folders)))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    search = spawn_terminal.Found()
    opened = reads(lambda: None)
    found = calls(lambda: opened.update(reads(search.search)))
    spellings = 5 if os.name == "nt" else 1  # As written, and with each extension.
    assert search.clis == () and not opened
    assert 20 * len(termlib.TOOL_EXECUTABLE) <= sum(found.values()) <= 2 * 21 * spellings * len(termlib.TOOL_EXECUTABLE), found


#: Two pages are 2 x N calls (N: test_the_price_of_a_page), and each waits one turn of the busy thread. A turn is
#: 15.6 ms on Windows, by its clock, and the test sets it everywhere: 2 x 96 x 15.6 ms = 3.0 s when both pages look
#: at the terminals. On Windows other processes add to it: a full run took 1.8 to 3.9 s on the same code. So the
#: number of calls is the guard, and there the seconds only tell a page that stands still (9 to 27 s) from one that waits.
#: On Linux with Python 3.13 the first limit is near as well: 3.07, 2.92 and 2.89 s of 4 in the same three runs, at most
#: 2.19 with 3.11, 3.12 and 3.14. A red there with the number of calls unchanged is that edge, not a new fault.
SECONDS = {"the open tabs wrote": 8, "every chat wrote": 12} if os.name == "nt" else {"the open tabs wrote": 4, "every chat wrote": 8}


@pytest.mark.parametrize("recent, seconds", [(TABS, SECONDS["the open tabs wrote"]), (CHATS, SECONDS["every chat wrote"])],
                         ids=list(SECONDS))
def test_two_pages_do_not_wait_for_a_busy_server(big, monkeypatch, record_property, recent, seconds):
    """Every file call gives the interpreter away and waits for it back. Beside a busy
    thread the page took 27 s here and 30 s with the operator, and 0.2 s alone.

    The terminals are looked at again: what is known of them lives three seconds, and
    whether it ran out within the test depended on the machine. That look reads each chat
    that wrote in the last minutes. All of them at once is the worst there can be."""
    for i, meta in enumerate(sorted(big.data_root.glob("projects/app/chats/*/meta.json"))):
        at = time.time() - (5 if i < recent else 86400)
        os.utime(meta, (at, at))
    termlib.agent_links(big.data_root, fresh=True)  # The server has seen the files as they are now.

    def page():
        snapshot.read(big, "app", overview=True)

    page()
    for name in ("_link_cache", "_link_recent_cache"):
        root, at, links = getattr(termlib, name)
        monkeypatch.setattr(termlib, name, (root, at - 60, links))
    waited = beside_a_busy_thread(page, page)
    record_property("waited_s", round(waited, 2))
    print(f"two pages waited {waited:.2f} s of {seconds}")
    assert waited < seconds


def own(view, agent=1):
    return commands.read_own(view, f"cc-{agent:08x}", {"project": "app", "session_id": f"s{agent}"})


def with_registry_only(view):
    with Store.open(view.data_root, "operator", view, write=True) as store:
        store.add(c.ProjectSettings, "settings", project="app", registry=True)
    app_settings.save(view.data_root, {SETTING: False})
    assert not own(view)["team_mode"]


def answers_owed(view):
    with delivery.looking(view) as store:
        yield from delivery.responses(store, "app")


def restored(view):
    rows = [{"id": f"t{i:08x}", "agent_id": f"cc-{i:08x}", "project": "app"} for i in range(TABS)]
    restore_active.annotate(view, rows)
    assert sum(row["active_member"] for row in rows) == SEATS


@pytest.mark.parametrize("read", [lambda view: snapshot.read(view, "app"), own, with_registry_only, restored, delivery.retry,
                                  lambda view: list(answers_owed(view))],
                         ids=["a page", "an agent", "an agent, the mode off", "the list to restore", "the message tick",
                              "the look before a delivery"])
def test_the_journal_is_not_locked_while_files_are_read(tmp_path, monkeypatch, read):
    """Every command waits for that lock, and one page for another. An agent's read opened 871 files of 435 chats
    under it: half a second alone, 15 s beside a rebuild of the tables, and the others got «storage unavailable»."""
    big = world(tmp_path, CHATS, TABS, True)
    locked, inside = [], []
    watched = journal_store.watched

    @contextmanager
    def hold(*args):
        with watched(*args):
            locked.append(True)
            try:
                yield
            finally:
                locked.pop()

    monkeypatch.setattr(journal_store, "watched", hold)
    for name in ("chats_in", "fold_disk"):
        real = getattr(memberships, name)
        monkeypatch.setattr(memberships, name, lambda *a, real=real, **k: (inside.append(bool(locked)), real(*a, **k))[1])
    real_open = file_safety.read_changed
    monkeypatch.setattr(file_safety, "read_changed",
                        lambda path, *a: (inside.append(bool(locked) and "chats" in Path(path).parts), real_open(path, *a))[1])
    read(big)
    assert inside and not any(inside)


def test_the_price_of_an_agents_read_under_the_lock(tmp_path, monkeypatch, record_property):
    """In calls, which are the same on every machine and tell what the lock waits for: 179 here before, and on the
    stand's 500 chats some 17 000 and half a second. The 24 now are the settings, the role cards and the mark the
    journal leaves of its last write: none of them grows with the chats."""
    prices = []
    for chats in (35, CHATS):
        view, under = world(tmp_path / str(chats), chats, 30, True), []
        watched = journal_store.watched

        @contextmanager
        def counted(*args, real=watched, under=under):
            with real(*args), counting() as found:
                yield
            under.append(found)

        own(view)
        with monkeypatch.context() as now:
            now.setattr(journal_store, "watched", counted)
            own(view)
        prices.append(sum(sum(found.values()) for found in under))
    record_property("calls", prices[1])
    assert prices[0] == prices[1] <= 30, prices


def test_an_agent_removed_during_its_read_gets_that_answer_and_no_more(tmp_path, monkeypatch):
    """The files are read before the lock, so one answer may be a moment old. A command asks the disk again."""
    view = world(tmp_path, 8, 0, True)
    ahead = access.OneReading.ahead

    def leaves(self, members):
        ahead(self, members)
        path = tmp_path / "projects/app/chats/cc-00000001/meta.json"
        path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"project": "site"}), encoding="utf-8")

    monkeypatch.setattr(access.OneReading, "ahead", leaves)
    assert own(view)["agents"]
    monkeypatch.setattr(access.OneReading, "ahead", ahead)
    with pytest.raises(HTTPException) as refused:
        commands.run(view, "cc-00000001", "ops_intent", {"project": "app", "session_id": "s1", "request_id": "late",
                                                         "work": "aow_00000001", "purpose": "delta", "role": "critic", "round": 1})
    assert refused.value.detail["code"] == "no_membership"
    with pytest.raises(HTTPException) as refused:
        own(view)
    assert refused.value.detail["code"] == "no_membership"


def test_an_unreadable_chat_is_said_as_before_the_reading_moved(tmp_path, monkeypatch):
    """Under the lock it was «storage unavailable», 503; read ahead of the lock it must not become a server error."""
    view = world(tmp_path, 8, 0, True)

    def refuses(*args, **kwargs):
        raise PermissionError("closed folder")

    monkeypatch.setattr(memberships, "agent_view", refuses)
    with pytest.raises(HTTPException) as refused:
        own(view)
    assert refused.value.status_code == 503 and "storage unavailable" in str(refused.value.detail)


def test_a_member_whose_folder_moved_is_found_where_it_is(tmp_path):
    folder = tmp_path / "projects" / "app" / "chats" / "cc-00000001"
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"agent_id": folder.name, "project": "app", "session_ref": "Sol"}), encoding="utf-8")
    view = create_app(data_root=tmp_path, watch=False, run_monitor=False).state.store
    moved = tmp_path / "projects" / "site" / "chats" / folder.name
    moved.parent.mkdir(parents=True)
    folder.rename(moved)
    (moved / "meta.json").write_text(json.dumps({"agent_id": folder.name, "project": "site", "session_ref": "Sol"}), encoding="utf-8")
    once = access.OneReading(view)
    once.exact = frozenset({folder.name})
    assert access.member(once, folder.name, "site") and not access.member(once, folder.name, "app")


def test_a_seat_taken_after_the_files_were_read_is_read_from_its_file(big):
    once = access.OneReading(big)
    once.ahead(frozenset())
    once.settle(frozenset({"cc-00000001"}))
    found = reads(lambda: access.member(once, "cc-00000001", "app"))
    assert found["meta.json"] == 2 and access.member(once, "cc-00000001", "app")


def cheapest(run, times=5):
    """Processor seconds of the best of several runs. What the program does, it does every
    time; what else happens on a loaded machine falls on one run or another."""
    took = []
    for _ in range(times):
        began = time.thread_time()
        run()
        took.append(time.thread_time() - began)
    return min(took)


def test_the_mode_leaves_the_processor_to_the_other_requests(big):
    """An open page asks every five seconds. It took over half of the one core the
    server has, and the tab list, the messages and the rest slowed with it."""
    snapshot.read(big, "app")
    assert cheapest(lambda: snapshot.read(big, "app", overview=True)) < 0.1

    rows = [{"id": f"t{i:08x}", "agent_id": f"cc-{i:08x}", "project": "app"} for i in range(TABS)]

    def neighbours():
        restore_active.annotate(big, rows)
        delivery.retry(big)

    assert cheapest(neighbours) < 0.1
    found = reads(neighbours)
    assert sum(found.values()) <= 30 + 6 * SEATS, found


def test_whoever_holds_the_journal_long_is_named(tmp_path, monkeypatch, caplog):
    """Others get «storage unavailable» after five seconds, and the log did not say whom they waited for.

    The test's own clock from the first write on: a busy machine held a real one for 2.1 s."""
    now, step = [0.0], [0.01]

    def clock():
        now[0] += step[0]
        return now[0]

    monkeypatch.setattr(journal_store.time, "perf_counter", clock)
    caplog.set_level(logging.WARNING, "sp.agentops")
    with Store.open(tmp_path, "operator", write=True) as store:
        store.add(c.Team, "create", projects=["app"], name="Vega")
    assert not caplog.records
    step[0] = 3.0
    with Store.open(tmp_path, "operator") as store:
        assert store.all(c.Team)
    with pytest.raises(ZeroDivisionError), Store.open(tmp_path, "operator", write=True):
        raise ZeroDivisionError
    with Store.open(tmp_path, "operator", write=True) as store:
        store.add(c.Team, "create", projects=["app"], name="Nova")
    said = [r.getMessage() for r in caplog.records]
    assert len(said) == 3
    assert all("by test_agentops_cost.test_whoever_holds_the_journal_long_is_named," in line for line in said)
    assert "0.0 s of it writing" in said[0] and "3.0 s of it writing" in said[2]
    assert not any(word in line for line in said for word in ("Vega", "Nova", "operator", str(tmp_path)))
