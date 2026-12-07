"""The store series (scripts/perf/series.py) gives each named fault once before any comes again."""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "perf"))

from series import fault_order  # noqa: E402


def test_every_named_fault_comes_once_before_any_repeats() -> None:
    names = [f"f{i}" for i in range(6)]
    order = fault_order(names, random.Random(61))
    first, second = [next(order) for _ in names], [next(order) for _ in names]
    assert sorted(first) == sorted(names) and sorted(second) == sorted(names)


def test_the_order_follows_the_seed() -> None:
    names = ["a", "b", "c", "d"]

    def take(seed: int) -> list[str]:
        order = fault_order(names, random.Random(seed))
        return [next(order) for _ in range(8)]

    assert take(7) == take(7)


def test_no_names_no_faults() -> None:
    assert list(fault_order([], random.Random(1))) == []
