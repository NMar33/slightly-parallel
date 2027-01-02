"""The task tools an agent sees: ``task_read``, ``task`` and ``task_control``. Their shapes, their words, the guide and
the route each call goes to. mcp_args.py says which fields an op takes."""

from __future__ import annotations

from typing import Any
import urllib.parse

from . import mcp_args

SUMMARIES = {
    "task_read": "A slice of the board, or one task whole with its steps, participants, thread, open card and files.",
    "task": "Your work on a task: create, start, update, done, park.",
    "task_control": "Everything else about tasks: batch, propose, substage, after_done, evidence, due, commits, move, topic, story. op help lists the fields.",
}
TOOLS = tuple(SUMMARIES)
#: Hidden from a team's workers and critics, like team_control.
LEADS_ONLY = "task_control"

GUIDE = """# task_control

One tool for what `task` and `message` do not cover. `op` names the step. Its fields are flat.

| op | fields | what it does |
|---|---|---|
| `batch` | `stage`, `human_attention`, `title`, `task_ids`, `summary?`, `intro_md?`, `sections?` or `body_md?`, `project?` | Packs the open cards of one stage into a summary note on the operator's desk. `stage`: `to_launch`, `doing_blocked`, `to_accept`. A section is `{task_id, slice_md}`. |
| `propose` | `changes` | A numbered proposal of changes to the operator's board. Each is `{task, field, from, to, reason}`. Show it; only their next message with `#sudo` applies it. |
| `substage` | `id`, `substage`, `reason?` | `working`, `verifying` or `integrating`, for an agent outside a team. A team's messages move its cards themselves. |
| `after_done` | nothing, `proposals` or `numbers` | After `#done`. Without fields: what moved and what to report. `proposals`: at most three `{title, line}` next tasks to offer. `numbers`: the ones the operator chose, `[]` for none. |
| `evidence` | `id`, `items?` | After `#evidence`. Without `items`: the operator's instructions. With them: attaches the evidence. |
| `due` | `turn`, `changes` | After `#due` in this turn. Each change is `{id, due_date?, resurface_on?, resurface_every_days?}`. |
| `commits` | `id`, `shas` | Links commits of yours that have no `Task:` line. |
| `move` | `id`, `project` | Moves a task to another project you are in, at task level 3. |
| `topic` | `id`, `topic` | The entry point (`ep_…`) the task belongs to; `""` clears it. |
| `story` | `id`, `story`, `body`, `images?` | The text the operator asked for under `story` (`sr_…`). An image is `{title, data_base64, ext?}`. |
"""

_TEXT = {"type": "string"}
_TASK_ID = {"type": "string", "description": "the task, tk_…"}
_ATTENTION = {"type": "string", "enum": ["internal", "may_need", "critical"]}
_PRIORITY = {"type": "string", "enum": ["p1", "p2", "p3"]}


def _object(properties: dict[str, Any], *required: str, **more: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, **({"required": list(required)} if required else {}), **more}


def _list(items: dict[str, Any], description: str = "", **more: Any) -> dict[str, Any]:
    return {"type": "array", "items": items, **({"description": description} if description else {}), **more}


def _evidence_item(arch: dict[str, Any]) -> dict[str, Any]:
    types = sorted(t for group in (arch.get("groups") or {}).values() for t in group)
    return _object({
        "kind": {"type": "string", "enum": ["text", "image", "files", "change"]},
        "title": _TEXT,
        "body": {"type": "string", "description": "text: the markdown"},
        "data_base64": {"type": "string", "description": "image: the file"},
        "ext": {"type": "string", "enum": ["png", "jpg", "jpeg", "webp", "gif"]},
        "start_here": {"type": "string", "description": "files: the one file or file:Symbol to open first"},
        "paths": _list(_object({
            "path": _TEXT, "action": {"type": "string", "enum": ["created", "modified", "deleted", "renamed"]},
            "lines_add": {"type": "integer"}, "lines_del": {"type": "integer"},
            "importance": {"type": "integer", "description": "1-5"}, "blast_radius": {"type": "integer", "description": "1-10"},
            "test_coverage": {"type": "string", "enum": ["covered", "partial", "untested"]},
            "security_surface": {"type": "boolean"}, "why": {"type": "string", "description": "one sentence"},
        }, "path"), "files: one record per file touched"),
        "changes": _list(_object({
            "op": {"type": "string", "enum": arch.get("ops") or ["add", "change", "remove"]},
            "type": {"type": "string", "enum": types}, "name": _TEXT, "path": _list(_TEXT),
            "note": {"type": "string", "description": "one line"},
        }, "op", "type", "name"), "change: one record per thing that landed"),
    }, "kind", "title")


def definitions(arch: dict[str, Any], evidence_max: int) -> list[dict[str, Any]]:
    return [
        {"name": "task_read", "description": (
            "Without `id`: a slice of the board, one line a card. `ready: true` keeps the cards an agent may take now: "
            "the operator's with #easy and agents' own, never #think. With `id`: the task whole — the operator's words, "
            "its parent and steps, where it stands on both boards, who works on it, where and at which commit, the open "
            "card with the operator's answers, its notes, its thread and the files it touched. Read it before you go on "
            "with somebody's task."),
         "inputSchema": _object({
             "id": _TASK_ID,
             "layer": {"type": "string", "enum": ["agent", "my"],
                       "description": "whose board `status` is a column of: agent, or my for the operator's (default)"},
             "status": {"type": "string", "description": "a column of that board; without it, whatever is not done"},
             "priority": _PRIORITY, "ready": {"type": "boolean"},
             "part_of": {"type": "string", "description": "the steps of this task"},
             "q": {"type": "string", "description": "words of the title or the id"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "default 50"},
         })},
        {"name": "task", "description": (
            "Your work on a task, kept on the Agent board. The operator's board moves only by the operator.\n"
            "create {title, description?, priority?, human_attention?, part_of?, lane?, tags?}: a card of your own, for a "
            "real piece of work or a bug you can reproduce. `part_of` makes it a step of that task.\n"
            "start {id, role?, takeover?}: you work on it from now on; answers the task whole. `takeover` replaces who "
            "held it. #think tasks are refused.\n"
            "update {id, note?, human_attention?, title?, description?, priority?}: a milestone in the thread. Attention "
            "only goes up. Title, description and priority are for a card you made, or the title a #task-title notice "
            "asks for.\n"
            "done {id, summary, before_after?, evidence?, leftovers?, human_attention?}: hands it over. The operator's "
            "tasks and whatever needs them go to their desk; an internal card with a commit of its own closes itself.\n"
            "park {id, reason, drop?}: the work stops. `drop` also archives a card you made that is not needed.\n"
            "A question to the operator is message {to: \"operator\"}. In a team, team messages move the card for you."),
         "inputSchema": _object({
             "op": {"type": "string", "enum": list(mcp_args.TASK_OPS)},
             "id": _TASK_ID,
             "title": {"type": "string", "description": "at most 80 characters"},
             "description": {"type": "string", "description": "what is wrong or wanted, and where"},
             "priority": _PRIORITY, "human_attention": _ATTENTION,
             "part_of": {"type": "string", "description": "the task this one is a step of"},
             "lane": _TEXT, "tags": {"type": ["array", "string"], "items": _TEXT, "description": "at most three ag_… tags"},
             "role": {"type": "string", "enum": ["working", "coordinating", "reviewing"]},
             "takeover": {"type": "boolean"},
             "note": {"type": "string", "description": "the first line says it; the rest is detail"},
             "summary": {"type": "string", "description": "one line: what shipped"},
             "before_after": {"type": "object", "description": "{before, after} as text, or {images: [{slot, ref, caption?}]}"},
             "evidence": _list(_object({"label": _TEXT, "value": _TEXT,
                                        "kind": {"type": "string", "enum": ["commit", "test", "note", "file", "metric"]}},
                                       "label", "value"), "facts that prove it"),
             "leftovers": _list(_TEXT, "what is not done"),
             "reason": _TEXT, "drop": {"type": "boolean"},
         }, "op")},
        {"name": "task_control", "description": (
            f"{SUMMARIES['task_control']} `evidence` takes at most {evidence_max} items in one call; the same item "
            "sent twice is one item."),
         "inputSchema": _object({
             "op": {"type": "string", "enum": list(mcp_args.TASK_CONTROL_OPS)},
             "id": _TASK_ID,
             "stage": {"type": "string", "enum": ["to_launch", "doing_blocked", "to_accept"]},
             "human_attention": _ATTENTION, "title": _TEXT, "summary": _TEXT, "intro_md": _TEXT, "body_md": _TEXT,
             "sections": _list(_object({"task_id": _TEXT, "slice_md": _TEXT}, "task_id", "slice_md")),
             "task_ids": _list(_TEXT),
             "changes": _list({"type": "object"}, "propose and due: see help"),
             "substage": {"type": "string", "enum": ["working", "verifying", "integrating"]}, "reason": _TEXT,
             "proposals": _list(_object({"title": _TEXT, "line": _TEXT}, "title"), maxItems=3),
             "numbers": _list({"type": "integer"}),
             "items": _list(_evidence_item(arch)),
             "turn": {"type": "integer", "minimum": 1, "description": "the turn the #due notice names"},
             "shas": _list(_TEXT, "7 to 40 hex"),
             "topic": {"type": "string", "description": "ep_…"},
             "story": {"type": "string", "description": "the sr_… the operator gave"}, "body": _TEXT,
             "images": _list(_object({"title": _TEXT, "data_base64": _TEXT, "ext": _TEXT}, "title", "data_base64")),
         }, "op")},
    ]


# -- the calls ------------------------------------------------------------------------

def call(tr: Any, name: str, args: dict[str, Any]) -> Any:
    """``tr`` is the translator (mcp.Translator); the arguments are checked."""
    args = {key: value for key, value in args.items() if value is not None}
    if name == "task_read":
        return read(tr, args)
    op = args.pop("op")
    return _OPS[name, op](tr, args)


def _quoted(value: object) -> str:
    return urllib.parse.quote(str(value).strip(), safe="")


def read(tr: Any, args: dict[str, Any]) -> Any:
    if args.get("id"):
        got = tr.api.get(f"/api/tasks/{_quoted(args['id'])}/pack")
        tr._observe_memory({"kind": "bypass", "event_kind": "task_thread_detail", "target_ref": args["id"]})
        return got
    query = {key: value for key, value in args.items() if key not in ("id", "project", "ready")}
    if args.get("ready"):
        query["ready"] = "true"
    return tr.api.get("/api/tasks/board?" + urllib.parse.urlencode({"project": tr._target(args), **query}))


def _create(tr: Any, args: dict[str, Any]) -> Any:
    """The same write as write_entry {lens: "task"}."""
    top = {key: args.pop(key) for key in ("project", "request_id") if key in args}
    return tr._call_write_entry({"lens": "task", "fields": args, **top}, [])


def _write(tr: Any, args: dict[str, Any], path: str, **more: Any) -> Any:
    """One write on one task, kept under the caller's request_id."""
    who = tr.identity()
    body = {key: value for key, value in args.items() if key != "id"}
    return tr._post_intent(f"/api/tasks/{_quoted(args['id'])}/{path}", {"agent_id": who["agent_id"], **body, **more}, who)


def _done(tr: Any, args: dict[str, Any]) -> Any:
    who = tr.identity()
    body = {key: value for key, value in args.items() if key != "id"}
    return tr._post_intent(f"/api/tasks/{_quoted(args['id'])}/report", {"agent_id": who["agent_id"], **body}, who,
                           preserve_legacy=True)


def _post(tr: Any, args: dict[str, Any], path: str, **body: Any) -> Any:
    return tr.api.post(f"/api/tasks/{_quoted(args['id'])}/{path}", {"agent_id": tr.identity()["agent_id"], **body})


def _batch(tr: Any, args: dict[str, Any]) -> Any:
    who = tr.identity()
    if "project" in args:
        args["project"] = tr._target(args, who)
    return tr._post_intent("/api/control-center/batches", {"agent_id": who["agent_id"], **args}, who)


def _as_captured(tr: Any, path: str, body: dict[str, Any]) -> Any:
    """A write the operator's own message in this chat allows: the server reads that message."""
    return tr.api.post(path, {**tr._captured_identity(), **body})


def _after_done(tr: Any, args: dict[str, Any]) -> Any:
    agent = tr.identity()["agent_id"]
    if "numbers" in args:
        return tr.api.post("/api/next-tasks/make", {"agent_id": agent, "numbers": args["numbers"]})
    if args.get("proposals"):
        return tr.api.post("/api/done-tags", {"agent_id": agent, "proposals": args["proposals"]})
    return tr.api.get(f"/api/done-tags?agent_id={_quoted(agent)}")


def _evidence(tr: Any, args: dict[str, Any]) -> Any:
    if not args.get("items"):
        return tr.api.get(f"/api/tasks/{_quoted(args['id'])}/evidence/ask")
    return _post(tr, args, "evidence", items=args["items"])


_OPS: dict[tuple[str, str], Any] = {
    ("task", "create"): _create,
    ("task", "start"): lambda tr, args: _write(tr, args, "start", cwd=tr.cwd),
    ("task", "update"): lambda tr, args: _write(tr, args, "progress"),
    ("task", "done"): _done,
    ("task", "park"): lambda tr, args: _write(tr, args, "park"),
    ("task_control", "help"): lambda _tr, _args: GUIDE,
    ("task_control", "batch"): _batch,
    ("task_control", "propose"): lambda tr, args: _as_captured(tr, "/api/sudo/proposals", args),
    ("task_control", "substage"): lambda tr, args: _write(
        tr, {"id": args["id"], **({"request_id": args["request_id"]} if "request_id" in args else {})}, "agent-move",
        agent_status="doing", agent_substage=args["substage"], reason=args.get("reason") or f"Now {args['substage']}"),
    ("task_control", "after_done"): _after_done,
    ("task_control", "evidence"): _evidence,
    ("task_control", "due"): lambda tr, args: _as_captured(tr, "/api/tasks/due", args),
    ("task_control", "commits"): lambda tr, args: _post(
        tr, args, "commits", shas=[args["shas"]] if isinstance(args["shas"], str) else args["shas"]),
    ("task_control", "move"): lambda tr, args: _post(tr, args, "move", to=args["project"].strip()),
    ("task_control", "topic"): lambda tr, args: _post(tr, args, "topic", entrypoint_id=args["topic"]),
    ("task_control", "story"): lambda tr, args: _post(
        tr, args, "story", request_id=args["story"], body=args["body"], images=args.get("images") or []),
}
