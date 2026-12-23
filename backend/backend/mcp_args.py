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
    "core_new", "note_write", "control_center_batch", "chat_mark", "chat_memory", "memory_context",
    "tasks", "easy_tasks", "task_move", "cores", "pins", "entrypoints", "entrypoint_offer", "notes", "usage", "project",
})

LEGACY_ARGUMENTS: dict[tuple[str, str], str] = {
    ("task_move", "to"): "task_move {id, project}",
    ("core_attach", "turn"): "core_attach {id, message?, task_id?, note?}",
    ("carry_brief", "turn"): "carry_brief {message, text}",
}

_ARGS: dict[str, tuple[str, ...]] = {
    "write_entry": ("lens", "fields"),
    "update_entry": ("lens", "id", "changes"),
    "tasks": ("status",),
    "easy_tasks": (),
    "easy_take": ("id",),
    "propose_changes": ("changes",),
    "task_due": ("turn", "changes"),
    "task_story": ("id", "request_id", "body", "images"),
    "task_report": ("id", "summary", "handover", "leftovers", "questions", "human_attention", "reported_files_n"),
    "task_agent_move": (
        "id", "agent_status", "agent_substage", "reason", "role", "ball",
        "waiting_on", "worktree", "branch", "sha", "next_step", "goal_check", "questions",
    ),
    "task_takeover": (
        "id", "expected_seq", "expected_owner", "reason", "role",
        "worktree", "branch", "sha", "next_step",
    ),
    "task_assess": (
        "id", "complexity", "clarity", "user_impact", "human_attention", "comment",
    ),
    "task_thread": ("id",),
    "task_entry_write": (
        "id", "entry_class", "kind", "stage", "ball", "headline", "body_md",
        "choices", "leftovers", "before_after", "evidence", "supersedes_entry_id",
        "human_attention", "branch", "worktree", "sha", "next_step",
    ),
    "control_center_batch": (
        "stage", "human_attention", "title", "summary", "intro_md", "sections", "body_md", "task_ids",
    ),
    "task_commits": ("id", "shas"),
    "task_move": ("id",),
    "task_done": ("proposals",),
    "next_tasks": ("numbers",),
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
    "task_work": ("id",),
    "task_evidence_ask": ("id",),
    "publish_write": ("id", "text", "context", "note", "merge", "base", "tasks", "notes",
                      "commits", "links", "images", "files"),
    "entrypoints": ("id",),
    "entrypoint_stop": ("id", "text", "task_id"),
    "entrypoint_way": ("id", "way", "way_id"),
    "entrypoint_shot": ("id", "way_id", "path", "caption", "replaces"),
    "entrypoint_offer": ("name", "why"),
    "entrypoint_ask": ("id", "name"),
    "entrypoint_answer": ("number", "name", "id"),
    "task_topic": ("id", "topic"),
    "task_evidence": ("id", "items"),
    "task_update": ("id", "title", "description", "status", "priority", "comment", "request_id", "today_on"),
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
    "message": ("to", "text", "reply_to", "delivery", "team_id"),
    "my_role": (),
    "ops_resource": ("expected_cursor", "project", "request_id", "preview", "action", "participation_id",
                     "expected_version", "kind", "address", "purpose", "expires_at", "work_ids", "to",
                     "resource_id", "workspace_id", "reason", "branch", "repository", "base"),
    "ops_intent": ("project", "request_id", "preview", "expected_version", "work", "purpose", "role", "round", "model", "count", "intent_id", "external_id"),
    "ops_team": ("project", "request_id", "preview", "expected_version", "expected_cursor", "action", "team_id"),
    "ops_replace": ("project", "request_id", "preview", "expected_version", "expected_cursor", "participation_id", "to", "transfer", "workspace_version", "grant", "role_id", "role_version", "brief"),
    "ops_work": ("project", "request_id", "preview", "expected_version", "action", "request", "goal", "task_id", "participation_id", "start", "revision", "required_hubs", "assignment", "waiting_for", "reason", "result"),
    "ops_request": ("project", "request_id", "preview", "expected_version", "action", "work", "assignment", "from_hub", "to_hub", "type_id", "connection_id", "trigger", "revision", "request"),
    "ops_result": ("project", "request_id", "preview", "expected_version", "request", "attempt", "round", "revision", "action", "waiting_for", "evidence", "findings", "outcome", "reason"),
    "ops_spawn": ("preview", "project", "team_id", "defaults", "items", "retry", "request_id", "expected_version"),
    "ops_read": ("project", "team_id", "overview"),
    "ops_graph": ("project", "request_id", "name", "team_id", "changes", "expected_version", "language", "model_defaults", "preview"),
    "ops_access": ("expected_role_version", "project", "request_id", "to", "team_id", "role_id", "overrides", "grant", "preview",
                   "catalog", "revoke_id", "expected_version"),
    "messages": ("recent",),
    "chat_mark": ("mark", "skipped_turns", "link_fragments"),
    "chat_memory": ("chat", "topic", "fragment", "depth", "expand", "read_id", "cursor", "turn_page"),
    "memory_context": ("target", "budget", "focus", "explore", "entry_mode"),
}

# These tools forward a caller's stable retry ID.
WRITE_KEY_TOOLS = frozenset({
    "write_entry", "message", "note_write", "map_write", "task_report",
    "task_agent_move", "task_takeover", "task_assess", "task_entry_write", "control_center_batch",
    "chat_mark",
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
