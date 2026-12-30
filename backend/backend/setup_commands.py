"""Build the hook lines, OpenCode plugin and MCP settings used by Setup and Spawn."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .setup_work import HOOK_LINE, _powershell_quoted, hook_line

_REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# OpenCode plugin — automatic verbatim capture
# ---------------------------------------------------------------------------

_OPENCODE_TEMPLATE = _REPO_ROOT / "scripts" / "hooks" / "slightly-parallel-opencode.js"
_CAPTURE_CLI = _REPO_ROOT / "scripts" / "hooks" / "capture-cli.py"


def compose_opencode_plugin(project_code: str, data_root: Path) -> str:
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
    return f'"{hook_path(venv)}"' if venv.exists() else "py -3"


def hook_path(path: Path) -> str:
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
    text = hook_path(path)
    if not _windows() and _SH_SPECIAL & set(text):
        import shlex
        return shlex.quote(text)
    return f'"{text}"'


def hook_command(project_code: str, data_root: Path, tool: str = "claude-code") -> str:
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


_CURSOR_SCRIPT = _REPO_ROOT / "scripts" / "hooks" / HOOK_LINE["cursor"][0]


def cursor_hook_command(project_code: str, data_root: Path, *, script: Path | None = None) -> str:
    """The Cursor / Antigravity hook line: its own adapter, which answers the
    JSON the tool reads on stdout. The same ``|| exit 0`` tail as the other
    hooks: a moved repository must never block a prompt."""
    target = _CURSOR_SCRIPT if script is None else script
    name = "antigravity" if target.name == HOOK_LINE["antigravity"][0] else "cursor"
    if _windows():
        # The desktop client pipes JSON to this command in PowerShell.
        python = _venv_python()
        interpreter = _powershell_quoted(hook_path(python)) if python.exists() else "py -3"
        return hook_line(
            name,
            interpreter,
            _powershell_quoted(hook_path(target)),
            project_code,
            _powershell_quoted(hook_path(data_root)),
            "powershell",
        )
    return hook_line(name, _hook_python(), _q(target), project_code, _q(data_root))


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


def opencode_mcp_entry(entry: dict) -> dict:
    """The same launch line in OpenCode's own words."""
    return {"type": "local", "command": [entry["command"], *entry["args"]], "environment": entry["env"], "enabled": True}


def toml_basic_string(value: str) -> str:
    # Keep Unicode intact because TOML rejects JSON's UTF-16 surrogate pairs.
    # TOML also requires escaping DEL, which the JSON encoder leaves literal.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")
