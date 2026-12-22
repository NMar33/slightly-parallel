"""Keep expired resources occupied until their owners release them."""
from datetime import datetime

from fastapi import HTTPException

from . import contract as c, expiry_notice
from .store import Store


def _deadlines(settings, resources):
    enabled = {s.project for s in settings if s.registry}
    if enabled:
        for item in resources:
            if item.project in enabled and item.status == "active" and item.expires_at is not None:
                yield item.expires_at, item


def nearest(latest) -> datetime | None:
    """Read the current journal fold without opening the runtime database."""
    settings = (c.ProjectSettings.model_validate_json(row) for row in latest.get("ProjectSettings", {}).values())
    resources = (c.Resource.model_validate_json(row) for row in latest.get("Resource", {}).values())
    return min((at for at, _ in _deadlines(settings, resources)), default=None)


def tick(view, now: datetime, *, run_current):
    """Recheck ownership and deadlines under the write lock, even without scan roots."""
    def mark(root):
        if not Store.exists(root):
            return
        limit = None
        while True:
            count = 0
            try:
                with Store.open(root, "operator", view, write=True) as store:
                    for at, item in _deadlines(store.all(c.ProjectSettings), store.all(c.Resource)):
                        if at <= now and not store.needs_reconciliation(item):
                            store.edit(item, "expired", status="review",
                                       notification_key=f"{item.id}:{item.version + 1}")
                            count += 1
                            if count == limit:
                                break
                    outstanding = bool(count or store._state.reviews or store._state.expiry_notices)
                if outstanding:
                    expiry_notice.send(view, now, root)
                return
            except HTTPException as error:
                # A command must fit one CSV field. Leave the rest for the next minute.
                if error.status_code != 413 or count < 2:
                    raise
                limit = count // 2

    run_current(mark)
