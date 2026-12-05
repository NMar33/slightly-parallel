import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))
import weekly_cycles


def run(tmp_path, monkeypatch, *, leak=False, stale=False):
    transcript = tmp_path / "chat.md"
    transcript.write_text("fixed weekly-turn-000000 transcript", encoding="utf-8")
    sessions = {}
    groups = {}
    errors = []
    visits = []
    next_id = 0

    async def request(req):
        nonlocal next_id
        path = req.url.path
        payload = json.loads(req.content) if req.content else {}
        if path == "/api/search":
            body = {"query": req.url.params["q"], "hits": [{"id": "tk_00000000", "kind": "task"}]}
        elif path == "/api/sessions":
            body = {"sessions": [{"id": "fixture-chat", "agent_id": "cc-00000000"}]}
        elif path == "/api/sessions/turns":
            text = "weekly-turn-000000" if stale else transcript.read_text()
            body = {"turns": {"fixture-chat": [{"n": n, "user": text if n == 4 else ""} for n in range(1, 5)]}}
        elif path == "/api/usage":
            body = {"range": "7d", "project": "weekly-00", "totals": {"new": 4000, "output": 80, "turns": 4}}
        elif path == "/api/stats/tasks":
            body = {"total": 1, "tasks": [{"id": "tk_00000000", "project": "weekly-00"}]}
        elif path == "/api/terminal/state":
            body = {"token": "token"}
        elif path == "/api/monitor/thread-stacks":
            count = len(sessions) or (4 if leak and visits else 0)
            body = {"threads": [{"name": f"pty_{index}"} for index in range(count)]}
        elif path == "/api/terminal/sessions" and req.method == "POST":
            next_id += 1
            sid = f"sid-{next_id}"
            sessions[sid] = {"id": sid, "backend": "plain"}
            body = {"session": sessions[sid]}
        elif path == "/api/terminal/sessions":
            body = {"sessions": list(sessions.values())}
        elif path == "/api/terminal/groups" and req.method == "POST":
            groups["group"] = {"id": "group", "name": payload["name"]}
            for sid in payload["tabs"]:
                sessions[sid]["group"] = "group"
            body = {"group": groups["group"]}
        elif path == "/api/terminal/groups":
            body = {"groups": list(groups.values())}
        elif path.endswith("/close"):
            sid = path.split("/")[-2]
            sessions.pop(sid)
            body = {"closed": sid}
        elif path.endswith("/remove"):
            gid = path.split("/")[-2]
            groups.pop(gid)
            body = {"removed": gid}
        else:
            errors.append(path)
            return httpx.Response(404)
        return httpx.Response(200, json=body)

    class Socket:
        async def send(self, data):
            self.data = json.loads(data)["data"]

    @asynccontextmanager
    async def connect(uri, **_kwargs):
        sid = uri.split("/")[-1].split("?")[0]
        assert sid in sessions
        visits.append(sid)
        yield Socket()

    async def echo(socket, mark):
        prefix, suffix = mark.decode().split("-", 1)
        assert f"'{prefix}' '{suffix}'" in socket.data
        assert mark.decode() not in socket.data

    async def read_pty_readers(_sample):
        return len(sessions) or (4 if leak and visits else 0)

    async def yield_to_workers(_due):
        await asyncio.sleep(0)

    monkeypatch.setattr(weekly_cycles, "sleep_until", yield_to_workers)
    monkeypatch.setattr(weekly_cycles, "read_pty_readers", read_pty_readers)
    monkeypatch.setattr(weekly_cycles, "CONNECT", connect)
    monkeypatch.setattr(weekly_cycles, "RECEIVE_ECHO", echo)
    monkeypatch.setattr(weekly_cycles, "VERIFY_WAIT_S", 0.02)
    monkeypatch.setattr(weekly_cycles, "VERIFY_POLL_S", 0.001)

    async def main():
        base = "http://127.0.0.1:1234"
        async with httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(request)) as api:
            sample = SimpleNamespace(api=api, base=base, transcript=transcript,
                                     project="weekly-00", agent="cc-00000000", task="tk_00000000",
                                     agents={"cc-00000000": "weekly-00"})
            return await weekly_cycles.run_cycle(sample, 1, load_seconds=1.0, poll_bursts=2)

    original = transcript.stat().st_size
    result = asyncio.run(main())
    assert not errors and not sessions and not groups
    assert len(visits) == 8 and len(set(visits)) == 4
    assert transcript.stat().st_size == original
    return result


def test_weekly_cycle_completes_all_fixed_work_and_retires_readers(tmp_path, monkeypatch):
    result = run(tmp_path, monkeypatch)
    assert result["violations"] == result["missing"] == []
    assert result["completed"] == result["planned"]
    assert result["completed"]["rebuilds"] == 12
    assert result["completed"]["statistics"] == result["completed"]["usage"] == result["completed"]["search"] == 24
    assert result["terminal_readers"] == {"before": 0, "active": 4, "after": 0}


def test_weekly_cycle_detects_idle_readers_after_pty_close(tmp_path, monkeypatch):
    result = run(tmp_path, monkeypatch, leak=True)
    assert result["terminal_readers"] == {"before": 0, "active": 4, "after": 4}
    assert any("retained PTY readers" in detail for detail in result["violations"])


def test_weekly_cycle_reports_unpublished_versions(tmp_path, monkeypatch):
    result = run(tmp_path, monkeypatch, stale=True)
    assert result["completed"]["rebuilds"] == 0
    assert any("rebuilds" in detail for detail in result["missing"])
