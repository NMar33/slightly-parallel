"""A stale or incomplete terminal listing cannot release a writer."""

from types import SimpleNamespace

import pytest

from backend import termlib
from backend.terminal_hub import TerminalHub


@pytest.mark.parametrize("backend,state,alive,expected", [
    ("tmux", "ended", False, True),
    ("tmux", "asleep", True, False),
    ("tmux", "working", False, False),
    ("plain", "asleep", False, True),
    ("plain", "ended", True, False),
    ("plain", "ended", None, False),
    ("plain", "unknown", False, False),
    ("other", "ended", False, False),
])
def test_exit_evidence(tmp_path, monkeypatch, backend, state, alive, expected):
    hub = TerminalHub(lambda *_: pytest.fail(), lambda *_: None)
    row = dict(id="Sol", server="42", backend=backend, state=state, agent_id="Atlas", project="Vega")

    def listing(root, *, fresh_links):
        assert root == tmp_path and fresh_links
        if alive is False:
            hub.sessions.pop("Sol", None)
        return [row]

    monkeypatch.setattr(hub, "listing", listing)
    monkeypatch.setattr(termlib, "tmux_ended", lambda *_: not alive)
    monkeypatch.setattr(termlib, "tmux_server_pid", lambda *_: "42")
    session = SimpleNamespace(alive=lambda: alive) if alive is not None else None
    if session:
        monkeypatch.setitem(hub.sessions, "Sol", session)
    assert not hub.confirmed_stopped(tmp_path, "Sol", agent_id="Nova", project="Vega")
    assert not hub.confirmed_stopped(tmp_path, "Sol", agent_id="Atlas", project="Sirius")
    assert not hub.confirmed_stopped(tmp_path, "Astra", agent_id="Atlas", project="Vega")
    if session:
        monkeypatch.setitem(hub.sessions, "Sol", session)
    assert hub.confirmed_stopped(tmp_path, "Sol", agent_id="Atlas", project="Vega") is expected
    if backend == "tmux":
        for pid in ("", "43"):
            row["server"] = pid
            assert not hub.confirmed_stopped(tmp_path, "Sol", agent_id="Atlas", project="Vega")
