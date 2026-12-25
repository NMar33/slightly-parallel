"""Recognize a live Claude Code folder decision. Never select an answer."""

#: How each known wording of the question begins and what its explanation ends with. The second is
#: Claude Code 2.1.312's; both are asked by versions in use.
QUESTIONS = (
    ("Trust this folder?", "Files here can run code without asking. Learn more"),
    ("Quick safety check:", "Claude Code'll be able to read, edit, and execute files here. Security guide"),
)


def trust_footer(rows: list[str], header: int, limit: int) -> int | None:
    asked = next((end for start, end in QUESTIONS if rows[header].strip().startswith(start)), None)
    if asked is None or len(rows) - 1 - header > limit:
        return None
    lines = [line.strip() for line in rows[header + 1:] if line.strip()]
    if len(lines) < 5:
        return None
    first, second, footer = lines[-3:]
    if footer.lower() != "enter to confirm · esc to cancel":
        return None
    if (first, second) not in (("❯ No, exit", "Yes, I trust this folder"),
                               ("No, exit", "❯ Yes, I trust this folder")):
        return None
    return len(rows) - 1 if " ".join(lines[:-3]).endswith(asked) else None
