"""Check the committed reservation again before placing or waking an SP message."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from .. import csvio, file_safety, memberships, tablink
from ..msgledger import REQUEST_PREFIX as PREFIX
from .journal import NOTICES, decode, expiry_notice, journal, work_notice


def allowed(root, return_key, to):
    if not return_key or not return_key.startswith(PREFIX):
        return True
    root = Path(root)
    path = root / "agentops" / "commands.csv"
    try:
        with file_safety.acquire_flock(csvio.lock_path(path), mode="r", timeout_s=0):
            return _current(root, return_key, to)
    except OSError:
        return False


def _current(root, return_key, to):
    from .mode import team_enabled

    try:
        if group := expiry_notice(return_key):
            from .expiry_gate import allowed as expiry_allowed
            return expiry_allowed(root, journal(root / "agentops" / "commands.csv").current(), group, to)
        if not team_enabled(root):
            return False
        rows = journal(root / "agentops" / "commands.csv").current().latest

        def row(kind, key):
            return decode(rows[kind][key])

        if about := work_notice(return_key):
            kind, key = about
            job = row("Assignment", key)
            seat = row("Participation", job["participation_id"])
            work = row("Work", job["work_id"])
            team = row("Team", row("Hub", seat["hub_id"])["team_id"])
            meta = tablink.chat_meta(root, to)
            view = SimpleNamespace(data_root=root, captured_agents=lambda _: [])
            member = memberships.agent_view(view, to, for_write=True)
            stop = kind == "cancel"
            return bool(job["status"] in NOTICES[kind] and (stop or work["status"] == "open") and not seat["left_at"]
                        and seat["agent_id"] == to and member and meta
                        and (team["status"] == "active" or stop and team["status"] == "paused")
                        and work["project"] in member.members and work["project"] in team["projects"]
                        and meta.get("session_ref") == seat["session_ref"])
        attempt = row("Attempt", return_key[len(PREFIX):])
        request = row("Request", attempt["request_id"])
        if (attempt["executor"] != to or attempt["status"] not in ("reserved", "delivered")
                or request["status"] != "assigned" or attempt["revision"] != request["revision"]
                or attempt["round"] != request["round"]):
            return False
        work = row("Work", request["work_id"])
        project = work["project"]
        if work["status"] != "open":
            return False
        for key in ("from_hub", "to_hub"):
            team = row("Team", row("Hub", request[key])["team_id"])
            if team["status"] != "active" or project not in team["projects"]:
                return False
        view = SimpleNamespace(data_root=root, captured_agents=lambda _: [])
        sender_found = receiver_found = False
        for raw in rows.get("Participation", {}).values():
            seat = decode(raw)
            if not seat["left_at"] and seat["hub_id"] == request["from_hub"]:
                sender = tablink.chat_meta(root, seat["agent_id"])
                membership = memberships.agent_view(view, seat["agent_id"], for_write=True)
                if (sender and membership and project in membership.members and seat["session_ref"]
                        and sender.get("session_ref") == seat["session_ref"]):
                    sender_found = True
            if (seat["agent_id"] != to or seat["left_at"] or seat["hub_id"] != request["to_hub"]
                    or seat["availability"] == "exhausted"):
                continue
            meta = tablink.chat_meta(root, to)
            member = memberships.agent_view(view, to, for_write=True)
            if (member and project in member.members and meta and meta.get("agent_id") == to
                    and seat["session_ref"] and meta.get("session_ref") == seat["session_ref"]):
                receiver_found = True
        return sender_found and receiver_found
    except (OSError, ValueError, TypeError, KeyError):
        return False


def cancelled(root, return_key, to):
    """Only confirmed final states can retire an unread notice."""
    if not return_key or not return_key.startswith(PREFIX):
        return False
    from .mode import team_enabled
    root = Path(root)
    path = root / "agentops" / "commands.csv"
    try:
        with file_safety.acquire_flock(csvio.lock_path(path), mode="r", timeout_s=0):
            if group := expiry_notice(return_key):
                from .expiry_gate import current
                return group[2] == to and not current(journal(path).current(), group)
            if not team_enabled(root):
                return False
            rows = journal(path).current().latest
            if about := work_notice(return_key):
                kind, key = about
                job = decode(rows["Assignment"][key])
                seat = decode(rows["Participation"][job["participation_id"]])
                team_id = decode(rows["Hub"][seat["hub_id"]])["team_id"]
                team = decode(rows["Team"][team_id])
                return seat["agent_id"] == to and (job["status"] not in NOTICES[kind] or team["status"] == "archived")
            attempt = decode(rows["Attempt"][return_key[len(PREFIX):]])
            return attempt["executor"] == to and attempt["status"] == "closed"
    except (OSError, ValueError, TypeError, KeyError):
        return False


def waiting(store, project):
    """``(key, team)`` of each assignment, request, answer and notice that has not left for its agent yet.
    A request whose agent has it is under way, not waiting."""
    from . import contract as c, lifecycle, pool, work

    def team(hub):
        return store.get(c.Hub, hub).team_id

    for key, _, _, _, seat in work.pending(store, project):
        yield key, team(seat.hub_id)
    for key, _, agent, _, owner in lifecycle.notices(store, project):
        if agent is not None:
            yield key, owner
    for key, request, *_ in responses(store, project):
        yield key, team(request.from_hub)
    tried = pool.attempts_by_request(store)
    for request in store.all(c.Request):
        attempt = pool.active(store, request, tried) if request.status == "assigned" else None
        if (request.status == "queued" or attempt and attempt.status == "reserved") and (
                project is None or store.get(c.Work, request.work_id).project == project):
            yield request.id, team(request.to_hub)


def owed(store):
    """Whether ``flush`` would send or record anything now. A request its agent works on, and one nobody is free
    for, owe nothing: the tick used to take both write locks for them every three seconds."""
    from . import contract as c, lifecycle, pool, work
    from .preview import Preview

    if (store._state.outgoing or any(True for _ in work.pending(store, None)) or any(True for _ in lifecycle.notices(store, None))
            or any(True for _ in responses(store, None))
            or any(a.status == "reserved" for a in store.all(c.Attempt))):
        return True
    # An agent with a request may be gone, or a place free: the dispatch itself says so, on a copy.
    trial = Preview(store)
    pool.dispatch(trial, None)
    return bool(trial._pending)


@contextmanager
def looking(view):
    """The journal to look whether something is owed. The chats' files are read before its lock. Only a look: what
    is written goes by the disk, in ``flush``."""
    from . import access, contract as c
    from .snapshot import seated
    from .store import Store

    once = access.OneReading(view)
    if members := seated(view.data_root):
        once.ahead(members)
    with Store.open(view.data_root, "operator", once) as store:
        once.settle(frozenset(p.agent_id for p in store.all(c.Participation) if not p.left_at))
        yield store


def retry(view, write_gate=None):
    """Use the existing SP message tick after a restart or a change in membership."""
    from . import brief_delivery, check_bot, context_use, task_board
    from .mode import shown
    from .store import Store

    root = view.data_root
    if not Store.exists(root) or not shown(root):
        return
    with looking(view) as store:
        due = owed(store)
        confirmed = brief_delivery.confirmations(store)
        # An idle round looks at the journal once. What it found decides whether anything opens it again.
        places, told = context_use.places(store), store._state.notified
        checks = check_bot.waiting(store)
        cards = task_board.behind(store)
    brief_delivery.record(view, confirmed)
    if due:
        flush(view, None)
    elif cards:
        task_board.catch_up(view)
    context_use.notify(view, places, told)
    if checks:
        check_bot.tick(view, write_gate)


def flush(view, project):
    """Send what the journal owes, then bring the cards of its tasks up to date."""
    from . import task_board

    send(view, project)
    task_board.catch_up(view)


def send(view, project):
    """The committed reservation is the intent. Confirm by SP return key on recovery."""
    from .. import msgledger
    from . import contract as c
    from . import lifecycle, pool, work as assignments
    from .mode import team_enabled
    from .store import Store
    from .team_messages import described

    root = view.data_root
    if not team_enabled(root):
        return
    claims = {}
    with looking(view) as store:
        answered = any(True for _ in responses(store, project))
    if answered:
        with memberships.locked(root), Store.open(root, "operator", view, write=True) as store:
            if not team_enabled(root):
                return
            for key, request, *_ in responses(store, project):
                lease = reserve_reply(store, key, request)
                if lease:
                    claims[key] = lease
    with memberships.locked(root), Store.open(root, "operator", view, write=True) as store:
        if not team_enabled(root):
            return
        lifecycle.send_owed(store)
        lifecycle.notify(store, project)
        assignments.notify(store, project)
        if project is None:
            pool.dispatch(store, None)
        if claims:
            send_replies(store, project, claims)
        for attempt in store.all(c.Attempt):
            if attempt.status != "reserved" or store.needs_reconciliation(attempt):
                continue
            if not store._state.versions.get(attempt.id):
                # A newly reserved attempt must commit before any external operation.
                continue
            request = store.get(c.Request, attempt.request_id)
            if store.needs_reconciliation(request):
                continue
            work = store.get(c.Work, request.work_id)
            key = PREFIX + attempt.id
            if not _current(root, key, attempt.executor):
                continue
            about = (described(request, work.goal, attempt.round) if request.passport
                     else f"{work.goal}\n{request.revision.model_dump_json()}\nR{attempt.round}")
            text = (f"{about}\n{request.rules.receiver_instruction}\n{request.rules.expected_result}\n"
                    'Answer with message {kind: "pass" | "changes", text}.')
            message = msgledger.find_return(root, key)
            if message is None:
                message, _ = msgledger.record(root, project=work.project, from_agent=request.author,
                                              to_agent=attempt.executor, text=text, return_key=key)
            store.edit(attempt, "delivered", status="delivered", message_id=message["id"])


def last_checks(store, finished):
    """For each work whose required reviews all passed, the request that finished last."""
    from . import contract as c, pool, requests

    works = [w for w in store.all(c.Work) if w.required_hubs and w.revision]
    if not works:
        return {}
    reviews = requests.current_reviews({w.id: w.revision.model_dump(mode="json") for w in works}, pool.in_order(store))
    findings = requests.with_findings(store.all(c.Attempt))
    return {w.id: max((r.id for r in reviews[w.id].values() if r.to_hub in w.required_hubs), key=lambda key: finished.get(key, 0))
            for w in works if requests.checks(w.required_hubs, reviews.get(w.id, {}), findings)[1]}


def responses(store, project):
    """Resolve the current origin or escalation hub, never a personal successor."""
    from .. import msgledger
    from . import access, pool
    from . import contract as c

    from . import connections
    from .team_messages import described

    root = store.view_store.data_root
    done = {e.operation for e in store.all(c.Effect) if e.status == "done"}
    attempts_by_request = pool.attempts_by_request(store)
    created, finished = store._state.subscribed, store._state.finished
    passed = last_checks(store, finished)
    for request in store.all(c.Request):
        if request.status not in ("completed", "escalated", "cancelled", "replaced"):
            continue
        work = store.get(c.Work, request.work_id)
        if project is not None and work.project != project:
            continue
        project_id = work.project
        attempts = attempts_by_request.get(request.id, [])
        closed = [a for a in attempts if a.outcome in ("pass", "changes", "answer", "withdrawn")]
        if not closed:
            continue
        last = closed[0]
        source = store.get(c.Hub, request.from_hub)
        team = store.get(c.Team, source.team_id)
        if team.status == "archived":
            continue
        recipients = []
        if last.outcome == "withdrawn":
            if f"ao:withdrawn:{request.id}" in done:
                continue
            prior = msgledger.find_return(root, PREFIX + last.id)
            if (prior and (prior.get("read_at") or prior.get("delivered_at"))
                    and access.member(store.view_store, last.executor, project_id)):
                recipients.append(("withdrawn", last.executor, "normal"))
        else:
            recipients.append(("response", c.Address(kind="hub", id=source.id), "normal"))
            if request.status == "escalated" and request.rules.escalation_hub_id:
                recipients.append(("escalation", c.Address(kind="hub", id=request.rules.escalation_hub_id), "normal"))
            if request.passport and passed.get(work.id) == request.id and (
                    lead := connections.team_coordinator_hub(store, source.team_id)):
                recipients.append(("accepted", c.Address(kind="hub", id=lead), "normal"))
            for sub in store.all(c.Subscription):
                if (sub.enabled and created[sub.id] < finished.get(request.id, 0)
                        and project_id in sub.scope.projects and team.id in (sub.scope.team_ids or [])):
                    # A record made before hard was refused here goes as an ordinary message.
                    how = "normal" if sub.delivery == "hard" else sub.delivery
                    if request.status in sub.events:
                        recipients.append((sub.id, sub.recipient, how))
                    if "checks_passed" in sub.events and passed.get(work.id) == request.id:
                        recipients.append((sub.id + ":checks_passed", sub.recipient, how))
        for reason, address, how in recipients:
            known = True
            key = f"ao:{reason}:{request.id}"
            if key in done:
                continue
            if isinstance(address, str):
                target = address
            elif address.kind == "agent":
                target = address.id
            else:
                hub = store.get(c.Hub, address.id)
                if not access.serves(store.get(c.Team, hub.team_id), project_id):
                    continue
                seat, known = pool.recipient(store, project_id, hub, request, answer=reason == "response")
                if not seat:
                    continue
                target = seat.agent_id
            if not access.member(store.view_store, target, project_id):
                continue
            # An answer sent as a message repeats its first line as the evidence.
            said = last.findings if last.evidence in last.findings[:1] else [last.evidence or "", *last.findings]
            if request.passport:
                card = request.passport
                text = (f"{last.outcome} · R{request.round} · {card.get('branch') or 'no branch'} · {card.get('sha')}\n"
                        + "\n".join(said))
                if request.status == "escalated":
                    text += "\nThe last round is over. The coordinator decides what comes next."
                if reason in ("accepted", "escalation"):
                    text = f"{text}\n\n{described(request, work.goal)}"
            else:
                text = (f"{request.id} R{request.round} {request.status} {request.revision.model_dump_json()}\n"
                        f"{last.outcome} {last.evidence or ''}\n" + "\n".join(last.findings))
            sender = request.author if last.outcome == "withdrawn" else last.executor
            body = f"{work.id}: all required reviews passed.\n{text}" if reason.endswith(":checks_passed") else text
            if reason == "accepted":
                body = f"Every check passed. Ready for you.\n{text}"
            if reason == "response" and not known:
                body = f"{work.id}: nobody in {source.id} holds this assignment now.\n{text}"
            yield key, request, project_id, sender, target, body, how


def reserve_reply(store, key, request):
    """Persist a lease before posting. Only a verified absent return key permits retry."""
    from datetime import timedelta
    from .. import clocktime, msgledger
    from . import contract as c

    for effect in store.effects(key):
        if effect.operation != key or effect.status == "cancelled":
            continue
        if effect.status == "pending" and store.expire(effect):
            effect = store.get(c.Effect, effect.id)
        if effect.status != "reconcile":
            return None
        prior = msgledger.find_return(store.view_store.data_root, key)
        if prior:
            store.resolve(effect, "done", prior["id"])
            return None
        store.resolve(effect, "cancelled", None)
    if store.needs_reconciliation(request):
        return None
    lease = c.Effect(id=store._id(c.Effect), object_id=request.id, operation=key, status="claimed",
                     lease_owner="reply", lease_until=clocktime.now() + timedelta(seconds=30))
    store.claim(lease)
    return lease


def send_replies(store, project, claims):
    from .. import msgledger

    root = store.view_store.data_root
    for key, _, project_id, sender, target, text, how in responses(store, project):
        if key not in claims:
            continue
        lease = claims.pop(key)
        message = msgledger.find_return(root, key)
        if not message:
            message, _ = msgledger.record(root, project=project_id, from_agent=sender, to_agent=target,
                                          text=text, return_key=key, delivery=how)
        store.finish(lease, "done", message["id"])
    for unused in claims.values():
        store.finish(unused, "cancelled", None)
