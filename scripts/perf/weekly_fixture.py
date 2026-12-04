"""Fixed-size synthetic data and a private Linux dashboard for the weekly check."""

import csv
import hashlib
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import psutil
from compare import scratch_env
from daily_fixture import _seed_repo
from profile_support import MissingPublishedTurns as MissingPublishedTurns
from profile_support import VerifiedFixtureDataLoss as VerifiedWeeklyDataLoss
from profile_support import WrongFixtureData as WrongWeeklyData
from profile_support import check_fixture as _check
from profile_support import verify_published_inventory
from terminal_poll import app_settings, chatstore, server

PROJECT_COUNT = 17
CHAT_COUNT = 300
TURNS_PER_CHAT = 4
TURN_MARKER = b"weekly-turn-000000"
TURN_PATTERN = re.compile(rb"weekly-turn-[0-9]{6}")
FIRST_PROJECT = "weekly-00"
FIRST_AGENT = "cc-00000000"
FIRST_TASK = "tk_00000000"
CHAT_FILES = ("meta.json", "chat.md", "usage.jsonl")


def _read_source(path: Path, message: str, *, after_baseline: bool) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError as exc:
        error = VerifiedWeeklyDataLoss if after_baseline else WrongWeeklyData
        raise error(message) from exc


@dataclass(frozen=True)
class SeededData:
    data: Path
    agents: dict[str, str]  # Agent ID to project.
    tasks: dict[str, str]  # Task ID to project.
    digest: str
    project: str = FIRST_PROJECT
    agent: str = FIRST_AGENT
    task: str = FIRST_TASK

    @property
    def projects(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.agents.values())))

    @property
    def transcript(self) -> Path:
        return chatstore.folder(self.data, self.project, self.agent) / "chat.md"

    def verify_files(self, *, after_baseline: bool = False) -> dict[str, str | int]:
        projects_root = self.data / "projects"
        _check(projects_root.is_dir(), "missing weekly projects folder", verified_loss=after_baseline)
        projects = {path.name for path in projects_root.iterdir() if path.is_dir()}
        expected_projects = set(self.projects)
        _check(expected_projects <= projects, "missing project IDs on disk", verified_loss=after_baseline)
        _check(projects == expected_projects and len(projects) == PROJECT_COUNT, "unexpected project IDs on disk")
        chat_roots = {project: chatstore.chats_root(self.data, project) for project in projects}
        _check(all(folder.is_dir() for folder in chat_roots.values()), "missing weekly chats folder",
               verified_loss=after_baseline)
        chats = {(project, path.name) for project, folder in chat_roots.items()
                 for path in folder.iterdir() if path.is_dir()}
        expected_chats = {(project, agent) for agent, project in self.agents.items()}
        _check(expected_chats <= chats, "missing chat IDs on disk", verified_loss=after_baseline)
        _check(chats == expected_chats and len(chats) == CHAT_COUNT, "unexpected chat IDs on disk")
        digest = hashlib.sha256()
        turns = usage_records = source_bytes = 0
        for agent, project in self.agents.items():
            folder = chatstore.folder(self.data, project, agent)
            for name in CHAT_FILES:
                path = folder / name
                payload = _read_source(path, f"missing {name} for weekly chat {agent}", after_baseline=after_baseline)
                source_bytes += len(payload)
                if name == "chat.md":
                    count = sum(line.startswith(b"## Turn ") for line in payload.splitlines())
                    _check(count >= TURNS_PER_CHAT, f"missing source turns for weekly chat {agent}",
                           verified_loss=after_baseline)
                    turns += count
                    if agent == self.agent:
                        payload, replacements = TURN_PATTERN.subn(TURN_MARKER, payload)
                        _check(replacements == 1, "missing or duplicate fixed-width transcript marker")
                elif name == "usage.jsonl":
                    count = len(payload.splitlines())
                    _check(count >= TURNS_PER_CHAT, f"missing usage records for weekly chat {agent}",
                           verified_loss=after_baseline)
                    usage_records += count
                digest.update(payload)
        for name in ("integrations.csv", "tasks.csv"):
            path = self.data / name
            payload = _read_source(path, f"missing weekly {name}", after_baseline=after_baseline)
            source_bytes += len(payload)
            digest.update(payload)
            if name == "tasks.csv":
                rows = csv.DictReader(payload.decode("utf-8").splitlines())
                _check({"id", "project"} <= set(rows.fieldnames or ()), "malformed weekly tasks file")
                actual = {(row["id"], row["project"]) for row in rows}
                _check(all(task and project for task, project in actual), "malformed weekly task identity")
                _check(set(self.tasks.items()) <= actual, "missing task IDs on disk", verified_loss=after_baseline)
        expected_turns = CHAT_COUNT * TURNS_PER_CHAT
        _check(turns == expected_turns and usage_records == expected_turns, "unexpected source turn or usage count")
        _check(digest.hexdigest() == self.digest, "weekly source data fingerprint changed")
        return {"projects": len(projects), "chats": len(chats), "turns": turns, "usage_records": usage_records,
                "tasks": len(self.tasks), "source_bytes": source_bytes, "source_sha256": self.digest}


def seed(work: Path, today: datetime) -> SeededData:
    """Write 17 projects, 300 chats, 1,200 turns, and one task per chat."""
    data = work / "data"
    data.mkdir(parents=True)
    shell = work / "shell"
    shell.mkdir()
    projects = [f"weekly-{slot:02d}" for slot in range(PROJECT_COUNT)]
    agents = {}
    tasks = {}
    digest = hashlib.sha256()
    for project in projects:
        (shell / project).mkdir()
    with (data / "integrations.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["project", "path"])
        writer.writerows((project, shell / project) for project in projects)
    date = today.strftime("%y%m-%d")
    with (data / "tasks.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "project", "agent_id", "title", "status", "created_date", "created_time", "lane"])
        for slot in range(CHAT_COUNT):
            project, agent, task = projects[slot % len(projects)], f"cc-{slot:08x}", f"tk_{slot:08x}"
            agents[agent] = project
            tasks[task] = project
            writer.writerow([task, project, agent, f"Synthetic weekly task {slot}",
                             ("todo", "doing", "review", "done")[slot % 4], date, "00:00", "Weekly"])
            folder = chatstore.folder(data, project, agent)
            folder.mkdir(parents=True)
            meta = {"agent_id": agent, "agent_name": f"weekly-{slot}", "project": project,
                    "created_date": date, "last_active": today.isoformat(), "cwd": str(shell / project),
                    "tool": "claude-code", "session_ref": f"weekly-session-{slot:04d}"}
            turns = [f"# Chat log — {agent}\n"]
            usage = []
            for turn in range(1, TURNS_PER_CHAT + 1):
                at = (today - timedelta(minutes=TURNS_PER_CHAT + 1 - turn)).isoformat(timespec="seconds")
                marker = " weekly-turn-000000" if slot == 0 and turn == TURNS_PER_CHAT else ""
                turns.append(f"\n## Turn {turn} · {at}\n**User**: Review {task}.{marker}\n"
                             "**Agent**: Synthetic response for the fixed weekly workload.\n")
                usage.append(json.dumps({
                    "turn": turn, "at": at, "id": f"weekly-{slot}-{turn}", "tool": "claude-code",
                    "model": "claude-opus-4-5", "new": 1000, "cache": 500, "cache_write": 0, "output": 20,
                }) + "\n")
            for name, text in zip(CHAT_FILES, (json.dumps(meta), "".join(turns), "".join(usage)), strict=True):
                payload = text.encode("utf-8")
                (folder / name).write_bytes(payload)
                digest.update(payload)
    for name in ("integrations.csv", "tasks.csv"):
        digest.update((data / name).read_bytes())
    return SeededData(data, agents, tasks, digest.hexdigest())


@dataclass(frozen=True, kw_only=True)
class WeeklyFixture(SeededData):
    api: httpx.AsyncClient
    base: str
    process: psutil.Process
    log: Path
    ultra: Path
    reader_socket: Path

    async def verify(self, *, after_baseline: bool = False) -> dict[str, str | int]:
        """Check scratch files and published rows, tagging losses after a verified baseline."""
        files = self.verify_files(after_baseline=after_baseline)
        published = await verify_published_inventory(
            self.api, self.projects, self.agents, self.tasks,
            dict.fromkeys(self.agents, TURNS_PER_CHAT),
            after_baseline=after_baseline, one_session_per_chat=True,
        )
        return {**files, "session_ids_sha256": published["session_ids_sha256"]}


@asynccontextmanager
async def fixture(tree: Path, work: Path, today: datetime | None = None):
    """Run the whole weekly check against one disposable server and data root."""
    work = work.resolve()
    seeded = seed(work, today if today is not None else datetime.now())
    env = {
        **scratch_env(), "HOME": str(work), "TMPDIR": str(work),
        "TMUX_TMPDIR": str(work / "mux"), "XDG_CONFIG_HOME": str(work / "config"),
        "XDG_STATE_HOME": str(work / "state"), "XDG_CACHE_HOME": str(work / "cache"),
        "XDG_DATA_HOME": str(work / "xdg-data"), "GIT_CONFIG_NOSYSTEM": "1",
    }
    (work / "mux").mkdir()
    _seed_repo(work / "shell", env)
    app_settings.save(seeded.data, {"monitor.ultra_log": True, "backup.enabled": False,
                                    "terminal.enabled": True, "terminal.keep": "plain"})
    log = work / "logs" / "sp.log"
    async with server(work, seeded.data, tree=tree, inherited_env=env, weekly_probe=True) as (api, base, process):
        yield WeeklyFixture(seeded.data, seeded.agents, seeded.tasks, seeded.digest, api=api, base=base,
                            process=process, log=log, ultra=log.parent / "ultralog", reader_socket=work / "readers.sock")
