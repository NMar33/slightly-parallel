"""What an agent does with a task: read it whole, start, note progress, park. The MCP tools ``task_read`` and
``task`` come here; a finished task goes through the report (routers/evidence.py)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from fastapi import HTTPException

from . import easylib, gitwork, msgdeliver, notelib, taskreview, taskteam, taskwork, writekeys
from .actors import identity_of
from .answers import not_found
from .clocktime import now, parse
from .csvio import read_rows, read_task_row
from .date_utils import now_iso
from .entities import ENTITIES, is_done
from .thinklib import marked, pending_marks

if TYPE_CHECKING:  # pragma: no cover
    from .db import ViewStore

Edit = Callable[[str, dict[str, Any], "ViewStore"], dict[str, Any]]     # The route's own update of a card.
START_ROLES = ("working", "coordinating", "reviewing")
QUIET_S = 24 * 3600     # A chat without a terminal that said nothing for a day has left its work.
FILES_SHOWN = 60
LIST_DEFAULT, LIST_MAX = 50, 500
LAYERS = ("agent", "my")
_LINE = ("id", "title", "project", "status", "lane", "tags", "part_of", "priority_queue", "effective_origin",
         "effective_human_attention", "subtasks_summary")


# -- reading ------------------------------------------------------------------------

def step_line(row: dict[str, Any]) -> dict[str, Any]:
    """One step or parent in a pack: enough to choose whether to read it."""
    state = row.get("agent_state") or {}
    return {"id": row["id"], "title": row["title"], "status": row["status"],
            "agent_status": state.get("agent_status") or "todo", "agent_substage": state.get("agent_substage") or ""}


def pack(store: "ViewStore", task_id: str) -> dict[str, Any]:
    """The Task Context Pack: everything a chat needs to go on with the task, each thing once."""
    from .tasklib import task_doc

    thread = taskreview.get_task_thread(store, task_id)
    row = read_task_row(store.data_root, task_id)
    if row is None:
        raise not_found("task", task_id)
    _, turns = task_doc(store, str(row.get("md_ref") or ""), row, task_id)
    every = read_rows(store.data_root / ENTITIES["task"].csv)
    parent = thread["part_of"]
    near = {parent, task_id} - {""}
    family: list[dict[str, Any]] = [dict(r) for r in every if r.get("id") == parent or r.get("id") != task_id and r.get("part_of") in near]
    taskreview.enrich_task_rows(store, family)
    card = thread["active_card"]
    if card:    # The thread says the same about the task itself.
        card = {key: value for key, value in card.items() if key not in thread and key != "entry_ids"}
    work = taskwork.task_work(store, task_id)
    return {
        "id": task_id, "title": thread["task_title"], "project": thread["project"], "turns": [t.as_dict() for t in turns],
        "part_of": next((step_line(r) for r in family if r["id"] == parent), None),
        "siblings": [step_line(r) for r in family if parent and r["part_of"] == parent],
        "subtasks": [step_line(r) for r in family if r["part_of"] == task_id],
        "subtasks_summary": thread["subtasks_summary"],
        "board": {"my": thread["status"], "agent": thread["agent_state"], "priority": thread["priority_queue"],
                  "lane": thread["lane"], "origin": thread["effective_origin"],
                  "human_attention": thread["effective_human_attention"], "easy": bool(row.get("easy_at")),
                  "think": marked(row), "auto_complexity": thread["auto_complexity"]},
        "participants": thread["participants"],
        "card": card, "answers": thread["item_comments"], "batches": thread["batch_slices"],
        "notes": [{key: note[key] for key in ("id", "title", "kind", "updated")}
                  for note in notelib.listing(store, task=task_id)["notes"]],
        "thread": thread["entries"],
        "work": {"files": [{key: f[key] for key in ("path", "lines_add", "lines_del", "committed")}
                           for f in work["files"][:FILES_SHOWN]],
                 "files_total": len(work["files"]), "commits": work["commit_list"]},
    }


def ready(row: dict[str, Any], think: bool) -> bool:
    """A card an agent may take now: the operator's with #easy, or an agent's own kind, that nobody works on."""
    state = row.get("agent_state") or {}
    return (not think and not is_done(row.get("status")) and not str(row.get("archived_at") or "").strip()
            and not row.get("easy_taken_by") and not any(one["active"] for one in row["participants"])
            and (not state.get("seq") or state["agent_status"] == "todo")
            and (bool(row.get("easy_at")) or row["effective_origin"] == "agent"))


def on_my_board(row: dict[str, Any]) -> bool:
    """An agent's internal card is not on the operator's board (fourD.ts, myMacroStageOf)."""
    return not (row["effective_origin"] == "agent" and row["effective_human_attention"] == "internal")


def board(store: "ViewStore", project: str, *, layer: str = "", status: str = "", priority: str = "",
          only_ready: bool = False, part_of: str = "", q: str = "", limit: int = LIST_DEFAULT) -> dict[str, Any]:
    """A slice of the board, one line a card. ``status`` is a column of the layer asked for."""
    from . import memberships
    from .entitylib import project_codes

    def same(code: str) -> str:
        return code.casefold() if fold else code

    fold = memberships.folds_case(store.data_root)
    wanted = same(project)
    pending = pending_marks(store)      # A #think typed in a chat counts before the card carries it.
    rows: list[dict[str, Any]] = [dict(r) for r in read_rows(store.data_root / ENTITIES["task"].csv)
            if wanted in (same(code) for code in (str(r.get("project") or ""), *project_codes(r.get("projects"))))
            and not str(r.get("archived_at") or "").strip()
            and (not part_of or r.get("part_of") == part_of)]
    taskreview.enrich_task_rows(store, rows)
    words = q.casefold().split()
    found = []
    for row in rows:
        state, think = row.get("agent_state") or {}, pending.get(row["id"], marked(row))
        column = (state.get("agent_status") or "todo") if layer == "agent" else str(row.get("status") or "")
        if status and column != status or not status and is_done(row.get("status")):
            continue
        if layer == "my" and not on_my_board(row):
            continue    # A filter narrows what the board shows and never adds to it.
        if priority and row["priority_queue"] != priority or only_ready and not ready(row, think):
            continue
        if words and not all(word in f"{row['id']} {row.get('title') or ''}".casefold() for word in words):
            continue
        found.append({**{key: row.get(key) for key in _LINE if row.get(key) not in (None, "")},
                      "agent_status": state.get("agent_status") or "todo", "agent_substage": state.get("agent_substage") or "",
                      "ball": state.get("ball") or "", "easy": bool(row.get("easy_at")), "think": think,
                      "working": [one["agent_id"] for one in row["participants"] if one["active"]]})
    found.sort(key=lambda row: row["priority_queue"])
    return {"project": project, "total": len(found), "tasks": found[:limit]}


# -- working ------------------------------------------------------------------------

def place_of(cwd: object) -> tuple[str, str]:
    """The Git copy and branch a folder belongs to, each "" when Git does not say."""
    folder = Path(cwd) if isinstance(cwd, str) and cwd else None
    if folder is None or not folder.is_dir():
        return "", ""
    top = gitwork.git(folder, "rev-parse", "--show-toplevel") or ""
    branch = gitwork.git(folder, "symbolic-ref", "--quiet", "--short", "HEAD") or "" if top else ""
    return top.strip(), branch.strip()


def gone(root: Path, agent: str) -> bool:
    """Whether this chat has left: no terminal, and not a word for a day."""
    meta = msgdeliver.chat_meta(root, agent)
    if meta is None:
        return True
    try:
        said = parse(str(meta.get("last_active") or ""))
    except ValueError:
        said = None
    return not msgdeliver.terminal_of(root, agent) and (said is None or (now() - said).total_seconds() > QUIET_S)


def waits_on_operator(ctx: dict[str, Any], *, but: str = "") -> bool:
    """An open question to the operator keeps the card on their desk, whoever works beside it. ``but``: a question
    of this agent is theirs to take back."""
    return any(e["entry_class"] == "decision" and e["status"] == "open" and e["kind"] != "delivery" and e["ball"] == "operator"
               and e["actor"] != (but or None)
               for e in taskreview._fold_task_entries(ctx["entry_rows"]))


def start(store: "ViewStore", task_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """``{role?, takeover?, cwd?}``: this chat works on the task from now on. Answers the pack."""
    agent, root = identity_of(body), store.data_root
    role = body.get("role") or "working"
    if role not in START_ROLES:
        raise HTTPException(422, f"role is one of: {', '.join(START_ROLES)}")
    takeover = body.get("takeover") or False
    if type(takeover) is not bool:
        raise HTTPException(422, "takeover is true or false")
    row = read_task_row(root, task_id, for_write=True)
    if row is None:
        raise not_found("task", task_id)
    if is_done(row.get("status")):
        raise HTTPException(409, f"{task_id} is done. The operator reopens it")
    worktree, branch = place_of(body.get("cwd"))
    model, effort = taskteam.runs_on(root, agent)
    held = taskreview._cached_read_rows(store, taskteam.PARTICIPANTS_CSV)
    left = {one["agent_id"] for one in taskteam.newest(r for r in held if r.get("task_id") == task_id)
            if one["agent_id"] != agent and gone(root, one["agent_id"])}
    claimed = str(row.get("easy_taken_by") or "")
    if claimed and claimed != agent and gone(root, claimed):
        left.add(claimed)
    if row.get("easy_at") and (why := easylib._unavailable(row, pending_marks(store).get(task_id))):
        raise HTTPException(409, f"{task_id} {why}")

    def joins(ctx: dict[str, Any]) -> tuple[list[taskteam.Change], str, dict[str, str]]:
        if waits_on_operator(ctx):
            raise HTTPException(409, f"{task_id} waits for the operator's answer. Their answer starts it again")
        claim: dict[str, str] = {}
        if ctx["task_row"].get("easy_at") and role != "reviewing":
            holds = str(ctx["task_row"].get("easy_taken_by") or "")
            if holds and holds != agent and not takeover and holds not in left:
                raise HTTPException(409, f"{task_id} is already taken by {holds}")
            if holds != agent:
                claim = {"easy_taken_at": now_iso(), "easy_taken_by": agent}
        others = [one for one in taskteam.newest(ctx["people_rows"]) if one["active"] == "yes" and one["agent_id"] != agent]
        before = [one for one in others if one["role"] == role and (takeover or one["agent_id"] in left)]
        mine = next((one for one in taskteam.newest(ctx["people_rows"]) if one["agent_id"] == agent), None)
        slot = mine["slot"] if mine else before[0]["slot"] if before else ""
        seat = {"role": role, "model": model, "effort": effort, "substage": "working" if role == "working" else "",
                "worktree": worktree or (before[0]["worktree"] if before else ""),
                "branch": branch or (before[0]["branch"] if before else "")}
        owner = str(ctx["base_state"].get("owner_agent") or "")
        stays = owner and owner != agent and any(one["agent_id"] == owner for one in others) and not before
        return ([*(taskteam.Change(one["agent_id"], one["slot"], {"active": "", "substage": ""}) for one in before),
                 taskteam.Change(agent, slot, seat)], owner if stays or role == "reviewing" and owner else agent, claim)

    request = {key: body[key] for key in ("agent_id", "request_id") if key in body}
    moved = taskreview.agent_move_task(store, task_id, {
        **request, "agent_status": "doing", "agent_substage": "working", "role": role if role != "reviewing" else None,
        "reason": "Took the task over" if takeover else "Started", "worktree": worktree or None, "branch": branch or None,
    }, people=joins)
    return {**pack(store, task_id), "op_id": moved["op_id"], **({"existing": True} if moved.get("existing") else {})}


def progress(store: "ViewStore", task_id: str, body: dict[str, Any], *, edit: Edit) -> dict[str, Any]:
    """``{note?, human_attention?, title?, description?, priority?}``: one milestone in the thread, the attention
    it asks for from now on, and the fields of a card this agent made. Whatever can refuse is asked first."""
    note, attention, agent = body.get("note"), body.get("human_attention"), identity_of(body)
    if note is not None and not isinstance(note, str):
        raise HTTPException(422, "note is text")
    fields = {key: body[key] for key in ("title", "description", "priority") if body.get(key) is not None}
    first, _, rest = (note or "").strip().partition("\n")
    if not (first or attention or fields):
        raise HTTPException(422, "send a note, human_attention, title, description or priority")
    if attention not in (None, *taskreview.HUMAN_ATTENTION_ORDER):
        raise HTTPException(422, f"human_attention is one of: {', '.join(taskreview.HUMAN_ATTENTION_ORDER)}")
    row: dict[str, Any] = dict(read_task_row(store.data_root, task_id, for_write=True) or {})
    if not row:
        raise not_found("task", task_id)
    if (first or attention) and str(row.get("archived_at") or "").strip():
        raise HTTPException(409, "the task is archived")
    if fields.get("title") == row.get("title"):
        fields.pop("title", None)     # A retry: the title may be set only once.
    if attention:
        taskreview.enrich_task_rows(store, [row])
        stands = row["effective_human_attention"]
        if taskreview.ATTENTION_RANK[attention] < taskreview.ATTENTION_RANK[stands]:
            raise HTTPException(422, f"human_attention is {stands}; an agent only raises it")
    if len(first) > taskreview.MAX_HEADLINE_CHARS:
        first, rest = first[:taskreview.MAX_HEADLINE_CHARS - 1] + "…", note or ""
    if len(rest.strip()) > taskreview.MAX_BODY_MD_CHARS:
        raise HTTPException(422, f"a note is at most {taskreview.MAX_BODY_MD_CHARS} characters: put the long part in a note "
                                 "(note_write) and name its id")
    request = {key: body[key] for key in ("agent_id", "request_id") if key in body}

    def written() -> dict[str, Any]:
        return taskreview.write_task_entry(store, task_id, {
            **request, "entry_class": "progress", "kind": "progress", "headline": first, "body_md": rest.strip(),
            **({"human_attention": attention} if attention else {})})

    answer: dict[str, Any] = {"task_id": task_id}
    if first and (key := writekeys.key(body, agent)) and taskreview._op_path(
            store.data_root, task_id, taskreview.op_id_for_key(key)).is_file():
        answer |= written()     # This ID was used: the same note goes on, another one is refused before the fields.
        first = ""
        attention = None
    if fields:
        edit(task_id, {"actor": agent, **fields}, store)
        answer["changed"] = sorted(fields)
    if first:
        return answer | written()
    if attention:
        return answer | taskreview.assess_task(
            store, task_id, {**request, "human_attention": attention, "comment": "Raised by the agent"})
    return answer


def park(store: "ViewStore", task_id: str, body: dict[str, Any], *, edit: Edit) -> dict[str, Any]:
    """``{reason, drop?}``: the work stops here. ``drop``: the agent's own card that is not needed goes away."""
    agent, drop = identity_of(body), body.get("drop") or False
    if type(drop) is not bool:
        raise HTTPException(422, "drop is true or false")
    row = read_task_row(store.data_root, task_id, for_write=True)
    if row is None:
        raise not_found("task", task_id)
    gone_already = str(row.get("status") or "") == taskteam.DROPPED and str(row.get("agent_id") or "") == agent
    if drop and not gone_already and not (row.get("status") == "agent" and row.get("agent_id") == agent):
        raise HTTPException(422, "drop is for a card you made in the `agent` column. Park this one without drop")

    def stops(ctx: dict[str, Any]) -> tuple[list[taskteam.Change], str, dict[str, str]]:
        if waits_on_operator(ctx, but=agent):
            raise HTTPException(409, f"{task_id} waits for the operator's answer to another agent")
        claimed = bool(ctx["task_row"].get("easy_taken_by"))
        return taskteam.leaving(ctx["people_rows"]), "", {"easy_taken_at": "", "easy_taken_by": ""} if claimed else {}

    request = {key: body[key] for key in ("agent_id", "request_id") if key in body}
    moved = taskreview.agent_move_task(store, task_id, {**request, "agent_status": "parked", "reason": body.get("reason")},
                                       people=stops)
    if drop and not gone_already:
        edit(task_id, {"actor": agent, "status": taskteam.DROPPED}, store)
    return {**moved, "dropped": drop}
