"""Registered project folders shared by capture and the operator view."""
import csv
from pathlib import Path


def resolve_project(data_root: Path, cwd: str, *, unique: bool = False) -> str:
    """Project code whose registered folder contains ``cwd`` (longest wins).

    Capture uses the first row on ties. A server requesting unique ownership
    gets an empty code for equally specific matches across projects.
    """
    if not cwd:
        return ""
    try:
        cwd_path = Path(cwd).resolve()
    except (OSError, RuntimeError, ValueError):
        return ""
    best_code, best_len = "", -1
    ambiguous = False
    try:
        # Read as backend csvio.read_rows does (it cannot be imported here):
        # a BOM and spaced header cells name the same columns, else every
        # event resolved to no project and was dropped.
        with open(data_root / "integrations.csv", encoding="utf-8-sig", newline="") as fh:
            rd = csv.DictReader(fh)
            rd.fieldnames = [f.strip() for f in rd.fieldnames or []]
            for row in rd:
                raw = (row.get("path") or "").strip()
                code = (row.get("project") or "").strip()
                if not raw or not code:
                    continue
                try:
                    folder = Path(raw).resolve()
                except (OSError, RuntimeError, ValueError):
                    continue
                if cwd_path != folder and folder not in cwd_path.parents:
                    continue
                size = len(str(folder))
                if size > best_len:
                    best_code, best_len, ambiguous = code, size, False
                elif size == best_len and code != best_code:
                    ambiguous = True
    except OSError:
        return ""
    return "" if unique and ambiguous else best_code
