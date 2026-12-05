"""A standup retry uses the covered day across a stamp change and restart."""

import csv
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from backend import entitylib, mcp
from backend import server as _server
from backend.server import create_app
from tests.conftest import make_chat
from tests.test_mcp_tools_pass_the_gate import _GatedApi

AGENT = "cc-retry001"
ARGS = {"lens": "standup", "fields": {
    "summary": "One report with its answer lost",
    "story": "Same original write and retry.",
    "for_date": "2612-02",
}}


@pytest.mark.parametrize("mode", ["lost_reply", "overlap", "restart", "first_failed"])
@pytest.mark.parametrize("boundary", ["minute", "midnight"])
@pytest.mark.parametrize("implicit", [False, True], ids=["named-day", "implicit-day-with-key"])
def test_one_intended_standup(data_root, monkeypatch, mode, boundary, implicit):
    make_chat(data_root, "ALPHA", AGENT, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity",
                        lambda self: {"project": "ALPHA", "agent_id": AGENT})
    first_stamp, retry_stamp = (
        (("2612-03", "23:59"), ("2612-04", "00:00")) if boundary == "midnight"
        else (("2612-03", "00:25"), ("2612-03", "00:26"))
    )
    entered, waiting, release = Event(), Event(), Event()
    serialized = entitylib.writekeys.serialized
    atomic_write = entitylib.atomic_write

    def observed_intent(root, resource, request):
        if resource == "entity-standup" and entered.is_set():
            waiting.set()
        return serialized(root, resource, request)

    def write_detail(path, text):
        if path.parent.name == "standup_details" and not entered.is_set():
            entered.set()
            if mode == "first_failed":
                raise OSError("injected failure before the CSV and detail commit")
            assert release.wait(8)
        return atomic_write(path, text)

    if mode in ("overlap", "first_failed"):
        monkeypatch.setattr(entitylib, "atomic_write", write_detail)
        monkeypatch.setattr(entitylib.writekeys, "serialized", observed_intent)

    def app():
        return create_app(data_root=data_root, watch=False, run_monitor=False)

    def submit(client, dates, lost=False):
        class Api(_GatedApi):
            def post(self, path, body):
                result = super().post(path, body)
                if lost:
                    raise mcp.UncertainWrite("simulated lost reply after complete HTTP write")
                return result

        tr = mcp.Translator(Api(client), cwd=str(data_root))
        stamp = tr._stamp
        day, minute = dates
        tr._stamp = lambda args=None, **kw: {**stamp(args, **kw), "created_date": day, "created_time": minute}
        if implicit:
            fields = {k: v for k, v in ARGS["fields"].items() if k != "for_date"}
            return tr.call("write_entry", {**ARGS, "fields": fields, "request_id": "implicit-day"})
        return tr.call("write_entry", ARGS)

    with TestClient(app()) as client:
        if mode == "overlap":
            with ThreadPoolExecutor(2) as pool:
                lead = pool.submit(submit, client, first_stamp)
                try:
                    assert entered.wait(5)
                    following = pool.submit(submit, client, retry_stamp)
                    assert waiting.wait(5)
                    assert not following.done()
                finally:
                    release.set()
                first, retry = lead.result(5), following.result(5)
                assert retry["metadata"]["id"] == first["metadata"]["id"]
        elif mode == "first_failed":
            with pytest.raises(OSError, match="injected failure"):
                submit(client, first_stamp)
            retry = submit(client, retry_stamp)
        else:
            with pytest.raises(mcp.UncertainWrite):
                submit(client, first_stamp, lost=True)
            if mode == "lost_reply":
                retry = submit(client, retry_stamp)
    if mode == "restart":
        with TestClient(app()) as resumed:
            retry = submit(resumed, retry_stamp)

    with (data_root / "standups.csv").open(encoding="utf-8") as ledger:
        written = [r for r in csv.DictReader(ledger) if r["agent_id"] == AGENT]
    assert len(written) == 1
    assert retry["metadata"]["id"] == written[0]["id"]
    assert retry["metadata"]["for_date"] == written[0]["for_date"] == "2612-02"
    assert retry["existing"] is (mode != "first_failed")
    expected_stamp = retry_stamp if mode == "first_failed" else first_stamp
    assert (written[0]["created_date"], written[0]["created_time"]) == expected_stamp


def test_conflicting_standup_leaves_no_receipt_and_can_be_corrected(data_root, monkeypatch):
    from tests.refusals import changed, snapshot

    make_chat(data_root, "ALPHA", AGENT, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(_server.AgentsViaMcp, "_enforced", lambda self: True)
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: {"project": "ALPHA", "agent_id": AGENT})
    with TestClient(create_app(data_root=data_root, watch=False, run_monitor=False)) as client:
        tr = mcp.Translator(_GatedApi(client), cwd=str(data_root))
        first = tr.call("write_entry", ARGS)
        before = snapshot(data_root)
        with pytest.raises(mcp.ApiError, match="already written with another summary"):
            tr.call("write_entry", {**ARGS, "request_id": "correct-after-refusal",
                                    "fields": {**ARGS["fields"], "summary": "A conflicting report"}})
        assert changed(before, snapshot(data_root)) == []

        corrected = tr.call("write_entry", {**ARGS, "request_id": "correct-after-refusal"})
        assert corrected["existing"] and corrected["metadata"]["id"] == first["metadata"]["id"]
        accepted = snapshot(data_root)
        with pytest.raises(mcp.ApiError, match="request_id was already used for a different write"):
            tr.call("write_entry", {**ARGS, "request_id": "correct-after-refusal",
                                    "fields": {**ARGS["fields"], "summary": "Changed after acceptance"}})
        assert changed(accepted, snapshot(data_root)) == []
        replay = tr.call("write_entry", {**ARGS, "request_id": "correct-after-refusal"})
        assert replay["existing"] and replay["metadata"]["id"] == first["metadata"]["id"]
