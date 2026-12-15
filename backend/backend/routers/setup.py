"""Project integration — the Setup page's backend.

Writes the Slightly Parallel section into a target project's ``AGENTS.md`` (and the
``@AGENTS.md`` bridge line into ``CLAUDE.md``), so integrating a project is
a form submit instead of hand-editing files.

Safety model: this endpoint writes OUTSIDE the data root by design — that is
its purpose — but only ever to files named exactly ``AGENTS.md`` or
``CLAUDE.md`` inside an operator-supplied existing directory, and only with
server-composed content. The managed block is fenced by marker comments so
re-integration replaces it in place; operator content around it is never
touched. Integrations are recorded in ``integrations.csv`` at the data root
so the page can show status and refresh stale blocks after a contract move.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import string
import threading
import tomllib
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from .. import example, storage_sync, ultralog
from ..data_root import home_data_root
from ..config import Settings
from ..csvio import append_if_absent, read_rows, rewrite_rows
from ..memberships import LedgerUnreadable
from ..project_admin import (
    DeleteRefused, ProjectHeld, delete_project_data, known_projects, project_delete_pending, project_delete_result, remove_block,
    strip_claude_bridge, strip_file,
)
from ..date_utils import today_yymm_dd
from ..db import ViewStore
from ..file_safety import FileSafetyError, atomic_write_json, read_with_windows_retry, write_in_place
from ..setup_work import OPENCODE_WATCH_IGNORES, PROJECT_CODE_RE, EditedHook, hook_line
from ..server_address import loopback_url
from ..hookshared import (
    agent_tool_of, codex_home, git_read, is_sp_statusline, read_statusline_then, statusline_key, statusline_then_path,
)
from ..integration_text import (
    ANTIGRAVITY_SCRIPT, BEGIN_MARK, BRIDGE_LINE, CLAUDE_EVENTS, CODEX_EVENTS, CODEX_NOTIFY_SCRIPT, END_MARK,
    HOOK_TOOL_OF_FOLDER, MCP_SERVER, _drop_json_key,
    _is_our_codex_notify, antigravity_hooks, _insert_top_level, _marks_in, _ours, _remove_cursor_hooks,
    _remove_hooks, _upsert_block, _upsert_bridge, _upsert_codex_mcp, _upsert_cursor_hooks,
    _upsert_hooks, _upsert_json_key, _remove_statusline, _upsert_statusline,
    CODEX_MCP_KEPT_NOTICE, codex_edit_refusal, codex_edit_stays_ours, codex_mcp_left_alone, codex_notify_forms,
    codex_notify_spans, cut_toml_statements, has_our_codex_notify,
    is_codex_notify_form, our_hook_command, toml_newline,
    remove_bridge, remove_codex_mcp, remove_shared_agents, shared_instructions, statusline_key_of,
    strip_toml_spans, upsert_shared_agents,
)
from .deps import get_store, windows_reserved
# What Setup left in a project folder, read by this page and by #sp alike
# (folderstate.py: a library, so the checkup imports no router).
from ..folderstate import (  # noqa: E402,F401
    HOOK_FILES as _HOOK_FILES, OPENCODE_PLUGIN as _OPENCODE_PLUGIN, TOOLS, contract_path,
    hooks_file_has as _hooks_file_has, hooks_not_setups as _hooks_not_setups,
    hooks_installed as _hooks_installed, integration_status as _integration_status,
    missing_hook_scripts as _missing_hook_scripts, tools_wired as _tools_wired,
    statusline_installed as _statusline_installed,
)

router = APIRouter()

GIT_REPO_PROBE_TIMEOUT_S = 3

_REPO_ROOT = Path(__file__).resolve().parents[3]


_PROJECT_CODE_RE = PROJECT_CODE_RE   # one definition, with the hook lines' reader
#: The project's note is one line in AGENTS.md.
NOTES_MAX = 300

#: ``statusline``: "off" when the operator chose no status line for the
#: folder (Setup's box cleared); the server's start then adds none.
_INTEGRATIONS_COLUMNS = ("project", "path", "created_date", "statusline")
_SETUP_OPS_DIR = ".setup-ops"
#: Setup's edits of a project folder's settings and the server's start-up
#: pass over them (ensure_statuslines) take turns: the pass must not add a
#: status line a Setup post meanwhile takes out.
_FOLDER_LOCK = threading.Lock()


_AGENTS_BLOCK_TEMPLATE = _REPO_ROOT / "templates" / "agents-block.md"


def _compose_block(
    project_code: str, api_url: str, notes: str, data_root: Path,
    project_dir: Path | str = "<the registered project path>",
) -> str:
    """The block between the markers, from the editable template
    (Settings → Agent prompts) with this project's values filled in."""
    template = string.Template(_AGENTS_BLOCK_TEMPLATE.read_text(encoding="utf-8"))
    body = template.safe_substitute(
        project_code=project_code,
        contract=str(contract_path()),
        api_url=api_url,
        data_root=str(data_root),
        project_dir=str(project_dir),
        notes_line=(f"\n- Project notes: {notes.strip()}" if notes.strip() else ""),
    ).strip("\n")
    return "\n".join([BEGIN_MARK, body, END_MARK])


# ---------------------------------------------------------------------------
# OpenCode plugin — automatic verbatim capture
# ---------------------------------------------------------------------------

_OPENCODE_TEMPLATE = _REPO_ROOT / "scripts" / "hooks" / "slightly-parallel-opencode.js"
_CAPTURE_CLI = _REPO_ROOT / "scripts" / "hooks" / "capture-cli.py"


def _compose_opencode_plugin(project_code: str, data_root: Path) -> str:
    """The shipped plugin template with this project's values baked in."""
    template = _OPENCODE_TEMPLATE.read_text(encoding="utf-8")
    config = (
        "const SP = {\n"
        "  // Written by the Slightly Parallel Setup page — re-integrate to refresh.\n"
        # JSON strings are JavaScript strings: a quote in a path stays text.
        f"  python: {json.dumps(_plugin_python())},\n"
        f"  captureCli: {json.dumps(str(_CAPTURE_CLI))},\n"
        f"  project: {json.dumps(project_code)},\n"
        f"  dataRoot: {json.dumps(str(data_root))},\n"
        "}"
    )
    start = template.index("const SP = {")
    end = template.index("}", template.index("dataRoot")) + 1
    return template[:start] + config + template[end:]


# ---------------------------------------------------------------------------
# Claude Code hooks — automatic verbatim capture
# ---------------------------------------------------------------------------

_CAPTURE_SCRIPT = _REPO_ROOT / "scripts" / "hooks" / "claude-code-capture.py"


def _windows() -> bool:
    return os.name == "nt"


def _venv_python() -> Path:
    """The backend's own interpreter, where each system puts it."""
    v = _REPO_ROOT / "backend" / ".venv"
    return v / "Scripts" / "python.exe" if _windows() else v / "bin" / "python"


def _plugin_python() -> list[str]:
    """The interpreter for the OpenCode plugin, as argv words (its shell
    template spreads an array). The same choice as the hooks: python3 where
    it exists; on Windows the backend's own interpreter, else the py launcher."""
    if not _windows():
        return ["python3"]
    venv = _venv_python()
    return [str(venv)] if venv.exists() else ["py", "-3"]


def _hook_python() -> str:
    """What a hook command starts with. Linux and macOS: python3, as always
    (a changed line would read as an outdated install). Windows has no
    python3: the backend's own interpreter by its full path, else the py
    launcher."""
    if not _windows():
        return "python3"
    venv = _venv_python()
    return f'"{_arg(venv)}"' if venv.exists() else "py -3"


def _arg(path: Path) -> str:
    """A path inside the quotes of a hook line, with forward slashes. Python
    takes them on Windows too, and a backslash before the closing quote
    (a data folder at a drive's root, D:\\) escaped it in the shell the
    tool runs, which then refused every prompt; a UNC path lost a slash."""
    return str(path).replace("\\", "/") if _windows() else str(path)


#: Characters sh reads inside double quotes: a folder named with one was
#: another folder (``$HOME``), or ran a command (`` `x` ``), in every hook line.
_SH_SPECIAL = set('$`\\"!')


def _q(path: Path) -> str:
    """A path as one word of a hook line: in double quotes, as always (an
    unchanged line is an unchanged install), unless sh would read something
    in it; then in single quotes, which sh reads as written (round 5)."""
    text = _arg(path)
    if not _windows() and _SH_SPECIAL & set(text):
        import shlex
        return shlex.quote(text)
    return f'"{text}"'


def _hook_command(project_code: str, data_root: Path, tool: str = "claude-code") -> str:
    """The hook line. It ends in ``|| exit 0`` (read the same by sh and
    cmd): when the script is gone — the repository moved, renamed or
    deleted — python exits 2, and Claude Code reads exit 2 on
    UserPromptSubmit as "block this prompt" and on Stop as "keep going".
    A hook must never do either."""
    # Built by the function the readers rebuild Setup's lines with (setup_work.hook_line).
    name = {"claude-code": "claude", "codex": "codex"}[tool]
    if tool == "codex" and _windows():
        # Codex runs a hook in PowerShell on Windows: a quoted path there is a
        # string, not a command, without the call operator, and Windows
        # PowerShell 5.1 has no ||. The hook failed on every prompt.
        return hook_line(name, _hook_python(), _q(_CAPTURE_SCRIPT), project_code, _q(data_root), "powershell")
    return hook_line(name, _hook_python(), _q(_CAPTURE_SCRIPT), project_code, _q(data_root))


_STATUSLINE_SCRIPT = _REPO_ROOT / "scripts" / "hooks" / "statusline.py"
#: The user's Claude Code settings (where an operator's own status line
#: usually is). Tests point it at a temporary file (conftest).
CLAUDE_USER_SETTINGS: Path | None = None


def _claude_user_settings() -> Path:
    if CLAUDE_USER_SETTINGS is not None:
        return CLAUDE_USER_SETTINGS
    # CLAUDE_CONFIG_DIR moves the home-folder settings (docs: settings, "Find or create").
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "settings.json"


def _statusline_base(data_root: Path) -> str:
    """Our status line command without the one it wraps."""
    return f'{_hook_python()} {_q(_STATUSLINE_SCRIPT)} --data-root {_q(data_root)}'


def _inherited_statusline(project_dir: Path) -> dict | None:
    """The status line this folder shows without ours: the shared project
    settings' (.claude/settings.json), else the user's. Ours outranks both
    from the local file, so it runs this one after itself."""
    for path in (project_dir / ".claude" / "settings.json", _claude_user_settings()):
        try:
            entry = json.loads(path.read_text(encoding="utf-8-sig")).get("statusLine")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(entry, dict) and str(entry.get("command") or "").strip() and not is_sp_statusline(entry):
            return entry
    return None


_DATA_ROOT_ARG_RE = re.compile(r'--data-root\s+"([^"]+)"')


def _data_root_of(command: str) -> str:
    """The data folder a hook or status line names, in double or single quotes."""
    m = _DATA_ROOT_ARG_RE.search(command or "")
    if m:
        return m.group(1)
    import shlex
    try:
        words = shlex.split(command or "")
    except ValueError:
        return ""
    return next((words[i + 1] for i, w in enumerate(words[:-1]) if w == "--data-root"), "")


def _side_record(command: str, data_root: Path, key: str) -> dict | None:
    """The side file of ``key``: in this data root, else in the one the line
    itself names (Setup run again after the data folder moved)."""
    got = read_statusline_then(data_root, key)
    if got is None:
        named = _data_root_of(command)
        if named and Path(named) != Path(data_root):
            got = read_statusline_then(Path(named), key)
    return got


def _statusline_plan(text: str, project_dir: Path, data_root: Path) -> tuple[str, str, tuple[Path, dict] | None]:
    """Our status line in a folder's local settings text: (new text, action,
    the side file to write first — or None when the one there stands). The
    side file holds the operator's own line (integration_text, "Claude
    Code's status line"): kept whole when it stood in this file, else read
    at every run from the shared project settings or the user's."""
    key = statusline_key(project_dir)
    command = f"{_statusline_base(data_root)} --then-key {key}"
    try:
        current = json.loads(text.lstrip("\ufeff") or "{}").get("statusLine")
    except (ValueError, AttributeError):
        current = None
    new_text, action, own = _upsert_statusline(text, command, _inherited_statusline(project_dir), windows=_windows())
    current_cmd = str(current.get("command", "")) if isinstance(current, dict) else ""
    kept = _side_record(current_cmd, data_root, statusline_key_of(current_cmd) or key) \
        if is_sp_statusline(current) else read_statusline_then(data_root, key)
    here = read_statusline_then(data_root, key)
    user = str(_claude_user_settings())
    if own is not None:
        rec = {"from": "local", "command": str(own.get("command") or ""), "entry": own,
               "folder": str(project_dir), "user_settings": user}
    elif kept and kept.get("from") == "local" and is_sp_statusline(current):
        rec = kept               # ours already, wrapping this file's own line: it stays
    else:
        inherited = _inherited_statusline(project_dir)
        shared_file = project_dir / ".claude" / "settings.json"
        try:
            in_project = isinstance(json.loads(shared_file.read_text(encoding="utf-8-sig")).get("statusLine"), dict)
        except (OSError, ValueError, AttributeError):
            in_project = False
        rec = {"from": "project" if in_project and inherited is not None else "user",
               "command": str((inherited or {}).get("command") or ""), "folder": str(project_dir), "user_settings": user}
    path = statusline_then_path(data_root, key)
    return new_text, action, ((path, rec) if path is not None and rec != here else None)


def _write_side(side: tuple[Path, dict] | None) -> None:
    if side is not None:
        side[0].parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(side[0], side[1])


def _statusline_restore(text: str, data_root: Path, *, project_dir: Path | None = None
                       ) -> tuple[dict | None, Path | None]:
    """(the operator's own entry to put back, our side file) for the status
    line of ours in a folder's local settings text."""
    try:
        entry = json.loads(text.lstrip("\ufeff") or "{}").get("statusLine")
    except (ValueError, AttributeError):
        return None, None
    if not is_sp_statusline(entry):
        if project_dir is not None:
            # A previous disable may have restored the original line
            # before it could remove the service file.
            key = statusline_key(project_dir)
            record = read_statusline_then(data_root, key)
            if record and record.get("folder") == str(project_dir):
                return None, statusline_then_path(data_root, key)
        return None, None
    key = statusline_key_of(str(entry.get("command", "")))
    if not key:
        return None, None
    rec = _side_record(str(entry.get("command", "")), data_root, key)
    own = rec.get("entry") if isinstance(rec, dict) and rec.get("from") == "local" else None
    return (own if isinstance(own, dict) else None), statusline_then_path(data_root, key)


def ensure_statuslines(data_root: Path) -> list[str]:
    """Bring every registered folder that has our hooks up to date, so Claude
    Code's plan limits are read without the operator pressing anything
    again: our status line beside the hooks (Claude Code gives those limits
    only to the status line — docs: statusline, rate_limits), moved to the
    side file when an older Setup wrote the wrapped command into the line;
    and the SessionEnd, StopFailure and SessionStart hooks. Installed Codex hooks
    also gain SessionStart for resume and compaction. A folder whose status line was
    turned off in Setup (integrations.csv ``statusline`` "off") gets none.
    Run once at the server's start, under the lock Setup's edits take;
    idempotent; a folder it cannot read or write is skipped and logged,
    never raised. Answers the folders it changed."""
    import logging
    log = logging.getLogger("sp.setup")
    changed: list[str] = []
    with _FOLDER_LOCK:
        try:
            rows = read_rows(data_root / "integrations.csv")
        except Exception as exc:  # noqa: BLE001 — a damaged list changes nothing
            log.warning("status line not checked: %s", exc)
            return changed
        for r in rows:
            raw = str(r.get("path") or "").strip()
            if not raw:
                continue
            project_dir = Path(raw)
            codex = project_dir / ".codex" / "hooks.json"
            if codex.is_file():
                try:
                    existing = codex.read_text(encoding="utf-8")
                    command = our_hook_command(existing, "codex", str(data_root))
                    if command:
                        updated, action = _upsert_hooks(existing, command, label=str(codex), events=("SessionStart",),
                                                        data_root=str(data_root), preserve_commands=True)
                        if action == "updated":
                            write_in_place(codex, updated)
                            changed.append(raw)
                except (OSError, ValueError) as exc:
                    log.warning("Codex hooks not updated in %s: %s", raw, exc)
            if not _hooks_installed(raw, str(data_root)):
                continue
            hooks_path = project_dir / ".claude" / "settings.local.json"
            try:
                existing = hooks_path.read_text(encoding="utf-8")
                new_text, action = existing, "unchanged"
                ours = our_hook_command(existing, "claude", str(data_root))
                if ours:
                    # Preserve existing per-event commands. Older installs can
                    # also lack the three events from previous upgrades.
                    new_text, action = _upsert_hooks(existing, ours, events=CLAUDE_EVENTS, data_root=str(data_root),
                                                     preserve_commands=True)
                side = None
                if str(r.get("statusline") or "").strip() != "off":
                    new_text, sl_action, side = _statusline_plan(new_text, project_dir, data_root)
                    action = "updated" if "unchanged" != sl_action or action != "unchanged" else "unchanged"
                if action != "unchanged" or side is not None:
                    _write_side(side)
                    if new_text != existing:
                        write_in_place(hooks_path, new_text)
                    if raw not in changed:
                        changed.append(raw)
                    log.info("hooks and status line brought up to date in %s", raw)
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                log.warning("status line not added in %s: %s", raw, exc)
    return changed


_CURSOR_SCRIPT = _REPO_ROOT / "scripts" / "hooks" / "cursor-capture.py"


def _cursor_hook_command(project_code: str, data_root: Path, *, script: Path = _CURSOR_SCRIPT) -> str:
    """The Cursor hook line: its own adapter, which answers the JSON Cursor
    reads on stdout. The same ``|| exit 0`` tail as the other hooks: Cursor
    reads exit 2 as "block", and a moved repository must never block a prompt."""
    name = "antigravity" if script.name == ANTIGRAVITY_SCRIPT else "cursor"
    if _windows():
        # The desktop client pipes JSON to this command in PowerShell.
        def quoted(path: Path) -> str:
            escaped = re.sub(r'([`$“”„])', r'`\1', _arg(path))
            return f'"{escaped}"'

        python = _venv_python()
        interpreter = quoted(python) if python.exists() else "py -3"
        return hook_line(name, interpreter, quoted(script), project_code, quoted(data_root), "powershell")
    return hook_line(name, _hook_python(), _q(script), project_code, _q(data_root))


def _write_or_remove(path: Path, text: str) -> None:
    """Write the file, or remove it when all that is left is an empty object."""
    try:
        empty = json.loads(text.removeprefix("\ufeff")) == {}   # a byte-order mark alone is no content
    except json.JSONDecodeError:
        empty = False
    if empty:
        path.unlink()
    else:
        write_in_place(path, text)


def _rmdir_if_empty(*folders: Path) -> None:
    for folder in folders:
        try:
            folder.rmdir()   # fails, rightly, on a folder that holds anything
        except OSError:
            return


def _validated_dir(raw: str, label: str = "project_dir") -> Path:
    if not raw or not raw.strip():
        raise HTTPException(status_code=422, detail=f"{label} is required")
    p = Path(raw.strip()).expanduser()
    if not p.is_absolute():
        raise HTTPException(
            status_code=422, detail=f"{label} must be an absolute path"
        )
    try:
        p = p.resolve()
    except (OSError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail=f"cannot resolve path: {exc}")
    if not p.is_dir():
        raise HTTPException(status_code=422, detail=f"not an existing directory: {p}")
    return p


def _api_url(request: Request) -> str:
    """The backend's canonical address for agents.

    Derived from settings, not request.base_url — in dev the request arrives
    through the Vite proxy and base_url would name the dev server's port.
    """
    settings: Settings = request.app.state.settings
    return loopback_url(settings.port, host=settings.host)


def tools_installed(home: Path | None = None) -> dict[str, bool]:
    """Which tools this computer has: the command on PATH, or the folder the
    tool keeps its settings in (an app started from a menu leaves that too)."""
    home = home or Path.home()
    marks = {
        "claude": (("claude",), (".claude",)),
        # Not ~/.codex itself: Setup writes the MCP server there for everyone.
        "codex": (("codex",), (".codex/sessions", ".codex/auth.json")),
        "opencode": (("opencode",), (".config/opencode", ".local/share/opencode")),
        "antigravity": (("agy", "antigravity"), (".gemini/antigravity-cli", ".gemini/antigravity-ide")),
        "cursor": (("cursor", "cursor-agent"), (".cursor",)),
    }
    return {
        tool: any(shutil.which(c) for c in commands) or any((home / d).exists() for d in dirs)
        for tool, (commands, dirs) in marks.items()
    }


def _is_git_repo(path_raw: str) -> bool:
    """Optional: a repo lets file entries fill line counts automatically."""
    p = Path(path_raw)
    if not p.is_dir():
        return False
    return git_read(p, "rev-parse", "--is-inside-work-tree", timeout=GIT_REPO_PROBE_TIMEOUT_S) is not None


@router.get("/api/setup/info")
def setup_info(
    request: Request,
    store: ViewStore = Depends(get_store),
) -> dict:
    """Everything the Setup page needs: detected paths + known integrations."""
    root = _codex_data_root(request)   # once: as the notify and the hook lines name it
    codex = codex_status(root)
    from .. import capturewatch
    skip = capturewatch.ignored(store.data_root)
    gone = capturewatch.check(store).get("lost", [])
    integrations = [
        {
            "project": r.get("project", ""),
            "path": r.get("path", ""),
            "created_date": r.get("created_date", ""),
            "status": _integration_status(r.get("path", "")),
            "hooks": _hooks_installed(r.get("path", ""), root),
            # Our status line, which reads Claude Code's plan limits.
            "statusline": _statusline_installed(r.get("path", "")),
            # The operator cleared the status line for this folder in Setup.
            "statusline_off": (r.get("statusline") or "").strip() == "off",
            # Which tools record their chats here; a tool this computer has
            # and the project lacks loses its chats without a word.
            "tools": _tools_wired(r.get("path", ""), root, codex_global=codex["state"] == "installed"),
            # Hooks here that run our script and are not this server's
            # Setup's: changed by hand, or for another data folder. Setup
            # leaves them, and the page says so.
            "hooks_not_setups": _hooks_not_setups(r.get("path", ""), root),
            # Sessions of the last week the tool ran here and nothing recorded.
            "lost": {g["tool"]: g["sessions"] for g in gone if g["project"] == r.get("project") and g["sessions"] and not g["ignored"]},
            # Sessions nothing recorded that can still be imported from the tool's own log.
            "importable": {g["tool"]: g["sessions"] + g["earlier"] for g in gone if g["project"] == r.get("project")},
            "ignored": sorted(k.split(":", 1)[1] for k in skip if k.split(":", 1)[0] == r.get("project")),
            # A hook whose script path no longer exists records nothing:
            # Setup has to be run again from where the app now lives.
            "hooks_missing_script": _missing_hook_scripts(r.get("path", "")),
            "git": _is_git_repo(r.get("path", "")),
        }
        for r in read_rows(store.data_root / "integrations.csv")
    ]
    # An adapter counts as verified once a real captured agent with its
    # id prefix exists anywhere in the data — self-updating proof.
    seen_tools = {agent_tool_of(str(a.get("agent_id") or "")) for a in store.agents()}
    adapters = {
        "claude_verified": "claude-code" in seen_tools,
        "opencode_verified": "opencode" in seen_tools,
        "codex_verified": "codex" in seen_tools,
        "cursor_verified": "cursor" in seen_tools,
    }
    return {
        "data_projects": known_projects(store),
        "app_root": str(_REPO_ROOT),
        "contract_path": str(contract_path()),
        "contract_exists": contract_path().exists(),
        "data_root": str(store.data_root),
        # The example project (example.py): on, there, being played.
        "example": example.describe(request.app),
        "api_url": _api_url(request),
        "integrations": integrations,
        "codex": codex,
        "antigravity_survey": antigravity_survey_status(),
        "adapters": adapters,
        "tools_installed": tools_installed(),
        "computer": _computer(),
    }


# ---------------------------------------------------------------------------
# This computer: start at login, and the shortcut (autostart.py)
# ---------------------------------------------------------------------------

# Where they are written: the user's home, and this folder's .sp/ for the
# record of what was written. Tests point both at a temporary folder
# (conftest), as they do CODEX_CONFIG_PATH.
AUTOSTART_HOME: Path | None = None
AUTOSTART_ROOT: Path = _REPO_ROOT
SANDBOX_REFUSAL = "a test server (SP_SANDBOX=1) does not change this computer's login or desktop"


def _computer() -> dict:
    from .. import autostart
    return {**autostart.status(AUTOSTART_ROOT), "system": autostart.platform_key(),
            "sandbox": os.environ.get("SP_SANDBOX") == "1" and AUTOSTART_HOME is None}


def _switch(kind: str, on: bool) -> list[str]:
    """Turn one on or off; the files written or removed. Refused on a test
    server, which must not reach the operator's login or desktop."""
    from .. import autostart
    if os.environ.get("SP_SANDBOX") == "1" and AUTOSTART_HOME is None:
        raise HTTPException(status_code=409, detail=SANDBOX_REFUSAL)
    try:
        if on:
            return autostart.enable(AUTOSTART_ROOT, kind, home=AUTOSTART_HOME)
        return autostart.disable(AUTOSTART_ROOT, kind)
    except (OSError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail=f"{kind}: {exc}") from exc


@router.post("/api/setup/computer")
def setup_computer(body: dict = Body(...)) -> dict:
    """Settings › General: ``{autostart: bool}`` and/or ``{shortcut: bool}``."""
    changed: dict[str, list[str]] = {}
    for kind in ("autostart", "shortcut"):
        if kind in body:
            changed[kind] = _switch(kind, bool(body[kind]))
    return {"changed": changed, "computer": _computer()}


@router.post("/api/setup/integrate")
def integrate(
    request: Request,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Write (or refresh) the integration block in a target project.

    ``dry_run: true`` returns the exact planned content without touching
    disk — the page shows this as the preview.
    """
    with _FOLDER_LOCK:
        try:
            return _integrate(request, body, store)
        except EditedHook as exc:
            # Raised while the edits are planned: nothing has been written.
            raise HTTPException(status_code=409, detail=str(exc)) from exc


def _write_planned_file(path: Path, data: str | bytes, *, mkdir: bool = False) -> None:
    created_dirs: list[Path] = []
    try:
        if mkdir:
            missing: list[Path] = []
            cur = path.parent
            while not cur.exists() and cur != cur.parent:
                missing.append(cur)
                cur = cur.parent
            for folder in reversed(missing):
                folder.mkdir(exist_ok=True)
                created_dirs.append(folder)
        write_in_place(path, data)
    except OSError as exc:
        if created_dirs:
            _rmdir_if_empty(*reversed(created_dirs))
        raise HTTPException(status_code=422, detail=f"cannot write {path}: {exc}") from exc


def _record_integration(
    data_root: Path, project_code: str, project_dir: Path, statusline: str | None,
) -> None:
    # The look and the append are one locked step: two Setup posts at
    # once both found no row and wrote one each.
    same = lambda r: r.get("project") == project_code and r.get("path") == str(project_dir)  # noqa: E731
    try:
        stored = append_if_absent(
            data_root / "integrations.csv",
            _INTEGRATIONS_COLUMNS,
            {
                "project": project_code,
                "path": str(project_dir),
                "created_date": today_yymm_dd(),
                "statusline": statusline or "",
            },
            same,
        )
        if stored is not None and statusline is not None and (stored.get("statusline") or "") != statusline:
            def mark(rows: list[dict[str, str]]) -> bool:
                for r in rows:
                    if same(r):
                        r["statusline"] = statusline
                return True
            rewrite_rows(data_root / "integrations.csv", _INTEGRATIONS_COLUMNS, mark)
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot record integration: {exc}") from exc


def _write_setup_intent(
    data_root: Path, op_id: str, project_code: str, project_dir: Path, files: list[Path],
) -> Path:
    intent_path = data_root / _SETUP_OPS_DIR / f"{op_id}.json"
    try:
        atomic_write_json(intent_path, {
            "op_id": op_id,
            "project_code": project_code,
            "project_dir": str(project_dir),
            "files": [str(p) for p in files],
        })
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot record setup intent: {exc}") from exc
    return intent_path


def _clear_project_setup_intents(
    data_root: Path, project_code: str, project_dir: str | None = None,
) -> None:
    ops_dir = data_root / _SETUP_OPS_DIR
    if not ops_dir.is_dir():
        return
    for entry in ops_dir.glob("*.json"):
        try:
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (isinstance(payload, dict)
                and payload.get("project_code") == project_code
                and (project_dir is None or payload.get("project_dir") == project_dir)):
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass
    _rmdir_if_empty(ops_dir)


def _integrate(request: Request, body: dict, store: ViewStore) -> dict:
    project_code = str(body.get("project_code") or "").strip()
    if not _PROJECT_CODE_RE.match(project_code):
        raise HTTPException(
            status_code=422,
            detail=(
                "project_code must be a lowercase slug "
                "(letters, digits, '-', '_'; max 64 chars)"
            ),
        )
    if windows_reserved(project_code):
        raise HTTPException(
            status_code=422,
            detail=(f"project_code {project_code} is a name Windows keeps for a device "
                    "(con, prn, aux, nul, com1–com9, lpt1–lpt9): choose another"),
        )
    project_dir = _validated_dir(str(body.get("project_dir") or ""))
    write_agents = bool(body.get("write_agents", True))
    write_bridge = bool(body.get("write_claude_bridge", True))
    write_hooks = bool(body.get("write_claude_hooks", True))
    # The status line that reads the plan limits, with the Claude Code hooks;
    # cleared, ours is taken out and the server's start adds none.
    write_statusline = write_hooks and bool(body.get("write_claude_statusline", True))
    statusline_off = write_hooks and not write_statusline
    side_write: tuple[Path, dict] | None = None
    side_drop: Path | None = None
    write_opencode = bool(body.get("write_opencode_plugin", False))
    raw_opencode_watch = body.get("write_opencode_watch_ignores", False)
    if not isinstance(raw_opencode_watch, bool):
        raise HTTPException(
            status_code=422,
            detail="write_opencode_watch_ignores must be a boolean",
        )
    if raw_opencode_watch and not write_opencode:
        raise HTTPException(
            status_code=422,
            detail="write_opencode_watch_ignores requires write_opencode_plugin",
        )
    write_opencode_watch = raw_opencode_watch
    write_codex = bool(body.get("write_codex_hooks", False))
    write_antigravity = bool(body.get("write_antigravity_hooks", False))
    raw_disable_ag = body.get("disable_antigravity_survey", False)
    if not isinstance(raw_disable_ag, bool):
        raise HTTPException(status_code=422, detail="disable_antigravity_survey must be a boolean")
    disable_antigravity_survey = raw_disable_ag
    write_cursor = bool(body.get("write_cursor_hooks", False))
    write_mcp = bool(body.get("write_mcp", True))
    dry_run = bool(body.get("dry_run", False))
    # Phase 1: validate and plan every write before touching disk.
    codex_config = _read_codex_config() if write_codex else None
    ag_settings = _read_antigravity_settings() if disable_antigravity_survey else None
    # Plan opencode.json before touching any project file so an invalid config
    # or receipt fails cleanly without partial writes.
    opencode_mcp = mcp_server_entry(_api_url(request)) if (write_mcp and write_opencode) else None
    opencode_plan = (
        _plan_opencode_config(
            project_dir,
            store.data_root,
            opencode_mcp,
            add_watch_ignores=write_opencode_watch,
        )
        if (opencode_mcp is not None or write_opencode_watch)
        else None
    )
    # One line of the file agents read: no line breaks (a break would start
    # a new instruction of its own), and no essay.
    notes = " ".join(str(body.get("notes") or "").split())[:NOTES_MAX]

    block = _compose_block(
        project_code, _api_url(request), notes,
        request.app.state.settings.data_root, project_dir,
    )

    results: list[dict] = []
    # Planned writes inside project_dir: (path, payload-or-None, mkdir, side_write, side_drop).
    project_writes: list[tuple[Path, str | bytes | None, bool, tuple[Path, dict] | None, Path | None]] = []
    ag_write: tuple[bytes | None, str] | None = None
    codex_write: tuple[bytes | None, str] | None = None
    agents_path, claude_path = project_dir / "AGENTS.md", project_dir / "CLAUDE.md"
    shared = shared_instructions(agents_path)

    if write_agents:
        try:
            existing = ((agents_path.read_bytes().decode() if shared else agents_path.read_text(encoding="utf-8"))
                        if agents_path.exists() else "")
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=422, detail=f"cannot read {agents_path}: {exc}")
        if shared:
            new_text, action = upsert_shared_agents(existing, block)
        else:
            new_text, action = _upsert_block(existing, block)
        if action != "unchanged":
            project_writes.append((agents_path, new_text.encode() if shared else new_text, False, None, None))
        results.append(
            {"file": str(agents_path), "action": action, "content": block}
        )

    if write_bridge and shared:
        # Claude already reads AGENTS.md through the link. A bridge would import itself.
        results.append({"file": str(claude_path), "action": "unchanged", "content": ""})
    elif write_bridge:
        created = False
        try:
            existing = claude_path.read_bytes().decode()
        except FileNotFoundError:
            existing = ""
            created = not claude_path.is_symlink()
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=422, detail=f"cannot read {claude_path}: {exc}")
        new_text, action = _upsert_bridge(existing, created=created)
        if action != "unchanged":
            project_writes.append((claude_path, new_text.encode(), False, None, None))
        results.append(
            {"file": str(claude_path), "action": action, "content": BRIDGE_LINE}
        )

    # This server's data folder, the one string every hook line of ours is
    # compared with — here, on the Setup page and on disconnect.
    hooks_root = str(request.app.state.settings.data_root)
    if write_hooks:
        hooks_path = project_dir / ".claude" / "settings.local.json"
        try:
            existing = (
                hooks_path.read_text(encoding="utf-8")
                if hooks_path.exists()
                else ""
            )
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(
                status_code=422, detail=f"cannot read {hooks_path}: {exc}"
            )
        command = _hook_command(
            project_code, request.app.state.settings.data_root
        )
        new_text, action = _upsert_hooks(existing, command, events=CLAUDE_EVENTS, data_root=hooks_root)
        data_root = request.app.state.settings.data_root
        if write_statusline:
            try:
                new_text, sl_action, side_write = _statusline_plan(new_text, project_dir, data_root)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            if action == "unchanged" and sl_action != "unchanged":
                action = "updated"
        elif statusline_off:
            restore, side_drop = _statusline_restore(new_text, data_root, project_dir=project_dir)
            new_text, sl_action = _remove_statusline(new_text, windows=_windows(), restore=restore)
            if action == "unchanged" and sl_action != "unchanged":
                action = "updated"
        if action != "unchanged" or side_write is not None or side_drop is not None:
            project_writes.append((
                hooks_path, new_text if action != "unchanged" else None, True, side_write, side_drop,
            ))
        results.append(
            {"file": str(hooks_path), "action": action, "content": new_text}
        )

    if write_codex:
        # Codex hooks: per project, including role delivery on SessionStart.
        codex_path = project_dir / ".codex" / "hooks.json"
        try:
            existing = (
                codex_path.read_text(encoding="utf-8") if codex_path.exists() else ""
            )
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=422, detail=f"cannot read {codex_path}: {exc}")
        command = _hook_command(
            project_code, request.app.state.settings.data_root, tool="codex"
        )
        new_text, action = _upsert_hooks(existing, command, label=".codex/hooks.json", events=CODEX_EVENTS,
                                         data_root=hooks_root)
        if action != "unchanged":
            project_writes.append((codex_path, new_text, True, None, None))
        results.append(
            {"file": str(codex_path), "action": action, "content": new_text}
        )
        # Codex lists its MCP servers in ~/.codex/config.toml only, one block
        # for every project. Without it a Codex agent reads the contract and
        # can write nothing it asks for.
        assert codex_config is not None
        original, config = codex_config
        codex_block = codex_mcp_block(_api_url(request))
        new_config, mcp_action = _upsert_codex_mcp(config, codex_block)
        if mcp_action not in ("unchanged", "kept"):
            codex_write = (original, new_config)
        result = {"file": str(CODEX_CONFIG_PATH), "action": mcp_action, "content": codex_block}
        notices = []
        if has_our_codex_notify(config, _codex_data_root(request)):
            notices.append("Legacy Codex notify is still configured globally. Project hooks capture this folder when available.")
        if mcp_action == "kept" and codex_mcp_left_alone(config):
            notices.append(CODEX_MCP_KEPT_NOTICE)
        if notices:
            result["notice"] = " ".join(notices)
        results.append(result)

    if write_antigravity:
        directory = project_dir / ".agents"
        if directory.is_symlink() or any((directory / name).is_symlink() for name in ("hooks.json", "mcp_config.json")):
            raise HTTPException(status_code=422, detail="Antigravity project settings must be local files")
        hooks_path = directory / "hooks.json"
        command = _cursor_hook_command(project_code, request.app.state.settings.data_root,
                                       script=_CURSOR_SCRIPT.with_name("antigravity_capture.py"))
        try:
            existing = hooks_path.read_text(encoding="utf-8") if hooks_path.exists() else ""
        except (OSError, UnicodeDecodeError) as exc:   # the words of the other tools, and of the page
            raise HTTPException(status_code=422, detail=f"cannot read {hooks_path}: {exc}")
        try:
            new_text, action = antigravity_hooks(existing, command, hooks_root)
        except EditedHook:
            raise   # its own answer: 409, with what to do
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"cannot update {hooks_path}: {exc}")
        if action != "unchanged":
            project_writes.append((hooks_path, new_text, True, None, None))
        results.append({"file": str(hooks_path), "action": action, "content": new_text})

    if disable_antigravity_survey:
        assert ag_settings is not None
        original_ag, ag_data = ag_settings
        if ag_data.get("showFeedbackSurvey") is False:
            ag_action = "unchanged"
            ag_text = json.dumps(ag_data, indent=2, ensure_ascii=False) + "\n"
        else:
            ag_updated = {**ag_data, "showFeedbackSurvey": False}
            ag_action = "updated" if original_ag is not None else "created"
            ag_text = json.dumps(ag_updated, indent=2, ensure_ascii=False) + "\n"
            ag_write = (original_ag, ag_text)
        results.append({"file": str(ANTIGRAVITY_SETTINGS_PATH), "action": ag_action, "content": ag_text})

    if write_cursor:
        # Cursor hooks: per project, three events in Cursor's own shape.
        cursor_path = project_dir / ".cursor" / "hooks.json"
        try:
            existing = (
                cursor_path.read_text(encoding="utf-8") if cursor_path.exists() else ""
            )
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=422, detail=f"cannot read {cursor_path}: {exc}")
        new_text, action = _upsert_cursor_hooks(
            existing, _cursor_hook_command(project_code, request.app.state.settings.data_root), hooks_root,
        )
        if action != "unchanged":
            project_writes.append((cursor_path, new_text, True, None, None))
        results.append(
            {"file": str(cursor_path), "action": action, "content": new_text}
        )

    if write_opencode:
        plugin_path = project_dir / ".opencode" / "plugin" / _OPENCODE_PLUGIN
        content = _compose_opencode_plugin(
            project_code, request.app.state.settings.data_root
        )
        try:
            existing = (
                plugin_path.read_text(encoding="utf-8")
                if plugin_path.exists()
                else ""
            )
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(
                status_code=422, detail=f"cannot read {plugin_path}: {exc}"
            )
        action = (
            "unchanged"
            if existing == content
            else ("updated" if existing else "created")
        )
        if action != "unchanged":
            project_writes.append((plugin_path, content, True, None, None))
        results.append(
            {"file": str(plugin_path), "action": action, "content": content}
        )

    if write_mcp:
        # How agents write: the MCP server, wired where each tool looks for
        # it. Claude Code reads .mcp.json in the project; Cursor reads
        # .cursor/mcp.json (the same shape, https://cursor.com/docs/context/mcp);
        # OpenCode reads opencode.json; Codex's config is global
        # (POST /api/setup/codex).
        entry = mcp_server_entry(_api_url(request))
        mcp_targets: list[tuple[Path, str, dict, Any]] = [
            (project_dir / ".mcp.json", "mcpServers", entry, None),
        ]
        if write_antigravity:
            ag_entry = {**entry, "cwd": str(project_dir), "env": {**entry["env"], "SP_MCP_TOOL": "antigravity"}}
            mcp_targets.append((project_dir / ".agents" / "mcp_config.json", "mcpServers", ag_entry, None))
        if write_cursor:
            mcp_targets.append((project_dir / ".cursor" / "mcp.json", "mcpServers", entry, None))
        for mcp_path, top, mcp_entry, also in mcp_targets:
            row, planned = _plan_mcp_file(mcp_path, top, mcp_entry, also=also)
            results.append(row)
            if planned is not None:
                project_writes.append((planned[0], planned[1], True, None, None))
    if opencode_plan is not None:
        results.append(opencode_plan[0])

    if not dry_run:
        # Phase 2: independent global configs write before any project file or
        # registry row so their failure (409/422) leaves project_dir untouched.
        if ag_write is not None:
            _write_antigravity_settings(*ag_write)
        if codex_write is not None:
            _write_codex_config(*codex_write)

        # Phase 3: record the integration and planned write intent (with op_id)
        # before the first write into project_dir, so a failure on any file
        # still lets /api/setup/forget clean everything written so far.
        statusline = "off" if statusline_off else "" if write_statusline else None
        _record_integration(store.data_root, project_code, project_dir, statusline)
        op_id = f"op_{secrets.token_hex(6)}"
        planned_files = [p for p, *_ in project_writes]
        if opencode_plan is not None and opencode_plan[0]["action"] != "unchanged":
            planned_files.append(project_dir / "opencode.json")
        _write_setup_intent(
            store.data_root, op_id, project_code, project_dir, planned_files,
        )

        # Phase 4: write planned project files.
        for target_path, payload, mkdir, step_side_write, step_side_drop in project_writes:
            if step_side_write is not None:
                try:
                    # The side file first: the line never names one that is not there.
                    _write_side(step_side_write)
                except OSError as exc:
                    raise HTTPException(
                        status_code=422, detail=f"cannot write {step_side_write[0]}: {exc}",
                    ) from exc
            if payload is not None:
                _write_planned_file(target_path, payload, mkdir=mkdir)
            if step_side_drop is not None:
                step_side_drop.unlink(missing_ok=True)
        if opencode_plan is not None:
            planned, original_bytes, watch_side, _ = opencode_plan
            _write_opencode_plan(project_dir / "opencode.json", planned, original_bytes, watch_side)
        if not write_opencode_watch:
            _clear_stale_watch_receipt(project_dir, store.data_root)

        # Phase 5: finalize — clear current and any prior failed intents for this folder.
        _clear_project_setup_intents(store.data_root, project_code, str(project_dir))
        (store.data_root / "projects" / project_code).mkdir(
            parents=True, exist_ok=True
        )
        ultralog.refresh_git_projects(store.data_root)
        store.rebuild()
        # A project set up now gets the rules for all agents like every other.
        from .integrate import sync_all_rules
        sync_all_rules(store)

    # This computer, when asked: on only. Integrating again with a box left
    # clear turns nothing off; Settings › General does that.
    for kind, label in (("autostart", "start at login"), ("shortcut", "shortcut")):
        if not body.get(kind):
            continue
        if dry_run:
            results.append({"file": label, "action": "would turn on", "content": ""})
            continue
        try:
            for path in _switch(kind, True):
                results.append({"file": path, "action": label, "content": ""})
        except HTTPException as exc:
            results.append({"file": label, "action": "not done", "content": str(exc.detail)})

    watch_offer = (
        _opencode_watch_offer(
            project_dir,
            store.data_root,
            opencode_mcp if dry_run else None,
        )
        if (write_opencode and not write_opencode_watch)
        else None
    )

    response: dict[str, Any] = {
        "dry_run": dry_run,
        "project_code": project_code,
        "project_dir": str(project_dir),
        "results": results,
    }
    if watch_offer is not None:
        response["opencode_watch_offer"] = watch_offer
    return response


def _disconnect_shared_instructions(path: Path) -> tuple[str, str, str]:
    from .integrate import remove_all_sets

    try:
        original = path.read_bytes().decode()
    except FileNotFoundError:
        return "absent", "absent", "absent"
    except (OSError, UnicodeDecodeError):
        return "unreadable", "unreadable", "unreadable"
    text, bridge = remove_bridge(original)
    text, sets = remove_all_sets(text, preserve_surroundings=True)
    text, agents = remove_shared_agents(text)
    try:
        if text != original:
            write_in_place(path, text.encode())
    except OSError:
        return "unwritable", "unwritable", "unwritable"
    return agents, sets, "removed" if bridge == "deleted" else bridge


@router.post("/api/setup/forget")
def forget(
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Disconnect: drop the registry row and undo every file Setup wrote in
    the project folder (the Claude Code, Codex and Cursor hooks, the OpenCode
    plugin, AGENTS.md block, CLAUDE.md bridge, the MCP server). Slightly Parallel's own data for the project is not touched."""
    with _FOLDER_LOCK:
        return _forget(body, store)


def _forget(body: dict, store: ViewStore) -> dict:
    project_code = str(body.get("project_code") or "").strip()
    path = str(body.get("path") or "").strip()
    csv_path = store.data_root / "integrations.csv"
    if not csv_path.exists():
        raise HTTPException(status_code=404, detail="no integrations recorded")

    def mutate(rows: list[dict[str, str]]) -> bool:
        before = len(rows)
        rows[:] = [
            r
            for r in rows
            if not (r.get("project") == project_code and r.get("path") == path)
        ]
        if len(rows) == before:
            raise HTTPException(
                status_code=404,
                detail=f"integration not found: {project_code} @ {path}",
            )
        return True

    rewrite_rows(csv_path, _INTEGRATIONS_COLUMNS, mutate)
    ultralog.refresh_git_projects(store.data_root)

    # Uninstall the OpenCode plugin if we wrote it.
    plugin_path = Path(path) / ".opencode" / "plugin" / _OPENCODE_PLUGIN
    try:
        if plugin_path.exists() and _ours(plugin_path.read_text(encoding="utf-8")):
            plugin_path.unlink()
            _rmdir_if_empty(plugin_path.parent, plugin_path.parent.parent)
    except (OSError, UnicodeDecodeError):
        pass   # a plugin file that is not UTF-8 is not ours: left in place

    # Uninstall our capture hooks from the project's local settings too:
    # Claude Code's, Codex's and Cursor's. A file left with nothing in it
    # is removed, and so is its folder when Setup made it.
    hooks_action = "unchanged"
    root = str(store.data_root)   # only this server's lines go
    for rel in _HOOK_FILES:
        hooks_path = Path(path) / rel
        if rel.parts[0] == ".agents" and (hooks_path.is_symlink() or hooks_path.parent.is_symlink()):
            continue
        tool = HOOK_TOOL_OF_FOLDER[rel.parts[0]]
        try:
            if hooks_path.exists():
                text = hooks_path.read_text(encoding="utf-8")
                if tool == "antigravity":
                    new_text, action = antigravity_hooks(text, None, root)
                elif tool == "cursor":
                    new_text, action = _remove_cursor_hooks(text, root)
                else:
                    new_text, action = _remove_hooks(text, tool, root)
                side: Path | None = None
                if rel.parts[0] == ".claude":
                    # Our status line goes too; the one it wrapped comes back.
                    restore, side = _statusline_restore(text, store.data_root, project_dir=Path(path))
                    new_text, sl_action = _remove_statusline(new_text, windows=_windows(), restore=restore)
                    action = "updated" if "updated" in (action, sl_action) else action
                if action == "updated":
                    # One file Setup could not read is said, whatever came out of the others.
                    hooks_action = hooks_action if hooks_action == "unreadable" else action
                    _write_or_remove(hooks_path, new_text)
                    _rmdir_if_empty(hooks_path.parent)
                if side is not None:
                    side.unlink(missing_ok=True)
            elif rel.parts[0] == ".claude":
                _, orphan_side = _statusline_restore("", store.data_root, project_dir=Path(path))
                if orphan_side is not None:
                    orphan_side.unlink(missing_ok=True)
        except (OSError, ValueError):
            hooks_action = "unreadable"

    # And the MCP server Setup wired in: .mcp.json for Claude Code,
    # .cursor/mcp.json for Cursor, opencode.json for OpenCode. Other
    # servers in those files stay.
    mcp_action = "unchanged"
    for mcp_path, top in (
        (Path(path) / ".mcp.json", "mcpServers"),
        (Path(path) / ".cursor" / "mcp.json", "mcpServers"),
        (Path(path) / ".agents" / "mcp_config.json", "mcpServers"),
        (Path(path) / "opencode.json", "mcp"),
    ):
        try:
            if mcp_path.parent.name == ".agents" and (mcp_path.is_symlink() or mcp_path.parent.is_symlink()):
                continue
            if top == "mcp" and mcp_path.is_symlink():
                continue
            keep_file = False
            receipt = _watch_receipt(mcp_path.parent, store.data_root) if top == "mcp" else None
            if mcp_path.exists():
                raw_bytes = mcp_path.read_bytes()
                raw_text = raw_bytes.decode("utf-8")
                new_text, action = _drop_json_key(raw_text, top, MCP_SERVER)
                if receipt is not None:
                    new_text, more = _drop_opencode_folder(new_text)
                    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
                    cleaned, keep_file = _drop_opencode_ignores(new_text, receipt, raw_sha=raw_sha)
                    if more == "updated" or cleaned != new_text:
                        action = "updated"
                    new_text = cleaned
                if action == "updated":
                    mcp_action = action
                    if keep_file:
                        write_in_place(mcp_path, new_text)
                    else:
                        _write_or_remove(mcp_path, new_text)
                    _rmdir_if_empty(mcp_path.parent)
            if receipt is not None and receipt.exists() and not receipt.is_symlink():
                _remove_watch_receipt(receipt)
        except (OSError, UnicodeDecodeError):
            mcp_action = "unreadable"

    # Both paths may be names for the same instructions file.
    from .integrate import forget_project, remove_all_sets
    agents_path, claude_path = Path(path) / "AGENTS.md", Path(path) / "CLAUDE.md"
    if shared_instructions(agents_path):
        agents_action, sets_action, bridge_action = _disconnect_shared_instructions(agents_path)
    else:
        agents_action = strip_file(agents_path, lambda t: remove_block(t, *(_marks_in(t) or (BEGIN_MARK, END_MARK))))
        sets_action = strip_file(agents_path, remove_all_sets)
        bridge_action = strip_claude_bridge(claude_path)
    # Drop the record of written sets so later sync leaves this folder alone.
    forget_project(store, project_code)
    _clear_project_setup_intents(store.data_root, project_code, path)

    return {
        "forgotten": project_code,
        "path": path,
        "hooks": hooks_action,
        # Hooks left in place: they run our script and are not this server's
        # Setup's (changed by hand, or another data folder's), per tool.
        "hooks_left": _hooks_not_setups(path, root),
        "mcp": mcp_action,
        "agents_md": agents_action,
        "sets": sets_action,
        "claude_md": bridge_action,
    }


@router.post("/api/setup/delete-data", response_model=None)
def delete_data(
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict | JSONResponse:
    """Archive everything Slightly Parallel holds for a project into ``.trash/``.

    ``confirm`` must repeat the project code — this moves chats and every
    ledger row of the project out of the live data root.
    """
    project_code = str(body.get("project_code") or "").strip()
    confirm = str(body.get("confirm") or "").strip()
    if not project_code:
        raise HTTPException(status_code=422, detail="project_code is required")
    if confirm != project_code:
        raise HTTPException(
            status_code=422, detail="confirm must repeat the project code"
        )
    if not project_delete_pending(store.data_root, project_code) and project_code not in {
        p["code"] for p in known_projects(store)
    }:
        completed = project_delete_result(store.data_root, project_code)
        if completed is not None:
            _clear_project_setup_intents(store.data_root, project_code)
            return completed
        raise HTTPException(status_code=404, detail=f"no data for project: {project_code}")
    try:
        result = delete_project_data(store, project_code)
        _clear_project_setup_intents(store.data_root, project_code)
        return result
    except LedgerUnreadable as bad:
        raise HTTPException(status_code=503, detail=bad.detail) from None
    except ProjectHeld as held:
        # Rule 1 (tk_d1d25a4d): the line, and each agent with the projects
        # its chat can move to (POST /api/agents/{id}/move-chat).
        return JSONResponse(status_code=409, content={"detail": held.detail, "held": held.held})
    except DeleteRefused as refused:
        # A rename into the trash failed (tk_dc394600): what had moved went
        # back, and the line names the path and the state.
        raise HTTPException(status_code=refused.status, detail=refused.detail) from None
    except FileSafetyError:
        raise HTTPException(status_code=503, detail="the membership ledger is held by a chat move; try again in a moment") from None


# ---------------------------------------------------------------------------
# Data root — the one piece of boot config that is web-editable.
# ---------------------------------------------------------------------------
#
# Rationale: host/port/CORS/terminal stay .env-only (changing them from a
# browser is a security lever), but the data root is a data-location choice
# a first-run user must be able to make without editing files. The path is
# validated server-side, the .env line is composed server-side, and the
# running app is hot-swapped so no restart is needed.

ENV_PATH = _REPO_ROOT / ".env"

# Characters that would break the quoted .env value as sp.py reads it back
# (sp.py read_env: a quote ends it, $ expands, a line break ends the line).
# A backslash is plain text there — no shell sources .env any more — and
# every Windows path has one.
_ENV_UNSAFE = re.compile(r'["$`\n\r]')


def _upsert_env_line(env_path: Path, key: str, value: str, *, replaces: str = "") -> None:
    """Set ``key="value"`` in .env, preserving every other line. ``replaces``
    names an older spelling of the same setting: its line is taken over, so a
    file written before a rename does not end up saying two things."""
    line = f'{key}="{value}"'
    try:
        text = env_path.read_text(encoding="utf-8-sig") if env_path.exists() else ""
    except UnicodeDecodeError as exc:
        # Never rewrite a file that could not be read: every other setting
        # in it would be gone.
        raise HTTPException(status_code=422, detail=f"{env_path} is not UTF-8 (byte {exc.start}): save it as UTF-8 first")
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot read {env_path}: {exc}")
    lines = text.splitlines()
    prefixes = tuple(f"{k}=" for k in (key, replaces) if k)
    replaced = False
    kept: list[str] = []
    for existing in lines:
        if existing.strip().startswith(prefixes):
            if not replaced:
                kept.append(line)
                replaced = True
            continue                      # an older spelling of the same thing
        kept.append(existing)
    if not replaced:
        kept.append(line)
    lines = kept
    write_in_place(env_path, "\n".join(lines).rstrip("\n") + "\n")


@router.get("/api/setup/storage-safety")
def setup_storage_safety(store: ViewStore = Depends(get_store)) -> dict:
    state = store.storage_sync
    return (state if state is not None else storage_sync.StorageSync(store.data_root)).report()


@router.post("/api/setup/data-root")
def setup_data_root(
    request: Request,
    body: dict = Body(...),
) -> Any:
    """Switch the data root: persist to .env and hot-swap the running app.

    The target must be an existing absolute directory. Existing data is NOT
    moved — it stays in the old root; the dashboard simply starts reading
    and writing the new one. Integration blocks that embed the old root
    will show as stale on this page until refreshed.
    """
    raw = str(body.get("path") or "").strip()
    if not raw:
        raise HTTPException(status_code=422, detail="path is required")
    if _ENV_UNSAFE.search(raw):
        raise HTTPException(
            status_code=422,
            detail="path contains characters not allowed in .env",
        )
    p = _validated_dir(raw, label="path")
    sync = storage_sync.synced_folder(p)
    if sync and body.get("allow_sync") is not True:
        local = home_data_root()
        suggestion = str(local) if local.is_dir() and storage_sync.synced_folder(local) is None else None
        return JSONResponse(status_code=409, content={"detail": "The selected folder is synchronized.",
                                                     "sync": sync, "local": suggestion})
    # Slightly Parallel writes here from the first minute: say so now, not with a
    # crash later and a server left pointing at a folder it cannot use.
    try:
        probe = p / ".sp-write-test"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Slightly Parallel cannot write to {p} ({exc.strerror or exc}). Choose a folder you own, or change its permissions.",
        )

    before = request.app.state.settings.data_root
    try:
        request.app.state.swap_data_root(p)
    except OSError as exc:
        # Half a move is worse than none: go back to the folder that worked.
        request.app.state.swap_data_root(before)
        raise HTTPException(status_code=422, detail=f"Slightly Parallel could not open {p} as its data folder ({exc.strerror or exc}).")
    _upsert_env_line(ENV_PATH, "SP_DATA_ROOT", str(p), replaces="SCAN_DATA_ROOT")

    return {
        "data_root": str(p),
        "env_file": str(ENV_PATH),
        "restart_required": False,
    }


# ---------------------------------------------------------------------------
# Codex adapter — global (one notify hook serves every registered project)
# ---------------------------------------------------------------------------

_CODEX_SCRIPT = _REPO_ROOT.joinpath(*CODEX_NOTIFY_SCRIPT)
CODEX_CONFIG_PATH = codex_home() / "config.toml"
_DEFAULT_ANTIGRAVITY_SETTINGS_PATH = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
ANTIGRAVITY_SETTINGS_PATH = _DEFAULT_ANTIGRAVITY_SETTINGS_PATH

# ---------------------------------------------------------------------------
# The MCP server — how agents write
# ---------------------------------------------------------------------------

_MCP_PYTHON = _venv_python()


def mcp_server_entry(api_url: str) -> dict:
    """The one launch line every tool gets: this repo's interpreter, the
    translator module, the server it forwards to."""
    python = str(_MCP_PYTHON if _MCP_PYTHON.exists() else ("python3" if not _windows() else "python"))
    return {
        "command": python,
        "args": ["-m", "backend.mcp"],
        # PYTHONUTF8: the pipes are UTF-8 on every system. On Windows they
        # were the locale's code page, and a Cyrillic title ended the server.
        "env": {"SP_API": api_url, "PYTHONPATH": str(_REPO_ROOT / "backend"), "PYTHONUTF8": "1"},
    }


def _plan_mcp_file(
    path: Path, top: str, entry: dict, *, also=None,
) -> tuple[dict, tuple[Path, str] | None]:
    try:
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail=f"cannot read {path}: {exc}")
    new_text, action = _upsert_json_key(existing, top, MCP_SERVER, entry)
    if also:
        new_text, more = also(new_text)
        if more != "unchanged" and action == "unchanged":
            action = "updated"
    planned = (path, new_text) if action != "unchanged" else None
    return {"file": str(path), "action": action, "content": new_text}, planned


OPENCODE_WATCH_OFFER_MIN = 2


def _watch_receipt(folder: Path, data_root: Path) -> Path:
    return data_root / ".setup" / "opencode-watcher" / (statusline_key(folder) + ".json")


def _read_opencode_bytes(path: Path) -> bytes | None:
    if path.is_symlink():
        raise HTTPException(status_code=422, detail=f"cannot prepare {path}: symlink is not allowed")
    try:
        return read_with_windows_retry(path.read_bytes)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot prepare {path}: {exc}") from exc


def _read_watch_receipt(receipt: Path) -> dict[str, Any]:
    if receipt.is_symlink():
        raise ValueError(f"refusing symlink receipt {receipt}")
    owned = json.loads(receipt.read_text(encoding="utf-8"))
    if (
        not isinstance(owned, dict)
        or not isinstance(owned.get("added"), list)
        or not all(isinstance(item, str) for item in owned["added"])
    ):
        raise ValueError(f"invalid watcher receipt {receipt}")
    return owned


def _is_setup_only_opencode_mcp(obj: dict[str, Any]) -> bool:
    """True when opencode.json holds only Setup's own MCP server and folder permission."""
    if not obj or set(obj) - {"mcp", "permission"}:
        return False
    mcp_map = obj.get("mcp")
    if not isinstance(mcp_map, dict) or set(mcp_map) != {MCP_SERVER}:
        return False
    if "permission" in obj:
        perm = obj["permission"]
        if not isinstance(perm, dict) or set(perm) != {"external_directory"}:
            return False
        ext = perm["external_directory"]
        if not isinstance(ext, dict) or set(ext) != {_opencode_folder_pattern()}:
            return False
    return True


def _count_nested_worktrees(project_dir: Path) -> int:
    """Count real subdirectories directly inside `<project_dir>/.worktrees` without following symlinks."""
    wt_root = project_dir / ".worktrees"
    try:
        if wt_root.is_symlink() or not wt_root.is_dir():
            return 0
        count = 0
        with os.scandir(wt_root) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    count += 1
        return count
    except OSError:
        return 0


def _receipt_is_stale(owned: dict[str, Any], existing_obj: dict[str, Any], original_bytes: bytes | None) -> bool:
    if original_bytes is None:
        return True
    added = owned.get("added")
    if not isinstance(added, list) or not added:
        return True
    watcher = existing_obj.get("watcher")
    if not isinstance(watcher, dict):
        return True
    ignores = watcher.get("ignore")
    if not isinstance(ignores, list):
        return True
    return not all(item in ignores for item in added)


def _remove_watch_receipt(receipt: Path) -> None:
    receipt.unlink(missing_ok=True)
    _rmdir_if_empty(receipt.parent, receipt.parent.parent)


def _clear_stale_watch_receipt(folder: Path, data_root: Path) -> None:
    receipt = _watch_receipt(folder, data_root)
    if not receipt.exists() or receipt.is_symlink():
        return
    try:
        owned = _read_watch_receipt(receipt)
    except (OSError, ValueError, TypeError):
        return
    path = folder / "opencode.json"
    if path.is_symlink():
        return
    try:
        raw = read_with_windows_retry(path.read_bytes) if path.exists() else None
        existing_obj = json.loads(raw.decode("utf-8")) if (raw and raw.strip()) else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return
    if not isinstance(existing_obj, dict) or _receipt_is_stale(owned, existing_obj, raw):
        _remove_watch_receipt(receipt)


def _plan_opencode_config(
    folder: Path,
    data_root: Path,
    mcp: dict | None,
    *,
    add_watch_ignores: bool,
) -> tuple[dict, bytes | None, tuple[Path, dict] | None, list[str]]:
    path = folder / "opencode.json"
    receipt = _watch_receipt(folder, data_root)
    original_bytes = _read_opencode_bytes(path)
    missing: list[str] = []
    side: tuple[Path, dict] | None = None
    try:
        existing = original_bytes.decode("utf-8").replace("\r\n", "\n") if original_bytes is not None else ""
        existing_obj = json.loads(existing) if existing.strip() else {}
        if not isinstance(existing_obj, dict):
            raise ValueError("expected a JSON object")
        text = existing
        if mcp is not None:
            server = {"type": "local", "command": [mcp["command"], *mcp["args"]],
                      "environment": mcp["env"], "enabled": True}
            text, _ = _upsert_json_key(text, "mcp", MCP_SERVER, server)
            text, _ = _allow_opencode_folder(text)
        if add_watch_ignores:
            obj = json.loads(text) if text.strip() else {}
            if not isinstance(obj, dict) or not isinstance(watcher := obj.get("watcher", {}), dict):
                raise ValueError("expected a config object and a watcher object")
            ignores = watcher.get("ignore", [])
            if not isinstance(ignores, list) or not all(isinstance(item, str) for item in ignores):
                raise ValueError("watcher.ignore must be a list of strings")
            missing = [item for item in OPENCODE_WATCH_IGNORES if item not in ignores]
            if missing:
                owned = _read_watch_receipt(receipt) if receipt.exists() else None
                if owned is None or _receipt_is_stale(owned, existing_obj, original_bytes):
                    # Preserve user-owned patterns (even ones identical to our defaults)
                    # and any pre-existing file (including empty {}) across refresh and disconnect.
                    had_file = original_bytes is not None and not _is_setup_only_opencode_mcp(existing_obj)
                    owned = {
                        "added": [],
                        "had_file": had_file,
                        "had_watcher": "watcher" in existing_obj,
                        "had_ignore": (
                            isinstance(existing_obj.get("watcher"), dict)
                            and "ignore" in existing_obj["watcher"]
                        ),
                    }
                owned["added"] = list(dict.fromkeys([*owned["added"], *missing]))
                watcher["ignore"] = [*ignores, *missing]
                obj["watcher"] = watcher
                text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
                owned["written_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
                side = (receipt, owned)
        elif text != existing and receipt.exists() and not receipt.is_symlink():
            try:
                owned = _read_watch_receipt(receipt)
            except (OSError, ValueError, TypeError):
                owned = None
            if (
                owned is not None
                and not _receipt_is_stale(owned, existing_obj, original_bytes)
                and original_bytes is not None
                and isinstance(owned.get("written_sha256"), str)
                and hashlib.sha256(original_bytes).hexdigest() == owned["written_sha256"]
            ):
                owned = {**owned, "written_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
                side = (receipt, owned)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=f"cannot prepare {path}: {exc}") from exc
    action = "unchanged" if text == existing else ("updated" if original_bytes is not None else "created")
    return {"file": str(path), "action": action, "content": text}, original_bytes, side, missing


def _write_opencode_plan(
    path: Path,
    planned: dict,
    original_bytes: bytes | None,
    side: tuple[Path, dict] | None,
) -> None:
    if planned["action"] == "unchanged":
        return

    def _check_unchanged() -> None:
        current = _read_opencode_bytes(path)
        if current != original_bytes:
            raise HTTPException(
                status_code=409,
                detail=f"{path} changed while Setup was preparing the update",
            )

    try:
        write_in_place(path, planned["content"], before_replace=_check_unchanged)
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot write {path}: {exc}") from exc
    if side is not None:
        try:
            _write_side(side)
        except OSError as exc:
            raise HTTPException(status_code=422, detail=f"cannot write {side[0]}: {exc}") from exc


def _opencode_watch_offer(folder: Path, data_root: Path, mcp: dict | None) -> dict[str, Any] | None:
    """Read-only offer when the project has multiple nested worktrees and watcher.ignore lacks defaults."""
    nested = _count_nested_worktrees(folder)
    if nested < OPENCODE_WATCH_OFFER_MIN:
        return None
    try:
        planned, _, _, missing = _plan_opencode_config(
            folder, data_root, mcp, add_watch_ignores=True,
        )
    except HTTPException:
        return None
    if not missing:
        return None
    return {
        "worktrees": nested,
        "file": planned["file"],
        "action": planned["action"],
        "patterns": missing,
        "content": planned["content"],
    }


def _drop_opencode_ignores(text: str, receipt: Path, *, raw_sha: str = "") -> tuple[str, bool]:
    if not receipt.exists():
        return text, False
    try:
        owned = _read_watch_receipt(receipt)
    except (OSError, ValueError, TypeError):
        return text, True
    # Only unlink opencode.json when its bytes on disk still match what Setup
    # wrote (and Setup created it). Any external edit or legacy receipt keeps the file.
    written_sha = owned.get("written_sha256")
    exact_match = isinstance(written_sha, str) and bool(raw_sha) and raw_sha == written_sha
    keep_file = bool(owned.get("had_file", True)) if exact_match else True
    try:
        obj = json.loads(text) if text.strip() else {}
    except ValueError:
        return text, keep_file
    watcher = obj.get("watcher") if isinstance(obj, dict) else None
    if not isinstance(watcher, dict) or not isinstance(watcher.get("ignore"), list):
        return text, keep_file
    added = owned["added"]
    if not added or not all(item in watcher["ignore"] for item in added):
        # Receipt is stale (user deleted/replaced Setup's patterns): leave watcher untouched.
        return text, True
    changed = False
    for item in OPENCODE_WATCH_IGNORES:
        if item in added and item in watcher["ignore"]:
            watcher["ignore"].remove(item)
            changed = True
    if not watcher["ignore"] and not owned.get("had_ignore") and "ignore" in watcher:
        del watcher["ignore"]
        changed = True
    if not watcher and not owned.get("had_watcher") and "watcher" in obj:
        del obj["watcher"]
        changed = True
    if not changed:
        return text, keep_file
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n", keep_file


def _opencode_folder_pattern() -> str:
    """Slightly Parallel's folder as an OpenCode permission pattern. The
    contract (SLIGHTLY-PARALLEL.md) lives there, outside the project: OpenCode
    asks before reading outside the project, and `opencode run` says no
    without asking, so the agent never read the contract."""
    return _arg(_REPO_ROOT) + "/*"


def _allow_opencode_folder(text: str) -> tuple[str, str]:
    """``permission.external_directory`` in opencode.json allows our folder,
    keeping the user's own setting for every other folder (a word such as
    "ask" becomes the ``*`` rule; OpenCode applies the last matching rule)."""
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        return text, "unchanged"
    if not isinstance(data, dict):
        return text, "unchanged"
    perm: Any = data.get("permission")
    if isinstance(perm, str):
        perm = {"*": perm}
    elif not isinstance(perm, dict):
        perm = {}
    rule = perm.get("external_directory")
    if isinstance(rule, str):
        rule = {"*": rule}
    elif not isinstance(rule, dict):
        rule = {}
    pattern = _opencode_folder_pattern()
    if rule.get(pattern) == "allow" and list(rule)[-1] == pattern:
        return text, "unchanged"
    rule.pop(pattern, None)
    rule[pattern] = "allow"
    perm["external_directory"] = rule
    data["permission"] = perm
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n", "updated"


def _drop_opencode_folder(text: str) -> tuple[str, str]:
    """Take our folder's rule out of opencode.json again; the user's stay."""
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        return text, "unchanged"
    perm = data.get("permission") if isinstance(data, dict) else None
    rule = perm.get("external_directory") if isinstance(perm, dict) else None
    if not isinstance(rule, dict) or _opencode_folder_pattern() not in rule:
        return text, "unchanged"
    del rule[_opencode_folder_pattern()]
    if not rule:
        del perm["external_directory"]
    if not perm:
        del data["permission"]
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n", "updated"


def _toml_basic_string(value: str) -> str:
    # Keep Unicode intact because TOML rejects JSON's UTF-16 surrogate pairs.
    # TOML also requires escaping DEL, which the JSON encoder leaves literal.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def codex_mcp_block(api_url: str) -> str:
    e = mcp_server_entry(api_url)
    args = ", ".join(_toml_basic_string(a) for a in e["args"])
    # Every variable the other tools get (PYTHONUTF8 among them: without it a
    # non-Latin title ends the server on Windows), with this server's address.
    env = {**e["env"], "SP_API": api_url}
    pairs = ", ".join(f"{k} = {_toml_basic_string(v)}" for k, v in env.items())
    return (
        f"[mcp_servers.{MCP_SERVER}]\n"
        f"command = {_toml_basic_string(e['command'])}\n"
        f"args = [{args}]\n"
        f"env = {{ {pairs} }}\n"
    )


def _codex_data_root(request: Request) -> str:
    """This server's data folder as Setup writes it into the notify line,
    and as it is compared with the one a notify names: letter for letter.
    Read once an operation (Setup › data folder changes it without a restart)."""
    return str(request.app.state.settings.data_root)


def _codex_notify_line(data_root: Path | str) -> str:
    # One of the forms every reader compares with (integration_text.codex_notify_forms).
    forms = codex_notify_forms(str(_CODEX_SCRIPT), str(data_root))
    if not forms:
        raise HTTPException(
            status_code=422,
            detail=f"Setup cannot name its Codex script: {_CODEX_SCRIPT} is not a full path Setup would know again",
        )
    args = forms[-1] if _windows() and _venv_python().exists() else forms[0]
    return "notify = [" + ", ".join(_toml_basic_string(arg) for arg in args) + "]"


def _read_codex_config() -> tuple[bytes | None, str]:
    path = CODEX_CONFIG_PATH
    try:
        raw = read_with_windows_retry(path.read_bytes)
    except FileNotFoundError as exc:
        if path.is_symlink():
            raise HTTPException(status_code=422, detail=f"cannot read {path}: {exc}") from exc
        return None, ""
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot read {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
        tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise HTTPException(status_code=422, detail=f"cannot read {path} as TOML: {exc}") from exc
    return raw, text   # as it stands: an edit keeps every line's own ending


def _write_codex_config(original: bytes | None, text: str) -> None:
    def still_current() -> None:
        current, _ = _read_codex_config()
        if current != original:
            raise HTTPException(status_code=409, detail=f"{CODEX_CONFIG_PATH} changed while Setup was preparing the update")

    try:
        write_in_place(CODEX_CONFIG_PATH, text.encode("utf-8"), before_replace=still_current)
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot write {CODEX_CONFIG_PATH}: {exc}") from exc


def _top_notify(text: str) -> object:
    """The top-level ``notify`` Codex reads from this text (None when absent or invalid)."""
    try:
        return tomllib.loads(text).get("notify") if text.strip() else None
    except tomllib.TOMLDecodeError:
        return None


def _notify_in_words(value: object) -> str:
    """What a notify Setup did not write is, without repeating its arguments
    (they are the operator's, and may hold a secret)."""
    if isinstance(value, list) and value and isinstance(value[0], str):
        more = len(value) - 1
        return f"it runs {json.dumps(value[0], ensure_ascii=False)} with {more} more word{'' if more == 1 else 's'}"
    if isinstance(value, str):
        return "one string, not a list of words"
    return "an empty list" if value == [] else "not a list of words"


def _setup_wrote_top_notify(text: str, data_root: str) -> bool:
    """Is Codex's top-level notify a statement this server's Setup wrote —
    its value and the way it is written (a bare key), so that remove takes
    it out? One answer for the status, the install and the removal."""
    return any(is_top and is_ours for _, _, is_top, is_ours in codex_notify_spans(text, data_root))


def codex_status(data_root: str) -> dict:
    """installed | foreign | absent | unreadable — the status of config.toml
    for the server whose data folder is ``data_root``. ``other_data_folder``
    marks a foreign notify that is in Setup's form for another data folder;
    ``mcp_table_kept`` a table of our MCP server that Setup leaves alone."""
    try:
        _, text = _read_codex_config()
    except HTTPException as exc:
        return {"state": "unreadable", "config": str(CODEX_CONFIG_PATH), "error": exc.detail}
    top = _top_notify(text)
    # Setup's MCP table in a shape Setup leaves alone: the card says so.
    kept = {"mcp_table_kept": True} if codex_mcp_left_alone(text) else {}
    if top is not None:
        if _setup_wrote_top_notify(text, data_root):
            return {"state": "installed", "config": str(CODEX_CONFIG_PATH), **kept}
        other = {"other_data_folder": True} if is_codex_notify_form(top) and not _is_our_codex_notify(top, data_root) else {}
        return {"state": "foreign", "config": str(CODEX_CONFIG_PATH), **other, **kept}
    if has_our_codex_notify(text, data_root):
        return {"state": "installed", "config": str(CODEX_CONFIG_PATH), **kept}
    return {"state": "absent", "config": str(CODEX_CONFIG_PATH), **kept}


def _read_antigravity_settings() -> tuple[bytes | None, dict]:
    path = ANTIGRAVITY_SETTINGS_PATH
    if path.is_symlink() or path.parent.is_symlink():
        raise HTTPException(status_code=422, detail=f"{path} must be a local file")
    try:
        raw = read_with_windows_retry(path.read_bytes)
    except FileNotFoundError:
        return None, {}
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot read {path}: {exc}") from exc
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"cannot read {path} as JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=422, detail=f"{path} must contain a JSON object")
    return raw, parsed


def _write_antigravity_settings(original: bytes | None, text: str) -> None:
    if os.environ.get("SP_SANDBOX") == "1" and ANTIGRAVITY_SETTINGS_PATH == _DEFAULT_ANTIGRAVITY_SETTINGS_PATH:
        raise HTTPException(status_code=409, detail=SANDBOX_REFUSAL)

    def still_current() -> None:
        current, _ = _read_antigravity_settings()
        if current != original:
            raise HTTPException(status_code=409, detail=f"{ANTIGRAVITY_SETTINGS_PATH} changed while Setup was preparing the update")

    try:
        ANTIGRAVITY_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        write_in_place(ANTIGRAVITY_SETTINGS_PATH, text, before_replace=still_current)
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"cannot write {ANTIGRAVITY_SETTINGS_PATH}: {exc}") from exc


def antigravity_survey_status() -> dict:
    """off | on | absent | unreadable — whether showFeedbackSurvey is disabled."""
    try:
        raw, data = _read_antigravity_settings()
    except HTTPException as exc:
        return {"state": "unreadable", "config": str(ANTIGRAVITY_SETTINGS_PATH), "error": exc.detail}
    if raw is None:
        return {"state": "absent", "config": str(ANTIGRAVITY_SETTINGS_PATH)}
    return {
        "state": "off" if data.get("showFeedbackSurvey") is False else "on",
        "config": str(ANTIGRAVITY_SETTINGS_PATH),
    }


@router.post("/api/setup/codex")
def setup_codex(
    request: Request,
    body: dict = Body(...),
) -> dict:
    """Install or remove the global Codex notify hook.

    Codex's ``notify`` lives in ``~/.codex/config.toml`` and is global by
    design — one entry serves every registered project (the adapter
    resolves the project from the event's working directory). A notify
    Setup did not write is never changed or removed: install answers 409
    before any write when Codex's top-level ``notify`` is one, and remove
    takes out only Setup's own.
    """
    with _FOLDER_LOCK:
        return _setup_codex(request, body)


def _codex_install_candidates(text: str, line: str, ours: list[tuple[int, int, bool]]) -> list[str]:
    """Top-level placement candidates for ``notify``, best first."""
    candidates: list[str] = []
    nl = toml_newline(text)
    if ours:
        if len(ours) == 1 and ours[0][2]:
            s, e, _ = ours[0]
            candidates.append(text[:s] + line + text[e:])
        spans = [(s, e) for s, e, _ in ours]
        stripped = strip_toml_spans(text, spans)
        candidates.extend([
            _insert_top_level(cut_toml_statements(text, spans), line),
            _insert_top_level(stripped, line),
            line + nl + stripped,
            (line + nl * 2 + stripped) if stripped.strip() else line + nl,
        ])
    else:
        candidates.extend([
            _insert_top_level(text, line),
            (line + nl * 2 + text) if text.strip() else line + nl,
        ])
    return candidates


def _setup_codex(request: Request, body: dict) -> dict:
    action = str(body.get("action") or "install")
    dry_run = bool(body.get("dry_run", False))
    root = _codex_data_root(request)   # once: the same folder for every check below
    line = _codex_notify_line(root)
    original, text = _read_codex_config()

    def stays_ours(new: str, block: str = "") -> bool:
        return codex_edit_stays_ours(text, new, block, data_root=root)

    spans = codex_notify_spans(text, root)
    ours = [(s, e, is_top) for s, e, is_top, is_ours in spans if is_ours]
    block = ""  # our MCP block, which only install writes
    if action == "install":
        top = _top_notify(text)
        if top is not None and not _setup_wrote_top_notify(text, root):
            if _is_our_codex_notify(top, root):
                what = (
                    f"{CODEX_CONFIG_PATH} already has a notify with the words Setup writes, but not written as "
                    "Setup writes it (its key is in quotes), so Setup does not take it for its own and does not "
                    "change or remove it; nothing was written. Write the key bare, or delete the line by hand "
                    "and install again. The line: "
                )
            elif is_codex_notify_form(top):
                what = (
                    f"{CODEX_CONFIG_PATH} already has a notify in the form Setup writes, and it "
                    f"points to another data folder, not this server's ({root}). Setup does not "
                    "change or remove it, and nothing was written. Codex runs one notify command: "
                    "if that folder is no longer in use, replace the line by hand with the one "
                    "below; if it is, leave it and use the Codex hooks box in the integration "
                    "form instead. The line: "
                )
            else:
                what = (
                    f"{CODEX_CONFIG_PATH} already has a notify that Setup did not write "
                    f"({_notify_in_words(top)}). Setup does not change or remove it, and "
                    "nothing was written. Codex runs one notify command: to capture Codex "
                    "here, replace it by hand with the line below; to keep yours, use the "
                    "Codex hooks box in the integration form instead. The line: "
                )
            raise HTTPException(status_code=409, detail=what + line)
        wanted = tomllib.loads(line)["notify"]
        candidates = _codex_install_candidates(text, line, ours)
        picked = next((c for c in candidates if _top_notify(c) == wanted and stays_ours(c)), None)
        if picked is None:
            raise HTTPException(
                status_code=422,
                detail=f"cannot place Setup's edit in {CODEX_CONFIG_PATH}: it would change settings that are not Setup's — edit the file by hand",
            )
        new_text = picked
        file_action = "created" if not text.strip() else ("unchanged" if new_text == text else "updated")
        # The MCP server rides in the same file: Codex lists its servers
        # globally, so one block serves every project.
        block = codex_mcp_block(_api_url(request))
        new_text, mcp_action = _upsert_codex_mcp(new_text, block)
        if mcp_action not in ("unchanged", "kept") and file_action == "unchanged":
            file_action = mcp_action
    elif action == "remove":
        if not ours:
            new_text, file_action = text, "unchanged"
        else:
            spans = [(s, e) for s, e, _ in ours]
            # Only the blank lines next to Setup's own line go with it: the
            # rest of the file's spacing is the operator's.
            new_text = cut_toml_statements(text, spans)
            if not stays_ours(new_text):
                new_text = strip_toml_spans(text, spans)
            # The MCP server install wrote goes with the hook — unless cutting
            # would alter user settings (e.g. a sub-table left behind).
            without_mcp = remove_codex_mcp(new_text)
            if stays_ours(without_mcp):
                new_text = without_mcp
            file_action = "unchanged" if new_text == text else "updated"
    else:
        raise HTTPException(status_code=422, detail="action must be install or remove")

    misplaced = (
        (action == "install" and _top_notify(new_text) != tomllib.loads(line)["notify"])
        or (action == "remove" and has_our_codex_notify(new_text, root))
    )
    refusal = "" if file_action == "unchanged" else codex_edit_refusal(text, new_text, block, data_root=root)
    if misplaced or refusal or (file_action != "unchanged" and not stays_ours(new_text, block)):
        why = refusal or "it would change settings that are not Setup's"
        raise HTTPException(
            status_code=422,
            detail=f"cannot place Setup's edit in {CODEX_CONFIG_PATH}: {why} — nothing was written; edit the file by hand",
        )
    if not dry_run and file_action != "unchanged":
        _write_codex_config(original, new_text)

    answer = {
        "action": action,
        "file": str(CODEX_CONFIG_PATH),
        "file_action": file_action,
        "line": line,
        "status": codex_status(root) if not dry_run else {"state": "preview"},
    }
    if codex_mcp_left_alone(new_text):
        answer["notice"] = CODEX_MCP_KEPT_NOTICE
    return answer
