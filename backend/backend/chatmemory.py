"""Chat memory: fragment sessions, topics, depths (log/quotes/highlights/full), and Task Thread entries.

Reads are strictly P10-pure: they never create directories, lockfiles, or database files.
Writes serialize under ``hookshared.locked(chat_folder / "memory" / "state")`` and validate
every input before touching disk so any 4xx refusal leaves the data folder byte-for-byte unchanged.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from fastapi import HTTPException

from . import (
    actors,
    chatmarkup_core,
    chatstore,
    corelib,
    hookshared,
    mcp_memory_context,
    memberships,
    memory_index,
    memory_invalidation,
    memory_lineage,
    memory_scoring,
    msgledger,
    writekeys,
)
from .date_utils import now_iso
from .db import ViewStore

DISCLAIMER_AGENT = "Интерпретация агента, возможны ошибки"
VALID_DEPTHS = ("log", "quotes", "highlights")

_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_TASK_ID_RE = re.compile(r"^tk_[A-Za-z0-9_-]{4,64}(?:\.\d+)?$")
_CORE_ID_RE = re.compile(r"^cr_[A-Za-z0-9_-]{4,64}$")
_TOPIC_ID_RE = re.compile(r"^tp_\d{2,6}$")
_FRAG_ID_RE = re.compile(r"^fr_\d{2,6}$")
_NEW_TOPIC_RE = re.compile(r"^new(?::([A-Za-z0-9_.-]{1,64}))?$")
_WHERE_FILE_RE = re.compile(r"^([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,12}|[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+/?)")
_ASCII_DIGITS_RE = re.compile(r"^[0-9]{1,9}$")
_SP_MSG_ID_RE = re.compile(r"<sp-message\b[^>]*\bid=[\"']?(msg_[A-Za-z0-9_.-]+)[\"']?", re.IGNORECASE)
_TURN_INCOMING_FILENAME = "turn_incoming.json"
_PENDING_WRITE_FILENAME = chatmarkup_core.PENDING_WRITE_FILENAME
_MAX_TURN_NUM = 999_999_999
_MAX_TURN_SPAN = 5000
_SNAPSHOT_READ_ATTEMPTS = 5
_FULL_MSG_CHAR_MAX = 240
_FULL_MSG_RATIO_MIN = 0.85
_SNIPPET_FALLBACK_MAX = 280
_MAX_WORK_DESC_CHARS = 200
_GIT_TAIL_READ_BYTES = 8192
_MAX_IMPORTANCE = 4
_HIGH_WEIGHT_MIN = 3


class ChatMemoryRefused(ValueError):
    """A 422/403 validation refusal that leaves disk untouched."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


def estimate_tokens(text: str) -> int:
    """Deterministic token estimate aligned with Cyrillic + ASCII BPE density."""
    if not text:
        return 0
    ascii_n = len(text) if text.isascii() else len(text.encode("ascii", "ignore"))
    non_ascii_n = len(text) - ascii_n
    return max(1, round(ascii_n / 3.8 + non_ascii_n / 2.3))


def extract_where_files(where_items: list[str]) -> list[str]:
    """Extract referenced file/folder paths from ``work.where`` entries in order."""
    out: list[str] = []
    for raw in where_items:
        s = (raw or "").strip().lstrip("-•* ").strip()
        if not s:
            continue
        # Strip backticks around leading path if present.
        if s.startswith("`") and "`" in s[1:]:
            head = s[1 : s.index("`", 1)].strip()
        else:
            head = re.split(r"\s+(?:—|--|-|:)\s+|::|:\d", s, maxsplit=1)[0].strip()
        head = head.strip("`")
        m = _WHERE_FILE_RE.match(head)
        cand = m.group(1) if m else ""
        if cand and cand not in out:
            out.append(cand)
    return out


def _validate_agent_id(agent_id: str) -> str:
    aid = (agent_id or "").strip()
    if not _AGENT_ID_RE.fullmatch(aid) or ".." in aid:
        raise LookupError(f"chat not found: {agent_id}")
    return aid


def _resolve_chat_folder(store: ViewStore, agent_id: str, project: str = "", *,
                         request: memberships.RequestMembership | None = None) -> tuple[str, Path]:
    aid = _validate_agent_id(agent_id)
    code = (project or "").strip()
    if code:
        if not chatstore.is_code(code):
            raise ChatMemoryRefused(f"invalid project code: {code}")
        folder = chatstore.folder(store.data_root, code, aid)
        if folder.is_dir():
            return code, folder
        matches = list(chatstore.folders_of(store.data_root, aid))
        if matches and code in memberships.current(store, request=request).members(aid):
            return code, matches[0][1]
        proj_dir = chatstore.project_dir(store.data_root, code)
        if not proj_dir.is_dir():
            raise LookupError(f"project not found: {code}")
        raise LookupError(f"chat not found: {aid}")

    matches = list(chatstore.folders_of(store.data_root, aid))
    if not matches:
        raise LookupError(f"chat not found: {aid}")
    return matches[0][0], matches[0][1]


def parse_turns_spec(raw: Any, *, field_name: str = "turns") -> list[int]:
    """Accept ``[38, 39, 41]`` or ``'38-39, 41'`` and return sorted unique positive ints."""
    nums: set[int] = set()
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, int) or item < 1 or item > _MAX_TURN_NUM:
                raise ChatMemoryRefused(f"{field_name} must contain positive integer turn numbers")
            nums.add(item)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            raise ChatMemoryRefused(f"{field_name} cannot be empty")
        for part in re.split(r"[,;]+", s):
            tok = part.strip()
            if not tok:
                continue
            if "-" in tok or "–" in tok:
                sep = "–" if "–" in tok else "-"
                pieces = [p.strip() for p in tok.split(sep)]
                if len(pieces) != 2 or not all(_ASCII_DIGITS_RE.fullmatch(p) for p in pieces):
                    raise ChatMemoryRefused(f"invalid turn range in {field_name}: {tok[:40]}")
                try:
                    lo, hi = int(pieces[0]), int(pieces[1])
                except ValueError as exc:
                    raise ChatMemoryRefused(f"invalid turn range in {field_name}: {tok[:40]}") from exc
                if lo < 1 or hi < lo or (hi - lo) > _MAX_TURN_SPAN:
                    raise ChatMemoryRefused(f"invalid turn range in {field_name}: {tok[:40]}")
                nums.update(range(lo, hi + 1))
            elif _ASCII_DIGITS_RE.fullmatch(tok):
                try:
                    v = int(tok)
                except ValueError as exc:
                    raise ChatMemoryRefused(f"invalid turn number in {field_name}: {tok[:40]}") from exc
                if v < 1:
                    raise ChatMemoryRefused(f"{field_name} must contain positive turn numbers")
                nums.add(v)
            else:
                raise ChatMemoryRefused(f"invalid turn number in {field_name}: {tok[:40]}")
    else:
        raise ChatMemoryRefused(f"{field_name} must be a list of integers or a range string like '38-40'")

    if not nums:
        raise ChatMemoryRefused(f"{field_name} must name at least one turn")
    return sorted(nums)


def _ensure_turns_exist(turn_nums: list[int], turns_by_n: dict[int, dict[str, Any]], *, field_name: str) -> None:
    for n in turn_nums:
        if n not in turns_by_n:
            raise ChatMemoryRefused(f"turn {n} in {field_name} does not exist in this chat")


def _validate_tasks(raw: Any, *, field_name: str = "tasks") -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ChatMemoryRefused(f"{field_name} must be a list of task IDs (tk_…)")
    out: list[str] = []
    for item in raw:
        tid = item.strip()
        if not tid:
            continue
        if not _TASK_ID_RE.fullmatch(tid):
            raise ChatMemoryRefused(f"invalid task ID in {field_name}: {tid}")
        if tid not in out:
            out.append(tid)
    return out


def _validate_cores(store: ViewStore, project: str, raw: Any, *, field_name: str = "cores") -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ChatMemoryRefused(f"{field_name} must be a list of real project core IDs (cr_…)")
    known_cores = {
        str(r.get("id") or "")
        for r in corelib._rows(store, corelib.CORES_FILE)
        if str(r.get("project") or "") == project and r.get("id")
    }
    out: list[str] = []
    for item in raw:
        cid = item.strip()
        if not cid:
            continue
        if not _CORE_ID_RE.fullmatch(cid) or cid not in known_cores:
            raise ChatMemoryRefused(f"unknown core in project {project}: {cid}")
        if cid not in out:
            out.append(cid)
    return out


def _validate_work(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ChatMemoryRefused("work must be an object with {desc, where?, findings?}")
    allowed = {"desc", "where", "findings"}
    extra = sorted(set(raw) - allowed)
    if extra:
        raise ChatMemoryRefused(f"work takes only desc, where, findings (unexpected: {', '.join(extra)})")
    desc = raw.get("desc")
    if not isinstance(desc, str) or not desc.strip():
        raise ChatMemoryRefused("work.desc must be a non-empty descriptive string")
    desc_clean = desc.strip()
    if len(desc_clean) > _MAX_WORK_DESC_CHARS:
        raise ChatMemoryRefused(f"work.desc is {len(desc_clean)} chars (maximum {_MAX_WORK_DESC_CHARS} chars)")

    where_raw = raw.get("where")
    where_list: list[str] = []
    if where_raw is not None:
        if not isinstance(where_raw, list) or not all(isinstance(x, str) for x in where_raw):
            raise ChatMemoryRefused("work.where must be a list of strings")
        where_list = [x.strip() for x in where_raw if x.strip()]

    findings_raw = raw.get("findings")
    findings_list: list[str] = []
    if findings_raw is not None:
        if not isinstance(findings_raw, list) or not all(isinstance(x, str) for x in findings_raw):
            raise ChatMemoryRefused("work.findings must be a list of strings")
        findings_list = [x.strip() for x in findings_raw if x.strip()]

    return {"desc": desc_clean, "where": where_list, "findings": findings_list}


def _latest_git_sha(chat_folder: Path) -> str:
    """Read latest HEAD sha recorded in chat's ``work.jsonl`` or ``meta.json`` without touching git."""
    work_file = chat_folder / "work.jsonl"
    try:
        if work_file.is_file():
            with work_file.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - _GIT_TAIL_READ_BYTES))
                tail = fh.read().decode("utf-8", errors="replace")
            for ln in reversed(tail.split("\n")):
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    for k in ("head", "after_head", "sha", "base_head"):
                        v = obj.get(k)
                        if isinstance(v, str) and len(v) >= 7:
                            return v[:40]
    except OSError:
        pass
    meta = chatmarkup_core.read_json_dict(chat_folder / "meta.json")
    bh = meta.get("base_head")
    return str(bh)[:40] if isinstance(bh, str) else ""


def _docs_consistent(t_doc: dict[str, Any], f_doc: dict[str, Any]) -> bool:
    """True when ``topics_doc`` and ``frags_doc`` come from the same commit generation and have no orphan topic refs."""
    return chatmarkup_core.memory_pair_consistent(t_doc, f_doc)


def _pending_pair_consistent(pending: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return ``(topics_doc, frags_doc)`` from ``pending`` only when both documents and ``tx_id`` are consistent."""
    return chatmarkup_core.pending_memory_pair_consistent(pending)


def _validate_memory_store_doc(doc: Any, *, label: str, is_fragments: bool) -> dict[str, Any]:
    """Strictly validate ``topics.json`` / ``fragments.json`` structure (P17: refuse malformed shapes)."""
    return chatmarkup_core.validate_memory_store_doc_strict(doc, label=label, is_fragments=is_fragments)


def _validate_memory_pair_strict(
    t_doc: Any,
    f_doc: Any,
    *,
    label: str,
    outer_tx_id: Any = None,
    has_outer_tx_id: bool = False,
    require_both_present: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate individual schemas AND cross-document consistency of ``(topics_doc, frags_doc)``."""
    return chatmarkup_core.validate_memory_pair_strict(
        t_doc,
        f_doc,
        label=label,
        outer_tx_id=outer_tx_id,
        has_outer_tx_id=has_outer_tx_id,
        require_both_present=require_both_present,
    )


def _read_pending_pair_strict(pending_path: Path) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    """Strictly read and validate ``.pending_write.json`` if present on disk."""
    return chatmarkup_core.read_pending_memory_pair_strict(pending_path)


def _read_topics_and_fragments_strict(
    mem_dir: Path,
    *,
    lock_held: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read consistent ``(topics_doc, frags_doc)`` strictly, honoring an uncommitted ``.pending_write.json``.

    When ``lock_held=False``, retries transient mid-commit pair interleavings across ``topics.json`` and
    ``fragments.json`` while still failing closed with ``MemoryStorageError`` on any malformed document or
    persistently inconsistent pair.
    """
    pending_path = mem_dir / _PENDING_WRITE_FILENAME
    topics_path = mem_dir / chatmarkup_core.TOPICS_FILENAME
    frags_path = mem_dir / chatmarkup_core.FRAGMENTS_FILENAME
    attempts = 1 if lock_held else _SNAPSHOT_READ_ATTEMPTS

    for attempt in range(attempts):
        p1 = _read_pending_pair_strict(pending_path)
        if p1 is not None:
            return p1[0], p1[1]

        topics_raw = _validate_memory_store_doc(
            chatmarkup_core.read_json_strict(topics_path),
            label=str(topics_path),
            is_fragments=False,
        )
        frags_raw = _validate_memory_store_doc(
            chatmarkup_core.read_json_strict(frags_path),
            label=str(frags_path),
            is_fragments=True,
        )

        if not lock_held:
            p2 = _read_pending_pair_strict(pending_path)
            if p2 is not None:
                return p2[0], p2[1]

        try:
            return _validate_memory_pair_strict(topics_raw, frags_raw, label=str(mem_dir))
        except chatmarkup_core.MemoryStorageError:
            if attempt + 1 < attempts:
                time.sleep(chatmarkup_core.READ_RETRY_DELAY_S)
                continue
            raise
    raise AssertionError("unreachable")


def _read_topics_and_fragments_pure(mem_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """P10-pure lock-free consistent snapshot read of ``(topics_doc, frags_doc)`` with 0 disk writes."""
    pending_path = mem_dir / _PENDING_WRITE_FILENAME
    topics_path = mem_dir / chatmarkup_core.TOPICS_FILENAME
    frags_path = mem_dir / chatmarkup_core.FRAGMENTS_FILENAME
    last_pair: tuple[dict[str, Any], dict[str, Any]] = ({}, {})
    for attempt in range(_SNAPSHOT_READ_ATTEMPTS):
        p1 = _pending_pair_consistent(chatmarkup_core.read_json_dict(pending_path))
        if p1 is not None:
            return p1

        topics_doc = chatmarkup_core.read_json_dict(topics_path)
        frags_doc = chatmarkup_core.read_json_dict(frags_path)

        p2 = _pending_pair_consistent(chatmarkup_core.read_json_dict(pending_path))
        if p2 is not None:
            return p2

        last_pair = (topics_doc, frags_doc)
        if _docs_consistent(topics_doc, frags_doc):
            return topics_doc, frags_doc
        if attempt + 1 < _SNAPSHOT_READ_ATTEMPTS:
            time.sleep(chatmarkup_core.READ_RETRY_DELAY_S)
    t_last, f_last = last_pair
    return (t_last, f_last) if _docs_consistent(t_last, f_last) else ({}, {})


def _heal_pending_write(mem_dir: Path) -> None:
    """Finish applying an interrupted staged write under ``memory_lock`` AFTER full pair validation."""
    pending_path = mem_dir / _PENDING_WRITE_FILENAME
    parsed = _read_pending_pair_strict(pending_path)
    if parsed is None:
        return
    t_doc, f_doc, resolved_tx = parsed
    tx_id = resolved_tx or uuid4().hex
    t_out = {**t_doc, "tx_id": tx_id}
    f_out = {**f_doc, "tx_id": tx_id}
    _validate_memory_pair_strict(
        t_out,
        f_out,
        label=str(pending_path),
        outer_tx_id=tx_id,
        has_outer_tx_id=True,
        require_both_present=True,
    )
    chatmarkup_core.atomic_write_json(mem_dir / chatmarkup_core.TOPICS_FILENAME, t_out)
    chatmarkup_core.atomic_write_json(mem_dir / chatmarkup_core.FRAGMENTS_FILENAME, f_out)
    pending_path.unlink(missing_ok=True)


def _commit_topics_and_fragments(
    mem_dir: Path,
    topics_doc: dict[str, Any],
    frags_doc: dict[str, Any],
) -> None:
    """Stage ``topics_doc`` and ``fragments_doc`` with a shared ``tx_id`` in ``.pending_write.json``,
    apply both files, then unlink staging."""
    tx_id = uuid4().hex
    staged_topics = {**topics_doc, "tx_id": tx_id}
    staged_frags = {**frags_doc, "tx_id": tx_id}
    _validate_memory_pair_strict(
        staged_topics,
        staged_frags,
        label=str(mem_dir),
        outer_tx_id=tx_id,
        has_outer_tx_id=True,
        require_both_present=True,
    )
    pending_path = mem_dir / _PENDING_WRITE_FILENAME
    chatmarkup_core.atomic_write_json(
        pending_path,
        {"tx_id": tx_id, "topics": staged_topics, "fragments": staged_frags},
    )
    chatmarkup_core.atomic_write_json(mem_dir / chatmarkup_core.TOPICS_FILENAME, staged_topics)
    chatmarkup_core.atomic_write_json(mem_dir / chatmarkup_core.FRAGMENTS_FILENAME, staged_frags)
    pending_path.unlink(missing_ok=True)


def _has_trailing_question(text: str) -> bool:
    """True when the trailing paragraph block of ``text`` carries a question or prompt header."""
    if not text:
        return False
    paras = chatmarkup_core.extract_paragraphs(text)
    if not paras:
        return False
    last_s, last_e = paras[-1]
    if "?" in text[last_s:last_e]:
        return True
    if len(paras) >= 2:
        prev_s, prev_e = paras[-2]
        prev_txt = text[prev_s:prev_e]
        if "?" in prev_txt or prev_txt.rstrip().endswith(":"):
            return True
    return False


def _effective_frag_links(fr: dict[str, Any], tp_obj: dict[str, Any] | None, field: str) -> list[str]:
    """Resolve fragment ``tasks`` or ``cores``, honoring explicit detach (``<field>_explicit=True``)."""
    vals = [str(x) for x in (fr.get(field) or []) if x]
    if vals or fr.get(f"{field}_explicit") is True:
        return vals
    tp_vals = [str(x) for x in ((tp_obj or {}).get(field) or []) if x]
    return list(tp_vals) if len(tp_vals) == 1 else []


def _recompute_topic_links(t_obj: dict[str, Any], frag_items: list[dict[str, Any]], *, stamp: str = "") -> None:
    """Recompute a topic's ``tasks`` and ``cores`` union from all fragments currently in that topic."""
    tid = str(t_obj.get("id") or "")
    tasks_union: list[str] = []
    cores_union: list[str] = []
    for fr in frag_items:
        if str(fr.get("topic") or "") != tid:
            continue
        for tk in fr.get("tasks") or []:
            if isinstance(tk, str) and tk and tk not in tasks_union:
                tasks_union.append(tk)
        for cr in fr.get("cores") or []:
            if isinstance(cr, str) and cr and cr not in cores_union:
                cores_union.append(cr)
    t_obj["tasks"] = tasks_union
    t_obj["cores"] = cores_union
    if stamp:
        t_obj["updated_at"] = stamp


def _verified_turn_messages(
    data_root: Path,
    chat_folder: Path,
    agent_id: str,
    raw_turns: list[dict[str, Any]],
    stored_by_turn: dict[str, Any],
    *,
    strict: bool = False,
) -> tuple[dict[int, list[dict[str, str]]], dict[int, dict[str, dict[str, str]]], dict[str, dict[str, str]]]:
    """Build P10-pure verified incoming message tables per turn for ``agent_id``.

    A message is admitted on turn ``tn`` ONLY when ``msgledger`` confirms ``to_agent == agent_id``
    AND ``mid`` is bound to ``tn`` via ``memory/turn_incoming.json``, ``<sp-message>`` in ``chat.md``,
    hook-recorded ``memory/markup.json``, or ``landed_turn`` in the ledger.
    """
    mem_dir = chat_folder / chatmarkup_core.MEMORY_DIRNAME
    inc_path = mem_dir / _TURN_INCOMING_FILENAME
    inc_doc = chatmarkup_core.read_json_strict(inc_path) if strict else chatmarkup_core.read_json_dict(inc_path)
    raw_inc_map = inc_doc.get("by_turn")
    if strict and raw_inc_map is not None:
        if not isinstance(raw_inc_map, dict):
            raise chatmarkup_core.MemoryStorageError(f"{inc_path}: by_turn must be an object")
        for tk_key, inc_val in raw_inc_map.items():
            if not isinstance(inc_val, list) or any(not isinstance(x, str) or not x.strip() for x in inc_val):
                raise chatmarkup_core.MemoryStorageError(f"{inc_path}: by_turn[{tk_key!r}] must be a list of message IDs")
    inc_by_turn: dict[str, Any] = raw_inc_map if isinstance(raw_inc_map, dict) else {}

    candidates_by_turn: dict[int, list[str]] = {}
    for t in raw_turns:
        tn = int(t["turn"])
        cands: list[str] = []
        inc_list = inc_by_turn.get(str(tn))
        if isinstance(inc_list, list):
            for x in inc_list:
                if isinstance(x, str) and x.strip() and x.strip() not in cands:
                    cands.append(x.strip())
        u_txt = str(t.get("user") or "")
        for m_sp in _SP_MSG_ID_RE.finditer(u_txt):
            mid = m_sp.group(1).strip()
            if mid and mid not in cands:
                cands.append(mid)
        t_stored = stored_by_turn.get(str(tn))
        m_stored = t_stored.get("m") if isinstance(t_stored, dict) and isinstance(t_stored.get("m"), list) else []
        for mrec in m_stored:
            if isinstance(mrec, dict):
                mid = str(mrec.get("msg_id") or "").strip()
                if mid and mid not in cands:
                    cands.append(mid)
        candidates_by_turn[tn] = cands

    by_turn_list: dict[int, list[dict[str, str]]] = {}
    by_turn_map: dict[int, dict[str, dict[str, str]]] = {}
    allowed_msg_rows: dict[str, dict[str, str]] = {}

    all_cand_ids = [mid for cands in candidates_by_turn.values() for mid in cands]
    rows_cache = _lookup_message_rows_batch(data_root, all_cand_ids)
    parent_ids_needed = [
        str(r.get("reply_to") or "").strip()
        for r in rows_cache.values()
        if str(r.get("to_agent") or "") == agent_id
        and str(r.get("reply_to") or "").strip()
        and str(r.get("reply_to") or "").strip() not in rows_cache
    ]
    if parent_ids_needed:
        rows_cache.update(_lookup_message_rows_batch(data_root, parent_ids_needed))

    for tn, cands in candidates_by_turn.items():
        v_list: list[dict[str, str]] = []
        v_map: dict[str, dict[str, str]] = {}
        for mid in cands:
            row = rows_cache.get(mid)
            if not isinstance(row, dict) or str(row.get("to_agent") or "") != agent_id:
                continue
            landed = str(row.get("landed_turn") or "").strip()
            if landed and _ASCII_DIGITS_RE.fullmatch(landed) and int(landed) != tn:
                # If ledger explicitly recorded a different landed_turn, enforce it unless turn_incoming named tn.
                inc_named = isinstance(inc_by_turn.get(str(tn)), list) and mid in (inc_by_turn.get(str(tn)) or [])
                if not inc_named:
                    continue
            clean_row = {
                "id": str(row.get("id") or mid),
                "text": str(row.get("text") or ""),
                "from_agent": str(row.get("from_agent") or "agent"),
                "to_agent": agent_id,
                "reply_to": str(row.get("reply_to") or ""),
            }
            v_list.append(clean_row)
            v_map[mid] = clean_row
            allowed_msg_rows[mid] = clean_row
            parent_id = clean_row["reply_to"]
            if parent_id and parent_id not in allowed_msg_rows:
                prow = rows_cache.get(parent_id)
                if isinstance(prow, dict) and (
                    str(prow.get("from_agent") or "") == agent_id or str(prow.get("to_agent") or "") == agent_id
                ):
                    allowed_msg_rows[parent_id] = {
                        "id": str(prow.get("id") or parent_id),
                        "text": str(prow.get("text") or ""),
                        "from_agent": str(prow.get("from_agent") or "agent"),
                        "to_agent": str(prow.get("to_agent") or ""),
                        "reply_to": str(prow.get("reply_to") or ""),
                    }
        by_turn_list[tn] = v_list
        by_turn_map[tn] = v_map

    return by_turn_list, by_turn_map, allowed_msg_rows
def _tag_bonus(tags: list[str]) -> int:
    bonus = 0
    for t in tags:
        if t in ("important", "decision"):
            bonus = max(bonus, 2)
        elif t in ("vision", "rule", "problem", "pin"):
            bonus = max(bonus, 1)
    return bonus


def _lookup_message_rows_batch(data_root: Path, msg_ids: Sequence[str]) -> dict[str, dict[str, str]]:
    """P10-safe batch read of inter-agent messages: never creates ``sp.sqlite`` if absent."""
    if not msg_ids:
        return {}
    db_path = msgledger.ledger_path(data_root)
    if not db_path.exists():
        return {}
    try:
        return msgledger.find_many(data_root, msg_ids)
    except Exception:  # noqa: BLE001
        return {}


def _lookup_message_row(data_root: Path, msg_id: str) -> dict[str, str] | None:
    """P10-safe read of an inter-agent message: never creates ``messages.db`` if absent."""
    if not msg_id:
        return None
    db_path = msgledger.ledger_path(data_root)
    csv_any = any(data_root.glob("**/messages.csv")) if not db_path.exists() else False
    if not db_path.exists() and not csv_any:
        return None
    try:
        return msgledger.find(data_root, msg_id, for_write=False)
    except Exception:  # noqa: BLE001
        return None


def _compute_coverage(
    turns: list[dict[str, Any]],
    markup_by_turn: dict[str, Any],
    fragments: list[dict[str, Any]],
    skipped_turns: list[int],
) -> dict[str, Any]:
    covered: set[int] = set(skipped_turns)
    for fr in fragments:
        for tn in fr.get("turns") or []:
            if isinstance(tn, int) and not isinstance(tn, bool):
                covered.add(tn)

    unmarked: list[int] = []
    unfragmented: list[int] = []
    for t in turns:
        tnum = int(t["turn"])
        t_mark = markup_by_turn.get(str(tnum))
        is_marked = isinstance(t_mark, dict) and ("u" in t_mark or "a" in t_mark or bool(t_mark.get("m")))
        if not is_marked:
            unmarked.append(tnum)
        if tnum not in covered:
            unfragmented.append(tnum)

    return {
        "total_turns": len(turns),
        "unmarked_turns": unmarked,
        "unfragmented_turns": unfragmented,
        "skipped_turns": sorted(set(skipped_turns)),
    }


def mark_chat_memory(store: ViewStore, url_agent_id: str, body: Any) -> dict[str, Any]:
    """POST /api/chats/{agent_id}/memory/mark (MCP ``chat_mark``)."""
    if not isinstance(body, dict):
        raise ChatMemoryRefused("send the body as a JSON object")

    allowed_top = {"mark", "skipped_turns", "link_fragments", "project", "request_id", "agent_id", "actor"}
    extra_top = sorted(set(body) - allowed_top)
    if extra_top:
        if "domains" in extra_top:
            raise ChatMemoryRefused("use cores (real cr_… IDs of the project), not domains")
        raise ChatMemoryRefused(f"unexpected field(s): {', '.join(extra_top)}")

    who = actors.identity_of(body)
    aid = _validate_agent_id(url_agent_id)
    if actors.is_agent(who) and who != aid:
        raise ChatMemoryRefused("an agent may only mark its own chat", status_code=403)

    req_project = body.get("project")
    if req_project not in (None, "") and not isinstance(req_project, str):
        raise ChatMemoryRefused("project is one project code, as text")

    code, folder = _resolve_chat_folder(store, aid, str(req_project or ""))
    if actors.is_agent(who):
        ok, reason = memberships.may_write(store, who, code)
        if not ok:
            raise ChatMemoryRefused(reason, status_code=403)

    mem_state = chatmarkup_core.resolve_chat_memory_state(
        store.data_root,
        project=code,
        agent_id=aid,
    )
    if mem_state.get("state") == "unknown":
        raise ChatMemoryRefused(
            "chat memory configuration cannot be read (state is unknown); fix settings.json or membership records before writing",
            status_code=409,
        )
    if not mem_state["enabled"]:
        raise ChatMemoryRefused(
            "chat memory is off for this chat (enable it with #memory, on the chat or project in the dashboard, or in Settings › Chat memory)",
            status_code=409,
        )

    req_key = writekeys.key(body, who)
    fingerprint = (
        writekeys.digest({
            **{k: v for k, v in body.items() if k not in ("request_id", "agent_id", "actor", "project")},
            "project": code,
        })
        if req_key
        else ""
    )

    raw_marks = body.get("mark")
    raw_skipped = body.get("skipped_turns")
    raw_links = body.get("link_fragments")

    if raw_marks is None and raw_skipped is None and raw_links is None:
        raise ChatMemoryRefused("provide at least one of mark, skipped_turns, or link_fragments")

    if raw_marks is not None:
        if not isinstance(raw_marks, list):
            raise ChatMemoryRefused("mark must be a list of fragment objects")
        if not raw_marks:
            raise ChatMemoryRefused("mark must contain at least one fragment")
    if raw_links is not None:
        if not isinstance(raw_links, list):
            raise ChatMemoryRefused("link_fragments must be a list of {id, tasks?, cores?} objects")
        if not raw_links:
            raise ChatMemoryRefused("link_fragments must contain at least one item")
    if raw_skipped is not None and raw_skipped in ([], "") and raw_marks is None and raw_links is None:
        raise ChatMemoryRefused("skipped_turns must name at least one turn")

    skipped_new = parse_turns_spec(raw_skipped, field_name="skipped_turns") if raw_skipped not in (None, [], "") else []

    cfg = chatmarkup_core.load_memory_settings(store.data_root)
    log_pct = int(cfg["memory.log_pct"])
    log_min = int(cfg["memory.log_min_chars"])
    log_max = int(cfg["memory.log_max_chars"])

    chat_turns = chatmarkup_core.parse_chat_turns(folder / "chat.md")
    turns_by_n = {int(t["turn"]): t for t in chat_turns}
    if skipped_new:
        _ensure_turns_exist(skipped_new, turns_by_n, field_name="skipped_turns")

    # Pre-validate all `mark` items before acquiring lock or touching disk.
    validated_marks: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_marks or []):
        if not isinstance(item, dict):
            raise ChatMemoryRefused(f"mark[{idx}] must be an object")
        if "domains" in item:
            raise ChatMemoryRefused(f"mark[{idx}]: use cores (real cr_… IDs of the project), not domains")
        if "title" in item or "summary" in item or "l1" in item:
            raise ChatMemoryRefused(f"mark[{idx}]: fragments have no title, summary, or l1 — use log")
        if "why" in item:
            raise ChatMemoryRefused(f"mark[{idx}]: invalidates takes a bare list of fragment IDs without 'why' — put rationale in log")
        if "supersedes" in item:
            raise ChatMemoryRefused(f"mark[{idx}]: use invalidates (bare list of fragment IDs), not supersedes")
        allowed_item = {"topic", "turns", "importance", "log", "tasks", "cores", "work", "invalidates"}
        extra_item = sorted(set(item) - allowed_item)
        if extra_item:
            raise ChatMemoryRefused(f"mark[{idx}] has unexpected field(s): {', '.join(extra_item)}")

        topic_raw = item.get("topic")
        if not isinstance(topic_raw, str) or not topic_raw.strip():
            raise ChatMemoryRefused(f"mark[{idx}].topic is required ('new', 'new:<alias>', or 'tp_…')")
        topic_spec = topic_raw.strip()
        if not (_TOPIC_ID_RE.fullmatch(topic_spec) or _NEW_TOPIC_RE.fullmatch(topic_spec)):
            raise ChatMemoryRefused(f"mark[{idx}].topic must be 'new', 'new:<alias>', or 'tp_…' (got {topic_spec})")

        t_nums = parse_turns_spec(item.get("turns"), field_name=f"mark[{idx}].turns")
        _ensure_turns_exist(t_nums, turns_by_n, field_name=f"mark[{idx}].turns")

        imp = item.get("importance")
        if isinstance(imp, bool) or not isinstance(imp, int) or imp < 0 or imp > _MAX_IMPORTANCE:
            raise ChatMemoryRefused(f"mark[{idx}].importance must be an integer 0..{_MAX_IMPORTANCE}")

        log_raw = item.get("log")
        if not isinstance(log_raw, str) or not log_raw.strip():
            raise ChatMemoryRefused(f"mark[{idx}].log must be a non-empty factual string")
        log_clean = log_raw.strip()

        dialogue_chars = sum(
            chatmarkup_core.clean_dialogue_char_count(turns_by_n[n]["user"], turns_by_n[n]["agent"])
            for n in t_nums
            if n in turns_by_n
        )
        allowed_log = max(log_min, min(log_max, int(dialogue_chars * log_pct / 100)))
        if len(log_clean) > allowed_log:
            raise ChatMemoryRefused(
                f"mark[{idx}].log is {len(log_clean)} chars, exceeding the {allowed_log}-char limit"
            )

        tasks_explicit = item.get("tasks") is not None
        tasks_val = _validate_tasks(item.get("tasks"), field_name=f"mark[{idx}].tasks")
        cores_explicit = item.get("cores") is not None
        cores_val = _validate_cores(store, code, item.get("cores"), field_name=f"mark[{idx}].cores")
        work_val = _validate_work(item.get("work"))
        raw_inv = item.get("invalidates")
        inv_val: list[str] | None = None
        if raw_inv is not None:
            if not isinstance(raw_inv, list):
                raise ChatMemoryRefused(f"mark[{idx}].invalidates must be a list of fragment IDs")
            inv_val = []
            for inv_entry in raw_inv:
                try:
                    t_chat, t_fid = memory_invalidation.parse_invalidation_ref(inv_entry, aid)
                except memory_invalidation.InvalidationRefused as exc:
                    raise ChatMemoryRefused(f"mark[{idx}].invalidates: {exc}", status_code=exc.status_code) from exc
                inv_val.append(f"{t_chat}/{t_fid}" if t_chat != aid else t_fid)

        validated_marks.append({
            "topic_spec": topic_spec,
            "turns": t_nums,
            "importance": imp,
            "log": log_clean,
            "tasks": tasks_val,
            "tasks_explicit": tasks_explicit,
            "cores": cores_val,
            "cores_explicit": cores_explicit,
            "work": work_val,
            "invalidates": inv_val,
        })

    validated_links: list[dict[str, Any]] = []
    for idx, litem in enumerate(raw_links or []):
        if not isinstance(litem, dict):
            raise ChatMemoryRefused(f"link_fragments[{idx}] must be an object")
        if "domains" in litem:
            raise ChatMemoryRefused(f"link_fragments[{idx}]: use cores (real cr_… IDs of the project), not domains")
        allowed_link = {"id", "tasks", "cores"}
        extra_link = sorted(set(litem) - allowed_link)
        if extra_link:
            raise ChatMemoryRefused(f"link_fragments[{idx}] has unexpected field(s): {', '.join(extra_link)}")
        fid = litem.get("id")
        if not isinstance(fid, str) or not _FRAG_ID_RE.fullmatch(fid.strip()):
            raise ChatMemoryRefused(f"link_fragments[{idx}].id must be a fragment ID (fr_…)")
        if litem.get("tasks") is None and litem.get("cores") is None:
            raise ChatMemoryRefused(f"link_fragments[{idx}] must specify tasks and/or cores")
        validated_links.append({
            "id": fid.strip(),
            "tasks": _validate_tasks(litem.get("tasks"), field_name=f"link_fragments[{idx}].tasks")
            if litem.get("tasks") is not None
            else None,
            "cores": _validate_cores(store, code, litem.get("cores"), field_name=f"link_fragments[{idx}].cores")
            if litem.get("cores") is not None
            else None,
        })

    mem_dir = folder / chatmarkup_core.MEMORY_DIRNAME
    markup_path = mem_dir / chatmarkup_core.MARKUP_FILENAME

    # Optimistic pre-check BEFORE acquiring/creating memory/state.lock so a 4xx/409
    # refusal on an uninitialized or damaged chat never creates memory/ or overwrites files.
    try:
        pre_topics, pre_frags = _read_topics_and_fragments_strict(mem_dir)
    except chatmarkup_core.MemoryStorageError as exc:
        raise ChatMemoryRefused(str(exc), status_code=409) from exc

    if req_key and isinstance(pre_frags.get("receipts"), dict) and req_key in pre_frags["receipts"]:
        fsaved = pre_frags["receipts"][req_key]
        if not isinstance(fsaved, dict) or fsaved.get("fingerprint") != fingerprint:
            raise writekeys.conflict()
    else:
        if any(_TOPIC_ID_RE.fullmatch(vm["topic_spec"]) for vm in validated_marks):
            known_tp = {str(x.get("id")) for x in (pre_topics.get("items") or []) if isinstance(x, dict) and x.get("id")}
            for idx, vm in enumerate(validated_marks):
                tspec = vm["topic_spec"]
                if _TOPIC_ID_RE.fullmatch(tspec) and tspec not in known_tp:
                    raise ChatMemoryRefused(f"mark[{idx}].topic does not exist in this chat: {tspec}")
        if validated_links:
            known_fr = {str(x.get("id")) for x in (pre_frags.get("items") or []) if isinstance(x, dict) and x.get("id")}
            for idx, vl in enumerate(validated_links):
                if vl["id"] not in known_fr:
                    raise ChatMemoryRefused(f"link_fragments[{idx}].id does not exist in this chat: {vl['id']}")

    # Pre-read P10-pure project index, lineage cutoffs, tasks, and visible cores BEFORE acquiring per-chat memory_lock
    # so per-chat memory_lock is never nested inside any other lock.
    idx_snapshot = memory_index.get_memory_index(store.data_root)
    try:
        cutoffs_info = memory_lineage.resolve_effective_cutoffs(
            store.data_root,
            reader_chat=aid,
            reader_project=code,
        )
        effective_cutoffs: dict[str, int] = dict(cutoffs_info.get("ancestors") or {})
    except chatmarkup_core.MemoryStorageError as exc:
        raise ChatMemoryRefused(str(exc), status_code=409) from exc
    existing_task_ids, task_statuses = memory_invalidation.load_project_tasks(store, code)
    visible_core_ids, task_to_visible_cores, core_to_tasks = memory_invalidation.load_visible_cores(store, code)
    visible_project_agents = memberships.listed_in(store, code) | {aid} | set(effective_cutoffs)
    marks_index_cache = memory_scoring.index_marks_rows(memory_scoring.load_marks_rows(store.data_root))
    by_chat_map = idx_snapshot.by_chat
    cutoffs_by_chat: dict[str, dict[str, int]] = {aid: effective_cutoffs}
    chat_folders_cache: dict[str, Path | None] = {aid: folder}

    def _folder_for_agent(target_aid: str) -> Path | None:
        if target_aid in chat_folders_cache:
            return chat_folders_cache[target_aid]
        direct = chatstore.folder(store.data_root, code, target_aid)
        if (direct / "chat.md").is_file() or (direct / "meta.json").is_file():
            chat_folders_cache[target_aid] = direct
            return direct
        first_hit = next(iter(chatstore.folders_of(store.data_root, target_aid)), None)
        chosen = first_hit[1] if first_hit is not None else None
        chat_folders_cache[target_aid] = chosen
        return chosen

    def _prepare_batch(
        base_topics_doc: dict[str, Any],
        base_frags_doc: dict[str, Any],
        *,
        stamp_val: str,
        git_sha_val: str,
        actor_val: str,
    ) -> tuple[int, list[dict[str, Any]], dict[str, dict[str, Any]], int, list[dict[str, Any]], dict[str, dict[str, Any]], list[str], list[str]]:
        t_seq = int(base_topics_doc.get("seq") or 0)
        t_items = [dict(x) for x in (base_topics_doc.get("items") or []) if isinstance(x, dict)]
        t_by_id = {str(t["id"]): t for t in t_items if t.get("id")}

        f_seq = int(base_frags_doc.get("seq") or 0)
        f_items = [dict(x) for x in (base_frags_doc.get("items") or []) if isinstance(x, dict)]
        f_by_id = {str(f["id"]): f for f in f_items if f.get("id")}

        for idx, vm in enumerate(validated_marks):
            tspec = vm["topic_spec"]
            if _TOPIC_ID_RE.fullmatch(tspec) and tspec not in t_by_id:
                raise ChatMemoryRefused(f"mark[{idx}].topic does not exist in this chat: {tspec}")
        for idx, vl in enumerate(validated_links):
            if vl["id"] not in f_by_id:
                raise ChatMemoryRefused(f"link_fragments[{idx}].id does not exist in this chat: {vl['id']}")

        a_map: dict[str, str] = {}
        c_topics: list[str] = []
        c_frags: list[str] = []
        staged: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []

        for vm in validated_marks:
            tspec = vm["topic_spec"]
            if _TOPIC_ID_RE.fullmatch(tspec):
                tid = tspec
                t_obj = t_by_id[tid]
            else:
                m_new = _NEW_TOPIC_RE.fullmatch(tspec)
                alias = m_new.group(1) if m_new else None
                if alias and alias in a_map:
                    tid = a_map[alias]
                    t_obj = t_by_id[tid]
                else:
                    t_seq += 1
                    tid = f"tp_{t_seq:02d}"
                    while tid in t_by_id:
                        t_seq += 1
                        tid = f"tp_{t_seq:02d}"
                    t_obj = {
                        "id": tid,
                        "created_at": stamp_val,
                        "tasks": list(vm["tasks"]),
                        "cores": list(vm["cores"]),
                    }
                    t_items.append(t_obj)
                    t_by_id[tid] = t_obj
                    c_topics.append(tid)
                    if alias:
                        a_map[alias] = tid

            fr_tasks = list(vm["tasks"])
            if not vm["tasks_explicit"] and len(t_obj.get("tasks") or []) == 1:
                fr_tasks = list(t_obj["tasks"])
            else:
                for tk in fr_tasks:
                    if tk not in t_obj.setdefault("tasks", []):
                        t_obj["tasks"].append(tk)

            fr_cores = list(vm["cores"])
            if not vm["cores_explicit"] and len(t_obj.get("cores") or []) == 1:
                fr_cores = list(t_obj["cores"])
            else:
                for cr in fr_cores:
                    if cr not in t_obj.setdefault("cores", []):
                        t_obj["cores"].append(cr)

            f_seq += 1
            fid = f"fr_{f_seq:02d}"
            while fid in f_by_id or any(sf[0]["id"] == fid for sf in staged):
                f_seq += 1
                fid = f"fr_{f_seq:02d}"

            f_obj: dict[str, Any] = {
                "id": fid,
                "topic": tid,
                "turns": vm["turns"],
                "importance": vm["importance"],
                "log": vm["log"],
                "tasks": fr_tasks,
                "tasks_explicit": True,
                "cores": fr_cores,
                "cores_explicit": True,
                "work": vm["work"],
                "created_at": stamp_val,
                "created_by": actor_val,
                "git_sha": git_sha_val,
            }
            staged.append((f_obj, t_obj, vm))

        if staged:
            existing_pool: dict[str, dict[str, Any]] = {}
            max_ns_seen = 0
            for cand_agent in sorted(visible_project_agents):
                if cand_agent == aid:
                    continue
                for idx_fr in by_chat_map.get(cand_agent, ()):
                    if idx_fr.project != code and cand_agent not in visible_project_agents:
                        continue
                    f_dict = {
                        "id": idx_fr.fragment_id,
                        "chat_id": idx_fr.chat_id,
                        "topic": idx_fr.topic_id,
                        "turns": list(idx_fr.turns),
                        "importance": idx_fr.importance,
                        "weight_override": idx_fr.weight_override,
                        "log": idx_fr.log,
                        "tasks": list(idx_fr.tasks),
                        "cores": list(idx_fr.cores),
                        "created_at": idx_fr.created_at,
                        "accepted_at_ns": idx_fr.accepted_at_ns,
                        "invalidation_edges": [dict(e) for e in idx_fr.invalidation_edges],
                    }
                    existing_pool[idx_fr.qualified_id] = f_dict
                    if idx_fr.accepted_at_ns > max_ns_seen:
                        max_ns_seen = idx_fr.accepted_at_ns

            for local_f in f_items:
                lf_id = str(local_f.get("id") or "")
                if not lf_id:
                    continue
                lf_tp = t_by_id.get(str(local_f.get("topic") or ""))
                lf_copy = dict(local_f)
                lf_copy["chat_id"] = aid
                lf_copy["tasks"] = _effective_frag_links(local_f, lf_tp, "tasks")
                lf_copy["cores"] = _effective_frag_links(local_f, lf_tp, "cores")
                existing_pool[f"{aid}/{lf_id}"] = lf_copy
                ts_ns = memory_scoring.fragment_timestamp_ns(lf_copy)
                if ts_ns > max_ns_seen:
                    max_ns_seen = ts_ns

            locally_suppressed: set[str] = set()
            for pf in existing_pool.values():
                if pf.get("chat_id") == aid:
                    rev_set = {
                        memory_index.canonical_fragment_ref(aid, str(r.get("target") if isinstance(r, dict) else r))[0]
                        for r in (pf.get("revoked_invalidations") or ())
                        if r
                    }
                    for ed in pf.get("invalidation_edges") or ():
                        if isinstance(ed, dict) and ed.get("target"):
                            qt = memory_index.canonical_fragment_ref(aid, str(ed["target"]))[0]
                            if qt and qt not in rev_set:
                                locally_suppressed.add(qt)
            active_hints = [
                str(lf["id"])
                for lf in f_items
                if lf.get("id") and f"{aid}/{lf['id']}" not in locally_suppressed and lf.get("weight_override") != 0
            ]

            def _resolve_w_frag_for_snapshot(
                scope_key: str,
                target_frag: Any,
                pool_frags: Sequence[Mapping[str, Any]] | None = None,
            ) -> int:
                t_chat = str(target_frag.get("chat_id") or aid).strip()
                t_fid = str(target_frag.get("id") or "").strip()
                t_folder = _folder_for_agent(t_chat)
                if t_folder is None or not t_fid:
                    return int(target_frag.get("importance") or 0)
                sk_kind, _, sk_ident = scope_key.partition(":")
                cutoff_val: int | None = None
                if sk_kind == "chat":
                    if sk_ident not in cutoffs_by_chat:
                        try:
                            ci = memory_lineage.resolve_effective_cutoffs(
                                store.data_root,
                                reader_chat=sk_ident,
                                reader_project=code,
                            )
                            cutoffs_by_chat[sk_ident] = dict(ci.get("ancestors") or {})
                        except chatmarkup_core.MemoryStorageError:
                            cutoffs_by_chat[sk_ident] = {}
                    if sk_ident != t_chat:
                        cutoff_val = cutoffs_by_chat[sk_ident].get(t_chat)
                active_pool = [dict(pf) for pf in pool_frags] if pool_frags is not None else list(existing_pool.values())
                chat_pool = [pf for pf in active_pool if str(pf.get("chat_id") or "") == t_chat]
                if not any(str(pf.get("id") or "") == t_fid for pf in chat_pool):
                    chat_pool.append(dict(target_frag))
                scoped_chat_frags = memory_invalidation._scope_fragments(
                    scope_key,
                    chat_pool,
                    core_to_tasks=core_to_tasks,
                    effective_cutoffs_by_chat=cutoffs_by_chat,
                )
                if not any(str(pf.get("id") or "") == t_fid for pf in scoped_chat_frags):
                    scoped_chat_frags.append(dict(target_frag))

                all_pool_edges: list[dict[str, Any]] = []
                frags_by_key: dict[str, dict[str, Any]] = {}
                for pf in active_pool:
                    p_cid = str(pf.get("chat_id") or aid).strip()
                    p_fid = str(pf.get("id") or "").strip()
                    if not p_cid or not p_fid:
                        continue
                    frags_by_key[f"{p_cid}/{p_fid}"] = pf
                    for ed in pf.get("invalidation_edges") or ():
                        if isinstance(ed, Mapping) and ed.get("target"):
                            ec = dict(ed)
                            ec.setdefault("from_chat", p_cid)
                            ec.setdefault("from_frag", p_fid)
                            all_pool_edges.append(ec)
                revs_by_from = memory_invalidation.collect_revocations(active_pool, default_chat=aid)
                sk_cutoffs = cutoffs_by_chat.get(sk_ident) if sk_kind == "chat" else None
                sk_line_chats = ({sk_ident} | set(sk_cutoffs or {})) if sk_kind == "chat" else None

                inv_neighbor_ids: set[str] = set()
                if all_pool_edges:
                    for pf in scoped_chat_frags:
                        pf_id = str(pf.get("id") or "").strip()
                        if not pf_id or pf_id == t_fid:
                            continue
                        st_nb = memory_invalidation.evaluate_invalidation_status(
                            target_frag=pf,
                            target_chat=t_chat,
                            scope_key=scope_key,
                            all_edges=all_pool_edges,
                            revocations_by_from=revs_by_from,
                            visible_core_ids=visible_core_ids,
                            core_to_tasks=core_to_tasks,
                            line_chats=sk_line_chats,
                            allowed_cutoffs=sk_cutoffs,
                            fragments_by_key=frags_by_key,
                        )
                        if st_nb.suppressed:
                            inv_neighbor_ids.add(pf_id)

                scored = memory_scoring.score_chat_fragments_on_disk(
                    store.data_root,
                    t_folder,
                    t_chat,
                    scoped_chat_frags,
                    target_kind=sk_kind if sk_kind in ("chat", "task", "core") else "chat",
                    effective_cutoff=cutoff_val,
                    invalidated_frag_ids=inv_neighbor_ids,
                    marks_index=marks_index_cache,
                )
                return scored.get(t_fid, int(target_frag.get("importance") or 0))

            mark_inputs_for_inv = [
                {
                    "id": sf_obj["id"],
                    "topic": sf_obj["topic"],
                    "turns": sf_obj["turns"],
                    "importance": sf_obj["importance"],
                    "tasks": sf_obj["tasks"],
                    "cores": sf_obj["cores"],
                    "invalidates": sf_vm["invalidates"],
                }
                for sf_obj, _st_obj, sf_vm in staged
            ]
            try:
                prepared_items = memory_invalidation.validate_and_prepare_invalidations(
                    from_chat=aid,
                    mark_items=mark_inputs_for_inv,
                    existing_fragments=existing_pool,
                    existing_task_ids=existing_task_ids,
                    visible_core_ids=visible_core_ids,
                    task_to_visible_cores=task_to_visible_cores,
                    core_to_tasks=core_to_tasks,
                    task_statuses=task_statuses,
                    effective_cutoffs=effective_cutoffs,
                    effective_cutoffs_by_chat=cutoffs_by_chat,
                    w_frag_resolver=_resolve_w_frag_for_snapshot,
                    active_hints=active_hints,
                    prev_max_ns=max_ns_seen,
                )
            except memory_invalidation.InvalidationRefused as exc:
                raise ChatMemoryRefused(str(exc), status_code=exc.status_code) from exc

            for (f_obj, t_obj, vm), prep in zip(staged, prepared_items, strict=True):
                f_obj["accepted_at_ns"] = prep.accepted_at_ns
                f_obj["cores"] = prep.cores
                for cr in prep.inherited_cores:
                    if cr not in t_obj.setdefault("cores", []):
                        t_obj["cores"].append(cr)
                if vm["invalidates"] is not None:
                    f_obj["invalidates"] = [str(e["target"]) for e in prep.invalidation_edges]
                    f_obj["invalidation_edges"] = prep.invalidation_edges
                f_items.append(f_obj)
                f_by_id[f_obj["id"]] = f_obj
                c_frags.append(f_obj["id"])

        return t_seq, t_items, t_by_id, f_seq, f_items, f_by_id, c_topics, c_frags

    # Full optimistic pre-validation BEFORE acquiring memory_lock(folder) so ANY 4xx refusal
    # leaves the data folder byte-for-byte unchanged (never creating memory/ or state.lock).
    if not (req_key and isinstance(pre_frags.get("receipts"), dict) and req_key in pre_frags["receipts"]):
        _prepare_batch(pre_topics, pre_frags, stamp_val=now_iso(), git_sha_val="", actor_val=aid)

    # Acquire lock ONLY after all pre-checks succeeded; heal any interrupted write and re-verify under lock.
    with chatmarkup_core.memory_lock(folder) as held:
        if not held:
            raise HTTPException(status_code=503, detail="chat memory state is busy; retry in a moment")

        try:
            _heal_pending_write(mem_dir)
            topics_doc, frags_doc = _read_topics_and_fragments_strict(mem_dir, lock_held=True)
        except chatmarkup_core.MemoryStorageError as exc:
            raise ChatMemoryRefused(str(exc), status_code=409) from exc

        frag_receipts = dict(frags_doc.get("receipts") or {}) if isinstance(frags_doc.get("receipts"), dict) else {}
        if req_key and req_key in frag_receipts:
            saved = frag_receipts[req_key]
            if not isinstance(saved, dict) or saved.get("fingerprint") != fingerprint:
                raise writekeys.conflict()
            return {**dict(saved["answer"]), "existing": True}

        stamp = now_iso()
        git_sha = _latest_git_sha(folder)
        actor_stamp = who if actors.is_agent(who) else aid
        (
            topic_seq,
            topic_items,
            topics_by_id,
            frag_seq,
            frag_items,
            frags_by_id,
            created_topics,
            created_fragments,
        ) = _prepare_batch(
            topics_doc,
            frags_doc,
            stamp_val=stamp,
            git_sha_val=git_sha,
            actor_val=actor_stamp,
        )
        updated_fragments: list[str] = []

        for vl in validated_links:
            f_obj = frags_by_id[vl["id"]]
            t_obj = topics_by_id.get(str(f_obj.get("topic") or ""))
            if vl["tasks"] is not None:
                merged_t = _effective_frag_links(f_obj, t_obj, "tasks")
                for tk in vl["tasks"]:
                    if tk not in merged_t:
                        merged_t.append(tk)
                f_obj["tasks"] = merged_t
                f_obj["tasks_explicit"] = True
            if vl["cores"] is not None:
                merged_c = _effective_frag_links(f_obj, t_obj, "cores")
                for cr in vl["cores"]:
                    if cr not in merged_c:
                        merged_c.append(cr)
                f_obj["cores"] = merged_c
                f_obj["cores_explicit"] = True
            f_obj["updated_at"] = stamp
            if t_obj is not None:
                _recompute_topic_links(t_obj, frag_items, stamp=stamp)
            if vl["id"] not in updated_fragments:
                updated_fragments.append(vl["id"])

        existing_skipped = [
            int(x) for x in (frags_doc.get("skipped_turns") or []) if isinstance(x, int) and not isinstance(x, bool)
        ]
        all_skipped = sorted(set(existing_skipped) | set(skipped_new))

        markup_doc = chatmarkup_core.read_json_dict(markup_path)
        raw_m_by_turn = markup_doc.get("by_turn")
        m_by_turn: dict[str, Any] = raw_m_by_turn if isinstance(raw_m_by_turn, dict) else {}
        coverage = _compute_coverage(chat_turns, m_by_turn, frag_items, all_skipped)

        answer: dict[str, Any] = {
            "project": code,
            "agent_id": aid,
            "created_topics": created_topics,
            "created_fragments": created_fragments,
            "updated_fragments": updated_fragments,
            "skipped_turns": all_skipped,
            "coverage": coverage,
            "where": f"{(created_fragments or updated_fragments or [aid])[0]} → {code}",
        }

        if req_key:
            frag_receipts[req_key] = {
                "fingerprint": fingerprint,
                "answer": answer,
            }

        new_topics_doc: dict[str, Any] = {"seq": topic_seq, "items": topic_items}
        new_frags_doc: dict[str, Any] = {
            "seq": frag_seq,
            "skipped_turns": all_skipped,
            "receipts": frag_receipts,
            "items": frag_items,
        }
        _commit_topics_and_fragments(mem_dir, new_topics_doc, new_frags_doc)

    memory_index.invalidate_chat(store.data_root, code, aid)
    return answer


def patch_fragment_operator(
    store: ViewStore,
    url_agent_id: str,
    fragment_id: str,
    project: str,
    body: Any,
) -> dict[str, Any]:
    """PATCH /api/chats/{agent_id}/memory/fragments/{fragment_id} (operator UI only)."""
    if not isinstance(body, dict):
        raise ChatMemoryRefused("send the body as a JSON object")
    if "domains" in body:
        raise ChatMemoryRefused("use cores (real cr_… IDs of the project), not domains")

    allowed = {"turns", "importance", "weight_override", "tasks", "cores", "revoked_invalidations"}
    extra = sorted(set(body) - allowed)
    if extra:
        raise ChatMemoryRefused(
            f"operator PATCH accepts only turns, importance, weight_override, tasks, cores, revoked_invalidations (got {', '.join(extra)})",
        )
    if not any(k in body for k in allowed):
        raise ChatMemoryRefused(
            "provide at least one of turns, importance, weight_override, tasks, cores, or revoked_invalidations",
        )

    aid = _validate_agent_id(url_agent_id)
    fid = (fragment_id or "").strip()
    if not _FRAG_ID_RE.fullmatch(fid):
        raise LookupError(f"fragment not found: {fragment_id}")

    code, folder = _resolve_chat_folder(store, aid, project)

    new_turns = parse_turns_spec(body["turns"], field_name="turns") if "turns" in body else None
    if new_turns is not None:
        chat_turns = chatmarkup_core.parse_chat_turns(folder / "chat.md")
        turns_by_n = {int(t["turn"]): t for t in chat_turns}
        _ensure_turns_exist(new_turns, turns_by_n, field_name="turns")
    new_tasks = _validate_tasks(body["tasks"], field_name="tasks") if "tasks" in body else None
    new_cores = _validate_cores(store, code, body["cores"], field_name="cores") if "cores" in body else None

    mem_dir = folder / chatmarkup_core.MEMORY_DIRNAME

    # Check existence and JSON integrity BEFORE acquiring/creating lock!
    try:
        _, pre_doc = _read_topics_and_fragments_strict(mem_dir)
    except chatmarkup_core.MemoryStorageError as exc:
        raise ChatMemoryRefused(str(exc), status_code=409) from exc
    pre_items = pre_doc.get("items") if isinstance(pre_doc.get("items"), list) else []
    pre_target = next((x for x in pre_items if isinstance(x, dict) and x.get("id") == fid), None)
    if pre_target is None:
        raise LookupError(f"fragment not found: {fid}")
    try:
        memory_invalidation.validate_operator_patch(body, pre_target, default_chat=aid, stamp=now_iso())
    except memory_invalidation.InvalidationRefused as exc:
        raise ChatMemoryRefused(str(exc), status_code=exc.status_code) from exc

    with chatmarkup_core.memory_lock(folder) as held:
        if not held:
            raise HTTPException(status_code=503, detail="chat memory state is busy; retry in a moment")
        # Heal any pending write and read BOTH files under lock BEFORE writing anything.
        try:
            _heal_pending_write(mem_dir)
            topics_doc, frags_doc = _read_topics_and_fragments_strict(mem_dir, lock_held=True)
        except chatmarkup_core.MemoryStorageError as exc:
            raise ChatMemoryRefused(str(exc), status_code=409) from exc

        t_items = [dict(x) for x in (topics_doc.get("items") or []) if isinstance(x, dict)]
        topics_by_id = {str(t.get("id")): t for t in t_items if t.get("id")}

        frag_items = [dict(x) for x in (frags_doc.get("items") or []) if isinstance(x, dict)]
        target = next((x for x in frag_items if x.get("id") == fid), None)
        if target is None:
            raise LookupError(f"fragment not found: {fid}")

        stamp = now_iso()
        try:
            stage2_updates = memory_invalidation.validate_operator_patch(
                body,
                target,
                default_chat=aid,
                stamp=stamp,
            )
        except memory_invalidation.InvalidationRefused as exc:
            raise ChatMemoryRefused(str(exc), status_code=exc.status_code) from exc

        parent_topic = topics_by_id.get(str(target.get("topic") or ""))
        # Materialize inherited links on sibling fragments before recomputing topic unions,
        # so detaching one fragment does not accidentally strip an unmaterialized sibling.
        for sib in frag_items:
            if str(sib.get("topic") or "") == str(target.get("topic") or "") and sib.get("id") != fid:
                if sib.get("tasks_explicit") is not True:
                    sib["tasks"] = _effective_frag_links(sib, parent_topic, "tasks")
                    sib["tasks_explicit"] = True
                if sib.get("cores_explicit") is not True:
                    sib["cores"] = _effective_frag_links(sib, parent_topic, "cores")
                    sib["cores_explicit"] = True

        if new_turns is not None:
            target["turns"] = new_turns
        if "weight_override" in stage2_updates:
            target["weight_override"] = stage2_updates["weight_override"]
        if "revoked_invalidations" in stage2_updates:
            target["revoked_invalidations"] = stage2_updates["revoked_invalidations"]
        if new_tasks is not None:
            target["tasks"] = new_tasks
            target["tasks_explicit"] = True
        elif target.get("tasks_explicit") is not True:
            target["tasks"] = _effective_frag_links(target, parent_topic, "tasks")
            target["tasks_explicit"] = True
        if new_cores is not None:
            target["cores"] = new_cores
            target["cores_explicit"] = True
        elif target.get("cores_explicit") is not True:
            target["cores"] = _effective_frag_links(target, parent_topic, "cores")
            target["cores_explicit"] = True
        target["updated_at"] = stamp

        if parent_topic is not None and (new_tasks is not None or new_cores is not None):
            _recompute_topic_links(parent_topic, frag_items, stamp=stamp)

        new_topics_doc = {"seq": int(topics_doc.get("seq") or 0), "items": t_items}
        new_frags_doc = dict(frags_doc)
        new_frags_doc.pop("topics_mirror", None)
        new_frags_doc["items"] = frag_items
        _commit_topics_and_fragments(mem_dir, new_topics_doc, new_frags_doc)

    memory_index.invalidate_chat(store.data_root, code, aid)
    # Return updated fragment view via pure read.
    view = read_chat_memory(store, aid, project=code, depth="highlights", fragment=fid, operator_view=True)
    updated_view = next((f for f in view["fragments"] if f["id"] == fid), target)
    return {"project": code, "agent_id": aid, "fragment": updated_view}


class _MemoryRequest(memberships.RequestMembership):
    """Report a concurrent membership change through the memory API's refusal path."""

    def validate(self, store: ViewStore) -> None:
        try:
            super().validate(store)
        except memberships.Refused as exc:
            raise ChatMemoryRefused(exc.detail, status_code=exc.status) from exc

    def snapshot(self) -> memory_index.MemorySnapshot:
        snapshot = memory_index.read_snapshot(self.store.data_root, self.source)
        self.validate(self.store)
        return snapshot


def _read_state(store: ViewStore, code: str, aid: str, operator_view: bool,
                snapshot: memory_index.MemorySnapshot | None = None, *,
                ledger: memory_lineage.MembershipLedger | None = None) -> dict[str, Any]:
    if snapshot is not None:
        state = snapshot.state(aid, code)
    else:
        home = chatmarkup_core._resolve_home_project_strict(store.data_root, code, aid, ledger=ledger)
        state = chatmarkup_core.resolve_chat_memory_state(store.data_root, project=code, agent_id=aid, resolved_home=home)
    if not operator_view and state["state"] != "on":
        reason = "is off" if state["state"] == "off" else "state is unknown"
        raise ChatMemoryRefused(f"memory not transferred: chat memory {reason} for chat {aid}", status_code=409)
    return state


def _visible_ancestor(data_root: Path, cid: str, folder: Path | None,
                      snapshot: memory_index.MemorySnapshot | None = None) -> bool:
    if folder is None:
        return False
    project = chatstore.project_of(folder) or ""
    mode = (snapshot.state(cid, project) if snapshot is not None else
            chatmarkup_core.resolve_chat_memory_state(data_root, project=project, agent_id=cid))
    if mode["state"] == "unknown":
        raise ChatMemoryRefused(f"memory not transferred: chat memory state is unknown for {cid}", status_code=409)
    return mode["state"] == "on"


def get_chat_lineage(store: ViewStore, url_agent_id: str, *, project: str = "", operator_view: bool = False) -> dict[str, Any]:
    """GET /api/chats/{agent_id}/memory/lineage — P10-pure read of lineage.json + effective cutoffs."""
    aid = _validate_agent_id(url_agent_id)
    code, folder = _resolve_chat_folder(store, aid, project)
    _read_state(store, code, aid, operator_view)
    try:
        doc = memory_lineage.read_lineage_strict(folder)
        cutoffs = memory_lineage.resolve_effective_cutoffs(
            store.data_root,
            reader_chat=aid,
            reader_project=code,
            allow_source=None if operator_view else lambda cid, path: _visible_ancestor(store.data_root, cid, path),
        )
        if not operator_view:
            visible = set(cutoffs["ancestors"])
            doc["inherited_from"] = [row for row in doc["inherited_from"] if row["chat"] in visible]
            for row in doc["inherited_from"]:
                row["frozen_edges"] = [
                    edge for edge in row["frozen_edges"]
                    if (edge["from_chat"] == aid or edge["from_chat"] in visible) and edge["to_chat"] in visible
                ]
            doc["suppressed_auto_forks"] = []
    except chatmarkup_core.MemoryStorageError as exc:
        raise ChatMemoryRefused(str(exc), status_code=409) from exc
    return {
        "project": code,
        "agent_id": aid,
        "lineage": doc,
        "effective_cutoffs": cutoffs.get("ancestors") or {},
        "ancestor_order": cutoffs.get("ancestor_order") or [],
    }


def patch_chat_lineage_operator(
    store: ViewStore,
    url_agent_id: str,
    project: str,
    body: Any,
) -> dict[str, Any]:
    """PATCH /api/chats/{agent_id}/memory/lineage — operator-only management of inherited_from (§3.4)."""
    if not isinstance(body, dict):
        raise ChatMemoryRefused("send the body as a JSON object")
    allowed = {"inherited_from"}
    extra = sorted(set(body) - allowed)
    if extra:
        raise ChatMemoryRefused(f"lineage PATCH accepts only inherited_from (got {', '.join(extra)})")
    raw_parents = body.get("inherited_from")
    if not isinstance(raw_parents, list):
        raise ChatMemoryRefused("inherited_from must be a list of {chat, up_to_turn?} objects")

    aid = _validate_agent_id(url_agent_id)
    code, _folder = _resolve_chat_folder(store, aid, project)
    try:
        memory_lineage.set_lineage_operator(
            store.data_root,
            self_agent_id=aid,
            self_project=code,
            parents=raw_parents,
        )
    except chatmarkup_core.MemoryStorageError as exc:
        raise ChatMemoryRefused(str(exc), status_code=409) from exc
    except memory_lineage.LineageRefused as exc:
        if exc.status_code == 503:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        raise ChatMemoryRefused(str(exc), status_code=exc.status_code) from exc

    memory_index.invalidate_chat(store.data_root, code, aid)
    return get_chat_lineage(store, aid, project=code, operator_view=True)


def _resolve_neighbor_context(
    *,
    turn_num: int,
    side: str,
    direction: str,
    msg_id: str,
    ordered_turn_nums: list[int],
    turn_index_map: dict[int, int],
    clean_turns: dict[int, dict[str, Any]],
    markup_by_turn: dict[str, Any],
    verified_by_turn_map: dict[int, dict[str, dict[str, str]]],
    allowed_msg_rows: dict[str, dict[str, str]],
) -> dict[str, Any] | None:
    """1-hop non-cascading paired context resolver for ``<`` and ``>``."""
    if direction not in ("<", ">"):
        return None

    idx = turn_index_map.get(turn_num)
    target_turn: int | None = None
    target_side = ""
    target_author = ""
    target_text = ""
    target_addr = ""
    target_rec: dict[str, Any] | None = None

    if side == "u":
        if direction == "<":
            if idx is not None and idx > 0:
                target_turn = ordered_turn_nums[idx - 1]
                target_side = "a"
        else:
            target_turn = turn_num
            target_side = "a"
    elif side == "a":
        if direction == "<":
            u_txt = clean_turns.get(turn_num, {}).get("user_clean", "")
            if u_txt:
                target_turn = turn_num
                target_side = "u"
            else:
                t_mark = markup_by_turn.get(str(turn_num))
                m_list = t_mark.get("m") if isinstance(t_mark, dict) and isinstance(t_mark.get("m"), list) else []
                v_map = verified_by_turn_map.get(turn_num, {})
                for cand_m in m_list:
                    if isinstance(cand_m, dict):
                        mid0 = str(cand_m.get("msg_id") or "")
                        mrow = v_map.get(mid0)
                        if mrow is not None:
                            target_addr = f"{turn_num}/m:{mid0}"
                            target_author = str(mrow.get("from_agent") or "agent")
                            target_text = str(mrow.get("text") or "")
                            target_rec = cand_m
                            break
        else:
            if idx is not None and idx + 1 < len(ordered_turn_nums):
                target_turn = ordered_turn_nums[idx + 1]
                target_side = "u"
    elif side == "m":
        if direction == "<":
            mrow = verified_by_turn_map.get(turn_num, {}).get(msg_id) or allowed_msg_rows.get(msg_id)
            parent_id = str(mrow.get("reply_to") or "") if mrow else ""
            prow = allowed_msg_rows.get(parent_id) if parent_id else None
            if prow:
                target_addr = f"msg:{parent_id}"
                target_author = str(prow.get("from_agent") or "agent")
                target_text = str(prow.get("text") or "")
            elif idx is not None and idx > 0:
                target_turn = ordered_turn_nums[idx - 1]
                target_side = "a"
        else:
            target_turn = turn_num
            target_side = "a"

    if target_turn is not None and target_side in ("u", "a"):
        ct = clean_turns.get(target_turn)
        if not ct:
            return None
        target_addr = f"{target_turn}/{target_side}"
        target_author = "user" if target_side == "u" else "agent"
        target_text = ct["user_clean"] if target_side == "u" else ct["agent_clean"]
        t_mark = markup_by_turn.get(str(target_turn))
        if isinstance(t_mark, dict) and isinstance(t_mark.get(target_side), dict):
            target_rec = t_mark[target_side]

    if not target_addr or not target_text:
        return None

    # Safeguard 2: extract ONLY neighbor's own highlights (+ trailing question block outside highlights),
    # NEVER follow neighbor's own `<` / `>` links (Safeguard 1: strict 1-hop)!
    all_ranges: list[list[int]] = []
    if isinstance(target_rec, dict):
        for ent in target_rec.get("entries") or []:
            if isinstance(ent, dict) and int(ent.get("weight") or 0) > 0:
                for rng in ent.get("ranges") or []:
                    if isinstance(rng, list) and len(rng) == 2:
                        all_ranges.append([int(rng[0]), int(rng[1])])
    merged_ranges = chatmarkup_core.union_ranges(all_ranges)
    quotes = [target_text[s:e] for s, e in merged_ranges if 0 <= s < e <= len(target_text)]

    question_tail = ""
    if (direction == "<" and target_side == "a") or _has_trailing_question(target_text):
        question_tail = chatmarkup_core.extract_question_tail(target_text, merged_ranges)

    if not quotes and not question_tail:
        snippet = (
            target_text
            if len(target_text) <= _SNIPPET_FALLBACK_MAX
            else target_text[-_SNIPPET_FALLBACK_MAX:].lstrip()
        )
        quotes = [snippet]

    return {
        "direction": direction,
        "addr": target_addr,
        "author": target_author,
        "quotes": quotes,
        "question_tail": question_tail,
        "total_tokens": estimate_tokens(target_text),
    }


def _frag_max_turn(fr: Mapping[str, Any]) -> int:
    return max((int(x) for x in (fr.get("turns") or []) if isinstance(x, int) and not isinstance(x, bool)), default=0)


def _build_chat_views(
    *,
    data_root: Path,
    chat_folder: Path,
    agent_id: str,
    depth: str,
    topic_filter: str = "",
    fragment_filter: str = "",
    expand_addrs: list[str] | None = None,
    include_markup: bool = False,
    operator_view: bool = False,
    scoring_target_kind: str = "chat",
    scoring_scope_id: str = "",
    store: ViewStore | None = None,
    slice_cutoff: int | None = None,
    slice_caller_chat: str = "",
    slice_allowed_cutoffs: Mapping[str, int] | None = None,
    snapshot: memory_index.MemorySnapshot | None = None,
) -> dict[str, Any]:
    """Pure in-memory builder for ``GET /api/chats/{agent_id}/memory`` and Task Thread fragments."""
    mem_dir = chat_folder / chatmarkup_core.MEMORY_DIRNAME
    raw_turns_all = chatmarkup_core.parse_chat_turns(chat_folder / "chat.md")
    raw_turns = list(raw_turns_all)

    markup_doc = chatmarkup_core.read_json_dict(mem_dir / chatmarkup_core.MARKUP_FILENAME)
    stored_by_turn_all: dict[str, Any] = (
        dict(markup_doc["by_turn"]) if isinstance(markup_doc.get("by_turn"), dict) else {}
    )
    stored_by_turn = dict(stored_by_turn_all)
    topics_doc, frags_doc = _read_topics_and_fragments_pure(mem_dir)
    topic_items: list[dict[str, Any]] = [
        dict(x) for x in (topics_doc.get("items") or []) if isinstance(x, dict) and x.get("id")
    ]
    raw_frag_items_all: list[dict[str, Any]] = [
        dict(x) for x in (frags_doc.get("items") or []) if isinstance(x, dict) and x.get("id")
    ]
    raw_frags_by_id: dict[str, dict[str, Any]] = {str(f["id"]): f for f in raw_frag_items_all}
    skipped_turns = [
        int(x) for x in (frags_doc.get("skipped_turns") or []) if isinstance(x, int) and not isinstance(x, bool)
    ]

    if slice_cutoff is not None:
        if fragment_filter and fragment_filter in raw_frags_by_id:
            f_max = _frag_max_turn(raw_frags_by_id[fragment_filter])
            if f_max > slice_cutoff:
                raise ChatMemoryRefused(
                    f"slice_out_of_bounds: fragment {fragment_filter} max turn {f_max} exceeds read_id cutoff {slice_cutoff} for {agent_id}",
                    status_code=422,
                )
        raw_turns = [t for t in raw_turns if int(t["turn"]) <= slice_cutoff]
        stored_by_turn = {
            k: v
            for k, v in stored_by_turn.items()
            if not _ASCII_DIGITS_RE.fullmatch(str(k)) or int(k) <= slice_cutoff
        }
        frag_items = [f for f in raw_frag_items_all if _frag_max_turn(f) <= slice_cutoff]
        skipped_turns = [x for x in skipped_turns if x <= slice_cutoff]
        if slice_cutoff < _MAX_TURN_NUM:
            surviving_topics = {str(f.get("topic") or "") for f in frag_items}
            topic_items = [tp for tp in topic_items if str(tp["id"]) in surviving_topics]
    else:
        frag_items = raw_frag_items_all

    v_by_turn_list, v_by_turn_map, allowed_msg_rows = _verified_turn_messages(
        data_root,
        chat_folder,
        agent_id,
        raw_turns,
        stored_by_turn,
    )

    # Filter stored markup `m` records strictly against verified incoming messages per turn.
    effective_markup: dict[str, Any] = {}
    for tk, raw_tmark in stored_by_turn.items():
        if not isinstance(raw_tmark, dict):
            continue
        tcopy = dict(raw_tmark)
        if isinstance(tcopy.get("m"), list):
            tn_int = int(tk) if _ASCII_DIGITS_RE.fullmatch(str(tk)) else -1
            v_map = v_by_turn_map.get(tn_int, {})
            valid_m = [
                mr for mr in tcopy["m"]
                if isinstance(mr, dict) and str(mr.get("msg_id") or "") in v_map
            ]
            if valid_m:
                tcopy["m"] = valid_m
            else:
                tcopy.pop("m", None)
        if "u" in tcopy or "a" in tcopy or "m" in tcopy:
            effective_markup[str(tk)] = tcopy

    # Prepare clean text + live fallback parse of inline #u/#m/#a in chat.md (passing verified incoming_messages!).
    clean_turns: dict[int, dict[str, Any]] = {}
    ordered_turn_nums: list[int] = []
    quote_spans_map = chatmarkup_core.spquotes.read_quote_detections(chat_folder)

    for t in raw_turns:
        tnum = int(t["turn"])
        ordered_turn_nums.append(tnum)
        u_raw = str(t.get("user") or "").replace("\r\n", "\n").replace("\r", "\n")
        a_raw = str(t.get("agent") or "").replace("\r\n", "\n").replace("\r", "\n")
        parsed_inline = chatmarkup_core.strip_and_parse_agent_reply(
            a_raw,
            u_raw,
            v_by_turn_list.get(tnum, []),
        )
        a_clean = parsed_inline["clean_agent_text"]
        t_spans = chatmarkup_core.spquotes.memory_spans_for_text(None, tnum, u_raw, cache=quote_spans_map)
        op_tags = chatmarkup_core.detect_operator_tags(u_raw, quote_spans=t_spans)

        clean_turns[tnum] = {
            "turn": tnum,
            "at": str(t.get("at") or ""),
            "session_ref": str(t.get("session_ref") or ""),
            "user_clean": u_raw,
            "agent_clean": a_clean,
            "operator_tags": op_tags,
        }

        if str(tnum) not in effective_markup and (
            parsed_inline["has_u"] or parsed_inline["has_a"] or parsed_inline["m"]
        ):
            inline_entry: dict[str, Any] = {}
            if parsed_inline["u"] is not None:
                inline_entry["u"] = parsed_inline["u"]
            if parsed_inline["a"] is not None:
                inline_entry["a"] = parsed_inline["a"]
            if parsed_inline["m"]:
                inline_entry["m"] = parsed_inline["m"]
            effective_markup[str(tnum)] = inline_entry

    turn_index_map = {tn: i for i, tn in enumerate(ordered_turn_nums)}
    coverage = _compute_coverage(raw_turns, effective_markup, frag_items, skipped_turns)

    # Pre-calculate base + tag scores per fragment, then apply 1-hop non-cascading window within each topic.
    base_scores: dict[str, int] = {}
    frag_tags_map: dict[str, list[str]] = {}
    frags_by_topic: dict[str, list[dict[str, Any]]] = {}

    for fr in frag_items:
        fid = str(fr["id"])
        tid = str(fr.get("topic") or "")
        frags_by_topic.setdefault(tid, []).append(fr)
        tags_seen: list[str] = []
        for tn in fr.get("turns") or []:
            ct = clean_turns.get(int(tn))
            if ct:
                for tg in ct["operator_tags"]:
                    if tg not in tags_seen:
                        tags_seen.append(tg)
        frag_tags_map[fid] = tags_seen
        raw_imp = int(fr.get("importance") or 0)
        base_scores[fid] = min(_MAX_IMPORTANCE, max(0, raw_imp + _tag_bonus(tags_seen)))

    effective_scores: dict[str, int] = dict(base_scores)
    for _tid, group in frags_by_topic.items():
        for idx, fr in enumerate(group):
            fid = str(fr["id"])
            score = base_scores[fid]
            if idx > 0:
                left_s = base_scores[str(group[idx - 1]["id"])]
                if left_s >= _HIGH_WEIGHT_MIN:
                    score = max(score, left_s - 1)
            if idx + 1 < len(group):
                right_s = base_scores[str(group[idx + 1]["id"])]
                if right_s >= _HIGH_WEIGHT_MIN:
                    score = max(score, right_s - 1)
            raw_wo = fr.get("weight_override")
            if isinstance(raw_wo, int) and not isinstance(raw_wo, bool):
                effective_scores[fid] = min(_MAX_IMPORTANCE, max(0, raw_wo))
            else:
                effective_scores[fid] = min(_MAX_IMPORTANCE, score)

    topics_map = {str(tp["id"]): tp for tp in topic_items}
    view_inv_ids: set[str] = set()
    proj_for_views = chatstore.project_of(chat_folder) or ""
    if proj_for_views and frag_items:
        idx_snap = snapshot or memory_index.read_snapshot(data_root)
        if any(f"{agent_id}/{fr['id']}" in idx_snap.invalidated_by for fr in frag_items):
            if scoring_target_kind == "task" and scoring_scope_id:
                eval_scope = f"task:{memory_scoring.normalize_task_id(scoring_scope_id)}"
            elif slice_caller_chat and slice_allowed_cutoffs is not None:
                eval_scope = f"chat:{slice_caller_chat}"
            else:
                eval_scope = f"chat:{agent_id}"
            idx_frags_map = {
                ifr.qualified_id: {
                    "id": ifr.fragment_id,
                    "chat_id": ifr.chat_id,
                    "turns": list(ifr.turns),
                    "tasks": list(ifr.tasks),
                    "cores": list(ifr.cores),
                    "log": ifr.log,
                }
                for cid, ifr_list in idx_snap.by_chat.items()
                if operator_view or cid == agent_id or (
                    ifr_list and idx_snap.mode(cid, ifr_list[0].project) == "on"
                )
                for ifr in ifr_list
            }
            all_idx_edges = [
                ed for edges in idx_snap.invalidated_by.values() for ed in edges
                if operator_view or f"{ed.get('from_chat')}/{ed.get('from_frag') or ed.get('from_fragment')}" in idx_frags_map
            ]
            if store is not None:
                vis_c, _t2c, c2t_map = memory_invalidation.load_visible_cores(store, proj_for_views)
            else:
                vis_c, c2t_map = set(), {}
            anc_cut: dict[str, int] | None = None
            l_chats: set[str] | None = None
            if eval_scope.startswith("chat:"):
                if slice_allowed_cutoffs is not None:
                    anc_cut = {str(k): int(v) for k, v in slice_allowed_cutoffs.items()}
                    if slice_cutoff is not None:
                        anc_cut[agent_id] = slice_cutoff
                    l_chats = set(anc_cut.keys())
                else:
                    try:
                        ci_v = memory_lineage.resolve_effective_cutoffs(
                            data_root,
                            reader_chat=agent_id,
                            reader_project=proj_for_views,
                            context=idx_snap.lineage,
                            allow_source=None if operator_view else lambda cid, path: _visible_ancestor(data_root, cid, path, idx_snap),
                        )
                        anc_cut = dict(ci_v.get("ancestors") or {})
                    except chatmarkup_core.MemoryStorageError:
                        anc_cut = {}
                    l_chats = {agent_id} | set(anc_cut)
                    if slice_cutoff is not None:
                        anc_cut = {**(anc_cut or {}), agent_id: slice_cutoff}
            for fr in frag_items:
                fid_v = str(fr["id"])
                tp_v = topics_map.get(str(fr.get("topic") or ""))
                fr_eff = {
                    **fr,
                    "chat_id": agent_id,
                    "tasks": _effective_frag_links(fr, tp_v, "tasks"),
                    "cores": _effective_frag_links(fr, tp_v, "cores"),
                }
                st_v = memory_invalidation.evaluate_invalidation_status(
                    target_frag=fr_eff,
                    target_chat=agent_id,
                    scope_key=eval_scope,
                    all_edges=all_idx_edges,
                    visible_core_ids=vis_c,
                    core_to_tasks=c2t_map,
                    line_chats=l_chats,
                    allowed_cutoffs=anc_cut,
                    fragments_by_key=idx_frags_map,
                )
                if st_v.suppressed:
                    view_inv_ids.add(fid_v)

    memory_weights = memory_scoring.score_chat_fragments_on_disk(
        data_root,
        chat_folder,
        agent_id,
        frag_items,
        target_kind=scoring_target_kind,
        effective_cutoff=slice_cutoff,
        invalidated_frag_ids=view_inv_ids,
    )

    topics_out: list[dict[str, Any]] = []
    for tp in topic_items:
        tid = str(tp["id"])
        if topic_filter and tid != topic_filter:
            continue
        topics_out.append({
            "id": tid,
            "created_at": str(tp.get("created_at") or ""),
            "tasks": list(tp.get("tasks") or []),
            "cores": list(tp.get("cores") or []),
            "fragment_ids": [str(f["id"]) for f in frags_by_topic.get(tid, [])],
        })

    def build_message_items(t_nums: list[int]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        quotes_out: list[dict[str, Any]] = []
        highlights_msgs: list[dict[str, Any]] = []

        for tn in t_nums:
            ct = clean_turns.get(tn)
            if not ct:
                continue
            t_mark = effective_markup.get(str(tn))
            t_mark_dict = t_mark if isinstance(t_mark, dict) else {}
            op_tags: list[str] = ct["operator_tags"]
            t_bonus = _tag_bonus(op_tags)
            v_turn_msgs = v_by_turn_map.get(tn, {})

            # Order inside a turn: u -> m -> a
            candidates: list[tuple[str, str, str, str, dict[str, Any] | None]] = []
            if ct["user_clean"]:
                candidates.append(("u", f"{tn}/u", "user", "", t_mark_dict.get("u") if isinstance(t_mark_dict.get("u"), dict) else None))
            m_recs = t_mark_dict.get("m") if isinstance(t_mark_dict.get("m"), list) else []
            for mrec in m_recs:
                if not isinstance(mrec, dict):
                    continue
                mid = str(mrec.get("msg_id") or "")
                mrow = v_turn_msgs.get(mid)
                if mrow is None:
                    continue
                addr = f"{tn}/m:{mid}"
                author = str(mrow.get("from_agent") or "agent")
                candidates.append(("m", addr, author, mid, mrec))
            if ct["agent_clean"]:
                candidates.append(("a", f"{tn}/a", "agent", "", t_mark_dict.get("a") if isinstance(t_mark_dict.get("a"), dict) else None))

            for side, addr, author, mid, rec in candidates:
                if side == "u":
                    msg_text = ct["user_clean"]
                elif side == "a":
                    msg_text = ct["agent_clean"]
                else:
                    mrow = v_turn_msgs.get(mid)
                    msg_text = str(mrow.get("text") or "") if mrow else ""

                if not msg_text and not rec:
                    continue

                entries = [e for e in (rec.get("entries") or []) if isinstance(e, dict)] if rec else []
                if rec and rec.get("reviewed_empty") and not (side == "u" and op_tags):
                    continue

                max_w = max((int(e.get("weight") or 0) for e in entries), default=0)
                eff_w = min(_MAX_IMPORTANCE, max_w + (t_bonus if side == "u" else 0))
                if eff_w == 0:
                    continue

                all_ranges: list[list[int]] = []
                high_ranges: list[list[int]] = []
                hl_dir_set: set[str] = set()
                q_dir_set: set[str] = set()
                for e in entries:
                    ew = int(e.get("weight") or 0)
                    el = str(e.get("link") or "")
                    entry_eff_w = min(_MAX_IMPORTANCE, ew + (t_bonus if side == "u" else 0)) if ew > 0 else 0
                    if ew >= 1 and el in ("<", ">"):
                        hl_dir_set.add(el)
                    if entry_eff_w >= _HIGH_WEIGHT_MIN and el in ("<", ">"):
                        q_dir_set.add(el)
                    for rng in e.get("ranges") or []:
                        if isinstance(rng, list) and len(rng) == 2:
                            pair = [int(rng[0]), int(rng[1])]
                            if ew >= 1:
                                all_ranges.append(pair)
                            if entry_eff_w >= _HIGH_WEIGHT_MIN:
                                high_ranges.append(pair)

                hl_dirs = [d for d in ("<", ">") if d in hl_dir_set]
                q_dirs = [d for d in ("<", ">") if d in q_dir_set]

                merged_all = chatmarkup_core.union_ranges(all_ranges)
                merged_high = chatmarkup_core.union_ranges(high_ranges)

                if not merged_all and side == "u" and op_tags and msg_text:
                    merged_all = [[0, len(msg_text)]]
                    if eff_w >= _HIGH_WEIGHT_MIN:
                        merged_high = [[0, len(msg_text)]]

                if not merged_all and msg_text:
                    continue

                resolved_by_dir: dict[str, dict[str, Any]] = {}
                for d in ("<", ">"):
                    if d in hl_dir_set or d in q_dir_set:
                        ctx = _resolve_neighbor_context(
                            turn_num=tn,
                            side=side,
                            direction=d,
                            msg_id=mid,
                            ordered_turn_nums=ordered_turn_nums,
                            turn_index_map=turn_index_map,
                            clean_turns=clean_turns,
                            markup_by_turn=effective_markup,
                            verified_by_turn_map=v_by_turn_map,
                            allowed_msg_rows=allowed_msg_rows,
                        )
                        if ctx is not None:
                            resolved_by_dir[d] = ctx

                hl_paired_list = [resolved_by_dir[d] for d in hl_dirs if d in resolved_by_dir]
                q_paired_list = [resolved_by_dir[d] for d in q_dirs if d in resolved_by_dir]

                tot_tok = estimate_tokens(msg_text)
                hi_chars = sum(max(0, min(len(msg_text), e) - max(0, s)) for s, e in merged_all)
                tot_chars = len(msg_text.strip())
                is_full = bool(msg_text) and (
                    tot_chars <= _FULL_MSG_CHAR_MAX or (tot_chars > 0 and (hi_chars / tot_chars) >= _FULL_MSG_RATIO_MIN)
                )

                if is_full:
                    msg_quotes = [msg_text]
                    shown_tok = tot_tok
                    full_txt: str | None = msg_text
                else:
                    msg_quotes = [msg_text[s:e] for s, e in merged_all if 0 <= s < e <= len(msg_text)]
                    if ">" in hl_dir_set and _has_trailing_question(msg_text):
                        own_q = chatmarkup_core.extract_question_tail(msg_text, merged_all)
                        if own_q and own_q not in msg_quotes:
                            msg_quotes.append(own_q)
                    shown_tok = sum(estimate_tokens(q) for q in msg_quotes)
                    full_txt = None

                h_item: dict[str, Any] = {
                    "addr": addr,
                    "turn": tn,
                    "side": side,
                    "author": author,
                    "weight": eff_w,
                    "operator_tags": op_tags if side == "u" else [],
                    "full": is_full,
                    "shown_tokens": shown_tok,
                    "total_tokens": tot_tok,
                    "quotes": msg_quotes,
                    "full_text": full_txt,
                    "paired_context": hl_paired_list[0] if hl_paired_list else None,
                    "paired_contexts": hl_paired_list,
                }
                if mid:
                    h_item["msg_id"] = mid
                highlights_msgs.append(h_item)

                if merged_high:
                    # `quotes` emits strictly effective-weight 3..4 spans (never auto-expanding low-weight tails).
                    key_quotes = [msg_text[s:e] for s, e in merged_high if 0 <= s < e <= len(msg_text)]
                    if ">" in q_dir_set and _has_trailing_question(msg_text):
                        own_q_high = chatmarkup_core.extract_question_tail(msg_text, merged_all)
                        if own_q_high and own_q_high not in key_quotes:
                            key_quotes.append(own_q_high)
                    if key_quotes:
                        q_item: dict[str, Any] = {
                            "addr": addr,
                            "turn": tn,
                            "side": side,
                            "author": author,
                            "weight": eff_w,
                            "operator_tags": op_tags if side == "u" else [],
                            "quotes": key_quotes,
                            "paired_context": q_paired_list[0] if q_paired_list else None,
                            "paired_contexts": q_paired_list,
                        }
                        if mid:
                            q_item["msg_id"] = mid
                        quotes_out.append(q_item)

        return quotes_out, highlights_msgs

    fragments_out: list[dict[str, Any]] = []
    frags_index: dict[str, dict[str, Any]] = {}

    for fr in frag_items:
        fid = str(fr["id"])
        frags_index[fid] = fr
        tid = str(fr.get("topic") or "")
        if topic_filter and tid != topic_filter:
            continue
        if fragment_filter and fid != fragment_filter:
            continue

        t_nums = [int(x) for x in (fr.get("turns") or []) if isinstance(x, int) and not isinstance(x, bool)]
        tp_obj = topics_map.get(tid)

        fr_tasks = _effective_frag_links(fr, tp_obj, "tasks")
        fr_cores = _effective_frag_links(fr, tp_obj, "cores")

        full_dialogue_text = "\n\n".join(
            f"{clean_turns[n]['user_clean']}\n{clean_turns[n]['agent_clean']}"
            for n in t_nums
            if n in clean_turns
        )
        work_obj = fr.get("work") if isinstance(fr.get("work"), dict) else None
        work_full_text = ""
        if work_obj:
            work_full_text = "\n".join([
                str(work_obj.get("desc") or ""),
                *(str(x) for x in (work_obj.get("where") or [])),
                *(str(x) for x in (work_obj.get("findings") or [])),
            ])
        work_tokens = estimate_tokens(work_full_text) if work_obj else 0
        total_frag_tokens = estimate_tokens(full_dialogue_text) + work_tokens

        first_turn_at = ""
        for n in t_nums:
            if n in clean_turns and clean_turns[n]["at"]:
                first_turn_at = clean_turns[n]["at"]
                break

        raw_wo = fr.get("weight_override")
        wo_val = int(raw_wo) if isinstance(raw_wo, int) and not isinstance(raw_wo, bool) else None
        f_view: dict[str, Any] = {
            "id": fid,
            "topic": tid,
            "turns": t_nums,
            "importance": int(fr.get("importance") or 0),
            "weight_override": wo_val,
            "importance_effective": effective_scores.get(fid, int(fr.get("importance") or 0)),
            "memory_weight": memory_weights.get(fid, int(fr.get("importance") or 0)),
            "operator_tags": frag_tags_map.get(fid, []),
            "tasks": fr_tasks,
            "cores": fr_cores,
            "created_at": str(fr.get("created_at") or ""),
            "accepted_at_ns": memory_scoring.fragment_timestamp_ns(fr),
            "first_turn_at": first_turn_at or str(fr.get("created_at") or ""),
            "git_sha": str(fr.get("git_sha") or ""),
            "invalidates": [str(x) for x in (fr.get("invalidates") or []) if isinstance(x, str)],
            "invalidation_edges": [dict(x) for x in (fr.get("invalidation_edges") or []) if isinstance(x, dict)],
            "revoked_invalidations": [dict(x) for x in (fr.get("revoked_invalidations") or []) if isinstance(x, dict)],
            "tokens_est": total_frag_tokens,
            "log": str(fr.get("log") or ""),
        }

        if depth in ("quotes", "highlights"):
            q_list, h_msgs = build_message_items(t_nums)
            f_view["quotes"] = q_list
            if depth == "highlights":
                work_preview = (
                    {
                        "addr": f"{fid}/work",
                        "desc": str(work_obj.get("desc") or ""),
                        "files": extract_where_files([str(x) for x in (work_obj.get("where") or [])]),
                        "tokens_est": work_tokens,
                    }
                    if work_obj
                    else None
                )
                f_view["highlights"] = {
                    "messages": h_msgs,
                    "work": work_preview,
                }

        fragments_out.append(f_view)

    # Resolve separated `full` (`expand`) items by address.
    expanded: dict[str, Any] = {}

    def expand_one(raw_addr: str) -> None:
        addr = raw_addr.strip()
        if not addr:
            return
        if _FRAG_ID_RE.fullmatch(addr):
            if slice_cutoff is not None and addr in raw_frags_by_id:
                f_max = _frag_max_turn(raw_frags_by_id[addr])
                if f_max > slice_cutoff:
                    raise ChatMemoryRefused(
                        f"slice_out_of_bounds: fragment {addr} max turn {f_max} exceeds read_id cutoff {slice_cutoff} for {agent_id}",
                        status_code=422,
                    )
            fr = frags_index.get(addr)
            if not fr:
                if slice_cutoff is not None:
                    raise ChatMemoryRefused(
                        f"slice_out_of_bounds: fragment {addr} is not in read_id slice for {agent_id}",
                        status_code=422,
                    )
                return
            t_nums = [int(x) for x in (fr.get("turns") or []) if isinstance(x, int) and not isinstance(x, bool)]
            turn_payloads: list[dict[str, Any]] = []
            for n in t_nums:
                ct = clean_turns.get(n)
                if not ct:
                    continue
                if ct["user_clean"]:
                    u_addr = f"{n}/u"
                    u_obj = {
                        "addr": u_addr,
                        "kind": "message",
                        "turn": n,
                        "side": "u",
                        "author": "user",
                        "text": ct["user_clean"],
                        "tokens_est": estimate_tokens(ct["user_clean"]),
                    }
                    expanded[u_addr] = u_obj
                    turn_payloads.append(u_obj)
                t_mark = effective_markup.get(str(n))
                m_recs = t_mark.get("m") if isinstance(t_mark, dict) and isinstance(t_mark.get("m"), list) else []
                for mrec in m_recs:
                    if isinstance(mrec, dict):
                        mid = str(mrec.get("msg_id") or "")
                        if mid and mid in v_by_turn_map.get(n, {}):
                            m_addr = f"{n}/m:{mid}"
                            expand_one(m_addr)
                            if m_addr in expanded:
                                turn_payloads.append(expanded[m_addr])
                if ct["agent_clean"]:
                    a_addr = f"{n}/a"
                    a_obj = {
                        "addr": a_addr,
                        "kind": "message",
                        "turn": n,
                        "side": "a",
                        "author": "agent",
                        "text": ct["agent_clean"],
                        "tokens_est": estimate_tokens(ct["agent_clean"]),
                    }
                    expanded[a_addr] = a_obj
                    turn_payloads.append(a_obj)
            work_expanded = None
            if isinstance(fr.get("work"), dict):
                w_addr = f"{addr}/work"
                expand_one(w_addr)
                work_expanded = expanded.get(w_addr)
            expanded[addr] = {
                "addr": addr,
                "kind": "fragment",
                "fragment_id": addr,
                "turns": t_nums,
                "messages": turn_payloads,
                "work": work_expanded,
            }
            return

        if addr.endswith("/work") and _FRAG_ID_RE.fullmatch(addr[:-5]):
            fid = addr[:-5]
            if slice_cutoff is not None and fid in raw_frags_by_id:
                f_max = _frag_max_turn(raw_frags_by_id[fid])
                if f_max > slice_cutoff:
                    raise ChatMemoryRefused(
                        f"slice_out_of_bounds: fragment {fid} max turn {f_max} exceeds read_id cutoff {slice_cutoff} for {agent_id}",
                        status_code=422,
                    )
            fr = frags_index.get(fid)
            if slice_cutoff is not None and fr is None:
                raise ChatMemoryRefused(
                    f"slice_out_of_bounds: fragment {fid} is not in read_id slice for {agent_id}",
                    status_code=422,
                )
            work_obj = fr.get("work") if fr and isinstance(fr.get("work"), dict) else None
            if not work_obj:
                return
            where_l = [str(x) for x in (work_obj.get("where") or [])]
            find_l = [str(x) for x in (work_obj.get("findings") or [])]
            desc_s = str(work_obj.get("desc") or "")
            w_txt = "\n".join([desc_s, *where_l, *find_l])
            expanded[addr] = {
                "addr": addr,
                "kind": "work",
                "fragment_id": fid,
                "disclaimer": DISCLAIMER_AGENT,
                "desc": desc_s,
                "where": where_l,
                "findings": find_l,
                "files": extract_where_files(where_l),
                "tokens_est": estimate_tokens(w_txt),
            }
            return

        if addr.startswith("msg:"):
            mid = addr[4:].strip()
            if not mid or mid not in allowed_msg_rows:
                if mid and slice_cutoff is not None:
                    _all_l, all_v_map, _all_rows = _verified_turn_messages(
                        data_root,
                        chat_folder,
                        agent_id,
                        raw_turns_all,
                        stored_by_turn_all,
                    )
                    for tn_full, t_map in sorted(all_v_map.items()):
                        if mid in t_map and tn_full > slice_cutoff:
                            raise ChatMemoryRefused(
                                f"slice_out_of_bounds: message {mid} turn {tn_full} exceeds read_id cutoff {slice_cutoff} for {agent_id}",
                                status_code=422,
                            )
                    if mid in _all_rows:
                        raise ChatMemoryRefused(
                            f"slice_out_of_bounds: message {mid} parent sits after read_id cutoff {slice_cutoff} for {agent_id}",
                            status_code=422,
                        )
                raise ChatMemoryRefused(f"message {mid or addr} does not belong to chat {agent_id}")
            mrow = allowed_msg_rows[mid]
            mtxt = str(mrow.get("text") or "")
            expanded[addr] = {
                "addr": addr,
                "kind": "message",
                "side": "m",
                "msg_id": mid,
                "author": str(mrow.get("from_agent") or "agent"),
                "text": mtxt,
                "tokens_est": estimate_tokens(mtxt),
            }
            return

        m_turn = re.fullmatch(r"([0-9]+)/(u|a|m(?::([A-Za-z0-9_.:-]+))?)", addr)
        if m_turn:
            if not _ASCII_DIGITS_RE.fullmatch(m_turn.group(1)):
                raise ChatMemoryRefused(f"invalid turn number in expand: {addr[:40]}")
            tn = int(m_turn.group(1))
            if slice_cutoff is not None and tn > slice_cutoff:
                raise ChatMemoryRefused(
                    f"slice_out_of_bounds: turn {tn} exceeds read_id cutoff {slice_cutoff} for {agent_id}",
                    status_code=422,
                )
            side_spec = m_turn.group(2)
            mid = m_turn.group(3) or ""
            ct = clean_turns.get(tn)
            if side_spec == "u" and ct is not None:
                expanded[addr] = {
                    "addr": addr,
                    "kind": "message",
                    "turn": tn,
                    "side": "u",
                    "author": "user",
                    "text": ct["user_clean"],
                    "tokens_est": estimate_tokens(ct["user_clean"]),
                }
            elif side_spec == "a" and ct is not None:
                expanded[addr] = {
                    "addr": addr,
                    "kind": "message",
                    "turn": tn,
                    "side": "a",
                    "author": "agent",
                    "text": ct["agent_clean"],
                    "tokens_est": estimate_tokens(ct["agent_clean"]),
                }
            elif side_spec.startswith("m"):
                v_map = v_by_turn_map.get(tn, {})
                v_list = v_by_turn_list.get(tn, [])
                if mid:
                    if mid not in v_map:
                        raise ChatMemoryRefused(f"message {mid} does not belong to turn {tn} of chat {agent_id}")
                    mrow = v_map[mid]
                else:
                    if len(v_list) == 0:
                        raise ChatMemoryRefused(f"turn {tn} has no incoming message to expand")
                    if len(v_list) > 1:
                        raise ChatMemoryRefused(
                            f"turn {tn} has multiple incoming messages; specify {tn}/m:<msg_id>"
                        )
                    mrow = v_list[0]
                    mid = mrow["id"]
                mtxt = str(mrow.get("text") or "")
                expanded[addr] = {
                    "addr": addr,
                    "kind": "message",
                    "turn": tn,
                    "side": "m",
                    "msg_id": mid,
                    "author": str(mrow.get("from_agent") or "agent"),
                    "text": mtxt,
                    "tokens_est": estimate_tokens(mtxt),
                }

    for ea in expand_addrs or []:
        expand_one(ea)

    out: dict[str, Any] = {
        "coverage": coverage,
        "topics": topics_out,
        "fragments": fragments_out,
        "expanded": expanded,
    }
    if include_markup:
        out["markup_by_turn"] = effective_markup
    return out


def read_chat_memory(
    store: ViewStore,
    agent_id: str,
    *,
    project: str = "",
    depth: str = "",
    topic: str = "",
    fragment: str = "",
    expand: list[str] | None = None,
    read_id: str = "",
    caller_chat: str = "",
    include_markup: bool = False,
    operator_view: bool = False,
) -> dict[str, Any]:
    """GET /api/chats/{agent_id}/memory (MCP ``chat_memory``). Strictly P10-pure (0 disk writes)."""
    eff_depth = (depth or "").strip().lower()
    if not eff_depth:
        eff_depth = "highlights" if (fragment or "").strip() else "log"
    if eff_depth not in VALID_DEPTHS:
        raise ChatMemoryRefused(f"depth must be one of: {', '.join(VALID_DEPTHS)}")

    aid = _validate_agent_id(agent_id)
    request = _MemoryRequest(store)
    code, folder = _resolve_chat_folder(store, aid, project, request=request)
    mem_state = _read_state(store, code, aid, operator_view, ledger=request.source)
    snapshot = request.snapshot()
    clean_read_id = (read_id or "").strip()
    slice_cutoff: int | None = None
    slice_caller_chat = ""
    slice_allowed_cutoffs: dict[str, int] | None = None
    if clean_read_id:
        from . import memory_pack_engine

        try:
            slice_info = memory_pack_engine.validate_expand_read_slice(
                store.data_root,
                read_id=clean_read_id,
                snapshot=snapshot,
                caller_chat=caller_chat,
                target_chat=aid,
            )
        except memory_pack_engine.SliceExpiredError as exc:
            raise ChatMemoryRefused(str(exc), status_code=exc.status_code) from exc
        if not operator_view:
            # Disable stale slices even when an intermediate ancestor changed mode.
            for cid in dict.fromkeys([caller_chat, *slice_info["allowed_cutoffs"]]):
                if cid != aid:
                    _read_state(store, slice_info["project"], cid, False, snapshot)
        if slice_info["target_kind"] == "chat":
            slice_caller_chat = str(slice_info.get("caller_chat") or "")
            slice_allowed_cutoffs = {str(k): int(v) for k, v in (slice_info.get("allowed_cutoffs") or {}).items()}
            if aid in slice_allowed_cutoffs:
                slice_cutoff = int(slice_allowed_cutoffs[aid])

    built = _build_chat_views(
        data_root=store.data_root,
        chat_folder=folder,
        agent_id=aid,
        depth=eff_depth,
        topic_filter=(topic or "").strip(),
        fragment_filter=(fragment or "").strip(),
        expand_addrs=expand,
        include_markup=include_markup,
        store=store,
        slice_cutoff=slice_cutoff,
        slice_caller_chat=slice_caller_chat,
        slice_allowed_cutoffs=slice_allowed_cutoffs,
        snapshot=snapshot,
        operator_view=operator_view,
    )
    return {
        "project": code,
        "agent_id": aid,
        "depth": eff_depth,
        "state": mem_state,
        **built,
    }


_HOOK_CONTEXT_FIELDS: frozenset[str] = frozenset(
    ("caller_chat", "source_tool", "delivery_key", "session_id", "turn", "after_turn")
)


def _transfer_error(detail: str) -> str:
    return detail if detail.startswith("memory not transferred:") else f"memory not transferred: {detail}"


def _is_critical_target_task(store: ViewStore, project: str, target: dict[str, Any]) -> bool:
    if str(target.get("kind") or "") != "task":
        return False
    tid = memory_scoring.normalize_task_id(str(target.get("task") or ""))
    if not tid:
        return False
    try:
        row = store.query_one(
            "SELECT human_attention, priority, tags FROM tasks_mutual WHERE project = ? AND id = ?",
            (project, tid),
        )
    except Exception:  # noqa: BLE001
        row = None
    if not isinstance(row, dict):
        return False
    if str(row.get("human_attention") or "").strip() == "critical":
        return True
    return str(row.get("priority") or "").strip().lower() in ("p0", "critical")


def _apply_experiment_bundle_overrides(
    data_root: Path,
    bundle: dict[str, Any],
    engine_overrides: dict[str, Any],
    snapshot: memory_index.MemorySnapshot,
) -> dict[str, Any]:
    from . import memory_telemetry

    return memory_telemetry.apply_experiment_bundle_overrides(data_root, bundle, engine_overrides, snapshot=snapshot)


def assemble_memory_context(
    store: ViewStore,
    url_agent_id: str,
    body: Any,
    *,
    hook_projects: tuple[str, ...] = (),
) -> dict[str, Any]:
    """POST /api/chats/{agent_id}/memory/context (MCP ``memory_context`` and X-SP-Stop-Proof hooks)."""
    if not isinstance(body, dict):
        raise ChatMemoryRefused("send the body as a JSON object")

    aid = _validate_agent_id(url_agent_id)
    who = actors.identity_of(body)
    if actors.is_agent(who) and who != aid:
        raise ChatMemoryRefused("an agent may only assemble memory_context on its own chat", status_code=403)

    clean_req = {k: v for k, v in body.items() if k not in ("agent_id", "actor")}
    is_hook = any(k in clean_req for k in _HOOK_CONTEXT_FIELDS)
    if is_hook and not hook_projects:
        raise ChatMemoryRefused("hook memory_context fields are for the chat's own capture hook", status_code=403)

    req_proj = body.get("project")
    if req_proj is not None and not isinstance(req_proj, str):
        raise ChatMemoryRefused("project is one project code, as text")
    request = _MemoryRequest(store)
    req_proj_clean = str(req_proj or "").strip()
    if actors.is_agent(who) and req_proj_clean and chatstore.is_code(req_proj_clean):
        if req_proj_clean in _known_project_codes(store) and req_proj_clean not in hook_projects:
            ok_req, reason_req = memberships.may_write(store, who, req_proj_clean, request=request)
            if not ok_req:
                raise ChatMemoryRefused(reason_req, status_code=403)
    code, _folder = _resolve_chat_folder(store, aid, req_proj_clean, request=request)
    if actors.is_agent(who) and code not in hook_projects:
        ok, reason = memberships.may_write(store, who, code, request=request)
        if not ok:
            raise ChatMemoryRefused(reason, status_code=403)

    strict_res = hookshared.strict_settings_sections(
        store.data_root,
        ("memory", "projects", "chats"),
        lock_held=False,
    )
    if not strict_res.known:
        raise ChatMemoryRefused(
            f"memory not transferred: state is unknown for {aid}, settings.json is unreadable or damaged: {strict_res.reason}",
            status_code=409,
        )

    home = chatmarkup_core._resolve_home_project_strict(store.data_root, code, aid, ledger=request.source)
    mem_state = chatmarkup_core.resolve_chat_memory_state(store.data_root, project=code, agent_id=aid, resolved_home=home)
    if mem_state.get("state") == "unknown":
        raise ChatMemoryRefused(
            f"memory not transferred: chat memory state is unknown for {aid}",
            status_code=409,
        )
    if not mem_state.get("enabled"):
        raise ChatMemoryRefused(
            f"memory not transferred: chat memory is off for {aid} (enable it with #memory, on the chat or project in the dashboard, or in Settings › Chat memory)",
            status_code=409,
        )

    from . import app_settings

    try:
        raw_settings = chatmarkup_core.read_json_strict(store.data_root / chatmarkup_core.SETTINGS_FILENAME)
    except chatmarkup_core.MemoryStorageError as exc:
        raise ChatMemoryRefused(str(exc), status_code=409) from exc
    settings_for_ctx: dict[str, Any] = {
        **app_settings.memory_options(raw_settings),
        "memory": raw_settings.get("memory", {}),
    }

    from . import memory_pack_candidates, memory_pack_engine, memory_telemetry

    snapshot = request.snapshot()
    raw_t = clean_req.get("target")
    raw_target_preview: dict[str, Any] = dict(raw_t) if isinstance(raw_t, dict) else {}
    is_crit = _is_critical_target_task(store, req_proj_clean or code, raw_target_preview)
    try:
        exp_info: dict[str, Any] = memory_telemetry.resolve_experiment_arm(
            store.data_root,
            project=req_proj_clean or code,
            caller_chat=aid,
            settings_doc=settings_for_ctx,
            is_critical_task=is_crit,
            persist=False,
            snapshot=snapshot,
        )
    except memory_telemetry.ExperimentStateError as exc:
        raise ChatMemoryRefused(str(exc), status_code=409) from exc
    except memory_telemetry.ExperimentConfigError:
        exp_info = {"active": False}

    context = memory_pack_candidates.CandidateContext(store, snapshot)

    def _validate_and_build(cur_exp: dict[str, Any]) -> tuple[dict[str, Any], str, dict[str, Any]]:
        try:
            val_req = mcp_memory_context.validate_memory_context_request(
                clean_req,
                default_caller_chat=aid,
                default_project=code,
                settings_doc=settings_for_ctx,
                exp_arm_overrides=cur_exp.get("exp_arm_overrides") or None,
                is_hook_endpoint=bool(hook_projects),
                url_agent_id=aid,
            )
        except mcp_memory_context.MemoryContextValidationError as exc:
            raise ChatMemoryRefused(_transfer_error(exc.detail), status_code=exc.status_code) from exc

        res_proj = str(val_req["project"])
        if res_proj not in _known_project_codes(store):
            raise LookupError(f"project:{res_proj}")
        if actors.is_agent(who) and res_proj not in hook_projects:
            ok_proj, reason_proj = memberships.may_write(store, who, res_proj, request=request)
            if not ok_proj:
                raise ChatMemoryRefused(reason_proj, status_code=403)

        try:
            cand_bundle = memory_pack_candidates.build_candidate_bundle(
                store,
                caller_chat=aid,
                project=res_proj,
                target=val_req["target"],
                budget=int(val_req["budget"]),
                focus=val_req["focus"],
                explore=float(val_req["explore"]),
                entry_mode=str(val_req["entry_mode"]),
                exp_badge=str(cur_exp.get("exp_badge") or ""),
                context=context,
            )
        except chatmarkup_core.MemoryStorageError as exc:
            raise ChatMemoryRefused(_transfer_error(str(exc)), status_code=409) from exc
        except memory_pack_candidates.MemoryContextRefused as exc:
            raise ChatMemoryRefused(_transfer_error(exc.detail), status_code=exc.status_code) from exc
        return val_req, res_proj, cand_bundle

    validated, resolved_project, bundle = _validate_and_build(exp_info)

    # P24: persist experiment enrollment ONLY after all validation, ACL, and storage checks pass!
    if exp_info.get("needs_persist"):
        try:
            persisted_exp: dict[str, Any] = memory_telemetry.resolve_experiment_arm(
                store.data_root,
                project=resolved_project,
                caller_chat=aid,
                settings_doc=settings_for_ctx,
                is_critical_task=is_crit,
                persist=True,
                snapshot=snapshot,
            )
        except memory_telemetry.ExperimentStateError as exc:
            raise ChatMemoryRefused(_transfer_error(str(exc)), status_code=409) from exc
        except memory_telemetry.ExperimentConfigError:
            persisted_exp = {"active": False}
        if persisted_exp.get("exp_arm") != exp_info.get("exp_arm"):
            exp_info = persisted_exp
            validated, resolved_project, bundle = _validate_and_build(exp_info)
        else:
            exp_info = persisted_exp

    eng_overrides = dict(exp_info.get("engine_overrides") or {})
    bundle = _apply_experiment_bundle_overrides(
        store.data_root,
        bundle,
        eng_overrides,
        context.snapshot,
    )
    packed = memory_pack_engine.pack_and_render_bundle(
        bundle, estimate_tokens_fn=estimate_tokens,
        gamma=float(eng_overrides.get("gamma", memory_pack_engine.RANK_COST_EXPONENT)),
    )

    read_id = memory_pack_engine.register_read_slice(
        store.data_root,
        caller_chat=aid,
        project=resolved_project,
        target_kind=str(validated["target"]["kind"]),
        access_epoch=int(bundle["access_epoch"]),
        allowed_cutoffs=bundle.get("allowed_cutoffs"),
    )

    eff_params: dict[str, Any] = {
        "budget": int(validated["budget"]),
        "focus": validated["focus"],
        "explore": float(validated["explore"]),
        **eng_overrides,
    }
    memory_telemetry.record_memory_read(
        store.data_root,
        snapshot=context.snapshot,
        project=resolved_project,
        caller_chat=aid,
        read_id=read_id,
        target=validated["target"],
        budget=int(validated["budget"]),
        focus=validated["focus"],
        explore=float(validated["explore"]),
        entry_mode=str(validated["entry_mode"]),
        source_tool=str(validated.get("source_tool") or "mcp_memory_context"),
        delivery_key=validated.get("delivery_key"),
        session_id=str(validated.get("session_id") or ""),
        turn=validated.get("turn"),
        after_turn=validated.get("after_turn"),
        explicit_fields=validated.get("explicit_fields") or (),
        exp_id=exp_info.get("exp_id"),
        exp_arm=exp_info.get("exp_arm"),
        exp_frozen=bool(exp_info.get("frozen")),
        effective_params=eff_params,
        bundle=bundle,
        packed=packed,
        settings_doc=settings_for_ctx,
    )

    return mcp_memory_context.build_memory_context_envelope(
        read_id=read_id,
        packet=str(packed["packet"]),
        target=validated["target"],
        budget=int(validated["budget"]),
        tokens_est=int(packed["tokens_est"]),
        entry_mode=str(validated["entry_mode"]),
        explore=float(validated["explore"]),
        extra_meta={
            "transfer": packed["transfer"],
            "collapsed_count": int(packed.get("collapsed_count") or 0),
        },
    )


_OBSERVATION_MAX_ITEMS = 128
_EXPAND_ADDRESS = re.compile(
    r"(?:fr_[0-9]{2,6}(?:/work)?|msg:msg_[A-Za-z0-9_.-]{1,64}|[1-9][0-9]{0,8}/(?:u|a|m(?::msg_[A-Za-z0-9_.-]{1,64})?))"
)
_PROBLEM_REF = re.compile(r"pb_[A-Za-z0-9_-]{1,64}")


def _observation_ids(raw: Any, name: str, pattern: re.Pattern[str]) -> list[str]:
    if (not isinstance(raw, list) or len(raw) > _OBSERVATION_MAX_ITEMS
            or any(not isinstance(item, str) or not pattern.fullmatch(item) or ".." in item for item in raw)):
        raise ChatMemoryRefused(f"{name} must contain at most {_OBSERVATION_MAX_ITEMS} valid IDs or addresses")
    return raw


def _target_ref(body: dict[str, Any], event: str) -> str:
    value = body.get("target_ref", "")
    if value == "" and event in ("mcp_search", "operator_problem"):
        return ""
    pattern = {"operator_problem": _PROBLEM_REF, "raw_chat_memory": _AGENT_ID_RE, "task_thread_detail": _TASK_ID_RE}.get(event)
    if not pattern or not isinstance(value, str) or len(value) > 80 or not pattern.fullmatch(value) or ".." in value:
        raise ChatMemoryRefused("invalid target_ref for memory observation")
    return value


def ack_chat_memory_hook(
    store: ViewStore,
    url_agent_id: str,
    body: Any,
    *,
    hook_projects: tuple[str, ...],
) -> dict[str, Any]:
    """POST /api/chats/{agent_id}/memory/ack — X-SP-Stop-Proof hook telemetry ack & observations."""
    if not isinstance(body, dict):
        raise ChatMemoryRefused("send the body as a JSON object")
    aid = _validate_agent_id(url_agent_id)
    who = actors.identity_of(body)
    if not actors.is_agent(who) or who != aid or not hook_projects:
        raise ChatMemoryRefused("a chat memory hook call is for its own capture hook", status_code=403)

    req_proj = body.get("project")
    if req_proj is not None and not isinstance(req_proj, str):
        raise ChatMemoryRefused("project is one project code, as text")
    code, _folder = _resolve_chat_folder(store, aid, str(req_proj or "").strip())
    if code not in hook_projects:
        ok, reason = memberships.may_write(store, who, code, for_write=True)
        if not ok:
            raise ChatMemoryRefused(reason, status_code=403)

    from . import memory_telemetry

    kind = str(body.get("kind") or "").strip()
    if kind == "delivery_ack":
        raw_dk = body.get("delivery_key")
        raw_rid = body.get("read_id")
        if not isinstance(raw_rid, str) or not raw_rid.strip():
            raise ChatMemoryRefused("read_id must be a non-empty string")
        if not (isinstance(raw_dk, str) or (isinstance(raw_dk, list) and len(raw_dk) == 2)):
            raise ChatMemoryRefused("delivery_key must be a non-empty string or 2-element list")
        return memory_telemetry.ack_memory_delivery(
            store.data_root,
            project=code,
            caller_chat=aid,
            delivery_key=raw_dk,
            read_id=raw_rid.strip(),
        )
    if kind == "stop_observed":
        raw_turn = body.get("turn")
        if isinstance(raw_turn, bool) or not isinstance(raw_turn, int) or raw_turn < 0:
            raise ChatMemoryRefused("turn must be a non-negative integer")
        raw_targets = _observation_ids(body.get("raw_chat_md_targets", []), "raw_chat_md_targets", _AGENT_ID_RE)
        result = memory_telemetry.record_stop_observation(
            store.data_root, project=code, caller_chat=aid, turn=raw_turn, raw_chat_md_targets=raw_targets,
        )
        hint = None
        if result.get("recorded"):
            try:
                hint = memory_telemetry.check_weight_calibration_hint(
                    store.data_root, project=code, agent_id=aid, current_turn=raw_turn + 1, persist_cooldown=False,
                )
            except (OSError, chatmarkup_core.MemoryStorageError):
                # A failed optional hint must not cause duplicate stop observations on retry.
                pass
        return {**result, "calibration_hint": hint}
    if kind == "problem_observed":
        raw_turn = body.get("turn")
        if raw_turn is not None and (isinstance(raw_turn, bool) or not isinstance(raw_turn, int) or raw_turn < 0):
            raise ChatMemoryRefused("turn must be a non-negative integer")
        target_ref = _target_ref(body, "operator_problem")
        return memory_telemetry.record_memory_bypass(
            store.data_root,
            project=code,
            caller_chat=aid,
            event_kind="operator_problem",
            target_ref=target_ref,
            turn=raw_turn,
            ambiguity="high",
        )
    raise ChatMemoryRefused(f"unsupported memory ack kind: {kind!r}")


def observe_chat_memory_mcp(store: ViewStore, url_agent_id: str, body: Any) -> dict[str, Any]:
    """POST /api/chats/{agent_id}/memory/observe — MCP read-tool sidecar for expand & bypass telemetry."""
    if not isinstance(body, dict):
        raise ChatMemoryRefused("send the body as a JSON object")
    allowed_keys = {
        "agent_id",
        "actor",
        "project",
        "kind",
        "read_id",
        "target_chat",
        "requested_addrs",
        "expanded_unique_addrs",
        "tokens_added",
        "event_kind",
        "target_ref",
    }
    unknown = sorted(str(k) for k in body if k not in allowed_keys)
    if unknown:
        raise ChatMemoryRefused(f"unknown field(s) in memory observe: {', '.join(unknown)}")

    aid = _validate_agent_id(url_agent_id)
    who = actors.identity_of(body)
    if actors.is_agent(who) and who != aid:
        raise ChatMemoryRefused("an agent may only record memory observations on its own chat", status_code=403)

    req_proj = body.get("project")
    if req_proj is not None and not isinstance(req_proj, str):
        raise ChatMemoryRefused("project is one project code, as text")
    req_proj_clean = str(req_proj or "").strip()
    if actors.is_agent(who) and req_proj_clean and chatstore.is_code(req_proj_clean):
        if req_proj_clean in _known_project_codes(store):
            ok_req, reason_req = memberships.may_write(store, who, req_proj_clean, for_write=True)
            if not ok_req:
                raise ChatMemoryRefused(reason_req, status_code=403)
    code, _folder = _resolve_chat_folder(store, aid, req_proj_clean)
    if actors.is_agent(who):
        ok, reason = memberships.may_write(store, who, code, for_write=True)
        if not ok:
            raise ChatMemoryRefused(reason, status_code=403)

    from . import memory_telemetry

    kind = str(body.get("kind") or "").strip()
    read_id = str(body.get("read_id") or "").strip()
    if kind == "expand":
        req_addrs = _observation_ids(body.get("requested_addrs"), "requested_addrs", _EXPAND_ADDRESS)
        exp_addrs = body.get("expanded_unique_addrs")
        if exp_addrs is not None:
            exp_addrs = _observation_ids(exp_addrs, "expanded_unique_addrs", _EXPAND_ADDRESS)
        tok_added = body.get("tokens_added", 0)
        if isinstance(tok_added, bool) or not isinstance(tok_added, int) or tok_added < 0:
            raise ChatMemoryRefused("tokens_added must be a non-negative integer")
        target_chat = _observation_ids([body.get("target_chat", aid)], "target_chat", _AGENT_ID_RE)[0]
        return memory_telemetry.record_memory_expand(
            store.data_root,
            project=code,
            caller_chat=aid,
            read_id=read_id,
            target_chat=target_chat,
            requested_addrs=req_addrs,
            expanded_unique_addrs=exp_addrs,
            tokens_added=tok_added,
        )
    if kind == "bypass":
        ev_kind = str(body.get("event_kind") or "").strip()
        if ev_kind not in ("raw_chat_memory", "task_thread_detail", "mcp_search"):
            raise ChatMemoryRefused(f"unsupported MCP bypass event_kind: {ev_kind!r}")
        target_ref = _target_ref(body, ev_kind)
        return memory_telemetry.record_memory_bypass(
            store.data_root,
            project=code,
            caller_chat=aid,
            event_kind=ev_kind,
            target_ref=target_ref,
            read_id=read_id,
        )
    raise ChatMemoryRefused(f"unsupported memory observe kind: {kind!r}")


def set_chat_memory_mode_operator(store: ViewStore, agent_id: str, body: Any) -> dict[str, Any]:
    """POST /api/chats/{agent_id}/memory/mode — operator-only toggle of ``settings.json["chats"][agent_id]["memory"]``."""
    if not isinstance(body, dict):
        raise ChatMemoryRefused("send the body as a JSON object")
    if "enabled" not in body or not (body["enabled"] is None or isinstance(body["enabled"], bool)):
        raise ChatMemoryRefused("enabled must be true, false or null")
    req_proj = body.get("project")
    if req_proj not in (None, "") and not isinstance(req_proj, str):
        raise ChatMemoryRefused("project is one project code, as text")
    aid = _validate_agent_id(agent_id)
    code, _folder = _resolve_chat_folder(store, aid, str(req_proj or ""))
    try:
        hookshared.set_chat_feature_choice(store.data_root, aid, "memory", body["enabled"])
    except (OSError, ValueError, TimeoutError) as exc:
        raise ChatMemoryRefused(f"cannot update settings.json: {exc}", status_code=409) from exc
    state = chatmarkup_core.resolve_chat_memory_state(store.data_root, project=code, agent_id=aid)
    return {"project": code, "agent_id": aid, "state": state}


def _known_project_codes(store: ViewStore) -> set[str]:
    codes: set[str] = {pf.code for pf in store.projects if pf.code}
    proj_root = store.data_root / "projects"
    try:
        if proj_root.is_dir():
            for p in proj_root.iterdir():
                if not p.name.startswith(".") and p.is_dir() and chatstore.is_code(p.name):
                    codes.add(p.name)
    except OSError:
        pass
    return codes


def project_memory_state(store: ViewStore, project: str) -> dict[str, Any]:
    """GET /api/projects/{project}/memory (P10-pure)."""
    code = (project or "").strip()
    if not chatstore.is_code(code):
        raise ChatMemoryRefused(f"invalid project code: {code}")
    if code not in _known_project_codes(store):
        raise LookupError(f"project not found: {code}")
    return chatmarkup_core.resolve_project_memory_state(store.data_root, code)


def project_memory_overview(store: ViewStore) -> dict[str, Any]:
    """GET /api/projects/memory — all known projects with their memory setting (P10-pure)."""
    base_state = chatmarkup_core.resolve_project_memory_state(store.data_root, "")
    rows = [
        chatmarkup_core.resolve_project_memory_state(store.data_root, code)
        for code in sorted(_known_project_codes(store))
    ]
    return {
        "state": base_state["state"],
        "source": base_state["source"],
        "global_enabled": base_state["global_enabled"],
        "projects": rows,
    }


def set_project_memory_mode_operator(store: ViewStore, project: str, body: Any) -> dict[str, Any]:
    """POST /api/projects/{project}/memory — operator-only toggle of ``settings.json["projects"][code]["memory"]``."""
    if not isinstance(body, dict):
        raise ChatMemoryRefused("send the body as a JSON object")
    if "enabled" not in body or not (body["enabled"] is None or isinstance(body["enabled"], bool)):
        raise ChatMemoryRefused("enabled must be true, false or null")
    code = (project or "").strip()
    if not chatstore.is_code(code):
        raise ChatMemoryRefused(f"invalid project code: {code}")
    if code not in _known_project_codes(store):
        raise LookupError(f"project not found: {code}")
    try:
        hookshared.set_project_feature_choice(store.data_root, code, "memory", body["enabled"])
    except (OSError, ValueError, TimeoutError) as exc:
        raise ChatMemoryRefused(f"cannot update settings.json: {exc}", status_code=409) from exc
    return chatmarkup_core.resolve_project_memory_state(store.data_root, code)


def _task_matches(task_id: str, candidate_tasks: list[str]) -> bool:
    base = task_id.split(".", 1)[0]
    for cand in candidate_tasks:
        c = str(cand or "").strip()
        if c == task_id or c.split(".", 1)[0] == base:
            return True
    return False


def _sessions_by_turn(store: ViewStore, agent_id: str) -> dict[int, str]:
    out: dict[int, str] = {}
    for s in store.query("SELECT id, turns_json FROM sessions WHERE agent_id = ?", (agent_id,)):
        try:
            for t in json.loads(s.get("turns_json") or "[]"):
                out[int(t.get("n") or 0)] = str(s["id"])
        except (ValueError, TypeError):
            continue
    return out


def task_chat_fragment_entries(store: ViewStore, task_id: str, project: str = "", *, operator_view: bool = False) -> list[dict[str, Any]]:
    """Collect ``kind == 'chat_fragment'`` entries for ``taskreview.get_task_thread`` (P10-pure)."""
    entries: list[dict[str, Any]] = []
    target_proj = (project or "").strip() or None

    has_mem = chatmarkup_core.MEMORY_DIRNAME
    snapshot = memory_index.read_snapshot(store.data_root)
    fold, _ = snapshot.lineage.membership()
    joined = {aid for aid in fold.agents() if target_proj in fold.joined(aid)} if target_proj else set()
    for (origin, agent_id), chat in snapshot.chats.items():
        if target_proj and origin != target_proj and agent_id not in joined:
            continue
        folder = chat.folder
        if not (folder / has_mem).exists():
            continue
        if not operator_view and snapshot.mode(agent_id, chat.origin) != "on":
            continue
        topics_doc, frags_doc = _read_topics_and_fragments_pure(folder / chatmarkup_core.MEMORY_DIRNAME)
        raw_items = frags_doc.get("items") if isinstance(frags_doc.get("items"), list) else []
        if not raw_items:
            continue

        topics_map = {
            str(t.get("id")): t
            for t in (topics_doc.get("items") or [])
            if isinstance(t, dict) and t.get("id")
        }

        has_match = False
        for fr in raw_items:
            if not isinstance(fr, dict):
                continue
            tp = topics_map.get(str(fr.get("topic") or ""))
            fr_tasks = _effective_frag_links(fr, tp, "tasks")
            if _task_matches(task_id, fr_tasks):
                has_match = True
                break
        if not has_match:
            continue

        built = _build_chat_views(
            data_root=store.data_root,
            chat_folder=folder,
            agent_id=agent_id,
            depth="highlights",
            operator_view=operator_view,
            scoring_target_kind="task",
            snapshot=snapshot,
            scoring_scope_id=task_id,
            store=store,
        )
        sess_map = _sessions_by_turn(store, agent_id)
        for f_view in built["fragments"]:
            if not _task_matches(task_id, f_view.get("tasks") or []):
                continue
            t_nums = f_view.get("turns") or []
            first_turn = int(t_nums[0]) if t_nums else 0
            when = str(f_view.get("first_turn_at") or f_view.get("created_at") or "")
            fid = str(f_view["id"])
            entries.append({
                "entry_id": f"cf_{agent_id}_{fid}",
                "task_id": task_id,
                "entry_class": "progress",
                "kind": "chat_fragment",
                "status": "logged",
                "stage": "",
                "ball": "",
                "human_attention": "",
                "actor": agent_id,
                "actor_role": "",
                "at": when,
                "created_at": when,
                "recorded_at": str(f_view.get("created_at") or when),
                "headline": "",
                "body_md": "",
                "choices": [],
                "leftovers": [],
                "before_after": None,
                "evidence": [],
                "supersedes_entry_id": "",
                "batch_note_id": "",
                "agent_id": agent_id,
                "session_id": sess_map.get(first_turn, ""),
                "fragment_id": fid,
                "topic_id": str(f_view.get("topic") or ""),
                "turns": t_nums,
                "importance": f_view["importance"],
                "weight_override": f_view.get("weight_override"),
                "importance_effective": f_view["importance_effective"],
                "memory_weight": f_view["memory_weight"],
                "operator_tags": f_view["operator_tags"],
                "cores": f_view["cores"],
                "tokens_est": f_view["tokens_est"],
                "log": f_view["log"],
                "quotes": f_view.get("quotes") or [],
                "highlights": f_view.get("highlights") or {"messages": [], "work": None},
            })

    entries.sort(key=lambda e: (str(e.get("created_at") or ""), str(e.get("entry_id") or "")))
    return entries
