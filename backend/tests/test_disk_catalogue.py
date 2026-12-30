"""The catalogue on disk, step 1 (disk_catalogue.py): what the
server writes after a publication equals what it serves, unchanged tables
are links into the previous version, only two versions stay, and what a
killed writer leaves is cleaned by the next lock holder."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import duckdb
import pytest

from backend import disk_catalogue as dc, searchlib
from backend.db import ViewStore
from tests.conftest import make_chat


def _turns(n: int, word: str = "question"):
    return [(f"2026-11-0{1 + i % 6}T{9 + i:02d}:00:00", f"#important the {word} {i}", f"answer {i}") for i in range(n)]


@pytest.fixture(autouse=True)
def _warm_at_once(monkeypatch) -> None:
    """The warm build waits WARM_DELAY_S after a load (the start's own work
    first); the tests read its result at once."""
    monkeypatch.setattr(dc, "WARM_DELAY_S", 0.0)


@pytest.fixture
def store(data_root: Path):
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(3))
    make_chat(data_root, "BETA", "cc-00000002", _turns(2, "other"))
    s = ViewStore(data_root)
    s.rebuild()
    return s


@pytest.fixture
def writer(store):
    w = dc.DiskCatalogue(store)
    assert w.start()
    yield w
    w.stop()


def _rows(con, sql: str) -> list:
    return sorted(map(repr, con.execute(sql).fetchall()))


def test_a_written_version_holds_what_the_server_serves(store, writer, data_root: Path) -> None:
    number = writer.write()
    assert number == 1 and dc.pointed(data_root) == 1
    version = dc.folder(data_root) / "v000001"
    manifest = json.loads((version / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == dc.FORMAT and manifest["schema"] == dc.SCHEMA
    assert "sessions" in manifest["tables"] and "important_tags" in manifest["tables"]
    con = duckdb.connect()
    for name, file in manifest["tables"].items():
        path = str(version / file)
        assert _rows(con, f"SELECT * FROM read_parquet('{path}')") == _rows(store._con, f'SELECT * FROM "{name}"'), name
        assert manifest["rows"][name] == store._con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]


def test_unchanged_tables_are_links_and_a_changed_one_is_new(store, writer, data_root: Path) -> None:
    writer.write()
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(5))
    store.rebuild()
    writer.write()
    base = dc.folder(data_root)
    first, second = base / "v000001", base / "v000002"
    manifest = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
    linked = [n for n in manifest["tables"]
              if (first / f"{n}.parquet").stat().st_ino == (second / f"{n}.parquet").stat().st_ino]
    assert "sessions" not in linked and "important_tags" not in linked
    assert linked, "the tables no chat change touches are links"
    con = duckdb.connect()
    assert con.execute(f"SELECT count(*) FROM read_parquet('{second / 'important_tags.parquet'}')").fetchone()[0] == 7


def test_where_links_fail_the_file_is_copied(store, writer, data_root: Path, monkeypatch) -> None:
    writer.write()

    def no_links(src, dst):
        raise OSError("this drive has no links")

    monkeypatch.setattr(dc.os, "link", no_links)
    store._published = store._published  # nothing changed: every table is carried over
    writer.write()
    second = dc.folder(data_root) / "v000002"
    first = dc.folder(data_root) / "v000001"
    assert all((second / f.name).stat().st_ino != f.stat().st_ino
               for f in first.glob("*.parquet"))
    assert all((second / f.name).read_bytes() == f.read_bytes() for f in first.glob("*.parquet"))


def test_only_the_current_and_the_previous_version_stay(store, writer, data_root: Path) -> None:
    for _ in range(4):
        writer.write()
    assert sorted(p.name for p in dc.folder(data_root).iterdir() if p.is_dir()) == ["v000003", "v000004"]
    assert dc.pointed(data_root) == 4


def test_what_a_killed_writer_leaves_is_cleaned_by_the_next_lock_holder(store, data_root: Path) -> None:
    first = dc.DiskCatalogue(store)
    assert first.start()
    first.write()
    first.stop()
    base = dc.folder(data_root)
    (base / "v000002.tmp").mkdir()             # killed while writing
    (base / "v000003").mkdir()                 # killed after the rename, before the pointer
    second = dc.DiskCatalogue(store)
    assert second.start()
    try:
        assert sorted(p.name for p in base.iterdir() if p.is_dir()) == ["v000001"]
        assert dc.pointed(data_root) == 1
        assert second.write() == 2
    finally:
        second.stop()


def test_a_kill_after_the_catalogue_rename_keeps_the_old_pointer_until_retry(
    store, data_root: Path, tmp_path: Path,
) -> None:
    first = dc.DiskCatalogue(store)
    assert first.start()
    try:
        assert first.write() == 1
    finally:
        first.stop()
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(5))
    store.rebuild()
    ready = tmp_path / "catalogue-before-pointer"
    interrupted = """
import sys
from pathlib import Path
from backend import disk_catalogue as dc
from backend.db import ViewStore

root, ready = map(Path, sys.argv[1:])
write_json = dc.atomic_write_json


def pause_before_pointer(path, data):
    if path.name == dc.POINTER:
        ready.touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted catalogue writer was released")
    write_json(path, data)


store = ViewStore(root)
store.rebuild()
writer = dc.DiskCatalogue(store)
assert writer.start()
dc.atomic_write_json = pause_before_pointer
writer.write()
"""
    command = [sys.executable, "-c", interrupted, str(data_root), str(ready)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 20
            while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists() and process.poll() is None
            assert (dc.folder(data_root) / "v000002").is_dir()
            assert dc.pointed(data_root) == 1
        finally:
            process.kill()
            process.communicate(timeout=10)

    assert dc.pointed(data_root) == 1
    retry = dc.DiskCatalogue(store)
    assert retry.start()
    try:
        assert retry.write() == dc.pointed(data_root) == 2
        version = dc.folder(data_root) / "v000002"
        manifest = json.loads((version / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["rows"]["important_tags"] == 7
    finally:
        retry.stop()


def test_one_writer_per_data_root(store, writer) -> None:
    other = dc.DiskCatalogue(store)
    assert not other.start()
    assert other.write() is None


def test_a_pointer_of_another_format_names_nothing(data_root: Path) -> None:
    base = dc.folder(data_root)
    base.mkdir(parents=True)
    (base / "current.json").write_text(json.dumps({"format": 99, "version": 3}), encoding="utf-8")
    assert dc.pointed(data_root) is None


def test_the_store_tells_its_writer_after_a_publication(data_root: Path) -> None:
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(2))
    store = ViewStore(data_root)
    woken = []

    class Writer:
        def wake(self):
            woken.append(1)

    store.rebuild()
    store.disk_catalogue = Writer()
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(3))
    store.rebuild()
    assert woken
    assert not os.path.exists(dc.folder(data_root)), "a store without the server writes nothing"


def test_a_burst_of_publications_writes_one_version_after_the_quiet(store, data_root: Path, monkeypatch) -> None:
    """171 rebuilds an hour on his server would mean ~4 GB of writes an hour:
    a version waits for QUIET_S without a publication and MIN_INTERVAL_S
    since the last one."""
    import time as clock

    monkeypatch.setattr(dc, "QUIET_S", 0.3)
    monkeypatch.setattr(dc, "MIN_INTERVAL_S", 0.0)
    w = dc.DiskCatalogue(store)
    assert w.start()
    try:
        for _ in range(5):
            w.wake()
            clock.sleep(0.1)
        assert w.written == 0, "still inside the quiet"
        deadline = clock.monotonic() + 5
        while w.written == 0 and clock.monotonic() < deadline:
            clock.sleep(0.05)
        assert w.written == 1
        clock.sleep(0.5)
        assert w.written == 1, "one burst, one version"
    finally:
        w.stop()


def test_versions_keep_their_minimum_interval(store, monkeypatch) -> None:
    monkeypatch.setattr(dc, "QUIET_S", 0.0)
    monkeypatch.setattr(dc, "MIN_INTERVAL_S", 300.0)
    w = dc.DiskCatalogue(store)
    assert w.start()
    try:
        w.write()
        w.wake()
        assert w._due_in() > 290
    finally:
        w._dirty = False
        w.stop()


def test_a_clean_stop_writes_the_publication_still_waiting(store, data_root: Path, monkeypatch) -> None:
    monkeypatch.setattr(dc, "QUIET_S", 3600.0)
    w = dc.DiskCatalogue(store)
    assert w.start()
    w.wake()
    w.stop()
    assert w.written == 1 and dc.pointed(data_root) == 1


# -- step 2: the start loads the pointed version when nothing moved -------


def _catalogue(con) -> dict[str, tuple[list, list]]:
    names = [r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' "
        "AND table_type = 'BASE TABLE' AND table_name NOT LIKE '\\_sp\\_%' ESCAPE '\\' "
        "AND table_name NOT LIKE '%\\_\\_n' ESCAPE '\\' ORDER BY 1").fetchall()]
    return {n: ([tuple(r[:2]) for r in con.execute(f'DESCRIBE "{n}"').fetchall()], _rows(con, f'SELECT * FROM "{n}"'))
            for n in names}


def _fresh(data_root: Path) -> ViewStore:
    return ViewStore(data_root, build=False)


def test_the_start_check_signatures_equal_a_builds(store) -> None:
    sigs, chats_sig = store.source_sigs(store._discover_projects())
    assert sigs == store._sigs and chats_sig == store._chats_sig


def test_a_start_loads_what_was_written_when_nothing_moved(store, writer, data_root: Path) -> None:
    writer.write()
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    assert _catalogue(loaded._con) == _catalogue(store._con)
    assert loaded.agents() == store.agents()
    assert loaded._sigs == store._sigs and loaded.load_errors == store.load_errors
    assert loaded.query("SELECT count(*) AS n FROM sessions") == store.query("SELECT count(*) AS n FROM sessions")


def _equal_but_labels(a: ViewStore, b: ViewStore) -> None:
    """Table by table equal, turn_prints compared without its cluster
    label (a spliced chat's prints are clustered among themselves until
    the warm build)."""
    left, right = _catalogue(a._con), _catalogue(b._con)
    assert set(left) == set(right)
    for name in left:
        if name == "turn_prints":
            cols = [c for c, _t in left[name][0] if c != "cluster"]
            q = "SELECT " + ", ".join(f'"{c}"' for c in cols) + " FROM turn_prints"
            assert _rows(a._con, q) == _rows(b._con, q), name
        else:
            assert left[name] == right[name], name


@pytest.mark.parametrize("move", ["a new chat", "the gap setting"])
def test_a_chat_that_came_or_a_gap_change_means_a_build(store, writer, data_root: Path, move: str) -> None:
    writer.write()
    if move == "a new chat":
        make_chat(data_root, "ALPHA", "cc-00000009", _turns(1))
    else:
        from backend import app_settings
        app_settings.save(data_root, {"sessions.gap_minutes": 45})
    loaded = _fresh(data_root)
    assert not dc.load(loaded)
    assert loaded._published.revision == 0, "nothing published: the caller builds"


@pytest.mark.parametrize("move", ["one chat", "two chats", "a csv", "a chat and a csv"])
def test_moved_chats_and_csvs_are_loaded_and_rebuilt_before_the_first_answer(
        store, writer, data_root: Path, move: str) -> None:
    """The hooks write while the server is away: a start loads the version,
    parses only the chats that moved, replaces their rows, rebuilds the CSV
    tables that moved — and equals a cold build (labels: after the warm
    build)."""
    writer.write()
    if "chat" in move:
        make_chat(data_root, "ALPHA", "cc-00000001", _turns(5, "moved"))
    if move == "two chats":
        make_chat(data_root, "BETA", "cc-00000002", _turns(4, "also"))
    if "csv" in move:
        scans = store._scans_csv()
        if scans.exists():
            with open(scans, "a", encoding="utf-8") as fh:
                fh.write("")
        os.utime(store._mutual_csv_path(__import__("backend.entities", fromlist=["ENTITIES"]).ENTITIES["task"]),
                 ns=(10**18, 10**18))
    loaded = _fresh(data_root)
    assert dc.load(loaded), "loaded, with what moved built"
    assert loaded.loaded_version == 1
    parsed = {Path(path).parent.name for path in loaded._chat_cache}
    assert parsed == ({"cc-00000001"} | ({"cc-00000002"} if move == "two chats" else set())
                      if "chat" in move else set()), "only the moved chats were parsed"
    cold = ViewStore(data_root)
    _equal_but_labels(loaded, cold)
    loaded.warm()
    assert _catalogue(loaded._con) == _catalogue(cold._con), "after the warm build, labels too"


def test_searches_after_splicing_three_chats_match_a_full_build(store, writer, data_root: Path) -> None:
    moved = ["cc-00000011", "cc-00000012", "cc-00000013"]
    unchanged = ["cc-00000014", "cc-00000015"]
    for agent_id in moved + unchanged:
        make_chat(data_root, "ALPHA", agent_id, _turns(1, "build"))
    store.rebuild()
    assert writer.write() == 1

    for agent_id in moved:
        make_chat(data_root, "ALPHA", agent_id, _turns(2, "build"))

    loaded = _fresh(data_root)
    assert dc.load(loaded)
    assert loaded.loaded_version == 1
    assert {Path(path).parent.name for path in loaded._chat_cache} == set(moved)

    def matching_turns(source: ViewStore) -> set[tuple[str, str, str]]:
        searchlib.forget()  # The stores share a root and the index's cache key.
        return {(hit.id, hit.meta["session_id"], hit.snippet)
                for hit in searchlib.search(source, "build", kinds={"turn"})}

    before_warm = matching_turns(loaded)
    cold = ViewStore(data_root)
    expected = matching_turns(cold)
    assert len(expected) == 8
    assert before_warm == expected


def test_a_version_written_by_other_code_is_not_loaded(store, writer, data_root: Path, monkeypatch) -> None:
    """Same files, an updated server: its tables may have other columns or
    meanings, so it builds — only when the catalogue builders changed, not
    when an unrelated module of the package did."""
    number = writer.write()
    manifest = json.loads((dc.folder(data_root) / f"v{number:06d}" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["code"] == dc.catalogue_fingerprint()
    assert manifest["code"] != dc.code_fingerprint()
    assert dc.load(_fresh(data_root)), "the same code loads it"
    monkeypatch.setattr(dc, "_CODE", "another unrelated release")
    assert dc.load(_fresh(data_root)), "an unrelated package change still loads the catalogue"
    monkeypatch.setattr(dc, "_CATALOGUE_CODE", "another builder release")
    loaded = _fresh(data_root)
    assert not dc.load(loaded)
    assert loaded._published.revision == 0


def test_the_code_fingerprint_follows_the_sources(monkeypatch, tmp_path: Path) -> None:
    first = dc.code_fingerprint()
    assert first == dc.code_fingerprint(), "read once, stable"
    fake = tmp_path / "backend"
    fake.mkdir()
    (fake / "disk_catalogue.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(dc, "__file__", str(fake / "disk_catalogue.py"))
    monkeypatch.setattr(dc, "_CODE", None)
    one = dc.code_fingerprint()
    (fake / "disk_catalogue.py").write_text("x = 2\n", encoding="utf-8")
    monkeypatch.setattr(dc, "_CODE", None)
    assert dc.code_fingerprint() not in (one, first)


def test_the_catalogue_fingerprint_follows_only_the_builders(monkeypatch, tmp_path: Path) -> None:
    """Unrelated backend edits move snapshots.code_version() (the full-package
    fingerprint) without invalidating the disk catalogue; every builder file
    moves the catalogue fingerprint, and a frozen build with no .py files falls
    back to the release version."""
    from backend import snapshots

    real_cat = dc.catalogue_fingerprint()
    assert real_cat == dc.catalogue_fingerprint(), "read once, stable"
    assert len(real_cat) == 24 and real_cat != dc.code_fingerprint()

    fake = tmp_path / "backend"
    fake.mkdir()
    (fake / "routers").mkdir()
    (fake / "agentops").mkdir()
    for rel in dc.CATALOGUE_SOURCES:
        target = fake / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# {rel} v1\n", encoding="utf-8")
    unrelated = [fake / "ultramarts.py", fake / "routers" / "settings_api.py", fake / "agentops" / "pool.py"]
    for p in unrelated:
        p.write_text("v = 1\n", encoding="utf-8")

    monkeypatch.setattr(dc, "__file__", str(fake / "disk_catalogue.py"))

    def fresh_fingerprints() -> tuple[str, str, str]:
        monkeypatch.setattr(dc, "_CODE", None)
        monkeypatch.setattr(dc, "_CATALOGUE_CODE", None)
        return dc.code_fingerprint(), snapshots.code_version(), dc.catalogue_fingerprint()

    base_code, base_ver, base_cat = fresh_fingerprints()
    assert base_cat not in (base_code, real_cat)

    # Editing unrelated files moves code_fingerprint() and snapshots.code_version(),
    # leaving catalogue_fingerprint() unchanged.
    for idx, p in enumerate(unrelated, 2):
        p.write_text(f"v = {idx}\n", encoding="utf-8")
        new_code, new_ver, new_cat = fresh_fingerprints()
        assert new_code != base_code and new_ver != base_ver, p.name
        assert new_cat == base_cat, f"unrelated edit to {p.name} moved catalogue_fingerprint"
        base_code, base_ver = new_code, new_ver

    # Editing each builder source moves catalogue_fingerprint().
    for rel in dc.CATALOGUE_SOURCES:
        target = fake / rel
        original = target.read_text(encoding="utf-8")
        target.write_text(original + "# changed\n", encoding="utf-8")
        _, _, changed_cat = fresh_fingerprints()
        assert changed_cat != base_cat, f"editing {rel} did not move catalogue_fingerprint"
        target.write_text(original, encoding="utf-8")
        assert fresh_fingerprints()[2] == base_cat

    # A missing builder file (while others exist) changes the fingerprint instead of matching.
    empty = tmp_path / "partial"
    empty.mkdir()
    for rel in dc.CATALOGUE_SOURCES[1:]:
        target = empty / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# {rel} v1\n", encoding="utf-8")
    monkeypatch.setattr(dc, "__file__", str(empty / "disk_catalogue.py"))
    assert fresh_fingerprints()[2] != base_cat

    # Frozen build (no .py files on disk): falls back to release __version__, same as code_fingerprint().
    frozen = tmp_path / "frozen"
    frozen.mkdir()
    monkeypatch.setattr(dc, "__file__", str(frozen / "disk_catalogue.py"))
    frozen_code, _, frozen_cat = fresh_fingerprints()
    assert frozen_cat == frozen_code and len(frozen_cat) == 24 and frozen_cat != base_cat


def test_a_version_written_after_a_code_change_does_not_link_stale_tables(
    store, writer, data_root: Path, monkeypatch,
) -> None:
    """After a builder code upgrade, the rebuilt catalogue must not hard-link
    Parquet files from the previous version written under the old code hash,
    even though the source CSV/chat signatures did not move."""
    monkeypatch.setattr(dc, "_CATALOGUE_CODE", "111111111111111111111111")
    first_n = writer.write()
    assert first_n == 1
    first = dc.folder(data_root) / "v000001"
    # Simulate an upgraded builder producing a different row in sessions while
    # source file signatures (_sigs) are unchanged.
    store._con.execute("UPDATE sessions SET l1 = 'upgraded builder output'")
    monkeypatch.setattr(dc, "_CATALOGUE_CODE", "222222222222222222222222")
    second_n = writer.write()
    assert second_n == 2
    second = dc.folder(data_root) / "v000002"
    manifest = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["code"] == "222222222222222222222222"
    for name in manifest["tables"]:
        assert (first / f"{name}.parquet").stat().st_ino != (second / f"{name}.parquet").stat().st_ino, (
            f"{name}.parquet was hard-linked across a builder code change"
        )
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    assert {r["l1"] for r in loaded.query("SELECT l1 FROM sessions")} == {"upgraded builder output"}


def test_catalogue_sources_cover_every_builder_import_ast() -> None:
    """Every local import of the catalogue builder modules is either in
    CATALOGUE_SOURCES or explicitly classified as non-builder infrastructure,
    and narrow-symbol dependencies (msgledger._MARKER_PATTERN, skilllib.read_uses)
    stay self-contained without pulling in unrelated subsystems."""
    import ast

    pkg = Path(dc.__file__).resolve().parent
    sources = dc.CATALOGUE_SOURCES
    assert tuple(sorted(set(sources))) == sources, "CATALOGUE_SOURCES must be sorted and unique"
    for rel in sources:
        assert (pkg / rel).is_file(), f"missing builder source {rel}"

    builder_mods = {rel.removesuffix(".py").replace("/", ".") for rel in sources}
    narrow_mods = {"msgledger", "skilllib"}
    assert {"disk_catalogue", "db", *narrow_mods} <= builder_mods
    core_mods = builder_mods - narrow_mods

    # Non-builder imports explicitly audited not to affect Parquet table contents.
    # Checked as actual <= allowed so removing an unused import never breaks the test.
    allowed_non_builders: set[tuple[str, str, str]] = {
        ("chatstore", "set_name", "file_safety"),
        ("csvio", "<module>", "file_safety"),
        ("db", "<module>", "data_root"),
        ("db", "<module>", "file_safety"),
        ("db", "<module>", "memberships"),
        ("db", "<module>", "request_profile"),
        ("db", "<module>", "ultralog"),
        ("db", "<module>", "worklocks"),
        ("db", "ViewStore.__init__", "storage_sync"),
        ("db", "ViewStore._chats_signature", "app_settings"),
        ("db", "ViewStore._derive", "app_settings"),
        ("disk_catalogue", "<module>", "config"),
        ("disk_catalogue", "<module>", "file_safety"),
        ("disk_catalogue", "<module>", "request_profile"),
        ("disk_catalogue", "<module>", "ultralog"),
        ("hookshared", "_usage_checkpoint", "usagecheckpoint"),
        ("sessions", "<module>", "file_safety"),
        ("sessions", "turns_with_usage", "usagelib"),
        ("sessions", "turns_with_work", "gitwork"),
        ("sessions", "usage_signature", "usagelib"),
        ("sessions", "with_session_ids", "app_settings"),
        ("turntimes", "_backfill_chat", "file_safety"),
        ("turntimes", "backfill", "file_safety"),
    }

    def mod_exists(name: str) -> bool:
        rel_path = name.replace(".", "/")
        return (pkg / f"{rel_path}.py").is_file() or (pkg / rel_path / "__init__.py").is_file()

    def local_imports(mod_name: str) -> list[tuple[str, str, list[str]]]:
        tree = ast.parse((pkg / (mod_name.replace(".", "/") + ".py")).read_text(encoding="utf-8"))
        found: list[tuple[str, str, list[str]]] = []

        def walk(node: ast.AST, scope: str = "<module>") -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                ns = f"{scope}.{node.name}" if scope != "<module>" else node.name
                for ch in ast.iter_child_nodes(node):
                    walk(ch, ns)
                return
            if isinstance(node, ast.ImportFrom):
                if node.level >= 1:
                    base = mod_name.split(".")[:-node.level]
                    if node.module:
                        target = ".".join(base + node.module.split("."))
                        if (pkg / (target.replace(".", "/") + ".py")).is_file():
                            found.append((scope, target, [a.name for a in node.names]))
                        elif (pkg / target.replace(".", "/")).is_dir():
                            matched_sub = False
                            for a in node.names:
                                sub = f"{target}.{a.name}"
                                if mod_exists(sub):
                                    found.append((scope, sub, ["*"]))
                                    matched_sub = True
                            if not matched_sub and mod_exists(target):
                                found.append((scope, target, [a.name for a in node.names]))
                    else:
                        for a in node.names:
                            target = ".".join(base + [a.name])
                            if mod_exists(target):
                                found.append((scope, target, [a.asname or "*"]))
                elif node.module == "backend":
                    for a in node.names:
                        if mod_exists(a.name):
                            found.append((scope, a.name, [a.asname or "*"]))
                elif node.module and node.module.startswith("backend."):
                    target = node.module.removeprefix("backend.")
                    if mod_exists(target):
                        found.append((scope, target, [a.name for a in node.names]))
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.startswith("backend."):
                        target = a.name.removeprefix("backend.")
                        if mod_exists(target):
                            found.append((scope, target, [a.asname or "*"]))
            elif isinstance(node, ast.Call):
                callee = (node.func.id if isinstance(node.func, ast.Name)
                          else node.func.attr if isinstance(node.func, ast.Attribute) else "")
                if (callee == "load_beside" and node.args and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    found.append((scope, node.args[0].value, ["*"]))
                elif (callee == "import_module" and node.args and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    raw = node.args[0].value
                    target = raw.lstrip(".") if raw.startswith(".") else raw.removeprefix("backend.") if raw.startswith("backend.") else ""
                    if target and mod_exists(target):
                        found.append((scope, target, ["*"]))
            for ch in ast.iter_child_nodes(node):
                walk(ch, scope)

        walk(tree)
        return found

    unexpected: list[tuple[str, str, str]] = []
    narrow_callers: dict[str, list[tuple[str, str, list[str]]]] = {m: [] for m in narrow_mods}
    for mod in sorted(core_mods):
        for scope, target, names in local_imports(mod):
            if target in narrow_mods:
                narrow_callers[target].append((mod, scope, names))
            elif target not in builder_mods and (mod, scope, target) not in allowed_non_builders:
                unexpected.append((mod, scope, target))
    assert not unexpected, (
        "New local import(s) in catalogue builder modules — add to CATALOGUE_SOURCES "
        f"or classify as non-builder: {unexpected}"
    )

    # Narrow-symbol check 1: only sessions.py uses msgledger (unaliased), and only msgledger._MARKER_PATTERN.
    assert narrow_callers["msgledger"] == [("sessions", "<module>", ["*"])]
    sessions_tree = ast.parse((pkg / "sessions.py").read_text(encoding="utf-8"))
    msgledger_attrs = {
        node.attr for node in ast.walk(sessions_tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "msgledger"
    }
    assert msgledger_attrs == {"_MARKER_PATTERN"}
    ml_tree = ast.parse((pkg / "msgledger.py").read_text(encoding="utf-8"))
    ml_assigns: dict[str, ast.AST] = {}
    for stmt in ml_tree.body:
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name):
                    ml_assigns[t.id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            ml_assigns[stmt.target.id] = stmt.value
    assert "_MARKER_PATTERN" in ml_assigns
    seen_ml: set[str] = set()
    queue_ml = ["_MARKER_PATTERN"]
    while queue_ml:
        sym = queue_ml.pop()
        if sym in seen_ml:
            continue
        seen_ml.add(sym)
        expr = ml_assigns[sym]
        for sub in ast.walk(expr):
            assert not isinstance(sub, (ast.Call, ast.Attribute)), (
                f"msgledger.{sym} must stay a pure constant, found {ast.dump(sub)}"
            )
            if isinstance(sub, ast.Name):
                assert sub.id in ml_assigns, f"msgledger.{sym} references non-local name {sub.id}"
                queue_ml.append(sub.id)

    # Narrow-symbol check 2: only db.py imports skilllib, and only read_uses; read_uses stays self-contained.
    assert narrow_callers["skilllib"] == [("db", "ViewStore._derive", ["read_uses"])]
    sk_tree = ast.parse((pkg / "skilllib.py").read_text(encoding="utf-8"))
    sk_defs: dict[str, ast.AST] = {}
    sk_imported_local: dict[str, str] = {}
    for stmt in sk_tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            sk_defs[stmt.name] = stmt
        elif isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name):
                    sk_defs[t.id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            sk_defs[stmt.target.id] = stmt.value
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level >= 1:
                for a in stmt.names:
                    bound = a.asname or a.name
                    target = stmt.module or a.name
                    if mod_exists(target):
                        sk_imported_local[bound] = target
            elif stmt.module == "backend":
                for a in stmt.names:
                    if mod_exists(a.name):
                        sk_imported_local[a.asname or a.name] = a.name
            elif stmt.module and stmt.module.startswith("backend."):
                target = stmt.module.removeprefix("backend.")
                if mod_exists(target):
                    for a in stmt.names:
                        sk_imported_local[a.asname or a.name] = target
        elif isinstance(stmt, ast.Import):
            for a in stmt.names:
                if a.name.startswith("backend."):
                    target = a.name.removeprefix("backend.")
                    if mod_exists(target):
                        sk_imported_local[a.asname or a.name.split(".")[0]] = target
    assert "read_uses" in sk_defs
    sk_allowed_mods = builder_mods | {"file_safety"}
    seen_sk: set[str] = set()
    queue_sk = ["read_uses"]
    while queue_sk:
        sym = queue_sk.pop()
        if sym in seen_sk:
            continue
        seen_sk.add(sym)
        node = sk_defs[sym]
        local_bound: set[str] = set()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                local_bound.add(arg.arg)
            if node.args.vararg:
                local_bound.add(node.args.vararg.arg)
            if node.args.kwarg:
                local_bound.add(node.args.kwarg.arg)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    local_bound.add(sub.id)
                elif isinstance(sub, ast.ExceptHandler) and sub.name:
                    local_bound.add(sub.name)
        for sub in ast.walk(node):
            if isinstance(sub, ast.ImportFrom):
                if sub.level >= 1:
                    targets = [sub.module] if sub.module else [a.name for a in sub.names]
                elif sub.module == "backend":
                    targets = [a.name for a in sub.names]
                elif sub.module and sub.module.startswith("backend."):
                    targets = [sub.module.removeprefix("backend.")]
                else:
                    targets = []
                for target in targets:
                    if target and mod_exists(target):
                        assert target in sk_allowed_mods, f"skilllib.{sym} imports {target}"
            elif isinstance(sub, ast.Import):
                for a in sub.names:
                    if a.name.startswith("backend."):
                        target = a.name.removeprefix("backend.")
                        if mod_exists(target):
                            assert target in sk_allowed_mods, f"skilllib.{sym} imports {target}"
            elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in local_bound:
                if sub.id in sk_imported_local:
                    assert sk_imported_local[sub.id] in sk_allowed_mods, (
                        f"skilllib.{sym} uses {sub.id} from {sk_imported_local[sub.id]}"
                    )
                elif sub.id in sk_defs and sub.id not in seen_sk:
                    queue_sk.append(sub.id)


def test_catalogue_sources_cover_every_module_called_during_build(data_root: Path) -> None:
    """Dynamic safety net: trace a full ViewStore build, TaskAppend fast path,
    DiskCatalogue write, disk load and splice_chats; every executed backend
    module must be in CATALOGUE_SOURCES or the small runtime infra set."""
    from backend import app_settings, csvio, db, entities, sessions, skilllib, spquotes, storage_sync, turntimes  # noqa: F401

    pkg = Path(dc.__file__).resolve().parent
    turn1 = (
        "#important #prompt #vision #done tk_12345678 #now #think tk_12345678 #easy tk_12345678 "
        "please run the full store series on the candidate branch tonight"
    )
    turn2 = "please run the full store series on the candidate branch tonight again"
    make_chat(data_root, "ALPHA", "cc-00000001", [
        ("2026-11-01T09:00:00", turn1, "answer tk_12345678"),
        ("2026-11-01T09:05:00", turn2, "answer 2"),
    ])
    ch = data_root / "projects" / "ALPHA" / "chats" / "cc-00000001"
    (ch / "skills.jsonl").write_text('{"skill":"foo","at":"2026-11-01T09:00:00","turn":1}\n', encoding="utf-8")
    (ch / "turns.jsonl").write_text(
        '{"turn":1,"start":"2026-11-01T09:00:00","end":"2026-11-01T09:01:00","active_sec":60}\n', encoding="utf-8")
    (ch / "work.jsonl").write_text('{"turn":2,"at":"2026-11-01T09:06:00"}\n', encoding="utf-8")
    spquotes.append_quote_spans(
        ch, turn=1, text=turn1,
        spans=[spquotes.QuoteSpan(0, 10, "ALPHA", "cc-00000001", 1, "agent", 2, 10)],
    )
    ent = entities.ENTITIES["task"]
    tasks_csv = data_root / ent.csv
    row1 = {c: "" for c in ent.columns}
    row1.update(id="tk_12345678", project="ALPHA", title="First", status="todo")
    csvio.append_row(tasks_csv, ent.columns, row1)
    (data_root / "projects" / "ALPHA" / "goals.csv").write_text(
        "id,goal_text,parent_goal_id,status,retro_notes\ng_1,test,,active,hit\n", encoding="utf-8")
    (data_root / "scans.csv").write_text(
        "id,created_date,created_time,project,agent_id,l1,files_n,lines_add,lines_del,decisions_n,scope,md_ref\n"
        "sp_1,2611-01,09:00,ALPHA,cc-00000001,test,1,2,3,0,,\n", encoding="utf-8")

    called: set[str] = set()
    called_funcs: set[tuple[str, str]] = set()
    path_memo: dict[str, str] = {}

    def tracer(frame, event, arg):
        if event == "call":
            raw = frame.f_code.co_filename
            rel = path_memo.get(raw)
            if rel is None:
                try:
                    rel = Path(raw).resolve().relative_to(pkg).as_posix()
                except (ValueError, OSError):
                    rel = ""
                path_memo[raw] = rel
            if rel.endswith(".py"):
                called.add(rel)
                called_funcs.add((rel, frame.f_code.co_name))
        return tracer

    prev_trace = sys.gettrace()
    try:
        sys.settrace(tracer)
        built = ViewStore(data_root)
        prefix = built.task_append_prefix()
        assert prefix is not None
        # Pause tracing while writing the fixture row to tasks.csv so csvio.py is
        # recorded only if TaskAppend.matches() actually runs inside rebuild_tasks.
        sys.settrace(prev_trace)
        row2 = {c: "" for c in ent.columns}
        row2.update(id="tk_87654321", project="ALPHA", title="Appended", status="todo")
        csvio.append_row(tasks_csv, ent.columns, row2)
        sys.settrace(tracer)
        after = built.task_source_version()
        built.rebuild_tasks(db.TaskAppend(prefix[0], after, row2, prefix[1]))
        assert {r["id"] for r in built.query("SELECT id FROM tasks_mutual")} >= {"tk_12345678", "tk_87654321"}
        writer = dc.DiskCatalogue(built)
        assert writer.start()
        try:
            assert writer.write() == 1
        finally:
            writer.stop()
        assert dc.load(_fresh(data_root))
        sys.settrace(prev_trace)
        make_chat(data_root, "ALPHA", "cc-00000001", [
            ("2026-11-01T09:00:00", turn1, "answer tk_12345678"),
            ("2026-11-01T09:05:00", turn2, "answer 2"),
            ("2026-11-01T09:10:00", "third turn", "answer 3"),
        ])
        sys.settrace(tracer)
        spliced = _fresh(data_root)
        assert dc.load(spliced)
    finally:
        sys.settrace(prev_trace)

    allowed_runtime = set(dc.CATALOGUE_SOURCES) | {
        "app_settings.py",
        "file_safety.py",
        "logbook.py",
        "request_profile.py",
        "ultralog.py",
        "worklocks.py",
    }
    assert ("csvio.py", "csv_escape") in called_funcs, "TaskAppend fast path must be exercised by the trace"
    assert ("spquotes.py", "spans_for_text") in called_funcs, "quote-spans matching must be exercised by the trace"
    assert called <= allowed_runtime, f"Untracked backend modules executed during build/load: {sorted(called - allowed_runtime)}"


@pytest.mark.parametrize("damage", ["size", "missing", "schema", "step 1 manifest", "pointer"])
def test_a_version_this_code_cannot_trust_means_a_build(store, writer, data_root: Path, damage: str) -> None:
    number = writer.write()
    version = dc.folder(data_root) / f"v{number:06d}"
    manifest_path = version / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if damage == "size":
        with open(version / "sessions.parquet", "ab") as fh:
            fh.write(b"x")
    elif damage == "missing":
        (version / "sessions.parquet").unlink()
    elif damage == "schema":
        manifest["schema"] = dc.SCHEMA + 1
    elif damage == "step 1 manifest":
        del manifest["sizes"]
    else:
        (dc.folder(data_root) / "current.json").write_text('{"format": 1, "version": 99}', encoding="utf-8")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert not dc.load(_fresh(data_root))


def test_the_warm_build_after_a_load_changes_nothing_and_later_builds_are_partial(
        store, writer, data_root: Path) -> None:
    writer.write()
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    assert loaded.parsed_sessions() == []
    before = _catalogue(loaded._con)
    loaded.warm()
    assert loaded.parsed_sessions(), "the chats are parsed"
    assert _catalogue(loaded._con) == before
    # A chat moves: the watcher's partial build, then a cold build of the same files.
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(6))
    chat = next(p for p in data_root.rglob("cc-00000001") if (p / "chat.md").is_file())
    loaded.note_chat_changed(chat)
    walks = []
    real = loaded._rebuild_inner

    def spy() -> None:
        walks.append(loaded._partial)
        real()

    loaded._rebuild_inner = spy  # type: ignore[method-assign]
    loaded.rebuild(partial_ok=True)
    assert walks == [{chat}], "only the moved chat is read"
    assert _catalogue(loaded._con) == _catalogue(ViewStore(data_root)._con)


def test_the_server_opens_a_root_from_disk_and_warms_it(store, writer, data_root: Path) -> None:
    from backend import server

    writer.write()
    opened = server._open_store(data_root)
    assert opened._published.revision >= 1
    for thread in [t for t in __import__("threading").enumerate() if t.name == "sp-catalogue-warm"]:
        thread.join(20)   # the warm build's swap ends before the tables are read
    assert opened.parsed_sessions()
    assert _catalogue(opened._con) == _catalogue(store._con)


# -- Windows fsync, the end of the process ---------------------------------


def test_versions_are_fsynced_through_a_handle_that_may_write(store, writer, data_root: Path, monkeypatch) -> None:
    """Windows' fsync fails with EBADF on a handle opened read-only."""
    import errno

    real = os.fsync
    modes = []

    def windows_fsync(fd: int) -> None:
        if os.name != "nt":
            import fcntl
            mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
            modes.append(mode)
            if mode == os.O_RDONLY:
                raise OSError(errno.EBADF, "Bad file descriptor")
        real(fd)

    monkeypatch.setattr(dc.os, "fsync", windows_fsync)
    assert writer.write() == 1
    assert dc.load(_fresh(data_root))


_EXIT_SCRIPT = r'''
import sys, threading, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from backend import disk_catalogue as dc
from backend.db import ViewStore

store = ViewStore(Path(sys.argv[2]))
# A table big enough that its COPY is still running when the interpreter exits.
store._con.execute("CREATE TABLE big AS SELECT range AS i, md5(range::VARCHAR) AS s FROM range(4000000)")
writer = dc.DiskCatalogue(store)
assert writer.start()
writer.wake()
# The server stopped from a daemon thread (uvicorn in a test): its stop writes
# the last version while the main thread ends.
threading.Thread(target=writer.stop, daemon=True).start()
time.sleep(0.3)
print("main ends", flush=True)
'''


def test_the_process_ends_cleanly_while_a_version_is_written(data_root: Path) -> None:
    """A daemon thread inside DuckDB at interpreter exit aborts the process
    («terminate called without an active exception», 134): the exit waits
    for the write under way."""
    import subprocess
    import sys

    make_chat(data_root, "ALPHA", "cc-00000001", _turns(2))
    backend = Path(dc.__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, "-c", _EXIT_SCRIPT, str(backend), str(data_root)],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, (r.returncode, r.stderr[-1500:])
    assert dc.pointed(data_root) == 1, "the stop's version was finished, not cut"


def test_a_start_from_disk_answers_before_the_warm_build_ends(store, writer, data_root: Path, monkeypatch) -> None:
    """The first watcher sync asked for a build, which waited for the warm
    build: a start from disk answered only when a full build would have
    (perf-terminal on his data: loaded in 1.3 s, first answer at 14 s). The
    warm build here waits for the test: the start must answer before it is
    let go."""
    import threading

    from fastapi.testclient import TestClient

    from backend import server

    writer.stop()
    # A first start (examples seeded, the start's own writes) and a clean stop
    # that writes the newest version; then the restart under test.
    with TestClient(server.create_app(data_root=data_root, watch=True, run_monitor=False)) as client:
        assert client.get("/api/health").status_code == 200
    assert dc.pointed(data_root) is not None
    release, gave_up = threading.Event(), []
    real = ViewStore._derive

    def held_derive(self, agents):
        if not release.wait(WARM_HOLD_S):   # the warm build of a big data root, held
            gave_up.append(1)
        return real(self, agents)

    monkeypatch.setattr(ViewStore, "_derive", held_derive)
    syncs: list[bool] = []
    real_commands = server._watch_commands

    def watch_commands(store):
        sync = real_commands(store)

        def spy(*, build: bool = True) -> None:
            syncs.append(build)
            if sync is not None:
                sync(build=build)
        return spy

    monkeypatch.setattr(server, "_watch_commands", watch_commands)
    app = server.create_app(data_root=data_root, watch=True, run_monitor=False)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/tasks").status_code == 200
        assert not gave_up, "the start waited for the held warm build"
        assert app.state.store.loaded_version == dc.pointed(data_root), "nothing moved: loaded"
        assert syncs[:1] == [False], "the commands were applied at the start, without a build"
        release.set()
        for thread in [t for t in threading.enumerate() if t.name == "sp-catalogue-warm"]:
            thread.join(60)


#: How long the held warm build waits before giving up (a start that waits
#: for it answers only then, and the test fails on gave_up).
WARM_HOLD_S = 30.0


def test_the_warm_build_waits_for_the_start(store, writer, data_root: Path, monkeypatch) -> None:
    """It parses every chat: begun at once it shared the processor with the
    start's first answers (2.4–3.8 s instead of 1.2–1.5 s on his data)."""
    import threading

    gate, waiting = threading.Event(), threading.Event()

    def held_delay() -> bool:
        waiting.set()
        gate.wait(30)
        return False

    monkeypatch.setattr(dc, "_warm_delay", held_delay)
    writer.write()
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    thread = dc.warm_in_background(loaded)
    assert waiting.wait(30)
    assert loaded.parsed_sessions() == [], "nothing parsed inside the delay"
    gate.set()
    thread.join(30)
    assert loaded.parsed_sessions()


def test_a_change_not_yet_built_at_a_clean_stop_is_in_the_next_start(store, writer, data_root: Path,
                                                                      monkeypatch) -> None:
    """perf-terminal on his data: the start's backfills changed files after
    the last build and the server stopped; the version written at the stop
    was older than the files, so the next start built (a correct refusal,
    at full cost). A clean stop builds what moved first."""
    from fastapi.testclient import TestClient

    from backend import server

    writer.stop()
    with TestClient(server.create_app(data_root=data_root, watch=True, run_monitor=False)):
        pass
    # A life whose change no watcher builds (as a write landing just before
    # the stop): only the stop can take it in.
    monkeypatch.setattr(server, "_start_watchers", lambda *a, **k: [])
    with TestClient(server.create_app(data_root=data_root, watch=True, run_monitor=False)) as client:
        assert client.get("/api/health").status_code == 200
        make_chat(data_root, "ALPHA", "cc-00000001", _turns(7))
    monkeypatch.undo()
    monkeypatch.setattr(dc, "WARM_DELAY_S", 0.0)
    app = server.create_app(data_root=data_root, watch=True, run_monitor=False)
    with TestClient(app):
        assert app.state.store.loaded_version == dc.pointed(data_root), "the stop's version matched the files"
        assert app.state.store.query("SELECT count(*) AS n FROM important_tags")[0]["n"] == 9


def test_a_store_let_go_is_not_warmed(store, writer, data_root: Path, monkeypatch) -> None:
    """After another data folder (or a stop) the old store's warm build,
    still inside its delay, is skipped."""
    import threading

    gate = threading.Event()

    def held_delay() -> bool:
        gate.wait(30)
        return False

    monkeypatch.setattr(dc, "_warm_delay", held_delay)
    writer.write()
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    thread = dc.warm_in_background(loaded)
    loaded.closed = True
    gate.set()
    thread.join(30)
    assert loaded.parsed_sessions() == []


def test_the_warm_build_rests_after_each_chat_while_no_build_waits(store, writer, data_root: Path,
                                                                    monkeypatch) -> None:
    """Its parse held the interpreter beside the requests: pages ~4x slower
    for ~35 s after a start (8 Dec). It rests after each chat, and the
    interpreter hands over more often while it runs; both end with it."""
    import sys

    from backend import db

    rests: list[float] = []
    monkeypatch.setattr(ViewStore, "_rest", lambda self, s: rests.append(s))
    before = sys.getswitchinterval()
    seen = []
    real = ViewStore._derive

    def derive(self, agents):
        seen.append(sys.getswitchinterval())
        return real(self, agents)

    monkeypatch.setattr(ViewStore, "_derive", derive)
    writer.write()
    store = _fresh(data_root)
    assert dc.load(store)
    store.warm()
    assert seen == [db.WARM_SWITCH_INTERVAL_S]
    assert sys.getswitchinterval() == before
    assert len(rests) >= 2, "a rest after each chat parsed"
    assert all(0 <= r <= db.WARM_REST_MAX_S for r in rests)
    rests.clear()
    store.rebuild()
    assert rests == [], "only the warm build rests"


def test_the_warm_build_stops_resting_when_a_build_waits(store, writer, data_root: Path, monkeypatch) -> None:
    """A turn written during the warm build waits for it (one build at a
    time): it must not wait for its rests too."""
    rests: list[float] = []

    def rest(self, s: float) -> None:
        rests.append(s)
        with self._build_cv:
            self._requested += 1   # a build asked for meanwhile

    writer.write()
    store = _fresh(data_root)
    assert dc.load(store)
    monkeypatch.setattr(ViewStore, "_rest", rest)
    store.warm()
    assert len(rests) == 1, "no rest once a build waits"


def test_overlapping_warm_builds_leave_the_default_switch_interval(store, writer, data_root: Path,
                                                                  monkeypatch) -> None:
    """The interval is the process's: A in, B in, A out, B out must end at
    the default, not at the short interval B found when it came in."""
    import sys
    import threading

    from backend import db

    default = sys.getswitchinterval()
    writer.write()
    first, second = _fresh(data_root), _fresh(data_root)
    assert dc.load(first) and dc.load(second)
    inside, release = threading.Event(), threading.Event()
    calls = []

    def rest(self, s: float) -> None:
        if self is first and not calls:
            calls.append(1)
            inside.set()
            release.wait(30)   # A rests while B runs whole

    monkeypatch.setattr(ViewStore, "_rest", rest)
    a = threading.Thread(target=first.warm)
    a.start()
    assert inside.wait(30)
    assert sys.getswitchinterval() == db.WARM_SWITCH_INTERVAL_S
    second.warm()                      # B in and out while A runs
    assert sys.getswitchinterval() == db.WARM_SWITCH_INTERVAL_S, "A still runs"
    release.set()
    a.join(30)
    assert sys.getswitchinterval() == default


def test_a_build_asked_for_ends_the_warm_builds_rest(store, writer, data_root: Path) -> None:
    """A rest ends when rebuild() is called during a build, not after its
    full length (≤ 1 s)."""
    import threading

    writer.write()
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    loaded._building = True            # the warm build runs and rests …
    ended = threading.Event()
    resting = threading.Thread(target=lambda: (loaded._rest(30), ended.set()))
    resting.start()
    asker = threading.Thread(target=loaded.rebuild)   # … and a build is asked for
    asker.start()
    assert ended.wait(10), "the rest ended when a build was asked for"
    with loaded._build_cv:             # let the asker go (no build runs here)
        loaded._completed = loaded._requested
        loaded._build_cv.notify_all()
    asker.join(10)
    resting.join(10)


def test_a_spliced_chat_keeps_its_prints_groups_and_an_exact_repeat_joins_its_group(
        store, writer, data_root: Path) -> None:
    """The moved chat's prints that the version held keep their labels, and
    a new prompt identical to one in another chat takes that one's label:
    only a new prompt merely similar to others waits for the warm build."""
    long = ("please run the full store series on the candidate branch tonight and send me the report "
            "with the numbers for every fault and the memory of the server at the end")
    make_chat(data_root, "ALPHA", "cc-00000001", [("2026-11-01T09:00:00", long, "ok")])
    make_chat(data_root, "BETA", "cc-00000002", [("2026-11-02T09:00:00", long + " please", "ok")])
    store.rebuild()
    q = "SELECT agent_id, at_ts, print, cluster FROM turn_prints"
    labels = {r[2]: r[3] for r in store._con.execute(q).fetchall()}
    assert len(set(labels.values()) - {""}) == 1, "the two prompts are one group"
    writer.write()
    make_chat(data_root, "BETA", "cc-00000002", [("2026-11-02T09:00:00", long + " please", "ok"),
                                                 ("2026-11-07T09:00:00", long, "again")])
    loaded = _fresh(data_root)
    assert dc.load(loaded)
    cold = ViewStore(data_root)
    assert _rows(loaded._con, q) == _rows(cold._con, q)


def test_a_command_typed_while_the_server_was_away_applies_at_the_start(store, writer, data_root: Path,
                                                                        monkeypatch) -> None:
    """The operator's case: a #easy typed in a chat while the server was
    down is applied when the restarted server first answers — the chat is
    spliced into the loaded version, not built with every other chat (the
    warm build is held here and never let go before the check)."""
    import threading
    from datetime import datetime, timedelta

    from fastapi.testclient import TestClient

    from backend import server
    from tests.conftest import make_task

    writer.stop()
    with TestClient(server.create_app(data_root=data_root, watch=True, run_monitor=False)) as client:
        task = make_task(client, "Typed while away", project="ALPHA")
    assert dc.pointed(data_root) is not None
    at = (datetime.now() + timedelta(seconds=2)).replace(microsecond=0).isoformat()
    make_chat(data_root, "ALPHA", "cc-00000001", [*_turns(3), (at, f"#easy {task}", "noted")])
    release, gave_up = threading.Event(), []
    real = ViewStore._derive

    def held(self, agents):
        if len(agents) > 1 and not release.wait(WARM_HOLD_S):   # the warm build: every chat
            gave_up.append(1)
        return real(self, agents)

    monkeypatch.setattr(ViewStore, "_derive", held)
    # The shipped delay: the start's command pass runs before the warm build
    # begins. A start that parsed every chat itself would block on the hold.
    monkeypatch.setattr(dc, "WARM_DELAY_S", 10.0)
    app = server.create_app(data_root=data_root, watch=True, run_monitor=False)
    try:
        with TestClient(app) as client:
            assert app.state.store.loaded_version is not None, "loaded, the chat spliced"
            listed = client.get("/api/tasks/easy", params={"project": "ALPHA"}).json()["tasks"]
            assert task in {row["id"] for row in listed}, "applied at the first answer"
            assert not gave_up
            release.set()
    finally:
        release.set()


# -- a write of the catalogue and the watcher -------------------------------


class Watched:
    """The server's own parts on an invented folder: the store, the watcher with the server's callback, the writer.
    ``builds`` holds the builds begun, ``at_write`` how many there were when each version began."""

    def __init__(self, root: Path, monkeypatch) -> None:
        from backend import server

        monkeypatch.setattr(dc, "QUIET_S", 1.0)         # longer than the watcher's own quiet
        monkeypatch.setattr(dc, "MIN_INTERVAL_S", 0.0)
        self.app = server.create_app(data_root=root, watch=False, run_monitor=False)
        self.store = self.app.state.store
        self.builds: list[bool] = []
        self.at_write: list[int] = []
        build, write = self.store._build_once, dc.DiskCatalogue._write

        def built() -> None:
            self.builds.append(self.store._next_build_full)
            build()

        def wrote(writer) -> int | None:
            self.at_write.append(len(self.builds))
            return write(writer)

        monkeypatch.setattr(self.store, "_build_once", built)
        monkeypatch.setattr(dc.DiskCatalogue, "_write", wrote)
        self.watchers = server._start_app_watchers(root, self.store, None)
        server._start_disk_catalogue(self.store)
        self.writer = self.store.disk_catalogue
        assert self.writer is not None

    def wait(self, done) -> bool:
        deadline = time.monotonic() + 30
        while not done() and time.monotonic() < deadline:
            time.sleep(0.02)
        return done()

    def stop(self) -> None:
        from backend import server

        for w in self.watchers:
            w.stop()
        server._stop_disk_catalogue(self.store)


@pytest.fixture
def watched(data_root: Path, monkeypatch):
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(2))
    parts = Watched(data_root, monkeypatch)
    yield parts
    parts.stop()


def test_a_write_of_the_catalogue_builds_nothing(watched, data_root: Path, monkeypatch) -> None:
    """Each version walked every file: its folder's events passed the watcher."""
    import asyncio
    import threading

    from backend import server

    assert watched.wait(lambda: watched.writer.written == 1), "the start's version"
    make_chat(data_root, "ALPHA", "cc-00000001", _turns(3))
    assert watched.wait(lambda: watched.writer.written == 2), "the watcher built the turn, the build was published"
    assert watched.at_write[1] > watched.at_write[0], "the watcher is alive"
    time.sleep(1.5)                                     # the watcher's quiet and a build, several times over
    assert len(watched.builds) == watched.at_write[1], "a build after the write began"

    # The planned walk keeps its own time: not before it is due, and then once, of every file.
    monkeypatch.setattr(server, "FULL_WALK_TICK_SECONDS", 0.01)
    before = len(watched.builds)

    async def planned() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(server._full_walk_loop(watched.app, stop, threading.Event()))
        await asyncio.sleep(0.3)
        assert len(watched.builds) == before, "not due yet"
        watched.store._last_full_walk -= ViewStore.FULL_WALK_EVERY_S
        for _ in range(3000):
            if len(watched.builds) > before:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await task

    asyncio.run(planned())
    assert watched.builds[before:] == [True]


def test_a_quiet_server_writes_no_second_version(watched) -> None:
    """A version is written for a change of the data, never for the version before it."""
    assert watched.wait(lambda: watched.writer.written == 1)
    time.sleep(4.0)                                     # the watcher's quiet, a build and the writer's quiet, twice over
    assert watched.writer.written == 1
    assert not watched.writer._dirty
