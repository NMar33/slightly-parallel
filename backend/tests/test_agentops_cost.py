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

from backend import app_settings, memberships, termlib
from backend.agent_roles import SETTING
from backend.agentops import access, commands, contract as c, delivery, mirrors, restore_active, snapshot, spawn_terminal, store as journal_store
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


def calls(run):
    """How often ``run`` gives the interpreter away, as Python sees it: ``stat`` too, which no audit event names.
    What a library does inside one call (SQLite, a buffered read) is one call. Threads begun by ``run`` count too,
    but for the search for the CLIs: nobody waits for it, and how far it gets in the meantime is chance.
    ``reads`` above counts files by name instead. One counter for both comes with tests/work_count.py."""
    found = Counter()

    def seen(_frame, event, function):
        # At its end, answered or failed: DuckDB does not tell of a call's beginning.
        if (event in ("c_return", "c_exception") and function.__name__ not in ONLY_TEXT
                and threading.current_thread().name != "sp-agentops-clis"):
            module = getattr(function, "__module__", None) or type(function.__self__).__module__
            if module in AWAY or "_psutil_" in module or function is time.sleep:
                found[function.__name__] += 1

    threading.setprofile(seen)
    sys.setprofile(seen)
    try:
        run()
    finally:
        sys.setprofile(None)
        threading.setprofile(None)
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


def test_the_journal_is_not_locked_while_files_are_read(big, monkeypatch):
    """Every command waits for that lock, and one page for another."""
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
    snapshot.read(big, "app")
    assert inside and not any(inside)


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
