"""The top-level arguments of every MCP tool, and which of them take ``project``.

One table (task tk_0b8a32d2, audit pattern P23): the translator builds its
tool schemas from it and refuses any other top-level argument; the CI
stand's guard (scripts/fresh_user/core_mcp.py) reads it instead of keeping
its own list. Standard library only and no relative imports, so a script can
load this file by path without the backend's dependencies.

``project`` is always top-level, next to the tool's other arguments — for
write_entry next to ``lens``, never inside ``fields``.
"""

from __future__ import annotations

MESSAGES_RECENT_LIMIT = 100
SPRINT_DECK_DAYS_LIMIT = 120

#: The tools that write to or read one project, and so take a top-level ``project``.
PROJECT_TOOLS: frozenset[str] = frozenset({
    "write_entry", "scan_material",
    "architecture_status", "architecture_material", "architecture_page", "map_material", "map_write",
    "core_new", "note_write", "chat_mark", "chat_memory", "memory_context",
    "task_read", "task", "task_control", "cores", "pins", "entrypoints", "entrypoint_offer", "notes", "usage", "project",
})

LEGACY_ARGUMENTS: dict[tuple[str, str], str] = {
    ("core_attach", "turn"): "core_attach {id, message?, task_id?, note?}",
    ("carry_brief", "turn"): "carry_brief {message, text}",
}

#: What each op of ``task`` takes beside ``op`` and ``request_id``, and what it cannot do without.
TASK_OPS: dict[str, tuple[str, ...]] = {
    "create": ("title", "description", "priority", "human_attention", "part_of", "lane", "tags", "project"),
    "start": ("id", "role", "takeover"),
    "update": ("id", "note", "title", "description", "priority", "human_attention"),
    "done": ("id", "summary", "before_after", "evidence", "leftovers", "human_attention"),
    "park": ("id", "reason", "drop"),
}
#: The same for ``task_control``.
TASK_CONTROL_OPS: dict[str, tuple[str, ...]] = {
    "help": (),
    "batch": ("stage", "human_attention", "title", "summary", "intro_md", "sections", "body_md", "task_ids", "project"),
    "propose": ("changes",),
    "substage": ("id", "substage", "reason"),
    "after_done": ("proposals", "numbers"),
    "evidence": ("id", "items"),
    "due": ("turn", "changes"),
    "commits": ("id", "shas"),
    "move": ("id", "project"),
    "topic": ("id", "topic"),
    "story": ("id", "story", "body", "images"),
}
TASK_NEEDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("task", "create"): ("title",), ("task", "start"): ("id",), ("task", "update"): ("id",),
    ("task", "done"): ("id", "summary"), ("task", "park"): ("id", "reason"),
    ("task_control", "batch"): ("stage", "human_attention", "title", "task_ids"),
    ("task_control", "propose"): ("changes",), ("task_control", "substage"): ("id", "substage"),
    ("task_control", "evidence"): ("id",), ("task_control", "due"): ("turn", "changes"),
    ("task_control", "commits"): ("id", "shas"), ("task_control", "move"): ("id", "project"),
    ("task_control", "topic"): ("id", "topic"), ("task_control", "story"): ("id", "story", "body"),
}
#: The ops whose write is kept under the caller's ``request_id``.
TASK_KEYED = frozenset({*(("task", op) for op in TASK_OPS), ("task_control", "batch"), ("task_control", "substage")})


def task_call_problems(tool: str, args: dict) -> list[str]:
    """Why this call of ``task`` or ``task_control`` cannot run: the op, a field of another op, a field left out."""
    ops = TASK_OPS if tool == "task" else TASK_CONTROL_OPS
    op = args.get("op")
    if not isinstance(op, str) or op not in ops:
        return [f"op is one of: {', '.join(ops)}"]
    sent = {key for key, value in args.items() if value is not None} - {"op"}
    takes = {*ops[op], *({"request_id"} if (tool, op) in TASK_KEYED else ())}
    out = []
    if extra := sorted(sent - takes):
        out.append(f"{tool} {op} takes no {', '.join(extra)}; it takes: {', '.join(ops[op]) or 'nothing'}")
    if absent := [key for key in TASK_NEEDS.get((tool, op), ()) if args.get(key) in (None, "")]:
        out.append(f"{tool} {op} needs {', '.join(absent)}")
    return out


_ARGS: dict[str, tuple[str, ...]] = {
    "write_entry": ("lens", "fields"),
    "update_entry": ("lens", "id", "changes"),
    "task_read": ("id", "layer", "status", "priority", "ready", "part_of", "q", "limit"),
    "task": tuple(sorted({"op"}.union(*TASK_OPS.values()) - {"project"})),
    "task_control": tuple(sorted({"op"}.union(*TASK_CONTROL_OPS.values()) - {"project"})),
    "undo_find": (),
    "undo_propose": ("ids",),
    "undo_apply": (),
    "undo_restore": ("id",),
    "cores": (),
    "pins": ("kind", "scope", "q"),
    "carry_brief": ("message", "text"),
    "core_new": ("name", "type", "text", "reason", "comment", "anchors", "task_id"),
    "core_note": ("id", "text", "comment", "kind", "task_id"),
    "core_attach": ("id", "message", "task_id", "note"),
    "core_off": ("id",),
    "architecture_status": (),
    "architecture_material": (),
    "map_material": (),
    "map_write": ("map", "note"),
    "architecture_page": ("text", "note"),
    "scan_material": (),
    "standup_material": ("date", "claim", "clip"),
    "standup_postpone": ("date", "hours"),
    "publish_write": ("id", "text", "context", "note", "merge", "base", "tasks", "notes",
                      "commits", "links", "images", "files"),
    "entrypoints": ("id",),
    "entrypoint_stop": ("id", "text", "task_id"),
    "entrypoint_way": ("id", "way", "way_id"),
    "entrypoint_shot": ("id", "way_id", "path", "caption", "replaces"),
    "entrypoint_offer": ("name", "why"),
    "entrypoint_ask": ("id", "name"),
    "entrypoint_answer": ("number", "name", "id"),
    "interpret": ("lens", "id", "text", "note"),
    "skill_draft": ("id", "skill_md", "files", "note"),
    "artifact_write": ("id", "name", "kind", "description"),
    "doc_version": ("id", "body", "note"),
    "deck": ("days",),
    "search": ("q",),
    "project": (),
    "doctor": (),
    "checkup": (),
    "usage": ("range",),
    "usage_prices_material": (),
    "usage_prices_write": ("models", "sources", "note"),
    "note_write": ("text", "kind", "title", "id", "base", "images", "task_id",
                   "entrypoint_id", "replaces"),
    "note_image": ("id", "path", "caption"),
    "note_subscribe": ("id", "off"),
    "notes": ("id", "task_id", "answers"),
    "message": ("to", "text", "reply_to", "task_id", "choices", "blocker", "delivery", "team_id", "kind"),
    "team_status": ("project", "team_id", "full"),
    "team_spawn": ("project", "request_id", "name", "role", "goal", "model", "reasoning", "cli", "team_id",
                   "agents"),
    "team_replace": ("project", "request_id", "slot", "model", "reasoning", "cli", "goal", "force", "team_id"),
    "team_control": ("project", "request_id", "op", "team_id", "expected_version", "slot", "to", "name",
                     "role", "goal", "model", "reasoning", "cli", "type", "off", "argv", "timeout_s", "focus",
                     "force", "context_green", "context_red", "action", "resource_id", "workspace_id", "kind",
                     "address", "repository", "branch", "base", "purpose", "reason", "work_ids", "expires_at"),
    "messages": ("recent",),
    "chat_mark": ("mark", "skipped_turns", "link_fragments"),
    "chat_memory": ("chat", "topic", "fragment", "depth", "expand", "read_id", "cursor", "turn_page"),
    "memory_context": ("target", "budget", "focus", "explore", "entry_mode"),
}

# These tools forward a caller's stable retry ID.
WRITE_KEY_TOOLS = frozenset({
    "write_entry", "message", "note_write", "map_write", "task", "task_control", "chat_mark",
})
AUTOMATIC_REQUEST = "automatic_request"
REQUEST_ID_MAX = 128
REQUEST_ID_RULE = f"request_id must be 1–{REQUEST_ID_MAX} printable characters without surrounding whitespace"


def valid_request_id(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= REQUEST_ID_MAX and value.isprintable() and value.strip() == value


#: Every tool's top-level arguments, ``project`` included where PROJECT_TOOLS says.
TOOL_ARGS: dict[str, frozenset[str]] = {
    name: (frozenset(args) | ({"project"} if name in PROJECT_TOOLS else frozenset())
           | ({"request_id"} if name in WRITE_KEY_TOOLS else frozenset()))
    for name, args in _ARGS.items()
}


#: The one decision table for identity a model sends (tk_0b8a32d2): each field
#: is "refuse" (refused with the right shape, nothing written) or "stamp"
#: (written over by the stamp). Every tool applies it the same way, and
#: tests/test_identity_matrix.py walks every write tool against it. All are
#: refused: a silent override hid the bug in P23. ``project`` is refused
#: inside ``fields``/``changes`` and on a tool outside PROJECT_TOOLS; top-level
#: on a project tool it is the argument itself.
IDENTITY: dict[str, str] = {
    "agent_id": "refuse", "actor": "refuse", "from": "refuse", "from_agent": "refuse", "agent": "refuse",
    "created_by": "refuse", "session": "refuse", "session_id": "refuse",
    "created_date": "refuse", "created_time": "refuse", "project": "refuse",
}
#: Identity Slightly Parallel stamps: no tool takes one as an argument.
STAMPED: frozenset[str] = frozenset(k for k in IDENTITY if k != "project")


def stamped_refusal(keys: list[str]) -> str:
    """«agent_id is stamped by Slightly Parallel; leave it out»."""
    if len(keys) == 1:
        return f"{keys[0]} is stamped by Slightly Parallel; leave it out"
    return f"{', '.join(keys)} are stamped by Slightly Parallel; leave them out"


def nested_identities(
    args: dict, skip: tuple[str, ...] = (), *, allow_change_from: bool = False,
) -> list[tuple[str, str]]:
    """Every identity name inside an object the arguments carry (an evidence
    item, a map row, a way in …), as (name, where) in the order met: a
    stamped name or ``project``. The top level is the caller's to judge;
    ``skip`` names top-level objects with refusals of their own (write_entry's
    fields). A map relation's ``from`` names a part, not a writer. The
    translator and the server's gate both ask this (tk_0b8a32d2), and name
    every hit at once (tk_90c1ba5f)."""
    hits: list[tuple[str, str]] = []

    def walk(value: object, where: str) -> None:
        if isinstance(value, list):
            for i, item in enumerate(value):
                walk(item, f"{where}[{i}]")
            return
        if not isinstance(value, dict):
            return
        outer, _, index = where.partition("[")
        proposal_change = allow_change_from and outer == "changes" and index.endswith("]") and index[:-1].isdigit()
        for key, inner in value.items():
            here = f"{where}.{key}"
            value_from = key == "from" and ("relations[" in here or proposal_change and isinstance(inner, (str, bool)))
            if inner is not None and inner != "" and (key in STAMPED or key == "project") and not value_from:
                hits.append((str(key), where))
                continue
            walk(inner, here)

    for key, value in args.items():
        if key in skip and isinstance(value, dict):
            # Its own level has its own refusals; what it carries is walked.
            for k, v in value.items():
                walk(v, f"{key}.{k}")
        else:
            walk(value, key)
    return hits


def nested_by_object(
    args: dict, skip: tuple[str, ...] = (), *, allow_change_from: bool = False,
) -> list[tuple[str, list[str]]]:
    """``nested_identities`` by object: ``(where, names)`` once per object in
    the order met, its stamped names sorted, ``project`` after them. One
    refusal line per object, as the top level groups its names."""
    grouped: dict[str, list[str]] = {}
    for key, where in nested_identities(args, skip, allow_change_from=allow_change_from):
        grouped.setdefault(where, []).append(key)
    return [(where, sorted(k for k in keys if k != "project") + [k for k in keys if k == "project"])
            for where, keys in grouped.items()]


def accepts(tool: str) -> frozenset[str]:
    """The top-level arguments ``tool`` takes; empty for a tool there is not."""
    return TOOL_ARGS.get(tool, frozenset())


def project_shape(lens: str, project: str) -> str:
    """The one shape of a write_entry with a project, as the refusals and the
    notices show it."""
    return f'{{"lens":"{lens}","project":"{project}","fields":{{…}}}}'


def send_project(project: str, lens: str = "task") -> str:
    """What the hook's notice and the server's refusal tell an agent to send:
    the same words in both (tests/test_project_one_place.py)."""
    return f'call write_entry with "project": "{project}" next to lens: {project_shape(lens, project)}'


#: What every project tool's ``project`` argument says of its place.
PROJECT_TOP = "a top-level argument, never inside another one"
#: What write_entry's description and the contract say of the project.
PROJECT_PLACE = ("The project is this chat's home unless you name another of its projects: put `project` "
                 "next to lens, never inside `fields`: " + project_shape("task", "<code>") + ".")
