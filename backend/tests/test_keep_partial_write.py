"""A keep write (vision, rule, problem, entry point, publish card), by the
operator or an agent, guarded or not, that the system refuses partway (a
full disk) is undone: the files the record owns go back as they were, and a
row in a ledger other records write to is taken back alone, so another
record's write in between is never lost. «Nothing was written» is then
true, or the answer names what landed; and the same text sent again
completes a write left in part — the count, the version, the detail, the
author or log row (tk_109ea48c, after tk_bf6f841c's three rounds)."""

from __future__ import annotations

import builtins
import contextlib
import errno
import hashlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import csvio, file_safety, keeplib, mcp, publishlib
from backend import entrypointlib as E
from backend import server as _server
from backend.docs_md import read_detail
from backend.entities import ENTITIES
from backend.server import create_app
from tests.conftest import app_with_copied_data, choose_new_topic, moved_test_clock, prepared_test_data
from tests.test_mcp_tools_pass_the_gate import _GatedApi

AGENT = "cc-keepfa01"
TEXT = "## What\nThe invoices, one page."


# ---------------------------------------------------------------------------
# One project with a record of every keep lens
# ---------------------------------------------------------------------------

TURNS = [
    ("2026-11-01T10:00:00", "#vision Everything runs on the laptop.", "ok"),
    ("2026-11-01T10:01:00", "#rule Never install packages without asking.", "ok"),
    ("2026-11-01T10:02:00", "#problem The build is red on main.", "ok"),
    ("2026-11-01T10:03:00", "#vision Nothing leaves the machine.", "ok"),
    ("2026-11-01T10:03:30", "#rule Keep each commit to one feature.", "ok"),
    ("2026-11-01T10:04:00", "#publish The task window sends only what changed.", "ok"),
    ("2026-11-01T10:05:00", "#publish Cores keep the parts of the program in view.", "ok"),
    ("2026-11-01T10:06:00", "#entrypoint the install film", "ok"),
    ("2026-11-01T10:07:00", "#problem The billing export omits the amount.", "ok"),
]


@pytest.fixture(scope="module")
def kept_records(tmp_path_factory):
    root = tmp_path_factory.mktemp("kept-records") / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    with moved_test_clock(), pytest.MonkeyPatch.context() as patch:
        patch.setenv("SP_EXAMPLES", "0")
        with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
            store = c.app.state.store  # type: ignore[attr-defined]
            film = choose_new_topic(store, root, "alpha", AGENT, TURNS, name="Install film")
            more = [*TURNS, ("2026-11-01T10:08:00", "ok", "ok"),
                    ("2026-11-01T10:09:00", "#entrypoint billing dashboard invoices", "ok")]
            bill = choose_new_topic(store, root, "alpha", AGENT, more, name="Billing dashboard")
            keeplib.adopt(store)
            store.rebuild()
            ids: dict[str, list[str]] = {"entrypoint": [film, bill]}
            for kind in ("vision", "rule", "problem", "publish"):
                ids[kind] = [r["id"] for r in store.query(
                    f"SELECT id FROM {ENTITIES[kind].view} WHERE source = 'captured' ORDER BY source_turn")]
    return prepared_test_data(root), ids


@pytest.fixture()
def world(tmp_path: Path, monkeypatch, kept_records):
    prepared, ids = kept_records
    root = tmp_path / "data"
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {"project": "alpha", "agent_id": AGENT})
    with TestClient(app_with_copied_data(prepared, root)) as c:
        tr = mcp.Translator(_GatedApi(c), cwd=str(root))
        tr.ensure()
        yield tr, c, root, ids


def _answer(r) -> Any:
    if r.status_code >= 400:
        raise mcp.ApiError(f"{r.status_code}: {r.json().get('detail')}")
    return r.json()


# A writer: (lens, who). Guarded: an agent's entry point write.
WRITERS = [("vision", "operator"), ("vision", "agent"), ("rule", "operator"), ("problem", "agent"),
           ("entrypoint", "operator"), ("entrypoint", "agent"), ("publish", "operator"), ("publish", "agent")]
LEDGER = {"entrypoint": E.AUTHORS_FILE, "publish": publishlib.WRITES_FILE}


def _write(world, kind: str, who: str, i: int, text: str = TEXT) -> Any:
    tr, c, _root, ids = world
    rid = ids[kind][i]
    if kind == "publish":
        if who == "operator":
            return _answer(c.post(f"/api/publishing/cards/{rid}/write", json={"actor": "operator", "text": text}))
        return tr.api.post(f"/api/publishing/cards/{rid}/write", {"agent_id": AGENT, "text": text})
    if who == "operator":
        return _answer(c.post(f"/api/{ENTITIES[kind].list_key}/{rid}/interpretation",
                              json={"actor": "operator", "text": text}))
    return tr.call("interpret", {"lens": kind, "id": rid, "text": text})


def _ledger_rows(root: Path, kind: str, rid: str) -> list[tuple[str, bool]]:
    """This record's rows in its ledger: (n, whole)."""
    if kind not in LEDGER:
        return []
    key = "entrypoint_id" if kind == "entrypoint" else "card_id"
    need = ("id", key, "n", "at", "agent_id" if kind == "entrypoint" else "actor")
    return sorted((str(r.get("n")), all(str(r.get(k) or "").strip() for k in need))
                  for r in csvio.read_rows(root / LEDGER[kind]) if r.get(key) == rid)


def _state(world, kind: str, i: int) -> dict:
    _tr, c, root, ids = world
    rid = ids[kind][i]
    row = next(r for r in csvio.read_rows(root / ENTITIES[kind].csv) if r.get("id") == rid)
    return {"count": str(row.get("versions_n") or "0"),
            "versions": [v.text for v in keeplib.read_versions(c.app.state.store, rid)],  # type: ignore[attr-defined]
            "detail": (read_detail(root, str(row.get("md_ref") or ""))[0] or "").strip(),
            "ledger": _ledger_rows(root, kind, rid)}


def _whole(kind: str, text: str = TEXT, n: int = 1) -> dict:
    return {"count": str(n), "versions": [text] if n == 1 else None, "detail": text,
            "ledger": [(str(n), True)] if kind in LEDGER else []}


def _bytes(root: Path) -> dict[str, str]:
    """Every file under the data root by its content, logs and locks aside."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.endswith(".lock") and "logs" not in p.relative_to(root).parts}


# ---------------------------------------------------------------------------
# A full disk at one step, in one of three ways
# ---------------------------------------------------------------------------


def _full(*_a, **_k):
    raise OSError(errno.ENOSPC, "No space left on device")


class _Torn:
    """A file whose first write lands half, then the disk is full."""

    def __init__(self, fh) -> None:
        self.fh = fh

    def write(self, s):
        self.fh.write(s[: len(s) // 2])
        self.fh.flush()
        _full()

    def __getattr__(self, name):
        return getattr(self.fh, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.fh.close()
        return False


def _target(world, kind: str, i: int, step: str) -> str:
    _tr, _c, root, ids = world
    rid = ids[kind][i]
    row = next(r for r in csvio.read_rows(root / ENTITIES[kind].csv) if r.get("id") == rid)
    return {"version": Path(keeplib.versions_ref(rid)).name, "detail": Path(str(row.get("md_ref"))).name,
            "ledger": LEDGER.get(kind, ""), "count": Path(ENTITIES[kind].csv).name}[step]


def _fault(m, name: str, mode: str, once: bool = False, *, code: int = errno.ENOSPC) -> dict:
    """A full disk on the file ``name``: ``clean``, refused before a byte;
    ``torn``, half the bytes land; ``tmp``, the temp file is whole and the
    rename is refused (the temp is left: what the product does with it is
    tested). ``once``: only the first write of that file fails."""
    fired = {"n": 0, "thread": None}

    def refuse() -> None:
        raise OSError(code, os.strerror(code))

    def fire() -> bool:
        if once and fired["n"]:
            return False
        fired["n"] += 1
        fired["thread"] = threading.get_ident()
        return True

    if mode == "tmp":
        real_replace = file_safety.replace_file

        def replace(src, dst, *a, **k):
            if Path(dst).name == name and fire():
                refuse()
            return real_replace(src, dst, *a, **k)
        m.setattr(file_safety, "replace_file", replace)
        return fired
    real_mkstemp, real_fdopen, real_open = tempfile.mkstemp, os.fdopen, builtins.open
    fds: set[int] = set()

    def mkstemp(*a, **k):
        if str(k.get("prefix") or "") == f".{name}." and fire():
            if mode == "clean":
                refuse()
            fd, p = real_mkstemp(*a, **k)
            fds.add(fd)
            return fd, p
        return real_mkstemp(*a, **k)

    def fdopen(fd, *a, **k):
        fh = real_fdopen(fd, *a, **k)
        return _Torn(fh) if fd in fds else fh

    def open_(file, mode_="r", *a, **k):
        if Path(str(file)).name in (name, name + ".tmp") and any(ch in mode_ for ch in "wa") and fire():
            if mode == "clean":
                refuse()
            return _Torn(real_open(file, mode_, *a, **k))
        return real_open(file, mode_, *a, **k)
    m.setattr(tempfile, "mkstemp", mkstemp)
    m.setattr(os, "fdopen", fdopen)
    m.setattr(csvio, "open", open_, raising=False)
    return fired


def _cases() -> list[tuple[str, str, str, str]]:
    out = []
    for kind, who in WRITERS:
        for step in ("version", "detail", "ledger", "count"):
            if step == "ledger" and kind not in LEDGER:
                continue
            for mode in ("clean", "torn", "tmp"):
                if step == "ledger" and mode == "tmp":
                    continue            # an append renames nothing
                out.append((kind, who, step, mode))
    return out


@pytest.mark.parametrize("kind,who,step,mode", _cases())
def test_a_full_disk_at_any_step_writes_nothing_and_the_retry_completes(world, monkeypatch, kind, who, step,
                                                                        mode) -> None:
    _tr, _c, root, _ids = world
    before, files = _state(world, kind, 0), _bytes(root)
    with monkeypatch.context() as m:
        fired = _fault(m, _target(world, kind, 0, step), mode)
        with pytest.raises(mcp.ApiError, match="507") as got:
            _write(world, kind, who, 0)
        assert fired["n"]
    assert "nothing was written" in str(got.value)
    assert _state(world, kind, 0) == before
    assert _bytes(root) == files
    _write(world, kind, who, 0)
    assert _state(world, kind, 0) == _whole(kind)


def test_the_operators_vision_on_a_full_disk_at_the_detail_then_the_retry(world, monkeypatch) -> None:
    """The unguarded repro (tk_bf6f841c round 1): 507 «nothing was written»
    while the version file was there; the retry answered 200 over count 0."""
    _tr, _c, root, _ids = world
    files = _bytes(root)
    with monkeypatch.context() as m:
        _fault(m, _target(world, "vision", 0, "detail"), "clean")
        with pytest.raises(mcp.ApiError, match="507.*nothing was written"):
            _write(world, "vision", "operator", 0)
    assert _bytes(root) == files
    _write(world, "vision", "operator", 0)
    assert _state(world, "vision", 0) == _whole("vision")


@pytest.mark.parametrize("kind,who", WRITERS)
@pytest.mark.parametrize("code,status", [(errno.ENOSPC, 507), (errno.EIO, 500)])
def test_a_write_that_cannot_be_undone_names_what_landed_and_the_retry_completes(world, monkeypatch, kind,
                                                                                 who, code, status) -> None:
    """The disk fills at the count and stays full, and the folder takes no
    hard links: the detail document (it was there before) cannot be put
    back, so the answer names it instead of «nothing was written»."""
    with monkeypatch.context() as m:
        fired = _fault(m, _target(world, kind, 0, "count"), "clean", code=code)
        real_mkstemp = tempfile.mkstemp

        def full_from_then(*a, **k):
            if fired["n"]:
                _full()
            return real_mkstemp(*a, **k)

        def no_links(*_a, **_k):
            raise OSError(errno.EPERM, "Operation not permitted")
        m.setattr(tempfile, "mkstemp", full_from_then)
        m.setattr(os, "link", no_links)
        with pytest.raises(mcp.ApiError, match=str(status)) as got:
            _write(world, kind, who, 0)
    said = str(got.value)
    assert "nothing was written" not in said and "was written in part (the detail document landed" in said
    assert _state(world, kind, 0)["count"] == "0"
    _write(world, kind, who, 0)
    assert _state(world, kind, 0) == _whole(kind)


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EIO])
def test_a_recovery_link_cleanup_error_does_not_refuse_a_committed_write(world, monkeypatch, caplog, code) -> None:
    _tr, _c, root, _ids = world
    kind = "entrypoint"
    detail = next(root.rglob(_target(world, kind, 0, "detail")))
    old = detail.read_bytes()
    unlink = Path.unlink

    def refuse_cleanup(path, *args, **kwargs):
        if path.name.startswith(f".{detail.name}.") and path.suffix == ".keep" and path.exists():
            raise OSError(code, os.strerror(code))
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", refuse_cleanup)
        _write(world, kind, "agent", 0)
    assert _state(world, kind, 0) == _whole(kind)
    (recovery,) = detail.parent.glob(f".{detail.name}.*.keep")
    assert recovery.read_bytes() == old
    assert recovery.name in caplog.text
    snapshot = _bytes(root)
    _write(world, kind, "agent", 0)
    assert _bytes(root) == snapshot


def test_a_refused_rollback_retains_and_names_its_recovery_link(world, monkeypatch) -> None:
    _tr, _c, root, _ids = world
    kind = "entrypoint"
    detail = next(root.rglob(_target(world, kind, 0, "detail")))
    old = detail.read_bytes()
    replace = os.replace

    def refuse_restore(src, dst, *args, **kwargs):
        if Path(src).suffix == ".keep" and Path(dst) == detail:
            raise OSError(errno.EIO, "the old detail could not be put back")
        return replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as m:
        _fault(m, _target(world, kind, 0, "count"), "clean")
        m.setattr(os, "replace", refuse_restore)
        with pytest.raises(mcp.ApiError, match="507.*the detail document landed") as got:
            _write(world, kind, "agent", 0)
    (recovery,) = detail.parent.glob(f".{detail.name}.*.keep")
    assert recovery.read_bytes() == old
    assert recovery.name in str(got.value)
    assert _state(world, kind, 0) == {"count": "0", "versions": [], "detail": TEXT, "ledger": []}
    _write(world, kind, "agent", 0)
    assert _state(world, kind, 0) == _whole(kind)
    assert recovery.read_bytes() == old


@pytest.mark.parametrize("left", ["version", "version+detail", "version+detail+ledger"])
@pytest.mark.parametrize("kind,who", WRITERS)
def test_a_retry_of_the_same_text_completes_a_write_left_in_part(world, kind, who, left) -> None:
    """A write left in part by a kill: the same text finishes it."""
    _tr, c, root, ids = world
    store = c.app.state.store  # type: ignore[attr-defined]
    rid = ids[kind][0]
    row = next(r for r in csvio.read_rows(root / ENTITIES[kind].csv) if r.get("id") == rid)
    v = keeplib.Version(n=1, at="2611-30 01:00", how="edited", note="", text=TEXT)
    keeplib.atomic_write(root / keeplib.versions_ref(rid), keeplib.render_doc(
        f"---\nid: {rid}\nkind: {kind}\n---\n", [v]))
    if "detail" in left:
        _l2, l3, l4 = read_detail(root, str(row.get("md_ref") or ""))
        fields = {k: val for k, val in row.items() if k != "id" and val not in (None, "")}
        keeplib.atomic_write(root / str(row["md_ref"]), keeplib.build_detail(
            {**fields, "versions_n": 1, "l2": TEXT, "l3": l3, "l4": l4}, rid))
    if "ledger" in left:
        if kind == "entrypoint":
            E.note_version(store, rid, 1, v.at, AGENT, "")
        elif kind == "publish":
            csvio.append_row(root / publishlib.WRITES_FILE, publishlib.PUBLISH_WRITE_COLUMNS, {
                "id": f"{rid}#text#1", "card_id": rid, "part": "text", "n": "1",
                "at": "2026-11-30T01:00:00", "actor": "operator", "note": ""})
    assert _state(world, kind, 0)["count"] == "0"
    _write(world, kind, who, 0)
    assert _state(world, kind, 0) == _whole(kind)


@pytest.mark.parametrize("kind,who", WRITERS)
def test_the_same_text_on_a_whole_record_writes_nothing(world, kind, who) -> None:
    _tr, _c, root, _ids = world
    _write(world, kind, who, 0)
    files = _bytes(root)
    _write(world, kind, who, 0)
    assert _bytes(root) == files


# ---------------------------------------------------------------------------
# A shared ledger goes back as it was, whatever it held
# ---------------------------------------------------------------------------


def _ledgers(cols: list[str]) -> dict[str, str | None]:
    head = ",".join(cols)
    other = ",".join(["zz_other#1", "zz_other", "1", "2611-01 10:00", "cc-other01"]
                     + [""] * (len(cols) - 5))
    torn = ",".join(["zz_other#2", "zz_other", "2"])
    return {"absent": None, "empty": "", "header only": head + "\n", "clean rows": f"{head}\n{other}\n",
            "torn last row": f"{head}\n{other}\n{torn}", "no trailing newline": f"{head}\n{other}"}


LEDGER_STATES = ("absent", "empty", "header only", "clean rows", "torn last row", "no trailing newline")
COLS = {"entrypoint": list(E.ENTRYPOINT_VERSION_COLUMNS), "publish": list(publishlib.PUBLISH_WRITE_COLUMNS)}
LEDGER_WRITERS = [(k, w) for k, w in WRITERS if k in LEDGER]


def _seed(root: Path, kind: str, text: str | None) -> None:
    path = root / LEDGER[kind]
    if text is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(text.encode("utf-8"))


@pytest.mark.parametrize("ledger", ("absent", "torn"))
@pytest.mark.parametrize("kind,who", LEDGER_WRITERS)
def test_identical_text_completes_its_missing_or_torn_ledger_row(world, kind, who, ledger) -> None:
    _tr, _c, root, ids = world
    _write(world, kind, who, 0)
    rid = ids[kind][0]
    version = root / keeplib.versions_ref(rid)
    version_bytes = version.read_bytes()
    if ledger == "absent":
        _seed(root, kind, None)
    else:
        cells = [f"{rid}#1", rid, "1"] if kind == "entrypoint" else [f"{rid}#text#1", rid, "text", "1"]
        _seed(root, kind, ",".join(COLS[kind]) + "\n" + ",".join(cells))
    _write(world, kind, who, 0)
    assert _state(world, kind, 0) == _whole(kind)
    assert version.read_bytes() == version_bytes


@pytest.mark.parametrize("kind,who", LEDGER_WRITERS)
def test_a_torn_append_that_cannot_be_cut_back_names_the_ledger(world, monkeypatch, kind, who) -> None:
    _tr, _c, root, _ids = world
    path = root / LEDGER[kind]
    _seed(root, kind, ",".join(COLS[kind]) + "\n")
    before = path.read_bytes()
    with monkeypatch.context() as m:
        _fault(m, path.name, "torn", once=True)
        truncate = os.truncate

        def refuse_cutback(file, length):
            if Path(file) == path:
                _full()
            return truncate(file, length)

        m.setattr(os, "truncate", refuse_cutback)
        with pytest.raises(mcp.ApiError, match="507") as got:
            _write(world, kind, who, 0)
    assert path.read_bytes() != before
    assert "nothing was written" not in str(got.value)
    assert ("author row" if kind == "entrypoint" else "write log row") in str(got.value)


@pytest.mark.parametrize("mode", ("clean", "torn", "tmp"))
@pytest.mark.parametrize("state", LEDGER_STATES)
@pytest.mark.parametrize("kind,who", LEDGER_WRITERS)
def test_a_refusal_after_the_ledger_row_puts_any_ledger_back_byte_for_byte(world, monkeypatch, kind, who,
                                                                            state, mode) -> None:
    _tr, _c, root, _ids = world
    _seed(root, kind, _ledgers(COLS[kind])[state])
    files = _bytes(root)
    with monkeypatch.context() as m:
        _fault(m, _target(world, kind, 0, "count"), mode)
        with pytest.raises(mcp.ApiError, match="507.*nothing was written"):
            _write(world, kind, who, 0)
    assert _bytes(root) == files
    _write(world, kind, who, 0)
    assert _state(world, kind, 0) == _whole(kind)


@pytest.mark.parametrize("mode", ("clean", "torn", "tmp"))
@pytest.mark.parametrize("state", LEDGER_STATES)
@pytest.mark.parametrize("who", ("operator", "agent"))
def test_a_retry_over_a_torn_author_row_refused_again_puts_the_ledger_back(world, monkeypatch, who, state,
                                                                            mode) -> None:
    """critic-a's case: this version's author row torn (no newline), the
    record otherwise in; the retry repairs the row, the count is refused:
    the ledger is back as it was, torn row and all; the next retry is whole."""
    _tr, c, root, ids = world
    eid = ids["entrypoint"][0]
    row = E.entry_of(c.app.state.store, eid) or {}  # type: ignore[attr-defined]
    v = keeplib.Version(n=1, at="2611-30 01:00", how="interpreted", note="", text=TEXT)
    keeplib.atomic_write(root / keeplib.versions_ref(eid), keeplib.render_doc(
        f"---\nid: {eid}\nkind: entrypoint\n---\n", [v]))
    _l2, l3, l4 = read_detail(root, str(row.get("md_ref") or ""))
    fields = {k: val for k, val in row.items() if k != "id" and val not in (None, "")}
    keeplib.atomic_write(root / str(row["md_ref"]), keeplib.build_detail(
        {**fields, "versions_n": 1, "l2": TEXT, "l3": l3, "l4": l4}, eid))
    E._rewrite_entry(c.app.state.store, eid, {"versions_n": "1"})  # type: ignore[attr-defined]
    head = ",".join(COLS["entrypoint"])
    start = _ledgers(COLS["entrypoint"])[state] or head
    _seed(root, "entrypoint", (start if start.endswith("\n") else start + "\n") + f"{eid}#1,{eid},1")
    assert _state(world, "entrypoint", 0)["ledger"] == [("1", False)]
    files = _bytes(root)
    with monkeypatch.context() as m:
        fired = _fault(m, _target(world, "entrypoint", 0, "count"), mode)
        if who == "agent":
            with pytest.raises(mcp.ApiError, match="507.*nothing was written"):
                _write(world, "entrypoint", who, 0)
        else:
            # The operator's commit leaves a count that is right as it is:
            # the table is not written, so nothing is refused.
            _write(world, "entrypoint", who, 0)
            assert not fired["n"]
    if who == "agent":
        assert _bytes(root) == files
        _write(world, "entrypoint", who, 0)
    assert _state(world, "entrypoint", 0) == _whole("entrypoint")


# ---------------------------------------------------------------------------
# Another record's write while a refused write is taken back (critic-a,
# msg_bb864371): it is never lost
# ---------------------------------------------------------------------------


def _a_then_b(world, monkeypatch, kind: str, who: str) -> dict[str, Any]:
    """critic-a's interleaving, seen from outside: A's count is refused
    (once); right after A lets go of the table's lock, A waits; B — another
    record — writes (200); then A goes on, taking back what it wrote. Only
    the answer, the files and the retry are looked at."""
    lens_lock = Path(ENTITIES[kind].csv).name + ".lock"
    paused, go = threading.Event(), threading.Event()
    real_flock = csvio.acquire_flock

    @contextlib.contextmanager
    def flock(path, *args, **kwargs):
        try:
            with real_flock(path, *args, **kwargs) as fh:
                yield fh
        finally:
            if (threading.get_ident() == fired["thread"] and not paused.is_set()
                    and Path(path).name == lens_lock):
                paused.set()
                assert go.wait(20)      # A, refused, the table's lock let go: B writes now

    said: dict[str, Any] = {}

    def a() -> None:
        try:
            _write(world, kind, who, 0)
            said["a"] = "200"
        except mcp.ApiError as exc:
            said["a"] = str(exc)

    with monkeypatch.context() as m:
        fired = _fault(m, _target(world, kind, 0, "count"), "tmp", once=True)
        m.setattr(csvio, "acquire_flock", flock)
        t = threading.Thread(target=a, daemon=True)
        t.start()
        try:
            for _ in range(400):
                if paused.wait(0.05) or not t.is_alive():
                    break
            assert paused.is_set(), "A must reach the barrier after its count write fails"
            said["b"] = _write(world, kind, who, 1, text="## What\nAnother record.")
            assert t.is_alive(), "B must commit before A resumes its rollback"
        finally:
            go.set()
            t.join(20)
    assert not t.is_alive() and fired["n"] == 1
    return said


@pytest.mark.parametrize("state", LEDGER_STATES)
@pytest.mark.parametrize("kind,who", LEDGER_WRITERS)
def test_another_records_write_during_the_undo_is_never_lost(world, monkeypatch, kind, who, state) -> None:
    _tr, _c, root, ids = world
    _seed(root, kind, _ledgers(COLS[kind])[state])
    before = _state(world, kind, 0)
    said = _a_then_b(world, monkeypatch, kind, who)
    # A's answer is true: nothing of A is left; B is whole.
    assert "507" in said["a"] and "nothing was written" in said["a"]
    assert _state(world, kind, 0) == before
    assert _state(world, kind, 1) == _whole(kind, "## What\nAnother record.")
    # The ledger holds what it held and B's row: what B alone would have made of it.
    rows = csvio.read_rows(root / LEDGER[kind])
    assert [r["id"] for r in rows if not r["id"].startswith("zz_")] == [
        f"{ids[kind][1]}#1" if kind == "entrypoint" else f"{ids[kind][1]}#text#1"]


@pytest.mark.parametrize("kind,who", LEDGER_WRITERS)
def test_a_repair_that_moves_another_writers_row_preserves_both_rows(world, monkeypatch, kind, who) -> None:
    _tr, _c, root, ids = world
    other = "## What\nAnother record."
    _write(world, kind, who, 1, text=other)
    rid = ids[kind][1]
    cells = [f"{rid}#1", rid, "1"] if kind == "entrypoint" else [f"{rid}#text#1", rid, "text", "1"]
    _seed(root, kind, ",".join(COLS[kind]) + "\n" + ",".join(cells))

    said = _a_then_b(world, monkeypatch, kind, who)
    assert "507" in said["a"] and "was written in part" in said["a"]
    assert ("author row" if kind == "entrypoint" else "write log row") in said["a"]
    assert _state(world, kind, 1) == _whole(kind, other)
    assert _state(world, kind, 0) == {"count": "0", "versions": [], "detail": "", "ledger": [("1", True)]}

    _write(world, kind, who, 0)
    assert _state(world, kind, 0) == _whole(kind)
    assert _state(world, kind, 1) == _whole(kind, other)


@pytest.mark.parametrize("kind,who", WRITERS)
def test_another_records_count_during_the_undo_is_never_lost(world, monkeypatch, kind, who) -> None:
    """The lens table: A's count is refused, A takes its files back while B,
    another record of the same table, writes its count; B's count stays."""
    before = _state(world, kind, 0)
    said = _a_then_b(world, monkeypatch, kind, who)
    assert "507" in said["a"] and "nothing was written" in said["a"]
    assert _state(world, kind, 0) == before
    assert _state(world, kind, 1) == _whole(kind, "## What\nAnother record.")


_STAMP = re.compile(r"\d{6}-\d{4}(?=__)|\d{4}-\d{2} \d{2}:\d{2}|"
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?|\b\d{2}:\d{2}\b")


def _dump(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_file() and not p.name.endswith(".lock") and "logs" not in rel.parts and p.name != "operator.token":
            out[_STAMP.sub("<t>", str(rel))] = _STAMP.sub("<t>", p.read_bytes().decode("utf-8"))
    return out


def test_success_dump(world) -> None:
    """Writes a dump of a run of successful writes (every writer, a new
    text, the same text, a changed text), on ledgers holding another
    entry's torn row, to $KEEP_DUMP when set: compared against master by
    hand (the success path is byte for byte master's)."""
    _tr, _c, root, _ids = world
    for kind in LEDGER:
        _seed(root, kind, _ledgers(COLS[kind])["torn last row"])
    answers = []
    for kind, who in WRITERS:
        for text in (TEXT, TEXT, TEXT + "\nTwo.", TEXT + "\nTwo."):
            answers.append([kind, who, _write(world, kind, who, 0, text=text)])
    # Another record's torn row stays as it was: only appended after.
    for kind in LEDGER:
        assert (root / LEDGER[kind]).read_text(encoding="utf-8").startswith(
            _ledgers(COLS[kind])["torn last row"] + "\n")
    out = os.environ.get("KEEP_DUMP")
    if out:
        said = _STAMP.sub("<t>", json.dumps(answers, indent=1, sort_keys=True))
        Path(out).write_text(json.dumps({"files": _dump(root), "answers": said}, indent=1, sort_keys=True))
