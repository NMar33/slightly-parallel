"""The role an agent works by, as the launch brief, team_status and a change of role say it."""
from ..agent_roles import current_role


def card(root, agent: str, project: str, session: str, store=None) -> dict:
    role = current_role(root, agent, project, session, store=store)
    return {key: list(value) if isinstance(value, tuple) else value for key, value in role.items() if value} if role else {}


def text(role: dict) -> str:
    """A few lines. The server wrote them, so no agent has to ask for them."""
    if not role:
        return ""
    return "\n".join([f"{role['name']}. {role.get('purpose', '')}", *role.get("duties", ()), *role.get("boundaries", ()),
                      *role.get("rules", ())])
