"""Local subscription terms, effective from a date until the next change on the account."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, TypeAdapter, ValidationError

from .file_safety import acquire_flock, atomic_write_json, lock_path

Account = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Amount = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,9})(\.[0-9]{1,4})?$")]


class Terms(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    tool: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]
    account: Account
    plan: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    amount: Amount
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
    period: Literal["week", "month", "year"]
    effective_from: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


class HistoryUnavailable(ValueError):
    pass


class PriceConflict(ValueError):
    pass


def _key(row: Terms) -> tuple[str, str, str]:
    return row.tool, row.account, row.effective_from


def read(root: Path) -> list[Terms]:
    path = root / ".usage" / "subscription-prices.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = TypeAdapter(list[Terms]).validate_python(data)
        if len({_key(row) for row in rows}) != len(rows):
            raise ValueError("duplicate terms")
        for row in rows:
            date.fromisoformat(row.effective_from)
        return rows
    except FileNotFoundError:
        return []
    except (ValueError, OSError, ValidationError) as exc:
        raise HistoryUnavailable("Could not read subscription price history.") from exc


def save(root: Path, row: Terms, previous: Terms | None) -> list[Terms]:
    date.fromisoformat(row.effective_from)
    # Equivalent decimal inputs should also be idempotent on retries.
    row = row.model_copy(update={"amount": format(Decimal(row.amount).normalize(), "f")})
    path = root / ".usage" / "subscription-prices.json"
    with acquire_flock(lock_path(path)):
        rows = read(root)
        current = next((r for r in rows if _key(r) == _key(row)), None)
        if current == row:
            return rows
        if current != previous:
            raise PriceConflict("Subscription terms changed. Reload before saving.")
        rows = sorted([r for r in rows if _key(r) != _key(row)] + [row], key=_key)
        atomic_write_json(path, [r.model_dump() for r in rows])
        return rows
