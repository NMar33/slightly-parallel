"""Project hooks for Antigravity CLI and IDE (https://antigravity.google/docs/hooks/)."""
from __future__ import annotations

import argparse
import hashlib
import importlib
import io
import json
import os
import sys
from pathlib import Path
from uuid import UUID

from capture import TurnCapture, msgs, record_failure, shared


def boundary(stream, end: int) -> str:
    position = stream.tell()
    start = max(0, end - io.DEFAULT_BUFFER_SIZE)
    stream.seek(start)
    data = stream.read(end - start)
    stream.seek(position)
    return hashlib.sha256(data).hexdigest()


def capture_transcript(cap: TurnCapture, path: Path, conversation: str, continuation: bool) -> None:
    # Serialize the read as well as the turn writes. Two Stop processes can
    # otherwise both observe the same offset before either closes the turn.
    with shared.locked(cap.folder / "antigravity-transcript", cap._lock_timeout()) as held:
        if not held:
            raise TimeoutError("another Stop is capturing this transcript")
        saved = cap._load_meta().get("transcript_pos") or {}
        start = cap.transcript_pos(str(path))
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size < start:
                raise ValueError("transcript shorter than its recorded boundary")
            if start and boundary(stream, start) != saved.get("tail"):
                raise ValueError("transcript changed at its recorded boundary")
            stream.seek(start)
            prompt = ""
            answer = ""

            def finish(end: int) -> None:
                if prompt:
                    cap.open_turn(prompt, session_ref=conversation, snapshot_work=False)
                checkpoint = {"path": str(path), "pos": end, "tail": boundary(stream, end)}
                cap.complete_turn(answer, close_if_missing=True, continuation=not prompt, transcript_checkpoint=checkpoint)

            while True:
                offset = stream.tell()
                raw = stream.readline()
                if not raw:
                    if prompt and not answer:
                        cap.open_turn(prompt, session_ref=conversation, snapshot_work=False)
                    if answer and (prompt or continuation):
                        finish(offset)
                    return
                if not raw.endswith(b"\n"):
                    return  # The producer may still be appending this record.
                row = json.loads(raw)
                content = row.get("content")
                if row.get("type") == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
                    if not isinstance(content, str) or not content.strip():
                        raise ValueError("explicit input without text")
                    if prompt:
                        finish(offset)
                    prompt = content
                    if content.startswith("<USER_REQUEST>") and "</USER_REQUEST>" in content:
                        prompt = content[len("<USER_REQUEST>"):].rsplit("</USER_REQUEST>", 1)[0].strip("\n")
                    answer = ""
                elif ((prompt or continuation) and row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
                      and row.get("status") == "DONE" and not row.get("tool_calls") and isinstance(content, str)):
                    answer = content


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
            return {}
        notice = f"[slightly-parallel] project {project} · your agent_id is {agent}"
        return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}
    if event.get("fullyIdle") is False:
        return {}
    path = Path(event["transcriptPath"])
    gemini = Path.home() / ".gemini"
    log_dir = Path("brain") / conversation / ".system_generated/logs"
    valid_dirs = {gemini / client / log_dir for client in ("antigravity-cli", "antigravity-ide")}
    if path.parts[:1] == ("~",):
        path = Path.home().joinpath(*path.parts[1:])
    resolved = path.resolve()
    if resolved.parent not in valid_dirs or resolved.name not in {"transcript.jsonl", "transcript_full.jsonl"}:
        raise ValueError("unexpected Antigravity transcript path")
    capture_transcript(cap, resolved, conversation, bool(event.get("continuationActive")))
    if not event.get("continuationActive"):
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
