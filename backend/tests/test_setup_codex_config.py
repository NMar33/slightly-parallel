"""Setup leaves an unreadable Codex config in the operator's hands."""
from pathlib import Path

import pytest

from backend import setup_commands
from backend import file_safety
from backend.routers import setup

HERE = "/d"
THIS_SERVERS_FOLDER = setup._codex_data_root
OURS = b'notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]'
OWNED = (
    OURS + b'\r\n'
    b'[mcp_servers.slightly-parallel]\r\ncommand = "old"\r\n'
)
DAMAGED = OWNED + b'[features\r\nkeep_me = true\r\n'


@pytest.fixture()
def config_paths(tmp_path, monkeypatch):
    codex_home = tmp_path / "scratch-codex"
    codex_home.mkdir()
    config = codex_home / "config.toml"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(setup, "CODEX_CONFIG_PATH", config)
    # The data folder Setup's own notify names in this file's fixtures.
    monkeypatch.setattr(setup, "_codex_data_root", lambda request: HERE)
    project = tmp_path / "project"
    project.mkdir()
    return config, project


def setup_request(client, project, action, dry_run=False):
    if action == "rewire":
        return client.post("/api/setup/integrate", json={
            "project_code": "example", "project_dir": str(project),
            "write_codex_hooks": True, "dry_run": dry_run,
        })
    return client.post("/api/setup/codex", json={"action": action, "dry_run": dry_run})


@pytest.mark.parametrize("contents", [
    b'model = "my-choice"\n[features]\nmy_feature =\n',
    DAMAGED,
    OWNED + b'["features]\nkeep_me = true\n',
    b'raw = "\xff"\n',
])
def test_status_reports_unreadable_codex_config(client, config_paths, contents):
    config, _ = config_paths
    config.write_bytes(contents)
    status = client.get("/api/setup/info").json()["codex"]
    assert (status["state"], status["config"]) == ("unreadable", str(config))
    assert str(config) in status["error"]
    assert config.read_bytes() == contents


@pytest.mark.parametrize("action", ["install", "remove", "rewire"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_setup_refuses_to_edit_unreadable_codex_config(client, config_paths, action, dry_run):
    config, project = config_paths
    config.write_bytes(DAMAGED)
    response = setup_request(client, project, action, dry_run)
    assert config.read_bytes() == DAMAGED
    assert response.status_code == 422
    assert str(config) in response.json()["detail"]
    assert list(config.parent.iterdir()) == [config]
    assert list(project.iterdir()) == []


@pytest.mark.parametrize("action", ["install", "remove", "rewire"])
@pytest.mark.parametrize(("edited", "status"), [
    pytest.param(DAMAGED, 422, id="damaged"),
    pytest.param(OWNED + b'[features]\r\nkeep_me = true\r\n', 409, id="readable"),
])
def test_codex_config_edit_during_staging_survives(client, config_paths, monkeypatch, action, edited, status):
    config, project = config_paths
    config.write_bytes(OWNED)
    original_chmod = file_safety.os.chmod
    staged = []

    def edit_while_staging(path, mode):
        original_chmod(path, mode)
        target = Path(path)
        if target.parent == config.parent and target.name.startswith(f".{config.name}."):
            staged.append(target)
            config.write_bytes(edited)

    monkeypatch.setattr(file_safety.os, "chmod", edit_while_staging)
    response = setup_request(client, project, action)
    assert len(staged) == 1
    assert config.read_bytes() == edited
    assert response.status_code == status
    assert str(config) in response.json()["detail"]
    assert list(config.parent.iterdir()) == [config]


# Lines that look like Setup's own headers or notify, inside a user's multi-line strings.
IN_STRING = (
    b'model = "my-choice"\n'
    b'notes = """\n[mcp_servers.slightly-parallel]\nold\n[end]\n"""\n'
)
IN_STRING_INSTALLED = (
    OURS + b'\n'
    b'notes = """\n[mcp_servers.slightly-parallel]\nold\n"""\n'
)
QUOTED_MCP_SERVER = (
    b'model = "my-choice"\n'
    b'[mcp_servers."slightly-parallel"]\n'
    b'command = "custom"\n'
)


@pytest.mark.parametrize("dry_run", [False, True])
def test_install_never_edits_inside_the_users_string(client, config_paths, dry_run):
    import tomllib

    config, project = config_paths
    config.write_bytes(IN_STRING)
    response = setup_request(client, project, "install", dry_run)
    assert response.status_code == 200, response.json()
    if dry_run:
        assert config.read_bytes() == IN_STRING
        return
    before, after = tomllib.loads(IN_STRING.decode()), tomllib.loads(config.read_text(encoding="utf-8"))
    assert after["notes"] == before["notes"] and after["model"] == before["model"]
    assert "codex-capture.py" in " ".join(after["notify"])
    assert after["mcp_servers"]["slightly-parallel"]["args"] == ["-m", "backend.mcp"]
    assert list(config.parent.iterdir()) == [config]


@pytest.mark.parametrize(("contents", "left"), [
    pytest.param(IN_STRING_INSTALLED, IN_STRING_INSTALLED.split(b"\n", 1)[1], id="header-in-string"),
    pytest.param(
        OURS + b'\n'
        b'[mcp_servers.slightly-parallel]\ncommand = "old"\n'
        b'[mcp_servers.slightly-parallel.env]\nA = "1"\n',
        b'[mcp_servers.slightly-parallel]\ncommand = "old"\n'
        b'[mcp_servers.slightly-parallel.env]\nA = "1"\n',
        id="sub-table-kept-whole",
    ),
    pytest.param(
        OURS + b'\nnotes = """\na\n\n\n\nb\n"""\n',
        b'notes = """\na\n\n\n\nb\n"""\n',
        id="blank-lines-in-string",
    ),
    pytest.param(
        b'notify = [\n  "python3",\n  "/sp/scripts/hooks/codex-capture.py",\n  "--data-root", "/d",\n]\nmodel = "o4"\n',
        b'model = "o4"\n',
        id="multiline-notify-array",
    ),
    pytest.param(
        b'notes = """\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n"""\n',
        b'notes = """\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n"""\n',
        id="notify-only-inside-string-unchanged",
    ),
])
def test_remove_takes_only_what_it_can_place(client, config_paths, contents, left):
    config, project = config_paths
    config.write_bytes(contents)
    response = setup_request(client, project, "remove")
    assert response.status_code == 200, response.json()
    assert config.read_bytes() == left


@pytest.mark.parametrize("contents", [
    b'x = nan\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n',
    b'[[skills]]\nname = "a"\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n',
    b'[other]\nnotify = ["custom-notifier"]\n',
])
def test_install_accepts_nan_arrays_of_tables_and_nested_foreign_notify(client, config_paths, contents):
    import tomllib

    config, project = config_paths
    config.write_bytes(contents)
    response = setup_request(client, project, "install")
    assert response.status_code == 200, response.json()
    before = tomllib.loads(contents.decode(), parse_float=str)
    after = tomllib.loads(config.read_text(encoding="utf-8"), parse_float=str)
    assert "codex-capture.py" in " ".join(after["notify"])
    if "x" in before:
        assert after["x"] == "nan"
    if "skills" in before:
        assert after["skills"] == [{"name": "a"}]
    if "other" in before:
        assert after["other"] == {"notify": ["custom-notifier"]}


def test_rewire_places_mcp_outside_user_string_and_keeps_quoted_table(client, config_paths):
    import tomllib

    config, project = config_paths
    config.write_bytes(IN_STRING)
    response = setup_request(client, project, "rewire")
    assert response.status_code == 200, response.json()
    row = next(r for r in response.json()["results"] if r["file"] == str(config))
    assert row["action"] == "updated"
    before, after = tomllib.loads(IN_STRING.decode()), tomllib.loads(config.read_text(encoding="utf-8"))
    assert after["notes"] == before["notes"] and after["model"] == before["model"]
    assert after["mcp_servers"]["slightly-parallel"]["args"] == ["-m", "backend.mcp"]

    config.write_bytes(QUOTED_MCP_SERVER)
    response = setup_request(client, project, "rewire")
    assert response.status_code == 200, response.json()
    row = next(r for r in response.json()["results"] if r["file"] == str(config))
    assert row["action"] == "kept"
    assert config.read_bytes() == QUOTED_MCP_SERVER


@pytest.mark.parametrize("contents", [
    pytest.param(b's = """a\n\n\n\nb"""\n[tui]\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n', id="lift-past-blank-lines-in-string"),
    pytest.param(b's = """\n[x]\n"""\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n', id="header-like-line-before-our-notify"),
    pytest.param(b's = """\n[mcp_servers.slightly-parallel]\nx\n"""\n', id="fresh-install-past-a-string"),
    pytest.param(b's = """\nnotify = ["other-tool"]\n"""\n', id="foreign-notify-inside-multiline-basic-string"),
    pytest.param(b"s = '''\n[x]\n" + OURS + b"\n'''\n", id="header-and-notify-inside-literal-string"),
    pytest.param(b's = """hello ""world"""""\n[tui]\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n', id="five-trailing-quotes-in-multiline-string"),
    pytest.param(b's = """\nnotify = ["other"]\n"""\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n', id="fake-notify-in-string-before-real-notify"),
])
def test_install_finds_the_top_level_past_the_users_strings(client, config_paths, contents):
    import tomllib

    config, project = config_paths
    config.write_bytes(contents)
    response = setup_request(client, project, "install")
    assert response.status_code == 200, response.json()
    before, after = tomllib.loads(contents.decode()), tomllib.loads(config.read_text(encoding="utf-8"))
    assert after["s"] == before["s"]
    assert "codex-capture.py" in " ".join(after["notify"])
    assert "notify" not in after.get("tui", {})


def test_codex_status_ignores_notify_inside_multiline_strings(client, config_paths):
    config, project = config_paths
    for contents in (
        b's = """\nnotify = ["other-tool"]\n"""\n',
        b's = """\nnotify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n"""\n',
    ):
        config.write_bytes(contents)
        status = client.get("/api/setup/info").json()["codex"]
        assert status["state"] == "absent"
        rewire = setup_request(client, project, "rewire", dry_run=True)
        assert rewire.status_code == 200
        row = next(r for r in rewire.json()["results"] if r["file"] == str(config))
        assert "notice" not in row


def test_setups_words_under_a_quoted_key_are_not_setups_line(client, config_paths):
    """Setup writes a bare key. The same words under "notify" are someone's:
    shown as foreign, refused on install with what to do, left by remove —
    one answer from all three (it was «installed» with a 422 from both)."""
    config, project = config_paths
    theirs = b'"' + OURS.replace(b" =", b'" =', 1) + b'\nmodel = "o4"\n'
    config.write_bytes(theirs)
    assert client.get("/api/setup/info").json()["codex"]["state"] == "foreign"
    refused = setup_request(client, project, "install")
    assert refused.status_code == 409, refused.json()
    assert str(config) in refused.json()["detail"] and "in quotes" in refused.json()["detail"]
    removed = setup_request(client, project, "remove")
    assert (removed.status_code, removed.json()["file_action"]) == (200, "unchanged")
    assert config.read_bytes() == theirs


@pytest.mark.parametrize("contents,key", [
    pytest.param(b'other.notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n', "other", id="dotted-key"),
    pytest.param(b'profile = { notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"] }\n', "profile", id="inline-table"),
])
def test_dotted_and_inline_user_notify_keys_are_ignored_and_preserved(client, config_paths, contents, key):
    import tomllib

    config, project = config_paths
    config.write_bytes(contents)
    before = tomllib.loads(contents.decode())

    assert client.get("/api/setup/info").json()["codex"]["state"] == "absent"
    rewire = setup_request(client, project, "rewire", dry_run=True)
    assert rewire.status_code == 200
    row = next(r for r in rewire.json()["results"] if r["file"] == str(config))
    assert "notice" not in row

    installed = setup_request(client, project, "install")
    assert installed.status_code == 200, installed.json()
    assert installed.json()["status"]["state"] == "installed"
    after_install = tomllib.loads(config.read_text(encoding="utf-8"))
    assert after_install[key] == before[key]

    removed = setup_request(client, project, "remove")
    assert removed.status_code == 200, removed.json()
    assert removed.json()["status"]["state"] == "absent"
    after_remove = tomllib.loads(config.read_text(encoding="utf-8"))
    assert after_remove[key] == before[key]
    assert "notify" not in after_remove


def test_codex_edit_stays_ours_checks_nan_and_protects_foreign_and_nested_notify():
    from backend.integration_text import codex_edit_stays_ours

    old = 'x = nan\nnotes = """\n[x]\nnotify = ["other"]\n"""\n'
    same = 'notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n\n' + old
    mutated = same.replace('notify = ["other"]', 'notify = ["changed"]')
    assert codex_edit_stays_ours(old, same, data_root=HERE) is True
    assert codex_edit_stays_ours(old, mutated, data_root=HERE) is False

    # Foreign top-level notify must never be dropped or replaced.
    assert codex_edit_stays_ours('notify = ["foreign-tool"]\n', "", data_root=HERE) is False
    assert codex_edit_stays_ours('notify = ["foreign-tool"]\n', 'notify = ["other-foreign"]\n', data_root=HERE) is False
    assert codex_edit_stays_ours('notify = ["foreign-tool"]\n', 'notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n', data_root=HERE) is False

    # User dotted/inline notify keys are not Setup's even if they mention codex-capture.py.
    assert codex_edit_stays_ours('other.notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n', "", data_root=HERE) is False
    assert codex_edit_stays_ours('profile = { notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"] }\n', "profile = {}\n", data_root=HERE) is False

    # Own top-level notify can be removed, and foreign notify + our MCP block is allowed.
    assert codex_edit_stays_ours('notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]\n', "", data_root=HERE) is True
    mcp = '[mcp_servers.slightly-parallel]\ncommand = "x"\n'
    assert codex_edit_stays_ours('notify = ["foreign-tool"]\n', 'notify = ["foreign-tool"]\n' + mcp, mcp, data_root=HERE) is True


# ---------------------------------------------------------------------------
# A notify Setup did not write is never changed or removed
# ---------------------------------------------------------------------------
#
# What is Setup's and what is not is decided HERE, by how each value was
# built, never by asking the product: a check that borrows the product's own
# test for "ours" cannot see that test being wrong (the 120-config fuzzer of
# 14 Dec did, and its foreign values were all far from the line).

SCRIPT = "/sp/scripts/hooks/codex-capture.py"
#: Every form a Setup has written for this server's data folder, from a
#: checkout that has since moved: POSIX, Windows without the backend's
#: interpreter, Windows with it. Then the same value in another notation.
SETUP_WROTE = {
    "posix": 'notify = ["python3", "/old/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "windows-python": (
        r'notify = ["python", "C:\\Users\\n\\sp\\scripts\\hooks\\codex-capture.py", '
        r'"--data-root", "C:\\Users\\n\\data"]'
    ),
    "windows-venv": (
        r'notify = ["C:\\sp\\backend\\.venv\\Scripts\\python.exe", '
        r'"C:\\sp\\scripts\\hooks\\codex-capture.py", "--data-root", "D:\\data"]'
    ),
    "literal-strings": "notify = ['python3', '/old/sp/scripts/hooks/codex-capture.py', '--data-root', '/d']",
    "multi-line": 'notify = [\n  "python3",\n  "/old/sp/scripts/hooks/codex-capture.py",\n  "--data-root",\n  "/d",\n]',
}
SETUP_WROTE["windows-share"] = (
    r'notify = ["python", "\\\\host\\share\\sp\\scripts\\hooks\\codex-capture.py", "--data-root", "/d"]'
)
#: The data folder of the server that wrote each (HERE when not named).
FOLDER_OF = {"windows-python": "C:\\Users\\n\\data", "windows-venv": "D:\\data"}
#: Values next to Setup's own, each one change away from it or naming its script.
NOT_SETUPS = {
    "critic-example": 'notify = ["python3", "/opt/my-codex-capture.py"]',
    "name-in-an-argument": 'notify = ["notifier", "--skip", "codex-capture.py"]',
    "path-in-an-argument": f'notify = ["notifier", "--then", "{SCRIPT}", "--data-root", "/d"]',
    "script-name-prefixed": 'notify = ["python3", "/sp/scripts/hooks/my-codex-capture.py", "--data-root", "/d"]',
    "script-elsewhere": 'notify = ["python3", "/opt/codex-capture.py", "--data-root", "/d"]',
    "script-relative": 'notify = ["python3", "scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "script-with-a-slash-after": f'notify = ["python3", "{SCRIPT}/", "--data-root", "/d"]',
    "script-through-a-dot": 'notify = ["python3", "/sp/scripts/hooks/./codex-capture.py", "--data-root", "/d"]',
    "script-doubled-slash": 'notify = ["python3", "/sp/scripts//hooks/codex-capture.py", "--data-root", "/d"]',
    "script-windows-forward": 'notify = ["python", "C:/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "posix-script-windows-python": 'notify = ["python", "/opt/scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "script-through-two-dots": 'notify = ["python3", "/opt/custom/../scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "interpreter-of-another-checkout": (
        r'notify = ["C:\\A\\backend\\.venv\\Scripts\\python.exe", '
        r'"C:\\B\\scripts\\hooks\\codex-capture.py", "--data-root", "/d"]'
    ),
    "interpreter-through-two-dots": (
        r'notify = ["C:\\sp\\x\\..\\backend\\.venv\\Scripts\\python.exe", '
        r'"C:\\sp\\scripts\\hooks\\codex-capture.py", "--data-root", "/d"]'
    ),
    "windows-script-posix-python": r'notify = ["python3", "C:\\sp\\scripts\\hooks\\codex-capture.py", "--data-root", "/d"]',
    "posix-script-windows-interpreter": (
        r'notify = ["C:\\sp\\backend\\.venv\\Scripts\\python.exe", "/sp/scripts/hooks/codex-capture.py", '
        '"--data-root", "/d"]'
    ),
    "two-slashes-windows-python": 'notify = ["python", "//host/share/scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "two-slashes-posix-python": 'notify = ["python3", "//host/share/scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "two-slashes-short": 'notify = ["python3", "//scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "share-with-forward-slashes": 'notify = ["python", "//host/share/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "escaped-key": 'notify = ["theirs"]'.replace("notify", '"not\\u0069fy"', 1),
    "script-alone": f'notify = ["python3", "{SCRIPT}"]',
    "old-test-shorthand": 'notify = ["python3", "codex-capture.py"]',
    "one-more-argument": f'notify = ["python3", "{SCRIPT}", "--data-root", "/d", "--also"]',
    "no-folder": f'notify = ["python3", "{SCRIPT}", "--data-root"]',
    "empty-folder": f'notify = ["python3", "{SCRIPT}", "--data-root", ""]',
    "another-flag": f'notify = ["python3", "{SCRIPT}", "--data_root", "/d"]',
    "another-program": f'notify = ["node", "{SCRIPT}", "--data-root", "/d"]',
    "another-python": f'notify = ["/usr/bin/python3", "{SCRIPT}", "--data-root", "/d"]',
    "wrapped-in-a-shell": f'notify = ["sh", "-c", "python3 {SCRIPT} --data-root /d; mine"]',
    "a-number-inside": f'notify = ["python3", "{SCRIPT}", "--data-root", 7]',
    "one-string": f'notify = "python3 {SCRIPT} --data-root /d"',
    "quoted-key": 'notify = ["python3", "/opt/my-codex-capture.py"]'.replace("notify", '"notify"', 1),
    "literal-key": f"'notify' = ['python3', '{SCRIPT}', '--data-root', '/d', 'x']",
    "multi-line": 'notify = [\n  "python3",  # mine\n  "/opt/my-codex-capture.py",\n]',
    "comment-beside": 'notify = ["python3", "/opt/my-codex-capture.py"]  # keep: my own capture',
    "empty-list": "notify = []",
    "a-table": f'[notify]\ncommand = "{SCRIPT}"',
    "dotted": f'notify.command = "{SCRIPT}"',
}
#: Setup's form, for a data folder that is not this server's: another
#: installation's, or this one's before its data folder was changed.
OTHER_FOLDER = {
    "another-folder": f'notify = ["python3", "{SCRIPT}", "--data-root", "/other"]',
    "slash-after": f'notify = ["python3", "{SCRIPT}", "--data-root", "/d/"]',
    "another-case": f'notify = ["python3", "{SCRIPT}", "--data-root", "/D"]',
    "through-two-dots": f'notify = ["python3", "{SCRIPT}", "--data-root", "/d/../d"]',
    "home-sign": f'notify = ["python3", "{SCRIPT}", "--data-root", "~/d"]',
    "multi-line": f'notify = [\n  "python3",\n  "{SCRIPT}",\n  "--data-root", "/other",  # theirs\n]',
}
NOT_SETUPS.update({f"other-folder-{name}": statement for name, statement in OTHER_FOLDER.items()})
SETTINGS_AFTER = 'model = "o4"\n# my note\n[features]\nkeep_me = true\n'


def top_level(statement: str, crlf: bool = False) -> bytes:
    text = "# mine\n" + statement + "\n" + ("" if statement.startswith("[") else SETTINGS_AFTER)
    return text.replace("\n", "\r\n" if crlf else "\n").encode()


def others_view(raw: bytes) -> dict:
    """The file without what Setup may own in it: the top-level notify and its MCP server."""
    import tomllib

    parsed = tomllib.loads(raw.decode(), parse_float=str)
    parsed.pop("notify", None)
    servers = parsed.get("mcp_servers", {})
    servers.pop("slightly-parallel", None)
    if not servers:
        parsed.pop("mcp_servers", None)
    return parsed


@pytest.mark.parametrize("name", NOT_SETUPS)
def test_a_top_level_notify_setup_did_not_write_stays_byte_for_byte(client, config_paths, name):
    for crlf in (False, True):
        _foreign_top_level_stays(client, config_paths, name, crlf)


def _foreign_top_level_stays(client, config_paths, name, crlf):
    config, project = config_paths
    contents = top_level(NOT_SETUPS[name], crlf)
    config.write_bytes(contents)
    status = client.get("/api/setup/info").json()["codex"]
    other_folder = name.startswith("other-folder-")
    assert (status["state"], status.get("other_data_folder", False)) == ("foreign", other_folder)
    for dry_run in (True, False):
        refused = setup_request(client, project, "install", dry_run)
        assert refused.status_code == 409, refused.json()
        detail = refused.json()["detail"]
        assert str(config) in detail and "by hand" in detail and "codex-capture.py" in detail
        assert ("another data folder" in detail) == other_folder
        # What the other line runs is not repeated: its words may hold a secret.
        said = detail.split("The line: ")[0].replace(str(config), "")
        assert not any(word in said for word in ("/opt/", "/other", "my-codex", "--skip", "mine"))
        assert config.read_bytes() == contents
        removed = setup_request(client, project, "remove", dry_run)
        assert (removed.status_code, removed.json()["file_action"]) == (200, "unchanged"), removed.json()
        assert config.read_bytes() == contents
    assert list(config.parent.iterdir()) == [config]
    # Re-wire adds Setup's MCP server and leaves the statement as typed.
    assert setup_request(client, project, "rewire").status_code == 200
    statement = NOT_SETUPS[name].replace("\n", "\r\n" if crlf else "\n").encode()
    assert statement in config.read_bytes()
    assert others_view(config.read_bytes()) == others_view(contents)
    assert client.get("/api/setup/info").json()["codex"]["state"] == "foreign"


@pytest.mark.parametrize("name", SETUP_WROTE)
def test_a_notify_an_earlier_setup_wrote_is_replaced_and_removed(client, config_paths, name):
    for crlf in (False, True):
        _earlier_setups_is_replaced(client, config_paths, name, crlf)


def _earlier_setups_is_replaced(client, config_paths, name, crlf):
    import tomllib

    config, project = config_paths
    setup._codex_data_root = lambda request: FOLDER_OF.get(name, HERE)   # the fixture puts it back
    contents = top_level(SETUP_WROTE[name], crlf)
    config.write_bytes(contents)
    assert client.get("/api/setup/info").json()["codex"]["state"] == "installed"
    installed = setup_request(client, project, "install")
    assert installed.status_code == 200, installed.json()
    after = config.read_bytes()
    wanted = tomllib.loads(installed.json()["line"])["notify"]
    assert tomllib.loads(after.decode())["notify"] == wanted
    assert others_view(after) == others_view(contents)
    assert b"# mine" in after and b"# my note" in after
    assert (b"\r\n" in after) == crlf and (not crlf or b"\n" not in after.replace(b"\r\n", b""))
    again = setup_request(client, project, "install")
    assert (again.status_code, again.json()["file_action"], config.read_bytes()) == (200, "unchanged", after)
    removed = setup_request(client, project, "remove")
    assert removed.status_code == 200, removed.json()
    left = config.read_bytes()
    assert "notify" not in tomllib.loads(left.decode())
    assert others_view(left) == others_view(contents)
    assert b"# mine" in left and b"# my note" in left
    again = setup_request(client, project, "remove")
    assert (again.status_code, again.json()["file_action"], config.read_bytes()) == (200, "unchanged", left)


NESTED = {
    "profile-table": "[profiles.work]\n{}\n",
    "other-table": "[other]\nkeep = 1\n{}  # theirs\nmore = 2\n",
    "array-of-tables": "[[skills]]\nname = \"a\"\n{}\n",
}


@pytest.mark.parametrize("where", NESTED)
def test_a_notify_under_a_table_setup_did_not_write_stays_through_install_and_remove(client, config_paths, where):
    for name in NOT_SETUPS:
        if NOT_SETUPS[name].startswith("notify ="):
            _foreign_under_a_table_stays(client, config_paths, name, where)


def _foreign_under_a_table_stays(client, config_paths, name, where):
    import tomllib

    config, project = config_paths
    statement = NOT_SETUPS[name]
    contents = ('model = "o4"\n' + NESTED[where].format(statement)).encode()
    config.write_bytes(contents)
    assert client.get("/api/setup/info").json()["codex"]["state"] == "absent"
    installed = setup_request(client, project, "install")
    assert installed.status_code == 200, installed.json()
    after = config.read_bytes()
    assert statement.encode() in after
    assert tomllib.loads(after.decode())["notify"] == tomllib.loads(installed.json()["line"])["notify"]
    assert others_view(after) == others_view(contents)
    removed = setup_request(client, project, "remove")
    assert removed.status_code == 200, removed.json()
    assert statement.encode() in config.read_bytes()
    assert tomllib.loads(config.read_bytes().decode()) == tomllib.loads(contents.decode())


SPACED = (
    "# top\n\n\n\n"
    'model = "o4"\n\n\n\n'
    "{}"
    "list = [\n  1,\n\n\n\n  2,\n]\n\n\n\n"
    '[profiles.work]\nnotify = [\n  "python3",\n\n\n\n  "/opt/my-codex-capture.py",\n]\n\n\n\n'
    "[features]\nkeep_me = true\n"
)


def test_blank_lines_away_from_setups_line_are_not_tidied(client, config_paths):
    """The spacing of the file is the operator's: four blank lines stay four,
    between settings, inside a list and inside a notify Setup did not write."""
    config, project = config_paths
    for mine in (SETUP_WROTE["posix"] + "\n", SETUP_WROTE["posix"] + "\n\n", "\n" + SETUP_WROTE["posix"] + "\n\n"):
        config.write_bytes(SPACED.format(mine).encode())
        installed = setup_request(client, project, "install")
        assert installed.status_code == 200, installed.json()
        line = installed.json()["line"]
        after = config.read_text(encoding="utf-8")
        assert after.split("\n[mcp_servers.slightly-parallel]\n")[0] == SPACED.format(mine.replace(SETUP_WROTE["posix"], line)), mine
        removed = setup_request(client, project, "remove")
        assert removed.status_code == 200, removed.json()
        # The blank line the operator typed above Setup's line stays; the ones under it went with it.
        left = SPACED.format("\n" if mine.startswith("\n") else "")
        assert config.read_text(encoding="utf-8").rstrip("\n") + "\n" == left, mine


@pytest.mark.parametrize("foreign", ["critic-example", "one-more-argument", "one-string", "multi-line"])
def test_setups_own_under_a_table_beside_a_top_level_notify_it_did_not_write(client, config_paths, foreign):
    """Both at once: an earlier Setup's line left under a table, and another program's on top."""
    import tomllib

    config, project = config_paths
    theirs, ours = NOT_SETUPS[foreign], SETUP_WROTE["posix"]
    contents = f'{theirs}\nmodel = "o4"\n[tui]\nkeep = 1\n{ours}\n'.encode()
    config.write_bytes(contents)
    refused = setup_request(client, project, "install")
    assert refused.status_code == 409 and config.read_bytes() == contents
    removed = setup_request(client, project, "remove")
    assert removed.status_code == 200, removed.json()
    assert config.read_bytes() == f'{theirs}\nmodel = "o4"\n[tui]\nkeep = 1\n'.encode()
    assert tomllib.loads(config.read_bytes().decode())["notify"] == tomllib.loads(theirs)["notify"]


@pytest.mark.parametrize("action", ["install", "remove"])
@pytest.mark.parametrize("foreign", ["critic-example", "one-more-argument", "one-string"])
def test_a_notify_typed_while_setup_was_writing_is_not_overwritten(client, config_paths, monkeypatch, action, foreign):
    """Between Setup's read and its replace the operator swaps Setup's notify for their own."""
    config, project = config_paths
    config.write_bytes(top_level(SETUP_WROTE["posix"]))
    edited = top_level(NOT_SETUPS[foreign])
    original_chmod = file_safety.os.chmod

    def edit_while_staging(path, mode):
        original_chmod(path, mode)
        if Path(path).parent == config.parent and Path(path).name != config.name:
            config.write_bytes(edited)

    monkeypatch.setattr(file_safety.os, "chmod", edit_while_staging)
    response = setup_request(client, project, action)
    assert response.status_code == 409, response.json()
    assert config.read_bytes() == edited
    assert list(config.parent.iterdir()) == [config]


def test_a_replace_that_fails_leaves_the_config_as_it_was(client, config_paths, monkeypatch):
    config, project = config_paths
    contents = top_level(SETUP_WROTE["posix"])
    config.write_bytes(contents)

    def refuse(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(file_safety.os, "replace", refuse)
    for action in ("install", "remove"):
        response = setup_request(client, project, action)
        assert response.status_code == 422, response.json()
        assert config.read_bytes() == contents
        assert list(config.parent.iterdir()) == [config]


def test_the_line_setup_writes_is_the_one_it_recognises(client, config_paths, monkeypatch):
    """Each system's line, as that system's Setup builds it, on any system the test runs on."""
    import tomllib
    from pathlib import PureWindowsPath

    from backend.integration_text import _is_our_codex_notify

    root = str(Path("data").resolve())
    here = tomllib.loads(setup._codex_notify_line(root))["notify"]
    assert _is_our_codex_notify(here, root) and not _is_our_codex_notify(here, root + "x")

    class Interpreter(type(PureWindowsPath())):
        found = True

        def exists(self):
            return self.found

    monkeypatch.setattr(setup_commands, "_windows", lambda: True)
    monkeypatch.setattr(setup, "_CODEX_SCRIPT", PureWindowsPath(r"C:\Users\n\sp\scripts\hooks\codex-capture.py"))
    monkeypatch.setattr(setup_commands, "_venv_python", lambda: Interpreter(r"C:\Users\n\sp\backend\.venv\Scripts\python.exe"))
    for found in (True, False):
        monkeypatch.setattr(Interpreter, "found", found)
        line = setup._codex_notify_line(PureWindowsPath(r"D:\sp data"))
        value = tomllib.loads(line)["notify"]
        assert value[0] == (r"C:\Users\n\sp\backend\.venv\Scripts\python.exe" if found else "python")
        assert _is_our_codex_notify(value, r"D:\sp data"), line


BASE = ["python3", SCRIPT, "--data-root", "/d"]
#: One change each; any of them makes the value another program's.
ONE_CHANGE = [
    lambda v, r: v + [r.choice(["--also", "codex-capture.py", ""])],
    lambda v, r: v[: r.randint(0, 3)],
    lambda v, r: [r.choice(["node", "bash", "python3 ", "/usr/bin/python3", "python3.12", "py"])] + v[1:],
    lambda v, r: [v[0], r.choice(["/opt/my-codex-capture.py", "/opt/codex-capture.py", SCRIPT + " ", SCRIPT.upper(),
                                   "/sp/scripts/hooks/x/codex-capture.py", "sp/scripts/hooks/codex-capture.py",
                                   SCRIPT + "/x", "/sp/scripts/codex-capture.py", SCRIPT + "/",
                                   "/sp/scripts/hooks//codex-capture.py", "/sp/scripts/./hooks/codex-capture.py",
                                   "C:" + SCRIPT, "\\\\sp\\scripts/hooks/codex-capture.py"])] + v[2:],
    lambda v, r: v[:2] + [r.choice(["--data_root", "--data-root=/d", "-d", "--DATA-ROOT"])] + v[3:],
    lambda v, r: v[:3] + [r.choice(["", 0, False, "/other", "/d/", "/D", "/d/../d", "~/d", " /d"])],
    lambda v, r: [r.choice(["python", "C:\\sp\\backend\\.venv\\Scripts\\python.exe", "/sp/backend/.venv/bin/python"])] + v[1:],
    lambda v, r: [v[0], r.choice(["/sp/x/../scripts/hooks/codex-capture.py", "/sp/scripts/hooks/../hooks/codex-capture.py",
                                   "//sp/scripts/hooks/codex-capture.py", "//host/share/scripts/hooks/codex-capture.py"])] + v[2:],
    lambda v, r: ["python", r.choice(["//host/share/scripts/hooks/codex-capture.py", "/" + SCRIPT])] + v[2:],
    lambda v, r: [v[1], v[0]] + v[2:],
    lambda v, r: ["env"] + v,
    lambda v, r: " ".join(v),
]


def random_config(seed: int) -> tuple[bytes, bool]:
    import json
    import random

    r = random.Random(seed)
    setups = r.random() < 0.3
    if setups:
        value = ["python3", r.choice([SCRIPT, "/a b/scripts/hooks/codex-capture.py", "/scripts/hooks/codex-capture.py"]), "--data-root", HERE]
    else:
        value = r.choice(ONE_CHANGE)(list(BASE), r)
    before = r.sample([
        'model = "o4"\n', "# a note of mine\n", 'trap = """\n[x]\nnotify = ["' + SCRIPT + '"]\n"""\n',
        "n = nan\n", 'other.notify = ["python3", "' + SCRIPT + '", "--data-root", "/d"]\n',
        "list = [\n  1,  # one\n  2,\n]\n",
    ], r.randint(0, 4))
    after = r.sample([
        "[features]\nkeep_me = true\n", '[hooks]\nnotify = ["their-hook"]\n# under a table\n',
        '[mcp_servers.other]\ncommand = "other"\n', '[mcp_servers.slightly-parallel]\ncommand = "old"\n',
        "[owner]\ntext = \'\'\'\n[mcp_servers.slightly-parallel]\n\'\'\'\n",
    ], r.randint(0, 3))
    text = "".join(before) + "notify = " + json.dumps(value) + r.choice(["\n", "  # beside\n"]) + "".join(after)
    return text.replace("\n", "\r\n" if r.random() < 0.2 else "\n").encode(), setups


@pytest.mark.parametrize("first", range(0, 600, 100))
def test_random_configs_with_a_notify_one_change_from_setups(client, config_paths, first):
    for seed in range(first, first + 100):
        _random_config_keeps_what_is_not_setups(client, config_paths, seed)


def _random_config_keeps_what_is_not_setups(client, config_paths, seed):
    import tomllib

    config, project = config_paths
    contents, setups = random_config(seed)
    tomllib.loads(contents.decode())
    config.write_bytes(contents)
    installed = setup_request(client, project, "install")
    if not setups:
        assert installed.status_code == 409, (contents, installed.json())
        assert config.read_bytes() == contents
        removed = setup_request(client, project, "remove")
        assert (removed.status_code, config.read_bytes()) == (200, contents), contents
        return
    assert installed.status_code == 200, (contents, installed.json())
    after = config.read_bytes()
    assert tomllib.loads(after.decode())["notify"] == tomllib.loads(installed.json()["line"])["notify"]
    assert others_view(after) == others_view(contents), contents
    removed = setup_request(client, project, "remove")
    assert removed.status_code == 200, (contents, removed.json())
    assert "notify" not in tomllib.loads(config.read_bytes().decode())
    assert others_view(config.read_bytes()) == others_view(contents), contents


def test_a_changed_data_folder_makes_the_old_notify_another_folders(client, config_paths, tmp_path, monkeypatch):
    """Setup › data folder changes it without a restart: A, then B, then A
    again. The line cannot tell a changed folder from a second installation."""
    from dataclasses import replace

    config, project = config_paths
    monkeypatch.setattr(setup, "_codex_data_root", THIS_SERVERS_FOLDER)
    settings = client.app.state.settings
    assert setup_request(client, project, "install").status_code == 200
    at_a = config.read_bytes()
    assert client.get("/api/setup/info").json()["codex"]["state"] == "installed"

    monkeypatch.setattr(client.app.state, "settings", replace(settings, data_root=tmp_path / "b"))
    status = client.get("/api/setup/info").json()["codex"]
    assert (status["state"], status.get("other_data_folder")) == ("foreign", True)
    for dry_run in (True, False):
        refused = setup_request(client, project, "install", dry_run)
        assert refused.status_code == 409, refused.json()
        detail = refused.json()["detail"].split("The line: ")[0]
        assert "another data folder" in detail and str(tmp_path / "b") in detail
        assert str(settings.data_root) not in detail
        removed = setup_request(client, project, "remove", dry_run)
        assert (removed.status_code, removed.json()["file_action"]) == (200, "unchanged")
        assert config.read_bytes() == at_a

    monkeypatch.setattr(client.app.state, "settings", settings)
    again = setup_request(client, project, "install")
    assert (again.status_code, again.json()["file_action"], config.read_bytes()) == (200, "unchanged", at_a)
    assert setup_request(client, project, "remove").json()["status"]["state"] == "absent"


#: Another folder's notify on top, typed with its own line ends inside a
#: CRLF file, and this server's own left under a table by an earlier Setup.
THEIRS_ON_TOP = (
    b'notify = [\n  "python3",\n  "/sp/scripts/hooks/codex-capture.py",\n  "--data-root", "/other",\n]\r\n'
    b'model = "o4"\nlist = [\n  1,\r\n  2,\n]\r\n'
    b'[tui]\r\nkeep = 1\n'
)


def test_another_folders_notify_on_top_keeps_every_byte_when_ours_under_a_table_goes(client, config_paths):
    config, project = config_paths
    contents = THEIRS_ON_TOP + OURS + b'\r\nlast = 1\n'
    config.write_bytes(contents)
    refused = setup_request(client, project, "install")
    assert refused.status_code == 409 and config.read_bytes() == contents
    removed = setup_request(client, project, "remove")
    assert removed.status_code == 200, removed.json()
    assert config.read_bytes() == THEIRS_ON_TOP + b'last = 1\n'


def test_an_edit_keeps_each_line_of_the_file_with_its_own_ending(client, config_paths):
    """A file with both line ends: Setup's lines take the file's, no other line changes."""
    config, project = config_paths
    before, after = b'# top\nmodel = "o4"\r\nlist = [\n  1,\r\n  2,\n]\n', b'last = 1\nmore = 2\r\n'
    config.write_bytes(before + SETUP_WROTE["posix"].encode() + b'\n' + after)
    installed = setup_request(client, project, "install")
    assert installed.status_code == 200, installed.json()
    line = installed.json()["line"].encode()
    assert config.read_bytes().startswith(before + line + b'\n' + after + b'\r\n[mcp_servers.slightly-parallel]\r\n')
    removed = setup_request(client, project, "remove")
    assert removed.status_code == 200, removed.json()
    assert config.read_bytes().rstrip(b"\r\n") == (before + after).rstrip(b"\r\n")
    config.write_bytes(before + after)
    assert setup_request(client, project, "install").status_code == 200
    # Setup's lines follow the last line, which keeps its own ending, and take that ending.
    assert config.read_bytes().startswith(before + after + b'\r\n' + line + b'\r\n')


#: A config's top-level lines and a table, each line with the ending it was typed with.
ENDINGS = {
    "lf": (b'first = 1\n', b'second = 2\n', b'[tui]\n', b'keep = 1\n'),
    "crlf": (b'first = 1\r\n', b'second = 2\r\n', b'[tui]\r\n', b'keep = 1\r\n'),
    "crlf-then-lf": (b'first = 1\r\n', b'second = 2\n', b'[tui]\n', b'keep = 1\n'),
    "lf-then-crlf": (b'first = 1\n', b'second = 2\r\n', b'[tui]\r\n', b'keep = 1\n'),
    "alternating": (b'first = 1\n', b'second = 2\r\n', b'[tui]\n', b'keep = 1\r\n'),
    "blank-lines-between": (b'first = 1\r\n', b'second = 2\n', b'\r\n', b'\n', b'[tui]\n', b'keep = 1\n', b'\n'),
}


@pytest.mark.parametrize("ends", ENDINGS)
def test_setups_lines_go_in_without_changing_the_ending_of_the_line_before_them(client, config_paths, ends):
    """Any mix of line ends connects (it was refused), and each of the operator's lines keeps its own."""
    config, project = config_paths
    for lines in (ENDINGS[ends], ENDINGS[ends][:2], ENDINGS[ends][2:]):          # whole, no table, only a table
        for last_line_ends in (True, False):
            contents = b"".join(lines) if last_line_ends else b"".join(lines).rstrip(b"\r\n")
            typed = [line for line in contents.splitlines(keepends=True) if line.strip()]
            for op in ("install", "rewire"):
                config.write_bytes(contents)
                response = setup_request(client, project, op)
                assert response.status_code == 200, (ends, op, contents, response.json())
                after = config.read_bytes()
                at = 0
                for line in typed:   # every line as typed, in order; the last may have gained an ending
                    found = after.find(line, at)
                    assert found >= 0, (ends, op, line, after)
                    at = found + len(line)
                assert after.count(b"first = 1") == contents.count(b"first = 1")
                if op == "install":
                    removed = setup_request(client, project, "remove")
                    assert removed.status_code == 200, (ends, contents, removed.json())
                    left = config.read_bytes()
                    # Every line is back as typed (the last may keep the ending it gained);
                    # a blank line may stand where Setup's line stood.
                    back = [line for line in left.splitlines(keepends=True) if line.strip()]
                    assert back[:-1] == typed[:-1] and back[-1].rstrip(b"\r\n") == typed[-1].rstrip(b"\r\n"), (ends, left)
                    assert last_line_ends is False or back[-1] == typed[-1]


# ---------------------------------------------------------------------------
# Round 3: what stands inside Setup's own MCP table, and the net under every write
# ---------------------------------------------------------------------------

#: Lines inside [mcp_servers.slightly-parallel] that Setup did not write.
IN_OUR_TABLE = {
    "notify-bare": 'notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/other"]',
    "notify-quoted": '"notify" = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/other"]',
    "notify-literal": "'notify' = ['python3', '/sp/scripts/hooks/codex-capture.py', '--data-root', '/other']",
    "notify-escaped": '"not\\u0069fy" = ["mine"]',
    "notify-dotted": 'hooks.notify = ["mine"]',
    "notify-in-env": 'env = { A = "1", notify = "mine" }',
    "notify-bare-ours-by-value": 'notify = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "notify-ours-by-value": '"notify" = ["python3", "/sp/scripts/hooks/codex-capture.py", "--data-root", "/d"]',
    "another-key": "startup_timeout_sec = 30",
    "another-key-quoted": '"startup timeout" = 30',
    "another-key-literal": "'enabled' = true",
    "another-key-multi-line": 'notes = """\nhello\n# closing line inside string"""',
    "another-key-dotted": "http.headers = { X = '1' }",
}


@pytest.mark.parametrize("op", ["install", "remove", "rewire"])
@pytest.mark.parametrize("name", IN_OUR_TABLE)
def test_a_line_setup_did_not_write_in_its_mcp_table_keeps_the_table(client, config_paths, name, op):
    """Setup's table goes or is rewritten only when it holds Setup's keys alone."""

    config, project = config_paths
    table = b'[mcp_servers.slightly-parallel]\ncommand = "old"\n' + IN_OUR_TABLE[name].encode() + b'\n'
    for tail in (b"", b'\n# mine\n[other]\nk = 1\n'):
        contents = OURS + b'\n' + table + tail
        config.write_bytes(contents)
        response = setup_request(client, project, op)
        assert response.status_code == 200, response.json()
        after = config.read_bytes()
        assert table + tail in after, after
        if op == "remove":
            assert after == table + tail
        elif op == "rewire":
            assert after == contents
        else:   # Setup's own notify is brought up to date; the table is not
            assert after == response.json()["line"].encode() + b'\n' + table + tail
        if op != "rewire":
            assert "changed by hand" in response.json()["notice"]
            assert response.json()["status"]["mcp_table_kept"] is True
        else:
            row = next(r for r in response.json()["results"] if r["file"] == str(config))
            assert row["action"] == "kept" and "changed by hand" in row["notice"]
        assert client.get("/api/setup/info").json()["codex"]["mcp_table_kept"] is True


@pytest.mark.parametrize("op", ["install", "remove", "rewire"])
def test_a_multi_line_value_of_setups_own_key_goes_with_the_table_whole(client, config_paths, op):
    """A string that closes on a line opening with # is not cut there: no tail is left behind."""
    import tomllib

    config, project = config_paths
    contents = (
        OURS + b'\n[mcp_servers.slightly-parallel]\n'
        b'command = """\nold\n# closing line inside string"""\n\n'
        b"# keep this comment for other\n[other]\nk = 1\n"
    )
    config.write_bytes(contents)
    response = setup_request(client, project, op)
    assert response.status_code == 200, response.json()
    text = config.read_text(encoding="utf-8")
    assert "# closing line inside string" not in text and "# keep this comment for other" in text
    parsed = tomllib.loads(text)
    assert parsed["other"] == {"k": 1}
    assert ("mcp_servers" in parsed) == (op != "remove") and ("notify" in parsed) == (op != "remove")
    assert "mcp_table_kept" not in client.get("/api/setup/info").json()["codex"]
    assert op == "rewire" or "notice" not in response.json()


def test_codex_tool_approvals_are_explicit_and_additive(client, config_paths, monkeypatch):
    import tomllib

    from backend import mcp_args
    from backend.integration_text import MCP_SERVER

    config, project = config_paths
    path = "/api/setup/integrate"
    body = dict(project_code="atlas", project_dir=str(project), write_codex_hooks=True,
                write_claude_hooks=False, write_mcp=False)

    def integrate(**changes):
        response = client.post(path, json=body | changes)
        assert response.status_code == 200, response.json()
        return next(r for r in response.json()["results"] if r["file"] == str(config))

    def status():
        return client.get("/api/setup/info").json()["codex"]

    def tools():
        return tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"][MCP_SERVER]["tools"]

    for bad in ("false", 1, None):
        assert client.post(path, json=dict(body, write_codex_tool_approvals=bad)).status_code == 422
    assert client.post(path, json=dict(body, write_codex_hooks=False, write_codex_tool_approvals=True)).status_code == 422
    assert not config.exists()
    assert status()["tools_allowed"] is False
    opt_in = dict(write_codex_tool_approvals=True)
    preview = integrate(dry_run=True, **opt_in)
    assert not config.exists()
    assert '[mcp_servers.slightly-parallel.tools.team_status]\napproval_mode = "approve"' in preview["content"]
    assert integrate(**opt_in)["action"] == "created"
    assert tools() == {name: {"approval_mode": "approve"} for name in mcp_args.TOOL_ARGS}
    assert status()["tools_allowed"] is True and "mcp_table_kept" not in status()
    before = config.read_bytes()
    assert integrate(**opt_in)["action"] == "unchanged"
    assert config.read_bytes() == before
    monkeypatch.setitem(mcp_args.TOOL_ARGS, "nova", mcp_args.TOOL_ARGS["team_status"])
    assert status()["tools_allowed"] is False
    integrate()
    integrate(write_codex_tool_approvals=False)
    assert config.read_bytes() == before
    assert integrate(**opt_in)["action"] == "updated"
    assert config.read_bytes().startswith(before) and tools()["nova"] == {"approval_mode": "approve"}
    assert status()["tools_allowed"] is True


def test_codex_approvals_preserve_existing_decisions_and_other_servers(client, config_paths, monkeypatch):
    import tomllib

    config, project = config_paths
    body = dict(project_code="atlas", project_dir=str(project), write_codex_hooks=True, write_claude_hooks=False)

    def integrate(**changes):
        response = client.post("/api/setup/integrate", json=body | changes)
        assert response.status_code == 200, response.json()
        return next(r for r in response.json()["results"] if r["file"] == str(config))

    integrate()
    server = config.read_bytes()
    assert b"approval_mode" not in server
    before = (server + b'[mcp_servers.slightly-parallel.tools.messages]\napproval_mode = "prompt" # Atlas\n'
              b'[mcp_servers.sirius.tools.team_status]\napproval_mode = "prompt"').replace(b"\n", b"\r\n")
    config.write_bytes(before)
    integrate(write_codex_tool_approvals=False)
    assert config.read_bytes() == before
    integrate(write_codex_tool_approvals=True)
    after = config.read_bytes()
    assert after.startswith(before) and b"\n" not in after.replace(b"\r\n", b"")
    tables = tomllib.loads(after.decode())["mcp_servers"]
    assert tables["sirius"]["tools"]["team_status"]["approval_mode"] == "prompt"
    assert tables["slightly-parallel"]["tools"]["messages"]["approval_mode"] == "prompt"
    assert tables["slightly-parallel"]["tools"]["team_status"]["approval_mode"] == "approve"
    assert client.get("/api/setup/info").json()["codex"]["tools_allowed"] is False
    integrate(write_codex_tool_approvals=True)
    assert config.read_bytes() == after
    monkeypatch.setattr(setup, "api_url", lambda _: "http://127.0.0.1:19001")
    assert integrate(write_codex_tool_approvals=True)["action"] == "updated"
    changed = config.read_bytes()
    assert b"127.0.0.1:19001" in changed
    assert changed[changed.index(b"[mcp_servers.slightly-parallel.tools."):] == after[after.index(b"[mcp_servers.slightly-parallel.tools."):]
    # A split env table cannot safely be replaced by an inline one.
    head, _, env = server.partition(b"env = { ")
    split = head + b"[mcp_servers.slightly-parallel.env]\n" + env.rstrip().removesuffix(b" }").replace(b", ", b"\n") + b"\n"
    assert tomllib.loads(split.decode()) == tomllib.loads(server.decode())
    config.write_bytes(split)
    row = integrate(write_codex_tool_approvals=True)
    assert row["action"] == "kept" and row["notice"] and config.read_bytes() == split
    for tail in (b"", b"enabled = true\n"):
        foreign = b'[mcp_servers.slightly-parallel]\ncommand = "Sirius"\n' + tail
        config.write_bytes(foreign)
        row = integrate(write_codex_tool_approvals=True)
        assert row["action"] == "kept" and row["notice"] and config.read_bytes() == foreign
    config.write_bytes(DAMAGED)
    assert client.get("/api/setup/info").json()["codex"]["tools_allowed"] is None


def test_the_net_refuses_every_edit_that_is_not_setups():
    """The last check before a write, asked directly: a mistake above it must end as a refusal."""
    from backend.integration_text import codex_edit_refusal

    ours = OURS.decode() + "\n"
    block = '[mcp_servers.slightly-parallel]\ncommand = "new"\nargs = ["-m", "backend.mcp"]\nenv = { A = "1" }\n'
    old_block = '[mcp_servers.slightly-parallel]\ncommand = "old"\n'
    rest = '# mine\nmodel = "o4"\n\n[other]\nk = 1  # kept\n'

    def refusal(old, new, with_block=""):
        return codex_edit_refusal(old, new, with_block, data_root=HERE)

    # What Setup does: its notify in and out, its table in, replaced and out.
    assert refusal(rest, ours + rest) == "" and refusal(ours + rest, rest) == ""
    assert refusal(rest, rest + "\n" + block, block) == "" and refusal(rest + old_block, rest + block, block) == ""
    assert refusal(ours + rest + old_block, rest) == ""
    assert refusal(rest.rstrip("\n"), rest + "\n" + block, block) == ""     # the last line gains its ending
    # What it must never do.
    for name, statement in NOT_SETUPS.items():
        theirs = statement + "\n" + ("" if statement.startswith("[") else rest)
        assert refusal(theirs, rest) or statement.startswith("["), name            # their notify taken out
        if not statement.startswith("[") and "notify" in statement.split("=")[0] and "." not in statement.split("=")[0]:
            assert refusal(theirs, ours + rest), name                                # … or replaced by ours
    assert refusal(rest, 'notify = ["mine"]\n' + rest)                               # a notify that is not ours written
    assert refusal(ours + rest, ours + rest.replace("k = 1", "k = 2"))               # another value
    assert refusal(ours + rest, ours + rest.replace("# mine\n", ""))                 # a comment
    assert refusal(ours + rest, ours + rest.replace("  # kept", ""))                 # a comment beside a value
    assert refusal(ours + rest, ours + rest.replace('"o4"\n', '"o4"\r\n'))           # a line's ending
    assert refusal(ours + rest, ours + rest.replace("[other]", '["other"]'))         # the way a header is written
    assert refusal(ours + rest, "[other]\nk = 1  # kept\n" + ours + '# mine\nmodel = "o4"\n')   # the order
    for name, line in IN_OUR_TABLE.items():
        if name == "notify-in-env":
            continue   # Setup writes env: its own table then replaces it — and the table check above keeps it
        held = old_block + line + "\n"
        assert refusal(rest + held, rest), name                                      # the table taken out with their key
        assert refusal(rest + held, rest + block, block), name                       # … or replaced over it
    assert refusal(rest + old_block, rest + old_block.replace('"old"', '"other"'), block)   # not the block Setup writes
    assert refusal(rest, rest + old_block + 'extra = 1\n', block)


def random_table_config(seed: int) -> tuple[bytes, bool]:
    """Setup's notify and MCP table with, most of the time, one line at the edge of what is Setup's."""
    import random

    r = random.Random(seed)
    nl = "\r\n" if r.random() < 0.25 else "\n"
    inside = r.choice(list(IN_OUR_TABLE.values())) if r.random() < 0.7 else ""
    keys = ['command = "old"', 'args = ["a"]', 'env = { A = "1" }', '"command" = "quoted, and Setup\'s"']
    lines = r.sample(keys[:3], r.randint(1, 3)) if r.random() < 0.8 else [keys[3]]
    if inside.startswith("env") and any(line.startswith("env") for line in lines):
        lines = [line for line in lines if not line.startswith("env")]
    if inside:
        lines.insert(r.randint(0, len(lines)), inside)
    before = r.sample(['model = "o4"', "# mine", 'trap = """' + nl + "[mcp_servers.slightly-parallel]" + nl + '"""'], r.randint(0, 3))
    after = r.sample(["[other]" + nl + "k = 1", "# under the table", '[mcp_servers.theirs]' + nl + 'command = "x"'], r.randint(0, 3))
    text = nl.join(before + [OURS.decode(), "[mcp_servers.slightly-parallel]"] + lines + after) + nl
    return text.encode(), bool(inside)


@pytest.mark.parametrize("first", range(0, 300, 100))
def test_random_configs_with_a_line_at_the_edge_of_setups_table(client, config_paths, first):
    import tomllib

    config, project = config_paths
    for seed in range(first, first + 100):
        contents, theirs = random_table_config(seed)
        before = tomllib.loads(contents.decode())
        table = before["mcp_servers"]["slightly-parallel"]
        for op in ("install", "rewire", "remove"):
            config.write_bytes(contents)
            response = setup_request(client, project, op)
            assert response.status_code == 200, (seed, op, contents, response.json())
            after = tomllib.loads(config.read_text(encoding="utf-8"))
            if theirs:   # the table is not Setup's alone: as it was, byte for byte
                assert after["mcp_servers"]["slightly-parallel"] == table, (seed, op, contents)
                start = contents.index(b"[mcp_servers.slightly-parallel]", contents.index(OURS))
                kept = contents[start:]
                assert kept in config.read_bytes(), (seed, op, contents)
            else:
                assert ("slightly-parallel" in after.get("mcp_servers", {})) == (op != "remove"), (seed, op, contents)
            for key in ("model", "trap", "other"):
                assert after.get(key) == before.get(key), (seed, op, key)
            assert after.get("mcp_servers", {}).get("theirs") == before["mcp_servers"].get("theirs"), (seed, op)
            assert (b"# mine" in contents) == (b"# mine" in config.read_bytes())


# ---------------------------------------------------------------------------
# One answer from the status, the removal and the install
# ---------------------------------------------------------------------------

#: Our MCP server's table as TOML may write its header, with a notify under it.
OUR_TABLE_HEADERS = {
    "bare": "[mcp_servers.slightly-parallel]",
    "quoted-name": '[mcp_servers."slightly-parallel"]',
    "literal-name": "[mcp_servers.'slightly-parallel']",
    "quoted-both": '["mcp_servers"."slightly-parallel"]',
    "spaced": "[ mcp_servers . slightly-parallel ]",
    "sub-table": "[mcp_servers.slightly-parallel.env]",
    "sub-table-quoted": '[mcp_servers."slightly-parallel".env]',
    "array-of-tables": "[[mcp_servers.slightly-parallel.more]]",
}


def one_answer(client, config, project, contents: bytes) -> str:
    """The status of this config; and that the removal and the install agree with it."""
    config.write_bytes(contents)
    state = client.get("/api/setup/info").json()["codex"]["state"]
    removed = setup_request(client, project, "remove", dry_run=True)
    installed = setup_request(client, project, "install", dry_run=True)
    assert config.read_bytes() == contents
    said = (contents, state, removed.status_code, installed.status_code, removed.json(), installed.json())
    # Shown as installed exactly when remove takes a notify out.
    assert removed.status_code == 200, said
    assert (state == "installed") == (removed.json()["file_action"] == "updated"), said
    # A notify that is not Setup's on top: install refuses; otherwise it goes through.
    assert installed.status_code == (409 if state == "foreign" else 200), said
    if state == "installed":
        # And for real: remove leaves no notify of ours, a second remove finds nothing, install adds none beside.
        again = setup_request(client, project, "install")
        assert again.status_code == 200 and client.get("/api/setup/info").json()["codex"]["state"] == "installed", said
        after_install = config.read_bytes()
        assert setup_request(client, project, "install").json()["file_action"] == "unchanged"
        assert config.read_bytes() == after_install
        assert setup_request(client, project, "remove").json()["file_action"] == "updated"
        assert client.get("/api/setup/info").json()["codex"]["state"] != "installed", said
        assert setup_request(client, project, "remove").json()["file_action"] == "unchanged"
    return state


@pytest.mark.parametrize("header", OUR_TABLE_HEADERS)
def test_a_notify_under_our_table_however_its_header_is_written_is_that_tables_key(client, config_paths, header):
    """With Setup's own words as its value too: never «installed», never lifted, never a 422."""
    import tomllib

    config, project = config_paths
    for value in (OURS.decode(), IN_OUR_TABLE["notify-bare"], 'notify = "mine"'):
        table = (OUR_TABLE_HEADERS[header] + '\nA = "1"\n' + value + "\n").encode()
        for contents in (table, b'model = "o4"\n' + table + b'[other]\nk = 1\n'):
            assert one_answer(client, config, project, contents) == "absent"
            installed = setup_request(client, project, "install")
            assert installed.status_code == 200, (contents, installed.json())
            assert table in config.read_bytes()
            assert tomllib.loads(config.read_text(encoding="utf-8"))["notify"][3] == HERE
            removed = setup_request(client, project, "remove")
            assert removed.status_code == 200 and table in config.read_bytes(), (contents, removed.json())
            assert "notify" not in tomllib.loads(config.read_text(encoding="utf-8"))


def test_the_status_the_removal_and_the_install_give_one_answer(client, config_paths):
    config, project = config_paths
    seen = set()
    for name, statement in SETUP_WROTE.items():
        if name in FOLDER_OF:
            continue
        seen.add(one_answer(client, config, project, top_level(statement)))
        seen.add(one_answer(client, config, project, ('model = "o4"\n[tui]\nkeep = 1\n' + statement + "\n").encode()))
    assert seen == {"installed"}
    for statement in NOT_SETUPS.values():
        assert one_answer(client, config, project, top_level(statement)) == "foreign"
        if statement.startswith("notify ="):
            nested = ('model = "o4"\n[tui]\nkeep = 1\n' + statement + "\n").encode()
            assert one_answer(client, config, project, nested) == "absent"
    # Setup's words under a key Setup does not write: someone's line, on top and under a table.
    for key in ('"notify"', "'notify'", '"not\\u0069fy"'):
        theirs = OURS.decode().replace("notify", key, 1)
        assert one_answer(client, config, project, top_level(theirs)) == "foreign"
    for line in IN_OUR_TABLE.values():
        table = ('[mcp_servers.slightly-parallel]\ncommand = "old"\n' + line + "\n").encode()
        assert one_answer(client, config, project, OURS + b"\n" + table) == "installed"
        assert one_answer(client, config, project, table) == "absent"
    for seed in range(200):
        contents, setups = random_config(seed)
        assert one_answer(client, config, project, contents) == ("installed" if setups else "foreign")
