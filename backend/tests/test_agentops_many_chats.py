"""The page asks for a project's agents every few seconds: its cost follows the number of chats, not its square."""
import builtins
import io
import json
import os

import pytest

from backend import app_settings, chatstore
from backend.agent_roles import SETTING
from backend.agentops import access, snapshot
from backend.db import ViewStore
from tests.conftest import make_chat

CHATS = 350
OPENS_PER_CHAT = 6


@pytest.fixture
def opened(monkeypatch):
    """Every meta.json opened, whoever opens it."""
    seen = []
    real = builtins.open, os.open

    def spy(call):
        def run(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)) and os.path.basename(os.fspath(file)) == "meta.json":
                seen.append(os.fspath(file))
            return call(file, *args, **kwargs)
        return run

    monkeypatch.setattr(builtins, "open", spy(real[0]))
    monkeypatch.setattr(io, "open", spy(real[0]))
    monkeypatch.setattr(os, "open", spy(real[1]))
    return seen


def test_reading_a_project_opens_each_chat_a_few_times(tmp_path, opened):
    root = tmp_path / "data"
    names = [f"ag-{n:08x}" for n in range(CHATS)]
    for name in names:
        make_chat(root, "app", name, [], session_ref=f"session-{name}")
    app_settings.save(root, {SETTING: True})
    view = ViewStore(root)
    opened.clear()
    answer = snapshot.read(view, "app")
    assert answer.team_mode and [a.agent_id for a in answer.agents] == names
    assert len(opened) <= OPENS_PER_CHAT * CHATS


def test_one_agent_is_read_as_the_full_walk_reads_it(tmp_path):
    root = tmp_path / "data"
    make_chat(root, "app", "ag-00000001", [], session_ref="Vega")
    make_chat(root, "Nova", "ag-00000001", [], session_ref="Sol")          # a resumed session's second folder
    make_chat(root, "app", "folder-1", [], agent_id="ag-00000002")         # filed under another name
    (root / "projects/app/chats/ag-00000004").mkdir()
    (root / "projects/app/chats/ag-00000004/meta.json").write_text("[]", encoding="utf-8")
    nameless = root / "projects/app/chats/ag-00000005"
    nameless.mkdir()
    (nameless / "meta.json").write_text(json.dumps({"session_ref": "Atlas"}), encoding="utf-8")
    view = ViewStore(root)
    everyone = view.captured_agents()
    for agent in ("ag-00000001", "ag-00000002", "ag-00000005"):
        assert view.captured_agents(agent) == [a for a in everyone if a["agent_id"] == agent] != []
    for agent in ("ag-00000004", "ag-00000009", "..", "../app", ""):
        assert view.captured_agents(agent) == (everyone if not agent else [])
    assert access.member(view, "ag-00000001", "app")


def test_a_folder_found_by_another_case_is_not_taken_for_the_agent(tmp_path, monkeypatch):
    """macOS and Windows answer «ag-0000000a» with the folder «AG-0000000A»."""
    root = tmp_path / "data"
    folder = root / "projects/app/chats/AG-0000000A"
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text("{}", encoding="utf-8")
    view = ViewStore(root)
    if not (folder.parent / "ag-0000000a").exists():
        (folder.parent / "ag-0000000a").symlink_to(folder, target_is_directory=True)
        real = chatstore._listed
        monkeypatch.setattr(chatstore, "_listed", lambda *a: [f for f in real(*a) if f.name != "ag-0000000a"])
    assert view.captured_agents("ag-0000000a") == []
    assert [a["agent_id"] for a in view.captured_agents("AG-0000000A")] == ["AG-0000000A"]


def test_a_chat_in_its_own_folder_hides_a_copy_filed_under_another_name(tmp_path):
    root = tmp_path / "data"
    make_chat(root, "app", "ag-00000001", [], session_ref="Vega")
    make_chat(root, "Nova", "ag-00000003", [], agent_id="ag-00000001")
    view = ViewStore(root)
    assert [a["project"] for a in view.captured_agents("ag-00000001")] == ["app"]
    assert view.captured_agents("ag-00000003") == []
