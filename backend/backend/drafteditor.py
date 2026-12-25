"""The CLIs' external editor, with private hand-offs for terminal draft recovery."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable

import psutil

from . import termlib
from .file_safety import atomic_write, replace_file

HANDOFF_TIMEOUT_SECONDS = 2.0
HANDOFF_POLL_SECONDS = 0.02
MAX_BYTES = 256 * 1024
ENV_KEY = "SP_DRAFT_EDITOR"
_DELEGATE = "SP_DRAFT_EDITOR_DELEGATE"
_TERMINAL_ID = re.compile(r"t[0-9a-f]{8}")
_LAUNCH_TOKEN = re.compile(r"[0-9a-f]{32}")
_AGENT_COMMAND = re.compile(r"(?:claude|codex|agy|opencode)(?: |$)")
_CONTROL = re.compile(rb"[\x00-\x08\x0b-\x1f\x7f]")
_MARKER = re.compile(rb"\[(?:Image|Pasted (?:Content|text)|Attachment)\b", re.IGNORECASE)


def load(path: Path) -> dict[str, Any]:
    try:
        obj = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def store(path: Path, value: dict[str, Any]) -> None:
    atomic_write(path, json.dumps(value) + "\n", mode=0o600)


def _paths(folder: Path) -> tuple[Path, Path, Path]:
    return folder / "request.json", folder / "prepared.json", folder / "grant.json"


_FALLBACK_EDITORS = ("notepad",) if os.name == "nt" else ("sensible-editor", "nano", "vim", "vi")


def _ordinary_editor(path: Path) -> int:
    raw = os.environ.get(_DELEGATE, "")
    argv = shlex.split(raw)
    if argv:
        os.execvp(argv[0], [*argv, str(path)])
        return 0
    for candidate in _FALLBACK_EDITORS:
        found = shutil.which(candidate)
        if found:
            os.execvp(found, [found, str(path)])
            return 0
    print("Neither VISUAL nor EDITOR was configured.", file=sys.stderr)
    return 1


def handoff(folder: Path, path: Path, launch_token: str) -> int:
    request_path, prepared, grant = _paths(folder)
    request = load(request_path)
    if not request:
        return _ordinary_editor(path)
    request_id = str(request.get("id", ""))
    expiry = float(request.get("expires", 0))
    if not hmac.compare_digest(str(request.get("launch", "")), launch_token):
        return 1
    # The file is untouched from here to the grant. Antigravity shows an error
    # in place of the draft after any other code, Codex trims it after 0.
    declined = 0 if request.get("declined") == 0 else 1
    mode = request.get("operation")
    if mode == "verify_keep":
        # A server started before "declined" existed says it so. To be removed in the release after this one.
        mode, declined = "verify", 0
    if time.monotonic() >= expiry:
        return declined
    try:
        before = path.read_bytes()
        if len(before) > MAX_BYTES or _CONTROL.search(before) or _MARKER.search(before):
            store(prepared, {"id": request_id, "refused": True})
            return declined
        before_text = before.decode("utf-8")
        if mode == "stash" and before:
            replacement = b""
        elif mode == "restore" and not before:
            # Codex trims at import. The caller uses bracketed paste for
            # drafts that have trailing whitespace.
            replacement = request["text"].encode("utf-8")
        elif mode == "verify":
            replacement = before
        else:
            return declined
        # The caller cannot authorize the edit until it has saved the exact
        # bytes. Until then the source file is untouched.
        store(prepared, {"id": request_id, "text": before_text})
        while time.monotonic() < expiry:
            if load(grant).get("id") == request_id:
                if load(request_path).get("id") != request_id or path.read_bytes() != before:
                    return declined
                if mode == "verify":
                    store(prepared, {"id": request_id, "completed": True})
                    return declined
                atomic_write(path, replacement, mode=0o600)
                store(prepared, {"id": request_id, "completed": True})
                return 0
            time.sleep(HANDOFF_POLL_SECONDS)
    except (OSError, ValueError, KeyError, TypeError):
        return declined
    return declined


def command(folder: Path, launch_token: str) -> str:
    package_root = str(Path(__file__).resolve().parents[1])
    bootstrap = (f"import sys; from pathlib import Path; sys.path.insert(0, {package_root!r}); "
                 "from backend.drafteditor import handoff; "
                 "raise SystemExit(handoff(Path(sys.argv[1]), Path(sys.argv[3]), sys.argv[2]))")
    return shlex.join([sys.executable, "-I", "-c", bootstrap, str(folder), launch_token])


def folder_for(root: Path, sid: str, token: str) -> Path:
    if not _TERMINAL_ID.fullmatch(sid) or not _LAUNCH_TOKEN.fullmatch(token):
        raise ValueError("invalid terminal draft editor identity")
    return termlib.folder(root) / "draft-editors" / sid / token


def _launch_environment(root: Path, sid: str) -> dict[str, str]:
    token = secrets.token_hex(16)
    # Codex accepts a single executable reliably even when the data root or
    # the server's Python path has spaces. Keep the script under tmux's
    # per-user, private socket directory.
    try:
        socket_dir = termlib._socket_dir()
        if any(ch.isspace() for ch in str(socket_dir)):
            return {}
        socket_dir.mkdir(mode=0o700, exist_ok=True)
        stat = socket_dir.stat()
        if socket_dir.is_symlink() or stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            return {}
        launcher = socket_dir / f"{termlib.socket_of(root)}-draft-{sid}"
        atomic_write(launcher, "#!/bin/sh\nexec " + command(folder_for(root, sid, token), token) + ' "$@"\n',
                     mode=0o700)
    except (OSError, ValueError):
        return {}
    return {ENV_KEY: token, "VISUAL": str(launcher), "EDITOR": str(launcher)}


def for_launch(root: Path, sid: str, original: str) -> str:
    """Scope the editor to an agent launch and retain the shell's ordinary editor."""
    env = _launch_environment(root, sid) if _AGENT_COMMAND.match(original) else {}
    if not env:
        return original
    assignments = " ".join(f"{key}={termlib.ansi_quote(value, literal=True)}" for key, value in env.items())
    return f'{_DELEGATE}="${{VISUAL:-${{EDITOR:-}}}}" {assignments} {original}'


def _agent_executable_name(executable: str) -> str:
    base = executable.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(?:exe|cmd|bat)$", "", base)


def for_restore(root: Path, sid: str, executable: str) -> list[str]:
    """Pass the editor to tmux directly while keeping its inherited editor."""
    if _agent_executable_name(executable) not in ("claude", "codex", "agy", "opencode"):
        return []
    env = _launch_environment(root, sid)
    if not env:
        return []
    for key in ("VISUAL", "EDITOR"):
        inherited = termlib.tmux_read(root, "show-environment", "-g", key)
        prefix = key + "="
        value = inherited.stdout.removesuffix("\n")[len(prefix):] if inherited.stdout.startswith(prefix) else ""
        if inherited.returncode and not termlib.tmux_server_pid(root):
            value = os.environ.get(key, "")
        if value:
            env[_DELEGATE] = value
            break
    env.setdefault(_DELEGATE, "")
    return [arg for key, value in env.items() for arg in ("-e", f"{key}={value}")]


def close(root: Path, sid: str) -> None:
    if _TERMINAL_ID.fullmatch(sid):
        launcher = termlib._socket_dir() / f"{termlib.socket_of(root)}-draft-{sid}"
        launcher.unlink(missing_ok=True)


def connection(root: Path, sid: str, pid: int) -> tuple[Path, str] | None:
    try:
        env = psutil.Process(pid).environ()
        token = env.get(ENV_KEY, "")
        folder = folder_for(root, sid, token)
        if _DELEGATE in env:
            active = env.get("VISUAL") or env.get("EDITOR")
            expected_suffix = f"-draft-{sid}"
            if not active or not active.endswith(expected_suffix) or not Path(active).is_file():
                return None
        return folder, token
    except (psutil.Error, OSError, ValueError):
        return None


def transfer(folder: Path, token: str, operation: str, text: str,
             trigger: Callable[[], bool | None], accept: Callable[[str], bool], *,
             publish: Callable[[Callable[[], None]], bool] | None = None, declined: int = 1,
             refused: Callable[[], None] | None = None) -> bool | None:
    """Commit only a matching editor's request after the caller has saved the draft.
    True: the editor did it. False: it had no leave, so the file is as it was.
    None: it had leave and did not answer in time.
    ``declined``: the editor's exit code when it changes nothing.
    ``refused`` is called when the editor may not take this text, whoever asks."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    request, prepared, grant = _paths(folder)
    pending_grant = grant.with_suffix(".pending")
    request_id = secrets.token_hex(16)
    deadline = time.monotonic() + HANDOFF_TIMEOUT_SECONDS
    try:
        store(request, {"id": request_id, "launch": token, "expires": deadline,
                        "operation": operation, "text": text, "declined": declined})
        if trigger() is not True:
            return False
        while time.monotonic() < deadline:
            result = load(prepared)
            if result.get("id") == request_id and isinstance(before := result.get("text"), str):
                if not accept(before) or time.monotonic() >= deadline:
                    return False
                store(pending_grant, {"id": request_id})
                if time.monotonic() >= deadline:
                    return False
                if publish is None:
                    replace_file(pending_grant, grant)
                elif not publish(lambda: replace_file(pending_grant, grant)):
                    return False
                while time.monotonic() < deadline:
                    result = load(prepared)
                    if result.get("id") == request_id and result.get("completed") is True:
                        return True
                    time.sleep(HANDOFF_POLL_SECONDS)
                return None
            if refused is not None and result.get("id") == request_id and result.get("refused") is True:
                refused()       # and the wait goes on: the tool still draws its screen after the editor
                refused = None
            time.sleep(HANDOFF_POLL_SECONDS)
        return False
    finally:
        for path in (request, prepared, grant, pending_grant):
            path.unlink(missing_ok=True)
