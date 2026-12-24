"""Choose once per launch item and compare again before external effects."""
from dataclasses import dataclass, field

from . import contract as c, registry, roles


@dataclass(frozen=True)
class Selection:
    cli: str
    model: str
    tier: str | None
    reasoning: str | bool | int
    model_source: str
    cli_source: str
    problem: str = ""
    expected: dict = field(default_factory=dict, compare=False)


def select(store, command, spec, direct, *, source_cli=None) -> Selection:
    settings = registry.settings(store, command.project)
    team = store.find(c.Team, command.team_id)
    role = next((r for r in roles.catalog(store) if r.id == spec.role_id), None)
    fields, sources = roles.effective(role, spec.overrides) if role else ({}, {})
    levels = [
        ("direct", direct),
        ("defaults", command.defaults),
        ("individual", {k: v for k, v in fields.items() if sources[k] == "agent"}),
        ("role", {k: v for k, v in fields.items() if sources[k] == "role"}),
        ("team", team.model_defaults if team else {}),
        ("project", settings.model_defaults if settings else {}),
    ]
    cli = model = ""
    tier = reasoning = None
    source = cli_source = "cli_default"
    reasoning_source = "cli_default"

    def result(problem=""):
        expected = {
            "cli": cli, "model": model, "tier": tier, "reasoning": reasoning if reasoning is not None else "",
            "cli_source": cli_source, "model_source": source, "reasoning_source": reasoning_source,
            "role_id": spec.role_id, "role_version": role.version if role else None,
            # The project is only compared here, never chosen: the request names it, or the agent's identity.
            # A team may work in two projects with the same settings, and nothing else tells its launches apart.
            # Not called «project»: an agent gives this back, and inside an argument that name is refused.
            "team_id": command.team_id, "previewed_project": command.project,
        }
        used = {cli_source, source, reasoning_source}
        if "team" in used:
            expected["team_version"] = team.version if team else None
        if spec.mode != "fork" and ("project" in used or tier or (model and source != cli_source)):
            expected["project_version"] = settings.version if settings else None
        return Selection(str(cli), "" if problem else str(model), str(tier) if tier else None,
                         "" if problem or reasoning is None else reasoning, source, cli_source, problem, expected)

    if spec.mode == "fork":
        explicit = spec.overrides | command.defaults | direct
        cli, cli_source = source_cli or direct.get("cli", ""), "fork"
        model = explicit.get("model", "")
        tier = explicit.get("tier")
        reasoning = explicit.get("reasoning", "")
        return result()

    for name, values in levels:
        if not cli and values.get("cli"):
            cli, cli_source = values["cli"], name
        if reasoning is None and values.get("reasoning") not in (None, ""):
            if cli and values.get("cli") and values["cli"] != cli:
                return result(f"Incompatible CLI ({cli_source}) and reasoning ({name})")
            reasoning = values["reasoning"]
            reasoning_source = name
        if source != "cli_default" or not (values.get("model") or values.get("tier")):
            continue
        source = name
        tier = values.get("tier") or None
        model = values.get("model") or ""
        bound = values.get("cli")
        if tier:
            option = settings.tiers.get(tier) if settings and isinstance(tier, str) else None
            if not option or model:
                return result(f"Unavailable tier ({source})")
            bound, model = option["cli"], option["model"]
            if not cli:
                cli, cli_source = bound, name
            if reasoning is None:
                reasoning = option.get("reasoning")
                if reasoning is not None:
                    reasoning_source = name
        if bound and cli != bound:
            return result(f"Incompatible CLI ({cli_source}) and model ({source})")
    if not isinstance(cli, str) or not isinstance(model, str) or (
            reasoning is not None and not isinstance(reasoning, (str, bool, int))):
        return result("Invalid model settings")
    # Named pairs constrain a model selected independently of its CLI.
    if settings and model and source != cli_source:
        known = {v["cli"] for v in settings.tiers.values() if v["model"] == model}
        if known and cli not in known:
            return result(f"Incompatible CLI ({cli_source}) and model ({source})")
    return result()
