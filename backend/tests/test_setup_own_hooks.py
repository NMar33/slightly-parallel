"""Setup replaces and removes only the hook lines this server's Setup wrote.

What a line is — Setup's for this data folder, Setup's for another, Setup's
changed by hand, or another program's — is decided HERE, by how each line
was built, never by asking the product. The lines of earlier versions are
written out as those versions wrote them (``hook_command`` and
``_cursor_hook_command`` in the history of routers/setup.py).
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path, PureWindowsPath

import pytest
from fastapi.testclient import TestClient

from backend import setup_commands
from backend import folderstate
from backend.integration_text import (
    CLAUDE_EVENTS, CODEX_EVENTS, CURSOR_EVENTS, _remove_cursor_hooks, _remove_hooks, _upsert_cursor_hooks,
    _upsert_hooks, antigravity_hooks,
)
from backend.routers import setup
from backend.server import create_app
from backend.setup_work import EDITED, ELSEWHERE, OTHER, OWN, EditedHook, hook_line_kind

CLAUDE, CODEX, CURSOR, AGY = "claude", "codex", "cursor", "antigravity"
SCRIPT_OF = {CLAUDE: "claude-code-capture.py", CODEX: "claude-code-capture.py", CURSOR: "cursor-capture.py",
             AGY: "antigravity_capture.py"}
HERE, WIN_HERE = "/d", "D:\\data"

#: (the tool whose hooks file it stood in, the line as that version wrote it, the data folder it was written for)
SETUP_WROTE = {
    "14 Aug, first": (CLAUDE, 'python3 "/old/sp/scripts/hooks/claude-code-capture.py" --project demo --data-root "/d"', HERE),
    "29 Aug, --tool": (CODEX, 'python3 "/old/sp/scripts/hooks/claude-code-capture.py" --project demo --data-root "/d" --tool codex', HERE),
    "25 Sep, Windows interpreter": (
        CLAUDE, '"C:\\old\\backend\\.venv\\Scripts\\python.exe" "C:\\old\\scripts\\hooks\\claude-code-capture.py" '
        '--project demo --data-root "D:\\data"', WIN_HERE),
    "25 Sep, Windows launcher": (
        CLAUDE, 'py -3 "C:\\old\\scripts\\hooks\\claude-code-capture.py" --project demo --data-root "D:\\data"', WIN_HERE),
    "12 Oct, || exit 0": (
        CLAUDE, 'python3 "/old/sp/scripts/hooks/claude-code-capture.py" --project demo --data-root "/d" || exit 0', HERE),
    "12 Oct, Windows": (
        CODEX, 'py -3 "C:\\old\\scripts\\hooks\\claude-code-capture.py" --project demo --data-root "D:\\data" '
        '--tool codex || exit 0', WIN_HERE),
    "17 Oct, forward slashes": (
        CLAUDE, '"C:/old/backend/.venv/Scripts/python.exe" "C:/old/scripts/hooks/claude-code-capture.py" '
        '--project demo --data-root "D:/data" || exit 0', WIN_HERE),
    "17 Oct, Codex in PowerShell": (
        CODEX, '& "C:/old/backend/.venv/Scripts/python.exe" "C:/old/scripts/hooks/claude-code-capture.py" '
        '--project demo --data-root "D:/data" --tool codex; exit 0', WIN_HERE),
    "17 Oct, Codex in PowerShell, launcher": (
        CODEX, '& py -3 "C:/old/scripts/hooks/claude-code-capture.py" --project demo --data-root "D:/data" '
        '--tool codex; exit 0', WIN_HERE),
    "11 Nov, single quotes": (
        CLAUDE, "python3 '/old/s $p/scripts/hooks/claude-code-capture.py' --project demo "
        "--data-root '/d $x'\"'\"'y' || exit 0", "/d $x'y"),
    "19 Oct, Cursor": (CURSOR, 'python3 "/old/sp/scripts/hooks/cursor-capture.py" --data-root "/d" --project demo || exit 0', HERE),
    "19 Oct, Cursor on Windows": (
        CURSOR, '"C:/old/backend/.venv/Scripts/python.exe" "C:/old/scripts/hooks/cursor-capture.py" '
        '--data-root "D:/data" --project demo || exit 0', WIN_HERE),
    "11 Nov, Cursor, single quotes": (
        CURSOR, "python3 '/old/s`p/scripts/hooks/cursor-capture.py' --data-root '/d `x' --project demo || exit 0", "/d `x"),
    "8 Dec, Cursor in PowerShell": (
        CURSOR, '& "C:/old/backend/.venv/Scripts/python.exe" "C:/old/scripts/hooks/cursor-capture.py" '
        '--data-root "D:/da`$ta" --project demo; exit 0', "D:\\da$ta"),
    "8 Dec, Cursor in PowerShell, launcher": (
        CURSOR, '& py -3 "C:/old/scripts/hooks/cursor-capture.py" --data-root "D:/data" --project demo; exit 0', WIN_HERE),
    "9 Dec, Antigravity": (AGY, 'python3 "/old/sp/scripts/hooks/antigravity_capture.py" --data-root "/d" --project demo || exit 0', HERE),
    "9 Dec, Antigravity in PowerShell": (
        AGY, '& py -3 "C:/old/scripts/hooks/antigravity_capture.py" --data-root "D:/data" --project demo; exit 0', WIN_HERE),
}


def changed_by_hand(line: str) -> list[str]:
    """Setup's line with one thing done to it: still runs our script, no longer Setup's."""
    body = line.removesuffix(" || exit 0").removesuffix("; exit 0")
    tool_word = [line.replace("--tool codex", "--tool " + other) for other in ("custom", "claude-code", "Codex", "codex2")] \
        if "--tool codex" in line else [body + " --tool " + other + line[len(body):] for other in ("claude-code", "codex")]
    return tool_word + [
        line + "; mine",
        line + " && notify-send done",
        body + " --verbose" + line[len(body):],
        body + " --project other" + line[len(body):],
        "env X=1 " + line,
        "nice " + line.removeprefix("& "),
        line.replace("--project demo", "--project $(whoami)"),
        line.replace("--project demo", '--project "de mo"'),
        line.replace(" --project demo", ""),
        line.replace("--data-root", "--data_root"),
        ("& " + line) if not line.startswith("& ") else line.removeprefix("& "),
        body + " | tee /tmp/log",
        "(" + line + ")",
    ]


def another_programs(tool: str) -> list[str]:
    """Lines that name our script without running it from a checkout."""
    script = SCRIPT_OF[tool]
    return [
        f"notifier --skip {script}",
        f'echo "see {script}"',
        f'python3 "/opt/my-{script}" --project demo --data-root "/d" || exit 0',
        f'python3 "/opt/{script}" --project demo --data-root "/d" || exit 0',
        f'python3 "/sp/scripts/hooks2/{script}" --data-root "/d" --project demo || exit 0',
        f'python3 "/sp/scripts/hooks/{script}c" --data-root "/d" --project demo || exit 0',
        f'python3 "/sp/scripts/hooks/{script}.bak" --data-root "/d" --project demo || exit 0',
        f'python3 "scripts/hooks/{script}" --data-root "/d" --project demo || exit 0',
        "osascript notify.scpt",
    ]


def elsewhere(line: str, root: str) -> list[str]:
    """Setup's line for a data folder that is not this server's."""
    at = line.index("--data-root ") + len("--data-root ") + 1     # past the opening quote
    return [line[:at] + more + line[at:] for more in ("/x", "/X/", "x")]


@pytest.mark.parametrize("name", SETUP_WROTE)
def test_every_line_a_setup_wrote_is_known_and_one_change_makes_it_not_setups(name):
    tool, line, root = SETUP_WROTE[name]
    assert hook_line_kind(line, tool, root) == OWN
    assert hook_line_kind(line, tool, "") == ELSEWHERE   # no folder: nothing is this server's
    for other in elsewhere(line, root):
        assert hook_line_kind(other, tool, root) == ELSEWHERE, other
    for edited in changed_by_hand(line):
        assert hook_line_kind(edited, tool, root) == EDITED, edited
    for theirs in another_programs(tool):
        assert hook_line_kind(theirs, tool, root) == OTHER, theirs
    # A line Setup writes into one tool's file is not Setup's line in another's.
    for wrong in {CLAUDE, CODEX, CURSOR, AGY} - {tool}:
        assert hook_line_kind(line, wrong, root) in (EDITED, OTHER), wrong
        assert (hook_line_kind(line, wrong, root) == EDITED) == (SCRIPT_OF[wrong] == SCRIPT_OF[tool]), wrong


#: Setup's own line, and for each of its words the neighbours it must not be taken for.
FIELDS = {
    "the interpreter": ("python3", ["python", "python3.12", "/usr/bin/python3", "py -3", "python3 -u", "PYTHON3"]),
    "the checkout": ("/sp/scripts", ["/sp/../sp/scripts", "//sp/scripts", "/sp/./scripts", "sp/scripts", "/sp//scripts", "~/sp/scripts"]),
    "the script's folder": ("scripts/hooks/", ["scripts/hook/", "scripts/hooks/x/", "Scripts/hooks/", "hooks/"]),
    "the project": ("--project demo", ["--project Demo", "--project de mo", "--project demo/x", "--project", "--projects demo",
                                         "--project=demo", "--project -demo"]),
    "the data folder": ('"/d"', ['"/d/"', '"/D"', '"/d/../d"', '"~/d"', '"/dd"', '" /d"', "/d", "'/d'", '""']),
    "the flag": ("--data-root", ["--data_root", "--dataroot", "--data-root=", "-d"]),
    "the tail": (" || exit 0", [" || exit 1", " || true", "; exit 0", " |& exit 0", " || exit 0 ", "  || exit 0"]),
}


@pytest.mark.parametrize("tool", [CLAUDE, CODEX, CURSOR, AGY])
def test_each_word_of_setups_line_changed_to_its_neighbour_is_no_longer_setups(tool):
    line = NEW_LINE[tool]
    assert hook_line_kind(line, tool, HERE) == OWN
    for field, (word, neighbours) in FIELDS.items():
        assert line.count(word) == 1, (field, line)
        for neighbour in neighbours:
            changed = line.replace(word, neighbour)
            kind = hook_line_kind(changed, tool, HERE)
            if field == "the data folder" and neighbour in ('"/d/"', '"/D"', '"/d/../d"', '"~/d"', '"/dd"', '" /d"'):
                assert kind == ELSEWHERE, (field, changed)       # Setup's line, another folder's
            else:
                assert kind in (EDITED, OTHER), (field, changed)
            assert kind != OWN
    for other in ("demo2", "a", "x_y-1"):                       # the project code is not what makes it ours
        assert hook_line_kind(line.replace("--project demo", "--project " + other), tool, HERE) == OWN


def test_a_backslash_in_a_posix_data_folder_is_a_letter_not_a_separator():
    r"""On Linux /srv/a\b and /srv/a/b are two folders: another installation's line stays."""
    here, theirs = "/srv/a\\b", "/srv/a/b"
    for tool in (CLAUDE, CODEX, CURSOR, AGY):
        line = NEW_LINE[tool].replace('"/d"', '"/srv/a/b"')
        assert hook_line_kind(line, tool, theirs) == OWN
        assert hook_line_kind(line, tool, here) == ELSEWHERE, tool
        text = a_file(tool, line)
        assert remove(tool, text, here) == text
        both = install(tool, text, here)
        assert lines_of(tool, both)[0] == line and len(lines_of(tool, both)) == 2
        assert hook_line_kind(lines_of(tool, both)[1], tool, here) == OWN
        assert lines_of(tool, remove(tool, both, here)) == [line]


class _Interpreter(PureWindowsPath):
    found = True

    def exists(self) -> bool:
        return self.found


@pytest.mark.parametrize("system", ["here", "windows", "windows-no-interpreter"])
@pytest.mark.parametrize("root", ["plain", "spaced $x", "back`tick"])
def test_the_lines_setup_writes_are_the_ones_it_recognises(monkeypatch, system, root):
    """Each tool's line as each system's Setup builds it, on whatever system the test runs on."""
    data_root: Path | PureWindowsPath = Path("/srv") / root
    if system != "here":
        data_root = PureWindowsPath("D:\\") / root
        monkeypatch.setattr(setup_commands, "_windows", lambda: True)
        monkeypatch.setattr(_Interpreter, "found", system == "windows")
        monkeypatch.setattr(setup_commands, "_venv_python", lambda: _Interpreter(r"C:\sp\backend\.venv\Scripts\python.exe"))
        monkeypatch.setattr(setup_commands, "_CAPTURE_SCRIPT", PureWindowsPath(r"C:\sp\scripts\hooks\claude-code-capture.py"))
        monkeypatch.setattr(setup, "_CURSOR_SCRIPT", PureWindowsPath(r"C:\sp\scripts\hooks\cursor-capture.py"))
    written = {
        CLAUDE: setup_commands.hook_command("demo", data_root),  # type: ignore[arg-type]
        CODEX: setup_commands.hook_command("demo", data_root, tool="codex"),  # type: ignore[arg-type]
        CURSOR: setup._cursor_hook_command("demo", data_root, script=setup._CURSOR_SCRIPT),  # type: ignore[arg-type]
        AGY: setup._cursor_hook_command("demo", data_root, script=setup._CURSOR_SCRIPT.with_name(SCRIPT_OF[AGY])),  # type: ignore[arg-type]
    }
    for tool, line in written.items():
        assert hook_line_kind(line, tool, str(data_root)) == OWN, line
        assert hook_line_kind(line, tool, str(data_root) + "2") == ELSEWHERE, line


# ---------------------------------------------------------------------------
# One file, one line in it, install and remove: the tool × the kind of line
# ---------------------------------------------------------------------------

NEW_LINE = {
    CLAUDE: 'python3 "/sp/scripts/hooks/claude-code-capture.py" --project demo --data-root "/d" || exit 0',
    CODEX: 'python3 "/sp/scripts/hooks/claude-code-capture.py" --project demo --data-root "/d" --tool codex || exit 0',
    CURSOR: 'python3 "/sp/scripts/hooks/cursor-capture.py" --data-root "/d" --project demo || exit 0',
    AGY: 'python3 "/sp/scripts/hooks/antigravity_capture.py" --data-root "/d" --project demo || exit 0',
}
TOOLS = {
    "claude": (".claude/settings.local.json", SCRIPT_OF[CLAUDE], CLAUDE_EVENTS),
    "codex": (".codex/hooks.json", SCRIPT_OF[CODEX], CODEX_EVENTS),
    "cursor": (".cursor/hooks.json", SCRIPT_OF[CURSOR], CURSOR_EVENTS),
    "antigravity": (".agents/hooks.json", SCRIPT_OF[AGY], ("SessionStart", "PreInvocation", "Stop")),
}


def new_line(tool: str, root: str = HERE) -> str:
    """The line this server's Setup writes for ``root``, quoted as Setup quotes it."""
    from backend.setup_work import _sh_quoted
    return NEW_LINE[tool].replace('"/d"', _sh_quoted(root))


def a_file(tool: str, *lines: str) -> str:
    """A hooks file of ``tool`` that holds each line once an event, as the tool's own shape has it."""
    _, _, events = TOOLS[tool]
    if tool == "cursor":
        return json.dumps({"version": 1, "hooks": {e: [{"command": line} for line in lines] for e in events}}, indent=2) + "\n"
    if tool == "antigravity":
        group = {e: [{"type": "command", "command": line} for line in lines] for e in events}
        return json.dumps({"slightly-parallel": group, "theirs": {"Stop": [{"type": "command", "command": "x"}]}}, indent=2) + "\n"
    return json.dumps({"hooks": {e: [{"hooks": [{"type": "command", "command": line}]} for line in lines] for e in events},
                       "model": "kept"}, indent=2) + "\n"


def lines_of(tool: str, text: str) -> list[str]:
    """Every command in the file's first capture event, in order."""
    data = json.loads(text) if text.strip() else {}
    event = TOOLS[tool][2][0] if tool != "antigravity" else "Stop"
    hooks = data.get("slightly-parallel" if tool == "antigravity" else "hooks") or {}
    out = []
    for entry in hooks.get(event, []):
        out += [entry["command"]] if "command" in entry else [h["command"] for h in entry["hooks"]]
    return out


def install(tool: str, text: str, root: str = HERE) -> str:
    return install_line(tool, text, new_line(tool, root), root)


def install_line(tool: str, text: str, line: str, root: str) -> str:
    """Setup's merge of ``line`` into ``tool``'s hooks file, for the server whose data folder is ``root``."""
    rel, _, events = TOOLS[tool]
    if tool == "cursor":
        return _upsert_cursor_hooks(text, line, root)[0]
    if tool == "antigravity":
        return antigravity_hooks(text, line, root)[0]
    return _upsert_hooks(text, line, label=rel, events=events, data_root=root)[0]


def remove(tool: str, text: str, root: str = HERE) -> str:
    if tool == "cursor":
        return _remove_cursor_hooks(text, root)[0]
    if tool == "antigravity":
        return antigravity_hooks(text, None, root)[0]
    return _remove_hooks(text, tool, root)[0]


def shown_connected(tmp_path: Path, tool: str, text: str, root: str = HERE) -> bool:
    """What the Setup page says for this file."""
    target = tmp_path / TOOLS[tool][0]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    # Not Codex's global notify, which is another file's matter: the project's hooks file alone.
    return folderstate.tools_wired(str(tmp_path), root)[tool]


def old_lines(tool: str) -> list[str]:
    """Earlier Setups' lines for this tool and this server's POSIX data folder."""
    return [line for t, line, root in SETUP_WROTE.values() if t == tool and root == HERE]


@pytest.mark.parametrize("tool", TOOLS)
def test_a_line_of_an_earlier_setup_is_updated_in_place_and_removed(tmp_path, tool):
    assert old_lines(tool), tool
    for old in old_lines(tool) + [new_line(tool)]:
        text = a_file(tool, "their-hook --x", old)
        assert shown_connected(tmp_path, tool, text)
        after = install(tool, text)
        assert sorted(lines_of(tool, after)) == sorted(["their-hook --x", new_line(tool)]), old
        assert install(tool, after) == after
        assert lines_of(tool, remove(tool, text)) == ["their-hook --x"], old
        assert not shown_connected(tmp_path, tool, remove(tool, text))


@pytest.mark.parametrize("tool", TOOLS)
def test_another_programs_line_and_another_folders_line_stay_beside_ours(tmp_path, tool):
    for theirs in another_programs(tool) + elsewhere(new_line(tool), HERE):
        text = a_file(tool, theirs)
        assert not shown_connected(tmp_path, tool, text), theirs
        assert remove(tool, text) == text, theirs               # nothing of ours: not a byte
        after = install(tool, text)
        assert lines_of(tool, after) == [theirs, new_line(tool)], theirs
        assert shown_connected(tmp_path, tool, after)
        assert lines_of(tool, remove(tool, after)) == [theirs], theirs
        assert install(tool, after) == after


@pytest.mark.parametrize("tool", TOOLS)
def test_a_line_changed_by_hand_stops_the_install_and_is_never_removed(tmp_path, tool):
    for edited in changed_by_hand(new_line(tool)):
        for text in (a_file(tool, edited), a_file(tool, "their-hook", edited), a_file(tool, edited, new_line(tool))):
            with pytest.raises(EditedHook) as refusal:
                install(tool, text)
            assert edited in str(refusal.value) and "by hand" in str(refusal.value)
            left = remove(tool, text)
            assert edited in lines_of(tool, left) and new_line(tool) not in lines_of(tool, left), edited
        assert not shown_connected(tmp_path, tool, a_file(tool, edited)), edited
        notes = folderstate.hooks_not_setups(str(tmp_path), HERE)
        assert notes[tool]["edited"] is True and notes[tool]["file"].endswith(TOOLS[tool][0].split("/")[-1])


@pytest.mark.parametrize("tool", TOOLS)
def test_the_page_says_connected_exactly_when_remove_takes_a_line_out(tmp_path, tool):
    """One test for three readers: the page, the removal, the install."""
    values = old_lines(tool) + [new_line(tool)] + another_programs(tool) + elsewhere(new_line(tool), HERE) \
        + changed_by_hand(new_line(tool))
    for line in values:
        text = a_file(tool, line)
        connected = shown_connected(tmp_path, tool, text)
        removes = remove(tool, text) != text
        try:
            adds_none = len(lines_of(tool, install(tool, text))) == 1
        except EditedHook:
            adds_none = False
        assert connected == removes == adds_none, line


def test_a_handler_of_the_operators_in_our_entry_stays_when_ours_goes():
    """Claude Code and Codex keep a list of handlers an entry: ours goes, theirs stays where it was."""
    for tool in ("claude", "codex"):
        events = TOOLS[tool][2]
        entry = {"matcher": "mine", "hooks": [{"type": "command", "command": "before"},
                                              {"type": "command", "command": new_line(tool)},
                                              {"type": "command", "command": "after"}]}
        text = json.dumps({"hooks": {e: [entry] for e in events}})
        left = json.loads(remove(tool, text))["hooks"]
        assert all(left[e] == [{"matcher": "mine", "hooks": [entry["hooks"][0], entry["hooks"][2]]}] for e in events)


@pytest.mark.parametrize("tool", TOOLS)
def test_two_installations_keep_one_line_each_in_any_order(tool):
    """The operator's working server and the development one, wired to one project folder."""
    a, b = HERE, "/other-data"
    steps = [("install", a), ("install", b), ("remove", a), ("remove", b)]
    for order in itertools.permutations(steps):
        text, wired = a_file(tool, "their-hook"), set()
        for action, root in order:
            text = (install if action == "install" else remove)(tool, text, root)
            wired = wired | {root} if action == "install" else wired - {root}
            assert sorted(lines_of(tool, text)) == sorted(["their-hook"] + [new_line(tool, r) for r in wired]), order
        # Twice the same step changes nothing: no line of either is doubled.
        again = install(tool, install(tool, a_file(tool), a), b)
        assert install(tool, install(tool, again, b), a) == again


# ---------------------------------------------------------------------------
# Through the routes
# ---------------------------------------------------------------------------

@pytest.fixture()
def env(tmp_path: Path):
    data_root = tmp_path / "data"
    data_root.mkdir()
    project = tmp_path / "my-app"
    project.mkdir()
    with TestClient(create_app(data_root=data_root, watch=False)) as client:
        yield client, data_root, project


WRITE = {"claude": {}, "codex": {"write_codex_hooks": True}, "cursor": {"write_cursor_hooks": True},
         "antigravity": {"write_antigravity_hooks": True}}


def _integrate(client, project, tool, dry_run=False):
    body = {"project_code": "my-app", "project_dir": str(project), "write_claude_hooks": tool == "claude",
            "dry_run": dry_run, **WRITE[tool]}
    return client.post("/api/setup/integrate", json=body)


def _name_in(folder, file) -> str:
    """A file's name from the folder, written as TOOLS writes it: with "/" on every system."""
    return file.relative_to(folder).as_posix()


def _tree(folder: Path) -> dict[str, bytes]:
    return {_name_in(folder, p): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("tool", TOOLS)
def test_a_file_of_the_tree_is_found_by_the_tools_name_on_windows_too(tool):
    """Windows writes a path with "\\": the tree must not be keyed by it (the test below looks a hooks file up)."""
    from pathlib import PureWindowsPath

    folder = PureWindowsPath("C:\\work\\my-app")
    file = folder.joinpath(*TOOLS[tool][0].split("/"))
    assert "\\" in str(file.relative_to(folder)) and _name_in(folder, file) == TOOLS[tool][0]


def _row(client, project):
    return next(r for r in client.get("/api/setup/info").json()["integrations"] if r["path"] == str(project))


@pytest.mark.parametrize("tool", TOOLS)
def test_connect_is_refused_before_any_write_when_a_hook_was_changed_by_hand(env, monkeypatch, tool):
    client, data_root, project = env
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", data_root.parent / "codex-config.toml")
    assert _integrate(client, project, tool).status_code == 200
    target = project / TOOLS[tool][0]
    ours = lines_of(tool, target.read_text(encoding="utf-8"))[-1]
    assert _row(client, project)["tools"][tool] is True and _row(client, project)["hooks_not_setups"] == {}
    edited = ours + "; mine"
    target.write_text(target.read_text(encoding="utf-8").replace(json.dumps(ours)[1:-1], json.dumps(edited)[1:-1]), encoding="utf-8")
    before = _tree(project)

    for dry_run in (True, False):
        refused = _integrate(client, project, tool, dry_run)
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert "changed by hand" in detail and "Nothing was written" in detail and edited in detail
        assert TOOLS[tool][0].split("/")[-1] in detail
        assert _tree(project) == before
    row = _row(client, project)
    assert row["tools"][tool] is False
    assert row["hooks_not_setups"][tool] == {"file": str(target), "edited": True, "elsewhere": False, "unreadable": ""}

    forgotten = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project)})
    assert forgotten.status_code == 200, forgotten.text
    assert forgotten.json()["hooks_left"][tool]["edited"] is True
    # The hooks are as they were; Claude Code's file also held Setup's status line, which went.
    group = "slightly-parallel" if tool == "antigravity" else "hooks"
    assert json.loads(target.read_text(encoding="utf-8"))[group] == json.loads(before[TOOLS[tool][0]])[group]
    if tool != "claude":
        assert target.read_bytes() == before[TOOLS[tool][0]]


@pytest.mark.parametrize("tool", TOOLS)
def test_a_second_installations_hook_is_named_on_the_page_and_left_by_disconnect(env, monkeypatch, tool):
    client, data_root, project = env
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", data_root.parent / "codex-config.toml")
    theirs = new_line(tool, "/another/installation")
    target = project / TOOLS[tool][0]
    target.parent.mkdir(parents=True)
    target.write_text(a_file(tool, theirs), encoding="utf-8")
    assert _integrate(client, project, tool).status_code == 200
    lines = lines_of(tool, target.read_text(encoding="utf-8"))
    assert lines[0] == theirs and len(lines) == 2
    assert hook_line_kind(lines[1], tool, str(data_root)) == OWN
    row = _row(client, project)
    assert row["tools"][tool] is True
    assert row["hooks_not_setups"][tool] == {"file": str(target), "edited": False, "elsewhere": True, "unreadable": ""}
    # The same connect again: still one line each.
    assert _integrate(client, project, tool).status_code == 200
    assert lines_of(tool, target.read_text(encoding="utf-8")) == lines

    forgotten = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project)})
    assert forgotten.status_code == 200, forgotten.text
    assert forgotten.json()["hooks_left"][tool]["elsewhere"] is True
    assert lines_of(tool, target.read_text(encoding="utf-8")) == [theirs]


# ---------------------------------------------------------------------------
# Setup's line where Setup does not put it
# ---------------------------------------------------------------------------

def _moved(tool: str, how: str) -> str:
    """A hooks file with this server's own line put somewhere by hand."""
    line, events = new_line(tool), TOOLS[tool][2]
    data = json.loads(a_file(tool))
    group = data["slightly-parallel" if tool == "antigravity" else "hooks"]
    nested = tool in ("claude", "codex")
    handler = {"command": line} if tool == "cursor" else {"type": "command", "command": line}
    if how == "another-event":
        group["PreToolUse"] = [{"hooks": [handler]} if nested else handler]
    elif how == "a-key-added":
        group[events[0]] = [{"hooks": [{**handler, "timeout": 5}]} if nested else {**handler, "timeout": 5}]
    elif how == "another-type":
        group[events[0]] = [{"hooks": [{"type": "prompt", "command": line}]} if nested else {"type": "prompt", "command": line}]
    elif how == "the-other-shape":   # Cursor's flat entry in Claude Code's file, and the reverse
        group[events[0]] = [{"command": line}] if nested else [{"hooks": [{"type": "command", "command": line}]}]
    return json.dumps(data, indent=2) + "\n"


@pytest.mark.parametrize("how", ["another-event", "a-key-added", "another-type", "the-other-shape"])
@pytest.mark.parametrize("tool", TOOLS)
def test_setups_line_put_elsewhere_by_hand_is_not_connected_not_removed_and_stops_the_install(tmp_path, tool, how):
    """The page, the removal and the install walk one list: tool × event × handler as Setup writes it."""
    if how == "the-other-shape" and tool in ("cursor", "antigravity"):
        return   # a nested entry in a flat file holds no command of its own: nothing there runs

    text = _moved(tool, how)
    assert not shown_connected(tmp_path, tool, text), text
    assert remove(tool, text) == text
    with pytest.raises(EditedHook):
        install(tool, text)
    assert folderstate.hooks_not_setups(str(tmp_path), HERE)[tool]["edited"] is True


# ---------------------------------------------------------------------------
# There and back, over the whole grid: what the writer writes, and what every
# earlier Setup wrote, is known, updated in place and taken out again
# ---------------------------------------------------------------------------

from pathlib import PurePosixPath  # noqa: E402

GRID = {
    "posix": {
        "checkouts": ["/sp", "/my sp", "/s $p", "/a'b", ""],                      # "" is a checkout at /
        "roots": ["/d", "/d x", "/d$x", "/a\\b", "/it's"],
    },
    "windows": {
        "checkouts": ["C:\\sp", "C:\\my sp", "\\\\host\\share\\sp", "D:"],        # D: is a checkout at the drive's root
        "roots": ["D:\\data", "D:\\my data", "D:\\", "\\\\host\\share\\data"],
    },
}


def _was(word: str) -> str:
    """Double quotes, as every Setup before 11 Nov wrote a path."""
    return f'"{word}"'


def _now(word: str) -> str:
    """As Setup quotes a path for sh since 11 Nov (written here from that commit, not taken from the product)."""
    import shlex
    return shlex.quote(word) if set('$`\\"!') & set(word) else f'"{word}"'


def earlier_lines(tool: str, system: str, checkout: str, venv: bool, root: str) -> list[str]:
    """Every line the earlier Setups wrote for this tool, system, checkout and
    data folder, period by period, as their code built it (routers/setup.py
    in 28a6b6d88, a7b6bd9ce, df4f161f4, e4ef8c64e, cabee9f67, 0b933b9d3,
    5198525c1, 7a380aaef, 13830a016, 1a66d907e)."""
    script = SCRIPT_OF[tool]
    tool_flag = " --tool codex" if tool == CODEX else ""
    capture = tool in (CLAUDE, CODEX)

    def line(python: str, path: str, folder: str, tail: str) -> str:
        flags = f"--project demo --data-root {folder}" if capture else f"--data-root {folder} --project demo"
        return f"{python} {path} {flags}{tool_flag}{tail}"

    if system == "posix":
        path = f"{checkout}/scripts/hooks/{script}"
        out = []
        if capture:
            out.append(line("python3", _was(path), _was(root), ""))                 # 14 Aug
        if tool != AGY:
            out.append(line("python3", _was(path), _was(root), " || exit 0"))       # 12 Oct; Cursor 19 Oct
        out.append(line("python3", _now(path), _now(root), " || exit 0"))            # 11 Nov
        # A path with a double quote in it never made a line a shell could run: not a form to keep.
        return [text for text in out if '"' not in checkout + root]
    path = f"{checkout}\\scripts\\hooks\\{script}"
    own = f"{checkout}\\backend\\.venv\\Scripts\\python.exe"
    slashed = lambda word: word.replace("\\", "/")   # noqa: E731
    python_was = f'"{own}"' if venv else "py -3"
    python_now = f'"{slashed(own)}"' if venv else "py -3"
    out = []
    if capture:
        out.append(line("python3", _was(path), _was(root), ""))                      # before 25 Sep
        out.append(line(python_was, _was(path), _was(root), ""))                     # 25 Sep
        out.append(line(python_was, _was(path), _was(root), " || exit 0"))           # 12 Oct
    if tool != AGY:
        out.append(line(python_now, _was(slashed(path)), _was(slashed(root)), " || exit 0"))   # 17 Oct; Cursor 19 Oct
    if tool == CODEX:
        out.append("& " + line(python_now, _was(slashed(path)), _was(slashed(root)), "; exit 0"))   # 17 Oct
    if not capture:
        out.append("& " + line(python_now, _was(slashed(path)), _was(slashed(root)), "; exit 0"))   # 8 Dec, 9 Dec
    return out


def written_now(monkeypatch, tool: str, system: str, checkout: str, venv: bool, root: str) -> str:
    """The line today's writer builds on that system, whatever system the test runs on."""
    flavour = PureWindowsPath if system == "windows" else PurePosixPath
    join = "\\" if system == "windows" else "/"
    monkeypatch.setattr(setup_commands, "_windows", lambda: system == "windows")
    monkeypatch.setattr(_Interpreter, "found", venv)
    monkeypatch.setattr(setup_commands, "_venv_python", lambda: _Interpreter(checkout + r"\backend\.venv\Scripts\python.exe"))
    monkeypatch.setattr(setup_commands, "_CAPTURE_SCRIPT", flavour(checkout + join + join.join(("scripts", "hooks", SCRIPT_OF[CLAUDE]))))
    cursor_script = flavour(checkout + join + join.join(("scripts", "hooks", SCRIPT_OF[CURSOR])))
    monkeypatch.setattr(setup, "_CURSOR_SCRIPT", cursor_script)
    folder = flavour(root)
    assert str(folder) == root, (root, str(folder))     # the string the server compares with
    if tool == CLAUDE:
        return setup_commands.hook_command("demo", folder)  # type: ignore[arg-type]
    if tool == CODEX:
        return setup_commands.hook_command("demo", folder, tool="codex")  # type: ignore[arg-type]
    script = cursor_script if tool == CURSOR else cursor_script.with_name(SCRIPT_OF[AGY])
    return setup._cursor_hook_command("demo", folder, script=script)  # type: ignore[arg-type]


@pytest.mark.parametrize("system", GRID)
@pytest.mark.parametrize("tool", TOOLS)
def test_there_and_back_over_the_grid(tmp_path, monkeypatch, tool, system):
    grid = GRID[system]
    new_checkout = "C:\\new sp" if system == "windows" else "/new sp"
    seen = 0
    for checkout in grid["checkouts"]:
        for venv in ((True, False) if system == "windows" else (False,)):
            for root in grid["roots"]:
                where = (tool, system, checkout, venv, root)
                # (a) What the writer wrote: connected, nothing added by a second install, removed clean.
                line = written_now(monkeypatch, tool, system, checkout, venv, root)
                first = install_line(tool, a_file(tool, "their-hook"), line, root)
                assert lines_of(tool, first) == ["their-hook", line], where
                assert shown_connected(tmp_path, tool, first, root), where
                assert install_line(tool, first, line, root) == first, where
                assert lines_of(tool, remove(tool, first, root)) == ["their-hook"], where
                assert not shown_connected(tmp_path, tool, remove(tool, first, root), root), where
                # (b) What each earlier Setup wrote: connected, updated in place by today's
                # install from another checkout — one line, not two — and removed.
                today = written_now(monkeypatch, tool, system, new_checkout, venv, root)
                for old in earlier_lines(tool, system, checkout, venv, root):
                    seen += 1
                    text = a_file(tool, "their-hook", old)
                    assert shown_connected(tmp_path, tool, text, root), (where, old)
                    after = install_line(tool, text, today, root)
                    assert sorted(lines_of(tool, after)) == sorted(["their-hook", today]), (where, old)
                    assert lines_of(tool, remove(tool, text, root)) == ["their-hook"], (where, old)
                    assert lines_of(tool, remove(tool, after, root)) == ["their-hook"], (where, old)
                    # And for another server the same line is another folder's: left alone.
                    other = root + "2"
                    assert remove(tool, text, other) == text, (where, old)
    assert seen >= 20, seen


# ---------------------------------------------------------------------------
# One reader of a hooks file, for the page, the install and the removal
# ---------------------------------------------------------------------------

MARK = "﻿"     # the byte-order mark some editors put first in a file


@pytest.mark.parametrize("mark", ["", MARK], ids=["plain", "with-a-mark"])
@pytest.mark.parametrize("tool", TOOLS)
def test_a_file_with_a_byte_order_mark_is_read_written_and_kept_as_any_other(tmp_path, tool, mark):
    """Status, install, removal: one answer, with another program's hook beside ours, and the mark stays."""
    text = mark + a_file(tool, "their-hook")
    assert not shown_connected(tmp_path, tool, text)
    assert remove(tool, text) == text
    after = install(tool, text)
    assert after.startswith(mark) and not after[len(mark):].startswith(MARK)
    assert lines_of(tool, after[len(mark):]) == ["their-hook", new_line(tool)]
    assert shown_connected(tmp_path, tool, after)
    assert (tmp_path / TOOLS[tool][0]).read_bytes().startswith(b"\xef\xbb\xbf") == bool(mark)
    assert install(tool, after) == after
    left = remove(tool, after)
    assert left.startswith(mark) and lines_of(tool, left[len(mark):]) == ["their-hook"]
    assert not shown_connected(tmp_path, tool, left)
    assert folderstate.hooks_not_setups(str(tmp_path), HERE) == {}


#: An explicit JSON null where the hooks or one event's entries would be, as each tool's file was
#: read before there was one reader: nothing there for the three files other programs share
#: (`"hooks": null` is seen in the wild), a refusal for Antigravity's, whose group is Setup's own.
NULL_READS_AS_NOTHING = {"claude": True, "codex": True, "cursor": True, "antigravity": False}


@pytest.mark.parametrize("mark", ["", MARK], ids=["plain", "with-a-mark"])
@pytest.mark.parametrize("null", ["the hooks", "an event"])
@pytest.mark.parametrize("tool", TOOLS)
def test_an_explicit_null_is_read_as_it_always_was_for_each_tool(tmp_path, tool, null, mark):
    """Tool × where the null stands × the page, the install, the removal. A key that is absent is
    another matter (nothing, for every tool); the mark changes nothing."""
    from backend.integration_text import UnreadableHooks

    group = "slightly-parallel" if tool == "antigravity" else "hooks"
    body = {group: None, "other": "user"} if null == "the hooks" else {group: {TOOLS[tool][2][-1]: None}, "other": "user"}
    text = mark + json.dumps(body)
    assert not shown_connected(tmp_path, tool, text)
    said = folderstate.hooks_not_setups(str(tmp_path), HERE)
    if NULL_READS_AS_NOTHING[tool]:
        assert said == {}                                          # nothing to tell on the page
        assert remove(tool, text) == text                          # nothing of ours: not a byte changes
        after = install(tool, text)
        assert after.startswith(mark) and lines_of(tool, after[len(mark):]) == [new_line(tool)]
        assert json.loads(after[len(mark):])["other"] == "user"
        assert shown_connected(tmp_path, tool, after) and remove(tool, after) != after
    else:
        assert said[tool]["unreadable"]
        for act in (install, remove):
            with pytest.raises(UnreadableHooks) as refusal:
                act(tool, text)
            assert str(refusal.value) == said[tool]["unreadable"]
    # The key not there at all: nothing, for every tool.
    absent = mark + json.dumps({"other": "user"})
    assert not shown_connected(tmp_path, tool, absent) and folderstate.hooks_not_setups(str(tmp_path), HERE) == {}
    assert remove(tool, absent) == absent
    assert lines_of(tool, install(tool, absent)[len(mark):]) == [new_line(tool)]


def _broken(tool: str) -> dict[str, str]:
    """Files Setup cannot walk as that tool's hooks."""
    group = "slightly-parallel" if tool == "antigravity" else "hooks"
    event = TOOLS[tool][2][-1]
    nulls = {} if NULL_READS_AS_NOTHING[tool] else {
        "the hooks null": json.dumps({group: None, "other": "user"}),
        "an event null": json.dumps({group: {event: None}}),
    }
    return nulls | {
        "not JSON": '{"hooks": ',
        "a list": "[]",
        "a word": '"hooks"',
        "the hooks a list": json.dumps({group: []}),
        "the hooks a word": json.dumps({group: "none"}),
        "an event not a list": json.dumps({group: {event: {"command": new_line(tool)}}}),
    }


@pytest.mark.parametrize("mark", ["", MARK], ids=["plain", "with-a-mark"])
@pytest.mark.parametrize("tool", TOOLS)
def test_a_file_setup_cannot_read_gets_one_refusal_from_the_page_the_install_and_the_removal(tmp_path, tool, mark):
    from backend.integration_text import UnreadableHooks

    for name, body in _broken(tool).items():
        text = mark + body
        assert not shown_connected(tmp_path, tool, text), name
        said = folderstate.hooks_not_setups(str(tmp_path), HERE)[tool]
        assert said["unreadable"] and TOOLS[tool][0] in said["unreadable"], (name, said)
        assert (said["edited"], said["elsewhere"]) == (False, False)
        for act in (install, remove):
            with pytest.raises(UnreadableHooks) as refusal:
                act(tool, text)
            assert str(refusal.value) == said["unreadable"], (name, act.__name__)
    # An empty file is no file: not connected, nothing to refuse, the install fills it.
    for nothing in ("", " \n", mark):
        assert not shown_connected(tmp_path, tool, nothing)
        assert folderstate.hooks_not_setups(str(tmp_path), HERE) == {}
        assert remove(tool, nothing) == nothing
        assert lines_of(tool, install(tool, nothing)[len(mark) if nothing == mark else 0:]) == [new_line(tool)]


@pytest.mark.parametrize("tool", TOOLS)
def test_connect_and_disconnect_through_the_routes_keep_the_mark_and_the_neighbour(env, monkeypatch, tool):
    client, data_root, project = env
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", data_root.parent / "codex-config.toml")
    target = project / TOOLS[tool][0]
    target.parent.mkdir(parents=True)
    target.write_bytes(b"\xef\xbb\xbf" + a_file(tool, "their-hook").encode())
    assert _integrate(client, project, tool).status_code == 200
    assert target.read_bytes().startswith(b"\xef\xbb\xbf")
    lines = lines_of(tool, target.read_text(encoding="utf-8-sig"))
    assert lines[0] == "their-hook" and hook_line_kind(lines[-1], tool, str(data_root)) == OWN
    row = _row(client, project)
    assert row["tools"][tool] is True and row["hooks_not_setups"] == {}
    forgotten = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project)})
    assert forgotten.status_code == 200 and forgotten.json()["hooks"] == "updated", forgotten.text
    assert target.read_bytes().startswith(b"\xef\xbb\xbf")
    assert lines_of(tool, target.read_text(encoding="utf-8-sig")) == ["their-hook"]


#: Bytes no reader of a hooks file gets through, each failing in its own place: the JSON cut short;
#: a number Python refuses to parse (ValueError, not a JSON error); nesting past the parser's depth
#: (RecursionError); bytes that are not UTF-8 (the file cannot be decoded at all).
NO_READER_GETS_THROUGH = {
    "JSON cut short, after a mark": b'\xef\xbb\xbf{"hooks": ',
    "a number too long to parse": b'{"extra": ' + b"1" * 5000 + b"}",
    "nesting too deep to parse": b'{"extra": ' + b"[" * 200_000 + b"]" * 200_000 + b"}",
    "not UTF-8": b'{"hooks": "\xff"}',
}


@pytest.mark.parametrize("content", NO_READER_GETS_THROUGH)
@pytest.mark.parametrize("tool", TOOLS)
def test_a_file_setup_cannot_read_is_refused_by_the_routes_with_the_reason_the_page_shows(env, monkeypatch, tool, content):
    """Whatever stops the reading, the page still answers (and says why for that tool alone),
    connect refuses with that reason and writes nothing, disconnect says so and leaves the file."""
    unreadable = NO_READER_GETS_THROUGH[content]
    client, data_root, project = env
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", data_root.parent / "codex-config.toml")
    assert _integrate(client, project, "claude").status_code == 200           # the folder is known to the server
    target = project / TOOLS[tool][0]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(unreadable)
    assert client.get("/api/setup/info").status_code == 200
    reason = _row(client, project)["hooks_not_setups"][tool]["unreadable"]
    assert reason and _row(client, project)["tools"][tool] is False
    before = _tree(project)
    for dry_run in (True, False):
        refused = _integrate(client, project, tool, dry_run)
        assert refused.status_code == 422 and reason in refused.json()["detail"], refused.text
        assert _tree(project) == before
    forgotten = client.post("/api/setup/forget", json={"project_code": "my-app", "path": str(project)})
    assert forgotten.status_code == 200, forgotten.text
    assert forgotten.json()["hooks"] == "unreadable" and forgotten.json()["hooks_left"][tool]["unreadable"] == reason
    assert target.read_bytes() == unreadable
