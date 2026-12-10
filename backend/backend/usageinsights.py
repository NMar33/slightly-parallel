"""The Usage page's feed of insights: short messages about how the plan limits
were used, kept in ``<data root>/.usage/insights.json``.

A message is written once and keeps its numbers. The feed gets at most one
ordinary message a day (the heaviest kind not shown in the last seven days),
and a message for each 5-hour window that ran out in the last three days, at
most two a day. The first GET of the day can add an ordinary message.
Later reads can add caps as new limits readings arrive. The operator pins a message, hides
one, or hides every message that is not pinned.

The texts are the page's (frontend features/usage/LimitsAnalysis.tsx,
``said``): a message here holds its kind and its numbers.
"""

from __future__ import annotations

import copy

import json
import logging
import secrets
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import file_safety, usageanalysis, usagelib

log = logging.getLogger("backend.usageinsights")

FILE = "insights.json"
REPEAT_DAYS = 7
CAP_DAYS = 3
CAPS_A_DAY = 2
KNOWN_KINDS = frozenset({"model", "context", "resume", "helpers", "chat", "cheap", "cap"})
LOCK_TIMEOUT_S = file_safety.FILE_LOCK_TIMEOUT_S


class Unreadable(Exception):
    """insights.json is there and cannot be read: nothing is written over it."""


class Busy(Unreadable):
    """The feed's lock could not be acquired within the deadline."""


def _path(data_root: Path) -> Path:
    return Path(data_root) / usagelib.USAGE_DIR / FILE


def _read(data_root: Path, *, strict: bool = False) -> dict[str, Any]:
    """The feed's file; a new one when there is none. A file that cannot be
    read, or is not a feed, raises Unreadable: written back as empty it
    would lose every pinned message."""
    path = _path(data_root)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"items": [], "day": ""}
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(f"{path}: {exc}") from exc
    try:
        got = json.loads(text)
    except ValueError as exc:
        raise Unreadable(f"{path}: {exc}") from exc
    if not isinstance(got, dict) or not isinstance(got.get("items"), list):
        raise Unreadable(f"{path}: not a feed of insights (an object with items)")
    if strict and (any(not isinstance(item, dict) for item in got["items"]) or
                   any(key in got and (type(got[key]) is not int or got[key] < 0)
                       for key in ("retired_count", "retired_hidden")) or
                   got.get("retired_hidden", 0) > got.get("retired_count", 0)):
        raise Unreadable(f"{path}: invalid insight records or retired counts")
    got["items"] = [i for i in got["items"] if isinstance(i, dict)]
    return got


@contextmanager
def _held(data_root: Path) -> Iterator[None]:
    lock = file_safety.lock_path(_path(data_root))
    with ExitStack() as stack:
        try:
            stack.enter_context(file_safety.acquire_flock(lock, timeout_s=LOCK_TIMEOUT_S))
        except file_safety.FileSafetyError as exc:
            raise Busy("the insights file is busy. Try again shortly.") from exc
        yield


def _write(data_root: Path, doc: dict[str, Any]) -> None:
    # A unique temp name beside the file, replaced patiently on Windows, deleted on a failure.
    file_safety.atomic_write(_path(data_root), json.dumps(doc, ensure_ascii=False, indent=1))


def prune(root: Path, *, days: int, ref: datetime) -> None:
    """Keep pinned messages and the recent history that prevents repeats."""
    path = _path(root)
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        return
    cutoff = ref - timedelta(days=max(days, REPEAT_DAYS, CAP_DAYS))
    with _held(root):
        doc = _read(root, strict=True)
        kept, retired, hidden = [], 0, 0
        for item in doc["items"]:
            at = usagelib._moment(item.get("at"))
            kind = item.get("kind")
            if not isinstance(kind, str) or kind not in KNOWN_KINDS or item.get("pinned") or at is None or at >= cutoff:
                kept.append(item)
            else:
                retired += 1
                hidden += bool(item.get("hidden_at"))
        if retired:
            doc["items"] = kept
            doc["retired_count"] = _count(doc, "retired_count") + retired
            doc["retired_hidden"] = _count(doc, "retired_hidden") + hidden
            _write(root, doc)


def _count(doc: dict[str, Any], key: str) -> int:
    value = doc.get(key)
    return value if type(value) is int and value >= 0 else 0


def candidates(a: dict[str, Any]) -> list[dict[str, Any]]:
    """The ordinary messages the analysis supports today, the heaviest first:
    ``[{kind, weight, params}]``; weight is the share of everything used."""
    out: list[dict[str, Any]] = []
    total = (a.get("mix") or {}).get("total_pct") or 0
    if not total:
        return out
    prices = a.get("prices") or []
    price = {p["key"]: p for p in prices if p["key"] != "message"}
    msgs = [p for p in prices if p["key"] == "message"]
    fable = next((p for p in msgs if "fable" in (p.get("model") or "")), None)
    opus = next((p for p in msgs if "opus" in (p.get("model") or "")), None)
    if fable and opus and opus["each_pct"] > 0:
        out.append({"kind": "model", "weight": fable["total_pct"] / total, "params": {
            "k": round(fable["each_pct"] / opus["each_pct"]), "f": fable["each_pct"], "o": opus["each_pct"],
            "n": fable["times"], "total": fable["total_pct"]}})
    big, small = price.get("reply_over_500k"), price.get("reply_under_100k")
    part = {p["key"]: p["pct"] for p in (a.get("mix") or {}).get("parts") or []}
    if big and small and small["each_pct"] > 0:
        out.append({"kind": "context", "weight": part.get("over_500k", 0) / total, "params": {
            "k": round(big["each_pct"] / small["each_pct"]), "big": big["each_pct"], "small": small["each_pct"],
            "n": big["times"], "share": round(part.get("over_500k", 0) / total * 100)}})
    r = price.get("resume")
    if r:
        out.append({"kind": "resume", "weight": r["total_pct"] / total, "params": {
            "each": r["each_pct"], "n": r["times"], "total": r["total_pct"],
            "ctx": (a.get("resumes") or {}).get("avg_context", 0)}})
    h = price.get("helper")
    if h:
        out.append({"kind": "helpers", "weight": h["total_pct"] / total, "params": {
            "share": round(h["total_pct"] / total * 100), "n": h["times"], "each": h["each_pct"], "total": h["total_pct"]}})
    chats = a.get("chats") or []
    if chats and chats[0]["pct"] / total >= 0.15:
        c = chats[0]
        out.append({"kind": "chat", "weight": c["pct"] / total, "params": {
            "share": round(c["pct"] / total * 100), "pct": c["pct"], "title": c["title"], "agent_id": c["agent_id"]}})
    if big and small and small["each_pct"] > 0:
        out.append({"kind": "cheap", "weight": 0.0, "params": {
            "each": small["each_pct"], "k": round(big["each_pct"] / small["each_pct"])}})
    return sorted(out, key=lambda c: -c["weight"])


def caps(a: dict[str, Any], ref: datetime) -> list[dict[str, Any]]:
    """The 5-hour windows of the last three days that ran out."""
    since = ref - timedelta(days=CAP_DAYS)
    out = []
    for w in a.get("history") or []:
        start = usagelib._moment(w.get("start"))
        if w.get("capped") and start is not None and start >= since:
            out.append({"kind": "cap", "key": w["resets_at"], "weight": 1.0, "params": {
                "start": w["start"], "reset": w["resets_at"], "fable": "fable" in (w.get("model") or "")}})
    return out


def _new(kind: str, params: dict[str, Any], at: str, key: str = "") -> dict[str, Any]:
    return {"id": "in_" + secrets.token_hex(4), "at": at, "kind": kind, "key": key, "params": params,
            "pinned": False, "hidden_at": ""}


def _cap_keys(doc: dict[str, Any]) -> set[str]:
    return {i["key"] for i in doc["items"] if i.get("kind") == "cap" and isinstance(i.get("key"), str)}


def _cap_slots(doc: dict[str, Any], ref: datetime) -> int:
    today = ref.date()
    used = sum(
        (at := usagelib._moment(i.get("at"))) is not None and at.date() == today
        for i in doc["items"] if i.get("kind") == "cap"
    )
    return CAPS_A_DAY - used


def _add_caps(doc: dict[str, Any], a: dict[str, Any], ref: datetime) -> list[dict[str, Any]]:
    slots = _cap_slots(doc, ref)
    if slots <= 0:
        return []
    at = ref.replace(microsecond=0).isoformat()
    seen = _cap_keys(doc)
    added = []
    for c in caps(a, ref):
        if c["key"] not in seen:
            added.append(_new("cap", c["params"], at, c["key"]))
            seen.add(c["key"])
            if len(added) == slots:
                break
    doc["items"].extend(added)
    return added


def write_day(doc: dict[str, Any], a: dict[str, Any], ref: datetime) -> list[dict[str, Any]]:
    """Start the day with outstanding caps and the next ordinary message."""
    at = ref.replace(microsecond=0).isoformat()
    items = doc["items"]
    added = _add_caps(doc, a, ref)
    recent = {i.get("kind") for i in items if (usagelib._moment(i.get("at")) or ref) >= ref - timedelta(days=REPEAT_DAYS)}
    for c in candidates(a):
        if c["kind"] not in recent:
            item = _new(c["kind"], c["params"], at)
            items.append(item)
            added.append(item)
            break
    doc["day"] = ref.date().isoformat()
    return added


def _late_cap_analysis(store: Any, root: Path, doc: dict[str, Any], ref: datetime) -> dict[str, Any] | None:
    if _cap_slots(doc, ref) <= 0:
        return None
    # Check the limit readings first. Only a new cap needs chat costs to
    # name its main model, and this read does not refresh the warning units.
    series = usageanalysis._series(root)
    seen = _cap_keys(doc)
    if not any(c["key"] not in seen for c in caps({"history": usageanalysis.history(series, {}, ref)}, ref)):
        return None
    book = usagelib.use_prices(root)
    return {"history": usageanalysis.history(series, usageanalysis._slots(store, book), ref)}


def _refresh_feed(store: Any, root: Path, ref: datetime) -> dict[str, Any]:
    with _held(root):
        doc = _read(root)
        new_day = doc.get("day") != ref.date().isoformat()
        try:
            if new_day:
                a = usagelib.summary(store, None, "7d", now=ref).get("analysis") or {}
            else:
                a = _late_cap_analysis(store, root, doc, ref)
            if a is not None:
                updated = copy.deepcopy(doc)
                added = write_day(updated, a, ref) if new_day else _add_caps(updated, a, ref)
                if new_day or added:
                    _write(root, updated)
                    doc = updated
        except Exception as exc:  # noqa: BLE001 — the next read retries with the saved feed
            log.warning("insights not written, the feed shown as it was: %s", exc)
        return doc


def feed(store: Any, ref: datetime | None = None) -> dict[str, Any]:
    """Add the day's messages and any newly capped windows, then show the feed."""
    root = Path(store.data_root)
    try:
        try:
            doc = _refresh_feed(store, root, ref or usagelib.now())
        except Busy:
            # Writers replace the document atomically. A read of the saved
            # feed is safe here, with all generation deferred to the next GET.
            doc = _read(root)
    except Unreadable as exc:
        log.warning("insights not read, nothing written: %s", exc)
        return {"items": [], "hidden": 0}
    shown = [i for i in doc["items"] if not i.get("hidden_at")]
    shown.sort(key=lambda i: str(i.get("at") or ""), reverse=True)
    shown.sort(key=lambda i: not i.get("pinned"))     # stable: pinned on top, each part newest first
    return {"items": shown, "hidden": _count(doc, "retired_hidden") + len(doc["items"]) - len(shown)}


def change(store: Any, item_id: str, *, pinned: bool | None = None, hide: bool = False) -> dict[str, Any]:
    root = Path(store.data_root)
    with _held(root):
        doc = _read(root)
        item = next((i for i in doc["items"] if i.get("id") == item_id), None)
        if item is None:
            raise LookupError(item_id)
        if pinned is not None:
            item["pinned"] = bool(pinned)
        if hide:
            item["hidden_at"] = usagelib.now().replace(microsecond=0).isoformat()
            item["pinned"] = False
        _write(root, doc)
    return item


def clear(store: Any) -> int:
    """Hide every message that is not pinned; how many."""
    root = Path(store.data_root)
    with _held(root):
        doc = _read(root)
        at = usagelib.now().replace(microsecond=0).isoformat()
        n = 0
        for i in doc["items"]:
            if not i.get("pinned") and not i.get("hidden_at"):
                i["hidden_at"] = at
                n += 1
        _write(root, doc)
    return n
