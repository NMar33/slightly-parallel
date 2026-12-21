"""Capture keeps its existing notices and can defer a probe during an upgrade."""
import json

import pytest

from tests.test_chat_memory_hooks import _load_capture, _write_settings


def copied(parent):
    return json.dumps({"type": "user", "forkedFrom": {"sessionId": parent, "messageUuid": "Sol"}}) + "\n"


@pytest.mark.parametrize("case,tail,problem", [
    ("copy", "", ""),
    ("ambiguous", copied("Vega"), "the parent session is missing or ambiguous"),
    ("partial", "{", "the copied history is incomplete"),
    ("limit", copied("Atlas"), "the copied history exceeds the probe limit"),
])
def test_notice(tmp_path, monkeypatch, case, tail, problem):
    capture = _load_capture()
    path = tmp_path / "Nova.jsonl"
    path.write_text(copied("Atlas") + tail, encoding="utf-8")
    cap = capture.TurnCapture(tmp_path, "Sol", "Nova")
    monkeypatch.setattr(capture, "_resolve_agents_by_session_id", lambda *_: ["Atlas"])
    monkeypatch.setattr(capture, "_map_parent_message_uuid_to_turn", lambda *a, **k: None)
    if case == "limit":
        monkeypatch.setattr(capture, "AUTO_FORK_COPY_ROWS", 1)
    reason = "because " + problem if problem else "(could not map messageUuid to a completed turn)"
    expected = ("[slightly-parallel] auto-fork skipped for Atlas " + reason
                + " — run #inherit Atlas:<turn>. Memory not transferred.")
    assert cap._check_auto_fork(path, "Nova").encode() == expected.encode()


def test_mixed_capture(tmp_path, monkeypatch):
    capture = _load_capture()
    _write_settings(tmp_path, {"enabled": True})
    path = tmp_path / "Nova.jsonl"
    path.write_text(copied("Atlas"), encoding="utf-8")
    cap = capture.TurnCapture(tmp_path, "Sol", "Nova")
    with monkeypatch.context() as patch:
        patch.delattr(capture.shared, "claude_fork_parent")
        assert not cap.maybe_auto_fork(str(path), session_id="Nova")
        cap.full_turn("Vega", "Sirius", session_ref="Nova")
        text = (cap.folder / "chat.md").read_text(encoding="utf-8")
        assert "Vega" in text and "Sirius" in text
    assert "skipped" in cap.maybe_auto_fork(str(path), session_id="Nova")
