from datetime import date

from backend import termlib


def test_compaction_preserves_daily_minutes_keys_and_last_input(tmp_path):
    from backend import typing_retention

    path = termlib.folder(tmp_path) / termlib.TYPING
    path.write_text(
        "at,terminal,project,agent_id,keys\n"
        "2025-01-10T23:59:11,t1,a,c1,2\n"
        "2025-01-10T23:59:12,t2,a,c2,4\n"
        "2025-01-10T23:59:50,t1,a,c1,3\n"
        "2025-01-11T00:00:01,t1,b,c1,5\n", encoding="utf-8")
    days = ["2025-01-10", "2025-01-11"]
    before = [termlib.typing_minutes(tmp_path, day) for day in days]
    typing_retention.compact(path, high=1, target=1, months=14, today=date(2026, 2, 28))
    assert [termlib.typing_minutes(tmp_path, day) for day in days] == before == [{"a": 1}, {"b": 1}]
    rows = path.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 4
    assert "2025-01-10T23:59:50,t1,a,c1,5" in rows


def test_only_unprotected_minutes_are_removed_when_compaction_exceeds_the_target(tmp_path):
    from backend import typing_retention

    path = termlib.folder(tmp_path) / termlib.TYPING
    first = b"2024-12-27T12:34:56,t1,a,c1,3\n"
    last = b"2024-12-28T00:00:00,t1,a,c1,1\n"
    path.write_bytes(typing_retention.HEADER + first + last)
    typing_retention.compact(path, high=1, target=1, months=14, today=date(2026, 2, 28))
    assert path.read_bytes() == typing_retention.HEADER + last


def test_a_report_appended_during_compaction_survives(tmp_path, monkeypatch):
    from backend import typing_retention

    path = termlib.folder(tmp_path) / termlib.TYPING
    line = b"2025-01-10T00:00:00,t1,a,c1,3\n"
    path.write_bytes(typing_retention.HEADER + line + line)
    reports = typing_retention._reports

    def append_after_snapshot(stream, size):
        yield from reports(stream, size)
        termlib.note_typing(tmp_path, {"id": "t2", "project": "b", "agent_id": "c2"}, 9)

    monkeypatch.setattr(typing_retention, "_reports", append_after_snapshot)
    typing_retention.compact(path, high=1, target=1000, months=14, today=date(2026, 2, 28))
    assert path.read_bytes().endswith(b",t2,b,c2,9\n")


def test_partial_tail_is_kept_separately_and_later_reports_survive(tmp_path):
    from backend import typing_retention

    path = termlib.folder(tmp_path) / termlib.TYPING
    tail = b"2025-01-03T11:10:02,t1,a,broken"
    path.write_bytes(typing_retention.HEADER + tail)
    for terminal in ("t2", "t3"):
        termlib.note_typing(tmp_path, {"id": terminal, "project": "a"}, 2)
        typing_retention.compact(path, high=1, target=1000, months=14, today=date(2026, 2, 28))
    assert [p.read_bytes() for p in (path.parent / "typing-recovery").iterdir()] == [tail]
    lines = path.read_bytes().splitlines()
    assert len(lines) == 3 and all(any(t in line for line in lines) for t in (b",t2,", b",t3,"))
