"""The Batch workflow's plan: the tests named, each with its runner, on the systems named."""

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import batch_plan as bp  # noqa: E402

FILES = (
    "backend/tests/test_alpha.py",
    "scripts/tests/test_beta.py",
    "frontend/src/lib/gamma.test.ts",
    "frontend/src/pages/Delta.test.tsx",
    "frontend/tests/e2e/easy.spec.ts",
    "desktop/e2e/tab-split.spec.ts",
    "desktop/lib.test.js",
)


@pytest.fixture
def root(tmp_path):
    for name in FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")
    return tmp_path


def rows(matrix):
    return [(row["kind"], row["os"], row["args"].splitlines()) for row in matrix["include"]]


def test_each_runner_gets_its_tests_from_its_own_folder_on_each_system(root):
    tests = [
        "desktop/lib.test.js",
        "backend/tests/test_alpha.py::test_one[a b]",
        "./frontend/src/lib/gamma.test.ts",
        "scripts/tests/test_beta.py",
        "desktop/e2e/tab-split.spec.ts:56",
        "frontend/tests/e2e/easy.spec.ts",
        "frontend/src/pages/Delta.test.tsx",
        "backend/tests/test_alpha.py::test_one[a b]",
    ]
    assert rows(bp.plan(tests, ["macos", "ubuntu", "mac"], root)) == [
        ("pytest", "macos-latest", ["tests/test_alpha.py::test_one[a b]", "../scripts/tests/test_beta.py"]),
        ("pytest", "ubuntu-latest", ["tests/test_alpha.py::test_one[a b]", "../scripts/tests/test_beta.py"]),
        ("vitest", "macos-latest", ["src/lib/gamma.test.ts", "src/pages/Delta.test.tsx"]),
        ("vitest", "ubuntu-latest", ["src/lib/gamma.test.ts", "src/pages/Delta.test.tsx"]),
        ("playwright", "macos-latest", ["tests/e2e/easy.spec.ts"]),
        ("playwright", "ubuntu-latest", ["tests/e2e/easy.spec.ts"]),
        ("electron", "macos-latest", ["e2e/tab-split.spec.ts:56"]),
        ("electron", "ubuntu-latest", ["e2e/tab-split.spec.ts:56"]),
        ("node", "macos-latest", ["lib.test.js"]),
        ("node", "ubuntu-latest", ["lib.test.js"]),
    ]


def test_inputs_are_a_json_list_or_words():
    assert bp.items('["tests/a.py::t[x y]", " b "]') == ["tests/a.py::t[x y]", "b"]
    assert bp.items(" a\n b\tc ") == ["a", "b", "c"]
    assert bp.items("ubuntu,windows macos", commas=True) == ["ubuntu", "windows", "macos"]
    assert bp.items("") == []
    for bad in ("[1]", '[{"a": 1}]', "[unclosed"):
        with pytest.raises(bp.PlanError):
            bp.items(bad)


@pytest.mark.parametrize("value", [
    "", " ", "[]", "[broken", "[1]", '[""]',
    '["backend/tests/test_alpha.py", ""]',
    '["backend/tests/test_alpha.py::a\\nb"]',
    '["backend/tests/test_alpha.py::a\\u2028--rootdir=/"]',
    "backend/tests/test_alpha.py\nbackend/tests/test_alpha.py",
    "--rootdir=/", "backend/tests/../tests/test_alpha.py",
    r"backend\tests\test_alpha.py", "backend/tests/test_alpha.py::",
    "scripts/tests/test_beta.py", "frontend/src/lib/gamma.test.ts",
    "backend/tests/test_alpha.py backend/tests/test_missing.py",
])
def test_quick_pytest_rejects_the_entire_selection_when_any_entry_is_invalid(root, value):
    with pytest.raises(bp.PlanError):
        bp.quick_pytest_args(value, root)


def test_quick_pytest_keeps_the_full_event_input(root, monkeypatch, capsys):
    first = "backend/tests/test_alpha.py::t[a b]"
    last = "backend/tests/test_alpha.py::last"
    selection = [first] * 1200 + [last]
    event = root / "event.json"
    event.write_text(json.dumps({"inputs": {"macos_tests": json.dumps(selection)}}), encoding="utf-8")
    assert event.stat().st_size > 32767
    monkeypatch.setattr(bp, "__file__", str(root / "scripts/ci/batch_plan.py"))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    bp.main(["--pytest-only", "macos_tests"])
    assert capsys.readouterr().out.splitlines() == [test.removeprefix("backend/") for test in selection]
    assert bp.quick_pytest_args(f"{last} backend/tests/test_alpha.py", root) == [
        "tests/test_alpha.py::last", "tests/test_alpha.py",
    ]


def test_quick_uses_call_inputs_only_when_the_dispatch_list_is_absent(root, monkeypatch, capsys):
    event = root / "event.json"
    monkeypatch.setattr(bp, "__file__", str(root / "scripts/ci/batch_plan.py"))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("QUICK_TESTS", "backend/tests/test_alpha.py::fallback")
    event.write_text("{}", encoding="utf-8")
    bp.main(["--pytest-only", "macos_tests"])
    assert capsys.readouterr().out == "tests/test_alpha.py::fallback\n"

    event.write_text('{"inputs":{"macos_tests":""}}', encoding="utf-8")
    with pytest.raises(SystemExit, match="no tests given"):
        bp.main(["--pytest-only", "macos_tests"])
    event.write_text('{"inputs":{"macos_tests":false}}', encoding="utf-8")
    with pytest.raises(SystemExit, match="expected a dispatch input string"):
        bp.main(["--pytest-only", "macos_tests"])


@pytest.mark.parametrize(("item", "reason"), [
    ("--rootdir=/", "an option"),
    ("/etc/passwd", "inside the repository"),
    ("backend/tests/../../x.py", "inside the repository"),
    ("backend\\tests\\test_alpha.py", "inside the repository"),
    ("backend/backend/server.py", "not a test"),
    ("backend/tests/test_missing.py", "no such file"),
    ("frontend/src/lib/gamma.test.ts::case", "file"),
    ("backend/tests/test_alpha.py:12", "pytest takes the file only"),
    ("desktop/lib.test.js:3", "file only"),
    ("backend/tests/test_alpha.py\x00", "control character"),
])
def test_what_is_not_a_test_here_is_refused_by_name(root, item, reason):
    with pytest.raises(bp.PlanError, match=re.escape(reason)):
        bp.plan([item], ["ubuntu"], root)


@pytest.mark.parametrize(("systems", "reason"), [([], "no systems"), (["solaris"], "not a system")])
def test_systems_are_the_three_runners(root, systems, reason):
    with pytest.raises(bp.PlanError, match=reason):
        bp.plan(["backend/tests/test_alpha.py"], systems, root)
    with pytest.raises(bp.PlanError, match="no tests"):
        bp.plan([], ["ubuntu"], root)


def test_the_plan_job_writes_the_matrix_and_a_summary(root, tmp_path, monkeypatch, capsys):
    output, summary = tmp_path / "output", tmp_path / "summary"
    monkeypatch.setattr(bp, "__file__", str(root / "scripts" / "ci" / "batch_plan.py"))
    monkeypatch.setenv("BATCH_TESTS", '["backend/tests/test_alpha.py::t[a b]", "desktop/lib.test.js"]')
    monkeypatch.setenv("BATCH_SYSTEMS", "windows,ubuntu")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    bp.main()
    key, _, value = output.read_text(encoding="utf-8").strip().partition("=")
    assert key == "matrix"
    assert rows(json.loads(value)) == [
        ("pytest", "windows-latest", ["tests/test_alpha.py::t[a b]"]),
        ("pytest", "ubuntu-latest", ["tests/test_alpha.py::t[a b]"]),
        ("node", "windows-latest", ["lib.test.js"]),
        ("node", "ubuntu-latest", ["lib.test.js"]),
    ]
    assert "| pytest | windows-latest | `tests/test_alpha.py::t[a b]` |" in summary.read_text(encoding="utf-8")
    assert "node on ubuntu-latest: lib.test.js" in capsys.readouterr().out
    monkeypatch.setenv("BATCH_TESTS", "backend/tests/test_missing.py")
    with pytest.raises(SystemExit, match="Batch plan: backend/tests/test_missing.py: no such file"):
        bp.main()


def test_the_workflow_runs_every_planned_runner_and_probes_each_system():
    import yaml

    workflow = yaml.load((ROOT / ".github/workflows/batch.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    # Called by Weekly: GitHub refuses a dispatch of a workflow main lacks.
    assert set(workflow["on"]) == {"workflow_call"}
    inputs = workflow["on"]["workflow_call"]["inputs"]
    assert inputs["tests"]["default"] == "" and inputs["systems"]["default"] == "ubuntu windows macos"
    weekly = yaml.load((ROOT / ".github/workflows/weekly.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    given = weekly["on"]["workflow_dispatch"]["inputs"]
    assert given["batch_tests"]["default"] == "" and given["batch_systems"]["default"] == "ubuntu windows macos"
    caller = weekly["jobs"]["batch"]
    assert caller["uses"] == "./.github/workflows/batch.yml"
    assert caller["with"] == {"tests": "${{ inputs.batch_tests }}", "systems": "${{ inputs.batch_systems }}",
                              "expect_failure": "${{ inputs.expect_failure == true }}"}
    assert caller["if"] == "${{ inputs.batch_tests || inputs.expect_failure }}"
    for job_id, job in weekly["jobs"].items():
        # The called jobs and the coverage map run only when asked themselves.
        if job_id not in {"batch", "series", "coverage", "quick"}:
            assert "!inputs.batch_tests" in job["if"], job_id
    plan, run = workflow["jobs"]["plan"], workflow["jobs"]["run"]
    step = next(step for step in plan["steps"] if step.get("id") == "plan")
    # Inputs reach the plan through its environment, never into the script's text.
    assert step["run"] == "python3 scripts/ci/batch_plan.py"
    assert step["env"] == {"BATCH_TESTS": "${{ inputs.tests }}", "BATCH_SYSTEMS": "${{ inputs.systems }}"}
    assert plan["outputs"]["matrix"] == "${{ steps.plan.outputs.matrix }}"
    tests = next(step for step in run["steps"] if step.get("name") == "The chosen tests")
    assert "${{" not in tests["run"]
    branches = re.findall(r"^ {2}(\w+)\)$", tests["run"], re.M)
    assert branches == ["pytest", "vitest", "playwright", "node", "electron"]
    assert set(branches) == set(bp.KINDS)
    probe = re.search(r"inputs\.expect_failure && '([^']+)'", run["strategy"]["matrix"])
    assert probe and sorted(row["os"] for row in json.loads(probe[1])["include"]) == sorted(set(bp.SYSTEMS.values()))
