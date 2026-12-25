"""Detect direct quotes pasted from Slightly Parallel chats.

Part 1 uses this module solely to silence ``#tags`` inside confirmed SP quotes
(doubling ``#`` before ``#mute`` and ``###`` in ``hookshared.command_text``)
without ever altering or trimming the message text itself. Part 2 (chat memory)
uses the exact same ``find_sp_quotes`` function and ``QuoteSpan`` records to
identify the source ``(project, agent, turn, role)`` of a quoted excerpt.

Standard library only and no relative imports: capture hooks load this module
by path alongside ``hookshared.py`` and ``chatstore.py``.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import struct
import sys
import time
import zlib
from pathlib import Path
from typing import Any, Callable, NamedTuple, Sequence


def _load_chatstore() -> Any:
    if __package__:
        return importlib.import_module(".chatstore", __package__)
    cached = sys.modules.get("backend.chatstore") or sys.modules.get("sp_chatstore")
    if cached is not None:
        return cached
    hs = sys.modules.get("backend.hookshared") or sys.modules.get("sp_hookshared")
    if hs is not None and hasattr(hs, "load_beside"):
        return sys.modules.setdefault("sp_chatstore", hs.load_beside("chatstore"))
    spec = importlib.util.spec_from_file_location("sp_chatstore", Path(__file__).with_name("chatstore.py"))
    if spec is None or spec.loader is None:
        raise ImportError("cannot locate sibling chatstore.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return sys.modules.setdefault("sp_chatstore", mod)


_chatstore = _load_chatstore()

QUOTE_INDEX_FILE = "quote-index.jsonl"
QUOTE_SPANS_FILE = "quote-spans.jsonl"

MIN_MATCH_WORDS = 8
MIN_MATCH_CHARS = 50
NGRAM_WORDS = 4
INDEX_STRIDE = 5
DEFAULT_BUDGET_MS = 30.0
RECENT_CHAT_WINDOW_S = 72 * 3600
LEGACY_TAIL_BYTES = 256 * 1024
MAX_CHROME_GAP_CHARS = 2000
MAX_CHROME_GAP_LINES = 25
MAX_SOURCE_READ_BYTES = 512 * 1024

#: Whether a message wholly covered by one earlier agent reply counts as a
#: quote (silenced) rather than a pasted prompt template. Defaults to False
#: (fail-open: tags stay live) until the operator decides otherwise.
SILENCE_WHOLE_AGENT_MATCH = False

#: Whether a partial match against an earlier operator ("user") turn (e.g. a
#: previously sent prompt re-sent with a different first line) silences tags in
#: the repeated tail. Defaults to False (fail-open: tags stay live) until the
#: operator decides otherwise. Whole-message operator repeats are always live.
SILENCE_PARTIAL_USER_MATCH = False

#: Dedicated chat-memory quote-masking policy (Part 2), decoupled from command
#: tag silencing so changing ``SILENCE_*`` never shifts permanent memory weights:
#: partial SP quotes (agent or earlier user turns) mask quoted tags, while an
#: operator message wholly consisting of a pasted agent prompt template stays live.
MEMORY_MASK_WHOLE_AGENT_MATCH = False
MEMORY_MASK_PARTIAL_USER_MATCH = True

_LINE_PREFIX_RE = re.compile(r"^[ \t]*(?:(?:[>│┃┆]|•|●)[ \t]+|[>│┃┆](?=[ \t]*$))+")
_WORD_RE = re.compile(r"\S+")
_TAG_HASH_LOC_RE = re.compile(r"(?<![\w#])(?:#|###)(?=[A-Za-z])")
_CHAT_ESCAPED_RE = re.compile(r"^\\(## Turn \d+ · |\*\*User\*\*: ?|\*\*Agent\*\*: ?)", re.MULTILINE)
_TURN_HEADER_RE = re.compile(r"^## Turn (\d+) · \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_USER_PREFIX_RE = re.compile(r"^\*\*User\*\*: ?(.*)")
_AGENT_PREFIX_RE = re.compile(r"^\*\*Agent\*\*: ?(.*)")
_USER_MARKER_RE = re.compile(r"(?:^|\n)\*\*User\*\*: ?")
_AGENT_MARKER_RE = re.compile(r"(?:^|\n)\*\*Agent\*\*: ?")
_TASK_ID_RE = re.compile(r"\b(tk_[a-z0-9][a-z0-9_-]{2,40})\b")

#: Terminal chrome lines that may sit between two already-confirmed SP quote
#: spans when copying a terminal transcript. Never confirms a quote on its own
#: and never bridges plain operator text.
_CHROME_LINE_RE = re.compile(
    r"^[ \t]*(?:"
    r"[○◯][ \t]+Thought\b.*|"
    r"[▸▹▶][ \t]+Thought\b.*|"
    r"[●•][ \t]+(?:Ran|Explored|Called|Read|Edited|Updated|Wrote|Searched|Bash|Task)\b.*|"
    r"[─━═-]{4,}"
    r")[ \t]*$"
)


class QuoteSpan(NamedTuple):
    """One confirmed SP quote span mapped back to raw character offsets in the prompt."""

    start: int
    end: int
    project: str
    agent: str
    turn: int
    role: str        # "user" or "agent"
    words: int
    norm_chars: int


class QuoteDetection(NamedTuple):
    """Policy-independent SP quote detection result for one prompt."""

    spans: tuple[QuoteSpan, ...]
    whole_agent: bool = False


class _Tokenized(NamedTuple):
    words: tuple[str, ...]
    starts: tuple[int, ...]
    ends: tuple[int, ...]


def text_sha(text: str) -> str:
    """Stable short fingerprint of a turn's operator text (ignoring trailing whitespace)."""
    return hashlib.sha256((text or "").rstrip().encode("utf-8", "replace")).hexdigest()[:16]


def _tokenize(text: str, *, deadline: float | None = None) -> _Tokenized | None:
    """Normalize text into lowercased whitespace-delimited words with exact raw
    character offsets, stripping leading quote/box prefixes per line.

    Returns ``None`` if ``deadline`` expires while scanning a huge input."""
    words: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    pos = 0
    word_count = 0
    for line_idx, line in enumerate(text.splitlines(keepends=True)):
        if line_idx & 63 == 0 and deadline is not None and time.monotonic() >= deadline:
            return None
        body = line.rstrip("\r\n")
        prefix = _LINE_PREFIX_RE.match(body)
        offset = prefix.end() if prefix else 0
        for m in _WORD_RE.finditer(body, offset):
            if word_count & 255 == 0 and deadline is not None and time.monotonic() >= deadline:
                return None
            words.append(m.group(0).casefold())
            starts.append(pos + m.start())
            ends.append(pos + m.end())
            word_count += 1
        pos += len(line)
    return _Tokenized(tuple(words), tuple(starts), tuple(ends))


def _norm_len(words: Sequence[str], a: int, b: int) -> int:
    if b <= a:
        return 0
    return sum(len(words[i]) for i in range(a, b)) + (b - a - 1)


def _ngram_hash(words: Sequence[str], start: int) -> int:
    chunk = f"{words[start]} {words[start + 1]} {words[start + 2]} {words[start + 3]}"
    return zlib.crc32(chunk.encode("utf-8")) & 0xFFFFFFFF


def extract_quote_ngrams(text: str, *, stride: int = INDEX_STRIDE) -> list[int]:
    """Extract deterministic 32-bit CRC32 4-word n-gram hashes from ``text``.

    With ``NGRAM_WORDS = 4`` and ``INDEX_STRIDE = 5``, any contiguous 8-word
    match contains five consecutive 4-word windows, so at least one window is
    guaranteed by the pigeonhole principle to land on a ``0 mod 5`` index.
    """
    tok = _tokenize(text)
    if tok is None:
        return []
    n = len(tok.words)
    if n < MIN_MATCH_WORDS or _norm_len(tok.words, 0, n) < MIN_MATCH_CHARS:
        return []
    limit = n - NGRAM_WORDS + 1
    seen: set[int] = set()
    out: list[int] = []
    step = max(1, stride)
    for i in range(0, limit, step):
        h = _ngram_hash(tok.words, i)
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


def _encode_hashes(hashes: Sequence[int]) -> str:
    if not hashes:
        return ""
    packed = struct.pack(f"<{len(hashes)}I", *hashes)
    return base64.b64encode(packed).decode("ascii")


def _decode_hashes(encoded: str) -> tuple[int, ...]:
    if not encoded:
        return ()
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    except Exception:  # noqa: BLE001 — fail open on corrupt index entries
        return ()
    if not raw or len(raw) % 4 != 0:
        return ()
    count = len(raw) // 4
    return struct.unpack(f"<{count}I", raw)


def build_index_record(turn: int, role: str, offset: int, length: int, text: str) -> dict[str, Any] | None:
    """Build one compact JSONL line for ``quote-index.jsonl``, or None when the
    turn is too short to ever satisfy the 8-word / 50-char match bar."""
    hashes = extract_quote_ngrams(text, stride=INDEX_STRIDE)
    if not hashes:
        return None
    role_tag = "u" if role in ("u", "user") else "a"
    return {
        "t": int(turn),
        "r": role_tag,
        "o": int(offset),
        "n": int(length),
        "s": _encode_hashes(hashes),
    }


def append_index_entry(
    chat_folder: Path,
    *,
    turn: int,
    role: str,
    offset: int,
    length: int,
    text: str,
    append_fn: Callable[[Path, str], Any] | None = None,
) -> bool:
    """Append one turn's n-gram record to ``chat_folder/quote-index.jsonl``."""
    rec = build_index_record(turn, role, offset, length, text)
    if rec is None:
        return False
    line = json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n"
    target = Path(chat_folder) / QUOTE_INDEX_FILE
    if append_fn is not None:
        append_fn(target, line)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(line)
    return True


def serialize_quote_spans_record(
    turn: int,
    text: str,
    spans: Sequence[QuoteSpan],
    *,
    whole_agent: bool = False,
) -> str:
    """Serialize one turn's confirmed ``QuoteSpan`` list as a JSONL line."""
    payload: dict[str, Any] = {
        "turn": int(turn),
        "sha": text_sha(text),
        "spans": [
            {
                "s": int(sp.start),
                "e": int(sp.end),
                "p": sp.project,
                "a": sp.agent,
                "t": int(sp.turn),
                "r": "u" if sp.role == "user" else "a",
                "w": int(sp.words),
                "c": int(sp.norm_chars),
            }
            for sp in spans
        ],
    }
    if whole_agent:
        payload["wa"] = True
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"


def append_quote_spans(
    chat_folder: Path,
    *,
    turn: int,
    text: str,
    spans: Sequence[QuoteSpan],
    whole_agent: bool = False,
    append_fn: Callable[[Path, str], Any] | None = None,
) -> bool:
    """Append confirmed quote spans for ``turn`` to ``quote-spans.jsonl``."""
    if not spans:
        return False
    line = serialize_quote_spans_record(turn, text, spans, whole_agent=whole_agent)
    target = Path(chat_folder) / QUOTE_SPANS_FILE
    if append_fn is not None:
        append_fn(target, line)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(line)
    return True


def signature(chat_folder: Path) -> tuple[int, int, int] | None:
    """Changes when a chat's detected quotes do — part of a cache key, as turntimes.signature."""
    try:
        st = os.stat(os.path.join(chat_folder, QUOTE_SPANS_FILE))
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def read_quote_detections(
    chat_folder: Path, *, strict: bool = False,
) -> dict[int, tuple[str, tuple[QuoteSpan, ...], bool]]:
    """Read ``quote-spans.jsonl`` into ``{turn: (sha, (QuoteSpan, ...), whole_agent)}``.
    ``strict``: a file that is there and cannot be read raises."""
    target = Path(chat_folder) / QUOTE_SPANS_FILE
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {}
    except OSError:
        if strict:
            raise
        return {}
    out: dict[int, tuple[str, tuple[QuoteSpan, ...], bool]] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            turn = int(row["turn"])
            sha = str(row.get("sha") or "")
            items = row.get("spans")
            if not sha or not isinstance(items, list):
                continue
            whole_agent = bool(row.get("wa"))
            parsed: list[QuoteSpan] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                s = int(item["s"])
                e = int(item["e"])
                if s < 0 or e <= s:
                    continue
                role = "user" if item.get("r") in ("u", "user") else "agent"
                parsed.append(QuoteSpan(
                    start=s,
                    end=e,
                    project=str(item.get("p") or ""),
                    agent=str(item.get("a") or ""),
                    turn=int(item.get("t") or 0),
                    role=role,
                    words=int(item.get("w") or 0),
                    norm_chars=int(item.get("c") or 0),
                ))
            if parsed:
                out[turn] = (sha, tuple(parsed), whole_agent)
        except (ValueError, KeyError, TypeError):
            continue
    return out


def read_quote_spans(chat_folder: Path) -> dict[int, tuple[str, tuple[QuoteSpan, ...]]]:
    """Read ``quote-spans.jsonl`` for one chat into ``{turn: (sha, (QuoteSpan, ...))}``.

    Returns an empty dict when the file is absent or unreadable (fail-open).
    """
    return {turn: (sha, spans) for turn, (sha, spans, _wa) in read_quote_detections(chat_folder).items()}


def filter_quote_spans(
    text: str,
    spans: Sequence[QuoteSpan],
    *,
    whole_agent: bool = False,
    mask_whole_agent: bool,
    mask_partial_user: bool,
) -> list[QuoteSpan]:
    """Apply a quote-masking policy to detected ``QuoteSpan`` records for ``text``."""
    if not text or not spans:
        return []
    limit = len(text)
    valid = [sp for sp in spans if 0 <= sp.start < sp.end <= limit]
    if not valid:
        return []
    filtered = valid if mask_partial_user else [sp for sp in valid if sp.role != "user"]
    if not filtered:
        return []
    if not mask_whole_agent:
        if whole_agent and all(sp.role == "agent" for sp in filtered):
            return []
        if len(filtered) == 1 and filtered[0].role == "agent":
            tok = _tokenize(text)
            if tok is not None and len(tok.words) > 0 and filtered[0].words >= len(tok.words):
                return []
    return _bridge_terminal_chrome(text, list(filtered))


def silenced_quote_spans(
    text: str,
    spans: Sequence[QuoteSpan],
    *,
    whole_agent: bool = False,
) -> list[QuoteSpan]:
    """Filter detected ``QuoteSpan``s using Part 1 command/mark tag-silencing policy."""
    return filter_quote_spans(
        text,
        spans,
        whole_agent=whole_agent,
        mask_whole_agent=SILENCE_WHOLE_AGENT_MATCH,
        mask_partial_user=SILENCE_PARTIAL_USER_MATCH,
    )


def memory_quote_spans(
    text: str,
    spans: Sequence[QuoteSpan],
    *,
    whole_agent: bool = False,
) -> list[QuoteSpan]:
    """Filter detected ``QuoteSpan``s using Part 2 chat-memory weight policy."""
    return filter_quote_spans(
        text,
        spans,
        whole_agent=whole_agent,
        mask_whole_agent=MEMORY_MASK_WHOLE_AGENT_MATCH,
        mask_partial_user=MEMORY_MASK_PARTIAL_USER_MATCH,
    )


def _lookup_cached_entry(
    chat_folder: Path | None,
    turn: int,
    text: str,
    cache: dict[int, Any] | None,
) -> tuple[tuple[QuoteSpan, ...], bool] | None:
    if not text or "#" not in text:
        return None
    table: dict[int, Any] = (
        cache
        if cache is not None
        else (read_quote_detections(chat_folder) if chat_folder is not None else {})
    )
    entry = table.get(turn)
    if entry is None:
        return None
    if len(entry) == 3:
        sha, spans, whole_agent = entry
    else:
        sha, spans = entry
        whole_agent = False
    if sha != text_sha(text):
        return None
    return spans, bool(whole_agent)


def spans_for_text(
    chat_folder: Path | None,
    turn: int,
    text: str,
    *,
    cache: dict[int, Any] | None = None,
) -> tuple[tuple[int, int], ...]:
    """Return validated ``((start, end), ...)`` tag-silencing quote spans for ``(turn, text)``.

    Validates the stored text hash and bounds against ``text`` so shifted or
    unrelated text never masks the wrong offsets (fail-open).
    """
    found = _lookup_cached_entry(chat_folder, turn, text, cache)
    if found is None:
        return ()
    spans, whole_agent = found
    active = silenced_quote_spans(text, spans, whole_agent=whole_agent)
    return tuple((sp.start, sp.end) for sp in active)


def memory_spans_for_text(
    chat_folder: Path | None,
    turn: int,
    text: str,
    *,
    cache: dict[int, Any] | None = None,
) -> tuple[tuple[int, int], ...]:
    """Return validated ``((start, end), ...)`` quote spans for Stage 2 memory weights.

    Decoupled from ``SILENCE_WHOLE_AGENT_MATCH`` / ``SILENCE_PARTIAL_USER_MATCH``
    so changing command tag-silencing flags never shifts memory weights ``W``.
    """
    found = _lookup_cached_entry(chat_folder, turn, text, cache)
    if found is None:
        return ()
    spans, whole_agent = found
    active = memory_quote_spans(text, spans, whole_agent=whole_agent)
    return tuple((sp.start, sp.end) for sp in active)


def _unescape_chat_block(raw: str, role: str) -> str:
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    if role == "user":
        m = _USER_MARKER_RE.search(text)
        if m:
            text = text[m.end():]
    else:
        m = _AGENT_MARKER_RE.search(text)
        if m:
            text = text[m.end():]
    return _CHAT_ESCAPED_RE.sub(r"\1", text).strip()


def _read_chat_slice(chat_path: Path, offset: int, length: int, role: str) -> str:
    if offset < 0 or length <= 0 or length > MAX_SOURCE_READ_BYTES:
        return ""
    try:
        with open(chat_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if offset >= size:
                return ""
            fh.seek(offset)
            data = fh.read(min(length, size - offset))
    except OSError:
        return ""
    return _unescape_chat_block(data.decode("utf-8", "replace"), role)


def _match_against_source(
    prompt: _Tokenized,
    source_text: str,
    *,
    project: str,
    agent: str,
    turn: int,
    role: str,
    occupied: list[bool],
    deadline: float | None = None,
    whole_only: bool = False,
) -> tuple[list[QuoteSpan], bool]:
    """Find non-overlapping maximal contiguous matches (≥ 8 words AND ≥ 50 chars)
    between ``prompt`` and ``source_text``, enforcing ``deadline`` inside all
    loops and pruning redundant candidates in O(1) to avoid quadratic blowup on
    repetitive 4-grams.

    Returns ``(new_spans, whole_prompt_matched)`` where ``whole_prompt_matched``
    is True iff ``source_text`` contains the entire normalized ``prompt`` as one
    contiguous match.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return [], False
    src = _tokenize(source_text, deadline=deadline)
    if src is None or (deadline is not None and time.monotonic() >= deadline):
        return [], False
    p_words = prompt.words
    s_words = src.words
    p_len = len(p_words)
    s_len = len(s_words)
    if p_len < MIN_MATCH_WORDS or s_len < MIN_MATCH_WORDS:
        return [], False

    # Fast whole-prompt check without building pos_map when only checking for an
    # operator whole-message repeat after all #tags are already covered.
    if whole_only:
        if s_len < p_len:
            return [], False
        p0, p1, p2, p3 = p_words[0], p_words[1], p_words[2], p_words[3]
        p_last = p_words[p_len - 1]
        for j in range(s_len - p_len + 1):
            if j & 255 == 0 and deadline is not None and time.monotonic() >= deadline:
                return [], False
            if (
                s_words[j] == p0
                and s_words[j + p_len - 1] == p_last
                and s_words[j + 1] == p1
                and s_words[j + 2] == p2
                and s_words[j + 3] == p3
                and s_words[j : j + p_len] == p_words
            ):
                return [], True
        return [], False

    # Build 4-word inverted index on source turn (exact positions), bounded by deadline.
    pos_map: dict[tuple[str, str, str, str], list[int]] = {}
    for j in range(s_len - NGRAM_WORDS + 1):
        if j & 255 == 0 and deadline is not None and time.monotonic() >= deadline:
            return [], False
        key = (s_words[j], s_words[j + 1], s_words[j + 2], s_words[j + 3])
        pos_map.setdefault(key, []).append(j)

    # Check whole-prompt match at prompt index 0 so we know whether this source
    # turn wholly covers the operator's entire message.
    whole_matched = False
    if s_len >= p_len:
        first_key = (p_words[0], p_words[1], p_words[2], p_words[3])
        p_last = p_words[p_len - 1]
        for step, j in enumerate(pos_map.get(first_key, ())):
            if step & 63 == 0 and deadline is not None and time.monotonic() >= deadline:
                return [], False
            if j + p_len <= s_len and s_words[j + p_len - 1] == p_last and s_words[j : j + p_len] == p_words:
                whole_matched = True
                break

    found: list[QuoteSpan] = []
    i = 0
    while i <= p_len - MIN_MATCH_WORDS:
        if i & 63 == 0 and deadline is not None and time.monotonic() >= deadline:
            break
        if occupied[i]:
            i += 1
            continue
        key = (p_words[i], p_words[i + 1], p_words[i + 2], p_words[i + 3])
        candidates = pos_map.get(key)
        if not candidates:
            i += 1
            continue
        best_len = 0
        max_from_i = p_len - i
        timed_out = False
        for step, j in enumerate(candidates):
            if step & 63 == 0 and deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                break
            max_possible = min(max_from_i, s_len - j)
            if max_possible <= best_len or max_possible < MIN_MATCH_WORDS:
                continue
            # O(1) rejection: candidate j can only beat best_len if it also matches at offset best_len.
            if best_len >= NGRAM_WORDS and (
                occupied[i + best_len] or p_words[i + best_len] != s_words[j + best_len]
            ):
                continue
            k = NGRAM_WORDS
            while (
                k < max_possible
                and not occupied[i + k]
                and p_words[i + k] == s_words[j + k]
            ):
                if k & 255 == 0 and deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    break
                k += 1
            if timed_out:
                break
            if k > best_len:
                best_len = k
                if best_len >= max_from_i:
                    break
        if timed_out:
            break
        if best_len >= MIN_MATCH_WORDS:
            norm_chars = _norm_len(p_words, i, i + best_len)
            if norm_chars >= MIN_MATCH_CHARS:
                found.append(QuoteSpan(
                    start=prompt.starts[i],
                    end=prompt.ends[i + best_len - 1],
                    project=project,
                    agent=agent,
                    turn=turn,
                    role=role,
                    words=best_len,
                    norm_chars=norm_chars,
                ))
                for idx in range(i, i + best_len):
                    occupied[idx] = True
                i += best_len
                continue
        i += 1
    return found, whole_matched


def _is_chrome_gap(gap: str) -> bool:
    """Return True iff every non-empty line in ``gap`` is strict terminal chrome."""
    if len(gap) > MAX_CHROME_GAP_CHARS:
        return False
    lines = gap.splitlines()
    if len(lines) > MAX_CHROME_GAP_LINES:
        return False
    saw_chrome = False
    for line in lines:
        if not line.strip():
            continue
        if not _CHROME_LINE_RE.match(line):
            return False
        saw_chrome = True
    return saw_chrome


def _bridge_terminal_chrome(text: str, spans: list[QuoteSpan]) -> list[QuoteSpan]:
    """Merge adjacent confirmed ``QuoteSpan``s of the same role separated solely by terminal chrome."""
    if len(spans) < 2:
        return spans
    ordered = sorted(spans, key=lambda sp: (sp.start, sp.end))
    merged: list[QuoteSpan] = [ordered[0]]
    for nxt in ordered[1:]:
        prev = merged[-1]
        if nxt.start <= prev.end:
            if prev.role == nxt.role and nxt.end > prev.end:
                merged[-1] = QuoteSpan(
                    start=prev.start,
                    end=nxt.end,
                    project=prev.project,
                    agent=prev.agent,
                    turn=prev.turn,
                    role=prev.role,
                    words=prev.words + nxt.words,
                    norm_chars=prev.norm_chars + nxt.norm_chars,
                )
            elif nxt.end > prev.end:
                merged.append(nxt)
            continue
        gap = text[prev.end : nxt.start]
        if prev.role == nxt.role and _is_chrome_gap(gap):
            merged[-1] = QuoteSpan(
                start=prev.start,
                end=nxt.end,
                project=prev.project,
                agent=prev.agent,
                turn=prev.turn,
                role=prev.role,
                words=prev.words + nxt.words,
                norm_chars=prev.norm_chars + nxt.norm_chars,
            )
        else:
            merged.append(nxt)
    return merged


def _is_whole_message_repeat(
    spans: Sequence[QuoteSpan],
    *,
    prompt_word_count: int,
    covered_words: int,
    whole_user_match: bool,
    whole_agent_match: bool,
) -> bool:
    """Return True when the entire prompt is a re-sent message rather than a quote.

    An operator re-sending their own previous message (same chat, another chat,
    or prompt library) is always a repeat so its tags stay live. A message
    wholly covered only by an earlier agent reply is controlled by the single
    flag ``SILENCE_WHOLE_AGENT_MATCH``.
    """
    if whole_user_match:
        return True
    if whole_agent_match and not SILENCE_WHOLE_AGENT_MATCH:
        return True
    if len(spans) == 1 and covered_words == prompt_word_count:
        if spans[0].role == "user":
            return True
        return not SILENCE_WHOLE_AGENT_MATCH
    return False


def _legacy_tail_turns(
    chat_path: Path,
    *,
    max_turn: int | None,
    end_offset: int | None = None,
    deadline: float | None = None,
) -> list[tuple[int, str, str]]:
    """Bounded tail parse for chats without ``quote-index.jsonl`` or for the
    unindexed prefix ``[0, end_offset)`` of an upgraded chat, newest first."""
    if deadline is not None and time.monotonic() >= deadline:
        return []
    try:
        with open(chat_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            limit = size if end_offset is None else min(size, max(0, end_offset))
            if limit <= 0:
                return []
            start = max(0, limit - LEGACY_TAIL_BYTES)
            fh.seek(start)
            raw = fh.read(limit - start).decode("utf-8", "replace")
    except OSError:
        return []
    if start > 0:
        nl = raw.find("\n## Turn ")
        if nl < 0:
            return []
        raw = raw[nl + 1 :]
    turns: list[tuple[int, str, str]] = []
    cur_turn = 0
    cur_role = ""
    buf: list[str] = []

    def _flush() -> None:
        if cur_turn > 0 and cur_role and buf:
            if max_turn is None or cur_turn < max_turn:
                block = _CHAT_ESCAPED_RE.sub(r"\1", "\n".join(buf)).strip()
                if block:
                    turns.append((cur_turn, cur_role, block))

    for step, line in enumerate(raw.splitlines()):
        if step & 255 == 0 and deadline is not None and time.monotonic() >= deadline:
            return []
        hm = _TURN_HEADER_RE.match(line)
        if hm:
            _flush()
            cur_turn = int(hm.group(1))
            cur_role = ""
            buf = []
            continue
        if cur_turn <= 0:
            continue
        um = _USER_PREFIX_RE.match(line)
        if um:
            _flush()
            cur_role = "user"
            buf = [um.group(1)]
            continue
        am = _AGENT_PREFIX_RE.match(line)
        if am:
            _flush()
            cur_role = "agent"
            buf = [am.group(1)]
            continue
        if cur_role:
            buf.append(line)
    _flush()
    turns.reverse()
    return turns


def _candidate_chats(
    data_root: Path,
    project: str,
    current_agent: str,
    task_ids: Sequence[str],
    *,
    deadline: float,
) -> list[tuple[str, str, Path]]:
    """Return candidate chat folders in strict priority order:
    (1) current chat, (2) chats sharing any task id (mtime desc),
    (3) recent chats of the current project within 72 h (mtime desc).
    """
    chats_dir = _chatstore.chats_root(data_root, project)
    current_folder = _chatstore.folder(data_root, project, current_agent) if (project and current_agent) else None
    ordered: list[tuple[str, str, Path]] = []
    seen: set[Path] = set()
    if current_folder is not None and current_folder.is_dir():
        ordered.append((project, current_agent, current_folder))
        seen.add(current_folder)

    if not chats_dir.is_dir() or time.monotonic() >= deadline:
        return ordered

    wanted_tasks = {t.strip() for t in task_ids if t and t.strip().startswith("tk_")}
    if current_folder is not None:
        try:
            meta = json.loads((current_folder / "meta.json").read_text(encoding="utf-8", errors="replace"))
            if isinstance(meta, dict):
                for key in ("last_task", "task"):
                    val = str(meta.get(key) or "").strip()
                    if val.startswith("tk_"):
                        wanted_tasks.add(val)
        except (OSError, ValueError):
            pass

    now_wall = time.time()
    cutoff = now_wall - RECENT_CHAT_WINDOW_S
    same_task: list[tuple[float, str, Path]] = []
    recent: list[tuple[float, str, Path]] = []

    try:
        with os.scandir(chats_dir) as it:
            entries = list(it)
    except OSError:
        return ordered

    for entry in entries:
        if time.monotonic() >= deadline:
            break
        if entry.name.startswith(".incoming-"):
            continue
        folder = chats_dir / entry.name
        if folder in seen:
            continue
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        chat_md = folder / "chat.md"
        idx_file = folder / QUOTE_INDEX_FILE
        try:
            mtime = idx_file.stat().st_mtime
        except OSError:
            try:
                mtime = chat_md.stat().st_mtime
            except OSError:
                continue

        matched_task = False
        if wanted_tasks:
            try:
                meta_path = folder / "meta.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(meta, dict):
                    for key in ("last_task", "task"):
                        if str(meta.get(key) or "").strip() in wanted_tasks:
                            matched_task = True
                            break
            except (OSError, ValueError):
                pass
        if matched_task:
            same_task.append((mtime, entry.name, folder))
        elif mtime >= cutoff:
            recent.append((mtime, entry.name, folder))

    same_task.sort(key=lambda item: item[0], reverse=True)
    recent.sort(key=lambda item: item[0], reverse=True)
    for _, ag, folder in same_task:
        if folder not in seen:
            ordered.append((project, ag, folder))
            seen.add(folder)
    for _, ag, folder in recent:
        if folder not in seen:
            ordered.append((project, ag, folder))
            seen.add(folder)
    return ordered


def _hashes_covered(hash_positions: Sequence[tuple[int, int]], spans: Sequence[QuoteSpan]) -> bool:
    if not hash_positions:
        return True
    for hs, he in hash_positions:
        if not any(sp.start <= hs and he <= sp.end for sp in spans):
            return False
    return True


def _scan_chat_folder(
    *,
    prompt: _Tokenized,
    prompt_hashes: set[int],
    first_edge_hashes: set[int],
    last_edge_hashes: set[int],
    project: str,
    agent: str,
    folder: Path,
    max_turn: int | None,
    occupied_agent: list[bool],
    occupied_user: list[bool],
    agent_spans: list[QuoteSpan],
    user_spans: list[QuoteSpan],
    deadline: float,
    hash_positions: Sequence[tuple[int, int]],
    early_stop_hashes: bool,
    whole_check_only: bool,
) -> tuple[bool, bool, bool]:
    """Scan one chat folder newest-first without applying any silencing policy.

    Returns ``(whole_user_match, whole_agent_match, whole_check_only)``.
    Always detects both ``agent`` and partial ``user`` quote spans independently
    so a partial ``user`` echo never shadows an ``agent`` source span. Once all
    ``#tag`` positions are covered by ``agent_spans`` (when ``early_stop_hashes``
    is True), ``whole_check_only`` flips True so earlier turns are still checked
    in O(1) edge-hash time for whole-message ``user`` repeats and whole ``agent``
    templates.
    """
    chat_path = folder / "chat.md"
    if not chat_path.is_file():
        return False, False, whole_check_only
    idx_path = folder / QUOTE_INDEX_FILE
    whole_user = False
    whole_agent = False
    min_indexed_offset: int | None = None
    indexed_seen: set[tuple[int, str]] = set()
    has_index = idx_path.is_file()

    if has_index:
        try:
            lines = idx_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for step, raw_line in enumerate(reversed(lines)):
            if step & 15 == 0 and time.monotonic() >= deadline:
                break
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                rec = json.loads(raw_line)
                t_num = int(rec["t"])
                offset = int(rec["o"])
                length = int(rec["n"])
                role = "user" if rec.get("r") == "u" else "agent"
            except (ValueError, KeyError, TypeError):
                continue
            if offset >= 0 and (min_indexed_offset is None or offset < min_indexed_offset):
                min_indexed_offset = offset
            if max_turn is not None and t_num >= max_turn:
                continue
            indexed_seen.add((t_num, role))
            if whole_check_only and role != "user" and whole_agent:
                continue
            encoded = str(rec.get("s") or "")
            if not encoded:
                continue
            hashes = _decode_hashes(encoded)
            if not hashes:
                continue
            if whole_check_only:
                if first_edge_hashes.isdisjoint(hashes) or last_edge_hashes.isdisjoint(hashes):
                    continue
            elif prompt_hashes.isdisjoint(hashes):
                continue
            if time.monotonic() >= deadline:
                break
            source_text = _read_chat_slice(chat_path, offset, length, role)
            if not source_text:
                continue
            occ = occupied_user if role == "user" else occupied_agent
            matched, whole = _match_against_source(
                prompt,
                source_text,
                project=project,
                agent=agent,
                turn=t_num,
                role=role,
                occupied=occ,
                deadline=deadline,
                whole_only=whole_check_only,
            )
            if whole:
                if role == "user":
                    return True, whole_agent, whole_check_only
                whole_agent = True
            if matched:
                if role == "user":
                    user_spans.extend(matched)
                else:
                    agent_spans.extend(matched)
                    if early_stop_hashes and _hashes_covered(hash_positions, agent_spans):
                        whole_check_only = True

    # Legacy chat without quote-index.jsonl, OR upgraded/partially indexed chat
    # whose earliest index entry starts after byte 0: bounded fallback over the
    # unindexed prefix [0, min_indexed_offset) within the remaining budget.
    need_fallback = (not has_index) or (min_indexed_offset is None) or (min_indexed_offset > 0)
    if need_fallback and time.monotonic() < deadline:
        fallback_end = min_indexed_offset if has_index else None
        for t_num, role, source_text in _legacy_tail_turns(
            chat_path, max_turn=max_turn, end_offset=fallback_end, deadline=deadline,
        ):
            if time.monotonic() >= deadline:
                break
            if (t_num, role) in indexed_seen:
                continue
            if whole_check_only and role != "user" and whole_agent:
                continue
            occ = occupied_user if role == "user" else occupied_agent
            matched, whole = _match_against_source(
                prompt,
                source_text,
                project=project,
                agent=agent,
                turn=t_num,
                role=role,
                occupied=occ,
                deadline=deadline,
                whole_only=whole_check_only,
            )
            if whole:
                if role == "user":
                    return True, whole_agent, whole_check_only
                whole_agent = True
            if matched:
                if role == "user":
                    user_spans.extend(matched)
                else:
                    agent_spans.extend(matched)
                    if early_stop_hashes and _hashes_covered(hash_positions, agent_spans):
                        whole_check_only = True
    return whole_user, whole_agent, whole_check_only


def detect_sp_quotes_result(
    text: str,
    *,
    data_root: Path | str,
    project: str,
    agent: str,
    current_turn: int | None = None,
    task_ids: Sequence[str] = (),
    budget_ms: float = DEFAULT_BUDGET_MS,
    require_hash: bool = False,
) -> QuoteDetection:
    """Detect all confirmed SP quotes inside ``text`` without applying silencing policy.

    Always finds both ``agent`` and partial ``user`` quote spans regardless of
    ``SILENCE_WHOLE_AGENT_MATCH`` / ``SILENCE_PARTIAL_USER_MATCH``. Re-sending
    one's own earlier operator message verbatim (whole ``user`` match) returns
    an empty ``QuoteDetection``.
    """
    if not text:
        return QuoteDetection(())
    if require_hash and "#" not in text:
        return QuoteDetection(())
    deadline = time.monotonic() + max(0.0, float(budget_ms)) / 1000.0
    if time.monotonic() >= deadline:
        return QuoteDetection(())

    hash_positions: list[tuple[int, int]] = []
    if require_hash:
        for step, m in enumerate(_TAG_HASH_LOC_RE.finditer(text)):
            if step & 255 == 0 and time.monotonic() >= deadline:
                return QuoteDetection(())
            hash_positions.append((m.start(), m.end()))
        if not hash_positions:
            return QuoteDetection(())

    all_tasks = list(task_ids)
    if "tk_" in text:
        for step, m in enumerate(_TASK_ID_RE.finditer(text)):
            if step & 255 == 0 and time.monotonic() >= deadline:
                return QuoteDetection(())
            all_tasks.append(m.group(1))
    try:
        candidates = _candidate_chats(Path(data_root), project, agent, all_tasks, deadline=deadline)
    except OSError:
        return QuoteDetection(())
    if not candidates or time.monotonic() >= deadline:
        return QuoteDetection(())

    prompt = _tokenize(text, deadline=deadline)
    if prompt is None or time.monotonic() >= deadline:
        return QuoteDetection(())
    p_len = len(prompt.words)
    if p_len < MIN_MATCH_WORDS or _norm_len(prompt.words, 0, p_len) < MIN_MATCH_CHARS:
        return QuoteDetection(())

    ngram_count = p_len - NGRAM_WORDS + 1
    prompt_hashes: set[int] = set()
    for i in range(ngram_count):
        if i & 255 == 0 and time.monotonic() >= deadline:
            return QuoteDetection(())
        prompt_hashes.add(_ngram_hash(prompt.words, i))
    if not prompt_hashes or time.monotonic() >= deadline:
        return QuoteDetection(())
    first_edge_hashes = {_ngram_hash(prompt.words, i) for i in range(min(INDEX_STRIDE, ngram_count))}
    last_edge_hashes = {
        _ngram_hash(prompt.words, i) for i in range(max(0, ngram_count - INDEX_STRIDE), ngram_count)
    }

    occupied_agent = [False] * p_len
    occupied_user = [False] * p_len
    agent_spans: list[QuoteSpan] = []
    user_spans: list[QuoteSpan] = []
    whole_user = False
    whole_agent = False
    whole_check_only = False

    for cand_project, cand_agent, folder in candidates:
        if time.monotonic() >= deadline:
            break
        max_turn = current_turn if (cand_project == project and cand_agent == agent) else None
        wu, wa, whole_check_only = _scan_chat_folder(
            prompt=prompt,
            prompt_hashes=prompt_hashes,
            first_edge_hashes=first_edge_hashes,
            last_edge_hashes=last_edge_hashes,
            project=cand_project,
            agent=cand_agent,
            folder=folder,
            max_turn=max_turn,
            occupied_agent=occupied_agent,
            occupied_user=occupied_user,
            agent_spans=agent_spans,
            user_spans=user_spans,
            deadline=deadline,
            hash_positions=hash_positions,
            early_stop_hashes=require_hash,
            whole_check_only=whole_check_only,
        )
        if wu:
            whole_user = True
            break
        if wa:
            whole_agent = True

    if whole_user:
        return QuoteDetection(())

    covered_user_only = sum(1 for flag in occupied_user if flag)
    if not agent_spans and len(user_spans) == 1 and covered_user_only >= p_len:
        return QuoteDetection(())

    # Agent source spans take precedence over partial user echoes of the same range.
    combined: list[QuoteSpan] = list(agent_spans)
    for usp in user_spans:
        if not any(max(usp.start, asp.start) < min(usp.end, asp.end) for asp in agent_spans):
            combined.append(usp)

    if not combined:
        return QuoteDetection(())

    covered_agent_words = sum(1 for flag in occupied_agent if flag)
    is_whole_agent = whole_agent or (len(agent_spans) == 1 and covered_agent_words >= p_len)
    bridged = _bridge_terminal_chrome(text, combined)
    return QuoteDetection(spans=tuple(bridged), whole_agent=is_whole_agent)


def detect_sp_quotes(
    text: str,
    *,
    data_root: Path | str,
    project: str,
    agent: str,
    current_turn: int | None = None,
    task_ids: Sequence[str] = (),
    budget_ms: float = DEFAULT_BUDGET_MS,
    require_hash: bool = False,
) -> list[QuoteSpan]:
    """Pure SP quote detector returning all confirmed ``QuoteSpan``s (no silencing filter)."""
    return list(
        detect_sp_quotes_result(
            text,
            data_root=data_root,
            project=project,
            agent=agent,
            current_turn=current_turn,
            task_ids=task_ids,
            budget_ms=budget_ms,
            require_hash=require_hash,
        ).spans
    )


def find_sp_quotes(
    text: str,
    *,
    data_root: Path | str,
    project: str,
    agent: str,
    current_turn: int | None = None,
    task_ids: Sequence[str] = (),
    budget_ms: float = DEFAULT_BUDGET_MS,
    require_hash: bool = False,
    apply_silence_policy: bool = True,
) -> list[QuoteSpan]:
    """Find confirmed direct quotes from SP chats inside ``text``.

    By default (``apply_silence_policy=True``) applies Part 1 command/mark
    silencing flags (``SILENCE_WHOLE_AGENT_MATCH``, ``SILENCE_PARTIAL_USER_MATCH``).
    Pass ``apply_silence_policy=False`` (or call ``detect_sp_quotes``) for
    policy-independent quote detection.
    """
    det = detect_sp_quotes_result(
        text,
        data_root=data_root,
        project=project,
        agent=agent,
        current_turn=current_turn,
        task_ids=task_ids,
        budget_ms=budget_ms,
        require_hash=require_hash,
    )
    if not apply_silence_policy:
        return list(det.spans)
    return silenced_quote_spans(text, det.spans, whole_agent=det.whole_agent)
