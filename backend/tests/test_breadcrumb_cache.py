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
