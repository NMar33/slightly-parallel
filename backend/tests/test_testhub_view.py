import os

from backend import testhub


def test_monitor_reads_a_waiter_then_drops_it_on_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(testhub, "directory", lambda: tmp_path)
    monkeypatch.setenv("VERIFY_OWNER", "worker-04")
    with testhub.live_entry(["python", "-m", "pytest", "--token", "secret"]) as entry:
        row, = testhub.snapshot()
        assert (row["owner"], row["command"], row["status"]) == ("worker-04", "pytest", "queued")
        assert "secret" not in entry.read_text()
        testhub.update(entry, status="waiting for memory")
        assert testhub.snapshot()[0]["status"] == "waiting for memory"
        testhub.update(entry, pid=os.getpid(), submitted=0)
        assert testhub.snapshot() == []
    assert list(tmp_path.iterdir()) == []
