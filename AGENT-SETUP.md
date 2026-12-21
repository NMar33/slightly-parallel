# Set up Slightly Parallel with your agent

Slightly Parallel (SP) is a local dashboard for work with coding agents.
It keeps chats, tasks and decisions together for each project.

**For the agent helping with setup.** Ask which project folder and which
agents the user wants to connect. Explain that SP will record conversations
in that folder. Run the steps you can on this computer. If a step needs a
click or a trust decision, guide the user through it and check the result
before moving on. Keep the app, its private data and the user's project
in three separate folders.

## 1. Check the computer

Use Linux, macOS or Windows. Check `git --version` and `python3 --version`
(on Windows, `py -3 --version` or `python --version`). You need
[Git](https://git-scm.com/downloads) and [Python](https://www.python.org/downloads/)
3.11 or later. Python 3.12 is a good choice. On Debian or Ubuntu, make sure
the matching venv package is installed (`python3-venv` for the system Python). After installing a missing
tool, reopen the shell and check again.

Make sure the chosen coding agent can already start and answer a message.
The browser dashboard works with the user's usual terminal. For SP's optional
desktop terminal, also check `node --version` (20 or later) and `npm --version`.
Install [Node.js with npm](https://nodejs.org/) if needed. Leave the terminal
off unless the user wants it. They can enable it in **Settings → Terminal**.

## 2. Start SP

If this file is in an SP installation with `sp.py`, use that folder.
If the user already has SP elsewhere, open that folder and check its status.
Skip the download in either case.
Otherwise, start in the parent folder where the user wants the app.

```sh
git clone https://github.com/NMar33/slightly-parallel.git
cd slightly-parallel
```

Check that the folder contains `sp.py`. If the download failed, check Git
and internet access. Leave any existing folder intact.

Run the commands for this computer from the app folder.

| Action | Linux or macOS | Windows PowerShell or Command Prompt |
| --- | --- | --- |
| Start in the background | `./sp.sh up` | `.\sp.cmd up` |
| Check the server | `./sp.sh status` | `.\sp.cmd status` |
| Follow the log | `./sp.sh logs` | `.\sp.cmd logs` |
| Stop the server when needed | `./sp.sh down` | `.\sp.cmd down` |

The first start downloads Python packages. Wait for **healthy** in the
status output. Open the address printed by `up`, normally
<http://127.0.0.1:8123>. Check that **Setup** opens. The example shop
is sample data. It does not confirm that the user's project is connected.

- If startup fails, read the last error in the log. Ctrl+C stops following
  the log. Fix the reported dependency or download error and start again.
- If the port is busy, check whether SP is already running. If another app
  owns the port, set `SP_PORT=8124` in the SP folder's `.env` file, preserving
  the other settings. Start again and use the new address.
- Keep SP on this computer's loopback address. It has no login screen.

## 3. Connect the project

1. In **Setup → Data folder**, check where SP will keep chats and tasks.
   The default is `~/.slightly-parallel` under the user's home folder.
   To use another private folder, choose it and click **Change**. Check
   the displayed path before continuing.
2. In **Setup → Integrate your projects**, enter a **Project code** such as
   `my-app` and the full **Project folder** path where the user starts
   the agent. Start with a lowercase letter and use lowercase letters, digits, hyphens
   or underscores. If the code is taken, check the existing project's path
   before choosing a new code.
3. Under **Files to write**, keep the SP section in `AGENTS.md` and select
   the tools the user wants. Clear the other tool options.

   | Tool | What to select or check |
   | --- | --- |
   | Claude Code | The `CLAUDE.md` link to `AGENTS.md` and **Claude Code hooks**. |
   | Codex | **Codex hooks**. When Codex asks, let the user review and trust the folder and hooks. |
   | OpenCode | **OpenCode plugin**. Check that the preview includes the plugin and `opencode.json`. |
   | Antigravity | **Antigravity CLI / IDE hooks**. Look for `.agents/hooks.json` and `.agents/mcp_config.json`. If the option is missing, this build lacks it. Use a release that lists Antigravity or choose another supported agent. |

4. Click **Preview**. Review the paths, instructions, hooks and the
   `slightly-parallel` MCP connection with the user. MCP lets the agent
   use SP tools. Check any changes outside the project too. With the
   user's approval, click **Integrate**. Find the project under
   **Integrated projects** and check the selected tools. If a file could
   not be written, check its path and permissions, then preview again.

## 4. Prove that the connection works

Start a **new chat** in the exact project folder with each selected tool.
Have the user approve the SP connection if prompted. Ask them to send
`#sp` as a message in that chat.

- In Claude Code, look for a first-turn line like
  `[slightly-parallel] project my-app · your agent_id is …`.
  Other tools may hide this line.
- Check that the agent returns an SP checkup for the right project.
  A warning about a missing backup can appear on a fresh install.
- In the dashboard, select the project and open **Chats**. Find the
  new message and the reply. Confirm both before reporting success.

**No chat?** Check the folder and the selected tool in Setup. Review any
pending trust prompts, restart the agent in that folder and try a new chat.
For older Claude Code or Codex sessions, check **Integrated projects**
for **Import N sessions**. Review the list before importing. Imported
commands do not run again.

**Chat appears but SP tools are missing?** Check that the agent has the
`slightly-parallel` MCP server enabled. If the app moved or the port changed,
preview and repeat integration, then restart the agent. If the agent reports
“no captured session”, check the folder and hooks again.

## 5. Try a first task

Let the user choose what to save. Send one message at a time in the
connected agent chat. Try `#help` first for a list of commands. The other examples save real data.

| Message from the user | Where to check |
| --- | --- |
| `#task Add a print button` | **Kanban → From agents** holds the task for later. |
| `#now Check the print layout` | **Kanban → Doing** shows the task the agent starts now. |
| `#decision Use A4 as the default paper size` | **Decisions** records the choice. |
| `#vision Let customers print receipts offline` | **Visions** keeps the idea. |
| `#rule Ask before changing paper size` | **Rules** keeps the instruction. |
| `#problem The footer overlaps the total` | **Problems** lists the issue. |
| `#help` | The agent lists commands in the chat. |

Finish by telling the user the dashboard address, the project code, where
the data lives and which agents you verified. If a check failed, name the
step and the next action.
