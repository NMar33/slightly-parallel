"""Templates for the names of a launch's branch and folder."""
import subprocess
import unicodedata
from types import SimpleNamespace

import pytest

from backend import slugs
from backend.agentops import naming, workspace
from tests.test_agentops_commands import page, post  # noqa: F401
from tests.test_agentops_org import world  # noqa: F401

VALUES = {"agent": "Vega 2", "team": "Команда Роста", "task": "Fix: login/logout, once.lock"}


def templates(branch=None, path=None):
    return SimpleNamespace(branch_template=branch, path_template=path)


def test_a_template_gives_one_name_git_accepts(tmp_path):
    settings = templates("batch/{team}/{task}", "ao-{agent}")
    branch = naming.suggest(settings, "branch", VALUES)
    assert branch == {"name": "batch/команда-роста/fix-login-logout-once-lock"}
    assert naming.suggest(settings, "path", VALUES) == {"name": "ao-vega-2"}
    subprocess.run(["git", "check-ref-format", "refs/heads/" + branch["name"]], check=True)
    assert not naming.outside(settings, "branch", branch["name"])
    # macOS hands out decomposed letters: the same team must not get a second branch.
    apart = {**VALUES, "team": unicodedata.normalize("NFD", "Йога Ёлка")}
    assert naming.suggest(settings, "branch", apart) == naming.suggest(settings, "branch", {**VALUES, "team": "Йога Ёлка"})


@pytest.mark.parametrize("hostile", ["../../x", "-rf", "a..b", "x@{1}", "~^:?*[\\", "a\nb", "refs/heads/main", ".hidden.", "é" * 90])
def test_no_value_leaves_its_place_in_the_name(hostile):
    name = naming.suggest(templates("batch/{team}/{task}"), "branch", {**VALUES, "task": hostile}).get("name")
    if name:
        assert name.startswith("batch/команда-роста/") and name.count("/") == 2 and len(name) <= 60
        subprocess.run(["git", "check-ref-format", "refs/heads/" + name], check=True)


def test_nothing_is_suggested_without_a_template_or_a_value():
    assert naming.suggest(None, "branch", VALUES) == naming.suggest(templates(), "branch", VALUES) == {}
    missing = naming.suggest(templates("batch/{team}/{task}"), "branch", {**VALUES, "task": "?!"})
    assert missing["notice_code"] == "template_value_missing" and missing["notice_args"] == {"values": "{task}"}
    assert "name" not in missing


def test_another_name_gets_a_notice():
    settings = templates("batch/{team}/{task}")
    assert not naming.outside(settings, "branch", "batch/growth/anything")
    assert not naming.outside(settings, "branch", "") and not naming.outside(templates(), "branch", "mine")
    for name in ("mine", "batch/growth", "batch/growth/a/b", "xbatch/growth/a"):
        assert naming.outside(settings, "branch", name)["notice_code"] == "name_outside_template"


def test_settings_keep_only_a_template_that_works(page, world):  # noqa: F811
    saved = post(page, "ops_config", "names", settings={"branch_template": "batch/{team}/{task}", "path_template": "{agent}"})
    assert saved.is_success, saved.text
    for n, bad in enumerate(({"branch_template": "batch/{who}"}, {"branch_template": "fixed"}, {"branch_template": "{team"},
                             {"branch_template": "a..{team}"}, {"branch_template": "-{team}"}, {"branch_template": "/{team}"},
                             {"path_template": "{team}/{agent}"}, {"path_template": "a/{team}/b/"}, {"path_template": "{team}/a"},
                             {"path_template": "../{agent}"}, {"path_template": "/{agent}"}, {"branch_template": 1})):
        refused = post(page, "ops_config", f"bad{n}", settings=bad, expected_version=1)
        assert refused.status_code == 422, bad
    deep = post(page, "ops_config", "deep", settings={"path_template": "{team}/{agent}"}, expected_version=1)
    assert deep.json()["reason_code"] == "template_folders_above"
    rows = post(page, "ops_read", "read").json()["objects"]
    settings = next(row for row in rows if row["type"] == "ProjectSettings")
    assert (settings["branch_template"], settings["path_template"]) == ("batch/{team}/{task}", "{agent}")
    # A folder that stays the same can be made beforehand.
    assert post(page, "ops_config", "fixed", settings={"path_template": "agents/{agent}/"}, expected_version=1).is_success
    assert post(page, "ops_config", "clear", settings={"branch_template": None}, expected_version=2).is_success


def test_the_codes_of_boards_stay():
    """They are kept in files: another rule would lose the board."""
    for name, code in (("Growth Plan", "growth-plan"), ("  A & B  ", "a-b"), ("Команда", ""), ("Team Рост", "team"),
                       ("x" * 50, "x" * 40), ("e\u0301t", "e-t"), ("under_score", "under_score")):
        assert slugs.slugify(name) == code


@pytest.mark.parametrize("name", ["a", "a/b", "ё/й", "a.lock", "a/.b", "a..b", "a b", "a~1", "@", "a@{1}", "a/", "/a", "a//b", "a\\b", "x.",
                                  "-a", "HEAD", "", "refs/heads/a", "a\x7f", "\ud800"])
def test_a_branch_name_is_judged_as_git_judges_it(name):
    ours = name.startswith(("-", "refs/heads/")) or name in ("", "HEAD", "\ud800")
    git = not ours and subprocess.run(["git", "check-ref-format", "refs/heads/" + name]).returncode == 0
    assert workspace.valid_branch(name) == git
