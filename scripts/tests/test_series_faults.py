"""The series' failure module: what it counts as lost, and its file cuts.

Invented chats and texts; no server. The faults themselves run against a
scratch server in ``series_faults.py --work`` (and in the driver).
"""

import hashlib
import random
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/perf"))
import series_faults  # noqa: E402

CHAT = """# alpha-labs · cc-0000aaaa

## 2026-12-07 05:00 · turn 1

**User:**
first question [series s000001]

**Agent:**
first answer

## 2026-12-07 05:01 · turn 2

**User:**
second question [series s000002]

**Agent:**
second answer
"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _chat(tmp_path: Path, text: str = CHAT) -> Path:
    folder = tmp_path / "data" / "projects" / "alpha-labs" / "chats" / "cc-0000aaaa"
    folder.mkdir(parents=True)
    (folder / "chat.md").write_text(text, encoding="utf-8")
    return folder


def test_a_turn_in_the_file_is_found_and_one_that_is_not_is_lost(tmp_path):
    folder = _chat(tmp_path)
    acked = [(str(folder), _sha("first question [series s000001]"), "[series s000001]"),
             (str(folder), _sha("never written [series s000009]"), "[series s000009]")]
    lost = series_faults.missing_turns(tmp_path / "data", acked)
    assert lost == [(str(folder), _sha("never written [series s000009]"))]


def test_the_marker_finds_a_turn_whose_prompt_the_file_holds_differently(tmp_path):
    folder = _chat(tmp_path)
    # The prompt as it went into the hook had a trailing newline.
    acked = [(str(folder), _sha("second question [series s000002]\n"), "[series s000002]")]
    assert series_faults.missing_turns(tmp_path / "data", acked) == []
    assert series_faults.missing_turns(tmp_path / "data", [acked[0][:2]]) == [acked[0][:2]], \
        "without the marker a differently spaced prompt must count as lost"


def test_a_turn_spared_by_a_cut_is_not_counted(tmp_path):
    folder = _chat(tmp_path)
    gone = (str(folder), _sha("never written"))
    assert series_faults.missing_turns(tmp_path / "data", [gone], {gone}) == []


def test_a_cut_ends_inside_the_last_line_and_keeps_every_line_before(tmp_path):
    path = tmp_path / "tasks.csv"
    path.write_text("id,title\ntk_1,one\ntk_2,the last row here\n", encoding="utf-8")
    for seed in range(20):
        path.write_text("id,title\ntk_1,one\ntk_2,the last row here\n", encoding="utf-8")
        removed = series_faults._cut_tail(path, random.Random(seed))
        left = path.read_text(encoding="utf-8")
        assert removed > 0 and left.startswith("id,title\ntk_1,one\nt") and not left.endswith("\n")
        assert len(left) < len("id,title\ntk_1,one\ntk_2,the last row here")


def test_a_run_reports_what_the_fault_lost(tmp_path, monkeypatch):
    """A fault that drops an acknowledged turn is reported, not passed."""
    folder = _chat(tmp_path)
    data = tmp_path / "data"
    lost_prompt = "third question [series s000003]"
    calls = []

    ctx = SimpleNamespace(
        data_root=data,
        start_server=lambda: SimpleNamespace(url="", proc=None),
        stop_server=lambda server, kill=False: calls.append(("stop", kill)),
        hook=lambda payload, kill_after: True,
        acked=lambda: [(str(folder), _sha(lost_prompt), "[series s000003]")],
        compare=lambda: {"equal": True},
    )
    monkeypatch.setitem(series_faults.FAULTS, "nothing", lambda run: run.ctx.stop_server(run.server))
    result = series_faults.run_fault("nothing", ctx, random.Random(1))
    assert result["ok"] is False and result["lost"] == [f"{folder}:{_sha(lost_prompt)[:12]}"]
    assert result["recover_s"] >= 0 and result["next_write"] is True


def test_a_comparer_that_finds_a_difference_fails_the_run(tmp_path, monkeypatch):
    _chat(tmp_path)
    ctx = SimpleNamespace(
        data_root=tmp_path / "data",
        start_server=lambda: SimpleNamespace(url="", proc=None),
        stop_server=lambda server, kill=False: None,
        hook=lambda payload, kill_after: True,
        acked=lambda: [],
        compare=lambda: {"equal": False, "tables": ["sessions"]},
    )
    monkeypatch.setitem(series_faults.FAULTS, "nothing", lambda run: None)
    assert series_faults.run_fault("nothing", ctx, random.Random(1))["ok"] is False


def test_the_driver_reads_what_a_cut_spared(tmp_path, monkeypatch):
    folder = _chat(tmp_path)
    data = tmp_path / "data"
    item = (str(folder), _sha("first question [series s000001]"))
    ctx = SimpleNamespace(
        data_root=data,
        start_server=lambda: SimpleNamespace(url="", proc=None),
        stop_server=lambda server, kill=False: None,
        hook=lambda payload, kill_after: True,
        acked=lambda: [],
        compare=lambda: {"equal": True},
    )
    monkeypatch.setitem(series_faults.FAULTS, "spare", lambda run: run.spared.add(item))
    series_faults.run_fault("spare", ctx, random.Random(1))
    assert item in series_faults.spared(data) and series_faults.spared(tmp_path / "elsewhere") == set()


def test_a_write_the_server_refuses_fails_the_fault_instead_of_passing_it(tmp_path, monkeypatch):
    """A 403 is the server answering, not the server gone: a kill fault whose
    writes were all refused has tested nothing and must say so."""
    import email.message
    import urllib.error

    _chat(tmp_path)

    def refused(*_a, **_k):
        raise urllib.error.HTTPError("http://x/api/tasks", 403, "Forbidden", email.message.Message(), None)
    monkeypatch.setattr(series_faults, "_post", refused)
    monkeypatch.setattr(series_faults, "WRITES_WAIT_S", 0.2)
    ctx = SimpleNamespace(
        data_root=tmp_path / "data",
        start_server=lambda: SimpleNamespace(url="http://127.0.0.1:1", proc=None),
        stop_server=lambda server, kill=False: None,
        hook=lambda payload, kill_after: True,
        acked=lambda: [],
        compare=lambda: {"equal": True},
    )
    monkeypatch.setattr(series_faults, "KILL_DELAY_MAX_S", 0.11)
    result = series_faults.run_fault("server-kill-append", ctx, random.Random(1))
    assert result["ok"] is False
    assert "403 Forbidden" in result["errors"] and any("nothing was tested" in e for e in result["errors"])


def test_the_operator_cookie_comes_from_the_roots_token(tmp_path):
    (tmp_path / "operator.token").write_text("secret-of-this-root\n", encoding="utf-8")
    server = SimpleNamespace(url="http://127.0.0.1:43210")
    assert series_faults._operator_cookie(server, tmp_path) == "sp_operator_43210=secret-of-this-root"
    server.cookie = "sp_operator_1=kept"
    assert series_faults._operator_cookie(server, tmp_path) == "sp_operator_1=kept"


def test_created_tasks_are_acknowledged_to_the_driver_and_a_cut_row_is_spared(tmp_path, monkeypatch):
    """The driver's second check: every write the server acknowledged is
    visible; a row torn-csv cut on purpose is left out of it."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "tasks.csv").write_text("id,title\ntk_00000001,one\ntk_00000002,the row to cut\n", encoding="utf-8")
    acks: list[tuple[str, str]] = []
    ctx = SimpleNamespace(
        data_root=data,
        start_server=lambda: SimpleNamespace(url="http://127.0.0.1:1", proc=None),
        stop_server=lambda server, kill=False: None,
        hook=lambda payload, kill_after: True,
        acked=lambda: [],
        compare=lambda: {"equal": True},
        ack=lambda kind, ident: acks.append((kind, ident)),
    )
    run = series_faults._Run(ctx, random.Random(3), None)
    series_faults._ack(run, "task", {"metadata": {"id": "tk_0000abcd"}})
    assert acks == [("task", "tk_0000abcd")]
    series_faults._torn_csv(run)
    assert ("task", "tk_00000002") in run.spared and run.detail["task"] == "tk_00000002"
    # A context without ack is left alone.
    del ctx.ack
    series_faults._ack(run, "task", {"metadata": {"id": "tk_0000ffff"}})


def _stub_ctx(data, **more):
    ctx = SimpleNamespace(
        data_root=data,
        start_server=lambda: SimpleNamespace(url="http://127.0.0.1:1", proc=SimpleNamespace(pid=0)),
        stop_server=lambda server, kill=False: None,
        hook=lambda payload, kill_after: True,
        acked=lambda: [],
        compare=lambda: {"equal": True},
    )
    for k, v in more.items():
        setattr(ctx, k, v)
    return ctx


def test_a_turn_the_fault_wrote_that_no_chat_holds_is_lost(tmp_path, monkeypatch):
    """The second slice's faults write turns themselves (with the server
    asleep or down): each is looked for after the restart."""
    _chat(tmp_path)
    data = tmp_path / "data"

    def wrote(run):
        run.turns.append(("5b000001-0000-4000-8000-000000000000", "a turn no chat holds"))
    monkeypatch.setitem(series_faults.FAULTS, "wrote", wrote)
    result = series_faults.run_fault("wrote", _stub_ctx(data), random.Random(1))
    assert result["ok"] is False and len(result["lost"]) == 1 and "no chat for session 5b000001" in result["lost"][0]


def test_sleep_and_memory_cap_say_when_this_system_cannot_run_them(tmp_path, monkeypatch):
    _chat(tmp_path)
    data = tmp_path / "data"
    monkeypatch.delattr(series_faults.signal, "SIGSTOP", raising=False)
    r = series_faults.run_fault("server-sleep-30", _stub_ctx(data), random.Random(1))
    assert r["detail"] == {"skipped": "no SIGSTOP on this system"}
    monkeypatch.setattr(series_faults.shutil, "which", lambda _name: None)
    r = series_faults.run_fault("memory-cap", _stub_ctx(data), random.Random(1))
    assert r["detail"] == {"skipped": "no systemd-run --user here"}


def test_the_root_snapshot_sees_a_changed_added_or_removed_file(tmp_path):
    (tmp_path / "a.csv").write_text("x\n", encoding="utf-8")
    (tmp_path / "b.csv").write_text("y\n", encoding="utf-8")
    before = series_faults._root_files(tmp_path)
    (tmp_path / "a.csv").write_text("x\nmore\n", encoding="utf-8")
    (tmp_path / "b.csv").unlink()
    (tmp_path / "c.csv").write_text("z\n", encoding="utf-8")
    after = series_faults._root_files(tmp_path)
    assert sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k)) == ["a.csv", "b.csv", "c.csv"]


def test_the_full_disk_fault_is_named_as_not_available_here():
    assert "full-disk" not in series_faults.FAULTS and "mount" in series_faults.FULL_DISK
