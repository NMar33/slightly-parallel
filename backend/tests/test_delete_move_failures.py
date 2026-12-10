"""A failure at any step of a project delete or a chat move (tk_12279f82).

- Project delete: rule 2's leave rows are written first (a leave needs the
  project to exist). A failure at any later step that leaves the project in
  place gives every agent that left it its membership back (the ledger is
  append-only: a ``join`` «project delete refused» after the leave), and
  the failure is a ``DeleteRefused`` whose line names what is left in the
  trash.
- Chat move: it writes no leave row; its only ledger row (``moved``) comes
  last. A failure at any step is a ``MoveRefused`` whose line names where
  the original and any copy are and what is in the trash.
- A second run after a failure doubles nothing.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import chatmove, chatstore, csvio
from backend import membership_fold as mf
from backend import memberships, project_admin
from backend.csvio import append_row
from backend.db import ViewStore
from backend.entities import ENTITIES
from backend.server import create_app
from tests.conftest import make_chat

A = "cc-aaaa1111"   # starts in ALPHA (the chat that moves)
B = "cc-bbbb2222"   # starts in BETA, joined ALPHA
C = "cc-cccc3333"   # starts in GAMMA, joined ALPHA
TURNS = [("2026-11-20T10:00:00", "start", "started"), ("2026-11-20T10:05:00", "go on", "done")]
ORIGIN = {A: "ALPHA", B: "BETA", C: "GAMMA"}


def age(folder: Path) -> None:
    when = time.time() - 600
    for p in folder.rglob("*"):
        os.utime(p, (when, when))


@pytest.fixture()
def root(data_root: Path) -> Path:
    (data_root / "projects" / "GAMMA").mkdir(parents=True)
    make_chat(data_root, "ALPHA", A, TURNS)
    make_chat(data_root, "BETA", B, TURNS)
    make_chat(data_root, "GAMMA", C, TURNS)
    age(chatstore.folder(data_root, "ALPHA", A))
    # More than one rename for the delete: a task's document, versions, evidence.
    task = ENTITIES["task"]
    append_row(data_root / task.csv, task.columns,
               {"id": "tk_alpha_doc", "project": "ALPHA", "title": "With a document", "status": "todo",
                "md_ref": "task_details/tk_alpha_doc.md"})
    for rel in ("task_details/tk_alpha_doc.md", "kept_versions/tk_alpha_doc.md",
                "task_evidence/tk_alpha_doc/shot.png", "task_story/tk_alpha_doc/prompt.md"):
        (data_root / rel).parent.mkdir(parents=True, exist_ok=True)
        (data_root / rel).write_text("x\n", encoding="utf-8")
    return data_root


def ledger(root: Path) -> list[tuple[str, str, str, str]]:
    rows, _ = mf.read(root / mf.LEDGER)
    return [(x["agent_id"], x["op"], x["project"], x["value"]) for x in rows]


def members(root: Path, agent: str) -> list[str]:
    return mf.load(root, memberships.existing_codes(root), {agent: ORIGIN[agent]}).members(agent)


def trash_folders(root: Path, prefix: str) -> list[Path]:
    t = root / project_admin.TRASH_DIR
    return sorted(p for p in t.glob(f"{prefix}*") if p.is_dir()) if t.exists() else []


# ---------------------------------------------------------------------------
# Project delete
# ---------------------------------------------------------------------------

def _boom(*_a, **_k):
    raise RuntimeError("the machine went down")


def _second_leave_fails(m: pytest.MonkeyPatch) -> None:
    real = memberships.write
    seen = []

    def write(root_, agent, op, *a, **k):
        if op == "leave":
            seen.append(agent)
            if len(seen) == 2:
                raise RuntimeError("the machine went down")
        return real(root_, agent, op, *a, **k)

    m.setattr(memberships, "write", write)


def _nth_rename_crashes(n: int):
    def patch(m: pytest.MonkeyPatch) -> None:
        real = project_admin._Renames.move
        seen = []

        def move(self, src, rel):
            if src is not None and (src.exists() or src.is_symlink()):
                seen.append(rel)
                if len(seen) == n:
                    raise RuntimeError("the machine went down")
            return real(self, src, rel)

        m.setattr(project_admin._Renames, "move", move)
    return patch


def _trash_mkdir_fails(m: pytest.MonkeyPatch) -> None:
    real = Path.mkdir

    def mkdir(self, *a, **k):
        if project_admin.TRASH_DIR in self.parts and self.name.startswith("ALPHA-"):
            raise PermissionError(13, "Access is denied", str(self))
        return real(self, *a, **k)

    m.setattr(Path, "mkdir", mkdir)


def _marker_write_and_cleanup_fail(m: pytest.MonkeyPatch) -> None:
    touch, unlink = Path.touch, Path.unlink

    def fail_after_touch(path, *args, **kwargs):
        touch(path, *args, **kwargs)
        if path.suffix == ".unfinished":
            _boom()

    def refuse_cleanup(path, *args, **kwargs):
        if path.suffix == ".unfinished":
            raise PermissionError(13, "Access is denied", str(path))
        return unlink(path, *args, **kwargs)

    m.setattr(Path, "touch", fail_after_touch)
    m.setattr(Path, "unlink", refuse_cleanup)


#: Each step after the first leave row, made to fail once.
DELETE_STEPS = {
    "second-leave": _second_leave_fails,
    "unfinished-lookup": lambda m: m.setattr(project_admin, "_unfinished", _boom),
    "trash-stamp": lambda m: m.setattr(project_admin, "trash_stamp", _boom),
    "trash-mkdir": _trash_mkdir_fails,
    "renames-init": lambda m: m.setattr(project_admin, "_Renames", _boom),
    "first-rename": _nth_rename_crashes(1),
    "third-rename": _nth_rename_crashes(3),
    "marker": lambda m: m.setattr(project_admin, "_marker", _boom),
    "marker-cleanup": _marker_write_and_cleanup_fail,
    "ledger-phase": lambda m: m.setattr(project_admin, "_delete_project_data", _boom),
}


def _joined(root: Path) -> None:
    for agent in (B, C):
        memberships.write(root, agent, "join", "ALPHA")


@pytest.mark.parametrize("step", list(DELETE_STEPS))
def test_a_delete_failing_at_any_step_leaves_no_stray_leave_and_names_the_trash(
        root: Path, monkeypatch, step: str) -> None:
    _joined(root)
    with monkeypatch.context() as m:
        DELETE_STEPS[step](m)
        with pytest.raises(project_admin.DeleteRefused) as got:
            project_admin.delete_project_data(ViewStore(data_root=root), "ALPHA")
    detail = got.value.detail
    assert "\n" not in detail, detail
    assert "the machine went down" in detail or "Access is denied" in detail, detail
    assert "trash" in detail, detail
    assert got.value.__cause__ is not None or step in ("marker", "ledger-phase")
    if (root / "projects" / "ALPHA").is_dir():
        # The project is still there: every agent that left it is back in it.
        assert "ALPHA" in members(root, B) and "ALPHA" in members(root, C), ledger(root)
        assert "nothing deleted" in detail, detail
        assert not trash_folders(root, "ALPHA-"), trash_folders(root, "ALPHA-")
    else:
        # The files went to the trash: the leaves stand, the folder is named.
        folders = trash_folders(root, "ALPHA-")
        assert len(folders) == 1 and str(folders[0]) in detail, detail


@pytest.mark.parametrize("step", list(DELETE_STEPS))
def test_a_second_delete_after_a_failure_doubles_nothing(root: Path, monkeypatch, step: str) -> None:
    _joined(root)
    with monkeypatch.context() as m:
        DELETE_STEPS[step](m)
        with pytest.raises(project_admin.DeleteRefused):
            project_admin.delete_project_data(ViewStore(data_root=root), "ALPHA")
    before = ledger(root)
    out = project_admin.delete_project_data(ViewStore(data_root=root), "ALPHA")
    added = ledger(root)[len(before):]
    left_now = [r for r in added if r[1] == "leave"]
    # One leave per agent that was still a member, never a second one.
    assert sorted(r[0] for r in left_now) == sorted(out.get("left", [])), added
    assert all(r[1] == "leave" for r in added), added
    # Without its marker the retry cannot tell the first folder is its own:
    # the files stay in the first, the rows go to a second (named in the line;
    # the same one when both runs fall in the same second).
    assert len(trash_folders(root, "ALPHA-")) in ((1, 2) if step == "marker" else (1,))
    assert not (root / "projects" / "ALPHA").exists()
    assert members(root, B) == ["BETA"] and members(root, C) == ["GAMMA"]
    leaves = [r for r in ledger(root) if r[1] == "leave"]
    joins_back = [r for r in ledger(root) if r[3] == project_admin.REJOINED]
    assert len(leaves) == 2 + len(joins_back), ledger(root)


def test_the_api_names_the_trash_when_a_delete_fails(root: Path, monkeypatch) -> None:
    _joined(root)
    with TestClient(create_app(data_root=root, watch=False)) as c:
        with monkeypatch.context() as m:
            _nth_rename_crashes(2)(m)
            r = c.post("/api/setup/delete-data", json={"project_code": "ALPHA", "confirm": "ALPHA"})
        assert r.status_code == 500, r.text
        detail = r.json()["detail"]
        assert "the machine went down" in detail and "trash" in detail and "nothing deleted" in detail, detail
        assert "ALPHA" in members(root, B) and "ALPHA" in members(root, C)
        r = c.post("/api/setup/delete-data", json={"project_code": "ALPHA", "confirm": "ALPHA"})
        assert r.status_code == 200, r.text


def test_a_rollback_that_leaves_files_in_the_trash_names_each(root: Path, monkeypatch) -> None:
    _joined(root)
    real = os.rename

    def no_way_back(a, b, *rest, **kw):
        if project_admin.TRASH_DIR in Path(a).parts:
            raise PermissionError(13, "Access is denied", str(a))
        return real(a, b, *rest, **kw)

    with monkeypatch.context() as m:
        _nth_rename_crashes(3)(m)
        m.setattr(os, "rename", no_way_back)
        with pytest.raises(project_admin.DeleteRefused) as got:
            project_admin.delete_project_data(ViewStore(data_root=root), "ALPHA")
    detail = got.value.detail
    assert got.value.status == 500 and "nothing deleted" not in detail, detail
    assert "projects/ALPHA" in detail and str(root / project_admin.TRASH_DIR) in detail, detail
    # The project folder is stuck in the trash: no join can be written, and the line says so.
    assert not (root / "projects" / "ALPHA").exists()
    assert f"{B}, {C} left ALPHA and could not join it again" in detail, detail


# ---------------------------------------------------------------------------
# Chat move
# ---------------------------------------------------------------------------

def _copy_then_fail(m: pytest.MonkeyPatch) -> None:
    real = shutil.copytree

    def copytree(src, dst, *a, **k):
        real(src, dst, *a, **k)
        raise OSError(28, "No space left on device", str(dst))

    m.setattr(chatmove.shutil, "copytree", copytree)


def _meta_write_fails(m: pytest.MonkeyPatch) -> None:
    def write(path, *_a, **_k):
        raise OSError(28, "No space left on device", str(path))

    m.setattr(chatmove, "atomic_write_json", write)


def _cleanup_fails_too(m: pytest.MonkeyPatch) -> None:
    _meta_write_fails(m)
    m.setattr(chatmove.shutil, "rmtree", lambda *_a, **_k: None)


def _rename_into_place_fails(m: pytest.MonkeyPatch) -> None:
    real = Path.rename

    def rename(self, target):
        if self.name.startswith(".incoming-"):
            raise PermissionError(13, "Access is denied", str(self))
        return real(self, target)

    m.setattr(Path, "rename", rename)


def _last_look_fails(m: pytest.MonkeyPatch) -> None:
    real = chatmove.fingerprint
    seen = []

    def fingerprint(folder):
        seen.append(folder)
        # 1-4 are inside the copy (before, after the copy, the copy's bytes,
        # after the meta write); 5 is the look after the rename into place.
        if len(seen) == 5:
            raise OSError(5, "Input/output error", str(folder))
        return real(folder)

    m.setattr(chatmove, "fingerprint", fingerprint)


def _trash_rename_fails(m: pytest.MonkeyPatch) -> None:
    real = os.rename

    def rename(a, b, *rest, **kw):
        if chatmove.TRASH_DIR in Path(b).parts:
            raise PermissionError(13, "Access is denied", str(a))
        return real(a, b, *rest, **kw)

    m.setattr(os, "rename", rename)


def _moved_row_fails(m: pytest.MonkeyPatch) -> None:
    real = memberships.write

    def write(root_, agent, op, *a, **k):
        if op == "moved":
            raise RuntimeError("the machine went down")
        return real(root_, agent, op, *a, **k)

    m.setattr(memberships, "write", write)


#: Each step after the first write (the copy), made to fail once.
MOVE_STEPS = {
    "copy": _copy_then_fail,
    "meta-write": _meta_write_fails,
    "meta-write-and-cleanup": _cleanup_fails_too,
    "rename-into-place": _rename_into_place_fails,
    "last-look": _last_look_fails,
    "trash-crash": lambda m: m.setattr(chatmove, "_trash", _boom),
    "trash-rename": _trash_rename_fails,
    "moved-row": _moved_row_fails,
}


@pytest.mark.parametrize("step", list(MOVE_STEPS))
def test_a_move_failing_at_any_step_writes_no_leave_and_names_the_trash(root: Path, monkeypatch,
                                                                       step: str) -> None:
    memberships.write(root, A, "join", "BETA")
    with monkeypatch.context() as m:
        MOVE_STEPS[step](m)
        with pytest.raises(chatmove.MoveRefused) as got:
            chatmove.move(root, A, "BETA")
    detail = got.value.detail
    assert got.value.status == 500 and "\n" not in detail, detail
    assert "trash" in detail, detail
    rows = ledger(root)
    assert not [r for r in rows if r[1] == "leave"], rows
    original = chatstore.folder(root, "ALPHA", A)
    target = chatstore.folder(root, "BETA", A)
    incoming = chatstore.incoming(root, "BETA", A)
    if original.is_dir():
        assert str(original) in detail, detail
        assert not [r for r in rows if r[1] == "moved"], rows
        assert not trash_folders(root, f"move-{A}-"), "the original went to the trash and stayed live"
    else:
        assert str(trash_folders(root, f"move-{A}-")[0]) in detail, detail
    for copy in (target, incoming):
        if copy.is_dir():
            assert str(copy) in detail, detail


@pytest.mark.parametrize("step", list(MOVE_STEPS))
def test_a_second_move_after_a_failure_doubles_nothing(root: Path, monkeypatch, step: str) -> None:
    memberships.write(root, A, "join", "BETA")
    original = chatstore.folder(root, "ALPHA", A)
    target = chatstore.folder(root, "BETA", A)
    history = (original / "chat.md").read_bytes()
    with monkeypatch.context() as m:
        MOVE_STEPS[step](m)
        with pytest.raises(chatmove.MoveRefused):
            chatmove.move(root, A, "BETA")
    prepared_id = None
    if step in {"trash-crash", "trash-rename", "moved-row"}:
        assert original.is_dir() == (step != "moved-row")
        receipt = json.loads((target / chatmove.MOVE_RECEIPT).read_text(encoding="utf-8"))
        prepared_id = receipt["move_id"]

    resumed = chatmove.move(root, A, "BETA")
    repeated = chatmove.move(root, A, "BETA")
    assert repeated["row"]["id"] == resumed["row"]["id"]
    assert repeated["trash"] == resumed["trash"]
    if prepared_id is not None:
        assert resumed["row"]["id"] == prepared_id
    rows = ledger(root)
    assert len([r for r in rows if r[1] == "moved"]) == 1, rows
    assert not [r for r in rows if r[1] == "leave"], rows
    assert not original.exists() and target.is_dir()
    assert not chatstore.incoming(root, "BETA", A).exists()
    assert (target / "chat.md").read_bytes() == history
    assert json.loads((target / "meta.json").read_text(encoding="utf-8"))["project"] == "BETA"
    assert len(trash_folders(root, f"move-{A}-")) == 1


def test_the_api_names_the_trash_when_a_move_fails(root: Path, monkeypatch) -> None:
    memberships.write(root, A, "join", "BETA")
    with TestClient(create_app(data_root=root, watch=False)) as c:
        with monkeypatch.context() as m:
            _meta_write_fails(m)
            r = c.post(f"/api/agents/{A}/move-chat", json={"to": "BETA"})
        assert r.status_code == 500, r.text
        detail = r.json()["detail"]
        assert "No space left on device" in detail and "trash" in detail, detail
        assert str(chatstore.folder(root, "ALPHA", A)) in detail, detail


# ---------------------------------------------------------------------------
# Writes that fail after they took effect (round 2): an append that wrote its
# row and then raised, a trash folder made that cannot be removed, a rename
# that went through and then raised. The line names the true state.
# ---------------------------------------------------------------------------

def _append_then_raise(op: str, nth: int, value: str | None = None):
    def patch(m: pytest.MonkeyPatch) -> None:
        real = csvio._append_locked
        seen = []

        def append(path, columns, row):
            real(path, columns, row)
            if row.get("op") == op and (value is None or row.get("value") == value):
                seen.append(row)
                if len(seen) == nth:
                    raise OSError(errno.EIO, "Input/output error", str(path))

        m.setattr(csvio, "_append_locked", append)
    return patch


def _trash_rmdir_fails(m: pytest.MonkeyPatch) -> None:
    real = os.rmdir

    def rmdir(p, *a, **k):
        p = Path(p)
        if p.parent.name == project_admin.TRASH_DIR and p.name.startswith("ALPHA-"):
            raise PermissionError(errno.EACCES, "Permission denied", str(p))
        return real(p, *a, **k)

    m.setattr(os, "rmdir", rmdir)


def _rename_then_raise(nth: int, into: str = project_admin.TRASH_DIR):
    def patch(m: pytest.MonkeyPatch) -> None:
        real = os.rename
        seen = []

        def rename(a, b, *rest, **kw):
            real(a, b, *rest, **kw)
            if into in Path(b).parts:
                seen.append(a)
                if len(seen) == nth:
                    raise PermissionError(errno.EACCES, "Access is denied", str(a))

        m.setattr(os, "rename", rename)
    return patch


def _rename_refused(nth: int):
    def patch(m: pytest.MonkeyPatch) -> None:
        real = os.rename
        seen = []

        def rename(a, b, *rest, **kw):
            if project_admin.TRASH_DIR in Path(b).parts:
                seen.append(a)
                if len(seen) == nth:
                    raise PermissionError(errno.EACCES, "Access is denied", str(a))
            return real(a, b, *rest, **kw)

        m.setattr(os, "rename", rename)
    return patch


def _both(*patches):
    def patch(m: pytest.MonkeyPatch) -> None:
        for p in patches:
            p(m)
    return patch


#: (patches, outside members joined first)
PARTIAL_DELETE = {
    "first-leave-written-then-raised": (_append_then_raise("leave", 1), True),
    "second-leave-written-then-raised": (_append_then_raise("leave", 2), True),
    "rejoin-written-then-raised": (_both(_nth_rename_crashes(2),
                                         _append_then_raise("join", 1, project_admin.REJOINED)), True),
    "trash-kept-no-members": (_both(DELETE_STEPS["renames-init"], _trash_rmdir_fails), False),
    "trash-kept-with-members": (_both(DELETE_STEPS["renames-init"], _trash_rmdir_fails), True),
    "trash-kept-after-rollback": (_both(_nth_rename_crashes(2), _trash_rmdir_fails), True),
    "rename-done-then-raised": (_rename_then_raise(2), True),
    "trash-kept-after-refused-rename": (_both(_rename_refused(2), _trash_rmdir_fails), True),
}


def _files_outside_trash(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.endswith(".lock") and p.name != Path(mf.LEDGER).name
            and project_admin.TRASH_DIR not in p.relative_to(root).parts}


@pytest.mark.parametrize("case", list(PARTIAL_DELETE))
def test_a_write_that_failed_after_it_took_effect_is_named_as_it_is(root: Path, monkeypatch,
                                                                    case: str) -> None:
    patch, joined = PARTIAL_DELETE[case]
    if joined:
        _joined(root)
    before = _files_outside_trash(root)
    with monkeypatch.context() as m:
        patch(m)
        with pytest.raises(project_admin.DeleteRefused) as got:
            project_admin.delete_project_data(ViewStore(data_root=root), "ALPHA")
    detail = got.value.detail
    assert "\n" not in detail, detail
    assert _files_outside_trash(root) == before, "every case here puts the project back"
    named = [ag for ag in (B, C) if joined and "ALPHA" not in members(root, ag)]
    for ag in named:   # a leave that stands is said, with the agent
        assert ag in detail, (ag, detail)
    kept = trash_folders(root, "ALPHA-")
    for folder in kept:
        assert str(folder) in detail, detail
    if kept:
        assert "nothing of it is left in the trash" not in detail, detail
    if kept or named:
        assert "everything is where it was" not in detail, detail
    if joined and not named:
        assert "could not join" not in detail, detail
    assert not named, f"{named} left a live ALPHA: {ledger(root)}"


def test_with_no_outside_members_a_kept_trash_folder_reaches_the_api_named(root: Path, monkeypatch) -> None:
    with TestClient(create_app(data_root=root, watch=False)) as c:
        with monkeypatch.context() as m:
            _both(DELETE_STEPS["renames-init"], _trash_rmdir_fails)(m)
            r = c.post("/api/setup/delete-data", json={"project_code": "ALPHA", "confirm": "ALPHA"})
        assert r.status_code == 500, r.text
        kept = trash_folders(root, "ALPHA-")
        assert len(kept) == 1 and str(kept[0]) in r.json()["detail"], r.text


PARTIAL_MOVE = {
    "trash-rename-done-then-raised": _rename_then_raise(1, chatmove.TRASH_DIR),
    "moved-row-written-then-raised": _append_then_raise("moved", 1),
}


@pytest.mark.parametrize("case", list(PARTIAL_MOVE))
def test_a_move_write_that_failed_after_it_took_effect_is_named_as_it_is(root: Path, monkeypatch,
                                                                         case: str) -> None:
    memberships.write(root, A, "join", "BETA")
    with monkeypatch.context() as m:
        PARTIAL_MOVE[case](m)
        with pytest.raises(chatmove.MoveRefused) as got:
            chatmove.move(root, A, "BETA")
    detail = got.value.detail
    assert got.value.status == 500 and "\n" not in detail, detail
    original = chatstore.folder(root, "ALPHA", A)
    if not original.exists():
        assert f"whole at {original}" not in detail, detail
        trashed = trash_folders(root, f"move-{A}-")
        assert len(trashed) == 1 and str(trashed[0]) in detail, detail
    if [r for r in ledger(root) if r[1] == "moved"]:
        assert "could not be written" not in detail, detail


# ---------------------------------------------------------------------------
# A rename into the trash that went through, then any exception (round 3):
# OSError, RuntimeError or KeyboardInterrupt after the rename, or an OSError
# before it, at every rename of the delete. Either everything is back (and
# the agents are members again), or the line names what is in the trash.
# ---------------------------------------------------------------------------

def _raise(kind: str, path: str) -> None:
    if kind == "oserror":
        raise PermissionError(errno.EACCES, "Access is denied", path)
    if kind == "runtime":
        raise RuntimeError("the machine went down")
    raise KeyboardInterrupt


def _rename_point(nth: int, kind: str, after: bool):
    def patch(m: pytest.MonkeyPatch) -> None:
        real = os.rename
        seen = []

        def rename(a, b, *rest, **kw):
            if project_admin.TRASH_DIR not in Path(b).parts:
                return real(a, b, *rest, **kw)
            seen.append(a)
            if len(seen) != nth:
                return real(a, b, *rest, **kw)
            if after:
                real(a, b, *rest, **kw)
            _raise(kind, str(a))

        m.setattr(os, "rename", rename)
    return patch


def _renames_of_a_delete(root: Path, tmp_path: Path) -> int:
    probe = tmp_path / "probe"
    shutil.copytree(root, probe)
    seen = []
    real = os.rename

    def rename(a, b, *rest, **kw):
        if project_admin.TRASH_DIR in Path(b).parts:
            seen.append(a)
        return real(a, b, *rest, **kw)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(os, "rename", rename)
        project_admin.delete_project_data(ViewStore(data_root=probe), "ALPHA")
    return len(seen)


def _trash_files(root: Path) -> list[str]:
    t = root / project_admin.TRASH_DIR
    return sorted(p.relative_to(t).as_posix() for p in t.rglob("*") if p.is_file()) if t.exists() else []


RENAME_MODES = [("oserror", True), ("runtime", True), ("interrupt", True), ("oserror", False)]


@pytest.mark.parametrize("kind,after", RENAME_MODES, ids=lambda v: str(v))
def test_every_rename_point_rolls_back_or_names_what_is_in_the_trash(root: Path, tmp_path: Path,
                                                                     monkeypatch, kind: str, after: bool) -> None:
    _joined(root)
    steps = _renames_of_a_delete(root, tmp_path)
    assert steps >= 5
    pristine = tmp_path / "pristine"
    shutil.copytree(root, pristine)
    before = _files_outside_trash(pristine)
    for n in range(1, steps + 1):
        world = tmp_path / f"{kind}-{after}-{n}"
        shutil.copytree(pristine, world)
        err: BaseException | None = None
        with monkeypatch.context() as m:
            _rename_point(n, kind, after)(m)
            try:
                project_admin.delete_project_data(ViewStore(data_root=world), "ALPHA")
            except BaseException as e:  # noqa: BLE001 - KeyboardInterrupt is one of the cases
                err = e
        where = f"{kind} {'after' if after else 'before'} rename {n}"
        if kind == "interrupt":
            assert isinstance(err, KeyboardInterrupt), (where, err)
        else:
            assert isinstance(err, project_admin.DeleteRefused), (where, err)
        # A full rollback: every file back, nothing in the trash, both members again.
        assert _files_outside_trash(world) == before, where
        assert _trash_files(world) == [], (where, _trash_files(world))
        assert "ALPHA" in members(world, B) and "ALPHA" in members(world, C), (where, ledger(world))
        if isinstance(err, project_admin.DeleteRefused):
            assert "nothing deleted" in err.detail and "\n" not in err.detail, (where, err.detail)


@pytest.mark.parametrize("kind,after", RENAME_MODES, ids=lambda v: str(v))
def test_the_move_trash_rename_says_where_the_original_is_whatever_raised(root: Path, monkeypatch,
                                                                          kind: str, after: bool) -> None:
    """The chat move's one trash rename is its last disk step: after it the
    move is done on disk (the fold reads it from the chat's place), so
    nothing rolls back; the line, read from the disk, says where the
    original is. A KeyboardInterrupt goes on as it was."""
    memberships.write(root, A, "join", "BETA")
    original = chatstore.folder(root, "ALPHA", A)
    target = chatstore.folder(root, "BETA", A)
    real = os.rename

    def rename(a, b, *rest, **kw):
        if chatmove.TRASH_DIR not in Path(b).parts:
            return real(a, b, *rest, **kw)
        if after:
            real(a, b, *rest, **kw)
        _raise(kind, str(a))

    err: BaseException | None = None
    with monkeypatch.context() as m:
        m.setattr(os, "rename", rename)
        try:
            chatmove.move(root, A, "BETA")
        except BaseException as e:  # noqa: BLE001 - KeyboardInterrupt is one of the cases
            err = e
    assert target.is_dir() and not [r for r in ledger(root) if r[1] in ("moved", "leave")]
    if kind == "interrupt":
        assert isinstance(err, KeyboardInterrupt)
        return
    assert isinstance(err, chatmove.MoveRefused) and err.status == 500, err
    if original.exists():
        assert f"whole at {original}" in err.detail, err.detail
    else:
        trashed = trash_folders(root, f"move-{A}-")
        assert len(trashed) == 1 and f"the original is in the trash at {trashed[0]}" in err.detail, err.detail


def test_a_real_rename_then_sigint_rolls_back_and_reraises(root: Path, monkeypatch) -> None:
    import signal
    _joined(root)
    (root / "projects" / "ALPHA" / "keep.txt").write_text("keep\n", encoding="utf-8")
    before = _files_outside_trash(root)
    real = os.rename

    def rename(a, b, *rest, **kw):
        real(a, b, *rest, **kw)
        if Path(a) == root / "projects" / "ALPHA":
            signal.raise_signal(signal.SIGINT)

    old = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with monkeypatch.context() as m:
            m.setattr(os, "rename", rename)
            with pytest.raises(KeyboardInterrupt):
                project_admin.delete_project_data(ViewStore(data_root=root), "ALPHA")
    finally:
        signal.signal(signal.SIGINT, old)
    assert (root / "projects" / "ALPHA" / "keep.txt").is_file()
    assert _files_outside_trash(root) == before and _trash_files(root) == []
    assert "ALPHA" in members(root, B) and "ALPHA" in members(root, C)


def test_a_kept_trash_folder_is_said_with_what_it_holds(root: Path, monkeypatch) -> None:
    """The folder could not be removed and a file could not go back: the
    line lists what is in it, never «holds none»."""
    _joined(root)
    (root / "projects" / "ALPHA" / "keep.txt").write_text("keep\n", encoding="utf-8")
    real = os.rename

    def rename(a, b, *rest, **kw):
        if project_admin.TRASH_DIR in Path(a).parts:
            raise PermissionError(errno.EACCES, "Access is denied", str(a))   # no way back
        real(a, b, *rest, **kw)
        if Path(a) == root / "projects" / "ALPHA":
            raise RuntimeError("the machine went down")

    with monkeypatch.context() as m:
        m.setattr(os, "rename", rename)
        _trash_rmdir_fails(m)
        with pytest.raises(project_admin.DeleteRefused) as got:
            project_admin.delete_project_data(ViewStore(data_root=root), "ALPHA")
    detail = got.value.detail
    assert "holds none" not in detail, detail
    assert "projects/ALPHA" in detail and str(root / project_admin.TRASH_DIR) in detail, detail


def test_holds_lists_an_empty_and_a_full_folder(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    (empty / "sub").mkdir(parents=True)
    assert project_admin._holds(empty) == "It holds no files."
    full = tmp_path / "full"
    (full / "projects" / "ALPHA").mkdir(parents=True)
    (full / "projects" / "ALPHA" / "kept.txt").write_text("x", encoding="utf-8")
    assert project_admin._holds(full) == "It holds 1 file(s): projects/ALPHA/kept.txt."


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="read-only by permissions: POSIX, not as root")
def test_holds_never_says_empty_when_the_folder_cannot_be_listed(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "kept.txt").write_text("x", encoding="utf-8")
    archive.chmod(0)
    try:
        said = project_admin._holds(archive)
    finally:
        archive.chmod(0o700)
    assert said.startswith("What it holds could not be listed ("), said
    assert "no files" not in said, said
