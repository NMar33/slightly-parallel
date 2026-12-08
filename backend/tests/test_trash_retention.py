import os
import sys
from datetime import datetime
from pathlib import Path


def test_trash_keeps_recent_recoveries_and_the_minimum_size(tmp_path):
    from backend import trash_retention

    trash = tmp_path / ".trash"
    paths = [trash / "tasks/tk_a-20250101-120000", trash / "sprints/sp_a-20250201-120000",
             trash / "alpha-20250525-120000", trash / "beta-20250101-100000"]
    for path in paths:
        path.mkdir(parents=True)
        (path / "record").write_bytes(b"12345")
    paths[-1].with_suffix(".unfinished").touch()
    trash_retention.prune(tmp_path, now=datetime(2025, 6, 1), days=31, floor=9)
    assert [p.exists() for p in paths] == [False, True, True, True]
    trash_retention.prune(tmp_path, now=datetime(2025, 6, 1), days=31, floor=0)
    assert [p.exists() for p in paths] == [False, False, True, True]


def test_nested_mount_stops_cleanup(tmp_path, monkeypatch):
    from backend import trash_retention

    entry = tmp_path / ".trash" / "alpha-20250101-120000"
    entry.mkdir(parents=True)
    (entry / "record").write_bytes(b"keep")
    mount = entry / "mounted folder"
    target = tmp_path / "other volume"
    target.mkdir()
    (target / "record").write_bytes(b"outside")
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(mount))
    else:
        mount.mkdir()
        if sys.platform.startswith("linux"):
            encoded = os.fsencode(mount.resolve()).replace(b"\\", br"\134").replace(b" ", br"\040")
            read_bytes = Path.read_bytes
            monkeypatch.setattr(Path, "read_bytes", lambda p: b"1 2 0:1 / " + encoded + b" rw\n"
                                if p == Path("/proc/self/mountinfo") else read_bytes(p))
        else:
            is_mount = Path.is_mount
            monkeypatch.setattr(Path, "is_mount", lambda p: p == mount or is_mount(p))

    trash_retention.prune(tmp_path, now=datetime(2025, 6, 1), days=31, floor=0)
    assert (entry / "record").read_bytes() == b"keep"
    assert (target / "record").read_bytes() == b"outside"


def test_archive_loop_continues_after_each_failed_job(tmp_path, monkeypatch):
    import asyncio
    from threading import Lock
    from types import SimpleNamespace
    from unittest.mock import Mock

    import pytest

    from backend import msgarchive, server, trash_retention, typing_retention, writekeys

    jobs = [(msgarchive, "export_completed"), (msgarchive, "prune_database"), (msgarchive, "move"),
            (typing_retention, "maintain"), (trash_retention, "maintain"), (writekeys, "maintain")]
    calls = [Mock(__name__=name) for _, name in jobs]
    for (module, name), call in zip(jobs, calls, strict=True):
        monkeypatch.setattr(module, name, call)
    monkeypatch.setattr(msgarchive, "AUTOMATIC", True)

    async def one_round(seconds):
        if seconds == server.ARCHIVE_EVERY_SECONDS:
            raise asyncio.CancelledError

    monkeypatch.setattr(server.asyncio, "sleep", one_round)
    app = SimpleNamespace(state=SimpleNamespace(store=SimpleNamespace(data_root=tmp_path),
                                                data_root_swap_lock=Lock(), message_storage_stopped=False))
    for failing in calls:
        failing.side_effect = OSError("test failure")
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(server._archive_loop(app))
        for call in calls:
            call.assert_called_once_with(tmp_path)
            call.reset_mock(side_effect=True)

    monkeypatch.setattr(msgarchive, "AUTOMATIC", False)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server._archive_loop(app))
    for (_, name), call in zip(jobs, calls, strict=True):
        assert call.call_count == int(name != "move")
        call.reset_mock()
    app.state.message_storage_stopped = True
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server._archive_loop(app))
    assert all(not call.called for call in calls)
