"""Messages between agents (msgledger.py, msgdeliver.py).

``POST /api/messages`` sends one (``{to, text, reply_to?}``): an agent's
write comes through the MCP tool ``message`` (``agent_id`` stamped), the
operator's from Slightly Parallel's own page (no agent: ``from`` is
``operator``). A notice is typed into the chat's terminal when that is
safe, and otherwise waits for the next try or the chat's next prompt. The
body is read through the inbox.

``POST /api/messages/inbox`` (``{agent_id}``, the MCP tool ``messages``)
answers the chat's unread messages and marks them read, then its newest
read ones.

An agent's message to ``operator`` is a question about a task: it opens a card
in Control Center (taskask.py).

``GET /api/messages`` (``?agent_id=&project=&limit=``) is the ledger,
newest first, for a page to show: no write.

A program (programs.py, ``prog-<name>``) reads its mailbox through the
inbox and answers a message sent to it (``reply_to``), never first: the
gate (server.ProgramGate) let the request in with the program's key, and
the send checks the answer here. A message to a program waits in its
mailbox: no terminal is tried.

``GET /api/messages/terminal`` is what the Stop hook asks
before it blocks a Claude Code Stop for a waiting message: whether this
server types that chat's messages into its terminal (msgdeliver.stop_leaves).
No write, nothing typed.
"""

from __future__ import annotations

import json
import re
from secrets import compare_digest
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from pydantic import BaseModel, BeforeValidator, ValidationError

from .. import chatstore, mcp_args, msgdeliver, msgledger, programs, taskask, writekeys
from ..agentops.contract import Delivery
from ..actors import identity_of, is_agent, refuse_agent

router = APIRouter()


def _root(request: Request):
    return request.app.state.settings.data_root


def _ledger_busy(exc: msgledger.LedgerBusy) -> HTTPException:
    return HTTPException(status_code=503, detail=f"{exc}. Retry in 1 second.", headers={"Retry-After": "1"})


# Existing clients can send any JSON object. Keep that published schema and
# the original string conversion while naming the fields the server consumes.
_MessageString = Annotated[str, BeforeValidator(lambda value: str(value or ""))]


class InboxBody(BaseModel):
    actor: _MessageString = ""
    agent_id: _MessageString = ""

    def sender(self) -> str:
        return identity_of({"actor": self.actor, "agent_id": self.agent_id})


class SendBody(InboxBody):
    to: _MessageString = ""
    text: _MessageString = ""
    reply_to: _MessageString = ""
    request_id: object = None
    delivery: Delivery = "normal"
    team_id: str = ""
    kind: Literal["chat", "task", "submit", "pass", "changes"] = "chat"
    session_id: _MessageString = ""
    # Of a question to the operator (taskask.py).
    task_id: _MessageString = ""
    choices: Any = None
    blocker: bool = False


def _send_body(body: dict) -> SendBody:
    try:
        return SendBody.model_validate(body)
    except ValidationError:
        raise HTTPException(422, "Invalid message delivery, kind, team_id or blocker") from None


def _inbox_body(body: dict) -> InboxBody:
    return InboxBody.model_validate(body)


@router.post("/api/messages", status_code=201)
def send(request: Request, response: Response, body: Annotated[SendBody, Depends(_send_body)]) -> dict[str, Any]:
    """``{to, text, reply_to?, agent_id?}`` — a message to a chat."""
    from ..agentops import team_messages

    sender, view = body.sender(), request.app.state.store
    agent = is_agent(sender) and not programs.is_program(sender)
    try:
        if body.kind != "chat":
            if not agent:
                raise HTTPException(403, "A message with a kind comes from a chat of the team")
            return team_messages.run(view, sender, body.model_dump())
        named = body.to.strip()
        if agent and named == msgledger.OPERATOR:
            out = taskask.ask(view, sender, text=body.text, task_id=body.task_id, choices=body.choices, blocker=body.blocker,
                              reply_to=body.reply_to.strip(), request_id=body.request_id)
            response.status_code = 200 if out.get("existing") else 201
            return out
        if body.task_id or body.choices or body.blocker:
            raise HTTPException(422, 'task_id, choices and blocker are for a question to the operator: to: "operator"')
        if agent and named and not team_messages.agent_like(named) and not programs.is_program(named):
            body = body.model_copy(update={"to": team_messages.recipient(view, sender, named) or named})
        out = send_message(request, body)
        if out.get("existing"):
            response.status_code = 200
        elif agent and (advice := _hint(view, sender, body.to.strip())):
            out["hint"] = advice
        return out
    except msgledger.LedgerBusy as exc:
        raise _ledger_busy(exc) from exc


def _hint(view: Any, sender: str, to: str) -> str:
    """The message is sent. Nothing that goes wrong here may say otherwise."""
    from ..agentops import team_messages

    try:
        return team_messages.hint(view, sender, to)
    except (HTTPException, OSError, ValueError, KeyError):
        return ""


def send_message(request: Request, body: SendBody | dict, *, return_key: str = "") -> dict[str, Any]:
    """Send through the ordinary message path, with an optional server-assigned return key."""
    root = _root(request)
    if isinstance(body, dict):
        body = SendBody.model_validate(body)
    sender = body.sender() or msgledger.OPERATOR
    if sender != msgledger.OPERATOR and not is_agent(sender):
        sender = msgledger.OPERATOR
    to = body.to.strip()
    text = msgledger.clean_text(body.text)
    reply_to = body.reply_to.strip()
    program = programs.is_program(sender)
    if program:
        if getattr(request.state, "sp_program", "") != sender:
            # The gate admits a program only with its own key (server.ProgramGate).
            raise HTTPException(status_code=403, detail=PROGRAM_KEY_NEEDED)
        try:
            _, to = programs.answer_target(root, sender, reply_to, to)
        except programs.Refused as exc:
            raise HTTPException(status_code=exc.status, detail=exc.reason) from None
    if not to:
        raise HTTPException(status_code=422, detail="to is the agent_id of the chat the message is for")
    key_fields = {"request_id": body.request_id} if "request_id" in body.model_fields_set else {}
    key = writekeys.key(key_fields, sender)
    if key and not return_key:
        return_key = "request:" + key

    def limits(history: list[tuple[str, str]]) -> str:
        return programs.limit_refusal(history, reply_to)

    options: dict[str, Any] = {}
    if body.delivery != "normal" or body.team_id:
        from ..agentops.mode import team_enabled
        if body.delivery == "normal":
            raise HTTPException(422, "Choose a delivery mode before specifying team_id")
        if program or not team_enabled(root):
            raise HTTPException(403, "Team delivery unavailable")
        options.update(delivery=body.delivery, team_id=body.team_id)

    def record(project: str) -> tuple[dict[str, str], bool]:
        try:
            return msgledger.record(root, project=project, from_agent=sender, to_agent=to, text=text,
                                    reply_to=reply_to, return_key=return_key,
                                    check=limits if program else None, **options)
        except msgledger.HardDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except msgledger.SendRefused as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from None
        except ValueError as exc:
            if key:
                raise writekeys.conflict() from exc
            raise

    existing = msgledger.find_return(root, return_key) if return_key else None
    if existing is not None:
        row, _ = record(existing["project"])
        return _send_result(row, False, "already in the message ledger", replay=bool(key))
    target = msgdeliver.chat_meta(root, to)
    if target is None and not program and programs.is_program(to):
        # A program has no chat: its messages wait in its mailbox.
        if programs.active(root, to) is None:
            raise HTTPException(status_code=404, detail=f"no connected program {to!r} (Settings › Programs)")
        target = {"project": ""}
    if target is None:
        raise HTTPException(status_code=404, detail=f"no chat {to!r}: to is a chat's agent_id (cc-…, codex-…)")
    if to == sender:
        raise HTTPException(status_code=422, detail="a chat does not send a message to itself")
    if not text:
        raise HTTPException(status_code=422, detail="text is the message, and it is empty")
    if len(text) > msgledger.TEXT_MAX:
        raise HTTPException(status_code=422, detail=(
            f"a message is at most {msgledger.TEXT_MAX} characters ({len(text)} here): "
            "put the long part in a note (note_write) and send its id"))
    if reply_to:
        if not msgledger.ID_RE.match(reply_to) or (
                msgledger.find(root, reply_to, for_write=True) is None):
            raise HTTPException(status_code=404, detail=f"reply_to {reply_to!r} is no message (msg_…)")
    # A message is filed in the sender's home, never where the body says;
    # the operator's in the target's.
    from .. import memberships
    store = request.app.state.store
    who = None if program else memberships.agent_view(store, to if sender == msgledger.OPERATOR else sender)
    if sender != msgledger.OPERATOR and not program and who is None:
        # A sender Slightly Parallel has no chat of was filed as written;
        # every other agent write refuses it the same way.
        raise HTTPException(status_code=403, detail=memberships.UNINDEXED.format(agent=sender))
    project = who.home if who is not None and who.home else str(target.get("project") or "")
    if sender != msgledger.OPERATOR and not program and (who is None or not who.home):
        own = msgdeliver.chat_meta(root, sender)
        if own is not None and own.get("project"):
            project = str(own["project"])
    row, replay = record(project)
    if replay:
        return _send_result(row, False, "already in the message ledger", replay=bool(key))
    if row["delivered_via"] == "program":
        return _send_result(row, False, "kept in the program's mailbox")
    try:
        typed, why = msgdeliver.try_delivery(root, row["id"])
    except Exception as exc:  # noqa: BLE001 — the message is kept; the next round tries again
        typed, why = False, f"{type(exc).__name__}: {exc}"
    if typed:
        msgdeliver.clear_backoff(root, to)
    else:
        reason, why = msgdeliver.refused_when_sent(root, to, why)
        msgdeliver.track_waiting(root, {row["id"]: reason})
    row = msgledger.find(root, row["id"]) or row
    return _send_result(row, typed, why)


PROGRAM_KEY_NEEDED = ("a program writes only through its MCP translator, with the key the operator "
                      "issued (Settings › Programs)")


def _send_result(row: dict[str, str], typed: bool, why: str, *, replay: bool = False) -> dict[str, Any]:
    waiting = ""
    if not row["delivered_via"]:
        if row["codex_thread"] and not row["codex_checked"]:
            waiting = "checking Codex thread history for the earlier send"
        else:
            waiting = f"awaiting delivery ({why}); available at Stop, on the next prompt or in the inbox"
    return {
        "message": row,
        "delivered_via": row["delivered_via"],
        "waiting": waiting,
        "typed": typed and row["delivered_via"] == "terminal",
        **({"existing": True} if replay else {}),
    }


@router.post("/api/messages/inbox")
def inbox(request: Request, body: Annotated[InboxBody, Depends(_inbox_body)],
          recent: int = Query(10, ge=0, le=mcp_args.MESSAGES_RECENT_LIMIT)) -> dict[str, Any]:
    """``{agent_id}`` — the chat's unread messages (marked read now), then its newest read ones."""
    who = body.sender()
    if not is_agent(who):
        refuse_agent("An inbox is a chat's", "the operator reads the messages on GET /api/messages")
    if programs.is_program(who) and getattr(request.state, "sp_program", "") != who:
        raise HTTPException(status_code=403, detail=PROGRAM_KEY_NEEDED)
    if not msgledger.AGENT_RE.match(who):
        raise HTTPException(status_code=422, detail="agent_id is a chat's agent_id")
    try:
        got = msgledger.inbox(_root(request), who, recent)
    except msgledger.LedgerBusy as exc:
        raise _ledger_busy(exc) from exc
    if got.get("unread"):
        from ..agentops.observations import attach
        attach(request.app.state.store, who, got)
    late = msgledger.late_note(_root(request), got["unread"])
    return {**got, **({"late": late} if late else {}), "how_to_reply": "MCP tool message {to: <from_agent>, text, reply_to: <id>}"}


@router.get("/api/messages")
def listing(request: Request, agent_id: str = Query(""), project: str = Query(""),
            limit: int = Query(100, ge=1, le=1000)) -> dict[str, Any]:
    """The ledger and its archive, newest first: one chat's (sent or
    received), one project's, or all."""
    listed = None
    if project:
        # The project's messages and its member chats' (memberships.Listing).
        from .. import memberships
        listed = memberships.listing(request.app.state.store, project)

    def wanted(home: str, sender: str, recipient: str) -> bool:
        if agent_id and agent_id not in (sender, recipient):
            return False
        if listed is not None:
            return home == project or listed.has(home, sender) or listed.has(home, recipient)
        return True

    total, rows = msgledger.listing(_root(request), wanted if agent_id or listed is not None else None, limit)
    return {"total": total, "messages": rows}


def _owns_stop_lookup(root, agent_id: str, proof: str) -> bool:
    if not msgledger.AGENT_RE.fullmatch(agent_id) or not re.fullmatch(r"[0-9a-f]{64}", proof):
        return False
    for _, folder in chatstore.folders_of(root, agent_id, has="meta.json"):
        try:
            token = json.loads((folder / msgledger.STOP_TOKEN_FILE).read_text(encoding="utf-8")).get("token")
            if isinstance(token, str) and compare_digest(msgledger.stop_proof(root, token), proof):
                return True
        except (OSError, ValueError, AttributeError):
            continue
    return False


# A chat folder's two names as the capture hook gives them: one plain
# path component each, never a path.
_FOLDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


@router.get("/api/hooks/chat-changed", status_code=204)
def chat_changed(request: Request, project: str = Query(""), agent: str = Query("")) -> Response:
    """A capture hook wrote this chat's files. The next build
    the watcher starts reads this chat without walking every file. It only
    marks: nothing is built here, and a lost call costs nothing but the
    full walk the store does anyway (ViewStore.FULL_WALK_EVERY_S).

    Proved like the Stop lookup: the chat's own token, kept beside it, so a
    process that cannot read the chat folder cannot send it. A GET, like the
    hook's other calls: it writes nothing (a write without the operator's
    cookie is refused, server.AgentsViaMcp), and a repeated call marks the
    same chat again."""
    root = _root(request)
    proof = request.headers.get(msgledger.STOP_PROOF_HEADER, "")
    if not (_FOLDER_NAME.fullmatch(project) and _FOLDER_NAME.fullmatch(agent) and re.fullmatch(r"[0-9a-f]{64}", proof)):
        raise HTTPException(status_code=403, detail="a chat signal is for its own capture hook")
    folder = chatstore.folder(root, project, agent)
    try:
        token = json.loads((folder / msgledger.STOP_TOKEN_FILE).read_text(encoding="utf-8")).get("token")
    except (OSError, ValueError, AttributeError):
        token = None
    if not isinstance(token, str) or not compare_digest(msgledger.stop_proof(root, token), proof):
        raise HTTPException(status_code=403, detail="a chat signal is for its own capture hook")
    request.app.state.store.note_chat_changed(folder)
    return Response(status_code=204)


@router.get("/api/messages/terminal")
def terminal(request: Request, agent_id: str = Query(""), terminal: str = Query("")) -> dict[str, bool]:
    """Does this server type the calling chat's waiting messages here?"""
    root = _root(request)
    if not _owns_stop_lookup(root, agent_id, request.headers.get(msgledger.STOP_PROOF_HEADER, "")):
        raise HTTPException(status_code=403, detail="a terminal verdict is for its own capture hook")
    sid, why = msgdeliver.stop_leaves(root, agent_id)
    return {"types": bool(sid and sid == terminal and not why)}


@router.get("/api/messages/waiting")
def waiting_listing(request: Request) -> dict[str, Any]:
    """Draft holds and overdue messages for the operator."""
    rows = msgledger.waiting_messages(_root(request))
    return {"total": len(rows), "messages": rows}


@router.get("/api/messages/{message_id}")
def detail(request: Request, message_id: str) -> dict[str, Any]:
    """Read one message and its reply thread without marking them read,
    from the ledger or its archive."""
    message, thread = msgledger.thread(_root(request), message_id)
    if message is None:
        raise HTTPException(status_code=404, detail="No such message")
    return {"message": message, "thread": thread}
