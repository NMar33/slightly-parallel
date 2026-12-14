"""An optional caller key identifies one write without relying on its clock."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .file_safety import acquire_flock, atomic_write_json, cleanup_boundary, contains_linux_mount, safe_read_json
from .mcp_args import REQUEST_ID_RULE, valid_request_id


AUTOMATIC = "automatic_request"


def digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def key(body: dict, actor: str) -> str:
    """Scope a supplied ID to the recorded writer and leave unkeyed calls alone."""
    if "request_id" not in body:
        return ""
    value = body["request_id"]
    if not valid_request_id(value):
        raise HTTPException(status_code=422, detail=REQUEST_ID_RULE)
    return digest([actor, value])


def conflict() -> HTTPException:
    return HTTPException(status_code=409, detail="request_id was already used for a different write")


def _reservation_path(root: Path, resource: str, key: str) -> Path:
    return root / "write_requests" / resource / f"{key}.json"


def serialized(root: Path, resource: str, key: str):
    """Serialize the choice between a new explicit ID and a legacy target."""
    return acquire_flock(_shard(root, resource, key, "intent"), mode="a")


def _shard(root: Path, resource: str, key: str, kind: str) -> Path:
    # Stable locks may have waiters even when the receipt itself expires.
    return root / "write_requests" / resource / f".{key[:1]}.{kind}.lock"


def reservation(root: Path, resource: str, key: str, payload: str) -> dict | None:
    with acquire_flock(_shard(root, resource, key, "receipt"), mode="a"):
        return _read(_reservation_path(root, resource, key), payload)


def _read(path: Path, payload: str) -> dict | None:
    try:
        prior = safe_read_json(path, retries=0)
    except FileNotFoundError:
        return None
    if prior["payload"] != payload:
        raise conflict()
    # A repeated request starts a fresh retry window.
    path.touch(exist_ok=True)
    return prior


def reserve(root: Path, resource: str, key: str, payload: str, candidate: str, *,
            detail: dict | None = None, accepted: bool = False) -> str:
    """Keep a stable target for writes that publish more than one record."""
    path = _reservation_path(root, resource, key)
    with acquire_flock(_shard(root, resource, key, "receipt"), mode="a"):
        prior = _read(path, payload)
        if prior is None:
            prior = {"payload": payload, "target": candidate, **({"detail": detail} if detail else {})}
            atomic_write_json(path, {**prior, **({"accepted": True} if accepted else {})})
        elif accepted and not prior.get("accepted"):
            atomic_write_json(path, {**prior, "accepted": True})
        return prior["target"]


def prune(root: Path, *, cutoff: float) -> None:
    parent = root / "write_requests"
    if not parent.is_dir() or cleanup_boundary(parent) or contains_linux_mount(parent):
        return
    for folder in parent.iterdir():
        if cleanup_boundary(folder) or not folder.is_dir() or folder.name in ("now-create", "task_ops"):
            continue
        for path in folder.iterdir():
            match = re.fullmatch(r"([0-9a-f]{64})\.(json|lock|intent\.lock)", path.name)
            if not match or cleanup_boundary(path) or not path.is_file() or path.stat().st_mtime >= cutoff:
                continue
            key = match[1]
            with serialized(root, folder.name, key), acquire_flock(_shard(root, folder.name, key, "receipt"), mode="a"):
                if not cleanup_boundary(folder) and path.is_file() and not cleanup_boundary(path) and path.stat().st_mtime < cutoff:
                    path.unlink()


def maintain(root: Path) -> None:
    from .app_settings import load

    hours = load(root).get("storage.write_request_hours", 24)
    prune(root, cutoff=time.time() - hours * 3600)
