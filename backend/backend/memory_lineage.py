"""Chat inheritance lineage storage, root DAG serialization, and frozen subgraph cutoff resolution.

Standard library only and no relative imports (audit rule P13): capture hooks may load
this module directly by file path, while the backend imports ``backend.memory_lineage``.

Lineage of a chat lives strictly inside its own folder (``memory/lineage.json``); ancestor
folders are never opened for writing. Graph mutations serialize under the single root lock
``<data_root>/.lineage.lock`` via ``hookshared.locked(Path(data_root) / '.lineage')`` (never
nesting per-chat ``memory/state.lock`` inside ``.lineage.lock`` or vice versa, and never
unlinking lockfiles). Pure reads and cutoff resolution are P10-pure: zero directories,
files, or lockfiles created.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager, nullcontext
from datetime import datetime
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Iterator


def _load_sibling(mod_key: str, filename: str) -> Any:
    existing = sys.modules.get(f"backend.{mod_key}") or sys.modules.get(f"sp_{mod_key}")
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(f"sp_{mod_key}", Path(__file__).with_name(filename))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"sp_{mod_key}"] = mod
    spec.loader.exec_module(mod)
    return mod


hookshared = _load_sibling("hookshared", "hookshared.py")
chatstore = _load_sibling("chatstore", "chatstore.py")
mf = _load_sibling("membership_fold", "membership_fold.py")
chatmarkup_core = _load_sibling("chatmarkup_core", "chatmarkup_core.py")

log = logging.getLogger(__name__)

LINEAGE_FILENAME = "lineage.json"
LINEAGE_LOCK_STEM = ".lineage"
LINEAGE_LOCK_FILENAME = ".lineage.lock"
WILDCARD_SUPPRESS = "*"
VALID_SOURCES: frozenset[str] = frozenset({"command", "auto_fork", "ui"})

LINEAGE_LOCK_TIMEOUT_S = 5.0
READ_MAX_ATTEMPTS = 2
MAX_AGENT_ID_CHARS = 80
MAX_COMMAND_KEY_CHARS = 160

_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


class LineageRefused(ValueError):
    """Validation, storage, or lock-contention refusal leaving disk untouched."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


def _now_iso_second() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def default_lineage_doc() -> dict[str, Any]:
    """Fresh lineage document shape when ``lineage.json`` does not exist yet."""
    return {
        "snapshot_id": 0,
        "inherited_from": [],
        "suppressed_auto_forks": [],
    }


def _validate_agent_id(raw: Any, *, label: str = "chat") -> str:
    if not isinstance(raw, str):
        raise LineageRefused(f"{label} must be an agent ID string")
    aid = raw.strip()
    if not aid or len(aid) > MAX_AGENT_ID_CHARS or not _AGENT_ID_RE.fullmatch(aid) or ".." in aid:
        raise LineageRefused(f"invalid {label} ID: {raw!r}")
    return aid


@contextmanager
def lineage_lock(
    data_root: str | os.PathLike[str],
    *,
    timeout_s: float | None = None,
) -> Iterator[None]:
    """Acquire the root lineage DAG lock ``<data_root>/.lineage.lock``.

    Uses ``hookshared.locked(Path(data_root) / '.lineage')`` so hooks and server
    share one stdlib-only lock implementation without relative package imports.
    Never unlinks the lockfile and never nests per-chat ``memory/state.lock``.
    Raises ``LineageRefused(status_code=503)`` when the lock is busy past ``timeout_s``.
    """
    root_dir = Path(data_root)
    root_dir.mkdir(parents=True, exist_ok=True)
    wait_s = LINEAGE_LOCK_TIMEOUT_S if timeout_s is None else timeout_s
    with hookshared.locked(root_dir / LINEAGE_LOCK_STEM, timeout_s=wait_s) as held:
        if not held:
            raise LineageRefused("chat lineage graph is busy; retry in a moment", status_code=503)
        yield


def _validate_frozen_edge(raw_edge: Any, *, path_name: str) -> dict[str, Any]:
    if not isinstance(raw_edge, dict):
        raise chatmarkup_core.MemoryStorageError(f"corrupt frozen_edges entry in {path_name}")
    from_chat = raw_edge.get("from_chat")
    from_snap = raw_edge.get("from_snap")
    to_chat = raw_edge.get("to_chat")
    to_snap = raw_edge.get("to_snap")
    up_to = raw_edge.get("up_to_turn")
    if (
        not isinstance(from_chat, str)
        or not _AGENT_ID_RE.fullmatch(from_chat)
        or isinstance(from_snap, bool)
        or not isinstance(from_snap, int)
        or from_snap < 0
        or not isinstance(to_chat, str)
        or not _AGENT_ID_RE.fullmatch(to_chat)
        or isinstance(to_snap, bool)
        or not isinstance(to_snap, int)
        or to_snap < 0
        or isinstance(up_to, bool)
        or not isinstance(up_to, int)
        or up_to < 1
    ):
        raise chatmarkup_core.MemoryStorageError(f"invalid frozen_edges schema in {path_name}")
    return {
        "from_chat": from_chat,
        "from_snap": from_snap,
        "to_chat": to_chat,
        "to_snap": to_snap,
        "up_to_turn": up_to,
    }


def _validate_lineage_doc(parsed: Any, *, path_name: str) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        raise chatmarkup_core.MemoryStorageError(f"expected JSON object in {path_name}")
    raw_snap = parsed.get("snapshot_id")
    raw_inh = parsed.get("inherited_from")
    raw_sup = parsed.get("suppressed_auto_forks")
    if (
        isinstance(raw_snap, bool)
        or not isinstance(raw_snap, int)
        or raw_snap < 0
        or not isinstance(raw_inh, list)
        or not isinstance(raw_sup, list)
    ):
        raise chatmarkup_core.MemoryStorageError(f"invalid lineage top-level fields in {path_name}")

    items: list[dict[str, Any]] = []
    seen_chats: set[str] = set()
    for entry in raw_inh:
        if not isinstance(entry, dict):
            raise chatmarkup_core.MemoryStorageError(f"invalid inherited_from item in {path_name}")
        c_id = entry.get("chat")
        up_t = entry.get("up_to_turn")
        src = entry.get("source")
        added_at = entry.get("added_at", "")
        cmd_key = entry.get("command_key")
        raw_edges = entry.get("frozen_edges")
        if (
            not isinstance(c_id, str)
            or not _AGENT_ID_RE.fullmatch(c_id)
            or c_id in seen_chats
            or isinstance(up_t, bool)
            or not isinstance(up_t, int)
            or up_t < 1
            or not isinstance(src, str)
            or src not in VALID_SOURCES
            or not isinstance(added_at, str)
            or (cmd_key is not None and not isinstance(cmd_key, str))
            or not isinstance(raw_edges, list)
        ):
            raise chatmarkup_core.MemoryStorageError(f"corrupt inherited_from entry in {path_name}")
        seen_chats.add(c_id)
        edges = [_validate_frozen_edge(e, path_name=path_name) for e in raw_edges]
        norm_entry: dict[str, Any] = {
            "chat": c_id,
            "up_to_turn": up_t,
            "added_at": added_at,
            "source": src,
            "frozen_edges": edges,
        }
        if cmd_key:
            norm_entry["command_key"] = cmd_key
        items.append(norm_entry)

    suppressed: list[str] = []
    for s in raw_sup:
        if not isinstance(s, str) or not s.strip():
            raise chatmarkup_core.MemoryStorageError(f"invalid suppressed_auto_forks value in {path_name}")
        clean_s = s.strip()
        if clean_s != WILDCARD_SUPPRESS and not _AGENT_ID_RE.fullmatch(clean_s):
            raise chatmarkup_core.MemoryStorageError(f"invalid suppressed_auto_forks chat ID in {path_name}")
        if clean_s not in suppressed:
            suppressed.append(clean_s)

    return {
        "snapshot_id": raw_snap,
        "inherited_from": items,
        "suppressed_auto_forks": suppressed,
    }


def read_lineage_strict(chat_folder: str | os.PathLike[str]) -> dict[str, Any]:
    """Read ``<chat_folder>/memory/lineage.json`` strictly (P10-pure, P17-safe).

    Returns ``default_lineage_doc()`` ONLY when the file does not exist (``FileNotFoundError``).
    Raises ``chatmarkup_core.MemoryStorageError`` on ``OSError``, malformed JSON, or invalid schema.
    """
    lineage_path = Path(chat_folder) / chatmarkup_core.MEMORY_DIRNAME / LINEAGE_FILENAME
    last_err: Exception | None = None
    for attempt in range(READ_MAX_ATTEMPTS):
        try:
            raw = lineage_path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return default_lineage_doc()
        except OSError as exc:
            last_err = exc
            if attempt + 1 < READ_MAX_ATTEMPTS:
                time.sleep(chatmarkup_core.READ_RETRY_DELAY_S)
                continue
            raise chatmarkup_core.MemoryStorageError(f"cannot read {lineage_path.name}: {exc}") from exc
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            last_err = exc
            if attempt + 1 < READ_MAX_ATTEMPTS:
                time.sleep(chatmarkup_core.READ_RETRY_DELAY_S)
                continue
            raise chatmarkup_core.MemoryStorageError(f"corrupt JSON in {lineage_path.name}: {exc}") from exc
        return _validate_lineage_doc(parsed, path_name=lineage_path.name)
    raise chatmarkup_core.MemoryStorageError(f"cannot read {lineage_path.name}: {last_err}")


def _existing_project_codes(root: Path) -> set[str]:
    base = root / chatstore.PROJECTS
    try:
        return {
            p.name
            for p in base.iterdir()
            if p.is_dir() and not p.name.startswith(".") and chatstore.is_code(p.name)
        }
    except OSError:
        return set()


def _is_live_chat_folder(folder: Path) -> bool:
    return (
        folder.is_dir()
        and not folder.is_symlink()
        and ((folder / "chat.md").is_file() or (folder / "meta.json").is_file())
    )


def _all_origins_on_disk(root: Path) -> dict[str, tuple[str, ...]]:
    out: dict[str, list[str]] = {}
    for _proj_dir, agent_id, folder in chatstore.iter_chats(root):
        if folder.is_symlink() or not ((folder / "chat.md").is_file() or (folder / "meta.json").is_file()):
            continue
        code = chatstore.project_of(folder)
        if agent_id and code and code not in out.setdefault(agent_id, []):
            out[agent_id].append(code)
    return {k: tuple(v) for k, v in out.items()}


class MembershipLedger:
    """One request's rows. Visibility and lineage can have different origin sets."""

    def __init__(self, root: Path, *, strict: bool = False) -> None:
        path = Path(mf.path(root))
        self.unreadable = path.is_symlink() and not path.exists()
        try:
            self.rows, self.cut = mf.read(path)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            if strict:
                raise LineageRefused(f"membership ledger cannot be read: {exc}", status_code=409) from exc
            log.warning("membership ledger unreadable during pure lineage read (%s): falling back to origins", exc)
            self.rows, self.cut = [], 0
            self.unreadable = True

    def fold(self, existing: set[str] | None, origins: dict[str, tuple[str, ...]]) -> Any:
        folded = mf.fold(self.rows, existing, origins, self.cut)
        if self.unreadable:
            folded.skips["unreadable"] += 1
        return folded


def _build_membership_fold(
    root: Path,
    *,
    extra_origins: dict[str, tuple[str, ...]] | None = None,
    strict: bool = False,
    ledger: MembershipLedger | None = None,
    known_origins: dict[str, tuple[str, ...]] | None = None,
) -> tuple[Any, set[str]]:
    existing = _existing_project_codes(root)
    origins = _all_origins_on_disk(root) if known_origins is None else dict(known_origins)
    for aid, codes in (extra_origins or {}).items():
        if aid not in origins and codes:
            origins[aid] = codes
    source = ledger or MembershipLedger(root, strict=strict)
    return source.fold(existing or None, origins), existing


class LineageContext:
    """One read operation's membership and validated lineage documents."""

    def __init__(self, root: Path, origins: dict[str, tuple[str, ...]],
                 documents: dict[Path, dict[str, Any]], ledger: MembershipLedger | None = None) -> None:
        self.ledger = ledger
        self.root = root
        self.origins = origins
        self.documents = documents
        self._membership: tuple[Any, set[str]] | None = None
        self._allowed: dict[tuple[str, str], frozenset[str]] = {}

    def membership(self) -> tuple[Any, set[str]]:
        if self._membership is None:
            self._membership = _build_membership_fold(self.root, known_origins=self.origins, ledger=self.ledger)
        return self._membership

    def allowed(self, agent_id: str, home: str = "") -> set[str]:
        aid = _validate_agent_id(agent_id)
        key = aid, home
        if key not in self._allowed:
            fold, existing = self.membership()
            members = set(fold.members(aid))
            if not members and home and chatstore.is_code(home) and (not existing or home in existing):
                members.add(home)
            self._allowed[key] = frozenset(members)
        return set(self._allowed[key])


def allowed_projects_for_chat(
    data_root: str | os.PathLike[str],
    agent_id: str,
    home_project: str = "",
) -> set[str]:
    """P10-pure set of projects ``agent_id`` may inherit from or read across (its active home/origins + joined memberships)."""
    root = Path(data_root)
    aid = _validate_agent_id(agent_id)
    home = (home_project or "").strip()
    extra: dict[str, tuple[str, ...]] = {}
    if home and chatstore.is_code(home):
        extra[aid] = (home,)
    fold, existing = _build_membership_fold(root, extra_origins=extra, strict=False)
    members = set(fold.members(aid))
    if not members and home and chatstore.is_code(home) and (not existing or home in existing):
        members.add(home)
    return members


def _allowed_projects_strict(root: Path, agent_id: str, home_project: str) -> tuple[set[str], Any]:
    home = (home_project or "").strip()
    extra: dict[str, tuple[str, ...]] = {}
    if home and chatstore.is_code(home):
        extra[agent_id] = (home,)
    fold, existing = _build_membership_fold(root, extra_origins=extra, strict=True)
    members = set(fold.members(agent_id))
    if not members and home and chatstore.is_code(home) and (not existing or home in existing):
        members.add(home)
    return members, fold


def _resolve_self_folder(root: Path, self_agent_id: str, self_project: str) -> tuple[str, Path]:
    aid = _validate_agent_id(self_agent_id, label="self_agent_id")
    proj = (self_project or "").strip()
    if proj:
        if not chatstore.is_code(proj):
            raise LineageRefused(f"invalid project code: {proj!r}")
        direct = chatstore.folder(root, proj, aid)
        if direct.is_dir() and not direct.is_symlink():
            return proj, direct
    for found_proj, found_folder in chatstore.folders_of(root, aid):
        if found_folder.is_dir() and not found_folder.is_symlink():
            eff_proj = proj if proj else chatstore.project_of(found_folder) or found_proj
            return eff_proj, found_folder
    raise LineageRefused(f"chat folder not found for {aid}", status_code=404)


def _locate_accessible_chat_folder(
    root: Path,
    target_agent_id: str,
    allowed_projects: set[str],
    fold: Any,
) -> Path | None:
    if not _AGENT_ID_RE.fullmatch(target_agent_id) or not allowed_projects:
        return None
    live_folders: list[tuple[str, Path]] = []
    for _proj_dir, folder in chatstore.folders_of(root, target_agent_id):
        if _is_live_chat_folder(folder):
            live_folders.append((chatstore.project_of(folder), folder))
    if not live_folders:
        return None
    target_members = set(fold.members(target_agent_id))
    if not (target_members & allowed_projects):
        return None
    for f_proj, folder in live_folders:
        if f_proj in allowed_projects:
            return folder
    return live_folders[0][1]


def _max_completed_turn(chat_folder: Path) -> int:
    """Largest completed work turn number in ``chat.md`` (0 when empty or only an open pending turn exists)."""
    meta = chatmarkup_core.read_json_dict(chat_folder / "meta.json")
    pending_raw = meta.get("pending_turn")
    pending_turn_num: int | None = None
    if isinstance(pending_raw, dict):
        pt = pending_raw.get("turn")
        if isinstance(pt, int) and not isinstance(pt, bool):
            pending_turn_num = pt
    elif isinstance(pending_raw, int) and not isinstance(pending_raw, bool):
        pending_turn_num = pending_raw

    turns = chatmarkup_core.parse_chat_turns(chat_folder / "chat.md")
    best = 0
    for t in turns:
        tn = int(t["turn"])
        if tn < 1 or tn == pending_turn_num or not (t.get("user") or t.get("agent")):
            continue
        best = max(best, tn)
    return best


def _any_live_chat_folder(root: Path, agent_id: str) -> Path | None:
    for _proj, folder in chatstore.folders_of(root, agent_id):
        if folder.is_dir() and not folder.is_symlink():
            return folder
    return None


def _outgoing_chats_of_doc(doc: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for item in doc.get("inherited_from") or []:
        if not isinstance(item, dict):
            continue
        cid = item.get("chat")
        if isinstance(cid, str) and cid:
            out.add(cid)
        for edge in item.get("frozen_edges") or []:
            if isinstance(edge, dict):
                tc = edge.get("to_chat")
                if isinstance(tc, str) and tc:
                    out.add(tc)
    return out


def _ensure_acyclic(
    root: Path,
    self_agent_id: str,
    proposed_parent_ids: list[str],
    preloaded_docs: dict[str, dict[str, Any]],
) -> None:
    """Verify under ``.lineage.lock`` that adding ``self_agent_id -> proposed_parent_ids`` creates no cycle."""
    visited: set[str] = set()
    queue: deque[str] = deque()
    for pid in proposed_parent_ids:
        if pid == self_agent_id:
            raise LineageRefused(f"chat {self_agent_id} cannot inherit from itself")
        if pid not in visited:
            visited.add(pid)
            queue.append(pid)

    while queue:
        curr = queue.popleft()
        doc = preloaded_docs.get(curr)
        if doc is None:
            folder = _any_live_chat_folder(root, curr)
            if folder is None:
                doc = default_lineage_doc()
            else:
                try:
                    doc = read_lineage_strict(folder)
                except chatmarkup_core.MemoryStorageError as exc:
                    raise LineageRefused(str(exc), status_code=409) from exc
            preloaded_docs[curr] = doc

        for nxt in _outgoing_chats_of_doc(doc):
            if nxt == self_agent_id:
                raise LineageRefused(
                    f"cycle detected in chat inheritance graph: {self_agent_id} is reachable from {curr}"
                )
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)


def _rebind_kept_entry_root_snap(
    entry: dict[str, Any],
    *,
    self_agent_id: str,
    old_snap: int,
    new_snap: int,
) -> dict[str, Any]:
    """Advance ``from_snap`` on ``self_agent_id``'s direct root edge while keeping the frozen ancestor subgraph intact."""
    updated_edges: list[dict[str, Any]] = []
    for edge in entry.get("frozen_edges") or []:
        ecopy = dict(edge)
        if ecopy.get("from_chat") == self_agent_id and ecopy.get("from_snap") == old_snap:
            ecopy["from_snap"] = new_snap
        updated_edges.append(ecopy)
    out = dict(entry)
    out["frozen_edges"] = updated_edges
    return out


def _build_frozen_edges_for_parent(
    *,
    self_agent_id: str,
    self_new_snap: int,
    parent_id: str,
    up_to_turn: int,
    parent_doc: dict[str, Any],
) -> list[dict[str, Any]]:
    """Freeze ``(self_agent_id, self_new_snap) -> (parent_id, parent_snap)`` plus ``parent_doc``'s reachable frozen edges."""
    parent_snap = int(parent_doc.get("snapshot_id") or 0)
    merged: dict[tuple[str, int, str, int], dict[str, Any]] = {}
    order: list[tuple[str, int, str, int]] = []

    def add_edge(fc: str, fs: int, tc: str, ts: int, ut: int) -> None:
        key = (fc, fs, tc, ts)
        if key not in merged:
            merged[key] = {
                "from_chat": fc,
                "from_snap": fs,
                "to_chat": tc,
                "to_snap": ts,
                "up_to_turn": ut,
            }
            order.append(key)
        elif ut > merged[key]["up_to_turn"]:
            merged[key]["up_to_turn"] = ut

    add_edge(self_agent_id, self_new_snap, parent_id, parent_snap, up_to_turn)

    # Collect edges reachable from (parent_id, parent_snap) in parent_doc.
    parent_adj: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for p_entry in parent_doc.get("inherited_from") or []:
        for e in p_entry.get("frozen_edges") or []:
            src_node = (str(e["from_chat"]), int(e["from_snap"]))
            parent_adj.setdefault(src_node, []).append(e)

    seen_nodes: set[tuple[str, int]] = {(parent_id, parent_snap)}
    q: deque[tuple[str, int]] = deque([(parent_id, parent_snap)])
    while q:
        node = q.popleft()
        for e in parent_adj.get(node, []):
            fc, fs = str(e["from_chat"]), int(e["from_snap"])
            tc, ts = str(e["to_chat"]), int(e["to_snap"])
            ut = int(e["up_to_turn"])
            add_edge(fc, fs, tc, ts, ut)
            nxt = (tc, ts)
            if nxt not in seen_nodes:
                seen_nodes.add(nxt)
                q.append(nxt)

    return [merged[k] for k in order]


def _notify_memory_index(root: Path, agent_id: str) -> None:
    mod = sys.modules.get("backend.memory_index")
    if mod is not None and hasattr(mod, "invalidate_chat"):
        try:
            mod.invalidate_chat(root, agent_id=agent_id)
        except Exception:  # noqa: BLE001
            pass


def _write_self_lineage(root: Path, self_folder: Path, self_agent_id: str, doc: dict[str, Any]) -> None:
    target = self_folder / chatmarkup_core.MEMORY_DIRNAME / LINEAGE_FILENAME
    chatmarkup_core.atomic_write_json(target, doc)
    _notify_memory_index(root, self_agent_id)


def apply_inherit(
    data_root: str | os.PathLike[str],
    *,
    self_agent_id: str,
    self_project: str,
    specs: list[tuple[str, int | None]],
    source: str,
    command_key: str | None = None,
    added_at: str | None = None,
    validate_only: bool = False,
    staged: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically validate and record ``#inherit``, ``auto_fork``, or ``ui`` parent links in ``self/memory/lineage.json``."""
    root = Path(data_root)
    if not isinstance(source, str) or source not in VALID_SOURCES:
        raise LineageRefused(f"source must be one of {sorted(VALID_SOURCES)}")

    ck: str | None = None
    if command_key is not None:
        if not isinstance(command_key, str) or len(command_key.strip()) > MAX_COMMAND_KEY_CHARS:
            raise LineageRefused("invalid command_key")
        ck = command_key.strip() or None

    eff_project, self_folder = _resolve_self_folder(root, self_agent_id, self_project)
    self_id = _validate_agent_id(self_agent_id, label="self_agent_id")

    if not isinstance(specs, list) or not specs:
        raise LineageRefused("specs must be a non-empty list of (parent_id, up_to_turn) pairs")

    deduped_specs: list[tuple[str, int | None]] = []
    spec_turns_by_pid: dict[str, int | None] = {}
    for item in specs:
        if not isinstance(item, tuple) or len(item) != 2:
            raise LineageRefused("each spec must be a (parent_id, up_to_turn | None) tuple")
        raw_pid, raw_turn = item
        pid = _validate_agent_id(raw_pid, label="parent chat")
        if pid == self_id:
            raise LineageRefused("a chat cannot inherit from itself")
        if raw_turn is not None:
            if isinstance(raw_turn, bool) or not isinstance(raw_turn, int) or raw_turn < 1:
                raise LineageRefused(f"up_to_turn for {pid} must be a positive integer")
        if pid in spec_turns_by_pid:
            if spec_turns_by_pid[pid] != raw_turn:
                raise LineageRefused(f"duplicate parent {pid} with conflicting turn cutoffs in one command")
            continue
        spec_turns_by_pid[pid] = raw_turn
        deduped_specs.append((pid, raw_turn))

    def _validate_inherit_state() -> tuple[dict[str, Any], list[tuple[str, int | None]], dict[str, tuple[int, dict[str, Any]]] | None, dict[str, Any] | None]:
        try:
            cur = staged if validate_only and staged is not None else read_lineage_strict(self_folder)
        except chatmarkup_core.MemoryStorageError as exc:
            raise LineageRefused(str(exc), status_code=409) from exc

        ex_items: list[dict[str, Any]] = list(cur["inherited_from"])
        ex_by_chat: dict[str, dict[str, Any]] = {e["chat"]: e for e in ex_items}
        sup: list[str] = list(cur["suppressed_auto_forks"])

        if ck is not None:
            ck_matches = [e for e in ex_items if e.get("command_key") == ck]
            req_pids = [pid for pid, _ in deduped_specs]
            if ck_matches:
                if {e["chat"] for e in ck_matches} != set(req_pids):
                    raise LineageRefused(
                        f"command_key {ck!r} was already recorded for a different parent set",
                        status_code=409,
                    )
                for pid, explicit_t in deduped_specs:
                    if explicit_t is not None and ex_by_chat[pid]["up_to_turn"] != explicit_t:
                        raise LineageRefused(
                            f"command_key {ck!r} was already recorded with a different up_to_turn for {pid}",
                            status_code=409,
                        )
                return cur, [], None, {"applied": False, "existing": True, "lineage": cur}

        if source == "auto_fork":
            if WILDCARD_SUPPRESS in sup:
                return cur, [], None, {"applied": False, "lineage": cur}
            act_specs = [
                (pid, raw_t)
                for pid, raw_t in deduped_specs
                if pid not in sup and pid not in ex_by_chat
            ]
            if not act_specs:
                return cur, [], None, {"applied": False, "lineage": cur}
        else:
            act_specs = deduped_specs

        allowed_projs, fold = _allowed_projects_strict(root, self_id, eff_project)
        res_parents: dict[str, tuple[int, dict[str, Any]]] = {}
        pre_docs: dict[str, dict[str, Any]] = {}

        for pid, explicit_t in act_specs:
            p_folder = _locate_accessible_chat_folder(root, pid, allowed_projs, fold)
            if p_folder is None:
                raise LineageRefused(f"parent chat {pid} does not exist or is outside allowed projects")
            max_t = _max_completed_turn(p_folder)
            if max_t < 1:
                raise LineageRefused(f"parent chat {pid} has no completed turns")
            if explicit_t is not None:
                if explicit_t < 1 or explicit_t > max_t:
                    raise LineageRefused(
                        f"up_to_turn {explicit_t} for {pid} is out of range (1..{max_t})"
                    )
                eff_t = explicit_t
            else:
                eff_t = max_t
            try:
                p_doc = read_lineage_strict(p_folder)
            except chatmarkup_core.MemoryStorageError as exc:
                raise LineageRefused(str(exc), status_code=409) from exc
            res_parents[pid] = (eff_t, p_doc)
            pre_docs[pid] = p_doc

        prop_pids = [e["chat"] for e in ex_items]
        for pid, _ in act_specs:
            if pid not in prop_pids:
                prop_pids.append(pid)
        _ensure_acyclic(root, self_id, prop_pids, pre_docs)
        return cur, act_specs, res_parents, None

    # Optimistic pre-check BEFORE creating/acquiring .lineage.lock so 4xx refusals write 0 bytes to disk.
    if not validate_only:
        _validate_inherit_state()

    with nullcontext() if validate_only else lineage_lock(root):
        current, active_specs, resolved_parents_opt, early_reply = _validate_inherit_state()
        if early_reply is not None:
            return early_reply
        assert resolved_parents_opt is not None
        resolved_parents = resolved_parents_opt
        existing_items = list(current["inherited_from"])
        suppressed = list(current["suppressed_auto_forks"])

        old_snap = int(current["snapshot_id"])
        new_snap = old_snap + 1
        stamp = (added_at or "").strip() or _now_iso_second()

        if source in ("command", "ui"):
            suppressed = [s for s in suppressed if s not in resolved_parents]

        new_items: list[dict[str, Any]] = []
        handled: set[str] = set()
        for entry in existing_items:
            cid = entry["chat"]
            if cid in resolved_parents:
                eff_t, p_doc = resolved_parents[cid]
                new_entry: dict[str, Any] = {
                    "chat": cid,
                    "up_to_turn": eff_t,
                    "added_at": stamp,
                    "source": source,
                    "frozen_edges": _build_frozen_edges_for_parent(
                        self_agent_id=self_id,
                        self_new_snap=new_snap,
                        parent_id=cid,
                        up_to_turn=eff_t,
                        parent_doc=p_doc,
                    ),
                }
                if ck is not None:
                    new_entry["command_key"] = ck
                new_items.append(new_entry)
                handled.add(cid)
            else:
                new_items.append(
                    _rebind_kept_entry_root_snap(
                        entry,
                        self_agent_id=self_id,
                        old_snap=old_snap,
                        new_snap=new_snap,
                    )
                )

        for pid, _ in active_specs:
            if pid in handled:
                continue
            eff_t, p_doc = resolved_parents[pid]
            new_entry = {
                "chat": pid,
                "up_to_turn": eff_t,
                "added_at": stamp,
                "source": source,
                "frozen_edges": _build_frozen_edges_for_parent(
                    self_agent_id=self_id,
                    self_new_snap=new_snap,
                    parent_id=pid,
                    up_to_turn=eff_t,
                    parent_doc=p_doc,
                ),
            }
            if ck is not None:
                new_entry["command_key"] = ck
            new_items.append(new_entry)

        new_doc = {
            "snapshot_id": new_snap,
            "inherited_from": new_items,
            "suppressed_auto_forks": suppressed,
        }
        if not validate_only:
            _write_self_lineage(root, self_folder, self_id, new_doc)
        return {"applied": True, "existing": False, "lineage": new_doc}


def apply_inherit_off(
    data_root: str | os.PathLike[str],
    *,
    self_agent_id: str,
    self_project: str,
    target_parent: str | None = None,
    validate_only: bool = False,
    staged: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remove one parent (or clear all when ``target_parent`` is None/empty), record suppression, and bump ``snapshot_id``."""
    root = Path(data_root)
    _eff_project, self_folder = _resolve_self_folder(root, self_agent_id, self_project)
    self_id = _validate_agent_id(self_agent_id, label="self_agent_id")

    if target_parent is not None:
        if not isinstance(target_parent, str) or not target_parent.strip():
            raise LineageRefused("target_parent must be a non-empty chat id or None")
        tp_clean = _validate_agent_id(target_parent, label="target_parent")
    else:
        tp_clean = ""

    def checked_lineage() -> dict[str, Any]:
        try:
            cur = staged if validate_only and staged is not None else read_lineage_strict(self_folder)
        except chatmarkup_core.MemoryStorageError as exc:
            raise LineageRefused(str(exc), status_code=409) from exc
        if tp_clean == self_id:
            raise LineageRefused("cannot remove self as parent")
        if tp_clean and not any(e["chat"] == tp_clean for e in cur["inherited_from"]):
            allowed, fold = _allowed_projects_strict(root, self_id, _eff_project)
            if _locate_accessible_chat_folder(root, tp_clean, allowed, fold) is None:
                raise LineageRefused(f"parent chat {tp_clean} does not exist or is outside allowed projects")
        return cur

    if not validate_only:
        checked_lineage()
    with nullcontext() if validate_only else lineage_lock(root):
        current = checked_lineage()
        old_snap = int(current["snapshot_id"])
        new_snap = old_snap + 1
        existing_items: list[dict[str, Any]] = list(current["inherited_from"])
        suppressed: list[str] = list(current["suppressed_auto_forks"])

        if tp_clean:
            kept = [
                _rebind_kept_entry_root_snap(
                    e,
                    self_agent_id=self_id,
                    old_snap=old_snap,
                    new_snap=new_snap,
                )
                for e in existing_items
                if e["chat"] != tp_clean
            ]
            if tp_clean not in suppressed:
                suppressed.append(tp_clean)
        else:
            removed_ids = [e["chat"] for e in existing_items]
            kept = []
            if WILDCARD_SUPPRESS not in suppressed:
                suppressed.append(WILDCARD_SUPPRESS)
            for rid in removed_ids:
                if rid not in suppressed:
                    suppressed.append(rid)

        new_doc = {
            "snapshot_id": new_snap,
            "inherited_from": kept,
            "suppressed_auto_forks": suppressed,
        }
        if not validate_only:
            _write_self_lineage(root, self_folder, self_id, new_doc)
        return {"applied": True, "lineage": new_doc}


def apply_inherit_turn(
    root: Path, self_id: str, project: str,
    commands: list[tuple[str, list[tuple[str, int | None]], str]],
) -> dict[str, Any]:
    """Stage the whole turn twice, publishing only the final validated graph under the lock."""
    _, folder = _resolve_self_folder(root, self_id, project)

    def stage() -> tuple[dict[str, Any], bool]:
        current = read_lineage_strict(folder)
        initial = current
        for kind, specs, key in commands:
            try:
                if kind == "inherit-off":
                    result = apply_inherit_off(
                        root, self_agent_id=self_id, self_project=project,
                        target_parent=specs[0][0] if specs else None, validate_only=True, staged=current,
                    )
                else:
                    result = apply_inherit(
                        root, self_agent_id=self_id, self_project=project, specs=specs,
                        source="command", command_key=key, validate_only=True, staged=current,
                    )
            except LineageRefused as exc:
                raise LineageRefused(f"#{kind} refused — {exc}", status_code=exc.status_code) from exc
            current = result["lineage"]
        return current, current is not initial

    stage()
    with lineage_lock(root):
        doc, changed = stage()
        if changed:
            _write_self_lineage(root, folder, self_id, doc)
        return doc


def set_lineage_operator(
    data_root: str | os.PathLike[str],
    *,
    self_agent_id: str,
    self_project: str,
    parents: list[dict[str, Any]],
) -> dict[str, Any]:
    """Declarative operator UI ``PATCH`` update of ``inherited_from`` under ``.lineage.lock``."""
    root = Path(data_root)
    eff_project, self_folder = _resolve_self_folder(root, self_agent_id, self_project)
    self_id = _validate_agent_id(self_agent_id, label="self_agent_id")

    if not isinstance(parents, list):
        raise LineageRefused("parents must be a list of {chat, up_to_turn?} objects")

    parsed_specs: list[tuple[str, int | None]] = []
    seen_pids: set[str] = set()
    allowed_keys = {"chat", "up_to_turn"}
    for idx, item in enumerate(parents):
        if not isinstance(item, dict):
            raise LineageRefused(f"parents[{idx}] must be an object")
        extra = sorted(set(item) - allowed_keys)
        if extra:
            raise LineageRefused(f"parents[{idx}] takes only chat and up_to_turn (unexpected: {', '.join(extra)})")
        pid = _validate_agent_id(item.get("chat"), label=f"parents[{idx}].chat")
        if pid == self_id:
            raise LineageRefused("a chat cannot inherit from itself")
        if pid in seen_pids:
            raise LineageRefused(f"duplicate parent in parents list: {pid}")
        seen_pids.add(pid)
        raw_t = item.get("up_to_turn")
        if raw_t is not None:
            if isinstance(raw_t, bool) or not isinstance(raw_t, int) or raw_t < 1:
                raise LineageRefused(f"parents[{idx}].up_to_turn must be a positive integer")
        parsed_specs.append((pid, raw_t))

    def _validate_operator_state() -> tuple[dict[str, Any], dict[str, tuple[int, dict[str, Any]]]]:
        try:
            cur = read_lineage_strict(self_folder)
        except chatmarkup_core.MemoryStorageError as exc:
            raise LineageRefused(str(exc), status_code=409) from exc

        allowed_projs, fold = _allowed_projects_strict(root, self_id, eff_project)
        res_parents: dict[str, tuple[int, dict[str, Any]]] = {}
        pre_docs: dict[str, dict[str, Any]] = {}

        for pid, explicit_t in parsed_specs:
            p_folder = _locate_accessible_chat_folder(root, pid, allowed_projs, fold)
            if p_folder is None:
                raise LineageRefused(f"parent chat {pid} does not exist or is outside allowed projects")
            max_t = _max_completed_turn(p_folder)
            if max_t < 1:
                raise LineageRefused(f"parent chat {pid} has no completed turns")
            if explicit_t is not None:
                if explicit_t < 1 or explicit_t > max_t:
                    raise LineageRefused(
                        f"up_to_turn {explicit_t} for {pid} is out of range (1..{max_t})"
                    )
                eff_t = explicit_t
            else:
                eff_t = max_t
            try:
                p_doc = read_lineage_strict(p_folder)
            except chatmarkup_core.MemoryStorageError as exc:
                raise LineageRefused(str(exc), status_code=409) from exc
            res_parents[pid] = (eff_t, p_doc)
            pre_docs[pid] = p_doc

        new_pids = [pid for pid, _ in parsed_specs]
        _ensure_acyclic(root, self_id, new_pids, pre_docs)
        return cur, res_parents

    # Optimistic pre-check BEFORE creating/acquiring .lineage.lock so 4xx refusals write 0 bytes to disk.
    _validate_operator_state()

    with lineage_lock(root):
        current, resolved_parents = _validate_operator_state()

        old_snap = int(current["snapshot_id"])
        new_snap = old_snap + 1
        stamp = _now_iso_second()

        old_by_chat: dict[str, dict[str, Any]] = {e["chat"]: e for e in current["inherited_from"]}
        suppressed: list[str] = [s for s in current["suppressed_auto_forks"] if s not in seen_pids]
        for old_pid in old_by_chat:
            if old_pid not in seen_pids and old_pid not in suppressed:
                suppressed.append(old_pid)

        new_items: list[dict[str, Any]] = []
        for pid, _ in parsed_specs:
            eff_t, p_doc = resolved_parents[pid]
            prev = old_by_chat.get(pid)
            if prev is not None and int(prev["up_to_turn"]) == eff_t:
                rebound = _rebind_kept_entry_root_snap(
                    prev,
                    self_agent_id=self_id,
                    old_snap=old_snap,
                    new_snap=new_snap,
                )
                new_items.append(rebound)
            else:
                new_items.append({
                    "chat": pid,
                    "up_to_turn": eff_t,
                    "added_at": stamp,
                    "source": "ui",
                    "frozen_edges": _build_frozen_edges_for_parent(
                        self_agent_id=self_id,
                        self_new_snap=new_snap,
                        parent_id=pid,
                        up_to_turn=eff_t,
                        parent_doc=p_doc,
                    ),
                })

        new_doc = {
            "snapshot_id": new_snap,
            "inherited_from": new_items,
            "suppressed_auto_forks": suppressed,
        }
        _write_self_lineage(root, self_folder, self_id, new_doc)
        return {"applied": True, "lineage": new_doc}


_FRAG_NUM_RE = re.compile(r"^fr_([0-9]+)$")


def natural_frag_id_key(frag_id: str) -> tuple[int, int, str]:
    """Natural sort key for fragment IDs so ``fr_99 < fr_100``."""
    s = (frag_id or "").strip()
    m = _FRAG_NUM_RE.fullmatch(s)
    if m is not None:
        try:
            return (0, int(m.group(1)), s)
        except ValueError:
            pass
    return (1, 0, s)


def iso_to_epoch_ns(raw_at: Any) -> int:
    if not isinstance(raw_at, str):
        s = str(raw_at or "").strip() if raw_at is not None else ""
    else:
        s = raw_at.strip()
    if not s:
        return 0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return int(dt.timestamp() * 1_000_000_000)


_iso_to_epoch_ns = iso_to_epoch_ns


def _last_turn_ns_in_slice(chat_folder: Path, cutoff_turn: int) -> int:
    turns = chatmarkup_core.parse_chat_turns(chat_folder / "chat.md")
    last_ns = 0
    for t in turns:
        tn = int(t["turn"])
        if 1 <= tn <= cutoff_turn:
            ts_ns = _iso_to_epoch_ns(str(t.get("at") or ""))
            if ts_ns >= last_ns:
                last_ns = ts_ns
    return last_ns


def resolve_effective_cutoffs(
    data_root: str | os.PathLike[str],
    *,
    reader_chat: str,
    reader_project: str = "",
    allow_source: Callable[[str, Path | None], bool] | None = None,
    blocked_paths: dict[str, str] | None = None,
    context: LineageContext | None = None,
) -> dict[str, Any]:
    """P10-pure polynomial traversal of ``frozen_edges`` over versioned ``(chat_id, snapshot_id)`` nodes.

    Filters deleted and out-of-scope (``chatmove`` / non-member) nodes at every step BEFORE updating
    ``best_turn[(chat_id, snapshot_id)]``, and aggregates ``ancestors[chat_id] = max(T)`` plus
    deterministic ``ancestor_order`` ONLY after the traversal completes.
    """
    root = Path(data_root)
    rid = _validate_agent_id(reader_chat, label="reader_chat")
    pref_proj = (reader_project or "").strip()

    if context is None:
        extra = {rid: (pref_proj,)} if pref_proj and chatstore.is_code(pref_proj) else {}
        context = LineageContext(root, {**extra, **_all_origins_on_disk(root)}, {})
    fold, _existing = context.membership()
    allowed_projs = context.allowed(rid, pref_proj)

    reader_folder: Path | None = None
    eff_proj = pref_proj
    if pref_proj and chatstore.is_code(pref_proj):
        cand = chatstore.folder(root, pref_proj, rid)
        if cand.is_dir() and not cand.is_symlink():
            reader_folder = cand
    if reader_folder is None:
        for found_proj, found_folder in chatstore.folders_of(root, rid):
            if found_folder.is_dir() and not found_folder.is_symlink():
                reader_folder = found_folder
                if not eff_proj:
                    eff_proj = chatstore.project_of(found_folder) or found_proj
                break

    if reader_folder is None:
        return {
            "reader_chat": rid,
            "reader_project": eff_proj,
            "snapshot_id": 0,
            "allowed_projects": sorted(allowed_projs),
            "ancestors": {},
            "ancestor_order": [],
        }

    doc = context.documents.get(reader_folder)
    if doc is None:
        doc = read_lineage_strict(reader_folder)
        context.documents[reader_folder] = doc
    root_snap = int(doc["snapshot_id"])
    inherited_entries: list[dict[str, Any]] = list(doc["inherited_from"])
    if not inherited_entries:
        return {
            "reader_chat": rid,
            "reader_project": eff_proj,
            "snapshot_id": root_snap,
            "allowed_projects": sorted(allowed_projs),
            "ancestors": {},
            "ancestor_order": [],
        }

    root_node = (rid, root_snap)
    # Map each frozen edge; only root edges carry their direct `inherited_from` branch index,
    # and non-root transitive edges are deduplicated so pruned direct parents cannot leak branch indices.
    adj: dict[tuple[str, int], list[tuple[str, int, int, int]]] = {}
    seen_non_root_edges: set[tuple[tuple[str, int], str, int, int]] = set()
    for branch_idx, entry in enumerate(inherited_entries):
        for edge in entry.get("frozen_edges") or []:
            src = (str(edge["from_chat"]), int(edge["from_snap"]))
            to_chat = str(edge["to_chat"])
            to_snap = int(edge["to_snap"])
            up_to = int(edge["up_to_turn"])
            if src == root_node:
                adj.setdefault(src, []).append((to_chat, to_snap, up_to, branch_idx))
            else:
                nr_key = (src, to_chat, to_snap, up_to)
                if nr_key not in seen_non_root_edges:
                    seen_non_root_edges.add(nr_key)
                    adj.setdefault(src, []).append((to_chat, to_snap, up_to, -1))

    folder_cache: dict[str, Path | None] = {}

    def accessible_folder(cid: str) -> Path | None:
        if cid not in folder_cache:
            folder_cache[cid] = _locate_accessible_chat_folder(root, cid, allowed_projs, fold)
        return folder_cache[cid]

    best_turn: dict[tuple[str, int], int] = {}
    node_max_branch: dict[tuple[str, int], int] = {}
    node_min_hop: dict[tuple[str, int], int] = {root_node: 0}

    blocked: deque[tuple[tuple[str, int], str]] = deque()
    queue: deque[tuple[str, int]] = deque([root_node])
    while queue:
        u_node = queue.popleft()
        u_hop = node_min_hop[u_node]
        u_branch = node_max_branch.get(u_node, -1)
        for v_chat, v_snap, edge_t, edge_branch in adj.get(u_node, []):
            if v_chat == rid:
                continue
            # Step 1: filter deleted or out-of-scope (`chatmove`) nodes BEFORE touching best_turn!
            folder = accessible_folder(v_chat)
            if allow_source is not None and not allow_source(v_chat, folder):
                if folder is not None and blocked_paths is not None:
                    blocked.append(((v_chat, v_snap), v_chat))
                continue
            if folder is None:
                continue
            v_node = (v_chat, v_snap)
            eff_branch = edge_branch if u_node == root_node else u_branch
            next_hop = u_hop + 1

            enqueued = False
            if edge_t > best_turn.get(v_node, 0):
                best_turn[v_node] = edge_t
                enqueued = True
            if eff_branch > node_max_branch.get(v_node, -1):
                node_max_branch[v_node] = eff_branch
                enqueued = True
            if next_hop < node_min_hop.get(v_node, next_hop + 1):
                node_min_hop[v_node] = next_hop
                enqueued = True
            if enqueued:
                queue.append(v_node)

    # Step 2: aggregate `ancestors[chat_id] = max(T)` ONLY after traversal finishes!
    ancestors: dict[str, int] = {}
    chat_max_branch: dict[str, int] = {}
    chat_min_hop: dict[str, int] = {}
    for (cid, snap), t_val in best_turn.items():
        if t_val > ancestors.get(cid, 0):
            ancestors[cid] = t_val
        b_idx = node_max_branch.get((cid, snap), 0)
        if b_idx > chat_max_branch.get(cid, -1):
            chat_max_branch[cid] = b_idx
        h_val = node_min_hop.get((cid, snap), 1)
        if cid not in chat_min_hop or h_val < chat_min_hop[cid]:
            chat_min_hop[cid] = h_val

    # Explain pruned paths using only frozen identifiers. This walk grants no access,
    # reads no ancestor content and cannot override an independently reachable chat.
    if blocked_paths is not None:
        seen: set[tuple[str, int]] = set()
        while blocked:
            node, blocker = blocked.popleft()
            if node in seen:
                continue
            seen.add(node)
            for cid, snap, _, _ in adj.get(node, ()):
                if cid == rid:
                    continue
                if cid not in ancestors:
                    blocked_paths.setdefault(cid, blocker)
                blocked.append(((cid, snap), blocker))

    last_turn_ns: dict[str, int] = {}
    for cid, cutoff in ancestors.items():
        c_folder = accessible_folder(cid)
        last_turn_ns[cid] = _last_turn_ns_in_slice(c_folder, cutoff) if c_folder is not None else 0

    # Deterministic §6.2 order: reverse chronological by last turn in slice,
    # tie-break by reverse order in `inherited_from`, hop distance, then `chat_id asc`.
    ancestor_order = sorted(
        ancestors,
        key=lambda cid: (
            -last_turn_ns.get(cid, 0),
            -chat_max_branch.get(cid, 0),
            chat_min_hop.get(cid, 1),
            cid,
        ),
    )

    return {
        "reader_chat": rid,
        "reader_project": eff_proj,
        "snapshot_id": root_snap,
        "allowed_projects": sorted(allowed_projs),
        "ancestors": ancestors,
        "ancestor_order": ancestor_order,
    }
