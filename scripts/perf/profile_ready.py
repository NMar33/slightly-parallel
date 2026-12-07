"""Timestamp ASGI readiness inside the measured scratch checkout."""
import asyncio
import functools
import os
import time
from pathlib import Path


async def notify_ready(send, message):
    await send(message)
    if message["type"] == "lifespan.startup.complete":
        (Path(os.environ["HOME"]) / "asgi-ready").write_text(str(time.monotonic()), encoding="ascii")


def controlled_send(scope, send):
    work = os.environ.get("MERKHET_PROFILE_CONTROL_MS")
    if (work not in ("300", "420") or scope["type"] != "http" or scope["path"] != "/api/terminal/tabs"
            or (b"x-synthetic-timing-control", b"1") not in scope["headers"]):
        return send
    deadline = time.monotonic() + int(work) / 1000

    async def timed(message):
        if message["type"] == "http.response.start":
            await asyncio.sleep(max(0, deadline - time.monotonic()))
            message = dict(message, headers=[*message["headers"], (b"x-synthetic-work-ms", work.encode("ascii"))])
        await send(message)

    return timed


async def app(scope, receive, send):
    from backend.server import app as dashboard

    if scope["type"] == "lifespan":
        send = functools.partial(notify_ready, send)
    await dashboard(scope, receive, controlled_send(scope, send))
