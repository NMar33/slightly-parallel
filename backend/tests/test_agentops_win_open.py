"""Log handles pass to the CRT exactly once, with the existing Windows flags."""
import ctypes
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend import logbook


@pytest.mark.parametrize("append", [True, False])
def test_log_handle_ownership(monkeypatch, tmp_path, append):
    kernel = SimpleNamespace(CreateFileW=Mock(return_value=42), CloseHandle=Mock())
    convert = Mock(return_value=7)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=convert))
    path = tmp_path / "Atlas"
    assert logbook._windows_open(path, append=append) == 7
    expected = (0x00100084, 7, 4) if append else (0x80000000, 0, 3)
    access, share, disposition = expected
    kernel.CreateFileW.assert_called_once_with(str(path), access, share, None, disposition, 0x80, None)
    flags = (os.O_APPEND if append else os.O_RDONLY) | getattr(os, "O_BINARY", 0)
    convert.assert_called_once_with(42, flags)
    kernel.CloseHandle.assert_not_called()
    convert.side_effect = OSError("Sol")
    with pytest.raises(OSError):
        logbook._windows_open(path, append=append)
    kernel.CloseHandle.assert_called_once_with(42)
