import csv
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))
from profile_data import DEFAULT_PROFILE, MINI_PROFILE, inspect_data, seed_data

# isort: split

from backend import sessions, story_images


def test_default_profile_matches_observed_aggregates():
    assert (len(DEFAULT_PROFILE.chat_counts), sum(DEFAULT_PROFILE.chat_counts), max(DEFAULT_PROFILE.chat_counts)) == (17, 284, 235)
    assert sum(DEFAULT_PROFILE.turns) == 12499
    assert sum(DEFAULT_PROFILE.chat_bytes) == 35782451
    assert sum(DEFAULT_PROFILE.usage_rows) == 132310


def test_miniature_profile_from_synthetic_generation(tmp_path):
    profile = MINI_PROFILE
    first = seed_data(tmp_path / "a", profile=profile)
    second = seed_data(tmp_path / "b", profile=profile)
    assert first.report == second.report == inspect_data(first, profile=profile)
    assert first.report["observed"]["usage_bytes"] == 1400
    assert str(tmp_path) not in json.dumps(first.report)
    assert [row.id for row in sessions.derive_sessions([(first.project, first.agent, first.transcript)], 60)] == [
        first.session_id
    ]
    assert first.transcript.read_bytes() == second.transcript.read_bytes()
    assert first.report["observed"]["chat_bytes"]["total"] == 2100
    assert len(first.project_dirs) == 3
    assert len(first.agents) == 3
    with (first.data / "note_versions.csv").open(encoding="utf-8", newline="") as stream:
        versions = list(csv.DictReader(stream))
    assert len(versions) == 5
    assert all((first.data / version["file"]).exists() for version in versions)
    images = list((first.data / "note_images").rglob("*.png"))
    assert len(images) == 5
    assert all(all(story_images.dimensions(image.read_bytes())) for image in images)
    usage = list(first.transcript.parent.glob("usage.jsonl"))
    assert usage and all(json.loads(line)["new"] > 0 for line in usage[0].read_bytes().splitlines())
    first.transcript.unlink()
    with pytest.raises(FileNotFoundError):
        inspect_data(first, profile=profile)


def test_published_readback_accepts_capture_in_new_session_and_rejects_missing_task(tmp_path):
    import asyncio

    import httpx
    from profile_data import verify_published
    from weekly_fixture import VerifiedWeeklyDataLoss

    sample = seed_data(tmp_path, profile=MINI_PROFILE)
    projects = [{"code": project} for project in sample.project_dirs]
    agents = [{"agent_id": agent, "project": project} for agent, project in sample.agents.items()]
    tasks = [{"id": task, "project": project} for task, project in sample.tasks.items()]
    sessions = [{**row, "turns_n": sample.turns[row["agent_id"]], "id": str(index)}
                for index, row in enumerate(agents)]
    sessions.append({**agents[0], "turns_n": 1, "id": "separate-capture-session"})

    def handle(request):
        payload = {"/api/snapshot": {"projects": projects, "agents": agents},
                   "/api/sessions": {"sessions": sessions}, "/api/tasks": {"tasks": tasks}}
        return httpx.Response(200, json=payload[request.url.path])

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://127.0.0.1") as api:
            report = await verify_published(api, sample, 1)
            assert report["turns"] == sum(sample.turns.values()) + 1
            assert report["sessions"] == len(sample.agents) + 1
            tasks.pop()
            with pytest.raises(VerifiedWeeklyDataLoss, match="task IDs"):
                await verify_published(api, sample, 1)

    asyncio.run(check())


def test_full_profile_chat_and_usage_budgets_without_generation():
    import profile_data as generator

    profile = DEFAULT_PROFILE
    largest_slot = len(profile.turns) - 1
    longest_agent = f"codex-{largest_slot:08x}"
    chat_header = len(f"# Chat log — {longest_agent}\n".encode())
    for turns, budget in zip(profile.turns, profile.chat_bytes, strict=True):
        # The last index has the longest turn number; the date and task ID
        # stay fixed width and the largest slot covers all chat labels.
        record = generator._turn_header(turns, generator.DEFAULT_AT, "tk_00000000", largest_slot)
        assert chat_header + turns * (len(record) + 1) <= budget
    shortest_usage_record = profile.usage_bytes // sum(profile.usage_rows)
    # The largest slot, a five-digit index, and the longest possible turn
    # number bound identity fields. These indices exercise the largest
    # encoded token-field widths, including cache and output.
    for tool in ("claude-code", "codex", "opencode"):
        for index in (10099, 10100, 10101):
            payload = generator._usage_json(largest_slot, index, max(profile.turns), generator.DEFAULT_AT, tool)
            assert len(payload) + 1 <= shortest_usage_record


def test_full_profile_ledger_document_and_png_budgets_without_generation(monkeypatch):
    import math
    import random

    import profile_data as generator

    class DryPath:
        def __truediv__(self, name):
            return self

        @property
        def parent(self):
            return self

        def mkdir(self, **unused):
            pass

        def write_bytes(self, payload):
            assert payload == b""

        def read_text(self, **unused):
            return ""

    def ledger(path, columns, rows, *, target=None, padding=""):
        if target is not None:
            remaining = target - len(generator._csv_bytes(columns, rows))
            assert remaining >= 0
            cap = generator.msgledger.TEXT_MAX if padding == "text" else 300
            for row, extra in zip(rows, generator._share(remaining, len(rows)), strict=True):
                assert len(row[padding].encode()) + extra <= cap

    def detail(path, text, size, offset):
        assert len(text.encode()) + 1 <= size

    def png(size, rng):
        width = generator._png_width(size)
        raw = width * (1 + 3 * width)
        # zlib compressBound for the default stream parameters plus PNG
        # signature, IHDR, IDAT framing, private padding, and IEND.
        upper = raw + (raw >> 12) + (raw >> 14) + (raw >> 25) + 13
        assert width > 0 and upper + 69 <= size
        assert width <= math.isqrt(size)
        return b"", width

    monkeypatch.setattr(generator, "_ledger", ledger)
    monkeypatch.setattr(generator, "_detail", detail)
    monkeypatch.setattr(generator, "_png", png)
    profile = DEFAULT_PROFILE
    agents = [(f"codex-{i:08x}", f"profile-{i % len(profile.chat_counts):02d}") for i in range(len(profile.turns))]
    bindings = [((f"tk_{i:08x}", agents[i % len(agents)][1]), agents[i % len(agents)][0])
                for i in range(profile.tasks)]
    root = DryPath()
    generator._task_data(root, bindings, profile, generator.DEFAULT_AT)
    generator._note_data(root, agents, profile, generator.DEFAULT_AT, random.Random(generator.SEED))
    generator._message_data(root, agents, profile, generator.DEFAULT_AT, random.Random(generator.SEED))
