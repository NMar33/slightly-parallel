#!/usr/bin/env python3
"""Slightly Parallel capture core — the one writer of chat turns.

Tool adapters (Claude Code hooks, the OpenCode plugin, the Codex notify
script) all funnel through here. A turn is captured in one of two shapes:

- two-phase: ``open_turn`` when the user's message arrives (verbatim),
  ``complete_turn`` when the assistant's final answer is known;
- one-shot:  ``full_turn`` for tools that only report at end of turn.

Writes per turn: a multiline entry in the agent's ``chat.md`` (the ground
truth the dashboard derives sessions from) and a refreshed ``meta.json``.
Also computes the operator signals (standup due, decision hint, contract
refresh) from ``settings.json`` at the data root; adapters that can inject
context surface them to the model.

Standard library only — must run anywhere Python 3.11+ exists.
"""

from __future__ import annotations

import csv
import functools
import hashlib
import json
import os
import re
import secrets
import tempfile
import sys
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

# The tools send and read UTF-8 (JSON on stdin and stdout). Windows would
# use its own code page here: a Cyrillic prompt was stored garbled and the
# "·" in a notice broke the reader. Every hook imports this module first.
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        pass


def timed_hook(main, tool: str):
    """Run a hook; then tell the server which chats it wrote (signal_changed_chats)."""
    try:
        return _timed_hook(main, tool)
    finally:
        signal_changed_chats()


def _timed_hook(main, tool: str):
    """Write a small private spool record only while the server's opt-in marker is set."""
    root = Path(__file__).resolve().parents[2]
    configured = os.environ.get("SP_LOG_DIR")
    if configured:
        directory = Path(configured).expanduser()
    elif os.environ.get("SP_SANDBOX") == "1":
        directory = root / ".sp" / "sandbox"
    else:
        old = root / ".merkhet"
        directory = old if old.is_dir() and not (root / ".sp").exists() else root / ".sp"
    ultra = directory / "ultralog"
    if not (ultra / "enabled").is_file():
        return main()
    import subprocess

    events: list[dict] = []
    start = time.perf_counter()
    run = subprocess.run

    def observe(kind: str, **fields) -> None:
        events.append({"ts": time.time(), "kind": kind, "tool": tool, **fields})

    def run_measured(args, *pos, **kw):
        called = time.perf_counter()
        executable = Path(args[0]).name if isinstance(args, (list, tuple)) and args else "(shell)"
        status = None
        try:
            result = run(args, *pos, **kw)
            status = result.returncode
            return result
        finally:
            observe("subprocess", executable=executable, status=status, phase="exit",
                    ms=round((time.perf_counter() - called) * 1000, 3))

    subprocess.run = run_measured
    vars(shared)["hook_telemetry"] = observe
    raised = True
    try:
        result = main()
        raised = False
        return result
    finally:
        subprocess.run = run
        vars(shared)["hook_telemetry"] = None
        observe("hook", exit_exception=raised, ms=round((time.perf_counter() - start) * 1000, 3))
        spool = ultra / "hook-spool"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=spool, delete=False) as out:
                temporary = Path(out.name)
                json.dump(events, out)
                out.flush()
                os.fsync(out.fileno())
            shared.replace_file(temporary, temporary.with_suffix(".json"))
        except OSError as exc:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            print(f"[slightly-parallel] ultra-log hook timing could not be written: {exc}", file=sys.stderr)


_LOST_TEXT_MAX = 16_000


def lost_text(*parts: str) -> str:
    """A prompt and its answer for the log of failures, none pushed out by the other."""
    said = [part for part in parts if part.strip()]
    return "\n\n".join(part[:_LOST_TEXT_MAX // len(said) - 2] for part in said)


def _plain(value: Any) -> Any:
    """What JSON has no form for, in the form its reader takes. Not ``str`` of
    anything else: the reader would take that text for the value itself."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(type(value).__name__)


def _spool_text(head: dict, payload: dict) -> tuple[str, dict[str, Exception]]:
    """The JSON of a deferred turn event, whatever its payload holds, and what
    had to be left out: one bad value must not cost the turn's text."""
    kept: dict[str, Any] = {}
    left_out: dict[str, Exception] = {}
    for key, value in payload.items():
        try:
            kept[key] = json.loads(json.dumps(value, default=_plain, allow_nan=False))
        except Exception as exc:  # noqa: BLE001 — any value, any failure
            # Its kind only: the text of the failure may hold the value, or fail itself.
            left_out[key] = TypeError(f"{type(exc).__name__} in {type(value).__name__}")
    return json.dumps({**head, "payload": kept}, ensure_ascii=False), left_out


def _spooled_times(values: Any) -> list[datetime] | None:
    """The activity times of a deferred event, as the hook had them. None: it
    had none, and they are read from the transcript."""
    if not isinstance(values, list):
        return None
    try:
        return [datetime.fromisoformat(value) for value in values]
    except (TypeError, ValueError):
        return None


def record_failure(data_root: str | Path, project: str, agent: str, tool: str, error: str, *,
                   gap: bool = False, text: str = "") -> None:
    """Keep a hook's failure where the dashboard reads it (backend
    capturewatch.py): <data root>/.capture/errors.jsonl, one line each, the
    older half dropped past 256 KB. Never raises: this runs because
    something already went wrong."""
    try:
        path = Path(data_root) / ".capture" / "errors.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "project": project,
               "agent_id": agent, "tool": tool, "error": error[:500]}
        if text:
            row["text"] = text[:_LOST_TEXT_MAX]     # the prompt or the answer, which may be in no chat
        if gap:
            row["kind"] = "capture_gap"
            # The chat meta lock serializes retries. A diagnostic may
            # already be durable if the process died before replacing meta.
            for line in reversed(shared.tail_lines(path, 256 * 1024)):
                try:
                    old = json.loads(line)
                except ValueError:
                    continue
                if isinstance(old, dict) and all(old.get(k) == v for k, v in row.items() if k != "at"):
                    return
        with open(path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            if gap:
                fh.flush()
                os.fsync(fh.fileno())
        if path.stat().st_size > 256 * 1024:
            # At the newline only: an error text may hold U+2028 unescaped.
            lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").split("\n") if ln]
            # By size, not by number: the text of a lost turn is as long as a hundred short lines.
            kept, size = [], 0
            for line in reversed(lines):
                size += len(line.encode("utf-8")) + 1
                if kept and size > 128 * 1024:
                    break
                kept.append(line)
            path.write_text("\n".join(reversed(kept)) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


@functools.lru_cache(maxsize=None)
def _backend_module(name: str):
    """A standard-library-only module of the backend, loaded by path: the
    hook cannot import the backend package, and one copy of a rule is
    better than two (hookshared.py, turntimes.py)."""
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "backend" / "backend" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"sp_{name}", path)
    assert spec is not None and spec.loader is not None, path
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise
    return mod


# What the hooks and the server both need: who is speaking, the skills in a
# transcript, the end of a growing file (backend/backend/hookshared.py).
shared = _backend_module("hookshared")
shared.mark_locks("hook")       # a server that waits for a lock of ours can say so
# Messages between agents (tk_c1caab80): the ledger the server writes too.
msgs = _backend_module("msgledger")
pings = _backend_module("pingstate")
# os.replace, patient on Windows, where a file open elsewhere refuses a moment.
_replace = shared.replace_file
# Where a chat's folder lives (backend/backend/chatstore.py). If it does not
# load, the turn is still written, to the folder _fallback_folder names, and
# the failure is reported once per hook run (TurnCapture); nothing is written
# here, at import.
_CHATSTORE_ERROR: str | None = None
try:
    chatstore = _backend_module("chatstore")
except Exception as _exc:  # noqa: BLE001 — capture never stops for it
    chatstore = None
    _CHATSTORE_ERROR = f"{type(_exc).__name__}: {_exc}"
try:
    chatmarkup = _backend_module("chatmarkup_core")
except Exception:  # noqa: BLE001 — capture never stops for it
    chatmarkup = None
try:
    lineage_mod = shared.load_beside("memory_lineage")
except Exception:  # noqa: BLE001 — capture never stops for it
    lineage_mod = None
try:
    spquotes = _backend_module("spquotes")
except Exception:  # noqa: BLE001 — capture never stops for it
    spquotes = None


def _fallback_folder(root: Path, project: str, agent: str) -> Path:
    """The chat's folder when chatstore cannot be loaded: the same path
    chatstore.folder builds (tests/test_hook_parity.py holds them equal)."""
    return root / "projects" / project / "chats" / agent


META_LOCK = "meta.json.lock"
META_LOCK_TIMEOUT_S = shared.HOOK_PROMPT_LOCK_TIMEOUT_S
STOP_LOCK_TIMEOUT_S = shared.HOOK_STOP_LOCK_TIMEOUT_S
CHAT_TAIL_BYTES = 8192
COMPACT_TAIL_BYTES = 512 * 1024
COMPACT_HISTORY = 10
DONE_LOOKUP_TIMEOUT_S = 2
_SPOOL_KEY_LIMIT = 64

MEMORY_RESTORE_FILENAME = "pending_restore.json"
MEMORY_RESTORE_LOCK_STEM = "restore"
# Measured per client-visible field. Antigravity passed 15k, its actual ceiling is unknown.
HOOK_OUTPUT_LIMITS = {"claude-code": 10_000, "codex": 10_000, "opencode": None, "antigravity": 15_000}
HOOK_OUTPUT_RESERVE = 128


def _output_size(tool: str, text: str) -> int:
    if tool == "codex":
        return len(text.encode("utf-8"))
    if tool in ("antigravity", "opencode"):
        return len(text)
    return len(text.replace("\n", os.linesep).encode("utf-16-le")) // 2


def _output_budget(tool: str) -> int | None:
    limit = HOOK_OUTPUT_LIMITS.get(tool, HOOK_OUTPUT_LIMITS["claude-code"])
    if limit is None:
        return None
    newline = 0 if tool in ("codex", "antigravity") else len(os.linesep)
    return limit - HOOK_OUTPUT_RESERVE - newline


def hook_output_fits(tool: str, text: str) -> bool:
    budget = _output_budget(tool)
    return budget is None or _output_size(tool, text) <= budget


MEMORY_START_NOTICE = "[SP Memory] chat memory is ON for this chat.\n"
MEMORY_RESTORE_HTTP_TIMEOUT_S = 5.0
MEMORY_ACK_HTTP_TIMEOUT_S = 3.0
MEMORY_RESTORE_LEASE_TTL_S = 45
MEMORY_LINK_REFRESH_S = 60
# Keep these knobs available for capture's bounded-read probes during an upgrade.
if hasattr(shared, "claude_fork_parent"):
    AUTO_FORK_PREFIX_BYTES = shared.AUTO_FORK_PREFIX_BYTES
    AUTO_FORK_COPY_BYTES = shared.AUTO_FORK_COPY_BYTES
    AUTO_FORK_COPY_ROWS = shared.AUTO_FORK_COPY_ROWS
    AUTO_FORK_MAX_PHYSICAL_LINES = shared.AUTO_FORK_MAX_PHYSICAL_LINES
MEMORY_RESTORE_FAILED_NOTICE = (
    "[slightly-parallel] memory-restore-failed — контекст был сжат, но сервер SP недоступен "
    "(или вернул ошибку), память чата НЕ загружена. Сообщи оператору, дождись подъёма сервера "
    "и не вноси правок вслепую."
)
_INHERIT_TAG_RE = re.compile(r"(?<![\w#])#(inherit-off|inherit)(?![\w-])", re.IGNORECASE)
_CLOSING_WRAPPER_RE = re.compile(
    r"</(?:pasted_content(?:[ \t]+[a-z_][\w.-]*=(?:\"[^\"<>]*\"|'[^'<>]*'))*[ \t]*|USER_REQUEST)>[ \t]*", re.IGNORECASE,
)
_INHERIT_CHAT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
MAX_INHERIT_TURN_DIGITS = 128
MAX_MASKED_TAG_SCAN = 128
_INHERIT_FIRST_TOKEN = re.compile(r"\S+")
_INHERIT_NEXT_HASH = re.compile(r"(?<=[ \t])#{1,3}(?=\w)")
_INHERIT_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
_INHERIT_ID_SIGNAL_RE = re.compile(r"[-_:0-9]")
_RAW_CHAT_MD_RE = re.compile(r"""(?:^|[\s"'`=:(])(?:[^\s"'`]*[/\\])?chats[/\\]([^/\\\s"'`]+)[/\\]chat\.md\b""")

# Single table of placeholder replies when an open turn is closed without Stop
# (hook overtaken or server recovery after a missed Stop).
OPEN_TURN_REASONS: dict[str, str] = {
    "overtaken": "(no reply yet when the next message was typed)",
    "stop_missed": "(no reply recorded before the chat became idle)",
}


RestoreStateError = shared.RestoreStateError


_RESTORE_CORRUPT = "[slightly-parallel] memory-restore-failed — unreadable pending_restore.json. Memory not transferred."


def _report_restore_error(fn):
    @functools.wraps(fn)
    def guarded(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except (RestoreStateError, OSError):
            return _RESTORE_CORRUPT
    return guarded


def _with_meta_lock(fn):
    """Read-modify-write of meta.json under the sidecar lock the backend takes
    too (routers/core.py rename, agents_extra group). Without it a rename
    landing mid-turn reverts pending_turn and the reply is dropped."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        if fn.__name__ in ("open_turn", "note_origin"):
            self._ensure_folder()
        with self._meta_lock():
            return fn(self, *args, **kwargs)
    return wrapper

# Defaults mirror backend/backend/app_settings.py (this file cannot import
# the backend package).
_SETTING_DEFAULTS = {
    "contract_refresh_turns": 25,   # 0 disables
    "standup_enabled": True,
    "decision_hint_enabled": True,
    "files_due_enabled": True,
    "architecture_due_enabled": True,
    # Show each reply's tokens after it (recording is always on); a chat's
    # #usage-on / #usage-off outranks it (meta.json usage_show).
    "usage_show": False,
}
# The settings of the ``usage`` section the hook reads (app_settings.py too):
# warnings under a reply when a chat costs much of the 5-hour limit; a chat's
# #usage-warnings-on / #usage-warnings-off outranks it (meta.json usage_warn).
_USAGE_SETTING_DEFAULTS = {
    "warnings": True,
}

# What a turn's Agent line says when the tool never handed us the reply.
REPLY_MISSING = "(reply not in transcript)"

_DECISION_RE = re.compile(
    r"\b(decided to|decide to|chose\b|chosen\b|opting for|opted for|"
    r"went with|settled on|we will use|let's use)\b",
    re.IGNORECASE,
)

# Messages the server keeps by their tag (backend/backend/keeplib.py). The
# hook names the id the moment the message arrives, so the agent can write
# its interpretation in the same turn. ``#problem solved <id>`` is a command.
_KEEP_TAG_RE = re.compile(
    r"(?<![\w#])#(vision|rule|problem|entrypoint|skill|artifact|publish)(?:\([^)\n]{1,80}\))?(?![\w-])(?!\s+solved\b)",
    re.IGNORECASE,
)
_ANY_TAG_RE = re.compile(
    r"(?<![\w#])#(?:prompt|vision|rule|problem|entrypoint|skill|artifact|publish)(?:\([^)\n]{1,80}\))?(?![\w-])",
    re.IGNORECASE,
)
# ``#evidence`` is a command, not a kept message: nothing is stored for it.
# The notice names the task so the agent does not have to guess — the one in
# the message, else the last one named in this chat.
_EVIDENCE_RE = re.compile(r"(?<![\w#])#evidences?(?![\w-])", re.IGNORECASE)
# Every command of the contract gets a notice, so the agent never has to
# recognise a tag by itself. One shape for all of them:
# ``[slightly-parallel] #<command> — <lower case, what to do>``; a notice with no
# command of its own (the identity line, the refresh) names itself instead. The kept tags and #evidence have their own
# notices above; these are the rest: command → (skill, where to start).
# tests/test_hook_parity.py holds this table equal to the contract's
# `command:` lines.
_COMMANDS: dict[str, tuple[str, str]] = {
    "scan": ("make-a-scan", "MCP tool scan_material"),
    "page": ("keep-the-architecture-page", "MCP tool architecture_material"),
    "map": ("map-the-program", "asking the operator, then MCP tool map_material"),
    "architecture": ("update-the-architecture", "MCP tool architecture_status"),
    "task": ("write-a-task", "MCP tool write_entry, lens task, status agent"),
    # The task the chat starts on: the server puts it in doing, in the lane
    # the message names or #now's own (backend/routers/tasks_extra.py). Its
    # text is the operator's message, kept by the server: the agent titles it.
    "now": ("write-a-task", "MCP tool write_entry, lens task: title, tags and status doing, no description: "
            "the server keeps this message as the task's text. Write it first, before the work. "
            "A finding of yours is status agent, with a description"),
    # #now-<column>: the message filed into that column, not started.
    **{f"now-{c}": ("write-a-task", f"MCP tool write_entry, lens task: title, tags and status {s}, no description: "
                    "the server keeps this message as the task's text. File it and go on: it is not "
                    "started in this chat. A finding of yours is status agent, with a description")
       for c, s in (("todo", "todo"), ("to-do", "todo"), ("next", "todo"), ("backlog", "todo"),
                    ("todo-p1", "todo"), ("todo-1", "todo"), ("to-do-p1", "todo"), ("to-do-1", "todo"),
                    ("todo-p2", "todo"), ("todo-2", "todo"), ("to-do-p2", "todo"), ("to-do-2", "todo"),
                    ("todo-p3", "todo"), ("todo-3", "todo"), ("to-do-p3", "todo"), ("to-do-3", "todo"),
                    ("review", "review"), ("parked", "parked"), ("done", "done"))},
    **{f"p{n}": ("", "nothing to write: the server sets the task's queue priority") for n in ("1", "2", "3")},
    "now-doing": ("write-a-task", "MCP tool write_entry, lens task: title, tags and status doing, no description: "
                  "the server keeps this message as the task's text. Write it first, before the work. "
                  "A finding of yours is status agent, with a description"),
    "decision": ("log-a-decision", "MCP tool write_entry, lens decision, with a weight"),
    "standup": ("daily-standup", "MCP tool standup_material"),
    "prompt": ("", "nothing to write: the server keeps the message in the prompt library"),
    "help": ("sp-help", "answering with its list, as it is"),
    # The operator's verdict: the server moves the task (backend donelib.py).
    "done": ("finish-a-task", "MCP tool task_control {op: \"after_done\"}"),
    "sudo": ("", "read the server’s approval result"),
    "due": ("", "set the scheduling fields asked for by the operator"),
    # The operator's think mark: the server sets it and refuses an agent's
    # moves on the task (backend thinklib.py); format_signals says which tasks.
    "think": ("", "nothing to write: the server marks the task the operator thinks through himself"),
    "think-off": ("", "nothing to write: the server removes the operator's think mark"),
    "easy": ("take-easy-work", "task_read {ready: true}"),
    "easy-off": ("", "ask the operator which task to clear, in one line"),
    "problem solved": ("", "MCP tool update_entry, lens problem, changes {status: \"resolved\"}"),
    # Archiving entries made by mistake: the operator asks, chooses by number
    # and confirms; the server checks both in the chat (backend undolib.py).
    "undo": ("undo-a-mistake", "MCP tool undo_find"),
    "undo-yes": ("undo-a-mistake", "MCP tool undo_apply"),
    # Is it working: the server's checks for this chat and folder (backend checkup.py).
    "sp": ("sp-checkup", "MCP tool checkup; report in the skill's shape, change nothing without a yes"),
    # Cores: the program's core elements the operator keeps in view (backend corelib.py).
    "core-new": ("keep-a-core", "MCP tool core_new with a short name, a type and the files you know; "
                 "the server saves this message as the first note"),
    "core-note": ("keep-a-core", "MCP tool cores, choose the matching core, then core_note with this message as text "
                  "and your one-line comment; if two match, ask the operator to choose by number first"),
    "core": ("keep-a-core", "MCP tool core_attach {id, message, task_id?}: attach <agent_id>#<turn> and this chat's task to the matching "
             "core; if two match, ask the operator to choose by number first"),
    "core-off": ("keep-a-core", "MCP tool cores, choose the matching core, ask the operator to confirm its number, "
                 "then core_off"),
    # The operator silenced the message: every other tag in it is text (hookshared.command_text).
    "mute": ("", "nothing to do: #mute turned every other command in this message off; its tags are plain text"),
    # Usage: the hook answers these itself (TurnCapture.usage_answer); on
    # Claude Code a message of only these never reaches the model.
    **{k: ("", "nothing to do: the hook answered") for k in (
        "usage", "usage-on", "usage-off", "usage-warnings-on", "usage-warnings-off")},
    "ping": ("", "nothing to write: the hook updates keep-alive for the named agent"),
    # The API prices the Usage page counts dollars with: a helper reads the providers' pages.
    "usage-price": ("update-usage-prices", "say in one line which pages you are going to, then a helper agent (Claude "
                    "Code: on opus; with no helpers, you) calls MCP tool usage_prices_material, then usage_prices_write"),
    # A star: the server marks it from the chat log (backend marklib.py).
    **{k: ("", "nothing to write: the server stars it") for k in (
        "important", "important-agent", "important-task", "important-message")},
    # Marks on this message, kept by the server from the chat log (backend pinlib.py).
    "pin": ("", "nothing to write: the server pins this message for the operator to come back to; "
            "MCP tool pins reads the pins when you are told to go back to one"),
    "fork-later": ("", "nothing to write: the server lists this message as work to fork to another agent later; "
                   "go on with the message as usual"),
    "carry": ("", "nothing to write: when chat memory is off, the server gives this message and your reply to it back "
              "to you whole after a context compaction; when chat memory is on, it raises the message's memory weight across compactions"),
    # The brief is the agent's: the notice of the briefs owed names the message (format_signals).
    "carry-brief": ("", "MCP tool carry_brief {message, text}: now, a short brief of this message with the "
                    "context needed to understand it; after a compaction the brief is given back instead of the message"),
    "memory": ("", "chat memory is now ON for this chat"),
    "memory-off": ("", "chat memory is now OFF for this chat"),
    "inherit": ("", "nothing to write: the hook links the named parent chat(s) in lineage.json"),
    "inherit-off": ("", "nothing to write: the hook removes inherited parent link(s) from lineage.json"),
    # Teams, roles and permissions: settled on the server (backend/agentops/team_tags.py).
    **{k: ("", "nothing to do: the server answered") for k in shared.TEAM_COMMANDS},
}
# Built from the table, so a command is added in one place. Longest first,
# so `#important-task` is not read as `#important`; a space in a command
# ("problem solved") matches any run of spaces.
_COMMAND_RE = re.compile(
    r"(?<![\w#])#("
    + "|".join(re.escape(k).replace(r"\ ", r"\s+") for k in sorted(_COMMANDS, key=len, reverse=True))
    + r")(?![\w-])",
    re.IGNORECASE,
)

# The server's pattern for a task id (backend/backend/sessions.py), tasks only;
# tests/test_hook_parity.py holds the two equal.
_TASK_ID_RE = re.compile(r"\b(tk_[a-z0-9][a-z0-9_-]{2,40})(?:\.\d{1,3})?\b")
# ``#task {ui} …`` and ``#now {ui} …`` name the board lane in braces. The
# server's pattern (backend/backend/sessions.py TASK_CMD_RE); the parity
# test holds the two equal.
_TASK_CMD_RE = re.compile(r"(?<![\w#])#(task|now(?:-(?:to-?do(?:-(?:p?[123]))?|next|backlog|doing|review|parked|done))?)(?![\w-])(?:[ \t]*\{([^}\n]{1,80})\})?", re.IGNORECASE)


#: The commands the hook answers itself (format_signals, usage_answer).
_USAGE_COMMANDS = ("usage", "usage-on", "usage-off", "usage-warnings-on", "usage-warnings-off")


def _apply_usage(meta: dict, commands: list[str]) -> None:
    """#usage-on / #usage-off show the line after each reply or not;
    #usage-warnings-on / #usage-warnings-off the warnings (meta.json)."""
    for c in commands:
        if c in ("usage-on", "usage-off"):
            meta["usage_show"] = c == "usage-on"
        elif c in ("usage-warnings-on", "usage-warnings-off"):
            meta["usage_warn"] = c == "usage-warnings-on"


def usage_only(text: str, *, quote_spans: tuple[tuple[int, int], ...] = ()) -> list[str]:
    """The usage commands of a message that holds nothing else (no other
    command, no other text): Claude Code's hook answers it without the
    model. Empty when the message says anything more."""
    said = shared.command_text(text or "", quote_spans=quote_spans)
    found = [" ".join(m.group(1).lower().split()) for m in _COMMAND_RE.finditer(said)]
    if not found or any(c not in _USAGE_COMMANDS for c in found):
        return []
    if _COMMAND_RE.sub("", said).strip():
        return []
    return list(dict.fromkeys(found))


def server_url() -> str:
    """Where the operator's own pages are: the port the server takes
    (backend/backend/config.py reads SP_PORT, 8123 by default)."""
    address = _backend_module("server_address")
    port = (os.environ.get("SP_PORT") or "").strip()
    return address.loopback_url(port if port.isdigit() else address.DEFAULT_PORT)


def _round_half_down(n: int, unit: int, decimals: int) -> tuple[int, int]:
    """n / unit to ``decimals`` places as (whole, tenths), half rounded down."""
    scale = 10 ** decimals
    q, rem = divmod(n * scale, unit)
    if rem * 2 > unit:
        q += 1
    return divmod(q, scale) if decimals else (q, 0)


def format_tokens(n: int) -> str:
    """A token count as the Usage page writes it: 512 · 2.4k · 108k · 4.1M ·
    41M; a value that would round up into the next step is cut instead
    (999 950 is 999k). The backend's usagelib.format_tokens is the rule;
    this copy answers when that module cannot be loaded."""
    n = max(0, int(n or 0))
    if n < 1000:
        return str(n)
    for unit, decimals, cap, suffix in ((1000, 1, 10, "k"), (1000, 0, 1000, "k"),
                                        (1_000_000, 1, 10, "M"), (1_000_000, 0, None, "M")):
        if cap is not None and n >= cap * unit:
            continue
        whole, tenth = _round_half_down(n, unit, decimals)
        if cap is not None and whole >= cap:
            # Down at the boundary: the shown value never reaches the next step.
            whole, tenth = divmod(n * 10 ** decimals // unit, 10) if decimals else (n // unit, 0)
        return f"{whole}.{tenth}{suffix}" if decimals and tenth else f"{whole}{suffix}"
    return f"{n // 1_000_000}M"  # pragma: no cover — the last step has no cap


def _usagelib():
    """The backend's usagelib (zone of the server), loaded by path; None when
    it is not there or does not load."""
    try:
        return _backend_module("usagelib")
    except Exception:  # noqa: BLE001 — a missing module is an answer
        return None


_FOLD = None


def _membership_fold():
    """backend/backend/membership_fold.py, loaded once per run (standard
    library only, parity-tested)."""
    global _FOLD
    if _FOLD is None:
        _FOLD = _backend_module("membership_fold")
    return _FOLD


def _projects_on_disk(data_root: Path) -> set[str]:
    try:
        return {p.name for p in (data_root / "projects").iterdir() if p.is_dir() and not p.name.startswith(".")}
    except OSError:
        return set()


def _origins(data_root: Path, project: str, agent: str) -> tuple[str, ...]:
    """The projects this chat's folders are filed under, as the server reads
    them (memberships.chats_on_disk): a chat resumed in a second project has
    two. This hook's own project when chatstore did not load."""
    if chatstore is None:
        return (project,)
    got: list[str] = []
    for _p, folder in chatstore.folders_of(data_root, agent, has="meta.json"):
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        got.append(chatstore.project_of(folder, meta if isinstance(meta, dict) else {}))
    return tuple(dict.fromkeys(got)) or (project,)


def agent_projects(data_root: Path, project: str, agent: str) -> tuple[list[str], str, dict[str, str], set[str]]:
    """(members, home, aliases, codes) of this chat, from the membership
    ledger and the alias file — the server's fold (membership_fold), over
    the same origins. A missing file is no rows; one that cannot be read
    raises."""
    return fold_agent(data_root, project, agent)[:4]  # type: ignore[return-value]


def fold_agent(data_root: Path, project: str, agent: str) -> tuple[list[str], str, dict[str, str], set[str], int]:
    """agent_projects' answer and the task level, from one read and one fold."""
    mf = _membership_fold()
    codes = _projects_on_disk(data_root)
    rows, cut = mf.read(mf.path(data_root))
    m = mf.fold([r for r in rows if r.get("agent_id") == agent], codes,
                {agent: _origins(data_root, project, agent)}, cut)
    alias_rows, _cut = mf.read(mf.aliases_path(data_root))
    return (m.members(agent) or [project], m.home(agent) or project, mf.aliases(alias_rows, codes), codes,
            m.level(agent))


def ledger_stats(data_root: Path) -> list | str | None:
    """One stat of the membership ledger: what ``membership_seen`` in
    meta.json compares (a missing file is None). The alias file is not
    stat'ed each turn: aliases matter to the braces only, and a task
    command reads it anyway."""
    try:
        st = os.stat(_membership_fold().path(data_root))
    except FileNotFoundError:
        return None
    except OSError:
        return "unstat"
    return [st.st_size, st.st_mtime_ns, st.st_ino]


_LEGACY_WHERE_TOLD_LIMIT = 100


def _task_append_offset(previous: object, current: os.stat_result) -> int | None:
    """The saved boundary of a ledger that appears to have grown by appending.

    Product edits replace the file atomically. An external in-place truncate
    and regrow can look like an append in the legacy stat and re-announce old ids.
    """
    if not isinstance(previous, list) or len(previous) != 3:
        return None
    size, modified, inode = previous
    if (type(size) is int and type(modified) is int and current.st_ino != 0
            and inode == current.st_ino and 0 < size < current.st_size
            and modified <= current.st_mtime_ns):
        return size
    return None


# More turns in a row than this, each editing code, and no task: the chat is told once (tk_… named nowhere).
CODE_TURNS_WITHOUT_TASK = 8
_PROSE_FILES = (".md", ".txt", ".rst", ".csv", ".log")


def _code_without_task(data_root: Path, folder: Path, agent: str, meta: dict, turn: int) -> bool:
    """Whether this chat has edited code for more than CODE_TURNS_WITHOUT_TASK turns in a row with no task in
    sight. Said once for each such stretch. The files are read only when the chat's own log says so."""
    told = meta.get("no_task_told")
    if turn <= CODE_TURNS_WITHOUT_TASK or isinstance(told, int) and turn - told <= CODE_TURNS_WITHOUT_TASK:
        return False
    began = turn        # The first turn of the stretch: read from the end, up to the turn that edited nothing.
    for raw in reversed(shared.tail_lines(folder / "work.jsonl", 16 * 1024)):
        try:
            stamp = json.loads(raw)
        except ValueError:
            continue
        at = stamp.get("turn") if isinstance(stamp, dict) else None
        if not isinstance(at, int) or at >= began:
            continue
        if at < began - 1:
            break
        if any(isinstance(path, str) and not path.lower().endswith(_PROSE_FILES) for path in stamp.get("touched") or []):
            began = at
    if turn - began <= CODE_TURNS_WITHOUT_TASK:
        return False
    if isinstance(told, int) and told >= began:
        return False
    looked = meta.get("no_task_looked")
    if isinstance(looked, int) and looked >= began and turn - looked < 2 * CODE_TURNS_WITHOUT_TASK:
        return False        # A task was in sight a few turns ago. The ledgers are not read on every prompt.
    meta["no_task_looked"] = turn
    for line in reversed(shared.tail_lines(folder / "chat.md")):
        if _TASK_ID_RE.search(line):
            return False
        if line.startswith(f"## Turn {began} "):
            break       # A task of an earlier stretch says nothing about this one.
    status = {}
    for row in _read_csv(data_root / "tasks.csv"):
        if row.get("agent_id") == agent and row.get("status") == "doing":
            return False    # Its #now card.
        status[row.get("id")] = str(row.get("status") or "")
    held: dict = {}
    for row in _read_csv(data_root / "task_participants.csv"):
        if row.get("agent_id") == agent:
            held[row.get("task_id"), row.get("slot")] = row.get("active") == "yes"
    if any(active and not status.get(task, "done").startswith("done") for (task, _slot), active in held.items()):
        return False
    meta["no_task_told"] = turn
    return True


def _tasks_made(data_root: Path, agent: str, meta: dict) -> list[dict[str, str]]:
    """Announce each task this chat makes once, with its project and lane."""
    path = data_root / "tasks.csv"
    try:
        st = path.stat()
    except FileNotFoundError:
        meta.setdefault("where_told", [])    # no tasks yet: the first look is done
        return []
    except OSError:
        return []
    sig = [st.st_size, st.st_mtime_ns, st.st_ino]
    first = "where_told" not in meta
    told = meta.get("where_told") or []
    # The old hook discarded ids and could rotate them out in any order.
    # For a capped chat, baseline old rows while preserving any complete
    # records appended after the last observation of the same ledger.
    legacy = not meta.get("where_told_complete") and len(told) == _LEGACY_WHERE_TOLD_LIMIT
    if not legacy and meta.get("tasks_seen") == sig:
        return []

    seen = dict.fromkeys(task_id for task_id in told if isinstance(task_id, str))
    new = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as fh:
            append_at = _task_append_offset(meta.get("tasks_seen"), os.fstat(fh.fileno())) if legacy else None
            def complete_lines():
                # readline keeps tell available at each CSV record boundary.
                for line in iter(fh.readline, ""):
                    if not line.endswith(("\n", "\r")):
                        raise csv.Error("task ledger has an unterminated line")
                    yield line

            rows = csv.DictReader(complete_lines(), strict=True)
            pending = not legacy
            if append_at is not None:
                pending = rows.fieldnames is not None and fh.tell() == append_at
            malformed_tail = False
            for row in rows:
                # A later valid row turns a short write into a broken record
                # in the middle. Only a broken last row can still be finished.
                malformed_tail = None in row or None in row.values()
                task_id = row.get("id")
                if not malformed_tail and row.get("agent_id") == agent and task_id and task_id not in seen:
                    seen[task_id] = None
                    if pending:
                        new.append(row)
                if append_at is not None and not pending:
                    pending = fh.tell() == append_at
            if malformed_tail:
                return []
    except (OSError, csv.Error, UnicodeError):
        return []

    meta["tasks_seen"] = sig
    meta["where_told"] = list(seen)
    meta["where_told_complete"] = True
    if first:
        return []
    return [{"id": r["id"], "project": r.get("project") or "", "lane": (r.get("lane") or "").strip()} for r in new]


def _board_lanes(data_root: Path, project: str) -> dict[str, str]:
    return shared.board_lanes(_read_csv(data_root / "tasks.csv"), project,
                              shared.saved_board_lanes(data_root, project))


def task_where(data_root: Path, project: str, agent: str, user_text: str,
               projects: tuple[list[str], str, dict[str, str], set[str]] | None = None,
               kind: str = "",
               quote_spans: tuple[tuple[int, int], ...] = ()) -> dict | None:
    """Where the operator's #task / #now goes, read from its braces by the
    server's rule (hookshared.resolve_braces): ``{"project", "lane",
    "refusal", "ask"}``, the project the home when none is named; None without a
    command. ``projects``: agent_projects' answer, when the caller has it."""
    text = shared.command_text(user_text or "", quote_spans=quote_spans)
    hit = shared.pick_task_hit(list(_TASK_CMD_RE.finditer(text)), kind)
    if hit is None:
        return None
    members, home, aliases, codes = projects or agent_projects(data_root, project, agent)
    groups = shared.task_braces(text[hit.end(1):])
    got = shared.resolve_braces(groups, agent=agent, home=home, members=members, codes=sorted(codes),
                                aliases=aliases, lanes_of=lambda code: _board_lanes(data_root, code))
    if not got["refusal"] and not got["project"]:
        got["project"] = home
    return got


def _task_title(data_root: Path, task_id: str) -> str:
    """The task's title from the ledger; '' when it cannot be read."""
    try:
        with open(data_root / "tasks.csv", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("id") == task_id:
                    return str(row.get("title") or "").strip()
    except (OSError, csv.Error):
        pass
    return ""


# kind → (id prefix, API route); mirrors backend/backend/entities.py.
_KEEP_ROUTES = {
    "vision": ("vs_", "visions"),
    "rule": ("rl_", "rules"),
    "problem": ("pb_", "problems"),
    "entrypoint": ("ep_", "entrypoints"),
    "skill": ("sk_", "skills"),
    "artifact": ("ar_", "artifacts"),
    "publish": ("pu_", "publish"),
}


def keep_id(kind: str, project: str, agent_id: str, turn: int) -> str:
    """The same hash as backend keeplib.keep_id — a test holds them equal."""
    seed = f"{kind}|{project}|{agent_id}|{turn}"
    return _KEEP_ROUTES[kind][0] + hashlib.sha256(seed.encode()).hexdigest()[:8]


# The evidence request the board staples under a task's text. The server
# strips it before deciding whether a tagged message says anything
# (backend/backend/sessions.py:_BOILERPLATE_RE); the hook must agree, or it
# hands out an id the server never adopts.
_BOILERPLATE_RE = re.compile(
    r"^Evidence required — collect it as you work.*", re.MULTILINE | re.DOTALL
)


def _kept(text: str, project: str, agent_id: str, turn: int) -> list[dict]:
    """The kept entries a message makes; none when the tag is all it says."""
    kinds: list[str] = []
    for m in _KEEP_TAG_RE.finditer(text or ""):
        kind = m.group(1).lower()
        if kind not in kinds:
            kinds.append(kind)
    body = _BOILERPLATE_RE.sub("", _ANY_TAG_RE.sub("", text or ""))
    # #entrypoint alone is a command too: the agent proposes the topic's
    # name and the operator chooses (backend sessions._keeps_of agrees).
    if not body.strip():
        kinds = [k for k in kinds if k == "entrypoint"]
    if not kinds:
        return []
    return [
        {"kind": k, "id": keep_id(k, project, agent_id, turn), "route": _KEEP_ROUTES[k][1]}
        for k in kinds
    ]


# `#publish pu_… more`: the card the message goes to (publishlib.APPEND_RE).
_PUBLISH_APPEND_RE = re.compile(r"(?<![\w#])#publish\s+(pu_[0-9a-f]{8})\b", re.IGNORECASE)
# A second #publish in the same chat within this long of a card of the
# chat: the notice names the card, to append to unless it is another story.
PUBLISH_NEAR_S = 3600


def _publish_card(k: dict, said: str, meta: dict, data_root: Path, project: str) -> dict:
    """A #publish notice's card: the one named after the tag (a card of
    this project: the message is appended to it), else the new one, with
    the chat's card of the last hour when there is one. Records the new
    card in meta (``publish_recent``)."""
    m = _PUBLISH_APPEND_RE.search(said or "")
    if m:
        named = m.group(1).lower()
        if any(r.get("id") == named and r.get("project") == project for r in _read_csv(data_root / "publish.csv")):
            return {**k, "append_to": named}
    now = shared.now_epoch()
    recent = [r for r in meta.get("publish_recent") or []
              if isinstance(r, dict) and isinstance(r.get("t"), (int, float)) and now - r["t"] < PUBLISH_NEAR_S
              and r.get("id") != k["id"]]
    out = dict(k)
    if recent:
        out["near"] = {"id": recent[-1]["id"], "minutes": max(1, round((now - recent[-1]["t"]) / 60))}
    meta["publish_recent"] = (recent + [{"id": k["id"], "t": round(now, 3)}])[-5:]
    return out


def now_iso() -> str:
    # SP_NOW fixes the clock for tests (hookshared.now_dt).
    return shared.now_dt().strftime("%Y-%m-%dT%H:%M:%S")


def describe_stop(payload_keys: list[str], found_text: bool) -> dict:
    return {"at": shared.now_dt().isoformat(timespec="microseconds"),
            "keys": list(payload_keys), "found_text": bool(found_text)}


# One escape for the chat format, shared with the server's import (hookshared.py).
escape_content = shared.escape_content


def _load_settings(data_root: Path) -> dict:
    values = dict(_SETTING_DEFAULTS)
    try:
        document = json.loads(
            (data_root / "settings.json").read_text(encoding="utf-8-sig")
        )
        stored = document.get("agent", {})
        agents = document.get("agents")
        if isinstance(agents, dict) and agents.get("multi_agent_development") is True:
            values["team_enabled"] = True
    except (OSError, json.JSONDecodeError, AttributeError):
        return values
    for key, default in _SETTING_DEFAULTS.items():
        v = stored.get(key, default)
        if isinstance(default, bool):
            values[key] = bool(v) if isinstance(v, bool) else default
        else:
            values[key] = (
                v
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0
                else default
            )
    return values


def _usage_setting(data_root: Path, key: str):
    """A setting of the ``usage`` section (``_USAGE_SETTING_DEFAULTS``)."""
    default = _USAGE_SETTING_DEFAULTS[key]
    try:
        stored = json.loads((data_root / "settings.json").read_text(encoding="utf-8-sig")).get("usage", {})
        v = stored.get(key, default)
    except (OSError, json.JSONDecodeError, AttributeError):
        return default
    return v if isinstance(v, type(default)) else default


def bind_first_turn_spawn(
    meta: dict,
    user_text: str,
    session_ref: str,
    *,
    team_enabled: bool,
    spawn_sid: str | None = None,
) -> bool:
    """Bind ``_spawn_origin`` on turn 1 when ``user_text`` matches the terminal's launch prompt."""
    if not team_enabled or "_spawn_origin" in meta:
        return False
    before = meta.get("_spawn_origin")
    try:
        sid = shared.spawn_terminal(meta, user_text) if spawn_sid is None else spawn_sid
        shared.bind_spawn(meta, user_text, session_ref, sid)
    except Exception:  # noqa: BLE001 — optional launch evidence must not interrupt capture
        return False
    return meta.get("_spawn_origin") != before


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        _replace(tmp, str(path))
        shared.sync_directory(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


#: A compaction this soon after carried messages were given back is the one they answered.
_CARRY_GRACE_S = 60.0
_CODEX_STOP_PAIR_S = 120.0


def _codex_turn_pair(user: str, answer: str) -> str:
    """The two adapters hand us the same exchange on older Codex builds."""
    text = json.dumps([user.rstrip(), answer.strip()], ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _remember_codex_turn(meta: dict, turn_id: str) -> None:
    ids = meta.get("codex_turn_ids") or []
    if turn_id not in ids:
        meta["codex_turn_ids"] = [*ids, turn_id][-shared.TURN_HISTORY:]


def _pending_codex_answer(meta: dict, transcript: str, *, completed: bool) -> tuple[str, str]:
    """Match a native final answer to the exact pending prompt, even across steering."""
    thread = meta.get("pending_session_ref")
    history = meta.get("turns") or []
    if not thread or not history or history[-1][0] != meta.get("pending_turn"):
        return "", ""
    # History rounds to milliseconds. A rollout truncated to milliseconds can
    # show the very same instant one millisecond earlier.
    earliest_ms = round(history[-1][1] * 1000) - 1
    run = answer = ""
    try:
        with open(transcript, "rb") as stream:
            previous = meta.get("pending_codex_pos") or {}
            if previous.get("path") == transcript:
                stream.seek(previous["pos"])
            for line in stream:
                if b'"event_msg"' not in line:
                    continue
                row = json.loads(line)
                if row.get("type") != "event_msg":
                    continue
                event = row["payload"]
                kind = event.get("type")
                if kind in ("task_started", "turn_aborted"):
                    run = answer = ""
                elif kind == "task_complete":
                    if completed and answer and run == event.get("turn_id"):
                        return run, answer
                elif kind == "item_completed":
                    item = event["item"]
                    if item.get("type") == "UserMessage":
                        run = answer = ""
                        content = item.get("content") or []
                        if (event.get("thread_id") == thread and len(content) == 1
                                and content[0].get("text", "").rstrip() == meta.get("pending_user_text")
                                and round((shared.epoch_of(row.get("timestamp")) or 0) * 1000) >= earliest_ms):
                            run = event.get("turn_id") or ""
                    elif (item.get("type") == "AgentMessage" and item.get("phase") == "final_answer"
                          and event.get("thread_id") == thread and run == event.get("turn_id")):
                        answer = "".join(part.get("text", "") for part in item.get("content", [])).strip()
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return "", ""
    return (run, answer) if answer and not completed else ("", "")


def _recent_codex_stops(meta: dict, now: float) -> list[dict]:
    return [stop for stop in (meta.get("codex_stop_pairs") or [])
            if isinstance(stop, dict) and isinstance(stop.get("at"), (int, float))
            and 0 <= now - stop["at"] <= _CODEX_STOP_PAIR_S]


def _limits():
    """The backend's limits.py (caps the server enforces), loaded by path."""
    return _backend_module("limits")


def _briefs_owed(data_root: Path, agent: str, turn: int, tagged: bool) -> list[str]:
    """The messages of this chat marked #carry-brief whose brief is not
    written: this turn's when it carries the tag, then the ones in marks.csv."""
    try:
        owed = shared.briefs_owed(data_root, agent)
    except Exception:  # noqa: BLE001 — a notice never costs the turn
        owed = []
    here = shared.mark_target(agent, turn)
    if tagged and here not in owed and here not in shared.briefs_of(data_root, agent):
        owed.insert(0, here)
    return owed


def _titles_owed(data_root: Path, agent: str, meta: dict) -> list[dict[str, str]]:
    """The tasks made from this chat's messages (the terminal's message menu)
    whose title waits for this agent and that it was not told of yet; each
    is marked told in ``meta`` (titles_told), so the notice comes once."""
    try:
        waits = shared.title_waits(data_root, agent)
    except Exception:  # noqa: BLE001 — a notice never costs the turn
        return []
    told = [t for t in meta.get("titles_told") or [] if isinstance(t, str)]
    owed = [w for w in waits if str(w.get("task_id") or "") not in told]
    if owed:
        meta["titles_told"] = (told + [str(w["task_id"]) for w in owed])[-50:]
    return owed


def where_notice(where: dict) -> str:
    """«→ writing-tracker · lane ui», or the braces' refusal."""
    if where.get("refusal"):
        return (f"Refused: {where['refusal']}. No card is made for it: tell the operator in one line, "
                "and do not write the task another way.")
    # The same words as the server's refusal (mcp_args.send_project, tk_0b8a32d2).
    told = (f"→ {where.get('project')}" + (f" · lane {where['lane']}" if where.get("lane") else "")
            + " (the braces set the project and the lane; "
            + _backend_module("mcp_args").send_project(str(where.get("project") or "")) + ").")
    if lane := where.get("promote_lane"):
        told += f" Writing the card moves lane „{lane}“ from agents to the board."
    if choice := where.get("lane_choice"):
        told += " Write it now, with no lane."
        if question := where.get("project_ask"):
            told += f" Once it is filed, first ask the operator in one line: {question} Then tell the operator: "
        else:
            told += " Once it is filed, tell the operator: "
        told += shared.lane_choice_notice(choice)
    elif where.get("ask"):
        # A lane the braces leave unclear: the card is written now, in the
        # default lane, and the operator is asked after (tk_970d6b2d).
        told += (" The lane is unclear, so the card goes to the default lane: write it now, with no lane, "
                 f"then ask the operator in one line: {where['ask']}")
    return told


class TurnCapture:
    """Capture state for one agent in one project."""

    def __init__(self, data_root: str | Path, project: str, agent_name: str, *,
                 lock_timeout_s: float | None = None, ledger_timeout_s: float | None = None):
        self.data_root = Path(data_root).expanduser()
        self._lock_timeout_s = float(STOP_LOCK_TIMEOUT_S if lock_timeout_s is None else lock_timeout_s)
        self._ledger_timeout_s = float(
            (msgs.HOOK_CLAIM_TIMEOUT_S if self._lock_timeout_s <= 0.5 else msgs.MESSAGE_LEDGER_LOCK_TIMEOUT_S)
            if ledger_timeout_s is None else ledger_timeout_s
        )
        self.project = project
        self.agent_name = agent_name
        if chatstore is not None:
            self.folder = chatstore.folder(self.data_root, project, agent_name)
        else:
            self.folder = _fallback_folder(self.data_root, project, agent_name)
            record_failure(self.data_root, project, agent_name, "capture",
                           f"chatstore not loaded, the turn goes to the fallback folder: {_CHATSTORE_ERROR}")
        self.chat_path = self.folder / "chat.md"
        self.meta_path = self.folder / "meta.json"
        _TOUCHED[self.folder] = (self.data_root, project, agent_name)
        # Set by record_usage: the usage of the last call was not kept (the
        # caller then keeps its read positions, so the next one reads again).
        self.usage_failed = False
        self._last_closed_markup: tuple[int, str, str, bool, bool, bool] | None = None
        self._drained = 0
        self._replaying: Path | None = None     # the spooled event drain_spool is at
        self._replaying_kind = ""               # and its kind, "" while it is not read
        self._after_aside = False               # a prompt before it was set aside, or what may be one
        self._meta_busy = False
        self._told_helper = False               # note_origin knows it, meta.json does not yet
        self._last_restore_mode: str = ""
        self._guide_pending = False
        self._carry_ack: tuple[list[dict], dict] | None = None
        self._empty_carry_recorded = False
        self._pending_origin: dict | None = None
        #: Characters this hook may give of waiting messages beside their notice. Only a hook whose output the
        #: agent reads sets it (claude-code-capture.py).
        self.message_room = 0

    def role_context(self, session_id: str) -> str:
        """Read the current assignment for this event's project and chat."""
        # This hook runs with system Python. The role reader and its
        # dependencies use only the standard library.
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
        try:
            from backend.agent_roles import current_role
            role = current_role(self.data_root, self.agent_name, self.project, session_id)
        finally:
            sys.path.pop(0)
        if not role or not session_id or self._load_meta().get("session_ref") != session_id:
            return ""
        return "\n".join([
            f"[slightly-parallel] Ваша роль — {role['name']}. {role['purpose']}",
            *([f"Ваше место — {role['slot']}, команда {role['team']}."] if role.get("slot") else []),
            *role["duties"], *role["boundaries"], role["contacts"], role["engine"],
            role["origin"], role["start"], *role["rules"],
        ])

    def _membership_turn(self, meta: dict, commands: list[str]) -> str | None:
        """Note nt_258a7ed7 §5: one stat of the ledger per turn against
        ``membership_seen``; the fold only on a task command or a change. The
        stat is taken before the read and kept as seen: a write that lands
        between them changes the next turn's stat, which reads again and
        tells it (taken after, it was saved as seen and never told). On a
        change, the operator summary for this turn's notice. A missing file is the normal state; one that
        cannot be read writes one failure line and reads as home only."""
        self._folded: tuple | None = None
        stats = ledger_stats(self.data_root)
        first = "membership_seen" not in meta     # a missing ledger is seen as None
        changed = not first and stats != meta.get("membership_seen")
        task_cmd = any(c in ("task", "done") or c.startswith("now") for c in commands)
        if first:
            meta["membership_seen"] = stats
        if not changed and not task_cmd:
            return None
        try:
            members, home, aliases, codes, level = fold_agent(self.data_root, self.project, self.agent_name)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            record_failure(self.data_root, self.project, self.agent_name, "capture",
                           f"membership ledger unreadable, this chat reads as home only: {type(exc).__name__}: {exc}")
            members, home, aliases, codes = [self.project], self.project, {}, _projects_on_disk(self.data_root)
            level = _membership_fold().DEFAULT_LEVEL
        # The braces of this turn's command read this fold, not a second one.
        self._folded = (members, home, aliases, codes)
        meta["membership_seen"] = stats
        if not changed:
            return None
        return _membership_fold().summary_text(self.agent_name, home, members, self.project, level)

    def _task_where(self, said: str) -> dict | None:
        """Where each tag of the message goes, by its own braces: ``{"now":
        …, "task": …}`` (a tag the message lacks: None)."""
        try:
            projects = getattr(self, "_folded", None) or agent_projects(self.data_root, self.project, self.agent_name)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            # The ledger cannot be read: the braces read against the home only.
            record_failure(self.data_root, self.project, self.agent_name, "capture",
                           f"membership ledger unreadable, task braces read against the home only: "
                           f"{type(exc).__name__}: {exc}")
            projects = ([self.project], self.project, {}, _projects_on_disk(self.data_root))
        return {kind: task_where(self.data_root, self.project, self.agent_name, said, projects, kind)
                for kind in ("now", "task")}

    def _lost(self, what: str, exc: BaseException) -> None:
        """A part of the turn not kept: the turn goes on, and the failure
        lands where the dashboard reads hook errors."""
        try:
            said = str(exc)
        except Exception:  # noqa: BLE001 — its text is made by what failed
            said = "no text"
        record_failure(self.data_root, self.project, self.agent_name, "capture",
                       f"{what}: {type(exc).__name__}: {said}")

    # -- meta ---------------------------------------------------------------

    def _ensure_folder(self) -> None:
        missing = []
        folder = self.folder
        while not folder.exists():
            missing.append(folder)
            folder = folder.parent
        self.folder.mkdir(parents=True, exist_ok=True)
        for folder in reversed(missing):
            shared.sync_directory(folder.parent)

    def _lock_timeout(self) -> float:
        return max(0.0, self._lock_timeout_s)

    def _turn_wait(self) -> float:
        """The wait for the chat's file and for the turn's end. Once the file
        was busy for a whole wait the later ones are short: a hook has many
        steps, and the user waits for it."""
        wait_s = self._lock_timeout()
        return min(wait_s, shared.HOOK_PROMPT_LOCK_TIMEOUT_S) if self._meta_busy else wait_s

    @contextmanager
    def _meta_lock(self, timeout_s: float | None = None):
        if not self.folder.is_dir():
            yield
            return
        wait_s = self._turn_wait() if timeout_s is None else min(timeout_s, self._turn_wait())
        with shared.locked(self.meta_path, wait_s) as held:
            if not held:
                self._meta_busy = self._meta_busy or timeout_s is None
                raise TimeoutError("capture could not lock meta.json")
            yield

    def beside(self, what: str, step, *args, **kwargs):
        """A step beside the turn itself. A busy chat file costs that step
        (None), named in the log, and never the turn."""
        try:
            return step(*args, **kwargs)
        except TimeoutError as exc:
            self._lost(what, exc)
            return None

    @contextmanager
    def _turn_end_lock(self):
        """The lock of a turn's end, outside that of meta.json; yields whether it is held."""
        with shared.locked(self.folder / "capture-stamps", self._turn_wait()) as held:
            self._meta_busy = self._meta_busy or not held
            yield held

    def _load_meta(self) -> dict:
        try:
            meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                meta = {}
        except (OSError, json.JSONDecodeError):
            meta = {}
        meta.setdefault("agent_id", self.agent_name)
        meta.setdefault("agent_name", self.agent_name)
        meta.setdefault("project", self.project)
        meta.setdefault("created_date", _yymm_dd(datetime.now()))
        meta.setdefault("message_count", 0)
        meta.setdefault("l1_headline", "")
        meta.setdefault("schema_version", 2)
        meta.setdefault("capture", "hooks")
        return meta

    # -- chat.md ------------------------------------------------------------

    def _chat_size(self) -> int:
        try:
            return self.chat_path.stat().st_size
        except FileNotFoundError:
            return 0

    def _gap(self, meta: dict, turn: int, part: str, reason: str) -> None:
        message = f"Turn {turn}: {part} unconfirmed ({reason})."
        warnings = meta.setdefault("capture_warnings", [])
        if message not in warnings:
            warnings.append(message)
            record_failure(self.data_root, self.project, self.agent_name, "capture", message, gap=True)

    def _check_stamps(self, meta: dict) -> None:
        expected = meta.get("capture_stamps")
        if not expected:
            return
        # A concurrent Stop still owns these measurements. The next prompt
        # can check them without holding meta while waiting for git.
        with shared.locked(self.folder / "capture-stamps", 0) as held:
            if not held:
                return
            missing: dict[int, list[str]] = {}
            for name, fields in (("turns", ("start", "end", "source")),
                                 ("work", ("at", "head", "touched", "commits"))):
                turns = {row["turn"] for row in expected if name in row["logs"]}
                if not turns:
                    continue
                for line in reversed(shared.tail_lines(self.folder / f"{name}.jsonl")):
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and all(key in row for key in fields):
                        turns.discard(row.get("turn"))
                    if not turns:
                        break
                for turn in sorted(turns):
                    missing.setdefault(turn, []).append(name + ".jsonl")
            for turn, journals in missing.items():
                self._gap(meta, turn, ", ".join(journals), "Stop ended before journal confirmation")
            del meta["capture_stamps"]

    def _recover_interrupted_prompt(self, meta: dict, user_text: str) -> None:
        """Reserve the number of a different prompt written before its meta checkpoint."""
        boundary = meta.get("chat_bytes")
        if boundary is None or (size := self._chat_size()) <= boundary:
            return
        if meta.get("usage_deferred"):
            return
        turn = int(meta.get("message_count") or 0) + 1
        with self.chat_path.open("rb") as stream:
            stream.seek(boundary)
            header, marker, body = stream.read(CHAT_TAIL_BYTES).partition(b"\n**User**: ")
            if not marker or f"\n## Turn {turn} · ".encode() not in header:
                return
            # A hook can be killed after landing a terminal message. Compare
            # its stored wrapper only when the ledger confirms the sender.
            marker_match = msgs.MARKER_RE.match(user_text)
            try:
                row = msgs.find(self.data_root, marker_match[2]) if marker_match else None
            except Exception as exc:  # noqa: BLE001 — keep the prompt even if the message store is unavailable
                self._lost("message marker not read during capture recovery", exc)
                row = None
            if marker_match and row and row["from_agent"] == marker_match[1]:
                if body.startswith(msgs.WRAP_OPEN.encode()):
                    wrap = msgs.wrap if row["to_agent"] == self.agent_name else msgs.wrap_stray
                    user_text = wrap(row, user_text)
                elif (row["to_agent"] == self.agent_name and row["landed_turn"] == str(turn)
                      and (wake := msgs.notice_prefix(user_text.lstrip())) and user_text.lstrip()[len(wake):].strip()):
                    user_text = user_text.lstrip()[len(wake):].lstrip()
            expected = (escape_content(user_text.rstrip()) + "\n").replace("\n", os.linesep).encode()
            compared = 0
            while expected.startswith(body, compared):
                compared += len(body)
                body = stream.read(CHAT_TAIL_BYTES)
                if not body:
                    return  # The exact/prefix replay check owns this case.
        self._gap(meta, turn, "chat.md", "different prompt arrived before the metadata checkpoint")
        meta.update(chat_bytes=size, message_count=turn)
        meta.pop("pending_turn", None)
        _atomic_write_json(self.meta_path, meta)

    def _append(self, meta: dict, turn: int, text: str, *, following: bool = False) -> str | None:
        """Under the meta lock, finish only an exact replay at the committed boundary."""
        size = self._chat_size()
        offset = max(0, size - CHAT_TAIL_BYTES)
        tail = b""
        if size and "chat_bytes" in meta:
            with open(self.chat_path, "rb") as fh:
                fh.seek(offset)
                tail = fh.read(CHAT_TAIL_BYTES)
        newline = os.linesep.encode()
        heading = f"## Turn {turn} · ".encode()
        prompt = text.startswith("\n## Turn ")
        header_stamp = re.match(r"\n## Turn \d+ · ([0-9:T-]{19})", text)
        stamp = header_stamp[1] if header_stamp else now_iso()
        boundary = meta.get("chat_bytes")
        if boundary is None:
            # The first write after upgrading an existing chat uses its
            # ordinary append, then checkpoints the resulting byte count.
            boundary = size
        extra = size - boundary
        existing = tail[boundary - offset:] if offset <= boundary <= size else b""
        header = f"# Chat log — {self.agent_name}\n*Started {stamp}. Verbatim captured turns.*\n\n---\n"
        payload = ((header if boundary == 0 else "") + text).replace("\n", os.linesep).encode("utf-8")
        if existing and header_stamp:
            # Only server-generated fields before the first User marker
            # vary across a retry; all user and agent bytes must match.
            old_header = existing.partition(b"**User**:")[0]
            new_header = payload.partition(b"**User**:")[0]
            timestamp = rb"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)"
            turn_field = rb"\n" + re.escape(heading) + timestamp
            for pattern in (rb"^# Chat log [^\n]+\n\*Started " + timestamp, turn_field,
                            rb"\n<!-- " + re.escape(shared.EASY_ORDER_MARKER.encode()) + rb"=(\d+) -->"):
                old, new = re.search(pattern, old_header), re.search(pattern, new_header)
                if old and new:
                    new_header = new_header[:new.start(1)] + old[1] + new_header[new.end(1):]
                    if pattern == turn_field:
                        stamp = old[1].decode()
            payload = new_header + payload[len(payload.partition(b"**User**:")[0]):]
        if following and existing.startswith(payload):
            # More than one exchange can precede the same meta replacement.
            # Advance only past this one; the next call checks its own bytes.
            with open(self.chat_path, "ab") as fh:
                os.fsync(fh.fileno())
            meta["chat_bytes"] = boundary + len(payload)
            return stamp
        incomplete_heading = existing and prompt and newline + heading not in existing
        if incomplete_heading or extra < 0 or extra > len(tail) or not payload.startswith(existing):
            self._gap(meta, turn, "chat.md", "file length or replay differs at the last confirmed byte")
            # Preserve disputed bytes in place. A fresh heading separates
            # the next question; an uncertain answer cannot safely be added.
            meta["chat_bytes"] = size
            if text.startswith("\n## Turn "):
                meta["pending_chat_gap"] = True
            return None
        with open(self.chat_path, "ab") as fh:
            if len(existing) < len(payload):
                fh.write(payload[len(existing):])
            fh.flush()
            os.fsync(fh.fileno())
            meta["chat_bytes"] = fh.tell()
        return stamp

    def _detect_quote_spans(self, text: str, *, turn: int, meta: dict) -> tuple[list, bool]:
        """Detect policy-independent SP quote spans in ``text`` (fail-open, <= 30 ms)."""
        if spquotes is None or not text or "#" not in text:
            return [], False
        try:
            last_task = str(meta.get("last_task") or "").strip()
            tids = (last_task,) if last_task else ()
            det = spquotes.detect_sp_quotes_result(
                text,
                data_root=self.data_root,
                project=self.project,
                agent=self.agent_name,
                current_turn=turn,
                task_ids=tids,
                require_hash=True,
            )
            return list(det.spans), bool(det.whole_agent)
        except Exception as exc:  # noqa: BLE001 — fail open, never break capture
            self._lost("SP quote detection failed", exc)
            return [], False

    def _find_quote_spans(self, text: str, *, turn: int, meta: dict) -> list:
        """Detect command-silencing SP quote spans in ``text`` (fail-open, <= 30 ms)."""
        detected, whole_agent = self._detect_quote_spans(text, turn=turn, meta=meta)
        if spquotes is None or not detected:
            return []
        return spquotes.silenced_quote_spans(text, detected, whole_agent=whole_agent)

    def _record_quote_spans(
        self,
        *,
        turn: int,
        text: str,
        spans: list,
        whole_agent: bool = False,
    ) -> None:
        if spquotes is None or not spans:
            return
        try:
            spquotes.append_quote_spans(
                self.folder,
                turn=turn,
                text=text,
                spans=spans,
                whole_agent=whole_agent,
                append_fn=lambda p, line: shared.append_locked(p, line, timeout_s=self._lock_timeout()),
            )
        except Exception as exc:  # noqa: BLE001 — capture never stops for it
            self._lost("quote spans not recorded", exc)

    def _record_quote_index(self, *, turn: int, role: str, offset: int, length: int, text: str) -> None:
        if spquotes is None or length <= 0 or not text:
            return
        try:
            def _append_cache(target: Path, line: str) -> None:
                # Derived acceleration index (rebuildable from chat.md): hold the
                # sidecar lock (honored by chatmove.LOCKED_FILES) without adding
                # a redundant fsync to the UserPromptSubmit hot path.
                with shared.locked(target, timeout_s=self._lock_timeout()) as held:
                    if not held:
                        return
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with open(target, "ab") as fh:
                        fh.write(line.encode("utf-8"))

            spquotes.append_index_entry(
                self.folder,
                turn=turn,
                role=role,
                offset=offset,
                length=length,
                text=text,
                append_fn=_append_cache,
            )
        except Exception as exc:  # noqa: BLE001 — capture never stops for it
            self._lost("quote index not updated", exc)

    def _shift_quote_index(self, *, end_byte: int, delta: int) -> None:
        """Keep derived quote-index.jsonl byte offsets aligned after an in-place
        synthetic-close replacement shifts later bytes in chat.md by ``delta``."""
        if spquotes is None or delta == 0:
            return
        idx_path = self.folder / spquotes.QUOTE_INDEX_FILE
        if not idx_path.is_file():
            return
        try:
            with shared.locked(idx_path, timeout_s=self._lock_timeout()) as held:
                if not held or not idx_path.is_file():
                    return
                lines = idx_path.read_text(encoding="utf-8", errors="replace").splitlines()
                out: list[str] = []
                changed = False
                for raw_line in lines:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped)
                    except ValueError:
                        out.append(raw_line)
                        continue
                    if isinstance(rec, dict) and isinstance(rec.get("o"), int) and rec["o"] >= end_byte:
                        rec["o"] = rec["o"] + delta
                        changed = True
                        out.append(json.dumps(rec, separators=(",", ":"), ensure_ascii=False))
                    else:
                        out.append(stripped)
                if not changed:
                    return
                fd, tmp = tempfile.mkstemp(dir=self.folder, suffix=".qidx.tmp")
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(("\n".join(out) + "\n").encode("utf-8"))
                        fh.flush()
                    _replace(tmp, idx_path)
                finally:
                    Path(tmp).unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001 — derived index never blocks capture
            self._lost("quote index not shifted", exc)

    def _append_prompt(self, meta: dict, turn: int, started: str, user: str, ordered: bool, session_ref: str) -> str:
        header = f"\n## Turn {turn} · {started}\n"
        text = shared.turn_session_marker(session_ref) + f"**User**: {escape_content(user.rstrip())}\n"
        if not ordered:
            return self._append(meta, turn, header + text) or started
        order_file = self.data_root / ".easy-capture-order"
        # Keep allocation and the append in one lock so close captures in
        # separate chats have a single order, even if their clock repeats.
        with ExitStack() as stack:
            marker = ""
            try:
                if not stack.enter_context(shared.locked(order_file, self._lock_timeout())):
                    raise TimeoutError("could not lock the command capture sequence")
                try:
                    previous = int(json.loads(order_file.read_text(encoding="utf-8"))["order"])
                except FileNotFoundError:
                    previous = 0
                sequence = max(time.time_ns(), previous + 1)
                _atomic_write_json(order_file, {"order": sequence})
                marker = f"<!-- {shared.EASY_ORDER_MARKER}={sequence} -->\n"
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self._lost("Command capture sequence not recorded", exc)
            return self._append(meta, turn, header + marker + text) or started

    def _ping_commands(self, said: str) -> list[str]:
        results = []
        for hit in pings.COMMAND_RE.finditer(said):
            agent, off = hit.groups()
            if agent is None and pings.TARGET_TAIL_RE.match(said, hit.end()):
                results.append("name an agent id after #ping")
                continue
            if agent and agent.lower() == "off" and not off:
                agent, off = None, agent
            if agent and (chatstore is None or not any(chatstore.folders_of(self.data_root, agent, has="meta.json"))):
                results.append(f"no captured chat with agent id {agent}")
                continue
            target = agent or self.agent_name
            label = target if agent else f"{target} (this chat)"
            requested = not bool(off) if agent or off else None
            try:
                enabled = pings.enroll(self.data_root, target, enabled=requested)
            except (OSError, ValueError) as exc:
                self._lost("keep-alive enrollment not saved", exc)
                results.append(f"keep-alive could not be saved for {label}")
                continue
            if agent:
                results.append(f"keep-alive {'enabled' if enabled else 'disabled'} for {label}")
            elif enabled:
                minutes, quiet = pings.settings(self.data_root)
                notice = (f"keep-alive on for {label}: a ping every {minutes} min while it's idle. "
                          "Type #ping again to turn it off")
                if quiet and quiet[:5] != quiet[-5:]:
                    notice += f". Quiet hours: {quiet} local time"
                results.append(notice)
            else:
                results.append(f"keep-alive off for {label}. Type #ping to turn it on again")
        return results

    def _open_ping(self, meta: dict, text: str, session_ref: str, *, spool_key: str | None = None) -> dict:
        turn = int(meta.get("message_count", 0)) + 1
        started = now_iso()
        started = self._append(meta, turn, f"\n## Turn {turn} · {started}{pings.HEADER_SUFFIX}\n**User**: {text}\n") or started
        meta.update(message_count=turn, pending_turn=turn, pending_ping=True, pending_operator=False,
                    pending_started=started, pending_user_text=text, pending_session_ref=session_ref)
        self._note_turn(meta, turn, shared.now_epoch())
        self._remember_spool_key(meta, spool_key)
        _atomic_write_json(self.meta_path, meta)
        return {"turn_number": turn, "ping": True}

    # -- unified spool (pending-capture/) & mid-turn wake helpers -----------

    def _spool_dir(self) -> Path:
        return self.folder / shared.PENDING_CAPTURE_DIR

    def _has_pending_spool(self) -> bool:
        """True when spooled files exist or the spool directory cannot be read."""
        return shared.has_pending_spool(self.folder) is not False

    def _spool_event(self, kind: str, payload: dict) -> Path:
        """Persist a turn start or end durably when meta/stamp locks are busy.

        Each spooled file gets a unique, file-stable event id and a strictly
        monotonic filename prefix so retries of the same file are idempotent
        while distinct turns with identical text in the same second never collide
        and FIFO order is preserved even on coarse clocks.
        """
        self._ensure_folder()
        if self._pending_origin:
            payload = {**payload, "origin": self._pending_origin}
        spool_lock = self.folder / shared.PENDING_CAPTURE_DIR
        with shared.locked(spool_lock, timeout_s=shared.HOOK_PROMPT_LOCK_TIMEOUT_S, shared=True) as held:
            if not held:
                raise TimeoutError(
                    f"could not lock {self.meta_path.name} ({shared.PENDING_CAPTURE_DIR} is locked)"
                )
            spool_dir = self._spool_dir()
            spool_dir.mkdir(parents=True, exist_ok=True)
            existing = shared.pending_spool_files(self.folder)
            last_ns = 0
            if existing:
                head = existing[-1].name.split("-", 1)[0]
                if head.isascii() and head.isdigit() and len(head) <= 20:
                    last_ns = int(head)
            stamp_ns = max(time.time_ns(), last_ns + 1)
            nonce = secrets.token_hex(6)
            event_id = f"ev_{stamp_ns:020d}_{nonce}"
            text, left_out = _spool_text({"v": 1, "kind": kind, "key": event_id, "at": now_iso()}, payload)
            final = spool_dir / f"{stamp_ns:020d}-{nonce}.json"
            fd, tmp = tempfile.mkstemp(dir=spool_dir, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
                    fh.write(text)
                    fh.flush()
                    os.fsync(fh.fileno())
                _replace(tmp, final)
                shared.sync_directory(spool_dir)
            finally:
                Path(tmp).unlink(missing_ok=True)
            self._pending_origin = None
            for name, exc in left_out.items():
                self._lost(f"deferred turn {kind} kept without {name}", exc)
            return final

    def _meta_with_origin(self) -> dict:
        """meta.json, with the chat's origin that note_origin found it too busy to take."""
        return {**self._load_meta(), **(self._pending_origin or {})}

    def _take_origin(self) -> dict:
        """The same under the lock of meta.json, and written at once: what
        follows may write nothing (a prompt that came twice), and this hook's
        process ends with what it only remembers."""
        meta = self._meta_with_origin()
        if self._pending_origin:
            _atomic_write_json(self.meta_path, meta)
            self._pending_origin = None
        return meta

    def _journal_has_event(self, name: str, spool_key: str | None) -> bool:
        if not spool_key:
            return False
        path = self.folder / f"{name}.jsonl"
        if not path.is_file():
            return False
        for line in reversed(shared.tail_lines(path)):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("spool_key") == spool_key:
                return True
        return False

    def _journal_has_turn(self, name: str, turn: int) -> bool:
        path = self.folder / f"{name}.jsonl"
        if not path.is_file():
            return False
        for line in reversed(shared.tail_lines(path)):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("turn") == turn:
                return True
        return False

    @staticmethod
    def _set_spooled_finishing(
        meta: dict,
        spool_key: str | None,
        closed: tuple[int, str | None, str, str, bool, dict | None],
        markup: tuple[int, str, str, bool, bool, bool] | None,
    ) -> None:
        if not spool_key:
            return
        raw = meta.get("spooled_finishing")
        fmap = dict(raw) if isinstance(raw, dict) else {}
        fmap[spool_key] = {
            "closed": list(closed),
            "markup": list(markup) if markup is not None else None,
            "done": [],
            "commits": [],
        }
        meta["spooled_finishing"] = fmap

    @staticmethod
    def _remember_spool_key(meta: dict, spool_key: str | None) -> None:
        if not spool_key:
            return
        keys = [str(k) for k in (meta.get("spooled_keys") or []) if isinstance(k, str)]
        if spool_key not in keys:
            keys.append(spool_key)
        meta["spooled_keys"] = keys[-_SPOOL_KEY_LIMIT:]

    @staticmethod
    def _is_open_operator_turn(meta: dict) -> bool:
        """True when meta holds an active operator turn whose grants must stay intact."""
        if (meta.get("pending_turn") is None or meta.get("helper")
                or meta.get("pending_ping") or meta.get("pending_quiet")):
            return False
        if "pending_operator" in meta:
            return bool(meta["pending_operator"])
        pending_text = str(meta.get("pending_user_text") or "")
        return (bool(pending_text.strip()) and shared.operator_wrote(pending_text)
                and msgs.MARKER_RE.match(pending_text) is None)

    def _classify_sp_marker(self, prompt: str) -> tuple[str, dict | None, str]:
        """Read-only classification of an incoming SP terminal marker.

        Returns ``(kind, row, transformed_prompt)`` where ``kind`` is:
        - ``"in"``: verified pure inter-agent wake/message for this chat;
        - ``"stray"``: verified pure stray terminal wake for another chat;
        - ``"late_strip"``: verified wake followed by operator text;
        - ``""``: ordinary operator text (or forged/reused marker).
        """
        m = msgs.MARKER_RE.match(prompt or "")
        if m is None or not msgs.ledger_path(self.data_root).exists():
            return "", None, prompt
        sender, msg_id = m.group(1), m.group(2)
        try:
            row = msgs._peek_row(self.data_root, msg_id, folder=self.folder)
        except Exception:  # noqa: BLE001 — fall back to normal prompt handling
            return "", None, prompt
        if row is None or row["from_agent"] != sender or row["landed_at"]:
            return "", None, prompt
        submitted = (prompt or "").strip()
        notice = msgs.notice_prefix(submitted) or msgs.wake_text(row)
        if row["to_agent"] == self.agent_name:
            eligible = (
                row["terminal_state"] != "reserved"
                and (
                    bool(row["codex_checked"])
                    or row["terminal_state"] == "uncertain"
                    or row["delivered_via"] in ("", "terminal", "codex", "stop")
                )
            )
            if eligible:
                late = msgs._was_delivered_before_late_notice(row)
                wake = (
                    bool(row["codex_thread"] or row["codex_checked"])
                    or row["delivered_via"] in ("codex", "stop")
                    or row["terminal_state"] == "uncertain"
                )
                if submitted == notice:
                    info = {**row, "already_notified": "1"} if late else dict(row)
                    return "in", info, msgs.wrap(info, prompt)
                if not wake and msgs.legacy_body(submitted, row):
                    return "in", dict(row), msgs.wrap(row, prompt)
                if submitted.startswith(notice) and (not late or prompt.startswith(notice)):
                    rest = submitted[len(notice):].lstrip()
                    if msgs.MARKER_RE.match(rest):
                        rest = msgs.preview_operator_prompt(self.data_root, self.agent_name, rest, self.folder)
                        if not rest:
                            return "in", dict(row), msgs.wrap(row, prompt)
                    if rest:
                        return "late_strip", dict(row), rest
            return "", None, prompt
        stray_eligible = row["delivered_via"] == "terminal" or row["terminal_state"] in ("sending", "uncertain")
        if stray_eligible and (prompt or "").rstrip() == notice:
            return "stray", dict(row), msgs.wrap_stray(row, prompt)
        wm = msgs._WAKE_RE.match(prompt or "")
        if wm is not None and msgs._was_delivered_before_late_notice(row):
            rest = (prompt or "")[wm.end():]
            if rest.strip():
                return "late_strip", dict(row), rest.lstrip()
        return "", None, prompt

    def drain_spool(self) -> int:
        """Replay the spooled turn starts and ends: how many are recorded.

        One that cannot be replayed never holds the chat: it is kept beside
        them as ``.unreadable-<time>``, with its text, and the next ones go on.
        """
        self._drained, self._after_aside = 0, False
        while True:
            self._replaying = None
            try:
                self._replay_spool()
                return self._drained
            except OSError as exc:      # the disk or a busy file, not the event: it is tried again
                self._lost("spooled capture replay interrupted", exc)
                return self._drained
            except Exception as exc:  # noqa: BLE001 — whatever is wrong with one event
                bad = self._replaying
                if bad is None:
                    raise
                # Named as file_safety._set_aside names one. No two events have the same name (_spool_event).
                kept = bad.with_name(f"{bad.name}.unreadable-{time.strftime('%Y%m%d-%H%M%S')}")
                try:
                    _replace(bad, kept)
                except FileNotFoundError:
                    continue        # another hook had the same trouble with it
                except OSError as busy:
                    self._lost(f"deferred turn {bad.name} cannot be replayed or set aside", busy)
                    return self._drained
                self._after_aside = self._after_aside or self._replaying_kind in ("", "open")
                self._lost(f"deferred turn not replayed in full, kept in {kept}", exc)

    def _replay_spool(self) -> None:
        """Replay spooled turn starts and ends in strict FIFO order, idempotently.

        Uses the global lock order (``capture-stamps.lock`` outer,
        ``meta.json.lock`` inner) so concurrent hooks and server reconciliation
        never deadlock and never duplicate a turn. Any read error, lock timeout,
        or finalization failure stops the loop immediately so newer events never
        overtake older ones and unfinished finalization resumes on retry.
        """
        try:
            files = shared.pending_spool_files(self.folder)
        except OSError as exc:
            self._lost("spooled capture directory unreadable", exc)
            return
        if not files:
            return
        with self._turn_end_lock() as held:
            if not held:
                return
            try:
                files = shared.pending_spool_files(self.folder)
            except OSError as exc:
                self._lost("spooled capture directory unreadable", exc)
                return
            for path in files:
                self._replaying, self._replaying_kind = path, ""
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    self._lost("spooled capture event unreadable", exc)
                    break
                if not isinstance(record, dict):
                    raise ValueError("not a JSON object")
                kind = self._replaying_kind = str(record.get("kind") or "")
                key = str(record.get("key") or path.stem)
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    raise ValueError("no payload")
                finishing_state: dict[str, Any] | None = None
                try:
                    with self._meta_lock():
                        meta = self._load_meta()
                        already = bool(key and key in (meta.get("spooled_keys") or []))
                        raw_finishing = meta.get("spooled_finishing")
                        finishing_map: dict[str, Any] = raw_finishing if isinstance(raw_finishing, dict) else {}
                        if already and key in finishing_map and isinstance(finishing_map[key], dict):
                            finishing_state = dict(finishing_map[key])
                        elif not already:
                            origin = payload.get("origin")
                            if isinstance(origin, dict) and origin:
                                meta.update(origin)
                            if kind == "open":
                                mk = str(payload.get("marker_kind") or "")
                                if not bool(payload.get("quiet")) and mk in ("in", "stray") and self._is_open_operator_turn(meta):
                                    turn = int(meta["pending_turn"])
                                    tr = str(payload.get("transformed_text") or payload.get("user_text") or "")
                                    self._append(meta, turn, f"\n{tr.rstrip()}\n")
                                    self._remember_spool_key(meta, key)
                                    _atomic_write_json(self.meta_path, meta)
                                else:
                                    self._apply_open_locked(
                                        meta,
                                        str(payload.get("user_text") or ""),
                                        quiet=bool(payload.get("quiet")),
                                        session_ref=str(payload.get("session_ref") or ""),
                                        started_at=payload.get("started_at") or record.get("at"),
                                        spawn_sid=payload.get("spawn_sid", ""),
                                        spawn_ref=payload.get("spawn_ref", ""),
                                        marker_kind=mk,
                                        marker_row=payload.get("marker_row") if isinstance(payload.get("marker_row"), dict) else None,
                                        transformed_text=payload.get("transformed_text"),
                                        opening=payload.get("opening"),
                                        spool_key=key,
                                    )
                            elif kind == "close":
                                if self._after_aside:
                                    # Its prompt may be the one set aside: the answer would go
                                    # to the turn before, or nowhere.
                                    raise ValueError("the event before it is not in the chat")
                                self._last_closed_markup = None
                                closed = self._close_turn_locked(
                                    meta,
                                    str(payload.get("agent_text") or ""),
                                    close_if_missing=bool(payload.get("close_if_missing", True)),
                                    continuation=bool(payload.get("continuation")),
                                    codex_turn_id=payload.get("codex_turn_id"),
                                    transcript=payload.get("transcript"),
                                    recover_session=str(payload.get("recover_session") or ""),
                                    touched_work=bool(payload.get("touched")),
                                    stop_observation=payload.get("stop_observation"),
                                    transcript_checkpoint=payload.get("transcript_checkpoint"),
                                    ended_at=payload.get("ended_at") or record.get("at"),
                                    turn_started=payload.get("turn_started"),
                                    spool_key=key,
                                    expected_turn=payload.get("expected_turn"),
                                    expected_started=payload.get("expected_started"),
                                )
                                if closed is not None:
                                    self._pop_closed_markup()
                                    fmap = meta.get("spooled_finishing")
                                    if isinstance(fmap, dict) and isinstance(fmap.get(key), dict):
                                        finishing_state = dict(fmap[key])
                                elif key and key not in (meta.get("spooled_keys") or []):
                                    self._remember_spool_key(meta, key)
                                    _atomic_write_json(self.meta_path, meta)
                            elif kind == "usage":
                                _apply_usage(meta, [str(c) for c in payload.get("commands") or []])
                                self._remember_spool_key(meta, key)
                                self._add_usage(meta, dict(payload["exchange"]))
                                _atomic_write_json(self.meta_path, meta)
                            else:
                                raise ValueError(f"unknown kind {kind!r}")
                except (OSError, TimeoutError) as exc:
                    if isinstance(exc, OSError):
                        self._lost("spooled capture event meta write failed", exc)
                    break
                if finishing_state is not None:
                    closed_raw = finishing_state.get("closed") or []
                    closed_tuple = (
                        int(closed_raw[0]), closed_raw[1], str(closed_raw[2]),
                        str(closed_raw[3]), bool(closed_raw[4]), closed_raw[5],
                    )
                    markup_raw = finishing_state.get("markup")
                    markup_tuple = (
                        (int(markup_raw[0]), str(markup_raw[1]), str(markup_raw[2]),
                         bool(markup_raw[3]), bool(markup_raw[4]), bool(markup_raw[5]))
                        if isinstance(markup_raw, list) and len(markup_raw) == 6 else None
                    )
                    done_stages = {str(s) for s in (finishing_state.get("done") or [])}
                    saved_commits = [str(c) for c in (finishing_state.get("commits") or [])]

                    def _mark_stage(
                        stage_name: str,
                        extra: dict[str, Any] | None = None,
                        *,
                        _key: str = key,
                        _done: set[str] = done_stages,
                    ) -> None:
                        _done.add(stage_name)
                        with self._meta_lock():
                            m = self._load_meta()
                            fmap = m.get("spooled_finishing")
                            if isinstance(fmap, dict) and isinstance(fmap.get(_key), dict):
                                entry = dict(fmap[_key])
                                entry["done"] = sorted(_done)
                                if extra and "commits" in extra:
                                    entry["commits"] = [str(c) for c in (extra["commits"] or [])]
                                fmap = dict(fmap)
                                fmap[_key] = entry
                                m["spooled_finishing"] = fmap
                                _atomic_write_json(self.meta_path, m)

                    try:
                        self._finish_closed_turn(
                            closed_tuple,
                            transcript=payload.get("transcript"),
                            times=payload.get("times"),
                            points=_spooled_times(payload.get("points")),
                            touched=payload.get("touched"),
                            committed=payload.get("committed"),
                            commit_calls=payload.get("commit_calls"),
                            turn_started=payload.get("turn_started"),
                            closed_markup=markup_tuple,
                            spool_key=key,
                            stage_done=done_stages,
                            saved_commits=saved_commits,
                            on_stage_done=_mark_stage,
                            raise_on_io_error=True,
                        )
                        with self._meta_lock():
                            m = self._load_meta()
                            fmap = m.get("spooled_finishing")
                            if isinstance(fmap, dict) and key in fmap:
                                fmap = dict(fmap)
                                fmap.pop(key, None)
                                if fmap:
                                    m["spooled_finishing"] = fmap
                                else:
                                    m.pop("spooled_finishing", None)
                                _atomic_write_json(self.meta_path, m)
                    except (OSError, TimeoutError) as exc:
                        self._lost("spooled turn finalization deferred", exc)
                        break
                path.unlink(missing_ok=True)
                if kind != "usage":     # it opens no turn: the answer behind it is as before
                    self._after_aside = False
                self._drained += 1

    def close_open_turn(
        self,
        *,
        reason: str = "overtaken",
        transcript_path: str = "",
        incoming_prompt: str = "",
        expected_turn: int | None = None,
        expected_started: str | None = None,
        segment_reader=None,
    ) -> bool:
        """Close an open turn without a Stop event (one shared closer for hook and server).

        Returns True when the open turn was closed (or spooled for closure), False
        when nothing needed closing (no pending turn, CAS mismatch, duplicate
        prompt replay, or a pure SP agent wake arriving mid-operator-turn).
        """
        if reason not in OPEN_TURN_REASONS:
            raise ValueError(f"unknown open-turn close reason: {reason}")
        self.drain_spool()
        if self._has_pending_spool():
            # Never overtake undrained older spool entries; let the prompt path spool behind them.
            return False
        meta = self._load_meta() if self.meta_path.exists() else {}
        pending = meta.get("pending_turn")
        if pending is None:
            return False
        if expected_turn is not None and int(pending) != int(expected_turn):
            return False
        if expected_started is not None and str(meta.get("pending_started") or "") != expected_started:
            return False
        if incoming_prompt:
            if meta.get("pending_user_text") == incoming_prompt.rstrip():
                return False
            if self._is_open_operator_turn(meta):
                kind, _row, _transformed = self._classify_sp_marker(incoming_prompt)
                if kind in ("in", "stray"):
                    return False
        text = ""
        points = None
        touched = None
        committed = None
        if transcript_path and segment_reader is not None:
            seg = segment_reader(transcript_path, _overtaken_pos(meta, transcript_path))
            if seg is not None:
                text = seg.text or ""
                began = next(
                    (float(h[1]) for h in meta.get("turns") or []
                     if isinstance(h, list) and len(h) >= 2 and h[0] == pending
                     and isinstance(h[1], (int, float))),
                    None,
                )
                if text and began is not None and seg.text_at is not None and seg.text_at < began:
                    text = ""
                points = seg.points
                touched = seg.touched
                committed = seg.committed
        used_placeholder = not bool(text)
        text = text or OPEN_TURN_REASONS[reason]
        self.complete_turn(
            text,
            transcript=transcript_path or None,
            points=points,
            touched=touched,
            committed=committed,
            expected_turn=expected_turn,
            expected_started=expected_started,
            allow_spool=(reason != "stop_missed"),
            bootstrap=False,
            synthetic_reason=(reason if reason == "stop_missed" and used_placeholder else ""),
        )
        return bool(getattr(self, "_last_turn_closed", False))

    # -- public API ---------------------------------------------------------

    def outgoing_wait_notices(self) -> list[str]:
        try:
            return msgs.wait_notices(self.data_root, msgs.claim_wait_notices(
                self.data_root, self.agent_name, folder=self.folder, timeout=self._ledger_timeout_s))
        except Exception as exc:  # noqa: BLE001 — a notice must not interrupt capture
            self._lost("outgoing waiting messages not reported", exc)
            return []

    def open_turn(self, user_text: str, *, quiet: bool = False, deliver: bool = False,
                  session_ref: str = "", snapshot_work: bool = True,
                  codex_notify: tuple[str, str, str | None] | None = None,
                  started_at: str | None = None,
                  transcript_path: str = "", defer_restore: bool = False, spawn_ref: str = "") -> dict:
        """Record the user's message; the answer arrives via complete_turn.

        Slow non-meta I/O (git status, scans.csv, standup check, task scans,
        message ledger calls) runs outside ``meta.json.lock`` so the lock is
        held only for the brief ``chat.md`` append and atomic ``meta.json``
        checkpoint. When ``meta.json.lock`` is contended past the hook's short
        budget, the prompt is spooled durably to ``pending-capture/`` instead
        of being dropped.
        """
        self._ensure_folder()
        self.drain_spool()

        # Phase 1 (outside meta.json.lock): normalize input, classify SP marker,
        # and gather slow read-only inputs.
        user_text = (user_text or "").encode("utf-8", "replace").decode("utf-8")
        session_ref = session_ref.strip().encode("utf-8", "replace").decode("utf-8")
        text_key = user_text.rstrip()
        snap = self._meta_with_origin()

        marker_kind, marker_row, transformed_text = ("", None, user_text)
        if not quiet:
            marker_kind, marker_row, transformed_text = self._classify_sp_marker(user_text)

        # Fast-path checks: a pure SP wake/stray arriving mid-operator-turn or a
        # repeat of the exact same unanswered prompt does not need git status,
        # scans.csv, or standup checks.
        pending_key_snap = user_text if snap.get("pending_ping") else text_key
        repeat_candidate = (
            snap.get("pending_turn") is not None
            and snap.get("pending_user_text") == pending_key_snap
            and (snap.get("pending_session_ref", "") == session_ref
                 or (codex_notify is not None and not snap.get("pending_session_ref")))
        )
        mid_turn_candidate = not quiet and marker_kind in ("in", "stray") and self._is_open_operator_turn(snap)
        precomputed: dict[str, Any] = {}
        if not mid_turn_candidate and not repeat_candidate:
            settings = _load_settings(self.data_root)
            preview_helper = bool(snap.get("helper")) or not shared.operator_wrote(transformed_text)
            if quiet or preview_helper:
                settings = {**settings, "standup_enabled": False, "decision_hint_enabled": False,
                            "contract_refresh_turns": 0, "files_due_enabled": False, "architecture_due_enabled": False}
            today = now_iso()[:10]
            standup_due = None
            if settings["standup_enabled"] and snap.get("standup_asked") != today and chatstore is not None:
                standup_due = _standup_owed(self.data_root, self.project)
            scans = (
                _read_csv(self.data_root / "scans.csv")
                if settings["files_due_enabled"] or settings["architecture_due_enabled"]
                else []
            )
            dirty_before = None
            if snapshot_work and not (quiet or preview_helper):
                dirty_before = _dirty_baseline(str(snap.get("cwd") or ""))
            meta_tid = str(snap.get("terminal") or "").strip()
            env_tid = os.environ.get("SP_TERMINAL", "").strip()
            resolved_terminal = ""
            if meta_tid:
                if env_tid == meta_tid:
                    resolved_terminal = meta_tid
                elif _resolve_terminal(self.data_root, str(snap.get("tool") or ""), helper=bool(snap.get("helper"))) == meta_tid:
                    resolved_terminal = meta_tid
            snap_copy = dict(snap)
            preview_turn = int(snap.get("message_count", 0)) + 1
            detected_preview, whole_agent_preview = (
                ([], False) if (quiet or preview_helper)
                else self._detect_quote_spans(transformed_text or "", turn=preview_turn, meta=snap)
            )
            quote_spans_preview = (
                [] if (spquotes is None or not detected_preview)
                else spquotes.silenced_quote_spans(
                    transformed_text or "",
                    detected_preview,
                    whole_agent=whole_agent_preview,
                )
            )
            raw_spans_preview = tuple((sp.start, sp.end) for sp in quote_spans_preview)
            said_preview = (
                "" if (quiet or preview_helper)
                else shared.command_text(transformed_text or "", quote_spans=raw_spans_preview)
            )
            cmds_preview = list(dict.fromkeys(" ".join(m.group(1).lower().split()) for m in _COMMAND_RE.finditer(said_preview)))
            if "sudo" in cmds_preview and not shared.standalone_operator_tag(transformed_text or "", "#sudo"):
                cmds_preview.remove("sudo")
            titles_owed = [] if quiet or preview_helper else _titles_owed(self.data_root, self.agent_name, snap_copy)
            membership_summary = None if quiet or preview_helper else self._membership_turn(snap_copy, cmds_preview)
            tasks_made = [] if quiet or preview_helper else _tasks_made(self.data_root, self.agent_name, snap_copy)
            precomputed = {
                "settings": settings,
                "today": today,
                "standup_due": standup_due,
                "scans": scans,
                "dirty_before": dirty_before,
                "resolved_terminal": resolved_terminal,
                "quote_spans": quote_spans_preview,
                "detected_quote_spans": detected_preview,
                "detected_whole_agent": whole_agent_preview,
                "quote_turn": preview_turn,
                "quote_text": transformed_text or "",
                "snap_tasks_seen": snap.get("tasks_seen"),
                "snap_titles_told": snap.get("titles_told"),
                "snap_membership_has_key": "membership_seen" in snap,
                "snap_membership_seen": snap.get("membership_seen"),
                "titles_owed": titles_owed,
                "titles_told_next": snap_copy.get("titles_told"),
                "membership_summary": membership_summary,
                "membership_seen_has_key": "membership_seen" in snap_copy,
                "membership_seen_next": snap_copy.get("membership_seen"),
                "tasks_made": tasks_made,
                "tasks_seen_next": snap_copy.get("tasks_seen"),
                "where_told_next": snap_copy.get("where_told"),
                "where_told_complete_next": snap_copy.get("where_told_complete"),
            }

        spawn_sid = ""
        if precomputed.get("settings", {}).get("team_enabled") and not quiet and not snap.get("message_count"):
            try:
                spawn_sid = shared.spawn_terminal(snap, user_text)
            except Exception:  # noqa: BLE001 — optional evidence
                pass

        # Phase 2 (short meta.json.lock): preserve active operator turn on pure
        # SP wake, or append chat.md and checkpoint meta.json; spool on timeout
        # or whenever older spooled events are still pending (strict FIFO).
        spooled = False
        mid_turn_wake = False

        opening = _transcript_open_position(transcript_path) if transcript_path else None

        def _spool_open() -> tuple[dict[str, Any], bool, bool, bool]:
            started_stamp = _parse_stamp(started_at)[0] or now_iso()
            event_path = self._spool_event("open", {
                "user_text": user_text,
                "quiet": quiet,
                "session_ref": session_ref,
                "started_at": started_stamp,
                "opening": opening,
                "marker_kind": marker_kind,
                "marker_row": marker_row,
                "transformed_text": transformed_text,
                **({"spawn_sid": spawn_sid} if spawn_sid else {}),
                **({"spawn_ref": spawn_ref} if spawn_sid and spawn_ref else {}),
            })
            est_turn = int(snap.get("message_count") or 0) + 1
            return {
                "turn_number": est_turn,
                "spooled": True,
                "_inherit_event": event_path.stem,
                "capture_warnings": [],
                "standup_due": False,
                "decision_hint": None,
                "contract_refresh_due": False,
                "files_due": None,
                "architecture_due": None,
                "kept": [],
                "identity": None,
                "_quote_spans": (
                    tuple((sp.start, sp.end) for sp in precomputed["quote_spans"])
                    if "quote_spans" in precomputed
                    else None
                ),
            }, False, bool(snap.get("helper")), not quiet

        if self._has_pending_spool():
            spooled = True
            signals, check_memory, is_helper, need_ledger_land = _spool_open()
        else:
            try:
                with self._meta_lock():
                    if self._has_pending_spool():
                        raise TimeoutError("older spooled capture events are still pending")
                    meta = self._take_origin()
                    if not quiet and marker_kind in ("in", "stray") and self._is_open_operator_turn(meta):
                        mid_turn_wake = True
                        turn = int(meta["pending_turn"])
                        self._append(meta, turn, f"\n{transformed_text.rstrip()}\n")
                        _atomic_write_json(self.meta_path, meta)
                        signals = {
                            "turn_number": turn,
                            "mid_turn_wake": True,
                            "capture_warnings": [],
                            "standup_due": False,
                            "decision_hint": None,
                            "contract_refresh_due": False,
                            "files_due": None,
                            "architecture_due": None,
                            "kept": [],
                            "identity": None,
                        }
                        check_memory = False
                        is_helper = bool(meta.get("helper"))
                        need_ledger_land = True
                    else:
                        signals, check_memory, is_helper, need_ledger_land = self._apply_open_locked(
                            meta,
                            user_text,
                            quiet=quiet,
                            session_ref=session_ref,
                            codex_notify=codex_notify,
                            started_at=started_at,
                            precomputed=precomputed,
                            spawn_sid=spawn_sid,
                            spawn_ref=spawn_ref,
                            opening=opening,
                            marker_kind=marker_kind,
                            marker_row=marker_row,
                            transformed_text=transformed_text,
                        )
            except TimeoutError:
                spooled = True
                signals, check_memory, is_helper, need_ledger_land = _spool_open()

        # Phase 3 (outside meta.json.lock): land message markers, claim waiting
        # messages, report outgoing waits, and run non-meta signal lookups.
        if signals.get("codex_duplicate"):
            return signals
        turn = int(signals.get("turn_number") or 0)
        if signals.get("ping"):
            if deliver:
                signals["outgoing_wait_notices"] = self.outgoing_wait_notices()
            return signals

        message_in = None
        message_stray = None
        late_notice = None
        if not quiet and need_ledger_land and msgs.MARKER_RE.match(user_text):
            try:
                message_in = msgs.take_marker(
                    self.data_root, self.agent_name, user_text, turn,
                    folder=self.folder, timeout=self._ledger_timeout_s, room=self.message_room if deliver else 0,
                )
            except Exception as exc:  # noqa: BLE001 — the turn is recorded either way
                self._lost("message marker not read", exc)
            if message_in is None:
                try:
                    message_stray = msgs.take_stray(
                        self.data_root, self.agent_name, user_text, turn,
                        folder=self.folder, timeout=self._ledger_timeout_s,
                    )
                except Exception as exc:  # noqa: BLE001 — the turn is recorded either way
                    self._lost("message marker not read", exc)
            if message_in and message_in.get("already_notified"):
                late_notice = message_in["id"]
            elif message_in is None and message_stray is None:
                try:
                    _, late_notice = msgs.strip_late_notice(
                        self.data_root, self.agent_name, user_text, turn,
                        folder=self.folder, timeout=self._ledger_timeout_s,
                    )
                except Exception as exc:  # noqa: BLE001 — keep the operator's prompt
                    self._lost("late message marker not read", exc)

        waiting: list[dict] = []
        if deliver and not quiet and not signals.get("duplicate"):
            try:
                used = len(msgs.quoted(message_in)) if message_in and message_in.get("given") else 0
                waiting = msgs.claim_for_hook(
                    self.data_root, self.agent_name, folder=self.folder, timeout=self._ledger_timeout_s,
                    room=max(0, self.message_room - used),
                )
            except Exception as exc:  # noqa: BLE001
                self._lost("waiting messages not handed over", exc)

        if not signals.get("duplicate"):
            signals["outgoing_wait_notices"] = self.outgoing_wait_notices() if deliver and not quiet else []
            signals["message_in"] = (
                {"id": message_in["id"], "from": message_in["from_agent"],
                 "reply_to": message_in.get("reply_to") or "",
                 **({"body": msgs.quoted(message_in)} if message_in.get("given") else {})}
                if message_in and not message_in.get("already_notified") else None
            )
            signals["message_late"] = late_notice
            signals["message_stray"] = (
                {"id": message_stray["id"], "from": message_stray["from_agent"],
                 "to": message_stray["to_agent"]}
                if message_stray else None
            )
            signals["messages"] = [
                {"id": m["id"], "from_agent": m["from_agent"], "sender_name": msgs.sender_name(self.data_root, m["from_agent"]),
                 **({"body": msgs.quoted(m)} if m.get("given") else {})}
                for m in waiting
            ]

        turn_incoming_ids: list[str] = []
        if not quiet and not is_helper:
            if message_in and message_in.get("id"):
                turn_incoming_ids.append(str(message_in["id"]))
            for m in waiting:
                mid = str(m.get("id") or "")
                if mid and mid not in turn_incoming_ids:
                    turn_incoming_ids.append(mid)

        if turn_incoming_ids and turn > 0:
            self.note_turn_incoming(turn, turn_incoming_ids)
        if not quiet and not is_helper and not spooled and not signals.get("duplicate"):
            for k_item in signals.get("kept") or ():
                if isinstance(k_item, dict) and k_item.get("kind") == "problem":
                    if self._memory_state() == "on":
                        self._send_memory_ack({
                            "agent_id": self.agent_name,
                            "project": self.project,
                            "kind": "problem_observed",
                            "turn": int(turn),
                            "target_ref": str(k_item.get("id") or ""),
                        })
                    break
        if deliver and check_memory and not mid_turn_wake and not spooled and message_stray is None:
            signals["memory_reminder"] = self.memory_reminder(turn) or None
        signals.pop("duplicate", None)
        return signals

    def _apply_open_locked(
        self,
        meta: dict,
        user_text: str,
        *,
        quiet: bool = False,
        session_ref: str = "",
        codex_notify: tuple[str, str, str | None] | None = None,
        started_at: str | None = None,
        precomputed: dict[str, Any] | None = None,
        spawn_sid: str = "",
        spawn_ref: str = "",
        opening: dict | None = None,
        marker_kind: str = "",
        marker_row: dict | None = None,
        transformed_text: str | None = None,
        spool_key: str | None = None,
    ) -> tuple[dict, bool, bool, bool]:
        """Short meta-locked core of open_turn (also called by drain_spool)."""
        user_text = (user_text or "").encode("utf-8", "replace").decode("utf-8")
        if "chat_bytes" not in meta and not meta.get("message_count") and not self.chat_path.exists():
            meta["chat_bytes"] = 0
            _atomic_write_json(self.meta_path, meta)
        text_key = user_text.rstrip()
        session_ref = session_ref.strip().encode("utf-8", "replace").decode("utf-8")
        if "chat_bytes" in meta and (size := self._chat_size()) < meta["chat_bytes"]:
            self._gap(meta, int(meta.get("message_count") or 0), "chat.md", "file shorter than the confirmed length")
            meta["chat_bytes"] = size
            if meta.get("pending_turn"):
                meta["pending_chat_gap"] = True
            _atomic_write_json(self.meta_path, meta)
        if codex_notify is not None and self._codex_notify_seen(meta, text_key, *codex_notify):
            return {"codex_duplicate": True}, False, bool(meta.get("helper")), False
        pending_key = user_text if meta.get("pending_ping") else text_key
        if (
            meta.get("pending_turn") is not None
            and meta.get("pending_user_text") == pending_key
            and (meta.get("pending_session_ref", "") == session_ref
                 or (codex_notify is not None and not meta.get("pending_session_ref")))
        ):
            warnings = meta.pop("capture_warnings", []) if not quiet else []
            if warnings or spool_key:
                self._remember_spool_key(meta, spool_key)
                _atomic_write_json(self.meta_path, meta)
            if meta.get("pending_ping"):
                return {"turn_number": int(meta["pending_turn"]), "ping": True, "capture_warnings": warnings}, False, False, False
            return {
                "turn_number": int(meta["pending_turn"]),
                "duplicate": True,
                "capture_warnings": warnings,
                "standup_due": False,
                "decision_hint": None,
                "contract_refresh_due": False,
                "files_due": None,
                "architecture_due": None,
                "kept": [],
                "identity": None,
            }, False, bool(meta.get("helper")), False
        self._recover_interrupted_prompt(meta, user_text)
        self._check_stamps(meta)
        warnings = meta.pop("capture_warnings", []) if not quiet else []
        self._flush_deferred(meta, following=True)
        pre = precomputed or {}
        if "resolved_terminal" in pre:
            terminal = str(pre["resolved_terminal"] or "")
        else:
            meta_tid = str(meta.get("terminal") or "").strip()
            env_tid = os.environ.get("SP_TERMINAL", "").strip()
            terminal = (
                meta_tid
                if meta_tid and (
                    env_tid == meta_tid
                    or _resolve_terminal(
                        self.data_root, str(meta.get("tool") or ""), helper=bool(meta.get("helper")),
                    ) == meta_tid
                )
                else ""
            )
        if terminal and not quiet and not meta.get("helper") and meta.get("pending_turn") is None:
            try:
                ping = pings.take(self.data_root, self.agent_name, terminal, user_text)
            except (OSError, ValueError) as exc:
                self._lost("keep-alive marker not read", exc)
            else:
                if ping:
                    signals = self._open_ping(meta, user_text, session_ref, spool_key=spool_key)
                    if warnings:
                        signals["capture_warnings"] = warnings
                    return signals, False, False, False
        meta.pop("pending_ping", None)
        if transformed_text is not None:
            effective_text = transformed_text
        else:
            effective_text = user_text
        raw_settings = pre.get("settings")
        settings: dict[str, Any] = raw_settings if isinstance(raw_settings, dict) else _load_settings(self.data_root)
        helper = bool(meta.get("helper")) or not shared.operator_wrote(effective_text)
        if quiet or helper:
            settings = {**settings, "standup_enabled": False, "decision_hint_enabled": False,
                        "contract_refresh_turns": 0, "files_due_enabled": False, "architecture_due_enabled": False}

        today = pre.get("today") or now_iso()[:10]
        standup_due = None
        if settings["standup_enabled"] and meta.get("standup_asked") != today and chatstore is not None:
            standup_due = pre["standup_due"] if "standup_due" in pre else _standup_owed(self.data_root, self.project)
            meta["standup_asked"] = today
        hint = (
            _DECISION_RE.search(effective_text or "")
            if settings["decision_hint_enabled"]
            else None
        )
        turn = int(meta.get("message_count", 0)) + 1
        step = settings["contract_refresh_turns"]
        refresh_due = step > 0 and turn % step == 0
        scans = (
            pre["scans"] if "scans" in pre else _read_csv(self.data_root / "scans.csv")
        ) if (settings["files_due_enabled"] or settings["architecture_due_enabled"]) else []
        files_due = (
            _scan_without_files(self.data_root, self.project, meta, scans)
            if settings["files_due_enabled"]
            else None
        )
        architecture_due = (
            _scan_without_entry(
                self.data_root, self.project, meta,
                ledger="architecture.csv", notified_key="architecture_notified", scans=scans,
            )
            if settings["architecture_due_enabled"]
            else None
        )

        started_display, started_dt, started_epoch = _parse_stamp(started_at)
        started = started_display or now_iso()
        if quiet or helper:
            detected_spans: list = []
            whole_agent_match = False
            quote_spans = []
        elif pre.get("quote_turn") == turn and pre.get("quote_text") == (effective_text or "") and "quote_spans" in pre:
            detected_spans = list(pre.get("detected_quote_spans") or pre["quote_spans"])
            whole_agent_match = bool(pre.get("detected_whole_agent"))
            quote_spans = list(pre["quote_spans"])
        else:
            detected_spans, whole_agent_match = self._detect_quote_spans(effective_text or "", turn=turn, meta=meta)
            quote_spans = (
                [] if (spquotes is None or not detected_spans)
                else spquotes.silenced_quote_spans(
                    effective_text or "",
                    detected_spans,
                    whole_agent=whole_agent_match,
                )
            )
        raw_quote_spans = tuple((sp.start, sp.end) for sp in quote_spans)
        said = "" if helper else shared.command_text(effective_text or "", quote_spans=raw_quote_spans)
        easy = shared.easy_targets(said) if "#easy" in said.lower() else {}
        think = shared.think_targets(said) if "#think" in said.lower() else {}
        ordered = any(easy.values()) or any(think.values())
        meta.pop("pending_chat_gap", None)
        if detected_spans:
            self._record_quote_spans(
                turn=turn,
                text=effective_text or "",
                spans=detected_spans,
                whole_agent=whole_agent_match,
            )
        before_bytes = int(meta["chat_bytes"]) if meta.get("chat_bytes") is not None else self._chat_size()
        started = self._append_prompt(meta, turn, started, effective_text, ordered, session_ref if not helper else "")
        after_bytes = int(meta.get("chat_bytes") or self._chat_size())
        if not quiet and not helper and after_bytes > before_bytes:
            self._record_quote_index(
                turn=turn, role="user", offset=before_bytes, length=after_bytes - before_bytes,
                text=effective_text or "",
            )

        named = _TASK_ID_RE.findall(effective_text or "")
        if named and not helper:
            meta["last_task"] = named[-1]
        evidence_for = None
        if _EVIDENCE_RE.search(said):
            tid = named[0] if named else str(meta.get("last_task") or "")
            evidence_for = {"id": tid, "title": _task_title(self.data_root, tid) if tid else ""}

        unsigned = None if quiet or helper else meta.pop("unsigned_commits", None)
        unsigned_sure = False if quiet or helper else bool(meta.pop("unsigned_sure", False))
        commands = list(dict.fromkeys(" ".join(m.group(1).lower().split()) for m in _COMMAND_RE.finditer(said)))
        if "sudo" in commands and not shared.standalone_operator_tag(effective_text or "", "#sudo"):
            commands.remove("sudo")
        usage_cmds = [c for c in commands if c in _USAGE_COMMANDS]
        _apply_usage(meta, usage_cmds)
        tell_identity = (not quiet and not meta.get("identity_told")) or refresh_due
        if tell_identity:
            meta["identity_told"] = True
        if turn == 1 and started_dt is not None:
            meta["created_date"] = _yymm_dd(started_dt)
        meta["message_count"] = turn
        if meta.get("capture") == "import" and not meta.get("live_from"):
            meta["live_from"] = turn
        if quiet:
            meta.setdefault("last_answer_at", meta.get("last_active") or "")
            meta["pending_quiet"] = True
        else:
            meta.pop("pending_quiet", None)
        meta["last_active"] = started if started_display else now_iso()
        meta["pending_turn"] = turn
        meta["pending_operator"] = not (quiet or helper)
        inflight = meta.get("inflight_prompt")
        if isinstance(inflight, dict) and isinstance(inflight.get("turn"), int) and inflight["turn"] <= turn:
            meta.pop("inflight_prompt", None)
        meta.pop("unanswered_pos", None)
        meta.pop("pending_claude_pos", None)
        meta.pop("pending_codex_pos", None)
        if opening:
            meta["pending_claude_pos"] = opening
        if meta.get("tool") == "codex" and meta.get("transcript_pos"):
            meta["pending_codex_pos"] = meta["transcript_pos"]
        meta["pending_user_text"] = text_key
        meta["pending_session_ref"] = session_ref
        if turn == 1 and not (quiet or helper):
            bind_first_turn_spawn(
                meta,
                user_text,
                session_ref or spawn_ref,
                team_enabled=bool(settings.get("team_enabled")),
                spawn_sid=spawn_sid,
            )
        meta["pending_started"] = started
        meta.pop("pending_dirty", None)
        if not (quiet or helper) and pre.get("dirty_before") is not None:
            meta["pending_dirty"] = pre["dirty_before"]
        turn_epoch = started_epoch if started_epoch is not None else shared.now_epoch()
        self._note_turn(meta, turn, turn_epoch, quiet)
        kept = [
            {**k, "folder": str(self.data_root / "projects" / self.project / "artifacts")}
            if k["kind"] == "artifact"
            else _publish_card(k, said, meta, self.data_root, self.project) if k["kind"] == "publish"
            else k
            for k in _kept(said, self.project, self.agent_name, turn)
        ]
        if files_due:
            notified = list(meta.get("files_notified") or [])
            notified.append(files_due)
            meta["files_notified"] = notified[-20:]
        if architecture_due:
            notified = list(meta.get("architecture_notified") or [])
            notified.append(architecture_due)
            meta["architecture_notified"] = notified[-20:]
        if quiet or helper:
            titles_owed = []
            membership_summary = None
            tasks_made = []
        else:
            if "titles_owed" in pre and meta.get("titles_told") == pre.get("snap_titles_told"):
                titles_owed = pre["titles_owed"]
                if pre.get("titles_told_next") is not None:
                    meta["titles_told"] = pre["titles_told_next"]
            else:
                titles_owed = _titles_owed(self.data_root, self.agent_name, meta)
            if (
                "membership_summary" in pre
                and ("membership_seen" in meta) == pre.get("snap_membership_has_key")
                and meta.get("membership_seen") == pre.get("snap_membership_seen")
            ):
                membership_summary = pre["membership_summary"]
                if pre.get("membership_seen_has_key"):
                    meta["membership_seen"] = pre["membership_seen_next"]
            else:
                membership_summary = self._membership_turn(meta, commands)
            if "tasks_made" in pre and meta.get("tasks_seen") == pre.get("snap_tasks_seen"):
                tasks_made = pre["tasks_made"]
                if pre.get("tasks_seen_next") is not None:
                    meta["tasks_seen"] = pre["tasks_seen_next"]
                if pre.get("where_told_next") is not None:
                    meta["where_told"] = pre["where_told_next"]
                if pre.get("where_told_complete_next") is not None:
                    meta["where_told_complete"] = pre["where_told_complete_next"]
            else:
                tasks_made = _tasks_made(self.data_root, self.agent_name, meta)
        code_without_task = not (quiet or helper or named) and _code_without_task(
            self.data_root, self.folder, self.agent_name, meta, turn)
        self._remember_spool_key(meta, spool_key)
        _atomic_write_json(self.meta_path, meta)

        is_helper = bool(meta.get("helper"))
        check_memory = not quiet and not is_helper and marker_kind != "stray"
        task_cmd = any(c == "task" or c.startswith("now") for c in commands)
        where_sig = self._task_where(said) if task_cmd else None
        signals = {
            "turn_number": turn,
            "outgoing_wait_notices": [],
            "capture_warnings": warnings,
            "standup_due": standup_due,
            "decision_hint": hint.group(0) if hint else None,
            "contract_refresh_due": refresh_due,
            "files_due": files_due,
            "architecture_due": architecture_due,
            "evidence_for": evidence_for,
            "unsigned_commits": {"commits": unsigned, "sure": unsigned_sure} if unsigned else None,
            "code_without_task": code_without_task,
            "commands": commands,
            "ping_commands": self._ping_commands(said) if "ping" in commands and not quiet else [],
            "done_lookup": (str(self.data_root.resolve()), self.agent_name) if "done" in commands else None,
            "sudo_lookup": (
                str(self.data_root.resolve()), self.agent_name, self.project, session_ref,
            ) if "sudo" in commands else None,
            "think": think if {"think", "think-off"} & set(commands) else None,
            "easy": easy or None,
            "think_card": _think_card(said, where_sig) if "think" in commands else None,
            "usage_answer": self.usage_answer(usage_cmds, str(meta.get("tool") or "")) if usage_cmds else None,
            "map_model": _map_model(self.data_root) if "map" in commands else None,
            "helper_models": _helper_models(self.data_root) if (standup_due or {"map", "standup"} & set(commands)) else None,
            "task_where": where_sig,
            "kept": kept,
            "identity": (
                {"agent_id": self.agent_name, "project": self.project,
                 "date": _yymm_dd(datetime.now()),
                 "time": datetime.now().strftime("%H:%M")}
                if tell_identity else None
            ),
            "briefs_owed": [] if quiet or helper else _briefs_owed(
                self.data_root, self.agent_name, turn, "carry-brief" in commands),
            "titles_owed": titles_owed,
            "membership_summary": membership_summary,
            "tasks_made": tasks_made,
            "cores_tracking": shared.tracked_cores(self.data_root, self.project)
            if tell_identity else None,
            "message_in": None,
            "message_late": None,
            "message_stray": None,
            "messages": [],
            "memory_reminder": None,
            "_quote_spans": raw_quote_spans,
        }
        return signals, check_memory, is_helper, True

    def _codex_notify_seen(self, meta: dict, user_text: str, turn_id: str, answer: str, started: str | None) -> bool:
        """Check under the prompt lock, before recording text or spending tags."""
        if turn_id and turn_id in (meta.get("codex_turn_ids") or []):
            return True
        stops = _recent_codex_stops(meta, shared.now_epoch())
        pair, start = _codex_turn_pair(user_text, answer), _epoch(started)
        for index, stop in enumerate(stops):
            if stop.get("pair") != pair or start > stop["at"]:
                continue
            # A notify may arrive after another Stop. Consume only its own
            # matching exchange, and recognize subsequent retries by ID.
            del stops[index]
            meta["codex_stop_pairs"] = stops
            if turn_id:
                _remember_codex_turn(meta, turn_id)
            _atomic_write_json(self.meta_path, meta)
            return True
        return False

    def complete_turn(self, agent_text: str, *, close_if_missing: bool = False,
                      transcript: str | None = None, times: dict | None = None,
                      points: list | None = None, touched: list[str] | None = None,
                      committed: bool | None = None, commit_calls: list | None = None,
                      turn_started: str | None = None, continuation: bool = False,
                      codex_turn_id: str | None = None, recover_session: str = "",
                      stop_observation: dict | None = None, transcript_checkpoint: dict | None = None,
                      ended_at: str | None = None,
                      expected_turn: int | None = None, expected_started: str | None = None,
                      allow_spool: bool = True, synthetic_reason: str = "", bootstrap: bool = True) -> bool:
        """Attach the final answer and return whether it belonged to a ping.

        Drains any spooled events first so a turn whose prompt was spooled is
        closed cleanly. If ``capture-stamps.lock`` or ``meta.json.lock`` is
        still contended after the lock budget, spools the close event durably
        to ``pending-capture/`` instead of losing the turn end.
        """
        self._last_turn_closed = False
        if not self.folder.is_dir():
            return False
        self.drain_spool()

        target_turn = expected_turn
        target_started = expected_started
        ping = False        # of a turn that is itself deferred it is not known
        if target_turn is None and not synthetic_reason and shared.has_pending_spool(self.folder) is False:
            snap = self._load_meta()
            if snap.get("pending_turn") is not None:
                target_turn = int(snap["pending_turn"])
                target_started = str(snap.get("pending_started") or "")
                ping = bool(snap.get("pending_ping"))

        def _spool_close() -> bool:
            if not allow_spool:
                return False
            ended_stamp = _parse_stamp(ended_at)[0] or now_iso()
            self._spool_event("close", {
                "agent_text": agent_text,
                "close_if_missing": close_if_missing,
                "transcript": transcript,
                "times": times,
                "points": points,
                "touched": touched,
                "committed": committed,
                "commit_calls": commit_calls,
                "turn_started": turn_started,
                "continuation": continuation,
                "codex_turn_id": codex_turn_id,
                "recover_session": recover_session,
                "stop_observation": stop_observation,
                "transcript_checkpoint": transcript_checkpoint,
                "ended_at": ended_stamp,
                "expected_turn": target_turn,
                "expected_started": target_started,
            })
            self._last_turn_closed = True
            return ping

        if self._has_pending_spool():
            return _spool_close()

        with self._turn_end_lock() as held:
            if not held:
                return _spool_close()
            if self._has_pending_spool():
                return _spool_close()
            self._last_closed_markup = None
            try:
                closed = self._close_turn(agent_text, close_if_missing=close_if_missing,
                                          continuation=continuation, codex_turn_id=codex_turn_id,
                                          transcript=transcript, recover_session=recover_session,
                                          touched_work=bool(touched), stop_observation=stop_observation,
                                          transcript_checkpoint=transcript_checkpoint,
                                          ended_at=ended_at,
                                          turn_started=turn_started,
                                          expected_turn=target_turn,
                                          expected_started=target_started,
                                          synthetic_reason=synthetic_reason)
            except TimeoutError:
                return _spool_close()
            if closed is None:
                return False
            self._last_turn_closed = True
            ping = self._finish_closed_turn(
                closed,
                transcript=transcript,
                times=times,
                points=points,
                touched=touched,
                committed=committed,
                commit_calls=commit_calls,
                turn_started=turn_started,
                closed_markup=self._pop_closed_markup(),
            )
        # Do not bootstrap history on prompt-side recovery or under the stamp lock.
        if bootstrap and not ping and not recover_session:
            self.prime_reminders()
        return ping

    def _finish_closed_turn(
        self,
        closed: tuple[int, str | None, str, str, bool, dict | None],
        *,
        transcript: str | None = None,
        times: dict | None = None,
        points: list | None = None,
        touched: list[str] | None = None,
        committed: bool | None = None,
        commit_calls: list | None = None,
        turn_started: str | None = None,
        closed_markup: tuple[int, str, str, bool, bool, bool] | None = None,
        spool_key: str | None = None,
        stage_done: set[str] | None = None,
        saved_commits: list[str] | None = None,
        on_stage_done=None,
        raise_on_io_error: bool = False,
    ) -> bool:
        done = stage_done if stage_done is not None else set()
        turn, started, ended, cwd, ping, before = closed
        is_continuation = bool(closed_markup and closed_markup[5])
        if ping:
            if "turns" not in done:
                if not self._journal_has_event("turns", spool_key) and (is_continuation or not self._journal_has_turn("turns", turn)):
                    self._stamp_time(
                        turn, started, ended, ping=True,
                        spool_key=spool_key, raise_on_error=raise_on_io_error,
                    )
                if on_stage_done is not None:
                    on_stage_done("turns", None)
            return True
        if "markup" not in done:
            if closed_markup is not None:
                m_turn, m_user, m_agent, m_quiet, m_helper, m_cont = closed_markup
                self._record_chat_markup(
                    m_turn, m_user, m_agent,
                    quiet=m_quiet, helper=m_helper, is_continuation=m_cont,
                    raise_on_error=raise_on_io_error,
                )
            if on_stage_done is not None:
                on_stage_done("markup", None)
        if "turns" not in done:
            if not self._journal_has_event("turns", spool_key) and (is_continuation or not self._journal_has_turn("turns", turn)):
                self._stamp_time(
                    turn, started, ended, transcript, times, points,
                    spool_key=spool_key, raise_on_error=raise_on_io_error,
                )
            if on_stage_done is not None:
                on_stage_done("turns", None)
        commits: list[str]
        if "work" not in done:
            if not self._journal_has_event("work", spool_key) and (is_continuation or not self._journal_has_turn("work", turn)):
                commits = self._stamp_work(
                    turn, cwd, touched, started, commit_calls, turn_started, before,
                    spool_key=spool_key, raise_on_error=raise_on_io_error,
                )
            else:
                commits = list(saved_commits or [])
            if on_stage_done is not None:
                on_stage_done("work", {"commits": commits})
        else:
            commits = list(saved_commits or [])
        if "unsigned" not in done:
            if commits and committed is not False:
                self._note_unsigned(cwd, commits, sure=committed is True)
            if on_stage_done is not None:
                on_stage_done("unsigned", None)
        return False

    def _note_unsigned(self, cwd: str, commits: list[str], *, sure: bool) -> None:
        """The turn's commits that say no task (no ``Task:`` line) and no
        other agent: kept in meta, for one notice on the next turn."""
        try:
            raw = _git(cwd, "log", "--no-walk=unsorted",
                       "--format=%H%x1f%(trailers:key=Task,valueonly,separator=%x2C)%x1f%(trailers:key=Agent,valueonly,separator=%x2C)%x1f%s",
                       *commits[-10:])
        except Exception as exc:  # noqa: BLE001 — capture must never break the tool
            self._lost("commit lines not read", exc)
            return
        unsigned = []
        for line in (raw or "").splitlines():
            parts = line.split("\x1f")
            if len(parts) < 4:
                continue
            sha, task, agent, subject = parts[0], parts[1], parts[2].strip(), parts[3]
            if "tk_" in task or (agent and agent != self.agent_name):
                continue
            unsigned.append({"sha": sha[:7], "subject": subject[:80]})
        if unsigned:
            self._keep_unsigned(unsigned, sure)

    @_with_meta_lock
    def _keep_unsigned(self, unsigned: list[dict], sure: bool) -> None:
        meta = self._load_meta()
        kept = [u for u in (meta.get("unsigned_commits") or []) if isinstance(u, dict)]
        seen = {u.get("sha") for u in kept}
        kept += [u for u in unsigned if u["sha"] not in seen]
        meta["unsigned_commits"] = kept[-10:]
        meta["unsigned_sure"] = bool(meta.get("unsigned_sure")) or sure
        _atomic_write_json(self.meta_path, meta)

    @staticmethod
    def _synthetic_closes(meta: dict) -> list[dict[str, Any]]:
        raw = meta.get("synthetic_closes")
        return [dict(item) for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    def _replace_synthetic_close_locked(
        self,
        meta: dict,
        agent_text: str,
        *,
        expected_turn: int | None,
        expected_started: str | None,
        codex_turn_id: str | None = None,
        recover_session: str = "",
        stop_observation: dict | None = None,
        transcript_checkpoint: dict | None = None,
        ended_at: str | None = None,
        turn_started: str | None = None,
        spool_key: str | None = None,
    ) -> tuple[int, str | None, str, str, bool, dict | None] | None:
        """Replace an earlier synthetic stop_missed placeholder for the matching
        turn without touching any newer open turn or accepting duplicate stops."""
        if not agent_text.strip() or agent_text == REPLY_MISSING or recover_session or not self.chat_path.exists():
            return None
        known = meta.get("codex_turn_ids") or []
        if codex_turn_id and codex_turn_id in known:
            return None
        entries = self._synthetic_closes(meta)
        if not entries:
            return None
        idx = None
        for i in range(len(entries) - 1, -1, -1):
            entry = entries[i]
            entry_turn = int(entry.get("turn") or 0)
            entry_started = str(entry.get("started") or "")
            if expected_turn is not None:
                if entry_turn != int(expected_turn):
                    continue
                if expected_started is not None and entry_started != expected_started:
                    continue
                idx = i
                break
            if meta.get("pending_turn") is None and entry_turn == int(meta.get("message_count") or 0):
                idx = i
                break
        if idx is None:
            return None
        entry = entries[idx]
        entry_started = str(entry.get("started") or "")
        entry_started_s = _epoch(entry_started) if entry_started else 0.0
        if expected_turn is None and entry_started_s > 0.0:
            for raw_ts in (
                turn_started,
                ended_at,
                stop_observation.get("at") if isinstance(stop_observation, dict) else None,
            ):
                if not raw_ts:
                    continue
                ts_s = _epoch(str(raw_ts))
                if ts_s > 0.0 and ts_s < entry_started_s:
                    return None
        if codex_turn_id == "":
            entry_user = str(entry.get("user_text") or "")
            pair = _codex_turn_pair(entry_user, agent_text)
            if any(s.get("pair") == pair for s in _recent_codex_stops(meta, shared.now_epoch())):
                return None
        placeholder = str(entry.get("placeholder") or "")
        start_byte = int(entry.get("start_byte") or 0)
        end_byte = int(entry.get("end_byte") or 0)
        placeholder_bytes = placeholder.replace("\n", os.linesep).encode("utf-8")
        raw = self.chat_path.read_bytes()
        if not placeholder_bytes or start_byte < 0 or end_byte > len(raw) or raw[start_byte:end_byte] != placeholder_bytes:
            return None
        replacement = f"**Agent**: {escape_content(agent_text.rstrip())}\n"
        replacement_bytes = replacement.replace("\n", os.linesep).encode("utf-8")
        new_raw = raw[:start_byte] + replacement_bytes + raw[end_byte:]
        delta = len(replacement_bytes) - (end_byte - start_byte)

        fd, tmp = tempfile.mkstemp(dir=self.folder, suffix=".chat.tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(new_raw)
                fh.flush()
                os.fsync(fh.fileno())
            _replace(tmp, self.chat_path)
            shared.sync_directory(self.folder)
        finally:
            Path(tmp).unlink(missing_ok=True)
        meta["chat_bytes"] = len(new_raw)
        self._shift_quote_index(end_byte=end_byte, delta=delta)

        remaining: list[dict[str, Any]] = []
        for i, item in enumerate(entries):
            if i == idx:
                continue
            if int(item.get("start_byte") or 0) >= end_byte:
                item = {
                    **item,
                    "start_byte": int(item["start_byte"]) + delta,
                    "end_byte": int(item["end_byte"]) + delta,
                }
            remaining.append(item)
        if remaining:
            meta["synthetic_closes"] = remaining[-shared.TURN_HISTORY:]
        else:
            meta.pop("synthetic_closes", None)

        turn = int(entry["turn"])
        started = str(entry.get("started") or "") or None
        user_text = str(entry.get("user_text") or "")
        quiet = bool(entry.get("quiet", False))
        ping = bool(entry.get("ping", False))
        before = entry.get("before")
        if not ping and len(replacement_bytes) > 0:
            self._record_quote_index(
                turn=turn, role="agent", offset=start_byte, length=len(replacement_bytes),
                text=agent_text,
            )
        if stop_observation is not None and self.meta_path.exists():
            previous = meta.get("last_stop")
            previous_at = str(previous.get("at") or "") if isinstance(previous, dict) else ""
            if stop_observation["at"] >= previous_at:
                meta["last_stop"] = stop_observation
        if transcript_checkpoint is not None and meta.get("pending_turn") is None:
            meta["transcript_pos"] = transcript_checkpoint
            meta.pop("unanswered_pos", None)
        if codex_turn_id:
            _remember_codex_turn(meta, codex_turn_id)
        elif codex_turn_id == "":
            now = shared.now_epoch()
            stops = _recent_codex_stops(meta, now)
            stops.append({"pair": _codex_turn_pair(user_text, agent_text), "at": now})
            meta["codex_stop_pairs"] = stops[-shared.TURN_HISTORY:]
        ended_display, _, _ = _parse_stamp(ended_at)
        ended = ended_display or now_iso()
        if int(meta.get("message_count") or 0) == turn:
            if not quiet:
                meta["last_answer_at"] = ended
            if not ping:
                meta["last_active"] = ended
        closed_tuple = (turn, started, ended, str(meta.get("cwd") or ""), ping, before)
        markup = (turn, user_text, agent_text, quiet, bool(meta.get("helper")), False)
        self._remember_spool_key(meta, spool_key)
        self._set_spooled_finishing(meta, spool_key, closed_tuple, markup)
        _atomic_write_json(self.meta_path, meta)
        self._last_closed_markup = markup
        return closed_tuple

    @_with_meta_lock
    def _close_turn(self, agent_text: str, *, close_if_missing: bool,
                    continuation: bool = False, codex_turn_id: str | None = None,
                    transcript: str | None = None, recover_session: str = "", touched_work: bool = False,
                    stop_observation: dict | None = None, transcript_checkpoint: dict | None = None,
                    ended_at: str | None = None, turn_started: str | None = None,
                    expected_turn: int | None = None, expected_started: str | None = None,
                    synthetic_reason: str = "",
                    ) -> tuple[int, str | None, str, str, bool, dict | None] | None:
        """The answer into chat.md and the turn out of meta.json, under the
        lock. Answers what the stamps need, or None when nothing closed."""
        if self._has_pending_spool():
            raise TimeoutError("older spooled capture events are still pending")
        return self._close_turn_locked(
            self._take_origin(), agent_text,
            close_if_missing=close_if_missing, continuation=continuation,
            codex_turn_id=codex_turn_id, transcript=transcript,
            recover_session=recover_session, touched_work=touched_work,
            stop_observation=stop_observation, transcript_checkpoint=transcript_checkpoint,
            ended_at=ended_at, turn_started=turn_started,
            expected_turn=expected_turn,
            expected_started=expected_started,
            synthetic_reason=synthetic_reason,
        )

    def _close_turn_locked(self, meta: dict, agent_text: str, *, close_if_missing: bool,
                           continuation: bool = False, codex_turn_id: str | None = None,
                           transcript: str | None = None, recover_session: str = "", touched_work: bool = False,
                           stop_observation: dict | None = None, transcript_checkpoint: dict | None = None,
                           ended_at: str | None = None, turn_started: str | None = None,
                           spool_key: str | None = None,
                           expected_turn: int | None = None, expected_started: str | None = None,
                           synthetic_reason: str = "",
                           ) -> tuple[int, str | None, str, str, bool, dict | None] | None:
        if not synthetic_reason:
            replaced = self._replace_synthetic_close_locked(
                meta, agent_text,
                expected_turn=expected_turn,
                expected_started=expected_started,
                codex_turn_id=codex_turn_id,
                recover_session=recover_session,
                stop_observation=stop_observation,
                transcript_checkpoint=transcript_checkpoint,
                ended_at=ended_at,
                turn_started=turn_started,
                spool_key=spool_key,
            )
            if replaced is not None:
                return replaced
        if expected_turn is not None:
            cur_turn = meta.get("pending_turn")
            if cur_turn is None or int(cur_turn) != int(expected_turn):
                return None
        if expected_started is not None:
            if str(meta.get("pending_started") or "") != expected_started:
                return None
        known = meta.get("codex_turn_ids") or []
        if recover_session:
            last_stop = meta.get("last_stop") or {}
            if (not transcript or not known or not last_stop.get("found_text")
                    or meta.get("pending_session_ref") != recover_session
                    or (meta.get("transcript_pos") or {}).get("path") != transcript
                    or last_stop.get("at", "") < meta.get("pending_started", "")):
                return None
            codex_turn_id, agent_text = _pending_codex_answer(meta, transcript, completed=True)
            if not codex_turn_id or codex_turn_id not in known:
                return None
        elif codex_turn_id and codex_turn_id in known:
            if (not transcript or not agent_text.strip() or
                    _pending_codex_answer(meta, transcript, completed=False) != (codex_turn_id, agent_text.strip())):
                return None
        if not agent_text.strip():
            if not close_if_missing:
                return None
            agent_text = REPLY_MISSING
        observed = False
        if stop_observation is not None and self.meta_path.exists():
            previous = meta.get("last_stop")
            previous_at = str(previous.get("at") or "") if isinstance(previous, dict) else ""
            if stop_observation["at"] >= previous_at:
                meta["last_stop"] = stop_observation
                observed = True
        # Commit the source cursor with the Markdown boundary; a rejected
        # or interrupted write leaves both at the last acknowledged turn.
        if transcript_checkpoint is not None:
            meta["transcript_pos"] = transcript_checkpoint
            meta.pop("unanswered_pos", None)
        turn = meta.pop("pending_turn", None)
        inflight = meta.get("inflight_prompt")
        if (isinstance(inflight, dict) and isinstance(inflight.get("turn"), int)
                and int(meta.get("message_count") or 0) >= inflight["turn"]):
            meta.pop("inflight_prompt", None)
        if turn is None:
            continued = (
                self._continue_turn(agent_text, meta, ended_at=ended_at, spool_key=spool_key)
                if continuation and agent_text != REPLY_MISSING else None
            )
            if continued is None and observed:
                self._remember_spool_key(meta, spool_key)
                self._write_stop_observation(meta)
            return continued
        user_text = str(meta.pop("pending_user_text", None) or "")
        meta.pop("pending_operator", None)
        meta.pop("pending_session_ref", None)
        meta.pop("pending_claude_pos", None)
        meta.pop("pending_codex_pos", None)
        started = meta.pop("pending_started", None)
        before = meta.pop("pending_dirty", None)
        ping = bool(meta.pop("pending_ping", False))
        quiet = bool(meta.pop("pending_quiet", False))
        if not meta.pop("pending_chat_gap", False):
            before_bytes = int(meta["chat_bytes"]) if meta.get("chat_bytes") is not None else self._chat_size()
            agent_line = f"**Agent**: {escape_content(agent_text.rstrip())}\n"
            wrote = self._append(meta, turn, agent_line, following=bool(meta.get("usage_deferred")))
            after_bytes = int(meta.get("chat_bytes") or self._chat_size())
            if wrote is not None and not ping and not synthetic_reason and agent_text != REPLY_MISSING and after_bytes > before_bytes:
                self._record_quote_index(
                    turn=int(turn), role="agent", offset=before_bytes, length=after_bytes - before_bytes,
                    text=agent_text,
                )
            if wrote is None and meta.pop("usage_deferred", None):
                self._gap(meta, turn, "deferred exchanges", "answer boundary is ambiguous")
            elif wrote is not None and synthetic_reason:
                end_byte = int(meta.get("chat_bytes", self._chat_size()))
                start_byte = end_byte - len(agent_line.replace("\n", os.linesep).encode("utf-8"))
                entries = self._synthetic_closes(meta)
                entries.append({
                    "turn": int(turn),
                    "started": str(started or ""),
                    "user_text": user_text,
                    "quiet": quiet,
                    "ping": ping,
                    "before": before,
                    "start_byte": start_byte,
                    "end_byte": end_byte,
                    "placeholder": agent_line,
                    "reason": synthetic_reason,
                })
                meta["synthetic_closes"] = entries[-shared.TURN_HISTORY:]
        if codex_turn_id:
            _remember_codex_turn(meta, codex_turn_id)
        elif codex_turn_id == "" and agent_text != REPLY_MISSING:
            now = shared.now_epoch()
            stops = _recent_codex_stops(meta, now)
            stops.append({"pair": _codex_turn_pair(user_text, agent_text), "at": now})
            meta["codex_stop_pairs"] = stops[-shared.TURN_HISTORY:]
        self._flush_deferred(meta)
        ended_display, _, _ = _parse_stamp(ended_at)
        ended = ended_display or now_iso()
        if not quiet:
            meta["last_answer_at"] = ended
        if ping:
            meta["last_ping_turn"] = turn
        else:
            meta["last_active"] = ended
        logs = ["turns"]
        if not ping and (meta.get("cwd") or touched_work):
            logs.append("work")
        meta.setdefault("capture_stamps", []).append({"turn": turn, "logs": logs})
        closed_tuple = (int(turn), started, ended, str(meta.get("cwd") or ""), ping, before)
        markup = (int(turn), user_text, agent_text, quiet, bool(meta.get("helper")), False)
        self._remember_spool_key(meta, spool_key)
        self._set_spooled_finishing(meta, spool_key, closed_tuple, markup)
        _atomic_write_json(self.meta_path, meta)
        self._last_closed_markup = markup
        return closed_tuple

    def _continue_turn(
        self, agent_text: str, meta: dict, *, ended_at: str | None = None, spool_key: str | None = None,
    ) -> tuple[int, str | None, str, str, bool, dict | None] | None:
        """The reply after the tool woke the agent (no prompt, no pending
        turn): appended to the last turn's answer in chat.md, once per text
        (a Stop that comes again for the same reply adds nothing)."""
        turn = int(meta.get("message_count") or 0)
        if turn <= 0 or not self.chat_path.exists():
            return None
        fp = hashlib.sha256(agent_text.strip().encode("utf-8", "replace")).hexdigest()[:16]
        if meta.get("continued_fp") == fp:
            return None
        ping = turn == meta.get("last_ping_turn")
        started = str(meta.get("last_answer_at") or meta.get("last_active") or "") or None
        before_bytes = int(meta["chat_bytes"]) if meta.get("chat_bytes") is not None else self._chat_size()
        wrote_cont = self._append(meta, turn, f"\n{escape_content(agent_text.rstrip())}\n")
        after_bytes = int(meta.get("chat_bytes") or self._chat_size())
        if wrote_cont is not None and not ping and agent_text != REPLY_MISSING and after_bytes > before_bytes:
            self._record_quote_index(
                turn=int(turn), role="agent", offset=before_bytes, length=after_bytes - before_bytes,
                text=agent_text,
            )
        ended_display, _, _ = _parse_stamp(ended_at)
        ended = ended_display or now_iso()
        meta["continued_fp"] = fp
        meta["last_answer_at"] = ended
        if not ping:
            meta["last_active"] = ended
        closed_tuple = (turn, started, ended, str(meta.get("cwd") or ""), ping, None)
        markup = (turn, "", agent_text, False, bool(meta.get("helper")), True)
        self._remember_spool_key(meta, spool_key)
        self._set_spooled_finishing(meta, spool_key, closed_tuple, markup)
        _atomic_write_json(self.meta_path, meta)
        self._last_closed_markup = markup
        return closed_tuple

    # -- chat memory (#u / #m / #a micro-markup and [SP Memory] reminders) ---

    def _pop_closed_markup(self) -> tuple[int, str, str, bool, bool, bool] | None:
        item = self._last_closed_markup
        self._last_closed_markup = None
        return item

    def _memory_state(self, agent_id: str = "") -> str:
        """Return ``'on' | 'off' | 'unknown'`` via ``resolve_chat_memory_state``."""
        if chatmarkup is None:
            return "off"
        try:
            st = chatmarkup.resolve_chat_memory_state(
                self.data_root, project=self.project, agent_id=agent_id or self.agent_name,
            )
            val = str(st.get("state") or "")
            if val in ("on", "off", "unknown"):
                return val
            return "on" if st.get("enabled") else "off"
        except Exception as exc:  # noqa: BLE001 — capture must never break the tool
            self._lost("chat memory settings not read", exc)
            return "unknown"

    def _memory_enabled(self) -> bool:
        return self._memory_state() == "on"

    def apply_carry_brief_gate(self, signals: dict) -> None:
        """Suppress both `_briefs_owed` and `_COMMANDS['carry-brief']` notices when chat memory state is `'on'`.

        Never drops the `#carry-brief` mark itself from chat.md or marks.csv.
        """
        if self._memory_state() == "on":
            signals["briefs_owed"] = []
            signals["suppress_carry_brief"] = True
        else:
            signals.pop("suppress_carry_brief", None)

    # -- Stage 2 memory: #inherit / auto_fork / unified compact restore / Stop bypass --

    def last_turn_number(self) -> int:
        try:
            meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
            return max(0, int(meta.get("message_count") or 0))
        except (OSError, ValueError, TypeError):
            return 0

    def _memory_dir(self) -> Path:
        dirname = getattr(chatmarkup, "MEMORY_DIRNAME", "memory") if chatmarkup is not None else "memory"
        return self.folder / dirname

    def _pending_restore_path(self) -> Path:
        return self._memory_dir() / MEMORY_RESTORE_FILENAME

    def _restore_lock(self):
        # Refuse before creating a lock file, then re-read under the lock for races.
        self._read_pending_restore_doc()
        mem_dir = self._memory_dir()
        mem_dir.mkdir(parents=True, exist_ok=True)
        return shared.locked(mem_dir / MEMORY_RESTORE_LOCK_STEM, timeout_s=self._lock_timeout())

    def _read_pending_restore_doc(self) -> dict[str, Any]:
        return shared.read_restore_doc(self._pending_restore_path())

    def _write_pending_restore_doc(self, doc: dict[str, Any]) -> None:
        path = self._pending_restore_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if chatmarkup is not None and hasattr(chatmarkup, "atomic_write_json"):
            chatmarkup.atomic_write_json(path, doc)
        else:
            _atomic_write_json(path, doc)

    def _has_pending_restore_file(self) -> bool:
        try:
            return bool(self._read_pending_restore_doc()["pending"])
        except RestoreStateError:
            return True  # Route the damaged document through the visible failure path.

    def _post_hook(self, url: str, body: dict[str, Any], *, timeout_s: float) -> tuple[int, Any]:
        from urllib.error import HTTPError, URLError
        from urllib.request import ProxyHandler, Request, build_opener

        self._ensure_folder()
        try:
            token = _stop_token(self.folder)
        except OSError:
            return 0, None
        if not token:
            return 0, None
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = Request(
            url,
            data=raw_body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                msgs.STOP_PROOF_HEADER: msgs.stop_proof(self.data_root, token),
            },
        )
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                status = int(getattr(resp, "status", 200))
                text = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            return int(exc.code), None
        except (URLError, TimeoutError, OSError):
            return 0, None
        try:
            return status, json.loads(text)
        except ValueError:
            return status, None

    def _post_memory_endpoint(self, suffix: str, body: dict[str, Any], *, timeout_s: float) -> tuple[int, Any]:
        from urllib.parse import quote

        if chatstore is None:
            return 0, None
        url = f"{server_url()}{chatstore.CHATS_API_PREFIX}{quote(self.agent_name, safe='')}/memory/{suffix}"
        return self._post_hook(url, body, timeout_s=timeout_s)

    def _send_memory_ack(self, body: dict[str, Any]) -> None:
        if os.environ.get("SP_CHAT_SIGNAL") == "0" and not (os.environ.get("SP_PORT") or "").strip():
            return
        try:
            status, response = self._post_memory_endpoint("ack", body, timeout_s=MEMORY_ACK_HTTP_TIMEOUT_S)
            if status == 200 and body.get("kind") == "stop_observed" and isinstance(response, dict):
                hint = response.get("calibration_hint")
                if chatmarkup is not None and isinstance(hint, str) and hint:
                    chatmarkup.store_calibration_hint(self.folder, int(body["turn"]) + 1, hint)
        except Exception:  # noqa: BLE001 — best-effort ack must never break capture or delivery
            pass

    def _is_warm_fork_for_parents(self, parent_cutoffs: list[tuple[str, int]], transcript_path: str) -> bool:
        """Return True ONLY when every parent's turns ``1..up_to_turn`` are provably present
        in the active uncompressed CLI window (no compaction in transcript)."""
        if not parent_cutoffs or not transcript_path:
            return False
        tpath = Path(transcript_path)
        if not tpath.is_file():
            return False

        parent_sids: dict[str, set[str]] = {}
        for pid, _cutoff in parent_cutoffs:
            sids = _known_session_ids_for_agent(self.data_root, pid)
            if not sids:
                return False
            parent_sids[pid] = sids

        copied_human_by_sid: dict[str, int] = {}
        copied_uuids_by_sid: dict[str, list[str]] = {}
        try:
            with open(tpath, "rb") as fh:
                for raw in fh:
                    try:
                        rec = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    if shared.is_compact(rec) or rec.get("subtype") == "compact_boundary":
                        return False
                    fork = rec.get("forkedFrom")
                    if not isinstance(fork, dict):
                        continue
                    fsid = str(fork.get("sessionId") or "").strip()
                    if not fsid:
                        continue
                    mu = str(fork.get("messageUuid") or "").strip()
                    if mu:
                        copied_uuids_by_sid.setdefault(fsid, []).append(mu)
                    if rec.get("type") == "user" and not rec.get("isSidechain"):
                        copied_human_by_sid[fsid] = copied_human_by_sid.get(fsid, 0) + 1
        except OSError:
            return False

        for pid, cutoff in parent_cutoffs:
            matched_sid = next((sid for sid in parent_sids[pid] if sid in copied_human_by_sid or sid in copied_uuids_by_sid), "")
            if not matched_sid:
                return False
            # Provable warm window: either copied human turns cover 1..cutoff, or messageUuid maps to >= cutoff.
            if copied_human_by_sid.get(matched_sid, 0) >= cutoff:
                continue
            uuids = copied_uuids_by_sid.get(matched_sid) or []
            mapped = _map_parent_message_uuid_to_turn(
                self.data_root, pid, matched_sid, uuids[-1] if uuids else "", sibling_dir=tpath.parent,
            )
            if mapped is None or mapped < cutoff:
                return False
        return True

    def apply_inherit_commands(
        self,
        user_text: str,
        *,
        turn_number: int,
        spool_event: str = "",
        session_ref: str = "",
        transcript_path: str = "",
        quote_spans: tuple[tuple[int, int], ...] = (),
    ) -> list[str]:
        """Parse and execute ``#inherit`` and ``#inherit-off`` operator commands on this turn."""
        if not user_text or not shared.operator_wrote(user_text):
            return []
        parsed_cmds = _parse_inherit_commands(user_text, quote_spans=quote_spans)
        if not parsed_cmds:
            return []

        if lineage_mod is None:
            return [f"[slightly-parallel] #{parsed_cmds[0][0]} not applied: lineage module unavailable. Memory not transferred."]
        try:
            self._read_pending_restore_doc()
        except RestoreStateError:
            return [_RESTORE_CORRUPT]

        # Distinct queued prompts may have the same estimated turn under a busy meta lock.
        command_prefix = f"spool:{spool_event}" if spool_event else f"{self.agent_name}#{int(turn_number)}"
        commands: list[tuple[str, list[tuple[str, int | None]], str]] = []
        for idx, (kind, tokens, error) in enumerate(parsed_cmds):
            if error:
                return [f"[slightly-parallel] #{kind} refused — {error} (no changes written). Memory not transferred."]
            specs = _parse_inherit_token_specs(tokens) if tokens else []
            commands.append((kind, specs, f"{command_prefix}:{idx}"))
        try:
            lineage_doc = lineage_mod.apply_inherit_turn(self.data_root, self.agent_name, self.project, commands)
        except Exception as exc:  # noqa: BLE001
            detail = str(exc)
            if not detail.startswith("#inherit"):
                detail = f"#{commands[0][0]} refused — {detail}"
            return [f"[slightly-parallel] {detail} (no changes written). Memory not transferred."]

        notices: list[str] = []
        requested: dict[str, str] = {}
        for cmd_kind, specs, command_key in commands:
            if cmd_kind == "inherit-off":
                target_parent = specs[0][0] if specs else None
                if target_parent:
                    notices.append(
                        f"[slightly-parallel] #inherit-off — removed {target_parent} from inherited_from and suppressed auto-fork."
                    )
                else:
                    notices.append(
                        "[slightly-parallel] #inherit-off — cleared inherited_from and suppressed auto-fork."
                    )
                if target_parent:
                    requested.pop(target_parent, None)
                else:
                    requested.clear()
            else:
                for pid, _ in specs:
                    requested[pid] = command_key
        if not requested:
            return notices
        command_key = next(iter(requested.values()))
        by_chat = {e["chat"]: e["up_to_turn"] for e in lineage_doc["inherited_from"]}
        linked_pairs = [(pid, by_chat[pid]) for pid in requested]
        summary = ", ".join(f"{pid}:{cutoff}" for pid, cutoff in linked_pairs)
        mem_state = self._memory_state()
        available = []
        states = {pid: self._memory_state(pid) for pid in requested}
        for pid, cutoff in linked_pairs:
            if states[pid] == "off":
                notices.append(
                    f"[slightly-parallel] #inherit — linked {pid}:{cutoff}. Memory not transferred from {pid}: "
                    "parent chat memory is off (state=off)."
                )
            else:
                if states[pid] == "unknown":
                    notices.append(f"[slightly-parallel] #inherit — memory not transferred: chat memory state is unknown for {pid}.")
                available.append((pid, cutoff))

        if any(len(e["frozen_edges"]) > 1 for e in lineage_doc["inherited_from"]):
            blocked: dict[str, str] = {}

            def enabled(cid: str, folder: Path | None) -> bool:
                if folder is None:
                    return False
                if cid not in states:
                    states[cid] = self._memory_state(cid)
                return states[cid] == "on"

            try:
                lineage_mod.resolve_effective_cutoffs(
                    self.data_root, reader_chat=self.agent_name, reader_project=self.project,
                    allow_source=enabled, blocked_paths=blocked,
                )
            except (OSError, ValueError, lineage_mod.chatmarkup_core.MemoryStorageError):
                notices.append("[slightly-parallel] #inherit — could not verify ancestor paths after linking.")
            for cid, state in states.items():
                if cid in requested or state == "on":
                    continue
                why = "память чата выключена" if state == "off" else f"memory not transferred: chat memory state is unknown for {cid}"
                notices.append(f"[slightly-parallel] #inherit — {cid} не передан: {why}")
            for ancestor, blocker in blocked.items():
                reason = (
                    f"путь идёт через чат {blocker} с выключенной памятью; унаследуй {ancestor} прямо, если он нужен"
                    if states[blocker] == "off" else f"memory not transferred: chat memory state is unknown for {blocker}"
                )
                notices.append(f"[slightly-parallel] #inherit — {ancestor} не передан: {reason}")
        if mem_state == "off":
            notices.append(
                f"[slightly-parallel] #inherit — linked {summary} (memory not transferred because this chat memory is off; enable #memory to inject context)."
            )
            return notices
        if not available:
            return notices
        if mem_state == "on" and self._is_warm_fork_for_parents(available, transcript_path):
            notices.append(
                f"[slightly-parallel] #inherit — linked {summary} (memory not transferred: warm fork window already holds parent turns; memory_context applies on next compaction)."
            )
            return notices

        # Cold handover (or unknown memory state): persist durable handover debt before HTTP!
        notices.append(f"[slightly-parallel] #inherit — linked {summary}.")
        try:
            self.enqueue_memory_restore(
                delivery_key=[session_ref or self.agent_name, f"handover:{command_key}"],
                entry_mode="handover",
                source_tool="hook_handover",
                session_id=session_ref or self.agent_name,
                boundary_key=f"handover:{command_key}",
                compact_at=shared.now_epoch(),
                turn=int(turn_number) if int(turn_number) > 0 else None,
                after_turn=None,
            )
        except RestoreStateError:
            notices.append(_RESTORE_CORRUPT)
        return notices

    def maybe_auto_fork(self, transcript_path: str, *, session_id: str = "", deliver: bool = True) -> str:
        """Check a Claude session once. An empty saved result also means checked."""
        if not transcript_path or lineage_mod is None or chatmarkup is None or not self._memory_enabled() or self.is_helper():
            return ""
        key = session_id or self.agent_name
        path = self._memory_dir() / "auto_fork.json"
        lock_stem = path.with_suffix("")
        try:
            self._ensure_folder()
            if path.parent.is_symlink() or shared.lock_path(lock_stem).is_symlink():
                return ""
            path.parent.mkdir(exist_ok=True)
            # A dedicated lock serializes concurrent prompts without holding the meta lock over I/O.
            with shared.locked(lock_stem, timeout_s=self._lock_timeout()) as held:
                if not held or path.is_symlink():
                    return ""
                results = chatmarkup.read_json_strict(path)
                if key in results:
                    notice = results[key]
                    if not deliver or not isinstance(notice, str) or not notice:
                        return ""
                    # A deferred confirmation can outlive its link (e.g. #inherit-off).
                    prefix = "[slightly-parallel] auto-fork — linked "
                    if notice.startswith(prefix):
                        links = lineage_mod.read_lineage_strict(self.folder)["inherited_from"]
                        if not any(e["source"] == "auto_fork" and notice.startswith(
                            f"{prefix}{e['chat']}:{e['up_to_turn']}."
                        ) for e in links):
                            notice = ""
                else:
                    transcript = Path(transcript_path)
                    if not transcript.is_file():
                        return ""
                    notice = self._check_auto_fork(transcript, session_id)
                    if notice is None:  # Claude may not have flushed any messages yet.
                        return ""
                results[key] = "" if deliver else notice
                _atomic_write_json(path, results)
                return notice if deliver else ""
        except (OSError, ValueError, RecursionError, TypeError, AttributeError,
                chatmarkup.MemoryStorageError, lineage_mod.chatmarkup_core.MemoryStorageError) as exc:
            self._lost("auto-fork check unavailable", exc)
            return ""

    def _check_auto_fork(self, tpath: Path, session_id: str) -> str | None:
        """Copied records share a parent session, with a distinct UUID per message."""
        def skipped(reason: str) -> str:
            return f"[slightly-parallel] auto-fork skipped {reason}. Memory not transferred."

        if not hasattr(shared, "claude_fork_parent"):
            return None  # Mid-upgrade: leave the session unchecked for the next prompt.
        probe = shared.claude_fork_parent(
            tpath, session_id, prefix_bytes=AUTO_FORK_PREFIX_BYTES, copy_bytes=AUTO_FORK_COPY_BYTES,
            max_rows=AUTO_FORK_COPY_ROWS, max_lines=AUTO_FORK_MAX_PHYSICAL_LINES,
        )
        if probe is None:
            return None
        parent_sid, msg_uuid, problem = probe.parent_sid, probe.msg_uuid, probe.problem
        if not parent_sid:
            return skipped(f"because {problem}") if problem else ""

        try:
            cur_lineage = lineage_mod.read_lineage_strict(self.folder)
            suppressed = set(cur_lineage.get("suppressed_auto_forks") or [])
            if "*" in suppressed:
                return skipped("because #inherit-off suppressed all parents")
            candidates = [c for c in _resolve_agents_by_session_id(self.data_root, parent_sid) if c != self.agent_name]
            if len(candidates) != 1:
                return skipped("because the session did not map uniquely to one parent chat")
            parent_id = candidates[0]
            if parent_id in suppressed:
                return skipped(f"for {parent_id} because #inherit-off suppressed this parent")
            if any(e["chat"] == parent_id for e in cur_lineage["inherited_from"]):
                return skipped(f"for {parent_id} because the parent is already linked")
            if problem:
                return skipped(f"for {parent_id} because {problem} — run #inherit {parent_id}:<turn>")
            if not msg_uuid:
                return skipped(f"for {parent_id} (forkedFrom has no messageUuid) — run #inherit {parent_id}:<turn>")
            mapped_turn = _map_parent_message_uuid_to_turn(
                self.data_root, parent_id, parent_sid, msg_uuid, sibling_dir=tpath.parent, retry_io=True,
            )
            if mapped_turn is None:
                return skipped(f"for {parent_id} (could not map messageUuid to a completed turn) — run #inherit {parent_id}:<turn>")
            self._ensure_folder()
            result = lineage_mod.apply_inherit(
                self.data_root, self_agent_id=self.agent_name, self_project=self.project,
                specs=[(parent_id, mapped_turn)], source="auto_fork",
            )
            if not result.get("applied"):
                return skipped(f"for {parent_id} because it was already linked or suppressed")
        except lineage_mod.LineageRefused as exc:
            if exc.status_code == 503 or isinstance(exc.__cause__, (OSError, lineage_mod.chatmarkup_core.MemoryStorageError)):
                raise  # No completed result: retry on the next enabled prompt.
            return skipped(f"because {exc}")

        states = [(self.agent_name, self._memory_state()), (parent_id, self._memory_state(parent_id))]
        reason = ", ".join(f"{aid} memory is {state}" for aid, state in states if state != "on")
        if not reason:
            reason = f"turns 1..{mapped_turn} in the fork window; memory_context applies after compaction"
        return f"[slightly-parallel] auto-fork — linked {parent_id}:{mapped_turn}. Memory not transferred now: {reason}."

    def enqueue_memory_restore(
        self,
        *,
        delivery_key: list[str],
        entry_mode: str,
        source_tool: str,
        session_id: str,
        boundary_key: str,
        compact_at: float | None = None,
        turn: int | None = None,
        after_turn: int | None = None,
    ) -> bool:
        """Durably record a pending restore boundary in ``memory/pending_restore.json`` under short lock."""
        self._ensure_folder()
        dk = [str(delivery_key[0]), str(delivery_key[1])]
        with self._restore_lock() as held:
            if not held:
                return False
            doc = self._read_pending_restore_doc()
            delivered_keys = {
                tuple(d.get("delivery_key") or ())
                for d in doc["delivered_boundaries"]
                if isinstance(d, dict)
            }
            if tuple(dk) in delivered_keys:
                return False
            for existing in doc["pending"]:
                if isinstance(existing, dict) and list(existing.get("delivery_key") or []) == dk:
                    return False
            doc["pending"].append({
                "delivery_key": dk,
                "entry_mode": entry_mode,
                "source_tool": source_tool,
                "session_id": session_id,
                "boundary_key": boundary_key,
                "compact_at": compact_at,
                "turn": turn,
                "after_turn": after_turn,
                "created_at": shared.now_epoch(),
                "in_flight_pid": None,
                "lease_until_ts": 0.0,
            })
            self._write_pending_restore_doc(doc)
            return True

    @_report_restore_error
    def run_pending_memory_restore(
        self,
        *,
        via: str,
        turn_number: int | None = None,
    ) -> str:
        """Execute pending durable restore(s) with PID lease (released BEFORE HTTP) and strict no-fallback.

        Collapses same-turn ``handover`` + ``compact`` debts into one ``compact`` delivery.
        """
        if self.is_helper():
            return ""
        self._last_restore_mode = ""
        self._ensure_folder()
        now = shared.now_epoch()
        chosen: dict[str, Any] | None = None
        collapsed_keys: list[list[str]] = []

        # Step A: claim lease under short local lock, then release lock BEFORE checking state or HTTP.
        with self._restore_lock() as held:
            if not held:
                return ""
            doc = self._read_pending_restore_doc()
            pending = [p for p in doc["pending"] if isinstance(p, dict)]
            if not pending:
                return ""
            # A newer boundary cannot acknowledge an older, unread packet.
            fresh = [p for p in pending if not p.get("read_id")]
            pending = fresh or [p for p in pending if p.get("read_id") == pending[0]["read_id"]]
            compact_items = [p for p in pending if p.get("entry_mode") == "compact"]
            if compact_items:
                chosen = compact_items[-1]
                collapsed_keys = [
                    list(p.get("delivery_key") or [])
                    for p in pending
                    if list(p.get("delivery_key") or []) != list(chosen.get("delivery_key") or [])
                ]
            else:
                chosen = pending[0]

            holder_pid = chosen.get("in_flight_pid")
            lease_until = float(chosen.get("lease_until_ts") or 0.0)
            if (
                isinstance(holder_pid, int)
                and not isinstance(holder_pid, bool)
                and lease_until > now
                and _pid_is_alive_other(holder_pid)
            ):
                return ""
            chosen["in_flight_pid"] = os.getpid()
            chosen["lease_until_ts"] = now + MEMORY_RESTORE_LEASE_TTL_S
            if turn_number is not None and turn_number > 0 and chosen.get("turn") is None:
                chosen["turn"] = int(turn_number)
            chosen_copy = dict(chosen)
            if chosen_copy.get("read_id"):
                collapsed_keys = [p["delivery_key"] for p in doc["pending"]
                                  if p.get("read_id") == chosen_copy["read_id"] and p != chosen]
            self._write_pending_restore_doc(doc)

        assert chosen_copy is not None
        chosen_dk = list(chosen_copy.get("delivery_key") or [])
        all_done_keys = [chosen_dk, *collapsed_keys]
        chosen_mode = str(chosen_copy.get("entry_mode") or "compact")
        chosen_compact_at = chosen_copy.get("compact_at")

        def _release_lease_keep_debt(read_id: str = "") -> bool:
            with self._restore_lock() as held2:
                if not held2:
                    return False
                doc2 = self._read_pending_restore_doc()
                if not any(e["delivery_key"] == chosen_dk and e.get("in_flight_pid") == os.getpid()
                           and e["lease_until_ts"] == chosen_copy["lease_until_ts"] for e in doc2["pending"]):
                    return False
                for entry in doc2["pending"]:
                    if read_id and entry["delivery_key"] in all_done_keys:
                        entry["read_id"] = read_id
                        if not chosen_copy.get("read_id") or now >= chosen_copy.get("refresh_at", 0):
                            entry["refresh_at"] = now + MEMORY_LINK_REFRESH_S
                    if entry["delivery_key"] == chosen_dk:
                        entry["in_flight_pid"] = None
                        entry["lease_until_ts"] = 0.0
                self._write_pending_restore_doc(doc2)
                return True

        def _mark_delivered(read_id: str) -> None:
            with self._restore_lock() as held2:
                if held2:
                    doc2 = self._read_pending_restore_doc()
                    shared.finish_restore(doc2, all_done_keys, read_id)
                    self._write_pending_restore_doc(doc2)

        # Step B: resolve 3-state memory state (lock is NOT held!).
        if chosen_mode == "compact" and not chosen_copy.get("read_id"):
            self._guide_pending = False
            self._set_guide_told(False)
        mem_state = self._memory_state()
        if mem_state == "off":
            text = "[slightly-parallel] #inherit — memory not transferred: this chat memory is off."
            if chosen_mode == "compact":
                if any(r.get("delivery_key") == chosen_dk and r.get("restore_id") == chosen_copy.get("read_id")
                       for r in shared.carried_deliveries(self.folder)):
                    _mark_delivered("")
                    return ""
                text = self.give_back_carried(via, chosen_compact_at, delivery_key=chosen_dk)
                self._last_restore_mode = "compact" if text else ""
                if not self._empty_carry_recorded:
                    _release_lease_keep_debt()
                    if self._carry_ack is not None:
                        self._carry_ack[1].update(restore_keys=all_done_keys, restore_id=chosen_copy.get("read_id"))
                    return text
            _mark_delivered("")
            return text

        if mem_state != "on":
            # state == "unknown": keep durable debt, release lease, NEVER call give_back_carried!
            _release_lease_keep_debt()
            return MEMORY_RESTORE_FAILED_NOTICE + " Memory not transferred: memory state unknown."

        req_body: dict[str, Any] = {
            "agent_id": self.agent_name,
            "caller_chat": self.agent_name,
            "project": self.project,
            "entry_mode": chosen_mode,
            "source_tool": str(chosen_copy.get("source_tool") or "hook_compact"),
            "delivery_key": chosen_dk,
            "session_id": str(chosen_copy.get("session_id") or ""),
        }
        raw_turn = chosen_copy.get("turn")
        raw_after = chosen_copy.get("after_turn")
        if isinstance(raw_turn, int) and not isinstance(raw_turn, bool) and raw_turn >= 1:
            req_body["turn"] = raw_turn
        elif isinstance(raw_after, int) and not isinstance(raw_after, bool) and raw_after >= 0:
            req_body["after_turn"] = raw_after

        if chosen_copy.get("read_id") and now < chosen_copy.get("refresh_at", 0) <= now + MEMORY_LINK_REFRESH_S:
            resp_data = {"read_id": chosen_copy["read_id"]}
            status = 200
        else:
            status, resp_data = self._post_memory_endpoint("context", req_body, timeout_s=MEMORY_RESTORE_HTTP_TIMEOUT_S)
        read_id = resp_data.get("read_id") if isinstance(resp_data, dict) else None
        if status != 200 or not shared.valid_restore_id(read_id):
            _release_lease_keep_debt()
            reason = "invalid response" if status == 200 else f"HTTP {status}" if status else "connection failed"
            return f"{MEMORY_RESTORE_FAILED_NOTICE} Memory not transferred ({chosen_mode}): {reason}."

        assert isinstance(read_id, str)
        if not _release_lease_keep_debt(read_id):
            return MEMORY_RESTORE_FAILED_NOTICE + " Restore checkpoint busy."
        self._last_restore_mode = chosen_mode if not chosen_copy.get("read_id") else ""
        return (
            f"[slightly-parallel] Memory ready ({chosen_mode}). [SP read_id: {read_id}] "
            f'Call chat_memory {{"read_id":"{read_id}"}} now. Follow next_cursor with cursor until complete.'
        )

    @_report_restore_error
    def handle_compaction_restore(
        self,
        *,
        via: str,
        session_id: str = "",
        transcript_path: str = "",
        event_id: str = "",
        after_turn: int | None = None,
        turn_number: int | None = None,
    ) -> str:
        """Unified entry point for ``SessionStart(compact)`` and transcript compaction detection."""
        self._last_restore_mode = ""
        if self.is_helper():
            return ""
        # Legacy fast-path when memory is validly OFF and there is no pre-existing pending debt:
        # preserves exact give_back_carried / compactions_due behavior without creating memory/ files,
        # while honoring boundaries already delivered under memory ON (e.g. after on -> off).
        mem_state = self._memory_state()
        sid = (session_id or self.agent_name).strip()
        meta = self._load_meta()
        bounds, scan = _scan_compacts(transcript_path, sid, meta)
        previous = meta.get("compact_scan")

        def checkpoint() -> None:
            if not scan or previous == scan or not self.meta_path.exists():
                return
            # This is a disposable cursor. A busy capture lock only costs a repeat scan.
            try:
                with self._meta_lock(timeout_s=0):
                    current = json.loads(self.meta_path.read_text(encoding="utf-8"))
                    if isinstance(current, dict) and current.get("compact_scan") == previous:
                        current["compact_scan"] = scan
                        _atomic_write_json(self.meta_path, current)
            except (OSError, ValueError, RecursionError):
                return

        stop_keys = _stop_boundaries(meta, sid, transcript_path)
        if via == "session-start" and not bounds and not event_id.strip():
            last = scan.get("last")
            if isinstance(last, (list, tuple)) and len(last) == 2 and isinstance(last[0], str) and type(last[1]) in (float, int):
                bounds = [(last[0], last[1])]
            elif stop_keys:
                bounds = stop_keys[-1:]
        if mem_state == "off" and not self._has_pending_restore_file():
            if not bounds and via != "session-start":
                bounds = stop_keys[-1:]
            if not bounds:
                checkpoint()
            boundary = bounds[-1][0] if bounds else f"event:{event_id.strip()}" if event_id.strip() else ""
            if boundary:
                key = [sid, boundary]
                already_sent = any(
                    r.get("delivery_key") == key for r in shared.carried_deliveries(self.folder)
                    if isinstance(r, dict)
                ) or any(
                    d.get("delivery_key") == key for d in self._read_pending_restore_doc().get("delivered_boundaries") or []
                    if isinstance(d, dict)
                )
                if not already_sent:
                    at = bounds[-1][1] if bounds else shared.now_epoch()
                    text = self.give_back_carried(via, at, delivery_key=key)
                    if text:
                        self._last_restore_mode = "compact"
                    elif self._empty_carry_recorded:
                        checkpoint()
                    return text
                checkpoint()
                if via == "session-start":
                    return ""
            # Session metadata alone can be created by a role refresh before any captured turn.
            if via == "session-start" and not after_turn and not self.chat_path.is_file():
                return ""
            due = [shared.now_epoch()] if via == "session-start" else self.compactions_due()
            if due:
                text = self.give_back_carried(via, due[-1])
                if text:
                    self._last_restore_mode = "compact"
                return text
            return ""

        # Boundaries already delivered via legacy give_back_carried while memory was OFF must NOT re-fire
        # when the operator later switches memory from OFF -> ON!
        legacy_served_until = max(
            (
                float(r["at_epoch"])
                for r in shared.carried_deliveries(self.folder)
                if isinstance(r, dict)
                and r.get("source") != "memory_context"
                and isinstance(r.get("at_epoch"), (int, float))
                and not isinstance(r.get("at_epoch"), bool)
            ),
            default=0.0,
        )

        boundaries = bounds
        if via != "session-start" and legacy_served_until > 0.0:
            boundaries = [(bk, cat) for bk, cat in boundaries if cat > legacy_served_until + 1.0]

        def queue(**fields: Any) -> None:
            if self.enqueue_memory_restore(**fields):
                return
            doc = self._read_pending_restore_doc()
            if not any(d["delivery_key"] == fields["delivery_key"] for d in doc["pending"] + doc["delivered_boundaries"]):
                raise TimeoutError("restore checkpoint busy")

        if via == "session-start":
            if boundaries:
                bkey, compact_at = boundaries[-1]
            elif event_id.strip():
                bkey, compact_at = f"event:{event_id.strip()}", shared.now_epoch()
            else:
                now_ts = shared.now_epoch()
                bkey, compact_at = f"session_start:{time.time_ns()}", now_ts
            queue(
                delivery_key=[sid, bkey],
                entry_mode="compact",
                source_tool="hook_compact",
                session_id=sid,
                boundary_key=bkey,
                compact_at=compact_at,
                turn=turn_number,
                after_turn=after_turn if turn_number is None else None,
            )
        else:
            # Prompt path: detect any new transcript boundaries AND meta carry_compacts (even without Stop / pos == 0).
            meta_ts = [
                ts for ts in self._meta_compact_timestamps()
                if legacy_served_until <= 0.0 or ts > legacy_served_until + 1.0
            ]
            if meta_ts:
                all_tr = boundaries + stop_keys
                checkpoints = self._read_pending_restore_doc()
                known_ts = [
                    float(d["compact_at"])
                    for d in checkpoints["delivered_boundaries"] + checkpoints["pending"]
                    if isinstance(d, dict) and isinstance(d.get("compact_at"), (int, float))
                ]
                seen_bkeys = {bk for bk, _ in boundaries}
                for ts in meta_ts:
                    matches = [pair for pair in all_tr if pair[1] == ts]
                    for matched in matches:
                        if matched[0] not in seen_bkeys:
                            seen_bkeys.add(matched[0])
                            boundaries.append(matched)
                    if not matches and ts not in known_ts:
                        fallback_key = f"ts:{ts:.6f}"
                        if fallback_key not in seen_bkeys:
                            seen_bkeys.add(fallback_key)
                            boundaries.append((fallback_key, ts))
            for bkey, compact_at in boundaries:
                queue(
                    delivery_key=[sid, bkey],
                    entry_mode="compact",
                    source_tool="hook_compact",
                    session_id=sid,
                    boundary_key=bkey,
                    compact_at=compact_at,
                    turn=turn_number,
                    after_turn=after_turn if turn_number is None else None,
                )

        checkpoint()
        if not self._has_pending_restore_file():
            return ""
        return self.run_pending_memory_restore(via=via, turn_number=turn_number)

    def _meta_compact_timestamps(self) -> list[float]:
        try:
            meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(meta, dict):
            return []
        raw_compacts = meta.get("carry_compacts")
        if not isinstance(raw_compacts, list):
            return []
        return sorted({
            float(c)
            for c in raw_compacts
            if type(c) in (int, float) and 0 <= c <= sys.float_info.max
        })

    def request_calibration_hint(self) -> None:
        """Opt in to Stop hints only after a real turn, outside transcript and metadata locks."""
        if not getattr(self, "_last_turn_closed", False) or chatmarkup is None or self.is_helper():
            return
        if chatmarkup.load_memory_settings(self.data_root).get("memory.weight_calibration_hints") is True:
            self.report_stop_bypass_reads(turn_number=self.last_turn_number(), raw_chat_targets=[])

    def report_stop_bypass_reads(self, *, turn_number: int, raw_chat_targets: list[str]) -> None:
        """Best-effort ``Stop`` hook telemetry: report foreign ``*/chats/<other>/chat.md`` reads when memory is ON."""
        if self.is_helper() or turn_number <= 0:
            return
        if self._memory_state() != "on":
            return
        foreign = [cid for cid in dict.fromkeys(str(c).strip() for c in raw_chat_targets if c) if cid != self.agent_name]
        self._send_memory_ack({
            "agent_id": self.agent_name,
            "project": self.project,
            "kind": "stop_observed",
            "turn": int(turn_number),
            "raw_chat_md_targets": foreign,
        })

    def apply_memory_tag(self, enabled: bool) -> None:
        """Persist operator ``#memory`` / ``#memory-off`` for this chat in ``settings.json["chats"][agent_id]["memory"]``."""
        try:
            shared.set_chat_feature_choice(self.data_root, self.agent_name, "memory", bool(enabled))
            self._guide_pending = False
            self._set_guide_told(False)
        except Exception as exc:  # noqa: BLE001 — capture must never break the tool
            self._lost("chat memory tag not saved", exc)

    def _turn_incoming_path(self) -> Path:
        dirname = getattr(chatmarkup, "MEMORY_DIRNAME", "memory") if chatmarkup is not None else "memory"
        return self.folder / dirname / "turn_incoming.json"

    def note_turn_incoming(self, turn_number: int, msg_ids: list[str]) -> None:
        """Persist turn-scoped incoming message ids strictly under ``memory/``
        when ``memory.enabled`` is on, never touching ``meta.json``."""
        clean = [s for s in dict.fromkeys(str(m or "") for m in msg_ids) if s]
        if not clean or turn_number <= 0 or chatmarkup is None or not self._memory_enabled():
            return
        try:
            path = self._turn_incoming_path()
            with chatmarkup.memory_lock(self.folder) as held:
                if not held:
                    return
                by_turn: dict[str, list[str]] = {}
                if path.is_file():
                    try:
                        raw = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        raw = {}
                    raw_map = raw.get("by_turn") if isinstance(raw, dict) else None
                    if isinstance(raw_map, dict):
                        for k, v in raw_map.items():
                            try:
                                k_num = int(k)
                            except (TypeError, ValueError):
                                continue
                            if k_num >= turn_number and isinstance(v, list):
                                by_turn[str(k_num)] = [str(x) for x in v if x]
                cur = list(by_turn.get(str(turn_number)) or [])
                for mid in clean:
                    if mid not in cur:
                        cur.append(mid)
                by_turn[str(turn_number)] = cur
                chatmarkup.atomic_write_json(path, {"by_turn": by_turn})
        except Exception as exc:  # noqa: BLE001 — never swallow already-claimed messages
            self._lost("chat markup incoming ids not saved", exc)

    def _read_turn_incoming(self, turn_number: int) -> list[str]:
        """Read incoming message ids recorded for ``turn_number`` without creating ``memory/``."""
        if chatmarkup is None or turn_number <= 0:
            return []
        path = self._turn_incoming_path()
        if not path.is_file():
            return []
        try:
            with chatmarkup.memory_lock(self.folder) as held:
                if not held:
                    return []
                if not path.is_file():
                    return []
                raw = json.loads(path.read_text(encoding="utf-8"))
                raw_map = raw.get("by_turn") if isinstance(raw, dict) else None
                vals = raw_map.get(str(turn_number)) if isinstance(raw_map, dict) else None
                return [str(x) for x in vals if x] if isinstance(vals, list) else []
        except Exception as exc:  # noqa: BLE001 — never fail turn capture on lookup
            self._lost("chat markup incoming ids not read", exc)
            return []

    def _set_guide_told(self, told: bool) -> None:
        """Update only an existing, readable capture checkpoint under its sidecar lock."""
        try:
            with self._meta_lock():
                meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict) or (meta.get("memory_guide_told") is True) == told:
                    return
                if told:
                    meta["memory_guide_told"] = True
                else:
                    meta.pop("memory_guide_told", None)
                _atomic_write_json(self.meta_path, meta)
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            self._lost("memory guide checkpoint unavailable", exc)

    def _memory_start_notice(self) -> str:
        if chatmarkup is None:
            return ""
        body = chatmarkup.memory_markup_guide()
        return MEMORY_START_NOTICE + (body or chatmarkup.MEMORY_GUIDE_UNAVAILABLE)

    def acknowledge_memory_guide(self) -> None:
        """Hook adapters call this only after flushing the agent-facing response."""
        if self._guide_pending:
            self._guide_pending = False
            self._set_guide_told(True)

    def prime_reminders(self) -> None:
        if chatmarkup is not None and self._memory_enabled() and not self.is_helper():
            chatmarkup.prime_reminder_cache(self.folder)

    def memory_reminder(self, turn_number: int) -> str:
        """Offer the guide once per enabled interval, independently of debt reminders."""
        if chatmarkup is None or turn_number < 1:
            return ""
        guide = ""
        try:
            told = self._load_meta().get("memory_guide_told") is True
            state = self._memory_state()
            if state != "on":
                if told and state == "off":
                    self._set_guide_told(False)
                return ""
            if not told:
                guide = self._memory_start_notice()
            debt = chatmarkup.check_pre_turn_reminder(
                self.folder, self.data_root, turn_number, project=self.project, agent_id=self.agent_name,
            ) if turn_number > 1 else ""
            return "\n".join(filter(None, (guide, debt)))
        except Exception as exc:  # noqa: BLE001 — capture must never break the tool
            self._lost("chat memory reminder failed", exc)
            return guide

    def _incoming_for_markup(self, msg_ids: list[str] | None = None) -> list[dict]:
        """Resolve only inter-agent messages delivered to this chat on the current turn."""
        if not msg_ids:
            return []
        resolved: list[dict] = []
        seen: set[str] = set()
        try:
            for mid in msg_ids:
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                row = msgs.find(self.data_root, mid)
                if isinstance(row, dict) and row.get("to_agent") == self.agent_name:
                    resolved.append({"id": str(row.get("id") or mid), "text": str(row.get("text") or "")})
        except Exception as exc:  # noqa: BLE001 — never fail turn capture on message lookup
            self._lost("chat markup message lookup failed", exc)
        return resolved

    def _record_chat_markup(
        self,
        turn: int,
        user_text: str,
        agent_text: str,
        *,
        quiet: bool,
        helper: bool,
        is_continuation: bool = False,
        raise_on_error: bool = False,
    ) -> None:
        """Parse ``#u/#m/#a`` lines from the agent's reply into ``memory/markup.json`` when ``memory.enabled`` is on."""
        if chatmarkup is None or quiet or helper or not agent_text.strip() or agent_text == REPLY_MISSING:
            return
        try:
            if not self._memory_enabled():
                return
            if is_continuation:
                if "#u(" not in agent_text and "#a(" not in agent_text and "#m(" not in agent_text:
                    return
                for row in reversed(chatmarkup.parse_chat_turns(self.chat_path)):
                    if int(row.get("turn") or 0) == turn:
                        user_text = str(row.get("user") or user_text)
                        agent_text = str(row.get("agent") or agent_text)
                        break
            incoming_ids = self._read_turn_incoming(turn) if "#m(" in agent_text else []
            incoming = self._incoming_for_markup(incoming_ids) if incoming_ids else []
            chatmarkup.record_turn_markup(self.folder, turn, user_text, agent_text, incoming)
        except OSError as exc:
            if raise_on_error:
                raise
            self._lost("chat markup not recorded", exc)
        except Exception as exc:  # noqa: BLE001 — capture must never break the tool
            self._lost("chat markup not recorded", exc)

    def record_skills(self, uses: list[dict]) -> None:
        """Append the skills that ran in the pending turn to ``skills.jsonl``."""
        if not uses:
            return
        # Snapshot the turn under the meta lock. Waiting for the skill log
        # must leave meta available to other writers.
        with self._meta_lock():
            meta = self._load_meta()
        turn = int(meta.get("pending_turn") or meta.get("message_count") or 0)
        if meta.get("pending_ping") or turn == meta.get("last_ping_turn"):
            return
        path = self.folder / "skills.jsonl"
        # A retried Stop usually repeats recent uses. Backfill can move an
        # older use beyond the tail, so misses are checked under the same lock.
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            shared.append_skill_uses(path, (
                {"turn": turn, "at": str(use.get("at") or now_iso()), "skill": use["skill"],
                 "how": use.get("how") or "auto"}
                for use in uses
            ), timeout_s=self._lock_timeout())
        except OSError as exc:
            self._lost("skill uses not kept", exc)

    # -- work: what the turn changed, stamped from git ----------------------

    def _stamp_time(self, turn: int, started: str | None, ended: str,
                    transcript: str | None = None, times: dict | None = None,
                    points: list | None = None, *, ping: bool = False,
                    spool_key: str | None = None,
                    raise_on_error: bool = False) -> None:
        """Append the turn's start and end to ``turns.jsonl`` — and, given the
        transcript, what the backend's turntimes.measure reads from it: the
        busy stretches of the agent and its helpers since the previous
        answer, the helpers' own seconds, the agent's working seconds in the
        turn. Never raises; a failed measure leaves the start and end."""
        line: dict = {"turn": turn, "start": started or "", "end": ended, "source": "hook"}
        if ping:
            line["ping"] = True
        if spool_key:
            line["spool_key"] = spool_key
        if (transcript or times) and started:
            try:
                tt = _turntimes()
                since = self._last_end()
                window = (datetime.fromisoformat(started), datetime.fromisoformat(ended),
                          datetime.fromisoformat(since) if since else None)
                if transcript:
                    line.update(tt.measure(Path(transcript), *window, main=points))
                else:
                    ms = lambda xs: [datetime.fromtimestamp(float(x) / 1000) for x in xs or [] if x]  # noqa: E731
                    line.update(tt.measure_points(
                        ms(times.get("points")), [ms(h) for h in times.get("helpers") or []], *window))
            except Exception as exc:  # noqa: BLE001 — timing must never cost the turn
                self._lost("turn timing not measured", exc)
        try:
            # Under the lock the server's backfill rewrites the file with.
            shared.append_locked(self.folder / "turns.jsonl", json.dumps(line) + "\n", timeout_s=self._lock_timeout())
        except OSError as exc:
            if raise_on_error:
                raise
            self._lost("turn times not kept", exc)

    def _last_end(self) -> str:
        """The previous answer's end, from the end of turns.jsonl ("" if none)."""
        return str(shared.last_json(self.folder / "turns.jsonl", "end") or "")

    def _stamp_work(self, turn: int, cwd: str, touched: list[str] | None = None,
                    started: str | None = None, commit_calls: list | None = None,
                    turn_started: str | None = None, before: dict | None = None,
                    *, spool_key: str | None = None, raise_on_error: bool = False) -> list[str]:
        """Append one line to ``work.jsonl``: HEAD, the commits since the
        previous stamp, the uncommitted change in the working tree, and the
        files the turn's tools touched. Without git the line still goes in
        when the turn touched something: ``head`` empty, ``touched`` filled.
        Without git the folder itself is walked for files changed since the
        previous stamp (or the turn's start): ``changed`` catches what no
        tool call names — a shell command, a helper, another tool's agent.

        Two git calls and a few bytes, so the dashboard can say what a
        turn changed without guessing from the clock: commits are this
        turn's by ancestry (the previous stamp's HEAD to this one), and
        edits that were never committed are visible at all. Never raises
        and never delays the turn: no git, no repo, no cwd — no line.
        """
        # Named from the chat's folder, as every reader takes them, also when
        # the turn works from another one.
        home = str(self._load_meta().get("cwd") or "") or cwd
        files = _relative_to(home, [os.path.join(cwd, p) for p in touched or []] if cwd and home != cwd else touched or [])
        try:
            first = not self._last_stamp_head()
            stamp = work_stamp(cwd, self._last_stamp_head() or str(self._load_meta().get("base_head") or ""),
                               since=(started or "") if first else "", before=before, touched=touched,
                               earlier=self._turn_stamps(turn), home=home)
        except Exception as exc:  # noqa: BLE001 — capture must never break the tool
            self._lost("git stamp failed", exc)
            stamp = None
        if stamp is None:
            changed, capped = [], False
            if cwd and os.path.isdir(cwd):
                since = _epoch(self._last_stamp_at()) or _epoch(started)
                if since:
                    try:
                        changed, capped = changed_since(cwd, since, exclude=self.data_root)
                    except Exception as exc:  # noqa: BLE001 — capture must never break the tool
                        self._lost("changed files not found", exc)
                        changed, capped = [], False
            elif not files and not cwd:
                return []
            stamp = {"head": "", "commits": [], "dirty": None, "changed": changed}
            if capped:
                stamp["changed_capped"] = True
        if stamp["dirty"]:
            stamp["dirty"] = self._list_once(stamp["dirty"])
        stamp = {"turn": turn, "at": now_iso(), **stamp, "touched": files}
        if spool_key:
            stamp["spool_key"] = spool_key
        # The turn's window and its commit calls: which chat made a commit
        # several chats saw (backend gitwork.owns_commit).
        if turn_started or started:
            stamp["started"] = str(turn_started or started)
        if commit_calls is not None:
            stamp["commit_calls"] = [[str(a), str(b)] for a, b in commit_calls]
        try:
            shared.append_locked(self.folder / "work.jsonl", json.dumps(stamp, ensure_ascii=False) + "\n", timeout_s=self._lock_timeout())
        except OSError as exc:
            if raise_on_error:
                raise
            self._lost("work stamp not kept", exc)
        return [str(c) for c in stamp.get("commits") or []]

    def _turn_stamps(self, turn: int) -> list[dict]:
        """The stamps this turn already has: a turn that goes on gets another,
        and a late one of another turn may lie between. Read from the end of
        the log: what a turn touched further back than that is not known."""
        out: list[dict] = []
        for raw in shared.tail_lines(self.folder / "work.jsonl"):
            try:
                stamp = json.loads(raw)
            except ValueError:
                continue
            if isinstance(stamp, dict) and stamp.get("turn") == turn:
                out.append(stamp)
        return out

    def _list_once(self, dirty: dict) -> dict:
        """``dirty`` with the id of its list, and the list itself only when
        the previous stamp had another: most answers change no file, and each
        repeated them all (backend gitwork finds the list by its id, in an
        earlier line: work.jsonl must never be cut at its start)."""
        body = json.dumps(dirty["paths"], ensure_ascii=False).encode("utf-8", "replace")
        dirty = {**dirty, "paths_id": hashlib.sha256(body).hexdigest()[:16]}
        last = shared.last_json(self.folder / "work.jsonl", "dirty")
        if isinstance(last, dict) and last.get("paths_id") == dirty["paths_id"]:
            del dirty["paths"]
        return dirty

    def _last_stamp_at(self) -> str:
        """The previous stamp's time, from the end of work.jsonl ("" if none)."""
        return str(shared.last_json(self.folder / "work.jsonl", "at") or "")

    def _last_stamp_head(self) -> str:
        """The previous stamp's HEAD, from the end of work.jsonl ("" if none)."""
        return str(shared.last_json(self.folder / "work.jsonl", "head") or "")

    def _origin_updates(
        self, meta: dict, tool: str, session_id: str, cwd: str,
        helper_kind: str, helper_of: str, helper_of_by: str,
        *, prompt_hook: bool, session_start: bool, keep_alive_prompt: str,
        terminal: str | None, base_head: str,
    ) -> dict:
        """``terminal``: "" when the chat runs in no tab, None when tmux did
        not say (_resolve_terminal). Then the tab on record stays, and a chat
        that has none takes the one its environment names: the server proves
        the tab by its processes before it types there (msgdeliver)."""
        unknown = terminal is None
        terminal = terminal or ""
        if unknown and not str(meta.get("terminal") or "").strip():
            terminal = _claimed_terminal(self.data_root)
        updates: dict = {}
        if prompt_hook and not meta.get("prompt_hook"):
            updates["prompt_hook"] = True
        if helper_kind:
            parent = shared.helper_of_clean(self.agent_name, helper_of)
            if not meta.get("helper"):
                updates.update({"helper": True, "helper_kind": helper_kind, "helper_of": parent})
                if parent and helper_of_by:
                    updates["helper_of_by"] = helper_of_by
            elif parent and not meta.get("helper_of"):
                updates["helper_of"] = parent
                if helper_of_by:
                    updates["helper_of_by"] = helper_of_by
        if meta.get("cwd"):
            cwd = ""
        elif cwd and not meta.get("base_head") and base_head:
            updates["base_head"] = base_head
        is_helper = bool(helper_kind or meta.get("helper"))
        now_ts = ""
        prev_terminal = str(meta.get("terminal") or "").strip()
        if terminal and tool == "codex" and session_id and (session_start or meta.get("codex_tab") != terminal):
            now_ts = shared.now_dt().isoformat(timespec="microseconds")
            updates["codex_tab"] = terminal
            updates["codex_tab_at"] = now_ts
        if terminal:
            if prev_terminal != terminal:
                now_ts = now_ts or shared.now_dt().isoformat(timespec="microseconds")
                updates["terminal_at"] = now_ts
                if prev_terminal:
                    updates["moved_from"] = prev_terminal
                    updates["moved_at"] = now_ts
            elif session_start:
                now_ts = now_ts or shared.now_dt().isoformat(timespec="microseconds")
                updates["terminal_at"] = now_ts
            if meta.get("moved_from") == terminal and "moved_from" not in updates:
                updates["moved_from"] = ""
                updates["moved_at"] = ""
        elif is_helper and prev_terminal:
            now_ts = now_ts or shared.now_dt().isoformat(timespec="microseconds")
            updates["terminal"] = ""
            updates["terminal_at"] = now_ts
            if meta.get("moved_from") or meta.get("moved_at"):
                updates["moved_from"] = ""
                updates["moved_at"] = ""
        elif tool and not unknown and not is_helper and not (tool == "codex" and shared.codex_daemon_above()):
            env_tid = os.environ.get("SP_TERMINAL", "").strip()
            is_pending_ping = bool(
                prev_terminal
                and env_tid == prev_terminal
                and keep_alive_prompt
                and pings.has_pending(self.data_root, self.agent_name, prev_terminal, keep_alive_prompt)
            )
            if prev_terminal and not is_pending_ping:
                now_ts = now_ts or shared.now_dt().isoformat(timespec="microseconds")
                updates["terminal"] = ""
                updates["terminal_at"] = now_ts
                if meta.get("moved_from") or meta.get("moved_at"):
                    updates["moved_from"] = ""
                    updates["moved_at"] = ""
            if tool == "codex" and meta.get("codex_tab") and not is_pending_ping:
                now_ts = now_ts or shared.now_dt().isoformat(timespec="microseconds")
                updates["codex_tab"] = ""
                updates["codex_tab_at"] = now_ts
        for key, val in (("tool", tool), ("session_ref", session_id), ("cwd", cwd),
                         ("terminal", terminal)):
            v = str(val or "").strip()
            if v and meta.get(key) != v:
                updates[key] = v
        if prompt_hook and "chat_bytes" not in meta and not meta.get("message_count") and not self.chat_path.exists():
            updates["chat_bytes"] = 0
        return updates

    def note_origin(self, tool: str = "", session_id: str = "", cwd: str = "",
                    helper_kind: str = "", helper_of: str = "", helper_of_by: str = "",
                    *, prompt_hook: bool = False, session_start: bool = False,
                    keep_alive_prompt: str = "", terminal_override: str = "") -> None:
        """Record where this agent runs: the tool, its full session id and
        the working directory — enough to print a resume command later.
        Resolves git HEAD and live terminal outside ``meta.json.lock`` and
        skips locking altogether when no field changes."""
        self._ensure_folder()
        snap = self._load_meta() if self.meta_path.exists() else self._load_meta()
        is_helper = bool(helper_kind or snap.get("helper"))
        base_head = ""
        if cwd and not snap.get("cwd") and not snap.get("base_head") and os.path.isdir(cwd):
            base_head = (_git(cwd, "rev-parse", "HEAD") or "").strip()
        override_tid = str(terminal_override or "").strip()
        terminal = (
            ("" if is_helper else override_tid)
            if override_tid
            else _resolve_terminal(self.data_root, tool, helper=is_helper)
        )
        preview = self._origin_updates(
            snap, tool, session_id, cwd, helper_kind, helper_of, helper_of_by,
            prompt_hook=prompt_hook, session_start=session_start,
            keep_alive_prompt=keep_alive_prompt, terminal=terminal, base_head=base_head,
        )
        if self.meta_path.exists() and not preview:
            return
        try:
            with self._meta_lock():
                meta = self._load_meta()
                updates = self._origin_updates(
                    meta, tool, session_id, cwd, helper_kind, helper_of, helper_of_by,
                    prompt_hook=prompt_hook, session_start=session_start,
                    keep_alive_prompt=keep_alive_prompt, terminal=terminal, base_head=base_head,
                )
                if not updates:
                    return
                meta.update(updates)
                _atomic_write_json(self.meta_path, meta)
        except TimeoutError as exc:
            # What this hook records next takes it along. Not the size of the chat: turns that
            # wait may be written before it, and _apply_open_locked gives a new chat its own.
            self._pending_origin = {key: value for key, value in preview.items() if key != "chat_bytes"}
            self._told_helper = bool(preview.get("helper"))
            if session_start:       # this hook records nothing more
                self._lost("chat origin not kept", exc)

    @_with_meta_lock
    def tab_mark(self, *, new_start: bool = False) -> str:
        """The line this prompt's hook prints so that the server can find the
        chat's tab on a screen (hookshared.TAB_MARK_TOOLS; backend/tablink.py),
        or "" when there is nothing to print. For a chat whose tab no process
        proves: Codex under its shared process.

        A new mark is made while the chat has no tab proved by a mark, at most
        ``TAB_MARK_TRIES`` times for one start of the program: only its print
        and the time go into the meta. ``new_start`` (SessionStart): the
        program was started or resumed — maybe in another tab — so a link by
        mark is dropped and has to be proved again; nothing is printed."""
        if not self.meta_path.exists():
            return ""
        meta = self._load_meta()
        if meta.get("helper"):
            return ""
        proved = bool(meta.get("terminal")) and meta.get("terminal_by") == "mark"
        if new_start:
            updates: dict = {"tab_mark_tries": 0, "tab_mark": ""}
            if shared.has_screen_tab_link(meta):
                at = shared.now_dt().isoformat(timespec="microseconds")
                updates.update({"terminal": "", "terminal_at": at, "terminal_by": "", "codex_tab": "", "codex_tab_at": at})
            if any(meta.get(key) != value for key, value in updates.items()):
                meta.update(updates)
                _atomic_write_json(self.meta_path, meta)
            return ""
        try:
            tries = int(meta.get("tab_mark_tries") or 0)
        except (TypeError, ValueError):
            tries = 0
        if proved or tries >= shared.TAB_MARK_TRIES:
            return ""
        mark = shared.tab_mark_new()
        meta.update({"tab_mark": shared.tab_mark_print(mark), "tab_mark_at": time.time(), "tab_mark_tries": tries + 1})
        _atomic_write_json(self.meta_path, meta)
        return shared.tab_mark_line(mark)

    @_with_meta_lock
    def note_stop(self, payload_keys: list[str], *, found_text: bool,
                  transcript: tuple[str, int] | None = None) -> None:
        """Record the shape of the last Stop event: which keys the tool sent
        and whether a reply was found for the turn — diagnostics. And, with
        ``transcript`` (path, bytes read), how far into the tool's own
        transcript this Stop read: the next one reads on from there."""
        if not self.meta_path.exists():
            return  # no chat here yet — a Stop with no turn behind it leaves no trace
        try:
            meta = self._load_meta()
            meta["last_stop"] = describe_stop(payload_keys, found_text)
            if transcript is not None:
                meta["transcript_pos"] = {"path": str(transcript[0]), "pos": int(transcript[1])}
        except OSError as exc:
            self._lost("transcript position not kept", exc)
            return
        self._write_stop_observation(meta)

    def _write_stop_observation(self, meta: dict) -> None:
        try:
            _atomic_write_json(self.meta_path, meta)
        except OSError as exc:
            self._lost("transcript position not kept", exc)

    def is_helper(self) -> bool:
        """This chat is a helper run (note_origin marked it): nothing in its
        messages acts."""
        if self._told_helper:
            return True
        try:
            return bool(json.loads(self.meta_path.read_text(encoding="utf-8")).get("helper"))
        except (OSError, ValueError, AttributeError):
            return False

    def transcript_pos(self, path: str) -> int:
        """Where the previous Stop stopped reading this transcript (0: read
        it from the top — a first Stop, or another file)."""
        try:
            got = json.loads(self.meta_path.read_text(encoding="utf-8")).get("transcript_pos") or {}
            return max(0, int(got.get("pos") or 0)) if got.get("path") == path else 0
        except (OSError, ValueError, AttributeError, TypeError):
            return 0

    # -- carried messages (#carry, #carry-brief) ---------------------------

    def compact_floor(self, path: str, sid: str) -> int:
        """Usage may replay history. Only new events belong to the live session."""
        try:
            with open(path, "rb") as fh:
                scan = self._load_meta().get("compact_scan")
                if isinstance(scan, dict) and scan.get("partial"):
                    return 0
                return _checked_scan_pos(fh, path, scan, sid)
        except OSError:
            return 0

    @_with_meta_lock
    def note_compacts(self, boundaries: list[float], *, keys: Sequence[tuple[str, float]] = (),
                      session: str = "", path: str = "") -> None:
        """Keep when the context was compacted, read at a Stop: the next
        prompt gives the carried messages back for one not answered yet
        (a folder whose hooks predate the SessionStart one)."""
        got = [b for b in boundaries if isinstance(b, (int, float))]
        if not self.meta_path.exists():
            return
        meta = self._load_meta()
        if keys:
            pairs = dict(_stop_boundaries(meta, session, path))
            pairs.update(keys)
            meta["compact_keys"] = {"sid": session, "path": path, "pairs": list(pairs.items())[-COMPACT_HISTORY:]}
            got.extend(ts for _, ts in keys)
        if got:
            self._remember_compacts(meta, got, force=bool(keys))

    def _remember_compacts(self, meta: dict, got: Sequence[float], *, force: bool = False) -> None:
        seen = sorted({*(c for c in meta.get("carry_compacts") or [] if isinstance(c, (int, float))), *got})
        if force or seen != meta.get("carry_compacts"):
            meta["carry_compacts"] = seen[-COMPACT_HISTORY:]
            _atomic_write_json(self.meta_path, meta)

    def _last_given(self) -> float:
        """When carried messages were last given back (or a compaction was
        answered via memory_context): every compaction before it is answered."""
        last = shared.carried_deliveries(self.folder)
        try:
            best = float(last[-1].get("at_epoch") or 0) if last else 0.0
        except (TypeError, ValueError):
            best = 0.0
        if self._pending_restore_path().is_file():
            for rec in self._read_pending_restore_doc().get("delivered_boundaries") or []:
                if not isinstance(rec, dict):
                    continue
                delivery = rec.get("delivery_key")
                if isinstance(delivery, list) and len(delivery) == 2 and str(delivery[1]).startswith("handover:"):
                    continue
                for key in ("compact_at", "delivered_at"):
                    val = rec.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > best:
                        best = float(val)
        return best

    def compactions_due(self, transcript_path: str = "") -> list[float]:
        """The compactions after the last time carried messages were given
        back: the ones a Stop kept, and the ones written since it (a /compact
        typed between two prompts)."""
        try:
            meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        seen = [c for c in meta.get("carry_compacts") or [] if isinstance(c, (int, float))]
        pos = self.transcript_pos(transcript_path) if transcript_path else 0
        if pos:
            # Only the stretch since the last Stop: a chat with no position
            # kept yet is not read from the top on every prompt.
            seen += shared.compactions_in(transcript_path, pos)
        # A minute's grace: the boundary of the compaction a SessionStart just
        # answered may carry a time a moment after that answer.
        last = self._last_given()
        return sorted({c for c in seen if c > last + _CARRY_GRACE_S})

    def give_back_carried(self, via: str, compact_at: float | None = None, *, delivery_key: list[str] | None = None) -> str:
        """Stage whole messages until the adapter knows the size of neighboring notices."""
        self._empty_carry_recorded = False
        self._carry_ack = None
        if not self.meta_path.exists() or self.is_helper():
            return ""
        if compact_at is not None and (type(compact_at) not in (int, float) or not 0 <= compact_at <= sys.float_info.max):
            return ""
        if delivery_key is not None and not (
            isinstance(delivery_key, list) and len(delivery_key) == 2 and all(isinstance(k, str) for k in delivery_key)
        ):
            return ""
        lim = _limits()
        items = shared.carried_items(self.data_root, self.agent_name, self.chat_path, reply_cap=lim.CARRY_REPLY_CAP)
        text, given, left = shared.compose_carried(items, lim.CARRY_BUDGET)
        rec = {"at": now_iso(), "at_epoch": max(shared.now_epoch(), compact_at or 0), "via": via,
               "delivery_key": delivery_key, "compact_at": compact_at, "given": given, "left_out": left, "chars": len(text)}
        try:
            with self._meta_lock():
                meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    return ""
                if not text:
                    self._record_carry(rec)
                    self._empty_carry_recorded = True
                    return ""
                if via == "session-start" and compact_at is not None:
                    # Reuse Stop's boundary list if the adapter exits before flushing.
                    self._remember_compacts(meta, [compact_at])
                self._carry_ack = (items, rec)
                return text
        except (OSError, ValueError, RecursionError) as exc:
            self._lost("carry checkpoint unavailable", exc)
            return ""

    def _record_carry(self, rec: dict) -> None:
        shared.append_locked(self.folder / shared.CARRIED_FILE, json.dumps(rec, ensure_ascii=False) + "\n",
                             timeout_s=self._lock_timeout())

    def defer_carried(self) -> None:
        """An OFF SessionStart may have no transcript boundary to rediscover."""
        if self._carry_ack is None:
            return
        _, rec = self._carry_ack
        self._carry_ack = None
        if not rec.get("restore_keys"):
            key = rec["delivery_key"] or [self.agent_name, f"session_start:{time.time_ns()}"]
            self.enqueue_memory_restore(
                delivery_key=key, entry_mode="compact", source_tool="hook_compact",
                session_id=key[0], boundary_key=key[1], compact_at=rec["compact_at"],
            )

    def acknowledge_output(self) -> None:
        """Commit only what this adapter successfully flushed."""
        self.acknowledge_memory_guide()
        if self._carry_ack is None:
            return
        _, rec = self._carry_ack
        self._carry_ack = None
        try:
            with self._meta_lock():
                if not any(
                    r.get("delivery_key") == rec["delivery_key"] and r.get("restore_id") == rec.get("restore_id")
                    and (rec["delivery_key"] or r.get("compact_at") == rec["compact_at"])
                    for r in shared.carried_deliveries(self.folder)
                ):
                    self._record_carry(rec)
            if rec.get("restore_keys"):
                with self._restore_lock() as held:
                    if held:
                        doc = self._read_pending_restore_doc()
                        still_ours = [
                            e["delivery_key"] for e in doc["pending"] if e["delivery_key"] in rec["restore_keys"]
                            and e.get("read_id") == rec["restore_id"] and e.get("in_flight_pid") is None
                        ]
                        if still_ours:
                            shared.finish_restore(doc, still_ours, "")
                            self._write_pending_restore_doc(doc)
        except (OSError, ValueError, RecursionError) as exc:
            self._lost("carry delivery not recorded", exc)

    @_with_meta_lock
    def note_chat_title(self, title: str) -> None:
        """Record the name the user gave this chat in their tool (Claude Code
        ``/rename``, ``/branch <name>``). Presentation only — ``agent_id``
        stays the key, and an operator rename in the dashboard outranks it.
        """
        title = (title or "").strip()
        if not title:
            return
        meta = self._load_meta()
        if meta.get("chat_title") == title:
            return
        meta["chat_title"] = title
        _atomic_write_json(self.meta_path, meta)

    def full_turn(self, user_text: str, agent_text: str, *, turn_started: str | None = None,
                  commit_calls: list | None = None, quiet: bool = False,
                  usage: list[dict] | None = None, session_ref: str = "", codex_notify_id: str | None = None) -> dict:
        """One-shot capture for end-of-turn-only tools (e.g. Codex notify).

        The turn is closed even when the reply came empty (marked as a gap):
        left open, the next message wrote a second user line under it, and
        the same message again ("continue") was taken for this one.
        ``usage``: the turn's usage lines (record_usage), kept before the
        turn closes. ``quiet``: see open_turn."""
        notify = (codex_notify_id, agent_text, turn_started) if codex_notify_id is not None else None
        signals = self.open_turn(user_text, quiet=quiet, session_ref=session_ref, snapshot_work=False, codex_notify=notify)
        if signals.get("codex_duplicate"):
            return signals
        if usage:
            # Opened at its end: every line given is this turn's.
            self.record_usage(usage, this_turn=True)
        self.complete_turn(agent_text, close_if_missing=True, turn_started=turn_started, commit_calls=commit_calls,
                           codex_turn_id=codex_notify_id or None)
        return signals

    # -- usage: tokens per API message (usage.jsonl), shown on demand --------

    @staticmethod
    def _note_turn(meta: dict, turn: int, started: float, quiet: bool = False) -> None:
        """Add a turn to the history in meta.json (``turns``: [turn, started
        epoch, quiet], the last TURN_HISTORY of them)."""
        hist = [h for h in (meta.get("turns") or []) if isinstance(h, list) and len(h) >= 2]
        hist = [h for h in hist if h[0] != turn]
        started_at = round(float(started), 3)
        hist.append([int(turn), started_at, bool(quiet)])
        meta["turns"] = hist[-shared.TURN_HISTORY:]
        if turn == 1 and started_at > 0 and "usage_from_t" not in meta and not _epoch(meta.get("usage_from")):
            meta["usage_from_t"] = started_at - shared.HISTORY_SLACK_S

    @staticmethod
    def _history(meta: dict) -> list:
        """The turn history to give usage its turns. A chat whose meta.json
        predates it has its pending turn alone; the turn before stands in
        front of the first one known (an interrupted turn's tokens go to it,
        as they always did)."""
        hist = [h for h in (meta.get("turns") or []) if isinstance(h, list) and len(h) >= 2]
        if not hist:
            pend = meta.get("pending_turn")
            start = _epoch(meta.get("pending_started"))
            if pend is not None and start:
                hist = [[int(pend), start, False]]
            elif int(meta.get("message_count") or 0) > 0:
                hist = [[int(meta["message_count"]), 0.0, False]]
        if hist and int(hist[0][0]) > 1:
            hist = [[int(hist[0][0]) - 1, 0.0, False], *hist]
        return hist

    def _flush_deferred(self, meta: dict, *, following: bool = False) -> None:
        """Write the #usage exchanges answered while a turn was open, each as
        a quiet turn of its own (the caller holds the lock and saves meta)."""
        queued = [d for d in meta.pop("usage_deferred", []) if isinstance(d, dict)]
        for index, d in enumerate(queued):
            n = int(meta.get("message_count") or 0) + 1
            session = shared.turn_session_marker(str(d.get("session_ref") or ""))
            text = (f"\n## Turn {n} · {d.get('at') or now_iso()}\n{session}"
                    f"**User**: {escape_content(str(d.get('user') or '').rstrip())}\n"
                    f"**Agent**: {escape_content(str(d.get('answer') or REPLY_MISSING).rstrip())}\n")
            wrote = self._append(meta, n, text, following=following or index + 1 < len(queued))
            if wrote is None:
                return
            meta["message_count"] = n
            self._note_turn(meta, n, float(d.get("t") or shared.now_epoch()), quiet=True)

    def answer_usage(self, user_text: str, *, session_ref: str = "") -> str:
        """A message of only #usage commands, answered by the hook: the turn
        is recorded with the answer as the reply, and nothing else is told.
        While a turn is still open (interrupted, or the agent still working)
        no turn is opened or closed: the exchange is written after it. While
        the chat's file is busy the exchange is spooled as one event."""
        commands = usage_only(user_text)
        self.drain_spool()
        try:
            if self._has_pending_spool():
                raise TimeoutError("older spooled capture events are still pending")
            tool = self._defer_usage(commands)
            if tool is not None:
                answer = self.usage_answer(commands, tool)
                self._keep_deferred(user_text, answer, session_ref.strip())
                return answer
        except TimeoutError:
            answer = self.usage_answer(commands, str(self._load_meta().get("tool") or ""))
            self._spool_event("usage", {"commands": commands,
                                        "exchange": self._usage_exchange(user_text, answer, session_ref.strip())})
            return answer
        opened = self.open_turn(user_text, quiet=True, session_ref=session_ref)
        answer = str(opened.get("usage_answer") or "")
        if opened.get("spooled"):
            answer = self.usage_answer(commands, str(self._load_meta().get("tool") or ""))
        self.complete_turn(answer, close_if_missing=True)
        return answer

    def has_pending_team_ask(self) -> bool:
        if not self.meta_path.exists():
            return False
        ask = self._load_meta().get("pending_team_ask")
        return isinstance(ask, dict) and bool(ask.get("kind"))

    def may_intercept_team(self, user_text: str) -> bool:
        if not shared.operator_wrote(user_text) or msgs.MARKER_RE.match(user_text or ""):
            return False
        has_tag_hint = "#team" in (user_text or "").lower()
        if not has_tag_hint and not self.has_pending_team_ask():
            return False
        meta = self._load_meta()
        ask = meta.get("pending_team_ask")
        has_ask = isinstance(ask, dict) and bool(ask.get("kind"))
        if not has_tag_hint:
            return has_ask
        turn_no = int(meta.get("message_count", 0)) + 1
        found_quotes = self._find_quote_spans(user_text or "", turn=turn_no, meta=meta)
        raw_spans = tuple((sp.start, sp.end) for sp in found_quotes)
        if shared.team_tag_only(user_text or "", quote_spans=raw_spans):
            return True
        if shared.parse_team_tag(user_text or "", quote_spans=raw_spans) is not None:
            return False
        return has_ask

    def _post_team_tag(self, body: dict[str, Any], *, timeout_s: float = DONE_LOOKUP_TIMEOUT_S) -> tuple[int, Any]:
        return self._post_hook(f"{server_url()}/api/agentops/capture_tag", body, timeout_s=timeout_s)

    @_with_meta_lock
    def _update_pending_team_ask(self, pending: dict[str, Any] | None) -> None:
        meta = self._load_meta()
        wanted = pending if isinstance(pending, dict) and pending.get("kind") else None
        current = meta.get("pending_team_ask")
        if wanted is None:
            if "pending_team_ask" in meta:
                meta.pop("pending_team_ask", None)
                _atomic_write_json(self.meta_path, meta)
            return
        if current != wanted:
            meta["pending_team_ask"] = wanted
            _atomic_write_json(self.meta_path, meta)

    def settle_team_turn(
        self,
        user_text: str,
        *,
        turn_number: int,
        session_ref: str = "",
        quote_spans: Sequence[tuple[int, int]] = (),
    ) -> dict[str, Any]:
        if not shared.operator_wrote(user_text) or msgs.MARKER_RE.match(user_text or ""):
            return {"handled": False, "answer": "", "command": ""}
        tag = shared.parse_team_tag(user_text or "", quote_spans=quote_spans)
        if tag is None and not self.has_pending_team_ask():
            return {"handled": False, "answer": "", "command": ""}
        meta = self._load_meta()
        eff_session = session_ref.strip() or str(meta.get("session_ref") or "")
        status, resp = self._post_team_tag({
            "agent_id": self.agent_name,
            "project": self.project,
            "session_id": eff_session,
            "turn": max(1, int(turn_number or 1)),
            "text": user_text or "",
            "capture_root": str(self.data_root.resolve()),
            "quote_spans": [list(sp) for sp in quote_spans],
        })
        if status == 200 and isinstance(resp, dict):
            next_pending = resp.get("pending") if isinstance(resp.get("pending"), dict) else None
            self._update_pending_team_ask(next_pending)
            cmd_name = tag["cmd"] if tag is not None else "team"
            return {
                "handled": bool(resp.get("handled")),
                "answer": str(resp.get("answer") or ""),
                "command": cmd_name,
            }
        if tag is not None:
            cmd_name = tag["cmd"]
            fallback = (
                f"[slightly-parallel] #{cmd_name} — the Slightly Parallel server is unreachable at "
                f"{server_url()}; start it to manage teams, roles and permissions."
            )
            return {"handled": True, "answer": fallback, "command": cmd_name}
        return {"handled": False, "answer": "", "command": ""}

    def answer_team(self, user_text: str, *, session_ref: str = "") -> str | None:
        """Intercept a standalone #team* command or direct pending_team_ask reply on Claude Code."""
        self.drain_spool()
        meta = self._load_meta()
        turn_no = int(meta.get("message_count", 0)) + 1
        found_quotes = self._find_quote_spans(user_text or "", turn=turn_no, meta=meta)
        raw_spans = tuple((sp.start, sp.end) for sp in found_quotes)
        settled = self.settle_team_turn(
            user_text, turn_number=turn_no, session_ref=session_ref, quote_spans=raw_spans,
        )
        if not settled.get("handled") or not settled.get("answer"):
            return None
        answer = str(settled["answer"])
        if self._load_meta().get("pending_turn") is not None:
            self._keep_deferred(user_text, answer, session_ref.strip())
            return answer
        self.open_turn(user_text, quiet=True, session_ref=session_ref)
        self.complete_turn(answer, close_if_missing=True)
        return answer

    @staticmethod
    def _usage_exchange(user_text: str, answer: str, session_ref: str) -> dict[str, Any]:
        return {"user": user_text, "answer": answer, "at": now_iso(),
                "t": round(shared.now_epoch(), 3), "session_ref": session_ref}

    @_with_meta_lock
    def _defer_usage(self, commands: list[str]) -> str | None:
        """With a turn open: apply #usage-on / #usage-off and answer the tool
        name; None when no turn is open (the exchange is a turn of its own)."""
        if not self.meta_path.exists():
            return None
        meta = self._take_origin()
        if meta.get("pending_turn") is None:
            return None
        _apply_usage(meta, commands)
        _atomic_write_json(self.meta_path, meta)
        return str(meta.get("tool") or "")

    @_with_meta_lock
    def _keep_deferred(self, user_text: str, answer: str, session_ref: str) -> None:
        meta = self._load_meta()
        self._add_usage(meta, self._usage_exchange(user_text, answer, session_ref))
        _atomic_write_json(self.meta_path, meta)

    def _add_usage(self, meta: dict, exchange: dict[str, Any]) -> None:
        """Queue an answered #usage behind the open turn, or write it when none
        is open (the caller holds the lock and saves meta)."""
        kept = [d for d in meta.get("usage_deferred") or [] if isinstance(d, dict)]
        meta["usage_deferred"] = [*kept, exchange][-10:]
        if meta.get("pending_turn") is None:
            self._flush_deferred(meta)

    def usage_answer(self, commands: list[str], tool: str = "") -> str:
        """The hook's answer to #usage, #usage-on, #usage-off,
        #usage-warnings-on and #usage-warnings-off, in order."""
        url = server_url()
        parts: list[str] = []
        name = "Codex" if tool == "codex" else "OpenCode" if tool == "opencode" else tool
        for c in commands:
            if c in ("usage-warnings-on", "usage-warnings-off") and tool not in ("", "claude-code"):
                # The warnings and the facts log are made by Claude Code's Stop hook only.
                parts.append("[slightly-parallel] Usage warnings are shown in Claude Code only. "
                             f"{name} does not show them, so this command changes nothing in this chat.")
            elif c == "usage-on":
                shows = ("each reply shows: → new tokens ↑ output tokens ↓ (cache tokens)." if tool in ("", "claude-code")
                         else "the chat viewer shows each reply: → new tokens ↑ output tokens ↓ (cache tokens). "
                              f"{name} does not show them in the terminal.")
                parts.append(
                    "[slightly-parallel] Usage is on.\n"
                    f"From now on, {shows}\n"
                    "Tokens are recorded for every reply in any case. This setting only shows them.\n"
                    "Type #usage-off to hide them. Type #usage for this chat and your plan limits.\n"
                    f"Usage page: {url}/usage")
            elif c == "usage-off":
                parts.append("[slightly-parallel] Usage is off. Tokens are still recorded. Type #usage-on to show them.")
            elif c == "usage-warnings-on":
                parts.append("[slightly-parallel] Usage warnings are on in this chat.")
            elif c == "usage-warnings-off":
                parts.append("[slightly-parallel] Usage warnings are off in this chat. Tokens are still recorded.")
            else:
                parts.append(self._usage_block(url))
        return "\n\n".join(parts)

    def _usage_block(self, url: str) -> str:
        """The #usage block, from the server's usagelib; when it cannot be
        loaded or fails, the line that says so."""
        lib = _usagelib()
        if lib is not None:
            try:
                return str(lib.usage_block(self.data_root, self.project, self.agent_name, url))
            except Exception as exc:  # noqa: BLE001 — the turn goes on without the block
                self._lost("usage block not built", exc)
        return f"[slightly-parallel] #usage — the server's module is not available; open {url}/usage."

    def usage_shown(self) -> bool:
        """Whether this chat shows each reply's tokens: its #usage-on /
        #usage-off, else the setting (agent.usage_show)."""
        try:
            own = json.loads(self.meta_path.read_text(encoding="utf-8")).get("usage_show")
        except (OSError, ValueError, AttributeError):
            own = None
        return own if isinstance(own, bool) else bool(_load_settings(self.data_root)["usage_show"])

    @_with_meta_lock
    def line_due(self, turn: int) -> bool:
        """Whether the line after this turn's reply is still to be shown: a
        Stop that comes again for the same turn (``stop_hook_active``, a
        retried event) shows it once."""
        if turn < 1 or not self.meta_path.exists():
            return False
        meta = self._load_meta()
        if meta.get("usage_line_turn") == turn:
            return False
        meta["usage_line_turn"] = turn
        _atomic_write_json(self.meta_path, meta)
        return True

    def usage_warned(self) -> bool:
        """Whether this chat shows the usage warnings: its #usage-warnings-on /
        #usage-warnings-off, else the setting (usage.warnings)."""
        try:
            own = json.loads(self.meta_path.read_text(encoding="utf-8")).get("usage_warn")
        except (OSError, ValueError, AttributeError):
            own = None
        return own if isinstance(own, bool) else bool(_usage_setting(self.data_root, "warnings"))

    @_with_meta_lock
    def usage_warning(self, turn: int) -> tuple[str, str] | None:
        """(kind, text) of the warning under this turn's reply, or None: at
        most one per reply, each shown once (backend usagewarn.py; what was
        shown is kept in meta.json ``usage_warned``). Never raises."""
        if turn < 1 or not self.meta_path.exists():
            return None
        lib = _usagelib()
        try:
            warn = _backend_module("usagewarn")
        except Exception as exc:  # noqa: BLE001
            self._lost("usage warning module not loaded", exc)
            return None
        if lib is None:
            return None
        meta = self._load_meta()
        raw = meta.get("usage_warned")
        state: dict = dict(raw) if isinstance(raw, dict) else {}
        if state.get("turn") == turn:
            return None          # a Stop again for the same turn: one warning per reply
        try:
            got = warn.due(lib, self.data_root, self.folder, turn, state)
        except Exception as exc:  # noqa: BLE001 — a warning never costs the turn
            self._lost("usage warning not built", exc)
            return None
        if got is None:
            return None
        state["turn"] = turn
        meta["usage_warned"] = state
        _atomic_write_json(self.meta_path, meta)
        return got

    def record_facts(self, turn: int, appended: dict, tools: dict, warnings: list[str],
                     effort: str = "") -> None:
        """One line per turn in ``facts.jsonl``: what was added to the chat's
        context since the last Stop, by kind (characters; images counted),
        the tool calls by name, the warnings shown, and the reasoning effort
        of the turn's last reply ("" when the log does not say). Never raises."""
        if turn < 1 or not self.folder.is_dir():
            return
        line = {"turn": int(turn), "at": now_iso(), "appended": appended, "tools": tools, "warnings": warnings,
                "effort": effort}
        try:
            shared.append_locked(self.folder / "facts.jsonl", json.dumps(line, ensure_ascii=False) + "\n", timeout_s=self._lock_timeout())
        except OSError as exc:
            self._lost("facts not kept", exc)

    def codex_read_at(self) -> float | None:
        """Up to when (epoch) the Codex session file's calls are kept; None
        before the first Stop that kept any."""
        try:
            got = json.loads(self.meta_path.read_text(encoding="utf-8")).get("codex_read_t")
        except (OSError, ValueError, AttributeError):
            return None
        return float(got) if isinstance(got, (int, float)) and not isinstance(got, bool) else None

    @_with_meta_lock
    def note_codex_read(self, lines: list[dict]) -> None:
        """Move the Codex mark to the newest call kept (after it is kept)."""
        times = [x["_t"] for x in lines if isinstance(x.get("_t"), (int, float))]
        if not times or not self.meta_path.exists():
            return
        meta = self._load_meta()
        prev = meta.get("codex_read_t")
        meta["codex_read_t"] = max(max(times), prev) if isinstance(prev, (int, float)) else max(times)
        _atomic_write_json(self.meta_path, meta)

    def record_usage(self, lines: list[dict], starts: dict | None = None,
                     *, this_turn: bool = False, compacts: list[float] | None = None,
                     whole: bool = False) -> tuple[int, list[dict]]:
        """Append the API messages read at a turn's end to ``usage.jsonl``.

        ``lines``: hookshared usage lines (``at``, ``id``, ``_t`` …); a helper's
        carry ``helper`` and ``tool_use`` (the Agent call that started it).
        ``starts``: {Agent call id: {"t": epoch, "parent": call}} seen in this
        read, kept in meta.json (``helper_turns``) so a helper's tokens go to
        the turn that started it, at whatever Stop they are read. Each line
        goes to the turn whose window holds its time (hookshared.assign_turns,
        with the history in meta.json): an interrupted turn has no Stop of
        its own. What was written more than a minute before the chat's first
        recorded prompt (``usage_from_t``) is history, not this chat's: a
        transcript read from its first byte (a resumed or branched session,
        hooks installed mid-session) holds it. ``compacts``: the times of the
        compactions read (the first line after each is marked). ``whole``:
        the log was read again from its start — the ids already kept are
        looked for in all of usage.jsonl. ``this_turn``: every line is the
        pending turn's (a tool that reports a turn only at its end).
        Answers (the turn, the lines written); ``usage_failed`` says whether
        they were kept. Never raises."""
        self.usage_failed = False
        try:
            turn, out = self._usage_turns(lines, starts or {}, this_turn, compacts or [])
            if not out:
                return turn, []
            return turn, shared.usage_append(self.folder / "usage.jsonl", out, whole=whole)
        except Exception as exc:  # noqa: BLE001 — usage must never cost the turn
            self.usage_failed = True
            self._lost("usage not kept", exc)
            return 0, []

    @_with_meta_lock
    def _usage_turns(self, lines: list[dict], starts: dict, this_turn: bool = False,
                     compacts: list[float] | None = None) -> tuple[int, list[dict]]:
        if not self.meta_path.exists():
            return 0, []      # no chat here: a Stop with no turn behind it leaves no trace
        meta = self._load_meta()
        pending = meta.get("pending_turn")
        turn = int(pending or meta.get("message_count") or 0)
        if turn < 1:
            return 0, []
        if this_turn:
            return turn, [{"turn": turn, **{k: v for k, v in ln.items() if k not in ("_t", "tool_use", "turn")}}
                          for ln in lines]
        history = self._history(meta)
        cutoff = meta.get("usage_from_t") if isinstance(meta.get("usage_from_t"), (int, float)) else None
        if cutoff is None and meta.get("usage_from"):
            cutoff = _epoch(str(meta["usage_from"])) or None     # written by an older hook, local time
        first = False
        if cutoff is None and pending is not None:
            # The chat's first prompt on record (not the pending one: an
            # interrupted first turn is this chat's too).
            begun = [h[1] for h in history if isinstance(h[1], (int, float)) and h[1] > 0]
            if begun:
                cutoff, first = float(min(begun)) - shared.HISTORY_SLACK_S, True
        got = meta.get("helper_turns")
        calls: dict[str, int] = {str(k): v for k, v in got.items() if isinstance(v, int)} if isinstance(got, dict) else {}
        before = dict(calls)
        waiting = [c for c in meta.get("usage_compacts") or [] if isinstance(c, (int, float))]
        given = sorted({*waiting, *(c for c in compacts or [] if isinstance(c, (int, float)))})
        out, left = shared.assign_turns(lines, history, calls=calls, starts=starts, compacts=given,
                                        cutoff=cutoff, default=turn)
        changed = first
        if calls != before:
            meta["helper_turns"] = dict(list(calls.items())[-shared.TURN_HISTORY:])
            changed = True
        if first:
            meta["usage_from_t"] = cutoff
        if left != waiting:
            if left:
                meta["usage_compacts"] = left[-20:]
            else:
                meta.pop("usage_compacts", None)
            changed = True
        if changed:
            _atomic_write_json(self.meta_path, meta)
        return turn, out

    def usage_line(self, turn: int) -> str:
        """The line shown after a reply: ``→ new ↑ output ↓ (cache)``, with the
        helpers' share apart. From the server's usagelib (which adds the
        event words); a sum of usage.jsonl when it cannot be loaded, by the
        server's rules: the last line of an id wins, and the leading number
        is the main agent's alone."""
        if turn < 1:
            return ""
        lib = _usagelib()
        if lib is not None:
            try:
                tu, _ = lib.hook_turn(self.folder, self.data_root, turn, with_line=True)
                return str(tu["line"]) if tu is not None else ""
            except Exception as exc:  # noqa: BLE001 — fall back to the plain sum
                self._lost("usage line not built", exc)
        last: dict[str, dict] = {}
        for raw in shared.tail_lines(self.folder / "usage.jsonl"):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("id"):
                last[str(rec["id"])] = rec
        new = out = cache = helpers = 0
        found = False
        for rec in last.values():
            if rec.get("turn") != turn:
                continue
            found = True
            if rec.get("helper"):
                helpers += shared._n(rec.get("new")) + shared._n(rec.get("output"))
            else:
                new += shared._n(rec.get("new"))
                out += shared._n(rec.get("output"))
                cache += shared._n(rec.get("cache"))
        if not found:
            return ""
        line = f"→ {format_tokens(new)} ↑ {format_tokens(out)} ↓ ({format_tokens(cache)})"
        return line + (f" + helpers {format_tokens(helpers)}" if helpers else "")


_GIT_TIMEOUT = 3.0
_UNTRACKED_MAX_BYTES = 1_000_000
# Lines are counted in this many untracked files — as many as a stamp lists —
# and in this many bytes of them: a folder of ten thousand files nobody
# ignored must not be read through at every answer.
_UNTRACKED_MAX_FILES = 200
_UNTRACKED_MAX_TOTAL = 8_000_000


def _turntimes():
    """The backend's turntimes.py, loaded by path: one set of timing rules
    for the hook and the server (it is standard-library only)."""
    return _backend_module("turntimes")


def _git(cwd: str, *args: str) -> str | None:
    return shared.git_read(cwd, *args, timeout=_GIT_TIMEOUT)


def _registry_rows(data_root: Path) -> list[dict] | None:
    """Read terminal rows from ``terminal/sessions.json`` (None when absent)."""
    reg = Path(data_root) / "terminal" / "sessions.json"
    if not reg.is_file():
        return None
    try:
        data = json.loads(reg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = data.get("sessions") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []
    return [row for row in raw if isinstance(row, dict)]


def _live_terminal_pids(data_root: Path) -> tuple[dict[int, str], bool]:
    """Map live Slightly Parallel terminal pane/shell PIDs to their tab id,
    and say whether that is all of them: False when a tmux server is there and
    did not answer (a busy machine), so a tab may be missing from the map.

    Checks the data root's existing tmux server (POSIX, never auto-starts tmux)
    and non-asleep plain/ConPTY rows in ``terminal/sessions.json`` (Windows and
    non-tmux POSIX), verifying ``shell_pid_started`` against PID recycling.
    """
    pid_to_sid: dict[int, str] = {}
    complete = True
    if os.name != "nt":
        try:
            tail = hashlib.sha1(str(Path(data_root).resolve()).encode()).hexdigest()[:8]
            sockets = Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"
            old_sock, new_sock = f"merkhet-{tail}", f"sp-{tail}"
            sock = old_sock if (sockets / old_sock).exists() and not (sockets / new_sock).exists() else new_sock
            if (sockets / sock).exists():
                import shutil
                import subprocess

                complete = False
                tmux = shutil.which("tmux") or next(
                    (p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux")
                     if os.path.isfile(p) and os.access(p, os.X_OK)),
                    None,
                )
                if tmux:
                    got = subprocess.run(
                        [tmux, "-L", sock, "list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}\t#{pane_dead}"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1.0, check=False,
                    )
                    # A socket left by a server that ended: no tab lives there.
                    complete = got.returncode == 0 or "no server running" in got.stderr or "error connecting" in got.stderr
                    if got.returncode == 0:
                        for line in got.stdout.splitlines():
                            parts = line.split("\t")
                            if len(parts) >= 3 and parts[0].startswith("mk-") and parts[2] == "0" and parts[1].isdecimal():
                                pid_to_sid[int(parts[1])] = parts[0][3:]
        except (OSError, ValueError, Exception):  # noqa: BLE001 — never break a hook
            pass
    rows = _registry_rows(data_root)
    if rows:
        for row in rows:
            if row.get("backend") == "tmux" or row.get("asleep"):
                continue
            sid = str(row.get("id") or "").strip()
            spid = row.get("shell_pid")
            if not (sid and isinstance(spid, int) and spid > 0):
                continue
            recorded = row.get("shell_pid_started")
            if isinstance(recorded, (int, float)) and recorded > 0:
                actual = shared.process_started(spid)
                if actual is None or abs(actual - float(recorded)) > 2.0:
                    continue
            pid_to_sid[spid] = sid
    return pid_to_sid, complete


def _tab_row(data_root: Path, tid: str) -> dict | None:
    """SP's row of this tab: {} when it has none, None when there is no list."""
    rows = _registry_rows(data_root)
    return None if rows is None else next((r for r in rows if str(r.get("id") or "").strip() == tid), {})


def _awake_tmux(row: dict) -> bool:
    return row.get("backend") == "tmux" and not row.get("asleep")


def _claimed_terminal(data_root: Path) -> str:
    """The tmux tab this process's environment names, when SP has it awake."""
    env_tid = os.environ.get("SP_TERMINAL", "").strip()
    return env_tid if env_tid and _awake_tmux(_tab_row(data_root, env_tid) or {}) else ""


def _resolve_terminal(data_root: Path, tool: str, *, helper: bool = False) -> str | None:
    """Resolve the SP tab holding this hook from the hook's process tree:
    "" when it runs in none, None when tmux did not answer. The two differ:
    a chat whose tab was taken for "none" lost it until its next prompt, and
    the messages of a waiting chat, which has no next prompt, stayed unsent."""
    if helper:
        return ""
    if tool == "codex" and shared.codex_daemon_above():
        return ""
    live, complete = _live_terminal_pids(data_root)
    nowhere = "" if complete else None
    for pid in shared.ancestors():
        if pid in live:
            return live[pid]
    env_tid = os.environ.get("SP_TERMINAL", "").strip()
    if env_tid:
        if env_tid in live.values():
            return nowhere
        row = _tab_row(data_root, env_tid)
        if row is not None:
            if not row or row.get("asleep") or _awake_tmux(row):
                return nowhere
            if isinstance(row.get("shell_pid"), int) and row["shell_pid"] > 0:
                return nowhere
        return env_tid
    return nowhere


def _parse_stamp(raw: str | None) -> tuple[str, datetime | None, float | None]:
    """Parse an ISO timestamp into ``(local_display_iso, local_dt, utc_epoch)``.

    The UTC epoch is computed directly from the offset-aware datetime before
    converting to local wall-clock time, so DST fall-back (repeated hour) and
    spring-forward (skipped hour) keep distinct, strictly ordered epochs.
    """
    if not raw or not isinstance(raw, str) or not raw.strip():
        return "", None, None
    try:
        dt = shared.parse_iso_z(raw.strip())
    except ValueError:
        return "", None, None
    epoch = dt.timestamp()
    local = dt.astimezone() if dt.tzinfo is not None else dt
    return local.strftime("%Y-%m-%dT%H:%M:%S"), local, epoch


def _epoch(iso: str | None) -> float:
    """An ISO time (offset-aware or local) as epoch seconds; 0 when there is none."""
    if not iso:
        return 0.0
    text = str(iso).strip()
    try:
        return shared.parse_iso_z(text).timestamp()
    except ValueError:
        try:
            return datetime.fromisoformat(text[:19]).timestamp()
        except ValueError:
            return 0.0


# Folders a walk for changed files never enters: tools' caches, dependencies,
# version control. A walk is cut at either limit and says so.
_WALK_SKIP = {"node_modules", "__pycache__", "venv", "dist", "build", "target", "site-packages"}
_WALK_MAX_ENTRIES = 20_000
_WALK_MAX_SECONDS = 1.0
_WALK_MAX_LISTED = 200


def changed_since(cwd: str, since: float, *, exclude: Path | None = None) -> tuple[list[str], bool]:
    """Files under ``cwd`` modified after ``since`` (epoch seconds), relative
    and newest first — the folder's own record of a turn where there is no
    git. Hidden folders and dependency folders are skipped; the walk stops
    at a number of entries or a time budget, and says it was capped.
    A nested capture directory is skipped because the hook writes it."""
    root = os.path.abspath(cwd)
    excluded = os.path.abspath(exclude) if exclude is not None else None
    found: list[tuple[float, str]] = []
    stack, seen, t0, capped = [root], 0, time.monotonic(), False
    while stack:
        if seen >= _WALK_MAX_ENTRIES or time.monotonic() - t0 > _WALK_MAX_SECONDS:
            capped = True
            break
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            seen += 1
            name = e.name
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.path != excluded and not name.startswith(".") and name not in _WALK_SKIP:
                        stack.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    m = e.stat(follow_symlinks=False).st_mtime
                    if m > since:
                        found.append((m, os.path.relpath(e.path, root).replace(os.sep, "/")))
            except OSError:
                continue
    found.sort(reverse=True)
    if len(found) > _WALK_MAX_LISTED:
        capped = True
    return [p for _, p in found[:_WALK_MAX_LISTED]], capped


def _relative_to(cwd: str, paths: list[str]) -> list[str]:
    """Paths as the project knows them: relative to the chat's folder when
    they are under it, else as given. Order kept, duplicates dropped."""
    out: list[str] = []
    base = os.path.abspath(cwd) if cwd else ""
    for p in paths:
        q = str(p)
        if base and os.path.isabs(q):
            try:
                rel = os.path.relpath(q, base)
                if not rel.startswith(".."):
                    q = rel.replace(os.sep, "/")
            except ValueError:
                pass
        if q and q not in out:
            out.append(q)
    return out


def _dirty_file_state(root: str, path: str) -> list[int] | None:
    try:
        stat = os.lstat(os.path.join(root, path))
    except FileNotFoundError:
        return []  # tracked deletion
    except OSError:
        return None
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _dirty_baseline(cwd: str) -> dict | None:
    """Bounded read of the paths already dirty when an interactive turn starts."""
    if not cwd or not os.path.isdir(cwd):
        return None
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if not top:
        return None
    root = top.strip()
    status = _git(root, "status", "--porcelain=v1",
                  "--no-renames", "--untracked-files=all", "-z")
    if status is None:
        return None
    entries = [entry[3:] for entry in status.split("\0") if len(entry) > 3]
    return {"root": root, "complete": len(entries) <= _UNTRACKED_MAX_FILES,
            "paths": {path: _dirty_file_state(root, path) for path in entries[:_UNTRACKED_MAX_FILES]}}


def _dirty_changes(root: str, before: dict | None, paths: list[str]) -> list[str]:
    if not isinstance(before, dict) or before.get("root") != root or not isinstance(before.get("paths"), dict):
        return []
    earlier = before["paths"]
    changes: list[str] = []
    for path in paths:
        if len(changes) >= _UNTRACKED_MAX_FILES:
            break
        if path not in earlier and not before.get("complete"):
            continue            # it may have been there before: not known
        current = _dirty_file_state(root, path)
        if current is None:
            continue
        if path in earlier:
            if earlier[path] is not None and current != earlier[path]:
                changes.append(path)
        else:
            changes.append(path)
    return changes


def _fold_folders(root: str, files: list[dict], keep: set[str]) -> list[dict]:
    """``files`` with each folder git has nothing of as one line, ``n`` files,
    as git's own status shows it. A file in ``keep`` keeps its line."""
    if not any(f.get("new") and "/" in f["path"] for f in files):
        return files
    listed = _git(root, "ls-files", "-z", "--others", "--exclude-standard", "--directory", "--no-empty-directory")
    folders = tuple(p for p in (listed or "").split("\0") if p.endswith("/"))
    inside: dict[str, list[dict]] = {}
    rows: list = []                      # a file's line, or the name of its folder at the first of its files
    for f in files:
        folder = next((d for d in folders if f["path"].startswith(d) and f["path"] != d), "") if f.get("new") else ""
        if not folder or f["path"] in keep:
            rows.append(f)
            continue
        if folder not in inside:
            rows.append(folder)
        inside.setdefault(folder, []).append(f)
    out: list[dict] = []
    for row in rows:
        if isinstance(row, dict):
            out.append(row)
        elif len(group := inside[row]) == 1:
            out.append(group[0])
        else:
            out.append({"path": row, "add": sum(f["add"] for f in group), "del": 0, "new": True, "n": len(group)})
    return out


def _in_repo(root: str, cwd: str, paths: list[str]) -> set[str]:
    """Paths a tool named, as git names them: relative to the repository. The
    folder is followed, the file is not: a link is a file of its own."""
    def real(path: str) -> str:
        # Windows keeps this prefix on a long path only: two forms do not compare.
        found = os.path.realpath(path)
        unc = "\\\\?\\UNC\\"
        return "\\\\" + found.removeprefix(unc) if found.startswith(unc) else found.removeprefix("\\\\?\\")

    out = set()
    for path in paths:
        try:
            folder, name = os.path.split(os.path.join(cwd, path))
            out.add(os.path.relpath(os.path.join(real(folder), name), real(root)).replace(os.sep, "/"))
        except (OSError, ValueError):
            continue
    return out


def work_stamp(cwd: str, prev_head: str = "", since: str = "", *, before: dict | None = None,
               touched: list[str] | None = None, earlier: list[dict] | None = None, home: str = "") -> dict | None:
    """What the working tree at ``cwd`` looks like right now, for one turn.

    ``head`` — the commit HEAD points at. ``commits`` — the shas reachable
    from HEAD but not from ``prev_head``, oldest first: exactly the commits
    made since the last stamp, whoever else was committing to the same
    repo. ``dirty`` — the uncommitted change: tracked files by numstat,
    untracked files by their line count (text, under a megabyte; the first
    ``_UNTRACKED_MAX_FILES`` of them, the rest are listed and counted as
    files only, and the stamp says ``capped``). ``dirty`` is None when git
    did not answer: unknown, which is not the same as clean. A folder wholly
    outside git is one line of ``paths``, but for the files this turn
    ``touched`` or changed, in its ``earlier`` stamps too: gitwork takes one
    without a line for deleted. Those name their files from ``home``, the
    chat's folder. The totals count every file.
    """
    if not cwd or not os.path.isdir(cwd):
        return None
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if not top:
        return None
    root = top.strip()
    head = (_git(root, "rev-parse", "HEAD") or "").strip()
    if not head:
        return None

    commits: list[str] = []
    if prev_head and prev_head != head:
        listed = _git(root, "rev-list", "--reverse", f"{prev_head}..{head}")
        if listed is not None:
            commits = [x.strip() for x in listed.splitlines() if x.strip()]
        else:
            # The previous HEAD is gone (rebase, reset): this one commit at
            # least is new; the rest is unknowable, and we say so.
            commits = [head]
    if since:
        # A chat's first stamp: the commits made since its first turn began
        # count too, whatever HEAD was noted before it (a hook that first
        # saw the chat after the turn noted the HEAD the turn had made). From
        # a second after the start: git's --since is to the second and
        # inclusive, and a commit made just before the message is not this turn's.
        try:
            after = (datetime.fromisoformat(since) + timedelta(seconds=1)).isoformat(timespec="seconds")
        except ValueError:
            after = since
        dated = _git(root, "rev-list", "--reverse", f"--since={after}", head)
        for sha in (x.strip() for x in (dated or "").splitlines()):
            if sha and sha not in commits:
                commits.append(sha)

    numstat = _git(root, "diff-index", "-M", "--numstat", "HEAD", "--")
    others = _git(root, "ls-files", "-z", "--others", "--exclude-standard")
    if numstat is None or others is None:
        return {"head": head, "commits": commits, "dirty": None}

    files: list[dict] = []
    for line in numstat.splitlines():
        cols = line.split("\t")
        if len(cols) != 3:
            continue
        a, d, path = cols
        files.append({"path": shared.numstat_path(path), "add": int(a) if a.isdigit() else 0,
                      "del": int(d) if d.isdigit() else 0})
    setup = _backend_module("setup_work")
    new = [path for path in others.split("\0") if path and not setup.is_setup_artifact(Path(root), path)]
    changed = _dirty_changes(root, before, [f["path"] for f in files] + new)
    # The files with a line of their own: what this turn named or changed.
    own = _in_repo(root, cwd, touched or []) | set(changed)
    for one in earlier or []:
        own |= _in_repo(root, home or cwd, one.get("touched") or []) | set(one.get("dirty_changed") or [])
    lines: dict[str, int] = {}
    budget, capped = _UNTRACKED_MAX_TOTAL, False
    most = _UNTRACKED_MAX_FILES + len(own.intersection(new))
    for path in sorted(new, key=lambda path: path not in own):      # its own first, and past the limit
        if len(lines) >= most or budget <= 0:
            capped = True
            break
        lines[path] = 0
        try:
            full = os.path.join(root, path)
            size = os.path.getsize(full)
            if size <= min(_UNTRACKED_MAX_BYTES, budget):
                with open(full, "rb") as fh:
                    lines[path] = fh.read().count(b"\n")
                budget -= size
        except OSError:
            continue
    files += [{"path": path, "add": lines.get(path, 0), "del": 0, "new": True} for path in new]

    dirty: dict = {
        "files": len(files),
        "add": sum(f["add"] for f in files),
        "del": sum(f["del"] for f in files),
    }
    if capped:
        dirty["capped"] = True
    stamp: dict = {"head": head, "commits": commits, "dirty": dirty}
    if before is not None:
        stamp["dirty_changed"] = changed
    dirty["paths"] = _fold_folders(root, files, own)[:200]
    return stamp


_yymm_dd = shared.yymm_dd


STANDUP_STATE = "standup_state.json"
STANDUP_CLAIM_S = 45 * 60   # mirrors backend/backend/standuplib.py


def _standup_chat_counts(data_root: Path, project: str, day: datetime) -> tuple[int, int, int]:
    """Count yesterday's turns. Reuse observations only for the same file version."""
    date = day.strftime("%Y-%m-%d")
    boundary = datetime(day.year, day.month, day.day).timestamp()
    stamp = re.compile(rf"^## Turn \d+ · {date}T", re.MULTILINE)
    # Windows st_ctime is the creation time. A same-size rewrite that
    # restores the mtime would otherwise look like the old file.
    can_cache = sys.platform != "win32" and chatstore.is_code(project)
    cache = data_root / ".catalogue" / "standup" / f"{project}.json" if can_cache else None
    previous: dict = {}
    if cache is not None:
        try:
            saved = json.loads(cache.read_text(encoding="utf-8"))
            if saved.get("day") == date and isinstance(saved.get("chats"), dict):
                previous = saved["chats"]
        except (OSError, ValueError, AttributeError):
            pass

    def version(stat):
        return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]

    current: dict = {}
    messages = chats = chars = 0
    for _project, agent, folder in chatstore.iter_chats(data_root, project, has="chat.md", sort=False):
        chat = folder / "chat.md"
        try:
            first = chat.stat()
            if first.st_mtime < boundary:
                continue
            sig = version(first)
            entry = previous.get(agent)
            if (isinstance(entry, list) and len(entry) == 3 and entry[0] == sig
                    and all(type(value) is int and 0 <= value <= first.st_size for value in entry[1:])):
                count, size = entry[1:]
                current[agent] = entry
            else:
                with chat.open("rb") as source:
                    body = source.read()
                    finished = version(os.fstat(source.fileno()))
                text = body.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                count = size = 0
                for turn in re.split(r"(?m)^(?=## Turn )", text):
                    if stamp.match(turn) and not turn.partition("\n")[0].endswith(pings.HEADER_SUFFIX):
                        count += 1
                        size += len(turn)
                if cache is not None and len(body) == first.st_size and sig == finished and sig == version(chat.stat()):
                    current[agent] = [sig, count, size]
        except OSError:
            continue
        if count:
            messages += count
            chats += 1
            chars += size

    if cache is not None and current != previous:
        # The chat is the source. An interrupted cache write only means that
        # the next hook counts again, so this file needs no fsync.
        temporary = None
        try:
            cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache.parent,
                                             prefix=".standup-", delete=False) as staged:
                temporary = Path(staged.name)
                json.dump({"day": date, "chats": current}, staged, separators=(",", ":"))
            shared.replace_file(temporary, cache)
        except OSError:
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
    return messages, chats, chars


def _standup_owed(data_root: Path, project: str) -> dict | None:
    """Yesterday's standup for this project, if it is owed and nobody has it.

    The standup is the project's, not the agent's: one per day, written from
    every chat of that day (backend/backend/standuplib.py). Read from files,
    because the hook runs with no server: the chat logs for the messages,
    standups.csv for one already written, standup_state.json for a claim by
    another agent or a postpone by the operator.
    """
    if chatstore is None:
        return None   # no listing of the project's chats without it: skipped this turn
    now = datetime.now()
    then = now - timedelta(days=1)
    day = _yymm_dd(then)
    for row in _read_csv(data_root / "standups.csv"):
        if str(row.get("project") or "") != project:
            continue
        covers = str(row.get("for_date") or "")
        if not covers:
            # An older standup names no day: it covers the day before it was written.
            try:
                made = datetime.strptime(str(row.get("created_date") or ""), "%y%m-%d")
                covers = f"{(made - timedelta(days=1)):%y%m-%d}"
            except ValueError:
                covers = ""
        if covers == day:
            return None
    try:
        state = json.loads((data_root / STANDUP_STATE).read_text(encoding="utf-8")).get(f"{project}|{day}") or {}
    except (OSError, ValueError, AttributeError):
        state = {}
    claim = state.get("claim") or {}
    if claim and time.time() - float(claim.get("at") or 0) < STANDUP_CLAIM_S:
        return None
    if float(state.get("postponed_until") or 0) > time.time():
        return None
    messages, chats, chars = _standup_chat_counts(data_root, project, then)
    if not messages:
        return None
    try:
        settings = json.loads((data_root / "settings.json").read_text(encoding="utf-8-sig"))
        prefs = settings.get("standup") or {}
        map_model = str((settings.get("map") or {}).get("model") or "opus")
    except (OSError, ValueError, AttributeError):
        prefs, map_model = {}, "opus"
    model = str(prefs.get("model") or "opus")
    return {"date": day, "messages_n": messages, "chats_n": chats, "chars": chars,
            "model": model if _MODEL_NAME.match(model) else "opus",
            "map_model": map_model if _MODEL_NAME.match(map_model) else "opus",
            "ask": prefs.get("ask") is not False}


# A model the operator chose: one of the names offered, or one they typed
# (OpenCode's carry the provider: openai/gpt-6-luna).
_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")

#: "chat": the helper runs on the model of the chat that starts it.
CHAT_MODEL = "chat"
#: The setting for each tool under standup.* and map.*, and its default.
_HELPER_KEYS = {"claude": ("model", "opus"), "codex": ("model_codex", CHAT_MODEL), "opencode": ("model_opencode", CHAT_MODEL)}


def _helper_models(data_root: Path) -> dict[str, dict[str, str]]:
    """The model Settings give each helper, per tool (Settings › Agents):
    {"standup": {"claude": "opus", "codex": "chat", …}, "map": {…}}."""
    try:
        settings = json.loads((Path(data_root) / "settings.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        settings = {}
    out: dict[str, dict[str, str]] = {}
    for job in ("standup", "map"):
        section = settings.get(job) if isinstance(settings, dict) and isinstance(settings.get(job), dict) else {}
        out[job] = {}
        for tool, (key, default) in _HELPER_KEYS.items():
            model = str(section.get(key) or default)
            out[job][tool] = model if _MODEL_NAME.match(model) else default
    return out


def _map_model(data_root: Path) -> str:
    """The model Settings give the map helper in Claude Code."""
    return _helper_models(data_root)["map"]["claude"]


def _tool_key(tool: str) -> str:
    return "codex" if tool == "codex" else "opencode" if tool == "opencode" else "claude"


def helper_offer(tool: str, job: str, model: str) -> tuple[str, str]:
    """How this tool starts the helper for a job ("standup" or "map") on the
    model Settings give, and what else the user may pick: (on, other).
    Claude Code names a model per helper (the Agent tool's model); Codex too
    (spawn_agent's model); OpenCode runs a subagent on the model its config
    gives — the plugin defines sp-standup and sp-map from Settings."""
    t = _tool_key(tool)
    if t == "codex":
        on = ("a helper agent on this chat's model (spawn_agent without model)" if model == CHAT_MODEL
              else f"a helper agent on {model} (spawn_agent with model \"{model}\")")
        return on, "another model your spawn_agent lists"
    if t == "opencode":
        if model == CHAT_MODEL:
            return "a helper agent on this chat's model (the task tool, subagent_type general)", ""
        return (f"a helper agent on {model} (the task tool, subagent_type sp-{job})",
                "this chat's model (subagent_type general)")
    return f"a helper agent on {model} (the Agent tool with model)", "another model: haiku, sonnet or opus"


def _read_csv(path: Path) -> list[dict]:
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    except (OSError, csv.Error):
        return []


def _scan_without_files(data_root: Path, project: str, meta: dict, scans: list[dict] | None = None) -> str | None:
    """Id of the project's latest recent scan that no file entry references."""
    return _scan_without_entry(data_root, project, meta, ledger="files.csv", notified_key="files_notified",
                               scans=scans)


def _scan_without_entry(
    data_root: Path, project: str, meta: dict, *, ledger: str, notified_key: str,
    scans: list[dict] | None = None,
) -> str | None:
    """Id of the project's latest recent scan that no row of ``ledger`` references.

    "Recent" = today or yesterday, so an old forgotten scan does not haunt
    every new session; ``meta[notified_key]`` makes it one notice per scan
    per agent. Files and architecture entries both hang off a scan this way.
    ``scans``: the rows of scans.csv, from a caller that asks twice.
    """
    scans = [
        r for r in (_read_csv(data_root / "scans.csv") if scans is None else scans)
        if r.get("project") == project and r.get("id")
    ]
    if not scans:
        return None
    latest = max(scans, key=lambda r: (r.get("created_date") or "", r.get("created_time") or ""))
    now = datetime.now()
    recent = {_yymm_dd(now), _yymm_dd(now - timedelta(days=1))}
    if (latest.get("created_date") or "") not in recent:
        return None
    sid = latest["id"]
    if sid in (meta.get(notified_key) or []):
        return None
    covered = {
        r.get("trigger_id") for r in _read_csv(data_root / ledger)
    }
    return None if sid in covered else sid


def _sender(who: str) -> str:
    return "the operator, from Slightly Parallel's page" if who == msgs.OPERATOR else f"the agent {who}"


def _read_done_outcome(root: str, agent: str, turn: int) -> dict:
    return _read_capture_outcome("/api/done-tags/capture", root, agent, turn)


def _capture_outcome_url(route: str, root: str, agent: str, turn: int, *,
                         project: str = "", session_id: str = "") -> str:
    from urllib.parse import urlencode

    params: dict[str, str | int] = {"agent_id": agent, "capture_root": root, "capture_turn": turn}
    if project and session_id:
        params.update(project=project, session_id=session_id)
    return f"{server_url()}{route}?{urlencode(params)}"


def _read_capture_outcome(route: str, root: str, agent: str, turn: int, *,
                          project: str = "", session_id: str = "") -> dict:
    from urllib.request import ProxyHandler, build_opener

    url = _capture_outcome_url(route, root, agent, turn, project=project, session_id=session_id)
    try:
        # The hook is also usable offline and during a server restart.
        with build_opener(ProxyHandler({})).open(
            url, timeout=DONE_LOOKUP_TIMEOUT_S,
        ) as response:
            outcome = json.load(response)
    except (OSError, ValueError):
        return {}
    if isinstance(outcome, dict) and outcome.get("turn") == turn and not outcome.get("pending"):
        return outcome
    return {}


def _sudo_notice(signals: dict) -> str:
    lookup = signals.get("sudo_lookup")
    if not lookup or not lookup[3]:
        return "[slightly-parallel] #sudo — The capture could not verify this session. Approve from a verified chat."
    root, agent, project, session = lookup
    turn = signals["turn_number"]
    route = "/api/sudo/capture"
    result = _read_capture_outcome(route, root, agent, turn, project=project, session_id=session)
    if result.get("state") == "applied":
        answer = f"The operator's approval applied proposal {result['id']}."
        for field in result.get("fields", []):
            answer += f"\n- {field['task']} · {field['field']} = {field['value']!r}"
    elif result.get("state") == "stale":
        lines = [
            f"- {row['task']} · {row['field']} · "
            + (row.get("reason") or f"expected {row.get('expected')!r}, found {row.get('actual')!r}")
            for row in result["stale"]
        ]
        answer = f"Proposal {result['id']} changed before approval. The server applied no edits.\n" + "\n".join(lines)
    elif result.get("state") == "refused":
        answer = "Approval refused. " + result["reason"]
    else:
        url = _capture_outcome_url(route, root, agent, turn, project=project, session_id=session)
        answer = (f"Approval result pending confirmation for turn {turn}. "
                  f"Check this captured approval before proposing again: {url}")
    return "[slightly-parallel] #sudo — " + answer


#: The chats this hook run opened, for signal_changed_chats.
_TOUCHED: dict[Path, tuple[Path, str, str]] = {}

#: All a hook gives the server to take its «chat changed» signals, connect
#: and answer together. A server that is not there refuses at once on Linux
#: and macOS; on Windows a refused connection to localhost can take seconds,
#: so this is the ceiling of what the signal costs a hook anywhere.
CHAT_SIGNAL_TIMEOUT_S = 0.2


def _stop_token(folder: Path) -> str | None:
    """The chat's own token, made on first use (msgledger.STOP_TOKEN_FILE)."""
    from secrets import token_hex

    key = folder / msgs.STOP_TOKEN_FILE
    try:
        token = json.loads(key.read_text(encoding="utf-8"))["token"]
    except FileNotFoundError:
        token = token_hex(32)
        _atomic_write_json(key, {"token": token})
    return token if isinstance(token, str) else None


def signal_changed_chats() -> None:
    """Tell the running server which chats this hook wrote (tk_ffd17e5f), so
    a build the watcher starts can read them without walking every file. It
    starts no build: it matters when the watcher lost that chat's event and
    another event starts the build.

    Bounded and blind: one plain socket per chat, CHAT_SIGNAL_TIMEOUT_S for
    all of them, the request sent and the socket closed; no answer is read
    (the route only marks), and no http module is imported on the hook's
    path. Every error is swallowed. A lost signal is caught by the
    watcher's event or the server's periodic full walk. SP_CHAT_SIGNAL=0
    turns it off (the test suite does, so its hooks stay off the live server)."""
    touched = dict(_TOUCHED)
    _TOUCHED.clear()
    if not touched or os.environ.get("SP_CHAT_SIGNAL") == "0":
        return
    import socket

    deadline = time.monotonic() + CHAT_SIGNAL_TIMEOUT_S
    try:
        where = server_url().split("://", 1)[-1].split("/", 1)[0]
        host, _, port = where.rpartition(":")
        address = (host.strip("[]") or "127.0.0.1", int(port))
    except Exception:  # noqa: BLE001 — no server address, no signal
        return
    for folder, (root, project, agent) in touched.items():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            if not (folder / "meta.json").is_file():
                continue
            token = _stop_token(folder)
            if token is None:
                continue
            # The names are plain path components (the server refuses any
            # other): no quoting needed in the query.
            head = (f"GET /api/hooks/chat-changed?project={project}&agent={agent} HTTP/1.1\r\n"
                    f"Host: {where}\r\n{msgs.STOP_PROOF_HEADER}: {msgs.stop_proof(root, token)}\r\n"
                    "Connection: close\r\n\r\n").encode("ascii")
            with socket.create_connection(address, timeout=remaining) as conn:
                conn.settimeout(max(0.001, deadline - time.monotonic()))
                conn.sendall(head)
        except Exception:  # noqa: BLE001 — a signal never fails a hook
            continue


def terminal_types(root: str, agent: str, meta_path: Path) -> bool:
    """Does Slightly Parallel's server type this chat's waiting messages into
    the terminal it runs in? Asked by Claude Code's Stop hook before it blocks
    a Stop for a message (tk_40450bfa): a block shows as "Stop hook reported a
    problem", the typed prompt does not. True only when the hook itself runs
    in an SP terminal (SP_TERMINAL), the chat's meta names that terminal (the
    one the server types into), and the server of this data root says it
    types there (GET /api/messages/terminal, msgdeliver.stop_leaves: the same
    check that picks "terminal"). Anything else, an unreachable server
    included, is False: the Stop blocks as before."""
    from http.client import HTTPException
    from secrets import token_hex
    from urllib.parse import urlencode
    from urllib.request import ProxyHandler, Request, build_opener

    here = os.environ.get("SP_TERMINAL", "").strip()
    if not here:
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict) or str(meta.get("terminal") or "") != here:
        return False
    try:
        key = meta_path.parent / msgs.STOP_TOKEN_FILE
        try:
            token = json.loads(key.read_text(encoding="utf-8"))["token"]
        except FileNotFoundError:
            token = token_hex(32)
            _atomic_write_json(key, {"token": token})
        if not isinstance(token, str):
            return False
        params = urlencode({"agent_id": agent, "terminal": here})
        request = Request(f"{server_url()}/api/messages/terminal?{params}",
                          headers={msgs.STOP_PROOF_HEADER: msgs.stop_proof(root, token)})
        with build_opener(ProxyHandler({})).open(request, timeout=DONE_LOOKUP_TIMEOUT_S) as response:
            got = json.load(response)
    except (OSError, ValueError, TypeError, KeyError, HTTPException):
        return False
    # Older servers return a broader verdict without checking the proof.
    return isinstance(got, dict) and len(got) == 1 and got.get("types") is True


def _done_outcome_notice(outcome: dict) -> str:
    tasks = outcome.get("tasks") or []
    moved = [row["id"] for row in tasks if row["result"] == "moved"]
    lines = ["Closed " + ", ".join(moved) + "." if moved else "No task moved."]
    for result, label in (("already", "Already done"), ("archived", "Archived")):
        ids = [row["id"] for row in tasks if row["result"] == result]
        if ids:
            lines.append(label + " · " + ", ".join(ids) + ".")
    reasons = {"mentioned": "mentioned outside the explicit list", "other_project": "not a project of this agent",
               "history": "earlier in this chat"}
    doubt = [f"{row['id']} ({reasons[row['reason']]})" for row in outcome.get("doubt") or []]
    if doubt:
        lines.extend(["Needs confirmation · " + ", ".join(doubt) + ".",
                      "Copy and send this line to close those tasks.", outcome["confirmation"]])
    return "\n".join(lines) + "\n"


#: What an agent may and may not do with a task the operator marked «think».
THINK_RULE = ("An agent never picks it up, starts it or finishes it: the server refuses your status, lane and "
              "assignee changes, your task op done, archiving and moving it to another project while the mark "
              "is on. You may read it, comment "
              "(task {op: \"update\", id, note}), add notes, evidence and links, propose options and ask the operator. "
              "Only the operator removes the mark (the badge's × on the board, or #think-off tk_…).")


def _think_card(said: str, where: dict | None) -> dict:
    """The card a #think message makes, picked as the server picks it
    (hookshared.pick_task_hit): ``{"creates", "doing", "refused"}``. Braces
    the server refuses make no card, so nothing gets the mark."""
    hit = shared.pick_task_hit(list(_TASK_CMD_RE.finditer(said or "")))
    if hit is None:
        return {"creates": False, "doing": False, "refused": False}
    tag = hit.group(1).lower()
    got = (where or {}).get("now" if tag.startswith("now") else "task") or {}
    if got.get("refusal"):
        return {"creates": False, "doing": False, "refused": True}
    return {"creates": True, "doing": tag in ("now", "now-doing"), "refused": False}


def _think_notice(name: str, ids: list[str], creates: bool, doing: bool = False, refused: bool = False) -> str:
    """The #think / #think-off notice: which tasks, and the rule."""
    if name == "think-off":
        if not ids:
            return ("[slightly-parallel] #think-off — no task named: ask the operator which one, in one line; "
                    "they answer with #think-off tk_…. Nothing to write.")
        return (f"[slightly-parallel] #think-off — the server removes the operator's think mark from {', '.join(ids)}. "
                "Nothing to write; the task is an ordinary one again.")
    if ids:
        return (f"[slightly-parallel] #think — the server marks {', '.join(ids)} as the operator's to think through. "
                "Nothing to write. " + THINK_RULE)
    if refused:
        return ("[slightly-parallel] #think — the task command in this message is refused (its notice says why), "
                "so no card is made and nothing gets the think mark. Nothing to write. " + THINK_RULE)
    if creates and doing:
        return ("[slightly-parallel] #think — the task this message makes goes to doing, as #now asks, and carries "
                "the think mark: write it as #now says, and the server sets the mark. Prepare it — gather context, "
                "propose options — and ask the operator before acting on it. " + THINK_RULE)
    if creates:
        return ("[slightly-parallel] #think — the task this message makes carries the think mark: write it as the "
                "other command in the message says, and the server sets the mark. Do not start it. " + THINK_RULE)
    return ("[slightly-parallel] #think — no task named: ask the operator which one, in one line; they answer "
            "with #think tk_…. Nothing to write. " + THINK_RULE)


def _pid_is_alive_other(pid: int) -> bool:
    """True when ``pid`` is another currently running process (not our own PID)."""
    return pid != os.getpid() and shared.process_started(pid) is not None


def _stop_boundaries(meta: dict, sid: str, path: str) -> list[tuple[str, float]]:
    saved = meta.get("compact_keys")
    if not isinstance(saved, dict) or saved.get("sid") != sid or saved.get("path") != path:
        return []
    pairs = saved.get("pairs")
    if not isinstance(pairs, list):
        return []
    return [(p[0], p[1]) for p in pairs if isinstance(p, list) and len(p) == 2
            and isinstance(p[0], str) and type(p[1]) in (float, int) and 0 <= p[1] <= sys.float_info.max]


def _tail_start(fh: Any, size: int, pos: int) -> int:
    """Use complete records only, including on first contact or after a replacement."""
    start = pos if 0 < pos <= size else max(0, size - COMPACT_TAIL_BYTES)
    if start:
        fh.seek(start - 1)
        if fh.read(1) != b"\n":
            fh.readline(size - start)
            return fh.tell()
    return start


def _checked_scan_pos(fh: Any, path: str, prev: Any, sid: str | None = None) -> int:
    stat = os.fstat(fh.fileno())
    if not isinstance(prev, dict) or prev.get("file") != [path, stat.st_dev, stat.st_ino]:
        return 0
    if sid is not None and prev.get("sid") != sid:
        return 0
    pos = prev.get("pos")
    if type(pos) is not int or not 0 < pos <= stat.st_size:
        return 0
    fh.seek(max(0, pos - CHAT_TAIL_BYTES))
    anchor = hashlib.sha256(fh.read(min(pos, CHAT_TAIL_BYTES))).hexdigest()
    return pos if anchor == prev.get("anchor") else 0


def _transcript_open_position(path: str) -> dict | None:
    """Save the answer start separately from SessionStart and usage cursors."""
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            fh.seek(max(0, st.st_size - CHAT_TAIL_BYTES))
            tail = fh.read(min(st.st_size, CHAT_TAIL_BYTES))
            if b"\n" not in tail and st.st_size > len(tail):
                fh.seek(max(0, st.st_size - COMPACT_TAIL_BYTES))
                tail = fh.read(min(st.st_size, COMPACT_TAIL_BYTES))
            pos = fh.tell() - len(tail) + tail.rfind(b"\n") + 1 if b"\n" in tail else 0
            fh.seek(max(0, pos - CHAT_TAIL_BYTES))
            return {"file": [path, st.st_dev, st.st_ino], "pos": pos,
                    "anchor": hashlib.sha256(fh.read(min(pos, CHAT_TAIL_BYTES))).hexdigest()}
    except OSError:
        return None


def _overtaken_pos(meta: dict, path: str) -> int:
    # The prompt cursor never advances the Stop usage checkpoint.
    try:
        with open(path, "rb") as fh:
            stat = os.fstat(fh.fileno())
            prev = meta.get("pending_claude_pos")
            if isinstance(prev, dict):
                return _checked_scan_pos(fh, path, prev) or _tail_start(fh, stat.st_size, 0)
            stop = meta.get("transcript_pos")
            pos = stop.get("pos") if isinstance(stop, dict) and stop.get("path") == path else 0
            return _tail_start(fh, stat.st_size, pos if type(pos) is int else 0)
    except OSError:
        return 0


def _scan_compacts(path: str, sid: str, meta: dict) -> tuple[list[tuple[str, float]], dict]:
    """Only a fully read line advances the prompt cursor. Never touch usage accounting."""
    if not path:
        return [], {}
    try:
        with open(path, "rb") as fh:
            stat = os.fstat(fh.fileno())
            identity = [path, stat.st_dev, stat.st_ino]
            size = stat.st_size
            prev = meta.get("compact_scan")
            stop = meta.get("transcript_pos")
            stopped = stop.get("pos") if isinstance(stop, dict) and stop.get("path") == path else 0
            if type(stopped) is not int or stopped < 0:
                stopped = 0
            pos = _checked_scan_pos(fh, path, prev, sid)
            # Legacy Stop offsets prove neither file identity nor continuity.
            # Only a verified prompt cursor can use a newer Stop on this file.
            if pos and isinstance(prev, dict) and pos < stopped <= size and prev.get("stop") != stopped:
                pos = stopped
            start = _tail_start(fh, size, pos)
            # A cold tail can begin inside a giant unfinished JSONL record.
            # Leave its start to Stop's segment reader, which knows the full line.
            partial = isinstance(prev, dict) and prev.get("partial") and pos and (
                prev.get("stop") == stopped or stopped < pos or stopped > size
            )
            if start == size and size and not pos:
                partial = True
            fh.seek(start)
            found: dict[str, float] = {}
            end = start
            while end < size:
                raw = fh.readline(size - end)
                if not raw.endswith(b"\n"):
                    break
                offset = end
                end += len(raw)
                if b"compact" not in raw and b"summary" not in raw and b"isCompactSummary" not in raw:
                    continue
                try:
                    rec = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(rec, dict) and (pair := shared.compact_boundary(rec, raw, offset)):
                    found.setdefault(*pair)
            fh.seek(max(0, end - CHAT_TAIL_BYTES))
            anchor = hashlib.sha256(fh.read(min(end, CHAT_TAIL_BYTES))).hexdigest()
            scan = {"file": identity, "sid": sid, "pos": end, "anchor": anchor, "stop": stopped}
            if partial:
                scan["partial"] = True
            if found:
                key = next(reversed(found))
                scan["last"] = [key, found[key]]
            elif isinstance(prev, dict) and pos and start == pos and prev.get("last"):
                scan["last"] = prev["last"]
            return list(found.items()), scan
    except OSError:
        return [], {}


def _strip_inherit_trailing_punct(raw: str) -> str:
    """Candidate stem after removing at most one trailing clause punctuation mark."""
    tok = raw
    if len(tok) > 1 and tok.endswith((",", ";", ".")) and not tok.endswith(".."):
        tok = tok[:-1]
    if len(tok) > 1 and tok.endswith(")") and "(" not in tok:
        tok = tok[:-1]
    return tok


def _is_inherit_prose_token(tok: str) -> bool:
    cand = _strip_inherit_trailing_punct(tok)
    return cand in ("—", "–") or cand.isalpha()


def _is_valid_inherit_chat_id(cid: str) -> bool:
    return bool(_INHERIT_CHAT_ID_RE.fullmatch(cid)) and not cid.endswith(".") and ".." not in cid


def _validate_inherit_arg(tok: str) -> str | None:
    if tok.count(":") > 1:
        return f"invalid #inherit cutoff {tok!r}; expected <chat_id>:<positive_turn>"
    if ":" in tok:
        pid, _, turn_raw = tok.partition(":")
        if not _is_valid_inherit_chat_id(pid):
            return f"invalid parent chat ID {pid!r}"
        if _INHERIT_ASCII_DIGITS_RE.fullmatch(turn_raw) is None or not turn_raw.strip("0") or len(turn_raw) > MAX_INHERIT_TURN_DIGITS:
            return f"invalid #inherit cutoff {tok!r}; expected <chat_id>:<positive_turn>"
        return None
    if not _is_valid_inherit_chat_id(tok):
        return f"invalid parent chat ID {tok!r}"
    return None


def _clean_inherit_arg(raw: str, *, allow_cutoff: bool) -> str:
    """Strip trailing clause punctuation ONLY when the remaining stem is a valid target."""
    if allow_cutoff:
        if _validate_inherit_arg(raw) is None:
            return raw
        stem = _strip_inherit_trailing_punct(raw)
        return stem if (stem != raw and _validate_inherit_arg(stem) is None) else raw
    if _is_valid_inherit_chat_id(raw):
        return raw
    stem = _strip_inherit_trailing_punct(raw)
    return stem if (stem != raw and _is_valid_inherit_chat_id(stem)) else raw


def _strip_closing_wrappers(tail: str) -> str:
    """Track the last contiguous run in one pass, even on a long malformed suffix."""
    end = start = 0
    tail = tail.rstrip("\r")
    for wrapper in _CLOSING_WRAPPER_RE.finditer(tail):
        if wrapper.start() != end:
            start = wrapper.start()
        end = wrapper.end()
    return tail[:start] if end == len(tail) else tail


def _inherit_segment(said: str, start: int, end: int) -> str:
    """Only a known tag after the first argument can end this command.

    Scan up to the next boundary without copying the remaining line for each tag.
    command_text doubles the hash of masked tags.
    """
    first = _INHERIT_FIRST_TOKEN.search(said, start, end)
    if first:
        for marker in _INHERIT_NEXT_HASH.finditer(said, first.end(), end):
            token = "#" + said[marker.end():min(end, marker.end() + MAX_MASKED_TAG_SCAN)]
            if any(pat.match(token) for pat in (_COMMAND_RE, _ANY_TAG_RE, _EVIDENCE_RE)):
                return said[start:marker.start()]
    return _strip_closing_wrappers(said[start:end])


def _parse_inherit_commands(
    user_text: str,
    *,
    quote_spans: tuple[tuple[int, int], ...] = (),
) -> list[tuple[str, list[str], str | None]]:
    """Extract ordered ``('inherit' | 'inherit-off', tokens, parse_error)`` triples after ``shared.command_text``.

    Inspects the raw remainder of the line before stripping only known hook closing wrappers
    (``</pasted_content…>``, ``</USER_REQUEST>``) and subsequent genuine SP commands after at least
    one argument, so glued symbols, arbitrary ``</…>`` tags, unknown ``#…`` tokens, or Unicode digits
    can never silently clear ``lineage.json`` or trigger partial writes.
    """
    said = shared.command_text(user_text or "", quote_spans=quote_spans)
    if not said or "#inherit" not in said.lower():
        return []
    out: list[tuple[str, list[str], str | None]] = []
    cursor = line_end = 0
    while (m := _INHERIT_TAG_RE.search(said, cursor)) is not None:
        kind = m.group(1).lower()
        if m.end() > line_end:
            nl = said.find("\n", m.end())
            line_end = len(said) if nl == -1 else nl
        cursor = line_end
        segment = _inherit_segment(said, m.end(), line_end)
        if segment and segment[0] not in (" ", "\t", "\r"):
            out.append((kind, [], f"unexpected token immediately after #{kind}: {segment[:24]!r}"))
            continue

        if kind == "inherit-off":
            if segment.strip() == "":
                out.append((kind, [], None))
                continue
            raw_tokens = segment.split()
            tok0 = _clean_inherit_arg(raw_tokens[0], allow_cutoff=False)
            if ":" in tok0 or not _is_valid_inherit_chat_id(tok0):
                out.append((kind, [], f"invalid target chat ID {raw_tokens[0]!r} after #inherit-off"))
                continue
            rest = raw_tokens[1:]
            if rest and not all(_is_inherit_prose_token(t) for t in rest):
                out.append((kind, [], f"#inherit-off accepts at most one parent chat id (unexpected: {rest[0]!r})"))
                continue
            cursor = m.end() + len(segment)
            out.append((kind, [tok0], None))
            continue

        if segment.strip() == "":
            out.append((kind, [], "specify at least one parent chat id after #inherit"))
            continue
        raw_tokens = segment.split()
        selected: list[str] = []
        parse_error: str | None = None
        while len(raw_tokens) > 1 and _is_inherit_prose_token(raw_tokens[-1]):
            raw_tokens.pop()
        for raw_tok in raw_tokens:
            tok = _clean_inherit_arg(raw_tok, allow_cutoff=True)
            err = _validate_inherit_arg(tok)
            if err is not None:
                selected = []
                parse_error = err
                break
            selected.append(tok)
        if parse_error is None:
            cursor = m.end() + len(segment)
        out.append((kind, selected, parse_error))
    return out


def _parse_inherit_token_specs(tokens: list[str]) -> list[tuple[str, int | None]]:
    """Parse ``['parent-a', 'parent-b:5']`` into ``[('parent-a', None), ('parent-b', 5)]``."""
    if not tokens:
        raise ValueError("specify at least one parent chat id after #inherit")
    specs: list[tuple[str, int | None]] = []
    for tok in tokens:
        err = _validate_inherit_arg(tok)
        if err is not None:
            raise ValueError(err)
        if ":" in tok:
            pid, _, turn_raw = tok.partition(":")
            specs.append((pid, int(turn_raw)))
        else:
            specs.append((tok, None))
    return specs


def _known_session_ids_for_agent(data_root: Path, agent_id: str) -> set[str]:
    """Collect Claude Code session IDs recorded in ``meta.json`` for ``agent_id`` (read-only)."""
    out: set[str] = set()
    if chatstore is None or not agent_id:
        return out
    for _proj, folder in chatstore.folders_of(data_root, agent_id, has="meta.json"):
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        sid = str(meta.get("session_id") or "").strip()
        if sid:
            out.add(sid)
        raw_sessions = meta.get("sessions")
        for s in (raw_sessions if isinstance(raw_sessions, list) else []):
            if isinstance(s, str) and s.strip():
                out.add(s.strip())
    return out


def _resolve_agents_by_session_id(data_root: Path, session_id: str) -> list[str]:
    """Find live chat agent IDs whose ``meta.json`` owns ``session_id`` (read-only)."""
    found: list[str] = []
    if chatstore is None or not session_id:
        return found
    for _proj, agent_id, folder in chatstore.iter_chats(data_root, has="meta.json", sort=False):
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        sids = {str(meta.get("session_id") or "").strip()}
        raw_sessions = meta.get("sessions")
        for s in (raw_sessions if isinstance(raw_sessions, list) else []):
            if isinstance(s, str) and s.strip():
                sids.add(s.strip())
        if session_id in sids and agent_id not in found:
            found.append(agent_id)
    return found


def _map_parent_message_uuid_to_turn(
    data_root: Path,
    parent_id: str,
    parent_session_id: str,
    message_uuid: str,
    *,
    sibling_dir: Path | None = None,
    retry_io: bool = False,
) -> int | None:
    """Unambiguously map a parent transcript ``messageUuid`` to a completed SP turn in ``parent_id``.

    Returns ``None`` whenever the transcript is unavailable or the mapping is ambiguous.
    """
    if not message_uuid or chatstore is None or chatmarkup is None:
        return None
    parent_folder: Path | None = None
    transcript_candidates: list[Path] = []
    for _proj, folder in chatstore.folders_of(data_root, parent_id, has="meta.json"):
        parent_folder = folder
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if retry_io and isinstance(exc, OSError):
                raise
            meta = {}
        tp = meta.get("transcript_pos") if isinstance(meta, dict) else None
        if isinstance(tp, dict) and isinstance(tp.get("path"), str) and tp["path"].strip():
            transcript_candidates.append(Path(tp["path"]))
        break
    if parent_folder is None:
        return None
    if sibling_dir is not None and parent_session_id:
        transcript_candidates.append(sibling_dir / f"{parent_session_id}.jsonl")

    parent_transcript = next((p for p in transcript_candidates if p.is_file()), None)
    if parent_transcript is None:
        return None

    turns = chatmarkup.parse_chat_turns(parent_folder / "chat.md")
    completed_turns = [int(t["turn"]) for t in turns if (t.get("user") or t.get("agent"))]
    if not completed_turns:
        return None
    max_turn = max(completed_turns)

    matches: list[int] = []
    current_turn = 0
    try:
        with open(parent_transcript, "rb") as fh:
            for raw in fh:
                try:
                    rec = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("isSidechain"):
                    continue
                rtype = rec.get("type")
                if rtype == "user":
                    content = (rec.get("message") or {}).get("content")
                    is_tool_result = isinstance(content, list) and any(
                        isinstance(p, dict) and p.get("type") == "tool_result" for p in content
                    )
                    if not is_tool_result:
                        current_turn += 1
                rec_uuid = str(rec.get("uuid") or "").strip()
                msg_id = str((rec.get("message") or {}).get("id") or "").strip()
                if message_uuid in (rec_uuid, msg_id):
                    if rtype == "user":
                        # A user prompt alone is not yet a completed turn; the last completed copied turn is current_turn - 1.
                        matches.append(current_turn - 1)
                    else:
                        matches.append(current_turn)
    except OSError:
        if retry_io:
            raise
        return None

    uniq = sorted(set(matches))
    if len(uniq) != 1:
        return None
    turn_val = uniq[0]
    if turn_val < 1 or turn_val > max_turn:
        return None
    return turn_val


def extract_raw_chat_md_reads(rec: dict[str, Any]) -> list[str]:
    """Extract target chat IDs from Claude Code assistant tool calls that read ``*/chats/<id>/chat.md``."""
    content = (rec.get("message") or {}).get("content")
    if rec.get("type") != "assistant" or not isinstance(content, list):
        return []
    out: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        inp = block.get("input")
        if not isinstance(inp, dict):
            continue
        for val in inp.values():
            if not isinstance(val, str) or "chat.md" not in val:
                continue
            for m in _RAW_CHAT_MD_RE.finditer(val):
                cid = m.group(1).strip()
                if cid and cid not in out:
                    out.append(cid)
    return out


_raw_open_turn = TurnCapture.open_turn


@functools.wraps(_raw_open_turn)
def _open_turn_with_memory_tag(
    self: TurnCapture,
    user_text: str,
    *,
    quiet: bool = False,
    deliver: bool = False,
    transcript_path: str = "",
    defer_restore: bool = False,
    **kwargs,
) -> dict:
    self._guide_pending = False
    self._carry_ack = None
    self._last_restore_mode = ""
    signals = _raw_open_turn(self, user_text, quiet=quiet, deliver=deliver,
                             transcript_path=transcript_path if defer_restore else "", **kwargs)
    quote_spans = signals.pop("_quote_spans", None)
    if (
        not quiet
        and not signals.get("codex_duplicate")
        and not signals.get("ping")
        and not signals.get("mid_turn_wake")
        and signals.get("message_stray") is None
        and not self.is_helper()
    ):
        cmds = signals.get("commands") or ()
        spooled_prompt = bool(signals.get("spooled")) and not msgs.MARKER_RE.match(user_text or "")
        if "memory" in cmds or "memory-off" in cmds or "inherit" in cmds or "inherit-off" in cmds or spooled_prompt:
            if quote_spans is None and spooled_prompt:
                quote_spans = tuple(
                    (sp.start, sp.end)
                    for sp in self._find_quote_spans(
                        user_text or "",
                        turn=int(signals.get("turn_number") or 0),
                        meta=self._load_meta(),
                    )
                )
        if "memory" in cmds or "memory-off" in cmds or spooled_prompt:
            toggle = shared.memory_tag_command(user_text or "", quote_spans=quote_spans or ())
            if toggle is not None:
                signals["memory_toggle"] = toggle
                self.apply_memory_tag(toggle)
                if deliver and not toggle:
                    signals["memory_reminder"] = None
                elif deliver and toggle and not signals.get("spooled") and not signals.get("memory_reminder"):
                    turn_no = int(signals.get("turn_number") or 0)
                    if turn_no > 1:
                        signals["memory_reminder"] = self.memory_reminder(turn_no) or None
                if toggle and deliver and not signals.get("spooled") and self._memory_enabled():
                    signals["memory_tag_guide"] = self._memory_start_notice().removeprefix(MEMORY_START_NOTICE)
        if "carry-brief" in cmds or signals.get("briefs_owed"):
            self.apply_carry_brief_gate(signals)
        if "inherit" in cmds or "inherit-off" in cmds or spooled_prompt:
            turn_no = int(signals.get("turn_number") or 0)
            inherit_notes = self.apply_inherit_commands(
                user_text or "",
                turn_number=turn_no,
                spool_event=signals.pop("_inherit_event", ""),
                session_ref=str(kwargs.get("session_ref") or ""),
                transcript_path=transcript_path,
                quote_spans=quote_spans or (),
            )
            if inherit_notes:
                signals["inherit_notices"] = inherit_notes
        if (
            not signals.get("message_in")
            and not msgs.MARKER_RE.match(user_text or "")
            and shared.operator_wrote(user_text or "")
            and (any(c in shared.TEAM_COMMANDS for c in cmds) or self.has_pending_team_ask())
        ):
            if quote_spans is None:
                quote_spans = tuple(
                    (sp.start, sp.end)
                    for sp in self._find_quote_spans(
                        user_text or "",
                        turn=int(signals.get("turn_number") or 0),
                        meta=self._load_meta(),
                    )
                )
            team_out = self.settle_team_turn(
                user_text or "",
                turn_number=int(signals.get("turn_number") or 0),
                session_ref=str(kwargs.get("session_ref") or ""),
                quote_spans=quote_spans or (),
            )
            if team_out.get("handled") and team_out.get("answer"):
                signals["team_answer"] = team_out["answer"]
                signals["team_command"] = team_out.get("command") or "team"
        if deliver and not defer_restore and self._has_pending_restore_file():
            turn_no = int(signals.get("turn_number") or 0)
            restored = self.run_pending_memory_restore(via="prompt", turn_number=turn_no if turn_no > 0 else None)
            if restored:
                signals["memory_restore_notice"] = restored
    return signals


TurnCapture.open_turn = _open_turn_with_memory_tag  # type: ignore[method-assign]


def format_signals(
    signals: dict, tool: str = "claude-code", *, cap: TurnCapture | None = None,
    before: str = "", after: str = "",
) -> str:
    """Human-readable context notice; empty when nothing is due. ``tool``:
    the one the notice is for, so a helper is offered the way it starts one."""
    notes = ["[slightly-parallel] " + " ".join(signals["capture_warnings"])] if signals.get("capture_warnings") else []
    tag_on = False
    models = signals.get("helper_models") or {}
    def offer(job: str, fallback: str) -> tuple[str, str]:
        return helper_offer(tool, job, (models.get(job) or {}).get(_tool_key(tool)) or fallback)
    ident = signals.get("identity")
    if ident:
        notes.append(
            f"[slightly-parallel] project {ident['project']} · your agent_id is "
            f"{ident['agent_id']} · now {ident['date']} {ident['time']}. The "
            "MCP tools stamp these for you; they are here for reference."
        )
    usage_told = False
    team_told = False
    for name in signals.get("commands") or []:
        skill, start = _COMMANDS[name]
        if name in _USAGE_COMMANDS:
            # The hook answered: the agent shows the answer as it is.
            if not usage_told and signals.get("usage_answer"):
                usage_told = True
                notes.append(
                    f"[slightly-parallel] #{name} — the hook's answer is below; show it to the user as it is "
                    "and add nothing to it.\n" + str(signals["usage_answer"]))
            continue
        if name in shared.TEAM_COMMANDS:
            if not team_told and signals.get("team_answer"):
                team_told = True
                notes.append(
                    f"[slightly-parallel] #{name} — the server's answer is below; show it to the user as it is "
                    "and add nothing to it.\n" + str(signals["team_answer"]))
            continue
        if name == "carry-brief" and (signals.get("briefs_owed") or signals.get("suppress_carry_brief")):
            continue  # briefs_owed names this message, or chat memory is on so #carry-brief needs no brief
        if name == "ping":
            notes.extend(f"[slightly-parallel] #ping — {line}." for line in signals.get("ping_commands") or [])
            continue
        if name in ("think", "think-off"):
            card = signals.get("think_card") or {}
            notes.append(_think_notice(name, (signals.get("think") or {}).get(name) or [],
                                       bool(card.get("creates")), bool(card.get("doing")),
                                       bool(card.get("refused"))))
            continue
        if name in ("easy", "easy-off") and (named := (signals.get("easy") or {}).get(name)):
            action = "sets the Easy mark on" if name == "easy" else "clears the Easy mark and claim on"
            notes.append(f"[slightly-parallel] #{name} — the server {action} {', '.join(named)}.")
            continue
        if name == "sudo":
            notes.append(_sudo_notice(signals))
            continue
        if name == "map":
            on, other = offer("map", signals.get("map_model") or "opus")
            notes.append(
                "[slightly-parallel] #map — ask the user now, before any other work, in one line: "
                f"\"Map the program now with {on}{', or ' + other if other else ''}, or later?\" Then stop and wait for "
                "the answer. Do not call map_material and do not start a helper before it. "
                f"Now: the skill {skill} holds the steps (from its step 2). Later: nothing more."
            )
            continue
        if name == "standup":
            on, other = offer("standup", "opus")
            notes.append(
                "[slightly-parallel] #standup — ask the user now, before any other work, in one line: "
                f"\"Write the standup now with {on}{', or ' + other if other else ''}, or later?\" "
                "Then stop and wait for the answer. Do not call standup_material and do not start a helper "
                f"before it. Then: the skill {skill} holds the steps (from its step 2), on the model the user named."
            )
            continue
        if name in ("memory", "memory-off"):
            toggle_val = signals.get("memory_toggle")
            if toggle_val is None:
                toggle_val = name == "memory"
            if (name == "memory") == bool(toggle_val):
                if chatmarkup is not None and hasattr(chatmarkup, "memory_tag_notice"):
                    if toggle_val:
                        tag_on = True
                    else:
                        notes.append(chatmarkup.memory_tag_notice(False))
                else:
                    notes.append(f"[slightly-parallel] #{name} — {start}.")
            continue
        if name in ("inherit", "inherit-off") and signals.get("inherit_notices"):
            continue
        if name == "due":
            notes.append(
                "[slightly-parallel] #due — the operator grants one scheduling write for the tasks named "
                "or created in this message. Create any #now or #task card first. "
                f"Use MCP tool task_control {{op: \"due\", turn: {signals['turn_number']}, changes}}. "
                "Set due_date, resurface_on or resurface_every_days from the operator's words "
                "and report the saved values in your reply."
            )
            continue
        notes.append(
            f"[slightly-parallel] #{name} — " + (f"the skill {skill} holds the steps. Start with {start}."
                                      if skill else f"{start}.")
        )
        lookup = signals.get("done_lookup")
        if name == "done" and lookup:
            capture_root, agent_id = lookup
            outcome = _read_done_outcome(capture_root, agent_id, signals["turn_number"])
            if outcome:
                notes[-1] += "\n" + _done_outcome_notice(outcome)
        where = (signals.get("task_where") or {}).get("task" if name == "task" else "now")
        if (name == "task" or name.startswith("now")) and where:
            notes[-1] += " " + where_notice(where)
    if not team_told and signals.get("team_answer"):
        tag_name = signals.get("team_command") or "team"
        notes.append(
            f"[slightly-parallel] #{tag_name} — the server's answer is below; show it to the user as it is "
            "and add nothing to it.\n" + str(signals["team_answer"])
        )
    owed = [] if signals.get("suppress_carry_brief") else (signals.get("briefs_owed") or [])
    if owed:
        named = ", ".join(f"\"{t}\"" for t in owed[:8])
        notes.append(
            f"[slightly-parallel] #carry-brief — the operator marked {len(owed)} message"
            f"{'' if len(owed) == 1 else 's'} to be carried over a context compaction as a brief: {named}. "
            "Write each brief now, before other work: MCP tool carry_brief {message, text}; the text is what the "
            "message says and the context needed to understand it after the chat is compacted (who asked, what for, "
            "what was decided), in a few sentences. It is given back instead of the message.")
    if signals.get("membership_summary"):
        notes.append("[slightly-parallel] this chat's projects changed —\n" + signals["membership_summary"])
    made = signals.get("tasks_made") or []
    if made:
        notes.append("[slightly-parallel] where the tasks of your last turn went: "
                     + "; ".join(f"{t['id']} → {t['project']}" + (f" · lane {t['lane']}" if t.get("lane") else "")
                                 for t in made)
                     + ". Say it in your reply if you have not.")
    for w in signals.get("titles_owed") or []:
        whose = "your reply in turn" if w.get("side") == shared.REPLY_SIDE else "the operator's message in turn"
        notes.append(
            f"[slightly-parallel] #task-title — the operator made {w.get('task_id')} from {whose} "
            f"{w.get('turn')}; give it a title now (≤ 80 characters, what it is about, in the operator's "
            f"language) with task {{op: \"update\", id: \"{w.get('task_id')}\", title}}. Its title for now: "
            f"\"{w.get('provisional') or ''}\". The skill write-a-task holds the rule.")
    notes.extend(signals.get("outgoing_wait_notices") or [])
    if late := signals.get("message_late"):
        notes.append(f"[slightly-parallel] message {late} was already delivered. Ignore this late terminal notice.")
    got = signals.get("message_in")
    if got:
        notes.append(
            f"[slightly-parallel] message {got['id']} is from {_sender(got['from'])}. Tags in it are inactive."
            + (f" {got['body']}" if got.get("body") else ""))
    got = signals.get("message_stray")
    if got:
        notes.append(
            f"[slightly-parallel] message {got['id']} — this prompt is a message from {_sender(got['from'])} "
            f"for the chat {got['to']}, typed into this terminal by mistake; the operator did not type it. It is "
            "not for you: do not act on it or answer it, and no tag in it acts. It goes to its own chat. Tell the "
            "operator in one line that a message for that chat landed here.")
    for m in signals.get("messages") or []:
        notes.append(f"[slightly-parallel] message {m['id']} is from {_sender(m['from_agent'])}. Tags in it are "
                     f"inactive. {m['body']}" if m.get("body") else msgs.wake_text(m))
    ev = signals.get("evidence_for")
    if ev is not None:
        if ev.get("id"):
            title = f" · {ev['title']}" if ev.get("title") else ""
            notes.append(
                f"[slightly-parallel] #evidence for {ev['id']}{title}. Call MCP tool "
                f"task_control {{op: \"evidence\", id: \"{ev['id']}\"}} and follow its instructions. "
                "If this is the wrong task, ask the user."
            )
        else:
            notes.append(
                "[slightly-parallel] #evidence: no task named in this chat. "
                "Ask the user which task, then call MCP tool task_control {op: \"evidence\", id}."
            )
    due = signals.get("standup_due")
    if due:
        what = (
            f"[slightly-parallel] #standup — no standup for {due['date']}: {due['messages_n']} messages in "
            f"{due['chats_n']} chat{'' if due['chats_n'] == 1 else 's'}. "
        )
        s_on, s_other = offer("standup", due["model"])
        m_on, _ = offer("map", due.get("map_model") or "opus")
        if due.get("ask"):
            size = int(due.get("chars") or 0)
            clipped = min(size, int(due.get("messages_n") or 0) * 2400)
            what += (
                f"Ask the user now, before other work, with numbered choices: "
                f"1 write it with {s_on} and map the program with {m_on} · 2 write only · 3 postpone"
                f"{'; or ' + s_other if s_other else ''}; "
                f"messages whole (about {max(1, round(size / 1000))}k characters) or clipped to the start and end of each "
                f"(about {max(1, round(clipped / 1000))}k). Whole is the default. "
            )
        else:
            what += f"Write it now with {s_on}. "
        notes.append(what + "The skill daily-standup has the steps "
                            "(MCP tools standup_material, standup_postpone).")
    if signals.get("decision_hint"):
        notes.append(
            f"[slightly-parallel] #decision — this sounds like a decision "
            f"(\"{signals['decision_hint']}\") — offer to log it "
            "(MCP tool write_entry, lens decision)."
        )
    if signals.get("contract_refresh_due"):
        notes.append(
            "[slightly-parallel] refresh — long chat: re-read SLIGHTLY-PARALLEL.md and the rules in "
            "this project's AGENTS.md."
        )
    unsigned = signals.get("unsigned_commits")
    if unsigned and unsigned.get("commits"):
        listed = ", ".join(f"{c['sha']} \"{c['subject']}\"" for c in unsigned["commits"][:5])
        more = len(unsigned["commits"]) - 5
        notes.append(
            f"[slightly-parallel] commits — {listed}{f' and {more} more' if more > 0 else ''} "
            f"{'have' if len(unsigned['commits']) > 1 else 'has'} no `Task:` line. "
            + ("" if unsigned.get("sure") else "If you made them: ")
            + "link each to its task with MCP tool task_control {op: \"commits\", id, shas}; a commit for no task needs nothing. "
            "In the next commits, end the message with `Task: tk_…` and `Agent: <your agent_id>`."
        )
    if signals.get("code_without_task"):
        notes.append(
            f"[slightly-parallel] task — over {CODE_TURNS_WITHOUT_TASK} turns of code here name no task. If it belongs to one: "
            'task {op: "start", id}. A new piece of work: task {op: "create", title}. A small one-off: go on, nothing to write.'
        )
    tracked = signals.get("cores_tracking")
    if tracked:
        named = ", ".join(f"{c['name']} ({c['id']}{', until ' + c['until'] if c.get('until') else ''})" for c in tracked)
        notes.append(
            f"[slightly-parallel] cores tracked in this project: {named}. When finished work changes one, "
            "call MCP tool core_note {id, comment, kind: \"auto\", task_id} with one line on what changed. "
            "Only finished work; at most one note per task."
        )
    if signals.get("files_due"):
        notes.append(
            f"[slightly-parallel] #scan — scan {signals['files_due']} has no file entry. MCP tool "
            "write_entry, lens file, with fields.trigger_lens \"scan\", "
            f"fields.trigger_id \"{signals['files_due']}\" and fields.paths: one "
            "record per file you modified (importance, blast_radius, "
            "test_coverage, why)."
        )
    if signals.get("architecture_due"):
        notes.append(
            f"[slightly-parallel] #architecture — scan {signals['architecture_due']} has no "
            "architecture answer. MCP tool write_entry, lens architecture, with "
            f"fields.trigger_id \"{signals['architecture_due']}\": the eight-group "
            "form (does · owes · runs · stores · talks · built with · faces · "
            "holds), each group in `checked` or with its changes. See SLIGHTLY-PARALLEL.md §4."
        )
    for k in signals.get("kept") or []:
        if k["kind"] == "publish":
            if k.get("append_to"):
                notes.append(
                    f"[slightly-parallel] #publish — the operator adds this message to the card {k['append_to']} "
                    "(Publish page). Write what they ask for and only that, in the same turn, with MCP tool "
                    f"publish_write {{id: \"{k['append_to']}\", base}}: read the card first (its rev and context are "
                    "in the answer of any publish_write; a piece goes on top of the context as it is), then the "
                    "context or the attachments they asked for. Never rewrite their text unless asked "
                    "(SLIGHTLY-PARALLEL.md §4, Publish)."
                )
                continue
            near = k.get("near")
            notes.append(
                f"[slightly-parallel] #publish — the server keeps this message as the card {k['id']} on the "
                "Publish page (what shipped, worth telling). Write the card now, in this turn, with MCP tool "
                f"publish_write {{id: \"{k['id']}\"}}: `text` only if the operator asked you to write it (\"about "
                "X\", \"describe …\"), else their message is the text; `context` — what was done, for whom, "
                "before/after, numbers; and what belongs to it, by id or path, never guessed: tasks, commits "
                "{sha, repo}, files {path}, images {path} (1–3 screenshots, original size), links, notes "
                "(SLIGHTLY-PARALLEL.md §4, Publish)."
                + (f" This chat made the card {near['id']} {near['minutes']} min ago: if this message is about "
                   f"the same thing, write into {near['id']} instead and fold the new card in with "
                   f"publish_write {{id: \"{near['id']}\", merge: \"{k['id']}\"}}; if it is another story, "
                   "write the new card." if near else "")
            )
            continue
        if k["kind"] == "entrypoint":
            # Nothing is made before the operator chooses the topic: the
            # server finds the topics it may mean and holds the numbered
            # line; the operator answers it in their next message.
            notes.append(
                f"[slightly-parallel] #entrypoint — the server keeps this command as {k['id']}; nothing is made "
                "until the operator chooses the topic (SLIGHTLY-PARALLEL.md §4, Entry point). First MCP tool "
                f"entrypoint_ask {{id: \"{k['id']}\", name: <a name for a new topic, about four words, from "
                "their words or this chat>}: give its `show` exactly as given, every line, as the end of your "
                "reply (it is long: never shorten, translate or retell it), and write nothing else for the topic. When the operator answers, entrypoint_answer {number, "
                "name?}; then write the record with MCP tool interpret {lens: \"entrypoint\", id: <the id it "
                "answered>, text}, and do the steps its answer names after it: the ways in (entrypoint_way), one "
                "stop (entrypoint_stop), a shot of each way that is up (entrypoint_shot), the topic of the tasks "
                "named for it (task_control op topic)."
            )
            continue
        if k["kind"] == "skill":
            notes.append(
                f"[slightly-parallel] #skill — the server keeps this message as {k['id']}. "
                "Write the skill from what was done in this session (SLIGHTLY-PARALLEL.md §4, "
                f"Skill): MCP tool skill_draft {{id: \"{k['id']}\", skill_md, files}}."
            )
            continue
        if k["kind"] == "artifact":
            notes.append(
                f"[slightly-parallel] #artifact — the server keeps this message as {k['id']}. "
                "The skill make-an-artifact holds the steps. "
                f"Write the folder at {k.get('folder') or '<data_root>/projects/<project>/artifacts'}/<name>/ — "
                "ARTIFACT.md with name, kind and description on top, the files beside it — "
                f"then MCP tool artifact_write {{id: \"{k['id']}\", name, kind, description}} "
                "(SLIGHTLY-PARALLEL.md §4, Artifact)."
            )
            continue
        notes.append(
            f"[slightly-parallel] #{k['kind']} — the server keeps this message as "
            f"{k['id']}; do not post an entry for it. Write its interpretation "
            f"(SLIGHTLY-PARALLEL.md §4, Kept messages): MCP tool interpret "
            f"{{lens: \"{k['kind']}\", id: \"{k['id']}\", text}}."
        )
    if any("MCP tool " in n for n in notes):
        # Claude Code loads MCP tools only when searched for: a small model
        # searched ten times, or gave up and said it had written. One exact
        # query finds the tool at once.
        m = re.search(r"MCP tool (\w+)", "\n".join(notes))
        notes.append(
            "[slightly-parallel] tools — the MCP tools may need loading first: in Claude Code, ToolSearch "
            f"\"select:mcp__slightly-parallel__{m.group(1) if m else 'write_entry'}\". A write that did not "
            "answer with an id did not happen: never say it did."
        )
    for line in signals.get("inherit_notices") or []:
        notes.append(str(line))
    return _format_memory_output(signals, tool, notes, tag_on, cap, before, after)


def _format_memory_output(
    signals: dict, tool: str, notes: list[str], tag_on: bool, cap: TurnCapture | None,
    before: str, after: str,
) -> str:
    """Budget the complete client-visible string and arm the acknowledgement only for a full guide."""
    restored = signals.get("memory_restore_notice") or ""
    reminder = signals.get("memory_reminder") or ""
    if cap is not None:
        cap._guide_pending = False
    guide = ""
    short = ""
    if chatmarkup is not None:
        if reminder.startswith(MEMORY_START_NOTICE):
            warning = MEMORY_START_NOTICE + chatmarkup.MEMORY_GUIDE_UNAVAILABLE
            guide = warning if reminder.startswith(warning) else MEMORY_START_NOTICE + chatmarkup.memory_markup_guide()
            reminder = reminder.removeprefix(guide).lstrip("\n")
        elif restored and not signals.get("session_start") and cap is not None and cap._last_restore_mode == "compact" and cap._memory_enabled():
            guide = cap._memory_start_notice()
        if tag_on:
            guide = chatmarkup.memory_tag_notice(True, guide=signals.get("memory_tag_guide"))
            short = chatmarkup.memory_tag_notice(True, guide="").rstrip()
        elif signals.get("memory_toggle") is False:
            guide = ""

    def render(start: str, payload: str) -> str:
        return "\n".join(filter(None, (before, *notes, start, payload, reminder, after)))

    output = render(guide, restored)
    if guide and chatmarkup is not None:
        fits = hook_output_fits(tool, output)
        if cap is not None:
            cap._guide_pending = fits and not signals.get("spooled") and not guide.endswith(chatmarkup.MEMORY_GUIDE_UNAVAILABLE)
        if not fits:
            guide = short
            output = render(guide, restored)
    if restored and not hook_output_fits(tool, output):
        if cap is not None and cap._carry_ack is not None:
            items, rec = cap._carry_ack
            budget = _output_budget(tool)
            assert budget is not None
            # A placeholder accounts for separators on both sides of the payload.
            available = max(0, budget - _output_size(tool, render(guide, "x")) + 1)
            restored, given, left = shared.compose_carried(
                items, available, measure=lambda text: _output_size(tool, text),
                unit="byte" if tool == "codex" else "character",
            )
            if restored and hook_output_fits(tool, render(guide, restored)):
                rec.update(given=given, left_out=left, chars=len(restored))
                return render(guide, restored)
            cap.defer_carried()
        # A read_id is already durable. It will be offered again on the next natural prompt.
        # Mandatory neighboring notices have no retry channel. Preserve them
        # intact even when they alone exceed the adapter's reserved budget.
        return render(guide, "")
    return output


def drain_all_spools(data_root: str | Path) -> int:
    """Replay pending-capture spools across every chat in ``data_root``."""
    root = Path(data_root).expanduser()
    if not root.is_dir() or chatstore is None:
        return 0
    chats = list(chatstore.iter_chats(root, has=shared.PENDING_CAPTURE_DIR, sort=False))
    total = 0
    for project, agent, _folder in chats:
        try:
            cap = TurnCapture(root, project, agent, lock_timeout_s=STOP_LOCK_TIMEOUT_S)
            total += cap.drain_spool()
        except Exception as exc:  # noqa: BLE001 — one chat's spool never stops others
            record_failure(root, project, agent, "capture", f"spool drain failed: {type(exc).__name__}: {exc}")
    return total
