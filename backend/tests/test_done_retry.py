"""#done that fails midway is finished on the retry (tk_4541b6c1).

A #done writes the board (tasks.csv), the tasks' history (task_events.csv)
and its ledger (done.csv), in that order. A write that fails leaves the
others as they were; the next read applies the tag again. Each task ends
with one ledger row, one status event and one done_in_chat, whichever write
failed — and a task the operator reopened meanwhile is not closed again.
Also «reopened» compares moments, not their spelling.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import donelib, taskevents
from backend.server import create_app
from tests.conftest import app_with_copied_data, moved_test_clock, prepared_test_data

AGENT = "cc-retry001"


def _chat(root: Path, turns: list[str]) -> None:
    d = root / "projects" / "alpha" / "chats" / AGENT
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({
        "agent_id": AGENT, "agent_name": "lead", "project": "alpha",
        "created_date": "2609-01", "last_active": "2026-09-01T11:00:00",
    }), encoding="utf-8")
    body = [f"# Chat log — {AGENT}\n"]
    for i, user in enumerate(turns, start=1):
        body.append(f"\n## Turn {i} · 2026-09-01T10:{i:02d}:00\n**User**: {user}\n**Agent**: ok\n")
    (d / "chat.md").write_text("".join(body), encoding="utf-8")


class Faults:
    """One write of the #done fails: the n-th write of ``file`` from donelib
    or the history writer, before it lands or after it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.armed: tuple[str, int, str] | None = None
        self.seen = 0
        real_rewrite = donelib.rewrite_rows

        def rewrite(path, *a, **kw):
            return self._wrap(path, lambda: real_rewrite(path, *a, **kw))

        monkeypatch.setattr(donelib, "rewrite_rows", rewrite)
        for mod in (taskevents, donelib):
            real = getattr(mod, "append_rows_raw", None)
            if real is None:
                continue

            def append(path, *a, _real=real, **kw):
                return self._wrap(path, lambda: _real(path, *a, **kw))

            monkeypatch.setattr(mod, "append_rows_raw", append)
        from backend import file_safety
        real_replace = file_safety.replace_file

        def replace(src, dst, *a, **kw):
            name = Path(dst).name + ":replace"
            return self._wrap(name, lambda: real_replace(src, dst, *a, **kw))

        monkeypatch.setattr(file_safety, "replace_file", replace)
        real_json = getattr(donelib, "atomic_write_json", None)
        if real_json is not None:
            def write_json(path, *a, **kw):
                return self._wrap(path, lambda: real_json(path, *a, **kw))

            monkeypatch.setattr(donelib, "atomic_write_json", write_json)

    def arm(self, file: str, n: int, when: str) -> None:
        self.armed, self.seen = (file, n, when), 0

    def _wrap(self, path, call):
        if self.armed is None or Path(path).name != self.armed[0]:
            return call()
        self.seen += 1
        if self.seen != self.armed[1]:
            return call()
        when = self.armed[2]
        self.armed = None
        if when == "before":
            raise OSError("injected: the write was refused")
        call()
        raise OSError("injected: failed after the write")


@pytest.fixture(scope="module")
def three_tasks(tmp_path_factory):
    root = tmp_path_factory.mktemp("done-retry-tasks") / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    (root / "done.json").write_text('{"since": "2000-01-01T00:00:00"}', encoding="utf-8")
    with moved_test_clock(), pytest.MonkeyPatch.context() as patch:
        patch.setenv("SP_EXAMPLES", "0")
        with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
            ids = []
            for i, title in enumerate(("First", "Second", "Third")):
                r = c.post("/api/tasks", json={
                    "created_date": "2609-01", "created_time": f"09:0{i}", "project": "alpha",
                    "agent_id": "operator", "title": title, "status": "doing",
                })
                ids.append(r.json()["metadata"]["id"])
    return prepared_test_data(root), ids


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, three_tasks):
    prepared, ids = three_tasks
    root = tmp_path / "data"
    with TestClient(app_with_copied_data(prepared, root)) as c:
        yield c, root, ids, Faults(monkeypatch)


def _store(c: TestClient):
    return c.app.state.store  # type: ignore[attr-defined]


def _status(c: TestClient, tid: str) -> str:
    return c.get(f"/api/tasks/{tid}").json()["metadata"]["status"]


def _read(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _apply(c: TestClient) -> None:
    store = _store(c)
    store.rebuild()
    donelib.adopt(store)


def _fail_then_retry(c: TestClient, faults: Faults, *points: tuple[str, int, str]) -> None:
    for point in points:
        faults.arm(*point)
        try:
            _apply(c)
        except OSError:
            pass
        faults.armed = None
    _apply(c)


def _outcome(root: Path, tids: list[str]) -> dict[str, tuple[int, int, int]]:
    """Per task: (ledger rows that moved it, status→done events, done_in_chat events)."""
    ledger = _read(root / "done.csv")
    events = _read(root / "task_events.csv")
    return {tid: (
        sum(1 for r in ledger if r["task_id"] == tid and r["result"] == "moved"),
        sum(1 for e in events if e["task_id"] == tid and e["field"] == "status" and e["new_value"] == "done"),
        sum(1 for e in events if e["task_id"] == tid and e["field"] == "done_in_chat"),
    ) for tid in tids}


POINTS = [
    ("tasks.csv", 1, "before"),
    ("tasks.csv", 1, "after"),
    ("task_events.csv", 1, "before"),
    ("task_events.csv", 1, "after"),
    ("task_events.csv", 2, "before"),
    ("done.csv", 1, "before"),
    ("done.csv", 1, "after"),
]
IDS = [f"{f}#{n}-{w}" for f, n, w in POINTS]


def _scenario(root: Path, ids: list[str], several: bool) -> list[str]:
    t1, t2, _t3 = ids
    if several:
        _chat(root, [f"{t1} and {t2}", f"#done {t1}, {t2}"])
        return [t1, t2]
    _chat(root, [f"{t1} go", "#done"])
    return [t1]


@pytest.mark.parametrize("several", [False, True], ids=["one", "several"])
@pytest.mark.parametrize("point", POINTS, ids=IDS)
def test_a_failure_after_any_step_is_finished_on_retry(env, point, several) -> None:
    c, root, ids, faults = env
    closed = _scenario(root, ids, several)
    _fail_then_retry(c, faults, point)
    assert _outcome(root, ids) == {t: (1, 1, 1) if t in closed else (0, 0, 0) for t in ids}
    assert {t for t in ids if _status(c, t) == "done"} == set(closed)
    where = {e["new_value"] for e in _read(root / "task_events.csv") if e["field"] == "done_in_chat"}
    assert where == {f"{AGENT}#2"}


def test_two_retries_in_a_row(env) -> None:
    c, root, ids, faults = env
    closed = _scenario(root, ids, True)
    _fail_then_retry(c, faults, ("tasks.csv", 1, "after"), ("task_events.csv", 1, "before"), ("done.csv", 1, "before"))
    assert _outcome(root, ids) == {t: (1, 1, 1) if t in closed else (0, 0, 0) for t in ids}


def test_a_retry_after_full_success_adds_nothing(env) -> None:
    c, root, ids, _faults = env
    _scenario(root, ids, True)
    _apply(c)
    ledger, events = _read(root / "done.csv"), _read(root / "task_events.csv")
    _apply(c)
    _apply(c)
    assert _read(root / "done.csv") == ledger
    assert _read(root / "task_events.csv") == events


def test_a_task_reopened_between_the_failure_and_the_retry_stays_open(env) -> None:
    c, root, ids, faults = env
    t1 = _scenario(root, ids, False)[0]
    faults.arm("tasks.csv", 1, "after")
    with pytest.raises(OSError):
        _apply(c)
    faults.armed = None
    _store(c).rebuild()
    c.post(f"/api/tasks/{t1}/update", json={"status": "doing", "actor": "operator"})
    _apply(c)
    assert _status(c, t1) == "doing"
    assert _outcome(root, [t1]) == {t1: (1, 1, 1)}
    assert donelib.reopened(_store(c), t1) is True


# -- «reopened» compares moments ----------------------------------------------

def _closed_then(c: TestClient, root: Path, tid: str, applied: list[str], events: list[tuple[str, str]]) -> bool:
    ledger = root / "done.csv"
    with ledger.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(donelib.DONE_COLUMNS))
        w.writeheader()
        for i, at in enumerate(applied):
            w.writerow({"id": f"dn_{i:08d}", "task_id": tid, "project": "alpha", "agent_id": AGENT,
                        "turn": str(i + 1), "start_turn": "1", "at": at, "applied_at": at, "result": "moved"})
    path = root / "task_events.csv"
    rows = _read(path)
    for i, (ts, status) in enumerate(events):
        rows.append({"event_id": f"ev_t{i:08d}", "task_id": tid, "timestamp": ts, "actor": "operator",
                     "field": "status", "old_value": "doing" if status == "done" else "done", "new_value": status})
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    _board_holds(root, tid, "done")  # the event rule alone; the retry tests cover the board check
    _store(c).rebuild()
    return donelib.reopened(_store(c), tid)


def _board_holds(root: Path, tid: str, status: str) -> None:
    """The board as the history leaves it: the task in its last status."""
    path = root / "tasks.csv"
    rows = _read(path)
    for r in rows:
        if r["id"] == tid:
            r["status"] = status
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def _west(local: str) -> str:
    """The same moment written with a far-west offset (its clock reads earlier)."""
    at = datetime.fromisoformat(local).astimezone()
    return at.astimezone(timezone(timedelta(hours=-12))).isoformat(timespec="seconds")


@pytest.mark.parametrize("applied,event,reopened", [
    # One-digit hour: "9:10" sorts after "10:00" as text, but is before it.
    (["2026-11-28T10:00:00"], ("2026-11-28T9:10:00", "doing"), False),
    (["2026-11-28T09:05:00"], ("2026-11-28T9:10", "doing"), True),
    # A zone: the same moment written in another offset reads earlier as text.
    (["2026-11-28T09:05:00"], (_west("2026-11-28T09:10:00"), "doing"), True),
    (["2026-11-28T09:05:00"], (_west("2026-11-28T09:00:00"), "doing"), False),
    # Seconds or none, a space or a T.
    (["2026-11-28 09:06:00"], ("2026-11-28T09:05:00", "doing"), False),
    (["2026-11-28T09:05"], ("2026-11-28T09:05:30", "doing"), True),
    (["2026-11-28T09:05:30"], ("2026-11-28T09:05", "doing"), False),
    # The YYMM-DD day form.
    (["2611-28 09:05"], ("2026-11-28T09:10:00", "doing"), True),
    (["2611-28 09:05"], ("2026-11-28T09:00:00", "doing"), False),
    # The latest #done is the latest moment, not the largest text.
    (["2026-11-28T9:00:00", "2026-11-28T10:00:00"], ("2026-11-28T9:30:00", "doing"), False),
    # Moved back to done is not reopened.
    (["2026-11-28T09:05:00"], ("2026-11-28T09:10:00", "done"), False),
])
def test_reopened_compares_moments(env, applied, event, reopened) -> None:
    c, root, ids, _faults = env
    assert _closed_then(c, root, ids[0], applied, [event]) is reopened


def _history_then(c: TestClient, root: Path, tid: str, applied: str, events: list[tuple[str, str, str]]) -> bool:
    """reopened() after a #done applied at ``applied`` and these status
    events (moment, from, to), in this order in the file."""
    ledger = root / "done.csv"
    with ledger.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(donelib.DONE_COLUMNS))
        w.writeheader()
        w.writerow({"id": "dn_00000001", "task_id": tid, "project": "alpha", "agent_id": AGENT,
                    "turn": "1", "start_turn": "1", "at": applied, "applied_at": applied, "result": "moved"})
    path = root / "task_events.csv"
    rows = _read(path)
    for i, (ts, old, new) in enumerate(events):
        rows.append({"event_id": f"ev_h{i:08d}", "task_id": tid, "timestamp": ts, "actor": "operator",
                     "field": "status", "old_value": old, "new_value": new})
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    _board_holds(root, tid, "done")  # the event rule alone; the retry tests cover the board check
    _store(c).rebuild()
    return donelib.reopened(_store(c), tid)


T = "2026-11-28T09:05:00"


@pytest.mark.parametrize("events,reopened", [
    # The critic's case: a move between columns in the close's second, then the close.
    ([(T, "doing", "todo"), (T, "todo", "done")], False),
    # A column change that never left done is not a reopening.
    ([(T, "doing", "done"), ("2026-11-28T09:10:00", "todo", "doing")], False),
    # Left done in the close's second, after the close: reopened.
    ([(T, "doing", "done"), (T, "done", "doing")], True),
    # Left done in the same second but before the close: not reopened.
    ([(T, "done", "doing"), (T, "doing", "done")], False),
    # Left done later.
    ([(T, "doing", "done"), ("2026-11-28T09:10", "done", "todo")], True),
])
def test_reopened_counts_only_leaving_done_after_the_close(env, events, reopened) -> None:
    c, root, ids, _faults = env
    assert _history_then(c, root, ids[0], T, events) is reopened


# -- every write of the sequence, then a retry / a reopen and a retry / two retries

WRITES = [
    ("done_pending.json", 1, "before"), ("done_pending.json", 1, "after"),
    ("done_pending.json", 2, "before"), ("done_pending.json", 2, "after"),
    ("done_pending.json", 3, "before"), ("done_pending.json", 3, "after"),
    ("tasks.csv", 1, "before"), ("tasks.csv", 1, "after"), ("tasks.csv:replace", 1, "before"),
    ("task_events.csv", 1, "before"), ("task_events.csv", 1, "after"),
    ("task_events.csv", 2, "before"), ("task_events.csv", 2, "after"),
    ("done.csv", 1, "before"), ("done.csv", 1, "after"),
]
WIDS = [f"{f}#{n}-{w}" for f, n, w in WRITES]


def _fail_once(c: TestClient, faults: Faults, point: tuple[str, int, str]) -> None:
    faults.arm(*point)
    try:
        _apply(c)
    except OSError:
        pass
    faults.armed = None
    _store(c).rebuild()


@pytest.mark.parametrize("several", [False, True], ids=["one", "several"])
@pytest.mark.parametrize("then", ["retry", "reopen", "manual", "twice"])
@pytest.mark.parametrize("point", WRITES, ids=WIDS)
def test_every_write_then_a_retry(env, point, then, several) -> None:
    # The operator acts in the same second as the failed read, or the next.
    c, root, ids, faults = env
    closed = _scenario(root, ids, several)
    _fail_once(c, faults, point)
    shown = {t for t in closed if _status(c, t) == "done"}
    by_hand: set[str] = set()
    if then == "reopen":
        # The operator moves back what the board shows done.
        for t in shown:
            c.post(f"/api/tasks/{t}/update", json={"status": "doing", "actor": "operator"})
    if then == "manual":
        # The operator closes by hand what the board does not show done.
        by_hand = set(closed) - shown
        for t in by_hand:
            c.post(f"/api/tasks/{t}/update", json={"status": "done", "actor": "operator"})
    _apply(c)
    if then == "twice":
        _apply(c)
    want = {t: (0, 1, 0) if t in by_hand else (1, 1, 1) if t in closed else (0, 0, 0) for t in ids}
    assert _outcome(root, ids) == want
    expect_done = set(closed) - shown if then == "reopen" else set(closed)
    assert {t for t in ids if _status(c, t) == "done"} == expect_done
    for t in shown if then == "reopen" else ():
        assert donelib.reopened(_store(c), t) is True
    for t in by_hand:
        assert [r["result"] for r in _read(root / "done.csv") if r["task_id"] == t] == ["already"]


@pytest.mark.parametrize("several", [False, True], ids=["one", "several"])
def test_a_manual_close_after_a_failed_replace_is_the_operators(env, several) -> None:
    # The critic's case: both journal writes land, the board's replace
    # fails (it stays doing), the operator closes it by hand: the retry
    # records the operator's close, not a #done move.
    c, root, ids, faults = env
    closed = _scenario(root, ids, several)
    _fail_once(c, faults, ("tasks.csv:replace", 1, "before"))
    assert all(_status(c, t) == "doing" for t in closed)
    for t in closed:
        c.post(f"/api/tasks/{t}/update", json={"status": "done", "actor": "operator"})
    _apply(c)
    assert _outcome(root, closed) == {t: (0, 1, 0) for t in closed}
    assert all(r["result"] == "already" for r in _read(root / "done.csv") if r["task_id"] in closed)


def test_a_reopen_in_the_moves_second_after_a_late_history(env) -> None:
    # The critic's case: the history fails after the board took the move,
    # the operator reopens in that same second, the retry writes the move's
    # history late: the task stays open and reads as reopened.
    c, root, ids, faults = env
    (t1,) = _scenario(root, ids, False)
    _fail_once(c, faults, ("task_events.csv", 1, "before"))
    assert _status(c, t1) == "done"
    c.post(f"/api/tasks/{t1}/update", json={"status": "doing", "actor": "operator"})
    _apply(c)
    assert _status(c, t1) == "doing"
    assert _outcome(root, [t1]) == {t1: (1, 1, 1)}
    assert donelib.reopened(_store(c), t1) is True


def test_a_reopen_a_minute_after_the_failed_read(env, monkeypatch) -> None:
    # The same with the operator a minute later, as in real use.
    c, root, ids, faults = env
    monkeypatch.setattr(donelib, "now_iso", lambda: (datetime.now() - timedelta(minutes=1))
                        .strftime("%Y-%m-%dT%H:%M:%S"))
    (t1,) = _scenario(root, ids, False)
    _fail_once(c, faults, ("task_events.csv", 1, "before"))
    c.post(f"/api/tasks/{t1}/update", json={"status": "doing", "actor": "operator"})
    _apply(c)
    assert _status(c, t1) == "doing"
    assert _outcome(root, [t1]) == {t1: (1, 1, 1)}
    assert donelib.reopened(_store(c), t1) is True


def test_the_board_landed_but_its_mark_did_not(env) -> None:
    # The critic's first case: the plan's "landed" write fails after the
    # board was replaced; the operator reopens; the retry must not close it.
    c, root, ids, faults = env
    (t1,) = _scenario(root, ids, False)
    _fail_once(c, faults, ("done_pending.json", 2, "before"))
    if _status(c, t1) == "done":
        c.post(f"/api/tasks/{t1}/update", json={"status": "doing", "actor": "operator"})
        _apply(c)
        assert _status(c, t1) == "doing"
    else:
        _apply(c)
        assert _status(c, t1) == "done"
    assert _outcome(root, [t1]) == {t1: (1, 1, 1)}


# -- several tags on one task ---------------------------------------------------

OTHER = "cc-retry002"


def _second_chat(root: Path, turns: list[str]) -> None:
    d = root / "projects" / "alpha" / "chats" / OTHER
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({
        "agent_id": OTHER, "agent_name": "second", "project": "alpha",
        "created_date": "2609-01", "last_active": "2026-09-01T11:00:00",
    }), encoding="utf-8")
    body = [f"# Chat log — {OTHER}\n"]
    for i, user in enumerate(turns, start=1):
        body.append(f"\n## Turn {i} · 2026-09-01T10:{i:02d}:30\n**User**: {user}\n**Agent**: ok\n")
    (d / "chat.md").write_text("".join(body), encoding="utf-8")


@pytest.mark.parametrize("point", WRITES, ids=WIDS)
def test_two_tags_on_one_task_keep_their_first_decisions(env, point) -> None:
    # Two chats close the same task in one read: the first moves it, the
    # second is "already". A failure, the operator reopens, a retry: the
    # retry applies those decisions, it does not decide the second again.
    c, root, ids, faults = env
    t1 = ids[0]
    _chat(root, [f"{t1} go", f"#done {t1}"])
    _second_chat(root, [f"#done {t1}"])
    _fail_once(c, faults, point)
    shown = _status(c, t1) == "done"
    if shown:
        c.post(f"/api/tasks/{t1}/update", json={"status": "doing", "actor": "operator"})
    _apply(c)
    assert _outcome(root, [t1]) == {t1: (1, 1, 1)}
    results = sorted(r["result"] for r in _read(root / "done.csv") if r["task_id"] == t1)
    assert results == ["already", "moved"]
    assert _status(c, t1) == ("doing" if shown else "done")


def test_manual_close_without_history_does_not_claim_a_failed_done(env, monkeypatch):
    import errno

    c, root, ids, faults = env
    (tid,) = _scenario(root, ids, False)
    _fail_once(c, faults, ("tasks.csv:replace", 1, "before"))

    def no_history(*args, **kwargs):
        raise OSError(errno.ENOSPC, "history storage unavailable")

    with monkeypatch.context() as failed:
        failed.setattr(taskevents, "append_history", no_history)
        assert c.post(f"/api/tasks/{tid}/update", json={"status": "done", "actor": "operator"}).status_code == 507
    _apply(c)

    assert _status(c, tid) == "done"
    assert _outcome(root, [tid]) == {tid: (0, 0, 0)}
    assert [r["result"] for r in _read(root / "done.csv") if r["task_id"] == tid] == ["already"]


def test_manual_close_between_retry_read_and_board_lock_stays_manual(env, monkeypatch):
    c, root, ids, faults = env
    (tid,) = _scenario(root, ids, False)
    _fail_once(c, faults, ("tasks.csv:replace", 1, "before"))
    rewrite = donelib.rewrite_rows
    intervened = False

    def close_before_lock(path, *args, **kwargs):
        nonlocal intervened
        if path.name == "tasks.csv" and not intervened:
            intervened = True
            assert c.post(f"/api/tasks/{tid}/update", json={"status": "done", "actor": "operator"}).status_code == 200
        return rewrite(path, *args, **kwargs)

    monkeypatch.setattr(donelib, "rewrite_rows", close_before_lock)
    _apply(c)

    assert intervened
    assert _outcome(root, [tid]) == {tid: (0, 1, 0)}
    assert [r["result"] for r in _read(root / "done.csv") if r["task_id"] == tid] == ["already"]


def test_same_second_reopen_and_reclose_precede_late_done_history(env, monkeypatch):
    c, root, ids, faults = env
    monkeypatch.setattr(donelib, "now_iso", lambda: T)
    (tid,) = _scenario(root, ids, False)
    _fail_once(c, faults, ("task_events.csv", 1, "before"))
    assert _status(c, tid) == "done"
    for status in ("doing", "done"):
        assert c.post(f"/api/tasks/{tid}/update", json={"status": status, "actor": "operator"}).status_code == 200

    path = root / "task_events.csv"
    events = _read(path)
    for event in events:
        if event["task_id"] == tid and event["field"] == "status":
            event["timestamp"] = T
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(events[0]))
        writer.writeheader()
        writer.writerows(events)

    _apply(c)
    assert _outcome(root, [tid]) == {tid: (1, 2, 1)}
    assert _status(c, tid) == "done"
    assert donelib.reopened(_store(c), tid) is True


def test_old_task_csv_and_backup_export_keep_the_exact_mark(env, tmp_path):
    import tarfile

    from backend import backup
    from backend.db import ViewStore
    from backend.entities import DONE_MOVE_COLUMN

    c, root, ids, _faults = env
    (tid,) = _scenario(root, ids, False)
    path = root / "tasks.csv"
    old = _read(path)
    assert all(not row.pop(DONE_MOVE_COLUMN) for row in old)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(old[0]))
        writer.writeheader()
        writer.writerows(old)
    _store(c).rebuild()
    legacy = c.get(f"/api/tasks/{tid}").json()["metadata"]
    assert legacy["status"] == "doing"
    assert legacy[DONE_MOVE_COLUMN] in ("", None)

    _apply(c)
    board = {row["id"]: row for row in _read(path)}
    mark = board[tid][DONE_MOVE_COLUMN]
    assert mark == donelib._id(AGENT, 2, tid)
    assert not board[ids[1]][DONE_MOVE_COLUMN]
    detail = c.get(f"/api/tasks/{tid}").json()["metadata"]
    assert detail["status"] == "done" and detail[DONE_MOVE_COLUMN] == mark

    archives = tmp_path / "backup-export"
    archive = backup.create(root, archives, kind="manual")
    assert archive.path is not None
    with tarfile.open(archive.path, "r:gz") as exported:
        member = next(m for m in exported.getmembers() if Path(m.name).name == "tasks.csv")
        entry = exported.extractfile(member)
        assert entry is not None and entry.read() == path.read_bytes()

    restored = tmp_path / "restored"
    restored.mkdir()
    backup.restore(archives, archive.name, restored)
    assert (restored / "tasks.csv").read_bytes() == path.read_bytes()
    restored_store = ViewStore(data_root=restored)
    restored_store.rebuild()
    new_row = restored_store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (tid,))
    assert new_row and new_row[DONE_MOVE_COLUMN] == mark and new_row["status"] == "done"


def test_done_move_is_server_owned_in_http_and_mcp(env, monkeypatch):
    from backend import mcp
    from backend.entities import DONE_MOVE_COLUMN

    from .test_mcp_tools_pass_the_gate import _GatedApi

    c, root, ids, _faults = env
    (tid,) = _scenario(root, ids, False)
    _apply(c)
    before = (root / "tasks.csv").read_bytes()
    fields = {DONE_MOVE_COLUMN: "dn_forged:0"}
    for actor in ("operator", AGENT):
        headers = {mcp.VIA_HEADER: mcp.VIA_VALUE} if actor == AGENT else {}
        update = c.post(f"/api/tasks/{tid}/update", json={"actor": actor, **fields}, headers=headers)
        create = c.post("/api/tasks", json={"project": "alpha", "title": "Forged move", "actor": actor, **fields},
                        headers=headers)
        for answer in (update, create):
            assert answer.status_code == 422
            assert "server records #done moves" in answer.json()["detail"]

    translator = mcp.Translator(_GatedApi(c), cwd=str(root))
    monkeypatch.setattr(translator, "identity", lambda: {
        "project": "alpha", "agent_id": AGENT, "session_id": "session-alpha",
    })
    with pytest.raises(mcp.ApiError, match=DONE_MOVE_COLUMN):
        translator.call("task_update", {"id": tid, **fields})
    with pytest.raises(mcp.ApiError, match=f"{DONE_MOVE_COLUMN}|server records #done moves"):
        translator.call("write_entry", {"lens": "task", "fields": {"title": "Forged move", "tags": "ag_bug", **fields}})
    assert (root / "tasks.csv").read_bytes() == before


def test_a_pre_upgrade_pending_plan_can_still_finish(env):
    c, root, ids, faults = env
    (tid,) = _scenario(root, ids, False)
    _fail_once(c, faults, ("task_events.csv", 1, "before"))
    journal = root / donelib.PENDING
    pending = json.loads(journal.read_text(encoding="utf-8"))
    for plan in pending["plans"].values():
        plan.pop("mark")
        plan["events"] = 0
    journal.write_text(json.dumps(pending), encoding="utf-8")
    _apply(c)
    assert _outcome(root, [tid]) == {tid: (1, 1, 1)}


@pytest.mark.parametrize("late_done_history", [False, True])
def test_delayed_history_from_before_done_cannot_report_a_reopen(env, monkeypatch, late_done_history):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    c, root, ids, faults = env
    (tid,) = _scenario(root, ids, False)
    endpoint = f"/api/tasks/{tid}/update"
    monkeypatch.setattr(donelib, "now_iso", lambda: T)
    assert c.post(endpoint, json={"status": "done", "actor": "operator"}).status_code == 200
    held, release = Event(), Event()
    append = taskevents.append_history

    def append_after_done(store, events, **kwargs):
        if any(task == tid and field == "status" and old == "done" and new == "doing"
               for task, _, field, old, new in events):
            held.set()
            assert release.wait(5)
        return append(store, events, **kwargs)

    monkeypatch.setattr(taskevents, "append_history", append_after_done)
    with ThreadPoolExecutor(max_workers=1) as workers:
        opened = workers.submit(c.post, endpoint, json={"status": "doing", "actor": "operator"})
        try:
            assert held.wait(5)
            if late_done_history:
                _fail_once(c, faults, ("task_events.csv", 1, "before"))
            else:
                _apply(c)
        finally:
            release.set()
        assert opened.result(timeout=5).status_code == 200

    _apply(c)
    assert _status(c, tid) == "done"
    assert _outcome(root, [tid]) == {tid: (1, 2, 1)}
    assert donelib.reopened(_store(c), tid) is False


def test_the_board_keeps_a_resurface_until_the_next_done_move(env):
    from backend.entities import DONE_MOVE_COLUMN, DONE_MOVE_REOPENED
    from backend.tasklib import resurface_sweep

    c, root, ids, _faults = env
    (tid,) = _scenario(root, ids, False)
    _apply(c)
    endpoint = f"/api/tasks/{tid}/update"
    initial = donelib._id(AGENT, 2, tid)
    assert c.post(endpoint, json={"resurface_on": "2000-01-01", "resurface_to": "todo", "actor": "operator"}).status_code == 200
    assert resurface_sweep(_store(c)) == 1
    assert c.post(endpoint, json={"status": "done", "actor": "operator"}).status_code == 200
    assert c.get(f"/api/tasks/{tid}").json()["metadata"][DONE_MOVE_COLUMN] == initial + DONE_MOVE_REOPENED
    assert donelib.reopened(_store(c), tid) is True

    assert c.post(endpoint, json={"status": "doing", "actor": "operator"}).status_code == 200
    _chat(root, [f"{tid} go", "#done", f"#done {tid}"])
    _apply(c)
    assert c.get(f"/api/tasks/{tid}").json()["metadata"][DONE_MOVE_COLUMN] == donelib._id(AGENT, 3, tid)
    assert donelib.reopened(_store(c), tid) is False


@pytest.mark.parametrize("delete_during_retry", [False, True])
def test_a_deleted_task_without_board_proof_settles_without_a_move_claim(env, monkeypatch, delete_during_retry):
    """A missing board row settles without a move claim, even if it once held the mark."""
    c, root, ids, faults = env
    tid = ids[0]
    _chat(root, [f"{tid} go", f"#done {tid}"])
    _fail_once(c, faults, ("tasks.csv:replace", 1, "before"))
    assert _status(c, tid) == "doing"

    def delete():
        assert c.post(f"/api/tasks/{tid}/delete", json={"actor": "operator"}).status_code == 200
        assert c.get(f"/api/tasks/{tid}").status_code == 404

    if delete_during_retry:
        rewrite = donelib.rewrite_rows
        deleted = False

        def delete_before_lock(path, *args, **kwargs):
            nonlocal deleted
            if path.name == "tasks.csv" and not deleted:
                deleted = True
                delete()
            return rewrite(path, *args, **kwargs)

        monkeypatch.setattr(donelib, "rewrite_rows", delete_before_lock)
    else:
        delete()

    _apply(c)
    ledger = _read(root / "done.csv")
    assert [r["result"] for r in ledger if r["task_id"] == tid] == ["missing"]
    assert _outcome(root, [tid]) == {tid: (0, 0, 0)}
    report = c.get("/api/done-tags", params={"agent_id": AGENT}).json()
    assert report["tasks"] == [] and report["unknown"] == [tid]
    assert not report.get("pending")
    _apply(c)
    assert _read(root / "done.csv") == ledger
    assert not (root / donelib.PENDING).exists()
