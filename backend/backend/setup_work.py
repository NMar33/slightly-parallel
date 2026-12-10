"""Recognition of untracked Setup artifacts in Git work reports."""

from __future__ import annotations

import json
import re
import shlex
from functools import lru_cache
from pathlib import Path, PurePosixPath
from string import Template

# These names are the files Setup installs in a project. A name alone is
# insufficient: users can write their own instructions and tool settings.
_MCP_FILES = {(".mcp.json",): "mcpServers", (".cursor", "mcp.json"): "mcpServers",
              (".agents", "mcp_config.json"): "mcpServers",
              ("opencode.json",): "mcp"}
_HOOK_FILES = {(".claude", "settings.local.json"): "claude-code-capture.py",
               (".codex", "hooks.json"): "claude-code-capture.py",
               (".cursor", "hooks.json"): "cursor-capture.py", (".agents", "hooks.json"): "antigravity_capture.py"}
_PLUGIN = (".opencode", "plugin", "slightly-parallel.js")
BRIDGE_LINE = "@AGENTS.md"
BRIDGE_CREATED_MARK = "<!-- slightly-parallel: Setup created this CLAUDE.md and added the next line -->"
# The literal directory lets OpenCode prune the root before adding watches.
OPENCODE_WATCH_IGNORES = (".worktrees", ".worktrees/**", "**/node_modules/**", "**/.venv/**", "**/dist/**")
_MAX_SETUP_BYTES = 128 * 1024
_REPO_ROOT = Path(__file__).resolve().parents[2]


def is_setup_artifact(root: Path, relative: str) -> bool:
    """Recognize Setup content at its configured filename inside a Git tree."""
    path = PurePosixPath(relative)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        return False
    name = path.name
    suffix = (path.parent.name, name)
    mcp_key = _MCP_FILES.get(suffix) or _MCP_FILES.get((name,))
    hook = _HOOK_FILES.get(suffix)
    plugin = path.parts[-3:] == _PLUGIN
    if not (name in ("AGENTS.md", "CLAUDE.md") or mcp_key or hook or plugin):
        return False
    try:
        full = root.joinpath(*path.parts)
        if full.is_symlink():
            return False
        full.resolve().relative_to(root.resolve())
        if not full.is_file() or full.stat().st_size > _MAX_SETUP_BYTES:
            return False
        with full.open("rb") as stream:
            data = stream.read(_MAX_SETUP_BYTES + 1)
        if len(data) > _MAX_SETUP_BYTES:
            return False
        content = data.decode("utf-8-sig").replace("\r\n", "\n").strip()
    except (OSError, ValueError, RuntimeError):
        return False
    if name == "AGENTS.md":
        return _installed_agents(content)
    if name == "CLAUDE.md":
        return content in (BRIDGE_LINE, f"{BRIDGE_CREATED_MARK}\n{BRIDGE_LINE}")
    if plugin:
        return _installed_plugin(content)
    try:
        obj = json.loads(content)
    except ValueError:
        return False
    if not isinstance(obj, dict):
        return False
    if mcp_key:
        if mcp_key == "mcp" and obj.get("watcher") == {"ignore": list(OPENCODE_WATCH_IGNORES)}:
            obj.pop("watcher")
            if not obj:
                return is_setup_artifact(root, (path.parent.joinpath(*_PLUGIN)).as_posix())
        return _mcp_settings(obj, mcp_key, root if suffix == (".agents", "mcp_config.json") else None)
    return bool(hook and _hook_settings(obj, hook, suffix[0]))


# Setup fills these fields on a single line. Use the actual editable
# template so prose between the markers can't be mistaken for Setup output.
_AGENTS_FIELDS = {
    "project_code": r"[^\r\n`]+",
    "contract": r"[^\r\n`]+",
    "api_url": r"[^\r\n ]+",
    "data_root": r"[^\r\n`]+",
    "project_dir": r"[^\r\n`]+",
    "notes_line": r"(?:\n- Project notes: [^\r\n]+)?",
}


def _installed_agents(content: str) -> bool:
    begin, end = "<!-- slightly-parallel:begin -->\n", "\n<!-- slightly-parallel:end -->"
    if not content.startswith(begin) or not content.endswith(end):
        return False
    try:
        template = (_REPO_ROOT / "templates" / "agents-block.md").read_text(encoding="utf-8").strip("\n")
    except (OSError, ValueError):
        return False
    parts = []
    pos = 0
    for field in Template.pattern.finditer(template):
        parts.append(re.escape(template[pos:field.start()]))
        name = field["named"] or field["braced"]
        parts.append(_AGENTS_FIELDS.get(name, re.escape("$" if field["escaped"] else field[0])))
        pos = field.end()
    parts.append(re.escape(template[pos:]))
    return re.fullmatch("".join(parts), content[len(begin):-len(end)]) is not None


def _mcp_settings(obj: dict, key: str, workspace: Path | None = None) -> bool:
    open_code = key == "mcp"
    servers = obj.get(key)
    if not isinstance(servers, dict) or set(servers) != {"slightly-parallel"}:
        return False
    server = servers["slightly-parallel"]
    keys = {"type", "command", "environment", "enabled"} if open_code else {"command", "args", "env"}
    if workspace is not None:
        keys.add("cwd")
        if not isinstance(server, dict) or server.get("cwd") != str(workspace):
            return False
    if not isinstance(server, dict) or server.keys() != keys:
        return False
    env = server.get("environment" if open_code else "env")
    if workspace is not None and isinstance(env, dict) and env.get("SP_MCP_TOOL") == "antigravity":
        env = {k: v for k, v in env.items() if k != "SP_MCP_TOOL"}
    if not isinstance(env, dict) or env.keys() != {"SP_API", "PYTHONPATH", "PYTHONUTF8"}:
        return False
    path = str(env.get("PYTHONPATH", "")).replace("\\", "/")
    if not path.endswith("/backend") or env.get("PYTHONUTF8") != "1":
        return False
    command = server.get("command")
    if not open_code:
        return obj.keys() == {key} and _python([command]) and server.get("args") == ["-m", "backend.mcp"]
    return (
        obj.keys() == {key, "permission"}
        and server.get("type") == "local" and server.get("enabled") is True
        and isinstance(command, list) and _python(command[:-2]) and command[-2:] == ["-m", "backend.mcp"]
        and obj.get("permission") == {"external_directory": {path.removesuffix("/backend") + "/*": "allow"}}
    )


def _python(words: list) -> bool:
    if words in (["python3"], ["python"], ["py", "-3"]):
        return True
    return (len(words) == 1 and isinstance(words[0], str)
            and words[0].replace("\\", "/").endswith(("/backend/.venv/bin/python", "/backend/.venv/Scripts/python.exe")))


def _script_args(command: object, script: str) -> list[str]:
    if not isinstance(command, str):
        return []
    text = command.removeprefix("& ").removesuffix(" || exit 0").removesuffix("; exit 0")
    try:
        words = shlex.split(text)
    except ValueError:
        return []
    for i, word in enumerate(words[:3]):
        if word.replace("\\", "/").endswith("/scripts/hooks/" + script) and _python(words[:i]):
            return words[i + 1:]
    return []


def _hook_entry(entry: object, script: str, tool: str, event: str) -> bool:
    if not isinstance(entry, dict):
        return False
    if tool == ".agents":
        args = _script_args(entry.get("command"), script)
        return entry.keys() == {"command", "type"} and entry["type"] == "command" and len(args) == 4 and args[::2] == ["--data-root", "--project"]
    if tool == ".cursor":
        args = _script_args(entry.get("command"), script)
        return entry.keys() == {"command"} and len(args) == 4 and args[::2] == ["--data-root", "--project"]
    matching = event == "SessionStart"
    if entry.keys() != ({"hooks", "matcher"} if matching else {"hooks"}):
        return False
    if matching and entry["matcher"] not in ({"compact|resume", "startup|compact|resume"} if tool == ".codex" else {"compact|resume"}):
        return False
    handlers = entry["hooks"]
    if not isinstance(handlers, list) or len(handlers) != 1:
        return False
    command = handlers[0]
    if not isinstance(command, dict) or command.keys() != {"type", "command"} or command["type"] != "command":
        return False
    args = _script_args(command["command"], script)
    flags = ["--project", "--data-root", "--tool"] if tool == ".codex" else ["--project", "--data-root"]
    return len(args) == 2 * len(flags) and args[::2] == flags and (tool != ".codex" or args[-1] == "codex")


def _hook_settings(obj: dict, script: str, tool: str) -> bool:
    events = {"UserPromptSubmit", "Stop", "SessionStart"}
    keys = {"hooks"}
    if tool == ".cursor":
        events = {"beforeSubmitPrompt", "afterAgentResponse", "stop"}
        keys.add("version")
        if obj.get("version") != 1:
            return False
    if tool == ".claude":
        events.update(("SessionEnd", "StopFailure"))
        if "statusLine" in obj:
            keys.add("statusLine")
            status = obj["statusLine"]
            if not isinstance(status, dict) or status.keys() != {"type", "command"} or status["type"] != "command":
                return False
            args = _script_args(status["command"], "statusline.py")
            if len(args) != 4 or args[::2] != ["--data-root", "--then-key"]:
                return False
    if tool == ".agents":
        events, keys = {"SessionStart", "PreInvocation", "Stop"}, {"slightly-parallel"}
    hooks = obj.get("slightly-parallel" if tool == ".agents" else "hooks")
    if obj.keys() != keys or not isinstance(hooks, dict) or not hooks or hooks.keys() - events:
        return False
    return all(isinstance(entries, list) and len(entries) == 1 and _hook_entry(entries[0], script, tool, event)
               for event, entries in hooks.items())


_PLUGIN_CONFIG = "const SP = {\n"
_PLUGIN_COMMENT = "  // Written by the Slightly Parallel Setup page — re-integrate to refresh."


@lru_cache(maxsize=1)
def _plugin_surroundings() -> tuple[str, str] | None:
    try:
        template = (_REPO_ROOT / "scripts" / "hooks" /
                    "slightly-parallel-opencode.js").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    before, marker, rest = template.partition(_PLUGIN_CONFIG)
    _, end, after = rest.partition("\n}\n")
    return (before + marker, after) if marker and end else None


def _installed_plugin(content: str) -> bool:
    template = _plugin_surroundings()
    if template is None:
        return False
    before, after = template
    if not content.startswith(before):
        return False
    config, end, tail = content[len(before):].partition("\n}\n")
    if not end or tail != after:
        return False
    lines = config.splitlines()
    if len(lines) != 5 or lines[0] != _PLUGIN_COMMENT:
        return False
    values = []
    for name, line in zip(("python", "captureCli", "project", "dataRoot"), lines[1:], strict=True):
        prefix = f"  {name}: "
        if not line.startswith(prefix) or not line.endswith(","):
            return False
        try:
            values.append(json.loads(line[len(prefix):-1]))
        except ValueError:
            return False
    python, script, project, root = values
    return (isinstance(python, list) and _python(python) and isinstance(script, str)
            and script.replace("\\", "/").endswith("/scripts/hooks/capture-cli.py")
            and isinstance(project, str) and isinstance(root, str))
