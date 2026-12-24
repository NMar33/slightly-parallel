"""Derived sessions (time axis from turn logs) + generic lifecycle updates."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.db import ViewStore
from backend.server import create_app
from backend.sessions import group_sessions, parse_turns

# The snapshot's hours cover the last 30 days, so the turns are stamped from
# today: a session of two turns ten minutes apart, then a third turn after
# a gap. Hard-coded August dates made this test fail from mid-September on.
from datetime import datetime, timedelta

_T0 = (datetime.now() - timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
_STAMP = lambda minutes: (_T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S")

CHAT = f"""# Chat log — agent-x-2608-14
*Started {_STAMP(0)}.*

---

## Turn 1 · {_STAMP(0)}
**User**: Kick off the migration
**Agent**: Plan the schema change

## Turn 2 · {_STAMP(10)}
**User**: Looks good
**Agent**: Apply and run the tests

## Turn 3 · {_STAMP(240)}
**User**: New topic after lunch
**Agent**: Start the frontend work
"""


@pytest.fixture()
def data_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    agent_dir = root / "projects" / "alpha" / "chats" / "agent-x-2608-14"
    agent_dir.mkdir(parents=True)
    (agent_dir / "chat.md").write_text(CHAT, encoding="utf-8")
    (agent_dir / "meta.json").write_text(
        json.dumps(
            {
                "agent_id": "agent-x-2608-14",
                "agent_name": "agent-x",
                "project": "alpha",
                "message_count": 3,
                "l1_headline": "",
            }
        ),
        encoding="utf-8",
    )
    (root / "goals.csv").write_text(
        "id,created_date,project,agent_id,goal_text,parent_goal_id,related,"
        "time_est,confidence_pct,success_comment,status,children_n,"
        "retro_outcome,md_ref,sprint_id\n"
        "g_x,2608-14,alpha,agent-x-2608-14,Ship it,,,,80,,active,0,unknown,,\n",
        encoding="utf-8",
    )
    (root / "sprints.csv").write_text(
        "id,created_date,started_date,ended_date,name,theme,projects,"
        "time_budget_h,status,confidence_pct,goals_declared_n,"
        "goals_shipped_n,md_ref\n"
        "sp_x,2608-14,2608-14,,Sprint X,Focus,alpha,10,active,80,1,0,\n",
        encoding="utf-8",
    )
    return root


def test_turn_parsing_and_gap_grouping() -> None:
    turns = parse_turns_from_text()
    assert [t.number for t in turns] == [1, 2, 3]
    sessions = group_sessions("alpha", "agent-x", turns, 30, total_lines=20)
    # 9:00+9:10 in one block; 13:00 (230-min gap) starts a new one.
    assert len(sessions) == 2
    assert sessions[0].turns_n == 2
    assert sessions[0].duration_min == 10
    assert sessions[1].turns_n == 1
    assert sessions[1].duration_min == 1  # single turn floors at 1


@pytest.mark.parametrize("order", [None, 0, 2**63, 1764460800000000000])
def test_session_provenance_follows_the_order_marker_line(tmp_path: Path, order: int | None) -> None:
    from backend.hookshared import turn_session_marker

    chat = tmp_path / "chat.md"
    marker = f"<!-- sp-easy-order={order} -->\n" if order is not None else ""
    chat.write_text(f"## Turn 1 · 2026-11-30T10:00:00\n{marker}{turn_session_marker('sess-1')}"
                    "**User**: hi\n**Agent**: ok\n", encoding="utf-8")
    (turn,) = parse_turns(chat)
    assert turn.session_ref == "sess-1"
    assert turn.easy_order == (order if order is not None and 0 < order < 2**63 else 0)
    assert (turn.user_summary, turn.agent_summary) == ("hi", "ok")


def parse_turns_from_text():
    import tempfile

    # newline="\n": the hook writes "\n" and nothing else; Windows would write "\r\n" here.
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8", newline="\n") as fh:
        fh.write(CHAT)
        path = Path(fh.name)
    try:
        return parse_turns(path)
    finally:
        path.unlink()


def test_sessions_api_and_snapshot_hours(data_root: Path) -> None:
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        body = client.get("/api/sessions").json()
        assert body["total"] == 2
        newest = body["sessions"][0]
        assert newest["turns_n"] == 1

        detail = client.get(
            f"/api/sessions/{body['sessions'][1]['id']}"
        ).json()
        assert detail["metadata"]["turns_n"] == 2
        assert len(detail["l3"]) == 2
        assert "Turn 1" in detail["l4"]
        assert "Turn 3" not in detail["l4"]

        # Snapshot time math now comes from derived sessions (11 real min).
        snap = client.get("/api/snapshot").json()
        assert snap["projects"][0]["est_hours_30d"] == round(11 / 60.0, 1)
        assert any(
            r["activity_type"] == "session" for r in snap["recent_activity"]
        )


def test_goal_lifecycle_update(data_root: Path) -> None:
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        r = client.post(
            "/api/goals/g_x/update",
            json={"status": "done", "retro_outcome": "hit",
                  "goal_text": "IGNORED — not mutable"},
        )
        assert r.status_code == 200
        meta = r.json()["metadata"]
        assert meta["status"] == "done"
        assert meta["retro_outcome"] == "hit"
        assert meta["goal_text"] == "Ship it"  # immutable field untouched


def test_sprint_end_update(data_root: Path) -> None:
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        r = client.post(
            "/api/sprints/sp_x/update",
            json={"status": "ended", "ended_date": "2608-15",
                  "goals_shipped_n": 1, "l2": "Retro: shipped the goal."},
        )
        assert r.status_code == 200
        meta = r.json()["metadata"]
        assert meta["status"] == "ended"
        assert meta["ended_date"] == "2608-15"
        assert meta["goals_shipped_n"] == 1
        assert r.json()["l2"].startswith("Retro:")


def test_update_unknown_id_404(data_root: Path) -> None:
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        assert (
            client.post("/api/goals/g_nope/update", json={"status": "done"})
            .status_code
            == 404
        )


def test_append_only_entities_have_no_update_route(data_root: Path) -> None:
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        # scans/standups/decisions are append-only records by design.
        # (404 without a frontend build; 405 when the GET-only SPA fallback
        # route matches the path.)
        assert (
            client.post("/api/standups/st_x/update", json={"l1": "x"})
            .status_code
            in (404, 405)
        )


def test_list_with_l2_attaches_summaries(data_root: Path) -> None:
    """?with_l2=1 inlines each row's summary — one request instead of N."""
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        created = client.post(
            "/api/tasks",
            json={
                "created_date": "2608-14", "created_time": "10:00",
                "project": "alpha", "agent_id": "operator",
                "title": "Wire the exporter", "status": "todo",
                "description": "Needs the CSV writer done first.",
            },
        )
        assert created.status_code == 201

        plain = client.get("/api/tasks?project=alpha").json()["tasks"]
        assert "description" not in plain[0]

        withl2 = client.get("/api/tasks?project=alpha&with_l2=1").json()["tasks"]
        assert withl2[0]["description"] == "Needs the CSV writer done first."


def test_task_impact_and_effort_round_trip(data_root: Path) -> None:
    """Impact × effort are stored on create, mutable on update, and logged."""
    app = create_app(data_root=data_root, watch=False)
    with TestClient(app) as client:
        created = client.post(
            "/api/tasks",
            json={
                "created_date": "2608-19", "created_time": "10:00",
                "project": "alpha", "agent_id": "operator",
                "title": "Quick win", "status": "todo",
                "priority": "med", "impact": "high", "effort": "S",
            },
        )
        assert created.status_code == 201
        tid = created.json()["metadata"]["id"]
        row = client.get("/api/tasks?project=alpha").json()["tasks"][0]
        assert (row["impact"], row["effort"]) == ("high", "S")

        upd = client.post(f"/api/tasks/{tid}/update", json={"effort": "L", "actor": "operator"})
        assert upd.status_code == 200
        row = client.get("/api/tasks?project=alpha").json()["tasks"][0]
        assert (row["impact"], row["effort"]) == ("high", "L")
        events = client.get(f"/api/tasks/{tid}/events").json()
        assert any(e.get("field") == "effort" for e in events.get("events", events if isinstance(events, list) else []))


def test_a_chat_says_everything_it_made_and_what_marked_it(client: TestClient) -> None:
    """`produced` listed eight kinds of the fourteen an agent can write, so a
    chat that posted a standup, a skill or an artifact showed
    nothing. `marks` is the other direction: the saved prompt a chat was sent
    from, and the messages kept out of it."""
    from backend import produced

    labels = {label for _, label in produced.VIEWS}
    assert {"standups", "skills", "artifacts", "scans", "decisions"} <= labels

    rows = client.get("/api/sessions?limit=200").json()["sessions"]
    assert rows and all("produced" in r and "marks" in r for r in rows)

    store = client.app.state.store
    assert produced.marks(store) is produced.marks(store)      # read once per version


def test_a_headline_keeps_pasted_text_and_drops_its_tags() -> None:
    from backend import sessions
    got = sessions._clip('<pasted_content id="fb4b">tk_e0001014 · Правка</pasted_content id="fb4b"> и вопрос')
    assert got == "tk_e0001014 · Правка и вопрос"


def _long_chat(folder: Path, days: int = 35) -> Path:
    """Two sessions a day, three turns each, and its turn times."""
    from datetime import datetime, timedelta

    folder.mkdir(parents=True)
    lines, times, n = ["# Chat log — cc-long\n"], [], 0
    for day in range(days):
        for hour in (9, 15):
            for step in range(3):
                n += 1
                at = datetime(2026, 9, 1, hour, 5 * step) + timedelta(days=day)
                tag = {4: "#done ", 11: "#prompt ", 20: "#important ", 29: "#now "}.get(n, "")
                lines.append(f"\n## Turn {n} · {at.isoformat()}\n**User**: {tag}ask {n} about tk_{n:08x}\n**Agent**: said {n}\n")
                times.append({"turn": n, "start": at.isoformat(), "end": (at + timedelta(minutes=2)).isoformat(), "active_sec": 90,
                              "helper_sec": 0, "busy": [[at.isoformat(), (at + timedelta(minutes=2)).isoformat()]], "source": "hook"})
    chat = folder / "chat.md"
    chat.write_text("".join(lines), encoding="utf-8")
    (folder / "turns.jsonl").write_text("".join(json.dumps(t) + "\n" for t in times), encoding="utf-8")
    return chat


def _say(chat: Path, at: str, text: str = "one more") -> None:
    n = chat.read_text(encoding="utf-8").count("\n## Turn ") + 1
    with open(chat, "a", encoding="utf-8") as f:
        f.write(f"\n## Turn {n} · {at}\n**User**: {text}\n**Agent**: said it\n")


def test_a_new_turn_makes_one_session_and_not_the_chats_past_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import sessions

    chat = _long_chat(tmp_path / "projects" / "alpha" / "chats" / "cc-long")
    (chat.parent / "meta.json").write_text(json.dumps({"agent_id": "cc-long", "project": "alpha"}), encoding="utf-8")
    store = ViewStore(tmp_path)
    made: list[str] = []
    close = sessions._close
    monkeypatch.setattr(sessions, "_close", lambda *a: made.append(a[1]) or close(*a))
    _say(chat, "2026-10-05T15:20:00")                 # the last session goes on
    store.rebuild()
    assert len(made) == 1
    _say(chat, "2026-10-05T21:00:00")                 # a new one begins, and the last one's end line is known
    store.rebuild()
    assert len(made) == 3
    assert store.query("SELECT count(*) AS n FROM sessions")[0]["n"] == 71


@pytest.mark.parametrize("change", ["new turn", "new session", "answer rewritten", "answer comes later", "line inserted above",
                                    "turn removed", "times written", "quotes", "gap", "agent renamed"])
def test_sessions_kept_from_the_last_read_equal_a_full_one(tmp_path: Path, change: str) -> None:
    from backend.sessions import derive_sessions

    chat = _long_chat(tmp_path / "cc-long", days=4)
    text, name, gap = chat.read_text(encoding="utf-8"), "cc-long", 30
    built: dict = {}
    derive_sessions([("alpha", name, chat)], gap, built)
    if change == "new turn":
        _say(chat, "2026-09-04T15:20:00", "#done tk_0000000a")
    elif change == "new session":
        _say(chat, "2026-09-04T22:00:00")
    elif change == "answer rewritten":
        chat.write_text(text.replace("said 5\n", "said tk_00000005 again\n"), encoding="utf-8")
    elif change == "answer comes later":              # a #now is judged by whether a later turn was answered
        chat.write_text(text.split("\n## Turn 21 ")[0].replace("said 20\n", "\n"), encoding="utf-8")
        derive_sessions([("alpha", name, chat)], gap, built)
        chat.write_text(text, encoding="utf-8")
    elif change == "line inserted above":
        chat.write_text(text.replace("said 2\n", "said 2\nand more\n"), encoding="utf-8")
    elif change == "turn removed":
        chat.write_text(text.replace("## Turn 8 ", "## Tarn 8 "), encoding="utf-8")
    elif change == "times written":
        times = chat.parent / "turns.jsonl"
        times.write_text(times.read_text(encoding="utf-8").replace('"active_sec": 90', '"active_sec": 45', 2), encoding="utf-8")
    elif change == "quotes":
        (chat.parent / "quote-spans.jsonl").write_text(json.dumps({"turn": 4, "spans": [[0, 5]]}) + "\n", encoding="utf-8")
    elif change == "gap":
        gap = 3
    else:
        name = "cc-other"
    assert derive_sessions([("alpha", name, chat)], gap, built) == derive_sessions([("alpha", name, chat)], gap)
