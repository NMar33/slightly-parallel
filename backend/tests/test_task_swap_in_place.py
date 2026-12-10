"""A task write publishes its tables by replacing their rows in one
transaction, not by dropping and renaming staged tables (tk_1b04ddc5): a
catalog change waits for a build's own, and a task create took 0.5–1.6 s
while the chat tables were written. Readers see the old rows or the new."""

import shutil
import threading
from pathlib import Path

import pytest

from backend.db import FIXTURES, ViewStore
from backend.tasklib import create_task


@pytest.fixture
def store(tmp_path: Path) -> ViewStore:
    root = tmp_path / "data"
    shutil.copytree(FIXTURES, root)
    s = ViewStore(root)
    s.rebuild()
    return s


def _create(store: ViewStore, n: int) -> dict:
    return create_task(store, {"project": "alpha-labs", "title": f"swap in place {n}", "status": "todo",
                               "actor": "operator"})


def _tables(store: ViewStore) -> set[str]:
    return {r[0] for r in store._con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'").fetchall()}


def test_a_second_task_write_neither_drops_nor_renames(store, monkeypatch) -> None:
    _create(store, 1)
    assert "tasks_mutual__task__n" in _tables(store), "the staging table stays for the next write"
    ddl = []
    monkeypatch.setattr(ViewStore, "_commit_publication", lambda self, *a, **k: ddl.append(1))
    before = store.query("SELECT count(*) AS n FROM tasks_mutual")[0]["n"]
    out = _create(store, 2)
    assert ddl == [], "published in place"
    assert store.query("SELECT count(*) AS n FROM tasks_mutual")[0]["n"] == before + 1
    assert store.query_one("SELECT title FROM tasks_mutual WHERE id = ?", (out["metadata"]["id"],))["title"] == "swap in place 2"


def test_other_columns_take_the_old_swap(store) -> None:
    """A live table whose columns differ from the staged one (another
    schema) is replaced whole, as before."""
    _create(store, 1)
    store._con.execute("ALTER TABLE tasks_mutual ADD COLUMN not_in_the_file INTEGER")
    out = _create(store, 2)
    columns = [r[0] for r in store._con.execute("DESCRIBE tasks_mutual").fetchall()]
    assert "not_in_the_file" not in columns
    assert store.query_one("SELECT id FROM tasks_mutual WHERE id = ?", (out["metadata"]["id"],))


def test_a_reader_never_sees_an_empty_or_half_task_table(store) -> None:
    """Counts read while tasks are written only grow, one task at a time
    at most per publication, and never drop to fewer than before."""
    _create(store, 0)
    start = store.query("SELECT count(*) AS n FROM tasks_mutual")[0]["n"]
    seen: list[int] = []
    stop = threading.Event()

    def read() -> None:
        while not stop.is_set():
            seen.append(store.query("SELECT count(*) AS n FROM tasks_mutual")[0]["n"])

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for n in range(1, 31):
            _create(store, n)
    finally:
        stop.set()
        reader.join(30)
    assert seen, "the reader read"
    assert min(seen) >= start, "never fewer rows than before the writes (no empty table)"
    assert all(b >= a for a, b in zip(seen, seen[1:], strict=False)), "never a step back"
    assert max(seen) <= start + 30
    assert store.query("SELECT count(*) AS n FROM tasks_mutual")[0]["n"] == start + 30
