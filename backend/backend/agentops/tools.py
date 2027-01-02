"""The team tools an agent sees: their shapes, their words and the guide. No dependency on the server or its models."""
_USAGE = {"resource_id", "expected_version", "workspace_id", "to"}
RESOURCE_FIELDS = {
    "scan": set(),
    "create_branch": {"branch", "repository", "base", "purpose", "expires_at"},
    "extend": {"resource_id", "expected_version", "expires_at"},
    "release": {"resource_id", "expected_version", "reason"},
    "transfer": {"resource_id", "expected_version", "to"},
    "register": {"kind", "address", "repository", "purpose", "expires_at", "work_ids", "to"},
    "use": _USAGE,
    "stop_use": _USAGE,
    "stop_writer": {"participation_id", "slot", "team_id", "expected_version"},
}
#: What each op of team_control takes, beside op, project, team_id and expected_version.
CONTROL: dict[str, set[str]] = {
    "help": set(),
    "stop": {"slot", "force"},
    "pool_add": {"slot", "role", "goal", "model", "reasoning", "cli"},
    "join": {"to", "slot", "name"},
    "route": {"slot", "to", "type", "off"},
    "check_bot": {"slot", "argv", "timeout_s", "off"},
    "manager": {"slot", "to"},
    "compact": {"slot", "focus", "force"},
    "policy": {"slot", "context_green", "context_red"},
    "role": {"slot", "to", "role"},
    "team": {"action", "name"},
    "resource": {"action"}.union(*RESOURCE_FIELDS.values()) - {"participation_id", "team_id", "expected_version"},
}
CONTROL_GUIDE = """# team_control

One tool for what team_spawn, team_replace and message do not cover. `op` names the step. Its fields are flat.
Places go by name. Leave out `team_id` unless you lead several teams. Every op needs the right it had before:
most need `graph`, `pool_add` needs `spawn`, `resource` follows the Registry's owners.

| op | fields | what it does |
|---|---|---|
| `stop` | `slot`, `force?` | Closes the agent's terminal and ends its seat. Its open work stops. Refused while it works or has uncommitted changes, unless `force`. |
| `pool_add` | `slot`, `goal?`, `model?`, `reasoning?`, `cli?`, `role?` | Starts one more agent in an existing place. |
| `join` | `to`, `slot?` or `name?` | Seats an existing chat, by its agent_id, in a place or in one of its own. |
| `route` | `slot`, `to`, `type?`, `off?` | Draws a route from one place to another. `type` is `review` (default) or `consult`. `off: true` removes it. |
| `check_bot` | `slot`, `argv`, `timeout_s?`, `off?` | A command that checks each submitted commit before the critics. `argv` is a list, run without a shell in a fresh folder that holds exactly that commit: nothing uncommitted and nothing ignored is there, so name installed tools by their full path. Exit code 0 passes; otherwise the end of its output goes back as changes. |
| `manager` | `slot`, `to` | Puts a place under another one. |
| `compact` | `slot`, `focus?`, `force?` | Types /compact into the agent's idle terminal. Refused when its prompt cache is cold, unless `force`: replacing the agent costs less then. |
| `policy` | `context_green`, `context_red`, `slot?` | The two context bounds in tokens, for the team or one place. They are said for a window of a million and shrink with a smaller one. |
| `role` | `role`, `slot` or `to` | Gives an agent a role. |
| `team` | `action`, `name?` | `create`, `rename`, `pause`, `resume`, `archive`, `add_project`, `remove_project`. `name` is the team's name or the project's code. |
| `resource` | `action` and its fields | Branches, copies and folders in the Registry. |

`resource` actions: `scan`; `create_branch` (branch, repository, base, purpose, expires_at); `extend` (resource_id,
expires_at); `release` (resource_id, reason); `transfer` (resource_id, to); `register` (kind, address, repository,
purpose, expires_at, work_ids, to); `use` and `stop_use` (resource_id, workspace_id, to); `stop_writer` (slot). Those
that change a resource also take its `expected_version`. `expires_at` is a time with its zone, or null for no end.

## How a commit travels

1. `message {to: "backend", kind: "task", text}` gives work. What the place had open ends.
2. The worker commits and sends `message {kind: "submit", text}`. The server refuses uncommitted changes.
3. Every `check_bot` of the team runs first, then the critics: those a route names, else the team's one critic.
4. `changes` goes back to the worker for the next round. After three rounds the line stops and you are told.
5. When every place passed, you get the branch, the SHA and the diff.
"""
_TEXT = {"type": "string"}
_TEAM = {"type": "string", "description": "your team's ID or name, only when you are in several"}
_FORCE = {"type": "boolean", "description": "true goes on although the agent works or has uncommitted changes"}
_MODEL = {"type": "string", "description": "a tier of the project, a family (opus, sonnet, astra, gemini), a CLI or a full model name. The CLI follows from it. Default: as the role, team and project say"}
_REASONING = {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max", "ultra"],
              "description": "fitted to the nearest level the CLI takes"}
_CLI = {"type": "string", "enum": ["claude-code", "codex", "antigravity", "opencode"], "description": "only when the model does not say it"}
AGENT = {
    "name": {"type": "string", "description": "the place's name, such as backend. Default: the role's"},
    "role": {"type": "string", "description": "worker (default), critic, bug-hunter, historian or another role of the project. A worker and a bug-hunter get a Git copy and a branch of their own"},
    "goal": {"type": "string", "description": "the first task, in full. It starts at once"},
    "model": _MODEL, "reasoning": _REASONING, "cli": _CLI,
}
SHAPES: dict[str, dict] = {
    "team_status": {
        "team_id": _TEAM,
        "full": {"type": "boolean", "description": "true adds every record you may see: long"},
    },
    "team_spawn": {
        **AGENT, "team_id": _TEAM,
        "agents": {"type": "array", "description": "several at once, instead of the fields above",
                   "items": {"type": "object", "properties": AGENT, "additionalProperties": False}},
    },
    "team_replace": {
        "slot": {"type": "string", "description": "the place whose agent is replaced"},
        "model": _MODEL, "reasoning": _REASONING, "cli": _CLI,
        "goal": {"type": "string", "description": "new work. Default: the successor goes on with the open work"},
        "force": _FORCE, "team_id": _TEAM,
    },
    "team_control": {
        "op": {"type": "string", "enum": list(CONTROL), "description": "help lists the fields of each"},
        "team_id": _TEAM, "expected_version": {"type": "integer", "description": "optional: refuse if somebody changed it since"},
        "slot": {"type": "string", "description": "the place, by name"},
        "to": {"type": "string", "description": "the other place, or a chat's agent_id"},
        "name": _TEXT, "role": _TEXT, "goal": _TEXT, "model": _MODEL, "reasoning": _REASONING, "cli": _CLI,
        "type": {"type": "string", "enum": ["review", "consult"]},
        "off": {"type": "boolean", "description": "true removes the route or the check"},
        "argv": {"type": "array", "items": _TEXT, "description": "the program and its arguments, without a shell"},
        "timeout_s": {"type": "integer", "minimum": 1, "maximum": 3600},
        "focus": {"type": "string", "description": "what a compact should keep, one line"}, "force": _FORCE,
        "context_green": {"type": "integer", "minimum": 1}, "context_red": {"type": "integer", "minimum": 2},
        "action": {"type": "string", "description": "for team and resource: see help"},
        "resource_id": _TEXT, "workspace_id": _TEXT, "kind": _TEXT, "address": _TEXT, "repository": _TEXT, "branch": _TEXT,
        "base": _TEXT, "purpose": _TEXT, "reason": _TEXT, "work_ids": {"type": "array", "items": _TEXT},
        "expires_at": {"type": ["string", "null"], "format": "date-time"},
    },
}
REQUIRED = {"team_replace": ["slot"], "team_control": ["op"]}
SUMMARIES = {
    "team_status": "Your place, role and rights, and the team in brief: each place with its work, branch, commit and context, the open reviews and what waits.",
    "team_spawn": "Start one agent or several. Each gets a place of its own under its name, a Git copy when its role writes code, and a route to the team's one critic. A team is made when you lead none.",
    "team_replace": "Put a fresh agent in a place, with the same role and model unless you say otherwise. It starts at the old one's last commit and goes on with its open work. The old agent leaves when the new one is ready.",
    "team_control": "Everything else about a team: stop, pool_add, join, route, check_bot, manager, compact, policy, role, team, resource. op help, or the resource sp://team-control, lists the fields.",
}
#: What works with the Registry alone, while team mode is off.
REGISTRY = ("team_status", "team_control")


def definitions(allowed, arguments):
    for name, description in SUMMARIES.items():
        if name not in allowed:
            continue
        props = {**SHAPES[name], **{key: _TEXT for key in arguments[name] if key not in SHAPES[name]}}
        shape: dict = {"type": "object", "properties": dict(sorted(props.items())), "additionalProperties": False}
        if name in REQUIRED:
            shape["required"] = REQUIRED[name]
        yield {"name": name, "description": description, "inputSchema": shape}


def message_fields():
    return {
        "to": {"type": "string", "description": "a place of your team by name (backend, critic, coordinator), a chat's agent_id, or operator for a question about a task. Leave it out for submit, pass and changes: the server knows who is next."},
        "kind": {"type": "string", "enum": ["chat", "task", "submit", "pass", "changes"],
                 "description": "chat (default): plain words. task: the coordinator gives a place new work, and what it had open ends. submit: hand over your commit; the folder must be clean, and the server adds branch, SHA, diff and round. pass or changes: answer your open review; changes goes back to its author."},
        "delivery": {"type": "string", "description": "Use normal delivery by default, soft for inbox or hook only, or hard for a permitted wake attempt."},
        "team_id": {"type": "string", "description": "Your team, when you are in several. Also the team for the delivery grant."},
    }
