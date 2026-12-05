"""Keep the documented HTTP method as well as the route path."""

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def checker():
    path = Path(__file__).resolve().parents[2] / "scripts" / "check_api_doc.py"
    spec = importlib.util.spec_from_file_location("check_api_doc", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("methods", "stale"), [
    ({"POST"}, True),
    ({"GET", "POST"}, False),
])
def test_path_coverage_cannot_hide_a_missing_method(checker, monkeypatch, tmp_path, capsys, methods, stale):
    path = "/api/example/{item_id}"
    doc = tmp_path / "api.md"
    doc.write_text("Read it with GET /api/example/{id}.\n", encoding="utf-8")
    monkeypatch.setattr(checker, "DOC", doc)
    monkeypatch.setattr(checker, "_live", lambda: None)
    monkeypatch.setattr(checker, "_tree", lambda: {path: {method.lower(): {} for method in methods}})

    assert checker.main() == 1
    output = capsys.readouterr().out
    assert "missing: POST /api/example/{}" in output
    assert ("stale:   GET /api/example/{}" in output) is stale


def test_lens_table_expands_the_documented_templates(checker):
    doc = """## Entries

```
GET /api/<base>
GET /api/<base>/{id}
POST /api/<base>
POST /api/<base>/{id}/update
```

| Lens · routes | Extra list filters |
|---|---|
| `/api/notes` · `/api/notes/{id}` | tag |

## Other

See also `/api/notes/import`.
"""
    assert checker._documented(doc) == {
        ("GET", "/api/notes"), ("GET", "/api/notes/{}"), ("POST", "/api/notes"),
    }
