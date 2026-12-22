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
    "antigravity": "unavailable",
}


def external_problem(cli: str) -> str:
    setup = EXTERNAL_SETUP.get(cli)
    if setup == "unavailable":
        return reasons.text("antigravity_outside_project")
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


def command_for(root: Path, project: str, directory: Path, command: str, api_url: str | None) -> tuple[str, str]:
    # Both New and Fork pass a single generated command with a final prompt.
    executable = command.partition(" ")[0]
    cli = next((key for key, name in termlib.TOOL_EXECUTABLE.items() if name == executable), "")
    setup = EXTERNAL_SETUP.get(cli)
    if not api_url or setup not in ("mcp-config-and-settings", "config-env", "hooks"):
        return command, ""
    source = external_project(root, project, directory)
    if source is None:
        return command, ""
    if setup == "hooks":
        flags = "".join(" -c " + _codex_argument(flag) for flag in _codex_flags(root, project, directory))
        return executable + flags + command[len(executable):], ""
    # Project files can contain other servers. Only pass the SP entry to the CLI.
    if setup == "config-env":
        return command, _opencode(root, project, setup_commands.mcp_server_entry(api_url))
    return command + _claude_options(root, project, directory, setup_commands.mcp_server_entry(api_url), source), ""
