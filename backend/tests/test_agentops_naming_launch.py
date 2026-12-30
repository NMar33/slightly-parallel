"""A launch takes the names its preview showed."""
from pathlib import Path

import pytest

import backend
from backend.agentops import contract as c, spawn
from tests.test_agentops_spawn import git, setup, worktree  # noqa: F401


@pytest.fixture
def named(setup):  # noqa: F811
    """Nobody types a name. The project has a template for both."""
    e = setup
    worktree(e)
    e.spec["workspace"] = {"type": "worktree"}

    def templates(**fields):
        with spawn.Store.open(e.root, "operator", e.view, write=True) as store:
            store.edit(store.all(c.ProjectSettings)[0], "configured", **fields)

    e.templates = templates
    templates(branch_template="batch/{team}/{task}", path_template="ao-{agent}")
    return e


def test_the_launch_creates_what_the_preview_showed(named):
    e = named
    seen = e.run(preview=True)
    assert seen["names"] == {"branch": {"name": "batch/atlas/vega"}, "path": {"name": "ao-vega"}}
    assert seen["ref"] == "refs/heads/batch/atlas/vega" and seen["parameters"]["workspace"]["path"] == "ao-vega"
    e.spec["expected"] = seen["expected"]
    assert e.run()["stage"] == "ready"
    assert git(e.trees / "ao-vega", "branch", "--show-current") == "batch/atlas/vega"


@pytest.mark.parametrize("change", ["template", "work"])
def test_another_name_than_the_shown_one_is_refused(named, change):
    e = named
    e.spec["expected"] = e.run(preview=True)["expected"]
    if change == "template":
        e.templates(path_template="other-{agent}")
    else:
        with spawn.Store.open(e.root, "operator", e.view, write=True) as store:
            store.edit(store.all(c.Work)[0], "goal", goal="Sol")
    refused = e.run()
    assert refused["stage"] == "failed" and refused["error"] == "version_conflict" and refused["fields"] == ["names"]
    assert not list(e.trees.iterdir()) and git(e.repo, "branch", "--format=%(refname:short)") == "trunk"


def test_a_typed_name_wins_and_gets_a_notice(named):
    e = named
    e.spec["workspace"].update(branch="mine", path="Sol")
    seen = e.run(preview=True)
    assert {k: v["notice_code"] for k, v in seen["names"].items()} == dict.fromkeys(("branch", "path"), "name_outside_template")
    assert "names" not in seen["expected"] and "error" not in seen and "failure" not in seen
    e.spec["expected"] = seen["expected"]
    assert e.run()["stage"] == "ready" and git(e.trees / "Sol", "branch", "--show-current") == "mine"


def test_without_a_value_the_field_stays_empty(named):
    e = named
    del e.spec["work"]
    e.spec["workspace"]["path"] = "ao-Vega"
    seen = e.run(preview=True)
    assert seen["names"]["branch"]["notice_code"] == "template_value_missing" and seen["failure"] == "invalid_workspace"
    assert e.run()["stage"] == "failed" and not list(e.trees.iterdir())


def test_a_project_without_templates_uses_default_worktree_names(named):
    e = named
    e.templates(branch_template=None, path_template=None)
    seen = e.run(preview=True)
    assert seen["names"] == {"branch": {"name": "batch/atlas/vega"}, "path": {"name": "atlas-vega"}}
    assert seen["expected"]["names"] == {"branch": "batch/atlas/vega", "path": "atlas-vega"}
    assert "error" not in seen and "failure" not in seen
    e.spec["expected"] = seen["expected"]
    assert e.run()["stage"] == "ready"
    assert git(e.trees / "atlas-vega", "branch", "--show-current") == "batch/atlas/vega"
    # Typed names without project templates get no false name_outside_template warnings.
    e.spec.pop("expected", None)
    e.spec["workspace"].update(branch="custom/sol", path="custom-sol")
    typed_preview = e.run(request_id="L-typed", preview=True)
    assert "names" not in typed_preview and "error" not in typed_preview and "failure" not in typed_preview


def test_a_retry_keeps_the_name_of_the_first_attempt(named):
    e = named
    e.cli.fail = "open"
    failed = e.run()
    assert failed["stage"] == "failed" and (e.trees / "ao-vega").is_dir()
    e.templates(branch_template="later/{agent}", path_template="later-{agent}")
    e.cli.fail = ""
    again = e.run(request_id="Sol", retry=failed["id"], expected_version=failed["version"])
    assert again["stage"] == "ready" and [p.name for p in e.trees.iterdir()] == ["ao-vega"]


def test_a_new_folder_needs_no_branch(named):
    e = named
    e.spec["workspace"] = {"type": "directory"}
    seen = e.run(preview=True)
    assert seen["names"] == {"path": {"name": "ao-vega"}}
    e.spec["expected"] = seen["expected"]
    assert e.run()["stage"] == "ready" and (e.trees / "ao-vega").is_dir()


def test_a_folder_that_cannot_be_looked_at_is_not_called_a_repository(named, monkeypatch):
    e = named
    e.spec["workspace"] = {"type": "directory"}

    def denied(*_, **__):
        raise PermissionError

    monkeypatch.setattr(spawn.spawn_directory, "destination", denied)
    assert e.run(preview=True)["reason_code"] == "directory_changed_unavailable"


def test_a_refused_row_says_nothing_of_another_projects_work(named):
    e = named
    e.templates(path_template="{task}")
    with spawn.Store.open(e.root, "operator", e.view, write=True) as store:
        e.spec["work"] = store.add(c.Work, "work", project="site", goal="Sirius").id
    seen = e.run(preview=True)
    assert seen["error"] == "forbidden" and "names" not in seen
    assert "sirius" not in str(seen).lower()
    failed = e.run()
    assert failed["stage"] == "failed" and "sirius" not in str(failed).lower()
    assert not [item for item in e.records(c.Item) if "sirius" in str(item.parameters).lower()]


def test_the_previews_project_is_compared_and_never_read():
    """An agent sends it back, and no rule about identity looks at that name. So no code may take a project
    from it: the server writes it in one place, and the launch compares all of ``expected`` without naming it."""
    program = Path(backend.__file__).parent
    named = {path.relative_to(program).as_posix(): text.count("previewed_project")
             for path in program.rglob("*.py") if "previewed_project" in (text := path.read_text(encoding="utf-8"))}
    assert named == {"agentops/spawn_model.py": 1}
