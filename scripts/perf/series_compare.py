"""The series' invariant: the live server's catalogue equals a catalogue built
from scratch from the same files (tk_f6cf2e16).

A digest of a catalogue is, per table and view, the row count and the sha256
of its rows: each row as canonical JSON (columns by name), the row hashes
sorted, so the order a build wrote them in does not count. turn_prints'
cluster column is a label chosen while clustering; two builds of the same
files may name the same clusters differently, so it is replaced by the
cluster's members (the smallest print id in it) before hashing: the
partition is compared, not its names.

The live digest comes from a scratch server started with series_app:app,
which answers GET /series/catalogue; the cold one from a new ViewStore over
the same data root, built here.

    python scripts/perf/series_compare.py --base http://127.0.0.1:PORT --data DATA [--out DIR]

prints the report as JSON and exits 1 on a mismatch.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

#: Tables whose rows name a cluster by a label the build picks.
CLUSTER_COLUMNS = {"turn_prints": ("cluster", "print")}

#: Relations the comparison leaves out: build bookkeeping, not data.
SKIPPED_PREFIXES = ("_sp_",)
SKIPPED_SUFFIXES = ("__n", "__c")

#: How long a read-out of the live catalogue (a settle, a full walk, a digest) may take.
READOUT_TIMEOUT_S = 600.0


def _plain(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return value


def _row_hash(row: dict[str, Any]) -> str:
    text = json.dumps({k: _plain(v) for k, v in row.items()}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_rows(table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows with build-chosen labels replaced by what they stand for."""
    if table not in CLUSTER_COLUMNS:
        return rows
    label, member = CLUSTER_COLUMNS[table]
    first: dict[Any, str] = {}
    for row in rows:
        key = row.get(label)
        name = str(row.get(member))
        if key not in first or name < first[key]:
            first[key] = name
    return [{**row, label: first[row.get(label)] if row.get(label) not in (None, "") else row.get(label)}
            for row in rows]


def relations(query: Callable[[str], list[dict[str, Any]]]) -> list[str]:
    names = [r["table_name"] for r in query(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' ORDER BY table_name")]
    return [n for n in names if not n.startswith(SKIPPED_PREFIXES) and not n.endswith(SKIPPED_SUFFIXES)]


def digest_rows(table: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    hashes = sorted(_row_hash(r) for r in canonical_rows(table, rows))
    whole = hashlib.sha256("\n".join(hashes).encode("ascii")).hexdigest()
    return {"rows": len(hashes), "sha": whole, "row_hashes": hashes}


def digest(query: Callable[[str], list[dict[str, Any]]], names: Iterable[str] | None = None) -> dict[str, Any]:
    """{table: {rows, sha, row_hashes}} for every relation of a catalogue."""
    out: dict[str, Any] = {}
    for name in names if names is not None else relations(query):
        try:
            out[name] = digest_rows(name, query(f'SELECT * FROM "{name}"'))
        except Exception as exc:  # noqa: BLE001 — a relation that cannot be read is a finding
            out[name] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    return out


def missing_writes(store, data_root: Path, writes: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The acknowledged writes this catalogue does not show. The invariant
    compares two readings of the same files, so a write lost in a broken
    file is equal on both sides; this asks for each write by itself.
    A turn: its marker in the turns of its agent's sessions. A task, a note:
    its id in tasks_mutual, notes_mutual. A message: its id in the ledger
    (messages are read from the ledger, not the catalogue)."""
    by_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for w in writes:
        by_kind[w.get("kind") or "turn"].append(w)
    missing: list[dict[str, Any]] = []
    if by_kind["turn"]:
        texts: dict[str, list[str]] = defaultdict(list)
        for r in store.query("SELECT agent_id, turns_json FROM sessions"):
            texts[str(r["agent_id"])].append(str(r["turns_json"] or ""))
        for w in by_kind["turn"]:
            if not any(w["marker"] in t for t in texts.get(w["agent"], [])):
                missing.append({"kind": "turn", "agent": w["agent"], "marker": w["marker"]})
    for kind, relation in (("task", "tasks_mutual"), ("note", "notes_mutual")):
        if by_kind[kind]:
            ids = {str(r["id"]) for r in store.query(f'SELECT id FROM "{relation}"')}
            missing += [{"kind": kind, "id": w["id"]} for w in by_kind[kind] if w["id"] not in ids]
    if by_kind["message"]:
        sys.path.insert(0, str(ROOT / "backend"))
        from backend import msgledger

        missing += [{"kind": "message", "id": w["id"]} for w in by_kind["message"]
                    if msgledger.find(data_root, w["id"]) is None]
    return missing


def store_digest(store) -> dict[str, Any]:
    return digest(store.query)


def cold_digest(data: Path) -> dict[str, Any]:
    """A new catalogue built from the files alone."""
    sys.path.insert(0, str(ROOT / "backend"))
    from backend.db import ViewStore

    store = ViewStore(data)
    store.rebuild()
    return store_digest(store)


def live_digest(base: str, *, settle_s: float = 150.0, full: bool = False, timeout_s: float = READOUT_TIMEOUT_S) -> dict[str, Any]:
    url = f"{base}/series/catalogue?settle={settle_s}&full={int(full)}"
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=timeout_s) as answer:
        return json.load(answer)


def diff(live: dict[str, Any], cold: dict[str, Any]) -> list[dict[str, Any]]:
    """The relations that differ, with how many rows each side has alone."""
    found = []
    for name in sorted(set(live) | set(cold)):
        a, b = live.get(name), cold.get(name)
        if a is None or b is None:
            found.append({"table": name, "only_in": "live" if b is None else "cold"})
        elif "error" in a or "error" in b:
            found.append({"table": name, "error_live": a.get("error"), "error_cold": b.get("error")})
        elif a["sha"] != b["sha"]:
            left, right = defaultdict(int), defaultdict(int)
            for h in a["row_hashes"]:
                left[h] += 1
            for h in b["row_hashes"]:
                right[h] += 1
            found.append({"table": name, "rows_live": a["rows"], "rows_cold": b["rows"],
                          "only_live": sum(max(0, n - right[h]) for h, n in left.items()),
                          "only_cold": sum(max(0, n - left[h]) for h, n in right.items())})
    return found


def export_parquet(query: Callable[[str], list[dict[str, Any]]], names: Iterable[str], out: Path) -> None:
    """Each relation's rows to out/<name>.parquet (for reading a mismatch later)."""
    import duckdb

    out.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(":memory:")
    try:
        for name in names:
            rows = query(f'SELECT * FROM "{name}"')
            path = out / f"{name}.parquet"
            if not rows:
                path.write_bytes(b"")
                continue
            con.execute("CREATE OR REPLACE TEMP TABLE r AS SELECT * FROM read_json_auto(?)",
                        [_json_lines(rows, out / f".{name}.jsonl")])
            con.execute(f"COPY r TO '{_sql_path(path)}' (FORMAT parquet)")
            (out / f".{name}.jsonl").unlink(missing_ok=True)
    finally:
        con.close()


def _json_lines(rows: list[dict[str, Any]], path: Path) -> str:
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps({k: _plain(v) for k, v in r.items()}, ensure_ascii=False, default=str) + "\n")
    return str(path)


def _sql_path(path: Path) -> str:
    return str(path).replace("'", "''")


def compare(base: str, data: Path, out_dir: Path | None = None, *, settle_s: float = 150.0) -> dict[str, Any]:
    """The live catalogue against a cold one over the same files.

    The server is first left to settle (no build running, no change noted)
    so a told change has been built. On a mismatch the live side is asked
    once more after a full walk: «healed» means only a lost change was
    behind it (the walk every FULL_WALK_EVERY_S catches those), «persistent»
    a wrong catalogue. Both sides go to out_dir as Parquet on any mismatch."""
    started = time.monotonic()
    answer = live_digest(base, settle_s=settle_s)
    live = answer["tables"]
    cold = cold_digest(data)
    found = diff(live, cold)
    report: dict[str, Any] = {"equal": not found, "settled": answer["settled"], "relations": len(cold),
                              "rows": sum(v.get("rows", 0) for v in cold.values()), "differences": found}
    if found:
        healed = not diff(live_digest(base, settle_s=settle_s, full=True)["tables"], cold)
        report["after_full_walk"] = "healed" if healed else "persistent"
        if out_dir is not None:
            names = [d["table"] for d in found]
            report["saved"] = _save_both(base, data, names, out_dir)
    report["seconds"] = round(time.monotonic() - started, 1)
    return report


def _save_both(base: str, data: Path, names: list[str], out_dir: Path) -> str:
    url = f"{base}/series/catalogue/export?dir={urllib.parse.quote(str(out_dir / 'live'))}&tables={','.join(names)}"
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=READOUT_TIMEOUT_S) as answer:
        answer.read()
    sys.path.insert(0, str(ROOT / "backend"))
    from backend.db import ViewStore

    store = ViewStore(data)
    store.rebuild()
    export_parquet(store.query, names, out_dir / "cold")
    return str(out_dir)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True, help="the scratch server started with series_app:app")
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--out", type=Path, help="where both catalogues go as Parquet on a mismatch")
    ap.add_argument("--settle", type=float, default=150.0)
    args = ap.parse_args(argv)
    report = compare(args.base.rstrip("/"), args.data, args.out, settle_s=args.settle)
    print(json.dumps(report, indent=1))
    return 0 if report["equal"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
