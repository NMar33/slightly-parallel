import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))


def test_four_pairs_noise_and_intentional_regression():
    from profile_compare import judge

    assert judge([1, 1, 1, 1])["verdict"] == "not proven"
    assert judge([0.8, 1.42, 1, 1.6])["verdict"] == "not proven"
    assert judge([1.4] * 4)["verdict"] == "regression"
    assert judge([1.4] * 3)["verdict"] == "not proven"


def test_miniature_never_claims_live_fidelity():
    from profile_compare import fidelity

    report = fidelity([{"side": "base", "sample": {"miniature": True, "windows": {}}}])
    assert report["status"] == "not proven"
    assert report["windows"] == {}


def test_controls_require_quiet_before_and_after():
    from profile_compare import control_assessment

    aa = {"metrics": {"control.p95_ms": {"change_pct": 0, "max_min_ratio": 1}}}
    noisy = {"metrics": {"control.p95_ms": {"change_pct": 0, "max_min_ratio": 1.5}}}
    injected = {"metrics": {"control.p95_ms": {"verdict": "regression"}}}
    assert control_assessment({"aa": aa, "injected": injected, "aa_after": aa})["verdict"] == "control passed"
    assert control_assessment({"aa": aa, "injected": injected, "aa_after": noisy})["verdict"] == "not proven"


def test_empty_full_runs_do_not_claim_live_fidelity():
    from profile_compare import fidelity

    report = fidelity([])
    metric = report["windows"]["cold"]["first"]["tabs"]["since_ready_ms"]
    assert metric["target"] == 19837
    assert metric["base"]["median"] is None
    assert metric["base"]["gap_pct"] is None
    assert report["windows"]["cold"]["terminal"]["exact_gap_available"] is False


def test_miniature_reports_latency_gap_without_operation_targets():
    from profile_compare import fidelity

    sample = {"miniature": True, "windows": {"cold": {
        "latency_ms": {"tabs": {"p95": 30}},
        "counts": {"tabs": {"completed": 1}},
        "first": {"tabs": {"since_ready_ms": 51, "latency_ms": 48}},
        "first_valid_completion": {"tabs": {"since_ready_ms": 45, "latency_ms": 30}},
    }}}
    report = fidelity([{"side": "base", "sample": sample}])
    cold = report["windows"]["cold"]
    assert report["status"] == "not proven"
    assert "http" not in cold
    assert cold["latency"]["tabs"]["p95_ms"]["base"]["gap"] == 30 - 15237.47
    assert cold["latency"]["tabs"]["valid_responses"]["base"]["median"] == 1
    assert cold["first"]["tabs"]["since_ready_ms"]["tolerance_pct"] is None
    assert cold["first"]["tabs"]["since_ready_ms"]["base"]["median"] == 45


def _paired_runs():
    from profile_compare import LIVE_FIRST, LIVE_METRICS, LIVE_STARTUP, WINDOWS

    rows = []
    for pair in range(1, 5):
        for side, value in (("base", 100), ("candidate", 140)):
            def timing(value=value):
                return {"p50": value, "p95": value}

            sample = {
                "miniature": False, "seed": {"differences": {}}, "git": {}, "terminals": {},
                "server_peak_rss_mib": value, "resources": {"tree_rss_peak_bytes": value * 2**20},
                "startup": {"app_ready_from_launch_ms": value}, "readback": {"turns": 12499},
                "windows": {name: {"missing": [], "violations": [], "duration_s": window.duration,
                                   "counts": {"tabs": {"planned": 2, "completed": 2, "missed": 0}},
                                   "http_latency_ms": {**timing(), "n": 2},
                                   "first": {key: {"since_ready_ms": value, "latency_ms": value} for key in LIVE_FIRST},
                                   "latency_ms": {route: timing() for route in LIVE_METRICS if route != "http"}}
                            for name, window in WINDOWS.items()},
                "telemetry": {"segments": 1, "invalid_records": 0, "readiness": dict.fromkeys(LIVE_STARTUP, value),
                              "windows": {name: {"publication_latency_ms": {**timing(), "n": 1, "complete": True}}
                                          for name in WINDOWS}},
            }
            rows.append({"pair": pair, "side": side, "sample": sample})
    return rows


def test_assess_reports_missed_arrival_fraction_even_for_incomplete_pair():
    from profile_compare import assess

    runs = _paired_runs()
    assert assess(runs)["verdict"] == "regression"
    candidate = runs[1]["sample"]
    candidate["windows"]["cold"]["counts"]["tabs"].update(completed=1, missed=1)
    report = assess(runs)
    assert report["verdict"] == "not proven"
    assert report["missed_http"]["cold"]["pairs"][0]["difference_pp"] == 50
    assert report["missed_http"]["cold"]["pairs"][1]["difference_pp"] == 0


def test_publication_duration_requires_complete_same_boundary_observations():
    from profile_compare import assess

    runs = _paired_runs()
    runs[0]["sample"]["telemetry"]["windows"]["cold"]["publication_latency_ms"]["complete"] = False
    report = assess(runs)
    assert report["verdict"] == "not proven"
    assert report["metrics"]["cold.publication.p95_ms"]["verdict"] == "not proven"


def _git(directory, *arguments):
    import subprocess

    return subprocess.check_output(["git", "-C", str(directory), *arguments], text=True).strip()


def _repo(path):
    path.mkdir()
    _git(path, "init", "-q")
    source = path / "backend" / "backend" / "server.py"
    source.parent.mkdir(parents=True)
    source.write_text("# initial\n")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "initial")
    return path


def _cli(monkeypatch, base, candidate, report, worker):
    import json

    import profile_compare

    monkeypatch.setattr(profile_compare, "measurement_environment", dict)
    monkeypatch.setattr(profile_compare, "run_sample", worker)
    monkeypatch.setattr(profile_compare.signal, "signal", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["profile_compare.py", str(base), str(candidate), "--miniature", "--output", str(report)])
    result = profile_compare.main()
    return result, json.loads(report.read_text())


def test_cli_labels_samples_with_full_checkout_shas(tmp_path, monkeypatch):
    base, candidate = (_repo(tmp_path / name) for name in ("base", "candidate"))
    code, report = _cli(monkeypatch, base, candidate, tmp_path / "report.json",
                        lambda *args, **kwargs: {"windows": {"cold": {"missing": ["deliberate stop"], "violations": []}}})
    assert code == 0
    assert report["base_sha"] == _git(base, "rev-parse", "HEAD")
    assert report["candidate_sha"] == _git(candidate, "rev-parse", "HEAD")
    assert len(report["experiments"]["miniature"]["runs"]) == 1


def test_cli_refuses_dirty_and_untracked_trees_before_worker(tmp_path, monkeypatch):
    base, candidate = (_repo(tmp_path / name) for name in ("base", "candidate"))
    source = base / "backend" / "backend" / "server.py"
    source.write_text("# edited\n")

    def worker(*args, **kwargs):
        raise AssertionError("dirty checkout reached allocation")

    code, report = _cli(monkeypatch, base, candidate, tmp_path / "dirty.json", worker)
    assert code == 2 and report["verdict"] == "not proven"
    assert "dirty" in report["error"]
    _git(base, "restore", "--", "backend/backend/server.py")
    (candidate / "new_source.py").write_text("# untracked\n")
    code, report = _cli(monkeypatch, base, candidate, tmp_path / "untracked.json", worker)
    assert code == 2 and report["verdict"] == "not proven"
    assert "dirty" in report["error"]


def test_cli_discards_worker_result_after_clean_revision_changes(tmp_path, monkeypatch):
    base, candidate = (_repo(tmp_path / name) for name in ("base", "candidate"))
    initial_sha = _git(base, "rev-parse", "HEAD")

    def worker(*args, **kwargs):
        _git(base, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "--allow-empty", "-qm", "new revision")
        return {"windows": {"cold": {"missing": [], "violations": []}}}

    code, report = _cli(monkeypatch, base, candidate, tmp_path / "report.json", worker)
    assert code == 2 and report["verdict"] == "not proven"
    assert report["base_sha"] == initial_sha
    assert "revision changed" in report["error"]
    assert report["experiments"]["miniature"]["runs"] == []
