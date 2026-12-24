"""Process breadcrumbs are parsed once per written file and read again when a file changes."""

import builtins
import json
import os
from pathlib import Path

import pytest

from backend import msgdeliver


def _reference(data_root: Path) -> list[dict]:
    """The reading before the cache: every file opened and parsed on each call."""
    out = []
    for p in (Path(data_root) / ".sessions").glob("*/*.json"):
        try:
            c = json.loads(p.read_text(encoding="utf-8"))
            pids = [int(x) for x in c.get("pids") or []]
            at = float(c.get("at") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if isinstance(c, dict) and pids and at:
            out.append({**c, "pids": pids, "at": at})
    return out


def _crumb(root: Path, folder: str, name: str, value) -> Path:
    path = root / ".sessions" / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(msgdeliver, "_crumb_cache", {})
    _crumb(tmp_path, "aaa", "one.json", {"agent_id": "cc-00000001", "at": 10.5, "pids": [11, "12"]})
    _crumb(tmp_path, "aaa", "two.json", {"agent_id": "cc-00000002", "at": "20", "pids": [21]})
    _crumb(tmp_path, "bbb", "three.json", {"agent_id": "codex-00000003", "at": 30, "pids": [31], "cwd": "/w"})
    _crumb(tmp_path, "bbb", "no-pids.json", {"agent_id": "cc-00000004", "at": 40, "pids": []})
    _crumb(tmp_path, "bbb", "no-time.json", {"agent_id": "cc-00000005", "pids": [51]})
    _crumb(tmp_path, "bbb", "list.json", [1, 2])
    _crumb(tmp_path, "bbb", "bad-pid.json", {"agent_id": "cc-00000006", "at": 1, "pids": ["x"]})
    _crumb(tmp_path, "bbb", "broken.json", "{not json")
    _crumb(tmp_path, "bbb", "notes.txt", {"agent_id": "cc-00000007", "at": 1, "pids": [1]})
    (tmp_path / ".sessions" / "bbb" / "folder.json").mkdir()
    # The hook's folder-level file sits beside the folders and is no breadcrumb.
    (tmp_path / ".sessions" / "aaa.json").write_text(json.dumps({"agent_id": "cc-00000008", "at": 1, "pids": [1]}))
    # Written long enough ago for a parsed copy to be kept (see _CRUMB_SETTLED_S).
    for path in (tmp_path / ".sessions").glob("*/*"):
        _age(path, 10)
    return tmp_path


def _age(path: Path, seconds: float) -> None:
    stamp = path.stat()
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns - int(seconds * 1e9)))


def _opened(monkeypatch) -> list[str]:
    names: list[str] = []
    real = builtins.open
    monkeypatch.setattr(builtins, "open", lambda path, *a, **k: names.append(Path(path).name) or real(path, *a, **k))
    return names


def _sorted(crumbs: list[dict]) -> list[dict]:
    return sorted(crumbs, key=lambda c: str(c.get("agent_id")))


def test_cached_reading_equals_the_uncached_one(root):
    first = msgdeliver.process_breadcrumbs(root)
    second = msgdeliver.process_breadcrumbs(root)

    assert first == _reference(root) == second
    assert [c["agent_id"] for c in _sorted(first)] == ["cc-00000001", "cc-00000002", "codex-00000003"]
    assert first[0]["pids"] == [int(x) for x in first[0]["pids"]]


def test_unchanged_files_are_not_opened_again(root, monkeypatch):
    msgdeliver.process_breadcrumbs(root)
    names = _opened(monkeypatch)

    again = msgdeliver.process_breadcrumbs(root)

    # Only the entry that cannot be read as a file is tried again.
    assert names == ["folder.json"]
    assert _sorted(again) == _sorted(_reference(root))


@pytest.mark.parametrize("write", ["replace", "in_place"])
def test_a_rewritten_file_is_read_again(root, write):
    path = root / ".sessions" / "aaa" / "one.json"
    msgdeliver.process_breadcrumbs(root)
    text = json.dumps({"agent_id": "cc-0000000a", "at": 10.5, "pids": [11, "12"]})
    assert len(text) == path.stat().st_size  # the size alone does not tell
    if write == "replace":
        fresh = path.with_suffix(".tmp")
        fresh.write_text(text, encoding="utf-8")
        os.replace(fresh, path)
    else:
        path.write_text(text, encoding="utf-8")

    crumbs = msgdeliver.process_breadcrumbs(root)

    assert _sorted(crumbs) == _sorted(_reference(root))
    assert "cc-0000000a" in {c["agent_id"] for c in crumbs}


def test_a_rewrite_that_leaves_the_stamp_as_it_was_is_still_read(root, monkeypatch):
    """A coarse file clock: the same inode, size and modification time, other content."""
    path = _crumb(root, "ddd", "fresh.json", {"agent_id": "cc-0000000d", "at": 70, "pids": [81]})
    stamp = path.stat()
    assert "cc-0000000d" in {c["agent_id"] for c in msgdeliver.process_breadcrumbs(root)}
    path.write_text(json.dumps({"agent_id": "cc-0000000e", "at": 70, "pids": [81]}), encoding="utf-8")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    again = path.stat()
    assert (again.st_ino, again.st_size, again.st_mtime_ns) == (stamp.st_ino, stamp.st_size, stamp.st_mtime_ns)

    crumbs = msgdeliver.process_breadcrumbs(root)

    assert "cc-0000000e" in {c["agent_id"] for c in crumbs}
    assert _sorted(crumbs) == _sorted(_reference(root))


def test_a_recent_file_is_read_on_each_call_until_it_has_settled(root, monkeypatch):
    path = _crumb(root, "ddd", "fresh.json", {"agent_id": "cc-0000000d", "at": 70, "pids": [81]})
    written = path.stat().st_mtime_ns / 1e9
    clock = [written + 0.5]
    monkeypatch.setattr(msgdeliver, "_crumb_clock", lambda: clock[0])
    msgdeliver.process_breadcrumbs(root)
    names = _opened(monkeypatch)

    msgdeliver.process_breadcrumbs(root)
    assert names.count("fresh.json") == 1  # read half a second after its write: not kept
    clock[0] = written + msgdeliver._CRUMB_SETTLED_S + 0.5
    msgdeliver.process_breadcrumbs(root)
    assert names.count("fresh.json") == 2  # read again, this time well after its write
    msgdeliver.process_breadcrumbs(root)
    assert names.count("fresh.json") == 2  # and now kept
    assert "one.json" not in names


def test_new_removed_and_repaired_files_follow_the_folder(root):
    msgdeliver.process_breadcrumbs(root)
    (root / ".sessions" / "aaa" / "two.json").unlink()
    _crumb(root, "ccc", "four.json", {"agent_id": "cc-0000000b", "at": 50, "pids": [61]})
    _crumb(root, "bbb", "broken.json", {"agent_id": "cc-0000000c", "at": 60, "pids": [71]})

    crumbs = msgdeliver.process_breadcrumbs(root)

    assert _sorted(crumbs) == _sorted(_reference(root))
    assert {c["agent_id"] for c in crumbs} == {"cc-00000001", "codex-00000003", "cc-0000000b", "cc-0000000c"}
    assert len(msgdeliver._crumb_cache[os.path.join(root, ".sessions")]) == len(list((root / ".sessions").glob("*/*.json"))) - 1


def test_a_caller_cannot_change_what_the_next_caller_reads(root):
    first = msgdeliver.process_breadcrumbs(root)
    first[0]["pids"].append(999)
    first[0]["agent_id"] = "changed"
    first.clear()

    assert msgdeliver.process_breadcrumbs(root) == _reference(root)


def test_a_missing_folder_has_no_breadcrumbs(tmp_path, monkeypatch):
    monkeypatch.setattr(msgdeliver, "_crumb_cache", {})
    assert msgdeliver.process_breadcrumbs(tmp_path) == []


@pytest.fixture
def many(tmp_path, monkeypatch):
    """300 folders of one breadcrumb each, written long ago, as the hook writes them."""
    from backend import tablink

    monkeypatch.setattr(tablink, "_crumb_cache", {})
    monkeypatch.setattr(tablink, "_crumb_listings", {}, raising=False)
    monkeypatch.setattr(tablink, "_crumb_reads", {}, raising=False)
    base = tmp_path / ".sessions"
    for n in range(300):
        _hook_writes(base / f"{n:012x}", "one", n)
        (base / f"{n:012x}.json").write_text("{}", encoding="utf-8")
        _age(base / f"{n:012x}" / "one.json", 60)
        _age(base / f"{n:012x}", 60)
    return tmp_path


def _hook_writes(folder: Path, name: str, n: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{name}.json.1.tmp"
    tmp.write_text(json.dumps({"agent_id": f"cc-{n:08x}", "at": 10 + n, "pids": [n + 1]}), encoding="utf-8")
    os.replace(tmp, folder / f"{name}.json")


def test_a_replaced_or_removed_breadcrumb_moves_its_folders_time(tmp_path):
    """On every system: what the walk would need to look at folders alone on Windows too."""
    folder = tmp_path / ".sessions" / "aaa"
    _hook_writes(folder, "one", 1)
    _age(folder, 60)
    aged = folder.stat().st_mtime_ns
    _hook_writes(folder, "one", 2)
    replaced = folder.stat().st_mtime_ns
    _age(folder, 60)
    (folder / "one.json").unlink()

    assert replaced > aged
    assert folder.stat().st_mtime_ns > replaced - 30 * 10**9


@pytest.mark.skipif(os.name != "posix", reason="only POSIX promises a folder's time for a replaced file")
def test_a_breadcrumb_folder_that_did_not_move_is_only_looked_at(many, monkeypatch):
    from backend import tablink

    first = tablink.process_breadcrumbs(many)
    looks: list[str] = []
    for name in ("stat", "scandir"):
        real = getattr(os, name)
        monkeypatch.setattr(os, name, lambda path, *a, _real=real, **k: looks.append(str(path)) or _real(path, *a, **k))
    assert tablink.process_breadcrumbs(many) == first and len(first) == 300
    assert len(looks) <= 301


def test_new_replaced_and_removed_breadcrumbs_show_in_the_next_reading(many):
    from backend import tablink

    def now():
        got = tablink.process_breadcrumbs(many)
        assert got == tablink.process_breadcrumbs(many, cache={})
        return {c["agent_id"] for c in got}

    base = many / ".sessions"
    now()
    _hook_writes(base / f"{3:012x}", "two", 1001)                        # a second chat in the folder
    _hook_writes(base / f"{4:012x}", "one", 1002)                        # the same chat's next prompt
    (base / f"{5:012x}" / "one.json").unlink()
    _hook_writes(base / "ffffffffffff", "one", 1003)                     # a folder used for the first time
    seen = now()
    assert {f"cc-{n:08x}" for n in (3, 1001, 1002, 1003)} <= seen and not {"cc-00000004", "cc-00000005"} & seen
    _hook_writes(base / f"{4:012x}", "one", 1004)                        # again at once, in the same time step
    assert "cc-000003ec" in now()


@pytest.mark.skipif(os.name != "posix", reason="only POSIX promises a folder's time for a replaced file")
def test_a_watched_poll_looks_only_into_the_folders_that_were_reported(many, monkeypatch):
    from backend import tablink
    from backend.watcher import DebouncedHandler
    from watchdog.events import DirCreatedEvent, FileMovedEvent

    clock = [1000.0]
    monkeypatch.setattr(tablink.time, "monotonic", lambda: clock[0])
    tablink.process_breadcrumbs(many)
    looks: list[str] = []
    stat, scan = os.stat, os.scandir
    monkeypatch.setattr(tablink.os, "stat", lambda p, *a, **k: looks.append(str(p)) or stat(p, *a, **k))
    monkeypatch.setattr(tablink.os, "scandir", lambda p: looks.append(str(p)) or scan(p))

    def poll() -> set[int]:
        looks.clear()
        return {crumb["at"] for crumb in tablink.process_breadcrumbs(many, watched=True)}

    folder = many / ".sessions" / f"{7:012x}"
    assert len(poll()) == 300 and looks == []
    _hook_writes(folder, "one", 5000)
    assert 5010 not in poll()                               # its event has not come
    handler = DebouncedHandler(lambda: None, root=many)
    handler._chat_meta_changed(FileMovedEvent(str(folder / "one.json.1.tmp"), str(folder / "one.json")))
    assert 5010 in poll() and {str(folder)} == {p for p in looks if not p.endswith(".json")}
    new = many / ".sessions" / "abcdefabcdef"
    _hook_writes(new, "one", 6000)
    handler._chat_folder_changed(DirCreatedEvent(str(new)))
    assert {5010, 6010} <= poll()
    _hook_writes(folder, "one", 7000)                       # an event that is lost
    assert 7010 not in poll()
    clock[0] += tablink.WatchedReads.COLD_S
    assert 7010 in poll() and len(looks) > 300
    assert {5010} & poll() == set()


@pytest.mark.skipif(os.name != "posix", reason="only POSIX promises a folder's time for a replaced file")
def test_a_slow_full_reading_does_not_put_back_what_a_poll_replaced(many, monkeypatch):
    from backend import tablink

    tablink.process_breadcrumbs(many)
    folder = many / ".sessions" / f"{0:012x}"
    real, overtaken = os.scandir, []

    def scandir(path):
        got = real(path)
        if not overtaken and str(path) == str(many / ".sessions"):
            overtaken.append(True)
            _hook_writes(folder, "one", 5000)
            tablink.crumb_file_changed(str(folder / "one.json"))
            assert 5010 in {crumb["at"] for crumb in tablink.process_breadcrumbs(many, watched=True)}
        return got

    monkeypatch.setattr(tablink.os, "scandir", scandir)
    tablink.process_breadcrumbs(many)
    assert overtaken and 5010 in {crumb["at"] for crumb in tablink.process_breadcrumbs(many, watched=True)}
