"""Synthetic end-to-end and unit tests for Stage 1 Chat Memory.

Covers:
- Standalone stdlib-only loading and `#u/#m/#a` parsing in `chatmarkup_core.py`
  (Cyrillic word snapping, fenced code blocks, `<` / `>` links, reminders);
- Real-caller MCP (`chat_mark`, `chat_memory`, `task_thread`) and HTTP
  (`GET /api/chats/{agent}/memory`, `POST .../mark`, operator `PATCH .../fragments/{id}`,
  `GET /api/tasks/{id}/thread`) through the gated FastAPI app;
- `cores: ["cr_..."]` validation against `corelib` (and refusal of `domains`/`title`/`l1`);
- 1-hop non-cascading `<` / `>` paired context and trailing-question extraction;
- Positional `watcher.py` ignore (`projects/<p>/chats/<a>/memory/*` vs project named `memory`);
- `app_settings.py` `"Chat memory"` group defaults and min/max corridor validation;
- `backup` + `restore` and `chatmove` preservation of `chats/<agent>/memory/`;
- `P10` GET-no-write (zero files, dirs, or `.lock` files created) and `4xx` no-write.

All data in this file is 100% synthetic.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from watchdog.events import DirCreatedEvent, FileCreatedEvent, FileModifiedEvent, FileMovedEvent

from backend import chatmarkup_core, chatmove, chatstore, mcp, watcher as watcher_mod
from backend import server as _server
from backend.server import create_app, operator_cookie
from backend.watcher import DebouncedHandler
from tests.conftest import make_chat

PROJ_A = "SYNTH_A"
PROJ_B = "SYNTH_B"
AGENT_1 = "cc-synth101"
AGENT_2 = "codex-synth202"


def _disk_snapshot(root: Path) -> dict[str, str]:
    """Full snapshot of every directory and file (including `.lock` files!) under `root`."""
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if rel.startswith("logs/"):
            continue
        if p.is_dir():
            snap[f"dir:{rel}"] = "dir"
        elif p.is_file():
            snap[f"file:{rel}"] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def _non_telemetry_snapshot(root: Path) -> dict[str, str]:
    return {
        k: v
        for k, v in _disk_snapshot(root).items()
        if not chatstore.is_project_memory_file(k.split(":", 1)[1])
    }


class _InProcessMcpApi(mcp.Api):
    """Real `mcp.Translator` transport wired directly to a cookie-free gated `TestClient`."""

    def __init__(self, agent_client: TestClient) -> None:
        super().__init__("http://testserver")
        self.client = agent_client

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        resp = self.client.request(
            method,
            path,
            json=body,
            headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
        )
        if resp.status_code >= 400:
            try:
                payload = resp.json()
                detail = mcp._numbered(payload.get("reasons")) or payload.get("detail") or resp.text
            except ValueError:
                detail = resp.text
            raise mcp.ApiError(f"{resp.status_code}: {detail}")
        return resp.json()


def _translator_for(
    client: TestClient,
    cwd: Path,
    *,
    agent_id: str,
    project: str = PROJ_A,
    session_id: str = "sess-synth-1",
) -> mcp.Translator:
    tr = mcp.Translator(_InProcessMcpApi(client), cwd=str(cwd))
    tr.identity = lambda: {  # type: ignore[method-assign]
        "project": project,
        "home": project,
        "members": [project],
        "agent_id": agent_id,
        "session_id": session_id,
        "identity_source": "process",
    }
    return tr


@pytest.fixture()
def synth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated synthetic data_root + sibling backup_root + gated TestClient."""
    data_root = tmp_path / "synth-data"
    backup_root = tmp_path / "synth-backups"
    data_root.mkdir()
    monkeypatch.setenv("SP_BACKUP_ROOT", str(backup_root))
    monkeypatch.setenv("SP_EXAMPLES", "0")
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)

    turns_1 = [
        (
            "2026-11-10T09:00:00",
            "Нужно разобрать парсер расписания поездов и решить вопрос с часовыми поясами.\n\n"
            "Сначала проверь обработку переходов через полночь.",
            "Проверил переходы через полночь в синтетическом модуле `timetable/midnight.py`.\n\n"
            "Обнаружил смещение на сутки при отрицательном сдвиге пояса.\n\n"
            "Оставляем UTC внутри ядра или храним локальное время станции?",
        ),
        (
            "2026-11-10T09:05:00",
            "Храним строго UTC внутри ядра, а пояс станции применяем только на витрине #decision",
            "Принято: фиксирую хранение в UTC и пересчёт только при выводе расписания.\n\n"
            "Исправил расчёт и добавил проверку смены суток.",
        ),
        (
            "2026-11-10T09:10:00",
            "ок, спасибо",
            "Пожалуйста, готов к следующему шагу.",
        ),
        (
            "2026-11-10T09:15:00",
            "Теперь проверь экспорт билетов в CSV #important",
            "Проверил экспорт билетов в `tickets/csv_out.py`: экранирование кавычек работает штатно.\n\n"
            "Подготовил сводку по лимитам строк.",
        ),
    ]
    turns_2 = [
        (
            "2026-11-10T09:12:00",
            "Соседний агент: проверь схему тарифов для ночных рейсов.",
            "Сверил тарифную сетку ночных рейсов в `fares/night.py`: базовый коэффициент 1.25 подтверждён.",
        ),
    ]

    make_chat(data_root, PROJ_A, AGENT_1, turns_1, session_ref="sess-101")
    make_chat(data_root, PROJ_A, AGENT_2, turns_2, session_ref="sess-202")
    chatstore.chats_root(data_root, PROJ_B).mkdir(parents=True, exist_ok=True)
    # Enable project PROJ_A memory for fragment marking tests while keeping global memory.enabled=False default.
    (data_root / "settings.json").write_text('{"projects": {"SYNTH_A": {"memory": true}}}\n', encoding="utf-8")

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        cname, cval = operator_cookie(app)
        op_client.cookies.set(cname, cval)
        agent_client = TestClient(app)
        agent_client.cookies.clear()
        yield op_client, agent_client, data_root, backup_root


def test_chatmarkup_core_standalone_import_and_parsing(tmp_path: Path) -> None:
    """`chatmarkup_core.py` loads standalone via path and handles Cyrillic snapping + code fences."""
    core_path = Path(chatmarkup_core.__file__).resolve()
    spec = importlib.util.spec_from_file_location("standalone_chatmarkup_core", core_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    user_msg = (
        "Первый абзац про синтетический балансировщик очередей.\n\n"
        "```python\n"
        "# строка внутри кода с пустой строкой ниже\n\n"
        "x = 42\n"
        "```\n\n"
        "Третий абзац: выбираем алгоритм скользящего окна для лимитов."
    )
    paras = mod.extract_paragraphs(user_msg)
    assert len(paras) == 3, "blank line inside fenced code block must not split paragraph 2"

    # Global offset deliberately lands mid-word in Cyrillic ("алгоритм") to verify word snapping.
    idx_mid = user_msg.index("лгоритм")
    idx_end = user_msg.index("лимитов") + 3
    agent_reply = (
        "Принял решение по скользящему окну.\n\n"
        "```markdown\n"
        "#u(4; 1)\n"
        "#a(4; 1)\n"
        "```\n\n"
        "Второй абзац ответа вне блока кода.\n"
        f"#u(<4; {idx_mid},{idx_end})\n"
        "#a(3; 1, 3)\n"
        "#m(msg_synth_1; >2; 1)\n"
    )
    incoming = [{"id": "msg_synth_1", "text": "Входящее письмо от координатора.\n\nВторой абзац письма."}]
    parsed = mod.strip_and_parse_agent_reply(agent_reply, user_msg, incoming, at="2026-11-10T10:00:00")

    # Standalone markup commands at bottom are stripped, but lines inside ```markdown fence remain!
    assert "#u(4; 1)" in parsed["clean_agent_text"]
    assert f"#u(<4; {idx_mid},{idx_end})" not in parsed["clean_agent_text"]
    assert parsed["has_u"] is True and parsed["has_a"] is True
    u_entries = parsed["u"]["entries"]
    assert len(u_entries) == 1
    assert u_entries[0]["weight"] == 4 and u_entries[0]["link"] == "<"
    s0, e0 = u_entries[0]["ranges"][0]
    snapped = user_msg[s0:e0]
    assert snapped.startswith("алгоритм") and snapped.endswith("лимитов")

    # Persist via record_turn_markup and check pre-turn reminder behavior.
    chat_dir = chatstore.folder(tmp_path, PROJ_A, AGENT_1)
    make_chat(
        tmp_path,
        PROJ_A,
        AGENT_1,
        [(f"2026-11-10T10:0{i}:00", f"Вопрос номер {i} " * 15, f"Ответ номер {i} " * 15) for i in range(1, 7)],
    )
    # Disabled by default -> reminder is empty and writes nothing.
    assert mod.check_pre_turn_reminder(chat_dir, tmp_path, 7) == ""
    assert not (chat_dir / "memory").exists()

    # Enable memory in settings.json (with UTF-8 BOM `\ufeff` to verify Windows BOM tolerance!) -> turn 7 triggers batched reminder once, then respects cooldown.
    (tmp_path / "settings.json").write_text(
        '\ufeff{"memory": {"enabled": true, "grace_turns": 4, "unmarked_turns_limit": 3, "unfragmented_turns_limit": 4}}',
        encoding="utf-8",
    )
    rem1 = mod.check_pre_turn_reminder(chat_dir, tmp_path, 7)
    assert "[SP Memory]" in rem1 and "chat_mark" in rem1
    rem2 = mod.check_pre_turn_reminder(chat_dir, tmp_path, 8)
    assert rem2 == "", "cooldown must suppress repeated reminder on the very next turn"


def test_http_and_mcp_chat_memory_depths_cores_and_safeguards(synth_env) -> None:
    """Full HTTP + MCP lifecycle: micro-markup, `chat_mark`, `cores` validation, 4 depths, and `<`/`>` 1-hop."""
    op_client, agent_client, data_root, _backup_root = synth_env
    chat_folder_1 = chatstore.folder(data_root, PROJ_A, AGENT_1)
    chat_folder_2 = chatstore.folder(data_root, PROJ_A, AGENT_2)

    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)
    tr2 = _translator_for(agent_client, data_root, agent_id=AGENT_2)

    # Create a real task and a real core in PROJ_A, plus a core in PROJ_B.
    r_task = op_client.post(
        "/api/tasks",
        json={"project": PROJ_A, "actor": "operator", "title": "Normalize train schedule timezones"},
    )
    assert r_task.status_code == 201, r_task.text
    task_id = r_task.json()["metadata"]["id"]

    core_a = tr1.call(
        "core_new",
        {"name": "Timetable UTC engine", "type": "internals", "text": "Core UTC schedule engine"},
    )["core"]["id"]
    r_core_b = op_client.post(
        "/api/cores",
        json={"project": PROJ_B, "agent_id": "operator", "name": "Other project core", "type": "feature", "text": "B"},
    )
    assert r_core_b.status_code in (200, 201)
    core_b = (r_core_b.json().get("core") or r_core_b.json())["id"]

    # Record turn micro-markup on AGENT_1 (including `<` on turn 2 user answering turn 1 agent's trailing question,
    # and chained `>` on turns 1->2->3 to verify 1-hop non-cascading resolution).
    turns = chatmarkup_core.parse_chat_turns(chat_folder_1 / "chat.md")
    t_by_n = {t["turn"]: t for t in turns}
    chatmarkup_core.record_turn_markup(
        chat_folder_1, 1, t_by_n[1]["user"], t_by_n[1]["agent"] + "\n#u(3; 1)\n#a(>3; 2)\n"
    )
    chatmarkup_core.record_turn_markup(
        chat_folder_1, 2, t_by_n[2]["user"], t_by_n[2]["agent"] + "\n#u(<4; 1)\n#a(3; 1)\n"
    )
    chatmarkup_core.record_turn_markup(
        chat_folder_1, 3, t_by_n[3]["user"], t_by_n[3]["agent"] + "\n#u(-)\n#a(-)\n"
    )
    chatmarkup_core.record_turn_markup(
        chat_folder_1, 4, t_by_n[4]["user"], t_by_n[4]["agent"] + "\n#u(3; 1)\n#a(2; 1)\n"
    )
    turns_2 = chatmarkup_core.parse_chat_turns(chat_folder_2 / "chat.md")
    chatmarkup_core.record_turn_markup(
        chat_folder_2, 1, turns_2[0]["user"], turns_2[0]["agent"] + "\n#u(3; 1)\n#a(4; 1)\n"
    )

    # 1. Refusal checks (4xx must write NOTHING to disk: no topics.json, no fragments.json).
    snap_before_4xx = _disk_snapshot(data_root)
    with pytest.raises(mcp.ApiError, match="unknown core"):
        tr1.call(
            "chat_mark",
            {
                "mark": [{
                    "topic": "new",
                    "turns": "1-2",
                    "importance": 4,
                    "log": "Обсудили хранение UTC в ядре расписания.",
                    "cores": ["cr_nonexistent99"],
                }]
            },
        )
    with pytest.raises(mcp.ApiError, match="unknown core"):
        tr1.call(
            "chat_mark",
            {
                "mark": [{
                    "topic": "new",
                    "turns": [1, 2],
                    "importance": 4,
                    "log": "Попытка привязать чужой core из SYNTH_B.",
                    "cores": [core_b],
                }]
            },
        )
    # Legacy `domains` or `title` rejected with 422 and zero disk writes.
    bad_domains = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/mark",
        json={
            "agent_id": AGENT_1,
            "mark": [{"topic": "new", "turns": [1], "importance": 2, "log": "Тест", "domains": ["backend"]}],
        },
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
    )
    assert bad_domains.status_code == 422 and "cores" in bad_domains.json()["detail"]
    bad_title = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/mark",
        json={
            "agent_id": AGENT_1,
            "mark": [{"topic": "new", "turns": [1], "importance": 2, "log": "Тест", "title": "Заголовок"}],
        },
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
    )
    assert bad_title.status_code == 422
    # Cross-agent mark attempt (AGENT_2 trying to mark AGENT_1's chat) -> 403, zero writes.
    cross_mark = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/mark",
        json={"agent_id": AGENT_2, "mark": [{"topic": "new", "turns": [1], "importance": 2, "log": "Чужой чат"}]},
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
    )
    assert cross_mark.status_code == 403
    assert _disk_snapshot(data_root) == snap_before_4xx

    # 2. Valid `chat_mark` batch with `new:<alias>`, single-task/core inheritance, `work`, `skipped_turns`, and `request_id`.
    mark_payload = {
        "request_id": "req-synth-mark-01",
        "mark": [
            {
                "topic": "new:tz",
                "turns": "1-2",
                "importance": 3,
                "log": "Выявили баг перехода через полночь и решили хранить UTC в ядре.",
                "tasks": [task_id],
                "cores": [core_a],
                "work": {
                    "desc": "Исправил расчёт смены суток в timetable/midnight.py",
                    "where": ["`timetable/midnight.py` — нормализация UTC на границе суток"],
                    "findings": ["Локальные пояса станций давали сдвиг -1 день при UTC-5"],
                },
            },
            {
                # Same topic alias `new:tz`, omitting `tasks` and `cores` -> inherits single task & single core!
                "topic": "new:tz",
                "turns": [4],
                "importance": 2,
                "log": "Проверили экранирование кавычек при экспорте билетов в CSV.",
            },
        ],
        "skipped_turns": [3],
    }
    res1 = tr1.call("chat_mark", mark_payload)
    assert res1["created_topics"] == ["tp_01"]
    assert res1["created_fragments"] == ["fr_01", "fr_02"]
    assert res1["skipped_turns"] == {"ranges": ["3"], "count": 1}
    assert res1["coverage"]["unfragmented_turns"] == {"ranges": [], "count": 0}
    assert res1["where"].endswith(f"→ {PROJ_A}")

    # Idempotent retry with same `request_id` returns `existing: True` without duplicating fragments.
    replay = tr1.call("chat_mark", mark_payload)
    assert replay["existing"] is True
    assert replay["created_fragments"] == ["fr_01", "fr_02"]

    # Reusing same `request_id` with different payload -> 409 conflict.
    with pytest.raises(mcp.ApiError, match="409"):
        tr1.call("chat_mark", {**mark_payload, "skipped_turns": [2, 3]})

    # Second chat marks a fragment linked to the same task so Task Thread merges multiple chats.
    res2 = tr2.call(
        "chat_mark",
        {
            "mark": [{
                "topic": "new",
                "turns": [1],
                "importance": 3,
                "log": "Подтвердили ночной тарифный коэффициент 1.25 в fares/night.py.",
                "tasks": [task_id],
            }]
        },
    )
    assert res2["created_fragments"] == ["fr_01"]

    # 3. Verify P10 pure GET across `log`, `quotes`, `highlights`, and `expand` (0 bytes/files/locks written!).
    snap_before_reads = _disk_snapshot(data_root)

    # Depth 1: `log` (default)
    mem_log = tr1.call("chat_memory", {})
    assert mem_log["depth"] == "log"
    assert len(mem_log["topics"]) == 1 and mem_log["topics"][0]["id"] == "tp_01"
    fr1_log, fr2_log = mem_log["fragments"]
    assert fr1_log["tasks"] == [task_id] and fr2_log["tasks"] == [task_id]
    assert fr1_log["cores"] == [core_a] and fr2_log["cores"] == [core_a]
    # Turn 2 has `#decision` (+2 -> min(4, 3+2)=4) and Turn 4 has `#important` (+2 -> min(4, 2+2)=4).
    assert fr1_log["importance_effective"] == 4 and "decision" in fr1_log["operator_tags"]
    assert fr2_log["importance_effective"] == 4 and "important" in fr2_log["operator_tags"]
    assert "quotes" not in fr1_log and "highlights" not in fr1_log

    # Depth 2: `quotes` — verify `<` pulled ONLY the highlighted span + trailing question from turn 1 agent reply!
    mem_quotes = tr1.call("chat_memory", {"depth": "quotes"})
    q_fr1 = mem_quotes["fragments"][0]["quotes"]
    u2_quote = next(q for q in q_fr1 if q["turn"] == 2 and q["side"] == "u")
    u2_ctx = u2_quote["paired_context"]
    assert u2_ctx is not None and u2_ctx["direction"] == "<" and u2_ctx["addr"] == "1/a"
    assert "Оставляем UTC внутри ядра" in u2_ctx["question_tail"]
    assert all("timetable/midnight.py" not in qt for qt in u2_ctx["quotes"]) and "timetable/midnight.py" not in u2_ctx["question_tail"], (
        "`<` must extract only neighbor highlights + trailing question paragraph, not the entire previous reply"
    )
    # Verify `>` on turn 1 agent points 1 hop to turn 2 user and has NO nested `paired_context`.
    a1_quote = next(q for q in q_fr1 if q["turn"] == 1 and q["side"] == "a")
    a1_ctx = a1_quote["paired_context"]
    assert a1_ctx is not None and a1_ctx["direction"] == ">" and a1_ctx["addr"] == "2/u"
    assert "paired_context" not in a1_ctx

    # Depth 3: `highlights` — includes `work` preview (`addr`, `desc`, `files`, `tokens_est`), NOT full `where`/`findings`.
    mem_hl = tr1.call("chat_memory", {"depth": "highlights", "fragment": "fr_01"})
    hl_fr1 = mem_hl["fragments"][0]["highlights"]
    assert hl_fr1["work"]["addr"] == "fr_01/work"
    assert hl_fr1["work"]["desc"] == "Исправил расчёт смены суток в timetable/midnight.py"
    assert hl_fr1["work"]["files"] == ["timetable/midnight.py"]
    assert hl_fr1["work"]["tokens_est"] > 0
    assert "where" not in hl_fr1["work"] and "findings" not in hl_fr1["work"]
    assert len(hl_fr1["messages"]) >= 3

    # Depth 4: `full` (`expand`) — message address, `fr_01/work` with mandatory disclaimer, and whole `fr_01`.
    mem_exp = op_client.get(
        f"/api/chats/{AGENT_1}/memory",
        params={"expand": "1/a,fr_01/work,fr_02", "include_markup": 1},
    )
    assert mem_exp.status_code == 200
    exp_json = mem_exp.json()
    assert "1/a" in exp_json["expanded"]
    assert "timetable/midnight.py" in exp_json["expanded"]["1/a"]["text"]
    work_full = exp_json["expanded"]["fr_01/work"]
    assert work_full["disclaimer"] == "Интерпретация агента, возможны ошибки"
    assert work_full["findings"] == ["Локальные пояса станций давали сдвиг -1 день при UTC-5"]
    assert exp_json["expanded"]["fr_02"]["kind"] == "fragment"
    assert "1" in exp_json["markup_by_turn"]

    # Task Thread HTTP GET (`GET /api/tasks/{id}/thread`) merges `chat_fragment` entries with zero disk writes!
    thread_http = op_client.get(f"/api/tasks/{task_id}/thread")
    assert thread_http.status_code == 200
    cf_entries = [e for e in thread_http.json()["entries"] if e.get("kind") == "chat_fragment"]
    assert [e["entry_id"] for e in cf_entries] == [
        f"cf_{AGENT_1}_fr_01",
        f"cf_{AGENT_2}_fr_01",
        f"cf_{AGENT_1}_fr_02",
    ]
    assert cf_entries[0]["cores"] == [core_a]
    assert isinstance(cf_entries[0]["session_id"], str) and len(cf_entries[0]["session_id"]) > 0
    assert cf_entries[0]["highlights"]["work"]["files"] == ["timetable/midnight.py"]

    # P10 assertion: all HTTP GETs and same-chat MCP reads above created/modified ZERO files, dirs, or lockfiles!
    assert _disk_snapshot(data_root) == snap_before_reads

    # Cross-chat MCP read via `chat` parameter (`tr1` reading `AGENT_2`, which records zero-text operational
    # bypass telemetry under `projects/<p>/memory/`), while `agent_id` is refused as STAMPED.
    other_mem = tr1.call("chat_memory", {"chat": AGENT_2, "depth": "quotes"})
    assert other_mem["agent_id"] == AGENT_2
    assert len(other_mem["fragments"]) == 1
    with pytest.raises(mcp.ApiError, match="agent_id is stamped"):
        tr1.call("chat_memory", {"agent_id": AGENT_2})

    thread_mcp = tr1.call("task_thread", {"id": task_id})
    assert len([e for e in thread_mcp["entries"] if e.get("kind") == "chat_fragment"]) == 3

    # Non-telemetry files (every chat folder, CSV ledger, settings) remain 100% untouched by MCP reads!
    assert {
        k: v for k, v in _disk_snapshot(data_root).items()
        if not chatstore.is_project_memory_file(k.split(":", 1)[1])
    } == {
        k: v for k, v in snap_before_reads.items()
        if not chatstore.is_project_memory_file(k.split(":", 1)[1])
    }

    mode = f"/api/chats/{AGENT_2}/memory/mode"
    assert op_client.post(mode, json={"enabled": False}).status_code == 200
    thread = tr1.call("task_thread", {"id": task_id})
    assert [e["entry_id"] for e in thread["entries"] if e["kind"] == "chat_fragment"] == [
        f"cf_{AGENT_1}_fr_01", f"cf_{AGENT_1}_fr_02",
    ]
    before = _disk_snapshot(data_root)
    dashboard = op_client.get(f"/api/tasks/{task_id}/thread").json()
    assert cf_entries == [e for e in dashboard["entries"] if e["kind"] == "chat_fragment"]
    for suffix in ("", "/lineage", "?expand=1/u"):
        url = f"/api/chats/{AGENT_2}/memory{suffix}"
        assert agent_client.get(url).status_code == 409
        assert op_client.get(url).status_code == 200
    marked = op_client.get(f"/api/chats/{AGENT_2}/memory", headers={mcp.VIA_HEADER: mcp.VIA_VALUE})
    assert marked.status_code == 409
    for args in ({"chat": AGENT_2}, {"chat": AGENT_2, "expand": ["fr_01"]}):
        with pytest.raises(mcp.ApiError, match="409:.*memory not transferred: chat memory is off"):
            tr1.call("chat_memory", args)
    assert _disk_snapshot(data_root) == before
    assert op_client.post(mode, json={"enabled": True}).status_code == 200

    # 4. Retrospective `link_fragments` and operator-only `PATCH`.
    r_task2 = op_client.post(
        "/api/tasks",
        json={"project": PROJ_A, "actor": "operator", "title": "Audit CSV ticket export"},
    )
    task_2 = r_task2.json()["metadata"]["id"]
    link_res = tr1.call("chat_mark", {"link_fragments": [{"id": "fr_02", "tasks": [task_2]}]})
    assert link_res["updated_fragments"] == ["fr_02"]

    # Agent cannot call operator PATCH (refused 403, zero writes).
    snap_before_patch_refusal = _disk_snapshot(data_root)
    agent_patch = agent_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_02",
        json={"agent_id": AGENT_1, "importance": 4},
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
    )
    assert agent_patch.status_code == 403
    assert _disk_snapshot(data_root) == snap_before_patch_refusal

    # Operator PATCH succeeds and validates cores.
    bad_op_patch = op_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_02",
        json={"cores": ["cr_missing000"]},
    )
    assert bad_op_patch.status_code == 422
    good_op_patch = op_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_02",
        json={"importance": 1, "turns": [3, 4], "tasks": [task_2], "cores": [core_a]},
    )
    assert good_op_patch.status_code == 200
    patched_frag = good_op_patch.json()["fragment"]
    assert patched_frag["importance"] == 2
    assert patched_frag["weight_override"] == 1
    assert patched_frag["importance_effective"] == 1
    assert patched_frag["memory_weight"] == 1
    assert patched_frag["turns"] == [3, 4]
    assert patched_frag["tasks"] == [task_2]


def test_p10_get_on_uninitialized_chat_creates_no_memory_folder_or_lock(synth_env) -> None:
    """P10: reading chat memory or task thread when `memory/` does not exist yet creates nothing on disk."""
    op_client, _agent_client, data_root, _ = synth_env
    chat_folder = chatstore.folder(data_root, PROJ_A, AGENT_1)
    assert not (chat_folder / "memory").exists()

    before = _disk_snapshot(data_root)
    r = op_client.get(f"/api/chats/{AGENT_1}/memory", params={"depth": "highlights", "include_markup": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["topics"] == [] and body["fragments"] == []
    assert body["coverage"]["total_turns"] == 4
    assert not (chat_folder / "memory").exists()
    assert _disk_snapshot(data_root) == before


def test_watcher_positional_ignore_only_ignores_chat_memory_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`DebouncedHandler.on_any_event` ignores `projects/<p>/chats/<a>/memory/*` but fires on a project named `memory`."""
    root = tmp_path / "data"
    chat_dir = chatstore.folder(root, PROJ_A, AGENT_1)
    mem_dir = chat_dir / "memory"
    chat_mem_file = mem_dir / "markup.json"
    chat_frags_file = mem_dir / "fragments.json"
    chat_tmp_file = mem_dir / ".markup-1.tmp"
    chat_md_file = chat_dir / "chat.md"
    project_named_memory = chatstore.folder(root, "memory", AGENT_1) / "chat.md"
    note_memory_folder = chatstore.project_dir(root, PROJ_A) / "notes" / "memory" / "note.md"

    assert DebouncedHandler._relevant(str(chat_mem_file), root) is False
    assert DebouncedHandler._relevant(str(chat_frags_file), root) is False
    assert DebouncedHandler._relevant(str(chat_md_file), root) is True
    assert DebouncedHandler._relevant(str(project_named_memory), root) is True
    assert DebouncedHandler._relevant(str(note_memory_folder), root) is True

    # Exercise real `DebouncedHandler.on_any_event` with a deterministic fake Timer (0 wall-clock assertions!).
    timers: list[Any] = []

    class _FakeTimer:
        def __init__(self, interval: float, fn: Any) -> None:
            self.interval = interval
            self.fn = fn
            self.daemon = False
            self.started = False
            self.cancelled = False
            timers.append(self)

        def start(self) -> None:
            self.started = True

        def cancel(self) -> None:
            self.cancelled = True

    monkeypatch.setattr(watcher_mod.threading, "Timer", _FakeTimer)

    rebuilds: list[int] = []
    told: list[str] = []
    handler = DebouncedHandler(
        lambda: rebuilds.append(1),
        delay_ms=15,
        root=root,
        on_event=lambda p, folder=None: told.append(f"{folder or 'file'}:{p}"),
    )
    try:
        handler.on_any_event(DirCreatedEvent(str(mem_dir)))
        handler.on_any_event(FileCreatedEvent(str(chat_mem_file)))
        handler.on_any_event(FileModifiedEvent(str(chat_frags_file)))
        handler.on_any_event(FileMovedEvent(str(chat_tmp_file), str(chat_mem_file)))
        assert timers == [] and told == [] and rebuilds == [], (
            "events inside projects/<p>/chats/<a>/memory/ must never schedule a timer or notify ViewStore"
        )

        # Control: a project whose code is literally `memory` MUST schedule and fire rebuild!
        handler.on_any_event(FileCreatedEvent(str(project_named_memory)))
        assert len(timers) == 1 and timers[0].started is True and timers[0].cancelled is False
        assert len(told) == 1
        timers[0].fn()
        assert len(rebuilds) == 1
    finally:
        handler.close()


def test_chat_memory_settings_group_and_corridor_validation(synth_env) -> None:
    """`GET /api/settings` exposes `Chat memory` with `memory.enabled=False`; inverted min/max is refused."""
    op_client, _agent_client, _data_root, _ = synth_env
    r = op_client.get("/api/settings")
    assert r.status_code == 200
    payload = r.json()
    groups = {g["name"]: g["settings"] for g in payload["groups"]}
    assert "Chat memory" in groups
    chat_mem_specs = {s["key"]: s for s in groups["Chat memory"]}
    assert len(chat_mem_specs) == len(chatmarkup_core.MEMORY_SETTING_DEFINITIONS)
    assert chat_mem_specs["memory.enabled"]["value"] is False
    assert chat_mem_specs["memory.log_pct"]["value"] == 5

    # Valid update works.
    ok = op_client.post(
        "/api/settings",
        json={"values": {"memory.enabled": True, "memory.user_pct_min": 25, "memory.user_pct_max": 75}},
    )
    assert ok.status_code == 200
    updated_groups = {g["name"]: g["settings"] for g in op_client.get("/api/settings").json()["groups"]}
    updated_mem = {s["key"]: s["value"] for s in updated_groups["Chat memory"]}
    assert updated_mem["memory.enabled"] is True
    assert updated_mem["memory.user_pct_min"] == 25

    # Inverted corridor (`min > max`) is rejected with 422.
    bad = op_client.post(
        "/api/settings",
        json={"values": {"memory.user_pct_min": 85, "memory.user_pct_max": 30}},
    )
    assert bad.status_code == 422
    bad_log = op_client.post(
        "/api/settings",
        json={"values": {"memory.log_min_chars": 900, "memory.log_max_chars": 300}},
    )
    assert bad_log.status_code == 422


def test_backup_restore_and_chatmove_preserve_chat_memory(synth_env) -> None:
    """`backup` + `restore` and `move-chat` carry `chats/<agent>/memory/*` cleanly."""
    op_client, agent_client, data_root, _backup_root = synth_env
    chat_folder_a = chatstore.folder(data_root, PROJ_A, AGENT_1)
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)

    chatmarkup_core.record_turn_markup(chat_folder_a, 1, "Вопрос про бэкап", "Ответ про бэкап\n#u(4; 1)\n#a(3; 1)\n")
    tr1.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1, 2], "importance": 4, "log": "Проверили сохранность памяти чата."}]},
    )

    # 1. Take manual backup, wipe `memory/fragments.json`, restore backup, and verify memory is back.
    b_run = op_client.post("/api/backup/run", json={"kind": "manual", "label": "before-wipe"})
    assert b_run.status_code == 200, b_run.text
    archive_name = b_run.json()["archive"]["name"]

    (chat_folder_a / "memory" / "fragments.json").unlink()
    assert op_client.get(f"/api/chats/{AGENT_1}/memory").json()["fragments"] == []

    b_rest = op_client.post(f"/api/backup/{archive_name}/restore", json={"confirm": archive_name})
    assert b_rest.status_code == 200, b_rest.text
    restored_mem = op_client.get(f"/api/chats/{AGENT_1}/memory", params={"include_markup": 1}).json()
    assert len(restored_mem["fragments"]) == 1
    assert restored_mem["fragments"][0]["log"] == "Проверили сохранность памяти чата."
    assert "1" in restored_mem["markup_by_turn"]

    # 2. Join PROJ_B, age chat mtimes past QUIET_S (60s), move chat to PROJ_B, and verify memory at PROJ_B.
    join_r = op_client.post(f"/api/agents/{AGENT_1}/membership", json={"op": "join", "project": PROJ_B})
    assert join_r.status_code == 200, join_r.text

    old_ts = time.time() - 180
    for p in chat_folder_a.rglob("*"):
        if p.is_file():
            os.utime(p, (old_ts, old_ts))

    move_r = op_client.post(f"/api/agents/{AGENT_1}/move-chat", json={"to": PROJ_B})
    assert move_r.status_code == 200, move_r.text

    moved_folder = chatstore.folder(data_root, PROJ_B, AGENT_1)
    assert (moved_folder / "memory" / "fragments.json").is_file()
    assert (moved_folder / "memory" / "topics.json").is_file()
    assert (moved_folder / "memory" / "markup.json").is_file()

    moved_mem = op_client.get(f"/api/chats/{AGENT_1}/memory", params={"include_markup": 1})
    assert moved_mem.status_code == 200
    assert moved_mem.json()["project"] == PROJ_B
    assert len(moved_mem.json()["fragments"]) == 1


def test_chatmarkup_core_critic_regressions_lock_corruption_tail_ambiguous_m_and_indent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions for all 5 `chatmarkup_core` invariants:
    1) `check_pre_turn_reminder` strictly read->decide->write under `memory_lock` (`held=False` -> `""`, no rollback);
    2) `read_json_strict` / `MemoryStorageError` preserves damaged `markup.json` and `fragments.json` (409 on HTTP);
    3) `extract_question_tail` bounds long single-paragraph tails to <=600 chars and keeps questions before option lists;
    4) unlabelled `#m(...)` with 2+ incoming messages refuses to guess a source message;
    5) leading horizontal indentation on prompts/replies keeps exact 1:1 slice coordinates with `parse_chat_turns`.
    """
    # (3) Bounded tail on huge 12007-char paragraph + question before numbered option list without '?'.
    tail_huge = chatmarkup_core.extract_question_tail("слово " * 2000 + "Почему?", [[0, 5]])
    assert tail_huge.endswith("Почему?")
    assert 0 < len(tail_huge) <= chatmarkup_core.MAX_QUESTION_TAIL_CHARS

    tail_choices = chatmarkup_core.extract_question_tail("Как выбрать?\n\n1) А\n2) Б")
    assert "Как выбрать?" in tail_choices and "1) А\n2) Б" in tail_choices

    # (4) Ambiguous `#m(3; 1)` with 2 incoming messages records nothing, whereas explicit `#m(msg_b; 3; 1)` resolves msg_b.
    two_msgs = [
        {"id": "msg_a", "text": "Первое входящее сообщение."},
        {"id": "msg_b", "text": "Второе входящее сообщение."},
    ]
    ambig = chatmarkup_core.strip_and_parse_agent_reply("Ок.\n#m(3; 1)", "Промпт", two_msgs)
    assert ambig["m"] == []
    assert ambig["clean_agent_text"] == "Ок."

    explicit = chatmarkup_core.strip_and_parse_agent_reply("Ок.\n#m(msg_b; 3; 1)", "Промпт", two_msgs)
    assert len(explicit["m"]) == 1 and explicit["m"][0]["msg_id"] == "msg_b"

    # (5) Leading spaces on both user and agent messages keep exact coordinate slices after chat.md round-trip.
    u_indent = "    if window > 0:\n        return clamp_utc(window)"
    a_indent = "    applied_utc = True\n    verify_midnight()"
    u_start = u_indent.index("clamp_utc") + 1
    u_end = len(u_indent)
    a_start = a_indent.index("verify_midnight") + 1
    a_end = len(a_indent)
    make_chat(tmp_path, PROJ_A, AGENT_1, [("2026-11-10T11:00:00", u_indent, a_indent)])
    chat_dir = chatstore.folder(tmp_path, PROJ_A, AGENT_1)
    rec = chatmarkup_core.record_turn_markup(
        chat_dir, 1, u_indent, f"{a_indent}\n#u(4; {u_start},{u_end})\n#a(3; {a_start},{a_end})\n"
    )
    parsed_turns = chatmarkup_core.parse_chat_turns(chat_dir / "chat.md")
    ur0, ur1 = rec["u"]["entries"][0]["ranges"][0]
    ar0, ar1 = rec["a"]["entries"][0]["ranges"][0]
    assert parsed_turns[0]["user"][ur0:ur1] == "clamp_utc(window)"
    assert parsed_turns[0]["agent"][ar0:ar1] == "verify_midnight()"

    # (1) `check_pre_turn_reminder` returns `""` when lock times out (`held=False`) and never rolls cooldown backwards.
    make_chat(
        tmp_path,
        PROJ_A,
        AGENT_2,
        [(f"2026-11-10T11:0{i}:00", f"Запрос {i} " * 12, f"Ответ {i} " * 12) for i in range(1, 7)],
    )
    chat_dir_2 = chatstore.folder(tmp_path, PROJ_A, AGENT_2)
    (tmp_path / "settings.json").write_text(
        '{"memory": {"enabled": true, "grace_turns": 4, "unmarked_turns_limit": 3}}',
        encoding="utf-8",
    )
    from contextlib import contextmanager

    @contextmanager
    def _busy_lock(_folder: Path, timeout_s: float | None = None):
        yield False

    with monkeypatch.context() as mp:
        mp.setattr(chatmarkup_core, "memory_lock", _busy_lock)
        assert chatmarkup_core.check_pre_turn_reminder(chat_dir_2, tmp_path, 7) == ""
    assert not (chat_dir_2 / "memory" / "reminder_state.json").exists()

    fired = chatmarkup_core.check_pre_turn_reminder(chat_dir_2, tmp_path, 7)
    assert "[SP Memory]" in fired
    # Out-of-order older turn (turn 6 after turn 7) must neither fire nor roll `last_reminded_turn` back from 7!
    assert chatmarkup_core.check_pre_turn_reminder(chat_dir_2, tmp_path, 6) == ""
    state_after = chatmarkup_core.read_json_strict(chat_dir_2 / "memory" / "reminder_state.json")
    assert state_after["last_reminded_turn"] == 7

    # (2) Corrupt `markup.json` raises `MemoryStorageError` and leaves damaged bytes untouched (no history wipe).
    markup_file = chat_dir / "memory" / "markup.json"
    damaged_bytes = b'{"by_turn": {"1": '
    markup_file.write_bytes(damaged_bytes)
    with pytest.raises(chatmarkup_core.MemoryStorageError):
        chatmarkup_core.record_turn_markup(chat_dir, 2, "Новый ход", "Ответ\n#u(3; 1)")
    assert markup_file.read_bytes() == damaged_bytes

    # HTTP `POST /mark` on a chat with damaged `fragments.json` answers 409 Conflict without overwriting it.
    frag_file = chat_dir_2 / "memory" / "fragments.json"
    damaged_frags = b'{"seq": 1, "items": ['
    frag_file.write_bytes(damaged_frags)
    app = create_app(data_root=tmp_path, watch=False, run_monitor=False)
    with TestClient(app) as c:
        c.cookies.clear()
        r_409 = c.post(
            f"/api/chats/{AGENT_2}/memory/mark",
            json={"agent_id": AGENT_2, "mark": [{"topic": "new", "turns": [1], "importance": 2, "log": "Не затереть."}]},
            headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
        )
        assert r_409.status_code == 409
    assert frag_file.read_bytes() == damaged_frags


def test_suppressed_tags_double_hash_loud_and_mute_do_not_trigger_or_exclude_ratio(tmp_path: Path) -> None:
    """`##vision`, `###now ... #vision`, and `#mute ... #vision` are suppressed by `command_text`
    and must neither produce operator tags nor exclude turns from the highlight ratio window,
    whereas active `#vision` (and `###vision`) does both."""
    assert chatmarkup_core.detect_operator_tags("Фиксируем образ продукта #vision") == ["vision"]
    assert chatmarkup_core.detect_operator_tags("###vision главный образ, а #decision заглушён") == ["vision"]
    assert chatmarkup_core.detect_operator_tags("Экранированный ##vision в тексте") == []
    assert chatmarkup_core.detect_operator_tags("###now сделай задачу, где упоминается #vision и #important") == []
    assert chatmarkup_core.detect_operator_tags("#mute цитирую чужой #vision и #important") == []

    # Ratio window test (`markup_window_turns = 2`, `user_pct_min = 20`):
    # Two >200-char turns with tiny <5% `#u` highlight (`1,4`) and SUPPRESSED tags (`##vision` and `###now ... #vision`)
    # MUST still count in the ratio window and trigger a `#u` ratio warning!
    agent_sup = "cc-synth-suppressed"
    u1 = ("Длинное сообщение оператора без реального тега ##vision " * 6).strip()
    u2 = ("###now длинное сообщение оператора где #vision заглушён " * 6).strip()
    a_fill = ("Развёрнутый ответ агента для проверки окна пропорций. " * 6).strip()
    make_chat(
        tmp_path,
        PROJ_A,
        agent_sup,
        [
            ("2026-11-10T12:01:00", u1, a_fill),
            ("2026-11-10T12:02:00", u2, a_fill),
        ],
    )
    sup_dir = chatstore.folder(tmp_path, PROJ_A, agent_sup)
    (tmp_path / "settings.json").write_text(
        '{"memory": {"enabled": true, "grace_turns": 2, "markup_window_turns": 2, "markup_min_chars": 200, "user_pct_min": 20}}',
        encoding="utf-8",
    )
    chatmarkup_core.record_turn_markup(sup_dir, 1, u1, a_fill + "\n#u(3; 1,4)\n#a(3; 1)\n")
    chatmarkup_core.record_turn_markup(sup_dir, 2, u2, a_fill + "\n#u(3; 1,4)\n#a(3; 1)\n")
    warn_sup = chatmarkup_core.check_pre_turn_reminder(sup_dir, tmp_path, 3)
    assert "Доля выделений #u" in warn_sup, f"suppressed tags must NOT exclude turns from ratio check: {warn_sup!r}"

    # Conversely, an active `#vision` tag DOES exclude its turn from the 2-turn ratio window, so <2 samples remain -> no warning!
    agent_act = "cc-synth-active-tag"
    u_act = ("Длинное сообщение оператора с настоящим тегом #vision " * 6).strip()
    make_chat(
        tmp_path,
        PROJ_A,
        agent_act,
        [
            ("2026-11-10T12:05:00", u1, a_fill),
            ("2026-11-10T12:06:00", u_act, a_fill),
        ],
    )
    act_dir = chatstore.folder(tmp_path, PROJ_A, agent_act)
    chatmarkup_core.record_turn_markup(act_dir, 1, u1, a_fill + "\n#u(3; 1,4)\n#a(3; 1)\n")
    chatmarkup_core.record_turn_markup(act_dir, 2, u_act, a_fill + "\n#u(3; 1,4)\n#a(3; 1)\n")
    warn_act = chatmarkup_core.check_pre_turn_reminder(act_dir, tmp_path, 3)
    assert "Доля выделений #u" not in warn_act


def test_round2_p33_fault_between_topics_and_fragments_and_patch_damaged_topics(
    synth_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P33 crash-consistency: fault after writing `topics.json` before `fragments.json` leaves a
    consistent snapshot for P10 readers via `.pending_write.json`, and retrying the same `request_id`
    heals disk and returns `existing: True` without altering earlier fragments' inherited `tasks`.
    Also verifies `PATCH` with corrupt `topics.json` fails 409 BEFORE touching `fragments.json`."""
    op_client, agent_client, data_root, _ = synth_env
    chat_dir = chatstore.folder(data_root, PROJ_A, AGENT_1)
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)

    r_task = op_client.post(
        "/api/tasks",
        json={"project": PROJ_A, "actor": "operator", "title": "Check P33 batch crash recovery"},
    )
    assert r_task.status_code == 201
    task_a = r_task.json()["metadata"]["id"]

    # Seed `tp_01` with `tasks: []` via `fr_01`.
    seed = tr1.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1], "importance": 2, "log": "Стартовый фрагмент без задач."}]},
    )
    assert seed["created_topics"] == ["tp_01"] and seed["created_fragments"] == ["fr_01"]

    # Batch on `tp_01`: `fr_02` omits `tasks` (must stay `[]` since `tp_01.tasks` is `[]` at start of batch),
    # then `fr_03` attaches `tasks: [task_a]`. Inject fault right when writing `fragments.json` AFTER `topics.json`!
    batch_payload = {
        "request_id": "req-p33-batch-01",
        "mark": [
            {"topic": "tp_01", "turns": [2], "importance": 3, "log": "Второй фрагмент без задач в начале батча."},
            {"topic": "tp_01", "turns": [4], "importance": 3, "log": "Третий фрагмент привязывает задачу.", "tasks": [task_a]},
        ],
    }
    real_write = chatmarkup_core.atomic_write_json

    def _fault_on_fragments(path: Path, data: dict[str, Any]) -> None:
        if Path(path).name == chatmarkup_core.FRAGMENTS_FILENAME:
            raise OSError("simulated power loss between topics.json and fragments.json")
        real_write(path, data)

    with monkeypatch.context() as mp:
        mp.setattr(chatmarkup_core, "atomic_write_json", _fault_on_fragments)
        with pytest.raises((OSError, mcp.ApiError)):
            tr1.call("chat_mark", batch_payload)

    mem_dir = chat_dir / "memory"
    assert (mem_dir / ".pending_write.json").is_file()
    # On disk, topics.json already got `[task_a]`, while fragments.json still has only `[fr_01]`.
    assert chatmarkup_core.read_json_strict(mem_dir / "topics.json")["items"][0]["tasks"] == [task_a]
    assert [x["id"] for x in chatmarkup_core.read_json_strict(mem_dir / "fragments.json")["items"]] == ["fr_01"]

    # P10 pure GET during crash window reads consistent snapshot in memory (0 disk writes!).
    snap_mid_crash = _disk_snapshot(data_root)
    mid_view = op_client.get(f"/api/chats/{AGENT_1}/memory").json()
    assert [f["id"] for f in mid_view["fragments"]] == ["fr_01", "fr_02", "fr_03"]
    assert mid_view["fragments"][1]["tasks"] == []
    assert mid_view["fragments"][2]["tasks"] == [task_a]
    mid_thread = op_client.get(f"/api/tasks/{task_a}/thread").json()
    assert [e["fragment_id"] for e in mid_thread["entries"] if e.get("kind") == "chat_fragment"] == ["fr_03"]
    assert _disk_snapshot(data_root) == snap_mid_crash

    # Retry with the SAME `request_id` heals disk, unlinks `.pending_write.json`, returns `existing: True`,
    # and keeps `fr_02.tasks == []` (no drift from mutated `tp_01.tasks`!).
    retried = tr1.call("chat_mark", batch_payload)
    assert retried["existing"] is True
    assert retried["created_fragments"] == ["fr_02", "fr_03"]
    assert not (mem_dir / ".pending_write.json").exists()
    healed_view = op_client.get(f"/api/chats/{AGENT_1}/memory").json()
    assert [f["id"] for f in healed_view["fragments"]] == ["fr_01", "fr_02", "fr_03"]
    assert healed_view["fragments"][1]["tasks"] == []
    assert healed_view["fragments"][2]["tasks"] == [task_a]

    # Corrupt `topics.json` before operator `PATCH` -> 409 Conflict with `fragments.json` untouched!
    frags_bytes_before = (mem_dir / "fragments.json").read_bytes()
    damaged_topics = b'{"seq": 1, "items": ['
    (mem_dir / "topics.json").write_bytes(damaged_topics)
    r_patch_409 = op_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_03",
        json={"importance": 4},
    )
    assert r_patch_409.status_code == 409
    assert (mem_dir / "fragments.json").read_bytes() == frags_bytes_before
    assert (mem_dir / "topics.json").read_bytes() == damaged_topics


def test_round2_explicit_detach_patch_empty_tasks_and_cores(synth_env) -> None:
    """Operator `PATCH {"tasks": [], "cores": []}` explicitly detaches a fragment from a single-task/core
    topic (disappearing from `GET /memory` links and `Task Thread`), and detaching all fragments clears
    the topic so subsequent fragments do not re-inherit the removed task/core."""
    op_client, agent_client, data_root, _ = synth_env
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)

    task_id = op_client.post(
        "/api/tasks",
        json={"project": PROJ_A, "actor": "operator", "title": "Detachable schedule task"},
    ).json()["metadata"]["id"]
    core_id = tr1.call(
        "core_new",
        {"name": "Detachable core", "type": "internals", "text": "Synthetic core for detach check"},
    )["core"]["id"]

    tr1.call(
        "chat_mark",
        {
            "mark": [
                {
                    "topic": "new:det",
                    "turns": [1],
                    "importance": 3,
                    "log": "Первый фрагмент с привязкой к задаче и ядру.",
                    "tasks": [task_id],
                    "cores": [core_id],
                },
                {
                    "topic": "new:det",
                    "turns": [2],
                    "importance": 3,
                    "log": "Второй фрагмент унаследовал задачу и ядро от топика.",
                },
            ]
        },
    )

    # Detach `fr_02` only -> `fr_01` stays attached, `fr_02` becomes `[]` and leaves Task Thread!
    p1 = op_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_02",
        json={"tasks": [], "cores": []},
    )
    assert p1.status_code == 200
    assert p1.json()["fragment"]["tasks"] == []
    assert p1.json()["fragment"]["cores"] == []

    mem_after_1 = op_client.get(f"/api/chats/{AGENT_1}/memory").json()
    by_id_1 = {f["id"]: f for f in mem_after_1["fragments"]}
    assert by_id_1["fr_01"]["tasks"] == [task_id] and by_id_1["fr_01"]["cores"] == [core_id]
    assert by_id_1["fr_02"]["tasks"] == [] and by_id_1["fr_02"]["cores"] == []

    th_1 = op_client.get(f"/api/tasks/{task_id}/thread").json()
    assert [e["fragment_id"] for e in th_1["entries"] if e.get("kind") == "chat_fragment"] == ["fr_01"]

    # Detach `fr_01` too -> `tp_01` union becomes `[]`, Task Thread empties, and new `fr_03` inherits nothing!
    p2 = op_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_01",
        json={"tasks": [], "cores": []},
    )
    assert p2.status_code == 200
    mem_after_2 = op_client.get(f"/api/chats/{AGENT_1}/memory").json()
    assert mem_after_2["topics"][0]["tasks"] == []
    assert mem_after_2["topics"][0]["cores"] == []
    th_2 = op_client.get(f"/api/tasks/{task_id}/thread").json()
    assert [e for e in th_2["entries"] if e.get("kind") == "chat_fragment"] == []

    tr1.call(
        "chat_mark",
        {"mark": [{"topic": "tp_01", "turns": [4], "importance": 2, "log": "Третий фрагмент после полной отвязки."}]},
    )
    mem_after_3 = op_client.get(f"/api/chats/{AGENT_1}/memory").json()
    fr3 = next(f for f in mem_after_3["fragments"] if f["id"] == "fr_03")
    assert fr3["tasks"] == [] and fr3["cores"] == []


def test_round2_nonexistent_turns_unicode_superscript_and_empty_mark_refuse_zero_writes(synth_env) -> None:
    """Nonexistent turn numbers (`999`), non-ASCII digits (`²`), and empty `mark: []` are refused 422
    before creating `memory/` or touching disk."""
    op_client, agent_client, data_root, _ = synth_env
    chat_dir = chatstore.folder(data_root, PROJ_A, AGENT_1)
    assert not (chat_dir / "memory").exists()
    before = _disk_snapshot(data_root)

    invalid_mark_bodies = [
        {"agent_id": AGENT_1, "mark": []},
        {"agent_id": AGENT_1, "skipped_turns": []},
        {"agent_id": AGENT_1, "link_fragments": []},
        {"agent_id": AGENT_1, "mark": [{"topic": "new", "turns": [999], "importance": 2, "log": "Нет хода 999."}]},
        {"agent_id": AGENT_1, "mark": [{"topic": "new", "turns": "1-999", "importance": 2, "log": "Диапазон за концом."}]},
        {"agent_id": AGENT_1, "mark": [{"topic": "new", "turns": "²", "importance": 2, "log": "Юникод степень."}]},
        {"agent_id": AGENT_1, "mark": [{"topic": "new", "turns": "1-²", "importance": 2, "log": "Юникод в диапазоне."}]},
        {"agent_id": AGENT_1, "skipped_turns": [999]},
    ]
    for bad_body in invalid_mark_bodies:
        resp = agent_client.post(
            f"/api/chats/{AGENT_1}/memory/mark",
            json=bad_body,
            headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
        )
        assert resp.status_code == 422, f"expected 422 for {bad_body}, got {resp.status_code}: {resp.text}"

    assert not (chat_dir / "memory").exists()
    assert _disk_snapshot(data_root) == before

    # Create one valid fragment, then verify operator PATCH also rejects nonexistent turns and `²` with 0 writes.
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)
    tr1.call("chat_mark", {"mark": [{"topic": "new", "turns": [1], "importance": 2, "log": "Базовый фрагмент."}]})
    snap_after_valid = _disk_snapshot(data_root)
    for bad_patch in ({"turns": [999]}, {"turns": "1-²"}, {"turns": "²"}):
        pr = op_client.patch(f"/api/chats/{AGENT_1}/memory/fragments/fr_01", json=bad_patch)
        assert pr.status_code == 422
    assert _disk_snapshot(data_root) == snap_after_valid


def test_round2_dual_directions_question_tail_on_gt_and_quotes_strictly_high_weight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies:
    1) Both `<` and `>` on one message (`#u(<4; 1)` + `#u(>3; 2)`) emit 2 items in `paired_contexts`;
    2) `>` preserves unhighlighted trailing question on both the source message and a target reply;
    3) `quotes` emits strictly weight 3–4 ranges (a 99%-length `#u(<1; 1)` + 1%-length `#u(4; 2)` does NOT
       leak weight-1 text or `<1` paired context into `quotes`)."""
    data_root = tmp_path / "dual-data"
    data_root.mkdir()
    (data_root / "settings.json").write_text('{"memory": {"enabled": true}}\n', encoding="utf-8")
    monkeypatch.setenv("SP_EXAMPLES", "0")
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)

    agent_dual = "cc-synth-dual"
    long_bg = ("Фоновый технический лог синхронизации вагонов без ключевых решений. " * 8).strip()
    short_key = "Ключевой вывод: лимит буфера ровно 512."
    turns = [
        (
            "2026-11-10T14:00:00",
            "Проверь расписание ночного окна.",
            "Проверил ночное окно на стенде.\n\nПодтверждаешь переход на интервал 15 минут?",
        ),
        (
            "2026-11-10T14:05:00",
            "Подтверждаю интервал 15 минут для всех ночных ниток.\n\n"
            "Отдельно нужно решить границу технологического окна на узловой станции, "
            "потому что сейчас дежурная смена перекрывается с утренней подачей составов "
            "и диспетчеру не хватает десяти минут запаса на манёвры.\n\n"
            "Сдвигаем закрытие окна на 03:30?",
            "Сдвиг на 03:30 безопасен по графику депо.\n\n"
            "Проверил пересечения с пригородными рейсами.\n\n"
            "Фиксируем 03:30 в конфиге?",
        ),
        (
            "2026-11-10T14:10:00",
            f"{long_bg}\n\n{short_key}",
            "Зафиксировал лимит 512 и закрытие окна в 03:30.",
        ),
    ]
    make_chat(data_root, PROJ_A, agent_dual, turns, session_ref="sess-dual")
    chat_dir = chatstore.folder(data_root, PROJ_A, agent_dual)
    parsed = {t["turn"]: t for t in chatmarkup_core.parse_chat_turns(chat_dir / "chat.md")}

    chatmarkup_core.record_turn_markup(chat_dir, 1, parsed[1]["user"], parsed[1]["agent"] + "\n#u(2; 1)\n#a(3; 1)\n")
    # Turn 2 user has BOTH `<4` on para 1 AND `>3` on para 2 (while para 3 has the trailing question!).
    chatmarkup_core.record_turn_markup(
        chat_dir, 2, parsed[2]["user"], parsed[2]["agent"] + "\n#u(<4; 1)\n#u(>3; 2)\n#a(3; 1)\n"
    )
    # Turn 3 user has 90%+ text at weight 1 with `<1`, and tiny conclusion at weight 4 without arrow!
    chatmarkup_core.record_turn_markup(
        chat_dir, 3, parsed[3]["user"], parsed[3]["agent"] + "\n#u(<1; 1)\n#u(4; 2)\n#a(3; 1)\n"
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        op_client.cookies.set(*operator_cookie(app))
        agent_client = TestClient(app)
        agent_client.cookies.clear()
        tr = _translator_for(agent_client, data_root, agent_id=agent_dual)
        tr.call(
            "chat_mark",
            {"mark": [{"topic": "new", "turns": [1, 2, 3], "importance": 4, "log": "Согласовали интервал, окно 03:30 и буфер 512."}]},
        )

        hl_frag = op_client.get(f"/api/chats/{agent_dual}/memory", params={"depth": "highlights"}).json()["fragments"][0]
        # Check Turn 2 user in BOTH `quotes` and `highlights`:
        q_u2 = next(q for q in hl_frag["quotes"] if q["addr"] == "2/u")
        assert [c["direction"] for c in q_u2["paired_contexts"]] == ["<", ">"]
        assert q_u2["paired_context"] == q_u2["paired_contexts"][0]
        # `<` context pulls Turn 1 agent's question tail; `>` context pulls Turn 2 agent's question tail!
        assert "Подтверждаешь переход" in q_u2["paired_contexts"][0]["question_tail"]
        assert "Фиксируем 03:30" in q_u2["paired_contexts"][1]["question_tail"]
        # And Turn 2 user's OWN unhighlighted trailing question (para 3) was preserved in its quotes!
        assert any("Сдвигаем закрытие окна на 03:30?" in s for s in q_u2["quotes"])

        # Check Turn 3 user: `highlights` has weight-1 text + `<` context, whereas `quotes` has ONLY weight-4!
        h_u3 = next(m for m in hl_frag["highlights"]["messages"] if m["addr"] == "3/u")
        assert [c["direction"] for c in h_u3["paired_contexts"]] == ["<"]
        assert any("Фоновый технический лог" in s for s in h_u3["quotes"])

        q_u3 = next(q for q in hl_frag["quotes"] if q["addr"] == "3/u")
        assert q_u3["quotes"] == [short_key]
        assert all("Фоновый технический лог" not in s for s in q_u3["quotes"])
        assert q_u3["paired_contexts"] == []
        assert q_u3["paired_context"] is None


def test_round2_message_provenance_foreign_m_rejected_in_fallback_and_expand(synth_env) -> None:
    """Foreign inter-agent messages (`to_agent != agent_id`) are rejected in live `chat.md` fallback
    and in `expand=msg:...` / `expand=N/m:...`; bare `expand=N/m` refuses when 2+ messages arrived on turn `N`."""
    op_client, agent_client, data_root, _ = synth_env
    chat_dir_1 = chatstore.folder(data_root, PROJ_A, AGENT_1)
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)
    tr2 = _translator_for(agent_client, data_root, agent_id=AGENT_2)

    r_m1 = tr2.call("message", {"to": AGENT_1, "text": "Первое своё письмо."})
    msg_own_1 = str((r_m1.get("message") or r_m1)["id"])
    r_m2 = tr2.call("message", {"to": AGENT_1, "text": "Второе своё письмо."})
    msg_own_2 = str((r_m2.get("message") or r_m2)["id"])
    r_mf = tr1.call("message", {"to": AGENT_2, "text": "Секретное чужое письмо для AGENT_2."})
    msg_foreign = str((r_mf.get("message") or r_mf)["id"])

    # Record turn-scoped incoming provenance for turn 1 of AGENT_1 + valid `#m` markup for both own messages.
    chatmarkup_core.atomic_write_json(
        chat_dir_1 / "memory" / "turn_incoming.json",
        {"by_turn": {"1": [msg_own_1, msg_own_2]}},
    )
    turns = {t["turn"]: t for t in chatmarkup_core.parse_chat_turns(chat_dir_1 / "chat.md")}
    chatmarkup_core.record_turn_markup(
        chat_dir_1,
        1,
        turns[1]["user"],
        turns[1]["agent"] + f"\n#u(3; 1)\n#m({msg_own_1}; 3; 1)\n#m({msg_own_2}; 4; 1)\n#a(3; 1)\n",
        incoming_messages=[
            {"id": msg_own_1, "text": "Первое своё письмо."},
            {"id": msg_own_2, "text": "Второе своё письмо."},
        ],
    )

    # Inject raw unstripped `#m(msg_foreign; 4; 1)` directly into Turn 2 of AGENT_1's `chat.md`
    # (no entry for Turn 2 in `markup.json`, forcing `_build_chat_views` into live `chat.md` fallback!).
    raw_md = (chat_dir_1 / "chat.md").read_text(encoding="utf-8")
    target_line = "Исправил расчёт и добавил проверку смены суток."
    assert target_line in raw_md
    (chat_dir_1 / "chat.md").write_text(
        raw_md.replace(target_line, f"{target_line}\n#u(3; 1)\n#m({msg_foreign}; 4; 1)\n#a(3; 1)"),
        encoding="utf-8",
    )

    tr1.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1, 2], "importance": 4, "log": "Проверка изоляции входящих сообщений."}]},
    )

    view = op_client.get(
        f"/api/chats/{AGENT_1}/memory",
        params={"depth": "highlights", "include_markup": 1},
    ).json()
    assert "m" not in view["markup_by_turn"].get("2", {}), "live fallback must reject unverified foreign #m!"
    frag_hl_addrs = [m["addr"] for m in view["fragments"][0]["highlights"]["messages"]]
    assert f"1/m:{msg_own_1}" in frag_hl_addrs and f"1/m:{msg_own_2}" in frag_hl_addrs
    assert all(msg_foreign not in a for a in frag_hl_addrs)

    # Foreign or wrong-turn or ambiguous `N/m` expand calls are all refused with 422!
    for bad_exp in (f"msg:{msg_foreign}", f"1/m:{msg_foreign}", f"2/m:{msg_own_1}", "1/m", "3/m"):
        r_bad = op_client.get(f"/api/chats/{AGENT_1}/memory", params={"expand": bad_exp})
        assert r_bad.status_code == 422, f"expected 422 for expand={bad_exp}, got {r_bad.status_code}: {r_bad.text}"

    # Explicit own message expands cleanly.
    r_ok = op_client.get(f"/api/chats/{AGENT_1}/memory", params={"expand": f"1/m:{msg_own_2},msg:{msg_own_1}"})
    assert r_ok.status_code == 200
    exp = r_ok.json()["expanded"]
    assert exp[f"1/m:{msg_own_2}"]["text"] == "Второе своё письмо."
    assert exp[f"msg:{msg_own_1}"]["text"] == "Первое своё письмо."


def test_round2_chatmove_memory_lock_and_structural_newer(synth_env, tmp_path: Path) -> None:
    """`move-chat` refuses with 409 when `memory/state.lock` is held, and `chatmove.newer` compares
    rewritten `memory/*.json` (including `.pending_write.json`) structurally."""
    op_client, agent_client, data_root, _ = synth_env
    chat_folder_a = chatstore.folder(data_root, PROJ_A, AGENT_1)
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)

    tr1.call("chat_mark", {"mark": [{"topic": "new", "turns": [1], "importance": 3, "log": "Проверка блокировки переноса."}]})
    assert op_client.post(f"/api/agents/{AGENT_1}/membership", json={"op": "join", "project": PROJ_B}).status_code == 200

    old_ts = time.time() - 180
    for p in chat_folder_a.rglob("*"):
        if p.is_file():
            os.utime(p, (old_ts, old_ts))

    # Holding `memory_lock` blocks `move-chat` with 409 naming `memory/state lock`.
    with chatmarkup_core.memory_lock(chat_folder_a) as held:
        assert held
        r_locked = op_client.post(f"/api/agents/{AGENT_1}/move-chat", json={"to": PROJ_B})
        assert r_locked.status_code == 409
        assert "memory/state lock" in r_locked.json()["detail"]
    assert not chatstore.folder(data_root, PROJ_B, AGENT_1).exists()

    # Structural `chatmove.newer(orig, copy)` comparisons on isolated copies:
    import shutil

    orig = tmp_path / "orig_chat"
    copy = tmp_path / "copy_chat"
    shutil.copytree(chat_folder_a, orig)
    shutil.copytree(chat_folder_a, copy)
    # Simulate copy's rewritten meta.json `project`.
    c_meta = chatmarkup_core.read_json_strict(copy / "meta.json")
    c_meta["project"] = PROJ_B
    chatmarkup_core.atomic_write_json(copy / "meta.json", c_meta)
    assert chatmove.newer(orig, copy) == "same"

    # Additive new fragment in `orig` (without move receipt) -> `"original"`.
    o_frags = chatmarkup_core.read_json_strict(orig / "memory" / "fragments.json")
    o_frags["seq"] = 2
    o_frags["items"].append({"id": "fr_02", "topic": "tp_01", "turns": [2], "importance": 3, "log": "Новый фрагмент в оригинале."})
    chatmarkup_core.atomic_write_json(orig / "memory" / "fragments.json", o_frags)
    assert chatmove.newer(orig, copy) == "original"

    # Extra fragment in `copy` that `orig` lacks -> `"target"`.
    c_frags = chatmarkup_core.read_json_strict(copy / "memory" / "fragments.json")
    c_frags["items"].append({"id": "fr_99", "topic": "tp_01", "turns": [2], "importance": 2, "log": "Только в копии."})
    chatmarkup_core.atomic_write_json(copy / "memory" / "fragments.json", c_frags)
    assert chatmove.newer(orig, copy) == "target"

    # Copy had `.pending_write.json` matching what `orig` already healed onto `topics.json` + `fragments.json` -> `"original"`.
    shutil.rmtree(copy)
    shutil.copytree(orig, copy)
    c_topics = chatmarkup_core.read_json_strict(copy / "memory" / "topics.json")
    c_frags_healed = chatmarkup_core.read_json_strict(copy / "memory" / "fragments.json")
    chatmarkup_core.atomic_write_json(
        copy / "memory" / ".pending_write.json",
        {"topics": c_topics, "fragments": c_frags_healed},
    )
    o_frags["skipped_turns"] = [3]
    chatmarkup_core.atomic_write_json(orig / "memory" / "fragments.json", o_frags)
    assert chatmove.newer(orig, copy) == "original"


def test_round3_lockfree_get_interleaving_and_pending_in_reminder(
    synth_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock-free P10 GET detects mid-read `(topics v1, fragments v2)` and `(topics v2, fragments v1)`
    interleavings via `tx_id` + double `.pending_write.json` checks without creating locks, and
    `check_pre_turn_reminder` reads staged `.pending_write.json` after an interrupted write."""
    op_client, agent_client, data_root, _ = synth_env
    chat_dir = chatstore.folder(data_root, PROJ_A, AGENT_1)
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)

    # Commit v1 (`tp_01`, `fr_01`).
    tr1.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1], "importance": 3, "log": "Поколение v1 в первом топике."}]},
    )

    # 1. Forward interleaving: GET sees no `.pending_write.json`, reads `topics.json` (v1), then a
    # concurrent POST finishes publishing v2 (`tp_02`, `fr_02 -> tp_02`) BEFORE GET reads `fragments.json`!
    real_read_dict = chatmarkup_core.read_json_dict
    interleaved_once = {"done": False}

    def _interleaving_read(path: Path) -> dict[str, Any]:
        res = real_read_dict(path)
        if not interleaved_once["done"] and Path(path).name == chatmarkup_core.TOPICS_FILENAME:
            interleaved_once["done"] = True
            with monkeypatch.context() as inner_mp:
                inner_mp.setattr(chatmarkup_core, "read_json_dict", real_read_dict)
                tr1.call(
                    "chat_mark",
                    {"mark": [{"topic": "new", "turns": [2], "importance": 4, "log": "Поколение v2 в новом топике tp_02."}]},
                )
        return res

    with monkeypatch.context() as mp:
        mp.setattr(chatmarkup_core, "read_json_dict", _interleaving_read)
        r_get = op_client.get(f"/api/chats/{AGENT_1}/memory")
    assert r_get.status_code == 200
    body = r_get.json()
    assert interleaved_once["done"] is True
    topic_ids = {t["id"] for t in body["topics"]}
    assert topic_ids == {"tp_01", "tp_02"}
    assert [f["id"] for f in body["fragments"]] == ["fr_01", "fr_02"]
    assert all(f["topic"] in topic_ids for f in body["fragments"])

    # Confirm P10: remove `state.lock` left by the writer and verify pure GET creates zero `.lock` files!
    mem_dir = chat_dir / "memory"
    (mem_dir / "state.lock").unlink(missing_ok=True)
    snap_before_pure_get = _disk_snapshot(data_root)
    assert op_client.get(f"/api/chats/{AGENT_1}/memory").status_code == 200
    assert not (mem_dir / "state.lock").exists()
    assert _disk_snapshot(data_root) == snap_before_pure_get

    # 2. Reverse interleaving + reminder check: writer crashed after writing `.pending_write.json` + `topics.json` (v3)
    # right after reader's first `.pending_write.json` probe returned `{}`!
    t_v2 = chatmarkup_core.read_json_strict(mem_dir / "topics.json")
    f_v2 = chatmarkup_core.read_json_strict(mem_dir / "fragments.json")
    t_v3 = {
        "seq": 3,
        "tx_id": "tx_v3_staged",
        "items": [*t_v2["items"], {"id": "tp_03", "created_at": "2026-11-10T10:00:00", "tasks": [], "cores": []}],
    }
    f_v3 = {
        **f_v2,
        "seq": 3,
        "tx_id": "tx_v3_staged",
        "skipped_turns": [3],
        "items": [
            *f_v2["items"],
            {
                "id": "fr_03",
                "topic": "tp_03",
                "turns": [4],
                "importance": 3,
                "log": "Поколение v3 покрывает оставшиеся ходы.",
                "tasks": [],
                "tasks_explicit": True,
                "cores": [],
                "cores_explicit": True,
                "work": None,
                "created_at": "2026-11-10T10:00:00",
                "created_by": AGENT_1,
                "git_sha": "",
            },
        ],
    }

    reverse_stage = {"step": 0}

    def _reverse_interleaving_read(path: Path) -> dict[str, Any]:
        name = Path(path).name
        if name == chatmarkup_core.PENDING_WRITE_FILENAME and reverse_stage["step"] == 0:
            reverse_stage["step"] = 1
            # Writer lands `.pending_write.json` and `topics.json` (v3), stopping before `fragments.json`!
            chatmarkup_core.atomic_write_json(
                mem_dir / chatmarkup_core.PENDING_WRITE_FILENAME,
                {"tx_id": "tx_v3_staged", "topics": t_v3, "fragments": f_v3},
            )
            chatmarkup_core.atomic_write_json(mem_dir / "topics.json", t_v3)
            return {}
        return real_read_dict(path)

    with monkeypatch.context() as mp:
        mp.setattr(chatmarkup_core, "read_json_dict", _reverse_interleaving_read)
        r_rev = op_client.get(f"/api/chats/{AGENT_1}/memory")
    assert r_rev.status_code == 200
    rev_body = r_rev.json()
    assert {t["id"] for t in rev_body["topics"]} == {"tp_01", "tp_02", "tp_03"}
    assert [f["id"] for f in rev_body["fragments"]] == ["fr_01", "fr_02", "fr_03"]

    # 3. `check_pre_turn_reminder`: with `.pending_write.json` covering turns 3 & 4 (while `fragments.json` on disk
    # still lacks `fr_03` and `skipped_turns: [3]`), no false unfragmented-turns reminder is emitted!
    turns = {t["turn"]: t for t in chatmarkup_core.parse_chat_turns(chat_dir / "chat.md")}
    for tn in (1, 2, 3, 4):
        chatmarkup_core.record_turn_markup(chat_dir, tn, turns[tn]["user"], turns[tn]["agent"] + "\n#u(3; 1)\n#a(3; 1)\n")
    (data_root / "settings.json").write_text(
        '{"memory": {"enabled": true, "grace_turns": 2, "unfragmented_turns_limit": 2, "unmarked_turns_limit": 2}}',
        encoding="utf-8",
    )
    assert chatmarkup_core.check_pre_turn_reminder(chat_dir, data_root, 5) == ""


def test_round3_chatmove_newer_divergent_edits_and_copy_only_receipt(synth_env) -> None:
    """`chatmove.newer` conservatively returns `'target'` (and `move-chat/abandon` refuses with 409)
    without relying on `updated_at`:
    (a) forward conflict: `copy` added a task link, `original` later set `importance=4, tasks=[]`;
    (b) reverse conflict: `copy` set `importance=4` or `tasks_explicit=True, tasks=[]`, `original` later set `cores=[core_id]`;
    (c) `receipt` present only on `copy`;
    (d) with a valid `.sp-chat-move.json` proving `copy` was untouched since snapshot, `PATCH tasks:[]` on `original` -> `'original'`."""
    import json
    import shutil

    op_client, agent_client, data_root, _ = synth_env
    chat_folder_a = chatstore.folder(data_root, PROJ_A, AGENT_1)
    chat_folder_b = chatstore.folder(data_root, PROJ_B, AGENT_1)
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)

    task_id = op_client.post(
        "/api/tasks",
        json={"project": PROJ_A, "actor": "operator", "title": "Preserve link across stopped move"},
    ).json()["metadata"]["id"]
    core_id = tr1.call(
        "core_new",
        {"name": "Move conflict core", "type": "internals", "text": "Synthetic core for reverse conflict check"},
    )["core"]["id"]

    tr1.call(
        "chat_mark",
        {
            "request_id": "req-shared-base",
            "mark": [{
                "topic": "new",
                "turns": [1],
                "importance": 2,
                "log": "Базовый фрагмент до остановки переноса.",
                "tasks": [task_id],
            }],
        },
    )
    assert op_client.post(f"/api/agents/{AGENT_1}/membership", json={"op": "join", "project": PROJ_B}).status_code == 200

    # Simulate a snapshot-less stopped move leaving both `chat_folder_a` (original) and `chat_folder_b` (copy).
    shutil.copytree(chat_folder_a, chat_folder_b)
    b_meta = chatmarkup_core.read_json_strict(chat_folder_b / "meta.json")
    b_meta["project"] = PROJ_B
    chatmarkup_core.atomic_write_json(chat_folder_b / "meta.json", b_meta)

    # (a) Forward conflict: `copy` keeps `tasks: [task_id]` at 10:00, while `original` later sets `importance: 4, tasks: []` at 10:05!
    c_frags = chatmarkup_core.read_json_strict(chat_folder_b / "memory" / "fragments.json")
    c_frags["items"][0]["updated_at"] = "2026-11-10T10:00:00"
    chatmarkup_core.atomic_write_json(chat_folder_b / "memory" / "fragments.json", c_frags)

    o_frags = chatmarkup_core.read_json_strict(chat_folder_a / "memory" / "fragments.json")
    o_frags["items"][0]["importance"] = 4
    o_frags["items"][0]["tasks"] = []
    o_frags["items"][0]["updated_at"] = "2026-11-10T10:05:00"
    chatmarkup_core.atomic_write_json(chat_folder_a / "memory" / "fragments.json", o_frags)

    assert chatmove.newer(chat_folder_a, chat_folder_b) == "target"
    r_abandon_1 = op_client.post(f"/api/agents/{AGENT_1}/move-chat/abandon", json={"to": PROJ_B})
    assert r_abandon_1.status_code == 409
    assert chat_folder_b.is_dir(), "abandon must NOT delete copy holding a task link absent in original"

    # (b) Reverse conflict: `copy` changed `importance=4` and explicitly detached `tasks=[], tasks_explicit=True` at 10:10,
    # while `original` later modified ONLY `cores=[core_id]` at 10:20 (fresher `updated_at`, still holding `[task_id]`)!
    shutil.rmtree(chat_folder_b)
    shutil.copytree(chat_folder_a, chat_folder_b)
    # Restore base state in both, then apply divergent reverse edits:
    base_frags = chatmarkup_core.read_json_strict(chat_folder_a / "memory" / "fragments.json")
    base_frags["items"][0]["importance"] = 2
    base_frags["items"][0]["tasks"] = [task_id]
    base_frags["items"][0]["tasks_explicit"] = True
    base_frags["items"][0]["cores"] = []
    base_frags["items"][0].pop("updated_at", None)
    chatmarkup_core.atomic_write_json(chat_folder_a / "memory" / "fragments.json", base_frags)
    chatmarkup_core.atomic_write_json(chat_folder_b / "memory" / "fragments.json", base_frags)

    c_rev = chatmarkup_core.read_json_strict(chat_folder_b / "memory" / "fragments.json")
    c_rev["items"][0]["importance"] = 4
    c_rev["items"][0]["tasks"] = []
    c_rev["items"][0]["tasks_explicit"] = True
    c_rev["items"][0]["updated_at"] = "2026-11-10T10:10:00"
    chatmarkup_core.atomic_write_json(chat_folder_b / "memory" / "fragments.json", c_rev)

    o_rev = chatmarkup_core.read_json_strict(chat_folder_a / "memory" / "fragments.json")
    o_rev["items"][0]["cores"] = [core_id]
    o_rev["items"][0]["updated_at"] = "2026-11-10T10:20:00"
    chatmarkup_core.atomic_write_json(chat_folder_a / "memory" / "fragments.json", o_rev)

    assert chatmove.newer(chat_folder_a, chat_folder_b) == "target"
    assert op_client.post(f"/api/agents/{AGENT_1}/move-chat/abandon", json={"to": PROJ_B}).status_code == 409

    # (c) Receipt present ONLY on `copy` (items identical) -> `"target"`!
    chatmarkup_core.atomic_write_json(chat_folder_b / "memory" / "fragments.json", o_rev)
    c_rec_only = chatmarkup_core.read_json_strict(chat_folder_b / "memory" / "fragments.json")
    c_rec_only.setdefault("receipts", {})[f"{AGENT_1}:req-only-on-copy"] = {
        "fingerprint": "fp_copy_only",
        "answer": {"created_fragments": ["fr_01"]},
    }
    chatmarkup_core.atomic_write_json(chat_folder_b / "memory" / "fragments.json", c_rec_only)
    assert chatmove.newer(chat_folder_a, chat_folder_b) == "target"
    assert op_client.post(f"/api/agents/{AGENT_1}/move-chat/abandon", json={"to": PROJ_B}).status_code == 409

    # (d) Real stopped move WITH `.sp-chat-move.json` in `target`: `copy` is untouched since snapshot,
    # while operator runs `PATCH {"tasks": [], "importance": 4}` on `original` -> `"original"`!
    shutil.rmtree(chat_folder_b)
    before_fp = chatmove.fingerprint(chat_folder_a)
    shutil.copytree(chat_folder_a, chat_folder_b)
    b_meta = chatmarkup_core.read_json_strict(chat_folder_b / "meta.json")
    b_meta["project"] = PROJ_B
    chatmarkup_core.atomic_write_json(chat_folder_b / "meta.json", b_meta)
    receipt = {
        "version": 1,
        "move_id": "mv_synth_01",
        "agent": AGENT_1,
        "from": PROJ_A,
        "to": PROJ_B,
        "trash": f"move-{AGENT_1}-mv_synth_01-20261110-100000",
        "turns": chatmove.turns_of(chat_folder_b),
        "before": {k: list(v) for k, v in before_fp.items()},
        "copy": {k: list(v) for k, v in chatmove.fingerprint_bytes(chat_folder_b).items()},
    }
    (chat_folder_b / chatmove.MOVE_RECEIPT).write_text(json.dumps(receipt), encoding="utf-8")
    assert chatmove.newer(chat_folder_a, chat_folder_b) == "same"

    r_op_patch = op_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_01",
        params={"project": PROJ_A},
        json={"tasks": [], "importance": 4},
    )
    assert r_op_patch.status_code == 200
    assert chatmove.newer(chat_folder_a, chat_folder_b) == "original"


def test_round3_quotes_excludes_10pct_low_weight_tail_when_high_weight_is_90pct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When 90% of a message is weight 4 (`>= 85%`) and the trailing 10% is weight 1,
    `highlights` may show `full=True`, but `quotes` must emit strictly the weight-4 span."""
    data_root = tmp_path / "q90-data"
    data_root.mkdir()
    (data_root / "settings.json").write_text('{"memory": {"enabled": true}}\n', encoding="utf-8")
    monkeypatch.setenv("SP_EXAMPLES", "0")
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)

    agent_q = "cc-synth-q90"
    high_90 = ("Критическое архитектурное решение по расчёту интервалов движения поездов. " * 6).strip()
    low_10 = "Мелкая бытовая ремарка в хвосте."
    assert len(high_90) / (len(high_90) + 2 + len(low_10)) >= 0.88

    u_msg = f"{high_90}\n\n{low_10}"
    make_chat(data_root, PROJ_A, agent_q, [("2026-11-10T15:00:00", u_msg, "Принял решение в работу.")])
    chat_dir = chatstore.folder(data_root, PROJ_A, agent_q)
    chatmarkup_core.record_turn_markup(
        chat_dir, 1, u_msg, "Принял решение в работу.\n#u(4; 1)\n#u(1; 2)\n#a(3; 1)\n"
    )

    app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(app) as op_client:
        op_client.cookies.set(*operator_cookie(app))
        agent_client = TestClient(app)
        agent_client.cookies.clear()
        tr = _translator_for(agent_client, data_root, agent_id=agent_q)
        tr.call("chat_mark", {"mark": [{"topic": "new", "turns": [1], "importance": 4, "log": "Проверка 90/10 весов."}]})

        frag = op_client.get(f"/api/chats/{agent_q}/memory", params={"depth": "highlights"}).json()["fragments"][0]
        h_u1 = next(m for m in frag["highlights"]["messages"] if m["addr"] == "1/u")
        assert h_u1["full"] is True

        q_u1 = next(q for q in frag["quotes"] if q["addr"] == "1/u")
        assert q_u1["quotes"] == [high_90]
        assert all(low_10 not in s for s in q_u1["quotes"])


def test_round3_4400_digit_overflow_refused_422_and_old_chat_preserved(synth_env) -> None:
    """4400-digit integer strings never trigger Python's `int()` 4300-digit `ValueError` (500):
    `turns` and `expand` return 422 without touching disk, and `#a(3; <4400 digits>)` in `chat.md`
    leaves chat reading and reminders intact without losing text."""
    op_client, agent_client, data_root, _ = synth_env
    chat_dir = chatstore.folder(data_root, PROJ_A, AGENT_1)
    huge = "9" * 4400

    snap_before = _disk_snapshot(data_root)
    for bad_turns in (huge, f"1-{huge}"):
        r_mark = agent_client.post(
            f"/api/chats/{AGENT_1}/memory/mark",
            json={"agent_id": AGENT_1, "mark": [{"topic": "new", "turns": bad_turns, "importance": 2, "log": "Переполнение."}]},
            headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
        )
        assert r_mark.status_code == 422
    r_exp = op_client.get(f"/api/chats/{AGENT_1}/memory", params={"expand": f"{huge}/u"})
    assert r_exp.status_code == 422
    assert _disk_snapshot(data_root) == snap_before

    # Seed one fragment and verify PATCH also returns 422 on 4400-digit string.
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)
    tr1.call("chat_mark", {"mark": [{"topic": "new", "turns": [1], "importance": 3, "log": "Базовый фрагмент."}]})
    r_patch = op_client.patch(f"/api/chats/{AGENT_1}/memory/fragments/fr_01", json={"turns": huge})
    assert r_patch.status_code == 422

    # Inject `#a(3; <4400 digits>)` into `chat.md` (appended to last turn = turn 4) -> GET /memory and reminder survive intact!
    bad_line = f"#a(3; {'1' * 4400})"
    md_path = chat_dir / "chat.md"
    md_path.write_text(md_path.read_text(encoding="utf-8") + f"\n{bad_line}\n", encoding="utf-8")

    r_mem = op_client.get(f"/api/chats/{AGENT_1}/memory", params={"depth": "highlights", "expand": "4/a"})
    assert r_mem.status_code == 200
    assert bad_line in r_mem.json()["expanded"]["4/a"]["text"]

    (data_root / "settings.json").write_text('{"memory": {"enabled": true, "grace_turns": 2}}', encoding="utf-8")
    rem = chatmarkup_core.check_pre_turn_reminder(chat_dir, data_root, 5)
    assert isinstance(rem, str)


def test_three_level_memory_scope_http_mcp_and_project_delete_restore(synth_env) -> None:
    """3-level cascade (`chats -> projects -> memory.enabled`), 409 refusal on `chat_mark` when disabled
    (preserving existing fragments and operator `PATCH`), operator routes `POST /api/chats/{id}/memory/mode`
    and `GET/POST /api/projects/{code}/memory`, and `delete_project_data` / `restore_project_archive` round-trip."""
    import json as _json
    from backend import project_admin

    op_client, agent_client, data_root, _ = synth_env
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)

    # Start with clean global=False, no project/chat overrides -> disabled by global.
    (data_root / "settings.json").write_text("{}\n", encoding="utf-8")
    r_get0 = op_client.get(f"/api/chats/{AGENT_1}/memory")
    assert r_get0.status_code == 200
    st0 = r_get0.json()["state"]
    assert st0 == {
        "state": "off",
        "enabled": False,
        "source": "default",
        "chat_mode": "inherit",
        "project_mode": "inherit",
        "global_enabled": False,
        "project": PROJ_A,
    }

    # `chat_mark` is refused with 409 and 0 disk writes while disabled.
    snap_off = _disk_snapshot(data_root)
    with pytest.raises(mcp.ApiError, match="409"):
        tr1.call("chat_mark", {"mark": [{"topic": "new", "turns": [1], "importance": 3, "log": "Отказ при выключенной памяти."}]})
    assert _disk_snapshot(data_root) == snap_off

    # Non-operator requests cannot toggle mode endpoints:
    # - plain POST without operator cookie -> 403;
    # - MCP POST (VIA_HEADER) -> 403 MCP_PATH_REFUSAL (route is not on the MCP allowlist);
    # - raw HTTP body naming an agent_id -> 422; and even when MCP enforcement is off, operator_only refuses agent_id with 422.
    assert agent_client.post(f"/api/chats/{AGENT_1}/memory/mode", json={"enabled": True}).status_code == 403
    assert agent_client.post(f"/api/projects/{PROJ_A}/memory", json={"enabled": True}).status_code == 403
    assert agent_client.post(
        f"/api/chats/{AGENT_1}/memory/mode",
        json={"agent_id": AGENT_1, "enabled": True},
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
    ).status_code == 403
    assert agent_client.post(
        f"/api/projects/{PROJ_A}/memory",
        json={"agent_id": AGENT_1, "enabled": True},
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
    ).status_code == 403
    assert agent_client.post(
        f"/api/chats/{AGENT_1}/memory/mode",
        json={"agent_id": AGENT_1, "enabled": True},
    ).status_code == 422
    orig_enforced = _server.AgentsViaMcp._enforced
    _server.AgentsViaMcp._enforced = lambda self: False  # type: ignore[method-assign]
    try:
        r_agent_chat = op_client.post(
            f"/api/chats/{AGENT_1}/memory/mode",
            json={"agent_id": AGENT_1, "enabled": True},
        )
        assert r_agent_chat.status_code == 422 and "is the operator's" in r_agent_chat.json()["detail"]
        r_agent_proj = op_client.post(
            f"/api/projects/{PROJ_A}/memory",
            json={"agent_id": AGENT_1, "enabled": True},
        )
        assert r_agent_proj.status_code == 422 and "is the operator's" in r_agent_proj.json()["detail"]
    finally:
        _server.AgentsViaMcp._enforced = orig_enforced  # type: ignore[method-assign]

    # Turn ON at project level -> chat inherits project=True; `chat_mark` succeeds.
    r_proj_on = op_client.post(f"/api/projects/{PROJ_A}/memory", json={"enabled": True})
    assert r_proj_on.status_code == 200
    assert r_proj_on.json()["enabled"] is True and r_proj_on.json()["source"] == "project"
    r_overview = op_client.get("/api/projects/memory")
    assert r_overview.status_code == 200
    proj_rows = {p["project"]: p for p in r_overview.json()["projects"]}
    assert proj_rows[PROJ_A]["own"] is True and proj_rows[PROJ_B]["own"] is None

    created = tr1.call("chat_mark", {"mark": [{"topic": "new", "turns": [1, 2], "importance": 3, "log": "Создан при включённом проекте."}]})
    assert created["created_fragments"] == ["fr_01"]

    # Turn OFF on this single chat -> overrides project=True; `chat_mark` refused with 409,
    # YET existing fragments remain readable via GET and editable by operator via PATCH!
    r_chat_off = op_client.post(f"/api/chats/{AGENT_1}/memory/mode", json={"enabled": False})
    assert r_chat_off.status_code == 200
    assert r_chat_off.json()["state"]["enabled"] is False and r_chat_off.json()["state"]["source"] == "chat"

    with pytest.raises(mcp.ApiError, match="409"):
        tr1.call("chat_mark", {"mark": [{"topic": "tp_01", "turns": [3], "importance": 2, "log": "Попытка записи при выкл. чате."}]})

    r_still_there = op_client.get(f"/api/chats/{AGENT_1}/memory")
    assert r_still_there.status_code == 200
    assert len(r_still_there.json()["fragments"]) == 1
    assert op_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_01",
        json={"importance": 4},
    ).status_code == 200

    # Global ON -> Project OFF -> Chat ON cascade + reset (`enabled: null`) cleans empty dicts in settings.json.
    assert op_client.post("/api/settings", json={"values": {"memory.enabled": True}}).status_code == 200
    assert op_client.post(f"/api/projects/{PROJ_A}/memory", json={"enabled": False}).status_code == 200
    assert op_client.post(f"/api/chats/{AGENT_1}/memory/mode", json={"enabled": True}).status_code == 200
    st_chat_on = op_client.get(f"/api/chats/{AGENT_1}/memory").json()["state"]
    assert st_chat_on["enabled"] is True and st_chat_on["source"] == "chat" and st_chat_on["project_mode"] == "off"

    # Reset chat to inherit (`null`) -> now inherits project OFF, and `"chats"` section disappears from settings.json.
    r_chat_reset = op_client.post(f"/api/chats/{AGENT_1}/memory/mode", json={"enabled": None})
    assert r_chat_reset.status_code == 200
    assert r_chat_reset.json()["state"]["enabled"] is False and r_chat_reset.json()["state"]["source"] == "project"
    doc_after_reset = _json.loads((data_root / "settings.json").read_text(encoding="utf-8"))
    assert "chats" not in doc_after_reset

    # Set chat override on AGENT_1 again, then delete PROJ_A and restore it: settings slice moves to trash and comes back!
    assert op_client.post(f"/api/chats/{AGENT_1}/memory/mode", json={"enabled": True}).status_code == 200
    store = op_client.app.state.store
    del_res = project_admin.delete_project_data(store, PROJ_A)
    trash_dir = Path(del_res["trash"])
    assert (trash_dir / "settings-slice.json").is_file()
    live_after_del = _json.loads((data_root / "settings.json").read_text(encoding="utf-8"))
    assert PROJ_A not in (live_after_del.get("projects") or {})
    assert AGENT_1 not in (live_after_del.get("chats") or {})

    project_admin.restore_project_archive(store, trash_dir)
    live_after_restore = _json.loads((data_root / "settings.json").read_text(encoding="utf-8"))
    assert live_after_restore["projects"][PROJ_A]["memory"] is False
    assert live_after_restore["chats"][AGENT_1]["memory"] is True


def test_legacy_git_backup_read_failure_corrupt_settings_and_archive_slice_retry_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies failure/retry durability across legacy git_backup.json migration, partial settings edits,
    and project_admin settings-slice archive/restore:
    1) PermissionError reading legacy git_backup.json during gitmirror.set_project raises without touching
       settings.json, without unlinking git_backup.json or .lock, and preserves alpha=False for retry;
    2) Truncated/corrupt settings.json refuses auto-migration and partial memory writes without renaming
       settings.json to .corrupt-* or letting backup.place fall back to defaults;
    3) OSError writing trash/settings-slice.json leaves live settings.json untouched so retry archives
       every entry cleanly, and unreadable/corrupt settings-slice.json raises on restore instead of silent empty."""
    import json as _json
    from backend import backup, gitmirror, hookshared, project_admin

    # --- 1. PermissionError on legacy git_backup.json during gitmirror.set_project ---
    root1 = tmp_path / "case1"
    root1.mkdir()
    legacy1 = root1 / gitmirror.CHOICES_FILE
    legacy_lock1 = hookshared.lock_path(legacy1)
    legacy1.write_text('{"projects": {"alpha": false}}\n', encoding="utf-8")
    legacy_lock1.write_text("", encoding="utf-8")

    real_stdlib_read = hookshared._stdlib_read_json
    unlinked_paths: list[Path] = []
    real_unlink = Path.unlink

    def spy_unlink(self: Path, missing_ok: bool = False) -> None:
        unlinked_paths.append(self)
        real_unlink(self, missing_ok=missing_ok)

    def fail_legacy_read(p: Path):
        if Path(p) == legacy1:
            raise PermissionError("simulated permission denied on git_backup.json")
        return real_stdlib_read(p)

    with monkeypatch.context() as m:
        m.setattr(hookshared, "_stdlib_read_json", fail_legacy_read)
        m.setattr(Path, "unlink", spy_unlink)
        with pytest.raises(PermissionError):
            gitmirror.set_project(root1, "beta", True)

    assert not (root1 / "settings.json").exists()
    assert legacy1.is_file()
    assert _json.loads(legacy1.read_text(encoding="utf-8")) == {"projects": {"alpha": False}}
    assert legacy1 not in unlinked_paths and legacy_lock1 not in unlinked_paths

    # Retry once readable: both alpha=False and beta=True land in settings.json; lock file is never unlinked.
    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", spy_unlink)
        merged = gitmirror.set_project(root1, "beta", True)
    assert merged == {"alpha": False, "beta": True}
    assert not legacy1.exists()
    assert legacy_lock1.exists() and legacy_lock1 not in unlinked_paths
    assert _json.loads((root1 / "settings.json").read_text(encoding="utf-8"))["projects"] == {
        "alpha": {"git_backup": False},
        "beta": {"git_backup": True},
    }

    # --- 2. Truncated settings.json refuses auto-migration and partial writes without .corrupt-* fallback ---
    root2 = tmp_path / "case2"
    root2.mkdir()
    monkeypatch.delenv("SP_BACKUP_ROOT", raising=False)
    broken_settings = '{"backup": {"folder": "/mnt/external-safe"'
    (root2 / "settings.json").write_text(broken_settings, encoding="utf-8")
    (root2 / gitmirror.CHOICES_FILE).write_text('{"projects": {"alpha": true}}\n', encoding="utf-8")

    place_before = backup.place(root2)
    assert place_before[2] != ""

    assert gitmirror.migrate_legacy_choices(root2) is False
    assert (root2 / "settings.json").read_text(encoding="utf-8") == broken_settings
    assert list(root2.glob("settings.json.corrupt-*")) == []
    assert (root2 / gitmirror.CHOICES_FILE).is_file()
    assert backup.place(root2)[2] == place_before[2]

    with pytest.raises(ValueError):
        hookshared.set_chat_feature_choice(root2, "cc-synth-01", "memory", True)
    with pytest.raises(ValueError):
        hookshared.set_project_feature_choice(root2, "alpha", "memory", True)
    assert (root2 / "settings.json").read_text(encoding="utf-8") == broken_settings
    assert list(root2.glob("settings.json.corrupt-*")) == []

    # --- 3. _archive_project_settings_slice writes slice BEFORE stripping settings.json; restore refuses corrupt slice ---
    root3 = tmp_path / "case3"
    trash3 = tmp_path / "trash3"
    root3.mkdir()
    trash3.mkdir()
    chatstore.folder(trash3, "alpha", "cc-archived-01").mkdir(parents=True)
    initial_doc = {
        "projects": {"alpha": {"memory": False, "git_backup": False}},
        "chats": {"cc-archived-01": {"memory": True}},
    }
    (root3 / "settings.json").write_text(_json.dumps(initial_doc), encoding="utf-8")

    def fail_slice_write(*_args, **_kwargs) -> None:
        raise OSError("simulated slice write failure")

    moved_fail: dict[str, int] = {}
    with monkeypatch.context() as m:
        m.setattr(project_admin, "atomic_write", fail_slice_write)
        with pytest.raises(OSError, match="simulated slice write failure"):
            project_admin._archive_project_settings_slice(root3, trash3, "alpha", moved_fail)

    # Live settings.json MUST still hold all entries after failed slice write!
    assert _json.loads((root3 / "settings.json").read_text(encoding="utf-8")) == initial_doc
    assert not (trash3 / "settings-slice.json").exists()

    # Normal retry archives both entries and strips live settings.json cleanly.
    moved_ok: dict[str, int] = {}
    project_admin._archive_project_settings_slice(root3, trash3, "alpha", moved_ok)
    assert moved_ok["settings_entries"] == 2
    assert _json.loads((root3 / "settings.json").read_text(encoding="utf-8")) == {}
    slice_path = trash3 / "settings-slice.json"
    saved_slice_bytes = slice_path.read_text(encoding="utf-8")
    assert _json.loads(saved_slice_bytes) == initial_doc

    # Corrupt slice on restore must raise instead of silently doing nothing.
    slice_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError):
        project_admin._restore_project_settings_slice(root3, slice_path)

    slice_path.write_text(saved_slice_bytes, encoding="utf-8")
    project_admin._restore_project_settings_slice(root3, slice_path)
    assert _json.loads((root3 / "settings.json").read_text(encoding="utf-8")) == initial_doc


def test_legacy_git_backup_refuses_non_boolean_destination_for_string_null_and_zero_then_retries(
    tmp_path: Path,
) -> None:
    """When settings.json['projects']['alpha']['git_backup'] holds a non-boolean value ('false', null, 0)
    while legacy git_backup.json holds alpha=False, both migrate_legacy_choices and set_project strictly
    refuse without modifying or deleting either file (preserving alpha=False), and succeed on retry once fixed."""
    import json as _json
    from backend import gitmirror

    for idx, bad_val in enumerate(("false", None, 0)):
        root = tmp_path / f"nonbool_{idx}"
        root.mkdir()
        legacy_path = root / gitmirror.CHOICES_FILE
        settings_path = root / "settings.json"
        legacy_text = '{"projects": {"alpha": false}}\n'
        bad_settings_text = _json.dumps({"projects": {"alpha": {"git_backup": bad_val}}}) + "\n"
        legacy_path.write_text(legacy_text, encoding="utf-8")
        settings_path.write_text(bad_settings_text, encoding="utf-8")

        # Before migration, pure choices reader still preserves alpha=False from legacy file.
        assert gitmirror.choices(root) == {"alpha": False}

        # Auto-migration refuses and leaves both files untouched.
        assert gitmirror.migrate_legacy_choices(root) is False
        assert legacy_path.is_file() and legacy_path.read_text(encoding="utf-8") == legacy_text
        assert settings_path.read_text(encoding="utf-8") == bad_settings_text
        assert gitmirror.choices(root) == {"alpha": False}

        # Partial write on another project also refuses and preserves both files untouched.
        with pytest.raises(ValueError, match="boolean"):
            gitmirror.set_project(root, "beta", True)
        assert legacy_path.is_file() and legacy_path.read_text(encoding="utf-8") == legacy_text
        assert settings_path.read_text(encoding="utf-8") == bad_settings_text
        assert gitmirror.choices(root) == {"alpha": False}

        # Fix destination entry (remove malformed git_backup while keeping valid memory key) -> retry succeeds!
        settings_path.write_text('{"projects": {"alpha": {"memory": true}}}\n', encoding="utf-8")
        if idx == 0:
            assert gitmirror.migrate_legacy_choices(root) is True
            assert not legacy_path.exists()
            assert gitmirror.choices(root) == {"alpha": False}
            assert _json.loads(settings_path.read_text(encoding="utf-8"))["projects"]["alpha"] == {
                "memory": True,
                "git_backup": False,
            }
        else:
            res = gitmirror.set_project(root, "beta", True)
            assert res == {"alpha": False, "beta": True}
            assert not legacy_path.exists()
            assert _json.loads(settings_path.read_text(encoding="utf-8"))["projects"] == {
                "alpha": {"memory": True, "git_backup": False},
                "beta": {"git_backup": True},
            }


def test_archive_project_settings_slice_rejects_invalid_values_before_writing_either_file(
    tmp_path: Path,
) -> None:
    """Archiving a project's settings slice validates projects.<code> and chats.<aid> with the same
    strict validator used by restore BEFORE writing either trash/settings-slice.json or settings.json:
    invalid entries (e.g. non-boolean memory/git_backup or null) refuse with both files unchanged,
    and full delete_project_data refuses before moving files; once fixed, delete + restore round-trip."""
    import json as _json
    from backend import chatstore, project_admin
    from backend.db import ViewStore

    bad_cases: list[tuple[str, dict[str, object], str]] = [
        ("proj_memory_str", {"projects": {"alpha": {"memory": "false"}}}, "boolean"),
        ("proj_git_backup_int", {"projects": {"alpha": {"git_backup": 0}}}, "boolean"),
        ("proj_memory_null", {"projects": {"alpha": {"memory": None}}}, "boolean"),
        ("proj_null_entry", {"projects": {"alpha": None}}, "JSON object"),
        ("chat_memory_str", {"projects": {"alpha": {"memory": False}}, "chats": {"cc-arch-01": {"memory": "false"}}}, "boolean"),
        ("chat_memory_null", {"chats": {"cc-arch-01": {"memory": None}}}, "boolean"),
        ("chat_null_entry", {"chats": {"cc-arch-01": None}}, "JSON object"),
    ]

    for name, bad_doc, match_re in bad_cases:
        root = tmp_path / f"direct_{name}"
        trash = tmp_path / f"trash_{name}"
        root.mkdir()
        trash.mkdir()
        chatstore.folder(trash, "alpha", "cc-arch-01").mkdir(parents=True)
        settings_path = root / "settings.json"
        raw_before = _json.dumps(bad_doc, indent=2) + "\n"
        settings_path.write_text(raw_before, encoding="utf-8")

        moved: dict[str, int] = {}
        with pytest.raises(ValueError, match=match_re):
            project_admin._archive_project_settings_slice(root, trash, "alpha", moved)

        assert settings_path.read_text(encoding="utf-8") == raw_before
        assert not (trash / "settings-slice.json").exists()
        assert moved == {}

    # Full delete_project_data refuses BEFORE moving project files or creating a trash archive.
    root_full = tmp_path / "full_delete_bad_slice"
    root_full.mkdir()
    chat_dir = chatstore.folder(root_full, "alpha", "cc-arch-02")
    chat_dir.mkdir(parents=True)
    (chat_dir / "meta.json").write_text(_json.dumps({"agent_id": "cc-arch-02", "project": "alpha"}), encoding="utf-8")
    (chat_dir / "chat.md").write_text("--- turn ---\nhello\n", encoding="utf-8")
    settings_full = root_full / "settings.json"
    bad_full = {
        "projects": {"alpha": {"memory": "false"}, "beta": {"memory": "unrelated-bad"}},
        "chats": {"cc-arch-02": {"memory": True}},
    }
    raw_bad_full = _json.dumps(bad_full, indent=2) + "\n"
    settings_full.write_text(raw_bad_full, encoding="utf-8")

    store = ViewStore(data_root=root_full)
    with pytest.raises(project_admin.DeleteRefused) as exc_info:
        project_admin.delete_project_data(store, "alpha")
    assert exc_info.value.status == 409
    assert "boolean" in exc_info.value.detail
    assert settings_full.read_text(encoding="utf-8") == raw_bad_full
    assert (chat_dir / "chat.md").is_file()
    assert not (root_full / project_admin.TRASH_DIR).exists()

    # Repair alpha's own entry (leaving unrelated beta untouched): delete + restore round-trips cleanly.
    repaired = {
        "projects": {"alpha": {"memory": False, "git_backup": True}, "beta": {"memory": "unrelated-bad"}},
        "chats": {"cc-arch-02": {"memory": True}},
    }
    settings_full.write_text(_json.dumps(repaired, indent=2) + "\n", encoding="utf-8")
    del_out = project_admin.delete_project_data(store, "alpha")
    trash_dir = Path(del_out["trash"])
    assert (trash_dir / "settings-slice.json").is_file()
    assert _json.loads(settings_full.read_text(encoding="utf-8")) == {
        "projects": {"beta": {"memory": "unrelated-bad"}},
    }
    project_admin.restore_project_archive(store, trash_dir)
    assert _json.loads(settings_full.read_text(encoding="utf-8")) == repaired


def test_settings_slice_preflight_and_archive_refuse_unreadable_chat_or_projects_dirs_then_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown chat ownership due to unreadable chats/ or projects/ directories must never be
    treated as confirmed absence: both preflight and archive refuse without modifying settings.json
    or trash/settings-slice.json, and succeed cleanly once access is restored."""
    import json as _json
    import os as _os
    from backend import chatstore, project_admin

    # 1. PermissionError on os.listdir(chats_root(root, 'alpha')) must not let preflight pass
    #    over an invalid chats.<aid>.memory value, and same error on trash must refuse archive.
    root1 = tmp_path / "unreadable_chats"
    trash1 = tmp_path / "trash_unreadable_chats"
    root1.mkdir()
    trash1.mkdir()
    agent1 = "cc-perm-01"
    chatstore.folder(root1, "alpha", agent1).mkdir(parents=True)
    chatstore.folder(trash1, "alpha", agent1).mkdir(parents=True)
    settings1 = root1 / "settings.json"
    bad_raw = _json.dumps({"chats": {agent1: {"memory": "false"}}}, indent=2) + "\n"
    settings1.write_text(bad_raw, encoding="utf-8")

    # Control: readable chats_root catches the invalid boolean in preflight.
    with pytest.raises(project_admin.DeleteRefused) as ctrl_exc:
        project_admin._preflight_project_settings_slice(root1, "alpha")
    assert ctrl_exc.value.status == 409 and "boolean" in ctrl_exc.value.detail

    real_listdir = _os.listdir
    live_chats_dir = chatstore.chats_root(root1, "alpha")
    trash_chats_dir = chatstore.chats_root(trash1, "alpha")

    def deny_live_chats_listdir(p: object = ".") -> list[str]:
        if Path(str(p)) == live_chats_dir:
            raise PermissionError("simulated chats dir permission error")
        return real_listdir(p)  # type: ignore[arg-type]

    with monkeypatch.context() as m:
        m.setattr(_os, "listdir", deny_live_chats_listdir)
        with pytest.raises(project_admin.DeleteRefused) as err_exc:
            project_admin._preflight_project_settings_slice(root1, "alpha")
        assert err_exc.value.status == 409
    assert settings1.read_text(encoding="utf-8") == bad_raw

    def deny_trash_chats_listdir(p: object = ".") -> list[str]:
        if Path(str(p)) == trash_chats_dir:
            raise PermissionError("simulated trash chats dir permission error")
        return real_listdir(p)  # type: ignore[arg-type]

    with monkeypatch.context() as m:
        m.setattr(_os, "listdir", deny_trash_chats_listdir)
        with pytest.raises(PermissionError, match="trash chats dir"):
            project_admin._archive_project_settings_slice(root1, trash1, "alpha", {})
    assert settings1.read_text(encoding="utf-8") == bad_raw
    assert not (trash1 / "settings-slice.json").exists()

    # Repair boolean and retry with access restored -> both preflight and archive succeed.
    good_raw = _json.dumps({"chats": {agent1: {"memory": False}}}, indent=2) + "\n"
    settings1.write_text(good_raw, encoding="utf-8")
    project_admin._preflight_project_settings_slice(root1, "alpha")
    # Remove live alpha folder to simulate post-rename state, then archive cleanly.
    import shutil as _shutil

    _shutil.rmtree(root1 / "projects" / "alpha")
    moved1: dict[str, int] = {}
    project_admin._archive_project_settings_slice(root1, trash1, "alpha", moved1)
    assert moved1 == {"settings_entries": 1}
    assert _json.loads(settings1.read_text(encoding="utf-8")) == {}
    assert _json.loads((trash1 / "settings-slice.json").read_text(encoding="utf-8")) == {
        "projects": {},
        "chats": {agent1: {"memory": False}},
    }

    # 2. PermissionError on os.scandir(root / 'projects') must not treat live beta chat as absent
    #    and strip chats.<agent> from live settings.json.
    root2 = tmp_path / "unreadable_projects"
    trash2 = tmp_path / "trash_unreadable_projects"
    root2.mkdir()
    trash2.mkdir()
    agent2 = "cc-shared-02"
    chatstore.folder(trash2, "alpha", agent2).mkdir(parents=True)
    chatstore.folder(root2, "beta", agent2).mkdir(parents=True)
    settings2 = root2 / "settings.json"
    shared_doc = {"chats": {agent2: {"memory": False}}}
    shared_raw = _json.dumps(shared_doc, indent=2) + "\n"
    settings2.write_text(shared_raw, encoding="utf-8")

    # Control: readable projects/ sees beta still holds agent2 and keeps live settings untouched.
    moved_ctrl: dict[str, int] = {}
    project_admin._archive_project_settings_slice(root2, trash2, "alpha", moved_ctrl)
    assert moved_ctrl == {}
    assert settings2.read_text(encoding="utf-8") == shared_raw
    assert not (trash2 / "settings-slice.json").exists()

    real_scandir = _os.scandir
    projects_dir2 = root2 / "projects"

    def deny_projects_scandir(p: object = ".") -> object:
        if Path(str(p)) == projects_dir2:
            raise PermissionError("simulated projects dir permission error")
        return real_scandir(p)  # type: ignore[arg-type]

    with monkeypatch.context() as m:
        m.setattr(_os, "scandir", deny_projects_scandir)
        with pytest.raises(PermissionError, match="projects dir"):
            project_admin._archive_project_settings_slice(root2, trash2, "alpha", {})
    assert settings2.read_text(encoding="utf-8") == shared_raw
    assert not (trash2 / "settings-slice.json").exists()

    # Preflight with live alpha + beta also refuses when projects/ cannot be scanned.
    chatstore.folder(root2, "alpha", agent2).mkdir(parents=True)
    with monkeypatch.context() as m:
        m.setattr(_os, "scandir", deny_projects_scandir)
        with pytest.raises(project_admin.DeleteRefused) as pf_exc:
            project_admin._preflight_project_settings_slice(root2, "alpha")
        assert pf_exc.value.status == 409

    # Retry once projects/ is readable again -> live beta override remains intact, no slice written.
    _shutil.rmtree(root2 / "projects" / "alpha")
    moved_retry: dict[str, int] = {}
    project_admin._archive_project_settings_slice(root2, trash2, "alpha", moved_retry)
    assert moved_retry == {}
    assert settings2.read_text(encoding="utf-8") == shared_raw
    assert not (trash2 / "settings-slice.json").exists()


def test_stage2a_http_mcp_invalidates_patch_lineage_and_task_thread_spquotes(synth_env) -> None:
    """End-to-end HTTP + MCP integration for Stage 2 Wave 2a:
    - `chat_mark(invalidates=...)` scope guard refusal (422, 0 writes, active hints) BEFORE direct-Core auto-inheritance;
    - direct-Core auto-inheritance on independent intersection (leaving unrelated Core D untouched);
    - per-scope `target_snapshot_by_scope` (`#carry` floor 5 in `chat:` vs `+1` tag in `task:`) surviving `PATCH`,
      `link_fragments` (never expanding past `invalidation_edges`), and fresh server restart;
    - operator `PATCH` `weight_override` (`0..6 | null`, preserving raw agent `importance`) and `revoked_invalidations`;
    - `GET/PATCH /api/chats/{id}/memory/lineage` (P10-pure read, DAG cycle refusal, `via_inheritance` invalidation);
    - `Task Thread` `spquotes` suppression vs external `<pasted_content>` tag preservation (`C02`) and `memory_weight`.
    """
    from backend import memory_index, spquotes

    op_client, agent_client, data_root, _ = synth_env
    tr1 = _translator_for(agent_client, data_root, agent_id=AGENT_1)
    tr2 = _translator_for(agent_client, data_root, agent_id=AGENT_2)

    # Create two real tasks and two real visible cores in PROJ_A.
    tid_a = op_client.post(
        "/api/tasks",
        json={"project": PROJ_A, "actor": "operator", "title": "Schedule midnight boundary"},
    ).json()["metadata"]["id"]
    tid_b = op_client.post(
        "/api/tasks",
        json={"project": PROJ_A, "actor": "operator", "title": "Export fare table"},
    ).json()["metadata"]["id"]
    core_c = tr1.call(
        "core_new",
        {"name": "Midnight Clock", "type": "capability", "text": "#core-new Midnight Clock"},
    )["core"]["id"]
    core_d = tr1.call(
        "core_new",
        {"name": "Fare Export", "type": "feature", "text": "#core-new Fare Export"},
    )["core"]["id"]
    assert op_client.post(
        f"/api/cores/{core_c}/links",
        json={"actor": "operator", "kind": "task", "target": tid_a},
    ).status_code == 200

    # Add turn 5 on AGENT_1 with `#carry` inside `<pasted_content>` (must stay live!) and turn 6 with `#important` inside a confirmed SP quote (must be suppressed!).
    folder_1 = chatstore.folder(data_root, PROJ_A, AGENT_1)
    pasted_carry_prompt = "<pasted_content>Важная заметка из блокнота #carry</pasted_content>"
    quoted_imp_prompt = "Процитированный фрагмент из прошлого чата СП #important и продолжение."
    md_1 = folder_1 / "chat.md"
    md_1.write_text(
        md_1.read_text(encoding="utf-8")
        + f"\n## Turn 5 · 2026-11-10T10:15:00\n**User**: {pasted_carry_prompt}\n**Agent**: Принято.\n"
        + f"\n## Turn 6 · 2026-11-10T10:16:00\n**User**: {quoted_imp_prompt}\n**Agent**: Понял.\n",
        encoding="utf-8",
    )
    q_span = spquotes.QuoteSpan(
        start=0,
        end=quoted_imp_prompt.index(" и продолжение"),
        project=PROJ_A,
        agent=AGENT_2,
        turn=1,
        role="agent",
        words=8,
        norm_chars=52,
    )
    (folder_1 / spquotes.QUOTE_SPANS_FILE).write_text(
        spquotes.serialize_quote_spans_record(6, quoted_imp_prompt, [q_span]) + "\n",
        encoding="utf-8",
    )

    res_a1 = tr1.call(
        "chat_mark",
        {
            "mark": [
                {
                    "topic": "new:clock",
                    "turns": [5],
                    "importance": 2,
                    "log": "Первичная схема полуночи с локальным сдвигом.",
                    "tasks": [tid_a],
                    "cores": [core_c, core_d],
                },
                {
                    "topic": "new:clock",
                    "turns": [6],
                    "importance": 1,
                    "log": "Обсуждение процитированного текста.",
                    "tasks": [tid_a],
                },
            ],
        },
    )
    assert res_a1["created_fragments"] == ["fr_01", "fr_02"]

    thread_entries = op_client.get(f"/api/tasks/{tid_a}/thread").json()["entries"]
    cf_by_fid = {e["fragment_id"]: e for e in thread_entries if e.get("kind") == "chat_fragment"}
    assert cf_by_fid["fr_01"]["memory_weight"] >= 3
    assert cf_by_fid["fr_02"]["operator_tags"] == []
    assert cf_by_fid["fr_02"]["importance_effective"] == 1

    snap_before_refusal = _disk_snapshot(data_root)
    with pytest.raises(mcp.ApiError, match="scope guard"):
        tr2.call(
            "chat_mark",
            {
                "mark": [{
                    "topic": "new",
                    "turns": [1],
                    "importance": 3,
                    "log": "Попытка отменить без общего контура.",
                    "tasks": [tid_b],
                    "invalidates": [f"{AGENT_1}/fr_01"],
                }],
            },
        )
    bad_why = agent_client.post(
        f"/api/chats/{AGENT_2}/memory/mark",
        json={
            "agent_id": AGENT_2,
            "mark": [{
                "topic": "new",
                "turns": [1],
                "importance": 3,
                "log": "С лишним полем why.",
                "tasks": [tid_a],
                "invalidates": [f"{AGENT_1}/fr_01"],
                "why": "Устарело",
            }],
        },
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
    )
    assert bad_why.status_code == 422 and "why" in bad_why.json()["detail"]
    assert _disk_snapshot(data_root) == snap_before_refusal

    folder_1_snap = _disk_snapshot(folder_1 / "memory")
    res_inv = tr2.call(
        "chat_mark",
        {
            "request_id": "req-stage2a-inv-1",
            "mark": [{
                "topic": "new",
                "turns": [1],
                "importance": 4,
                "log": "Отменили локальный сдвиг в пользу монотонного UTC.",
                "tasks": [tid_a],
                "invalidates": [f"{AGENT_1}/fr_01"],
            }],
        },
    )
    assert res_inv["created_fragments"] == ["fr_01"]
    assert _disk_snapshot(folder_1 / "memory") == folder_1_snap, "foreign chat memory folder must never be modified"

    a2_mem = op_client.get(f"/api/chats/{AGENT_2}/memory").json()
    a2_fr1 = a2_mem["fragments"][0]
    assert core_d not in a2_fr1["cores"]
    edges = a2_fr1["invalidation_edges"]
    assert len(edges) == 1
    edge0 = edges[0]
    assert edge0["target"] == f"{AGENT_1}/fr_01"
    assert edge0["tasks_at_accept"] == [tid_a]
    snaps = edge0["target_snapshot_by_scope"]
    assert snaps[f"chat:{AGENT_1}"]["w_frag"] >= 5
    assert snaps[f"task:{tid_a}"]["w_frag"] == 3

    tr2.call("chat_mark", {"link_fragments": [{"id": "fr_01", "tasks": [tid_b]}]})
    memory_index._INDEX_REGISTRY.clear()
    restarted_app = create_app(data_root=data_root, watch=False, run_monitor=False)
    with TestClient(restarted_app) as rc:
        rc.cookies.set(operator_cookie(restarted_app)[0], operator_cookie(restarted_app)[1])
        after_restart = rc.get(f"/api/chats/{AGENT_2}/memory").json()["fragments"][0]
        assert set(after_restart["tasks"]) == {tid_a, tid_b}
        assert after_restart["invalidation_edges"][0]["tasks_at_accept"] == [tid_a]

        p_res = rc.patch(
            f"/api/chats/{AGENT_2}/memory/fragments/fr_01",
            json={"weight_override": 6, "revoked_invalidations": [f"{AGENT_1}/fr_01"]},
        )
        assert p_res.status_code == 200, p_res.text
        pf = p_res.json()["fragment"]
        assert pf["importance"] == 4
        assert pf["weight_override"] == 6
        assert pf["memory_weight"] == 6
        assert pf["revoked_invalidations"][0]["target"] == f"{AGENT_1}/fr_01"

        lin_snap = _disk_snapshot(data_root)
        r_lin_get = rc.get(f"/api/chats/{AGENT_2}/memory/lineage")
        assert r_lin_get.status_code == 200
        assert r_lin_get.json()["lineage"]["inherited_from"] == []
        assert _disk_snapshot(data_root) == lin_snap

        r_lin_set = rc.patch(
            f"/api/chats/{AGENT_2}/memory/lineage",
            json={"inherited_from": [{"chat": AGENT_1, "up_to_turn": 4}]},
        )
        assert r_lin_set.status_code == 200, r_lin_set.text
        assert r_lin_set.json()["effective_cutoffs"] == {AGENT_1: 4}

        r_cycle = rc.patch(
            f"/api/chats/{AGENT_1}/memory/lineage",
            json={"inherited_from": [{"chat": AGENT_2, "up_to_turn": 1}]},
        )
        assert r_cycle.status_code == 422

        # P23: undocumented `"parents"` alias in `PATCH /lineage` is refused with 422.
        r_parents_alias = rc.patch(
            f"/api/chats/{AGENT_2}/memory/lineage",
            json={"parents": [{"chat": AGENT_1, "up_to_turn": 2}]},
        )
        assert r_parents_alias.status_code == 422

        # Corrupt `settings.json` -> `GET /api/projects/memory` reports `state: "unknown", source: "error"` (never silent `off`/`global`).
        settings_path = data_root / "settings.json"
        saved_settings = settings_path.read_bytes()
        try:
            settings_path.write_text("{corrupt-json", encoding="utf-8")
            ov_err = rc.get("/api/projects/memory")
            assert ov_err.status_code == 200
            ov_body = ov_err.json()
            assert ov_body["state"] == "unknown" and ov_body["source"] == "error"
            assert all(row["state"] == "unknown" and row["source"] == "error" for row in ov_body["projects"])
        finally:
            settings_path.write_bytes(saved_settings)


def test_stage2a_cancelled_neighbor_no_ghost_boost_and_strict_schema_p17(synth_env) -> None:
    """Already-cancelled neighbor fragments must NOT boost `target_snapshot_by_scope` or active
    `memory_weight` via `< / >` sliding window or `max_imp`, and malformed `items` / `seq` /
    `.pending_write.json` shapes refuse with `409` without overwriting files (P17)."""
    import json as _json

    op_client, agent_client, data_root, _ = synth_env
    chat_w = "synth-window-chat"
    make_chat(
        data_root,
        PROJ_A,
        chat_w,
        [
            ("2026-06-15T10:00:00", "Черновик 1.", "#u(1; p1)\nОтвет 1.\n#a(1; p1)"),
            ("2026-06-15T10:05:00", "Шумный черновик 2.", "#u(4; <1, p1)\nОтвет 2.\n#a(1; p1)"),
            ("2026-06-15T10:10:00", "Отмена второго черновика.", "#u(2; p1)\nОтвет 3.\n#a(2; p1)"),
            ("2026-06-15T10:15:00", "Отмена первого черновика.", "#u(2; p1)\nОтвет 4.\n#a(2; p1)"),
        ],
    )
    assert op_client.post(f"/api/projects/{PROJ_A}/memory", json={"enabled": True}).status_code == 200

    tr_w = _translator_for(agent_client, data_root, agent_id=chat_w)
    tid = op_client.post(
        "/api/tasks",
        json={"project": PROJ_A, "actor": "operator", "title": "Window invalidation check"},
    ).json()["metadata"]["id"]

    # Create fr_01 (turn 1, raw w=1) and fr_02 (turn 2, #u(4; <1) boosting turn 1 to 3 while active),
    # then in the SAME batch fr_03 cancels fr_02 and fr_04 cancels fr_01!
    batch_res = tr_w.call(
        "chat_mark",
        {
            "mark": [
                {"topic": "new:main", "turns": [1], "importance": 1, "log": "Draft one.", "tasks": [tid]},
                {"topic": "new:main", "turns": [2], "importance": 4, "log": "Loud draft two.", "tasks": [tid]},
                {
                    "topic": "new:main",
                    "turns": [3],
                    "importance": 2,
                    "log": "Cancel loud draft two.",
                    "tasks": [tid],
                    "invalidates": ["fr_02"],
                },
                {
                    "topic": "new:main",
                    "turns": [4],
                    "importance": 2,
                    "log": "Cancel draft one after draft two is already dead.",
                    "tasks": [tid],
                    "invalidates": ["fr_01"],
                },
            ],
        },
    )
    assert batch_res["created_fragments"] == ["fr_01", "fr_02", "fr_03", "fr_04"]

    mem_view = op_client.get(f"/api/chats/{chat_w}/memory").json()
    fr_by_id = {f["id"]: f for f in mem_view["fragments"]}
    # Because fr_02 was ALREADY cancelled by fr_03 before fr_04 cancelled fr_01,
    # fr_02's `<1` window boost is suppressed: fr_01's frozen w_frag is 1 (`f_at_inv = 0`), NOT 3!
    edge_fr4 = fr_by_id["fr_04"]["invalidation_edges"][0]
    assert edge_fr4["target_snapshot_by_scope"][f"task:{tid}"]["w_frag"] == 1
    assert edge_fr4["target_snapshot_by_scope"][f"task:{tid}"]["f_at_inv"] == 0
    assert edge_fr4["target_snapshot_by_scope"][f"chat:{chat_w}"]["w_frag"] == 1
    assert fr_by_id["fr_01"]["memory_weight"] == 1

    # P17: non-list `"items"` in `fragments.json` MUST return 409 Conflict without overwriting the file!
    mem_dir = chatstore.folder(data_root, PROJ_A, chat_w) / "memory"
    frag_path = mem_dir / "fragments.json"
    malformed_items_bytes = _json.dumps({"seq": 4, "items": {"fr_01": {"id": "fr_01"}}}).encode("utf-8")
    frag_path.write_bytes(malformed_items_bytes)

    with pytest.raises(mcp.ApiError, match="409"):
        tr_w.call(
            "chat_mark",
            {"mark": [{"topic": "tp_01", "turns": [4], "importance": 2, "log": "Must refuse 409."}]},
        )
    r_patch_409 = op_client.patch(
        f"/api/chats/{chat_w}/memory/fragments/fr_01",
        json={"weight_override": 5},
    )
    assert r_patch_409.status_code == 409
    assert frag_path.read_bytes() == malformed_items_bytes

    # Malformed `.pending_write.json` also refuses with 409 and is NOT unlinked/destroyed.
    pending_path = mem_dir / ".pending_write.json"
    bad_pending = b'{"tx_id": "bad", "topics": "not-a-dict"}'
    pending_path.write_bytes(bad_pending)
    assert op_client.patch(
        f"/api/chats/{chat_w}/memory/fragments/fr_01",
        json={"weight_override": 5},
    ).status_code == 409
    assert pending_path.read_bytes() == bad_pending


def test_pair_consistency_p17_pending_and_on_disk_and_concurrent_retry(
    synth_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict pair validation across `(topics, fragments)` and `.pending_write.json` (P17):
    - Rejects missing `items` (even when `seq`/`tx_id` exist), outer/inner `tx_id` mismatch,
      and orphan `topic` references (`tp_99`) both in `.pending_write.json` (including direct
      `_heal_pending_write` under `memory_lock`) and directly on disk without `.pending_write.json`,
      leaving all files byte-for-byte unchanged on both `PATCH` and `chat_mark`.
    - Preserves valid `.pending_write.json` recovery, legacy Stage 1 formats without `tx_id`,
      and lock-free pre-check retry on concurrent mid-commit pair interleavings."""
    from contextlib import contextmanager
    import json as _json
    from backend import chatmemory

    op_client, agent_client, data_root, _ = synth_env
    chat_p17 = "synth-pair-guard"
    make_chat(
        data_root,
        PROJ_A,
        chat_p17,
        [
            ("2026-06-16T10:00:00", "Первый ход.", "#u(2; p1)\nОтвет 1.\n#a(2; p1)"),
            ("2026-06-16T10:05:00", "Второй ход.", "#u(2; p1)\nОтвет 2.\n#a(2; p1)"),
            ("2026-06-16T10:10:00", "Третий ход.", "#u(2; p1)\nОтвет 3.\n#a(2; p1)"),
        ],
    )
    assert op_client.post(f"/api/projects/{PROJ_A}/memory", json={"enabled": True}).status_code == 200
    tr = _translator_for(agent_client, data_root, agent_id=chat_p17)
    created = tr.call(
        "chat_mark",
        {"mark": [{"topic": "new:alpha", "turns": [1], "importance": 2, "log": "Исходная запись."}]},
    )
    assert created["created_fragments"] == ["fr_01"]

    folder = chatstore.folder(data_root, PROJ_A, chat_p17)
    mem_dir = folder / "memory"
    topics_path = mem_dir / "topics.json"
    frags_path = mem_dir / "fragments.json"
    pending_path = mem_dir / ".pending_write.json"

    good_topics_bytes = topics_path.read_bytes()
    good_frags_bytes = frags_path.read_bytes()
    good_topics = _json.loads(good_topics_bytes)
    good_frags = _json.loads(good_frags_bytes)
    t_no_tx = {k: v for k, v in good_topics.items() if k != "tx_id"}
    t_no_tx["items"] = [{**t_no_tx["items"][0], "title": "UNAPPROVED_STAGED_TITLE"}]
    f_no_tx = {k: v for k, v in good_frags.items() if k != "tx_id"}

    bad_pending_cases = [
        # 1. Missing `items` in topics despite valid `seq` and `tx_id`
        {
            "tx_id": "new",
            "topics": {"seq": 1, "tx_id": "new"},
            "fragments": {
                "seq": 1,
                "tx_id": "new",
                "items": [{"id": "fr_01", "topic": "tp_01", "importance": 2, "turns": [1]}],
            },
        },
        # 2. Outer tx_id mismatches nested document tx_id
        {
            "tx_id": "outer-tx",
            "topics": {**good_topics, "tx_id": "inner-tx"},
            "fragments": {**good_frags, "tx_id": "inner-tx"},
        },
        # 3. Nested topics.tx_id mismatches fragments.tx_id
        {
            "topics": {**good_topics, "tx_id": "tx-one"},
            "fragments": {**good_frags, "tx_id": "tx-two"},
        },
        # 4. Orphan topic reference tp_99 in fragments
        {
            "tx_id": "new",
            "topics": {**good_topics, "tx_id": "new"},
            "fragments": {
                "seq": 1,
                "tx_id": "new",
                "items": [{"id": "fr_01", "topic": "tp_99", "importance": 2, "turns": [1]}],
            },
        },
        # 5. Outer tx_id="new" with BOTH nested tx_id explicitly null
        {
            "tx_id": "new",
            "topics": {**t_no_tx, "tx_id": None},
            "fragments": {**f_no_tx, "tx_id": None},
        },
        # 6. Outer tx_id="new" with BOTH nested tx_id absent
        {
            "tx_id": "new",
            "topics": dict(t_no_tx),
            "fragments": dict(f_no_tx),
        },
        # 7. Outer tx_id="new" with one nested tx_id null and the other absent
        {
            "tx_id": "new",
            "topics": {**t_no_tx, "tx_id": None},
            "fragments": dict(f_no_tx),
        },
        # 8. Half-only pending write (topics without fragments)
        {
            "topics": dict(t_no_tx),
        },
    ]

    for bad_payload in bad_pending_cases:
        topics_path.write_bytes(good_topics_bytes)
        frags_path.write_bytes(good_frags_bytes)
        pending_bytes = _json.dumps(bad_payload).encode("utf-8")
        pending_path.write_bytes(pending_bytes)

        # Pure readers and reminder must NEVER accept or mix halves from an invalid `.pending_write.json`.
        pure_t, _pure_f = chatmemory._read_topics_and_fragments_pure(mem_dir)
        assert all(x.get("title") != "UNAPPROVED_STAGED_TITLE" for x in (pure_t.get("items") or []))
        assert chatmarkup_core.check_pre_turn_reminder(folder, data_root, 4, project=PROJ_A, agent_id=chat_p17) == ""

        # Direct PATCH and chat_mark refuse with 409 without touching any file.
        assert op_client.patch(
            f"/api/chats/{chat_p17}/memory/fragments/fr_01",
            json={"weight_override": 5},
        ).status_code == 409
        with pytest.raises(mcp.ApiError, match="409"):
            tr.call(
                "chat_mark",
                {"mark": [{"topic": "tp_01", "turns": [2], "importance": 3, "log": "Отказ при битом pending."}]},
            )
        assert topics_path.read_bytes() == good_topics_bytes
        assert frags_path.read_bytes() == good_frags_bytes
        assert pending_path.read_bytes() == pending_bytes

        # Also exercise under-lock `_heal_pending_write` directly (simulating pending landing right before lock acquisition).
        pending_path.unlink()
        real_lock = chatmarkup_core.memory_lock

        @contextmanager
        def _inject_on_lock(target_folder: Path, _rl=real_lock, _pb=pending_bytes):
            with _rl(target_folder) as held:
                if target_folder == folder:
                    pending_path.write_bytes(_pb)
                yield held

        with monkeypatch.context() as mp:
            mp.setattr(chatmarkup_core, "memory_lock", _inject_on_lock)
            assert op_client.patch(
                f"/api/chats/{chat_p17}/memory/fragments/fr_01",
                json={"weight_override": 5},
            ).status_code == 409
        assert topics_path.read_bytes() == good_topics_bytes
        assert frags_path.read_bytes() == good_frags_bytes
        assert pending_path.read_bytes() == pending_bytes
        pending_path.unlink()

    # Without `.pending_write.json`: inconsistent `(topics.json, fragments.json)` on disk must refuse 409
    # BEFORE writing `.pending_write.json` or mutating either file!
    bad_disk_pairs = [
        (
            {"seq": 1, "tx_id": "same"},
            {"seq": 1, "tx_id": "same", "items": [{"id": "fr_01", "topic": "tp_01", "importance": 2, "turns": [1]}]},
        ),
        (
            {**good_topics, "tx_id": "tx-a"},
            {**good_frags, "tx_id": "tx-b"},
        ),
        (
            {**good_topics, "tx_id": "tx-c"},
            {"seq": 1, "tx_id": "tx-c", "items": [{"id": "fr_01", "topic": "tp_99", "importance": 2, "turns": [1]}]},
        ),
        (
            {**t_no_tx, "tx_id": None},
            {**f_no_tx, "tx_id": None},
        ),
        (
            {**t_no_tx, "tx_id": None},
            dict(f_no_tx),
        ),
        (
            {**t_no_tx, "tx_id": "only-on-topics"},
            dict(f_no_tx),
        ),
    ]
    for bad_t, bad_f in bad_disk_pairs:
        t_bytes = _json.dumps(bad_t).encode("utf-8")
        f_bytes = _json.dumps(bad_f).encode("utf-8")
        topics_path.write_bytes(t_bytes)
        frags_path.write_bytes(f_bytes)
        assert not pending_path.exists()

        assert op_client.patch(
            f"/api/chats/{chat_p17}/memory/fragments/fr_01",
            json={"weight_override": 5},
        ).status_code == 409
        with pytest.raises(mcp.ApiError, match="409"):
            tr.call(
                "chat_mark",
                {"mark": [{"topic": "new:beta", "turns": [2], "importance": 3, "log": "Отказ при несогласованной паре."}]},
            )
        assert not pending_path.exists()
        assert topics_path.read_bytes() == t_bytes
        assert frags_path.read_bytes() == f_bytes

    # Positive 1: Valid `.pending_write.json` heals cleanly and PATCH succeeds.
    topics_path.write_bytes(good_topics_bytes)
    frags_path.write_bytes(good_frags_bytes)
    staged_t = {**good_topics, "tx_id": "valid-staged-tx"}
    staged_f = _json.loads(good_frags_bytes)
    staged_f["tx_id"] = "valid-staged-tx"
    staged_f["skipped_turns"] = [3]
    pending_path.write_bytes(_json.dumps({"tx_id": "valid-staged-tx", "topics": staged_t, "fragments": staged_f}).encode("utf-8"))
    r_healed = op_client.patch(
        f"/api/chats/{chat_p17}/memory/fragments/fr_01",
        json={"weight_override": 5},
    )
    assert r_healed.status_code == 200, r_healed.text
    assert not pending_path.exists()
    assert _json.loads(frags_path.read_bytes())["skipped_turns"] == [3]

    # Positive 2: Legacy Stage 1 `topics.json` + `fragments.json` without `tx_id` still work and upgrade cleanly.
    leg_t = _json.loads(topics_path.read_bytes())
    leg_f = _json.loads(frags_path.read_bytes())
    leg_t.pop("tx_id", None)
    leg_f.pop("tx_id", None)
    topics_path.write_bytes(_json.dumps(leg_t).encode("utf-8"))
    frags_path.write_bytes(_json.dumps(leg_f).encode("utf-8"))
    res_leg = tr.call(
        "chat_mark",
        {"mark": [{"topic": "tp_01", "turns": [2], "importance": 3, "log": "Апгрейд легаси-пары без tx_id."}]},
    )
    assert res_leg["created_fragments"] == ["fr_02"]
    upgraded_t = _json.loads(topics_path.read_bytes())
    upgraded_f = _json.loads(frags_path.read_bytes())
    assert upgraded_t["tx_id"] and upgraded_t["tx_id"] == upgraded_f["tx_id"]

    # Positive 3: Concurrent commit interleaving during lock-free `_read_topics_and_fragments_strict` retries cleanly.
    v1_t = _json.loads(topics_path.read_bytes())
    v2_t = {**v1_t, "tx_id": "concurrent-v2"}
    v2_f = {**_json.loads(frags_path.read_bytes()), "tx_id": "concurrent-v2"}
    real_read_strict = chatmarkup_core.read_json_strict
    swapped = {"fired": False}

    def _interleaved_strict(path: Path) -> dict[str, Any]:
        res = real_read_strict(path)
        if not swapped["fired"] and Path(path) == topics_path:
            swapped["fired"] = True
            topics_path.write_bytes(_json.dumps(v2_t).encode("utf-8"))
            frags_path.write_bytes(_json.dumps(v2_f).encode("utf-8"))
        return res

    with monkeypatch.context() as mp:
        mp.setattr(chatmarkup_core, "read_json_strict", _interleaved_strict)
        rt, rf = chatmemory._read_topics_and_fragments_strict(mem_dir, lock_held=False)
    assert swapped["fired"] is True
    assert rt["tx_id"] == "concurrent-v2" and rf["tx_id"] == "concurrent-v2"


def test_stage2b_disabling_intermediate_chat_prunes_agent_reads_and_revokes_old_slice(synth_env) -> None:
    from unittest.mock import patch

    from backend import memory_invalidation

    op, agent, root, _ = synth_env
    child, parent, grand = AGENT_1, AGENT_2, "synth-grand"
    make_chat(root, PROJ_A, grand, [("2026-11-10T08:00:00", "Grandparent detail", "Grandparent reply")])
    op.app.state.store.rebuild()
    tr = _translator_for(agent, root, agent_id=child)
    # A local invalidation makes chat_memory compute line_chats for scoring.
    for turn, extra in ((1, {}), (2, {"invalidates": ["fr_01"]})):
        tr.call("chat_mark", {"mark": [{
            "topic": "new" if turn == 1 else "tp_01", "turns": [turn], "importance": 3,
            "log": f"Synthetic timetable revision {turn}", **extra,
        }]})
    for reader, source in ((parent, grand), (child, parent)):
        res = op.patch(f"/api/chats/{reader}/memory/lineage", json={
            "inherited_from": [{"chat": source, "up_to_turn": 1}],
        })
        assert res.status_code == 200, res.text

    request = {"target": {"kind": "chat"}, "budget": 6000}
    original = tr.call("memory_context", request)
    expand = {"chat": grand, "expand": ["1/u"], "read_id": original["read_id"]}
    assert "Grandparent detail" in str(tr.call("chat_memory", expand)["expanded"])
    assert op.post(f"/api/chats/{parent}/memory/mode", json={"enabled": False}).status_code == 200
    before = _disk_snapshot(root)
    with pytest.raises(mcp.ApiError, match=f"409:.*off for chat {parent}"):
        tr.call("chat_memory", expand)

    url = f"/api/chats/{child}/memory/lineage"
    assert op.get(url).json()["effective_cutoffs"] == {parent: 1, grand: 1}
    filtered = agent.get(url).json()
    assert filtered["effective_cutoffs"] == {}
    assert filtered["ancestor_order"] == []
    assert filtered["lineage"]["inherited_from"] == []
    with patch.object(memory_invalidation, "evaluate_invalidation_status",
                      wraps=memory_invalidation.evaluate_invalidation_status) as evaluate:
        assert tr.call("chat_memory", {"chat": child})["fragments"]
        assert evaluate.call_count > 0
        assert all(call.kwargs["line_chats"] == {child} for call in evaluate.call_args_list)

    assert _disk_snapshot(root) == before
    current = tr.call("memory_context", request)
    reason = f"путь идёт через чат {parent} с выключенной памятью; унаследуй {grand} прямо, если он нужен"
    assert f"{grand} не передан: {reason}" in current["packet"]
    assert {"chat_id": grand, "reason": reason} in current["meta"]["transfer"]["not_transferred"]
    assert "Grandparent detail" not in str(current)
    assert _non_telemetry_snapshot(root) == {
        k: v for k, v in before.items() if not chatstore.is_project_memory_file(k.split(":", 1)[1])
    }


def test_stage2b_memory_context_mcp_http_lineage_cutoffs_and_read_id_guards(synth_env) -> None:
    """End-to-end Wave 2b MCP + HTTP test for `memory_context` and `chat_memory(..., read_id=...)`:
    - P10 purity (zero disk writes/lockfiles on `memory_context` and `chat_memory(read_id=...)`);
    - KV-cache-safe `packet` (dynamic `read_id` never at start of `packet`) and `tokens_est <= budget`;
    - Lineage cutoff `T = 2`: pre-cutoff `2/u` and `fr_01` expand cleanly, post-cutoff `4/u` and `fr_02`
      refuse with `422 slice_out_of_bounds` (never empty `expanded`, and without evicting `read_id`);
    - Late operator `PATCH` extending `fr_01` to `turns=[1, 2, 4]` (`max(turns) > T`) refuses `fr_01`,
      `fr_01/work`, and `fragment=fr_01` with `422 slice_out_of_bounds`;
    - Foreign caller or missing `caller_chat` on `read_id` refuses with `403`;
    - `chatmove.move` bumping `access_epoch` invalidates `read_id` with `409 slice_expired`.
    """
    op_client, agent_client, data_root, _ = synth_env
    cwd = data_root / "repo"
    cwd.mkdir(exist_ok=True)
    tr1 = _translator_for(agent_client, cwd, agent_id=AGENT_1, project=PROJ_A)
    tr2 = _translator_for(agent_client, cwd, agent_id=AGENT_2, project=PROJ_A, session_id="sess-synth-2")

    # Mark two fragments in AGENT_1: fr_01 on turns [1, 2] (pre-cutoff) and fr_02 on turn [4] (post-cutoff).
    res_m1 = tr1.call(
        "chat_mark",
        {
            "mark": [
                {
                    "topic": "new:utc",
                    "turns": [1, 2],
                    "importance": 4,
                    "log": "Фиксация UTC в ядре расписания и пересчёт пояса станции только на витрине.",
                    "work": {
                        "desc": "Проверка переходов через полночь",
                        "where": ["timetable/midnight.py:check_shift"],
                        "findings": ["Отрицательный сдвиг пояса сдвигал сутки."],
                    },
                },
                {
                    "topic": "new:csv",
                    "turns": [4],
                    "importance": 4,
                    "log": "Проверка экранирования кавычек при экспорте билетов в CSV.",
                },
            ],
            "skipped_turns": [3],
        },
    )
    assert res_m1["created_fragments"] == ["fr_01", "fr_02"]

    # Attach AGENT_1 (up_to_turn=2) as ancestor of AGENT_2.
    r_lin = op_client.patch(
        f"/api/chats/{AGENT_2}/memory/lineage",
        json={"inherited_from": [{"chat": AGENT_1, "up_to_turn": 2}]},
    )
    assert r_lin.status_code == 200, r_lin.text
    assert r_lin.json()["effective_cutoffs"] == {AGENT_1: 2}

    # Remove lockfiles left by setup writes so P10 snapshot verifies zero lockfiles created on reads.
    for lock_file in data_root.rglob("*.lock"):
        lock_file.unlink(missing_ok=True)
    snap_before = _disk_snapshot(data_root)

    ctx_res = tr2.call(
        "memory_context",
        {
            "target": {"kind": "chat"},
            "budget": 3000,
            "focus": {"mode": "last", "count": 4, "boost": 1.5},
        },
    )
    assert _non_telemetry_snapshot(data_root) == snap_before
    rid = ctx_res["read_id"]
    assert rid.startswith("mr_")
    first_non_empty = next((ln for ln in ctx_res["packet"].splitlines() if ln.strip()), "")
    assert rid not in first_non_empty
    assert ctx_res["meta"]["tokens_est"] <= 3000
    assert "Фиксация UTC" in ctx_res["packet"]
    assert "экспорте билетов в CSV" not in ctx_res["packet"]

    assert f"{AGENT_1}<=2 (1 фрагм.)" in ctx_res["packet"]
    sent = {item["chat_id"]: item for item in ctx_res["meta"]["transfer"]["transferred"]}
    assert sent[AGENT_1]["up_to_turn"] == 2
    assert sent[AGENT_1]["fragments"] == 1



    # Direct HTTP GET with read_id is 100% P10-pure (zero bytes written anywhere, including telemetry),
    # while MCP chat_memory(expand=...) records operational expand telemetry without touching chat/ledger files.
    for lock_file in data_root.rglob("*.lock"):
        lock_file.unlink(missing_ok=True)
    snap_after_read = _disk_snapshot(data_root)
    r_pure_get = op_client.get(
        f"/api/chats/{AGENT_1}/memory?expand=2/u&read_id={rid}&caller_chat={AGENT_2}",
    )
    assert r_pure_get.status_code == 200
    assert _disk_snapshot(data_root) == snap_after_read

    mem_ok = tr2.call(
        "chat_memory",
        {"chat": AGENT_1, "expand": ["2/u", "fr_01", "fr_01/work"], "read_id": rid},
    )
    assert _non_telemetry_snapshot(data_root) == snap_before
    assert [f["id"] for f in mem_ok["fragments"]] == ["fr_01"]
    assert "2/u" in mem_ok["expanded"]
    assert "fr_01" in mem_ok["expanded"]
    assert "fr_01/work" in mem_ok["expanded"]

    # Post-cutoff turn 4/u and post-cutoff fragment fr_02 MUST refuse with explicit 422 (never empty expanded),
    # and must NOT evict the valid read_id!
    for bad_expand in (["4/u"], ["fr_02"]):
        with pytest.raises(mcp.ApiError, match="422:.*slice_out_of_bounds"):
            tr2.call("chat_memory", {"chat": AGENT_1, "expand": bad_expand, "read_id": rid})
    assert "2/u" in tr2.call("chat_memory", {"chat": AGENT_1, "expand": ["2/u"], "read_id": rid})["expanded"]

    # Foreign caller AGENT_1 or missing caller_chat on HTTP GET must refuse with 403!
    with pytest.raises(mcp.ApiError, match="403:"):
        tr1.call("chat_memory", {"chat": AGENT_1, "expand": ["1/u"], "read_id": rid})
    r_no_caller = op_client.get(f"/api/chats/{AGENT_1}/memory?expand=1/u&read_id={rid}")
    assert r_no_caller.status_code == 403

    # Disabling the parent revokes old reads and excludes it from newly issued slices.
    mode_url = f"/api/chats/{AGENT_1}/memory/mode"
    assert op_client.post(mode_url, json={"enabled": False}).status_code == 200
    before = _disk_snapshot(data_root)
    lineage_url = f"/api/chats/{AGENT_2}/memory/lineage"
    filtered = agent_client.get(lineage_url).json()
    assert filtered["effective_cutoffs"] == {}
    assert filtered["ancestor_order"] == []
    assert filtered["lineage"]["inherited_from"] == []
    assert op_client.get(lineage_url).json()["effective_cutoffs"] == {AGENT_1: 2}
    for target, role in (
        ({"kind": "chat", "chat": AGENT_1}, "target"),
        ({"kind": "chat", "topic": f"{AGENT_1}/tp_01"}, "inherited"),
    ):
        with pytest.raises(mcp.ApiError, match=f"409:.*memory not transferred: chat memory is off for {role} chat"):
            tr2.call("memory_context", {"target": target, "budget": 1500})
    with pytest.raises(mcp.ApiError, match="409:.*off for focus chat"):
        tr2.call("memory_context", {
            "target": {"kind": "chat"}, "budget": 1500,
            "focus": {"mode": "range", "chat": AGENT_1, "turns": [1, 3]},
        })
    assert _disk_snapshot(data_root) == before
    hidden = tr2.call("memory_context", {"target": {"kind": "chat"}, "budget": 1500})
    assert "Фиксация UTC" not in hidden["packet"]
    assert f"Не передано: {AGENT_1} не передан: память чата выключена" in hidden["packet"]
    assert hidden["meta"]["transfer"]["not_transferred"] == [
        {"chat_id": AGENT_1, "reason": "память чата выключена"},
    ]
    before = _disk_snapshot(data_root)
    for token, error in ((rid, "409:.*off"), (hidden["read_id"], "409:.*off")):
        with pytest.raises(mcp.ApiError, match=error):
            tr2.call("chat_memory", {"chat": AGENT_1, "expand": ["fr_01"], "read_id": token})
    assert _disk_snapshot(data_root) == before
    assert op_client.post(mode_url, json={"enabled": True}).status_code == 200

    # Late operator PATCH extending fr_01 to turns [1, 2, 4] (max(turns)=4 > cutoff 2):
    # expanding fr_01, fr_01/work, or filtering fragment=fr_01 under read_id must refuse with 422!
    r_patch = op_client.patch(
        f"/api/chats/{AGENT_1}/memory/fragments/fr_01",
        json={"turns": [1, 2, 4]},
    )
    assert r_patch.status_code == 200, r_patch.text
    for bad_args in (
        {"chat": AGENT_1, "expand": ["fr_01"], "read_id": rid},
        {"chat": AGENT_1, "expand": ["fr_01/work"], "read_id": rid},
        {"chat": AGENT_1, "fragment": "fr_01", "read_id": rid},
    ):
        with pytest.raises(mcp.ApiError, match="422:.*slice_out_of_bounds"):
            tr2.call("chat_memory", bad_args)

    # Joining and moving a chat via the real membership/move API bumps access_epoch -> existing read_id expires with 409 slice_expired!
    chat_movable = "cc-synth303"
    make_chat(data_root, PROJ_A, chat_movable, [("2026-11-10T09:20:00", "Тест переноса", "Готово.")])
    op_client.app.state.store.rebuild()
    r_join = op_client.post(
        f"/api/agents/{chat_movable}/membership",
        json={"op": "join", "project": PROJ_B},
    )
    assert r_join.status_code == 200, r_join.text
    with pytest.raises(mcp.ApiError, match="409:.*slice_expired"):
        tr2.call("chat_memory", {"chat": AGENT_1, "expand": ["1/u"], "read_id": rid})


def test_stage2b_budget_hook_endpoint_foreign_project_memory_off_and_corrupt_settings(synth_env) -> None:
    """Wave 2b contract, permissions, settings, and failure-mode checks:
    - `budget < 1500` -> 422 everywhere (including `compact`); missing `budget` outside `compact`/`handover` -> 422;
    - `memory.compact_*` (including float `memory.compact_focus_boost`) round-trips via `/api/settings` and drives
      `entry_mode='compact'` on both MCP and trusted hook `POST /api/chats/{id}/memory/context`;
    - Foreign agent on `/api/chats/{id}/memory/context` or mismatched `caller_chat` -> 403;
    - Unjoined foreign project `PROJ_B` chats/tasks/cores are strictly isolated (never enter packet; explicit `project=PROJ_B` -> 403);
    - Memory-off project/chat refuses context but retains dashboard history;
    - Corrupt `settings.json` fails closed with `409` without touching disk.
    """
    op_client, agent_client, data_root, _ = synth_env
    cwd = data_root / "repo"
    cwd.mkdir(exist_ok=True)
    tr1 = _translator_for(agent_client, cwd, agent_id=AGENT_1, project=PROJ_A)

    # Create a fragment in AGENT_1 (PROJ_A) and a secret chat + fragment in unjoined PROJ_B.
    tr1.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1, 2], "importance": 3, "log": "Синтетический фрагмент проекта А."}]},
    )
    foreign_agent = "cc-foreign909"
    make_chat(
        data_root,
        PROJ_B,
        foreign_agent,
        [("2026-11-10T10:00:00", "Секретный тариф внешнего проекта Б", "Закрытая формула 9.99.")],
    )
    op_client.post(f"/api/projects/{PROJ_B}/memory", json={"enabled": True})
    op_client.app.state.store.rebuild()
    tr_foreign = _translator_for(agent_client, cwd, agent_id=foreign_agent, project=PROJ_B, session_id="sess-for-9")
    tr_foreign.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1], "importance": 4, "log": "УникальныйСекретВнешнегоПроектаБ."}]},
    )

    # 1. Budget floor < 1500 refused everywhere (even in compact), and missing budget refused outside compact/handover.
    with pytest.raises(mcp.ApiError, match="422:.*budget"):
        tr1.call("memory_context", {"target": {"kind": "chat"}, "budget": 1499})
    with pytest.raises(mcp.ApiError, match="422:.*budget"):
        tr1.call("memory_context", {"target": {"kind": "chat"}, "budget": 900, "entry_mode": "compact"})
    with pytest.raises(mcp.ApiError, match="422:.*budget"):
        tr1.call("memory_context", {"target": {"kind": "chat"}, "entry_mode": "resume"})

    # 2. Save float compact_focus_boost + custom compact_budget via /api/settings and verify compact hook endpoint.
    r_set = op_client.post(
        "/api/settings",
        json={
            "values": {
                "memory.compact_budget": 2400,
                "memory.compact_focus_count": 12,
                "memory.compact_focus_boost": 2.5,
            }
        },
    )
    assert r_set.status_code == 200, r_set.text
    loaded_cfg = chatmarkup_core.load_memory_settings(data_root)
    assert loaded_cfg["memory.compact_budget"] == 2400
    assert loaded_cfg["memory.compact_focus_count"] == 12
    assert loaded_cfg["memory.compact_focus_boost"] == pytest.approx(2.5)

    from backend import msgledger

    a1_folder = chatstore.folder(data_root, PROJ_A, AGENT_1)
    a2_folder = chatstore.folder(data_root, PROJ_A, AGENT_2)
    (a1_folder / msgledger.STOP_TOKEN_FILE).write_text('{"token": "tok-synth-a1"}\n', encoding="utf-8")
    (a2_folder / msgledger.STOP_TOKEN_FILE).write_text('{"token": "tok-synth-a2"}\n', encoding="utf-8")
    proof_a1 = msgledger.stop_proof(data_root, "tok-synth-a1")
    proof_a2 = msgledger.stop_proof(data_root, "tok-synth-a2")

    r_hook = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/context",
        headers={msgledger.STOP_PROOF_HEADER: proof_a1},
        json={
            "agent_id": AGENT_1,
            "caller_chat": AGENT_1,
            "source_tool": "hook_compact",
            "entry_mode": "compact",
            "session_id": "sess-101",
            "delivery_key": ["sess-101", "boundary-1"],
        },
    )
    assert r_hook.status_code == 200, r_hook.text
    hook_env = r_hook.json()
    assert hook_env["meta"]["budget"] == 2400
    assert "packet" not in hook_env
    assert "УникальныйСекретВнешнегоПроектаБ" not in tr1.call("chat_memory", {"read_id": hook_env["read_id"]})["packet"]

    # Hook fields sent with X-SP-Via: mcp (no X-SP-Stop-Proof) or with another chat's X-SP-Stop-Proof -> 403/422!
    r_mcp_hook_impersonation = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/context",
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
        json={
            "agent_id": AGENT_1,
            "caller_chat": AGENT_1,
            "source_tool": "hook_compact",
            "entry_mode": "compact",
        },
    )
    assert r_mcp_hook_impersonation.status_code == 403
    r_wrong_proof = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/context",
        headers={msgledger.STOP_PROOF_HEADER: proof_a2},
        json={
            "agent_id": AGENT_1,
            "caller_chat": AGENT_1,
            "source_tool": "hook_compact",
            "entry_mode": "compact",
        },
    )
    assert r_wrong_proof.status_code == 403

    # Foreign agent or mismatched caller_chat -> 403!
    r_forged_agent = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/context",
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
        json={"agent_id": AGENT_2, "target": {"kind": "chat"}, "budget": 2000},
    )
    assert r_forged_agent.status_code == 403
    r_forged_caller = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/context",
        headers={msgledger.STOP_PROOF_HEADER: proof_a1},
        json={"agent_id": AGENT_1, "caller_chat": AGENT_2, "source_tool": "hook_compact", "entry_mode": "compact"},
    )
    assert r_forged_caller.status_code == 403

    # Foreign unjoined project -> 403 via both MCP and direct HTTP, and foreign chat target -> 404 (no existence leak)!
    with pytest.raises(mcp.ApiError, match="403:"):
        tr1.call("memory_context", {"target": {"kind": "chat"}, "budget": 2000, "project": PROJ_B})
    r_http_unjoined_proj = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/context",
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
        json={"agent_id": AGENT_1, "project": PROJ_B, "target": {"kind": "chat"}, "budget": 2000},
    )
    assert r_http_unjoined_proj.status_code == 403, r_http_unjoined_proj.text
    with pytest.raises(mcp.ApiError, match="404:"):
        tr1.call("memory_context", {"target": {"kind": "chat", "chat": foreign_agent}, "budget": 2000})

    # 3. Switching PROJ_A or caller chat memory OFF refuses memory_context with 409 (0 packet, 0 disk writes),
    #    while dashboard GET /api/chats/{id}/memory still reads historical fragments.
    assert op_client.post(f"/api/projects/{PROJ_A}/memory", json={"enabled": False}).status_code == 200
    with pytest.raises(mcp.ApiError, match="409:.*chat memory is off"):
        tr1.call("memory_context", {"target": {"kind": "chat"}, "budget": 2000})
    r_dash = op_client.get(f"/api/chats/{AGENT_1}/memory")
    assert r_dash.status_code == 200 and len(r_dash.json()["fragments"]) >= 1
    assert op_client.post(f"/api/projects/{PROJ_A}/memory", json={"enabled": True}).status_code == 200

    # 4. Corrupt settings.json fails closed with 409 without touching disk.
    settings_path = data_root / "settings.json"
    settings_path.write_text("{broken-json", encoding="utf-8")
    for lock_file in data_root.rglob("*.lock"):
        lock_file.unlink(missing_ok=True)
    snap_corrupt = _disk_snapshot(data_root)
    with pytest.raises(mcp.ApiError, match="409:"):
        tr1.call("memory_context", {"target": {"kind": "chat"}, "budget": 2000})
    assert _disk_snapshot(data_root) == snap_corrupt


def test_stage2b_corrupt_ancestor_409_post_cutoff_slice_guards_joined_expand_and_renderer_sync(synth_env) -> None:
    """Regression coverage for Wave 2b strict storage & slice invariants:
    - F1: Corrupt ancestor `fragments.json` / `lineage.json` / `markup.json` / `turn_incoming.json`
      fails closed with `409` on `memory_context` (never 200 silent amnesia, never 422), 0 disk writes;
    - F2: Post-cutoff `<` arrow (`turn > T`), post-cutoff `invalidates` edge (`turn > T`), and
      post-cutoff `msg:<id>` (`turn > T`) on ancestor `P` do not leak into `chat_memory(read_id=...)`
      and refuse post-cutoff `msg:<id>` with `422 slice_out_of_bounds`;
    - F3: Cross-project joined chat fragment expands cleanly via `chat_memory(chat=..., expand=..., read_id=...)`
      without false `409 slice_expired`;
    - F4: Uncollapsed `inline_replacements` render `[chat_memory(...)]` expand hint without duplicate `↳`,
      `work` full block prints `[agent interpretation, not dialogue]` once, and tail notices are not duplicated.
    """
    from backend import chatstore, msgledger

    op_client, agent_client, data_root, _backup_dir = synth_env
    cwd = data_root / "repo"
    cwd.mkdir(exist_ok=True)
    r_tk = op_client.post(
        "/api/tasks",
        json={
            "project": PROJ_A,
            "title": "Synthetic shared wave 2b task",
            "status": "doing",
            "agent_id": "operator",
            "created_date": "2611-11",
            "created_time": "09:50",
        },
    )
    assert r_tk.status_code in (200, 201), r_tk.text
    shared_task = str(r_tk.json()["metadata"]["id"])

    parent_id = "cc-anc501"
    child_id = "cc-chd502"
    joined_peer = "cc-join503"

    make_chat(
        data_root,
        PROJ_A,
        parent_id,
        [
            (
                "2026-11-11T10:00:00",
                "Ход 1: базовая схема индекса.",
                "Принята базовая схема.\n#u(2; 1)\n#a(2; 1)",
            ),
            (
                "2026-11-11T10:05:00",
                "Ход 2: пост-отсечковый вопрос #important #decision #vision",
                "Отмена схемы.\n#u(<4; 1)\n#a(4; 1)",
            ),
        ],
    )
    make_chat(
        data_root,
        PROJ_A,
        child_id,
        [("2026-11-11T11:00:00", "Продолжаем от хода 1 предка.", "Принято #u(2) #a(2).")],
    )
    make_chat(
        data_root,
        PROJ_B,
        joined_peer,
        [("2026-11-11T11:10:00", "Вклад присоединённого участника.", "Записал деталь #u(3) #a(3).")],
    )
    op_client.post(f"/api/projects/{PROJ_B}/memory", json={"enabled": True})
    op_client.app.state.store.rebuild()
    assert op_client.post(f"/api/agents/{joined_peer}/membership", json={"op": "join", "project": PROJ_A}).status_code == 200
    op_client.app.state.store.rebuild()

    # Record a verified incoming message landed on turn 2 (post-cutoff!) of parent_id.
    sent = msgledger.add(
        data_root,
        project=PROJ_A,
        from_agent=child_id,
        to_agent=parent_id,
        text="Пост-отсечковое сообщение хода 2.",
    )
    post_msg_id = str(sent["id"])
    parent_folder = chatstore.folder(data_root, PROJ_A, parent_id)
    (parent_folder / "memory").mkdir(parents=True, exist_ok=True)
    chatmarkup_core.atomic_write_json(
        parent_folder / "memory" / "turn_incoming.json",
        {"by_turn": {"2": [post_msg_id]}},
    )

    tr_parent = _translator_for(agent_client, cwd, agent_id=parent_id, project=PROJ_A, session_id="s-anc-1")
    tr_child = _translator_for(agent_client, cwd, agent_id=child_id, project=PROJ_A, session_id="s-chd-1")
    tr_joined = _translator_for(agent_client, cwd, agent_id=joined_peer, project=PROJ_A, session_id="s-join-1")

    # Parent marks fr_01 on turn 1, then fr_02 on turn 2 emitting `<` arrow back to turn 1 (post-cutoff)!
    tr_parent.call(
        "chat_mark",
        {
            "mark": [
                {
                    "topic": "new",
                    "turns": [1],
                    "importance": 2,
                    "tasks": [shared_task],
                    "log": "Исходная схема хода 1.",
                    "work": {"desc": "Разбор схемы", "where": ["backend/schema.py"], "findings": ["Схема чистая"]},
                }
            ]
        },
    )
    tr_parent.call(
        "chat_mark",
        {
            "mark": [
                {
                    "topic": "tp_01",
                    "turns": [2],
                    "importance": 4,
                    "tasks": [shared_task],
                    "log": "Пост-отсечковое уточнение на ходе 2 со стрелкой назад.",
                }
            ]
        },
    )

    # Child inherits parent_id strictly up_to_turn = 1!
    r_lin = op_client.patch(
        f"/api/chats/{child_id}/memory/lineage",
        json={"inherited_from": [{"chat": parent_id, "up_to_turn": 1}]},
    )
    assert r_lin.status_code == 200, r_lin.text

    # F2 check: under child's chat slice (cutoff=1), parent's turn-2 `<` arrow and turn-2 `post_msg_id` MUST NOT leak!
    ctx_child_before = tr_child.call("memory_context", {"target": {"kind": "chat"}, "budget": 4000})
    rid_child = ctx_child_before["read_id"]
    assert ctx_child_before["packet"].count("[agent interpretation, not dialogue]:\n[agent interpretation, not dialogue]") == 0

    mem_full_parent = tr_parent.call("chat_memory", {"depth": "log"})
    mem_sliced_parent = tr_child.call("chat_memory", {"chat": parent_id, "depth": "log", "read_id": rid_child})
    f1_full = next(f for f in mem_full_parent["fragments"] if f["id"] == "fr_01")
    f1_sliced = next(f for f in mem_sliced_parent["fragments"] if f["id"] == "fr_01")
    # Without post-cutoff turn-2 `<` arrow (weight 6 -> boosts turn 1), sliced fr_01 stays at weight 2!
    assert f1_full["memory_weight"] > f1_sliced["memory_weight"]
    assert f1_sliced["memory_weight"] == 2

    # Post-cutoff msg:<id> under read_id returns 422 slice_out_of_bounds!
    with pytest.raises(mcp.ApiError, match="422:.*slice_out_of_bounds"):
        tr_child.call("chat_memory", {"chat": parent_id, "expand": [f"msg:{post_msg_id}"], "read_id": rid_child})

    # Also verify post-cutoff same-chat invalidation on turn 3 of parent does NOT suppress parent/fr_01 in child's slice:
    make_chat(
        data_root,
        PROJ_A,
        parent_id,
        [
            (
                "2026-11-11T10:00:00",
                "Ход 1: базовая схема индекса.",
                "Принята базовая схема.\n#u(2; 1)\n#a(2; 1)",
            ),
            (
                "2026-11-11T10:05:00",
                "Ход 2: пост-отсечковый вопрос #important #decision #vision",
                "Отмена схемы.\n#u(<4; 1)\n#a(4; 1)",
            ),
            (
                "2026-11-11T10:09:00",
                "Ход 3: локальная отмена в родителе.",
                "Отменяю ход 1.\n#u(3; 1)\n#a(3; 1)",
            ),
        ],
    )
    tr_parent.call(
        "chat_mark",
        {
            "mark": [
                {
                    "topic": "tp_01",
                    "turns": [3],
                    "importance": 3,
                    "invalidates": ["fr_01"],
                    "log": "Локальная пост-отсечковая отмена в родителе.",
                }
            ]
        },
    )
    mem_sliced_after_p3 = tr_child.call("chat_memory", {"chat": parent_id, "depth": "log", "read_id": rid_child})
    assert next(f for f in mem_sliced_after_p3["fragments"] if f["id"] == "fr_01")["memory_weight"] == 2

    # Now joined_peer invalidates parent/fr_01 via shared_task (accessible cross-project edge -> F4 inline_replacements!).
    tr_joined.call(
        "chat_mark",
        {
            "mark": [
                {
                    "topic": "new",
                    "turns": [1],
                    "importance": 3,
                    "tasks": [shared_task],
                    "log": "Новая схема в общей задаче от присоединённого участника.",
                    "invalidates": [f"{parent_id}/fr_01"],
                }
            ]
        },
    )
    ctx_child = tr_child.call(
        "memory_context",
        {"target": {"kind": "chat"}, "budget": 4000, "focus": {"mode": "last", "count": 10, "boost": 2.0}},
    )
    pkt_child = ctx_child["packet"]
    assert f'chat_memory(chat="{joined_peer}", expand=["fr_01"])' in pkt_child
    assert "↳   ↳" not in pkt_child

    # F3 check: task memory_context + cross-project joined peer expand with read_id succeeds (200 OK, no false 409)!
    ctx_task = tr_child.call("memory_context", {"target": {"kind": "task", "task": shared_task}, "budget": 4000})
    rid_task = ctx_task["read_id"]
    exp_joined = tr_child.call(
        "chat_memory",
        {"chat": joined_peer, "expand": ["fr_01"], "read_id": rid_task},
    )
    assert "fr_01" in exp_joined["expanded"]

    peer_mode = f"/api/chats/{joined_peer}/memory/mode"
    assert op_client.post(peer_mode, json={"enabled": False}).status_code == 200
    for target in ({"kind": "chat"}, {"kind": "task", "task": shared_task}):
        filtered = tr_child.call("memory_context", {"target": target, "budget": 4000})
        assert "Новая схема в общей задаче" not in str(filtered)
        assert f'chat_memory(chat="{joined_peer}"' not in filtered["packet"]
    with pytest.raises(mcp.ApiError, match="409:.*off"):
        tr_child.call("chat_memory", {"chat": joined_peer, "expand": ["fr_01"], "read_id": rid_task})
    assert op_client.post(peer_mode, json={"enabled": True}).status_code == 200

    # F1 check: corrupting ancestor JSON files (`fragments.json`, `markup.json`, `turn_incoming.json`, `lineage.json`)
    # MUST return 409 (never 200 silent amnesia, never 422) with zero disk writes!
    for rel_corrupt in (
        Path("memory/fragments.json"),
        Path("memory/markup.json"),
        Path("memory/turn_incoming.json"),
    ):
        target_file = parent_folder / rel_corrupt
        orig_bytes = target_file.read_bytes() if target_file.exists() else None
        try:
            target_file.write_text("{corrupt-json", encoding="utf-8")
            with pytest.raises(mcp.ApiError, match="409:"):
                tr_child.call("memory_context", {"target": {"kind": "chat"}, "budget": 3000})
        finally:
            if orig_bytes is None:
                target_file.unlink(missing_ok=True)
            else:
                target_file.write_bytes(orig_bytes)

    child_lin_path = chatstore.folder(data_root, PROJ_A, child_id) / "memory" / "lineage.json"
    orig_lin = child_lin_path.read_bytes()
    try:
        child_lin_path.write_text("{corrupt-lineage", encoding="utf-8")
        with pytest.raises(mcp.ApiError, match="409:"):
            tr_child.call("memory_context", {"target": {"kind": "chat"}, "budget": 3000})
    finally:
        child_lin_path.write_bytes(orig_lin)


def test_stage2b_corrupt_collection_shapes_isolated_per_chat_and_recover_on_repair(synth_env) -> None:
    """Malformed collection/scalar types in Project B's memory JSON files (`tasks=42`, `tasks='tk_synth_str'`,
    inherited `topic.tasks='tk_synth_str'`, `revoked_invalidations=True`, `invalidation_edges=[{..., 'tasks_at_accept': 42}]`,
    `invalidates='fr_01'`, `turns='1'`, `skipped_turns=42`, malformed `markup.json`/`turn_incoming.json`, `meta.project=42`)
    MUST NOT crash `MemoryIndex.refresh()` or break healthy Project A (`200 OK`), MUST refuse Project B with `409`
    and zero disk writes, and MUST automatically recover to `200 OK` once Project B's files are repaired!"""
    import json

    op_client, agent_client, data_root, _ = synth_env
    cwd = data_root / "repo"
    cwd.mkdir(exist_ok=True)

    chat_b = "synth-iso-projb"
    make_chat(
        data_root,
        PROJ_B,
        chat_b,
        [("2026-11-12T10:00:00", "Вопрос проекта Б", "Ответ проекта Б.")],
    )
    assert op_client.post(f"/api/projects/{PROJ_B}/memory", json={"enabled": True}).status_code == 200
    op_client.app.state.store.rebuild()

    tr_a = _translator_for(agent_client, cwd, agent_id=AGENT_1, project=PROJ_A)
    tr_b = _translator_for(agent_client, cwd, agent_id=chat_b, project=PROJ_B, session_id="sess-iso-b")

    tr_a.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1, 2], "importance": 3, "log": "Исправный фрагмент проекта А."}]},
    )
    tr_b.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1], "importance": 3, "log": "Исходный фрагмент проекта Б."}]},
    )

    b_folder = chatstore.folder(data_root, PROJ_B, chat_b)
    b_mem = b_folder / "memory"
    b_topics_path = b_mem / "topics.json"
    b_frags_path = b_mem / "fragments.json"
    b_meta_path = b_folder / "meta.json"
    good_topics_bytes = b_topics_path.read_bytes()
    good_frags_bytes = b_frags_path.read_bytes()
    good_meta_bytes = b_meta_path.read_bytes()

    good_topics = json.loads(good_topics_bytes.decode("utf-8"))
    good_frags = json.loads(good_frags_bytes.decode("utf-8"))
    tx_id = good_frags["tx_id"]
    tp_id = good_topics["items"][0]["id"]

    malformed_cases: list[tuple[str, dict, dict]] = [
        (
            "frag.tasks=42",
            good_topics,
            {"seq": 1, "tx_id": tx_id, "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "tasks": 42}]},
        ),
        (
            "frag.tasks=string",
            good_topics,
            {"seq": 1, "tx_id": tx_id, "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "tasks": "tk_synth_str"}]},
        ),
        (
            "topic.tasks=string",
            {"seq": 1, "tx_id": tx_id, "items": [{"id": tp_id, "tasks": "tk_synth_str"}]},
            {"seq": 1, "tx_id": tx_id, "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3}]},
        ),
        (
            "topic.cores=42",
            {"seq": 1, "tx_id": tx_id, "items": [{"id": tp_id, "cores": 42}]},
            {"seq": 1, "tx_id": tx_id, "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3}]},
        ),
        (
            "revoked_invalidations=true",
            good_topics,
            {"seq": 1, "tx_id": tx_id, "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "revoked_invalidations": True}]},
        ),
        (
            "invalidation_edges.tasks_at_accept=42",
            good_topics,
            {
                "seq": 1,
                "tx_id": tx_id,
                "items": [
                    {
                        "id": "fr_01",
                        "topic": tp_id,
                        "turns": [1],
                        "importance": 3,
                        "invalidation_edges": [{"target": "fr_01", "tasks_at_accept": 42}],
                    }
                ],
            },
        ),
        (
            "invalidation_edges.direct_cores_at_accept=string",
            good_topics,
            {
                "seq": 1,
                "tx_id": tx_id,
                "items": [
                    {
                        "id": "fr_01",
                        "topic": tp_id,
                        "turns": [1],
                        "importance": 3,
                        "invalidation_edges": [{"target": "fr_01", "direct_cores_at_accept": "cr_100"}],
                    }
                ],
            },
        ),
        (
            "invalidates=string",
            good_topics,
            {"seq": 1, "tx_id": tx_id, "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "invalidates": "fr_01"}]},
        ),
        (
            "turns=string",
            good_topics,
            {"seq": 1, "tx_id": tx_id, "items": [{"id": "fr_01", "topic": tp_id, "turns": "1", "importance": 3}]},
        ),
        (
            "skipped_turns=42",
            good_topics,
            {"seq": 1, "tx_id": tx_id, "skipped_turns": 42, "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3}]},
        ),
        (
            "work.where=42",
            good_topics,
            {
                "seq": 1,
                "tx_id": tx_id,
                "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "work": {"desc": "demo", "where": 42}}],
            },
        ),
        (
            "work.where=string",
            good_topics,
            {
                "seq": 1,
                "tx_id": tx_id,
                "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "work": {"desc": "demo", "where": "abc"}}],
            },
        ),
        (
            "work.findings=true",
            good_topics,
            {
                "seq": 1,
                "tx_id": tx_id,
                "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "work": {"desc": "demo", "findings": True}}],
            },
        ),
        (
            "work.desc=empty",
            good_topics,
            {
                "seq": 1,
                "tx_id": tx_id,
                "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "work": {"desc": "   "}}],
            },
        ),
        (
            "work.extra_key",
            good_topics,
            {
                "seq": 1,
                "tx_id": tx_id,
                "items": [{"id": "fr_01", "topic": tp_id, "turns": [1], "importance": 3, "work": {"desc": "demo", "extra": 1}}],
            },
        ),
        (
            "invalidation_edges.target_snapshot_by_scope.w_frag=string",
            good_topics,
            {
                "seq": 1,
                "tx_id": tx_id,
                "items": [
                    {
                        "id": "fr_01",
                        "topic": tp_id,
                        "turns": [1],
                        "importance": 3,
                        "invalidation_edges": [
                            {"target": "fr_01", "target_snapshot_by_scope": {"chat:demo": {"w_frag": "bad"}}}
                        ],
                    }
                ],
            },
        ),
    ]

    for label, bad_t, bad_f in malformed_cases:
        b_topics_path.write_text(json.dumps(bad_t, ensure_ascii=False) + "\n", encoding="utf-8")
        b_frags_path.write_text(json.dumps(bad_f, ensure_ascii=False) + "\n", encoding="utf-8")
        for lock_file in data_root.rglob("*.lock"):
            lock_file.unlink(missing_ok=True)

        # 1. Project A continues working cleanly (200 OK, zero impact from Project B corruption)!
        res_a = tr_a.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})
        assert "Исправный фрагмент проекта А." in res_a["packet"], label

        # 2. Project B refuses with 409 and zero disk writes!
        snap_b = _disk_snapshot(data_root)
        with pytest.raises(mcp.ApiError, match="409:") as exc_b:
            tr_b.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})
        assert exc_b.value is not None, label
        assert _disk_snapshot(data_root) == snap_b, label

    # Also check malformed meta.json project=42, malformed markup.json by_turn entry, and turn_incoming.json entry on B:
    b_topics_path.write_bytes(good_topics_bytes)
    b_frags_path.write_bytes(good_frags_bytes)

    b_meta_path.write_text('{"project": 42}\n', encoding="utf-8")
    assert "Исправный фрагмент проекта А." in tr_a.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})["packet"]
    with pytest.raises(mcp.ApiError, match="409:"):
        tr_b.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})
    b_meta_path.write_bytes(good_meta_bytes)

    b_markup_path = b_mem / "markup.json"
    for bad_markup in (
        '{"by_turn": {"1": 42}}\n',
        '{"by_turn": {"1": {"u": {"entries": 42}}}}\n',
        '{"by_turn": {"1": {"u": {"entries": [{"weight": 3, "ranges": "bad"}]}}}}\n',
        '{"by_turn": {"1": {"u": {"entries": [{"weight": 3, "ranges": [[-1, 3]]}]}}}}\n',
        '{"by_turn": {"1": {"u": {"entries": [{"weight": 3, "ranges": [[5, 2]]}]}}}}\n',
        '{"by_turn": {"1": {"u": {"ranges": [[-1, 3]]}}}}\n',
        '{"by_turn": {"1": {"u": {"ranges": [[5, 2]]}}}}\n',
    ):
        b_markup_path.write_text(bad_markup, encoding="utf-8")
        assert "Исправный фрагмент проекта А." in tr_a.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})["packet"]
        with pytest.raises(mcp.ApiError, match="409:"):
            tr_b.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})
    b_markup_path.unlink()

    b_inc_path = b_mem / "turn_incoming.json"
    b_inc_path.write_text('{"by_turn": {"1": "msg_synth_one"}}\n', encoding="utf-8")
    assert "Исправный фрагмент проекта А." in tr_a.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})["packet"]
    with pytest.raises(mcp.ApiError, match="409:"):
        tr_b.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})
    b_inc_path.unlink()

    # 3. After repairing Project B's files, MemoryIndex automatically recovers and Project B succeeds (200 OK)!
    res_b_recovered = tr_b.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})
    assert "Исходный фрагмент проекта Б." in res_b_recovered["packet"]


def test_stage2c_end_to_end_telemetry_stop_proof_ack_watcher_backup_delete_and_doctor(synth_env) -> None:
    """End-to-end Wave 2c integration across HTTP/MCP/hooks/storage/admin/doctor:
    - Hook `/memory/context` + `/memory/ack` (`delivery_ack`, `stop_observed`, `problem_observed`) authenticate via
      `X-SP-Stop-Proof`; `/memory/ack` refuses `X-SP-Via: mcp`, operator cookie without proof, and wrong chat proof (`403`).
    - MCP `memory_context` + `chat_memory(expand=...)` + foreign `chat_memory` + `task_thread` + `search` write zero-text
      `read`/`expand`/`bypass` telemetry + `.json.gz` Offline Replay while `GET` endpoints stay 100% zero-write.
    - Nested `/api/settings` saves (`memory.telemetry.replay_retention_days=360`) deep-merge without clobbering
      `memory.experiment.arms`, and active experiment stamps `[exp:...]` badge & refuses mutated `arms` under same `id` (`409`).
    - `watcher.py` ignores `projects/<p>/memory/*` while watching a project literally named `memory`.
    - `backup.py` excludes `projects/<p>/memory/memory_replay/` while archiving `memory_reads.jsonl` and `experiment_state.json`.
    - `project_admin.delete_project_data` moves `projects/<p>/memory/` to `.trash` and bumps `access_epoch`, and `doctorlib.check` runs cleanly.
    """
    import gzip
    import json

    from backend import app_settings, backup, doctorlib, memory_telemetry, msgledger, project_admin
    from backend.watcher import DebouncedHandler as WatcherHandler

    op_client, agent_client, data_root, _ = synth_env
    cwd = data_root / "repo"
    cwd.mkdir(exist_ok=True)
    tr1 = _translator_for(agent_client, cwd, agent_id=AGENT_1, project=PROJ_A)

    canary_log = "УникальныйКанареечныйЛогСклейки2в"
    tr1.call(
        "chat_mark",
        {"mark": [{"topic": "new", "turns": [1, 2], "importance": 3, "log": canary_log}]},
    )

    # 1. Seed experiment in settings.json, then save nested `memory.telemetry.replay_retention_days=360` via /api/settings
    #    and verify deep-merge preserves `memory.experiment.arms`!
    settings_path = data_root / "settings.json"
    chatmarkup_core.atomic_write_json(
        settings_path,
        {
            "memory": {
                "enabled": True,
                "experiment": {
                    "enabled": True,
                    "freeze": False,
                    "id": "exp_synth_2c",
                    "knob": "focus_boost",
                    "arms": {"low": 0.5, "mid": 1.5, "high": 2.5},
                    "max_chats": 10,
                },
            }
        },
    )
    r_save = op_client.post(
        "/api/settings",
        json={"values": {"memory.telemetry.replay_retention_days": 360}},
    )
    assert r_save.status_code == 200, r_save.text
    saved_doc = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved_doc["memory"]["telemetry"]["replay_retention_days"] == 360
    assert saved_doc["memory"]["experiment"]["arms"] == {"low": 0.5, "mid": 1.5, "high": 2.5}
    assert app_settings.load(data_root)["memory.telemetry.replay_retention_days"] == 360

    # P24: refused memory_context call (e.g. budget < 1500 or missing task) while experiment is enabled
    # MUST NOT create experiment_state.json, telemetry.lock, or consume a max_chats slot!
    exp_state_path = memory_telemetry.experiment_state_path(data_root, PROJ_A)
    assert not exp_state_path.exists()
    with pytest.raises(mcp.ApiError, match="422:"):
        tr1.call("memory_context", {"target": {"kind": "chat"}, "budget": 500})
    assert not exp_state_path.exists()
    assert not (memory_telemetry.project_memory_dir(data_root, PROJ_A) / "telemetry.lock").exists()

    # 2. Hook compact call + delivery_ack + stop_observed + problem_observed with X-SP-Stop-Proof.
    a1_folder = chatstore.folder(data_root, PROJ_A, AGENT_1)
    a2_folder = chatstore.folder(data_root, PROJ_A, AGENT_2)
    (a1_folder / msgledger.STOP_TOKEN_FILE).write_text('{"token": "tok-2c-a1"}\n', encoding="utf-8")
    (a2_folder / msgledger.STOP_TOKEN_FILE).write_text('{"token": "tok-2c-a2"}\n', encoding="utf-8")
    proof_a1 = msgledger.stop_proof(data_root, "tok-2c-a1")
    proof_a2 = msgledger.stop_proof(data_root, "tok-2c-a2")

    base = f"/api/chats/{AGENT_1}/memory"
    proof_headers = {msgledger.STOP_PROOF_HEADER: proof_a1}
    before = _disk_snapshot(data_root)
    for via in ("X-SP-Via", "X-Merkhet-Via"):
        for suffix, extra in (
            ("context", {"caller_chat": AGENT_1, "source_tool": "hook_compact", "entry_mode": "compact"}),
            ("ack", {"kind": "stop_observed", "turn": 1}),
        ):
            response = agent_client.post(
                f"{base}/{suffix}", headers={**proof_headers, via: "mcp"},
                json={"agent_id": AGENT_1, "project": PROJ_A, **extra},
            )
            assert response.status_code == 403, response.text

    secret = "private chat text " * 60_000
    for extra in (
        {"kind": "stop_observed", "raw_chat_md_targets": [secret]},
        {"kind": "stop_observed", "raw_chat_md_targets": [AGENT_2] * 129},
        {"kind": "stop_observed", "raw_chat_md_targets": ["../private/chat.md"]},
        {"kind": "problem_observed", "target_ref": secret},
    ):
        response = agent_client.post(
            f"{base}/ack", headers=proof_headers,
            json={"agent_id": AGENT_1, "project": PROJ_A, "turn": 1, **extra},
        )
        assert response.status_code == 422, response.text
    for extra in (
        {"kind": "expand", "requested_addrs": [secret]},
        {"kind": "expand", "requested_addrs": ["1/u"], "expanded_unique_addrs": ["long text"]},
        {"kind": "expand", "requested_addrs": ["1/u"] * 129},
        {"kind": "expand", "requested_addrs": ["1/u"], "target_chat": "private text"},
        {"kind": "bypass", "event_kind": "mcp_search", "target_ref": "query"},
        {"kind": "bypass", "event_kind": "task_thread_detail", "target_ref": "invalid"},
        {"kind": "bypass", "event_kind": "task_thread_detail", "target_ref": "tk_synth." + "1" * 1_000_000},
    ):
        response = agent_client.post(
            f"{base}/observe", headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
            json={"agent_id": AGENT_1, "project": PROJ_A, **extra},
        )
        assert response.status_code == 422, response.text
    assert _disk_snapshot(data_root) == before

    # /memory/ack MUST reject X-SP-Via: mcp, operator cookie without proof, and wrong chat proof!
    assert agent_client.post(
        f"/api/chats/{AGENT_1}/memory/ack",
        headers={mcp.VIA_HEADER: mcp.VIA_VALUE},
        json={"agent_id": AGENT_1, "kind": "stop_observed", "turn": 1},
    ).status_code == 403
    assert op_client.post(
        f"/api/chats/{AGENT_1}/memory/ack",
        json={"agent_id": AGENT_1, "kind": "stop_observed", "turn": 1},
    ).status_code == 403
    assert agent_client.post(
        f"/api/chats/{AGENT_1}/memory/ack",
        headers={msgledger.STOP_PROOF_HEADER: proof_a2},
        json={"agent_id": AGENT_1, "kind": "stop_observed", "turn": 1},
    ).status_code == 403

    r_ctx = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/context",
        headers={msgledger.STOP_PROOF_HEADER: proof_a1},
        json={
            "agent_id": AGENT_1,
            "caller_chat": AGENT_1,
            "project": PROJ_A,
            "entry_mode": "compact",
            "source_tool": "hook_compact",
            "delivery_key": ["sess-2c", "b-1"],
            "session_id": "sess-2c",
            "turn": 2,
        },
    )
    assert r_ctx.status_code == 200, r_ctx.text
    rid_hook = r_ctx.json()["read_id"]
    assert "packet" not in r_ctx.json()

    r_ack = agent_client.post(
        f"/api/chats/{AGENT_1}/memory/ack",
        headers={msgledger.STOP_PROOF_HEADER: proof_a1},
        json={
            "agent_id": AGENT_1,
            "project": PROJ_A,
            "kind": "delivery_ack",
            "delivery_key": ["sess-2c", "b-1"],
            "read_id": rid_hook,
        },
    )
    assert r_ack.status_code == 403
    restored = tr1.call("chat_memory", {"read_id": rid_hook})
    assert "[exp:exp_synth_2c:" in restored["packet"]
    assert restored["next_cursor"] is None

    # MCP expand + bypass tools (foreign raw chat_memory, task_thread, search) + hook stop/problem observations:
    tr1.call("chat_memory", {"expand": ["1/u"], "read_id": rid_hook})
    tr1.call("chat_memory", {"chat": AGENT_2, "depth": "log"})
    r_tk = op_client.post(
        "/api/tasks",
        json={
            "project": PROJ_A,
            "title": "Synth telemetry task",
            "status": "doing",
            "agent_id": "operator",
            "created_date": "2611-12",
            "created_time": "10:00",
        },
    )
    assert r_tk.status_code in (200, 201)
    tk_id = r_tk.json()["metadata"]["id"]
    op_client.app.state.store.rebuild()
    tr1.call("task_thread", {"id": tk_id})
    canary_query = "КанареечныйПоисковыйЗапрос2в"
    tr1.call("search", {"q": canary_query})
    assert agent_client.post(
        f"/api/chats/{AGENT_1}/memory/ack",
        headers={msgledger.STOP_PROOF_HEADER: proof_a1},
        json={
            "agent_id": AGENT_1,
            "project": PROJ_A,
            "kind": "stop_observed",
            "turn": 3,
            "raw_chat_md_targets": [AGENT_2],
        },
    ).status_code == 200
    assert agent_client.post(
        f"/api/chats/{AGENT_1}/memory/ack",
        headers={msgledger.STOP_PROOF_HEADER: proof_a1},
        json={
            "agent_id": AGENT_1,
            "project": PROJ_A,
            "kind": "problem_observed",
            "turn": 3,
            "target_ref": "pb_synth_01",
        },
    ).status_code == 200

    events = memory_telemetry.read_telemetry_events(data_root, PROJ_A)
    kinds = [ev.get("kind") for ev in events]
    assert "read" in kinds and "ack" in kinds and "expand" in kinds and "stop" in kinds
    bypass_kinds = {ev.get("event_kind") for ev in events if ev.get("kind") == "bypass"}
    assert {"raw_chat_memory", "task_thread_detail", "mcp_search", "read_raw_chat_md", "operator_problem"} <= bypass_kinds

    # Zero-text check on both memory_reads.jsonl and memory_replay/<read_id>.json.gz, plus exact Offline Replay!
    reads_bytes = memory_telemetry.reads_log_path(data_root, PROJ_A).read_bytes()
    snap_gz_path = memory_telemetry.replay_snapshot_path(data_root, PROJ_A, rid_hook)
    assert snap_gz_path.is_file()
    snap_bytes = gzip.decompress(snap_gz_path.read_bytes())
    for secret in (canary_log.encode("utf-8"), canary_query.encode("utf-8")):
        assert secret not in reads_bytes and secret not in snap_bytes
    replayed = memory_telemetry.replay_memory_read(data_root, project=PROJ_A, read_id=rid_hook)
    assert replayed["status"] == "ok" and replayed["tokens_est"] == r_ctx.json()["meta"]["tokens_est"]

    # Changed arms disable the experiment. Corrupt persisted state still refuses with 409.
    saved_doc["memory"]["experiment"]["arms"]["high"] = 4.0
    chatmarkup_core.atomic_write_json(settings_path, saved_doc)
    unchanged = exp_state_path.read_bytes()
    tr1.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})
    assert exp_state_path.read_bytes() == unchanged
    saved_doc["memory"]["experiment"]["arms"]["high"] = 2.5
    chatmarkup_core.atomic_write_json(settings_path, saved_doc)
    good_exp_bytes = exp_state_path.read_bytes()
    exp_state_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(mcp.ApiError, match="409:"):
        tr1.call("memory_context", {"target": {"kind": "chat"}, "budget": 2500})
    assert exp_state_path.read_text(encoding="utf-8") == "{corrupt"
    exp_state_path.write_bytes(good_exp_bytes)
    saved_doc["memory"]["experiment"]["enabled"] = False
    chatmarkup_core.atomic_write_json(settings_path, saved_doc)

    # 3. Watcher ignores projects/<p>/memory/* while watching a project literally named "memory"!
    assert WatcherHandler._relevant(str(memory_telemetry.reads_log_path(data_root, PROJ_A)), data_root) is False
    assert WatcherHandler._relevant(str(snap_gz_path), data_root) is False
    assert WatcherHandler._relevant(str(chatstore.folder(data_root, "memory", "synth-ag") / "chat.md"), data_root) is True

    # 4. Backup excludes memory_replay/*.json.gz while keeping memory_reads.jsonl and experiment_state.json!
    archived_rels = {arc for _p, arc in backup.walk_source(data_root)}
    assert f"sp-data/projects/{PROJ_A}/memory/memory_reads.jsonl" in archived_rels
    assert f"sp-data/projects/{PROJ_A}/memory/experiment_state.json" in archived_rels
    assert not any("memory_replay" in arc for arc in archived_rels)
    archived_dirs = {arc for _p, arc in backup.walk_dirs(data_root)}
    assert not any("memory_replay" in arc for arc in archived_dirs)

    # 5. Doctor runs cleanly with Stage 2 memory health check integrated!
    doc_rep = doctorlib.check(op_client.app.state.store)
    assert isinstance(doc_rep["issues"], list)

    # 6. Deleting a project moves projects/<p>/memory/ atomically to .trash and bumps access_epoch!
    make_chat(data_root, "DELPROJ", "synth-del-ag", [("2026-11-12T11:00:00", "Hi", "Ok")])
    op_client.app.state.store.rebuild()
    tr_del = _translator_for(agent_client, cwd, agent_id="synth-del-ag", project="DELPROJ", session_id="s-del")
    rid_del = tr_del.call("memory_context", {"target": {"kind": "chat"}, "budget": 2000})["read_id"]
    assert (data_root / "projects" / "DELPROJ" / "memory" / "memory_reads.jsonl").is_file()
    del_out = project_admin.delete_project_data(op_client.app.state.store, "DELPROJ")
    assert not (data_root / "projects" / "DELPROJ").exists()
    trash_dir = Path(del_out["trash"])
    assert (trash_dir / "projects" / "DELPROJ" / "memory" / "memory_reads.jsonl").is_file()
    with pytest.raises(mcp.ApiError, match="409:.*slice_expired"):
        tr1.call("chat_memory", {"expand": ["1/u"], "read_id": rid_hook})
    _ = rid_del


@pytest.mark.parametrize("mode", ["compact", "handover"])
def test_restore_pages_enforce_owner_access_expiry_and_final_ack(synth_env, monkeypatch, mode):
    from backend import hookshared, memory_delivery, memory_telemetry, msgledger

    op, client, root, _ = synth_env
    cwd = root / "repo"
    cwd.mkdir(exist_ok=True)
    one = _translator_for(client, cwd, agent_id=AGENT_1, project=PROJ_A)
    other = _translator_for(client, cwd, agent_id=AGENT_2, project=PROJ_A, session_id="sess-synth-2")
    folder = chatstore.folder(root, PROJ_A, AGENT_1)
    (folder / msgledger.STOP_TOKEN_FILE).write_text('{"token":"tok-local"}', encoding="utf-8")
    key = ["session", "boundary"]
    payload = {
        "agent_id": AGENT_1, "caller_chat": AGENT_1, "project": PROJ_A, "source_tool": "hook_" + mode,
        "entry_mode": mode, "session_id": key[0], "delivery_key": key,
    }
    def offer():
        response = client.post(
            f"/api/chats/{AGENT_1}/memory/context", json=payload,
            headers={msgledger.STOP_PROOF_HEADER: msgledger.stop_proof(root, "tok-local")},
        )
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(memory_delivery, "PAGE_BYTES", 80)
    observed = []
    monkeypatch.setattr(memory_telemetry, "ack_memory_delivery", lambda *a, **kw: observed.append(kw))
    reply = offer()
    rid = reply["read_id"]
    assert offer() == reply and "packet" not in reply
    path = folder / "memory" / "pending_restore.json"
    chatmarkup_core.atomic_write_json(path, {"pending": [{
        **payload, "read_id": rid, "boundary_key": key[1], "lease_until_ts": 0,
    }], "delivered_boundaries": []})
    with pytest.raises(mcp.ApiError, match="403"):
        other.call("chat_memory", {"read_id": rid})
    for bad in ("1", "１２", "²", "-1", " " * 40, 1, False):
        with pytest.raises(mcp.ApiError, match="422|cursor is text"):
            one.call("chat_memory", {"read_id": rid, "cursor": bad})
    first = one.call("chat_memory", {"read_id": rid})
    assert first["next_cursor"] and not observed
    assert one.call("chat_memory", {"read_id": rid}) == first
    assert hookshared.read_restore_doc(path)["pending"]
    parts = [first["packet"]]
    cursor = first["next_cursor"]
    while cursor:
        assert not observed
        args = {"read_id": rid, "cursor": cursor}
        page = one.call("chat_memory", args)
        parts.append(page["packet"])
        cursor = page["next_cursor"]
    assert "".join(parts) == "".join(memory_delivery._packets[rid].pages)
    assert one.call("chat_memory", args) == page
    assert len(observed) == 1 and observed[0]["read_id"] == rid
    assert not hookshared.read_restore_doc(path)["pending"]
    assert bool(hookshared.carried_deliveries(folder)) == (mode == "compact")
    hookshared.set_chat_feature_choice(root, AGENT_1, "memory", False)
    with pytest.raises(mcp.ApiError, match="409"):
        one.call("chat_memory", {"read_id": rid})
    hookshared.set_chat_feature_choice(root, AGENT_1, "memory", True)
    memory_delivery._packets[rid].expires = 0
    with pytest.raises(mcp.ApiError, match="slice_expired"):
        one.call("chat_memory", {"read_id": rid})
    assert offer()["read_id"] != rid

def test_restore_pages_preserve_utf8_boundaries():
    import json

    from backend import memory_delivery

    limit = memory_delivery.PAGE_BYTES
    for symbol in ("a", "я", "界", "🙂", "\\", '"', "\n", "\x01"):
        for offset in range(5):
            text = "x" * (limit - offset) + symbol * limit
            pages = memory_delivery._pages(text)
            assert "".join(pages) == text
            assert all(p and len(json.dumps(p, ensure_ascii=False).encode()) - 2 <= limit for p in pages)


def test_mcp_turn_pages(synth_env):
    import json

    _, client, root, _ = synth_env
    make_chat(root, PROJ_A, AGENT_2, [("2026-11-11T12:00:00", "u", "a")] * 4096, session_ref="sess-202")
    tr = _translator_for(client, root, agent_id=AGENT_2)
    marked = tr.call("chat_mark", {"skipped_turns": "1-4096"})
    read = tr.call("chat_memory", {})
    for response in (marked, read):
        coverage = response["coverage"]
        assert coverage["unmarked_turns"] == {"count": 4096, "ranges": ["1-4096"]}
        assert coverage["skipped_turns"] == coverage["unmarked_turns"]
        assert len(json.dumps(response, indent=1).encode()) < 2048
    for bad in (0, -1, False, True, 1.5, "1", "１", "²", 2**31):
        with pytest.raises(mcp.ApiError):
            tr.call("chat_memory", {"turn_page": bad})
    assert tr.call("chat_memory", {"turn_page": 2})["coverage"]["unmarked_turns"]["ranges"] == []


def test_turn_page_boundaries():
    import random

    rng = random.Random(43)
    for n in (*range(70), 6000):
        turns = sorted(rng.sample(range(1, 2*n + 1), n))
        found = []
        page = 1
        while True:
            span = chatmarkup_core._format_turn_span(turns[::-1] + turns, page)
            assert span["count"] == n
            assert len(span["ranges"]) <= 16
            for run in span["ranges"]:
                ends = run.split("-")
                found.extend(range(int(ends[0]), int(ends[-1]) + 1))
            if "next_turn_page" not in span:
                break
            assert span["remaining_turns"] == n - len(found)
            tail = set(turns[len(found):])
            assert span["remaining_ranges"] == sum(t - 1 not in tail for t in tail)
            assert span["next_turn_page"] == page + 1
            page += 1
        assert found == turns
    sparse = list(range(1, 80, 2))
    hint = chatmarkup_core._debt_preview(sparse)
    assert "ещё 24 диапазонов, 24 ходов" in hint and "chat_memory(turn_page=1)" in hint
    frag = {"turns": sparse}
    projected = mcp.mcp_memory_context.compact_turns({"fragments": [frag], "expanded": {"fr_01": frag}}, 2)
    for item in (projected["fragments"][0], projected["expanded"]["fr_01"]):
        assert item["turns"]["ranges"] == list(map(str, sparse[16:32]))
    assert frag["turns"] == sparse
    write = {"skipped_turns": sparse, "coverage": {"unmarked_turns": sparse}}
    reply = mcp.mcp_memory_context.compact_turns(write)
    assert reply["skipped_turns"]["next_turn_page"] == 1
    assert reply["coverage"]["unmarked_turns"]["next_turn_page"] == 1
