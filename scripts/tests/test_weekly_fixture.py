import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))
from weekly_fixture import VerifiedWeeklyDataLoss, WrongWeeklyData, seed


def test_seed_size_and_fixed_width_turn_rotation(tmp_path):
    seeded = seed(tmp_path, datetime(2026, 12, 4, 12))
    original = seeded.verify_files()
    assert {key: original[key] for key in ("projects", "chats", "turns", "tasks", "usage_records")} == {
        "projects": 17, "chats": 300, "turns": 1200, "tasks": 300, "usage_records": 1200,
    }
    chat = seeded.transcript.read_text()
    seeded.transcript.write_text(chat.replace("weekly-turn-000000", "weekly-turn-000001"))
    assert seeded.verify_files() == original
    seeded.transcript.write_text(chat.replace("weekly-turn-000000", "weekly-turn-unexpected"))
    with pytest.raises(WrongWeeklyData, match="transcript"):
        seeded.verify_files()


def test_same_size_content_and_identity_changes_fail(tmp_path):
    seeded = seed(tmp_path, datetime(2026, 12, 4, 12))
    chat = seeded.transcript.read_text()
    seeded.transcript.write_text(chat.replace("Synthetic response", "Synthetic nonsense"))
    with pytest.raises(WrongWeeklyData, match="fingerprint"):
        seeded.verify_files()
    seeded.transcript.write_text(chat)
    seeded.transcript.parent.rename(seeded.transcript.parent.with_name("cc-aaaaaaaa"))
    with pytest.raises(WrongWeeklyData, match="chat IDs"):
        seeded.verify_files()


def test_deleted_chat_after_verified_seed_is_content_loss(tmp_path):
    seeded = seed(tmp_path, datetime(2026, 12, 4, 12))
    seeded.verify_files()
    seeded.transcript.unlink()
    with pytest.raises(WrongWeeklyData, match="missing chat.md") as initial:
        seeded.verify_files()
    assert type(initial.value) is WrongWeeklyData
    with pytest.raises(VerifiedWeeklyDataLoss, match="missing chat.md"):
        seeded.verify_files(after_baseline=True)


def test_extra_turn_after_baseline_is_incomplete(tmp_path):
    seeded = seed(tmp_path, datetime(2026, 12, 4, 12))
    seeded.verify_files()
    with seeded.transcript.open("a", encoding="utf-8") as stream:
        stream.write("\n## Turn 5 · 2026-12-04T12:00:00\n**User**: Extra\n")
    with pytest.raises(WrongWeeklyData, match="turn or usage count") as error:
        seeded.verify_files(after_baseline=True)
    assert type(error.value) is WrongWeeklyData



def test_task_identity_loss_is_distinct_from_extra_rows(tmp_path):
    seeded = seed(tmp_path, datetime(2026, 12, 4, 12))
    seeded.verify_files()
    tasks = seeded.data / "tasks.csv"
    original = tasks.read_text()
    with tasks.open("a", encoding="utf-8") as stream:
        stream.write(original.splitlines()[1].replace("tk_00000000", "tk_aaaaaaaa") + "\n")
    with pytest.raises(WrongWeeklyData, match="fingerprint") as extra:
        seeded.verify_files(after_baseline=True)
    assert type(extra.value) is WrongWeeklyData
    tasks.write_text(original.replace("tk_00000000", "tk_aaaaaaaa"))
    with pytest.raises(VerifiedWeeklyDataLoss, match="missing task IDs"):
        seeded.verify_files(after_baseline=True)
