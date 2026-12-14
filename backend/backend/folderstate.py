"""What Setup left in a project folder: the contract block in AGENTS.md, the
capture hooks and the scripts they name, which tools record their chats.

Read by the Setup page (routers/setup.py) and by #sp (checkup.py). Out of the
router so the checkup, a library, imports none."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .contract_parts import CONTRACT_FILE
from .integration_text import (
    BEGIN_MARK, TOOL_HOOK_FILES, _hook_commands, _is_sp_hook, _marks_in, hook_lines, is_sp_statusline,
)
from .setup_work import EDITED, ELSEWHERE, OWN

REPO_ROOT = Path(__file__).resolve().parents[2]
#: The OpenCode plugin file Setup writes into a project.
OPENCODE_PLUGIN = "slightly-parallel.js"


HOOK_SCRIPT_RE = re.compile(r'"([^"]*(?:claude-code-capture|cursor-capture|antigravity_capture)\.py)"')
HOOK_FILES = (
    Path(".agents") / "hooks.json",
    Path(".claude") / "settings.local.json", Path(".codex") / "hooks.json", Path(".cursor") / "hooks.json",
)


def missing_hook_scripts(path_raw: str) -> list[str]:
    """The capture scripts our installed hooks (Claude Code, Codex and
    Cursor) name that no longer exist: the repository was moved, renamed
    or deleted after Setup wrote the hook. Such a hook records nothing."""
    missing: list[str] = []
    for rel in HOOK_FILES:
        try:
            settings = json.loads((Path(path_raw) / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        hooks = settings.get("slightly-parallel" if rel.parts[0] == ".agents" else "hooks") if isinstance(settings, dict) else None
        if not isinstance(hooks, dict):
            continue
        for entries in hooks.values():
            for e in entries if isinstance(entries, list) else []:
                for command in _hook_commands(e):
                    m = HOOK_SCRIPT_RE.search(command)
                    if m:
                        script = m.group(1)
                        if rel.parts[0] in (".cursor", ".agents") and command.startswith("& "):
                            script = re.sub(r'`([`$“”„])', r'\1', script)
                        if script not in missing and not Path(script).is_file():
                            missing.append(script)
    return missing


def hooks_installed(path_raw: str, data_root: str) -> bool:
    """Are this server's Claude Code capture hooks present in this folder's
    local settings? The two that capture a turn; SessionEnd and StopFailure
    only add tokens, and an install from before them still records.
    ``data_root``: the server's data folder, as Setup writes it
    (``setup_work.hook_line_kind``)."""
    hooks_path = Path(path_raw) / ".claude" / "settings.local.json"
    try:
        settings = json.loads(hooks_path.read_text(encoding="utf-8-sig"))   # an editor's byte-order mark
    except (OSError, json.JSONDecodeError):
        return False
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(hooks, dict):
        return False
    return all(
        any(_is_sp_hook("claude", ev, e, data_root) for e in hooks.get(ev, []) if isinstance(e, dict))
        for ev in ("UserPromptSubmit", "Stop")
    )


def statusline_installed(path_raw: str) -> bool:
    """Is our Claude Code status line (scripts/hooks/statusline.py) in this
    folder's local settings? It is what reads the plan limits."""
    try:
        settings = json.loads((Path(path_raw) / ".claude" / "settings.local.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(settings, dict) and is_sp_statusline(settings.get("statusLine"))


def _hook_lines(path_raw: str, tool: str, data_root: str) -> dict[str, list[str]]:
    """This folder's hook lines of ``tool``, by kind (``integration_text.hook_lines``).
    The file is read as that tool's install and removal read it: past an
    editor's byte-order mark for Claude Code, Codex and Antigravity; not
    for Cursor, whose install and removal refuse such a file — so the page
    does not call connected what disconnect cannot take out."""
    try:
        encoding = "utf-8" if tool == "cursor" else "utf-8-sig"
        data = json.loads((Path(path_raw) / TOOL_HOOK_FILES[tool].rel).read_text(encoding=encoding))
    except (OSError, ValueError):
        data = None
    return hook_lines(tool, data, data_root)


def hooks_file_has(path_raw: str, tool: str, data_root: str) -> bool:
    """Does this folder's hooks file of ``tool`` hold a line this server's
    Setup wrote, where Setup writes it? The same walk and the same test the
    removal uses: what this says is connected is what disconnecting takes
    out."""
    return bool(_hook_lines(path_raw, tool, data_root)[OWN])


def hooks_not_setups(path_raw: str, data_root: str) -> dict[str, dict[str, object]]:
    """Per tool, the hooks in this folder that run our script and are not
    this server's Setup's, which Setup leaves as they are: ``edited`` — a
    line changed by hand (connecting is refused until it is put back or
    deleted); ``elsewhere`` — Setup's line for another data folder (a second
    installation, or this one before its data folder was changed: it goes on
    recording there). Each with the file to open. Tools with neither are
    left out."""
    out: dict[str, dict[str, object]] = {}
    for tool, row in TOOL_HOOK_FILES.items():
        lines = _hook_lines(path_raw, tool, data_root)
        if lines[EDITED] or lines[ELSEWHERE]:
            out[tool] = {"file": str(Path(path_raw) / row.rel), "edited": bool(lines[EDITED]),
                         "elsewhere": bool(lines[ELSEWHERE])}
    return out


#: The tools Setup can wire a project to, in the order the page lists them.
TOOLS = ("claude", "codex", "opencode", "cursor", "antigravity")


def tools_wired(path_raw: str, data_root: str, codex_global: bool = False) -> dict[str, bool]:
    """Which tools record their chats in this folder into ``data_root``, this
    server's data folder. Codex counts as wired by the global notify hook
    too, which serves every integrated project."""
    return {
        "claude": hooks_file_has(path_raw, "claude", data_root),
        "codex": codex_global or hooks_file_has(path_raw, "codex", data_root),
        "opencode": (Path(path_raw) / ".opencode" / "plugin" / OPENCODE_PLUGIN).is_file(),
        "antigravity": hooks_file_has(path_raw, "antigravity", data_root),
        "cursor": hooks_file_has(path_raw, "cursor", data_root),
    }


def integration_status(path_raw: str) -> str:
    """fresh | stale | missing — is the recorded AGENTS.md block current?"""
    agents = Path(path_raw) / "AGENTS.md"
    try:
        text = agents.read_text(encoding="utf-8")
    except OSError:
        return "missing"
    if _marks_in(text) is None:
        return "missing"
    return "fresh" if BEGIN_MARK in text and str(contract_path()) in text else "stale"


def contract_path() -> Path:
    return REPO_ROOT / CONTRACT_FILE
