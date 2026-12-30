"""Use the registered project's Setup configuration for an external Spawn."""
import json
import os
from pathlib import Path

from .. import contract_parts, file_safety, hookshared, setup_commands, setup_work, termlib
from ..integration_text import MCP_SERVER
from . import reasons

# Existing folders must be distinct from the project (existing_folder.inspect_path).
# Worktrees and new directories do not exist yet at preflight.
EXTERNAL_SETUP = {
    "claude-code": "mcp-config-and-settings",
    "opencode": "config-env",
    "codex": "hooks",
    "antigravity": "project-files",
}


def external_problem(cli: str) -> str:
    setup = EXTERNAL_SETUP.get(cli)
    if setup == "config-env" and "OPENCODE_CONFIG" in os.environ:
        return reasons.text("opencode_config_already_set")
    return ""


def external_project(root: Path, project: str, directory: Path) -> Path | None:
    source = termlib.registered_project_dirs(root).get(project)
    if not source or not source.is_absolute():
        return None
    try:
        source = source.resolve(strict=True)
        return None if source == directory.resolve(strict=True) else source
    except (OSError, RuntimeError):
        return None


def contract_hint(root: Path, project: str, directory: Path, cli: str) -> str:
    source = external_project(root, project, directory)
    if source is None:
        return ""
    names = [setup_work.BRIDGE_LINE.removeprefix("@"), contract_parts.CONTRACT_FILE]
    if EXTERNAL_SETUP.get(cli) == "mcp-config-and-settings":
        names.append(setup_work.BRIDGE_FILE)
    missing = []
    for name in names:
        original, local = source / name, directory / name
        try:
            if not original.is_symlink() and original.is_file() and not local.is_symlink() and not local.is_file():
                missing.append(str(original))
        except OSError:
            # An unreadable instruction file must not suppress the assignment.
            continue
    if not missing:
        return ""
    return "Read the missing project instructions at " + json.dumps(missing, ensure_ascii=False) + "\n"


def config_path(root: Path, name: str = "agentops-claude-mcp.json") -> Path:
    base = root.resolve(strict=True)
    folder = base / ".setup"
    if folder.is_symlink() or folder.resolve().parent != base or Path(name).name != name or name in ("", ".."):
        raise OSError("Unsafe Setup directory")
    return folder / name


def _opencode(root: Path, project: str, entry: dict) -> str:
    if not setup_work.PROJECT_CODE_RE.fullmatch(project) or "OPENCODE_CONFIG" in os.environ:
        raise OSError("Cannot configure OpenCode")
    config = config_path(root, f"agentops-opencode-{project}.json")
    plugin = config.with_suffix(".js")
    if plugin.is_symlink() or config.is_symlink():
        raise OSError("Cannot use the OpenCode configuration path")
    payload = {"mcp": {MCP_SERVER: setup_commands.opencode_mcp_entry(entry)}, "plugin": [plugin.as_uri()]}
    file_safety.atomic_write(plugin, setup_commands.compose_opencode_plugin(project, root), mode=0o600)
    file_safety.atomic_write(config, json.dumps(payload) + "\n", mode=0o600)
    return str(config)


def _claude_files(directory: Path, source: Path | None, relative: str) -> list[Path]:
    from .. import gitmirror
    from . import registry_facts, registry_folders

    paths = [directory / relative, directory / ".claude/settings.json"]
    if source is not None:
        # Claude also reads the main checkout's local settings in a linked
        # worktree. Never follow a gitfile to an unregistered repository.
        with registry_folders.directory(directory) as fd:
            if registry_folders.marker(directory, fd) == "file":
                try:
                    link = registry_facts.linked(directory, repositories={source})
                    if (link and registry_facts.git_path(link[1] / "gitdir") == directory / ".git"
                            and registry_facts.git_path(link[1] / "commondir") == source / ".git"):
                        paths.append(source / relative)
                except gitmirror.MirrorError as exc:
                    raise ValueError("Invalid Git link") from exc
    return paths


def _missing_hooks(root: Path, project: str, directory: Path, tool: str, source: Path | None = None) -> dict:
    from ..integration_text import CLAUDE_EVENTS, CODEX_EVENTS, TOOL_HOOK_FILES, _upsert_hooks, handler_kind, hook_handlers, read_hooks
    from . import registry_refs
    from .spawn_terminal import Unavailable

    if not setup_work.PROJECT_CODE_RE.fullmatch(project):
        raise OSError("Invalid project code")
    codex = tool == "codex"
    cli = "codex" if codex else "claude-code"
    conflict = reasons.text("hooks_conflict", cli=hookshared.TOOL_LABELS[cli])
    relative = TOOL_HOOK_FILES[tool].rel
    events = CODEX_EVENTS if codex else CLAUDE_EVENTS
    command = setup_commands.hook_command(project, root, tool=cli)
    text, _ = _upsert_hooks("", command, label=relative, events=events, data_root=str(root))
    hooks = json.loads(text)["hooks"]
    # A tracked copy may already contain some Setup events among other hooks.
    # Only omit exact Setup entries. Never carry over a workspace command.
    try:
        paths = [directory / relative] if codex else _claude_files(directory, source, relative)
    except (OSError, ValueError) as exc:
        raise Unavailable(conflict) from exc
    for path in paths:
        try:
            raw = registry_refs.metadata(path, limit=128 * 1024)
            local, _ = read_hooks(tool, raw.decode("utf-8-sig"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise Unavailable(conflict) from exc
        for event, handler in hook_handlers(tool, local):
            kind = handler_kind(tool, event, handler, str(root))
            if kind == setup_work.OTHER:
                continue
            # Ownership alone also matches older installations and other projects.
            if kind != setup_work.OWN or event not in hooks or hooks[event][0] not in local["hooks"][event]:
                raise Unavailable(conflict)
            del hooks[event]
    return hooks


def _codex_flags(root: Path, project: str, directory: Path) -> list[str]:
    hooks = _missing_hooks(root, project, directory, "codex")
    # Codex -c takes TOML. The event names, keys and nesting are all from Setup.
    def literal(value) -> str:
        if isinstance(value, list):
            return "[" + ",".join(literal(item) for item in value) + "]"
        if isinstance(value, dict):
            return "{" + ",".join(key + "=" + literal(item) for key, item in value.items()) + "}"
        if isinstance(value, str):
            return setup_commands.toml_basic_string(value)
        raise OSError("Unexpected hook setting")

    return ["hooks." + event + "=" + literal(entries) for event, entries in hooks.items()]


def _argument(text: str, family: str) -> str:
    quote = {"cmd": termlib.cmd_quote, "powershell": termlib.ps_quote}.get(family, termlib.ansi_quote)
    return quote(text, literal=True)


def _codex_argument(flag: str) -> str:
    family = termlib.command_family()
    if family == "bash":
        return _argument(flag, family)
    # Keep cmd metacharacters out of the command line. TOML decodes them
    # inside the hook string after the Windows argument parser consumes quotes.
    for char in "%!&|<>^()":
        flag = flag.replace(char, f"\\u{ord(char):04x}")
    if family == "powershell":
        return _argument(flag, family)
    import subprocess

    return subprocess.list2cmdline([flag])


def _claude_options(root: Path, project: str, directory: Path, entry: dict, source: Path | None = None) -> str:
    from ..integration_text import CLAUDE_EVENTS, hooks_text

    hooks = _missing_hooks(root, project, directory, "claude", source)
    config = config_path(root)
    family = termlib.command_family()
    if config.is_symlink() or (family == "cmd" and ("%" in str(config) or "!" in str(config))):
        raise OSError("Cannot use the MCP configuration path")
    flags = " --mcp-config " + _argument(str(config), family)
    if hooks:
        # Concurrent launches can need different subsets in different copies.
        mask = "".join("1" if event in hooks else "0" for event in CLAUDE_EVENTS)
        settings = config_path(root, f"agentops-claude-settings-{project}-{mask}.json")
        if settings.is_symlink():
            raise OSError("Cannot use the Claude configuration path")
        file_safety.atomic_write(settings, hooks_text({"hooks": hooks}, ""), mode=0o600)
        flags += " --settings " + _argument(str(settings), family)
    servers = {"mcpServers": {MCP_SERVER: entry}}
    file_safety.atomic_write(config, json.dumps(servers) + "\n", mode=0o600)
    return flags


def _antigravity(root: Path, project: str, directory: Path, entry: dict) -> None:
    from ..integration_text import ANTIGRAVITY_SCRIPT, _upsert_json_key, antigravity_hooks, hook_lines, read_hooks
    from . import registry_refs, workspace
    from .spawn_terminal import Unavailable

    if not setup_work.PROJECT_CODE_RE.fullmatch(project):
        raise OSError("Invalid project code")
    conflict = reasons.text("hooks_conflict", cli=hookshared.TOOL_LABELS["antigravity"])
    checked_dir = workspace.checked(directory)
    agents_dir = checked_dir / ".agents"
    hooks_path = agents_dir / "hooks.json"
    mcp_path = agents_dir / "mcp_config.json"
    if (agents_dir.is_symlink()
            or (os.path.lexists(agents_dir) and not agents_dir.is_dir())
            or hooks_path.is_symlink()
            or mcp_path.is_symlink()):
        raise Unavailable(conflict)
    try:
        existing_hooks = registry_refs.metadata(hooks_path, limit=128 * 1024).decode("utf-8-sig")
    except FileNotFoundError:
        existing_hooks = ""
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise Unavailable(conflict) from exc
    hook_cmd = setup_commands.cursor_hook_command(
        project, root, script=setup_commands._CURSOR_SCRIPT.with_name(ANTIGRAVITY_SCRIPT),
    )
    data_root = str(root)
    try:
        if existing_hooks.strip():
            parsed_hooks, _ = read_hooks("antigravity", existing_hooks)
            own = hook_lines("antigravity", parsed_hooks, data_root)[setup_work.OWN]
            if any(line != hook_cmd for line in own):
                raise Unavailable(conflict)
        new_hooks, hooks_action = antigravity_hooks(existing_hooks, hook_cmd, data_root)
    except Unavailable:
        raise
    except (setup_work.EditedHook, OSError, ValueError) as exc:
        raise Unavailable(conflict) from exc

    try:
        existing_mcp = registry_refs.metadata(mcp_path, limit=128 * 1024).decode("utf-8-sig")
    except FileNotFoundError:
        existing_mcp = ""
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise OSError("Cannot read Antigravity MCP config") from exc
    ag_entry = {**entry, "cwd": str(checked_dir), "env": {**entry["env"], "SP_MCP_TOOL": "antigravity"}}
    try:
        new_mcp, mcp_action = _upsert_json_key(existing_mcp, "mcpServers", MCP_SERVER, ag_entry)
    except ValueError as exc:
        raise OSError("Cannot update Antigravity MCP config") from exc

    if hooks_action == "unchanged" and mcp_action == "unchanged":
        return
    workspace.reserve(agents_dir, exist_ok=True)
    if hooks_path.is_symlink() or mcp_path.is_symlink():
        raise Unavailable(conflict)
    if hooks_action != "unchanged":
        file_safety.atomic_write(hooks_path, new_hooks)
    if mcp_action != "unchanged":
        file_safety.atomic_write(mcp_path, new_mcp)


def command_for(root: Path, project: str, directory: Path, command: str, api_url: str | None) -> tuple[str, str]:
    # Both New and Fork pass a single generated command with a final prompt.
    executable = command.partition(" ")[0]
    cli = next((key for key, name in termlib.TOOL_EXECUTABLE.items() if name == executable), "")
    setup = EXTERNAL_SETUP.get(cli)
    if not api_url or setup not in ("mcp-config-and-settings", "config-env", "hooks", "project-files"):
        return command, ""
    source = external_project(root, project, directory)
    if source is None:
        return command, ""
    if setup == "project-files":
        _antigravity(root, project, directory, setup_commands.mcp_server_entry(api_url))
        return command, ""
    if setup == "hooks":
        flags = "".join(" -c " + _codex_argument(flag) for flag in _codex_flags(root, project, directory))
        return executable + flags + command[len(executable):], ""
    # Project files can contain other servers. Only pass the SP entry to the CLI.
    if setup == "config-env":
        return command, _opencode(root, project, setup_commands.mcp_server_entry(api_url))
    return command + _claude_options(root, project, directory, setup_commands.mcp_server_entry(api_url), source), ""
