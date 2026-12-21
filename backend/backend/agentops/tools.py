"""MCP descriptions and shapes. No dependency on the server or its models."""
SUMMARIES = {
    "ops_spawn": "Launch one new chat at a designated team hub. Specify role, CLI, workspace and go or wait.",
    "ops_read": "Read your visible team hubs and assignments, or check Registry availability.",
    "ops_graph": "Create a team by name or edit team_id at expected_version. Changes use hub, join (to), manager or rename.",
    "ops_access": "Preview, assign or delegate scoped permissions. Supply to and role_id, grant or revoke_id.",
}
TYPES = {
    "model_defaults": "object",
    "items": "array", "changes": "array", "expected_version": "integer", "preview": "boolean",
    "catalog": "object", "grant": "object", "overrides": "object",
}


def definitions(allowed, arguments):
    for name, description in SUMMARIES.items():
        if name not in allowed:
            continue
        props: dict = {k: {"type": TYPES.get(k, "string")} for k in sorted(arguments[name])}
        for array in ("changes", "items"):
            if array in props:
                props[array]["items"] = {"type": "object"}
        yield {"name": name, "description": description,
               "inputSchema": {"type": "object", "properties": props, "additionalProperties": False}}
