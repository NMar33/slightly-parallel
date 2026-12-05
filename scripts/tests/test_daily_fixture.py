import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))
from daily_fixture import WrongColdTabs, startup_milestones, verify_tabs


def test_startup_milestones_observed_independently(tmp_path):
    log = tmp_path / "sp.log"
    log.write_text(json.dumps({"msg": "git logs warm: 1 repositories", "ts": 10.25}) + "\n")
    assert startup_milestones(log, 10) == {"cold_git_ready_ms": 250}
    log.rename(log.with_suffix(".log.1"))
    with log.open("w") as stream:
        stream.write(json.dumps({"msg": "task statistics warm", "ts": 598}) + "\n")
    assert startup_milestones(log, 10) == {
        "cold_git_ready_ms": 250,
        "cold_analytics_ready_ms": 588000,
    }


def test_failed_analytics_cannot_be_reported_ready(tmp_path):
    log = tmp_path / "sp.log"
    log.write_text("".join(json.dumps(row) + "\n" for row in [
        {"msg": "git logs warm: 1 repositories", "ts": 11},
        {"msg": "task statistics not warmed", "ts": 12},
        {"msg": "task statistics warm", "ts": 13},
    ]))
    assert startup_milestones(log, 10) == {"cold_git_ready_ms": 1000}


def test_tab_validation_requires_exact_ids_and_chat_facts():
    expected = {"first": "cc-00000000", "second": ""}
    tabs = {"first": {"agent_id": "cc-00000000", "chat": {"name": "bench-0"}},
            "second": {"agent_id": "", "chat": None}}
    verify_tabs(tabs, expected)
    with pytest.raises(WrongColdTabs, match="tab IDs"):
        verify_tabs(None, expected)
    with pytest.raises(WrongColdTabs, match="tab IDs"):
        verify_tabs({**tabs, "extra": {}}, expected)
    with pytest.raises(WrongColdTabs, match="chat"):
        verify_tabs({**tabs, "first": {"agent_id": "cc-00000000", "chat": None}}, expected)
