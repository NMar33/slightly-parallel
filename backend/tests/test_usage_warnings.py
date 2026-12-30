"""Usage warnings under a Claude Code reply (backend/usagewarn.py, shown by
the Stop hook) and the facts log (facts.jsonl). Every log here is made up."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue
from threading import Event

import pytest
from fastapi.testclient import TestClient

from backend import server, usagelib, usagewarn
from tests.conftest import make_chat

from .test_usage_hook import _asst, _hook_at, _transcript, _user

UTC = timezone.utc
HINT = usagewarn.OFF_HINT
MODEL = "claude-opus-5-5"


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    return tmp_path / "data"


def _units(root: Path, models: dict | None = None, fallback: float | None = None) -> None:
    (root / ".usage").mkdir(parents=True, exist_ok=True)
    (root / ".usage" / "units.json").write_text(
        json.dumps({"models": {MODEL: 10.0} if models is None else models, "fallback": fallback}), encoding="utf-8")


def _meta(root: Path, agent: str = "cc-s1") -> dict:
    return json.loads((root / "projects/alpha/chats" / agent / "meta.json").read_text(encoding="utf-8"))


class Chat:
    """One Claude Code chat driven through the real hook with a fixed clock (UTC)."""

    def __init__(self, root: Path, tmp_path: Path, session: str = "s1") -> None:
        self.root, self.tmp, self.session = root, tmp_path, session
        self.n = 0

    def prompt(self, text: str, at: datetime):
        return _hook_at(self.root, {"hook_event_name": "UserPromptSubmit", "session_id": self.session,
                                    "prompt": text}, at.strftime("%Y-%m-%dT%H:%M:%S"))

    def turn(self, at: datetime, *, cr: int, cw: int = 100, out: int = 10, inp: int = 2, extra: list | None = None,
             content=None) -> str:
        """A prompt at ``at``, one API message two seconds later, the Stop: the systemMessage or ''."""
        self.n += 1
        self.prompt(f"go {self.n}", at)
        t = _transcript(self.tmp, [_user(f"go {self.n}", at.replace(tzinfo=UTC), self.session),
                                   *(extra or []),
                                   _asst(f"m{self.n}", (at + timedelta(seconds=2)).replace(tzinfo=UTC),
                                         cr=cr, cw=cw, out=out, inp=inp, model=MODEL, session=self.session,
                                         content=content)])
        p = _hook_at(self.root, {"hook_event_name": "Stop", "session_id": self.session, "transcript_path": str(t),
                                 "last_assistant_message": "ok"},
                     (at + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S"))
        return json.loads(p.stdout)["systemMessage"] if p.stdout.strip() else ""


T0 = datetime(2026, 11, 1, 9, 0, 0)


def test_the_context_warning_comes_once_per_step_with_the_hint_on_the_first(root: Path, tmp_path: Path) -> None:
    _units(root)
    chat = Chat(root, tmp_path)
    assert chat.turn(T0, cr=100_000) == ""
    msg = chat.turn(T0 + timedelta(minutes=1), cr=310_000)
    # 310k read from the cache at $0.20/M, 100 written at $8/M, 2 new at $4/M, 10 out at $20/M: $0.0630 → 0.6%.
    assert msg == ("This chat has 310k tokens. Each reply now uses about 0.6% of the 5-hour limit.\n" + HINT)
    assert chat.turn(T0 + timedelta(minutes=2), cr=320_000) == ""         # 300k was told
    msg = chat.turn(T0 + timedelta(minutes=3), cr=900_000)
    assert msg == "This chat has 900k tokens. Each reply now uses about 2% of the 5-hour limit."   # no hint again
    assert chat.turn(T0 + timedelta(minutes=4), cr=920_000) == ""         # 500k and 800k both told by the jump
    state = _meta(root)["usage_warned"]
    assert state["context"] == [300_000, 500_000, 800_000] and state["hint"] is True
    facts = [json.loads(x) for x in (root / "projects/alpha/chats/cc-s1/facts.jsonl").read_text().splitlines()]
    assert [f["warnings"] for f in facts] == [[], ["context"], [], ["context"], []]


def test_the_hook_counts_with_the_newer_price_book(root: Path, tmp_path: Path) -> None:
    _units(root)
    # Every price ten times the built-in one, from before the chat: $0.630 a reply, 6%.
    line = {"at": "2026-10-01T00:00:00", "by": "operator", "sources": ["https://example.com/prices"],
            "models": {MODEL: {"input": 40.0, "write_5m": 50.0, "write_1h": 80.0, "read": 2.0, "output": 200.0}}}
    (root / ".usage" / "api-prices.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    assert Chat(root, tmp_path).turn(T0, cr=310_000).startswith(
        "This chat has 310k tokens. Each reply now uses about 6% of the 5-hour limit.")


def test_each_reply_leaves_out_the_context_written_again(root: Path, tmp_path: Path) -> None:
    _units(root)
    chat = Chat(root, tmp_path)
    assert chat.turn(T0, cr=0, cw=250_000) == ""
    # 20 minutes later the 250k is written again with 60k more (a rebuild, no long break):
    # each reply is the 60k at $8/M and the output, $0.48, not the $2.48 with the rewrite.
    msg = chat.turn(T0 + timedelta(minutes=20), cr=0, cw=310_000)
    assert msg.startswith("This chat has 310k tokens. Each reply now uses about 5% of the 5-hour limit.")


COMPACT = "Claude Code will compact it at about {} tokens and keep only a summary."


def _status(root: Path, session: str, size: int) -> None:
    folder = root / ".usage" / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"claude-code-{session}.json").write_text(json.dumps(
        {"at": "2026-11-01T09:00:00", "session_id": session, "model": MODEL, "context": {"size": size}}),
        encoding="utf-8")


def test_the_compaction_warning_comes_first_and_once_per_chat(root: Path, tmp_path: Path) -> None:
    _units(root)
    chat = Chat(root, tmp_path)
    assert chat.turn(T0, cr=310_000).startswith("This chat has 310k tokens. Each reply")
    # A 1M window (the chat passed 200k): compacted at about 930k. 800k is crossed too; the compaction is told.
    msg = chat.turn(T0 + timedelta(minutes=1), cr=935_000)
    assert msg == "This chat has 935k tokens. " + COMPACT.format("930k")
    assert chat.turn(T0 + timedelta(minutes=2), cr=960_000) == ""          # once per chat; 800k not told again
    state = _meta(root)["usage_warned"]
    assert state["compact"] is True and 800_000 in state["context"]
    facts = [json.loads(x) for x in (root / "projects/alpha/chats/cc-s1/facts.jsonl").read_text().splitlines()]
    assert [f["warnings"] for f in facts] == [["context"], ["compact"], []]


def test_the_window_size_comes_from_the_status_line(root: Path, tmp_path: Path) -> None:
    # No status line and never past 200k: a 200k window, compacted at about 130k.
    msg = Chat(root, tmp_path, "s1").turn(T0, cr=150_000)
    assert msg == "This chat has 150k tokens. " + COMPACT.format("130k") + "\n" + HINT
    # The status line says 1M: nothing at 150k.
    _status(root, "s2", 1_000_000)
    assert Chat(root, tmp_path, "s2").turn(T0, cr=150_000) == ""
    # It says 400k: compacted at about 330k.
    _status(root, "s3", 400_000)
    assert Chat(root, tmp_path, "s3").turn(T0, cr=340_000).startswith(
        "This chat has 340k tokens. " + COMPACT.format("330k"))


def test_without_units_the_warning_says_only_the_tokens(root: Path, tmp_path: Path) -> None:
    chat = Chat(root, tmp_path)
    assert chat.turn(T0, cr=310_000) == "This chat has 310k tokens.\n" + HINT


def test_a_model_without_a_unit_takes_the_fallback_and_without_one_has_no_percent(root: Path, tmp_path: Path) -> None:
    _units(root, models={"claude-other": 3.0}, fallback=10.0)
    assert Chat(root, tmp_path, "s1").turn(T0, cr=310_000).startswith(
        "This chat has 310k tokens. Each reply now uses about 0.6% of the 5-hour limit.")
    _units(root, models={"claude-other": 3.0}, fallback=None)
    assert Chat(root, tmp_path, "s2").turn(T0, cr=310_000) == "This chat has 310k tokens.\n" + HINT


def test_a_rebuild_after_a_long_break_is_told_with_the_break(root: Path, tmp_path: Path) -> None:
    _units(root)
    chat = Chat(root, tmp_path)
    assert chat.turn(T0, cr=100_000, cw=1_000) == ""
    # 2 h 20 min later the whole chat is written to the cache again.
    msg = chat.turn(T0 + timedelta(hours=2, minutes=20), cr=0, cw=101_000)
    assert msg == ("This reply read the whole chat again after a break of 2 hours 20 minutes. "
                   "It used about 8% of the 5-hour limit.\n" + HINT)
    assert chat.turn(T0 + timedelta(hours=2, minutes=21), cr=101_000, cw=100) == ""     # warm again


def test_a_rebuild_after_less_than_an_hour_is_not_told(root: Path, tmp_path: Path) -> None:
    _units(root)
    chat = Chat(root, tmp_path)
    chat.turn(T0, cr=100_000, cw=1_000)
    # Written again 30 minutes later: a rebuild, but no break of over an hour.
    assert chat.turn(T0 + timedelta(minutes=30), cr=0, cw=101_000) == ""


def _limits(root: Path, at: datetime, used: float, resets: datetime) -> None:
    (root / ".usage").mkdir(parents=True, exist_ok=True)
    line = {"at": at.strftime("%Y-%m-%dT%H:%M:%S"), "tool": "claude-code", "account": "acc1", "model": MODEL,
            "session": "s1", "five_hour": {"used": used, "resets_at": resets.strftime("%Y-%m-%dT%H:%M:%S")},
            "source": "statusline"}
    with open(root / ".usage" / "limits.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def test_the_window_warning_comes_once_per_window_after_the_context_one(root: Path, tmp_path: Path) -> None:
    _units(root, models={MODEL: 100.0})
    _limits(root, T0, 20.0, T0 + timedelta(hours=3))
    chat = Chat(root, tmp_path)
    # 310k context and 20k output: both apply; the context warning comes first.
    msg = chat.turn(T0 + timedelta(minutes=1), cr=310_000, out=20_000)
    assert msg.startswith("This chat has 310k tokens.") and msg.endswith(HINT)
    msg = chat.turn(T0 + timedelta(minutes=2), cr=200_000, out=1_000)
    assert msg.startswith("This chat has used ") and msg.endswith(" of the current 5-hour limit.")
    assert _meta(root)["usage_warned"]["window"] == (T0 + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S")
    assert chat.turn(T0 + timedelta(minutes=3), cr=200_000, out=1_000) == ""      # once per window
    # The next window: told again.
    later = T0 + timedelta(hours=4)
    _limits(root, later, 5.0, later + timedelta(hours=4))
    assert chat.turn(later + timedelta(minutes=1), cr=200_000, out=20_000).startswith("This chat has used ")


def test_the_line_comes_first_and_the_warning_on_its_own_line(root: Path, tmp_path: Path) -> None:
    (root / "settings.json").write_text(json.dumps({"agent": {"usage_show": True}}), encoding="utf-8")
    msg = Chat(root, tmp_path).turn(T0, cr=310_000)
    line, warning, hint = msg.split("\n")
    assert line.startswith("→ ") and warning == "This chat has 310k tokens." and hint == HINT


def test_the_off_command_and_the_setting_turn_them_off(root: Path, tmp_path: Path) -> None:
    chat = Chat(root, tmp_path)
    p = chat.prompt("#usage-warnings-off", T0)
    out = json.loads(p.stdout)
    assert out["decision"] == "block"
    assert out["reason"] == "[slightly-parallel] Usage warnings are off in this chat. Tokens are still recorded."
    assert _meta(root)["usage_warn"] is False
    assert chat.turn(T0 + timedelta(minutes=1), cr=310_000) == ""
    p = chat.prompt("#usage-warnings-on", T0 + timedelta(minutes=2))
    assert json.loads(p.stdout)["reason"] == "[slightly-parallel] Usage warnings are on in this chat."
    assert chat.turn(T0 + timedelta(minutes=3), cr=320_000).startswith("This chat has 320k tokens.")

    # The setting off: no warning in a chat that said nothing; the chat's own word wins.
    (root / "settings.json").write_text(json.dumps({"usage": {"warnings": False}}), encoding="utf-8")
    other = Chat(root, tmp_path, "s2")
    assert other.turn(T0, cr=310_000) == ""
    assert chat.turn(T0 + timedelta(minutes=4), cr=600_000).startswith("This chat has 600k tokens.")


def test_the_warning_commands_reach_the_agent_with_other_text(root: Path) -> None:
    p = _hook_at(root, {"hook_event_name": "UserPromptSubmit", "session_id": "s3",
                        "prompt": "#usage-warnings-off and fix the bug"}, "2026-11-01T09:00:00")
    assert "Usage warnings are off in this chat." in p.stdout
    assert _meta(root, "cc-s3")["usage_warn"] is False


def test_units_are_written_by_the_server_for_claude_models_only(root: Path) -> None:
    units = {"models": [{"model": MODEL, "pct_per_usd": 1.5}, {"model": "gpt-6.1-sol", "pct_per_usd": 2.0}],
             "fallback": 1.7, "days": 30}
    assert usagewarn.write_units(root, units) is True
    got = json.loads((root / ".usage/units.json").read_text(encoding="utf-8"))
    assert got["models"] == {MODEL: 1.5} and got["fallback"] == 1.7 and got["days"] == 30
    assert usagewarn.write_units(root, units) is False                 # unchanged: not written again
    assert usagewarn.read_units(root) == {"models": {MODEL: 1.5}, "fallback": 1.7}
    assert usagewarn.rate(usagewarn.read_units(root), "gpt-6.1-sol") is None
    assert usagewarn.read_units(root / "nowhere") is None


def test_a_failed_write_of_the_units_leaves_no_temp_file(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend import hookshared

    def refuse(src, dst):
        raise PermissionError("held open")
    monkeypatch.setattr(hookshared, "replace_file", refuse)
    assert usagewarn.write_units(root, {"models": [{"model": MODEL, "pct_per_usd": 1.5}], "fallback": 1.0}) is False
    assert list((root / ".usage").iterdir()) == []


@pytest.mark.parametrize("existing", [None, b'{"models":{"claude-test":27.0}}', b"damaged"])
def test_the_usage_get_leaves_the_data_root_byte_identical(
    client, data_root: Path, existing: bytes | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The usage representation refreshes each minute, even with identical files.
    monkeypatch.setattr(usagelib, "now", lambda: datetime(2026, 11, 10, 10, 0))
    path = usagewarn.units_path(data_root)
    if existing is not None:
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(existing)

    def snapshot() -> dict[str, bytes | None]:
        return {p.relative_to(data_root).as_posix(): p.read_bytes() if p.is_file() else None
                for p in data_root.rglob("*")}

    before = snapshot()
    url = "/api/usage?project=all&range=today"
    page = client.get(url)
    assert page.status_code == 200
    assert "units" in page.json()["analysis"]
    assert snapshot() == before
    assert client.get(url, headers={"If-None-Match": page.headers["ETag"]}).status_code == 304
    assert snapshot() == before


def _unit_reading(start: datetime, at_read: datetime, used: int) -> str:
    return json.dumps({"at": at_read.isoformat(), "tool": "claude-code", "source": "statusline",
                       "five_hour": {"used": used, "resets_at": (start + timedelta(hours=5)).isoformat()}}) + "\n"


def _calibration_inputs(data_root: Path, price: int = 8) -> tuple[datetime, Path]:
    from .test_usageanalysis import _rec

    at = datetime(2026, 11, 10, 10, 0)
    agent = "cc-unitstest"
    make_chat(data_root, "ALPHA", agent, [(at.isoformat(), "work", "done")])
    folder = data_root / "projects" / "ALPHA" / "chats" / agent
    record = _rec(1, at + timedelta(minutes=5), id=f"cost-{price}", new=1_000_000, ttl="")
    (folder / "usage.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    usage = usagewarn.units_path(data_root).parent
    usage.mkdir(exist_ok=True)
    (usage / "api-prices.jsonl").write_text(json.dumps({
        "at": at.isoformat(), "models": {MODEL: {"input": price}},
    }) + "\n", encoding="utf-8")
    limits = usage / "limits.jsonl"
    limits.write_text(_unit_reading(at, at, 10) + _unit_reading(at, at + timedelta(minutes=20), 20), encoding="utf-8")
    return at, limits


def test_running_server_refreshes_measured_units_before_any_get(data_root: Path, monkeypatch) -> None:
    at, limits = _calibration_inputs(data_root)
    monkeypatch.setenv("SP_NOW", (at + timedelta(hours=1)).isoformat())
    monkeypatch.setattr(server, "USAGE_UNITS_INTERVAL_SECONDS", 0.05)
    saved: Queue[Path] = Queue()
    write_units = usagewarn.write_units

    def observe(root, units):
        changed = write_units(root, units)
        if changed:
            saved.put(root)
        return changed

    monkeypatch.setattr(usagewarn, "write_units", observe)
    app = server.create_app(data_root=data_root, run_monitor=False)
    with TestClient(app) as client:
        assert saved.get(timeout=5) == data_root
        assert usagewarn.read_units(data_root) == {"models": {MODEL: 1.25}, "fallback": 1.25}
        with limits.open("a", encoding="utf-8") as stream:
            stream.write(_unit_reading(at, at + timedelta(minutes=30), 30))
        assert saved.get(timeout=5) == data_root
        assert usagewarn.rate(usagewarn.read_units(data_root), MODEL) == 2.5
        assert client.get("/api/usage?project=ALPHA&range=today").json()["analysis"]["units"]["fallback"] == 2.5

        first_units = usagewarn.units_path(data_root).read_bytes()
        other = data_root.with_name("other-usage-root")
        other.mkdir()
        app.state.swap_data_root(other)
        with limits.open("a", encoding="utf-8") as stream:
            stream.write(_unit_reading(at, at + timedelta(minutes=40), 40))
        assert saved.get(timeout=5) == other
        assert usagewarn.read_units(other) == {"models": {}, "fallback": None}
        assert usagewarn.units_path(data_root).read_bytes() == first_units


def test_calibration_uses_its_own_prices_during_an_old_root_summary(data_root: Path, monkeypatch) -> None:
    import shutil

    from backend import usageanalysis, usagelib
    from backend.db import ViewStore

    current = data_root.with_name("new-price-root")
    shutil.copytree(data_root, current)
    at, _ = _calibration_inputs(data_root, price=20)
    _calibration_inputs(current, price=8)
    old_store = ViewStore(data_root=data_root)
    active_store = ViewStore(data_root=current)
    old_store.rebuild()
    active_store.rebuild()
    ref = at + timedelta(hours=1)
    monkeypatch.setenv("SP_NOW", ref.isoformat())
    old_waiting, current_parsing, allow_old, old_price_selected = (Event() for _ in range(4))
    select_prices = usagelib.use_prices
    parse = usagelib._parse_usage

    def select(root):
        if root != data_root:
            return select_prices(root)
        old_waiting.set()
        assert allow_old.wait(5)
        book = select_prices(root)
        old_price_selected.set()
        return book

    def parse_after_select(data, *args, **kwargs):
        if b'"cost-8"' in data:
            current_parsing.set()
            assert old_price_selected.wait(5)
        return parse(data, *args, **kwargs)

    monkeypatch.setattr(usagelib, "use_prices", select)
    monkeypatch.setattr(usagelib, "_parse_usage", parse_after_select)
    with ThreadPoolExecutor(max_workers=2) as workers:
        old = workers.submit(usagelib.summary, old_store, None, now=ref)
        try:
            assert old_waiting.wait(5)
            refresh = workers.submit(usageanalysis.refresh_units, active_store)
            assert current_parsing.wait(5)
        finally:
            allow_old.set()
        assert old.result(timeout=5)["analysis"]["units"]["fallback"] == 0.5
        assert refresh.result(timeout=5)

    assert usagewarn.rate(usagewarn.read_units(current), MODEL) == 1.25
    assert not usageanalysis.refresh_units(active_store)
    assert usagewarn.rate(usagewarn.read_units(current), MODEL) == 1.25


def test_the_break_and_percent_words() -> None:
    assert usagewarn.gap_words(2 * 3600 + 59) == "2 hours"
    assert usagewarn.gap_words(3600 + 20 * 60) == "1 hour 20 minutes"
    assert usagewarn.gap_words(3600 + 60) == "1 hour 1 minute"
    assert usagewarn.gap_words(27 * 3600) == "1 day 3 hours"
    from backend import usagelib
    assert usagewarn.pct_words(12.5, usagelib) == "12%" and usagewarn.pct_words(0.04, usagelib) == "0.1%"


def test_facts_count_what_the_stretch_added_by_kind(root: Path, tmp_path: Path) -> None:
    at = T0.replace(tzinfo=UTC)
    stamp = (at + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    call = {"type": "tool_use", "id": "toolu_r1", "name": "Read", "input": {"file_path": "/x"}}
    mcp = {"type": "tool_use", "id": "toolu_m1", "name": "mcp__slightly-parallel__tasks", "input": {}}
    extra = [
        {"type": "attachment", "timestamp": stamp, "attachment": {"type": "date"},
         "rendered": [{"content": "<system-reminder>\nhello\n</system-reminder>"}]},
        {"type": "attachment", "timestamp": stamp,
         "attachment": {"type": "hook_system_message", "content": "→ 1k", "hookEvent": "Stop"}},
        _asst("a1", at + timedelta(seconds=1), model=MODEL,
              content=[{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "Reading."}, call, mcp]),
        {"type": "user", "timestamp": stamp, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_r1", "content": "0123456789"},
            {"type": "tool_result", "tool_use_id": "toolu_m1",
             "content": [{"type": "text", "text": "abc"}, {"type": "image", "source": {}}]}]}},
    ]
    Chat(root, tmp_path).turn(T0, cr=1_000, extra=extra)
    lines = (root / "projects/alpha/chats/cc-s1/facts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    f = json.loads(lines[0])
    assert f["turn"] == 1 and f["warnings"] == [] and f["at"]
    assert f["appended"] == {
        "operator": len("go 1"),
        "notices": len("<system-reminder>\nhello\n</system-reminder>"),
        "thinking": 3, "agent_text": len("Reading.") + len("ok"),
        "agent_tool_calls": len(json.dumps({"file_path": "/x"})) + len("{}"),
        "result_Read": 10, "result_MCP": 3, "images": 1,
    }
    assert f["tools"] == {"Read": 1, "mcp__slightly-parallel__tasks": 1}


def _opencode(root: Path, text: str) -> str:
    import subprocess
    import sys
    cli = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "capture-cli.py"
    (root / "projects" / "alpha").mkdir(parents=True, exist_ok=True)
    p = subprocess.run([sys.executable, str(cli), "--project", "alpha", "--data-root", str(root), "--agent",
                        "oc-abc12345", "--json-stdin", "--tool", "opencode", "--session", "ses_1",
                        "--cwd", str(root), "--phase", "open"], input=json.dumps({"text": text}),
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert p.returncode == 0, p.stderr
    return p.stdout


@pytest.mark.parametrize("tool", ["codex", "opencode"])
def test_codex_and_opencode_answer_that_warnings_are_claude_codes(root: Path, tool: str) -> None:
    from .test_usage_hook import _hook
    name = "Codex" if tool == "codex" else "OpenCode"
    for cmd in ("#usage-warnings-off", "#usage-warnings-on"):
        if tool == "codex":
            p = _hook(root, {"hook_event_name": "UserPromptSubmit", "session_id": "0199-thread-abcdef12",
                             "prompt": cmd}, tool=tool)
            assert p.returncode == 0, p.stderr
            out = p.stdout
        else:
            out = _opencode(root, cmd)
        assert ("Usage warnings are shown in Claude Code only. "
                f"{name} does not show them, so this command changes nothing in this chat.") in out
        assert "Usage warnings are on" not in out and "Usage warnings are off" not in out


@pytest.mark.parametrize("existing_payload", [
    {"models": [{"model": MODEL, "pct_per_usd": 1.25}], "fallback": 1.25, "days": 30},
    {"models": [{"model": MODEL, "pct_per_usd": 1.25}], "fallback": None, "days": 30},
    {"models": [], "fallback": 1.25, "days": 30},
])
def test_usage_units_loop_defers_startup_when_nonempty_calibration_exists(
    data_root: Path, monkeypatch, existing_payload: dict,
) -> None:
    import asyncio
    import threading
    import time
    from types import SimpleNamespace
    from typing import Any
    from backend import usageanalysis

    assert usagewarn.write_units(data_root, existing_payload)
    calls: list[float] = []
    monkeypatch.setattr(usageanalysis, "compute_units", lambda _store: (calls.append(time.monotonic()), existing_payload)[1])
    app: Any = SimpleNamespace(
        state=SimpleNamespace(
            store=SimpleNamespace(data_root=data_root),
            data_root_swap_lock=threading.Lock(),
            restore_epoch=0,
            run_background_write=lambda fn, expected_root=None: fn(data_root),
        )
    )

    # Large delay: stopping during the delay exits cleanly without calling compute_units.
    monkeypatch.setattr(server, "USAGE_UNITS_STARTUP_DELAY_SECONDS", 60.0)
    monkeypatch.setattr(server, "USAGE_UNITS_INTERVAL_SECONDS", 60.0)

    async def stop_during_delay() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(server._usage_units_loop(app, stop))
        await asyncio.sleep(0.05)
        assert calls == [], "must not compute during startup delay when calibration already exists"
        stop.set()
        await task

    asyncio.run(stop_during_delay())
    assert calls == []

    # Short delay: compute_units runs only after the delay elapses.
    monkeypatch.setattr(server, "USAGE_UNITS_STARTUP_DELAY_SECONDS", 0.12)
    monkeypatch.setattr(server, "USAGE_UNITS_INTERVAL_SECONDS", 10.0)
    started = time.monotonic()

    async def run_after_delay() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(server._usage_units_loop(app, stop))
        for _ in range(300):
            if calls:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await task

    asyncio.run(run_after_delay())
    assert len(calls) == 1 and calls[0] - started >= 0.10


@pytest.mark.parametrize("state", ["missing", "empty_object", "empty_rates", "corrupt"])
def test_usage_units_loop_runs_immediately_when_calibration_missing_empty_or_corrupt(
    data_root: Path, monkeypatch, state: str,
) -> None:
    import asyncio
    import threading
    from types import SimpleNamespace
    from typing import Any
    from backend import usageanalysis

    path = usagewarn.units_path(data_root)
    if state != "missing":
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "empty_object": "{}\n",
            "empty_rates": json.dumps({"models": {}, "fallback": None, "days": 30}) + "\n",
            "corrupt": "not-json\n",
        }[state]
        path.write_text(payload, encoding="utf-8")

    monkeypatch.setattr(server, "USAGE_UNITS_STARTUP_DELAY_SECONDS", 60.0)
    monkeypatch.setattr(server, "USAGE_UNITS_INTERVAL_SECONDS", 60.0)
    calls: list[int] = []
    monkeypatch.setattr(usageanalysis, "compute_units", lambda _store: (calls.append(1), {"models": [], "fallback": None, "days": 30})[1])
    app: Any = SimpleNamespace(
        state=SimpleNamespace(
            store=SimpleNamespace(data_root=data_root),
            data_root_swap_lock=threading.Lock(),
            restore_epoch=0,
            run_background_write=lambda fn, expected_root=None: fn(data_root),
        )
    )

    async def once() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(server._usage_units_loop(app, stop))
        for _ in range(200):
            if calls:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await task

    asyncio.run(once())
    assert calls == [1], f"expected immediate calibration for state={state}"
