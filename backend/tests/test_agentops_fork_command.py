"""The two existing copy-chat actions must keep their shell commands byte for byte."""
import pytest

from backend import termlib
from backend.routers import termwin


@pytest.mark.parametrize("family,prefix,quoted,suffix", [
    ("bash", "cd 'Vega Sol' && ", "$'Nova'", ""),
    ("powershell", "Set-Location -LiteralPath 'Vega Sol'; if ($?) { ", "'Nova'", " }"),
    ("cmd", 'cd /d "Vega Sol" && ', '"Nova"', ""),
])
@pytest.mark.parametrize("tool,run", [
    ("claude-code", "claude -r Atlas --fork-session"),
    ("codex", "codex --no-daemon fork Atlas"),
])
def test_copy_commands(monkeypatch, family, prefix, quoted, suffix, tool, run):
    monkeypatch.setattr(termlib, "codex_in_terminal", lambda: "codex --no-daemon")
    assert termwin.branch_command(tool, "Atlas", "Vega Sol", family) == prefix + run + suffix
    assert termwin.branch_command(tool, "Atlas", "", family) == run
    assert termlib.fork_command(tool, "Atlas", "Vega Sol", "Nova", family) == prefix + run + " " + quoted + suffix
    assert not termlib.fork_command(tool, "Atlas", "Vega Sol", " ", family)
    assert not termlib.fork_command(tool, "Atlas", "", "Nova", family)
