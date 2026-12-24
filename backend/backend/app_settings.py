"""Operator settings: schema, defaults, load and save.

One declarative schema drives everything: the ``/api/settings`` payload, the
Settings page (which renders generically from it), validation, and the
defaults. Values persist as ``settings.json`` at the data root, so they ride
along with the data and are readable by the standalone capture core
``scripts/hooks/capture.py`` (which keeps its own copy of the defaults —
stdlib-only, it cannot import this module).

Adding a setting = adding one ``SettingSpec`` below (plus honoring it at the
point of use). The page needs no change.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import chatmarkup_core, hookshared
from . import logbook, msgledger, pingstate
from .file_safety import (
    DATA_BACKUP_FOLDER,
    GIT_BACKUP_FOLDER,
    chosen_folder,
    lock_path,
    safe_read_json,
    store_folder,
)
from .hookshared import StrictSettingsResult, lock_file

try:
    import fcntl
except ImportError:   # Windows
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger("sp.settings")
_SETTINGS_WRITE_LOCK = threading.Lock()

MESSAGE_CSV = "storage.message_csv"
MESSAGE_CSV_MB = "storage.message_csv_limit_mb"
MESSAGE_DB_MB = "storage.message_db_limit_mb"
MESSAGE_PROTECTED_DAYS = "storage.message_protected_workdays"
SERVER_LOG_KEEP_DAYS = "storage.server_log_days"
SERVER_LOG_MAX_MB = "storage.server_log_max_mb"
SETTINGS_FILENAME = "settings.json"
DRAFT_IDLE_DEFAULT_SECONDS = 60
DRAFT_FORCE_DEFAULT_MINUTES = 45
TERMINAL_SESSION_LIMIT = "terminal.max_sessions"
DEFAULT_TERMINAL_SESSIONS = 32
MAX_TERMINAL_SESSIONS = 256
DEFAULT_TERMINAL_FONT_SIZE_PX = 19
#: frontend/src/features/terminal/schemes.ts names the same one (a test there checks).
DEFAULT_TERMINAL_SCHEME = "sp-graphite"
RESOURCE_YELLOW = "terminal.resource_yellow"
RESOURCE_RED = "terminal.resource_red"


@dataclass(frozen=True)
class SettingSpec:
    key: str            # dotted path, e.g. "agent.contract_refresh_turns"
    label: str
    description: str
    type: str           # "int" | "float" | "bool" | "choice" | "text"
    default: Any
    group: str
    unit: str = ""
    minimum: int | float | None = None
    maximum: int | float | None = None
    options: tuple[str, ...] = ()   # for type == "choice"
    # A choice whose options are suggestions: any one-word name is accepted
    # too (a model the operator types, such as claude-opus-5-5).
    free: bool = False


SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="ping.interval_minutes",
        label="Keep-alive interval",
        description="Minutes after an enrolled agent finishes its answer before a keep-alive is due.",
        type="int", default=pingstate.DEFAULT_INTERVAL_MINUTES, group="Keep-alive", unit="min",
        minimum=pingstate.INTERVAL_MINIMUM,
    ),
    SettingSpec(
        key="ping.quiet_hours",
        label="Keep-alive quiet hours",
        description="Local time, HH:MM-HH:MM. Leave blank to send keep-alives around the clock.",
        type="text", default=pingstate.QUIET_HOURS_DEFAULT, group="Keep-alive",
    ),
    SettingSpec(
        key=MESSAGE_CSV, label="Keep a CSV copy of messages",
        description="Append completed messages to a CSV file for each project daily and on shutdown.",
        type="bool", default=True, group="Storage",
    ),
    SettingSpec(
        key=MESSAGE_CSV_MB, label="Message CSV limit per project",
        description="Remove the oldest messages from each CSV copy above this size. Use 0 for unlimited.",
        type="int", default=50, group="Storage", unit="MB", minimum=0,
    ),
    SettingSpec(
        key=MESSAGE_DB_MB, label="Message database limit",
        description="Old messages removed above this limit are permanently deleted. Their text survives only while the CSV copy retains it.",
        type="int", default=100, group="Storage", unit="MB", minimum=1,
    ),
    SettingSpec(
        key=MESSAGE_PROTECTED_DAYS, label="Protected working days after reading",
        description="A working day counts when the system sends at least 20 messages. Unread or disputed messages stay.",
        type="int", default=90, group="Storage", minimum=1,
    ),
    SettingSpec(
        key="storage.typing_months", label="Protected work history",
        description="Keep every active minute within this many calendar months, even above the size limit.",
        type="int", default=14, group="Storage", unit="months", minimum=14, maximum=240,
    ),
    SettingSpec(
        key="storage.typing_high_mb", label="Compact work history above",
        description="Combine reports from the same minute when the work history exceeds this size.",
        type="int", default=200, group="Storage", unit="MiB", minimum=2,
    ),
    SettingSpec(
        key="storage.typing_low_mb", label="Work history target",
        description="After compaction, remove the oldest unprotected minutes until the history fits.",
        type="int", default=150, group="Storage", unit="MiB", minimum=1,
    ),
    SettingSpec(
        key="storage.agentops_damaged_days", label="Keep damaged AgentOps databases for",
        description="Keep damaged working databases and their sidecar files for at least this many days.",
        type="int", default=90, group="Storage", unit="days", minimum=90,
    ),
    SettingSpec(
        key="storage.trash_days", label="Keep deleted items for",
        description="Keep each completed trash entry for at least this many days.",
        type="int", default=31, group="Storage", unit="days", minimum=31,
    ),
    SettingSpec(
        key="storage.trash_floor_mb", label="Keep in the trash",
        description="Keep at least this much data when expiring old trash entries.",
        type="int", default=64, group="Storage", unit="MiB", minimum=64,
    ),
    SettingSpec(
        key="storage.limits_high_mb", label="Trim plan limit history above",
        description="Trim the history when plan limit readings exceed this size.",
        type="int", default=36, group="Storage", unit="MiB", minimum=2,
    ),
    SettingSpec(
        key="storage.limits_low_mb", label="Plan limit history target",
        description="Keep the newest complete readings that fit within this size.",
        type="int", default=24, group="Storage", unit="MiB", minimum=1,
    ),
    SettingSpec(
        key="storage.write_request_hours", label="Keep write receipts for",
        description="Recognize repeated writes for at least this many hours.",
        type="int", default=24, group="Storage", unit="hours", minimum=1,
    ),
    SettingSpec(
        key="storage.facts_detail_kib", label="Turn facts per chat",
        description="Keep recent turn facts within this size. Older facts are combined into totals.",
        type="int", default=256, group="Storage", unit="KiB", minimum=16, maximum=16384,
    ),
    SettingSpec(
        key="storage.insights_days", label="Keep unpinned Usage insights for",
        description="Combine older unpinned insights into counts. Pinned insights keep their full text and numbers.",
        type="int", default=90, group="Storage", unit="days", minimum=7, maximum=3650,
    ),
    # The server's log (logbook.py): compressed archives are kept up to 50 MB (any age) until changed here (0 = no limit).
    SettingSpec(
        key=SERVER_LOG_KEEP_DAYS, label="Keep archived server logs for",
        description="Remove compressed sp.log archives older than this many days. Use 0 to keep all history.",
        type="int", default=logbook.DEFAULT_ARCHIVE_DAYS, group="Storage", unit="days",
        minimum=0, maximum=3650,
    ),
    SettingSpec(
        key=SERVER_LOG_MAX_MB, label="Server log archive limit",
        description="Remove the oldest compressed sp.log archives above this total size; the newest one always stays. Use 0 to keep all history.",
        type="int", default=logbook.DEFAULT_ARCHIVE_MAX_MB, group="Storage", unit="MB",
        minimum=0, maximum=102400,
    ),
    # ------------------------------------------------------------- agent ---
    SettingSpec(
        key="agent.message_wait_minutes", label="Waiting message notice",
        description="After this wait, notify the sender and show the message on the Messages page. Draft holds appear on the page immediately.",
        type="int", default=msgledger.WAIT_MINUTES_DEFAULT, group="Agent signals", unit="min",
        minimum=1, maximum=msgledger.WAIT_MINUTES_MAX,
    ),
    SettingSpec(
        key="agent.message_undelivered_hours", label="Undelivered message",
        description="When a recipient cannot be reached this long, stop trying and tell the sender once. The message is kept and goes in when the chat is back.",
        type="int", default=msgledger.UNDELIVERED_HOURS_DEFAULT, group="Agent signals", unit="h",
        minimum=1, maximum=msgledger.UNDELIVERED_HOURS_MAX,
    ),
    # The server's own network check (netcheck.py, tk_2a3fd762): it connects
    # out to these addresses once a minute, so «no network» on a tab is its
    # own measure, not a guess from a screen. Off: no connection is made and
    # no tab says «no network».
    SettingSpec(
        key="agent.network_check", label="Network check",
        description=("Once a minute, open a connection to the addresses below to tell an agent that stands still "
                     "because there is no network. Off: Slightly Parallel connects nowhere for this."),
        type="bool", default=True, group="Agent signals",
    ),
    SettingSpec(
        key="agent.network_check_hosts", label="Network check addresses",
        description="host:port pairs, separated by commas. No network when none of them answers twice in a row.",
        type="text", default="api.anthropic.com:443, chatgpt.com:443", group="Agent signals",
    ),
    SettingSpec(
        key="agent.draft_idle_seconds", label="Draft idle time",
        description="Seconds a verified terminal draft must stay unchanged before delivery can save and move it.",
        type="int", default=DRAFT_IDLE_DEFAULT_SECONDS, group="Agent signals", unit="s", minimum=1,
    ),
    SettingSpec(
        key="agent.draft_force_delivery", label="Force draft delivery",
        description="When a draft cannot be saved losslessly, copy what is visible and deliver anyway after the wait below.",
        type="bool", default=True, group="Agent signals",
    ),
    SettingSpec(
        key="agent.draft_force_minutes", label="Force draft delivery after",
        description="Minutes an unmovable draft must stay unchanged before best-effort delivery runs.",
        type="int", default=DRAFT_FORCE_DEFAULT_MINUTES, group="Agent signals", unit="min", minimum=1,
    ),
    SettingSpec(
        key="agent.contract_refresh_turns",
        label="Contract refresh interval",
        description=(
            "Every N captured turns the agent is told to re-read SLIGHTLY-PARALLEL.md "
            "and the rules in AGENTS.md, so the contract is current again "
            "after a long chat or a context compaction. 0 turns it off."
        ),
        type="int", default=25, group="Agent signals",
        unit="turns", minimum=0, maximum=500,
    ),
    SettingSpec(
        key="agent.standup_enabled",
        label="Standup on date change",
        description=(
            "On the first captured turn of a new calendar day the agent is "
            "told that yesterday has no standup. Off: no such notice."
        ),
        type="bool", default=True, group="Agent signals",
    ),
    SettingSpec(
        key="agent.decision_hint_enabled",
        label="Decision hints",
        description=(
            "When a captured message matches a decision phrase (\"decided "
            "to\", \"chose X over\"), the agent is prompted to offer "
            "logging it."
        ),
        type="bool", default=True, group="Agent signals",
    ),
    SettingSpec(
        key="agent.files_due_enabled",
        label="File entry reminders",
        description=(
            "When the project's latest scan (today or yesterday) has no file "
            "entry behind it, the agent is reminded once to post the "
            "per-path judgment that completes it."
        ),
        type="bool", default=True, group="Agent signals",
    ),
    SettingSpec(
        key="agent.architecture_due_enabled",
        label="Architecture entry reminders",
        description=(
            "When the project's latest scan (today or yesterday) has no "
            "architecture form behind it, the agent is reminded once to "
            "post it: eight groups, each checked or with its changes."
        ),
        type="bool", default=True, group="Agent signals",
    ),
    SettingSpec(
        key="agent.usage_show",
        label="Show usage after each reply",
        description=(
            "After each reply the terminal and the chat viewer show the turn's "
            "tokens: → new ↑ output ↓ (cache). Tokens are recorded either way. "
            "#usage-on and #usage-off in a chat change this for that chat."
        ),
        type="bool", default=False, group="Agent signals",
    ),
    SettingSpec(
        key="usage.warnings",
        label="Usage warnings in the chat",
        description=(
            "Under a Claude Code reply, a warning when the chat is about to be "
            "compacted or costs much of the 5-hour limit: its context is 70k tokens "
            "short of the context window, where Claude Code compacts it; its "
            "context passed 300k, 500k or 800k tokens; a reply "
            "read the whole chat again after a break of more than an hour; the "
            "chat used more than 25% of the current 5-hour limit. Each is shown "
            "once. #usage-warnings-on and #usage-warnings-off in a chat change "
            "this for that chat."
        ),
        type="bool", default=True, group="Agent signals",
    ),
    SettingSpec(
        key="usage.codex_poll",
        label="Read Codex's plan limits in the background",
        description=(
            "When Codex is on this machine, its plan limits are read through "
            "codex app-server on a schedule, without a chat and without tokens. "
            "Off: they come only from Codex chats in integrated folders."
        ),
        type="bool", default=True, group="Agent signals",
    ),
    SettingSpec(
        key="usage.codex_poll_hours",
        label="Read Codex's limits every",
        description="Hours between two scheduled readings. The Usage page asks for a fresh one on its own when the last is older than 15 minutes.",
        type="int", default=6, group="Agent signals", unit="hours", minimum=1, maximum=168,
    ),
    # ---------------------------------------------------------- dashboard ---
    SettingSpec(
        key="ui.default_project_tab",
        label="Project page opens on",
        description=(
            "Which tab a project page shows first. Pick tasks for the board; "
            "the tab strip calls activity Chats and tools Timer. Terminals "
            "opens once the terminal is switched on. A #hash in the URL "
            "always wins. A tab turned off in Settings › Project tabs is skipped."
        ),
        type="choice", default="overview", group="Dashboard",
        options=("overview", "agents", "tasks", "sprints", "calendar", "terminals",
                 "decisions", "standups", "scans", "activity", "files", "architecture",
                 "visions", "entrypoints", "problems", "rules", "tools"),
    ),
    SettingSpec(
        key="ui.clock",
        label="Sidebar clock",
        description="The clock in the sidebar footer: UTC, local time, or hidden.",
        type="choice", default="utc", group="Dashboard",
        options=("utc", "local", "hidden"),
    ),
    SettingSpec(
        key="ui.poll_seconds",
        label="Refresh interval",
        description=(
            "How often the dashboard asks the server whether anything changed. "
            "One small request per interval; pages reload only when it did."
        ),
        type="int", default=5, group="Dashboard",
        unit="s", minimum=2, maximum=120,
    ),
    # -------------------------------------------------------------- tasks ---
    SettingSpec(
        key="tasks.done_visible",
        label="Done tasks shown on the board",
        description=(
            "How much of the Done column the kanban board shows before "
            "collapsing the rest behind a \"show all\" control. \"match\" "
            "keeps Done as tall as the busiest other column at most; "
            "\"all\" shows the whole column."
        ),
        type="choice", default="match", group="Tasks",
        options=("match", "fixed", "all"),
    ),
    SettingSpec(
        key="tasks.now_lane",
        label="Lane for #now",
        description=(
            "The board lane a task started from a chat with #now lands in, "
            "when the message names none (#now {ui} … names one)."
        ),
        type="text", default="Now", group="Tasks",
    ),
    SettingSpec(
        key="tasks.done_visible_count",
        label="Done tasks, fixed count",
        description=(
            "How many Done tasks to show when the mode above is \"fixed\"."
        ),
        type="int", default=5, group="Tasks",
        unit="tasks", minimum=1, maximum=100,
    ),
    # ------------------------------------------------------------- agents ---
    SettingSpec(
        key="agents.multi_agent_development",
        label="Multi-agent development",
        description="Assign a role to a chat so it receives instructions for its part of the work.",
        type="bool", default=False, group="Agents",
    ),
    SettingSpec(
        key="agents.mcp_only",
        label="Agents write through MCP only",
        description=(
            "A write that names an agent is accepted only when it comes "
            "through the Slightly Parallel MCP server, which stamps identity and checks "
            "the vocabulary first. Off accepts raw HTTP writes from agents as well."
        ),
        type="bool", default=True, group="Agents",
    ),
    SettingSpec(
        key="evidence.work_items",
        label="Evidence says what was touched and done",
        description=(
            "Under your evidence prompt, agents are also asked for one files "
            "line and one change line: what the task touched and what it did. "
            "Off asks for your prompt alone."
        ),
        type="bool", default=True, group="Agents",
    ),
    SettingSpec(
        key="standup.ask",
        label="Ask before writing the standup",
        description=(
            "The first agent of the day tells you yesterday has no standup and "
            "asks: write it now, or postpone. Off writes it straight away."
        ),
        type="bool", default=True, group="Agents",
    ),
    SettingSpec(
        key="standup.model",
        label="Model that writes the standup, in Claude Code",
        description=(
            "The helper agent that reads yesterday's messages runs on this "
            "model. Pick haiku, sonnet or opus, or type a model name. Opus writes the best story of the day; a smaller model costs less. "
            "The agent asks you first and names it; you can answer with another."
        ),
        type="choice", default="opus", group="Agents",
        options=("haiku", "sonnet", "opus"), free=True,
    ),
    SettingSpec(
        key="standup.model_codex",
        label="Model that writes the standup, in Codex",
        description=(
            "The same helper in Codex. chat: the model of the chat that starts it. "
            "Or a Codex model name, such as gpt-6-luna."
        ),
        type="choice", default="chat", group="Agents",
        options=("chat", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna"), free=True,
    ),
    SettingSpec(
        key="standup.model_opencode",
        label="Model that writes the standup, in OpenCode",
        description=(
            "The same helper in OpenCode. chat: the model of the chat that starts it. "
            "Or an OpenCode model, provider first, such as openai/gpt-6-luna (opencode models lists them). "
            "OpenCode reads it when it starts."
        ),
        type="choice", default="chat", group="Agents",
        options=("chat",), free=True,
    ),
    SettingSpec(
        key="map.model",
        label="Model that maps the program, in Claude Code",
        description=(
            "The helper agent that reads the repository for #map runs on this "
            "model. Pick haiku, sonnet or opus, or type a model name. The map was tested on opus; a smaller model costs less."
        ),
        type="choice", default="opus", group="Agents",
        options=("haiku", "sonnet", "opus"), free=True,
    ),
    SettingSpec(
        key="map.model_codex",
        label="Model that maps the program, in Codex",
        description="The same helper in Codex. chat: the model of the chat that starts it. Or a Codex model name.",
        type="choice", default="chat", group="Agents",
        options=("chat", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna"), free=True,
    ),
    SettingSpec(
        key="map.model_opencode",
        label="Model that maps the program, in OpenCode",
        description=(
            "The same helper in OpenCode. chat: the model of the chat that starts it. "
            "Or an OpenCode model, provider first. OpenCode reads it when it starts."
        ),
        type="choice", default="chat", group="Agents",
        options=("chat",), free=True,
    ),
    # -------------------------------------------------------------- chats ---
    SettingSpec(
        key="sessions.gap_minutes",
        label="Chat gap",
        description=(
            "A pause longer than this starts a new chat in the list. Slightly Parallel "
            "reads the chats from the captured turns and their timestamps; "
            "one long conversation with a night in it reads as two."
        ),
        type="int", default=30, group="Chats",
        unit="min", minimum=5, maximum=240,
    ),
    # ------------------------------------------------------------- backup ---
    SettingSpec(
        key="backup.enabled",
        label="Automatic backups",
        description=(
            "Take a rotating .tar.gz of the whole data root, on a schedule, "
            "into a folder beside it. Off leaves the Back up now button "
            "working on its own."
        ),
        type="bool", default=True, group="Backups",
    ),
    SettingSpec(
        key="backup.folder",
        label="Data backups folder",
        description=(
            "Where data backups are kept. Empty: inside the data folder, in its "
            "subfolder backups (or the folder beside it where your backups already are). "
            "Deleting the data folder removes backups kept inside it; a full path keeps "
            "them elsewhere, on another disk for one. Backups already made stay where they are when this changes."
        ),
        type="text", default="", group="Backups",
    ),
    SettingSpec(
        key="backup.every_hours",
        label="Backup interval",
        description=(
            "How long the scheduler waits between automatic backups. It "
            "skips the run entirely when nothing in the data root has "
            "changed since the last one."
        ),
        type="int", default=6, group="Backups",
        unit="h", minimum=1, maximum=168,
    ),
    SettingSpec(
        key="backup.horizon_days",
        label="How far back backups reach",
        description=(
            "The deepest restore point. Rotation keeps one backup in each of "
            "six periods, from a day up to three months, one more up to this "
            "when it reaches further, and drops automatic backups older than this."
        ),
        type="int", default=90, group="Backups",
        unit="days", minimum=7, maximum=730,
    ),
    SettingSpec(
        key="backup.keep_manual",
        label="Manual backups kept",
        description=(
            "Backups you took by hand are kept by count, not by age. Pin one "
            "and it is exempt from this limit for good."
        ),
        type="int", default=10, group="Backups",
        unit="backups", minimum=1, maximum=100,
    ),
    # --------------------------------------------------------- git backup ---
    SettingSpec(
        key="mirror.enabled",
        label="Git backup",
        description=(
            "Copy every branch of a project's git repository, unfinished ones "
            "too, into a bare repository inside the data folder "
            "(<data folder>/git-backup/<repository folder>-<id>.git), or in the folder "
            "chosen below. This switch is the answer for "
            "every project; below, a project can be given its own, on or off. A "
            "branch that is deleted, renamed or rebuilt keeps its old version in the copy "
            "for 30 days. The working repository is only read; a copy takes "
            "about as much disk as the repository's own history."
        ),
        type="bool", default=False, group="Backups",
    ),
    SettingSpec(
        key="mirror.folder",
        label="Git backup folder",
        description=(
            "Where the copies are kept. Empty: inside the data folder, in its "
            "subfolder git-backup. Deleting the data folder removes copies kept "
            "inside it; a full path keeps them elsewhere, on another disk for one. "
            "Copies already made stay where they are when this changes."
        ),
        type="text", default="", group="Backups",
    ),
    SettingSpec(
        key="mirror.every_minutes",
        label="Git backup interval",
        description="How long the server waits between two copies of the branches.",
        type="int", default=15, group="Backups",
        unit="min", minimum=1, maximum=1440,
    ),
    # ----------------------------------------------------------- overview ---
    SettingSpec(
        key="story.image_quality",
        label="Screenshot quality",
        description=(
            "The screenshot size a press-release prompt asks the agent for: "
            "high is at most 1600px on the long side, medium 1200px, low "
            "800px, and original leaves it to the agent. The server keeps "
            "the bytes as sent."
        ),
        type="choice", default="high", group="Storyboard",
        options=("original", "high", "medium", "low"),
    ),
    SettingSpec(
        key="overview.recent_activity_limit",
        label="Recent activity rows",
        description="How many recent activity events the Overview lists.",
        type="int", default=20, group="Overview",
        unit="rows", minimum=5, maximum=100,
    ),
    SettingSpec(
        key="overview.open_tasks_limit",
        label="Open tasks shown",
        description="How many cross-project open tasks the Overview lists, the ones in play first.",
        type="int", default=8, group="Overview",
        unit="rows", minimum=3, maximum=50,
    ),
    SettingSpec(
        key="overview.recent_decisions_limit",
        label="Recent decisions shown",
        description="How many recent decisions the Overview lists.",
        type="int", default=8, group="Overview",
        unit="rows", minimum=3, maximum=50,
    ),
    # ------------------------------------------------------------ example ---
    # The example project (example.py): on in a data root made empty, off
    # everywhere else until switched on. Switching it changes the data.
    SettingSpec(
        key="example.enabled", label="Example project",
        description=(
            "shopfront, a month of work on a small online store, played with the dates ending "
            "yesterday: chats where the operator types the commands, and every page filled from them. "
            "Off removes it and everything that names it; on plays the month again."
        ),
        type="bool", default=False, group="Example project",
    ),
    # ----------------------------------------------------------- terminal ---
    # The terminal (termlib.py, routers/terminal.py). Off until switched on
    # here or from the terminal drawer; no token to type — the server makes
    # one and hands it only to Slightly Parallel's own pages.
    SettingSpec(
        key="terminal.enabled", label="Terminal",
        description="A real shell on this computer, in Slightly Parallel: the drawer on every page (the ` key), Resume and Start opening an agent in it. Only Slightly Parallel's own pages can reach it.",
        type="bool", default=False, group="Terminal",
    ),
    SettingSpec(
        key=TERMINAL_SESSION_LIMIT, label="Maximum open terminals",
        description="How many running terminals can be open at once, including those without a view. Use 0 for unlimited.",
        type="int", default=DEFAULT_TERMINAL_SESSIONS, group="Terminal",
        unit="terminals", minimum=0, maximum=MAX_TERMINAL_SESSIONS,
    ),
    SettingSpec(
        key="terminal.launch", label="Resume and Start",
        description="run: the agent starts at once. type: the command is typed into the terminal and waits for Enter.",
        type="choice", default="run", group="Terminal", options=("run", "type"),
    ),
    SettingSpec(
        key="terminal.agent", label="Start an agent with",
        description="The tool that Start on a task opens. Resume always uses the tool the chat was in.",
        type="choice", default="claude", group="Terminal", options=("claude", "codex", "opencode"),
    ),
    SettingSpec(
        key="terminal.keep", label="Keep terminals when Slightly Parallel restarts",
        description="tmux: every terminal lives on in tmux, and a restart or a closed tab rejoins it — an agent keeps working. plain: a terminal ends with the server. On Windows every terminal is plain: tmux does not run there.",
        type="choice", default="tmux", group="Terminal", options=("tmux", "plain"),
    ),
    SettingSpec(
        key="terminal.editor", label="Open printed paths in",
        description="A path a terminal prints (src/app.ts:42) is a link that opens the file at that line. auto: the first of these the computer has.",
        type="choice", default="auto", group="Terminal",
        options=("auto", "vscode", "cursor", "windsurf", "zed", "sublime", "off"),
    ),
    SettingSpec(
        key="terminal.scrollback", label="Terminal history",
        description="How many lines a terminal keeps to scroll back through. A new terminal takes it; one already open keeps the length it opened with.",
        type="choice", default="50000", group="Terminal", options=("10000", "50000", "200000"),
    ),
    SettingSpec(
        key="terminal.smooth_scroll", label="Smooth scrolling",
        description="The wheel and the touchpad move a terminal's history by pixels, as a native terminal does; a mouse notch glides. Off: xterm's own steps of whole lines (in tmux, five lines a step).",
        type="bool", default=True, group="Terminal",
    ),
    SettingSpec(
        key="terminal.resource_meter", label="Show resource indicators",
        description="Show temperature, CPU, memory and network in the terminal title bar when the system monitor is on.",
        type="bool", default=True, group="Terminal",
    ),
    SettingSpec(
        key="terminal.resource_color", label="Color resource bars by load",
        description="On: the resource indicator turns green, yellow or red. Off: it stays gray.",
        type="bool", default=True, group="Terminal",
    ),
    SettingSpec(
        key="terminal.resource_green_enabled", label="Green resource level",
        description="Show the healthy resource level.",
        type="bool", default=True, group="Terminal",
    ),
    SettingSpec(
        key="terminal.resource_yellow_enabled", label="Yellow resource level",
        description="Let the resource indicator show warnings at its yellow threshold.",
        type="bool", default=True, group="Terminal",
    ),
    SettingSpec(
        key="terminal.resource_red_enabled", label="Red resource level",
        description="Let the resource indicator show high load at its red threshold.",
        type="bool", default=True, group="Terminal",
    ),
    SettingSpec(
        key=RESOURCE_YELLOW, label="Yellow resource threshold",
        description="Threshold on a percent scale for CPU and memory, 40–95 °C for temperature, and 0–100 MiB/s for network traffic.",
        type="int", default=75, group="Terminal", minimum=0, maximum=99,
    ),
    SettingSpec(
        key=RESOURCE_RED, label="Red resource threshold",
        description="The level at which a bar turns red. Keep it above the yellow threshold.",
        type="int", default=90, group="Terminal", minimum=1, maximum=100,
    ),
    SettingSpec(
        key="terminal.program_clipboard", label="Programs may write to the clipboard (OSC 52)",
        description="Terminal programs may request a clipboard write. Block, ask first, or allow. Your own copy shortcuts still work.",
        type="choice", default="block", group="Terminal", options=("block", "ask", "allow"),
    ),
    SettingSpec(
        key="terminal.log", label="Terminal log",
        description="light: counts how the terminal works (slow frames, stalls, errors, reconnects) and keeps a small file a day; the Monitor shows it. full: also every key, paste, wheel and frame with its time, for finding a bug; uses more memory and disk, and turns back to light after 2 hours. What you type and what the terminal prints is never kept.",
        type="choice", default="light", group="Terminal", options=("off", "light", "full"),
    ),
    SettingSpec(
        key="terminal.font_size", label="Terminal text",
        description="The size of the text in every terminal.",
        type="int", default=DEFAULT_TERMINAL_FONT_SIZE_PX, group="Terminal", unit="px", minimum=10, maximum=22,
    ),
    # The colour schemes (frontend/src/features/terminal/schemes.ts holds
    # their colours; the ids here and there are the same, a test checks).
    SettingSpec(
        key="terminal.scheme", label="Colour scheme",
        description="The colours of every terminal: its ground, text, cursor, selection and the 16 colours programs print in. sp-now is the terminal's colours as they were.",
        type="choice", default=DEFAULT_TERMINAL_SCHEME, group="Terminal",
        options=("sp-now", "sp-graphite", "sp-paper", "catppuccin-mocha", "catppuccin-latte", "tokyo-night",
                 "gruvbox-dark", "one-dark", "nord", "solarized-light", "dracula", "rose-pine"),
    ),
    SettingSpec(
        key="terminal.scheme_scope", label="Where the scheme applies",
        description="terminal: the terminal only. window: the terminal window's title row, tabs, sidebars and menus take the scheme's colours too.",
        type="choice", default="window", group="Terminal", options=("terminal", "window"),
    ),
    # The terminal window (desktop/main.js) reads this at start: the windows
    # besides the main one that were open when the app was closed.
    SettingSpec(
        key="terminal.restore_windows", label="On start",
        description=(
            "The terminal window, started again after it was closed with detached windows open. "
            "restore: they open again with their chat or workspace, size and place. "
            "ask: the main window asks whether to open them. main: only the main window. "
            "A window you closed yourself does not come back. "
            "On Wayland they come back in their size only: the desktop decides where a window stands."
        ),
        type="choice", default="restore", group="Terminal", options=("restore", "ask", "main"),
    ),
    SettingSpec(
        key="desktop.dashboard_preload", label="Open Dashboard",
        description=(
            "When the terminal window loads its Dashboard. "
            "auto: at launch with more than 4 GiB of free memory. "
            "on_launch: at launch. on_click: when you first open Dashboard."
        ),
        type="choice", default="auto", group="Terminal", options=("auto", "on_launch", "on_click"),
    ),
    # --------------------------------------------------------------- time ---
    # The smart timer (timeauto.py): what counts as away, and what a project
    # does when you start working on it with no timer running.
    SettingSpec(
        key="time.idle_pause", label="Pause a timer when you are away",
        description="No keyboard or mouse anywhere on the computer this long: a running timer pauses, back to your last input. Coming back asks whether to count the gap.",
        type="bool", default=True, group="Time",
    ),
    SettingSpec(
        key="time.idle_minutes", label="Away after",
        description="Minutes without a keystroke or a mouse move before a timer pauses.",
        type="int", default=10, group="Time", unit="min", minimum=1, maximum=120,
    ),
    SettingSpec(
        key="time.grace_seconds", label="Grace for a switch",
        description="How long working on a project still counts after you leave its page — a glance at another tab does not break the clock.",
        type="int", default=60, group="Time", unit="s", minimum=10, maximum=600,
    ),
    SettingSpec(
        key="time.default_mode", label="Default timer mode",
        description="For every project without a mode of its own. remind: opening a task or starting an agent with no timer asks whether to track. auto: time counts by itself while you work on the project. manual: only the timer you start.",
        type="choice", default="auto", group="Time", options=("remind", "auto", "manual"),
    ),
    # ------------------------------------------------------------ monitor ---
    # The system monitor (sysmon.py): what it samples, how often, how long
    # it keeps it, and what counts as unusual. Read by the sampler every
    # few seconds, so a change takes effect without a restart.
    SettingSpec(
        key="monitor.ultra_log", label="Ultra-log",
        description="Keep detailed internal telemetry and DEBUG logs on this computer until you remove them.",
        type="bool", default=False, group="System monitor",
    ),
    SettingSpec(
        key="monitor.request_profile", label="Detailed request timing",
        description="Log server latency, response bytes, row counts and recent agent activity for each request.",
        type="bool", default=False, group="System monitor",
    ),
    SettingSpec(
        key="monitor.enabled", label="System monitor",
        description="Sample CPU, memory, disk and network in the background, and keep a record of anything unusual. Off: nothing is sampled and the top bar shows nothing.",
        type="bool", default=True, group="System monitor",
    ),
    SettingSpec(
        key="monitor.interval_seconds", label="Sample every",
        description="How often CPU, memory, disk and network are read. Shorter shows more detail and costs a little more.",
        type="choice", default="5", group="System monitor", unit="seconds",
        options=("1", "2", "5", "10", "30", "60"),
    ),
    SettingSpec(
        key="monitor.processes_seconds", label="Read processes every",
        description="How often every process is read, to name who uses the CPU and memory and to catch a process whose memory keeps growing. 0 turns it off.",
        type="choice", default="30", group="System monitor", unit="seconds",
        options=("0", "10", "30", "60", "300"),
    ),
    SettingSpec(
        key="monitor.ping_seconds", label="Ping every",
        description="How often the connection is checked, by opening a connection to the host below and timing it. 0 turns it off.",
        type="choice", default="10", group="System monitor", unit="seconds",
        options=("0", "5", "10", "30", "60"),
    ),
    SettingSpec(
        key="monitor.ping_host", label="Ping host",
        description="The host and port the connection check opens, as host:port.",
        type="text", default="1.1.1.1:443", group="System monitor",
    ),
    SettingSpec(
        key="monitor.track_disk", label="Disk", description="Space on each disk, and how fast it reads and writes.",
        type="bool", default=True, group="System monitor",
    ),
    SettingSpec(
        key="monitor.track_network", label="Network", description="How fast data comes in and goes out.",
        type="bool", default=True, group="System monitor",
    ),
    SettingSpec(
        key="monitor.track_temperature", label="Temperature and battery", description="The hottest sensor (Linux only: macOS and Windows do not give it to programs), and the battery when there is one.",
        type="bool", default=True, group="System monitor",
    ),
    SettingSpec(
        key="monitor.sensitivity", label="Sensitivity",
        description="How far from usual a reading must be to be recorded as unusual. High records more.",
        type="choice", default="normal", group="System monitor", options=("low", "normal", "high"),
    ),
    SettingSpec(
        key="monitor.cpu_alert_pct", label="CPU alert", description="CPU at or above this for 2 minutes is recorded.",
        type="int", default=90, group="System monitor", unit="%", minimum=50, maximum=100,
    ),
    SettingSpec(
        key="monitor.memory_alert_pct", label="Memory alert", description="Memory in use at or above this for 1 minute is recorded.",
        type="int", default=90, group="System monitor", unit="%", minimum=50, maximum=100,
    ),
    SettingSpec(
        key="monitor.disk_alert_pct", label="Disk space alert", description="A disk with less free space than this is recorded.",
        type="int", default=10, group="System monitor", unit="% free", minimum=1, maximum=50,
    ),
    SettingSpec(
        key="monitor.leak_mb_per_hour", label="Memory leak alert",
        description="A process whose memory grows steadily faster than this, for the whole leak window, is recorded as a possible leak.",
        type="int", default=50, group="System monitor", unit="MB per hour", minimum=5, maximum=5000,
    ),
    SettingSpec(
        key="monitor.leak_window_minutes", label="Leak window",
        description="How long a process must keep growing before it counts as a possible leak.",
        type="int", default=60, group="System monitor", unit="minutes", minimum=10, maximum=720,
    ),
    SettingSpec(
        key="monitor.temp_alert_c", label="Temperature alert", description="A sensor at or above this for 1 minute is recorded.",
        type="int", default=90, group="System monitor", unit="°C", minimum=50, maximum=120,
    ),
    SettingSpec(
        key="monitor.keep_raw_hours", label="Keep every sample for",
        description="Every sample is kept this long; after that only the minute averages are. New in, old out.",
        type="int", default=6, group="System monitor", unit="hours", minimum=1, maximum=72,
    ),
    SettingSpec(
        key="monitor.keep_minutes_days", label="Keep minute averages for",
        description="Minute averages and peaks are kept this long; after that only 15-minute ones are.",
        type="int", default=7, group="System monitor", unit="days", minimum=1, maximum=60,
    ),
    SettingSpec(
        key="monitor.keep_quarters_days", label="Keep 15-minute averages for",
        description="The long history: 15-minute averages and peaks.",
        type="int", default=180, group="System monitor", unit="days", minimum=7, maximum=1095,
    ),
    SettingSpec(
        key="monitor.keep_events_days", label="Keep unusual events for",
        description="Everything recorded as unusual is kept this long, with the processes and readings of that moment.",
        type="int", default=730, group="System monitor", unit="days", minimum=30, maximum=3650,
    ),
    SettingSpec(
        key="monitor.topbar", label="In the top bar",
        description="What the top bar shows of the monitor: numbers, small charts, or one dot that opens on hover.",
        type="choice", default="sparks", group="System monitor", options=("off", "numbers", "sparks", "dot"),
    ),
    *(
        SettingSpec(
            key=key,
            label=label,
            description=desc,
            type=typ,
            default=default,
            group="Chat memory",
            unit=unit,
            minimum=lo,
            maximum=hi,
        )
        for key, label, desc, typ, default, unit, lo, hi in chatmarkup_core.MEMORY_SETTING_DEFINITIONS
    ),
)

_SPEC_BY_KEY = {s.key: s for s in SPECS}


def defaults() -> dict[str, Any]:
    return {s.key: s.default for s in SPECS}


def _nest(flat: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in flat.items():
        parts = key.split(".")
        cur = out
        for part in parts[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[part] = nxt
            cur = nxt
        cur[parts[-1]] = value
    return out


def _flatten(nested: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}

    def _walk(prefix: str, obj: dict[str, Any]) -> None:
        for name, value in obj.items():
            full = f"{prefix}.{name}" if prefix else name
            if isinstance(value, dict) and full not in _SPEC_BY_KEY:
                _walk(full, value)
            else:
                out[full] = value

    for section, entries in nested.items():
        if isinstance(entries, dict):
            _walk(section, entries)
    return out


def memory_options(stored: dict[str, Any]) -> dict[str, Any]:
    """One interpretation of memory switches for Settings and telemetry."""
    values = dict(chatmarkup_core.DEFAULT_MEMORY_SETTINGS)
    flat = _flatten(stored)
    if "memory.telemetry" in flat:
        flat["memory.telemetry.enabled"] = False
    if "memory.telemetry_enabled" in flat:
        flat.setdefault("memory.telemetry.enabled", flat["memory.telemetry_enabled"])
    for key in values:
        if key in flat or key in stored:
            try:
                value = flat.get(key, stored.get(key))
                if key == "memory.experiment.max_chats" and isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value):
                    value = int(value)
                values[key] = coerce(key, value)
            except (ValueError, OverflowError):
                if key == "memory.experiment.max_chats":
                    values[key] = 0
                elif isinstance(values[key], bool):
                    values[key] = key == "memory.experiment.freeze"
    return values


def _deep_merge_dict(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in patch.items():
        cur = merged.get(k)
        if isinstance(v, dict) and isinstance(cur, dict):
            merged[k] = _deep_merge_dict(cur, v)
        else:
            merged[k] = v
    return merged


MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")


def coerce(key: str, value: Any) -> Any:
    """Validate one value against its spec; raises ValueError when invalid."""
    spec = _SPEC_BY_KEY.get(key)
    if spec is None:
        raise ValueError(f"unknown setting: {key}")
    if key == "ping.interval_minutes":
        return pingstate.interval_minutes(value)
    if key == "ping.quiet_hours":
        return pingstate.quiet_hours(value)
    if spec.type == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError(f"{key} must be true/false")
    if spec.type == "choice":
        if isinstance(value, str) and value in spec.options:
            return value
        if spec.free and isinstance(value, str) and MODEL_NAME.match(value.strip()):
            return value.strip()
        if spec.free:
            raise ValueError(f"{key}: one of {', '.join(spec.options)}, or a model name of letters, digits, . _ : / -")
        raise ValueError(f"{key} must be one of: {', '.join(spec.options)}")
    if spec.type == "text":
        if isinstance(value, str) and len(value.strip()) <= 200 and "\n" not in value:
            # A folder for copies or backups is a full path or nothing: a relative one would hang on where the server was started.
            if key in ("mirror.folder", "backup.folder") and value.strip():
                try:
                    chosen_folder(value)
                except ValueError as exc:
                    raise ValueError(f"{key} must be a full path (or empty: inside the data folder) — {exc}") from exc
            return value.strip()
        raise ValueError(f"{key} must be one line of text, at most 200 characters")
    if spec.type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"{key} must be a finite number")
        fv = float(value)
        if spec.minimum is not None and fv < float(spec.minimum):
            raise ValueError(f"{key} must be >= {spec.minimum}")
        if spec.maximum is not None and fv > float(spec.maximum):
            raise ValueError(f"{key} must be <= {spec.maximum}")
        return fv
    # int
    if key == TERMINAL_SESSION_LIMIT and type(value) is not int:
        raise ValueError(f"{key} must be an integer")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    v = int(value)
    if spec.minimum is not None and v < spec.minimum:
        raise ValueError(f"{key} must be >= {spec.minimum}")
    if spec.maximum is not None and v > spec.maximum:
        raise ValueError(f"{key} must be <= {spec.maximum}")
    return v


def _merged(stored_raw: Any, *, updated: tuple[str, ...] = ()) -> dict[str, Any]:
    """Defaults with the stored document laid over them, key by key.

    An unknown key is tolerated (an older or newer version wrote it) and a
    value that does not coerce falls back to its default — one bad setting
    never takes the page down.
    """
    values = defaults()
    if not isinstance(stored_raw, dict):
        return values
    for key, value in _flatten(stored_raw).items():
        if key not in _SPEC_BY_KEY:
            continue
        try:
            values[key] = coerce(key, value)
        except ValueError as exc:
            log.warning("settings.json: %s — using default", exc)
    values.update(memory_options(stored_raw))
    if values[RESOURCE_YELLOW] >= values[RESOURCE_RED]:
        if RESOURCE_YELLOW in updated or RESOURCE_RED in updated:
            raise ValueError("The yellow resource threshold must be below the red threshold.")
        log.warning("settings.json: yellow resource threshold must be below red — using defaults")
        for key in (RESOURCE_YELLOW, RESOURCE_RED):
            values[key] = _SPEC_BY_KEY[key].default
    for history in ("typing", "limits"):
        low, high = f"storage.{history}_low_mb", f"storage.{history}_high_mb"
        if values[low] >= values[high]:
            if low in updated or high in updated:
                raise ValueError(f"{low} must be below {high}")
            values[low], values[high] = _SPEC_BY_KEY[low].default, _SPEC_BY_KEY[high].default
    for low, high in chatmarkup_core.MEMORY_MIN_MAX_PAIRS:
        if values[low] > values[high]:
            if low in updated or high in updated:
                raise ValueError(f"{low} must not exceed {high}")
            values[low], values[high] = _SPEC_BY_KEY[low].default, _SPEC_BY_KEY[high].default
    return values


def load(data_root: Path) -> dict[str, Any]:
    """Current values (flat dict), defaults deep-merged with settings.json."""
    path = data_root / SETTINGS_FILENAME
    if not path.exists():
        values = defaults()
    else:
        try:
            stored = safe_read_json(path)
        except (OSError, ValueError) as exc:
            log.warning("settings.json unreadable (%s) — using defaults", exc)
            values = defaults()
        else:
            values = _merged(stored)
    state = server_log_limit_state(data_root, retry_absent=False)
    values[SERVER_LOG_KEEP_DAYS] = state.days
    values[SERVER_LOG_MAX_MB] = state.max_mb
    return values


@contextmanager
def _try_settings_guard(data_root: Path) -> Iterator[bool]:
    """Non-blocking guard shared with ``save`` and cross-process ``hookshared.edit_settings_doc``.

    Holds both ``_SETTINGS_WRITE_LOCK`` (in-process) and ``settings.json.lock``
    (cross-process, via ``hookshared.lock_file``) continuously from before the
    final settings read until after ``path.unlink()``. Yields ``False`` (never
    creating a missing data folder) when the folder cannot be listed or either
    lock cannot be acquired immediately."""
    root = Path(data_root)
    acquired = _SETTINGS_WRITE_LOCK.acquire(blocking=False)
    if not acquired:
        yield False
        return
    try:
        lock_file_path = lock_path(root / SETTINGS_FILENAME)
        present, _, _ = _settings_entry_present(root, lock_file_path.name)
        if present is None:
            yield False
            return
        with ExitStack() as stack:
            try:
                _, held = stack.enter_context(lock_file(lock_file_path, timeout_s=0.0))
            except OSError:
                held = False
            yield held
    finally:
        _SETTINGS_WRITE_LOCK.release()


def strict_sections(
    data_root: Path,
    sections: tuple[str, ...] | list[str],
    *,
    filename: str = SETTINGS_FILENAME,
    retry_absent: bool = False,
    lock_held: bool = True,
    forbid_symlink: bool = True,
    forbid_parent_symlinks: bool = False,
    on_absent_retry: Any = None,
) -> StrictSettingsResult:
    """Thin wrapper over ``hookshared.strict_settings_sections`` using ``safe_read_json``."""
    return hookshared.strict_settings_sections(
        data_root,
        sections,
        filename=filename,
        retry_absent=retry_absent,
        lock_held=lock_held,
        forbid_symlink=forbid_symlink,
        forbid_parent_symlinks=forbid_parent_symlinks,
        read_json=safe_read_json,
        on_absent_retry=on_absent_retry,
    )


def strict_section(
    data_root: Path,
    section: str,
    *,
    filename: str = SETTINGS_FILENAME,
    retry_absent: bool = False,
    lock_held: bool = True,
    forbid_symlink: bool = True,
    forbid_parent_symlinks: bool = False,
    on_absent_retry: Any = None,
) -> tuple[bool, bool, dict[str, Any], str]:
    """Thin wrapper over ``hookshared.strict_settings_sections`` for one section: ``(known, present, data, reason)``."""
    res = strict_sections(
        data_root,
        (section,),
        filename=filename,
        retry_absent=retry_absent,
        lock_held=lock_held,
        forbid_symlink=forbid_symlink,
        forbid_parent_symlinks=forbid_parent_symlinks,
        on_absent_retry=on_absent_retry,
    )
    return res.known, res.present, res.sections.get(section, {}), res.reason


def _unknown_log_limit(reason: str) -> logbook.RetentionState:
    return logbook.RetentionState(None, None, False, source="unknown", reason=reason)


def _settings_entry_present(data_root: Path, lock_name: str) -> tuple[bool | None, bool, str]:
    return hookshared.settings_entry_present(data_root, lock_name, filename=SETTINGS_FILENAME)


def _storage_int(entries: dict[str, Any], key: str) -> int | None:
    """Use the configured default only when the key is genuinely absent."""
    raw = entries.get(key.partition(".")[2], _SPEC_BY_KEY[key].default)
    if type(raw) is not int:
        return None
    try:
        return int(coerce(key, raw))
    except (ValueError, TypeError, OverflowError):
        return None


@contextmanager
def retention_limit(root: Path, key: str) -> Iterator[int | None]:
    """Keep the validated storage limit stable through the caller's deletion."""
    with _try_settings_guard(root) as held:
        if not held:
            yield None
            return
        known, _, entries, _ = strict_section(root, "storage", retry_absent=True)
        yield _storage_int(entries, key) if known else None


def server_log_limit_state(
    data_root: Path,
    *,
    retry_absent: bool = True,
    lock_held: bool = False,
) -> logbook.RetentionState:
    """Single source of truth for the server log's archive limits: known? what? why not?

    Consulted by deletion (``logbook``), ``GET /api/logs``, and ``GET /api/settings``.
    Delegates file/directory/lock/JSON validation to ``strict_section`` (``hookshared.strict_settings_sections``)
    and coerces ``storage.server_log_days`` and ``storage.server_log_max_mb`` without default fallback on error.
    """
    known, present, entries, reason = strict_section(
        Path(data_root),
        "storage",
        retry_absent=retry_absent,
        lock_held=lock_held,
        forbid_symlink=False,
        on_absent_retry=lambda: logbook._stage("settings_absent"),
    )
    if not known:
        return _unknown_log_limit(reason)
    if not present:
        return logbook.RetentionState(
            days=logbook.DEFAULT_ARCHIVE_DAYS,
            max_mb=logbook.DEFAULT_ARCHIVE_MAX_MB,
            known=True,
            source="new_install",
        )

    keys = (SERVER_LOG_KEEP_DAYS, SERVER_LOG_MAX_MB)
    limits: list[int] = []
    any_stored = False
    for key in keys:
        any_stored |= key.partition(".")[2] in entries
        limit = _storage_int(entries, key)
        if limit is None:
            return _unknown_log_limit("invalid server log limit value")
        limits.append(limit)
    return logbook.RetentionState(
        days=limits[0],
        max_mb=limits[1],
        known=True,
        source="stored" if any_stored else "default",
    )


def server_log_limits(data_root: Path) -> tuple[int, int] | None:
    """(days, megabytes) the server log's archives may be removed by, or None when unknown."""
    return server_log_limit_state(data_root).limits


def server_log_limit_source(data_root: Path) -> logbook.RetentionSource:
    """Live retention source for ``logbook.configure_retention``, re-read under lock before every deletion."""
    root = Path(data_root)
    return logbook.RetentionSource(
        read=lambda: server_log_limit_state(root),
        read_locked=lambda: server_log_limit_state(root, lock_held=True),
        guard=lambda: _try_settings_guard(root),
    )


def save(data_root: Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Persist only the validated keys in the patch and return effective values.

    Read and write under one lock via ``hookshared.edit_settings_doc`` (strict:
    refuses without touching or renaming ``settings.json`` when an existing file
    is unreadable, a symlink, corrupt JSON, or has a non-object top level or
    target section, so ``projects``/``chats`` and other sections are never lost).
    """
    patch = _nest({key: coerce(key, value) for key, value in updates.items()})
    # A folder for the copies must be a place for this data folder: the same answer the page and the work give.
    if str(updates.get("mirror.folder") or "").strip():
        try:
            store_folder(data_root, str(updates["mirror.folder"]), GIT_BACKUP_FOLDER)
        except ValueError as exc:
            raise ValueError(f"mirror.folder must be a full path to a folder that can hold the copies — {exc}") from exc
    if str(updates.get("backup.folder") or "").strip():
        try:
            chosen_dest = store_folder(data_root, str(updates["backup.folder"]), DATA_BACKUP_FOLDER)
        except ValueError as exc:
            raise ValueError(f"backup.folder must be a full path to a folder that can hold the backups — {exc}") from exc
        if data_root.resolve().is_relative_to(chosen_dest):
            raise ValueError("backup.folder must not contain the data folder")
    saved: list[dict[str, Any]] = []
    settings_path = Path(data_root) / SETTINGS_FILENAME
    entered_change = False

    def change(stored_raw: dict) -> dict:
        nonlocal entered_change
        entered_change = True
        for key in updates:
            if not key.startswith("memory."):
                continue
            stored_raw.pop(key, None)
            memory = stored_raw.get("memory")
            if isinstance(memory, dict) and key.count(".") > 1:
                memory.pop(key.removeprefix("memory."), None)
                if key == "memory.telemetry.enabled":
                    memory.pop("telemetry_enabled", None)
        for section, fields in patch.items():
            current = stored_raw.get(section)
            stored_raw[section] = _deep_merge_dict(current if isinstance(current, dict) else {}, fields)
        if any(key.startswith("memory.experiment.") for key in updates):
            from . import memory_telemetry

            if memory_options(stored_raw)["memory.experiment.enabled"]:
                memory_telemetry.validate_experiment_settings(stored_raw)
        saved.append(_merged(stored_raw, updated=tuple(updates)))
        return stored_raw

    with _SETTINGS_WRITE_LOCK:
        try:
            hookshared.edit_settings_doc(
                data_root,
                change,
                required_sections=tuple(patch),
            )
        except ValueError as exc:
            if not entered_change:
                raise ValueError(
                    f"Cannot save {settings_path}: {exc}. Fix or repair the file and try again."
                ) from exc
            raise
        except PermissionError as exc:
            raise PermissionError(
                f"Cannot save {settings_path}: {exc}. Check file permissions and try again."
            ) from exc
        except TimeoutError as exc:
            raise TimeoutError(
                f"Cannot save {settings_path}: {exc}. Try again in a moment."
            ) from exc
        except OSError as exc:
            raise OSError(
                f"Cannot save {settings_path}: {exc}. Fix the file path and try again."
            ) from exc
    if updates.keys() & {"agent.draft_force_delivery", "agent.draft_force_minutes"}:
        try:
            from . import draftdelivery

            draftdelivery.dismiss_force_notice(data_root)
        except OSError:
            pass
    result = saved[0]
    state = server_log_limit_state(data_root, retry_absent=False)
    result[SERVER_LOG_KEEP_DAYS] = state.days
    result[SERVER_LOG_MAX_MB] = state.max_mb
    return result


def describe(data_root: Path) -> dict[str, Any]:
    """The Settings page payload: specs grouped, with current values."""
    values = load(data_root)
    limit_state = server_log_limit_state(data_root)
    values[SERVER_LOG_KEEP_DAYS] = limit_state.days
    values[SERVER_LOG_MAX_MB] = limit_state.max_mb
    groups: dict[str, list[dict[str, Any]]] = {}
    for spec in SPECS:
        entry = asdict(spec)
        entry["value"] = values[spec.key]
        if spec.key in (SERVER_LOG_KEEP_DAYS, SERVER_LOG_MAX_MB) and not limit_state.known:
            entry["unknown"] = True
            entry["unknown_reason"] = limit_state.reason
        groups.setdefault(spec.group, []).append(entry)
    try:
        history_bytes = (data_root / "terminal" / "typing.csv").stat().st_size
    except OSError:
        history_bytes = None
    return {
        "typing_history_bytes": history_bytes,
        "server_log_limit": {
            "known": limit_state.known,
            "days": limit_state.days,
            "max_mb": limit_state.max_mb,
            "source": limit_state.source,
            "reason": limit_state.reason,
        },
        "groups": [
            {"name": name, "settings": entries}
            for name, entries in groups.items()
        ],
        "file": str(data_root / SETTINGS_FILENAME),
    }
