"""Keep Git subprocesses in script tests independent of machine settings."""
import os

import pytest


@pytest.fixture(autouse=True)
def isolate_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
