"""What Setup left in a project folder: the contract block in AGENTS.md, the
capture hooks and the scripts they name, which tools record their chats.

Read by the Setup page (routers/setup.py) and by #sp (checkup.py). Out of the
router so the checkup, a library, imports none."""

from __future__ import annotations

import re
from pathlib import Path

from .contract_parts import CONTRACT_FILE
from .integration_text import (
    BEGIN_MARK, TOOL_HOOK_FILES, UnreadableHooks, _hook_commands, _is_sp_hook, _marks_in, hook_lines, is_sp_statusline,
    read_hooks,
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
    for tool, row in TOOL_HOOK_FILES.items():
        rel = Path(row.rel)
        settings, _ = tool_hooks(path_raw, tool)   # an unreadable file is named by hooks_not_setups
        hooks = (settings or {}).get(row.group)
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
    settings, _ = tool_hooks(path_raw, "claude")
    hooks = (settings or {}).get("hooks") or {}
    return all(
        any(_is_sp_hook("claude", ev, e, data_root) for e in hooks.get(ev) or [] if isinstance(e, dict))
        for ev in ("UserPromptSubmit", "Stop")
    )


def statusline_installed(path_raw: str) -> bool:
    """Is our Claude Code status line (scripts/hooks/statusline.py) in this
    folder's local settings? It is what reads the plan limits."""
    settings, _ = tool_hooks(path_raw, "claude")   # the same file as the hooks, read the same way
    return settings is not None and is_sp_statusline(settings.get("statusLine"))


def tool_hooks(path_raw: str, tool: str) -> tuple[dict | None, str]:
    """This folder's hooks file of ``tool``, read the one way the install
    and the removal read it (``integration_text.read_hooks``, the file
    taken as UTF-8): (the settings, "") — an absent file is an empty
    object — or (None, why Setup cannot read it). The reason is the one
    the install and the removal refuse with."""
    path = Path(path_raw) / TOOL_HOOK_FILES[tool].rel
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, ""
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"cannot read {path}: {exc}"
    try:
        return read_hooks(tool, text)[0], ""
    except UnreadableHooks as exc:
        return None, exc.why


def _hook_lines(path_raw: str, tool: str, data_root: str) -> dict[str, list[str]]:
    """This folder's hook lines of ``tool``, by kind (``integration_text.hook_lines``)."""
    return hook_lines(tool, tool_hooks(path_raw, tool)[0], data_root)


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
    recording there); ``unreadable`` — why Setup cannot read the file at
    all (then it neither connects nor disconnects the tool there, and says
    so with this same reason). Each with the file to open. Tools with none
    of these are left out."""
    out: dict[str, dict[str, object]] = {}
    for tool, row in TOOL_HOOK_FILES.items():
        settings, why = tool_hooks(path_raw, tool)
        lines = hook_lines(tool, settings, data_root)
        if lines[EDITED] or lines[ELSEWHERE] or why:
            out[tool] = {"file": str(Path(path_raw) / row.rel), "edited": bool(lines[EDITED]),
                         "elsewhere": bool(lines[ELSEWHERE]), "unreadable": why}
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
