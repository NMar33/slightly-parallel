"""What a file said, kept until the file changes.

Beside a busy thread every file call waits for the interpreter: one look at a file's stamp
costs a quarter of opening and reading it. The answer is the same as a fresh read."""
import time
from pathlib import Path
from typing import Callable, TypeVar

from .. import file_safety

T = TypeVar("T")
#: Written twice within one tick of the disk's clock, a file may keep its stamp. The coarsest
#: tick is two seconds (exFAT), so a file written this lately is read every time.
SETTLED_S = 2.5
KEPT = 2000
_kept: dict[tuple[Path, str], tuple[tuple[int, ...], object]] = {}


def read(path: Path, what: str, load: Callable[[], T]) -> T:
    """``load()``, or what it gave when ``path`` had the stamp it has now. ``what`` tells apart
    the things read from one file. A missing file raises, and a failed ``load`` is not kept."""
    stamp = file_safety.file_stamp(path, include_ctime=True)
    key = (path, what)
    kept = _kept.get(key)
    if kept and kept[0] == stamp:
        return kept[1]  # type: ignore[return-value]
    value = load()
    if time.time() - stamp[1] / 1e9 > SETTLED_S:
        if len(_kept) >= KEPT:
            _kept.clear()
        _kept[key] = (stamp, value)
    return value
