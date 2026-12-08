"""The keep rule for the working message ledger (tk_bb6b0378).

What stays whatever its age, the operator's table, and two properties of
the plan: it never names a message the delivery still needs, and a plan
made today names the same messages whether or not plans ran before.
"""

from __future__ import annotations

import csv
import os
import random
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from backend import msgarchive

NOW = datetime(2026, 12, 6, 10, 0, 0)

RECEIVED = {"delivered_via": "terminal", "landed_at": "2026-11-01T10:00:01"}
#: Every calendar day a working day: small cases count plain days.
EVERY = {(NOW - timedelta(days=d)).date() for d in range(1000)}


def _row(msg_id: str, to: str, sent: datetime, **state: str) -> dict[str, str]:
    row = {"id": msg_id, "to_agent": to, "from_agent": "cc-aaaa0001",
           "sent_at": sent.isoformat(timespec="seconds"), "delivered_via": "", "terminal_state": "",
           "codex_thread": "", "codex_checked": "", "read_at": "", "landed_at": ""}
    row.update(state)
    return row


@pytest.mark.parametrize(("state", "why"), [
    ({}, "not delivered"),
    ({"terminal_state": "reserved"}, "not delivered"),
    ({"delivered_via": "terminal", "terminal_state": "sending"}, "send in flight"),
    ({"delivered_via": "terminal", "terminal_state": "uncertain", "landed_at": "x"}, "send in flight"),
    ({"delivered_via": "codex", "codex_thread": "th"}, "Codex send not confirmed"),
    ({"delivered_via": "terminal"}, "not received by the chat"),
    ({"delivered_via": "codex", "codex_thread": "th", "codex_checked": "x"}, "not received by the chat"),
])
def test_what_the_delivery_still_needs_stays_whatever_its_age(state, why):
    old = _row("msg_00000001", "cc-bbbb0002", NOW - timedelta(days=900), **state)
    assert msgarchive.must_stay(old) == why
    assert msgarchive.plan([old], NOW, days=EVERY) == set()


@pytest.mark.parametrize("state", [
    {"delivered_via": "terminal", "landed_at": "x"},
    {"delivered_via": "terminal", "read_at": "x"},
    {"delivered_via": "hook"},
    {"delivered_via": "stop"},
    {"delivered_via": "inbox", "read_at": "x"},
    {"delivered_via": "codex", "codex_thread": "th", "read_at": "x"},
])
def test_a_received_message_is_left_to_the_rule(state):
    old = _row("msg_00000001", "cc-bbbb0002", NOW - timedelta(days=400), **state)
    assert msgarchive.must_stay(old) == ""
    assert msgarchive.plan([old], NOW, days=EVERY) == {"msg_00000001"}


@pytest.mark.parametrize(("age", "rank", "stays"), [
    (2, 1000, True),       # younger than 3 working days: all of them
    (3, 35, True), (3, 36, False),
    (29, 35, True), (30, 35, False), (30, 5, True),
    (179, 5, True), (179, 6, False), (180, 5, False), (180, 1, False),
])
def test_the_operators_table(age, rank, stays):
    assert msgarchive.kept_by_rule(age, rank) is stays


def test_newest_first_per_recipient_and_ties_by_id():
    rows = [_row(f"msg_{i:08x}", "cc-bbbb0002", NOW - timedelta(days=100), **RECEIVED) for i in range(7)]
    rows.append(_row("msg_000000ff", "cc-cccc0003", NOW - timedelta(days=100), **RECEIVED))
    # Same moment: the larger id counts as newer; five per recipient stay.
    assert msgarchive.plan(rows, NOW, days=EVERY) == {"msg_00000000", "msg_00000001"}


def test_a_message_with_no_readable_time_stays():
    row = _row("msg_00000001", "cc-bbbb0002", NOW - timedelta(days=500), **RECEIVED)
    row["sent_at"] = "not a time"
    assert msgarchive.plan([row], NOW, days=EVERY) == set()


def _history(seed: int, days: int = 150) -> list[tuple[dict[str, str], datetime]]:
    """Messages over ``days``, busy days and quiet ones, to a handful of
    recipients, each received after a random delay (some never): (row, when
    it was received)."""
    rng = random.Random(seed)
    out = []
    i = 0
    for d in range(days, -1, -1):
        day = NOW - timedelta(days=d)
        for _ in range(rng.choice([0, 0, 3, 25, 40])):
            sent = day.replace(hour=0, minute=0, second=0) + timedelta(seconds=rng.randrange(86400))
            if sent > NOW:
                continue
            to = rng.choice(["cc-bbbb0002", "cc-cccc0003", "codex-dddd0004", "cc-eeee0005"])
            received = sent + timedelta(hours=rng.choice([0.01, 0.5, 30, 24 * 20, 24 * 1000]))
            out.append((_row(f"msg_{i:08x}", to, sent), received))
            i += 1
    return out


def _as_of(history, at: datetime) -> list[dict[str, str]]:
    """The messages sent by ``at``, in the state they had then."""
    rows = []
    for row, received in history:
        if datetime.fromisoformat(row["sent_at"]) > at:
            continue
        rows.append({**row, **(RECEIVED if received <= at else {})})
    return rows


def _calendar(seed: int, days: int = 160) -> set:
    """A calendar handed in from outside: some weeks busy, weekends often off."""
    rng = random.Random(seed)
    busy = rng.random()
    return {(NOW - timedelta(days=d)).date() for d in range(days)
            if rng.random() < (busy if (NOW - timedelta(days=d)).weekday() < 5 else busy / 4)}


@pytest.mark.parametrize("calendar", ["the journal's working days", "a calendar from outside"])
@pytest.mark.parametrize("seed", range(6))
def test_the_plan_does_not_depend_on_earlier_runs_and_never_takes_back(seed, calendar):
    history = _history(seed)
    given = _calendar(seed) if calendar == "a calendar from outside" else None
    working: set[str] = set()
    archive: set[str] = set()
    left_before: set[str] = set()
    for day in range(150, -1, -1):
        at = NOW - timedelta(days=day)
        rows = _as_of(history, at)
        working |= {r["id"] for r in rows} - archive
        # A calendar as known that day: only days up to it.
        known = None if given is None else {d for d in given if d <= at.date()}
        leave = msgarchive.plan(rows, at, days=known)
        # Never a message the delivery still needs.
        by_id = {r["id"]: r for r in rows}
        assert not [m for m in leave if msgarchive.must_stay(by_id[m])]
        # What left once is named again every day after: it never comes back.
        assert left_before <= leave
        left_before = leave
        moved = leave & working
        archive |= moved
        working -= moved
        # Nothing lost, nothing in both.
        assert working | archive == set(by_id) and not working & archive
    assert archive, "nothing ever left: the history is too thin to test"
    # Daily runs end where one run at the end would.
    final = _as_of(history, NOW)
    assert working == {r["id"] for r in final} - msgarchive.plan(final, NOW, days=given)


def _busy(day: datetime, n: int, to: str = "cc-ffff0009", prefix: str = "b") -> list[dict[str, str]]:
    """``n`` received messages between agents on ``day``."""
    return [_row(f"msg_{prefix}{day:%m%d}{k:03d}", to, day.replace(hour=9) + timedelta(minutes=k), **RECEIVED)
            for k in range(n)]


def _stays(rows: list[dict[str, str]], at: datetime) -> set[str]:
    return {r["id"] for r in rows} - msgarchive.plan(rows, at)


def test_a_holiday_in_full_silence_changes_nothing():
    """The operator's case: away for weeks, nothing written; on return the
    working file holds what it held when he left."""
    rows = [r for d in range(60, 0, -1) for r in _busy(NOW - timedelta(days=d), 30, to=f"cc-{d % 3:04d}aaaa")]
    left = NOW - timedelta(days=1)
    assert _stays(rows, left) == _stays(rows, left + timedelta(days=45))


def test_agents_working_alone_for_days_do_not_grow_the_file():
    """The operator's case: agents left talking for five days, 200 messages
    a day to four chats. The file holds about three days of them, not five."""
    rows: list[dict[str, str]] = []
    sizes = []
    for d in range(5):
        day = NOW - timedelta(days=4 - d)
        for k, to in enumerate(["cc-0001aaaa", "cc-0002aaaa", "cc-0003aaaa", "cc-0004aaaa"]):
            rows += _busy(day, 50, to=to, prefix=f"{k}")
        sizes.append(len(_stays(rows, day.replace(hour=23))))
    assert sizes[-1] <= 3 * 200
    assert sizes[-1] == sizes[-2] == sizes[-3]


def test_a_quiet_chat_beside_a_busy_one_keeps_its_last_messages():
    """The operator's case: ten messages to the one chat he works in, then
    other agents busy for weeks. The quiet chat's messages stay by count:
    all ten under 30 working days, its last five under 180."""
    start = NOW - timedelta(days=200)
    quiet = [_row(f"msg_q{k:07d}", "cc-q0000001", start + timedelta(minutes=k), **RECEIVED) for k in range(10)]
    busy = [r for d in range(1, 200) for r in _busy(start + timedelta(days=d), 25)]
    rows = quiet + busy
    q = {r["id"] for r in quiet}
    assert _stays(rows, start + timedelta(days=25)) >= q
    after_40 = _stays(rows, start + timedelta(days=40)) & q
    assert after_40 == {f"msg_q{k:07d}" for k in range(5, 10)}
    assert _stays(rows, start + timedelta(days=199)) & q == set()


def test_a_day_counts_only_from_the_minimum():
    day = datetime(2026, 11, 20, 12)
    rows = _busy(day, msgarchive.ACTIVE_DAY_MIN - 1) + _busy(day + timedelta(days=1), msgarchive.ACTIVE_DAY_MIN)
    assert msgarchive.working_days(rows) == {(day + timedelta(days=1)).date()}


LIVE = os.environ.get("MESSAGE_ARCHIVE_DATA", "")

# Defined only with a data root (CI counts a skipped test as a failure).
if LIVE:
    def test_the_plan_on_a_real_ledger_leaves_every_needed_message():
        """Read-only over a real messages.csv: what leaves is all received."""
        with open(Path(LIVE) / "messages.csv", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        leave = msgarchive.plan(rows, datetime.now())
        by_id = {r["id"]: r for r in rows}
        assert not [m for m in leave if msgarchive.must_stay(by_id[m])]
        print(f"\n{len(rows)} messages, {len(leave)} leave, {len(rows) - len(leave)} stay")


# -- moving ------------------------------------------------------------------

from backend import msgledger  # noqa: E402


def _ledger(root: Path, rows: list[dict[str, str]]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    full = [{c: r.get(c, "") for c in msgledger._STORAGE_COLUMNS} for r in rows]
    msgledger._write_rows(msgledger.ledger_path(root), full)


def _random_ledger(seed: int, n: int = 400) -> list[dict[str, str]]:
    rng = random.Random(seed)
    rows = []
    for _ in range(n):
        sent = NOW - timedelta(seconds=rng.randrange(10 * 86400))
        state = rng.choice([RECEIVED, RECEIVED, RECEIVED, {"delivered_via": "hook"}, {},
                            {"delivered_via": "terminal"}, {"delivered_via": "terminal", "terminal_state": "sending"}])
        row = _row(f"msg_{rng.getrandbits(32):08x}", rng.choice(["cc-bbbb0002", "cc-cccc0003", "codex-dddd0004"]),
                   sent, **state)
        row.update(project=rng.choice(["alpha", "beta"]), text=rng.choice(["one", "two, with a comma", 'a "quote"',
                                                                          "two\nlines"]), reply_to="")
        rows.append(row)
    return rows


def _snapshot(root: Path) -> dict[str, dict[str, str]]:
    """Every message the program shows, by id; fails on a repeated id."""
    rows = msgledger.read_all_rows(root)
    assert len(rows) == len({r["id"] for r in rows}), "a message shown twice"
    return {r["id"]: r for r in rows}


def _public(rows: list[dict[str, str]]) -> dict[str, dict[str, str]]:
    return {r["id"]: {c: r.get(c, "") for c in msgledger.COLUMNS} for r in rows}


@pytest.mark.parametrize("seed", range(5))
def test_a_move_loses_nothing_repeats_nothing_and_a_second_run_writes_nothing(tmp_path, seed):
    root = tmp_path / "data"
    rows = _random_ledger(seed)
    _ledger(root, rows)
    before = _public(rows)
    planned = msgarchive.move(root, now=NOW, dry_run=True)
    assert sorted(p.name for p in root.iterdir()) == ["messages.csv", "messages.csv.lock"], "a dry run wrote"
    report = msgarchive.move(root, now=NOW)
    assert {k: report[k] for k in ("moved", "by_month", "stay")} == {k: planned[k] for k in ("moved", "by_month", "stay")}
    assert report["moved"] > 0 and report["first_copy"]
    assert _snapshot(root) == before
    working = {r["id"] for r in msgledger.read_rows(root)}
    archived = {r["id"] for r in msgledger.archived_rows(root)}
    assert not working & archived and working | archived == set(before)
    assert not [m for m in archived if msgarchive.must_stay(before[m])]
    files = {p: p.stat().st_mtime_ns for p in root.rglob("*.csv")}
    again = msgarchive.move(root, now=NOW)
    assert again["moved"] == 0 and not again["first_copy"]
    assert {p: p.stat().st_mtime_ns for p in root.rglob("*.csv")} == files


def test_the_first_copy_is_made_once_and_never_written_over(tmp_path):
    root = tmp_path / "data"
    rows = _random_ledger(1)
    _ledger(root, rows)
    original = msgledger.ledger_path(root).read_bytes()
    assert msgarchive.move(root, now=NOW)["first_copy"]
    assert (root / msgarchive.FIRST_COPY).read_bytes() == original
    later = _random_ledger(2)
    with msgledger.editing(root) as live:
        live.extend({c: r.get(c, "") for c in msgledger._STORAGE_COLUMNS} for r in later)
    assert not msgarchive.move(root, now=NOW + timedelta(days=30))["first_copy"]
    assert (root / msgarchive.FIRST_COPY).read_bytes() == original


@pytest.mark.parametrize("cut", ["after the archive", "between months"])
def test_a_move_cut_off_half_way_shows_each_message_once_and_the_next_run_finishes(tmp_path, monkeypatch, cut):
    root = tmp_path / "data"
    rows = _random_ledger(3)
    _ledger(root, rows)
    before = _public(rows)
    ledger_bytes = msgledger.ledger_path(root).read_bytes()

    class Cut(Exception):
        pass

    if cut == "after the archive":
        def no_ledger(*_a, **_k):
            raise Cut
        monkeypatch.setattr(msgledger, "_write_rows", no_ledger)
    else:
        real = msgarchive._write_synced
        calls = []

        def second_month_fails(path, text):
            calls.append(path)
            if path.parent.name == msgledger.ARCHIVE_DIR and len([c for c in calls if c.parent.name == msgledger.ARCHIVE_DIR]) == 2:
                raise Cut
            real(path, text)
        monkeypatch.setattr(msgarchive, "_write_synced", second_month_fails)
    with pytest.raises(Cut):
        msgarchive.move(root, now=NOW)
    monkeypatch.undo()
    # The ledger is untouched; what reached the archive is also in the ledger.
    assert msgledger.ledger_path(root).read_bytes() == ledger_bytes
    assert msgledger.archived_rows(root), "nothing reached the archive: the cut came too early to test"
    assert _snapshot(root) == before
    msgarchive.move(root, now=NOW)
    assert _snapshot(root) == before
    working = {r["id"] for r in msgledger.read_rows(root)}
    archived = [r["id"] for r in msgledger.archived_rows(root)]
    assert len(archived) == len(set(archived)) and not working & set(archived)


def test_edits_of_the_ledger_never_bring_a_moved_message_back(tmp_path):
    root = tmp_path / "data"
    _ledger(root, _random_ledger(4))
    msgarchive.move(root, now=NOW)
    archived = {r["id"] for r in msgledger.archived_rows(root)}
    msgledger.add(root, project="alpha", from_agent="cc-aaaa0001", to_agent="cc-bbbb0002", text="new")
    msgledger.inbox(root, "cc-bbbb0002")
    assert not archived & {r["id"] for r in msgledger.read_rows(root)}


def test_a_new_message_never_takes_an_archived_id(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _ledger(root, _random_ledger(5))
    msgarchive.move(root, now=NOW)
    archived = sorted(r["id"] for r in msgledger.archived_rows(root))
    offered = iter([archived[0], archived[1], "msg_0000beef"])
    monkeypatch.setattr(msgledger.secrets, "token_hex", lambda _n: next(offered)[4:])
    assert msgledger.add(root, project="alpha", from_agent="cc-aaaa0001", to_agent="cc-bbbb0002",
                         text="new")["id"] == "msg_0000beef"


# -- what reads the archive ------------------------------------------------------

import json  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from backend import mcp  # noqa: E402
from backend.server import create_app  # noqa: E402

SENDER, RECIPIENT = "cc-aaaa0001", "cc-bbbb0002"


def _chat(root: Path, agent: str, project: str = "alpha") -> None:
    d = root / "projects" / project / "chats" / agent
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({"agent_id": agent, "project": project, "tool": "claude-code",
                                             "last_active": "2026-11-19T10:00:00"}), encoding="utf-8")


def _archived_thread(root: Path) -> tuple[str, str, str]:
    """A question long ago and its answer, both received and both archived,
    and a recent message that stays: their ids."""
    old = NOW - timedelta(days=400)
    question = _row("msg_0000a001", RECIPIENT, old, **RECEIVED, project="alpha", from_agent=SENDER,
                    text="the old question", reply_to="")
    answer = _row("msg_0000a002", SENDER, old + timedelta(minutes=5), **RECEIVED, project="alpha",
                  from_agent=RECIPIENT, text="the old answer", reply_to="msg_0000a001")
    answer[msgledger._RETURN_KEY] = "request:old-key"
    recent = _row("msg_0000a003", RECIPIENT, NOW - timedelta(hours=1), **RECEIVED, project="alpha",
                  from_agent=SENDER, text="recent", reply_to="")
    # Other agents at work every day since: the working days that age them.
    background = [_row(f"msg_f{d:03d}{k:04d}", "cc-ffff0009", NOW - timedelta(days=d, minutes=k), **RECEIVED,
                       project="alpha", from_agent="cc-ffff0008", text="busy", reply_to="")
                  for d in range(1, 200) for k in range(msgarchive.ACTIVE_DAY_MIN)]
    _ledger(root, [question, answer, recent, *background])
    msgarchive.move(root, now=NOW)
    archived = {r["id"] for r in msgledger.archived_rows(root)}
    assert {question["id"], answer["id"]} <= archived and recent["id"] not in archived
    return question["id"], answer["id"], recent["id"]


@pytest.fixture()
def served(tmp_path: Path):
    root = tmp_path / "data"
    for agent in (SENDER, RECIPIENT):
        _chat(root, agent)
    ids = _archived_thread(root)
    with TestClient(create_app(data_root=root, watch=False, run_monitor=False)) as c:
        yield root, c, ids


def test_the_history_and_one_message_read_the_archive_like_the_ledger(served):
    root, c, (question, answer, recent) = served
    assert c.get("/api/messages").json()["total"] == len(msgledger.read_all_rows(root))
    assert [m["id"] for m in c.get("/api/messages", params={"agent_id": SENDER}).json()["messages"]] == [
        recent, answer, question]
    one = c.get(f"/api/messages/{answer}").json()
    assert one["message"]["text"] == "the old answer"
    assert {m["id"] for m in one["thread"]} == {question, answer}


def test_a_reply_to_an_archived_message_and_a_repeated_send_are_accepted(served):
    root, c, (question, answer, _recent) = served
    headers = {mcp.VIA_HEADER: mcp.VIA_VALUE}
    r = c.post("/api/messages", json={"agent_id": SENDER, "to": RECIPIENT, "text": "following up",
                                      "reply_to": answer}, headers=headers)
    assert r.status_code == 201, r.text
    # The archived answer was sent with a request key; sending it again with
    # the same key is the same send, not a second message.
    again = msgledger.record(root, project="alpha", from_agent=RECIPIENT, to_agent=SENDER,
                             text="the old answer", reply_to=question, return_key="request:old-key")
    assert again == (msgledger.find(root, answer), True)
    assert len([m for m in msgledger.read_all_rows(root) if m["text"] == "the old answer"]) == 1


def test_deleting_a_project_takes_its_archived_messages_too(tmp_path):
    from backend import project_admin
    from backend.db import ViewStore

    root = tmp_path / "data"
    for agent in (SENDER, RECIPIENT):
        _chat(root, agent)
    (root / "projects" / "beta").mkdir(parents=True)
    _archived_thread(root)
    gone = _row("msg_0000b001", RECIPIENT, NOW - timedelta(days=400), **RECEIVED, project="beta",
                from_agent=SENDER, text="beta's")
    with msgledger.editing(root) as rows:
        rows.append({c: gone.get(c, "") for c in msgledger._STORAGE_COLUMNS})
    msgarchive.move(root, now=NOW)
    assert "msg_0000b001" in {r["id"] for r in msgledger.archived_rows(root)}
    project_admin.delete_project_data(ViewStore(root), "beta")
    left = {r["id"]: r["project"] for r in msgledger.read_all_rows(root)}
    assert "msg_0000b001" not in left and set(left.values()) == {"alpha"}


def test_a_message_changed_in_the_ledger_after_a_cut_off_move_is_archived_as_changed(tmp_path, monkeypatch):
    """Cut off after the month was written: the message stays in both. It is
    read in the ledger before the next move; that move writes the read copy."""
    root = tmp_path / "data"
    rows = _random_ledger(6)
    _ledger(root, rows)

    class Cut(Exception):
        pass

    def no_ledger(*_a, **_k):
        raise Cut
    monkeypatch.setattr(msgledger, "_write_rows", no_ledger)
    with pytest.raises(Cut):
        msgarchive.move(root, now=NOW)
    monkeypatch.undo()
    in_both = sorted({r["id"] for r in msgledger.archived_rows(root)} & {r["id"] for r in msgledger.read_rows(root)})
    target = in_both[0]
    with msgledger.editing(root) as live:
        next(r for r in live if r["id"] == target)["read_at"] = "2026-12-06T09:59:59"
    msgarchive.move(root, now=NOW)
    archived = {r["id"]: r for r in msgledger.archived_rows(root)}
    assert archived[target]["read_at"] == "2026-12-06T09:59:59"
    assert target not in {r["id"] for r in msgledger.read_rows(root)}


def test_a_send_looks_at_the_archive_under_the_ledgers_lock(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _ledger(root, _random_ledger(7))
    msgarchive.move(root, now=NOW)
    seen: list[bool] = []
    real = msgledger.archive_months

    def months(data_root):
        with msgledger._shared.locked(msgledger.ledger_path(data_root), timeout_s=0) as held:
            seen.append(not held)
        return real(data_root)
    monkeypatch.setattr(msgledger, "archive_months", months)
    msgledger.record(root, project="alpha", from_agent="cc-aaaa0001", to_agent="cc-bbbb0002", text="x",
                     return_key="request:k")
    assert seen and all(seen), "the archive was read without the ledger's lock"


def test_the_list_and_a_thread_read_only_the_months_they_need(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _ledger(root, _random_ledger(8, n=800))
    msgarchive.move(root, now=NOW)
    assert len(msgledger.archive_paths(root)) >= 1
    opened: list[str] = []
    real = msgledger._month_rows
    monkeypatch.setattr(msgledger, "_month_rows", lambda m, ids: (opened.append(m.path.name), real(m, ids))[1])
    total, page = msgledger.listing(root, lambda *_: True, 20)
    assert total == len(msgledger.read_all_rows(root)) and len(page) == 20
    assert opened == [], "the newest twenty are all in the ledger: no month needs reading"
    everything = sorted(msgledger.read_all_rows(root), key=lambda r: (r["sent_at"], r["id"]), reverse=True)
    total, page = msgledger.listing(root, lambda *_: True, len(everything))
    assert [r["id"] for r in page] == [r["id"] for r in everything]


@pytest.mark.parametrize("limit", [1, 5, 20, 100, 10_000])
def test_the_unfiltered_list_counted_by_month_equals_the_filtered_one(tmp_path, limit):
    root = tmp_path / "data"
    _ledger(root, _random_ledger(9, n=900))
    msgarchive.move(root, now=NOW)
    assert msgledger.archive_paths(root)
    everything = sorted(msgledger.read_all_rows(root), key=lambda r: (r["sent_at"], r["id"]), reverse=True)
    assert msgledger.listing(root, None, limit) == msgledger.listing(root, lambda *_: True, limit)
    total, page = msgledger.listing(root, None, limit)
    assert total == len(everything) and [r["id"] for r in page] == [r["id"] for r in everything[:limit]]
