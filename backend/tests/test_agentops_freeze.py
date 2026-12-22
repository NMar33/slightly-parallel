"""Replacement excludes automatic sends, never operator keystrokes."""
from threading import Lock
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import msgdeliver, termlib
from backend.agentops import freeze, mirrors
from backend.agentops.store import Store
from tests.test_agentops_mirrors import focus, receive, screen  # noqa: F401

SID = "abcd1234"


def test_input_stays_live(screen, monkeypatch):  # noqa: F811
    e = screen
    monkeypatch.setattr(Store, "open", lambda *a, **kw: pytest.fail("journal on input path"))
    with e.connect(e.first) as view:
        receive(view)
        receive(view)
        event = focus(view, 80)

        def type_then_resize(cols):
            view.send_json(dict(type="input", data="Sol", generation=event["generation"], typed=True))
            view.send_json(dict(type="resize", generation=event["generation"], cols=cols, rows=30))
            assert receive(view)["cols"] == cols

        before = termlib.operator_revision(e.root, SID)
        type_then_resize(81)
        assert termlib.operator_revision(e.root, SID) == before
        with mirrors.freeze(e.hub, SID, "Atlas", root=e.root) as revision:
            assert receive(view) == event | {"replacing": True, "cols": 81}
            assert revision == before
            type_then_resize(82)
            type_then_resize(83)
            assert termlib.operator_revision(e.root, SID) == before + 2
            assert not termlib.commit_operator_action(e.root, SID, revision, lambda: pytest.fail("stale"))
        assert receive(view) == event | {"replacing": False, "cols": 83}
        type_then_resize(84)
        assert termlib.operator_revision(e.root, SID) == before + 2
        assert e.writes == [b"Sol"] * 4


def test_other_project_keeps_view(screen):  # noqa: F811
    e = screen
    with e.connect(e.second) as other:
        receive(other)
        receive(other)
        with pytest.raises(HTTPException), mirrors.freeze(e.hub, SID, "Atlas", root=e.root):
            pytest.fail("foreign view")
        assert focus(other, 80)["view_id"] == "aov_00000002"


def test_automatic_paths(tmp_path, monkeypatch):
    pane = {"id": "%1", "pid": "1", "session": "$1"}
    monkeypatch.setattr(msgdeliver, "_check", lambda *a, **kw: (SID, pane, ""))
    monkeypatch.setattr(msgdeliver, "_submit", lambda *_: pytest.fail("automatic send"))
    monkeypatch.setattr(msgdeliver.draftdelivery, "saved", lambda *_: pytest.fail("draft"))
    change = Lock()
    hub = SimpleNamespace(session_change=lambda _: change)
    with freeze.socket_delivery(tmp_path, SID) as allowed:
        assert allowed
        with pytest.raises(HTTPException), mirrors.freeze(hub, SID, "Atlas", root=tmp_path):
            pytest.fail("busy socket")
    with mirrors.freeze(hub, SID, "Atlas", root=tmp_path):
        with freeze.socket_delivery(tmp_path, SID) as allowed:
            assert not allowed
        with pytest.raises(HTTPException), mirrors.freeze(hub, SID, "Atlas", root=tmp_path):
            pytest.fail("nested")
        assert msgdeliver._submit_checked(tmp_path, SID, pane, "Atlas", "Vega") == (False, msgdeliver.WHY_BUSY)
        assert msgdeliver._move_draft(tmp_path, SID, "Atlas") == (None, None)
        assert not msgdeliver.restore_draft(tmp_path, SID, automatic=msgdeliver.draftdelivery.AutomaticRestore(0, (), 0))
    assert not freeze.replacing(tmp_path, SID)
    with change, pytest.raises(HTTPException) as error, mirrors.freeze(hub, SID, "Atlas", root=tmp_path):
        pytest.fail("concurrent wake")
    assert error.value.status_code == 409 and not freeze.replacing(tmp_path, SID)
    with pytest.raises(ValueError), mirrors.freeze(hub, SID, "Atlas", root=tmp_path):
        assert change.locked()
        raise ValueError
    assert not change.locked() and not freeze.replacing(tmp_path, SID)
