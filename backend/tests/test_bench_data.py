"""The bench's data generator (scripts/perf/bench_data.py): one seed gives one
content, a scale multiplies it exactly and keeps the smaller folder inside, the
counts asked for are the counts made, the server's own readers take the folder,
and a folder that holds anything is refused and left as it was."""

from __future__ import annotations

import ast
import csv
import json
import random
import sys
from pathlib import Path

import pytest

from backend import gitwork, termlib, turntimes
from backend.db import ViewStore

PERF = Path(__file__).resolve().parents[2] / "scripts" / "perf"
sys.path.insert(0, str(PERF))
import bench_data
from bench_data import DEFAULT_SHAPE, LEDGERS, MINI_SHAPE, SHARED, make_data, make_scaled, pinned, tree_digest, work_log


def mini(root: Path, scale: int = 1, seed: int = 7, **more):
    return make_scaled(root, scale, seed, shape=MINI_SHAPE, **more)


def log_sizes(made) -> list[int]:
    return sorted(work_log(made, agent).stat().st_size for agent in made.agents if work_log(made, agent).exists())


def rows(made, ledger: str) -> list[dict[str, str]]:
    with (made.data / ledger).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def chats_and_logs(made) -> tuple[int, int, int]:
    """Chats, turns and work log bytes, counted in the files."""
    chats = list((made.data / "projects").glob("*/chats/*/chat.md"))
    turns = sum(line.startswith("## Turn ") for chat in chats for line in chat.read_text(encoding="utf-8").splitlines())
    return len(chats), turns, sum(log.stat().st_size for log in (made.data / "projects").glob("*/chats/*/work.jsonl"))


def test_one_seed_gives_the_same_bytes_in_two_folders_and_another_seed_others(tmp_path: Path) -> None:
    first, second = mini(tmp_path / "a", 2), mini(tmp_path / "a longer name", 2)
    assert bench_data.data_files(first) == bench_data.data_files(second)
    assert tree_digest(first) == tree_digest(second)
    assert tree_digest(mini(tmp_path / "b", 2, seed=8)) != tree_digest(first)


def test_a_scale_multiplies_every_count_and_holds_the_smaller_folder(tmp_path: Path) -> None:
    one = mini(tmp_path / "x1")
    chats, turns, work = chats_and_logs(one)
    assert (chats, turns, work) == (3, 7, sum(MINI_SHAPE.work_bytes))
    parts = [name for name in bench_data.data_files(one) if name not in SHARED]
    for scale in (2, 4):
        large = mini(tmp_path / f"x{scale}", scale)
        assert chats_and_logs(large) == (chats * scale, turns * scale, work * scale)
        assert sum(large.turns.values()) == turns * scale
        assert log_sizes(large) == sorted(log_sizes(one) * scale)
        for name in parts:
            assert bench_data.content(large, name) == bench_data.content(one, name), name
        for ledger in LEDGERS:
            assert (large.data / ledger).read_bytes().startswith((one.data / ledger).read_bytes())
            ids = [row["id"] for row in rows(large, ledger)]
            assert len(ids) == len(set(ids)) == len(rows(one, ledger)) * scale
        tabs = termlib.rows(large.data)
        assert len({tab["id"] for tab in tabs}) == len(tabs) == MINI_SHAPE.tabs * scale
        assert {tab["agent_id"] for tab in tabs} <= set(large.agents)
        # What a ledger names is there, and a usage record is counted once.
        assert all((large.data / row["file"]).is_file() for row in rows(large, "note_versions.csv"))
        assert all(row["agent_id"] in large.agents for row in rows(large, "tasks.csv"))
        usage = [json.loads(line)["id"] for log in (large.data / "projects").glob("*/chats/*/usage.jsonl")
                 for line in log.read_text(encoding="utf-8").splitlines()]
        assert len(usage) == len(set(usage)) == sum(MINI_SHAPE.profile.usage_rows) * scale


def test_depth_makes_each_chat_longer_not_more_chats(tmp_path: Path) -> None:
    one, deep = mini(tmp_path / "d1"), mini(tmp_path / "d3", depth=3)
    chats, turns, work = chats_and_logs(one)
    assert chats_and_logs(deep) == (chats, turns * 3, work * 3)
    assert deep.turns == {agent: count * 3 for agent, count in one.turns.items()}


@pytest.mark.parametrize("chats, tabs, tasks", [(2, 0, 1), (5, 3, 7), (4, 9, 120)])
def test_make_data_gives_the_counts_asked_for(tmp_path: Path, chats: int, tabs: int, tasks: int) -> None:
    made = make_data(tmp_path / "made", chats=chats, tabs=tabs, tasks=tasks, seed=3, shape=MINI_SHAPE)
    assert len(made.agents) == chats_and_logs(made)[0] == chats
    assert len(made.tasks) == len(rows(made, "tasks.csv")) == tasks
    assert len(termlib.rows(made.data)) == tabs


def test_the_default_shape_scales_and_resizes_without_writing() -> None:
    assert DEFAULT_SHAPE.parts(1) == {"chats": 284, "tabs": 59, "tasks": 1170}
    small = bench_data.plan(DEFAULT_SHAPE, DEFAULT_SHAPE.tabs)
    for scale in (1, 2, 4):
        counts = DEFAULT_SHAPE.parts(scale)
        large = bench_data.plan(bench_data.resize(DEFAULT_SHAPE, counts["chats"], counts["tasks"]), counts["tabs"])
        assert {name: large[name] for name in small if name != "bytes"} == {
            name: small[name] * scale for name in small if name != "bytes"}
    for wrong in ({"chats": 1, "tasks": 1}, {"chats": 2, "tasks": 0}, {"chats": 2, "tasks": 1, "depth": 0}):
        with pytest.raises(ValueError):
            bench_data.resize(DEFAULT_SHAPE, **wrong)


def test_the_pinned_chats_have_the_same_shape_at_every_scale(tmp_path: Path) -> None:
    one, large = mini(tmp_path / "p1"), mini(tmp_path / "p4", 4)
    shapes = [chat[1:] for chat in pinned(one)]
    assert shapes == [chat[1:] for chat in pinned(large)]
    assert [size for _, size in shapes] == sorted(MINI_SHAPE.work_bytes, reverse=True)
    agent, turns, size = pinned(large, 1)[0]
    assert (large.turns[agent], work_log(large, agent).stat().st_size) == (turns, size)


def test_a_work_log_has_the_exact_size_in_the_capture_hooks_format(tmp_path: Path) -> None:
    """The keys are the ones capture._stamp_work writes, in and outside a repository."""
    inside = ["turn", "at", "head", "commits", "dirty", "dirty_changed", "touched", "started", "commit_calls"]
    outside = ["turn", "at", "head", "commits", "dirty", "changed", "touched"]
    commits = [f"{number:040x}" for number in range(30)]
    for size, turns, shas in ((180, 1, []), (181, 3, commits), (182, 1, []), (460, 1, commits), (5_000, 40, []),
                              (90_001, 25, commits), (400_000, 2, commits), (700_003, 300, commits)):
        path = tmp_path / f"{size}.jsonl"
        bench_data.write_work_log(path, size, turns, bench_data.DEFAULT_AT, random.Random(size), shas)
        assert path.stat().st_size == size
        stamps = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert [stamp["turn"] for stamp in stamps] == sorted(stamp["turn"] for stamp in stamps)
        assert {stamp["turn"] for stamp in stamps} <= set(range(1, turns + 1)) and stamps[-1]["turn"] == turns
        for stamp in stamps:
            if stamp["head"]:
                assert list(stamp) == inside
                assert stamp["dirty"]["files"] == len(stamp["dirty"]["paths"]) <= bench_data.STAMP_PATHS
                assert stamp["dirty"]["add"] == sum(file["add"] for file in stamp["dirty"]["paths"])
                assert set(stamp["commits"]) <= {stamp["head"]} <= set(commits)
            else:
                assert list(stamp) in (outside, [*outside, "started", "commit_calls"])


def test_the_servers_own_loader_takes_the_folder(tmp_path: Path) -> None:
    made = mini(tmp_path / "loaded", 2)
    store = ViewStore(made.data)
    store.rebuild()
    turns = {row["agent_id"]: row["n"] for row in store.query("SELECT agent_id, sum(turns_n) AS n FROM sessions GROUP BY agent_id")}
    assert turns == made.turns
    assert {row["id"] for row in store.query("SELECT id FROM tasks_mutual")} == set(made.tasks)
    assert store.query("SELECT count(*) AS n FROM notes_mutual")[0]["n"] == MINI_SHAPE.profile.notes * 2
    for agent, count, _ in pinned(made, 2):
        chat = work_log(made, agent).with_name("chat.md")
        assert gitwork.repo_for_chat(chat) is not None
        stamps = gitwork.read_stamps(chat)
        assert stamps and set(stamps) <= set(range(1, count + 1))
        assert set(turntimes.times(chat.parent)) == set(stamps)
        session = store.query("SELECT * FROM sessions WHERE agent_id = ? ORDER BY turns_n DESC", (agent,))[0]
        work, _ = gitwork.session_work(chat, session["created_date"], session["end_time"], json.loads(session["turns_json"]))
        assert any(turn and turn["uncommitted"] for turn in work)


def test_a_folder_that_holds_anything_is_refused_and_left_alone(tmp_path: Path, capsys) -> None:
    target = tmp_path / "bench"
    command = ["make", str(target), "--chats", "2", "--tabs", "1", "--tasks", "2", "--seed", "5"]
    assert bench_data.main(command) == 0
    assert "sha256" in capsys.readouterr().out
    before = {path: path.read_bytes() for path in target.rglob("*") if path.is_file()}
    with pytest.raises(SystemExit) as refused:
        bench_data.main(command)
    assert refused.value.code == 2 and "not empty" in capsys.readouterr().err
    assert {path: path.read_bytes() for path in target.rglob("*") if path.is_file()} == before
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "kept.txt").write_text("someone's file", encoding="utf-8")
    for call in (lambda: mini(foreign), lambda: make_data(foreign, 2, 0, 1, shape=MINI_SHAPE)):
        with pytest.raises(FileExistsError):
            call()
    assert [path.name for path in foreign.iterdir()] == ["kept.txt"]


def test_the_generator_names_no_call_that_deletes() -> None:
    """The behaviour is above; this catches a deletion on a path no test walks."""
    source = ast.parse((PERF / "bench_data.py").read_text(encoding="utf-8"))
    called = {node.attr if isinstance(node, ast.Attribute) else node.id for node in ast.walk(source)
              if isinstance(node, (ast.Attribute, ast.Name))}
    imported = {alias.name for node in ast.walk(source) if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
    assert not called & {"rmtree", "unlink", "remove", "removedirs", "rmdir", "truncate", "TemporaryDirectory"}
    assert not imported & {"shutil", "tempfile", "os"}


def test_the_plan_names_the_size_before_anything_is_written(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert bench_data.main(["plan", "--scale", "4"]) == 0
    printed = dict(line.rsplit(None, 1) for line in capsys.readouterr().out.splitlines())
    assert printed["chats"] == "1136" and printed["work log bytes"] == str(4 * sum(DEFAULT_SHAPE.work_bytes))
    assert not list(tmp_path.iterdir())
