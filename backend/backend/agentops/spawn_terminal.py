"""Terminal and message adapters for Spawn. The prompt contains no assignment."""
from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

from fastapi import HTTPException

from .. import app_settings, hookshared, memberships, msgdeliver, msgledger, tablink, termlib
from . import brief_delivery, reasons, spawn_mcp
from .contract import Agent

IDENTITY_TIMEOUT_S = 30
IDENTITY_POLL_S = 0.5
SEARCH_EVERY_S = 60


class Unavailable(Exception):
    """The adapter can prove no CLI was started."""


class MissingExecutable(Unavailable):
    """The selected CLI is not here now. It can come back after an update, and a retry can take another."""


class Unconfirmed(Exception):
    """The session may exist. Retrying must not open a second terminal."""


#: The levels each CLI takes for one launch: the known ones without those it refuses. OpenCode has no such option.
EFFORTS = {
    "claude-code": hookshared.EFFORTS - {"none", "minimal", "ultra"},
    "codex": hookshared.EFFORTS - {"none", "minimal"},
    "antigravity": hookshared.EFFORTS - {"minimal", "ultra"},
}


def check_options(model: str, reasoning: str | int | bool, cli: str = "") -> None:
    valid_reasoning = reasoning == "" or (
        type(reasoning) is str and reasoning in EFFORTS.get(cli, ())
    )
    if not valid_reasoning or (model and not app_settings.MODEL_NAME.fullmatch(model)):
        raise Unavailable("Unsupported model or reasoning option")


def launchable(cli: str) -> bool:
    """The one rule for what this computer can launch."""
    return cli in termlib.TOOL_EXECUTABLE and bool(shutil.which(termlib.TOOL_EXECUTABLE[cli]))


class Found:
    """What the last search of PATH found, and the search that goes on now."""

    def __init__(self) -> None:
        self.at, self.clis = float("-inf"), tuple(termlib.TOOL_EXECUTABLE)
        self.searching: threading.Thread | None = None

    def search(self) -> None:
        self.clis = tuple(filter(launchable, termlib.TOOL_EXECUTABLE))
        self.at = time.monotonic()


_found, _found_lock = Found(), threading.Lock()


def clis() -> list[str]:
    """What a launch accepts here, for the page's choice: every known CLI until the first search ends. The page
    never searches itself. On Windows that is some 3000 file calls, each waiting its turn beside a busy server.
    A launch looks again for itself."""
    with _found_lock:
        if time.monotonic() - _found.at > SEARCH_EVERY_S and not (_found.searching and _found.searching.is_alive()):
            _found.searching = threading.Thread(target=_found.search, name="sp-agentops-clis", daemon=True)
            _found.searching.start()
    return list(_found.clis)


class Terminal:
    def __init__(self, view_store, hub, api_url=None):
        self.api_url = api_url
        self.view_store = view_store
        self.root = Path(view_store.data_root)
        self.hub = hub

    def check(self, cli: str, model: str, reasoning: str | int | bool) -> None:
        if cli in termlib.TOOL_EXECUTABLE:
            check_options(model, reasoning, cli)
        if not launchable(cli):
            raise MissingExecutable(reasons.text("cli_unavailable"))

    def open(self, sid: str, project: str, name: str, directory: Path, cli: str, model: str,
             reasoning: str | int | bool = "") -> None:
        effort = reasoning if isinstance(reasoning, str) else ""
        self._start(sid, project, name, directory,
                    termlib.start_command(cli, None, model=model, reasoning=effort, launch_sid=sid))

    def start(self, sid: str, project: str, name: str, directory: Path, command: str) -> None:
        # Fork runs in the already confirmed folder, without another shell cd.
        prompt = termlib.quote_for(termlib.command_family(), hookshared.spawn_prompt(sid))
        self._start(sid, project, name, directory, command + " " + prompt)

    def _start(self, sid, project, name, directory, command):
        try:
            command, config = spawn_mcp.command_for(self.root, project, directory, command, self.api_url)
        except OSError as exc:
            raise Unavailable(reasons.text("cli_unavailable")) from exc
        try:
            self.hub.open_agent(self.root, self.view_store, sid, project, name,
                                termlib.confirm_folder(str(directory)), command,
                                **({"opencode_config": config} if config else {}))
        except HTTPException as exc:
            if exc.status_code == 429 and termlib.get(self.root, sid) is None:
                raise Unavailable("Terminal limit reached") from exc
            raise

    def identify(self, sid: str, project: str, cli: str, *, wait: bool = True) -> Agent:
        # Read the hub's settled capture links, never the label or remembered agent.
        until = time.monotonic() + IDENTITY_TIMEOUT_S
        while True:
            row = self.hub.listed(self.root, sid, fresh_links=True)
            if row.get("startup_question") == "trust":
                raise Unconfirmed(reasons.text("cli_asks_trust", cli=hookshared.TOOL_LABELS[cli]))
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
            if not wait or time.monotonic() >= until:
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
        return row["id"], brief_delivery.received(current)
