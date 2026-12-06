#!/usr/bin/env python3
"""Check docs/api.md against the routes the server actually publishes.

Two checks, both comparing methods and shape-normalised paths (``{anything}`` → ``{}``):

- **missing** — a published route the document never names.
- **stale**   — a method or path the document names that the server does not publish.

The spec comes from the running server (``GET /openapi.json`` on
``http://127.0.0.1:8123``) when it matches the working tree, and from the
working tree itself otherwise — a long-running server can be behind the
code. Run it from the repository root::

    backend/.venv/bin/python scripts/check_api_doc.py

The check expands the generic routes in the Entries section for its lens table.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

LIVE_SCHEMA_TIMEOUT_S = 5

REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "api.md"
LIVE = "http://127.0.0.1:8123/openapi.json"
HTTP_METHODS = frozenset("GET HEAD POST PUT PATCH DELETE OPTIONS TRACE".split())
METHOD = "|".join(sorted(HTTP_METHODS))
API_PATH = r"/api/[A-Za-z0-9_{}:/-]+"
Route = tuple[str, str]


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.rstrip("/"))


def _live() -> dict | None:
    try:
        with urllib.request.urlopen(LIVE, timeout=LIVE_SCHEMA_TIMEOUT_S) as r:
            return json.load(r)["paths"]
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return None


def _tree() -> dict | None:
    sys.path.insert(0, str(REPO / "backend"))
    try:
        from backend.server import create_app  # type: ignore
    except Exception:
        return None
    with tempfile.TemporaryDirectory() as folder:
        app = create_app(data_root=Path(folder), watch=False, run_monitor=False)
        return app.openapi()["paths"]


def _operations(paths: dict) -> set[Route]:
    return {(method.upper(), _norm(path)) for path, item in paths.items()
            for method in item if method.upper() in HTTP_METHODS}


def _documented(doc: str) -> set[Route]:
    named = {(method, _norm(path)) for method, path in re.findall(rf"\b({METHOD})\s+`?({API_PATH})", doc)}
    section = re.search(r"(?ms)^## Entries[ \t]*\n(.*?)(?=^## |\Z)", doc)
    if section is None:
        return named
    entries = section[1]
    templates = re.findall(rf"(?m)^({METHOD})[ \t]+(/api/<base>[A-Za-z0-9_{{}}:/-]*)", entries)
    for column in re.findall(r"(?m)^\|[ \t]*(`/api/[^|\n]+)\|", entries):
        base, *routes = re.findall(API_PATH, column)
        paths = {_norm(path) for path in (base, *routes)}
        for method, template in templates:
            path = _norm(template.replace("/api/<base>", base, 1))
            if path in paths:
                named.add((method, path))
    return named


def _shown(routes: set[Route]) -> list[str]:
    return sorted(f"{method} {path}" for method, path in routes)


def main() -> int:
    live_paths, tree_paths = _live(), _tree()
    paths = tree_paths if tree_paths is not None else live_paths
    if paths is None:
        print("no spec: the server is down and the tree would not import")
        return 2
    source = "the working tree" if tree_paths is not None else "the running server"
    real = _operations(paths)
    if tree_paths is not None and live_paths is not None:
        live = _operations(live_paths)
        if live != real:
            print(f"note: the server on :8123 differs from the tree — "
                  f"missing {_shown(real - live)}, extra {_shown(live - real)}")
    doc = DOC.read_text(encoding="utf-8")
    named = _documented(doc)
    stale_methods = named - real
    bare_paths = {_norm(path) for path in re.findall(API_PATH, doc)} - {path for _, path in named}
    missing = _shown(real - named)
    stale = _shown(stale_methods) + sorted(bare_paths - {path for _, path in real})
    print(
        f"Checked against /openapi.json ({source}) on {date.today().isoformat()}: "
        f"{len(real)} method/path pairs, {len(missing)} missing, {len(stale)} stale"
    )
    for p in missing:
        print("  missing:", p)
    for p in stale:
        print("  stale:  ", p)
    return 1 if (missing or stale) else 0


if __name__ == "__main__":
    raise SystemExit(main())
