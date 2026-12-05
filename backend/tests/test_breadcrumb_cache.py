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
    return tmp_path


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
    opened = []
    real = builtins.open
    monkeypatch.setattr(builtins, "open", lambda path, *a, **k: opened.append(str(path)) or real(path, *a, **k))

    again = msgdeliver.process_breadcrumbs(root)

    # Only the entry that cannot be read as a file is tried again.
    assert [Path(p).name for p in opened] == ["folder.json"]
    assert _sorted(again) == _sorted(_reference(root))


@pytest.mark.parametrize("write", ["replace", "in_place"])
def test_a_rewritten_file_is_read_again(root, write):
    path = root / ".sessions" / "aaa" / "one.json"
    msgdeliver.process_breadcrumbs(root)
    stamp = path.stat()
    # Same length, so only the time (and, for a replace, the inode) tells.
    text = json.dumps({"agent_id": "cc-0000000a", "at": 10.5, "pids": [11, "12"]})
    assert len(text) == stamp.st_size
    if write == "replace":
        fresh = path.with_suffix(".tmp")
        fresh.write_text(text, encoding="utf-8")
        os.replace(fresh, path)
    else:
        path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1))

    crumbs = msgdeliver.process_breadcrumbs(root)

    assert _sorted(crumbs) == _sorted(_reference(root))
    assert "cc-0000000a" in {c["agent_id"] for c in crumbs}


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
