"""tk_5d76d8bf: a printed URL brackets an IPv6 host; IPv4 and names stay."""

from __future__ import annotations

import dataclasses
import errno
import importlib.util
import re
import socket
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.server import create_app

LAUNCHER = Path(__file__).resolve().parents[2] / "sp.py"

#: host as configured -> how it reads inside a URL
HOSTS = {
    "::1": "[::1]",
    "2001:db8::8a2e:370:7334": "[2001:db8::8a2e:370:7334]",
    "[::1]": "[::1]",
    "127.0.0.1": "127.0.0.1",
    "localhost": "localhost",
    "0.0.0.0": "0.0.0.0",
}


@pytest.fixture()
def launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    spec = importlib.util.spec_from_file_location("sp_launcher_ipv6", LAUNCHER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(mod, "STATE", tmp_path)
    return mod


@pytest.mark.parametrize(("host", "shown"), list(HOSTS.items()))
def test_launcher_base_url_brackets_an_ipv6_host(launcher, host: str, shown: str) -> None:
    launcher.ENV_FILE.write_text(f'HOST="{host}"\nSP_PORT=8123\n', encoding="utf-8")
    assert launcher.base_url() == f"http://{shown}:8123"


@pytest.mark.parametrize(("host", "override", "target"), [
    ("::1", None, "http://[::1]:8127"),
    ("127.0.0.1", None, "http://127.0.0.1:8127"),
    ("0.0.0.0", None, "http://127.0.0.1:8127"),
    ("::", None, "http://[::1]:8127"),
    ("::1", "http://other-backend:9000", "http://other-backend:9000"),
])
def test_dev_passes_the_backend_address_to_vite(launcher, monkeypatch, host, override, target) -> None:
    env = {"HOST": host, "PORT": "8127"}
    if override is not None:
        env["SP_API"] = override

    class ViteStarted(Exception):
        pass

    def spawn(args, *, cwd, env):
        if cwd.name == "frontend":
            assert env.get("SP_API") == target
            raise ViteStarted
        assert env["HOST"] == host
        return object()

    monkeypatch.setattr(launcher, "preflight", lambda **_: None)
    monkeypatch.setattr(launcher, "builds_ui", lambda **_: False)
    monkeypatch.setattr(launcher, "prepare", lambda **_: env)
    monkeypatch.setattr(launcher, "venv_python", lambda: Path("python"))
    monkeypatch.setattr(launcher, "npm", lambda: "npm")
    monkeypatch.setattr(launcher, "spawn", spawn)
    with pytest.raises(ViteStarted):
        launcher.cmd_run([])


def test_launcher_checks_a_free_ipv6_port_with_two_ipv6_sockets(launcher, monkeypatch) -> None:
    families = []

    class Socket:
        def __init__(self, family, *_):
            families.append(family)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, _):
            pass

        def connect_ex(self, address):
            assert address == ("::1", 8127, 0, 0)
            return 1

        def setsockopt(self, *_):
            pass

        def bind(self, address):
            assert address == ("::1", 8127, 0, 0)

    monkeypatch.setattr(socket, "socket", Socket)
    assert launcher.port_free("::1", 8127)
    assert families == [socket.AF_INET6, socket.AF_INET6]


@pytest.mark.parametrize(("host", "free"), [("::", True), ("localhost", False)])
def test_preflight_checks_the_addresses_the_backend_binds(launcher, monkeypatch, host, free) -> None:
    address_v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8127))
    address_v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 8127, 0, 0))
    wildcard_v6 = (*address_v6[:4], ("::", 8127, 0, 0))
    addresses = [wildcard_v6] if host == "::" else [address_v4, address_v6]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kw: addresses)

    class Socket:
        def __init__(self, family, *_):
            self.family = family
            self.v6_only = False

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, _):
            pass

        def setsockopt(self, level, option, value):
            if level == socket.IPPROTO_IPV6 and option == socket.IPV6_V6ONLY:
                self.v6_only = bool(value)

        def connect_ex(self, address):
            if host == "localhost" and self.family == socket.AF_INET6 and address[0] == "::1":
                return 0
            return errno.ECONNREFUSED

        def bind(self, _):
            if host == "::" and not self.v6_only:
                raise OSError(errno.EADDRINUSE, "the IPv4 listener overlaps this dual-stack bind")

    monkeypatch.setattr(socket, "socket", Socket)
    assert launcher.port_free(host, 8127) is free


def test_launcher_prints_no_hand_built_host_url() -> None:
    """Every URL sp.py prints or opens with the configured host goes through url_host."""
    src = LAUNCHER.read_text(encoding="utf-8")
    hand_built = [ln.strip() for ln in src.splitlines()
                  if re.search(r"http://\{(?!url_host\()", ln) and "127.0.0.1" not in ln]
    assert hand_built == []


@pytest.mark.parametrize(("host", "shown"), list(HOSTS.items()))
def test_loopback_url_brackets_an_ipv6_host(host: str, shown: str) -> None:
    from backend.server_address import loopback_url
    assert loopback_url(8123, host=host) == f"http://{shown}:8123"


@pytest.mark.parametrize(("host", "shown"), list(HOSTS.items()))
def test_setup_api_url_brackets_an_ipv6_host(tmp_path: Path, host: str, shown: str) -> None:
    app = create_app(data_root=tmp_path / "data", watch=False)
    with TestClient(app) as client:
        app.state.settings = dataclasses.replace(app.state.settings, host=host, port=8123)
        assert client.get("/api/setup/info").json()["api_url"] == f"http://{shown}:8123"
