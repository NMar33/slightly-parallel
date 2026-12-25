"""Check the original Spawn terminal before continuing a failed identity step."""
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from .. import hookshared, tablink, termlib
from . import contract as c, reasons
from .spawn_terminal import Unconfirmed
from .store import Store, refuse
from .workspace import InvalidWorkspace, Occupied

REAP_ATTEMPTS = 5
REAP_POLL_S = 0.02


def candidate(item: c.Item) -> bool:
    return bool(item.stage == "failed" and item.failed_step == "identity"
                and item.error == c.ErrorCode.RECONCILIATION_REQUIRED and item.session_id
                and not item.agent_id and not item.participation_id and not item.reconciliation)


def advice(item: c.Item) -> dict[str, object]:
    """What to do when no agent answered and nothing says why: the terminal may show a question that
    Slightly Parallel does not know. Any other reason says the step itself."""
    if not candidate(item) or item.reason != reasons.text("no_confirmed_sp_identity"):
        return {}
    step = reasons.text("open_existing_terminal_check")
    return {"next_step": step, **reasons.named("next_step", step)}


def terminals(root, hub, project, items, objects, actions):
    """One live listing outside the journal lock, only for unresolved identities."""
    pending = {item.id: item for item in items if candidate(item)}
    if not pending:
        return
    try:
        rows = {row["id"]: row for row in hub.listing(root)} if hub else {}
    except (HTTPException, OSError, RuntimeError, ValueError):
        rows = {}
    places = {obj["id"]: obj for obj in objects if obj.get("type") == "Workspace"}
    for obj in objects:
        item = pending.get(obj.get("id"))
        if not item:
            continue
        row = rows.get(item.session_id, {})
        place = places.get(item.workspace_id, {})
        if (row.get("project") == project and row.get("cwd") and row["cwd"] == place.get("directory")
                and row.get("state") in ("working", "waiting", "running", "shell") and original(item, row)):
            actions[item.id].allowed.append("open_terminal")
            obj.update(advice(item))
        else:
            obj.pop("session_id", None)


def capture(root, sid):
    """Keep the terminal's existing process marker. Older launches may have none."""
    try:
        row = termlib.get(root, sid)
        if row and row.get("backend") == "tmux":
            return {"backend": "tmux", "server": row.get("server") or ""}
        if row and row.get("backend") == "plain":
            pid, start = row.get("shell_pid"), row.get("shell_pid_started")
            if pid and start and hookshared.process_runs(pid, start):
                return {"backend": "plain", "shell_pid": pid, "shell_pid_started": start}
    except Exception:  # noqa: BLE001 — optional evidence must never interrupt a launch
        pass
    return None


def missing(terminal, item):
    """A missing listing entry alone never authorizes another CLI."""
    sid = item.session_id
    marker = item.parameters.get("terminal_identity")
    if not isinstance(marker, dict) or termlib.get(terminal.root, sid, require_readable=True) is not None:
        return False
    held, opening = terminal.hub._held_plain()
    if sid in held or sid in opening:
        return False
    if marker.get("backend") == "tmux":
        return terminal.hub.exit_confirmed(terminal.root, sid, marker, None)
    return plain_ended(marker)


def plain_ended(marker):
    import psutil

    if not isinstance(marker, dict) or marker.get("backend") != "plain":
        return False
    pid, start = marker.get("shell_pid"), marker.get("shell_pid_started")
    if type(pid) is not int or pid <= 0 or not isinstance(start, (int, float)) or start <= 0:
        return False
    if hookshared.process_runs(pid, start):
        return False
    # A process that could not be read is not a process that ended.
    now = hookshared.process_run_start(pid)
    return not psutil.pid_exists(pid) or (now is not None and abs(now - start) >= 0.01
                                          and not hookshared.process_runs(pid, start))


def original(item, row):
    marker = item.parameters.get("terminal_identity")
    if not marker:
        return True
    if not isinstance(marker, dict) or row.get("backend") != marker.get("backend"):
        return False
    if marker.get("backend") == "tmux":
        return bool(marker.get("server") and marker["server"] == row.get("server"))
    if row.get("shell_pid") == row.get("shell_pid_started") == 0:
        return row.get("state") == "ended" and plain_ended(marker)
    return all(row.get(k) == marker.get(k) for k in ("shell_pid", "shell_pid_started"))


def live_link(root, sid, row, cli, links=None):
    if not termlib.live_agent_program(row.get("program"), row.get("state"), row.get("agent_id"), cli=cli):
        return False
    link = (termlib.agent_links(root, fresh=True) if links is None else links).get(sid)
    if not link or link.get("helper") or link.get("agent_id") != row["agent_id"]:
        return False
    if link.get("by") != "remembered":
        return True
    # Without a tmux pane Codex can remember an earlier occupant. Ask
    # the same link verifier about the live plain shell and its children.
    pid, start = row.get("shell_pid"), row.get("shell_pid_started")
    if row.get("backend") != "plain" or not pid or not start or not hookshared.process_runs(pid, start):
        return False
    meta = tablink.chat_meta(root, row["agent_id"])
    if not meta or meta.get("terminal") != sid or meta.get("tool") != cli:
        return False
    proof = tablink.recorded_tab_holds(meta, row["agent_id"], sid, pane={"pid": pid},
                                      get_crumbs=lambda: tablink.process_breadcrumbs(root), data_root=root)
    return proof in ("process", "mark", "turn")


def live_agent(root, hub, agent_id, cli):
    """Whether a terminal of Slightly Parallel runs this agent's program now. In tmux its very process: a
    new chat that has not spoken looks the same by the link and the program's name."""
    from .terminal_cwd import occupied_pane

    links = termlib.agent_links(root, fresh=True)
    mine = {sid for sid, link in links.items() if link.get("agent_id") == agent_id and not link.get("helper")}
    return bool(mine) and any(
        live_link(root, row["id"], row, cli, links)
        and (row.get("backend") != "tmux" or occupied_pane(root, row["id"], agent_id) is not None)
        for row in hub.listing(root) if row["id"] in mine)


def verify_origin(terminal, agent, sid):
    meta = tablink.chat_meta(terminal.root, agent.agent_id) or {}
    if not agent.session_ref or meta.get("_spawn_origin") != [sid, agent.session_ref]:
        raise Unconfirmed("Cannot confirm that this chat began with the launch")


def inspect(terminal, item, project, place, cli):
    """Return the confirmed agent, or None only on positive exit evidence."""
    sid = item.session_id
    if not candidate(item) or not termlib.SAFE_ID.fullmatch(sid):
        raise Unconfirmed("Launch has no identity check to resume")
    try:
        hub = terminal.hub
        session = hub.plain_session(sid)
        try:
            row = hub.listed(terminal.root, sid, fresh_links=True)
        except HTTPException as exc:
            if exc.status_code == 404 and missing(terminal, item):
                return None
            raise Unconfirmed("Terminal record unavailable. Its exit is unconfirmed.") from exc
        if (row.get("id") != sid or row.get("project") != project or place.project != project
                or not row.get("cwd") or Path(row["cwd"]) != Path(place.directory)):
            raise Unconfirmed("Terminal or workspace changed")
        if not original(item, row):
            raise Unconfirmed("Terminal process changed")
        if row.get("state") == "ended":
            if hub.exit_confirmed(terminal.root, sid, row, session):
                return None
            marker = item.parameters.get("terminal_identity")
            if session is None and row.get("backend") == "plain" and plain_ended(marker):
                return None
            raise Unconfirmed("Terminal exit is unconfirmed")
        if row.get("state") not in ("working", "waiting", "running") or not row.get("agent_id"):
            raise Unconfirmed("Open the existing terminal to check the CLI")
        if not live_link(terminal.root, sid, row, cli):
            raise Unconfirmed("No current CLI link for this terminal")
        agent = terminal.identify(sid, project, cli, wait=False)
        if agent.agent_id != row["agent_id"]:
            raise Unconfirmed("Terminal identity changed")
        verify_origin(terminal, agent, sid)
        terminal.confirm(agent, sid)
        return agent
    except (HTTPException, OSError, RuntimeError, ValueError) as exc:
        raise Unconfirmed("Terminal status unavailable") from exc


@contextmanager
def probe(runner, item):
    """Serialize with close before opening the command transaction."""
    if item is None:
        yield
        return
    sid = item.session_id
    hub = getattr(runner.terminal, "hub", None)
    if not hub or not sid or not termlib.SAFE_ID.fullmatch(sid) or not item.workspace_id:
        yield "Terminal status unavailable"
        return
    with hub.session_change(sid):
        with Store.open(runner.root, runner.actor, runner.view_store) as store:
            store.expect(store.get(c.Item, item.id), item.version)
            place = store.get(c.Workspace, item.workspace_id)
        try:
            runner.resuming = inspect(runner.terminal, item, runner.command.project, place, runner.spec.cli)
        except Unconfirmed as exc:
            yield str(exc)
            return
        runner.original_place = place
        try:
            yield
        except Unconfirmed as exc:
            refuse(c.ErrorCode.RECONCILIATION_REQUIRED, str(exc), 409)


def connect(runner, store):
    """Validate the saved workspace in the same transaction as the receipt."""
    item = runner.item
    place = runner.original_place
    store.expect(store.get(c.Workspace, place.id), place.version)
    kind = runner.spec.workspace.type
    count = {"directory": 1, "worktree": 2}.get(kind, 0)
    if (place.id != item.workspace_id or place.workspace_type not in (None, kind)
            or len(place.owned) != count or place.owned != item.resource_ids
            or (kind == "existing" and len(place.shared) != 1)):
        raise Unconfirmed("Workspace changed")
    if any(p.agent_id == runner.resuming.agent_id
           for kind_cls in (c.Participation, c.AgentRole, c.Grant) for p in store.all(kind_cls)):
        refuse(c.ErrorCode.OCCUPIED, "New requires a fresh session", 409)
    try:
        checked = runner.prepare(resuming=store)
        if checked != place:
            raise Unconfirmed("Workspace changed")
        runner.verify_directory(Path(place.directory))
        runner.terminal.confirm(runner.resuming, item.session_id)
        verify_origin(runner.terminal, runner.resuming, item.session_id)
        runner.connect(store, runner.resuming)
    except (InvalidWorkspace, Occupied, OSError):
        refuse(c.ErrorCode.RECONCILIATION_REQUIRED, "Cannot verify the original workspace", 409)


def ended(store, item):
    return store.edit(item, "terminal ended", session_id=None, retry=True, error=None,
                      failure=None, reason="Terminal ended")


def _gone(hub, root, item, session, row):
    # A missing tmux socket or closed PTY alone is insufficient.
    if not original(item, row | {"state": "ended"}):
        return False
    if row.get("backend") == "plain" and session is None:
        return plain_ended(item.parameters.get("terminal_identity"))
    return _exited(hub, root, item.session_id, row, session)


def _exited(hub, root, sid, row, session):
    if row.get("backend") == "tmux":
        return hub.exit_confirmed(root, sid, row, None)
    if row.get("backend") != "plain" or session is None:
        return False
    import psutil
    import time

    pid = session.pid
    if not pid or pid <= 0:
        return False
    for _ in range(REAP_ATTEMPTS):
        if not psutil.pid_exists(pid):
            return True
        time.sleep(REAP_POLL_S)
    return not psutil.pid_exists(pid)


def closed_seats(hub, root, sid, row, session):
    """An agent whose terminal was closed has stopped: its replacement may take the workspace."""
    from .registry_transfer import TERMINAL_CLOSED, chat_of

    def held(store):
        return [seat for seat in store.all(c.Participation)
                if not seat.left_at and (chat_of(root, seat) or {}).get("terminal") == sid]

    with Store.open(root, "operator", timeout_s=0) as store:
        if not held(store):
            return
    if not _exited(hub, root, sid, row, session):
        return
    with Store.open(root, "operator", write=True, timeout_s=0) as store:
        for seat in held(store):
            store.add(c.Observation, "terminal closed", source="cli", at=c.timestamp(), external_id=seat.id, fact=TERMINAL_CLOSED)


def closed_launch(hub, root, sid, row, session):
    with Store.open(root, "operator", timeout_s=0) as store:
        items = [item for item in store.all(c.Item) if item.session_id == sid and candidate(item)]
        if len(items) != 1:
            return
        item = items[0]
        if store.get(c.Launch, item.launch_id).project != row.get("project"):
            return
    if not _gone(hub, root, item, session, row):
        return
    with Store.open(root, "operator", write=True, timeout_s=0) as store:
        if store.find(c.Item, item.id) == item and not store.needs_reconciliation(item):
            ended(store, item)


def closed(hub, root, sid, row, session):
    """Record an explicit close while the hub still serializes this terminal."""
    for record in (closed_launch, closed_seats):
        try:
            if Store.exists(root):
                record(hub, root, sid, row, session)
        except Exception:  # noqa: BLE001 — the terminal has already closed
            import logging
            logging.getLogger(__name__).warning("Could not record the closed terminal in AgentOps", exc_info=True)
