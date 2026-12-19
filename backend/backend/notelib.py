"""Notes: the long texts agents write for the operator — context to come
back to, a text to paste somewhere, a review with pictures, a plan for
helpers, a report, the manual steps only the operator can do.

A note is a row of the ``note`` lens (``notes.csv``, its header extended)
plus ledgers at the data root:

- ``note_versions.csv`` — every write is a version; its text at
  ``note_details/<nt>/v001.md``; the row's ``md_ref`` document carries the
  current text (``## L4``) so the lens detail and search read it;
- ``note_images.csv`` — pictures under ``note_images/<nt>/<ni>.<ext>``,
  referenced from the markdown by id: ``![caption](ni_…)``;
- ``note_marks.csv`` — the operator's ticks, answers and copies, one row
  per act, the latest per (note, item, kind) wins. A mark names its item by
  the item's text hash (``nt_…:k:<fnv1a>``), so a new version that leaves
  an item as it was keeps its tick.
- ``note_comments.csv`` — operator comments on a note, check or choice,
  with the original label, section and version so later edits preserve context.

The markup inside the markdown (the frontend draws it, notes/render):

  ```copy Title … ```     a block with a copy button
  - [ ] / - [x]           a checklist the operator ticks
  ```gallery ![c](ni_…)   pictures with captions
  :::fold Title … :::     a folded section
  ```choice Question      numbered options the operator picks one of
  ```mermaid              a diagram
  tk_ ep_ dc_ pu_ nt_ ids live chips

Who writes what: an agent writes notes, versions and pictures through the
MCP tools only; the operator ticks, answers, copies, comments and archives on the
Notes page. Any chat of the note's project may write its next version;
each version keeps the chat that wrote it.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable, Iterator

from . import chatstore, limits, memberships, writekeys
from .actors import identity_of, is_agent
from .csvio import append_row, as_int, lock_path, prepare_append, read_rows, read_rows_for_write, rewrite_rows
from .date_utils import now_iso, today_yymm_dd
from .db import ViewStore
from .docs_md import build_detail, read_detail, resolve_under
from .entities import ENTITIES, NOTE_COMMENT_COLUMNS, NOTE_IMAGE_COLUMNS, NOTE_KINDS, NOTE_MARK_COLUMNS, NOTE_VERSION_COLUMNS
from .file_safety import acquire_flock, atomic_write

VERSIONS_FILE = "note_versions.csv"
IMAGES_FILE = "note_images.csv"
MARKS_FILE = "note_marks.csv"
COMMENTS_FILE = "note_comments.csv"
IMAGES_DIR = "note_images"
# Note revisions and comments share a lock to keep each comment with the
# version it addresses. append_row separately takes the ledger's own lock.
WRITE_LOCK = "note_write.lock"

TITLE_MAX = 160
TEXT_MAX = 400_000
CAPTION_MAX = 200
IMAGES_MAX = 60
IMAGES_PER_WRITE = 20
MARK_KINDS = ("tick", "answer", "copy")
COMMENT_MAX = 2000
ID_RE = re.compile(r"\b(?:tk|ep|dc|pu|nt)_[0-9a-f]{8}\b")
NOTE_ID_RE = re.compile(r"^nt_[0-9a-z_]{3,40}$")
IMAGE_ID_RE = re.compile(r"^ni_[0-9a-f]{10}$")


class NoteRefused(ValueError):
    """A write the server will not make; answered as 422 with the sentence."""


def _rows(store: Any, name: str, *, for_write: bool = False) -> list[dict[str, str]]:
    read = read_rows_for_write if for_write else read_rows
    return read(Path(getattr(store, "data_root", store)) / name)


def _text(body: dict, key: str, most: int, *, required: bool = False, what: str = "") -> str:
    v = body.get(key)
    if v is None or v == "":
        if required:
            raise NoteRefused(f"{key} is required{': ' + what if what else ''}")
        return ""
    if not isinstance(v, str):
        raise NoteRefused(f"{key} is text, not {'a list' if isinstance(v, list) else type(v).__name__}")
    v = v.strip()
    if len(v) > most:
        raise NoteRefused(f"{key} is at most {most:,} characters; this one is {len(v):,}")
    return v


# ---------------------------------------------------------------------------
# The markup: the same parse as the page's (frontend notes/render/model.ts)
# ---------------------------------------------------------------------------


def hash_of(s: str) -> str:
    """FNV-1a over UTF-16 code units, as the page computes it (JS charCodeAt)."""
    h = 2166136261
    raw = s.encode("utf-16-le", "surrogatepass")
    for i in range(0, len(raw), 2):
        h ^= raw[i] | (raw[i + 1] << 8)
        h = (h * 16777619) & 0xFFFFFFFF
    return f"{h:08x}"


_FENCE = re.compile(r"^```(copy|gallery|choice|mermaid)\b ?(.*)$")
_FOLD = re.compile(r"^:::fold\s+(.*)$")
_CHECK = re.compile(r"^\s*- \[( |x|X)\] (.*)$")
_OPTION = re.compile(r"^\s*\d+\.\s+(.*)$")
_SHOT = re.compile(r"^!\[(.*)\]\((.*)\)\s*$")


def _blocks(lines: list[str], note_id: str, out: list[dict[str, Any]], section: str) -> None:
    i = 0
    while i < len(lines):
        line = lines[i]
        fence = _FENCE.match(line)
        if fence:
            inner: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                inner.append(lines[i])
                i += 1
            kind, head = fence.group(1), (fence.group(2) or "").strip()
            if kind == "copy":
                out.append({"type": "copy", "id": f"{note_id}:c:{hash_of(head + chr(10).join(inner))}",
                            "title": head, "section": section})
            elif kind == "choice":
                options = [m.group(1) for m in (_OPTION.match(x) for x in inner) if m]
                out.append({"type": "choice", "id": f"{note_id}:q:{hash_of(head + '|'.join(options))}",
                            "question": head, "options": options, "section": section})
            elif kind == "gallery":
                shots = [{"caption": m.group(1), "src": m.group(2)} for m in (_SHOT.match(x) for x in inner) if m]
                out.append({"type": "gallery", "shots": shots, "section": section})
            i += 1
            continue
        fold = _FOLD.match(line)
        if fold:
            inner = []
            i += 1
            while i < len(lines) and lines[i].strip() != ":::":
                inner.append(lines[i])
                i += 1
            _blocks(inner, note_id, out, section)
            i += 1
            continue
        m = _CHECK.match(line)
        if m:
            out.append({"type": "check", "id": f"{note_id}:k:{hash_of(m.group(2))}", "text": m.group(2),
                        "done": m.group(1) != " ", "section": section})
        i += 1


def parse(note_id: str, text: str) -> dict[str, Any]:
    """Title, sections, the items the operator acts on, the ids named."""
    lines = text.replace("\r\n", "\n").split("\n")
    title = ""
    if lines and lines[0].startswith("# "):
        title = lines.pop(0)[2:].strip()
    items: list[dict[str, Any]] = []
    sections: list[str] = []
    cur_title, cur = "", []
    for line in lines + ["## "]:
        if line.startswith("## "):
            _blocks(cur, note_id, items, cur_title)
            if cur_title:
                sections.append(cur_title)
            cur_title, cur = line[3:].strip(), []
            continue
        cur.append(line)
    words = len(text.split())
    lead = ""
    for para in re.split(r"\n\s*\n", "\n".join(lines)):
        p = para.strip()
        if p and not p.startswith(("#", "```", ":::", "- [", "![")):
            lead = re.sub(r"[`*]", "", " ".join(p.split()))[:400]
            break
    refs = list(dict.fromkeys(ID_RE.findall(text)))
    return {"title": title, "sections": sections, "items": items, "words": words, "lead": lead, "refs": refs}


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


def _mint(prefix: str, n: int, *parts: str) -> str:
    return prefix + hashlib.sha256("|".join(parts).encode()).hexdigest()[:n]


def all_rows(store: ViewStore, *, for_write: bool = False) -> list[dict[str, str]]:
    return _rows(store, ENTITIES["note"].csv, for_write=for_write)


def row_of(store: ViewStore, note_id: str, *, for_write: bool = False) -> dict[str, str] | None:
    if not str(note_id or "").startswith("nt_"):
        return None
    return next((r for r in all_rows(store, for_write=for_write) if r.get("id") == note_id), None)


def kind_of(row: dict[str, Any]) -> str:
    k = str(row.get("kind") or "").strip()
    return k if k in NOTE_KINDS else "context"


def versions_of(store: Any, note_id: str, *, for_write: bool = False) -> list[dict[str, str]]:
    out = [v for v in _rows(store, VERSIONS_FILE, for_write=for_write) if v.get("note_id") == note_id]
    out.sort(key=lambda v: int(v.get("n") or 0))
    return out


def text_of(store: ViewStore, row: dict[str, Any], n: int | None = None, *, for_write: bool = False,
            versions: list[dict[str, str]] | None = None) -> str:
    """A version's text (the current one by default). A note written before
    versions (the old lens) reads from its detail document. `versions`: the
    note's versions when the caller has read them already (_Shelf)."""
    vs = versions_of(store, str(row.get("id") or ""), for_write=for_write) if versions is None else list(versions)
    if n is not None:
        vs = [v for v in vs if int(v.get("n") or 0) == n]
        if not vs:
            raise LookupError(f"{row.get('id')} v{n}")
    if vs:
        path = resolve_under(store.data_root, str(vs[-1].get("file") or ""))
        if path is not None and path.is_file():
            try:
                return path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return ""
    l2, l3, l4 = read_detail(store.data_root, str(row.get("md_ref") or ""))
    body = l4 or "\n".join(x for x in (l2, "\n".join(f"- {b}" for b in l3)) if x)
    title = str(row.get("title") or "").strip()
    return (f"# {title}\n\n" if title and not body.startswith("# ") else "") + body


def images_of(store: Any, note_id: str, *, for_write: bool = False) -> list[dict[str, str]]:
    return [r for r in _rows(store, IMAGES_FILE, for_write=for_write)
            if r.get("note_id") == note_id and not str(r.get("removed_at") or "").strip()]


def image_file(store: ViewStore, image_id: str) -> Path | None:
    if not IMAGE_ID_RE.match(str(image_id or "")):
        return None
    r = next((x for x in _rows(store, IMAGES_FILE) if x.get("id") == image_id), None)
    if r is None:
        return None
    path = resolve_under(store.data_root / IMAGES_DIR, str(r.get("file") or "").removeprefix(f"{IMAGES_DIR}/"))
    return path if path is not None and path.is_file() else None


# ---------------------------------------------------------------------------
# Marks
# ---------------------------------------------------------------------------


def _fold_marks(rows: list[dict[str, str]]) -> dict[str, Any]:
    """{ticks: {item: bool}, answers: {item: int}, copied: {item: at}} —
    the latest act per item wins; an untick or a taken-back answer clears."""
    ticks: dict[str, bool] = {}
    answers: dict[str, int] = {}
    copied: dict[str, str] = {}
    for r in rows:
        item, kind, value = str(r.get("item") or ""), r.get("kind"), str(r.get("value") or "")
        if kind == "tick":
            ticks[item] = value == "1"
        elif kind == "answer":
            if value.strip().lstrip("-").isdigit():
                answers[item] = int(value)
            else:
                answers.pop(item, None)
        elif kind == "copy":
            copied[item] = str(r.get("at") or "")
    return {"ticks": ticks, "answers": answers, "copied": copied}


def mark_rows(store: Any, note_ids: set[str] | None = None, *, for_write: bool = False) -> dict[str, list[dict[str, str]]]:
    """The operator's acts per note, in the order they were made."""
    out: dict[str, list[dict[str, str]]] = {}
    for r in _rows(store, MARKS_FILE, for_write=for_write):
        nid = str(r.get("note_id") or "")
        if note_ids is None or nid in note_ids:
            out.setdefault(nid, []).append(r)
    return out


def marks_of(store: Any, note_ids: set[str] | None = None, *, for_write: bool = False) -> dict[str, Any]:
    """The marks of these notes as they stand on each note's current text:
    an act made on an earlier version follows its item to the current one
    (carry.py's chain); one whose item is gone is listed under ``earlier``."""
    rows = mark_rows(store, note_ids, for_write=for_write)
    ids = set(rows) if note_ids is None else set(note_ids)
    by_id = {str(r.get("id")): r for r in all_rows(store, for_write=for_write)} if ids else {}
    out: dict[str, Any] = {"ticks": {}, "answers": {}, "copied": {}, "earlier": []}
    for nid in sorted(ids):
        row = by_id.get(nid)
        if row is None:
            folded = _fold_marks(rows.get(nid, []))
            for k in ("ticks", "answers", "copied"):
                out[k].update(folded[k])
            continue
        merge_marks(out, settled_marks(store, row, rows.get(nid, []), for_write=for_write))
    return out


def merge_marks(into: dict[str, Any], one: dict[str, Any]) -> None:
    for k in ("ticks", "answers", "copied"):
        into[k].update(one[k])
    into["earlier"].extend(one["earlier"])


def settled_marks(store: Any, row: dict[str, Any], rows: list[dict[str, str]], *,
                  versions: list[dict[str, str]] | None = None, items: list[dict[str, Any]] | None = None,
                  for_write: bool = False) -> dict[str, Any]:
    """One note's marks on its current text (see marks_of)."""
    from . import notecarry
    nid = str(row.get("id") or "")
    if not rows:
        return {"ticks": {}, "answers": {}, "copied": {}, "earlier": []}
    vs = versions_of(store, nid, for_write=for_write) if versions is None else versions
    current: list[dict[str, Any]] = (items if items is not None
                                     else parse(nid, text_of(store, row, versions=vs, for_write=for_write))["items"])
    return notecarry.settle(store, nid, vs, current, rows)


def open_of(kind: str, items: list[dict[str, Any]], marks: dict[str, dict[str, Any]]) -> dict[str, int]:
    """What still waits on the operator (the page's openOf)."""
    o = {"to_tick": 0, "ticked": 0, "to_answer": 0, "answered": 0, "to_copy": 0, "copies": 0}
    for it in items:
        if it["type"] == "check":
            on = marks["ticks"].get(it["id"], it["done"])
            o["ticked" if on else "to_tick"] += 1
        elif it["type"] == "choice":
            o["answered" if it["id"] in marks["answers"] else "to_answer"] += 1
        elif it["type"] == "copy":
            o["copies"] += 1
            if kind == "paste" and it["id"] not in marks["copied"]:
                o["to_copy"] += 1
    return o


def mark(store: ViewStore, note_id: str, body: Any) -> dict[str, Any]:
    """The operator ticks an item, answers a choice (value = option index,
    "" takes it back) or copies a block, on the version the page showed
    (``version``; the current one when not given). Under the lock a version
    is written by: the act is kept with the version it was made on, so one
    an agent replaced a moment before is not refused, nor put on a question
    the operator did not see — it follows the version chain (notecarry)."""
    if not isinstance(body, dict):
        raise NoteRefused("send the body as a JSON object")
    kind = _text(body, "kind", 10, required=True)
    if kind not in MARK_KINDS:
        raise NoteRefused(f"kind is one of {', '.join(MARK_KINDS)}")
    item = _text(body, "item", 80, required=True)
    seen = body.get("version")
    if seen not in (None, "") and (isinstance(seen, bool) or not str(seen).isdigit() or int(str(seen)) < 1):
        raise NoteRefused("version is the note version the page shows, a whole number from 1")
    want = {"tick": "check", "answer": "choice", "copy": "copy"}[kind]
    with acquire_flock(store.data_root / WRITE_LOCK, mode="a"):
        row = _need(store, note_id, for_write=True)
        now_n = len(versions_of(store, note_id, for_write=True)) or 1
        n = int(str(seen)) if seen not in (None, "") else now_n
        if n > now_n:
            raise NoteRefused(f"{note_id} has no v{n}; it is at v{now_n}")
        try:
            text = text_of(store, row, n if n != now_n else None, for_write=True)
        except LookupError:
            raise NoteRefused(f"{note_id} has no v{n}") from None
        # A gallery has no id: it is shown, not marked.
        found = next((it for it in parse(note_id, text)["items"] if it.get("id") == item), None)
        if found is None or found["type"] != want:
            raise NoteRefused(f"{item} is not a {want} of {note_id} v{n}")
        raw = body.get("value")
        if kind == "tick":
            value = "1" if raw in (True, 1, "1", "true") else "0"
        elif kind == "answer":
            # Option 0 is an answer (0 == False in Python: compared by identity).
            if raw is None or raw is False or raw == "":
                value = ""
            elif isinstance(raw, bool) or not str(raw).isdigit() or int(str(raw)) >= len(found["options"]):
                raise NoteRefused(f"value is the option's index, 0 to {len(found['options']) - 1}, or empty to take it back")
            else:
                value = str(int(str(raw)))
        else:
            value = "1"
        at = now_iso()
        rec = {"id": _mint("nm_", 12, note_id, item, kind, value, at, str(len(_rows(store, MARKS_FILE, for_write=True)))),
               "note_id": note_id, "item": item, "kind": kind, "value": value, "at": at, "actor": "operator",
               "version": str(n)}
        if kind in ("answer", "tick"):
            from . import notesubs
            notesubs.queue_act(
                store, act_id=rec["id"], note_id=note_id, kind=kind,
                item=item, version=n, at=at, value=value, status="intent",
            )
        append_row(store.data_root / MARKS_FILE, NOTE_MARK_COLUMNS, rec)
    return {"mark": rec, "marks": marks_of(store, {note_id})}


# ---------------------------------------------------------------------------
# Operator comments
# ---------------------------------------------------------------------------


def _comment_view(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "item": row.get("item") or None, "version": as_int(row.get("version"), 1)}


def comments_of(store: ViewStore, note_ids: set[str]) -> list[dict[str, Any]]:
    if not note_ids:
        return []
    return [_comment_view(row) for row in _rows(store, COMMENTS_FILE) if row.get("note_id") in note_ids]


def feed_stamp(store: ViewStore) -> str:
    """A cheap disk revision for the notes, their marks, and the entities shown on their chips.

    Note: ``compareNotesRevision`` in ``frontend/src/features/notes/page/data.ts``
    compares the ordered ``mtime_ns:size`` / ``0`` segments produced here. Keep
    its segment count and ordering in sync if this format changes.
    """
    stamps = []
    for name in (COMMENTS_FILE, VERSIONS_FILE, MARKS_FILE, IMAGES_FILE,
                 *(ENTITIES[k].csv for k in ("note", "task", "decision", "entrypoint", "publish"))):
        try:
            stamp = (store.data_root / name).stat()
        except FileNotFoundError:
            stamps.append("0")
        except OSError:
            return ""  # The notes revision is optional on the health and terminal polls.
        else:
            stamps.append(f"{stamp.st_mtime_ns}:{stamp.st_size}")
    from . import notesubs
    stamps.extend(notesubs.stamp_parts(store.data_root))
    return ":".join(stamps)


def comment(store: ViewStore, note_id: str, body: Any) -> dict[str, Any]:
    """Add operator feedback to the current note, item or report section."""
    if not isinstance(body, dict):
        raise NoteRefused("send the body as a JSON object")
    text = _text(body, "text", COMMENT_MAX, required=True)
    if not text:
        raise NoteRefused("a comment needs text")
    try:
        units = len(text.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise NoteRefused("a comment must contain valid Unicode text") from None
    if units > COMMENT_MAX:
        raise NoteRefused(f"text is at most {COMMENT_MAX:,} characters")
    item = _text(body, "item", 80)
    requested_section = _text(body, "section", TEXT_MAX) if body.get("section") is not None else None
    if not item and requested_section is not None:
        raise NoteRefused("section requires a checklist item or choice")
    request = _text(body, "request_id", 80)
    if request and re.fullmatch(r"[A-Za-z0-9_-]+", request) is None:
        raise NoteRefused("request_id uses letters, digits, underscores or hyphens")
    cid = _mint("nc_", 24, note_id, request) if request else "nc_" + secrets.token_hex(12)

    # Note revisions and comment retries share one lock so a target and its
    # recorded version agree, and a retried request appends at most one row.
    with acquire_flock(store.data_root / WRITE_LOCK, mode="a"):
        row = _need(store, note_id, for_write=True)
        if request:
            existing = next((r for r in _rows(store, COMMENTS_FILE, for_write=True) if r.get("id") == cid), None)
            if existing is not None:
                if (existing.get("item") != item or existing.get("text") != text
                        or (requested_section is not None and existing.get("section") != requested_section)):
                    raise NoteRefused("request_id already belongs to a different comment")
                return {"comment": _comment_view(existing)}
        if str(row.get("archived_at") or "").strip():
            raise NoteRefused(f"{note_id} is archived")
        section = label = ""
        if item:
            parsed = parse(note_id, text_of(store, row, for_write=True))
            # Structured handovers have stable section anchors, independent
            # of the prose that an agent may revise in a later version.
            if (kind_of(row) == "report" and row.get("task_id") and requested_section
                    and item == f"{note_id}:s:{hash_of(requested_section)}"
                    and parsed["sections"].count(requested_section) == 1):
                section = label = requested_section
            else:
                matches = [it for it in parsed["items"]
                           if it.get("id") == item and it["type"] in ("check", "choice")
                           and (requested_section is None or it["section"] == requested_section)]
                if not matches:
                    raise NoteRefused(f"{item} is not a checklist item or choice of {note_id} as it reads now")
                if len(matches) > 1:
                    raise NoteRefused("this point appears more than once; comment on the whole note instead")
                found = matches[0]
                section = found["section"]
                label = found["text"] if found["type"] == "check" else found["question"]
        rec = {"id": cid, "note_id": note_id, "item": item, "text": text, "at": now_iso(),
               "version": len(versions_of(store, note_id, for_write=True)) or 1, "section": section, "label": label}
        from . import notesubs
        notesubs.queue_act(
            store, act_id=cid, note_id=note_id, kind="comment",
            item=item, version=int(rec["version"]), at=str(rec["at"]), status="intent",
        )
        append_row(store.data_root / COMMENTS_FILE, NOTE_COMMENT_COLUMNS, rec)
    return {"comment": _comment_view(rec)}


# ---------------------------------------------------------------------------
# Links: tasks, entry points, decisions, publish cards
# ---------------------------------------------------------------------------


def entities_of(store: ViewStore, ids: set[str], *, review_candidates: bool = False) -> dict[str, dict[str, Any]]:
    """The live title and status of every id a note names: the chips."""
    out: dict[str, dict[str, Any]] = {}
    want = {p: {i for i in ids if i.startswith(p)} for p in ("tk_", "ep_", "dc_", "pu_", "nt_")}
    if want["tk_"]:
        for r in read_rows(store.data_root / ENTITIES["task"].csv):
            if r.get("id") in want["tk_"]:
                out[r["id"]] = {"title": str(r.get("title") or ""), "project": str(r.get("project") or ""),
                                "status": "archived" if str(r.get("archived_at") or "").strip() else str(r.get("status") or "")}
                if review_candidates:
                    from .taskreview import versioned_stamp
                    out[r["id"]]["review"] = versioned_stamp(r)
    if want["ep_"]:
        from . import entrypointlib as E
        for r in read_rows(store.data_root / ENTITIES["entrypoint"].csv):
            if r.get("id") in want["ep_"]:
                out[r["id"]] = {"title": E.name_of(r) or str(r.get("l1") or ""), "project": str(r.get("project") or ""),
                                "status": E.state_of(r)}
    if want["dc_"]:
        for r in read_rows(store.data_root / ENTITIES["decision"].csv):
            if r.get("id") in want["dc_"]:
                out[r["id"]] = {"title": str(r.get("decision_text") or "")[:200], "project": str(r.get("project") or ""),
                                "status": str(r.get("weight") or "")}
    if want["pu_"]:
        for r in read_rows(store.data_root / ENTITIES["publish"].csv):
            if r.get("id") in want["pu_"]:
                out[r["id"]] = {"title": str(r.get("l1") or "")[:200], "project": str(r.get("project") or ""),
                                "status": "archived" if str(r.get("archived_at") or "").strip() else "card"}
    if want["nt_"]:
        for r in all_rows(store):
            if r.get("id") in want["nt_"]:
                out[r["id"]] = {"title": str(r.get("title") or ""), "project": str(r.get("project") or ""),
                                "status": kind_of(r)}
    return out


def _task_row(store: ViewStore, task_id: str) -> dict[str, str] | None:
    return next((r for r in read_rows_for_write(store.data_root / ENTITIES["task"].csv) if r.get("id") == task_id), None)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _need(store: ViewStore, note_id: str, *, for_write: bool = False) -> dict[str, str]:
    row = row_of(store, note_id, for_write=for_write)
    if row is None:
        raise LookupError(note_id)
    return row


class _Shelf:
    """The versions and the pictures of every note, from one read of each file.

    A feed asked the disk for both files again for each note (the versions
    twice): 169 notes were 511 reads and 170 000 parsed rows a request. What
    comes out for a note is what versions_of and images_of give for it."""

    def __init__(self, store: ViewStore) -> None:
        self._versions: dict[str, list[dict[str, str]]] = {}
        for v in _rows(store, VERSIONS_FILE):
            self._versions.setdefault(str(v.get("note_id")), []).append(v)
        for vs in self._versions.values():
            vs.sort(key=lambda v: int(v.get("n") or 0))
        self._images: dict[str, list[dict[str, str]]] = {}
        for r in _rows(store, IMAGES_FILE):
            if not str(r.get("removed_at") or "").strip():
                self._images.setdefault(str(r.get("note_id")), []).append(r)

    def versions(self, note_id: str) -> list[dict[str, str]]:
        return self._versions.get(note_id, [])

    def images(self, note_id: str) -> list[dict[str, str]]:
        return self._images.get(note_id, [])


def view(store: ViewStore, row: dict[str, str], *, rows: list[dict[str, str]], replaced_by: dict[str, str],
         text: str | None = None, shelf: _Shelf | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """The note as the page draws it, and its marks on that text."""
    nid = str(row["id"])
    vs = versions_of(store, nid) if shelf is None else shelf.versions(nid)
    body = text_of(store, row, versions=vs) if text is None else text
    p = parse(nid, body)
    marks = settled_marks(store, row, rows, versions=vs, items=p["items"])
    imgs = images_of(store, nid) if shelf is None else shelf.images(nid)
    replaces = [x for x in str(row.get("replaces") or "").split(",") if x.strip()]
    created = vs[0]["at"] if vs else _stamp(row)
    return {
        "id": nid, "project": str(row.get("project") or ""), "kind": kind_of(row),
        "title": p["title"] or str(row.get("title") or "") or nid,
        "task": str(row.get("task_id") or ""), "entrypoint": str(row.get("entrypoint_id") or ""),
        "chat": str(row.get("updated_by") or row.get("agent_id") or ""), "agent_id": str(row.get("agent_id") or ""),
        "created": created, "updated": str(row.get("updated_at") or "") or created,
        "versions": max(1, len(vs)), "archived_at": str(row.get("archived_at") or ""),
        "replaces": replaces, "replaced_by": replaced_by.get(nid, ""),
        "words": p["words"], "lead": p["lead"], "refs": p["refs"],
        "open": open_of(kind_of(row), p["items"], marks),
        "images": [{"id": i["id"], "caption": i.get("caption") or "", "width": int(i.get("width") or 0),
                    "height": int(i.get("height") or 0), "src": f"/api/notes/images/{i['id']}/file"} for i in imgs],
        "body": body,
    }, marks


def _stamp(row: dict[str, Any]) -> str:
    d, t = str(row.get("created_date") or ""), str(row.get("created_time") or "")
    if re.match(r"^\d{4}-\d{2}$", d):
        return f"20{d[:2]}-{d[2:4]}-{d[5:7]}T{t or '00:00'}:00"
    return ""


def _replaced_by(rows: list[dict[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for r in sorted(rows, key=lambda r: str(r.get("updated_at") or "")):
        if str(r.get("archived_at") or "").strip():
            continue
        for old in str(r.get("replaces") or "").split(","):
            if old.strip():
                out[old.strip()] = str(r["id"])
    return out


def _notes(
    store: ViewStore, project: str, task: str, archived: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any], _Shelf, dict[str, dict[str, str]]]:
    """The notes of a feed, newest first, and the marks they were read with."""
    rows = all_rows(store)
    by = _replaced_by(rows)
    picked = []
    for r in rows:
        if project and r.get("project") != project:
            continue
        if bool(str(r.get("archived_at") or "").strip()) != archived:
            continue
        picked.append(r)
    ids = {str(r["id"]) for r in picked}
    rows_by = mark_rows(store, ids)
    shelf = _Shelf(store)
    marks: dict[str, Any] = {"ticks": {}, "answers": {}, "copied": {}, "earlier": []}
    notes = []
    raw_by_id: dict[str, dict[str, str]] = {}
    for r in picked:
        note, m = view(store, r, rows=rows_by.get(str(r["id"]), []), replaced_by=by, shelf=shelf)
        if task and not (note["task"] == task or task in note["refs"]):
            continue
        notes.append(note)
        raw_by_id[str(r["id"])] = r
        merge_marks(marks, m)
    notes.sort(key=lambda n: n["updated"], reverse=True)
    return notes, marks, shelf, raw_by_id


def feed(store: ViewStore, *, project: str = "", task: str = "", archived: bool = False,
         review_candidates: bool = False) -> dict[str, Any]:
    """Every live note (of a project, or naming a task) with its text, its
    pictures and what waits on the operator; the marks; the chips' titles."""
    notes, marks, shelf, raw_by_id = _notes(store, project, task, archived)
    named: set[str] = set()
    for n in notes:
        named.update(n["refs"])
        named.update(x for x in (n["task"], n["entrypoint"]) if x)
    from . import notesubs
    delivery = notesubs.delivery_status(store, {n["id"] for n in notes}, notes_by_id=raw_by_id)
    return {"notes": notes,
            "marks": marks,
            "comments": _settled_comments(store, notes, shelf),
            "delivery": delivery,
            "entities": entities_of(store, named, review_candidates=review_candidates),
            "projects": sorted({n["project"] for n in notes})}


def one(store: ViewStore, note_id: str, n: int | None = None) -> dict[str, Any]:
    row = _need(store, note_id)
    rows = mark_rows(store, {note_id}).get(note_id, [])
    text = text_of(store, row, n) if n is not None else None
    out, marks = view(store, row, rows=rows, replaced_by=_replaced_by(all_rows(store)), text=text)
    to: int | None = None
    if n is not None:
        # An earlier version read as it was: the acts made on it or before
        # it, placed on its items by the same path as the current one; not
        # an act made later, whose item may have the same id here.
        from . import notecarry
        vs = versions_of(store, note_id)
        items = parse(note_id, out["body"])["items"]
        to = notecarry.Chain(store, note_id, vs, items).index(n)
        marks = notecarry.settle(store, note_id, vs, items, rows, to=to)
        out["open"] = open_of(kind_of(row), items, marks)
    out["version"] = n or out["versions"]
    out["history"] = [{"n": int(v.get("n") or 0), "at": v.get("at") or "", "agent_id": v.get("agent_id") or "",
                       "title": v.get("title") or "", "words": int(v.get("words") or 0)} for v in versions_of(store, note_id)]
    out["marks"] = marks
    out["comments"] = _settled_comments(store, [out], to=to)
    from . import notesubs
    out["delivery"] = notesubs.delivery_status(store, {note_id}, notes_by_id={note_id: row}).get(
        note_id, {"subscribers": [], "items": {}},
    )
    return out


def _settled_comments(store: ViewStore, notes: list[dict[str, Any]], shelf: _Shelf | None = None,
                      to: int | None = None) -> list[dict[str, Any]]:
    """The comments of these notes, each under its item as the note reads now
    (or, ``to``, as that earlier version read: notecarry)."""
    from . import notecarry
    by_note: dict[str, list[dict[str, Any]]] = {}
    for c in comments_of(store, {n["id"] for n in notes}):
        by_note.setdefault(str(c.get("note_id") or ""), []).append(c)
    out: list[dict[str, Any]] = []
    for note in notes:
        cs = by_note.get(note["id"])
        if not cs:
            continue
        if to is None and all(not c.get("item") for c in cs):
            out.extend(cs)
            continue
        vs = versions_of(store, note["id"]) if shelf is None else shelf.versions(note["id"])
        out.extend(notecarry.settle_comments(store, note["id"], vs, parse(note["id"], note["body"])["items"], cs, to=to))
    return out


def _earlier_line(e: dict[str, Any]) -> dict[str, Any]:
    """An act left on an earlier version, as an agent reads it."""
    out: dict[str, Any] = {"version": e["version"], "section": e["section"], "at": e["at"]}
    if e["kind"] == "answer":
        out.update(question=e["question"], options=e["options"], answer=e["answer"])
    else:
        out.update(item=e["text"], ticked=e["value"])
    return out


def for_agent(store: ViewStore, note_id: str, *, answers_only: bool = False) -> dict[str, Any]:
    """One note as an agent reads it back: the text and what the operator did —
    each checklist item ticked or not, each choice's answer and comments, and
    (``earlier``) what the operator answered or ticked on a version whose
    question or item the current text no longer has. ``answers_only``: the
    answered questions, the operator's ticks and the comments, no text.
    ``seen``: how many acts of the operator this read holds; the MCP tool
    hands it back as the chat's read (mark_read). A read here marks nothing:
    it names no chat it could trust."""
    seen = acts_count(store, note_id)
    full = one(store, note_id)
    items = parse(note_id, full["body"])["items"]
    m = full["marks"]
    did = []
    for it in items:
        if it["type"] == "check":
            if answers_only and it["id"] not in m["ticks"]:
                continue
            did.append({"item": it["text"], "section": it["section"], "ticked": bool(m["ticks"].get(it["id"], it["done"]))})
        elif it["type"] == "choice":
            a = m["answers"].get(it["id"])
            if answers_only and a is None:
                continue
            did.append({"question": it["question"], "section": it["section"], "options": it["options"],
                        "answer": None if a is None else {"number": a + 1, "option": it["options"][a] if a < len(it["options"]) else ""}})
        elif it["type"] == "copy" and not answers_only:
            did.append({"copy": it["title"], "copied_at": m["copied"].get(it["id"], "")})
    earlier = [_earlier_line(e) for e in m.get("earlier", [])]
    if answers_only:
        return {"id": note_id, "title": full["title"], "version": full["versions"], "operator": did,
                "earlier": earlier, "comments": full["comments"], "seen": list(seen)}
    keep = ("id", "project", "kind", "title", "task", "entrypoint", "versions", "updated", "chat", "open",
            "replaced_by", "replaces", "archived_at", "body", "comments")
    return {**{k: full[k] for k in keep}, "images": [{"id": i["id"], "caption": i["caption"]} for i in full["images"]],
            "operator": did, "earlier": earlier, "seen": list(seen)}


# What each chat had seen of the operator's acts on a note when it last read
# it: (marks, comments) row counts of the note — both ledgers only grow, so
# an act is new to a chat when its place in the ledger is past the count the
# chat saw. Order by count, never by clock: two events of one second are not
# ordered by their stamps. Set only by a call that carries the chat's
# identity through the MCP gate: its read (mark_read) or its refused write.
# Kept in memory: after a restart a chat has seen nothing, so its next
# version is refused once, with every act of the operator on the note listed.
_SEEN: dict[tuple[str, str, str], tuple[int, int]] = {}


def mark_read(store: ViewStore, note_id: str, body: Any) -> dict[str, Any]:
    """A chat read the note (notes {id}): it has seen the acts the read held
    (``seen``, as for_agent gave it, at most what the ledgers hold now)."""
    if not isinstance(body, dict):
        raise NoteRefused("send the body as a JSON object")
    who = identity_of(body)
    if not is_agent(who):
        raise NoteRefused("agent_id is required: the chat that read the note")
    row = _need(store, note_id)
    named = _text(body, "project", 80)
    if named:
        _member_of_row(store, {"project": named}, who)
        if named != str(row.get("project") or ""):
            raise NoteRefused(f"{note_id} is a note of {row.get('project')}, not of {named}")
    _member_of_row(store, row, who)
    raw = body.get("seen")
    if (not isinstance(raw, list) or len(raw) != 2
            or any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in raw)):
        raise NoteRefused("seen is the pair notes {id} gave: [marks, comments]")
    now = acts_count(store, note_id)
    got = (min(raw[0], now[0]), min(raw[1], now[1]))
    key = (str(store.data_root), note_id, who)
    old = _SEEN.get(key, (0, 0))
    _SEEN[key] = (max(old[0], got[0]), max(old[1], got[1]))
    return {"id": note_id, "seen": list(_SEEN[key])}


def acts_count(store: Any, note_id: str, *, for_write: bool = False) -> tuple[int, int]:
    return (sum(1 for r in _rows(store, MARKS_FILE, for_write=for_write) if r.get("note_id") == note_id),
            sum(1 for r in _rows(store, COMMENTS_FILE, for_write=for_write) if r.get("note_id") == note_id))


def _unread_acts(store: ViewStore, row: dict[str, Any], who: str) -> tuple[list[dict[str, Any]], tuple[int, int]]:
    """The operator's acts on a note this chat has not read: past what it
    saw at its last read (all of them when no read is known). Copies are not
    news. Each as the agent reads it: the question and the answer, the item
    and its tick, the comment and what it was on."""
    nid = str(row["id"])
    marks = [r for r in _rows(store, MARKS_FILE, for_write=True) if r.get("note_id") == nid]
    comments = [r for r in _rows(store, COMMENTS_FILE, for_write=True) if r.get("note_id") == nid]
    now = (len(marks), len(comments))
    seen = _SEEN.get((str(store.data_root), nid, who), (0, 0))
    new_marks, new_comments = marks[seen[0]:], comments[seen[1]:]
    new_marks = [r for r in new_marks if r.get("kind") in ("tick", "answer")]
    if not new_marks and not new_comments:
        return [], now
    vs = versions_of(store, nid, for_write=True)
    items = parse(nid, text_of(store, row, versions=vs, for_write=True))["items"]
    from . import notecarry
    # Placed and shown as the page does (notecarry.describe): the same item, the same option.
    out = notecarry.describe(notecarry.Chain(store, nid, vs, items), marks, new_marks)
    for c in new_comments:
        out.append({"comment": c.get("text") or "", "on": c.get("label") or "the note", "section": c.get("section") or "",
                    "version": as_int(c.get("version"), 1), "at": c.get("at") or ""})
    return out, now


def listing(store: ViewStore, project: str = "", task: str = "") -> dict[str, Any]:
    # The notes only: a list shows no comments and no chips, so it does not read them (a feed does).
    notes, _marks, _shelf, _raw = _notes(store, project, task, False)
    return {"notes": [{k: n[k] for k in ("id", "project", "kind", "title", "task", "entrypoint", "versions", "updated",
                                         "chat", "open", "replaced_by", "words")} for n in notes]}


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _image_kind(raw: bytes) -> str:
    from .entrypointlib import _image_kind as kind
    return kind(raw)


def _decode_image(item: Any, i: int) -> tuple[bytes, str, str, str]:
    """(bytes, ext, caption, name) of one picture of a write; refused when it is not an image."""
    if not isinstance(item, dict):
        raise NoteRefused(f"image {i}: an object with data_base64, caption and the name the text uses")
    data = item.get("data_base64")
    if not isinstance(data, str) or not data.strip():
        raise NoteRefused(f"image {i}: data_base64 is the image, base64 text")
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        raise NoteRefused(f"image {i}: data_base64 is not valid base64") from None
    if not raw:
        raise NoteRefused(f"image {i}: the image is empty")
    if len(raw) > limits.MAX_IMAGE_BYTES:
        raise NoteRefused(f"image {i}: over {limits.MAX_IMAGE_BYTES // (1024 * 1024)}MB")
    ext = _image_kind(raw)
    if not ext:
        raise NoteRefused(f"image {i}: not a PNG, JPEG, GIF or WebP image")
    caption = item.get("caption")
    if caption is not None and not isinstance(caption, str):
        raise NoteRefused(f"image {i}: caption is text")
    name = item.get("name")
    if name is not None and not isinstance(name, str):
        raise NoteRefused(f"image {i}: name is text")
    return raw, ext, " ".join(str(caption or "").split())[:CAPTION_MAX], str(name or "").strip()


@contextmanager
def _image_writer(store: ViewStore) -> Iterator[
    tuple[dict[str, dict[str, str]], Callable[[dict[str, Any]], None]]
]:
    path = store.data_root / IMAGES_FILE
    with acquire_flock(lock_path(path), mode="a"):
        rows = {r["id"]: r for r in _rows(store, IMAGES_FILE, for_write=True) if r.get("id")}
        yield rows, prepare_append(path, NOTE_IMAGE_COLUMNS)


def _image_id(note_id: str, raw: bytes) -> str:
    return _mint("ni_", 10, note_id, hashlib.sha256(raw).hexdigest())


def _store_image(store: ViewStore, note_id: str, raw: bytes, ext: str, caption: str, agent: str,
                 rows: dict[str, dict[str, str]], append: Callable[[dict[str, Any]], None]) -> dict[str, str]:
    from .story_images import dimensions
    iid = _image_id(note_id, raw)
    if iid in rows:
        return rows[iid]
    rel = f"{IMAGES_DIR}/{note_id}/{iid}.{ext}"
    path = store.data_root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, raw)
    w, h = dimensions(raw)
    rec = {"id": iid, "note_id": note_id, "file": rel, "caption": caption, "at": now_iso(), "agent_id": agent,
           "width": str(w or ""), "height": str(h or ""), "removed_at": ""}
    append(rec)
    rows[iid] = rec
    return rec


def _with_ids(text: str, name: str, iid: str) -> str:
    """The text's reference to a picture by its file name or path becomes its id."""
    if not name:
        return text
    forms = {name, Path(name).name}
    for f in sorted(forms, key=len, reverse=True):
        text = text.replace(f"]({f})", f"]({iid})")
    return text


def add_image(store: ViewStore, note_id: str, body: Any) -> dict[str, Any]:
    """One picture for a note an agent wrote or will write the next version of."""
    if not isinstance(body, dict):
        raise NoteRefused("send the body as a JSON object")
    who = identity_of(body)
    if not is_agent(who):
        raise NoteRefused("agent_id is required: the chat that adds the picture")
    row = _need(store, note_id, for_write=True)
    _member_of_row(store, row, who)
    with _image_writer(store) as (rows, append):
        if sum(r.get("note_id") == note_id and not str(r.get("removed_at") or "").strip()
               for r in rows.values()) >= IMAGES_MAX:
            raise NoteRefused(f"{note_id} holds {IMAGES_MAX} pictures already")
        raw, ext, caption, _name = _decode_image(body, 1)
        rec = _store_image(store, note_id, raw, ext, caption, who, rows, append)
    return {"image": {"id": rec["id"], "caption": rec.get("caption") or ""},
            "markdown": f"![{rec.get('caption') or ''}]({rec['id']})",
            "next": f"put the markdown line in the next version of {note_id} (note_write with id), "
                    "or the id on a line of a ```gallery block"}


def _member_of_row(store: ViewStore, row: dict[str, Any], who: str) -> None:
    """An agent writes on a note of its member projects only."""
    ok, line = memberships.may_write_row(store, who, str(row.get("project") or ""), "note")
    if not ok:
        raise NoteRefused(line)


def _home(store: ViewStore, agent: str) -> str:
    view = memberships.agent_view(store, agent)
    return view.home if view is not None else ""


def write(store: ViewStore, body: Any, *, report_for: str = "") -> dict[str, Any]:
    """A new note, or (with ``id``) the next version of one. The agent's
    chat and project are stamped by the MCP tool. Tied to a topic, the
    write runs under the topics' lock: the archive check below and the
    note's commit are one step."""
    if not isinstance(body, dict):
        raise NoteRefused("send the body as a JSON object")
    if not body.get("entrypoint_id"):
        return _write_with_key(store, body, report_for=report_for)
    from . import entrypointlib as E
    with E.topic_lock(store, identity_of(body)):
        return _write_with_key(store, body, report_for=report_for)


def _unfinished_unkeyed_version(
    store: ViewStore, who: str, project: str, note_id: str, title: str, kind: str, text: str,
) -> dict[str, str] | None:
    for version in reversed(_rows(store, VERSIONS_FILE, for_write=True)):
        file = version.get("file")
        vn = as_int(version.get("n"))
        if not file or Path(file).stem != f"v{vn:03d}":
            continue
        if version.get("agent_id") != who or version.get("kind") != kind or version.get("title") != title:
            continue
        vn_id = str(version.get("note_id") or "")
        if note_id and vn_id != note_id:
            continue
        if not note_id and vn != 1:
            continue
        current = row_of(store, vn_id, for_write=True)
        if not note_id and current is not None:
            continue
        if note_id and (current is None or current.get("project") != project or as_int(current.get("versions_n")) >= vn):
            continue
        saved = resolve_under(store.data_root, file)
        if saved is not None and saved.is_file() and saved.read_text(encoding="utf-8") == text:
            return version
    return None


def _write_with_key(store: ViewStore, body: dict[str, Any], *, report_for: str) -> dict[str, Any]:
    who = identity_of(body)
    key = writekeys.key(body, who)
    if not key:
        with acquire_flock(store.data_root / WRITE_LOCK, mode="a"):
            return _write(store, body, report_for=report_for, locked=True)

    fingerprint = writekeys.digest({k: v for k, v in body.items() if k not in ("request_id", "agent_id", "actor")})
    with acquire_flock(store.data_root / WRITE_LOCK, mode="a"):
        for version in _rows(store, VERSIONS_FILE, for_write=True):
            file = version.get("file")
            if not file:
                continue
            _, match, payload = Path(file).stem.partition(f"-{key}-")
            if not match:
                continue
            if payload != fingerprint:
                raise writekeys.conflict()
            note_id, n = version["note_id"], int(version["n"])
            row = row_of(store, note_id, for_write=True)
            if row is None or as_int(row.get("versions_n")) < n:
                # The immutable version was accepted before the note row or
                # its current document was published. Finish that same write.
                answer = _write(store, body, report_for=report_for, request=(key, fingerprint), recovery=version)
            else:
                _member_of_row(store, row, who)
                saved = resolve_under(store.data_root, version["file"])
                if saved is None:
                    raise NoteRefused("the accepted note version has an invalid file reference")
                parsed = parse(note_id, saved.read_text(encoding="utf-8"))
                answer = _note_answer(note_id, n, version["title"], version["kind"], row["project"],
                                      str(row.get("task_id") or ""), str(row.get("entrypoint_id") or ""),
                                      parsed, marks_of(store, {note_id}, for_write=True))
            return {**answer, "existing": True}
        return _write(store, body, report_for=report_for, request=(key, fingerprint))


def _write(store: ViewStore, body: dict[str, Any], *, report_for: str = "",
           request: tuple[str, str] | None = None, recovery: dict[str, str] | None = None,
           locked: bool = False) -> dict[str, Any]:
    who = identity_of(body)
    if not is_agent(who):
        raise NoteRefused("agent_id is required: notes are written by an agent's chat through note_write")
    project = str(body.get("project") or "").strip() or _home(store, who)
    if not project or not chatstore.is_code(project) or not (store.data_root / "projects" / project).is_dir():
        raise NoteRefused(f"project {project or '(none)'} is not one Slightly Parallel knows")
    note_id = _text(body, "id", 44)
    text = _text(body, "text", TEXT_MAX, required=True, what="the note's markdown")
    title = _text(body, "title", TITLE_MAX)
    kind = _text(body, "kind", 20)
    task_id = _text(body, "task_id", 20)
    ep_id = _text(body, "entrypoint_id", 20)
    replaces = _text(body, "replaces", 200)
    row = None
    if note_id:
        row = row_of(store, note_id, for_write=True)
        if row is None:
            raise NoteRefused(f"{note_id} is not a note; leave id out to write a new one")
        if str(row.get("archived_at") or "").strip():
            raise NoteRefused(f"{note_id} is archived by the operator; write a new note instead")
        # The report route already authorizes updating the task. That permits
        # revising this agent's own attached report, including cross-project tasks.
        if not (report_for and row.get("task_id") == report_for and row.get("agent_id") == who
                and kind_of(row) == "report"):
            _member_of_row(store, row, who)
        # The next version stays in its note's project, whatever the body names.
        project = str(row.get("project") or "") or project
        kind = kind or kind_of(row)
        task_id = task_id if "task_id" in body else str(row.get("task_id") or "")
        ep_id = ep_id if "entrypoint_id" in body else str(row.get("entrypoint_id") or "")
        replaces = replaces if "replaces" in body else str(row.get("replaces") or "")
    if kind not in NOTE_KINDS:
        raise NoteRefused(f"kind is one of {', '.join(NOTE_KINDS)}")
    # For an attached report, its route already found this task in the CSV
    # under the task lock. Older task IDs may predate the hex ID format.
    attached_report = bool(report_for and task_id == report_for and kind == "report")
    if task_id and not attached_report:
        if not re.match(r"^tk_[0-9a-f]{8}$", task_id) or _task_row(store, task_id) is None:
            raise NoteRefused(f"{task_id} is not a task; give the tk_… id of the task the note is for, or leave it out")
    if ep_id:
        from . import entrypointlib as E
        ep = E.entry_of(store, ep_id)
        if ep is None:
            raise NoteRefused(f"{ep_id} is not an entry point; leave entrypoint_id out or give an ep_… of the project")
        if ep.get("project") and ep.get("project") != project:
            raise NoteRefused(f"{ep_id} is an entry point of {ep.get('project')}, not of {project}")
        # A note newly tied to an archived topic is refused; a
        # next version of a note already tied to it keeps the tie.
        if E.archived_at(ep) and (row is None or ep_id != str(row.get("entrypoint_id") or "")):
            raise NoteRefused(E.archived_line(ep))
    olds =[x.strip() for x in replaces.split(",") if x.strip()]
    for old in olds:
        r = row_of(store, old, for_write=True)
        if r is None or r.get("project") != project or old == note_id:
            raise NoteRefused(f"replaces: {old} is not an older note of {project}")
    raw_images = body.get("images") or []
    if not isinstance(raw_images, list):
        raise NoteRefused("images is a list of {data_base64, caption, name}")
    if len(raw_images) > IMAGES_PER_WRITE:
        raise NoteRefused(f"at most {IMAGES_PER_WRITE} pictures in one write; add more with note_image")
    decoded = [_decode_image(item, i + 1) for i, item in enumerate(raw_images)]
    bases = [Path(d[3]).name for d in decoded if d[3]]
    if len(bases) != len(set(bases)):
        raise NoteRefused("two pictures of one write have the same file name; rename one, the text refers to them by name")
    base = body.get("base")
    if base not in (None, "") and (isinstance(base, bool) or not str(base).isdigit()):
        raise NoteRefused("base is the version number you read and changed")
    # The title: the text's own first line `# …`, else the one given, written in.
    first = text.replace("\r\n", "\n").split("\n", 1)
    if first[0].startswith("# "):
        title = first[0][2:].strip()[:TITLE_MAX] or title
    elif title:
        text = f"# {title}\n\n{text}"
    else:
        raise NoteRefused("a note has a title: the text's first line `# Title`, or title")
    if not report_for:
        _refuse_alike(text)
    write_lock = nullcontext() if (request or locked) else acquire_flock(store.data_root / WRITE_LOCK, mode="a")
    unkeyed_recovered = False
    with write_lock, ExitStack() as locks:
        if recovery is None and request is None:
            expected_text = text
            if note_id and decoded:
                for raw, _ext, _cap, name in decoded:
                    expected_text = _with_ids(expected_text, name, _image_id(note_id, raw))
            if not decoded or note_id:
                recovery = _unfinished_unkeyed_version(store, who, project, note_id, title, kind, expected_text)
                unkeyed_recovered = recovery is not None
        if base not in (None, "") and row is not None and not (request and recovery is not None):
            now_n = len(versions_of(store, note_id, for_write=True)) or 1
            expected_base = (int(recovery["n"]) - 1) if recovery is not None else now_n
            if int(str(base)) != expected_base:
                raise NoteRefused(f"{note_id} is at v{now_n} now, not v{base}: another chat wrote a version since. "
                                  "Read it with notes {id} and write yours on top of it. Nothing was written")
        if row is not None and recovery is None and not report_for:
            _refuse_unread(store, row, who)
        at = recovery["at"] if recovery is not None else now_iso()
        if recovery is not None:
            note_id = recovery["note_id"]
        if not note_id:
            # Random, not from the text: one chat writing two notes of one title in a minute gets two ids.
            while True:
                note_id = "nt_" + secrets.token_hex(4)
                if row_of(store, note_id, for_write=True) is None:
                    break
        if row is not None:
            latest_row = row_of(store, note_id, for_write=True)
            if latest_row is None:
                raise NoteRefused(f"{note_id} is no longer a note")
            if str(latest_row.get("archived_at") or "").strip():
                raise NoteRefused(f"{note_id} is archived by the operator; write a new note instead")
            row = latest_row
        if row is not None and recovery is None:
            current = images_of(store, note_id, for_write=True)
            count = len(current) + len(decoded)
            if request:
                expected = {_image_id(note_id, raw) for raw, *_ in decoded}
                count = len(expected.union(image["id"] for image in current))
            if count > IMAGES_MAX:
                raise NoteRefused(f"{note_id} would hold more than {IMAGES_MAX} pictures")
        if request and recovery is None:
            note_id = writekeys.reserve(store.data_root, "note", *request, note_id)
        ent = ENTITIES["note"]
        md_ref = f"{ent.detail_dir}/{note_id}.md"
        note_path = store.data_root / ent.csv
        version_path = store.data_root / VERSIONS_FILE
        locks.enter_context(acquire_flock(lock_path(version_path), mode="a"))
        n = int(recovery["n"]) if recovery else len(versions_of(store, note_id, for_write=True)) + 1
        append_version = prepare_append(version_path, NOTE_VERSION_COLUMNS)
        marks = marks_of(store, {note_id}, for_write=True)
        image_writer = locks.enter_context(_image_writer(store)) if decoded and recovery is None else None
        marker = f"-{request[0]}-{request[1]}" if request else ""
        rel = recovery["file"] if recovery else f"{ent.detail_dir}/{note_id}/v{n:03d}{marker}.md"
        fields = {"title": title, "kind": kind, "task_id": task_id, "entrypoint_id": ep_id, "replaces": ",".join(olds),
                  "versions_n": str(n), "updated_at": at, "updated_by": who, "md_ref": md_ref}
        p: dict[str, Any] = {}

        def write_payload() -> None:
            revised_text = text
            if image_writer is not None:
                for raw, ext, caption, name in decoded:
                    rec = _store_image(store, note_id, raw, ext, caption, who, *image_writer)
                    revised_text = _with_ids(revised_text, name, rec["id"])
            if recovery is not None:
                saved = resolve_under(store.data_root, rel)
                if saved is None:
                    raise NoteRefused("the accepted note version has an invalid file reference")
                revised_text = saved.read_text(encoding="utf-8")
            p.update(parse(note_id, revised_text))
            if recovery is None:
                atomic_write(store.data_root / rel, revised_text)
                append_version({
                    "id": f"{note_id}#{n}", "note_id": note_id, "n": str(n), "at": at, "agent_id": who,
                    "title": title, "kind": kind, "words": str(p["words"]), "file": rel})
            atomic_write(store.data_root / md_ref, build_detail(
                {"title": title, "kind": kind, "project": project, "version": n,
                 "l2": p["lead"], "l4": _escaped(revised_text)}, note_id))

        if row is None:
            locks.enter_context(acquire_flock(lock_path(note_path), mode="a"))
            append_note = prepare_append(note_path, ent.columns)
            date = f"{at[2:4]}{at[5:7]}-{at[8:10]}"
            write_payload()
            append_note({
                "id": note_id, "created_date": date, "created_time": at[11:16], "project": project,
                "agent_id": who, "tags": "", "archived_at": "", **fields})
        else:
            def change(rows: list[dict[str, str]]) -> bool:
                for r in rows:
                    if r.get("id") == note_id:
                        write_payload()
                        r.update(fields)
                        return True
                return False

            if not rewrite_rows(note_path, ent.columns, change):
                raise NoteRefused(f"{note_id} is no longer a note")
        after = marks
        if row is not None:
            after = settled_marks(store, {"id": note_id}, mark_rows(store, {note_id}, for_write=True).get(note_id, []),
                                  versions=versions_of(store, note_id, for_write=True), items=p["items"])
    answer = _note_answer(note_id, n, title, kind, project, task_id, ep_id, p, after)
    was = {(e["kind"], e["item"], e["version"]) for e in marks.get("earlier", [])}
    left = [_earlier_line(e) for e in after.get("earlier", []) if (e["kind"], e["item"], e["version"]) not in was]
    if left:
        answer["orphaned"] = left
        answer["orphaned_line"] = (
            f"{len(left)} of the operator's answers or ticks were on questions or items this version no longer has "
            "(or has with other options). The page shows them as answers to the earlier version; ask the "
            "operator again in the note if they still matter.")
    return {**answer, "existing": True} if unkeyed_recovered else answer


def _refuse_alike(text: str) -> None:
    """Two questions (or two checklist lines) of one version that read the
    same — the same text and options, in any sections — are one item to the
    page and to a mark: the operator could not answer them apart. Such a
    version is refused, both places named. Notes written before this keep
    theirs; answers on them show in the history (notecarry.place)."""
    seen: dict[str, dict[str, Any]] = {}
    for it in parse("nt_check", text)["items"]:
        if it["type"] not in ("choice", "check"):
            continue
        other = seen.setdefault(it["id"], it)
        if other is not it:
            what = "question" if it["type"] == "choice" else "checklist line"
            said = it.get("question") or it.get("text") or ""
            where = " and ".join(f"«{x.get('section') or '(before the first section)'}»" for x in (other, it))
            raise NoteRefused(
                f"two {what}s read the same: «{said}» in {where}. The operator could not answer them apart. "
                f"Make the texts differ, for example name the section in the {what}. Nothing was written")


def _act_line(a: dict[str, Any]) -> str:
    when = str(a.get("at") or "")[11:16]
    where = " · ".join(x for x in (f"in «{a['section']}»" if a.get("section") else "",
                                   f"an answer to {a['earlier_version']}, not carried to this one"
                                   if a.get("earlier_version") else "") if x)
    where = f" ({where})" if where else ""
    if "question" in a:
        ans = a.get("answer")
        said = f"{ans['number']}. {ans['option']}" if ans else "answer taken back"
        return f"- {when} «{a['question']}»{where} → {said}"
    if "comment" in a:
        on = a.get("on") or "the note"
        return f"- {when} comment on «{on}» (v{a.get('version')}): {a['comment']}"
    return f"- {when} «{a.get('item')}»{where} {'ticked' if a.get('ticked') else 'unticked'}"


def _refuse_unread(store: ViewStore, row: dict[str, Any], who: str) -> None:
    """A next version over acts of the operator this chat has not read is
    refused, and the refusal carries them: it counts as the read, so the
    same write again goes through."""
    nid = str(row["id"])
    acts, now = _unread_acts(store, row, who)
    _SEEN[(str(store.data_root), nid, who)] = now
    if not acts:
        return
    lines = "\n".join(_act_line(a) for a in acts)
    raise NoteRefused(
        f"{nid}: the operator answered in the note after you last read it. Nothing was written. "
        f"What they did:\n{lines}\nTake it into your version, then write it again (the same call goes through now).")


def _note_answer(note_id: str, n: int, title: str, kind: str, project: str, task_id: str, ep_id: str,
                 p: dict[str, Any], marks: dict[str, Any]) -> dict[str, Any]:
    waits = open_of(kind, p["items"], marks)
    return {"id": note_id, "version": n, "title": title, "kind": kind, "project": project,
            "task": task_id, "entrypoint": ep_id, "words": p["words"], "open": waits,
            "unknown_images": [s for it in p["items"] if it["type"] == "gallery" for s in
                               (x["src"] for x in it["shots"]) if not IMAGE_ID_RE.match(s)],
            "page": f"/notes?note={note_id}",
            "reply": f"In the chat, say in one line what the note is for and give its id: {note_id}."}


_SECTION_LINE = re.compile(r"^(\s*##\s+)(L[234]\b)", re.M | re.I)


def _escaped(text: str) -> str:
    """The text as the detail document keeps it for search and the lens: a
    line of its own that reads like the document's `## L2` / `## L4` heading
    is kept from splitting it (a zero-width space before the L). The
    versions keep the text as written; the page reads those."""
    return _SECTION_LINE.sub("\\1\u200b\\2", text)


def archive(store: ViewStore, note_id: str, on: bool) -> dict[str, str]:
    _need(store, note_id, for_write=True)
    ent = ENTITIES["note"]
    # The date as #undo stamps it (undolib._archive), so restore and the lists agree.
    stamp = today_yymm_dd() if on else ""
    out: dict[str, str] = {}

    def change(rows: list[dict[str, str]]) -> bool:
        for r in rows:
            if r.get("id") == note_id:
                r["archived_at"] = stamp
                out.update(r)
                return True
        return False

    rewrite_rows(store.data_root / ent.csv, ent.columns, change)
    if on:
        from . import notesubs
        notesubs.cancel_pending(store, note_id)
    return out
