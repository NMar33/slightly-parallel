"""Entry points: #entrypoint in a chat becomes an ep_ record, open; the
agent writes its text through the interpretation route; the operator
closes it; the hook hands out the same id the server mints."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import entrypointlib, keeplib
from backend.db import ViewStore
from backend.docs_md import read_detail
from backend.server import create_app
from tests.conftest import choose_new_topic, make_chat

AGENT = "cc-abc12345"
TEXT = (
    "## What\nThe install film, the first how-to.\n\n## Where\n- brand/channel/videos/install-voiced.mp4\n\n"
    "## How\nStudio → Install → render MP4.\n\n## State\nVoiced; not uploaded.\n\n## Next\n- upload\n"
)


def _hook():
    path = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "capture.py"
    spec = importlib.util.spec_from_file_location("capture_hook_ep", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["capture_hook_ep"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


TURNS = [
    ("2026-09-01T10:00:00", "one", "a1"),
    ("2026-09-01T10:01:00", "#entrypoint the install film: put the video work and the launch page in", "noted"),
    ("2026-09-01T10:02:00", "three", "a3"),
]


def test_the_tag_makes_nothing_until_the_operator_chooses_then_an_open_entry_point_the_hook_named(
        data_root: Path) -> None:
    make_chat(data_root, "ALPHA", AGENT, TURNS)
    store = ViewStore(data_root=data_root)
    store.rebuild()
    kid = _hook().keep_id("entrypoint", "ALPHA", AGENT, 2)
    assert keeplib.adopt(store) == [kid]
    assert not (data_root / "entrypoints.csv").exists()          # nothing is made yet
    assert choose_new_topic(store, data_root, "ALPHA", AGENT, TURNS) == kid
    row = store.query_one("SELECT * FROM entrypoints_mutual WHERE source = 'captured'")
    assert row["id"] == kid and row["status"] == "open" and row["source_turn"] == 2
    assert row["l1"] == "the install film: put the video work and the launch page in"
    assert row["topic"] == "the install film"                     # the name proposed from the message's head
    assert (data_root / "entrypoints.csv").is_file()


@pytest.mark.parametrize("phase", ["before_history", "before_topic_publish"])
def test_repeating_a_killed_rename_preserves_the_old_entrypoint_name_in_history(
    client: TestClient, data_root: Path, tmp_path: Path, phase: str,
) -> None:
    store = client.app.state.store
    entry_id = choose_new_topic(store, data_root, "ALPHA", AGENT, TURNS)
    original = entrypointlib.name_of(entrypointlib.entry_of(store, entry_id) or {})
    ready = tmp_path / "before-name-step"
    updated = "Release walkthrough"
    code = """
import sys
from pathlib import Path

from backend import entrypointlib
from backend.db import ViewStore

root, entry_id, name, ready, phase = sys.argv[1:]
append = entrypointlib.append_row
rewrite = entrypointlib._rewrite_entry


def stop():
    Path(ready).touch()
    sys.stdin.buffer.read()
    raise AssertionError("interrupted entrypoint rename was released")


def stop_before_history(path, *args, **kwargs):
    if path.name == entrypointlib.NAMES_FILE:
        stop()
    return append(path, *args, **kwargs)


if phase == "before_history":
    entrypointlib.append_row = stop_before_history
else:
    entrypointlib._rewrite_entry = lambda *args, **kwargs: stop()
entrypointlib.set_name(ViewStore(Path(root)), entry_id, {"name": name})
"""
    command = [sys.executable, "-c", code, str(data_root), entry_id, updated, str(ready), phase]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), child.poll()
        finally:
            child.kill()
            child.communicate(timeout=10)

    store.rebuild()
    response = client.post(f"/api/entrypoints/{entry_id}/name", json={"name": updated})
    assert response.status_code == 200, response.text
    assert response.json()["entrypoint"]["topic"] == updated
    changes = [(row["old"], row["new"], row["agent_id"]) for row in entrypointlib.renames(store, entry_id)]
    assert changes == [(original, updated, "operator")]


def test_abandoned_or_torn_entrypoint_rename_leaves_no_phantom_and_repairs_command_id(
    client: TestClient, data_root: Path, tmp_path: Path,
) -> None:
    store = client.app.state.store
    entry_id = choose_new_topic(store, data_root, "ALPHA", AGENT, TURNS)
    original = entrypointlib.name_of(entrypointlib.entry_of(store, entry_id) or {})

    # Interrupted A -> B followed by A -> C leaves no phantom A -> B.
    ready = tmp_path / "abandoned-rename"
    code = """
import sys
from pathlib import Path

from backend import entrypointlib
from backend.db import ViewStore

root, entry_id, name, ready = sys.argv[1:]


def stop(*args, **kwargs):
    Path(ready).touch()
    sys.stdin.buffer.read()
    raise AssertionError("interrupted entrypoint rename was released")


entrypointlib._rewrite_entry = stop
entrypointlib.set_name(ViewStore(Path(root)), entry_id, {"name": name})
"""
    argv = [sys.executable, "-c", code, str(data_root), entry_id, "Abandoned B", str(ready)]
    with subprocess.Popen(argv, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), child.poll()
        finally:
            child.kill()
            child.communicate(timeout=10)

    assert entrypointlib.renames(store, entry_id) == []
    assert client.post(f"/api/entrypoints/{entry_id}/name", json={"name": "Chosen C"}).status_code == 200
    assert [(r["old"], r["new"]) for r in entrypointlib.renames(store, entry_id)] == [(original, "Chosen C")]

    # A torn trailing row in entrypoint_names.csv missing or truncating command_id is repaired on retry.
    names_csv = data_root / entrypointlib.NAMES_FILE
    raw = names_csv.read_bytes()
    names_csv.write_bytes(raw + f"epn_torn,{entry_id},2026-12-10T10:00:00,Chosen C,Final D,{AGENT},cmd_cu".encode())
    entrypointlib.rename(store, entry_id, "Final D", who=AGENT, command_id="cmd_cut_full")
    history = entrypointlib.renames(store, entry_id)
    assert [(r["old"], r["new"], r["command_id"]) for r in history] == [
        (original, "Chosen C", ""),
        ("Chosen C", "Final D", "cmd_cut_full"),
    ]


def test_the_agent_writes_the_text_in_versions_and_the_operator_closes_it(data_root: Path) -> None:
    with TestClient(create_app(data_root=data_root, watch=False)) as client:
        choose_new_topic(client.app.state.store, data_root, "ALPHA", AGENT, TURNS)  # type: ignore[attr-defined]
        listed = client.get("/api/entrypoints?project=ALPHA").json()
        rows = listed.get("entrypoints") or listed.get("items") or []
        assert len(rows) == 1 and rows[0]["status"] == "open"
        eid = rows[0]["id"]

        r = client.post(f"/api/entrypoints/{eid}/interpretation", json={"agent_id": AGENT, "text": TEXT})
        assert r.status_code == 200, r.text
        r = client.post(f"/api/entrypoints/{eid}/interpretation",
                        json={"agent_id": AGENT, "text": TEXT.replace("not uploaded", "uploaded"), "note": "uploaded"})
        assert r.status_code == 200, r.text
        detail = client.get(f"/api/entrypoints/{eid}").json()
        assert detail["metadata"]["versions_n"] == 2
        assert "## State" in detail["kept"]["current"]["text"] and "uploaded" in detail["kept"]["current"]["text"]
        l2, _l3, l4 = read_detail(data_root, detail["metadata"]["md_ref"])
        assert l4.startswith("the install film")

        r = client.post(f"/api/entrypoints/{eid}/update", json={"actor": "operator", "status": "closed", "topic": "The install film"})
        assert r.status_code == 200, r.text
        row = client.get(f"/api/entrypoints/{eid}").json()["metadata"]
        assert row["status"] == "closed" and row["topic"] == "The install film"
        r = client.post(f"/api/entrypoints/{eid}/update", json={"actor": "operator", "status": "resolved"})
        assert r.status_code == 422
        open_only = client.get("/api/entrypoints?project=ALPHA&status=open").json()
        assert not (open_only.get("entrypoints") or open_only.get("items"))


def test_rename_keeps_ep_prefix_check_under_lock(data_root: Path) -> None:
    from backend.csvio import append_row
    from backend.entities import ENTITIES

    ent = ENTITIES["entrypoint"]
    append_row(
        data_root / ent.csv,
        ent.columns,
        {col: "" for col in ent.columns} | {"id": "not_ep_123", "project": "ALPHA", "topic": "Before"},
    )
    store = ViewStore(data_root)
    with pytest.raises(LookupError):
        entrypointlib.rename(store, "not_ep_123", "After", who="operator")
    assert not (data_root / entrypointlib.NAMES_FILE).exists()
    rows = entrypointlib.read_rows(data_root / ent.csv)
    assert [r["topic"] for r in rows if r["id"] == "not_ep_123"] == ["Before"]
