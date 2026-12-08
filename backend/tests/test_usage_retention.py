import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from backend import usage_retention, usageinsights
from backend.file_safety import FileSafetyError, acquire_flock, lock_path
from backend.hookshared import append_locked


def _fact(turn):
    return {"turn": turn, "at": f"2026-12-01T10:{turn:02d}:00", "appended": {"operator": turn},
            "tools": {"mcp__sample__read": 1}, "warnings": ["context"], "effort": "high"}


def test_facts_compact_atomically_and_keep_prior_totals_across_later_appends(tmp_path):
    path = tmp_path / "facts.jsonl"
    rows = [_fact(n) for n in range(1, 9)]
    lines = [json.dumps(row) + "\n" for row in rows]
    path.write_text("".join(lines), encoding="utf-8")

    def check(expected):
        saved = path.read_bytes()
        top, *tail = saved.splitlines()
        totals = json.loads(top)["rollup"]
        recent = [json.loads(raw) for raw in tail]
        n = totals["rows"]
        assert len(saved) <= 600 and 0 < n < len(expected)
        assert totals["appended"] == {"operator": sum(row["turn"] for row in expected[:n])}
        assert totals["warnings"] == {"context": n}
        assert totals["tools"] == {"MCP": n}
        assert totals["effort"] == {"high": n}
        assert (totals["first_at"], totals["last_at"]) == (expected[0]["at"], expected[n - 1]["at"])
        assert recent == expected[n:]
        usage_retention.compact_facts(path, 600)
        assert path.read_bytes() == saved

    usage_retention.compact_facts(path, 600)
    check(rows)
    new = _fact(9)
    append_locked(path, json.dumps(new) + "\n")
    usage_retention.compact_facts(path, 600)
    check([*rows, new])


def test_facts_preserve_a_busy_or_damaged_log(tmp_path):
    path = tmp_path / "facts.jsonl"
    body = (json.dumps(_fact(1)) + "\n").encode()
    path.write_bytes(body)
    with acquire_flock(lock_path(path), timeout_s=0):
        with pytest.raises(FileSafetyError):
            usage_retention.compact_facts(path, 8)
    assert path.read_bytes() == body
    path.write_bytes(body + b'{"turn":')
    with pytest.raises(ValueError):
        usage_retention.compact_facts(path, 8)
    assert path.read_bytes() == body + b'{"turn":'


def test_facts_compaction_refuses_a_change_before_publication(tmp_path, monkeypatch):
    path = tmp_path / "facts.jsonl"
    body = "".join(json.dumps(_fact(n)) + "\n" for n in range(1, 9)).encode()
    extra = (json.dumps(_fact(9)) + "\n").encode()
    path.write_bytes(body)
    write = usage_retention.atomic_write

    def append_before_replacing(dest, content, **kwargs):
        with dest.open("ab") as writer:
            writer.write(extra)
        write(dest, content, **kwargs)

    monkeypatch.setattr(usage_retention, "atomic_write", append_before_replacing)
    with pytest.raises(OSError, match="facts changed during compaction"):
        usage_retention.compact_facts(path, 600)
    assert path.read_bytes() == body + extra


def test_insights_keep_pins_recent_keys_and_historical_hidden_count(tmp_path, monkeypatch):
    now = datetime(2026, 12, 8, 12)
    root = tmp_path
    path = usageinsights._path(root)
    path.parent.mkdir()

    def item(key, age, **fields):
        return {"id": key, "at": (now - timedelta(days=age)).isoformat(), "kind": "cap", "key": key,
                "params": {"value": age}, **fields}

    pin = item("pinned", 200, pinned=True)
    recent = item("recent", 3, hidden_at=now.isoformat())
    future_kind = {**item("new-kind", 200), "kind": "new-kind", "hidden_at": now.isoformat()}
    doc = {"day": now.date().isoformat(), "items": [pin, recent, future_kind, item("old", 91),
                                                      item("old-hidden", 100, hidden_at=now.isoformat())]}
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(usageinsights, "_late_cap_analysis", lambda *args: None)

    usageinsights.prune(root, days=90, ref=now)

    saved = path.read_bytes()
    assert json.loads(saved) == {"day": doc["day"], "items": [pin, recent, future_kind],
                                 "retired_count": 2, "retired_hidden": 1}
    assert usageinsights.feed(SimpleNamespace(data_root=root), now) == {"items": [pin], "hidden": 3}
    usageinsights.prune(root, days=90, ref=now)
    assert path.read_bytes() == saved


@pytest.mark.parametrize("unexpected", [
    {"items": ["unrecognized", {"id": "old", "at": "2020-01-01T00:00:00", "kind": "cap"}]},
    {"retired_count": "legacy"},
    {"retired_hidden": 2, "retired_count": 1},
])
def test_insights_keep_an_unreadable_feed_byte_for_byte(tmp_path, unexpected):
    path = usageinsights._path(tmp_path)
    path.parent.mkdir()
    doc = {"items": [{"id": "old", "at": "2020-01-01T00:00:00", "kind": "cap"}], **unexpected}
    saved = json.dumps(doc, indent=2).encode()
    path.write_bytes(saved)

    with pytest.raises(usageinsights.Unreadable):
        usageinsights.prune(tmp_path, days=90, ref=datetime(2026, 12, 8, 12))

    assert path.read_bytes() == saved
