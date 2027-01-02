"""What a coordinator means by a model: a tier of the project, a CLI, a family or a full name.

The CLI follows from it. The effort is fitted to that CLI: a launch does not fail over a level the CLI lacks."""
import re

from fastapi import HTTPException

from .. import termlib, usagelib
from . import contract as c
from .spawn_terminal import EFFORTS

CLIS = {"claude": "claude-code", "claude-code": "claude-code", "codex": "codex", "opencode": "opencode",
        "antigravity": "antigravity", "agy": "antigravity"}
#: The words and the openings of a model's name that belong to one CLI.
FAMILIES = {"opus": "claude-code", "sonnet": "claude-code", "haiku": "claude-code", "fable": "claude-code",
            "astra": "codex", "sol": "codex", "luna": "codex", "gemini": "antigravity", "neon": "antigravity",
            "carbon": "antigravity", "helium": "antigravity"}
OPENINGS = {"claude-": "claude-code", "gpt-": "codex", "codex-": "codex", "o3": "codex", "o4": "codex",
            "gemini-": "antigravity"}
#: Claude Code takes these words itself, for the newest model of the family.
OWN_WORDS = ("opus", "sonnet", "haiku", "fable")
LEVELS = ("low", "medium", "high", "xhigh", "max", "ultra")


def words(model: str) -> list[str]:
    return re.split(r"[-./:_ ]+", model.casefold())


def cli_of(model: str) -> str:
    """The CLI a model runs in, or nothing when its name does not say. A name with its provider is OpenCode's."""
    name = model.casefold()
    if "/" in name:
        return "opencode"
    return next((cli for opening, cli in OPENINGS.items() if name.startswith(opening)),
                next((FAMILIES[word] for word in words(name) if word in FAMILIES), ""))


def used_here(view, cli: str, family: str) -> str:
    """The full name of the family's model that a chat on this computer used last, else one with a known price."""
    rows = [row for row in view.agents() if row.get("tool") == cli and family in words(str(row.get("model") or ""))]
    if rows:
        return str(max(rows, key=lambda row: str(row.get("last_active") or ""))["model"])
    known = [name for name in usagelib.use_prices(view.data_root)["models"] if family in words(name)]
    return max(known, default="")


def resolve(view, settings: c.ProjectSettings | None, model: str, cli: str = "") -> dict:
    """The launch's ``cli``, ``model`` or ``tier``. Nothing said leaves the choice to the role, team and project."""
    model, cli = model.strip(), cli.strip()
    if cli:
        named = CLIS.get(cli.casefold())
        if not named:
            raise HTTPException(422, f"Unknown CLI {cli}. Choose one of {', '.join(termlib.TOOL_EXECUTABLE)}")
        cli = named
    if not model:
        return {"cli": cli} if cli else {}
    if settings and model in settings.tiers:
        return {"tier": model, **({"cli": cli} if cli else {})}
    if model.casefold() in CLIS:
        return {"cli": CLIS[model.casefold()]}
    wanted = cli or cli_of(model)
    if not wanted:
        raise HTTPException(422, f"Unknown model {model}. Name its cli too")
    if model.casefold() in FAMILIES and not (wanted == "claude-code" and model.casefold() in OWN_WORDS):
        full = used_here(view, wanted, model.casefold())
        if not full:
            raise HTTPException(422, f"No {model} model was used here yet. Give its full name")
        model = full
    return {"cli": wanted, "model": model}


def effort(cli: str, wanted: str) -> str:
    """The nearest level the CLI takes, from above downwards. A CLI without levels gets none."""
    wanted = wanted.strip().casefold()
    taken = EFFORTS.get(cli, frozenset())
    if not wanted or not taken:
        return ""
    if wanted in taken:
        return wanted
    if wanted not in LEVELS:
        return "low" if wanted in ("none", "minimal") else ""
    below = [level for level in LEVELS[:LEVELS.index(wanted)] if level in taken]
    return below[-1] if below else ""
