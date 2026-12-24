"""A kept answer must never outlive its file."""
import json
import os
import sqlite3
import time

import pytest
from fastapi import HTTPException

from backend import app_settings, file_safety
from backend.agent_roles import SETTING
from backend.agentops import commands, contract as c, mode, runtime, snapshot
from backend.agentops.store import Store
from backend.server import create_app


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
