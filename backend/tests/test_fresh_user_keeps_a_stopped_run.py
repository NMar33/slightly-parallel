"""A fresh-user run stopped by an exception (a server gone after a data
folder switch) keeps its report, the server's exit code and its logs in the
artifact folder before the throwaway folder is removed (run.keep_what_failed)."""

import json
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parents[2] / "scripts" / "fresh_user"


def _runner(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(HERE))
    import run
    monkeypatch.setattr(run, "OUT", tmp_path / "out")
    return run


def test_a_stopped_run_keeps_the_server_log_its_exit_code_and_the_report(monkeypatch, tmp_path) -> None:
    run = _runner(monkeypatch, tmp_path)
    from common import Report, Space

    space = Space(tmp_path / "space", 8010)
    space.root.mkdir()
    lines = [f"line {i}" for i in range(100)] + ["Fatal Python error: the server died here"]
    (space.root / "server.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (space.root / "playwright-setup-setup.log").write_text("4 passed\n", encoding="utf-8")
    report = Report()
    report.add("install", "the server is healthy", True)
    try:
        raise ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host")
    except ConnectionResetError as error:
        run.keep_what_failed(space, report, 0.0, None, SimpleNamespace(poll=lambda: 3221225477), error)

    out = tmp_path / "out"
    assert (out / "logs" / "server.log").read_text(encoding="utf-8").endswith("the server died here\n")
    assert (out / "logs" / "playwright-setup-setup.log").is_file()
    saved = json.loads((out / "report.json").read_text(encoding="utf-8"))
    stopped = [c for c in saved["checks"] if c["stage"] == "aborted"]
    assert len(stopped) == 1 and not stopped[0]["ok"]
    detail = stopped[0]["detail"]
    assert "server process exit code: 3221225477" in detail
    assert "ConnectionResetError" in detail and "the server died here" in detail
    assert "line 39" not in detail and "line 41" in detail  # the last 60 lines only
    assert saved["notes"]["aborted"] is True


def test_it_never_raises_and_says_when_there_is_no_server(monkeypatch, tmp_path) -> None:
    run = _runner(monkeypatch, tmp_path)
    from common import Report, Space

    space = Space(tmp_path / "missing", 8010)  # no folder at all
    report = Report()
    run.keep_what_failed(space, report, 0.0, None, None, RuntimeError("boom"))
    saved = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    assert "no server process" in saved["checks"][-1]["detail"]


def test_a_green_run_does_not_call_it(monkeypatch, tmp_path) -> None:
    """finish() alone writes a green run's report: keep_what_failed runs only
    from the exception path of main()'s finally."""
    source = (HERE / "run.py").read_text(encoding="utf-8")
    assert source.count("keep_what_failed(") == 2  # its definition and the one call
    call = source.index("            keep_what_failed(space, report, started, shots, proc, sys.exc_info()[1])")
    assert "if aborted:" in source[call - 300:call]
