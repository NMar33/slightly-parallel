"""Deterministic data for the synthetic profile A/B. Uses published aggregates only."""

from __future__ import annotations

import asyncio
import csv
import json
import math
import random
import statistics
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

from profile_support import MissingPublishedTurns, verify_published_inventory
from terminal_poll import chatstore

# isort: split

from backend.entities import ENTITIES, NOTE_IMAGE_COLUMNS, NOTE_VERSION_COLUMNS

from backend import docs_md, msgledger, sessions

SEED = 261204
VERSION = 1
PUBLICATION_POLL_INTERVAL_S = .1
DEFAULT_AT = datetime(2024, 1, 15, 12)
WORDS = (b"request response project task dashboard workspace review signal sample monitor "
         b"terminal search snapshot publish fixture status analytics usage timing resource ")


def distribution(size: int, total: int, minimum: int, anchors: dict[int, int]) -> tuple[int, ...]:
    """Fill between zero-based order statistics while preserving the exact sum."""
    points = {0: minimum, **anchors}
    low, high = [0] * size, [0] * size
    for (start, left), (end, right) in zip(sorted(points.items()), sorted(points.items())[1:]):
        low[start:end + 1] = [left] * (end - start + 1)
        high[start:end + 1] = [right] * (end - start + 1)
    for rank, value in points.items():
        low[rank] = high[rank] = value
    room = sum(high) - sum(low)
    available = total - sum(low)
    if size - 1 not in points or not 0 <= available <= room:
        raise ValueError("profile total is outside the rank bounds")
    if not room:
        return tuple(low)
    values = [a + (b - a) * available // room for a, b in zip(low, high, strict=True)]
    residual = total - sum(values)
    for slot in range(size - 1, -1, -1):
        if residual and values[slot] < high[slot]:
            values[slot] += 1
            residual -= 1
    return tuple(values)


@dataclass(frozen=True)
class Profile:
    chat_counts: tuple[int, ...]
    turns: tuple[int, ...]
    chat_bytes: tuple[int, ...]
    usage_rows: tuple[int, ...]
    usage_bytes: int
    tasks: int
    task_ledger_bytes: int
    task_docs: int
    task_doc_bytes: int
    notes: int
    versions: int
    images: int
    note_doc_bytes: int
    image_bytes: int
    messages: int
    message_bytes: int


DEFAULT_PROFILE = Profile(
    (235, 24, 6, 5, 4, 3, 2, 2, 1, 1, 1, 0, 0, 0, 0, 0, 0),
    distribution(284, 12499, 1, {141: 9, 142: 9, 255: 104, 269: 166, 283: 3176}),
    distribution(284, 35782451, 2000, {141: 61796, 142: 61797, 255: 262447, 269: 325875, 283: 6036241}),
    distribution(229, 132310, 1, {114: 30, 206: 1509, 217: 3364, 228: 12426}), 34480154,
    1170, 425599, 1169, 4231458, 201, 360, 368, 6625882, 94879150, 5951, 6012501,
)


@dataclass(frozen=True)
class SeededProfile:
    data: Path
    project_dirs: dict[str, Path]
    agents: dict[str, str]
    tasks: dict[str, str]
    turns: dict[str, int]
    session_id: str
    seed: int
    at: datetime
    report: dict

    @property
    def project(self) -> str:
        return next(iter(self.project_dirs))

    @property
    def agent(self) -> str:
        return next(iter(self.agents))

    @property
    def task(self) -> str:
        return next(iter(self.tasks))

    @property
    def transcript(self) -> Path:
        return chatstore.folder(self.data, self.project, self.agent) / "chat.md"


def _share(total: int, count: int):
    if total < 0 or count < 0:
        raise ValueError("profile byte budget is below the encoded minimum")
    if not count:
        if total:
            raise ValueError("profile has bytes with no records")
        return
    each, remainder = divmod(total, count)
    yield from (each + (index < remainder) for index in range(count))


def _words(size: int, offset: int = 0) -> bytes:
    if size < 0:
        raise ValueError("profile byte budget is below the encoded minimum")
    shift = offset % len(WORDS)
    return ((WORDS[shift:] + WORDS[:shift]) * (size // len(WORDS) + 1))[:size]


def _csv_bytes(columns, rows) -> bytes:
    stream = StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode()


def _ledger(path: Path, columns, rows, *, target: int | None = None, padding: str = "") -> None:
    raw = _csv_bytes(columns, rows)
    if target is not None:
        for row, count in zip(rows, _share(target - len(raw), len(rows)), strict=True):
            row[padding] += _words(count, len(raw)).decode()
        raw = _csv_bytes(columns, rows)
        if len(raw) != target:
            raise ValueError("CSV padding changed quoting")
    path.write_bytes(raw)


def _turn_header(index: int, stamp: datetime, task: str, slot: int) -> bytes:
    return (f"\n## Turn {index} · {stamp.isoformat(timespec='seconds')}\n"
            f"**User**: Investigate {task} in synthetic sample {slot}.\n**Agent**: ").encode()


def _chat(folder, agent, project, cwd, count, size, tasks, at, slot, tool):
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({
        "agent_id": agent, "agent_name": f"Synthetic chat {slot}", "project": project,
        "created_date": at.strftime("%y%m-%d"), "last_active": at.isoformat(), "cwd": str(cwd),
        "tool": tool, "session_ref": f"profile-session-{slot:04d}",
    }), encoding="utf-8")
    header = f"# Chat log — {agent}\n".encode()
    first = at - timedelta(seconds=20 * (count - 1))
    lines = []
    for index in range(count):
        stamp = first + timedelta(seconds=20 * index)
        task = tasks[index % len(tasks)]
        lines.append(_turn_header(index + 1, stamp, task, slot))
    with (folder / "chat.md").open("wb") as stream:
        stream.write(header)
        available = size - len(header) - sum(len(line) + 1 for line in lines)
        for index, (line, length) in enumerate(zip(lines, _share(available, count), strict=True)):
            stream.write(line + _words(length, slot + index) + b"\n")
    return sessions._session_id(project, agent, first)


def _usage_json(slot: int, index: int, turn: int, at: datetime, tool: str) -> bytes:
    model = {"claude-code": "claude-opus-4-5", "codex": "gpt-5", "opencode": "synthetic-opencode"}[tool]
    row = {"id": f"sample-{slot}-{index}", "turn": turn, "at": at.isoformat(), "tool": tool, "model": model,
           "new": 1000 + index % 500, "output": 20 + index % 100, "cache": index % 3 * 1500,
           "cache_write": 0, "thinking": 0}
    return json.dumps(row, separators=(",", ":")).encode()


def _usage(folder, slot, count, turn_count, at, tool, widths):
    with (folder / "usage.jsonl").open("wb") as stream:
        for index in range(count):
            raw = _usage_json(slot, index, index % turn_count + 1, at, tool)
            padding = next(widths) - len(raw) - 1
            if padding < 0:
                raise ValueError("usage record exceeds its byte budget")
            stream.write(raw + (b" " * padding) + b"\n")


def _detail(path, text: str, size: int, offset: int) -> None:
    payload = text.encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload + _words(size - len(payload) - 1, offset) + b"\n")


MINI_PROFILE = Profile((2, 1, 0), (1, 2, 4), (300, 600, 1200), (1, 4), 1400,
                       9, 6000, 8, 4000, 3, 5, 5, 6000, 10000, 12, 18000)


def _task_data(data, bindings, profile, at):
    rows = []
    doc_sizes = iter(_share(profile.task_doc_bytes, profile.task_docs))
    tasks_by_project: dict[str, list[str]] = {}
    for slot, ((task, project), agent) in enumerate(bindings):
        title = f"Synthetic profile task {slot}"
        row = {"id": task, "project": project, "agent_id": agent, "created_date": at.strftime("%y%m-%d"),
               "created_time": at.strftime("%H:%M"), "lane": "Synthetic profile", "title": title + " ",
               "status": ("todo", "doing", "done", "agent", "review")[slot % 5]}
        tasks_by_project.setdefault(project, []).append(task)
        if slot < profile.task_docs:
            row["md_ref"] = f"task_details/{task}.md"
            _detail(data / row["md_ref"], docs_md.build_detail({
                "title": title, "project": project, "l2": "Synthetic task data.", "l4": "Investigation summary.\n",
            }, task), next(doc_sizes), slot)
        rows.append(row)
    _ledger(data / "tasks.csv", ENTITIES["task"].columns, rows, target=profile.task_ledger_bytes, padding="title")
    return tasks_by_project


def _png_width(size: int) -> int:
    return math.isqrt((size - 300) // 3) - 1


def _png(size: int, rng: random.Random) -> tuple[bytes, int]:
    def chunk(name, payload):
        return (struct.pack("!I", len(payload)) + name + payload +
                struct.pack("!I", zlib.crc32(name + payload)))

    width = _png_width(size)
    rows = b"".join(b"\x00" + rng.randbytes(3 * width) for _ in range(width))
    header = chunk(b"IHDR", struct.pack("!IIBBBBB", width, width, 8, 2, 0, 0, 0))
    data = chunk(b"IDAT", zlib.compress(rows, level=0))
    padding = size - 8 - len(header) - len(data) - 24
    return b"\x89PNG\r\n\x1a\n" + header + data + chunk(b"spFi", rng.randbytes(padding)) + chunk(b"IEND", b""), width


def _note_data(data, agents, profile, at, rng):
    notes, versions, images = [], [], []
    doc_sizes = iter(_share(profile.note_doc_bytes, profile.notes + profile.versions))
    image_sizes = iter(_share(profile.image_bytes, profile.images))
    for slot, (version_count, image_count) in enumerate(zip(_share(profile.versions, profile.notes),
                                                            _share(profile.images, profile.notes), strict=True)):
        agent, project = agents[slot % len(agents)]
        note = f"nt_{slot:08x}"
        title = f"Synthetic note {slot}"
        image_markup = ""
        for _ in range(image_count):
            image = f"ni_{len(images):010x}"
            ref = f"note_images/{note}/{image}.png"
            path = data / ref
            path.parent.mkdir(parents=True, exist_ok=True)
            payload, width = _png(next(image_sizes), rng)
            path.write_bytes(payload)
            images.append({"id": image, "note_id": note, "file": ref, "caption": "Synthetic illustration",
                           "at": at.isoformat(), "agent_id": agent, "width": width, "height": width})
            image_markup += f"\n![Synthetic illustration]({image})\n"
        for n in range(1, version_count + 1):
            ref = f"note_details/{note}/v{n:03d}.md"
            body = f"# {title}\n\nVersion {n}.\n{image_markup}\n"
            _detail(data / ref, body, next(doc_sizes), slot + n)
            words = len((data / ref).read_text(encoding="utf-8").split())
            versions.append({"id": f"{note}#{n}", "note_id": note, "n": n, "at": at.isoformat(),
                             "agent_id": agent, "title": title, "kind": "context", "words": words, "file": ref})
        ref = f"note_details/{note}.md"
        _detail(data / ref, docs_md.build_detail({
            "title": title, "project": project, "kind": "context", "version": version_count,
            "l2": "Synthetic note data.", "l4": f"{image_markup}\n",
        }, note), next(doc_sizes), slot)
        notes.append({"id": note, "project": project, "agent_id": agent, "title": title, "kind": "context",
                      "created_date": at.strftime("%y%m-%d"), "created_time": at.strftime("%H:%M"),
                      "updated_at": at.isoformat(), "updated_by": agent, "versions_n": version_count, "md_ref": ref})
    _ledger(data / "notes.csv", ENTITIES["note"].columns, notes)
    _ledger(data / "note_versions.csv", NOTE_VERSION_COLUMNS, versions)
    _ledger(data / "note_images.csv", NOTE_IMAGE_COLUMNS, images)


def _message_data(data, agents, profile, at, rng):
    rows = []
    for slot in range(profile.messages):
        source, target = rng.sample(agents, 2)
        sent = (at - timedelta(seconds=profile.messages - slot)).isoformat()
        rows.append({"id": f"msg_{slot:08x}", "project": source[1], "from_agent": source[0],
                     "to_agent": target[0], "text": f"Synthetic message {slot}. ", "sent_at": sent,
                     "delivered_at": sent, "delivered_via": "hook", "landed_at": sent,
                     "landed_turn": 1, "read_at": sent})
    _ledger(data / "messages.csv", msgledger.COLUMNS, rows, target=profile.message_bytes, padding="text")


def seed_data(work: Path, *, profile: Profile = DEFAULT_PROFILE, seed: int = SEED,
              at: datetime = DEFAULT_AT) -> SeededProfile:
    """Create a new private data root and verify its generated inventory."""
    work = work.resolve()
    data = work / "data"
    data.mkdir(mode=0o700, parents=True)
    at = at.replace(tzinfo=None, microsecond=0)
    rng = random.Random(seed)
    repo_root = work / "repos"
    repo_root.mkdir(mode=0o700)
    project_dirs = {f"profile-{index:02d}": repo_root / f"profile-{index:02d}"
                    for index in range(len(profile.chat_counts))}
    agents, tools = {}, {}
    for (project, directory), count in zip(project_dirs.items(), profile.chat_counts, strict=True):
        directory.mkdir()
        chatstore.chats_root(data, project).mkdir(parents=True)
        for _ in range(count):
            index = len(agents)
            prefix, tool = (("cc", "claude-code") if index < 2 or index % 20 < 10 else
                            ("codex", "codex") if index % 20 < 19 else ("oc", "opencode"))
            agent = f"{prefix}-{index:08x}"
            agents[agent], tools[agent] = project, tool
    _ledger(data / "integrations.csv", ("project", "path"), [
        {"project": project, "path": str(directory)} for project, directory in project_dirs.items()
    ])
    agent_rows = list(agents.items())
    bindings = [(f"tk_{slot:08x}", agent_rows[slot % len(agents)]) for slot in range(profile.tasks)]
    tasks = {task: project for task, (_, project) in bindings}
    task_ids = _task_data(data, [((task, project), agent) for task, (agent, project) in bindings], profile, at)
    chat_shape = list(zip(profile.turns, profile.chat_bytes, strict=True))
    rng.shuffle(chat_shape)
    usage_counts = list(profile.usage_rows) + [0] * (len(agents) - len(profile.usage_rows))
    # Keep a usage-bearing chat at the primary replay target.
    primary_usage = usage_counts.pop(len(profile.usage_rows) // 2)
    rng.shuffle(usage_counts)
    usage_widths = iter(_share(profile.usage_bytes, sum(profile.usage_rows)))
    turns = {}
    session_id = ""
    for slot, ((agent, project), (count, size), usage_count) in enumerate(
        zip(agent_rows, chat_shape, [primary_usage, *usage_counts], strict=True)
    ):
        folder = chatstore.folder(data, project, agent)
        anchor = _chat(folder, agent, project, project_dirs[project], count, size,
                       task_ids.get(project, list(tasks)[:1]), at, slot, tools[agent])
        if slot == 0:
            session_id = anchor
        turns[agent] = count
        if usage_count:
            _usage(folder, slot, usage_count, count, at, tools[agent], usage_widths)
    _note_data(data, agent_rows, profile, at, rng)
    _message_data(data, agent_rows, profile, at, rng)
    seeded = SeededProfile(data, project_dirs, agents, tasks, turns, session_id, seed, at, {})
    seeded.report.update(inspect_data(seeded, profile=profile))
    if seeded.report["differences"]:
        raise ValueError(f"generated profile differs from its target metrics: {sorted(seeded.report['differences'])}")
    return seeded


def _summary(values) -> dict[str, int | float]:
    ordered = sorted(values)
    if not ordered:
        return {key: 0 for key in ("count", "total", "p50", "p90", "p95", "max")}
    return {"count": len(ordered), "total": sum(ordered), "p50": statistics.median(ordered),
            "p90": ordered[math.ceil(.90 * len(ordered)) - 1],
            "p95": ordered[math.ceil(.95 * len(ordered)) - 1], "max": ordered[-1]}


def _ledger_rows(path: Path) -> int:
    with path.open(encoding="utf-8", newline="") as stream:
        return sum(1 for _ in csv.DictReader(stream))


def inspect_data(sample: SeededProfile, *, profile: Profile = DEFAULT_PROFILE) -> dict:
    """Independently measure actual files and report target differences by metric."""
    counts, turns, chat_sizes, usage_rows, usage_bytes = [], [], [], [], 0
    for directory in (sample.data / "projects").iterdir():
        if not directory.is_dir():
            continue
        chats = list(chatstore.chats_root(sample.data, directory.name).iterdir())
        folders = [folder for folder in chats if folder.is_dir()]
        counts.append(len(folders))
        for folder in folders:
            transcript = folder / "chat.md"
            chat_sizes.append(transcript.stat().st_size)
            with transcript.open("rb") as stream:
                turns.append(sum(line.startswith(b"## Turn ") for line in stream))
            log = folder / "usage.jsonl"
            if log.is_file():
                usage_bytes += log.stat().st_size
                with log.open("rb") as stream:
                    usage_rows.append(sum(bool(line.strip()) for line in stream))
    task_docs = list((sample.data / "task_details").glob("*.md"))
    note_docs = list((sample.data / "note_details").rglob("*.md"))
    images = list((sample.data / "note_images").rglob("*.png"))
    observed = {
        "chat_counts": _summary(counts), "turns": _summary(turns), "chat_bytes": _summary(chat_sizes),
        "usage_rows": _summary(usage_rows), "usage_bytes": usage_bytes,
        "tasks": _ledger_rows(sample.data / "tasks.csv"), "task_ledger_bytes": (sample.data / "tasks.csv").stat().st_size,
        "task_docs": len(task_docs), "task_doc_bytes": sum(path.stat().st_size for path in task_docs),
        "notes": _ledger_rows(sample.data / "notes.csv"), "versions": _ledger_rows(sample.data / "note_versions.csv"),
        "images": len(images), "image_rows": _ledger_rows(sample.data / "note_images.csv"),
        "note_docs": len(note_docs), "note_doc_bytes": sum(path.stat().st_size for path in note_docs),
        "image_bytes": sum(path.stat().st_size for path in images),
        "messages": _ledger_rows(sample.data / "messages.csv"), "message_bytes": (sample.data / "messages.csv").stat().st_size,
    }
    target = {
        "chat_counts": _summary(profile.chat_counts), "turns": _summary(profile.turns),
        "chat_bytes": _summary(profile.chat_bytes), "usage_rows": _summary(profile.usage_rows),
        "usage_bytes": profile.usage_bytes, "tasks": profile.tasks, "task_ledger_bytes": profile.task_ledger_bytes,
        "task_docs": profile.task_docs, "task_doc_bytes": profile.task_doc_bytes, "notes": profile.notes,
        "versions": profile.versions, "images": profile.images, "image_rows": profile.images,
        "note_docs": profile.notes + profile.versions, "note_doc_bytes": profile.note_doc_bytes,
        "image_bytes": profile.image_bytes, "messages": profile.messages, "message_bytes": profile.message_bytes,
    }
    differences = {field: {"target": value, "observed": observed[field]} for field, value in target.items()
                   if value != observed[field]}
    return {"seed": sample.seed, "version": VERSION, "at": sample.at.isoformat(),
            "target": target, "observed": observed, "differences": differences}



async def verify_published(api, dataset: SeededProfile, capture_count: int) -> dict[str, str | int]:
    """Check expected identities and all turns, including captures in new sessions."""
    if type(capture_count) is not int or capture_count < 0:
        raise ValueError("capture_count must be a nonnegative integer")
    expected_turns = {**dataset.turns, dataset.agent: dataset.turns[dataset.agent] + capture_count}
    deadline = asyncio.get_running_loop().time() + 3
    while True:
        try:
            return await verify_published_inventory(
                api, dataset.project_dirs, dataset.agents, dataset.tasks, expected_turns, after_baseline=True,
            )
        except MissingPublishedTurns:
            # The last capture may be waiting for the watcher to publish it.
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(PUBLICATION_POLL_INTERVAL_S)
