"""What the capture hook costs where the operator works: a repository with a thousand new files, a chat
of five hundred turns. Red means the work of a hook grows with them, and every prompt waits for it.

The hook runs as its own process, as an agent starts it. Counted, never timed: the files it opens, the
bytes it and its git calls read and write, and what it adds to the chat's work log. Each chat has had
one turn before the counted one: a first turn reads the past once."""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from tests.conftest import free_port
from tests.test_bench_data import bench_data
from tests.test_core_now_done_board import _run
from tests.test_hook_cost import _HOOKS, _rec, _text
from tests.test_hook_lines_in_shells import _env
from tests.work_count import Work

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the count of bytes reads /proc")

FEW_FILES, MANY_FILES = 10, 1_000
SHORT, LONG = 20, 500
#: Bytes a turn leaves in chat.md, in usage.jsonl (sixteen calls) and in work.jsonl.
TURN_BYTES, CALLS, CALL_BYTES, STAMP_BYTES = 4_000, 16, 260, 4_000
#: The hook looks into this many new files and no further; so many lines it may also keep of them.
CAP = 200
BYTES_A_FILE = 500
#: A long chat's files are read by their ends: a few windows of at most 256 KB each. Every one of them
#: is 2 MB at 500 turns, so one read whole is more than this.
WINDOWS = 1_500_000


@dataclass
class Hook:
    work: Work
    chars_read: int
    chars_written: int
    logged: int                       # bytes added to work.jsonl


def _hook_env(folder: Path) -> dict[str, str]:
    """Written out whole: a home, a log folder and a port of this test's own. With the machine's, a hook could
    write into the checkout or ask the operator's server, and its count would depend on them."""
    home = folder / "home"
    home.mkdir(exist_ok=True)
    return {**_env(home), "PATH": os.environ["PATH"], **{name: os.environ[name] for name in ("TZ", "TZDIR") if name in os.environ},
            "SP_SANDBOX": "1", "SP_LOG_DIR": str(folder / "logs"), "SP_PORT": str(free_port()), "SP_CHAT_SIGNAL": "0",
            "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_NOSYSTEM": "1"}


def _chat(folder: Path, turns: int, files: int, hooks: Path = _HOOKS) -> dict[str, Hook]:
    """One recorded chat of ``turns`` turns in a repository with ``files`` new files, and the counts of
    the prompt and the Stop hook of its second next turn."""
    shape = replace(bench_data.MINI_SHAPE, work_bytes=(turns * STAMP_BYTES,) * 3, profile=replace(
        bench_data.MINI_SHAPE.profile, turns=(turns,) * 3, chat_bytes=(turns * TURN_BYTES,) * 3,
        usage_rows=(turns * CALLS,) * 3, usage_bytes=3 * turns * CALLS * CALL_BYTES))
    made = bench_data.make_data(folder, chats=3, tabs=0, tasks=9, shape=shape)
    agent, repo = made.agent, made.project_dirs[made.project]
    for n in range(files):
        (repo / f"new{n:04d}.txt").write_text("a line\n", encoding="utf-8")
    session = agent.partition("-")[2]
    log = bench_data.work_log(made, agent)
    # What the hook itself has left after so many turns, beside the generator's files.
    meta_path = log.with_name("meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_path.write_text(json.dumps({**meta, "message_count": turns, "session_ref": session}), encoding="utf-8")
    at = made.at.isoformat()
    log.with_name("turns.jsonl").write_text("".join(
        json.dumps({"turn": n, "start": at, "end": at}) + "\n" for n in range(1, turns + 1)), encoding="utf-8")
    transcript = folder / "transcript.jsonl"
    transcript.write_text("".join(
        _rec("user", f"question {n}", at + "Z") + _rec("assistant", _text("a" * TURN_BYTES), at + "Z")
        for n in range(turns)), encoding="utf-8")
    env = _hook_env(folder)
    counts: dict[str, Hook] = {}

    def hook(event: str, prompt: str) -> None:
        report, before = folder / "report.json", log.stat().st_size
        ran = _run(
            [sys.executable, str(Path(__file__).with_name("work_count.py")), str(report),
             str(hooks / "claude-code-capture.py"), "--project", made.project, "--data-root", str(made.data)],
            json.dumps({"hook_event_name": event, "session_id": session, "cwd": str(repo), "prompt": prompt,
                        "transcript_path": str(transcript)}), cwd=repo, env=env)
        assert ran.returncode == 0, ran.stderr
        got = json.loads(report.read_text(encoding="utf-8"))
        # A hook reads its own program at least, and keeps the prompt or the answer.
        assert got["chars_read"] > 0 and got["chars_written"] > 0, "the counter cannot read /proc/self/io here"
        counts[event] = Hook(Work(map(tuple, got["work"])), got["chars_read"], got["chars_written"],
                             log.stat().st_size - before)

    for turn in (turns + 1, turns + 2):
        hook("UserPromptSubmit", f"go on {turn}")
        with transcript.open("a", encoding="utf-8") as out:
            out.write(_rec("user", f"go on {turn}") + _rec("assistant", _text(f"answer {turn}")))
        hook("Stop", "")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        # The counted hooks did their work: the turn is kept, with its answer and its stamp.
        assert meta["message_count"] == turn and f"answer {turn}" in log.with_name("chat.md").read_text(encoding="utf-8")
        assert json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["dirty"]["files"] == files
    for event, count in counts.items():
        print(f"{turns} turns, {files} new files, {event}: opens {len(count.work.paths('open'))}, starts "
              f"{count.work.starts()}, read {count.chars_read:,}, wrote {count.chars_written:,}, log +{count.logged}")
    return counts


@pytest.fixture(scope="module")
def usual(tmp_path_factory) -> dict[str, Hook]:
    return _chat(tmp_path_factory.mktemp("usual") / "w", SHORT, FEW_FILES)


@pytest.fixture(scope="module")
def many_files(tmp_path_factory) -> dict[str, Hook]:
    return _chat(tmp_path_factory.mktemp("files") / "w", SHORT, MANY_FILES)


@pytest.fixture(scope="module")
def long_chat(tmp_path_factory) -> dict[str, Hook]:
    return _chat(tmp_path_factory.mktemp("turns") / "w", LONG, FEW_FILES)


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    return {str(path.relative_to(root)): (path.lstat().st_mtime_ns, path.lstat().st_size) for path in sorted(root.rglob("*"))}


def test_the_hooks_of_these_tests_write_into_their_own_folder_only(tmp_path: Path) -> None:
    """In a checkout whose server keeps the ultra-log, for the operator and for a sandbox, a hook leaves its
    timing there unless it is told of another folder."""
    repository, checkout = _HOOKS.parents[1], tmp_path / "checkout"
    for part in ("scripts/hooks", "backend/backend"):
        shutil.copytree(repository / part, checkout / part, ignore=shutil.ignore_patterns("__pycache__"))
    for logs in (checkout / ".sp", checkout / ".sp" / "sandbox"):
        (logs / "ultralog" / "hook-spool").mkdir(parents=True)
        (logs / "ultralog" / "enabled").touch()
    home = Path.home()
    before = _tree(checkout), _tree(home)
    counts = _chat(tmp_path / "w", 2, 1, checkout / "scripts" / "hooks")
    assert counts["Stop"].logged, "the hook did not run"
    assert (_tree(checkout), _tree(home)) == before


EVENTS = pytest.mark.parametrize("event", ["UserPromptSubmit", "Stop"])


@EVENTS
def test_a_thousand_new_files_cost_a_hook_no_more_than_its_cap(usual, many_files, event: str) -> None:
    small, large = usual[event], many_files[event]
    assert large.work.starts() == small.work.starts()
    assert len(large.work.paths("open")) - len(small.work.paths("open")) <= CAP
    assert large.chars_written - small.chars_written <= CAP * BYTES_A_FILE
    assert large.chars_read - small.chars_read <= 4 * CAP * BYTES_A_FILE


def test_an_answer_that_changed_no_file_adds_the_same_to_the_work_log(usual, many_files) -> None:
    """The work logs grew to 1 GB: every answer wrote the list of all uncommitted files again.
    Red with the whole list in each answer: 835 bytes at 10 new files, 11,874 at 1,000 (TurnCapture._stamp_work)."""
    small, large = usual["Stop"].logged, many_files["Stop"].logged
    assert 0 < large <= small * 1.1, f"one answer adds {small} bytes at {FEW_FILES} new files, {large} at {MANY_FILES}"


@EVENTS
def test_a_long_chat_costs_a_hook_what_a_short_one_costs(usual, long_chat, event: str) -> None:
    small, large = usual[event], long_chat[event]
    assert large.work.starts() == small.work.starts()
    assert abs(len(large.work.paths("open")) - len(small.work.paths("open"))) <= 5
    assert large.chars_read - small.chars_read <= WINDOWS
    assert large.chars_written - small.chars_written <= 10_000
    assert large.logged <= small.logged * 1.1
