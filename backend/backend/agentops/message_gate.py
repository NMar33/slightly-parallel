"""Apply the request service decision to a private ledger row, including in standalone capture."""
from . import delivery


def eligible(root, row, key, cancelled_reason):
    if not key.startswith(delivery.PREFIX):
        return True
    if row["wait_reason"] == cancelled_reason:
        return False
    if delivery.allowed(root, key, row["to_agent"]):
        return True
    # Pausing or losing access to the journal must leave this message available for retry.
    row["wait_reason"] = (cancelled_reason if delivery.cancelled(root, key, row["to_agent"])
                          else "request_unavailable")
    return False
