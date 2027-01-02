"""The Slightly Parallel MCP translator — a stdio server over the running HTTP API.

Design: this process owns no data and holds no
state. It fetches the write contract from GET /api/schema at startup, builds
its tool definitions from that response, resolves identity from the capture
hook's breadcrumb via GET /api/whoami, and forwards every call to the one
write authority on 127.0.0.1:8123. It can crash without consequence; the
worst outcome of any bug here is a failed call.

Wire protocol: MCP over stdio — newline-delimited JSON-RPC 2.0. Implemented
by hand: the surface a translator needs (initialize, tools, resources,
prompts, ping) is small enough that a hand-rolled loop is simpler to verify
than an SDK abstraction, and it keeps the backend dependency-free.

Run: ``python -m backend.mcp`` with SP_API set (default the local
server). Claude Code launches it from .mcp.json with cwd = the project root,
which is exactly what /api/whoami needs.

A program (programs.py) runs the same module with ``SP_PROGRAM_KEY_FILE``
(or ``SP_PROGRAM_KEY``) set: the translator sends the key on every request
and offers the program's three tools only (``ProgramTranslator``).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import pathlib
import re
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID

from . import __version__, chatstore, mcp_args, mcp_memory_context
from .agentops import tools as ops_tools
# This process's parents: the capture hook reads them the same way, and the
# two find each other by the tool process they share (hookshared.py).
from .hookshared import ancestors, parse_target
from .server_address import loopback_url

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "slightly-parallel", "version": __version__}
VIA_HEADER = "X-SP-Via"
VIA_VALUE = "mcp"
#: A program's key, sent on every request of a program's translator.
PROGRAM_KEY_HEADER = "X-SP-Program-Key"
PROGRAM_KEY_FILE_ENV = "SP_PROGRAM_KEY_FILE"
PROGRAM_KEY_ENV = "SP_PROGRAM_KEY"
# How long a call waits for the server to come up before it fails: the
# backend restarts in seconds, and a session that opened during one must
# not lose MCP for its whole life.
SCHEMA_RETRY_S = 20.0
_REPO_ROOT = Path(__file__).resolve().parents[2]

# Codex (0.170) runs the MCP servers of every chat inside one shared
# app-server daemon: the processes above this server are the daemon's, the
# same for every Codex chat, and say nothing of which chat calls. Each
# tools/call names its own thread in ``_meta`` instead (threadId, sessionId,
# x-codex-turn-metadata.thread_id): that thread is the caller. A Codex call
# without it is refused, never given the newest Codex chat.
CODEX_CLIENTS = ("codex-mcp-client",)
CODEX_UNKNOWN = (
    "cannot tell which Codex chat is calling: the call carries no thread id "
    "(Codex sends it in the tool call's _meta since 0.170). Nothing was written "
    "or read as this chat; update Codex, or tell the user."
)
_THREAD_RE = re.compile(r"[0-9A-Za-z-]{8,80}")


def codex_thread(params: Any) -> str:
    """The Codex thread a tools/call comes from, from its ``_meta``; "" when
    it names none (another client, an older Codex)."""
    meta = params.get("_meta") if isinstance(params, dict) else None
    if not isinstance(meta, dict):
        return ""
    turn = meta.get("x-codex-turn-metadata")
    for v in (meta.get("threadId"), turn.get("thread_id") if isinstance(turn, dict) else None,
              meta.get("sessionId")):
        if isinstance(v, str) and _THREAD_RE.fullmatch(v):
            return v
    return ""


def antigravity_conversation(params: Any) -> str:
    """The Antigravity conversation a tools/call comes from, from its
    ``_meta["antigravity.google/conversation_id"]``; "" when absent or invalid."""
    meta = params.get("_meta") if isinstance(params, dict) else None
    if not isinstance(meta, dict):
        return ""
    raw = meta.get("antigravity.google/conversation_id")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        return str(UUID(raw.strip()))
    except ValueError:
        return ""

# Every tool, in one line each. The one list: the server's refusal, the
# schema (`tools`), the Info page and the docs all read this, and a test
# holds it equal to what tool_defs() really serves.
# Team mode brings all of these, a project's Registry alone two of them.
OPTIONAL_TOOLS = dict(ops_tools.SUMMARIES)
REGISTRY_TOOLS = {name: OPTIONAL_TOOLS[name] for name in ops_tools.REGISTRY}
TOOLS: dict[str, str] = {
    "write_entry": "Create an entry: what it holds and its lens's columns, by name.",
    "update_entry": "Change an entry's lifecycle fields or its text.",
    "tasks": "The open board of a project.",
    "easy_tasks": "List a project’s available #easy tasks.",
    "easy_take": "Claim an available #easy task for this chat.",
    "propose_changes": "Put one batch of task changes before the operator for #sudo approval.",
    "task_due": "Use the current operator message’s #due grant for one batch of scheduling changes.",
    "task_update": "Edit a task. Status is the operator's.",
    "task_report": "Say a task is done, in your opinion.",
    "task_agent_move": "Move a task on the agent board (todo, doing, review, done, parked) with substage, ball and open questions.",
    "task_takeover": "Compare-and-swap takeover of a task's ownership on the agent board.",
    "task_assess": "Record or escalate task assessment axes (complexity, clarity, user_impact, human_attention).",
    "task_thread": "Read one task's thread: entries, clean batch note slices, item comments and active Control Center card.",
    "task_entry_write": "Append a progress or decision entry to a task's thread (decision entries project onto Control Center 3x3).",
    "control_center_batch": "Create a coordinator summary note (nt_...) and pack matching tasks into a Control Center batch.",
    "task_commits": "Link commits that have no Task: line to the task they were made for.",
    "task_move": "Move a task to another of this chat's projects, keeping its id (task level 3).",
    "task_done": "After #done: what the operator's #done moved, and each task's stretch of the chat; with proposals, offers next tasks.",
    "next_tasks": "After the operator answered the next tasks offered at #done: make the ones they chose by number.",
    "undo_find": "After #undo: the numbered reverse proposal or candidates for the operator to archive.",
    "undo_propose": "Send the entries the operator chose to archive; answers the confirmation to show.",
    "undo_apply": "After #undo-yes: apply the confirmed reverse proposal or archive the confirmed entries.",
    "undo_restore": "Bring back one entry archived with #undo.",
    "task_evidence_ask": "After #evidence: the operator's instructions for this task.",
    "task_evidence": "Attach evidence to a task.",
    "task_work": "The files the repository saw this task touch.",
    "task_story": "Post a piece on a task, under a request id the operator gave.",
    "cores": "The project's cores: the core elements the operator keeps in view, with each one's latest note.",
    "core_new": "After #core-new: a new core — a short name, a type, the files you know; the message is its first note.",
    "core_note": "After #core-note, or when finished work changes a tracked core: one note on a core.",
    "core_attach": "After #core: attach this message, and this chat's task, to the matching core.",
    "core_off": "After #core-off, confirmed by the operator: remove a core from view; its notes and links are kept.",
    "pins": "The messages the operator pinned (or carried, or kept to fork later), each whole: this chat's or the project's.",
    "carry_brief": "After #carry-brief (when chat memory is off): the brief of the message, given back after a compaction instead of it.",
    "publish_write": "After the operator's #publish: write the card — text if asked, context, and what belongs to it (tasks, commits, files, images, links, notes).",
    "entrypoints": "The project's entry points: the topics the operator comes back to, with their ways in.",
    "entrypoint_stop": "One line of where a topic stopped: at #done for a task of the topic.",
    "entrypoint_way": "Add a way in to a topic (a page, a site, an app, a file …), or change one an agent wrote.",
    "entrypoint_shot": "Attach a screenshot of a way in you made or changed, while it is up.",
    "entrypoint_offer": "Before offering a new entry point: the topics like it, and the line to show the operator.",
    "entrypoint_ask": "After #entrypoint: the topics it may mean, numbered, and the line to show; nothing is made yet.",
    "entrypoint_answer": "After the operator answered the entrypoint_ask line: the topic they chose, opened or made.",
    "task_topic": "Set the topic (entry point) of a task of this project.",
    "architecture_status": "After #architecture: which of the form, the page and the map are out of date, and why.",
    "architecture_material": "What the architecture page is written from: computed facts, the current page, instructions.",
    "architecture_page": "Write the next version of the project's architecture page.",
    "map_material": "What the map of the program is written from: computed facts, the current map, instructions.",
    "map_write": "Write the next version of the project's map: every part as a row, and what connects to what.",
    "scan_material": "After #scan: this chat's commits since your last scan and what is not committed, counted, and how to write it.",
    "standup_material": "The day's messages, whether a standup is owed, and how to write it.",
    "standup_postpone": "The operator put the standup off: do not ask again for some hours.",
    "interpret": "Write the interpretation of a kept vision, rule, problem or entry point.",
    "skill_draft": "Write SKILL.md and its files for a kept #skill.",
    "artifact_write": "Make the record of an artifact folder you wrote.",
    "doc_version": "Post the finished text of a Storyboard document whose pack the operator gave you.",
    "deck": "What the project holds right now, in brief.",
    "search": "Find entries by text.",
    "project": "One project's facts.",
    "doctor": "Check the data for damage.",
    "checkup": "After #sp: is Slightly Parallel working for this chat and folder — each check ok, note, concern or unknown.",
    "usage": "This chat's tokens, the plan limits and the project's day: the #usage text, and the numbers behind it.",
    "usage_prices_material": "After #usage-price: the models the chats used, the API prices now, the pages to read, instructions.",
    "usage_prices_write": "After #usage-price: one update of the API prices, read from the providers' own pages.",
    "note_write": "Write a note for the operator instead of a long reply or a file: context, a text to paste, a review, a plan, a report, manual steps.",
    "note_image": "Add a picture to a note; answers the markdown line that shows it.",
    "note_subscribe": "Subscribe this chat to the operator's answers, ticks and comments on a note (`off: true` unsubscribes).",
    "notes": "The project's notes, or one note with the operator's ticks, answers and comments.",
    "message": "Send a message to another chat (an agent): delivered to Codex by thread, to Claude Code by terminal, or through the hooks or inbox.",
    "messages": "This chat's messages from other agents: unread first (reading marks them read), then the newest read ones.",
    "chat_mark": "Group recent turns of this chat into topics and fragments (log, importance, tasks, cores, work), mark skipped turns, or link tasks and cores to earlier fragments. Read more ranges via chat_memory(turn_page=next_turn_page).",
    "chat_memory": "Read a chat's topics and fragments at log, quotes or highlights depth, or expand specific turns and fragment work notes in full. Turn lists return ranges and count.",
    "memory_context": "Assemble a budget-bounded memory context packet for a chat (including inherited lineage), a task, or a core, with an operational read_id for expand.",
}
#: A program's tools (ProgramTranslator): the server refuses it everything else.
PROGRAM_TOOLS: dict[str, str] = {
    "whoami": "Who this program is (prog-…), asked of the server: also the check that its key works.",
    "messages": "This program's mailbox: unread messages first (reading marks them read), then the newest read and sent ones.",
    "message": "Answer a message sent to this program: reply_to names it, and the answer goes to its sender.",
}


class _ConnectFailure(OSError):
    """The request could not start sending because the connection failed."""


class _DirectHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def do_open(self, http_class, req, **http_conn_args):
        # urllib wraps request() errors but raises getresponse() errors directly.
        # Mark the connection phase itself so either kind of error can be classified.
        def connection(host, **kwargs):
            conn = http_class(host, **kwargs)
            connect = conn.connect

            def guarded_connect():
                try:
                    connect()
                except OSError as exc:
                    raise _ConnectFailure(str(exc)) from exc

            conn.connect = guarded_connect
            return conn

        return super().do_open(connection, req, **http_conn_args)


# A proxy from the environment cannot reach the server on this machine.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _DirectHandler())

API_REQUEST_TIMEOUT_S = 30
# Allow workspace preparation and capture of the new session before the response.
SPAWN_REQUEST_TIMEOUT_S = 180
SPAWN_PATHS = tuple(f"/api/agentops/team_{verb}" for verb in ("spawn", "replace", "control"))


#: How long a call with the same content still counts as the blind retry of a write that got no answer.
#: Within it a deliberate repeat needs a request_id of its own: without one it is answered existing: true.
UNCERTAIN_WRITE_S = 10 * 60


class ApiError(RuntimeError):
    """An HTTP call that failed, carrying the server's own explanation."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status        # the answer's HTTP status; 0 when the server gave none


class UncertainWrite(ApiError):
    """The server did not answer a write that may already have landed."""


class BusyServer(ApiError):
    """The server refused a write for now (503 with Retry-After): the same request is to be sent again."""


def _numbered(reasons: Any) -> str:
    """Two reasons or more as numbered lines (refusals.py): the agent fixes
    them all before it sends again. One reason, or a server that sends none:
    "" — the ``detail`` reads as it always has."""
    if not isinstance(reasons, list) or len(reasons) < 2:
        return ""
    lines = []
    for n, r in enumerate(reasons, 1):
        if not isinstance(r, dict):
            return ""
        reason, instead = str(r.get("reason") or ""), str(r.get("instead") or "")
        lines.append(f"{n}. {reason} — {instead}" if instead else f"{n}. {reason}")
    return f"{len(lines)} reasons, fix them all before sending again:\n" + "\n".join(lines)


def _refusal(lines: list[str]) -> ApiError:
    """The translator's own refusal, every reason in it: one line as it
    always read, two or more numbered as the server's (``_numbered``)."""
    return ApiError(lines[0] if len(lines) == 1 else _numbered([{"reason": line} for line in lines]))


def _refuse_all(lines: list[str]) -> None:
    """Raise ``_refusal`` when there is any line."""
    if lines:
        raise _refusal(lines)


class Api:
    """The thinnest possible client for the one write authority."""

    def __init__(self, base: str):
        self.base = base.rstrip("/")
        # Sent on every request besides the MCP mark (a program's key).
        self.headers: dict[str, str] = {}

    def _transport_error(self, method: str, exc: Exception, timeout=API_REQUEST_TIMEOUT_S) -> ApiError:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, _ConnectFailure) or not isinstance(reason, BaseException):
            return ApiError(f"cannot reach the Slightly Parallel server at {self.base} — is it running? ({reason})")
        message = (f"No answer in {timeout} s." if isinstance(reason, TimeoutError)
                   else f"No answer from the Slightly Parallel server at {self.base}.")
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            return UncertainWrite(message + " The write may have happened. Check before retrying.")
        return ApiError(message)

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        url = self.base + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            # The header is how the API knows an agent's write came through
            # here: agent writes without it are refused (server.py).
            headers={**self.headers, "Content-Type": "application/json", VIA_HEADER: VIA_VALUE},
        )
        timeout = SPAWN_REQUEST_TIMEOUT_S if path in SPAWN_PATHS else API_REQUEST_TIMEOUT_S
        try:
            with _DIRECT.open(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                answer = json.loads(exc.read().decode("utf-8"))
                detail = answer.get("detail", "")
                reasons = answer.get("reasons")
                if path == "/api/agentops/team_control" and exc.code == 409 and answer.get("owner_id"):
                    detail = f"{_numbered(reasons) or detail} (owner_id: {answer['owner_id']})"
                    reasons = None
            except (OSError, http.client.HTTPException) as transport:
                raise self._transport_error(method, transport, timeout) from None
            except Exception:  # noqa: BLE001 — the body is best-effort
                detail, reasons = "", None
            busy = exc.code == 503 and exc.headers.get("Retry-After")
            raise (BusyServer if busy else ApiError)(
                f"{exc.code}: {_numbered(reasons) or detail or exc.reason}", exc.code) from None
        except (OSError, http.client.HTTPException) as exc:
            raise self._transport_error(method, exc, timeout) from None
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            message = f"{self.base}{path} did not answer in JSON — is it the Slightly Parallel server?"
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                raise UncertainWrite(message + " The write may have happened.") from None
            raise ApiError(message) from None

    def get(self, path: str) -> Any:
        return self._call("GET", path)

    def post(self, path: str, body: dict) -> Any:
        return self._call("POST", path, body)


def _list(args: dict, key: str) -> list[str]:
    """A list argument as a list of strings: one string is a one-item list
    (a bare "abc1234" was posted as seven one-letter hashes)."""
    raw = args.get(key)
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        return [raw]
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ApiError(f"{key} is a list of strings")
    return raw


def _text(args: dict, key: str, *, required: bool = False, default: str = "") -> str:
    """Read text after the tool schema has checked the argument's type."""
    value = args.get(key) or default
    if not value and required:
        raise ApiError(f"{key} is required")
    return value


def _id(args: dict) -> str:
    """The entry a tool names, safe inside a path: an id with a slash or a
    question mark in it must not become another endpoint."""
    raw = _text(args, "id").strip()
    if not raw:
        raise ApiError("id is required")
    return urllib.parse.quote(raw, safe="")


#: The ``project`` argument of the tools that create (note nt_258a7ed7 §2).
PROJECT_ARG = ("one of this chat's projects (whoami's members) when the entry belongs there; "
               "leave it out for this chat's home")
#: What every create tool's description ends with.
REPEAT_WHERE = " The answer's `where` says where it went: repeat it in your reply."


#: The ``project`` argument of the tools that read one project.
PROJECT_READ = "a project code; leave it out for this chat's home"
#: Each project tool's ``project``, where it says more than PROJECT_READ.
_PROJECT_ARG_OF = {
    "task_move": "required destination project code",
    **dict.fromkeys(("write_entry", "core_new", "note_write", "map_write", "architecture_page",
                     "scan_material", "map_material", "architecture_material", "chat_mark"), PROJECT_ARG),
    "usage": "a project code, or all",
}


def _with_common_arguments(defs: list[dict]) -> list[dict]:
    """The tools of mcp_args.PROJECT_TOOLS get their top-level ``project``
    from the table. A write that supports a durable retry ID exposes it here."""
    for tool in defs:
        props = tool["inputSchema"].setdefault("properties", {})
        props.pop("project", None)
        if tool["name"] in mcp_args.PROJECT_TOOLS:
            props["project"] = {"type": "string", "description": (
                _PROJECT_ARG_OF.get(tool["name"], PROJECT_READ) + "; " + mcp_args.PROJECT_TOP)}
        if tool["name"] in mcp_args.WRITE_KEY_TOOLS:
            props["request_id"] = {"type": "string", "minLength": 1, "maxLength": mcp_args.REQUEST_ID_MAX, "description": (
                "Use a new ID for each intended write. Keep the same ID when retrying that write.")}
    return defs


def _write_key(args: dict) -> dict:
    return {"request_id": args["request_id"]} if "request_id" in args else {}


def _project_arg(args: dict) -> str:
    """The explicit project code, or an empty string when omitted."""
    project = args.get("project")
    if project is None:
        return ""
    if not isinstance(project, str):
        raise ApiError("project is one project code, as text")
    return project.strip()


def _message_ref(raw: Any) -> tuple[str, str]:
    target = raw.strip() if isinstance(raw, str) else ""
    parsed = parse_target(target)
    if parsed is None:
        raise ApiError("message is <agent_id>#<turn> or <agent_id>#<turn>/reply")
    return target, parsed[0]


def _argument_problems(name: str, args: dict) -> list[str]:
    """A top-level argument the tool does not take is refused with the ones
    it takes (mcp_args.TOOL_ARGS), never dropped: a project sent to a tool
    that has none was read as this chat's project. Stamped names, the other
    arguments and identity inside the objects each give a line, all at once
    (tk_90c1ba5f)."""
    if name == "publish_attach":
        return ["use publish_write {id, images?, links?}"]
    if name not in mcp_args.TOOL_ARGS:
        return []  # the unknown tool's own refusal says so
    out: list[str] = []
    takes = mcp_args.accepts(name)
    # A null is no value: some clients echo every optional key as null.
    extra = sorted(k for k in args if k not in takes and (name in ops_tools.SUMMARIES or args[k] is not None))
    stamped = [k for k in extra if k in mcp_args.STAMPED]
    if stamped:
        out.append(mcp_args.stamped_refusal(stamped))
    rest = [k for k in extra if k not in mcp_args.STAMPED]
    for key in rest[:]:
        shape = mcp_args.LEGACY_ARGUMENTS.get((name, key))
        if shape:
            out.append(f"{name} takes no argument {key} — use {shape}")
            rest.remove(key)
    listed = ", ".join(sorted(takes)) or "nothing"
    if name == "project" and rest == ["code"]:
        # Its old name for the same value (tk_0b8a32d2): one name everywhere.
        out.append(f'project takes the code as project, not code: {{"project":"{args["code"]}"}}')
    elif rest == ["project"]:
        out.append(f"{name} takes no project: it works in this chat's home; it takes: {listed}")
    elif rest:
        out.append(f"{name} takes no argument {', '.join(rest)} — it takes: {listed}")
    return out + _nested_identity(name, {k: v for k, v in args.items() if k not in extra})


_JSON_TYPES = {str: "string", list: "array", dict: "object", bool: "boolean",
               int: "integer", float: "number", type(None): "null"}
_TYPE_LABELS = {"string": "text", "array": "a list", "object": "an object",
                "boolean": "a boolean", "integer": "an integer", "number": "a number", "null": "null"}
_SINGLE_ITEM_LISTS = frozenset({
    ("undo_propose", "ids"), ("core_new", "anchors"), ("task_commits", "shas"), ("usage_prices_write", "sources"),
})


def _shape_problems(field: str, value: Any, schema: dict) -> list[str]:
    expected = schema.get("type")
    if not expected:
        return []
    allowed = [expected] if isinstance(expected, str) else expected
    actual = _JSON_TYPES.get(type(value), type(value).__name__)
    if actual not in allowed and not (actual == "integer" and "number" in allowed):
        label = ("one project code, as text" if field == "project"
                 else " or ".join(_TYPE_LABELS[kind] for kind in allowed))
        return [f"{field} is {label}, not {_TYPE_LABELS.get(actual, actual)}"]
    if actual == "array" and (items := schema.get("items")):
        return [problem for i, item in enumerate(value) for problem in _shape_problems(f"{field}[{i}]", item, items)]
    if actual == "object":
        required = schema.get("required", ())
        properties = schema.get("properties", {})
        return [problem for key, item in value.items() if key in properties and (item is not None or key in required)
                for problem in _shape_problems(f"{field}.{key}" if field else key, item, properties[key])]
    return []


def _argument_schema(tool: dict) -> dict:
    """Use the advertised schema with the translator's existing input shortcuts."""
    name, schema = tool["name"], tool["inputSchema"]
    properties = dict(schema.get("properties", {}))
    for field, spec in properties.items():
        if (name, field) in _SINGLE_ITEM_LISTS:
            properties[field] = {**spec, "type": ["array", "string"]}
        if (name, field) == ("publish_write", "files"):
            properties[field] = {**spec, "items": {**spec["items"], "type": ["object", "string"]}}
        if (name, field) == ("task_done", "proposals"):
            # The server parses encoded lists and accepts title-only items.
            properties[field] = {
                **spec, "type": ["array", "string"],
                "items": {**spec["items"], "type": ["object", "string"]},
            }
    return {**schema, "properties": properties}


def _nested_identity(name: str, args: dict) -> list[str]:
    """Identity inside an object a tool carries (an evidence item, a map row,
    a way in, an image …) is refused by name, as at the top level: it was
    dropped there without a word (tk_0b8a32d2). ``fields`` and ``changes``
    have their own refusals (_not_stamped, _one_project). The one reading
    is mcp_args.nested_identities; the server's gate asks it too. Every hit
    is a line."""
    skip = ("fields", "changes") if name in ("write_entry", "update_entry") else ()
    out: list[str] = []
    for where, keys in mcp_args.nested_by_object(args, skip, allow_change_from=name == "propose_changes"):
        stamped = [k for k in keys if k != "project"]
        if stamped:
            out.append(f"{mcp_args.stamped_refusal(stamped)} (inside {where})")
        if "project" not in keys:
            continue
        if name in mcp_args.PROJECT_TOOLS:
            out.append(f"put project next to the other arguments, not inside {where}")
        else:
            out.append(f"{name} takes no project, inside {where} either")
    return out


def _not_stamped(given: dict) -> list[str]:
    """Identity inside ``fields`` or ``changes`` is refused: it was written
    over in silence (tk_0b8a32d2). The line, or none."""
    stamped = sorted(k for k in given if k in mcp_args.STAMPED)
    return [mcp_args.stamped_refusal(stamped)] if stamped else []


def _one_project(lens: str, args: dict) -> tuple[dict, list[str]]:
    """write_entry's ``fields`` without a project, and the refusals: the
    project has one place, next to ``lens`` (tk_0b8a32d2). A project only
    inside ``fields`` is refused with that shape, two different ones with
    both; the same one twice is taken once. The stamp used to write over a
    ``fields.project`` without a word, so the entry landed in a project the
    call did not name."""
    fields = dict(args.get("fields") or {})
    out = _not_stamped(fields)
    inner = fields.pop("project", None)
    if inner is None or inner == "":
        return fields, out
    top = args.get("project")
    if top is None or top == "":
        out.append("put project next to lens, not inside fields: " + mcp_args.project_shape(lens, str(inner)))
    elif not isinstance(inner, str) or not isinstance(top, str) or inner.strip() != top.strip():
        out.append(f"project is given twice and differs: {top!r} next to lens, {inner!r} inside fields; "
                   "send it once, next to lens: " + mcp_args.project_shape(lens, str(top)))
    return fields, out


def where_of(result: Any, project: str) -> str:
    """«dc_… → writing-tracker», «tk_… → writing-tracker · lane ui»: where a
    create went, read from the answer (its project, never the one asked)."""
    if not isinstance(result, dict):
        return f"→ {project}"
    meta = result.get("metadata")
    src = meta if isinstance(meta, dict) else result
    eid = str(src.get("id") or "")
    code = str(src.get("project") or project)
    lane = str(src.get("lane") or "").strip() if eid.startswith("tk_") else ""
    return f"{eid} → {code}".strip() + (f" · lane {lane}" if lane else "")


def _with_where(result: Any, project: str) -> Any:
    if isinstance(result, dict):
        return {**result, "where": where_of(result, project)}
    return result


class Translator:
    """Tools, resources and prompts over a fetched contract + identity."""

    _argument_schemas: dict[str, dict] | None = None
    ag_conversation: str = ""

    def __init__(self, api: Api, cwd: str):
        self.api = api
        self.cwd = cwd
        self.schema: dict | None = None
        self.lenses: dict[str, dict] = {}
        self.vocab: dict = {}
        # The MCP client (initialize's clientInfo.name) and the Codex thread
        # or Antigravity conversation of the call being answered: set per
        # request by handle().
        self.client = ""
        self.thread = ""
        self.ag_conversation = ""
        self._uncertain_writes: dict[tuple[str, str, str, str], tuple[str, dict[str, Any], float]] = {}
        try:
            self._load_schema()
        except ApiError:
            pass  # the server may be restarting; the first call retries

    def _load_schema(self) -> None:
        self.schema = self.api.get("/api/schema")
        self.lenses = {l["name"]: l for l in self.schema["lenses"]}
        self.vocab = self.schema.get("vocabularies", {})

    def _refresh(self, lens: str) -> bool:
        """Read the schema again before refusing a name: the server may have
        been restarted with new fields since this MCP server started. Once per
        minute at most. True when the lens's fields changed."""
        import time as _time
        now = _time.monotonic()
        if now - getattr(self, "_refreshed_at", 0.0) < 60:
            return False
        self._refreshed_at = now
        before = (self.lenses.get(lens) or {}).get("fields"), (self.lenses.get(lens) or {}).get("text_fields")
        try:
            self._load_schema()
        except ApiError:
            return False
        after = (self.lenses.get(lens) or {}).get("fields"), (self.lenses.get(lens) or {}).get("text_fields")
        return before != after

    def ensure(self) -> None:
        """The write contract, fetched when the server is there to give it."""
        if self.schema is not None:
            return
        import time as _time
        deadline = _time.monotonic() + SCHEMA_RETRY_S
        while True:
            try:
                self._load_schema()
                return
            except ApiError:
                if _time.monotonic() >= deadline:
                    raise
                _time.sleep(1.0)

    # -- identity ----------------------------------------------------------

    def identity(self) -> dict:
        """Fresh for every tool call: the breadcrumb may change between
        calls (a /clear, a resume). Within one call it is asked once."""
        held = getattr(self, "_call_identity", None)
        if held is not None:
            return dict(held)
        who = self._ask_identity()
        if getattr(self, "_in_call", False):
            self._call_identity = dict(who)
        return who

    def _ask_identity(self) -> dict:
        q = urllib.parse.quote(self.cwd, safe="")
        if self.thread:
            # Codex: the call's own thread names the chat, not the processes.
            return self.api.get(f"/api/whoami?cwd={q}&thread={urllib.parse.quote(self.thread, safe='')}")
        if self.client in CODEX_CLIENTS:
            raise ApiError(CODEX_UNKNOWN)
        # The processes above this server: two chats in one folder are told
        # apart by the tool process each one's hook and MCP server share.
        pids = ",".join(str(p) for p in ancestors())
        is_ag = os.environ.get("SP_MCP_TOOL") == "antigravity" or bool(self.ag_conversation)
        tool = "&tool=antigravity" if is_ag else ""
        conv = f"&conversation={urllib.parse.quote(self.ag_conversation, safe='')}" if self.ag_conversation else ""
        return self.api.get(f"/api/whoami?cwd={q}{tool}{conv}" + (f"&pids={pids}" if pids else ""))

    def _approval_identity(self) -> dict[str, str]:
        who = self.identity()
        identity = {"agent_id": str(who["agent_id"])}
        if who.get("identity_source") in ("process", "thread", "conversation") and who.get("project") and who.get("session_id"):
            identity.update(chat_project=str(who["project"]), session_id=str(who["session_id"]))
        return identity

    def _target(self, args: dict, who: dict | None = None) -> str:
        """Use the named project or the chat's membership home."""
        project = _project_arg(args)
        if project:
            return project
        if who is None:
            who = self.identity()
        return str(who.get("home") or who.get("project") or "")

    def _stamp(self, args: dict | None = None, *, who: dict | None = None) -> dict:
        """agent_id / project / date / time — stamped, never asked of the
        model: whatever it sends under these names is written over. The
        project is the tool's own ``project`` argument, else the home."""
        import time as _time
        if who is None:
            who = self.identity()
        now = _time.localtime()
        return {
            "project": self._target(args or {}, who),
            "agent_id": who["agent_id"],
            "created_date": f"{now.tm_year % 100:02d}{now.tm_mon:02d}-{now.tm_mday:02d}",
            "created_time": f"{now.tm_hour:02d}:{now.tm_min:02d}",
        }

    def _post_intent(self, path: str, body: dict, who: dict, *, legacy_key: bool = False,
                     preserve_legacy: bool = False) -> Any:
        import time as _time

        supplied = body.get("request_id")
        if "request_id" in body and not mcp_args.valid_request_id(supplied):
            raise ApiError(mcp_args.REQUEST_ID_RULE)
        capabilities = self.schema or {}
        if not capabilities.get("retry_write_keys"):
            if supplied and not legacy_key:
                raise ApiError("This server does not support request_id for this write.")
            return self.api.post(path, body)
        automatic = supplied is None
        if automatic and not capabilities.get("automatic_retry_keys"):
            return self.api.post(path, body)

        # Shared-parent and folder matches are guesses, so two callers can
        # look the same. Only remember a blind retry for an identified chat.
        agent, session = str(who.get("agent_id") or ""), str(who.get("session_id") or "")
        memo = None
        if agent and session and who.get("identity_source") in ("process", "thread", "conversation"):
            content = {k: v for k, v in body.items() if k not in ("request_id", "created_date", "created_time")}
            digest = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
            memo = (agent, session, path, digest)
        prior = self._uncertain_writes.get(memo) if memo is not None else None
        if memo is not None and prior is not None and (
                _time.monotonic() - prior[2] > UNCERTAIN_WRITE_S or supplied not in (None, prior[0])):
            # Too old to be a blind retry, or named as another write.
            del self._uncertain_writes[memo]
            prior = None
        key = supplied or (prior[0] if prior else secrets.token_hex(16))
        stamps = prior[1] if prior else {k: body[k] for k in ("created_date", "created_time") if k in body}
        posted = {**body, **stamps, "request_id": key}
        if automatic and preserve_legacy:
            posted[mcp_args.AUTOMATIC_REQUEST] = True
        try:
            answer = self.api.post(path, posted)
        except UncertainWrite as exc:
            if memo is not None:
                self._uncertain_writes[memo] = key, stamps, _time.monotonic()
            raise UncertainWrite(f"{exc} Keep request_id {key!r} when retrying this write.") from None
        except BusyServer as exc:
            # Refused for now: nothing new to remember. An earlier uncertain write stays so.
            raise BusyServer(f"{exc} Keep request_id {key!r} when retrying this write.", exc.status) from None
        except ApiError as exc:
            # The server has judged this ID. A failed connection or a 5xx says nothing about the first request.
            if 400 <= exc.status < 500:
                self._forget_uncertain(key)
            raise
        self._forget_uncertain(key)
        return answer

    def _forget_uncertain(self, key: str) -> None:
        """The ID has its answer: no later call takes it again by itself, under whatever content it was sent."""
        self._uncertain_writes = {memo: kept for memo, kept in self._uncertain_writes.items() if kept[0] != key}

    def _material_query(self, who: dict, project: str) -> str:
        """The query of a scan's, map's or architecture page's material: the
        project, the chat (checked a member) and its folder (the server
        warns when the project's folder is another)."""
        return urllib.parse.urlencode({"project": project, "agent_id": str(who["agent_id"]), "cwd": self.cwd})

    # -- client-side gate: the typo dies before a request exists -----------

    def _check_vocab(self, lens: str, payload: dict) -> None:
        _refuse_all(self._vocab_problems(lens, payload))

    def _vocab_problems(self, lens: str, payload: dict) -> list[str]:
        """Every field outside its vocabulary, one line each."""
        out: list[str] = []
        for field, allowed in self.vocab.get(lens, {}).items():
            v = payload.get(field)
            if isinstance(v, (list, dict, bool)):
                # str(["agent"]) is "['agent']": refused with a list that
                # names "agent" as allowed. Say the shape instead.
                out.append(
                    f"{lens}.{field} is one text value, not {type(v).__name__} — "
                    f"use one of: {', '.join(allowed)}"
                )
            elif v not in (None, "") and str(v) not in allowed:
                out.append(
                    f"{lens}.{field} {v!r} is not a known value — "
                    f"use one of: {', '.join(allowed)}"
                )
        return out

    # The lenses an agent writes most, each with the names it holds.
    _DIGEST_LENSES = ("scan", "file", "decision", "problem", "standup", "task")

    def _lens_digest(self) -> str:
        parts = []
        for name in self._DIGEST_LENSES:
            spec = self.lenses.get(name)
            if spec and spec.get("text_fields"):
                parts.append(f"{name}: {', '.join(spec['text_fields'])}")
        return "; ".join(parts) + "."

    def _check_names(self, lens: str, spec: dict, payload: dict) -> None:
        """A field the lens does not have dies here, with the ones it has."""
        _refuse_all(self._name_problems(lens, spec, payload))

    def _name_problems(self, lens: str, spec: dict, payload: dict) -> list[str]:
        known = set(spec.get("fields") or {}) | {"project", "agent_id", "created_date",
                                                 "created_time", "paths", "changes", "checked"}
        # A stamped name has its own refusal (_not_stamped), not this one.
        unknown = sorted(k for k in payload if k not in known and k not in mcp_args.STAMPED)
        if unknown and self._refresh(lens):
            return self._name_problems(lens, self.lenses.get(lens) or spec, payload)
        if not unknown:
            return []
        return [
            f"{lens} has no field {', '.join(unknown)} — it holds: "
            f"{', '.join(spec.get('text_fields') or [])}; columns: "
            f"{', '.join(sorted(k for k in (spec.get('fields') or {}) if k not in (spec.get('text_fields') or [])))}"
        ]

    @staticmethod
    def _by_name(result: Any) -> Any:
        """An answer that carries its text by name does not also show the slots."""
        if isinstance(result, dict) and isinstance(result.get("text"), dict):
            return {k: v for k, v in result.items() if k not in ("l2", "l3", "l4")}
        return result

    # -- tools -------------------------------------------------------------

    def tool_defs(self) -> list[dict]:
        self.ensure()
        return self._tool_definitions()

    def _tool_definitions(self) -> list[dict]:
        arch = (self.schema or {}).get("architecture") or {}
        ARCH_TYPES = [t for types in (arch.get("groups") or {}).values() for t in types]
        ARCH_OPS = arch.get("ops") or ["add", "change", "remove"]
        # Only the lenses an agent may create. The schema marks the rest
        # `agent_write: false` (routers/lenses.py OPERATOR_ONLY), so the
        # picker never offers a lens the server refuses.
        lens_names = sorted(n for n, l in self.lenses.items() if l.get("agent_write", True))
        mutable = sorted(n for n, l in self.lenses.items()
                         if l.get("mutable") and l.get("agent_update", l.get("agent_write", True)))
        task_status = self.vocab.get("task", {}).get("status", [])
        evidence_max = ((self.schema or {}).get("limits") or {}).get("evidence_items", 8)
        tools = _with_common_arguments([
            {"name": "write_entry",
             "description": (
                 "Create one Slightly Parallel entry. Put everything in `fields`, by name: "
                 "what the entry holds and the columns of its lens. Identity "
                 "(agent id, date, time) is stamped from this session; "
                 "do not send it. An unknown field is refused by name. The same "
                 "request_id identifies a retry of the same write. " + mcp_args.PROJECT_PLACE + " What each lens holds: "
                 + self._lens_digest() + " The rest: sp://schema." + REPEAT_WHERE),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "lens": {"type": "string", "enum": lens_names},
                     "fields": {"type": "object",
                                "description": "the entry, by name (see the description and sp://schema)"},
                 },
                 "required": ["lens", "fields"],
             }},
            {"name": "update_entry",
             "description": (
                 "Change one entry: its lifecycle fields (status and the like) "
                 "or its text, by the same names write_entry takes. Only the "
                 "fields a lens lets change apply; sp://schema lists them."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "lens": {"type": "string", "enum": mutable},
                     "id": {"type": "string"},
                     "changes": {"type": "object"},
                 },
                 "required": ["lens", "id", "changes"],
             }},
            {"name": "tasks",
             "description": "Open board of a project (defaults to this session's project).",
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "status": {"type": "string", "enum": task_status},
                 }}},
            {"name": "task_story",
             "description": (
                 "Post a press release / article / post on a task — only "
                 "under a request id (sr_…) the operator handed you in the "
                 "prompt. Markdown body; screenshots as base64, referenced "
                 "in the text as ![title](image:1)."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the task id"},
                     "request_id": {"type": "string"},
                     "body": {"type": "string"},
                     "images": {"type": "array", "items": {
                         "type": "object",
                         "properties": {
                             "title": {"type": "string"},
                             "data_base64": {"type": "string"},
                             "ext": {"type": "string", "enum": ["png", "jpg", "jpeg", "webp", "gif"]},
                         },
                         "required": ["title", "data_base64"],
                     }},
                 },
                 "required": ["id", "request_id", "body"],
             }},
            {"name": "easy_tasks",
             "description": (
                 "List unfinished, unclaimed #easy tasks. A task marked #think stays with the operator. "
                 "Use the list to answer what work can proceed without the operator."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "propose_changes",
             "description": (
                 "Propose one batch of operator task edits. Show the operator the numbered proposal. "
                 "Only their next message in this chat can approve it with #sudo. "
                 "This tool never applies the proposed edits."),
             "inputSchema": {"type": "object", "properties": {
                 "changes": {"type": "array", "minItems": 1, "items": {
                     "type": "object", "additionalProperties": False,
                     "properties": {
                         "task": {"type": "string", "description": "Task ID"},
                         "field": {"type": "string", "enum": [
                             "projects", "status", "lane", "assignee", "priority", "due_date", "resurface_on",
                             "resurface_to", "resurface_every_days", "today_on", "sprint_id", "archive",
                         ]},
                         "from": {"type": ["string", "boolean"]},
                         "to": {"type": ["string", "boolean"]},
                         "reason": {"type": "string"},
                     }, "required": ["task", "field", "from", "to", "reason"],
                 }},
             }, "required": ["changes"]}},
            {"name": "easy_take",
             "description": (
                 "Claim an available #easy task for this chat after the operator asks for it, "
                 "including under a standing instruction to take easy work. If another chat claimed it, "
                 "the refusal names that chat. Retrying your own claim returns the same claim."),
             "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
            {"name": "task_report",
             "description": (
                 "Report a task done, in your opinion. Never moves it to done: "
                 "with auto-manage it lands in review for the operator's "
                 "verdict; otherwise only a badge appears. The response says "
                 "whether evidence is wanted and carries the instructions. The report becomes a task note "
                 "in Handovers. Use handover to describe the outcome, its limits, evidence and questions."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string"},
                     "summary": {"type": "string",
                                 "description": "one line: what shipped"},
                     "handover": {"type": "object", "properties": {
                         "done": {"type": "string", "description": "What shipped and how it works"},
                         "not_promised": {"type": "string", "description": "Work outside this handover"},
                         "evidence": {"type": "string", "description": "Proof such as test results and commit references"},
                         "questions": {"type": "string", "description": "Questions for the operator"},
                     }, "additionalProperties": False},
                     "leftovers": {"type": "array", "items": {"type": "string"},
                                   "description": "Structured leftover items for operator review"},
                     "questions": {"type": "array", "items": {"type": "string"},
                                   "description": "Structured open questions for the operator"},
                     "human_attention": {"type": "string", "enum": ["internal", "may_need", "critical"],
                                         "description": "Requested human attention level (escalate-only for agents)"},
                     "reported_files_n": {"type": "integer", "minimum": 0,
                                          "description": "Number of files touched when git work is unavailable"},
                 },
                 "required": ["id", "summary"],
             }},
            {"name": "task_agent_move",
             "description": (
                 "Move a task on the agent board (`todo`, `doing`, `review`, `done`, `parked`) with its "
                 "`agent_substage` and `reason`. Looping Review rule: when `ball` is `operator` or `coordinator` or `questions` "
                 "are supplied, the task automatically enters `review` (`to_launch` or `doing_blocked`), never staying in `doing`."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the task id"},
                     "agent_status": {"type": "string", "enum": ["todo", "doing", "review", "done", "parked"]},
                     "agent_substage": {"type": "string", "enum": [
                         "", "working", "verifying", "integrating",
                         "to_launch", "doing_blocked", "to_accept",
                         "clarify", "inspect", "ready_to_close",
                     ]},
                     "reason": {"type": "string", "description": "why the task moved"},
                     "role": {"type": "string", "enum": [
                         "", "coordinating", "working", "reviewing", "integrating", "handed_over", "parallel",
                     ]},
                     "ball": {"type": "string", "enum": ["", "agent", "operator", "coordinator", "critic", "ci", "date"]},
                     "waiting_on": {"type": "string"},
                     "worktree": {"type": "string"},
                     "branch": {"type": "string"},
                     "sha": {"type": "string"},
                     "next_step": {"type": "string"},
                     "goal_check": {"type": "string"},
                     "questions": {"type": "array", "items": {"type": "string"}},
                 },
                 "required": ["id", "agent_status", "reason"],
             }},
            {"name": "task_takeover",
             "description": (
                 "Take over ownership of a task on the agent board using compare-and-swap on `expected_seq` "
                 "(and optional `expected_owner`). Returns 409 if another transition landed first."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the task id"},
                     "expected_seq": {"type": "integer", "minimum": 0},
                     "expected_owner": {"type": "string"},
                     "reason": {"type": "string"},
                     "role": {"type": "string", "enum": [
                         "", "coordinating", "working", "reviewing", "integrating", "handed_over", "parallel",
                     ]},
                     "worktree": {"type": "string"},
                     "branch": {"type": "string"},
                     "sha": {"type": "string"},
                     "next_step": {"type": "string"},
                 },
                 "required": ["id", "expected_seq", "reason"],
             }},
            {"name": "task_assess",
             "description": (
                 "Record or escalate task assessment axes (`complexity`, `clarity`, `user_impact`, `human_attention`). "
                 "Disputing a non-empty axis set by another actor requires `comment`; agents cannot lower `critical`."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the task id"},
                     "complexity": {"type": "string", "enum": ["simple", "complex"]},
                     "clarity": {"type": "string", "enum": ["clear", "needs_answer", "ambiguous"]},
                     "user_impact": {"type": "string", "enum": ["internal", "user_facing"]},
                     "human_attention": {"type": "string", "enum": ["internal", "may_need", "critical"]},
                     "comment": {"type": "string"},
                 },
                 "required": ["id"],
             }},
            {"name": "task_thread",
             "description": (
                 "Read one task's thread (`TaskThreadResponse`): original `task_text`, chronological `entries`, "
                 "own `batch_slices` (`intro_md` + this task's `slice_md` only, without sibling tasks), "
                 "`item_comments`, and `active_card`."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the task id"},
                 },
                 "required": ["id"],
             }},
            {"name": "task_entry_write",
             "description": (
                 "Append a `progress` (`progress`, `handoff`, `critic_round`, `context`) or `decision` "
                 "(`question`, `proposal`, `blocker`, `delivery`) entry to a task's thread. `progress` entries stay "
                 "in Task Thread only; `decision` entries project onto Control Center 3x3 as a single merged card "
                 "per task (`supersedes_entry_id` replaces an earlier open entry). When `choices` is non-empty, "
                 "`headline` is optional."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the task id"},
                     "entry_class": {"type": "string", "enum": ["progress", "decision"]},
                     "kind": {"type": "string", "enum": [
                         "progress", "handoff", "critic_round", "context",
                         "question", "proposal", "blocker", "delivery",
                     ]},
                     "stage": {"type": "string", "enum": ["to_launch", "doing_blocked", "to_accept"]},
                     "ball": {"type": "string", "enum": ["operator", "coordinator"]},
                     "headline": {"type": "string"},
                     "body_md": {"type": "string"},
                     "choices": {"type": "array", "items": {"type": "object"}},
                     "leftovers": {"type": "array", "items": {"type": "string"}},
                     "before_after": {"type": "object"},
                     "evidence": {"type": "array", "items": {"type": "object"}},
                     "supersedes_entry_id": {"type": "string"},
                     "human_attention": {"type": "string", "enum": ["internal", "may_need", "critical"]},
                     "branch": {"type": "string"},
                     "worktree": {"type": "string"},
                     "sha": {"type": "string"},
                     "next_step": {"type": "string"},
                 },
                 "required": ["id", "entry_class", "kind"],
             }},
            {"name": "control_center_batch",
             "description": (
                 "Create a coordinator summary Note (`nt_…`, `kind: 'review'`) with `### tk_…` sections and "
                 "pack the listed tasks' open cards into one Control Center 3x3 batch."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "stage": {"type": "string", "enum": ["to_launch", "doing_blocked", "to_accept"]},
                     "human_attention": {"type": "string", "enum": ["internal", "may_need", "critical"]},
                     "title": {"type": "string"},
                     "summary": {"type": "string"},
                     "intro_md": {"type": "string"},
                     "sections": {"type": "array", "items": {
                         "type": "object",
                         "properties": {
                             "task_id": {"type": "string"},
                             "slice_md": {"type": "string"},
                         },
                         "required": ["task_id", "slice_md"],
                     }},
                     "body_md": {"type": "string"},
                     "task_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                 },
                 "required": ["stage", "human_attention", "title", "task_ids"],
             }},
            {"name": "task_commits",
             "description": (
                 "Link commits to the task they were made for, when their message has no "
                 "`Task: tk_…` line (the contract asks for that line in every commit made for a "
                 "task). The same as the line: the commit then counts for this task and for no "
                 "other task's stretch of the chat. Only commits you made."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the task"},
                     "shas": {"type": "array", "items": {"type": "string"}, "description": "commit hashes, 7 to 40 hex"},
                 },
                 "required": ["id", "shas"],
             }},
            {"name": "task_move",
             "description": (
                 "Move a task to another of this chat's projects; it keeps its id, so commits, messages "
                 "and notes still find it. Only at task level 3 (whoami's level), between projects this "
                 "chat is a member of, and never a done or archived task. The column stays; the lane "
                 "stays when the new board has it, else it is cleared; the answer says what changed."
                 + REPEAT_WHERE),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the task"},
                 },
                 "required": ["id", "project"],
             }},
            {"name": "task_done",
             "description": (
                 "The operator typed #done: the server moves the task to done as the operator's "
                 "verdict and gives it its stretch of the chat. This returns what moved (or "
                 "unnamed: ask which task), each with its stretch counted, and `next`: your "
                 "one-line task_report and any evidence (the skill finish-a-task). You never "
                 "change a status yourself. Call it once without arguments; then, only when a next "
                 "step truly follows (without it the work stays unfinished), call it again with "
                 "`proposals`: at most three {title, line}. The answer gives each its similar open "
                 "tasks on the board and the line to show the operator."),
             "inputSchema": {"type": "object", "properties": {
                 "proposals": {"type": "array", "maxItems": 3, "items": {
                     "type": "object",
                     "properties": {
                         "title": {"type": "string", "description": "the task's title, at most 80 characters"},
                         "line": {"type": "string", "description": "one line: what is left and why it follows"},
                     },
                     "required": ["title"]}},
             }}},
            {"name": "next_tasks",
             "description": (
                 "The operator answered the line 'Make these tasks? 1) … 2) …' that task_done gave. "
                 "Send the numbers they chose ([] when they chose none). The server checks them "
                 "against the operator's next message and makes the tasks in the agent column; "
                 "a retry answers the same tasks."),
             "inputSchema": {"type": "object", "properties": {
                 "numbers": {"type": "array", "items": {"type": "integer"},
                             "description": "the numbers the operator chose, such as [1, 3]"}},
                 "required": ["numbers"]}},
            {"name": "undo_find",
             "description": (
                 "The operator typed #undo and said what was a mistake. This returns their request "
                 "and the entries it could mean, numbered: this chat's first, then the project's "
                 "recent ones. Show them as a numbered list and ask for the numbers. Refused when "
                 "the chat has no #undo request: never archive on your own initiative (the skill "
                 "undo-a-mistake)."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "undo_propose",
             "description": (
                 "Send the ids the operator chose by number. Returns `confirm`: the text to show as "
                 "it is — what goes to the archive, a warning, and that they reply #undo-yes to "
                 "confirm. Nothing is archived yet."),
             "inputSchema": {"type": "object", "properties": {
                 "ids": {"type": "array", "items": {"type": "string"},
                         "description": "the chosen entries' ids (vs_, rl_, pb_, ep_, sk_, ar_, pm_, tk_)"}},
                 "required": ["ids"]}},
            {"name": "undo_apply",
             "description": (
                 "The operator answered #undo-yes: archive what undo_propose recorded. The server "
                 "checks that the operator's next message after the proposal carries #undo-yes; "
                 "any other answer cancels the request and nothing is archived."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "undo_restore",
             "description": "Bring back one entry archived with #undo, with the status it had.",
             "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}},
                             "required": ["id"]}},
            {"name": "cores",
             "description": (
                 "The project's cores (Architecture › cores): id, name, type, reason, tracking, "
                 "the latest note. Read it before core_note, core_attach and core_off to choose "
                 "the matching core; if two match, ask the operator to choose by number."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "pins",
             "description": (
                 "The messages the operator marked, each whole, newest first: `kind` pin (default; "
                 "#pin, to come back to), carry (#carry and #carry-brief: what survives a context "
                 "compaction, with the brief written for each) or fork (#fork-later: work another agent "
                 "could take, with the command that starts it). `scope` chat (default: this chat) or "
                 "project. `q` keeps the ones whose text holds it. When the operator says \"go back to "
                 "the pin\", read this chat's pins and take up the one they mean."),
             "inputSchema": {"type": "object", "properties": {
                 "kind": {"type": "string", "enum": ["pin", "carry", "fork"]},
                 "scope": {"type": "string", "enum": ["chat", "project"]},
                 "q": {"type": "string"}}}},
            {"name": "carry_brief",
             "description": (
                 "After #carry-brief (the hook's notice names the message): write the brief of that "
                 "message — what it says and the context needed to understand it once the chat is "
                 "compacted (who asked, what for, what was decided), a few sentences, at most 4000 "
                 "characters. After the next compaction it is given back to you instead of the message. "
                 "`message` is <agent_id>#<turn> (or …/reply), as the notice names it. "
                 "Only a message of this chat: another chat's, a branch's parent included, "
                 "is refused. Writing it again replaces it. Only needed when chat memory is off for "
                 "this chat; when chat memory is on, #carry-brief works automatically like #carry."),
             "inputSchema": {"type": "object", "properties": {
                 "message": {"type": "string"}, "text": {"type": "string"}},
                 "required": ["message", "text"]}},
            {"name": "core_new",
             "description": (
                 "After the operator's #core-new: a new core. `name` is short (at most 60 "
                 "characters), in the operator's words; `type` is one of capability, feature, "
                 "interface, store, integration, internals, workflow, experiment; `reason` one line "
                 "on why it is kept in view when the message says; `anchors` the files or "
                 "file:symbol paths this core is in, as far as you know; `text` the operator's "
                 "message as typed (its first note). The same name again answers with the existing core."
                 + REPEAT_WHERE),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "name": {"type": "string"}, "type": {"type": "string"},
                     "reason": {"type": "string"}, "text": {"type": "string"},
                     "comment": {"type": "string", "description": "your one line under the operator's text"},
                     "anchors": {"type": "array", "items": {"type": "string"}},
                     "task_id": {"type": "string"},
                 },
                 "required": ["name", "type", "text"],
             }},
            {"name": "core_note",
             "description": (
                 "One note on a core. After #core-note: `text` is the operator's message "
                 "as typed and `comment` your one line (what you did with it, or what it means). "
                 "When finished work changes a core the operator tracks (the hook's notice "
                 "names them): `kind: \"auto\"`, `comment` only — one line on what changed, "
                 "with the task. The operator's notes count as approved; yours wait for approval."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string"}, "text": {"type": "string"}, "comment": {"type": "string"},
                     "kind": {"type": "string", "enum": ["note", "auto"]}, "task_id": {"type": "string"},
                 },
                 "required": ["id"],
             }},
            {"name": "core_attach",
             "description": (
                 "After #core in a message: attach that message to the matching core "
                 "(`message`: <agent_id>#<turn> or <agent_id>#<turn>/reply in this chat), and this chat's task when it has one "
                 "(`task_id`). A thing attached twice is attached once."),
             "inputSchema": {
                 "type": "object",
                 "properties": {"id": {"type": "string"}, "message": {"type": "string"},
                                "task_id": {"type": "string"}, "note": {"type": "string"}},
                 "required": ["id"],
             }},
            {"name": "core_off",
             "description": (
                 "After #core-off, once the operator confirmed which core with a number: "
                 "remove it from view. Its notes and links are kept; the operator can restore it "
                 "on its page."),
             "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
            {"name": "architecture_status",
             "description": (
                 "The operator typed #architecture: which of the three parts are out of "
                 "date — the form for the last scan, the architecture page, the map of the "
                 "program — each with the reason. Do only the needed ones, in that order "
                 "(the skill update-the-architecture)."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "architecture_material",
             "description": (
                 "The operator typed #architecture (or #page), or a #scan is ending: what the project's "
                 "architecture page is written from. Returns computed facts about the "
                 "project folder (standing, size, folders, newest files, recent commits), "
                 "the current page with the claims to check again, and the instructions "
                 "with the layout. Then architecture_page. `project`: another of this chat's "
                 "projects; the answer's folder_warning says when its folder is not where you work."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "map_material",
             "description": (
                 "#architecture found the map out of date (or the operator typed #map): what the map of the program is "
                 "written from. Returns computed facts about the repository (languages, "
                 "manifests, build and CI files, environment variables, ports), the "
                 "current map with what is wrong with it, the kinds, verbs and "
                 "templates, and the instructions. Then map_write. `project`: another of this chat's "
                 "projects; the answer's folder_warning says when its folder is not where you work."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "map_write",
             "description": (
                 "Write the next version of the map: one object {template, rows, "
                 "relations, notes} in the shape the instructions give. The answer "
                 "carries warnings (a template kind not answered, a path not found, a "
                 "relation naming no row): fix and write again." + REPEAT_WHERE),
             "inputSchema": {"type": "object", "properties": {
                 "map": {"type": "object", "description": "{template, rows[], relations[], notes{}}"},
                 "note": {"type": "string", "description": "one line: what this version changed"}},
                 "required": ["map"]}},
            {"name": "architecture_page",
             "description": (
                 "Write the next version of the architecture page: the whole page in "
                 "markdown, in the layout the instructions give, each item a claim with "
                 "`where:` and `seen:`. The answer carries warnings (paths not found, "
                 "items that do not say how you know): fix and write again." + REPEAT_WHERE),
             "inputSchema": {"type": "object", "properties": {
                 "text": {"type": "string", "description": "the whole page, markdown"},
                 "note": {"type": "string", "description": "one line: what this version changed"}},
                 "required": ["text"]}},
            {"name": "scan_material",
             "description": (
                 "The operator typed #scan: what the scan is written from. "
                 "Returns your last scan of the project, this chat's commits "
                 "since it (another agent's are not your window), the files "
                 "with line counts, the uncommitted files, the counters "
                 "(files_n, lines_add, lines_del, decisions_n) already "
                 "counted, and the instructions for the scan, its file entry "
                 "and its architecture form. Then write_entry, three times (with the same "
                 "`project` when you name one). The answer's folder_warning says when the "
                 "project's folder is not where you work."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "standup_material",
             "description": (
                 "The project's standup for one day (default: yesterday): "
                 "whether it is written, whether another agent is writing it, "
                 "every message of that day by chat, whole, with the commits each "
                 "turn made, the previous standup, and the instructions for writing it. Pass "
                 "`claim: true` when you are the one who writes it, `clip: true` when the "
                 "operator chose clipped messages. Then "
                 "write_entry {lens: \"standup\", fields: {..., for_date}}."),
             "inputSchema": {"type": "object", "properties": {
                 "date": {"type": "string", "description": "YYMM-DD; default yesterday"},
                 "claim": {"type": "boolean"},
                 "clip": {"type": "boolean", "description": "the start and end of each message only; the operator's choice"},
             }}},
            {"name": "standup_postpone",
             "description": "The operator said later: nobody is asked about this day's standup for `hours` (default 4).",
             "inputSchema": {"type": "object", "properties": {
                 "date": {"type": "string"}, "hours": {"type": "number"}}}},
            {"name": "task_work",
             "description": (
                 "What the repository saw in the turns that named this task: "
                 "the files, with lines added and deleted. Read it before "
                 "writing a `files` evidence item, so you judge the list "
                 "instead of hunting for it."),
             "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}},
                             "required": ["id"]}},
            {"name": "task_evidence_ask",
             "description": (
                 "The operator typed `#evidence`: get the instructions for this "
                 "task. Returns the operator's evidence prompt verbatim, the "
                 "server's short addition, and the files the repository saw. "
                 "Follow them, then call task_evidence."),
             "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}},
                             "required": ["id"]}},
            {"name": "publish_write",
             "description": (
                 "After the operator's #publish (the hook names the card, pu_…): write the card in the same turn. "
                 "`text` only when the operator asked you to write it (\"#publish about X\", \"describe …\"); "
                 "when their message is the text, leave it out — the message is the card's text and stays its "
                 "source. Never rewrite the operator's text unless asked. `context`: the block under the text — "
                 "what was done, for whom, before/after, numbers; when asked for one piece (\"add how it looks "
                 "on a phone\"), write only that piece on top of the context you read. Each write of text or "
                 "context is a version; `base` is the card's rev you read. Attach what belongs to it, by id or "
                 "by path, never guessed: `tasks` (tk_… ids, any project), `notes` (nt_…), `commits` "
                 "({sha, repo}: repo is the repository's folder; left out, the project's), `files` ({path, "
                 "title}: any file on this machine, copied onto the card, up to 25MB), `images` ({path, title}: "
                 "screenshots, original size), `links` ({title, url}, http(s)). `merge`: a card this chat "
                 "made a moment ago about the same thing, folded into this one. The same attachment again is "
                 "the existing one."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the card, pu_… (the hook names it)"},
                     "text": {"type": "string", "description": "the card's text; only when the operator asked you to write it"},
                     "context": {"type": "string", "description": "the context block under the text (markdown)"},
                     "note": {"type": "string", "description": "one line: what this version changed"},
                     "base": {"type": "integer", "description": "the card's rev you read; refused if someone wrote since"},
                     "tasks": {"type": "array", "items": {"type": "string"}, "description": "tk_… ids"},
                     "notes": {"type": "array", "items": {"type": "string"}, "description": "nt_… ids"},
                     "commits": {"type": "array", "items": {
                         "type": "object",
                         "properties": {"sha": {"type": "string"}, "repo": {"type": "string"}},
                         "required": ["sha"]}},
                     "files": {"type": "array", "items": {
                         "type": "object",
                         "properties": {"path": {"type": "string", "description": "the file on this machine; read by the tool"},
                                        "title": {"type": "string"}},
                         "required": ["path"]}},
                     "images": {"type": "array", "items": {
                         "type": "object",
                         "properties": {"path": {"type": "string", "description": "the image file on this machine; read by the tool"},
                                        "title": {"type": "string"}},
                         "required": ["path"]}},
                     "links": {"type": "array", "items": {
                         "type": "object",
                         "properties": {"title": {"type": "string"}, "url": {"type": "string"}},
                         "required": ["url"]}},
                     "merge": {"type": "string", "description": "pu_… of a card this chat made about the same thing, folded into this one"},
                 },
                 "required": ["id"]}},
            {"name": "entrypoints",
             "description": (
                 "The project's entry points: each topic's id, name, state, what it is, its ways in "
                 "and the last messages of where it stopped. Read it to find the topic of your work. "
                 "With `id` (the one the #entrypoint notice named): what the operator's command opened — "
                 "a new topic, a new version of the record of the topic they chose, or nothing yet "
                 "(pending: entrypoint_ask first) — with the record as it is and what to write."),
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "ep_… from the #entrypoint notice"}}}},
            {"name": "entrypoint_stop",
             "description": (
                 "One message of where a topic stopped, in one or two plain sentences: what is done, "
                 "what is not, what waits for whom. At #done, once for the task's topic (the task_done "
                 "answer names it, with `task_id`). Never the record, never a list of everything."),
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "the entry point, ep_…"},
                 "text": {"type": "string", "description": "at most 1000 characters"},
                 "task_id": {"type": "string", "description": "the task of this topic it is about"}},
                 "required": ["id", "text"]}},
            {"name": "entrypoint_way",
             "description": (
                 "Add a way in to a topic: what the operator opens to look at the work — a page, a "
                 "site, an app, a file, a folder, a script, an artifact — with where it opens, the "
                 "command that starts it, its folder and port. Only when you made it or a way to open "
                 "it changed (port, command, folder). `way_id` changes one an agent wrote; one the "
                 "operator wrote is theirs."),
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "the entry point, ep_…"},
                 "way_id": {"type": "string"},
                 "way": {"type": "object", "properties": {
                     "name": {"type": "string", "description": "a few words, what the operator calls it"},
                     "kind": {"type": "string", "enum": ["page", "site", "app", "file", "folder", "script", "artifact"]},
                     "url": {"type": "string"}, "path": {"type": "string"},
                     "command": {"type": "string", "description": "the start command, run in `folder`"},
                     "folder": {"type": "string"}, "port": {"type": "integer"},
                     "note": {"type": "string", "description": "one line the reader needs"}},
                     "required": ["name", "kind"]}},
                 "required": ["id", "way"]}},
            {"name": "entrypoint_shot",
             "description": (
                 "A screenshot of a way in you made or changed, taken while it is up: the image file's "
                 "`path` on this machine (PNG, JPEG, GIF or WebP; read by the tool) and a one-line "
                 "caption of what it shows. `replaces`: a shot of yours it takes the place of."),
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string"}, "way_id": {"type": "string"},
                 "path": {"type": "string"}, "caption": {"type": "string"},
                 "replaces": {"type": "string"}},
                 "required": ["id", "way_id", "path"]}},
            {"name": "entrypoint_offer",
             "description": (
                 "Only when something new to open appeared (a page, a server, a site, a dashboard, an "
                 "artifact with a link) or a way to open one changed, and it is not a one-off result: "
                 "`name` (a few words) and `why`. Answers the topics like it and `next`: add the way in "
                 "to the match, or the one line that offers a new entry point to the operator. Writes "
                 "nothing; the operator keeps it with #entrypoint."),
             "inputSchema": {"type": "object", "properties": {
                 "name": {"type": "string"}, "why": {"type": "string"}},
                 "required": ["name"]}},
            {"name": "entrypoint_ask",
             "description": (
                 "Right after the operator's #entrypoint (the id the notice named). Nothing is made yet: "
                 "the operator chooses the topic. Send `name`, your proposal for a new topic, about four "
                 "words, from their words or this chat. Answers the topics of this project the command may "
                 "mean, numbered, with a last line for a new topic, and `show`: the offer the server wrote, in "
                 "the operator's language, several lines per topic. Give it exactly as given, every line, as the "
                 "end of your reply; never shorten, translate or retell it. When the operator typed a topic's exact name, it "
                 "answers instead that a new version of that topic was opened."),
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "the id from the #entrypoint notice"},
                 "name": {"type": "string", "description": "a name for a new topic, at most 80 characters"}},
                 "required": ["id", "name"]}},
            {"name": "entrypoint_answer",
             "description": (
                 "The operator answered the entrypoint_ask line. Send `number`, the line they chose (0 when "
                 "none), and `name` only when they wrote one, as they wrote it. The server checks both "
                 "against their next message; an existing topic opens a new version of its record for this "
                 "chat, the new-topic line makes the topic. Answers the topic, its record and what to write; "
                 "a retry answers the same."),
             "inputSchema": {"type": "object", "properties": {
                 "number": {"type": "integer", "description": "the number the operator chose, 0 when none"},
                 "name": {"type": "string", "description": "the name the operator wrote, if any"},
                 "id": {"type": "string", "description": "the #entrypoint's id, when the chat asked about two"}},
                 "required": ["number"]}},
            {"name": "task_topic",
             "description": "Set the topic of a task: the entry point (ep_…) its work belongs to; \"\" clears.",
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "the task, tk_…"},
                 "topic": {"type": "string", "description": "the entry point, ep_…"}},
                 "required": ["id", "topic"]}},
            {"name": "task_evidence",
             "description": (
                 "Attach evidence to a task. Follow the operator's instructions: "
                 "they arrive in the task_report answer, or from "
                 "task_evidence_ask after `#evidence`. Each item has a one-line "
                 "title. `text`: markdown. `image`: base64 (png/jpg/webp/gif). "
                 "`files`: what was touched. `change`: what landed. At most "
                 f"{evidence_max} items in one post; the operator's prompt usually "
                 "asks for 1–3. The same item posted twice is one item."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string"},
                     "items": {"type": "array", "items": {
                         "type": "object",
                         "properties": {
                             "kind": {"type": "string", "enum": ["text", "image", "files", "change"]},
                             "title": {"type": "string"},
                             "body": {"type": "string", "description": "text items: the markdown"},
                             "data_base64": {"type": "string", "description": "image items: the file, base64"},
                             "ext": {"type": "string", "enum": ["png", "jpg", "jpeg", "webp", "gif"]},
                             "start_here": {
                                 "type": "string",
                                 "description": "files items: the one file or file:Symbol to open first",
                             },
                             "paths": {
                                 "type": "array",
                                 "description": "files items: one record per file touched",
                                 "items": {
                                     "type": "object",
                                     "properties": {
                                         "path": {"type": "string"},
                                         "action": {"type": "string",
                                                    "enum": ["created", "modified", "deleted", "renamed"]},
                                         "lines_add": {"type": "integer"},
                                         "lines_del": {"type": "integer"},
                                         "importance": {"type": "integer", "description": "1-5"},
                                         "blast_radius": {"type": "integer", "description": "1-10"},
                                         "test_coverage": {"type": "string",
                                                           "enum": ["covered", "partial", "untested"]},
                                         "security_surface": {"type": "boolean"},
                                         "why": {"type": "string", "description": "one sentence"},
                                     },
                                     "required": ["path"],
                                 },
                             },
                             "changes": {
                                 "type": "array",
                                 "description": "change items: one record per thing that landed",
                                 "items": {
                                     "type": "object",
                                     "properties": {
                                         "op": {"type": "string", "enum": ARCH_OPS},
                                         "type": {"type": "string", "enum": sorted(ARCH_TYPES)},
                                         "name": {"type": "string"},
                                         "path": {"type": "array", "items": {"type": "string"}},
                                         "note": {"type": "string", "description": "one line"},
                                     },
                                     "required": ["op", "type", "name"],
                                 },
                             },
                         },
                         "required": ["kind", "title"],
                     }},
                 },
                 "required": ["id", "items"],
             }},
            {"name": "task_due",
             "description": (
                 "The operator's #due in this turn grants one scheduling write. Only the tasks "
                 "named or created by that message may be changed. Read dates and recurrence from "
                 "the message, then report the values returned by this tool."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "turn": {"type": "integer", "minimum": 1, "description": "The turn from the #due notice"},
                     "changes": {"type": "array", "minItems": 1, "items": {
                         "type": "object", "additionalProperties": False,
                         "properties": {
                             "id": {"type": "string"},
                             "due_date": {"type": "string", "description": "YYYY-MM-DD, or empty to clear"},
                             "resurface_on": {"type": "string", "description": "YYYY-MM-DD, or empty to clear"},
                             "resurface_every_days": {"description": "Days between returns, or empty to clear",
                                                      "anyOf": [{"type": "integer", "minimum": 1}, {"const": ""}]},
                         },
                         "required": ["id"], "minProperties": 2,
                     }},
                 },
                 "required": ["turn", "changes"],
             }},
            {"name": "task_update",
             "description": (
                 "Edit one task; every change lands in its history log. "
                 "Status belongs to the operator — changing it is refused "
                 "unless the task allows auto-manage; use task_report when "
                 "your work is done. The one exception: a card you created "
                 "in the `agent` column you may drop with "
                 "`status: \"done-archived\"`. Priority, sprint, due date "
                 "and the operator's switches are refused by name. Title, "
                 "description and today_on: only on a task you created; on "
                 "the operator's or another agent's task they are refused — "
                 "add a comment instead (open on any task). "
                 "Keep the same request_id when retrying a comment. A task the "
                 "operator made from a message of your chat (the #task-title "
                 "notice names it): you set its title once, ≤ 80 characters."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string"},
                     "status": {"type": "string", "enum": task_status},
                     "priority": {"type": "string", "enum": ["p1", "p2", "p3"],
                                  "description": "queue priority on a task you created (p1, p2, p3)"},
                     "title": {"type": "string"},
                     "today_on": {"type": "string",
                                  "description": "ISO date to plan it for that day; empty clears "
                                                 "(a task you created only)"},
                     "description": {"type": "string",
                                     "description": "the task's text: what is wrong or wanted, and where "
                                                    "(not on a #now card: its text is the operator's message)"},
                     "comment": {"type": "string",
                                 "description": "a note of yours, added after the task's text under "
                                                "'--- comment from agent:'"},
                     "request_id": {"type": "string", "minLength": 1, "maxLength": 128,
                                    "description": "use a new ID for each new comment"},
                 },
                 "required": ["id"],
             }},
            {"name": "interpret",
             "description": (
                 "Write the interpretation of a kept #vision, #rule, #problem or "
                 "#entrypoint (the id the [slightly-parallel] notice named): the "
                 "message read with the conversation around it, in plain words. "
                 "An entry point's record has five sections: What, Where, How, State, Next; it is written "
                 "only right after the operator's #entrypoint in this chat, once they chose the topic "
                 "(entrypoint_ask, entrypoint_answer): a new one, or an existing one, which opens a new "
                 "version of its record. "
                 "Each write is a version; the current one is what the page shows."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "lens": {"type": "string", "enum": ["vision", "rule", "problem", "entrypoint"]},
                     "id": {"type": "string"},
                     "text": {"type": "string", "description": "markdown"},
                     "note": {"type": "string", "description": "one line on what changed"},
                 },
                 "required": ["lens", "id", "text"],
             }},
            {"name": "skill_draft",
             "description": (
                 "Write SKILL.md (and the files beside it) for this session’s captured #skill while it is an unedited draft: "
                 "the steps as they were done in this session. Leave `files` "
                 "out to keep the ones the skill has; send {} to remove them. "
                 "The answer lists `checks` — fix every error and post again."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "sk_… from the notice"},
                     "skill_md": {"type": "string"},
                     "files": {"type": "object",
                               "description": "{relative path: text}"},
                     "note": {"type": "string"},
                 },
                 "required": ["id", "skill_md"],
             }},
            {"name": "artifact_write",
             "description": (
                 "Make or refresh the record of an artifact you wrote as a "
                 "folder at <data_root>/projects/<project>/artifacts/<name>/ (the "
                 "[slightly-parallel] #artifact notice names the path): ARTIFACT.md "
                 "with name, kind and description on top, the files beside "
                 "it. Call it again after editing the folder."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "ar_… from the notice"},
                     "name": {"type": "string",
                              "description": "the folder name: lowercase letters, digits, single hyphens"},
                     "kind": {"type": "string", "enum": ["dataset", "document", "page", "app", "other"]},
                     "description": {"type": "string",
                                     "description": "what it is and what it is for, one or two sentences"},
                 },
                 "required": ["id", "name", "kind", "description"],
             }},
            {"name": "doc_version",
             "description": (
                 "Post the finished text of a Storyboard document as its next "
                 "version — after the operator handed you the document's pack "
                 "(the doc id dc_… is on the pack's second line). Markdown "
                 "body, the whole document; note is one line on what this "
                 "version changed. An unknown id is refused."),
             "inputSchema": {
                 "type": "object",
                 "properties": {
                     "id": {"type": "string", "description": "the doc id (dc_…) from the pack"},
                     "body": {"type": "string", "description": "the finished document, in markdown"},
                     "note": {"type": "string", "description": "optional: one line on what this version changed"},
                 },
                 "required": ["id", "body"],
             }},
            {"name": "deck",
             "description": "Every running sprint block across all projects: clocks, tasks, timers.",
             "inputSchema": {"type": "object", "properties": {
                 "days": {"type": "integer", "minimum": 0, "maximum": mcp_args.SPRINT_DECK_DAYS_LIMIT,
                          "description": "include a per-day series this long"}}}},
            {"name": "search",
             "description": "Find tasks, decisions and agents by text.",
             "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}},
                             "required": ["q"]}},
            {"name": "project",
             "description": "One project's bundle: summary, decisions, activity, agents.",
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "doctor",
             "description": "Data-integrity report over the whole data root — run when something looks wrong.",
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "checkup",
             "description": "After #sp: is Slightly Parallel working for this chat and this folder — the folder's "
                            "project, this chat recorded, MCP, capture, hooks, contract, skills, data, disk, backups, "
                            "the server's memory and errors. Each finding: ok, note, concern or unknown, with its "
                            "evidence and next step. Reads only.",
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "usage",
             "description": (
                 "The tokens this chat used, the plan limits and the project's day. `block` is the text "
                 "#usage prints: give it as it is, in a code block, and add nothing but one line when "
                 "something stands out (a cache rebuild, a limit over 80%). `summary` holds the numbers "
                 "of the Usage page for `project` (this chat's home, or all) over `range` (today, "
                 "7d or 30d). Reads only."),
             "inputSchema": {"type": "object", "properties": {
                 "range": {"type": "string", "enum": ["today", "7d", "30d"]}}}},
            {"name": "usage_prices_material",
             "description": ("Only after the operator's #usage-price: the models the chats used, the API prices "
                             "now, the pages to read and the instructions. Then usage_prices_write."),
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "usage_prices_write",
             "description": ("Only after the operator's #usage-price: one update of the API prices, dollars per "
                             "million tokens, read from the providers' own pages. The days before keep their "
                             "prices. Answers what changed, and warnings."),
             "inputSchema": {"type": "object", "properties": {
                 "models": {"type": "object", "description": "{model: {input, write_5m, write_1h, read, output, over_tokens?, over?}}; write_5m and write_1h may be null"},
                 "sources": {"type": "array", "items": {"type": "string"}, "description": "the https pages the prices were read from"},
                 "note": {"type": "string", "description": "one line: what you left out, and why"}},
                 "required": ["models", "sources"]}},
            {"name": "note_write",
             "description": (
                 "Write a note: a text the operator will read again or keep, instead of a long chat reply "
                 "or a markdown file — context to come back to, a text to paste elsewhere, a review with "
                 "pictures, a plan for helpers, a helper's report, the steps only the operator can do. "
                 "`text` is markdown whose first line is `# Title`; `## ` headings make its sections. "
                 "Blocks: ```copy Title …``` (a text to paste, with a copy button); `- [ ] step` "
                 "(a checklist the operator ticks); ```choice Question with lines `1. option` (the "
                 "operator picks one; read it back with notes {id}); ```gallery with lines "
                 "`![caption](file.png)`; `:::fold Title` … `:::` (folded); ```mermaid. Ids like tk_… "
                 "ep_… dc_… show as live chips. `images`: the picture files the text names, read here. "
                 "`id` writes the next version of a note (any chat of the project); `base` is the "
                 "version you read. Refused: two questions or two checklist lines that read the same, and a "
                 "version over the operator's answers you have not read (the refusal lists them). "
                 "Then say one line in the chat and the note's id." + REPEAT_WHERE),
             "inputSchema": {"type": "object", "properties": {
                 "text": {"type": "string", "description": "the markdown, first line `# Title`"},
                 "kind": {"type": "string", "enum": ["context", "paste", "review", "plan", "report", "actions"],
                          "description": "context: to know when coming back; paste: a text for another chat or "
                                         "place; review: pictures and the choice they ask; plan: a spec for helpers; "
                                         "report: what a helper found and did; actions: what only the operator can do"},
                 "title": {"type": "string", "description": "only when the text has no `# Title` line"},
                 "task_id": {"type": "string", "description": "the tk_… the note is for"},
                 "entrypoint_id": {"type": "string", "description": "the ep_… topic it belongs to"},
                 "replaces": {"type": "string", "description": "an older nt_… this note replaces"},
                 "id": {"type": "string", "description": "nt_…: write the next version of this note"},
                 "base": {"type": "integer", "description": "with id: the version you read; refused if another chat wrote since"},
                 "images": {"type": "array", "items": {"type": "object", "properties": {
                     "path": {"type": "string", "description": "the file on this machine; the text names it by file name"},
                     "caption": {"type": "string"}}, "required": ["path"]}}},
                 "required": ["text", "kind"]}},
            {"name": "note_image",
             "description": (
                 "Add a picture to a note (PNG, JPEG, GIF or WebP; `path` on this machine). Answers its "
                 "ni_… id and the markdown line to put in the note's next version (note_write with id)."),
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "the note, nt_…"},
                 "path": {"type": "string"}, "caption": {"type": "string"}},
                 "required": ["id", "path"]}},
            {"name": "note_subscribe",
             "description": (
                 "Subscribe this chat to operator ticks, answers and comments on one note (`off: true` unsubscribes). "
                 "The note's author and its task's active chat are subscribed automatically; updates arrive as a summary "
                 "message 10 seconds after the last visible reader leaves, within 7 minutes of the latest response."),
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "the note, nt_…"},
                 "off": {"type": "boolean", "description": "true to unsubscribe this chat from the note"}},
                 "required": ["id"]}},
            {"name": "notes",
             "description": (
                 "The project's notes, one line each with what waits on the operator; with `task_id` the "
                 "notes of that task. With `id`: one note whole, and `operator` — each checklist item "
                 "ticked or not, each choice's answer, plus `comments` on the note and its items, and "
                 "`earlier`: answers and ticks on questions a later version no longer has. "
                 "A comment carries the original item label, section and note version. With `answers`: "
                 "only what the operator answered, ticked and commented, without the text. Reads only."),
             "inputSchema": {"type": "object", "properties": {
                 "id": {"type": "string"}, "task_id": {"type": "string"},
                 "answers": {"type": "boolean", "description": "with id: only the operator's answers, ticks and comments"}}}},
            {"name": "message",
             "description": (
                 "Send a message to another chat — an agent, by its agent_id (cc-…, codex-…). Loaded Codex threads receive a wake to read messages. "
                 "Terminal and hook delivery send a short notice; a short text may come quoted with it. Otherwise read the body with messages. "
                 "Tags in the message are inactive. `reply_to` is the msg_… you answer. "
                 "Your agent_id is stamped; you cannot send as the operator."),
             "inputSchema": {"type": "object", "properties": {
                 "to": {"type": "string", "description": "the agent_id of the chat the message is for"},
                 "text": {"type": "string", "description": "the message, at most 8000 characters"},
                 "reply_to": {"type": "string", "description": "the msg_… this message answers"}},
                 "required": ["to", "text"]}},
            {"name": "messages",
             "description": (
                 "This chat's messages from other agents (and the operator's page): `unread` first — reading "
                 "marks them read — then `recent`, the newest read ones. Each has id, from_agent, text, sent_at, "
                 "reply_to, delivered_via (codex, terminal, stop, hook, inbox). `in_flight` names messages awaiting "
                 "confirmation from their transport. Check `sent` for this chat's newest outgoing messages. Answer one with "
                 "message {to: from_agent, text, reply_to: id}."),
             "inputSchema": {"type": "object", "properties": {
                 "recent": {"type": "integer", "minimum": 0, "maximum": mcp_args.MESSAGES_RECENT_LIMIT,
                            "description": "how many read and sent messages to show per list (default 10)"}}}},
            {"name": "chat_mark",
             "description": (
                 "Record a batch of chat fragments and topics for this chat, mark noise turns as `skipped_turns`, "
                 "or retrospectively attach `tasks` and real project `cores` (`cr_…`) to existing fragments via "
                 "`link_fragments`. Each item in `mark` has `topic` (`\"new\"`, `\"new:<alias>\"`, or `\"tp_…\"`), "
                 "`turns` (`[38, 39]` or `\"38-39\"`), `importance` (`0..4`), factual `log`, optional `tasks` (`tk_…`), "
                 "optional `cores` (`cr_…`), optional `work` (`{desc, where?, findings?}`), and optional `invalidates` "
                 "(bare list of fragment IDs explicitly overturned). Fragments have no "
                 "titles or domains. Coverage and skipped turns return ranges and count. Follow next_turn_page via chat_memory(turn_page=…). " + REPEAT_WHERE),
             "inputSchema": {"type": "object", "properties": {
                 "mark": {"type": "array", "items": {
                     "type": "object",
                     "properties": {
                         "topic": {"type": "string", "description": "'new', 'new:<alias>', or existing 'tp_…'"},
                         "turns": {"type": ["array", "string"], "items": {"type": "integer"}},
                         "importance": {"type": "integer", "minimum": 0, "maximum": 4},
                         "log": {"type": "string", "description": "short factual log of what happened in these turns"},
                         "tasks": {"type": "array", "items": {"type": "string"}},
                         "cores": {"type": "array", "items": {"type": "string"}, "description": "real project cr_… IDs"},
                         "work": {"type": "object", "properties": {
                             "desc": {"type": "string", "description": "short factual description (up to 200 chars)"},
                             "where": {"type": "array", "items": {"type": "string"}},
                             "findings": {"type": "array", "items": {"type": "string"}},
                         }, "required": ["desc"]},
                         "invalidates": {
                             "type": "array",
                             "items": {"type": "string"},
                             "description": (
                                 "List fragment IDs (`fr_04` or `<chat_id>/fr_06`) whose decisions or conclusions "
                                 "were explicitly overturned or disproved. Leave empty for normal continuation, "
                                 "refinement, or next work steps."
                             ),
                         },
                     },
                     "required": ["topic", "turns", "importance", "log"],
                 }},
                 "skipped_turns": {"type": ["array", "string"], "items": {"type": "integer"}},
                 "link_fragments": {"type": "array", "items": {
                     "type": "object",
                     "properties": {
                         "id": {"type": "string", "description": "existing fragment ID (fr_…)"},
                         "tasks": {"type": "array", "items": {"type": "string"}},
                         "cores": {"type": "array", "items": {"type": "string"}},
                     },
                     "required": ["id"],
                 }},
             }}},
            {"name": "chat_memory",
             "description": (
                 "Use a hook read_id alone to fetch a restore packet. Follow next_cursor until null. "
                 "Read chat topics, fragments, and turn coverage at `depth` (`log`, `quotes`, or `highlights`), "
                 "and selectively expand individual messages (`38/u`, `38/a`, `38/m`, `38/m:msg_…`, `msg:msg_…`), "
                 "a fragment's technical `work` block (`fr_01/work`), or a whole fragment (`fr_01`) into `expanded`. "
                 "Omit `chat` to read this chat; pass `chat` (`cc-…`, `codex-…`, `ag-…`) to read another chat."),
             "inputSchema": {"type": "object", "properties": {
                 "chat": {"type": "string", "description": "agent_id of the chat to read; leave out for this chat"},
                 "topic": {"type": "string", "description": "filter to one topic (tp_…)"},
                 "fragment": {"type": "string", "description": "filter to one fragment (fr_…)"},
                 "depth": {"type": "string", "enum": ["log", "quotes", "highlights"]},
                 "expand": {"type": ["array", "string"], "items": {"type": "string"},
                            "description": "item address(es) to expand in full: 38/u, 38/a, 38/m:msg_…, msg:msg_…, fr_01/work, fr_01"},
                 "read_id": dict(mcp_memory_context.READ_ID_PARAM_SCHEMA),
                 "turn_page": {"type": "integer", "minimum": 1, "maximum": 2147483647,
                               "description": "Turn lists return ranges and total count. Repeat with next_turn_page as turn_page."},
                 "cursor": {"type": "string", "description": "Pass next_cursor from a restore page with its read_id."},
             }}},
            {
                **mcp_memory_context.MEMORY_CONTEXT_TOOL_SCHEMA,
                "inputSchema": {
                    **mcp_memory_context.MEMORY_CONTEXT_TOOL_SCHEMA["inputSchema"],
                    "properties": dict(mcp_memory_context.MEMORY_CONTEXT_TOOL_SCHEMA["inputSchema"]["properties"]),
                },
            },
        ])

        schema = self.schema or {}
        allowed = {t["name"] for t in schema.get("tools", [])}.intersection(OPTIONAL_TOOLS)
        team = bool(allowed)
        if team:
            allowed = self._team_tools(allowed)
        elif schema.get("registry_available"):
            try:
                if self.identity().get("registry"):
                    allowed.update(REGISTRY_TOOLS)
            except ApiError:
                pass
        if team:
            message = next(t for t in tools if t["name"] == "message")
            message["inputSchema"]["properties"].update(ops_tools.message_fields())
            message["inputSchema"]["required"] = ["text"]
        tools.extend(ops_tools.definitions(allowed, mcp_args.TOOL_ARGS))
        return tools

    def _team_tools(self, allowed: set[str]) -> set[str]:
        """A worker and a critic see only what is theirs. When nobody can say who asks, all are listed: the
        server checks each call anyway."""
        try:
            agent = str(self.identity().get("agent_id") or "")
        except ApiError:
            agent = ""      # A launched agent asks for its tools before its first turn: its terminal tells.
        try:
            query = urllib.parse.urlencode({"agent_id": agent, "terminal": os.environ.get("SP_TERMINAL", "").strip()})
            own = self.api.get("/api/agentops/team_tools?" + query).get("tools")
        except ApiError:
            own = None
        return allowed if own is None else allowed.intersection(own)

    def _type_problems(self, name: str, args: dict) -> list[str]:
        if self._argument_schemas is None:
            self._argument_schemas = {tool["name"]: _argument_schema(tool) for tool in self._tool_definitions()}
        return _shape_problems("", args, self._argument_schemas.get(name, {}))

    def call(self, name: str, args: dict) -> Any:
        self._in_call, self._call_identity = True, None
        try:
            return self._call_tool(name, args)
        finally:
            self._in_call, self._call_identity = False, None

    def _call_tool(self, name: str, args: dict) -> Any:
        problems = _argument_problems(name, args)
        shapes = self._type_problems(name, args)
        entry = self._ENTRY_HANDLERS.get(name)
        # Entry tools combine argument and field refusals after reading the schema.
        if shapes or entry is None:
            _refuse_all(problems + shapes)
        if entry is not None:
            self.ensure()
            return entry(self, args, problems)

        handler = self._TOOL_HANDLERS.get(name)
        if handler is None:
            raise ApiError(f"unknown tool: {name}")
        self.ensure()
        return handler(self, name, args)

    def _call_interpret(self, _name: str, args: dict) -> Any:
        lens = _text(args, "lens")
        base = {"vision": "visions", "rule": "rules", "problem": "problems", "entrypoint": "entrypoints"}.get(lens)
        if base is None:
            raise ApiError("lens must be vision, rule, problem or entrypoint")
        return self.api.post(
            f"/api/{base}/{_id(args)}/interpretation",
            {"agent_id": self.identity()["agent_id"],
             "text": _text(args, "text"), "note": _text(args, "note")},
        )

    def _call_artifact_write(self, _name: str, args: dict) -> Any:
        return self.api.post(
            f"/api/artifacts/{_id(args)}/write",
            {"agent_id": self.identity()["agent_id"],
             "name": _text(args, "name"), "kind": _text(args, "kind"),
             "description": _text(args, "description")},
        )

    def _call_doc_version(self, _name: str, args: dict) -> Any:
        return self.api.post(
            f"/api/docs/{_id(args)}/versions",
            {"agent_id": self.identity()["agent_id"],
             "body": _text(args, "body"), "note": _text(args, "note")},
        )

    def _call_skill_draft(self, _name: str, args: dict) -> Any:
        body: dict[str, Any] = {
            "agent_id": self.identity()["agent_id"],
            "skill_md": _text(args, "skill_md"),
            "note": _text(args, "note"),
        }
        if "files" in args and args.get("files") is not None:
            body["files"] = args["files"]
        return self.api.post(f"/api/skills/{_id(args)}/draft", body)

    def _call_write_entry(self, args: dict, problems: list[str]) -> Any:
        lens = _text(args, "lens")
        spec = self.lenses.get(lens)
        if spec is None:
            allowed = sorted(n for n, l in self.lenses.items() if l.get("agent_write", True))
            # Everything else depends on the lens: the arguments' own
            # faults are said first, else the lens.
            raise _refusal(problems or [f"unknown lens {lens!r} — one of: {', '.join(allowed)}"])
        fields, placed = _one_project(lens, args)
        # Fields by name only: the numbered storage slots (l1…l4) are not
        # a way in. A name the lens lacks is refused, never routed around.
        # Every fault at once (tk_90c1ba5f): the arguments, the project's
        # place, a name the lens lacks and a value outside its vocabulary;
        # all before the stamp is read (the stamped names pass the names).
        _refuse_all(problems + placed + self._name_problems(lens, spec, fields)
                    + self._vocab_problems(lens, fields))
        # Identity last, over anything of the same name in `fields`.
        who = self.identity()
        payload = {**fields, **self._stamp(args, who=who), **_write_key(args)}
        reply = self._post_intent(f"/api/{spec['base']}", payload, who, preserve_legacy=True)
        return _with_where(reply, payload["project"])

    def _call_update_entry(self, args: dict, problems: list[str]) -> Any:
        lens = _text(args, "lens")
        spec = self.lenses.get(lens)
        if spec is None:
            raise _refusal(problems or [f"unknown lens {lens!r}"])
        changes = dict(args.get("changes") or {})
        problems += _not_stamped(changes)

        def _unknown(spec: dict) -> list[str]:
            texts = spec.get("text_fields") or []
            open_texts = texts if spec.get("headline_mutable") else texts[1:]
            return [k for k in changes
                    if k not in spec["mutable"] and k not in open_texts and k not in mcp_args.STAMPED]
        unknown = _unknown(spec)
        if unknown and self._refresh(lens):
            spec = self.lenses.get(lens) or spec
            unknown = _unknown(spec)
        if unknown:
            first = (spec.get("text_fields") or [""])[0]
            problems.append(
                f"{lens} cannot change {', '.join(unknown)} — it takes "
                f"{', '.join((spec.get('text_fields') or [])[1:] + spec['mutable']) or 'nothing'}. "
                f"The first field ({first or 'the headline'}) is fixed once written: "
                "write a new entry instead."
            )
        # Every fault at once (tk_90c1ba5f).
        _refuse_all(problems + self._vocab_problems(lens, changes))
        # Identity last, as every other write: without it the server read
        # the change as the operator's, and an agent could end a sprint or
        # retire a skill — the operator-only gates look at who writes.
        return self.api.post(f"/api/{spec['base']}/{_id(args)}/update",
                             {**changes, "agent_id": self.identity()["agent_id"]})

    def _call_tasks(self, _name: str, args: dict) -> Any:
        project = self._target(args)
        q = f"/api/tasks?project={urllib.parse.quote(project)}"
        if args.get("status"):
            q += f"&status={urllib.parse.quote(args['status'])}"
        return self.api.get(q)

    def _call_task_done(self, _name: str, args: dict) -> Any:
        who = self.identity()
        raw = args.get("proposals")
        if raw is None or raw == "" or raw == []:
            # Without proposals: the answer it always was.
            return self.api.get(f"/api/done-tags?agent_id={urllib.parse.quote(str(who['agent_id']))}")
        return self.api.post("/api/done-tags", {"agent_id": who["agent_id"], "proposals": raw})

    def _call_next_tasks(self, _name: str, args: dict) -> Any:
        return self.api.post("/api/next-tasks/make",
                             {"agent_id": self.identity()["agent_id"], "numbers": args.get("numbers")})

    def _call_undo(self, name: str, args: dict) -> Any:
        stamp = self._approval_identity()
        if name == "undo_find":
            return self.api.get(f"/api/undo/candidates?{urllib.parse.urlencode(stamp)}")
        if name == "undo_propose":
            return self.api.post("/api/undo/propose", {**stamp, "ids": _list(args, "ids")})
        if name == "undo_apply":
            return self.api.post("/api/undo/apply", stamp)
        return self.api.post("/api/undo/restore", {"agent_id": stamp["agent_id"], "id": _id(args)})

    def _call_architecture_status(self, _name: str, args: dict) -> Any:
        return self.api.get(
            f"/api/architecture/status?project={urllib.parse.quote(self._target(args))}")

    def _call_architecture_material(self, name: str, args: dict) -> Any:
        who = self.identity()
        target = self._target(args, who)
        if name == "architecture_material":
            return self.api.get("/api/architecture/page/material?" + self._material_query(who, target))
        return _with_where(self.api.post("/api/architecture/page", {
            "project": target, "agent_id": who["agent_id"],
            "text": args.get("text") or "", "note": args.get("note") or ""}), target)

    def _call_map_material(self, name: str, args: dict) -> Any:
        who = self.identity()
        target = self._target(args, who)
        if name == "map_material":
            return self.api.get("/api/map/material?" + self._material_query(who, target))
        return _with_where(self._post_intent("/api/map", {
            "project": target, "agent_id": who["agent_id"],
            "map": args.get("map") or {}, "note": args.get("note") or "", **_write_key(args)}, who), target)

    def _call_scan_material(self, _name: str, args: dict) -> Any:
        who = self.identity()
        return self.api.get("/api/scans/material?" + self._material_query(who, self._target(args, who)))

    def _call_standup_material(self, name: str, args: dict) -> Any:
        who = self.identity()
        # A standup is the home's only: no `project` argument (note §2).
        project = self._target(args, who)
        date = _text(args, "date")
        if name == "standup_postpone":
            return self.api.post("/api/standups/postpone",
                                 {"project": project, "date": date,
                                  "hours": 4 if args.get("hours") is None else args["hours"]})
        if args.get("claim"):
            got = self.api.post("/api/standups/claim",
                                {"project": project, "date": date,
                                 "agent_id": who["agent_id"]})
            if not got.get("claimed"):
                return got  # written already, or another agent is writing it
        query = {"project": project, "date": date}
        if args.get("clip"):
            query["clip"] = "true"
        return self.api.get("/api/standups/material?" + urllib.parse.urlencode(query))

    def _call_task_evidence(self, _name: str, args: dict) -> Any:
        return self.api.post(
            f"/api/tasks/{_id(args)}/evidence",
            {"agent_id": self.identity()["agent_id"],
             "items": args.get("items") or []},
        )

    def _call_task_story(self, _name: str, args: dict) -> Any:
        return self.api.post(
            f"/api/tasks/{_id(args)}/story",
            {"agent_id": self.identity()["agent_id"],
             "request_id": _text(args, "request_id"),
             "body": _text(args, "body"),
             "images": args.get("images") or []},
        )

    def _call_pins(self, _name: str, args: dict) -> Any:
        kind = _text(args, "kind", default="pin")
        path = {"pin": "pins", "carry": "carries", "fork": "forks"}.get(kind)
        if path is None:
            raise ApiError("kind is pin, carry or fork")
        scope = _text(args, "scope", default="chat")
        if scope not in ("chat", "project"):
            raise ApiError("scope is chat or project")
        who = self.identity()
        query = {"full": "true", "q": _text(args, "q"),
                 "project": self._target(args, who)}
        if scope == "chat":
            query["agent_id"] = who["agent_id"]
        got = self.api.get(f"/api/{path}?{urllib.parse.urlencode(query)}")
        keep = ("target", "kind", "turn", "side", "at", "marked_at", "source", "text", "reply",
                "brief", "brief_at", "state", "command", "given_at", "left_out_at", "agent_id", "project")
        return {"total": got.get("total", 0),
                "items": [{k: i[k] for k in keep if i.get(k) not in (None, "")} for i in got.get("items") or []]}

    def _call_message(self, _name: str, args: dict) -> Any:
        who = self.identity()
        kind = args.get("kind") or "chat"
        body = {"agent_id": who["agent_id"], **_write_key(args),
                "text": str(args.get("text") or "") if kind == "submit" else _text(args, "text")}
        if args.get("to") or kind in ("chat", "task"):
            body["to"] = _text(args, "to")
        if kind != "chat":
            body |= {"kind": kind, "session_id": who.get("session_id")}
        if args.get("reply_to"):
            body["reply_to"] = args["reply_to"]
        for field in ("delivery", "team_id"):
            if args.get(field) is not None:
                body[field] = args[field]
        try:
            return self._post_intent("/api/messages", body, who)
        except UncertainWrite as exc:
            raise UncertainWrite(f"{exc} Call messages and look for this send in sent.") from None

    def _call_team(self, name: str, args: dict) -> Any:
        who = self.identity()
        if who.get("identity_source") not in ("process", "thread", "conversation") or not who.get("session_id"):
            raise ApiError("AgentOps needs this chat's thread, conversation or tool process.")
        body = {**args, "project": self._target(args, who), "agent_id": who["agent_id"],
                "session_id": who["session_id"]}
        path = f"/api/agentops/{name}"
        return self.api.post(path, body) if name == "team_status" else self._post_intent(path, body, who)

    def _call_messages(self, _name: str, args: dict) -> Any:
        recent = args.get("recent")
        q = f"?recent={recent}" if recent is not None else ""
        return self.api.post(f"/api/messages/inbox{q}", {"agent_id": self.identity()["agent_id"]})

    def _call_chat_mark(self, _name: str, args: dict) -> Any:
        who = self.identity()
        target = self._target(args, who)
        payload: dict[str, Any] = {
            "agent_id": who["agent_id"],
            "project": target,
            **_write_key(args),
        }
        for key in ("mark", "skipped_turns", "link_fragments"):
            if key in args and args[key] is not None:
                payload[key] = args[key]
        aid = urllib.parse.quote(str(who["agent_id"]), safe="")
        reply = self._post_intent(f"{chatstore.CHATS_API_PREFIX}{aid}/memory/mark", payload, who)
        return mcp_memory_context.compact_turns(reply)

    def _observe_memory(self, payload: dict[str, Any]) -> None:
        try:
            who = self.identity()
        except ApiError:
            return
        aid_raw = str(who.get("agent_id") or "").strip()
        proj_raw = str(who.get("project") or "").strip()
        if not aid_raw or not proj_raw:
            return
        aid = urllib.parse.quote(aid_raw, safe="")
        try:
            self.api.post(
                f"{chatstore.CHATS_API_PREFIX}{aid}/memory/observe",
                {"agent_id": aid_raw, "project": proj_raw, **payload},
            )
        except (ApiError, OSError):
            pass

    def _call_chat_memory(self, _name: str, args: dict) -> Any:
        chat_arg = _text(args, "chat").strip()
        read_id_arg = _text(args, "read_id").strip()
        explicit_project = _project_arg(args)
        who: dict[str, Any] | None = None
        if read_id_arg or not chat_arg:
            who = self.identity()
        else:
            try:
                who = self.identity()
            except ApiError:
                who = None
        if chat_arg:
            target_chat = chat_arg
            project = explicit_project
        else:
            assert who is not None
            target_chat = str(who["agent_id"])
            project = explicit_project or self._target(args, who)
        query: dict[str, str] = {}
        if project:
            query["project"] = project
        for key in ("depth", "topic", "fragment"):
            val = _text(args, key).strip()
            if val:
                query[key] = val
        exp = [x.strip() for x in _list(args, "expand") if x.strip()]
        if exp:
            query["expand"] = ",".join(exp)
        if read_id_arg:
            assert who is not None
            query["read_id"] = read_id_arg
            query["caller_chat"] = str(who["agent_id"])
        page = args.get("turn_page", 1)
        if type(page) is not int or not 1 <= page <= 2147483647:
            raise ApiError("turn_page must be a positive 32-bit integer")
        if read_id_arg and not (chat_arg or exp or any(query.get(k) for k in ("depth", "topic", "fragment"))):
            if "turn_page" in args:
                raise ApiError("turn_page cannot page a restore packet")
            payload: dict[str, Any] = {"agent_id": target_chat, "project": project, "read_id": read_id_arg}
            if "cursor" in args:
                payload["cursor"] = args["cursor"]
            return self.api.post(f"{chatstore.CHATS_API_PREFIX}{urllib.parse.quote(target_chat, safe='')}/memory/context", payload)
        if "cursor" in args:
            raise ApiError("cursor requires a restore read_id alone")
        qs = f"?{urllib.parse.urlencode(query)}" if query else ""
        got = self.api.get(f"{chatstore.CHATS_API_PREFIX}{urllib.parse.quote(target_chat, safe='')}/memory{qs}")
        caller_aid = str(who.get("agent_id") or "").strip() if isinstance(who, dict) else ""
        if caller_aid:
            if exp:
                exp_map = got.get("expanded") if isinstance(got, dict) and isinstance(got.get("expanded"), dict) else {}
                exp_addrs = [str(k) for k in exp_map]
                tok_added = sum(
                    max(0, int(v.get("tokens_est") or 0))
                    for v in exp_map.values()
                    if isinstance(v, dict)
                )
                self._observe_memory({
                    "kind": "expand",
                    "read_id": read_id_arg,
                    "target_chat": target_chat,
                    "requested_addrs": exp,
                    "expanded_unique_addrs": exp_addrs,
                    "tokens_added": tok_added,
                })
            elif target_chat != caller_aid:
                self._observe_memory({
                    "kind": "bypass",
                    "event_kind": "raw_chat_memory",
                    "target_ref": target_chat,
                    "read_id": read_id_arg,
                })
        return mcp_memory_context.compact_turns(got, page)

    def _call_memory_context(self, _name: str, args: dict) -> Any:
        who = self.identity()
        target_proj = self._target(args, who)
        payload: dict[str, Any] = {
            "agent_id": who["agent_id"],
            "project": target_proj,
        }
        for key in ("target", "budget", "focus", "explore", "entry_mode"):
            if key in args and args[key] is not None:
                payload[key] = args[key]
        aid = urllib.parse.quote(str(who["agent_id"]), safe="")
        return self.api.post(f"{chatstore.CHATS_API_PREFIX}{aid}/memory/context", payload)

    def _call_carry_brief(self, _name: str, args: dict) -> Any:
        who = self.identity()
        target, _ = _message_ref(args.get("message"))
        return self.api.post("/api/carries/brief", {
            "agent_id": who["agent_id"], "target": target, "text": _text(args, "text")})

    def _call_cores(self, _name: str, args: dict) -> Any:
        code = self._target(args)
        return self.api.get(f"/api/cores?project={urllib.parse.quote(code)}")

    def _call_core_new(self, _name: str, args: dict) -> Any:
        who = self.identity()
        target = self._target(args, who)
        return _with_where(self.api.post("/api/cores", {
            "project": target, "agent_id": who["agent_id"],
            "name": _text(args, "name"), "type": _text(args, "type"),
            "reason": _text(args, "reason"), "text": _text(args, "text"),
            "comment": _text(args, "comment"),
            "anchors": [a for a in _list(args, "anchors") if a.strip()],
            "task_id": _text(args, "task_id"),
        }), target)

    def _call_core_note(self, _name: str, args: dict) -> Any:
        return self.api.post(f"/api/cores/{_id(args)}/notes", {
            "agent_id": self.identity()["agent_id"],
            "text": _text(args, "text"), "comment": _text(args, "comment"),
            "kind": _text(args, "kind", default="note"), "task_id": _text(args, "task_id"),
        })

    def _call_core_attach(self, _name: str, args: dict) -> Any:
        who = self.identity()
        out: dict[str, Any] = {"attached": []}
        if args.get("message") is not None:
            target, author = _message_ref(args["message"])
            if author != who["agent_id"]:
                raise ApiError("core_attach needs a message of this chat")
            out["attached"].append(self.api.post(f"/api/cores/{_id(args)}/links", {
                "agent_id": who["agent_id"], "kind": "message",
                "target": target, "note": _text(args, "note")}))
        if args.get("task_id"):
            out["attached"].append(self.api.post(f"/api/cores/{_id(args)}/links", {
                "agent_id": who["agent_id"], "kind": "task", "target": args["task_id"],
                "note": _text(args, "note")}))
        if not out["attached"]:
            raise ApiError("core_attach needs message, task_id, or both")
        return out

    def _call_task_move(self, _name: str, args: dict) -> Any:
        project = _project_arg(args)
        if not project:
            raise ApiError("task_move needs a destination: task_move {id, project}")
        return self.api.post(f"/api/tasks/{_id(args)}/move",
                             {"agent_id": self.identity()["agent_id"], "to": project})

    def _call_task_commits(self, _name: str, args: dict) -> Any:
        return self.api.post(
            f"/api/tasks/{_id(args)}/commits",
            {"agent_id": self.identity()["agent_id"], "shas": _list(args, "shas")},
        )

    def _call_easy_tasks(self, _name: str, args: dict) -> Any:
        query = urllib.parse.urlencode({"project": self._target(args)})
        return self.api.get(f"/api/tasks/easy?{query}")

    def _call_propose_changes(self, _name: str, args: dict) -> Any:
        stamp = self._approval_identity()
        if "session_id" not in stamp:
            raise ApiError("propose_changes needs the full identity of this captured chat")
        return self.api.post("/api/sudo/proposals", {**stamp, "changes": args.get("changes")})

    def _call_task_due(self, _name: str, args: dict) -> Any:
        stamp = self._approval_identity()
        if "session_id" not in stamp:
            raise ApiError("task_due needs the full identity of this captured chat")
        return self.api.post("/api/tasks/due", {**stamp, "turn": args.get("turn"), "changes": args.get("changes")})

    def _call_task_report(self, _name: str, args: dict) -> Any:
        who = self.identity()
        payload: dict[str, Any] = {
            "agent_id": who["agent_id"],
            "summary": _text(args, "summary"),
            **_write_key(args),
        }
        for opt in ("handover", "leftovers", "questions", "human_attention", "reported_files_n"):
            if opt in args and args[opt] is not None:
                payload[opt] = args[opt]
        return self._post_intent(
            f"/api/tasks/{_id(args)}/report",
            payload,
            who, preserve_legacy=True,
        )

    def _call_task_agent_move(self, _name: str, args: dict) -> Any:
        who = self.identity()
        payload: dict[str, Any] = {"agent_id": who["agent_id"], **_write_key(args)}
        for key in (
            "agent_status", "agent_substage", "reason", "role", "ball",
            "waiting_on", "worktree", "branch", "sha", "next_step", "goal_check", "questions",
        ):
            if key in args and args[key] is not None:
                payload[key] = args[key]
        return self._post_intent(f"/api/tasks/{_id(args)}/agent-move", payload, who)

    def _call_task_takeover(self, _name: str, args: dict) -> Any:
        who = self.identity()
        payload: dict[str, Any] = {"agent_id": who["agent_id"], **_write_key(args)}
        for key in (
            "expected_seq", "expected_owner", "reason", "role",
            "worktree", "branch", "sha", "next_step",
        ):
            if key in args and args[key] is not None:
                payload[key] = args[key]
        return self._post_intent(f"/api/tasks/{_id(args)}/takeover", payload, who)

    def _call_task_assess(self, _name: str, args: dict) -> Any:
        who = self.identity()
        payload: dict[str, Any] = {"agent_id": who["agent_id"], **_write_key(args)}
        for key in ("complexity", "clarity", "user_impact", "human_attention", "comment"):
            if key in args and args[key] is not None:
                payload[key] = args[key]
        return self._post_intent(f"/api/tasks/{_id(args)}/assess", payload, who)

    def _call_task_entry_write(self, _name: str, args: dict) -> Any:
        who = self.identity()
        payload: dict[str, Any] = {"agent_id": who["agent_id"], **_write_key(args)}
        for key in (
            "entry_class", "kind", "stage", "ball", "headline", "body_md",
            "choices", "leftovers", "before_after", "evidence", "supersedes_entry_id",
            "human_attention", "branch", "worktree", "sha", "next_step",
        ):
            if key in args and args[key] is not None:
                payload[key] = args[key]
        return self._post_intent(f"/api/tasks/{_id(args)}/entries", payload, who)

    def _call_control_center_batch(self, _name: str, args: dict) -> Any:
        who = self.identity()
        payload: dict[str, Any] = {"agent_id": who["agent_id"], **_write_key(args)}
        if args.get("project"):
            payload["project"] = self._target(args)
        for key in ("stage", "human_attention", "title", "summary", "intro_md", "sections", "body_md", "task_ids"):
            if key in args and args[key] is not None:
                payload[key] = args[key]
        return self._post_intent("/api/control-center/batches", payload, who)

    def _call_task_update(self, _name: str, args: dict) -> Any:
        body = {k: v for k, v in args.items() if k != "id" and v is not None}
        self._check_vocab("task", body)
        who = self.identity()
        body["actor"] = who["agent_id"]
        path = f"/api/tasks/{_id(args)}/update"
        if body.get("comment"):
            return self._post_intent(path, body, who, legacy_key=True, preserve_legacy=True)
        return self.api.post(path, body)

    def _call_task_thread(self, _name: str, args: dict) -> Any:
        tid = _id(args)
        got = self.api.get(f"/api/tasks/{tid}/thread")
        self._observe_memory({"kind": "bypass", "event_kind": "task_thread_detail", "target_ref": tid})
        return got

    def _call_search(self, _name: str, args: dict) -> Any:
        got = self.api.get(f"/api/search?q={urllib.parse.quote(_text(args, 'q'))}")
        self._observe_memory({"kind": "bypass", "event_kind": "mcp_search", "target_ref": ""})
        return got

    def _call_deck(self, _name: str, args: dict) -> Any:
        days = int(args.get("days") or 0)
        return self.api.get(f"/api/sprints/deck{f'?days={days}' if days else ''}")

    def _call_project(self, _name: str, args: dict) -> Any:
        code = self._target(args)
        return self.api.get(f"/api/project/{urllib.parse.quote(code)}")

    def _call_checkup(self, _name: str, _args: dict) -> Any:
        try:
            who = self.identity()
        except ApiError:
            who = {}
        # How the chat was found goes along: a guess is not this chat.
        q = urllib.parse.urlencode({"cwd": self.cwd, "agent_id": str(who.get("agent_id") or ""),
                                    "identity": str(who.get("identity_source") or "")})
        return self.api.get(f"/api/checkup?{q}")

    def _call_usage_prices_write(self, _name: str, args: dict) -> Any:
        who = self.identity()
        return self.api.post("/api/usage/prices", {
            "agent_id": who["agent_id"], "models": args.get("models", {}),
            "sources": _list(args, "sources"), "note": args.get("note") or ""})

    def _call_usage(self, _name: str, args: dict) -> Any:
        rng = _text(args, "range", default="today")
        if rng not in ("today", "7d", "30d"):
            raise ApiError("range must be today, 7d or 30d")
        # A chat the hook never saw has no block of its own: the summary
        # still answers (for the project asked, else all).
        try:
            who = self.identity()
        except ApiError:
            who = {}
        block = ""
        if who.get("agent_id"):
            try:
                chat = self.api.get(f"/api/usage/chat/{urllib.parse.quote(str(who['agent_id']))}?block=true")
                block = str(chat.get("block") or "")
            except ApiError:
                block = ""
        q = urllib.parse.urlencode({"project": self._target(args, who) or "all",
                                    "range": rng})
        return {"block": block, "summary": self.api.get(f"/api/usage?{q}")}

    # -- resources ---------------------------------------------------------

    def _note(self, name: str, args: dict) -> Any:
        """The notes tools. A picture is read here, on the agent's machine."""

        def picture(path: str, i: str) -> str:
            p = pathlib.Path(path).expanduser()
            if not p.is_file():
                raise ApiError(f"{i}{p} is not a file")
            if p.stat().st_size > 12 * 1024 * 1024:
                raise ApiError(f"{i}{p.name} is over 12MB")
            return base64.b64encode(p.read_bytes()).decode("ascii")

        if name == "notes":
            if _text(args, "id"):
                q = "?answers=true" if args.get("answers") is True else ""
                got = self.api.get(f"/api/notes/{_id(args)}/agent{q}")
                seen = got.pop("seen", None) if isinstance(got, dict) else None
                try:
                    reader = str(self.identity().get("agent_id") or "")
                except ApiError:
                    reader = ""  # a read needs no identity; without one it is no chat's read
                if reader and isinstance(seen, list):
                    # The chat has read what this answer holds: a next version is
                    # refused only over acts of the operator after it (notelib._SEEN).
                    named = _project_arg(args)
                    read = {"agent_id": reader, "seen": seen, **({"project": named} if named else {})}
                    try:
                        self.api.post(f"/api/notes/{_id(args)}/read", read)
                    except ApiError:
                        if named:
                            raise  # a project the chat named and may not use: said, as every tool says it
                        # A note of a project the chat is not in reads all the same;
                        # its read is not kept (the chat could not write a version of it).
                return got
            project = self._target(args)
            q = urllib.parse.urlencode({"project": project, "task": _text(args, "task_id")})
            return self.api.get(f"/api/notes/list?{q}")
        if name == "note_subscribe":
            return self.api.post(f"/api/notes/{_id(args)}/subscribe", {
                "agent_id": self.identity()["agent_id"],
                "off": bool(args.get("off")),
            })
        if name == "note_image":
            return self.api.post(f"/api/notes/{_id(args)}/images", {
                "agent_id": self.identity()["agent_id"], "caption": _text(args, "caption"),
                "data_base64": picture(_text(args, "path", required=True), "")})
        raw = args.get("images") or []
        images = []
        for i, item in enumerate(raw, start=1):
            if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"]:
                raise ApiError(f"image {i}: an object with path (and caption)")
            if item.get("caption") is not None and not isinstance(item.get("caption"), str):
                raise ApiError(f"image {i}: caption is text")
            images.append({"name": item["path"], "caption": item.get("caption") or pathlib.Path(item["path"]).stem,
                           "data_base64": picture(item["path"], f"image {i}: ")})
        base = args.get("base")
        who = self.identity()
        target = self._target(args, who)
        body: dict[str, Any] = {"agent_id": who["agent_id"], "project": target,
                                "text": _text(args, "text", required=True), "kind": _text(args, "kind", required=True), "title": _text(args, "title"),
                                "id": _text(args, "id"), "images": images, **_write_key(args)}
        for key in ("task_id", "entrypoint_id", "replaces"):
            if key in args:
                body[key] = _text(args, key)
        if base is not None:
            body["base"] = base
        result = _with_where(self._post_intent("/api/notes/write", body, who), target)
        result["reply_instruction"] = f"Include note ID {result['id']} in your reply to the operator."
        return result

    def _publish(self, args: dict) -> Any:
        """Write to the Publish card. A file or an
        image given by `path` is read here, on the agent's machine: base64
        through a tool call is tens of thousands of characters."""
        def read(path: Any, label: str, most: int) -> tuple[pathlib.Path, str]:
            if not isinstance(path, str) or not path:
                raise ApiError(f"{label}: path is the file on this machine")
            p = pathlib.Path(path).expanduser()
            if not p.is_file():
                raise ApiError(f"{label}: {p} is not a file")
            if p.stat().st_size > most:
                raise ApiError(f"{label}: {p.name} is over {most // (1024 * 1024)}MB")
            return p, base64.b64encode(p.read_bytes()).decode("ascii")

        def items(key: str) -> list:
            v = args.get(key)
            if v in (None, ""):
                return []
            return v

        images = []
        for i, item in enumerate(items("images"), 1):
            if not isinstance(item, dict):
                raise ApiError(f"image {i}: an object with title and path")
            if item.get("path") and not item.get("data_base64"):
                p, data = read(item["path"], f"image {i}", 12 * 1024 * 1024)
                item = {**item, "data_base64": data, "source": str(p),
                        "ext": str(item.get("ext") or p.suffix.lstrip(".").lower() or "png"),
                        "title": str(item.get("title") or p.stem)}
                item.pop("path", None)
            images.append(item)
        files = []
        for i, item in enumerate(items("files"), 1):
            if isinstance(item, str):
                item = {"path": item}
            if not isinstance(item, dict):
                raise ApiError(f"file {i}: an object with path and title")
            p, data = read(item.get("path"), f"file {i}", 25 * 1024 * 1024)
            files.append({"name": p.name, "source": str(p), "title": str(item.get("title") or p.name),
                          "data_base64": data})
        body: dict[str, Any] = {"agent_id": self.identity()["agent_id"]}
        for key in ("text", "context", "note", "merge"):
            v = args.get(key)
            if v is None:
                continue
            body[key] = v
        base = args.get("base")
        if base is not None:
            body["base"] = base
        for key in ("tasks", "notes", "commits", "links"):
            if items(key):
                body[key] = items(key)
        if images:
            body["images"] = images
        if files:
            body["files"] = files
        return self.api.post(f"/api/publishing/cards/{_id(args)}/write", body)

    def _entrypoint(self, name: str, args: dict) -> Any:
        """The entry point tools. Text arguments are text: a list or an
        object where a sentence is meant is refused here, before a request."""
        who = self.identity()
        if name == "entrypoint_ask":
            return self.api.post("/api/entrypoints/ask",
                                 {"agent_id": who["agent_id"], "id": _text(args, "id", required=True), "name": _text(args, "name")})
        if name == "entrypoint_answer":
            return self.api.post("/api/entrypoints/answer", {
                "agent_id": who["agent_id"], "number": args.get("number"), "name": _text(args, "name"),
                "id": _text(args, "id")})
        if name == "entrypoints":
            if _text(args, "id"):
                return self.api.get(f"/api/entrypoints/{_id(args)}/command")
            project = self._target(args, who)
            got = self.api.get(f"/api/entrypoints/desk?project={urllib.parse.quote(project)}")
            # The desk keeps archived topics for the operator's page (folded);
            # an agent is never offered one (tk_0c913443).
            return {"topics": [{k: t.get(k) for k in ("id", "name", "title", "state", "what", "ways", "stops", "open_tasks")}
                               for t in got.get("topics") or [] if not str(t.get("archived_at") or "").strip()]}
        if name == "entrypoint_offer":
            project = self._target(args, who)
            words = " — ".join(x for x in (_text(args, "name", required=True), _text(args, "why")) if x)
            q = urllib.parse.urlencode({"project": project, "text": words})
            return self.api.get(f"/api/entrypoints/similar?{q}")
        if name == "task_topic":
            return self.api.post(f"/api/tasks/{_id(args)}/topic",
                                 {"agent_id": who["agent_id"], "entrypoint_id": _text(args, "topic")})
        if name == "entrypoint_stop":
            return self.api.post(f"/api/entrypoints/{_id(args)}/stops",
                                 {"agent_id": who["agent_id"], "text": _text(args, "text", required=True), "task_id": _text(args, "task_id")})
        if name == "entrypoint_way":
            way = args.get("way")
            if not isinstance(way, dict):
                raise ApiError("way is an object: {name, kind, url?, path?, command?, folder?, port?, note?}")
            body: dict[str, Any] = {"agent_id": who["agent_id"], "way": way}
            if _text(args, "way_id"):
                body["id"] = _text(args, "way_id")
            return self.api.post(f"/api/entrypoints/{_id(args)}/ways", body)
        # entrypoint_shot: the image is read here, on the agent's machine.
        p = pathlib.Path(_text(args, "path", required=True)).expanduser()
        if not p.is_file():
            raise ApiError(f"{p} is not a file")
        if p.stat().st_size > 12 * 1024 * 1024:
            raise ApiError(f"{p.name} is over 12MB")
        return self.api.post(f"/api/entrypoints/{_id(args)}/shots", {
            "agent_id": who["agent_id"], "way_id": _text(args, "way_id", required=True), "caption": _text(args, "caption") or p.stem,
            "replaces": _text(args, "replaces"), "data_base64": base64.b64encode(p.read_bytes()).decode("ascii")})

    _ENTRY_HANDLERS: ClassVar[dict[str, Callable[[Translator, dict, list[str]], Any]]] = {
        "write_entry": _call_write_entry,
        "update_entry": _call_update_entry,
    }

    _TOOL_HANDLERS: ClassVar[dict[str, Callable[[Translator, str, dict], Any]]] = {
        "interpret": _call_interpret,
        "artifact_write": _call_artifact_write,
        "doc_version": _call_doc_version,
        "skill_draft": _call_skill_draft,
        "tasks": _call_tasks,
        "task_done": _call_task_done,
        "next_tasks": _call_next_tasks,
        "undo_find": _call_undo,
        "undo_propose": _call_undo,
        "undo_apply": _call_undo,
        "undo_restore": _call_undo,
        "architecture_status": _call_architecture_status,
        "architecture_material": _call_architecture_material,
        "architecture_page": _call_architecture_material,
        "map_material": _call_map_material,
        "map_write": _call_map_material,
        "scan_material": _call_scan_material,
        "standup_material": _call_standup_material,
        "standup_postpone": _call_standup_material,
        "task_evidence_ask": lambda self, _name, args: self.api.get(f"/api/tasks/{_id(args)}/evidence/ask"),
        "task_work": lambda self, _name, args: self.api.get(f"/api/tasks/{_id(args)}/work"),
        "task_evidence": _call_task_evidence,
        "publish_write": lambda self, _name, args: self._publish(args),
        "entrypoints": _entrypoint,
        "entrypoint_stop": _entrypoint,
        "entrypoint_way": _entrypoint,
        "entrypoint_shot": _entrypoint,
        "entrypoint_offer": _entrypoint,
        "entrypoint_ask": _entrypoint,
        "entrypoint_answer": _entrypoint,
        "task_topic": _entrypoint,
        "note_write": _note,
        "note_image": _note,
        "note_subscribe": _note,
        "notes": _note,
        "task_story": _call_task_story,
        "pins": _call_pins,
        "message": _call_message,
        **dict.fromkeys(ops_tools.SUMMARIES, _call_team),
        "messages": _call_messages,
        "carry_brief": _call_carry_brief,
        "cores": _call_cores,
        "core_new": _call_core_new,
        "core_note": _call_core_note,
        "core_attach": _call_core_attach,
        "core_off": lambda self, _name, args: self.api.post(f"/api/cores/{_id(args)}/off", {"agent_id": self.identity()["agent_id"]}),
        "task_move": _call_task_move,
        "task_commits": _call_task_commits,
        "easy_tasks": _call_easy_tasks,
        "propose_changes": _call_propose_changes,
        "task_due": _call_task_due,
        "easy_take": lambda self, _name, args: self.api.post(f"/api/tasks/{_id(args)}/easy-take", {"agent_id": self.identity()["agent_id"]}),
        "task_report": _call_task_report,
        "task_agent_move": _call_task_agent_move,
        "task_takeover": _call_task_takeover,
        "task_assess": _call_task_assess,
        "task_thread": _call_task_thread,
        "task_entry_write": _call_task_entry_write,
        "control_center_batch": _call_control_center_batch,
        "task_update": _call_task_update,
        "deck": _call_deck,
        "search": _call_search,
        "project": _call_project,
        "doctor": lambda self, _name, _args: self.api.get("/api/doctor"),
        "checkup": _call_checkup,
        "usage_prices_material": lambda self, _name, _args: self.api.get("/api/usage/prices/material"),
        "usage_prices_write": _call_usage_prices_write,
        "usage": _call_usage,
        "chat_mark": _call_chat_mark,
        "chat_memory": _call_chat_memory,
        "memory_context": _call_memory_context,
    }

    def resource_defs(self) -> list[dict]:
        return [
            {"uri": "sp://contract", "name": "The entry-writing contract",
             "description": "SLIGHTLY-PARALLEL.md — when to write which entry and how the layers are read",
             "mimeType": "text/markdown"},
            {"uri": "sp://schema", "name": "The write schema",
             "description": "Per-lens fields, requirements and vocabularies, from the live server",
             "mimeType": "application/json"},
            {"uri": "sp://rules", "name": "Active rules",
             "description": "The operator's standing corrections for this project",
             "mimeType": "application/json"},
            {"uri": "sp://health", "name": "Server health",
             "description": "Degradation state and load errors", "mimeType": "application/json"},
            {"uri": "sp://team-control", "name": "The team_control guide",
             "description": "Each op with its fields, and how a commit travels", "mimeType": "text/markdown"},
        ]

    def read_resource(self, uri: str) -> tuple[str, str]:
        if uri == "sp://contract":
            path = _REPO_ROOT / "SLIGHTLY-PARALLEL.md"
            return path.read_text(encoding="utf-8"), "text/markdown"
        if uri == "sp://schema":
            return json.dumps(self.schema, indent=2), "application/json"
        if uri == "sp://rules":
            project = self._target({})
            rules = self.api.get(
                f"/api/rules?project={urllib.parse.quote(project)}&status=active")
            return json.dumps(rules, indent=2), "application/json"
        if uri == "sp://team-control":
            return ops_tools.CONTROL_GUIDE, "text/markdown"
        if uri == "sp://health":
            return json.dumps(self.api.get("/api/health"), indent=2), "application/json"
        raise ApiError(f"unknown resource: {uri}")

    # -- prompts -----------------------------------------------------------

    # -- prompts: the contract's commands, as the contract words them -------
    #
    # Built from the `command:` lines of the contract parts, so a command
    # added to the contract is a prompt here with no second list to keep.
    # The text of a prompt is the part itself: one source for the steps.

    PARTS_DIR = _REPO_ROOT / "prompts" / "contract"

    def _commands(self) -> dict[str, tuple[str, str]]:
        """name → (what the command does, the contract part that says how)."""
        out: dict[str, tuple[str, str]] = {}
        for path in sorted(self.PARTS_DIR.glob("*.md")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if not text.startswith("---\n") or "\n---" not in text[4:]:
                continue
            head, body = text[4:].split("\n---", 1)
            if re.search(r"^enabled:\s*false\s*$", head, re.M):
                continue
            for line in re.findall(r"^command:\s*(.+)$", head, re.M):
                tag, _, what = line.partition("|")
                # "#problem solved <id or text>" → problem-solved; "<…>" is an argument.
                name = "-".join(re.sub(r"<[^>]*>", " ", tag).strip().lstrip("#").split())
                if not name or name in out:
                    continue
                out[name] = (
                    what.strip() or tag.strip(),
                    f"The operator typed {tag.strip()}: {what.strip()}\n\nDo what this "
                    f"part of the Slightly Parallel contract says.\n\n{body.strip()}",
                )
        return out

    def prompt_defs(self) -> list[dict]:
        return [{"name": name, "description": what, "arguments": []}
                for name, (what, _) in self._commands().items()]

    def get_prompt(self, name: str) -> dict:
        what, text = self._commands().get(name, (None, None))
        if text is None:
            raise ApiError(f"unknown prompt: {name}")
        return {"description": what, "messages": [
            {"role": "user", "content": {"type": "text", "text": text}}]}


class ProgramTranslator(Translator):
    """The translator a program runs (programs.py): the same module, with
    the program's key (``SP_PROGRAM_KEY_FILE`` or ``SP_PROGRAM_KEY``). It
    sends the key on every request, reads no write contract, and offers
    three tools: ``whoami``, ``messages`` (its mailbox) and ``message`` (an
    answer to a message sent to it). The server holds the same limits
    itself (server.ProgramGate): this list is what the program is shown."""

    def __init__(self, api: Api, cwd: str, key: Callable[[], str]):
        self._key = key
        self._held: tuple[str, dict] | None = None
        super().__init__(api, cwd)

    def _load_schema(self) -> None:
        # No lens, no vocabulary: a program writes no entry.
        self.schema, self.lenses, self.vocab = {}, {}, {}

    def _ask_identity(self) -> dict:
        key = self.api.headers.get(PROGRAM_KEY_HEADER, "")
        if self._held is not None and self._held[0] == key:
            return dict(self._held[1])
        who = self.api.get(f"/api/whoami?cwd={urllib.parse.quote(self.cwd, safe='')}")
        self._held = (key, dict(who))
        return who

    def _tool_definitions(self) -> list[dict]:
        return [
            {"name": "whoami", "description": PROGRAM_TOOLS["whoami"],
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "messages",
             "description": (
                 "This program's mailbox: `unread` first — reading marks them read — then `recent`, the newest "
                 "read ones, and `sent`, its own answers. Each message has id, from_agent, text, sent_at, "
                 "reply_to. Answer one with message {reply_to: its id, text}."),
             "inputSchema": {"type": "object", "properties": {
                 "recent": {"type": "integer", "minimum": 0, "maximum": mcp_args.MESSAGES_RECENT_LIMIT,
                            "description": "how many read and sent messages to show per list (default 10)"}}}},
            {"name": "message",
             "description": (
                 "Answer a message sent to this program. `reply_to` is its msg_…; the answer goes to its "
                 "sender (`to`, when given, must be that sender). A program never writes first: within 7 days "
                 "of the message, at most 10 answers to one message, at most 30 messages a minute."),
             "inputSchema": {"type": "object", "properties": {
                 "reply_to": {"type": "string", "description": "the msg_… this answers"},
                 "text": {"type": "string", "description": "the answer, at most 8000 characters"},
                 "to": {"type": "string", "description": "the sender of reply_to; may be left out"}},
                 "required": ["reply_to", "text"]}},
        ]

    def call(self, name: str, args: dict) -> Any:
        if name not in PROGRAM_TOOLS:
            raise ApiError(f"a program uses only {', '.join(PROGRAM_TOOLS)}; {name} is not one of them")
        self.api.headers[PROGRAM_KEY_HEADER] = self._key()
        if name == "whoami":
            _refuse_all(self._type_problems(name, args)
                        + [f"whoami takes no argument {k}" for k in sorted(args) if args[k] is not None])
            self._held = None  # asked of the server, every time
            return self.identity()
        if name == "message" and args.get("request_id") is not None:
            raise ApiError("a program's message takes reply_to, text and to; no request_id")
        return super().call(name, args)

    def resource_defs(self) -> list[dict]:
        return []

    def read_resource(self, uri: str) -> tuple[str, str]:
        raise ApiError(f"a program reads no resources: {uri}")

    def prompt_defs(self) -> list[dict]:
        return []

    def get_prompt(self, name: str) -> dict:
        raise ApiError(f"a program has no prompts: {name}")


def program_key(env: Any) -> Callable[[], str] | None:
    """How a program's translator gets its key: ``SP_PROGRAM_KEY`` as given,
    else ``SP_PROGRAM_KEY_FILE`` read at each call (a key issued again is
    picked up without a restart). None: not a program."""
    given = str(env.get(PROGRAM_KEY_ENV) or "").strip()
    path = str(env.get(PROGRAM_KEY_FILE_ENV) or "").strip()
    if not given and not path:
        return None

    def read() -> str:
        if given:
            return given
        try:
            text = Path(path).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ApiError(f"cannot read the program key file {path} ({exc.strerror or exc}): "
                           "the operator issues it in Settings › Programs") from None
        if not text:
            raise ApiError(f"the program key file {path} is empty")
        return text

    return read


# ---------------------------------------------------------------------------
# The stdio JSON-RPC loop
# ---------------------------------------------------------------------------


def _result(msg_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle(tr: Translator, msg: dict) -> dict | None:
    """One request → one response (None for notifications)."""
    method = msg.get("method", "")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if msg_id is None:
        return None  # notifications (initialized, cancelled) need no answer

    # Only a tools/call names its Codex thread or Antigravity conversation;
    # nothing carries over to the next request.
    tr.thread = codex_thread(params) if method == "tools/call" else ""
    tr.ag_conversation = antigravity_conversation(params) if method == "tools/call" else ""

    if method == "initialize":
        info = params.get("clientInfo") if isinstance(params, dict) else None
        tr.client = str(info.get("name") or "") if isinstance(info, dict) else ""
        client_version = str(params.get("protocolVersion") or PROTOCOL_VERSION)
        return _result(msg_id, {
            # Echo the client's version when it is one we can serve; the
            # surface used here is stable across 2024-11 → 2025-06.
            "protocolVersion": client_version,
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": SERVER_INFO,
        })
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        try:
            return _result(msg_id, {"tools": tr.tool_defs()})
        except ApiError as exc:
            return _error(msg_id, -32000, str(exc))
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments")
        if args is None:
            args = {}
        try:
            if not isinstance(args, dict):
                _refuse_all(_shape_problems("arguments", args, {"type": "object"}))
            out = tr._by_name(tr.call(name, args))
            return _result(msg_id, {"content": [
                {"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1)}
            ], "isError": False})
        except ApiError as exc:
            return _result(msg_id, {"content": [
                {"type": "text", "text": str(exc)}
            ], "isError": True})
        except (TypeError, ValueError, AttributeError, KeyError) as exc:
            # An argument of the wrong shape (a number for a text, a text for a
            # list) is the tool's answer, not a protocol error that ends the call.
            return _result(msg_id, {"content": [
                {"type": "text", "text": f"{name}: an argument has the wrong shape ({exc}); see the tool's schema"}
            ], "isError": True})
    if method == "resources/list":
        return _result(msg_id, {"resources": tr.resource_defs()})
    if method == "resources/read":
        uri = str(params.get("uri") or "")
        try:
            text, mime = tr.read_resource(uri)
            return _result(msg_id, {"contents": [
                {"uri": uri, "mimeType": mime, "text": text}]})
        except (ApiError, OSError) as exc:
            return _error(msg_id, -32002, str(exc))
    if method == "prompts/list":
        return _result(msg_id, {"prompts": tr.prompt_defs()})
    if method == "prompts/get":
        try:
            return _result(msg_id, tr.get_prompt(str(params.get("name") or "")))
        except ApiError as exc:
            return _error(msg_id, -32602, str(exc))
    return _error(msg_id, -32601, f"method not found: {method}")


def _utf8_pipes() -> None:
    """JSON-RPC over stdio is UTF-8. Python's default for a pipe is the
    locale's encoding (cp1252 on many Windows machines), where a Cyrillic
    title raised and ended the server."""
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    _utf8_pipes()
    base = os.environ.get("SP_API", loopback_url())
    api = Api(base)
    # A server that is not up yet is no error here: the first call waits for it.
    key = program_key(os.environ)
    tr = ProgramTranslator(api, os.getcwd(), key) if key is not None else Translator(api, os.getcwd())
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue  # a batch or a bare value: not a request this server answers
        try:
            reply = handle(tr, msg)
        except Exception as exc:  # noqa: BLE001 — the loop must survive anything
            reply = _error(msg.get("id"), -32603, f"internal: {exc}")
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
