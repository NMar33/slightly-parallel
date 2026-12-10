"""The agent-done loop: reports, evidence, and the operator's prompts.

Task status belongs to the operator. What an agent may do when it thinks
a task is finished is *say so*:

    POST /api/tasks/{id}/report {agent_id, summary}

The server records the opinion (a stamp on the task + a row in the event
history), moves the card to **review** only when the task opts in
(``auto_manage`` — set from the task window), and answers with whether
evidence is wanted. When it is (``evidence_required``), the response
carries the operator's evidence prompt verbatim, and the agent follows
up with:

    POST /api/tasks/{id}/evidence {agent_id, items: [...]}

Items are text (markdown) or images (base64; written under
``task_evidence/<task_id>/`` at the data root, indexed in
``task_evidence.csv``). The prompts themselves are the operator's —
named, editable, stored in ``evidence_prompts.json`` so every browser
and agent reads the same ones.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import time
from pathlib import Path
from time import localtime
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from fastapi.responses import FileResponse

from .. import backup, evidence_items, gitwork, limits, story_images, taskevents, taskretry, taskwork, writepackages
from ..csvio import append_if_absent, read_rows, rewrite_rows
from ..db import ViewStore
from ..docs_md import resolve_under
from ..entities import COMMIT_LINK_COLUMNS, TASK_EVENT_COLUMNS, TASK_EVIDENCE_COLUMNS, TASK_EVIDENCE_KINDS, is_done
from ..file_safety import acquire_flock, atomic_write, edit_json, safe_read_json
from ..hookshared import sync_directory
from ..refusals import Reasons
from .deps import create_answer, get_store, identity_of, not_found, operator_only

router = APIRouter()
log = logging.getLogger(__name__)

PROMPTS_FILE = "evidence_prompts.json"
EVIDENCE_DIR = "task_evidence"
MAX_ITEMS = 8
MAX_TEXT = limits.MAX_TEXT
# One number for both doors: the story tool already took 12 MB, and a
# screenshot it accepts must not be refused here (limits.py).
MAX_IMAGE_BYTES = limits.MAX_IMAGE_BYTES
IMAGE_EXTS = story_images.IMAGE_EXTS
MAX_PROMPTS = 50
# A file the agent did not list is shown as missed only from this many changed lines.
MISSING_MIN_LINES = 20

DEFAULT_PROMPT = {
    "id": "default",
    "name": "Prove it, briefly",
    "text": (
        "Prove that what the task asked for now works, in 1–3 items, each "
        "with a one-line title saying what it shows. Pick what fits: a visual "
        "change → before/after screenshots if you can render the page; an API "
        "or backend change → the request and the response; a bugfix → the "
        "failing case, now passing; anything else → the one test that covers "
        "this change, not the whole suite. Text is markdown, each item under "
        "a screenful. End with one line: what you did not verify."
    ),
}


# ---------------------------------------------------------------------------
# The prompt store — named, editable, shared
# ---------------------------------------------------------------------------


# Earlier built-in texts. A saved "default" that still reads as one of these
# was never edited, so it follows the built-in text; one the operator changed
# is theirs and stays as written.
PREVIOUS_DEFAULT_TEXTS: tuple[str, ...] = (
    "Prove the work in 1–3 evidence items, each with a one-line title "
    "saying what it shows. Pick what fits: a visual change → before/after "
    "screenshots if you can render the page; an API or backend change → "
    "the request and response, or the test output; an architecture "
    "change → what the shape was and what it is now; a bugfix → the "
    "failing case, now passing. Text items are markdown; keep each "
    "under a screenful.",
)


def _load_prompts(store: ViewStore) -> dict:
    path = store.data_root / PROMPTS_FILE
    data = None
    if path.exists():
        try:
            data = safe_read_json(path)
        except (OSError, ValueError):
            data = None
    return _clean_prompts(data)


def _clean_prompts(data: Any) -> dict:
    """The stored document, made whole: the built-in prompt is always
    there, an unknown default falls back to it."""
    if not isinstance(data, dict) or not isinstance(data.get("prompts"), list):
        data = {"default_id": DEFAULT_PROMPT["id"], "prompts": [dict(DEFAULT_PROMPT)]}
    prompts = [
        p for p in data["prompts"]
        if isinstance(p, dict) and p.get("id") and p.get("name") and p.get("text")
    ]
    if not any(p["id"] == "default" for p in prompts):
        prompts.insert(0, dict(DEFAULT_PROMPT))
    for p in prompts:
        if p["id"] == "default" and p["text"] in PREVIOUS_DEFAULT_TEXTS:
            p["text"] = DEFAULT_PROMPT["text"]
    default_id = str(data.get("default_id") or "default")
    if not any(p["id"] == default_id for p in prompts):
        default_id = "default"
    return {"default_id": default_id, "prompts": prompts}


# What the server adds under the operator's prompt, whichever prompt it is:
# the account of the work itself. Kept apart from the prompt, which stays the
# operator's text verbatim. Setting `evidence.work_items` turns it off.
EVIDENCE_EXTRA = (
    "Also say what the task touched and what it did, as two more items: one "
    "`files` item (call task_work first and judge that list: path, action, "
    "importance 1-5, why in one sentence, and `start_here`, the file to open "
    "first) and one `change` item (what landed: op, type, name, path, one-line "
    "note). Keep both short: up to seven files that matter, not every file."
)


def _ask(store: ViewStore, task: dict) -> tuple[str, str, str]:
    """(prompt id, the operator's prompt verbatim, the server's addition).

    One place for both ways in: a done-report on a task with evidence on,
    and `#evidence` typed by the operator. The same instructions either way.
    """
    from .. import app_settings

    prompt_id, prompt = _prompt_text(store, str(task.get("evidence_prompt") or ""))
    wants_work = bool(app_settings.load(store.data_root).get("evidence.work_items", True))
    return prompt_id, prompt, EVIDENCE_EXTRA if wants_work else ""


def _edit_prompts(store: ViewStore, change) -> dict:
    """Read-modify-write evidence_prompts.json under one lock
    (file_safety.edit_json) — two saves at once kept both prompts."""
    def apply(raw: dict) -> dict:
        data = _clean_prompts(raw)
        change(data)
        return data

    return edit_json(store.data_root / PROMPTS_FILE, apply)


def _prompt_text(store: ViewStore, prompt_id: str) -> tuple[str, str]:
    """Resolve a prompt id (empty = default) to (id, text)."""
    data = _load_prompts(store)
    wanted = prompt_id or data["default_id"]
    for p in data["prompts"]:
        if p["id"] == wanted:
            return p["id"], p["text"]
    fallback = next(p for p in data["prompts"] if p["id"] == data["default_id"])
    return fallback["id"], fallback["text"]


@router.get("/api/evidence-prompts")
def evidence_prompts(store: ViewStore = Depends(get_store)) -> dict:
    return _load_prompts(store)


@router.post("/api/evidence-prompts", status_code=200)
def evidence_prompts_save(
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Create or update one named prompt. ``{name, text, id?}`` — no id
    creates a new one; ``make_default: true`` also selects it."""
    operator_only(body, "the evidence prompts")
    name = str(body.get("name") or "").strip()
    text = str(body.get("text") or "").strip()
    if not name or not text:
        raise HTTPException(status_code=422, detail="a prompt needs a name and a text")
    if len(name) > 60 or len(text) > 4000:
        raise HTTPException(status_code=422, detail="the name takes up to 60 characters and the text up to 4000")
    pid = str(body.get("id") or "").strip()

    def change(data: dict) -> None:
        nonlocal pid
        if pid:
            target = next((p for p in data["prompts"] if p["id"] == pid), None)
            if target is None:
                raise not_found("prompt", pid)
            target["name"], target["text"] = name, text
        else:
            if len(data["prompts"]) >= MAX_PROMPTS:
                raise HTTPException(status_code=422, detail=f"at most {MAX_PROMPTS} prompts")
            pid = "ep_" + hashlib.sha256(f"{name}{time.time()}".encode()).hexdigest()[:8]
            data["prompts"].append({"id": pid, "name": name, "text": text})
        if body.get("make_default"):
            data["default_id"] = pid

    data = _edit_prompts(store, change)
    return {**data, "saved": pid, "warnings": []}


@router.post("/api/evidence-prompts/{prompt_id}/delete")
def evidence_prompts_delete(
    prompt_id: str,
    body: dict = Body(default={}),
    store: ViewStore = Depends(get_store),
) -> dict:
    operator_only(body, "the evidence prompts")
    if prompt_id == "default":
        raise HTTPException(status_code=409, detail="the built-in prompt stays")
    def change(data: dict) -> None:
        before = len(data["prompts"])
        data["prompts"] = [p for p in data["prompts"] if p["id"] != prompt_id]
        if len(data["prompts"]) == before:
            raise not_found("prompt", prompt_id)
        if data["default_id"] == prompt_id:
            data["default_id"] = "default"

    return _edit_prompts(store, change)


# ---------------------------------------------------------------------------
# The report — an agent's opinion, and maybe a move
# ---------------------------------------------------------------------------


def _task(store: ViewStore, task_id: str) -> dict:
    row = store.query_one("SELECT * FROM tasks_mutual WHERE id = ?", (task_id,))
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"task not found: {task_id} — check the id in the [slightly-parallel] notice, "
                "or list the board with the MCP tool tasks."
            ),
        )
    return row


_HANDOVER_SECTIONS = (
    ("done", "What was done"),
    ("not_promised", "Not promised"),
    ("evidence", "Evidence"),
    ("questions", "Questions"),
)


def _handover_sections(body: dict, summary: str, why: Reasons) -> dict[str, str]:
    raw = body.get("handover", {})
    fields = dict(_HANDOVER_SECTIONS)
    if not isinstance(raw, dict) or any(k not in fields or not isinstance(v, str) for k, v in raw.items()):
        why.add("handover takes text in done, not_promised, evidence and questions", code="shape", field="handover")
        return {}
    if sum(len(v) for v in raw.values()) > 32_000:
        why.add("handover is at most 32000 characters", code="length", field="handover")
    return {key: str(raw.get(key) or (summary if key == "done" else "")).strip() for key in fields}


def _write_handover(store: ViewStore, task: dict[str, str], agent: str, sections: dict[str, str], *,
                    request_key: str = "") -> tuple[str, str]:
    from .. import chatstore, notelib, writekeys
    from ..actors import is_agent

    project = str(task.get("project") or "")
    if not is_agent(agent) or not chatstore.is_code(project) or not (store.data_root / "projects" / project).is_dir():
        return "", ""
    title = " ".join(str(task.get("title") or task["id"]).split())[:notelib.TITLE_MAX]
    text = f"# {title}"
    for key, heading in _HANDOVER_SECTIONS:
        content = sections[key].replace("\r\n", "\n").replace("\r", "\n")
        # The four section markers belong to the report format.
        content = re.sub(r"(?m)^##(?=\s)", "###", content)
        text += f"\n\n## {heading}\n\n{content}"
    text = text.rstrip()
    def same_report(row: dict[str, str]) -> bool:
        return (not row.get("archived_at") and row.get("project") == project and row.get("task_id") == task["id"]
                and row.get("agent_id") == agent and notelib.kind_of(row) == "report")

    note_id = str(task.get("handover_note_id") or "")
    old = notelib.row_of(store, note_id)
    body = {"agent_id": agent, "project": project, "kind": "report", "task_id": task["id"], "text": text}
    if request_key:
        body["request_id"] = "task_report:" + writekeys.digest([task["id"], request_key])
    if old and same_report(old):
        if notelib.text_of(store, old) == text:
            return note_id, str(len(notelib.versions_of(store, note_id)) or 1)
        body["id"] = note_id
    else:
        # A first report can write its note before the tasks CSV replacement
        # fails. Reuse that exact draft when the same report is retried.
        for draft in reversed(notelib.all_rows(store)):
            if same_report(draft) and notelib.text_of(store, draft) == text:
                return draft["id"], str(len(notelib.versions_of(store, draft["id"])) or 1)
    try:
        written = notelib.write(store, body, report_for=task["id"])
        return written["id"], str(written["version"])
    except notelib.NoteRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/api/tasks/{task_id}/report", status_code=200)
def task_report(
    task_id: str,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    """An agent reports the task done, in its opinion. Never the verdict:
    with ``auto_manage`` the card moves to *review*; without it only the
    badge appears. The response says whether evidence is wanted and, when
    it is, carries the operator's instructions."""
    from ..taskevents import append_history, events_for
    from .tasks_extra import after_status_change
    from ..entities import ENTITIES

    # A missing task is the only reason; the others come together
    # (tk_90c1ba5f): who reports, the think mark, then the summary. An
    # archived task is refused in mutate, on the file under the lock: the
    # view read here can be a moment behind an un-archive.
    task = _task(store, task_id)
    agent_id = identity_of(body)
    why = Reasons()
    if not agent_id:
        why.add("agent_id is required", code="identity", field="agent_id")
    # A report is the agent saying the task is done: not on a think task.
    from .. import thinklib
    why.add_pair(thinklib.reason(store, task_id, agent_id, "reporting it done"), code="think")
    if body.get("summary") is not None and not isinstance(body.get("summary"), str):
        why.add("summary is one line of text", code="shape", field="summary")
    summary = str(body.get("summary") or "").strip()
    if len(summary) > 500:
        why.add("summary is at most 500 characters", code="length", field="summary")
    sections = _handover_sections(body, summary, why)
    why.raise_if_any()

    from .. import writekeys

    ent = ENTITIES["task"]
    key = writekeys.key(body, agent_id)
    payload = taskretry.fingerprint(agent_id, summary, *sections.values())
    fingerprint = f"request:{key}" if key else payload
    automatic = bool(key) and body.get(writekeys.AUTOMATIC) is True
    receipt: taskretry.Receipt | None = None
    history_key = fingerprint
    replayed = False
    # Decided on the row as it is under the lock, not on the view read a
    # moment ago: the operator may have moved or archived the card since.
    seen = {"auto": False, "old": "", "moves": False, "handover_note_id": ""}

    def mutate(rows: list[dict[str, str]]) -> bool:
        nonlocal receipt, replayed, history_key
        target = next((r for r in rows if r.get("id") == task_id), None)
        if target is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"task not found in tasks.csv: {task_id} — list the board with "
                    "the MCP tool tasks and report the one you meant."
                ),
            )
        if str(target.get("archived_at") or ""):
            raise HTTPException(status_code=409, detail="the task is archived")
        auto = str(target.get("auto_manage") or "") == "yes"
        old_status = str(target.get("status") or "")
        seen.update(auto=auto, old=old_status)
        accepted_at = taskretry.now_ns()
        receipts = taskretry.recent(target.get("report_receipts", ""), accepted_at, keep_prefix="request:")
        receipt = receipts.get(fingerprint)
        if receipt is not None:
            saved_payload, _, saved_history = receipt.document_patch.partition(":")
            if key and saved_payload != payload:
                raise writekeys.conflict()
            history_key = saved_history or fingerprint
            replayed = True
            seen["handover_note_id"] = receipt.result
            return False
        if automatic and (prior := receipts.get(payload)) is not None:
            history_key = prior.document_patch.partition(":")[2] or payload
            receipt = receipts[fingerprint] = prior._replace(document_patch=f"{payload}:{history_key}")
            replayed = True
            seen["handover_note_id"] = receipt.result
            target["report_receipts"] = taskretry.dump(receipts)
            return True

        changes = [("agent_report", "", summary or "done")]
        side_events: list[tuple[str, str, list[tuple[str, str, str]]]] = []
        now = time.strftime("%Y-%m-%dT%H:%M:%S", localtime(accepted_at // 10**9))
        moves = auto and not is_done(old_status) and old_status.lower() != "review"
        seen["moves"] = moves
        target["agent_done_at"] = now
        target["agent_done_by"] = agent_id
        target["agent_done_note"] = summary
        note_id, version = _write_handover(store, target, agent_id, sections, request_key=key)
        target["handover_note_id"] = note_id
        target["handover_note_version"] = version
        seen["handover_note_id"] = note_id
        if moves:
            target["status"] = "review"
            target["agent_moved_at"] = now
            changes.append(("status", old_status, "review"))
            changes.append(("agent_moved_at", "", now))
            # A card leaving its column advances its stack, whoever moved it.
            after_status_change(store, rows, target, old_status, changes, deferred=side_events)
        history = [event for batch in side_events for event in events_for(*batch)]
        history.extend(events_for(task_id, agent_id, changes))
        receipt = receipts[fingerprint] = taskretry.Receipt(accepted_at, note_id, history, payload if key else "")
        if automatic:
            receipts[payload] = receipt._replace(document_patch=f"{payload}:{fingerprint}")
        target["report_receipts"] = taskretry.dump(receipts)
        return True

    rewrite_rows(store.data_root / ent.csv, ent.columns, mutate)
    if receipt is not None:
        append_history(store, receipt.events, receipt=(history_key, receipt.at))
    store.rebuild()
    auto, old_status, moves = seen["auto"], seen["old"], seen["moves"]

    wants_evidence = str(task.get("evidence_required") or "") == "yes"
    prompt_id, prompt, extra = _ask(store, task) if wants_evidence else ("", "", "")
    return {
        "task_id": task_id,
        "recorded": True,
        **({"existing": True} if key and replayed else {}),
        "handover_note_id": seen["handover_note_id"],
        "moved": moves,
        "status": "review" if moves else old_status,
        "auto_manage": auto,
        "evidence": wants_evidence,
        "evidence_prompt": prompt,
        "evidence_prompt_id": prompt_id,
        "evidence_extra": extra,
        "next": (
            f"MCP tool task_evidence {{id: \"{task_id}\", items}} — follow "
            "evidence_prompt, then evidence_extra."
        ) if wants_evidence else "",
    }


# ---------------------------------------------------------------------------
# Evidence — text and images, indexed per task
# ---------------------------------------------------------------------------


def _checked_item(i: int, item: Any) -> tuple[str, str, str, str, bytes | None]:
    """One evidence item ready to store, or an HTTPException naming its fault."""
    if not isinstance(item, dict):
        raise HTTPException(status_code=422, detail=f"item {i}: not an object")
    kind = str(item.get("kind") or "").strip()
    title = str(item.get("title") or "").strip()[:limits.MAX_TITLE]
    if kind not in TASK_EVIDENCE_KINDS:
        raise HTTPException(
            status_code=422,
            detail=f"item {i}: kind must be one of {', '.join(TASK_EVIDENCE_KINDS)}",
        )
    if kind in ("files", "change"):
        # What was touched and what was done: structured, in the words
        # the file entry and the architecture form already use. Stored
        # as JSON in the same column that holds a note or a file path.
        try:
            payload = (
                evidence_items.clean_files(item) if kind == "files"
                else evidence_items.clean_changes(item)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"item {i}: {exc}")
        return (kind, title, "", evidence_items.dump(payload), None)
    if kind == "text":
        text = str(item.get("body") or "").strip()
        if not text:
            raise HTTPException(status_code=422, detail=f"item {i}: text body is empty")
        if len(text) > MAX_TEXT:
            raise HTTPException(status_code=422, detail=f"item {i}: text is at most {MAX_TEXT} characters")
        return (kind, title, "", text, None)
    ext, raw = story_images.checked_image(item, f"item {i}")
    digest = hashlib.sha256(raw).hexdigest()
    return (kind, title, ext, digest, raw)


def _evidence_lock(store: ViewStore, task_id: str) -> Path:
    name = hashlib.sha256(task_id.encode()).hexdigest()
    return store.data_root / "write_requests" / "task_evidence" / f"{name}.lock"


def _evidence_pending(store: ViewStore, task_id: str) -> Path:
    return store.data_root / EVIDENCE_DIR / task_id / ".pending-evidence"


def _clear_projected_evidence(pending: Path) -> None:
    for discarded in pending.parent.glob(f".sp-write-stage-{pending.name}-projected-*"):
        if not discarded.is_symlink():
            shutil.rmtree(discarded)


def _complete_evidence_write(store: ViewStore, pending: Path) -> bool:
    _clear_projected_evidence(pending)
    if not pending.is_dir():
        return False
    receipt = safe_read_json(pending / "manifest.json")
    task_id = pending.parent.name
    event = dict(zip(TASK_EVENT_COLUMNS, receipt["event"], strict=True))
    if receipt["version"] != 1 or event["task_id"] != task_id:
        raise ValueError("invalid evidence package")
    event_id = event["event_id"]
    if not re.fullmatch(r"ev_[0-9a-f]{10}", event_id):
        raise ValueError("invalid evidence history ID")
    recorded = next((row for row in read_rows(store.data_root / "task_events.csv")
                     if row.get("event_id") == event_id), None)
    if recorded is not None and recorded != event:
        raise ValueError("evidence history changed before recovery")

    if recorded is None:
        planned = receipt["rows"]
        for row in planned:
            if row["task_id"] != task_id or not re.fullmatch(r"tev_[0-9a-f]{10}", row["id"]):
                raise ValueError("invalid item in evidence package")
            if row["kind"] == "image":
                name = Path(row["body"]).name
                if row["body"] != f"{EVIDENCE_DIR}/{task_id}/{name}" or Path(name).stem != row["id"]:
                    raise ValueError("invalid evidence image path")
                raw = (pending / name).read_bytes()
                if hashlib.sha256(raw).hexdigest() != receipt["images"][name]:
                    raise ValueError("an evidence package image changed")
                destination = pending.parent / name
                if destination.exists() and destination.read_bytes() != raw:
                    raise ValueError("a published evidence image changed")
                if not destination.exists():
                    atomic_write(destination, raw, mode=0o600)

        def add_missing(rows: list[dict[str, str]]) -> bool:
            known = {row["id"]: row for row in rows}
            missing = []
            for row in planned:
                existing = known.get(row["id"])
                if existing is None:
                    missing.append(row)
                elif any(existing.get(key) != value for key, value in row.items()):
                    raise ValueError("a published evidence row changed")
            rows.extend(missing)
            return bool(missing)

        rewrite_rows(store.data_root / "task_evidence.csv", TASK_EVIDENCE_COLUMNS, add_missing)
        taskevents.append_prepared_history(store, [receipt["event"]])

    archive = pending.parent / ".evidence-history"
    archive.mkdir(mode=0o700, exist_ok=True)
    history = archive / event_id
    if not history.exists():
        writepackages.publish(history, {
            "version": 1, "event": receipt["event"],
            "items": [{"id": row["id"], "kind": row["kind"]} for row in receipt["rows"]],
        }, {})
    # The accepted rows, images and event are now live. Move the temporary
    # payload out of the recovery path in one step before removing its files.
    discarded = pending.with_name(f".sp-write-stage-{pending.name}-projected-{event_id}")
    os.rename(pending, discarded)
    sync_directory(pending.parent)
    shutil.rmtree(discarded)
    return True


def resume_evidence_writes(store: ViewStore) -> bool:
    changed = False
    directory = store.data_root / EVIDENCE_DIR
    folders = {path.parent for pattern in ("*/.pending-evidence", "*/.sp-write-stage-.pending-evidence-projected-*")
               for path in directory.glob(pattern)}
    for folder in sorted(folders):
        task_id = folder.name
        try:
            with backup.BUSY, acquire_flock(_evidence_lock(store, task_id), mode="a"):
                changed = _complete_evidence_write(store, _evidence_pending(store, task_id)) or changed
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("a published evidence package needs review")
    return changed


@router.post("/api/tasks/{task_id}/evidence", status_code=201)
def evidence_add(
    task_id: str,
    response: Response,
    body: dict = Body(...),
    store: ViewStore = Depends(get_store),
) -> dict:
    task = _task(store, task_id)
    agent_id = identity_of(body)
    items = body.get("items")
    if not agent_id:
        raise HTTPException(status_code=422, detail="agent_id is required")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=422, detail="items must be a non-empty list")
    if len(items) > MAX_ITEMS:
        raise HTTPException(status_code=422, detail=f"at most {MAX_ITEMS} items per post")
    now = time.strftime("%Y-%m-%dT%H:%M:%S")

    # Every item is checked before anything is written: a bad second item
    # must not leave the first on disk, and a retry after a 422 must not
    # add it twice. The id is the content, so the same item posted again
    # is the same row. Every bad item is named, its first fault each.
    checked: list[tuple[str, str, str, str, bytes | None]] = []
    why = Reasons()
    for i, item in enumerate(items):
        try:
            checked.append(_checked_item(i, item))
        except HTTPException as exc:
            why.add(str(exc.detail), code="item", field=f"items[{i}]")
        except ValueError as exc:      # an image (story_images.checked_image)
            why.add(str(exc), code="item", field=f"items[{i}]")
    why.raise_if_any()

    saved = []
    pending_path = _evidence_pending(store, task_id)
    try:
        with backup.BUSY, acquire_flock(_evidence_lock(store, task_id), mode="a"):
            _complete_evidence_write(store, pending_path)
            known = {
                str(r.get("id") or "")
                for r in read_rows(store.data_root / "task_evidence.csv")
                if str(r.get("task_id") or "") == task_id
            }
            rows = []
            images: dict[str, bytes] = {}
            for kind, title, ext, text_or_digest, raw in checked:
                digest = text_or_digest if raw is not None else hashlib.sha256(text_or_digest.encode("utf-8")).hexdigest()
                eid = "tev_" + hashlib.sha256(f"{task_id}|{agent_id}|{kind}|{title}|{digest}".encode()).hexdigest()[:10]
                if eid in known:
                    saved.append({"id": eid, "kind": kind, "title": title, "existing": True})
                    continue
                stored = text_or_digest
                if raw is not None:
                    stored = f"{EVIDENCE_DIR}/{task_id}/{eid}.{ext}"
                    images[Path(stored).name] = raw
                rows.append({
                    "id": eid, "task_id": task_id,
                    "project": str(task.get("project") or ""),
                    "agent_id": agent_id, "created_at": now,
                    "kind": kind, "title": title, "body": stored,
                })
                known.add(eid)
                saved.append({"id": eid, "kind": kind, "title": title})
            if rows:
                seed = f"{task_id}:{agent_id}:{time.time_ns()}".encode()
                event_id = "ev_" + hashlib.sha256(seed).hexdigest()[:10]
                receipt = {
                    "version": 1, "rows": rows,
                    "event": [event_id, task_id, now, agent_id, "evidence", "", f"{len(rows)} item(s)"],
                    "images": {name: hashlib.sha256(raw).hexdigest() for name, raw in images.items()},
                }
                writepackages.publish(pending_path, receipt, images)
                _complete_evidence_write(store, pending_path)
    finally:
        # Whatever landed is in the view, never half on disk and half unseen.
        store.rebuild()
    # The one rule for a repeated create: nothing new written → 200 and
    # `existing: true`; something written → 201.
    repeat = bool(saved) and all(s.get("existing") for s in saved)
    return create_answer({"task_id": task_id, "saved": saved}, response, existing=repeat)


@router.get("/api/tasks/evidence/summary")
def evidence_summary(
    project: str,
    store: ViewStore = Depends(get_store),
) -> dict:
    """How many evidence items each task of a project holds — the count
    the board draws on a card, in one query instead of one per task."""
    rows = store.query(
        "SELECT e.task_id, COUNT(*) AS n, "
        "SUM(CASE WHEN e.kind = 'image' THEN 1 ELSE 0 END) AS images "
        "FROM task_evidence_mutual e JOIN tasks_mutual t ON t.id = e.task_id "
        "WHERE t.project = ? OR list_contains(string_split(COALESCE(t.projects, ''), ','), ?) "
        "GROUP BY e.task_id",
        (project, project),
    )
    return {
        "evidence": {r["task_id"]: int(r["n"] or 0) for r in rows},
        "images": {r["task_id"]: int(r["images"] or 0) for r in rows},
    }


@router.get("/api/tasks/{task_id}/evidence/ask")
def evidence_ask(task_id: str, store: ViewStore = Depends(get_store)) -> dict:
    """`#evidence`: the same instructions a done-report would have carried.

    The operator typed the command, so the checkbox does not matter here.
    The task's chosen prompt (or the default), the server's addition, and
    git's account of the work so the agent judges the file list.
    """
    task = _task(store, task_id)
    prompt_id, prompt, extra = _ask(store, task)
    return {
        "task_id": task_id,
        "evidence_prompt": prompt,
        "evidence_prompt_id": prompt_id,
        "evidence_extra": extra,
        "work": taskwork.task_work(store, task_id),
        "next": f"MCP tool task_evidence {{id: \"{task_id}\", items}}",
    }


@router.get("/api/tasks/{task_id}/work")
def task_work(task_id: str, store: ViewStore = Depends(get_store)) -> dict:
    """What the repository saw in the turns that named this task.

    The agent reads this before writing a ``files`` evidence item, so it
    judges the list instead of hunting for it (``taskwork.py``).
    """
    return {"task_id": task_id, "work": taskwork.task_work(store, task_id)}


@router.post("/api/tasks/{task_id}/commits")
def task_commits(task_id: str, body: dict = Body(...), store: ViewStore = Depends(get_store)) -> dict:
    """``{shas: [sha …]}`` — the agent (or the operator) says these commits
    were made for this task: the same as a ``Task:`` line in each, for a
    commit that has none. A commit linked twice is linked once."""
    import re

    if not store.query_one("SELECT id FROM tasks_mutual WHERE id = ?", (task_id,)):
        raise not_found("task", task_id)
    raw = body.get("shas")
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=422, detail="shas is a list of commit hashes")
    # The same hash twice is one: one link, one reason.
    shas = list(dict.fromkeys(str(x).strip().lower() for x in raw))
    bad = [x for x in shas if not re.fullmatch(r"[0-9a-f]{7,40}", x)]
    if bad:
        # Refused before git is asked about anything.
        raise HTTPException(status_code=422, detail=f"not a commit hash: {', '.join(bad[:5])}")
    # Every hash the repositories refuse, at once (tk_90c1ba5f).
    why = Reasons()
    who = identity_of(body) or "operator"
    # The hashes name commits of the project's repository (the last 120 days,
    # gitwork.HORIZON_DAYS); an agent links only its own commits ("Only
    # commits you made"), and none already signed for another task.
    # Every repository of the task (taskwork.task_repos): its project's, those
    # of its other projects and of the projects it moved from, and those of
    # the chats that named it.
    log = taskwork.task_repo_log(store, task_id)
    if not log and who != "operator":
        raise HTTPException(status_code=422, detail="no readable commit history for the task's repositories")
    known = {c.sha: c for c, _repo in log}
    where = {c.sha: repo for c, repo in log}
    repos = taskwork.task_repos(store, task_id)
    own = repos[0] if repos else None
    elsewhere: dict[str, str] = {}
    if known:
        found: dict[str, str] = {}
        for sha in shas:
            full = next((k for k in known if k.startswith(sha)), None)
            if full is None:
                why.add(f"{sha[:7]} is not a commit of the task's repositories (the last {gitwork.HORIZON_DAYS} days)",
                        code="unknown_commit", field="shas")
                continue
            c = known[full]
            if who != "operator" and c.agent and c.agent != who:
                why.add(f"{sha[:7]} was made by {c.agent}, not by this chat", code="not_yours", field="shas")
                continue
            if c.tasks and task_id not in c.tasks:
                why.add(f"{sha[:7]} is signed for {', '.join(c.tasks)}: a commit counts for one task",
                        code="signed_elsewhere", field="shas")
                continue
            found[sha] = full
            if own is None or where[full] != own:
                elsewhere[full[:7]] = str(where[full])
        why.raise_if_any()
        shas = [found[s] for s in shas]
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    added = []
    for sha in dict.fromkeys(shas):
        row = {"id": "cm_" + hashlib.sha256(f"{sha[:7]}|{task_id}".encode()).hexdigest()[:8], "sha": sha,
               "task_id": task_id, "agent_id": who if who != "operator" else "", "at": now, "actor": who}
        if append_if_absent(store.data_root / taskwork.LINKS_FILE, COMMIT_LINK_COLUMNS, row) is None:
            added.append(sha[:7])
    store.rebuild()
    out: dict[str, Any] = {"task_id": task_id, "linked": added, "work": taskwork.task_work(store, task_id)}
    if elsewhere:
        # A commit outside the task's project's own repository: the answer
        # names where it is (note nt_258a7ed7 §3).
        out["repositories"] = elsewhere
    return out


@router.get("/api/commits/signed")
def commits_signed(project: str = "", days: int = 7, store: ViewStore = Depends(get_store)) -> dict:
    """How many commits of the last ``days`` days say which task they are
    for (a ``Task:`` line, or linked afterwards), per project with a
    repository — or for the one ``project`` — and by the agent that signed."""
    from datetime import datetime, timedelta

    from .. import gitwork
    from ..file_entries import project_repo
    from .deps import known_project

    days = max(1, min(int(days or 7), 120))
    codes = [known_project(store, project)] if project else sorted({pf.code for pf in store.projects})
    since = datetime.now() - timedelta(days=days)
    linked = set(taskwork.commit_links(store))
    out = []
    for code in codes:
        repo = project_repo(store, code)
        if repo is None:
            continue
        total = signed = by_link = 0
        agents: dict[str, list[int]] = {}
        for c in gitwork.commits(repo):
            if c.at < since:
                continue
            total += 1
            said = bool(c.tasks) or c.sha[:7] in linked
            signed += 1 if c.tasks else 0
            by_link += 1 if not c.tasks and c.sha[:7] in linked else 0
            row = agents.setdefault(c.agent or "", [0, 0])
            row[0] += 1
            row[1] += 1 if said else 0
        if total:
            out.append({"project": code, "total": total, "signed": signed, "linked": by_link,
                        "agents": [{"agent_id": a, "commits": n, "signed": k}
                                   for a, (n, k) in sorted(agents.items(), key=lambda kv: -kv[1][0])]})
    return {"days": days, "projects": out}


#: The longest diff the commit read hands back whole; past it, cut and said so.
COMMIT_DIFF_MAX = 400_000


@router.get("/api/git/commit")
def git_commit(repo: str = "", sha: str = "", diff: bool = False, store: ViewStore = Depends(get_store)) -> dict:
    """One commit of a project's repository, read only: ``repo`` is a
    project code (never a path; the folder is the one the project is
    registered with), ``sha`` 7–40 hex. Its subject, author and date, files
    with lines added and removed, its ``Task:`` and ``Agent:`` lines; with
    ``diff=1`` the whole change too. 404 for a project with no repository
    or a hash that is not one of its commits. The terminal window asks this
    before it underlines a hash it printed."""
    from ..file_entries import project_repo
    from .deps import known_project

    code = known_project(store, repo)
    folder = project_repo(store, code)
    if folder is None:
        raise not_found("repository of project", code)
    c = gitwork.one_commit(folder, str(sha).strip().lower())
    if c is None:
        raise not_found("commit", str(sha)[:40])
    out: dict[str, Any] = {**c.as_dict(), "sha": c.sha, "short": c.sha[:7], "project": code}
    if diff:
        got = gitwork.diff(folder, c.sha, None)
        text = (got or {}).get("diff") or ""
        out["diff"] = text[:COMMIT_DIFF_MAX]
        out["diff_cut"] = len(text) > COMMIT_DIFF_MAX
    return out


@router.get("/api/tasks/{task_id}/evidence")
def evidence_list(
    task_id: str,
    store: ViewStore = Depends(get_store),
) -> dict:
    """The task's evidence, with git's account of the same work beside it.

    A ``files`` item's paths each carry ``in_git``: whether the repository
    saw that file change in the turns that named the task. ``missing`` is
    the other direction — what git saw that no item claims. Neither is a
    verdict; the agent may have worked outside the repository, and a file
    may be uninteresting. They are shown so the two accounts can disagree
    in the open.
    """
    rows = store.query(
        "SELECT * FROM task_evidence_mutual WHERE task_id = ? ORDER BY created_at DESC",
        (task_id,),
    )
    work = taskwork.task_work(store, task_id)
    seen = {str(f["path"]) for f in work["files"]}
    claimed: set[str] = set()
    for r in rows:
        kind = str(r.get("kind") or "")
        if kind == "image":
            r["url"] = f"/api/tasks/evidence/{r['id']}/file"
        elif kind in ("files", "change"):
            payload = evidence_items.load(str(r.get("body") or ""))
            if kind == "files":
                paths = payload.get("paths") or []
                for p in paths:
                    p["in_git"] = str(p.get("path") or "") in seen
                    claimed.add(str(p.get("path") or ""))
                r["paths"] = paths
                r["start_here"] = str(payload.get("start_here") or "")
            else:
                r["changes"] = payload.get("changes") or []
    # Only committed files count as missed. The working tree is shared by
    # whatever else is running on this laptop, so a dirty file is reported
    # (in `work`) but never held against the agent (see taskwork.py).
    # And only files with large changes: the agent is asked to keep its list
    # short, so every small file it left out is not news.
    missing = [
        f for f in work["files"]
        if f["path"] not in claimed and f.get("committed")
        and f["lines_add"] + f["lines_del"] >= MISSING_MIN_LINES
    ] if claimed else []
    return {"task_id": task_id, "evidence": rows, "work": work, "missing": missing}


@router.post("/api/tasks/evidence/{evidence_id}/delete")
def evidence_delete(
    evidence_id: str,
    body: dict = Body(default={}),
    store: ViewStore = Depends(get_store),
) -> dict:
    """Drop one evidence item — the ledger row and, for a screenshot, the
    file it points at. Proof the operator does not want is proof that
    should stop taking up the card."""
    operator_only(body, "removing evidence")
    row = store.query_one(
        "SELECT * FROM task_evidence_mutual WHERE id = ?", (evidence_id,)
    )
    if row is None:
        raise not_found("evidence", evidence_id)

    def mutate(rows: list[dict[str, str]]) -> bool:
        before = len(rows)
        rows[:] = [r for r in rows if r.get("id") != evidence_id]
        return len(rows) != before

    task_id = str(row.get("task_id") or "")
    with backup.BUSY, acquire_flock(_evidence_lock(store, task_id), mode="a"):
        _complete_evidence_write(store, _evidence_pending(store, task_id))
        rewrite_rows(store.data_root / "task_evidence.csv", TASK_EVIDENCE_COLUMNS, mutate)
        if str(row.get("kind") or "") == "image":
            # The stored path arrives through the ledger. Only remove files
            # under the evidence folder, as the file route does.
            target = resolve_under(store.data_root, str(row.get("body") or ""))
            evidence_root = (store.data_root / EVIDENCE_DIR).resolve()
            if target is not None and evidence_root in target.parents:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass  # the row is gone; a stray file is not worth a 500
    store.rebuild()
    return {"deleted": evidence_id, "task_id": str(row.get("task_id") or "")}


@router.get("/api/tasks/evidence/{evidence_id}/file")
def evidence_file(
    evidence_id: str,
    store: ViewStore = Depends(get_store),
):
    row = store.query_one(
        "SELECT * FROM task_evidence_mutual WHERE id = ?", (evidence_id,)
    )
    if row is None or row.get("kind") != "image":
        raise not_found("image", evidence_id)
    rel = str(row.get("body") or "")
    # Confined to the evidence directory — the CSV is agent-written data.
    # By path parts, not by text: "task_evidence-old" starts with the same letters.
    path = (store.data_root / rel).resolve()
    evidence_root = (store.data_root / EVIDENCE_DIR).resolve()
    if evidence_root not in path.parents or not path.is_file():
        raise not_found("image file", evidence_id)
    return FileResponse(path)
