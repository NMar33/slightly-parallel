"""Bounded, process-local restore packets. Durable hook debt survives eviction or restart."""
from __future__ import annotations

import json
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import chatmarkup_core, chatmemory as cm, hookshared, memory_pack_engine, memory_telemetry
from .db import ViewStore

TTL_SECONDS = 900
MAX_PACKETS = 64
MAX_PACKET_BYTES = 2_000_000
PAGE_BYTES = 10_000  # Leave room for the MCP envelope and client token limits.
LOCK_COUNT = 32
_LOCKS = tuple(threading.Lock() for _ in range(LOCK_COUNT))
_guard = threading.Lock()


def _pages(text: str) -> tuple[str, ...]:
    # Measure the same JSON string as the MCP text envelope. Escaped controls
    # can occupy six bytes, so a raw UTF-8 byte limit alone is insufficient.
    start = 0
    pages = []
    while start < len(text):
        end = min(start + PAGE_BYTES, len(text))
        while True:
            part = text[start:end]
            size = len(json.dumps(part, ensure_ascii=False).encode()) - 2
            if size <= PAGE_BYTES:
                break
            end = start + max(1, len(part) * PAGE_BYTES // size)
        pages.append(part)
        start = end
    return tuple(pages)


@dataclass
class Packet:
    root: Path
    caller: str
    project: str
    key: tuple[str, ...]
    read_id: str
    chars: int
    meta: dict[str, Any]
    expires: float
    cursors: tuple[str, ...]
    pages: tuple[str, ...]
    through: int = -1
    delivered: bool = False


_packets: OrderedDict[str, Packet] = OrderedDict()


def _prune() -> None:
    now = time.monotonic()
    for rid in [rid for rid, item in _packets.items() if item.expires <= now]:
        del _packets[rid]


def _authorize(store: ViewStore, item: Packet) -> Path:
    request = cm._MemoryRequest(store)
    project, folder = cm._resolve_chat_folder(store, item.caller, item.project, request=request)
    snapshot = request.snapshot()
    try:
        info = memory_pack_engine.validate_expand_read_slice(
            store.data_root, read_id=item.read_id, caller_chat=item.caller,
            target_chat=item.caller, snapshot=snapshot,
        )
    except memory_pack_engine.SliceExpiredError as exc:
        raise cm.ChatMemoryRefused(str(exc), status_code=exc.status_code) from exc
    for chat in {item.caller, *info["allowed_cutoffs"]}:
        cm._read_state(store, project, chat, False, snapshot)
    request.validate(store)
    return folder


def offer(store: ViewStore, aid: str, body: dict, projects: tuple[str, ...]) -> dict:
    """Serialize retries for the same owner, without holding the cache lock over I/O."""
    root = Path(store.data_root).resolve()
    project = body.get("project") or projects[0]
    if aid != body.get("agent_id") or aid != body.get("caller_chat") or project not in projects:
        raise cm.ChatMemoryRefused("restore caller or project mismatch", status_code=403)
    raw = body.get("delivery_key")
    if not isinstance(raw, list) or len(raw) != 2 or not all(isinstance(k, str) and k.strip() for k in raw):
        raise cm.ChatMemoryRefused("a restore needs a two-part delivery_key")
    key = tuple(raw)
    with _LOCKS[hash(aid) % len(_LOCKS)]:
        with _guard:
            _prune()
            existing = next((p for p in _packets.values() if
                             (p.root, p.caller, p.project, p.key) == (root, aid, project, key)), None)
        if existing:
            try:
                _authorize(store, existing)
            except cm.ChatMemoryRefused:
                with _guard:
                    _packets.pop(existing.read_id, None)
            else:
                return {"read_id": existing.read_id, "meta": existing.meta}
        result = cm.assemble_memory_context(store, aid, body, hook_projects=projects)
        text = result["packet"]
        if not text.strip() or len(text.encode()) > MAX_PACKET_BYTES:
            raise cm.ChatMemoryRefused("invalid restore packet size", status_code=409)
        pages = _pages(text)
        cursors = ("", *(secrets.token_hex(16) for _ in range(1, len(pages))))
        packet = Packet(root, aid, project, key, result["read_id"], len(text), result["meta"],
                        time.monotonic() + TTL_SECONDS, cursors, pages)
        with _guard:
            _packets[packet.read_id] = packet
            while len(_packets) > MAX_PACKETS:
                _packets.popitem(last=False)
        return {"read_id": packet.read_id, "meta": packet.meta}


def _finish(folder: Path, item: Packet, store: ViewStore) -> None:
    path = folder / "memory" / "pending_restore.json"
    if path.exists():
        with hookshared.locked(path.parent / "restore") as held:
            if not held:
                raise cm.ChatMemoryRefused("restore checkpoint busy", status_code=409)
            if _authorize(store, item) != folder:
                raise cm.ChatMemoryRefused("chat moved during delivery", status_code=409)
            doc = hookshared.read_restore_doc(path)
            selected = [e for e in doc["pending"] if e.get("read_id") == item.read_id]
            if selected:
                compact = next((e for e in selected if e["entry_mode"] == "compact"), None)
                if compact:
                    at = compact.get("compact_at") or 0
                    record = {
                        "at": hookshared.now_dt().isoformat(), "at_epoch": max(hookshared.now_epoch(), at),
                        "compact_at": at, "via": "chat_memory", "source": "memory_context",
                        "delivery_key": list(item.key), "read_id": item.read_id,
                        "given": [], "left_out": [], "chars": item.chars,
                    }
                    if not any(r.get("read_id") == item.read_id for r in hookshared.carried_deliveries(folder)):
                        hookshared.append_locked(folder / hookshared.CARRIED_FILE, json.dumps(record) + "\n")
                hookshared.finish_restore(doc, [e["delivery_key"] for e in selected], item.read_id)
                chatmarkup_core.atomic_write_json(path, doc)
    memory_telemetry.ack_memory_delivery(
        item.root, project=item.project, caller_chat=item.caller,
        delivery_key=list(item.key), read_id=item.read_id,
    )
    item.delivered = True


def fetch(store: ViewStore, aid: str, body: dict) -> dict:
    """Only a sequential final MCP page counts. Earlier pages can be replayed safely."""
    rid = body.get("read_id")
    cursor = body.get("cursor", "")
    if not isinstance(rid, str) or not hookshared.valid_restore_id(rid) or not isinstance(cursor, str):
        raise cm.ChatMemoryRefused("invalid read_id or cursor")
    with _LOCKS[hash(aid) % len(_LOCKS)]:
        with _guard:
            _prune()
            item = _packets.get(rid)
        if item is None:
            raise cm.ChatMemoryRefused("slice_expired: retry on the next prompt", status_code=409)
        if (Path(store.data_root).resolve(), aid, body.get("agent_id"), body.get("project")) != (
            item.root, item.caller, item.caller, item.project,
        ):
            raise cm.ChatMemoryRefused("restore belongs to another chat or project", status_code=403)
        if cursor not in item.cursors or (index := item.cursors.index(cursor)) > item.through + 1:
            raise cm.ChatMemoryRefused("invalid or out-of-order cursor")
        folder = _authorize(store, item)
        next_cursor = item.cursors[index + 1] if index + 1 < len(item.cursors) else None
        if not next_cursor and not item.delivered:
            try:
                _finish(folder, item, store)
            except (OSError, hookshared.RestoreStateError, chatmarkup_core.MemoryStorageError) as exc:
                raise cm.ChatMemoryRefused("restore checkpoint unavailable", status_code=409) from exc
        item.through = max(item.through, index)
        return {"read_id": rid, "packet": item.pages[index],
                "next_cursor": next_cursor}
