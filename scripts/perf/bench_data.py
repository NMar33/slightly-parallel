"""Invented data folders of any size, for tests and for the 1x / 2x / 4x bench.

    from bench_data import make_data
    made = make_data(tmp_path / "work", chats=40, tabs=5, tasks=100, seed=7)
    # made.data is the data folder; made.agents, made.tasks and made.turns are its inventory

    backend/.venv/bin/python scripts/perf/bench_data.py plan  --scale 4
    backend/.venv/bin/python scripts/perf/bench_data.py make DIR --scale 4 [--depth 2] [--seed 7]
    backend/.venv/bin/python scripts/perf/bench_data.py make DIR --chats 40 --tabs 5 --tasks 100

``profile_data.seed_data`` writes the projects, chats, usage, tasks, notes and
messages, ``profile_fixture_runtime.seed_git`` the Git histories. Added here:
``work.jsonl`` beside a chat, in the line format of the capture hook
(``_stamp_work`` and ``work_stamp`` in scripts/hooks/capture.py), and the tabs.

Scale k is the 1x folder and k - 1 more parts of the same shapes under other
ids, in the same projects: 2x holds every chat of 1x byte for byte. The number
of projects and the Git histories stay. Depth d is the other axis: the same
number of chats, each d times longer.

One seed gives one content. A folder that is not empty is refused, whatever it
holds, and nothing is ever taken away from it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from profile_data import (
    DEFAULT_AT,
    DEFAULT_PROFILE,
    MINI_PROFILE,
    SEED,
    Profile,
    SeededProfile,
    _share,
    distribution,
    seed_data,
)
from profile_fixture_runtime import (
    DEFAULT_COMMITS,
    DEFAULT_RUNTIME,
    GIT_TIMEOUT_S,
    scratch_env,
    seed_git,
)
from profile_replay import apportion

from backend import chatstore, termlib
from backend.hookshared import append_locked

WORK_LOG = "work.jsonl"
LEDGERS = ("tasks.csv", "notes.csv", "note_versions.csv", "note_images.csv", "messages.csv")
#: Files that hold every part's records or this folder's own paths, not one part's.
SHARED = (*LEDGERS, "integrations.csv", f"{termlib.FOLDER}/{termlib.REGISTRY}")
#: Room for the header of a ledger with few rows (a full one spreads it over its rows).
LEDGER_HEADER = 2_000
SMALL_LEDGER = 100
#: The measured images average 258 KB; here they only have to exist.
IMAGE_BYTES = 4_000
COMMIT_BYTES = 2_000
TURN_GAP = timedelta(seconds=20)      # profile_data._chat's distance between two turns
ANSWER_TIME = timedelta(seconds=15)
#: A stamp names at most this many files (capture.work_stamp's own cap) …
STAMP_PATHS = 200
#: … which makes a line of about this size; a chat with more bytes per turn has several stamps a turn.
LONGEST_LINE = 30_000
SHORTEST_LINE = 180                   # a stamp outside a repository
SHORTEST_GIT_LINE = 460
WORDS = "store view tabs search usage board notes queue label chart timer panel route parse merge index".split()


@dataclass(frozen=True)
class Shape:
    """The sizes of a 1x folder."""
    profile: Profile
    tabs: int
    work_bytes: tuple[int, ...]       # one entry per work log, ascending
    commits: tuple[int, ...]          # one entry per repository

    @property
    def chats(self) -> int:
        return sum(self.profile.chat_counts)

    def parts(self, scale: int) -> dict[str, int]:
        """The ``make_data`` counts of ``scale`` such folders."""
        return {"chats": self.chats * scale, "tabs": self.tabs * scale, "tasks": self.profile.tasks * scale}


# The work logs' sizes are order statistics of a used folder (24 December 2026: 369 logs beside 429
# chats), read by stat() only and rounded, brought to the 284 chats of DEFAULT_PROFILE.
DEFAULT_SHAPE = Shape(
    DEFAULT_PROFILE, DEFAULT_RUNTIME.live_count + DEFAULT_RUNTIME.ended_count,
    distribution(244, 372_000_000, 180, {
        43: 180, 61: 1_300, 98: 16_000, 122: 21_500, 146: 75_000, 171: 220_000, 195: 680_000, 207: 1_500_000,
        219: 2_700_000, 231: 5_800_000, 239: 17_900_000, 241: 23_100_000, 242: 69_800_000, 243: 82_200_000}),
    DEFAULT_COMMITS)
MINI_SHAPE = Shape(replace(MINI_PROFILE, image_bytes=5 * IMAGE_BYTES), 2, (180, 2_000, 40_000), (6, 4, 2))


def pick(values: Sequence[int], count: int) -> tuple[int, ...]:
    """``count`` of the sorted values, evenly spread; k times as many as there are gives each k times."""
    ordered, size = sorted(values), len(values)
    return tuple(ordered[(2 * index + 1) * size // (2 * count)] for index in range(count))


def resize(shape: Shape, chats: int, tasks: int, depth: int = 1) -> Shape:
    """The shape for another number of chats and tasks, each chat ``depth`` times as long."""
    if chats < 2 or tasks < 1 or depth < 1:
        raise ValueError("needs at least two chats (messages go between them), one task and depth 1")
    base = shape.profile

    def of(count: int) -> int:
        return max(1, round(count * chats / shape.chats))

    def rows_bytes(total: int, count: int, rows: int) -> int:
        return total * rows // count + (LEDGER_HEADER if rows < SMALL_LEDGER and rows != count else 0)

    usage = tuple(rows * depth for rows in pick(base.usage_rows, of(len(base.usage_rows))))
    docs = min(tasks, round(base.task_docs * tasks / base.tasks))
    notes, images, messages = of(base.notes), of(base.images), of(base.messages)
    versions = max(notes, of(base.versions))
    profile = Profile(
        chat_counts=tuple(apportion(chats, base.chat_counts)),
        turns=tuple(turns * depth for turns in pick(base.turns, chats)),
        chat_bytes=tuple(size * depth for size in pick(base.chat_bytes, chats)),
        usage_rows=usage, usage_bytes=base.usage_bytes * sum(usage) // sum(base.usage_rows),
        tasks=tasks, task_ledger_bytes=rows_bytes(base.task_ledger_bytes, base.tasks, tasks),
        task_docs=docs, task_doc_bytes=base.task_doc_bytes * docs // base.task_docs,
        notes=notes, versions=versions, images=images,
        note_doc_bytes=base.note_doc_bytes * (notes + versions) // (base.notes + base.versions),
        image_bytes=IMAGE_BYTES * images,
        messages=messages, message_bytes=rows_bytes(base.message_bytes, base.messages, messages),
    )
    work = tuple(size * depth for size in pick(shape.work_bytes, min(chats, of(len(shape.work_bytes)))))
    return Shape(profile, shape.tabs, work, tuple(of(count) for count in shape.commits))


# -- work.jsonl --------------------------------------------------------


def _file_name(rng: random.Random, length: int) -> str:
    name = f"src/{rng.choice(WORDS)}/{rng.choice(WORDS)}_{rng.randrange(10**6):06d}"
    while len(name) < length - len(".py"):
        name += "_" + rng.choice(WORDS)
    return name[:length - len(".py")].rstrip("_") + ".py"


def _path_length(line: int) -> int:
    """How long a file's name is, for a full list of them to fill a line of this size."""
    return max(40, min(110, line // STAMP_PATHS - 45))


def _widths(files: list[dict]) -> list[int]:
    return [len(json.dumps(entry)) + len(", ") for entry in files]


def _edited_files(rng: random.Random, length: int) -> list[dict]:
    """Uncommitted files as a stamp lists them; more than one stamp holds, so that the list drifts."""
    files: list[dict] = []
    for _ in range(STAMP_PATHS + STAMP_PATHS // 4):
        entry = {"path": _file_name(rng, length), "add": rng.randrange(400), "del": 0}
        if rng.random() < .3:
            entry["del"] = rng.randrange(80)
        else:
            entry["new"] = True
        files.append(entry)
    return files


NO_TOUCHED = '"touched": []'


def _filled(line: str, size: int) -> bytes:
    """One stamp's JSON as a line of exactly ``size`` bytes: a touched file takes the missing length."""
    missing = size - len(line) - 1
    if missing < 0:
        raise ValueError(f"a stamp of {len(line) + 1} bytes does not fit {size}")
    if missing > len('""'):
        line = line.replace(NO_TOUCHED, '"touched": ["' + "n" * (missing - len('""')) + '"]')
    else:
        line += " " * missing
    return (line + "\n").encode()


def _plain_line(size: int, turn: int, start: str, end: str) -> bytes:
    """A stamp outside a repository; the hook adds ``started`` when it knows it."""
    stamp: dict = {"turn": turn, "at": end, "head": "", "commits": [], "dirty": None, "changed": [], "touched": []}
    full = json.dumps({**stamp, "started": start, "commit_calls": []})
    return _filled(full if len(full) < size else json.dumps(stamp), size)


def _git_line(size: int, turn: int, start: str, end: str, head: str, commits: list[str],
              files: list[dict], widths: list[int]) -> bytes:
    """A stamp in a repository, with as many of the edited files as fit; ``widths`` is what each takes."""
    calls = [[start, end]] if commits else []

    def stamp(count: int) -> str:
        listed = files[:count]
        return json.dumps({
            "turn": turn, "at": end, "head": head, "commits": commits,
            "dirty": {"files": count, "add": sum(f["add"] for f in listed), "del": sum(f["del"] for f in listed),
                      "paths": listed},
            "dirty_changed": [f["path"] for f in listed[:2]], "touched": [], "started": start, "commit_calls": calls})

    room = size - len(stamp(2)) - 12     # the totals' digits grow with the list
    count = 2
    for width in widths[2:STAMP_PATHS]:
        room -= width
        if room < 0:
            break
        count += 1
    return _filled(next(line for line in map(stamp, (count, 1, 0)) if len(line) < size), size)


def write_work_log(path: Path, size: int, turns: int, last: datetime, rng: random.Random, commits: Sequence[str]) -> None:
    """A chat's work log of exactly ``size`` bytes: at most one stamp a turn, the chat's last turns,
    unless a line would grow past LONGEST_LINE. Then a turn has several, as when a helper's report
    wakes the agent again."""
    git = bool(commits) and size >= SHORTEST_GIT_LINE
    lines = max(1, min(turns, size // (SHORTEST_GIT_LINE if git else SHORTEST_LINE)))
    if git:
        lines = max(lines, -(-size // LONGEST_LINE))
    files = _edited_files(rng, _path_length(size // lines)) if git else []
    widths = _widths(files)
    first = last - TURN_GAP * (turns - 1)
    head = rng.randrange(len(commits)) if git else 0
    with path.open("wb") as out:
        for index, length in enumerate(_share(size, lines)):
            turn = index * turns // lines + 1 if lines > turns else turns - lines + index + 1
            began = first + TURN_GAP * (turn - 1)
            start, end = (at.isoformat(timespec="seconds") for at in (began, began + ANSWER_TIME))
            if not git:
                out.write(_plain_line(length, turn, start, end))
                continue
            made = []
            if head + 1 < len(commits) and rng.random() < .1 and length > 2 * SHORTEST_GIT_LINE:
                head += 1
                made = [commits[head]]
            shift = index // 8 % len(files)
            out.write(_git_line(length, turn, start, end, commits[head], made,
                                files[shift:] + files[:shift], widths[shift:] + widths[:shift]))


def work_log(made: SeededProfile, agent: str) -> Path:
    return chatstore.folder(made.data, made.agents[agent], agent) / WORK_LOG


def turn_stamper(made: SeededProfile, agent: str) -> Callable[[int, datetime], None]:
    """Appends one stamp to the chat's work log for a turn that began at the given time, under the
    lock the capture hook takes. The stamp is as long as the log's lines are on average."""
    path, rng = work_log(made, agent), _rng(made, f"turns-{agent}")
    commits = _commits(made).get(made.agents[agent], [])
    size = min(LONGEST_LINE, max(SHORTEST_GIT_LINE, path.stat().st_size // made.turns[agent])) if path.exists() else SHORTEST_GIT_LINE
    files = _edited_files(rng, _path_length(size))
    widths = _widths(files)

    def stamp(turn: int, began: datetime) -> None:
        moments = began.isoformat(timespec="seconds"), (began + ANSWER_TIME).isoformat(timespec="seconds")
        line = _git_line(size, turn, *moments, commits[-1], [], files, widths) if commits else _plain_line(size, turn, *moments)
        append_locked(path, line.decode())

    return stamp


def _commits(made: SeededProfile) -> dict[str, list[str]]:
    """Every project's commits, oldest first."""
    return {
        project: subprocess.run(["git", "-C", str(folder), "rev-list", "--reverse", "HEAD"], check=True,
                                capture_output=True, text=True, env=scratch_env(), timeout=GIT_TIMEOUT_S).stdout.split()
        for project, folder in made.project_dirs.items() if (folder / ".git").exists()
    }


def _rng(made: SeededProfile, what: str) -> random.Random:
    return random.Random(f"{made.seed}-{what}")


def _add_work_logs(made: SeededProfile, sizes: Sequence[int]) -> None:
    """The largest logs go to the longest chats, as in the measured folder; the others at random to
    chats long enough for them at LONGEST_LINE a turn."""
    commits, rng = _commits(made), _rng(made, "work")
    free = sorted(made.turns, key=lambda agent: (-made.turns[agent], agent))
    for rank, size in enumerate(sorted(sizes, reverse=True)):
        able = sum(made.turns[agent] * LONGEST_LINE >= size for agent in free)
        agent = free.pop(0 if rank < len(sizes) // 50 or able < 2 else rng.randrange(able))
        write_work_log(work_log(made, agent), size, made.turns[agent], made.at, _rng(made, agent),
                       commits.get(made.agents[agent], []))


# -- the folder --------------------------------------------------------


def _add_tabs(made: SeededProfile, first: int, count: int, agents: Sequence[str]) -> None:
    """Registered tabs, asleep: no program runs. The first ones belong to ``agents``."""
    for slot in range(count):
        agent = agents[slot] if slot < len(agents) else ""
        project = made.agents.get(agent, made.project)
        termlib.put(made.data, {
            "id": f"tbench{first + slot:05d}", "backend": "tmux", "kind": "shell", "role": "chat" if agent else "shell",
            "project": project, "cwd": str(made.project_dirs[project]), "label": f"bench-{first + slot}",
            "agent_id": agent, "asleep": True, "created": made.at.isoformat(),
        })


def _make(root: Path, shape: Shape, tabs: int, seed: int, at: datetime) -> SeededProfile:
    if root.exists() and any(root.iterdir()):
        raise FileExistsError(f"{root} is not empty; name a new folder")
    made = seed_data(root, profile=shape.profile, seed=seed, at=at)
    spec = replace(DEFAULT_RUNTIME, repository_commits=shape.commits,
                   repository_bytes=tuple(count * COMMIT_BYTES for count in shape.commits))
    # A day before ``at`` in any time zone, so that no commit lies after the chats.
    newest = int((made.at.replace(tzinfo=timezone.utc) - timedelta(days=1)).timestamp())
    seed_git(root, made.project_dirs, spec=spec, seed=seed, newest=newest)
    _add_work_logs(made, shape.work_bytes)
    _add_tabs(made, 0, tabs, list(made.agents))
    return made


def make_data(root: Path, chats: int = DEFAULT_SHAPE.chats, tabs: int = DEFAULT_SHAPE.tabs,
              tasks: int = DEFAULT_PROFILE.tasks, seed: int = SEED, *, depth: int = 1, at: datetime = DEFAULT_AT,
              shape: Shape = DEFAULT_SHAPE) -> SeededProfile:
    """A data folder ``root/data`` (its repositories in ``root/repos``) with exactly these counts,
    the sizes drawn from ``shape``. ``at`` is the local time of the last turns."""
    if tabs < 0:
        raise ValueError("tabs cannot be negative")
    return _make(Path(root), resize(shape, chats, tasks, depth), tabs, seed, at)


def data_files(made: SeededProfile) -> list[str]:
    """The files under the data folder, without the lock a ledger edit leaves."""
    return sorted(path.relative_to(made.data).as_posix() for path in made.data.rglob("*")
                  if path.is_file() and path.suffix != ".lock")


_IDS = re.compile(rb"\b(cc-|codex-|oc-|tk_|nt_|ni_|msg_)([0-9a-f]{10}|[0-9a-f]{8})\b")


def _moved(profile: Profile, chats: int, part: int) -> Callable[[bytes], bytes]:
    """Every id of the 1x folder, moved up past the parts before this one; no length changes."""
    step = {b"tk_": profile.tasks, b"nt_": profile.notes, b"ni_": profile.images, b"msg_": profile.messages}

    def move(match: re.Match[bytes]) -> bytes:
        prefix, number = match.groups()
        return prefix + b"%0*x" % (len(number), int(number, 16) + part * step.get(prefix, chats))

    return lambda raw: _IDS.sub(move, raw)


def _add_part(made: SeededProfile, base: SeededProfile, shape: Shape, part: int, files: Sequence[str],
              rows: dict[str, bytes], commits: dict[str, list[str]]) -> SeededProfile:
    moved = _moved(shape.profile, shape.chats, part)

    def name(text: str) -> str:
        return moved(text.encode()).decode()

    agents = {name(agent): project for agent, project in base.agents.items()}
    grown = replace(made, agents=made.agents | agents,
                    turns=made.turns | {name(agent): count for agent, count in base.turns.items()},
                    tasks=made.tasks | {name(task): project for task, project in base.tasks.items()})
    for ledger, body in rows.items():
        with (base.data / ledger).open("ab") as out:
            out.write(moved(body))
    for relative in files:
        source, target = base.data / relative, base.data / name(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.name == WORK_LOG:
            agent = target.parent.name
            write_work_log(target, source.stat().st_size, grown.turns[agent], base.at, _rng(base, agent),
                           commits.get(agents[agent], []))
            continue
        raw = source.read_bytes()
        if source.suffix != ".png":
            # A usage record has an id of its own, which the server counts once.
            raw = moved(raw).replace(b'"id":"sample-', b'"id":"part%02d-' % part)
        target.write_bytes(raw)
    _add_tabs(grown, part * shape.tabs, shape.tabs, list(agents))
    return grown


def make_scaled(root: Path, scale: int, seed: int = SEED, *, depth: int = 1, at: datetime = DEFAULT_AT,
                shape: Shape = DEFAULT_SHAPE) -> SeededProfile:
    """The bench's folder at ``scale``: ``scale`` times the chats, turns, tabs, tasks and work logs of 1x."""
    if not 1 <= scale < 100:
        raise ValueError("scale is a whole number from 1 to 99")
    one = resize(shape, shape.chats, shape.profile.tasks, depth)
    made = base = _make(Path(root), one, one.tabs, seed, at)
    files = [name for name in data_files(base) if name not in SHARED]
    rows = {ledger: (base.data / ledger).read_bytes().split(b"\n", 1)[1] for ledger in LEDGERS}
    commits = _commits(base)
    for part in range(1, scale):
        made = _add_part(made, base, one, part, files, rows, commits)
    return made


def pinned(made: SeededProfile, count: int = 4) -> list[tuple[str, int, int]]:
    """The chats a bench asks for by name, as (agent, turns, work log bytes): the largest work logs,
    one chat of each shape. Every scale has the same shapes, so two runs, and two sizes, compare the
    same request. A chat taken by its place in the list has another length at every scale."""
    shapes: dict[tuple[int, int], str] = {}
    for agent in sorted(made.agents):
        log = work_log(made, agent)
        if log.exists():
            shapes.setdefault((log.stat().st_size, made.turns[agent]), agent)
    return [(shapes[size, turns], turns, size) for size, turns in sorted(shapes, reverse=True)[:count]]


def content(made: SeededProfile, relative: str) -> bytes:
    """A file's bytes with the folder's own path taken out, as text and as JSON writes it."""
    raw = (made.data / relative).read_bytes()
    own = str(made.data.parent)
    return raw.replace(json.dumps(own)[1:-1].encode(), b"ROOT").replace(own.encode(), b"ROOT")


def tree_digest(made: SeededProfile) -> str:
    """One hash over every data file's name and content, and every repository's last commit."""
    whole = hashlib.sha256()
    for relative in data_files(made):
        whole.update(f"{relative}\0{hashlib.sha256(content(made, relative)).hexdigest()}\n".encode())
    for project, commits in sorted(_commits(made).items()):
        whole.update(f"{project}\0{commits[-1]}\n".encode())
    return whole.hexdigest()


def plan(shape: Shape, tabs: int) -> dict[str, int]:
    """What a folder of this shape holds, without writing it. The bytes leave out the small index
    files (meta.json, the note ledgers, the tab list)."""
    profile = shape.profile
    return {
        "chats": shape.chats, "turns": sum(profile.turns), "tasks": profile.tasks, "tabs": tabs,
        "work logs": len(shape.work_bytes), "work log bytes": sum(shape.work_bytes),
        "bytes": (sum(shape.work_bytes) + sum(profile.chat_bytes) + profile.usage_bytes + profile.task_ledger_bytes
                  + profile.task_doc_bytes + profile.note_doc_bytes + profile.image_bytes + profile.message_bytes),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, text in (("plan", "print the sizes, write nothing"), ("make", "write a new folder")):
        sub = commands.add_parser(command, help=text)
        if command == "make":
            sub.add_argument("folder", type=Path)
            sub.add_argument("--seed", type=int, default=SEED)
            sub.add_argument("--at", type=datetime.fromisoformat, default=DEFAULT_AT, help="local time of the last turns")
        sub.add_argument("--scale", type=int, help="a whole multiple of the 1x folder, in place of the counts")
        for option, value in DEFAULT_SHAPE.parts(1).items():
            sub.add_argument(f"--{option}", type=int, default=value)
        sub.add_argument("--depth", type=int, default=1, help="each chat this many times longer")
    args = parser.parse_args(argv)
    counts = {name: getattr(args, name) for name in DEFAULT_SHAPE.parts(1)}
    try:
        if args.command == "plan":
            counts = DEFAULT_SHAPE.parts(args.scale) if args.scale else counts
            row = plan(resize(DEFAULT_SHAPE, counts["chats"], counts["tasks"], args.depth), counts["tabs"])
        else:
            made = (make_scaled(args.folder, args.scale, args.seed, depth=args.depth, at=args.at) if args.scale
                    else make_data(args.folder, **counts, seed=args.seed, depth=args.depth, at=args.at))
            sizes = [(made.data / name).stat().st_size for name in data_files(made)]
            row = {"chats": len(made.agents), "turns": sum(made.turns.values()), "tasks": len(made.tasks),
                   "files": len(sizes), "bytes": sum(sizes), "sha256": tree_digest(made)}
    except (ValueError, FileExistsError) as error:
        parser.exit(2, f"{error}\n")
    for name, value in row.items():
        print(f"{name:15}{value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
