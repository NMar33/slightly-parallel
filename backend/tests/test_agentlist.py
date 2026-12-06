"""The terminal window's «Agents» page reads (agentlist.py, tk_9eaeace2)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import agentlist
from backend.server import create_app


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _chat(turns: list[tuple[datetime, str, str]], aid: str) -> str:
    body = [f"# Chat log — {aid}\n*Started. Verbatim captured turns.*\n\n---\n"]
    for i, (at, user, said) in enumerate(turns, start=1):
        body.append(f"\n## Turn {i} · {at.strftime('%Y-%m-%dT%H:%M:%S')}\n**User**: {user}\n**Agent**: {said}\n")
    return "".join(body)


def _agent(root: Path, aid: str, turns: list[tuple[datetime, str, str]] | None = None, **meta: object) -> None:
    folder = root / "projects" / "alpha" / "chats" / aid
    _write(folder / "meta.json", json.dumps({
        "agent_id": aid, "agent_name": aid, "project": "alpha",
        "created_date": "2611-20", "last_active": "2026-11-20T12:00:00",
        "message_count": 3, "tool": "claude-code", "cwd": "/work/alpha",
        "session_ref": f"ref-{aid}", **meta,
    }))
    _write(folder / "chat.md", _chat(turns or [], aid))


NOW = datetime.now().replace(microsecond=0)


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture()
def client(root: Path):
    day = timedelta(days=1)
    _agent(root, "cc-one", [(NOW - 20 * day, "old", "x"), (NOW - 2 * day, "two days ago", "ok"), (NOW - timedelta(hours=1), "now", "ok")],
           agent_name="hbr-2611-18", terminal="t1")
    _agent(root, "cc-help", [(NOW - timedelta(hours=1), "helper", "x")], helper=True)
    # Codex: the hook left `terminal` empty (tk_73f06544); its session_ref still resumes it.
    _agent(root, "cx-old", [(NOW - 3 * day, "codex turn", "y")], tool="codex", terminal="", chat_title="Old codex chat")
    _agent(root, "cc-noref", session_ref="")
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        yield c


def _tree(root: Path) -> dict[Path, tuple[bytes, int]]:
    return {p.relative_to(root): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


def test_every_chat_of_the_project_with_its_turn_times(client: TestClient, root: Path) -> None:
    before = _tree(root)
    r = client.get("/api/terminal/project-agents?project=alpha")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["days"] == agentlist.TIMES_DAYS
    rows = {a["agent_id"]: a for a in body["agents"]}
    # Helpers are left out; a chat without a session ref is listed but not resumable.
    assert set(rows) == {"cc-one", "cx-old", "cc-noref"}
    one = rows["cc-one"]
    assert one["name"] == "hbr-2611-18" and one["tool"] == "claude-code" and one["resumable"] is True
    # The 20-day-old turn is outside the window; the other two are in it, oldest first.
    assert len(one["times"]) == 2 and one["times"] == sorted(one["times"])
    assert one["turns_7d"] == 2
    assert one["last_active"] == pytest.approx((NOW - timedelta(hours=1)).timestamp())
    cx = rows["cx-old"]
    assert cx["tool"] == "codex" and cx["resumable"] is True and cx["name"] == "Old codex chat"
    assert rows["cc-noref"]["resumable"] is False
    # Newest first.
    assert [a["agent_id"] for a in body["agents"]][0] == "cc-one"
    assert _tree(root) == before


def test_the_preview_reads_the_first_and_last_messages(client: TestClient, root: Path) -> None:
    r = client.get("/api/terminal/project-agents/cc-one/preview")
    assert r.status_code == 200, r.text
    p = r.json()
    assert [(m["role"], m["text"]) for m in p["first"]] == [("user", "old"), ("agent", "x"), ("user", "two days ago")]
    assert [(m["role"], m["text"]) for m in p["last"]] == [("agent", "ok"), ("user", "now"), ("agent", "ok")]
    assert p["more"] is False
    assert client.get("/api/terminal/project-agents/cc-nobody/preview").status_code == 404


@pytest.mark.parametrize("path", ["/api/terminal/project-agents?project=alpha", "/api/terminal/project-agents/cc-one/preview"])
def test_only_the_operators_pages_read_them(client: TestClient, path: str) -> None:
    plain = TestClient(client.app, base_url="http://127.0.0.1:8123")
    plain.cookies.clear()
    r = plain.get(path)
    assert r.status_code == 403
    assert "hbr-2611-18" not in r.text and "two days ago" not in r.text
    foreign = client.get(path, headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert foreign.status_code == 403


class _Reads:
    """Every read the preview makes: (offset, size)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.spans: list[tuple[int, int]] = []
        real = agentlist._read_at

        def read(p: Path, o: int, n: int) -> bytes:
            self.spans.append((o, n))
            return real(p, o, n)
        monkeypatch.setattr(agentlist, "_read_at", read)

    def check(self) -> None:
        """At most 2 × PREVIEW_MAX_BYTES in all, and no byte read twice."""
        assert sum(n for _, n in self.spans) <= 2 * agentlist.PREVIEW_MAX_BYTES
        spans = sorted((o, o + n) for o, n in self.spans if n)
        assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), spans


def _tiny(path: Path, n: int, *, ping_from: int | None = None, start: str = "# Chat\n") -> None:
    from backend.pingstate import HEADER_SUFFIX
    with open(path, "w", encoding="utf-8") as f:
        f.write(start)
        for i in range(1, n + 1):
            suffix = HEADER_SUFFIX if ping_from is not None and i >= ping_from else ""
            f.write(f"\n## Turn {i} · 2026-11-01T10:00:00{suffix}\n**User**: u{i}\n**Agent**: a{i}\n")


def test_a_huge_chat_is_read_at_its_ends_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    filler = "lorem ipsum dolor sit amet " * 40
    turns = [(datetime(2026, 11, 1) + timedelta(minutes=i), f"prompt {i} {filler}", f"answer {i} {filler}") for i in range(30_000)]
    path = tmp_path / "chat.md"
    path.write_text(_chat(turns, "cc-big"), encoding="utf-8")
    assert path.stat().st_size > 50 * 1024 * 1024
    reads = _Reads(monkeypatch)
    p = agentlist.preview(path)
    reads.check()
    assert sum(n for _, n in reads.spans) <= 4 * agentlist.PREVIEW_FIRST_BYTES
    assert [m["turn"] for m in p["first"]] == [1, 1, 2]
    assert [m["text"].split(" ")[:2] for m in p["first"]] == [["prompt", "0"], ["answer", "0"], ["prompt", "1"]]
    assert [m["turn"] for m in p["last"]] == [29_999, 30_000, 30_000]
    assert p["last"][-1]["text"].startswith("answer 29999") and p["last"][-1]["text"].endswith("…")
    assert all(len(m["text"]) <= agentlist.PREVIEW_CHARS + 1 for m in p["first"] + p["last"])
    assert p["more"] is True


def test_very_many_tiny_turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "chat.md"
    _tiny(path, 200_000)
    reads = _Reads(monkeypatch)
    p = agentlist.preview(path)
    reads.check()
    assert [m["text"] for m in p["first"]] == ["u1", "a1", "u2"]
    assert [m["text"] for m in p["last"]] == ["a199999", "u200000", "a200000"]


def test_a_tail_of_pings_longer_than_the_window_still_gives_the_last_messages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "chat.md"
    # Ten real turns, then over 8 MiB of pings: no real message inside the tail window.
    _tiny(path, 200_000, ping_from=11)
    assert path.stat().st_size > 2 * agentlist.PREVIEW_MAX_BYTES
    reads = _Reads(monkeypatch)
    p = agentlist.preview(path)
    reads.check()
    assert [m["text"] for m in p["first"]] == ["u1", "a1", "u2"]
    assert [m["text"] for m in p["last"]] == ["a199999", "u200000", "a200000"]


@pytest.mark.parametrize("pad", [100, 1000, 2500])
def test_a_tail_window_that_starts_inside_a_ping_still_gives_the_last_pings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pad: int) -> None:
    """The 4 MiB tail window begins between a ping's header and its Agent
    line: that Agent line is no message of an unknown turn; the last pings stand in."""
    from backend.pingstate import HEADER_SUFFIX
    path = tmp_path / "chat.md"
    body = "u" * 3000
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Chat\n\n## Turn 1 · 2026-11-01T10:00:00\n**User**: real\n**Agent**: yes\n")
        for i in range(2, 3_000):
            # The last answer's length moves where the window begins.
            tail = "!" * pad if i == 2_999 else ""
            f.write(f"\n## Turn {i} · 2026-11-01T10:00:00{HEADER_SUFFIX}\n**User**: {body}\n**Agent**: ok {i}{tail}\n")
    data = path.read_bytes()
    edge = len(data) - agentlist.PREVIEW_MAX_BYTES
    # The precondition: the window's first byte lies inside a ping's User line.
    line_start = data.rfind(b"\n", 0, edge) + 1
    assert data[line_start:].startswith(b"**User**: ")
    reads = _Reads(monkeypatch)
    p = agentlist.preview(path)
    reads.check()
    assert [m["text"] for m in p["first"]] == ["real", "yes"]

    def clip(x: str) -> str:
        return x if len(x) <= agentlist.PREVIEW_CHARS else x[:agentlist.PREVIEW_CHARS] + "…"
    assert [(m["turn"], m["text"]) for m in p["last"]] == [(2998, "ok 2998"), (2999, clip(body)), (2999, clip("ok 2999" + "!" * pad))]


def test_one_huge_last_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "chat.md"
    path.write_text("# Chat\n\n## Turn 1 · 2026-11-01T10:00:00\n**User**: hello\n**Agent**: short\n"
                    "\n## Turn 2 · 2026-11-01T10:05:00\n**User**: paste\n**Agent**: " + "word " * 10_000_000 + "THE END\n",
                    encoding="utf-8")
    reads = _Reads(monkeypatch)
    p = agentlist.preview(path)
    reads.check()
    assert [m["text"] for m in p["first"]] == ["hello", "short", "paste"]
    assert len(p["last"]) == 1
    end = p["last"][0]
    assert end["role"] == "" and end["turn"] is None and end["text"].startswith("…") and end["text"].endswith("THE END")


def test_one_huge_first_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "chat.md"
    path.write_text("# Chat\n\n## Turn 1 · 2026-11-01T10:00:00\n**User**: " + "x" * 50_000_000 + "\n**Agent**: ok\n", encoding="utf-8")
    reads = _Reads(monkeypatch)
    p = agentlist.preview(path)
    reads.check()
    assert [m["role"] for m in p["first"]] == ["user"] and p["first"][0]["text"].endswith("…")
    assert [(m["role"], m["text"]) for m in p["last"]] == [("agent", "ok")]


def test_the_preview_skips_pings_and_unescapes_quoted_headers(tmp_path: Path) -> None:
    from backend.pingstate import HEADER_SUFFIX
    path = tmp_path / "chat.md"
    path.write_text(
        "# Chat log\n\n## Turn 1 · 2026-11-01T10:00:00\n**User**: hi\n\\**Agent**: quoted\n**Agent**: hello\n"
        f"\n## Turn 2 · 2026-11-01T10:05:00{HEADER_SUFFIX}\n**User**: a ping\n**Agent**: seen\n",
        encoding="utf-8")
    p = agentlist.preview(path)
    assert [(m["role"], m["text"]) for m in p["first"]] == [("user", "hi\n**Agent**: quoted"), ("agent", "hello")]
    assert p["last"] == [] and agentlist.preview(None) == {"first": [], "last": [], "more": False}


def test_a_crlf_chat_previews_without_carriage_returns(tmp_path: Path) -> None:
    """chat.md written with Windows line ends: the texts carry no \\r."""
    path = tmp_path / "chat.md"
    text = ("# Chat log\n\n## Turn 1 · 2026-11-01T10:00:00\n**User**: hi\nsecond line\n**Agent**: hello\n"
            "\n## Turn 2 · 2026-11-01T10:05:00\n**User**: more\n**Agent**: done\n")
    path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    p = agentlist.preview(path)
    assert [(m["turn"], m["role"], m["text"]) for m in p["first"]] == [(1, "user", "hi\nsecond line"), (1, "agent", "hello"), (2, "user", "more")]
    assert [m["text"] for m in p["last"]] == ["done"]


def _codex_index(home: Path, lines: list[str]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "session_index.jsonl").write_text("".join(x + "\n" for x in lines), encoding="utf-8")


def test_a_codex_chat_is_named_by_its_latest_thread_name(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    _codex_index(home, [
        json.dumps({"id": "ref-cx-named", "thread_name": "worker-02", "updated_at": "2026-11-20T10:00:00Z"}),
        "{not json",
        json.dumps({"id": "ref-cx-named", "thread_name": "worker-02 renamed", "updated_at": "2026-11-21T10:00:00Z"}),
        # An older line written later in the file does not win.
        json.dumps({"id": "ref-cx-named", "thread_name": "stale", "updated_at": "2026-11-19T10:00:00Z"}),
        json.dumps(["a list, not an object"]),
        json.dumps({"id": "ref-cx-other", "thread_name": 7}),
    ])
    _agent(root, "cx-named", tool="codex", terminal="")
    _agent(root, "cx-bare", tool="codex", terminal="")
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        rows = {a["agent_id"]: a for a in c.get("/api/terminal/project-agents?project=alpha").json()["agents"]}
    assert rows["cx-named"]["name"] == "worker-02 renamed"
    # No thread name: the page falls back to the agent id (an empty name).
    assert rows["cx-bare"]["name"] == ""


def test_a_missing_codex_index_never_fails_the_list(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-such-home"))
    _agent(root, "cx-bare", tool="codex", terminal="")
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        r = c.get("/api/terminal/project-agents?project=alpha")
    assert r.status_code == 200
    assert [(a["agent_id"], a["name"]) for a in r.json()["agents"]] == [("cx-bare", "")]


def test_the_codex_index_is_read_again_only_when_it_changes(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"
    _codex_index(home, [json.dumps({"id": "r1", "thread_name": "one", "updated_at": "2026-11-20T10:00:00Z"})])
    first = agentlist.codex_thread_names(home)
    assert first == {"r1": "one"}
    assert agentlist.codex_thread_names(home) is first
    _codex_index(home, [json.dumps({"id": "r1", "thread_name": "one, longer", "updated_at": "2026-11-21T10:00:00Z"})])
    assert agentlist.codex_thread_names(home) == {"r1": "one, longer"}
