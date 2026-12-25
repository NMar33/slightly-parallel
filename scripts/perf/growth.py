"""Does a cost grow faster than the data? The exponent b of c(n) = a * n^b.

Costs of the same work at several data sizes, several runs a size. In base-2
logarithms b is the slope of a straight line. The spread of runs of one size,
pooled over the sizes, gives its error.

b24 is the slope of the last doubling alone (from the second largest size to
the largest). A fixed part hides a quadratic one while the data is small: for
c(n) = c0 + c1 * n^2 the slope over all sizes stays low when the last one is
already steep.

Every cost brings two questions, «is b above 1» and «is b24 above 1». Holm's
correction covers all of them together, so the chance of one false «grows»
anywhere in a report stays below the level.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence

LEVEL = 0.05
LINEAR = 1.0
#: Above this a cost is not called linear, even when it is not proven to grow faster.
CLOSE_TO_LINEAR = 1.2
#: Runs closer together than this (1 %) are not taken as more exact than the timing itself.
LEAST_SPREAD = math.log2(1.01)
QUANTILE_STEPS = 80

GROWS, LINEAR_AT_MOST, NOT_PROVEN = "grows faster than the data", "linear at most", "not proven"


def t_below(t: float, freedom: int) -> float:
    """Student's distribution function: the closed form for a whole number of degrees of freedom."""
    if freedom < 1:
        raise ValueError("needs at least one degree of freedom")
    if math.isinf(t):
        return float(t > 0)
    angle = math.atan(t / math.sqrt(freedom))
    square = math.cos(angle) ** 2
    odd = freedom % 2
    term = math.cos(angle) if odd else 1.0
    total = term if freedom > 1 else 0.0
    step = 3 if odd else 2
    while step < freedom - 1:
        term *= square * (step - 1) / step
        total += term
        step += 2
    inside = 2 / math.pi * (angle + math.sin(angle) * total) if odd else math.sin(angle) * total
    return (1 + inside) / 2


def t_quantile(share: float, freedom: int) -> float:
    """The value Student's t stays below with this chance, for a chance above one half."""
    low, high = 0.0, 1.0
    while t_below(high, freedom) < share:
        high *= 2
    for _ in range(QUANTILE_STEPS):
        middle = (low + high) / 2
        low, high = (middle, high) if t_below(middle, freedom) < share else (low, middle)
    return high


def holm(chances: Mapping[str, float]) -> dict[str, float]:
    """Holm's corrected chances: each may be held against the level on its own."""
    corrected: dict[str, float] = {}
    highest = 0.0
    for rank, name in enumerate(sorted(chances, key=lambda key: (chances[key], key))):
        highest = max(highest, min(1.0, chances[name] * (len(chances) - rank)))
        corrected[name] = highest
    return corrected


def slopes(costs: Mapping[int, Sequence[float]]) -> dict[str, float]:
    """b and b24 with their standard errors, from the costs by data size."""
    sizes = sorted(costs)
    if len(sizes) < 3 or any(size <= 0 for size in sizes) or any(len(costs[size]) < 2 for size in sizes):
        raise ValueError("needs three data sizes and two runs of each")
    if any(cost <= 0 or not math.isfinite(cost) for runs in costs.values() for cost in runs):
        raise ValueError("costs must be positive numbers")
    logs = {size: [math.log2(cost) for cost in costs[size]] for size in sizes}
    means = {size: statistics.fmean(logs[size]) for size in sizes}
    runs = sum(len(values) for values in logs.values())
    freedom = runs - len(sizes)
    spread = math.sqrt(sum((value - means[size]) ** 2 for size in sizes for value in logs[size]) / freedom)
    spread = max(spread, LEAST_SPREAD)
    middle = sum(len(logs[size]) * math.log2(size) for size in sizes) / runs
    away = {size: math.log2(size) - middle for size in sizes}
    width = sum(len(logs[size]) * away[size] ** 2 for size in sizes)
    before, last = sizes[-2:]
    step = math.log2(last / before)
    return {
        "b": sum(len(logs[size]) * away[size] * means[size] for size in sizes) / width,
        "b_error": spread / math.sqrt(width),
        "b24": (means[last] - means[before]) / step,
        "b24_error": spread * math.sqrt(1 / len(logs[last]) + 1 / len(logs[before])) / step,
        "spread": spread, "freedom": freedom,
    }


def judge(costs: Mapping[str, Mapping[int, Sequence[float]]], level: float = LEVEL) -> dict[str, dict]:
    """A verdict for every named cost, all of them held to one level together."""
    found = {name: slopes(by_size) for name, by_size in costs.items()}
    chances = {
        f"{which} {name}": 1 - t_below((row[which] - LINEAR) / row[f"{which}_error"], int(row["freedom"]))
        for name, row in found.items() for which in ("b", "b24")
    }
    corrected = holm(chances)
    result = {}
    for name, row in sorted(found.items()):
        chance = min(corrected[f"b {name}"], corrected[f"b24 {name}"])
        reach = t_quantile(1 - level / len(chances), int(row["freedom"]))
        if chance <= level:
            verdict = GROWS
        elif all(row[which] + reach * row[f"{which}_error"] <= CLOSE_TO_LINEAR for which in ("b", "b24")):
            verdict = LINEAR_AT_MOST
        else:
            verdict = NOT_PROVEN
        result[name] = {"verdict": verdict, "chance": chance, **row}
    return result
