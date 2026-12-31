"""One PTY per mirrored terminal. Serialize ownership changes with writes and resizes."""
import asyncio
import json
import threading
import time
from collections import deque
from contextlib import suppress
from functools import partial
from itertools import count
from pathlib import Path

from anyio import to_thread
from fastapi import HTTPException, WebSocketDisconnect

from .. import app_settings, chatstore, file_safety, hookshared, memberships, memory_index, tablink, termlib
from ..terminal_pty import _size
from . import contract as c, mode
from .freeze import freeze as freeze, replacing as active_replacement

MEMBERSHIP_POLL_S = 0.5
CHANGES_KEPT = 256
EVERY_VIEW, REGISTRY_ROW = "every view", "registry row"
UNKNOWN_ROW = object()


def member(store, aid, project):
    try:
        if not mode.team_enabled(store.data_root):
            return False
        current = memberships.current(store)
        if current.skips.get("unreadable") or project not in current.members(aid):
            return False
        # A move reaches the watcher before the debounced store rebuild.
        origins = current.origins(aid)
        return not origins or set(origins) == {
            code for code, _, _ in memberships.chats_on_disk(store.data_root, aid)
        }
    except (OSError, ValueError, RuntimeError, memberships.LedgerUnreadable):
        return False


def registry_row(root, sid):
    """The terminal's own row. When it was last looked at says nothing about who holds it."""
    row = termlib.get(root, sid)
    return row and {key: value for key, value in row.items() if key != "last_opened"}


def chat_facts(path):
    """What a chat's meta.json says beside its turns: who it is, whose, and in which tab."""
    meta = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("not a chat's meta.json")
    return {key: value for key, value in meta.items() if key not in hookshared.META_TURN_FIELDS}


def tab_is_recorded(agent, meta):
    """The chat's own words name its tab, and nothing else decides it. For Codex and for a tab found by its
    screen the programs that run now decide too (``tablink.recorded_tab_holds``), and no file tells of them.
    Whatever is not known here counts as such: a new program or a new way to find a tab is looked into."""
    return (meta.get("tool") in termlib.TOOL_EXECUTABLE and not meta.get("terminal_by")
            and tablink.believes_recorded_tab(meta, agent or ""))


def facts_of(root, agent):
    """``chat_facts`` of each folder of the agent, by project folder, and each file's stamp after it was
    read. No facts when one cannot be read now: that alone says nothing about who holds the terminal.
    None either unless the tab is recorded: each write of such a chat is looked into."""
    folders = dict(chatstore.folders_of(root, agent, has="meta.json")) if agent else {}
    try:
        facts = {project: chat_facts(folder / "meta.json") for project, folder in folders.items()}
        stamps = [file_safety.file_stamp(folder / "meta.json", include_ctime=True) for folder in folders.values()]
    except (OSError, ValueError):
        return {}, []
    return (facts, stamps) if all(tab_is_recorded(agent, meta) for meta in facts.values()) else ({}, [])


class StaleInput(Exception):
    """Focus changed while a worker was waiting for terminal readiness."""


class Mirrors:
    def __init__(self, hub, limit, workers=None):
        self.hub = hub
        hub.mirrors = self
        self.limit = limit
        self.workers = workers      # the terminal's own: pages that hold every HTTP worker do not delay a view
        self.legacy = {}
        self.rooms = {}
        self.views = set()
        self.generation = count(1)
        self.handlers = []
        self.change = 0
        self.changes = deque(maxlen=CHANGES_KEPT)      # what each change was: EVERY_VIEW, REGISTRY_ROW or a meta.json
        self.changes_lock = threading.Lock()
        self.looks = count(1)
        self.look_lock = threading.Lock()
        self.looked = (0, None, {})      # when the last look at the terminals began, where, and who it saw in each

    def holder(self, root, sid):
        """Who holds the terminal by a look at them all that began after this was asked. One change makes every
        open view ask: they share the look instead of each walking all the terminals and chats."""
        asked = next(self.looks)
        with self.look_lock:
            if self.looked[0] < asked or self.looked[1] != root:
                began = next(self.looks)
                rows = self.hub.listing(root, fresh_links=True)
                self.looked = began, root, {row["id"]: row.get("agent_id") for row in rows}
            return self.looked[2].get(sid)

    def subscribe(self, app):
        root = app.state.store.data_root
        self.store = app.state.store
        self.index = memory_index.access_index(root)
        self.ledger = memberships.ledger(root).name
        self.handlers = [watcher._handler for watcher in app.state.watchers]
        for handler in self.handlers:
            handler.terminal_views = partial(self.changed, handler)
        self.hub.mirror_listing = self.listed

    def unsubscribe(self):
        for handler in self.handlers:
            handler.terminal_views = None
        self.handlers = []
        self.hub.mirror_listing = None

    def changed(self, handler, event):
        """Watch thread: mark the bindings dirty. No reads or memory invalidation."""
        for path in (event.src_path, getattr(event, "dest_path", "")):
            if not path:
                continue
            # _inside with a root also resolves symlinks. The watcher already scoped the event.
            parts = handler._inside(path, None)[len(handler._root.parts):]
            if not parts:
                continue
            if parts == (termlib.FOLDER, termlib.REGISTRY):
                what = REGISTRY_ROW
            elif parts[-1] in (self.ledger, app_settings.SETTINGS_FILENAME) or (
                    parts[0] == chatstore.PROJECTS and event.is_directory
                    and event.event_type in ("deleted", "moved") and len(parts) <= 4):
                what = EVERY_VIEW
            elif (parts[0] == chatstore.PROJECTS and len(parts) >= 3
                    and parts[-3] == chatstore.CHATS and parts[-1] == "meta.json"):
                what = EVERY_VIEW if event.event_type == "deleted" else str(path)
            else:
                continue
            with self.changes_lock:
                self.changes.append(what)
                self.change += 1

    def unrelated(self, since, until, root, sid, agent, row, facts):
        """Whether no change after ``since`` can alter who holds this terminal: its registry row
        is the same, its chat says the same beside its turns, and no other chat names it."""
        with self.changes_lock:
            missed = self.change - since
            if missed > len(self.changes):
                return False
            news = list(self.changes)[len(self.changes) - missed:][:until - since]
        for what in set(news):
            if what == EVERY_VIEW or (what == REGISTRY_ROW and registry_row(root, sid) != row):
                return False
            if what != REGISTRY_ROW:
                try:
                    if Path(what).parent.name == agent:
                        # By folder: the watcher may spell the path of the data folder in another way.
                        if chat_facts(what) != facts.get(chatstore.project_folder_of(Path(what).parent)):
                            return False
                    elif sid in Path(what).read_text(encoding="utf-8"):
                        return False
                except (OSError, ValueError):
                    return False
        return True

    def listed(self, sid, agent):
        room = self.rooms.get(sid)
        if room and room.agent and room.agent != agent:
            room.invalid = True

    async def serve(self, socket, sid, stream):
        query = socket.query_params
        if active_replacement(socket.app.state.settings.data_root, sid):
            await socket.close(code=1011, reason="replacement in progress")
            return
        if "view_id" not in query:
            if sid in self.rooms:
                await socket.close(code=4410, reason="terminal view unavailable")
                return
            self.legacy[sid] = self.legacy.get(sid, 0) + 1
            try:
                await stream(socket, sid)
            finally:
                self.legacy[sid] -= 1
                if not self.legacy[sid]:
                    del self.legacy[sid]
            return
        view = c.View(id=query["view_id"], session_id=sid, project=query.get("project", ""),
                      window_id=query.get("window_id", ""), team_id=query.get("team_id"),
                      source_view_id=query.get("source_view_id"))
        store = socket.app.state.store
        if (not view.id or not view.project or not view.window_id or view.id in self.views
                or len(self.views) >= self.limit or sid in self.legacy
                or (self.views and self.store is not store)
                or not mode.team_enabled(store.data_root)):
            await socket.close(code=4410, reason="terminal view unavailable")
            return
        if not self.views:
            self.subscribe(socket.app)
        room = self.rooms.setdefault(sid, Room(self))
        self.views.add(view.id)
        room.connections += 1
        peer = Peer(room, socket, view)
        try:
            await peer.acquire()
            await peer.require(force=True)
            room.agent = peer.agent
            await stream(peer, sid)
        except WebSocketDisconnect:
            pass
        finally:
            self.views.discard(view.id)
            if not self.views:
                self.unsubscribe()
            room.connections -= 1
            if not room.connections:
                del self.rooms[sid]
            admitted = peer in room.peers
            room.peers.discard(peer)
            try:
                if room.owner is peer:
                    await room.change(None)
                elif admitted and room.peers:
                    await room.broadcast()
            finally:
                peer.release()


class Room:
    def __init__(self, service):
        self.service = service
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self.peers = set()
        self.invalid = False
        self.connections = 0
        self.agent = self.owner = self.shared = None
        self.generation = 0
        self.size = (100, 30)
        self.ready = asyncio.Event()

    async def change(self, owner):
        self.owner = owner
        for peer in list(self.peers):
            if peer is not owner:
                peer.stamp = None
        self.generation = next(self.service.generation)
        await self.broadcast()

    async def broadcast(self, replacing=None):
        cols, rows = self.size
        event = dict(type="owner", view_id=self.owner.view.id if self.owner else None,
                     generation=self.generation, cols=cols, rows=rows)
        if replacing is not None or self.peers:
            peer = next(iter(self.peers), None)
            if replacing is not None:
                event["replacing"] = replacing
            elif peer and active_replacement(peer.store.data_root, peer.view.session_id):
                event["replacing"] = True
        for peer in list(self.peers):
            with suppress(WebSocketDisconnect, RuntimeError, OSError):
                await peer.send_json(event)


class Peer:
    def __init__(self, room, socket, view):
        self.room, self.socket, self.view = room, socket, view
        self.app, self.query_params = socket.app, socket.query_params
        self.locked = self.closed = False
        self.input_generation = None
        self.redraw = None
        self.agent = None
        self.stamp = None
        self.row = None
        self.facts = {}
        self.store = self.app.state.store

    def revision(self):
        service = self.room.service
        return service.change, service.index.known_access_epoch()

    def valid(self):
        return (not self.closed and not self.room.invalid and self.store is self.app.state.store
                and self.stamp == self.revision())

    def allowed(self):
        return not self.closed and member(self.app.state.store, self.agent, self.view.project)

    def unrelated(self, since, now):
        """Every change between two revisions was about other terminals."""
        return (since is not None and self.agent is not None and since[1] == now[1]
                and self.room.service.unrelated(since[0], now[0], self.store.data_root,
                                                self.view.session_id, self.agent, self.row, self.facts))

    def current(self, *, force=False):
        if self.closed or self.room.invalid or self.app.state.store is not self.store:
            return False
        try:
            while True:
                stamp = self.revision()
                if force or not self.unrelated(self.stamp, stamp):
                    root, known, began = self.store.data_root, self.agent, time.time()
                    row = registry_row(root, self.view.session_id)
                    _, before = facts_of(root, known)
                    if not self.check():
                        return False
                    # The check saw these facts when nobody wrote the chat from before it until now.
                    # Else none are known, and the chat's next write is related.
                    facts, stamps = facts_of(root, self.agent)
                    seen = stamps == before if known else all(
                        stamp[1] / 1e9 + file_safety.STAMP_SETTLED_S < began for stamp in stamps)
                    self.facts = facts if seen else {}
                    # The check may have read a row that is already put back: no
                    # row is known then, and the next registry write is related.
                    self.row = row if registry_row(root, self.view.session_id) == row else UNKNOWN_ROW
                if self.closed or self.room.invalid or self.app.state.store is not self.store:
                    return False
                now = self.revision()
                if stamp == now or self.unrelated(stamp, now):
                    self.stamp = now
                    return True
        except (HTTPException, OSError, ValueError, RuntimeError):
            return False

    def check(self):
        agent = self.room.service.holder(self.app.state.store.data_root, self.view.session_id)
        if not agent or self.agent not in (None, agent) or self.room.agent not in (None, agent):
            return False
        self.agent = agent
        return self.allowed()

    def guarded(self, write):
        return partial(self._write, write)

    def _write(self, write, data):
        if not self.valid() and not self.current():
            raise WebSocketDisconnect(4403)
        if self.room.owner is not self or self.room.generation != self.input_generation:
            raise StaleInput
        return write(data)

    async def acquire(self):
        await self.room.lock.acquire()
        self.locked = True

    def release(self):
        if self.locked:
            self.locked = False
            self.room.lock.release()

    def attach(self, root, sid, cols, rows, socket):
        hub = self.room.service.hub
        if self.room.shared:
            row, key, session = self.room.shared
            self.redraw = session.pid
            return row, key, session, False, ""
        if (termlib.get(root, sid) or {}).get("backend") == "tmux":
            size = termlib.pane_pos(root, sid)
            cols, rows = size["cols"], size["rows"]
            if min(cols, rows) <= 0:
                raise RuntimeError("terminal size unavailable")
        elif self.room.peers:
            cols, rows = self.room.size
        else:
            size = hub.plain_size(sid)
            if size:
                cols, rows = size["cols"], size["rows"]
        self.room.size = _size(cols, rows)
        result = hub.attach(root, sid, cols, rows, socket)
        if result[0].get("backend") == "tmux":
            self.room.shared = result[:3]
        return result

    def detach(self, key, session, socket, *, in_tmux):
        if in_tmux:
            session.subscribers.discard(socket)
            if session.subscribers:
                return
            self.room.shared = None
        self.room.service.hub.detach(key, session, socket, in_tmux=in_tmux)

    async def close(self, code=1000, reason=""):
        if not self.closed:
            self.closed = True
            with suppress(RuntimeError, OSError):
                await self.socket.close(code=code, reason=reason)

    async def require(self, *, force=False):
        while force or not self.valid():
            if not await to_thread.run_sync(partial(self.current, force=force), limiter=self.room.service.workers):
                await self.close(4403, "membership required")
                raise WebSocketDisconnect(4403)
            force = False

    async def send_bytes(self, data):
        await self.require()
        await self.socket.send_bytes(data)

    async def send_json(self, data):
        await self.require()
        # A peer may have left during the access check.
        if data.get("type") == "owner":
            data = data | {"view_count": len(self.room.peers)}
        await self.socket.send_json(data)

    def refresh_client(self):
        root = self.store.data_root
        clients = termlib.tmux_read(root, "list-clients", "-t", termlib.PREFIX + self.view.session_id,
                                    "-F", "#{client_pid} #{client_tty}")
        for line in clients.stdout.splitlines():
            pid, _, tty = line.partition(" ")
            if pid == str(self.redraw) and tty.startswith("/dev/"):
                return termlib.tmux_read(root, "refresh-client", "-t", tty).returncode == 0
        return False

    async def receive(self):
        room = self.room
        if self not in room.peers:
            if self.redraw and not await to_thread.run_sync(self.refresh_client, limiter=self.room.service.workers):
                await self.close(1011, "terminal redraw unavailable")
                raise WebSocketDisconnect(1011)
            room.peers.add(self)
            await room.broadcast()
        while True:
            # A resize is serialized. An input releases the lock before waiting for the worker.
            self.release()
            try:
                frame = await asyncio.wait_for(self.socket.receive(), MEMBERSHIP_POLL_S)
            except TimeoutError:
                await self.require(force=not room.service.handlers)
                continue
            await self.acquire()
            if frame["type"] == "websocket.disconnect":
                return frame
            await self.require()
            try:
                data = json.loads(frame.get("text") or "")
            except (ValueError, RecursionError):
                continue
            if not isinstance(data, dict):
                continue
            kind = data.get("type")
            if kind != "focus":
                if (room.owner is not self or type(data.get("generation")) is not int
                        or data["generation"] != room.generation):
                    continue
                if kind == "input" and isinstance(data.get("data"), str):
                    self.input_generation = room.generation
                    self.release()
                    return frame
                if kind == "blur":
                    await room.change(None)
                if kind != "resize":
                    continue
            cols, rows = data.get("cols"), data.get("rows")
            if type(cols) is not int or type(rows) is not int or min(cols, rows) <= 0:
                continue
            room.size = _size(cols, rows)
            if kind == "focus":
                await self.require(force=True)
                await room.change(self)
            else:
                await room.broadcast()
            await self.require()
            return {"text": json.dumps(dict(type="resize", cols=cols, rows=rows))}
