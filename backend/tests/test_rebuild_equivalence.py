"""A rebuild that follows changes gives the same tables as a full rebuild.

One store lives through a chain of changes to the chat logs and rebuilds
after each step (the incremental path); after each step a new store built
from scratch over the same files must hold the same rows in every table
derived from the chats, in the same order, and the same agents. Both
stores are in one process (turn prints hash with Python's ``hash``). Only the public entry is
used, ``ViewStore(root).rebuild()`` and ``query``/``agents``, so the test
holds for any way the rebuild is done.

Synthetic chats always run. ``REBUILD_EQUIVALENCE_DATA=<data root>`` adds a run
over a copy of real data (the root is only read: the chats are copied).
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
from pathlib import Path
from typing import Any, Callable

import pytest

from backend.db import ViewStore

PROJECTS = ("alpha", "beta", "gamma")
TABLES = tuple(ViewStore._DERIVED_TABLES)

# What turns say: every kind of mark the derived tables collect.
SAYINGS = (
    "#done tk_aaaa0001 shipped",
    "look at tk_bbbb0002 and tk_cccc0003",
    "#now fix the login timeout",
    "#now-todo sort the cards",
    "#prompt write the release notes",
    "#vision the board is the spine",
    "#rule never rewrite history",
    "#important the export is broken",
    "#think tk_bbbb0002",
    "#think-off tk_bbbb0002",
    "#easy tk_cccc0003",
    "#pin this one",
    "plain words with no mark",
    "a second plain line\nwith two lines",
)

# Long prompts sent again in other chats, word for word or with one line
# changed: they make the near-duplicate groups of turn_prints, whose label
# is the smallest member's key and moves when chats come and go.
_REPORT = ("Read the whole log of yesterday and write the report for the lead with every change "
           "every failure and every open question in plain words with numbers and their units")
_REVIEW = ("Review the diff of this branch for correctness and safety then list each finding with "
           "the file the line the failure scenario and the fix you would make and stop there")
LONG = (
    _REPORT,
    _REPORT + "\nand keep it under two hundred words",
    _REVIEW,
    "#prompt " + _REVIEW + "\nand say which finding matters most",
)


# -- the files, written the way the capture hook writes them ---------------


def _write(path: Path, text: str) -> None:
    """A new file renamed over the old one, as the writers do."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _at(n: int) -> str:
    day, minute = divmod(n * 7, 24 * 60)
    return f"2026-11-{1 + day % 28:02d}T{minute // 60:02d}:{minute % 60:02d}:00"


class Chats:
    """The chats on disk, and what the chain may do to them."""

    def __init__(self, root: Path, rng: random.Random, projects: tuple[str, ...] = PROJECTS):
        self.root = root
        self.rng = rng
        self.projects = projects
        self.clock = 0
        self.where: dict[str, str] = {}  # agent → project
        self.turns: dict[str, int] = {}
        self.serial = 0

    def folder(self, agent: str) -> Path:
        return self.root / "projects" / self.where[agent] / "chats" / agent

    def _meta(self, agent: str, **more: Any) -> None:
        """The chat's meta.json with these keys set (None removes one)."""
        path = self.folder(agent) / "meta.json"
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {"agent_id": agent, "agent_name": agent, "created_date": "2611-01", "tool": "claude-code"}
        meta.update(project=self.where[agent], last_active=_at(self.clock), message_count=self.turns[agent])
        for key, value in more.items():
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value
        _write(path, json.dumps(meta))

    def _turn_text(self, n: int, user: str = "") -> str:
        self.clock += 1
        if not user:
            user = self.rng.choice(LONG) if self.rng.random() < 0.3 else self.rng.choice(SAYINGS)
        said = self.rng.choice(SAYINGS)
        return f"\n## Turn {n} · {_at(self.clock)}\n**User**: {user}\n**Agent**: {said}\n"

    def new_chat(self, project: str | None = None, *, low: bool = False) -> str:
        """``low``: an id that sorts before every other chat's, so its turns
        take over the label of any group they join."""
        self.serial += 1
        prefix = "0000" if low else f"{self.serial:04x}"
        agent = f"cc-{prefix}{self.rng.randrange(16 ** 4):04x}"
        while agent in self.where:
            agent = f"cc-{prefix}{self.rng.randrange(16 ** 4):04x}"
        self.where[agent] = project or self.rng.choice(self.projects)
        self.turns[agent] = 0
        body = f"# Chat log — {agent}\n*Started {_at(self.clock)}. Verbatim captured turns.*\n\n---\n"
        for i in range(self.rng.randint(1, 4)):
            self.turns[agent] += 1
            # Each new chat opens with the next saying in turn, so every
            # kind of mark is said by the operator somewhere; a low chat
            # opens with a long prompt others have sent.
            first = (self.rng.choice(LONG) if low else SAYINGS[self.serial % len(SAYINGS)]) if i == 0 else ""
            body += self._turn_text(self.turns[agent], first)
        _write(self.folder(agent) / "chat.md", body)
        self._meta(agent)
        return agent

    def new_turn(self, agent: str) -> None:
        self.turns[agent] += 1
        path = self.folder(agent) / "chat.md"
        _write(path, path.read_text(encoding="utf-8") + self._turn_text(self.turns[agent]))
        self._meta(agent)

    def edit_meta(self, agent: str) -> None:
        """Only meta.json: a title nothing derived reads, or what decides
        from which turn the chat's commands act."""
        self.clock += 1
        kind = self.rng.choice(["title", "helper", "not_helper", "import", "not_import"])
        if kind == "title":
            self._meta(agent, chat_title=f"title-{self.rng.randrange(1000)}")
        elif kind == "helper":
            self._meta(agent, helper=True)
        elif kind == "not_helper":
            self._meta(agent, helper=None)
        elif kind == "import":
            # Live from a turn below, inside or above the chat's marks.
            self._meta(agent, capture="import", live_from=self.rng.randint(0, self.turns[agent] + 1))
        else:
            self._meta(agent, capture=None, live_from=None)

    def _turn_starts(self, text: str) -> list[int]:
        return [i for i in range(len(text)) if text.startswith("\n## Turn ", i)]

    def edit_middle_turn(self, agent: str) -> None:
        """Not what the hook writes, but what a file can become."""
        path = self.folder(agent) / "chat.md"
        text = path.read_text(encoding="utf-8")
        starts = self._turn_starts(text)
        if not starts:
            return self.new_turn(agent)
        at = starts[len(starts) // 2]
        cut = text.find("**User**: ", at)
        if cut < 0:
            return self.new_turn(agent)
        cut += len("**User**: ")
        _write(path, text[:cut] + self.rng.choice(LONG + SAYINGS) + " edited " + text[cut:])

    def cut_last_turn(self, agent: str) -> None:
        path = self.folder(agent) / "chat.md"
        text = path.read_text(encoding="utf-8")
        starts = self._turn_starts(text)
        if len(starts) < 2:
            return self.new_turn(agent)
        _write(path, text[:starts[-1]] + "\n")
        self.turns[agent] = max(0, self.turns[agent] - 1)
        self._meta(agent)

    def delete_chat(self, agent: str) -> None:
        shutil.rmtree(self.folder(agent))
        del self.where[agent], self.turns[agent]

    def delete_lowest(self) -> str:
        """The chat whose key sorts first: the label of its groups moves."""
        agent = min(self.where, key=lambda a: (self.where[a], a))
        self.delete_chat(agent)
        return agent

    def move_chat(self, agent: str, project: str | None = None) -> None:
        old = self.folder(agent)
        self.where[agent] = project or self.rng.choice([p for p in self.projects if p != self.where[agent]])
        new = self.folder(agent)
        new.parent.mkdir(parents=True, exist_ok=True)
        os.replace(old, new)
        self._meta(agent)

    def any_chat(self) -> str:
        return self.rng.choice(sorted(self.where))


# -- what is compared --------------------------------------------------------


def _row_key(row: dict[str, Any]) -> str:
    return json.dumps(row, sort_keys=True, default=str)


def _tables(store: ViewStore) -> dict[str, list[str]]:
    """Each table's rows in the table's own order (readers rely on it), and
    the agents as the store lists them."""
    out = {t: [_row_key(r) for r in store.query(f"SELECT * FROM {t} ORDER BY rowid")] for t in TABLES}
    out["agents"] = [_row_key(a) for a in store.agents()]
    return out


def _digest(rows: list[str]) -> str:
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]


def _assert_same(live: ViewStore, root: Path, step: str) -> None:
    full = ViewStore(root)
    full.rebuild()
    got, want = _tables(live), _tables(full)
    for table in want:
        if sorted(got[table]) == sorted(want[table]) and got[table] != want[table]:
            first = next(i for i, (a, b) in enumerate(zip(got[table], want[table])) if a != b)
            pytest.fail(f"after {step}: table {table} has the same rows as a full rebuild "
                        f"in another order, first difference at row {first}")
        if got[table] != want[table]:
            missing = [r for r in want[table] if r not in got[table]][:3]
            extra = [r for r in got[table] if r not in want[table]][:3]
            pytest.fail(
                f"after {step}: table {table} differs from a full rebuild — "
                f"{len(got[table])} rows vs {len(want[table])}, digest {_digest(got[table])} vs "
                f"{_digest(want[table])}\nmissing: {missing}\nextra: {extra}")
    assert not live.load_errors or live.load_errors == full.load_errors, step


# -- the chains ---------------------------------------------------------------


def _step(chats: Chats) -> tuple[str, Callable[[], None]]:
    rng = chats.rng
    kind = rng.choice(["new_chat", "new_low_chat", "new_turn", "new_turn", "edit_meta", "edit_meta",
                       "edit_middle_turn", "cut_last_turn", "delete_chat", "delete_lowest",
                       "move_chat", "move_to_first_project", "same_chat_twice", "several_projects"])
    if len(chats.where) < 3 and kind not in ("new_chat", "new_low_chat", "new_turn", "edit_meta"):
        kind = "new_chat"
    agent = chats.any_chat() if chats.where else ""
    first = min(chats.projects)
    if kind == "new_chat":
        return kind, lambda: chats.new_chat()
    if kind == "new_low_chat":
        return kind, lambda: chats.new_chat(first, low=True)
    if kind == "delete_lowest":
        return kind, lambda: chats.delete_lowest()
    if kind == "move_to_first_project":
        if chats.where[agent] == first:
            return f"move_chat {agent}", lambda: chats.move_chat(agent)
        return f"{kind} {agent}", lambda: chats.move_chat(agent, first)
    if kind in ("new_turn", "edit_meta", "edit_middle_turn", "cut_last_turn", "delete_chat", "move_chat"):
        return f"{kind} {agent}", lambda: getattr(chats, kind)(agent)
    if kind == "same_chat_twice":
        def twice() -> None:
            chats.new_turn(agent)
            rng.choice([chats.new_turn, chats.edit_meta, chats.move_chat, chats.cut_last_turn])(agent)
        return f"{kind} {agent}", twice

    def several() -> None:
        for project in rng.sample(chats.projects, 2):
            here = [a for a, p in chats.where.items() if p == project]
            chats.new_turn(rng.choice(here)) if here else chats.new_chat(project)
    return kind, several


def _run_chain(root: Path, chats: Chats, steps: int) -> None:
    live = ViewStore(root)
    live.rebuild()
    _assert_same(live, root, "the first build")
    done: list[str] = []
    for _ in range(steps):
        name, change = _step(chats)
        change()
        done.append(name)
        live.rebuild()
        _assert_same(live, root, " → ".join(done[-4:]))


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_a_rebuild_after_changes_equals_a_full_rebuild(tmp_path: Path, seed: int) -> None:
    root = tmp_path / "data"
    (root / "projects").mkdir(parents=True)
    chats = Chats(root, random.Random(seed))
    for project in PROJECTS:
        for _ in range(5):
            chats.new_chat(project)
    _run_chain(root, chats, steps=25)


def test_every_compared_table_has_rows(tmp_path: Path) -> None:
    """The comparison means something only if the chats fill the tables."""
    root = tmp_path / "data"
    (root / "projects").mkdir(parents=True)
    chats = Chats(root, random.Random(7))
    while chats.serial < len(SAYINGS):
        chats.new_chat(PROJECTS[chats.serial % len(PROJECTS)])
    for project in PROJECTS:
        chats.new_chat(project, low=True)
    store = ViewStore(root)
    store.rebuild()
    empty = [t for t, rows in _tables(store).items() if not rows and t != "skill_uses"]
    assert empty == [], f"no rows in {empty}: the sayings do not reach these tables"
    # Near-duplicate groups that span chats, so a moving label is tested.
    owners: dict[str, set[str]] = {}
    for r in store.query("SELECT agent_id, cluster FROM turn_prints WHERE cluster <> ''"):
        owners.setdefault(r["cluster"], set()).add(r["agent_id"])
    assert any(len(a) > 1 for a in owners.values()), "no group of turn_prints spans two chats"
    # And a chat whose meta says its early turns do not act.
    marks = ("prompt_marks", "keep_marks", "important_tags", "done_tags", "now_tags", "think_tags", "easy_tags")

    def acting(agent: str) -> int:
        return sum(len(store.query(f"SELECT 1 FROM {t} WHERE agent_id = ?", (agent,))) for t in marks)
    agent = max(chats.where, key=acting)
    assert acting(agent) > 0
    chats._meta(agent, capture="import", live_from=chats.turns[agent] + 1)
    store.rebuild()
    assert acting(agent) == 0, "a meta.json edit decides which turns act; the tables must follow it"


REAL = os.environ.get("REBUILD_EQUIVALENCE_DATA", "")

# Defined only with a data root: without one there is no such test at all
# (CI counts a new skip as a failure).
if REAL:
    @pytest.mark.parametrize("seed", [11, 12])
    def test_the_same_holds_on_a_copy_of_real_chats(tmp_path: Path, seed: int) -> None:
        source = Path(REAL)
        rng = random.Random(seed)
        root = tmp_path / "data"
        # Up to four projects whose chats are under 50 MB each (a full rebuild
        # runs after every step); REBUILD_EQUIVALENCE_BIG=1 lets the big ones in.
        def small(chats: Path) -> bool:
            return os.environ.get("REBUILD_EQUIVALENCE_BIG") == "1" or sum(
                f.stat().st_size for f in chats.rglob("*") if f.is_file()) < 50 * 2 ** 20
        projects = sorted(p.name for p in (source / "projects").iterdir()
                          if (p / "chats").is_dir() and small(p / "chats"))
        for name in rng.sample(projects, min(4, len(projects))):
            shutil.copytree(source / "projects" / name / "chats", root / "projects" / name / "chats",
                            ignore=shutil.ignore_patterns("*.lock"))
        if (source / "settings.json").is_file():
            shutil.copy(source / "settings.json", root / "settings.json")
        chats = Chats(root, rng, tuple(sorted(p.name for p in (root / "projects").iterdir())))
        for project in chats.projects:
            for folder in sorted((root / "projects" / project / "chats").iterdir()):
                text = (folder / "chat.md").read_text(encoding="utf-8") if (folder / "chat.md").is_file() else ""
                chats.where[folder.name] = project
                chats.turns[folder.name] = text.count("\n## Turn ")
        _run_chain(root, chats, steps=12)
