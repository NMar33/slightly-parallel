"""Shared validation and log readers for isolated benchmark fixtures."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    import httpx

SEGMENT = re.compile(r"segment-\d{8}T\d{6}\.\d{6}Z-\d+-[0-9a-f]{32}\.jsonl(?:\.gz)?")
REBUILD_TABLES = re.compile(r"\btables=(\d+)\b")
MAX_LINE = 1_048_576


class WrongFixtureData(RuntimeError):
    """The scratch fixture no longer contains the expected data."""


class VerifiedFixtureDataLoss(WrongFixtureData):
    """A previously verified weekly record or file is now missing."""


def check_fixture(good: bool, message: str, *, verified_loss: bool = False) -> None:
    if not good:
        error = VerifiedFixtureDataLoss if verified_loss else WrongFixtureData
        raise error(message)


class MissingPublishedTurns(VerifiedFixtureDataLoss):
    """Expected turns are absent from the materialized sessions view."""


async def verify_published_inventory(
    api, project_ids, agent_projects, task_projects, expected_turns, *,
    after_baseline=False, one_session_per_chat=False,
) -> dict[str, str | int]:
    """Read the same project, chat, session, and task projections for both fixtures."""
    from compare import request  # with the development packages, which a reader of the log has no need of

    snapshot_response = await request(api, "/api/snapshot")
    sessions_response = await request(api, "/api/sessions?limit=5000&helpers=true")
    tasks_response = await request(api, "/api/tasks?limit=5000")
    try:
        snapshot = snapshot_response.json()
        projects = sorted(row["code"] for row in snapshot["projects"])
        agents = sorted((row["agent_id"], row["project"]) for row in snapshot["agents"])
        sessions = sessions_response.json()["sessions"]
        turns = sorted((row["agent_id"], row["project"], row["turns_n"]) for row in sessions)
        ids = sorted(row["id"] for row in sessions)
        tasks = sorted((row["id"], row["project"]) for row in tasks_response.json()["tasks"])
        session_sha = hashlib.sha256("\n".join(ids).encode()).hexdigest()
    except (ValueError, KeyError, TypeError) as exc:
        raise WrongFixtureData("malformed fixture readback") from exc
    check_fixture(all(isinstance(project, str) for project in projects), "malformed published project IDs")
    check_fixture(all(isinstance(value, str) for rows in (agents, tasks) for row in rows for value in row),
           "malformed published chat or task identity")
    check_fixture(all(isinstance(agent, str) and isinstance(project, str) and type(count) is int and count >= 0
               for agent, project, count in turns), "malformed published session identity or turn counts")
    check_fixture(set(project_ids) <= set(projects), "missing published project IDs", verified_loss=after_baseline)
    check_fixture(projects == sorted(project_ids), "unexpected published project IDs")
    check_fixture(set(agent_projects.items()) <= set(agents), "missing published chat IDs", verified_loss=after_baseline)
    check_fixture(agents == sorted(agent_projects.items()), "unexpected published chat IDs")
    check_fixture(set(task_projects.items()) <= set(tasks), "missing published task IDs", verified_loss=after_baseline)
    check_fixture(tasks == sorted(task_projects.items()), "unexpected published task IDs")

    totals: Counter[tuple[str, str]] = Counter()
    largest: dict[tuple[str, str], int] = {}
    for agent, project, count in turns:
        key = (agent, project)
        totals[key] += count
        largest[key] = max(largest.get(key, 0), count)
    expected = {(agent, project): expected_turns[agent] for agent, project in agent_projects.items()}
    comparison = largest if one_session_per_chat else totals
    if any(key not in comparison or comparison[key] < count for key, count in expected.items()):
        error = MissingPublishedTurns if after_baseline else WrongFixtureData
        raise error("missing published sessions or turns")
    check_fixture(dict(totals) == expected, "unexpected published session IDs or turn counts")
    check_fixture(not one_session_per_chat or len(ids) == len(expected), "unexpected published session count")
    check_fixture(len(set(ids)) == len(ids) and all(ids), "missing or duplicated published session ID")
    return {"projects": len(projects), "chats": len(agents), "tasks": len(tasks), "sessions": len(ids),
            "turns": sum(totals.values()), "session_ids_sha256": session_sha}


class WrongColdTabs(RuntimeError):
    """The first successful tabs response did not match the seeded data."""


def verify_tabs(tabs: object, expected_links: dict[str, str]) -> None:
    if not isinstance(tabs, dict) or tabs.keys() != expected_links.keys():
        raise WrongColdTabs("scratch response did not contain the expected tab IDs")
    for sid, agent in expected_links.items():
        row = tabs[sid]
        if not isinstance(row, dict) or row.get("agent_id") != agent:
            raise WrongColdTabs(f"unexpected chat link for scratch tab {sid}")
        chat = row.get("chat")
        if (agent and not isinstance(chat, dict)) or (not agent and chat is not None):
            raise WrongColdTabs(f"unexpected chat facts for scratch tab {sid}")


class WrongPayload(ValueError):
    """A successful response contained an incorrect result."""


def require(condition, reason: str) -> None:
    if not condition:
        raise WrongPayload(reason)


def response_body(response: httpx.Response) -> dict:
    response.raise_for_status()
    try:
        body = response.json()
    except ValueError as error:
        raise WrongPayload("successful response did not contain JSON") from error
    if not isinstance(body, dict):
        raise WrongPayload("successful response did not contain an object")
    return body


def is_finite_number(value):
    return type(value) in (int, float) and abs(value) <= sys.float_info.max


def segment_paths(directory):
    files = {}
    for path in directory.glob("segment-*.jsonl*"):
        if SEGMENT.fullmatch(path.name):
            key = path.name.removesuffix(".gz")
            if key not in files or path.suffix == ".gz":
                files[key] = path
    return sorted(files.values())


def _open_binary(segment: Path) -> BinaryIO | gzip.GzipFile:
    if segment.suffix == ".gz":
        return gzip.open(segment, "rb")
    return segment.open("rb")


def read_records(segment, counters):
    try:
        with _open_binary(segment) as stream:
            while line := stream.readline(MAX_LINE + 1):
                if len(line) > MAX_LINE or not line.endswith(b"\n"):
                    counters["invalid"] += 1
                    while line and not line.endswith(b"\n"):
                        line = stream.readline(MAX_LINE + 1)
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    row = None
                if isinstance(row, dict) and is_finite_number(row.get("ts")):
                    yield row
                else:
                    counters["invalid"] += 1
    except (OSError, EOFError):
        counters["unreadable"] += 1
