"""Shared lifecycle double. Only the writer and revision change here.

Pass a hub with stopped_session set to the confirmed session. Real registry
checks terminal evidence, active uses and ownership inside the caller's Store.
"""
from backend.agentops import contract as c
from backend.agentops.store import Store, refuse


def workspace(store: Store, seat: c.Participation) -> c.Workspace | None:
    if not seat.workspace_id:
        return None
    place = store.find(c.Workspace, seat.workspace_id)
    if place is None:
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Missing workspace", 409)
    return place


def _expected(store: Store, seat: c.Participation, version: int) -> c.Workspace:
    place = workspace(store, seat)
    if place is None:
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Missing workspace", 409)
    store.expect(place, version)
    return place


def stop_writer(store: Store, seat: c.Participation, *, expected_version: int, hub) -> c.Workspace:
    place = _expected(store, seat, expected_version)
    if place.writer_id is None:
        return place
    if place.writer_id != seat.agent_id:
        refuse(c.ErrorCode.OCCUPIED, "Another writer", 409)
    if not seat.session_ref or getattr(hub, "stopped_session", None) != seat.session_ref:
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Stop unconfirmed", 409)
    return store.edit(place, "stopped", writer_id=None)


def transfer(store: Store, old_seat: c.Participation, new_seat: c.Participation, *,
             expected_version: int) -> c.Workspace:
    place = _expected(store, old_seat, expected_version)
    if place.writer_id is not None:
        refuse(c.ErrorCode.OCCUPIED, "Writer still active", 409)
    return store.edit(place, "transferred", writer_id=new_seat.agent_id)
