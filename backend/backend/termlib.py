"""Terminals: what they are, where they live, what runs in them.

A terminal is a row in ``<data root>/terminal/sessions.json`` — its id, its
label, the project and folder it opened in, the command it was opened for
(a resume, a start on a task, or none), and the agent and task it belongs
to. The shell itself lives in one of two places (setting ``terminal.keep``):

- **tmux** (the default when tmux is installed): each terminal is a session
  on Slightly Parallel's own tmux socket (``tmux -L sp-<hash of the data root>``), with no status bar and
  the mouse wheel scrolling its history. The browser attaches to it through
  a pty; a closed tab, a reload or a server restart detaches, and the next
  look attaches again — an agent in it keeps working meanwhile.
- **plain**: a pty the server holds (routers/terminal.py); it ends with the
  server.

On Windows every terminal is plain: the pty is a ConPTY (conpty.py, through
pywinpty) and the shell is PowerShell 7, else Windows PowerShell, else cmd.
tmux does not exist there, so nothing survives a server restart, there is no
server-side history (capture, pos, bottom answer 409 as for any plain
terminal) and Restore never offers anything. A command typed into a terminal
is built for the shell it is typed into (``family_of``).

What runs in a terminal is read, not guessed: tmux says the program in the
foreground and when the terminal last printed; the capture hook records the
terminal an agent was started in (``SP_TERMINAL`` → chat meta
``terminal``) and when the agent last finished an answer (``last_stop``).
From those, each terminal has a state:

- ``shell``   — a prompt, nothing running;
- ``working`` — a program is running and printing;
- ``waiting`` — an agent is running and has finished its answer, or has
  printed nothing for a while: your turn;
- ``running`` — any other program, quiet (a dev server, a watcher);
- ``ended``   — the terminal is gone.

The terminal folder is left out of the file watcher and of backups.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
import operator
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Literal, Mapping, TypeGuard

from . import hookshared, request_profile
from .csvio import read_rows
from .docs_md import resolve_under
from .file_safety import (FILE_LOCK_TIMEOUT_S, STAMP_SETTLED_S, FileSafetyError, acquire_flock, atomic_write, edit_json,
                          lock_path, safe_read_json)
from . import chatstore, termlog
from .tablink import WatchedReads

if TYPE_CHECKING:
    from .terminal_limit import DisplayProcesses


log = logging.getLogger("sp.terminal")

FOLDER = "terminal"
REGISTRY = "sessions.json"
SOCKET = "sp"
OLD_SOCKET = "merkhet"  # the socket's name before the product was renamed
PREFIX = "mk-"
QUIET_SECONDS = 4            # printed nothing this long: not working any more
SHELLS = {"bash", "zsh", "sh", "fish", "dash", "ksh", "tmux", "login",
          # Windows' shells, as foreground_of_pid names them (no ".exe").
          "pwsh", "powershell", "cmd"}
#: Windows: every terminal is a plain ConPTY, and commands are built for its shell.
WINDOWS = os.name == "nt"
TMUX_CONF = """\
# Slightly Parallel's own tmux: invisible, the browser is the window.
set -g status off
set -g mouse on
set -g history-limit 50000
set -g default-terminal "xterm-256color"
set -ga terminal-overrides ",xterm-256color:Tc"
set -g escape-time 0
set -g focus-events on
set -g set-clipboard on
set -g window-size latest
set -g aggressive-resize on
# Two views of one terminal at two sizes: the one typed in last sets the
# size, and the other's spare room is left blank, not dotted.
set -g fill-character " "
# tmux's own marks in the terminal's calm palette, not its default yellow:
# the scrolled-up position and a copy selection wear the screen's teal
# selection; the edge a wider view draws is a quiet line.
set -g mode-style "fg=#E6E8EB,bg=#1F4A40"
set -g pane-border-style "fg=#2A2E35"
set -g pane-active-border-style "fg=#2A2E35"
# A middle click is the page's paste (the browser pastes the selection into
# the terminal), never tmux's too: its default pastes its own buffer as well,
# and a line just copied in the terminal reached the shell twice, glued.
# A program that reads the mouse still gets the click.
bind -n MouseDown2Pane select-pane -t = \\; if -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M"
# Leave the selection on screen until the operator asks to copy it. A
# program which reads the mouse still receives its own drag and clicks.
unbind -T copy-mode MouseDragEnd1Pane
unbind -T copy-mode-vi MouseDragEnd1Pane
# tmux moves to the mouse cell before a copy-mode command. Newer tmux
# freezes selection endpoints on release. Reactivate the end, then restore
# the view captured before other-end moves it so the same mouse cell names
# the same line. run-shell -C expands the view and runs only tmux commands.
bind -T copy-mode S-MouseDown1Pane if-shell -F '#{&&:#{selection_present},#{&&:#{==:#{selection_active},0},#{!=:#{copy_position},}}}' {
    run-shell -C 'send-keys -X other-end ; send-keys -X goto-line #{copy_position} ; send-keys -X rectangle-off ; send-keys -X stop-selection'
} { send-keys -X rectangle-off }
bind -T copy-mode-vi S-MouseDown1Pane if-shell -F '#{&&:#{selection_present},#{&&:#{==:#{selection_active},0},#{!=:#{copy_position},}}}' {
    run-shell -C 'send-keys -X other-end ; send-keys -X goto-line #{copy_position} ; send-keys -X rectangle-off ; send-keys -X stop-selection'
} { send-keys -X rectangle-off }
bind -T copy-mode C-c send-keys -X cancel \\; send-keys C-c
bind -T copy-mode-vi C-c send-keys -X cancel \\; send-keys C-c
bind -T copy-mode DoubleClick1Pane select-pane \\; send-keys -X select-word
bind -T copy-mode-vi DoubleClick1Pane select-pane \\; send-keys -X select-word
bind -T copy-mode TripleClick1Pane select-pane \\; send-keys -X select-line
bind -T copy-mode-vi TripleClick1Pane select-pane \\; send-keys -X select-line
bind -n DoubleClick1Pane select-pane -t = \\; if -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send-keys -M } { copy-mode -H ; send-keys -X select-word }
bind -n TripleClick1Pane select-pane -t = \\; if -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send-keys -M } { copy-mode -H ; send-keys -X select-line }
# The wheel over a full-screen program that does not read the mouse (less,
# man, vim without mouse=a) moves it by arrow keys, as GNOME Terminal does.
# tmux's default enters copy mode there, which has no history on that
# screen: the wheel did nothing at all. A line per wheel report; the page
# sends one report per row the wheel moved.
bind -n WheelUpPane if -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send -M } { if -F "#{alternate_on}" { send -t = Up } { copy-mode -e } }
bind -n WheelDownPane if -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send -M } { if -F "#{alternate_on}" { send -t = Down } }
"""

class _AgentLinks(dict[str, dict[str, Any]]):
    """Live associations and their separate history from the same capture snapshot."""

    def __init__(self) -> None:
        super().__init__()
        self.remembered: dict[str, tuple[str, str]] = {}
        self.moved: dict[str, tuple[str, dict[str, str]]] = {}


_link_lock = threading.Lock()
_link_refreshing: dict[Path, int] = {}
_link_cache: tuple[Path | None, float, dict[str, dict[str, Any]]] = (None, 0.0, {})


_LinkMetadataCache = dict[str, tuple[tuple[int, ...], dict[str, Any] | None]]
_link_meta_cache: tuple[Path | None, _LinkMetadataCache] = (None, {})

#: The page's polls read the links by how recently each chat changed.
#: A chat changed in the last LINK_HOT_S, a chat that names a live tab, a new
#: chat and a chat the file watcher reported are looked at on every read.
#: Every other chat is looked at again within LINK_COLD_S: the read that
#: comes this long after the last complete one is complete again.
#: While the file watcher runs, a poll looks only at what it reported (and at
#: new chats): each look waits for the interpreter behind a busy thread, and
#: hundreds of them made a poll wait seconds. An event that never came is made
#: up for by the complete read.
LINK_HOT_S = 600.0
LINK_COLD_S = WatchedReads.COLD_S
#: A folder's list of chats is used again only when the folder was last
#: changed this long before it was listed (file times move in steps).
LINK_SETTLED_S = 2.0
_LINK_WALKS_KEPT = 8
_LINK_TOUCHED_KEPT = 4096
_link_clock = time.time


@dataclass
class _LinkWalk(WatchedReads):
    """What the reads of one data root's links last saw; ``touched`` are meta.json paths."""

    folders: dict[str, tuple[tuple[int, int, int], float, list[str]]] = field(default_factory=dict)
    unlinked: frozenset[str] = frozenset()                # live tabs with an agent in front and no link


_link_walks: dict[Path, _LinkWalk] = {}
_link_watchers: dict[Path, Callable[[], bool]] = {}
_link_recent_cache: tuple[Path | None, float, dict[str, dict[str, Any]]] = (None, 0.0, {})


def watch_links(root: Path, alive: Callable[[], bool] | None) -> None:
    """A file watcher began to report this data root's changes (``alive``:
    does it still run), or None: it stopped. What changed before it began was
    not reported, so the next read looks at every chat."""
    with _link_lock:
        if alive is None:
            _link_watchers.pop(root, None)
        else:
            _link_watchers[root] = alive
        if (walk := _link_walks.get(root)) is not None:
            walk.complete_due = True


def link_file_changed(path: str) -> None:
    """The file watcher saw a chat's meta.json change: the next read of the
    links looks at it. Called from the watcher's thread."""
    with _link_lock:
        for walk in _link_walks.values():
            if len(walk.touched) >= _LINK_TOUCHED_KEPT:
                walk.touched.clear()
                walk.complete_due = True
            walk.touched.add(path)


def _link_folder_names(walk: _LinkWalk | None, path: str, complete: bool) -> list[str]:
    """The folders in ``path``; from the last listing when the folder has not changed since."""
    if walk is None:
        return chatstore.folder_names(path)
    try:
        st = os.stat(path)
    except OSError:
        walk.folders.pop(path, None)
        return []
    stamp = (st.st_dev, st.st_ino, st.st_mtime_ns)
    kept = walk.folders.get(path)
    if not complete and kept is not None and kept[0] == stamp and st.st_mtime_ns / 1e9 + LINK_SETTLED_S < kept[1]:
        return kept[2]
    listed_at = _link_clock()  # before the listing: a change after it is newer than what is kept
    names = chatstore.folder_names(path)
    walk.folders[path] = (stamp, listed_at, names)
    return names


def _link_chats(root: Path, walk: _LinkWalk | None, complete: bool) -> Iterator[tuple[str, str]]:
    """``(agent, folder as text)`` for every chat folder: the folders and the order of
    ``chatstore.iter_chats(root, sort=False)``. With ``walk`` and not ``complete``,
    a folder that has not changed since its last listing is not listed again."""
    base = os.path.join(root, chatstore.PROJECTS)
    for project in _link_folder_names(walk, base, complete):
        chats = os.path.join(base, project, chatstore.CHATS)
        for agent in _link_folder_names(walk, chats, complete):
            if not agent.startswith(chatstore.INCOMING):
                yield agent, os.path.join(chats, agent)


# ---------------------------------------------------------------------------
# Places
# ---------------------------------------------------------------------------


def folder(data_root: Path) -> Path:
    p = Path(data_root) / FOLDER
    p.mkdir(parents=True, exist_ok=True)
    return p


def registered_project_dirs(data_root: Path) -> dict[str, Path]:
    """project code → source folder, from integrations.csv (the Setup page).

    These folders are the allowlist for where a terminal may open.
    """
    out: dict[str, Path] = {}
    for row in read_rows(Path(data_root) / "integrations.csv"):
        code = (row.get("project") or "").strip()
        raw = (row.get("path") or "").strip()
        if code and raw:
            out[code] = Path(raw)
    return out


def resolve_cwd(data_root: Path, project: str, cwd: str = "") -> Path:
    """Where a terminal opens: ``cwd`` when it lies under a registered project
    folder (or the data root), else the project's folder, else the data root."""
    projects = registered_project_dirs(data_root)
    if cwd:
        for root in (*projects.values(), Path(data_root)):
            # Resolved, both: `..` and symlinks must not walk out of the allowlist.
            got = Path(cwd).resolve() if Path(cwd).is_absolute() else None
            base = root.resolve()
            if got is not None and got.is_dir() and (got == base or base in got.parents):
                return got
            resolved = resolve_under(root, cwd)
            if resolved is not None and resolved.is_dir():
                return resolved
    candidate = projects.get(project)
    if candidate is not None and candidate.is_dir():
        return candidate
    return Path(data_root)


# ---------------------------------------------------------------------------
# tmux
# ---------------------------------------------------------------------------


def tmux_path() -> str | None:
    """tmux, where it can hold a terminal. Never on Windows: a tmux from MSYS
    or Cygwin on the PATH cannot hold a native Windows shell."""
    return None if WINDOWS else shutil.which("tmux")


def tmux_version() -> str:
    t = tmux_path()
    if not t:
        return ""
    try:
        return subprocess.run([t, "-V"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=READ_TIMEOUT).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _tmux_user_dir(fallback: str) -> Path:
    base = Path(os.environ.get("TMUX_TMPDIR") or fallback)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return base / f"tmux-{uid}"


def _socket_dir() -> Path:
    """Keep draft-editor launchers at the paths inherited by existing sessions."""
    return _tmux_user_dir(tempfile.gettempdir())


def socket_of(data_root: Path) -> str:
    """Each data root its own tmux socket: a test's terminals never meet yours.
    A server still running under the old name (terminals opened before the
    rename) is kept talking to until it is gone, so no session is lost."""
    tail = hashlib.sha1(str(Path(data_root).resolve()).encode()).hexdigest()[:8]
    new, old = f"{SOCKET}-{tail}", f"{OLD_SOCKET}-{tail}"
    sockets = _tmux_user_dir("/tmp")
    if (sockets / old).exists() and not (sockets / new).exists():
        return old
    return new


def tmux_argv(data_root: Path, *args: str) -> list[str]:
    conf = folder(data_root) / "tmux.conf"
    if not conf.exists() or conf.read_text(encoding="utf-8") != TMUX_CONF:
        atomic_write(conf, TMUX_CONF, fsync=False)
        # A tmux already running reads the new settings now, not at its next start.
        try:
            subprocess.run([tmux_path() or "tmux", "-L", socket_of(data_root), "source-file", str(conf)],
                           capture_output=True, timeout=READ_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            pass
    # A flag added here must be in ultralog._TMUX_FLAGS_WITH_VALUE too: the Ultra-log finds the command behind them.
    return [tmux_path() or "tmux", "-L", socket_of(data_root), "-f", str(conf), *args]


#: How long a tmux command may take. tmux answers in milliseconds; one that
#: takes longer is a server busy dying (the last session ended, a kill-server)
#: or stuck. A read (list-panes, has-session, display-message) runs on every
#: poll of the terminal list and must not hold it: 2 s. A capture of up to
#: CAPTURE_MAX_LINES lines, and a write (new-session, send-keys, load-buffer,
#: kill-session), wait 5 s.
READ_TIMEOUT = 2.0
WRITE_TIMEOUT = 5.0
TMUX_START_ATTEMPTS = 4
TMUX_START_RETRY_STEP_S = 0.05
SHELL_PROMPT_TIMEOUT_S = 4.0
SHELL_PROMPT_POLL_INTERVAL_S = 0.15
CODEX_HELP_TIMEOUT_S = 2
FOREGROUND_PS_TIMEOUT_S = 2
RESTORE_VERIFY_SECONDS = 5.0
RESTORE_SETTLE_SECONDS = 0.75


CWD_CONTROL_ERROR = "The terminal folder contains a control character or line break."


def cwd_has_controls(cwd: str) -> bool:
    return any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in cwd)


class CwdChangedError(ValueError):
    """The terminal could not open in the folder the operator confirmed."""

    def __init__(self):
        super().__init__("The terminal folder changed or is unavailable. Select it again.")


class CwdControlError(ValueError):
    def __init__(self):
        super().__init__(CWD_CONTROL_ERROR)


@dataclass(frozen=True)
class ConfirmedFolder:
    path: str


def confirm_folder(value: object) -> ConfirmedFolder:
    """Check the exact physical directory the operator chose."""
    cwd = value.path if isinstance(value, ConfirmedFolder) else value
    if not isinstance(cwd, str) or not cwd:
        raise CwdChangedError()
    if cwd_has_controls(cwd):
        raise CwdControlError()
    try:
        resolved = Path(cwd).resolve(strict=True)
        available = resolved.is_dir()
    except (OSError, RuntimeError, ValueError):
        raise CwdChangedError() from None
    if str(resolved) != cwd or not available:
        raise CwdChangedError()
    return ConfirmedFolder(cwd)


def confirmed_folder_for(row: dict[str, Any]) -> ConfirmedFolder | None:
    return confirm_folder(row.get("cwd")) if row.get("strict_cwd") else None


class CommandMayHaveRun(FileSafetyError):
    """The registry stayed busy after the terminal's command was sent: the
    session was ended again, and what the command did was not."""


class TmuxError(RuntimeError):
    """tmux did not answer in time, or could not be run. A write lets it
    reach the route, which answers 503 with this message; a read never sees
    it (tmux_read)."""


def tmux(data_root: Path, *args: str, timeout: float | None = None, input: str | None = None,
         running_only: bool = False) -> subprocess.CompletedProcess:
    """A tmux command. A failing command comes back with its returncode; a
    tmux that does not answer in `timeout` seconds (WRITE_TIMEOUT) raises TmuxError.
    `running_only`: for a server that already runs; none is started and no config is loaded."""
    return _tmux(data_root, args, timeout=WRITE_TIMEOUT if timeout is None else timeout, input=input,
                 read_only=running_only)


def _tmux(data_root: Path, args: tuple[str, ...], *, timeout: float, input: str | None = None,
          read_only: bool = False) -> subprocess.CompletedProcess:
    cmd = args[0] if args else "tmux"
    t0 = time.perf_counter()
    try:
        # Reads talk to an existing server without creating or loading its config.
        argv = ([tmux_path() or "tmux", "-L", socket_of(data_root), *args]
                if read_only else tmux_argv(data_root, *args))
        out = subprocess.run(argv, input=input, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=timeout)
        ms = (time.perf_counter() - t0) * 1000
        termlog.REC.tmux_call(cmd, ms)
        return out
    except subprocess.TimeoutExpired:
        ms = (time.perf_counter() - t0) * 1000
        termlog.REC.tmux_call(cmd, ms, timed_out=True)
        raise TmuxError(f"tmux did not answer in {timeout:g} s ({args[0] if args else 'tmux'})") from None
    except OSError as exc:
        raise TmuxError(f"tmux could not run: {exc}") from None


def tmux_read(data_root: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    """A tmux read that never raises: a tmux that is slow, dying or gone
    answers like a session that is not there — returncode 1, nothing on
    stdout — so the terminal list, the restore offer and a capture answer
    from the registry instead of failing."""
    try:
        return _tmux(data_root, args, timeout=READ_TIMEOUT if timeout is None else timeout, read_only=True)
    except TmuxError as exc:
        log.info("%s: read as no answer", exc)
        return subprocess.CompletedProcess(list(args), 1, "", str(exc))


#: What a tmux client says when the server it reached went away under it.
#: tmux's server quits when its last session ends; a client that connects in
#: that moment talks to a server already on its way out and exits 1.
SERVER_GOING = ("server exited unexpectedly", "lost server")


def tmux_starting(data_root: Path, *args: str, tries: int = TMUX_START_ATTEMPTS) -> subprocess.CompletedProcess:
    """A command that starts tmux's server when none runs (new-session).
    Right after the last terminal closes, the old server may still take the
    connection and then quit: the command is lost, not refused. It is sent
    again, after a moment, to the next server — at most `tries` times, and
    only for that failure; any other error is raised at once."""
    for i in range(tries):
        got = tmux(data_root, *args)
        if got.returncode == 0:
            return got
        if i == tries - 1 or not any(s in (got.stderr or "") for s in SERVER_GOING):
            break
        log.info("tmux's server was going away as a terminal opened: sent again (%s)", (got.stderr or "").strip())
        time.sleep(TMUX_START_RETRY_STEP_S * (i + 1))
    raise subprocess.CalledProcessError(got.returncode, got.args, got.stdout, got.stderr)


def scrollback_of(settings: dict[str, Any]) -> int:
    """The lines a new terminal keeps (Settings › Terminal history)."""
    try:
        return max(1000, min(200_000, int(settings.get("terminal.scrollback", 50_000))))
    except (TypeError, ValueError):
        return 50_000


#: Each colour scheme's text and ground, as the page's xterm draws them
#: (frontend/src/features/terminal/schemes.ts holds the whole scheme; a test
#: there checks these agree).
SCHEME_COLOURS: dict[str, tuple[str, str]] = {
    "sp-now": ("#E6E8EB", "#0E1013"),
    "sp-graphite": ("#D3D9D6", "#171B1E"),
    "sp-paper": ("#1F2522", "#F6F5F1"),
    "catppuccin-mocha": ("#CDD6F4", "#1E1E2E"),
    "catppuccin-latte": ("#4C4F69", "#EFF1F5"),
    "tokyo-night": ("#C0CAF5", "#1A1B26"),
    "gruvbox-dark": ("#EBDBB2", "#282828"),
    "one-dark": ("#ABB2BF", "#282C34"),
    "nord": ("#D8DEE9", "#2E3440"),
    "solarized-light": ("#657B83", "#FDF6E3"),
    "dracula": ("#F8F8F2", "#282A36"),
    "rose-pine": ("#E0DEF4", "#191724"),
}


def window_style(settings: dict[str, Any]) -> str:
    """tmux's window-style for the scheme in force: the page's text and ground.

    tmux answers a program's question for the terminal's colours (OSC 10/11)
    from an attached client only, and a terminal's program starts before the
    page attaches (an agent's command is typed while the session is born, a
    restored session has no window yet). Codex asks once, at its start, and
    draws its input box in a shade of the ground it was told; told nothing,
    it draws no box at all (tk_11bd239e). With the style set, tmux answers
    at once, for every pane, whether a page is attached or not. The pane is
    painted in the same colours the page's xterm draws, so nothing shows."""
    from .app_settings import DEFAULT_TERMINAL_SCHEME

    # No scheme, or one that is gone: the default scheme, which the page draws then too.
    fg, bg = SCHEME_COLOURS.get(str(settings.get("terminal.scheme") or ""), SCHEME_COLOURS[DEFAULT_TERMINAL_SCHEME])
    return f"fg={fg},bg={bg}"


def _tmux_socket_exists(data_root: Path) -> bool:
    """Whether this data root has a tmux socket: a tmux server ran for it and
    may still run. tmux keeps its sockets under $TMUX_TMPDIR, else /tmp —
    never under $TMPDIR, which is where Python's temp folder is on macOS."""
    return (_tmux_user_dir("/tmp") / socket_of(data_root)).exists()


def apply_scheme_at_start(data_root: Path, settings: dict[str, Any]) -> None:
    """The scheme in force for the terminals that outlived the last server:
    their tmux still holds the colours it was last told, and the scheme may
    be another since (a new default, a settings.json edited by hand). With no
    tmux socket for this data root nothing is run. With one, a single tmux
    call, sent to a server that is already running: a socket left by a server
    that is gone answers «no server running» and starts nothing."""
    if not tmux_path() or not _tmux_socket_exists(data_root):
        return
    try:
        tmux(data_root, "set-option", "-g", "window-style", window_style(settings), running_only=True)
    except TmuxError as exc:
        log.info("the terminals' colours were not set at start: %s", exc)


def apply_scheme(data_root: Path, settings: dict[str, Any]) -> None:
    """A new scheme for the terminals already open: tmux's panes (and its
    answers) take its colours. Nothing when no tmux server runs: the next
    terminal sets them as it opens."""
    if not tmux_path():
        return
    try:
        tmux(data_root, "set-option", "-g", "window-style", window_style(settings))
    except TmuxError as exc:
        log.info("the terminals' colours were not set: %s", exc)


# ---------------------------------------------------------------------------
# Opening a path the terminal printed, in the operator's editor
# ---------------------------------------------------------------------------

#: The editors a printed path can open in, by their command-line launchers.
#: `{target}` is `path:line:col`; every one of these understands it.
EDITORS: dict[str, tuple[str, tuple[str, ...]]] = {
    "vscode": ("code", ("-g", "{target}")),
    "cursor": ("cursor", ("-g", "{target}")),
    "windsurf": ("windsurf", ("-g", "{target}")),
    "zed": ("zed", ("{target}",)),
    "sublime": ("subl", ("{target}",)),
}


def editor_of(settings: dict[str, Any]) -> str:
    """The editor paths open in: the chosen one if installed, the first
    installed one for "auto", "" when off or none is found."""
    choice = str(settings.get("terminal.editor", "auto"))
    if choice == "off":
        return ""
    names = list(EDITORS) if choice == "auto" else [choice]
    return next((n for n in names if n in EDITORS and shutil.which(EDITORS[n][0])), "")


def tmux_pane_cwd(data_root: Path, sid: str, *, expected_pid: int | None = None) -> str:
    if expected_pid is not None:
        out = tmux_read(data_root, "display-message", "-p", "-t", "=" + PREFIX + sid + ":",
                        "#{pane_pid}\t#{pane_current_path}")
        pid, _, cwd = out.stdout.removesuffix("\n").partition("\t")
        return cwd if out.returncode == 0 and pid == str(expected_pid) else ""
    out = tmux_read(data_root, "display-message", "-p", "-t", PREFIX + sid, "#{pane_current_path}")
    return out.stdout.removesuffix("\n") if out.returncode == 0 else ""


def observed_cwd(data_root: Path, sid: str, *, expected_pid: int | None = None) -> str | None:
    """Report only what tmux observed, without a fallback to the startup directory."""
    observed = (tmux_pane_cwd(data_root, sid) if expected_pid is None else
                tmux_pane_cwd(data_root, sid, expected_pid=expected_pid))
    return observed if observed and not cwd_has_controls(observed) else None


def pane_dir(data_root: Path, row: dict[str, Any]) -> Path:
    """Where the terminal's shell stands now — after any `cd` — so a relative
    path it printed resolves where it was printed. A plain terminal (or a
    pane tmux cannot answer for) falls back to the folder it opened in."""
    if row.get("backend") == "tmux":
        here = tmux_pane_cwd(data_root, str(row["id"]))
        if here and Path(here).is_dir():
            return Path(here)
    return Path(str(row.get("cwd") or Path.home()))


def resolve_printed(data_root: Path, row: dict[str, Any], raw: str) -> Path | None:
    """A path as printed (relative, ~/…, or absolute) → the file, if it exists."""
    text = raw.strip()
    if not text or "\0" in text or len(text) > 1024:
        return None
    p = Path(os.path.expanduser(text))
    if not p.is_absolute():
        p = pane_dir(data_root, row) / p
    try:
        p = p.resolve()
    except OSError:
        return None
    return p if p.exists() else None


def open_in_editor(editor: str, path: Path, line: int = 0, col: int = 0) -> None:
    """Start the editor on `path` at `line:col` — a fixed argument list, never
    a shell; detached, so the editor outlives nothing of ours."""
    binary, args = EDITORS[editor]
    target = str(path) + (f":{line}" if line > 0 else "") + (f":{col}" if line > 0 and col > 0 else "")
    _spawn([shutil.which(binary) or binary, *(a.replace("{target}", target) for a in args)])


def _spawn(argv: list[str]) -> None:
    """Start a program and let it go (the tests watch this seam)."""
    subprocess.Popen(  # noqa: S603 — fixed argv, never a shell
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def to_bottom(data_root: Path, sid: str) -> None:
    """Leave the pane's copy mode — the view jumps back to the newest line."""
    tmux(data_root, "send-keys", "-X", "-t", PREFIX + sid, "cancel")


def copy_selection(data_root: Path, sid: str) -> str | None:
    """Return the selected bytes from our buffer, even if OSC 52 is blocked."""
    prefix = f"sp-copy-{secrets.token_hex(8)}-"
    out = tmux(data_root, "if-shell", "-F", "-t", PREFIX + sid, "#{selection_present}",
               f"send-keys -X copy-selection-and-cancel {prefix} ; display-message -p copied")
    if out.returncode != 0:
        raise TmuxError((out.stderr or "").strip() or "tmux selection could not be copied")
    if out.stdout.strip() != "copied":
        return None
    buffers = tmux(data_root, "list-buffers", "-F", "#{buffer_name}")
    name = next((line for line in buffers.stdout.splitlines() if line.startswith(prefix)), None)
    if not name:
        raise TmuxError("tmux did not save the copied selection")
    contents = tmux(data_root, "save-buffer", "-b", name, "-")
    if contents.returncode != 0:
        raise TmuxError((contents.stderr or "").strip() or "tmux selection could not be read")
    return contents.stdout


def cancel_selection(data_root: Path, sid: str) -> None:
    """Leave copy mode if it currently holds a selection."""
    out = tmux(data_root, "if-shell", "-F", "-t", PREFIX + sid, "#{selection_present}",
               "send-keys -X cancel")
    if out.returncode != 0:
        raise TmuxError((out.stderr or "").strip() or "tmux selection could not be cancelled")


def uses_tmux(settings: dict[str, Any]) -> bool:
    # False on Windows whatever the setting says: tmux_path() is None there.
    return settings.get("terminal.keep", "tmux") == "tmux" and tmux_path() is not None


# ---------------------------------------------------------------------------
# The shell a terminal runs, and the family its commands are written for
# ---------------------------------------------------------------------------

#: How commands are quoted: bash ($'…'), PowerShell, or cmd.
FAMILIES = ("bash", "powershell", "cmd")
CONFIRMED_CWD_ENV = "SP_TERMINAL_CONFIRMED_CWD"
CONFIRMED_PYTHON_ENV = "SP_TERMINAL_SERVER_PYTHON"
WINDOWS_CWD_CHECK = (
    "import os, sys; from pathlib import Path; "
    "here = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd(); "
    f"sys.exit(str(here.resolve(strict=True)) != os.environ['{CONFIRMED_CWD_ENV}'])"
)


def windows_shell(which=shutil.which, env: Mapping[str, str] | None = None) -> list[str]:
    """The shell a Windows terminal runs, as argv: PowerShell 7 (pwsh), else
    Windows PowerShell, else cmd (%ComSpec%). Its output is UTF-8: PowerShell
    sets its console encodings at start, cmd switches to code page 65001.
    There is no setting for it: $SHELL on Windows is Git Bash's, a Unix path."""
    env = os.environ if env is None else env
    for name in ("pwsh", "powershell"):
        exe = which(name)
        if exe:
            # A bare string (no quotes, no $ the command line could take):
            # -EncodedCommand is UTF-16LE base64, as PowerShell documents.
            utf8 = ("$OutputEncoding = [Console]::InputEncoding = [Console]::OutputEncoding"
                    " = New-Object System.Text.UTF8Encoding $false")
            packed = base64.b64encode(utf8.encode("utf-16-le")).decode("ascii")
            return [exe, "-NoLogo", "-NoExit", "-EncodedCommand", packed]
    comspec = env.get("ComSpec") or env.get("COMSPEC") or which("cmd") or "cmd.exe"
    return [comspec, "/K", "chcp 65001>nul"]


def plain_shell() -> list[str]:
    """argv of the shell a plain terminal runs on this system."""
    if WINDOWS:
        return windows_shell()
    return [os.environ.get("SHELL") or "bash", "-l"]


def plain_shell_launch(confirmed: ConfirmedFolder | None) -> tuple[list[str], dict[str, str]]:
    shell = plain_shell()
    family = family_of(shell[0])
    if confirmed is None or family not in ("cmd", "powershell"):
        return shell, {}
    if family == "cmd":
        shell = [shell[0], "/D", "/V:OFF", *shell[1:]]
    return shell, {CONFIRMED_CWD_ENV: confirmed.path, CONFIRMED_PYTHON_ENV: sys.executable}


def family_of(shell: str) -> str:
    """The quoting family of a shell, by its program name."""
    name = Path(shell or "bash").name.lower().replace("\\", "/").rsplit("/", 1)[-1]
    name = name[:-4] if name.endswith(".exe") else name
    if name in ("pwsh", "powershell"):
        return "powershell"
    if name == "cmd":
        return "cmd"
    return "bash"


def command_family(shell: str | None = None) -> str:
    """The family the terminals' commands are built for here: bash on macOS
    and Linux (typed_form hands a command to bash in other shells), the
    shell's own on Windows, where there is no bash to hand it to."""
    return family_of(shell or plain_shell()[0]) if WINDOWS else "bash"


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------


def registry_path(data_root: Path) -> Path:
    # Not folder(): reading the list must not create the terminal folder.
    return Path(data_root) / FOLDER / REGISTRY


def rows(data_root: Path, *, require_readable: bool = False) -> list[dict[str, Any]]:
    """Read the registry. An unconfirmed close must distinguish errors from absence."""
    p = registry_path(data_root)
    try:
        if not require_readable and not p.exists():
            return []
        data = safe_read_json(p)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        if require_readable:
            raise
        return []
    sessions = data.get("sessions", []) if isinstance(data, dict) else None
    if not isinstance(sessions, list):
        if require_readable:
            raise ValueError("invalid terminal registry")
        return []
    return [row for row in sessions if isinstance(row, dict)]


def get(data_root: Path, sid: str, *, require_readable: bool = False) -> dict[str, Any] | None:
    return next((r for r in rows(data_root, require_readable=require_readable) if r.get("id") == sid), None)


_REGISTRY_GEN_LOCK = threading.Lock()
_REGISTRY_GEN = 0


def registry_generation() -> int:
    """Monotonic counter bumped on every in-process registry mutation."""
    with _REGISTRY_GEN_LOCK:
        return _REGISTRY_GEN


def _bump_registry_generation() -> int:
    global _REGISTRY_GEN
    with _REGISTRY_GEN_LOCK:
        _REGISTRY_GEN += 1
        return _REGISTRY_GEN


#: Opening and closing wait this long for the registry. The write under its lock
#: waits for the disk: 18 s on 23 Dec 2026, while three closes gave up after 5.
OPEN_CLOSE_WAIT_S = 20.0


def _edit(data_root: Path, change, *, timeout_s: float = FILE_LOCK_TIMEOUT_S) -> Any:
    folder(data_root)  # a write makes the folder; a read never does
    out: list[Any] = []

    def apply(doc: Any) -> dict:
        doc = doc if isinstance(doc, dict) else {}
        sessions = [r for r in doc.get("sessions") or [] if isinstance(r, dict)]
        out.append(change(sessions))
        return {"sessions": sessions}

    edit_json(registry_path(data_root), apply, timeout_s=timeout_s)
    _bump_registry_generation()
    return out[0] if out else None


def _update_row(sessions: list[dict[str, Any]], sid: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    for i, row in enumerate(sessions):
        if row.get("id") == sid:
            sessions[i] = {**row, **fields, "id": sid}
            return sessions[i]
    return None


def update(data_root: Path, sid: str, fields: dict[str, Any], *, opening: bool = False) -> dict[str, Any] | None:
    """Change an existing session under the registry lock, or report that it is gone."""
    return _edit(data_root, lambda sessions: _update_row(sessions, sid, fields),
                 timeout_s=OPEN_CLOSE_WAIT_S if opening else FILE_LOCK_TIMEOUT_S)


def record_opened(data_root: Path, stamps: dict[str, float]) -> None:
    """Persist last-opened times for the views that still have a row."""
    if not registry_path(data_root).is_file():
        return

    def apply(sessions: list[dict[str, Any]]) -> None:
        for row in sessions:
            sid = row.get("id")
            stamp = stamps.get(sid) if isinstance(sid, str) else None
            if stamp is None:
                continue
            previous = row.get("last_opened")
            if not isinstance(previous, (int, float)) or stamp > previous:
                row["last_opened"] = stamp

    _edit(data_root, apply)


def put(data_root: Path, row: dict[str, Any]) -> dict[str, Any]:
    def change(sessions: list[dict[str, Any]]) -> dict[str, Any]:
        found = _update_row(sessions, row["id"], row)
        if found is not None:
            return found
        sessions.append(row)
        return row
    return _edit(data_root, change, timeout_s=OPEN_CLOSE_WAIT_S)


def forget(data_root: Path, sid: str) -> bool:
    def change(sessions: list[dict[str, Any]]) -> bool:
        n = len(sessions)
        sessions[:] = [r for r in sessions if r.get("id") != sid]
        return len(sessions) < n
    return bool(_edit(data_root, change, timeout_s=OPEN_CLOSE_WAIT_S))


SAFE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


def new_id() -> str:
    return "t" + secrets.token_hex(4)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


#: The longest text one argument carries on Windows: cmd.exe takes a command
#: line of 8191 characters, and an npm-installed agent is a .cmd that cmd runs.
WINDOWS_ARG_MAX = 7000


def windows_arg_text(text: str) -> str:
    """Text that stays one argument on its way through PowerShell or cmd to a
    Windows program, and through cmd again when that program is a .cmd (an
    npm-installed claude or codex). Control characters are dropped, a line
    break or tab becomes a space (a newline ends a cmd line), a double quote
    becomes a single one (Windows PowerShell and a .cmd both split an
    argument at an inner "), and % becomes the full-width ％ (cmd expands
    %NAME% even inside quotes). Cut at WINDOWS_ARG_MAX, and without a
    trailing backslash, which would escape the quote a program's command
    line closes the argument with."""
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    text = text.replace('"', "'").replace("%", "\uff05")
    return text[:WINDOWS_ARG_MAX].rstrip("\\")


def ps_quote(text: str, *, literal: bool = False) -> str:
    """One PowerShell argument holding `text`: single quotes, where nothing is
    expanded and a quote is written twice (PowerShell also reads the curly
    single quotes as quotes). `literal`: a path, kept as it is otherwise."""
    body = text if literal else windows_arg_text(text)
    return "'" + re.sub("['\u2018\u2019\u201a\u201b]", lambda m: m.group(0) * 2, body) + "'"


def cmd_quote(text: str, *, literal: bool = False) -> str:
    """One cmd argument holding `text`: double quotes, inside which & | < > ^
    are plain characters; windows_arg_text took out the " and % that could
    still act. `literal`: a path (a Windows path has no ")."""
    return '"' + (text.replace('"', "") if literal else windows_arg_text(text)) + '"'


def quote_for(family: str, text: str) -> str:
    """`text` as one argument of a command in `family`."""
    if family == "powershell":
        return ps_quote(text)
    if family == "cmd":
        return cmd_quote(text)
    return ansi_quote(text)


def ansi_quote(text: str, *, literal: bool = False) -> str:
    """One line of bash that holds text with escapes. A literal path keeps
    its control characters as escapes. Prompt text omits terminal keys."""
    if not literal:
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
    body = text.replace("\\", "\\\\").replace("'", "\\'")
    if literal:
        body = re.sub(r"[\x00-\x1f\x7f]", lambda match: f"\\x{ord(match.group()):02x}", body)
    else:
        body = body.replace("\n", "\\n").replace("\r", "").replace("\t", "\\t")
    return f"$'{body}'"


def launch_in_cwd(command: str, cwd: str, family: str, *, exec_into: bool = False) -> str:
    """Check the confirmed directory inside the shell just before the command."""
    if family == "powershell":
        # Resolve the provider path with the same interpreter that approved it.
        check = f"& $env:{CONFIRMED_PYTHON_ENV} -I -c {ps_quote(WINDOWS_CWD_CHECK, literal=True)} (Get-Location).ProviderPath"
        return (
            f"Set-Location -LiteralPath {ps_quote(cwd, literal=True)}; if ($?) {{ "
            f"{check}; if ($? -and $LASTEXITCODE -eq 0) {{ {command} }} }}"
        )
    if family == "cmd":
        # The PTY provides the literal path with delayed expansion off.
        check = f'"%{CONFIRMED_PYTHON_ENV}%" -I -c "{WINDOWS_CWD_CHECK}"'
        return f'pushd "%{CONFIRMED_CWD_ENV}%" && {check} && ({command})'
    where = ansi_quote(cwd, literal=True)
    run = f"exec {command}" if exec_into else f"({command})"
    return f"builtin cd -- {where} && {_physical_cwd_test(cwd)} && {run}"


def _physical_cwd_test(cwd: str) -> str:
    expected = ansi_quote(cwd + "\n.", literal=True)
    # The sentinel prevents command substitution from stripping trailing newlines.
    return f'[ "$(builtin pwd -P && printf .)" = {expected} ]'


def _prepend_path(folder: Path, current: str | None = None) -> str:
    """Prepend ``folder`` to PATH without introducing empty segments (which mean '.' in POSIX)."""
    existing = os.environ.get("PATH", "") if current is None else current
    parts = [str(folder), *(part for part in existing.split(os.pathsep) if part)]
    return os.pathsep.join(parts)


@lru_cache(maxsize=8)
def _codex_has_no_daemon(exe: str) -> bool:
    try:
        path = _prepend_path(Path(exe).parent)
        got = subprocess.run([exe, "--help"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=CODEX_HELP_TIMEOUT_S, check=False,
                             env={**os.environ, "PATH": path})
    except (OSError, subprocess.SubprocessError):
        return False
    return got.returncode == 0 and bool(re.search(r"^\s+--no-daemon\b", got.stdout, re.MULTILINE))


def codex_in_terminal() -> str:
    """Keep Codex hooks in the calling terminal's environment when the CLI supports it."""
    exe = shutil.which("codex")
    if not exe:
        from . import codexlimits

        exe = codexlimits.find_codex()
    return "codex --no-daemon" if exe and _codex_has_no_daemon(exe) else "codex"


_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


#: How each program is told which conversation to open (resume_command
#: writes the first way, resumed_sessions reads them all).
_RESUME_ARGS = {
    "codex": ("codex", ("resume",)),
    "claude": ("claude-code", ("-r", "--resume")),
    "opencode": ("opencode", ("--session", "-s")),
    "agy": ("antigravity", ("--conversation", "-r", "--resume")),
}


def program_stem(raw: str) -> str:
    """A program's bare name: "/usr/bin/node" and "-bash" and "codex.cmd" as typed."""
    base = raw.replace("\\", "/").rsplit("/", 1)[-1].lstrip("-").lower()
    return re.sub(r"\.(?:c?js|mjs|exe|cmd|bat)$", "", base)


def resume_command(tool: str, session_ref: str) -> str:
    # A ref starting with "-" would be read as an option of the tool.
    if not session_ref or not _SAFE_REF.match(session_ref):
        return ""
    for program, (its_tool, args) in _RESUME_ARGS.items():
        if its_tool == tool:
            return f"{codex_in_terminal() if tool == 'codex' else program} {args[0]} {session_ref}"
    return ""


#: The longest first prompt a fork command carries: one argument of a
#: command line is at most 128 KiB on Linux.
FORK_PROMPT_MAX = 100_000


def fork_command(tool: str, session_ref: str, cwd: str, prompt: str | None = None,
                 family: str | None = None) -> str:
    """Open a copy of a chat, optionally starting it with a first message.

    A first message needs the chat's folder. An interactive copy can also
    start in the current directory when no folder was recorded.
    """
    if not session_ref or not _SAFE_REF.match(session_ref):
        return ""
    if prompt is not None and (not cwd or not prompt.strip()):
        return ""
    if tool == "claude-code":
        run = f"claude -r {session_ref} --fork-session"
    elif tool == "codex":
        run = f"{codex_in_terminal()} fork {session_ref}"
    else:
        return ""
    if not cwd:
        return run
    family = family or command_family()
    if prompt is not None:
        run += " " + quote_for(family, prompt if family != "bash" else prompt[:FORK_PROMPT_MAX])
    if family == "powershell":
        # Windows PowerShell 5.1 has no &&: the run waits on Set-Location's success.
        return f"Set-Location -LiteralPath {ps_quote(cwd, literal=True)}; if ($?) {{ {run} }}"
    if family == "cmd":
        return f"cd /d {cmd_quote(cwd, literal=True)} && {run}"
    return f"cd {shlex.quote(cwd)} && {run}"


def task_prompt(task: dict[str, Any]) -> str:
    title = str(task.get("title") or "").strip()
    desc = str(task.get("description") or "").strip()
    head = f"Work on the Slightly Parallel task {task.get('id')} · {title}."
    body = f"{head}\n\n{desc[:3000]}" if desc else head
    return body


TOOL_EXECUTABLE = {"claude-code": "claude", "codex": "codex", "opencode": "opencode", "antigravity": "agy"}


def start_command(tool: str, task: dict[str, Any] | None, family: str | None = None, *,
                  model: str = "", reasoning: str = "", launch_sid: str = "") -> str:
    """Start a task or capture a new team member before SP addresses a brief."""
    shell = family or command_family()
    prompt = task_prompt(task) if task is not None else hookshared.spawn_prompt(launch_sid)
    if tool == "codex":
        executable = codex_in_terminal()
    elif tool == "antigravity":
        executable = "agy --no-server"
    else:
        executable = TOOL_EXECUTABLE.get(tool, "claude")
    option = " --model " + quote_for(shell, model) if task is None and model else ""
    if task is None and reasoning:
        if tool in ("claude-code", "antigravity"):
            option += " --effort " + quote_for(shell, reasoning)
        elif tool == "codex":
            # A TOML string. On Windows its quotes become single ones, which TOML takes as well.
            option += " -c " + quote_for(shell, f'model_reasoning_effort="{reasoning}"')
    flag = {"opencode": "--prompt ", "antigravity": "--prompt-interactive "}.get(tool, "")
    return f"{executable}{option} {flag}{quote_for(shell, prompt)}"


def _needs_child_bash(shell: str) -> bool:
    return not WINDOWS and Path(shell or "bash").name not in ("bash", "zsh")


def typed_form(command: str, shell: str, *, guarded: bool = False) -> str:
    """`command` as it is typed into `shell`. The commands built above use
    bash's ``$'…'`` quoting, and a task's text is inside them: typed as they
    are into another shell, a quote in that text would end the string and
    the rest would run. bash and zsh read it as written; a POSIX shell hands
    it to bash in one quoted word; any other shell (fish, nu — their quoting
    rules differ) gets it as base64, which holds nothing to quote.

    On Windows a command was built for the shell it goes into (start_command
    and fork_command quote for PowerShell or cmd there): typed as it is."""
    if not _needs_child_bash(shell):
        return command
    name = Path(shell or "bash").name
    # A guarded child Bash must inherit the current directory without
    # running startup code before the verifier.
    bash = "env -u BASH_ENV -u ENV bash --norc --noprofile -c" if guarded else "bash -lc"
    if name in ("sh", "dash", "ash", "ksh"):
        return f"{bash} {shlex.quote(command)}"
    packed = base64.b64encode(command.encode("utf-8")).decode("ascii")
    return f"{bash} 'eval \"$(echo {packed} | base64 -d)\"'"


# ---------------------------------------------------------------------------
# Opening, typing, closing
# ---------------------------------------------------------------------------


def session_command(command: str, shell: str, confirmed: ConfirmedFolder | None, *, tmux: bool = False,
                    spawn_cli: bool = False) -> str:
    """Build the shell's launch guard for a confirmed directory, on either backend."""
    if confirmed is not None:
        # Only Spawn supplies a single generated CLI invocation. Replace the child Bash
        # from typed_form, never the user's interactive shell or a restore command.
        child = tmux and spawn_cli and _needs_child_bash(shell)
        command = launch_in_cwd(command, confirmed.path, "bash" if tmux else command_family(shell), exec_into=child)
    return typed_form(command, shell, guarded=confirmed is not None)


_RESTORE_INPUT = (
    (re.compile(r"(?im)^\s*(?:quick safety check:\s*)?(?:do you trust|trust this (?:folder|project)|is this a project you (?:created|trust))\b"),
     "The agent is waiting for a trust decision."),
    (re.compile(r"(?im)(?:^\s*\[sudo\]|\b(?:enter (?:your |the )?password|password for)\b)"),
     "The terminal is waiting for a password."),
)
_RESTORE_DIALOG_CONTEXT_LINES = 8
_RESTORE_ERROR_LINES = 3
_RESTORE_OUTPUT_BYTES = 64 * 1024
_RESTORE_BOOTSTRAP = """
import os
import sys
import time
from pathlib import Path

gate = Path(sys.argv[1])
deadline = time.monotonic() + float(sys.argv[2])
while not gate.exists():
    if time.monotonic() >= deadline:
        raise SystemExit("Restore timed out before the terminal was ready.")
    time.sleep(float(sys.argv[3]))
gate.unlink()
os.execvp(sys.argv[4], sys.argv[4:])
"""

_STARTUP_REASONS = {
    "update": "The agent is waiting for an update decision.",
    "trust": "The agent is waiting for a trust decision.",
    "login": "The agent is waiting for sign-in.",
    "survey": "Antigravity CLI is waiting for a feedback survey answer.",
}


_MENU_OPTION_RE = re.compile(r"^\s*[›❯>]\s+\d+\.\s")
_CODEX_DRAFT_RE = re.compile(r"^\s*›\s+\S")
_CLAUDE_DRAFT_RE = re.compile(r"^\s*❯\s+\S")
_RULE_LINE_RE = re.compile(r"^\s*─{10,}\s*$")
_FORM_OPTION_RE = re.compile(r"^\s*(?:[›❯>]\s*)?\d+\.\s")
_FORM_FOOTER_WORDS = ("press enter", "enter continue", "esc skip", "paste code here", "use arrow")
_FORM_PRIORITY = {"login": 0, "trust": 1, "wrapped_trust": 1, "update": 2}
_STARTUP_FORM_MAX_SPAN = 12


def _is_prompt_line(raw_line: str) -> bool:
    return bool(_CODEX_DRAFT_RE.match(raw_line) or _CLAUDE_DRAFT_RE.match(raw_line))


def _is_form_header(lower_line: str, raw_line: str) -> bool:
    if _is_prompt_line(raw_line):
        return False
    return (
        "welcome to codex" in lower_line
        or "update available" in lower_line
        or "select login method" in lower_line
        or "use the url below to sign in" in lower_line
        or "sign in to claude" in lower_line
        or bool(_RESTORE_INPUT[0][0].search(raw_line))
    )


def _is_active_composer_draft(rows: list[str], tool: str, row: int, column: int) -> bool:
    """Is the cursor sitting on a real composer prompt holding a draft (not a menu item)?"""
    cur = rows[row]
    if not _is_prompt_line(cur):
        return False
    # A prompt line boxed between horizontal rules with no sibling numbered option
    # or non-prompt form header inside the box is always a composer draft — even
    # when the user typed a numbered sentence like «› 1. Select login method».
    above_rule = next((i for i in range(row - 1, max(-1, row - 3), -1) if _RULE_LINE_RE.match(rows[i])), None)
    below_rule = next((i for i in range(row + 1, min(len(rows), row + 3)) if _RULE_LINE_RE.match(rows[i])), None)
    if above_rule is not None and below_rule is not None:
        inner = range(above_rule + 1, below_rule)
        has_sibling_option = any(k != row and bool(_FORM_OPTION_RE.match(rows[k])) for k in inner)
        has_inner_header = any(_is_form_header(rows[k].lower(), rows[k]) for k in inner)
        if not has_sibling_option and not has_inner_header:
            return True
    if _MENU_OPTION_RE.match(cur):
        has_sibling_option = any(
            k != row and bool(_FORM_OPTION_RE.match(rows[k]))
            for k in range(max(0, row - 2), min(len(rows), row + 3))
        )
        has_header_above = any(
            _is_form_header(rows[k].lower(), rows[k])
            for k in range(max(0, row - 5), row)
        )
        if not has_sibling_option and not has_header_above and column >= len(cur.rstrip()):
            return True
        return False
    if tool == "codex" and _CODEX_DRAFT_RE.match(cur):
        return True
    if tool == "claude-code" and _CLAUDE_DRAFT_RE.match(cur):
        above = any(_RULE_LINE_RE.match(rows[i]) for i in range(max(0, row - 3), row))
        below = any(_RULE_LINE_RE.match(rows[i]) for i in range(row + 1, min(len(rows), row + 4)))
        if above or below:
            return True
    return False


def _detect_startup_forms(rows: list[str], tool: str) -> list[tuple[str, int, int, tuple[int, ...]]]:
    """Return every startup form present on screen as ``(kind, start_row, end_row, key_rows)``.

    Each form's span is bounded to its own contiguous screen block so scrollback
    history above the active area never triggers a false match, and when two
    forms appear on the same screen the cursor position selects the active one.
    Prompt/composer lines (``› …``, ``❯ …``) can never act as form headers.
    """
    low = [line.lower() for line in rows]
    n = len(rows)
    forms: list[tuple[str, int, int, tuple[int, ...]]] = []

    def extend_menu_down(start_at: int, header_row: int, *, allow_blank: bool = True) -> int:
        end = start_at
        limit = min(n - 1, header_row + _STARTUP_FORM_MAX_SPAN)
        i = start_at + 1
        while i <= limit:
            line = low[i]
            raw = rows[i]
            if not raw.strip():
                if not allow_blank:
                    break
                # Keep a blank line only if a continuation line of this form follows it.
                if i + 1 <= limit and (
                    _FORM_OPTION_RE.match(rows[i + 1])
                    or any(w in low[i + 1] for w in _FORM_FOOTER_WORDS)
                ) and not _is_form_header(low[i + 1], rows[i + 1]):
                    i += 1
                    continue
                break
            if _is_form_header(line, raw):
                break
            if tool == "codex" and _CODEX_DRAFT_RE.match(raw) and not _MENU_OPTION_RE.match(raw):
                break
            if (
                _FORM_OPTION_RE.match(raw)
                or any(w in line for w in _FORM_FOOTER_WORDS)
                or (raw.startswith("   ") and i > 0 and bool(_FORM_OPTION_RE.match(rows[i - 1])))
            ):
                end = i
                i += 1
                continue
            break
        return end

    # 1. Codex update form: non-prompt «update available» + distinct «update now» and «skip until next version» rows.
    if tool == "codex":
        avail_rows = [i for i, line in enumerate(low) if "update available" in line and not _is_prompt_line(rows[i])]
        for h in avail_rows:
            hi = min(n, h + _STARTUP_FORM_MAX_SPAN + 1)
            now_rows = [i for i in range(h + 1, hi) if "update now" in low[i]]
            skip_rows = [i for i in range(h + 1, hi) if "skip until next version" in low[i]]
            if now_rows and skip_rows and now_rows[0] != skip_rows[0]:
                key_rows = (h, now_rows[0], skip_rows[0])
                end = extend_menu_down(max(key_rows), h, allow_blank=False)
                forms.append(("update", min(key_rows), end, key_rows))

        for h in range(max(0, n - _STARTUP_FORM_MAX_SPAN - 1), n):
            if low[h].strip() == "hooks need review":
                from .agentops.codex_forms import hook_review

                if hook_review(rows, h, _STARTUP_FORM_MAX_SPAN, _MENU_OPTION_RE):
                    forms.append(("wrapped_trust", h, n - 1, (h, n - 1)))

    # 2. Trust dialog: non-prompt _RESTORE_INPUT[0][0] match and its surrounding contiguous menu block.
    for i, raw in enumerate(rows):
        if not _is_prompt_line(raw) and _RESTORE_INPUT[0][0].search(raw):
            start = i
            while start > 0 and rows[start - 1].strip() and not _is_form_header(low[start - 1], rows[start - 1]):
                if i - (start - 1) > 4:
                    break
                start -= 1
            end = extend_menu_down(i, start, allow_blank=True)
            forms.append(("trust", start, end, (i,)))
            if tool == "codex" and end == i:
                from .agentops.codex_forms import trust_menu

                menu = trust_menu(rows, i, _STARTUP_FORM_MAX_SPAN, _FORM_OPTION_RE, _MENU_OPTION_RE,
                                  _is_form_header)
                if menu is not None:
                    forms.append(("wrapped_trust", i + 1, extend_menu_down(menu, i), (i, menu)))

            elif tool == "claude-code":
                from .agentops.claude_forms import trust_footer

                footer = trust_footer(rows, i, _STARTUP_FORM_MAX_SPAN)
                if footer is not None:
                    forms.append(("wrapped_trust", i + 1, footer, (i, footer)))

    # 3. Login forms:
    # (a) Codex sign-in: non-prompt «welcome to codex» header + sign-in option on a later row in its block.
    for h, line in enumerate(low):
        if "welcome to codex" not in line or _is_prompt_line(rows[h]):
            continue
        hi = min(n, h + _STARTUP_FORM_MAX_SPAN + 1)
        choice_row: int | None = None
        for j in range(h + 1, hi):
            if _is_form_header(low[j], rows[j]) or (_CODEX_DRAFT_RE.match(rows[j]) and not _MENU_OPTION_RE.match(rows[j])):
                break
            if ("sign in with chatgpt" in low[j] or "use an api key" in low[j]
                    or "finish signing in via your browser" in low[j]):
                choice_row = j
                break
        if choice_row is not None:
            end = extend_menu_down(choice_row, h, allow_blank=True)
            forms.append(("login", h, end, (h, choice_row)))

    # (b) Claude Code 2.1 sign-in: non-prompt «use the url below to sign in» + «paste code here» below it.
    for h, line in enumerate(low):
        if "use the url below to sign in" not in line or _is_prompt_line(rows[h]):
            continue
        hi = min(n, h + _STARTUP_FORM_MAX_SPAN + 1)
        paste_rows = [j for j in range(h + 1, hi) if "paste code here" in low[j]]
        if paste_rows:
            p = paste_rows[0]
            end = min(n - 1, p + 1) if p + 1 < n and rows[p + 1].strip() and not _is_form_header(low[p + 1], rows[p + 1]) else p
            forms.append(("login", h, end, (h, p)))

    # (c) «select login method» menu: non-prompt header with at least one option/footer line below.
    for h, line in enumerate(low):
        if "select login method" in line and not _is_prompt_line(rows[h]):
            end = extend_menu_down(h, h, allow_blank=True)
            if end > h:
                forms.append(("login", h, end, (h,)))

    # (d) «sign in to claude» + «login» within the same block (non-prompt header).
    for h, line in enumerate(low):
        if "sign in to claude" in line and not _is_prompt_line(rows[h]):
            lo_i, hi_i = max(0, h - 3), min(n, h + 6)
            login_rows = [j for j in range(lo_i, hi_i) if "login" in low[j] and not _is_prompt_line(rows[j])]
            if login_rows:
                start = min(h, login_rows[0])
                end = extend_menu_down(max(h, login_rows[0]), start, allow_blank=True)
                forms.append(("login", start, end, (h, login_rows[0])))

    return forms


_RULE = "─"
_CLAUDE_PROMPT = "❯"
_ANTIGRAVITY_PROMPT = ">"
_OPENCODE_BAR = "┃"
_OPENCODE_MIN_TOP_BLOCKS = 10
_OPENCODE_PLACEHOLDER_RE = re.compile(r'^Ask anything(?:\.{3}|…)(?:\s+(?:".*"|“.*”))?$')
_OPENCODE_INPUT_OFFSET = 3  # ┃ plus two inner padding spaces
_INPUT_START_COLUMN = 2  # one cell for the glyph and one for its separator
_CLAUDE_SUGGESTION = re.compile(r'Try (?:".+"|“.+”)')
_BRAILLE_SPINNER_RE = re.compile(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]\s+\S")
_AGY_TASK_ROW = r"\[\d\d:\d\d:\d\d\]"
_AGY_TASK_LINE_RE = re.compile(rf"^\s*●\s+{_AGY_TASK_ROW}")
#: A row of the panel agy draws below its input field, between two rules, while
#: commands or agents of its own run: «● [11:28:55] pytest running»,
#: «● Agent(name: task)  Reading file · 6m19s». In the chat «● Agent(» is a turn.
_AGY_PANEL_LINE_RE = re.compile(rf"^\s*●\s+(?:{_AGY_TASK_ROW}|Agent\()")
_AGY_PANEL_HINTS = ("/tasks", "task(s)", "/agents")
_AGY_ERROR_RE = re.compile(r"⚠\s+.*?\(code\s+[45]\d{2}\)", re.IGNORECASE)
_AGY_ERROR_TAIL_LINES = 5
_AGY_ERROR_MAX_CHARS = 240
#: Shown in the field over the draft after an external editor failed, until a key is pressed.
#: Told without its spaces: a narrow window breaks it at a space or inside the path.
_AGY_EDITOR_ERROR_RE = re.compile(r'Editor".*"failed:')
_AGY_MODAL_OPT_RE = re.compile(r"^(>)?\s*([1-9])\.\s+(\S.*)$")
_AGY_BRACKET_OPT_START_RE = re.compile(r"^\[\d\]\s+\S")
_AGY_BRACKET_OPT_RE = re.compile(r"(?:^|\s)\[(\d)\]\s+")
_AGY_BRACKET_MAX_LINES = 4
_AGY_BRACKET_MAX_HEADING_LINES = 8
_AGY_BRACKET_MIN_RULE_WIDTH = 10
_AGY_BRACKET_MAX_WORDS = 6
_AGY_BRACKET_MAX_LABEL_CHARS = 60
_AGY_PERM_COLON_HEADER_RE = re.compile(
    r"^(?:requesting permission for|requested permission(?:\s*\([^)]*\))?):(.*)$",
    re.IGNORECASE,
)
_AGY_MODEL_STATUS_RE = re.compile(
    r"^(?:(?:claude|gemini|gpt)\b.*·|"
    r"(?:claude|gemini|gpt)(?:\s+[A-Za-z0-9.()/-]+){1,4}|"
    r".*·\s*(?:low|medium|high|minimal|max|auto|default|plan|accept-edits))\s*$",
    re.IGNORECASE,
)
_AGY_VIM_MODE_RE = re.compile(
    r"^--\s*(?:insert|normal|visual|v-line|v-block|replace)\s*--$",
    re.IGNORECASE,
)
_AGY_AI_CREDITS_RE = re.compile(r"^ai(?:\s+credits)?:\s*\d+", re.IGNORECASE)
_AGY_TURN_PREFIXES = ("● ", "○ ", "▸ ", "❯ ", "⚠ ")
_CODEX_PROMPT = "›"
_CODEX_COLOR = re.compile(
    r"\x1b\[(?:[34][0-9]|9[0-7]|10[0-7]|(?:38|48);(?:5;[0-9]+|2;[0-9]+;[0-9]+;[0-9]+))m"
)
_CODEX_SHORTCUTS = re.compile(
    r" {2}(?:\x1b\[1m←\x1b\[0m for agents · )?\x1b\[1m\?\x1b\[0m for shortcuts"
    r"(?: +⚠ [0-9]+ warnings? · \x1b\[1mf2\x1b\[0m to view)? *"
)
_CODEX_SHORTCUTS_PREFIX = re.compile(
    r" {2}(?:\x1b\[1m←\x1b\[0m for agents · )?\x1b\[1m\?\x1b\[0m for shortcuts(?:\x1b\[0m)?(?: {2,}\S.*)? *"
)
_CODEX_WARNINGS_ONLY = re.compile(
    r" {2,}⚠ [0-9]+ warnings? · \x1b\[1mf2\x1b\[0m to view(?:\x1b\[0m)? *"
)
_CODEX_RIGHT_TAIL_ROW = re.compile(r" {4,}\S.*")
_CODEX_RULE_MIN = 20     # a rule of Codex's composer spans the pane; a shorter run of ─ is somebody's text
_SGR_RE = re.compile(r"\x1b\[([0-9;:]*)m")
_OTHER_ESC_RE = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Za-z0-9]|.)")
#: Named parse faults caught at _check's screen-reading boundary (never TmuxError or OSError).
_SCREEN_PARSE_ERRORS = (IndexError, KeyError, TypeError, ValueError, AttributeError)
_FG_SIMPLE_SGR = frozenset({
    "30", "31", "32", "33", "34", "35", "36", "37",
    "90", "91", "92", "93", "94", "95", "96", "97",
})
_BG_SIMPLE_SGR = frozenset({
    "40", "41", "42", "43", "44", "45", "46", "47",
    "100", "101", "102", "103", "104", "105", "106", "107",
})
_StyledFullCell = tuple[str, bool, bool, str, str]


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_cursor(value: object) -> TypeGuard[int | None]:
    return value is None or _is_int(value)


def _styled_rows(screen: str) -> list[list[_StyledFullCell]]:
    """Parse ``capture-pane -e`` text into rows of ``(char, bold, dim, fg_sgr, bg_sgr)``
    tuples, carrying active SGR state across ``\\n`` as tmux emits it."""
    rows: list[list[_StyledFullCell]] = []
    cur: list[_StyledFullCell] = []
    bold = False
    dim = False
    fg = ""
    bg = ""
    i = 0
    while i < len(screen):
        ch = screen[i]
        if ch == "\n":
            rows.append(cur)
            cur = []
            i += 1
            continue
        if ch == "\x1b":
            m = _SGR_RE.match(screen, i)
            if m:
                params = [p for p in re.split(r"[;:]", m.group(1))] or ["0"]
                j = 0
                while j < len(params):
                    p = params[j]
                    if p in ("", "0"):
                        bold = False
                        dim = False
                        fg = ""
                        bg = ""
                    elif p == "1":
                        bold = True
                    elif p == "2":
                        dim = True
                    elif p == "22":
                        bold = False
                        dim = False
                    elif p == "39":
                        fg = ""
                    elif p in _FG_SIMPLE_SGR:
                        fg = p
                    elif p == "38":
                        kind = params[j + 1] if j + 1 < len(params) else ""
                        if kind == "5" and j + 2 < len(params):
                            fg = f"38;5;{params[j + 2]}"
                            j += 2
                        elif kind == "2" and j + 4 < len(params):
                            fg = f"38;2;{params[j + 2]};{params[j + 3]};{params[j + 4]}"
                            j += 4
                        else:
                            j += 1
                    elif p == "49":
                        bg = ""
                    elif p in _BG_SIMPLE_SGR:
                        bg = p
                    elif p == "48":
                        kind = params[j + 1] if j + 1 < len(params) else ""
                        if kind == "5" and j + 2 < len(params):
                            bg = f"48;5;{params[j + 2]}"
                            j += 2
                        elif kind == "2" and j + 4 < len(params):
                            bg = f"48;2;{params[j + 2]};{params[j + 3]};{params[j + 4]}"
                            j += 4
                        else:
                            j += 1
                    elif p == "58":
                        kind = params[j + 1] if j + 1 < len(params) else ""
                        j += 2 if kind == "5" else 4 if kind == "2" else 1
                    j += 1
                i = m.end()
                continue
            m = _OTHER_ESC_RE.match(screen, i)
            i = m.end() if m else i + 1
            continue
        cur.append((ch, bold, dim, fg, bg))
        i += 1
    rows.append(cur)
    return rows


_Row = tuple[tuple[str, bool], ...]
_StyledRow = tuple[tuple[str, bool, str], ...]

#: One look at the tabs asks the same screen several questions (busy? a dialog?
#: an empty field?), and each reads every row. A parsed row is kept by its bytes,
#: which are all it depends on, and shared: a tuple, so nobody can change it.
_PARSED_ROWS_KEPT = 1024


@functools.lru_cache(maxsize=_PARSED_ROWS_KEPT)
def _styled_cells(line: str) -> _StyledRow:
    """A captured row (``capture-pane -e``) as ``(char, dim, fg_sgr)`` triples."""
    return tuple((ch, dim, fg) for ch, _bold, dim, fg, _bg in _styled_rows(line)[0])


@functools.lru_cache(maxsize=_PARSED_ROWS_KEPT)
def _cells(line: str) -> _Row:
    """A captured row (with tmux's escapes, ``capture-pane -e``) as its
    visible characters, each with whether it was drawn dim (SGR 2)."""
    return tuple((ch, dim) for ch, dim, _ in _styled_cells(line))


_CELL_CHAR = operator.itemgetter(0)


def _styled_text(cells: _StyledRow) -> str:
    return "".join(map(_CELL_CHAR, cells))


def _text(cells: _Row) -> str:
    return "".join(map(_CELL_CHAR, cells))


def _blank(ch: str) -> bool:
    return ch.isspace() or ch == " "


def _typed(cells: _Row) -> bool:
    """Written Codex cells count as a draft unless they contain dim placeholder text."""
    if not cells:
        return False
    return any(not dim for _, dim in cells) or all(_blank(ch) for ch, _ in cells)


def _is_rule(cells: _Row) -> bool:
    """A rule of the input box. Claude Code writes the chat's name into its
    top rule (``──── name ─``): a row that opens with the rule is one."""
    return _text(cells).strip().startswith(_RULE * 3)


def _after_prompt(cells: _Row, glyph: str) -> _Row | None:
    """The cells after the prompt glyph when the row opens with it (spaces
    before it allowed), else None."""
    k = 0
    while k < len(cells) and _blank(cells[k][0]):
        k += 1
    # Codex indents continuation rows. A draft that starts one with › is
    # text inside the composer, not a new composer.
    if k >= len(cells) or cells[k][0] != glyph or (k and glyph == _CODEX_PROMPT):
        return None
    rest = cells[k + 1:]
    # The prompt draws its own separator before the editable cells.
    return rest[1:] if rest and _blank(rest[0][0]) else rest


def _prompt_glyph(tool: str) -> str:
    if tool == "claude-code":
        return _CLAUDE_PROMPT
    if tool == "codex":
        return _CODEX_PROMPT
    if tool == "antigravity":
        return _ANTIGRAVITY_PROMPT
    return ""


def _antigravity_busy(display: str) -> bool:
    """True when Antigravity CLI shows active turn work (esc to cancel or Braille spinner)."""
    if not isinstance(display, str):
        return False
    for line in display.split("\n"):
        plain = _text(_cells(line))
        if "esc to cancel" in plain.lower():
            return True
        if _BRAILLE_SPINNER_RE.match(plain.strip()):
            return True
    return False


def _agy_is_rule(line: str) -> bool:
    return len(line) >= 3 and all(ch == _RULE for ch in line)


def _agy_bracket_options(line: str) -> list[tuple[int, str]] | None:
    """Parse one stripped row of bracketed single-digit choices like
    ``[1] Good  [2] Fine  [3] Bad  [0] Skip``; None if not a pure choice row."""
    if not line or line.startswith(_AGY_TURN_PREFIXES) or _agy_is_rule(line):
        return None
    if not _AGY_BRACKET_OPT_START_RE.match(line):
        return None
    matches = list(_AGY_BRACKET_OPT_RE.finditer(line))
    if not matches:
        return None
    items: list[tuple[int, str]] = []
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
        label = line[m.end():end].strip()
        low_label = label.lower()
        if (not label or len(label) > _AGY_BRACKET_MAX_LABEL_CHARS
                or len(label.split()) > _AGY_BRACKET_MAX_WORDS
                or "http://" in low_label or "https://" in low_label):
            return None
        items.append((int(m.group(1)), label))
    return items


def _agy_status_line_ok(ln: str) -> bool:
    """True for known Antigravity CLI bottom status/hint lines (including wrapped
    unjoined StatusLineModel rows captured without tmux -J)."""
    low = ln.lower()
    return (
        "? for shortcuts" in low
        or bool(_AGY_MODEL_STATUS_RE.match(ln))
        or bool(_AGY_VIM_MODE_RE.match(ln))
        or bool(_AGY_AI_CREDITS_RE.match(ln))
        or low.startswith("mcp:")
        or "(initializing" in low
        or any(tok in low for tok in (*_AGY_PANEL_HINTS, "press up", "subagent(s)", "/credits"))
    )


def _agy_bracket_tail_ok(tail: list[str]) -> int | None:
    """Validate lines below a bracketed-choice block: must start with a horizontal
    bottom border rule (>= _AGY_BRACKET_MIN_RULE_WIDTH) followed only by rules,
    background task bar rows, and idle agy status lines (no Navigate/esc, composer,
    spinner, error, or chat). Returns the bottom rule width, else None."""
    width: int | None = None
    for ln in tail:
        if not ln:
            continue
        if width is None:
            if len(ln) >= _AGY_BRACKET_MIN_RULE_WIDTH and all(ch == _RULE for ch in ln):
                width = len(ln)
                continue
            return None
        if _agy_is_rule(ln) or _AGY_PANEL_LINE_RE.match(ln):
            continue
        if _BRAILLE_SPINNER_RE.match(ln) or _AGY_ERROR_RE.search(ln):
            return None
        if ln.startswith(_ANTIGRAVITY_PROMPT) or ln.startswith(_AGY_TURN_PREFIXES):
            return None
        low = ln.lower()
        if "esc to cancel" in low or ("↑/↓" in low and "navigate" in low):
            return None
        if _agy_status_line_ok(ln):
            continue
        return None
    return width


def _agy_is_chrome_boundary(line: str) -> bool:
    """True for lines that cannot be part of a bracketed-choice prompt heading."""
    if not line or line.startswith(_AGY_TURN_PREFIXES) or _BRAILLE_SPINNER_RE.match(line):
        return True
    low = line.lower()
    return ("esc to cancel" in low or "? for shortcuts" in low
            or ("↑/↓" in low and "navigate" in low)
            or bool(_AGY_MODEL_STATUS_RE.match(line)))


def _agy_bracket_choice_block(plain: list[str]) -> tuple[int, int, int] | None:
    """Find the bottom-most active bracketed-choice card (``top_rule`` / prompt /
    ``[1] ... [2] ... [0] ...`` / matching-width ``bottom_rule``) in the input area,
    without Navigate/esc and without an active composer. Returns
    ``(top_rule_idx, start_idx, end_idx)``."""
    opt_rows = [(i, opts) for i, ln in enumerate(plain) if (opts := _agy_bracket_options(ln)) is not None]
    if not opt_rows:
        return None
    end_idx, _ = opt_rows[-1]
    width = _agy_bracket_tail_ok(plain[end_idx + 1:])
    if width is None:
        return None
    start_idx = end_idx
    collected: list[list[tuple[int, str]]] = [opt_rows[-1][1]]
    pos = len(opt_rows) - 2
    while pos >= 0 and len(collected) < _AGY_BRACKET_MAX_LINES and opt_rows[pos][0] == start_idx - 1:
        start_idx = opt_rows[pos][0]
        collected.append(opt_rows[pos][1])
        pos -= 1
    collected.reverse()
    digits = [d for row in collected for d, _ in row]
    if len(digits) < 2 or len(digits) != len(set(digits)):
        return None
    nonzero = sorted(d for d in digits if d != 0)
    if nonzero != list(range(1, len(nonzero) + 1)):
        return None
    # ProactiveFeedbackModel.View renders inside matching-width top/bottom rules,
    # with only the prompt heading (no turn output, chrome, or '>' composer) inside.
    top_rule_idx: int | None = None
    limit = max(0, start_idx - _AGY_BRACKET_MAX_HEADING_LINES - 1)
    for idx in range(start_idx - 1, limit - 1, -1):
        prev = plain[idx]
        if len(prev) == width and all(ch == _RULE for ch in prev):
            top_rule_idx = idx
            break
        if prev.startswith(_ANTIGRAVITY_PROMPT):
            return None
        if prev and _agy_is_chrome_boundary(prev):
            return None
    if top_rule_idx is None:
        return None
    return top_rule_idx, start_idx, end_idx


def _agy_bracket_choice_modal(plain: list[str]) -> tuple[str, str] | None:
    """Detect an active bracketed-choice agy card (such as the feedback survey)
    as ``('action', title)``."""
    block = _agy_bracket_choice_block(plain)
    if block is None:
        return None
    top_rule_idx, start_idx, end_idx = block
    prompt_lines = [ln for ln in plain[top_rule_idx + 1:start_idx] if ln and not _agy_is_rule(ln)]
    title = " ".join(prompt_lines) if prompt_lines else " ".join(plain[start_idx:end_idx + 1])
    return "action", title[:_AGY_ERROR_MAX_CHARS]


def _agy_modal_tail_ok(tail: list[str]) -> bool:
    """Validate the structural footer below the last numbered option of an agy modal:
    must contain '↑/↓' + 'navigate' and 'esc to cancel' (allowing wrapping at any width),
    and must not contain subsequent turn output, errors, spinners, surveys, or a composer."""
    esc_idx: int | None = None
    for i, ln in enumerate(tail):
        if not ln:
            continue
        if _BRAILLE_SPINNER_RE.match(ln) or _AGY_ERROR_RE.search(ln):
            return False
        if ln.startswith(_AGY_TURN_PREFIXES) and not _AGY_TASK_LINE_RE.match(ln):
            return False
        if i > 0 and ln.startswith(_ANTIGRAVITY_PROMPT) and _agy_is_rule(tail[i - 1]):
            return False
        if _agy_bracket_options(ln) is not None:
            return False
        low = ln.lower()
        if "esc to cancel" in low:
            esc_idx = i
    if esc_idx is None:
        return False
    joined = " ".join(ln for ln in tail if ln).lower()
    if "↑/↓" not in joined or "navigate" not in joined:
        return False
    for ln in tail[esc_idx + 1:]:
        if not ln:
            continue
        if _AGY_TASK_LINE_RE.match(ln) or _agy_is_rule(ln) or _agy_status_line_ok(ln):
            continue
        return False
    return True


def _agy_modal_option_block(plain: list[str]) -> list[tuple[int, int, bool, str]] | None:
    """Find the bottom-most sequential numbered choice list (1..N, N>=2) with exactly
    one '>' cursor and no horizontal rule or turn prefix inside the list."""
    opt_indices = [i for i, ln in enumerate(plain) if _AGY_MODAL_OPT_RE.match(ln)]
    if len(opt_indices) < 2:
        return None
    for end_pos in range(len(opt_indices) - 1, 0, -1):
        end_idx = opt_indices[end_pos]
        m_end = _AGY_MODAL_OPT_RE.match(plain[end_idx])
        assert m_end is not None
        want = int(m_end.group(2))
        if want < 2:
            continue
        items: list[tuple[int, int, bool, str]] = [(end_idx, want, bool(m_end.group(1)), m_end.group(3).strip())]
        cur_idx = end_idx
        pos = end_pos - 1
        while want > 1 and pos >= 0:
            prev_idx = opt_indices[pos]
            m_prev = _AGY_MODAL_OPT_RE.match(plain[prev_idx])
            assert m_prev is not None
            between = plain[prev_idx + 1:cur_idx]
            if (int(m_prev.group(2)) != want - 1
                    or len(between) > 4
                    or any(not ln or ln.startswith(_AGY_TURN_PREFIXES)
                           or (len(ln) >= 3 and all(ch == _RULE for ch in ln)) for ln in between)):
                break
            items.append((prev_idx, want - 1, bool(m_prev.group(1)), m_prev.group(3).strip()))
            cur_idx = prev_idx
            want -= 1
            pos -= 1
        if want != 1:
            continue
        items.reverse()
        first_idx = items[0][0]
        if first_idx > 0 and len(plain[first_idx - 1]) >= 3 and all(ch == _RULE for ch in plain[first_idx - 1]):
            continue
        if sum(1 for _, _, cur, _ in items if cur) != 1:
            continue
        if _agy_modal_tail_ok(plain[end_idx + 1:]):
            return items
    return None


def _antigravity_modal(display: str) -> tuple[str, str] | None:
    """Detect an active Antigravity CLI modal by structure: either a numbered 1..N
    choice list with '>' cursor + '↑/↓ Navigate' + 'esc to cancel' below, or a
    bracketed numbered choice row (``[1] … [2] … [0] …``) in the input area without
    Navigate/esc. Returns ``(kind, title)`` where ``kind`` is ``'permission'`` for
    Yes/No confirmation prompts and ``'action'`` for any other/unknown agy modal."""
    if not isinstance(display, str):
        return None
    plain = [_text(_cells(line)).strip() for line in display.split("\n")]
    items = _agy_modal_option_block(plain)
    if items is None:
        if _input_state(display, "antigravity") is not None:
            return None
        return _agy_bracket_choice_modal(plain)
    first_idx = items[0][0]
    is_yes_no = bool(
        re.match(r"^yes\b", items[0][3], re.IGNORECASE)
        and any(re.match(r"^no\b", txt, re.IGNORECASE) for _, _, _, txt in items[1:])
    )
    kind = "permission" if is_yes_no else "action"
    top = first_idx
    rule_idx: int | None = None
    while top > 0:
        prev = plain[top - 1]
        if len(prev) >= 3 and all(ch == _RULE for ch in prev):
            rule_idx = top - 1
            break
        if prev.startswith(_AGY_TURN_PREFIXES):
            break
        top -= 1
    context = [ln for ln in plain[top:first_idx] if ln]
    # Extract the most helpful display line above the list (never used for detection).
    for idx, ln in enumerate(context):
        colon = _AGY_PERM_COLON_HEADER_RE.match(ln)
        if colon:
            inline = colon.group(1).strip()
            if inline:
                return kind, inline[:_AGY_ERROR_MAX_CHARS]
            if idx + 1 < len(context):
                return kind, context[idx + 1][:_AGY_ERROR_MAX_CHARS]
            return kind, ln[:_AGY_ERROR_MAX_CHARS]
    for ln in context:
        if ln.lower().startswith("new file:"):
            return kind, ln[:_AGY_ERROR_MAX_CHARS]
    if rule_idx is not None and rule_idx > 0:
        heading = plain[rule_idx - 1]
        if (heading and heading.lower() not in ("command", "edit", "file", "create")
                and not heading.startswith(_AGY_TURN_PREFIXES)):
            return kind, heading[:_AGY_ERROR_MAX_CHARS]
    if context:
        return kind, context[-1][:_AGY_ERROR_MAX_CHARS]
    return kind, items[0][3][:_AGY_ERROR_MAX_CHARS]


def _antigravity_permission(display: str) -> str:
    """Return the display title/first command line when Antigravity CLI shows an
    active modal waiting for operator input, else ``''``."""
    modal = _antigravity_modal(display)
    return modal[1] if modal is not None else ""


def _antigravity_error(display: str) -> str:
    """Return the trailing ``⚠ … (code 4xx/5xx)`` error line when Antigravity stopped on it."""
    if not isinstance(display, str) or _antigravity_busy(display):
        return ""
    plain = [_text(_cells(line)).strip() for line in display.split("\n")]
    cutoff = len(plain)
    bracket = _agy_bracket_choice_block(plain) if _input_state(display, "antigravity") is None else None
    if bracket is not None:
        cutoff = bracket[0]
    else:
        for idx in range(len(plain) - 1, -1, -1):
            line = plain[idx]
            if line.startswith(_ANTIGRAVITY_PROMPT) and idx > 0 and _agy_is_rule(plain[idx - 1]):
                cutoff = idx - 1
                break
    above = [line for line in plain[:cutoff] if line]
    if not above:
        return ""
    tail = above[-_AGY_ERROR_TAIL_LINES:]
    for pos in range(len(tail) - 1, -1, -1):
        line = tail[pos]
        if _AGY_ERROR_RE.search(line):
            return " ".join(tail[pos:])[:_AGY_ERROR_MAX_CHARS]
        if line.startswith(("● ", "▸ ", "❯ ", "> ", "? for shortcuts")):
            return ""
    return ""


def _opencode_busy(display: str) -> bool:
    if not isinstance(display, str):
        return False
    for line in display.split("\n"):
        low = _text(_cells(line)).lower()
        if "esc" in low and "interrupt" in low:
            return True
    return False


def _opencode_bar_col(row: _StyledRow, glyph: str) -> int | None:
    k = 0
    while k < len(row) and _blank(row[k][0]):
        k += 1
    return k if k < len(row) and row[k][0] == glyph else None


def _opencode_bottom_span(row: _StyledRow) -> tuple[int, int] | None:
    """Return ``(bar_col, box_end)`` for an OpenCode ``╹▀▀▀…`` bottom border row,
    allowing right-sidebar text separated by spaces to the right of ``box_end``."""
    bar_col = _opencode_bar_col(row, "╹")
    if bar_col is None:
        return None
    box_end = bar_col + 1
    while box_end < len(row) and row[box_end][0] == "▀":
        box_end += 1
    if box_end - (bar_col + 1) < _OPENCODE_MIN_TOP_BLOCKS:
        return None
    if box_end < len(row) and not _blank(row[box_end][0]):
        return None
    return bar_col, box_end


def _opencode_composer_bounds(rows: list[_StyledRow]) -> tuple[int, int, int, int] | None:
    """Return ``(top, bottom, bar_col, box_end)`` of OpenCode's ``┃ … / ╹▀▀▀`` input box."""
    bottom: int | None = None
    bar_col = 0
    box_end = 0
    for idx in range(len(rows) - 1, -1, -1):
        span = _opencode_bottom_span(rows[idx])
        if span is not None:
            bottom = idx
            bar_col, box_end = span
            break
    if bottom is None or bottom < 2:
        return None
    if _opencode_bar_col(rows[bottom - 1], _OPENCODE_BAR) != bar_col:
        return None
    top = bottom - 1
    while top > 0 and _opencode_bar_col(rows[top - 1], _OPENCODE_BAR) == bar_col:
        top -= 1
    if bottom - top < 2:
        return None
    return top, bottom, bar_col, box_end


def _opencode_placeholder_state(
    input_cells: _StyledRow,
    footer_cells: _StyledRow,
) -> bool | None:
    """True when ``input_cells`` is styled as OpenCode's muted/dim placeholder,
    False when distinct theme styling proves it is normal typed text, None when ambiguous."""
    non_blank = [(dim, fg) for ch, dim, fg in input_cells if not _blank(ch)]
    if not non_blank:
        return True
    if all(dim for dim, _ in non_blank):
        return True
    dot = next((i for i, (ch, _, _) in enumerate(footer_cells) if ch == "·"), None)
    if dot is None:
        return None
    muted = (footer_cells[dot][1], footer_cells[dot][2])
    model = next(((dim, fg) for ch, dim, fg in footer_cells[dot + 1:] if not _blank(ch)), None)
    if muted == (False, "") or model is None or muted == model:
        return None
    return True if all(style == muted for style in non_blank) else False


def _opencode_input_state(rows: list[_StyledRow], *, cursor_row: int | None = None,
                          cursor_column: int | None = None) -> bool | None:
    if not (_valid_cursor(cursor_row) and _valid_cursor(cursor_column)):
        return None
    bounds = _opencode_composer_bounds(rows)
    if bounds is None:
        return None
    top, bottom, bar_col, box_end = bounds
    input_end = bottom - 1  # rows[bottom - 1] is the mode/model footer inside the box
    if cursor_row is not None and not (top <= cursor_row < input_end):
        return None
    start_col = bar_col + _OPENCODE_INPUT_OFFSET
    if cursor_column is not None and (cursor_column < start_col or cursor_column >= box_end):
        return None
    if cursor_column is not None and cursor_column > start_col:
        return False
    texts: list[tuple[int, str]] = []
    for r in range(top, input_end):
        text = _styled_text(rows[r][bar_col + 1:box_end]).strip()
        if text:
            texts.append((r, text))
    if not texts:
        return True
    if (len(texts) == 1 and _OPENCODE_PLACEHOLDER_RE.fullmatch(texts[0][1])
            and (cursor_row is None or texts[0][0] == cursor_row)):
        return _opencode_placeholder_state(
            rows[texts[0][0]][bar_col + 1:box_end],
            rows[input_end][bar_col + 1:box_end],
        )
    return False


def _antigravity_bottom_rule(rows: list[_Row], at: int, width: int) -> int | None:
    full_rules = [
        i for i in range(at + 1, len(rows))
        if len(rule := _text(rows[i]).strip()) >= width and all(ch == _RULE for ch in rule)
    ]
    if not full_rules:
        return None
    bottom = full_rules[-1]
    if len(full_rules) >= 2:
        between = [_text(r).strip() for r in rows[full_rules[-2] + 1:full_rules[-1]] if _text(r).strip()]
        footer = "\n".join(_text(r).lower() for r in rows[full_rules[-1] + 1:])
        if (between and all(_AGY_PANEL_LINE_RE.match(line) for line in between)
                and any(hint in footer for hint in _AGY_PANEL_HINTS)):
            bottom = full_rules[-2]
    return bottom


def _input_state(screen: str, tool: str, *, cursor_row: int | None = None,
                 cursor_column: int | None = None) -> bool | None:
    """True for an empty composer, False for a draft, None when unreadable."""
    if not (isinstance(screen, str) and isinstance(tool, str)
            and _valid_cursor(cursor_row) and _valid_cursor(cursor_column)):
        return None
    raw_rows = screen.split("\n")
    if tool == "opencode":
        return _opencode_input_state([_styled_cells(r) for r in raw_rows], cursor_row=cursor_row, cursor_column=cursor_column)
    rows = [_cells(r) for r in raw_rows]
    glyph = _prompt_glyph(tool)
    if not glyph:
        return None
    at = next((i for i in range(len(rows) - 1, -1, -1) if _after_prompt(rows[i], glyph) is not None), None)
    if at is None or (cursor_row is not None and at != cursor_row):
        return None
    rest = _after_prompt(rows[at], glyph) or ()
    if tool in ("claude-code", "antigravity"):
        if at == 0 or not rows[at] or rows[at][0][0] != glyph or not _is_rule(rows[at - 1]):
            return None
        top_rule = _text(rows[at - 1]).strip()
        width = len(top_rule)
        if tool == "claude-code":
            if any(_is_rule(rows[i - 1]) and _after_prompt(rows[i], glyph) is not None for i in range(1, at)):
                return None
            # The bottom is a full rule. A draft continuation may itself start
            # with box-drawing characters, or even include a whole line of them.
            bottom = next((i for i in range(len(rows) - 1, at, -1)
                           if len(rule := _text(rows[i]).strip()) >= width and all(ch == _RULE for ch in rule)), None)
        else:
            if not all(ch == _RULE for ch in top_rule):
                return None
            if any(len(rule := _text(rows[i - 1]).strip()) >= width and all(ch == _RULE for ch in rule)
                   and _after_prompt(rows[i], glyph) is not None for i in range(1, at)):
                return None
            bottom = _antigravity_bottom_rule(rows, at, width)
        if bottom is None:
            return None
        if tool == "antigravity" and _AGY_EDITOR_ERROR_RE.match(
                "".join("".join(_text(r) for r in (rest, *rows[at + 1:bottom])).split())):
            return None     # the draft is there, unseen: any key would go into it
        if tool == "antigravity" and cursor_column is not None and cursor_column != _INPUT_START_COLUMN:
            return False
        # Claude can fill the first row with a contextual suggestion, in
        # one or more dim runs, while the cursor is at the empty input start.
        text = _text(rest).strip()
        if text:
            if any(not dim and not _blank(ch) for ch, dim in rest):
                return False
            if cursor_column is None:
                if tool != "claude-code" or not _CLAUDE_SUGGESTION.fullmatch(text):
                    return False
            elif cursor_column != _INPUT_START_COLUMN:
                return False
        return all(_blank(ch) for row in rows[at + 1:bottom] for ch, _ in row)
    end = len(rows)
    while end > at + 1 and not rows[end - 1]:
        end -= 1
    if _codex_rule_like(rows, at - 1) or at + 1 < end and _codex_rule_like(rows, at + 1):
        # A rule next to the composer: the look Codex draws where it cannot
        # learn the terminal's background. It is taken whole or not at all,
        # and never reaches the looser reading below.
        return _codex_between_rules(rows, raw_rows, at, end, cursor_column)
    # Codex may put a blank row before a later line of the draft. A footer
    # that the TUI did not draw dim is ambiguous, so we leave it alone.
    if _text(rest).strip():
        if (any(not dim and not _blank(ch) for ch, dim in rest)
                or cursor_column is not None and cursor_column != _INPUT_START_COLUMN):
            return False
        # A dim placeholder at the input start can precede a spacer and the
        # status area. Codex wraps the status across indented rows and can
        # color the shortcut keys. Keep their bold styling as proof of the
        # footer. tmux can keep plain padding after the dim hint when a
        # draft was erased. Multiline input omits the empty placeholder.
        if end > at + 2 and not _text(rows[at + 1]).strip():
            styled_full = _styled_rows("\n".join(raw_rows[:end]))
            plain_rows = ["".join(c[0] for c in sr) for sr in styled_full]
            footer = _codex_footer_bounds(styled_full, plain_rows, raw_rows, end, floor=at + 2)
            if footer is not None and footer[0] == at + 2 and footer[2] == "shortcuts":
                return True
    if _typed(rest):
        return False
    for row in rows[at + 1:]:
        # The dim Codex footer can have an unstyled margin. A row made
        # only of spaces lacks the footer and may be a draft continuation.
        visible = next((i for i, (ch, _) in enumerate(row) if not _blank(ch)), None)
        if _typed(row if visible is None else row[visible:]):
            return False
    return True


def _codex_rule(text: str) -> bool:
    """A rule of Codex's composer: a long run of ─ and nothing else."""
    return len(text) >= _CODEX_RULE_MIN and set(text) == {_RULE}


def _codex_rule_like(rows: list[_Row], i: int) -> bool:
    """Is row ``i`` a rule of Codex's composer, wherever in the row it stands?
    Loose on purpose: it only sends the screen to the strict reading."""
    return 0 <= i < len(rows) and _codex_rule(_text(rows[i]).strip())


_CODEX_STATUS_ROW = re.compile(r" {2}\S.*")


def _codex_footer_bounds(
    styled: list[list[_StyledFullCell]],
    plain: list[str],
    raw_rows: list[str],
    end: int,
    *,
    floor: int = 0,
    allow_dim_status: bool = False,
    require_styled_status: bool = False,
) -> tuple[int, int, str, bool] | None:
    """Parse Codex's bottom status and hint rows in ``[floor, end)``.

    Returns ``(status_start, status_end, footer_kind, status_styled)`` where
    ``footer_kind`` is ``'shortcuts'``, ``'warnings'``, ``'shortcuts_tail'``,
    ``'right_tail'``, or ``'status_only'``. Strict consumers (``empty`` and
    ``turn``) require ``'shortcuts'`` or ``'warnings'`` (or ``'status_only'``
    under twin rules), while draft extraction also accepts ``'shortcuts_tail'``,
    ``'right_tail'``, and SGR-styled ``'status_only'`` before C-a/C-e proof.
    """
    if end <= floor or end > len(styled) or end > len(plain) or end > len(raw_rows):
        return None
    if any(c[4] for c in styled[end - 1]):
        return None
    cleaned_last = _CODEX_COLOR.sub("", raw_rows[end - 1])
    if _CODEX_SHORTCUTS.fullmatch(cleaned_last) is not None:
        footer_kind = "shortcuts"
    elif _CODEX_WARNINGS_ONLY.fullmatch(cleaned_last) is not None:
        footer_kind = "warnings"
    elif _CODEX_SHORTCUTS_PREFIX.fullmatch(cleaned_last) is not None:
        footer_kind = "shortcuts_tail"
    elif _CODEX_RIGHT_TAIL_ROW.fullmatch(plain[end - 1]) is not None:
        footer_kind = "right_tail"
    else:
        footer_kind = "status_only"

    status_end = end if footer_kind == "status_only" else end - 1

    def is_status(idx: int) -> bool:
        row_cells = styled[idx]
        if any(c[4] for c in row_cells):
            return False
        non_blank = [c for c in row_cells if not _blank(c[0])]
        if require_styled_status and not any(c[2] or c[3] for c in non_blank):
            return False
        txt = plain[idx]
        if allow_dim_status and non_blank and all(c[2] and not c[1] for c in non_blank):
            return True
        if any(c[1] for c in row_cells):
            return False
        if _CODEX_SHORTCUTS.fullmatch(_CODEX_COLOR.sub("", raw_rows[idx])) is not None:
            return False
        if txt.startswith(("  ←", "  ?")):
            return False
        return _CODEX_STATUS_ROW.fullmatch(txt) is not None

    status_start = status_end
    while status_start > floor and is_status(status_start - 1):
        status_start -= 1

    if status_start < status_end:
        first_txt = plain[status_start]
        first_cells = styled[status_start]
        non_blank_first = [c for c in first_cells if not _blank(c[0])]
        first_all_dim = allow_dim_status and bool(non_blank_first) and all(c[2] for c in non_blank_first)
        if " · " not in first_txt and not (first_all_dim and footer_kind in ("shortcuts", "shortcuts_tail")):
            return None
        status_styled = all(
            any((c[2] or c[3]) and not _blank(c[0]) for c in styled[idx])
            for idx in range(status_start, status_end)
        )
        return status_start, status_end, footer_kind, status_styled

    if footer_kind in ("shortcuts", "shortcuts_tail"):
        return status_start, status_end, footer_kind, False
    return None


def _codex_between_rules(rows: list[_Row], raw_rows: list[str], at: int, end: int,
                         cursor_column: int | None) -> bool | None:
    """Is this exactly Codex's empty composer between two rules? A list of
    what must be there, each thing in its place; nothing is allowed for.
    To call a draft empty is to type over it.

        ────────────────   a rule from the first column, nothing but ─
        › hint             the glyph, one space, a dim hint from the input start; the cursor there
        ────────────────   the same rule, in the same columns
          model · folder   Codex's status: one row or more, each two spaces in
          ? for shortcuts  Codex's shortcuts, the last thing on the screen

    Only spaces to the right of a row are free. Frames too short or missing
    the composer prompt prefix return None (unreadable). After a resize Codex
    draws an empty first row as the glyph alone: with more rows down to the
    closing rule, and a status under it, that is a draft."""
    if (cursor_column is None or not _is_int(cursor_column) or cursor_column < _INPUT_START_COLUMN
            or at < 1 or end < at + 4 or end > len(rows) or end > len(raw_rows)):
        return None
    if cursor_column != _INPUT_START_COLUMN:
        return False
    row = rows[at]
    bottom = _codex_bottom_rule(rows, at)
    if _text(row) == _CODEX_PROMPT and bottom is not None and bottom > at + 1 and any(
            not _blank(ch) for below in rows[bottom + 1:end] for ch, _ in below):
        return False
    if len(row) < _INPUT_START_COLUMN or row[0][0] != _CODEX_PROMPT or row[1][0] != " ":
        return None
    if bottom != at + 1:
        return False
    hint = _text(row[_INPUT_START_COLUMN:]).rstrip(" ")
    if (not hint or _blank(hint[0])
            or not all(dim for _, dim in row[_INPUT_START_COLUMN:_INPUT_START_COLUMN + len(hint)])):
        return False

    styled_full = _styled_rows("\n".join(raw_rows[:end]))
    plain_rows = ["".join(c[0] for c in sr) for sr in styled_full]
    footer = _codex_footer_bounds(styled_full, plain_rows, raw_rows, end, floor=at + 2)
    return (
        footer is not None
        and footer[0] == at + 2
        and footer[0] < footer[1]
        and footer[2] == "shortcuts"
    )


def _codex_composer_boundary(
    screen_or_styled: str | list[list[_StyledFullCell]],
    plain: list[str] | None = None,
    raw_rows: list[str] | None = None,
    end: int | None = None,
) -> tuple[int, int] | None:
    """Locate ``(composer_top, wrap_min)`` of Codex's bottom composer + status/hint
    footer by strict shape allowlist (between rules, SGR-shaded, or Codex 0.170
    unshaded/unruled), or None when the screen bottom is not a Codex frame."""
    if isinstance(screen_or_styled, str):
        raw_rows = screen_or_styled.split("\n")
        styled = _styled_rows(screen_or_styled)
        plain = ["".join(c[0] for c in sr) for sr in styled]
        end = len(styled)
        while end > 0 and not plain[end - 1]:
            end -= 1
    else:
        styled = screen_or_styled
        if plain is None or raw_rows is None or end is None:
            return None

    def no_bg(idx: int) -> bool:
        return all(not c[4] for c in styled[idx])

    if end < 4:
        return None
    footer = _codex_footer_bounds(styled, plain, raw_rows, end)
    if footer is None:
        return None
    status_start, status_end, footer_kind, _status_styled = footer
    if status_start >= status_end or status_start < 2:
        return None
    if footer_kind not in ("shortcuts", "warnings", "status_only"):
        return None
    has_hint_row = footer_kind in ("shortcuts", "warnings")

    # Shape A: composer between twin horizontal rules (detached / unknown terminal bg on 0.177+).
    above_status = status_start - 1
    rule = plain[above_status].rstrip(" ")
    if _codex_rule(rule):
        if not no_bg(above_status):
            return None
        top_rule: int | None = None
        for k in range(above_status - 1, -1, -1):
            cand = plain[k].rstrip(" ")
            if _codex_rule(cand):
                if k == above_status - 1 or cand != rule or not no_bg(k):
                    return None
                top_rule = k
                break
        if top_rule is None:
            return None
        at = top_rule + 1
        if (
            not styled[at]
            or styled[at][0][0] != _CODEX_PROMPT
            or (len(styled[at]) > 1 and styled[at][1][0] != " ")
            or not no_bg(at)
        ):
            return None
        for m in range(at + 1, above_status):
            if not no_bg(m) or (styled[m] and styled[m][0][0] == _CODEX_PROMPT):
                return None
        return top_rule, len(rule) - 3

    # Shapes B & C require a strict shortcuts or warnings hint row and a blank spacer row above status.
    if not has_hint_row or plain[above_status].strip() or status_start < 3:
        return None
    last_comp = styled[status_start - 2]

    # Shape B: background-shaded composer (attached OSC 11 terminal bg, optional blank shaded top/bottom padding).
    if last_comp and last_comp[0][4]:
        comp_bg = last_comp[0][4]
        at_bg: int | None = None
        for k in range(status_start - 2, -1, -1):
            crow = styled[k]
            if not crow or any(c[4] != comp_bg for c in crow):
                return None
            if crow[0][0] == _CODEX_PROMPT and crow[0][1] and (len(crow) == 1 or crow[1][0] == " "):
                at_bg = k
                break
            if plain[k].strip() and (len(crow) < 2 or crow[0][0] != " " or crow[1][0] != " "):
                return None
        if at_bg is None:
            return None
        comp_top = at_bg
        if at_bg > 0 and styled[at_bg - 1] and all(c[4] == comp_bg for c in styled[at_bg - 1]):
            if plain[at_bg - 1].strip():
                return None
            if at_bg > 1 and styled[at_bg - 2] and all(c[4] == comp_bg for c in styled[at_bg - 2]):
                return None
            comp_top = at_bg - 1
        return comp_top, _CODEX_RULE_MIN - 3

    # Shape C: unshaded, unruled composer (Codex 0.170 in detached tmux without OSC 11, or erased-draft frame).
    if not no_bg(above_status):
        return None
    at_plain: int | None = None
    for k in range(status_start - 2, -1, -1):
        crow = styled[k]
        if not no_bg(k):
            return None
        if crow and crow[0][0] == _CODEX_PROMPT:
            if not crow[0][1] or (len(crow) > 1 and crow[1][0] != " "):
                return None
            at_plain = k
            break
        if any(c[2] for c in crow):
            return None
        if plain[k].strip() and not plain[k].startswith("  "):
            return None
    if at_plain is None:
        return None
    if at_plain > 0 and (plain[at_plain - 1].strip() or not no_bg(at_plain - 1)):
        return None
    return at_plain, _CODEX_RULE_MIN - 3


def _codex_bottom_rule(rows, top: int) -> int | None:
    """The rule that closes Codex's field starting at ``top``: the nearest one
    like the rule above it, from the first column, with nothing but spaces to
    the right of either. Not the last one, as with Claude Code and Antigravity:
    their drafts can hold a rule in the first column, while Codex indents every
    row of a draft, and a panel under the field can have rules of its own."""
    rule = _text(rows[top - 1]).rstrip(" ") if top > 0 else ""
    if not _codex_rule(rule):
        return None
    return next((i for i in range(top + 1, len(rows)) if _text(rows[i]).rstrip(" ") == rule), None)


def _codex_composer_end(
    rows: list[_Row],
    raw_rows: list[str],
    top: int,
    cursor_row: int | None = None,
) -> int:
    """Upper-exclusive row index of Codex's input area starting at ``top`` for draft extraction."""
    if (bottom := _codex_bottom_rule(rows, top)) is not None:
        return bottom
    floor_end = max(top + 1, (top if cursor_row is None else cursor_row) + 1)
    styled_full = _styled_rows("\n".join(raw_rows))
    top_cells = styled_full[top] if 0 <= top < len(styled_full) else []
    bg_top = (
        top_cells[0][4]
        if top_cells and top_cells[0][4] and all(c[4] == top_cells[0][4] for c in top_cells)
        else ""
    )
    if bg_top:
        last_bg = max(
            (i for i in range(top, len(styled_full)) if styled_full[i] and all(c[4] == bg_top for c in styled_full[i])),
            default=top,
        )
        end = max(floor_end, last_bg + 1)
        while end > floor_end and not _text(rows[end - 1]).strip():
            end -= 1
        return end

    end = len(rows)
    while end > floor_end and not _text(rows[end - 1]).strip():
        end -= 1
    if end <= floor_end:
        return end
    plain = [_text(r) for r in rows]
    footer = _codex_footer_bounds(
        styled_full, plain, raw_rows, end,
        floor=floor_end, allow_dim_status=True, require_styled_status=True,
    )
    if footer is not None:
        status_start, status_end, footer_kind, status_styled = footer
        tail_styled = any((c[1] or c[2] or c[3]) and not _blank(c[0]) for c in styled_full[end - 1])
        if footer_kind in ("shortcuts", "shortcuts_tail"):
            end = status_start - 1 if (status_start > floor_end and not plain[status_start - 1].strip()) else status_start
        elif (
            footer_kind == "warnings"
            and status_styled
            and status_start < status_end
            and status_start > floor_end
            and not plain[status_start - 1].strip()
        ):
            end = status_start - 1
        elif (
            footer_kind == "right_tail"
            and status_styled
            and tail_styled
            and status_start < status_end
            and status_start > floor_end
            and not plain[status_start - 1].strip()
        ):
            end = status_start - 1
        elif (
            footer_kind == "status_only"
            and status_styled
            and status_start < status_end
            and status_start > floor_end
            and not plain[status_start - 1].strip()
        ):
            end = status_start - 1
    while end > floor_end and not _text(rows[end - 1]).strip():
        end -= 1
    return end


def codex_last_user_turn(screen: str) -> tuple[tuple[str, ...], int] | None:
    """Extract ``(lines, wrap_min)`` of the last submitted Codex user-prompt bubble strictly
    above Codex's allowlisted bottom composer, or None when unproved / cut off / ambiguous."""
    if not isinstance(screen, str) or not screen:
        return None
    try:
        raw_rows = screen.split("\n")
        styled = _styled_rows(screen)
        plain = ["".join(c[0] for c in row) for row in styled]
        end = len(styled)
        while end > 0 and not plain[end - 1]:
            end -= 1
        boundary = _codex_composer_boundary(styled, plain, raw_rows, end)
        if boundary is None:
            return None
        composer_top, wrap_min = boundary

        history_start = 0
        for idx in range(composer_top):
            if plain[idx].startswith("  >_ OpenAI Codex") and all(not c[4] for c in styled[idx]):
                history_start = idx + 1

        last_bubble: list[str] | None = None
        last_bubble_end = history_start - 1
        r = history_start
        while r < composer_top:
            row = styled[r]
            if not row:
                r += 1
                continue
            first_ch, first_bold, _first_dim, _first_fg, first_bg = row[0]
            if first_bg:
                if (
                    not first_bold
                    or first_ch != _CODEX_PROMPT
                    or len(row) < 2
                    or row[1][0] != " "
                    or row[1][4] != first_bg
                    or any(c[4] != first_bg or c[2] for c in row[2:])
                ):
                    return None
                bubble_bg = first_bg
                b_lines = ["".join(c[0] for c in row[2:]).rstrip(" ")]
                k = r + 1
                pending_blanks = 0
                while k < composer_top:
                    crow = styled[k]
                    if not crow:
                        pending_blanks += 1
                        k += 1
                        continue
                    if crow[0][0] == _CODEX_PROMPT and crow[0][1] and crow[0][4]:
                        break
                    if all(not c[4] for c in crow):
                        break
                    if (
                        any(c[4] != bubble_bg or c[2] for c in crow)
                        or len(crow) < 2
                        or crow[0][0] != " "
                        or crow[1][0] != " "
                    ):
                        return None
                    if pending_blanks:
                        b_lines.extend([""] * pending_blanks)
                        pending_blanks = 0
                    b_lines.append("".join(c[0] for c in crow[2:]).rstrip(" "))
                    k += 1
                if not any(b_lines):
                    return None
                last_bubble = b_lines
                last_bubble_end = k - pending_blanks - 1
                r = k
                continue
            r += 1

        if last_bubble is None:
            return None
        for idx in range(last_bubble_end + 1, composer_top):
            stripped_color = _CODEX_COLOR.sub("", raw_rows[idx])
            if _CODEX_SHORTCUTS.fullmatch(stripped_color) or _CODEX_WARNINGS_ONLY.fullmatch(stripped_color):
                return None
            if styled[idx] and styled[idx][0][0] == _CODEX_PROMPT and (len(styled[idx]) == 1 or styled[idx][1][0] == " "):
                return None
        return tuple(last_bubble), wrap_min
    except _SCREEN_PARSE_ERRORS:
        return None


def codex_turn_matches(prompt: str, bubble: tuple[tuple[str, ...], int]) -> bool:
    """True when ``prompt`` (from ``hookshared.chat_turns(..., strip=False)``) renders
    as ``bubble`` after trailing-space normalization and Codex width wrapping."""
    if not isinstance(prompt, str) or not bubble:
        return False
    b_lines, wrap_min = bubble
    if not b_lines:
        return False
    norm = "\n".join(
        ln.rstrip(" ")
        for ln in prompt.replace("\r\n", "\n").replace("\r", "\n").rstrip().split("\n")
    )
    if not norm:
        return False
    pos = 0
    total = len(norm)
    for idx, piece in enumerate(b_lines):
        if idx == 0:
            if not norm.startswith(piece):
                return False
            pos = len(piece)
            continue
        prev = b_lines[idx - 1]
        if pos < total and norm[pos] == "\n" and norm.startswith(piece, pos + 1):
            pos += 1 + len(piece)
            continue
        if piece and prev:
            first_word = piece.split(" ", 1)[0]
            if (
                pos < total
                and norm[pos] == " "
                and len(prev) + 1 + len(first_word) >= wrap_min
                and norm.startswith(piece, pos + 1)
            ):
                pos += 1 + len(piece)
                continue
            if len(prev) >= wrap_min and norm.startswith(piece, pos):
                pos += len(piece)
                continue
        return False
    return pos == total


def draft_matches(screen: str, tool: str, row: int, column: int, text: str, *, reject_stash: bool = False) -> bool:
    """A plain, unwrapped line must equal the operator bytes and have no hidden continuation."""
    if not (isinstance(screen, str) and isinstance(tool, str) and isinstance(text, str)
            and _is_int(row) and _is_int(column)):
        return False
    lines = screen.split("\n")
    if not 0 <= row < len(lines) or column != _INPUT_START_COLUMN + len(text):
        return False
    glyph = _prompt_glyph(tool)
    if not glyph:
        return False
    body = _after_prompt(_cells(lines[row]), glyph)
    if body is None or _text(body).rstrip(" ") != text.rstrip(" ") or any(dim for _, dim in body):
        return False
    if reject_stash and "draft stashed" in screen.lower():
        return False
    if tool in ("claude-code", "antigravity"):
        if row == 0 or row + 1 >= len(lines) or not _is_rule(_cells(lines[row + 1])):
            return False
        lines[row] = glyph + " "
    else:
        lines[row] = f"{glyph} \x1b[2mAsk Codex to do anything\x1b[0m"
    return _input_state("\n".join(lines), tool, cursor_row=row, cursor_column=_INPUT_START_COLUMN) is True


def _framed_draft_frame(screen: str, column: int, row: int, *, tool: str = "claude-code") -> str:
    """Capture only the composer, relative to its cursor, independent of chat output."""
    if not (isinstance(screen, str) and isinstance(tool, str) and _is_int(row) and _is_int(column)):
        return ""
    raw = screen.splitlines()
    rows = [_cells(line) for line in raw]
    glyph = _prompt_glyph(tool)
    if not glyph or not 0 < row < len(rows):
        return ""
    top = next((i for i in range(row, 0, -1)
                if _after_prompt(rows[i], glyph) is not None and _is_rule(rows[i - 1])), None)
    if top is None:
        return ""
    width = len(_text(rows[top - 1]).strip())
    if tool == "antigravity":
        bottom = _antigravity_bottom_rule(rows, top, width)
    else:
        bottom = next((i for i in range(len(rows) - 1, row, -1)
                       if len(rule := _text(rows[i]).strip()) >= width and all(ch == _RULE for ch in rule)), None)
    if bottom is None or _input_state(screen, tool, cursor_row=top, cursor_column=column) is not False:
        return ""
    return "\n".join([f"{row - top}:{column}", *(_text(cells) for cells in rows[top:bottom])])


def _claude_draft_frame(screen: str, column: int, row: int) -> str:
    return _framed_draft_frame(screen, column, row, tool="claude-code")


def _opencode_draft_frame(screen: str, column: int, row: int) -> str:
    if not (isinstance(screen, str) and _is_int(row) and _is_int(column)):
        return ""
    raw = screen.splitlines()
    rows = [_styled_cells(line) for line in raw]
    bounds = _opencode_composer_bounds(rows)
    if bounds is None:
        return ""
    top, bottom, bar_col, box_end = bounds
    if not (top <= row < bottom - 1 and bar_col + _OPENCODE_INPUT_OFFSET <= column < box_end):
        return ""
    if _opencode_input_state(rows, cursor_row=row, cursor_column=column) is not False:
        return ""
    return "\n".join([f"{row - top}:{column}", *(_styled_text(cells[:box_end]).rstrip(" ") for cells in rows[top:bottom - 1])])


def input_empty(screen: str, tool: str, *, cursor_row: int | None = None,
                cursor_column: int | None = None) -> bool:
    """An input line is safe to type into only when known empty."""
    return _input_state(screen, tool, cursor_row=cursor_row, cursor_column=cursor_column) is True


def screen_busy(display: str, tool: str) -> bool:
    """True when a live tool screen shows an active turn indicator."""
    if not isinstance(display, str) or not display:
        return False
    if tool == "antigravity":
        return _antigravity_busy(display)
    if tool == "opencode":
        return _opencode_busy(display)
    if tool in ("codex", "claude-code"):
        return any("esc to interrupt" in _text(_cells(line)).lower() for line in display.split("\n"))
    return False


_UNSET: Any = object()


def _prompt_idle(
    screen: str, tool: str, row: int, column: int, *,
    form: str | None = None,
    modal: Any = _UNSET,
    input_state: Any = _UNSET,
) -> bool | None:
    if not isinstance(screen, str) or not screen or tool not in ("codex", "claude-code", "antigravity", "opencode"):
        return None
    if not (_is_int(row) and _is_int(column)):
        return None
    try:
        question = (startup_question(screen, tool, row, column)
                    if form is None else ("" if form == "wrapped_trust" else form))
        if question:
            return False
        if tool == "antigravity":
            found_modal = _antigravity_modal(screen) if modal is _UNSET else modal
            if found_modal is not None:
                return False
        if screen_busy(screen, tool):
            return False
        state = _input_state(screen, tool, cursor_row=row, cursor_column=column) if input_state is _UNSET else input_state
        return state is not None
    except _SCREEN_PARSE_ERRORS:
        return None


def screen_prompt_idle(screen: str, tool: str, row: int, column: int) -> bool | None:
    """Positive proof that a live tool screen sits idle at its input prompt.

    Returns True only when the screen has no active startup question, modal, or
    busy indicator and the tool's composer is visibly drawn at ``(row, column)``
    (empty or holding a draft). Returns False when busy/modal/question/unframed,
    and None when the tool or screen cannot be judged.
    """
    return _prompt_idle(screen, tool, row, column)


def startup_question(screen: str, tool: str, row: int, column: int) -> str:
    kind = _active_startup_form(screen, tool, row, column)
    return "" if kind == "wrapped_trust" else kind


def _active_startup_form(screen: str, tool: str, row: int, column: int, *,
                         _input_empty: bool | None = None) -> str:
    """Which startup form the cursor sits in right now (``login``, ``trust``,
    ``update``), or ``""``. Decides by the active form at the cursor rather
    than any phrase in scrollback history or a fixed check order."""
    if (input_empty(screen, tool, cursor_row=row, cursor_column=column)
            if _input_empty is None else _input_empty):
        return ""
    rows = [_text(_cells(line)) for line in screen.split("\n")]
    if not 0 <= row < len(rows):
        return ""
    # Codex leaves its hidden cursor at the old composer's position below
    # the startup menu. Use the last drawn row when the rest is blank.
    while rows and not rows[-1].strip():
        rows.pop()
    if not rows:
        return ""
    row = min(row, len(rows) - 1)
    if _is_active_composer_draft(rows, tool, row, column):
        return ""
    active = [
        (kind, start, end, keys)
        for kind, start, end, keys in _detect_startup_forms(rows, tool)
        if start <= row <= end
    ]
    if not active:
        return ""
    # When two forms' spans touch at the cursor, pick the one whose matched
    # lines sit closest to the cursor, breaking ties by login > trust > update.
    active.sort(key=lambda f: (f[0] == "wrapped_trust", min(abs(row - k) for k in f[3]),
                               _FORM_PRIORITY.get(f[0], 9)))
    return active[0][0]


_STARTUP_ANSWERS: dict[tuple[Path, str, str, str, float], str] = {}
_PANE_ERRORS: dict[tuple[Path, str, str, str, float], str] = {}
_PANE_PERMISSIONS: dict[tuple[Path, str, str, str, float], tuple[str, str] | None] = {}
_PANE_PROMPT_IDLE: dict[tuple[Path, str, str, str, float], bool | None] = {}
#: Per-pane (data_root, sid) recent cache keys (up to 3) and last parsed (tool, row, column, screen).
_PANE_LAST_SEEN: dict[
    tuple[Path, str],
    tuple[list[tuple[Path, str, str, str, float]], tuple[str, str, str, str] | None],
] = {}
_PANE_KEYS_PER_SID = 3
#: Screens read so soon after a redraw that they may have changed since under the same time. Read again.
_PANES_UNSETTLED: set[tuple[Path, str, str, str, float]] = set()
_STARTUP_ANSWERS_LOCK = threading.Lock()
_STARTUP_ANSWERS_MAX_ENTRIES = 256
#: Panes read by one tmux process. The argument list stays short.
_STARTUP_BATCH_MAX_PANES = 32


def _probe_screen(tool: str, row: str, column: str, screen: str) -> tuple[str, str, tuple[str, str] | None, bool | None]:
    """Single-pass probe of one captured pane screen: startup form, error, permission, prompt_idle."""
    valid = row.isdecimal() and column.isdecimal()
    r, c = (int(row), int(column)) if valid else (-1, -1)
    input_st = _input_state(screen, tool, cursor_row=r, cursor_column=c) if valid else None
    answer = "" if (not valid or input_st is True) else _active_startup_form(screen, tool, r, c, _input_empty=False)
    pane_error = ""
    pane_permission: tuple[str, str] | None = None
    if tool == "antigravity" and screen:
        pane_permission = _antigravity_modal(screen)
        pane_error = "" if pane_permission else _antigravity_error(screen)
    elif tool == "codex" and row.isdecimal():
        from .agentops.codex_forms import mcp_permission

        pane_permission = mcp_permission(screen, int(row), lambda line: _text(_cells(line)), _MENU_OPTION_RE)
    pane_prompt_idle = (
        _prompt_idle(
            screen, tool, r, c, form=answer,
            modal=pane_permission if tool == "antigravity" else _UNSET,
            input_state=input_st,
        )
        if screen and valid else None
    )
    return answer, pane_error, pane_permission, pane_prompt_idle


def _drop_pane_key(old_key: tuple[Path, str, str, str, float]) -> None:
    """Remove ``old_key`` from every pane-probe cache. Caller holds ``_STARTUP_ANSWERS_LOCK``."""
    _STARTUP_ANSWERS.pop(old_key, None)
    _PANE_ERRORS.pop(old_key, None)
    _PANE_PERMISSIONS.pop(old_key, None)
    _PANE_PROMPT_IDLE.pop(old_key, None)
    _PANES_UNSETTLED.discard(old_key)
    pane_id = (old_key[0], old_key[1])
    seen = _PANE_LAST_SEEN.get(pane_id)
    if seen is not None:
        keys, fp = seen
        dropped_latest = bool(keys) and keys[-1] == old_key
        kept = [k for k in keys if k != old_key]
        if kept:
            _PANE_LAST_SEEN[pane_id] = (kept, None if dropped_latest else fp)
        else:
            _PANE_LAST_SEEN.pop(pane_id, None)


def _read_startup_screens(data_root: Path, sids: list[str]) -> dict[str, tuple[str, str, str]] | None:
    """Each pane's cursor row, cursor column and screen from one tmux process. None when any
    read failed: tmux stops a command sequence at its first error."""
    mark = "sp-" + secrets.token_hex(8)
    args: list[str] = []
    for index, sid in enumerate(sids):
        target = PREFIX + sid
        args += [";"] if args else []
        args += ["display-message", "-p", "-t", target, f"{mark} {index} #{{cursor_y}}:#{{cursor_x}}",
                 ";", "capture-pane", "-pe", "-t", target]
    got = tmux_read(data_root, *args)
    if got.returncode:
        return None
    lines = got.stdout.split("\n")
    if lines and not lines[-1]:
        lines.pop()
    blocks: list[tuple[str, list[str]]] = []
    for line in lines:
        if line.startswith(mark + " "):
            blocks.append((line[len(mark) + 1:], []))
        elif blocks:
            blocks[-1][1].append(line)
    if len(blocks) != len(sids):
        return None
    out: dict[str, tuple[str, str, str]] = {}
    for position, (head, screen) in enumerate(blocks):
        index, _, cursor = head.partition(" ")
        if index != str(position):
            return None
        row, _, column = cursor.strip().partition(":")
        out[sids[position]] = (row, column, "".join(line + "\n" for line in screen))
    return out


def _startup_questions(data_root: Path, panes: list[tuple[str, str, str, float]]) -> dict[str, str]:
    """The startup question of each (sid, tool, pid, activity) pane.
    The foreground process and its last redraw invalidate this read-only probe. tmux tells the
    redraw in whole seconds, so an answer is kept only from a screen that had been quiet for the
    margin files get (file_safety.read_changed)."""
    out: dict[str, str] = {}
    missing: list[tuple[str, str, str, float]] = []
    with _STARTUP_ANSWERS_LOCK:
        for pane in panes:
            key = (data_root, *pane)
            if (answer := _STARTUP_ANSWERS.get(key)) is None or key in _PANES_UNSETTLED:
                missing.append(pane)
            else:
                _STARTUP_ANSWERS[key] = _STARTUP_ANSWERS.pop(key)
                out[pane[0]] = answer
    for start in range(0, len(missing), _STARTUP_BATCH_MAX_PANES):
        batch = missing[start:start + _STARTUP_BATCH_MAX_PANES]
        began = time.time()  # Before the read: a slow one makes no screen quieter.
        read = _read_startup_screens(data_root, [pane[0] for pane in batch])
        for pane in batch:
            # A pane that closed during the batch fails every read after it:
            # read the rest one by one, as a pane that does not answer has no question.
            got = read if read is not None else _read_startup_screens(data_root, [pane[0]]) or {}
            row, column, screen = got.get(pane[0], ("", "", ""))
            pane_id = (data_root, pane[0])
            fingerprint = (pane[1], row, column, screen)
            reused: tuple[str, str, tuple[str, str] | None, bool | None] | None = None
            with _STARTUP_ANSWERS_LOCK:
                prior = _PANE_LAST_SEEN.get(pane_id)
                if prior is not None and prior[1] == fingerprint and prior[0]:
                    last_key = prior[0][-1]
                    if (last_key in _STARTUP_ANSWERS and last_key in _PANE_ERRORS
                            and last_key in _PANE_PERMISSIONS and last_key in _PANE_PROMPT_IDLE):
                        reused = (
                            _STARTUP_ANSWERS[last_key],
                            _PANE_ERRORS[last_key],
                            _PANE_PERMISSIONS[last_key],
                            _PANE_PROMPT_IDLE[last_key],
                        )
            if reused is not None:
                answer, pane_error, pane_permission, pane_prompt_idle = reused
            else:
                answer, pane_error, pane_permission, pane_prompt_idle = _probe_screen(pane[1], row, column, screen)
            out[pane[0]] = answer
            with _STARTUP_ANSWERS_LOCK:
                key = (data_root, *pane)
                prev = _PANE_LAST_SEEN.get(pane_id)
                recent_keys = [k for k in (prev[0] if prev is not None else ()) if k != key and k in _STARTUP_ANSWERS]
                recent_keys.append(key)
                while len(recent_keys) > _PANE_KEYS_PER_SID:
                    _drop_pane_key(recent_keys.pop(0))
                _STARTUP_ANSWERS.pop(key, None)
                _STARTUP_ANSWERS[key] = answer
                _PANE_ERRORS[key] = pane_error
                _PANE_PERMISSIONS[key] = pane_permission
                _PANE_PROMPT_IDLE[key] = pane_prompt_idle
                _PANE_LAST_SEEN.pop(pane_id, None)
                _PANE_LAST_SEEN[pane_id] = (recent_keys, fingerprint)
                if began - pane[3] > STAMP_SETTLED_S:
                    _PANES_UNSETTLED.discard(key)
                else:
                    _PANES_UNSETTLED.add(key)
                while len(_STARTUP_ANSWERS) > _STARTUP_ANSWERS_MAX_ENTRIES:
                    _drop_pane_key(next(iter(_STARTUP_ANSWERS)))
                while len(_PANE_LAST_SEEN) > _STARTUP_ANSWERS_MAX_ENTRIES:
                    _PANE_LAST_SEEN.pop(next(iter(_PANE_LAST_SEEN)), None)
    wrapped = [sid for sid, kind in out.items() if kind == "wrapped_trust"]
    if wrapped:
        from .agentops.mode import team_enabled

        out.update(dict.fromkeys(wrapped, "trust" if team_enabled(data_root) else ""))
    return out


def _cached_pane_error(data_root: Path, pane: tuple[str, str, str, float]) -> str:
    with _STARTUP_ANSWERS_LOCK:
        return _PANE_ERRORS.get((data_root, *pane), "")


def _cached_pane_permission(data_root: Path, pane: tuple[str, str, str, float]) -> tuple[str, str] | None:
    with _STARTUP_ANSWERS_LOCK:
        permission = _PANE_PERMISSIONS.get((data_root, *pane))
    if permission and pane[1] == "codex":
        from .agentops.mode import team_enabled

        if not team_enabled(data_root):
            return None
    return permission


def _cached_pane_prompt_idle(data_root: Path, pane: tuple[str, str, str, float]) -> bool | None:
    with _STARTUP_ANSWERS_LOCK:
        return _PANE_PROMPT_IDLE.get((data_root, *pane))


def _pane_startup_question(data_root: Path, sid: str, tool: str, pid: str, activity: float) -> str:
    return _startup_questions(data_root, [(sid, tool, pid, activity)])[sid]


def startup_for_agent(data_root: Path, agent: str) -> str:
    tool = hookshared.agent_tool_of(agent)
    if tool not in ("codex", "claude-code", "antigravity"):
        return ""
    matching = [r for r in rows(data_root) if r.get("agent_id") == agent and r.get("backend") == "tmux"]
    if not matching:
        return ""
    panes = tmux_panes(data_root)
    for row in matching:
        pane = panes.get(row["id"])
        if pane and not pane["dead"] and pane["fg"] not in SHELLS:
            if question := _pane_startup_question(data_root, row["id"], tool, pane["pid"], pane["activity"]):
                return question
    return ""


def _pane_matches_agent(foreground: str, pid: str, argv: list[str], executable: Path) -> bool:
    if not foreground or foreground in SHELLS:
        return False
    if foreground in {Path(argv[0]).name, executable.name}:
        return True
    if not pid.isdecimal():
        return False
    # tmux can truncate an argv[0] containing spaces. Ask the OS about the
    # program we started directly before treating the foreground as unknown.
    import psutil
    try:
        process = psutil.Process(int(pid))
        image = Path(process.exe()).resolve()
        if image == executable:
            return True
        # Framework Python replaces its bin/python launcher with Python.app
        # in the same version directory before running the restore fixture.
        if (foreground == "Python" and executable.parent.name == "bin"
                and re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)?)?", executable.name)):
            framework = executable.parent.parent
            return (image == framework / "Resources/Python.app/Contents/MacOS/Python"
                    and process.cmdline()[1:] == argv[1:])
        if foreground == "node" and image.name == "node":
            # An npm launcher can remain the process-group leader while the
            # native CLI runs. Verify the script's path and the saved arguments.
            command = process.cmdline()
            return (len(command) > 1 and Path(command[1]).is_absolute()
                    and Path(command[1]).resolve() == executable and command[2:] == argv[1:])
        return False
    except (psutil.Error, OSError):
        return False


class _RestoreFailure(TmuxError):
    def __init__(self, message: str, screen: str = ""):
        super().__init__(message)
        self.screen = screen


def service_process(foreground: str, pid: str = "") -> tuple[int, float] | None:
    """Prove that the pane exec'd a service or owns a separate foreground job."""
    if os.name != "posix" or not foreground or not pid.isascii() or not pid.isdecimal():
        return None
    import psutil

    try:
        groups = subprocess.run(  # noqa: S603 — fixed ps query with a numeric PID
            ["/bin/ps", "-p", pid, "-o", "pgid=", "-o", "tpgid="],
            capture_output=True, text=True, encoding="utf-8", check=True, timeout=FOREGROUND_PS_TIMEOUT_S,
        ).stdout.split()
        pane_group, foreground_group = map(int, groups)
        if pane_group <= 0 or foreground_group <= 0:
            return None
        pane = psutil.Process(int(pid))
        # When job control did not separate the groups, a shell and its
        # background children all look foreground. Only a direct exec counts.
        candidates = [pane] if pane_group == foreground_group else pane.children(recursive=True)
    except (ValueError, psutil.Error, OSError, subprocess.SubprocessError):
        return None
    for process in candidates:
        try:
            if os.getpgid(process.pid) != foreground_group:
                continue
            if process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD, psutil.STATUS_STOPPED):
                continue
            image = process.exe()
            if not image:
                continue
            name = Path(image).name.lstrip("-").lower()
            if name in SHELLS or name == "env":
                continue
            if process is pane:
                argv = process.cmdline()
                if not argv or argv[1:4] == ["-I", "-c", _RESTORE_BOOTSTRAP]:
                    continue
            return process.pid, process.create_time()
        except (psutil.Error, OSError):
            continue
    return None


def _restore_pane_tail(data_root: Path, target: str) -> tuple[str, str]:
    screen = tmux_read(data_root, "capture-pane", "-p", "-S", f"-{_RESTORE_ERROR_LINES}", "-t", target).stdout
    lines = [line.strip() for line in screen.splitlines() if line.strip() and not line.startswith("Pane is dead (")]
    return screen, " ".join(lines[-_RESTORE_ERROR_LINES:])


def _verify_restored_agent(data_root: Path, sid: str, argv: list[str], tool: str,
                           *, service: bool = False, pane_id: str = "") -> tuple[str, str]:
    target = pane_id or PREFIX + sid
    resolved = Path(shutil.which(argv[0]) or argv[0]).resolve()
    started = time.monotonic()
    dead_since = None
    service_since = started
    service_identity = None
    process_label = "server command" if service else "agent"
    while True:
        pane = tmux_read(data_root, "display-message", "-p", "-t", target,
                         "#{pane_current_command}\t#{pane_dead}\t#{pane_dead_status}\t#{pane_pid}"
                         "\t#{cursor_y}\t#{cursor_x}\t#{pane_dead_signal}")
        fields = pane.stdout.rstrip("\n").split("\t")
        if pane.returncode or len(fields) != 7:
            raise TmuxError("The restored pane disappeared.")
        foreground, dead, exit_status, pid, y, x, exit_signal = fields
        now = time.monotonic()
        if dead == "1":
            # The pane can be marked dead before tmux collects its exit code.
            if not exit_status and not exit_signal:
                dead_since = now if dead_since is None else dead_since
                if now - dead_since < RESTORE_SETTLE_SECONDS:
                    time.sleep(SHELL_PROMPT_POLL_INTERVAL_S)
                    continue
            # tmux may scroll the last output into history to draw its own
            # exit banner. Include that part of the capture in the reason.
            screen, tail = _restore_pane_tail(data_root, target)
            if exit_signal:
                detail = f"signal {exit_signal}"
            else:
                detail = f"code {exit_status}" if exit_status else "exit status unavailable"
            reason = f"The {process_label} exited ({detail})."
            raise _RestoreFailure(f"{reason} {tail}".strip(), screen)
        elapsed = now - started
        if service:
            identity = service_process(foreground, pid)
            if identity != service_identity:
                service_identity, service_since = identity, now
            if identity is not None and now - service_since >= RESTORE_SETTLE_SECONDS:
                screen = tmux_read(data_root, "capture-pane", "-p", "-t", target)
                if screen.returncode == 0:
                    for marker, reason in _RESTORE_INPUT:
                        if marker.search(screen.stdout):
                            raise _RestoreFailure(reason, screen.stdout)
                    return "restored", ""
            if elapsed >= RESTORE_VERIFY_SECONDS:
                screen, tail = _restore_pane_tail(data_root, target)
                raise _RestoreFailure(f"The server command has no verified foreground process. {tail}".strip(), screen)
            time.sleep(SHELL_PROMPT_POLL_INTERVAL_S)
            continue
        running = _pane_matches_agent(foreground, pid, argv, resolved)
        if elapsed >= RESTORE_SETTLE_SECONDS and running and y.isdecimal() and x.isdecimal():
            row, column = int(y), int(x)
            # These rows are physical, like tmux's cursor coordinates.
            screen = tmux_read(data_root, "capture-pane", "-pe", "-t", target)
            if screen.returncode == 0:
                if question := startup_question(screen.stdout, tool, row, column):
                    return "waiting", _STARTUP_REASONS[question]
                resuming = tool == "codex" and any(
                    _text(_cells(line)).strip() == "Resuming session…"
                    for line in screen.stdout.splitlines()
                )
                if not resuming and input_empty(screen.stdout, tool, cursor_row=row, cursor_column=column):
                    return "restored", ""
            dialog_start = str(max(0, row - _RESTORE_DIALOG_CONTEXT_LINES))
            dialog = tmux_read(data_root, "capture-pane", "-p", "-S", dialog_start, "-t", target)
            for marker, reason in _RESTORE_INPUT:
                if dialog.returncode == 0 and marker.search(dialog.stdout):
                    return "waiting", reason
        if elapsed >= RESTORE_VERIFY_SECONDS:
            if running:
                return "waiting", "The agent is running, but its prompt is still unavailable."
            raise TmuxError(f"The agent did not take over the pane (foreground: {foreground or 'unknown'}).")
        time.sleep(SHELL_PROMPT_POLL_INTERVAL_S)


def _restore_output_file(data_root: Path, sid: str) -> Path:
    return folder(data_root) / "restore-output" / (sid + ".log")


def _restore_output(data_root: Path, sid: str) -> str:
    try:
        with _restore_output_file(data_root, sid).open("rb") as stream:
            raw = stream.read(_RESTORE_OUTPUT_BYTES).decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(_text(_cells(line)) for line in raw.splitlines()).strip()


def _resolve_restore_launch(argv: list[str], agent_id: str) -> tuple[str, list[str], str]:
    """Resolve an agent restore argv against PATH, standard install dirs, and nvm.

    Mutates ``argv`` in place so ``argv[0]`` is the resolved absolute executable
    for ``_verify_restored_agent`` and returns ``(tool, launch_argv, executable_name)``.
    """
    tool = {
        "claude": "claude-code", "codex": "codex", "opencode": "opencode", "agy": "antigravity",
    }.get(Path(argv[0]).name)
    if tool is None:
        tool = hookshared.agent_tool_of(agent_id)
    executable_name = argv[0]
    launch = argv
    restore_labels = {
        "codex": "Codex", "claude": "Claude", "opencode": "OpenCode", "agy": "Antigravity",
    }
    if argv[0] in restore_labels:
        from . import codexlimits

        executable = codexlimits.find_codex() if argv[0] == "codex" else codexlimits.find_program(argv[0])
        if not executable:
            raise TmuxError(f"{restore_labels[argv[0]]} could not be found for restore.")
        argv[0] = executable
        if executable_name == "codex" and "--no-daemon" not in argv and _codex_has_no_daemon(executable):
            argv.insert(1, "--no-daemon")
        path = _prepend_path(Path(executable).parent)
        # tmux uses its invoking client's PATH for a detached launch.
        # Pass the resolved executable's directory (e.g. nvm's Node bin) to exec.
        launch = ["/usr/bin/env", f"PATH={path}", *argv]
    return tool, launch, executable_name


def _start_restored(data_root: Path, sid: str, opening: list[str], command: str, agent_id: str,
                    *, service: bool = False) -> tuple[str, str]:
    # Start the saved command directly, with no login shell reading it as input.
    if service:
        if not command.strip():
            raise TmuxError("The server tab has no saved command.")
        shell = Path(os.environ.get("SHELL", "")).name
        interpreter = ["zsh", "-f"] if shell == "zsh" else ["bash", "--noprofile", "--norc"]
        # Enable monitor mode after shell initialization (Bash 3.2 clears
        # invocation-time -m). The exit keeps the shell from auto-execing
        # its last command and losing the foreground job's separate group.
        script = 'set -m || exit\neval "shift\n$1"\nexit $?'
        argv = ["env", "-u", "BASH_ENV", "-u", "ENV", *interpreter, "-c", script, interpreter[0], command]
        tool, launch = "", argv
        editor: list[str] = []
    else:
        argv = shlex.split(command)
        if len(argv) < 2:
            raise TmuxError("The saved chat has no resume command with a session id.")
        tool, launch, executable_name = _resolve_restore_launch(argv, agent_id)
        from . import drafteditor

        editor = drafteditor.for_restore(data_root, sid, executable_name)
    target = PREFIX + sid
    output = _restore_output_file(data_root, sid)
    output.parent.mkdir(mode=0o700, exist_ok=True)
    output.unlink(missing_ok=True)
    gate = output.with_suffix(f".{secrets.token_hex(8)}.start")
    bootstrap = [sys.executable, "-I", "-c", _RESTORE_BOOTSTRAP, str(gate),
                 str(RESTORE_VERIFY_SECONDS), str(SHELL_PROMPT_POLL_INTERVAL_S)]
    # Arm retention before the process writes. The bootstrap execs the
    # agent in the same pane without reading a user's shell profile.
    try:
        tmux_starting(data_root, *opening, *editor, *bootstrap, *launch, ";",
                      "set-option", "-w", "-t", target, "remain-on-exit", "on")
    except subprocess.CalledProcessError as exc:
        raise TmuxError((exc.stderr or "").strip() or "The restored pane did not start.") from exc
    gate.touch(mode=0o600, exist_ok=False)
    try:
        status, reason = _verify_restored_agent(data_root, sid, argv, tool, service=service)
    except TmuxError as exc:
        # Capture only once on failure. Reading a dead pane later can
        # show only tmux's exit banner even when the verifier saw output.
        screen = exc.screen if isinstance(exc, _RestoreFailure) else ""
        if not screen:
            screen = tmux_read(data_root, "capture-pane", "-p", "-t", target).stdout
        diagnostic = screen if screen.strip() else str(exc)
        atomic_write(output, diagnostic.encode("utf-8")[-_RESTORE_OUTPUT_BYTES:], mode=0o600)
        if service and not tmux_ended(data_root, sid):
            _kill_tmux_session(data_root, sid)
        return "failed", str(exc)
    finally:
        gate.unlink(missing_ok=True)
    marker = ("set-option", "-p", "-t", target, "@sp_resumed_agent", agent_id, ";") if agent_id and not service else ()
    tmux(data_root, *marker, "set-option", "-w", "-u", "-t", target, "remain-on-exit")
    return status, reason


def resume_in_window(root: Path, row: dict[str, Any], command: str, tool: str, agent: str) -> tuple[str, str]:
    """Exec the agent in a new tmux window of this tab, preserving the original shell and its jobs."""
    target = PREFIX + row["id"]
    cwd = wake_cwd(row)
    if not cwd:
        raise TmuxError("The tab's saved working directory is unavailable.")
    argv = shlex.split(command)
    if len(argv) < 2:
        raise TmuxError("The saved chat has no resume command with a session id.")
    resolved_tool, launch, executable_name = _resolve_restore_launch(argv, agent)
    tool = tool or resolved_tool
    from . import drafteditor

    editor = drafteditor.for_restore(root, row["id"], executable_name)
    # Capture the new pane id so verification and cleanup cannot follow focus
    # to another pane. A failed attempt closes only the window we just made.
    opened = tmux(root, "new-window", "-P", "-F", "#{pane_id}", "-t", target + ":",
                  "-c", cwd, "-e", f"SP_TERMINAL={row['id']}", *editor, *launch, ";",
                  "set-option", "-w", "-t", target, "remain-on-exit", "on", ";",
                  "set-option", "-p", "-t", target, "@sp_resumed_agent", agent)
    pane = opened.stdout.strip()
    if opened.returncode or not re.fullmatch(r"%[0-9]+", pane):
        raise TmuxError(opened.stderr.strip() or "The new agent window did not start.")
    try:
        result = _verify_restored_agent(root, row["id"], argv, tool, pane_id=pane)
    except TmuxError:
        tmux(root, "kill-pane", "-t", pane)
        raise
    tmux(root, "set-option", "-w", "-u", "-t", pane, "remain-on-exit")
    return result


def open_session(data_root: Path, settings: dict[str, Any], *, kind: str, project: str, cwd: str,
                 command: str = "", label: str = "", agent_id: str = "", task_id: str = "",
                 sid: str = "", role: str = "", group: str = "",
                 expected_cwd: str | ConfirmedFolder | None = None,
                 waking: dict[str, Any] | None = None, restore_agent: bool = False,
                 restore_server: bool = False, agent_folder: ConfirmedFolder | None = None,
                 opencode_config: str = "") -> dict[str, Any]:
    """A new terminal: its row, and — with tmux — the session, running `command`."""
    wake_command_text = command
    if command == "codex":
        command = codex_in_terminal()
    sid = sid if sid and SAFE_ID.match(sid) else new_id()
    confirmed = confirm_folder(expected_cwd) if expected_cwd is not None else None
    # A server-approved creation root can be outside the registered project.
    # This argument is never read from the terminal request body.
    if agent_folder and (agent_folder != confirmed or agent_folder.path != cwd):
        raise CwdChangedError()
    where = agent_folder.path if agent_folder else str(resolve_cwd(data_root, project, cwd))
    if confirmed is not None:
        try:
            actual = Path(where).resolve(strict=True)
        except (OSError, RuntimeError):
            raise CwdChangedError() from None
        if str(actual) != confirmed.path or not actual.is_dir():
            raise CwdChangedError()
        where = confirmed.path
    backend = "tmux" if uses_tmux(settings) else "plain"
    verified_restore = restore_agent or restore_server
    if verified_restore and backend != "tmux":
        raise TmuxError("The saved tab needs tmux to restore it.")
    verification = None
    # `created` orders the tabs (and alt+1…9). To the millisecond: two
    # terminals opened in the same second tied, the page broke the tie by
    # their random ids, and a new tab came first or second by chance.
    now = time.time()
    row = {
        "id": sid, "kind": kind, "label": label or (project or "shell"), "project": project,
        "cwd": where, "command": command, "agent_id": agent_id, "task_id": task_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}",
        "backend": backend,
        "launch": settings.get("terminal.launch", "run"),
        "strict_cwd": confirmed is not None,
    }
    if agent_folder is not None:
        row["spawn_workspace"] = True
    if role in ROLES:
        row["role"] = role
    if group:
        row["group"] = group
    row["asleep"] = False

    def commit_open() -> dict[str, Any]:
        if verification is not None:
            row["restore_status"], row["restore_reason"] = verification
        elif waking is not None and waking.get("restore_status"):
            row.update(restore_status="", restore_reason="")
        if waking is None:
            return put(data_root, row)
        # Publish the wake and its command in the same registry write. While
        # tmux owns a live session, a failed write must still roll it back.
        stamp = time.time()
        woken_at = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stamp)) + f".{int(stamp * 1000) % 1000:03d}"
        opened = update(data_root, sid, {**row, "created": waking.get("created") or row["created"],
                                         "command": waking.get("command") or "", "wake": wake_command_text,
                                         "typed": False, "woken_at": woken_at}, opening=True)
        if opened is None:
            raise OSError("the terminal was closed while waking")
        return opened

    if backend == "plain":
        return commit_open()

    # Reserve ownership before tmux can create a process. Keep the row if
    # rollback cannot confirm that tmux killed it. A wake already has a row.
    previous = get(data_root, sid, require_readable=True)
    previous_backend = previous.get("backend") if previous is not None else None
    if previous is None:
        put(data_root, row)
    elif previous_backend != "tmux":
        update(data_root, sid, {"backend": "tmux"}, opening=True)
    started = command_sent = False
    try:
        shell = os.environ.get("SHELL") or "bash"
        # Give the pane the history limit and scheme in force when it is born.
        opening = ["set-option", "-g", "history-limit", str(scrollback_of(settings)), ";",
                   "set-option", "-g", "window-style", window_style(settings), ";",
                   "new-session", "-d", "-s", PREFIX + sid, "-x", "200", "-y", "50", "-c", where,
                   "-e", f"SP_TERMINAL={sid}", "-e", "TERM=xterm-256color"]
        if opencode_config:
            opening.extend(["-e", f"OPENCODE_CONFIG={opencode_config}"])
        if verified_restore:
            started = command_sent = True
            verification = _start_restored(data_root, sid, opening, command, agent_id, service=restore_server)
        else:
            tmux_starting(data_root, *opening, shell, "-l")
            started = True
        if command and not verified_restore:
            wait_for_prompt(data_root, sid)
            submitted = command
            if kind in ("resume", "start") or command in ("claude", "codex", "codex --no-daemon"):
                from . import drafteditor

                submitted = drafteditor.for_launch(data_root, sid, command)
            typed = session_command(submitted, shell, confirmed, tmux=True,
                                    spawn_cli=agent_folder is not None and waking is None)
            enter = row["launch"] == "run"
            # A control character in the text can press Enter by itself.
            command_sent = enter or not typed.isprintable()
            if not type_into(data_root, row, typed, enter=enter, operator=False):
                raise TmuxError("tmux did not accept the startup command")
        # Restore uses the server PID to tell whether the terminal was lost.
        row["server"] = tmux_server_pid(data_root)
        return commit_open()
    except Exception as exc:
        try:
            # A timed-out tmux client may have sent new-session already.
            if started or isinstance(exc, TmuxError):
                _kill_tmux_session(data_root, sid)
            if previous is None:
                forget(data_root, sid)
            elif previous_backend != "tmux":
                update(data_root, sid, {"backend": previous_backend})
        except (OSError, ValueError, TmuxError):
            log.exception("could not roll back tmux terminal %s", sid)
        if command_sent and isinstance(exc, FileSafetyError):
            raise CommandMayHaveRun(str(exc)) from exc
        raise


def pane_pos(data_root: Path, sid: str) -> dict[str, int]:
    """Where the pane stands: how much history is above the screen, how far
    the view is scrolled up into it, the screen height, and the cursor row.
    Everything the page needs to anchor a clicked row to an absolute line."""
    out = tmux_read(data_root, "display-message", "-p", "-t", PREFIX + sid,
                    "#{history_size}:#{scroll_position}:#{pane_height}:#{cursor_y}"
                    ":#{pane_width}:#{alternate_on}:#{mouse_any_flag}:#{pane_in_mode}:#{selection_present}")
    parts = (out.stdout or "").strip().split(":")
    def n(i: int) -> int:
        try:
            return int(parts[i])
        except (IndexError, ValueError):
            return 0
    # What the wheel should do in the page (Screen.tsx): a full-screen program
    # (alt) or one that reads the mouse gets it; otherwise the history scrolls.
    return {"history": n(0), "scroll": n(1), "rows": n(2), "cursor": n(3), "cols": n(4),
            "alt": bool(n(5)), "mouse": bool(n(6)), "in_mode": bool(n(7)), "selecting": bool(n(8))}


#: The most rows the page's reader asks for at once (about 0.4 s and 5 MB at 50 000).
HISTORY_MAX_ROWS = 50_000


def history_rows(data_root: Path, sid: str, rows: int) -> dict[str, Any]:
    """The last ``rows`` rows of the pane's history and its screen, as tmux
    shows them: one row per line (wrapped lines stay wrapped, so they line up
    with the page's own rows), colours kept (escape sequences). The page's
    smooth reader draws them in an xterm of its own and scrolls by pixels.
    ``history`` is the history above the screen at that moment: row i of the
    answer is absolute line ``history - (rows above the screen) + i``."""
    pos = pane_pos(data_root, sid)
    want = max(0, min(int(rows), HISTORY_MAX_ROWS, pos["history"]))
    out = tmux_read(data_root, "capture-pane", "-p", "-e", "-t", PREFIX + sid, "-S", str(-want), "-E", str(pos["rows"] - 1),
                    timeout=WRITE_TIMEOUT)
    text = out.stdout or ""
    if text.endswith("\n"):
        text = text[:-1]
    return {**pos, "text": text, "above": want, "complete": want >= pos["history"]}


#: More than this in one copy is a mistake, not a copy.
CAPTURE_MAX_LINES = 20_000


def capture(data_root: Path, sid: str, from_abs: int | None = None, to_abs: int | None = None, *,
            include_diagnostic_history: bool = False) -> dict[str, Any]:
    """Text out of the pane, wrapped lines joined back into real lines.

    Absolute line ids count from the top of the pane's history (the id a
    clicked row got from ``pane_pos`` arithmetic), so a range keeps meaning
    while the view scrolls and new output streams in. Without a range: the
    visible screen. A failed restore can use the saved diagnostic frame.
    Trailing blank rows are dropped.
    """
    if include_diagnostic_history and from_abs is None and to_abs is None:
        if diagnostic := _restore_output(data_root, sid):
            return {"text": diagnostic, "lines": len(diagnostic.splitlines()), "truncated": False}
    pos = pane_pos(data_root, sid)
    args = ["capture-pane", "-p", "-J", "-t", PREFIX + sid]
    truncated = False
    if from_abs is not None and to_abs is not None:
        a, b = sorted((int(from_abs), int(to_abs)))
        a = max(0, a)
        if b - a + 1 > CAPTURE_MAX_LINES:
            a, truncated = b - CAPTURE_MAX_LINES + 1, True
        args += ["-S", str(a - pos["history"]), "-E", str(b - pos["history"])]
    out = tmux_read(data_root, *args, timeout=WRITE_TIMEOUT)  # up to CAPTURE_MAX_LINES lines
    text = (out.stdout or "").rstrip("\n")
    lines = text.split("\n") if text else []
    while lines and not lines[-1].strip():
        lines.pop()
    return {"text": "\n".join(lines), "lines": len(lines), "truncated": truncated}


def wait_for_tmux_shell(data_root: Path, sid: str, timeout: float = SHELL_PROMPT_TIMEOUT_S) -> bool:
    """Wait for the active pane to show a live shell after its login process starts."""
    deadline = time.monotonic() + timeout
    target = f"={PREFIX}{sid}:"
    while (remaining := deadline - time.monotonic()) > 0:
        sample = tmux_read(data_root, "display-message", "-p", "-t", target,
                           "#{pane_dead}\t#{pane_current_command}", timeout=min(READ_TIMEOUT, remaining))
        dead, _, program = sample.stdout.rstrip("\n").partition("\t")
        if sample.returncode == 0 and dead == "0" and state_of(program, 0, 0, None, False) == "shell":
            return True
        time.sleep(max(0.0, min(SHELL_PROMPT_POLL_INTERVAL_S, deadline - time.monotonic())))
    return False


def wait_for_prompt(data_root: Path, sid: str, timeout: float = SHELL_PROMPT_TIMEOUT_S) -> None:
    """Until the shell has printed its prompt and gone quiet (a login shell can
    print a page first) — typed sooner, the command lands before the prompt."""
    end = time.monotonic() + timeout
    last = ""
    while time.monotonic() < end:
        got = tmux_read(data_root, "capture-pane", "-p", "-t", PREFIX + sid).stdout.rstrip()
        if got and got == last and got.splitlines()[-1].rstrip().endswith(("$", "#", "%", ">", "❯")):
            return
        last = got
        time.sleep(SHELL_PROMPT_POLL_INTERVAL_S)
    log.warning("terminal %s shell prompt was not detected within %g s; sending startup command", sid, timeout)



# All SP writers of a tmux session share its input lock. Intent is recorded
# before the lock wait, so the automatic sender gives the operator priority.
_input_state_lock = threading.Lock()
_operator_waiters: dict[tuple[Path, str], int] = {}
_operator_input_at: dict[tuple[Path, str], float] = {}
_operator_revisions: dict[tuple[Path, str], int] = {}
# Input written to a PTY can still be waiting for the composer to render.
OPERATOR_EDIT_SECONDS = 3.0
_sp_clients: dict[tuple[Path, str], set[int]] = {}


def input_lock(data_root: Path, sid: str) -> Path:
    return lock_path(folder(data_root) / ("input-" + sid))


def delivery_lock(data_root: Path, sid: str) -> Path:
    return lock_path(folder(data_root) / ("deliver-" + sid))


@contextmanager
def operator_intent(data_root: Path, sid: str, *, typed: bool = True) -> Iterator[None]:
    key = (data_root, sid)
    with _input_state_lock:
        _operator_waiters[key] = _operator_waiters.get(key, 0) + 1
        if typed:
            _operator_input_at[key] = time.monotonic()
            _operator_revisions[key] = _operator_revisions.get(key, 0) + 1
    try:
        yield
    finally:
        with _input_state_lock:
            if typed:
                _operator_input_at[key] = time.monotonic()
            if _operator_waiters[key] == 1:
                del _operator_waiters[key]
            else:
                _operator_waiters[key] -= 1


def operator_revision(data_root: Path, sid: str) -> int:
    with _input_state_lock:
        return _operator_revisions.get((data_root, sid), 0)


def commit_operator_action(data_root: Path, sid: str, revision: int, publish: Callable[[], None]) -> bool:
    """Order an atomic publication with operator input intent."""
    key = data_root, sid
    with _input_state_lock:
        if _operator_waiters.get(key) or _operator_revisions.get(key, 0) != revision:
            return False
        publish()
        return True


def operator_editing(data_root: Path, sid: str) -> bool:
    key = (data_root, sid)
    with _input_state_lock:
        if _operator_waiters.get(key):
            return True
        at = _operator_input_at.get(key)
        if at is None:
            return False
        if time.monotonic() - at < OPERATOR_EDIT_SECONDS:
            return True
        del _operator_input_at[key]
        return False


def register_client(data_root: Path, sid: str, pid: int) -> Callable[[], None]:
    """Identify only the tmux child actually created for a server-owned view."""
    key = (data_root, sid)
    with _input_state_lock:
        _sp_clients.setdefault(key, set()).add(pid)

    def release() -> None:
        with _input_state_lock:
            clients = _sp_clients[key]
            clients.remove(pid)
            if not clients:
                del _sp_clients[key]

    return release


def owns_clients(data_root: Path, sid: str, pids: set[int]) -> bool:
    with _input_state_lock:
        return pids <= _sp_clients.get((data_root, sid), set())


InputWrite = Literal["written", "failed", "uncertain"]


def write_operator(data_root: Path, sid: str, write: Callable[[bytes], InputWrite], data: bytes) -> InputWrite:
    # A received key stays queued until it can reach the PTY. Under this lock
    # there is only the write: every later key waits for what is added here.
    outcome: InputWrite = "failed"
    try:
        with acquire_flock(input_lock(data_root, sid), timeout_s=float("inf")):
            outcome = "uncertain"
            outcome = write(data)
    except OSError:
        pass
    return outcome


def type_into(data_root: Path, row: dict[str, Any], text: str, *, enter: bool,
              delay: float = 0.0, operator: bool = True, on_enter: Callable[[dict[str, int]], None] | None = None) -> bool:
    """Type into a tmux terminal as if at the keyboard (a plain one: routers/terminal.py)."""
    if row.get("backend") != "tmux":
        return False
    if delay:
        time.sleep(delay)
    sid = row["id"]
    with operator_intent(data_root, sid, typed=operator and bool(text or enter)):
        try:
            with acquire_flock(input_lock(data_root, sid), timeout_s=float("inf")):
                return _type_into_locked(data_root, sid, text, enter, on_enter)
        except FileSafetyError as exc:
            raise TmuxError("terminal input is busy") from exc


def _type_into_locked(data_root: Path, sid: str, text: str, enter: bool, on_enter: Callable[[dict[str, int]], None] | None = None) -> bool:
    target = PREFIX + sid
    # Through a paste buffer, not send-keys: tmux reads a trailing ";" in an
    # argument as a command separator and a leading "-" as an option.
    # tmux makes no buffer from empty text: Enter alone goes straight to send-keys.
    if text:
        buf = f"mk-type-{sid}"
        load = tmux(data_root, "load-buffer", "-b", buf, "-", input=text)
        if load.returncode != 0:
            return False
        if tmux(data_root, "paste-buffer", "-d", "-b", buf, "-t", target).returncode != 0:
            return False
    if enter:
        pos = pane_pos(data_root, sid) if on_enter is not None else None
        sent = tmux(data_root, "send-keys", "-t", target, "Enter").returncode == 0
        if sent and pos is not None and on_enter is not None:
            on_enter(pos)
        return sent
    return bool(text) or alive_tmux(data_root, sid)


def _tmux_session_missing(result: subprocess.CompletedProcess) -> bool:
    detail = (result.stderr or "").strip()
    return bool(result.returncode) and (
        detail.startswith(("can't find session:", "no server running on "))
        or (detail.startswith("error connecting to ") and detail.endswith("(No such file or directory)"))
    )


def tmux_ended(data_root: Path, sid: str) -> bool:
    """Prove the tab is absent or every pane in it is dead."""
    target = "=" + PREFIX + sid
    present = tmux_read(data_root, "has-session", "-t", target)
    if present.returncode:
        return _tmux_session_missing(present)
    panes = tmux_read(data_root, "list-panes", "-s", "-t", target, "-F", "#{pane_dead}")
    states = panes.stdout.splitlines()
    return panes.returncode == 0 and bool(states) and all(state == "1" for state in states)


def _kill_tmux_session(data_root: Path, sid: str) -> None:
    target = "=" + PREFIX + sid
    result = tmux(data_root, "kill-session", "-t", target)
    if result.returncode == 0:
        return
    # The listing's tmux_read folds transport errors into absence. Here a
    # failed kill must be followed by positive evidence the session is gone.
    probe = tmux(data_root, "has-session", "-t", target, timeout=READ_TIMEOUT)
    if _tmux_session_missing(probe):
        return
    raise TmuxError((result.stderr or "").strip() or "tmux did not close the session")


def close(data_root: Path, sid: str) -> None:
    row = get(data_root, sid, require_readable=True)
    if row and row.get("backend") == "tmux":
        _kill_tmux_session(data_root, sid)
    forget(data_root, sid)
    with _input_state_lock:
        _operator_input_at.pop((data_root, sid), None)
        _operator_revisions.pop((data_root, sid), None)
    from . import draftdelivery, drafteditor

    draftdelivery.forget_input(data_root, sid)
    try:
        drafteditor.close(data_root, sid)
    except OSError:
        log.warning("could not remove the draft editor for terminal %s", sid)


def attach_argv(data_root: Path, sid: str) -> list[str]:
    return tmux_argv(data_root, "attach-session", "-t", PREFIX + sid)


def alive_tmux(data_root: Path, sid: str) -> bool:
    return tmux_path() is not None and tmux_read(data_root, "has-session", "-t", PREFIX + sid).returncode == 0


# ---------------------------------------------------------------------------
# Roles, sleep, restore, groups, typing
# ---------------------------------------------------------------------------

#: What a terminal is for: an agent's chat, a local server kept apart from
#: the chats, or a plain shell.
ROLES = ("chat", "server", "shell")
GROUPS = "groups.json"
TYPING = "typing.csv"


def row_agent(row: dict[str, Any], *, wake: bool) -> str:
    """The chat a tab is kept for. ``wake``: also the one it fell asleep with,
    for a tab that sleeps, or whose program proves that chat after it woke."""
    return str(row.get("agent_id") or (row.get("wake_agent_id") if wake else "") or "")


def role_of(row: dict[str, Any], *, live_agent: bool = False) -> str:
    role = str(row.get("role") or "")
    if live_agent and role != "server":
        return "chat"
    if role in ROLES:
        return role
    return "chat" if row.get("kind") in ("resume", "start") or row.get("agent_id") else "shell"


def tmux_server_pid(data_root: Path) -> str:
    """The pid of Slightly Parallel's tmux server, "" when none runs."""
    exe = tmux_path()
    if exe is None:
        return ""
    # Asked without the config file: a read writes nothing, and with no
    # server running tmux answers an error instead of starting one.
    try:
        got = subprocess.run([exe, "-L", socket_of(data_root), "display-message", "-p", "#{pid}"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=READ_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return ""
    return got.stdout.strip() if got.returncode == 0 else ""


def wake_command(row: dict[str, Any], resume: str = "") -> str:
    """What a terminal runs when it comes back. An agent's chat resumes its
    session (`resume`, worked out by the caller from the chat's record); a
    server runs its command again; a plain shell comes back empty — its
    one-off command is not repeated, and a terminal that started an agent on
    a task never starts a second one."""
    if resume:
        return resume
    if row.get("kind") == "resume":
        return str(row.get("command") or "")
    if role_of(row) == "server":
        return str(row.get("command") or "")
    return ""


def wake_cwd(row: dict[str, Any]) -> str:
    """The existing directory the terminal confirmation can show."""
    cwd = row.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return ""
    try:
        path = Path(cwd).resolve(strict=True)
        return str(path) if path.is_dir() else ""
    except (OSError, RuntimeError):
        return ""


def wake_revision(row: dict[str, Any]) -> str:
    """Identify the saved wake the operator selected, without returning more data."""
    fields = ("id", "agent_id", "wake_agent_id", "kind", "project", "cwd", "backend",
              "created", "slept_at", "woken_at", "wake")
    return hashlib.sha256(json.dumps([row.get(key) for key in fields]).encode()).hexdigest()


def sleep(data_root: Path, sid: str, wake: str, *, agent_id: str = "") -> dict[str, Any] | None:
    """Stop what runs in the terminal and keep its row: `wake` is what it
    runs when woken. The tmux session is killed; the caller drops a plain pty."""
    row = get(data_root, sid)
    if row is None:
        return None
    if row.get("backend") == "tmux":
        tmux(data_root, "kill-session", "-t", PREFIX + sid)
    return update(data_root, sid, {"asleep": True, "wake": wake, "wake_agent_id": agent_id,
                           "slept_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "shell_pid": 0, "shell_pid_started": 0.0})


def wake(data_root: Path, settings: dict[str, Any], sid: str, command: str | None = None, *,
         expected_cwd: str | ConfirmedFolder | None = None, restore_agent: bool = False,
         restore_agent_id: str = "", restore_server: bool = False,
         agent_folder: ConfirmedFolder | None = None) -> dict[str, Any] | None:
    """The terminal again, under its own id, running `command` (default: what
    sleep() kept). Its label, role, group, agent and task stay."""
    row = get(data_root, sid)
    if row is None:
        return None
    if agent_folder is not None:
        expected_cwd = agent_folder
    elif expected_cwd is None:
        expected_cwd = confirmed_folder_for(row)
    if restore_server and expected_cwd is None:
        expected_cwd = wake_cwd(row)
        if not expected_cwd:
            raise TmuxError("The server tab's saved working directory is unavailable.")
    if row.get("backend") == "tmux" and alive_tmux(data_root, sid):
        if row.get("restore_status") == "failed" and tmux_ended(data_root, sid):
            _kill_tmux_session(data_root, sid)
        else:
            if restore_agent or restore_server:
                raise TmuxError("A session with this id is already running.")
            return update(data_root, sid, {"asleep": False}, opening=True)
    cmd = str(row.get("wake") or "") if command is None else command
    raw_cwd = row.get("cwd")
    cwd = str(raw_cwd) if raw_cwd and Path(str(raw_cwd)).is_dir() else ""
    return open_session(data_root, settings, kind=str(row.get("kind") or "shell"),
                        project=str(row.get("project") or ""), cwd=cwd, command=cmd,
                        label=str(row.get("label") or ""), agent_id=restore_agent_id or str(row.get("agent_id") or ""),
                        task_id=str(row.get("task_id") or ""), sid=sid, expected_cwd=expected_cwd,
                        waking=row, restore_agent=restore_agent, restore_server=restore_server,
                        agent_folder=agent_folder)


def resumed_sessions(argv: list[str]) -> list[tuple[str, str]]:
    """(tool, session) for each conversation this command line names to resume
    or to fork; none for another program."""
    if not argv:
        return []
    executable = program_stem(argv[0])
    if executable == "node" and len(argv) > 1:
        executable = program_stem(argv[1])
    if executable not in _RESUME_ARGS:
        return []
    tool, flags = _RESUME_ARGS[executable]
    found = []
    for i, arg in enumerate(argv):
        if arg in flags and i + 1 < len(argv):
            found.append((tool, argv[i + 1]))
        elif "=" in arg:
            flag, value = arg.split("=", 1)
            if flag.startswith("-") and flag in flags:
                found.append((tool, value))
    return found


def running_resume_refs(refs: set[str]) -> set[str]:
    if not refs:
        return set()
    import psutil

    running = set()
    for process in psutil.process_iter(("cmdline", "status")):
        argv = process.info.get("cmdline") or []
        if not argv or process.info.get("status") == psutil.STATUS_ZOMBIE:
            continue
        running |= {ref for _tool, ref in resumed_sessions(argv)} & refs
    return running


def lost(items: list[dict[str, Any]], server_pid: str) -> list[dict[str, Any]]:
    """Terminals that ended without anyone ending them: their tmux server is
    not the one running now (the computer restarted, tmux was killed). One
    put to sleep is not lost; one whose shell was left with `exit` under the
    server still running is not either, and neither is one from before the
    server was recorded (nobody can tell how that one ended)."""
    return [x for x in items if x.get("state") == "ended" and not x.get("asleep")
            and x.get("backend") == "tmux" and (x.get("restore_status") == "failed"
            or (x.get("server") and str(x["server"]) != server_pid))]


def groups(data_root: Path) -> list[dict[str, Any]]:
    p = Path(data_root) / FOLDER / GROUPS
    if not p.exists():
        return []
    try:
        data = safe_read_json(p)
    except (OSError, ValueError):
        return []
    return [g for g in (data.get("groups") if isinstance(data, dict) else []) or [] if isinstance(g, dict)]


def _edit_groups(data_root: Path, change) -> Any:
    out: list[Any] = []

    def apply(doc: Any) -> dict:
        doc = doc if isinstance(doc, dict) else {}
        gs = [g for g in doc.get("groups") or [] if isinstance(g, dict)]
        out.append(change(gs))
        return {"groups": gs}

    edit_json(folder(data_root) / GROUPS, apply)
    return out[0] if out else None


def group_put(data_root: Path, gid: str, name: str | None = None, color: int | None = None,
              *, project: str | None = None) -> dict[str, Any] | None:
    """Create or edit a terminal group. A project scope is set at creation.

    Groups without a scope are custom workspaces spanning projects.
    """
    def change(gs: list[dict[str, Any]]) -> dict[str, Any] | None:
        for g in gs:
            if g.get("id") == gid:
                if name is not None:
                    g["name"] = name
                if color is not None:
                    g["color"] = color
                return g
        if gid:
            return None
        g = {"id": "g" + secrets.token_hex(4), "name": name or f"Group {len(gs) + 1}",
             "color": color or (len(gs) % 8) + 1, "created": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if project is not None:
            g["project"] = project
        gs.append(g)
        return g
    return _edit_groups(data_root, change)


def group_remove(data_root: Path, gid: str) -> bool:
    """The group goes; its terminals return to their projects."""
    def change(gs: list[dict[str, Any]]) -> bool:
        n = len(gs)
        gs[:] = [g for g in gs if g.get("id") != gid]
        return len(gs) < n
    gone = bool(_edit_groups(data_root, change))

    def clear(sessions: list[dict[str, Any]]) -> None:
        for r in sessions:
            if r.get("group") == gid:
                r["group"] = ""
    if gone and rows(data_root):
        _edit(data_root, clear)
    return gone


def _selected_tabs(sessions: list[dict[str, Any]], tabs: set[str], project: str) -> list[dict[str, Any]]:
    selected = [s for s in sessions if s.get("id") in tabs]
    if len(selected) != len(tabs):
        raise ValueError("a selected terminal is no longer open")
    if any((s.get("project") or "") != project for s in selected):
        raise ValueError("select tabs from a single project")
    return selected


def set_tab_groups(data_root: Path, tabs: set[str], project: str, group: str) -> None:
    """Validate the entire selection before changing any of its memberships."""
    def change(sessions: list[dict[str, Any]]) -> None:
        for session in _selected_tabs(sessions, tabs, project):
            session["group"] = group

    _edit(data_root, change)


def group_selected_tabs(data_root: Path, tabs: set[str], project: str, name: str | None,
                        color: int | None) -> dict[str, Any]:
    """Create a group only after checking its selection under the session registry lock."""
    created: dict[str, Any] | None = None

    def change(sessions: list[dict[str, Any]]) -> dict[str, Any]:
        nonlocal created
        selected = _selected_tabs(sessions, tabs, project)
        created = group_put(data_root, "", name, color, project=project)
        assert created is not None
        for session in selected:
            session["group"] = created["id"]
        return created

    try:
        return _edit(data_root, change)
    except OSError:
        if created is not None:
            group_remove(data_root, created["id"])
        raise


#: What a terminal (xterm in the page) sends for itself, not for the operator:
#: mouse reports (SGR, urxvt, X10), focus in/out, its answers to a program's
#: questions — device attributes, cursor and status reports, mode reports,
#: window sizes, colours (OSC) and DCS replies. tmux with `mouse on` turns a
#: click into two of these, and attaching asks for the attributes and colours.
_REPLY = (
    r"\x1b\[<\d+;\d+;\d+[Mm]"            # SGR mouse
    r"|\x1b\[\d+;\d+;\d+M"               # urxvt mouse
    r"|\x1b\[M[\x20-\U0010ffff]{3}"      # X10 mouse
    r"|\x1b\[[IO]"                       # focus in / out
    r"|\x1b\[[?>=][\d;]*c"               # device attributes
    r"|\x1b\[\??\d+;\d+(?:;\d+)?R"       # cursor position (a modified F3 looks the same: the page marks keys)
    r"|\x1b\[\??\d*n"                    # status report
    r"|\x1b\[\??[\d;]*\$y"               # mode report
    r"|\x1b\[\d+(?:;\d+)*t"              # window size
    r"|\x1b\[\?\d*u"                     # keyboard flags
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC answer (colours)
    r"|\x1bP[^\x1b]*\x1b\\"              # DCS answer
)
_REPLIES_ONLY = re.compile(f"(?:{_REPLY})+")


def is_terminal_reply(data: str | bytes) -> bool:
    """Is this input only the terminal's own reports and replies, with no key
    the operator typed in it? Then it is not typing. The page marks its
    input (`typed`); this is for a message that does not say."""
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    return bool(data) and _REPLIES_ONLY.fullmatch(data) is not None


def note_typing(data_root: Path, row: dict[str, Any], keys: int) -> None:
    """One line per report: when the operator typed into which terminal, and
    how many keys. Counts only — what was typed is never kept."""
    p = folder(data_root) / TYPING
    from .typing_retention import HEADER, repair_tail
    with acquire_flock(lock_path(p), mode="a"), p.open("a+b") as f:
        repair_tail(p, f)
        if not f.tell():
            f.write(HEADER)
        line = ",".join([time.strftime("%Y-%m-%dT%H:%M:%S"), str(row.get("id") or ""),
                         str(row.get("project") or ""), str(row.get("agent_id") or ""), str(keys)])
        f.write((line + "\n").encode())


@dataclass
class _TypingHistory:
    path: Path
    identity: tuple[int, int]
    stamp: tuple[int, int, int] = (0, 0, 0)
    offset: int = 0
    checkpoint: bytes = b""
    days: dict[str, dict[str, set[str]]] = field(default_factory=dict)


_TYPING_CHECKPOINT_BYTES = 256
_typing_lock = threading.Lock()
_typing_history: _TypingHistory | None = None


def typing_minutes(data_root: Path, day: str) -> dict[str, int]:
    """Project → minutes of `day` in which the operator typed."""
    global _typing_history
    path = Path(data_root) / FOLDER / TYPING
    with _typing_lock:
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            _typing_history = None
            return {}
        with stream:
            st = os.fstat(stream.fileno())
            identity = (st.st_dev, st.st_ino)
            stamp = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            history = _typing_history
            if (history is None or history.path != path or history.identity != identity
                    or (history.stamp != stamp and st.st_size <= history.stamp[0])):
                history = _TypingHistory(path, identity)
            elif history.stamp != stamp and history.checkpoint:
                # Truncation and regrowth can retain the inode and increase
                # the size. Check the bytes immediately before the saved offset.
                stream.seek(history.offset - len(history.checkpoint))
                if stream.read(len(history.checkpoint)) != history.checkpoint:
                    history = _TypingHistory(path, identity)
            if history.stamp != stamp:
                stream.seek(history.offset)
                while history.offset < st.st_size:
                    line = stream.readline(st.st_size - history.offset)
                    if not line.endswith(b"\n"):
                        break  # a concurrent append has not finished this line
                    if history.offset:  # skip the CSV header
                        parts = line.decode("utf-8").split(",")
                        if len(parts) >= 5:
                            by_project = history.days.setdefault(parts[0][:10], {})
                            by_project.setdefault(parts[2], set()).add(parts[0][:16])
                    history.offset += len(line)
                    history.checkpoint = (history.checkpoint + line)[-_TYPING_CHECKPOINT_BYTES:]
                history.stamp = stamp
            _typing_history = history
            return {project: len(minutes) for project, minutes in history.days.get(day, {}).items()}


# ---------------------------------------------------------------------------
# What runs where
# ---------------------------------------------------------------------------


def tmux_panes(data_root: Path) -> dict[str, dict[str, Any]]:
    """Every Slightly Parallel tmux session: foreground program, last print, its pid."""
    if tmux_path() is None:
        return {}
    got = tmux_read(data_root, "list-panes", "-a", "-f", "#{&&:#{window_active},#{pane_active}}", "-F",
                    "#{session_name}\t#{pane_current_command}\t#{window_activity}\t#{pane_dead}\t#{pane_pid}")
    out: dict[str, dict[str, Any]] = {}
    for line in got.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 5 or not parts[0].startswith(PREFIX):
            continue
        try:
            activity = float(parts[2])
        except ValueError:
            activity = 0.0
        out[parts[0][len(PREFIX):]] = {"fg": parts[1], "activity": activity, "dead": parts[3] == "1", "pid": parts[4]}
    return out


def _read_link_metadata(meta_path: Path) -> dict[str, Any] | None:
    """Keep the complete on-disk metadata for terminal-linked chats."""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return meta if isinstance(meta, dict) and meta.get("terminal") else None


def _scan_agent_links(root: Path, meta_cache: _LinkMetadataCache, panes: dict[str, dict[str, Any]] | None = None,
                      walk: _LinkWalk | None = None, recent: bool = False, touched: frozenset[str] = frozenset(),
                      watched: bool = False):
    """``panes``: tmux's panes when the caller has just read them (the terminal list).
    ``walk`` keeps the folders' listings between reads. ``recent``: a poll's
    read by recency (see LINK_HOT_S); without it every chat is looked at.
    ``touched``: the meta.json paths the watcher reported since the last read;
    ``watched``: it runs, and what it did not report has not changed."""
    from . import tablink

    next_cache: _LinkMetadataCache = {}
    out = _AgentLinks()
    newest: dict[str, tuple[int, str]] = {}
    marked_tids: set[str] = set()
    ambiguous_marks: set[str] = set()
    turn_tids: set[str] = set()
    ambiguous_turns: set[str] = set()
    crumbs = None
    hot_after_ns = (_link_clock() - LINK_HOT_S) * 1e9
    # A read of every chat builds a path object for each meta.json, as it
    # always has. Behind a busy thread a file call costs a wait for the
    # interpreter when the calls follow each other closely; the work on the
    # path between two of them keeps that wait from every call (measured: 300
    # stats in a row 1.3 s, with that work between them 0.8 s).
    chats = _link_chats(root, walk, not recent)
    entries: list[tuple[str, dict[str, Any]]] = []
    need_panes = False
    for folder_name, chat in chats:
        meta_path = os.path.join(chat, "meta.json") if recent else str(Path(chat) / "meta.json")
        cached = meta_cache.get(meta_path)
        look = True
        if recent and cached is not None and meta_path not in touched and (watched or cached[0][3] < hot_after_ns):
            # Not changed for a while: looked at only while a live tab is its chat's.
            kept = cached[1]
            if watched or kept is None:
                look = False
            elif panes is not None:
                pane = panes.get(str(kept["terminal"]))
                look = pane is not None and not pane["dead"]
        if look:
            try:
                st = os.stat(meta_path) if recent else Path(meta_path).stat()
                stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                meta = cached[1] if cached is not None and cached[0] == stamp else _read_link_metadata(Path(meta_path))
            except OSError:
                continue
            next_cache[meta_path] = (stamp, meta)
        else:
            next_cache[meta_path] = cached  # type: ignore[assignment]
            meta = cached[1]  # type: ignore[index]
        if meta is None or meta.get("helper"):
            continue
        agent = str(meta.get("agent_id") or folder_name)
        if not need_panes and (meta.get("tool") == "codex" or agent.startswith("codex-") or tablink.has_recorded_screen_link(meta)):
            need_panes = True
        entries.append((agent, meta))
    if need_panes and panes is None:
        panes = tmux_panes(root)
    mark_candidates = [(agent, meta) for agent, meta in entries if tablink.has_recorded_screen_link(meta)]
    marks = tablink.mark_snapshot(root, candidates=mark_candidates, panes=panes or {})
    helper_cache: dict[str, bool] = {}

    def get_crumbs() -> list[dict[str, Any]]:
        nonlocal crumbs
        if crumbs is None:
            crumbs = tablink.process_breadcrumbs(root, watched=watched)
        return crumbs

    for agent, meta in entries:
        tid = str(meta["terminal"])
        activity = max(str(meta.get("last_active") or ""), str(meta.get("terminal_at") or ""))
        codex = meta.get("tool") == "codex" or agent.startswith("codex-")
        screen_linked = tablink.has_recorded_screen_link(meta)
        pane = panes.get(tid) if (codex or screen_linked) and panes is not None else None
        if codex and meta.get("codex_tab") == tid:
            activity = max(activity, str(meta.get("codex_tab_at") or ""))
            if tid not in out.remembered or out.remembered[tid][0] < activity:
                out.remembered[tid] = (activity, agent)
        held_by = tablink.recorded_tab_holds(
            meta,
            agent,
            tid,
            pane=pane,
            get_crumbs=get_crumbs,
            data_root=root,
            marks=marks,
            helper_cache=helper_cache,
        )
        if not held_by or tid in ambiguous_marks:
            continue
        if held_by == "mark":
            if tid in marked_tids:
                ambiguous_marks.add(tid)
                out.pop(tid, None)
                continue
            marked_tids.add(tid)
        elif held_by == "turn":
            if tid in ambiguous_turns:
                continue
            if tid in turn_tids:
                ambiguous_turns.add(tid)
                if out.get(tid, {}).get("by") == "turn":
                    out.pop(tid, None)
                    newest.pop(tid, None)
                continue
            turn_tids.add(tid)
        moved_from = str(meta.get("moved_from") or "").strip()
        if moved_from and moved_from != tid:
            moved_at = str(meta.get("moved_at") or activity)
            if moved_from not in out.moved or out.moved[moved_from][0] < moved_at:
                out.moved[moved_from] = (moved_at, {"agent_id": agent, "to": tid})
        tier = 3 if held_by == "mark" else 1 if held_by == "turn" else 2
        rank = (tier, activity)
        if tid in newest and newest[tid] >= rank:
            continue
        newest[tid] = rank
        stop = meta.get("last_stop")
        out[tid] = {"agent_id": agent, "by": held_by, "project": meta.get("project") or "",
                    "last_active": meta.get("last_active") or "",
                    "last_stop": (stop.get("at") or "") if isinstance(stop, dict) else "",
                    "pending_turn": meta.get("pending_turn"),
                    "pending_started": meta.get("pending_started") or "",
                    "helper": bool(meta.get("helper"))}
    return out, next_cache


def agent_links(data_root: Path, *, fresh: bool = False, panes: dict[str, dict[str, Any]] | None = None,
                recent: bool = False) -> dict[str, dict[str, Any]]:
    """Terminal → newest recorded agent. Codex requires process proof for a
    live pane and a dedicated SessionStart association after server loss.
    ``panes``: tmux's panes when the caller has just read them.
    ``recent``: the page's poll, which reads by recency (LINK_HOT_S,
    LINK_COLD_S); every other caller gets a read that looked at every chat."""
    global _link_cache, _link_meta_cache, _link_recent_cache
    root = Path(data_root)
    with _link_lock:
        now = time.monotonic()
        cached_root, cached_at, cached_links = _link_cache
        if not fresh and cached_root == root and (now - cached_at < 3 or root in _link_refreshing):
            return cached_links
        if recent and not fresh:
            recent_root, recent_at, recent_links = _link_recent_cache
            if recent_root == root and now - recent_at < 3:
                return recent_links
        meta_root, meta_cache = _link_meta_cache
        if meta_root != root:
            meta_cache = {}
        walk = _link_walks.get(root)
        if walk is None:
            while len(_link_walks) >= _LINK_WALKS_KEPT:
                del _link_walks[next(iter(_link_walks))]
            walk = _link_walks[root] = _LinkWalk()
        # A changed meta.json these reads have not seen (a new chat, or the
        # watcher names the file another way) makes the read complete.
        read = walk.begin(now, recent and not fresh and bool(meta_cache), meta_cache.keys())
        by_recency = read.quick
        alive = _link_watchers.get(root)
        watched = by_recency and alive is not None and alive()
        if not by_recency:
            _link_refreshing[root] = _link_refreshing.get(root, 0) + 1
    kept = False
    try:
        with request_profile.stage(agent_links):        # not for an answer that was kept: most calls get one
            out, next_cache = _scan_agent_links(root, meta_cache, panes, walk, by_recency, read.touched, watched)
        with _link_lock:
            # Each read starts from the kept view of every chat and writes it
            # back whole; one that another overtook answers its caller and keeps nothing.
            if _link_walks.get(root) is walk and walk.keep(read):
                kept = True
                _link_meta_cache = (root, next_cache)
                if by_recency:
                    _link_recent_cache = (root, now, out)
                else:
                    _link_cache = (root, now, out)
        return out
    finally:
        with _link_lock:
            if not kept:
                walk.give_back(read)
            if not by_recency:
                _link_refreshing[root] -= 1
                if not _link_refreshing[root]:
                    del _link_refreshing[root]


def note_agent_tabs(data_root: Path, panes: dict[str, dict[str, Any]], links: dict[str, dict[str, Any]]) -> None:
    """A live tab that shows an agent and has no chat yet: a chat that was not
    looked at lately may have just taken it (an old chat resumed by hand), so
    the next read of the links looks at every chat. Once for each such tab."""
    unlinked = frozenset(sid for sid, pane in panes.items() if not pane["dead"] and sid not in links
                         and pane["fg"].split("/")[-1].lstrip("-") in AGENT_PROGRAMS)
    with _link_lock:
        walk = _link_walks.get(Path(data_root))
        if walk is not None:
            if unlinked - walk.unlinked:
                walk.complete_due = True
            walk.unlinked = unlinked


AGENT_PROGRAMS = {"claude", "codex", "opencode", "aider", "gemini", "agy"}


def live_agent_program(foreground, state, agent, *, cli=None):
    """A saved chat link alone does not establish that its CLI still runs."""
    if not agent or state not in ("working", "waiting", "running"):
        return False
    name = (foreground or "").split("/")[-1].lstrip("-").lower()
    expected = TOOL_EXECUTABLE.get(cli) if cli is not None else TOOL_EXECUTABLE.get(hookshared.agent_tool_of(agent), name)
    return name in AGENT_PROGRAMS and expected == name


def state_of(fg: str, activity: float, now: float, link: dict[str, Any] | None, dead: bool) -> str:
    """Summarize an observed foreground program, or report unknown when it cannot be named."""
    if dead:
        return "ended"
    name = fg.split("/")[-1].lstrip("-") if fg else ""
    if name in SHELLS:
        return "shell"
    if not name:
        return "unknown"
    if link and link.get("last_stop") and str(link["last_stop"]) >= str(link.get("last_active") or ""):
        # The agent finished its answer after your last message.
        return "waiting" if now - activity > 1.5 else "working"
    if now - activity < QUIET_SECONDS:
        return "working"
    # Quiet: an agent is waiting for you; a server or a sleep is only running.
    return "waiting" if (link or name in AGENT_PROGRAMS) else "running"


# /proc/<pid>/stat fields after the closing parenthesis begin at field 3 (state).
_PROC_STAT_TPGID_INDEX = 5  # field 8, foreground process group


def _foreground_process_group(pid: int) -> int:
    # The pane PID is usually the login shell, not its foreground process.
    stat = Path(f"/proc/{pid}/stat")
    if stat.is_file():
        return int(stat.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()[_PROC_STAT_TPGID_INDEX])
    return int(subprocess.check_output(["ps", "-o", "tpgid=", "-p", str(pid)],
                                       timeout=FOREGROUND_PS_TIMEOUT_S, encoding="utf-8").strip())


def _codex_tui_agent(pane: dict[str, Any], display: DisplayProcesses | None = None) -> str:
    """The thread whose writer lock the foreground local Codex TUI holds before its first prompt."""
    foreground = pane.get("fg")
    if pane.get("dead") or not isinstance(foreground, str) or not foreground:
        return ""
    if Path(foreground).stem.lower() not in {"node", "codex"}:
        return ""
    return _codex_writer(pane, display)


@request_profile.staged
def _codex_writer(pane: dict[str, Any], display: DisplayProcesses | None) -> str:
    """What the processes of a pane that may run a Codex TUI say (_codex_tui_agent)."""
    import psutil

    try:
        read = psutil.Process if display is None else display.process
        group_of = _foreground_process_group if display is None else display.foreground_group
        root = read(int(pane.get("pid") or 0))
        group = None if WINDOWS else group_of(root.pid)
        if group is not None and group <= 0:
            return ""
        process = root if group is None else read(group)
        candidates: list[tuple[psutil.Process, ...]] = [(process,)]
        if group is None or Path(process.exe()).stem.lower() == "node":
            if display is None:
                children = process.children(recursive=True) if group is None else process.children()
                candidates.extend((child,) for child in children)
            else:
                candidates.extend(display.descendants(process, recursive=group is None))

        writers: list[tuple[str, tuple[psutil.Process, ...]]] = []
        for path in candidates:
            process = path[-1]
            if group is not None and process.pid != group and os.getpgid(process.pid) != group:
                continue
            if Path(process.exe()).stem.lower() != "codex":
                continue
            argv = process.cmdline()[1:]
            if any(arg in argv for arg in ("exec", "app-server", "mcp-server")):
                continue
            for handle in process.open_files():
                handle_path = Path(handle.path)
                if (handle_path.parent.name == "thread-writer-locks" and
                        re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.lock", handle_path.name)):
                    writers.append((handle_path.stem, path))

        threads = set()
        # Read after open_files(): a number may have passed to another process meanwhile.
        later = display.look_again() if display is not None and writers else None
        for thread, path in writers:
            if later is not None:
                if any(not later.current(proc) for proc in path):
                    continue
                # Unix can reparent a child after the display snapshot.
                # Windows parent IDs are fixed at creation. The snapshot
                # checks the birth time and we verify every ancestor above.
                process = path[-1]
                if (group is not None and len(path) > 1
                        and (later.parent(process) != path[-2].pid or os.getpgid(process.pid) != group)):
                    continue
            threads.add(thread)
        if len(threads) == 1:
            if (later is not None and
                    (not later.current(root) or group is not None and later.foreground_group(root.pid) != group)):
                return ""
            from .hookshared import session_key
            return "codex-" + session_key("codex", threads.pop())
    except (OSError, psutil.Error, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return ""


PlainStatus = dict[str, dict[str, Any]]


def _registered(data_root: Path, plain: PlainStatus | Callable[[], tuple[PlainStatus, set[str]]] | None,
                ) -> tuple[list[dict[str, Any]], PlainStatus, set[str], dict[str, dict[str, Any]]]:
    """The registry's rows with what holds each one now: the plain PTYs,
    the ids still opening, and tmux's panes."""
    rs = rows(data_root)
    if not rs:
        # Nothing to ask tmux about: a read must not write (its config, a folder).
        return [], {}, set(), {}
    # Sample held PTYs after reading the registry. A newly persisted row
    # can already be in the registry while its shell is still opening.
    if callable(plain):
        plain, pending = plain()
        # A failed start may remove the row and release the reservation
        # between the registry read and this snapshot. Recheck only when a
        # plain row could otherwise be reported as ended. A listing begun
        # after a failed open sees the rollback in its first registry read.
        if any(row.get("backend") != "tmux" and not row.get("asleep")
               and row["id"] not in plain and row["id"] not in pending for row in rs):
            present = {row["id"] for row in rows(data_root)}
            rs = [row for row in rs if row["id"] in present]
    else:
        plain, pending = plain or {}, set()
    panes = tmux_panes(data_root) if any(row.get("backend") == "tmux" for row in rs) else {}
    return rs, plain, pending, panes


def live_ids(data_root: Path, plain: PlainStatus | Callable[[], tuple[PlainStatus, set[str]]] | None = None) -> set[str]:
    """The ids `listing` reports in a state other than 'ended' and 'asleep',
    without reading what each terminal runs: a tmux row whose pane is alive,
    a plain row whose PTY is held."""
    rs, plain, _pending, panes = _registered(data_root, plain)
    out = set()
    for r in rs:
        p = panes.get(r["id"]) if r.get("backend") == "tmux" else plain.get(r["id"])
        if p and not (r.get("backend") == "tmux" and p["dead"]):
            out.add(r["id"])
    return out


def listing(data_root: Path, plain: PlainStatus | Callable[[], tuple[PlainStatus, set[str]]] | None = None,
            parents: dict[int, int] | None = None, fresh_links: bool = False,
            display: DisplayProcesses | None = None, recent_links: bool = False) -> list[dict[str, Any]]:
    """Every terminal with its state; a tmux one that is gone is 'ended'.
    `recent_links`: the page's poll, whose links are read by recency (agent_links).
    `parents` (pid → parent pid) is a process-table snapshot the caller read
    already; without it the first shell row reads one (_parent_pids)."""
    now = time.time()
    rs, plain, pending, panes = _registered(data_root, plain)
    if not rs:
        return []
    tmux_rows = any(row.get("backend") == "tmux" for row in rs)
    # The links' own check of Codex panes uses the panes read above, not a second tmux run.
    links = agent_links(data_root, fresh=fresh_links, panes=panes if tmux_rows else None, recent=recent_links)
    if recent_links and tmux_rows:
        note_agent_tabs(data_root, panes, links)
    remembered = links.remembered if isinstance(links, _AgentLinks) else {}
    moved_map = links.moved if isinstance(links, _AgentLinks) else {}
    label_of = {r["id"]: str(r.get("label") or r.get("project") or r["id"]) for r in rs}
    live_ids = set(label_of)
    owner_tab: dict[str, str] = {}
    from . import tablink

    marks = tablink.mark_snapshot(data_root, panes=panes)
    prepared: list[tuple[dict[str, Any], str, dict[str, Any] | None, dict[str, Any] | None, str, str, float, str]] = []
    for r in rs:
        sid = r["id"]
        link = links.get(sid)
        if r.get("backend") == "tmux":
            p = panes.get(sid)
            st = state_of(p["fg"], p["activity"], now, link, p["dead"]) if p else "ended"
            fg, last = (p or {}).get("fg", ""), (p or {}).get("activity", 0.0)
        else:
            p = plain.get(sid)
            if p is None and sid in pending and not r.get("asleep"):
                continue
            st = state_of(p["fg"], p["activity"], now, link, False) if p else "ended"
            fg, last = (p or {}).get("fg", ""), (p or {}).get("activity", 0.0)
        if st == "ended" and r.get("asleep"):
            st = "asleep"
        raw_tui = _codex_tui_agent(p, display) if p else ""
        tui_agent = tablink.accept_writer_lock(data_root, sid, raw_tui, links=links, marks=marks) if raw_tui else ""
        live_row = st not in ("ended", "asleep")
        chosen = tablink.tab_current_agent(link, tui_agent, live=live_row)
        if chosen and (tui_agent or live_row or link):
            owner_tab[chosen] = sid
        prepared.append((r, sid, link, p, st, fg, last, chosen))
    out = []
    probes: list[tuple[dict[str, Any], tuple[str, str, str, float]]] = []
    wake_places: dict[str, str] = {}
    having: Any = ... if parents is None else (set(parents.values()) or None)  # pids with a child
    team_mode = None
    for r, sid, _link, p, st, fg, last, current_agent in prepared:
        # A shell at its prompt that runs nothing at all: what «Close unneeded» may call empty.
        # One process-table scan per listing, only when a shell row needs it (tk_c904e54a: the hot path).
        pid = (p or {}).get("pid")
        idle = False
        if st == "shell" and pid is not None and r.get("backend") == "tmux":
            if having is ...:
                having = _parent_pids() if display is None else (display.children or None)
            try:
                idle = having is not None and int(pid) not in having
            except (TypeError, ValueError):
                idle = False
        saved_agent = row_agent(r, wake=st == "asleep")
        moved_agent = ""
        moved_to = ""
        if role_of(r) != "server" and not current_agent:
            if saved_agent and owner_tab.get(saved_agent) and owner_tab[saved_agent] != sid:
                moved_agent, moved_to = saved_agent, owner_tab[saved_agent]
                saved_agent = ""
            elif not saved_agent and sid in moved_map:
                rec = moved_map[sid][1]
                dest = owner_tab.get(rec["agent_id"]) or rec["to"]
                if dest and dest != sid and dest in live_ids:
                    moved_agent, moved_to = rec["agent_id"], dest
        # The capture link can outlive its CLI in an ordinary shell.
        linked = live_agent_program(fg, st, current_agent)
        if linked and team_mode is None and role_of(r) == "shell":
            from .agentops.mode import team_enabled
            team_mode = team_enabled(data_root)
        role = role_of(r, live_agent=linked and bool(team_mode))
        item = {**r, "role": role, "state": st, "program": fg, "last_output": last, "idle_shell": idle,
                "agent_id": current_agent or saved_agent}
        if r.get("backend") == "tmux" and p and p.get("pid") and st in ("working", "waiting"):
            agent = item["agent_id"]
            tool = hookshared.agent_tool_of(agent) or {
                "codex": "codex", "claude": "claude-code", "agy": "antigravity", "opencode": "opencode",
            }.get(fg, "")
            if tool in ("codex", "claude-code", "antigravity", "opencode"):
                probes.append((item, (sid, tool, p["pid"], p["activity"])))
        if r.get("restore_status") == "failed" and p:
            item["restore_screen"] = True
        remembered_here = remembered.get(sid, ("", ""))[1]
        if remembered_here and owner_tab.get(remembered_here) and owner_tab[remembered_here] != sid:
            remembered_here = ""
        owner = item["agent_id"] or remembered_here
        if owner and role_of(r) != "server":
            item["remembered_agent"] = owner
        if moved_agent and moved_to:
            item["moved_agent"] = moved_agent
            item["moved_to"] = moved_to
            if moved_to in label_of:
                item["moved_to_label"] = label_of[moved_to]
        if st == "asleep":
            item["wake_revision"] = wake_revision(r)
            # Sleeping tabs share a few folders: each is resolved once a list.
            place = str(r.get("cwd") or "")
            if (cwd := wake_places.get(place)) is None:
                cwd = wake_places[place] = wake_cwd(r)
            if cwd_has_controls(cwd):
                item["wake_cwd_has_controls"] = True
            else:
                item["wake_cwd"] = cwd
        out.append(item)
    if probes:
        # One tmux process reads every pane whose screen changed since its last probe.
        questions = _startup_questions(data_root, [pane for _, pane in probes])
        for item, pane in probes:
            if question := questions[pane[0]]:
                item.update(state="waiting", startup_question=question)
            if perm := _cached_pane_permission(data_root, pane):
                item.update(state="waiting", agent_permission={"text": perm[1], "at": pane[3], "kind": perm[0]})
            if err := _cached_pane_error(data_root, pane):
                item.update(state="waiting", agent_error={"text": err, "at": pane[3]})
            prompt_idle = _cached_pane_prompt_idle(data_root, pane)
            if prompt_idle is not None:
                item["prompt_idle"] = prompt_idle
    # Why an agent's tab stands still (stall.py): one answer for this list,
    # the SP check and delivery.
    from . import stall
    stall.annotate(data_root, out, {sid: link for _r, sid, link, *_rest in prepared},
                   {sid: (p or {}).get("pid") for _r, sid, _l, p, *_rest in prepared}, now, display=display)
    out.sort(key=lambda x: x.get("created") or "")
    return out


_PROC = "/proc"


def foreground_of_fd(fd: int) -> str:
    """The program in the foreground of a pty: Linux's /proc, else ps
    (macOS has no /proc, and every plain terminal read as idle there)."""
    try:
        pgid = os.tcgetpgrp(fd)
    except (OSError, ValueError):
        return ""
    try:
        return Path(f"{_PROC}/{pgid}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-o", "comm=", "-p", str(pgid)], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=FOREGROUND_PS_TIMEOUT_S).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return os.path.basename(out)


#: A console host is a ConPTY's helper, not a program the operator runs.
_HOSTS = {"conhost", "openconsole"}


def _parent_pids() -> set[int] | None:
    """Every pid that has a child, from one scan of the process table (the
    snapshot psutil's own Process.children reads). None when it cannot be
    read: then no shell counts as idle."""
    from .terminal_limit import _process_parents  # it imports this module
    try:
        parents = set(_process_parents().values())
    except Exception:  # noqa: BLE001 — unreadable is «not known», never «idle»
        return None
    return parents or None


def shell_idle(pid: Any) -> bool | None:
    """A terminal's shell runs nothing: its process has no child at all — no
    command, script, server or background job (tk_62ac0568). The program
    tmux names in front is not enough: a running ``./run.sh`` shows as bash.
    None when the process cannot be read. One process; ``listing`` scans the
    process table once for all its rows instead (_parent_pids)."""
    if WINDOWS:
        # ConPTY has no readable input line. A console host or a quiet
        # foreground process cannot establish that the tab is empty.
        return None
    try:
        import psutil
        return not psutil.Process(int(pid)).children()
    except ImportError:  # pragma: no cover — psutil is a backend dependency
        return None
    except Exception:  # noqa: BLE001 — unreadable is «not known», never «idle»
        return None


def input_line(data_root: Path, sid: str) -> dict[str, Any]:
    """The line the cursor stands on, the cursor's column on it, and whether
    the pane's shell runs nothing (shell_idle): what «Close unneeded» needs
    to call a terminal empty. Reads only."""
    out = tmux_read(data_root, "display-message", "-p", "-t", PREFIX + sid, "#{cursor_x}\t#{cursor_y}\t#{pane_pid}")
    if out.returncode != 0:
        raise TmuxError((out.stderr or "").strip() or "the pane could not be read")
    parts = (out.stdout or "").strip().split("\t")
    try:
        x, y = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        raise TmuxError("the cursor could not be read") from None
    got = tmux_read(data_root, "capture-pane", "-p", "-t", PREFIX + sid, "-S", str(y), "-E", str(y))
    # The cursor's line continues the one above it (a long input wrapped):
    # joined (-J) the two lines read as one.
    pair = [tmux_read(data_root, "capture-pane", "-p", *join, "-t", PREFIX + sid, "-S", str(y - 1), "-E", str(y))
            for join in ((), ("-J",))]
    for capture in (got, *pair):
        if capture.returncode or not capture.stdout:
            raise TmuxError((capture.stderr or "").strip() or "the pane could not be read")
    wrapped = pair[1].stdout.count("\n") < pair[0].stdout.count("\n")
    return {"line": (got.stdout or "").rstrip("\n"), "x": x, "wrapped": wrapped,
            "idle_shell": shell_idle(parts[2] if len(parts) > 2 else None) is True}


@request_profile.staged
def foreground_of_pid(pid: int, children: dict[int, list[int]] | None = None) -> str:
    """Windows has no foreground process group: the program a plain terminal
    runs is read from its shell's process tree instead — the newest process
    at the bottom of it (``claude`` under ``pwsh``; a build's last child),
    the shell itself when it has no children. "" when the shell is gone.
    It names what runs, not what holds the keyboard: a program left running
    in the background with ``Start-Process -NoNewWindow`` counts as running."""
    try:
        import psutil
    except ImportError:  # pragma: no cover — psutil is a backend dependency
        return ""

    def name_of(p: Any) -> str:
        n = os.path.basename(p.name() or "")
        return n[:-4] if n.lower().endswith(".exe") else n

    try:
        here = psutil.Process(pid)
        for _ in range(16):  # a chain of shells is short; a loop is never infinite
            descendants = here.children() if children is None else [psutil.Process(k) for k in children.get(here.pid, ())]
            kids = [k for k in descendants if name_of(k).lower() not in _HOSTS]
            if not kids:
                return name_of(here)
            here = max(kids, key=lambda k: k.create_time())
    except (psutil.Error, OSError):
        return ""
    return name_of(here)
