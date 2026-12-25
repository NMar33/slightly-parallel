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
BRIDGE_FILE = "CLAUDE.md"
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
    if not (name in ("AGENTS.md", BRIDGE_FILE) or mcp_key or hook or plugin):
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
    if name == BRIDGE_FILE:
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


#: What a command line in a tool's hooks is to this server's Setup.
OWN, ELSEWHERE, EDITED, OTHER = "own", "elsewhere", "edited", "other"
#: A project code, as Setup accepts one (routers/setup.py checks with this).
PROJECT_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
#: Per tool whose hooks file Setup writes: the capture script its line runs,
#: what stands after the flags, and whether --project comes before --data-root.
HOOK_LINE: dict[str, tuple[str, str, bool]] = {
    "claude": ("claude-code-capture.py", "", True),
    "codex": ("claude-code-capture.py", " --tool codex", True),
    "cursor": ("cursor-capture.py", "", False),
    "antigravity": ("antigravity_capture.py", "", False),
}
_EXIT = " || exit 0"


class EditedHook(ValueError):
    """A hooks file holds a line that runs our script and is not Setup's:
    the operator changed it by hand. Setup neither replaces it nor adds its
    own beside it (the script would run twice a turn)."""

    def __init__(self, label: str, command: str) -> None:
        self.label, self.command = label, command
        super().__init__(
            f"{label} has a hook that runs Slightly Parallel's capture script and is not the line Setup "
            f"writes: it was changed by hand, and Setup does not touch it. Nothing was written. Either put "
            f"the line back as Setup wrote it, or delete it and connect again. The line: {command}"
        )


def _double_quoted(word: str) -> str:
    return f'"{word}"'


def _sh_quoted(word: str) -> str:
    """As Setup quotes a path for sh since 11 Nov 2026: in double quotes
    unless sh would read something in it, then in single quotes."""
    return shlex.quote(word) if set('$`\\"!') & set(word) else f'"{word}"'


def _powershell_quoted(word: str) -> str:
    return '"' + re.sub(r"([`$“”„])", r"`\1", word) + '"'


def hook_line(tool: str, python: str, script: str, project: str, data_root: str, tail: str = _EXIT) -> str:
    """One hook line as Setup writes it: the interpreter, the script, the
    flags in the tool's order, the tail. ``script`` and ``data_root`` come
    quoted. The writer (routers/setup.py) and the reader below build every
    line through here, so they cannot drift apart."""
    _, tool_flag, project_first = HOOK_LINE[tool]
    flags = (f"--project {project} --data-root {data_root}" if project_first
             else f"--data-root {data_root} --project {project}")
    body = f"{python} {script} {flags}{tool_flag}"
    return f"& {body}; exit 0" if tail == "powershell" else body + tail


def _checkout_of(script_path: str, script: str) -> tuple[bool, str] | None:
    """(written the Windows way, the checkout's folder) for the full path
    of ``script`` in a checkout's ``scripts/hooks``, as a Setup writes it:
    one notation, resolved (no "..", no "." step, no doubled separator).
    None for any other path."""
    # A drive, or a share: \\\\host\\share as the system writes it, //host/share as Setup
    # has written a Windows path since 17 Oct. A POSIX path starts with one slash.
    windows = re.match(r"[A-Za-z]:[\\/]|\\\\[^\\]|//[^/]", script_path) is not None
    if not windows and not script_path.startswith("/"):
        return None
    separator = "\\" if "\\" in script_path and windows else "/"
    if windows and "\\" in script_path and "/" in script_path:
        return None
    tail = separator + separator.join(("scripts", "hooks", script))
    steps = script_path.split(separator)
    share = script_path.startswith(("\\\\", "//"))
    if not script_path.endswith(tail) or ".." in steps or "." in steps or "" in steps[2 if share else 1:]:
        return None
    return windows, script_path[:-len(tail)]


def setup_hook_lines(tool: str, script_path: str, project: str, data_root: str) -> set[str]:
    """Every line a Setup has written into ``tool``'s hooks file for the
    checkout whose capture script is at ``script_path``, this project code
    and this data folder — version by version since 14 Aug 2026 (the
    history of ``hook_command`` and ``_cursor_hook_command``), nothing
    else. A line in a hooks file is Setup's only if it is one of these,
    letter for letter."""
    script, _, _ = HOOK_LINE[tool]
    found = _checkout_of(script_path, script)
    if found is None or not data_root or not PROJECT_CODE_RE.fullmatch(project):
        return set()
    windows, checkout = found
    capture = tool in ("claude", "codex")
    lines: set[str] = set()

    def add(python: str, quote, tail: str, path: str = script_path, root: str = data_root) -> None:
        lines.add(hook_line(tool, python, quote(path), project, quote(root), tail))

    if not windows:
        # python3, always. Double quotes until 11 Nov; then sh's own where it would read something.
        if capture:
            add("python3", _double_quoted, "")          # 14 Aug – 12 Oct: no tail
        if tool != "antigravity":
            add("python3", _double_quoted, _EXIT)       # 12 Oct (Cursor: 19 Oct) – 11 Nov
        add("python3", _sh_quoted, _EXIT)               # since 11 Nov
        return lines
    back = "\\" in script_path
    own = checkout + ("\\" if back else "/") + ("\\" if back else "/").join(("backend", ".venv", "Scripts", "python.exe"))
    if back:
        # Until 17 Oct paths went in as the system writes them, the data folder too.
        if capture:
            add("python3", _double_quoted, "")                          # before 25 Sep
            for python in (_double_quoted(own), "py -3"):
                add(python, _double_quoted, "")                         # 25 Sep – 12 Oct
                add(python, _double_quoted, _EXIT)                      # 12 – 17 Oct
        return lines
    # Since 17 Oct: forward slashes in every path of the line, the data folder too.
    root = data_root.replace("\\", "/")
    if tool != "antigravity":
        for python in (_double_quoted(own), "py -3"):
            add(python, _double_quoted, _EXIT, root=root)               # sh form
    if tool == "codex":
        for python in (_double_quoted(own), "py -3"):
            add(python, _double_quoted, "powershell", root=root)        # Codex runs hooks in PowerShell
    if not capture:
        for python in (_powershell_quoted(own), "py -3"):
            add(python, _powershell_quoted, "powershell", root=root)    # Cursor since 8 Dec, Antigravity
    return lines


def _hook_line_fields(command: object, tool: str) -> list[tuple[str, str, str]]:
    """What a line that may be Setup's names — (script path, project code,
    data folder), the folder "" when it cannot be read — only to rebuild
    Setup's lines with. Read two ways, since a line of an earlier Setup is
    not always one a shell can split (a Windows data folder at a drive's
    root closed its own quote): by words, and by the quoted path alone.
    Being found here decides nothing: only equality with a rebuilt line does."""
    if not isinstance(command, str):
        return []
    script, _, project_first = HOOK_LINE[tool]
    powershell = command.startswith("& ") and command.endswith("; exit 0")
    found: list[tuple[str, str, str]] = []

    def plain(word: str) -> str:   # a path's ` $ and curly quotes carry a backtick in PowerShell
        return re.sub(r"`([`$“”„])", r"\1", word) if powershell else word

    try:
        words = shlex.split(command[2:-len("; exit 0")] if powershell else command.removesuffix(_EXIT))
    except ValueError:
        words = []
    at = next((i for i, word in enumerate(words[:3]) if word.replace("\\", "/").endswith("/scripts/hooks/" + script)), None)
    first, second = ("--project", "--data-root") if project_first else ("--data-root", "--project")
    if at is not None and len(words) >= at + 5 and (words[at + 1], words[at + 3]) == (first, second):
        values = {first: plain(words[at + 2]), second: plain(words[at + 4])}
        found.append((plain(words[at]), values["--project"], values["--data-root"]))
    quoted = re.search(r"""(["'])([^"']*[/\\]scripts[/\\]hooks[/\\]""" + re.escape(script) + r""")\1""", command)
    project = re.search(r"--project (\S+)", command)
    if quoted and project:
        found.append((plain(quoted.group(2)), project.group(1), ""))
    return found


def hook_line_kind(command: object, tool: str, data_root: str) -> str:
    """The one test for "a hook line this server's Setup wrote", for every
    reader: the merge, the removal and the Setup page.

    The line is read only for its script path, project code and data
    folder; with those, every line a Setup has written is built
    (``setup_hook_lines``) and this one must be among them, letter for
    letter — nothing is judged by its parts. OWN: one of the lines built
    for ``data_root``, this server's data folder (forward slashes in it
    only where Setup's Windows line writes them). ELSEWHERE: one of the
    lines built for the folder the line itself names — a second
    installation's, or this one's from before its data folder was changed;
    the line cannot tell which. EDITED: anything else that names the
    tool's script in a checkout. OTHER: another program's line, also when
    it only mentions the script's name. Setup replaces and removes OWN
    lines only."""
    fields = _hook_line_fields(command, tool)
    if data_root and any(command in setup_hook_lines(tool, path, project, data_root) for path, project, _ in fields):
        return OWN
    if any(named and command in setup_hook_lines(tool, path, project, named) for path, project, named in fields):
        return ELSEWHERE
    found = isinstance(command, str) and re.search(
        r"[/\\]scripts[/\\]hooks[/\\]" + re.escape(HOOK_LINE[tool][0]) + r"(?![\w.-])", command)
    return EDITED if found else OTHER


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
    for name, line in zip(("python", "captureCli", "project", "dataRoot"), lines[1:]):      # four each; the hook's Python may not know strict=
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
