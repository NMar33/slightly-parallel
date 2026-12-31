"""A kept answer must never outlive its file."""
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import app_settings, file_safety
from backend.agent_roles import SETTING
from backend.agentops import commands, contract as c, mode, runtime, snapshot
from backend.agentops.store import Store
from backend.server import create_app
from tests.test_agentops_commands import page  # noqa: F401
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401


def settle(path):
    """As if written a while ago, by the disk's clock."""
    at = time.time() - 60
    os.utime(path, (at, at))


@pytest.fixture
def windows_stamps(monkeypatch):
    """Windows has no time of the last change: its ctime is when the file was made. Linux
    and macOS would give a rewritten file away by it, and hide a rule that is missing."""
    real = file_safety.file_stamp
    monkeypatch.setattr(file_safety, "file_stamp", lambda path, **_: (*real(path), 0))


def test_a_file_is_opened_again_only_when_it_changed(tmp_path):
    path, opened = tmp_path / "Vega", []

    def read():
        return file_safety.read_changed(path, "text", lambda: (opened.append(1), path.read_text(encoding="utf-8"))[1])

    path.write_text("one", encoding="utf-8")
    settle(path)
    assert [read(), read(), len(opened)] == ["one", "one", 1]
    path.write_text("two", encoding="utf-8")  # The same size.
    assert read() == "two"
    path.unlink()
    with pytest.raises(FileNotFoundError):
        read()


def test_a_file_written_a_moment_ago_is_read_every_time(tmp_path, windows_stamps):
    """Two writes within one tick of the clock leave one stamp."""
    path = tmp_path / "Vega"
    path.write_text("one", encoding="utf-8")
    first = path.stat()
    assert file_safety.read_changed(path, "text", lambda: path.read_text(encoding="utf-8")) == "one"
    with open(path, "r+", encoding="utf-8") as file:
        file.write("two")
    os.utime(path, ns=(first.st_atime_ns, first.st_mtime_ns))
    assert file_safety.read_changed(path, "text", lambda: path.read_text(encoding="utf-8")) == "two"


def test_a_slow_read_does_not_make_the_file_old(tmp_path, windows_stamps, monkeypatch):
    """The file changes while it is being read, within the tick it was written in."""
    path = tmp_path / "Vega"
    path.write_text("one", encoding="utf-8")
    first, now = path.stat(), time.time()
    monkeypatch.setattr(file_safety.time, "time", lambda: now)

    def slow():
        nonlocal now
        text = path.read_text(encoding="utf-8")
        path.write_text("two", encoding="utf-8")
        os.utime(path, ns=(first.st_atime_ns, first.st_mtime_ns))
        now += 10
        return text

    assert file_safety.read_changed(path, "text", slow) == "one"
    assert file_safety.read_changed(path, "text", lambda: path.read_text(encoding="utf-8")) == "two"


def test_a_failed_read_is_not_kept(tmp_path):
    path = tmp_path / "Vega"
    path.write_text("one", encoding="utf-8")
    settle(path)
    with pytest.raises(ZeroDivisionError):
        file_safety.read_changed(path, "text", lambda: 1 // 0)
    assert file_safety.read_changed(path, "text", lambda: "read") == "read"


def test_the_shown_mode_follows_the_setting(tmp_path):
    assert not mode.shown(tmp_path)
    for on in (True, False, True):
        app_settings.save(tmp_path, {SETTING: on})
        assert mode.shown(tmp_path) is on
        settle(tmp_path / app_settings.SETTINGS_FILENAME)
        assert mode.shown(tmp_path) is on and mode.shown(tmp_path) is on


def test_a_lease_is_seen_as_soon_as_it_is_taken(tmp_path):
    """An unfinished effect must not look finished to a reader."""
    folder = tmp_path / "agentops"
    with Store.open(tmp_path, "operator", write=True) as store:
        store.add(c.Team, "create", projects=["app"], name="Vega")
    cursor = 1
    settle(folder / "agentops.sqlite")
    for n in range(3):
        leases = {}
        runtime.uncertainty(folder, cursor, leases)
        assert len(leases) == n
        with sqlite3.connect(folder / "agentops.sqlite") as db:
            assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            db.execute("INSERT INTO leases VALUES(?,?,?,?,?)", (f"lease{n}", "Vega", "launch", "operator", "2030-01-01T00:00:00Z"))
        db.close()
    (folder / "agentops.sqlite").unlink()
    assert runtime.uncertainty(folder, cursor) == cursor


@pytest.fixture
def member(tmp_path):
    """Vega has a seat, and the page has shown her."""
    path = tmp_path / "projects" / "app" / "chats" / "cc-00000001" / "meta.json"
    path.parent.mkdir(parents=True)

    def write(**fields):
        """In place: no new file, no new number. The size is the same for each value here."""
        text = json.dumps({"agent_id": "cc-00000001", "project": "app", "session_ref": "Sol", "model": "aaa", **fields})
        with open(path, "r+" if path.exists() else "w", encoding="utf-8") as file:
            file.write(text)
        return path

    write()
    app_settings.save(tmp_path, {SETTING: True})
    view = create_app(data_root=tmp_path, watch=False, run_monitor=False).state.store
    with Store.open(tmp_path, "operator", view, write=True) as store:
        team = store.add(c.Team, "create", projects=["app"], name="Atlas")
        hub = store.add(c.Hub, "hub", team_id=team.id, name="Head", purpose="coordinate")
        store.add(c.Participation, "join", agent_id="cc-00000001", session_ref="Sol", joined_at=c.timestamp(),
                  hub_id=hub.id, availability="available")
    links = {"t1": {"agent_id": "cc-00000001"}}

    def shown(monkeypatch):
        monkeypatch.setattr(snapshot.termlib, "agent_links", lambda *a, **k: links)
        return snapshot.read(view, "app").sessions[0].model

    return view, write, shown


@pytest.mark.parametrize("tick_s", [0, 2])
def test_the_next_page_shows_a_file_rewritten_with_the_same_size(member, monkeypatch, windows_stamps, tick_s):
    """Right after an answer, and by a disk whose clock moves once in two seconds."""
    _, write, shown = member

    def tick(path):
        if tick_s:
            at = time.time() // tick_s * tick_s
            os.utime(path, (at, at))

    tick(write())
    for model in ("bbb", "ccc", "ddd", "eee"):
        shown(monkeypatch)
        tick(write(model=model))
        assert shown(monkeypatch) == model


def test_a_command_reads_the_file_whatever_the_page_keeps(member, monkeypatch):
    """No disk does this: the file changes and its whole stamp stays. Even so rights go by the file."""
    view, write, shown = member
    path = write()
    settle(path)
    assert shown(monkeypatch) == "aaa"
    kept = file_safety.file_stamp
    stamp = kept(path, include_ctime=True)
    write(helper=True, model="bbb")
    monkeypatch.setattr(file_safety, "file_stamp", lambda p, **k: stamp if p == path else kept(p, **k))
    assert shown(monkeypatch) == "aaa"
    with pytest.raises(HTTPException) as refused:
        commands.run(view, "operator", "ops_graph", {"project": "app", "request_id": "Nova", "name": "Nova", "changes": [
            {"op": "hub", "key": "lead", "purpose": "coordinate", "name": "Lead"},
            {"op": "join", "hub_id": "lead", "to": "cc-00000001"}]})
    assert refused.value.status_code in (403, 409)


@pytest.fixture
def asked(page, world, monkeypatch):  # noqa: F811
    """The operator's page asks for the project. ``made`` counts the answers that were put together."""
    made, links, real = [], {"t1": {"agent_id": ATLAS}}, snapshot.read
    monkeypatch.setattr(snapshot.termlib, "agent_links", lambda *a, **k: links)
    monkeypatch.setattr(snapshot.spawn_terminal, "clis", lambda: ["codex"])
    monkeypatch.setattr(snapshot.time, "time", lambda: 9e8)
    monkeypatch.setattr(snapshot, "read", lambda *a, **k: (made.append(1), real(*a, **k))[1])
    app_settings.save(world.data_root, {SETTING: True})

    def ask(tag=None, **body):
        return page.post("/api/agentops/ops_read", json={"project": "app", **body},
                         headers={"If-None-Match": tag} if tag else {})

    return SimpleNamespace(ask=ask, made=made, links=links, page=page, root=world.data_root)


def command(client, key, op="ops_graph", **body):
    answer = client.post("/api/agentops/" + op, json={"project": "app", "request_id": key, **body})
    assert answer.is_success, answer.text
    return answer.json()


def test_a_page_that_has_the_answer_is_told_so_and_nothing_is_made(asked):
    command(asked.page, "Atlas", name="Atlas")
    first = asked.ask()
    tag = first.headers["ETag"]
    assert first.status_code == 200 and tag.startswith('"ao-') and first.json()["team_mode"]
    asked.made.clear()
    same = asked.ask(tag)
    assert (same.status_code, same.content, same.headers["ETag"]) == (304, b"", tag) and not asked.made
    assert asked.ask('"ao-other"').status_code == 200
    assert asked.ask().json() == first.json()


@pytest.mark.parametrize("change", ["journal", "mode", "members", "chats", "terminal", "clis", "time", "server"])
def test_whatever_the_answer_is_made_of_changes_its_tag(asked, monkeypatch, change):
    command(asked.page, "Atlas", name="Atlas")
    tag = asked.ask().headers["ETag"]
    assert asked.ask(tag).status_code == 304
    if change == "journal":
        command(asked.page, "Nova", name="Nova")
    elif change == "mode":
        app_settings.save(asked.root, {SETTING: False})
    elif change == "members":
        snapshot.memberships.ledger(asked.root).write_text("id,at,agent_id,op,project,value,actor\n", encoding="utf-8")
    elif change == "chats":
        path = asked.root / "projects" / "app" / "chats" / ATLAS / "meta.json"
        path.write_text(path.read_text(encoding="utf-8").replace('"name": "Atlas"', '"name": "Sol"'), encoding="utf-8")
        asked.page.app.state.store.rebuild()
    elif change == "terminal":
        asked.links["t1"] = {"agent_id": NOVA}
    elif change == "clis":
        monkeypatch.setattr(snapshot.spawn_terminal, "clis", lambda: [])
    elif change == "time":
        monkeypatch.setattr(snapshot.time, "time", lambda: 9e8 + snapshot.TAG_LIVES_S)
    else:
        monkeypatch.setattr(snapshot, "RUN", "Vega")
    after = asked.ask(tag)
    assert after.status_code == 200 and after.headers["ETag"] != tag
    if change == "chats":
        assert "Sol" in {agent["name"] for agent in after.json()["agents"]}


@pytest.mark.parametrize("told", [{"session_ref": "Other"}, {"helper": True}, {"project": "site"}, None])
def test_a_members_file_changes_the_tag_before_the_list_is_rebuilt(asked, told):
    """The answer reads the members of teams from their files, so the tag must as well."""
    command(asked.page, "Atlas", name="Atlas", changes=[
        {"op": "hub", "key": "Vega", "name": "Vega", "purpose": "work"}, {"op": "join", "hub_id": "Vega", "to": ATLAS}])

    def active(answer):
        return any(a["agent_id"] == ATLAS and a["active_member"] for a in answer.json()["agents"])

    first = asked.ask()
    tag = first.headers["ETag"]
    assert active(first) and asked.ask(tag).status_code == 304
    path = asked.root / "projects" / "app" / "chats" / ATLAS / "meta.json"
    if told is None:
        path.unlink()
    else:
        path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | told), encoding="utf-8")
    after = asked.ask(tag)
    assert after.status_code == 200 and after.headers.get("ETag") != tag and not active(after)


def test_a_change_while_the_answer_is_made_is_not_taken_for_seen(asked, monkeypatch):
    command(asked.page, "Atlas", name="Atlas")
    real = snapshot.read

    def late(*args, **kwargs):
        answer = real(*args, **kwargs)
        monkeypatch.setattr(snapshot, "read", real)
        command(asked.page, "Nova", name="Nova")
        return answer

    monkeypatch.setattr(snapshot, "read", late)
    first = asked.ask()
    names = [o["name"] for o in asked.ask(first.headers["ETag"]).json()["objects"] if o["type"] == "Team"]
    assert sorted(names) == ["Atlas", "Nova"]


def test_an_answer_that_is_looked_up_each_time_has_no_tag(asked, monkeypatch):
    command(asked.page, "Atlas", name="Atlas")
    tag = asked.ask().headers["ETag"]
    for body in ({"overview": True}, {"terminal_id": "t1"}, {"finish_terminal_id": "t1"}):
        answer = asked.ask(tag, **body)
        assert answer.status_code == 200 and "ETag" not in answer.headers
    # The tag is no way around the access check.
    asked.page.cookies.clear()
    assert asked.ask(tag).status_code == 403


def test_a_launch_that_waits_for_its_terminal_has_no_tag(asked, monkeypatch):
    """Whether its terminal still stands is seen in no file."""
    from backend.agentops import spawn_reconcile

    team = command(asked.page, "Atlas", name="Atlas", changes=[
        {"op": "hub", "key": "Vega", "name": "Vega", "purpose": "work"}])
    with Store.open(asked.root, "operator", write=True) as store:
        launch = store.add(c.Launch, "launch", request_id="Vega", team_id=team["team_id"], project="app", initiator="operator")
        store.add(c.Item, "item", launch_id=launch.id, hub_id=team["ids"]["Vega"], name="Vega", key="Vega", parameters={},
                  coordinator_id="operator", mode="new", start="wait", stage="failed")
    assert "ETag" in asked.ask().headers
    monkeypatch.setattr(spawn_reconcile, "candidate", lambda item: item.name == "Vega")
    settle(asked.root / "agentops" / "commands.csv")
    asked.ask()                                         # The file's stamp is new: this one reads it again.
    assert "ETag" not in asked.ask().headers


def test_a_journal_another_process_wrote_is_read_before_it_gets_a_tag(asked):
    command(asked.page, "Atlas", name="Atlas")
    tag = asked.ask().headers["ETag"]
    os.utime(asked.root / "agentops" / "commands.csv", (8e8, 8e8))
    answer = asked.ask(tag)
    assert answer.status_code == 200 and "ETag" not in answer.headers
    assert asked.ask().headers["ETag"] != tag
