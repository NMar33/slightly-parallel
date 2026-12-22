"""Structural checks for active Codex menus. Never act on the selected option."""

import re


_MCP_TITLE = re.compile(r'Allow the [\w.-]+ MCP server to run tool "[\w.-]+"\?')


def mcp_permission(screen, cursor, visible, selected):
    """Only the active, complete permission menu. Never copy tool arguments."""
    if "MCP" not in screen:
        return None
    lines = screen.split("\n")
    if not 0 <= cursor < len(lines):
        return None
    while lines and not visible(lines[-1]).strip():
        lines.pop()
    tail = [visible(line).strip() for line in lines[-16:]]
    if not tail or "enter to submit" not in tail[-1] or "esc to cancel" not in tail[-1]:
        return None
    header = max((i for i, line in enumerate(tail) if line == "Field 1/1"), default=-1)
    if header < 0 or cursor < len(lines) - len(tail) + header:
        return None
    body = tail[header + 1:-1]
    indices = [i for i, line in enumerate(body) if re.match(r"^(?:[›❯>]\s*)?\d+\.\s", line)]
    if len(indices) != 4 or any(row.startswith(("›", "❯", ">")) and not selected.match(row) for row in body):
        return None
    title = " ".join(body[:indices[0]])
    if not _MCP_TITLE.fullmatch(title):
        return None
    choices = [body[i] for i in indices]
    if sum(bool(selected.match(line)) for line in choices) != 1:
        return None
    labels = ("1. Allow", "2. Allow for this session", "3. Always allow", "4. Cancel")
    if all(line.lstrip("›❯> ").startswith(label) for line, label in zip(choices, labels, strict=True)):
        return "permission", title
    return None


def hook_review(rows, header, limit, selected):
    """Only the live review prompt, never the commands being reviewed."""
    if len(rows) - header > limit + 1 or rows[header].strip() != "Hooks need review":
        return False
    body = [line.strip() for line in rows[header + 1:] if line.strip()]
    if len(body) < 6 or body[-1] != "enter confirm · esc skip":
        return False
    options = body[2:-1]
    if sum(bool(selected.match(line)) for line in options) != 1:
        return False
    first = next((i for i, line in enumerate(options) if line.lstrip("›❯> ").startswith("1. ")), None)
    if first is None or not any(selected.match(line) for line in options[first:]):
        return False
    choices = " ".join(line.lstrip("›❯> ") for line in options[first:])
    return choices == "1. Review hooks 2. Trust all and continue 3. Continue without trusting (hooks won't run)"


def trust_menu(rows, header, limit, option, selected, is_header):
    """Skip wrapped explanation lines only when followed by the trust choices."""
    stop = min(len(rows), header + limit + 1)
    for i in range(header + 1, stop - 1):
        line = rows[i]
        if is_header(line.lower(), line):
            break
        if option.match(line):
            pair = rows[i:i + 2]
            if ("trust" in line.lower() and option.match(pair[1])
                    and any(selected.match(row) for row in pair)):
                return i
            break
        if not line.strip():
            if not option.match(rows[i + 1]):
                break
        elif not line.startswith("  ") or line.lstrip().startswith(("›", "❯", ">")):
            break
    return None
