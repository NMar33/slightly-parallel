"""Stage 2b Chat & Agent Memory slice resolver, Step-1 budgeter, and Step-2 candidate builder.

Implements ``build_candidate_bundle`` (§6.1, §6.2, §6.3 items 1–3 of the Stage 2 spec):
- Strictly P10-pure: zero directories, files, lockfiles, or DuckDB mutations on disk.
- Unified slice filter BEFORE all math (``effective_up_to_turn``, ``max(f.turns) <= T`` with mixed
  fragments excluded completely so pre-fork turns ``<= T`` stay unfragmented, post-cutoff arrows
  and invalidations completely non-existent in ``chat`` slices).
- Project isolation strictly via ``memory_lineage.allowed_projects_for_chat`` and
  ``memory_lineage.resolve_effective_cutoffs`` (zero duplicate membership traversal).
- Step 1 caps (``header_cap``, ``overhead_reserve``, ``tail_cap``, ``bare_log_cap``), target
  passport without ``#vision/#decision`` dumps, and ``tail_items`` ordering/truncation.
- Step 2 candidates: ``focus`` (``last`` and ``range`` with linear ``±shoulder`` decay), unified
  admission ``P + boost_focus >= 0.5`` before ``Δ_level``, suppressed fragments locked at ``log``
  with ``P_inv`` and up to 2 ``inline_replacements`` (excluding 0-coverage descendant footnotes),
  uncovered replies beyond ``tail_cap`` strictly for ``target.kind == "chat"`` without ``topic``,
  1-hop ``paired_arrows`` (priority 1..5), and non-recursive ``±1`` ``soft_neighbors``.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import threading
from typing import Any, Mapping, Sequence

from . import (
    chatmarkup_core,
    chatmemory,
    chatstore,
    corelib,
    csvio,
    memory_index,
    memory_invalidation,
    memory_lineage,
    memory_scoring,
    msgledger,
)
from .db import ViewStore

# ---------------------------------------------------------------------------
# Constants (named for refactoring_budget.py compliance)
# ---------------------------------------------------------------------------

MIN_BUDGET_TOKENS = 1500
MAX_HEADER_CAP_TOKENS = 500
MAX_LOADED_CHAT_CACHE_ENTRIES = 64
MAX_OVERHEAD_RESERVE_TOKENS = 300
FALLBACK_SLICE_MAX_TOKENS = 150
MAX_PASSPORT_SUMMARY_CHARS = 360
MAX_TURN_SPAN_LIMIT = 5000
UNBOUNDED_SELF_TURN_LIMIT = 999_999_999

HEADER_BUDGET_RATIO = 0.10
OVERHEAD_BUDGET_RATIO = 0.08
TAIL_BUDGET_RATIO = 0.25
BARE_LOG_BUDGET_RATIO = 0.35

DEFAULT_FOCUS_BOOST = 2.0
DEFAULT_FOCUS_SHOULDER_STEPS = 10
MIN_FULL_ADMISSION_WEIGHT = 2

HTTP_BAD_REQUEST_CODE = 422
HTTP_NOT_FOUND_CODE = 404

SIDE_RANK_BY_KIND: Mapping[str, int] = {
    "u": 0,
    "m": 1,
    "a": 2,
}

VALID_TARGET_KINDS: frozenset[str] = frozenset({"chat", "task", "core"})
VALID_ENTRY_MODES: frozenset[str] = frozenset({"fresh", "resume", "compact", "handover", "unknown"})

_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_TASK_ID_RE = re.compile(r"^tk_[A-Za-z0-9_-]{4,64}(?:\.\d+)?$")
_CORE_ID_RE = re.compile(r"^cr_[A-Za-z0-9_-]{4,64}$")
_TOPIC_ID_RE = re.compile(r"^tp_\d{2,6}$")
_FRAG_ID_RE = re.compile(r"^fr_\d{2,6}$")
_WHITESPACE_RE = re.compile(r"\s+")


class MemoryContextRefused(ValueError):
    """Validation, target-lookup, or access-boundary refusal leaving disk untouched."""

    def __init__(self, detail: str, *, status_code: int = HTTP_BAD_REQUEST_CODE) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Internal loaded-chat representation
# ---------------------------------------------------------------------------


@dataclass
class _TurnSlot:
    turn: int
    at_iso: str
    turn_ts_ns: int
    user_clean: str
    agent_clean: str
    quote_spans: list[Any]
    u_rec: dict[str, Any] | None
    a_rec: dict[str, Any] | None
    m_items: list[tuple[str, dict[str, str], dict[str, Any] | None]]
    memo: dict[Any, Any] = field(default_factory=dict)


@dataclass
class _LoadedChat:
    chat_id: str
    project: str
    folder: Path
    meta: dict[str, Any]
    cutoff_turn: int | None
    turns_by_num: dict[int, _TurnSlot]
    ordered_turns: list[int]
    skipped_turns: set[int]
    topic_ids: set[str]
    all_fragments: list[memory_index.IndexedFragment]
    allowed_msg_rows: dict[str, dict[str, str]]


@dataclass
class _RawMessageUnit:
    addr_key: str
    chat_id: str
    turn: int
    side: str
    msg_id: str
    expand_addr: str
    parent_frag_qual_id: str | None
    parent_frag_fid: str
    topic_id: str
    turn_ts_ns: int
    chrono_tuple: tuple[int, str, int, int, str]
    node: memory_scoring.MessageNode
    rec: dict[str, Any] | None
    full_text: str
    full_tokens: int
    w: int
    d: int
    closed_in_core: bool
    suppressed_only: bool


# ---------------------------------------------------------------------------
# Formatting, truncation, and timestamp helpers
# ---------------------------------------------------------------------------


def _format_expand_call(target_chat: str, caller_chat: str, addrs: Sequence[str]) -> str:
    rendered_addrs = ", ".join(f'"{a}"' for a in addrs)
    if caller_chat and target_chat == caller_chat:
        return f"chat_memory(expand=[{rendered_addrs}])"
    return f'chat_memory(chat="{target_chat}", expand=[{rendered_addrs}])'


def _single_line(raw: Any, *, max_chars: int = MAX_PASSPORT_SUMMARY_CHARS) -> str:
    s = _WHITESPACE_RE.sub(" ", str(raw or "")).strip()
    if not s:
        return ""
    # Strip raw operator hashtag markers so target passports never echo #vision/#decision dumps.
    s = re.sub(r"(?<![\w#])#(?:vision|decision|important|rule|problem|pin|carry(?:-brief)?)\b", "", s, flags=re.IGNORECASE)
    s = _WHITESPACE_RE.sub(" ", s).strip()
    if len(s) > max_chars:
        return s[: max_chars - 1].rstrip() + "…"
    return s


def _truncate_text_to_token_cap(text: str, max_tokens: int, *, suffix: str = "…") -> str:
    """ deterministically truncate ``text`` so ``estimate_tokens(result) <= max_tokens``."""
    if max_tokens <= 0:
        return ""
    if chatmemory.estimate_tokens(text) <= max_tokens:
        return text
    suf_tok = chatmemory.estimate_tokens(suffix) if suffix else 0
    if suf_tok >= max_tokens:
        # Ultra-tight cap: trim suffix itself to fit max_tokens.
        lo_s, hi_s = 1, len(suffix)
        best_s = suffix[:1]
        while lo_s <= hi_s:
            mid_s = (lo_s + hi_s) // 2
            cand_s = suffix[:mid_s]
            if chatmemory.estimate_tokens(cand_s) <= max_tokens:
                best_s = cand_s
                lo_s = mid_s + 1
            else:
                hi_s = mid_s - 1
        return best_s

    lo, hi = 0, len(text)
    best = suffix
    while lo <= hi:
        mid = (lo + hi) // 2
        prefix = text[:mid].rstrip()
        cand = f"{prefix}{suffix}" if prefix else suffix
        if chatmemory.estimate_tokens(cand) <= max_tokens:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _fallback_slice_tokens(text: str) -> str:
    """Return ``text`` truncated to ``~150`` tokens when micro-markup is absent."""
    if not text:
        return ""
    return _truncate_text_to_token_cap(text, FALLBACK_SLICE_MAX_TOKENS, suffix="…")


def _read_turn_timestamps(chat_folder: Path) -> tuple[dict[int, str], dict[int, str]]:
    """Read ``start`` and ``end`` ISO timestamps per turn from ``turns.jsonl`` (P10-pure)."""
    starts: dict[int, str] = {}
    ends: dict[int, str] = {}
    turns_file = chat_folder / "turns.jsonl"
    if not turns_file.is_file():
        return starts, ends
    try:
        with turns_file.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("ping"):
                    continue
                tn = rec.get("turn")
                if isinstance(tn, bool) or not isinstance(tn, int) or tn < 1:
                    continue
                st_val = str(rec.get("start") or "").strip()
                en_val = str(rec.get("end") or "").strip()
                if st_val:
                    starts.setdefault(tn, st_val)
                if en_val:
                    ends[tn] = en_val
    except OSError:
        return starts, ends
    return starts, ends


def _resolve_turn_time(turn_num: int, chat_md_at: str, starts: Mapping[int, str], ends: Mapping[int, str]) -> tuple[str, int]:
    """Resolve ``(at_iso, turn_ts_ns)`` using ``turns.jsonl start -> end -> chat.md at`` (§6.3 item 3)."""
    for candidate in (starts.get(turn_num, ""), ends.get(turn_num, ""), chat_md_at):
        c = str(candidate or "").strip()
        if not c:
            continue
        ns = memory_scoring._iso_to_ns(c)
        if ns > 0:
            return c, ns
    fallback_iso = str(starts.get(turn_num) or ends.get(turn_num) or chat_md_at or "").strip()
    return fallback_iso, 0


# ---------------------------------------------------------------------------
# Project / target access helpers (strictly via memory_lineage)
# ---------------------------------------------------------------------------


def _validate_agent_id_or_422(raw: Any, *, field_name: str) -> str:
    if not isinstance(raw, str):
        raise MemoryContextRefused(f"{field_name} must be a non-empty string", status_code=HTTP_BAD_REQUEST_CODE)
    aid = raw.strip()
    if not aid or not _AGENT_ID_RE.fullmatch(aid) or ".." in aid:
        raise MemoryContextRefused(f"invalid {field_name}: {raw!r}", status_code=HTTP_BAD_REQUEST_CODE)
    return aid


OFF_REASON = "память чата выключена"
MISSING_REASON = "чат не найден или вне доступных проектов"


class _AccessChecker:
    """P10-pure project isolation helper backed strictly by ``memory_lineage.allowed_projects_for_chat``."""

    def __init__(self, data_root: Path, caller_chat: str, project: str, snapshot: memory_index.MemorySnapshot) -> None:
        self.snapshot = snapshot
        self._checked = False
        self._project_graph: tuple[dict[str, dict[str, Any]], list[dict[str, Any]]] | None = None
        self._bindings: dict[str, list[str]] | None = None
        self.data_root = data_root
        self.project = project
        if caller_chat:
            self.caller_projects = set(
                snapshot.lineage.allowed(caller_chat, project),
            )
            self.caller_projects.add(project)
        else:
            self.caller_projects = {project}
        self.excluded: dict[str, str] = {}
        self._chat_cache: dict[str, tuple[str, Path] | None] = {}

    def locate_accessible_chat(self, chat_id: str) -> tuple[str, Path] | None:
        if chat_id in self._chat_cache:
            return self._chat_cache[chat_id]
        found = self.snapshot.locations.get(chat_id) if _AGENT_ID_RE.fullmatch(chat_id) and ".." not in chat_id else None
        if found is None:
            self._chat_cache[chat_id] = None
            return None
        eff_proj, folder = found
        chat_projs = self.snapshot.lineage.allowed(chat_id)
        if not chat_projs and eff_proj:
            chat_projs = {eff_proj}
        if not (chat_projs & self.caller_projects):
            self._chat_cache[chat_id] = None
            return None
        self._chat_cache[chat_id] = (eff_proj, folder)
        return (eff_proj, folder)

    def enabled(self, cid: str, project: str) -> bool:
        mode = self.snapshot.mode(cid, project)
        if mode not in ("on", "off"):
            raise chatmarkup_core.MemoryStorageError(f"memory not transferred: chat memory state is unknown for {cid}")
        return mode == "on"

    def source(self, cid: str) -> tuple[str, Path] | None:
        loc = self.locate_accessible_chat(cid)
        if loc and not self.enabled(cid, loc[0]):
            self.excluded[cid] = OFF_REASON
            return None
        return loc

    def allow_ancestor(self, cid: str, folder: Path | None) -> bool:
        if folder is None or not self.locate_accessible_chat(cid):
            self.excluded[cid] = MISSING_REASON
            return False
        return self.source(cid) is not None

    def bound_chats(self, tasks: set[str]) -> list[str]:
        # Validate damaged active stores even when their index links were lost.
        if not self._checked or (tasks and self._bindings is None):
            checked: set[str] = set()
            bindings: dict[str, list[str]] = {}
            for (origin, aid), chat in self.snapshot.chats.items():
                loc = self.locate_accessible_chat(aid)
                if not loc:
                    continue
                if self.enabled(aid, loc[0]) and self.project in (origin, loc[0]):
                    checked.add(aid)
                if tasks:
                    meta = chatmarkup_core.read_json_strict(chat.folder / "meta.json")
                    for task in _meta_tasks(meta):
                        bindings.setdefault(task, []).append(aid)
            self.snapshot.raise_if_corrupt(chat_ids=sorted(checked))
            self._checked = True
            if tasks:
                self._bindings = bindings
        if not self._bindings:
            return []
        return sorted({aid for task in tasks for aid in self._bindings.get(task, ())})

    def fragment_graph(
        self, target_kind: str, target_id: str, cutoffs: dict[str, int],
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        # Task and core scopes share visibility. Chat scopes have distinct
        # frozen ancestor cutoffs and blocked paths, so never reuse their graph.
        if target_kind != "chat" and self._project_graph is not None:
            return self._project_graph
        fragments: dict[str, dict[str, Any]] = {}
        for cid, fr_list in self.snapshot.by_chat.items():
            if cid in self.excluded:
                continue
            location = self.locate_accessible_chat(cid)
            if not location or not self.enabled(cid, location[0]):
                continue
            for fr in fr_list:
                if target_kind == "chat" and cid in cutoffs and cid != target_id:
                    if not fr.turns or fr.max_turn > cutoffs[cid]:
                        continue
                fragments[fr.qualified_id] = fr.to_dict()

        edges = []
        for edge_list in self.snapshot.invalidated_by.values():
            for ed in edge_list:
                fc = str(ed.get("from_chat") or "").strip()
                ff = str(ed.get("from_frag") or ed.get("from_fragment") or "").strip()
                if f"{fc}/{ff}" in fragments:
                    edges.append(ed)
        if target_kind != "chat":
            self._project_graph = fragments, edges
        return fragments, edges

    def check_focus(self, focus: Mapping[str, Any] | None) -> None:
        if not focus or focus.get("mode") != "range":
            return
        refs = [focus.get("topic"), *(focus.get("fragments") or [])]
        chats = [focus.get("chat"), *(r.split("/", 1)[0] for r in refs if isinstance(r, str) and "/" in r)]
        for cid in chats:
            if isinstance(cid, str) and self.locate_accessible_chat(cid) and not self.source(cid):
                raise MemoryContextRefused(
                    f"memory not transferred: chat memory is off for focus chat {cid}", status_code=409,
                )


def _lookup_task_passport(store: ViewStore, project: str, base_task_id: str) -> tuple[str, str]:
    """Read ``(title, summary)`` for an existing task in ``project`` without mutating disk."""
    title = ""
    summary = ""
    try:
        rows = store.query(
            "SELECT id, title, text FROM tasks_mutual WHERE project = ? AND id = ?",
            (project, base_task_id),
        )
    except Exception:  # noqa: BLE001
        rows = []
    for row in rows:
        title = str(row.get("title") or "").strip() or title
        summary = str(row.get("text") or "").strip() or summary

    for csv_path in (
        store.data_root / "tasks.csv",
        store.data_root / "projects" / project / "tasks.csv",
    ):
        if csv_path.is_file():
            for row in csvio.read_rows(csv_path):
                if str(row.get("project") or "").strip() != project:
                    continue
                if memory_scoring.normalize_task_id(str(row.get("id") or "")) != base_task_id:
                    continue
                t_val = str(row.get("title") or "").strip()
                s_val = str(row.get("text") or row.get("summary") or "").strip()
                if t_val:
                    title = t_val
                if s_val:
                    summary = s_val
    return _single_line(title) or base_task_id, _single_line(summary)


# ---------------------------------------------------------------------------
# Chat disk loader (turns, markup, verified #m, topics, skipped_turns)
# ---------------------------------------------------------------------------


_LOADED_CHAT_CACHE_LOCK = threading.Lock()
_LOADED_CHAT_CACHE: OrderedDict[tuple[Any, ...], tuple[Any, ...]] = OrderedDict()


def _chat_disk_cache_key(
    data_root: Path,
    chat_id: str,
    project: str,
    folder: Path,
    cutoff_turn: int | None,
) -> tuple[Any, ...]:
    mem_dir = folder / chatmarkup_core.MEMORY_DIRNAME
    ledger_db = msgledger.ledger_path(data_root)
    sigs = tuple(
        memory_index._file_sig(p)
        for p in (
            folder / "chat.md",
            folder / "meta.json",
            folder / "turns.jsonl",
            folder / chatmarkup_core.spquotes.QUOTE_SPANS_FILE,
            mem_dir / chatmarkup_core.MARKUP_FILENAME,
            mem_dir / chatmarkup_core.PENDING_WRITE_FILENAME,
            mem_dir / chatmarkup_core.TOPICS_FILENAME,
            mem_dir / chatmarkup_core.FRAGMENTS_FILENAME,
            mem_dir / memory_lineage.LINEAGE_FILENAME,
            mem_dir / "turn_incoming.json",
            ledger_db,
            Path(f"{ledger_db}-wal"),
        )
    )
    return (str(data_root.resolve()), chat_id, project, str(folder), cutoff_turn, sigs)


def _load_chat_on_disk(
    data_root: Path,
    chat_id: str,
    project: str,
    folder: Path,
    *,
    cutoff_turn: int | None,
    indexed_fragments: list[memory_index.IndexedFragment],
) -> _LoadedChat:
    cache_key = _chat_disk_cache_key(data_root, chat_id, project, folder, cutoff_turn)
    with _LOADED_CHAT_CACHE_LOCK:
        hit = _LOADED_CHAT_CACHE.get(cache_key)
        if hit is not None:
            _LOADED_CHAT_CACHE.move_to_end(cache_key)
            c_meta, c_topic_ids, c_skipped, c_turns_by_num, c_ordered, c_allowed_msgs = hit
            return _LoadedChat(
                chat_id=chat_id,
                project=project,
                folder=folder,
                cutoff_turn=cutoff_turn,
                meta=dict(c_meta),
                topic_ids=set(c_topic_ids),
                skipped_turns=set(c_skipped),
                turns_by_num=c_turns_by_num,
                ordered_turns=list(c_ordered),
                allowed_msg_rows=c_allowed_msgs,
                all_fragments=list(indexed_fragments),
            )

    mem_dir = folder / chatmarkup_core.MEMORY_DIRNAME
    meta = chatmarkup_core.read_json_strict(folder / "meta.json")

    raw_turns_all = chatmarkup_core.parse_chat_turns(folder / "chat.md")
    raw_turns = [
        t for t in raw_turns_all
        if cutoff_turn is None or int(t["turn"]) <= cutoff_turn
    ]

    def _validate_markup_rec(rec_obj: Any, where: str, *, require_msg_id: bool = False) -> None:
        if not isinstance(rec_obj, Mapping):
            raise chatmarkup_core.MemoryStorageError(f"{where} must be an object")
        if require_msg_id:
            mid_v = rec_obj.get("msg_id")
            if mid_v is not None and not isinstance(mid_v, str):
                raise chatmarkup_core.MemoryStorageError(f"{where}.msg_id must be a string")
        if "reviewed_empty" in rec_obj and rec_obj["reviewed_empty"] is not None and not isinstance(rec_obj["reviewed_empty"], bool):
            raise chatmarkup_core.MemoryStorageError(f"{where}.reviewed_empty must be a boolean")
        for r_key in ("ranges",):
            if r_key in rec_obj and rec_obj[r_key] is not None:
                rl = rec_obj[r_key]
                if not isinstance(rl, list) or any(
                    not isinstance(pair, list)
                    or len(pair) != 2
                    or any(isinstance(v, bool) or not isinstance(v, int) for v in pair)
                    or pair[0] < 0
                    or pair[0] > pair[1]
                    for pair in rl
                ):
                    raise chatmarkup_core.MemoryStorageError(
                        f"{where}.ranges must be a list of [start, end] integer pairs with 0 <= start <= end"
                    )
        if "entries" in rec_obj and rec_obj["entries"] is not None:
            ents = rec_obj["entries"]
            if not isinstance(ents, list):
                raise chatmarkup_core.MemoryStorageError(f"{where}.entries must be a list")
            for e_i, ent in enumerate(ents):
                ew = f"{where}.entries[{e_i}]"
                if not isinstance(ent, Mapping):
                    raise chatmarkup_core.MemoryStorageError(f"{ew} must be an object")
                if "weight" in ent and ent["weight"] is not None and (isinstance(ent["weight"], bool) or not isinstance(ent["weight"], int)):
                    raise chatmarkup_core.MemoryStorageError(f"{ew}.weight must be an integer")
                if "link" in ent and ent["link"] is not None and not isinstance(ent["link"], str):
                    raise chatmarkup_core.MemoryStorageError(f"{ew}.link must be a string")
                if "ranges" in ent and ent["ranges"] is not None:
                    erl = ent["ranges"]
                    if not isinstance(erl, list) or any(
                        not isinstance(pair, list)
                        or len(pair) != 2
                        or any(isinstance(v, bool) or not isinstance(v, int) for v in pair)
                        or pair[0] < 0
                        or pair[0] > pair[1]
                        for pair in erl
                    ):
                        raise chatmarkup_core.MemoryStorageError(
                            f"{ew}.ranges must be a list of [start, end] integer pairs with 0 <= start <= end"
                        )

    markup_path = mem_dir / chatmarkup_core.MARKUP_FILENAME
    markup_doc = chatmarkup_core.read_json_strict(markup_path)
    raw_bt = markup_doc.get("by_turn")
    if raw_bt is not None:
        if not isinstance(raw_bt, dict):
            raise chatmarkup_core.MemoryStorageError(f"{markup_path}: by_turn must be an object")
        for tk_key, t_entry in raw_bt.items():
            if not isinstance(t_entry, Mapping):
                raise chatmarkup_core.MemoryStorageError(f"{markup_path}: by_turn[{tk_key!r}] must be an object")
            for side_k in ("u", "a"):
                if side_k in t_entry and t_entry[side_k] is not None:
                    _validate_markup_rec(t_entry[side_k], f"{markup_path}: by_turn[{tk_key!r}].{side_k}")
            if "m" in t_entry and t_entry["m"] is not None:
                m_list = t_entry["m"]
                if not isinstance(m_list, list):
                    raise chatmarkup_core.MemoryStorageError(f"{markup_path}: by_turn[{tk_key!r}].m must be a list of objects")
                for m_i, mr in enumerate(m_list):
                    _validate_markup_rec(mr, f"{markup_path}: by_turn[{tk_key!r}].m[{m_i}]", require_msg_id=True)
    stored_by_turn: dict[str, Any] = dict(raw_bt) if isinstance(raw_bt, dict) else {}
    v_by_turn_list, v_by_turn_map, allowed_msg_rows = chatmemory._verified_turn_messages(
        data_root,
        folder,
        chat_id,
        raw_turns,
        stored_by_turn,
        strict=True,
    )

    has_pair_files = any(
        (mem_dir / fn).exists()
        for fn in (
            chatmarkup_core.PENDING_WRITE_FILENAME,
            chatmarkup_core.TOPICS_FILENAME,
            chatmarkup_core.FRAGMENTS_FILENAME,
        )
    )
    topics_doc, frags_doc = (
        memory_index._read_chat_memory_pair_strict_pure(mem_dir)
        if has_pair_files
        else ({}, {})
    )
    topic_ids = {
        str(tp.get("id") or "").strip()
        for tp in (topics_doc.get("items") or [])
        if isinstance(tp, Mapping) and str(tp.get("id") or "").strip()
    }
    skipped_turns = {
        int(x)
        for x in (frags_doc.get("skipped_turns") or [])
        if isinstance(x, int) and not isinstance(x, bool) and (cutoff_turn is None or int(x) <= cutoff_turn)
    }

    quote_spans_map = chatmarkup_core.spquotes.read_quote_detections(folder)
    starts_map, ends_map = _read_turn_timestamps(folder)

    turns_by_num: dict[int, _TurnSlot] = {}
    ordered_turns: list[int] = []

    for t in raw_turns:
        tnum = int(t["turn"])
        ordered_turns.append(tnum)
        u_raw = str(t.get("user") or "").replace("\r\n", "\n").replace("\r", "\n")
        a_raw = str(t.get("agent") or "").replace("\r\n", "\n").replace("\r", "\n")
        v_list = v_by_turn_list.get(tnum, [])
        v_map = v_by_turn_map.get(tnum, {})

        parsed_inline = chatmarkup_core.strip_and_parse_agent_reply(a_raw, u_raw, v_list)
        a_clean = str(parsed_inline["clean_agent_text"] or "")
        t_spans = list(chatmarkup_core.spquotes.memory_spans_for_text(None, tnum, u_raw, cache=quote_spans_map))

        raw_tmark = stored_by_turn.get(str(tnum))
        u_rec: dict[str, Any] | None = None
        a_rec: dict[str, Any] | None = None
        m_rec_by_id: dict[str, dict[str, Any]] = {}

        if isinstance(raw_tmark, Mapping):
            if isinstance(raw_tmark.get("u"), Mapping):
                u_rec = dict(raw_tmark["u"])
            if isinstance(raw_tmark.get("a"), Mapping):
                a_rec = dict(raw_tmark["a"])
            if isinstance(raw_tmark.get("m"), list):
                for mr in raw_tmark["m"]:
                    if isinstance(mr, Mapping):
                        mid = str(mr.get("msg_id") or "").strip()
                        if mid and mid in v_map:
                            m_rec_by_id[mid] = dict(mr)
        else:
            if isinstance(parsed_inline.get("u"), Mapping):
                u_rec = dict(parsed_inline["u"])
            if isinstance(parsed_inline.get("a"), Mapping):
                a_rec = dict(parsed_inline["a"])
            for mr in parsed_inline.get("m") or ():
                if isinstance(mr, Mapping):
                    mid = str(mr.get("msg_id") or "").strip()
                    if mid and mid in v_map:
                        m_rec_by_id[mid] = dict(mr)

        m_items: list[tuple[str, dict[str, str], dict[str, Any] | None]] = []
        seen_mids: set[str] = set()
        # Preserve markup order first, then any additional verified incoming messages on this turn.
        for mid, mrec in m_rec_by_id.items():
            mrow = v_map.get(mid)
            if mrow is not None:
                m_items.append((mid, mrow, mrec))
                seen_mids.add(mid)
        for mrow in v_list:
            mid = str(mrow.get("id") or "").strip()
            if mid and mid not in seen_mids:
                m_items.append((mid, mrow, None))
                seen_mids.add(mid)

        at_iso, ts_ns = _resolve_turn_time(tnum, str(t.get("at") or ""), starts_map, ends_map)
        turns_by_num[tnum] = _TurnSlot(
            turn=tnum,
            at_iso=at_iso,
            turn_ts_ns=ts_ns,
            user_clean=u_raw,
            agent_clean=a_clean,
            quote_spans=t_spans,
            u_rec=u_rec,
            a_rec=a_rec,
            m_items=m_items,
        )

    with _LOADED_CHAT_CACHE_LOCK:
        _LOADED_CHAT_CACHE[cache_key] = (
            dict(meta),
            frozenset(topic_ids),
            frozenset(skipped_turns),
            turns_by_num,
            tuple(ordered_turns),
            allowed_msg_rows,
        )
        _LOADED_CHAT_CACHE.move_to_end(cache_key)
        while len(_LOADED_CHAT_CACHE) > MAX_LOADED_CHAT_CACHE_ENTRIES:
            _LOADED_CHAT_CACHE.popitem(last=False)

    return _LoadedChat(
        chat_id=chat_id,
        project=project,
        folder=folder,
        meta=meta,
        cutoff_turn=cutoff_turn,
        turns_by_num=turns_by_num,
        ordered_turns=ordered_turns,
        skipped_turns=skipped_turns,
        topic_ids=topic_ids,
        all_fragments=list(indexed_fragments),
        allowed_msg_rows=allowed_msg_rows,
    )


# ---------------------------------------------------------------------------
# Step 1: Header & unfragmented hot tail (§6.2)
# ---------------------------------------------------------------------------


def _build_header_text(
    *,
    target_info: Mapping[str, str],
    header_cap: int,
    exp_badge: str,
) -> tuple[str, int]:
    kind = target_info["kind"]
    ident = target_info["id"]
    topic = target_info["topic"]
    title = target_info["title"]
    summary = target_info["summary"]

    badge_line = _single_line(exp_badge)
    expand_rule = 'Догрузка: chat_memory(chat="<chat_id>", expand=["<turn>/u", "<turn>/a", "fr_XX/work"]) (chat не нужен для своего чата).'

    head_prefix = f"[SP Memory · {kind}: {ident}" + (f" · topic: {topic}" if topic else "") + "]"
    if title and title != ident:
        head_prefix = f"{head_prefix} {title}"

    fixed_lines = [expand_rule]
    if badge_line:
        fixed_lines.append(badge_line)
    fixed_tail = "\n".join(fixed_lines)

    if summary:
        full_candidate = f"{head_prefix} — {summary}\n{fixed_tail}"
    else:
        full_candidate = f"{head_prefix}\n{fixed_tail}"

    if chatmemory.estimate_tokens(full_candidate) <= header_cap:
        return full_candidate, chatmemory.estimate_tokens(full_candidate)

    # Fit passport line within remaining budget above fixed_tail.
    tail_tok = chatmemory.estimate_tokens(fixed_tail)
    passport_budget = max(1, header_cap - tail_tok - 1)
    raw_passport = f"{head_prefix} — {summary}" if summary else head_prefix
    trimmed_passport = _truncate_text_to_token_cap(raw_passport, passport_budget, suffix="…")
    assembled = f"{trimmed_passport}\n{fixed_tail}"
    if chatmemory.estimate_tokens(assembled) > header_cap:
        assembled = _truncate_text_to_token_cap(assembled, header_cap, suffix="…")
    return assembled, chatmemory.estimate_tokens(assembled)


def _format_tail_turn_body(chat_id: str, slot: _TurnSlot, *, unconfirmed_banner: bool) -> tuple[str, list[str]]:
    parts: list[str] = []
    addrs: list[str] = []
    if unconfirmed_banner:
        parts.append(f"[нефрагментированный хвост {chat_id}, принадлежность не подтверждена chat_mark]")
    header_stamp = f" · {slot.at_iso}" if slot.at_iso else ""
    parts.append(f"--- {chat_id} #{slot.turn}{header_stamp} ---")
    if slot.user_clean:
        parts.append(f"U: {slot.user_clean}")
        addrs.append(f"{slot.turn}/u")
    for mid, mrow, _mrec in slot.m_items:
        mtxt = str(mrow.get("text") or "").strip()
        if mtxt:
            sender = str(mrow.get("from_agent") or "agent")
            parts.append(f"M({sender} · {mid}): {mtxt}")
            addrs.append(f"{slot.turn}/m:{mid}")
    if slot.agent_clean:
        parts.append(f"A: {slot.agent_clean}")
        addrs.append(f"{slot.turn}/a")
    if not addrs:
        addrs = [f"{slot.turn}/u", f"{slot.turn}/a"]
    elif slot.user_clean and slot.agent_clean and not slot.m_items:
        addrs = [f"{slot.turn}/u", f"{slot.turn}/a"]
    return "\n".join(parts), addrs


def _truncate_tail_turn(
    body_text: str,
    *,
    cap_tokens: int,
    expand_call: str,
    preserve_top_banner: str = "",
) -> str:
    notice = f"[ход усечён, {expand_call}]"
    if preserve_top_banner and body_text.startswith(preserve_top_banner):
        rest = body_text[len(preserve_top_banner) :].lstrip("\n")
        fixed = f"{preserve_top_banner}\n\n{notice}"
        fixed_tok = chatmemory.estimate_tokens(fixed)
        avail = max(1, cap_tokens - fixed_tok)
        trimmed_rest = _truncate_text_to_token_cap(rest, avail, suffix="…")
        cand = f"{preserve_top_banner}\n{trimmed_rest}\n{notice}"
    else:
        notice_tok = chatmemory.estimate_tokens(notice)
        avail = max(1, cap_tokens - notice_tok - 1)
        trimmed_body = _truncate_text_to_token_cap(body_text, avail, suffix="…")
        cand = f"{trimmed_body}\n{notice}"

    if chatmemory.estimate_tokens(cand) <= cap_tokens:
        return cand
    # Tighten prefix binary search if BPE rounding pushed 1-2 tokens over cap_tokens.
    lo, hi = 0, len(body_text)
    best = _truncate_text_to_token_cap(notice, cap_tokens, suffix="")
    while lo <= hi:
        mid = (lo + hi) // 2
        pref = body_text[:mid].rstrip()
        trial = f"{pref}\n{notice}" if pref else notice
        if chatmemory.estimate_tokens(trial) <= cap_tokens:
            best = trial
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _meta_tasks(meta: Mapping[str, Any]) -> set[str]:
    values = [str(meta.get(k) or "").strip() for k in ("task_id", "task")]
    raw_list = meta.get("tasks")
    if isinstance(raw_list, list):
        values.extend(item for item in raw_list if isinstance(item, str))
    return {memory_scoring.normalize_task_id(item) for item in values if item}


def _build_tail_items(
    *,
    target_kind: str,
    target_id: str,
    topic_filter: str,
    caller_chat: str,
    tail_cap: int,
    loaded_chats: Mapping[str, _LoadedChat],
    ancestor_order: Sequence[str],
    slice_fragments_by_chat: Mapping[str, list[memory_index.IndexedFragment]],
    target_task_set: set[str],
) -> tuple[list[dict[str, Any]], int]:
    if tail_cap <= 0:
        return [], 0
    if target_kind == "chat" and topic_filter:
        return [], 0

    candidate_slots: list[tuple[_LoadedChat, _TurnSlot, bool]] = []

    if target_kind == "chat":
        chat_order = [target_id, *[a for a in ancestor_order if a != target_id]]
        for cid in chat_order:
            lchat = loaded_chats.get(cid)
            if lchat is None:
                continue
            covered_turns: set[int] = set(lchat.skipped_turns)
            for fr in slice_fragments_by_chat.get(cid, ()):
                covered_turns.update(fr.turns)
            for tn in reversed(lchat.ordered_turns):
                if tn in covered_turns:
                    continue
                slot = lchat.turns_by_num[tn]
                if not (slot.user_clean or slot.agent_clean or slot.m_items):
                    continue
                candidate_slots.append((lchat, slot, False))
    else:
        # task / core: collect attached active chats (strictly with memory state == "on") ordered from freshest unfragmented activity backwards.
        attached_chats: list[tuple[int, int, str, _LoadedChat, list[_TurnSlot]]] = []
        for cid, lchat in loaded_chats.items():
            meta_bound = bool(_meta_tasks(lchat.meta) & target_task_set)
            latest_chat_frag_in_target = False
            latest_frag_ns = 0
            if lchat.all_fragments:
                ordered_c_frags = memory_scoring.chronological_order(
                    [f.to_dict() for f in lchat.all_fragments],
                    default_chat=cid,
                )
                last_f = ordered_c_frags[-1]
                latest_frag_ns = memory_scoring.fragment_timestamp_ns(last_f)
                last_fid = str(last_f.get("id") or "")
                in_scope_ids = {f.fragment_id for f in slice_fragments_by_chat.get(cid, ())}
                latest_chat_frag_in_target = last_fid in in_scope_ids
            if not (meta_bound or latest_chat_frag_in_target):
                continue

            covered_all: set[int] = set(lchat.skipped_turns)
            for fr in lchat.all_fragments:
                covered_all.update(fr.turns)
            unfrag_slots: list[_TurnSlot] = []
            for tn in reversed(lchat.ordered_turns):
                if tn in covered_all:
                    continue
                slot = lchat.turns_by_num[tn]
                if slot.user_clean or slot.agent_clean or slot.m_items:
                    unfrag_slots.append(slot)
            if not unfrag_slots:
                continue
            freshest_turn_ns = max(s.turn_ts_ns for s in unfrag_slots)
            attached_chats.append((freshest_turn_ns, latest_frag_ns, cid, lchat, unfrag_slots))

        attached_chats.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        for _ft_ns, _lf_ns, _cid, lchat, unfrag_slots in attached_chats:
            for slot in unfrag_slots:
                candidate_slots.append((lchat, slot, True))

    tail_items: list[dict[str, Any]] = []
    used_tokens = 0

    for lchat, slot, unconfirmed in candidate_slots:
        body_text, exp_addrs = _format_tail_turn_body(
            lchat.chat_id,
            slot,
            unconfirmed_banner=unconfirmed,
        )
        exp_call = _format_expand_call(lchat.chat_id, caller_chat, exp_addrs)
        raw_tok = chatmemory.estimate_tokens(body_text)
        remaining = tail_cap - used_tokens

        if raw_tok <= remaining:
            tail_items.append({
                "chat_id": lchat.chat_id,
                "turn": slot.turn,
                "at_iso": slot.at_iso,
                "turn_ts_ns": slot.turn_ts_ns,
                "text": body_text,
                "tokens": raw_tok,
                "truncated": False,
                "unconfirmed_target_tail": unconfirmed,
                "expand_call": exp_call,
            })
            used_tokens += raw_tok
            if used_tokens >= tail_cap:
                break
            continue

        # Single turn exceeds tail_cap and nothing has been emitted yet: truncate to tail_cap (§6.2 item 3).
        if not tail_items and raw_tok > tail_cap:
            banner = (
                f"[нефрагментированный хвост {lchat.chat_id}, принадлежность не подтверждена chat_mark]"
                if unconfirmed
                else ""
            )
            trunc_text = _truncate_tail_turn(
                body_text,
                cap_tokens=tail_cap,
                expand_call=exp_call,
                preserve_top_banner=banner,
            )
            trunc_tok = chatmemory.estimate_tokens(trunc_text)
            tail_items.append({
                "chat_id": lchat.chat_id,
                "turn": slot.turn,
                "at_iso": slot.at_iso,
                "turn_ts_ns": slot.turn_ts_ns,
                "text": trunc_text,
                "tokens": trunc_tok,
                "truncated": True,
                "unconfirmed_target_tail": unconfirmed,
                "expand_call": exp_call,
            })
            used_tokens += trunc_tok
        # Stop contiguous hot tail so older overflow turns spill cleanly into Step 2 (for chat targets).
        break

    return tail_items, used_tokens


# ---------------------------------------------------------------------------
# Step 2 helpers: banners, highlight extraction, focus, arrows, neighbors
# ---------------------------------------------------------------------------


def _format_passive_reason_banner(info: Mapping[str, Any]) -> str:
    reason = str(info.get("reason") or "")
    chain = [str(c) for c in (info.get("chain") or ()) if str(c)]
    chain_str = " → ".join(chain) if chain else str(info.get("active_head") or info.get("from_key") or "")
    from_key = str(info.get("from_key") or "")
    from_chat = from_key.split("/", 1)[0] if "/" in from_key else from_key

    if reason in ("descendant_only", "descendant_only_empty_coverage"):
        return f"[в наследнике {from_chat} отменено → {chain_str}]"
    if reason.startswith("sibling_task:"):
        tk = reason.split(":", 1)[1]
        return f"[в соседней {tk} отменено → {chain_str}]"
    if reason.startswith("task:"):
        tk = reason.split(":", 1)[1]
        return f"[отменено в {tk} → {chain_str}]"
    if reason.startswith("core:") or reason.startswith("partial_core:"):
        cr = reason.split(":", 1)[1]
        return f"[отменено в {cr} → {chain_str}]"
    return f"[отменено → {chain_str}]"


def _build_status_banner_and_replacements(
    inv_status: memory_invalidation.InvalidationStatus,
    *,
    caller_chat: str,
    accessible_frags_by_key: Mapping[str, Mapping[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    inline_out: list[dict[str, Any]] = []
    for rep in inv_status.inline_replacements:
        if not rep.get("inline_eligible", True):
            continue
        active_head = str(rep.get("active_head") or "").strip()
        if not active_head or active_head not in accessible_frags_by_key:
            continue
        chain = [str(x) for x in (rep.get("chain") or [active_head]) if str(x)]
        head_frag = accessible_frags_by_key[active_head]
        head_log = str(head_frag.get("log") or rep.get("log") or "").strip()
        head_chat, head_fid = active_head.split("/", 1) if "/" in active_head else ("", active_head)
        exp_call = _format_expand_call(head_chat, caller_chat, [head_fid])
        inline_block = f"  ↳ замена {active_head}: «{head_log}»\n     [{exp_call}]"
        short_ptr = f"  ↳ замена {active_head}"
        inline_out.append({
            "active_head": active_head,
            "chain": chain,
            "log": head_log,
            "inline_block": inline_block,
            "inline_tokens": chatmemory.estimate_tokens(inline_block),
            "short_ptr": short_ptr,
            "short_tokens": chatmemory.estimate_tokens(short_ptr),
        })
        if len(inline_out) >= memory_invalidation.MAX_INLINE_REPLACEMENTS_COUNT:
            break

    if inv_status.suppressed:
        if inline_out:
            chains_txt = ", ".join(" → ".join(r["chain"]) for r in inline_out)
            banner = f"[отменено → {chains_txt}]"
        elif inv_status.completing_edge is not None:
            fc = str(inv_status.completing_edge.get("from_chat") or "").strip()
            ff = str(inv_status.completing_edge.get("from_frag") or inv_status.completing_edge.get("from_fragment") or "").strip()
            banner = f"[отменено → {fc}/{ff}]" if (fc and ff) else "[отменено]"
        else:
            banner = "[отменено]"
        return banner, inline_out

    if inv_status.passive_footnotes:
        notes: list[str] = []
        for pf in inv_status.passive_footnotes:
            ah = str(pf.get("active_head") or pf.get("from_key") or "").strip()
            if ah and ah not in accessible_frags_by_key:
                continue
            b = _format_passive_reason_banner(pf)
            if b and b not in notes:
                notes.append(b)
        return " ".join(notes), inline_out

    return "", inline_out


def _extract_message_hl_and_dirs(
    full_text: str,
    full_tokens: int,
    rec: Mapping[str, Any] | None,
) -> tuple[str, int, bool, list[str], bool]:
    """Extract ``(hl_text, hl_tokens, is_auto_full, arrow_dirs, has_weighted_ranges)``."""
    entries = [e for e in (rec.get("entries") or ()) if isinstance(e, Mapping)] if isinstance(rec, Mapping) else []
    all_ranges: list[list[int]] = []
    dir_set: set[str] = set()
    for ent in entries:
        w_raw = ent.get("weight")
        if isinstance(w_raw, bool) or not isinstance(w_raw, int) or w_raw < 1:
            continue
        link = str(ent.get("link") or "").strip()
        if link in ("<", ">"):
            dir_set.add(link)
        for rng in ent.get("ranges") or ():
            if isinstance(rng, list) and len(rng) == 2:
                all_ranges.append([int(rng[0]), int(rng[1])])

    arrow_dirs = [d for d in ("<", ">") if d in dir_set]
    merged = chatmarkup_core.union_ranges(all_ranges)
    slices = [full_text[s:e] for s, e in merged if 0 <= s < e <= len(full_text)]
    has_weighted_ranges = bool(slices)

    if slices:
        if ">" in dir_set and chatmemory._has_trailing_question(full_text):
            q_tail = chatmarkup_core.extract_question_tail(full_text, merged)
            if q_tail and q_tail not in slices:
                slices.append(q_tail)
        candidate_hl = "\n…\n".join(slices) if len(slices) > 1 else slices[0]
    else:
        candidate_hl = _fallback_slice_tokens(full_text)

    cand_tok = chatmemory.estimate_tokens(candidate_hl)
    if not full_text or cand_tok >= full_tokens or candidate_hl == full_text:
        return full_text, full_tokens, True, arrow_dirs, has_weighted_ranges
    return candidate_hl, cand_tok, False, arrow_dirs, has_weighted_ranges


def _extract_one_hop_context_body(
    target_text: str,
    target_side: str,
    direction: str,
    target_rec: Mapping[str, Any] | None,
) -> str:
    """Extract 1-hop paired context (own highlights + trailing question, NEVER target's arrows)."""
    all_ranges: list[list[int]] = []
    if isinstance(target_rec, Mapping):
        for ent in target_rec.get("entries") or ():
            if isinstance(ent, Mapping):
                w_raw = ent.get("weight")
                if not isinstance(w_raw, bool) and isinstance(w_raw, int) and w_raw >= 1:
                    for rng in ent.get("ranges") or ():
                        if isinstance(rng, list) and len(rng) == 2:
                            all_ranges.append([int(rng[0]), int(rng[1])])
    merged = chatmarkup_core.union_ranges(all_ranges)
    quotes = [target_text[s:e] for s, e in merged if 0 <= s < e <= len(target_text)]
    q_tail = ""
    if (direction == "<" and target_side == "a") or chatmemory._has_trailing_question(target_text):
        q_tail = chatmarkup_core.extract_question_tail(target_text, merged)
    parts = list(quotes)
    if q_tail and q_tail not in parts:
        parts.append(q_tail)
    if parts:
        return "\n…\n".join(parts) if len(parts) > 1 else parts[0]
    return _fallback_slice_tokens(target_text)


def _compute_focus_boosts(
    focus: Mapping[str, Any] | None,
    flat_msgs: Sequence[_RawMessageUnit],
    *,
    scope_fragments: Sequence[memory_index.IndexedFragment],
) -> tuple[dict[str, float], dict[tuple[str, int], float]]:
    """Compute ``(boost_by_addr_key, range_boost_by_chat_turn)`` for ``focus`` (§6.3 item 2)."""
    if not focus:
        return {}, {}
    if not isinstance(focus, Mapping):
        raise MemoryContextRefused("focus must be a JSON object", status_code=HTTP_BAD_REQUEST_CODE)

    raw_mode = focus.get("mode")
    if raw_mode is None and not set(focus):
        return {}, {}
    mode = str(raw_mode or "").strip()
    if mode not in ("last", "range"):
        raise MemoryContextRefused(f"unsupported focus.mode: {mode!r}", status_code=HTTP_BAD_REQUEST_CODE)

    raw_boost = focus.get("boost", DEFAULT_FOCUS_BOOST)
    if isinstance(raw_boost, bool) or not isinstance(raw_boost, (int, float)) or float(raw_boost) < 0.0:
        raise MemoryContextRefused("focus.boost must be a float >= 0.0", status_code=HTTP_BAD_REQUEST_CODE)
    boost_b = float(raw_boost)

    boost_by_addr: dict[str, float] = {}
    turn_boost_map: dict[tuple[str, int], float] = {}

    if mode == "last":
        raw_count = focus.get("count")
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 1:
            raise MemoryContextRefused("focus.count must be an integer >= 1", status_code=HTTP_BAD_REQUEST_CODE)
        count_r = int(raw_count)
        # Walk non-zero flat_msgs from newest (k=0) to oldest (k=R-1), strictly excluding Step-1 tail_items.
        for k_idx, unit in enumerate(reversed(flat_msgs)):
            if k_idx >= count_r:
                break
            b_val = boost_b * (1.0 - (k_idx / count_r)) if boost_b > 0.0 else 0.0
            boost_by_addr[unit.addr_key] = b_val
        return boost_by_addr, turn_boost_map

    # mode == "range"
    raw_shoulder = focus.get("shoulder", DEFAULT_FOCUS_SHOULDER_STEPS)
    if isinstance(raw_shoulder, bool) or not isinstance(raw_shoulder, int) or raw_shoulder < 0:
        raise MemoryContextRefused("focus.shoulder must be an integer >= 0", status_code=HTTP_BAD_REQUEST_CODE)
    shoulder_m = int(raw_shoulder)

    range_chat = str(focus.get("chat") or "").strip()
    if range_chat:
        _validate_agent_id_or_422(range_chat, field_name="focus.chat")

    matched_turns_by_chat: dict[str, set[int]] = {}
    has_selector = False

    if focus.get("turns") is not None:
        has_selector = True
        if not range_chat:
            raise MemoryContextRefused("focus range with turns requires explicit focus.chat", status_code=HTTP_BAD_REQUEST_CODE)
        raw_turns = focus["turns"]
        if (
            isinstance(raw_turns, list)
            and len(raw_turns) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in raw_turns)
        ):
            lo_t, hi_t = int(raw_turns[0]), int(raw_turns[1])
            if lo_t < 1 or hi_t < lo_t or (hi_t - lo_t) > MAX_TURN_SPAN_LIMIT:
                raise MemoryContextRefused("invalid turn interval in focus.turns", status_code=HTTP_BAD_REQUEST_CODE)
            t_set = set(range(lo_t, hi_t + 1))
        else:
            try:
                t_set = set(chatmemory.parse_turns_spec(raw_turns, field_name="focus.turns"))
            except chatmemory.ChatMemoryRefused as exc:
                raise MemoryContextRefused(str(exc), status_code=HTTP_BAD_REQUEST_CODE) from exc
        matched_turns_by_chat.setdefault(range_chat, set()).update(t_set)

    if focus.get("fragments") is not None:
        has_selector = True
        raw_frags = focus["fragments"]
        if not isinstance(raw_frags, list) or not raw_frags:
            raise MemoryContextRefused("focus.fragments must be a non-empty list", status_code=HTTP_BAD_REQUEST_CODE)
        wanted_quals: set[str] = set()
        for entry in raw_frags:
            if not isinstance(entry, str) or not entry.strip():
                raise MemoryContextRefused("focus.fragments entries must be strings", status_code=HTTP_BAD_REQUEST_CODE)
            s = entry.strip()
            if "/" in s:
                fc, ff = s.split("/", 1)
                _validate_agent_id_or_422(fc, field_name="focus.fragments chat")
                if not _FRAG_ID_RE.fullmatch(ff.strip()):
                    raise MemoryContextRefused(f"invalid fragment ID in focus.fragments: {s}", status_code=HTTP_BAD_REQUEST_CODE)
                wanted_quals.add(f"{fc.strip()}/{ff.strip()}")
            else:
                if not range_chat:
                    raise MemoryContextRefused(
                        "unqualified fragment ID in focus.fragments requires focus.chat",
                        status_code=HTTP_BAD_REQUEST_CODE,
                    )
                if not _FRAG_ID_RE.fullmatch(s):
                    raise MemoryContextRefused(f"invalid fragment ID in focus.fragments: {s}", status_code=HTTP_BAD_REQUEST_CODE)
                wanted_quals.add(f"{range_chat}/{s}")
        for fr in scope_fragments:
            if fr.qualified_id in wanted_quals:
                matched_turns_by_chat.setdefault(fr.chat_id, set()).update(fr.turns)

    if focus.get("topic") is not None:
        has_selector = True
        raw_tp = str(focus.get("topic") or "").strip()
        if not raw_tp:
            raise MemoryContextRefused("focus.topic cannot be empty", status_code=HTTP_BAD_REQUEST_CODE)
        if "/" in raw_tp:
            tc, tp_id = raw_tp.split("/", 1)
            _validate_agent_id_or_422(tc, field_name="focus.topic chat")
            tp_chat = tc.strip()
            tp_local = tp_id.strip()
        else:
            if not range_chat:
                raise MemoryContextRefused(
                    "unqualified focus.topic requires explicit focus.chat or '<chat>/tp_XX'",
                    status_code=HTTP_BAD_REQUEST_CODE,
                )
            tp_chat = range_chat
            tp_local = raw_tp
        if not _TOPIC_ID_RE.fullmatch(tp_local):
            raise MemoryContextRefused(f"invalid topic ID in focus.topic: {raw_tp}", status_code=HTTP_BAD_REQUEST_CODE)
        for fr in scope_fragments:
            if fr.chat_id == tp_chat and fr.topic_id == tp_local:
                matched_turns_by_chat.setdefault(fr.chat_id, set()).update(fr.turns)

    if not has_selector:
        raise MemoryContextRefused(
            "focus range requires at least one of turns, fragments, or topic",
            status_code=HTTP_BAD_REQUEST_CODE,
        )

    def _turn_range_boost(cid: str, turn_num: int) -> float:
        core_turns = matched_turns_by_chat.get(cid)
        if not core_turns or boost_b <= 0.0:
            return 0.0
        if turn_num in core_turns:
            return boost_b
        if shoulder_m <= 0:
            return 0.0
        dist = min(abs(turn_num - ct) for ct in core_turns)
        if dist > shoulder_m:
            return 0.0
        return boost_b * (1.0 - (dist / (shoulder_m + 1)))

    for unit in flat_msgs:
        b_val = _turn_range_boost(unit.chat_id, unit.turn)
        if b_val > 0.0:
            boost_by_addr[unit.addr_key] = b_val
            prev_tb = turn_boost_map.get((unit.chat_id, unit.turn), 0.0)
            if b_val > prev_tb:
                turn_boost_map[(unit.chat_id, unit.turn)] = b_val

    for fr in scope_fragments:
        for tn in fr.turns:
            b_val = _turn_range_boost(fr.chat_id, tn)
            if b_val > 0.0:
                prev_tb = turn_boost_map.get((fr.chat_id, tn), 0.0)
                if b_val > prev_tb:
                    turn_boost_map[(fr.chat_id, tn)] = b_val

    return boost_by_addr, turn_boost_map


# ---------------------------------------------------------------------------
# Public entry point: build_candidate_bundle
# ---------------------------------------------------------------------------


class CandidateContext:
    """Request-local index and per-project inputs shared by all reference packs."""

    def __init__(self, store: ViewStore, snapshot: memory_index.MemorySnapshot | None = None) -> None:
        self.store = store
        self.snapshot = snapshot or memory_index.read_snapshot(store.data_root)
        self._access: dict[tuple[str, str], _AccessChecker] = {}
        self._tasks: dict[str, tuple[set[str], dict[str, str]]] = {}
        self._cores: dict[str, tuple[set[str], dict[str, set[str]], dict[str, set[str]]]] = {}
        self._visible: dict[str, set[str]] = {}

    def tasks(self, project: str) -> tuple[set[str], dict[str, str]]:
        if project not in self._tasks:
            self._tasks[project] = memory_invalidation.load_project_tasks(self.store, project)
        return self._tasks[project]

    def cores(self, project: str) -> tuple[set[str], dict[str, set[str]], dict[str, set[str]]]:
        if project not in self._cores:
            self._cores[project] = memory_invalidation.load_visible_cores(self.store, project)
        return self._cores[project]

    def core_fragments(self, project: str, cid: str) -> list[memory_index.IndexedFragment]:
        if project not in self._visible:
            fold, _ = self.snapshot.lineage.membership()
            self._visible[project] = fold.listed_in(project)
        return self.snapshot.core_fragments(project, cid, self.cores(project)[2].get(cid, set()), self._visible[project])

    def access(self, caller: str, project: str) -> _AccessChecker:
        key = caller, project
        if key not in self._access:
            self._access[key] = _AccessChecker(self.store.data_root, caller, project, self.snapshot)
        access = self._access[key]
        access.excluded.clear()
        return access


def build_candidate_bundle(
    store: ViewStore,
    *,
    caller_chat: str,
    project: str,
    target: Mapping[str, Any],
    budget: int,
    context: CandidateContext | None = None,
    focus: Mapping[str, Any] | None = None,
    explore: float = 0.0,
    entry_mode: str = "fresh",
    exp_badge: str = "",
) -> dict[str, Any]:
    """Collect candidates without writing to disk.

    Pass the same context to score several cores in one request. Each call
    selects its own scope and cutoffs from that request's snapshot.
    """
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < MIN_BUDGET_TOKENS:
        raise MemoryContextRefused(
            f"budget must be an integer >= {MIN_BUDGET_TOKENS}",
            status_code=HTTP_BAD_REQUEST_CODE,
        )
    if isinstance(explore, bool) or not isinstance(explore, (int, float)) or not (0.0 <= float(explore) <= 1.0):
        raise MemoryContextRefused("explore must be a float between 0.0 and 1.0", status_code=HTTP_BAD_REQUEST_CODE)
    explore_val = float(explore)

    mode_clean = str(entry_mode or "fresh").strip()
    if mode_clean not in VALID_ENTRY_MODES:
        raise MemoryContextRefused(f"invalid entry_mode: {entry_mode!r}", status_code=HTTP_BAD_REQUEST_CODE)

    proj = str(project or "").strip()
    if not proj or not chatstore.is_code(proj):
        raise MemoryContextRefused(f"invalid project code: {project!r}", status_code=HTTP_BAD_REQUEST_CODE)

    caller = str(caller_chat or "").strip()
    if caller:
        caller = _validate_agent_id_or_422(caller, field_name="caller_chat")

    if not isinstance(target, Mapping):
        raise MemoryContextRefused("target must be an object", status_code=HTTP_BAD_REQUEST_CODE)
    target_kind = str(target.get("kind") or "").strip()
    if target_kind not in VALID_TARGET_KINDS:
        raise MemoryContextRefused(f"unsupported target.kind: {target_kind!r}", status_code=HTTP_BAD_REQUEST_CODE)

    data_root = store.data_root
    context = context or CandidateContext(store)
    if context.store is not store:
        raise ValueError("candidate context belongs to a different store")
    access = context.access(caller, proj)
    if caller and not access.enabled(caller, proj):
        raise MemoryContextRefused(f"memory not transferred: chat memory is off for {caller}", status_code=409)

    access.check_focus(focus)
    idx = context.snapshot
    access_epoch = idx.access_epoch
    existing_task_ids, task_statuses = context.tasks(proj)
    visible_core_ids, _task_to_cores, core_to_tasks = context.cores(proj)
    by_chat_all = idx.by_chat
    invalidated_by_all = idx.invalidated_by

    # ------------------------------------------------------------------
    # 1. Target validation & unified slice filter BEFORE all math (§6.1)
    # ------------------------------------------------------------------
    ancestor_cutoffs: dict[str, int] = {}
    ancestor_order: list[str] = []
    allowed_cutoffs: dict[str, int] = {}
    topic_filter_raw = ""
    topic_filter_pair: tuple[str, str] | None = None
    target_id = ""
    target_title = ""
    target_summary = ""
    target_task_set: set[str] = set()
    scope_key = ""

    # Per-chat slice fragments BEFORE topic filtering (used for chat-level unfragmented coverage)
    # and scope_fragments AFTER topic/task/core filtering.
    chat_slice_fragments: dict[str, list[memory_index.IndexedFragment]] = {}
    scope_fragments: list[memory_index.IndexedFragment] = []
    chats_to_load: dict[str, tuple[str, Path, int | None]] = {}

    linked: Sequence[memory_index.IndexedFragment] = ()
    if target_kind == "chat":
        raw_chat_id = target.get("chat") if target.get("chat") is not None else target.get("id")
        target_id = _validate_agent_id_or_422(raw_chat_id, field_name="target.chat")
        located = access.locate_accessible_chat(target_id)
        if located is None:
            raise MemoryContextRefused(f"chat not found: {target_id}", status_code=HTTP_NOT_FOUND_CODE)
        target_chat_proj, target_folder = located
        if not access.enabled(target_id, target_chat_proj):
            raise MemoryContextRefused(
                f"memory not transferred: chat memory is off for target chat {target_id}", status_code=409,
            )

        idx.raise_if_corrupt(chat_ids=[target_id])
        blocked_paths: dict[str, str] = {}
        try:
            cut_res = memory_lineage.resolve_effective_cutoffs(
                data_root,
                reader_chat=target_id,
                reader_project=target_chat_proj,
                allow_source=access.allow_ancestor,
                context=idx.lineage,
                blocked_paths=blocked_paths,
            )
        except memory_lineage.LineageRefused as exc:
            raise MemoryContextRefused(str(exc), status_code=exc.status_code) from exc

        ancestor_cutoffs = cut_res["ancestors"]
        for cid, blocker in blocked_paths.items():
            if access.excluded.get(blocker) == OFF_REASON:
                access.excluded.setdefault(
                    cid, f"путь идёт через чат {blocker} с выключенной памятью; унаследуй {cid} прямо, если он нужен",
                )
        ancestor_order = [
            str(a) for a in (cut_res.get("ancestor_order") or ())
            if str(a) in ancestor_cutoffs
        ]
        allowed_cutoffs = {target_id: UNBOUNDED_SELF_TURN_LIMIT, **ancestor_cutoffs}
        scope_key = f"chat:{target_id}"

        raw_topic = target.get("topic")
        if raw_topic is not None and str(raw_topic).strip():
            topic_filter_raw = str(raw_topic).strip()
            if "/" in topic_filter_raw:
                parts = topic_filter_raw.split("/")
                if len(parts) != 2:
                    raise MemoryContextRefused(
                        f"invalid target.topic: {topic_filter_raw!r}",
                        status_code=HTTP_BAD_REQUEST_CODE,
                    )
                tp_chat = _validate_agent_id_or_422(parts[0], field_name="target.topic chat")
                tp_local = parts[1].strip()
            else:
                tp_chat = target_id
                tp_local = topic_filter_raw
            if not _TOPIC_ID_RE.fullmatch(tp_local):
                raise MemoryContextRefused(
                    f"invalid topic ID in target.topic: {topic_filter_raw!r}",
                    status_code=HTTP_BAD_REQUEST_CODE,
                )
            if access.excluded.get(tp_chat) == OFF_REASON:
                raise MemoryContextRefused(
                    f"memory not transferred: chat memory is off for inherited chat {tp_chat}", status_code=409,
                )
            if tp_chat != target_id and tp_chat not in ancestor_cutoffs:
                raise MemoryContextRefused(
                    f"topic chat {tp_chat} is not in the inherited slice of {target_id}",
                    status_code=HTTP_BAD_REQUEST_CODE,
                )
            topic_filter_pair = (tp_chat, tp_local)

        # Register target_chat and all reachable ancestors for disk loading.
        chats_to_load[target_id] = (target_chat_proj, target_folder, None)
        chat_slice_fragments[target_id] = [
            fr for fr in by_chat_all.get(target_id, ()) if fr.turns
        ]
        for anc_id in ancestor_order:
            anc_loc = access.locate_accessible_chat(anc_id)
            if anc_loc is None:
                continue
            anc_proj, anc_folder = anc_loc
            cutoff_t = ancestor_cutoffs[anc_id]
            chats_to_load[anc_id] = (anc_proj, anc_folder, cutoff_t)
            # Strict §6.1 rule: mixed fragment with max(f.turns) > T is excluded ENTIRELY!
            chat_slice_fragments[anc_id] = [
                fr for fr in by_chat_all.get(anc_id, ())
                if fr.turns and fr.max_turn <= cutoff_t
            ]

        if topic_filter_pair is not None:
            tp_chat, tp_local = topic_filter_pair
            scope_fragments = [
                fr for fr in chat_slice_fragments.get(tp_chat, ())
                if fr.topic_id == tp_local
            ]
        else:
            for cid in (target_id, *ancestor_order):
                scope_fragments.extend(chat_slice_fragments.get(cid, ()))

        idx.raise_if_corrupt(chat_ids=[target_id, *ancestor_order])
        target_meta = chatmarkup_core.read_json_strict(target_folder / "meta.json")
        target_title = _single_line(
            target_meta.get("title") or target_meta.get("label") or target_meta.get("name") or target_id,
        )
        role_tool = " · ".join(
            x for x in (
                _single_line(target_meta.get("tool")),
                _single_line(target_meta.get("model")),
                _single_line(target_meta.get("role")),
            )
            if x
        )
        target_summary = role_tool

    elif target_kind == "task":
        if target.get("topic"):
            raise MemoryContextRefused("target.topic is only supported for target.kind == 'chat'", status_code=HTTP_BAD_REQUEST_CODE)
        raw_task = target.get("task") if target.get("task") is not None else target.get("id")
        if not isinstance(raw_task, str) or not _TASK_ID_RE.fullmatch(raw_task.strip()):
            raise MemoryContextRefused(f"invalid target.task: {raw_task!r}", status_code=HTTP_BAD_REQUEST_CODE)
        target_id = memory_scoring.normalize_task_id(raw_task.strip())
        if target_id not in existing_task_ids:
            raise MemoryContextRefused(f"task not found in project {proj}: {target_id}", status_code=HTTP_NOT_FOUND_CODE)

        scope_key = f"task:{target_id}"
        allowed_cutoffs = {}
        target_task_set = {target_id}
        target_title, target_summary = _lookup_task_passport(store, proj, target_id)

        linked = idx.by_task.get(target_id, ())

    else:
        # target_kind == "core"
        if target.get("topic"):
            raise MemoryContextRefused("target.topic is only supported for target.kind == 'chat'", status_code=HTTP_BAD_REQUEST_CODE)
        raw_core = target.get("core") if target.get("core") is not None else target.get("id")
        if not isinstance(raw_core, str) or not _CORE_ID_RE.fullmatch(raw_core.strip()):
            raise MemoryContextRefused(f"invalid target.core: {raw_core!r}", status_code=HTTP_BAD_REQUEST_CODE)
        target_id = raw_core.strip()
        core_row = corelib.core_of(store, target_id)
        if (
            core_row is None
            or str(core_row.get("project") or "").strip() != proj
            or str(core_row.get("status") or "").strip() != "view"
        ):
            raise MemoryContextRefused(
                f"visible core not found in project {proj}: {target_id}",
                status_code=HTTP_NOT_FOUND_CODE,
            )

        scope_key = f"core:{target_id}"
        allowed_cutoffs = {}
        target_task_set = set(core_to_tasks.get(target_id) or ())
        target_title = _single_line(core_row.get("name")) or target_id
        target_summary = _single_line(core_row.get("text"))

        linked = context.core_fragments(proj, target_id)

    if target_kind != "chat":
        for fr in linked:
            loc = access.source(fr.chat_id)
            if loc is None or not fr.turns:
                continue
            chats_to_load.setdefault(fr.chat_id, (*loc, None))
            chat_slice_fragments.setdefault(fr.chat_id, []).append(fr)
            scope_fragments.append(fr)

        for aid in access.bound_chats(target_task_set):
            if aid not in chats_to_load:
                loc = access.source(aid)
                if loc:
                    chats_to_load[aid] = (*loc, None)
        idx.raise_if_corrupt(chat_ids=sorted(chats_to_load))

    # Load all participating chats once (P10-pure).
    loaded_chats: dict[str, _LoadedChat] = {}
    for cid, (c_proj, c_folder, c_cutoff) in chats_to_load.items():
        loaded_chats[cid] = _load_chat_on_disk(
            data_root,
            cid,
            c_proj,
            c_folder,
            cutoff_turn=c_cutoff,
            indexed_fragments=by_chat_all.get(cid, []),
        )

    # Verify explicit target.topic exists in the target/ancestor chat's topics.json.
    if topic_filter_pair is not None:
        tp_chat, tp_local = topic_filter_pair
        lchat_tp = loaded_chats.get(tp_chat)
        if lchat_tp is None or tp_local not in lchat_tp.topic_ids:
            raise MemoryContextRefused(
                f"topic {topic_filter_raw} not found in chat {tp_chat}",
                status_code=HTTP_NOT_FOUND_CODE,
            )

    # ------------------------------------------------------------------
    # 2. Step 1: Caps, passport header, and unfragmented tail_items (§6.2)
    # ------------------------------------------------------------------
    header_cap = min(MAX_HEADER_CAP_TOKENS, int(budget * HEADER_BUDGET_RATIO))
    overhead_reserve = min(MAX_OVERHEAD_RESERVE_TOKENS, int(budget * OVERHEAD_BUDGET_RATIO))
    tail_cap = int(budget * TAIL_BUDGET_RATIO)
    bare_log_cap = int(budget * BARE_LOG_BUDGET_RATIO)

    target_out = {
        "kind": target_kind,
        "id": target_id,
        "topic": topic_filter_raw,
        "title": target_title or target_id,
        "summary": target_summary,
    }
    header_text, header_tokens = _build_header_text(
        target_info=target_out,
        header_cap=header_cap,
        exp_badge=exp_badge,
    )

    tail_items, tail_tokens = _build_tail_items(
        target_kind=target_kind,
        target_id=target_id,
        topic_filter=topic_filter_raw,
        caller_chat=caller,
        tail_cap=tail_cap,
        loaded_chats=loaded_chats,
        ancestor_order=ancestor_order,
        slice_fragments_by_chat=chat_slice_fragments if target_kind == "chat" else chat_slice_fragments,
        target_task_set=target_task_set,
    )
    tail_turn_keys: set[tuple[str, int]] = {(str(it["chat_id"]), int(it["turn"])) for it in tail_items}

    # ------------------------------------------------------------------
    # 3. Step 2: Slice invalidations, chronology, scoring, focus & links
    # ------------------------------------------------------------------
    # Build accessible fragment map & slice-filtered invalidation edges BEFORE math (§6.1).
    accessible_frags_by_key, allowed_edges = access.fragment_graph(target_kind, target_id, ancestor_cutoffs)

    line_chats: set[str] | None = ({target_id} | set(ancestor_cutoffs)) if target_kind == "chat" else None

    # Pass 1: discover suppressed keys in scope_key for exact A <- B <- C active-head chain resolution.
    prelim_suppressed: set[str] = set()
    for qid in invalidated_by_all:
        f_dict = accessible_frags_by_key.get(qid)
        if f_dict is None:
            continue
        fc = str(f_dict.get("chat_id") or "")
        st1 = memory_invalidation.evaluate_invalidation_status(
            target_frag=f_dict,
            target_chat=fc,
            scope_key=scope_key,
            all_edges=allowed_edges,
            visible_core_ids=visible_core_ids,
            core_to_tasks=core_to_tasks,
            line_chats=line_chats,
            allowed_cutoffs=ancestor_cutoffs if target_kind == "chat" else None,
            fragments_by_key=accessible_frags_by_key,
        )
        if st1.suppressed:
            prelim_suppressed.add(qid)

    # Pass 2: evaluate full InvalidationStatus for every fragment in scope_fragments (and chat slice).
    inv_status_by_qual: dict[str, memory_invalidation.InvalidationStatus] = {}
    eval_pool: dict[str, memory_index.IndexedFragment] = {f.qualified_id: f for f in scope_fragments}
    for fr_list in chat_slice_fragments.values():
        for fr in fr_list:
            eval_pool.setdefault(fr.qualified_id, fr)

    for qid, fr in eval_pool.items():
        inv_status_by_qual[qid] = memory_invalidation.evaluate_invalidation_status(
            target_frag=fr.to_dict(),
            target_chat=fr.chat_id,
            scope_key=scope_key,
            all_edges=allowed_edges,
            visible_core_ids=visible_core_ids,
            core_to_tasks=core_to_tasks,
            line_chats=line_chats,
            allowed_cutoffs=ancestor_cutoffs if target_kind == "chat" else None,
            fragments_by_key=accessible_frags_by_key,
            suppressed_in_scope=prelim_suppressed,
        )

    # Chronological ordering of scope_fragments & irreversible age d (§4.3).
    scope_by_qual: dict[str, memory_index.IndexedFragment] = {f.qualified_id: f for f in scope_fragments}
    ordered_scope_dicts = memory_scoring.chronological_order(
        [f.to_dict() for f in scope_fragments],
    )
    total_scope_frags = len(ordered_scope_dicts)
    ordered_scope_frags: list[memory_index.IndexedFragment] = []
    chrono_idx_by_qual: dict[str, int] = {}
    age_by_qual: dict[str, int] = {}
    closed_in_core_by_qual: dict[str, bool] = {}

    for c_idx, f_dict in enumerate(ordered_scope_dicts):
        qid = f"{f_dict['chat_id']}/{f_dict['id']}"
        fr = scope_by_qual[qid]
        ordered_scope_frags.append(fr)
        chrono_idx_by_qual[qid] = c_idx
        age_by_qual[qid] = (total_scope_frags - 1) - c_idx
        if target_kind == "core":
            closed_in_core_by_qual[qid] = memory_scoring.is_closed_in_core(
                fr.tasks,
                fr.cores,
                target_id,
                target_task_set,
                task_statuses,
            )
        else:
            closed_in_core_by_qual[qid] = False

    # Build per-chat MessageNodes and run 1-pass directed sliding window strictly per source chat (§4.2).
    marks_index = memory_scoring.index_marks_rows(memory_scoring.load_marks_rows(data_root))
    per_chat_nodes: dict[str, dict[tuple[str, int, str, str], memory_scoring.MessageNode]] = {}
    per_chat_weights: dict[str, dict[tuple[str, int, str, str], int]] = {}
    per_chat_slot_recs: dict[str, dict[tuple[str, int, str, str], tuple[str, dict[str, Any] | None]]] = {}
    per_chat_containing_frags: dict[str, dict[int, list[memory_index.IndexedFragment]]] = {}
    per_chat_active_frags: dict[str, dict[int, list[memory_index.IndexedFragment]]] = {}

    # For chat target, sliding window sees all <= T fragments of that chat; for task/core, scope fragments of that chat.
    frags_for_window_by_chat: dict[str, list[memory_index.IndexedFragment]] = {}
    for cid in loaded_chats:
        if target_kind == "chat":
            frags_for_window_by_chat[cid] = list(chat_slice_fragments.get(cid, ()))
        else:
            frags_for_window_by_chat[cid] = [f for f in scope_fragments if f.chat_id == cid]

    for cid, lchat in loaded_chats.items():
        containing_by_turn: dict[int, list[memory_index.IndexedFragment]] = {}
        active_by_turn: dict[int, list[memory_index.IndexedFragment]] = {}
        for fr in frags_for_window_by_chat.get(cid, ()):
            wo_zero = fr.weight_override is not None and fr.weight_override == 0
            st = inv_status_by_qual.get(fr.qualified_id)
            is_inv = (st.suppressed if st is not None else False) or wo_zero
            for tn in fr.turns:
                if lchat.cutoff_turn is not None and tn > lchat.cutoff_turn:
                    continue
                containing_by_turn.setdefault(tn, []).append(fr)
                if not is_inv:
                    active_by_turn.setdefault(tn, []).append(fr)

        per_chat_containing_frags[cid] = containing_by_turn
        per_chat_active_frags[cid] = active_by_turn

        nodes_list: list[memory_scoring.MessageNode] = []
        slot_recs: dict[tuple[str, int, str, str], tuple[str, dict[str, Any] | None]] = {}

        for tn in lchat.ordered_turns:
            slot = lchat.turns_by_num[tn]
            all_f = containing_by_turn.get(tn, [])
            act_f = active_by_turn.get(tn, [])
            all_inv = bool(all_f) and not bool(act_f)
            max_imp = max((f.importance for f in act_f), default=0)
            act_fids = tuple(f.fragment_id for f in act_f)
            act_topics = {f.topic_id for f in act_f if f.topic_id}
            topic_id = next(iter(act_topics)) if len(act_topics) == 1 else ""

            if slot.user_clean or slot.u_rec is not None:
                u_raw_tags = slot.memo.get("u_raw_tags")
                if u_raw_tags is None:
                    u_raw_tags = frozenset(
                        memory_scoring.extract_raw_text_tags(slot.user_clean, quote_spans=slot.quote_spans)
                    )
                    slot.memo["u_raw_tags"] = u_raw_tags
                u_tags, u_carry = memory_scoring.resolve_message_tags(
                    cid,
                    tn,
                    "u",
                    user_text=slot.user_clean,
                    quote_spans=slot.quote_spans,
                    marks_index=marks_index,
                    precomputed_raw_text_tags=u_raw_tags,
                )
                u_markup = slot.memo.get("u_markup")
                if u_markup is None:
                    u_markup = memory_scoring.parse_message_markup_state(slot.u_rec)
                    slot.memo["u_markup"] = u_markup
                u_node = memory_scoring.MessageNode(
                    chat_id=cid,
                    turn=tn,
                    side="u",
                    msg_id="",
                    topic_id=topic_id,
                    fragment_ids=act_fids,
                    max_imp=max_imp,
                    markup=u_markup,
                    tags=frozenset(u_tags),
                    has_carry=u_carry,
                    all_fragments_invalidated=all_inv,
                )
                nodes_list.append(u_node)
                slot_recs[u_node.key] = (slot.user_clean, slot.u_rec)

            for mid, mrow, mrec in slot.m_items:
                m_txt = str(mrow.get("text") or "")
                if not m_txt and mrec is None:
                    continue
                m_node = memory_scoring.MessageNode(
                    chat_id=cid,
                    turn=tn,
                    side="m",
                    msg_id=mid,
                    topic_id=topic_id,
                    fragment_ids=act_fids,
                    max_imp=max_imp,
                    markup=memory_scoring.parse_message_markup_state(mrec),
                    tags=frozenset(),
                    has_carry=False,
                    all_fragments_invalidated=all_inv,
                )
                nodes_list.append(m_node)
                slot_recs[m_node.key] = (m_txt, mrec)

            if slot.agent_clean or slot.a_rec is not None:
                a_tags, a_carry = memory_scoring.resolve_message_tags(
                    cid,
                    tn,
                    "a",
                    marks_index=marks_index,
                )
                a_markup = slot.memo.get("a_markup")
                if a_markup is None:
                    a_markup = memory_scoring.parse_message_markup_state(slot.a_rec)
                    slot.memo["a_markup"] = a_markup
                a_node = memory_scoring.MessageNode(
                    chat_id=cid,
                    turn=tn,
                    side="a",
                    msg_id="",
                    topic_id=topic_id,
                    fragment_ids=act_fids,
                    max_imp=max_imp,
                    markup=a_markup,
                    tags=frozenset(a_tags),
                    has_carry=a_carry,
                    all_fragments_invalidated=all_inv,
                )
                nodes_list.append(a_node)
                slot_recs[a_node.key] = (slot.agent_clean, slot.a_rec)

        eff_cut_map = {cid: lchat.cutoff_turn} if lchat.cutoff_turn is not None else None
        w_map = memory_scoring.apply_sliding_window(
            nodes_list,
            target_kind=target_kind,
            effective_up_to_turn=eff_cut_map,
        )
        per_chat_nodes[cid] = {n.key: n for n in nodes_list}
        per_chat_weights[cid] = w_map
        per_chat_slot_recs[cid] = slot_recs

    # Map scope turns per chat -> scope fragments (active vs suppressed).
    scope_frags_by_chat_turn: dict[tuple[str, int], list[memory_index.IndexedFragment]] = {}
    active_scope_frags_by_chat_turn: dict[tuple[str, int], list[memory_index.IndexedFragment]] = {}
    for fr in ordered_scope_frags:
        st = inv_status_by_qual[fr.qualified_id]
        wo_zero = fr.weight_override is not None and fr.weight_override == 0
        for tn in fr.turns:
            lchat = loaded_chats.get(fr.chat_id)
            if lchat is not None and lchat.cutoff_turn is not None and tn > lchat.cutoff_turn:
                continue
            scope_frags_by_chat_turn.setdefault((fr.chat_id, tn), []).append(fr)
            if not st.suppressed and not wo_zero:
                active_scope_frags_by_chat_turn.setdefault((fr.chat_id, tn), []).append(fr)

    # Collect flat_msgs (non-zero W >= 1, excluding Step-1 tail_items) across:
    # A) scope_fragments turns (including suppressed fragments' non-zero messages so fb_frag works under focus:last!)
    # B) uncovered unfragmented turns beyond tail_cap STRICTLY for target.kind == "chat" WITHOUT topic!
    allow_uncovered_step2 = (target_kind == "chat") and (topic_filter_pair is None)
    scope_frag_ts_list = [memory_scoring.fragment_timestamp_ns(f.to_dict()) for f in ordered_scope_frags]

    raw_units_by_addr: dict[str, _RawMessageUnit] = {}
    frag_msg_addrs: dict[str, list[str]] = {f.qualified_id: [] for f in ordered_scope_frags}

    for cid, lchat in loaded_chats.items():
        covered_in_chat_slice: set[int] = set(lchat.skipped_turns)
        for fr in chat_slice_fragments.get(cid, ()):
            covered_in_chat_slice.update(fr.turns)

        nodes_map = per_chat_nodes.get(cid, {})
        w_map = per_chat_weights.get(cid, {})
        recs_map = per_chat_slot_recs.get(cid, {})

        for tn in lchat.ordered_turns:
            slot = lchat.turns_by_num[tn]
            in_tail = (cid, tn) in tail_turn_keys
            all_scope_f = scope_frags_by_chat_turn.get((cid, tn), [])
            act_scope_f = active_scope_frags_by_chat_turn.get((cid, tn), [])

            is_scope_fragmented = bool(all_scope_f)
            is_uncovered_candidate = (
                allow_uncovered_step2
                and (not is_scope_fragmented)
                and (tn not in covered_in_chat_slice)
                and (not in_tail)
            )
            if not is_scope_fragmented and not is_uncovered_candidate:
                continue

            # Determine parent fragment ownership, topic_id, age d, closed_in_core, and suppressed_only.
            parent_qual: str | None = None
            parent_fid = ""
            unit_topic = ""
            unit_d = 0
            unit_closed_core = False
            suppressed_only = False
            fallback_frag_ts = 0

            if is_scope_fragmented:
                if act_scope_f:
                    # Pick the chronologically freshest active parent fragment (largest chrono_idx, smallest d).
                    best_parent = max(act_scope_f, key=lambda f: chrono_idx_by_qual[f.qualified_id])
                    parent_qual = best_parent.qualified_id
                    parent_fid = best_parent.fragment_id
                    unit_topic = best_parent.topic_id
                    unit_d = age_by_qual[parent_qual]
                    unit_closed_core = closed_in_core_by_qual[parent_qual]
                    fallback_frag_ts = memory_scoring.fragment_timestamp_ns(best_parent.to_dict())
                else:
                    suppressed_only = True
                    best_sup = max(all_scope_f, key=lambda f: chrono_idx_by_qual[f.qualified_id])
                    parent_qual = best_sup.qualified_id
                    parent_fid = best_sup.fragment_id
                    unit_topic = best_sup.topic_id
                    unit_d = age_by_qual[parent_qual]
                    fallback_frag_ts = memory_scoring.fragment_timestamp_ns(best_sup.to_dict())
            else:
                # Uncovered Step-2 reply: d = count of slice fragments with accepted_at_ns > turn_ts_ns.
                t_ns = slot.turn_ts_ns
                unit_d = sum(1 for f_ns in scope_frag_ts_list if f_ns > t_ns) if t_ns > 0 else total_scope_frags

            # Gather turn's candidate keys in strict dialogue order: u (0), m (1), a (2).
            turn_keys: list[tuple[str, int, str, str]] = []
            if (cid, tn, "u", "") in nodes_map:
                turn_keys.append((cid, tn, "u", ""))
            for mid, _mrow, _mrec in slot.m_items:
                if (cid, tn, "m", mid) in nodes_map:
                    turn_keys.append((cid, tn, "m", mid))
            if (cid, tn, "a", "") in nodes_map:
                turn_keys.append((cid, tn, "a", ""))

            for n_key in turn_keys:
                node = nodes_map[n_key]
                full_txt, rec_obj = recs_map[n_key]
                if not full_txt:
                    continue
                # Explicit noise W == 0 without tags is filtered BEFORE focus (§4.3 rule 1, §6.3 item 2).
                if node.markup.is_reviewed_empty and node.tag_count == 0:
                    continue
                w_val = int(w_map.get(n_key, 0))
                if w_val <= 0:
                    continue

                side = node.side
                mid = node.msg_id
                exp_addr = f"{tn}/m:{mid}" if side == "m" else f"{tn}/{side}"
                addr_key = f"{cid}/{exp_addr}"
                eff_ts_ns = slot.turn_ts_ns if slot.turn_ts_ns > 0 else fallback_frag_ts
                chrono_tup = (eff_ts_ns, cid, tn, SIDE_RANK_BY_KIND[side], mid)

                tok_key = ("tok", side, mid)
                cached_tok = slot.memo.get(tok_key)
                if cached_tok is None:
                    cached_tok = chatmemory.estimate_tokens(full_txt)
                    slot.memo[tok_key] = cached_tok

                unit = _RawMessageUnit(
                    addr_key=addr_key,
                    chat_id=cid,
                    turn=tn,
                    side=side,
                    msg_id=mid,
                    expand_addr=exp_addr,
                    parent_frag_qual_id=parent_qual,
                    parent_frag_fid=parent_fid,
                    topic_id=unit_topic,
                    turn_ts_ns=eff_ts_ns,
                    chrono_tuple=chrono_tup,
                    node=node,
                    rec=rec_obj,
                    full_text=full_txt,
                    full_tokens=cached_tok,
                    w=w_val,
                    d=unit_d,
                    closed_in_core=unit_closed_core,
                    suppressed_only=suppressed_only,
                )
                raw_units_by_addr[addr_key] = unit
                for sf in all_scope_f:
                    frag_msg_addrs[sf.qualified_id].append(addr_key)

    # Sort unified flat_msgs stream (excluding any turn already emitted in Step-1 tail_items for focus:last).
    all_units_sorted = sorted(raw_units_by_addr.values(), key=lambda u: u.chrono_tuple)
    flat_msgs_for_focus = [
        u for u in all_units_sorted
        if (u.chat_id, u.turn) not in tail_turn_keys
    ]
    boost_by_addr, range_turn_boosts = _compute_focus_boosts(
        focus,
        flat_msgs_for_focus,
        scope_fragments=ordered_scope_frags,
    )

    # Assemble bundle["fragments"] in chronological order.
    fragments_out: list[dict[str, Any]] = []
    for fr in ordered_scope_frags:
        qid = fr.qualified_id
        c_idx = chrono_idx_by_qual[qid]
        d_val = age_by_qual[qid]
        closed_core = closed_in_core_by_qual[qid]
        inv_st = inv_status_by_qual[qid]
        acc_ns = memory_scoring.fragment_timestamp_ns(fr.to_dict())

        # Compute live W_frag from per-chat sliding-window message weights on fr.turns.
        w_map_chat = per_chat_weights.get(fr.chat_id, {})
        msg_weights_in_frag = [
            w_val
            for (_c, tn, _s, _m), w_val in w_map_chat.items()
            if tn in fr.turns
        ]
        live_w_frag = memory_scoring.fragment_weight(fr.to_dict(), msg_weights_in_frag)

        fb_candidates = [boost_by_addr.get(ak, 0.0) for ak in frag_msg_addrs.get(qid, ())]
        for tn in fr.turns:
            tb = range_turn_boosts.get((fr.chat_id, tn), 0.0)
            if tb > 0.0:
                fb_candidates.append(tb)
        raw_fb_frag = max(fb_candidates, default=0.0)

        status_banner, inline_repls = _build_status_banner_and_replacements(
            inv_st,
            caller_chat=caller,
            accessible_frags_by_key=accessible_frags_by_key,
        )

        log_text = fr.log
        log_tokens = chatmemory.estimate_tokens(log_text)

        if inv_st.suppressed:
            wo_zero = fr.weight_override is not None and fr.weight_override == 0
            comp_edge = inv_st.completing_edge or {}
            anchor_snap = memory_invalidation.select_anchor_snapshot(
                comp_edge,
                scope_key,
                core_task_ids=target_task_set if target_kind == "core" else None,
            )
            w_at_inv = 0 if wo_zero else int(anchor_snap.get("w_frag") or 0)
            comp_fc = str(comp_edge.get("from_chat") or "").strip()
            comp_ff = str(comp_edge.get("from_frag") or comp_edge.get("from_fragment") or "").strip()
            comp_qual = f"{comp_fc}/{comp_ff}" if (comp_fc and comp_ff) else ""
            if comp_qual in chrono_idx_by_qual:
                d_inv = (total_scope_frags - 1) - chrono_idx_by_qual[comp_qual]
            else:
                t_inv_ns = inv_st.t_inv_ns
                d_inv = sum(1 for f_ns in scope_frag_ts_list if f_ns > t_inv_ns)

            if w_at_inv <= 0:
                w_frag_val = 0
                fb_frag = 0.0
                p_base = 0.0
                p_focused = 0.0
                admitted_log = False
            else:
                w_frag_val = w_at_inv
                fb_frag = raw_fb_frag
                admitted_log, p_inv_val = memory_invalidation.is_invalidated_admitted(
                    anchor_snap,
                    d_inv,
                    fb_frag=fb_frag,
                )
                p_base = p_inv_val
                p_focused = p_inv_val + fb_frag

            has_work = fr.work is not None
            p_work = 0.0
            p_work_focused = 0.0
            admitted_work = False
            work_desc_text = ""
            work_desc_tokens = 0
            work_full_text = ""
            work_full_tokens = 0
            work_expand_extra_tokens = 0
        else:
            w_frag_val = live_w_frag
            if w_frag_val <= 0:
                fb_frag = 0.0
                p_base = 0.0
                p_focused = 0.0
                admitted_log = False
            else:
                fb_frag = raw_fb_frag
                p_base = memory_scoring.decay_score(w_frag_val, d_val, closed_in_core=closed_core)
                p_focused = p_base + fb_frag
                admitted_log = memory_scoring.is_admitted(w_frag_val, p_base, fb_frag)

            work_obj = fr.work
            has_work = isinstance(work_obj, Mapping)
            if has_work and work_obj is not None:
                desc_s = str(work_obj.get("desc") or "").strip()
                where_l = [str(x).strip() for x in (work_obj.get("where") or ()) if str(x).strip()]
                find_l = [str(x).strip() for x in (work_obj.get("findings") or ()) if str(x).strip()]
                work_desc_text = desc_s
                work_desc_tokens = chatmemory.estimate_tokens(work_desc_text)
                full_lines = [f"[{chatmemory.DISCLAIMER_AGENT}]"]
                if desc_s:
                    full_lines.append(desc_s)
                if where_l:
                    full_lines.append("Where:")
                    full_lines.extend(f"- {w_item}" for w_item in where_l)
                if find_l:
                    full_lines.append("Findings:")
                    full_lines.extend(f"- {f_item}" for f_item in find_l)
                work_full_text = "\n".join(full_lines)
                work_full_tokens = chatmemory.estimate_tokens(work_full_text)
                work_expand_extra_tokens = max(0, work_full_tokens - work_desc_tokens)
                if w_frag_val <= 0:
                    p_work = 0.0
                    p_work_focused = 0.0
                    admitted_work = False
                else:
                    p_work = memory_scoring.work_decay_score(w_frag_val, d_val, closed_in_core=closed_core)
                    p_work_focused = p_work + fb_frag
                    admitted_work = memory_scoring.is_admitted(
                        memory_scoring.work_weight(w_frag_val),
                        p_work,
                        fb_frag,
                    )
            else:
                p_work = 0.0
                p_work_focused = 0.0
                admitted_work = False
                work_desc_text = ""
                work_desc_tokens = 0
                work_full_text = ""
                work_full_tokens = 0
                work_expand_extra_tokens = 0

        fragments_out.append({
            "qual_id": qid,
            "chat_id": fr.chat_id,
            "frag_id": fr.fragment_id,
            "topic_id": fr.topic_id,
            "turns": list(fr.turns),
            "chrono_idx": c_idx,
            "accepted_at_ns": acc_ns,
            "w_frag": w_frag_val,
            "d": d_val,
            "p_base": p_base,
            "fb_frag": fb_frag,
            "p_focused": p_focused,
            "admitted_log": admitted_log,
            "suppressed": inv_st.suppressed,
            "log_text": log_text,
            "log_tokens": log_tokens,
            "status_banner": status_banner,
            "inline_replacements": inline_repls,
            "has_work": has_work,
            "p_work": p_work,
            "p_work_focused": p_work_focused,
            "admitted_work": admitted_work,
            "work_desc_text": work_desc_text,
            "work_desc_tokens": work_desc_tokens,
            "work_full_text": work_full_text,
            "work_full_tokens": work_full_tokens,
            "work_expand_extra_tokens": work_expand_extra_tokens,
        })

    # Pre-compute preliminary active message entries (before paired_arrows & soft_neighbors).
    active_units = [
        u for u in all_units_sorted
        if (not u.suppressed_only) and ((u.chat_id, u.turn) not in tail_turn_keys)
    ]

    msg_meta_by_addr: dict[str, dict[str, Any]] = {}
    msg_dirs_by_addr: dict[str, list[str]] = {}

    for u in active_units:
        p_base_m = memory_scoring.decay_score(u.w, u.d, closed_in_core=u.closed_in_core)
        b_foc = boost_by_addr.get(u.addr_key, 0.0)
        p_foc = p_base_m + b_foc
        admitted_hl = memory_scoring.is_admitted(u.w, p_base_m, b_foc)

        # #u, #m, and ANY tagged reply (including #a with UI marks.csv tag) -> strictly "quotes" (+1.0).
        hl_kind = "quotes" if (u.side in ("u", "m") or u.node.tag_count >= 1) else "highlights"
        u_lchat = loaded_chats.get(u.chat_id)
        u_slot = u_lchat.turns_by_num.get(u.turn) if u_lchat is not None else None
        hl_cache_key = ("hl", u.side, u.msg_id)
        cached_hl = u_slot.memo.get(hl_cache_key) if u_slot is not None else None
        if cached_hl is None:
            cached_hl = _extract_message_hl_and_dirs(
                u.full_text,
                u.full_tokens,
                u.rec,
            )
            if u_slot is not None:
                u_slot.memo[hl_cache_key] = cached_hl
        hl_text, hl_tokens, is_auto_full, arrow_dirs, _has_ranges = cached_hl
        admitted_full = (
            u.w >= MIN_FULL_ADMISSION_WEIGHT
            and admitted_hl
            and (u.full_tokens > hl_tokens)
        )

        msg_dirs_by_addr[u.addr_key] = arrow_dirs
        msg_meta_by_addr[u.addr_key] = {
            "addr_key": u.addr_key,
            "chat_id": u.chat_id,
            "turn": u.turn,
            "side": u.side,
            "msg_id": u.msg_id,
            "expand_addr": u.expand_addr,
            "parent_frag_qual_id": u.parent_frag_qual_id,
            "topic_id": u.topic_id,
            "chrono_tuple": u.chrono_tuple,
            "w": u.w,
            "tag_count": u.node.tag_count,
            "tags": sorted(u.node.tags),
            "d": u.d,
            "p_base": p_base_m,
            "boost_focus": b_foc,
            "p_focused": p_foc,
            "admitted_hl": admitted_hl,
            "hl_kind": hl_kind,
            "hl_text": hl_text,
            "hl_tokens": hl_tokens,
            "is_auto_full": is_auto_full,
            "admitted_full": admitted_full,
            "full_text": u.full_text,
            "full_tokens": u.full_tokens,
            "paired_arrows": [],
            "soft_neighbors": [],
        }

    # Build per-chat filtered dialogue stream (excluding skipped_turns and reviewed_empty without tags)
    # for ±1 soft_neighbors resolution.
    per_chat_dialogue_stream: dict[str, list[tuple[str, int, str, str]]] = {}
    per_chat_stream_pos: dict[tuple[str, int, str, str], int] = {}
    for cid, lchat in loaded_chats.items():
        stream: list[tuple[str, int, str, str]] = []
        nodes_map = per_chat_nodes.get(cid, {})
        recs_map = per_chat_slot_recs.get(cid, {})
        for tn in lchat.ordered_turns:
            if tn in lchat.skipped_turns:
                continue
            slot = lchat.turns_by_num[tn]
            cand_keys: list[tuple[str, int, str, str]] = [
                (cid, tn, "u", ""),
                *((cid, tn, "m", mid) for mid, _mr, _mc in slot.m_items),
                (cid, tn, "a", ""),
            ]
            for ck in cand_keys:
                nd = nodes_map.get(ck)
                txt, _rc = recs_map.get(ck, ("", None))
                if nd is None or not txt:
                    continue
                if nd.markup.is_reviewed_empty and nd.tag_count == 0:
                    continue
                per_chat_stream_pos[ck] = len(stream)
                stream.append(ck)
        per_chat_dialogue_stream[cid] = stream

    # Resolve 1-hop paired_arrows (Priority 1..5, §6.3 item 1) and non-recursive ±1 soft_neighbors (§6.3 item 3).
    per_chat_turn_idx_map: dict[str, dict[int, int]] = {
        cid: {tn: idx_t for idx_t, tn in enumerate(lc.ordered_turns)}
        for cid, lc in loaded_chats.items()
    }
    for u in active_units:
        m_dict = msg_meta_by_addr[u.addr_key]
        cid = u.chat_id
        lchat = loaded_chats[cid]
        turn_idx_map = per_chat_turn_idx_map[cid]
        nodes_map = per_chat_nodes[cid]
        w_map = per_chat_weights[cid]
        recs_map = per_chat_slot_recs[cid]
        containing_map = per_chat_containing_frags[cid]
        active_map = per_chat_active_frags[cid]

        live_arrow_targets: set[str] = set()
        arrows_out: list[dict[str, Any]] = []

        for dir_sym in msg_dirs_by_addr.get(u.addr_key, ()):
            t_idx = turn_idx_map.get(u.turn)
            partner_key: tuple[str, int, str, str] | None = None
            standalone_msg_row: dict[str, str] | None = None
            standalone_expand_addr = ""

            if u.side == "u":
                if dir_sym == "<":
                    if t_idx is not None and t_idx > 0:
                        partner_key = (cid, lchat.ordered_turns[t_idx - 1], "a", "")
                else:
                    partner_key = (cid, u.turn, "a", "")
            elif u.side == "a":
                if dir_sym == "<":
                    if (cid, u.turn, "u", "") in nodes_map and recs_map.get((cid, u.turn, "u", ""), ("", None))[0]:
                        partner_key = (cid, u.turn, "u", "")
                    else:
                        slot_cur = lchat.turns_by_num[u.turn]
                        if slot_cur.m_items:
                            first_mid = slot_cur.m_items[0][0]
                            partner_key = (cid, u.turn, "m", first_mid)
                else:
                    if t_idx is not None and t_idx + 1 < len(lchat.ordered_turns):
                        partner_key = (cid, lchat.ordered_turns[t_idx + 1], "u", "")
            elif u.side == "m":
                if dir_sym == "<":
                    cur_row = lchat.allowed_msg_rows.get(u.msg_id)
                    parent_mid = str(cur_row.get("reply_to") or "").strip() if cur_row else ""
                    prow = lchat.allowed_msg_rows.get(parent_mid) if parent_mid else None
                    if prow is not None:
                        standalone_msg_row = prow
                        standalone_expand_addr = f"msg:{parent_mid}"
                    elif t_idx is not None and t_idx > 0:
                        partner_key = (cid, lchat.ordered_turns[t_idx - 1], "a", "")
                else:
                    partner_key = (cid, u.turn, "a", "")

            if standalone_msg_row is not None:
                p_txt = str(standalone_msg_row.get("text") or "").strip()
                if not p_txt:
                    continue
                p_addr_key = f"{cid}/{standalone_expand_addr}"
                ctx_body = _fallback_slice_tokens(p_txt)
                ctx_text = f"[контекст · {standalone_expand_addr}]\n{ctx_body}"
                arrows_out.append({
                    "kind": "live",
                    "target_addr_key": p_addr_key,
                    "context_text": ctx_text,
                    "context_tokens": chatmemory.estimate_tokens(ctx_text),
                })
                live_arrow_targets.add(p_addr_key)
                continue

            if partner_key is None:
                continue
            _pc, p_turn, p_side, p_mid = partner_key
            # Unified slice filter: post-cutoff turns do NOT exist in slice (neither text nor footnote!).
            if lchat.cutoff_turn is not None and p_turn > lchat.cutoff_turn:
                continue
            # Already in Step-1 hot tail: present in active output, no paired pull needed.
            if (cid, p_turn) in tail_turn_keys:
                continue

            p_node = nodes_map.get(partner_key)
            p_text, p_rec = recs_map.get(partner_key, ("", None))
            if p_node is None or not p_text:
                continue

            p_exp_addr = f"{p_turn}/m:{p_mid}" if p_side == "m" else f"{p_turn}/{p_side}"
            p_addr_key = f"{cid}/{p_exp_addr}"

            # Priority 1: invalidated -> NEVER pull text; emit compact footnote!
            p_cont_frags = containing_map.get(p_turn, [])
            p_act_frags = active_map.get(p_turn, [])
            outside_scope_inv_frags: list[memory_index.IndexedFragment] = []
            if not p_cont_frags and target_kind != "chat":
                chat_frags_on_pturn = [f for f in lchat.all_fragments if p_turn in f.turns]
                if chat_frags_on_pturn:
                    all_sup_in_chat = True
                    for cfr in chat_frags_on_pturn:
                        st_c = memory_invalidation.evaluate_invalidation_status(
                            target_frag=cfr.to_dict(),
                            target_chat=cid,
                            scope_key=f"chat:{cid}",
                            all_edges=allowed_edges,
                            visible_core_ids=visible_core_ids,
                            core_to_tasks=core_to_tasks,
                            fragments_by_key=accessible_frags_by_key,
                        )
                        if st_c.suppressed:
                            inv_status_by_qual.setdefault(cfr.qualified_id, st_c)
                            outside_scope_inv_frags.append(cfr)
                        else:
                            all_sup_in_chat = False
                            break
                    if not all_sup_in_chat:
                        outside_scope_inv_frags = []

            if (p_cont_frags and not p_act_frags) or outside_scope_inv_frags:
                inv_source_frags = p_cont_frags if p_cont_frags else outside_scope_inv_frags
                repl_targets: list[str] = []
                for inv_fr in inv_source_frags:
                    st_p = inv_status_by_qual.get(inv_fr.qualified_id)
                    if st_p is not None and st_p.suppressed:
                        for rep in st_p.inline_replacements:
                            ah = str(rep.get("active_head") or "").strip()
                            if ah and ah in accessible_frags_by_key and ah not in repl_targets:
                                repl_targets.append(ah)
                        if not repl_targets and st_p.completing_edge is not None:
                            cfc = str(st_p.completing_edge.get("from_chat") or "").strip()
                            cff = str(st_p.completing_edge.get("from_frag") or st_p.completing_edge.get("from_fragment") or "").strip()
                            cand_ref = f"{cfc}/{cff}"
                            if cfc and cff and cand_ref in accessible_frags_by_key:
                                repl_targets.append(cand_ref)
                arrow_tail = f" → {', '.join(repl_targets)}" if repl_targets else ""
                note_txt = f"[партнёр {p_exp_addr} отменён{arrow_tail}]"
                arrows_out.append({
                    "kind": "note",
                    "target_addr_key": p_addr_key,
                    "text": note_txt,
                    "tokens": chatmemory.estimate_tokens(note_txt),
                })
                continue

            # Priority 2: reviewed_empty without tags or skipped_turns -> skip!
            if p_turn in lchat.skipped_turns or (p_node.markup.is_reviewed_empty and p_node.tag_count == 0):
                continue
            p_w = int(w_map.get(partner_key, 0))
            if p_w <= 0:
                continue

            # Priority 4 vs 5: check partner's P_focused >= 0.5.
            existing_partner_meta = msg_meta_by_addr.get(p_addr_key)
            if existing_partner_meta is not None:
                p_admitted = bool(existing_partner_meta["admitted_hl"])
                p_frag_qual = existing_partner_meta["parent_frag_qual_id"]
                p_fid_label = p_frag_qual.split("/", 1)[1] if isinstance(p_frag_qual, str) and "/" in p_frag_qual else ""
            else:
                p_slot = lchat.turns_by_num[p_turn]
                p_d = (
                    sum(1 for f_ns in scope_frag_ts_list if f_ns > p_slot.turn_ts_ns)
                    if p_slot.turn_ts_ns > 0
                    else total_scope_frags
                )
                p_score = memory_scoring.decay_score(p_w, p_d)
                p_boost = range_turn_boosts.get((cid, p_turn), 0.0)
                p_admitted = memory_scoring.is_admitted(p_w, p_score, p_boost)
                p_fid_label = p_act_frags[-1].fragment_id if p_act_frags else ""

            if not p_admitted:
                # Priority 4: P_focused < 0.5 -> footnote with expand call only!
                exp_call = _format_expand_call(cid, caller, [p_exp_addr])
                note_txt = f"[партнёр {p_exp_addr} свёрнут, {exp_call}]"
                arrows_out.append({
                    "kind": "note",
                    "target_addr_key": p_addr_key,
                    "text": note_txt,
                    "tokens": chatmemory.estimate_tokens(note_txt),
                })
                continue

            # Priority 5: live partner -> 1-hop paired_context (own highlights + trailing question, NO recursion!).
            ctx_body = _extract_one_hop_context_body(p_text, p_side, dir_sym, p_rec)
            ctx_label = (
                f"[контекст из {p_fid_label} · {p_exp_addr}]"
                if p_fid_label
                else f"[контекст · {p_exp_addr}]"
            )
            ctx_text = f"{ctx_label}\n{ctx_body}"
            arrows_out.append({
                "kind": "live",
                "target_addr_key": p_addr_key,
                "context_text": ctx_text,
                "context_tokens": chatmemory.estimate_tokens(ctx_text),
            })
            live_arrow_targets.add(p_addr_key)

        m_dict["paired_arrows"] = arrows_out

        # Non-recursive ±1 soft_neighbors around full and auto-full (hl_tokens >= full_tokens)
        # strictly within the same chat_id and same non-empty topic_id (§6.3 item 3).
        soft_out: list[dict[str, Any]] = []
        can_trigger_soft = bool(u.topic_id) and (bool(m_dict["is_auto_full"]) or u.w >= MIN_FULL_ADMISSION_WEIGHT)
        stream_pos = per_chat_stream_pos.get(u.node.key)
        stream_list = per_chat_dialogue_stream.get(cid, [])

        if can_trigger_soft and stream_pos is not None:
            for nb_idx in (stream_pos - 1, stream_pos + 1):
                if nb_idx < 0 or nb_idx >= len(stream_list):
                    continue
                nb_key = stream_list[nb_idx]
                _nc, nb_turn, nb_side, nb_mid = nb_key
                if lchat.cutoff_turn is not None and nb_turn > lchat.cutoff_turn:
                    continue
                if (cid, nb_turn) in tail_turn_keys:
                    continue

                # Priority 1: invalidated neighbor is NEVER pulled!
                nb_cont = containing_map.get(nb_turn, [])
                nb_act = active_map.get(nb_turn, [])
                if nb_cont and not nb_act:
                    continue

                nb_exp_addr = f"{nb_turn}/m:{nb_mid}" if nb_side == "m" else f"{nb_turn}/{nb_side}"
                nb_addr_key = f"{cid}/{nb_exp_addr}"
                if nb_addr_key in live_arrow_targets:
                    continue

                nb_meta = msg_meta_by_addr.get(nb_addr_key)
                if nb_meta is None:
                    continue
                # Priority 3: must share exact same chat_id and non-empty topic_id!
                if nb_meta["chat_id"] != cid or not nb_meta["topic_id"] or nb_meta["topic_id"] != u.topic_id:
                    continue
                # Priority 4: dead neighbor (P_focused < 0.5) is skipped for ±1!
                if not nb_meta["admitted_hl"]:
                    continue

                nb_node = nodes_map[nb_key]
                nb_full_txt, _nb_rec = recs_map[nb_key]
                if nb_node.markup.is_unmarked_fallback:
                    nb_body = _fallback_slice_tokens(nb_full_txt)
                else:
                    nb_body = str(nb_meta["hl_text"])
                nb_rendered = f"[контекст ±1 · {nb_exp_addr}]\n{nb_body}"
                soft_out.append({
                    "target_addr_key": nb_addr_key,
                    "text": nb_rendered,
                    "tokens": chatmemory.estimate_tokens(nb_rendered),
                })

        m_dict["soft_neighbors"] = soft_out

    messages_out = [msg_meta_by_addr[u.addr_key] for u in active_units]

    return {
        "caller_chat": caller,
        "project": proj,
        "target": target_out,
        "budget": budget,
        "explore": explore_val,
        "entry_mode": mode_clean,
        "exp_badge": str(exp_badge or ""),
        "access_epoch": access_epoch,
        "allowed_cutoffs": allowed_cutoffs,
        "transfer_sources": {**dict.fromkeys(chats_to_load, ""), **access.excluded},
        "header_cap": header_cap,
        "overhead_reserve": overhead_reserve,
        "tail_cap": tail_cap,
        "bare_log_cap": bare_log_cap,
        "header_text": header_text,
        "header_tokens": header_tokens,
        "tail_items": tail_items,
        "tail_tokens": tail_tokens,
        "fragments": fragments_out,
        "messages": messages_out,
    }
