"""The terminals' chat links are read with one look per chat and the panes the list already has."""

import json
import os
from pathlib import Path

import pytest

from backend import chatstore, termlib


def _chat(root: Path, project: str, agent: str, **meta) -> Path:
    folder = root / "projects" / project / "chats" / agent
    folder.mkdir(parents=True)
    if meta:
        (folder / "meta.json").write_text(json.dumps({"agent_id": agent, **meta}), encoding="utf-8")
    return folder


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(termlib, "_link_cache", (None, 0.0, {}))
    monkeypatch.setattr(termlib, "_link_meta_cache", (None, {}))
    _chat(tmp_path, "ALPHA", "cc-aaaa0001", terminal="t00000001", last_active="2026-12-01T10:00:00")
    _chat(tmp_path, "ALPHA", "cc-aaaa0002")  # no meta.json
    _chat(tmp_path, "ALPHA", chatstore.INCOMING + "cc-aaaa0003", terminal="t00000003")  # a move under way
    _chat(tmp_path, "BETA", "codex-bbbb0001", terminal="t00000002", tool="codex", last_active="2026-12-01T11:00:00")
    _chat(tmp_path, "BETA", "cc-bbbb0002", last_active="2026-12-01T09:00:00")  # no terminal
    (tmp_path / "projects" / "BETA" / "chats" / "notes.txt").write_text("a file among the chat folders")
    (tmp_path / "projects" / "GAMMA").mkdir()  # a project with no chats folder
    (tmp_path / "projects" / "stray-file").write_text("a file among the projects")
    return tmp_path


def test_text_paths_name_the_same_chat_folders_in_the_same_order(root):
    if hasattr(os, "symlink"):
        try:
            os.symlink(root / "projects" / "ALPHA" / "chats" / "cc-aaaa0001", root / "projects" / "BETA" / "chats" / "cc-linked01")
        except OSError:
            pass  # Windows without the right to link

    walked = list(termlib._link_chats(root, None, True))

    assert walked == [(agent, str(folder)) for _project, agent, folder in chatstore.iter_chats(root, sort=False)]
    assert {"cc-aaaa0001", "cc-aaaa0002", "codex-bbbb0001", "cc-bbbb0002"} <= {agent for agent, _ in walked}
    assert not any(agent.startswith(chatstore.INCOMING) for agent, _ in walked)
    assert list(termlib._link_chats(root / "nowhere", None, True)) == []
    kept = termlib._LinkWalk()
    assert list(termlib._link_chats(root, kept, True)) == walked == list(termlib._link_chats(root, kept, False))


def test_the_links_use_the_panes_they_are_given(root, monkeypatch):
    monkeypatch.setattr(termlib, "tmux_panes", lambda _root: pytest.fail("tmux was asked again"))
    panes = {"t00000002": {"fg": "codex", "activity": 0.0, "dead": True, "pid": "100"}}

    links, cache = termlib._scan_agent_links(root, {}, panes)
    assert set(links) == {"t00000001"}  # the Codex chat's pane is dead and no tab is recorded for it
    assert termlib.agent_links(root, fresh=True, panes=panes) == links
    assert set(cache) == {str(p) for p in (root / "projects").glob("*/chats/*/meta.json") if chatstore.INCOMING not in str(p)}


def test_without_panes_the_links_ask_tmux_once_and_only_for_a_codex_chat(root, monkeypatch):
    asked = []
    monkeypatch.setattr(termlib, "tmux_panes", lambda data_root: asked.append(data_root) or {})

    termlib._scan_agent_links(root, {})
    assert asked == [root]
    (root / "projects" / "BETA" / "chats" / "codex-bbbb0001" / "meta.json").unlink()
    termlib._scan_agent_links(root, {})
    assert asked == [root]


def test_the_terminal_list_reads_the_panes_once(root, monkeypatch):
    registry = termlib.registry_path(root)
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"sessions": [{"id": "t00000001", "backend": "tmux"}, {"id": "t00000002", "backend": "tmux"}]}))
    reads = []
    monkeypatch.setattr(termlib, "tmux_path", lambda: "/synthetic/tmux")
    monkeypatch.setattr(termlib, "tmux_panes", lambda data_root: reads.append(data_root) or {
        "t00000001": {"fg": "sh", "activity": 0.0, "dead": False, "pid": "0"}})
    monkeypatch.setattr(termlib, "_parent_pids", lambda: None)

    rows = termlib.listing(root, fresh_links=True)

    assert len(reads) == 1
    assert {row["id"]: row["state"] for row in rows} == {"t00000001": "shell", "t00000002": "ended"}
    assert next(row for row in rows if row["id"] == "t00000001")["agent_id"] == "cc-aaaa0001"
