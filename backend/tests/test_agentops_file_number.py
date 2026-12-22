"""Keep the same identity across descriptor and path lookups."""
import os

from backend.file_safety import file_number


def test_file_number():
    first = os.stat_result((0, 3, 1, 0, 0, 0, 0, 0, 0, 0))
    second = os.stat_result((0, 3, 2, 0, 0, 0, 0, 0, 0, 0))
    assert file_number(first) == (0 if os.name == "nt" else 1, 3)
    assert (file_number(first) == file_number(second)) == (os.name == "nt")
