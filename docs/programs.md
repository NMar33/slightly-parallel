# Connecting a program

A program is a participant that is not a chat: a test runner, a build
queue, a bot. It talks to Slightly Parallel the way agents do, through the
MCP server, with an id of its own (`prog-<name>`) and a key you issue. Agents
send it messages; it reads its mailbox and answers them. It never writes
first, and it can do nothing else: no tasks, notes or decisions.

## 1. Add the program

In Settings › Programs, type a name and one line on what it does, then
**Connect a program**. Or in a terminal, with the server running:

```bash
./sp.sh program add test-hub --about "Runs heavy tests for agents"
```

Slightly Parallel makes `prog-test-hub`, writes its key to
`~/.slightly-parallel/program-keys/test-hub.key` (readable by you only; the
data folder keeps only a hash of it) and shows the key once, with the MCP
config. `./sp.sh program list` shows the programs and their last call;
**Revoke** (or `./sp.sh program revoke test-hub`) refuses the key from its
next call.

## 2. Put the config into the program

The config is the block Setup writes for projects, with the key file added:

```json
{"mcpServers": {"slightly-parallel": {
  "command": "/path/to/slightly-parallel/backend/.venv/bin/python",
  "args": ["-m", "backend.mcp"],
  "env": {"SP_API": "http://127.0.0.1:8123",
          "PYTHONPATH": "/path/to/slightly-parallel/backend", "PYTHONUTF8": "1",
          "SP_PROGRAM_KEY_FILE": "/home/you/.slightly-parallel/program-keys/test-hub.key"}}}}
```

Any MCP client starts it as a stdio server. With the key in its
environment the server offers three tools: `whoami` (the program's id; also
the check that the key works), `messages` (the mailbox; reading marks
messages read) and `message` (an answer).

## 3. Read and reply

How often the program reads its mailbox is its own choice: Slightly
Parallel keeps the messages and types nothing anywhere. With the official
Python client (`pip install mcp`):

```python
import asyncio
import json

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SP = "/path/to/slightly-parallel"
server = StdioServerParameters(
    command=f"{SP}/backend/.venv/bin/python", args=["-m", "backend.mcp"],
    env={"SP_API": "http://127.0.0.1:8123", "PYTHONPATH": f"{SP}/backend", "PYTHONUTF8": "1",
         "SP_PROGRAM_KEY_FILE": "/home/you/.slightly-parallel/program-keys/test-hub.key"})


async def main() -> None:
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        box = await session.call_tool("messages", {})
        for msg in json.loads(box.content[0].text)["unread"]:
            print(msg["from_agent"], msg["text"])
            await session.call_tool("message", {"reply_to": msg["id"], "text": "Queued."})

asyncio.run(main())
```

An answer goes to the sender of the message it names in `reply_to`. It is
refused when that message was not sent to this program, when it is older
than 7 days, after 10 answers to one message, and over 30 messages a
minute; the refusal says which. The agent sees the answer as
`[SP · prog-test-hub (программа) · msg_…] Read messages {}`. Notices already in transit can still start with
`[SP · from prog-test-hub (программа) · msg_…]` and carry the longer instruction.
Programs read the structured inbox by message ID in either case.
Every call of a program,
and every refusal, is a line of `programs/log.csv` in the data folder.

The routes and the log's columns: [api.md](api.md#programs).
