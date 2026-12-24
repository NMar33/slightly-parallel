"""Wake a loaded Codex thread on its local app-server without touching its TUI."""

from __future__ import annotations

import errno
import json
import os
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import connect

from . import hookshared, msgledger


SOCKET_UNAVAILABLE = "local Unix socket unavailable"
AWAITING_CONFIRMATION = "awaiting confirmation of the earlier send"
_OPEN_TIMEOUT_S = 1
#: The largest answer taken from Codex, and how long the search for a message
#: may take: one turn that worked for hours, with all its tool calls, was
#: 43 MB and took a second (24 Dec).
_MAX_ANSWER_BYTES = 64 * 1024 * 1024
_SEARCH_S = 15
_TOO_BIG = 1009     # the WebSocket close code of an answer over the limit


class SocketUnavailable(Exception):
    """The app-server connection could not be opened."""


class Rejected(Exception):
    """The app-server returned an explicit JSON-RPC error."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class Client:
    def __init__(self, connection):
        self.connection = connection
        self.serial = 0
        self.deadline = time.monotonic() + 5

    def call(self, method, params):
        self.serial += 1
        self.connection.send(
            json.dumps({"id": self.serial, "method": method, "params": params})
        )
        while True:
            reply = json.loads(
                self.connection.recv(timeout=max(0, self.deadline - time.monotonic()))
            )
            if reply.get("id") != self.serial or "method" in reply:
                continue
            if "error" in reply:
                raise Rejected(
                    str(reply["error"].get("message", "request rejected")),
                    reply["error"].get("code"),
                )
            return reply["result"]

    def pages(self, method, params):
        cursor = None
        while True:
            result = self.call(method, {**params, "cursor": cursor})
            yield from result["data"]
            cursor = result.get("nextCursor")
            if not cursor:
                return


def _seen(client, thread, envelope, sent_at=None):
    """Is the message in the chat? Only turns that had not ended when it was
    sent can hold it: the list of turns without their contents tells which."""
    def contains(turns):
        return any(
            msgledger.same_notice(part.get("text") or "", envelope)
            for turn in turns
            for item in turn.get("items", [])
            if item.get("type") == "userMessage"
            for part in item.get("content", [])
        )

    def before(turn):
        ended = turn.get("completedAt")
        # Codex tells whole seconds, and nothing for a turn that was cut off.
        return sent_at is not None and type(ended) in (int, float) and 0 < ended < sent_at - 1

    def since_sent():
        params = {"threadId": thread, "sortDirection": "desc"}
        left = set()
        for turn in client.pages("thread/turns/list", {**params, "itemsView": "notLoaded", "limit": 100}):
            if before(turn):
                break
            left.add(turn["id"])
        turns = client.pages("thread/turns/list", {**params, "itemsView": "full", "limit": 1})
        # A turn of the list may be taken back meanwhile: the date ends the reading too.
        while left and (turn := next(turns, None)) is not None and not before(turn):
            left.discard(turn["id"])
            yield turn

    try:
        return contains(since_sent())
    except Rejected:
        return contains(
            client.call("thread/read", {"threadId": thread, "includeTurns": True})[
                "thread"
            ]["turns"]
        )


def _arrived(client, thread, envelope, sent_at):
    """``_seen``, or None where asking again tells no more: Codex refuses to show
    the chat, or a turn of it is larger than SP takes."""
    client.deadline = time.monotonic() + _SEARCH_S
    try:
        return _seen(client, thread, envelope, sent_at)
    except Rejected:
        return None
    except ConnectionClosed as exc:
        if exc.sent is not None and exc.sent.code == _TOO_BIG:
            return None
        raise


def _no_answer(root, row):
    """An earlier send stays unconfirmed. After a day of that the chat may take
    the message from its inbox, with a note; the wake is not repeated. At
    worst the chat reads it twice."""
    sent_at = hookshared.epoch_of(row["sent_at"])
    if row["codex_thread"] and sent_at is not None and hookshared.now_epoch() - sent_at >= msgledger.TERMINAL_RETRY_S:
        msgledger.checked_absent(root, row["id"], sure=False)
    return False, AWAITING_CONFIRMATION


def _operation(client, thread):
    params = {"threadId": thread}
    data = client.call("thread/read", params)["thread"]
    status = data["status"]["type"]
    if status == "idle":
        return "turn/start", params
    if status == "active":
        try:
            turns = client.call(
                "thread/turns/list", {**params, "limit": 1, "sortDirection": "desc"}
            )["data"]
        except Rejected:
            turns = client.call("thread/read", {**params, "includeTurns": True})[
                "thread"
            ]["turns"][-1:]
        if turns and turns[0]["status"] == "inProgress":
            return "turn/steer", {**params, "expectedTurnId": turns[0]["id"]}
    raise Rejected("thread has no addressable turn")


@contextmanager
def _unix_socket(path: Path, deadline: float) -> Iterator[socket.socket]:
    """Only an OS-level connection failure permits terminal fallback."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as local:
        try:
            local.settimeout(max(0, deadline - time.monotonic()))
            local.connect(str(path.resolve()))
        except OSError as exc:
            raise SocketUnavailable from exc
        local.settimeout(None)
        yield local


def _control_socket() -> Path:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return home / "app-server-control" / "app-server-control.sock"


def control_status() -> tuple[str, str, bool]:
    """Socket reachability and whether delivery can try the terminal."""
    if os.name != "posix":
        return "down", "socket_unsupported", False
    deadline = time.monotonic() + _OPEN_TIMEOUT_S
    try:
        with (
            _unix_socket(_control_socket(), deadline) as local,
            connect("ws://localhost/", sock=local, open_timeout=max(0, deadline - time.monotonic()),
                    close_timeout=1, proxy=None),
        ):
            return "up", "socket_reachable", False
    except SocketUnavailable as exc:
        cause = exc.__cause__
        code = cause.errno if isinstance(cause, OSError) else None
        reason = {
            errno.ENOENT: "socket_missing", errno.ECONNREFUSED: "socket_refused",
            errno.EACCES: "socket_denied", errno.EPERM: "socket_denied",
        }.get(code or 0, "socket_unreachable")
        return "down", reason, True
    except (OSError, WebSocketException):
        return "down", "socket_protocol", False


def try_delivery(root, row, meta):
    if os.name != "posix":
        if row["codex_thread"]:
            return _no_answer(root, row)
        raise SocketUnavailable
    thread = row["codex_thread"] or str(meta.get("session_ref") or "")
    try:
        if str(UUID(thread)) != thread or row["to_agent"] != "codex-" + thread[-8:]:
            return False, "unverified Codex thread"
    except ValueError:
        return False, "unknown Codex thread"
    sock = _control_socket()
    envelope = msgledger.wake_text(row, root)
    deadline = time.monotonic() + _OPEN_TIMEOUT_S
    reserved = bool(row["codex_thread"])
    try:
        with (
            _unix_socket(sock, deadline) as local,
            connect(
                "ws://localhost/",
                sock=local,
                open_timeout=max(0, deadline - time.monotonic()),
                close_timeout=1,
                max_size=_MAX_ANSWER_BYTES,
                proxy=None,
            ) as ws,
        ):
            client = Client(ws)
            client.call(
                "initialize",
                {"clientInfo": {"name": "slightly_parallel", "version": "1"}},
            )
            ws.send(json.dumps({"method": "initialized"}))
            if row["codex_thread"]:
                arrived = _arrived(client, thread, envelope, hookshared.epoch_of(row["sent_at"]))
                if arrived:
                    msgledger.finish_codex(root, row["id"], confirmed=True)
                else:
                    msgledger.checked_absent(root, row["id"], sure=arrived is not None)
                return False, AWAITING_CONFIRMATION
            matches = [
                t
                for t in client.pages("thread/loaded/list", {})
                if t.endswith(thread[-8:])
            ]
            if not matches:
                # The socket answers, but this chat's thread is not loaded in
                # that app-server (another Codex version's shared daemon, say):
                # nothing was claimed, so the terminal path may deliver it.
                raise SocketUnavailable
            if matches != [thread]:
                return False, "thread absent or ambiguous"
            method, params = _operation(client, thread)
            guard = msgledger.WakeGuard()
            if not msgledger.claim_codex(root, row["id"], thread, guard):
                return False, "already claimed"
            reserved = True
            for attempt in range(2):
                if attempt and not guard.allowed(root):
                    msgledger.finish_codex(root, row["id"], confirmed=False)
                    reserved = False
                    return False, "request no longer available"
                try:
                    client.call(
                        method,
                        {**params, "input": [{"type": "text", "text": envelope}]},
                    )
                    break
                except Rejected as exc:
                    stale = "active turn" in str(exc).lower()
                    if stale and not attempt:
                        try:
                            method, params = _operation(client, thread)
                            continue
                        except (
                            Rejected,
                            OSError,
                            WebSocketException,
                            ValueError,
                            KeyError,
                        ):
                            msgledger.finish_codex(root, row["id"], confirmed=False)
                            reserved = False
                            raise
                    if stale or exc.code in (-32601, -32602):
                        msgledger.finish_codex(root, row["id"], confirmed=False)
                        reserved = False
                    raise
            msgledger.finish_codex(root, row["id"], confirmed=True)
            reserved = False
            return True, ""
    except SocketUnavailable:
        if reserved:
            return _no_answer(root, row)
        raise
    except Rejected as exc:
        if reserved:
            return _no_answer(root, row)
        return False, f"Codex rejected the request: {exc}"
    except (OSError, WebSocketException, ValueError, KeyError) as exc:
        # A write can have reached Codex even if its reply was lost. The saved
        # claim survives a restart; a later pass only searches the thread.
        return _no_answer(root, row) if reserved else (False, str(exc))
