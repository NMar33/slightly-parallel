"""Terminal output and replacement events continue without writing restored data."""
import builtins
import io
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from backend import memory_index
from backend.agentops import freeze
from backend.agentops.store import Store
from backend.routers import terminal
from tests.test_agentops_mirrors import receive, screen  # noqa: F401


def test_owner_event_and_pty_output_during_restore(screen, monkeypatch):  # noqa: F811
    e = screen
    writes = []

    def count_open(original):
        def checked(file, mode="r", *args, **kwargs):
            if isinstance(file, (str, Path)) and Path(file).is_relative_to(e.root) and set(mode) & set("wax+"):
                writes.append("file")
                raise AssertionError("write during restore")
            return original(file, mode, *args, **kwargs)
        return checked

    open_fd = os.open

    def checked_fd(file, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC) and Path(file).is_relative_to(e.root):
            writes.append("file descriptor")
            raise AssertionError("write during restore")
        return open_fd(file, flags, *args, **kwargs)

    def unexpected(*args, **kwargs):
        writes.append("journal or database")
        raise AssertionError("storage access during restore")

    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        peer, = e.session.subscribers
        chunks = iter([b"Sol", b""])
        session = SimpleNamespace(session_id="Sol", subscribers={peer}, buffer=bytearray(),
                                  closed=False, read_chunk=lambda: next(chunks))
        with peer.app.state.data_root_swap_lock, monkeypatch.context() as patch:
            patch.setattr(Store, "open", unexpected)
            patch.setattr(sqlite3, "connect", unexpected)
            patch.setattr(os, "open", checked_fd)
            patch.setattr(io, "open", count_open(io.open))
            patch.setattr(builtins, "open", count_open(builtins.open))
            memory_index.bump_access_epoch(e.root)
            freeze.notify(peer.room, True)
            assert receive(view)["replacing"]
            assert not writes
            memory_index.bump_access_epoch(e.root)
            view.portal.start_task_soon(terminal._pump, session).result(timeout=5)
            assert view.portal.start_task_soon(view._send_rx.receive).result(timeout=5)["bytes"] == b"Sol"
            assert session.buffer == b"Sol"
            assert not writes
