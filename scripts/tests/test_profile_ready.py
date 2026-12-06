import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))


def test_marks_only_completed_lifespan_startup(tmp_path, monkeypatch):
    from profile_ready import notify_ready

    sent = []

    async def deliver(message):
        sent.append(message["type"])

    monkeypatch.setenv("HOME", str(tmp_path))
    marker = tmp_path / "asgi-ready"
    for message in ("lifespan.startup.failed", "lifespan.startup.complete", "lifespan.shutdown.complete"):
        asyncio.run(notify_ready(deliver, {"type": message}))
        assert marker.exists() == ("lifespan.startup.complete" in sent)
    assert float(marker.read_text()) > 0
