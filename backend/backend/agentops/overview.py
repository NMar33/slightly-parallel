"""The coordinator's one view of what each participant does and waits for.

Every fact names its source and time. A fact nobody could read has a null
value: the reader must not mistake it for good news. Nothing here writes,
polls a terminal or calls a model.
"""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .. import clocktime, gitwork, msgledger, stall
from . import access, contract as c, pool, session_facts


QUESTION_LIMIT = 1000


def fact(value, source, at=None, **more):
    return {"value": value, "source": source, "at": at.isoformat() if isinstance(at, datetime) else at, **more}


def coordinated_teams(store, project, agent):
    """Teams of this project where the agent holds a current coordinating seat."""
    return {team.id for hub, team in pool.coordinating_hubs(store)
            if project in team.projects and pool.eligible(store, project, hub, agent)}


class Overview:
    """Collect inside the journal transaction, then complete after it ends."""

    def __init__(self, store, project, seats, hubs):
        self.project = project
        self.operator = store.actor == "operator"
        self.actor = store.actor
        self.seats = {seat.id: seat for seat in seats}
        self.teams = {seat.id: hubs[seat.hub_id].team_id for seat in seats}
        self.members = {}
        for peer in store.all(c.Participation):
            if not peer.left_at:
                self.members.setdefault(store.get(c.Hub, peer.hub_id).team_id, set()).add(peer.agent_id)
        works = {w.id for w in store.all(c.Work) if w.project == project}
        self._jobs = [j for j in store.all(c.Assignment) if j.work_id in works]
        requests = {r.id: r for r in store.all(c.Request) if r.work_id in works}
        self._attempts = [(requests[a.request_id], a) for a in store.all(c.Attempt) if a.request_id in requests]
        items = {i.participation_id: i for i in store.all(c.Item) if i.participation_id}
        self.folders = {}
        self.rows = {seat.id: self._collect(store, seat, items.get(seat.id)) for seat in seats}

    def _address(self, store, address):
        """Name only an address this reader can already see."""
        if address is None:
            return None
        shown = address.id
        if address.kind == "agent":
            shown = access.visible_agent(store.view_store, address.id, self.project)
        elif not self.operator and store.get(c.Hub, address.id).team_id not in self.teams.values():
            shown = None
        return {"kind": address.kind, "id": shown}

    def _since(self, store, record):
        """When the current waiting stretch began, not when its record last changed."""
        times, version = store.transitions(record.id), record.version
        while version > 1:
            before = store.find(type(record), record.id, version - 1)
            if before is None or before.status != "waiting":
                break
            version -= 1
        return times[version - 1][0]

    def _collect(self, store, seat, item):
        jobs = [j for j in self._jobs if j.participation_id == seat.id]
        attempts = [(r, a) for r, a in self._attempts if a.executor == seat.agent_id and r.to_hub == seat.hub_id]
        waiting = [fact(self._address(store, j.waiting_for), "agent", self._since(store, j),
                        assignment_id=j.id, reason=j.reason) for j in jobs if j.status == "waiting"]
        waiting += [fact(self._address(store, c.Address.model_validate(json.loads(a.evidence))), "agent",
                         self._since(store, a), request_id=r.id, reason=None)
                    for r, a in attempts if a.status == "waiting" and a.evidence]
        reviews = [fact(a.status, "agent" if a.status in ("accepted", "started", "waiting") else "server",
                        store.transitions(a.id)[-1][0], request_id=r.id, work_id=r.work_id, round=a.round,
                        revision=a.revision.model_dump(mode="json")) for r, a in attempts if a.status != "closed"]
        row = {"last_event": self._last_event(store, seat, jobs, attempts), "waiting": waiting, "reviews": reviews,
               "place": self._place(store, seat)}
        error = item and (item.error or item.delivery_error)
        if error:
            row["error"] = fact(error, "server", store.transitions(item.id)[-1][0])
        return row

    def _last_event(self, store, seat, jobs, attempts):
        """Only this seat's work, so activity in another team is not disclosed."""
        records = {j.id for j in jobs} | {j.work_id for j in jobs} | {a.id for _, a in attempts}
        found = [(datetime.fromisoformat(at), "agent") for key in records
                 for at, actor in store.transitions(key) if actor == seat.agent_id]
        binding = access.member_binding(store.view_store, seat.agent_id, self.project)
        turn = session_facts.capture(*binding) if binding else {}
        if turn.get("last_write_project") == self.project:
            found.append((turn["last_write_at"], "cli"))
        if not found:
            return fact(None, "server")
        at, source = max(found)
        return fact("turn" if source == "cli" else "command", source, at)

    def _place(self, store, seat):
        place = store.find(c.Workspace, seat.workspace_id) if seat.workspace_id else None
        if place is None or place.project != self.project:
            return fact(None, "server")
        self.folders[seat.id] = Path(place.directory)
        return fact(place.ref, "server", store.transitions(place.id)[-1][0], type=place.workspace_type,
                    directory=place.directory, repository=place.repository)

    def complete(self, view, objects):
        """Read messages, the last terminal inspection and HEAD without the journal lock."""
        root, now = view.data_root, clocktime.now()
        agents = {seat.agent_id for seat in self.seats.values()}
        try:
            queue = [(row, wait) for row, wait in msgledger.undelivered(root, agents) if row["project"] == self.project]
        except (OSError, sqlite3.Error):
            queue = None
        inspection = stall.recent(root)
        heads = {folder: gitwork.head_commit(folder) for folder in set(self.folders.values())}
        for key, seat in self.seats.items():
            row = self.rows[key]
            row["delivery"] = self._delivery(seat, queue, now)
            row["terminal"] = terminal(inspection, seat.agent_id)
            last = row["last_event"]["at"]
            quiet = int((now - datetime.fromisoformat(last)).total_seconds()) if last else 0
            if quiet >= stall.QUIET_S:
                row["quiet_s"] = fact(quiet, "timer", now)
            # The commit on disk, beside the declared revision. Whether they agree is not judged here.
            branch, head = heads.get(self.folders.get(key), ("", ""))
            row["head"] = fact(head or None, "server", now if branch or head else None, ref=branch or None)
        for row in objects:
            if row["type"] == "Participation" and row["id"] in self.rows:
                row["overview"] = self.rows[row["id"]]

    def _delivery(self, seat, queue, now):
        """A coordinator counts only messages sent inside the shared team."""
        own = self.operator or seat.agent_id == self.actor
        scope = "all" if own else "team"
        if queue is None:
            return fact(None, "server", scope=scope)
        team = self.members[self.teams[seat.id]]
        mine = [wait for row, wait in queue if row["to_agent"] == seat.agent_id and (own or row["from_agent"] in team)]
        if not mine:
            return fact(0, "server", now, scope=scope)
        oldest = min(mine, key=lambda wait: wait["sent_at"])
        sent = clocktime.parse(oldest["sent_at"])
        return fact(len(mine), "server", now, scope=scope, oldest_at=sent and sent.isoformat(), reason=oldest["reason"])


def terminal(inspection, agent):
    """Null means nobody inspected this terminal lately. It does not mean that all is well."""
    if inspection is None or agent not in inspection.inspected:
        return fact(None, "cli")
    at = clocktime.at(inspection.at)
    found = inspection.stalls.get(agent)
    if not found:
        return fact("no_known_stall", "cli", at)
    more: c.Fields = {"decides": "operator"} if found["code"] in ("question", "signin") else {}
    if found["code"] == "question":
        # As the terminal shows it, so a coordinator can name what to approve or work around it.
        more |= {"question": found.get("question"), "text": str(found.get("screen") or "")[:QUESTION_LIMIT] or None}
    return fact(found["code"], "cli", at, since=found.get("since") or None, **more)
