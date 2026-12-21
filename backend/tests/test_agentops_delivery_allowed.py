"""Cancelled requests must stay in the ledger without waking the former executor."""
import subprocess
import sys
from pathlib import Path

import pytest

from backend import app_settings, msgdeliver, msgledger as ledger
from backend.agent_roles import SETTING
from backend.agentops import delivery
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, call, prepare, setup_team


def assign(view):
    data = prepare(view, *setup_team(view), "Atlas")
    request = call(view, "ops_request", "Vega", ATLAS, **data)
    key = delivery.PREFIX + request["attempt"]
    message = ledger.find_return(view.data_root, key)
    assert message and "_return_key" not in message
    return message["id"], dict(request=request["request"], expected_version=request["version"])


@pytest.mark.parametrize("action", ["cancel", "replace"])
def test_no_wake(world, action):  # noqa: F811
    root = world.data_root
    mid, change = assign(world)
    if action == "replace":
        change["revision"] = REV | {"sha": "b" * 40}
    call(world, "ops_request", "Sol", ATLAS, action=action, **change)
    assert not ledger.claim_codex(root, mid, "Nova")
    assert not ledger.claim_terminal(root, mid, "Vega")
    guard = ledger.WakeGuard()
    ledger.find(root, mid, guard)
    assert not guard.allowed(root)
    assert all(row["id"] != mid for row in ledger.waiting(root))
    assert ledger.find(root, mid)["wait_reason"] == "request_cancelled"
    if action == "cancel":
        assert not ledger.stop_waiting(root, NOVA)
        assert not ledger.stop_needs_wake(root, NOVA)
        assert not ledger.stop_notice(root, NOVA)
    assert all(row["id"] != mid for row in ledger.claim_for_hook(root, NOVA))
    inbox = ledger.inbox(root, NOVA)
    assert len(inbox["unread"]) == int(action == "replace")
    assert all(row["id"] != mid and "_return_key" not in row for row in inbox["unread"])
    assert not ledger.find(root, mid)["read_at"]


def test_pause_keeps_one_id(world):  # noqa: F811
    root = world.data_root
    mid, _ = assign(world)
    app_settings.save(root, {SETTING: False})
    assert not ledger.inbox(root, NOVA)["unread"]
    assert not ledger.claim_for_hook(root, NOVA)
    assert not ledger.stop_notice(root, NOVA)
    assert not ledger.waiting(root)
    app_settings.save(root, {SETTING: True})
    assert [row["id"] for row in ledger.inbox(root, NOVA)["unread"]] == [mid]
    assert not ledger.inbox(root, NOVA)["unread"]


def test_ordinary_message(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "allowed", lambda *_: pytest.fail("Unexpected AgentOps lookup"))
    row = ledger.add(tmp_path, project="app", from_agent=ATLAS, to_agent=NOVA, text="Sol")
    assert ledger.stop_waiting(tmp_path, NOVA)
    assert ledger.claim_terminal(tmp_path, row["id"], "Vega")
    assert ledger.begin_terminal(tmp_path, row["id"])
    guard = ledger.WakeGuard()
    ledger.find(tmp_path, row["id"], guard)
    assert not guard.bound and guard.allowed(tmp_path)


def test_standalone_hook(world):  # noqa: F811
    root = world.data_root
    mid, change = assign(world)
    script = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("sp_msgledger", sys.argv[1])
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)
print(ledger.stop_waiting(sys.argv[2], sys.argv[3]))
"""
    def pending():
        return subprocess.check_output([sys.executable, "-I", "-S", "-c", script,
                                        str(Path(ledger.__file__)), str(root), NOVA], text=True).strip()
    assert pending() == "True"
    call(world, "ops_request", "Sol", ATLAS, action="cancel", **change)
    assert pending() == "False"
    assert ledger.find(root, mid)


def test_cancel_during_screen_check(world, monkeypatch):  # noqa: F811
    root = world.data_root
    mid, change = assign(world)
    pane = {"id": "Sol", "session": "Vega", "pid": "1"}
    assert ledger.claim_terminal(root, mid, "Vega", "sending")

    def screen(*args, **kwargs):
        call(world, "ops_request", "Sol", ATLAS, action="cancel", **change)
        return "Vega", pane, ""

    monkeypatch.setattr(msgdeliver, "_check", screen)
    monkeypatch.setattr(msgdeliver.termlib, "operator_editing", lambda *_: False)
    monkeypatch.setattr(msgdeliver, "_submit", lambda *_: pytest.fail("Unexpected terminal input"))
    guard = ledger.WakeGuard()
    ledger.find(root, mid, guard)
    sent, reason = msgdeliver._submit_checked(root, "Vega", pane, NOVA, "sp-" + mid, guard=guard)
    assert sent is False and reason == "request no longer available"


def test_unavailable_request_check_keeps_message(world, monkeypatch):  # noqa: F811
    root = world.data_root
    mid, _ = assign(world)

    def unavailable(*_):
        raise ledger.LedgerReadUnavailable("Unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(delivery, "allowed", unavailable)
        assert not ledger.waiting(root)
        assert not ledger.claim_codex(root, mid, "Nova")
        assert not ledger.claim_terminal(root, mid, "Vega")
        assert not ledger.inbox(root, NOVA)["unread"]
        assert ledger.find(root, mid)["wait_reason"] == "request_unavailable"
    assert [row["id"] for row in ledger.inbox(root, NOVA)["unread"]] == [mid]


@pytest.mark.parametrize("state", ["pending", "terminal", "codex", "cancelled"])
def test_stop_preview_and_claim_agree(world, state):  # noqa: F811
    root = world.data_root
    mid, change = assign(world)
    with ledger.editing(root, "id=?", (mid,)) as rows:
        rows[0]["sent_at"] = "2000-01-01T00:00:00+00:00"
    if state == "terminal":
        assert ledger.claim_terminal(root, mid, "Vega")
    if state == "codex":
        assert ledger.claim_codex(root, mid, "Nova")
    if state == "cancelled":
        call(world, "ops_request", "Sol", ATLAS, action="cancel", **change)
    expected = state == "pending"
    assert ledger.stop_waiting(root, NOVA) == expected
    assert ledger.stop_needs_wake(root, NOVA) == expected
    assert bool(ledger.stop_notice(root, NOVA)) == expected
