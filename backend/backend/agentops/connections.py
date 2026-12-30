"""Versioned hub routes and explicitly addressed subscriptions."""
from typing import get_args

from fastapi import HTTPException

from . import access, pool, reasons
from . import contract as c
from .store import missing, refuse


OPERATIONS = ("connection_type", "connect", "disconnect", "inbound", "subscribe", "unsubscribe", "availability")

BUILTINS: tuple[c.ConnectionType, ...] = (
    c.ConnectionType(
        id="review",
        version=1,
        project=None,
        purpose="review",
        sender_instruction="Send the revision and summary of changes for review.",
        receiver_instruction="Review the revision and reply with pass or changes.",
        trigger="manual",
        expected_result="pass",
        max_rounds=3,
        escalation_hub_id=None,
    ),
    c.ConnectionType(
        id="consult",
        version=1,
        project=None,
        purpose="consult",
        sender_instruction="Ask a focused question on the revision.",
        receiver_instruction="Answer the question with concrete guidance.",
        trigger="manual",
        expected_result="answer",
        max_rounds=None,
        escalation_hub_id=None,
    ),
)
BUILTIN_IDS = frozenset(rule.id for rule in BUILTINS)


def catalog(store) -> list[c.ConnectionType]:
    saved = {rule.id: rule for rule in store.all(c.ConnectionType)}
    result = [saved.pop(rule.id, rule) for rule in BUILTINS]
    result.extend(saved[key] for key in sorted(saved))
    return result


def find_rule(store, key: str) -> c.ConnectionType | None:
    saved = store.find(c.ConnectionType, key)
    if saved is not None:
        return saved
    return next((rule for rule in BUILTINS if rule.id == key), None)


def team_coordinator_hub(store, team_id: str) -> str | None:
    hubs = [h for h in store.all(c.Hub) if h.team_id == team_id and h.purpose == "coordinate"]
    root = next((h.id for h in hubs if h.manager_id is None), None)
    return root or (hubs[0].id if hubs else None)


def local_hub(store, project, team, key):
    # A paused team issues no work, but its structure stays editable. An archived one is closed.
    hub = pool.address(store, project, key, issuing=False)
    if hub.team_id != team.id:
        refuse(c.ErrorCode.FORBIDDEN, "Choose a hub in this team")
    return hub


def change(store, project, team, data, ids):
    op = data["op"]

    def resolve(field):
        value = data[field]
        return ids.get(value, value)

    if op == "availability":
        seat = store.get(c.Participation, resolve("participation_id"))
        local_hub(store, project, team, seat.hub_id)
        store.expect(seat, data.get("expected_version"))
        fields = {"availability": data["availability"], "capacity": data.get("capacity", seat.capacity)}
        if data["availability"] == "available" and seat.availability != "available":
            fields["idle_since"] = c.timestamp()
        return store.edit(seat, "availability", **fields)
    if op == "connection_type":
        rule = data["rules"]
        if not isinstance(rule, dict):
            raise HTTPException(422, "Expected connection rules")
        if rule.get("escalation_hub_id"):
            key = rule["escalation_hub_id"]
            rule = rule | {"escalation_hub_id": local_hub(store, project, team, ids.get(key, key)).id}
        if not set(rule) <= set(c.ConnectionType.model_fields) - {"id", "version", "project"}:
            raise HTTPException(422, "Invalid connection type")
        if data.get("type_id"):
            old = rule_for_change(store, project, resolve("type_id"))
            access.require(store, project, "catalog")
            if store.find(c.ConnectionType, old.id) is None:
                store.expect(old, data.get("expected_version"))
                merged = old.model_dump(exclude={"id", "version", "project"}) | rule
                return store.add(c.ConnectionType, "rules", project=project, **merged)
            store.expect(old, data.get("expected_version"))
            return store.edit(old, "rules", **rule)
        return store.add(c.ConnectionType, "rules", project=project, **rule)
    if op == "connect":
        source = local_hub(store, project, team, resolve("from_hub"))
        target = pool.address(store, project, resolve("to_hub"), issuing=False)
        rules = rule_for_change(store, project, resolve("type_id"))
        if rules.id not in target.inbound:
            access.require(store, project, "graph", team_id=target.team_id)
        return store.add(c.Connection, "connected", from_hub=source.id, to_hub=target.id,
                         type_id=rules.id, type_version=rules.version)
    if op == "disconnect":
        edge = store.get(c.Connection, resolve("connection_id"))
        local_hub(store, project, team, edge.from_hub)
        return store.edit(edge, "disconnected", enabled=False)
    if op == "inbound":
        target = local_hub(store, project, team, resolve("hub_id"))
        rules = rule_for_change(store, project, resolve("type_id"))
        allowed = set(target.inbound)
        if data.get("allow") is True:
            allowed.add(rules.id)
        else:
            allowed.discard(rules.id)
        return store.edit(target, "inbound", inbound=sorted(allowed))
    if op == "subscribe":
        delivery = data.get("delivery", "soft")
        if delivery == "hard":  # The right belongs to a sender, and an answer is sent by whoever gave it.
            refuse(c.ErrorCode.FORBIDDEN, reasons.text("subscription_without_hard"))
        known = get_args(c.SubscriptionEvent)
        events = data["events"]
        if not isinstance(events, list) or not events or any(event not in known for event in events):
            raise HTTPException(422, reasons.text("choose_subscription_events", events=", ".join(known)))
        recipient = c.Address.model_validate(data["recipient"])
        if recipient.kind == "hub":
            key = ids.get(recipient.id, recipient.id)
            recipient = c.Address(kind="hub", id=local_hub(store, project, team, key).id)
        elif not access.member(store.view_store, recipient.id, project):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Recipient unavailable")
        return store.add(c.Subscription, "subscribed", recipient=recipient, delivery=delivery,
                         scope=c.Scope(projects=[project], team_ids=[team.id]), events=events)
    if op == "unsubscribe":
        subscription = store.get(c.Subscription, resolve("subscription_id"))
        if team.id not in (subscription.scope.team_ids or []):
            refuse(c.ErrorCode.FORBIDDEN, "Subscription outside team")
        return store.edit(subscription, "unsubscribed", enabled=False)
    raise HTTPException(422, "Unknown connection change")


def one_time_allowed(store, source, target, kind: str | None) -> bool:
    if not kind:
        return False
    if kind in target.inbound or (source.team_id == target.team_id and kind in BUILTIN_IDS):
        return True
    return any(e.enabled and (e.from_hub, e.to_hub, e.type_id) == (source.id, target.id, kind)
               for e in store.all(c.Connection))


def rules_for(store, source, target, data):
    key = data.get("connection_id")
    if key:
        edge = store.get(c.Connection, key)
        if not edge.enabled or (edge.from_hub, edge.to_hub) != (source.id, target.id):
            refuse(c.ErrorCode.FORBIDDEN, "Route unavailable")
        kind = edge.type_id
    else:
        kind = data.get("type_id")
        edges = [e for e in store.all(c.Connection)
                 if e.enabled and (e.from_hub, edge_to := e.to_hub) == (source.id, target.id) and edge_to]
        if not kind:
            if len(edges) == 1:
                kind = edges[0].type_id
            elif source.team_id == target.team_id:
                kind = "consult" if target.purpose == "consult" else "review"
        if not one_time_allowed(store, source, target, kind):
            refuse(c.ErrorCode.FORBIDDEN, "No one-time entry for this request")
    rules = find_rule(store, kind)
    if rules is None:
        missing(f"ConnectionType {kind} not found")
    if not visible_rule(store, data["project"], rules):
        refuse(c.ErrorCode.FORBIDDEN, "Connection type unavailable")
    if data.get("trigger", "manual") != rules.trigger:
        raise HTTPException(409, "Wrong route trigger")
    if rules.id == "review" and not rules.escalation_hub_id:
        coord = team_coordinator_hub(store, source.team_id) or team_coordinator_hub(store, target.team_id)
        if coord:
            rules = rules.model_copy(update={"escalation_hub_id": coord})
    return rules


def visible_rule(store, project, rule, *, addresses=None, route=None):
    """Enforce cross-project boundary without masking instructions inside the project."""
    if rule.project is not None and rule.project != project:
        hubs = {h.id for h in store.all(c.Hub) if project in store.get(c.Team, h.team_id).projects}
        edges = [e for e in store.all(c.Connection) if e.type_id == rule.id]
        incoming = {h.id for h in store.all(c.Hub) if rule.id in h.inbound}
        linked = incoming | {key for e in edges for key in (e.from_hub, e.to_hub)}
        shared = any(rule.project in store.get(c.Team, store.get(c.Hub, key).team_id).projects
                     for key in linked.intersection(hubs))
        if not shared or (store.actor != "operator" and not access.member(store.view_store, store.actor, rule.project)):
            return None
    return rule


def rule_for_change(store, project, key):
    rule = find_rule(store, key)
    if rule is None:
        missing(f"ConnectionType {key} not found")
    if not visible_rule(store, project, rule) or rule.project not in (None, project):
        refuse(c.ErrorCode.FORBIDDEN, "Connection type unavailable")
    return rule
