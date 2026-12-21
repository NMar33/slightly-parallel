"""Terminal and message adapters for Spawn. The prompt contains no assignment."""
from __future__ import annotations

import shutil
import time
from pathlib import Path

from fastapi import HTTPException

from .. import app_settings, memberships, msgdeliver, msgledger, tablink, termlib
from .contract import Agent

IDENTITY_TIMEOUT_S = 30
IDENTITY_POLL_S = 0.5


class Unavailable(Exception):
    """The adapter can prove no CLI was started."""


class Unconfirmed(Exception):
    """The session may exist. Retrying must not open a second terminal."""


def check_options(model: str, reasoning: str | int | bool) -> None:
    if reasoning != "" or (model and not app_settings.MODEL_NAME.fullmatch(model)):
        raise Unavailable("Unsupported model or reasoning option")


class Terminal:
    def __init__(self, view_store, hub):
        self.view_store = view_store
        self.root = Path(view_store.data_root)
        self.hub = hub

    def check(self, cli: str, model: str, reasoning: str | int | bool) -> None:
        if cli not in termlib.TOOL_EXECUTABLE or not shutil.which(termlib.TOOL_EXECUTABLE[cli]):
            raise Unavailable("CLI unavailable")
        check_options(model, reasoning)

    def open(self, sid: str, project: str, name: str, directory: Path, cli: str, model: str) -> None:
        self.start(sid, project, name, directory, termlib.start_command(cli, None, model=model))

    def start(self, sid: str, project: str, name: str, directory: Path, command: str) -> None:
        try:
            self.hub.open_agent(self.root, self.view_store, sid, project, name,
                                termlib.confirm_folder(str(directory)), command)
        except HTTPException as exc:
            if exc.status_code == 429 and termlib.get(self.root, sid) is None:
                raise Unavailable("Terminal limit reached") from exc
            raise

    def identify(self, sid: str, project: str, cli: str) -> Agent:
        # Read the hub's settled capture links, never the label or remembered agent.
        until = time.monotonic() + IDENTITY_TIMEOUT_S
        while True:
            row = self.hub.listed(self.root, sid, fresh_links=True)
            if row.get("startup_question") or row.get("agent_permission"):
                raise Unconfirmed("Open this terminal to answer the CLI prompt, then reconcile the existing session")
            if row.get("state") in ("ended", "asleep") or row.get("agent_error"):
                raise Unconfirmed("CLI stopped or failed")
            aid = row.get("agent_id")
            if aid and row.get("state") in ("working", "waiting", "running"):
                meta = tablink.chat_meta(self.root, aid) or {}
                if (meta.get("tool") == cli and meta.get("session_ref") and not meta.get("helper")
                        and meta.get("terminal") == sid and meta.get("project") == project
                        and meta.get("agent_id") == aid):
                    return Agent(agent_id=aid, session_ref=meta["session_ref"], home=project)
            if time.monotonic() >= until:
                raise Unconfirmed("No confirmed SP identity")
            time.sleep(IDENTITY_POLL_S)

    def confirm(self, agent: Agent, sid: str) -> None:
        row = self.hub.listed(self.root, sid, fresh_links=True)
        meta = tablink.chat_meta(self.root, agent.agent_id) or {}
        view = memberships.agent_view(self.view_store, agent.agent_id, for_write=True)
        if (row.get("state") not in ("working", "waiting", "running") or row.get("agent_error")
                or row.get("startup_question") or row.get("agent_permission") or meta.get("helper")
                or meta.get("agent_id") != agent.agent_id or meta.get("project") != agent.home
                or row.get("agent_id") != agent.agent_id or meta.get("session_ref") != agent.session_ref
                or meta.get("terminal") != sid or not view or view.home != agent.home or agent.home not in view.members):
            raise Unconfirmed("Session or project membership changed")

    def brief(self, actor: str, agent: Agent, item_id: str, text: str) -> tuple[str, bool]:
        row = msgledger.add(self.root, project=agent.home, from_agent=actor, to_agent=agent.agent_id,
                            text=text, return_key="ops_spawn:" + item_id)
        msgdeliver.try_delivery(self.root, row["id"])
        current = msgledger.find(self.root, row["id"]) or {}
        return row["id"], bool(current.get("landed_at") or current.get("read_at")
                               or current.get("delivered_via") in ("hook", "stop"))
