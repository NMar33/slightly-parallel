"""The feed of insights (usageinsights.py): one ordinary message a day, a
message for a window that ran out, pins, hiding, clearing."""

from __future__ import annotations

import multiprocessing
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from backend import file_safety, hookshared, usageinsights

from .test_every_get_answers import _changed, _files

A: dict[str, Any] = {
    "mix": {"total_pct": 400.0, "parts": [{"key": "over_500k", "pct": 160.0}, {"key": "helpers", "pct": 50.0}]},
    "prices": [
        {"key": "message", "model": "claude-fable-5-1", "each_pct": 4.0, "times": 42, "total_pct": 166.0},
        {"key": "message", "model": "claude-opus-5-5", "each_pct": 0.36, "times": 420, "total_pct": 150.0},
        {"key": "resume", "each_pct": 3.9, "times": 16, "total_pct": 63.0},
        {"key": "helper", "each_pct": 1.2, "times": 44, "total_pct": 50.0},
        {"key": "reply_over_500k", "each_pct": 0.2, "times": 820, "total_pct": 160.0},
        {"key": "reply_under_100k", "each_pct": 0.03, "times": 184, "total_pct": 6.0},
    ],
    "resumes": {"avg_context": 450_000},
    "chats": [{"agent_id": "cc-1", "title": "a chat", "pct": 169.0}],
    "history": [{"start": "2026-11-09T08:00:00", "resets_at": "2026-11-09T13:00:00", "capped": True, "model": "claude-fable-5-1"},
                {"start": "2026-11-01T08:00:00", "resets_at": "2026-11-01T13:00:00", "capped": True, "model": "claude-opus-5-5"}],
}


def test_a_day_brings_the_window_that_ran_out_and_one_ordinary_message() -> None:
    doc: dict[str, Any] = {"items": [], "day": ""}
    ref = datetime(2026, 11, 10, 9, 0)
    added = usageinsights.write_day(doc, A, ref)
    assert [(i["kind"], i["key"]) for i in added] == [("cap", "2026-11-09T13:00:00"), ("chat", "")]
    assert added[1]["params"]["share"] == 42                       # 169 of 400
    # The next days: the next kinds by weight, never one shown in the last seven days, the cap only once.
    kinds = [[i["kind"] for i in usageinsights.write_day(doc, A, ref + timedelta(days=d))] for d in (1, 2, 3, 4)]
    assert kinds == [["model"], ["context"], ["resume"], ["helpers"]]
    assert [i["kind"] for i in usageinsights.write_day(doc, A, ref + timedelta(days=5))] == ["cheap"]
    assert usageinsights.write_day(doc, A, ref + timedelta(days=6)) == []
    assert [i["kind"] for i in usageinsights.write_day(doc, A, ref + timedelta(days=8))] == ["chat"]


class _Store:
    def __init__(self, root):
        self.data_root = root


def test_pin_hide_and_clear_keep_the_pinned(tmp_path, monkeypatch) -> None:
    store = _Store(tmp_path)
    monkeypatch.setattr(usageinsights.usagelib, "summary", lambda *a, **k: {"analysis": A})
    first = usageinsights.feed(store, datetime(2026, 11, 10, 9, 0))["items"]
    assert [i["kind"] for i in first] == ["cap", "chat"]
    usageinsights.feed(store, datetime(2026, 11, 11, 9, 0))
    items = usageinsights.feed(store, datetime(2026, 11, 11, 10, 0))["items"]
    assert [i["kind"] for i in items] == ["model", "cap", "chat"]   # newest first
    usageinsights.change(store, items[2]["id"], pinned=True)
    got = usageinsights.feed(store, datetime(2026, 11, 11, 10, 0))
    assert [i["kind"] for i in got["items"]] == ["chat", "model", "cap"]   # pinned on top
    usageinsights.change(store, got["items"][1]["id"], hide=True)
    assert usageinsights.clear(store) == 1
    got = usageinsights.feed(store, datetime(2026, 11, 11, 10, 0))
    assert [i["kind"] for i in got["items"]] == ["chat"] and got["hidden"] == 2


def test_a_cap_after_the_first_read_appears_and_counts_toward_the_daily_limit(client, monkeypatch) -> None:
    root = Path(client.app.state.store.data_root)
    url = "/api/usage/insights"
    ref = datetime(2026, 11, 10, 9)
    monkeypatch.setattr(usageinsights.usagelib, "now", lambda: ref)

    def reading(used: float, reset_hour: int) -> str:
        reset = ref.replace(hour=reset_hour).isoformat()
        assert hookshared.limits_append(root, {
            "at": ref.isoformat(), "tool": "claude-code", "account": "test",
            "five_hour": {"used": used, "resets_at": reset},
        }, now=ref.timestamp())
        return reset

    first_reset = reading(45, 13)
    assert client.get(url).json()["items"] == []

    summaries = 0
    summarize = usageinsights.usagelib.summary

    def with_ordinary_candidates(*args, **kwargs):
        nonlocal summaries
        summaries += 1
        analysis = summarize(*args, **kwargs)["analysis"]
        return {"analysis": {**A, "history": analysis["history"]}}

    monkeypatch.setattr(usageinsights.usagelib, "summary", with_ordinary_candidates)
    assert client.get(url).json()["items"] == [] and summaries == 0

    store = client.app.state.store
    agent = next(a for a in store.agents() if a["agent_id"] == "alpha-lead-2608-01")
    folder = usageinsights.usagelib.chat_folder(agent)
    assert folder is not None
    assert hookshared.usage_append(folder / "usage.jsonl", [{
        "id": "cap-reply", "turn": 42, "tool": "claude-code", "model": "claude-fable-5-1",
        "at": ref.replace(minute=50).isoformat(), "new": 100, "output": 100,
    }])
    (root / ".usage" / "units.json").write_bytes(b'{"days":30,"models":{},"fallback":7}')
    ref = ref.replace(hour=10)
    reading(99, 13)
    before = _files(root)
    first = client.get(url).json()["items"]
    assert _changed(before, _files(root), {".usage/insights.json": "late cap"}) == []
    assert [(item["kind"], item["key"], item["params"]["fable"]) for item in first] == [
        ("cap", first_reset, True),
    ]
    assert client.get(url).json()["items"] == first and summaries == 0
    assert client.post(f"{url}/{first[0]['id']}/hide", json={}).status_code == 200

    ref = ref.replace(hour=15)
    second_reset = reading(99, 18)
    second = client.get(url).json()
    assert [item["key"] for item in second["items"]] == [second_reset]
    assert second["hidden"] == 1

    ref = ref.replace(hour=20)
    third_reset = reading(99, 23)
    assert client.get(url).json() == second  # a hidden cap still used one slot
    assert summaries == 0

    ref = ref.replace(hour=9) + timedelta(days=1)
    assert [(item["kind"], item["key"]) for item in client.get(url).json()["items"]] == [
        ("cap", third_reset), ("chat", ""), ("cap", second_reset),
    ]


def test_a_corrupt_feed_is_never_written_over(tmp_path, monkeypatch) -> None:
    import pytest
    store = _Store(tmp_path)
    monkeypatch.setattr(usageinsights.usagelib, "summary", lambda *a, **k: {"analysis": A})
    path = tmp_path / ".usage" / "insights.json"
    path.parent.mkdir(parents=True)
    broken = '{"items": [{"id": "in_1", "pinned": true'
    path.write_text(broken, encoding="utf-8")
    assert usageinsights.feed(store, datetime(2026, 11, 10, 9, 0)) == {"items": [], "hidden": 0}
    with pytest.raises(usageinsights.Unreadable):
        usageinsights.change(store, "in_1", pinned=False)
    with pytest.raises(usageinsights.Unreadable):
        usageinsights.clear(store)
    assert path.read_text(encoding="utf-8") == broken
    assert [p.name for p in path.parent.iterdir() if p.name != "insights.json.lock"] == ["insights.json"]


def test_a_hand_edited_item_without_kind_or_at_is_read(tmp_path, monkeypatch) -> None:
    import json
    store = _Store(tmp_path)
    monkeypatch.setattr(usageinsights.usagelib, "summary", lambda *a, **k: {"analysis": A})
    path = tmp_path / ".usage" / "insights.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"day": "", "items": [{"id": "in_x", "pinned": True}, "junk"]}), encoding="utf-8")
    got = usageinsights.feed(store, datetime(2026, 11, 10, 9, 0))
    assert got["items"][0]["id"] == "in_x" and {i.get("kind") for i in got["items"][1:]} == {"cap", "chat"}


def test_the_routes_answer_409_for_a_corrupt_feed(client) -> None:
    from pathlib import Path
    root = Path(client.app.state.store.data_root)
    (root / ".usage").mkdir(parents=True, exist_ok=True)
    (root / ".usage" / "insights.json").write_text("[", encoding="utf-8")
    r = client.post("/api/usage/insights/clear", json={})
    assert r.status_code == 409 and "cannot be read" in r.json()["detail"]
    assert client.get("/api/usage/insights").json() == {"items": [], "hidden": 0}


# ---------------------------------------------------------- a step that fails
# The day's messages are three steps: the analysis, the new messages, the
# write. Each is stopped in turn; what already worked (the pins, the
# messages of earlier days) must still be there and still be shown
# (the test suite case 6).

def _feed_with_a_pin(tmp_path, monkeypatch):
    store = _Store(tmp_path)
    monkeypatch.setattr(usageinsights.usagelib, "summary", lambda *a, **k: {"analysis": A})
    items = usageinsights.feed(store, datetime(2026, 11, 10, 9, 0))["items"]
    usageinsights.change(store, items[0]["id"], pinned=True)
    path = tmp_path / ".usage" / "insights.json"
    return store, path, path.read_bytes(), items[0]["id"]


def _hold_insights_sidecar(path, ready, release):
    with file_safety.acquire_flock(path):
        ready.set()
        assert release.wait(timeout=30)


@contextmanager
def _other_process_holds(path):
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    holder = ctx.Process(target=_hold_insights_sidecar, args=(file_safety.lock_path(path), ready, release))
    holder.start()
    try:
        assert ready.wait(timeout=15), "the other process did not acquire the sidecar"
        yield release
    finally:
        release.set()
        holder.join(timeout=5)
        if holder.is_alive():
            holder.terminate()
            holder.join(timeout=5)
        assert holder.exitcode == 0


def test_a_busy_insights_get_shows_the_saved_feed_without_generating(client, data_root, monkeypatch) -> None:
    _store, path, before, pinned = _feed_with_a_pin(data_root, monkeypatch)
    monkeypatch.setattr(usageinsights, "LOCK_TIMEOUT_S", 0.025, raising=False)
    monkeypatch.setattr(usageinsights.usagelib, "now", lambda: datetime(2026, 11, 11, 9))
    calls = 0

    def summary(*args, **kwargs):
        nonlocal calls
        calls += 1
        return {"analysis": A}

    monkeypatch.setattr(usageinsights.usagelib, "summary", summary)
    with _other_process_holds(path):
        busy = client.get("/api/usage/insights")
        assert busy.status_code == 200 and busy.json()["items"][0]["id"] == pinned
        assert path.read_bytes() == before and calls == 0
    recovered = client.get("/api/usage/insights")
    assert recovered.status_code == 200 and calls == 1
    assert len(recovered.json()["items"]) > len(busy.json()["items"])


def test_an_insights_write_waits_for_the_other_process(client, data_root, monkeypatch) -> None:
    from backend import hookshared

    _store, path, before, pinned = _feed_with_a_pin(data_root, monkeypatch)
    contended = threading.Event()
    try_lock = hookshared.try_lock

    def watched(fh):
        held = try_lock(fh)
        if not held:
            contended.set()
        return held

    monkeypatch.setattr(hookshared, "try_lock", watched)
    url = f"/api/usage/insights/{pinned}/pin"
    with ThreadPoolExecutor(max_workers=1) as pool, _other_process_holds(path) as release:
        pending = pool.submit(client.post, url, json={"pinned": False})
        assert contended.wait(timeout=5)
        assert not pending.done() and path.read_bytes() == before
        release.set()
        assert pending.result(timeout=10).json()["item"]["pinned"] is False
    assert path.read_bytes() != before


@pytest.mark.parametrize("operation", ["pin", "hide", "clear"])
def test_a_busy_insights_write_is_refused_without_changing_the_feed(client, data_root, monkeypatch, operation) -> None:
    _store, path, before, pinned = _feed_with_a_pin(data_root, monkeypatch)
    monkeypatch.setattr(usageinsights, "LOCK_TIMEOUT_S", 0.025, raising=False)
    suffix = operation if operation == "clear" else f"{pinned}/{operation}"
    url = f"/api/usage/insights/{suffix}"
    with _other_process_holds(path):
        response = client.post(url, json={"pinned": False})
        assert response.status_code == 409 and "busy" in response.json()["detail"]
        assert path.read_bytes() == before
    assert client.post(url, json={"pinned": False}).status_code == 200
    assert path.read_bytes() != before


def _boom(*a, **k):
    raise RuntimeError("stopped here")


def test_a_failed_analysis_keeps_and_shows_the_feed(tmp_path, monkeypatch) -> None:
    store, path, before, pinned = _feed_with_a_pin(tmp_path, monkeypatch)
    monkeypatch.setattr(usageinsights.usagelib, "summary", _boom)
    got = usageinsights.feed(store, datetime(2026, 11, 11, 9, 0))
    assert path.read_bytes() == before
    assert got["items"][0]["id"] == pinned and got["items"][0]["pinned"]


def test_a_failed_new_message_keeps_and_shows_the_feed(tmp_path, monkeypatch) -> None:
    store, path, before, pinned = _feed_with_a_pin(tmp_path, monkeypatch)
    monkeypatch.setattr(usageinsights, "write_day", _boom)
    got = usageinsights.feed(store, datetime(2026, 11, 11, 9, 0))
    assert path.read_bytes() == before
    assert [i["id"] for i in got["items"]][0] == pinned


def test_a_failed_write_keeps_the_file_and_shows_the_feed(tmp_path, monkeypatch) -> None:
    store, path, before, pinned = _feed_with_a_pin(tmp_path, monkeypatch)

    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(usageinsights.file_safety, "atomic_write", full)
    got = usageinsights.feed(store, datetime(2026, 11, 11, 9, 0))
    assert path.read_bytes() == before
    assert got["items"][0]["id"] == pinned
    # The next read, with the disk back, writes the day it could not.
    monkeypatch.undo()
    monkeypatch.setattr(usageinsights.usagelib, "summary", lambda *a, **k: {"analysis": A})
    again = usageinsights.feed(store, datetime(2026, 11, 11, 9, 5))
    assert len(again["items"]) > len(got["items"])
