"""Cwd is an observation of a live, bound pane, never a saved directory."""
from types import SimpleNamespace

import pytest

from backend import app_settings, msgdeliver, termlib
from backend.db import ViewStore
from backend.agentops.terminal_cwd import observed
from backend.terminal_hub import TerminalHub


@pytest.mark.parametrize("case", ["active", "plain", "server", "changed", "pid", "gone", "ended", "control", "remembered", "switched"])
def test_observation(tmp_path, monkeypatch, case):
    row = dict(agent_id="Atlas", backend="tmux", state="working", cwd=str(tmp_path))
    pane = dict(pid="42", dead=False)
    if case == "plain":
        row["backend"] = "plain"
    if case == "server":
        row["role"] = "server"
    if case == "ended":
        row["state"] = "ended"
    calls = []

    def listed(root, sid, *, fresh_links):
        assert fresh_links
        return row

    def read(*args):
        calls.append(args[1])
        if case == "changed":
            row["agent_id"] = "Nova"
        if case == "pid":
            pane["pid"] = "43"
        assert args[-1] == "#{pane_pid}\t#{pane_current_path}"
        pid = "43" if case == "switched" else "42"
        value = pid + "\t" + str(tmp_path) + ("\r" if case == "control" else "")
        return SimpleNamespace(returncode=int(case == "gone"), stdout=value)

    monkeypatch.setattr(msgdeliver, "occupant_why", lambda *a, **k: "unknown" if case == "remembered" else "")
    monkeypatch.setattr(termlib, "tmux_read", read)
    monkeypatch.setattr(termlib, "tmux_panes", lambda _: {"Sol": pane})
    result = observed(tmp_path, SimpleNamespace(listed=listed), "Sol", "Atlas")
    assert result == (str(tmp_path) if case == "active" else None)
    assert calls == ([] if case in {"plain", "ended", "server", "remembered"} else ["display-message"])


def test_wake_one_read(tmp_path, monkeypatch):
    hub = TerminalHub(lambda *_: pytest.fail(), lambda *_: None)
    calls = []
    monkeypatch.setattr(termlib, "live_ids", lambda *_: set())
    monkeypatch.setattr(hub, "start_plain", lambda *_: None)
    monkeypatch.setattr(hub, "listed", lambda *_: {"backend": "tmux"})
    monkeypatch.setattr(termlib, "wake", lambda *a, **kw: {})
    monkeypatch.setattr(termlib, "tmux_read", lambda *a: calls.append(a[1]) or
                        SimpleNamespace(returncode=0, stdout=str(tmp_path) + "\n"))
    result = hub._wake_locked(tmp_path, {app_settings.TERMINAL_SESSION_LIMIT: 0}, ViewStore(tmp_path, build=False),
                              {"id": "Sol"}, shell=True, expected_cwd=termlib.confirm_folder(str(tmp_path)))
    assert result["observed_cwd"] == str(tmp_path)
    assert calls == ["display-message"]
