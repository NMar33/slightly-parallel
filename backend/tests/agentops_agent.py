"""An identified chat that runs the server's AgentOps commands as such.

The MCP tools are ``team_*`` and ``message`` now. The page's commands stay under them, and what an agent may do
there is still theirs to decide. These tests ask them directly, with the identity the translator would stamp."""
from uuid import uuid4

from fastapi import HTTPException

from backend import mcp, mcp_args
from backend.agentops import commands, spawn


class AgentOps(mcp.Translator):
    def call(self, name, args):
        if not name.startswith("ops_"):
            return super().call(name, args)
        if stamped := sorted(mcp_args.STAMPED & args.keys()):
            raise mcp.ApiError(mcp_args.stamped_refusal(stamped))
        who, app = self.identity(), self.api.c.app
        view, hub = app.state.store, app.state.terminal_hub
        body = {"request_id": uuid4().hex, "project": who["project"], **args, "session_id": who["session_id"]}
        try:
            if name == "ops_read":
                return commands.read_own(view, who["agent_id"], body)
            if name == "ops_spawn":
                commands.admit(view.data_root, name, body)
                body.pop("session_id")
                return spawn.run(view, who["agent_id"], body, hub=hub, api_url="http://127.0.0.1:8123")
            return commands.run(view, who["agent_id"], name, body, hub=hub)
        except HTTPException as exc:
            detail = exc.detail
            if isinstance(detail, dict):
                owner = f" (owner_id: {detail['owner_id']})" if detail.get("owner_id") else ""
                detail = f"{detail.get('detail') or detail['reason']}{owner}"
            raise mcp.ApiError(f"{exc.status_code}: {detail}", exc.status_code) from exc
