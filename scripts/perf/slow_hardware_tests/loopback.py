"""A fixed loopback HTTP link with delay, transfer rate and a lost reply."""

from __future__ import annotations

import json
import socket
import threading
import time
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ONE_WAY_S = 0.08
BYTES_PER_S = 2 * 1024 * 1024
UPSTREAM_TIMEOUT_S = 5
PROXY_EXIT_TIMEOUT_S = 2


class Loopback:
    def __init__(self, upstream: int):
        self.lose_reply = threading.Event()
        self.lost_id = ""
        fixture = self

        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def proxy(self):
                size = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(size) if size else None
                time.sleep(ONE_WAY_S + size / BYTES_PER_S)
                header = {key: value for key, value in self.headers.items()
                          if key.lower() not in {"connection", "accept-encoding"}}
                connection = HTTPConnection("127.0.0.1", upstream, timeout=UPSTREAM_TIMEOUT_S)
                try:
                    connection.request(self.command, self.path, body=body, headers=header)
                    response = connection.getresponse()
                    status, payload = response.status, response.read()
                except (OSError, HTTPException):
                    status, payload = 503, b"{}"
                finally:
                    connection.close()
                time.sleep(ONE_WAY_S + len(payload) / BYTES_PER_S)
                if (self.command == "POST" and self.path == "/api/messages" and 200 <= status < 300
                        and fixture.lose_reply.is_set()):
                    fixture.lost_id = json.loads(payload)["message"]["id"]
                    fixture.lose_reply.clear()
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = proxy
            do_POST = proxy

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        self.port = self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=PROXY_EXIT_TIMEOUT_S)
