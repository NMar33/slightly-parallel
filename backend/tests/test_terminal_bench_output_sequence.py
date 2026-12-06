"""The output benchmark must detect missing records despite terminal formatting."""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

import pytest


@pytest.fixture
def probe(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "desktop" / "e2e" / "bench" / "output_probe.py"
    spec = importlib.util.spec_from_file_location("output_probe_for_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("damage", [None, "missing", "duplicate", "reordered"])
def test_output_reader_detects_record_loss_with_expanded_line_endings(probe, damage):
    ids = list(range(100))
    if damage == "missing":
        ids.pop(50)
    elif damage == "duplicate":
        ids[50] = ids[49]
    elif damage == "reordered":
        ids[50], ids[51] = ids[51], ids[50]

    text = b"".join(f"[SP:{i:08d}] data\n".encode() for i in ids)
    terminal = text.replace(b"\n", b"\r\n").replace(b":", b":\x1b[32m")
    output = b"before" + probe.FIRST + b"\r\n" + terminal + probe.LAST + b"after"
    chunks = iter(output[i:i + 7] for i in range(0, len(output), 7))
    result = probe.drain(lambda: next(chunks, b""), time.perf_counter())

    # The previous raw-byte rule approved even the shorter sequence.
    assert result["stream_bytes"] >= 100 * len(b"[SP:00000000] data\n")
    assert result["record_count"] == len(ids)
    assert result["records_in_order"] is (damage is None)
