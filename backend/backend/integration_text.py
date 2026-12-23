"""Setup's text edits: our block in AGENTS.md, the bridge line in CLAUDE.md,
our hook entries in each tool's hooks JSON, our MCP server in a JSON or TOML
config. Each takes the file's text and answers (new text, action); reading
and writing the files stays with the router (routers/setup.py)."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from itertools import groupby
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import NamedTuple

# One rule for "a status line of ours", with statusline.py (hookshared).
from .hookshared import STATUSLINE_SCRIPT, is_sp_statusline  # noqa: F401 — re-exported
from .setup_work import (
    BRIDGE_CREATED_MARK, BRIDGE_FILE as BRIDGE_FILE, BRIDGE_LINE as BRIDGE_LINE, EDITED, ELSEWHERE, HOOK_LINE, OTHER, OWN, EditedHook, hook_line_kind,
)

# A file of the wrong shape is refused with ValueError and its sentence; the
# server answers it as 422 with that sentence (server.py _bad_value).
BEGIN_MARK = "<!-- slightly-parallel:begin -->"
END_MARK = "<!-- slightly-parallel:end -->"
BRIDGE_MARK = "<!-- slightly-parallel: Setup added the next line; Disconnect removes it -->"
_BRIDGE_SEPARATOR = re.compile(r"<!-- slightly-parallel: Setup added the next line after ([0-9a-f]{64}) -->")
MCP_SERVER = "slightly-parallel"


def _marks_in(text: str) -> tuple[str, str] | None:
    """The pair of markers when this text holds both; None otherwise."""
    return (BEGIN_MARK, END_MARK) if BEGIN_MARK in text and END_MARK in text else None



#: The Cursor events Setup hooks (https://cursor.com/docs/agent/hooks): the
#: prompt, the reply, and the end of the loop (closes a turn whose reply
#: never came).
CURSOR_EVENTS = ("beforeSubmitPrompt", "afterAgentResponse", "stop")
#: The events that capture a turn (Claude Code and Codex alike).
CAPTURE_EVENTS = ("UserPromptSubmit", "Stop")
#: Claude Code's, with the two that only record the tokens read so far: the
#: session ended, or the turn ended on an API error (Stop does not come then;
#: https://code.claude.com/docs/en/hooks, SessionEnd and StopFailure); and
#: SessionStart after a compaction, whose output joins the context: the
#: chat's #carry and #carry-brief messages are given back there.
CODEX_EVENTS = (*CAPTURE_EVENTS, "SessionStart")
CLAUDE_EVENTS = (*CAPTURE_EVENTS, "SessionEnd", "StopFailure", "SessionStart")
#: Deliver context only after resume or compaction.
HOOK_MATCHERS: dict[str, str] = {"SessionStart": "compact|resume"}


def _hook_commands(entry) -> list[str]:
    """The command lines of one hook entry: Cursor's holds its command
    itself, Claude Code's and Codex's hold a list under ``hooks``."""
    if not isinstance(entry, dict):
        return []
    out = [str(entry["command"])] if "command" in entry else []
    for h in entry.get("hooks") or []:
        if isinstance(h, dict):
            out.append(str(h.get("command", "")))
    return out


def _hook_entry(command: str, matcher: str = "") -> dict:
    entry: dict = {"hooks": [{"type": "command", "command": command}]}
    if matcher:
        entry = {"matcher": matcher, **entry}
    return entry


def _ours(text: str) -> bool:
    """A file Setup wrote."""
    return "Slightly Parallel" in text


CAPTURE_SCRIPT = HOOK_LINE["claude"][0]   # Claude Code's and Codex's hooks
CURSOR_SCRIPT = HOOK_LINE["cursor"][0]
ANTIGRAVITY_SCRIPT = HOOK_LINE["antigravity"][0]
ANTIGRAVITY_GROUP = "slightly-parallel"
ANTIGRAVITY_EVENTS = ("SessionStart", "PreInvocation", "Stop")


class HookFile(NamedTuple):
    """One tool's hooks file in a project, as Setup writes it. The merge,
    the removal and the Setup page all walk a file by this one row."""
    rel: str                    # the file, from the project folder
    group: str                  # the key that holds the events
    events: tuple[str, ...]     # every event Setup has written a line under
    nested: bool                # Claude Code's shape: an entry holds a list of handlers
    handler: frozenset[str]     # the keys of a handler as Setup writes it
    null_is_empty: bool         # an explicit JSON null for the group or an event: nothing there (else unreadable)


#: The tools whose hooks file Setup writes (setup_work.HOOK_LINE has each one's line).
TOOL_HOOK_FILES: dict[str, HookFile] = {
    # `"hooks": null` is seen in the wild in the three files that other programs share: it has
    # always read as nothing. Antigravity's group is Setup's own name: a null there was always refused.
    "claude": HookFile(".claude/settings.local.json", "hooks", CLAUDE_EVENTS, True, frozenset({"type", "command"}), True),
    # Codex's file got Claude Code's events from earlier Setups: they are all Setup's to take out.
    "codex": HookFile(".codex/hooks.json", "hooks", CLAUDE_EVENTS, True, frozenset({"type", "command"}), True),
    "cursor": HookFile(".cursor/hooks.json", "hooks", CURSOR_EVENTS, False, frozenset({"command"}), True),
    "antigravity": HookFile(".agents/hooks.json", ANTIGRAVITY_GROUP, ANTIGRAVITY_EVENTS, False,
                            frozenset({"type", "command"}), False),
}
HOOK_TOOL_OF_FOLDER = {Path(row.rel).parts[0]: tool for tool, row in TOOL_HOOK_FILES.items()}


class UnreadableHooks(ValueError):
    """A tool's hooks file that Setup cannot read as one: the same refusal,
    with the same reason, for the Setup page, the install and the removal."""

    def __init__(self, tool: str, why: str) -> None:
        self.tool, self.why = tool, why
        super().__init__(why)


def read_hooks(tool: str, text: str) -> tuple[dict, str]:
    """The one reader of a tool's hooks file, for the page, the install
    and the removal alike: (the settings, the byte-order mark the text
    began with). An empty file is an empty object. Anything Setup cannot
    walk — not JSON, not an object, the hooks not an object, an event of
    Setup's not a list — raises ``UnreadableHooks``; nobody reads such a
    file another way and nobody passes over it in silence. A key that is
    not there is nothing; a key that is there with JSON ``null`` is
    nothing only for a tool whose row says so (``null_is_empty``)."""
    row = TOOL_HOOK_FILES[tool]
    mark = "\ufeff" if text.startswith("\ufeff") else ""   # an editor's; it goes back as it was
    body = text[len(mark):]
    if not body.strip():
        return {}, mark
    try:
        settings = json.loads(body)
    except (ValueError, RecursionError):
        # Not only a JSON error: a number too long for Python is a plain ValueError,
        # nesting past the parser's depth a RecursionError. Each is a file nobody reads.
        settings = None
    if not isinstance(settings, dict):
        raise UnreadableHooks(tool, f"{row.rel} exists but is not valid JSON")
    # Valid JSON of another shape is refused in words, not with a 500:
    # `"hooks": null` and `"hooks": []` are both seen in the wild.
    absent = object()

    def nothing(value: object) -> bool:
        return value is absent or (value is None and row.null_is_empty)

    group = settings.get(row.group, absent)
    if nothing(group):
        return settings, mark
    if not isinstance(group, dict):
        raise UnreadableHooks(tool, f"{row.rel}: `{row.group}` is not an object")
    for event in row.events:
        entries = group.get(event, absent)
        if not nothing(entries) and not isinstance(entries, list):
            raise UnreadableHooks(tool, f"{row.rel}: `{row.group}.{event}` is not a list")
    return settings, mark


def hooks_text(settings: dict, mark: str) -> str:
    """A hooks file as Setup writes it back: the mark it began with, the settings, a newline."""
    return mark + json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def handler_kind(tool: str, event: str, handler: object, data_root: str) -> str:
    """What one handler of ``tool``'s hooks file is to this server's Setup
    (``setup_work.hook_line_kind``). A line of Setup's counts as Setup's
    only where Setup puts it: under an event Setup writes for the tool, in
    a handler with exactly Setup's keys. Anywhere else it was put there by
    hand: EDITED."""
    row = TOOL_HOOK_FILES[tool]
    command = handler.get("command") if isinstance(handler, dict) else None
    kind = hook_line_kind(command, tool, data_root)
    if kind in (OWN, ELSEWHERE):
        assert isinstance(handler, dict)
        as_setup = set(handler) == row.handler and handler.get("type", "command") == "command"
        if event not in row.events or not as_setup:
            return EDITED
    return kind


def hook_handlers(tool: str, settings: object):
    """Every handler in ``tool``'s hooks file: (event, the handler). In
    Claude Code's shape an entry's own ``command`` (Cursor's shape, put
    there by hand) is given too, as the entry itself."""
    row = TOOL_HOOK_FILES[tool]
    hooks = settings.get(row.group) if isinstance(settings, dict) else None
    for event, entries in hooks.items() if isinstance(hooks, dict) else []:
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            if not row.nested:
                yield event, entry
                continue
            handlers = entry.get("hooks")
            yield from ((event, h) for h in (handlers if isinstance(handlers, list) else []))
            if "command" in entry:
                yield "", entry   # no event of Setup's holds a line this way


def hook_lines(tool: str, settings: object, data_root: str) -> dict[str, list[str]]:
    """The lines of ``tool``'s hooks file that run its capture script, by
    what each is to this server's Setup: OWN, ELSEWHERE (Setup's line for
    another data folder) and EDITED (changed, or moved, by hand)."""
    found: dict[str, list[str]] = {OWN: [], ELSEWHERE: [], EDITED: []}
    for event, handler in hook_handlers(tool, settings):
        kind = handler_kind(tool, event, handler, data_root)
        if kind != OTHER and handler["command"] not in found[kind]:
            found[kind].append(handler["command"])
    return found


def _refuse_edited(tool: str, settings: dict, data_root: str) -> None:
    """Before any change: a line changed by hand stops the install. Setup's
    own beside it would run the script twice a turn. Asked with the
    server's data folder, like every other reader: a line of an earlier
    Setup for it is this server's, also one a shell can no longer split."""
    edited = hook_lines(tool, settings, data_root)[EDITED]
    if edited:
        raise EditedHook(TOOL_HOOK_FILES[tool].rel, edited[0])


def _own_handler(tool: str, event: str, handler: object, data_root: str) -> bool:
    return handler_kind(tool, event, handler, data_root) == OWN


def _is_sp_hook(tool: str, event: str, entry: object, data_root: str) -> bool:
    """A Claude Code or Codex entry that holds a handler this server's Setup wrote."""
    hooks = entry.get("hooks") if isinstance(entry, dict) else None
    return isinstance(hooks, list) and any(_own_handler(tool, event, h, data_root) for h in hooks)


def _upsert_hooks(
    existing_text: str, command: str, label: str = ".claude/settings.local.json",
    events: tuple[str, ...] = CAPTURE_EVENTS, *, data_root: str, preserve_commands: bool = False,
) -> tuple[str, str]:
    """Merge our hook entries (one per event of ``events``) into settings
    JSON, preserving the rest. ``data_root``: this server's data folder as
    Setup writes it (``str`` of the settings' path) — the same string the
    removal and the Setup page are given, never one read back out of
    ``command``: an earlier Setup spelled it another way on Windows, and
    its line is still this server's to update in place.

    The same shape serves Claude Code (``.claude/settings.local.json``,
    CLAUDE_EVENTS) and Codex (``.codex/hooks.json``, CODEX_EVENTS):
    ``hooks.<Event>[].hooks[].command``.
    """
    tool = "codex" if Path(label).parent.name == ".codex" else "claude"
    settings, mark = read_hooks(tool, existing_text)
    if settings.get("hooks") is None:
        settings["hooks"] = {}
    hooks = settings["hooks"]
    _refuse_edited(tool, settings, data_root)
    matchers = dict(HOOK_MATCHERS)
    if tool == "codex":
        matchers["SessionStart"] = "startup|compact|resume"
    changed = False
    for event in events:
        if hooks.get(event) is None:
            hooks[event] = []
        entries = hooks[event]
        if not isinstance(entries, list):   # an event beyond the tool's own list: asked for by the caller
            raise UnreadableHooks(tool, f"{TOOL_HOOK_FILES[tool].rel}: `hooks.{event}` is not a list")
        ours = [e for e in entries if _is_sp_hook(tool, event, e, data_root)]
        if ours:
            for e in ours:
                if event in matchers and e.get("matcher") != matchers[event]:
                    # Split in place, keeping every handler in execution order.
                    at = entries.index(e)
                    groups = []
                    for owned, handlers in groupby(e["hooks"], key=lambda h: _own_handler(tool, event, h, data_root)):
                        group = {**e, "hooks": list(handlers)}
                        if owned:
                            group["matcher"] = matchers[event]
                        groups.append(group)
                    entries[at:at + 1] = groups
                    changed = True
                for h in e["hooks"]:
                    if _own_handler(tool, event, h, data_root):
                        if not preserve_commands and h.get("command") != command:
                            h["command"] = command
                            changed = True
        else:
            entries.append(_hook_entry(command, matchers.get(event, "")))
            changed = True
    new_text = hooks_text(settings, mark)
    if not existing_text.strip():
        return new_text, "created"
    return new_text, ("updated" if changed else "unchanged")


def our_hook_command(existing_text: str, tool: str, data_root: str) -> str:
    """The command of this server's Stop hook in ``tool``'s hooks file ("" when there is none)."""
    settings, _ = read_hooks(tool, existing_text)
    hooks = settings.get("hooks")
    entries = hooks.get("Stop") if isinstance(hooks, dict) else None
    for e in entries if isinstance(entries, list) else []:
        for h in (e.get("hooks") or []) if isinstance(e, dict) else []:
            if _own_handler(tool, "Stop", h, data_root):
                return str(h["command"])
    return ""


def _remove_hooks(existing_text: str, tool: str, data_root: str) -> tuple[str, str]:
    """Take this server's capture hooks out of Claude Code's or Codex's
    file (``tool``); every other line stays as it is."""
    settings, mark = read_hooks(tool, existing_text)
    hooks = settings.get("hooks") or {}
    changed = False
    for event in TOOL_HOOK_FILES[tool].events:
        entries = hooks.get(event) or []
        kept = []
        for e in entries:
            if _is_sp_hook(tool, event, e, data_root):
                # Our handler goes; one the operator put in the same entry stays.
                theirs = [h for h in e["hooks"] if not _own_handler(tool, event, h, data_root)]
                if theirs:
                    kept.append({**e, "hooks": theirs})
            else:
                kept.append(e)
        if kept != entries:
            changed = True
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
    if not changed:
        return existing_text, "unchanged"
    if not hooks and "hooks" in settings:
        settings.pop("hooks")
    return hooks_text(settings, mark), "updated"


def antigravity_hooks(text: str, command: str | None, data_root: str) -> tuple[str, str]:
    """Own only this server's lines in our named group: replaced by
    ``command``, or taken out when it is None. Other project hooks survive
    install and forget. ``data_root``: this server's data folder, as for
    ``_upsert_hooks``."""
    data, mark = read_hooks("antigravity", text)
    key = ANTIGRAVITY_GROUP
    if command is not None:
        _refuse_edited("antigravity", data, data_root)
    original = json.loads(json.dumps(data))
    group = data.get(key) or {}
    for event in ANTIGRAVITY_EVENTS:
        entries = group.get(event) or []
        own = [_own_handler("antigravity", event, e, data_root) for e in entries]
        kept = [e for e, ours in zip(entries, own, strict=True) if not ours]
        if command is not None:
            # In the place of the line it replaces: a second installation's
            # line beside it keeps its place too, whichever connects last.
            kept.insert(own.index(True) if True in own else len(kept), {"type": "command", "command": command})
        if kept:
            group[event] = kept
        elif entries:
            group.pop(event)
    if group:
        data[key] = group
    elif original.get(key):   # it held something and holds nothing now; an empty one stays as it was typed
        del data[key]
    if original == data:
        return text, "unchanged"
    return hooks_text(data, mark), "updated" if text.strip() else "created"


def _is_sp_cursor_hook(event: str, entry: object, data_root: str) -> bool:
    return _own_handler("cursor", event, entry, data_root)


def _upsert_cursor_hooks(existing_text: str, command: str, data_root: str) -> tuple[str, str]:
    """Merge our three hook entries into ``.cursor/hooks.json``, preserving
    the rest. Cursor's shape (schema version 1) is
    ``{"version": 1, "hooks": {"<event>": [{"command": "…"}]}}``: one
    level flatter than Claude Code's, so it has its own merge."""
    settings, mark = read_hooks("cursor", existing_text)
    changed = False
    if settings.get("version") is None:
        settings["version"] = 1
        changed = True
    if settings.get("hooks") is None:
        settings["hooks"] = {}
    hooks = settings["hooks"]
    _refuse_edited("cursor", settings, data_root)
    for event in CURSOR_EVENTS:
        if hooks.get(event) is None:
            hooks[event] = []
        entries = hooks[event]
        ours = [e for e in entries if _is_sp_cursor_hook(event, e, data_root)]
        if ours:
            for e in ours:
                if e.get("command") != command:
                    e["command"] = command
                    changed = True
        else:
            entries.append({"command": command})
            changed = True
    new_text = hooks_text(settings, mark)
    if not existing_text.strip():
        return new_text, "created"
    return new_text, ("updated" if changed else "unchanged")


def _remove_cursor_hooks(existing_text: str, data_root: str) -> tuple[str, str]:
    """Take our entries out of ``.cursor/hooks.json``; other hooks stay. A
    file left with only its version number is emptied, so the caller
    removes it."""
    settings, mark = read_hooks("cursor", existing_text)
    hooks = settings.get("hooks") or {}
    changed = False
    for event in CURSOR_EVENTS:
        entries = hooks.get(event) or []
        kept = [e for e in entries if not _is_sp_cursor_hook(event, e, data_root)]
        if len(kept) != len(entries):
            changed = True
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
    if not changed:
        return existing_text, "unchanged"
    if not hooks:
        settings.pop("hooks", None)
        if set(settings) <= {"version"}:
            settings = {}
    return hooks_text(settings, mark), "updated"


def _drop_json_key(existing_text: str, top: str, name: str) -> tuple[str, str]:
    """Take ``<top>.<name>`` out of a JSON file's text, keeping everything else."""
    try:
        data = json.loads(existing_text) if existing_text.strip() else {}
    except json.JSONDecodeError:
        return existing_text, "unchanged"
    if not isinstance(data, dict) or not isinstance(data.get(top), dict) or name not in data[top]:
        return existing_text, "unchanged"
    del data[top][name]
    if not data[top]:
        del data[top]
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n", "updated"


def _upsert_block(existing: str, block: str) -> tuple[str, str]:
    """Insert or replace the fenced block. Returns (new_text, action)."""
    marks = _marks_in(existing)
    if marks:
        start = existing.index(marks[0])
        end = existing.index(marks[1]) + len(marks[1])
        new_text = existing[:start] + block + existing[end:]
        action = "unchanged" if new_text == existing else "updated"
        return new_text, action
    if not existing.strip():
        return block + "\n", "created"
    sep = "\n\n" if not existing.endswith("\n\n") else ""
    if not existing.endswith("\n"):
        sep = "\n\n"
    return existing + sep + block + "\n", "appended"


_SHARED_BLOCK = re.compile(r"<!-- slightly-parallel: shared instructions block(?: after ([0-9a-f]{64}))? -->")


def shared_instructions(path: Path) -> bool:
    """Whether Claude reads this AGENTS.md through its own filename."""
    try:
        return path.resolve() == path.with_name(BRIDGE_FILE).resolve()
    except (OSError, RuntimeError):
        return False


def upsert_shared_block(existing: str, current: str | None, block: str, end: str) -> tuple[str, str]:
    """Write a fenced block and record the line endings that it adds."""
    source = existing if current is None else current
    newline = "\r\n" if "\r\n" in source else "\n"
    prefix = ""
    if current is None:
        fingerprint = ""
        if existing and not existing.endswith(("\n", "\r")):
            prefix = newline
            fingerprint = " after " + hashlib.sha256(existing.encode()).hexdigest()
        marker = f"<!-- slightly-parallel: shared instructions block{fingerprint} -->"
    else:
        found = _SHARED_BLOCK.search(current)
        marker = found[0] if found else ""
    if marker:
        block = block.replace(end, marker + "\n" + end, 1)
    block = newline.join(block.split("\n"))
    if current is None:
        return existing + prefix + block + newline, "appended" if existing else "created"
    new = existing.replace(current, block, 1)
    return new, "unchanged" if new == existing else "updated"


def shared_block_content(block: str) -> str:
    """The rendered instructions without the boundary record."""
    return "".join(line for line in block.splitlines(keepends=True)
                   if not _SHARED_BLOCK.fullmatch(line.rstrip("\r\n")))


def remove_shared_block(before: str, block: str, after: str) -> str:
    """Remove only the block and the separators it added."""
    if marker := _SHARED_BLOCK.search(block):
        after = after[2:] if after.startswith("\r\n") else after.removeprefix("\n")
        if marker[1] and not after:
            candidate = before.removesuffix("\n").removesuffix("\r")
            if hashlib.sha256(candidate.encode()).hexdigest() == marker[1]:
                before = candidate
    return before + after


def upsert_shared_agents(existing: str, block: str) -> tuple[str, str]:
    _, start, rest = existing.partition(BEGIN_MARK)
    body, end, _ = rest.partition(END_MARK)
    current = start + body + end if start and end else None
    return upsert_shared_block(existing, current, block, END_MARK)


def remove_shared_agents(text: str) -> tuple[str, str]:
    before, start, rest = text.partition(BEGIN_MARK)
    block, end, after = rest.partition(END_MARK)
    if not start or not end:
        return text, "unchanged"
    return remove_shared_block(before, block, after), "removed"


def _upsert_bridge(existing: str, *, created: bool = False) -> tuple[str, str]:
    """Mark only Setup's own import, including whether Setup created its file."""
    if any(line.strip() == BRIDGE_LINE for line in existing.splitlines()):
        return existing, "unchanged"
    newline = "\r\n" if "\r\n" in existing else "\n"
    mark = BRIDGE_CREATED_MARK if created else BRIDGE_MARK
    separator = ""
    if existing and not existing.endswith(("\n", "\r")):
        digest = hashlib.sha256(existing.encode()).hexdigest()
        mark = f"<!-- slightly-parallel: Setup added the next line after {digest} -->"
        separator = newline
    return existing + separator + newline.join((mark, BRIDGE_LINE, "")), "created" if created else "appended"


def remove_bridge(existing: str) -> tuple[str, str]:
    """Remove a single exact import block whose ownership Setup recorded."""
    lines = existing.splitlines(keepends=True)
    matches = []
    for i, line in enumerate(lines[:-1]):
        mark = line.rstrip("\r\n")
        digest = _BRIDGE_SEPARATOR.fullmatch(mark)
        if (mark in (BRIDGE_MARK, BRIDGE_CREATED_MARK) or digest) and lines[i + 1].rstrip("\r\n") == BRIDGE_LINE:
            matches.append((i, mark, digest))
    if len(matches) != 1:
        remains = any(line.strip() == BRIDGE_LINE for line in lines)
        return existing, "preserved" if remains else "unchanged"

    i, mark, digest = matches[0]
    before, after = "".join(lines[:i]), "".join(lines[i + 2:])
    if digest and not after:
        # Undo our extra newline only if the user's original text is intact.
        candidate = before.removesuffix("\n").removesuffix("\r")
        if hashlib.sha256(candidate.encode()).hexdigest() == digest[1]:
            before = candidate
    new = before + after
    if not new and mark == BRIDGE_CREATED_MARK:
        return new, "deleted"
    remains = any(line.strip() == BRIDGE_LINE for line in new.splitlines())
    return new, "preserved" if remains else "removed"


def _upsert_json_key(existing_text: str, top: str, name: str, entry: dict) -> tuple[str, str]:
    """Set ``<top>.<name>`` in a JSON file's text, keeping everything else."""
    existing_text = existing_text.lstrip("\ufeff")
    try:
        data = json.loads(existing_text) if existing_text.strip() else {}
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON: {exc}")
    if not isinstance(data, dict):
        raise ValueError("the file is not a JSON object")
    servers = data.get(top)
    if not isinstance(servers, dict):
        servers = {}
        data[top] = servers
    if servers.get(name) == entry:
        return existing_text, "unchanged"
    action = "updated" if name in servers or existing_text.strip() else "created"
    servers[name] = entry
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n", action


_NOTIFY_KEY_RE = re.compile(r"notify[ \t]*=")
_OUR_CODEX_MCP_HEADER = f"[mcp_servers.{MCP_SERVER}]"
_NO_TABLE = object()


#: The notify command Setup writes, the same four words in every version
#: since the first (14 Aug 2026): an interpreter, the capture script of a
#: Slightly Parallel checkout by its full path, this flag, the data folder.
CODEX_NOTIFY_SCRIPT = ("scripts", "hooks", "codex-capture.py")
CODEX_NOTIFY_FLAG = "--data-root"
#: The interpreter goes with the system the checkout is on, which the
#: script's path shows: python3 beside a POSIX path; beside a Windows path
#: the backend's own interpreter of the same checkout, or python without it.
_CODEX_NOTIFY_POSIX_PYTHON = "python3"
_CODEX_NOTIFY_WINDOWS_PYTHON = "python"
_CODEX_NOTIFY_VENV_PYTHON = ("backend", ".venv", "Scripts", "python.exe")


def codex_notify_args(program: str, script: str, data_root: str) -> list[str]:
    """The notify command as Setup writes it (the form ``_is_our_codex_notify`` knows)."""
    return [program, script, CODEX_NOTIFY_FLAG, data_root]


def _resolved_parts(path: str) -> tuple[bool, tuple[str, ...]]:
    """(written the Windows way, the components) of a full path as Setup
    writes one — resolved: no doubled or trailing separator, no "." or ".."
    step. The notation is read from the path itself, whatever system reads
    it: a drive or a share with backslashes is Windows; one leading slash
    is POSIX (two are neither: a share is written with backslashes, and a
    resolved POSIX path starts with one). No components for anything else."""
    windows = PureWindowsPath(path)
    if windows.drive and windows.root and str(windows) == path:
        is_windows, parts = True, windows.parts
    elif path.startswith("/") and not path.startswith("//") and str(PurePosixPath(path)) == path:
        is_windows, parts = False, PurePosixPath(path).parts
    else:
        return False, ()
    return is_windows, parts if ".." not in parts else ()


def codex_notify_forms(script: str, data_root: str) -> list[list[str]]:
    """Every notify command a Setup writes from the checkout whose capture
    script is ``script``, for ``data_root``: on POSIX one, with python3; on
    Windows two, with python and with that checkout's own interpreter.
    Empty when ``script`` is not the resolved full path of a checkout's
    ``scripts/hooks/codex-capture.py``. The writer takes its line from
    here, and a line found in a config is Setup's only if it equals one of
    these word for word: nothing is judged by its parts."""
    windows, parts = _resolved_parts(script)
    if not data_root or parts[-len(CODEX_NOTIFY_SCRIPT):] != CODEX_NOTIFY_SCRIPT:
        return []
    if not windows:
        return [codex_notify_args(_CODEX_NOTIFY_POSIX_PYTHON, script, data_root)]
    checkout = PureWindowsPath(*parts[:-len(CODEX_NOTIFY_SCRIPT)])
    interpreter = str(checkout.joinpath(*_CODEX_NOTIFY_VENV_PYTHON))
    return [codex_notify_args(_CODEX_NOTIFY_WINDOWS_PYTHON, script, data_root),
            codex_notify_args(interpreter, script, data_root)]


def _four_words(value: object) -> bool:
    return isinstance(value, list) and len(value) == 4 and all(isinstance(arg, str) for arg in value)


def is_codex_notify_form(value: object) -> bool:
    """True for a notify command in the form Setup writes, for whatever
    data folder it names: it equals one of ``codex_notify_forms`` built
    from its own script path and folder. A command that only names our
    script — in another argument, under another folder, with a word added
    or dropped, through "..", with another system's interpreter or another
    checkout's — equals none, and is someone else's."""
    return _four_words(value) and value in codex_notify_forms(value[1], value[3])  # type: ignore[index]


def _is_our_codex_notify(value: object, data_root: str) -> bool:
    """True for the notify this server's Setup wrote: one of the forms
    Setup writes (``codex_notify_forms``) for this server's data folder,
    letter for letter (no ``~``, case, link or ``..`` is read into it). The
    same form with another folder is another installation's, or this one's
    from before its data folder was changed: the line cannot tell which, so
    Setup neither replaces nor removes it. ``data_root`` "" means no notify
    is Setup's to touch."""
    return _four_words(value) and value in codex_notify_forms(value[1], data_root)  # type: ignore[index]


def _skip_toml_multiline_string(text: str, start: int) -> int:
    """Return index right after a closing ``\"\"\"`` or ``'''`` string, or -1 if unclosed."""
    quote3 = text[start:start + 3]
    n = len(text)
    j = start + 3
    while True:
        k = text.find(quote3, j)
        if k < 0:
            return -1
        if quote3 == '"""':
            slashes = len(text[:k]) - len(text[:k].rstrip("\\"))
            if slashes % 2:
                j = k + 1
                continue
        end = k + 3
        while end < n and end - k < 5 and text[end] == quote3[0]:
            end += 1  # up to two quotes of the string's own before its end
        return end


def _skip_toml_single_string(text: str, start: int) -> int:
    """Return index right after a single-line TOML string, or -1 if unclosed on its line."""
    quote = text[start]
    n = len(text)
    j = start + 1
    while j < n and text[j] not in "\r\n" and text[j] != quote:
        if quote == '"' and text[j] == "\\":
            j += 1
            if j >= n or text[j] in "\r\n":
                return -1
        j += 1
    return j + 1 if j < n and text[j] == quote else -1


def _toml_scan(text: str) -> tuple[list[tuple[int, int, int]], list[tuple[int, int, bool]], bool]:
    """Scan TOML outside strings, comments, arrays and inline tables.

    Returns ``(headers, notifies, clean)`` where:
    - ``headers`` holds ``(line_start, header_end, span_end)`` of every real
      ``[table]`` header; ``span_end`` stops right after the line of the last
      real TOML token in that table (never splitting inside a multi-line
      string, and leaving trailing blank lines and standalone comments for
      the next section);
    - ``notifies`` holds ``(line_start, stmt_end, is_top_level)`` of every
      real standalone ``notify = ...`` assignment (including multi-line
      arrays);
    - ``clean`` is False when a string or bracket is left open.
    """
    raw_headers: list[tuple[int, int]] = []
    last_tok: list[int] = []
    notifies: list[tuple[int, int, bool]] = []
    n, i, depth, line_start, fresh = len(text), 0, 0, 0, True
    notify_start: int | None = None
    notify_top = False
    while i < n:
        c = text[i]
        if c == "\n":
            if notify_start is not None and depth == 0:
                end = i - 1 if i > notify_start and text[i - 1] == "\r" else i
                notifies.append((notify_start, end, notify_top))
                notify_start = None
            i, line_start, fresh = i + 1, i + 1, True
            continue
        if c in " \t\r":
            i += 1
            continue
        if c == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if fresh and depth == 0 and c == "[":
            j = text.find("\n", i)
            end = n if j < 0 else j
            raw_headers.append((line_start, end))
            last_tok.append(end)
            i, fresh = end, False
            continue
        if fresh and depth == 0 and (nm := _NOTIFY_KEY_RE.match(text, i)):
            notify_start, notify_top, fresh = line_start, not raw_headers, False
            i = nm.end()
            if last_tok:
                last_tok[-1] = i
            continue
        fresh = False
        if text[i:i + 3] in ('"""', "'''"):
            end = _skip_toml_multiline_string(text, i)
            if end < 0:
                return [], notifies, False
            if last_tok:
                last_tok[-1] = end
            i = end
            continue
        if c in "\"'":
            end = _skip_toml_single_string(text, i)
            if end < 0:
                return [], notifies, False
            if last_tok:
                last_tok[-1] = end
            i = end
            continue
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth = max(0, depth - 1)
        i += 1
        if last_tok:
            last_tok[-1] = i
    if notify_start is not None and depth == 0:
        end = n - 1 if n > notify_start and text[n - 1] == "\r" else n
        notifies.append((notify_start, end, notify_top))
    headers: list[tuple[int, int, int]] = []
    for idx, (h_start, h_end) in enumerate(raw_headers):
        raw_end = raw_headers[idx + 1][0] if idx + 1 < len(raw_headers) else n
        nl = text.find("\n", last_tok[idx])
        span_end = min(raw_end, n if nl < 0 else nl + 1)
        headers.append((h_start, h_end, span_end))
    return headers, notifies, depth == 0


def strip_toml_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """Remove non-overlapping ``(start, end)`` spans and each span's line ending."""
    out = text
    for s, e in reversed(spans):
        if out[e:e + 2] == "\r\n":
            cut_end = e + 2
        elif e < len(out) and out[e] == "\n":
            cut_end = e + 1
        else:
            cut_end = e
        out = out[:s] + out[cut_end:]
    return out


def toml_newline(text: str) -> str:
    """The line end Setup's own lines take where no line stands before them: the file's."""
    return "\r\n" if "\r\n" in text else "\n"


def _after_last_line(head: str, fallback: str) -> tuple[str, str]:
    """Where Setup's own lines go after ``head``: (``head`` ending in one
    blank line, the line end Setup's lines take there). The last line
    before them keeps its own ending, whichever it is — only the blank
    lines after it are Setup's to set — and Setup's lines take that same
    ending. A last line with no ending at all gets ``fallback``."""
    body = head.rstrip("\r\n")
    ending = re.match(r"\r?\n", head[len(body):])
    nl = ending.group(0) if ending else fallback
    return body + nl + nl, nl


def cut_toml_statements(text: str, spans: list[tuple[int, int]]) -> str:
    """``strip_toml_spans``, and where a cut joins the blank lines above it
    with those below, the ones below go too (at the top of the file, all of
    them). No other byte of the file moves: blank lines anywhere else, and
    every line's own ending, are the operator's."""
    out = text
    for start, end in reversed(spans):
        out = strip_toml_spans(out, [(start, end)])
        below = re.match(r"(?:\r?\n)+", out[start:])
        if below and (re.search(r"\n\r?\n$", out[:start]) or not out[:start].strip("\r\n")):
            out = out[:start] + out[start + below.end():]
    return out


def _header_is_under_our_mcp(header: str) -> bool:
    """Does this ``[table]`` or ``[[table]]`` header, as TOML reads it, name
    our MCP server's table or one under it?"""
    import tomllib
    try:
        servers = tomllib.loads(header + "\n").get("mcp_servers")
    except tomllib.TOMLDecodeError:
        return False
    return isinstance(servers, dict) and MCP_SERVER in servers


def codex_notify_spans(text: str, data_root: str) -> list[tuple[int, int, bool, bool]]:
    """Every real standalone ``notify = ...`` span outside strings/comments:
    ``(start, end, is_top_level, is_ours)``; ours for the server whose data
    folder is ``data_root``."""
    import tomllib
    headers, notifies, clean = _toml_scan(text)
    if not clean:
        return []
    out: list[tuple[int, int, bool, bool]] = []
    for start, end, is_top in notifies:
        try:
            val = tomllib.loads(text[start:end]).get("notify")
        except tomllib.TOMLDecodeError:
            val = None
        # A notify under our MCP server's table is a key of that table,
        # whatever its value: Setup writes none there, and never lifts one
        # out of it. The table is known by its header as TOML reads it —
        # a quoted name, a sub-table, an array of tables are all ours.
        above = [text[h_start:h_end] for h_start, h_end, _ in headers if h_start < start]
        in_our_table = bool(above) and _header_is_under_our_mcp(above[-1])
        out.append((start, end, is_top, not in_our_table and _is_our_codex_notify(val, data_root)))
    return out


def has_our_codex_notify(text: str, data_root: str) -> bool:
    """True when ``text`` has a notify statement this server's Setup wrote
    and can take out again: at top level (what Codex runs) or as a
    standalone ``notify = ...`` line under a table (left by an older
    Setup). The same answer for the status, the removal and the install:
    what is shown as installed is exactly what remove takes out. Never
    matches strings, comments, dotted keys or inline tables, nor a line
    whose key is written in quotes: Setup writes a bare key, so that line
    is not Setup's, whatever its value."""
    import tomllib
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return False
    return any(is_ours for _, _, _, is_ours in codex_notify_spans(text, data_root))


def _codex_split(text: str, data_root: str) -> tuple[dict, object] | None:
    """Codex's config as parsed, split into the rest and our MCP server
    (``_NO_TABLE`` when absent). The rest leaves out ONLY what Setup owns:
    standalone ``notify = ...`` lines this server's Setup wrote
    (``_is_our_codex_notify``; none when ``data_root`` is ""), never another
    ``notify`` and never a user's dotted or inline ``notify`` key. Floats
    stay text, so ``nan`` equals itself. None when it does not parse."""
    import tomllib
    try:
        parsed = tomllib.loads(text, parse_float=str) if text.strip() else {}
    except tomllib.TOMLDecodeError:
        return None
    ours = [(s, e) for s, e, _, is_ours in codex_notify_spans(text, data_root) if is_ours]
    if ours:
        stripped = strip_toml_spans(text, ours)
        try:
            parsed = tomllib.loads(stripped, parse_float=str) if stripped.strip() else {}
        except tomllib.TOMLDecodeError:
            return None
    server: object = _NO_TABLE
    servers = parsed.get("mcp_servers")
    if isinstance(servers, dict):
        server = servers.pop(MCP_SERVER, _NO_TABLE)
        if not servers:
            del parsed["mcp_servers"]
    return parsed, server


def _foreign_notify_texts(text: str, data_root: str) -> list[str]:
    """Every standalone ``notify = ...`` statement this server's Setup did not write, as typed."""
    return [text[start:end] for start, end, _, is_ours in codex_notify_spans(text, data_root) if not is_ours]


def codex_edit_stays_ours(old: str, new: str, block: str = "", *, data_root: str) -> bool:
    """True when ``new`` parses, differs from ``old`` only in what Setup
    owns, and holds our MCP server as it was, as ``block`` has it, or not
    at all — never a part of it. A header or ``notify =`` line inside the
    user's multi-line string is not Setup's and must never be edited; a
    ``notify`` statement Setup did not write stays as typed, comments and
    line breaks included. ``data_root`` is this server's data folder, or ""
    for an edit that may touch no ``notify`` at all."""
    before, after = _codex_split(old, data_root), _codex_split(new, data_root)
    if before is None or after is None or after[0] != before[0]:
        return False
    if _foreign_notify_texts(old, data_root) != _foreign_notify_texts(new, data_root):
        return False   # the same value retyped is still an edit of what is not Setup's
    allowed = [_NO_TABLE, before[1]]
    if block:
        wanted = _codex_split(block, "")
        allowed.append(wanted[1] if wanted else _NO_TABLE)
    return any(after[1] == value for value in allowed)


def _outside_setups(text: str, data_root: str) -> list[str]:
    """The file's lines that are not Setup's: everything but this server's
    own notify statements and its MCP table (when that is wholly Setup's),
    blank lines left out, each line with its own ending."""
    cuts = [(s, e) for s, e, _, is_ours in codex_notify_spans(text, data_root) if is_ours]
    spans, has_subtable = _our_codex_mcp_spans(text)
    if len(spans) == 1 and not has_subtable and _our_codex_mcp_is_setups(text):
        cuts.append(spans[0])
    rest = text
    for start, end in sorted(cuts, reverse=True):
        rest = rest[:start] + rest[end:]
    return [line for line in rest.splitlines(keepends=True) if line.strip()]


def codex_edit_refusal(old: str, new: str, block: str = "", *, data_root: str) -> str:
    """The net under every write of Codex's config: "" when ``new`` differs
    from ``old`` in exactly what this server's Setup may change, else the
    reason. Read from the parsed files, so no way of writing a key hides
    it: the top-level ``notify`` may change only between absent and this
    server's own; our MCP server's table only when the old one holds
    nothing but Setup's keys, and only to ``block``'s or to nothing. And
    from the text: every other line is the same bytes in the same order.
    A mistake in telling whose a line is ends here as a refusal, not a loss."""
    import tomllib
    try:
        before = tomllib.loads(old, parse_float=str) if old.strip() else {}
        after = tomllib.loads(new, parse_float=str) if new.strip() else {}
        wanted = tomllib.loads(block, parse_float=str)["mcp_servers"][MCP_SERVER] if block else _NO_TABLE
    except (tomllib.TOMLDecodeError, KeyError, TypeError):
        return "the result is not a config Codex can read"
    was, now = before.get("notify", _NO_TABLE), after.get("notify", _NO_TABLE)
    if was != now and not all(v is _NO_TABLE or _is_our_codex_notify(v, data_root) for v in (was, now)):
        return "it would change a notify that is not this server's Setup's"
    servers_before, servers_after = before.get("mcp_servers"), after.get("mcp_servers")
    was = servers_before.get(MCP_SERVER, _NO_TABLE) if isinstance(servers_before, dict) else _NO_TABLE
    now = servers_after.get(MCP_SERVER, _NO_TABLE) if isinstance(servers_after, dict) else _NO_TABLE
    if was != now:
        if was is not _NO_TABLE and not _setups_mcp_table(was):
            return f"it would change a key in [mcp_servers.{MCP_SERVER}] that Setup did not write"
        if now is not _NO_TABLE and now != wanted:
            return f"it would leave [mcp_servers.{MCP_SERVER}] as Setup does not write it"
    kept, left = _outside_setups(old, data_root), _outside_setups(new, data_root)
    if kept and len(left) == len(kept) and not kept[-1].endswith(("\n", "\r")):
        # The file's last line had no ending and Setup's lines now follow it: it gained one, and nothing else.
        if left[-1].rstrip("\r\n") == kept[-1]:
            left[-1] = kept[-1]
    if kept != left:
        return "it would change lines that are not Setup's"
    return ""


def _our_codex_mcp_spans(text: str) -> tuple[list[tuple[int, int]], bool]:
    """Real ``[mcp_servers.slightly-parallel]`` spans outside strings/comments,
    and whether any other real table header touches our server (sub-tables,
    quoted headers, array-of-tables sub-tables)."""
    import tomllib
    headers, _, clean = _toml_scan(text)
    if not clean:
        return [], False
    spans: list[tuple[int, int]] = []
    has_other = False
    for h_start, h_end, span_end in headers:
        raw_header = text[h_start:h_end]
        body = raw_header.split("#", 1)[0].strip()
        if body == _OUR_CODEX_MCP_HEADER:
            spans.append((h_start, span_end))
            continue
        try:
            parsed_hdr = tomllib.loads(raw_header + "\n")
        except tomllib.TOMLDecodeError:
            continue
        servers = parsed_hdr.get("mcp_servers")
        if isinstance(servers, dict) and MCP_SERVER in servers:
            has_other = True
    return spans, has_other


def _names_notify(value: object) -> bool:
    """Does this parsed TOML value hold a key ``notify`` at any depth?"""
    if isinstance(value, dict):
        return "notify" in value or any(_names_notify(v) for v in value.values())
    return isinstance(value, list) and any(_names_notify(v) for v in value)


#: The keys Setup writes into its MCP server's table, in every version.
CODEX_MCP_KEYS = frozenset({"command", "args", "env"})


def _setups_mcp_table(table: object) -> bool:
    """Is this parsed table of our MCP server wholly Setup's? Only then may
    it be replaced or removed: a key Setup does not write (however the key
    is written: bare, quoted, escaped, dotted), or a ``notify`` anywhere in
    it, is someone's, and would go with the table unseen."""
    return isinstance(table, dict) and set(table) <= CODEX_MCP_KEYS and not _names_notify(table)


def _our_codex_mcp_is_setups(text: str) -> bool:
    import tomllib
    try:
        servers = tomllib.loads(text).get("mcp_servers") if text.strip() else None
    except tomllib.TOMLDecodeError:
        return False
    return isinstance(servers, dict) and _setups_mcp_table(servers.get(MCP_SERVER))


def codex_mcp_tools(text: str, block: str) -> dict | None:
    """Recognize the exact Setup server plus Codex's per-tool settings.

    These settings may be extended, never replaced or removed with the server.
    The server name alone cannot identify the executable that gets approval.
    """
    import tomllib

    try:
        servers = tomllib.loads(text).get("mcp_servers")
    except tomllib.TOMLDecodeError:
        return None
    server = servers.get(MCP_SERVER) if isinstance(servers, dict) else None
    if not isinstance(server, dict) or len(_our_codex_mcp_spans(text)[0]) != 1:
        return None
    expected = tomllib.loads(block)["mcp_servers"][MCP_SERVER]
    if {k: v for k, v in server.items() if k != "tools"} != expected:
        return None
    tools = server.get("tools", {})
    return tools if isinstance(tools, dict) else None


def codex_mcp_left_alone(text: str, block: str = "") -> bool:
    """Does the config hold our MCP server in a shape Setup leaves as it
    stands (``kept``): with a key Setup does not write, a sub-table, a
    quoted or inline table? Then Setup neither updates nor removes it, and
    its answers and the Setup page say so."""
    import tomllib
    try:
        servers = tomllib.loads(text).get("mcp_servers") if text.strip() else None
    except tomllib.TOMLDecodeError:
        return False
    if not (isinstance(servers, dict) and MCP_SERVER in servers):
        return False
    spans, has_subtable = _our_codex_mcp_spans(text)
    if block and codex_mcp_tools(text, block) is not None:
        return False
    return len(spans) != 1 or has_subtable or not _setups_mcp_table(servers[MCP_SERVER])


#: Said wherever Setup leaves that table alone: the route's answer, Re-wire's row.
CODEX_MCP_KEPT_NOTICE = (
    f"The [mcp_servers.{MCP_SERVER}] table in Codex's config is not as Setup writes it (it was changed by hand, "
    "or holds a line Setup did not write), so Setup leaves it as it is and does not update it. To have Setup "
    "write it again, delete that table and install again."
)


def remove_codex_mcp(text: str) -> str:
    """Remove our real ``[mcp_servers.slightly-parallel]`` block if present as
    a single plain table without sub-tables that holds only the keys Setup
    writes, else return ``text`` unchanged."""
    spans, has_subtable = _our_codex_mcp_spans(text)
    if len(spans) != 1 or has_subtable or not _our_codex_mcp_is_setups(text):
        return text
    s, e = spans[0]
    return text[:s] + text[e:]


def _upsert_codex_mcp(text: str, block: str, *, approvals: bool = False) -> tuple[str, str]:
    """Our block into Codex's config, in place. A file Codex could not read,
    or one that holds our server in a shape this does not edit (a quoted
    name, a sub-table, an inline table, a key in it that Setup does not write),
    is left as it is: "kept" — never a
    second table and never inside a user's multi-line string."""
    import tomllib
    try:
        parsed = tomllib.loads(text) if text.strip() else {}
    except tomllib.TOMLDecodeError:
        return text, "kept"
    spans, has_subtable = _our_codex_mcp_spans(text)
    ours = isinstance(parsed.get("mcp_servers"), dict) and MCP_SERVER in parsed["mcp_servers"]
    if approvals and ours:
        # An existing command under the same name is not consent to replace
        # another server. Only a changed SP address may need a refresh here.
        if codex_mcp_tools(text, block) is not None:
            return text, "unchanged"
        server = parsed["mcp_servers"][MCP_SERVER]
        if len(spans) != 1 or not isinstance(server, dict) or not isinstance(server.get("env"), dict):
            return text, "kept"
        expected = tomllib.loads(block)["mcp_servers"][MCP_SERVER]
        base = {k: v for k, v in server.items() if k != "tools"}
        if base | {"env": server["env"] | {"SP_API": expected["env"]["SP_API"]}} != expected:
            return text, "kept"
        # Run the normal edit and its safety checks on the base table alone.
        # Per-tool tables and all other lines outside that span stay verbatim.
        start, end = spans[0]
        updated, action = _upsert_codex_mcp(text[start:end], block)
        if action != "updated":
            return text, "kept"
        candidate = text[:start] + updated + text[end:]
        if codex_mcp_tools(candidate, block) != server.get("tools", {}):
            return text, "kept"
        return candidate, action
    if ours and (len(spans) != 1 or has_subtable or not _setups_mcp_table(parsed["mcp_servers"][MCP_SERVER])):
        if codex_mcp_tools(text, block) is not None:
            return text, "unchanged"
        return text, "kept"
    if spans:
        s, e = spans[0]
        if text[s:e].replace("\r\n", "\n").rstrip("\n") == block.rstrip("\n"):
            return text, "unchanged"
        # The file is edited as it stands: the new table takes the old one's line end.
        nl = "\r\n" if "\r\n" in text[s:e] else "\n"
        out, action = text[:s] + block.replace("\n", nl) + text[e:], "updated"
    else:
        head, nl = _after_last_line(text, toml_newline(text)) if text.strip() else ("", toml_newline(text))
        out = head + block.replace("\n", nl)
        action = "created" if not text.strip() else "updated"
    try:
        servers = tomllib.loads(out).get("mcp_servers")
    except tomllib.TOMLDecodeError:
        return text, "kept"   # the edit would leave a file Codex cannot read
    placed = servers.get(MCP_SERVER) if isinstance(servers, dict) else None
    if (placed != tomllib.loads(block)["mcp_servers"][MCP_SERVER]
            or not codex_edit_stays_ours(text, out, block, data_root="")
            or codex_edit_refusal(text, out, block, data_root="")):
        return text, "kept"   # the block landed somewhere else, e.g. inside a string
    return out, action


def _insert_top_level(text: str, line: str) -> str:
    """Put a top-level key into TOML text: before the first real ``[table]``.

    A key written after a table header belongs to that table, so a line
    appended to the end of a config with any table in it was never read.
    A ``[x]`` line inside a multi-line string is not a table header.
    """
    headers, _, clean = _toml_scan(text)
    nl = toml_newline(text)
    if not clean:
        return (line + nl * 2 + text) if text.strip() else line + nl
    at = headers[0][0] if headers else len(text)
    head, rest = text[:at], text[at:]
    if head.strip():   # after the operator's last top-level line, which keeps its own ending
        head, nl = _after_last_line(head, nl)
    else:
        head = ""
    return head + line + nl + (nl + rest if rest else "")


# ---------------------------------------------------------------------------
# Claude Code's status line: ours, wrapped around the operator's own
# ---------------------------------------------------------------------------
#
# Claude Code reads one ``statusLine`` per settings file, and project-local
# settings outrank the shared project file and the user's
# (https://code.claude.com/docs/en/settings, "Settings precedence"). Ours goes
# into ``.claude/settings.local.json`` and runs the one it hides after
# itself. Which one is in a side file of the data root (hookshared, "The
# status line's wrapped command"); the line names it with ``--then-key``.
# An older Setup wrote ``--then '<command>' [--was-local]`` into the line:
# such a line still runs, and is read here to move it to a side file.

_WAS_LOCAL = "--was-local"
_THEN_KEY_RE = re.compile(r"--then-key\s+([0-9a-f]{12})\b")


def statusline_key_of(command: str) -> str:
    """The side file's key a status line command names ("" when none)."""
    m = _THEN_KEY_RE.search(command or "")
    return m.group(1) if m else ""


def statusline_then(command: str, windows: bool = False) -> tuple[str, bool]:
    """(the command an older line of ours runs after itself, whether it was
    the same file's), from ``--then`` in the line."""
    try:
        words = shlex.split(command, posix=not windows)
    except ValueError:
        return "", False
    old = ""
    if "--then" in words:
        i = words.index("--then")
        old = words[i + 1] if i + 1 < len(words) else ""
        if windows and len(old) >= 2 and old[0] == old[-1] and old[0] in "'\"":
            old = old[1:-1]
    return old, _WAS_LOCAL in words


def _load_settings_text(existing_text: str, label: str) -> dict:
    try:
        settings = json.loads(existing_text) if existing_text.strip() else {}
        if not isinstance(settings, dict):
            raise ValueError
    except (json.JSONDecodeError, ValueError):
        raise ValueError(f"{label} exists but is not valid JSON")
    return settings


def _upsert_statusline(existing_text: str, command: str, inherited: dict | None = None,
                       windows: bool = False, label: str = ".claude/settings.local.json",
                       ) -> tuple[str, str, dict | None]:
    """Put our statusLine (``command``: python, the script, --data-root,
    --then-key) into settings JSON, keeping the rest. Answers (text, action,
    the operator's own entry from this file) — that entry, whole, is what
    the side file keeps and what goes back when the folder is disconnected;
    None when the file has none (``inherited``, the shared project settings'
    or the user's, is then run by ours from where it stands, and its refresh
    and padding are copied, since ours hides it). A status line of ours
    already here keeps its other keys."""
    mark = "\ufeff" if existing_text.startswith("\ufeff") else ""   # an editor's; it goes back as it was
    existing_text = existing_text.lstrip("\ufeff")
    settings = _load_settings_text(existing_text, label)
    current = settings.get("statusLine")
    own: dict | None = None
    if isinstance(current, dict) and is_sp_statusline(current):
        entry = {**current, "type": "command", "command": command}
        old, was_local = statusline_then(str(current.get("command", "")), windows)
        if was_local and old:
            own = {**current, "command": old}      # an older line of ours: its wrapped one moves out
    elif isinstance(current, dict) and str(current.get("command") or "").strip():
        own = dict(current)
        entry = {**current, "type": "command", "command": command}
    else:
        entry = {"type": "command", "command": command}
        if isinstance(inherited, dict) and str(inherited.get("command") or "").strip() \
                and not is_sp_statusline(inherited):
            for key in ("padding", "refreshInterval"):
                if key in inherited:
                    entry[key] = inherited[key]
    if current == entry:
        return mark + existing_text, "unchanged", own
    settings["statusLine"] = entry
    new_text = mark + json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
    return new_text, ("created" if not existing_text.strip() else "updated"), own


def _remove_statusline(existing_text: str, windows: bool = False,
                       restore: dict | None = None) -> tuple[str, str]:
    """Take our statusLine out. ``restore``: the operator's own entry the
    side file kept, put back as it was; an older line of ours puts back the
    one it named with ``--was-local``."""
    mark = "\ufeff" if existing_text.startswith("\ufeff") else ""   # an editor's; it goes back as it was
    existing_text = existing_text.lstrip("\ufeff")
    try:
        settings = json.loads(existing_text) if existing_text.strip() else {}
    except json.JSONDecodeError:
        return mark + existing_text, "unchanged"
    if not isinstance(settings, dict) or not is_sp_statusline(settings.get("statusLine")):
        return mark + existing_text, "unchanged"
    entry: dict = settings["statusLine"]
    old, was_local = statusline_then(str(entry.get("command", "")), windows)
    if isinstance(restore, dict) and str(restore.get("command") or "").strip():
        settings["statusLine"] = restore
    elif was_local and old:
        settings["statusLine"] = {**entry, "command": old}
    else:
        settings.pop("statusLine")
    return mark + json.dumps(settings, indent=2, ensure_ascii=False) + "\n", "updated"
