"""Intent IDs survive receipt loss without merging separate calls."""

from __future__ import annotations

import csv

import pytest
from fastapi.testclient import TestClient

from backend import mcp
from backend import server as _server
from backend.server import create_app
from tests.conftest import make_chat
from tests.test_mcp_tools_pass_the_gate import _GatedApi
from tests.test_repomap import MAP

ACTOR = "cc-keyed001"
PEER = "cc-keyed002"
PROJECT = "ALPHA"


def _rows(root, path):
    with (root / path).open(encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.parametrize("kind", ["lens", "task", "message", "note", "map", "report", "comment"])
def test_explicit_intent_key_survives_the_server_restart(data_root, monkeypatch, kind):
    for agent in (ACTOR, PEER):
        make_chat(data_root, PROJECT, agent, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": PROJECT, "agent_id": ACTOR})

    def app():
        return create_app(data_root=data_root, watch=False, run_monitor=False)

    def submit(client, request_id, *, changed=False):
        tool, args, field = {
            "lens": ("write_entry", {"lens": "decision", "fields": {"decision": "Use sqlite", "why": "small"}}, "fields"),
            "task": ("write_entry", {"lens": "task", "fields": {"title": "Write one task", "status": "agent",
                     "tags": ["ag_bug"], "description": "One task's description"}}, "fields"),
            "message": ("message", {"to": PEER, "text": "One message"}, "text"),
            "note": ("note_write", {"text": "# A note\n\nOne note.", "kind": "context"}, "text"),
            "map": ("map_write", {"map": MAP, "note": "One map"}, "note"),
            "report": ("task_report", {"id": task_id, "summary": "One report"}, "summary"),
            "comment": ("task_update", {"id": task_id, "comment": "One comment"}, "comment"),
        }[kind]
        if changed:
            if field == "fields":
                name = "title" if kind == "task" else "why"
                args[field] = {**args[field], name: "Changed with the same key"}
            else:
                args[field] += " changed"
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        return tr.call(tool, {**args, "request_id": request_id})

    def identifier(out):
        if kind in ("lens", "task"):
            return out["metadata"]["id"]
        if kind == "message":
            return out["message"]["id"]
        if kind == "note":
            return out["id"], out["version"]
        if kind == "map":
            return out["n"]
        if kind == "comment":
            return out["task"]["id"]
        return out["handover_note_id"]

    with TestClient(app()) as client:
        task_id = ""
        if kind in ("report", "comment"):
            task = client.post("/api/tasks", json={"project": PROJECT, "actor": "operator", "title": "Report here"})
            task.raise_for_status()
            task_id = task.json()["metadata"]["id"]
        first = submit(client, "original")
    with TestClient(app()) as client:
        replay = submit(client, "original")
        assert replay["existing"] is True
        assert identifier(replay) == identifier(first)
        with pytest.raises(mcp.ApiError, match="409:"):
            submit(client, "original", changed=True)
        other = submit(client, "separate")
    if kind in ("map", "report", "comment"):
        assert identifier(first) == identifier(other)
        if kind in ("report", "comment"):
            field = "agent_report" if kind == "report" else "comment"
            assert sum(r["task_id"] == task_id and r["field"] == field
                       for r in _rows(data_root, "task_events.csv")) == 2
    else:
        assert identifier(first) != identifier(other)


def test_note_retry_finishes_the_version_after_a_failed_publish(data_root, monkeypatch):
    from backend import notelib
    from backend.csvio import append_row
    from backend.entities import NOTE_VERSION_COLUMNS

    versions = data_root / notelib.VERSIONS_FILE
    append_row(versions, NOTE_VERSION_COLUMNS, {"id": "nt_legacy#1", "note_id": "nt_legacy", "n": "1", "file": ""})

    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": PROJECT, "agent_id": ACTOR})
    args = {"text": "# A note\n\nKeep the first published version.", "kind": "context", "request_id": "failed"}
    actual_write = notelib.atomic_write

    def refuse_main_document(path, *parts, **opts):
        if path.parent.name == "note_details":
            raise OSError("injected failure before note row publish")
        return actual_write(path, *parts, **opts)

    def app():
        return create_app(data_root=data_root, watch=False, run_monitor=False)

    with TestClient(app()) as client, monkeypatch.context() as patch:
        patch.setattr(notelib, "atomic_write", refuse_main_document)
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        with pytest.raises(OSError, match="injected failure"):
            tr.call("note_write", args)
    legacy, first = _rows(data_root, notelib.VERSIONS_FILE)
    assert legacy["file"] == ""
    with TestClient(app()) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        retried = tr.call("note_write", args)
    assert retried["existing"] is True
    assert retried["id"] == first["note_id"]
    assert retried["version"] == 1
    assert _rows(data_root, notelib.VERSIONS_FILE) == [legacy, first]
    assert [r["id"] for r in _rows(data_root, "notes.csv") if r["agent_id"] == ACTOR] == [first["note_id"]]


def test_overlapping_message_retry_does_not_start_another_delivery(data_root, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend import msgdeliver

    for agent in (ACTOR, PEER):
        make_chat(data_root, PROJECT, agent, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": PROJECT, "agent_id": ACTOR})
    started, release = Event(), Event()
    deliveries = []

    def deliver(root, message_id):
        deliveries.append(message_id)
        started.set()
        assert release.wait(8)
        return False, "no terminal"

    monkeypatch.setattr(msgdeliver, "try_delivery", deliver)
    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as client:
        args = {"to": PEER, "text": "Wait while first delivery is blocked", "request_id": "overlap"}

        def submit():
            return mcp.Translator(_GatedApi(client), cwd=str(data_root)).call("message", args)

        with ThreadPoolExecutor(2) as pool:
            lead = pool.submit(submit)
            try:
                assert started.wait(5)
                replay = pool.submit(submit).result(5)
                assert replay["existing"] is True
            finally:
                release.set()
            first = lead.result(5)
    assert first["message"]["id"] == replay["message"]["id"]
    assert deliveries == [first["message"]["id"]]


@pytest.mark.parametrize("lens", ["scan", "architecture", "standup"])
def test_special_lens_retry_keeps_its_first_target(data_root, monkeypatch, lens):
    from backend.archvocab import GROUPS

    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": PROJECT, "agent_id": ACTOR})
    stamp = mcp.Translator._stamp
    day = "2612-03"
    monkeypatch.setattr(mcp.Translator, "_stamp", lambda tr, args=None, **kw: {
        **stamp(tr, args, **kw), "created_date": day, "created_time": "23:59" if day == "2612-03" else "00:00",
    })

    def app():
        return create_app(data_root=data_root, watch=False, run_monitor=False)

    def submit(client, key, fields):
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        return tr.call("write_entry", {"lens": lens, "fields": fields, "request_id": key})

    def identifier(answer):
        return answer["check_id"] if lens == "architecture" else answer["metadata"]["id"]

    with TestClient(app()) as client:
        if lens == "architecture":
            tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
            scan = tr.call("write_entry", {"lens": "scan", "fields": {"summary": "Review the code"}})
            fields = {"trigger_id": scan["metadata"]["id"], "checked": list(GROUPS)}
            changed = {"checked": list(reversed(GROUPS))}
        elif lens == "scan":
            fields, changed = {"summary": "One scan"}, {"why": "A different write"}
        else:
            fields, changed = {"summary": "One standup"}, {"for_date": "2612-03"}
        first = submit(client, "day-one", fields)
    day = "2612-04"
    with TestClient(app()) as client:
        repeated = submit(client, "day-one", fields)
        assert repeated["existing"] and identifier(repeated) == identifier(first)
        with pytest.raises(mcp.ApiError, match="409:"):
            submit(client, "day-one", {**fields, **changed})
        second = submit(client, "day-two", fields)
    assert not second["existing"] and identifier(second) != identifier(first)


def test_note_retry_keeps_attachments_if_the_version_file_failed(data_root, tmp_path, monkeypatch):
    from backend import notelib
    from tests.test_notes import _png

    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": PROJECT, "agent_id": ACTOR})
    image = tmp_path / "image.png"
    image.write_bytes(_png())
    args = {"text": "# Picture\n\n![Example](image.png)", "kind": "context",
            "images": [{"path": str(image)}], "request_id": "picture-1"}
    actual_write = notelib.atomic_write

    def refuse_version(path, *parts, **opts):
        if path.name.startswith("v001-"):
            raise OSError("injected failure before version publication")
        return actual_write(path, *parts, **opts)

    def app():
        return create_app(data_root=data_root, watch=False, run_monitor=False)

    with TestClient(app()) as client, monkeypatch.context() as patch:
        patch.setattr(notelib, "atomic_write", refuse_version)
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        with pytest.raises(OSError, match="before version publication"):
            tr.call("note_write", args)
    saved_image, = _rows(data_root, "note_images.csv")
    with TestClient(app()) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        answer = tr.call("note_write", args)
    assert [(r["note_id"], r["id"]) for r in _rows(data_root, "note_images.csv")] == [
        (answer["id"], saved_image["id"]),
    ]
    assert [r["note_id"] for r in _rows(data_root, "note_versions.csv")] == [answer["id"]]


def test_report_retry_publishes_its_first_handover(data_root, monkeypatch):
    from backend import notelib

    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": PROJECT, "agent_id": ACTOR})
    actual_write = notelib.atomic_write

    def refuse_publication(path, *parts, **opts):
        if path.parent.name == "note_details":
            raise OSError("injected failure before handover publication")
        return actual_write(path, *parts, **opts)

    def app():
        return create_app(data_root=data_root, watch=False, run_monitor=False)

    with TestClient(app()) as client, monkeypatch.context() as patch:
        task = client.post("/api/tasks", json={"project": PROJECT, "actor": "operator", "title": "Report here"})
        task.raise_for_status()
        task_id = task.json()["metadata"]["id"]
        args = {"id": task_id, "summary": "Same handover", "request_id": "one-report"}
        patch.setattr(notelib, "atomic_write", refuse_publication)
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        with pytest.raises(OSError, match="before handover publication"):
            tr.call("task_report", args)
    first, = _rows(data_root, "note_versions.csv")
    with TestClient(app()) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        out = tr.call("task_report", args)
        assert out["handover_note_id"] == first["note_id"]
    assert _rows(data_root, "note_versions.csv") == [first]
    assert sum(r["task_id"] == task_id and r["field"] == "agent_report"
               for r in _rows(data_root, "task_events.csv")) == 1


def test_old_map_key_returns_its_version_after_the_next_map(data_root, monkeypatch):
    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": PROJECT, "agent_id": ACTOR})
    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        one = {"map": MAP, "note": "one"}
        assert tr.call("map_write", {**one, "request_id": "one"})["n"] == 1
        assert tr.call("map_write", {**one, "request_id": "same-map"})["existing"] is True
        two = {"map": {**MAP, "notes": {"shape": "changed"}}, "request_id": "two"}
        assert tr.call("map_write", two)["n"] == 2
        for key in ("one", "same-map"):
            replay = tr.call("map_write", {**one, "request_id": key})
            assert replay["n"] == 1 and replay["existing"] is True
    assert len(list((data_root / "projects" / PROJECT / "map").glob("v*.json"))) == 2


@pytest.mark.parametrize("recovery", [
    "blind", "explicit", "mcp_restart", "before_commit", "connection_refused", "truncated",
])
def test_mcp_retry_key_is_reused_only_until_a_definite_answer(data_root, monkeypatch, recovery):
    import io
    import re

    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    who = {"project": PROJECT, "agent_id": ACTOR, "session_id": "session-1", "identity_source": "process"}
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: who)

    class LostReplyApi(_GatedApi):
        first_answer: dict | None = None
        first_key: str | None = None
        attempts = 0

        def post(self, path, body):
            self.attempts += 1
            if recovery == "connection_refused" and self.attempts == 2:
                raise self._transport_error("POST", mcp._ConnectFailure("refused"))
            if self.attempts > 1:
                return super().post(path, body)
            self.first_key = body["request_id"]
            if recovery != "before_commit":
                self.first_answer = super().post(path, body)
            if recovery == "truncated":
                with monkeypatch.context() as patch:
                    patch.setattr(mcp._DIRECT, "open", lambda *args, **kw: io.BytesIO(b'{"metadata":'))
                    return mcp.Api._call(self, "POST", path, body)
            raise mcp.UncertainWrite("No answer. The write may have happened.")

    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as client:
        api = LostReplyApi(client)
        tr = mcp.Translator(api, cwd=str(data_root))
        original_stamp = tr._stamp
        date_and_time = ["2612-03", "23:59"]
        tr._stamp = lambda args=None, **kw: {
            **original_stamp(args, **kw), "created_date": date_and_time[0], "created_time": date_and_time[1],
        }
        args = {"lens": "decision", "fields": {"decision": "A deliberate write", "why": "test retry"}}
        with pytest.raises(mcp.UncertainWrite) as lost:
            tr.call("write_entry", args)
        first = api.first_answer["metadata"]["id"] if api.first_answer else None
        shown = re.search(r"request_id '([^']+)'", str(lost.value))
        assert shown is not None and shown.group(1) == api.first_key
        key = shown.group(1)
        date_and_time[:] = ["2612-04", "00:00"]

        if recovery == "mcp_restart":
            tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        if recovery == "connection_refused":
            with pytest.raises(mcp.ApiError, match="cannot reach"):
                tr.call("write_entry", args)
        options = {"request_id": key} if recovery in ("explicit", "mcp_restart") else {}
        replay = tr.call("write_entry", {**args, **options})
        if first is not None:
            assert replay["metadata"]["id"] == first and replay["existing"] is True
        else:
            assert replay["existing"] is False
            assert tr.call("write_entry", {**args, "request_id": key})["metadata"]["id"] == replay["metadata"]["id"]
        new = tr.call("write_entry", args)
        assert not new["existing"] and new["metadata"]["id"] != replay["metadata"]["id"]
    mine = [r for r in _rows(data_root, "decisions.csv") if r["agent_id"] == ACTOR]
    assert len(mine) == 2


@pytest.mark.parametrize("kind", ["decision", "task", "scan", "architecture", "report", "comment"])
def test_automatic_key_preserves_legacy_repeats(data_root, monkeypatch, kind):
    from backend import taskretry
    from backend.archvocab import GROUPS

    when = 1_800_000_000_000_000_000
    monkeypatch.setattr(taskretry, "now_ns", lambda: when)
    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {
        "agent_id": ACTOR, "project": PROJECT, "session_id": "session-1", "identity_source": "thread",
    })
    actual_stamp = mcp.Translator._stamp
    stamp = ("2612-03", "23:59")
    monkeypatch.setattr(mcp.Translator, "_stamp", lambda self, args=None, **kw: {
        **actual_stamp(self, args, **kw), "created_date": stamp[0], "created_time": stamp[1],
    })

    class LoseNextAnswer(_GatedApi):
        lost_key = ""

        def post(self, path, body):
            answer = super().post(path, body)
            if not self.lost_key:
                self.lost_key = body["request_id"]
                raise mcp.UncertainWrite("No answer.")
            return answer

    def app():
        return create_app(data_root=data_root, watch=False, run_monitor=False)

    def identifier(answer):
        if kind == "architecture":
            return answer["check_id"]
        if kind == "report":
            return answer["handover_note_id"]
        if kind == "comment":
            return answer["task"]["id"]
        return answer["metadata"]["id"]

    with TestClient(app()) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        tool, args = "write_entry", {}
        if kind == "task":
            args = {"lens": kind, "fields": {"title": "One task", "status": "agent",
                                            "tags": "ag_idea", "description": "Same intent"}}
        elif kind == "scan":
            args = {"lens": kind, "fields": {"summary": "One scan"}}
        elif kind == "architecture":
            scan = tr.call(tool, {"lens": "scan", "fields": {"summary": "One scan"}})
            args = {"lens": kind, "fields": {"trigger_id": scan["metadata"]["id"], "checked": list(GROUPS)}}
        elif kind in ("report", "comment"):
            row = client.post("/api/tasks", json={"project": PROJECT, "actor": "operator", "title": "Task"})
            row.raise_for_status()
            task_id = row.json()["metadata"]["id"]
            if kind == "report":
                tool, args = "task_report", {"id": task_id, "summary": "One report"}
            else:
                tool, args = "task_update", {"id": task_id, "comment": "One comment"}
        else:
            args = {"lens": "decision", "fields": {"decision": "One decision", "why": "The reason"}}
        first = tr.call(tool, args)
        same = tr.call(tool, args)
        assert same["existing"] and identifier(same) == identifier(first)
        api = LoseNextAnswer(client)
        translator = mcp.Translator(api, cwd=str(data_root))
        with pytest.raises(mcp.UncertainWrite):
            translator.call(tool, args)
    stamp = ("2612-04", "00:00")
    when += taskretry.WINDOW_NS * 2
    with TestClient(app()) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        replay = tr.call(tool, {**args, "request_id": api.lost_key})
        assert replay["existing"] and identifier(replay) == identifier(first)
        separate = tr.call(tool, {**args, "request_id": "a different intent"})
        assert not separate.get("existing")
        if kind not in ("comment", "report"):
            assert identifier(separate) != identifier(first)
    if kind in ("comment", "report"):
        field = "comment" if kind == "comment" else "agent_report"
        assert sum(row["task_id"] == task_id and row["field"] == field
                   for row in _rows(data_root, "task_events.csv")) == 2


@pytest.mark.parametrize("changed", [False, True])
def test_an_explicit_retry_during_the_first_automatic_write_keeps_one_row(data_root, monkeypatch, changed):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    from backend import writekeys

    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    entered, follower, release = Event(), Event(), Event()
    reserve = writekeys.reserve

    def pause_before_reserving(root, resource, key, payload, candidate, **opts):
        if resource == "entity-decision" and not entered.is_set():
            entered.set()
            assert release.wait(8)
        return reserve(root, resource, key, payload, candidate, **opts)

    monkeypatch.setattr(writekeys, "reserve", pause_before_reserving)
    body = {"project": PROJECT, "agent_id": ACTOR, "decision": "One decision", "why": "Same intent",
            "request_id": "reported-key", "created_date": "2612-03", "created_time": "23:59"}
    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as client:
        def submit(automatic):
            args = {**body, writekeys.AUTOMATIC: True} if automatic else {
                **body, "created_date": "2612-04", "created_time": "00:00",
            }
            if not automatic:
                if changed:
                    args["why"] = "A different intended write"
                follower.set()
            return _GatedApi(client).post("/api/decisions", args)

        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(submit, True)
            try:
                assert entered.wait(5)
                retry = pool.submit(submit, False)
                assert follower.wait(5)
                with pytest.raises(TimeoutError):
                    retry.result(0.3)
            finally:
                release.set()
            saved = first.result(5)
            if changed:
                with pytest.raises(mcp.ApiError, match="409:"):
                    retry.result(5)
            else:
                replay = retry.result(5)
                assert replay["existing"] and replay["metadata"]["id"] == saved["metadata"]["id"]
    assert sum(row["agent_id"] == ACTOR for row in _rows(data_root, "decisions.csv")) == 1


def test_an_accepted_automatic_key_survives_a_later_edit(data_root, monkeypatch):
    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {
        "agent_id": ACTOR, "project": PROJECT, "session_id": "session-1", "identity_source": "thread",
    })

    class LoseAnswer(_GatedApi):
        def post(self, path, body):
            self.answer = super().post(path, body)
            self.key = body["request_id"]
            raise mcp.UncertainWrite("No answer.")

    def app():
        return create_app(data_root=data_root, watch=False, run_monitor=False)

    args = {"lens": "decision", "fields": {"decision": "One decision", "why": "First words."}}
    with TestClient(app()) as client:
        api = LoseAnswer(client)
        with pytest.raises(mcp.UncertainWrite):
            mcp.Translator(api, cwd=str(data_root)).call("write_entry", args)
        original = api.answer["metadata"]["id"]
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        tr.call("update_entry", {"lens": "decision", "id": original, "changes": {"why": "New words."}})
    with TestClient(app()) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        answer = tr.call("write_entry", {**args, "request_id": api.key})
    assert answer["existing"] and answer["metadata"]["id"] == original
    assert answer["text"]["why"] == "New words."


@pytest.mark.parametrize("invalid", ["", " ", "x" * 129, None])
def test_explicit_invalid_request_id_is_never_replaced(data_root, monkeypatch, invalid):
    make_chat(data_root, PROJECT, ACTOR, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": PROJECT, "agent_id": ACTOR})
    args = {"lens": "decision", "fields": {"decision": "A rejected write"}, "request_id": invalid}
    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as client:
        api = _GatedApi(client)
        tr = mcp.Translator(api, cwd=str(data_root))
        with pytest.raises(mcp.ApiError, match="request_id"):
            tr.call("write_entry", args)
        assert not any(method == "POST" for method, *_ in api.calls)


def test_mcp_retries_distinguishable_helpers_independently(data_root, monkeypatch):
    for agent in (ACTOR, PEER):
        make_chat(data_root, PROJECT, agent, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    caller = ACTOR
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {
        "project": PROJECT, "agent_id": caller, "session_id": f"session-{caller}", "identity_source": "thread",
    })
    accepted = {}

    class LoseFirstPerCaller(_GatedApi):
        def post(self, path, body):
            result = super().post(path, body)
            if caller not in accepted:
                accepted[caller] = result["metadata"]["id"]
                raise mcp.UncertainWrite("No answer.")
            return result

    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as client:
        tr = mcp.Translator(LoseFirstPerCaller(client), cwd=str(data_root))
        args = {"lens": "decision", "fields": {"decision": "Same text from two helpers", "why": "test scope"}}
        for agent in (ACTOR, PEER):
            caller = agent
            with pytest.raises(mcp.UncertainWrite):
                tr.call("write_entry", args)
        for caller in (PEER, ACTOR):
            replay = tr.call("write_entry", args)
            assert replay["existing"] and replay["metadata"]["id"] == accepted[caller]
        assert accepted[ACTOR] != accepted[PEER]
