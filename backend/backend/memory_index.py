"""Thread-safe incremental in-memory index for chat fragments, lineage, tasks, cores, and invalidations.

``MemoryIndex`` operates outside ``watcher.py`` and ``ViewStore`` so chat-memory reads and writes
never trigger DuckDB view rebuilds. All disk reads are strictly P10-pure (zero directories, files,
or lockfiles created) and touch ONLY ``memory/.pending_write.json``, ``memory/topics.json``,
``memory/fragments.json``, ``memory/lineage.json`` (plus ``meta.json`` for chat project resolution
and ``agent_memberships.csv`` stat signatures). ``chat.md``, ``markup.json``, ``marks.csv``, and
``msgledger`` are never read here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import threading
import time
from typing import Any

from . import chatmarkup_core, chatstore, corelib, file_safety, memberships, memory_lineage
from .db import ViewStore

INDEX_SNAPSHOT_MAX_ATTEMPTS = 5
natural_fragment_key = memory_lineage.natural_frag_id_key
_iso_to_ns = memory_lineage.iso_to_epoch_ns


def normalize_task_id(raw_task_id: str) -> str:
    """Normalize subtask references (``<base>.2`` -> ``<base>``) to their base task ID."""
    clean = (raw_task_id or "").strip()
    if not clean:
        return ""
    return clean.split(".", 1)[0]


def canonical_fragment_ref(default_chat_id: str, raw_target: str) -> tuple[str, str, str]:
    """Resolve ``'fr_04'`` or ``'<chat>/fr_06'`` into ``(qualified_ref, target_chat, target_frag)``."""
    s = (raw_target or "").strip()
    if "/" in s:
        t_chat, t_frag = s.split("/", 1)
        c_clean, f_clean = t_chat.strip(), t_frag.strip()
    else:
        c_clean, f_clean = default_chat_id.strip(), s
    if not c_clean or not f_clean:
        return ("", "", "")
    return (f"{c_clean}/{f_clean}", c_clean, f_clean)


def _file_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        size, mtime, inode = file_safety.file_stamp(path)
        return size, mtime, inode
    except OSError:
        return None


def _consistent_pair(topics_doc: dict[str, Any], frags_doc: dict[str, Any]) -> bool:
    return chatmarkup_core.memory_pair_consistent(topics_doc, frags_doc)


def _pending_pair(staged: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    return chatmarkup_core.pending_memory_pair_consistent(staged)


def _read_chat_memory_pair_strict_pure(mem_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """P10-pure strict lock-free read of ``(topics_doc, frags_doc)`` raising ``MemoryStorageError`` on damage."""
    pending_file = mem_dir / chatmarkup_core.PENDING_WRITE_FILENAME
    topics_file = mem_dir / chatmarkup_core.TOPICS_FILENAME
    frags_file = mem_dir / chatmarkup_core.FRAGMENTS_FILENAME

    for attempt in range(INDEX_SNAPSHOT_MAX_ATTEMPTS):
        p_before = chatmarkup_core.read_pending_memory_pair_strict(pending_file)
        if p_before is not None:
            return p_before[0], p_before[1]

        t_doc = chatmarkup_core.read_json_strict(topics_file)
        f_doc = chatmarkup_core.read_json_strict(frags_file)

        p_after = chatmarkup_core.read_pending_memory_pair_strict(pending_file)
        if p_after is not None:
            return p_after[0], p_after[1]

        try:
            return chatmarkup_core.validate_memory_pair_strict(t_doc, f_doc, label=str(mem_dir))
        except chatmarkup_core.MemoryStorageError:
            if attempt + 1 < INDEX_SNAPSHOT_MAX_ATTEMPTS:
                time.sleep(chatmarkup_core.READ_RETRY_DELAY_S)
                continue
            raise
    raise AssertionError("unreachable")


def _read_chat_memory_pair_pure(mem_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """P10-pure lock-free read of ``(topics_doc, frags_doc)`` honoring ``.pending_write.json`` and ``tx_id``."""
    try:
        return _read_chat_memory_pair_strict_pure(mem_dir)
    except chatmarkup_core.MemoryStorageError:
        return {}, {}


def _resolve_inherited_field(frag_obj: dict[str, Any], topic_obj: dict[str, Any] | None, field: str) -> list[str]:
    raw_direct = frag_obj.get(field)
    if raw_direct is not None and not isinstance(raw_direct, list):
        raise chatmarkup_core.MemoryStorageError(f"fragment.{field} must be a list")
    direct_vals = [str(v).strip() for v in (raw_direct or []) if isinstance(v, str) and v.strip()]
    if direct_vals or frag_obj.get(f"{field}_explicit") is True:
        return direct_vals
    raw_topic = (topic_obj or {}).get(field)
    if raw_topic is not None and not isinstance(raw_topic, list):
        raise chatmarkup_core.MemoryStorageError(f"topic.{field} must be a list")
    topic_vals = [
        str(v).strip()
        for v in (raw_topic or [])
        if isinstance(v, str) and v.strip()
    ]
    return list(topic_vals) if len(topic_vals) == 1 else []


@dataclass(frozen=True)
class IndexedFragment:
    """Immutable indexed metadata for one chat fragment (supports both attribute and mapping lookup)."""

    chat_id: str
    project: str
    fragment_id: str
    qualified_id: str
    topic_id: str
    turns: tuple[int, ...]
    max_turn: int
    importance: int
    weight_override: int | None
    log: str
    tasks: tuple[str, ...]
    raw_tasks: tuple[str, ...]
    cores: tuple[str, ...]
    work: dict[str, Any] | None
    created_at: str
    updated_at: str
    accepted_at_ns: int
    git_sha: str
    invalidation_edges: tuple[dict[str, Any], ...]
    revoked_targets: frozenset[str]

    @property
    def id(self) -> str:
        return self.fragment_id

    @property
    def agent_id(self) -> str:
        return self.chat_id

    @property
    def topic(self) -> str:
        return self.topic_id

    @property
    def has_work(self) -> bool:
        return self.work is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.fragment_id,
            "fragment_id": self.fragment_id,
            "qualified_id": self.qualified_id,
            "chat_id": self.chat_id,
            "agent_id": self.chat_id,
            "project": self.project,
            "topic": self.topic_id,
            "topic_id": self.topic_id,
            "turns": list(self.turns),
            "max_turn": self.max_turn,
            "importance": self.importance,
            "weight_override": self.weight_override,
            "log": self.log,
            "tasks": list(self.tasks),
            "raw_tasks": list(self.raw_tasks),
            "cores": list(self.cores),
            "work": dict(self.work) if self.work is not None else None,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "accepted_at_ns": self.accepted_at_ns,
            "git_sha": self.git_sha,
            "invalidation_edges": [dict(e) for e in self.invalidation_edges],
            "revoked_targets": sorted(self.revoked_targets),
        }

    def __getitem__(self, key: str) -> Any:
        mapping = self.to_dict()
        if key in mapping:
            return mapping[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self.to_dict()


@dataclass
class _CachedChatState:
    project: str
    origin: str
    agent_id: str
    folder: Path
    meta_sig: tuple[int, int, int] | None
    mem_sigs: tuple[
        tuple[int, int, int] | None,
        tuple[int, int, int] | None,
        tuple[int, int, int] | None,
        tuple[int, int, int] | None,
    ]
    fragments: list[IndexedFragment]
    skipped_turns: tuple[int, ...]
    lineage_doc: dict[str, Any] | None
    outgoing_invalidations: list[dict[str, Any]]
    storage_error: str | None = None


def _fragment_chrono_key(frag: IndexedFragment) -> tuple[int, str, tuple[int, int, str]]:
    return (frag.accepted_at_ns, frag.chat_id, natural_fragment_key(frag.fragment_id))


def _edge_chrono_key(edge: dict[str, Any]) -> tuple[int, str, tuple[int, int, str]]:
    return (
        int(edge.get("accepted_at_ns") or 0),
        str(edge.get("from_chat") or ""),
        natural_fragment_key(str(edge.get("from_fragment") or "")),
    )


class MemorySnapshot:
    """Stable projections from one refresh. The index replaces these maps on rebuild."""

    def __init__(self, index: MemoryIndex, ledger: memory_lineage.MembershipLedger | None = None) -> None:
        with index._lock:
            self.access_epoch = index._access_epoch
            self.by_chat = index._by_chat
            self.by_task = index._by_task
            self.by_direct_core = index._by_direct_core
            self.invalidated_by = index._invalidated_by
            self.chats = index._per_chat
        origins: dict[str, list[str]] = {}
        docs: dict[Path, dict[str, Any]] = {}
        self.locations: dict[str, tuple[str, Path]] = {}
        self._modes: dict[tuple[str, str], dict[str, Any]] = {}
        meta_origins: dict[str, list[str]] = {}
        self.errors: dict[str, str] = {}
        for (_, aid), chat in self.chats.items():
            self.locations.setdefault(aid, (chat.origin, chat.folder))
            if chat.meta_sig is not None:
                meta_codes = meta_origins.setdefault(aid, [])
                if chat.origin not in meta_codes:
                    meta_codes.append(chat.origin)
            if chat.meta_sig is not None or (chat.folder / "chat.md").is_file():
                codes = origins.setdefault(aid, [])
                if chat.origin not in codes:
                    codes.append(chat.origin)
            if chat.lineage_doc is not None:
                docs[chat.folder] = chat.lineage_doc
            if chat.storage_error:
                self.errors.setdefault(aid, chat.storage_error)
        self.ledger = ledger or memory_lineage.MembershipLedger(index.data_root)
        self._meta_origins = {aid: tuple(codes) for aid, codes in meta_origins.items()}
        self.lineage = memory_lineage.LineageContext(
            index.data_root, {aid: tuple(codes) for aid, codes in origins.items()}, docs, self.ledger,
        )

        self._by_agent: dict[str, list[dict[str, str]]] = {}
        for row in self.ledger.rows:
            self._by_agent.setdefault(row.get("agent_id", "").strip(), []).append(row)

    def state(self, aid: str, project: str) -> dict[str, Any]:
        key = aid, project
        if key not in self._modes:
            fold, existing = self.lineage.membership()
            # Mode resolution uses only meta origins, with the requested project
            # as fallback. A resumed chat may also have a folder without meta.
            origins = self._meta_origins.get(aid, (project,))
            if origins != self.lineage.origins.get(aid) or project not in existing:
                fold = memory_lineage.mf.fold(
                    self._by_agent.get(aid, ()), existing | {project}, {aid: origins}, self.ledger.cut,
                )
            home = fold.home(aid) or origins[0]
            self._modes[key] = chatmarkup_core.resolve_chat_memory_state(
                self.lineage.root, project=project, agent_id=aid, resolved_home=(home, self.ledger.unreadable),
            )
        return self._modes[key]

    def mode(self, aid: str, project: str) -> str:
        return self.state(aid, project)["state"]

    def raise_if_corrupt(self, *, chat_ids: Sequence[str]) -> None:
        for aid in chat_ids:
            if aid in self.errors:
                raise chatmarkup_core.MemoryStorageError(self.errors[aid])

    def core_fragments(self, project: str, core_id: str, tasks: set[str],
                       visible_agents: set[str]) -> list[IndexedFragment]:
        linked = [*self.by_direct_core.get(core_id, ())]
        for task in tasks:
            linked.extend(self.by_task.get(task, ()))
        merged = {(fr.chat_id, fr.fragment_id): fr for fr in linked
                  if fr.project == project or fr.chat_id in visible_agents}
        return sorted(merged.values(), key=_fragment_chrono_key)


def read_snapshot(data_root: str | os.PathLike[str], ledger: memory_lineage.MembershipLedger | None = None) -> MemorySnapshot:
    return MemorySnapshot(get_memory_index(data_root), ledger)


class MemoryIndex:
    """Thread-safe incremental P10-pure memory index over ``data_root``."""

    def __init__(self, data_root: str | os.PathLike[str]) -> None:
        self.data_root = Path(data_root)
        self._lock = threading.RLock()
        self._access_epoch: int = 1
        self._access_changes: int = 0       # bumps asked for, those still waiting for the lock too
        self._initialized: bool = False
        self._membership_sig: tuple[int, int, int] | None = None
        self._chat_layout: dict[str, str] = {}
        self._dirty_all: bool = True
        self._dirty_agents: set[str] = set()

        self._per_chat: dict[tuple[str, str], _CachedChatState] = {}
        self._by_chat: dict[str, list[IndexedFragment]] = {}
        self._by_task: dict[str, list[IndexedFragment]] = {}
        self._by_direct_core: dict[str, list[IndexedFragment]] = {}
        self._inherited_from: dict[str, dict[str, Any]] = {}
        self._invalidated_by: dict[str, list[dict[str, Any]]] = {}

        self.chats_parsed_count: int = 0
        self.refresh_count: int = 0

    @property
    def access_epoch(self) -> int:
        with self._lock:
            self.refresh()
            return self._access_epoch

    def known_access_epoch(self) -> tuple[int, int]:
        """What moves on when access may have changed, read without the lock or a refresh: a refresh
        looks at every chat, and a terminal's keys do not wait for it. External ledger edits and moved
        or deleted chats are not seen until refresh unless the writer explicitly bumped the epoch.
        """
        return self._access_epoch, self._access_changes

    def bump_access_epoch(self) -> int:
        # The writer has saved its change. Readers of known_access_epoch learn of it now, not after a
        # refresh. Two writers may add one between them: whoever sees it reads what both have saved.
        self._access_changes += 1
        with self._lock:
            self._access_epoch += 1
            self._dirty_all = True
            return self._access_epoch

    def invalidate(self, *, agent_id: str = "") -> None:
        with self._lock:
            clean = (agent_id or "").strip()
            if clean:
                self._dirty_agents.add(clean)
            else:
                self._dirty_all = True

    @property
    def by_chat(self) -> dict[str, list[IndexedFragment]]:
        with self._lock:
            self.refresh()
            return {k: list(v) for k, v in self._by_chat.items()}

    @property
    def by_task(self) -> dict[str, list[IndexedFragment]]:
        with self._lock:
            self.refresh()
            return {k: list(v) for k, v in self._by_task.items()}

    @property
    def by_direct_core(self) -> dict[str, list[IndexedFragment]]:
        with self._lock:
            self.refresh()
            return {k: list(v) for k, v in self._by_direct_core.items()}

    @property
    def inherited_from(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            self.refresh()
            return dict(self._inherited_from)

    @property
    def invalidated_by(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            self.refresh()
            return {k: [dict(e) for e in v] for k, v in self._invalidated_by.items()}

    def raise_if_corrupt(
        self,
        *,
        chat_ids: Sequence[str] = (),
        projects: Sequence[str] = (),
    ) -> None:
        """Raise ``MemoryStorageError`` if any participating chat or accessible project chat has damaged JSON."""
        wanted_chats = {str(c).strip() for c in chat_ids if str(c).strip()}
        wanted_projs = {str(p).strip() for p in projects if str(p).strip()}
        if not wanted_chats and not wanted_projs:
            return
        with self._lock:
            self.refresh()
            for (_proj, aid), st in sorted(self._per_chat.items()):
                if st.storage_error and (aid in wanted_chats or st.project in wanted_projs or _proj in wanted_projs):
                    raise chatmarkup_core.MemoryStorageError(st.storage_error)

    def _parse_one_chat(
        self,
        proj_dir_name: str,
        agent_id: str,
        folder: Path,
        meta_sig: tuple[int, int, int] | None,
        mem_sigs: tuple[
            tuple[int, int, int] | None,
            tuple[int, int, int] | None,
            tuple[int, int, int] | None,
            tuple[int, int, int] | None,
        ],
    ) -> _CachedChatState:
        eff_project = proj_dir_name
        mem_dir = folder / chatmarkup_core.MEMORY_DIRNAME
        storage_errors: list[str] = []

        if meta_sig is not None:
            try:
                meta_doc = chatmarkup_core.read_json_strict(folder / "meta.json")
                raw_proj = meta_doc.get("project")
                if raw_proj is not None:
                    if not isinstance(raw_proj, str) or not raw_proj.strip():
                        raise chatmarkup_core.MemoryStorageError(f"{folder / 'meta.json'}: project must be a non-empty string")
                    eff_project = raw_proj.strip()
            except chatmarkup_core.MemoryStorageError as exc:
                storage_errors.append(str(exc))

        has_frag_files = mem_sigs[0] is not None or mem_sigs[1] is not None or mem_sigs[2] is not None
        fragments: list[IndexedFragment] = []
        skipped_turns: tuple[int, ...] = ()
        outgoing_inv: list[dict[str, Any]] = []

        if has_frag_files:
            try:
                topics_doc, frags_doc = _read_chat_memory_pair_strict_pure(mem_dir)
                topics_by_id: dict[str, dict[str, Any]] = {
                    str(t["id"]): t
                    for t in (topics_doc.get("items") or [])
                    if isinstance(t, dict) and t.get("id")
                }
                skipped_turns = tuple(
                    sorted({
                        int(x)
                        for x in (frags_doc.get("skipped_turns") or [])
                        if isinstance(x, int) and not isinstance(x, bool)
                    })
                )

                for raw_fr in frags_doc.get("items") or []:
                    if not isinstance(raw_fr, dict) or not raw_fr.get("id"):
                        continue
                    fid = str(raw_fr["id"]).strip()
                    if not fid:
                        continue
                    tid = str(raw_fr.get("topic") or "").strip()
                    tp_obj = topics_by_id.get(tid)

                    turns_sorted = tuple(
                        sorted({
                            int(t)
                            for t in (raw_fr.get("turns") or [])
                            if isinstance(t, int) and not isinstance(t, bool) and t >= 1
                        })
                    )
                    max_turn = turns_sorted[-1] if turns_sorted else 0

                    raw_imp = raw_fr.get("importance")
                    imp_val = int(raw_imp) if isinstance(raw_imp, int) and not isinstance(raw_imp, bool) else 0

                    raw_wo = raw_fr.get("weight_override")
                    wo_val: int | None = (
                        int(raw_wo)
                        if isinstance(raw_wo, int) and not isinstance(raw_wo, bool)
                        else None
                    )

                    eff_raw_tasks = tuple(_resolve_inherited_field(raw_fr, tp_obj, "tasks"))
                    norm_tasks_list: list[str] = []
                    for rtk in eff_raw_tasks:
                        btk = normalize_task_id(rtk)
                        if btk and btk not in norm_tasks_list:
                            norm_tasks_list.append(btk)
                    eff_norm_tasks = tuple(norm_tasks_list)

                    eff_cores = tuple(_resolve_inherited_field(raw_fr, tp_obj, "cores"))
                    work_obj = dict(raw_fr["work"]) if isinstance(raw_fr.get("work"), dict) else None

                    created_at = str(raw_fr.get("created_at") or "")
                    updated_at = str(raw_fr.get("updated_at") or "")
                    raw_acc_ns = raw_fr.get("accepted_at_ns")
                    accepted_at_ns = (
                        int(raw_acc_ns)
                        if isinstance(raw_acc_ns, int) and not isinstance(raw_acc_ns, bool)
                        else _iso_to_ns(created_at)
                    )

                    # Collect revoked invalidation targets for this source fragment.
                    revoked_set: set[str] = set()
                    for rev in raw_fr.get("revoked_invalidations") or []:
                        rev_target_raw = ""
                        if isinstance(rev, dict):
                            rev_target_raw = str(rev.get("target") or "")
                        elif isinstance(rev, str):
                            rev_target_raw = rev
                        q_rev, _, _ = canonical_fragment_ref(agent_id, rev_target_raw)
                        if q_rev:
                            revoked_set.add(q_rev)

                    raw_edges = raw_fr.get("invalidation_edges")
                    candidate_edges: list[dict[str, Any]] = []
                    if isinstance(raw_edges, list):
                        for ed in raw_edges:
                            if isinstance(ed, dict) and ed.get("target"):
                                candidate_edges.append(ed)
                    elif isinstance(raw_fr.get("invalidates"), list):
                        for inv_ref in raw_fr["invalidates"]:
                            if isinstance(inv_ref, str) and inv_ref.strip():
                                candidate_edges.append({"target": inv_ref.strip()})

                    active_edges: list[dict[str, Any]] = []
                    for ed in candidate_edges:
                        q_target, t_chat, t_fid = canonical_fragment_ref(agent_id, str(ed.get("target") or ""))
                        if not q_target or q_target in revoked_set:
                            continue
                        raw_edge_tasks = [
                            str(t).strip()
                            for t in (ed.get("tasks_at_accept") or [])
                            if isinstance(t, str) and t.strip()
                        ]
                        norm_edge_tasks: list[str] = []
                        for etk in raw_edge_tasks:
                            ebtk = normalize_task_id(etk)
                            if ebtk and ebtk not in norm_edge_tasks:
                                norm_edge_tasks.append(ebtk)
                        raw_edge_cores = [
                            str(c).strip()
                            for c in (ed.get("direct_cores_at_accept") or [])
                            if isinstance(c, str) and c.strip()
                        ]
                        raw_e_ns = ed.get("accepted_at_ns")
                        edge_ns = (
                            int(raw_e_ns)
                            if isinstance(raw_e_ns, int) and not isinstance(raw_e_ns, bool)
                            else accepted_at_ns
                        )
                        snap_by_scope = (
                            dict(ed["target_snapshot_by_scope"])
                            if isinstance(ed.get("target_snapshot_by_scope"), dict)
                            else {}
                        )
                        norm_edge = {
                            "from_chat": agent_id,
                            "from_project": eff_project,
                            "from_frag": fid,
                            "from_fragment": fid,
                            "from_ref": f"{agent_id}/{fid}",
                            "target": q_target,
                            "target_chat": t_chat,
                            "target_fragment": t_fid,
                            "tasks_at_accept": norm_edge_tasks,
                            "raw_tasks_at_accept": raw_edge_tasks,
                            "direct_cores_at_accept": raw_edge_cores,
                            "same_chat": bool(ed.get("same_chat", t_chat == agent_id)),
                            "via_inheritance": bool(ed.get("via_inheritance", False)),
                            "accepted_at_ns": edge_ns,
                            "target_snapshot_by_scope": snap_by_scope,
                        }
                        active_edges.append(norm_edge)
                        outgoing_inv.append(norm_edge)

                    fragments.append(
                        IndexedFragment(
                            chat_id=agent_id,
                            project=eff_project,
                            fragment_id=fid,
                            qualified_id=f"{agent_id}/{fid}",
                            topic_id=tid,
                            turns=turns_sorted,
                            max_turn=max_turn,
                            importance=imp_val,
                            weight_override=wo_val,
                            log=str(raw_fr.get("log") or ""),
                            tasks=eff_norm_tasks,
                            raw_tasks=eff_raw_tasks,
                            cores=eff_cores,
                            work=work_obj,
                            created_at=created_at,
                            updated_at=updated_at,
                            accepted_at_ns=accepted_at_ns,
                            git_sha=str(raw_fr.get("git_sha") or ""),
                            invalidation_edges=tuple(active_edges),
                            revoked_targets=frozenset(revoked_set),
                        )
                    )

                fragments.sort(key=lambda f: natural_fragment_key(f.fragment_id))
            except chatmarkup_core.MemoryStorageError as exc:
                storage_errors.append(str(exc))
                fragments = []
                skipped_turns = ()
                outgoing_inv = []
            except (TypeError, ValueError, KeyError, AttributeError) as exc:
                storage_errors.append(f"{mem_dir}: malformed memory record ({exc})")
                fragments = []
                skipped_turns = ()
                outgoing_inv = []

        lineage_doc: dict[str, Any] | None = None
        if mem_sigs[3] is not None:
            try:
                lineage_doc = memory_lineage.read_lineage_strict(folder)
            except chatmarkup_core.MemoryStorageError as exc:
                storage_errors.append(str(exc))
                lineage_doc = None

        self.chats_parsed_count += 1
        return _CachedChatState(
            project=eff_project,
            # Match the access checks in _all_origins_on_disk even if the
            # strict fragment reader accepts a BOM that project_of rejects.
            origin=chatstore.project_of(folder) if meta_sig is not None else proj_dir_name,
            agent_id=agent_id,
            folder=folder,
            meta_sig=meta_sig,
            mem_sigs=mem_sigs,
            fragments=fragments,
            skipped_turns=skipped_turns,
            lineage_doc=lineage_doc,
            outgoing_invalidations=outgoing_inv,
            storage_error="; ".join(storage_errors) if storage_errors else None,
        )

    def refresh(self) -> MemoryIndex:
        """Incrementally refresh changed chat memory files by ``(size, mtime_ns, ino)`` (P10-pure)."""
        with self._lock:
            self.refresh_count += 1
            curr_mem_ledger_sig = _file_sig(memberships.ledger(self.data_root))

            discovered: dict[tuple[str, str], Path] = {}
            curr_layout: dict[str, str] = {}
            for proj_dir_name, agent_id, folder in chatstore.iter_chats(self.data_root):
                if folder.is_symlink():
                    continue
                discovered[(proj_dir_name, agent_id)] = folder
                curr_layout[agent_id] = proj_dir_name

            # Detect access-control boundary transitions (deleted/moved chat or membership ledger change).
            if self._initialized:
                access_changed = curr_mem_ledger_sig != self._membership_sig or any(
                    old_aid not in curr_layout or curr_layout[old_aid] != old_proj
                    for old_aid, old_proj in self._chat_layout.items()
                )
                if access_changed:
                    self._access_epoch += 1

            self._membership_sig = curr_mem_ledger_sig
            self._chat_layout = curr_layout
            self._initialized = True

            any_rebuilt = self._dirty_all or set(discovered) != set(self._per_chat)
            next_per_chat: dict[tuple[str, str], _CachedChatState] = {}

            for key, folder in discovered.items():
                proj_dir_name, agent_id = key
                meta_sig = _file_sig(folder / "meta.json")
                mem_dir = folder / chatmarkup_core.MEMORY_DIRNAME
                mem_sigs = (
                    _file_sig(mem_dir / chatmarkup_core.PENDING_WRITE_FILENAME),
                    _file_sig(mem_dir / chatmarkup_core.TOPICS_FILENAME),
                    _file_sig(mem_dir / chatmarkup_core.FRAGMENTS_FILENAME),
                    _file_sig(mem_dir / memory_lineage.LINEAGE_FILENAME),
                )
                cached = self._per_chat.get(key)
                force_agent = self._dirty_all or (agent_id in self._dirty_agents)
                if (
                    cached is not None
                    and not force_agent
                    and cached.folder == folder
                    and cached.meta_sig == meta_sig
                    and cached.mem_sigs == mem_sigs
                ):
                    next_per_chat[key] = cached
                else:
                    next_per_chat[key] = self._parse_one_chat(
                        proj_dir_name,
                        agent_id,
                        folder,
                        meta_sig,
                        mem_sigs,
                    )
                    any_rebuilt = True

            self._dirty_all = False
            self._dirty_agents.clear()
            self._per_chat = next_per_chat

            if any_rebuilt:
                self._rebuild_projections()
            return self

    def _rebuild_projections(self) -> None:
        by_chat: dict[str, list[IndexedFragment]] = {}
        by_task: dict[str, list[IndexedFragment]] = {}
        by_direct_core: dict[str, list[IndexedFragment]] = {}
        inh_map: dict[str, dict[str, Any]] = {}
        inv_by: dict[str, list[dict[str, Any]]] = {}

        for (_proj, agent_id), st in sorted(self._per_chat.items()):
            if st.fragments:
                existing_frags = by_chat.setdefault(agent_id, [])
                existing_frags.extend(st.fragments)
                existing_frags.sort(key=lambda f: natural_fragment_key(f.fragment_id))

            for frag in st.fragments:
                for btk in frag.tasks:
                    by_task.setdefault(btk, []).append(frag)
                for cid in frag.cores:
                    by_direct_core.setdefault(cid, []).append(frag)

            if st.lineage_doc is not None:
                inh_map[agent_id] = st.lineage_doc

            for edge in st.outgoing_invalidations:
                inv_by.setdefault(edge["target"], []).append(edge)

        for t_list in by_task.values():
            t_list.sort(key=_fragment_chrono_key)
        for c_list in by_direct_core.values():
            c_list.sort(key=_fragment_chrono_key)
        for e_list in inv_by.values():
            e_list.sort(key=_edge_chrono_key)

        self._by_chat = by_chat
        self._by_task = by_task
        self._by_direct_core = by_direct_core
        self._inherited_from = inh_map
        self._invalidated_by = inv_by

    def fragments_for_core(
        self,
        store: ViewStore,
        project: str,
        core_id: str,
    ) -> list[IndexedFragment]:
        """Return deduplicated fragments for an active visible core (``status == 'view'``) in ``project``.

        Dynamically unites ``by_direct_core[core_id]`` with ``by_task[tk]`` for all tasks linked to
        ``core_id`` via ``corelib.task_index(store, project)``. Hidden/off cores return ``[]``.
        """
        proj = (project or "").strip()
        cid = (core_id or "").strip()
        if not proj or not cid:
            return []

        core = corelib.core_of(store, cid)
        if core is None:
            return []
        if str(core.get("project") or "") != proj or str(core.get("status") or "") != "view":
            return []

        t_index = corelib.task_index(store, proj)
        linked_tasks: set[str] = set()
        for raw_tid, core_entries in t_index.items():
            if any(c.get("id") == cid for c in core_entries):
                btk = normalize_task_id(raw_tid)
                if btk:
                    linked_tasks.add(btk)

        visible_agents = memberships.listed_in(store, proj)

        with self._lock:
            self.refresh()
            merged: dict[tuple[str, str], IndexedFragment] = {}
            for frag in self._by_direct_core.get(cid, ()):
                if frag.project == proj or frag.chat_id in visible_agents:
                    merged[(frag.chat_id, frag.fragment_id)] = frag
            for btk in linked_tasks:
                for frag in self._by_task.get(btk, ()):
                    if frag.project == proj or frag.chat_id in visible_agents:
                        merged[(frag.chat_id, frag.fragment_id)] = frag

        out = list(merged.values())
        out.sort(key=_fragment_chrono_key)
        return out


_REGISTRY_LOCK = threading.Lock()
_INDEX_REGISTRY: dict[str, MemoryIndex] = {}


def _root_key(data_root: str | os.PathLike[str]) -> str:
    p = Path(data_root)
    try:
        return os.fspath(p.resolve())
    except OSError:
        return os.fspath(p)


def access_index(data_root: str | os.PathLike[str]) -> MemoryIndex:
    """Return the registered index without refreshing it, for access epoch checks only."""
    key = _root_key(data_root)
    with _REGISTRY_LOCK:
        idx = _INDEX_REGISTRY.get(key)
        if idx is None:
            idx = MemoryIndex(Path(data_root))
            _INDEX_REGISTRY[key] = idx
    return idx


def get_memory_index(data_root: str | os.PathLike[str]) -> MemoryIndex:
    """Return the thread-safe incremental ``MemoryIndex`` for ``data_root`` (refreshed P10-purely)."""
    idx = access_index(data_root)
    idx.refresh()
    return idx


def bump_access_epoch(data_root: str | os.PathLike[str]) -> int:
    """Increment and return ``data_root``'s monotonic ``access_epoch`` (on chatmove, chat deletion, membership edits)."""
    return access_index(data_root).bump_access_epoch()


def invalidate_chat(data_root: str | os.PathLike[str], project: str = "", agent_id: str = "") -> None:
    """Mark one chat (or all chats when ``agent_id`` is empty) dirty in the cached ``MemoryIndex`` if loaded."""
    _ = project
    key = _root_key(data_root)
    with _REGISTRY_LOCK:
        idx = _INDEX_REGISTRY.get(key)
    if idx is not None:
        idx.invalidate(agent_id=agent_id)
