"""Runtime configuration, resolved from the environment at app-creation time.

All knobs are documented in ``.env.example`` at the repo root. The launcher
(``sp.py``) reads ``.env`` before starting the server, so these variables
arrive as plain environment variables — the backend itself never reads
``.env`` files.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from .db import default_data_root, home_data_root, make_data_root
from .server_address import DEFAULT_HOST, DEFAULT_PORT, loopback_url, server_port

_DEFAULT_CORS_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    loopback_url(host="localhost"),
    loopback_url(),
)


_Default = TypeVar("_Default")


def from_launcher(name: str, default: _Default) -> float | _Default:
    """A number sp.py passed to this server in the environment; the default where something else started it. Taken
    out of the environment, or every terminal of this server would hand it on: so it is read once, and kept."""
    try:
        return float(os.environ.pop(name, ""))
    except ValueError:
        return default


#: How long this server may take to stop, in seconds from the signal: after it sp.py kills it. The number is
#: sp.py's STOP_TIMEOUT_S; the default is for a server that something else started.
STOP_TIMEOUT = "SP_STOP_TIMEOUT_S"
STOP_TIMEOUT_S: float = from_launcher(STOP_TIMEOUT, 10.0)


@dataclass(frozen=True)
class Settings:
    data_root: Path
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    cors_origins: tuple[str, ...] = _DEFAULT_CORS_ORIGINS
    # The embedded terminal spawns a real shell: off until switched on.
    # Its token is new at every start; the pages fetch it (routers/terminal.py
    # token_of). SP_TOKEN, which fixed it, is gone: a fixed token stayed
    # valid after it leaked.
    terminal_enabled: bool = False
    reload: bool = False
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Settings":
        # The new name first, the product's former name after it: an .env
        # written before the rename keeps working (db.default_data_root does
        # the same for the data root).
        cors_raw = os.environ.get("SP_CORS_ORIGINS") or os.environ.get("SCAN_CORS_ORIGINS", "")
        port = int(server_port(os.environ))
        # The Vite dev server's port, when it is not the default: its pages
        # are Slightly Parallel's too.
        vite = (os.environ.get("VITE_PORT") or "").strip()
        own = [loopback_url(port, host="localhost"), loopback_url(port)]
        if vite.isdigit():
            own += [loopback_url(vite, host="localhost"), loopback_url(vite)]
        origins = (
            tuple(o.strip() for o in cors_raw.split(",") if o.strip())
            if cors_raw
            # The defaults, and the server's own ports: a Slightly Parallel on any port
            # trusts its own pages (every other origin is refused).
            else tuple(dict.fromkeys((*_DEFAULT_CORS_ORIGINS, *own)))
        )
        root = default_data_root()
        if root == home_data_root():
            make_data_root(root)
        return cls(
            data_root=root,
            host=os.environ.get("HOST", DEFAULT_HOST),
            port=port,
            cors_origins=origins,
            terminal_enabled=_env_flag("SP_ENABLE_TERMINAL"),
            reload=_env_flag("RELOAD"),
        )


_LOOPBACK = ("127.0.0.1", "localhost", "::1")


def lan_refusal(host: str) -> str:
    """Why the server will not start on ``host``, or '' when it may.

    Slightly Parallel has no login. On a loopback address only this computer reaches
    it; on any other, every machine on the network would read every chat.
    ``SP_ALLOW_LAN=1`` is the owner saying they know."""
    if host.strip().lower() in _LOOPBACK or _env_flag("SP_ALLOW_LAN"):
        return ""
    return (
        f"HOST={host} opens Slightly Parallel to the network, and Slightly Parallel has no login: "
        "anyone who can reach this address reads every chat and changes every setting. "
        "Leave HOST unset (127.0.0.1), or set SP_ALLOW_LAN=1 to start anyway."
    )


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")
