"""Names for a launch's branch and folder, from the project's own templates.

A template suggests, it never refuses: a name typed by hand may differ and gets a notice.
Whether git and the disk accept the name is decided where it always was, in ``workspace``."""
import re
import unicodedata

from ..slugs import ANY_LANGUAGE, slugify
from . import reasons, workspace

VALUES = ("agent", "team", "task")
TEMPLATES = {"branch": "branch_template", "path": "path_template"}
_VALUE = re.compile(r"\{(\w+)\}")


def _part(value) -> str:
    # The same name may come decomposed (macOS file names): it must not give a second branch.
    # Underscores go from the ends too: of «_» alone nothing readable is left.
    return slugify(unicodedata.normalize("NFC", value or ""), ANY_LANGUAGE).strip("-_")


def _used(template: str) -> list[str]:
    return list(dict.fromkeys(_VALUE.findall(template)))


def check(field: str, template: str) -> None:
    """Refuse a template that could never give a name."""
    unknown = [name for name in _used(template) if name not in VALUES]
    sample = _VALUE.sub("x", template)
    if unknown or not _used(template) or "{" in sample or "}" in sample or sample != sample.strip():
        raise ValueError(reasons.text("template_values", values=", ".join("{%s}" % name for name in VALUES)))
    if not (workspace.valid_branch(sample) if field == "branch" else _relative(sample)):
        raise ValueError(reasons.text("template_unusable"))
    # A launch makes one folder. «{team}/{agent}» would be saved and never work.
    if field == "path" and _VALUE.search(re.sub(r"[^/\\]*[/\\]*$", "", template)):
        raise ValueError(reasons.text("template_folders_above"))


def _relative(path: str) -> bool:
    try:
        return bool(workspace.relative_directory(path))
    except workspace.InvalidWorkspace:
        return False


def suggest(settings, field: str, values: dict[str, str | None]) -> dict:
    """``{"name": …}`` for the preview and the launch alike, ``{"notice": …}`` when a value
    is missing, nothing without a template."""
    template = getattr(settings, TEMPLATES[field], None) if settings else None
    if not template:
        return {}
    parts = {name: _part(values.get(name)) for name in _used(template)}
    missing = [name for name, part in parts.items() if not part]
    if missing:
        notice = reasons.text("template_value_missing", values=", ".join("{%s}" % name for name in missing))
        return {"notice": notice, **reasons.named("notice", notice)}
    return {"name": _VALUE.sub(lambda found: parts[found[1]], template)}


def outside(settings, field: str, name: str) -> dict:
    """The notice for a typed name that the project's template would not give."""
    template = getattr(settings, TEMPLATES[field], None) if settings else None
    if not template or not name:
        return {}
    shape = "".join("[^/]+" if i % 2 else re.escape(text) for i, text in enumerate(_VALUE.split(template)))
    if re.fullmatch(shape, name):
        return {}
    notice = reasons.text("name_outside_template", template=template)
    return {"notice": notice, **reasons.named("notice", notice)}


def default_name(field: str, values: dict[str, str | None]) -> str:
    """Zero-config worktree branch and folder names when no project template is set."""
    team = _part(values.get("team")) or "team"
    leaf = _part(values.get("task")) or _part(values.get("agent")) or "work"
    return f"batch/{team}/{leaf}" if field == "branch" else f"{team}-{leaf}"


def fill(settings, request, values):
    """The launch's folder request with the names nobody typed, and what to say about each
    name. The preview and the launch both come here, so they agree on the name."""
    fields = {"worktree": ("branch", "path"), "directory": ("path",)}.get(request.type, ())
    said, used = {}, {}
    for field in fields:
        typed = getattr(request, field)
        if typed:
            about = outside(settings, field, typed)
        elif getattr(settings, TEMPLATES[field], None):
            about = suggest(settings, field, values)
        elif request.type == "worktree":
            about = {"name": default_name(field, values)}
        else:
            about = {}
        if about:
            said[field] = about
        if "name" in about:
            used[field] = about["name"]
    return request.model_copy(update=used), said, used
