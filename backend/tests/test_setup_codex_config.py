"""Setup leaves an unreadable Codex config in the operator's hands."""
from pathlib import Path

import pytest

from backend import file_safety
from backend.routers import setup

OWNED = (
    b'notify = ["python3", "codex-capture.py"]\r\n'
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
    b'notify = ["python3", "codex-capture.py"]\n'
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
        b'notify = ["python3", "codex-capture.py"]\n'
        b'[mcp_servers.slightly-parallel]\ncommand = "old"\n'
        b'[mcp_servers.slightly-parallel.env]\nA = "1"\n',
        b'[mcp_servers.slightly-parallel]\ncommand = "old"\n'
        b'[mcp_servers.slightly-parallel.env]\nA = "1"\n',
        id="sub-table-kept-whole",
    ),
    pytest.param(
        b'notify = ["python3", "codex-capture.py"]\nnotes = """\na\n\n\n\nb\n"""\n',
        b'notes = """\na\n\n\n\nb\n"""\n',
        id="blank-lines-in-string",
    ),
    pytest.param(
        b'notify = [\n  "python3",\n  "codex-capture.py",\n]\nmodel = "o4"\n',
        b'model = "o4"\n',
        id="multiline-notify-array",
    ),
    pytest.param(
        b'notes = """\nnotify = ["python3", "codex-capture.py"]\n"""\n',
        b'notes = """\nnotify = ["python3", "codex-capture.py"]\n"""\n',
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
    b'x = nan\nnotify = ["python3", "codex-capture.py"]\n',
    b'[[skills]]\nname = "a"\nnotify = ["python3", "codex-capture.py"]\n',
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
    pytest.param(b's = """a\n\n\n\nb"""\n[tui]\nnotify = ["python3", "codex-capture.py"]\n', id="lift-past-blank-lines-in-string"),
    pytest.param(b's = """\n[x]\n"""\nnotify = ["python3", "codex-capture.py"]\n', id="header-like-line-before-our-notify"),
    pytest.param(b's = """\n[mcp_servers.slightly-parallel]\nx\n"""\n', id="fresh-install-past-a-string"),
    pytest.param(b's = """\nnotify = ["other-tool"]\n"""\n', id="foreign-notify-inside-multiline-basic-string"),
    pytest.param(b"s = '''\n[x]\nnotify = [\"python3\", \"codex-capture.py\"]\n'''\n", id="header-and-notify-inside-literal-string"),
    pytest.param(b's = """hello ""world"""""\n[tui]\nnotify = ["python3", "codex-capture.py"]\n', id="five-trailing-quotes-in-multiline-string"),
    pytest.param(b's = """\nnotify = ["other"]\n"""\nnotify = ["python3", "codex-capture.py"]\n', id="fake-notify-in-string-before-real-notify"),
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
        b's = """\nnotify = ["python3", "codex-capture.py"]\n"""\n',
    ):
        config.write_bytes(contents)
        status = client.get("/api/setup/info").json()["codex"]
        assert status["state"] == "absent"
        rewire = setup_request(client, project, "rewire", dry_run=True)
        assert rewire.status_code == 200
        row = next(r for r in rewire.json()["results"] if r["file"] == str(config))
        assert "notice" not in row


def test_install_and_remove_return_422_for_uneditable_quoted_our_notify(client, config_paths):
    config, project = config_paths
    # Quoted top-level "notify" owned by SP cannot be replaced, duplicated, or stripped in-place.
    unplaceable = b'"notify" = ["python3", "codex-capture.py"]\nmodel = "o4"\n'
    config.write_bytes(unplaceable)
    assert client.get("/api/setup/info").json()["codex"]["state"] == "installed"
    for op in ("install", "remove"):
        response = setup_request(client, project, op)
        assert response.status_code == 422, (op, response.json())
        assert str(config) in response.json()["detail"]
        assert config.read_bytes() == unplaceable


@pytest.mark.parametrize("op", ["remove", "install", "rewire"])
def test_mcp_table_with_hash_closing_multiline_string_never_leaves_orphan_tail(client, config_paths, op):
    import tomllib

    config, project = config_paths
    contents = (
        b'notify = ["python3", "codex-capture.py"]\n'
        b"[mcp_servers.slightly-parallel]\n"
        b'command = "old"\n'
        b'notes = """\nhello\n# closing line inside string"""\n\n'
        b"# keep this comment for other\n"
        b"[other]\n"
        b"k = 1\n"
    )
    config.write_bytes(contents)
    response = setup_request(client, project, op)
    assert response.status_code == 200, response.json()
    text = config.read_text(encoding="utf-8")
    assert "# closing line inside string" not in text
    assert "# keep this comment for other" in text
    parsed = tomllib.loads(text)
    assert parsed["other"] == {"k": 1}
    if op == "remove":
        assert "notify" not in parsed
        assert "mcp_servers" not in parsed
    else:
        assert "slightly-parallel" in parsed["mcp_servers"]


@pytest.mark.parametrize("contents,key", [
    pytest.param(b'other.notify = ["python3", "codex-capture.py"]\n', "other", id="dotted-key"),
    pytest.param(b'profile = { notify = ["python3", "codex-capture.py"] }\n', "profile", id="inline-table"),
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
    same = 'notify = ["python3", "codex-capture.py"]\n\n' + old
    mutated = same.replace('notify = ["other"]', 'notify = ["changed"]')
    assert codex_edit_stays_ours(old, same) is True
    assert codex_edit_stays_ours(old, mutated) is False

    # Foreign top-level notify must never be dropped or replaced.
    assert codex_edit_stays_ours('notify = ["foreign-tool"]\n', "") is False
    assert codex_edit_stays_ours('notify = ["foreign-tool"]\n', 'notify = ["other-foreign"]\n') is False
    assert codex_edit_stays_ours('notify = ["foreign-tool"]\n', 'notify = ["python3", "codex-capture.py"]\n') is False

    # User dotted/inline notify keys are not Setup's even if they mention codex-capture.py.
    assert codex_edit_stays_ours('other.notify = ["python3", "codex-capture.py"]\n', "") is False
    assert codex_edit_stays_ours('profile = { notify = ["python3", "codex-capture.py"] }\n', "profile = {}\n") is False

    # Own top-level notify can be removed, and foreign notify + our MCP block is allowed.
    assert codex_edit_stays_ours('notify = ["python3", "codex-capture.py"]\n', "") is True
    mcp = '[mcp_servers.slightly-parallel]\ncommand = "x"\n'
    assert codex_edit_stays_ours('notify = ["foreign-tool"]\n', 'notify = ["foreign-tool"]\n' + mcp, mcp) is True
