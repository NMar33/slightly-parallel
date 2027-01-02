"""A write the server answered «busy, retry», and the ID a silent server leaves behind: one write, and never a lost one."""

from __future__ import annotations

from functools import partial

import pytest

from backend import mcp, msgdeliver, taskreview
from backend.file_safety import acquire_flock
from tests.conftest import make_chat
from tests.test_mcp import live_api  # noqa: F401 — a fixture

AGENT = "cc-testsess"
CARD = {"lens": "task", "fields": {"title": "The gate sticks", "status": "agent", "tags": "ag_bug"}}


class Api(mcp.Api):
    """The real client, noting the IDs it sends; ``lose`` answers are written by the server and never arrive."""

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.sent: list[str | None] = []
        self.lose = 0

    def post(self, path, body):
        self.sent.append(body.get("request_id"))
        answer = super().post(path, body)
        if self.lose:
            self.lose -= 1
            raise mcp.UncertainWrite("No answer.")
        return answer


@pytest.fixture()
def agent(live_api, monkeypatch):  # noqa: F811
    url, root, cwd = live_api
    for chat in (AGENT, "cc-peer0001"):
        make_chat(root, "alpha", chat, [("2026-12-03T00:10:00", "start", "ok")])
    monkeypatch.setattr(msgdeliver, "try_delivery", lambda *_: (False, "fixture only"))
    monkeypatch.setattr(taskreview, "acquire_flock", partial(taskreview.acquire_flock, timeout_s=0.05))
    who = {"project": "alpha", "agent_id": AGENT, "session_id": "testsess-full", "identity_source": "process"}
    monkeypatch.setattr(mcp.Translator, "identity", lambda self: who)
    api = Api(url)
    return mcp.Translator(api, cwd=str(cwd)), api, root, who


@pytest.mark.parametrize("source", ["process", "folder"])
def test_a_busy_answer_names_the_id_it_was_sent_under(agent, source) -> None:
    tr, api, root, who = agent
    who["identity_source"] = source
    with acquire_flock(root / taskreview.TASK_DOMAIN_LOCK_NAME), pytest.raises(mcp.BusyServer) as refused:
        tr.call("write_entry", CARD)
    said = str(refused.value)
    assert said.startswith("503: Another task write is still running; retry shortly.") and repr(api.sent[0]) in said, said

    made = tr.call("write_entry", {**CARD, "request_id": api.sent[0]})
    assert not made.get("existing")
    again = tr.call("write_entry", {**CARD, "request_id": api.sent[0]})
    assert again["existing"] and again["metadata"]["id"] == made["metadata"]["id"]


def test_a_busy_title_change_keeps_its_id_and_lands_once(agent) -> None:
    tr, api, root, _who = agent
    card = tr.call("write_entry", CARD)["metadata"]["id"]
    with acquire_flock(root / taskreview.TASK_DOMAIN_LOCK_NAME), pytest.raises(mcp.BusyServer) as refused:
        tr.call("task", {"op": "update", "id": card, "title": "The gate sticks in the rain"})
    said = str(refused.value)
    assert said.startswith("503: Another task write is still running; retry shortly.") and repr(api.sent[-1]) in said, said
    retitled = {"op": "update", "id": card, "title": "The gate sticks in the rain", "request_id": api.sent[-1]}
    assert tr.call("task", retitled)["changed"] == ["title"]
    assert "changed" not in tr.call("task", retitled)


def test_a_busy_answer_leaves_no_id_for_a_later_call(agent) -> None:
    tr, api, root, _who = agent
    with acquire_flock(root / taskreview.TASK_DOMAIN_LOCK_NAME), pytest.raises(mcp.BusyServer):
        tr.call("write_entry", CARD)
    tr.call("write_entry", CARD)
    assert api.sent[1] != api.sent[0]


PING = {"to": "cc-peer0001", "text": "ping"}         # two messages with the same words are two messages


def _lost(tr, api) -> str:
    """A message the server took and never confirmed; the ID it went under."""
    api.lose = 1
    with pytest.raises(mcp.UncertainWrite):
        tr.call("message", PING)
    return api.sent[-1]


def _messages(root) -> list[str]:
    from backend import msgledger

    return [row["text"] for row in msgledger.read_rows(root)]


def test_a_blind_retry_during_a_busy_spell_still_finds_its_first_write(agent) -> None:
    tr, api, root, _who = agent
    first = _lost(tr, api)
    real = api._call

    def busy(*_args):
        raise mcp.BusyServer("503: busy; retry shortly.")

    api._call = busy
    with pytest.raises(mcp.BusyServer, match=first):
        tr.call("message", PING)
    api._call = real
    tr.call("message", PING)
    assert api.sent[-1] == first and _messages(root) == ["ping"]


@pytest.mark.parametrize("between", ["a new ID", "ten minutes"])
def test_a_later_message_with_the_same_words_is_never_swallowed(agent, monkeypatch, between) -> None:
    import time

    tr, api, root, _who = agent
    first = _lost(tr, api)
    if between == "a new ID":
        tr.call("message", {**PING, "request_id": "fresh-2"})
    else:
        at = time.monotonic()
        monkeypatch.setattr(time, "monotonic", lambda: at + mcp.UNCERTAIN_WRITE_S + 1)
    before = len(_messages(root))
    tr.call("message", PING)
    assert api.sent[-1] != first
    assert len(_messages(root)) == before + 1, "a deliberate message was taken for the retry of an old one"


def test_an_id_sent_with_a_corrected_text_does_not_block_the_first_words(agent) -> None:
    """The ID went to other words: the old call must not offer it again and meet a 409 for good."""
    tr, api, root, _who = agent
    real = api._call

    def silent(*_args):
        raise mcp.UncertainWrite("No answer.")

    api._call = silent
    with pytest.raises(mcp.UncertainWrite):
        tr.call("message", PING)
    api._call = real
    tr.call("message", {**PING, "text": "ping, please answer", "request_id": api.sent[-1]})
    tr.call("message", PING)
    assert _messages(root) == ["ping, please answer", "ping"]


def test_a_refused_id_is_not_offered_again(agent) -> None:
    """Another client of the chat used the ID for other words: one 409, then the call goes through."""
    tr, api, root, _who = agent
    real = api._call

    def silent(*_args):
        raise mcp.UncertainWrite("No answer.")

    api._call = silent
    with pytest.raises(mcp.UncertainWrite):
        tr.call("message", PING)
    api._call = real
    mcp.Translator(mcp.Api(api.base), cwd=tr.cwd).call("message", {**PING, "text": "other", "request_id": api.sent[-1]})
    with pytest.raises(mcp.ApiError, match="409"):
        tr.call("message", PING)
    tr.call("message", PING)
    assert _messages(root) == ["other", "ping"]
