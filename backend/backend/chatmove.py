"""The one-chat move: an agent's chat folder from its origin to one of its
member projects (tk_d1d25a4d step 2, note nt_9de63b9e §5).

The operator's explicit act, one chat per call, on the way to deleting a
project that holds the chat of an agent that is a member elsewhere. Not a
mass move: transcripts stay where they started otherwise.

1. Checks, each a one-line refusal that writes nothing: the target is one of
   the agent's member projects other than its origin; the agent is not
   running (no turn open in meta.json, no change in the last minute); no hook
   holds any of its locks (a non-blocking try); no folder for the agent at
   the target.
2. The agent's locks (meta, turns, usage, carried) are held through step 7,
   inside the membership ledger's lock (held to the end).
3. The folder is copied to ``projects/<to>/chats/.incoming-<agent>``,
4. the copy verified (bytes and sha256 of every file; the turns: ``## Turn``
   headers, turns.jsonl lines, meta ``message_count``),
5. the original checked again: changed since the copy, the copy goes and
   the move is refused,
6. ``project`` set to the target in the copy's meta.json (atomic write),
7. the copy renamed into place; then every lock of the chat is released:
   their ``.lock`` files live inside the original, and Windows renames no
   folder that holds an open file (CI run 45523983400),
8. with no handle open inside it, the original checked once more (changed:
   it stays where it is, the target stays, the move is refused naming both
   folders), then renamed to ``.trash/move-<agent>-<stamp>/`` by one
   ``os.rename``: never a copy and a delete, which a failed rename turns
   into a half-deleted chat. A failed rename leaves the original whole and
   is refused naming both folders,
9. the ``moved`` row written to the ledger. A write that reached the
   original between the last look and the rename went with it into the
   trash, not to the target: the answer (``warning``) and the row say so.
   A trashed original that cannot be read is said the same way; a row that
   cannot be written is a refusal naming where the chat and the original
   are (the fold reads the move from the chat's place).

A failure that is not a refusal is a 500 read from the disk: where the
original is, any copy left, what is in the trash (tk_12279f82). The move
writes no leave row; its one ledger row comes last.

A failure before 7 leaves the original untouched. One between 7 and 8 leaves
two folders: the next call finds the target and refuses, saying which of the
two is newer. When the original holds all the copy holds, ``abandon`` takes
the copy to the trash (one rename, the same guards), and the move can be
made again; a project delete also goes ahead, the chat being filed at the
target.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import chatmarkup_core, chatstore, hookshared, memory_lineage
from . import membership_fold as mf
from . import memberships
from .file_safety import FileSafetyError, acquire_flock, atomic_write, atomic_write_json, safe_read_json

log = logging.getLogger(__name__)

#: The agent counts as running when a file of its chat changed this recently.
QUIET_S = 60
#: The files whose locks a hook takes (capture.py, hookshared.append_locked).
LOCKED_FILES: tuple[str, ...] = (
    "meta.json", "turns.jsonl", "usage.jsonl", "carried.jsonl",
    hookshared.PENDING_CAPTURE_DIR, hookshared.QUOTE_INDEX_FILE, hookshared.QUOTE_SPANS_FILE,
)
TRASH_DIR = ".trash"
MOVE_RECEIPT = ".sp-chat-move.json"
WROTE_DURING = "the agent wrote during the move; stop it and try again"
EFFECTS = (
    "all of the chat's past minutes and tokens now count to {to} (its home is its origin until step 8)",
    "its session ids change: their seed is project|agent|start",
    "commit ownership for its turns moves to {to}'s chats",
    "pins and marks point at agent#turn, which does not change",
    # The hook builds its folder from the folder the agent runs in
    # (capture.py TurnCapture). A hook started after the move can create
    # another chat folder at the old location.
    "close the agent first; if it is started again from the old folder, it starts a new chat folder there",
    # POSIX: a file opened before the rename keeps its handle on the
    # original, which went to the trash; the look before the rename cannot
    # see a write that comes after it.
    "a write the agent makes during the move can land in the trash, not at {to}: "
    "a file it opened before the move keeps writing into the original; close the agent first",
)


class MoveRefused(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _files(folder: Path) -> list[Path]:
    """The chat's files, lock sidecars aside (taking a lock makes one)."""
    return sorted(p for p in folder.rglob("*") if p.is_file() and p.name != MOVE_RECEIPT and not p.name.endswith(".lock"))


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fingerprint(folder: Path) -> dict[str, tuple[int, int, str]]:
    """Every file: (size, mtime_ns, sha256), by its path inside the folder."""
    out = {}
    for p in _files(folder):
        st = p.stat()
        out[p.relative_to(folder).as_posix()] = (st.st_size, st.st_mtime_ns, _sha(p))
    return out


def turns_of(folder: Path) -> dict[str, int]:
    """The turns three ways: chat.md's headers, turns.jsonl's lines, meta's count."""
    def count(name: str, test) -> int:
        try:
            with open(folder / name, encoding="utf-8", errors="replace") as fh:
                return sum(1 for line in fh if test(line))
        except FileNotFoundError:
            return 0
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        n = int(meta.get("message_count") or 0) if isinstance(meta, dict) else 0
    except (OSError, ValueError):
        n = 0
    return {
        "chat_md_turns": count("chat.md", lambda s: s.startswith("## Turn")),
        "turns_jsonl_lines": count("turns.jsonl", lambda s: bool(s.strip())),
        "message_count": n,
    }


def _code(root: Path, to: str) -> None:
    """``to`` is one project code that exists: one folder name under
    ``projects/``, never a path (``ALPHA/chats/../../ALPHA`` once made
    abandon take an agent's only chat folder to the trash)."""
    if not chatstore.is_code(to) or to not in memberships.existing_codes(root):
        shown = " ".join(to.split())[:80]
        raise MoveRefused(404, f"no project «{shown}»: «to» names one project by its code")


def _same(a: Path, b: Path) -> bool:
    """The same folder on disk, however the two paths are spelled."""
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def _check(root: Path, agent: str, to: str) -> tuple[str, Path]:
    """The checks of step 1 that need no lock of the chat: the agent's one
    origin folder, the target a member project, nothing at the target."""
    chats = memberships.chats_on_disk(root, agent)
    if not chats:
        raise MoveRefused(404, f"agent not found: {agent}")
    if any(meta.get("helper") is True for _o, _f, meta in chats):
        raise MoveRefused(409, f"{agent} is a helper chat: it goes where its parent goes")
    if len(chats) > 1:
        where = ", ".join(sorted(o for o, _f, _m in chats))
        target = chatstore.folder(root, to, agent)
        others = [f for _o, f, _m in chats if not _same(f, target)]
        if to in {o for o, _f, _m in chats} and len(others) == 1:
            raise MoveRefused(409, _stopped(agent, to, others[0], target))
        if to in {o for o, _f, _m in chats}:
            raise MoveRefused(409, f"{agent} has a folder in {to} already")
        raise MoveRefused(409, f"{agent} has chat folders in {where}: move one chat folder at a time")
    origin, folder, meta = chats[0]
    if to == origin:
        raise MoveRefused(409, f"{to} is the origin of {agent}: its chat is there already")
    rows, cut = memberships.read_ledger(root)
    fold = mf.fold([r for r in rows if r.get("agent_id") == agent], memberships.existing_codes(root),
                   {agent: (origin,)}, cut)
    if to not in fold.joined(agent):
        raise MoveRefused(409, f"{agent} is not a member of {to}: a chat moves only to one of its projects")
    if chatstore.folder(root, to, agent).exists() or chatstore.folder(root, to, agent).is_symlink():
        raise MoveRefused(409, f"{to} has a folder for {agent} already")
    _check_quiet(agent, folder, meta)
    return origin, folder


def _check_quiet(agent: str, folder: Path, meta: dict[str, Any]) -> None:
    if meta.get("pending_turn") is not None:
        raise MoveRefused(409, f"{agent} has a turn open: stop it and try again")
    if hookshared.has_pending_spool(folder) is not False:
        raise MoveRefused(409, f"{agent} has pending captured turns: wait a moment and try again")
    newest = max((p.stat().st_mtime for p in _files(folder)), default=0.0)
    if time.time() - newest < QUIET_S:
        raise MoveRefused(409, f"{agent} wrote in the last {QUIET_S} s: stop it and try again")


def _trash(folder: Path, dest: Path) -> None:
    """Step 8: the original into the trash, never deleted."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    marker = dest.with_name(dest.name + ".unfinished")
    marker.touch()
    # One rename (the trash is on the data root's volume). Never shutil.move:
    # its fallback copies then deletes, and a delete that fails half way
    # (Windows, a file held open) leaves a half-deleted chat.
    try:
        os.rename(folder, dest)
    except OSError:
        if os.path.lexists(folder) and not os.path.lexists(dest):
            marker.unlink(missing_ok=True)
        raise


def _both(folder: Path, target: Path) -> str:
    return f"the chat is at {target}; the original is left whole at {folder}"


def _starts_with(whole: Path, part: Path) -> bool:
    """``whole``'s bytes begin with all of ``part``'s."""
    try:
        with open(whole, "rb") as a, open(part, "rb") as b:
            while chunk := b.read(1 << 20):
                if a.read(len(chunk)) != chunk:
                    return False
    except OSError:
        return False
    return True


def _meta_but_project(folder: Path) -> object:
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(meta, dict):
        meta.pop("project", None)
    return meta


_EPHEMERAL_MEMORY_FILES = frozenset({"memory/reminder_state.json", "memory/auto_fork.json"})
_PENDING_MEMORY_REL = "memory/.pending_write.json"


def _hold_chat_locks(held: ExitStack, folder: Path, agent: str, *, where: str = "") -> None:
    """Acquire all non-blocking chat locks (including ``memory/state.lock`` when ``memory/`` exists)."""
    suffix = f" in {where}" if where else ""
    tail = " there" if where else ""
    for name in LOCKED_FILES:
        try:
            held.enter_context(acquire_flock(folder / f"{name}.lock", mode="a", timeout_s=0))
        except FileSafetyError:
            raise MoveRefused(409, f"a hook holds the {name} lock of {agent}{suffix}: "
                                   f"the agent is running{tail}") from None
    mem_dir = folder / "memory"
    if mem_dir.is_dir() and not mem_dir.is_symlink():
        for mem_lock_name in ("state.lock", "restore.lock", "auto_fork.lock"):
            try:
                held.enter_context(acquire_flock(mem_dir / mem_lock_name, mode="a", timeout_s=0))
            except FileSafetyError:
                raise MoveRefused(409, f"a hook holds the memory/{mem_lock_name.removesuffix('.lock')} lock of {agent}{suffix}: "
                                       f"the agent is running{tail}") from None


def _hold_lineage(held: ExitStack, root: Path, agent: str) -> None:
    """Never hold the root graph lock together with memory/state.lock."""
    if hookshared.lock_path(root / memory_lineage.LINEAGE_LOCK_STEM).is_symlink():
        raise MoveRefused(409, "invalid lineage lock")
    try:
        held.enter_context(memory_lineage.lineage_lock(root, timeout_s=0))
    except memory_lineage.LineageRefused:
        raise MoveRefused(409, f"a hook holds the .lineage lock of {agent}: the agent is running") from None


def _bytes_equal(a: Path, b: Path) -> bool:
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        return _sha(a) == _sha(b)
    except OSError:
        return False


def _read_json_obj(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _effective_memory_doc(folder: Path, rel: str) -> dict[str, Any] | None:
    pending_path = folder / _PENDING_MEMORY_REL
    if pending_path.exists():
        pending = _read_json_obj(pending_path)
        if pending is None:
            return None
        pair = chatmarkup_core.pending_memory_pair_consistent(pending)
        if pair is None:
            return None
        if rel == "memory/topics.json":
            return pair[0]
        if rel == "memory/fragments.json":
            return pair[1]
    return _read_json_obj(folder / rel)


def _topics_or_frags_doc_holds(
    m_doc: dict[str, Any] | None,
    c_doc: dict[str, Any] | None,
    *,
    is_topics: bool,
) -> bool:
    """Strict snapshot-less superset check: no reliance on ``updated_at`` timestamps.

    Existing fragments in ``c_doc`` must match ``m_doc`` identically (``mx == x``); existing topics
    may only grow their ``tasks`` / ``cores`` union from newly added fragments while preserving ``created_at``.
    """
    if c_doc is None:
        return False
    if m_doc is None:
        return not bool(c_doc)
    c_seq = c_doc.get("seq")
    m_seq = m_doc.get("seq")
    if isinstance(c_seq, int) and not isinstance(c_seq, bool):
        if not (isinstance(m_seq, int) and not isinstance(m_seq, bool)) or m_seq < c_seq:
            return False
    c_skip = {x for x in (c_doc.get("skipped_turns") or []) if isinstance(x, int) and not isinstance(x, bool)}
    m_skip = {x for x in (m_doc.get("skipped_turns") or []) if isinstance(x, int) and not isinstance(x, bool)}
    if not (c_skip <= m_skip):
        return False
    c_receipts = c_doc.get("receipts")
    if c_receipts is not None:
        if not isinstance(c_receipts, dict):
            return False
        m_receipts = m_doc.get("receipts") if isinstance(m_doc.get("receipts"), dict) else {}
        for rk, rv in c_receipts.items():
            if rk not in m_receipts or m_receipts[rk] != rv:
                return False
    m_raw = m_doc.get("items") if "items" in m_doc else []
    c_raw = c_doc.get("items") if "items" in c_doc else []
    if not isinstance(m_raw, list) or not isinstance(c_raw, list):
        return False
    m_items = {str(x.get("id")): x for x in m_raw if isinstance(x, dict) and x.get("id")}
    topic_mutable = {"tasks", "cores", "updated_at"}
    for x in c_raw:
        if not isinstance(x, dict) or not x.get("id"):
            return False
        cid = str(x["id"])
        if cid not in m_items:
            return False
        mx = m_items[cid]
        if mx == x:
            continue
        if not is_topics:
            # Without a verified `.sp-chat-move.json` copy snapshot, any difference on an existing
            # fragment (`importance`, `tasks`, `cores`, `turns`, `*_explicit`, etc.) is a potential
            # unmerged edit on `copy` — refuse conservatively!
            return False
        if {k: v for k, v in mx.items() if k not in topic_mutable} != {k: v for k, v in x.items() if k not in topic_mutable}:
            return False
        if not (set(x.get("tasks") or []) <= set(mx.get("tasks") or [])):
            return False
        if not (set(x.get("cores") or []) <= set(mx.get("cores") or [])):
            return False
    return True


def _copy_memory_unmodified_since_receipt(target: Path, copy_files: dict[str, Path]) -> bool:
    """True when ``target`` holds a valid ``.sp-chat-move.json`` proving every ``memory/*`` file in
    ``target`` is byte-for-byte unchanged since it was copied from ``original``."""
    receipt = _target_receipt(target)
    if not isinstance(receipt, dict):
        return False
    rec_copy = receipt.get("copy")
    rec_before = receipt.get("before")
    if not isinstance(rec_copy, dict) or not isinstance(rec_before, dict):
        return False
    snap_mem_rels = {k for k in rec_copy if isinstance(k, str) and k.startswith("memory/")}
    curr_mem_rels = {k for k in copy_files if k.startswith("memory/")}
    if curr_mem_rels != snap_mem_rels:
        return False
    for rel in snap_mem_rels:
        c_entry = rec_copy.get(rel)
        b_entry = rec_before.get(rel)
        if not (isinstance(c_entry, list) and len(c_entry) == 2 and isinstance(b_entry, list) and len(b_entry) == 3):
            return False
        # At snapshot time, copy and before had identical (size, sha256) for every memory file.
        if (c_entry[0], c_entry[1]) != (b_entry[0], b_entry[2]):
            return False
        p = copy_files[rel]
        try:
            st = p.stat()
            if (st.st_size, _sha(p)) != (c_entry[0], c_entry[1]):
                return False
        except OSError:
            return False
    return True


def _memory_original_holds_copy(rel: str, original: Path, target: Path) -> bool:
    """True when ``original`` holds everything ``target`` holds for a ``memory/*.json`` file."""
    mine_path = original / rel
    copy_path = target / rel
    if rel in _EPHEMERAL_MEMORY_FILES:
        return True
    if mine_path.is_file() and _bytes_equal(mine_path, copy_path):
        return True

    if rel == _PENDING_MEMORY_REL:
        c_pending = _read_json_obj(copy_path)
        if c_pending is None:
            return False
        c_topics = c_pending.get("topics") if isinstance(c_pending.get("topics"), dict) else None
        c_frags = c_pending.get("fragments") if isinstance(c_pending.get("fragments"), dict) else None
        return (
            _topics_or_frags_doc_holds(_effective_memory_doc(original, "memory/topics.json"), c_topics, is_topics=True)
            and _topics_or_frags_doc_holds(_effective_memory_doc(original, "memory/fragments.json"), c_frags, is_topics=False)
        )

    if rel in ("memory/topics.json", "memory/fragments.json"):
        return _topics_or_frags_doc_holds(
            _effective_memory_doc(original, rel),
            _effective_memory_doc(target, rel),
            is_topics=(rel == "memory/topics.json"),
        )

    if rel == "memory/turn_incoming.json":
        m_doc = _read_json_obj(mine_path)
        c_doc = _read_json_obj(copy_path)
        if m_doc is None or c_doc is None:
            return False
        m_bt = m_doc.get("by_turn") if isinstance(m_doc.get("by_turn"), dict) else {}
        c_bt = c_doc.get("by_turn") if isinstance(c_doc.get("by_turn"), dict) else {}
        for tk, c_ids in c_bt.items():
            if not isinstance(c_ids, list):
                return False
            raw_m_ids = m_bt.get(tk)
            m_ids: list[Any] = raw_m_ids if isinstance(raw_m_ids, list) else []
            if not (set(c_ids) <= set(m_ids)):
                return False
        return True

    if rel == "memory/markup.json":
        m_doc = _read_json_obj(mine_path)
        c_doc = _read_json_obj(copy_path)
        if m_doc is None or c_doc is None:
            return False
        m_turns = m_doc.get("by_turn")
        c_turns = c_doc.get("by_turn")
        if not isinstance(m_turns, dict) or not isinstance(c_turns, dict):
            return False
        for tk, c_entry in c_turns.items():
            if tk not in m_turns or m_turns[tk] != c_entry:
                return False
        return True

    if rel == "memory/lineage.json":
        m_doc = _read_json_obj(mine_path)
        c_doc = _read_json_obj(copy_path)
        if m_doc is None or c_doc is None:
            return False
        m_snap = m_doc.get("snapshot_id")
        c_snap = c_doc.get("snapshot_id")
        if not (isinstance(m_snap, int) and not isinstance(m_snap, bool) and isinstance(c_snap, int) and not isinstance(c_snap, bool)):
            return False
        if m_snap < c_snap:
            return False
        m_inh = m_doc.get("inherited_from")
        c_inh = c_doc.get("inherited_from")
        m_sup = m_doc.get("suppressed_auto_forks")
        c_sup = c_doc.get("suppressed_auto_forks")
        if not (isinstance(m_inh, list) and isinstance(c_inh, list) and isinstance(m_sup, list) and isinstance(c_sup, list)):
            return False
        if not all(isinstance(x, str) for x in (*m_sup, *c_sup)):
            return False
        if not (set(c_sup) <= set(m_sup)):
            return False
        return all(item in m_inh for item in c_inh)

    if rel == "memory/pending_restore.json":
        m_doc = _read_json_obj(mine_path)
        c_doc = _read_json_obj(copy_path)
        if m_doc is None or c_doc is None:
            return False
        m_deliv = m_doc.get("delivered_boundaries")
        c_deliv = c_doc.get("delivered_boundaries")
        m_pend = m_doc.get("pending")
        c_pend = c_doc.get("pending")
        if not (isinstance(m_deliv, list) and isinstance(c_deliv, list) and isinstance(m_pend, list) and isinstance(c_pend, list)):
            return False

        def _extract_dks(items: list[Any]) -> set[tuple[str, str]] | None:
            out: set[tuple[str, str]] = set()
            for item in items:
                if not isinstance(item, dict):
                    return None
                dk = item.get("delivery_key")
                if not (isinstance(dk, list) and len(dk) == 2 and all(isinstance(x, str) and x for x in dk)):
                    return None
                out.add((dk[0], dk[1]))
            return out

        m_deliv_keys = _extract_dks(m_deliv)
        c_deliv_keys = _extract_dks(c_deliv)
        m_pend_keys = _extract_dks(m_pend)
        c_pend_keys = _extract_dks(c_pend)
        if m_deliv_keys is None or c_deliv_keys is None or m_pend_keys is None or c_pend_keys is None:
            return False
        return (c_deliv_keys <= m_deliv_keys) and (c_pend_keys <= (m_pend_keys | m_deliv_keys))

    return False


def newer(original: Path, target: Path) -> str:
    """Which of the two folders a stopped move left holds the later writes:
    ``same``, ``original`` (it holds all the copy holds, and more) or
    ``target`` (the copy holds a write the original lacks). A chat's files
    are appended to, so a file of the copy is held by the original when the
    original's begins with it; meta.json, which the copy rewrote, counts
    only for ``same``, without its ``project``; rewritten ``memory/*.json``
    files are compared structurally."""
    mine = {p.relative_to(original).as_posix(): p for p in _files(original)}
    copy = {p.relative_to(target).as_posix(): p for p in _files(target)}
    copy_mem_unmodified = _copy_memory_unmodified_since_receipt(target, copy)
    for rel, p in copy.items():
        if rel == "meta.json":
            continue
        if rel.startswith("memory/"):
            if copy_mem_unmodified and (
                rel in mine
                or (rel == _PENDING_MEMORY_REL and "memory/topics.json" in mine and "memory/fragments.json" in mine)
            ):
                continue
            if not _memory_original_holds_copy(rel, original, target):
                return "target"
            continue
        if rel not in mine:
            return "target"
        if not _starts_with(mine[rel], p):
            return "target"
    same = (
        set(mine) == set(copy)
        and _meta_but_project(original) == _meta_but_project(target)
        and all(
            rel == "meta.json"
            or (_bytes_equal(mine[rel], p) if rel.startswith("memory/") else mine[rel].stat().st_size == p.stat().st_size)
            for rel, p in copy.items()
        )
    )
    return "same" if same else "original"


def _abandon_then(agent: str, to: str) -> str:
    return (f"abandon the copy (POST /api/agents/{agent}/move-chat/abandon {{\"to\": \"{to}\"}}), "
            "then move it again")


def _stopped(agent: str, to: str, original: Path, target: Path) -> str:
    """The refusal of a move that finds the folders a stopped move left."""
    head = f"{agent} has a folder in {to} already: a move stopped before the original went to the trash"
    which = newer(original, target)
    if which == "target":
        return (f"{head}, and the copy at {target} holds writes the original at {original} lacks: "
                "compare the two by hand before deleting either")
    state = ("the two hold the same chat" if which == "same"
             else "the original is newer (it holds writes the copy lacks)")
    return f"{head}; {state} (the original at {original}, the copy at {target}): {_abandon_then(agent, to)}"


def abandon(root: str | Path, agent: str, to: str) -> dict[str, Any]:
    """Undo a stopped move: the copy at ``to`` (and a ``.incoming`` one)
    goes to the trash by one rename, when the original is there and holds
    all the copy holds. Under the ledger's lock; the copy's locks are tried
    without waiting (a hook writing there is an agent running there), then
    released before the rename. Raises ``MoveRefused`` in one line, having
    written nothing."""
    from . import backup

    root = Path(root)
    with backup.BUSY, memberships.locked(root):
        _code(root, to)
        chats = memberships.chats_on_disk(root, agent)
        if not chats:
            raise MoveRefused(404, f"agent not found: {agent}")
        target = chatstore.folder(root, to, agent)
        incoming = chatstore.incoming(root, to, agent)
        if not (target.is_dir() or incoming.is_dir()):
            raise MoveRefused(409, f"{to} holds no copy of {agent}'s chat to abandon")
        others = [f for _o, f, _m in chats if not _same(f, target)]
        if not others:
            raise MoveRefused(409, f"the folder of {agent} in {to} is the only folder of its chat: "
                                   "it is the chat, not a copy; nothing was removed")
        if len(others) > 1:
            where = ", ".join(str(f) for f in others)
            raise MoveRefused(409, f"{agent} has chat folders at {where}: abandon needs one original")
        original = others[0]
        if target.is_dir():
            with ExitStack() as held:
                _hold_chat_locks(held, target, agent, where=to)
                if newer(original, target) == "target":
                    raise MoveRefused(409, f"the copy at {target} holds writes the original at {original} "
                                           "lacks: compare the two by hand; nothing was removed")
        with ExitStack() as graph:
            _hold_lineage(graph, root, agent)
            if target.is_dir() and newer(original, target) == "target":
                raise MoveRefused(409, "the copy changed during abandon")
            dest = root / TRASH_DIR / f"abandon-{agent}-{datetime.now():%Y%m%d-%H%M%S}"
            dest.mkdir(parents=True, exist_ok=True)
            gone: list[str] = []
            for copy in (target, incoming):
                if not copy.is_dir():
                    continue
                try:
                    os.rename(copy, dest / copy.name)   # one rename, never a copy and a delete
                except OSError as e:
                    if not gone:
                        try:
                            dest.rmdir()
                        except OSError:
                            pass
                    moved = f"{gone[0]} is in {dest}; " if gone else "nothing was removed; "
                    raise MoveRefused(500, f"the copy at {copy} could not go to the trash ({e.strerror or e}): "
                                           f"{moved}the original at {original} is untouched") from None
                gone.append(str(copy))
        pending = _move_request(root, agent)
        if pending.exists():
            receipt = safe_read_json(pending)
            if isinstance(receipt, dict) and receipt.get("to") == to:
                trash = _receipt_trash(root, agent, receipt)
                if not trash.exists():
                    pending.unlink()
                    trash.with_name(trash.name + ".unfinished").unlink(missing_ok=True)
    return {"agent_id": agent, "to": to, "original": str(original), "trash": str(dest), "removed": gone}


def move(root: str | Path, agent: str, to: str) -> dict[str, Any]:
    """Move the agent's chat folder to ``to``; raise ``MoveRefused`` with a
    one-line reason when it may not, leaving everything as it was."""
    from . import backup

    root = Path(root)
    with backup.BUSY, memberships.locked(root):
        _code(root, to)
        try:
            pending = _move_request(root, agent)
            recovered: dict[str, Any] | None = None

            def recover(receipt: dict) -> None:
                nonlocal recovered
                _receipt_trash(root, agent, receipt)
                target = chatstore.folder(root, receipt["to"], agent)
                original = chatstore.folder(root, receipt["from"], agent)
                if not target.exists() and original.is_dir():
                    # Only the incoming copy was staged. The original is still live.
                    return
                if receipt["to"] != to:
                    raise MoveRefused(409, f"the move to {receipt['to']} is unfinished; retry that move first")
                recovered = _finish_published_move(root, agent, receipt)

            with hookshared.write_receipt(
                pending, persist=_persist_move, recover=recover,
                cleanup_error=lambda exc: log.warning("could not remove a committed move receipt"),
            ) as prepare:
                if recovered is not None:
                    return recovered
                target = chatstore.folder(root, to, agent)
                receipt = _target_receipt(target)
                if receipt and receipt.get("agent") == agent and receipt.get("to") == to:
                    rows, _ = memberships.read_ledger(root)
                    last_move = next((r for r in reversed(rows) if r["agent_id"] == agent and r["op"] == "moved"), None)
                    if last_move and last_move["id"] == receipt["move_id"]:
                        return _finish_published_move(root, agent, receipt)
                return _move(root, agent, to, prepare)
        except (MoveRefused, memberships.LedgerUnreadable):
            raise
        except Exception as e:  # noqa: BLE001 - tk_12279f82: say where the chat, a copy and the trash are
            raise MoveRefused(500, _failed(root, agent, to, e)) from e


def _failed(root: Path, agent: str, to: str, e: BaseException) -> str:
    """The line of a move stopped by an error that is not a refusal, read
    from the disk: where the original is, any copy, what is in the trash."""
    why = " ".join(f"{type(e).__name__}: {getattr(e, 'detail', None) or e}".split())
    target = chatstore.folder(root, to, agent)
    incoming = chatstore.incoming(root, to, agent)
    try:
        originals = [f for _p, f in chatstore.folders_of(root, agent) if not _same(f, target)]
    except OSError:
        originals = []
    copies = [p for p in (target, incoming) if p.is_dir()]
    if originals:
        said = [f"the original is whole at {originals[0]}, nothing of it went to the trash"]
    else:
        trashed = sorted((root / TRASH_DIR).glob(f"move-{agent}-*"))
        said = [f"the original is in the trash at {trashed[-1]}" if trashed
                else "the original is neither at its origin nor in the trash"]
    if copies:
        said.append("a copy is left at " + " and ".join(str(p) for p in copies))
    if originals and target.is_dir():
        said.append(_abandon_then(agent, to))
    elif originals and incoming.is_dir():
        said.append("the next move replaces that copy")
    return f"the move of {agent} to {to} failed ({why}): " + "; ".join(said)


def _row_landed(root: Path, agent: str, to: str, value: str) -> bool | None:
    """The agent's last ledger row is this move's ``moved`` row; None when
    the ledger cannot be read."""
    try:
        rows, _cut = memberships.read_ledger(root)
    except Exception:  # noqa: BLE001 - said as unknown instead
        return None
    mine = [r for r in rows if r.get("agent_id") == agent]
    return bool(mine) and (mine[-1].get("op"), mine[-1].get("project"), mine[-1].get("value")) == (
        "moved", to, value)


def _receipt_trash(root: Path, agent: str, receipt: dict) -> Path:
    name = receipt["trash"]
    if (receipt.get("agent") != agent or Path(name).name != name or not name.startswith(f"move-{agent}-")
            or not chatstore.is_code(receipt["from"]) or not chatstore.is_code(receipt["to"])):
        raise MoveRefused(409, "the unfinished move has an invalid source or trash path")
    trashed = root / TRASH_DIR / name
    if trashed.parent.is_symlink() or trashed.is_symlink():
        raise MoveRefused(409, f"the unfinished move's original is a symlink at {trashed}")
    return trashed


def _persist_move(path: Path, receipt: dict) -> None:
    atomic_write(path, json.dumps(receipt, ensure_ascii=True) + "\n", mode=0o600)


def _move_request(root: Path, agent: str) -> Path:
    key = hashlib.sha256(agent.encode()).hexdigest()
    return root / "write_requests" / "chat_move" / f"{key}.json"


def _target_receipt(target: Path) -> dict | None:
    path = target / MOVE_RECEIPT
    if target.is_symlink() or path.is_symlink():
        return None
    try:
        value = safe_read_json(path)
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and value.get("version") == 1 else None


def _move(root: Path, agent: str, to: str, prepare: Callable[[dict], None]) -> dict[str, Any]:
    """Steps 1-9 of ``move``, under the ledger's lock."""
    receipt = _copy_in(root, agent, to, prepare)
    return _finish_published_move(root, agent, receipt)


def _finish_published_move(root: Path, agent: str, receipt: dict) -> dict[str, Any]:
    trashed = _receipt_trash(root, agent, receipt)
    folder = chatstore.folder(root, receipt["from"], agent)
    to = receipt["to"]
    target = chatstore.folder(root, to, agent)
    if _target_receipt(target) != receipt:
        raise MoveRefused(409, f"the move's prepared destination could not be verified at {target}")
    if not trashed.is_dir():
        if not folder.is_dir() or folder.is_symlink():
            rows, _ = memberships.read_ledger(root)
            if any(r["id"] == receipt["move_id"] and r["agent_id"] == agent and r["op"] == "moved"
                   for r in rows):
                return _finish_move(root, agent, receipt, trashed)
            raise MoveRefused(409, f"the unfinished move's original is missing from {trashed}")
        before = {key: tuple(value) for key, value in receipt["before"].items()}
        after = {key: tuple(value) for key, value in receipt["copy"].items()}
        # Release inner file handles before a directory rename on Windows.
        with ExitStack() as held:
            _hold_chat_locks(held, folder, agent)
            if fingerprint(folder) != before or fingerprint_bytes(target) != after:
                raise MoveRefused(409, _stopped(agent, to, folder, target))
        try:
            # Keep graph writers out from the final verification through rename.
            with ExitStack() as graph:
                _hold_lineage(graph, root, agent)
                if fingerprint(folder) != before or fingerprint_bytes(target) != after:
                    raise MoveRefused(409, _stopped(agent, to, folder, target))
                _trash(folder, trashed)
        except OSError as e:
            if not (folder.exists() or folder.is_symlink()):
                raise MoveRefused(500, _failed(root, agent, to, e)) from e
            raise MoveRefused(500, f"the original could not go to the trash ({e.strerror or e}): "
                                   f"{_both(folder, target)}; the two hold the same chat: close what holds "
                                   f"the original open, {_abandon_then(agent, to)}") from None
    return _finish_move(root, agent, receipt, trashed)


def _finish_move(root: Path, agent: str, receipt: dict, trashed: Path) -> dict[str, Any]:
    origin, to, before, turns = (receipt[key] for key in ("from", "to", "before", "turns"))
    target = chatstore.folder(root, to, agent)
    if target.is_symlink() or not target.is_dir():
        raise MoveRefused(409, f"the unfinished move's destination is missing or invalid at {target}")
    warning = ""
    kept = f"{TRASH_DIR}/{trashed.name}/, not in {target.relative_to(root).as_posix()}"
    value = f"{mf.MOVED_FROM}{origin}"
    try:
        rows, _ = memberships.read_ledger(root)
        row = next((r for r in rows if r["id"] == receipt["move_id"]), None)
        if row is not None and (row["agent_id"], row["op"], row["project"]) != (agent, "moved", to):
            raise MoveRefused(409, "the recorded move ID belongs to another membership event")
        if row is None:
            try:
                if fingerprint_bytes(trashed) != fingerprint_bytes_of(before):
                    warning = f"a write reached the original after the copy; it is kept in {kept}"
            except OSError as e:
                warning = (f"the original in the trash could not be compared with the copy ({e.strerror or e}); "
                           f"a write made during the move may be kept in {kept}")
            if warning:
                value += f"{mf.MOVED_NOTE}{warning}"
            row = memberships.write(root, agent, "moved", to, value, held=True, row_id=receipt["move_id"])
        else:
            warning = row["value"].partition(mf.MOVED_NOTE)[2]
    except Exception as e:  # noqa: BLE001 - the move is done on disk: say where everything is
        why = " ".join(f"{type(e).__name__}: {getattr(e, 'detail', None) or e}".split())
        landed = _row_landed(root, agent, to, value)   # an append can write its row and still raise
        row_said = ("the moved row was written, but its write reported an error" if landed
                    else "the moved row could not be written" if landed is False
                    else "the moved row may not have been written (the ledger cannot be read back)")
        raise MoveRefused(500, f"the chat is at {target} and the original in the trash at {trashed}, but "
                               f"{row_said} ({why}); the membership reads the "
                               "move from the chat's place" + (f"; {warning}" if warning else "")) from None
    try:
        trashed.with_name(trashed.name + ".unfinished").unlink(missing_ok=True)
    except OSError:
        log.warning("could not remove a committed move's trash marker")
    from . import memory_index

    memory_index.invalidate_chat(root, agent_id=agent)
    memory_index.bump_access_epoch(root)
    out: dict[str, Any] = {
        "agent_id": agent, "from": origin, "to": to, "folder": str(target), "trash": str(trashed),
        "turns": turns, "files": len(before), "row": row,
        "effects": [e.format(to=to) for e in EFFECTS],
    }
    if warning:
        out["warning"] = warning
    if not trashed.is_dir():
        out["trash_available"] = False
    return out


def _copy_in(root: Path, agent: str, to: str, prepare: Callable[[dict], None]) -> dict:
    """Steps 1-7 under the chat's locks, released on return; the caller
    holds the ledger's lock. Publish a verified copy with its receipt."""
    with ExitStack() as held:
        origin, folder = _check(root, agent, to)
        # A preflight refusal must not create a sidecar. Finalization
        # always takes the graph lock, even if it did not exist here.
        probe = hookshared.lock_path(root / memory_lineage.LINEAGE_LOCK_STEM)
        if probe.exists() or probe.is_symlink():
            with ExitStack() as graph:
                _hold_lineage(graph, root, agent)
        _hold_chat_locks(held, folder, agent)
        # A hook may have written and released its lock since preflight.
        try:
            meta = safe_read_json(folder / "meta.json")
        except (OSError, ValueError, RecursionError) as exc:
            raise MoveRefused(409, f"cannot read chat metadata for {agent}") from exc
        if not isinstance(meta, dict):
            raise MoveRefused(409, f"cannot read chat metadata for {agent}")
        _check_quiet(agent, folder, meta)
        before = fingerprint(folder)
        copy = chatstore.incoming(root, to, agent)
        if copy.exists():
            shutil.rmtree(copy)  # a move that died before its rename
        made = [p for p in (copy.parent.parent, copy.parent) if not p.exists()]
        copy.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copytree(folder, copy, symlinks=True)
            # Step 5 before step 4: a chat that changed under the copy is the
            # agent writing, not a bad copy.
            if fingerprint(folder) != before:
                raise MoveRefused(409, WROTE_DURING)
            if fingerprint_bytes(copy) != fingerprint_bytes_of(before) or turns_of(copy) != turns_of(folder):
                raise MoveRefused(500, "the copy does not match the chat; nothing was moved")
            meta_path = copy / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["project"] = to
            atomic_write_json(meta_path, meta)
            if fingerprint(folder) != before:
                raise MoveRefused(409, WROTE_DURING)
        except BaseException:
            shutil.rmtree(copy, ignore_errors=True)
            for p in reversed(made):  # a refusal leaves no folder behind either
                try:
                    p.rmdir()
                except OSError:
                    pass
            raise
        move_id = memberships.new_row(agent, "moved", to, f"{mf.MOVED_FROM}{origin}")["id"]
        trash = f"move-{agent}-{move_id}-{datetime.now():%Y%m%d-%H%M%S}"
        receipt = {"version": 1, "move_id": move_id, "agent": agent, "from": origin, "to": to,
                   "trash": trash, "turns": turns_of(copy), "before": {k: list(v) for k, v in before.items()},
                   "copy": {k: list(v) for k, v in fingerprint_bytes(copy).items()}}
        # The receipt in the copy becomes visible in the same rename as its chat.
        _persist_move(copy / MOVE_RECEIPT, receipt)
        prepare(receipt)
        target = chatstore.folder(root, to, agent)
        copy.rename(target)                                   # step 7
    return receipt


def fingerprint_bytes(folder: Path) -> dict[str, tuple[int, str]]:
    """Every file: (size, sha256) — what a copy must match (times differ)."""
    return fingerprint_bytes_of(fingerprint(folder))


def fingerprint_bytes_of(fp: dict[str, tuple[int, int, str]]) -> dict[str, tuple[int, str]]:
    return {k: (v[0], v[2]) for k, v in fp.items()}
