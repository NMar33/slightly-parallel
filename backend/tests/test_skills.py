"""Skills: #skill → a SKILL.md draft → versions and checks → copies Slightly Parallel installs and watches → usage."""

from __future__ import annotations

import importlib.util
import json
import runpy
import subprocess
import sys
import time
from pathlib import Path
from shutil import copytree, rmtree

import pytest

from backend import db, keeplib, skilllib
from backend.csvio import read_rows, rewrite_rows
from backend.db import FIXTURES, ViewStore
from tests.conftest import make_chat

AGENT = "alpha-lead-2608-01"
_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"

GOOD = """---
name: cut-a-release
description: Cut a release of the app. Use when the operator asks to ship a version.
---

1. Run the tests: `pytest -q`.
2. Tag the commit: `git tag vX.Y.Z`.
3. Follow [the checklist](checklist.md).
"""


def _hook(module: str, filename: str):
    spec = importlib.util.spec_from_file_location(module, _HOOKS / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module] = mod
    spec.loader.exec_module(mod)
    return mod


def _project(root: Path, tmp_path: Path) -> Path:
    folder = tmp_path / "proj"
    folder.mkdir()
    (root / "integrations.csv").write_text(f"project,path,created_date\nALPHA,{folder},2609-01\n", encoding="utf-8")
    return folder


def _new(client, **extra) -> str:
    r = client.post("/api/skills/new", json={"actor": "operator", "skill_md": GOOD,
                                             "files": {"checklist.md": "- tests pass\n"}, **extra})
    assert r.status_code == 201, r.text
    return r.json()["metadata"]["id"]


def test_the_hook_asks_for_a_draft_on_skill(tmp_path):
    capture = _hook("sp_capture_skills", "capture.py")
    cap = capture.TurnCapture(tmp_path / "data", "alpha", "cc-abc12345")
    signals = cap.open_turn("that worked, make it a skill #skill")
    sid = capture.keep_id("skill", "alpha", "cc-abc12345", 1)
    assert signals["kept"] == [{"kind": "skill", "id": sid, "route": "skills"}]
    assert f'MCP tool skill_draft {{id: "{sid}", skill_md, files}}' in capture.format_signals(signals)


def test_checks_say_what_stops_a_skill_from_working():
    assert skilllib.checks(GOOD, {"checklist.md": "- tests"}) == []
    texts = lambda md, files: [(c["level"], c["text"]) for c in skilllib.checks(md, files)]
    assert any(level == "error" and "--- block" in text for level, text in texts("just steps", {}))
    assert ("error", "The linked file is missing: checklist.md") in texts(GOOD, {})
    # A scheme is not a file path: a URL, a mailto:, or Slightly Parallel's image:1 in evidence.
    linked = GOOD.replace("[the checklist](checklist.md)", "[the notes](https://x.test/n) and ![shot](image:1)")
    assert [c for c in skilllib.checks(linked, {}) if c["level"] == "error"] == []
    vague = GOOD.replace(" Use when the operator asks to ship a version.", "")
    assert any(level == "warning" and "when to use" in text for level, text in texts(vague, {"checklist.md": "x"}))
    secret = GOOD + "\nexport KEY=sk-abcdefghijklmnopqrstuvwxyz123456\n"
    assert any("secret" in text for _, text in texts(secret, {"checklist.md": "x"}))
    assert any("lowercase" in text for _, text in texts(GOOD.replace("cut-a-release", "Cut_Release"), {"checklist.md": "x"}))


def test_a_kept_skill_gets_a_draft_and_versions_and_names_stay_unique(client):
    root = Path(client.app.state.store.data_root)
    make_chat(root, "ALPHA", AGENT, [("2026-09-01T10:00:00", "the release went fine, make it a skill #skill", "ok")])
    client.app.state.store.rebuild()
    kid = keeplib.keep_id("skill", "ALPHA", AGENT, 1)

    assert client.post(f"/api/skills/{kid}/draft", json={"agent_id": AGENT, "skill_md": "no block"}).status_code == 422
    assert client.post(f"/api/skills/{kid}/draft", json={
        "agent_id": AGENT, "skill_md": GOOD, "files": {"../escape.sh": "x"}}).status_code == 422
    r = client.post(f"/api/skills/{kid}/draft", json={
        "agent_id": AGENT, "skill_md": GOOD, "files": {"checklist.md": "- tests pass\n"}})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["metadata"]["name"] == "cut-a-release" and d["metadata"]["status"] == "draft"
    assert d["skill"]["current"]["files"] == {"checklist.md": "- tests pass\n"} and d["skill"]["checks"] == []
    assert d["kept"]["message"] == "the release went fine, make it a skill"

    # No files in the body keeps the ones the skill has: a rewrite of
    # SKILL.md must never drop the scripts beside it.
    other = client.post(f"/api/skills/{kid}/draft", json={"agent_id": "cc-other", "skill_md": GOOD})
    assert other.status_code == 422
    edited = client.post(f"/api/skills/{kid}/draft", json={
        "actor": "operator", "skill_md": GOOD.replace("Tag the commit", "Tag the release commit"),
        "note": "clearer"}).json()
    assert [v["how"] for v in edited["kept"]["versions"]] == ["interpreted", "edited"]
    assert edited["skill"]["current"]["files"] == {"checklist.md": "- tests pass\n"}
    after_edit = client.post(f"/api/skills/{kid}/draft", json={"agent_id": AGENT, "skill_md": GOOD})
    assert after_edit.status_code == 422
    # An empty object is how they are removed.
    bare = client.post(f"/api/skills/{kid}/draft", json={
        "actor": "operator", "skill_md": GOOD.replace("Follow [the checklist](checklist.md).", "Say what you skipped."),
        "files": {}, "note": "no files"}).json()
    assert bare["skill"]["current"]["files"] == {} and bare["skill"]["checks"] == []
    assert client.get(f"/api/skills/{kid}/versions/1").json()["skill_md"].count("Tag the commit") == 1

    clash = client.post("/api/skills/new", json={"actor": "operator", "skill_md": GOOD, "files": {"checklist.md": "x"}})
    assert clash.status_code == 422 and "already named" in clash.text
    assert client.post("/api/skills/new", json={"agent_id": "cc-x", "skill_md": GOOD}).status_code == 422


@pytest.mark.parametrize("phase", ["before_files", "before_files_other_content", "before_metadata"])
def test_a_killed_version_write_retries_without_leaving_partial_history(client, tmp_path, phase):
    store = client.app.state.store
    kid = _new(client)
    ready = tmp_path / "ready"
    skill_md = GOOD.replace("Tag the commit", "Tag the release commit")
    files = {"checklist.md": "- sign the release\n"}
    interrupted_files = {"abandoned.md": "- draft text\n", **files} if phase == "before_files_other_content" else files
    child_code = """
import json
import sys
import time
from pathlib import Path

from backend import skilllib
from backend.db import ViewStore

root, kid, ready, phase, skill_md, encoded_files = sys.argv[1:]
store = ViewStore(Path(root))
row = store.query_one(f"SELECT * FROM {skilllib._view()} WHERE id = ?", (kid,))
assert row is not None
write = skilllib.atomic_write

def pause():
    Path(ready).touch()
    time.sleep(60)

def stop_before_file(path, content):
    if path.parent.name == "v2" and path.name == "checklist.md":
        pause()
    write(path, content)

if phase.startswith("before_files"):
    skilllib.atomic_write = stop_before_file
else:
    skilllib._set_fields = lambda *args, **kwargs: pause()
skilllib.write_version(store, row, skill_md, json.loads(encoded_files), how="edited")
"""
    with subprocess.Popen(
        [sys.executable, "-c", child_code, str(store.data_root), kid, str(ready), phase,
         skill_md, json.dumps(interrupted_files)],
        cwd=Path(__file__).resolve().parents[1],
    ) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), (phase, child.poll())
        finally:
            child.kill()
            child.wait(timeout=5)

    retry = client.post(f"/api/skills/{kid}/draft", json={
        "actor": "operator", "skill_md": skill_md, "files": files,
    })
    assert retry.status_code == 200, retry.text
    versions = keeplib.read_versions(store, kid)
    current = retry.json()["metadata"]
    actual = [len(versions), current["versions_n"], skilllib.read_version(store, kid, 2)["files"]]
    assert actual == [2, 2, files]


@pytest.mark.parametrize("update", [False, True])
def test_skill_install_retries_after_a_kill_before_its_ownership_marker(
    client, tmp_path: Path, update: bool,
) -> None:
    store = client.app.state.store
    folder = _project(store.data_root, tmp_path)
    kid = _new(client)
    url = f"/api/skills/{kid}/install"
    request = {"project": "ALPHA", "actor": "operator"}
    files = {"checklist.md": "- tests pass\n"}
    if update:
        assert client.post(url, json=request).status_code == 200
        files = {"checklist.md": "- sign the release\n"}
        draft = client.post(f"/api/skills/{kid}/draft", json={
            "actor": "operator", "skill_md": GOOD, "files": files,
        })
        assert draft.status_code == 200, draft.text
    ready = tmp_path / "before-marker"
    code = """
import sys
from pathlib import Path

from backend import skilllib
from backend.db import ViewStore

root, kid, ready = sys.argv[1:]
store = ViewStore(Path(root))
row = store.query_one(f"SELECT * FROM {skilllib._view()} WHERE id = ?", (kid,))
assert row is not None
write_json = skilllib.atomic_write_json


def stop_before_marker(path, value):
    if path.name == skilllib.MARKER:
        Path(ready).touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted skill install was released")
    write_json(path, value)


skilllib.atomic_write_json = stop_before_marker
skilllib.install(store, row, "ALPHA")
"""
    command = [sys.executable, "-c", code, str(store.data_root), kid, str(ready)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), child.poll()
        finally:
            child.kill()
            child.communicate(timeout=10)

    retry = client.post(url, json=request)
    assert retry.status_code == 200, retry.text
    for tool_dir in (".claude", ".agents"):
        dest = folder / tool_dir / "skills" / "cut-a-release"
        assert (dest / "checklist.md").read_text(encoding="utf-8") == files["checklist.md"]
        marker = json.loads((dest / skilllib.MARKER).read_text(encoding="utf-8"))
        assert (marker["skill_id"], marker["version"]) == (kid, 2 if update else 1)
        assert not list(dest.parent.glob(".cut-a-release.sp-*"))


def test_interrupted_skill_swap_preserves_prev_for_dry_run_and_foreign_skill(
    client, tmp_path: Path,
) -> None:
    store = client.app.state.store
    folder = _project(store.data_root, tmp_path)
    kid1 = _new(client)
    request = {"project": "ALPHA", "actor": "operator"}
    assert client.post(f"/api/skills/{kid1}/install", json=request).status_code == 200
    assert client.post(f"/api/skills/{kid1}/draft", json={
        "actor": "operator", "skill_md": GOOD, "files": {"checklist.md": "- updated v2\n"},
    }).status_code == 200

    ready = tmp_path / "after-dest-moved-to-prev"
    code = """
import sys
from pathlib import Path

from backend import skilllib
from backend.db import ViewStore

root, kid, ready = sys.argv[1:]
store = ViewStore(Path(root))
row = store.query_one(f"SELECT * FROM {skilllib._view()} WHERE id = ?", (kid,))
assert row is not None
real_replace = skilllib.replace_file


def stop_after_prev(source, target):
    if Path(target).name == "cut-a-release" and ".sp-stage-" in Path(source).name:
        Path(ready).touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted skill swap was released")
    return real_replace(source, target)


skilllib.replace_file = stop_after_prev
skilllib.install(store, row, "ALPHA")
"""
    command = [sys.executable, "-c", code, str(store.data_root), kid1, str(ready)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), child.poll()
        finally:
            child.kill()
            child.communicate(timeout=10)

    claude_dest = folder / ".claude" / "skills" / "cut-a-release"
    prev_dir = claude_dest.with_name(".cut-a-release.sp-prev")
    assert not claude_dest.exists() and prev_dir.is_dir()

    # install_status, read_copy and dry_run inspect .sp-prev without mutating disk.
    installs = client.get(f"/api/skills/{kid1}").json()["skill"]["installs"]
    assert [i["status"] for i in installs] == ["stale"]
    copied = client.get(f"/api/skills/{kid1}/copy", params={"project": "ALPHA"})
    assert copied.status_code == 200
    dry = client.post(f"/api/skills/{kid1}/install", json={**request, "dry_run": True})
    assert dry.status_code == 200 and dry.json()["action"] == "updated"
    assert not claude_dest.exists()

    # Hand-edited .sp-prev refuses force=False uninstall; force=True removes .sp-prev and .sp-stage-*.
    (prev_dir / "checklist.md").write_text("- edited in prev\n", encoding="utf-8")
    refused_uninstall = client.post(f"/api/skills/{kid1}/uninstall", json=request)
    assert refused_uninstall.status_code == 422 and "edited" in refused_uninstall.json()["detail"]
    (prev_dir / "checklist.md").write_text("- tests pass\n", encoding="utf-8")

    # If kid1 is renamed and kid2 claims cut-a-release, kid2 still sees kid1's .sp-prev as foreign
    # and restores kid1's folder rather than deleting .sp-prev.
    assert client.post(f"/api/skills/{kid1}/draft", json={
        "actor": "operator", "skill_md": GOOD.replace("name: cut-a-release", "name: cut-a-release-old"),
    }).status_code == 200
    kid2 = _new(client)
    foreign_dry = client.post(f"/api/skills/{kid2}/install", json={**request, "dry_run": True})
    assert foreign_dry.status_code == 422 and kid1 in foreign_dry.json()["detail"]
    assert not claude_dest.exists()

    foreign = client.post(f"/api/skills/{kid2}/install", json=request)
    assert foreign.status_code == 422 and kid1 in foreign.json()["detail"]
    assert claude_dest.is_dir()
    assert json.loads((claude_dest / skilllib.MARKER).read_text(encoding="utf-8"))["skill_id"] == kid1
    assert client.post(f"/api/skills/{kid1}/uninstall", json={**request, "force": True}).status_code == 200
    assert not list(claude_dest.parent.glob(".cut-a-release.sp-*"))


def test_installed_copies_are_written_watched_and_taken_back(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    folder = _project(root, tmp_path)
    kid = _new(client)
    dests = [folder / ".claude" / "skills" / "cut-a-release", folder / ".agents" / "skills" / "cut-a-release"]

    assert client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA", "agent_id": "cc-x"}).status_code == 422
    assert client.post(f"/api/skills/{kid}/install", json={"project": "NOPE", "actor": "operator"}).status_code == 404
    dry = client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA", "dry_run": True}).json()
    assert dry["action"] == "created" and not dests[0].exists()

    assert client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"}).json()["action"] == "created"
    for dest in dests:
        assert (dest / "SKILL.md").read_text(encoding="utf-8").startswith("---\nname: cut-a-release")
        assert (dest / "checklist.md").exists() and (dest / ".sp-skill.json").exists()

    def status() -> list[str]:
        return [i["status"] for i in client.get(f"/api/skills/{kid}").json()["skill"]["installs"]]

    assert status() == ["fresh"]
    client.post(f"/api/skills/{kid}/draft", json={"actor": "operator", "skill_md": GOOD.replace("pytest -q", "pytest -x"),
                                                   "files": {"checklist.md": "- tests pass\n"}})
    assert status() == ["stale"]
    assert client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"}).json()["action"] == "updated"
    assert status() == ["fresh"]

    (dests[0] / "SKILL.md").write_text(GOOD.replace("pytest -q", "pytest -x") + "4. Announce it.\n", encoding="utf-8")
    (dests[0] / "checklist.md").write_text("- tests pass\n- the tag is pushed\n", encoding="utf-8")
    assert status() == ["changed"]
    changed = client.get(f"/api/skills/{kid}").json()["skill"]["installs"][0]
    assert changed["differs"] == ["SKILL.md", "checklist.md"]
    copy = client.get(f"/api/skills/{kid}/copy", params={"project": "ALPHA"}).json()
    assert "Announce it" in copy["skill_md"] and copy["files"]["checklist.md"].endswith("tag is pushed\n")
    assert client.get(f"/api/skills/{kid}/copy", params={"project": "NOPE"}).status_code == 404
    (dests[0] / "checklist.md").write_text("- tests pass\n", encoding="utf-8")
    kept = client.post(f"/api/skills/{kid}/keep-disk", json={"project": "ALPHA"}).json()
    assert kept["kept"]["versions"][-1]["note"] == "Taken from ALPHA" and "Announce it" in kept["skill"]["current"]["skill_md"]
    assert status() == ["fresh"] and "Announce it" in (dests[1] / "SKILL.md").read_text(encoding="utf-8")

    removed = client.post(f"/api/skills/{kid}/uninstall", json={"project": "ALPHA"}).json()["removed"]
    assert len(removed) == 2 and not any(d.exists() for d in dests) and status() == []


def test_install_state_is_never_served_from_the_cache(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    folder = _project(root, tmp_path)
    kid = _new(client)

    def etag() -> str:
        return client.get(f"/api/skills/{kid}").headers["etag"]

    first = etag()
    assert client.get(f"/api/skills/{kid}", headers={"If-None-Match": first}).status_code == 304

    client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"})
    after_install = etag()
    assert after_install != first

    # A hand edit inside the project folder: the data root never sees it.
    dest = folder / ".claude" / "skills" / "cut-a-release" / "SKILL.md"
    dest.write_text(dest.read_text(encoding="utf-8") + "\n4. Tell the team.\n", encoding="utf-8")
    after_edit = etag()
    assert after_edit != after_install
    assert client.get(f"/api/skills/{kid}", headers={"If-None-Match": after_install}).status_code == 200

    assert client.post(f"/api/skills/{kid}/uninstall", json={"project": "ALPHA", "force": True}).status_code == 200
    assert etag() != after_edit


def test_an_edited_copy_is_never_overwritten_or_removed_by_accident(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    folder = _project(root, tmp_path)
    kid = _new(client)
    client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"})
    dest = folder / ".claude" / "skills" / "cut-a-release"
    (dest / "SKILL.md").write_text(GOOD + "4. Tell the team.\n", encoding="utf-8")

    dry = client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA", "dry_run": True}).json()
    assert dry["action"] == "changed" and dry["edited"] == [str(dest)]
    r = client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"})
    assert r.status_code == 422 and "edited after Slightly Parallel wrote it" in r.text
    assert "Tell the team" in (dest / "SKILL.md").read_text(encoding="utf-8"), "the edit is still there"
    r = client.post(f"/api/skills/{kid}/uninstall", json={"project": "ALPHA"})
    assert r.status_code == 422 and dest.exists()

    forced = client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA", "force": True}).json()
    assert forced["action"] == "overwritten"
    assert "Tell the team" not in (dest / "SKILL.md").read_text(encoding="utf-8")
    assert client.post(f"/api/skills/{kid}/uninstall", json={"project": "ALPHA"}).json()["removed"] == [
        str(dest), str(folder / ".agents" / "skills" / "cut-a-release"),
    ]
    assert client.post(f"/api/skills/{kid}/uninstall", json={"project": "ALPHA"}).json() == {"removed": []}


def test_a_binary_file_in_a_copy_is_named_and_never_round_tripped(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    folder = _project(root, tmp_path)
    kid = _new(client)
    client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"})
    dest = folder / ".claude" / "skills" / "cut-a-release"
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe"
    (dest / "shot.png").write_bytes(png)

    install = client.get(f"/api/skills/{kid}").json()["skill"]["installs"][0]
    assert install["status"] == "changed" and install["differs"] == ["shot.png"]
    copy = client.get(f"/api/skills/{kid}/copy", params={"project": "ALPHA"}).json()
    assert copy["skipped"] == ["shot.png"] and "shot.png" not in copy["files"]
    r = client.post(f"/api/skills/{kid}/keep-disk", json={"project": "ALPHA"})
    assert r.status_code == 422 and "shot.png" in r.text and "not a text file" in r.text
    assert (dest / "shot.png").read_bytes() == png
    assert client.get(f"/api/skills/{kid}").json()["skill"]["current"]["n"] == 1, "no version was made of it"


def test_keep_disk_takes_the_copy_that_was_edited(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    folder = _project(root, tmp_path)
    kid = _new(client)
    client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"})
    claude = folder / ".claude" / "skills" / "cut-a-release"
    agents = folder / ".agents" / "skills" / "cut-a-release"
    (agents / "SKILL.md").write_text(GOOD + "4. Codex says so.\n", encoding="utf-8")
    kept = client.post(f"/api/skills/{kid}/keep-disk", json={"project": "ALPHA"}).json()
    assert "Codex says so" in kept["skill"]["current"]["skill_md"]
    assert "Codex says so" in (claude / "SKILL.md").read_text(encoding="utf-8"), "both copies now hold it"

    (claude / "SKILL.md").write_text(GOOD + "5. Claude.\n", encoding="utf-8")
    (agents / "SKILL.md").write_text(GOOD + "5. Codex.\n", encoding="utf-8")
    r = client.post(f"/api/skills/{kid}/keep-disk", json={"project": "ALPHA"})
    assert r.status_code == 422 and "both copies were edited" in r.text
    kept = client.post(f"/api/skills/{kid}/keep-disk", json={"project": "ALPHA", "path": str(agents)}).json()
    assert "5. Codex." in kept["skill"]["current"]["skill_md"]


def test_file_paths_that_would_break_the_folder_are_refused_before_anything_is_written(client):
    def new(files):
        return client.post("/api/skills/new", json={"actor": "operator", "skill_md": GOOD, "files": files})

    assert new({".": "x"}).status_code == 422
    assert new({"a/../b.md": "x"}).status_code == 422
    r = new({"a": "x", "a/b.md": "y"})
    assert r.status_code == 422 and "both a file and a folder" in r.text
    mine = [s for s in client.get("/api/skills").json()["skills"] if s.get("source") != "builtin"]
    assert mine == [], "a refused skill leaves no row behind"
    assert new({"big.md": "x" * 200_001}).status_code == 422

    kid = _new(client)
    for _ in range(2):
        client.post(f"/api/skills/{kid}/draft", json={"actor": "operator", "skill_md": GOOD,
                                                       "files": {"checklist.md": "- tests\r\n- tag\r\n"}})
    assert client.get(f"/api/skills/{kid}").json()["skill"]["current"]["n"] == 2, "CRLF twice is one version"


def test_usage_is_never_served_from_the_cache_after_a_backfill(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    make_chat(root, "ALPHA", AGENT, [("2026-09-01T10:00:00", "ship it #skill", "done")])
    kid = _new(client)
    first = client.get(f"/api/skills/{kid}")
    assert client.get(f"/api/skills/{kid}", headers={"If-None-Match": first.headers["etag"]}).status_code == 304
    uses = root / "projects" / "ALPHA" / "chats" / AGENT / "skills.jsonl"
    uses.write_text(json.dumps({"turn": 1, "at": "2026-09-01T10:00:05", "skill": "cut-a-release", "how": "auto"}) + "\n",
                    encoding="utf-8")
    client.app.state.store.rebuild()  # what the watcher does when the hook appends a use
    r = client.get(f"/api/skills/{kid}", headers={"If-None-Match": first.headers["etag"]})
    assert r.status_code == 200 and r.json()["skill"]["usage"]["uses"] == 1


def test_a_name_stays_unique_while_an_archived_skill_holds_it(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    _project(root, tmp_path)
    a = _new(client)
    client.post(f"/api/skills/{a}/install", json={"project": "ALPHA"})
    client.post(f"/api/skills/{a}/update", json={"actor": "operator", "status": "archived"})
    r = client.post("/api/skills/new", json={"actor": "operator", "skill_md": GOOD})
    assert r.status_code == 422 and "archived skill is already named cut-a-release" in r.text
    b = _new(client, skill_md=GOOD.replace("name: cut-a-release", "name: cut-a-release-2"))
    theirs = client.post(f"/api/skills/{b}/install", json={"project": "ALPHA", "dry_run": True}).json()
    assert theirs["action"] == "created"


def test_the_hook_records_a_use_once_however_often_stop_is_retried(tmp_path):
    cap = _hook("sp_capture_dedupe", "capture.py")
    tc = cap.TurnCapture(tmp_path / "data", "alpha", "cc-abc12345")
    uses = [{"skill": "cut-a-release", "at": "2026-09-01T10:00:05", "how": "auto"}]
    tc.record_skills(uses)
    tc.record_skills(uses)
    tc.record_skills([{"skill": "cut-a-release", "at": "2026-09-01T10:00:09", "how": "typed"}])
    lines = (tc.folder / "skills.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2



def test_skill_backfill_and_capture_wait_for_the_same_lock(client, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend import hookshared
    from backend.file_safety import acquire_flock, lock_path

    store = client.app.state.store
    root = Path(store.data_root)
    folder = _project(root, tmp_path)
    session = "abcdef12-0000"
    agent = f"cc-{session[:8]}"
    make_chat(root, "ALPHA", agent, [("2026-09-01T10:00:00", "work", "ok")])
    cap = _hook("sp_capture_skill_lock", "capture.py")
    chat = cap.TurnCapture(root, "ALPHA", agent)
    path = chat.folder / "skills.jsonl"

    logs = tmp_path / "claude" / "project"
    logs.mkdir(parents=True)
    records = [
        {"sessionId": session, "cwd": str(folder), "type": "assistant", "timestamp": stamp,
         "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": name}}]}}
        for stamp, name in (("2026-09-01T10:00:05", "shared-skill"), ("2026-09-01T10:00:06", "history-skill"))
    ]
    (logs / "record.jsonl").write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
    live = [
        {"at": "2026-09-01T10:00:05", "skill": "shared-skill"},
        {"at": "2026-09-01T10:00:07", "skill": "live-skill"},
    ]

    backfill_tried, capture_tried = Event(), Event()

    def observe_lock(module, saw):
        original = module.try_lock

        def observed(file):
            if Path(file.name) == lock_path(path):
                saw.set()
            return original(file)

        monkeypatch.setattr(module, "try_lock", observed)

    observe_lock(hookshared, backfill_tried)
    observe_lock(cap.shared, capture_tried)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with acquire_flock(lock_path(path)):
            historical = pool.submit(skilllib.backfill, store, tmp_path / "claude")
            captured = pool.submit(chat.record_skills, live)
            assert capture_tried.wait(4), "capture should contend for skills.jsonl.lock"
            assert backfill_tried.wait(4), "backfill should contend for skills.jsonl.lock"
            assert not path.exists()
            assert not historical.done() and not captured.done()
        historical.result(timeout=12)
        captured.result(timeout=12)

    stored = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert sorted(row["skill"] for row in stored) == ["history-skill", "live-skill", "shared-skill"]
    assert skilllib.backfill(store, tmp_path / "claude")["added"] == 0


def test_live_skill_retry_is_deduplicated_after_a_large_backfill(client, tmp_path):
    store = client.app.state.store
    root = Path(store.data_root)
    folder = _project(root, tmp_path)
    session = "abcdef12-0000"
    agent = f"cc-{session[:8]}"
    make_chat(root, "ALPHA", agent, [("2026-09-01T10:00:00", "work", "ok")])
    cap = _hook("sp_capture_large_skill_retry", "capture.py")
    chat = cap.TurnCapture(root, "ALPHA", agent)
    path = chat.folder / "skills.jsonl"
    at = "2026-09-01T10:00:05"
    live = [{"at": at, "skill": "live-skill"}]
    chat.record_skills(live)

    logs = tmp_path / "claude" / "project"
    logs.mkdir(parents=True)
    with (logs / "record.jsonl").open("w", encoding="utf-8") as stream:
        for name in ["live-skill", *(f"history-skill-{i}" for i in range(3200))]:
            stream.write(json.dumps({
                "sessionId": session, "cwd": str(folder), "type": "assistant", "timestamp": at,
                "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": name}}]},
            }) + "\n")
    assert skilllib.backfill(store, tmp_path / "claude")["added"] == 3200
    assert path.stat().st_size > 256 * 1024
    chat.record_skills(live)
    assert sum(json.loads(line)["skill"] == "live-skill" for line in path.read_text(encoding="utf-8").splitlines()) == 1


def test_a_permanent_windows_lock_error_is_not_reported_as_contention(tmp_path, monkeypatch):
    import errno
    from types import SimpleNamespace

    from backend import hookshared

    def invalid(*_args):
        raise OSError(errno.EINVAL, "invalid lock argument")

    monkeypatch.setattr(hookshared, "fcntl", None)
    monkeypatch.setattr(hookshared, "msvcrt", SimpleNamespace(LK_NBLCK=1, locking=invalid))
    with (tmp_path / "skills.jsonl.lock").open("a", encoding="utf-8") as handle:
        with pytest.raises(OSError, match="invalid lock argument"):
            hookshared.try_lock(handle)

def test_the_two_builtin_command_lists_are_one():
    from backend import hookshared

    cc = _hook("sp_cc_builtins", "claude-code-capture.py")
    # One list, in hookshared.py: the hook loads that file by path, the
    # backfill here imports it.
    assert cc._BUILTINS == hookshared.BUILTIN_COMMANDS and "branch" in cc._BUILTINS
    assert skilllib.uses_in_record is hookshared.skill_uses


def test_the_example_skill_is_shown_but_never_installed(client, tmp_path):
    from backend import examples

    root = Path(client.app.state.store.data_root)
    _project(root, tmp_path)
    assert "sk_e0000001" in examples.seed(client.app.state.store)

    d = client.get("/api/skills/sk_e0000001").json()
    assert d["metadata"]["source"] == "demo" and d["metadata"]["name"] == "before-you-say-done"
    assert d["skill"]["current"]["skill_md"].startswith("---") and d["skill"]["checks"] == []
    # It reads like a kept skill: the operator's message and the turns around it.
    assert "make it a skill" in d["kept"]["message"] and len(d["kept"]["before"]) == 2

    r = client.post("/api/skills/sk_e0000001/install", json={"project": "ALPHA"})
    assert r.status_code == 422 and "example" in r.text
    assert not (tmp_path / "proj" / ".claude").exists()

    assert "sk_e0000001" in client.post("/api/examples/remove", json={}).json()["removed"]
    assert client.get("/api/skills/sk_e0000001").status_code == 404


def test_install_never_overwrites_a_folder_slightly_parallel_did_not_write(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    folder = _project(root, tmp_path)
    theirs = folder / ".claude" / "skills" / "cut-a-release"
    theirs.mkdir(parents=True)
    (theirs / "SKILL.md").write_text("mine", encoding="utf-8")
    kid = _new(client)
    r = client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"})
    assert r.status_code == 422 and "did not write" in r.text
    assert (theirs / "SKILL.md").read_text(encoding="utf-8") == "mine"


def test_all_projects_installs_into_the_home_folders(client, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows reads this one
    kid = _new(client)
    dests = [home / directory / "cut-a-release" for directory in
             (".claude/skills", ".agents/skills", ".gemini/config/skills")]

    assert client.post(f"/api/skills/{kid}/install", json={"project": "all"}).json()["action"] == "created"
    assert all((d / "SKILL.md").is_file() for d in dests)
    installs = client.get(f"/api/skills/{kid}").json()["skill"]["installs"]
    assert [(i["project"], i["status"]) for i in installs] == [("all", "fresh")]

    # Upgrade a two-copy install. Only the new destination needs a write.
    stamps = [(dest / "SKILL.md").stat().st_mtime_ns for dest in dests[:2]]
    rmtree(dests[2])
    assert client.get(f"/api/skills/{kid}").json()["skill"]["installs"][0]["status"] == "missing"
    assert client.post(f"/api/skills/{kid}/install", json={"project": "all"}).json()["action"] == "created"
    assert [(dest / "SKILL.md").stat().st_mtime_ns for dest in dests[:2]] == stamps
    assert (dests[2] / "SKILL.md").read_bytes() == (dests[0] / "SKILL.md").read_bytes()
    assert client.post(f"/api/skills/{kid}/install", json={"project": "all"}).json()["action"] == "unchanged"

    client.post(f"/api/skills/{kid}/draft", json={"actor": "operator", "skill_md": GOOD.replace("pytest -q", "pytest -x"),
                                                   "files": {"checklist.md": "- tests pass\n"}})
    assert client.get(f"/api/skills/{kid}").json()["skill"]["installs"][0]["status"] == "stale"
    assert client.post(f"/api/skills/{kid}/install", json={"project": "all"}).json()["action"] == "updated"
    assert len(client.post(f"/api/skills/{kid}/uninstall", json={"project": "all"}).json()["removed"]) == len(dests)
    assert not any(d.exists() for d in dests)


def test_skills_already_on_disk_are_found_and_taken_in(client, tmp_path, monkeypatch):
    root = Path(client.app.state.store.data_root)
    folder = _project(root, tmp_path)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows reads this one
    hand = """---
name: hand-made
description: A skill written by hand. Use when the operator asks for the old checklist.
---

1. Do the thing.
"""
    for base in (home / ".claude/skills/hand-made", folder / ".agents/skills/hand-made"):
        base.mkdir(parents=True)
        (base / "SKILL.md").write_text(hand, encoding="utf-8")
        (base / "notes.md").write_text("the old checklist\n", encoding="utf-8")
    no_block = folder / ".claude/skills/older-one"
    no_block.mkdir(parents=True)
    (no_block / "SKILL.md").write_text("Steps we always follow.\n", encoding="utf-8")
    mine = _new(client)  # what Slightly Parallel writes is not "found"
    client.post(f"/api/skills/{mine}/install", json={"project": "ALPHA"})

    found = client.get("/api/skills/found").json()["found"]
    by_name = {f["name"]: f for f in found}
    assert "cut-a-release" not in by_name
    assert [w["project"] for w in by_name["hand-made"]["where"]] == ["all", "ALPHA"]
    assert by_name["hand-made"]["files_n"] == 1 and by_name["hand-made"]["clash"] is False

    assert client.post("/api/skills/import", json={"path": str(tmp_path / "elsewhere")}).status_code == 404
    taken = client.post("/api/skills/import", json={"path": str(home / ".claude/skills/hand-made")})
    assert taken.status_code == 201, taken.text
    d = taken.json()
    assert d["metadata"]["name"] == "hand-made" and d["metadata"]["source"] == "imported"
    assert d["skill"]["current"]["files"] == {"notes.md": "the old checklist\n"}
    assert (home / ".claude/skills/hand-made/SKILL.md").exists()  # the folder is left as it was
    assert {f["name"]: f["clash"] for f in client.get("/api/skills/found").json()["found"]}["hand-made"] is True

    # A folder with no --- block still comes in: the folder name becomes the name.
    older = client.post("/api/skills/import", json={"path": str(no_block)}).json()
    assert older["metadata"]["name"] == "older-one"
    assert "Steps we always follow." in older["skill"]["current"]["skill_md"]


def test_usage_counts_the_chat_and_past_claude_logs(client, tmp_path):
    root = Path(client.app.state.store.data_root)
    folder = _project(root, tmp_path)
    make_chat(root, "ALPHA", "cc-abc12345", [
        ("2026-09-01T10:00:00", "ship it", "done"),
        ("2026-09-01T10:05:00", "again", "done"),
    ])
    kid = _new(client)
    (root / "projects/ALPHA/chats/cc-abc12345/skills.jsonl").write_text(
        json.dumps({"turn": 1, "at": "2026-09-01T10:00:30", "skill": "cut-a-release", "how": "auto"}) + "\n",
        encoding="utf-8")
    logs = tmp_path / "claude" / "proj"
    logs.mkdir(parents=True)
    base = {"sessionId": "abc12345-0000", "cwd": str(folder)}
    records = [
        {**base, "type": "user", "timestamp": "2026-09-01T10:05:10",
         "message": {"role": "user", "content": "<command-name>/cut-a-release</command-name>"}},
        {**base, "type": "assistant", "timestamp": "2026-09-01T10:05:20",
         "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "artifact-design"}}]}},
        {**base, "type": "user", "timestamp": "2026-09-01T10:05:30",
         "message": {"role": "user", "content": "<command-name>/branch</command-name>"}},
        {**base, "type": "user", "timestamp": "2026-09-01T10:05:40",
         "message": {"role": "user", "content": "logs show <command-name>/quoted</command-name> for typed commands"}},
    ]
    (logs / "s.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    store = client.app.state.store
    assert skilllib.backfill(store, claude_root=tmp_path / "claude")["added"] == 2
    assert skilllib.backfill(store, claude_root=tmp_path / "claude")["added"] == 0

    u = client.get("/api/skills/usage").json()
    assert u["skills"]["cut-a-release"]["uses"] == 2 and u["skills"]["cut-a-release"]["typed"] == 1
    assert [x["name"] for x in u["unknown"]] == ["artifact-design"]
    detail = client.get(f"/api/skills/{kid}").json()["skill"]["usage"]
    assert detail["uses"] == 2 and all(s["session_id"] for s in detail["sessions"])
    assert sorted(s["turn"] for s in detail["sessions"]) == [1, 2]


def test_the_hook_records_the_skills_that_ran_in_the_turn(tmp_path):
    cc = _hook("sp_cc_capture_skills", "claude-code-capture.py")
    transcript = tmp_path / "t.jsonl"
    records = [
        {"type": "user", "timestamp": "2026-09-01T09:00:00", "message": {"role": "user", "content": "earlier"}},
        {"type": "assistant", "timestamp": "2026-09-01T09:00:05",
         "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "old-one"}}]}},
        {"type": "user", "timestamp": "2026-09-01T10:00:00", "message": {"role": "user", "content": "do it"}},
        {"type": "assistant", "timestamp": "2026-09-01T10:00:05",
         "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "cut-a-release"}}]}},
        {"type": "user", "timestamp": "2026-09-01T10:00:06",
         "message": {"content": [{"type": "tool_result", "content": "Launching skill"}]}},
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    uses = cc.skills_in_turn(str(transcript))
    assert [(u["skill"], u["how"]) for u in uses] == [("cut-a-release", "auto")]

    capture = sys.modules["capture"]
    cap = capture.TurnCapture(tmp_path / "data", "alpha", "cc-abc12345")
    cap.open_turn("do it")
    cap.record_skills(uses)
    line = json.loads((tmp_path / "data/projects/alpha/chats/cc-abc12345/skills.jsonl").read_text().splitlines()[0])
    assert line["turn"] == 1 and line["skill"] == "cut-a-release" and line["at"] == "2026-09-01T10:00:05"


def test_an_install_that_wrote_nothing_leaves_the_stamp_alone(client, tmp_path):
    """`written_at` is when Slightly Parallel last wrote the files. Stamping it on an
    install that changed nothing rewrote skill_installs.json on every server
    start and left the repository dirty for a time nobody touched."""
    import json

    root = Path(client.app.state.store.data_root)
    _project(root, tmp_path)
    kid = _new(client)
    ledger = root / "skill_installs.json"

    def row() -> dict:
        rows = json.loads(ledger.read_text(encoding="utf-8"))
        rows = rows.get("installs", rows) if isinstance(rows, dict) else rows
        return next(r for r in rows if r["skill_id"] == kid)

    assert client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"}).json()["action"] == "created"
    first = row()
    before = ledger.read_bytes()

    again = client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"}).json()
    assert again["action"] == "unchanged"
    assert row() == first and ledger.read_bytes() == before        # not one byte moved

    # A real write records the version it wrote. (The stamp has one-second
    # resolution, so within a test it can equal the first one.)
    client.post(f"/api/skills/{kid}/draft", json={"actor": "operator",
                                                  "skill_md": GOOD.replace("pytest -q", "pytest -vv")})
    assert client.post(f"/api/skills/{kid}/install", json={"project": "ALPHA"}).json()["action"] == "updated"
    assert row()["version"] > first["version"] and ledger.read_bytes() != before


def _run_fixture_refresh(staged: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "FIXTURES", staged)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    runpy.run_path(str(_HOOKS.parent / "refresh_builtin_skill_fixtures.py"), run_name="__main__")


def test_shipped_builtin_skill_fixtures_match_the_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    staged = Path(copytree(FIXTURES, tmp_path / "fixtures"))
    before = (staged / "skills.csv").read_bytes()
    _run_fixture_refresh(staged, monkeypatch)
    result = capsys.readouterr().out.strip()
    assert result == "Built-in fixture skills updated: none" and (staged / "skills.csv").read_bytes() == before, (
        f"Built-in skills in fixtures/ are stale ({result}). "
        "Run backend/.venv/bin/python scripts/refresh_builtin_skill_fixtures.py "
        "and commit the fixture changes."
    )


@pytest.mark.parametrize(("stale_csv", "stale_card"), [(True, True), (True, False), (False, True)])
def test_fixture_refresh_reports_partial_version_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_csv: bool, stale_card: bool,
) -> None:
    staged = Path(copytree(FIXTURES, tmp_path / "fixtures"))
    kid = skilllib.builtin_id("write-a-task")
    csv_file = staged / "skills.csv"
    row = next(row for row in read_rows(csv_file) if row["id"] == kid)
    card = staged / row["md_ref"]
    history = staged / keeplib.versions_ref(kid)
    n = max(version.n for version in keeplib.read_versions(ViewStore(staged), kid))
    if stale_csv:
        def lower_csv(rows: list[dict[str, str]]) -> bool:
            next(item for item in rows if item["id"] == kid)["versions_n"] = str(n - 1)
            return True

        rewrite_rows(csv_file, list(row), lower_csv)
    if stale_card:
        card.write_text(card.read_text(encoding="utf-8").replace(
            f"versions_n: {n}\n", f"versions_n: {n - 1}\n",
        ), encoding="utf-8")
    before = [path.read_bytes() for path in (csv_file, card, history)]

    expected = rf"{kid}.*history={n}.*skills\.csv={n - int(stale_csv)}.*card={n - int(stale_card)}"
    with pytest.raises(SystemExit, match=expected):
        _run_fixture_refresh(staged, monkeypatch)

    assert [path.read_bytes() for path in (csv_file, card, history)] == before


def test_agent_draft_preserves_operator_skill(client):
    kid = _new(client)
    before = client.get(f"/api/skills/{kid}").json()["skill"]["current"]
    response = client.post(f"/api/skills/{kid}/draft", json={"agent_id": AGENT, "skill_md": GOOD})
    assert response.status_code == 422
    assert client.get(f"/api/skills/{kid}").json()["skill"]["current"] == before
