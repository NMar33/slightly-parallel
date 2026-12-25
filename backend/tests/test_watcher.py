"""The data-root watcher: a write rebuilds, a read does not wake it."""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from backend.watcher import DebouncedHandler, Watcher


def _wait(cond, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_writes_fire_and_reads_never_reach_the_handler(tmp_path, monkeypatch):
    (tmp_path / "chats").mkdir()
    f = tmp_path / "chats" / "chat.md"
    f.write_text("one\n", encoding="utf-8")
    seen: list[str] = []
    real = DebouncedHandler.on_any_event

    t0 = time.monotonic()

    def counting(self, event):
        # What arrived, on what, and when: a failure here names the event.
        seen.append(f"{event.event_type} {'dir' if event.is_directory else 'file'} {os.path.basename(event.src_path)} +{time.monotonic() - t0:.2f}s")
        return real(self, event)

    monkeypatch.setattr(DebouncedHandler, "on_any_event", counting)
    fired = threading.Event()
    w = Watcher(tmp_path, on_change=fired.set, delay_ms=50)
    w.start()
    try:
        # macOS and Windows deliver the file's creation above late, after the start: let it land, then count from here.
        time.sleep(1.0 if sys.platform in ("darwin", "win32") else 0.2)
        seen.clear()
        fired.clear()
        for _ in range(20):                      # what a request does
            f.read_text(encoding="utf-8")
            list(os.scandir(tmp_path / "chats"))
        time.sleep(0.3)
        # Windows: closing a read handle writes the file's times into its folder, which arrives as the
        # folder's "modified"; the handler drops a folder's own modified (it says nothing), so nothing fires.
        assert [e for e in seen if not (os.name == "nt" and e.startswith("modified dir "))] == []
        assert not fired.is_set(), seen

        with f.open("a", encoding="utf-8") as fh:  # a captured turn
            fh.write("two\n")
        assert _wait(fired.is_set)
        fired.clear()
        os.utime(f, None)                          # a touch still counts
        assert _wait(fired.is_set)
        fired.clear()
        f.rename(tmp_path / "chats" / "moved.md")
        assert _wait(fired.is_set)
        fired.clear()
        (tmp_path / "chats" / "moved.md").unlink()
        assert _wait(fired.is_set)
        fired.clear()
        (tmp_path / "new-project").mkdir()
        assert _wait(fired.is_set)
    finally:
        w.stop()


def test_a_data_root_under_a_dot_folder_or_an_ignored_name_still_fires(tmp_path):
    """The filters read the path inside the watched folder. Read over the
    whole path, the default ~/.slightly-parallel dropped every file event,
    and so did a data root kept under a folder named monitor or timer."""
    for name in (".sp-root", "monitor"):
        root = tmp_path / name / "data"
        h = DebouncedHandler(lambda: None, root=root)
        assert h._relevant(str(root / "tasks.csv"), root)
        assert h._relevant(str(root / "projects" / "p1" / "chats" / "cc-1" / "chat.md"), root)
        assert not h._relevant(str(root / ".sessions" / "abc.json"), root)
        assert not h._relevant(str(root / "monitor" / "x.json"), root)

    root = tmp_path / ".sp-root" / "data"
    (root / "chats").mkdir(parents=True)
    f = root / "chats" / "chat.md"
    f.write_text("one\n", encoding="utf-8")
    seen: list[bool] = []
    h = DebouncedHandler(lambda: None, root=root)
    h._schedule = lambda: seen.append(True)  # type: ignore[method-assign]
    from watchdog.events import FileModifiedEvent
    h.on_any_event(FileModifiedEvent(str(f)))
    assert seen == [True]


def test_an_atomic_write_counts_by_where_it_lands(tmp_path):
    """A hook writes meta.json by renaming a dot-prefixed temp file into
    place. The move's source is filtered as a dot file; the destination is
    the write. On Linux the folder's own event hid this; on macOS and
    Windows the rename was the only event, and the views never refreshed."""
    from watchdog.events import FileMovedEvent
    root = tmp_path / "data"
    (root / "projects" / "p1" / "chats" / "cc-1").mkdir(parents=True)
    src = root / "projects" / "p1" / "chats" / "cc-1" / ".meta.json.ab12"
    dest = root / "projects" / "p1" / "chats" / "cc-1" / "meta.json"
    seen: list[bool] = []
    h = DebouncedHandler(lambda: None, root=root)
    h._schedule = lambda: seen.append(True)  # type: ignore[method-assign]
    h.on_any_event(FileMovedEvent(str(src), str(dest)))
    assert seen == [True]
    # A move that lands in the ignored folder is still noise.
    h.on_any_event(FileMovedEvent(str(src), str(root / "monitor" / "x.json")))
    assert seen == [True]


def test_only_the_top_level_folders_are_ignored(tmp_path):
    """tour_shots, monitor, terminal and timer are folders at the top of the
    data root. A project whose code is timer is a project."""
    root = tmp_path / "data"
    h = DebouncedHandler(lambda: None, root=root)
    assert not h._relevant(str(root / "timer" / "modes.json"), root)
    assert h._relevant(str(root / "projects" / "timer" / "chats" / "cc-1" / "chat.md"), root)
    assert h._relevant(str(root / "projects" / "monitor" / "tasks.csv"), root)


@pytest.mark.parametrize("src, dest, told", [
    (".catalogue/v000015.tmp", ".catalogue/v000015", None),         # both ends under a dot folder
    ("projects/p1/chats/.incoming-cc-1", "projects/p1/chats/cc-1", "projects/p1/chats/cc-1"),
    (".ready/alpha", "projects/alpha", "projects/alpha"),           # made ready, then put in place
    ("monitor/alpha", "projects/alpha", "projects/alpha"),          # the same from an ignored folder
    ("projects/alpha", ".trash/alpha", "projects/alpha"),           # a live folder taken away
    ("projects/alpha", "projects/beta", "projects/alpha"),          # once: any moved folder walks every file
])
def test_a_moved_folder_is_told_on_its_live_end(tmp_path, src, dest, told):
    from watchdog.events import DirMovedEvent
    seen: list[tuple] = []
    h = DebouncedHandler(lambda: None, root=tmp_path, on_event=lambda path, **kw: seen.append((path, kw)))
    h._schedule = lambda: seen.append(("build",))  # type: ignore[method-assign]
    h.on_any_event(DirMovedEvent(str(tmp_path / src), str(tmp_path / dest)))
    assert seen == ([] if told is None else [(str(tmp_path / told), {"folder": "moved"}), ("build",)])


def test_a_new_folder_of_breadcrumbs_still_reaches_the_terminals(tmp_path, monkeypatch):
    """.sessions is a dot folder: no build, but the terminals' links are told."""
    from watchdog.events import DirCreatedEvent

    from backend import tablink
    crumbs: list[str] = []
    monkeypatch.setattr(tablink, "crumb_file_changed", crumbs.append)
    seen: list[str] = []
    h = DebouncedHandler(lambda: None, root=tmp_path, on_event=lambda path, **kw: seen.append(path))
    h._schedule = lambda: seen.append("build")  # type: ignore[method-assign]
    folder = tmp_path / ".sessions" / "one"
    h.on_any_event(DirCreatedEvent(str(folder)))
    assert crumbs == [str(folder / "new")]
    assert seen == []


def test_folders_under_a_dot_folder_wake_nothing(tmp_path):
    """The real observer: a version of the catalogue on disk is a folder made
    and renamed under .catalogue, and each one walked every file."""
    for name in (".catalogue", ".other", "projects"):
        (tmp_path / name).mkdir()
    told: list[str] = []
    fired = threading.Event()

    def on_event(path, **_kw):
        told.append(os.path.relpath(path, tmp_path).replace(os.sep, "/"))

    w = Watcher(tmp_path, on_change=fired.set, delay_ms=50, on_event=on_event)
    w.start()
    try:
        # macOS and Windows deliver the folders made above late, after the start.
        time.sleep(1.0 if sys.platform in ("darwin", "win32") else 0.2)
        told.clear()
        fired.clear()
        for name in (".catalogue", ".other"):
            (tmp_path / name / "v000001.tmp").mkdir()
            (tmp_path / name / "v000001.tmp" / "table.parquet").write_text("x", encoding="utf-8")
            (tmp_path / name / "v000001.tmp").rename(tmp_path / name / "v000001")
        (tmp_path / ".third").mkdir()
        (tmp_path / ".third").rmdir()
        time.sleep(1.0)
        assert told == []
        assert not fired.is_set()

        (tmp_path / "projects" / "alpha").mkdir()      # beside them, a new project
        assert _wait(fired.is_set)
        assert set(told) == {"projects/alpha"}

        time.sleep(0.3)
        told.clear()
        fired.clear()
        (tmp_path / ".other" / "v000001").rename(tmp_path / "projects" / "beta")   # made ready, then put in place
        assert _wait(lambda: "projects/beta" in told and fired.is_set()), told
        assert not [path for path in told if path.startswith(".")]

        time.sleep(0.3)
        told.clear()
        fired.clear()
        (tmp_path / "projects" / "beta").rename(tmp_path / ".other" / "gone")      # a live folder taken away
        assert _wait(lambda: "projects/beta" in told and fired.is_set()), told
        assert not [path for path in told if path.startswith(".")]
    finally:
        w.stop()
