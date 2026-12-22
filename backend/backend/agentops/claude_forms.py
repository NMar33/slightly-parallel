"""Recognize a live Claude Code folder decision. Never select an answer."""


def trust_footer(rows: list[str], header: int, limit: int) -> int | None:
    if rows[header].strip() != "Trust this folder?":
        return None
    if len(rows) - 1 - header > limit:
        return None
    lines = [line.strip() for line in rows[header + 1:] if line.strip()]
    if len(lines) < 5:
        return None
    first, second, footer = lines[-3:]
    if footer != "enter to confirm · esc to cancel":
        return None
    if (first, second) not in (("❯ No, exit", "Yes, I trust this folder"),
                               ("No, exit", "❯ Yes, I trust this folder")):
        return None
    explanation = " ".join(lines[1:-3])
    return len(rows) - 1 if explanation.endswith("Files here can run code without asking. Learn more") else None
