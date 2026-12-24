"""The page's polls read the terminals' chat links by recency; every other caller looks at every chat."""

from types import SimpleNamespace
import json
import os
from pathlib import Path

import pytest

from backend import termlib
from backend.watcher import DebouncedHandler


def _write(root: Path, project: str, agent: str, **meta) -> Path:
    folder = root / "projects" / project / "chats" / agent
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "meta.json"
    path.write_text(json.dumps({"agent_id": agent, **meta}), encoding="utf-8")
    return path


def _age(path: Path, seconds: float) -> None:
    stamp = path.stat()
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns - int(seconds * 1e9)))


class World:
    """Three chats written long ago: one on a live tab, one on a tab that is gone, one with no tab."""

    def __init__(self, root: Path, monkeypatch):
        self.root, self.clock = root, 1000.0
        monkeypatch.setattr(termlib.time, "monotonic", lambda: self.clock)
        for name, value in (("_link_cache", (None, 0.0, {})), ("_link_recent_cache", (None, 0.0, {})),
                            ("_link_meta_cache", (None, {})), ("_link_walks", {}), ("_link_refreshing", {}), ("_link_watchers", {})):
            monkeypatch.setattr(termlib, name, value)
        monkeypatch.setattr(termlib, "tmux_panes", lambda _root: pytest.fail("the panes are given"))
        self.live = _write(root, "ALPHA", "cc-live0001", terminal="t-live", last_active="2026-12-01T10:00:00")
        self.gone = _write(root, "ALPHA", "cc-gone0002", terminal="t-gone", last_active="2026-12-01T10:00:00")
        self.none = _write(root, "BETA", "cc-none0003", last_active="2026-12-01T10:00:00")
        for path in (self.live, self.gone, self.none):
            _age(path, 3600)
        for folder in (root / "projects", root / "projects" / "ALPHA" / "chats", root / "projects" / "BETA" / "chats"):
            _age(folder, 3600)
        self.panes = {"t-live": {"fg": "claude", "activity": 0.0, "dead": False, "pid": "10"}}
        self.looked: list[str] = []
        real = os.stat
        monkeypatch.setattr(termlib.os, "stat", lambda path, *a, **k: self.looked.append(str(path)) or real(path, *a, **k))

    def poll(self, seconds: float = 5.0):
        self.clock += seconds
        self.looked.clear()
        return termlib.agent_links(self.root, panes=self.panes, recent=True)

    def other(self, seconds: float = 5.0, **options):
        self.clock += seconds
        self.looked.clear()
        return termlib.agent_links(self.root, **options)

    def metas_looked(self) -> set[str]:
        return {Path(p).parent.name for p in self.looked if p.endswith("meta.json")}


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _agents(links) -> dict[str, str]:
    return {tid: link["agent_id"] for tid, link in links.items()}


def test_a_poll_looks_only_at_chats_that_can_have_changed_what_it_shows(world):
    first = world.poll()
    assert world.metas_looked() == {"cc-live0001", "cc-gone0002", "cc-none0003"}  # the first read is complete

    second = world.poll()

    assert world.metas_looked() == {"cc-live0001"}  # the chat on the live tab; the old ones are as last seen
    assert _agents(second) == _agents(first) == {"t-live": "cc-live0001", "t-gone": "cc-gone0002"}
    assert second == world.other(panes=world.panes, fresh=True)


def test_a_change_on_a_live_tab_is_seen_by_the_next_poll(world):
    world.poll()
    _write(world.root, "ALPHA", "cc-live0001", terminal="t-live", last_active="2026-12-06T10:00:00")
    _age(world.live, 3600)  # even with an old time on the file

    assert world.poll()["t-live"]["last_active"] == "2026-12-06T10:00:00"


def test_a_recently_changed_chat_is_looked_at_on_every_poll(world):
    _write(world.root, "BETA", "cc-none0003", last_active="2026-12-06T10:00:00")  # written now
    world.poll()
    world.poll()
    assert "cc-none0003" in world.metas_looked()
    _write(world.root, "BETA", "cc-none0003", terminal="t-new", last_active="2026-12-06T10:01:00")

    assert _agents(world.poll())["t-new"] == "cc-none0003"


def test_an_old_chat_changed_without_notice_is_seen_within_the_cold_limit_and_at_once_by_other_callers(world):
    world.poll()
    _write(world.root, "BETA", "cc-none0003", terminal="t-new")
    _age(world.none, 3600)

    assert "t-new" not in world.poll(5)                       # a poll inside the limit shows the last look
    assert _agents(world.other())["t-new"] == "cc-none0003"   # typing checks, limits, opening: every chat, as before
    world.clock += termlib.LINK_COLD_S
    assert _agents(world.poll(0))["t-new"] == "cc-none0003"


def test_the_cold_limit_alone_brings_the_change_to_the_polls(world):
    world.poll()
    _write(world.root, "BETA", "cc-none0003", terminal="t-new")
    _age(world.none, 3600)
    seen_at = None
    for step in range(1, 12):
        if "t-new" in world.poll(3):
            seen_at = step * 3
            break

    assert seen_at is not None and seen_at <= termlib.LINK_COLD_S + 3


def test_the_watcher_makes_an_old_chat_looked_at_by_the_next_poll(world):
    world.poll()
    _write(world.root, "BETA", "cc-none0003", terminal="t-new")
    _age(world.none, 3600)
    event = type("Event", (), {"src_path": str(world.none) + ".tmp", "dest_path": str(world.none),
                               "event_type": "moved", "is_directory": False})()

    DebouncedHandler._chat_meta_changed(SimpleNamespace(_root=world.root), event)   # the watcher of this data folder

    assert _agents(world.poll())["t-new"] == "cc-none0003"
    assert world.metas_looked() == {"cc-live0001", "cc-none0003"}


def test_a_changed_file_the_reads_do_not_know_makes_the_poll_look_at_everything(world):
    world.poll()
    _write(world.root, "BETA", "cc-none0003", terminal="t-new")
    _age(world.none, 3600)

    termlib.link_file_changed("/another/spelling/projects/BETA/chats/cc-none0003/meta.json")

    assert _agents(world.poll())["t-new"] == "cc-none0003"
    assert world.metas_looked() == {"cc-live0001", "cc-gone0002", "cc-none0003"}


def test_a_new_and_a_removed_chat_are_seen_by_the_next_poll(world):
    world.poll()
    fresh = _write(world.root, "ALPHA", "cc-new00004", terminal="t-new")
    world.gone.unlink()
    world.gone.parent.rmdir()

    links = world.poll()

    assert _agents(links) == {"t-live": "cc-live0001", "t-new": "cc-new00004"}
    assert str(fresh) in termlib._link_meta_cache[1] and str(world.gone) not in termlib._link_meta_cache[1]


def test_a_folder_listed_just_after_it_changed_is_listed_again(world):
    """A coarse file clock: a chat added in the same tick leaves the folder's time as it was."""
    chats = world.root / "projects" / "ALPHA" / "chats"
    _write(world.root, "ALPHA", "cc-early005", terminal="t-early")   # the folder changed now
    world.poll()
    stamp = chats.stat()
    _write(world.root, "ALPHA", "cc-new00004", terminal="t-new")
    os.utime(chats, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert chats.stat().st_mtime_ns == stamp.st_mtime_ns

    assert _agents(world.poll())["t-new"] == "cc-new00004"


def test_an_agent_on_a_tab_with_no_chat_makes_the_next_poll_look_at_every_chat_once(world):
    world.poll()
    world.panes["t-bare"] = {"fg": "claude", "activity": 0.0, "dead": False, "pid": "11"}
    _write(world.root, "BETA", "cc-none0003", terminal="t-bare")   # an old chat resumed by hand
    _age(world.none, 3600)

    termlib.note_agent_tabs(world.root, world.panes, world.poll())
    assert _agents(world.poll())["t-bare"] == "cc-none0003"
    assert world.metas_looked() == {"cc-live0001", "cc-gone0002", "cc-none0003"}

    world.panes["t-never"] = {"fg": "claude", "activity": 0.0, "dead": False, "pid": "12"}   # an agent no chat records
    termlib.note_agent_tabs(world.root, world.panes, world.poll())
    world.poll()
    termlib.note_agent_tabs(world.root, world.panes, world.poll())
    world.poll()
    assert world.metas_looked() == {"cc-live0001", "cc-none0003"}   # not on every poll


def test_other_callers_never_get_a_polls_read(world):
    world.poll()
    world.poll()                       # kept for the polls
    _write(world.root, "BETA", "cc-none0003", terminal="t-new")
    _age(world.none, 3600)

    links = world.other(1)             # one second later, a caller that is not a poll

    assert _agents(links)["t-new"] == "cc-none0003"
    assert world.metas_looked() == {"cc-live0001", "cc-gone0002", "cc-none0003"}
    assert _agents(world.poll(1))["t-new"] == "cc-none0003"   # and the polls take that complete read


class Held:
    """Run one read of the links on a thread and hold it after its scan, before it keeps anything."""

    def __init__(self, world, monkeypatch, **options):
        import threading

        self.scanned, self.release, self.result = threading.Event(), threading.Event(), []
        real = termlib._scan_agent_links
        me = []

        def scan(*args, **kwargs):
            out = real(*args, **kwargs)
            if threading.current_thread() in me:
                self.scanned.set()
                assert self.release.wait(10)
            return out

        monkeypatch.setattr(termlib, "_scan_agent_links", scan)
        self.thread = threading.Thread(target=lambda: self.result.append(termlib.agent_links(world.root, **options)))
        me.append(self.thread)
        self.thread.start()
        assert self.scanned.wait(10)

    def finish(self):
        self.release.set()
        self.thread.join(10)
        return self.result[0]


def _resume_old_chat(world, tab: str = "t-new") -> None:
    _write(world.root, "BETA", "cc-none0003", terminal=tab)
    _age(world.none, 3600)


def test_a_poll_that_a_complete_read_overtook_does_not_put_the_old_view_back(world, monkeypatch):
    world.poll()
    world.clock += 5
    slow = Held(world, monkeypatch, panes=world.panes, recent=True)     # has scanned: the old chat as last seen
    _resume_old_chat(world)
    assert _agents(world.other(0, fresh=True))["t-new"] == "cc-none0003"   # a complete read sees it and is kept

    assert "t-new" not in slow.finish()          # the slow poll answers with what it saw
    assert _agents(world.poll(5))["t-new"] == "cc-none0003"   # and has not undone the complete read
    assert _agents(world.poll(5))["t-new"] == "cc-none0003"


def test_a_poll_that_ends_after_another_does_not_lose_the_watchers_report(world, monkeypatch):
    world.poll()
    world.clock += 5
    early = Held(world, monkeypatch, panes=world.panes, recent=True)    # scanned before the change
    _resume_old_chat(world)
    termlib.link_file_changed(str(world.none))
    assert _agents(world.poll(0))["t-new"] == "cc-none0003"   # the other poll takes the report and is kept

    assert "t-new" not in early.finish()

    assert _agents(world.poll(5))["t-new"] == "cc-none0003"
    assert _agents(world.poll(5))["t-new"] == "cc-none0003"


def test_a_poll_that_took_the_watchers_report_and_was_overtaken_hands_it_on(world, monkeypatch):
    world.poll()
    world.clock += 5
    _resume_old_chat(world)
    termlib.link_file_changed(str(world.none))
    holder = Held(world, monkeypatch, panes=world.panes, recent=True)   # took the report and saw the change
    _resume_old_chat(world, "t-newer")                                   # the file changes once more
    assert "t-newer" not in world.poll(0)        # a poll with no report: the old chat is as last seen, and it is kept

    assert _agents(holder.finish())["t-new"] == "cc-none0003"

    assert _agents(world.poll(5))["t-newer"] == "cc-none0003"   # the report came back: the next read looks at the file


def test_a_complete_read_that_was_overtaken_is_done_again(world, monkeypatch):
    world.poll()
    world.clock += 5
    complete = Held(world, monkeypatch, fresh=True)
    _resume_old_chat(world)
    with termlib._link_lock:
        termlib._link_walks[world.root].generation += 1   # another read was kept meanwhile

    complete.finish()

    assert termlib._link_walks[world.root].complete_due
    assert _agents(world.poll(5))["t-new"] == "cc-none0003"
    assert world.metas_looked() == {"cc-live0001", "cc-gone0002", "cc-none0003"}


def _changed(path: Path, **meta) -> None:
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **meta}), encoding="utf-8")


def test_while_the_watcher_runs_a_poll_looks_only_at_what_it_reported(world):
    alive = [True]
    termlib.watch_links(world.root, lambda: alive[0])
    world.poll()
    assert len(world.metas_looked()) == 3                   # the first read after the watcher began is complete
    os.utime(world.live)                                    # changed a moment ago, and on a live tab
    world.poll()
    assert world.metas_looked() == set()
    _changed(world.live, terminal="t-other")
    termlib.link_file_changed(str(world.live))
    world.panes["t-other"] = world.panes["t-live"]
    assert _agents(world.poll())["t-other"] == "cc-live0001" and world.metas_looked() == {"cc-live0001"}
    alive[0] = False                                        # its thread died: as without a watcher
    world.poll()
    assert "cc-live0001" in world.metas_looked()


def test_an_event_that_comes_late_or_never_is_made_up_for(world):
    """The watcher lags behind a busy server: polls answer as before the change,
    then the change, and never the old answer again."""
    termlib.watch_links(world.root, lambda: True)
    world.poll()
    world.panes["t-new"] = world.panes["t-live"]
    _changed(world.live, terminal="t-new")
    assert "t-new" not in _agents(world.poll())             # no event yet
    termlib.link_file_changed(str(world.live))
    assert _agents(world.poll())["t-new"] == "cc-live0001"
    _changed(world.live, terminal="t-live")                 # an event that is lost
    seen = [_agents(world.poll()).get("t-live") for _ in range(int(termlib.LINK_COLD_S // 5) + 1)]
    assert seen[-1] == "cc-live0001" and seen == sorted(seen, key=bool)
    termlib.link_file_changed(str(world.live))              # it comes after all: nothing goes back
    assert _agents(world.poll())["t-live"] == "cc-live0001" and "t-new" not in _agents(world.poll())


def test_every_other_caller_still_looks_at_every_chat_while_the_watcher_runs(world):
    termlib.watch_links(world.root, lambda: True)
    world.poll()
    for options in ({}, {"fresh": True}):
        world.other(**options)
        assert len(world.metas_looked()) == 3
