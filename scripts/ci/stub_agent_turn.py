"""The shared response plan for the interactive CLI test's local models."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence

import re
from typing import Any

MARKER = re.compile(r"\bsp-stub-(hello|task-skill|task|decision|rule|done)(?: (tk_[0-9a-f]{8}))?\b")
TITLE = "Check the interactive stub task"
DECISION = "Use pytest for the interactive stub tests."
RULE = "Keep the interactive stub free of external requests."
REPLY = "Interactive stub turn completed."


def texts(value: Any) -> Iterator[str]:
    """Every string inside a part of a model request, in order."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from texts(item)


def last_turn(items: list[dict], starts: Callable[[str], object]) -> tuple[str, list[str], list[dict]]:
    """The last prompt ``starts`` accepts, with the tool answers and the content blocks after it. Both CLIs' formats."""
    outputs: list[str] = []
    blocks: list[dict] = []
    for item in reversed(items):
        content = item.get("content")
        parts = [part for part in content if isinstance(part, dict)] if isinstance(content, list) else []
        results = [part.get("content") for part in parts if part.get("type") == "tool_result"]
        if item.get("type") == "function_call_output":
            results = [item.get("output")]
        if not results and item.get("role") == "user" and starts(said := "\n".join(texts(content))):
            return said, outputs, blocks
        outputs[:0] = ["\n".join(texts(result)) for result in results]
        blocks.extend(parts)
    return "", outputs, blocks


def named(tools: Sequence[str | None], suffix: str) -> str | None:
    """The tool of an MCP server by its own name: each CLI puts its prefix before it."""
    return next((name for name in tools if name and name.endswith("_" + suffix)), None)


def choose(items: list[dict], tools: Sequence[str | None]) -> tuple[str, dict] | None:
    """Call a real MCP tool once, optionally load a skill, then acknowledge the turn."""
    said, returned, blocks = last_turn(items, MARKER.search)
    if not (match := MARKER.search(said)):
        return None
    action, task = match.groups()
    if returned:
        if action != "task-skill" or "skill" not in tools:
            return None
        calls = {part["id"]: part.get("name", "") for part in blocks if part.get("type") == "tool_use" and part.get("id")}
        if "skill" not in calls.values() and any(
            part.get("type") == "tool_result" and not part.get("is_error")
            and calls.get(part.get("tool_use_id"), "").endswith("_write_entry")
            for part in blocks
        ):
            return "skill", {"name": "write-a-task"}
        return None
    if action in {"task", "task-skill"}:
        suffix, arguments = "write_entry", {"lens": "task", "fields": {
            "title": TITLE, "description": TITLE, "tags": ["ag_followup"],
        }}
    elif action == "decision":
        suffix, arguments = "write_entry", {"lens": "decision", "fields": {"decision": DECISION}}
    elif action == "done" and task:
        suffix, arguments = "task_control", {"op": "after_done"}
    else:
        return None  # the operator's rule is written by the capture hook
    name = named(tools, suffix)
    return (name, arguments) if name else None
