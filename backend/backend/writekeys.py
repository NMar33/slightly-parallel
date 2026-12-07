"""An optional caller key identifies one write without relying on its clock."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .file_safety import acquire_flock, atomic_write_json, safe_read_json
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
    return acquire_flock(_reservation_path(root, resource, key).with_suffix(".intent.lock"), mode="a")


def reservation(root: Path, resource: str, key: str, payload: str) -> dict | None:
    try:
        prior = safe_read_json(_reservation_path(root, resource, key), retries=0)
    except FileNotFoundError:
        return None
    if prior["payload"] != payload:
        raise conflict()
    return prior


def reserve(root: Path, resource: str, key: str, payload: str, candidate: str, *,
            detail: dict | None = None, accepted: bool = False) -> str:
    """Keep a stable target for writes that publish more than one record."""
    path = _reservation_path(root, resource, key)
    with acquire_flock(path.with_suffix(".lock"), mode="a"):
        prior = reservation(root, resource, key, payload)
        if prior is None:
            prior = {"payload": payload, "target": candidate, **({"detail": detail} if detail else {})}
            atomic_write_json(path, {**prior, **({"accepted": True} if accepted else {})})
        elif accepted and not prior.get("accepted"):
            atomic_write_json(path, {**prior, "accepted": True})
        return prior["target"]
