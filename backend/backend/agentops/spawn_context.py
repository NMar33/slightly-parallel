"""Validate a fork before starting it. Classify inheritance from the recipient's SP memory."""
from dataclasses import dataclass
from pathlib import Path

from .. import chatmarkup_core, chatmemory, chatstore, memberships, memory_lineage, memory_pack_engine, msgledger, termlib
from .. import hookshared, usagebackfill
from . import access, contract as c, reasons
from .store import refuse
from .spawn_terminal import Unavailable


@dataclass(frozen=True)
class Source:
    agent: str
    session: str
    command: str = ""
    cli: str = ""
    detail: str = ""


def subordinate(store, command, aid, session):
    team = command.team_id
    caller = access.member(store.view_store, store.actor, command.project)
    seats = [s for s in store.all(c.Participation) if not s.left_at]
    hubs = {h.id: h.manager_id for h in store.all(c.Hub) if h.team_id == team}
    leads = {s.hub_id for s in seats if s.agent_id == store.actor and s.hub_id in hubs
             and caller and s.session_ref == caller["session_ref"]}
    for seat in seats:
        if seat.agent_id != aid or seat.session_ref != session:
            continue
        parent = hubs.get(seat.hub_id)
        seen = set()
        while parent and parent not in seen:
            if parent in leads:
                return True
            seen.add(parent)
            parent = hubs.get(parent)
    return False


def permitted(store, command, aid):
    meta = access.member(store.view_store, aid, command.project)
    if (not meta or meta.get("helper") or meta.get("project") != command.project
            or meta.get("agent_id") != aid or not isinstance(meta.get("session_ref"), str)
            or (store.actor not in ("operator", aid)
                and not subordinate(store, command, aid, meta["session_ref"]))):
        refuse(c.ErrorCode.FORBIDDEN, "Context source unavailable")
    return meta


def native_parent(meta):
    """A native copy can have a parent even without an SP inheritance link."""
    path = usagebackfill.find_transcript(meta, meta["tool"], Path.home() / ".claude" / "projects",
                                         hookshared.codex_home())
    if not path or path.is_symlink():
        raise Unavailable("Cannot verify fork origin")
    if meta["tool"] == "codex":
        header = hookshared.codex_session_meta(path) or {}
        payload = header.get("payload") or {}
        if payload.get("id") != meta["session_ref"]:
            raise Unavailable("Cannot verify fork origin")
        return payload.get("forked_from_id") or payload.get("forked_from")
    probe = hookshared.claude_fork_parent(path, meta["session_ref"])
    if not probe or probe.problem or probe.native_sid != meta["session_ref"]:
        raise Unavailable("Cannot verify fork origin")
    return probe.parent_sid or None


def verify_origin(store, command, aid, meta, fork):
    """A CLI fork cannot filter earlier projects or inherited transcripts."""
    try:
        view, project = store.view_store, command.project
        folder = chatstore.folder(view.data_root, project, aid)
        doc = memory_lineage.read_lineage_strict(folder)
        ids = {aid}
        for entry in doc["inherited_from"]:
            ids.add(entry["chat"])
            ids.update(edge["to_chat"] for edge in entry["frozen_edges"])
        sources = {key: permitted(store, command, key) if key != aid else meta for key in ids}
        off = False
        if fork or store.actor != "operator":
            for key in sources:
                state = chatmarkup_core.resolve_chat_memory_state(
                    view.data_root, project=project, agent_id=key)["state"]
                if state == "off":
                    if store.actor != "operator":
                        refuse(c.ErrorCode.FORBIDDEN, reasons.text("memory_off_at_source"))
                    off = True
                elif state != "on":
                    refuse(c.ErrorCode.FORBIDDEN, "Context source unavailable")
        if not fork:
            return ""
        history, _ = memberships.read_ledger(view.data_root)
        if doc["suppressed_auto_forks"]:
            raise Unavailable("Cannot verify removed fork ancestors")
        if any(r["agent_id"] in ids and r["project"] not in ("", project) for r in history):
            raise Unavailable("Cannot share the complete fork history")
        sessions = {}
        for key in ids:
            member = memberships.agent_view(view, key, for_write=True)
            ancestor = sources[key]
            if (not member or member.home != project or set(member.members) != {project}
                    or set(member.origins) != {project} or not ancestor or ancestor.get("helper")
                    or ancestor.get("project") != project or ancestor.get("agent_id") != key):
                raise Unavailable("Cannot share the complete fork context in this project")
            if key != aid and ancestor.get("tool") == meta["tool"]:
                session = ancestor["session_ref"]
                if not termlib._SAFE_REF.fullmatch(session) or session in sessions:
                    raise Unavailable("Cannot verify the parent session")
                sessions[session] = ancestor
        parent = native_parent(meta)
        while parent is not None:
            if not parent or parent not in sessions:
                raise Unavailable("Cannot verify the parent of a native fork")
            parent = native_parent(sessions.pop(parent))
        return "Память SP не передана, скопирован чат средствами CLI" if off else "Скопирован чат средствами CLI"
    except (memberships.LedgerUnreadable, OSError, RuntimeError, AttributeError, ValueError, TypeError, KeyError) as exc:
        raise Unavailable("Cannot verify fork access") from exc


def resolve(store, cmd, spec):
    aid = spec.source_agent_id
    if spec.mode == "new":
        if aid:
            raise Unavailable("New cannot use a context source")
        return None
    if not msgledger.AGENT_RE.fullmatch(aid or ""):
        raise Unavailable("Invalid context source")
    meta = permitted(store, cmd, aid)
    session = meta["session_ref"]
    if spec.mode == "inherit":
        verify_origin(store, cmd, aid, meta, False)
        return Source(aid, session)
    if spec.model or spec.tier or spec.reasoning != "":
        raise Unavailable("Fork cannot guarantee an explicit model")
    cli = meta.get("tool")
    if not cli or (spec.cli and cli != spec.cli) or not termlib._SAFE_REF.fullmatch(session):
        raise Unavailable("Fork needs the original CLI and a valid source session")
    # open_agent starts in the already verified directory. Do not inject another cd.
    command = termlib.fork_command(cli, session, "")
    if not command:
        raise Unavailable("Unsupported fork for this CLI")
    detail = verify_origin(store, cmd, aid, meta, True)
    return Source(aid, session, command, cli, detail)


UNKNOWN = ("unknown", "Передача не подтверждена")
EMPTY = ("empty", "Передавать нечего")
DENIED = ("denied", "Память не передана. Нет доступа к источнику")
INHERITED = ("inherited", "Память унаследована")


def outcome(packet, source):
    """Count only evidence for this parent, never the recipient's own turns."""
    transfer = packet["meta"]["transfer"]
    for row in transfer["transferred"]:
        if row["chat_id"] == source and packet["packet"] and any(
                row.get(k, 0) > 0 for k in ("fragments", "tail_turns", "messages")):
            return INHERITED
    for row in transfer["not_transferred"]:
        if row["chat_id"] == source:
            return EMPTY if row["reason"] == memory_pack_engine.EMPTY_SOURCE else DENIED
    return UNKNOWN


def inherit(view, source, agent, item_id):
    root, project = view.data_root, agent.home
    try:
        before = access.member(view, source.agent, project)
        if not before or before.get("session_ref") != source.session:
            return DENIED
        for aid, who in ((source.agent, "источника"), (agent.agent_id, "получателя")):
            state = chatmarkup_core.resolve_chat_memory_state(root, project=project, agent_id=aid)["state"]
            if state == "off":
                return "denied", f"Память не передана. У {who} отключена память"
            if state != "on":
                return UNKNOWN
        folder = chatstore.folder(root, project, source.agent)
        if not (folder / "chat.md").is_file() or folder.is_symlink():
            return UNKNOWN
        cutoff = memory_lineage._max_completed_turn(folder)
        if not cutoff:
            return EMPTY
        link = memory_lineage.apply_inherit(
            root, self_agent_id=agent.agent_id, self_project=project, specs=[(source.agent, cutoff)],
            source="command", command_key="ops_spawn:" + item_id)
        if not (link.get("applied") or link.get("existing")):
            return UNKNOWN
        packet = chatmemory.assemble_memory_context(view, agent.agent_id, {
            "agent_id": agent.agent_id, "project": project, "target": {"kind": "chat"}, "entry_mode": "handover",
        })
        return outcome(packet, source.agent)
    except (chatmemory.ChatMemoryRefused, memory_lineage.LineageRefused) as exc:
        return DENIED if exc.status_code in (403, 422) else UNKNOWN
    except (OSError, ValueError, LookupError, RuntimeError, TypeError, memberships.Refused):
        return UNKNOWN
