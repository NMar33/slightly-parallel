"""Project hooks for Antigravity CLI and IDE (https://antigravity.google/docs/hooks/).

Invariant: chat.md and turns.jsonl are written solely from complete newline-terminated
JSONL records in transcript order; PreInvocation never opens incomplete turns, and an
unanswered USER_INPUT is opened on Stop only when terminationReason == "USER_CANCELED",
so consecutive USER_INPUTs before a model answer always merge into one turn across any
intermediate normal Stop or partial JSONL boundary without moving transcript_pos into
an incomplete line.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import importlib
import io
import json
import os
import sys
from pathlib import Path
from uuid import UUID

from capture import TurnCapture, _COMMAND_RE, _atomic_write_json, format_signals, msgs, record_failure, shared, terminal_types


def _unwrap_prompt(text: str) -> str:
    if text.startswith("<USER_REQUEST>") and "</USER_REQUEST>" in text:
        return text[len("<USER_REQUEST>"):].rsplit("</USER_REQUEST>", 1)[0].strip("\n")
    return text


def boundary(stream, end: int) -> str:
    position = stream.tell()
    start = max(0, end - io.DEFAULT_BUFFER_SIZE)
    stream.seek(start)
    data = stream.read(end - start)
    stream.seek(position)
    return hashlib.sha256(data).hexdigest()


def _row_time(row: dict) -> str | None:
    raw = row.get("created_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return text


def capture_transcript(cap: TurnCapture, path: Path, conversation: str, continuation: bool, *,
                       open_incomplete: bool = True) -> None:
    # Serialize the read as well as the turn writes. Two Stop processes can
    # otherwise both observe the same offset before either closes the turn.
    with shared.locked(cap.folder / "antigravity-transcript", cap._lock_timeout()) as held:
        if not held:
            raise TimeoutError("another Stop is capturing this transcript")
        meta = cap._load_meta()
        saved = meta.get("transcript_pos") or {}
        saved_pending = str(meta.get("pending_user_text") or "") if meta.get("pending_turn") is not None else ""
        start = cap.transcript_pos(str(path))
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size < start:
                raise ValueError("transcript shorter than its recorded boundary")
            if start and boundary(stream, start) != saved.get("tail"):
                raise ValueError("transcript changed at its recorded boundary")
            stream.seek(start)
            prompt = ""
            prompt_at: str | None = None
            answer = ""
            answer_at: str | None = None

            def finish(end: int) -> None:
                nonlocal saved_pending
                if prompt:
                    cap.open_turn(prompt, session_ref=conversation, snapshot_work=False, started_at=prompt_at)
                checkpoint = {"path": str(path), "pos": end, "tail": boundary(stream, end)}
                cap.complete_turn(
                    answer, close_if_missing=True, continuation=not prompt,
                    transcript_checkpoint=checkpoint, ended_at=answer_at or prompt_at,
                )
                saved_pending = ""

            while True:
                offset = stream.tell()
                raw = stream.readline()
                if not raw or not raw.endswith(b"\n"):
                    # Stop at the last complete newline boundary (`offset`): never parse
                    # or advance transcript_pos into a partial record still being written.
                    if prompt and not answer and open_incomplete:
                        cap.open_turn(prompt, session_ref=conversation, snapshot_work=False, started_at=prompt_at)
                    if answer and (prompt or continuation):
                        finish(offset)
                    return
                row = json.loads(raw)
                content = row.get("content")
                if row.get("type") == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
                    if not isinstance(content, str) or not content.strip():
                        raise ValueError("explicit input without text")
                    text = _unwrap_prompt(content)
                    at = _row_time(row)
                    if prompt:
                        if answer or (saved_pending and prompt.rstrip() == saved_pending):
                            finish(offset)
                            prompt, prompt_at, answer, answer_at = text, at, "", None
                        else:
                            # Two consecutive USER_INPUTs before any reply merge into one turn
                            # instead of emitting a phantom "(reply not in transcript)".
                            prompt = f"{prompt}\n\n{text}"
                            prompt_at = prompt_at or at
                    else:
                        prompt, prompt_at, answer, answer_at = text, at, "", None
                elif ((prompt or continuation) and row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
                      and row.get("status") == "DONE" and not row.get("tool_calls") and isinstance(content, str)):
                    answer = content
                    answer_at = _row_time(row)


def _pre_turn_signals(cap: TurnCapture, prompt: str, root: Path, project: str, agent: str) -> dict:
    meta = cap._load_meta()
    ident = None
    if not meta.get("identity_told"):
        meta["identity_told"] = True
        _atomic_write_json(cap.meta_path, meta)
        now = datetime.now()
        ident = {"agent_id": agent, "project": project, "date": f"{now:%y%m-%d}", "time": f"{now:%H:%M}"}
    said = shared.command_text(prompt) if prompt.strip() else ""
    commands = list(dict.fromkeys(" ".join(m.group(1).lower().split()) for m in _COMMAND_RE.finditer(said)))
    if "sudo" in commands and not shared.standalone_operator_tag(prompt, "#sudo"):
        commands.remove("sudo")
    waiting = msgs.claim_for_hook(root, agent, folder=cap.folder) if prompt.strip() else []
    return {
        "turn_number": int(meta.get("message_count", 0)) + 1,
        "identity": ident,
        "commands": commands,
        "messages": waiting,
    }


def _transcript_path(event: dict, conversation: str) -> Path:
    path = Path(event["transcriptPath"])
    gemini = Path.home() / ".gemini"
    log_dir = Path("brain") / conversation / ".system_generated/logs"
    valid_dirs = {gemini / client / log_dir for client in ("antigravity-cli", "antigravity-ide")}
    if path.parts[:1] == ("~",):
        path = Path.home().joinpath(*path.parts[1:])
    resolved = path.resolve()
    if resolved.parent not in valid_dirs or resolved.name not in {"transcript.jsonl", "transcript_full.jsonl"}:
        raise ValueError("unexpected Antigravity transcript path")
    return resolved


def handle(event: dict, root: Path, project: str) -> dict:
    conversation = str(UUID(event["conversationId"]))
    agent = "ag-" + conversation[:8]
    cap = TurnCapture(root, project, agent)
    name = event.get("hookEventName")
    if name not in ("SessionStart", "PreInvocation", "Stop"):
        return {}
    if name == "PreInvocation" and event.get("invocationNum", 0) != 0:
        return {}
    cwd = event.get("cwd") or ""
    workspace = max((p for p in event.get("workspacePaths") or [] if Path(cwd).is_relative_to(p)), key=len, default=cwd)
    cap.note_origin("antigravity", conversation, cwd)
    if name in ("SessionStart", "PreInvocation"):
        # agy --conversation starts a new process without repeating SessionStart.
        importlib.import_module("claude-code-capture").write_breadcrumb(
            str(root), project, conversation, workspace, tool="antigravity", agent_id=agent)
        if name == "PreInvocation":
            if event.get("transcriptPath"):
                resolved = _transcript_path(event, conversation)
                if resolved.is_file():
                    capture_transcript(cap, resolved, conversation, False, open_incomplete=False)
            prompt = _unwrap_prompt(str(event.get("lastUserInput") or ""))
            signals = _pre_turn_signals(cap, prompt, root, project, agent)
            notice = format_signals(signals, "antigravity")
            if notice:
                return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}
            return {}
        meta = cap._load_meta()
        if not meta.get("identity_told"):
            meta["identity_told"] = True
            _atomic_write_json(cap.meta_path, meta)
        notice = f"[slightly-parallel] project {project} · your agent_id is {agent}"
        return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}
    if event.get("fullyIdle") is False:
        return {}
    resolved = _transcript_path(event, conversation)
    capture_transcript(
        cap, resolved, conversation, bool(event.get("continuationActive")),
        open_incomplete=event.get("terminationReason") == "USER_CANCELED",
    )
    if not event.get("continuationActive"):
        if not (msgs.stop_waiting(root, agent) and terminal_types(str(root), agent, cap.meta_path)):
            notice = msgs.stop_notice(root, agent, folder=cap.folder)
            if notice:
                return {"decision": "continue", "reason": notice}
    return {}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    args = parser.parse_args()
    reply = {}
    try:
        if not args.data_root.is_dir():
            raise FileNotFoundError("capture data root is unavailable")
        reply = handle(json.load(sys.stdin.buffer), args.data_root, args.project)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"[slightly-parallel] Antigravity capture: {exc}", file=sys.stderr)
        if args.data_root.is_dir():
            record_failure(args.data_root, args.project, "?", "antigravity", str(exc))
    print(json.dumps(reply))


if __name__ == "__main__":
    main()
