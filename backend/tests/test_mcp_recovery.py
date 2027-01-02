"""The MCP translator when the server is not answering well: down, being
restarted, something else on the port, or restarted with new fields. Every
agent write passes here; test_mcp.py covers the server answering well."""

from __future__ import annotations

import http.client
import http.server
import json
import re
import threading
import time
from typing import Any

import pytest

from tests.conftest import free_port

from backend import mcp


class _Answers(http.server.BaseHTTPRequestHandler):
    """/plain answers text, /missing a 404 with FastAPI's detail."""

    def do_GET(self) -> None:  # noqa: N802 — the handler's own name
        if self.path == "/plain":
            body, status, kind = b"<html>not us</html>", 200, "text/html"
        else:
            body, status, kind = json.dumps({"detail": "no such task"}).encode(), 404, "application/json"
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture()
def other_server():
    with http.server.HTTPServer(("127.0.0.1", 0), _Answers) as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{srv.server_address[1]}"
        finally:
            srv.shutdown()
            thread.join()


def test_a_refusal_carries_the_servers_own_words(other_server) -> None:
    with pytest.raises(mcp.ApiError, match="^404: no such task$"):
        mcp.Api(other_server).get("/missing")


def test_something_else_on_the_port_is_named_not_a_crash(other_server) -> None:
    with pytest.raises(mcp.ApiError, match="did not answer in JSON"):
        mcp.Api(other_server).get("/plain")


@pytest.mark.parametrize("method", ["POST", "GET"])
def test_no_server_is_named_with_its_address(method) -> None:
    base = f"http://127.0.0.1:{free_port()}"
    with pytest.raises(mcp.ApiError, match="cannot reach the Slightly Parallel server at " + base) as error:
        mcp.Api(base)._call(method, "/api/schema")
    assert "may have happened" not in str(error.value)


@pytest.mark.parametrize("failure", [
    http.client.RemoteDisconnected("closed"),
    ConnectionResetError("reset"),
    http.client.BadStatusLine("not HTTP"),
    http.client.IncompleteRead(b'{"part":'),
    TimeoutError("timed out"),
])
def test_post_reports_that_a_transport_failure_can_follow_a_write(monkeypatch, failure) -> None:
    def interrupted(request, *, timeout):
        assert request.data == b'{"summary": "done"}'
        raise failure

    monkeypatch.setattr(mcp._DIRECT, "open", interrupted)
    with pytest.raises(mcp.ApiError, match=r"^No answer .*The write may have happened\. Check before retrying\."):
        mcp.Api("http://127.0.0.1:8123").post("/api/tasks/example/report", {"summary": "done"})


def test_connect_timeout_does_not_say_the_post_might_have_happened(monkeypatch):
    def timed_out(*_args, **_kwargs):
        raise TimeoutError("connect timed out")

    monkeypatch.setattr(http.client.HTTPConnection, "connect", timed_out)
    with pytest.raises(mcp.ApiError, match=r"^cannot reach .*connect timed out") as error:
        mcp.Api("http://127.0.0.1:8123").post("/api/tasks/example/report", {"summary": "done"})
    assert "may have happened" not in str(error.value)


SCHEMA = {"lenses": [{"name": "decision", "base": "decisions", "fields": ["decision", "why"],
                      "text_fields": ["decision", "why"]}], "vocabularies": {}}


class _Restarting(mcp.Api):
    """A server that is down for the first ``down`` calls."""

    def __init__(self, down: int, schema: dict = SCHEMA) -> None:
        super().__init__("http://unused")
        self.down, self.schema, self.calls = down, schema, 0

    def get(self, path: str) -> Any:
        self.calls += 1
        if self.calls <= self.down:
            raise mcp.ApiError("cannot reach the Slightly Parallel server")
        return self.schema


def test_a_server_restarting_at_the_first_call_is_waited_for(monkeypatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    api = _Restarting(down=3)
    tr = mcp.Translator(api, cwd="/x")   # the first try at start fails quietly
    assert tr.schema is None
    tr.ensure()
    assert tr.lenses["decision"]["base"] == "decisions" and api.calls == 4


def test_a_server_that_stays_down_is_said_after_the_wait(monkeypatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(mcp, "SCHEMA_RETRY_S", 0.0)
    tr = mcp.Translator(_Restarting(down=10**6), cwd="/x")
    with pytest.raises(mcp.ApiError, match="cannot reach"):
        tr.ensure()


@pytest.mark.parametrize(("tool", "args", "hint"), [
    ("task_control", {"op": "move", "id": "tk_a", "to": "BETA"}, "task_control takes no argument to — it takes:"),
    ("core_attach", {"id": "cr_a", "turn": 5},
     "core_attach takes no argument turn — use core_attach {id, message?, task_id?, note?}"),
    ("carry_brief", {"turn": 5, "text": "brief"},
     "carry_brief takes no argument turn — use carry_brief {message, text}"),
    ("publish_attach", {"id": "pu_a", "links": []}, "use publish_write {id, images?, links?}"),
])
def test_a_cold_call_refuses_the_old_argument_without_a_schema_request(monkeypatch, tool, args, hint) -> None:
    monkeypatch.setattr(mcp, "SCHEMA_RETRY_S", 0.0)
    api = _Restarting(down=10**6)
    tr = mcp.Translator(api, cwd="/x")
    assert tr.schema is None
    calls = api.calls

    with pytest.raises(mcp.ApiError, match=re.escape(hint)):
        tr.call(tool, args)

    assert api.calls == calls


@pytest.mark.parametrize(("tool", "args", "hint"), [
    ("message", {"to": "cc-example0", "text": ["hello"]}, "text is text, not a list"),
    ("entrypoint_stop", {"id": "ep_x", "text": ["hello"]}, "text is text, not a list"),
    ("usage_prices_write", {"models": []}, "models is an object, not a list"),
    ("messages", {"recent": True}, "recent is an integer, not a boolean"),
    ("update_entry", {"lens": "decision", "id": "dc_x", "changes": []},
     "changes is an object, not a list"),
    ("task_control", {"op": "commits", "id": "tk_x", "shas": [123]}, "shas[0] is text, not an integer"),
    ("entrypoint_way", {"id": "ep_x", "way": {"name": ["entry"], "kind": "page"}},
     "way.name is text, not a list"),
    ("task", {"op": "done", "id": "tk_x", "summary": "done", "evidence": [{"label": [1]}]},
     "evidence[0].label is text, not a list"),
    ("note_write", {"text": "# Note", "kind": "plan", "images": [{"path": 42}]},
     "images[0].path is text, not an integer"),
])
def test_bad_argument_shapes_are_refused_before_a_schema_or_identity_request(monkeypatch, tool, args, hint):
    monkeypatch.setattr(mcp, "SCHEMA_RETRY_S", 0.0)
    api = _Restarting(down=10**6)
    translator = mcp.Translator(api, cwd="/absent")
    calls = api.calls

    with pytest.raises(mcp.ApiError, match=re.escape(hint)):
        translator.call(tool, args)

    assert api.calls == calls


def test_empty_argument_list_is_not_treated_as_an_empty_object():
    api = _Restarting(down=0)
    translator = mcp.Translator(api, cwd="/absent")
    calls = api.calls
    reply = mcp.handle(translator, {"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                                   "params": {"name": "doctor", "arguments": []}})
    assert reply["result"]["isError"] is True
    assert reply["result"]["content"][0]["text"] == "arguments is an object, not a list"
    assert api.calls == calls


def test_new_fields_after_a_restart_are_read_once_a_minute() -> None:
    api = _Restarting(down=0)
    tr = mcp.Translator(api, cwd="/x")
    api.schema = {**SCHEMA, "lenses": [{**SCHEMA["lenses"][0], "fields": ["decision", "why", "source"]}]}
    assert tr._refresh("decision") is True
    assert "source" in tr.lenses["decision"]["fields"]
    calls = api.calls
    assert tr._refresh("decision") is False and api.calls == calls   # not again within the minute


def test_a_bad_line_on_stdin_does_not_end_the_loop() -> None:
    tr = mcp.Translator(_Restarting(down=0), cwd="/x")
    assert mcp.handle(tr, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert mcp.handle(tr, {"jsonrpc": "2.0", "id": 1, "method": "nope"})["error"]["code"] == -32601
    reply = mcp.handle(tr, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "no_such_tool", "arguments": {}}})
    assert reply["result"]["isError"] is True and "unknown tool" in reply["result"]["content"][0]["text"]
