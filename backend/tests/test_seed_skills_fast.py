"""Seeding the built-in skills parses each template once and leaves the same files and tables.

``seed_before`` and ``retire_before`` are the seeding as it was, kept here as
the reference to compare with; they never ship. Each scenario runs that code
and the product's on two folders that start alike, and compares everything
left behind. The key scenarios go through the real ``create_app()``; the rest
call the seeding itself on a ``ViewStore``."""

from __future__ import annotations

import errno
import hashlib
import inspect
import json
import os
import shutil
import sys
import threading
import types
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest
import time_machine
import yaml

from backend import csvio, file_safety, frontmatter, skilllib
from backend.csvio import append_row, read_rows, rewrite_rows
from backend.db import ViewStore
from backend.docs_md import build_detail
from backend.entities import ENTITIES
from backend.server import create_app
from tests.conftest import symlink_or_need

NOW = datetime(2031, 5, 6, 10, 20, 30)
SKILL = "---\nname: {name}\ndescription: Use when {name} is needed.\n---\n\n{body}\n"


# From here to retire_before: a frozen copy of the previous code, only for
# checking equivalence in this test. It is never shipped.
def text_files_before(dest):
    files = {}
    for p in sorted(dest.rglob("*")):
        rel = p.relative_to(dest).as_posix()
        if not p.is_file() or rel in ("SKILL.md", skilllib.MARKER, skilllib.OLD_MARKER):
            continue
        try:
            if p.stat().st_size > skilllib.MAX_FILE_BYTES:
                raise ValueError("too large")
            files[rel] = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, ValueError):
            continue
    return files


def part_body_before(templates, key):
    folder = templates.resolve().parents[1] / "prompts" / "contract"
    for path in sorted(folder.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        pairs, body = frontmatter.pairs(text)
        if any(k == "key" and v == key for k, v in pairs):
            return body.strip()
    return ""


def with_writing_rules_before(skill_md, templates):
    out = skill_md.replace(skilllib.WRITING_RULES_MARK, "{{part:writing}}")
    return skilllib._PART_MARK_RE.sub(lambda m: part_body_before(templates, m.group(1)), out)


def seed_before(store, templates=None):
    base = templates or skilllib.BUILTIN_DIR
    if not base.is_dir():
        return []
    ent = ENTITIES["skill"]
    touched, created = [], False
    for d in sorted(p for p in base.iterdir() if p.is_dir() and (p / "SKILL.md").is_file()):
        skill_md = with_writing_rules_before((d / "SKILL.md").read_text(encoding="utf-8"), base)
        files = text_files_before(d)
        meta, _body = skilllib.parse(skill_md)
        name = str((meta or {}).get("name") or "").strip()
        if not skilllib.NAME_RE.match(name):
            raise ValueError(f"{d.name}/SKILL.md has no valid name")
        kid = skilllib.builtin_id(name)
        row = next((r for r in read_rows(store.data_root / ent.csv) if r.get("id") == kid), None)
        if row is None:
            at = datetime.now()
            date, time = f"{at.year % 100:02d}{at.month:02d}-{at.day:02d}", at.strftime("%H:%M")
            md_ref = (f"{ent.detail_dir}/{date.replace('-', '')}-{time.replace(':', '')}"
                      f"__builtin__slightly-parallel__{kid}.md")
            row = {
                "created_date": date, "created_time": time, "project": "", "agent_id": "slightly-parallel",
                "l1": name, "name": "", "description": "", "status": "active", "md_ref": md_ref,
                "source": "builtin", "session_id": "", "source_turn": 0, "versions_n": 0, "tags": "builtin",
            }
            doc = store.data_root / md_ref
            doc.parent.mkdir(parents=True, exist_ok=True)
            file_safety.atomic_write(doc, build_detail(row, kid))
            append_row(store.data_root / ent.csv, ent.columns, {"id": kid, **row})
            created = True
            row = {"id": kid, **row}
        version = skilllib.write_version(store, row, skill_md, files, how="edited",
                                         note="Built into Slightly Parallel", rebuild=False)
        if str(row.get("versions_n") or "") != str(version.get("n")):
            touched.append(kid)
    retired = retire_before(store, base)
    if created or touched or retired:
        store.rebuild()
    return touched


def retire_before(store, base):
    ent = ENTITIES["skill"]
    present = {
        skilllib.builtin_id(str((skilllib.parse(with_writing_rules_before(
            (d / "SKILL.md").read_text(encoding="utf-8"), base))[0] or {}).get("name") or "").strip())
        for d in base.iterdir() if d.is_dir() and (d / "SKILL.md").is_file()
    }
    gone = [r for r in read_rows(store.data_root / ent.csv)
            if r.get("source") == "builtin" and r.get("status") == "active" and r.get("id") not in present]
    if not gone:
        return []
    for row in gone:
        for project in {e.get("project") for e in skilllib._installs(store) if e.get("skill_id") == row["id"]}:
            try:
                skilllib.uninstall(store, row, str(project), force=True)
            except (OSError, ValueError):
                pass
    ids = {r["id"] for r in gone}

    def mutate(rows):
        hit = False
        for r in rows:
            if r.get("id") in ids and r.get("status") != "archived":
                r["status"] = "archived"
                hit = True
        return hit

    rewrite_rows(store.data_root / ent.csv, ent.columns, mutate)
    return sorted(ids)


REPO = skilllib.BUILTIN_DIR.parents[1]
SHIPPED = ("templates/skills", "prompts/contract")


def shipped_digest() -> str:
    h = hashlib.sha256()
    for part in SHIPPED:
        for path in sorted((REPO / part).rglob("*")):
            h.update(repr((path.relative_to(REPO).as_posix(), path.is_file())).encode())
            h.update(path.read_bytes() if path.is_file() else b"")
    return h.hexdigest()


AT_THE_START = shipped_digest()


@pytest.fixture(autouse=True)
def the_shipped_templates_stay_as_they_are():
    yield
    assert shipped_digest() == AT_THE_START, "a test wrote into the repository's own templates"


class Side:
    """A data root, a project and a templates folder of its own, seeded by one of the two codes."""

    def __init__(self, folder: Path, seed, fill: bool = True) -> None:
        self.store: ViewStore | None = None     # reseed's, kept: opening one costs more than the seeding
        self.set_up(folder, seed, fill)

    def set_up(self, folder: Path, seed, fill: bool = True) -> None:
        self.folder, self.seed = folder, seed
        self.root, self.project = folder / "data", folder / "project"
        self.contract = folder / "repo" / "prompts" / "contract"
        self.companion = self.skills / "aa-count" / "parts" / "list.md"
        if not fill:
            return
        for path in (self.root, self.project, self.contract):
            path.mkdir(parents=True)
        (self.root / "integrations.csv").write_text(f"project,path\nALPHA,{self.project}\n", encoding="utf-8")
        self.contract.joinpath("10-first.md").write_text("---\nkey: first\n---\n\nThe first part.\n", encoding="utf-8")
        self.contract.joinpath("20-writing.md").write_text("---\nkey: writing\n---\n\nWrite so.\n", encoding="utf-8")
        for name, body in (("aa-count", "Count. Read [the list](parts/list.md)."), ("bb-write", "{{writing-rules}}"),
                           ("cc-first", "{{part:first}} {{part:missing}}"), ("dd-close", "Close: \"it\", then stop.")):
            self.template(name, body)
        self.companion.parent.mkdir()
        self.companion.write_text("one\ntwo\n", encoding="utf-8")

    @property
    def skills(self) -> Path:
        """Always inside this folder: a scenario edits it, and must never reach the repository's own."""
        return self.folder / "repo" / "templates" / "skills"

    def template(self, name: str, body: str, folder: str = "") -> Path:
        path = self.skills / (folder or name) / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SKILL.format(name=name, body=body), encoding="utf-8")
        return path

    @property
    def csv(self) -> Path:
        return self.root / "skills.csv"

    def row(self, name: str) -> dict[str, str]:
        return next(r for r in read_rows(self.csv) if r["id"] == skilllib.builtin_id(name))

    def edit_rows(self, change) -> None:
        rewrite_rows(self.csv, ENTITIES["skill"].columns, lambda rows: change(rows) is None)

    def drop_row(self, name: str) -> None:
        kid = skilllib.builtin_id(name)
        self.edit_rows(lambda rows: rows.__setitem__(slice(None), [r for r in rows if r["id"] != kid]))

    def set_row(self, skill: str, **fields: str) -> None:
        kid = skilllib.builtin_id(skill)
        self.edit_rows(lambda rows: next(r for r in rows if r["id"] == kid).update(fields))

    def add_user_skill(self, name: str, status: str = "active") -> None:
        append_row(self.csv, ENTITIES["skill"].columns,
                   {"id": "sk_0000aaaa", "l1": name, "name": name, "status": status, "source": "written"})

    def start(self, monkeypatch, at: datetime = NOW) -> ViewStore | None:
        """The server's start; what seeding answered and everything on disk and in the tables."""
        self.answer, store = None, None

        def seed(store, templates=None):
            try:
                self.answer = self.seed(store, templates)
            except Exception as exc:
                self.answer = self.said(exc)
                raise
            return self.answer

        monkeypatch.setattr(skilllib, "BUILTIN_DIR", self.skills)
        with time_machine.travel(at.astimezone(), tick=False), monkeypatch.context() as patch:
            patch.setattr(skilllib, "seed_builtin_skills", seed)
            try:
                store = create_app(data_root=self.root, watch=False, run_monitor=False,
                                   autoinstall_skills=False).state.store
            except csvio.DamagedFile:
                pass
        assert self.answer is not None
        self.left = {"answer": self.answer, "files": self.files(), "tables": tables(store) if store else None}
        return store

    def reseed(self, monkeypatch, at: datetime = NOW) -> None:
        """The seeding alone, on a store that has just read the folder, as at a start."""
        monkeypatch.setattr(skilllib, "BUILTIN_DIR", self.skills)
        with time_machine.travel(at.astimezone(), tick=False):
            if self.store is None:
                self.store = ViewStore(self.root)
            else:
                self.store.rebuild()
            read = self.store.query("SELECT * FROM _sp_publication")
            try:
                self.answer = self.seed(self.store)
            except Exception as exc:
                self.answer = self.said(exc)
        rebuilt = self.store.query("SELECT * FROM _sp_publication") != read
        left = {**tables(self.store), "_sp_publication": [f"rebuilt: {rebuilt}"]}
        self.left = {"answer": self.answer, "files": self.files(), "tables": left}

    def said(self, exc: Exception) -> tuple[str, object, str]:
        """The error by its parts: str() of an OSError quotes the file name, and the folder is in it."""
        if not isinstance(exc, OSError):
            return type(exc).__name__, None, str(exc)
        path = Path(os.fsdecode(exc.filename)) if exc.filename else None
        if path is not None and path.is_relative_to(self.folder):
            path = path.relative_to(self.folder)
        return type(exc).__name__, exc.errno, path.as_posix() if path else ""

    def files(self) -> dict[str, bytes | None]:
        """Every file and folder. Two starts of one code differ in two things only: the folder's
        own path inside a file, and the random operator.token."""
        own = str(self.folder).encode()
        found = {path.relative_to(self.folder).as_posix(): path.read_bytes() if path.is_file() else None
                 for top in (self.root, self.project) for path in sorted(top.rglob("*"))}
        found = {name: data and data.replace(own, b"<folder>") for name, data in found.items() if name != INSTALLS}
        if (self.folder / INSTALLS).is_file():
            found[INSTALLS] = moved_installs(self.folder / INSTALLS, self.folder, Path("<folder>"))
        return {name: b"<token>" if name == "data/operator.token" else data for name, data in found.items()}


INSTALLS = "data/skill_installs.json"


def moved_installs(path: Path, old: Path, new: Path) -> bytes:
    """The ledger of installs with its folders under ``new``. Its paths are JSON
    strings, where Windows' backslashes stand twice, so they are read as paths."""
    raw = path.read_text(encoding="utf-8")
    ledger = json.loads(raw)
    assert raw == json.dumps(ledger, indent=2, ensure_ascii=False) + "\n"       # as the product writes it
    for entry in ledger["installs"]:
        entry["path"] = str(new / Path(entry["path"]).relative_to(old))
    return (json.dumps(ledger, indent=2, ensure_ascii=False) + "\n").encode()


def tables(store: ViewStore) -> dict[str, list[str]]:
    names = [r["table_name"] for r in store.query(
        "SELECT table_name FROM information_schema.tables ORDER BY table_name")]
    return {name: sorted(repr(row) for row in store.query(f'SELECT * FROM "{name}"')) for name in names}


@pytest.fixture(scope="module")
def started(tmp_path_factory):
    """Both folders after their first start, and the templates the product kept from it."""
    folder = tmp_path_factory.mktemp("started")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(skilllib, "_templates_read", (b"", ()))
        both = Side(folder / "before", seed_before), Side(folder / "now", skilllib.seed_builtin_skills)
        for side in both:
            side.start(patch)
            with time_machine.travel(NOW.astimezone(), tick=False):
                skilllib.install(ViewStore(side.root), side.row("bb-write"), "ALPHA")
        return both, skilllib._templates_read


@pytest.fixture()
def second(started, tmp_path, monkeypatch):
    """Copies of the two folders, for a change and the next start."""
    both, kept = started
    monkeypatch.setattr(skilllib, "_templates_read", kept)
    copies = []
    for side in both:
        folder = tmp_path / side.folder.name
        copy_side(side, folder)
        copies.append(Side(folder, side.seed, fill=False))
    return copies


@pytest.fixture(scope="module")
def live(started, tmp_path_factory):
    """Two folders whose stores stay open from test to test."""
    folder = tmp_path_factory.mktemp("live")
    return [Side(folder / side.folder.name, side.seed, fill=False) for side in started[0]]


@pytest.fixture()
def sides(live, monkeypatch):
    """``live`` before any start: no skills, no templates kept."""
    monkeypatch.setattr(skilllib, "_templates_read", (b"", ()))
    for side in live:
        shutil.rmtree(side.folder, ignore_errors=True)
        side.set_up(side.folder, side.seed)
    return live


@pytest.fixture()
def again(started, live, monkeypatch):
    """``live`` as after the first start, whatever the test before did to it."""
    both, kept = started
    monkeypatch.setattr(skilllib, "_templates_read", kept)
    for side, first in zip(live, both, strict=True):
        shutil.rmtree(side.folder, ignore_errors=True)
        copy_side(first, side.folder)
        side.set_up(side.folder, side.seed, fill=False)
    return live


def copy_side(side: Side, folder: Path) -> None:
    """A copy whose own records name the copy: an uninstall there must not reach the first folder."""
    shutil.copytree(side.folder, folder)
    path = folder / "data" / "integrations.csv"
    path.write_bytes(path.read_bytes().replace(str(side.folder).encode(), str(folder).encode()))
    path = folder / INSTALLS
    path.write_bytes(moved_installs(path, side.folder, folder))


def same(before: Side, now: Side) -> None:
    assert now.left["answer"] == before.left["answer"]
    assert now.left["files"] == before.left["files"]
    assert now.left["tables"] == before.left["tables"]


def keeping_size_and_time(path: Path, old: str, new: str) -> None:
    assert len(old) == len(new)
    was = path.stat()
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (was.st_size, was.st_mtime_ns)


def reorder_header(side: Side) -> None:
    """A spreadsheet saved the columns in another order, with one of its own."""
    columns = ["operator_note", *reversed(ENTITIES["skill"].columns)]
    rows = read_rows(side.csv)
    side.csv.unlink()
    for row in rows:
        append_row(side.csv, columns, {**row, "operator_note": "mine"})


def change_two(side: Side) -> None:
    side.template("aa-count", "Count again.")
    side.template("cc-first", "Another text.")


def cut_the_last_row(side: Side, name: str = "dd-close") -> bytes:
    """The writer of this skill's row was killed in the middle of it. Returns the whole row."""
    data = side.csv.read_bytes()
    start = data.rindex(skilllib.builtin_id(name).encode() + b",")
    side.csv.write_bytes(data[:start] + b",".join(data[start:].split(b",")[:4]))
    return data[start:]


def cut_with_a_receipt(side: Side) -> None:
    row = cut_the_last_row(side)
    start = side.csv.read_bytes().rindex(row.split(b",")[0])
    file_safety.write_append_receipt(side.csv, start, row, store_payload=True)


def receipt_of_a_whole_row(side: Side) -> None:
    """Killed after the row was written and before its receipt was removed."""
    data = side.csv.read_bytes()
    start = data.rindex(skilllib.builtin_id("dd-close").encode() + b",")
    file_safety.write_append_receipt(side.csv, start, data[start:], store_payload=True)


# What happens between two starts. Each is done to both folders.
CHANGES = {
    "nothing": lambda s: None,
    "skill-text": lambda s: s.template("dd-close", "Close it now."),
    "skill-same-size-and-time": lambda s: keeping_size_and_time(s.skills / "dd-close" / "SKILL.md", "stop", "wait"),
    "companion": lambda s: s.companion.write_text("one\ntwo\nthree\n", encoding="utf-8"),
    "companion-same-size-and-time": lambda s: keeping_size_and_time(s.companion, "two", "six"),
    "companion-added": lambda s: (s.skills / "bb-write" / "more.txt").write_text("more", encoding="utf-8"),
    "companion-removed": lambda s: s.companion.rename(s.folder / "taken-out.md"),
    "contract-part": lambda s: (s.contract / "20-writing.md").write_text(
        "---\nkey: writing\n---\n\nWrite plainly.\n", encoding="utf-8"),
    "contract-same-size-and-time": lambda s: keeping_size_and_time(s.contract / "20-writing.md", "so.", "it."),
    "template-removed": lambda s: shutil.move(s.skills / "bb-write", s.folder / "taken-out"),
    "template-added": lambda s: s.template("ab-new", "A new one."),
    "template-renamed": lambda s: s.template("bb-renamed", "Text.", folder="bb-write"),
    "row-deleted": lambda s: s.drop_row("bb-write"),
    "row-name-edited": lambda s: s.set_row("cc-first", name="other-name", description="by hand"),
    "row-version-edited": lambda s: s.set_row("cc-first", versions_n="7", description="by hand"),
    "row-archived": lambda s: s.set_row("cc-first", status="archived"),
    "name-taken": lambda s: (s.drop_row("bb-write"), s.add_user_skill("bb-write")),
    "name-taken-row-kept": lambda s: s.add_user_skill("cc-first"),
    "name-taken-by-archived": lambda s: (change_two(s), s.drop_row("bb-write"), s.add_user_skill("bb-write", "archived")),
    "name-swapped-by-hand": lambda s: (change_two(s), s.set_row("aa-count", name="cc-first")),
    "card-deleted": lambda s: (s.root / s.row("aa-count")["md_ref"]).unlink(),
    "card-deleted-text-changed": lambda s: ((s.root / s.row("aa-count")["md_ref"]).unlink(), change_two(s)),
    "history-deleted": lambda s: (s.root / "kept_versions" / f"{skilllib.builtin_id('aa-count')}.md").unlink(),
    "version-file-deleted": lambda s: (
        s.root / "kept_versions" / skilllib.builtin_id("aa-count") / "v1" / "parts" / "list.md").unlink(),
    "columns-reordered": lambda s: (change_two(s), s.drop_row("bb-write"), reorder_header(s)),
    "csv-damaged": lambda s: (s.csv.write_text(s.csv.read_text(encoding="utf-8") + 'sk_1,"open\n', encoding="utf-8"),
                              change_two(s)),
    "csv-damaged-row-missing": lambda s: (s.drop_row("bb-write"), s.csv.write_text(
        s.csv.read_text(encoding="utf-8") + 'sk_1,"open\n', encoding="utf-8")),
    "row-cut-short": lambda s: (change_two(s), cut_the_last_row(s)),
    "row-cut-short-with-a-receipt": lambda s: (change_two(s), cut_with_a_receipt(s)),
    "receipt-of-a-whole-row": lambda s: (change_two(s), receipt_of_a_whole_row(s)),
    "csv-missing": lambda s: s.csv.unlink(),
    "two-templates-one-name": lambda s: s.template("aa-count", "The same name.", folder="zz-copy"),
    "template-without-name": lambda s: (change_two(s), (s.skills / "bb-write" / "SKILL.md").write_text("no block", encoding="utf-8")),
    "new-template-refused": lambda s: (change_two(s), (s.template("bc-bad", "Text.").parent / "a file.txt").write_text(
        "a space in the name", encoding="utf-8")),
}


def test_the_first_start_leaves_what_it_left_before(started):
    (before, now), kept = started
    same(before, now)
    assert len(now.left["answer"]) == len(kept[1]) == 4
    assert (now.project / ".claude" / "skills" / "bb-write" / "SKILL.md").is_file()


# These go through the whole create_app().
STARTS = ("skill-same-size-and-time", "contract-part", "template-removed", "row-deleted", "name-taken",
          "card-deleted-text-changed", "history-deleted", "csv-damaged")


@pytest.mark.parametrize("name", STARTS)
def test_a_second_start_leaves_what_it_left_before(second, monkeypatch, name):
    for side in second:
        CHANGES[name](side)
        side.start(monkeypatch, NOW.replace(day=7))
    same(*second)


@pytest.mark.parametrize("name", [name for name in CHANGES if name not in STARTS])
def test_seeding_again_leaves_what_it_left_before(again, monkeypatch, name):
    for side in again:
        CHANGES[name](side)
        side.reseed(monkeypatch, NOW.replace(day=7))
    same(*again)


def no_space(monkeypatch, refused) -> None:
    """Every write of a file ``refused`` names answers that the disk is full."""
    write, flush = file_safety.atomic_write, csvio._flush_csv

    def full(name) -> None:
        if refused(Path(name)):
            raise OSError(errno.ENOSPC, "no space", str(name))

    def atomic_write(path, *args, **kwargs):
        full(path)
        write(path, *args, **kwargs)

    def flush_csv(fh):
        full(fh.name)
        flush(fh)

    for owner in (skilllib, file_safety):
        monkeypatch.setattr(owner, "atomic_write", atomic_write)
    monkeypatch.setattr(csvio, "_flush_csv", flush_csv)


SECOND = skilllib.builtin_id("bb-write")
FAULTS = {
    "every-write": lambda path: "skill" in path.name or "sk_" in str(path),
    "card": lambda path: path.parent.name == "skill_details" and SECOND in path.name,
    "history": lambda path: path.name == f"{SECOND}.md",
    "csv": lambda path: path.name.startswith("skills.csv"),
}


@pytest.mark.parametrize("fault", FAULTS)
def test_a_full_disk_leaves_what_it_left_before(sides, monkeypatch, fault):
    for side in sides:
        with monkeypatch.context() as patch:
            no_space(patch, FAULTS[fault])
            side.reseed(patch)
        assert side.answer[:2] == ("OSError", errno.ENOSPC)
    same(*sides)
    for side in sides:      # the disk has room again
        side.reseed(monkeypatch)
    same(*sides)
    assert len([r for r in read_rows(sides[1].csv) if r["versions_n"] == "1"]) == 4


def test_rows_edited_by_hand_between_starts_are_read_again(again, monkeypatch):
    for side in again:
        side.reseed(monkeypatch)
        side.drop_row("bb-write")
        side.set_row("cc-first", versions_n="7", description="by hand")
        side.reseed(monkeypatch, NOW.replace(day=7))
    same(*again)
    now = again[1]
    assert now.row("bb-write")["created_date"] == "3105-07" and now.row("cc-first")["versions_n"] == "1"


def test_a_card_left_by_a_deleted_row_is_not_read(again, monkeypatch):
    for side in again:
        card = side.root / side.row("bb-write")["md_ref"]
        card.write_text("## L2\nx\n\n## L3\n- old\n\n## L4\nold\n", encoding="utf-8")
        side.drop_row("bb-write")
        side.reseed(monkeypatch)     # in the same minute the card has the same name
        assert "old" not in card.read_text(encoding="utf-8")
    same(*again)


def test_a_taken_name_is_refused_with_the_same_words(sides, monkeypatch):
    for side in sides:
        side.add_user_skill("bb-write")
        side.reseed(monkeypatch)
    same(*sides)
    assert sides[1].left["answer"] == ("ValueError", None, "another skill is already named bb-write: sk_0000aaaa")
    # The skill before it is whole; the refused one keeps its bare row.
    assert sides[1].row("aa-count")["versions_n"] == "1" and sides[1].row("bb-write")["versions_n"] == "0"


def test_a_removed_template_is_archived_and_its_copy_taken_out(again, monkeypatch):
    now = again[1]
    CHANGES["template-removed"](now)
    now.reseed(monkeypatch)
    assert now.row("bb-write")["status"] == "archived"
    assert not (now.project / ".claude" / "skills" / "bb-write").exists()


def test_the_shipped_templates_on_an_empty_root(tmp_path, monkeypatch):
    monkeypatch.setattr(skilllib, "_templates_read", (b"", ()))
    sides = [Side(tmp_path / "before", seed_before), Side(tmp_path / "now", skilllib.seed_builtin_skills)]
    for side in sides:
        shutil.rmtree(side.folder / "repo")
        for part in SHIPPED:        # a copy: the originals are only read
            shutil.copytree(REPO / part, side.folder / "repo" / part)
        side.start(monkeypatch)
    same(*sides)
    assert len(sides[1].left["answer"]) > 10


@pytest.mark.parametrize("where", ["skill", "contract"])
def test_a_link_to_nothing_is_passed_over(sides, monkeypatch, where):
    for side in sides:
        folder = side.skills / "aa-count" if where == "skill" else side.contract
        symlink_or_need(folder / "00-gone.md", side.folder / "nowhere.md")
        side.reseed(monkeypatch)
    same(*sides)
    assert len(sides[1].left["answer"]) == 4


def test_a_part_whose_file_is_not_named_as_one(sides, monkeypatch):
    """The seeding has always looked in every .md of the folder, whatever its name."""
    for side in sides:
        for number, name in enumerate(("notes.md", "30_low.md", "40-Big.md", "50-no-end.txt")):
            (side.contract / name).write_text(f"---\nkey: odd-{number}\n---\n\nOdd {number}.\n", encoding="utf-8")
        side.template("cc-first", " ".join(f"{{{{part:odd-{number}}}}}" for number in range(4)))
        side.reseed(monkeypatch)
    same(*sides)
    text = next(t.skill_md for t in skilllib._templates_read[1] if t.name == "cc-first")
    assert text.endswith("Odd 0. Odd 1. Odd 2.")


def test_an_unused_part_in_broken_utf8_is_no_concern(sides, monkeypatch):
    for side in sides:
        (side.contract / "90-last.md").write_bytes(b"---\nkey: last\n---\n\n\xff\n")
        side.template("cc-first", "{{part:first}}")     # found before the broken one is looked at
        side.reseed(monkeypatch)
    same(*sides)
    assert len(sides[1].answer) == 4
    for side in sides:
        side.template("cc-first", "{{part:last}}")
        side.reseed(monkeypatch, NOW.replace(day=7))
    same(*sides)
    assert sides[1].answer[0] == "UnicodeDecodeError"


def test_a_file_too_large_is_never_read(sides, monkeypatch):
    read = Path.read_bytes

    def small_only(path):
        assert path.name != "large.bin"
        return read(path)

    for side in sides:
        (side.skills / "aa-count" / "large.bin").write_bytes(b"x" * (skilllib.MAX_FILE_BYTES + 1))
        (side.skills / "aa-count" / "breaks.txt").write_bytes(b"one\r\ntwo\rthree\r\r\nfour")
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", small_only)
            side.reseed(patch)
    same(*sides)
    assert len(sides[1].answer) == 4
    kept = dict(skilllib._templates_read[1][0].files)
    assert kept["breaks.txt"] == "one\ntwo\nthree\n\nfour" and "large.bin" not in kept


@pytest.mark.parametrize("denied", ["skill", "companion", "contract"])
def test_a_file_that_may_not_be_read(sides, monkeypatch, denied):
    """A skill's own text stops the seeding there; another file is passed over. (Windows and root read it.)"""
    for side in sides:
        path = {"skill": side.skills / "cc-first" / "SKILL.md", "companion": side.companion,
                "contract": side.contract / "20-writing.md"}[denied]
        path.chmod(0)
        try:
            readable = os.access(path, os.R_OK)
            side.reseed(monkeypatch)
        finally:
            path.chmod(0o644)
    same(*sides)
    assert readable or (sides[1].answer[0] == "PermissionError") == (denied == "skill")
    # Readable again, it is taken in: what was read without it is not kept for it.
    for side in sides:
        side.reseed(monkeypatch, NOW.replace(day=7))
    same(*sides)
    assert readable or sides[1].answer


def test_what_a_caller_receives_does_not_change_the_kept_templates(sides, monkeypatch):
    before, now = sides
    save = skilllib._write_version

    def save_and_spoil(store, row, skill_md, files, **kwargs):
        version = save(store, row, skill_md, files, **kwargs)
        files["spoiled.md"] = "spoiled"
        return version

    monkeypatch.setattr(skilllib, "_write_version", save_and_spoil)
    now.reseed(monkeypatch)
    monkeypatch.setattr(skilllib, "_write_version", save)
    kept = skilllib._templates_read
    shutil.rmtree(now.root)
    now.root.mkdir()
    (now.root / "integrations.csv").write_bytes((before.root / "integrations.csv").read_bytes().replace(
        str(before.folder).encode(), str(now.folder).encode()))
    now.reseed(monkeypatch)
    before.reseed(monkeypatch)
    assert skilllib._templates_read is kept     # the second seeding used what the first one kept
    same(before, now)


def test_an_edit_between_the_hash_and_the_parse_is_not_kept(sides, monkeypatch):
    """The files change after they were read and change back: the skills are what the hashed bytes say."""
    before, now = sides
    place = skilllib._with_writing_rules
    edited = {path: path.read_bytes() for path in (
        now.skills / "dd-close" / "SKILL.md", now.companion, now.contract / "20-writing.md")}
    calls = []

    def edit_then_place(*args):
        if not calls:
            for path, data in edited.items():
                path.write_bytes(data.replace(b"stop", b"wait").replace(b"two", b"six").replace(b"so.", b"it."))
        calls.append(args)
        return place(*args)

    monkeypatch.setattr(skilllib, "_with_writing_rules", edit_then_place)
    now.reseed(monkeypatch)
    monkeypatch.setattr(skilllib, "_with_writing_rules", place)
    assert calls and all(path.read_bytes() != data for path, data in edited.items())
    for path, data in edited.items():
        path.write_bytes(data)
    before.reseed(monkeypatch)
    same(before, now)
    for side in sides:
        side.reseed(monkeypatch)
        assert side.answer == []


def test_the_kept_templates_cannot_be_changed(sides, monkeypatch):
    sides[1].reseed(monkeypatch)
    digest, templates = skilllib._templates_read
    assert isinstance(digest, bytes) and len(templates) == 4 and hash(templates)


def test_changed_templates_leave_the_kept_set_whole(sides, monkeypatch):
    """Another thread may be going through the kept set while this one reads new templates."""
    now = sides[1]
    now.reseed(monkeypatch)
    held = skilllib._templates_read
    was = held[0], tuple(held[1])
    change_two(now)
    now.reseed(monkeypatch)
    assert skilllib._templates_read is not held
    assert (held[0], tuple(held[1])) == was


ROUNDS = 400


class ReplacedMeanwhile(dict):
    """The module's globals, where another thread puts its pair in place just before the n-th read of the kept one."""

    def __init__(self, mine, theirs, before_read: int) -> None:
        super().__init__(vars(skilllib))
        self.mine, self.theirs, self.before_read, self.reads = mine, theirs, before_read, 0

    def __getitem__(self, name):
        if name != "_templates_read":
            return super().__getitem__(name)
        self.reads += 1
        return self.mine if self.reads < self.before_read else self.theirs


@pytest.mark.parametrize("known", [True, False], ids=["kept", "parsed-now"])
def test_another_threads_templates_are_never_returned(sides, known):
    """Whenever the kept pair is replaced, a start gets the templates of its own folder."""
    other, mine = sides
    change_two(other)
    theirs = skilllib._read_templates(other.skills)[0], skilllib._templates_read
    own = skilllib._read_templates(mine.skills)[0], skilllib._templates_read
    assert own[0] != theirs[0] and own[1][1] == own[0] and theirs[1][1] == theirs[0]
    for before_read in (1, 2, 3):
        module = ReplacedMeanwhile(own[1] if known else (b"", ()), theirs[1], before_read)
        read = types.FunctionType(skilllib._read_templates.__code__, module)
        assert read(mine.skills) == (own[0], None)
        assert module.reads == 1        # one read: there is no moment between two


def test_threads_with_different_templates_do_not_mix(tmp_path, monkeypatch):
    """Two starts at once, each with skills of its own and a copy installed: none is retired for the other's."""
    monkeypatch.setattr(skilllib, "_templates_read", (b"", ()))
    sides, stores, ids = [Side(tmp_path / str(n), None) for n in range(2)], [], []
    for name in ("aa-count", "bb-write", "cc-first", "dd-close"):
        shutil.rmtree(sides[1].skills / name)
        sides[1].template(f"other-{name}", "Another skill.")
    for side in sides:
        stores.append(ViewStore(side.root))
        ids.append(skilllib.seed_builtin_skills(stores[-1], side.skills))
        for row in read_rows(side.csv):
            skilllib.install(stores[-1], row, "ALPHA")
    whole = [side.files() for side in sides]
    assert len(set(ids[0]) | set(ids[1])) == 8
    ready, failed = threading.Barrier(len(sides)), []

    def seed(n: int) -> None:
        try:
            ready.wait(timeout=30)
            for _ in range(ROUNDS):
                templates, _stop = skilllib._read_templates(sides[n].skills)
                assert [t.kid for t in templates] == ids[n]
            for _ in range(ROUNDS // 10):
                assert skilllib.seed_builtin_skills(stores[n], sides[n].skills) == []
        except BaseException as exc:
            failed.append(exc)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=seed, args=(n,)) for n in range(len(sides))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(interval)
    assert not failed
    assert [side.files() for side in sides] == whole


def test_write_version_writes_what_it_is_given(again):
    """The kept templates are the seeding's alone: a caller's own text and files are what is saved."""
    now = again[1]
    store, row = ViewStore(now.root), now.row("aa-count")
    assert "template" not in inspect.signature(skilllib.write_version).parameters
    text = SKILL.format(name="aa-count", body="By hand. Read [the list](parts/list.md).")
    version = skilllib.write_version(store, row, text, how="edited")
    assert version["skill_md"] == text.strip() and version["files"] == {"parts/list.md": "one\ntwo\n"}
    template = next(t for t in skilllib._read_templates(now.skills)[0] if t.name == "aa-count")
    version = skilllib.write_version(store, row, template.skill_md, {"parts/list.md": "mine\n"}, how="edited")
    assert version["skill_md"] == template.skill_md and version["files"] == {"parts/list.md": "mine\n"}


def test_the_helpers_hold_with_backslashes_in_the_path(tmp_path, monkeypatch):
    """A Windows path in JSON has each backslash twice. (There, this makes folders in folders.)"""
    first = Side(tmp_path / "a\\b" / "first", skilllib.seed_builtin_skills)
    first.reseed(monkeypatch)
    skilllib.install(first.store, first.row("bb-write"), "ALPHA")
    assert json.dumps(str(first.project))[1:-1] in (first.root / "skill_installs.json").read_text(encoding="utf-8")
    assert not [name for name, data in first.files().items() if data and b"first" + os.sep.encode() in data]
    copy = tmp_path / "c\\d" / "copy"
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy_side(first, copy)
    side = Side(copy, first.seed, fill=False)
    assert side.files() == first.files()
    CHANGES["template-removed"](side)
    side.reseed(monkeypatch)
    installed = Path(".claude") / "skills" / "bb-write" / "SKILL.md"
    assert not (side.project / installed).exists() and (first.project / installed).is_file()
    missing = OSError(errno.ENOSPC, "no space", str(side.csv))
    assert side.said(missing) == ("OSError", errno.ENOSPC, "data/skills.csv")
    outside = OSError(errno.ENOSPC, "no space", str(tmp_path / "other"))
    assert side.said(outside) == ("OSError", errno.ENOSPC, (tmp_path / "other").as_posix())


def test_a_template_is_parsed_once(sides, monkeypatch):
    before, now = sides
    counts: Counter[str] = Counter()

    def counted(owner, name, key):
        real = getattr(owner, name)

        def call(*args, **kwargs):
            counts[key(*args) if callable(key) else key] += 1
            return real(*args, **kwargs)
        monkeypatch.setattr(owner, name, call)

    monkeypatch.setattr(skilllib, "BUILTIN_DIR", now.skills)
    for side in sides:
        side.store = side.store or ViewStore(side.root)
        side.store.rebuild()
    stores = [now.store, before.store]
    counted(yaml, "safe_load", "parsed")
    skilllib.seed_builtin_skills(stores[0])
    assert counts == {"parsed": 4}
    skilllib.seed_builtin_skills(stores[0])
    skilllib.seed_builtin_skills(stores[1])     # another data root, the same templates
    assert counts == {"parsed": 4}
    change_two(now)
    skilllib.seed_builtin_skills(stores[0])
    assert counts == {"parsed": 8}
    assert frontmatter.meta(SKILL.format(name="x", body="y"))[0] and counts["parsed"] == 9
