"""MCP descriptions and shapes. No dependency on the server or its models."""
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
SUMMARIES = {
    "ops_resource": "Scan configured roots, create a branch without checking it out, register an existing environment, branch, directory or worktree with purpose and expiry (null for permanent), change use, extend expiry, transfer responsibility, release with a reason or confirm writing stopped.",
    "ops_replace": "Replace the participant of a place: slot is its name, to the ID of the new chat. Preview open obligations and explicitly grant new rights.",
    "ops_team": "Pause, resume or archive a team at expected_version. Preview open assignments first.",
    "ops_intent": "Declare internal helpers for current work or link a known launch ID.",
    "ops_work": "Create work for the place named in to, or accept, go, start, wait, revise, complete or cancel an assignment. required_slots names the places whose review must pass.",
    "ops_request": "Request a review of your work. Your own place is known. Name the critic's place in to when the team has several. Or cancel, replace or hand over an active request.",
    "ops_result": "Report acceptance, progress or a result against an attempt, round and exact revision.",
    "ops_spawn": "Set preview to true to check a new launch without starting it. Launch items with shared defaults and distinct keys. Each agent gets a place of its own under its name. Set pool to the name of an existing place to join it. To retry, send a new request_id, the failed item ID in retry, expected_version and one matching item. Only workspace.path can change when failed_step is workspace, worktree or directory.",
    "ops_read": "Read your visible teams, places and assignments, or check Registry availability. Set overview to true to also see waits, undelivered messages and the last event of your seats, and of the whole team when you coordinate it.",
    "ops_graph": "Create a team by name or edit team_id at expected_version. Changes: hub (a new place), join (to a chat, slot an existing place, otherwise it gets its own), manager, rename, connect (from_slot, to). Places go by name.",
    "ops_access": "Assign or delegate scoped permissions. Supply to and role_id, grant or revoke_id.",
}
TYPES = {
    "work_ids": "array",
    "expected_cursor": "integer", "count": "integer", "transfer": "boolean", "workspace_version": "integer", "role_version": "integer",
    "expected_role_version": "integer",
    "revision": "object", "round": "integer", "findings": "array", "required_slots": "array", "waiting_for": "object",
    "model_defaults": "object",
    "defaults": "object", "items": "array", "changes": "array", "expected_version": "integer", "preview": "boolean",
    "overview": "boolean",
    "catalog": "object", "grant": "object", "overrides": "object",
}


def definitions(allowed, arguments):
    for name, description in SUMMARIES.items():
        if name not in allowed:
            continue
        props: dict = {k: {"type": TYPES.get(k, "string")} for k in sorted(arguments[name])}
        if name == "ops_resource":
            props["action"]["enum"] = sorted(RESOURCE_FIELDS)
            props["expires_at"] = {"type": ["string", "null"], "format": "date-time"}
        if "grant" in props:
            props["grant"] = {"type": ["object", "null"]}
        if name == "ops_request" and "revision" in props:
            props["revision"] = {"type": ["object", "null"]}
        for key in ("findings", "required_slots", "work_ids"):
            if key in props:
                props[key]["items"] = {"type": "string"}
        for array in ("changes", "items"):
            if array in props:
                props[array]["items"] = {"type": "object"}
        yield {"name": name, "description": description,
               "inputSchema": {"type": "object", "properties": props, "additionalProperties": False}}


def message_fields():
    return {
        "delivery": {"type": "string", "description": "Use normal delivery by default, soft for inbox or hook only, or hard for a permitted wake attempt."},
        "team_id": {"type": "string", "description": "Team for the delivery grant."},
    }
